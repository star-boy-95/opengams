"""One idle child process for calls on the interpreter's main thread."""

import atexit
import codecs
import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from opengams.errors import OpenGAMSError

# A longer run may have used much memory, and a new child costs little.
LONG = 1  # seconds
_idle = None
folder = None  # for the temporary folders of the children; None for that of the system


def close():
    global _idle
    worker, _idle = _idle, None
    if worker is not None and worker.owner == os.getpid():
        worker.stop()


atexit.register(close)


def no_more_files(temporary, seconds=5):
    """Let the engine finish the file that it is writing, and start no other one. A drive that does not answer cannot
    hold up the end for long."""
    try:
        open(os.path.join(temporary, "stop"), "wb").close()
    except OSError:
        return
    end = time.monotonic() + seconds
    while os.path.exists(os.path.join(temporary, "writing")) and time.monotonic() < end:
        time.sleep(0.005)


class Listing:
    """A long listing. It stays in a file and is read in pieces."""

    def __init__(self, parts, source):
        try:
            self.file = tempfile.TemporaryFile(dir=folder)
            self._copy(parts, source)
        except OSError:  # the disk is full
            self.file = io.BytesIO()
            self._copy(parts, source)

    def _copy(self, parts, source):
        for part in parts:
            if isinstance(part, str):
                self.file.write(part.encode())
                continue
            if left := part["size"]:
                with open(Path(source, part["file"]), "rb") as file:
                    while left and (data := file.read(min(left, 1 << 20))):
                        self.file.write(data)
                        left -= len(data)
            if left:
                raise OSError("A part of the listing is missing")

    def __iter__(self):
        self.file.seek(0)
        return codecs.iterdecode(iter(lambda: self.file.read(1 << 20), b""), "utf-8")

    def removesuffix(self, text):
        end = text.encode()
        start = max(self.file.seek(0, os.SEEK_END) - len(end), 0)
        self.file.seek(start)
        if self.file.read() == end:
            self.file.truncate(start)
        return self


class Worker:
    def __init__(self, command):
        self.owner = os.getpid()
        self.command = command
        self.env = os.environ.copy()
        self.say = None  # shows a message of the running program
        self.solved = None  # takes the record of a finished solve
        # Removed here, because a killed child cannot do it.
        self.temporary = tempfile.mkdtemp(prefix="opengams-", dir=folder)
        # The child enters the model's folder for each job and leaves it
        # again. Windows cannot delete a folder that a process is in.
        try:
            self.proc = subprocess.Popen(
                [*command, self.temporary],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=self.env,
                cwd=Path(__file__).resolve().parent,
            )
        except BaseException:
            shutil.rmtree(self.temporary, ignore_errors=True)
            raise

    def stop(self):
        try:
            with self.proc:
                try:
                    if self.proc.poll() is None:
                        no_more_files(self.temporary)
                finally:
                    self.proc.kill()
                    self.proc.wait()
        finally:
            shutil.rmtree(self.temporary, ignore_errors=True)

    def exchange(self, request):
        self.proc.stdin.write(request + b"\n")
        self.proc.stdin.flush()
        while (line := self.proc.stdout.readline()).endswith(b"\n"):
            if line.startswith(b'{"solved":'):
                self.solved(line[len(b'{"solved":') : -len(b"}\n")])
            elif line.startswith(b'{"say":'):
                message = json.loads(line)
                self.say(message["say"], message["warning"])
            else:
                break
        return line

    def request(self, payload):
        if os.name != "nt":
            return self.exchange(payload)
        # A synchronous Windows pipe read cannot be interrupted by Ctrl-C.
        from concurrent.futures import ThreadPoolExecutor, wait

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(self.exchange, payload)
            while not wait([future], timeout=0.05).done:
                pass
            return future.result()
        finally:
            pool.shutdown(wait=False)


@contextmanager
def _borrow(command):
    """A child that nobody else uses. It returns to idle only after success."""
    global _idle
    main = threading.current_thread() is threading.main_thread()
    worker = None
    if main:
        # Take the idle child out of circulation until its reply is decoded.
        # A fork must never signal its parent's child or consume its replies.
        worker, _idle = _idle, None
        if worker is not None and worker.owner != os.getpid():
            worker = None
        if worker is not None and (
            worker.command != command
            or worker.env != os.environ
            or worker.proc.poll() is not None
        ):
            worker.stop()
            worker = None
    worker = worker or Worker(command)
    keep = False
    try:
        yield worker
        keep = main
    finally:
        if keep and worker.proc.poll() is None:
            close()
            _idle = worker
        else:
            worker.stop()


