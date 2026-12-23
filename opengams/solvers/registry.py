"""Pluggable solver registry supporting built-in and auto-detected open-source solvers."""

from __future__ import annotations

from typing import Optional

from opengams.errors import SolverError
from opengams.ir import (
    ModelStatus,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    validate_problem,
    verify_primal_feasibility,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.external import GLPKCliSolver, HiGHSSolver, SciPySolver
from opengams.solvers.mip import BranchAndBoundMIPSolver
from opengams.solvers.nlp import AugmentedLagrangianNLPSolver
from opengams.solvers.simplex import SimplexLPSolver


class SolverRegistry:
    def __init__(self) -> None:
        self._solvers: dict[str, SolverBackend] = {}
        self.register(SimplexLPSolver())
        self.register(BranchAndBoundMIPSolver())
        self.register(AugmentedLagrangianNLPSolver())
        self.register(HiGHSSolver())
        self.register(SciPySolver())
        self.register(GLPKCliSolver())

    def register(self, backend: SolverBackend) -> None:
        self._solvers[backend.name.lower()] = backend

    def list_solvers(self) -> list[dict[str, object]]:
        out = []
        for s in self._solvers.values():
            out.append({
                "name": s.name,
                "description": s.description,
                "available": s.is_available(),
                "builtin": s.is_builtin,
                "supported_types": [pt.value.upper() for pt in s.supported_types],
            })
        return out

    def get(self, name: str) -> SolverBackend:
        key = name.lower()
        if key not in self._solvers:
            avail = ", ".join(sorted(self._solvers.keys()))
            raise SolverError(f"Unknown solver {name!r}. Registered solvers: {avail}")
        backend = self._solvers[key]
        if not backend.is_available():
            raise SolverError(f"Solver {name!r} is registered but not installed/available on this machine.")
        return backend

    def select_default(self, problem: OptimizationProblem) -> SolverBackend:
        ptype = problem.problem_type

        # Prefer high-performance external solvers if available, else built-in pure-Python solvers
        if ptype in (ProblemType.LP, ProblemType.RMIP):
            for pref in ("highs", "scipy", "simplex"):
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b
        elif ptype == ProblemType.MIP:
            for pref in ("highs", "scipy", "bnb"):
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b
        elif ptype in (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP):
            for pref in ("auglag",):
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b

        raise SolverError(f"No available solver supports problem type {ptype.value.upper()}")

    def solve(self, problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
        validate_problem(problem)
        if solver_name and solver_name.lower() != "auto":
            backend = self.get(solver_name)
            if not backend.supports(problem.problem_type):
                raise SolverError(
                    f"Solver {backend.name!r} does not support {problem.problem_type.value.upper()} models"
                )
        else:
            backend = self.select_default(problem)
        result = backend.solve(problem)
        if result.is_optimal or result.model_status == ModelStatus.INTEGER_SOLUTION:
            is_feas, max_viol, feas_msg = verify_primal_feasibility(
                problem,
                result.primal,
                feas_tol=1e-5,
                check_integrality=(problem.problem_type == ProblemType.MIP),
            )
            if not is_feas:
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.ERROR_UNKNOWN
                prefix = f"{result.message}; " if result.message else ""
                result.message = (
                    f"{prefix}Post-solve feasibility gate failed "
                    f"(max violation={max_viol:.3e}): {feas_msg}"
                )
        return result


DEFAULT_REGISTRY = SolverRegistry()


def solve_problem(problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
    return DEFAULT_REGISTRY.solve(problem, solver_name=solver_name)
