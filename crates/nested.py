"""Run a trusted child model with the same Rust engine as its parent.

The launcher is supplied by the embedding application. Model arguments
select data and output paths only. A separate process owns the child's
working directory, embedded interpreter and all of its descendants.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from opengams.errors import OpenGAMSError
from opengams.lang.external import read_source

# A refusal by the engine must not look like the model returning an error.
UNSUPPORTED = 70


def _inside(path, root):
    if not Path(path).resolve().is_relative_to(root):
        raise OpenGAMSError(
            f"Nested model path is outside the working directory: {path}"
        )


class Child:
    """Track only the process group created for this invocation."""

    def __init__(self, process):
        self.process = process
        self.pid = process.pid

    def poll(self):
        status = self.process.poll()
        return (
            UNSUPPORTED if status is not None and status > 0 and status != 2 else status
        )

    def wait(self):
        return self.process.wait()

    def _stop(self, sig):
        if self.process.poll() is None:
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.pid, sig)
            else:
                self.process.terminate()

    def kill(self):
        self._stop(signal.SIGKILL if os.name == "posix" else signal.SIGTERM)

    def terminate(self):
        self._stop(signal.SIGTERM)


class Launcher:
    """An explicitly selected, isolated host for recursive Rust jobs."""

    def __init__(self, command, root):
        self.command = tuple(command)
        self.root = Path(root).resolve()

    def start(self, parsed, target, env, background):
        # The external command parser returns a CLI invocation. Only take its
        # input, output and preprocessor arguments. Never run that command.
        model = Path(parsed[4])
        listing = Path(parsed[6].removeprefix("--lst="))
        args = dict(arg.removeprefix("--gams-arg=").split("=", 1) for arg in parsed[7:])
        base = Path(args["curdir"]).resolve()
        for path in (model, listing, base):
            _inside(path, self.root)
        if target and target != os.devnull:
            _inside(target, self.root)
        paths = [listing] + ([Path(target)] if target else [])
        if any(p.exists() and p.samefile(model) for p in paths):
            raise OpenGAMSError("Refusing to overwrite the model file with output")
        payload = json.dumps([str(model), str(listing), args, str(self.root)])
        child_env = os.environ.copy()
        for key, value in env.items():
            if value is None:
                child_env.pop(key, None)
            else:
                child_env[key] = value
        options = {
            "args": [*self.command, "--nested", payload],
            "cwd": base,
            "env": child_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "start_new_session": os.name == "posix",
        }
        try:
            if background:
                with open(target or os.devnull, "wb") as stream:
                    return Child(subprocess.Popen(stderr=stream, **options))
            done = subprocess.run(stderr=subprocess.PIPE, check=False, **options)
            output = done.stderr.decode(errors="replace").strip()
            if done.returncode not in (0, 2):
                return {"unsupported": output or "unsupported nested model"}
            if target:
                Path(target).write_text(output + "\n", encoding="utf-8")
            return {"code": done.returncode, "output": output}
        except (OSError, ValueError) as exc:
            raise OpenGAMSError(f"could not run {model.name!r}: {exc}") from exc


def _execute(engine, job, launcher):
    from crates.host import Session

    with subprocess.Popen(
        [engine, "--batch-host"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as worker:

        def exchange(request):
            worker.stdin.write(json.dumps(request, allow_nan=False).encode() + b"\n")
            worker.stdin.flush()
            line = worker.stdout.readline()
            if not line:
                raise RuntimeError(f"nested engine stopped with {worker.poll()}")
            return json.loads(line)

        try:
            with contextlib.closing(Session(exchange, launcher=launcher)) as session:
                result = exchange([os.getcwd(), job])
                while isinstance(result, dict):
                    result = exchange(session.handle(result["host"]))
                worker.stdin.close()
                if worker.wait():
                    raise RuntimeError(
                        f"nested engine stopped with {worker.returncode}"
                    )
                return result[0]
        finally:
            if worker.poll() is None:
                worker.kill()


def run(engine, payload, command):
    """Serve one invocation in an isolated host, writing the Rust listing."""
    model, listing, args, root = json.loads(payload)
    try:
        job = {
            "source": read_source(model),
            "options": {
                "filename": os.path.relpath(model),
                "allow_exec": True,
                "allow_file_io": True,
                "io_root": root,
                "gams_args": args,
                "listing": True,
                "output": "summary",
            },
        }
        result = _execute(engine, job, Launcher(command, root))
        if "unsupported" in result or "listing" not in result:
            print(result.get("unsupported", "missing nested listing"), file=sys.stderr)
            return UNSUPPORTED
        text = result["listing"]
        Path(listing).write_text(text, encoding="utf-8")
        if "error" in result:
            print(
                "OpenGAMS Error:", text.removeprefix("**** ").rstrip(), file=sys.stderr
            )
            return 2
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print("Nested engine error:", exc, file=sys.stderr)
        return UNSUPPORTED
