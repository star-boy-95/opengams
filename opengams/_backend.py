"""Select a whole-program interpreter: Rust where opengams-fast works, otherwise Python."""

from __future__ import annotations

import json
import logging
import threading
import math
import os
import re
import shutil
import sys
from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path

from opengams._version import __version__
from opengams.errors import NotSupportedError, OpenGAMSError


ABI = 6
logger = logging.getLogger(__name__)


def choice():
    mode = chosen() or "auto"
    if mode not in ("python", "rust", "auto"):
        raise OpenGAMSError("OPENGAMS_BACKEND must be python, rust or auto")
    return mode


def chosen():
    """The setting of the user, or "" for the default."""
    return os.environ.get("OPENGAMS_BACKEND", "").strip().lower()


def absent(exc):
    """Whether opengams-fast is not installed, or is the package for computers without an engine."""
    return isinstance(exc, ModuleNotFoundError) and exc.name == "opengams_fast"


def load():
    """The installed Rust engine. An ImportError or OSError says why there is none."""
    import opengams_fast as engine

    version = getattr(engine, "__version__", None)
    if version != __version__:
        raise ImportError(
            f"opengams-fast {version} does not match OpenGAMS {__version__}"
        )
    if getattr(engine, "ABI_VERSION", None) != ABI:
        raise ImportError("opengams-fast was built for another version of OpenGAMS")
    return engine


def installed():
    """Whether there is an engine here. One that is damaged or does not fit is an error."""
    try:
        return bool(load())
    except ModuleNotFoundError as exc:
        if absent(exc):
            return False
        raise


def without_engine(reason):
    """Whether the package for computers without an engine gives this reason."""
    return "No Rust engine is installed" in reason


def advice(reason):
    package = f"opengams-fast=={__version__}"
    if without_engine(reason):  # the package is there already
        install = f"Try a newer pip (pip install --upgrade pip, then pip install --force-reinstall --no-deps {package})"
    else:
        install = f"Install opengams-fast (pip install {package})"
    return f"{install}, or set OPENGAMS_BACKEND=python"


def select():
    mode = choice()
    if mode == "python":
        return mode, None
    try:
        return mode, load()
    except (ImportError, OSError) as exc:
        if mode == "rust":
            raise OpenGAMSError(f"Rust engine unavailable ({exc}). {advice(str(exc))}") from exc
        # Many computers have no package, so the default says nothing about it.
        if chosen() or not absent(exc):
            fallback(f"Rust engine unavailable: {exc}")
        return mode, None


def fallback(reason, line=0, filename=None):
    where = f" for {filename}" if filename else ""
    where += f" line {line}" if line else ""
    print(
        " ".join(f"OpenGAMS: using Python{where} ({reason})".split()), file=sys.stderr
    )


def verification_limit(engine):
    if engine.HAS_MPFR:
        return ""
    return "The math library (MPFR/GMP) in opengams-fast could not be loaded. Reinstall opengams-fast or set OPENGAMS_BACKEND=python"


def _decode(raw):
    reply = json.loads(raw)
    if not isinstance(reply, dict) or not any(
        k in reply for k in ("error", "unsupported", "state", "log")
    ):
        raise OpenGAMSError("Unexpected reply from the Rust engine")
    return reply


def invoke(engine, payload, host=None, say=None, solved=None):
    from opengams import _native_client

    roots = [str(Path(p).resolve().parents[1]) for p in (__file__, engine.__file__)]
    worker = Path(__file__).resolve().with_name("_native_worker.py")
    try:
        return _native_client.request(
            [sys.executable, "-I", str(worker), *roots],
            payload.encode(),
            _decode,
            host,
            say,
            solved,
        )
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"The Rust engine failed: {exc}") from exc


_COMMAND = re.compile(r"execute|call|embeddedcode", re.IGNORECASE)


def _host_solvers():
    """Solvers that are installed here but unknown to the engine. Importing them would slow down every run."""
    registry = sys.modules.get("opengams.solvers.registry")
    programs = {"bonmin": "bonmin", "glpk": "glpsol"}
    return (
        ["scip"] * bool(find_spec("pyscipopt"))
        + [name for name, program in programs.items() if shutil.which(program)]
        + (registry.DEFAULT_REGISTRY.added() if registry else [])
    )


