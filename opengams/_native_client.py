"""One idle child for file-free calls on the interpreter's main thread."""

import atexit
import os
import subprocess

from opengams.errors import OpenGAMSError

_idle = None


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
        self.cwd = os.getcwd()
        self.env = os.environ.copy()
        self.proc = subprocess.Popen(
            [*command, "--stream"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self.env,
        )

    def stop(self):
        with self.proc:
            self.proc.kill()
            self.proc.wait()

    def exchange(self, request):
        self.proc.stdin.write(request + b"\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline()


def request(command, payload, decode):
    # Take the child out of circulation until a complete reply is decoded.
    # A fork must never signal its parent's worker or consume its replies.
    global _idle
    worker, _idle = _idle, None
    if worker is not None and worker.owner != os.getpid():
        worker = None
    if worker is not None and (
        worker.command != command
        or worker.cwd != os.getcwd()
        or worker.env != os.environ
        or worker.proc.poll() is not None
    ):
        worker.stop()
        worker = None
    if worker is None:
        worker = Worker(command)
    try:
        if os.name == "nt":
            # A synchronous Windows pipe read cannot be interrupted by Ctrl-C.
            from concurrent.futures import ThreadPoolExecutor, wait

            pool = ThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(worker.exchange, payload)
                while not wait([future], timeout=0.05).done:
                    pass
                raw = future.result()
            finally:
                pool.shutdown(wait=False)
        else:
            raw = worker.exchange(payload)
        if not raw.endswith(b"\n"):
            raise OpenGAMSError("Rust worker exited without a complete reply")
        reply = decode(raw)
    except BaseException:
        worker.stop()
        raise
    close()
    _idle = worker
    return reply
