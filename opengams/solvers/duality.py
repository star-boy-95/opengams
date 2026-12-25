"""Proofs in rational arithmetic that an LP or MIP solver is right, for all linear backends.

Solvers work with tolerances. That is harmless as long as the variables are bounded, but ``1000*x - 1000.0000000001*y``
with ``x = y`` falls without end, if only by 1e-10 for each unit, and the first point where it is below -1 is far out. So
"optimal" and "infeasible" need multipliers of the rows that leave no slope towards an infinite bound. The solver
proposes them, and they are corrected in rational numbers, since rounding alone leaves slopes, too.
"""

from __future__ import annotations

import heapq
import math
import time
from abc import abstractmethod
from dataclasses import replace
from fractions import Fraction
from typing import Callable, Iterable, Mapping, Optional, Sequence, Union

from opengams.errors import SolverError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
    VarType,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.relaxation import Box, Form, Infeasible, Line, Row, tighten

INF = math.inf
CORRECTIONS = 20  # of multipliers, each of which may bring up another column, or a cut that does not fit
GAP_TOL = 1e-6  # what the multipliers may leave open, relative to the objective without its constant
ROUNDING = 1e-8, 1e-11  # of the terms that make up a slope; solvers stop at 1e-9 of scaled ones
NEAR = 1e4  # within this distance the tolerances of a solver, at most 1e-9, do no harm
PROOF_SECONDS = 20.0  # shortcut: enough for dense cores of 2000 rows; modular elimination would allow larger ones

Cut = tuple[EqSense, Line]


def _has_valid_sign(sense: EqSense, weight: Union[float, Fraction]) -> bool:
    """Whether weight*cut is not positive where the cut holds."""
    return sense == EqSense.EQ or (weight > 0) == (sense == EqSense.LE)


def _solve_exactly(
    rows: Sequence[tuple[Mapping[int, Fraction], Fraction]], deadline: float = INF, first: bool = True
) -> Optional[dict[int, Fraction]]:
    """A solution of sparse linear equations, given as coefficients and right side. Unknowns that are left out are 0.

    None if there is none or the time is up. It uses the first unknowns it can, or if not ``first`` those that keep the
    equations sparse, which is faster.
    """
    left = [dict(row) for row, _ in rows]
    values = [value for _, value in rows]
    users: dict[int, set[int]] = {}
    for n, row in enumerate(left):
        for k in row:
            users.setdefault(k, set()).add(n)
    heap = [(len(row), n) for n, row in enumerate(left)]
    heapq.heapify(heap)
    done: set[int] = set()
    solved: list[tuple[int, dict[int, Fraction], Fraction]] = []
    while heap:
        size, n = heapq.heappop(heap)
        row = left[n]
        if n in done or size != len(row):
            continue  # a newer entry has the size it has now
        if time.perf_counter() >= deadline:
            return None
        done.add(n)
        if not row:
            if values[n]:
                return None
            continue
        pivot = min(row) if first else min(row, key=lambda k: (len(users[k]), k))
        for k in row:
            users[k].discard(n)
        scale = row.pop(pivot)
        row = {k: a / scale for k, a in row.items()}
        value = values[n] / scale
        solved.append((pivot, row, value))
        for other in list(users[pivot]):
            target = left[other]
            factor = target.pop(pivot)
            users[pivot].discard(other)
            values[other] -= factor * value
            for k, a in row.items():
                if total := target.get(k, 0) - factor * a:
                    target[k] = total
                    users[k].add(other)
                else:
                    del target[k]
                    users[k].discard(other)
            heapq.heappush(heap, (len(target), other))
    solution: dict[int, Fraction] = {}
    for pivot, row, value in reversed(solved):
        solution[pivot] = value - sum(a * solution[k] for k, a in row.items() if k in solution)
    return solution