def _only_in_python(host_solvers, source, allow_exec):
    """A solver for which the program must start in Python: one that takes the place of a built-in solver, as the
    automatic choice may need it, or one that the text names beside a command, after which there is no second start."""
    registry = sys.modules.get("opengams.solvers.registry")  # without it, no solver was added
    built_in = registry.SolverRegistry()._solvers if registry else {}
    for name in host_solvers:
        if name not in ("scip", "glpk", "bonmin") and name in built_in:
            return name
        if allow_exec and _COMMAND.search(source) and re.search(rf"\b{re.escape(name)}\b", source, re.IGNORECASE):
            return name
    return None


def _instead(solver):
    """What to choose in the Rust engine."""
    return {
        "bonmin": "; choose 'minlp' instead",
        "glpk": "; choose 'highs' instead",
        "scip": "; choose 'highs' for linear, 'ipopt' for nonlinear and 'minlp' for integer nonlinear models",
    }.get(str(solver).lower(), "")


def solvers():
    """The active engine's name, or "" for Python, and the solvers that programs can use."""
    from opengams.solvers.registry import DEFAULT_REGISTRY

    listed = DEFAULT_REGISTRY.list_solvers()
    mode, engine = select()
    if engine is None:
        return "", listed
    for s in listed:
        name = s["name"]
        s["description"] = s["description"].replace("pure-Python ", "")
        if name == "highs":
            s |= {"available": engine.HAS_HIGHS, "builtin": True, "description": "HiGHS LP/MIP solver, part of opengams-fast"}
        elif name == "scipy":
            s |= {"available": engine.HAS_HIGHS, "builtin": True, "description": "The same HiGHS, called with the settings of SciPy"}
        elif name == "clarabel":
            s |= {"available": True, "builtin": True, "description": "Clarabel solver for LP and convex QCP, part of opengams-fast"}
        elif name == "ipopt":
            s["available"] = bool(os.environ.get("OPENGAMS_IPOPT_LIB")) or find_spec("opengams_ipopt") is not None
        elif not s["builtin"] and s["available"]:
            s["available"] = mode == "auto"
            s["description"] += "; only with the Python engine"
    return f"Rust {engine.__version__}" + f" (OPENGAMS_BACKEND={mode})" * bool(chosen()), listed


def check_continuation(rt):
    """Python cannot go on after Rust: the context lacks the equations'
    definitions and the random stream, so a later program could go wrong unnoticed."""
    if rt.ran_in_rust:
        raise NotSupportedError(
            "An earlier program of this GAMSRuntime ran in the Rust engine, so this one cannot run in "
            "Python. Set OPENGAMS_BACKEND=python before the first and start again"
        )


def _start(rt):
    """What the program starts from: None for nothing, False if only Python can go on."""
    from opengams._native_results import encode

    if rt.ran_in_rust and rt.carry is None:
        raise NotSupportedError(
            "A GAMSRuntime whose earlier program only wrote LP or MPS text or solve reports in the Rust "
            "engine cannot run another one"
        )
    ctx = rt.ctx
    if rt.carry is None and (ctx.source or any(eq.definition for eq in ctx.eqs.values())):
        return False
    start = encode(ctx)
    if rt.carry is not None:  # files, the seed and more, even if there is no symbol yet
        return start | {"carry": rt.carry}
    return start if start != encode(type(ctx)()) else None


def run(rt, source, *, manage_targets=None, on_report=None, annual_retry=False):
    """Run the program in Rust, or return None if Python has to run it."""
    callbacks = None
    received = []
    rt.listed = None
    if (rt.solve_callback is not None or rt.record_solve is not None) and manage_targets is None:
        from opengams._native_callbacks import Callbacks

        callbacks = Callbacks(rt)
        callbacks.received = received
    try:
        return _run(rt, source, manage_targets, on_report, annual_retry, callbacks, received)
    except MemoryError as exc:
        count = len(received)
        received.clear()
        raise OpenGAMSError(_no_memory(count)) from exc


