"""Select a whole-program interpreter. Python is always the default."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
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
        if getattr(engine, "ABI_VERSION", None) != 2 or getattr(engine, "__version__", None) != __version__:
            raise ImportError("incompatible opengams-fast version or ABI")
    except (ImportError, OSError) as exc:
        if mode == "rust":
            raise OpenGAMSError(f"Rust engine unavailable. Install opengams-fast=={__version__} ({exc})") from exc
        return mode, None
    return mode, engine


# Conservative admission only. Even a missed spelling cannot grant a speculative
# run I/O permissions. Time-limited solves and loops must have a single budget.
_SINGLE_PASS = re.compile(
    r"[$%]|\b(?:files?|put\w*|execute\w*|embeddedcode|solve|loop|while|repeat|for|"
    r"timeelapsed|timeexec|reslim|jnow|heapsize)\b", re.IGNORECASE,
)


def verification_limit(engine):
    if engine.HAS_MPFR:
        return ""
    if sys.platform == "win32":
        return "Windows native IPOPT unavailable and no Windows directed MPFR adapter. Use OPENGAMS_BACKEND=python."
    library = "/opt/homebrew/opt/mpfr/lib/libmpfr.6.dylib" if sys.platform == "darwin" else "libmpfr.so.6"
    return f"Rust nonlinear verification needs MPFR 4 ({library} missing or incompatible). Use OPENGAMS_BACKEND=python."


def invoke(engine, payload, directory):
    # -I avoids importing code from the model directory. Use the same packages
    # as the caller, including when running from a source checkout.
    roots = [str(Path(p).resolve().parents[1]) for p in (__file__, engine.__file__)]
    command = ("import sys; sys.path[:0] = sys.argv[1:]; "
               "from opengams._native_worker import main; main()")
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", command, *roots], cwd=directory,
            input=payload.encode(), capture_output=True, check=False,
        )
        if proc.returncode:
            raise OpenGAMSError(f"Rust worker failed ({proc.returncode}): {proc.stderr.decode(errors='replace')}")
        return json.loads(proc.stdout)
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"Rust worker failed: {exc}") from exc


def run(rt, source, *, manage_targets=None, on_report=None):
    mode, engine = select()
    if engine is None:
        return None
    if mode == "auto" and (rt.allow_exec or rt.gams_args or _SINGLE_PASS.search(source)):
        return None
    if ((rt.solve_callback or rt.record_solve) and manage_targets is None) or any(
        (rt.ctx.names, rt.ctx.sets, rt.ctx.params, rt.ctx.vars, rt.ctx.eqs, rt.ctx.models, rt.ctx.source)
    ):
        if mode == "auto":
            return None
        raise NotSupportedError("Rust engine unsupported: custom callbacks or a continuing runtime")
    io = mode == "rust" and rt.allow_file_io
    opts = dict(
        filename=os.fspath(rt.filename) if rt.filename else None, check_only=rt.check_only,
        allow_file_io=io, allow_exec=io and rt.allow_exec, solver=rt.forced_solver,
        io_root=str(Path(rt.base_dir).resolve()) if io else None,
        max_passes=None if math.isinf(rt.max_passes) else int(rt.max_passes),
        gams_args=dict(rt.gams_args or {}), output="summary" if on_report else "detailed", ipopt_tolerances=manage_targets or {},
        param_overrides={
            k: [[list(key) if isinstance(key, tuple) else key, x] for key, x in v.items()]
            if isinstance(v, dict) and any(isinstance(key, tuple) for key in v) else v
            for k, v in rt.param_overrides.items()
        },
    )
    try:
        payload = json.dumps(dict(source=source, options=opts), allow_nan=False)
    except (ValueError, TypeError) as exc:
        if mode == "auto":
            return None
        raise NotSupportedError(f"Rust engine unsupported input: {exc}") from exc
    from opengams._native_results import context, diagnostic

    out = invoke(engine, payload, rt.base_dir if io else None)
    if on_report:
        for report in out["solves"]:
            on_report(report)
    if "error" in out:
        raise diagnostic(out["error"])
    if "unsupported" in out:
        if mode == "auto":
            return None
        gap = out["unsupported"]
        if gap["message"].startswith(("IPOPT unavailable", "nonlinear verification needs system MPFR")):
            gap["message"] = verification_limit(engine) or gap["message"]
        raise diagnostic(gap, unsupported=True)
    if on_report:
        rt.ctx.log = out["log"]
        rt.ctx.values_read = out["values_read"]
    else:
        rt.ctx = context(out, rt)
    return rt.ctx
