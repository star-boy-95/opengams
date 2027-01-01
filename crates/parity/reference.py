"""Observe the checkout's 0.6.3 or a clean OPENGAMS_REFERENCE_ROOT archive.

Set OPENGAMS_REFERENCE_COMMIT to require a specific full commit ID.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    # Isolated workers (-I) do not have the script directory on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import grid_clock
import reference_pin

ROOT = reference_pin.ROOT
REFERENCE = reference_pin.selected()
opengams = REFERENCE.load()

from opengams.errors import OpenGAMSError
from observations import number, solve, state


class Oracle(opengams.GAMSRuntime):
    before = None
    observation = 0.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        reads = self.system_inputs = []
        grid_clock.record(self.grid, reads)
        self.solve_times = []
        lookup = self.system.function

        def measured(name):
            entry = lookup(name)
            if name not in ("timeelapsed", "timeexec", "heapsize", "jnow") or not entry:
                return entry
            sample, arity = entry

            def read():
                value = sample()
                reads.append([name, value])
                return value

            return read, arity

        # Only record external readings, never symbol or expression results.
        self.system.function = measured
        start = self.system.start_job

        def started(job):
            # A process number is an external input. The Rust host must
            # launch its own child, observe its status and read its files.
            # Only the number visible to the model is replayed.
            start(job)
            reads.append(["jobpid", job.pid])

        self.system.start_job = started

    def _solve_results(self, job, result):
        # Durations are external clock samples. The model still computes
        # its own fields such as etSolve, including user overwrites.
        self.solve_times.append([job.generated, result.solve_time])
        return super()._solve_results(job, result)

    def _exec_solve(self, stmt):
        if self.before is None:
            start = time.perf_counter()
            self.before = state(self.ctx)
            self.observation = time.perf_counter() - start
        return super()._exec_solve(stmt)


def verifies_alternative(records, primal):
    """Check a different optimal point on the unmodified reference problem."""
    from opengams.ir import verify_primal_feasibility

    if len(records) != 1:
        return False
    record = records[0]
    p, result = record.problem, record.result
    if (
        p.problem_type.value not in {"lp", "mip", "rmip"}
        or result.model_status != 1
        or result.solve_status != 1
    ):
        return False
    if len(primal) != p.num_vars or not 0 <= p.objective_col < len(primal):
        return False
    if not all(type(v) in (float, int) and math.isfinite(v) for v in primal):
        return False
    if primal[p.objective_col] != result.objective_value or result.primal == primal:
        return False
    return verify_primal_feasibility(p, primal)[0]


def observe(job, *, trusted=False):
    options = dict(job.get("options", {}))
    if options.get("allow_exec") and not trusted:
        raise ValueError("External execution requires a separate trusted host")
    listing = options.pop("listing", False)
    if listing:
        from opengams.reporting.listing import generate_listing
    options["forced_solver"] = options.pop("solver", None)
    if options.get("param_overrides"):
        options["param_overrides"] = {
            k: {tuple(key) if isinstance(key, list) else key: val for key, val in v}
            if isinstance(v, list)
            else v
            for k, v in options["param_overrides"].items()
        }
    rt = Oracle(**options)
    start = time.perf_counter()
    error = None
    try:
        rt.run_source(job["source"])
        if listing:
            rendered = generate_listing(rt.ctx)
    except OpenGAMSError as e:
        if listing:
            # As `opengams run`, with what was finished before the error.
            before = rt.ctx.solves or rt.ctx.displays
            rendered = f"{generate_listing(rt.ctx) if before else ''}**** {e}\n"
        error = {
            "kind": type(e).__name__,
            "line": getattr(e, "line", 0),
            "col": getattr(e, "col", 0),
            "file": getattr(e, "file", None),
            "chain": getattr(e, "include_chain", ()),
            "message": getattr(e, "message", str(e)),
        }
    elapsed = time.perf_counter() - start - rt.observation
    out = {"solves": [solve(s) for s in rt.ctx.solves]}
    if listing:
        out["listing"] = rendered
    if rt.before is not None:
        out["before"] = rt.before
    if error is not None:
        out["error"] = error
        out["displays"] = state(rt.ctx)["displays"]
    else:
        out["state"] = state(rt.ctx)
    if rt.system_inputs:
        out["system_inputs"] = rt.system_inputs
    if rt.solve_times:
        out["solve_times"] = rt.solve_times
    if "verify_alternative" in job:
        out["alternative_verified"] = verifies_alternative(
            rt.ctx.solves, job["verify_alternative"]
        )
    return out, elapsed


def worker(job, trusted):
    # A model may expand the scratch path in an unquoted file
    # declaration. Both engines have to see the same directory
    # components because the declaration scan records some as names.
    if trusted and "%gams.scrdir%" in job["source"].lower():
        import tempfile

        from opengams.lang.preprocessor import use_scratch_dir

        with (
            tempfile.TemporaryDirectory(prefix="opengams-", dir=Path.cwd()) as temp,
            use_scratch_dir(temp),
        ):
            return observe(job, trusted=True)
    return observe(job, trusted=trusted)


if __name__ == "__main__":
    # Native solvers can keep a Python signal handler from running. The
    # parent enforces the deadline and owns the temporary run directory.
    import json
    import os

    with os.fdopen(os.dup(1), "w") as protocol:
        os.dup2(2, 1)
        result = worker(json.load(sys.stdin), trusted=sys.argv[1:] == ["--trusted"])
        json.dump(result, protocol, allow_nan=False)
