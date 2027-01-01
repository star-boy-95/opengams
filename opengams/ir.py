"""Solver-independent Intermediate Representation (IR), model validation, and solution verification."""

from __future__ import annotations

import math
import operator
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import DefaultContext, DivisionByZero, InvalidOperation, Overflow, getcontext
from enum import Enum
from fractions import Fraction
from functools import cached_property
from typing import Any, Callable, Container, Iterable, Iterator, Mapping, Optional, Sequence, TypeVar, Union

from opengams.errors import ModelError, NotSupportedError, OpenGAMSError
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar, additive_constant, remap_columns, shape_of
from opengams.lang.limits import has_limit
from opengams.lang.precise import Interval, absent_bounds, affine_intervals, loses_constants, middle, precise_gradient, precise_interval, precise_row, seen_slopes


INF = float("inf")
_T = TypeVar("_T")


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
    MIQCP = "miqcp"
    RMINLP = "rminlp"
    RMIQCP = "rmiqcp"
    MCP = "mcp"
    CNS = "cns"


SUPPORTED_PROBLEM_TYPES = {
    ProblemType.LP,
    ProblemType.MIP,
    ProblemType.RMIP,
    ProblemType.NLP,
    ProblemType.QCP,
    ProblemType.DNLP,
    ProblemType.MINLP,
    ProblemType.MIQCP,
    ProblemType.RMINLP,
    ProblemType.RMIQCP,
    ProblemType.MCP,
    ProblemType.CNS,
}

# In these, binary and integer variables must be integral
DISCRETE_TYPES = (ProblemType.MIP, ProblemType.MINLP, ProblemType.MIQCP)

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
    INTERNAL_ERROR = 10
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
    ERROR_UNKNOWN = 12
    ERROR_NO_SOLUTION = 13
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
    # GAMS collects additive constants on the right, including terms scaled by constants.
    level_shift: float = 0.0
    # The row that belongs to ``exact``: right side, coefficients, and the shape of the expression or a function that builds it again
    made: Any = field(default=None, repr=False, compare=False)

    def finish(self, expression: Any = None) -> EquationIR:
        """Note the row as it is now. Whoever changes it later means the changed one, not ``exact``."""
        self.made = self.rhs, tuple(self.linear_coeffs.items()), expression or shape_of(self.nl_node)
        return self

    def evaluates_itself(self) -> bool:
        """Whether the values of the row come from its coefficients or expression, and not from a function of the caller."""
        return self.nl_eval is None or (
            getattr(self.nl_eval, "__self__", None) is self.nl_node and getattr(self.nl_eval, "__func__", None) is NLNode.eval_and_grad)

    def is_as_made(self) -> bool:
        """Whether nobody has changed the row since ``finish``."""
        if self.made is None or not self.evaluates_itself():
            return False
        rhs, terms, shape = self.made
        if (rhs, terms) != (self.rhs, tuple(self.linear_coeffs.items())):
            return False
        return (shape_of(shape()) if callable(shape) else shape) == shape_of(self.nl_node)

    @cached_property
    def solver_shift(self) -> float:
        """Scaling and objective centering only remove unscaled additive constants."""
        if self.nl_node is None:
            return self.level_shift
        return additive_constant(self.nl_node, self.rhs)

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

    def all_slopes(self, x: list[float]) -> dict[int, float]:
        """The gradient with the slopes that eval_residual takes for flat: in some units every slope is that small."""
        if self.nl_node is not None:
            return self.nl_node.eval_and_grad(x, flat=0.0)[1]
        return self.eval_residual(x)[1]


def quoted_label(label: str) -> str:
    """A set element between quotes, as in x('seattle'), so that it can be read again."""
    if "'" in label and '"' not in label:
        return f'"{label}"'
    return "'" + label.replace("'", "''") + "'"


def distinct(items: Sequence[_T], plain: Callable[[_T], str], quoted: Callable[[_T], str]) -> list[str]:
    """The plain names, but quoted ones where several items have the same."""
    names = [plain(item) for item in items]
    count = Counter(names)
    if len(count) < len(names):
        names = [name if count[name] == 1 else quoted(item) for name, item in zip(names, items)]
        if len(set(names)) < len(names):
            names = [quoted(item) for item in items]
    return names


def export_names(
    wanted: Sequence[str], legal: Callable[[str], str], taken: Iterable[str] = (), spare: str = "", *, limit: Optional[int] = None,
) -> tuple[list[str], list[str]]:
    """Distinct names for a file, and a table of those that differ from the wanted ones.

    ``legal`` returns a name that the file format allows as it is, and changes any other. Where it returns nothing,
    the name becomes ``spare`` and its number, such as v0.
    """
    used = {name.lower() for name in taken}
    free = []
    for name in wanted:
        free.append(legal(name) == name and name.lower() not in used)
        if free[-1]:
            used.add(name.lower())
    names, table, count = [], [], dict[str, int]()
    for number, (name, stays) in enumerate(zip(wanted, free)):
        new = name
        if not stays:
            new = base = legal(name) or f"{spare}{number}"
            while new.lower() in used:
                count[base] = count.get(base, 1) + 1
                suffix = f"_{count[base]}"
                new = (base if limit is None else base[:limit - len(suffix)]) + suffix
            used.add(new.lower())
            table.append(f"{new} = {' '.join(name.splitlines())}")
        names.append(new)
    return names, table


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
    held: dict[tuple[str, tuple[str, ...]], float] = field(default_factory=dict)  # variables that holdfixed made constants
    # Equations left out because all their variables are fixed, although it is not clear whether they hold
    undecided: list[str] = field(default_factory=list)
    missed: list[tuple[float, str]] = field(default_factory=list)  # those of them that are off as computed, and by how much
    doubtful: list[str] = field(default_factory=list)  # equations whose rows depend on a condition that floats may get wrong
    # Whether an ``ifthen`` with variables in its condition is only here with one branch: no solver may get such a model
    one_branch: bool = False
    # Reporting order only. Solvers can pair the remaining free columns in any order.
    mcp_columns: list[int] = field(default_factory=list)

    def order_mcp_columns(self, symbols: Iterable[str], labels: Iterable[str]) -> None:
        names = {name: n for n, name in enumerate(symbols)}
        ranks = {label: n for n, label in enumerate(dict.fromkeys(labels))}
        ordered = sorted(self.variables, key=lambda v: (
            names[v.symbol], tuple(ranks.get(i, len(ranks)) for i in v.indices)))
        self.mcp_columns = [v.col for v in ordered]

    @property
    def num_vars(self) -> int:
        return len(self.variables)

    @property
    def num_eqs(self) -> int:
        return len(self.equations)

    @property
    def num_nonzeros(self) -> int:
        return sum(len(eq.linear_coeffs if eq.nl_node is None else eq.nl_node.referenced_vars()) for eq in self.equations)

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
    best_bound: Optional[float] = None  # on the objective value, from a search over discrete variables
    message: str = ""
    degenerate: bool = False  # a local optimum with directions of no clear curvature, along which descent was only sampled
    rejected: bool = False  # a descent check ruled this point out, even if another check is inconclusive
    redefined: list[int] = field(default_factory=list)  # rows of an MCP that do not hold, because the variable is at a bound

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


