"""Child processes for ``opengams manage run -j N``: one per scenario or sensitivity draw.

The parent keeps the stdin pipe of each worker open. The pipe ends when the parent is gone, however it
died, and the worker then ends itself and the programs it started. A worker also locks a file before it is
given any work. The lock lasts as long as the worker and its programs, so that ``--resume`` can tell when
nothing of an earlier run can still write.
"""

from __future__ import annotations

import errno
import gc
import logging
import logging.handlers
import math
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
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from opengams import _native_client
from opengams.errors import Terminated
from opengams.lang import external
from opengams.manage import runner

logger = logging.getLogger(__name__)

# What disks without file locks answer. Any other error can hide a lock that somebody holds.
_NO_LOCKS = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOLCK, errno.ENOSYS, errno.EINVAL}
FOLDER = ".opengams-parallel"  # inside the run folder; locks of workers and unpublished results

# The module search path comes from the parent, so that nothing in the current folder is imported by accident.
_START = "import sys; sys.path[:] = sys.argv[2:]; from opengams.manage.workers import _main; _main(sys.argv[1])"
# Ctrl-C in the terminal reaches only the parent, and the worker can be ended together with its programs.
_OWN_GROUP: dict[str, Any] = (
    {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
)


def _lock(descriptor: int) -> Optional[int]:
    """Lock an open file until it is closed or this process ends; None, and closed, if another call holds the lock."""
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 1 << 30, os.SEEK_SET)  # others may not read a locked byte
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _is_free(lock: Path) -> bool:
    with suppress(FileNotFoundError):
        if (descriptor := _lock(os.open(lock, os.O_RDWR))) is None:
            return False
        os.close(descriptor)
    return True


def _lock_run(run_dir: Path) -> Optional[Callable[[], Any]]:
    """Take a run. Returns what gives it up again, or None if another call has it."""
    if os.name != "nt":
        descriptor = _lock(os.open(run_dir, os.O_RDONLY))
        return None if descriptor is None else partial(os.close, descriptor)
    import _winapi

    # Windows cannot lock a folder. Nobody else can open this file, and it is deleted when its handle is closed,
    # also by a kill. GENERIC_WRITE, no sharing, OPEN_ALWAYS, FILE_FLAG_DELETE_ON_CLOSE
    try:
        handle = _winapi.CreateFile(  # type: ignore[attr-defined]
            str(run_dir / ".opengams-run"), 0x40000000, 0, 0, 4, 0x04000000, 0
        )
    except PermissionError as exc:
        if exc.winerror != 32:  # ERROR_SHARING_VIOLATION: another call has it open
            raise
        return None
    return partial(_winapi.CloseHandle, handle)  # type: ignore[attr-defined]


def _kill_group(pid: int) -> None:
    """End a worker and the programs it started."""
    with suppress(OSError):
        if os.name == "nt":
            os.kill(pid, signal.SIGTERM)  # ends it at once; its job ends the programs
        else:
            os.killpg(pid, signal.SIGKILL)


def _has_ended(process: subprocess.Popen[bytes]) -> bool:
    """Its number stays reserved, so that ``_kill_group`` cannot hit another process."""
    if os.name == "nt":  # the open handle reserves the number
        return process.poll() is not None
    if hasattr(os, "waitid"):
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    # macOS before Python 3.13
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True).stdout
    return state.startswith("Z")  # ended, but not reaped yet


def _wait_for_exit(process: subprocess.Popen[bytes], seconds: float) -> bool:
    """Whether a worker ends by itself."""
    deadline = time.monotonic() + seconds
    while not (ended := _has_ended(process)) and time.monotonic() < deadline:
        time.sleep(0.01)
    return ended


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


def _programs(lock: Path) -> str:
    """What holds the lock of a worker: its name and process numbers."""
    name, _, worker = lock.read_text().partition("\n")
    programs: list[str] = []
    if os.name != "nt":  # the programs a worker started are in its process group
        with suppress(OSError):
            command = ["ps", "-A", "-o", "pid=", "-o", "pgid=", "-o", "stat="]
            lines = subprocess.run(command, capture_output=True, text=True).stdout.splitlines()
            # In a container without an init process, ended ones stay in the list (Z).
            programs = [pid for pid, group, state in map(str.split, lines) if group == worker and state[0] != "Z"]
    return f"{name} (process {', '.join(programs) or worker or 'unknown'})"


