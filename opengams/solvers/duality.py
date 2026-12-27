"""Checks in rational arithmetic of what LP and MIP solvers claim, for all linear backends.

Solvers work with tolerances. That is harmless as long as the variables are bounded, but ``1000*x - 1000.0000000001*y``
with ``x = y`` falls without end, if only by 1e-10 for each unit, and the first point where it is below -1 is far out. So
"optimal" and "infeasible" need multipliers of the rows that leave no slope towards an infinite bound. The solver
proposes them, and they are corrected in rational numbers, since rounding alone leaves slopes, too. "Unbounded" needs a
feasible point and a direction that improves the objective and violates nothing, however far one goes.

The points of solvers are rounded, too. ``_Claim.snapped`` finds the exact point that is meant, which satisfies all rows
and bounds without any tolerance.

That proves what is said about an LP, and with it every node of the built-in branch and bound. The search of an external
MIP solver leaves no such proof. Its results are compared with what bounds, LP relaxations and, for small models, the
built-in search say; see ``_Claim.mip_status`` for when they are trusted.
"""

from __future__ import annotations

import heapq
import math
import time
from abc import abstractmethod
from dataclasses import replace
from fractions import Fraction
from typing import Callable, Container, Iterable, Iterator, Mapping, Optional, Sequence, Union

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
from opengams.solvers.relaxation import Box, Form, Infeasible, Line, Row, form_of, tighten

INF = math.inf
CORRECTIONS = 20  # of multipliers, each of which may bring up another column, or a cut that does not fit
GAP_TOL = 1e-6  # the most that may be left open, relative to the objective without its constant; optCa and optCr may ask for less
ROUNDING = 1e-8, 1e-11  # of the terms that make up a slope; solvers stop at 1e-9 of scaled ones
REACH = 1e5  # from about 1e6 on, HiGHS cuts off optima; see integer_reach
NEAR = 1e4  # within this distance the tolerances of a solver, at most 1e-9, do no harm
PROOF_SECONDS = 20.0  # shortcut: enough for dense cores of 2000 rows; modular elimination would allow larger ones

BRIEF = 1.0  # seconds that they get for it

Cut = tuple[EqSense, Line]


def is_small(problem: OptimizationProblem) -> bool:
    """Whether the built-in solvers can check others."""
    return problem.num_vars <= 250 and (problem.num_eqs <= 250 or (problem.num_vars <= 50 and problem.num_eqs <= 1000))


def as_written(value: float) -> Fraction:
    """The shortest decimal number that is read as this float: 0.1, not 0.1000000000000000055."""
    return Fraction(repr(float(value)))


def written_row(eq: EquationIR) -> Line:
    """Constant and coefficients of lhs - rhs of a linear row, computed without rounding from the numbers in the model.

    0.1*x + 0.2*x - 0.3*x is 0, although floats leave 5.6e-17*x. Where the expression has no rational value, such as
    sqrt(2)*x, its floats are taken.
    """
    known: Optional[Line] = vars(eq).get("_written")  # no field, so that a changed copy of the row does not inherit it
    if known is not None:
        return known
    node = eq.exact() if eq.exact is not None else None
    try:
        form = form_of(node, {}, as_written) if node is not None else None
    except (ArithmeticError, ValueError):
        form = None
    if form is None or not form.is_affine:
        return -as_written(eq.rhs), {col: as_written(c) for col, c in eq.linear_coeffs.items() if c}
    line = form.const, form.lin
    vars(eq)["_written"] = line
    return line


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
    deadline: float = INF, level: Iterable[int] = (), usable: Optional[Iterable[int]] = None, first: bool = True,
) -> Optional[tuple[dict[int, Fraction], dict[int, Fraction]]]:
    """Multipliers next to the given ones without a slope towards an infinite bound, and their slopes; None if none are found.

    ``level`` are columns whose slope has to be 0 anyway, and ``usable`` the only cuts whose multipliers may change.
    ``first`` prefers equations and large multipliers, else those are used that keep the elimination sparse.
    """
    weights = dict(weights)
    level = set(level)
    usable = set(range(len(cuts)) if usable is None else usable)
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


