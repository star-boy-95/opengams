"""Select a whole-program interpreter. Python is always the default."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from opengams._version import __version__
from opengams.errors import NotSupportedError, OpenGAMSError


def select():
    mode = os.environ.get("OPENGAMS_BACKEND", "python").strip().lower()
    if mode == "python":
        return mode, None
    if mode not in ("rust", "auto"):
        raise OpenGAMSError("OPENGAMS_BACKEND must be python, rust or auto")
    try:
        import opengams_fast as engine

        if (
            getattr(engine, "ABI_VERSION", None) != 3
            or getattr(engine, "__version__", None) != __version__
        ):
            raise ImportError("incompatible opengams-fast version or ABI")
    except (ImportError, OSError) as exc:
        if mode == "rust":
            raise OpenGAMSError(
                f"Rust engine unavailable. Install opengams-fast=={__version__} ({exc})"
            ) from exc
        fallback(f"Rust engine unavailable: {exc}")
        return mode, None
    return mode, engine


# These checks avoid unnecessary work. The speculative worker never gets a
# command host, even for an effect introduced by an include or substitution.
_EXTERNAL = re.compile(
    r"\b(?:execute(?:_async|tool)?|put_utilit(?:y|ies)|(?:on)?embeddedcode|shell|stdin)\b|\$call",
    re.IGNORECASE,
)
# Only the speculative route can skip these matches. It has no command
# host even if preprocessing changes the meaning of the source later.
_SAFE_AUTO = re.compile(
    r"""^\*[^\n]*|\bput_utilit(?:y|ies)\s+(['"])(?:log|msg|msglog|gdxin|gdxout)\1\s*/""",
    re.IGNORECASE | re.MULTILINE,
)
_FILES = re.compile(
    r"[$%]|\b(?:files?|put\w*|execute_\w+|embeddedcode|execute)\b", re.IGNORECASE
)


def fallback(reason, line=0, filename=None):
    where = f"{filename or '<input>'}:{line or '?'}"
    print(
        " ".join(f"OpenGAMS auto {where} using Python ({reason})".split()),
        file=sys.stderr,
    )


def verification_limit(engine):
    if engine.HAS_MPFR:
        return ""
    return "Bundled MPFR/GMP unavailable. Reinstall opengams-fast or use OPENGAMS_BACKEND=python."


def _decode(raw):
    reply = json.loads(raw)
    if not isinstance(reply, dict) or not any(
        k in reply for k in ("error", "unsupported", "state", "log")
    ):
        raise OpenGAMSError("Invalid Rust worker reply")
    return reply


def invoke(engine, payload, directory, *, reusable=False):
    from opengams import _native_client

    roots = [str(Path(p).resolve().parents[1]) for p in (__file__, engine.__file__)]
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve().with_name("_native_worker.py")),
        *roots,
    ]
    try:
        if threading.current_thread() is threading.main_thread():
            if reusable:
                return _native_client.request(command, payload.encode(), _decode)
            _native_client.close()
        proc = subprocess.run(
            command,
            cwd=directory,
            input=payload.encode(),
            capture_output=True,
            check=False,
        )
        if proc.returncode:
            raise OpenGAMSError(
                f"Rust worker failed ({proc.returncode}): {proc.stderr.decode(errors='replace')}"
            )
        return _decode(proc.stdout)
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"Rust worker failed: {exc}") from exc


