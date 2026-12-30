"""Run a trusted MANAGE project through ogrun, one program per step.

The unaltered application stages inputs, discovers the new GDX files,
validates solve summaries, builds reports and hands outputs to later steps.
No file from an earlier Python run is installed in that workspace.
Without --compare this uses real clocks and takes no parity snapshots.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unittest.mock import patch

from controlled import SCRATCH, scratch
from output_files import retain
from reference import REFERENCE
from observations import without_notes
from run import ROOT, Runner, classify, hashes, metrics, private_reference, report

from opengams.ir import ModelStatus, SolveStatus
from opengams.manage import runner


def summary(record, *, step):
    """Add the application's names to a native report. Keep failed attempts."""
    out = dict(record.result)
    out.update(
        model_status=ModelStatus(out["model_status_code"]).name,
        solve_status=SolveStatus(out["solve_status_code"]).name,
        num_infes=out["primal_violations"],
        auxiliary=step != "data"
        and out["year"] is None
        and not out["model_name"].lower().startswith("cge"),
        step=step,
        message=out.get("message", ""),
    )
    return out


def targets(step, project):
    """MANAGE's per-step tighter convergence settings for SAM models."""
    names = ("*",) if step == "data" else ("hpd", "sam", "sambal", "sam_balance")
    return {
        name: {
            "tol": project.sam_tol,
            "constr_viol_tol": project.sam_constr_viol_tol,
        }
        for name in names
    }


def changed(before, after):
    return {
        k: after.get(k)
        for k in before.keys() | after.keys()
        if after.get(k) != before.get(k)
    }


def update_report(work, observations):
    """Only publish aggregate comparisons from a completed workflow."""
    if not observations:
        raise ValueError("No observations")
    rows = []
    for i, o in enumerate(observations, 1):
        if o["invocation"] != i or o.get("status") not in {
            "equal",
            "different",
            "unsupported",
        }:
            raise ValueError("Missing or out-of-order integrated observation")
        if o["status"] == "equal" and (o["before"] is False or not o["files"]):
            raise ValueError("Inconsistent observation")
        if o.get("user") not in {
            None,
            "equal",
            "different",
            "unsupported",
            "alternate",
        }:
            raise ValueError("Invalid user comparison")
        claims = o.get("claims")
        if claims is not None and (
            not isinstance(claims, dict)
            or claims.keys() != {"wrong", "incumbents", "stronger", "negative"}
            or not all(type(count) is int and count >= 0 for count in claims.values())
        ):
            raise ValueError("Only aggregate solve claim counts may be reported")
        rows.append(
            {
                "name": f"step-{i:03}",
                "status": o["status"],
                "reference": o["reference"],
                "engine": o["engine"],
                "integrated": True,
                "user": o.get("user"),
                "claims": o.get("claims"),
                "before_difference": (
                    None if o["before"] is None else "" if o["before"] else "different"
                ),
            }
        )
    with NamedTemporaryFile("w", dir=work, prefix="flow-", delete=False) as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    Path(stream.name).replace(work / "manage.jsonl")
    report(work)