def _reason(code):
    """What the exit code of the child says."""
    if os.name == "nt":
        name = {0xC0000005: "memory access violation", 0xC0000374: "damaged heap", 0xC00000FD: "stack overflow"}.get(code & 0xFFFFFFFF)
        return f"exit code {code & 0xFFFFFFFF:#x}" + f", {name}" * bool(name)
    if code < 0:
        try:
            return f"signal {-code}, {signal.Signals(-code).name}"
        except ValueError:
            pass
    return f"exit code {code}"


def _finish_puts(notes, folder):
    """Write the put files that were open, as an ordinary error does. Their names, and those that failed."""
    done, failed = [], []
    for put in notes.get("puts", ()):
        try:
            text = Path(folder, put["text"]).read_bytes()[: put["size"]]
            with open(put["path"], "ab" if put["append"] else "wb") as file:
                file.write(text)
            done.append(put["path"])
        except OSError as exc:
            failed.append(f"{put['path']} ({exc.strerror})")
    return done, failed


def crashed(code, folder):
    """The error for a child that has ended before its reply. Before each solve it notes in the folder which
    solve it is and what a caller would miss (journal.rs)."""

    def read(name):
        try:
            return Path(folder, name).read_text(encoding="utf-8")
        except OSError:
            return ""

    try:
        notes = json.loads(read("solve.json").partition("\n")[0])
    except ValueError:
        notes = {}
    reason = _reason(code)
    text = "The Rust engine crashed"
    if notes:
        place = " ".join(filter(None, [f"line {notes['line']}", notes["file"] and f"of {notes['file']}"]))
        solve = f"solve {notes['number']}: {notes['type'].upper()} model {notes['model']}, {place}"
        text += f" while it solved in the background ({reason}). The last to start was {solve}" if notes["background"] else f" in {solve} ({reason})"
    else:
        text += f" ({reason})"
    if code == -9:  # Linux does that to the process that needs most
        text += ". Another program ended it, or the system did because memory ran out"
    elif code == -6 and notes:
        text += ". Either memory ran out, or the fault is in OpenGAMS or a solver library (HiGHS, IPOPT, OpenBLAS), not in your program"
    elif notes:
        text += ". The fault is in OpenGAMS or a solver library (HiGHS, IPOPT, OpenBLAS), not in your program"
    advice = [f"Try 'option {notes['type']} = {notes['instead']};' before the solve"] if notes.get("instead") else []
    advice.append(("or set" if advice else "Set") + " OPENGAMS_BACKEND=python to run in Python")
    text += ". " + ", ".join(advice)
    if notes:
        text += ". Numbers of very different size in one equation are a common cause: scale the model"
    done, failed = _finish_puts(notes, folder)
    if done:
        text += f". Put files that were still open are written up to {'here' if notes['complete'] else 'shortly before'}: {', '.join(done)}"
    if notes.get("lost"):
        text += f". Put files that were still open and could not be kept: {', '.join(notes['lost'])}"
    if failed:
        text += f". Could not write {', '.join(failed)}"
    error = OpenGAMSError(text)
    error.listing = read("solves") + read("displays")
    return error


def request(command, payload, decode, host=None, say=None, solved=None):
    """Run one job. ``host`` answers the engine's requests for commands and embedded code.
    ``say`` gets each message of the program at once, and whether it is a warning, and ``solved`` the record of
    each solve as JSON."""
    start = time.monotonic()
    with _borrow(command) as worker:
        worker.say, worker.solved = say, solved
        raw = worker.request(payload)

        def ask(message):
            line = worker.request(json.dumps(message, allow_nan=False).encode())
            return json.loads(line)["host"]

        while raw.startswith(b'{"host":'):
            reply = host(json.loads(raw)["host"], ask)
            raw = worker.request(json.dumps(reply, allow_nan=False).encode())
        if not raw.endswith(b"\n"):
            raise crashed(worker.proc.wait(), Path(worker.temporary, "running"))
        reply = decode(raw)
        if isinstance(reply, dict) and isinstance(reply.get("listing"), list):
            reply["listing"] = Listing(reply["listing"], Path(worker.temporary, "running"))
    if time.monotonic() - start > LONG:
        close()
    return reply
