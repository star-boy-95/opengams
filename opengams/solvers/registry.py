"""Pluggable solver registry supporting built-in and auto-detected open-source solvers."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Callable, Optional, Union, cast

from opengams.gdx.model import NA
from opengams.errors import EvaluationError, OpenGAMSError, SolverError
from opengams.ir import (
    DISCRETE_TYPES,
    NO_OBJECTIVE_TYPES,
    EqSense,
    EquationIR,
    STRICT_TOLERANCE,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VarType,
    accurate_residual,
    as_given,
    check_complete,
    check_constant_rows,
    constant_objective,
    exact_residual,
    exact_row,
    is_defined,
    misjudged_rows,
    no_less_feasible,
    residual_interval,
    unmet,
    validate_problem,
    verify_primal_feasibility,
)
from opengams.lang.ad import NLAbsent, extract_linear_var_from_nl
from opengams.lang.precise import _post_order, precise_interval
from opengams.solvers.base import SolverBackend
from opengams.solvers.bonmin import BonminSolver
from opengams.solvers.clarabel import ClarabelSolver
from opengams.solvers.confirm import confirm_result, confirmation_budget
from opengams.solvers.duality import _Claim, is_small, is_unproven
from opengams.solvers.external import GLPKCliSolver, HiGHSSolver, SciPySolver
from opengams.solvers.ipopt import (
    IPOPTSolver, SolveTimer, _equation_level, _in_units, _restore_objective, _scaled_objective, _Session, _variable_sizes, is_solution,
    own_optimum, recheck_minimum,
)
from opengams.solvers.mcp import SemismoothMCPSolver
from opengams.solvers.minlp import BranchAndBoundMINLPSolver
from opengams.solvers.mip import BranchAndBoundMIPSolver
from opengams.solvers.nlp import (
    AugmentedLagrangianNLPSolver, _center_objective, _find_eliminable_obj_eq, _least_residual, _least_squares,
    _nearby_slopes, _nudge_interior, _without_constant,
)
from opengams.solvers.scip import SCIPSolver
from opengams.solvers.simplex import SimplexLPSolver

logger = logging.getLogger(__name__)

NONLINEAR_TYPES = (
    ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.CNS, ProblemType.RMINLP, ProblemType.RMIQCP)

# What solvers for linear models also take: QCP is solved by the default for nonlinear models
LINEAR_TYPES = (ProblemType.LP, ProblemType.RMIP, ProblemType.MIP, ProblemType.QCP)

MINLP_TYPES = (ProblemType.MINLP, ProblemType.MIQCP, ProblemType.RMINLP, ProblemType.RMIQCP)

# Commercial local NLP solvers that GAMS models commonly request; IPOPT stands in for them, with a notice
IPOPT_STANDS_IN_FOR = {"conopt", "conopt3", "conopt4", "knitro", "minos", "snopt"}

# Commercial and other solvers for linear and quadratic models; the automatic choice stands in for them, with a notice
OTHER_LP_SOLVERS = {"cplex", "cplexd", "gurobi", "xpress", "mosek", "copt", "cbc", "soplex", "scip", "osicplex", "osigurobi",
                    "osixpress", "osimosek", "osl", "xa", "bdmlp", "bdmlpd", "cplexmip"}

# The same for solvers of MINLP and MIQCP models and their relaxations
OTHER_MINLP_SOLVERS = {"bonmin", "bonminh", "couenne", "dicopt", "sbb", "baron", "scip", "shot", "knitro", "antigone",
                       "alphaecp", "lindo", "lindoglobal", "octeract", "xpress", "cplex", "gurobi", "mosek", "copt"}

# The same for MCP solvers, which the automatic choice for MCP models replaces
PROPRIETARY_MCP_SOLVERS = {"path", "pathc", "pathnlp", "miles", "nlpec"}

# Above this many rows the pure Python MCP solver is slow
LARGE_MCP = 500


# Statements about the model, which are only true if the solver saw the right one
_DEFINITE = (
    ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTEGER_SOLUTION, ModelStatus.SOLVED,
    ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE, ModelStatus.UNBOUNDED,
)
SMALL_NLP = 500  # the built-in NLP solver is impractical beyond this many rows or columns
IPOPT_FIRST_ITERS = 3000

_UNSETTLED = (
    ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.INTERMEDIATE_INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.ERROR_UNKNOWN,
)


# Functions that jump somewhere, or whose slope or curvature does
_KINKED = {"abs", "min", "max", "arctan2", "signpower", "sllog10", "slrec", "ncpvupow", "ncpvusin"}


def _has_kinks(problem: OptimizationProblem) -> bool:
    """Whether curvature can say nothing about a point, as where the arguments of max() are equal."""
    seen: set[int] = set()
    stack = [eq.nl_node for eq in problem.equations if eq.nl_node is not None]
    while stack:
        node = stack.pop()
        if getattr(node, "op", "") in _KINKED:
            return True
        for child in node.children():
            if id(child) not in seen:
                seen.add(id(child))
                stack.append(child)
    return False


def _row_scale(eq: EquationIR, x: list[float], grad: dict[int, float]) -> float:
    return max(abs(eq.rhs - eq.solver_shift), max((abs(a * x[j]) for j, a in grad.items()), default=0.0))


def _active_rows(problem: OptimizationProblem, x: list[float]) -> set[int]:
    active = set()
    for eq in problem.equations:
        if eq.sense == EqSense.EQ:
            active.add(eq.row)
        elif eq.sense != EqSense.FREE:
            residual, _ = accurate_residual(eq, x)
            if abs(residual) <= STRICT_TOLERANCE * _row_scale(eq, x, eq.all_slopes(x)):
                active.add(eq.row)
    return active


def _same_point(problem: OptimizationProblem, x: list[float], y: list[float]) -> bool:
    for v, a, b in zip(problem.variables, x, y):
        if v.col == problem.objective_col:
            continue
        # Allow roundoff when the solver maps a zero back from its scaled units.
        rounding = min(STRICT_TOLERANCE, 8 * math.ulp(max(1.0, abs(v.initial))))
        tol = max(STRICT_TOLERANCE * max(abs(a), abs(b)), rounding)
        if (abs(a - b) > tol or (a <= v.lower + tol) != (b <= v.lower + tol)
                or (a >= v.upper - tol) != (b >= v.upper - tol)):
            return False
    return _active_rows(problem, x) == _active_rows(problem, y)


def _builtin_curvature(x: list[float], free: list[int], rows: list[list[float]],
                       terms: list[tuple[EquationIR, float]]) -> bool:
    """Without NumPy, difference exact gradients and test the projected matrix by elimination."""
    from opengams.solvers.relaxation import _eliminate

    n = len(free)
    # Project and difference in the same units, including when the quantities differ by orders of magnitude.
    sizes = [abs(x[j]) or 1.0 for j in free]
    normals = []
    for row in rows:
        norm = max(abs(a * b) for a, b in zip(row, sizes)) or 1.0
        normals.append({k: a * sizes[k] / norm for k, a in enumerate(row) if a})
    tangent = [_least_squares([float(i == j) for j in range(n)], normals)[0] for i in range(n)]
    eps = math.ulp(1.0) ** (1 / 3)

    def difference(j: int, size: float, step: float) -> list[float]:
        left, right = x[:], x[:]
        left[j] -= size * step
        right[j] += size * step
        slopes = [(eq.all_slopes(left), eq.all_slopes(right), w) for eq, w in terms if w and not eq.is_linear]
        return [s * math.fsum(w * (b.get(k, 0.0) - a.get(k, 0.0)) for a, b, w in slopes) / (2 * step)
                for k, s in zip(free, sizes)]

    h = []
    error = [0.0] * n
    for i, (j, size) in enumerate(zip(free, sizes)):
        h.append(difference(j, size, eps))
        # A flat fourth power looks strictly convex at any one step size.
        for k, (a, b) in enumerate(zip(h[-1], difference(j, size, 2 * eps))):
            # Bound each uncertain cross term using 2|uv| <= u² + v².
            error[i] += abs(a - b) / 2
            error[k] += abs(a - b) / 2
    if not all(map(math.isfinite, error)) or not all(math.isfinite(a) for row in h for a in row):
        return False
    scale = max(abs(a) for row in h for a in row) or 1.0
    for i in range(n):
        h[i][i] -= eps**2 * n * scale + error[i]

    def dot(a: list[float], b: list[float]) -> float:
        return math.fsum(u * v for u, v in zip(a, b))

    projected = [[dot(d, row) for row in h] for d in tangent]
    # P H P is zero on constraint normals. Add I - P there before testing strict positivity.
    matrix = [[dot(d, row) + scale * ((i == j) - d[j])
               for j, row in enumerate(projected)] for i, d in enumerate(tangent)]
    # Gradient differences need not be symmetric. Elimination reads only the upper triangle.
    for i in range(n):
        for j in range(i):
            matrix[j][i] = (matrix[i][j] + matrix[j][i]) / 2
    return _eliminate(matrix) and all(matrix[i][i] > 0 for i in range(n))


def _terms_that_move(problem: OptimizationProblem, x: list[float], grads: dict[int, dict[int, float]]) -> dict[int, float]:
    """For each row the size of its largest term that can change without breaking an equality or bound, as x in q + x if q = 1e11."""
    free = [v.col for v in problem.variables if v.col != problem.objective_col and v.lower < x[v.col] < v.upper]
    sizes = [abs(x[j]) or 1.0 for j in free]

    def across(vector: list[float], basis: list[list[float]]) -> list[float]:
        for _ in range(2):  # the second pass removes the rounding of the first one
            for unit in basis:
                share = math.fsum(a * b for a, b in zip(vector, unit))
                vector = [a - share * b for a, b in zip(vector, unit)]
        return vector

    basis: list[list[float]] = []
    for eq in problem.equations:
        if eq.sense == EqSense.EQ and problem.objective_col not in grads[eq.row]:
            normal = [grads[eq.row].get(j, 0.0) * size for j, size in zip(free, sizes)]
            norm = math.hypot(*normal)
            rest = across([a / norm for a in normal], basis) if norm else []
            norm = math.hypot(*rest)
            if norm > 1e-10:
                basis.append([a / norm for a in rest])
    moves = {j: math.hypot(*across([float(j == k) for k in free], basis)) * abs(x[j]) for j in free}
    return {row: max((abs(a) * moves[j] for j, a in grad.items() if j in moves), default=0.0) for row, grad in grads.items()}


def _needed_rows(
    problem: OptimizationProblem, result: SolveResult, deadline: float
) -> Optional[tuple[OptimizationProblem, SolveResult]]:
    """Leave out all inequalities without which the point stays stationary, and fit the prices again. None if that fails.

    An idle row next to a binding one can take a share of the price, and so of the curvature, or even all of it. So only rows
    without slack but rounding count, and of these only the ones that are needed, tried from the least tight one on.
    """
    x = result.primal
    grads = {eq.row: eq.all_slopes(x) for eq in problem.equations if eq.sense != EqSense.FREE}
    terms = _terms_that_move(problem, x, grads)
    idle, slack = set(), []
    for eq in problem.equations:
        if eq.sense not in (EqSense.EQ, EqSense.FREE):
            residual, size = exact_residual(eq, x), terms[eq.row]  # exact, as a total on both sides can hide a slack
            if residual is None:
                return None
            room = float(residual if eq.sense == EqSense.GE else -residual)  # below 0 if the row is violated by rounding
            # With a slack of 5e-7 in x >= 1 + 0.01*sqr(v), v can move by 0.007. IPOPT itself stops 1e-13 short
            if room > max(1e-12 * min(1.0, size), 4 * math.ulp(size)):
                idle.add(eq.row)
            else:
                slack.append((room / (size or 1.0), eq.row))

    def without(rows: set[int]) -> Optional[tuple[OptimizationProblem, SolveResult]]:
        if time.perf_counter() >= deadline:
            raise TimeoutError
        left = replace(problem, equations=[replace(eq, sense=EqSense.FREE) if eq.row in rows else eq for eq in problem.equations])
        trial = replace(result)
        return (left, trial) if _stationary(left, trial) else None

    found = without(idle | {row for _, row in slack})
    if found or not slack:
        return found
    found = without(idle)
    for _, row in sorted(slack, reverse=True) if found else ():
        if fewer := without(idle | {row}):
            idle, found = idle | {row}, fewer
    return found


def _passes_curvature(problem: OptimizationProblem, result: SolveResult, deadline: float = math.inf) -> bool:
    """Require positive Lagrangian curvature on the tangent space before reversing a refusal.

    Only equalities and needed inequalities and bounds with a price restrict that space. At a zero price the point can move
    away from an inequality at no cost, so the curvature has to be positive there too. It must not come from the curvature of
    an equation whose price is that small, either.
    """
    x = result.primal
    if problem.is_linear:
        return True
    if any(eq.nl_node is None and eq.nl_eval is not None for eq in problem.equations):
        return False
    if len(result.duals) != problem.num_eqs:
        return False
    needed = _needed_rows(problem, result, deadline)
    if needed is None:
        return False
    problem, result = needed
    grads = {eq.row: eq.all_slopes(x) for eq in problem.equations if eq.sense != EqSense.FREE}
    values = [[result.duals[i] * grad[j] for i, grad in grads.items() if j in grad] for j in range(len(x))]
    # Below this, a price is within what a stationary point can miss
    noise = [max(1e-9, 1e-4 * max(map(abs, terms), default=0.0)) for terms in values]
    free = [v.col for v in problem.variables if v.col != problem.objective_col and v.lower < v.upper
            and (v.lower < x[v.col] < v.upper or abs(math.fsum(values[v.col])) <= noise[v.col])]
    if not free:
        return True
    active = _active_rows(problem, x)
    row, _, _ = _find_eliminable_obj_eq(problem)
    sign = 1 if problem.sense == ObjSense.MIN else -1
    rows, priced = [], {row}
    for eq in problem.equations:
        if eq.row in active and eq.row != row:
            grad = grads[eq.row]
            if any(abs(result.duals[eq.row] * grad.get(j, 0.0)) > noise[j] for j in free):
                priced.add(eq.row)
            elif eq.sense != EqSense.EQ:
                continue
            scale = max(abs(grad.get(j, 0.0)) for j in free) or 1.0
            rows.append([grad.get(j, 0.0) / scale for j in free])
    # With the other prices, too, as they can make the curvature negative
    variants = [[(eq, -sign * result.duals[eq.row] if eq.row in chosen else 0.0) for eq in problem.equations if eq.sense != EqSense.FREE]
                for chosen in (priced, active)]
    try:
        import numpy as np
    except ImportError:
        return all(_builtin_curvature(x, free, rows, terms) for terms in variants)
    a = np.asarray(rows).reshape(-1, len(free))
    eps = math.ulp(1.0) * max(a.shape)
    try:
        _, s, vt = np.linalg.svd(a, full_matrices=len(rows) < len(free))
        tangent = vt[np.count_nonzero(s > eps * max(s, default=0.0)):]
        if not len(tangent):
            return True
        system = _Session(problem, math.inf).system
        for terms in variants:
            h = np.zeros((system.n, system.n))
            r, c = system.hess_rows, system.hess_cols
            h[r, c] = h[c, r] = system.hessian(np.asarray(x), [w for _, w in terms])
            h = h[np.ix_(free, free)]
            smallest = np.linalg.eigvalsh(tangent @ h @ tangent.T)[0]
            if not smallest > eps * np.linalg.norm(h, ord=np.inf):
                return False
        return True
    except np.linalg.LinAlgError:
        return False


def _demand(eq: EquationIR, fixed: dict[int, float]) -> float:
    """Move fixed quantities to the right of a balance, including a fixed demand variable."""
    terms = [eq.rhs - eq.solver_shift]
    if eq.is_linear:
        terms.extend(-a * fixed[j] for j, a in eq.linear_coeffs.items() if j in fixed)
    elif fixed and eq.nl_node is not None:
        for j in fixed.keys() & eq.nl_node.referenced_vars():
            if term := extract_linear_var_from_nl(eq.nl_node, j):
                terms.append(-term[0] * fixed[j])
    return abs(math.fsum(terms))


def _balance_units(problem: OptimizationProblem, x: list[float],
                   duals: Optional[list[float]] = None) -> dict[int, float]:
    fixed = {v.col: v.lower for v in problem.variables if v.lower == v.upper}
    demands = [_demand(eq, fixed) for eq in problem.equations]
    sizes: dict[int, float] = {}
    # Follow small quantities through homogeneous balances such as d=2*h, x+y=d.
    pending = problem.equations
    while pending:
        before = len(sizes)
        linked = []
        for eq in pending:
            demand = demands[eq.row]
            if demand >= math.sqrt(STRICT_TOLERANCE) or eq.sense == EqSense.FREE:
                continue
            if not demand:
                if sizes:
                    links = eq.linear_coeffs if eq.is_linear else eq.all_slopes(x)
                    if problem.objective_col in links:
                        continue
                    demand = max((abs(a) * sizes[j] for j, a in links.items() if j in sizes), default=0.0)
                if not demand:
                    linked.append(eq)
                    continue
            residual, slopes = eq.eval_residual(x)
            if problem.objective_col in slopes:
                continue
            if (eq.sense != EqSense.EQ and (residual if eq.sense == EqSense.GE else -residual) > 1e-4 * demand
                    and not (duals and duals[eq.row])):
                continue
            if not eq.is_linear and not slopes.keys() - fixed.keys() - sizes.keys():
                # At zero output a production function can have no usable derivative.
                slopes = _nearby_slopes(eq, x, problem, demand)
            for j, g in slopes.items():
                if g:
                    size = demand / abs(g)
                    if size and abs(x[j]) < math.sqrt(STRICT_TOLERANCE):
                        sizes[j] = max(sizes.get(j, 0.0), size)
        if len(sizes) == before:
            break
        pending = linked
    return sizes


def _objective(problem: OptimizationProblem, x: list[float]) -> float:
    """Evaluate the defining expression without the reported level or additive offsets."""
    row, coef, rest = _find_eliminable_obj_eq(problem)
    if row is None:
        return x[problem.objective_col]
    if rest is not None:
        return -_without_constant(rest).value_at(x) / coef
    return -math.fsum(a * x[j] for j, a in problem.equations[row].linear_coeffs.items()
                      if j != problem.objective_col) / coef


def _improves(problem: OptimizationProblem, x: list[float], trial: list[float], tolerance: float = 1e-9) -> bool:
    base = _objective(problem, x)
    sign = 1 if problem.sense == ObjSense.MIN else -1
    return sign * (base - _objective(problem, trial)) > tolerance * max(1.0, abs(base))


def _violated(sense: EqSense, residual: float) -> bool:
    return (not math.isfinite(residual) or (sense != EqSense.GE and residual > 0)
            or (sense != EqSense.LE and residual < 0))


def _admissible_trial(problem: OptimizationProblem, x: list[float], trial: list[float], row: int, coef: float) -> bool:
    """Round the objective to the defining expression before comparing all rows and bounds."""
    correction = exact_residual(problem.equations[row], trial)
    if correction is None:
        return False
    trial[problem.objective_col] -= correction / coef
    return no_less_feasible(problem, x, trial, row)


def _balance_error(problem: OptimizationProblem, result: SolveResult) -> tuple[float, bool]:
    """Value of balance violations at the reported prices and whether any priced row is slack."""
    x = result.primal
    sign = 1 if problem.sense == ObjSense.MIN else -1
    relaxation = objective_scale = 0.0
    slack = False
    for eq, dual in zip(problem.equations, result.duals):
        if not dual or eq.sense == EqSense.FREE:
            continue
        slopes = eq.all_slopes(x)
        if problem.objective_col in slopes:
            objective_scale += sum(abs(dual * g * x[j]) for j, g in slopes.items() if j != problem.objective_col)
            continue
        residual, _ = accurate_residual(eq, x)
        error = abs(residual) if eq.sense == EqSense.EQ else max(0.0, residual if eq.sense == EqSense.LE else -residual)
        relaxation += abs(dual) * error
        slack |= eq.sense != EqSense.EQ and sign * dual * residual > 1e-4 * max(1.0, abs(dual))
    return (relaxation if relaxation > max(1e-9, 1e-4 * objective_scale) else 0.0), slack


def _optimality_failure(problem: OptimizationProblem, result: SolveResult, deadline: float = math.inf,
                        restart: Optional[list[float]] = None) -> str:
    """Look for a priced violation or a feasible improvement worth refining."""
    error, slack = _balance_error(problem, result)
    if error:
        return "balance errors materially change the objective"
    x = result.primal
    sign = 1 if problem.sense == ObjSense.MIN else -1
    point = _nearby_descent(problem, x, sign, deadline)
    if point is not None and _improves(problem, x, point):
        if restart is not None:
            restart.extend(point)
        return "feasible descent with a slack row" if slack else "feasible descent near the reported solution"
    return ""


def _passes_joint_check(problem: OptimizationProblem, x: list[float], row: int, coef: float,
                        active: list[tuple[EquationIR, int]], direction: dict[int, float], deadline: float) -> bool:
    """Follow the projected gradient, restoring the active rows after each step."""
    if not any(direction.values()):
        return True
    # A roundoff-sized outward component at a bound must not block all the other columns.
    for j, d in direction.items():
        v = problem.variables[j]
        if (x[j] <= v.lower and d < 0) or (x[j] >= v.upper and d > 0):
            direction[j] = 0.0
    norm = max(map(abs, direction.values()))
    if not norm or not math.isfinite(norm):
        return False
    sign = 1 if problem.sense == ObjSense.MIN else -1
    direction = {j: d / norm for j, d in direction.items()}
    radius = max(abs(x[j]) for j in direction if direction[j]) or 1.0
    for j, d in direction.items():
        if d:
            v = problem.variables[j]
            radius = min(radius, ((v.upper if d > 0 else v.lower) - x[j]) / d)
    if radius <= 0 or all(x[j] + 0.5 * radius * d == x[j] for j, d in direction.items()):
        return False
    # Restore the starting point too. A small violation can hide the entire gain along a flat balance.
    base = 0.0
    for length in (0.0, 1e-6, 1e-5, 1e-4, 1e-3, 0.01, 0.1, 0.5):
        if time.perf_counter() >= deadline:
            raise TimeoutError
        trial = x[:]
        for j, d in direction.items():
            trial[j] += length * radius * d
        for _ in range(4):
            # Solve J dx = -r together so restoring a balance cannot undo a linked equation.
            columns: dict[int, dict[int, float]] = {j: {} for j in direction}
            errors = []
            for i, (eq, sense) in enumerate(active):
                residual = exact_residual(eq, trial)
                if residual is None:
                    return False
                grad = eq.all_slopes(trial)
                scale = max(abs(grad.get(j, 0.0)) for j in direction) or 1.0
                if eq.sense != EqSense.EQ:
                    # Stay just inside the inequality when the equalities round their shared variables.
                    residual += sense * 4 * math.ulp(max(abs(grad.get(j, 0.0) * trial[j]) for j in direction))
                errors.append(-residual / scale)
                for j in direction:
                    columns[j][i] = grad.get(j, 0.0) / scale
            size = max(map(abs, errors), default=0.0)
            if not size:
                break
            _, step = _least_squares([e / size for e in errors], list(columns.values()))
            before = trial[:]
            for j, change in zip(direction, step):
                trial[j] += size * change
            if trial == before:
                break
        if not length:
            base = _objective(problem, trial)
        elif (sign * (base - _objective(problem, trial)) > 64 * math.ulp(base)
              and _admissible_trial(problem, x, trial, row, coef)):
            return False
    return True


def _stationary(problem: OptimizationProblem, result: SolveResult, deadline: Optional[float] = None) -> bool:
    """Fit row and bound prices for a new candidate, then check in the original units."""
    row, coef, _ = _find_eliminable_obj_eq(problem)
    if row is None:
        return False
    x = result.primal
    sign = 1 if problem.sense == ObjSense.MIN else -1
    free = [v.col for v in problem.variables if v.col != problem.objective_col and v.lower < v.upper]
    scales = [0.0] * len(x)
    active = []
    grads = []
    nearby: dict[int, float] = {}
    step = math.ulp(1.0) ** (1 / 3)
    for eq in problem.equations:
        residual, _ = accurate_residual(eq, x)
        grad = eq.all_slopes(x)
        grads.append(grad)
        if eq.sense == EqSense.FREE:
            continue
        error = abs(residual) if eq.sense == EqSense.EQ else residual if eq.sense == EqSense.LE else -residual
        terms = _row_scale(eq, x, grad)
        if not math.isfinite(residual) or error > 1e-6 * terms:
            return False
        if eq.row == row:
            # A distant slope can mask an appreciable displacement in a flat direction.
            nearby = _nearby_slopes(eq, x, problem, step)
            for j, a in grad.items():
                scales[j] = max(abs(a), abs(nearby.get(j, a))) / abs(coef)
        elif abs(residual) <= STRICT_TOLERANCE * terms:
            active.append((eq, -1 if eq.sense == EqSense.GE else 1))
    # An independent coordinate can be stationary within the primal tolerance.
    # Do not grant this allowance to multipliers balancing multiple columns.
    constrained = {j for eq, _ in active for j in grads[eq.row]}
    for j in free:
        # A horizontal asymptote can have a zero computed slope. Look for a worse value farther out.
        v = problem.variables[j]
        if j not in constrained and x[j] and not math.isfinite(v.upper if x[j] > 0 else v.lower):
            beyond = x[:]
            beyond[j] += math.copysign(max(1.0, abs(x[j])), x[j])
            try:
                if not _improves(problem, beyond, x):
                    return False
            except (ArithmeticError, EvaluationError, ValueError):
                pass  # the function's domain ends in that direction
        if j not in constrained and j in nearby:
            change = abs(nearby[j] - grads[row].get(j, 0.0)) / abs(coef)
            # Before reversing a refusal, measure displacement relative to even a small quantity.
            size = min(1.0, abs(x[j])) if deadline is not None else 1.0
            scales[j] = max(scales[j], change * size * STRICT_TOLERANCE / (step * 1e-4))
    # Variables absent from the objective inherit the price of their balance.
    for eq, _ in active:
        grad = grads[eq.row]
        price = max((scales[j] / abs(a) for j, a in grad.items() if a), default=0.0)
        for j, a in grad.items():
            if not grads[row].get(j):
                scales[j] = max(scales[j], price * abs(a))
    gradient = [-sign * grads[row].get(j, 0.0) / coef for j in range(len(x))]
    norm = max(1.0, max(map(abs, gradient)))
    weights = {j: max(1 / scales[j], 10 / norm) if scales[j] else 10 / norm for j in free}
    fit = [({j: direction * a * weights[j] for j, a in grads[eq.row].items() if j in weights},
            math.inf if eq.sense == EqSense.EQ else 0.0) for eq, direction in active]
    bounds = []
    for j in free:
        v = problem.variables[j]
        if x[j] <= v.lower:
            fit.append(({j: -1.0}, 0.0))
            bounds.append(j)
        elif x[j] >= v.upper:
            fit.append(({j: 1.0}, 0.0))
            bounds.append(j)
    factors: list[float] = []
    residuals = _least_residual([a * weights.get(j, 0.0) for j, a in enumerate(gradient)], fit, factors)
    if len(factors) != len(fit) or not all(abs(g) <= 1e-4 for g in residuals):
        return False
    if deadline is not None and active and len(free) > 1:
        # The fit was in scaled coordinates. Map its residual back to a tangent step in original units.
        direction = {j: -weights[j] * residuals[j] for j in free}
        for j, price in zip(bounds, factors[len(active):]):
            if price:
                del direction[j]  # A priced bound stays fixed even during Newton restoration.
        # A zero-price inequality can separate. The trial still has to satisfy it one-sidedly.
        binding = [pair for pair, price in zip(active, factors) if price or pair[0].sense == EqSense.EQ]
        if not _passes_joint_check(problem, x, row, coef, binding, direction, deadline):
            return False
    duals = [0.0] * len(grads)
    duals[row] = 1 / coef
    for (eq, orientation), factor in zip(active, factors):
        duals[eq.row] = sign * orientation * factor
    result.duals = duals
    result.reduced_costs = [math.fsum([float(j == problem.objective_col)] +
                                      [-d * g[j] for d, g in zip(duals, grads) if j in g]) for j in range(len(x))]
    return True


def _on_line(problem: OptimizationProblem, x: list[float], row: int, coef: float,
             deadline: float, count_trial: Callable[[], None]) -> None:
    """Finish a scalar solve or a two-variable allocation on its linear balance.

    A tiny projected gradient alone says little about distance to a flat minimum.
    Bracket the first zero in the downhill direction, stopping at a bound.
    """
    free = [v.col for v in problem.variables if v.lower < v.upper and v.col != problem.objective_col]
    rows = [e for e in problem.equations if e.row != row and e.sense != EqSense.FREE]
    if len(free) not in (1, 2) or any(not e.is_linear for e in rows):
        return
    i = free[0]
    direction = {i: 1.0}
    if len(free) == 2:
        # Use a binding balance in preference to a one-variable cap.
        balances = [e for e in rows if all(e.linear_coeffs.get(j) for j in free)]
        if not balances:
            return
        eq = min(balances, key=lambda e: e.sense != EqSense.EQ)
        a = eq.linear_coeffs
        j = free[1]
        direction[j] = -a[i] / a[j]
        x[j] -= eq.eval_residual(x)[0] / a[j]
    lo, hi = -math.inf, math.inf
    for j, d in direction.items():
        v = problem.variables[j]
        low, high = (v.lower - x[j]) / d, (v.upper - x[j]) / d
        lo, hi = max(lo, min(low, high)), min(hi, max(low, high))
    for eq in rows:
        change = sum(eq.linear_coeffs.get(j, 0.0) * d for j, d in direction.items())
        if not change:
            continue
        limit = -eq.eval_residual(x)[0] / change
        if eq.sense == EqSense.EQ or (eq.sense == EqSense.LE) == (change > 0):
            hi = min(hi, limit)
        if eq.sense == EqSense.EQ or (eq.sense == EqSense.GE) == (change > 0):
            lo = max(lo, limit)
    if lo > hi:
        return
    start = list(x)
    sign = -1 if problem.sense == ObjSense.MIN else 1

    def slope(step: float) -> float:
        if time.perf_counter() >= deadline:
            raise TimeoutError
        for j, d in direction.items():
            x[j] = start[j] + step * d
        grad = problem.equations[row].all_slopes(x)
        return sign * math.fsum(grad.get(j, 0.0) * d for j, d in direction.items()) / coef

    t = min(max(0.0, lo), hi)
    g = slope(t)
    end = lo if g > 0 else hi
    if not g or t == end:
        return
    distance = 1e-6 * (abs(x[i]) or 1.0)
    step = math.copysign(distance, end - t)
    bracketed = False
    for _ in range(cast(int, problem.options["iterlim"])):
        trial = (t + end) / 2 if bracketed else min(max(t + step, lo), hi)
        if bracketed and (trial in (t, end) or abs(t - end) <= math.ulp(x[i])):
            break
        h = slope(trial)
        count_trial()
        if not h or trial == end and (h > 0) == (g > 0):
            break
        if (h > 0) != (g > 0):
            end, bracketed = trial, True
        else:
            t = trial
            step *= 2
    else:
        if not bracketed:
            x[:] = start


def _nearby_descent(problem: OptimizationProblem, x: list[float], sign: int, deadline: float) -> Optional[list[float]]:
    """Check both sides of kinks and flat directions, respecting bounds and linear equalities."""
    row, coef, rest = _find_eliminable_obj_eq(problem)
    if row is None:
        return None
    if rest is not None:
        rest = _without_constant(rest)

    def evaluate(point: list[float]) -> tuple[float, dict[int, float]]:
        if rest is not None:
            return rest.eval_and_grad(point, flat=0.0)
        terms = problem.equations[row].linear_coeffs
        return math.fsum(a * point[j] for j, a in terms.items() if j != problem.objective_col), terms

    base, grad = evaluate(x)
    free = [v.col for v in problem.variables if v.col != problem.objective_col and v.lower < v.upper]
    rows = [eq for eq in problem.equations if eq.row != row and eq.sense != EqSense.FREE]
    equal = [eq for eq in rows if eq.sense == EqSense.EQ]
    pivot = None
    if equal and equal[0].is_linear:
        coeff = equal[0].linear_coeffs
        pivot = max((j for j in free if coeff.get(j)), key=lambda j: abs(coeff[j]), default=None)
        if pivot is not None:
            free.remove(pivot)

    witness = None

    def improvement(direction: dict[int, float], follow: bool = False) -> Optional[float]:
        nonlocal witness
        if time.perf_counter() >= deadline:
            raise TimeoutError
        trial = list(x)
        for j, d in direction.items():
            trial[j] += d
            if not problem.variables[j].lower <= trial[j] <= problem.variables[j].upper:
                return None
        try:
            if pivot is not None:
                # Project the coordinates after rounding the requested step.
                remainder = math.fsum([equal[0].rhs] + [-a * trial[j] for j, a in coeff.items() if j != pivot])
                trial[pivot] = remainder / coeff[pivot]
                if not problem.variables[pivot].lower <= trial[pivot] <= problem.variables[pivot].upper:
                    return None
                direction[pivot] = trial[pivot] - x[pivot]
            value, slope = evaluate(trial)
            # A valley may bend. On extension only, take a secant step
            # in the steepest transverse coordinate before measuring gain.
            if follow and not equal:
                other = max((j for j in free if j not in direction), key=lambda j: abs(slope.get(j, 0.0)), default=None)
                if other is not None and slope.get(other):
                    radius = max(map(abs, direction.values()))
                    neighbor = list(trial)
                    neighbor[other] += math.copysign(radius, sign * slope[other] / coef)
                    if problem.variables[other].lower <= neighbor[other] <= problem.variables[other].upper:
                        _, dg = evaluate(neighbor)
                        change = slope[other] - dg.get(other, 0.0)
                        if change and 0 < slope[other] / change <= 1:
                            correction = (neighbor[other] - trial[other]) * slope[other] / change
                            bent = improvement({**direction, other: correction})
                            if bent is not None and bent > sign * (value - base) / coef:
                                return bent
            downhill = sign * sum(slope.get(j, 0.0) * d for j, d in direction.items()) / coef
            if downhill <= 0:
                return None
            gain = sign * (value - base) / coef
            if gain <= 0:
                # On a rounded plateau the derivative can still show a steepening descent.
                rounding = 64 * math.ulp(max(1.0, abs(value - base))) / abs(coef)
                start = sign * sum(grad.get(j, 0.0) * d for j, d in direction.items()) / coef
                if gain < -rounding or not 0 <= start < downhill:
                    return None
            trial[problem.objective_col] = x[problem.objective_col] - sign * gain
            for eq in rows:
                # Check projected equalities as written at the end of the search.
                if pivot is not None and eq.sense == EqSense.EQ and eq.is_linear:
                    continue
                if _violated(eq.sense, eq.eval_residual(trial)[0]):
                    return None
            if gain > tolerance:
                trial[problem.objective_col] -= problem.equations[row].eval_residual(trial)[0] / coef
                if not verify_primal_feasibility(problem, trial, feas_tol=1e-6)[0]:
                    return None
                witness = trial
            return gain
        except (ArithmeticError, EvaluationError, ValueError):
            return None

    tolerance = 1e-9 * max(1.0, abs(base / coef))

    def descends(direction: dict[int, float]) -> bool:
        nonlocal witness
        witness = None
        # Require local descent before following the ray to measure its worth.
        gain = 0.0
        for scale in (0.01, 0.1, 1.0):
            current = improvement({j: scale * d for j, d in direction.items()})
            if current is None:
                return False
            gain = current
        end = 1.0 / math.ulp(1.0)
        while end - scale > 1e-4 * scale:
            # Doubling can jump over a valley at the end of a rounded plateau.
            step = min(2 * scale, (scale + end) / 2)
            larger = improvement({j: step * d for j, d in direction.items()}, follow=True)
            if larger is None or larger < gain:
                end = step
            else:
                scale, gain = step, larger
        return witness is not None and _admissible_trial(problem, x, witness, row, coef)

    for j in free:
        v = problem.variables[j]
        # Keep a relative probe above working precision near a zero bound.
        step = max(math.ulp(1.0), 1e-4 * abs(x[j])) if x[j] and grad.get(j) else 1e-4
        step = min(step, (v.upper - v.lower) / 2)
        for d in (step, -step):
            for eq in rows:
                if eq.is_linear and eq.sense != EqSense.EQ:
                    change = eq.linear_coeffs.get(j, 0.0) * d
                    if change and 0 < (limit := -eq.eval_residual(x)[0] / change) < 1:
                        d *= limit / 2
            if descends({j: d}):
                return witness
    # A solver can stop just short of a flat saddle it started at. Follow
    # the downhill segment to that point before probing its other directions.
    if 2 <= len(free) <= 3 and any(grad.values()):
        start = [v.initial for v in problem.variables]
        back = {j: start[j] - x[j] for j in free}
        if any(back.values()) and all(improvement({j: a * d for j, d in back.items()}) is not None
                                      for a in (0.001, 0.01, 0.1, 0.5, 0.99)):
            try:
                value, slope = evaluate(start)
                if not any(slope.values()) and sign * (value - base) / coef >= 0:
                    point = _nearby_descent(problem, start, sign, deadline)
                    if point is not None and no_less_feasible(problem, x, point, row):
                        return point
            except (ArithmeticError, EvaluationError, ValueError):
                pass
    # Include the midpoints of IPOPT's angular grid when checking a flat start.
    if 2 <= len(free) <= 3 and not any(grad.values()):
        for k, j in enumerate(free):
            for other in free[:k]:
                for k_angle in range(1, 144):
                    angle = math.radians(2.5 * k_angle)
                    if descends({j: 1e-4 * math.cos(angle), other: 1e-4 * math.sin(angle)}):
                        return witness
    return None


def _is_better(problem: OptimizationProblem, result: SolveResult, than: SolveResult) -> bool:
    """Whether the point is feasible and its objective better by more than 1e-6 and what the violations within
    tolerance are worth."""
    if result.objective_value is None or than.objective_value is None:
        return False
    if not verify_primal_feasibility(problem, result.primal, feas_tol=1e-6)[0]:
        return False
    x, worth = result.primal, 0.0
    for v, cost in zip(problem.variables, result.reduced_costs):
        worth += abs(cost) * max(v.lower - x[v.col], x[v.col] - v.upper, 0.0) if cost else 0.0
    for eq in problem.equations if result.duals else ():
        if result.duals[eq.row] and eq.sense != EqSense.FREE:
            try:
                residual = eq.eval_residual(x)[0]
            except (EvaluationError, ArithmeticError, ValueError):  # such as a derivative that is infinite
                continue
            amount = abs(residual) if eq.sense == EqSense.EQ else residual if eq.sense == EqSense.LE else -residual
            worth += abs(result.duals[eq.row]) * max(amount, 0.0)
    gain = than.objective_value - result.objective_value
    return (gain if problem.sense == ObjSense.MIN else -gain) > 1e-6 + worth


def _refinement_limit(problem: OptimizationProblem, solver: str) -> OptimizationProblem:
    """A solve that only refines a result gets no more than IPOPT's own default iterations, whatever iterlim allows."""
    if solver != "ipopt":  # auglag stops by itself, after 20,000 iterations at most
        return problem
    limit = min(int(problem.options.get("iterlim", 100000)), IPOPT_FIRST_ITERS)  # type: ignore[call-overload]
    return replace(problem, options={**problem.options, "iterlim": limit})


