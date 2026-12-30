"""Isolated child process that owns the native current directory, solver and host."""

from __future__ import annotations

import json
import os
import sys

if __name__ == "__main__":
    # -I and absolute package roots supplied by the parent. Importing
    # opengams itself is needed only for a trusted host exchange.
    sys.path[:0] = sys.argv[1:3]

import opengams_fast


class Exchange:
    """Runs commands and embedded code for one job, starting with the first request.

    The host can ask for more symbols until it returns its final reply.
    """

    def __init__(self):
        self.used = False

    def start(self):
        from queue import Queue
        from threading import Thread

        from opengams._native_host import Session

        self.used = True
        self.requests, self.replies = Queue(), Queue()

        def ask(query):
            self.replies.put(query)
            return self.requests.get()

        def serve():
            host = Session(ask)
            while True:
                try:
                    self.replies.put(host.handle(self.requests.get()))
                except BaseException as exc:
                    self.replies.put(exc)
                    return

        Thread(target=serve, daemon=True).start()

    def __call__(self, message):
        if not self.used:
            self.start()
        self.requests.put(json.loads(message))
        reply = self.replies.get()
        if isinstance(reply, BaseException):
            raise reply
        return json.dumps(reply, allow_nan=False)


def prepare_solver():
    if opengams_fast.HAS_MPFR and not os.environ.get("OPENGAMS_IPOPT_LIB"):
        try:
            import opengams_ipopt

            opengams_ipopt.preload_dependencies()
            os.environ["OPENGAMS_IPOPT_LIB"] = str(opengams_ipopt.library_path())
        except (ImportError, OSError, RuntimeError):
            pass  # The engine will decline jobs that require IPOPT.


def main():
    home = os.getcwd()
    prepared = False
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)  # Keep solver and embedded output out of the result stream.
        for line in sys.stdin.buffer:
            # The binding creates a new Job with its own runtime on every call.
            request = json.loads(line)
            job = request["job"]
            if request["solver"] and not prepared:
                prepare_solver()
                prepared = True
            host = Exchange() if job["options"]["allow_exec"] else None
            os.chdir(request["directory"])
            try:
                reply = opengams_fast.run(json.dumps(job, allow_nan=False), host)
            finally:
                os.chdir(home)
            if host and host.used:
                reply = f'{{"hosted":true,{reply[1:]}'
            result.write(reply.encode() + b"\n")
            del job, request, reply
            result.flush()


if __name__ == "__main__":
    main()
