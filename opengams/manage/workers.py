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
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from opengams.lang import external, preprocessor
from opengams.manage import runner

logger = logging.getLogger(__name__)

FOLDER = ".opengams-lock"  # inside the run folder while a call works on it; locks and unpublished results

# The module search path comes from the parent, so that nothing in the current folder is imported by accident.
_START = "import sys; sys.path[:] = sys.argv[2:]; from opengams.manage.workers import _main; _main(sys.argv[1])"
# Ctrl-C in the terminal reaches only the parent, and the worker can be ended together with its programs.
_OWN_GROUP: dict[str, Any] = (
    {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
)


def _lock(path: Path) -> Optional[int]:
    """Lock a file until its descriptor is closed or this process ends; None if another call holds the lock."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 1 << 30, os.SEEK_SET)  # others may not read a locked byte
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(descriptor), os.stat(path)):
                raise FileNotFoundError(path)  # the last holder has just removed it
    except BaseException as exc:
        os.close(descriptor)
        if isinstance(exc, (BlockingIOError, PermissionError)):
            return None
        if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
            raise runner.RunnerError(f"The disk of {path.parent.parent} has no file locks ({exc}). Run without -j.") from exc
        raise
    with suppress(OSError):  # only messages need it
        os.lseek(descriptor, 0, os.SEEK_END)
        os.write(descriptor, f"\n{os.getpid()}".encode())
    return descriptor


def _kill_group(pid: int) -> None:
    """End a worker and the programs it started."""
    with suppress(OSError):
        if os.name == "nt":
            os.kill(pid, signal.SIGTERM)  # ends it at once; its job ends the programs
        else:
            os.killpg(pid, signal.SIGKILL)


def _wait_for_exit(process: subprocess.Popen[bytes], seconds: float) -> bool:
    """Whether a worker ends by itself. Its number stays reserved, so that ``_kill_group`` cannot hit another process."""
    if os.name != "nt" and not hasattr(os, "waitid"):  # macOS before Python 3.13
        time.sleep(0.5)
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True).stdout
        return state.startswith("Z")  # ended, but not reaped yet
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        # On Windows, the open handle reserves the number.
        if process.poll() is not None if os.name == "nt" else os.waitid(
            os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG
        ):
            return True
        time.sleep(0.01)
    return False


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


def _read(lock: Path) -> str:
    """The content of a lock file; its owner can remove it at any moment."""
    with suppress(OSError):
        return lock.read_text()
    return ""


def _programs(lock: Path) -> str:
    """What holds the lock of a worker: its name and process numbers."""
    name, _, worker = _read(lock).partition("\n")
    programs: list[str] = []
    if os.name != "nt":  # the programs a worker started are in its process group
        with suppress(OSError):
            lines = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "pgid="], capture_output=True, text=True).stdout
            programs = [pid for pid, group in map(str.split, lines.splitlines()) if group == worker]
    return f"{name} (process {', '.join(programs) or worker})"


@contextmanager
def hold_run(run_dir: Path, jobs: int = 1, seconds: float = 30.0) -> Iterator[None]:
    """Keep every other call out of a run, once nothing of an earlier, killed one can still write there."""
    folder = run_dir / FOLDER
    own = folder / "run.lock"
    fresh = not folder.exists()
    with ExitStack() as stack:
        while True:
            try:
                with suppress(FileExistsError):
                    folder.mkdir(parents=True)
                held = _lock(own)
                break
            except FileNotFoundError:  # the last holder is removing the folder
                continue
            except OSError:
                with suppress(OSError):  # unless there is anything in it
                    folder.rmdir()
                raise
            except runner.RunnerError:
                if fresh:
                    _remove(own)
                if jobs > 1:
                    raise
                yield  # without a lock, as OpenGAMS 0.4.1
                return
        if held is None:
            raise runner.RunnerError(f"OpenGAMS already works on {run_dir} (process {''.join(_read(own).split()[-1:])}).")
        stack.callback(_remove, own, held)
        deadline = time.monotonic() + seconds
        for path in (folder / name for name in os.listdir(folder) if name.endswith(".lock") and name != own.name):
            while (free := _lock(path)) is None:
                if time.monotonic() > deadline:
                    raise runner.RunnerError(
                        f"{_programs(path)} of an earlier run still works in {run_dir}. End it, then try again."
                    )
                time.sleep(0.05)
            os.close(free)
        stack.callback(_empty, folder, own.name)
        yield


def _empty(folder: Path, but: str) -> None:
    """Remove all but the lock, which ``_remove`` takes away in one step: after that, it can be the one of the next call."""
    for path in folder.glob("*"):
        if path.name != but:
            shutil.rmtree(path, ignore_errors=True)
            with suppress(OSError):
                path.unlink()


def _remove(own: Path, held: Optional[int] = None) -> None:
    """Give up the lock of a run, and leave nothing behind but what others still need."""
    with suppress(OSError):  # before anybody else can get the lock
        own.unlink()
    if held is not None:
        os.close(held)
    with suppress(OSError):
        if os.name == "nt":  # which keeps an open file, also the one of the next call
            own.unlink()
        own.parent.rmdir()


def copy_scratch(source: str, target: Path) -> None:
    """Copy a scratch folder with its links as they are. Those that lead into the folder then lead into the copy."""
    root = os.path.realpath(source)
    shutil.copytree(root, target, symlinks=True)
    for folder, folders, files in os.walk(target):
        original = os.path.join(root, os.path.relpath(folder, target))
        for path in (Path(folder, name) for name in folders + files if os.path.islink(os.path.join(folder, name))):
            text = goal = os.readlink(path)
            if not os.path.isabs(text):
                goal = os.path.join(original, text)
            inside = [Path(os.path.normpath(goal)).relative_to(top) for top in (root, os.path.abspath(source))
                      if Path(os.path.normpath(goal)).is_relative_to(top)]
            if os.path.isabs(text) and inside:
                goal = str(target / inside[0])
            elif inside:
                continue
            to_folder = os.path.isdir(goal)
            path.unlink()
            path.symlink_to(goal, target_is_directory=to_folder)


class Workers:
    """Run functions in child processes, at most ``jobs`` at a time.

    Each gets its own copy of the scratch folder of this process, and the keyword argument ``on_event`` for
    its progress. Its result, exception, events and log records arrive here as if it had run in this process.
    """

    def __init__(self, run_dir: Path, jobs: int, on_event: Callable[[Any], Any]) -> None:
        self.folder = run_dir / FOLDER  # of the caller, who holds the run
        self._jobs = jobs
        self._on_event = on_event
        self._waiting: deque[tuple[str, bytes]] = deque()
        self._busy: dict[str, subprocess.Popen[bytes]] = {}
        self._outcomes: dict[str, tuple[str, Any]] = {}
        self._messages: queue.SimpleQueue[tuple[str, str, Any]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._interrupted = self._stopped = False
        self._ending = threading.RLock()  # no worker is reaped while `_stop` uses its number
        self._caller_handler: Any = None

    def __enter__(self) -> Workers:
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
        with self._ending:
            for process in self._busy.values():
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
        os.write(lock[0], name.encode())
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
        with self._ending:
            self._busy[name] = process
        if self._stopped:
            _kill_group(process.pid)
        outcome: Optional[tuple[str, Any]] = None
        ended = False
        # Leaving `process` closes the pipes, which can fail for a dead worker, and waits for the end.
        with suppress(OSError), process, ExitStack() as stack:
            stack.callback(self._forget, name)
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
                ended = _wait_for_exit(process, 5)  # for its own exit code
                _kill_group(process.pid)
        if outcome is None:
            hint = process.returncode == -9 and ended and not self._stopped
            text = f"The process that ran {name} ended unexpectedly (exit code {process.returncode})."
            text += " The system may have run out of memory: use fewer jobs (-j)." if hint else ""
            return "failed", (text, "", None, b"")
        return outcome

    def _forget(self, name: str) -> None:
        with self._ending:
            del self._busy[name]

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
        copy_scratch(parent_scratch, scratch)
        with preprocessor.use_scratch_dir(str(scratch)):
            value = function(*args, on_event=lambda event: send("event", event))
    except Exception as exc:
        send("failed", _pack(exc))
    else:
        send("done", value)
    if release is not None:  # a program left in the background goes on, as after a run without -j
        release()