def redefined_rows(problem: OptimizationProblem, result: SolveResult) -> list[int]:
    """Rows of a solved MCP that hold as complementarity, but not as the =e=, =g= or =l= they are written with."""
    if problem.problem_type != ProblemType.MCP or not result.has_feasible_solution:
        return []
    out = []
    for eq in problem.equations:
        if eq.pair_col >= 0:
            slack = result.reduced_costs[eq.pair_col]
            if {EqSense.EQ: abs(slack), EqSense.GE: -slack, EqSense.LE: slack}.get(eq.sense, 0) > 1e-6:
                out.append(eq.row)
    return out


def is_finite(x: float) -> bool:
    return math.isfinite(x)


def check_complete(problem: OptimizationProblem) -> None:
    if problem.one_branch:
        raise NotSupportedError(
            f"Model {problem.model_name} has an ifthen with variables in its condition. This problem holds only the branch for the starting "
            "levels, so it cannot be solved or exported on its own. Run the GAMS program instead, or use min, max or abs where possible")


def as_given(problem: OptimizationProblem) -> OptimizationProblem:
    """The problem without the exact form of every row that is not provably as it was made: then only the finished row counts."""
    rows = [eq if eq.exact is None or eq.is_as_made() else replace(eq, exact=None) for eq in problem.equations]
    return problem if all(map(operator.is_, rows, problem.equations)) else replace(problem, equations=rows)


