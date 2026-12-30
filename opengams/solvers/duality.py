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
import operator
import time
from abc import abstractmethod
from collections import deque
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
    verify_primal_feasibility,
)
from opengams.lang.precise import written_numbers
from opengams.solvers.base import SolverBackend
from opengams.solvers.relaxation import Box, Form, Infeasible, Line, Row, form_of, tighten

INF = math.inf
CORRECTIONS = 20  # of multipliers, each of which may bring up another column, or a cut that does not fit
GAP_TOL = 1e-6  # the most that may be left open, relative to the objective without its constant; optCa and optCr may ask for less
ROUNDING = 1e-8, 1e-11  # of the terms that make up a slope; solvers stop at 1e-9 of scaled ones
NEAR = 1e4  # within this distance the tolerances of a solver, at most 1e-9, do no harm
PROOF_SECONDS = 20.0  # shortcut: enough for dense cores of 2000 rows; modular elimination would allow larger ones

BRIEF = 1.0  # seconds that they get for it

SAME, SAME_ROW = 1e-12, 1e-9  # a coefficient may be off by so much of its size, or of the row; solvers stop at the latter
# Rows with sqrt(2) have 60 digits. If two of them cancel, a rest of 1e-60 may be nothing but rounding. It shows as a
# multiplier or step beyond these bits, or as a violation or slope below NOTHING
HUGE_BITS = 130
NOTHING = Fraction(1, 10**30)

Cut = tuple[EqSense, Line]


def is_small(problem: OptimizationProblem) -> bool:
    """Whether the built-in solvers can check others."""
    return problem.num_vars <= 250 and (problem.num_eqs <= 250 or (problem.num_vars <= 50 and problem.num_eqs <= 1000))


def as_written(value: float) -> Fraction:
    """The shortest decimal number that is read as this float: 0.1, not 0.1000000000000000055."""
    return Fraction(repr(float(value)))


def written_row(eq: EquationIR) -> Line:
    """Constant and coefficients of lhs - rhs of a linear row, computed without rounding from the numbers in the model.

    0.1*x + 0.2*x - 0.3*x is 0, although floats leave 5.6e-17*x. Numbers that are not rational, such as sqrt(2), have 60
    digits. A float is taken only where less is known, as for sin(1).
    """
    known: Optional[Line] = vars(eq).get("_written")  # no field, so that a changed copy of the row does not inherit it
    if known is not None:
        return known
    node = eq.exact() if eq.exact is not None else None
    try:
        form = form_of(node, {}, as_written) if node is not None else None
    except (ArithmeticError, ValueError):
        form = None
    if form is not None and form.is_affine:
        line = form.const, form.lin
    else:
        line = -as_written(eq.rhs), {col: as_written(c) for col, c in eq.linear_coeffs.items() if c}
        if node is not None and (numbers := written_numbers(node)) is not None:
            line = _merged(eq, line, *numbers)
    vars(eq)["_written"] = line
    return line


def _merged(eq: EquationIR, floats: Line, known: Mapping[int, Fraction], vague: Mapping[int, tuple[float, float]]) -> Line:
    """The row with the ``known`` numbers, and with floats for the ``vague`` ones that are only known to lie in an interval."""
    line = {col: value for col, value in known.items() if col >= 0}
    const = known.get(-1, Fraction(0))
    for col, (low, high) in vague.items():
        value = floats[0] if col < 0 else floats[1].get(col, Fraction(0))
        if not low <= value <= high:
            value = as_written(low / 2 + high / 2)
        if low <= 0 <= high:  # not even the sign is known
            vars(eq).setdefault("_unknown", {})[col] = max(-low, high)
        if col < 0:
            const = value
        elif value:
            line[col] = value
    return const, line


