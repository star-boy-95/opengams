"""Measure exclusive OpenGAMS wall times without changing normal execution."""

from __future__ import annotations

import argparse
import json
import platform
import threading
from collections import Counter
from contextlib import ExitStack
from functools import wraps
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import opengams
from opengams import __version__, cli, run_gams
from opengams.gdx import binary
from opengams.lang import parser, runtime
from opengams.lang.external import read_source
from opengams.manage import provenance, runner
from opengams.models import MODELS_DIR, get_library_model_source, list_library_models
from opengams.solvers import clarabel, duality, ipopt, mcp, minlp, mip, nlp, registry, scip, simplex

PHASES = (
    "preprocess", "parse", "data_calibration", "inter_solve", "instantiate",
    "compile_tape", "solve", "verify", "confirm_minimum", "gdx_io",
    "reporting", "other",
)


class Profile:
    def __init__(self):
        self.seconds = dict.fromkeys(PHASES, 0.0)
        self.calls = dict.fromkeys(PHASES, 0)
        self.steps = []
        self.solvers = Counter()
        self.owner = threading.get_ident()
        self.phase = "other"

    def switch(self, phase):
        now = perf_counter()
        self.seconds[self.phase] += now - self.since
        self.phase, self.since = phase, now

    def wrap(self, func, phase):
        @wraps(func)
        def timed(*args, **kwargs):
            # Async grid workers overlap the caller. Attribute only caller wall time.
            if threading.get_ident() != self.owner:
                return func(*args, **kwargs)
            previous = self.phase
            self.switch(phase)
            self.calls[phase] += 1
            try:
                result = func(*args, **kwargs)
                if phase == "solve":
                    self.solvers[result.solver_name] += 1
                return result
            finally:
                self.switch(previous)

        return timed

    def program(self, run):
        @wraps(run)
        def timed(*args, **kwargs):
            # Only the final gap after a solve belongs to reporting.
            outer = self.last_solve
            self.last_solve = None
            previous = self.phase
            self.switch("data_calibration")
            try:
                return run(*args, **kwargs)
            finally:
                self.switch(previous)
                if self.last_solve is not None:
                    tail = self.seconds["inter_solve"] - self.last_solve
                    self.seconds["inter_solve"] -= tail
                    self.seconds["reporting"] += tail
                self.last_solve = outer

        return timed

    def solve_statement(self, solve):
        @wraps(solve)
        def timed(*args, **kwargs):
            result = solve(*args, **kwargs)
            self.switch("inter_solve")
            self.last_solve = self.seconds["inter_solve"]
            return result

        return timed

    def step(self, func):
        @wraps(func)
        def timed(**kwargs):
            self.switch(self.phase)
            start = self.since
            before = self.seconds.copy()
            calls = self.calls.copy()
            solvers = self.solvers.copy()
            try:
                return func(**kwargs)
            finally:
                self.switch(self.phase)
                self.steps.append({
                    "name": kwargs["step_name"], "solvers": self.solvers - solvers,
                    "wall_seconds": self.since - start,
                    "seconds": {k: self.seconds[k] - before[k] for k in PHASES},
                    "calls": {k: self.calls[k] - calls[k] for k in PHASES},
                })

        return timed

    def measure(self, name, run):
        rt = runtime.GAMSRuntime
        with ExitStack() as stack:
            def hook(obj, method, phase):
                stack.enter_context(patch.object(obj, method, self.wrap(getattr(obj, method), phase)))

            hook(parser, "preprocess_gams", "preprocess")
            hook(runtime, "parse_gams", "parse")
            hook(rt, "instantiate_model", "instantiate")
            hook(rt, "_run_solver", "solve")
            hook(rt, "_exec_gdx", "gdx_io")
            hook(binary.GdxFile, "__init__", "gdx_io")
            hook(binary.GdxFile, "load", "gdx_io")
            hook(binary, "_write", "gdx_io")
            hook(ipopt._Session, "confirm_minimum", "confirm_minimum")
            try:
                from opengams.solvers.nlsystem import CompiledNLSystem
            except ModuleNotFoundError as exc:
                if exc.name != "numpy":
                    raise
            else:
                hook(CompiledNLSystem, "__init__", "compile_tape")
            for module in (registry, ipopt, mcp, simplex, duality, nlp, mip, minlp, scip, clarabel):
                for check in ("verify_primal_feasibility", "solves_mcp", "misjudged_rows",
                              "check_constant_rows", "confirm"):
                    if hasattr(module, check):
                        hook(module, check, "verify")
            hook(provenance, "compute_max_residual", "verify")
            hook(provenance, "row_violations", "verify")
            hook(runner, "_invoke_reports", "reporting")
            hook(cli, "generate_listing", "reporting")
            hook(cli, "context_to_dict", "reporting")
            hook(cli, "save_ogdx", "gdx_io")
            stack.enter_context(patch.object(runner, "_execute_step", self.step(runner._execute_step)))
            stack.enter_context(patch.object(rt, "run_program", self.program(rt.run_program)))
            stack.enter_context(patch.object(rt, "_exec_solve", self.solve_statement(rt._exec_solve)))
            self.last_solve = None
            self.since = start = perf_counter()
            result = run()
            self.switch("other")
            return {
                "name": name, "wall_seconds": self.since - start, "solvers": self.solvers,
                "seconds": self.seconds, "calls": self.calls, "steps": self.steps,
            }, result