def candidates(
    cuts: Sequence[Cut], weights: Mapping[int, Fraction], low: Sequence[float], high: Sequence[float], goal: int, sign: float, deadline: float,
    loose: Container[int] = (), fixed: Container[int] = (),
) -> Iterator[tuple[dict[int, Fraction], dict[int, Fraction]]]:
    """Results of ``corrected`` for the multipliers that a solver found at a vertex, the most likely one first.

    ``loose`` are columns whose slope need not be 0, although it is but for rounding. The multipliers of the ``fixed``
    cuts do not change.
    """
    size = {col: 0.0 for _, (_, line) in cuts for col in line}  # the largest term in the slope of each column
    size[goal] = 1.0
    for n, weight in weights.items():
        for col, c in cuts[n][1][1].items():
            size[col] = max(size[col], abs(float(weight * c)))
    # What is 0 but for rounding is 0 at the vertex. That determines the multipliers
    for rounding in ROUNDING:
        zero = {n for n, weight in weights.items() if cuts[n][0] != EqSense.EQ
                and all(abs(float(weight * c)) <= rounding * size[col] for col, c in cuts[n][1][1].items())}
        kept = {n: weight for n, weight in weights.items() if n not in zero}
        slopes = slopes_of(cuts, kept, goal, sign)
        level = [col for col, largest in size.items() if col not in loose and abs(slopes.get(col, 0)) <= rounding * largest]
        usable = [n for n, (sense, _) in enumerate(cuts) if n not in fixed and (n in kept or sense == EqSense.EQ)]
        if (found := corrected(cuts, kept, low, high, goal, sign, deadline, level, usable, first=False)) is not None:
            yield found
    # Any cut may have to help
    usable = [n for n in range(len(cuts)) if n not in fixed]
    if (found := corrected(cuts, weights, low, high, goal, sign, deadline, usable=usable)) is not None:
        yield found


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