def _differs(eq: EquationIR, line: Line, low: Sequence[float], high: Sequence[float]) -> bool:
    """Whether a solver that is given the floats of a row sees another one than ``line``.

    That is a coefficient with the wrong sign, or one that is off by more than its tolerances. Fixed variables are part of
    the constant of ``line``.
    """
    constant, size = -Fraction(eq.rhs), abs(eq.rhs)
    for col in eq.linear_coeffs.keys() | line[1].keys():
        have, wanted = eq.linear_coeffs.get(col, 0.0), line[1].get(col, Fraction(0))
        if have == float(wanted):
            continue
        if low[col] == high[col]:
            constant += (Fraction(have) - wanted) * Fraction(low[col])
            size = max(size, abs(have * low[col]))
            continue
        error = abs(float(Fraction(have) - wanted))
        if error > SAME * abs(have) and (
                have * wanted < 0 or wanted and not have or error * max(abs(low[col]), abs(high[col])) > SAME_ROW):
            return True
    error = 0.0 if constant == line[0] else abs(float(constant - line[0]))
    return error > SAME * max(size, min(map(abs, eq.linear_coeffs.values()), default=0.0))


def _has_valid_sign(sense: EqSense, weight: Union[float, Fraction]) -> bool:
    """Whether weight*cut is not positive where the cut holds."""
    return sense == EqSense.EQ or (weight > 0) == (sense == EqSense.LE)


def is_huge(value: Fraction) -> bool:
    return value.numerator.bit_length() - value.denominator.bit_length() > HUGE_BITS


def _solve_exactly(
    rows: Sequence[tuple[Mapping[int, Fraction], Fraction]], deadline: float = INF, first: bool = True
) -> Optional[dict[int, Fraction]]:
    """A solution of sparse linear equations, given as coefficients and right side. Unknowns that are left out are 0.

    None if there is none, if it is huge, or if the time is up. It uses the first unknowns it can, or if not ``first`` those
    that keep the equations sparse, which is faster.
    """
    if (found := _solve_dense(rows, deadline)) is not None:
        return None if any(is_huge(value) for value in found.values()) else found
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
    return None if any(is_huge(value) for value in solution.values()) else solution