def validate_problem(problem: OptimizationProblem) -> None:
    """Centralized pre-solve model validation shared by GAMS runtime and Python API."""
    check_complete(problem)
    ptype = problem.problem_type

    if ptype not in SUPPORTED_PROBLEM_TYPES:
        raise ModelError(
            f"Model type {ptype.value.upper()} is not supported by OpenGAMS "
            f"(supported: {', '.join(t.value.upper() for t in ProblemType if t in SUPPORTED_PROBLEM_TYPES)})."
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
            hint = "Use 'using MIP' or 'using RMIP'" if ptype == ProblemType.LP else "Discrete variables are not supported in continuous NLP/QCP/DNLP/MCP/CNS; use MINLP or MIQCP, or RMINLP or RMIQCP to relax them"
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
        elif any([is_fixed(name, eq.indices) for name in names]):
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


class _NeedsDecimal(Exception):
    """The fast enclosure does not cover this graph."""


def _cns_enclosure(node: NLNode, x: Sequence[Union[float, Interval]], depth: int = 8) -> Interval:
    """Enclose the directed Decimal endpoints at both 40 and 128 digits."""
    if type(node) is NLVar or type(node) is NLConst:
        value = x[node.col] if type(node) is NLVar else node.value
        if type(value) is float and (value == 0 or 2.0**-400 <= abs(value) <= 2.0**400):
            return value, value
        raise _NeedsDecimal
    # shortcut: bound recursive work on shared graphs, use an iterative DAG pass if deep rows dominate.
    if not depth:
        raise _NeedsDecimal
    if type(node) is NLUnaryOp and node.op in ("sqr", "+", "-"):
        a, b = _cns_enclosure(node.arg, x, depth - 1)
        if node.op != "sqr":
            return (a, b) if node.op == "+" else (-b, -a)
        low, high = (0.0 if a <= 0 <= b else min(a * a, b * b)), max(a * a, b * b)
    elif type(node) is NLBinOp and node.op in ("+", "-", "*", "/"):
        a, b = _cns_enclosure(node.left, x, depth - 1)
        c, d = _cns_enclosure(node.right, x, depth - 1)
        if node.op == "+":
            low, high = a + c, b + d
        elif node.op == "-":
            low, high = a - d, b - c
        elif node.op == "*":
            corners = a * c, a * d, b * c, b * d
            low, high = min(corners), max(corners)
        elif node.op == "/" and not c <= 0 <= d:
            corners = a / c, a / d, b / c, b / d
            low, high = min(corners), max(corners)
        else:
            raise _NeedsDecimal
    else:
        raise _NeedsDecimal

    # Range extrema bound the unrounded Decimal operations by monotonicity
    # (or by the four corners for products and quotients). Inputs in our
    # exponent band give products/quotients in [2**-800, 2**800] in
    # magnitude, and nonzero sums at least 2**-452. Thus zero is exact.
    # One binary step covers float rounding and a second leaves at least
    # 2**-54 relative room, more than the 1e-39 directed Decimal error.
    # Outward conversion of the Decimal result cannot cross a float bound.
    low = math.nextafter(math.nextafter(low, -INF), -INF) if low else low
    high = math.nextafter(math.nextafter(high, INF), INF) if high else high
    if ((low and not 2.0**-400 <= abs(low) <= 2.0**400)
            or (high and not 2.0**-400 <= abs(high) <= 2.0**400)):
        raise _NeedsDecimal
    return low, high


_CNS_DECIMAL_TRAPS = {DivisionByZero, InvalidOperation, Overflow}


def _cns_decimal_context() -> bool:
    # Both the directed contexts and the ambient width check need their usual
    # exponent range. Additional ambient traps can interrupt conversion or subtraction.
    context = getcontext()
    return (
        min(context.Emax, DefaultContext.Emax) >= 999999
        and max(context.Emin, DefaultContext.Emin) <= -999999
        and all(not enabled or signal in _CNS_DECIMAL_TRAPS for signal, enabled in context.traps.items())
    )


def residual_interval(
    eq: EquationIR, x: Sequence[Union[float, Interval]], *, accept: Optional[Interval] = None,
) -> Interval:
    """Enclose lhs - rhs as written. If given, accept permits a wider interval inside those limits."""
    node = eq.exact() if eq.exact is not None else None
    if node is None and eq.nl_node is None:
        if eq.nl_eval is not None:
            return (eq.nl_eval(x)[0],) * 2  # type: ignore[arg-type]
        value = float(sum((Fraction(c) * Fraction(x[col]) for col, c in eq.linear_coeffs.items()), -Fraction(eq.rhs)))
        return value, value
    if accept is not None and node is not None:
        try:
            low, high = _cns_enclosure(node, x)
            if accept[0] <= low and high <= accept[1] and _cns_decimal_context():
                return low, high
        except _NeedsDecimal:
            pass
    return precise_interval(node or eq.nl_node, x)


def exact_residual(eq: EquationIR, x: Sequence[float]) -> Optional[float]:
    """lhs - rhs of the equation as written, if ``residual_interval`` is narrow enough to name a number."""
    return middle(residual_interval(eq, x))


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


def is_defined(eq: EquationIR, x: Sequence[float]) -> bool:
    """Whether the equation has a value at x. A row that always holds, such as ``log(x) =l= inf``, still needs one."""
    if eq.nl_node is None and eq.nl_eval is None:
        return True
    try:
        value = eq.nl_node.value_at(x) if eq.nl_node is not None else eq.nl_eval(x)[0]  # type: ignore[misc,arg-type]
        if math.isfinite(value):
            return True
    except (OpenGAMSError, ArithmeticError, ValueError):
        pass
    return residual_interval(eq, x) != (-INF, INF)  # floats may miss a point that the equation as written allows


def misjudged_rows(
    problem: OptimizationProblem, x: Sequence[float], rounding: bool = True, local: bool = False,
    result: Optional[SolveResult] = None,
) -> list[str]:
    """Equations whose constants cancel or are rounded away, so that floats solve another problem than the written one.

    (1e16 + 1) - 1e16 is 0 in floats. Linear rows are compared by their constant and coefficients. In the others,
    the constants and coefficients inside are compared, and their value at the start and at x, if a solver found it.
    What counts is a difference above the tolerance for a violation. ``rounding`` includes coefficients that are only
    rounded, such as 1/3, where terms of a nonlinear row may cancel. That matters for a verdict on all points, but not
    if the equations as written confirm a solution. ``local`` is for a verdict on the neighborhood of x only: there,
    rounded numbers count within half the size of each variable. Lost ones still count for all points. With a constant
    objective, as in a square model solved as an NLP, every feasible point is optimal: what confirms a CNS is enough.
    ``result`` is what a solver says at x. Its multipliers tell how much a difference is worth in the objective, and
    without a solution there is no x that a small difference would leave feasible.
    """
    solved = len(x) == problem.num_vars
    start = [min(max(v.initial or 1.0, v.lower), v.upper) for v in problem.variables]
    fixed = {v.col: v.lower for v in problem.variables if v.lower == v.upper}
    found: list[str] = []
    # What a solver says of a linear problem is proven with the coefficients as written, see duality.py
    proven = problem.problem_type in (ProblemType.LP, ProblemType.RMIP, ProblemType.MIP)
    is_refuted = result is not None and result.model_status in (
        ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE, ModelStatus.UNBOUNDED)
    prices = result.duals if result is not None and not is_refuted and len(result.duals) == problem.num_eqs else ()
    worth = STRICT_TOLERANCE * _objective_size(problem, x) if prices and solved and problem.objective_col >= 0 else INF
    if local and solved and constant_objective(problem) is not None and _solves_square(problem, x):
        return []
    rows = Counter(col for eq in problem.equations
                   for col in (eq.nl_node.referenced_vars() if eq.nl_node is not None else eq.linear_coeffs))
    results = {v.col for v in problem.variables if rows[v.col] == 1 and v.lower < v.upper
               and not any(1e9 < abs(end) < INF for end in (v.lower, v.upper))}
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        price = abs(prices[eq.row]) if prices else 0.0
        allowed = worth / price if price else 1e-3 * STRICT_TOLERANCE if is_refuted else INF
        if eq.nl_node is None and eq.nl_eval is None:
            if _linear_row_differs(eq, problem.variables, fixed, x if solved else start, proven, allowed):
                found.append(eq.full_name)
        elif _nonlinear_row_differs(
                eq, problem.variables, [start, x] if solved else [start], results, rounding, local and solved, allowed):
            found.append(eq.full_name)
    return found


def _objective_size(problem: OptimizationProblem, x: Sequence[float]) -> float:
    """The size of the objective at x, but at least 1. A constant in the row that defines it does not count."""
    goal = problem.objective_col
    size = abs(x[goal])
    for eq in problem.equations:
        try:
            slopes = eq.all_slopes(x) if goal in (eq.nl_node.referenced_vars() if eq.nl_node is not None else eq.linear_coeffs) else {}
        except (OpenGAMSError, ArithmeticError, ValueError):
            continue
        if slopes.get(goal):
            size = min(size, max((abs(g / slopes[goal] * x[col]) for col, g in slopes.items() if col != goal), default=0.0))
    return max(1.0, size)


def constant_objective(problem: OptimizationProblem) -> Optional[EquationIR]:
    """The linear equation, such as ``dummy =e= 0``, that as written leaves the objective variable only one value."""
    fixed = {v.col: v.lower for v in problem.variables if v.lower == v.upper}
    for eq in problem.equations:
        if eq.sense == EqSense.EQ and eq.nl_node is None and problem.objective_col in eq.linear_coeffs:
            row = exact_row(eq, fixed)
            if row is not None and row[1].keys() == {problem.objective_col}:
                low, high = row[1][problem.objective_col]
                if low > 0.0 or high < 0.0:
                    return eq
    return None


def _solves_square(problem: OptimizationProblem, x: Sequence[float]) -> bool:
    """Whether x passes the check of a CNS, and rightly: its tolerances follow the slopes, which floats may have wrong.
    So the rows also have to be as written at a point nearby."""
    if complementarity_failures(replace(problem, problem_type=ProblemType.CNS), x) != []:
        return False
    nearby = []
    for v in problem.variables:
        value = x[v.col]
        step = (0.05 + 0.05 * (0.618 * v.col % 1.0)) * max(1.0, abs(value))  # uneven, so that errors do not cancel
        nearby.append(min(value + step, v.upper) if v.upper - value >= value - v.lower else max(value - step, v.lower))
    for eq in problem.equations:
        if eq.sense != EqSense.FREE:
            try:
                value, grad = eq.eval_residual(nearby)  # type: ignore[arg-type]
                exact = exact_residual(eq, nearby)
                if exact is None or abs(value - exact) > 1e-12 * _largest_term(eq, grad, nearby):  # more than rounding
                    return False
            except (OpenGAMSError, ArithmeticError, ValueError):
                return False
    return True


def _violation(sense: EqSense, residual: float) -> float:
    if sense == EqSense.EQ:
        return abs(residual)
    return max(0.0, residual if sense == EqSense.LE else -residual)


def _written_residual(eq: EquationIR, x: Sequence[float]) -> Optional[float]:
    interval = residual_interval(eq, x)
    value = middle(interval)
    # Directed rounding can leave a tiny asymmetric interval around an exact zero.
    if interval[0] <= 0 <= interval[1] and value is not None and abs(value) <= 2.0**-49 and _float_residual(eq, x) == 0:
        return 0.0
    return value


def _rounds_to_solution(problem: OptimizationProblem, eq: EquationIR, x: Sequence[float], residual: float,
                        objective: int) -> bool:
    """Can one last-digit correction explain this residual without borrowing slack from other rows?"""
    columns = [problem.objective_col] if eq.row == objective else eq.all_slopes(list(x))
    for j in columns:
        v = problem.variables[j]
        trial = list(x)
        for bound in (v.lower, v.upper):
            trial[j] = math.nextafter(x[j], bound)
            if trial[j] == x[j]:
                continue
            other = _written_residual(eq, trial)
            if other is None or (other > 0) == (residual > 0) or abs(other) < abs(residual):
                continue
            if eq.row == objective:
                return True
            # A shared variable must round the same way in every equation that pins it.
            for row in problem.equations:
                if row is eq or row.row == objective or row.sense == EqSense.FREE:
                    continue
                before, after = _written_residual(row, x), _written_residual(row, trial)
                if before is None or after is None:
                    break
                if before == after or not (_violation(row.sense, before) or _violation(row.sense, after)):
                    continue
                if before / residual != after / other:
                    break
            else:
                return True
    return False


def no_less_feasible(problem: OptimizationProblem, x: Sequence[float], trial: Sequence[float],
                     objective: int) -> bool:
    """Compare absolute violations of the written rows, independently of the solver's scaling."""
    for v, old, new in zip(problem.variables, x, trial):
        if not math.isfinite(new) or not min(v.lower, old) <= new <= max(v.upper, old):
            return False
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        new = _written_residual(eq, trial)
        if new is None:
            return False
        error = _violation(eq.sense, new)
        if error:
            old = _written_residual(eq, x)
            if old is None or (error > _violation(eq.sense, old) and
                               not _rounds_to_solution(problem, eq, trial, new, objective)):
                return False
    return True


def _nonlinear_row_differs(
    eq: EquationIR, variables: Sequence[VariableIR], points: Sequence[Sequence[float]],
    results: Container[int] = (), rounding: bool = True, local: bool = False, allowed: float = INF,
) -> bool:
    slacks = [_slack_unless_different(eq, point) for point in points]
    if None in slacks:
        return True
    node = eq.exact() if eq.exact is not None else None
    if node is None:
        return False

    def bounds(col: int) -> Interval:
        return variables[col].lower, variables[col].upper

    def nearby(col: int) -> Interval:
        value, (low, high) = points[-1][col], bounds(col)
        reach = 0.5 * abs(value) or 1e-3
        return min(value, max(low, value - reach)), max(value, min(high, value + reach))

    lost = min(1e-3 * min(STRICT_TOLERANCE, *slacks), allowed)  # type: ignore[type-var]
    if local and rounding:
        return (loses_constants(node, bounds, lost, INF, results)
                or loses_constants(node, nearby, INF, min(STRICT_TOLERANCE, slacks[-1]), results))  # type: ignore[type-var]
    return loses_constants(node, bounds, lost, min(STRICT_TOLERANCE, max(slacks)) if rounding else INF, results)  # type: ignore[type-var]


def _slack_unless_different(eq: EquationIR, point: Sequence[float]) -> Optional[float]:
    """How far floats may be off in the row at a point; None if they are further off."""
    try:
        value, grad = eq.eval_residual(point)  # type: ignore[arg-type]
        exact = exact_residual(eq, point)
    except (OpenGAMSError, ArithmeticError, ValueError):
        return STRICT_TOLERANCE
    slack = _float_slack(eq, grad, point)
    # Away from a solution lhs - rhs may be large itself, and then its last digits are only rounded
    return None if exact is not None and abs(value - exact) > max(slack, 1e-15 * abs(value)) else slack


def exact_row(eq: EquationIR, fixed: Mapping[int, float]) -> Optional[tuple[Interval, dict[int, Interval]]]:
    """Constant and coefficients of lhs - rhs of a linear row as written, or None if they cannot be determined."""
    return _row_intervals(eq, fixed, eq.exact() if eq.exact is not None else None)


def _row_intervals(
    eq: EquationIR, fixed: Mapping[int, float], node: NLNode | None,
) -> tuple[Interval, dict[int, Interval]] | None:
    if node is None:
        constant = -eq.rhs + math.fsum(c * fixed[col] for col, c in eq.linear_coeffs.items() if col in fixed)
        return (constant,) * 2, {col: (c, c) for col, c in eq.linear_coeffs.items() if col not in fixed}
    return affine_intervals(node, fixed)


def _literal_row(node: NLNode, eq: EquationIR) -> bool:
    """Match sums of distinct literal multiples of variables and at most one constant.

    Only signs change, so no addition or multiplication can round a coefficient.
    Leave subnormal coefficients and very large offsets to the interval check.
    """
    pending = [(node, 1.0)]
    seen: set[int] = set()
    constant = None
    while pending:
        term, sign = pending.pop()
        if type(term) is NLBinOp and term.op in ("+", "-"):
            pending.append((term.right, sign if term.op == "+" else -sign))
            pending.append((term.left, sign))
            continue
        if type(term) is NLBinOp and term.op == "*":
            factor = term.left
            if type(factor) is NLConst:
                value = factor.value
            elif (type(factor) is NLBinOp and factor.op == "*" and type(factor.left) is NLConst
                  and type(factor.right) is NLConst and 1 in (abs(factor.left.value), abs(factor.right.value))):
                value = factor.left.value * factor.right.value
            else:
                return False
            if abs(value) != 1 and type(term.right) is not NLVar:
                return False
            pending.append((term.right, sign * value))
            continue
        if type(term) is NLConst and constant is None and abs(term.value) <= 1e6:
            constant = sign * term.value
        elif (type(term) is NLVar and term.col not in seen and abs(sign) >= sys.float_info.min
              and eq.linear_coeffs.get(term.col) == sign):
            seen.add(term.col)
        else:
            return False
    return len(seen) == len(eq.linear_coeffs) and (constant or 0.0) == -eq.rhs


def _linear_row_differs(
    eq: EquationIR, variables: Sequence[VariableIR], fixed: Mapping[int, float], x: Sequence[float], proven: bool = False,
    allowed: float = INF,
) -> bool:
    """Whether a linear row is, or may be, another one than the equation as written.

    A coefficient with the wrong sign can turn a verdict around as soon as a solver notices it. So can one of which little
    is left, if the row may be off by ``allowed`` only. ``proven`` says that the verdict does not depend on that.
    """
    if eq.exact is None:
        return False
    node = eq.exact()
    if node is not None and not fixed and _literal_row(node, eq):
        return False
    exact = _row_intervals(eq, fixed, node)
    if exact is None:  # not linear as written, such as x**(1 - sum of shares), where the exponent is 0 in floats
        return _nonlinear_row_differs(eq, variables, [x])
    constant = float(sum((Fraction(c) * Fraction(fixed[col]) for col, c in eq.linear_coeffs.items() if col in fixed),
                         -Fraction(eq.rhs)))
    slack = _float_slack(eq, eq.linear_coeffs, x)
    error = max(abs(end - constant) for end in exact[0])
    # A constant of which little is left counts as much as a coefficient, see below
    size = max([abs(eq.rhs), *(abs(c * fixed[col]) for col, c in eq.linear_coeffs.items() if col in fixed)])
    if error > (slack if proven or error <= 1e-9 * size else min(slack, allowed)):
        return True
    absent: Optional[dict[int, Interval]] = None
    for col in exact[1].keys() | eq.linear_coeffs.keys() - fixed.keys():
        have, wanted = eq.linear_coeffs.get(col, 0.0), exact[1].get(col, (0.0, 0.0))
        error = max(abs(end - have) for end in wanted)
        # Ordinary rounding, or nothing but the last of 128 digits, as in x/3 - x/3
        if error <= 1e-12 * abs(have) or wanted[0] <= have <= wanted[1] and error <= 1e-60:
            continue
        # The difference counts as much as the variable can make of it, also one that is no longer in the model
        if col < 0 and absent is None:
            absent = absent_bounds(eq.exact())
        ends = absent[col] if col < 0 and absent is not None else (variables[col].lower, variables[col].upper)
        limit = slack
        if not proven and error > 1e-9 * abs(have):  # terms have cancelled
            is_turned = have > 0.0 >= wanted[0] or have < 0.0 <= wanted[1] or not (have or wanted[0] <= 0.0 <= wanted[1])
            limit = min(1e-3 * slack if is_turned else slack, allowed)
        if error * max(map(abs, ends)) > limit:  # without a bound, any difference does
            return True
    return False


def _float_slack(eq: EquationIR, grad: Mapping[int, float], x: Sequence[float]) -> float:
    """How far floats may be off in a row: 1e-6, or 1e-9 of its largest term; for small coefficients, that of a variable."""
    slack = max(STRICT_TOLERANCE, 1e-9 * max([abs(eq.rhs), *(abs(g * x[col]) for col, g in grad.items())]))
    norm = max(map(abs, grad.values()), default=1.0)
    return min(slack, norm * max(STRICT_TOLERANCE, 1e-9 * max(abs(x[col]) for col in grad))) if 0.0 < norm < 1.0 else slack


def without_large_offsets(
    problem: OptimizationProblem, solve: Callable[[OptimizationProblem], SolveResult]
) -> SolveResult:
    """Solve with the large fixed variables of linear rows counted from their value, and undo that in the result.

    With y fixed at 1e16, y - x - 1e16 is 0 in floats for any x up to 1, so a solver may stop anywhere. The constant
    that is left, as the equation is written, is exact. Coefficients stay, and with them all marginals.
    """
    fixed = {v.col: v.lower for v in problem.variables if v.lower == v.upper}
    linear = [eq for eq in problem.equations if eq.nl_node is None and eq.nl_eval is None]
    large = {col: fixed[col] for eq in linear for col, c in eq.linear_coeffs.items()
             if col in fixed and 1e-13 * abs(c * fixed[col]) > STRICT_TOLERANCE and col != problem.objective_col}
    if not large or any(eq.nl_node is None and eq.nl_eval is not None for eq in problem.equations):
        return solve(problem)
    written = {col: NLBinOp("+", NLVar(col), NLConst(value)) for col, value in large.items()}
    rows: list[EquationIR] = []
    for eq in problem.equations:
        if eq.nl_node is not None:
            used = eq.nl_node.referenced_vars()
            if used & large.keys():
                node = remap_columns(eq.nl_node, {col: col for col in used}, written)
                eq = replace(eq, nl_node=node, nl_eval=node.eval_and_grad, exact=None)
        elif eq.linear_coeffs.keys() & large.keys():
            known = exact_row(eq, fixed) if eq.exact is not None else None
            constant = middle(known[0]) if known is not None else None
            terms = {col: Fraction(c) * Fraction(fixed[col]) for col, c in eq.linear_coeffs.items() if col in fixed}
            rest = Fraction(eq.rhs) - sum(terms.values()) if constant is None else -Fraction(constant)
            eq = replace(eq, rhs=float(rest + sum(term for col, term in terms.items() if col not in large)), exact=None)
        rows.append(eq)
    result = solve(replace(problem, equations=rows, variables=[
        replace(v, lower=0.0, upper=0.0, initial=0.0) if v.col in large else v for v in problem.variables]))
    if result.primal:
        result.primal = [large.get(col, value) for col, value in enumerate(result.primal)]
        for eq in linear:
            if result.equation_levels and eq.linear_coeffs.keys() & large.keys():
                result.equation_levels[eq.row] = math.fsum(c * result.primal[col] for col, c in eq.linear_coeffs.items())
    return result


_Checks = Iterator[tuple[EquationIR, Interval | None]]


def _square_failures(
    problem: OptimizationProblem, x: Sequence[float], last_digit: bool = False, *, batch: bool = False,
) -> Iterator[tuple[float, str]]:
    """What keeps x from solving a CNS. Bounds and equations hold to 1e-6, however large the numbers are."""
    for v in problem.variables:
        outside = max(v.lower - x[v.col], x[v.col] - v.upper)
        if outside > STRICT_TOLERANCE:
            yield outside, f"{v.full_name} = {x[v.col]} is outside its bounds [{v.lower}, {v.upper}]"
    rows = iter(problem.equations)
    if batch and problem.num_eqs >= 1000 and _cns_decimal_context():
        rows = _bulk_checks(problem, x, rows)
    checks = _square_limits(problem, x, last_digit, rows)
    for eq, limits in checks:
        if limits is None:
            yield INF, f"Equation {eq.full_name} is undefined at the solution of the others"
            continue
        low, high = residual_interval(eq, x, accept=limits)
        verdict = _settle((low, high), limits)
        if verdict is None:
            yield 0.0, f"{eq.full_name} is between {low:.3e} and {high:.3e}, too uncertain to check it"
        elif not verdict:
            gap = low if eq.sense == EqSense.LE else -high if eq.sense == EqSense.GE else max(low, -high)
            yield gap, f"Equation {eq.full_name} is violated by {gap:.3e}"


def _bulk_checks(problem: OptimizationProblem, x: Sequence[float], rows: Iterator[EquationIR]) -> Iterator[EquationIR]:
    # Only the runtime's original rows are stable across a batch. User
    # callbacks may change x or the graph on the very next call.
    from functools import partial

    from opengams.lang.runtime import Originals

    if type(x) is not list or not all(type(v) is float for v in x) or not all(
        type(e.exact) is partial and getattr(e.exact.func, "__func__", None) is Originals.get
        and (e.nl_eval is None or getattr(e.nl_eval, "__func__", None) is NLNode.eval_and_grad)
        for e in problem.equations
    ):
        return rows
    try:
        from opengams.lang.enclosure import unresolved
    except ImportError:
        return rows
    return unresolved(rows, x, STRICT_TOLERANCE)


def written_gradient(eq: EquationIR, x: Sequence[float]) -> Optional[dict[int, float]]:
    """Slopes of the graph used to enclose the residual. Keep callback-only rows on their own evaluator."""
    node = eq.exact() if eq.exact is not None else eq.nl_node
    if node is None:
        return eq.eval_residual(x)[1]  # type: ignore[arg-type]
    return _with_seen_slopes(eq, node, x, precise_gradient(node, x))


def _with_seen_slopes(
    eq: EquationIR, node: NLNode, x: Sequence[float], grad: Optional[dict[int, float]]
) -> Optional[dict[int, float]]:
    """Fill in slopes that the graph leaves open: all of them if grad is None, else those that are 0, as at a kink."""
    if grad is not None and all(grad.values()):
        return grad
    if grad is None and eq.nl_node is None and eq.nl_eval is None:
        row = affine_intervals(node, {})
        if row is not None:
            return {j: lo if lo > 0 else hi for j, (lo, hi) in row[1].items() if j >= 0 and (lo > 0 or hi < 0)}
    try:
        solver = eq.eval_residual(x)[1]  # type: ignore[arg-type]
    except (OpenGAMSError, ArithmeticError, ValueError):
        return grad
    seen = seen_slopes(node, x, {col: g for col, g in solver.items() if grad is None or grad.get(col) == 0.0})
    return grad if seen is None else {**(grad or {}), **seen}


def _unit_slope(eq: EquationIR) -> Optional[int]:
    """A variable alone on one side and absent from the other has slope of magnitude one."""
    node = eq.exact() if eq.exact is not None else None
    if type(node) is NLBinOp and node.op in ("+", "-"):
        for var, other in ((node.left, node.right), (node.right, node.left)):
            if type(var) is NLVar and var.col not in other.referenced_vars():
                return var.col
    return None


def _square_limits(
    problem: OptimizationProblem, x: Sequence[float], last_digit: bool, rows: Iterator[EquationIR]
) -> _Checks:
    for eq in rows:
        if not is_defined(eq, x):
            yield eq, None
            continue
        if eq.sense == EqSense.FREE:
            continue
        if not last_digit and _unit_slope(eq) is not None:
            allowed = STRICT_TOLERANCE
        else:
            grad = written_gradient(eq, x)
            if grad is None:
                allowed = 0.0
            elif not grad:
                # A genuinely constant original row keeps its absolute
                # tolerance. A variable term cancelled to zero cannot
                # borrow a spurious nonzero slope from the solver.
                node = eq.exact() if eq.exact is not None else eq.nl_node
                folded = eq.eval_residual(x)[1]  # type: ignore[arg-type]
                spurious = any(g and problem.variables[col].lower < problem.variables[col].upper for col, g in folded.items())
                allowed = 0.0 if spurious and node is not None and node.referenced_vars() else STRICT_TOLERANCE
                if last_digit and allowed:
                    grad = folded
            elif not any(grad.values()):
                allowed = 0.0
            else:
                # A zero slope must not inflate the scale through a large level.
                nonzero = {col: g for col, g in grad.items() if g}
                allowed = min(STRICT_TOLERANCE, _float_slack(eq, nonzero, x))
            if last_digit and grad:
                allowed += sum(abs(g) * math.ulp(x[col]) for col, g in grad.items()
                               if problem.variables[col].lower < problem.variables[col].upper)
        limits = (-INF if eq.sense == EqSense.LE else -allowed, INF if eq.sense == EqSense.GE else allowed)
        yield eq, limits


def holds(sense: EqSense, residual: Interval) -> Optional[bool]:
    """Whether an equation that no variable can repair is satisfied. None if the interval does not settle it."""
    allowed = (
        -INF if sense in (EqSense.LE, EqSense.FREE) else -STRICT_TOLERANCE,
        INF if sense in (EqSense.GE, EqSense.FREE) else STRICT_TOLERANCE)
    return _settle(residual, allowed)


def _settle(residual: Interval, allowed: Interval) -> Optional[bool]:
    if allowed[0] <= residual[0] and residual[1] <= allowed[1]:
        return True
    return False if residual[1] < allowed[0] or residual[0] > allowed[1] else None


def _float_residual(eq: EquationIR, x: Sequence[float]) -> Optional[float]:
    try:
        return eq.eval_residual(x)[0]  # type: ignore[arg-type]
    except (OpenGAMSError, ArithmeticError, ValueError):  # such as a derivative that is infinite
        return None


def check_constant_rows(problem: OptimizationProblem) -> tuple[Optional[str], list[str], OptimizationProblem]:
    """Settle the equations in which only fixed variables are left, exactly.

    A variable that is written in such an equation, but cancelled, may have any value within its bounds.
    Returns an error if one does not hold, the names of those that cannot be settled, and the problem to solve.
    There a row that the solver, which only knows floats, might judge differently is turned into =n=.
    """
    x = [v.lower if v.lower == v.upper else 0.0 for v in problem.variables]
    ranges = [v.lower if v.lower == v.upper else (v.lower, v.upper) for v in problem.variables]
    undecided = list(problem.undecided)
    equations = list(problem.equations)
    for n, eq in enumerate(problem.equations):
        if eq.sense == EqSense.FREE or eq.pair_col >= 0 or not _is_constant(eq, problem.variables):
            continue
        low, high = residual_interval(eq, ranges)
        verdict = holds(eq.sense, (low, high))
        if verdict is False:
            gap = max(low, -high)
            return f"Equation {eq.full_name} has only fixed variables or terms that cancel and is infeasible by {gap:g}", [], problem
        if verdict is None:
            undecided.append(eq.full_name)
        elif low == high and _float_residual(eq, x) == low:
            continue
        if problem.problem_type not in NO_OBJECTIVE_TYPES:  # these count their rows
            equations[n] = replace(eq, sense=EqSense.FREE)
    changed = any(new is not old for new, old in zip(equations, problem.equations))
    return None, undecided, replace(problem, equations=equations) if changed else problem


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
    if own is None and not any(variables[j].lower < variables[j].upper for j in grad) and _is_constant(eq, variables):
        return tol
    unfixed = [(abs(g), variables[col]) for col, g in grad.items() if variables[col].lower < variables[col].upper]
    limit = step(own) if own is not None else tol
    move = max((g * min(step(v), limit) for g, v in unfixed if v.lower < x[v.col] < v.upper), default=0.0)
    if own is not None:
        move = max(move, abs(grad.get(own.col, 0.0)) * limit)
    if move == 0.0:
        move = max((g * min(step(v), limit) for g, v in unfixed), default=0.0)
    allowed = min(tol, move)
    if own is not None:
        # A different free variable can excuse only a residual small
        # compared with terms actually present at this point.
        change = abs(grad.get(own.col, 0.0)) * limit
        if allowed > change:
            # Intermediate terms may cancel entirely in the written row.
            largest = max([abs(eq.rhs), *(abs(g * x[col]) for col, g in grad.items())])
            allowed = min(allowed, max(change, tol * largest, 1e-3 * tol))
    return allowed


def complementarity_failures(
    problem: OptimizationProblem, x: Sequence[float], tol: float = STRICT_TOLERANCE
) -> Optional[list[tuple[float, str]]]:
    """Where x fails to solve an MCP or CNS, as (amount, message); None if the equations cannot be evaluated at x.

    Every variable has to be within its bounds, exactly: solvers can always move it there. With F = lhs - rhs,
    a matched row then needs F = 0, or F > 0 and x at its lower, or F < 0 and x at its upper bound. F is known as
    ``residual_interval``, all of which has to agree. A row that this does not settle fails with the amount 0.
    """
    try:
        return list(_failures(problem, x, tol, batch=True))
    except (OpenGAMSError, ArithmeticError, ValueError):
        return None


def is_undecided(problem: OptimizationProblem, x: Sequence[float]) -> bool:
    """Whether x may solve an MCP, or be as close to it as floats come, but this cannot be shown."""
    failures = complementarity_failures(problem, x)
    return bool(failures) and (max(failures)[0] == 0.0 or solves_mcp(problem, x, last_digit=True))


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
    problem: OptimizationProblem, x: Sequence[float], tol: float, last_digit: bool = False, *, batch: bool = False,
) -> Iterator[tuple[float, str]]:
    if len(x) != problem.num_vars or not all(map(math.isfinite, x)):
        raise ValueError("not a point")
    if problem.problem_type == ProblemType.CNS:
        yield from _square_failures(problem, x, last_digit, batch=batch)
        return
    for v in problem.variables:
        outside = max(v.lower - x[v.col], x[v.col] - v.upper)
        if outside > 0.0:
            yield outside, f"{v.full_name} = {x[v.col]} is outside its bounds [{v.lower}, {v.upper}]"
    held: dict[int, tuple[float, float]] = {}  # bound and F of the variables that only a bound nearby holds in place
    rows: list[tuple[EquationIR, Mapping[int, float]]] = []
    for eq in problem.equations:
        var = problem.variables[eq.pair_col] if eq.pair_col >= 0 else None
        if var is not None and var.lower == var.upper:
            continue
        # If one term alone earns the absolute limit, no other partial can raise it.
        allowed = 0.0
        col = _unit_slope(eq) if not last_digit else None
        if col is not None:
            v = problem.variables[col]
            if (var is None or var.upper - var.lower >= 1000 * tol) and v.upper - v.lower >= 1000 * tol and (
                v is var or v.lower < x[col] < v.upper and (var is None or abs(x[col]) >= 1)
            ):
                allowed = tol
        written: Optional[dict[int, float]] = {}
        node = eq.exact() if not allowed and eq.nl_node is not None and eq.exact is not None else None
        if node is not None:
            (low, high), written = precise_row(node, x, None if last_digit else tol)
            if not allowed and (last_digit or low <= tol and high >= -tol) and not low == high == 0.0:
                known = 0.0 if written is None or last_digit else zero_tolerance(eq, written, x, problem.variables, tol)
                if not -known <= low <= high <= known:  # each slope that is looked up costs an evaluation of the row
                    written = _with_seen_slopes(eq, node, x, written)
        else:
            low, high = residual_interval(eq, x)
        if low == high == 0.0:  # floats may have no value or slope there
            rows.append((eq, {}))
            continue
        if not allowed and (last_digit or low <= tol and high >= -tol):
            if node is None:
                written = written_gradient(eq, x)
            if written is not None:
                allowed = zero_tolerance(eq, written, x, problem.variables, tol)
        grad = written or {}
        rows.append((eq, grad))
        if last_digit:
            allowed += sum(abs(g) * math.ulp(x[col]) for col, g in grad.items()
                           if problem.variables[col].lower < problem.variables[col].upper)
        accepted = -allowed, allowed
        if var is not None:
            # At a bound F may have the sign that holds the variable there, as long as F times the distance is small
            near = min(tol, 1e-3 * (var.upper - var.lower))
            below, above = x[var.col] - var.lower, var.upper - x[var.col]
            accepted = (
                -max(allowed, tol / above if above > 0.0 else INF) if above <= near else -allowed,
                max(allowed, tol / below if below > 0.0 else INF) if below <= near else allowed)
        verdict = _settle((low, high), accepted)
        if verdict:
            if var is not None and (high > allowed or low < -allowed):
                bound = var.lower if high > allowed else var.upper
                if x[var.col] != bound:
                    held[var.col] = bound, max(low, -high)
            continue
        if written is None:
            yield 0.0, f"Cannot enclose the slope of {eq.full_name}"
            continue
        if verdict is None:
            yield 0.0, f"{eq.full_name} is between {low:.3e} and {high:.3e}, too uncertain to check it"
        elif var is None:
            yield max(low, -high), f"Equation {eq.full_name} is violated by {max(low, -high):.3e}"
        else:
            yield (
                min(max(low, -high), below if low > 0.0 else above),
                f"{eq.full_name} = {low if low > 0.0 else high:.3e} is not complementary to {var.full_name} = "
                f"{x[var.col]:.6g} in [{var.lower:g}, {var.upper:g}]")
    if not held:
        return
    # The solution has them at the bound itself. There p**(-0.5) is no large number that holds p at 0, but undefined
    point = list(x)
    for col, (bound, _) in held.items():
        point[col] = bound
    bounds = {col: bound for col, (bound, _) in held.items()}
    for eq, grad in rows:  # also linear ones: (1e16 + 1 - 1e16)/sqrt(p) is 0 in floats
        if all(map(math.isfinite, residual_interval(eq, point))):  # not is_defined: floats may leave a rest of 1 - 1/3 - 2/3
            continue
        node = eq.exact() if eq.exact is not None else eq.nl_node
        if node is None or not has_limit(node, x, bounds):
            col = next((col for col in grad if col in held), next(iter(held)))
            bound, amount = held[col]
            yield amount, (
                f"{problem.variables[col].full_name} = {x[col]:.6g} is close to its bound {bound:g}, "
                f"but {eq.full_name} is undefined there")


