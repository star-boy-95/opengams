"""OpenGAMS — Open-source General Algebraic Modeling System."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from opengams._version import __version__

if TYPE_CHECKING:
    from opengams.api import Container, Equation, Model, Parameter, Set, Sum, Variable, exp, log, sqr, sqrt
    from opengams.ir import ModelStatus, OptimizationProblem, ProblemType, SolveResult, SolveStatus
    from opengams.lang.context import ExecutionContext
    from opengams.lang.runtime import GAMSRuntime
    from opengams.reporting.listing import context_to_dict, generate_listing
    from opengams.solvers.registry import DEFAULT_REGISTRY, solve_problem

__all__ = [
    "__version__",
    "Container",
    "Set",
    "Parameter",
    "Variable",
    "Equation",
    "Model",
    "Sum",
    "exp",
    "log",
    "sqrt",
    "sqr",
    "GAMSRuntime",
    "ExecutionContext",
    "OptimizationProblem",
    "SolveResult",
    "SolveStatus",
    "ModelStatus",
    "ProblemType",
    "DEFAULT_REGISTRY",
    "solve_problem",
    "generate_listing",
    "context_to_dict",
    "run_gams",
]

# Loaded on first use: a program that runs in the Rust engine needs little of it.
_MODULES = {
    "opengams.api": ("Container", "Equation", "Model", "Parameter", "Set", "Sum", "Variable", "exp", "log", "sqr", "sqrt"),
    "opengams.ir": ("ModelStatus", "OptimizationProblem", "ProblemType", "SolveResult", "SolveStatus"),
    "opengams.lang.context": ("ExecutionContext",),
    "opengams.lang.runtime": ("GAMSRuntime",),
    "opengams.reporting.listing": ("context_to_dict", "generate_listing"),
    "opengams.solvers.registry": ("DEFAULT_REGISTRY", "solve_problem"),
}
_HOME = {name: module for module, names in _MODULES.items() for name in names}
_SUBMODULES = ("api", "errors", "gdx", "ir", "lang", "reporting", "solvers")


def __getattr__(name: str) -> Any:
    if name in _HOME:
        value = getattr(import_module(_HOME[name]), name)
    elif name in _SUBMODULES:
        value = import_module(f"{__name__}.{name}")
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


def run_gams(
    source: str,
    solver: str | None = None,
    base_dir: str = ".",
    param_overrides: dict | None = None,
    check_only: bool = False,
    allow_file_io: bool = True,
    allow_exec: bool = False,
    gams_args: dict[str, str] | None = None,
    filename: str | None = None,
) -> ExecutionContext:
    """Convenience helper to parse and execute GAMS (.gms) source code.

    ``ctx.solves`` of the result keeps the model and the results of every solve. For a program with thousands of solves,
    use ``GAMSRuntime(record_solve=function)``, which hands each one over as it ends and keeps none.

    Files are read from ``base_dir``. A folder in ``gams_args``, such as ``curdir``, only fills ``%gams.curdir%``.
    """
    from opengams.lang.session import Runtime, given_folders

    given = given_folders(gams_args or {})
    if given:
        import logging
        import os

        for name, folder in given.values():
            if os.path.realpath(os.path.join(base_dir, folder)) != os.path.realpath(base_dir):
                logging.getLogger("opengams").warning(
                    "%s=%s does not change where files are read; run_gams reads them from base_dir=%s", name, folder, base_dir)
    rt = Runtime(
        forced_solver=solver,
        base_dir=base_dir,
        param_overrides=param_overrides,
        check_only=check_only,
        allow_file_io=allow_file_io,
        allow_exec=allow_exec,
        gams_args=gams_args,
        filename=filename,
    )
    return rt.run_source(source)