def _is_true_root(problem: OptimizationProblem, x: list[float]) -> bool:
    """Whether Newton steps from x, a solution within the tolerances, meet the equations up to rounding close to it.

    IPOPT also stops where a residual only comes near to 0, or beside a point at which a function is undefined,
    although that point is the only solution. So all functions need values everywhere around the solution. Redundant
    equations, as in many CGE models, are no obstacle: the steps are the shortest ones.
    """
    import numpy as np

    free = [v for v in problem.variables if v.lower != v.upper]
    rows = [eq for eq in problem.equations if eq.sense == EqSense.EQ]
    size = np.array([max(1.0, abs(x[v.col])) for v in free])
    point, rounding = list(x), 16 * math.ulp(1.0)
    try:
        for _ in range(4):
            slopes, residuals = np.zeros((len(rows), len(free))), np.zeros(len(rows))
            place = {v.col: n for n, v in enumerate(free)}
            for n, eq in enumerate(rows):
                residuals[n], grad = accurate_residual(eq, point)
                for col, slope in grad.items():
                    if col in place:
                        slopes[n, place[col]] = slope * size[place[col]]
            if np.all(np.abs(residuals) <= rounding * np.abs(slopes).sum(axis=1)):  # a flat row has to be exactly 0
                break
            steps = np.linalg.lstsq(slopes, residuals, rcond=1e-12)[0]
            for n, v in enumerate(free):
                point[v.col] -= float(steps[n] * size[n])
            if not all(abs(point[v.col] - x[v.col]) <= 1e-5 * size[n] for n, v in enumerate(free)):
                return False
        else:
            return False
        for eq in problem.equations:
            if eq.sense in (EqSense.LE, EqSense.GE):
                residual, grad = accurate_residual(eq, point)
                excess = residual if eq.sense == EqSense.LE else -residual
                if excess > rounding * sum(abs(slope) * max(1.0, abs(point[col])) for col, slope in grad.items()):
                    return False
        if any(max(v.lower - point[v.col], point[v.col] - v.upper) > rounding * size[n] for n, v in enumerate(free)):
            return False
        box: list[Union[float, tuple[float, float]]] = list(point)
        for n, v in enumerate(free):
            near = min(v.upper, max(v.lower, point[v.col]))
            box[v.col] = max(v.lower, near - 1e-6 * size[n]), min(v.upper, near + 1e-6 * size[n])
        return all(
            all(map(math.isfinite, residual_interval(eq, box))) if eq.nl_node is not None else is_defined(eq, point)
            for eq in problem.equations)
    except (np.linalg.LinAlgError, OpenGAMSError, ArithmeticError, ValueError):
        return False


