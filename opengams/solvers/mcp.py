"""Built-in solver for mixed complementarity problems (MCP), without dependencies.

Finds x in [l, u] such that for every row F_i = lhs - rhs and its variable: F_i = 0, or F_i > 0 and x_i = l_i,
or F_i < 0 and x_i = u_i. The method is a semismooth Newton method: complementarity is written with the
Fischer-Burmeister function phi(a, b) = a + b - sqrt(a^2 + b^2), which is zero exactly if a, b >= 0 and
a*b = 0, and the sum of squares of phi is reduced along Newton or Levenberg-Marquardt steps inside the bounds.
Once the variables at a bound are known, Newton steps on the remaining equations give an exact solution.

Only ``complementarity_failures`` on the unscaled problem decides whether a point is a solution.
"""

from __future__ import annotations

import heapq
import itertools
import math
import random
import time
from dataclasses import replace
from typing import Optional

from opengams.errors import OpenGAMSError
from opengams.ir import (
    EqSense,
    ModelStatus,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    accurate_residual,
    complementarity_failures,
    exact_residual,
    exact_row,
    misjudged_rows,
    is_undecided,
    solves_mcp,
    written_gradient,
)
from opengams.lang.precise import middle
from opengams.solvers.base import SolverBackend

Row = dict[int, float]

_STEPS = 200  # Newton steps per starting point
_EVALUATION_ERRORS = (OpenGAMSError, ArithmeticError, ValueError)


class Interrupted(Exception):
    """The iteration or time limit was reached."""

    def __init__(self, status: SolveStatus) -> None:
        super().__init__(status.name)
        self.status = status


def start_point(problem: OptimizationProblem) -> list[float]:
    return [min(max(v.initial, v.lower), v.upper) for v in problem.variables]


def mcp_result(
    problem: OptimizationProblem, solver: str, x: list[float], failure: SolveStatus, iterations: int, message: str,
    started: float,
) -> SolveResult:
    """Certify x, or report ``failure``; with levels and marginals as GAMS defines them for an MCP.

    The marginal of a variable is F of its row, and that of an equation the level of its variable. Unmatched
    rows and free variables belong together in any order, so report them in declaration and label order.
    """
    failures = complementarity_failures(problem, x)
    result = SolveResult(
        solver, SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL, primal=x, iterations=iterations, message=message)
    if failures != []:
        result.solve_status = failure
        result.model_status = (
            ModelStatus.LOCALLY_INFEASIBLE if failure == SolveStatus.NORMAL_COMPLETION
            else ModelStatus.INTERMEDIATE_INFEASIBLE)
        if failures:
            result.message += f"; {len(failures)} condition(s) fail, the worst: {max(failures)[1]}"
            if is_undecided(problem, x):
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                result.message += (
                    "; whether this is a solution cannot be shown to 1e-6, because terms are too large or cancel, or a "
                    "function jumps: scale the model")
    matched = {eq.pair_col for eq in problem.equations}
    columns = problem.mcp_columns or range(problem.num_vars)
    rest = (j for j in columns if j not in matched and problem.variables[j].lower != problem.variables[j].upper)
    result.reduced_costs = [0.0] * problem.num_vars
    for eq in problem.equations:
        try:
            value = exact_residual(eq, x)
            if value is None:
                value = eq.eval_residual(x)[0]
        except _EVALUATION_ERRORS:
            value = math.nan
        col = eq.pair_col if eq.pair_col >= 0 else next(rest)
        result.reduced_costs[col] = value
        result.equation_levels.append(value + eq.rhs)
        result.duals.append(x[col])
    result.solve_time = time.perf_counter() - started
    return result


