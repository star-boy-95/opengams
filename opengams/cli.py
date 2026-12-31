"""Command-line interface for OpenGAMS."""

from __future__ import annotations

import argparse
import errno
import gc
import json
import logging
import math
import os
import shlex
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from itertools import islice
from pathlib import Path
from typing import Any, Iterable, Optional

from opengams._version import __version__
from opengams.errors import CallOptionError, OpenGAMSError, Terminated, naming
from opengams.gdx.context import unload
from opengams.gdx.model import fold_label
from opengams.gdx.ogdx import context_to_ogdx_dict, save_ogdx
from opengams.lang.external import _NO_EFFECT, _SHORT, _STATEMENTS, read_source
from opengams.lang.session import Runtime, given_folders
from opengams.models import get_library_model_source, list_library_models
from opengams.reporting.listing import context_to_dict, generate_listing


class _OutputClosed(Exception):
    """The reader of our stdout has left, as in `opengams run big.gms | head`."""


def _pieces(text: str | Iterable[str]) -> Iterable[str]:
    """Those of a long text, which would need much memory in one."""
    return (text,) if isinstance(text, str) else text


def _in_batches(pieces: Iterator[str]) -> Iterator[str]:
    """Many short texts as fewer long ones."""
    while batch := "".join(islice(pieces, 10_000)):
        yield batch


def _write_listing(path: str, listing: str | Iterable[str], end: str = "") -> None:
    with open(path, "w", encoding="utf-8") as file:
        file.writelines(_pieces(listing))
        file.write(end)


def _print_result(text: str | Iterable[str], end: str = "\n") -> None:
    """Print to stdout and flush, so that a closed pipe is known to be ours and not, say, a solver's."""
    try:
        for piece in _pieces(text):
            try:
                print(piece, end="")
            except UnicodeEncodeError as exc:
                print(piece.encode(exc.encoding, "replace").decode(exc.encoding), end="")
        print(end=end, flush=True)
    except OSError as exc:
        closed = isinstance(exc, BrokenPipeError)
        if sys.platform == "win32" and exc.errno == errno.EINVAL:  # a closed pipe on Windows, but also other errors of a file
            with suppress(OSError, ValueError):
                closed = stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
        # Drop what could not be written, or Python fails again when it flushes at exit
        with suppress(Exception), open(os.devnull, "wb") as devnull:  # stdout may have no file descriptor
            os.dup2(devnull.fileno(), sys.stdout.fileno())
        if closed:
            raise _OutputClosed from exc
        raise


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
            hint = ". Use a decimal point, for example 1.25." if "," in rhs else ""
            raise OpenGAMSError(f"Invalid numeric value for --param {item!r}{hint}") from exc
        if not math.isfinite(val):
            raise OpenGAMSError(f"Invalid non-finite numeric value for --param {item!r}")
        if "." in lhs_clean:
            pname, idx = lhs_clean.split(".", 1)
            pname_low = pname.strip().lower()
            idx_low = fold_label(idx.strip())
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
        args.pop(name.strip(), None)  # the last of several counts, also among the names of one option
        args[name.strip()] = value
    return args


def _option_name(name: str) -> str:
    """One name for both that a call option may have; it may follow a dash or a slash."""
    name = (name[1:] if name[0] in "-/" else name).strip().lower()
    return {"pw": "pagewidth", "s": "save", "fsave": "save", "r": "restart"}.get(name) or _SHORT.get(name, name)