def row_violations(problem: OptimizationProblem, x: list[float], tol: float = 1e-6) -> Optional[list[float]]:
    """Amounts above ``tol`` by which equations and bounds are violated at x; None if x cannot be evaluated."""
    if problem.problem_type == ProblemType.MCP:
        failures = complementarity_failures(problem, x, tol)
        return None if failures is None else [amount for amount, _ in failures if amount > 0.0]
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


def _largest_term(eq: EquationIR, grad: Mapping[int, float], x: Sequence[float]) -> float:
    """The largest number that floats meet when they evaluate the row; its last digits are lost."""
    terms = [abs(eq.rhs), *(abs(g * x[col]) for col, g in grad.items())]
    if eq.nl_node is not None:
        terms += map(abs, eq.nl_node._sweep(x)[1].values())  # type: ignore[arg-type]
    return max(terms)


def _row_tolerance(
    problem: OptimizationProblem, eq: EquationIR, x: Sequence[float], res: float, grad: Mapping[int, float], tol: float,
) -> tuple[float, float, float]:
    """What a residual may be, also divided by the largest coefficient of the row, and that coefficient."""
    # Use ONLY variables present in THIS row for magnitude scaling (never global max_abs_x!),
    # so unrelated large variables or zeroed Big-M columns cannot mask real row violations.
    terms = eq.linear_coeffs if eq.is_linear and eq.linear_coeffs else grad
    row_norm = max((abs(g) for g in terms.values()), default=1.0)
    row_max_ax = max((abs(g * x[col]) for col, g in terms.items()), default=0.0)
    row_max_x = max((abs(x[col]) for col in terms), default=1.0)
    excused = 0.0
    for col, g in terms.items():
        v = problem.variables[col]
        if not (problem.problem_type in DISCRETE_TYPES and v.var_type in (VarType.BINARY, VarType.INTEGER)):
            room = x[col] - v.lower if (g > 0.0) == (res > 0.0) else v.upper - x[col]
            excused += abs(g) * max(0.0, min(room, 1e-9 * abs(x[col])))
    return (
        max(tol, min(excused, 1e-9 * max(abs(eq.rhs), row_max_ax))),
        max(tol, min(excused / (row_norm or 1.0), 1e-9 * max(1.0, row_max_x))),
        row_norm,
    )


