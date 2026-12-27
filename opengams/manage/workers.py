"""Child processes for ``opengams manage run -j N``: one per scenario or sensitivity draw.

The parent keeps the stdin pipe of each worker open. The pipe ends when the parent is gone, however it
died, and the worker then ends itself and the programs it started. A worker also locks a file before it is
given any work. The lock lasts as long as the worker and its programs, so that ``--resume`` can tell when
nothing of an earlier run can still write.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import pickle
import queue
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, unquote

from opengams.lang import external, preprocessor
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
            os.kill(pid, signal.SIGTERM)  # ends it at once; its job ends the programs
        else:
            os.killpg(pid, signal.SIGKILL)


def _tie_programs_to_this_process() -> Callable[[], None]:
    """Windows ends the programs this process starts together with it, until the returned function is called."""
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.CreateJobObjectW.restype = kernel.GetCurrentProcess.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))  # closed by the end of this process, whatever ends it

    def limit(flags: int) -> bool:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION with nothing but LimitFlags
        information = ctypes.create_string_buffer(144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
        struct.pack_into("<L", information, 16, flags)
        return bool(kernel.SetInformationJobObject(job, 9, information, len(information)))

    # 0x2000 is JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (limit(0x2000) and kernel.AssignProcessToJobObject(job, ctypes.c_void_p(kernel.GetCurrentProcess()))):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    return lambda: None if limit(0) else None


def remove_old_workers(run_dir: Path, seconds: float = 30.0) -> None:
    """Wait until nothing of an earlier, killed run can still write, then remove what it left."""
    deadline = time.monotonic() + seconds
    for path in (run_dir / FOLDER).glob("*.lock"):
        while (held := _lock(path)) is None:
            if time.monotonic() > deadline:
                raise runner.RunnerError(
                    f"A program of another or an earlier run still works in {run_dir}. End it, then try again."
                )
            time.sleep(0.05)
        os.close(held)
    _remove_folder(run_dir)


def replace_together(run_dir: Path, new: Mapping[str, Path]) -> None:
    """Put new files and folders in place. An interruption leaves what ``_remove_folder`` needs to undo it."""
    old = run_dir / FOLDER / "old"
    old.mkdir()
    for name, source in new.items():
        if (run_dir / name).exists():
            (run_dir / name).replace(old / quote(name, safe=""))
        source.replace(run_dir / name)
    old.replace(run_dir / FOLDER / "replaced")  # from here on the new ones count


def _remove_folder(run_dir: Path) -> None:
    folder = run_dir / FOLDER
    for saved in (folder / "old").glob("*"):
        target = run_dir / unquote(saved.name)
        if target.exists():
            target.replace(folder / f"undone-{saved.name}")
        saved.replace(target)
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
        self._caller_handler: Any = None

    def __enter__(self) -> Workers:
        remove_old_workers(self.folder.parent)
        self.folder.mkdir(exist_ok=True)  # Windows can delay the removal
        self._scratch = tempfile.TemporaryDirectory(prefix="opengams-", ignore_cleanup_errors=True)
        return self

    def _interrupt(self, number: int, frame: Any) -> None:
        """Ctrl-C. The second one ends the workers, wherever this process is in handling the first."""
        if self._interrupted:
            self._stop()
        self._interrupted = True
        self._waiting.clear()  # at once: handling the interrupt can take a while
        self._caller_handler(number, frame)  # raises KeyboardInterrupt, unless the caller has set another one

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
        # Python allows this only in the main thread. A caller that ignores Ctrl-C has no function here.
        if threading.current_thread() is threading.main_thread() and callable(signal.getsignal(signal.SIGINT)):
            self._caller_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, self._interrupt)
        # Only these threads start and end workers, so Ctrl-C, which reaches the main thread, never loses one.
        for _ in range(min(self._jobs, len(self._waiting))):
            self._threads.append(threading.Thread(target=self._work, daemon=True))
            self._threads[-1].start()

    def result(self, name: str) -> Any:
        """Wait for one function: return what it returned or raise what it raised."""
        while name not in self._outcomes:
            ended = not any(thread.is_alive() for thread in self._threads)
            if ended and self._messages.empty():
                raise KeyboardInterrupt if self._interrupted else runner.RunnerError(f"{name} did not run")
            self._handle_message()
        kind, value = self._outcomes.pop(name)
        if kind == "failed" and self._stopped:
            raise KeyboardInterrupt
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
        # Leaving `process` closes the pipes, which can fail for a dead worker, and waits for the end.
        with suppress(OSError), process, ExitStack() as stack:
            stack.callback(self._busy.pop, name)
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
            if self._caller_handler and signal.getsignal(signal.SIGINT) == self._interrupt:
                signal.signal(signal.SIGINT, self._caller_handler)
            self._scratch.cleanup()
            _remove_folder(self.folder.parent)


def _restore(text: str, trace: str, step_result: Any, content: bytes) -> BaseException:
    """The exception of a worker with its type, message and attributes; a RunnerError if it cannot be loaded."""
    error: BaseException = runner.RunnerError(text)
    with suppress(Exception):
        loaded = pickle.loads(content)
        if isinstance(loaded, BaseException):
            error = loaded
        else:
            kind, args, attributes = loaded
            rebuilt = kind.__new__(kind, *args)  # without __init__, which may expect other arguments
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
    args = exc.args
    if isinstance(exc, OSError) and exc.errno is not None:  # its own pickle form drops the Windows error number
        args = exc.errno, exc.strerror, exc.filename, getattr(exc, "winerror", None), exc.filename2
    with suppress(Exception):  # an attribute may not allow pickling
        content = pickle.dumps((type(exc), args, vars(exc)))
    with suppress(Exception):
        whole = pickle.dumps(exc)
        # A constructor that expects other arguments than the exception keeps gives another message, or fails.
        if str(pickle.loads(whole)) == str(exc):
            content = whole
    return str(exc) or type(exc).__name__, traceback.format_exc(), step_result, content


def _main(lock_path: str) -> None:
    """Run one function for the parent, in a process of its own."""
    lock = _lock(Path(lock_path))  # held until this process ends
    if lock is None:
        return
    release = None
    if os.name == "nt":
        release = _tie_programs_to_this_process()
    else:
        external.KEPT_OPEN = (lock,)  # programs that outlive this process keep the lock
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
    if release is not None:  # a program left in the background goes on, as after a run without -j
        release()
