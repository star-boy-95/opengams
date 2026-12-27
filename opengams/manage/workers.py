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

from opengams.lang import preprocessor
from opengams.manage import runner

logger = logging.getLogger(__name__)

FOLDER = ".opengams-parallel"  # inside the run folder; everything that is not finished yet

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
    folder = run_dir / FOLDER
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

    Each gets its own copy of the scratch folder of this process, and the keyword argument ``on_event`` for
    its progress. Its result, exception, events and log records arrive here as if it had run in this process.
    """

    def __init__(self, run_dir: Path, jobs: int, on_event: Callable[[Any], Any]) -> None:
        self.folder = run_dir / FOLDER  # removed at the end
        self._jobs = jobs
        self._on_event = on_event
        self._waiting: deque[tuple[str, bytes]] = deque()
        self._busy: dict[str, subprocess.Popen[bytes]] = {}
        self._outcomes: dict[str, tuple[str, Any]] = {}
        self._messages: queue.SimpleQueue[tuple[str, str, Any]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._interrupted = self._stopped = False

    def __enter__(self) -> Workers:
        remove_old_workers(self.folder.parent)
        self.folder.mkdir(exist_ok=True)  # Windows can delay the removal
        self._scratch = tempfile.TemporaryDirectory(prefix="opengams-", ignore_cleanup_errors=True)
        self._own_signal = (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGINT) is signal.default_int_handler
        )
        if self._own_signal:
            signal.signal(signal.SIGINT, self._interrupt)
        return self

    def _interrupt(self, *_: object) -> None:
        """Ctrl-C. The second one ends the workers, wherever this process is in handling the first."""
        if self._interrupted:
            self._stop()
        self._interrupted = True
        self._waiting.clear()  # at once: handling the interrupt can take a while
        raise KeyboardInterrupt

    def _stop(self) -> None:
        self._stopped = True  # first, for a worker that is being started right now
        self._waiting.clear()
        for process in list(self._busy.values()):
            _kill_group(process.pid)

    def add(self, name: str, function: Callable[..., Any], *args: Any) -> None:
        scratch = Path(self._scratch.name) / str(len(self._waiting))
        level = logging.getLogger("opengams").getEffectiveLevel()
        self._waiting.append((name, pickle.dumps((level, preprocessor.scratch_dir(), scratch, function, args))))

    def start(self) -> None:
        # Only these threads start and end workers, so Ctrl-C, which reaches the main thread, never loses one.
        for _ in range(min(self._jobs, len(self._waiting))):
            self._threads.append(threading.Thread(target=self._work, daemon=True))
            self._threads[-1].start()

    def result(self, name: str) -> Any:
        """Wait for one function: return what it returned or raise what it raised."""
        while name not in self._outcomes:
            ended = not any(thread.is_alive() for thread in self._threads)
            if ended and self._messages.empty():
                raise runner.RunnerError(f"{name} did not run")
            self._handle_message()
        kind, value = self._outcomes.pop(name)
        if kind == "done":
            return value
        raise _restore(*value)

    def _work(self) -> None:
        while True:
            try:
                name, task = self._waiting.popleft()
            except IndexError:
                return
            try:
                kind, value = self._run(name, task)
            except Exception as exc:  # the worker could not be started
                kind, value = "failed", _pack(exc)
            if kind == "failed":
                self._waiting.clear()
            self._messages.put((name, kind, value))

    def _run(self, name: str, task: bytes) -> tuple[str, Any]:
        lock = tempfile.mkstemp(suffix=".lock", dir=self.folder)
        os.close(lock[0])
        # Entries relative to the current folder may have changed their meaning since this package was imported.
        search_path = [os.path.abspath(str(entry)) for entry in sys.path]
        # This package goes before any other opengams, so that a worker never runs another version.
        others = (n for n, entry in enumerate(search_path) if os.path.isdir(os.path.join(entry, "opengams")))
        search_path.insert(next(others, len(search_path)), str(Path(__file__).parents[2]))
        process = subprocess.Popen(
            [sys.executable, *subprocess._args_from_interpreter_flags(),  # type: ignore[attr-defined]
             "-c", _START, lock[1], *search_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, **_OWN_GROUP,
            env={**os.environ, **dict.fromkeys(runner._SINGLE_THREAD_ENV_VARS, "1")},
        )
        assert process.stdin and process.stdout
        self._busy[name] = process
        if self._stopped:
            _kill_group(process.pid)
        outcome: Optional[tuple[str, Any]] = None
        killed = False
        with suppress(OSError), process:  # closes the pipes, which can fail for a dead worker, and waits for the end
            with suppress(Exception):  # a worker that dies can leave half a message
                pickle.load(process.stdout)  # it holds its lock now
                process.stdin.write(task)
                process.stdin.flush()
                while outcome is None:
                    kind, value = pickle.load(process.stdout)
                    if kind in ("done", "failed"):
                        outcome = kind, value
                    else:
                        self._messages.put((name, kind, value))
                process.stdout.read()  # nothing after that counts; returns when the worker ends
            if outcome is None:
                try:
                    process.wait(5)  # for its own exit code
                except subprocess.TimeoutExpired:
                    killed = True
                _kill_group(process.pid)  # the programs it started keep the number of the group in use
            del self._busy[name]
        if outcome is None:
            hint = process.returncode == -9 and not (killed or self._stopped)
            text = f"The process that ran {name} ended unexpectedly (exit code {process.returncode})."
            text += " The system may have run out of memory: use fewer jobs (-j)." if hint else ""
            return "failed", (text, "", None, b"")
        return outcome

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
        else:
            self._outcomes[name] = kind, value

    def __exit__(self, *_: object) -> None:
        try:
            self._waiting.clear()
            self._on_event = lambda event: None
            if self._busy and not self._stopped:
                logger.warning("Waiting for %s to finish. Press Ctrl-C to stop now.", ", ".join(sorted(self._busy)))
            while any(thread.is_alive() for thread in self._threads) or not self._messages.empty():
                self._handle_message()
        except BaseException:
            self._stop()
            for thread in self._threads:
                if thread.is_alive():
                    thread.join(5)
            raise
        finally:
            if self._own_signal:
                signal.signal(signal.SIGINT, signal.default_int_handler)
            shutil.rmtree(self.folder, ignore_errors=True)
            self._scratch.cleanup()


def _restore(text: str, trace: str, step_result: Any, content: bytes) -> BaseException:
    """The exception of a worker with its type, message and attributes; a RunnerError if it cannot be loaded."""
    error: BaseException = runner.RunnerError(text)
    with suppress(Exception):
        loaded = pickle.loads(content)
        if isinstance(loaded, BaseException):
            error = loaded
        else:
            kind, args, attributes = loaded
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
    step_result = vars(exc).pop("step_result", None)
    content = b""
    with suppress(Exception):  # an attribute may not allow pickling
        content = pickle.dumps((type(exc), exc.args, vars(exc)))
    with suppress(Exception):
        whole = pickle.dumps(exc)
        # A constructor that expects other arguments than the exception keeps gives another message, or fails.
        if str(pickle.loads(whole)) == str(exc):
            content = whole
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
    finished = False

    def send(kind: str, value: Any) -> None:
        nonlocal finished
        content = pickle.dumps((kind, value))
        with writing:
            if not finished:  # "done" or "failed" is the last message, whatever threads and exit handlers do
                finished = kind in ("done", "failed")
                outbox.write(content)
                outbox.flush()

    try:
        send("ready", None)
        level, parent_scratch, scratch, function, args = pickle.load(inbox)
    except (EOFError, BrokenPipeError, pickle.UnpicklingError):  # the parent is gone already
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
        # Links are followed, so that no scenario can write into the files of another one.
        # ignore_dangling_symlinks would look for relative targets in the current folder.
        shutil.copytree(parent_scratch, scratch, ignore=lambda folder, names: {
            name for name in names if not os.path.exists(os.path.join(folder, name))})
        with preprocessor.use_scratch_dir(str(scratch)):
            value = function(*args, on_event=lambda event: send("event", event))
    except Exception as exc:
        send("failed", _pack(exc))
    else:
        send("done", value)
