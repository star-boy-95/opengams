"""Solver-independent Intermediate Representation (IR), model validation, and solution verification."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from opengams.errors import ModelError, OpenGAMSError


INF = float("inf")


class VarType(str, Enum):
    FREE = "free"
    POSITIVE = "positive"
    NEGATIVE = "negative"
    BINARY = "binary"
    INTEGER = "integer"


class EqSense(str, Enum):
    EQ = "=e="
    LE = "=l="
    GE = "=g="
    FREE = "=n="


class ObjSense(str, Enum):
    MIN = "minimizing"
    MAX = "maximizing"


class ProblemType(str, Enum):
    LP = "lp"
    MIP = "mip"
    RMIP = "rmip"
    NLP = "nlp"
    QCP = "qcp"
    DNLP = "dnlp"
    MINLP = "minlp"
    MCP = "mcp"
    CNS = "cns"


SUPPORTED_PROBLEM_TYPES = {
    ProblemType.LP,
    ProblemType.MIP,
    ProblemType.RMIP,
    ProblemType.NLP,
    ProblemType.QCP,
    ProblemType.DNLP,
    ProblemType.CNS,
}


class SolveStatus(int, Enum):
    """GAMS-compatible solver termination status codes."""

    NORMAL_COMPLETION = 1
    ITERATION_INTERRUPT = 2
    RESOURCE_INTERRUPT = 3
    TERMINATED_BY_SOLVER = 4
    EVALUATION_ERROR = 5
    CAPABILITY_PROBLEM = 6
    SYSTEM_FAILURE = 13


class ModelStatus(int, Enum):
    """GAMS-compatible model solution status codes."""

    OPTIMAL = 1
    LOCALLY_OPTIMAL = 2
    UNBOUNDED = 3
    INFEASIBLE = 4
    LOCALLY_INFEASIBLE = 5
    INTERMEDIATE_INFEASIBLE = 6
    INTERMEDIATE_NONOPTIMAL = 7
    INTEGER_SOLUTION = 8
    INTERMEDIATE_NON_INTEGER = 9
    INTEGER_INFEASIBLE = 10
    ERROR_UNKNOWN = 13
    NO_SOLUTION = 14
    SOLVED = 16  # CNS only: feasible square system (GAMS "Solved")


@dataclass
class VariableIR:
    """Single scalar decision variable instance."""

    col: int
    symbol: str
    indices: tuple[str, ...]
    var_type: VarType = VarType.FREE
    lower: float = -INF
    upper: float = INF
    initial: float = 0.0
    description: str = ""
    scale: float = 1.0

    @property
    def full_name(self) -> str:
        if not self.indices:
            return self.symbol
        idx = ",".join(self.indices)
        return f"{self.symbol}({idx})"

    @property
    def lp_name(self) -> str:
        """Collision-free, keyword-safe identifier for CPLEX LP / MPS / GAMS export."""
        return f"v{self.col}"


@dataclass
class EquationIR:
    """Single scalar equation instance: lhs_expr (sense) rhs_const.

    For linear equations: sum_j linear_coeffs[j] * x_j (sense) rhs.
    For nonlinear equations: nl_eval(x) returns (residual, grad_dict) for (lhs_expr - rhs),
    so constraint is residual(x) (sense) 0, and activity level is residual(x) + rhs.
    """

    row: int
    symbol: str
    indices: tuple[str, ...]
    sense: EqSense
    linear_coeffs: dict[int, float] = field(default_factory=dict)
    rhs: float = 0.0
    is_linear: bool = True
    # Optional structural NLNode for symbolic analysis (objective elimination, .to_gams export)
    nl_node: Any = None
    # Callable taking vector x -> (residual_value, gradient_dict) for (lhs - rhs)
    nl_eval: Optional[Callable[[list[float]], tuple[float, dict[int, float]]]] = None
    description: str = ""
    expr_text: str = ""
    scale: float = 1.0

    @property
    def full_name(self) -> str:
        if not self.indices:
            return self.symbol
        idx = ",".join(self.indices)
        return f"{self.symbol}({idx})"

    @property
    def lp_name(self) -> str:
        """Collision-free, keyword-safe row identifier for CPLEX LP / MPS / GAMS export."""
        return f"r{self.row}"

    def eval_residual(self, x: list[float]) -> tuple[float, dict[int, float]]:
        """Evaluate (lhs - rhs) and its gradient w.r.t. x."""
        if self.nl_eval is not None:
            return self.nl_eval(x)
        if self.nl_node is not None:
            return self.nl_node.eval_and_grad(x)
        val = -self.rhs
        for col, coef in self.linear_coeffs.items():
            val += coef * x[col]
        return val, dict(self.linear_coeffs)


@dataclass
class OptimizationProblem:
    """Complete solver-independent instantiated optimization problem.

    CNS problems have no objective: objective_var is "" and objective_col is -1.
    """

    model_name: str
    problem_type: ProblemType
    sense: ObjSense
    objective_var: str
    objective_col: int
    variables: list[VariableIR] = field(default_factory=list)
    equations: list[EquationIR] = field(default_factory=list)
    options: dict[str, object] = field(default_factory=dict)

    @property
    def num_vars(self) -> int:
        return len(self.variables)

    @property
    def num_eqs(self) -> int:
        return len(self.equations)

    @property
    def num_nonzeros(self) -> int:
        return sum(len(eq.linear_coeffs) for eq in self.equations)

    @property
    def is_linear(self) -> bool:
        return all(eq.is_linear for eq in self.equations)

    @property
    def has_discrete_vars(self) -> bool:
        return any(
            v.var_type in (VarType.BINARY, VarType.INTEGER)
            for v in self.variables
        )

    @property
    def num_discrete_vars(self) -> int:
        return sum(
            1 for v in self.variables
            if v.var_type in (VarType.BINARY, VarType.INTEGER)
        )


@dataclass
class SolveResult:
    """Standardized result returned by all OpenGAMS solver backends."""

    solver_name: str
    solve_status: SolveStatus
    model_status: ModelStatus
    objective_value: Optional[float] = None
    primal: list[float] = field(default_factory=list)
    reduced_costs: list[float] = field(default_factory=list)
    equation_levels: list[float] = field(default_factory=list)
    duals: list[float] = field(default_factory=list)
    iterations: int = 0
    nodes: int = 0
    solve_time: float = 0.0
    mip_gap: Optional[float] = None
    message: str = ""

    @property
    def is_optimal(self) -> bool:
        """True only when proven globally/locally optimal, or solved for CNS (excludes interrupted incumbents)."""
        return self.model_status in (
            ModelStatus.OPTIMAL,
            ModelStatus.LOCALLY_OPTIMAL,
            ModelStatus.SOLVED,
        )

    @property
    def has_feasible_solution(self) -> bool:
        """True when a feasible primal solution (optimal or integer incumbent) is available."""
        return self.model_status in (
            ModelStatus.OPTIMAL,
            ModelStatus.LOCALLY_OPTIMAL,
            ModelStatus.INTEGER_SOLUTION,
            ModelStatus.SOLVED,
        ) and bool(self.primal)


def is_finite(x: float) -> bool:
    return math.isfinite(x)


def validate_problem(problem: OptimizationProblem) -> None:
    """Centralized pre-solve model validation shared by GAMS runtime and Python API."""
    ptype = problem.problem_type

    if ptype not in SUPPORTED_PROBLEM_TYPES:
        raise ModelError(
            f"Model type {ptype.value.upper()} is not supported by OpenGAMS "
            f"(supported: LP, MIP, RMIP, NLP, QCP, DNLP, CNS)."
        )

    if ptype == ProblemType.CNS:
        if problem.objective_col != -1:
            raise ModelError(f"CNS model {problem.model_name!r} cannot have an objective variable")
        # Inequality rows only restrict the domain (GAMS converts them to equations with a slack each),
        # so squareness compares equality rows with variables that are free to move.
        n_eq = sum(1 for eq in problem.equations if eq.sense == EqSense.EQ)
        n_free = sum(1 for v in problem.variables if v.lower != v.upper)
        if n_eq != n_free or n_eq == 0:
            raise ModelError(
                f"CNS model {problem.model_name!r} is not square: {n_eq} equality equation(s) "
                f"but {n_free} unfixed variable(s)"
            )
    elif problem.num_vars == 0 or not (0 <= problem.objective_col < problem.num_vars):
        raise ModelError(f"Invalid objective column {problem.objective_col} for model {problem.model_name!r}")

    # Check linearity for LP / MIP / RMIP
    if ptype in (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP):
        nl_eqs = [eq.full_name for eq in problem.equations if not eq.is_linear]
        if nl_eqs:
            raise ModelError(
                f"Model {problem.model_name!r} solved as {ptype.value.upper()} contains nonlinear equation(s): "
                + ", ".join(nl_eqs[:5])
                + ". Use 'using NLP' instead."
            )

    # Reject discrete variables in continuous problem classes (require MIP or explicit RMIP)
    if ptype in (ProblemType.LP, ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.CNS):
        if problem.has_discrete_vars:
            disc_names = [
                v.full_name for v in problem.variables
                if v.var_type in (VarType.BINARY, VarType.INTEGER)
            ]
            hint = "Use 'using MIP' or 'using RMIP'" if ptype == ProblemType.LP else "Discrete variables are not supported in continuous NLP/QCP/DNLP/CNS (MINLP is unsupported)"
            raise ModelError(
                f"Model {problem.model_name!r} solved as {ptype.value.upper()} contains discrete variable(s): "
                + ", ".join(disc_names[:5])
                + f". {hint}."
            )

    # Validate finite numeric data (reject NaN everywhere; reject invalid +/-inf bound directions & non-finite coeffs/RHS)
    for v in problem.variables:
        if math.isnan(v.lower) or math.isnan(v.upper):
            raise ModelError(f"Variable {v.full_name} has NaN bound ([{v.lower}, {v.upper}])")
        if v.lower == INF:
            raise ModelError(f"Variable {v.full_name} has invalid lower bound +INF")
        if v.upper == -INF:
            raise ModelError(f"Variable {v.full_name} has invalid upper bound -INF")
        if not math.isfinite(v.initial):
            raise ModelError(f"Variable {v.full_name} has non-finite initial level ({v.initial})")

    for eq in problem.equations:
        if not math.isfinite(eq.rhs):
            raise ModelError(f"Equation {eq.full_name} has non-finite RHS ({eq.rhs})")
        for col, coef in eq.linear_coeffs.items():
            if not math.isfinite(coef):
                vname = problem.variables[col].full_name if 0 <= col < problem.num_vars else f"col {col}"
                raise ModelError(f"Equation {eq.full_name} has non-finite coefficient ({coef}) on {vname}")


def row_violations(problem: OptimizationProblem, x: list[float], tol: float = 1e-6) -> Optional[list[float]]:
    """Amounts above ``tol`` by which equations and bounds are violated at x; None if x cannot be evaluated."""
    if len(x) != problem.num_vars or not all(map(math.isfinite, x)):
        return None
    amounts = [max(v.lower - x[v.col], x[v.col] - v.upper) for v in problem.variables]
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        try:
            residual = eq.eval_residual(x)[0]
        except OpenGAMSError:
            return None
        amounts.append(abs(residual) if eq.sense == EqSense.EQ else residual if eq.sense == EqSense.LE else -residual)
    return [amount for amount in amounts if amount > tol]


def verify_primal_feasibility(
    problem: OptimizationProblem,
    x: list[float],
    feas_tol: float = 1e-5,
    int_tol: float = 1e-6,
    check_integrality: bool = True,
) -> tuple[bool, float, str]:
    """Independently verify bounds, equation residuals, finiteness, and integrality for primal vector x."""
    if len(x) != problem.num_vars:
        return False, float("inf"), f"Primal vector length {len(x)} != {problem.num_vars}"

    max_viol = 0.0
    worst_msg = ""

    for v in problem.variables:
        val = x[v.col]
        if not math.isfinite(val):
            return False, float("inf"), f"Non-finite value {val} for {v.full_name}"
        if math.isfinite(v.lower):
            lo_tol = max(feas_tol, 1e-9 * max(abs(v.lower), abs(val)))
            if val < v.lower - lo_tol:
                viol = v.lower - val
                if viol > max_viol:
                    max_viol = viol
                    worst_msg = f"Lower bound violated on {v.full_name}: {val} < {v.lower}"
        if math.isfinite(v.upper):
            up_tol = max(feas_tol, 1e-9 * max(abs(v.upper), abs(val)))
            if val > v.upper + up_tol:
                viol = val - v.upper
                if viol > max_viol:
                    max_viol = viol
                    worst_msg = f"Upper bound violated on {v.full_name}: {val} > {v.upper}"
        if check_integrality and problem.problem_type == ProblemType.MIP and v.var_type in (VarType.BINARY, VarType.INTEGER):
            frac = abs(val - round(val))
            if frac > int_tol:
                if frac > max_viol:
                    max_viol = frac
                    worst_msg = f"Integrality violated on {v.full_name}: {val}"
            if v.var_type == VarType.BINARY and (val < -int_tol or val > 1.0 + int_tol):
                viol = max(-val, val - 1.0)
                if viol > max_viol:
                    max_viol = viol
                    worst_msg = f"Binary domain violated on {v.full_name}: {val}"

    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        try:
            res, grad = eq.eval_residual(x)
        except Exception as exc:
            return False, float("inf"), f"Evaluation error in {eq.full_name}: {exc}"
        if not math.isfinite(res):
            return False, float("inf"), f"Non-finite residual in {eq.full_name}: {res}"

        if eq.sense == EqSense.EQ:
            viol = abs(res)
        elif eq.sense == EqSense.LE:
            viol = max(0.0, res)
        elif eq.sense == EqSense.GE:
            viol = max(0.0, -res)
        else:
            viol = 0.0

        # Use ONLY variables present in THIS row for magnitude scaling (never global max_abs_x!),
        # so unrelated large variables or zeroed Big-M columns cannot mask real row violations.
        if eq.is_linear and eq.linear_coeffs:
            row_norm = max(abs(c) for c in eq.linear_coeffs.values())
            row_max_ax = max((abs(c * x[col]) for col, c in eq.linear_coeffs.items()), default=0.0)
            row_max_x = max((abs(x[col]) for col in eq.linear_coeffs), default=1.0)
        elif grad:
            row_norm = max(abs(g) for g in grad.values())
            row_max_ax = max((abs(g * x[col]) for col, g in grad.items()), default=0.0)
            row_max_x = max((abs(x[col]) for col in grad), default=1.0)
        else:
            row_norm = 1.0
            row_max_ax = 0.0
            row_max_x = 1.0

        # A CNS is judged by its residuals alone, so allow only rounding error beyond feas_tol there
        rel_tol = 1e-14 if problem.problem_type == ProblemType.CNS else 1e-9
        abs_tol = max(feas_tol, rel_tol * max(abs(eq.rhs), row_max_ax))
        norm_viol = (viol / row_norm) if row_norm > 0.0 else viol
        norm_tol = max(feas_tol, 1e-9 * max(1.0, row_max_x))
        is_violated = (viol > abs_tol) or (row_norm > 0.0 and row_norm < 1.0 and norm_viol > norm_tol)

        if is_violated:
            eff_viol = max(viol, norm_viol if row_norm < 1.0 else viol)
            if eff_viol > max_viol or not worst_msg:
                max_viol = max(max_viol, eff_viol)
                worst_msg = f"Equation {eq.full_name} violated by {viol:.3e} (norm {norm_viol:.3e})"

    return (not worst_msg), max_viol, worst_msg