@contextmanager
def hold_run(run_dir: Path, jobs: int = 1, seconds: float = 30.0) -> Iterator[Callable[[], None]]:
    """Keep every other call out of a run, once nothing of an earlier, killed one can still write there.

    Gives a function that raises an error if the folder is no longer the one that was locked.
    """
    folder = run_dir / FOLDER
    left: list[str] = []

    def check() -> None:
        with suppress(FileNotFoundError):
            if os.path.samestat(locked, os.stat(run_dir)):
                return
        raise runner.RunnerError(f"{run_dir} was renamed or replaced while OpenGAMS worked on it. Undo that, then use --resume.")

    def clean_up() -> None:
        with suppress(runner.RunnerError):
            check()
            shutil.rmtree(folder, ignore_errors=True)

    with ExitStack() as stack:
        try:
            locked = os.stat(run_dir)
            release = _lock_run(run_dir)
        except OSError as exc:
            if exc.errno not in _NO_LOCKS:
                raise runner.RunnerError(f"Cannot find out whether OpenGAMS already works on {run_dir} ({exc}).") from exc
            if jobs > 1:
                raise runner.RunnerError(f"The disk of {run_dir} has no file locks ({exc}). Run without -j.") from exc
        else:  # otherwise without a lock, as OpenGAMS 0.4.1
            if release is None:
                raise runner.RunnerError(f"OpenGAMS already works on {run_dir}.")
            stack.callback(release)
            left = os.listdir(folder) if folder.exists() else []
        check()
        deadline = time.monotonic() + seconds
        for name in left:
            while name.endswith(".lock"):
                if _is_free(folder / name):
                    break
                if time.monotonic() > deadline:
                    raise runner.RunnerError(
                        f"{_programs(folder / name)} of an earlier run still works in {run_dir}. End it, then try again."
                    )
                time.sleep(0.05)
        clean_up()
        stack.callback(clean_up)
        yield check


def copy_scratch(source: str, target: Path) -> None:
    """Copy a scratch folder with its links as they are. Those that lead into the folder then lead into the copy."""
    root = os.path.realpath(source)
    shutil.copytree(root, target, symlinks=True)
    for folder, folders, files in os.walk(target):
        original = os.path.join(root, os.path.relpath(folder, target))
        for path in (Path(folder, name) for name in folders + files if os.path.islink(os.path.join(folder, name))):
            text = os.readlink(path)
            new = os.path.join(original, text)
            goal = Path(os.path.normpath(new))
            # The folder can have more than one name, such as /var and /private/var on macOS.
            tops = (top for top in (*reversed(goal.parents), goal) if os.path.exists(top) and os.path.samefile(top, root))
            if top := next(tops, None):
                new = str(target / goal.relative_to(top))
            if text == new or os.path.normpath(os.path.join(folder, text)) == new:
                continue
            to_folder = os.path.isdir(new)
            if top and not os.path.isabs(text):  # it leaves the folder and comes back by its name
                new = os.path.relpath(new, folder)
            mode = os.stat(folder).st_mode
            os.chmod(folder, mode | 0o200)
            path.unlink()
            path.symlink_to(new, target_is_directory=to_folder)
            os.chmod(folder, mode)


def _remove(folder: Path) -> None:
    """Remove a copy of a scratch folder, also what is in read-only folders."""
    with suppress(OSError):
        os.chmod(folder, 0o700)
    for path, names, _ in os.walk(folder):  # goes into a folder only after this
        for name in names:
            if not os.path.islink(os.path.join(path, name)):
                with suppress(OSError):
                    os.chmod(os.path.join(path, name), 0o700)
    shutil.rmtree(folder, ignore_errors=True)