def _impossible_row(problem: OptimizationProblem) -> Optional[str]:
    """A linear equation that no point comes near to, even one as far outside the bounds as a solver may accept."""
    ranges = [(v.lower, v.upper) if v.lower == v.upper else
              (v.lower - max(1e-5, 1e-8 * abs(v.lower)), v.upper + max(1e-5, 1e-8 * abs(v.upper))) for v in problem.variables]
    for eq in problem.equations:
        if eq.nl_node is not None or eq.nl_eval is not None or eq.sense == EqSense.FREE:
            continue
        ends = [sorted((c * ranges[col][0], c * ranges[col][1])) for col, c in eq.linear_coeffs.items()]
        low, high = sum(a for a, _ in ends) - eq.rhs, sum(b for _, b in ends) - eq.rhs
        tol = 1e-6 * max([1.0, abs(eq.rhs), *(min(abs(a), abs(b)) for a, b in ends)])
        gap = max(low if eq.sense != EqSense.GE else -math.inf, -high if eq.sense != EqSense.LE else -math.inf)
        if not tol < gap < math.inf:
            continue
        # Collecting the terms may have lost a small one next to a large one, so the equation as written has to agree.
        # One look at an equation of ordinary size: the time for it grows with the square of the length.
        written = eq.exact() if eq.exact is not None else None
        if written is None:
            return eq.full_name
        nodes = _post_order(written)
        if len(nodes) > 1000 or any(isinstance(node, NLAbsent) for node in nodes):  # a variable was lost
            return None
        same = all(a == b or abs(a - b) <= 0.1 * tol for a, b in zip(precise_interval(written, ranges), (low, high)))
        return eq.full_name if same else None
    return None