def valid_weights(cuts: Sequence[Cut], duals: Sequence[float], sign: float) -> dict[int, Fraction]:
    """The multipliers that the duals of an LP solver stand for, without those of the wrong sign."""
    factors = ((n, sense, -sign * dual) for n, ((sense, _), dual) in enumerate(zip(cuts, duals)))
    return {n: Fraction(f) for n, sense, f in factors if math.isfinite(f) and f and _has_valid_sign(sense, f)}


def slopes_of(cuts: Sequence[Cut], weights: Mapping[int, Fraction], goal: int, sign: float) -> dict[int, Fraction]:
    """The coefficients of sign*x[goal] + sum(weight*cut)."""
    slopes = {goal: Fraction(sign)}
    for n, weight in weights.items():
        for col, c in cuts[n][1][1].items():
            slopes[col] = slopes.get(col, 0) + weight * c
    return {col: slope for col, slope in slopes.items() if slope}


def corrected(
    cuts: Sequence[Cut], weights: Mapping[int, Fraction], low: Sequence[float], high: Sequence[float], goal: int, sign: float,
    deadline: float = INF, level: Iterable[int] = (), usable: Optional[Iterable[int]] = None,
) -> Optional[tuple[dict[int, Fraction], dict[int, Fraction]]]:
    """Multipliers next to the given ones without a slope towards an infinite bound, and their slopes; None if none are found.

    ``level`` are columns whose slope has to be 0 anyway, and ``usable`` the only cuts whose multipliers may change.
    """
    weights = dict(weights)
    level = set(level)
    first, usable = usable is None, set(range(len(cuts)) if usable is None else usable)
    users: dict[int, list[int]] = {}
    for _ in range(CORRECTIONS):
        slopes = slopes_of(cuts, weights, goal, sign)
        endless = {col for col, slope in slopes.items() if math.isinf(low[col] if slope > 0 else high[col])}
        if not endless and not level & slopes.keys():
            return weights, slopes
        level |= endless
        if not users:
            for n, (_, (_, line)) in enumerate(cuts):
                for col in line:
                    users.setdefault(col, []).append(n)
        # Equations first, whose multipliers may have any sign, then the largest multipliers
        order = sorted(usable, key=lambda n: (cuts[n][0] != EqSense.EQ, -abs(weights.get(n, 0)), n))
        place = {n: k for k, n in enumerate(order)}
        change = _solve_exactly([({place[n]: cuts[n][1][1][col] for n in users.get(col, ()) if n in place and cuts[n][1][1][col]},
                                  -slopes.get(col, Fraction(0))) for col in sorted(level)], deadline, first)
        if change is None:
            return None
        for k, step in change.items():
            n = order[k]
            weight = weights.pop(n, Fraction(0)) + step
            if weight and _has_valid_sign(cuts[n][0], weight):
                weights[n] = weight
            elif weight:
                usable.discard(n)
    return None


def dual_bound(
    cuts: Sequence[Cut], duals: Sequence[float], low: Sequence[float], high: Sequence[float], goal: int, sign: float,
    deadline: float = INF,
) -> float:
    """The least value of sign*x[goal] + sum(multiplier*cut) in the box. No feasible point can be below it.

    A slope towards an infinite bound has no least value, however small it is. The multipliers of the LP solver
    are rounded, so they are corrected first, in rational numbers, such that these slopes vanish if they can.
    """
    found = corrected(cuts, valid_weights(cuts, duals, sign), low, high, goal, sign, deadline)
    if found is None:
        return -INF
    weights, slopes = found
    const = sum((weight * cuts[n][1][0] for n, weight in weights.items()), Fraction(0))
    const += sum(slope * Fraction(low[col] if slope > 0 else high[col]) for col, slope in slopes.items())
    try:
        bound = float(const)
    except OverflowError:
        return -INF
    return bound if Fraction(bound) <= const else math.nextafter(bound, -INF)


