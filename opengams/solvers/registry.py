"""Pluggable solver registry supporting built-in and auto-detected open-source solvers."""

from __future__ import annotations

import logging
import math
import time
from dataclasses import replace
from typing import Optional

from opengams.errors import EvaluationError, SolverError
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
    accurate_residual,
    check_constant_rows,
    constant_objective,
    misjudged_rows,
    validate_problem,
    verify_primal_feasibility,
)
from opengams.lang.ad import extract_linear_var_from_nl
from opengams.lang.precise import precise_interval
from opengams.solvers.base import SolverBackend
from opengams.solvers.bonmin import BonminSolver
from opengams.solvers.clarabel import ClarabelSolver
from opengams.solvers.duality import is_small, is_unproven
from opengams.solvers.external import GLPKCliSolver, HiGHSSolver, SciPySolver
from opengams.solvers.ipopt import IPOPT_FIRST_ITERS, IPOPTSolver, SolveTimer, _restore_objective, _scaled_objective, recheck_minimum
from opengams.solvers.mcp import SemismoothMCPSolver
from opengams.solvers.minlp import BranchAndBoundMINLPSolver
from opengams.solvers.mip import BranchAndBoundMIPSolver
from opengams.solvers.nlp import (
    AugmentedLagrangianNLPSolver, _find_eliminable_obj_eq, _in_units, _least_residual, _nearby_slopes, _without_constant,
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


def _at_kink(problem: OptimizationProblem) -> Optional[SolveResult]:
    """An interval bound can certify a nonsmooth objective even when there is no derivative at the start."""
    if problem.num_eqs != 1 or not _has_kinks(problem):
        return None
    row, coef, rest = _find_eliminable_obj_eq(problem)
    if row is None or rest is None:
        return None
    x = [v.initial for v in problem.variables]
    if any(not v.lower < x[v.col] < v.upper for v in problem.variables):
        return None
    low, high = precise_interval(rest, [(v.lower, v.upper) for v in problem.variables])
    bound = high if (problem.sense == ObjSense.MIN) == (coef > 0) else low
    if bound != 0 or precise_interval(rest, x) != (0.0, 0.0):
        return None
    x[problem.objective_col] = 0.0
    return SolveResult("presolve", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.0, x,
                       [0.0] * len(x), [problem.equations[row].rhs], [1.0 / coef],
                       message="Starting point attains the objective bound. Use DNLP for nonsmooth functions.")


def _demand(eq: EquationIR, fixed: dict[int, float]) -> float:
    """Move fixed quantities to the right of a balance, including a fixed demand variable."""
    terms = [eq.rhs - eq.level_shift]
    if eq.is_linear:
        terms.extend(-a * fixed[j] for j, a in eq.linear_coeffs.items() if j in fixed)
    elif fixed and eq.nl_node is not None:
        for j in fixed.keys() & eq.nl_node.referenced_vars():
            if term := extract_linear_var_from_nl(eq.nl_node, j):
                terms.append(-term[0] * fixed[j])
    return abs(math.fsum(terms))


def _balance_units(problem: OptimizationProblem, x: list[float]) -> tuple[dict[int, float], list[float]]:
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
                if not eq.is_linear or problem.objective_col in eq.linear_coeffs:
                    continue
                demand = max((abs(a) * sizes[j] for j, a in eq.linear_coeffs.items() if j in sizes), default=0.0)
                if not demand:
                    linked.append(eq)
                    continue
            residual, slopes = eq.eval_residual(x)
            if problem.objective_col in slopes:
                continue
            if eq.sense != EqSense.EQ and (residual if eq.sense == EqSense.GE else -residual) > 1e-4 * demand:
                continue
            if not eq.is_linear and not slopes.keys() - fixed.keys():
                # At zero output a production function can have no usable derivative.
                slopes = _nearby_slopes(eq, x, problem, demand)
            for j, g in slopes.items():
                if g:
                    size = demand / abs(g)
                    if size and max(size, abs(x[j])) < math.sqrt(STRICT_TOLERANCE):
                        sizes[j] = max(sizes.get(j, 0.0), size)
        if len(sizes) == before:
            break
        pending = linked
    return sizes, demands


def _optimality_failure(problem: OptimizationProblem, result: SolveResult, deadline: float = math.inf) -> str:
    """Check the returned multipliers and point after undoing all changes of units."""
    if result.solve_status != SolveStatus.NORMAL_COMPLETION or result.iterations > int(problem.options.get("iterlim", 100000)):
        return "solve limit exceeded"
    if result.solver_name == "presolve" or constant_objective(problem) is not None:
        return ""
    x = result.primal
    sign = 1 if problem.sense == ObjSense.MIN else -1
    multipliers = result.duals
    # Dependent equalities can leave multipliers too large to represent their sum.
    if (max(problem.num_vars, problem.num_eqs) <= SMALL_NLP and any(math.ulp(d) > 1e-6 for d in result.duals)
            and all(eq.sense == EqSense.EQ for eq in problem.equations)):
        row, coef, _ = _find_eliminable_obj_eq(problem)
        if row is not None:
            rhs = [-g for g in result.reduced_costs]
            rhs[problem.objective_col] += 1
            for j, slope in problem.equations[row].all_slopes(x).items():
                rhs[j] -= slope / coef
            scale = max(map(abs, rhs)) or 1.0
            rows = [(eq.all_slopes(x), math.inf) for eq in problem.equations if eq.row != row]
            error, duals = _least_residual([g / scale for g in rhs], rows)
            if max(map(abs, error)) > 1e-4 or len(duals) != len(rows):
                return "dependent rows leave an uncancelled slope"
            multipliers = [d * scale for d in duals]
            multipliers.insert(row, 1.0 / coef)
    terms = [[float(v.col == problem.objective_col)] for v in problem.variables]
    relaxation = 0.0
    objective_scale = 0.0
    units, demands = _balance_units(problem, x)
    objective = None
    for eq, dual in zip(problem.equations, multipliers):
        if eq.sense == EqSense.FREE:
            continue
        demand = demands[eq.row]
        slopes = eq.all_slopes(x) if dual or not eq.is_linear else eq.linear_coeffs
        if problem.objective_col not in slopes:
            residual, grad = accurate_residual(eq, x)
            error = abs(residual) if eq.sense == EqSense.EQ else max(0.0, residual if eq.sense == EqSense.LE else -residual)
            if error and (0 < demand < math.sqrt(STRICT_TOLERANCE) or eq.is_linear and eq.sense == EqSense.EQ and demand
                          or units.keys() & grad.keys()):
                scale = max(demand, sum(abs(a * x[j]) for j, a in grad.items() if problem.variables[j].lower < problem.variables[j].upper))
                if error > 1e-4 * scale:
                    return f"material balance error on {eq.full_name}"
            relaxation += abs(dual) * error
        if not dual:
            continue
        if eq.sense != EqSense.EQ:
            if sign * dual * (1 if eq.sense == EqSense.LE else -1) > 1e-6:
                return f"wrong multiplier sign on {eq.full_name}"
            if sign * dual * eq.eval_residual(x)[0] > 1e-4 * max(1.0, abs(dual)):
                return f"nonzero multiplier on slack row {eq.full_name}"
        if problem.objective_col in slopes:
            objective = eq, dual
            objective_scale += sum(abs(dual * g * x[j]) for j, g in slopes.items() if j != problem.objective_col)
        for j, slope in slopes.items():
            terms[j].append(-dual * slope)
    if relaxation > 1e-4 * max(1.0, objective_scale):
        return "balance errors materially change the objective"
    nearby: Optional[list[dict[int, float]]] = None
    for v, column in zip(problem.variables, terms):
        if v.lower == v.upper:
            continue
        j = v.col
        grad = sign * math.fsum(column)
        room = x[j] - v.lower if grad > 0 else v.upper - x[j]
        tolerance = min(1e-5, 1e-4 * min(v.upper - v.lower, units.get(j, 1.0)))
        scale = sum(map(abs, column)) if tolerance < 1e-5 else max(1.0, max(map(abs, column)))
        if room <= tolerance or abs(grad) <= 1e-4 * scale or (j not in units and room * abs(grad) <= 1e-9):
            continue
        # A single objective derivative may already be a difference of large
        # terms. Measure its variation in this coordinate's own units.
        if tolerance < 1e-5 and objective and not objective[0].is_linear:
            eq, dual = objective
            if nearby is None:
                nearby = []
                for delta in (0.1, -0.1):
                    trial = list(x)
                    for k, var in enumerate(problem.variables):
                        if k in units or var.upper - var.lower < 0.1:
                            step = delta * min(var.upper - var.lower, abs(x[k]) or units.get(k, 1.0))
                            trial[k] = min(var.upper, max(var.lower, x[k] + step))
                    try:
                        nearby.append(eq.all_slopes(trial))
                    except (EvaluationError, ArithmeticError, ValueError):
                        continue
            for gradient in nearby:
                scale = max(scale, abs(dual * gradient.get(j, 0.0)))
        if abs(grad) > 1e-4 * scale:
            return f"uncancelled slope on {v.full_name}"
    if problem.num_vars <= 16 and _nearby_descent(problem, x, sign, deadline):
        return "feasible descent near the reported solution"
    result.duals = multipliers
    return ""


def _nearby_descent(problem: OptimizationProblem, x: list[float], sign: int, deadline: float) -> bool:
    """Check both sides of kinks and flat directions, respecting bounds and linear equalities."""
    row, coef, rest = _find_eliminable_obj_eq(problem)
    if row is None or rest is None:
        return False
    rest = _without_constant(rest)
    base, grad = rest.eval_and_grad(x, flat=0.0)
    free = [v.col for v in problem.variables if v.col != problem.objective_col and v.lower < v.upper]
    rows = [eq for eq in problem.equations if eq.row != row and eq.sense != EqSense.FREE]
    equal = [eq for eq in rows if eq.sense == EqSense.EQ]
    pivot = None
    if equal and equal[0].is_linear:
        coeff = equal[0].linear_coeffs
        pivot = max((j for j in free if coeff.get(j)), key=lambda j: abs(coeff[j]), default=None)
        if pivot is not None:
            free.remove(pivot)

    def improvement(direction: dict[int, float], follow: bool = False) -> Optional[float]:
        if time.perf_counter() >= deadline:
            raise TimeoutError
        if pivot is not None:
            direction[pivot] = -sum(coeff.get(j, 0.0) * d for j, d in direction.items()) / coeff[pivot]
        trial = list(x)
        for j, d in direction.items():
            trial[j] += d
            if not problem.variables[j].lower <= trial[j] <= problem.variables[j].upper:
                return None
        try:
            value, slope = rest.eval_and_grad(trial, flat=0.0)
            # A valley may bend. On extension only, take a secant step
            # in the steepest transverse coordinate before measuring gain.
            if follow and not equal:
                other = max((j for j in free if j not in direction), key=lambda j: abs(slope.get(j, 0.0)), default=None)
                if other is not None and slope.get(other):
                    radius = max(map(abs, direction.values()))
                    neighbor = list(trial)
                    neighbor[other] += math.copysign(radius, sign * slope[other] / coef)
                    if problem.variables[other].lower <= neighbor[other] <= problem.variables[other].upper:
                        _, dg = rest.eval_and_grad(neighbor, flat=0.0)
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
                residual = eq.eval_residual(trial)[0]
                if pivot is not None and eq is equal[0]:
                    # This direction satisfies the linear equality by construction.
                    magnitude = abs(eq.rhs) + sum(abs(a * trial[j]) for j, a in coeff.items())
                    if math.isfinite(magnitude) and abs(residual) <= len(coeff) * math.ulp(magnitude):
                        continue
                if ((eq.sense != EqSense.GE and residual > 0) or (eq.sense != EqSense.LE and residual < 0)
                        or not math.isfinite(residual)):
                    return None
            return gain
        except (ArithmeticError, EvaluationError, ValueError):
            return None

    def descends(direction: dict[int, float]) -> bool:
        # Require local descent before following the ray to measure its worth.
        for scale in (0.01, 0.1, 1.0):
            gain = improvement({j: scale * d for j, d in direction.items()})
            if gain is None:
                return False
        tolerance = 1e-9 * max(1.0, abs(base / coef))
        end = 1.0 / math.ulp(1.0)
        while gain <= tolerance and end - scale > 1e-4 * scale:
            # Doubling can jump over a valley at the end of a rounded plateau.
            step = min(2 * scale, (scale + end) / 2)
            larger = improvement({j: step * d for j, d in direction.items()}, follow=True)
            if larger is None or larger < gain:
                end = step
            else:
                scale, gain = step, larger
        return gain > tolerance

    for j in free:
        v = problem.variables[j]
        # Keep a relative probe above working precision near a zero bound.
        step = max(math.ulp(1.0), 1e-4 * abs(x[j])) if x[j] and grad.get(j) else 1e-4
        step = min(step, (v.upper - v.lower) / 2)
        for d in (step, -step):
            if descends({j: d}):
                return True
    # A solver can stop just short of a flat saddle it started at. Follow
    # the downhill segment to that point before probing its other directions.
    if 2 <= len(free) <= 3 and any(grad.values()):
        start = [v.initial for v in problem.variables]
        back = {j: start[j] - x[j] for j in free}
        if any(back.values()) and all(improvement({j: a * d for j, d in back.items()}) is not None
                                      for a in (0.001, 0.01, 0.1, 0.5, 0.99)):
            try:
                value, slope = rest.eval_and_grad(start, flat=0.0)
                if not any(slope.values()) and sign * (value - base) / coef >= 0:
                    return _nearby_descent(problem, start, sign, deadline)
            except (ArithmeticError, EvaluationError, ValueError):
                pass
    # Include the midpoints of IPOPT's angular grid when checking a flat start.
    if 2 <= len(free) <= 3 and not any(grad.values()):
        for k, j in enumerate(free):
            for other in free[:k]:
                for k_angle in range(1, 144):
                    angle = math.radians(2.5 * k_angle)
                    if descends({j: 1e-4 * math.cos(angle), other: 1e-4 * math.sin(angle)}):
                        return True
    return False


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
        for backend in self._mcp_solvers(problem):
            used = results[-1].iterations if results else 0
            left = timer.remaining(problem, used) if results else problem
            if left is None:
                break
            result = self.solve(left, backend.name)
            result.iterations += used
            result.solve_time = time.perf_counter() - timer.started
            interrupted = result.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT)
            if result.is_optimal or interrupted:
                return result
            results.append(result)
        results[0].message = "; ".join(f"{result.solver_name}: {result.message}" for result in results)
        results[0].iterations = results[-1].iterations
        results[0].solve_time = time.perf_counter() - timer.started
        return results[0]

    def solve(self, problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
        timer = SolveTimer()
        validate_problem(problem)
        broken, undecided, problem = check_constant_rows(problem)
        if broken:
            return SolveResult(
                solver_name or "auto", SolveStatus.NORMAL_COMPLETION, ModelStatus.INFEASIBLE, message=broken)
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
        elif second_chance and result.solver_name == "ipopt" and result.is_optimal and (
            _has_kinks(problem) or result.degenerate and (
                problem.num_vars <= 50  # where auglag takes no time
                or all(abs(result.primal[v.col] - v.initial) <= 1e-2 * max(1.0, abs(v.initial))
                       for v in problem.variables if v.col != problem.objective_col)
            )
        ):
            # A model often starts at such a point, as with x = y = 0. IPOPT stays there, while auglag moves away
            alone = result.iterations
            limit = min(int(problem.options.get("iterlim", 100000)), alone + IPOPT_FIRST_ITERS)  # type: ignore[call-overload]
            second = again("auglag", replace(problem, options={**problem.options, "iterlim": limit}))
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
        result.solve_time = time.perf_counter() - timer.started
        # The verdict on an MCP or CNS solution already rests on the equations as written
        certified = result.is_optimal and problem.problem_type in NO_OBJECTIVE_TYPES
        if result.model_status in _DEFINITE and not certified and (
            rows := misjudged_rows(problem, result.primal, local=result.model_status == ModelStatus.LOCALLY_OPTIMAL)
        ):
            result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.message += (
                f"; {', '.join(rows[:5])}: constants cancel or are rounded away, so the solver did not see the equation as "
                "written: scale the model, or give its variables bounds")
        if undecided and (result.is_optimal or result.model_status == ModelStatus.INTEGER_SOLUTION):
            result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.message += (
                f"; {', '.join(undecided[:5])} with only fixed variables or terms that cancel cannot be checked to 1e-6, because terms are too "
                "large or cancel, or a function jumps: scale the model")
        return result

    def _solve(self, problem: OptimizationProblem, solver_name: Optional[str]) -> SolveResult:
        requested = self._solvers.get((solver_name or "").lower())
        if (
            solver_name
            and problem.problem_type in MINLP_TYPES
            and solver_name.lower() in OTHER_MINLP_SOLVERS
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
            notice = f"Requested solver {solver_name!r} is not available; using 'ipopt' instead"
            logger.warning("%s", notice)
            result = self.solve(problem, "ipopt")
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
        if is_auto and problem.problem_type in (ProblemType.MINLP, ProblemType.MIQCP) and problem.is_linear:
            return self._solve(replace(problem, problem_type=ProblemType.MIP), None)
        if not is_auto:
            backend = self.get(solver_name)  # type: ignore[arg-type]
            if not backend.supports(problem.problem_type):
                raise SolverError(
                    f"Solver {backend.name!r} does not support {problem.problem_type.value.upper()} models"
                )
        else:
            backend = self.select_default(problem)
        nonlinear = problem.problem_type in NONLINEAR_TYPES and problem.problem_type != ProblemType.CNS
        timer = SolveTimer()
        initial = _at_kink(problem) if nonlinear and problem.num_vars <= 50 and backend.name in ("ipopt", "auglag") else None
        if initial is not None:
            result = initial
        elif is_auto and backend.name == "scip" and problem.problem_type in (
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
                return self.solve(problem, solver_name=fallback_name)
        # Where the tolerances of an external solver prove nothing, the built-in one may settle it in rational numbers
        if can_fallback and is_unproven(result) and problem.problem_type in (ProblemType.LP, ProblemType.RMIP, ProblemType.MIP):
            settled = self.solve(problem, "bnb" if problem.problem_type == ProblemType.MIP else "simplex")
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
                        return self.solve(problem, solver_name=fallback_name)
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.ERROR_UNKNOWN
                prefix = f"{result.message}; " if result.message else ""
                result.message = (
                    f"{prefix}Post-solve feasibility gate failed "
                    f"(max violation={max_viol:.3e}): {feas_msg}"
                )
            elif nonlinear and backend.name in ("ipopt", "auglag"):
                try:
                    failure = _optimality_failure(problem, result, timer.deadline(problem))
                except TimeoutError:
                    result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                    result.solve_status = SolveStatus.RESOURCE_INTERRUPT
                    result.message += "; time limit reached during the final check"
                    return result
                except (ArithmeticError, EvaluationError, ValueError):
                    failure = "could not evaluate the final gradient"
                if failure:
                    result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                    result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                    result.message += f"; {failure}"
        if (nonlinear and backend.name in ("ipopt", "auglag") and result.primal and result.model_status in _UNSETTLED
                and result.solve_status not in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT)
                and constant_objective(problem) is None and not any(eq.nl_node is None and eq.nl_eval for eq in problem.equations)):
            # A small RHS only suggests different units after the original point failed.
            try:
                sizes, _ = _balance_units(problem, result.primal)
                left = None
                if sizes:
                    model = _in_units(problem, [v.initial for v in problem.variables], sizes)
                    # Counting tiny quantities in local units can make the cost tiny too.
                    scaled = _scaled_objective(model, [v.initial for v in model.variables]) if backend.name == "auglag" else None
                    left = timer.remaining(scaled[0] if scaled else model, result.iterations)
                if left is not None:
                    retry = backend.solve(left)
                    result.iterations += retry.iterations
                    if retry.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
                        result.solve_status = retry.solve_status
                        result.message += f"; retry in other units: {retry.message}"
                    if retry.is_optimal:
                        if scaled:
                            _restore_objective(model, retry, scaled[1], scaled[2])
                        for j, size in sizes.items():
                            v = problem.variables[j]
                            retry.primal[j] = min(v.upper, max(v.lower, retry.primal[j] * size))
                            retry.reduced_costs[j] /= size
                        retry.iterations = result.iterations
                        if (verify_primal_feasibility(problem, retry.primal, feas_tol=1e-6)[0]
                                and not _optimality_failure(problem, retry, timer.deadline(problem))):
                            result = retry
            except (ArithmeticError, EvaluationError, TimeoutError, ValueError):
                pass
        if (nonlinear and backend.name in ("ipopt", "auglag") and time.perf_counter() >= timer.deadline(problem)
                and constant_objective(problem) is None and (result.is_optimal or result.model_status in _UNSETTLED)):
            if result.is_optimal:
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.solve_status = SolveStatus.RESOURCE_INTERRUPT
            result.message += "; time limit reached checking the solution"
        return result


DEFAULT_REGISTRY = SolverRegistry()


def solve_problem(problem: OptimizationProblem, solver_name: Optional[str] = None) -> SolveResult:
    return DEFAULT_REGISTRY.solve(problem, solver_name=solver_name)
