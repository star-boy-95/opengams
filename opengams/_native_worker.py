"""One isolated process owns the native current directory, solver and host."""

from __future__ import annotations

import json
import os
import sys
from queue import Queue
from threading import Thread

import opengams_fast


def exchange():
    # The host can ask for more symbols until it returns its final reply.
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


def main():
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)  # Keep solver and embedded output out of the result stream.
        payload = sys.stdin.buffer.read().decode()
        if opengams_fast.HAS_MPFR and not os.environ.get("OPENGAMS_IPOPT_LIB"):
            try:
                import opengams_ipopt
                opengams_ipopt.preload_dependencies()
                os.environ["OPENGAMS_IPOPT_LIB"] = str(opengams_ipopt.library_path())
            except (ImportError, OSError, RuntimeError):
                pass  # The engine will decline jobs that require IPOPT.
        job = json.loads(payload)
        host = exchange() if job["options"].pop("attach_host") else None
        payload = json.dumps(job, allow_nan=False)
        result.write(opengams_fast.run(payload, host).encode())