def solve_sparse(rows: list[Row], rhs: list[float], deadline: float = math.inf) -> Optional[list[float]]:
    """Solve a sparse square system by Gaussian elimination; None if it is singular to working precision.

    A pivot is at least a tenth of the largest entry in its row, which bounds the growth of the other entries.
    """
    rows = [dict(row) for row in rows]
    b = list(rhs)
    columns: dict[int, set[int]] = {}
    for i, row in enumerate(rows):
        for j in row:
            columns.setdefault(j, set()).add(i)
    lengths: dict[int, set[int]] = {}  # open rows by their number of entries
    for i, row in enumerate(rows):
        lengths.setdefault(len(row), set()).add(i)
    done: list[tuple[int, int]] = []
    while len(done) < len(rows):
        if len(done) % 64 == 0 and time.perf_counter() > deadline:
            raise Interrupted(SolveStatus.RESOURCE_INTERRUPT)
        # Markowitz: of a few short rows, take the pivot that can fill in the least
        shortest = heapq.nsmallest(3, (size for size, members in lengths.items() if members))
        best: Optional[tuple[int, int, int]] = None
        for i in itertools.islice(itertools.chain.from_iterable(lengths[size] for size in shortest), 6):
            largest = max(map(abs, rows[i].values()), default=0.0)
            if not 1e-13 < largest < math.inf:
                return None
            fill, col = min((len(columns[j]) - 1, j) for j, a in rows[i].items() if abs(a) >= 0.1 * largest)
            candidate = (fill * (len(rows[i]) - 1), i, col)
            if best is None or candidate < best:
                best = candidate
        assert best is not None
        _, i, col = best
        row = rows[i]
        lengths[len(row)].discard(i)
        done.append((i, col))
        for j in row:
            columns[j].discard(i)
        pivot = row[col]
        for k in list(columns[col]):
            other = rows[k]
            lengths[len(other)].discard(k)
            factor = other.pop(col) / pivot
            for j, a in row.items():
                if j == col:
                    continue
                if j in other:
                    other[j] -= factor * a
                else:
                    other[j] = -factor * a
                    columns[j].add(k)
            b[k] -= factor * b[i]
            lengths.setdefault(len(other), set()).add(k)
        columns[col].clear()
    x = [0.0] * len(rows)
    for i, col in reversed(done):
        x[col] = (b[i] - sum(a * x[j] for j, a in rows[i].items() if j != col)) / rows[i][col]
    return x if all(map(math.isfinite, x)) else None


def _fischer(a: float, b: float) -> tuple[float, float, float]:
    """phi(a, b) and an element of its generalized gradient."""
    if a == math.inf:
        return b, 0.0, 1.0
    size = math.hypot(a, b)
    if size == 0.0:
        return 0.0, 1.0 - math.sqrt(0.5), 1.0 - math.sqrt(0.5)
    # a + b - size loses all digits if one of them is large and positive
    value = 2.0 * a * b / (a + b + size) if a + b > 0.0 else a + b - size
    return value, 1.0 - a / size, 1.0 - b / size


class _Point:
    """F, its scaled Jacobian, and the Fischer-Burmeister residual at one point."""

    __slots__ = ("x", "f", "jac", "phi", "da", "db", "merit")