def _call_option(options: dict[str, Any], name: str, value: str) -> str | None:
    """Check an initial option and set it for the Python engine. The Rust engine takes it from the call itself.
    Model statements can override it. The name comes back if only the program can know it."""
    from opengams.ir import ProblemType
    from opengams.lang.runtime import OPTION_NUMBERS, check_number

    if name in {"user1", "user2", "user3", "user4", "user5"}:
        return  # read as %gams.user1% etc.
    if name in {"curdir", "libincdir", "optdir", "scrdir"}:
        if not value.strip():
            raise OpenGAMSError(f"--gams-arg {name} needs a folder name")
        return
    if name == "digit":
        if value.lower() not in ("on", "off"):
            raise OpenGAMSError("--gams-arg digit expects on or off")
        return
    if name in {"save", "restart"}:
        raise OpenGAMSError(f"--gams-arg {name} is unsupported. Use option savepoint=1 and execute_loadpoint "
                            "for solution levels, or execute_unload and execute_load for data.")
    if name == "solver" or name in set(ProblemType):
        if not value.strip():
            raise OpenGAMSError(f"--gams-arg {name} expects a solver name. Run opengams solvers.")
        if value.lower() != "default":
            options[name] = value.lower()
        return
    if name in {"iterlim", "reslim", "optcr", "optca", "nodlim", "threads", "holdfixed", "savepoint",
                "decimals", "dispwidth", "forlim", "pagewidth"}:
        try:
            number = float(value)
        except ValueError:
            raise OpenGAMSError(f"--gams-arg {name} expects a number. Use a decimal point, for example 1.25.") from None
        limits = (True, 72, 32767) if name == "pagewidth" else OPTION_NUMBERS[name]
        checked = check_number(name, number, limits, f"--gams-arg {name}", 0)
        if name != "pagewidth":
            options[name] = checked
        return
    if name in _NO_EFFECT:
        print(f"Notice: --gams-arg {name} has no effect in OpenGAMS.", file=sys.stderr)
        return
    if name in _STATEMENTS:
        return  # the engine checks it, or says that it has no effect
    if name in ("gdx", "output"):
        alternative = "--ogdx results.gdx" if name == "gdx" else "--lst results.lst"
        raise OpenGAMSError(f"Unsupported --gams-arg {name!r}. Use {alternative}.")
    # A custom name is valid if the program or a file it includes reads %gams.name%.
    return name


def _source_options(args: argparse.Namespace, path: Path) -> dict[str, Any]:
    """Preprocessor options shared by run, check and export."""
    gams_args = _parse_gams_args(args.gams_arg)
    given = given_folders(gams_args)
    current = Path(given["curdir"][1] if "curdir" in given else path.parent).resolve()
    base_dir = current
    if "workdir" in given:
        name, folder = given["workdir"]
        base_dir = (current / folder).resolve()
        gams_args[name] = str(base_dir)
        if args.allow_exec and base_dir != current:
            logging.getLogger("opengams").warning(
                "%s=%s: OpenGAMS also runs the commands of $call and execute there; GAMS runs them in curDir", name, folder)
    if not base_dir.is_dir():
        option = "workdir" if "workdir" in given else "curdir"
        raise OpenGAMSError(f"Invalid {option} {base_dir}: choose an existing working folder")
    model = path.parent.resolve() / path.name  # a link keeps its own name
    options: dict[str, Any] = {}
    custom = [key for name, value in gams_args.items() if not name.startswith("--")
              and _call_option(options, key := _option_name(name), value)]
    return {
        "first_options": options,
        "cli_options": custom,
        "base_dir": str(base_dir),
        "filename": os.path.relpath(model, base_dir) if model.drive == base_dir.drive else str(model),
        "allow_exec": args.allow_exec,
        "gams_args": gams_args,
    }


def _check_output(output: Optional[str], model: Path) -> None:
    if output and os.path.exists(output) and os.path.samefile(output, model):
        raise OpenGAMSError(f"Refusing to overwrite the model file with output: {output}")


@contextmanager
def _port_errors(port: int) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        denied = getattr(exc, "winerror", None) == 10013  # Windows says so if another program holds the port for itself
        if exc.errno != errno.EADDRINUSE and not denied:
            raise
        raise OpenGAMSError(f"Port {port} is already in use{' or reserved by Windows' if denied else ''}; choose another with --port") from exc