def integer_reach(problem: OptimizationProblem) -> float:
    """The largest number in a row, counted in steps of its integers.

    Rows give bounds to the integers, and rounding makes 5.000000002 of 5 where the numbers are around 1e7. A solver
    whose tolerance is 1e-9 then takes 6 for the least integer. A constant in the row of the objective only shifts it.
    """
    integers = {v.col for v in problem.variables if v.var_type in (VarType.BINARY, VarType.INTEGER)}
    largest = 0.0
    for eq in problem.equations:
        step = min((abs(c) for col, c in eq.linear_coeffs.items() if c and col in integers), default=0.0)
        if step and eq.sense != EqSense.FREE:
            numbers = [0.0 if problem.objective_col in eq.linear_coeffs else abs(eq.rhs)]
            for col, c in eq.linear_coeffs.items():
                v = problem.variables[col]
                numbers += [abs(c * end) for end in (v.lower, v.upper) if c and math.isfinite(end)]
            largest = max(largest, max(numbers) / step)
    return largest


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
        self.cuts: list[Cut] = [(eq.sense, written_row(eq)) for eq in self.used]
        self.optca = float(problem.options.get("optca", 1e-9))  # type: ignore[arg-type]
        self.optcr = float(problem.options.get("optcr", 1e-6))  # type: ignore[arg-type]
        self.is_strict = self.optca < 1e-9 or self.optcr < 1e-6  # smaller than the defaults
        self.is_small = is_small(problem)
        self.x: list[Fraction] = []  # the point that is judged
        self.is_snapped = False  # whether it is an exact one, and not that of the solver
        self.bound: Optional[Fraction] = None  # on the objective of a MIP, to be minimized, from its LP relaxation
        self.left: Union[float, Fraction] = INF  # how much better than that point another one may be

    def narrowed(self, below: Optional[float] = None) -> Box:
        """What single rows leave of the bounds, for points whose objective is not worse than ``below``."""
        box = Box(self.low, self.high, self.integers)
        if below is not None:
            box.restrict(self.goal, (-INF, below) if self.sign > 0 else (below, INF))
        rows = [Row(eq, Form(const, line)) for eq, (_, (const, line)) in zip(self.used, self.cuts)]
        tighten(rows, box, 5, lambda: time.perf_counter() >= self.deadline)
        return box

    def tolerance(self) -> float:
        """What optCa and optCr allow, but at most 1e-6 of the objective, not counting a constant in its defining row."""
        allowed = max(self.optca, self.optcr * abs(self.result.primal[self.goal]))
        return min(allowed, GAP_TOL * self.size())

    def size(self) -> float:
        """The size of the objective, at least 1, not counting a constant in its defining row."""
        value = self.result.primal[self.goal]
        rows = [eq for eq in self.used if eq.linear_coeffs.get(self.goal)]
        if len(rows) == 1 and rows[0].sense == EqSense.EQ:
            value -= rows[0].rhs / rows[0].linear_coeffs[self.goal]
        return max(1.0, abs(value))

    def transposed(self, low: Sequence[float], high: Sequence[float]) -> tuple[list[Cut], list[EqSense], list[Fraction]]:
        """The rows as cuts, one for each column, whose multipliers are the distances of the columns from the ends returned.

        A bound then only restricts the sign of a multiplier; a second one is a row. The last cut has the constants, as if
        they belonged to a column that is 1. A row is a slope, which must not go beyond the side that the row bounds.
        """
        ends = [as_written(a if math.isfinite(a) else b if math.isfinite(b) else 0.0) for a, b in zip(low, high)]
        columns: list[Cut] = [
            (EqSense.LE if math.isfinite(a) else EqSense.GE if math.isfinite(b) else EqSense.EQ, (Fraction(0), {})) for a, b in zip(low, high)]
        constants: dict[int, Fraction] = {}
        senses = [sense for sense, _ in self.cuts]
        for n, (_, (const, line)) in enumerate(self.cuts):
            constants[n] = const + sum(c * ends[col] for col, c in line.items())
            for col, c in line.items():
                if low[col] != high[col]:
                    columns[col][1][1][n] = c
        for col, (a, b) in enumerate(zip(low, high)):
            if math.isfinite(a) and math.isfinite(b) and a != b:
                columns[col][1][1][len(senses)] = Fraction(1)
                constants[len(senses)] = as_written(a) - as_written(b)
                senses.append(EqSense.LE)
        return [*columns, (EqSense.LE, (Fraction(0), constants))], senses, ends

    def multipliers(
        self, columns: Sequence[Cut], senses: Sequence[EqSense], steps: Mapping[int, Fraction], loose: Container[int] = ()
    ) -> Iterator[dict[int, Fraction]]:
        """Exact multipliers next to the given ones with which all rows hold."""
        low = [0.0 if sense == EqSense.GE else -INF for sense in senses] + [0.0]
        high = [0.0 if sense == EqSense.LE else INF for sense in senses] + [0.0]
        steps = {col: step for col, step in steps.items() if step and columns[col][1][1] and _has_valid_sign(columns[col][0], step)}
        return (found for found, _ in candidates(columns, steps, low, high, len(senses), 1.0, self.deadline, loose, {len(self.low)}))

    def snapped(self, point: Sequence[float], duals: Sequence[float] = ()) -> Optional[list[Fraction]]:
        """The exact point next to that of a solver, or None if none is found. Integers are only rounded.

        Rows without a marginal need not be binding: of two that are the same but for rounding, only one can be.
        """
        if len(point) != len(self.low) or not all(map(math.isfinite, point)):
            return None
        low, high = list(self.low), list(self.high)
        for col in self.integers:
            value = float(round(point[col]))
            if not low[col] <= value <= high[col]:
                return None
            low[col] = high[col] = value
        columns, senses, ends = self.transposed(low, high)
        one = len(low)
        loose = {n for n, eq in enumerate(self.used) if eq.sense != EqSense.EQ and duals and not duals[eq.row]}
        steps = {one: Fraction(1), **{col: Fraction(value) - ends[col] for col, value in enumerate(point)}}
        for found in self.multipliers(columns, senses, steps, loose):
            if found.get(one) == 1:  # else it was taken for 0 beside huge numbers
                return [end + found.get(col, 0) for col, end in enumerate(ends)]
        return None

    def gaps(self, weights: Mapping[int, Fraction], slopes: Mapping[int, Fraction], box: Box) -> dict[int, Union[float, Fraction]]:
        """How much each column, and all rows together (as column -1), might still improve the objective."""
        x, zero = self.x, Fraction(0)
        found: dict[int, Union[float, Fraction]] = {}
        for col, slope in slopes.items():
            end = box.low[col] if slope > 0 else box.high[col]
            found[col] = INF if math.isinf(end) else max(zero, slope * (x[col] - as_written(end)))
        # What an equation is off by is not optimality
        found[-1] = sum((max(zero, -weight * (self.cuts[n][1][0] + sum(c * x[col] for col, c in self.cuts[n][1][1].items())))
                         for n, weight in weights.items() if self.cuts[n][0] != EqSense.EQ), zero)
        return found

    def is_optimal(self) -> bool:
        """Whether the duals show that no feasible point is better than the solution of an LP."""
        primal, duals = self.result.primal, self.result.duals
        if len(primal) != len(self.low) or len(duals) != self.problem.num_eqs or not all(map(math.isfinite, primal)):
            return False
        # For a small gap only an exact point counts: one that is feasible within tolerances may seem better than any that is
        for self.is_snapped in (True,) if self.is_strict else (False, True):
            point = self.snapped(primal, duals) if self.is_snapped else [Fraction(value) for value in primal]
            if point is not None:
                self.x = point
                if self.is_best():
                    return True
        return False

    def is_best(self) -> bool:
        """Whether nothing is better than ``self.x``."""
        duals = self.result.duals
        tolerance = self.tolerance()
        weights = valid_weights(self.cuts, [duals[eq.row] for eq in self.used], self.sign)
        slopes = slopes_of(self.cuts, weights, self.goal, self.sign)
        box = Box(self.low, self.high)
        if self.is_closed(weights, slopes, box, tolerance):
            return True
        if self.can_correct(weights, box, self.low, self.high, tolerance):
            return True
        try:
            box = self.narrowed(self.sign * (self.sign * float(self.x[self.goal]) + tolerance))
        except Infeasible:
            self.left = tolerance  # nothing is better
            return True
        if self.is_closed(weights, slopes, box, tolerance):
            return True
        # Also the slope towards a bound that is far away has to vanish
        low, high = list(box.low), list(box.high)
        gaps = self.gaps(weights, slopes, box)
        for col, gap in gaps.items():
            if col >= 0 and gap > tolerance / len(gaps):
                low[col], high[col] = (-INF, high[col]) if slopes[col] > 0 else (low[col], INF)
        return self.can_correct(weights, box, low, high, tolerance)

    def can_correct(
        self, weights: Mapping[int, Fraction], box: Box, low: Sequence[float], high: Sequence[float], tolerance: float
    ) -> bool:
        """Whether there are multipliers next to the given ones that leave nothing open within the box."""
        return any(self.is_closed(*found, box, tolerance)
                   for found in candidates(self.cuts, weights, low, high, self.goal, self.sign, self.deadline))

    def is_closed(self, weights: Mapping[int, Fraction], slopes: Mapping[int, Fraction], box: Box, tolerance: float) -> bool:
        self.left = sum(self.gaps(weights, slopes, box).values())
        return self.left <= tolerance

    def is_near(self, box: Box) -> bool:
        return all(max(-low, high) <= NEAR for low, high in zip(box.low, box.high))

    def relaxed(self, fixed: Mapping[int, float]) -> OptimizationProblem:
        """The problem without integrality, and with some variables fixed."""
        return replace(self.problem, problem_type=ProblemType.LP, variables=[
            replace(v, var_type=VarType.FREE, lower=fixed.get(v.col, low), upper=fixed.get(v.col, high))
            for v, low, high in zip(self.problem.variables, self.low, self.high)])

    def lp_bound(self, fixed: Mapping[int, float]) -> Optional[Fraction]:
        """What the objective of the LP, to be minimized, is proven to be at least."""
        lp = self.relaxed(fixed)
        result = self.solve(lp)
        claim = _Claim(lp, result, self.solve)
        if result.model_status == ModelStatus.OPTIMAL and claim.is_optimal():
            return int(self.sign) * claim.x[self.goal] - Fraction(claim.left)
        return None

    def built_in(self, seconds: float) -> SolveResult:
        from opengams.solvers.mip import BranchAndBoundMIPSolver

        return BranchAndBoundMIPSolver().solve(replace(self.problem, options={**self.problem.options, "reslim": seconds}))

    def mip_status(self) -> ModelStatus:
        """What can be said of a MIP solution that an external solver calls optimal.

        It is proven if the LP relaxation or the built-in search give the same value. Else it depends on the gap that was
        asked for. If optCa or optCr is smaller than the default, the solution is only called feasible. If not, the solver
        is trusted where all variables stay near 0, and elsewhere if nothing is better for the same integers and no
        direction leads to infinity. Values are compared at exact points, so that rounding neither hides nor makes a gap.

        The rows may keep the variables near 0 although large numbers occur, with which HiGHS has cut off optima. Then
        small models are searched, too, before the solver is trusted.
        """
        primal = self.result.primal
        if len(primal) != len(self.low) or not all(map(math.isfinite, primal)):
            return ModelStatus.INTERMEDIATE_NONOPTIMAL
        value = Fraction(self.sign * primal[self.goal])
        if self.is_strict:
            value, self.x, self.is_snapped = self.value_at(primal)
            if not self.is_snapped:
                return ModelStatus.INTERMEDIATE_NONOPTIMAL  # its objective is not one that an exact point has
        tolerance = self.tolerance()
        try:
            box = self.narrowed(self.sign * (float(value) + tolerance))
        except Infeasible:
            return ModelStatus.OPTIMAL  # nothing is better
        near = not self.is_strict and self.is_near(box)
        if not self.is_strict:
            if near and not (self.is_small and integer_reach(self.problem) > REACH):
                return ModelStatus.OPTIMAL
            value, self.x, self.is_snapped = self.value_at(primal)
        bound = self.bound = self.lp_bound({})
        if bound is not None and value - bound <= tolerance:
            return ModelStatus.OPTIMAL
        if self.is_small:
            other = self.built_in(BRIEF)
            if other.model_status == ModelStatus.UNBOUNDED or (
                    other.has_feasible_solution and self.value_at(other.primal)[0] < value - Fraction(tolerance)):
                return ModelStatus.INTERMEDIATE_NONOPTIMAL
            if other.model_status == ModelStatus.OPTIMAL:
                return ModelStatus.OPTIMAL
        if self.is_strict:
            return ModelStatus.INTEGER_SOLUTION
        if near:
            return ModelStatus.OPTIMAL
        best = self.lp_bound({col: float(round(primal[col])) for col in self.integers})
        # Integers within bounds add no direction to infinity
        bounded = bound is not None or all(math.isfinite(box.low[col]) and math.isfinite(box.high[col]) for col in self.integers)
        if best is None or best < value - 2 * Fraction(tolerance) or not bounded:
            return ModelStatus.INTERMEDIATE_NONOPTIMAL
        return ModelStatus.OPTIMAL

    def value_at(self, point: Sequence[float]) -> tuple[Fraction, list[Fraction], bool]:
        """The objective, to be minimized, at the exact point if there is one, that point, and whether there is."""
        snapped = self.snapped(point)
        x = [Fraction(value) for value in point] if snapped is None else snapped
        return int(self.sign) * x[self.goal], x, snapped is not None

    def is_unbounded(self) -> bool:
        """Whether there is a feasible point, and a direction from it that improves the objective without end."""
        size, none = len(self.low), VariableIR(len(self.low), "none", (), lower=0.0, upper=0.0)
        point = self.solve(replace(
            self.problem, objective_var="none", objective_col=size, variables=[*self.problem.variables, none])).primal
        if self.snapped(point[:size]) is None:
            return False
        rows = [(sense, (Fraction(0), line)) for sense, (_, line) in self.cuts]
        lp = linear_problem(rows, [-1.0 if math.isinf(low) else 0.0 for low in self.low],
                            [1.0 if math.isinf(high) else 0.0 for high in self.high], self.goal, self.sign)
        if lp is None:
            return False
        lp.options = self.problem.options
        found = self.solve(lp).primal
        if len(found) != size or not all(map(math.isfinite, found)):
            return False
        columns, senses, _ = self.transposed(self.low, self.high)
        return any(self.sign * ray.get(self.goal, Fraction(0)) < 0  # without the constants, only directions are left
                   for ray in self.multipliers(columns[:-1], senses, {col: Fraction(step) for col, step in enumerate(found)}))

    def apply(self) -> None:
        """Return the exact point that was judged, as far as floats can represent it."""
        primal = [float(value) for value in self.x]
        for eq, (_, (const, line)) in zip(self.used, self.cuts):
            if self.result.equation_levels:
                self.result.equation_levels[eq.row] = float(const + as_written(eq.rhs) + sum(c * self.x[col] for col, c in line.items()))
        self.result.primal, self.result.objective_value = primal, primal[self.goal]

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
        if self.integers and self.is_near(box):
            # shortcut: the search is trusted there, unless the built-in one finds a solution at once; a proof would take as long
            return not (self.is_small and self.built_in(BRIEF).has_feasible_solution)
        cuts = with_slack(self.cuts, goal)
        low, high = [*self.low, 0.0], [*self.high, INF]
        lp = linear_problem(cuts, low, high, goal, 1.0)
        if lp is not None:
            lp.options = self.problem.options
            result = self.solve(lp)
            if len(result.duals) == len(cuts) and dual_bound(cuts, result.duals, low, high, goal, 1.0, self.deadline) > 0.0:
                return True
        return bool(self.integers) and self.is_small and (
            self.built_in(max(0.0, self.deadline - time.perf_counter())).model_status == ModelStatus.INTEGER_INFEASIBLE)


