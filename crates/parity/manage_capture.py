"""Record a private, trusted MANAGE project without editing the Python engine.

Only use a separate project copy. Each source invocation gets a copy of
its inputs including the artifacts made by earlier steps. No model data,
paths, file names or values go to the parity report.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from controlled import SCRATCH, host_io, scratch
from output_files import retain
from reference import REFERENCE, ROOT, Oracle, solve, state
from run import hashes

from opengams.manage import runner


def capture(work, scenarios):
    work = work.resolve()
    project = (work / "manage").resolve()
    if work == ROOT or ROOT in work.parents or project.parent != work:
        raise ValueError("Use a private working directory and a separate project copy")
    REFERENCE.check_cache(work)
    private = work / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    if private.is_symlink() or private.stat().st_mode & 0o077:
        raise ValueError("The private capture directory must have mode 0700")
    count = 0

    class Capture(Oracle):
        def _record(self, record):
            started = time.perf_counter()
            self.history.append(solve(record))
            self.record_time += time.perf_counter() - started
            return super()._record(record)

        def run_source(self, source):
            nonlocal count
            count += 1
            base = Path(self.base_dir).resolve()
            if project not in base.parents:
                raise ValueError("MANAGE workspace is outside the private project")
            self.history = []
            self.record_time = 0.0
            arguments = dict(self.gams_args or {})
            if any(k.lstrip("-").lower() == "scrdir" for k in arguments):
                raise ValueError("This capture requires an implicit scratch directory")
            arguments["scrdir"] = SCRATCH
            job = {
                "source": source,
                "managed_io": True,
                "options": {
                    "gams_args": arguments,
                    "filename": self.filename,
                    "solver": self.forced_solver,
                    "allow_exec": self.allow_exec,
                    "allow_file_io": self.allow_file_io,
                },
            }
            folder = out / f"job-{count:03}"
            folder.mkdir()
            shutil.copytree(base, folder / "inputs")
            before = hashes(base)
            # MANAGE tightens its convergence targets in a callback after
            # model generation. These are inputs from the host, separate
            # from the GAMS program and the reference solution.
            tighten = runner._with_tight_sam_options
            targets = {}

            def tightened(problem, **settings):
                result = tighten(problem, **settings)
                options = result.options["ipopt_options"]
                targets[problem.model_name.lower()] = {
                    k: options[k] for k in ("tol", "constr_viol_tol")
                }
                return result

            with (
                scratch(base),
                host_io(base),
                patch.object(self, "gams_args", arguments),
                patch.object(runner, "_with_tight_sam_options", tightened),
            ):
                start = time.perf_counter()
                ctx = super().run_source(source)
                duration = (
                    time.perf_counter() - start - self.observation - self.record_time
                )
            if targets:
                job["options"]["ipopt_tolerances"] = targets
            job["system_inputs"] = self.system_inputs
            job["solve_times"] = self.solve_times
            (folder / "job.json").write_text(json.dumps(job))
            output = {"solves": self.history, "state": state(ctx)}
            if self.before is not None:
                output["before"] = self.before
            after = hashes(base)
            changed = {
                k: after.get(k)
                for k in before.keys() | after.keys()
                if after.get(k) != before.get(k)
            }
            if changed:
                retain(work, base, changed)
                output["files"] = changed
            with gzip.open(folder / "expected.gz", "wt", compresslevel=2) as stream:
                encoder = json.JSONEncoder(
                    allow_nan=False, ensure_ascii=False, separators=(",", ":")
                )
                for item in encoder.iterencode([output, duration]):
                    stream.write(item.replace(str(base), "<work>"))
            (folder / "seconds").write_text(str(duration))
            self.before = None
            self.history.clear()
            print(f"Recorded program {count}, {duration:.3f} seconds", flush=True)
            return ctx

    with tempfile.TemporaryDirectory(dir=private) as temp:
        out = Path(temp) / "recording"
        out.mkdir()
        (out / "reference.json").write_text(
            json.dumps({"commit": REFERENCE.commit, "version": REFERENCE.version})
        )
        with patch.object(runner, "GAMSRuntime", Capture):
            result = runner.run_project(
                project,
                country="GHA",
                to_year=2050,
                scenarios=scenarios,
                trust_model=True,
                jobs=1,
            )
        if result.status != "completed" or not count:
            raise RuntimeError(f"Reference run did not complete ({result.status})")
        # A failed run cannot overwrite the last good inputs.
        dest = private / "manage"
        if dest.exists():
            dest.rename(private / f"older-{time.time_ns()}")
        out.rename(dest)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--scenarios", default="none,numtest")
    parser.add_argument(
        "--trust-model",
        action="store_true",
        required=True,
        help="Run the trusted copy in WORK/manage with the Python reference",
    )
    args = parser.parse_args()
    capture(args.work, tuple(s.strip() for s in args.scenarios.split(",") if s.strip()))