def _no_memory(count):
    text = "Memory ran out"
    if count > 1:
        text += (
            f" after {count} solves. ctx.solves keeps the model and the results of each one. If you do not need them all, "
            "run the file with `opengams run`, which does not keep them, or take each one as it ends: "
            "GAMSRuntime(record_solve=function)"
        )
    return text


def _run(rt, source, manage_targets, on_report, annual_retry, callbacks, received):
    try:
        out = _attempt(
            rt, source, manage_targets, callbacks, talk=True, output="summary" if on_report else "detailed", packed=True,
            annual_retry=annual_retry, listing=rt.keep_listing, keep_solves=rt.keep_solves, received=received,
        )
    except KeyboardInterrupt:
        from opengams.solvers.base import give_back_import_lock

        give_back_import_lock()  # the interrupt may have come during an import in a callback
        raise
    finally:
        if callbacks:
            callbacks.close()
    if out is None:
        return None
    from opengams._native_results import context

    out["solves"] = received + out["solves"] if received else out.get("solves", [])
    if on_report:
        for report in out["solves"]:
            on_report(report)
    rt.ran_in_rust |= "state" in out or "error" not in out
    rt.reads_in_rust = set(out.get("results_read", ()))
    if "state" in out:  # also after an error, as far as the program got
        vars(rt.ctx).update(vars(context(out, rt)))
        rt.carry = out["carry"]
    elif "error" not in out:
        rt.ctx.log = out["log"]
        rt.ctx.values_read = out["values_read"]
    if callbacks:
        callbacks.finish(rt.ctx, out["solves"], out.get("error"))
    if "error" in out:
        raise _failure(out)
    rt.listed = out.get("listing")
    return rt.ctx


def _failure(out):
    """The error of a program, with the listing up to it if the caller wants one."""
    from opengams._native_results import diagnostic

    exc = diagnostic(out["error"])
    if listing := out.get("listing"):
        exc.listing = listing.removesuffix(f"**** {exc}\n")
    return exc


def _ipopt_options(given):
    """The caller's options for IPOPT as pairs. The type of a value decides which kind of option it is."""
    from opengams.solvers.base import check_ipopt_options

    check_ipopt_options(given)
    pairs = []
    for name, value in given.items() if isinstance(given, Mapping) else ():
        name = str(name)
        if name.lower() == "bound_relax_factor" or name.lower() == "max_iter" and isinstance(value, int):
            name = name.lower()  # as in the Python engine
        if not (isinstance(value, str) or type(value) is int and abs(value) < 2**31
                or type(value) is float and math.isfinite(value)):
            raise NotSupportedError(f"the value {value!r} of the IPOPT option {name} works only with the Python engine")
        pairs.append((name, value))
    return pairs


def solve(problem, solver=None):
    """Solve a finished problem in Rust, or return None if Python has to do it.

    The result is checked on the equations as the user wrote them, where the problem has them: see ``as_given``."""
    mode, engine = select()
    if engine is None:
        return None
    from opengams._native_results import diagnostic
    from opengams._native_solve import answer, program, renamed, runtime

    rt = runtime(solver)
    try:
        ipopt_options = _ipopt_options(problem.options.get("ipopt_options"))
        source = program(problem, rt)
    except NotSupportedError as exc:
        if mode == "auto":
            fallback(exc.message)
            return None
        raise NotSupportedError(f"Not supported by the Rust engine: {exc.message}") from exc
    out = _attempt(rt, source, output="detailed", ipopt_options=ipopt_options)
    if out is None:
        return None
    if "error" in out:  # its line is one of the generated program
        error = out["error"] | {"message": renamed(out["error"]["message"], problem)}
        raise diagnostic(error | {"line": 0, "col": 0, "file": None, "chain": []})
    result = answer(problem, out["solves"][-1])
    if problem.undecided or problem.doubtful:
        from opengams.solvers.registry import withhold

        withhold(problem, result)
    return result