def round_integers(
    problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]
) -> bool:
    """Round the integers of a MIP solution, which may be off by a tolerance, and solve for the other variables again.

    With ``x =l= 1e7*y``, y = 1e-6 opens a facility for nothing, and y = 1e-10 one for 1e-3. False if the rounded integers are infeasible, which
    leaves no solution, or worse than the solver claims, which leaves a feasible one that need not be optimal.
    """
    claim, primal, goal = _Claim(problem, result, solve), result.primal, problem.objective_col
    fixed = {col: float(round(primal[col])) for col in claim.integers}
    rounded = [fixed.get(col, value) for col, value in enumerate(primal)]
    if all(abs(primal[col] - value) <= 1e-9 for col, value in fixed.items()) and all(
            _holds(eq, primal, 1e-9) and _holds(eq, rounded, 1e-6) for eq in claim.used):
        return True
    point: list[float] = []
    if all(claim.low[col] <= value <= claim.high[col] for col, value in fixed.items()):
        rest = solve(claim.relaxed(fixed))
        if rest.model_status == ModelStatus.OPTIMAL and len(rest.primal) == len(primal):
            point = [fixed.get(col, value) for col, value in enumerate(rest.primal)]
    is_as_good = bool(point) and claim.sign * (point[goal] - primal[goal]) <= GAP_TOL * claim.size()
    result.primal, result.objective_value = point, point[goal] if point else None
    result.equation_levels = [sum(c * point[col] for col, c in eq.linear_coeffs.items()) for eq in problem.equations] if point else []
    if not is_as_good:
        result.mip_gap = result.best_bound = None
        if result.solve_status == SolveStatus.NORMAL_COMPLETION:
            result.solve_status, result.model_status = SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL
        elif not point:
            result.model_status = ModelStatus.NO_SOLUTION
        result.message += "; its integers are only integral within its tolerance, and rounded they are " + (
            "not as good" if point else "infeasible")
    return is_as_good