class SolverRegistry:
    def __init__(self) -> None:
        self._solvers: dict[str, SolverBackend] = {}
        self.register(SimplexLPSolver())
        self.register(BranchAndBoundMIPSolver())
        self.register(AugmentedLagrangianNLPSolver())
        self.register(BranchAndBoundMINLPSolver())
        self.register(HiGHSSolver())
        self.register(SciPySolver())
        self.register(SCIPSolver())
        self.register(ClarabelSolver())
        self.register(GLPKCliSolver())
        self.register(IPOPTSolver())
        self.register(SemismoothMCPSolver())
        self.register(BonminSolver())

    def register(self, backend: SolverBackend) -> None:
        self._solvers[backend.name.lower()] = backend

    def added(self) -> list[str]:
        """Names of the solvers that are not part of OpenGAMS."""
        return [name for name, s in self._solvers.items() if type(s).__module__.partition(".")[0] != "opengams"]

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

    def applies(self, name: str, problem_type: ProblemType) -> bool:
        """Whether ``option solver = name`` concerns models of this type; an unknown name does, to be reported."""
        name = name.lower()
        types = set(self._solvers[name].supported_types) if name in self._solvers else set()
        for names, group in ((OTHER_LP_SOLVERS, LINEAR_TYPES), (IPOPT_STANDS_IN_FOR, NONLINEAR_TYPES),
                             (PROPRIETARY_MCP_SOLVERS, (ProblemType.MCP,)), (OTHER_MINLP_SOLVERS, MINLP_TYPES)):
            types |= set(group) if name in names else set()
        return not types or problem_type in types

    def _needs_high_precision_builtin(self, problem: OptimizationProblem) -> bool:
        """Detect extreme scaling or Big-M magnitudes where external defaults (1e-6/1e-9 drops) lose accuracy."""
        if problem.num_vars > 250 or (problem.num_eqs > 250 and not (problem.num_vars <= 50 and problem.num_eqs <= 1000)):
            return False
        import math as _math

        min_nz = float("inf")
        max_nz = 0.0
        max_rhs = 0.0
        for eq in problem.equations:
            ar = abs(eq.rhs)
            if _math.isfinite(ar) and ar > max_rhs:
                max_rhs = ar
            for c in eq.linear_coeffs.values():
                ac = abs(c)
                if ac > 0.0:
                    if ac < min_nz:
                        min_nz = ac
                    if ac > max_nz:
                        max_nz = ac
        highs_backend = self._solvers.get("highs")
        scipy_only_mip = (
            problem.problem_type == ProblemType.MIP
            and not (highs_backend and highs_backend.is_available())
        )
        ratio_limit = 1e4 if scipy_only_mip else 1e7
        if max_nz > 0.0 and (min_nz < 1e-7 or (max_nz / min_nz) >= 0.999 * ratio_limit):
            return True
        if max_rhs > 1e8 or (max_rhs > 0.0 and _math.isfinite(min_nz) and (max_rhs / min_nz) >= 1e9):
            return True
        for v in problem.variables:
            for b in (v.lower, v.upper):
                if _math.isfinite(b) and b != 0.0:
                    ab = abs(b)
                    if ab < 1e-7 or ab > 1e8:
                        return True
        return False

    def select_default(self, problem: OptimizationProblem) -> SolverBackend:
        prefs: tuple[str, ...]
        ptype = problem.problem_type

        if ptype in (ProblemType.LP, ProblemType.RMIP):
            prefs = ("simplex",) if self._needs_high_precision_builtin(problem) else ("highs", "scipy", "scip", "clarabel", "simplex")
            for pref in prefs:
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b
        elif ptype == ProblemType.MIP:
            prefs = ("bnb",) if self._needs_high_precision_builtin(problem) else ("highs", "scipy", "scip", "bnb")
            for pref in prefs:
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b
        elif ptype in (ProblemType.MINLP, ProblemType.MIQCP):
            return self._solvers["minlp"]
        elif ptype in (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.RMINLP, ProblemType.RMIQCP):
            # IPOPT is faster and converges on more models; auglag's dense pure-Python iterations suit small ones only
            if problem.num_vars <= SMALL_NLP and problem.num_eqs <= SMALL_NLP:
                prefs = ("ipopt", "auglag")
            else:
                prefs = ("ipopt", "scip", "clarabel", "auglag") if ptype == ProblemType.QCP else ("ipopt", "scip", "auglag")
            for pref in prefs:
                b = self._solvers.get(pref)
                if b and b.is_available() and b.supports(ptype):
                    return b

        elif ptype == ProblemType.CNS:
            ipopt = self._solvers.get("ipopt")
            if ipopt and ipopt.is_available():
                return ipopt
            if problem.num_eqs <= LARGE_MCP:
                return self._solvers["mcp"]
            raise SolverError(
                f"CNS models with more than {LARGE_MCP} equations require the optional IPOPT solver: "
                "pip install 'opengams[ipopt]'")
        elif ptype == ProblemType.MCP:
            return self._mcp_solvers(problem)[0]

        raise SolverError(f"No available solver supports problem type {ptype.value.upper()}")

    def _mcp_solvers(self, problem: OptimizationProblem) -> list[SolverBackend]:
        """Solvers to try in turn: IPOPT alone for large models, else the built-in one and then IPOPT."""
        names = ("ipopt",) if problem.num_eqs > LARGE_MCP and self._solvers["ipopt"].is_available() else ("mcp", "ipopt")
        return [self._solvers[name] for name in names if self._solvers[name].is_available()]

    def _solve_mcp(self, problem: OptimizationProblem) -> SolveResult:
        timer = SolveTimer()
        results: list[SolveResult] = []
        backends = self._mcp_solvers(problem)
        for backend in backends:
            used = results[-1].iterations if results else 0
            left = timer.remaining(problem, used) if results else problem
            if left is None:
                break
            last = backend is backends[-1]
            if not last:  # a solver that gets lost leaves half of the time to the next one
                left = replace(left, options={**left.options, "reslim": 0.5 * float(left.options.get("reslim", 60.0))})  # type: ignore[arg-type]
            result = self._solve_model(left, backend.name)
            result.iterations += used
            result.solve_time = time.perf_counter() - timer.started
            interrupted = result.solve_status == SolveStatus.ITERATION_INTERRUPT or (
                last and result.solve_status == SolveStatus.RESOURCE_INTERRUPT)
            if result.is_optimal or interrupted:
                return result
            results.append(result)
        results[0].message = "; ".join(f"{result.solver_name}: {result.message}" for result in results)
        results[0].iterations = results[-1].iterations
        results[0].solve_time = time.perf_counter() - timer.started
        return results[0]

    def solve(self, problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
        result = self._solve_and_price(problem, solver_name)
        # Status 7 is a feasible point, and programs that test it use the levels
        if result.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL and (why := unmet(problem, result.primal)):
            result.model_status = ModelStatus.INTERMEDIATE_INFEASIBLE
            result.message = f"{result.message}; {why}" if result.message else why
        return result

    def _solve_and_price(self, problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
        timer = SolveTimer()
        result = self._solve_model(problem, solver_name)
        if (result.model_status in _UNSETTLED and not result.rejected
                and result.solve_status not in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT)
                and (solver_name or "auto").lower() in {"auto", "ipopt", "path", "pathc", *IPOPT_STANDS_IN_FOR}):
            result = self._retry_square(problem, result, timer)
        if problem.problem_type in DISCRETE_TYPES and result.has_feasible_solution and problem.has_discrete_vars:
            wanted = problem.options.get("requestmarginals") != 0
            if wanted and result.solver_name == "minlp" and len(result.duals) == problem.num_eqs and any(result.duals):
                return result  # it has them from its own solve of the continuous rest
            try:
                prices = self._fixed_prices(problem, result, timer) if wanted else None
            except Exception:
                logger.debug("Fixed solve failed", exc_info=True)
                prices = None
            if prices is None:
                result.duals = [NA] * problem.num_eqs
                result.reduced_costs = [NA] * problem.num_vars
                result.message += "; fixed-model marginals unavailable"
            else:
                result.duals, result.reduced_costs = prices
            result.solve_time = time.perf_counter() - timer.started
        return result

    def _retry_square(self, problem: OptimizationProblem, first: SolveResult, timer: SolveTimer) -> SolveResult:
        """Solve a small square system that everything else gave up on from other points, with limited-memory IPOPT.

        A single inequality that bounds only the objective can be tried at equality. A solution
        that attains the bound is optimal. A failure of this stronger system proves nothing.
        """
        if (problem.problem_type not in (ProblemType.CNS, ProblemType.NLP) or "ipopt_options" in problem.options
                or max(problem.num_vars, problem.num_eqs) > SMALL_NLP or not self._solvers["ipopt"].is_available()
                or _impossible_row(problem)):
            return first
        rows = list(problem.equations)
        bound = None
        col = problem.objective_col
        if problem.problem_type == ProblemType.NLP:
            inequalities = [eq for eq in rows if eq.sense != EqSense.EQ]
            if len(inequalities) != 1:
                return first
            bound = inequalities[0]
            a = bound.linear_coeffs.get(col, 0.0)
            lower = problem.sense == ObjSense.MIN
            if (not a or len(bound.linear_coeffs) != 1 or bound.nl_node is not None or bound.nl_eval is not None
                    or bound.sense != (EqSense.GE if lower == (a > 0) else EqSense.LE)
                    or exact_row(bound, {}) != ((-bound.rhs, -bound.rhs), {col: (a, a)})):
                return first
            rows[bound.row] = replace(bound, sense=EqSense.EQ)
        if sum(eq.sense == EqSense.EQ for eq in rows) != sum(v.lower != v.upper for v in problem.variables):
            return first
        system = replace(problem, problem_type=ProblemType.CNS, objective_col=-1, objective_var="", equations=rows)
        for size in (1.0, 4.0, 16.0):
            variables = [replace(v, initial=min(v.upper, max(v.lower, -size if v.upper <= 0 else size)))
                         for v in problem.variables]
            left = timer.remaining(replace(system, variables=variables), first.iterations)
            if left is None:
                break
            options = {**left.options, "iterlim": min(250, int(left.options["iterlim"])),  # type: ignore[call-overload]
                       "ipopt_options": {"hessian_approximation": "limited-memory"}}
            trial = self._solve_model(replace(left, options=options), "ipopt")
            first.iterations += trial.iterations
            if not trial.is_optimal or not _is_true_root(system, trial.primal):
                continue
            if bound is not None:
                x = trial.primal
                x[col] = bound.rhs / a
                if not math.isfinite(1.0 / a) or not math.isfinite(x[col]) or residual_interval(bound, x) != (0.0, 0.0):
                    continue
                if not verify_primal_feasibility(system, x, feas_tol=1e-6)[0] or not verify_primal_feasibility(
                        problem, x, feas_tol=1e-6)[0]:
                    continue
                trial.objective_value = x[col]
                trial.model_status = ModelStatus.LOCALLY_OPTIMAL
                trial.equation_levels = [_equation_level(eq, x) for eq in rows]
                trial.duals = [0.0] * len(rows)
                trial.duals[bound.row] = 1.0 / a
                trial.reduced_costs = [0.0] * len(variables)
            trial.message = f"solved as a square system from another start, with all variables near {size:g}; {trial.message}"
            trial.iterations = first.iterations
            trial.solve_time = time.perf_counter() - timer.started
            return trial
        first.solve_time = time.perf_counter() - timer.started
        return first

    def _fixed_prices(
        self, problem: OptimizationProblem, result: SolveResult, timer: SolveTimer,
    ) -> tuple[list[float], list[float]] | None:
        """Price the incumbent without replacing it, even when the continuous optimum differs."""
        variables = []
        fixed = set()
        for v, value in zip(problem.variables, result.primal):
            if v.var_type in (VarType.BINARY, VarType.INTEGER):
                value = float(round(value))
                if not v.lower <= value <= v.upper:
                    return None
                fixed.add(v.col)
                v = replace(v, var_type=VarType.FREE, lower=value, upper=value)
            variables.append(replace(v, initial=value))
        kind = ProblemType.LP if problem.is_linear else ProblemType.NLP
        # The search may have used more than iterlim, which HiGHS does not count in the same way: this solve starts anew
        rest = timer.remaining(replace(problem, variables=variables, problem_type=kind), 0)
        if rest is None:
            return None
        if kind == ProblemType.NLP:
            rest = _refinement_limit(rest, "ipopt")
        final = self._solve_model(rest)
        if not final.is_optimal or len(final.duals) != problem.num_eqs or len(final.reduced_costs) != problem.num_vars:
            return None
        # Some NLP solvers eliminate fixed columns and report zero bound multipliers for them.
        costs = final.reduced_costs.copy()
        for j in fixed:
            costs[j] = float(j == problem.objective_col)
        for row, price in zip(problem.equations, final.duals):
            if price:
                for j, slope in row.all_slopes(final.primal).items():
                    if j in fixed:
                        costs[j] -= price * slope
        if not all(map(math.isfinite, final.duals)) or not all(map(math.isfinite, costs)):
            return None
        return final.duals, costs

    def _solve_model(
        self, problem: OptimizationProblem, solver_name: str | None = None, *, search: bool = True,
    ) -> SolveResult:
        """Without ``search``, a solution of IPOPT stands, and the automatic choice only helps after a failure."""
        timer = SolveTimer()
        validate_problem(problem)
        broken, undecided, problem = check_constant_rows(problem)
        if broken and not problem.doubtful:
            return SolveResult(
                solver_name or "auto", SolveStatus.NORMAL_COMPLETION, ModelStatus.INFEASIBLE, message=broken)
        # Options meant for IPOPT itself may let it move even fixed variables
        provable = problem.problem_type in (ProblemType.NLP, ProblemType.DNLP) and "ipopt_options" not in problem.options
        impossible = _impossible_row(problem) if provable else None
        if impossible:  # IPOPT could go on up to iterlim, for nothing
            problem = _refinement_limit(problem, "ipopt")
        # A small NLP has a second solver, so IPOPT gets its own default iteration limit before that one has a turn
        is_auto = not solver_name or solver_name.lower() == "auto"
        second_chance = (
            is_auto and problem.problem_type not in NO_OBJECTIVE_TYPES and problem.problem_type != ProblemType.MCP
            and problem.num_vars <= SMALL_NLP and problem.num_eqs <= SMALL_NLP
        )
        capped = (
            second_chance and problem.problem_type in NONLINEAR_TYPES and self._solvers["ipopt"].is_available()
            and int(problem.options.get("iterlim", 100000)) > IPOPT_FIRST_ITERS  # type: ignore[call-overload]
        )
        first = replace(problem, options={**problem.options, "iterlim": IPOPT_FIRST_ITERS}) if capped else problem
        result = self._solve(first, solver_name)

        def again(name: str, model: OptimizationProblem = problem) -> Optional[SolveResult]:
            left = timer.remaining(model, result.iterations)
            if left is None:
                return None
            other = self._solve(left, name)
            other.iterations = result.iterations = result.iterations + other.iterations
            return other

        # Wide coefficient ranges can defeat simplex's feasibility check.
        # An explicit backend on the retry prevents a loop back to simplex.
        if (
            is_auto and problem.problem_type == ProblemType.LP and result.solver_name == "simplex"
            and result.solve_status == SolveStatus.TERMINATED_BY_SOLVER
            and result.model_status == ModelStatus.INTERMEDIATE_INFEASIBLE
            and (highs := self._solvers.get("highs")) and highs.is_available()
            and self._needs_high_precision_builtin(problem)
        ):
            try:
                retry = again("highs")
            except SolverError:
                logger.debug("HiGHS retry failed", exc_info=True)
            else:
                if retry and retry.is_optimal:
                    retry.message = f"Simplex failed feasibility verification. Retried with HiGHS. {retry.message}"
                    result = retry

        if (
            second_chance and result.solver_name == "ipopt"
            and result.model_status in (*_UNSETTLED, ModelStatus.NO_SOLUTION)  # more equations than free variables
            and result.solve_status != SolveStatus.RESOURCE_INTERRUPT
        ):  # the built-in solver sometimes settles a small model that IPOPT cannot
            stopped = capped and result.iterations >= IPOPT_FIRST_ITERS and result.model_status != ModelStatus.LOCALLY_INFEASIBLE
            second = again("auglag")
            if second and second.is_optimal and recheck_minimum(problem, result, second, timer)[1]:
                second = None  # auglag does not look for descent, so it accepts saddles
            if second and (second.is_optimal or second.model_status == ModelStatus.UNBOUNDED):  # it proves the latter
                second.iterations = result.iterations
                second.message = f"ipopt did not confirm a solution; using 'auglag' instead; {second.message}"
                result = second
            elif stopped and (third := again("ipopt")) and (
                third.model_status in _DEFINITE or result.solve_status == SolveStatus.ITERATION_INTERRUPT
            ):
                result = third
            if (
                second and second.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL != result.model_status
                and (result.model_status in _UNSETTLED or result.model_status == ModelStatus.NO_SOLUTION)
            ):  # a feasible point is worth more than none
                second.iterations = result.iterations
                second.message = f"{result.message}; auglag: {second.message}"
                result = second
        elif search and second_chance and result.solver_name == "ipopt" and result.is_optimal and (
            _has_kinks(problem) or result.degenerate and (
                problem.num_vars <= 50  # where auglag takes no time
                or all(abs(result.primal[v.col] - v.initial) <= 1e-2 * max(1.0, abs(v.initial))
                       for v in problem.variables if v.col != problem.objective_col)
            )
        ):
            # A model often starts at such a point, as with x = y = 0. IPOPT stays there, while auglag moves away
            seconds = min(float(problem.options.get("reslim", 60.0)), time.perf_counter() - timer.started + 5.0)  # type: ignore[arg-type]
            alone = result.iterations
            second = again("auglag", replace(problem, options={**problem.options, "reslim": seconds}))
            if second is None or (
                # Cut short by the limits of the user, it is an opinion only if it had as many iterations as IPOPT
                second.solve_status in (SolveStatus.ITERATION_INTERRUPT, SolveStatus.RESOURCE_INTERRUPT)
                and timer.remaining(problem, result.iterations) is None
                and result.iterations < 2 * alone and not _is_better(problem, second, result)
            ):
                out_of_time = result.iterations < int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
                result.solve_status = SolveStatus.RESOURCE_INTERRUPT if out_of_time else SolveStatus.ITERATION_INTERRUPT
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                result.message += "; limit reached before the search for a better point beyond this flat point or kink was done"
            if second and second.model_status == ModelStatus.UNBOUNDED:  # it proves this
                second.message = f"ipopt found only a stationary point; using 'auglag' instead; {second.message}"
                result = second
            elif second and _is_better(problem, second, result):
                start = [replace(v, initial=second.primal[v.col]) for v in problem.variables]
                third = again("ipopt", replace(problem, variables=start))
                if third and (third.model_status == ModelStatus.UNBOUNDED or third.is_optimal and _is_better(problem, third, result)):
                    third.message = f"started from a better point that 'auglag' found; {third.message}"
                    result = third
                elif second.is_optimal or not (third and third.is_optimal) or _is_better(problem, result, third):
                    # Otherwise IPOPT is back at the first point or at one as good
                    if second.is_optimal and recheck_minimum(problem, result, second, timer)[1]:
                        second.solve_status, second.model_status = SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL
                        second.rejected = True
                        second.message = "the objective still falls from there"
                    # Even without a confirmed optimum, the better point refutes the first one
                    second.iterations = result.iterations
                    second.message = f"'auglag' found a better point than ipopt; {second.message}"
                    result = second
        if (
            problem.problem_type == ProblemType.CNS and result.solver_name == "ipopt" and not result.is_optimal
            and (not solver_name or solver_name.lower() == "auto") and problem.num_eqs <= LARGE_MCP
            and result.solve_status != SolveStatus.RESOURCE_INTERRUPT
        ):  # IPOPT only knows floats, while the built-in solver evaluates the equations as written
            exact = again("mcp")
            result = exact if exact and exact.is_optimal else result
        elif not impossible:
            result = self._settle_linear_rows(problem, result, timer)
        if impossible and not result.has_feasible_solution and "the model has no solution" not in result.message:
            result.message += f"; the model has no solution: {impossible} cannot hold within the bounds of its variables"
        result.solve_time = time.perf_counter() - timer.started
        # The verdict on an MCP or CNS solution already rests on the equations as written
        certified = result.is_optimal and problem.problem_type in NO_OBJECTIVE_TYPES
        if result.model_status in _DEFINITE and not certified and (
            rows := misjudged_rows(problem, result.primal, local=result.model_status == ModelStatus.LOCALLY_OPTIMAL, result=result)
        ):
            result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.message += (
                f"; {', '.join(rows[:5])}: constants cancel or are rounded away, so the solver did not see the equation as "
                "written: scale the model, or give its variables bounds")
        _leave_open(problem, undecided, result)
        if (result.model_status == ModelStatus.OPTIMAL and problem.problem_type in (ProblemType.MIP, ProblemType.MINLP, ProblemType.MIQCP)
                and problem.is_linear and problem.has_discrete_vars and result.primal):
            mip = replace(problem, problem_type=ProblemType.MIP)
            highs = HiGHSSolver(prove=False)
            result.solve_time = time.perf_counter() - timer.started
            check = _Claim(mip, result, highs.solve if highs.is_available() else SimplexLPSolver(prove=False).solve)
            try:
                result = check.recheck(highs)
            except Exception:  # whatever goes wrong in this additional check must not cost the result
                pass
            result.solve_time = time.perf_counter() - timer.started
        if undecided or problem.doubtful or solver_name and solver_name.lower() in IPOPT_STANDS_IN_FOR - self._solvers.keys():
            return result  # in the second case it was here as "ipopt"
        accepted = result.is_optimal
        result = self._confirm(problem, result, time.perf_counter() - timer.started)
        if result.is_optimal and not accepted:
            return result
        # Only a few directions can be searched cheaply. Larger models keep the ordinary solver verdict.
        if (problem.num_vars <= 16 and problem.num_eqs <= SMALL_NLP
                and problem.problem_type in NONLINEAR_TYPES and problem.problem_type != ProblemType.CNS
                and result.solver_name in ("ipopt", "auglag") and result.primal and constant_objective(problem) is None
                and (result.is_optimal or result.model_status in _UNSETTLED)):
            result = self._refine(problem, result, timer)
            result.solve_time = time.perf_counter() - timer.started
            if accepted and not result.is_optimal:  # the refinement found a fault
                limit = int(problem.options.get("iterlim", 100000)) - timer.discarded  # type: ignore[call-overload]
                left = replace(problem, options={**problem.options, "iterlim": limit})
                result = self._confirm(left, result, time.perf_counter() - timer.started)
        return result

    def _settle_linear_rows(self, problem: OptimizationProblem, result: SolveResult, timer: SolveTimer) -> SolveResult:
        """With only linear rows beside a free objective, a nonlinear solver is not believed that there is no solution."""
        infeasible = result.model_status in (ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE)
        if (
            problem.problem_type not in NONLINEAR_TYPES or problem.problem_type == ProblemType.CNS
            or not infeasible and (result.solver_name == "ipopt" or result.model_status not in _UNSETTLED)
        ):
            return result
        row, coef, _ = _find_eliminable_obj_eq(problem)
        rows = [replace(eq, row=n) for n, eq in enumerate(eq for eq in problem.equations if eq.row != row)]
        if row is None or problem.is_linear or not all(eq.is_linear for eq in rows):
            return result
        left = timer.remaining(problem, result.iterations)
        if left is None:
            if not infeasible and float(problem.options.get("reslim", 60.0)) < 1.0:  # type: ignore[arg-type]
                return result  # the search would take longer than the user allows for the whole solve
            left = replace(problem, options={**problem.options, "reslim": 1.0})
        start = result.primal or [v.initial for v in problem.variables]
        own = own_optimum(left, result, start) if result.solver_name != "ipopt" else None
        if own is not None or not infeasible:
            return own or result
        goal = problem.objective_col
        linear = replace(left, problem_type=ProblemType.LP, equations=rows, variables=[
            replace(v, lower=0.0, upper=0.0) if v.col == goal else v for v in problem.variables])
        highs = self._solvers["highs"]
        found = (highs if highs.is_available() else SimplexLPSolver()).solve(linear)
        if found.model_status in (ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE):
            return result
        try:
            x = found.primal[:]
            x[goal] = -problem.equations[row].eval_residual(x)[0] / coef
            if not is_solution(problem, x):  # only within wider tolerances
                return result
        except (EvaluationError, ArithmeticError, ValueError, IndexError):
            return replace(
                result, solve_status=SolveStatus.TERMINATED_BY_SOLVER, model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                message=f"{result.message}; but a linear program did not confirm that the equations have no solution")
        own = own_optimum(left, result, x)
        return own or replace(
            result, solve_status=SolveStatus.TERMINATED_BY_SOLVER, model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL, primal=x,
            objective_value=x[goal], equation_levels=[_equation_level(eq, x) for eq in problem.equations],
            message=f"{result.message}; but a linear program found a solution of the equations, which is returned")

    def _confirm(self, problem: OptimizationProblem, result: SolveResult, elapsed: float) -> SolveResult:
        """What IPOPT found, but could not confirm, is accepted with a proof only. All other results stay as they are."""
        if (
            problem.problem_type not in NONLINEAR_TYPES or problem.problem_type in NO_OBJECTIVE_TYPES
            or result.is_optimal or not result.primal
            or result.model_status in (ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.UNBOUNDED)
            or result.solve_status == SolveStatus.RESOURCE_INTERRUPT
            or result.solver_name != "ipopt" or not self._solvers["ipopt"].is_available()
        ):
            return result
        started = time.perf_counter()
        try:
            proven = confirm_result(problem, result, elapsed)
            if (
                proven is None or not verify_primal_feasibility(problem, proven.primal, feas_tol=1e-6)[0]
                or misjudged_rows(problem, proven.primal, local=True, result=proven)
            ):
                return result
            proven.solve_time = elapsed + (time.perf_counter() - started)
            if proven.solve_time > elapsed + confirmation_budget(problem, elapsed):
                return result
        except Exception:  # an error evaluating the original equations also leaves the refusal in force
            return result
        finally:
            result.solve_time = elapsed + (time.perf_counter() - started)
        return proven

    def _confirm_refinement(self, problem: OptimizationProblem, backend: SolverBackend, candidate: SolveResult,
                            timer: SolveTimer) -> Optional[SolveResult]:
        """Require an ordinary backend verdict before reversing a refusal. Never recurse into refinement."""
        other = self._solvers.get("ipopt" if backend.name == "auglag" else "auglag")
        starts = [candidate.primal]
        sizes = _variable_sizes(problem, candidate.primal)
        if (other is None or type(other) is type(backend) or not other.is_available()
                or not other.supports(problem.problem_type)):
            other = backend
            vs = problem.variables
            free = [v.lower < v.upper and v.col != problem.objective_col for v in vs]
            if not any(eq.nl_node is None and eq.nl_eval is not None for eq in problem.equations):
                sizes.update(_balance_units(problem, candidate.primal, candidate.duals))
                for j, value in enumerate(candidate.primal):
                    if free[j] and 0 < abs(value) < 0.01:
                        sizes.setdefault(j, abs(value))
            units = _in_units(problem, candidate.primal, sizes).variables
            moved = _nudge_interior([v.initial for v in units], [v.lower for v in units], [v.upper for v in units],
                                    free, step=0.5)
            origin = [min(v.upper, max(v.lower, v.initial)) for v in vs]
            # Move halfway toward the interior and toward the model start to reduce domain errors.
            starts = [[(a + b) / 2 for a, b in zip(candidate.primal, target)]
                      for target in ([v * sizes.get(j, 1.0) for j, v in enumerate(moved)], origin)]
            if not any(f and a != b for f, a, b in zip(free, *starts)):
                return None
        best = candidate
        for start in starts:
            left = timer.remaining(problem, candidate.iterations)
            if left is None:
                return None
            left = _refinement_limit(left, other.name)
            model = _in_units(left, start, sizes)
            if other.name == "ipopt" and any(
                v.lower < v.upper and (cost or v.lower < v.initial < v.upper)
                and min(v.initial - v.lower, v.upper - v.initial) < 0.01
                for v, cost in zip(model.variables, candidate.reduced_costs)
            ):
                # IPOPT's default interior push moves a near-bound start by up to 0.01.
                eps = math.ulp(1.0)
                opts = model.options.get("ipopt_options")
                warm = {"bound_relax_factor": 0.0, "bound_push": eps, "bound_frac": eps, "mu_init": eps,
                        **(opts if isinstance(opts, Mapping) else {})}
                model = replace(model, options={**model.options, "ipopt_options": warm})
            scaled = _scaled_objective(model, [v.initial for v in model.variables]) if other is backend else None
            result = _center_objective(scaled[0] if scaled else model, lambda p: self._solve(p, other.name))
            candidate.iterations += result.iterations
            if (not result.is_optimal or result.solve_status != SolveStatus.NORMAL_COMPLETION
                    or result.iterations > cast(int, left.options["iterlim"]) or not result.primal
                    or time.perf_counter() >= timer.deadline(problem)):
                return None
            if scaled:
                _restore_objective(model, result, scaled[1], scaled[2])
            for j, size in sizes.items():
                result.primal[j] *= size
                if result.reduced_costs:
                    result.reduced_costs[j] /= size
            if (not verify_primal_feasibility(problem, result.primal, feas_tol=1e-6)[0]
                    or misjudged_rows(problem, result.primal, local=result.model_status == ModelStatus.LOCALLY_OPTIMAL, result=result)):
                return None
            if _improves(problem, result.primal, candidate.primal, STRICT_TOLERANCE):
                return None  # A restart at a substantially worse objective does not corroborate the candidate.
            if _improves(problem, best.primal, result.primal, STRICT_TOLERANCE):
                row, _, _ = _find_eliminable_obj_eq(problem)
                if row is None or not no_less_feasible(problem, best.primal, result.primal, row):
                    return None
                best = result
            elif best is candidate and not _same_point(problem, candidate.primal, result.primal):
                row, coef, _ = _find_eliminable_obj_eq(problem)
                if (row is None or not _admissible_trial(problem, candidate.primal, result.primal[:], row, coef)
                        or not _stationary(problem, replace(result), timer.deadline(problem))
                        or _optimality_failure(problem, result, timer.deadline(problem))):
                    return None
                best = result
        best.iterations = candidate.iterations
        return best

    def _refine(self, problem: OptimizationProblem, first: SolveResult, timer: SolveTimer) -> SolveResult:
        """Keep an accepted point intact unless an independent check contradicts it."""
        if (not first.is_optimal and _has_kinks(problem)
                or first.solve_status not in (SolveStatus.NORMAL_COMPLETION, SolveStatus.TERMINATED_BY_SOLVER)
                or timer.remaining(problem, first.iterations) is None):
            return first
        material = False
        used = first.iterations
        restart: list[float] = []

        def count_trial() -> None:
            nonlocal used
            used += 1

        def incumbent() -> SolveResult:
            if used > first.iterations:
                timer.discarded = used - first.iterations
                first.message += f"; discarded refinement used {timer.discarded} additional iterations"
            return first

        try:
            failure = _optimality_failure(problem, first, timer.deadline(problem), restart) if first.is_optimal else ""
            # Smaller gains justify a replacement. Only a material error justifies losing the incumbent.
            if restart:
                material = _improves(problem, first.primal, restart, STRICT_TOLERANCE)
            elif failure:
                scale = max(1.0, abs(_objective(problem, first.primal)))
                material = _balance_error(problem, first)[0] > STRICT_TOLERANCE * scale
            sizes = _balance_units(problem, first.primal, first.duals)
            if time.perf_counter() >= timer.deadline(problem) or first.is_optimal and not failure and not sizes:
                return first
            backend = self._solvers[first.solver_name]
            if not first.is_optimal:
                restart = _nearby_descent(problem, first.primal, 1 if problem.sense == ObjSense.MIN else -1,
                                          timer.deadline(problem)) or []
            row, coef, _ = _find_eliminable_obj_eq(problem)
            if row is None:
                return first
            # Opposite descents along a face can have different multiplier signs.
            starts = [restart]
            if first.is_optimal and restart:
                origin = [v.initial for v in problem.variables]
                opposite = [2 * a - b for a, b in zip(origin, restart)]
                try:
                    if (not any(g for j, g in problem.equations[row].all_slopes(origin).items() if j != problem.objective_col)
                            and _admissible_trial(problem, first.primal, opposite, row, coef)
                            and _improves(problem, first.primal, opposite)):
                        starts.append(opposite)
                except (EvaluationError, ArithmeticError, ValueError):
                    pass  # The original start or its reflection can be outside the domain.
            # Try a line or price correction before spending the budget on a second solve.
            for start_point in [*starts, None]:
                if start_point is None:
                    start = restart or ([v.initial for v in problem.variables] if sizes else first.primal)
                    if not sizes and not problem.is_linear:
                        sizes = _variable_sizes(problem, start)
                    model = _in_units(problem, start, sizes)
                    scaled = _scaled_objective(model, [v.initial for v in model.variables])
                    left = timer.remaining(scaled[0] if scaled else model, used)
                    if left is None:
                        break
                    left = _refinement_limit(left, backend.name)
                    if first.solver_name == "auglag" and model.is_linear and is_small(model):
                        retry = SimplexLPSolver().solve(replace(left, problem_type=ProblemType.LP))
                        retry.solver_name = first.solver_name
                    else:
                        retry = _center_objective(left, backend.solve)
                    used += retry.iterations
                    if (retry.solve_status == SolveStatus.RESOURCE_INTERRUPT or time.perf_counter() >= timer.deadline(problem)
                            or retry.iterations > cast(int, left.options["iterlim"])):
                        return incumbent()
                    if retry.primal:
                        if scaled:
                            _restore_objective(model, retry, scaled[1], scaled[2])
                        for j, size in sizes.items():
                            retry.primal[j] *= size
                    attempt = retry
                else:
                    attempt = first
                if (not attempt.primal or attempt.solve_status == SolveStatus.ITERATION_INTERRUPT
                        or not (attempt.is_optimal or attempt.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL)):
                    continue
                point = start_point if attempt is first and start_point else attempt.primal
                # Restore simple bounds before balances so corrections do not undo a tight bound.
                x = [min(v.upper, max(v.lower, value)) for v, value in zip(problem.variables, point)]
                pinned = {v.col for v in problem.variables if v.lower == v.upper}
                for eq in sorted(problem.equations, key=lambda e: len(e.linear_coeffs)):
                    if eq.row == row or not eq.is_linear or eq.sense == EqSense.FREE:
                        continue
                    residual = math.fsum([-eq.rhs] + [a * x[j] for j, a in eq.linear_coeffs.items()])
                    if eq.sense != EqSense.EQ and (residual if eq.sense == EqSense.LE else -residual) < 0:
                        continue
                    for j, a in sorted(eq.linear_coeffs.items(), key=lambda item: -abs(item[1])):
                        v = problem.variables[j]
                        if j not in pinned and a and v.lower <= x[j] - residual / a <= v.upper:
                            x[j] -= residual / a
                            pinned.add(j)
                            break
                budget = timer.remaining(problem, used)
                if budget is None:
                    break
                trial = x[:]
                _on_line(budget, trial, row, coef, timer.deadline(problem), count_trial)
                # A cheaper point off the feasible line must not block a correction.
                if trial != x and (not _improves(problem, trial, x) or any(
                    _violated(eq.sense, eq.eval_residual(x)[0])
                    for eq in problem.equations if eq.row != row and eq.sense != EqSense.FREE
                )):
                    x = trial
                x[problem.objective_col] = 0.0
                x[problem.objective_col] = -problem.equations[row].eval_residual(x)[0] / coef
                if first.is_optimal and not _admissible_trial(problem, first.primal, x, row, coef):
                    continue
                if not first.is_optimal:
                    # A retry can land on a different feasible component, much worse than the supplied start.
                    origin = [v.initial for v in problem.variables]
                    if (_admissible_trial(problem, x, origin, row, coef)
                            and _improves(problem, x, origin, STRICT_TOLERANCE)):
                        continue
                candidate = replace(attempt, primal=x, objective_value=x[problem.objective_col], iterations=used, rejected=False)
                if not (verify_primal_feasibility(problem, x, feas_tol=1e-6)[0]
                        and _stationary(problem, candidate, None if first.is_optimal else timer.deadline(problem))
                        and not misjudged_rows(problem, x, local=True, result=candidate)
                        and not _optimality_failure(problem, candidate, timer.deadline(problem))):
                    continue
                if any(r.rejected and not _improves(problem, r.primal, x) for r in (first, attempt)):
                    # Recheck apparent descent with the corrected point and its refitted prices.
                    confirmed, _ = recheck_minimum(problem, candidate, candidate, timer)
                    used = candidate.iterations
                    if not confirmed:
                        continue
                if first.is_optimal and (restart or not failure) and not _improves(problem, first.primal, x):
                    # A checked solution can supply a missing price at the incumbent.
                    priced = replace(first, duals=candidate.duals)
                    if not _balance_error(problem, priced)[0]:
                        continue
                checked = candidate
                if not first.is_optimal:
                    try:
                        verified = self._confirm_refinement(problem, backend, candidate, timer)
                    finally:
                        used = candidate.iterations
                    if verified is None or not _passes_curvature(problem, verified, timer.deadline(problem)):
                        return incumbent()
                    checked = verified
                if time.perf_counter() >= timer.deadline(problem):
                    return incumbent()
                if checked is not candidate:
                    return checked
                candidate.model_status = ModelStatus.LOCALLY_OPTIMAL
                candidate.solve_status = SolveStatus.NORMAL_COMPLETION
                candidate.message = "Locally optimal after refinement in original units"
                candidate.equation_levels = [eq.eval_residual(x)[0] + eq.rhs for eq in problem.equations]
                return candidate
        except TimeoutError:
            return incumbent()
        except (EvaluationError, ArithmeticError, ValueError, SolverError):
            pass
        if material and time.perf_counter() < timer.deadline(problem):
            return replace(incumbent(), solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                           model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL, message=f"{first.message}; {failure}")
        return incumbent()

    def _solve(self, problem: OptimizationProblem, solver_name: Optional[str]) -> SolveResult:
        requested = self._solvers.get((solver_name or "").lower())
        if (
            solver_name
            and (problem.problem_type in MINLP_TYPES and solver_name.lower() in OTHER_MINLP_SOLVERS
                 or problem.problem_type == ProblemType.CNS and solver_name.lower() in ("path", "pathc"))
            and not (requested and requested.is_available() and requested.supports(problem.problem_type))
        ):
            result = self._solve(problem, None)
            notice = f"Requested solver {solver_name!r} is not available; using {result.solver_name!r} instead"
            logger.warning("%s", notice)
            result.message = f"{notice}; {result.message}"
            return result
        if (
            solver_name
            and solver_name.lower() in IPOPT_STANDS_IN_FOR - self._solvers.keys()
            and problem.problem_type in NONLINEAR_TYPES
        ):
            if "ipopt" not in self._solvers or not self._solvers["ipopt"].is_available():
                raise SolverError(
                    f"Requested solver {solver_name!r} is a commercial solver that OpenGAMS does not provide, and its "
                    "substitute IPOPT is not installed. Run: pip install 'opengams[ipopt]' (or 'opengams[manage]')"
                )
            notice = f"Requested solver {solver_name!r} is not available; starting with 'ipopt' under automatic selection"
            logger.warning("%s", notice)
            result = self._solve_model(problem, search=False)
            result.message = f"{notice}; {result.message}"
            return result
        if (
            solver_name
            and problem.problem_type == ProblemType.MCP
            and solver_name.lower() in PROPRIETARY_MCP_SOLVERS - self._solvers.keys()
        ):
            result = self._solve_mcp(problem)
            notice = f"Requested solver {solver_name!r} is not available; using {result.solver_name!r} instead"
            logger.warning("%s", notice)
            result.message = f"{notice}; {result.message}"
            return result
        if (
            solver_name
            and solver_name.lower() in OTHER_LP_SOLVERS
            and problem.problem_type in LINEAR_TYPES
            and not (requested and requested.is_available() and requested.supports(problem.problem_type))
        ):
            result = self._solve(problem, None)
            notice = f"Requested solver {solver_name!r} is not available; using {result.solver_name!r} instead"
            logger.warning("%s", notice)
            result.message = f"{notice}; {result.message}"
            return result
        is_auto = not solver_name or solver_name.lower() == "auto"
        if is_auto and problem.problem_type == ProblemType.MCP:
            return self._solve_mcp(problem)
        if problem.problem_type in (ProblemType.MINLP, ProblemType.MIQCP) and problem.is_linear:
            if is_auto or (requested and requested.name in ("highs", "scipy", "glpk")):
                return self._solve(replace(problem, problem_type=ProblemType.MIP), solver_name)
        if not is_auto:
            backend = self.get(solver_name)  # type: ignore[arg-type]
            if not backend.supports(problem.problem_type):
                raise SolverError(
                    f"Solver {backend.name!r} does not support {problem.problem_type.value.upper()} models"
                )
        else:
            backend = self.select_default(problem)
        if is_auto and backend.name == "scip" and problem.problem_type in (
            ProblemType.QCP, ProblemType.NLP, ProblemType.RMIQCP, ProblemType.RMINLP
        ):
            try:
                result = backend.solve(problem)
            except SolverError:
                fallback_chain = (
                    ("clarabel", "auglag") if problem.problem_type == ProblemType.QCP else ("auglag",)
                )
                result = None  # type: ignore[assignment]
                for fb_name in fallback_chain:
                    fb = self._solvers.get(fb_name)
                    if not (fb and fb.is_available() and fb.supports(problem.problem_type)):
                        continue
                    try:
                        backend = fb
                        result = backend.solve(problem)
                        break
                    except SolverError:
                        if fb_name == "auglag":
                            raise
                assert result is not None
        elif is_auto and backend.name == "clarabel" and problem.problem_type == ProblemType.QCP:
            try:
                result = backend.solve(problem)
            except SolverError:
                backend = self._solvers["auglag"]
                result = backend.solve(problem)
        else:
            result = backend.solve(problem)
        can_fallback = (
            is_auto
            and not backend.is_builtin
            and is_small(problem)
            and result.solve_status not in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT)
        )
        # In auto mode, fall back to built-in exact solver when an external backend returns an
        # ambiguous ERROR_UNKNOWN (e.g. HiGHS kUnboundedOrInfeasible MIP or dropped small coeff),
        # or when SciPy returns INFEASIBLE/UNBOUNDED (confirming upstream linprog edge cases).
        if can_fallback and (
            result.model_status == ModelStatus.ERROR_UNKNOWN
            or (
                backend.name == "scipy"
                and result.model_status in (ModelStatus.INFEASIBLE, ModelStatus.UNBOUNDED)
            )
        ):
            fallback_name = "bnb" if problem.problem_type == ProblemType.MIP else "simplex"
            fb = self._solvers.get(fallback_name)
            if fb and fb.supports(problem.problem_type):
                return self._solve_model(problem, solver_name=fallback_name)
        # Where the tolerances of an external solver prove nothing, the built-in one may settle it in rational numbers
        if can_fallback and is_unproven(result) and problem.problem_type in (ProblemType.LP, ProblemType.RMIP, ProblemType.MIP):
            settled = self._solve_model(problem, "bnb" if problem.problem_type == ProblemType.MIP else "simplex")
            return settled if settled.model_status in _DEFINITE else result
        if (
            result.is_optimal or result.model_status == ModelStatus.INTEGER_SOLUTION
        ) and problem.problem_type not in backend.certifies:
            is_feas, max_viol, feas_msg = verify_primal_feasibility(
                problem,
                result.primal,
                feas_tol=1e-5,
                check_integrality=problem.problem_type in DISCRETE_TYPES,
            )
            if not is_feas:
                # In auto mode, fall back to built-in exact solver if an external backend violates feasibility
                if can_fallback:
                    fallback_name = "bnb" if problem.problem_type == ProblemType.MIP else "simplex"
                    fb = self._solvers.get(fallback_name)
                    if fb and fb.supports(problem.problem_type):
                        return self._solve_model(problem, solver_name=fallback_name)
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = (ModelStatus.INTERMEDIATE_INFEASIBLE if result.primal and problem.problem_type in DISCRETE_TYPES
                                       else ModelStatus.ERROR_UNKNOWN)
                if rows := misjudged_rows(problem, result.primal):  # the solution may be right, which floats cannot tell
                    result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                    result.message += f"; {', '.join(rows[:5])}: constants cancel or are rounded away: scale the model"
                prefix = f"{result.message}; " if result.message else ""
                result.message = (
                    f"{prefix}Post-solve feasibility gate failed "
                    f"(max violation={max_viol:.3e}): {feas_msg}"
                )
        return result


