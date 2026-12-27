"""Child processes for ``opengams manage run -j N``: one per scenario or sensitivity draw.

The parent keeps the stdin pipe of each worker open. The pipe ends when the parent is gone, however it
died, and the worker then ends itself and the programs it started. A worker also locks a file for as long
as it lives, before it is given any work, so that ``--resume`` can tell when no old worker can still write.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import pickle
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Optional

from opengams.manage import runner

logger = logging.getLogger(__name__)

# The module search path comes from the parent, so that nothing in the current folder is imported by accident.
_START = "import sys; sys.path[:] = sys.argv[2:]; from opengams.manage.workers import _main; _main(sys.argv[1])"
# Ctrl-C in the terminal reaches only the parent, and the worker can be ended together with its programs.
_OWN_GROUP: dict[str, Any] = (
    {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
)


def _lock(path: Path) -> Optional[int]:
    """Lock a file until its descriptor is closed or this process ends; None if another process holds the lock."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        os.close(descriptor)
        return None
    return descriptor


def _kill_group(pid: int) -> None:
    """End a worker and the programs it started."""
    with suppress(OSError):
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, stdin=subprocess.DEVNULL)
        else:
            os.killpg(pid, signal.SIGKILL)


def remove_old_workers(run_dir: Path, seconds: float = 30.0) -> None:
    """Wait until no worker of an earlier, killed run can still write, then remove what they left."""
    folder = run_dir / ".workers"
    deadline = time.monotonic() + seconds
    for path in folder.glob("*.lock"):
        while (held := _lock(path)) is None:
            if time.monotonic() > deadline:
                raise runner.RunnerError(f"Another process still works in {run_dir}. End it, then try again.")
            time.sleep(0.05)
        os.close(held)
    shutil.rmtree(folder, ignore_errors=True)