def run(rt, source, *, manage_targets=None, on_report=None):
    mode, engine = select()
    if engine is None:
        return None
    callbacks = (rt.solve_callback or rt.record_solve) and manage_targets is None
    if callbacks or any(
        (
            rt.ctx.names,
            rt.ctx.sets,
            rt.ctx.params,
            rt.ctx.vars,
            rt.ctx.eqs,
            rt.ctx.models,
            rt.ctx.source,
        )
    ):
        reason = "custom callbacks" if callbacks else "continuing runtime"
        if mode == "auto":
            fallback(reason, filename=rt.filename)
            return None
        raise NotSupportedError(f"Rust engine unsupported: {reason}")
    scan = source
    if mode == "auto":
        scan = _SAFE_AUTO.sub(lambda m: " " * len(m[0]), source)
    external = _EXTERNAL.search(scan)
    if mode == "auto" and external:
        fallback(
            "external effect", source.count("\n", 0, external.start()) + 1, rt.filename
        )
        return None
    direct = (
        mode == "rust"
        and rt.allow_exec
        and bool(external or re.search(r"[%]|\$\w*include", source, re.IGNORECASE))
    )
    io = rt.allow_file_io and bool(direct or _FILES.search(source))
    opts = {
        "filename": os.fspath(rt.filename) if rt.filename else None,
        "check_only": rt.check_only,
        "allow_file_io": io,
        "allow_exec": io and rt.allow_exec,
        "attach_host": direct,
        "solver": rt.forced_solver,
        "io_root": str(Path(rt.base_dir).resolve()) if io else None,
        "max_passes": None if math.isinf(rt.max_passes) else int(rt.max_passes),
        "gams_args": dict(rt.gams_args or {}),
        "output": "summary" if on_report else "detailed",
        "ipopt_tolerances": manage_targets or {},
        "param_overrides": {
            k: [
                [list(key) if isinstance(key, tuple) else key, x]
                for key, x in v.items()
            ]
            if isinstance(v, dict) and any(isinstance(key, tuple) for key in v)
            else v
            for k, v in rt.param_overrides.items()
        },
    }
    reusable = (
        not io
        and not direct
        and not re.search(r"heapsize|solve|[$%]", source, re.IGNORECASE)
        and threading.current_thread() is threading.main_thread()
    )
    try:
        payload = json.dumps({"source": source, "options": opts}, allow_nan=False)
    except (ValueError, TypeError) as exc:
        if mode == "auto":
            fallback(f"unsupported input: {exc}", filename=rt.filename)
            return None
        raise NotSupportedError(f"Rust engine unsupported input: {exc}") from exc
    from opengams._native_results import context, diagnostic

    if io and not direct:
        from opengams._native_files import publish, snapshot

        root = Path(rt.base_dir).resolve()
        with tempfile.TemporaryDirectory() as folder:
            stage = Path(folder).resolve()
            try:
                before = snapshot(root, stage)
            except OSError as exc:
                if mode == "auto":
                    fallback(exc, filename=rt.filename)
                    return None
                raise NotSupportedError(
                    f"Rust engine cannot stage model files: {exc}"
                ) from exc
            opts["original_root"] = str(root)
            opts["io_root"] = str(stage)
            payload = json.dumps({"source": source, "options": opts}, allow_nan=False)
            out = invoke(engine, payload, stage)
            if "error" in out or "unsupported" not in out:
                try:
                    publish(root, stage, before)
                except OSError as exc:
                    raise OpenGAMSError(f"Cannot publish Rust outputs: {exc}") from exc
    else:
        out = invoke(
            engine,
            payload,
            rt.base_dir if io else None,
            reusable=reusable,
        )
    if "unsupported" in out and "error" not in out:
        gap = out["unsupported"]
        if mode == "auto":
            fallback(gap["message"], gap.get("line"), gap.get("file") or rt.filename)
            return None
        if gap["message"].startswith(
            ("IPOPT unavailable", "nonlinear verification needs system MPFR")
        ):
            gap["message"] = verification_limit(engine) or gap["message"]
        raise diagnostic(gap, unsupported=True)
    if on_report:
        for report in out["solves"]:
            on_report(report)
    if "error" in out:
        raise diagnostic(out["error"])
    if on_report:
        rt.ctx.log = out["log"]
        rt.ctx.values_read = out["values_read"]
    else:
        rt.ctx = context(out, rt)
    return rt.ctx
