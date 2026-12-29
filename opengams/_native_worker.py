"""One isolated process owns the native current directory, solver and host."""

from __future__ import annotations

import json
import os
import sys

if __name__ == "__main__":
    # -I and absolute package roots supplied by the parent. Importing
    # opengams itself is needed only for a trusted host exchange.
    sys.path[:0] = sys.argv[1:3]

import opengams_fast


def exchange():
    # The host can ask for more symbols until it returns its final reply.
    from queue import Queue
    from threading import Thread

    from opengams._native_host import Session

    requests, replies = Queue(), Queue()

    def ask(query):
        replies.put(query)
        return requests.get()

    def serve():
        host = Session(ask)
        while True:
            try:
                replies.put(host.handle(requests.get()))
            except BaseException as exc:
                replies.put(exc)
                return

    def send(message):
        requests.put(json.loads(message))
        reply = replies.get()
        if isinstance(reply, BaseException):
            raise reply
        return json.dumps(reply, allow_nan=False)

    Thread(target=serve, daemon=True).start()
    return send


def prepare_solver():
    if opengams_fast.HAS_MPFR and not os.environ.get("OPENGAMS_IPOPT_LIB"):
        try:
            import opengams_ipopt

            opengams_ipopt.preload_dependencies()
            os.environ["OPENGAMS_IPOPT_LIB"] = str(opengams_ipopt.library_path())
        except (ImportError, OSError, RuntimeError):
            pass  # The engine will decline jobs that require IPOPT.


def main(stream=False):
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)  # Keep solver and embedded output out of the result stream.
        if stream:
            for payload in sys.stdin.buffer:
                # The binding creates a new Job on every call. No host is
                # attached and the parent has disabled both I/O permissions.
                job = json.loads(payload)
                opts = job["options"]
                if (
                    opts.pop("attach_host")
                    or opts["allow_file_io"]
                    or opts["allow_exec"]
                ):
                    raise ValueError("unexpected worker permissions")
                result.write(opengams_fast.run(json.dumps(job)).encode() + b"\n")
                del job, opts
                result.flush()
            return
        prepare_solver()
        job = json.load(sys.stdin.buffer)
        host = exchange() if job["options"].pop("attach_host") else None
        payload = json.dumps(job, allow_nan=False)
        result.write(opengams_fast.run(payload, host).encode())


if __name__ == "__main__":
    main(stream=sys.argv[3:] == ["--stream"])