def _cmd_run(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    _check_output(args.lst, path)
    _check_output(args.ogdx, path)
    overrides = _parse_param_overrides(args.param or [])
    rt = Runtime(
        forced_solver=args.solver,
        param_overrides=overrides,
        **_source_options(args, path),
    )
    need_stdout_listing = not args.json and not args.quiet
    listing: Optional[str | Iterable[str]] = None
    source = read_source(str(path))
    try:
        if args.json or args.ogdx:
            rt.keep_listing = bool(args.lst or need_stdout_listing)
            rt.keep_solves = args.json
            ctx = rt.run_source(source)
            if rt.keep_listing:
                listing = generate_listing(ctx) if rt.listed is None else rt.listed
        else:
            listing, _ = rt.listing(source, bool(args.lst or need_stdout_listing))
    except CallOptionError:
        raise  # Keep the listing of the last run.
    except OpenGAMSError as exc:
        # What the Rust engine wrote before the error
        listing = getattr(exc, "listing", "") or listing or ""
        if not listing and (args.lst or need_stdout_listing) and (rt.ctx.solves or rt.ctx.displays):
            listing = generate_listing(rt.ctx)
        if args.lst:
            _write_listing(args.lst, listing, f"**** {exc}\n")
        if listing and need_stdout_listing:
            _print_result(listing, end="")
        raise
    if args.lst:
        _write_listing(args.lst, listing)
    if args.ogdx:
        with naming(args.ogdx):
            if args.ogdx.lower().endswith(".gdx"):
                unload(ctx, args.ogdx, ctx.labels)
            else:
                save_ogdx(ctx, args.ogdx)

    if args.json:
        _print_result(_in_batches(json.JSONEncoder(indent=2).iterencode(context_to_dict(ctx))))
    elif need_stdout_listing:
        _print_result(listing)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    rt = Runtime(check_only=True, param_overrides=_parse_param_overrides(args.param or []), **_source_options(args, path))
    source = read_source(str(path))
    if args.allow_exec:
        print("Check with --allow-exec can run compile-time commands such as $call and write files. "
              "Use a copy of the project.", file=sys.stderr)
    ctx = rt.run_source(source)
    _print_result(f"Syntax & instantiation OK: {path.name}")
    _print_result(f"  Sets: {len(ctx.sets)}, Parameters: {len(ctx.params)}, Variables: {len(ctx.vars)}, Equations: {len(ctx.eqs)}")
    for sr in ctx.solves:
        p = sr.problem
        goal = f" {p.sense.value} {p.objective_var}" if p.objective_var else ""
        _print_result(
            f"  Model {p.model_name!r} ({p.problem_type.value.upper()}{goal}): "
            f"{p.num_vars} vars ({p.num_discrete_vars} discrete), {p.num_eqs} eqs, {p.num_nonzeros} nonzeros"
        )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    _check_output(args.output, path)
    if args.format == "json" and str(args.output).lower().endswith(".gdx"):
        raise OpenGAMSError("export writes OGDX JSON, not binary GDX: use `opengams run --ogdx file.gdx`, or a .json name")
    overrides = _parse_param_overrides(args.param or [])
    source = read_source(str(path))
    fmt = args.format.lower()
    rt = Runtime(
        forced_solver=getattr(args, "solver", None),
        param_overrides=overrides,
        **_source_options(args, path),
    )
    if fmt == "json":
        ctx = rt.run_source(source)
        out_text = json.dumps(context_to_ogdx_dict(ctx), indent=2)
    else:
        from opengams._backend import export

        out_text, _ = export(rt, source, fmt)
        if out_text is None:
            print("Error: model file contains no Solve statement to export", file=sys.stderr)
            return 1

    if args.output:
        Path(args.output).write_text(out_text, encoding="utf-8")
        _print_result(f"Exported {fmt.upper()} to {args.output}")
    else:
        _print_result(out_text)
    return 0


def _cmd_solvers(args: argparse.Namespace) -> int:
    from opengams._backend import solvers as offered

    engine, solvers = offered()
    if args.json:
        _print_result(json.dumps(solvers, indent=2))
        return 0
    if engine:
        _print_result(f"Engine: {engine}\n")
    _print_result(f"{'SOLVER':<12} {'STATUS':<12} {'TYPES':<20} DESCRIPTION")
    _print_result("-" * 80)
    for s in solvers:
        status = "available" if s["available"] else "not installed"
        types = ", ".join(s["supported_types"])  # type: ignore[arg-type]
        _print_result(f"{s['name']:<12} {status:<12} {types:<20} {s['description']}")
    return 0


def _cmd_library(args: argparse.Namespace) -> int:
    action = args.lib_action
    if action == "list":
        models = list_library_models()
        _print_result(f"{'NAME':<15} {'TYPE':<6} {'CATEGORY':<20} DESCRIPTION")
        _print_result("-" * 80)
        for m in models:
            _print_result(f"{m['name']:<15} {m['type']:<6} {m['category']:<20} {m['description']}")
        return 0

    if not args.name:
        print("Error: please provide a model name (run `opengams library list` to see available models)", file=sys.stderr)
        return 1

    src = get_library_model_source(args.name)
    if action == "show":
        _print_result(src)
        return 0
    if action == "run":
        rt = Runtime(forced_solver=args.solver)
        _print_result(rt.listing(src)[0])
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
        _print_result(json.dumps(report.to_dict(), indent=2))
    else:
        _print_result(report.format_text())
    ready = report.ready_for_manage if args.manage else report.ok
    return 0 if ready else 1


def _cmd_studio(args: argparse.Namespace) -> int:
    from opengams.studio.server import run_studio_server

    with _port_errors(args.port):
        run_studio_server(
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
            allow_remote=args.allow_remote,
            allowed_hosts=args.allowed_host,
        )
    return 0


def _parse_csv_items(raw: str, *, flag: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not items:
        raise OpenGAMSError(f"{flag} must include at least one non-empty item")
    return items


def _command_line(words: list[str]) -> str:
    """The words as a line to paste into the terminal, with quotes where a name has spaces."""
    return subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)


def _cmd_manage_setup(args: argparse.Namespace) -> int:
    from opengams.manage.setup import setup_project

    scenarios = _parse_csv_items(args.scenarios, flag="--scenarios") if args.scenarios is not None else None
    cfg = setup_project(
        args.project_dir,
        archive_path=args.archive,
        source_dir=args.source_dir,
        country=args.country,
        start_year=args.start_year,
        end_year=args.to_year,
        scenarios=scenarios,
        solver=args.solver,
        skip_preflight=args.skip_preflight,
        force=args.force,
    )
    _print_result(f"Initialized MANAGE project: {cfg.project_dir}")
    _print_result(f"  Upstream repo:    {cfg.upstream_repo}")
    _print_result(f"  Pinned commit:    {cfg.pinned_commit}")
    _print_result(f"  Manifest SHA-256: {cfg.manifest_sha256}")
    _print_result(f"  Defaults:         country={cfg.country}, years={cfg.start_year}-{cfg.end_year}, scenarios={','.join(cfg.scenarios)}")
    _print_result(f"  Next step:        {_command_line(['opengams', 'manage', 'run', str(cfg.project_dir)])}")
    return 0


def _cmd_manage_run(args: argparse.Namespace) -> int:
    from opengams.manage.runner import ProgressEvent, run_project

    country = args.country
    to_year = args.to_year
    scenarios: Optional[tuple[str, ...]] = (
        _parse_csv_items(args.scenarios, flag="--scenarios") if args.scenarios is not None else None
    )

    run_id = ""

    def _on_progress(event: ProgressEvent) -> None:
        nonlocal run_id
        run_id = event.run_id
        if not args.json and event.message and event.event != "step_failed":
            print(f"[{event.pct:5.1f}%] {event.message}", file=sys.stderr)

    try:
        result = run_project(
            args.project_dir,
            country=country,
            to_year=to_year,
            scenarios=scenarios,
            sam_path=args.sam,
            reference_dir=args.reference_dir,
            resume_dir=args.resume,
            trust_model=args.trust_model,
            progress_callback=_on_progress,
            sam_sensitivity=args.sam_sensitivity,
            jobs=args.jobs,
            skip_preflight=args.skip_preflight,
        )
    except Terminated:
        raise
    except KeyboardInterrupt:
        if not run_id:
            print("\nStopped before the run started.", file=sys.stderr)
            return 130
        command = ["opengams", "manage", "run", args.project_dir, "--resume", os.path.join(args.project_dir, "runs", run_id)]
        words = _command_line(command)
        print(f"\nStopped. To go on with the steps that are left: {words}", file=sys.stderr)
        return 130

    overall_status = getattr(result.checks, "overall_status", None)
    if args.json:
        _print_result(json.dumps(result.to_dict(), indent=2))
    else:
        badge = overall_status or result.status.upper()
        _print_result(f"MANAGE run finished: {result.run_id} ({badge})")
        _print_result(f"  Run directory: {result.run_dir}")
        _print_result(f"  SAM:           {result.provenance['settings']['sam_read']['text']}")
        if result.baseline_gdx:
            _print_result(f"  Baseline GDX:  {result.baseline_gdx}")
        if result.artifacts is not None:
            if getattr(result.artifacts, "excel_path", None):
                _print_result(f"  Excel report:  {result.artifacts.excel_path}")
            elif getattr(result.artifacts, "csv_dir", None):
                _print_result(f"  CSV reports:   {result.artifacts.csv_dir}")
            if getattr(result.artifacts, "markdown_path", None):
                _print_result(f"  Summary MD:    {result.artifacts.markdown_path}")
            if getattr(result.artifacts, "html_path", None):
                _print_result(f"  Summary HTML:  {result.artifacts.html_path}")
        caveats = getattr(result.checks, "caveats", None) or []
        if caveats:
            _print_result(f"  Caveats ({len(caveats)}):")
            for item in caveats:
                title = getattr(item, "title", None) or str(item)
                _print_result(f"    - [{getattr(item, 'severity', 'info').upper()}] {title}")

    if result.status != "completed" or overall_status == "FAIL":
        return 1
    return 0


def _manage_project_of(path: str) -> Optional[Path]:
    """The MANAGE project that a file lies in, or None."""
    folders = Path(path).resolve().parents
    return next((f for f in folders if (f / "project.json").is_file() and (f / "model").is_dir()), None)


def _cmd_manage_sam_template(args: argparse.Namespace) -> int:
    from opengams.manage.custom_sam import SMALL_FORM, create_sam_template
    from opengams.manage.runner import create_bridge_template, reads_bridge_workbook

    project = _manage_project_of(args.output)
    if project is not None and reads_bridge_workbook(project):
        if args.sectors is not None:
            raise OpenGAMSError("MANAGE-WB has its own list of sectors: leave out --sectors.")
        print("Making a workbook from the GTAP data of the model; this takes about half a minute ...", file=sys.stderr)
        try:
            out_path, country = create_bridge_template(project, args.output, country=args.country, overwrite=args.force)
        except Terminated:
            raise
        except KeyboardInterrupt:
            print("\nStopped. No workbook was made.", file=sys.stderr)
            return 130
        _print_result(f"Created SAM workbook: {out_path}")
        _print_result(f"  It is complete and holds the GTAP data of {country}. Replace them by your own: the sheet SAM, and gdp in the")
        _print_result("  sheet defPar; then labor, GDPComposition, Energy and the other sheets that belong to your country.")
        choice = ["--country", args.country] if args.country else []
        _print_result(f"  Check after editing: {_command_line(['opengams', 'manage', 'sam-check', str(out_path)])}")
        _print_result(f"  Then run:            {_command_line(['opengams', 'manage', 'run', str(project), '--sam', str(out_path), *choice])}")
        return 0

    sectors = _parse_csv_items(args.sectors if args.sectors is not None else "agr,ind,srv", flag="--sectors")
    country = args.country or "NEW"
    out_path = create_sam_template(args.output, country_code=country, sectors=sectors, overwrite=args.force)
    _print_result(f"Created SAM workbook template: {out_path}")
    _print_result(f"  Country: {country} | Sectors: {', '.join(sectors)}")
    if project is None:
        _print_result(f"  {SMALL_FORM}")
    else:
        _print_result(f"  Validate after editing: {_command_line(['opengams', 'manage', 'sam-check', str(out_path)])}")
    return 0


def _cmd_manage_sam_check(args: argparse.Namespace) -> int:
    from opengams.manage.runner import check_sam_for_model

    project = _manage_project_of(args.sam_file)
    report = check_sam_for_model(args.sam_file, project, balance_tol=args.balance_tol)
    if args.json:
        _print_result(json.dumps(report.to_dict(), indent=2))
    else:
        _print_result(report.format_text())
    return 0 if report.valid else 1


def _cmd_manage_ui(args: argparse.Namespace) -> int:
    from opengams.manage.web import serve_manage_ui

    with _port_errors(args.port):
        serve_manage_ui(
            args.project_dir,
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
        )
    return 0


def _add_source_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--param", action="append", help="Override initial scalar/parameter data (e.g. --param f=120)")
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
    p_run.add_argument("--ogdx", default=None, help="Write results to path: binary GDX for .gdx, else OGDX JSON")
    p_run.add_argument("--json", action="store_true", help="Print structured JSON output instead of listing")
    p_run.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress the .lst listing printed to stdout (still writes --lst/--ogdx; --json still emits JSON)",
    )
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

    p_manage = sub.add_parser(
        "manage",
        help="Turnkey MANAGE-WB CGE project setup, execution, SAM tools, and local UI",
    )
    manage_sub = p_manage.add_subparsers(dest="manage_command", required=True)

    p_m_setup = manage_sub.add_parser("setup", help="Initialize a pinned MANAGE-WB project directory")
    p_m_setup.add_argument("project_dir", help="Target project directory to create or refresh")
    p_m_setup.add_argument(
        "--archive",
        default=None,
        help="Path to a local pinned MANAGE-WB .tar.gz/.tgz archive",
    )
    p_m_setup.add_argument("--source-dir", default=None, help="Path to a local MANAGE-WB source checkout")
    p_m_setup.add_argument("--country", default=None, help="Default country/region code (default: GHA)")
    p_m_setup.add_argument("--start-year", type=int, default=None, help="First simulated year, the one after the base year of the SAM (default: 2015)")
    p_m_setup.add_argument("--to", dest="to_year", type=int, default=None, help="Default final simulation year (default: 2050)")
    p_m_setup.add_argument(
        "--scenarios",
        default=None,
        help="Comma-separated default scenario list (default: none,numtest)",
    )
    p_m_setup.add_argument("--solver", default=None, help="Default NLP/CNS solver written to manage.toml (default: ipopt)")
    p_m_setup.add_argument("--skip-preflight", action="store_true", help="Skip preflight readiness check")
    p_m_setup.add_argument("--force", action="store_true", help="Replace model/ even if it was edited; deletes all of it, also a .git folder")
    p_m_setup.set_defaults(func=_cmd_manage_setup)

    p_m_run = manage_sub.add_parser("run", help="Run a MANAGE-WB project into a fresh immutable run folder")
    p_m_run.add_argument("project_dir", help="Path to an initialized MANAGE project directory")
    p_m_run.add_argument("--country", default=None, help="Country/region code (default: from manage.toml or GHA)")
    p_m_run.add_argument("--to", dest="to_year", type=int, default=None, help="Final simulation year (default: from manage.toml or 2050)")
    p_m_run.add_argument(
        "--scenarios",
        default=None,
        help="Comma-separated scenario names (default: from manage.toml or none,numtest)",
    )
    p_m_run.add_argument(
        "-j", "--jobs", type=int, default=1,
        help="Run up to this many scenarios or sensitivity draws at the same time (default: 1). "
             "Use 2 or more only if no scenario needs the results of another. On failure, later "
             "scenarios may have run already, and --resume runs them again.",
    )
    p_m_run.add_argument("--sam", default=None, help="Path to a SAM of your own; for MANAGE-WB a workbook as sam-template makes it")
    p_m_run.add_argument("--reference-dir", default=None, help="Directory with optional reference macro.csv / sector_output_xp.csv")
    p_m_run.add_argument("--resume", default=None, help="Resume an interrupted run directory from completed checkpoints")
    p_m_run.add_argument(
        "--trust-model",
        action="store_true",
        help="Grant execution consent for the current pinned model commit and manifest SHA-256",
    )
    p_m_run.add_argument(
        "--sam-sensitivity",
        action="store_true",
        help="Run optional deterministic flat-valley SAM sensitivity diagnostics (informational)",
    )
    p_m_run.add_argument("--skip-preflight", action="store_true", help="Skip preflight readiness check")
    p_m_run.add_argument("--json", action="store_true", help="Print structured JSON run result")
    # --jobs would otherwise make this accepted abbreviation of --json ambiguous.
    p_m_run.add_argument("--j", dest="json", action="store_true", help=argparse.SUPPRESS)
    p_m_run.set_defaults(func=_cmd_manage_run)

    p_m_tpl = manage_sub.add_parser("sam-template", help="Make an Excel SAM workbook to fill in")
    p_m_tpl.add_argument("output", help="Output .xlsx path. For MANAGE-WB: a path in your project, as PROJECT/inputs/my_sam.xlsx")
    p_m_tpl.add_argument("--country", default=None, help="Country/region code (default: that of the project, or NEW)")
    p_m_tpl.add_argument(
        "--sectors",
        default=None,
        help="Comma-separated sector codes for a model other than MANAGE-WB (default: agr,ind,srv)",
    )
    p_m_tpl.add_argument("--force", action="store_true", help="Overwrite the workbook if it exists")
    p_m_tpl.set_defaults(func=_cmd_manage_sam_template)

    p_m_chk = manage_sub.add_parser("sam-check", help="Validate a custom country SAM Excel workbook")
    p_m_chk.add_argument("sam_file", help="Path to the SAM .xls or .xlsx workbook to validate")
    p_m_chk.add_argument(
        "--balance-tol",
        type=float,
        default=None,
        help="Largest difference between row and column total (default: what a run accepts; a workbook for MANAGE-WB can only be checked more strictly)",
    )
    p_m_chk.add_argument("--json", action="store_true", help="Print structured JSON validation report")
    p_m_chk.set_defaults(func=_cmd_manage_sam_check)

    p_m_ui = manage_sub.add_parser("ui", help="Launch the dedicated local loopback-only MANAGE runner UI")
    p_m_ui.add_argument("project_dir", help="Path to an initialized MANAGE project directory")
    p_m_ui.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1)")
    p_m_ui.add_argument("--port", type=int, default=8766, help="Port number (default: 8766)")
    p_m_ui.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_m_ui.set_defaults(func=_cmd_manage_ui)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Show what put_utility, execute and solver notices log while a program runs
    logging.basicConfig(format="%(message)s", stream=sys.stderr)
    logging.getLogger("opengams").setLevel(logging.INFO)
    gc.set_threshold(200_000, 10, 10)  # large models are millions of objects; Python's default scans them all the time
    code = 0
    try:
        code = args.func(args)
        _print_result("", end="")  # flush now: at interpreter exit a closed pipe gives a message and code 120
        return code
    except _OutputClosed:
        return code or 1
    except Terminated as exc:
        print(f"OpenGAMS was ended by {exc}.", file=sys.stderr)
        return 128 + signal.Signals[str(exc)]
    except (OpenGAMSError, OSError, RecursionError, MemoryError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"OpenGAMS Error: {str(exc) or 'not enough memory'}", file=sys.stderr)
    with suppress(_OutputClosed, OSError):  # one error is enough
        _print_result("", end="")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
