"""Solver-independent Intermediate Representation (IR), model validation, and solution verification."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from opengams.errors import ModelError, OpenGAMSError
from opengams.lang.precise import precise_value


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
    ProblemType.MCP,
    ProblemType.CNS,
}

# Square systems: "Solve m using MCP;" names no objective
NO_OBJECTIVE_TYPES = (ProblemType.CNS, ProblemType.MCP)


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
    pair_col: int = -1  # MCP: column of the variable this row is matched with; -1 if unmatched
    # Returns lhs - rhs as written, an NLNode in which no constants are folded, or None if that is unknown
    exact: Optional[Callable[[], Any]] = field(default=None, repr=False, compare=False)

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

    CNS and MCP problems have no objective: objective_var is "" and objective_col is -1.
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
            f"(supported: LP, MIP, RMIP, NLP, QCP, DNLP, MCP, CNS)."
        )

    if ptype in NO_OBJECTIVE_TYPES and problem.objective_col != -1:
        raise ModelError(f"{ptype.value.upper()} model {problem.model_name!r} cannot have an objective variable")
    if ptype == ProblemType.MCP:
        _validate_mcp(problem)
    elif ptype == ProblemType.CNS:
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
    if ptype in (ProblemType.LP, ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, *NO_OBJECTIVE_TYPES):
        if problem.has_discrete_vars:
            disc_names = [
                v.full_name for v in problem.variables
                if v.var_type in (VarType.BINARY, VarType.INTEGER)
            ]
            hint = "Use 'using MIP' or 'using RMIP'" if ptype == ProblemType.LP else "Discrete variables are not supported in continuous NLP/QCP/DNLP/MCP/CNS (MINLP is unsupported)"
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


def match_pairs(
    model: str,
    variables: list[VariableIR],
    equations: list[EquationIR],
    pairs: Mapping[str, Sequence[str]],
    is_fixed: Callable[[str, tuple[str, ...]], bool],
) -> list[EquationIR]:
    """Match the rows of an MCP with columns by the pairs {equation: variables} of the model statement.

    Row e(k) belongs to x(k). Of several variables (`e:(x|y)`) only one may be unfixed for each row. A row
    whose variables were all removed as fixed (holdfixed) is dropped, as fixing a variable obviates its row.
    """
    columns = {(v.symbol, v.indices): v for v in variables}
    kept: list[EquationIR] = []
    unmatched: list[str] = []
    for eq in equations:
        names = pairs.get(eq.symbol, ())
        found = [columns[name, eq.indices] for name in names if (name, eq.indices) in columns]
        unfixed = [v for v in found if v.lower != v.upper]
        if len(unfixed) > 1:
            raise ModelError(
                f"MCP model {model!r}: equation {eq.full_name} is matched with more than one unfixed variable: "
                + ", ".join(v.full_name for v in unfixed))
        if found:
            eq.pair_col = (unfixed or found)[0].col
        elif any(is_fixed(name, eq.indices) for name in names):
            continue
        elif names:
            unmatched.append(f"{eq.full_name} with {' | '.join(names)}")
        eq.row = len(kept)
        kept.append(eq)
    if unmatched:
        raise ModelError(
            f"MCP model {model!r} matches {len(unmatched)} equation(s) with variables that do not exist or do not "
            f"appear in the model: {_some(unmatched)}")
    return kept


def _some(names: list[str]) -> str:
    return ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")


def _validate_mcp(problem: OptimizationProblem) -> None:
    """The matching rules of GAMS: one row per column, senses that agree with the bounds, and a square rest."""
    what = f"MCP model {problem.model_name!r}"
    owner: dict[int, EquationIR] = {}
    for eq in problem.equations:
        if eq.pair_col < 0:
            continue
        if not eq.pair_col < problem.num_vars:
            raise ModelError(f"{what}: equation {eq.full_name} is matched with invalid column {eq.pair_col}")
        var = problem.variables[eq.pair_col]
        other = owner.setdefault(eq.pair_col, eq)
        if other is not eq:
            raise ModelError(
                f"{what}: variable {var.full_name} is matched with two equations, {other.full_name} and {eq.full_name}")
        # The bounds decide which sign lhs - rhs may have. An inequality that says the opposite is an error
        only_lower = var.lower > -INF and var.upper == INF
        only_upper = var.lower == -INF and var.upper < INF
        if (eq.sense == EqSense.LE and only_lower) or (eq.sense == EqSense.GE and only_upper):
            side, fits = ("lower", "=g=") if only_lower else ("upper", "=l=")
            raise ModelError(
                f"{what}: {eq.sense.value} equation {eq.full_name} cannot be matched with {var.full_name}, which has "
                f"only {'an' if only_upper else 'a'} {side} bound. Use {fits} or =n=, or -{eq.symbol}.{var.symbol} "
                "to match the flipped equation")
    rows = [eq for eq in problem.equations if eq.pair_col < 0]
    columns = [v for v in problem.variables if v.col not in owner and v.lower != v.upper]
    if bad := [f"{eq.full_name} ({eq.sense.value})" for eq in rows if eq.sense != EqSense.EQ]:
        raise ModelError(f"{what}: only =e= equations may be left unmatched, not {_some(bad)}")
    if bad := [v.full_name for v in columns if v.lower > -INF or v.upper < INF]:
        raise ModelError(f"{what}: variables with bounds must be matched with an equation or fixed: {_some(bad)}")
    if len(rows) != len(columns):
        raise ModelError(
            f"{what} is not square: {len(rows)} unmatched equation(s) but {len(columns)} unmatched free variable(s)"
            + (f"; equations: {_some([eq.full_name for eq in rows])}" if rows else "")
            + (f"; variables: {_some([v.full_name for v in columns])}" if columns else ""))


# How far an equation may be off that no variable can repair, and in an MCP any equation
STRICT_TOLERANCE = 1e-6


def _is_constant(eq: EquationIR, variables: Sequence[VariableIR]) -> bool:
    """Whether all variables of a row are fixed."""
    if eq.nl_node is None:
        return eq.nl_eval is None and all(variables[col].lower == variables[col].upper for col in eq.linear_coeffs)
    seen: set[int] = set()
    todo = [eq.nl_node]
    while todo:
        node = todo.pop()
        if id(node) not in seen:
            seen.add(id(node))
            if hasattr(node, "col") and variables[node.col].lower != variables[node.col].upper:
                return False
            todo.extend(node.children())
    return True


def exact_residual(eq: EquationIR, x: Sequence[float]) -> Optional[float]:
    """lhs - rhs of the equation as written, evaluated without cancellation; None if it cannot be determined."""
    node = eq.exact() if eq.exact is not None else None
    if node is None and eq.nl_node is None:
        if eq.nl_eval is not None:
            return eq.nl_eval(x)[0]  # type: ignore[arg-type]
        return float(sum((Fraction(c) * Fraction(x[col]) for col, c in eq.linear_coeffs.items()), -Fraction(eq.rhs)))
    return precise_value(node or eq.nl_node, x)


def accurate_residual(eq: EquationIR, x: Sequence[float]) -> tuple[float, dict[int, float]]:
    """``eq.eval_residual``, but with the exact value if its terms are so large that floats cancel."""
    value, grad = eq.eval_residual(x)  # type: ignore[arg-type]
    if grad and math.isfinite(value):
        rounding = len(grad) * math.ulp(max(abs(eq.rhs), max(abs(g * x[col]) for col, g in grad.items())))
        if rounding > (1e-9 if eq.nl_node is not None else 1e-12 * min(map(abs, grad.values()))):
            exact = exact_residual(eq, x)
            if exact is not None:
                return exact, grad
    return value, grad


def violated_constant_row(problem: OptimizationProblem) -> Optional[str]:
    """An equation with only fixed variables that does not hold, which makes the model infeasible."""
    x = [v.lower if v.lower == v.upper else 0.0 for v in problem.variables]
    for eq in problem.equations:
        if eq.sense != EqSense.FREE and eq.pair_col < 0 and _is_constant(eq, problem.variables):
            try:
                violation = sense_violation(eq.sense, exact_residual(eq, x))
            except (OpenGAMSError, ArithmeticError, ValueError):
                continue  # the solver reports what cannot be evaluated
            if violation > STRICT_TOLERANCE:
                return f"Equation {eq.full_name} has only fixed variables and is infeasible by {violation:g}"
    return None


def sense_violation(sense: EqSense, residual: Optional[float]) -> float:
    """By how much lhs - rhs violates an equation; infinite if it is unknown."""
    if sense == EqSense.FREE:
        return 0.0
    if residual is None:
        return INF
    return abs(residual) if sense == EqSense.EQ else residual if sense == EqSense.LE else -residual


def zero_tolerance(
    eq: EquationIR, grad: Mapping[int, float], x: Sequence[float], variables: Sequence[VariableIR],
    tol: float = STRICT_TOLERANCE,
) -> float:
    """The largest |lhs - rhs| at x that counts as zero in an MCP.

    It is at most ``tol``, and small enough that a tiny move of a variable that can move makes up for it: by ``tol``,
    or a thousandth of the narrowest interval involved. So neither tiny coefficients nor large ones of variables at
    a bound hide an error. Rounding is no excuse: the residual has to be exact.
    """
    def step(var: VariableIR) -> float:
        return min(tol, 1e-3 * (var.upper - var.lower))

    own = variables[eq.pair_col] if eq.pair_col >= 0 else None
    if own is not None and own.lower == own.upper:
        own = None
    if own is None and _is_constant(eq, variables):
        return tol
    unfixed = [(abs(g), variables[col]) for col, g in grad.items() if variables[col].lower < variables[col].upper]
    limit = step(own) if own is not None else tol
    move = max((g * min(step(v), limit) for g, v in unfixed if v.lower < x[v.col] < v.upper), default=0.0)
    if own is not None:
        move = max(move, abs(grad.get(own.col, 0.0)) * limit)
    if move == 0.0:
        move = max((g * min(step(v), limit) for g, v in unfixed), default=0.0)
    return min(tol, move)


def complementarity_failures(
    problem: OptimizationProblem, x: Sequence[float], tol: float = STRICT_TOLERANCE
) -> Optional[list[tuple[float, str]]]:
    """Where x fails to solve an MCP, as (amount, message); None if the equations cannot be evaluated at x.

    Every variable has to be within its bounds, exactly: solvers can always move it there. With F = lhs - rhs,
    a matched row then needs F = 0, or F > 0 and x at its lower, or F < 0 and x at its upper bound. Only
    ``exact_residual`` counts, so that floats that cancel cannot make a wrong point look right.
    """
    try:
        return list(_failures(problem, x, tol))
    except (OpenGAMSError, ArithmeticError, ValueError):
        return None


def solves_mcp(problem: OptimizationProblem, x: Sequence[float], last_digit: bool = False) -> bool:
    """Whether ``complementarity_failures`` finds nothing.

    ``last_digit`` also accepts what a change of the variables in their last digit explains. That is no solution,
    but tells whether floats can represent a better one.
    """
    try:
        return next(_failures(problem, x, STRICT_TOLERANCE, last_digit), None) is None
    except (OpenGAMSError, ArithmeticError, ValueError):
        return False


def _failures(
    problem: OptimizationProblem, x: Sequence[float], tol: float, last_digit: bool = False
) -> Iterator[tuple[float, str]]:
    if len(x) != problem.num_vars or not all(map(math.isfinite, x)):
        raise ValueError("not a point")
    for v in problem.variables:
        outside = max(v.lower - x[v.col], x[v.col] - v.upper)
        if outside > 0.0:
            yield outside, f"{v.full_name} = {x[v.col]} is outside its bounds [{v.lower}, {v.upper}]"
    for eq in problem.equations:
        grad = eq.eval_residual(x)[1]  # type: ignore[arg-type]
        value = exact_residual(eq, x)
        if value is None:
            yield INF, f"{eq.full_name} cannot be evaluated accurately enough to check it"
            continue
        allowed = zero_tolerance(eq, grad, x, problem.variables, tol)
        if last_digit:
            allowed += sum(abs(g) * math.ulp(x[col]) for col, g in grad.items()
                           if problem.variables[col].lower < problem.variables[col].upper)
        if not (math.isfinite(value) and math.isfinite(allowed)):
            raise OverflowError(eq.full_name)
        size = abs(value)
        if size <= allowed:
            continue
        if eq.pair_col < 0:
            yield size, f"Equation {eq.full_name} is violated by {size:.3e}"
            continue
        var = problem.variables[eq.pair_col]
        if var.lower == var.upper:
            continue
        gap = x[var.col] - var.lower if value > 0.0 else var.upper - x[var.col]
        if gap > min(tol, 1e-3 * (var.upper - var.lower)) or gap * size > tol:
            yield (
                min(gap, size) if gap > 0.0 else size,
                f"{eq.full_name} = {value:.3e} is not complementary to {var.full_name} = {x[var.col]:.6g} "
                f"in [{var.lower:g}, {var.upper:g}]")


def row_violations(problem: OptimizationProblem, x: list[float], tol: float = 1e-6) -> Optional[list[float]]:
    """Amounts above ``tol`` by which equations and bounds are violated at x; None if x cannot be evaluated."""
    if problem.problem_type == ProblemType.MCP:
        failures = complementarity_failures(problem, x, tol)
        return None if failures is None else [amount for amount, _ in failures]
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
        amounts.append(sense_violation(eq.sense, residual))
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
    if problem.problem_type == ProblemType.MCP:
        failures = complementarity_failures(problem, x, min(feas_tol, 1e-6))
        if failures is None:
            return False, float("inf"), "The equations cannot be evaluated at the point"
        return not failures, *max(failures, default=(0.0, ""))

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
        if viol > STRICT_TOLERANCE and _is_constant(eq, problem.variables):
            # No solver can repair such a row, so a tolerance relative to its terms would only hide that it is wrong
            is_violated = sense_violation(eq.sense, exact_residual(eq, x)) > STRICT_TOLERANCE

        if is_violated:
            eff_viol = max(viol, norm_viol if row_norm < 1.0 else viol)
            if eff_viol > max_viol or not worst_msg:
                max_viol = max(max_viol, eff_viol)
                worst_msg = f"Equation {eq.full_name} violated by {viol:.3e} (norm {norm_viol:.3e})"

    return (not worst_msg), max_viol, worst_msg