class _Newton:
    """The unfixed part of a problem, with steps in units of col_scale and f = F * row_scale.

    Points stay unscaled: bounds are met exactly, and a small interval far from 0 loses no digits.
    """

    def __init__(self, problem: OptimizationProblem, deadline: float, iterlim: int) -> None:
        self.problem = problem
        self.deadline = deadline
        self.iterlim = iterlim
        self.iterations = 0
        self.start = start_point(problem)  # fixed variables keep these values
        self.cols = [v.col for v in problem.variables if v.lower != v.upper]
        self.n = len(self.cols)
        self.place = {col: k for k, col in enumerate(self.cols)}
        by_col = {eq.pair_col: eq for eq in problem.equations}
        # Free columns take the unmatched rows in any order: none of them has a sign
        rest = iter([eq for eq in problem.equations if eq.pair_col < 0])
        self.rows = [by_col.get(col) or next(rest) for col in self.cols]
        self.col_scale = [1.0] * self.n
        self.row_scale = [1.0] * self.n
        self.low = [problem.variables[col].lower for col in self.cols]
        self.up = [problem.variables[col].upper for col in self.cols]
        self.best: tuple[float, list[float]] = (math.inf, self.start)
        self.polished = self.start
        # Whether the rows lost constants when they were generated, and only the equations as written are right
        self.exact = self._loses_constants() or bool(misjudged_rows(problem, self.start, rounding=False))
        self.slopes = self._exact_slopes() if self.exact else {}
        # Proximal term: weight * (x - center) / col_scale is added to the matched rows
        self.weight = 0.0
        self.center = [0.0] * self.n

    def _loses_constants(self) -> bool:
        for eq in self.rows:
            try:
                value, exact = accurate_residual(eq, self.start)[0], exact_residual(eq, self.start)
            except _EVALUATION_ERRORS:
                continue
            if exact is not None and abs(value - exact) > 1e-9:
                return True
        return False

    def _exact_slopes(self) -> dict[int, dict[int, float]]:
        """The coefficients of the linear rows as written, by the position of the row."""
        fixed = {v.col: v.lower for v in self.problem.variables if v.lower == v.upper}
        out: dict[int, dict[int, float]] = {}
        for n, eq in enumerate(self.rows):
            row = exact_row(eq, fixed) if eq.nl_node is None and eq.nl_eval is None else None
            slopes = {col: middle(factor) for col, factor in row[1].items() if col >= 0} if row is not None else {}
            if slopes and None not in slopes.values():
                out[n] = slopes  # type: ignore[assignment]
        return out

    def full(self, x: list[float]) -> list[float]:
        """The point with the fixed variables."""
        out = list(self.start)
        for value, col in zip(x, self.cols):
            out[col] = value
        return out

    def raw(self, x: list[float]) -> Optional[tuple[list[float], list[Row]]]:
        """Unscaled F and its gradients, or None where they are undefined."""
        values, grads = [], []
        x = self.full(x)
        try:
            for n, eq in enumerate(self.rows):
                value, grad = accurate_residual(eq, x)
                grad = self.slopes.get(n, grad)
                if self.exact:
                    if eq.nl_node is not None:
                        written = written_gradient(eq, x)
                        if written is not None:
                            grad = written
                    exact = exact_residual(eq, x)
                    value = value if exact is None else exact
                if not (math.isfinite(value) and all(map(math.isfinite, grad.values()))):
                    return None
                values.append(value)
                grads.append({self.place[col]: g for col, g in grad.items() if col in self.place and g != 0.0})
        except _EVALUATION_ERRORS:
            return None
        return values, grads

    def scale(self, x: list[float], balance: bool) -> bool:
        """Choose scales at x: columns by the size of x, or so that the Jacobian is balanced."""
        found = self.raw(x)
        if found is None:
            return False
        _, grads = found
        self.col_scale = [
            min(abs(v) if 1e-6 < abs(v) else 1.0, 1e9, up - lo) for v, lo, up in zip(x, self.low, self.up)]
        for _ in range(10 if balance else 1):
            self.row_scale = [
                1.0 / max(max((abs(g) * self.col_scale[j] for j, g in row.items()), default=1.0), 1e-300) for row in grads]
            if balance:
                largest = [0.0] * self.n
                for scale, row in zip(self.row_scale, grads):
                    for j, g in row.items():
                        largest[j] = max(largest[j], abs(g) * self.col_scale[j] * scale)
                self.col_scale = [s / math.sqrt(m) if m > 0.0 else s for s, m in zip(self.col_scale, largest)]
        return True

    def at(self, x: list[float]) -> Optional[_Point]:
        found = self.raw(x)
        if found is None:
            return None
        values, grads = found
        p = _Point()
        p.x = x
        p.f = [v * s for v, s in zip(values, self.row_scale)]
        p.jac = [{j: g * self.col_scale[j] * s for j, g in row.items()} for row, s in zip(grads, self.row_scale)]
        if self.weight:
            for k, eq in enumerate(self.rows):
                if eq.pair_col >= 0:
                    p.f[k] += self.weight * (x[k] - self.center[k]) / self.col_scale[k]
                    p.jac[k][k] = p.jac[k].get(k, 0.0) + self.weight
        p.phi, p.da, p.db = [], [], []
        for k, f in enumerate(p.f):
            # low <= x <= up is phi(x - low, -phi(up - x, -f)) = 0, where an infinite distance drops out
            inner, upper_a, upper_b = _fischer((self.up[k] - x[k]) / self.col_scale[k], -f)
            value, a, b = _fischer((x[k] - self.low[k]) / self.col_scale[k], -inner)
            p.phi.append(value)
            p.da.append(a + b * upper_a)
            p.db.append(b * upper_b)
        p.merit = 0.5 * sum(v * v for v in p.phi)
        return p if math.isfinite(p.merit) else None

    def count(self) -> None:
        if self.iterations >= self.iterlim:
            raise Interrupted(SolveStatus.ITERATION_INTERRUPT)
        if time.perf_counter() > self.deadline:
            raise Interrupted(SolveStatus.RESOURCE_INTERRUPT)
        self.iterations += 1

    def move(self, x: list[float], d: list[float], t: float = 1.0) -> list[float]:
        """The point x + t*d in the units of the columns, moved into the bounds."""
        return [min(max(v + t * s * c, lo), up)
                for v, s, c, lo, up in zip(x, d, self.col_scale, self.low, self.up)]

    def _system(self, p: _Point) -> list[Row]:
        rows = []
        for k, jac in enumerate(p.jac):
            row = {j: p.db[k] * g for j, g in jac.items()} if p.db[k] else {}
            if p.da[k]:
                row[k] = row.get(k, 0.0) + p.da[k]
            rows.append(row)
        return rows

    def _damped(self, rows: list[Row], gradient: list[float], damping: float) -> Optional[list[float]]:
        """Levenberg-Marquardt step (J'J + damping I) d = -gradient."""
        normal: list[Row] = [{k: damping} for k in range(self.n)]
        for row in rows:
            for i, a in row.items():
                target = normal[i]
                for j, b in row.items():
                    target[j] = target.get(j, 0.0) + a * b
        return solve_sparse(normal, [-g for g in gradient], self.deadline)

    def search(self, p: _Point, d: list[float], gradient: list[float], reference: float) -> Optional[_Point]:
        """Backtrack along the path clamp(x + t d) until the merit falls enough below ``reference``."""
        t = 1.0
        while t > 1e-10:
            x = self.move(p.x, d, t)
            slope = sum(g * (new - old) / c for g, new, old, c in zip(gradient, x, p.x, self.col_scale))
            if x == p.x:
                return None
            if slope < 0.0:
                trial = self.at(x)
                if trial is not None and trial.merit <= reference + 1e-4 * slope:
                    return trial
            t *= 0.5
        return None

    def polish(self, p: _Point) -> Optional[list[float]]:
        """Newton steps on the rows that are not decided by a bound; a certified solution or None."""
        x, solution, last = p.x, None, math.inf
        for _ in range(12):
            q = self.at(x)
            if q is None:
                return solution
            rows, rhs, worst = [], [], 0.0
            at_bound: dict[int, float] = {}
            for k, f in enumerate(q.f):
                goal = min(max(x[k] - f * self.col_scale[k], self.low[k]), self.up[k])
                step = (goal - x[k]) / self.col_scale[k]
                worst = max(worst, abs(step))
                if goal in (self.low[k], self.up[k]):
                    rows.append({k: 1.0})
                    rhs.append(step)
                    at_bound[k] = goal
                else:
                    rows.append(q.jac[k])
                    rhs.append(-f)
            if solution is not None and worst >= last:
                return solution
            self.polished = self.full(x)
            if solves_mcp(self.problem, self.full(x)):
                solution, last = self.full(x), worst
                if worst == 0.0:
                    return solution
            elif solution is not None or not worst < 1e3:
                return solution
            try:
                self.count()
            except Interrupted:
                if solution is not None:
                    return solution
                raise
            d = solve_sparse(rows, rhs, self.deadline)
            if d is None:
                gradient = [0.0] * self.n
                for row, b in zip(rows, rhs):
                    for j, a in row.items():
                        gradient[j] -= a * b
                d = self._damped(rows, gradient, 1e-10)
                if d is None:
                    return solution
            x = self.move(x, d)
            for k, bound in at_bound.items():  # without the rounding of the step
                x[k] = bound
        return solution

    def descend(self, x: list[float], steps: int = _STEPS) -> tuple[Optional[list[float]], Optional[_Point]]:
        """Reduce the merit from x: a certified solution or None, and the last point."""
        p = self.at(x)
        if p is None:
            return None, None
        history = [p.merit]
        polished = math.inf
        for _ in range(steps):
            if not self.weight:
                if p.merit < self.best[0]:
                    self.best = (p.merit, self.full(p.x))
                if p.merit < min(1e-2 * self.n, 1e-2 * polished):
                    polished = p.merit
                    if solution := self.polish(p):
                        return solution, p
                    if is_undecided(self.problem, self.polished):
                        self.best = (0.0, self.polished)
                        raise Interrupted(SolveStatus.TERMINATED_BY_SOLVER)
            if p.merit < 1e-28:
                break
            self.count()
            rows = self._system(p)
            gradient = [0.0] * self.n
            for row, value in zip(rows, p.phi):
                for j, a in row.items():
                    gradient[j] += a * value
            d = solve_sparse(rows, [-v for v in p.phi], self.deadline)
            # Newton steps may let the merit rise for a while, which keeps them out of narrow valleys
            new = self.search(p, d, gradient, max(history[-4:])) if d is not None else None
            if new is None:
                d = self._damped(rows, gradient, min(1.0, math.sqrt(2.0 * p.merit)) * 1e-2)
                new = self.search(p, d, gradient, p.merit) if d is not None else None
            if new is None:
                new = self.search(p, [-g for g in gradient], gradient, p.merit)
            if new is None:
                break
            p = new
            history.append(p.merit)
            if len(history) > 30 and min(history[-30:]) > 0.99 * min(history[:-30]):
                break
        if not self.weight and p.merit < self.best[0]:
            self.best = (p.merit, self.full(p.x))
        return None, p

    def proximal(self, x: list[float]) -> Optional[list[float]]:
        """Follow the solutions of better behaved problems, F + weight * (x - center), as the weight vanishes."""
        for power in range(1, 9):
            self.weight, self.center = 10.0 ** (1 - power), x
            try:
                p = self.descend(self.center, 50)[1]
            finally:
                self.weight = 0.0
            if p is None or p.merit > 1e-8:
                return None
            x = p.x
        return self.descend(x)[0]

    def starts(self) -> list[tuple[list[float], bool]]:
        """Starting points and how to scale there: the levels of the model first, then points around them."""
        rng = random.Random(0)
        start = [self.start[col] for col in self.cols]
        out = [(start, False), (start, True)]
        for size in (0.1, 1.0, 1.0, 10.0):
            x = list(start)
            for k, (lo, up) in enumerate(zip(self.low, self.up)):
                step = size * max(1.0, abs(x[k])) * rng.uniform(-1.0, 1.0)
                if lo > -math.inf or up < math.inf:  # move off the bound
                    step = abs(step) if lo > -math.inf else -abs(step)
                x[k] = min(max(x[k] + step, lo), up)
                if up - lo < abs(step):  # the step would always end at the same bound
                    x[k] = rng.choice((lo, up, rng.uniform(lo, up)))
            out.append((x, size == 1.0))
        return out

    def solve(self) -> Optional[list[float]]:
        if self.n == 0:
            return None
        for x, balance in self.starts():
            if not self.scale(x, balance):
                continue
            solution, _ = self.descend(x)
            if solution is None:
                solution = self.proximal(x)
            if solution is not None:
                return solution
        return None