def within_reach(
    problem: OptimizationProblem, result: Optional[SolveResult], solve: Callable[[OptimizationProblem], SolveResult]
) -> OptimizationProblem:
    """The problem without the parts of its bounds that the rows, and the solution if there is one, rule out.

    The bounds are twice as far as necessary, so that none of the new ones has a marginal.
    """
    nothing = SolveResult("", SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION, None, [])
    claim, below = _Claim(problem, result or nothing, solve), None
    if result is not None and result.primal:
        below = result.primal[claim.goal] + claim.sign * GAP_TOL * claim.size()
    try:
        box = claim.narrowed(below)
    except Infeasible:
        return replace(problem, options=dict(problem.options))
    return replace(problem, options=dict(problem.options), variables=[
        replace(v, lower=max(low, a - abs(a) - 1.0) if math.isfinite(a := float(box.low[v.col])) else low,
                upper=min(high, b + abs(b) + 1.0) if math.isfinite(b := float(box.high[v.col])) else high)
        for v, low, high in zip(problem.variables, claim.low, claim.high)])


def _holds(eq: EquationIR, x: Sequence[float], tolerance: float) -> bool:
    """Whether a linear row holds within a tolerance, relative to its largest number."""
    terms = [c * x[col] for col, c in eq.linear_coeffs.items()]
    residual, allowed = sum(terms) - eq.rhs, tolerance * max(1.0, abs(eq.rhs), *map(abs, terms))
    return (eq.sense == EqSense.GE or residual <= allowed) and (eq.sense == EqSense.LE or residual >= -allowed)