def unmet(problem: OptimizationProblem, x: Sequence[float]) -> Optional[str]:
    """What a point violates most, in words; None if it satisfies the model within the tolerance.

    The equations as written decide, and floats only where an interval does not settle them. What the last digit of a
    variable explains is no violation of an MCP or CNS.
    """
    if len(x) != problem.num_vars or not all(map(math.isfinite, x)):
        return "the solver returned no point"
    if problem.missed:  # such a row has left the model, so nothing at the point can show that
        off, name = max(problem.missed)
        return f"the point violates {name} by {off:.3e}"
    if problem.problem_type in NO_OBJECTIVE_TYPES:
        # A row that a fixed variable obviates needs no value.
        rows = (eq for eq in problem.equations if eq.pair_col < 0
                or problem.variables[eq.pair_col].lower != problem.variables[eq.pair_col].upper)
        if missing := next((eq for eq in rows if not is_defined(eq, x)), None):
            return f"{missing.full_name} is not defined at the point"
        failures = complementarity_failures(problem, x)
        if failures is None:
            return None
        amount, text = max(failures, default=(0.0, ""))
        if amount <= STRICT_TOLERANCE or solves_mcp(problem, x, last_digit=True):
            # No interval may settle a row without free variables. Then floats decide, as in other models.
            fixed = (eq for eq in problem.equations if eq.pair_col < 0 and _is_constant(eq, problem.variables))
            off, name = max(((_missed(problem, eq, x), eq.full_name) for eq in fixed), default=(0.0, ""))
            return f"the point violates {name} by {off:.3e}" if off > 0.0 else None
        return text
    worst = 0.0, ""
    for eq in problem.equations:
        amount = _missed(problem, eq, x)
        if amount > worst[0]:
            worst = amount, eq.full_name
    if worst[0] == INF:
        return f"{worst[1]} is not defined at the point"
    if worst[1]:
        return f"the point violates {worst[1]} by {worst[0]:.3e}"
    for v in problem.variables:
        value = x[v.col]
        limit = min(max(value, v.lower), v.upper)
        if abs(value - limit) > max(STRICT_TOLERANCE, 1e-9 * max(abs(value), abs(limit))):
            return f"{v.full_name} is outside its bounds at the point"
        if (problem.problem_type in DISCRETE_TYPES and v.var_type in (VarType.BINARY, VarType.INTEGER)
                and abs(value - round(value)) > STRICT_TOLERANCE):
            return f"{v.full_name} is not an integer at the point"
    return None