def workflow(args):
    """Apply the adapter only within this serial, isolated CLI invocation."""
    args.work = args.work.resolve()
    args.bin = args.bin.resolve()
    project = (args.work / "manage").resolve()
    if project.parent != args.work or ROOT in project.parents or not project.is_dir():
        raise ValueError("Use a separate WORK/manage project copy outside the checkout")
    private = args.work / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    if private.is_symlink() or private.stat().st_mode & 0o077:
        raise ValueError("The private run directory must have mode 0700")
    recording = args.compare.resolve() if args.compare else None
    if args.report and (
        not recording
        or ROOT in recording.parents
        or recording.name != "manage"
        or recording.parent.name != "private"
    ):
        raise ValueError("--report requires --compare WORK/private/manage")
    if recording:
        REFERENCE.check_recording(recording)
    if recording and not (recording / "job-001" / "expected.gz").is_file():
        raise ValueError("Supply the capture directory WORK/private/manage")
    engine = Runner(release_on_reply=bool(recording))
    observations = []
    step_args = {}
    execute = runner._execute_step

    def execute_step(**kwargs):
        if kwargs.get("custom_solve_wrapper") is not None:
            raise ValueError("No external solver callbacks in a native run")
        step_args.update(kwargs)
        return execute(**kwargs)

    class Native:
        def __init__(
            self,
            *,
            solve_callback,
            record_solve,
            base_dir,
            filename,
            forced_solver,
            gams_args,
            allow_exec,
            allow_file_io,
        ):
            self.record_solve = record_solve
            self.base = Path(base_dir).resolve()
            self.opts = {
                "filename": filename,
                "solver": forced_solver,
                "allow_exec": allow_exec,
                "allow_file_io": allow_file_io,
                "gams_args": dict(gams_args or {}),
            }

        def run_source(self, source):
            if project not in self.base.parents:
                raise ValueError("Step workspace outside the private project")
            index = len(observations) + 1
            step = step_args["step_name"]
            opts = self.opts
            options = targets(step, step_args["project"])
            if recording:
                folder = recording / f"job-{index:03}"
                job = json.loads((folder / "job.json").read_text())
                expected_options = job["options"].copy()
                convergence = expected_options.pop("ipopt_tolerances", {})
                opts["gams_args"]["scrdir"] = SCRATCH
                if source != job["source"] or opts != expected_options:
                    raise ValueError(
                        f"Different source or host options at invocation {index}"
                    )
                for model, target in convergence.items():
                    if options.get(model, options.get("*")) != target:
                        raise ValueError(
                            f"Different convergence targets at invocation {index}"
                        )
                # No model values, symbols or files are ever read from the
                # reference for use in the run. Only exogenous measurements.
                opts.update(
                    system_inputs=job["system_inputs"], solve_times=job["solve_times"]
                )
                before = hashes(self.base)
            opts.update(
                ipopt_tolerances=options,
                io_root=str(self.base),
                output="replay" if recording else "summary",
            )
            with (
                contextlib.chdir(self.base),
                scratch(self.base) if recording else contextlib.nullcontext(),
            ):
                out, seconds = engine.run(
                    args,
                    {"source": source, "options": opts},
                    trusted=True,
                    managed_io=bool(recording),
                )
            for kind in ("error", "unsupported"):
                if kind in out:
                    raise RuntimeError(
                        f"Invocation {index}, {kind} at line {out[kind].get('line')}"
                    )
            without_notes(out)
            reads = out.pop("values_read")
            if recording:
                reports = [s.pop("report") for s in out["solves"]]
                logs = out["state"]["log"]
            else:
                reports = out["solves"]
                logs = out["log"]
            for item in reports:
                # The original collector calls summarize_solve_record and
                # _evaluate_record on each item, then applies its normal
                # supersession policy at the end of the step.
                self.record_solve(SimpleNamespace(problem=None, result=item))
            observation = {
                "invocation": index,
                "engine": seconds,
                "solves": len(reports),
            }
            if recording:
                files = changed(before, hashes(self.base))
                if files:
                    retain(recording.parent.parent, self.base, files)
                    out["files"] = files
                expected, ref_seconds = private_reference(folder / "inputs", out)
                status, _ = classify(expected, out)
                detail = {}
                metrics(expected, out, detail, recording.parent.parent)
                strict = detail["before_difference"]
                claims = detail["claims"]
                observation.update(
                    user=detail["user"],
                    claims={k: len(v) for k, v in claims.items()} if claims else None,
                    reference=ref_seconds,
                    status=status,
                    before=None if strict is None else strict == "",
                    files=expected.get("files", {}) == files,
                )
            observations.append(observation)
            print(json.dumps(observation), flush=True)
            return SimpleNamespace(log=logs, values_read=reads)

    def report_failure(problem, result, sam):
        return f"reported model status {result['model_status_code']} and solver status {result['solve_status_code']}."

    started = time.perf_counter()
    try:
        with (
            patch.object(runner, "_execute_step", execute_step),
            patch.object(runner, "GAMSRuntime", Native),
            patch.object(runner, "summarize_solve_record", summary),
            patch.object(runner, "_solver_report", report_failure),
        ):
            result = runner.run_project(
                project,
                country="GHA",
                to_year=2050,
                scenarios=tuple(
                    s.strip() for s in args.scenarios.split(",") if s.strip()
                ),
                trust_model=True,
                jobs=1,
            )
    finally:
        engine.close()
    wall = time.perf_counter() - started
    if result.status != "completed" or not observations:
        raise RuntimeError(f"Workflow stopped with status {result.status}")
    if recording and len(observations) != len(
        list(recording.glob("job-*/expected.gz"))
    ):
        raise RuntimeError("The reference made a different number of invocations")
    print(f"Workflow completed in {wall:.3f}s", flush=True)
    if recording and args.report:
        update_report(recording.parent.parent, observations)
    if recording and any(o["status"] != "equal" for o in observations):
        raise SystemExit("One or more integrated observations differ")
    return observations


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--scenarios", default="none,numtest")
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--bin", type=Path, default=ROOT / "target/release/ogrun")
    parser.add_argument(
        "--trust-model",
        action="store_true",
        required=True,
        help="Permit file I/O, embedded code and shell commands in the trusted project",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        help="Directory from manage_capture.py, for full parity mode",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Update the MANAGE row after a full controlled comparison",
    )
    workflow(parser.parse_args())