class SemismoothMCPSolver(SolverBackend):
    name = "mcp"
    description = "Built-in semismooth Newton solver for complementarity problems and square systems (small and medium)"
    supported_types = certifies = (ProblemType.MCP, ProblemType.CNS)

    def _solve_cns(self, problem: OptimizationProblem) -> SolveResult:
        """The equations alone are an MCP in free variables. Bounds and inequalities only judge its solution."""
        start = start_point(problem)
        free = [
            v if v.lower == v.upper else replace(v, lower=-math.inf, upper=math.inf, initial=start[v.col])
            for v in problem.variables]
        rows = [replace(eq, row=n) for n, eq in enumerate(eq for eq in problem.equations if eq.sense == EqSense.EQ)]
        result = self.solve(replace(problem, problem_type=ProblemType.MCP, variables=free, equations=rows))
        result.reduced_costs, result.duals, result.equation_levels = [], [], []
        if not result.primal:
            return result
        for eq in problem.equations:
            try:
                result.equation_levels.append(eq.eval_residual(result.primal)[0] + eq.rhs)
            except _EVALUATION_ERRORS:
                result.equation_levels.append(math.nan)  # and no solution, see below
        if not result.is_optimal:
            return result
        failures = complementarity_failures(problem, result.primal)
        if not failures and failures is not None:
            result.model_status = ModelStatus.SOLVED
            return result
        worst, why = max(failures or [(math.inf, "An equation is undefined at the solution of the others")])
        result.message = f"The solution of the equations is not one of the model: {why}"
        if worst == math.inf:
            result.solve_status, result.model_status = SolveStatus.EVALUATION_ERROR, ModelStatus.ERROR_UNKNOWN
        elif is_undecided(problem, result.primal):
            result.solve_status, result.model_status = (
                SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL)
        else:
            result.model_status = ModelStatus.LOCALLY_INFEASIBLE
        return result

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if problem.problem_type == ProblemType.CNS:
            for v in problem.variables:
                if v.lower > v.upper:
                    return SolveResult(
                        self.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE,
                        message=f"Conflicting variable bounds on {v.full_name}: [{v.lower}, {v.upper}]")
            return self._solve_cns(problem)
        started = time.perf_counter()
        x = start_point(problem)
        for v in problem.variables:
            if v.lower > v.upper:
                return SolveResult(
                    self.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE,
                    message=f"Conflicting variable bounds on {v.full_name}: [{v.lower}, {v.upper}]")
        if solves_mcp(problem, x):
            return mcp_result(problem, self.name, x, SolveStatus.NORMAL_COMPLETION, 0, "The start is a solution", started)
        newton = _Newton(
            problem, started + float(problem.options.get("reslim", 60.0)),  # type: ignore[arg-type]
            int(problem.options.get("iterlim", 100000)))  # type: ignore[call-overload]
        failure, message = SolveStatus.NORMAL_COMPLETION, "No solution found from any starting point"
        solution = None
        try:
            solution = newton.solve()
            if solution is None and newton.best[0] == math.inf:
                failure, message = SolveStatus.EVALUATION_ERROR, "The equations are undefined at every starting point"
        except Interrupted as stop:
            failure, message = stop.status, stop.status.name.replace("_", " ").capitalize()
        if solution is not None:
            message = "Solution found"
        return mcp_result(
            problem, self.name, solution or newton.best[1], failure, newton.iterations, message, started)
