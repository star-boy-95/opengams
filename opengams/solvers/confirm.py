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
from typing import Any, Optional, Union

from opengams.ir import EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, SolveResult, SolveStatus
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar
from opengams.solvers.base import import_in_thread, interruptible

_SECONDS, _SHARE = 10.0, 0.05  # a proof may take this share of the time the solve took, but always this long
_SECONDS_PER_TERM = 2e-5  # that one takes on a slow machine
_FEASIBLE = Fraction(1, 10**6)  # of the largest term of a row
_FLOOR = Fraction(1, 10**6)  # rows whose terms are all smaller hold to a millionth of this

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

    def room(self, x: list[Fraction], col: int, slope: Fraction) -> Fraction:
        """How far the variable can go against the slope: to its bound, but not further than by 1 or its size."""
        bound = self.variables[col].lower if slope > 0 else self.variables[col].upper
        reach = max(_ONE, abs(x[col]))
        return min(reach, abs(x[col] - Fraction(bound))) if math.isfinite(bound) else reach


def _solve_steps(
    model: _Model, x: list[Fraction], units: Any, cost: Any, down: Any, up: Any, seconds: float
) -> Optional[tuple[Any, Any]]:
    """The cheapest steps from the point, counted in units, that keep every row, and the multipliers of the rows.

    Costs of twice the length are those of a step up and of one down. Then rows that do not hold must do so afterwards;
    otherwise they keep what they miss.
    """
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
    solver.setOptionValue("time_limit", seconds)
    solver.passModel(lp)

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
    tolerance: float
    multipliers: dict[int, Fraction]
    reduced_costs: _Slopes


def _prove(model: _Model, primal: list[float], seconds: float) -> Union[_Proof, list[float], None]:
    """The proof that the point is optimal. Without one, a point that is closer to an optimum, or None."""
    x = model.bounded(primal)
    missed = max((row.missed(x) for row in model.rows.values()), default=_ZERO)
    if missed > _FEASIBLE:
        return _repair(model, x, seconds) if missed < Fraction(1, 1000) else None
    costs = model.costs(x)
    # What the objective changes when a variable changes by its size: a tiny objective must not pass for a flat one
    size = max((float(abs(cost * x[col]) + model.squares.get(col, _ZERO) * x[col] ** 2) for col, cost in costs.items()), default=0.0)
    tolerance = 1e-7 * min(1.0, size)
    multipliers = _multipliers(model, x, costs, tolerance, seconds)
    if multipliers is None:
        return None
    for index, value in multipliers.items():
        _add(costs, model.rows[index].slopes, -value)
    # By weak duality, no point that satisfies the rows is better by more than the sum of these parts. Each is exact but
    # for its last digits, and none is negative, so nothing cancels
    gap = [abs(float(value * model.rows[index].value(x)[0])) for index, value in multipliers.items()]
    for col, cost in costs.items():
        steep, room, square = abs(cost), model.room(x, col, cost), model.squares.get(col, _ZERO)
        # Along a curved objective the slope gains less, and nothing beyond the bottom
        gap.append(float(steep * room - square * room * room if 2 * square * room <= steep else steep * steep / (4 * square)))
    return None if math.fsum(gap) > tolerance else _Proof(x, tolerance, multipliers, costs)


def _solve_sharply(
    problem: OptimizationProblem, start: list[float], local: bool, iterations: int, seconds: float
) -> tuple[list[float], int]:
    """Solve once more from the start, with every variable counted by its size there and tighter tolerances.

    IPOPT scales a row down that has a coefficient of 1e8, as for a cell of 1e-8, and then no longer sees that it is
    violated. And it stays away from a bound by its tolerance over the marginal, which is a lot if that is tiny.
    """
    import numpy as np

    from opengams.solvers import ipopt

    sizes = {v.col: abs(value) for v, value in zip(problem.variables, start)
             if v.col != problem.objective_col and value and v.lower < v.upper}
    sharp = {"tol": 1e-14, "compl_inf_tol": 1e-14, "dual_inf_tol": 1e-12,
             "acceptable_tol": 1e-11, "acceptable_dual_inf_tol": 1e-8, "acceptable_iter": 5}
    counted = replace(ipopt._in_units(problem, start, sizes), options={
        **problem.options, "iterlim": iterations, "ipopt_options": sharp})
    with ipopt._LOCK:
        session = ipopt._Session(counted, time.perf_counter() + seconds)
        run = session._run(np.array([v.initial for v in counted.variables]), 0.0, local)
    return [float(value) * sizes.get(col, 1.0) for col, value in enumerate(run.x)], run.iterations