def linear_problem(
    cuts: Sequence[Cut], low: Sequence[float], high: Sequence[float], goal: int, sign: float
) -> Optional[OptimizationProblem]:
    """The LP of the cuts. None if a coefficient is too large for a float."""
    try:
        equations = [EquationIR(n, "cut", (str(n),), sense, {col: float(c) for col, c in line.items() if float(c)}, -float(const))
                     for n, (sense, (const, line)) in enumerate(cuts)]
    except OverflowError:
        return None
    return OptimizationProblem(
        "bound", ProblemType.LP, ObjSense.MIN if sign > 0 else ObjSense.MAX, "z", goal,
        [VariableIR(n, "x", (str(n),), lower=a, upper=b) for n, (a, b) in enumerate(zip(low, high))], equations)


def with_slack(cuts: Sequence[Cut], goal: int) -> list[Cut]:
    """The cuts with a new column ``goal``, not negative, that says how far they are violated."""
    relaxed: list[Cut] = []
    for sense, (const, line) in cuts:
        slack = min(Fraction(1), max(map(abs, line.values()), default=Fraction(1))) or Fraction(1)
        if sense != EqSense.GE:
            relaxed.append((EqSense.LE, (const, {**line, goal: -slack})))
        if sense != EqSense.LE:
            relaxed.append((EqSense.GE, (const, {**line, goal: slack})))
    return relaxed


