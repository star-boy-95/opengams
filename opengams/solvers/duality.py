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
from functools import cached_property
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
NEAR = 1e4  # within this distance the tolerances of a solver, at most 1e-9, do no harm
DOUBT = 1e-14, 1e-3  # rounding of numbers next to integers; what a tolerance may leave open of the smallest number
SEARCH_SECONDS = 10.0  # for bnb, where the solution of an external solver is not proven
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


def carried_numbers(rows: Iterable[EquationIR], largest: Sequence[float]) -> dict[int, float]:
    """The largest numbers that substitution can carry into the other rows of a variable, whose rounding then comes with them.

    ``3*x =e= 300000001; x - y =e= 100000000`` give y = 1/3, but only to 1e-8.
    """
    sizes: dict[int, float] = {}
    known = []
    for eq in rows:
        line = [(col, abs(c)) for col, c in eq.linear_coeffs.items() if c]
        known.append((line, abs(eq.rhs) + sum(c * largest[col] for col, c in line)))
    for _ in range(20):  # shortcut: enough for chains of 20 rows in any order, and for longer ones in their order
        is_changed = False
        for line, own in known:
            # Solvers divide by large coefficients. If small ones counted, numbers would grow without end in a cycle of rows
            passed = max((c * sizes.get(col, 0.0) for col, c in line), default=0.0) / max((c for _, c in line), default=1.0)
            for col, c in line:
                if (size := max(own / c, passed)) > 1.001 * sizes.get(col, 0.0):
                    sizes[col], is_changed = size, True
        if not is_changed:
            break
    return sizes


def largest_end(v: VariableIR) -> float:
    return max((abs(end) for end in (v.lower, v.upper) if math.isfinite(end)), default=0.0)


def constraints(problem: OptimizationProblem) -> list[EquationIR]:
    """The rows without the one that defines a free objective, which only cuts off what is worse than a known solution."""
    goal = problem.variables[problem.objective_col]
    rows = [eq for eq in problem.equations if eq.sense != EqSense.FREE]
    defining = [eq for eq in rows if eq.linear_coeffs.get(goal.col)]
    is_free = len(defining) == 1 and defining[0].sense == EqSense.EQ and goal.var_type == VarType.FREE and goal.lower == -INF and goal.upper == INF
    return [eq for eq in rows if not (is_free and eq is defining[0])]