def _keep(model: _Model, proof: _Proof, primal: list[float]) -> Optional[list[Fraction]]:
    """The solver's own numbers, if every row holds there, too, and the objective is no worse than at the proven point.

    That one has all variables within their bounds, and a solver can be beyond them by 1e-8. Models that subtract such
    values from each other get what they always got from this solver.
    """
    if any(max(v.lower - value, value - v.upper) > 1e-8 * max(1.0, abs(value)) for value, v in zip(primal, model.variables)):
        return None
    x = [Fraction(value) for value in primal]
    worse = model.sign * (model.objective(x) - model.objective(proof.x))
    return None if worse > proof.tolerance or any(row.missed(x) > _FEASIBLE for row in model.rows.values()) else x


def confirm_result(problem: OptimizationProblem, result: SolveResult, elapsed: float) -> Optional[SolveResult]:
    """The result with a proof that it is optimal, perhaps after a last short solve from there. None without proof.

    Whatever goes wrong here is no proof either, so the caller keeps the result that it has.
    """
    try:
        return _confirm(problem, result, elapsed)
    except Exception:
        return None


def _confirm(problem: OptimizationProblem, result: SolveResult, elapsed: float) -> Optional[SolveResult]:
    limit = float(problem.options.get("reslim", 60.0)) - elapsed  # type: ignore[arg-type]
    deadline = time.perf_counter() + min(max(_SECONDS, _SHARE * elapsed), limit)
    terms = sum(len(eq.linear_coeffs) + (len(eq.nl_node._post_order()) if eq.nl_node is not None else 0) for eq in problem.equations)
    iterations = min(int(problem.options.get("iterlim", 100000)) // 20, 100)  # type: ignore[call-overload]
    # The start of the model is another way to the optimum, for when the solver got lost
    starts = [(result.primal, True), ([v.initial for v in problem.variables], False)]
    primal = found = result.primal
    extra, repairs, solves = 0, 3, 0
    model = None
    while True:
        left = deadline - time.perf_counter()
        if left < terms * _SECONDS_PER_TERM:
            return None
        try:
            model = model or _Model(problem)
        except _Unproven:
            if problem.num_vars > 150 or problem.num_eqs > 150 or terms > 10000:
                return None
            from opengams.solvers.ratios import prove

            return prove(problem, result, deadline)
        proof = _prove(model, primal, left) if len(primal) == problem.num_vars and all(map(math.isfinite, primal)) else None
        left = deadline - time.perf_counter()
        if isinstance(proof, _Proof):
            break
        if proof is not None and repairs:
            primal, repairs = proof, repairs - 1
            continue
        if not iterations or left <= 0 or solves == len(starts):
            return None
        found, used = _solve_sharply(problem, *starts[solves], iterations, left)
        primal, extra, repairs, solves = found, extra + used, 3, solves + 1
    exact = _keep(model, proof, found) or proof.x
    exact[model.col] = model.objective(exact)
    x = [float(value) for value in exact]
    duals, costs = [0.0] * problem.num_eqs, [0.0] * problem.num_vars
    for row, value in [*proof.multipliers.items(), (model.home, model.sign / model.factor)]:
        duals[row] = float(model.sign * value)
    for col, value in proof.reduced_costs.items():
        costs[col] = float(model.sign * value)
    return replace(
        result, solve_status=SolveStatus.NORMAL_COMPLETION, model_status=ModelStatus.LOCALLY_OPTIMAL,
        objective_value=x[model.col], primal=x, duals=duals, reduced_costs=costs, iterations=result.iterations + extra,
        equation_levels=[eq.eval_residual(x)[0] + eq.rhs for eq in problem.equations], degenerate=False,
        message=f"{result.message}; then {'solved more sharply and ' if solves else ''}proven optimal by recomputed marginals")
