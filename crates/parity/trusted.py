"""One host per trusted replay, including fixtures that deliberately exit."""

import contextlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crates.parity.reference_pin import selected

# The host can run Python-backed Connect and embedded code. Use the same
# package as the reference for their exchange formats and diagnostics.
selected().load()

from crates.host import Session
from crates.parity.controlled import host_io


def receive():
    line = sys.stdin.buffer.readline()
    if not line:
        raise EOFError
    return json.loads(line)


def send(msg):
    protocol.write(json.dumps(msg, allow_nan=False).encode() + b"\n")
    protocol.flush()


def ask(message):
    send(message)
    return receive()


if __name__ == "__main__":
    if sys.argv[1:] not in (["--trusted"], ["--trusted", "--managed-io"]):
        raise SystemExit("An explicit opt-in is required for embedded code")
    controlled = "--managed-io" in sys.argv
    with (
        os.fdopen(os.dup(1), "wb") as protocol,
        host_io(Path.cwd()) if controlled else contextlib.nullcontext(),
    ):
        os.dup2(2, 1)
        with contextlib.closing(Session(ask)) as session:
            while True:
                try:
                    request = receive()
                except EOFError:
                    break
                send({"reply": session.handle(request)})