def is_unproven(result: SolveResult) -> bool:
    return result.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL and result.solve_status == SolveStatus.TERMINATED_BY_SOLVER


def confirm(
    problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]
) -> SolveResult:
    """Take back what a solver claims if it cannot be proven. ``solve`` solves the LPs that this may need."""
    claims = {ModelStatus.OPTIMAL: "optimal", ModelStatus.UNBOUNDED: "unbounded",
              ModelStatus.INFEASIBLE: "infeasible", ModelStatus.INTEGER_INFEASIBLE: "infeasible"}
    status = result.model_status
    if status not in claims:
        return result
    claim = _Claim(problem, result, solve)
    try:
        if status == ModelStatus.OPTIMAL and claim.integers:
            result.model_status = claim.mip_status()
        elif not (claim.is_optimal() if status == ModelStatus.OPTIMAL else
                  claim.is_unbounded() if status == ModelStatus.UNBOUNDED else claim.is_infeasible()):
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        if result.model_status in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION) and claim.is_snapped:
            claim.apply()
    except (ArithmeticError, SolverError):  # numbers beyond floats, or a backend that refuses an LP
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
    if status != ModelStatus.OPTIMAL:
        result.duals = []  # a proof, but no marginals
    if result.model_status != status:
        result.mip_gap = result.best_bound = None  # of the solver, which are not proven either
    if result.model_status == ModelStatus.INTEGER_SOLUTION and claim.bound is not None and result.objective_value is not None:
        result.best_bound = claim.sign * float(claim.bound)
        result.mip_gap = abs(result.objective_value - result.best_bound) / max(1.0, abs(result.objective_value))
    if result.model_status == ModelStatus.INTERMEDIATE_NONOPTIMAL:
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.message += (
            f"; the solver calls this {claims[status]}, but only within its tolerances, and rational arithmetic does not confirm "
            "it. Give the variables bounds")
    elif result.model_status != status:
        result.message += "; the solver calls this optimal, but that the gap is as small as optCa and optCr ask for is not proven"
    return result


