"""One idle child process for calls on the interpreter's main thread."""

import atexit
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from opengams.errors import OpenGAMSError

_idle = None
folder = None  # for the temporary folders of the children; None for that of the system


def close():
    global _idle
    worker, _idle = _idle, None
    if worker is not None and worker.owner == os.getpid():
        worker.stop()


atexit.register(close)


class Worker:
    def __init__(self, command):
        self.owner = os.getpid()
        self.command = command
        self.env = os.environ.copy()
        self.say = None  # shows a message of the running program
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
                self.proc.kill()
                self.proc.wait()
        finally:
            shutil.rmtree(self.temporary, ignore_errors=True)

    def exchange(self, request):
        self.proc.stdin.write(request + b"\n")
        self.proc.stdin.flush()
        while (line := self.proc.stdout.readline()).startswith(b'{"say":') and line.endswith(b"\n"):
            message = json.loads(line)
            self.say(message["say"], message["warning"])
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


def request(command, payload, decode, host=None, say=None):
    """Run one job. ``host`` answers the engine's requests for commands and embedded code.
    ``say`` gets each message of the program at once, and whether it is a warning."""
    start = time.monotonic()
    with _borrow(command) as worker:
        worker.say = say
        raw = worker.request(payload)

        def ask(message):
            line = worker.request(json.dumps(message, allow_nan=False).encode())
            return json.loads(line)["host"]

        while raw.startswith(b'{"host":'):
            reply = host(json.loads(raw)["host"], ask)
            raw = worker.request(json.dumps(reply, allow_nan=False).encode())
        if not raw.endswith(b"\n"):
            raise OpenGAMSError(
                f"The Rust engine stopped unexpectedly (exit code {worker.proc.wait()}). Set OPENGAMS_BACKEND=python to run in Python."
            )
        reply = decode(raw)
    # A long run may have used much memory, and a new child costs little.
    if time.monotonic() - start > 1:
        close()
    return reply