class _Claim:
    """What a solver says about a linear problem, and what can be proven of it."""

    def __init__(self, problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]) -> None:
        self.problem, self.result, self.solve = problem, result, solve
        reslim = float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        self.deadline = time.perf_counter() + min(PROOF_SECONDS, max(1.0, reslim - result.solve_time))
        self.goal, self.sign = problem.objective_col, 1.0 if problem.sense == ObjSense.MIN else -1.0
        is_mip = problem.problem_type == ProblemType.MIP
        self.integers = frozenset(v.col for v in problem.variables if is_mip and v.var_type in (VarType.BINARY, VarType.INTEGER))
        unit = [(0.0, 1.0) if v.var_type == VarType.BINARY else (-INF, INF) for v in problem.variables]
        self.low = [max(v.lower, low) for v, (low, _) in zip(problem.variables, unit)]
        self.high = [min(v.upper, high) for v, (_, high) in zip(problem.variables, unit)]
        self.used = [eq for eq in problem.equations if eq.sense != EqSense.FREE]
        self.cuts: list[Cut] = [
            (eq.sense, (-Fraction(eq.rhs), {col: Fraction(c) for col, c in eq.linear_coeffs.items() if c})) for eq in self.used]

    def narrowed(self, below: Optional[float] = None) -> Box:
        """What single rows leave of the bounds, for points whose objective is not worse than ``below``."""
        box = Box(self.low, self.high, self.integers)
        if below is not None:
            box.restrict(self.goal, (-INF, below) if self.sign > 0 else (below, INF))
        rows = [Row(eq, Form(const, line)) for eq, (_, (const, line)) in zip(self.used, self.cuts)]
        tighten(rows, box, 5, lambda: time.perf_counter() >= self.deadline)
        return box

    def tolerance(self) -> float:
        """The size of the objective does not include a constant in its defining row."""
        value = self.result.primal[self.goal]
        rows = [eq for eq in self.used if eq.linear_coeffs.get(self.goal)]
        if len(rows) == 1 and rows[0].sense == EqSense.EQ:
            value -= rows[0].rhs / rows[0].linear_coeffs[self.goal]
        return GAP_TOL * max(1.0, abs(value))

    def gaps(self, weights: Mapping[int, Fraction], slopes: Mapping[int, Fraction], box: Box) -> dict[int, float]:
        """How much each column, and all rows together (as column -1), might still improve the objective."""
        x = [Fraction(value) for value in self.result.primal]
        found = {}
        for col, slope in slopes.items():
            end = box.low[col] if slope > 0 else box.high[col]
            found[col] = INF if math.isinf(end) else max(0.0, float(slope * (x[col] - Fraction(end))))
        slack = Fraction(0)
        for n, weight in weights.items():
            sense, (const, line) = self.cuts[n]
            if sense != EqSense.EQ:  # what an equation is off by is not optimality
                slack += max(Fraction(0), -weight * (const + sum(c * x[col] for col, c in line.items())))
        found[-1] = float(slack)
        return found

    def is_optimal(self) -> bool:
        """Whether the duals show that no feasible point is better than the solution of an LP."""
        primal, duals = self.result.primal, self.result.duals
        if len(primal) != len(self.low) or len(duals) != self.problem.num_eqs or not all(map(math.isfinite, primal)):
            return False
        tolerance = self.tolerance()
        weights = valid_weights(self.cuts, [duals[eq.row] for eq in self.used], self.sign)
        slopes = slopes_of(self.cuts, weights, self.goal, self.sign)
        box = Box(self.low, self.high)
        if sum(self.gaps(weights, slopes, box).values()) <= tolerance:
            return True
        if self.can_correct(weights, box, self.low, self.high, tolerance):
            return True
        try:
            box = self.narrowed(self.sign * (self.sign * primal[self.goal] + tolerance))
        except Infeasible:
            return True  # nothing is better
        gaps = self.gaps(weights, slopes, box)
        if sum(gaps.values()) <= tolerance:
            return True
        # Also the slope towards a bound that is far away has to vanish
        low, high = list(box.low), list(box.high)
        for col, gap in gaps.items():
            if col >= 0 and gap > tolerance / len(gaps):
                low[col], high[col] = (-INF, high[col]) if slopes[col] > 0 else (low[col], INF)
        return self.can_correct(weights, box, low, high, tolerance)

    def can_correct(
        self, weights: Mapping[int, Fraction], box: Box, low: Sequence[float], high: Sequence[float], tolerance: float
    ) -> bool:
        """Whether there are multipliers next to the given ones that leave nothing open within the box."""
        size = {col: 0.0 for _, (_, line) in self.cuts for col in line}  # the largest term in the slope of each column
        size[self.goal] = 1.0
        for n, weight in weights.items():
            for col, c in self.cuts[n][1][1].items():
                size[col] = max(size[col], abs(float(weight * c)))
        # What is 0 but for rounding is 0 at the vertex that the solver found. That determines the multipliers
        for rounding in ROUNDING:
            zero = {n for n, weight in weights.items() if self.cuts[n][0] != EqSense.EQ
                    and all(abs(float(weight * c)) <= rounding * size[col] for col, c in self.cuts[n][1][1].items())}
            kept = {n: weight for n, weight in weights.items() if n not in zero}
            slopes = slopes_of(self.cuts, kept, self.goal, self.sign)
            level = [col for col, largest in size.items() if abs(slopes.get(col, 0)) <= rounding * largest]
            usable = [n for n, (sense, _) in enumerate(self.cuts) if n in kept or sense == EqSense.EQ]
            if self.is_closed(corrected(self.cuts, kept, low, high, self.goal, self.sign, self.deadline, level, usable), box, tolerance):
                return True
        # Any row may have to help
        return self.is_closed(corrected(self.cuts, weights, low, high, self.goal, self.sign, self.deadline), box, tolerance)

    def is_closed(self, found: Optional[tuple[dict[int, Fraction], dict[int, Fraction]]], box: Box, tolerance: float) -> bool:
        return found is not None and sum(self.gaps(*found, box).values()) <= tolerance

    def is_near(self, box: Box) -> bool:
        return all(max(-low, high) <= NEAR for low, high in zip(box.low, box.high))

    def relaxed(self, fixed: Mapping[int, float]) -> OptimizationProblem:
        """The problem without integrality, and with some variables fixed."""
        return replace(self.problem, problem_type=ProblemType.LP, variables=[
            replace(v, var_type=VarType.FREE, lower=fixed.get(v.col, low), upper=fixed.get(v.col, high))
            for v, low, high in zip(self.problem.variables, self.low, self.high)])

    def lp_is_optimal(self, fixed: Mapping[int, float]) -> Optional[float]:
        """The proven optimum of the LP, to be minimized."""
        lp = self.relaxed(fixed)
        result = self.solve(lp)
        if result.model_status == ModelStatus.OPTIMAL and _Claim(lp, result, self.solve).is_optimal():
            return self.sign * result.primal[self.goal]
        return None

    def is_mip_optimal(self) -> bool:
        """Whether the solution of a MIP is the best one for its integers, and other integers do not lead to infinity.

        That the search missed no other integers is not proven.
        """
        primal = self.result.primal
        if len(primal) != len(self.low) or not all(map(math.isfinite, primal)):
            return False
        value = self.sign * primal[self.goal] + self.tolerance()
        try:
            box = self.narrowed(self.sign * value)
        except Infeasible:
            return True
        if self.is_near(box):
            return True
        best = self.lp_is_optimal({col: float(round(primal[col])) for col in self.integers})
        if best is None or best < value - 2.0 * self.tolerance():
            return False
        # Integers within bounds add no direction to infinity
        bounded = all(math.isfinite(box.low[col]) and math.isfinite(box.high[col]) for col in self.integers)
        return bounded or self.lp_is_optimal({}) is not None

    def is_infeasible(self) -> bool:
        if any(low > high for low, high in zip(self.low, self.high)):
            return True
        goal = len(self.low)
        if self.result.duals:  # the simplex method says which rows contradict each other
            duals = [self.result.duals[eq.row] for eq in self.used]
            if dual_bound(self.cuts, duals, [*self.low, 0.0], [*self.high, 0.0], goal, 1.0, self.deadline) > 0.0:
                return True
        try:
            box = self.narrowed()
        except Infeasible:
            return True
        from opengams.solvers.mip import BranchAndBoundMIPSolver

        is_small = max(self.problem.num_vars, self.problem.num_eqs) <= 250
        if self.integers and self.is_near(box):
            # shortcut: the search is trusted there, unless the built-in one finds a solution at once; a proof would take as long
            brief = replace(self.problem, options={**self.problem.options, "reslim": 1.0})
            return not (is_small and BranchAndBoundMIPSolver().solve(brief).has_feasible_solution)
        cuts = with_slack(self.cuts, goal)
        low, high = [*self.low, 0.0], [*self.high, INF]
        lp = linear_problem(cuts, low, high, goal, 1.0)
        if lp is not None:
            lp.options = self.problem.options
            result = self.solve(lp)
            if len(result.duals) == len(cuts) and dual_bound(cuts, result.duals, low, high, goal, 1.0, self.deadline) > 0.0:
                return True
        return bool(self.integers) and is_small and BranchAndBoundMIPSolver().solve(self.problem).model_status == ModelStatus.INTEGER_INFEASIBLE


