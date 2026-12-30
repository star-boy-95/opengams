"""Opt-in Python services for an ogrun job.

Only call this module on trusted input. An embedded section runs arbitrary
code with the host's permissions. The engine requests sections explicitly
and supplies a lazy, read-only view of its data for each one.
"""

from __future__ import annotations

import functools
import math
import os
from pathlib import Path

from crates import nested
from opengams.errors import NotSupportedError, OpenGAMSError, SourceError
from opengams.gdx.connect import run_block
from opengams.gdx.exchange import LoadItem
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, fold_label, is_eps, is_na
from opengams.lang.embedded import EmbeddedPython, PythonGlobals
from opengams.lang.external import (
    _gams_command,
    _is_program,
    _redirect,
    ignore_case,
    run_command,
    start_command,
)
from opengams.lang.preprocessor import scratch_dir

SPECIAL = {"NA": NA, "UNDF": UNDF, "EPS": EPS, "INF": math.inf, "-INF": -math.inf}


def unpack(x):
    return SPECIAL[x] if isinstance(x, str) else x


def pack(x):
    if math.isnan(x):
        return "NA" if is_na(x) else "UNDF"
    if math.isinf(x):
        return "INF" if x > 0 else "-INF"
    return "EPS" if is_eps(x) else float(x)


def record(kind, value, convert):
    if kind == "set":
        return value
    if kind == "par":
        return convert(value)
    return tuple(convert(x) for x in value)


def write(target, symbol, mode, check):
    return {
        "target": target,
        "source": symbol.name,
        "kind": symbol.kind,
        "dim": symbol.dim,
        "subtype": symbol.subtype,
        "replace": None if not mode else mode == "replace",
        "strict": None if not check else check == "checked",
        "records": [
            [key, record(symbol.kind, value, pack)]
            for key, value in symbol.records.items()
        ],
    }


def find_file(name, *, compile=False):
    # At execution time tools report a file as the program wrote it.
    path = name.replace("\\", os.sep)
    path = os.path.abspath(path) if compile else os.path.join(os.curdir, path)
    path = ignore_case(path)
    return path if path and os.path.isfile(path) else None


class Session:
    """One namespace per program. Symbol data remain in the Rust process."""

    def __init__(self, ask, *, launcher=None):
        self.launcher = launcher
        self.ask = ask
        self.shared = PythonGlobals()
        self.runtime = None
        self.paused = None
        self.jobs = {}

    def _job(self, action, handle):
        # Never pass a request's number to the operating system. The child
        # object must have been registered in this particular session.
        child = self.jobs.get(handle)
        if child is None or action not in ("jobstatus", "jobkill", "jobterminate"):
            return {"unsupported": "unknown job or job operation"}
        code = child.poll()
        if isinstance(child, nested.Child) and code == nested.UNSUPPORTED:
            return {"unsupported": "unsupported nested model"}
        if code is not None:
            return {"code": code}
        if action == "jobkill":
            child.kill()
        elif action == "jobterminate":
            child.terminate()
        return {"running": True}

    def close(self):
        """Reap children at the end of an isolated host session."""
        for child in self.jobs.values():
            if child.poll() is None:
                child.kill()
            child.wait()
        self.jobs.clear()

    def names(self):
        return self.request["names"].copy()

    def symbol(self, name, records=True):
        info = self.ask({"get": name, "records": records})
        if info is None:
            return None
        info["records"] = {
            tuple(key): record(info["kind"], value, unpack)
            for key, value in info["records"]
        }
        return GdxSymbol(**info)

    def root(self, name):
        symbol = self.symbol(name, False)
        return (symbol.alias_of if symbol and symbol.kind == "alias" else name).lower()

    def handle(self, request):
        self.request = request
        self.find_file = functools.partial(
            find_file, compile=request.get("compile", False)
        )
        self.log = []
        self.labels = set(request.get("labels") or ())
        try:
            if "job" in request:
                return self._job(request["job"], request["pid"])
            if "command" in request or "start" in request:
                background = "start" in request
                command = request["start" if background else "command"]
                cwd = str(Path.cwd())
                plain, target = _redirect(command, cwd)
                if _is_program(plain, "gams", "gams.exe"):
                    parsed = _gams_command(plain, cwd, self.find_file)
                    if self.launcher is None:
                        return {
                            "unsupported": "nested model execution needs a Rust job"
                        }
                    child = self.launcher.start(
                        parsed, target, request["env"], background
                    )
                    if not background:
                        return child
                elif background:
                    child = start_command(command, cwd, request["env"], self.find_file)
                else:
                    code, output = run_command(command, cwd, request["env"], self.find_file)
                    return {"code": code, "output": output}
                self.jobs[child.pid] = child
                return {"pid": child.pid}
            writes, changes = self._run()
            return {
                "writes": [write(*item) for item in writes],
                "env": changes,
                "log": self.log,
            }
        except OpenGAMSError as exc:
            unsupported = isinstance(exc, NotSupportedError)
            offset = getattr(exc, "embedded_line", None) or 0
            if unsupported and request["compile"]:
                offset = 0
            return {
                "error": exc.message if isinstance(exc, SourceError) else str(exc),
                "kind": type(exc).__name__,
                "offset": offset,
            }

    def _run(self):
        r = self.request
        lang = r["language"].lower()
        outputs = [LoadItem(**item) for item in r["outputs"]]
        cwd = str(Path.cwd())
        if lang == "connect":
            writes = run_block(
                r["body"], self, cwd, self.find_file, self.log.append, r["env"]
            )
            names = {self.root(x[0]) for x in writes}
            for item in outputs:
                if self.root(item.target) not in names:
                    raise OpenGAMSError(
                        f"{item.target!r} is listed after the Connect code, but no GAMSWriter wrote it"
                    )
            return writes, {}
        if not lang and not r["compile"]:
            if self.paused is None:
                raise OpenGAMSError(
                    "continueEmbeddedCode without a preceding pauseEmbeddedCode"
                )
            session = self.paused
        else:
            if lang != "python":
                raise NotSupportedError(
                    f"Embedded code for {r['language'] or 'an unnamed language'} is not supported"
                )
            if not r["compile"] and self.runtime is None:
                self.runtime = self.shared.for_run()
            session = EmbeddedPython(
                self,
                cwd,
                scratch_dir(),
                log=self.log.append,
                find_file=self.find_file,
                default_merge=r["default_merge"] or None,
                shared=self.shared if r["compile"] else self.runtime,
                is_label=None
                if r["compile"]
                else lambda k: fold_label(k) in self.labels,
            )
        changes = session.run(r["body"], r["env"], args=r["arguments"])
        writes = session.outputs(outputs, r["implicit"])
        if r["pause"]:
            self.paused = session
        elif self.paused is session:
            self.paused = None
        return writes, changes
