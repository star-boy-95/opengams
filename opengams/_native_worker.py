"""Isolated child process that owns the native current directory and solver."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sys
import threading
import time
import traceback
from queue import SimpleQueue

if __name__ == "__main__":
    # These signals often go to all processes of a command, as from Ctrl+C,
    # timeout or a closed terminal. The caller decides what ends. If it ends
    # itself, receive() notices and removes the private files.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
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


def receive(lines, folders):
    """Pass on the caller's messages. Without a caller, a job must not go on writing files."""
    while line := sys.stdin.buffer.readline():
        lines.put(line)
    # As no_more_files() of the caller, which is gone
    own = sys.argv[3]
    with contextlib.suppress(OSError):
        open(os.path.join(own, "stop"), "wb").close()
        for _ in range(1000):
            if not os.path.exists(os.path.join(own, "writing")):
                break
            time.sleep(0.005)
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    os._exit(1)


def attempt(job, directory, *calls):
    """The engine's reply. Nothing has run yet if the folder or an option cannot be used."""
    try:
        os.chdir(directory)
        return opengams_fast.run(json.dumps(job, allow_nan=False), *calls)
    except OSError as exc:
        why = f"the working folder {directory} cannot be used ({exc.strerror})"
    except ValueError as exc:
        why = f"an option has the wrong type ({str(exc).partition(' at line ')[0]})"
    gap = {"kind": "Unsupported", "message": why, "line": 0, "col": 0, "file": None, "chain": []}
    return json.dumps({"unsupported": gap, "restart": True})


def main():
    lines = SimpleQueue()
    folders = {sys.argv[3]: None}  # a caller that is killed cannot remove them
    threading.Thread(target=receive, args=[lines, folders], daemon=True).start()
    home = os.getcwd()
    opengams_fast.set_temporary_folder(sys.argv[3])
    prepared = False
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)  # Keep solver output out of the result stream.

        def host(message):
            result.write(b'{"host":' + message.encode() + b"}\n")
            result.flush()
            return lines.get().decode()

        def say(text, warning):
            result.write(json.dumps({"say": text, "warning": warning}).encode() + b"\n")
            result.flush()

        def solved(record):
            result.write(b'{"solved":' + record.encode() + b"}\n")
            result.flush()

        while True:
            line = lines.get()
            # The binding creates a new Job with its own runtime on every call.
            request = json.loads(line)
            job = request["job"]
            if request["scratch"]:
                folders[request["scratch"]] = None
            if request["solver"] and not prepared:
                prepare_solver()
                prepared = True
            calls = (say, solved) if request["say"] else ()
            reply = attempt(job, request["directory"], host, *calls)
            os.chdir(home)
            result.write(reply.encode())
            result.write(b"\n")
            del line, job, request, reply
            result.flush()


if __name__ == "__main__":
    try:
        main()
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        sys.stderr.flush()
    # An ordinary exit would wait for the thread that reads stdin.
    os._exit(1)