class Workers:
    """Run functions in child processes, at most ``jobs`` at a time.

    A function gets the keyword argument ``on_event`` for its progress. Its result, exception, events and
    log records arrive here as if it had run in this process.
    """

    def __init__(self, run_dir: Path, jobs: int, on_event: Callable[[Any], Any]) -> None:
        self.folder = run_dir / ".workers"  # removed at the end, as is `scratch`
        self._jobs = jobs
        self._on_event = on_event
        self._waiting: deque[tuple[str, bytes]] = deque()
        self._running: dict[str, tuple[subprocess.Popen[bytes], threading.Thread]] = {}
        self._busy: set[str] = set()  # running, without an outcome yet
        self._outcomes: dict[str, tuple[str, Any]] = {}
        self._messages: queue.SimpleQueue[tuple[str, str, Any]] = queue.SimpleQueue()

    def __enter__(self) -> Workers:
        remove_old_workers(self.folder.parent)
        self.folder.mkdir()
        self._scratch = tempfile.TemporaryDirectory(prefix="opengams-", ignore_cleanup_errors=True)
        self.scratch = Path(self._scratch.name)
        return self

    def add(self, name: str, function: Callable[..., Any], *args: Any) -> None:
        level = logging.getLogger("opengams").getEffectiveLevel()
        self._waiting.append((name, pickle.dumps((level, function, args))))

    def result(self, name: str) -> Any:
        """Wait for one function: return what it returned or raise what it raised."""
        while name not in self._outcomes:
            while self._waiting and len(self._running) < self._jobs:
                self._start(*self._waiting.popleft())
            self._handle_message()
        kind, value = self._outcomes.pop(name)
        if kind == "done":
            return value
        raise _restore(*value)

    def _start(self, name: str, task: bytes) -> None:
        lock = self.folder / f"{len(self._waiting)}.lock"  # everything is added before the first start
        process = subprocess.Popen(
            [sys.executable, *subprocess._args_from_interpreter_flags(),  # type: ignore[attr-defined]
             "-c", _START, str(lock), *map(str, sys.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, **_OWN_GROUP,
            env={**os.environ, **dict.fromkeys(runner._SINGLE_THREAD_ENV_VARS, "1")},
        )
        listener = threading.Thread(target=self._listen, args=(name, process, task), daemon=True)
        self._running[name] = process, listener
        self._busy.add(name)
        listener.start()

    def _listen(self, name: str, process: subprocess.Popen[bytes], task: bytes) -> None:
        assert process.stdin and process.stdout
        kind = ""
        with suppress(OSError), process:  # closes the pipes, which can fail for a dead worker, and waits for the end
            with suppress(Exception):  # a worker that dies can leave half a message
                pickle.load(process.stdout)  # it holds its lock now
                process.stdin.write(task)
                process.stdin.flush()
                while True:
                    kind, value = pickle.load(process.stdout)
                    self._messages.put((name, kind, value))
            if kind not in ("done", "failed"):
                _kill_group(process.pid)  # not later: after the wait, the number can belong to another process
        if kind not in ("done", "failed"):
            self._messages.put((name, "failed", (_lost(name, process.returncode), "", None, b"")))
        self._messages.put((name, "ended", None))

    def _handle_message(self) -> None:
        try:
            name, kind, value = self._messages.get(timeout=0.2)  # on Windows, Ctrl-C has to wait for the timeout
        except queue.Empty:
            return
        if kind == "event":
            self._on_event(value)
        elif kind == "log":
            target = logging.getLogger(value.name)
            if target.isEnabledFor(value.levelno):
                target.handle(value)
        elif kind == "ended":
            self._running.pop(name)
        else:
            self._outcomes[name] = kind, value
            self._busy.discard(name)
            if kind == "failed":
                self._waiting.clear()

    def __exit__(self, *_: object) -> None:
        self._waiting.clear()
        self._on_event = lambda event: None
        try:
            if self._busy:
                logger.warning("Waiting for %s to finish. Press Ctrl-C to stop now.", ", ".join(sorted(self._busy)))
            # An interrupt can lose a message, so the end of the listeners counts and not what they sent.
            while any(listener.is_alive() for _, listener in list(self._running.values())) or not self._messages.empty():
                self._handle_message()
        except BaseException:
            for process, listener in self._running.values():
                if process.returncode is None:
                    _kill_group(process.pid)
                listener.join(5)
            raise
        finally:
            shutil.rmtree(self.folder, ignore_errors=True)
            self._scratch.cleanup()


def _lost(name: str, code: int) -> str:
    hint = " The system may have run out of memory: use fewer jobs (-j)." if code == -9 else ""
    return f"The process that ran {name} ended unexpectedly (exit code {code}).{hint}"


def _restore(text: str, trace: str, step_result: Any, content: bytes) -> BaseException:
    """The exception of a worker with its type, message and attributes; a RunnerError if it cannot be rebuilt."""
    error: BaseException = runner.RunnerError(text)
    with suppress(Exception):
        loaded = pickle.loads(content)
        if isinstance(loaded, OSError):
            error = loaded
        else:
            kind, args, attributes = loaded
            # The constructor may expect other arguments than the ones the exception keeps.
            rebuilt = BaseException.__new__(kind)
            BaseException.__init__(rebuilt, *args)
            vars(rebuilt).update(attributes)
            error = rebuilt
    if step_result is not None:
        error.step_result = step_result  # type: ignore[attr-defined]
    if trace:
        error.__cause__ = RuntimeError(f"in the worker process:\n{trace}")
    return error


def _pack(exc: Exception) -> tuple[str, str, Any, bytes]:
    attributes = vars(exc).copy()
    step_result = attributes.pop("step_result", None)
    content = b""
    with suppress(Exception):  # an attribute may not allow pickling
        content = pickle.dumps(exc if isinstance(exc, OSError) else (type(exc), exc.args, attributes))
    return str(exc) or type(exc).__name__, traceback.format_exc(), step_result, content


def _main(lock_path: str) -> None:
    """Run one function for the parent, in a process of its own."""
    if _lock(Path(lock_path)) is None:  # held until this process ends
        return
    # Programs and solvers of the model get an empty input, and what they print goes to stderr.
    inbox, outbox = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    os.dup2(2, 1)
    writing = threading.Lock()

    def send(kind: str, value: Any) -> None:
        content = pickle.dumps((kind, value))
        with writing:
            outbox.write(content)
            outbox.flush()

    send("ready", None)
    try:
        level, function, args = pickle.load(inbox)
    except EOFError:  # the parent is gone already
        return

    def end_with_parent() -> None:
        os.read(inbox.fileno(), 1)  # returns when the pipe ends
        _kill_group(os.getpid())
        os._exit(1)

    threading.Thread(target=end_with_parent, daemon=True).start()
    handler = logging.handlers.QueueHandler(None)  # type: ignore[arg-type]
    handler.enqueue = lambda record: send("log", record)  # type: ignore[method-assign]
    logging.getLogger().addHandler(handler)
    logging.getLogger("opengams").setLevel(level)
    try:
        value = function(*args, on_event=lambda event: send("event", event))
    except Exception as exc:
        send("failed", _pack(exc))
    else:
        send("done", value)