def benchmark(name, source, solver=None):
    report, ctx = Profile().measure(name, lambda: run_gams(source, solver=solver))
    if not ctx.solves or not all(rec.result.is_optimal for rec in ctx.solves):
        raise RuntimeError(f"{name} did not solve successfully")
    return report


def builtin():
    steps = [benchmark(m["name"], get_library_model_source(m["name"])) for m in list_library_models()]
    return {
        "name": "builtin", "steps": steps,
        "solvers": sum((row["solvers"] for row in steps), Counter()),
        "wall_seconds": sum(row["wall_seconds"] for row in steps),
        **{key: {p: sum(row[key][p] for row in steps) for p in PHASES}
           for key in ("seconds", "calls")},
    }


def markdown(report):
    rows = [report, *report["steps"]]
    lines = [
        f"## OpenGAMS {report['version']} phase profile (wall seconds)",
        "",
        f"Python {report['python']} on {report['platform']}",
        "",
        "| Phase | " + " | ".join(row["name"].replace("|", "\\|") for row in rows) + " |",
        "|---|" + "---:|" * len(rows),
    ]
    for phase in PHASES:
        lines.append(f"| {phase} | " + " | ".join(f"{row['seconds'][phase]:.6f}" for row in rows) + " |")
    solvers = [", ".join(f"{s} × {n}" for s, n in row["solvers"].items()) for row in rows]
    lines.append("| Solvers | " + " | ".join(solvers) + " |")
    lines.append("| Total | " + " | ".join(f"{row['wall_seconds']:.6f}" for row in rows) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.epilog = "For a single model, supply the .gms path followed by optional opengams run arguments."
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--builtin", action="store_true", help="Profile all library models")
    target.add_argument("--synthetic", action="store_true", help="Run the three-year CNS benchmark with IPOPT")
    target.add_argument("--manage", metavar="PROJECT", help="Forward remaining options to opengams manage run")
    parser.add_argument("--json-out", type=Path, default=Path("profile.json"))
    parser.add_argument("--markdown-out", type=Path, default=Path("profile.md"))
    args, extra = parser.parse_known_args(argv)
    if not (args.builtin or args.synthetic or args.manage or extra):
        parser.error("provide a .gms file or select a benchmark")
    if extra and (args.builtin or args.synthetic):
        parser.error(f"unexpected benchmark arguments: {extra}")

    def check_paths(*paths):
        protected = [Path(p) for p in paths if p]
        for output in (args.json_out, args.markdown_out):
            for other in protected:
                if output.resolve() == other.resolve() or (
                    output.exists() and other.exists() and output.samefile(other)
                ):
                    parser.error(f"choose a separate report path for {output} (conflicts with {other})")
            protected.append(output)

    status = 0
    if args.builtin:
        check_paths(*(MODELS_DIR / f"{m['name']}.gms" for m in list_library_models()))
        report = builtin()
    elif args.synthetic:
        path = Path(__file__).resolve().parent / "benchmarks" / "synthetic.gms"
        check_paths(path)
        report = benchmark("synthetic", read_source(str(path)), "ipopt")
    else:
        command = ["manage", "run", args.manage] if args.manage else ["run", "--quiet"]
        options = cli.build_parser().parse_args(command + extra)
        if args.manage:
            check_paths(Path(args.manage) / "project.json", options.sam)
        else:
            check_paths(options.file, options.lst, options.ogdx)
        name = "manage" if args.manage else Path(options.file).name
        report, status = Profile().measure(name, lambda: cli.main(command + extra))

    report.update(
        version=__version__, python=platform.python_version(),
        opengams_path=str(Path(opengams.__file__).resolve()),
        platform=platform.system() + " " + platform.machine(), exit_code=status,
    )
    args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    args.markdown_out.write_text(markdown(report), encoding="utf-8")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
