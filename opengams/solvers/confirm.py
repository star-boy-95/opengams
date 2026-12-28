"""Proof that a point is optimal, for points that a solver stopped at without being able to confirm them.

It covers models with linear equations and an objective that is a convex, separable quadratic function: a sum of squares
in which each variable stands by itself, as in the balancing of tables. The proof works with the coefficients of the
model as fractions, not with values, gradients or curvatures in floats, so rounding cannot hide a violation, a slope or a
negative curvature. When a row contains ratios, a separate local proof can apply (see ratios.py).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, Mapping, Optional, Union

from opengams.ir import EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, SolveResult, SolveStatus
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar
from opengams.solvers.base import import_in_thread, interruptible, lock_deadline

_SECONDS, _SHARE = 30.0, 0.05  # a proof may take this share of the time the solve took, but always this long
_SECONDS_PER_TERM = 2e-5  # that one takes on a slow machine
_FEASIBLE = Fraction(1, 10**6)  # of the largest term of a row
_FLOOR = Fraction(1, 10**6)  # rows whose terms are all smaller hold to a millionth of this
_ROUNDING = Fraction(1, 2**51)  # 2 units in the last place, for coefficients and totals that a model calculates

_ZERO, _ONE = Fraction(0), Fraction(1)
_Slopes = dict[int, Fraction]


class _Unproven(Exception):
    """The model has something that the proof does not cover."""


def _is_sum(node: NLNode) -> bool:
    kind = type(node)
    if kind is NLBinOp:
        return node.op in "+-" or node.op == "*" and NLConst in (type(node.left), type(node.right)) or (
            node.op == "/" and type(node.right) is NLConst and node.right.value != 0.0)
    return kind is NLUnaryOp and node.op in ("-", "+")


def _parts(node: NLNode) -> list[tuple[Fraction, NLNode]]:
    """The factor and argument of each part of a sum or of a multiple."""
    if type(node) is NLUnaryOp:
        return [(_ONE if node.op == "+" else -_ONE, node.arg)]
    if node.op == "/":
        return [(1 / Fraction(node.right.value), node.left)]
    if node.op == "*":
        const, other = (node.left, node.right) if type(node.left) is NLConst else (node.right, node.left)
        return [(Fraction(const.value), other)]
    return [(_ONE, node.left), (_ONE if node.op == "+" else -_ONE, node.right)]


def _terms(root: NLNode) -> list[tuple[Fraction, NLNode]]:
    """The root as a weighted sum of nodes that are no sums themselves."""
    order: list[NLNode] = []
    seen: set[int] = set()
    stack = [(root, False)]
    while stack:
        node, done = stack.pop()
        if done:
            order.append(node)
        elif id(node) not in seen:
            seen.add(id(node))
            stack.append((node, True))
            if _is_sum(node):
                stack.extend((child, False) for _, child in _parts(node))
    weights = {id(root): _ONE}
    found = []
    for node in reversed(order):  # each node once, after everything that uses it
        weight = weights[id(node)]
        if _is_sum(node):
            for factor, child in _parts(node):
                weights[id(child)] = weights.get(id(child), _ZERO) + weight * factor
        elif weight:
            found.append((weight, node))
    return found


def _add(total: _Slopes, more: _Slopes, factor: Fraction) -> None:
    for key, value in more.items():
        total[key] = total.get(key, _ZERO) + factor * value


@dataclass
class _Row:
    """A constant, a sum of multiples of variables and, only in the objective, of their squares."""

    sense: EqSense
    constant: Fraction
    slopes: _Slopes
    squares: _Slopes

    def value(self, x: list[Fraction]) -> tuple[Fraction, Fraction]:
        """The left minus the right hand side of a linear row, and its largest term."""
        terms = [slope * x[col] for col, slope in self.slopes.items()] + [self.constant]
        return sum(terms, _ZERO), max(map(abs, terms))

    def violation(self, x: list[Fraction]) -> Fraction:
        value, _ = self.value(x)
        return {EqSense.EQ: abs(value), EqSense.LE: value, EqSense.GE: -value}[self.sense]

    def missed(self, x: list[Fraction]) -> Fraction:
        """The violation as a share of the largest term."""
        return self.violation(x) / max(self.value(x)[1], _FLOOR)


def _linear(node: NLNode) -> tuple[Fraction, _Slopes]:
    constant, slopes = _ZERO, {}
    for weight, term in _terms(node):
        if type(term) is NLConst:
            constant += weight * Fraction(term.value)
        elif type(term) is NLVar:
            _add(slopes, {term.col: weight}, _ONE)
        else:
            raise _Unproven
    return constant, slopes


def _square_base(node: NLNode) -> NLNode:
    """What the node is the square of."""
    kind = type(node)
    if kind is NLUnaryOp and node.op == "sqr":
        return node.arg
    if kind is NLBinOp and (
        node.op == "*" and node.left is node.right
        or node.op == "**" and type(node.right) is NLConst and node.right.value == 2.0
    ):
        return node.left
    raise _Unproven


def _read(eq: EquationIR) -> _Row:
    """The coefficients of an equation, exactly as the model has them."""
    if eq.nl_node is None:
        if eq.nl_eval is not None:
            raise _Unproven
        slopes = {col: Fraction(slope) for col, slope in eq.linear_coeffs.items() if slope}
        return _Row(eq.sense, -Fraction(eq.rhs), slopes, {})
    row = _Row(eq.sense, _ZERO, {}, {})
    for weight, term in _terms(eq.nl_node):
        if type(term) is NLConst:
            row.constant += weight * Fraction(term.value)
        elif type(term) is NLVar:
            _add(row.slopes, {term.col: weight}, _ONE)
        else:
            constant, slopes = _linear(_square_base(term))
            slopes = {col: slope for col, slope in slopes.items() if slope}
            if len(slopes) > 1:
                raise _Unproven
            row.constant += weight * constant * constant
            for col, slope in slopes.items():
                _add(row.slopes, {col: 2 * constant * slope}, weight)
                _add(row.squares, {col: slope * slope}, weight)
    row.slopes = {col: slope for col, slope in row.slopes.items() if slope}
    row.squares = {col: square for col, square in row.squares.items() if square}
    return row


class _Model:
    """The rows of a model, and its objective as a function of the other variables that is to be minimized."""

    def __init__(self, problem: OptimizationProblem) -> None:
        self.variables, self.col = problem.variables, problem.objective_col
        # Rows that hold at any value, as with =l= inf, are read, too: one that is not linear can be undefined at the point
        rows = {eq.row: _read(eq) for eq in problem.equations}
        self.rows = {index: row for index, row in rows.items() if row.sense != EqSense.FREE}
        users = [row for row, data in self.rows.items() if self.col in data.slopes or self.col in data.squares]
        goal = self.variables[self.col]
        if len(users) != 1 or math.isfinite(goal.lower) or math.isfinite(goal.upper):
            raise _Unproven
        self.home = users[0]  # this row only gives the objective variable its value
        self.goal = goal = self.rows.pop(self.home)
        if goal.sense != EqSense.EQ or self.col in goal.squares or any(
            row.squares for index, row in rows.items() if index != self.home
        ):
            raise _Unproven
        self.factor = goal.slopes.pop(self.col)
        self.sign = _ONE if problem.sense == ObjSense.MIN else -_ONE
        unit = -self.sign / self.factor
        self.slopes = {col: unit * slope for col, slope in goal.slopes.items()}
        self.squares = {col: unit * square for col, square in goal.squares.items()}
        if any(square < 0 for square in self.squares.values()):  # not convex
            raise _Unproven

    def objective(self, x: list[Fraction]) -> Fraction:
        """The value of the objective variable that the other variables give."""
        total = self.goal.value(x)[0] + sum((square * x[col] * x[col] for col, square in self.goal.squares.items()), _ZERO)
        return -total / self.factor

    def bounded(self, primal: list[float]) -> list[Fraction]:
        return [Fraction(min(max(value, v.lower), v.upper)) for value, v in zip(primal, self.variables)]

    def costs(self, x: list[Fraction]) -> _Slopes:
        """The slope of the objective in each variable."""
        costs = dict(self.slopes)
        _add(costs, {col: 2 * square * x[col] for col, square in self.squares.items()}, _ONE)
        return costs

    def rooms(self, x: list[Fraction]) -> tuple[Any, Any]:
        """How far each variable is above its lower and below its upper bound."""
        import numpy as np

        pairs = list(zip(x, self.variables))
        return (np.array([float(value - Fraction(v.lower)) if v.lower > -math.inf else math.inf for value, v in pairs]),
                np.array([float(Fraction(v.upper) - value) if v.upper < math.inf else math.inf for value, v in pairs]))

    def room(self, x: list[Fraction], col: int, slope: Fraction) -> Optional[Fraction]:
        """How far a bound lets the variable go against the slope. None if the curvature ends the descent before."""
        bound = self.variables[col].lower if slope > 0 else self.variables[col].upper
        if not math.isfinite(bound):
            return None
        distance = abs(x[col] - Fraction(bound))
        return distance if 2 * self.squares.get(col, _ZERO) * distance <= abs(slope) else None

    def gain(self, x: list[Fraction], col: int, slope: Fraction) -> Fraction:
        """Maximum decrease of the Lagrangian in this coordinate over its entire interval."""
        if not slope:
            return _ZERO
        steep, square, distance = abs(slope), self.squares.get(col, _ZERO), self.room(x, col, slope)
        if distance is not None:
            return distance * (steep - square * distance)
        if not square:
            raise _Unproven  # the Lagrangian is unbounded in the direction of descent
        return steep * steep / (4 * square)

    def tolerance(self, x: list[Fraction]) -> Fraction:
        """A share of the objective without its constant, never more than 1e-7."""
        value = sum(c * x[i] for i, c in self.slopes.items()) + sum(c * x[i] ** 2 for i, c in self.squares.items())
        return min(_ONE, abs(value)) / 10**7


def _solve_steps(
    model: _Model, x: list[Fraction], units: Any, cost: Any, down: Any, up: Any, seconds: float
) -> Optional[tuple[Any, Any]]:
    """The cheapest steps from the point, counted in units, that keep every row, and the multipliers of the rows.

    Costs of twice the length are those of a step up and of one down. Then rows that do not hold must do so afterwards;
    otherwise they keep what they miss.
    """
    deadline = time.perf_counter() + seconds
    import numpy as np

    highspy = import_in_thread("highspy")
    starts, columns, values, scales, lower, upper = [0], [], [], [], [], []
    split = len(cost) > len(units)
    for row in model.rows.values():
        entries = {col: float(slope) * units[col] for col, slope in row.slopes.items()}
        scale = max(map(abs, entries.values()), default=1.0)
        for offset, sign in ((0, 1.0), (len(units), -1.0))[:1 + split]:
            columns += [col + offset for col in entries]
            values += [sign * value / scale for value in entries.values()]
        starts.append(len(columns))
        scales.append(scale)
        goal = -float(row.value(x)[0]) / scale if split or row.violation(x) < 0 else 0.0
        lower.append(-highspy.kHighsInf if row.sense == EqSense.LE else goal)
        upper.append(highspy.kHighsInf if row.sense == EqSense.GE else goal)
    lp = highspy.HighsLp()
    lp.num_col_, lp.num_row_, lp.col_cost_ = len(cost), len(scales), cost
    down, up = down / units, up / units
    lp.col_lower_ = np.zeros(len(cost)) if split else -down
    lp.col_upper_ = np.concatenate([up, down]) if split else up
    lp.row_lower_, lp.row_upper_ = np.array(lower), np.array(upper)
    lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
    lp.a_matrix_.start_ = np.array(starts, dtype=np.int32)
    lp.a_matrix_.index_ = np.array(columns, dtype=np.int32)
    lp.a_matrix_.value_ = np.array(values, dtype=float)
    solver = highspy.Highs()
    solver.silent()
    for name in ("primal_feasibility_tolerance", "dual_feasibility_tolerance"):
        solver.setOptionValue(name, 1e-10)
    solver.setOptionValue("small_matrix_value", 1e-12)
    solver.passModel(lp)
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise _Unproven
    solver.setOptionValue("time_limit", remaining)

    def run() -> None:
        solver.run()
        # The workers that HiGHS keeps for this thread end here: on Windows, they could block the end of the thread
        getattr(highspy.Highs, "resetGlobalScheduler", lambda blocking: None)(True)

    interruptible(run, stop=lambda: solver.setOptionValue("time_limit", 0.0))
    if solver.getModelStatus() != highspy.HighsModelStatus.kOptimal:
        return None
    solution = solver.getSolution()
    steps = np.array(solution.col_value)
    if split:
        steps = steps[:len(units)] - steps[len(units):]
    return steps * units, np.array(solution.row_dual) / scales


def _repair(model: _Model, x: list[Fraction], seconds: float) -> Optional[list[float]]:
    """The nearest point where the rows hold, by the sum of the relative changes.

    Such as after values that were below their bound by 1e-10, which is a lot for a row whose terms are 1e-5.
    """
    import numpy as np

    units = np.array([max(abs(float(value)), 1e-9) for value in x])
    found = _solve_steps(model, x, units, np.ones(2 * len(units)), *model.rooms(x), seconds)
    return None if found is None else [float(value) + step for value, step in zip(x, found[0].tolist())]


def _multipliers(
    model: _Model, x: list[Fraction], costs: _Slopes, tolerance: float, seconds: float
) -> Optional[dict[int, Fraction]]:
    """Multipliers of the rows for which no step along them gains anything, from a linear program.

    Those of the solver are of no use where rows depend on each other. There they can have any size and sign, and
    rounding hides the difference that counts. These here need not be exact either: any multipliers with the right
    signs give a bound, and the proof computes that one from them.
    """
    import numpy as np

    units = np.array([max(abs(float(value)), 1e-9) if value else 1.0 for value in x])
    # Where the objective bends, a longer step costs more than the slope gains
    reach = np.array([
        min(max(1.0, abs(float(value))), math.sqrt(tolerance / float(model.squares.get(col) or 1e-300)))
        for col, value in enumerate(x)
    ])
    cost = np.zeros(len(units))
    for col, value in costs.items():
        cost[col] = float(value) * units[col]
    size = np.abs(cost).max()
    if not size or not model.rows:
        return {}
    down, up = model.rooms(x)
    found = _solve_steps(model, x, units, cost / size, np.minimum(down, reach), np.minimum(up, reach), seconds)
    if found is None:
        return None
    duals = {}
    for (index, row), dual in zip(model.rows.items(), (found[1] * size).tolist()):
        wrong = {EqSense.EQ: False, EqSense.LE: dual > 0, EqSense.GE: dual < 0}[row.sense]
        if dual and math.isfinite(dual) and not wrong:
            duals[index] = Fraction(dual)
    return duals


@dataclass
class _Proof:
    x: list[Fraction]
    tolerance: Fraction
    multipliers: dict[int, Fraction]
    reduced_costs: _Slopes


def _cancels(equations: list[tuple[_Slopes, Fraction]], mix: _Slopes, terms: _Slopes, rhs: Fraction) -> bool:
    """Whether a combination of equations leaves nothing in any coefficient, nor in the constant, but rounding.

    A rest must be within rounding of each coefficient that it is a sum of, whatever the units of rows and columns. Compared
    with the largest or with their sum, a large coefficient that cancels anyway could hide a small one that does not.
    """
    least, total = dict.fromkeys(terms, math.inf), 0.0
    for number, weight in mix.items():
        slopes, constant = equations[number]
        total += abs(float(weight * constant))
        if weight:
            for col in slopes.keys() & least.keys():
                least[col] = min(least[col], abs(float(weight * slopes[col])))
    return abs(rhs) <= float(_ROUNDING) * total and all(abs(value) <= float(_ROUNDING) * least[col] for col, value in terms.items())


def _eliminate(
    equations: list[tuple[_Slopes, Fraction]], point: _Slopes, room: dict[int, float], deadline: float,
    *, allow_roundoff: bool = False, skip_repeated: bool = False,
) -> None:
    """Solve sparse linear equations exactly, preserving non-pivot coordinates.

    Prefer columns with room to move. The choice is heuristic, but a small pivot
    never counts as zero. In particular a tiny residual on nearly dependent rows
    is no evidence of feasibility. Only a redundant primal row can tolerate a
    change in its constant, never a stationarity equation for a free variable.
    skip_repeated leaves out equations that follow from the earlier ones up to
    the rounding of their coefficients. The caller has to check those.
    """
    pivots: dict[int, tuple[int, _Slopes, Fraction, _Slopes]] = {}
    for number, (slopes, constant) in enumerate(equations):
        if time.perf_counter() >= deadline:
            raise _Unproven
        rhs = constant
        terms = slopes.copy()
        mix = {number: _ONE} if skip_repeated else {}  # the equations that this one is now a combination of
        while terms:
            used = min((i for i in terms if i in pivots), key=lambda i: pivots[i][0], default=None)
            if used is None:
                break
            _, row, value, parts = pivots[used]
            factor = terms.pop(used)
            rhs -= factor * value
            _add(mix, parts, -factor)
            for i, c in row.items():
                new = terms.get(i, _ZERO) - factor * c
                if new:
                    terms[i] = new
                else:
                    terms.pop(i, None)
        if skip_repeated and _cancels(equations, mix, terms, rhs):
            continue
        if not terms:
            if rhs:
                # The coefficients cancelled exactly. Totals formed by different
                # sums can differ by roundoff. Allow that once, relative to this
                # row's RHS and also bounded absolutely in the original units.
                if not allow_roundoff or abs(rhs) > min(_ONE, abs(constant)) / 10**13:
                    raise _Unproven
                allow_roundoff = False
            continue
        pivot = max(terms, key=lambda i: abs(float(terms[i])) * room.get(i, 1.0))
        scale = terms.pop(pivot)
        pivots[pivot] = (
            len(pivots), {i: c / scale for i, c in terms.items()}, rhs / scale, {i: c / scale for i, c in mix.items()})
    for i, (_, row, rhs, _) in reversed(pivots.items()):
        point[i] = rhs - sum(c * point.get(j, _ZERO) for j, c in row.items())


def _feasible(model: _Model, x: list[Fraction], deadline: float, *, skip_repeated: bool = False) -> list[Fraction]:
    """Get an exactly feasible witness. Add violated inequalities to the active set."""
    room = {i: min(float(v) - var.lower, var.upper - float(v)) for i, (var, v) in enumerate(zip(model.variables, x))}
    rows = [(row.slopes, -row.constant) for row in model.rows.values() if row.sense == EqSense.EQ]
    for _ in range(4):
        point = dict(enumerate(x))
        _eliminate(rows, point, room, deadline, allow_roundoff=not skip_repeated, skip_repeated=skip_repeated)
        y = [point[i] for i in range(len(x))]
        count = len(rows)
        for i, (var, value) in enumerate(zip(model.variables, y)):
            if not var.lower <= value <= var.upper:
                rows.append(({i: _ONE}, Fraction(var.lower if value < var.lower else var.upper)))
        for row in model.rows.values():
            if row.sense != EqSense.EQ and row.violation(y) > 0:
                rows.append((row.slopes, -row.constant))
        if count == len(rows):
            return y
    raise _Unproven


def _balance(model: _Model, duals: _Slopes, deadline: float) -> None:
    """Floating marginals can leave an arbitrarily small slope on a free column.
    Any such slope gives an infinite duality gap. Enforce stationarity there exactly.
    """
    columns: dict[int, _Slopes] = {
        v.col: {} for v in model.variables if v.col not in model.squares and v.col != model.col
        and not math.isfinite(v.lower) and not math.isfinite(v.upper)
    }
    for index, row in model.rows.items():
        for col, value in row.slopes.items():
            if col in columns and (row.sense == EqSense.EQ or index in duals):
                columns[col][index] = value
    _eliminate([(terms, model.slopes.get(i, _ZERO)) for i, terms in columns.items()], duals, {}, deadline)


def _prove(model: _Model, primal: list[float], seconds: float) -> Union[_Proof, list[float], None]:
    """Bound the gap at an exactly feasible point and at its floating representation."""
    deadline = time.perf_counter() + seconds
    x = model.bounded(primal)
    missed = max((row.missed(x) for row in model.rows.values()), default=_ZERO)
    if missed > _FEASIBLE:
        return _repair(model, x, seconds) if missed < Fraction(1, 1000) else None
    try:
        x = _feasible(model, x, deadline)
    except _Unproven:
        return None
    costs = model.costs(x)
    tolerance = model.tolerance(x)
    left = deadline - time.perf_counter()
    if left <= 0:
        return None
    multipliers = _multipliers(model, x, costs, float(tolerance), left)
    if multipliers is None:
        return None
    _balance(model, multipliers, deadline)
    gap = _ZERO
    for index, value in multipliers.items():
        row = model.rows[index]
        if (row.sense == EqSense.LE and value > 0) or (row.sense == EqSense.GE and value < 0):
            return None
        _add(costs, row.slopes, -value)
        gap += abs(value * row.value(x)[0])
    # Weak duality bounds the gain over all feasible points, even when the LP
    # searched for multipliers only in a small neighborhood.
    for col, cost in costs.items():
        # Round each contribution upwards to a common denominator. Adding
        # thousands of unrelated rational denominators directly can be costly.
        gap += Fraction(math.ceil(model.gain(x, col, cost) * (1 << 100)), 1 << 100)
        if gap > tolerance:
            return None
    return None if gap > tolerance else _Proof(x, tolerance - gap, multipliers, costs)


def _at_targets(model: _Model, points: tuple[list[float], ...], deadline: float) -> Optional[_Proof]:
    """The targets of a sum of squares as the solution, where rows that repeat others up to rounding prevent the proof.

    No point has a smaller sum of squares, and there all multipliers are 0. The targets must keep every row to rounding. That
    alone is no evidence, as nearly dependent rows can have their point far away. So without the repeated rows, the others must
    have an exact feasible point next to all targets.
    """
    if model.slopes.keys() - model.squares.keys():  # a linear term can lead below the targets
        return None
    targets = {col: -model.slopes.get(col, _ZERO) / (2 * square) for col, square in model.squares.items()}
    for point in points:
        if len(point) != len(model.variables) or not all(map(math.isfinite, point)):
            return None  # the solver ended with an error
        best = [targets.get(col, value) for col, value in enumerate(model.bounded(point))]
        x = [Fraction(float(value)) for value in best]
        sizes = {index: abs(row.constant) + sum(abs(c * x[col]) for col, c in row.slopes.items()) for index, row in model.rows.items()}
        if not all(v.lower <= value <= v.upper for v, value in zip(model.variables, x)) or any(
            row.violation(x) > min(Fraction(1, 10**13), 2 * _ROUNDING * sizes[index]) for index, row in model.rows.items()
        ):
            continue
        try:
            exact = _feasible(model, x, deadline, skip_repeated=True)
        except _Unproven:
            continue
        if all(abs(value - near) <= abs(near) / 10**6 for value, near in zip(exact, x)):
            return _Proof(best, model.tolerance(best), {}, {})  # what rounding the targets costs counts against the tolerance
    return None


def _rounded(model: _Model, proof: _Proof) -> list[float]:
    """Return only the proven witness, checking the objective again after rounding."""
    x = list(map(float, proof.x))
    rounded = list(map(Fraction, x))
    if any(row.missed(rounded) > _FEASIBLE for row in model.rows.values()):
        raise _Unproven
    value, returned = model.objective(proof.x), model.objective(rounded)
    x[model.col] = float(returned)
    if max(abs(Fraction(x[model.col]) - value), abs(returned - value)) > proof.tolerance:
        raise _Unproven
    return x


def _solve_sharply(
    problem: OptimizationProblem, start: list[float], local: bool, iterations: int, deadline: float
) -> tuple[list[float], int]:
    """Solve once more from the start, with every variable counted by its size there and tighter tolerances.

    IPOPT scales a row down that has a coefficient of 1e8, as for a cell of 1e-8, and then no longer sees that it is
    violated. And it stays away from a bound by its tolerance over the marginal, which is a lot if that is tiny.
    """
    import numpy as np

    from opengams.solvers import ipopt

    sizes = {v.col: abs(value) for v, value in zip(problem.variables, start)
             if v.col != problem.objective_col and value and v.lower < v.upper}
    sharp: dict[str, object] = {"tol": 1e-14, "compl_inf_tol": 1e-14, "dual_inf_tol": 1e-12,
                                "acceptable_tol": 1e-11, "acceptable_dual_inf_tol": 1e-8, "acceptable_iter": 5}
    options = problem.options.get("ipopt_options")
    if isinstance(options, Mapping):
        sharp.update(options)
    counted = replace(ipopt._in_units(problem, start, sizes), options={
        **problem.options, "iterlim": iterations, "ipopt_options": sharp})
    waiting = lock_deadline.set(deadline)  # for another solve
    try:
        with ipopt._lock():
            lock_deadline.set(math.inf)
            if time.perf_counter() >= deadline:
                raise _Unproven
            session = ipopt._Session(counted, deadline)
            run = session._run(np.array([v.initial for v in counted.variables]), 0.0, local)
    finally:
        lock_deadline.reset(waiting)
    return [float(value) * sizes.get(col, 1.0) for col, value in enumerate(run.x)], run.iterations


def confirm_result(problem: OptimizationProblem, result: SolveResult, elapsed: float) -> Optional[SolveResult]:
    """The result with a proof that it is optimal, perhaps after a last short solve from there. None without proof.

    Whatever goes wrong here is no proof either, so the caller keeps the result that it has.
    """
    try:
        return _confirm(problem, result, elapsed)
    except Exception:
        return None


def confirmation_budget(problem: OptimizationProblem, elapsed: float) -> float:
    """Time left for the proof, including checks in the original equations."""
    limit = float(problem.options.get("reslim", 60.0)) - elapsed  # type: ignore[arg-type]
    return min(max(_SECONDS, _SHARE * elapsed), limit)


def _confirm(problem: OptimizationProblem, result: SolveResult, elapsed: float) -> Optional[SolveResult]:
    budget = confirmation_budget(problem, elapsed)
    options = problem.options.get("ipopt_options")
    if budget < 0.1 or isinstance(options, Mapping) and any(str(key).lower() == "max_iter" for key in options):
        return None
    deadline = time.perf_counter() + budget
    terms = sum(len(eq.linear_coeffs) + (len(eq.nl_node._post_order()) if eq.nl_node is not None else 0) for eq in problem.equations)
    limit = int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
    needed = max(0.1, terms * _SECONDS_PER_TERM)
    if deadline - time.perf_counter() < needed:
        return None
    try:
        model = _Model(problem)
    except _Unproven:
        if problem.num_vars > 150 or problem.num_eqs > 150 or terms > 10000:
            return None
        from opengams.solvers.ratios import prove

        return prove(problem, result, deadline)
    # The start of the model is another way to the optimum, for when the solver got lost
    starts = [(result.primal, True), ([v.initial for v in problem.variables], False)]
    primal = result.primal
    repairs, solves = 3, 0
    while True:
        left = deadline - time.perf_counter()
        if left < needed:
            return None
        proof = _prove(model, primal, left) if len(primal) == problem.num_vars and all(map(math.isfinite, primal)) else None
        left = deadline - time.perf_counter()
        if isinstance(proof, _Proof):
            break
        if proof is not None and repairs:
            primal, repairs = proof, repairs - 1
            continue
        iterations = min(limit // 20, 100, limit - result.iterations)
        if iterations < 1 or left < needed or solves == len(starts):
            break
        found, used = _solve_sharply(problem, *starts[solves], iterations, deadline)
        primal, repairs, solves = found, 3, solves + 1
        result.iterations += used
    targets = not isinstance(proof, _Proof)  # only for what has no proof with multipliers
    if not isinstance(proof, _Proof):
        proof = _at_targets(model, (primal, starts[1][0]), deadline)
        if proof is None:
            return None
    x = _rounded(model, proof)
    duals, costs = [0.0] * problem.num_eqs, [0.0] * problem.num_vars
    duals[model.home] = float(1 / model.factor)
    for row, value in proof.multipliers.items():
        duals[row] = float(model.sign * value)
    for col, value in proof.reduced_costs.items():
        if model.room(proof.x, col, value) is not None:  # else a rest of slope at an inexact point, not the price of a bound
            costs[col] = float(model.sign * value)
    answer = replace(
        result, solve_status=SolveStatus.NORMAL_COMPLETION, model_status=ModelStatus.LOCALLY_OPTIMAL,
        objective_value=x[model.col], primal=x, duals=duals, reduced_costs=costs, iterations=result.iterations,
        equation_levels=[eq.eval_residual(x)[0] + eq.rhs for eq in problem.equations], degenerate=False,
        message=f"{result.message}; then " + ("proven optimal: the targets of the sum of squares keep every equation" if targets else
                 f"{'solved more sharply and ' if solves else ''}proven optimal by recomputed marginals"))

    return answer if time.perf_counter() < deadline and all(map(math.isfinite, answer.equation_levels + duals + costs)) else None
