"""One host per trusted replay, including fixtures that deliberately exit."""

import argparse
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

from crates import nested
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
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--trusted", action="store_true", required=True)
    parser.add_argument("--managed-io", action="store_true")
    parser.add_argument("--engine", type=Path)
    parser.add_argument("--nested")
    args = parser.parse_args()
    controlled = args.managed_io
    launcher = None
    if args.engine:
        if not args.engine.is_absolute():
            parser.error("engine must be an absolute path")
        command = [
            sys.executable,
            "-I",
            "-B",
            Path(__file__).resolve(),
            "--trusted",
            "--engine",
            args.engine,
        ]
        if args.nested:
            raise SystemExit(nested.run(args.engine, args.nested, command))
        launcher = nested.Launcher(command, Path.cwd())
    elif args.nested:
        parser.error("a nested job needs a Rust engine")
    with (
        os.fdopen(os.dup(1), "wb") as protocol,
        host_io(Path.cwd()) if controlled else contextlib.nullcontext(),
    ):
        os.dup2(2, 1)
        with contextlib.closing(Session(ask, launcher=launcher)) as session:
            while True:
                try:
                    request = receive()
                except EOFError:
                    break
                send({"reply": session.handle(request)})
