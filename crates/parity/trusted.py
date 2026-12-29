"""One host per trusted replay, including fixtures that deliberately exit."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crates.host import Session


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
    if sys.argv[1:] != ["--trusted"]:
        raise SystemExit("An explicit opt-in is required for embedded code")
    with os.fdopen(os.dup(1), "wb") as protocol:
        os.dup2(2, 1)
        session = Session(ask)
        while True:
            try:
                request = receive()
            except EOFError:
                break
            send({"reply": session.handle(request)})
