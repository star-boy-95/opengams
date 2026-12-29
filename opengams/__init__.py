"""OpenGAMS — Open-source General Algebraic Modeling System."""

from __future__ import annotations

from opengams import _backend as _backend
from opengams.api import Container, Equation, Model, Parameter, Set, Sum, Variable, exp, log, sqr, sqrt
from opengams.ir import ModelStatus, OptimizationProblem, ProblemType, SolveResult, SolveStatus
from opengams.lang.runtime import ExecutionContext, GAMSRuntime
from opengams.reporting.listing import context_to_dict, generate_listing
from opengams.solvers.registry import DEFAULT_REGISTRY, solve_problem

from opengams._version import __version__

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
    """Convenience helper to parse and execute GAMS (.gms) source code."""
    rt = GAMSRuntime(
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