def is_doubtful(problem: OptimizationProblem, tolerance: float) -> bool:
    """Whether a solver with this tolerance for integers may cut off their best values, so that its bound proves nothing.

    Rounding makes 5.000000002 of 5 where numbers are around 1e7, and 6 is then the least integer. The numbers of a row add
    up. And with ``x =l= 1e6*y``, a y of 1e-9 is enough for a demand of 1e-3: presolvers take such rows for redundant.
    """
    integers = {v.col for v in problem.variables if v.var_type in (VarType.BINARY, VarType.INTEGER)}
    rows = constraints(problem)
    ends = [largest_end(v) for v in problem.variables]
    carried = carried_numbers([eq for eq in rows if eq.sense == EqSense.EQ and not integers & eq.linear_coeffs.keys()], ends)
    least = [min([abs(end) for end in (v.lower, v.upper) if end and math.isfinite(end)] + [1.0] * (v.col in integers), default=INF)
             for v in problem.variables]
    for eq in rows:
        for col, c in eq.linear_coeffs.items():
            if c and eq.rhs:
                least[col] = min(least[col], abs(eq.rhs / c))
    for eq in rows:
        line = {col: abs(c) for col, c in eq.linear_coeffs.items() if c}
        steps = {col: c for col, c in line.items() if col in integers}
        if not steps:
            continue
        total = abs(eq.rhs) * min(steps.values()) / min(line.values())  # the others carry its rounding to other rows
        for col, c in line.items():
            v = problem.variables[col]
            if len(steps) == 1 and col in integers and eq.sense != EqSense.EQ:  # x =l= 1e6*y only limits y from below
                end = v.upper if (eq.sense == EqSense.LE) == (eq.linear_coeffs[col] > 0.0) else v.lower
                total += c * abs(end) if math.isfinite(end) else 0.0
            else:
                total += c * max(ends[col], carried.get(col, 0.0))
        if DOUBT[0] * total > tolerance * min(steps.values()):
            return True
        for col, c in line.items():
            largest = max((step for other, step in steps.items() if other != col), default=0.0)
            if tolerance * largest > DOUBT[1] * c * least[col]:
                return True
    return False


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
        self.optca = float(problem.options.get("optca", 1e-9))  # type: ignore[arg-type]
        self.optcr = float(problem.options.get("optcr", 1e-6))  # type: ignore[arg-type]
        self.is_strict = self.optca < 1e-9 or self.optcr < 1e-6  # smaller than the defaults
        self.is_small = is_small(problem)
        self.x: list[Fraction] = []  # the point that is judged
        self.is_snapped = False  # whether it is an exact one, and not that of the solver
        self.bound: Optional[Fraction] = None  # on the objective of a MIP, to be minimized, from its LP relaxation
        self.left: Union[float, Fraction] = INF  # how much better than that point another one may be

    @cached_property
    def cuts(self) -> list[Cut]:
        return [(eq.sense, written_row(eq)) for eq in self.used]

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
        value = self.result.primal[self.goal]
        allowed = max(self.optca, self.optcr * abs(value))
        rows = [eq for eq in self.used if eq.linear_coeffs.get(self.goal)]
        if len(rows) == 1 and rows[0].sense == EqSense.EQ:
            value -= rows[0].rhs / rows[0].linear_coeffs[self.goal]
        return min(allowed, GAP_TOL * max(1.0, abs(value)))

    def fits(self, x: Sequence[float], tolerance: Optional[float] = None) -> bool:
        """Whether a point with integral integers keeps bounds and rows: to 1e-9 of a step, or to a tolerance relative to the terms."""
        if tolerance is None and any(value < low - 1e-9 - 1e-15 * abs(low) or value > high + 1e-9 + 1e-15 * abs(high)
                                     for value, low, high in zip(x, self.low, self.high)):
            return False
        carried: Optional[dict[int, float]] = None
        for eq in self.used:
            terms = [(c, x[col], col in self.integers) for col, c in eq.linear_coeffs.items() if c]
            size = max([abs(eq.rhs), *(abs(c * value) for c, value, _ in terms)])
            residual, rounding = sum(c * value for c, value, _ in terms) - eq.rhs, 1e-15 * len(terms) * size
            if tolerance is None:
                allowed = 1e-9 * max([abs(c) for c, _, is_integer in terms if not is_integer] or [min((abs(c) for c, _, _ in terms), default=1.0)])
            else:
                allowed = tolerance * max(1.0, size)
            if eq.sense != EqSense.EQ and (residual > 0.0) != (eq.sense == EqSense.LE) or abs(residual) <= allowed + rounding:
                continue
            if carried is None:
                carried = carried_numbers([other for other in self.used if other.sense == EqSense.EQ and not self.integers & other.linear_coeffs.keys()],
                                          [abs(value) for value in x])
            if abs(residual) > allowed + rounding + 4e-16 * sum(abs(c) * carried.get(col, 0.0) for col, c in eq.linear_coeffs.items()):
                return False
        return True

    def proves(self, value: float, bound: Optional[float]) -> bool:
        """Whether a bound proves a value. A constant in the objective, or what it cancels, does not hide a gap."""
        if bound is None:
            return False
        rows = [eq for eq in self.used if eq.linear_coeffs.get(self.goal)]
        constant = rows[0].rhs / rows[0].linear_coeffs[self.goal] if len(rows) == 1 and rows[0].sense == EqSense.EQ else 0.0
        return abs(value - bound) <= 1e-9 * max(1.0, min(abs(value), abs(value - constant))) + 1e-15 * max(abs(value), abs(constant))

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

    def lp_bound(self, fixed: Mapping[int, float], is_exact: bool = False) -> Optional[Fraction]:
        """What the objective of the LP, to be minimized, is proven to be at least. ``is_exact`` first tries it without any tolerance."""
        lp = self.relaxed(fixed)
        result = self.solve(lp)
        if result.model_status != ModelStatus.OPTIMAL:
            return None
        claims = [_Claim(lp, result, self.solve)]
        if is_exact:  # an error of 1e-16 in the duals matters where bounds are 1e10
            exact = replace(lp, options={**lp.options, "optca": 0.0, "optcr": 0.0})
            simple = [float(Fraction(dual).limit_denominator(1000)) if math.isfinite(dual) else dual for dual in result.duals]
            claims = [_Claim(exact, result, self.solve), _Claim(exact, replace(result, duals=simple), self.solve), *claims]
        return next((int(self.sign) * claim.x[self.goal] - Fraction(claim.left) for claim in claims if claim.is_optimal()), None)

    def built_in(self, seconds: float) -> SolveResult:
        """The result of bnb, which gets no more than what is left of resLim and nodLim."""
        from opengams.solvers.mip import BranchAndBoundMIPSolver

        reslim = float(self.problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        seconds = max(0.0, min(seconds, reslim - self.result.solve_time))
        options = {**self.problem.options, "reslim": seconds}
        if options.get("nodlim"):
            options["nodlim"] = int(options["nodlim"]) - self.result.nodes  # type: ignore[call-overload]
            if options["nodlim"] <= 0:
                return SolveResult("bnb", SolveStatus.RESOURCE_INTERRUPT, ModelStatus.NO_SOLUTION, message="no nodes are left")
        return BranchAndBoundMIPSolver().solve(replace(self.problem, options=options))

    def mip_status(self) -> ModelStatus:
        """What can be said of a MIP solution that an external solver calls optimal.

        It is proven if the LP relaxation or the built-in search give the same value. Else it depends on the gap that was
        asked for. If optCa or optCr is smaller than the default, the solution is only called feasible. If not, the solver
        is trusted where all variables stay near 0, and elsewhere if nothing is better for the same integers and no
        direction leads to infinity. Values are compared at exact points, so that rounding neither hides nor makes a gap.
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
        if not self.is_strict:
            if self.is_near(box):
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


def reformulated(problem: OptimizationProblem) -> OptimizationProblem:
    """The same problem with smaller numbers, as far as single rows allow: closer bounds, and in ``x =l= 1e6*y`` the bound of x.

    The new bounds of continuous variables are twice as far as necessary, so that none has a marginal. The new factors only
    fit the exact bounds of integers. The objective stays free, because solvers need that to leave out a constant.
    """
    nothing = SolveResult("", SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION)
    claim = _Claim(problem, nothing, lambda lp: nothing)
    try:
        box = claim.narrowed()
    except Infeasible:
        return problem
    variables = list(problem.variables)
    for v, low, high, a, b in zip(problem.variables, claim.low, claim.high, box.low, box.high):
        if v.col != problem.objective_col:
            spare_low, spare_high = (0.0, 0.0) if v.col in claim.integers else (abs(float(a)) + 1.0, abs(float(b)) + 1.0)
            variables[v.col] = replace(v, lower=max(low, float(a) - spare_low) if math.isfinite(a) else low,
                                       upper=min(high, float(b) + spare_high) if math.isfinite(b) else high)
    rows = {eq.row: with_close_factors(eq, box) for eq in constraints(problem) if eq.sense != EqSense.EQ}
    return replace(problem, variables=variables, equations=[rows.get(eq.row, eq) for eq in problem.equations])


def with_close_factors(eq: EquationIR, box: Box) -> EquationIR:
    """An inequality whose factors of integers are no larger than the other terms need within the box.

    ``a*x - m*y =l= b`` limits x where y has its least value, and must not where y is larger: for that, m only has to
    bridge what a*x can exceed b by. The points with integral y are the same.
    """
    sign = 1 if eq.sense == EqSense.LE else -1
    line, rhs = {col: sign * Fraction(c) for col, c in eq.linear_coeffs.items() if c}, sign * Fraction(eq.rhs)
    is_changed = False
    for y in box.integers & line.keys():
        end = box.low[y] if line[y] < 0 else box.high[y]
        most = [c * Fraction(top) for col, c in line.items() if col != y for top in [box.high[col] if c > 0 else box.low[col]] if math.isfinite(top)]
        if len(most) < len(line) - 1 or not math.isfinite(end) or box.low[y] == box.high[y]:
            continue
        least = rhs - line[y] * Fraction(end)
        needed = Fraction(float(sum(most) - least) * (1.0 + 1e-15))
        if 0 < needed < abs(line[y]) * Fraction(999, 1000):
            line[y] = needed if line[y] > 0 else -needed
            rhs, is_changed = least + line[y] * Fraction(end), True
    if not is_changed:
        return eq
    return replace(eq, linear_coeffs={col: float(sign * c) for col, c in line.items()}, rhs=float(sign * rhs))


def make_strict(
    problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]
) -> None:
    """Replace a MIP solution by one with integers that are integral, and call it optimal only if the solver's bound proves it.

    With ``x =l= 1e7*y``, y = 1e-6 opens a facility for nothing, and y = 1e-10 one for 1e-3. So the integers are rounded, and
    if a row does not hold then, the other variables are solved for again. The gap is the one between the bound and the point
    that is returned.
    """
    claim, primal, goal = _Claim(problem, result, solve), result.primal, problem.objective_col
    bound = result.best_bound
    fixed = {col: float(round(primal[col])) for col in claim.integers}
    rounded = [fixed.get(col, value) for col, value in enumerate(primal)]
    defining = [eq for eq in claim.used if eq.linear_coeffs.get(goal)]
    if rounded != primal and len(defining) == 1 and defining[0].sense == EqSense.EQ:
        line = defining[0].linear_coeffs
        rounded[goal] = (defining[0].rhs - sum(c * rounded[col] for col, c in line.items() if col != goal)) / line[goal]
    if not claim.fits(rounded):
        rest = None
        if all(claim.low[col] <= value <= claim.high[col] for col, value in fixed.items()):
            rest = solve(claim.relaxed(fixed))
            result.iterations += rest.iterations
        if rest is None or rest.model_status != ModelStatus.OPTIMAL or not claim.fits(rest.primal, 1e-8):
            if rest is not None and rest.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
                result.solve_status = rest.solve_status
            result.model_status, result.primal, result.objective_value = ModelStatus.NO_SOLUTION, [], None
            result.equation_levels, result.best_bound, result.mip_gap = [], None, None
            result.message += "; its integers are only integral within its tolerance, and nothing is feasible with the rounded ones"
            return
        if not claim.fits(rounded, 1e-9) or not claim.proves(rounded[goal], rest.primal[goal]):  # else it was only rounding
            rounded = [fixed.get(col, value) for col, value in enumerate(rest.primal)]
    if rounded != primal:
        result.primal, result.equation_levels = rounded, [sum(c * rounded[col] for col, c in eq.linear_coeffs.items()) for eq in problem.equations]
    value = result.objective_value = result.primal[goal]
    result.best_bound, result.mip_gap = bound, None if bound is None else abs(value - bound) / max(1.0, abs(value))
    if result.model_status == ModelStatus.OPTIMAL and not claim.proves(value, bound):
        result.model_status = ModelStatus.INTEGER_SOLUTION
        if claim.is_strict and claim.snapped(result.primal) is None:  # b = 1 where b =l= 1 - 1e-17
            result.solve_status, result.model_status = SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += "; its bound does not prove this solution optimal. Bounds closer to the variables help"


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


def solve_and_confirm(
    problem: OptimizationProblem, solve: Callable[[OptimizationProblem], SolveResult], tolerance: float = 1e-9
) -> SolveResult:
    """Solve a linear problem, a MIP only once, and check what ``solve`` claims, all within resLim.

    ``tolerance`` is the one that the solver has for integers.
    """
    if problem.problem_type != ProblemType.MIP:
        return confirm(problem, solve(problem), solve)
    started, reslim = time.perf_counter(), float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]

    def within_time(part: OptimizationProblem) -> SolveResult:
        left = reslim - (time.perf_counter() - started)
        if left <= 0.0:
            return SolveResult("", SolveStatus.RESOURCE_INTERRUPT, ModelStatus.NO_SOLUTION)
        return solve(replace(part, options={**part.options, "reslim": left}))

    closer = problem
    if doubtful := is_doubtful(problem, tolerance):
        closer = reformulated(problem)
        doubtful = is_doubtful(closer, tolerance)
    result = within_time(problem if doubtful else closer)
    claimed = result.model_status
    if result.primal:
        if doubtful:
            result.best_bound = proven_bound(closer, result, within_time)
        elif result.best_bound is None and claimed == ModelStatus.OPTIMAL:
            result.best_bound = result.primal[problem.objective_col]
        make_strict(problem, result, within_time)
    result.solve_time = time.perf_counter() - started
    if claimed == ModelStatus.OPTIMAL != result.model_status and is_small(problem):
        search(problem, result)
    elif result.model_status == claimed:
        result = confirm(problem, result, within_time)
    result.solve_time = time.perf_counter() - started
    return result


def proven_bound(
    problem: OptimizationProblem, result: SolveResult, solve: Callable[[OptimizationProblem], SolveResult]
) -> Optional[float]:
    """The bound of the LP relaxation, for models with numbers so large that the one of the solver may be wrong."""
    def counted(part: OptimizationProblem) -> SolveResult:
        relaxation = solve(part)
        result.iterations += relaxation.iterations
        return relaxation

    claim = _Claim(problem, result, counted)
    try:
        bound = claim.lp_bound({}, is_exact=True)
        return None if bound is None else claim.sign * float(bound)
    except (ArithmeticError, SolverError):
        return None


def search(problem: OptimizationProblem, result: SolveResult) -> None:
    """Let bnb look for the optimum where the bound of the solver does not prove its solution."""
    claim = _Claim(problem, result, lambda lp: result)
    other, goal = claim.built_in(SEARCH_SECONDS), problem.objective_col
    result.nodes, result.iterations = result.nodes + other.nodes, result.iterations + other.iterations
    is_optimal = other.model_status == ModelStatus.OPTIMAL
    is_better = bool(other.primal) and claim.fits(other.primal) and (
        not result.primal or claim.sign * (other.primal[goal] - result.primal[goal]) < 0.0 or is_optimal and claim.proves(result.primal[goal], other.primal[goal]))
    if is_better or other.model_status == ModelStatus.INTEGER_INFEASIBLE and not result.primal:
        result.solve_status, result.model_status = other.solve_status, other.model_status
        result.primal, result.objective_value, result.equation_levels = other.primal, other.objective_value, other.equation_levels
        result.best_bound, result.mip_gap = other.best_bound, other.mip_gap
        result.message += f"; bnb: {other.message}"
    elif not result.primal and other.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
        result.solve_status = other.solve_status
        result.message += f"; bnb: {other.message}"


class LinearSolver(SolverBackend):
    """A backend for LP and perhaps MIP that checks what ``_solve`` claims, unless its caller does that itself."""

    integer_tolerance = 1e-9

    def __init__(self, prove: bool = True) -> None:
        self.prove = prove

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        return solve_and_confirm(problem, self._solve, self.integer_tolerance) if self.prove else self._solve(problem)

    @abstractmethod
    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        """Solve with the tolerances of the solver."""