class Workers:
    """Run functions in child processes, at most ``jobs`` at a time.

    Each gets its own copy of the scratch folder of this process, and the keyword argument ``on_event`` for
    its progress. Its result, exception, events and log records arrive here as if it had run in this process.
    """

    def __init__(self, run_dir: Path, jobs: int, on_event: Callable[[Any], Any]) -> None:
        self.folder = run_dir / FOLDER  # removed by the caller, who holds the run
        self._jobs = jobs
        self._on_event = on_event
        self._waiting: deque[tuple[str, Path, bytes]] = deque()
        self._busy: dict[str, subprocess.Popen[bytes]] = {}
        self._outcomes: dict[str, tuple[str, Any]] = {}
        self._messages: queue.SimpleQueue[tuple[str, str, Any]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._interrupted = self._stopped = False
        self._ending = threading.RLock()  # no worker is reaped while `_stop` uses its number
        self._caller_handler: Any = None
        self._endings: list[int] = []  # signals that end this process unless they are handled

    def __enter__(self) -> Workers:
        self.folder.mkdir(exist_ok=True)
        self._scratch = tempfile.TemporaryDirectory(prefix="opengams-", ignore_cleanup_errors=True)
        return self

    def _interrupt(self, number: int, frame: Any) -> None:
        """Ctrl-C. The second one ends the workers, wherever this process is in handling the first."""
        if self._interrupted:
            self._stop()
        self._interrupted = True
        self._waiting.clear()  # at once: handling the interrupt can take a while
        self._caller_handler(number, frame)  # raises KeyboardInterrupt, unless the caller has set another one

    def _end(self, number: int, frame: Any) -> None:
        """End the workers and this process, but clean up first."""
        self._interrupted = True
        self._stop()
        raise Terminated(signal.Signals(number).name)

    def _stop(self) -> None:
        self._stopped = True  # first, for a worker that is being started right now
        self._waiting.clear()
        with self._ending:
            for process in self._busy.values():
                _kill_group(process.pid)

    def add(self, name: str, function: Callable[..., Any], *args: Any) -> None:
        scratch = Path(self._scratch.name) / str(len(self._waiting))
        level = logging.getLogger("opengams").getEffectiveLevel()
        self._waiting.append((name, scratch, pickle.dumps((level, external.scratch_dir(), scratch, function, args))))

    def start(self) -> None:
        if threading.current_thread() is threading.main_thread():  # Python allows this only there
            if callable(signal.getsignal(signal.SIGINT)):  # not if the caller ignores Ctrl-C
                self._caller_handler = signal.getsignal(signal.SIGINT)
                signal.signal(signal.SIGINT, self._interrupt)
            for number in (signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)):
                if signal.getsignal(number) == signal.SIG_DFL:
                    self._endings.append(number)
                    signal.signal(number, self._end)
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

    def finished(self) -> dict[str, Any]:
        """What functions returned whose result nobody has asked for."""
        return {name: value for name, (kind, value) in self._outcomes.items() if kind == "done"}

    def _work(self) -> None:
        while True:
            try:
                name, scratch, task = self._waiting.popleft()
            except IndexError:
                return
            # Never the name of an earlier one, which a program in the background can still hold.
            lock = self.folder / f"{scratch.parent.name}-{scratch.name}.lock"
            try:
                kind, value = self._run(name, lock, task)
            except Exception as exc:  # the worker could not be started
                kind, value = "failed", _pack(exc)
            if kind == "failed":
                self._waiting.clear()  # first, so that no other thread starts the next one
            self._messages.put((name, kind, value))
            with suppress(OSError):  # the end of the run removes it, too
                # The programs that a worker left in the background can still need the copy; they hold its lock.
                if _is_free(lock):
                    _remove(scratch)

    def _run(self, name: str, lock: Path, task: bytes) -> tuple[str, Any]:
        lock.write_text(name)
        # Entries relative to the current folder may have changed their meaning since this package was imported.
        search_path = [os.path.abspath(str(entry)) for entry in sys.path]
        # This package goes before any other opengams, so that a worker never runs another version.
        others = (n for n, entry in enumerate(search_path) if os.path.isdir(os.path.join(entry, "opengams")))
        search_path.insert(next(others, len(search_path)), str(Path(__file__).parents[2]))
        process = subprocess.Popen(
            [sys.executable, *subprocess._args_from_interpreter_flags(),  # type: ignore[attr-defined]
             "-c", _START, str(lock), *search_path],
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
            # A worker that sent its result can take its time to end. Otherwise wait only for its own exit code.
            ended = _wait_for_exit(process, 5 if outcome is None else math.inf)
            if outcome is None:
                _kill_group(process.pid)
        if outcome is None or (outcome[0] == "done" and process.returncode):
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
                logger.warning("Waiting for %s to finish; the results are kept. Press Ctrl-C to stop now.", ", ".join(sorted(self._busy)))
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
            for number in self._endings:
                signal.signal(number, signal.SIG_DFL)
            _remove(Path(self._scratch.name))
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
    gc.set_threshold(200_000, 10, 10)  # as in cli.main
    lock = _lock(os.open(lock_path, os.O_RDWR))  # held until this process ends
    if lock is None:
        return
    with suppress(OSError):  # only a message needs it
        os.lseek(lock, 0, os.SEEK_END)
        os.write(lock, f"\n{os.getpid()}".encode())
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
    if hasattr(os, "register_at_fork"):  # a process that the model forks must not keep the pipe open, or write to it
        nothing = os.open(os.devnull, os.O_WRONLY)
        os.register_at_fork(after_in_child=lambda: os.dup2(nothing, outbox.fileno(), inheritable=False))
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
        _native_client.folder = scratch.parent  # the parent process removes it, however this one ends
        with external.use_scratch_dir(str(scratch)):
            value = function(*args, on_event=lambda event: send("event", event))
    except Exception as exc:
        send("failed", _pack(exc))
    else:
        send("done", value)
    if release is not None:  # a program left in the background goes on, as after a run without -j
        release()