def is_unproven(result: SolveResult) -> bool:
    return result.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL and result.solve_status == SolveStatus.TERMINATED_BY_SOLVER


def confirm(
    problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]
) -> SolveResult:
    """Take back "optimal" or "infeasible" if it cannot be proven. ``solve`` solves the LPs that this may need."""
    status = result.model_status
    if status not in (ModelStatus.OPTIMAL, ModelStatus.INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE):
        return result
    claim = _Claim(problem, result, solve)
    try:
        if status != ModelStatus.OPTIMAL:
            proven = claim.is_infeasible()
        else:
            proven = claim.is_mip_optimal() if claim.integers else claim.is_optimal()
    except (ArithmeticError, SolverError):  # numbers beyond floats, or a backend that refuses an LP
        proven = False
    if status != ModelStatus.OPTIMAL:
        result.duals = []  # a proof, but no marginals
    if not proven:
        result.solve_status, result.model_status = SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += (
            f"; the solver calls this {'optimal' if status == ModelStatus.OPTIMAL else 'infeasible'}, but only within its "
            "tolerances: far out there may be better or feasible points. Give the variables bounds")
    return result


class LinearSolver(SolverBackend):
    """A backend for LP and perhaps MIP that proves what ``_solve`` claims, unless its caller does that itself."""

    def __init__(self, prove: bool = True) -> None:
        self.prove = prove

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        result = self._solve(problem)
        return confirm(problem, result, self._solve) if self.prove else result

    @abstractmethod
    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        """Solve with the tolerances of the solver."""