def listing(rt, source, wanted=True):
    """The listing of the program, if it is wanted, and the names of its parameters if values were given
    for some. None if Python has to run it. The engine writes the listing, so no symbols come back."""
    out = _attempt(rt, source, talk=True, output="summary", listing=wanted, keep_solves=False)
    if out is None:
        return None
    rt.ran_in_rust = True
    if "error" in out:
        raise _failure(out)
    return out.get("listing"), out.get("params", ())


def export(rt, source, form):
    """The last model of the program as LP or MPS text, or None if it has no Solve statement, and the
    names of the program's parameters. Nothing is solved unless a later statement can depend on it."""
    out = _attempt(rt, source, talk=True, output="full", export=form)
    if out is not None:
        rt.ran_in_rust = True
        if "error" in out:
            from opengams._native_results import diagnostic

            raise diagnostic(out["error"])
        return out.get("export"), out["state"]["params"].keys()
    from opengams.lang.parser import parse_gams
    from opengams.solvers.external import export_cplex_lp, export_mps
    from opengams.studio.server import _program_needs_full_execution

    with without_repeats(rt):
        rt = rt.in_python()
        # The same parsed program is inspected and executed. Never preprocess
        # twice, as directives can already have performed writes.
        program = parse_gams(
            source, base_dir=rt.base_dir, allow_file_io=rt.allow_file_io, filename=rt.filename,
            allow_exec=rt.allow_exec, gams_args=rt.gams_args, applied=rt.first_options,
        )
        rt.check_only = not _program_needs_full_execution(program)
        ctx = rt._run_program(program)
    if not ctx.solves:
        return None, ctx.params.keys()
    write = export_cplex_lp if form == "lp" else export_mps
    return write(ctx.solves[-1].problem, ctx.full_names), ctx.params.keys()


class _Repeated(logging.Filter):
    """Drops the messages that a program has already shown, when Python runs it again from the start."""

    def __init__(self, said):
        super().__init__()
        self.said = deque(said)
        self.thread = threading.get_ident()

    def filter(self, record):
        if threading.get_ident() == self.thread and (message := record.getMessage()) in self.said:
            while self.said.popleft() != message:  # Python says it in other words or through another logger
                pass
            return False
        return True


@contextmanager
def without_repeats(rt):
    """Run Python's engine after Rust's, without showing messages twice."""
    if not rt.said_in_rust:
        yield
        return
    repeated, rt.said_in_rust = _Repeated(rt.said_in_rust), []
    talking = [logging.getLogger("opengams.lang." + name) for name in ("preprocessor", "runtime")]
    for each in talking:
        each.addFilter(repeated)
    try:
        yield
    finally:
        for each in talking:
            each.removeFilter(repeated)