def _missed(problem: OptimizationProblem, eq: EquationIR, x: Sequence[float]) -> float:
    """By how much a row is off, 0 within its tolerance and infinite if it has no value."""
    if eq.sense == EqSense.FREE:
        return 0.0
    grad: Mapping[int, float] = {}
    seen: Optional[float]
    try:
        seen, grad = eq.eval_residual(x)  # type: ignore[arg-type]
    except (OpenGAMSError, ArithmeticError, ValueError):
        try:  # such as sqrt(0), which has a value but no derivative
            seen = eq.nl_node.value_at(x) if eq.nl_node is not None else None
        except (OpenGAMSError, ArithmeticError, ValueError):
            seen = None
    if seen is not None and not math.isfinite(seen):
        seen = None
    try:
        low, high = residual_interval(eq, x)
    except (OpenGAMSError, ArithmeticError, ValueError):
        low, high = -INF, INF

    def off(value: float) -> float:
        amount = abs(value) if eq.sense == EqSense.EQ else value if eq.sense == EqSense.LE else -value
        if amount <= STRICT_TOLERANCE:
            return 0.0
        absolute, scaled, norm = _row_tolerance(problem, eq, x, value, grad, STRICT_TOLERANCE)
        allowed = min(absolute, scaled * norm) if 0.0 < norm < 1.0 else absolute
        return amount if amount > max(STRICT_TOLERANCE, allowed) else 0.0

    nearest = low if low > 0.0 else high if high < 0.0 else 0.0
    if amount := off(nearest):
        return amount
    if not (off(low) or off(high)):
        return 0.0
    if seen is not None:
        return off(seen)
    return 0.0 if math.isfinite(low) and math.isfinite(high) else INF