DEFAULT_REGISTRY = SolverRegistry()


def _leave_open(problem: OptimizationProblem, undecided: list[str], result: SolveResult) -> None:
    """Confirm nothing that depends on a row or a condition which could not be decided."""
    if problem.doubtful and result.model_status in _DEFINITE:
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += (
            f"; terms cancel in the condition of {', '.join(problem.doubtful[:5])}, so rounding may have left out a row or added "
            "one: compare with a small tolerance instead of 0")
    if undecided and (result.is_optimal or result.model_status in (ModelStatus.INTEGER_SOLUTION, ModelStatus.UNBOUNDED)):
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += (
            f"; {', '.join(undecided[:5])} with only fixed variables or terms that cancel cannot be checked to 1e-6, because terms are too "
            "large or cancel, or a function jumps: scale the model")


def withhold(problem: OptimizationProblem, result: SolveResult) -> None:
    """The same for a result of the Rust engine, which does not see what the problem says about rows that were left out."""
    _leave_open(problem, problem.undecided, result)
    if result.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL and problem.missed:
        result.model_status = ModelStatus.INTERMEDIATE_INFEASIBLE
        result.message += f"; {unmet(problem, result.primal)}"


def solve_problem(problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
    from opengams import _backend

    check_complete(problem)
    problem = as_given(problem)
    result = _backend.solve(problem, solver_name)
    return DEFAULT_REGISTRY.solve(problem, solver_name=solver_name) if result is None else result
