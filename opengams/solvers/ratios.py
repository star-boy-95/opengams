"""Confirm local minima with a common, positive linear denominator.

Normalizing the ratios removes a flat direction and makes the constraints quadratic.
The proof is for the coefficients stored by the model, with the usual numerical
interpretation of feasibility: a redundant equality may miss by roundoff. No rank,
eigenvalue, Newton step or active set chosen in floating point is taken on trust.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from fractions import Fraction as Q

from opengams.ir import EqSense, ModelStatus, OptimizationProblem, ProblemType, SolveResult, SolveStatus
from opengams.lang.ad import NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.solvers.base import import_in_thread
from opengams.solvers.confirm import _linear, _Model, _terms, _Unproven


@dataclass(eq=False)
class _Constraint:
    row: int
    constant: Q
    linear: dict[int, Q]
    products: list[tuple[int, int, Q]]
    sign: int = 0  # required sign of the multiplier, zero for equalities

    def value(self, x: list[Q]) -> Q:
        return (
            self.constant
            + sum(c * x[i] for i, c in self.linear.items())
            + sum(c * x[i] * x[j] for i, j, c in self.products)
        )


class _WrongSign(_Unproven):
    """The candidate active set includes inequalities whose multipliers have the wrong signs."""

    def __init__(self, rows: list[_Constraint]) -> None:
        self.rows = rows


def _normalize(problem: OptimizationProblem) -> tuple[_Model, list[_Constraint], dict[int, Q]]:
    """Replace each variable u of the common denominator D with u/D. Its new denominator is 1.

    A vector v with D(v)=1 lifts to u=t*v within the original box iff every lower[i]/v[i]
    is at most every upper[j]/v[j]. These are linear inequalities since all v are positive.
    """
    base, rows, weights = [], [], {}
    for eq in problem.equations:
        # Even terms that cancel must have a smooth, defined expression.
        if eq.nl_node is not None:
            for node in eq.nl_node._post_order():
                if type(node) in (NLConst, NLVar) or type(node) is NLUnaryOp and node.op in ("+", "-", "sqr"):
                    continue
                if type(node) is not NLBinOp or node.op not in ("+", "-", "*", "/"):
                    raise _Unproven
                if node.op == "/":
                    offset, terms = _linear(node.right)
                    if terms:
                        if offset or weights and terms != weights:
                            raise _Unproven
                        weights = terms
                    elif not offset:
                        raise _Unproven
        if eq.nl_node is None or problem.objective_col in eq.nl_node.referenced_vars():
            base.append(eq)
            continue
        if eq.sense != EqSense.EQ:
            raise _Unproven
        row = _Constraint(eq.row, Q(0), {}, [])
        for c, term in _terms(eq.nl_node):
            if type(term) is NLVar:
                row.linear[term.col] = row.linear.get(term.col, Q(0)) + c
            elif type(term) is NLConst:
                row.constant += c * Q(term.value)
            elif type(term) is NLBinOp and term.op == "/":
                if _linear(term.right) != (0, weights):
                    raise _Unproven
                for factor, product in _terms(term.left):
                    if type(product) is not NLBinOp or product.op != "*":
                        raise _Unproven
                    a, left = _linear(product.left)
                    b, right = _linear(product.right)
                    if a or b or len(left) != 1 or len(right) != 1:
                        raise _Unproven
                    i, j = next(iter(left)), next(iter(right))
                    if (i in weights) == (j in weights):
                        raise _Unproven
                    row.products.append((i, j, c * factor * left[i] * right[j]))
            else:
                raise _Unproven
        rows.append(row)
    if not weights or len(weights) > 24:
        raise _Unproven
    model = _Model(replace(problem, equations=base))
    for k, line in model.rows.items():
        sign = {EqSense.EQ: 0, EqSense.LE: -1, EqSense.GE: 1}[line.sense]
        rows.append(_Constraint(k, line.constant, line.slopes, [], sign))
    if weights.keys() & (model.slopes.keys() | model.squares.keys()) or any(
        weights.keys() & row.linear.keys() for row in rows
    ):
        raise _Unproven
    rows.append(_Constraint(-1, Q(-1), weights, []))
    for v in problem.variables:
        i = v.col
        if i in weights:
            if not (weights[i] > 0 and 0 < v.lower < v.upper < math.inf):
                raise _Unproven
            for j in weights:
                if i != j:
                    ratio = Q(v.lower) / Q(problem.variables[j].upper)
                    rows.append(_Constraint(-1, Q(0), {i: Q(1), j: -ratio}, [], 1))
        else:
            for bound, sign in ((v.lower, 1), (v.upper, -1)):
                if math.isfinite(bound):
                    rows.append(_Constraint(-1, -Q(bound), {i: Q(1)}, [], sign))
    return model, rows, weights


def _positive(matrix: list[list[Q]], sign: int, gap: Q, count: int, deadline: float) -> None:
    """Prove sign * matrix has at least count eigenvalues above gap by symmetric elimination.

    Round *down* in the matrix order. Each entry loses less than one unit to truncation,
    so subtracting the dimension on the diagonal covers the spectral norm of all errors.
    A positive pivot counts one positive eigenvalue and leaves the Schur complement.
    """
    n = len(matrix)
    unit = 1 << 100
    a = [[int(sign * c * unit) if c else 0 for c in row] for row in matrix]
    for i in range(n):
        a[i][i] -= n + math.ceil(gap * unit)
    left = list(range(n))
    for _ in range(n):
        if time.perf_counter() >= deadline:
            raise _Unproven
        k = max(left, key=lambda i: abs(a[i][i]))
        pivot = a[k][k]
        if not pivot:
            raise _Unproven
        if pivot > 0:
            count -= 1
            if not count:
                return
        left.remove(k)
        active = [i for i in left if a[k][i]]
        for i in active:
            for j in active:
                a[i][j] -= a[i][k] * a[k][j] // pivot
            a[i][i] -= len(active)
    raise _Unproven


def _system(
    model: _Model, rows: list[_Constraint], cols: list[int], x: list[Q], dual: list[Q]
) -> tuple[list[Q], list[list[Q]]]:
    """Gradient and Hessian of f(x) - sum(lambda * row(x)), in x AND lambda."""
    n = len(cols)
    index = {col: i for i, col in enumerate(cols)}
    h = [[Q(0)] * (n + len(rows)) for _ in range(n + len(rows))]
    cost = model.costs(x)
    g = [cost.get(i, Q(0)) for i in cols]
    for col, value in model.squares.items():
        h[index[col]][index[col]] = 2 * value
    for k, (row, lam) in enumerate(zip(rows, dual), n):
        g.append(-row.value(x))
        slopes = dict(row.linear)
        for i, j, c in row.products:
            slopes[i] = slopes.get(i, Q(0)) + c * x[j]
            slopes[j] = slopes.get(j, Q(0)) + c * x[i]
            h[index[i]][index[j]] -= c * lam
            h[index[j]][index[i]] -= c * lam
        for col, slope in slopes.items():
            i = index[col]
            h[i][k] = h[k][i] = -slope
            g[i] -= lam * slope
    return g, h


def _independent(rows: list[_Constraint]) -> list[_Constraint]:
    """Omit only numerical identities, checking every coefficient, including the products.

    QR suggests which equalities to keep. A singular Jacobian alone never permits
    dropping a constraint, and the final feasibility test still includes all rows.
    """
    import numpy as np

    equal = [row for row in rows if not row.sign]
    columns = []
    terms: dict[tuple[int, ...], int] = {}
    for row in equal:
        coeff = {(): row.constant, **{(i,): c for i, c in row.linear.items()}}
        for i, j, c in row.products:
            key = min(i, j), max(i, j)
            coeff[key] = coeff.get(key, Q(0)) + c
        columns.append(coeff)
        for key in coeff:
            terms.setdefault(key, len(terms))
    matrix = np.zeros((len(terms), len(equal)))
    for j, col in enumerate(columns):
        for key, c in col.items():
            matrix[terms[key], j] = float(c)
    _, r, piv = import_in_thread("scipy.linalg").qr(matrix, mode="economic", pivoting=True)
    rank = int(sum(abs(r.diagonal()) > 1e-12))
    if len(equal) - rank > 1:
        raise _Unproven
    if len(equal) > rank:
        omitted = columns[piv[-1]]
        if equal[piv[-1]].row < 0:
            raise _Unproven
        residual = dict(omitted)
        factors = np.linalg.solve(r[:rank, :rank], r[:rank, rank])
        for weight, j in zip(factors.tolist(), piv):
            for key, c in columns[j].items():
                residual[key] = residual.get(key, Q(0)) - Q(weight) * c
        if sum(map(abs, residual.values())) > min(1, max(map(abs, omitted.values()))) * Q(1, 10**12):
            raise _Unproven
    return [equal[j] for j in piv[:rank]]


def _stationary_point(
    model: _Model,
    weights: dict[int, Q],
    rows: list[_Constraint],
    active: list[_Constraint],
    cols: list[int],
    x: list[Q],
    result: SolveResult,
    steps: int,
    deadline: float,
) -> list[Q]:
    """Refine the primal and dual variables, then certify a local minimum near them."""
    import numpy as np

    n = len(cols)
    dual = [Q(0)] * len(active)
    for it in range(steps + 1):
        if time.perf_counter() >= deadline:
            raise _Unproven
        g, h = _system(model, active, cols, x, dual)
        if sum(map(abs, g)) < 1e-28:
            break
        if it == steps:
            raise _Unproven
        # Charge each Newton step even if a later check keeps the refusal.
        result.iterations += 1
        step = list(map(Q, np.linalg.solve(np.array(h, float), np.array(g, float)).tolist()))
        for i, d in zip(cols, step):
            x[i] -= d
        dual = [v - d for v, d in zip(dual, step[n:])]
    # For F = gradient of the Lagrangian in primal and dual variables, H = F'.
    # The two inertia bounds give ||H^-1||_2 <= 1/gap. Only the cubic terms
    # lambda*x_i*x_j change H, in six entries each. On the ball of this radius
    # around the candidate, y -> y - H^-1 F(y) therefore contracts by at most
    # 1/2 and moves the center by at most radius/4. It has a root in the ball.
    # H there has the same inertia (n positive, m negative), hence independent
    # active gradients and positive curvature on their common tangent space.
    gap = Q(float(min(abs(np.linalg.eigvalsh(np.array(h, float)))))) / 2
    if not gap:
        raise _Unproven
    radius = 4 * sum(map(abs, g)) / gap
    change = sum(6 * abs(c) for row in active for _, _, c in row.products)
    if radius * change >= gap / 2 or radius > 1e-12:
        raise _Unproven
    _positive(h, 1, gap, n, deadline)
    _positive(h, -1, gap, len(active), deadline)
    if any(x[i] <= radius for i in weights):
        raise _Unproven
    wrong = [row for row, v in zip(active, dual) if row.sign * v < -radius]
    if wrong:
        raise _WrongSign(wrong)
    if any(row.sign and row.sign * v <= radius for row, v in zip(active, dual)):
        raise _Unproven
    for row in rows:
        err = sum(abs(c) for c in row.linear.values()) + sum(
            abs(c) * (abs(x[i]) + abs(x[j]) + radius) for i, j, c in row.products
        )
        if row not in active and row.sign and row.sign * row.value(x) <= radius * err:
            raise _Unproven
        if not row.sign and abs(row.value(x)) + radius * err > min(1, err) * Q(1, 10**13):
            raise _Unproven
    return dual


def prove(problem: OptimizationProblem, result: SolveResult, deadline: float) -> SolveResult | None:
    """Called after the linear proof found a nonlinear constraint."""
    if (
        problem.problem_type != ProblemType.NLP
        or len(result.primal) != problem.num_vars
        or not all(map(math.isfinite, result.primal))
    ):
        return None
    limit = int(problem.options.get("iterlim", 100000)) // 20
    steps = min(6, limit)
    if steps < 1 or deadline - time.perf_counter() < 0.5:
        return None
    model, rows, weights = _normalize(problem)
    x = model.bounded(result.primal)
    scale = sum(c * x[i] for i, c in weights.items())
    for i in weights:
        x[i] /= scale
    cols = sorted(
        set(model.slopes)
        | set(model.squares)
        | {i for row in rows for i in row.linear}
        | {i for row in rows for a, b, _ in row.products for i in (a, b)}
    )
    n = len(cols)
    largest = max(weights, key=lambda i: x[i] / Q(problem.variables[i].upper))
    active = _independent(rows)
    for row in rows:
        if not row.sign:
            continue
        # A lower bound on a ratio can bind only against the largest share of an upper bound.
        pair = row.row < 0 and len(row.linear) == 2
        if pair and row.linear.get(largest, 0) >= 0:
            continue
        if abs(row.value(x)) < (0.005 if pair else 1e-5):
            active.append(row)
    if len(active) > n or time.perf_counter() >= deadline:
        raise _Unproven
    start, before = x.copy(), result.iterations
    try:
        dual = _stationary_point(model, weights, rows, active, cols, x, result, steps, deadline)
    except _WrongSign as invalid:
        # A small coefficient can make a slack look small far from a bound.
        # Try once without those inequalities. They must now hold strictly
        # throughout the new enclosure, just like every other inactive row.
        steps = min(6, limit - (result.iterations - before))
        if steps < 1:
            raise
        active = [row for row in active if row not in invalid.rows]
        x = start
        dual = _stationary_point(model, weights, rows, active, cols, x, result, steps, deadline)
    # Choose the original scale if possible. Both ends of the interval
    # coincide when a pair of opposite bounds is active.
    scale = min(
        max(scale, max(Q(problem.variables[i].lower) / x[i] for i in weights)),
        min(Q(problem.variables[i].upper) / x[i] for i in weights),
    )
    for i in weights:
        x[i] *= scale
    x[model.col] = model.objective(x)

    primal = list(map(float, x))
    duals = [0.0] * problem.num_eqs
    duals[model.home] = float(1 / model.factor)
    reduced = [Q(0)] * problem.num_vars
    for row, value in zip(active, dual):
        if row.row >= 0:
            duals[row.row] = float(model.sign * value)
        elif row.sign:
            for i, c in row.linear.items():
                reduced[i] += model.sign * value * c / (scale if i in weights else 1)
    costs = list(map(float, reduced))
    _check_output(model, rows, weights, cols, primal, duals, costs)
    levels = [eq.eval_residual(primal)[0] + eq.rhs for eq in problem.equations]
    if time.perf_counter() >= deadline or not all(map(math.isfinite, levels)):
        return None
    return replace(
        result,
        solve_status=SolveStatus.NORMAL_COMPLETION,
        model_status=ModelStatus.LOCALLY_OPTIMAL,
        objective_value=primal[model.col],
        primal=primal,
        duals=duals,
        reduced_costs=costs,
        equation_levels=levels,
        degenerate=True,
        message=f"{result.message}; then confirmed a local minimum in normalized variables",
    )


def _check_output(
    model: _Model,
    rows: list[_Constraint],
    weights: dict[int, Q],
    cols: list[int],
    primal: list[float],
    duals: list[float],
    costs: list[float],
) -> None:
    """Check feasibility and stationarity again on the rounded numbers in the original units."""
    x = list(map(Q, primal))
    if any(not v.lower <= x[v.col] <= v.upper for v in model.variables):
        raise _Unproven
    for v, cost in zip(model.variables, costs):
        if cost:
            bound = v.lower if model.sign * cost > 0 else v.upper
            if abs(Q(cost) * (x[v.col] - Q(bound))) > Q(1, 10**9):
                raise _Unproven
    if abs(model.objective(x) - x[model.col]) > Q(1, 10**9):
        raise _Unproven
    scale = sum(c * x[i] for i, c in weights.items())
    for i in weights:
        x[i] /= scale
    actual = [row for row in rows if row.row >= 0]
    lam = [model.sign * Q(duals[row.row]) for row in actual]
    for row, multiplier in zip(actual, lam):
        value = row.value(x)
        if max(abs(value) if not row.sign else -row.sign * value, abs(value * multiplier)) > Q(1, 10**9):
            raise _Unproven
    objective_price = Q(duals[model.home]) * model.factor
    if abs(1 - objective_price) > Q(1, 10**9):
        raise _Unproven
    g, _ = _system(model, actual, cols, x, lam)
    gradient = dict(zip(cols, g))
    for col, cost in model.costs(x).items():
        gradient[col] += (objective_price - 1) * cost
    # Chain rule for u -> u/D(u).
    along = sum(x[i] * gradient[i] for i in weights)
    for i, c in weights.items():
        gradient[i] = (gradient[i] - c * along) / scale
    if any(abs(slope - model.sign * Q(costs[i])) > Q(1, 10**8) for i, slope in gradient.items()):
        raise _Unproven
