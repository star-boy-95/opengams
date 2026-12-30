"""Isolated child process that owns the native current directory and solver."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from queue import SimpleQueue

if __name__ == "__main__":
    # -I and absolute package roots supplied by the parent. Commands and
    # embedded code run in the parent, which has imported opengams already.
    sys.path[:0] = sys.argv[1:3]

import opengams_fast


def prepare_solver():
    if opengams_fast.HAS_MPFR and not os.environ.get("OPENGAMS_IPOPT_LIB"):
        try:
            import opengams_ipopt

            opengams_ipopt.preload_dependencies()
            os.environ["OPENGAMS_IPOPT_LIB"] = str(opengams_ipopt.library_path())
        except (ImportError, OSError, RuntimeError):
            pass  # The engine will decline jobs that require IPOPT.


def receive(lines):
    """Pass on the caller's messages. Without a caller, a job must not go on writing files."""
    while line := sys.stdin.buffer.readline():
        lines.put(line)
    shutil.rmtree(sys.argv[3], ignore_errors=True)
    os._exit(1)


def main():
    lines = SimpleQueue()
    threading.Thread(target=receive, args=[lines], daemon=True).start()
    home = os.getcwd()
    opengams_fast.set_temporary_folder(sys.argv[3])
    prepared = False
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)  # Keep solver output out of the result stream.

        def host(message):
            result.write(b'{"host":' + message.encode() + b"}\n")
            result.flush()
            return lines.get().decode()

        while True:
            line = lines.get()
            # The binding creates a new Job with its own runtime on every call.
            request = json.loads(line)
            job = request["job"]
            if request["solver"] and not prepared:
                prepare_solver()
                prepared = True
            os.chdir(request["directory"])
            try:
                reply = opengams_fast.run(json.dumps(job, allow_nan=False), host)
            finally:
                os.chdir(home)
            result.write(reply.encode() + b"\n")
            del line, job, request, reply
            result.flush()


if __name__ == "__main__":
    main()