def _attempt(rt, source, manage_targets=None, callbacks=None, talk=False, received=None, **options):
    """The engine's reply, or None if Python has to run the program. ``talk`` shows its messages while it runs.
    ``received`` gets the detailed record of each solve at once, which the reply then lacks.

    The engine works in the model's own folder. It parses the whole program
    before the first statement, and it can take back its own file changes
    until it asks for the first command or embedded code. If something is
    not supported before that, ``auto`` starts again in Python. After that,
    a second start would repeat the command, so it is an error.
    """
    mode, engine = select()
    if engine is None:
        return None
    from opengams.lang.external import own_scratch_dir, scratch_dir

    start = _start(rt)
    if rt.ran_in_rust:
        mode = "rust"  # Python could not go on
    host_solvers = _host_solvers()
    if callbacks and rt.solve_callback is not None:
        host_solvers = []  # its choice is the caller's
        options["callbacks"] = {"solve": True, "record": rt.record_solve is not None}
    elif callbacks:
        options["callbacks"] = {"record": True}
    if str(rt.forced_solver or "").lower() in host_solvers:
        reason = f"solver {rt.forced_solver} works only with the Python engine"
        if mode == "auto":
            fallback(reason, filename=rt.filename)
            return None
        raise NotSupportedError(f"Not supported by the Rust engine: {reason}{_instead(rt.forced_solver)}")
    if mode == "auto" and not callbacks and (name := _only_in_python(host_solvers, source, rt.allow_exec)):
        fallback(f"solver {name} works only with the Python engine", filename=rt.filename)
        return None
    if start is False:
        reason = "the program continues an earlier run of the Python engine"
        if mode == "auto":
            fallback(reason, filename=rt.filename)
            return None
        raise NotSupportedError(f"Not supported by the Rust engine: {reason}")
    opts = {
        "filename": os.fspath(rt.filename) if rt.filename else None,
        "check_only": rt.check_only,
        "cli_options": rt.cli_options,
        "allow_file_io": rt.allow_file_io,
        "allow_exec": rt.allow_exec,
        "undo": True,
        "scratch": scratch_dir() if rt.allow_file_io else None,
        "solver": rt.forced_solver,
        "host_solvers": host_solvers,
        "host_can_run": mode == "auto",
        "max_passes": None if math.isinf(rt.max_passes) else int(rt.max_passes),
        "gams_args": dict(rt.gams_args or {}),
        "ipopt_tolerances": manage_targets or {},
        "context": start,
        "param_overrides": {
            k: [
                [list(key) if isinstance(key, tuple) else key, x]
                for key, x in v.items()
            ]
            if isinstance(v, dict) and any(isinstance(key, tuple) for key in v)
            else v
            for k, v in rt.param_overrides.items()
        },
        **options,
    }
    request = {
        "job": {"source": source, "options": opts},
        "directory": str(Path(rt.base_dir).resolve()),
        "scratch": own_scratch_dir() if rt.allow_file_io else None,
        "say": talk,
        # Loading IPOPT takes time. An included file may contain a solve.
        "solver": re.search(r"solve|[$%]", source, re.IGNORECASE) is not None,
    }
    try:
        payload = json.dumps(request, allow_nan=False)
    except (ValueError, TypeError) as exc:
        if mode == "auto":
            fallback(f"unsupported input: {exc}", filename=rt.filename)
            return None
        raise NotSupportedError(f"Input not supported by the Rust engine: {exc}") from exc
    host = None
    if rt.allow_exec and rt.allow_file_io:
        from opengams._native_host import Session

        host = Session(request["directory"]).handle
    if callbacks:
        services = host

        def host(message, ask):
            if message.keys() & callbacks.REQUESTS:
                return callbacks.handle(message, ask)
            return services(message, ask)

    from opengams._native_results import store

    said = []

    def say(text, warning):
        said.append(text)
        logger.log(logging.WARNING if warning else logging.INFO, "%s", text)

    def solved(record):
        received.append(store(record))

    out = invoke(engine, payload, host, say, solved)
    if "unsupported" in out and "error" not in out:
        gap = out["unsupported"]
        instead = ""
        if gap["message"].startswith("solver "):
            instead = _instead(gap["message"][8:-1])
            gap["message"] += " works only with the Python engine"
        no_ipopt = gap["message"].startswith("IPOPT unavailable: set") and engine.HAS_MPFR
        if no_ipopt or gap["message"] == "MINLP relaxations need IPOPT":
            gap["message"] = 'IPOPT is not installed: pip install "opengams[ipopt]"'
        if mode == "auto" and out.get("restart"):
            fallback(gap["message"], gap.get("line"), gap.get("file") or rt.filename)
            rt.said_in_rust = said
            return None
        gap["message"] += instead
        if gap["message"].startswith(
            ("IPOPT unavailable", "nonlinear verification needs system MPFR")
        ):
            gap["message"] = verification_limit(engine) or gap["message"]
        if rt.ran_in_rust:
            gap["message"] += (
                ". An earlier program of this GAMSRuntime ran in the Rust engine, so Python cannot take over. "
                "Set OPENGAMS_BACKEND=python before the first program"
            )
        if mode == "auto":
            gap["message"] += (
                ". The program has already changed files or run commands, so OpenGAMS did not start it "
                "again in Python. Set OPENGAMS_BACKEND=python to run the program in Python."
            )
        from opengams._native_results import diagnostic

        raise diagnostic(gap, unsupported=True)
    return out
