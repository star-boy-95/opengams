"""Command-line interface for OpenGAMS."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any, Optional

from opengams._version import __version__
from opengams.errors import OpenGAMSError
from opengams.gdx.ogdx import context_to_ogdx_dict, save_ogdx
from opengams.lang.external import read_source
from opengams.lang.parser import parse_gams
from opengams.lang.runtime import ExecutionContext, GAMSRuntime
from opengams.models import get_library_model_source, list_library_models
from opengams.reporting.listing import context_to_dict, generate_listing
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.solvers.registry import DEFAULT_REGISTRY
from opengams.studio.server import _program_needs_full_execution


def _parse_param_overrides(raw_params: list[str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    for item in raw_params:
        if "=" not in item:
            raise OpenGAMSError(f"Invalid --param format {item!r}; expected name=value or name.idx=value")
        lhs, rhs = item.split("=", 1)
        lhs_clean = lhs.strip()
        if not lhs_clean:
            raise OpenGAMSError(f"Invalid --param format {item!r}; missing parameter name")
        try:
            val = float(rhs.strip())
        except ValueError as exc:
            raise OpenGAMSError(f"Invalid numeric value for --param {item!r}") from exc
        if not math.isfinite(val):
            raise OpenGAMSError(f"Invalid non-finite numeric value for --param {item!r}")
        if "." in lhs_clean:
            pname, idx = lhs_clean.split(".", 1)
            pname_low = pname.strip().lower()
            idx_low = idx.strip().lower()
            if not pname_low or not idx_low:
                raise OpenGAMSError(f"Invalid --param format {item!r}; expected name.idx=value")
            existing = overrides.get(pname_low)
            if existing is not None and not isinstance(existing, dict):
                raise OpenGAMSError(f"Conflicting scalar and indexed --param overrides for {pname_low!r}")
            overrides.setdefault(pname_low, {})[idx_low] = val
        else:
            pname_low = lhs_clean.lower()
            existing = overrides.get(pname_low)
            if isinstance(existing, dict):
                raise OpenGAMSError(f"Conflicting scalar and indexed --param overrides for {pname_low!r}")
            overrides[pname_low] = val
    return overrides


def _parse_gams_args(raw_args: Optional[list[str]]) -> dict[str, str]:
    args: dict[str, str] = {}
    for item in raw_args or []:
        name, sep, value = item.partition("=")
        if not sep or not name.lstrip("-").strip():
            raise OpenGAMSError(f"Invalid --gams-arg format {item!r}; expected option=value or --name=value")
        args[name.strip()] = value
    return args


def _source_options(args: argparse.Namespace, path: Path) -> dict[str, Any]:
    """Preprocessor options shared by run, check and export."""
    gams_args = _parse_gams_args(args.gams_arg)
    base_dir = Path(next((v for k, v in gams_args.items() if k.lower() == "curdir"), path.parent)).resolve()
    model = path.parent.resolve() / path.name  # a link keeps its own name
    return {
        "base_dir": str(base_dir),
        "filename": os.path.relpath(model, base_dir) if model.drive == base_dir.drive else str(model),
        "allow_exec": args.allow_exec,
        "gams_args": gams_args,
    }


def _validate_param_overrides(overrides: dict[str, Any], ctx: ExecutionContext) -> None:
    if not overrides:
        return
    unknown = [name for name in overrides if name not in ctx.params]
    if unknown:
        available = ", ".join(sorted(ctx.params.keys())) or "(none)"
        names_str = ", ".join(repr(n) for n in unknown)
        raise OpenGAMSError(
            f"Unknown parameter(s) in --param: {names_str}. Available parameters: {available}"
        )


def _cmd_run(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    overrides = _parse_param_overrides(args.param or [])
    rt = GAMSRuntime(
        forced_solver=args.solver,
        param_overrides=overrides,
        **_source_options(args, path),
    )
    try:
        ctx = rt.run_source(read_source(str(path)))
        _validate_param_overrides(overrides, ctx)
    except OpenGAMSError as exc:
        if args.lst:  # a background run has no other place for its error
            Path(args.lst).write_text(f"**** {exc}\n", encoding="utf-8")
        raise
    need_stdout_listing = not args.json and not args.quiet
    if args.lst or need_stdout_listing:
        listing = generate_listing(ctx)
        if args.lst:
            Path(args.lst).write_text(listing, encoding="utf-8")
    else:
        listing = None
    if args.ogdx:
        save_ogdx(ctx, args.ogdx)

    if args.json:
        print(json.dumps(context_to_dict(ctx), indent=2))
    elif need_stdout_listing:
        print(listing)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    rt = GAMSRuntime(check_only=True, **_source_options(args, path))
    ctx = rt.run_source(read_source(str(path)))
    print(f"Syntax & instantiation OK: {path.name}")
    print(f"  Sets: {len(ctx.sets)}, Parameters: {len(ctx.params)}, Variables: {len(ctx.vars)}, Equations: {len(ctx.eqs)}")
    for sr in ctx.solves:
        p = sr.problem
        goal = f" {p.sense.value} {p.objective_var}" if p.objective_var else ""
        print(
            f"  Model {p.model_name!r} ({p.problem_type.value.upper()}{goal}): "
            f"{p.num_vars} vars ({p.num_discrete_vars} discrete), {p.num_eqs} eqs, {p.num_nonzeros} nonzeros"
        )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    overrides = _parse_param_overrides(args.param or [])
    options = _source_options(args, path)
    program = parse_gams(read_source(str(path)), **options)

    fmt = args.format.lower()
    check_only = fmt != "json" and not _program_needs_full_execution(program)

    rt = GAMSRuntime(
        forced_solver=getattr(args, "solver", None),
        param_overrides=overrides,
        check_only=check_only,
        **options,
    )
    ctx = rt.run_program(program)
    _validate_param_overrides(overrides, ctx)

    if fmt == "json":
        out_text = json.dumps(context_to_ogdx_dict(ctx), indent=2)
    else:
        if not ctx.solves:
            print("Error: model file contains no Solve statement to export", file=sys.stderr)
            return 1
        prob = ctx.solves[-1].problem
        out_text = export_cplex_lp(prob) if fmt == "lp" else export_mps(prob)

    if args.output:
        Path(args.output).write_text(out_text, encoding="utf-8")
        print(f"Exported {fmt.upper()} to {args.output}")
    else:
        print(out_text)
    return 0


def _cmd_solvers(args: argparse.Namespace) -> int:
    solvers = DEFAULT_REGISTRY.list_solvers()
    if args.json:
        print(json.dumps(solvers, indent=2))
        return 0
    print(f"{'SOLVER':<12} {'STATUS':<12} {'TYPES':<20} DESCRIPTION")
    print("-" * 80)
    for s in solvers:
        status = "available" if s["available"] else "not installed"
        types = ", ".join(s["supported_types"])  # type: ignore[arg-type]
        print(f"{s['name']:<12} {status:<12} {types:<20} {s['description']}")
    return 0


def _cmd_library(args: argparse.Namespace) -> int:
    action = args.lib_action
    if action == "list":
        models = list_library_models()
        print(f"{'NAME':<15} {'TYPE':<6} {'CATEGORY':<20} DESCRIPTION")
        print("-" * 80)
        for m in models:
            print(f"{m['name']:<15} {m['type']:<6} {m['category']:<20} {m['description']}")
        return 0

    if not args.name:
        print("Error: please provide a model name (run `opengams library list` to see available models)", file=sys.stderr)
        return 1

    src = get_library_model_source(args.name)
    if action == "show":
        print(src)
        return 0
    if action == "run":
        rt = GAMSRuntime(forced_solver=args.solver)
        ctx = rt.run_source(src)
        print(generate_listing(ctx))
        return 0
    return 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from opengams.doctor import run_doctor

    report = run_doctor(
        manage=args.manage,
        target_dir=Path(args.target_dir) if args.target_dir else None,
        run_smoke=not args.no_smoke,
        min_free_mb=args.min_free_mb,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_text())
    ready = report.ready_for_manage if args.manage else report.ok
    return 0 if ready else 1


def _cmd_studio(args: argparse.Namespace) -> int:
    from opengams.studio.server import run_studio_server

    run_studio_server(
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        allow_remote=args.allow_remote,
        allowed_hosts=args.allowed_host,
    )
    return 0


def _add_source_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-exec",
        action="store_true",
        help="Permit $call to run shell commands from the model file (only for sources you trust)",
    )
    parser.add_argument(
        "--gams-arg",
        action="append",
        metavar="NAME=VALUE",
        help="GAMS option (--gams-arg optdir=opt) or double-dash parameter (--gams-arg=--n=5); repeatable",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opengams",
        description="OpenGAMS — Open-Source General Algebraic Modeling System",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"opengams {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Compile and solve a .gms model file")
    p_run.add_argument("file", help="Path to .gms model file")
    p_run.add_argument("--solver", default=None, help="Solver backend (auto, simplex, bnb, auglag, minlp, mcp, highs, scipy, scip, clarabel, glpk, ipopt, bonmin)")
    p_run.add_argument("--lst", default=None, help="Write GAMS-style .lst listing to path")
    p_run.add_argument("--ogdx", default=None, help="Write OGDX JSON results to path")
    p_run.add_argument("--json", action="store_true", help="Print structured JSON output instead of listing")
    p_run.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress the .lst listing printed to stdout (still writes --lst/--ogdx; --json still emits JSON)",
    )
    p_run.add_argument("--param", action="append", help="Override scalar/parameter (e.g. --param f=120)")
    _add_source_options(p_run)
    p_run.set_defaults(func=_cmd_run)

    p_chk = sub.add_parser("check", help="Parse and instantiate a .gms file without solving")
    p_chk.add_argument("file", help="Path to .gms model file")
    _add_source_options(p_chk)
    p_chk.set_defaults(func=_cmd_check)

    p_exp = sub.add_parser("export", help="Export a .gms model to LP, MPS, or OGDX JSON format")
    p_exp.add_argument("file", help="Path to .gms model file")
    p_exp.add_argument("--format", choices=["lp", "mps", "json"], default="lp")
    p_exp.add_argument("-o", "--output", default=None, help="Output file path")
    p_exp.add_argument("--solver", default=None, help="Solver backend (used for multi-solve or OGDX JSON export)")
    p_exp.add_argument("--param", action="append", help="Override scalar/parameter (e.g. --param f=120)")
    _add_source_options(p_exp)
    p_exp.set_defaults(func=_cmd_export)

    p_slv = sub.add_parser("solvers", help="List built-in and detected external solvers")
    p_slv.add_argument("--json", action="store_true")
    p_slv.set_defaults(func=_cmd_solvers)

    p_doc = sub.add_parser("doctor", help="Check Python, solvers, Excel support, permissions, and smoke solves")
    p_doc.add_argument(
        "--manage",
        action="store_true",
        help="Require full MANAGE workflow dependencies (IPOPT and openpyxl)",
    )
    p_doc.add_argument(
        "--dir",
        dest="target_dir",
        default=None,
        metavar="PATH",
        help="Directory to check for disk space and write permissions (default: current directory)",
    )
    p_doc.add_argument("--no-smoke", action="store_true", help="Skip built-in LP and IPOPT NLP smoke solves")
    p_doc.add_argument("--json", action="store_true", help="Print structured diagnostic report as JSON")
    p_doc.add_argument(
        "--min-free-mb",
        type=int,
        default=500,
        help="Minimum required free disk space in MB (default: 500)",
    )
    p_doc.set_defaults(func=_cmd_doctor)

    p_lib = sub.add_parser("library", help="Browse and run built-in GAMS Model Library examples")
    p_lib.add_argument("lib_action", choices=["list", "show", "run"])
    p_lib.add_argument("name", nargs="?", default=None, help="Model name (e.g. trnsport, knapsack, portfolio)")
    p_lib.add_argument("--solver", default=None)
    p_lib.set_defaults(func=_cmd_library)

    p_stu = sub.add_parser("studio", help="Launch OpenGAMS Studio & MIRO interactive Web IDE")
    p_stu.add_argument("--host", default="127.0.0.1")
    p_stu.add_argument("--port", type=int, default=8765)
    p_stu.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_stu.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow binding Studio to a non-loopback network interface",
    )
    p_stu.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Additional allowed Host header value(s) for remote Studio access (repeatable)",
    )
    p_stu.set_defaults(func=_cmd_studio)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Show what put_utility, execute and solver notices log while a program runs
    logging.basicConfig(format="%(message)s", stream=sys.stderr)
    logging.getLogger("opengams").setLevel(logging.INFO)
    try:
        return args.func(args)
    except (OpenGAMSError, FileNotFoundError, RecursionError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"OpenGAMS Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