def _solve_dense(
    rows: Sequence[tuple[Mapping[int, Fraction], Fraction]], deadline: float
) -> Optional[dict[int, Fraction]]:
    """The solution of a dense system with as many equations as unknowns; None if it is not one, or may be singular.

    Elimination makes all numbers as long as the determinant. Here only one inverse modulo a prime is needed. It gives the
    solution digit by digit in base ``prime``, until there are enough to tell the only fractions that fit.
    """
    size, columns = len(rows), sorted({col for row, _ in rows for col in row})
    if size < 12 or len(columns) != size or 4 * sum(len(row) for row, _ in rows) < size * size:
        return None
    prime, place = 2**127 - 1, {col: k for k, col in enumerate(columns)}
    matrix, right = [], []
    limit = 1  # of the determinant and of those with the right side as a column, by Hadamard
    for row, value in rows:
        scale = math.lcm(value.denominator, *(a.denominator for a in row.values()))
        line = [0] * size
        for col, a in row.items():
            line[place[col]] = a.numerator * (scale // a.denominator)
        matrix.append(line)
        right.append(value.numerator * (scale // value.denominator))
        limit *= math.isqrt(sum(a * a for a in line) + right[-1] ** 2) + 1
    work = [[a % prime for a in line] + [int(n == k) for k in range(size)] for n, line in enumerate(matrix)]
    for k in range(size):
        pivot = next((n for n in range(k, size) if work[n][k]), None)
        if pivot is None or time.perf_counter() >= deadline:
            return None
        work[k], work[pivot] = work[pivot], work[k]
        factor = pow(work[k][k], -1, prime)
        top = work[k] = [a * factor % prime for a in work[k]]
        for n, line in enumerate(work):
            if n != k and (factor := line[k]):
                work[n] = [(a - factor * b) % prime for a, b in zip(line, top)]
    inverse = [line[size:] for line in work]
    digits: list[list[int]] = []
    power = 1
    while power <= 2 * limit * limit:
        if time.perf_counter() >= deadline:
            return None
        digits.append([sum(map(operator.mul, line, right)) % prime for line in inverse])
        right = [(value - sum(map(operator.mul, line, digits[-1]))) // prime for value, line in zip(right, matrix)]
        power *= prime
    solution, common = {}, 1
    for col, places in zip(columns, zip(*digits)):
        value = 0
        for digit in reversed(places):
            value = value * prime + digit
        value = value * common % power
        last, a, b = power, 0, 1  # Euclid's algorithm: value*b = rest modulo power
        rest = value if 2 * value < power else value - power
        while abs(rest) > limit:
            quotient = last // rest
            last, rest, a, b = rest, last - quotient * rest, b, a - quotient * b
        solution[col] = Fraction(rest, b * common)
        common *= abs(b)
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
        self.is_small = is_small(problem)
        self.x: list[Fraction] = []  # the point that is judged
        self.is_snapped = False  # whether it is an exact one, and not that of the solver
        self.bound: Optional[Fraction] = None  # on the objective of a MIP, to be minimized, from its LP relaxation
        self.left: Union[float, Fraction] = INF  # how much better than that point another one may be

    @cached_property
    def cuts(self) -> list[Cut]:
        cuts = [(eq.sense, written_row(eq)) for eq in self.used]
        if any(size * (max(abs(self.low[col]), abs(self.high[col])) if col >= 0 else 1.0) > SAME_ROW
               for eq in self.used for col, size in vars(eq).get("_unknown", {}).items()):
            raise ArithmeticError("a coefficient whose sign is not known")
        return cuts

    @cached_property
    def is_misread(self) -> bool:
        """Whether the solver was given another problem than the one that is written, since floats cancel."""
        return any(_differs(eq, line, self.low, self.high) for eq, (_, line) in zip(self.used, self.cuts))

    @cached_property
    def is_strict(self) -> bool:
        """Whether only exact points and proven gaps count: if less than the default gap is asked for, or for ``is_misread``."""
        return self.optca < 1e-9 or self.optcr < 1e-6 or self.is_misread

    def narrowed(self, below: Optional[float] = None) -> Box:
        """What single rows leave of the bounds, for points whose objective is not worse than ``below``."""
        box = Box(self.low, self.high, self.integers)
        if below is not None:
            box.restrict(self.goal, (-INF, below) if self.sign > 0 else (below, INF))
        rows = [Row(eq, Form(const, line)) for eq, (_, (const, line)) in zip(self.used, self.cuts)]
        tighten(rows, box, 5, lambda: time.perf_counter() >= self.deadline)
        return box

    def tolerance(self, value: float) -> float:
        """What optCa and optCr allow, but at most 1e-6 of the objective, not counting a constant in its defining row."""
        allowed = max(self.optca, self.optcr * abs(value))
        rows = [eq for eq in self.used if eq.linear_coeffs.get(self.goal)]
        if len(rows) == 1 and rows[0].sense == EqSense.EQ:
            value -= rows[0].rhs / rows[0].linear_coeffs[self.goal]
        return min(allowed, GAP_TOL * max(1.0, abs(value)))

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
        try:
            columns, senses, ends = self.transposed(low, high)
        except ArithmeticError:  # see ``cuts``
            return None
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
        tolerance = self.tolerance(float(self.x[self.goal]))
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
        """
        primal = self.result.primal
        if len(primal) != len(self.low) or not all(map(math.isfinite, primal)):
            return ModelStatus.INTERMEDIATE_NONOPTIMAL
        value = Fraction(self.sign * primal[self.goal])
        if self.is_strict:
            value, self.x, self.is_snapped = self.value_at(primal)
            if not self.is_snapped:
                return ModelStatus.INTERMEDIATE_NONOPTIMAL  # its objective is not one that an exact point has
        tolerance = self.tolerance(self.sign * float(value))
        try:
            box = self.narrowed(self.sign * (float(value) + tolerance))
        except Infeasible:
            return ModelStatus.OPTIMAL  # nothing is better
        if not self.is_strict:
            if self.is_near(box):
                return ModelStatus.OPTIMAL
            value, self.x, self.is_snapped = self.value_at(primal)
            if self.is_snapped:
                tolerance = self.tolerance(float(self.x[self.goal]))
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

    def attempt(self, part: OptimizationProblem, solve: Callable[[OptimizationProblem], SolveResult], seconds: float = INF) -> SolveResult:
        options = dict(part.options)
        left = min(seconds, self.stop - time.perf_counter())
        if part.problem_type == ProblemType.MIP:
            nodes = int(options.get("nodlim", 10000)) - self.result.nodes  # type: ignore[call-overload]
            if nodes <= 0:
                return SolveResult("", SolveStatus.RESOURCE_INTERRUPT, ModelStatus.NO_SOLUTION)
            options["nodlim"] = nodes
        if left <= 0:
            return SolveResult("", SolveStatus.RESOURCE_INTERRUPT, ModelStatus.NO_SOLUTION)
        if "iterlim" in options:
            remaining = int(options["iterlim"]) - self.result.iterations  # type: ignore[call-overload]
            if remaining <= 0:
                return SolveResult("", SolveStatus.ITERATION_INTERRUPT, ModelStatus.NO_SOLUTION)
            options["iterlim"] = remaining
        options["reslim"] = left
        options["_deadline"] = time.perf_counter() + left
        other = solve(replace(part, options=options))
        self.result.nodes += other.nodes
        self.result.iterations += other.iterations
        return other

    def rounded(self, point: Sequence[float]) -> list[float]:
        x = [min(max(v, lo), hi) for v, lo, hi in zip(point, self.low, self.high)]
        for col in self.integers:
            x[col] = float(round(point[col]))
        return x

    def fits(self, x: Sequence[float], moves: Mapping[int, float]) -> bool:
        """Whether x fits after rounding. Check what moved, integer rows, and flows a solver may have rounded away."""
        if any(not self.low[j] <= x[j] <= self.high[j] for j in moves if j in self.integers):
            return False
        for eq in self.used:
            line = eq.linear_coeffs
            shift = math.fsum(c * moves[j] for j, c in line.items() if j in moves)
            only_integers = line.keys() <= self.integers
            if not shift and not only_integers:
                # The solver may have dropped the entire demand or rounded a switch to zero while keeping the flow.
                missing = 0 < abs(eq.rhs) <= 1e-6 and not any(x[j] for j in line) and any(not x[j] for j in self.integers)
                if not missing:
                    capacity = max((abs(c) for j, c in line.items() if j in self.integers and not x[j]), default=0.0)
                    if not capacity or not any(j not in self.integers and 0 < NEAR * abs(c) <= capacity for j, c in line.items()):
                        continue
            error = math.fsum([-eq.rhs, *(c * x[j] for j, c in line.items())])
            if eq.sense != EqSense.EQ and _has_valid_sign(eq.sense, -error) or abs(error) <= 1e-15 * sum(abs(c * x[j]) for j, c in line.items()):
                continue
            violation: Union[float, Fraction] = min(abs(error), abs(shift)) if shift else abs(error)
            if only_integers:
                constant, written = written_row(eq)
                exact = constant + sum(c * int(x[j]) for j, c in written.items())
                violation = 0 if eq.sense != EqSense.EQ and _has_valid_sign(eq.sense, -exact) else abs(exact)
            size = abs(eq.rhs) + sum(abs(c * x[j]) for j, c in line.items() if j not in self.integers)
            limit = 1e-6 if only_integers else 1e-6 * max(1.0, size)
            if violation > min(limit, 1e-3 * size):  # material even if the whole demand is tiny
                return False
        return True

    def repaired(self, x: Sequence[float]) -> Optional[list[Fraction]]:
        """A point close to x that keeps all rows and bounds exactly, or None. The integers stay.

        No tolerance would do instead: through a chain of definitions an error of 1e-10 can become any improvement.
        """
        values = [Fraction(int(v)) if j in self.integers else as_written(v) for j, v in enumerate(x)]
        low = [as_written(v) if v > -INF else -INF for v in self.low]
        high = [as_written(v) if v < INF else INF for v in self.high]
        if any(not lo <= v <= hi for v, lo, hi in zip(values, low, high)):
            return None
        rows_of: dict[int, list[int]] = {}
        for i, (_, (_, line)) in enumerate(self.cuts):
            for j in line:
                rows_of.setdefault(j, []).append(i)
        queue, changed = deque(range(len(self.cuts))), set()
        waiting = set(queue)
        while queue:
            if time.perf_counter() >= self.deadline:
                return None
            i = queue.popleft()
            waiting.discard(i)
            sense, (const, line) = self.cuts[i]
            error = const + sum(c * values[j] for j, c in line.items())
            if not error or sense != EqSense.EQ and _has_valid_sign(sense, -error):
                continue
            # The objective takes up errors, then what the fewest rows use. Each variable changes once, so this ends.
            for j in sorted(line, key=lambda j: (j != self.goal, len(rows_of[j]))):
                value = values[j] - error / line[j] if line[j] else values[j]
                if line[j] and j not in self.integers and j not in changed and low[j] <= value <= high[j]:
                    values[j] = value
                    changed.add(j)
                    again = [row for row in rows_of[j] if row not in waiting]
                    queue.extend(again)
                    waiting.update(again)
                    break
            else:
                return None
        return values

    def verified(self, other: SolveResult, strict: bool) -> Optional[list[float]]:
        if not other.has_feasible_solution or len(other.primal) != len(self.low) or not all(map(math.isfinite, other.primal)):
            return None
        x = self.rounded(other.primal)
        if not strict:
            return x if verify_primal_feasibility(self.problem, x, feas_tol=1e-6)[0] else None
        if self.is_small:
            exact = self.snapped(x)
            return list(map(float, exact)) if exact else None
        exact = self.repaired(x)
        return list(map(float, exact)) if exact else None

    def large_numbers(self) -> bool:
        """A single large term can hide a step of an integer. A long row of ordinary terms need not."""
        far = {j for ends in (self.low, self.high) for j, v in enumerate(ends) if NEAR < abs(v) < INF}
        # A continuous variable can carry cancellation from an equality into an integer row.
        for eq in self.used:
            if eq.sense == EqSense.EQ and abs(eq.rhs) > NEAR * max(map(abs, eq.linear_coeffs.values()), default=0.0):
                far.update(eq.linear_coeffs)
        for eq in self.used:
            line = eq.linear_coeffs
            if self.integers.isdisjoint(line):
                continue
            sizes = [abs(c) for c in line.values() if c]
            if not far.isdisjoint(line) or sizes and (max(sizes) > NEAR * min(sizes) or abs(eq.rhs) > NEAR * max(sizes)):
                return True
        return False

    def defined_cost(self) -> SolveResult:
        """Recover costs lost to cancellation at wide bounds, only where the integers determine what the costs depend on."""
        point = self.result.primal
        if self.goal in self.integers or any(point[j] != round(point[j]) for j in self.integers):
            return self.result
        if not any(NEAR < abs(ends[j]) < INF for ends in (self.low, self.high) for j in self.integers):
            return self.result
        known = {j for j, (lo, hi) in enumerate(zip(self.low, self.high)) if lo == hi} | self.integers
        # Follow the definitions from the integers on: an equation gives the last variable in it that is not known yet.
        missing = {n: {j for j, c in eq.linear_coeffs.items() if c} - known for n, eq in enumerate(self.used) if eq.sense == EqSense.EQ}
        users: dict[int, list[int]] = {}
        for n, line in missing.items():
            for j in line:
                users.setdefault(j, []).append(n)
        source: dict[int, int] = {}
        ready = deque(n for n, line in missing.items() if len(line) == 1)
        while ready and self.goal not in source:
            n = ready.popleft()
            for j in tuple(missing[n]):
                source[j] = n
                for other in users[j]:
                    missing[other].discard(j)
                    if len(missing[other]) == 1:
                        ready.append(other)
        if self.goal not in source:
            return self.result
        linked, queue = {self.goal}, [self.goal]
        while queue:
            for j in (self.used[source[queue.pop()]].linear_coeffs.keys() & source.keys()) - linked:
                linked.add(j)
                queue.append(j)
        values: dict[int, Fraction] = {}
        for j in source:  # in the order in which they became known
            if j in linked:
                const, line = written_row(self.used[source[j]])
                if not line.get(j):
                    return self.result
                values[j] = -(const + sum(c * values.get(k, as_written(point[k])) for k, c in line.items() if k != j)) / line[j]
        cost = float(values[self.goal])
        if abs(cost - point[self.goal]) <= 1e-9 or any(
                self.low[j] > -INF and v < as_written(self.low[j]) or self.high[j] < INF and v > as_written(self.high[j])
                for j, v in values.items()):
            return self.result
        levels = self.result.equation_levels.copy()
        for eq, (sense, (const, line)) in zip(self.used, self.cuts):
            if linked.isdisjoint(line):
                continue
            error = const + sum(c * values.get(j, as_written(point[j])) for j, c in line.items())
            if error and (sense == EqSense.EQ or not _has_valid_sign(sense, -error)):
                return self.result
            if levels:
                levels[eq.row] = float(error + as_written(eq.rhs))
        primal = [float(values[j]) if j in values else v for j, v in enumerate(point)]
        bound = cost if self.result.best_bound == point[self.goal] else self.result.best_bound
        self.result = replace(self.result, primal=primal, objective_value=cost, equation_levels=levels, best_bound=bound)
        return self.result

    def recheck(self, highs: SolverBackend) -> SolveResult:
        """Keep the original verdict unless rounding disproves feasibility or a better point disproves optimality."""
        from opengams.solvers.mip import BranchAndBoundMIPSolver

        original, goal = self.result, self.goal
        self.stop = time.perf_counter() + float(self.problem.options.get("reslim", 60.0)) - original.solve_time  # type: ignore[arg-type]
        if time.perf_counter() >= self.stop:
            return original
        large = self.large_numbers()
        if large:
            original = self.defined_cost()
        # Count extra work only if it changes the answer.
        result = self.result = replace(original)
        value = result.primal[goal]
        # Only an integer that is almost zero gives something for nothing. 0.9999999 for 1 is rounding, as in any solver.
        moves = {j: -result.primal[j] for j in self.integers if result.primal[j] and round(result.primal[j]) == 0}
        rows = [eq for eq in self.used if eq.linear_coeffs.get(goal)]
        floor = max(1e-6, 1e-9 * abs(value))
        if len(rows) == 1 and rows[0].sense == EqSense.EQ and goal not in self.integers:
            line = rows[0].linear_coeffs
            moves[goal] = -math.fsum(c * moves[j] for j, c in line.items() if j in moves) / line[goal]
            # A constant does not hide a difference, but the rounding of the objective's own terms is none.
            terms = abs(rows[0].rhs) + sum(abs(c * result.primal[j]) for j, c in line.items())
            floor = max(1e-6, 1e-9 * abs(value - rows[0].rhs / line[goal]), 4e-15 * terms / abs(line[goal]))
        rounded = [x + moves.get(j, 0.0) if j not in self.integers else float(round(x)) for j, x in enumerate(result.primal)]
        tolerance = max(self.optca, self.optcr * abs(value), floor)
        # Relative to the terms of the objective and all fixed costs, also those in definitions: constants can offset them.
        unit, size = min((abs(eq.linear_coeffs[goal]) for eq in rows), default=1.0), 0.0
        for eq in self.used:
            if eq.sense == EqSense.EQ and goal not in eq.linear_coeffs:
                line = eq.linear_coeffs
                defined = min((abs(c) for j, c in line.items() if c and j not in self.integers), default=1.0)
                size += sum(abs(c * result.primal[j]) for j, c in line.items() if j in self.integers) / defined / unit
        for eq in rows:
            size = max(size, sum(abs(c * result.primal[j]) for j, c in eq.linear_coeffs.items() if j != goal) / abs(eq.linear_coeffs[goal]))
        material = max(tolerance, self.optcr * size)
        fake = not self.fits(rounded, moves) or abs(moves.get(goal, 0.0)) > material
        # For tiny balances, the fixed LP itself may miss the entire demand within its tolerance.
        disputed = fake and self.is_small and all(result.primal[j] == rounded[j] for j in self.integers)
        best = None
        interrupted = None
        if fake:
            self.deadline = self.stop
            fixed = self.relaxed({j: rounded[j] for j in self.integers})
            try:
                lp = self.attempt(fixed, self.solve)
                if lp.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
                    interrupted = lp.solve_status
                if lp.is_optimal:
                    best = self.verified(lp, strict=disputed)
                # Without a point only a proof counts: a limit or the tolerance of the solver can also leave nothing.
                # So can a point that only the tolerance allows, where no exact one is near.
                fake = (abs(best[goal] - value) > material if best else
                        (disputed or not lp.is_optimal) and _Claim(fixed, lp, self.solve).is_infeasible())
            except (ArithmeticError, SolverError, ValueError):
                fake = False
        if large and highs.is_available() and time.perf_counter() < self.stop:
            until = min(self.stop, time.perf_counter() + max(BRIEF, 2 * result.solve_time))
            self.deadline = until
            try:
                box = self.narrowed()
                # A free objective lets the solver subtract a large constant before comparing costs.
                variables = [v if v.col == goal else replace(v, lower=box.low[v.col], upper=box.high[v.col]) for v in self.problem.variables]
                # After a constant shift even a small relative gap can hide the entire fixed charge.
                options = {**self.problem.options, "_without_presolve": True, "optca": 0.0, "optcr": 0.0}
                trial = replace(self.problem, variables=variables, options=options)
                other = self.attempt(trial, highs.solve, until - time.perf_counter())
                if other.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
                    interrupted = other.solve_status
                if len(other.primal) == len(self.low) and (fake or self.sign * (value - other.primal[goal]) > tolerance):
                    point = self.verified(other, strict=True)
                    if point and (not best or self.sign * (best[goal] - point[goal]) > 0):
                        best = point
            except (Infeasible, ArithmeticError, SolverError, ValueError):
                pass  # the narrowed model proves nothing
        unconfirmed = not fake and (not best or self.sign * (value - best[goal]) <= tolerance)
        if unconfirmed and not disputed:
            return original
        proven = False
        if self.is_small:
            self.deadline = self.stop
            strict = replace(self.problem, options={**self.problem.options, "optca": 0.0, "optcr": 0.0})
            try:
                proof = self.attempt(strict, BranchAndBoundMIPSolver().solve, BRIEF)
                if proof.solve_status in (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT):
                    interrupted = proof.solve_status
                point = self.verified(proof, strict=not fake)
                if point and (not best or proof.is_optimal or self.sign * (best[goal] - point[goal]) >= 0):
                    best = point  # a proven optimum also counts against an LP solution that seems better within its tolerance
                    proven = proof.is_optimal and point[goal] == proof.objective_value
            except (ArithmeticError, SolverError, ValueError):
                pass  # keep any point already verified
        if unconfirmed and (not proven or not best or abs(best[goal] - value) <= 1e-9):
            return original
        message = "Large numbers affected the integer solution. Use tighter bounds."
        if time.perf_counter() >= self.stop:
            interrupted = SolveStatus.RESOURCE_INTERRUPT
        status = SolveStatus.NORMAL_COMPLETION if proven else interrupted or SolveStatus.NORMAL_COMPLETION
        if not best:
            return SolveResult(result.solver_name, interrupted or SolveStatus.TERMINATED_BY_SOLVER,
                               ModelStatus.NO_SOLUTION, nodes=result.nodes, iterations=result.iterations, message=message)
        levels = [math.fsum(c * best[j] for j, c in eq.linear_coeffs.items()) for eq in self.problem.equations]
        return replace(result, solve_status=status, model_status=ModelStatus.OPTIMAL if proven else ModelStatus.INTEGER_SOLUTION,
                       primal=best, objective_value=best[goal], equation_levels=levels, duals=[], reduced_costs=[], message=message,
                       best_bound=best[goal] if proven else None, mip_gap=0.0 if proven else None)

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
        return any(self.sign * ray.get(self.goal, Fraction(0)) < -NOTHING  # without the constants, only directions are left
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
            if dual_bound(self.cuts, duals, [*self.low, 0.0], [*self.high, 0.0], goal, 1.0, self.deadline) > NOTHING:
                return True
        try:
            box = self.narrowed()
        except Infeasible:
            return True
        if self.integers and self.is_near(box) and not self.is_misread:
            # shortcut: the search is trusted there, unless the built-in one finds a solution at once; a proof would take as long
            return not (self.is_small and self.built_in(BRIEF).has_feasible_solution)
        cuts = with_slack(self.cuts, goal)
        low, high = [*self.low, 0.0], [*self.high, INF]
        lp = linear_problem(cuts, low, high, goal, 1.0)
        if lp is not None:
            lp.options = self.problem.options
            result = self.solve(lp)
            if len(result.duals) == len(cuts) and dual_bound(cuts, result.duals, low, high, goal, 1.0, self.deadline) > NOTHING:
                return True
        return bool(self.integers) and self.is_small and (
            self.built_in(max(0.0, self.deadline - time.perf_counter())).model_status == ModelStatus.INTEGER_INFEASIBLE)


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
        result = self._solve(problem)
        return confirm(problem, result, self._solve) if self.prove else result

    @abstractmethod
    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        """Solve with the tolerances of the solver."""