class LinearSolver(SolverBackend):
    """A backend for LP and perhaps MIP that checks what ``_solve`` claims, unless its caller does that itself."""

    def __init__(self, prove: bool = True) -> None:
        self.prove = prove

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        deadline = time.perf_counter() + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        is_mip = self.prove and problem.problem_type == ProblemType.MIP
        is_far = is_mip and integer_reach(problem) > REACH and self.integer_tolerance(problem) > 1e-9
        closer = within_reach(problem, None, self._solve) if is_far else problem
        if is_far and self.integer_tolerance(closer) > 1e-9:
            closer = problem
        result = self._solve(closer)
        if is_mip and result.primal and self.integer_tolerance(problem) > 1e-9:
            is_rounded = round_integers(closer, result, self._solve)
            if not is_rounded or self.integer_tolerance(closer) > 1e-9 and is_far:
                result = self._solve_again(problem, closer, result, is_rounded, deadline)
        return confirm(problem, result, self._solve) if self.prove else result

    def _solve_again(
        self, problem: OptimizationProblem, last: OptimizationProblem, result: SolveResult, is_rounded: bool, deadline: float
    ) -> SolveResult:
        """Solve a MIP within the bounds that a known solution leaves, where numbers are small enough for the solver.

        If they still are not, a careful attempt, which may miss the best solution, looks for a better one first.
        ``last`` is what the solver has seen, and ``is_rounded`` tells whether its integers were integral.
        """
        sign, goal, safe = 1.0 if problem.sense == ObjSense.MIN else -1.0, problem.objective_col, 1e4 * REACH
        may_be_careful = True
        while (left := deadline - time.perf_counter()) > 0.0:
            is_trusted = is_rounded and integer_reach(last) <= safe
            closer = within_reach(problem, result, self._solve)
            tolerance = self.integer_tolerance(closer)
            is_easier = tolerance < 0.1 * self.integer_tolerance(last) or is_rounded and integer_reach(last) > safe >= integer_reach(closer)
            if not is_easier and is_trusted:
                return result
            if not is_easier and not may_be_careful:
                break
            closer.options["reslim"] = left
            again = self._solve(closer) if is_easier else self._solve_carefully(closer)
            if is_trusted and again is not None and again.solve_status == SolveStatus.RESOURCE_INTERRUPT:
                return result
            if again is None or not again.primal:
                break
            is_rounded = round_integers(closer, again, self._solve)
            allowed = GAP_TOL * _Claim(problem, again, self._solve).size() if again.primal else 0.0
            if not again.primal or result.primal and sign * (again.primal[goal] - result.primal[goal]) > allowed:
                break  # it has missed the known solution
            if not is_trusted or not is_rounded or sign * (result.primal[goal] - again.primal[goal]) > allowed:
                result = again  # and otherwise it confirms the result, whose gap may be smaller
            if is_rounded and tolerance <= 1e-9:
                return result
            if is_easier:
                last = closer
            else:
                may_be_careful = is_rounded = False
        if result.primal and (result.model_status == ModelStatus.OPTIMAL or is_unproven(result)) and not is_small(problem):
            # Small ones are searched by bnb
            result.solve_status, result.model_status = SolveStatus.NORMAL_COMPLETION, ModelStatus.INTEGER_SOLUTION
            result.mip_gap = result.best_bound = None
            result.message += "; numbers are too large next to the integers to exclude a better solution. Give the variables closer bounds"
        return result

    def integer_tolerance(self, problem: OptimizationProblem) -> float:
        """How far the solver may leave integers from integral values."""
        return 1e-6

    def _solve_carefully(self, problem: OptimizationProblem) -> Optional[SolveResult]:
        """Look for a solution with integers to 1e-9 where numbers are large; None if there is no way."""
        return None

    @abstractmethod
    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        """Solve with the tolerances of the solver."""