def verify_primal_feasibility(
    problem: OptimizationProblem,
    x: list[float],
    feas_tol: float = 1e-5,
    int_tol: float = 1e-6,
    check_integrality: bool = True,
) -> tuple[bool, float, str]:
    """Independently verify bounds, equation residuals, finiteness, and integrality for primal vector x.

    Large rows may be off by 1e-9 of their size, but only as far as variables that can still move would make up for
    it. A constant or fixed variable of 1e16 excuses nothing, and there the equation as written is evaluated exactly.
    """
    if len(x) != problem.num_vars:
        return False, float("inf"), f"Primal vector length {len(x)} != {problem.num_vars}"
    if problem.problem_type in NO_OBJECTIVE_TYPES:
        failures = complementarity_failures(problem, x, min(feas_tol, 1e-6))
        if failures is None:
            return False, float("inf"), "The equations cannot be evaluated at the point"
        return not failures, *max(failures, default=(0.0, ""))

    max_viol = 0.0
    worst_msg = ""
    discrete = problem.problem_type in DISCRETE_TYPES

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
        if check_integrality and discrete and v.var_type in (VarType.BINARY, VarType.INTEGER):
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

    # Beyond a large bound, 1e-9 of it may be a lot, so the rows have to hold on the bound instead
    x = [min(max(val, v.lower), v.upper) if max(v.lower - val, val - v.upper) > feas_tol else val
         for v, val in zip(problem.variables, x)]

    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            if not is_defined(eq, x):
                return False, float("inf"), f"Equation {eq.full_name} is undefined at the point"
            continue
        try:
            try:
                res, grad = eq.eval_residual(x)
            except OpenGAMSError:  # such as sqrt(0), which has a value but no derivative
                if eq.nl_node is None:
                    raise
                res, grad = eq.nl_node.value_at(x), {}
        except Exception as exc:
            return False, float("inf"), f"Evaluation error in {eq.full_name}: {exc}"
        if not math.isfinite(res):
            return False, float("inf"), f"Non-finite residual in {eq.full_name}: {res}"
        if 1e-13 * _largest_term(eq, grad, x) > feas_tol:
            low, high = residual_interval(eq, x)
            if not (math.isfinite(low) and math.isfinite(high)):
                return False, float("inf"), f"{eq.full_name} is too uncertain to check it: its terms are too large"
            res = low if eq.sense == EqSense.GE or eq.sense == EqSense.EQ and -low > high else high

        if eq.sense == EqSense.EQ:
            viol = abs(res)
        elif eq.sense == EqSense.LE:
            viol = max(0.0, res)
        elif eq.sense == EqSense.GE:
            viol = max(0.0, -res)
        else:
            viol = 0.0

        abs_tol, norm_tol, row_norm = _row_tolerance(problem, eq, x, res, grad, feas_tol)
        norm_viol = (viol / row_norm) if row_norm > 0.0 else viol
        is_violated = (viol > abs_tol) or (row_norm > 0.0 and row_norm < 1.0 and norm_viol > norm_tol)
        if viol > STRICT_TOLERANCE and _is_constant(eq, problem.variables):
            # No solver can repair such a row, so a tolerance relative to its terms would only hide that it is wrong
            is_violated = holds(eq.sense, residual_interval(eq, x)) is False

        if is_violated:
            eff_viol = max(viol, norm_viol if row_norm < 1.0 else viol)
            if eff_viol > max_viol or not worst_msg:
                max_viol = max(max_viol, eff_viol)
                worst_msg = f"Equation {eq.full_name} violated by {viol:.3e} (norm {norm_viol:.3e})"

    return (not worst_msg), max_viol, worst_msg
