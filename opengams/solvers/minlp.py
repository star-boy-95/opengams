"""Built-in branch and bound for MINLP and MIQCP models.

Two things are kept apart. A local NLP solver (IPOPT if installed, else auglag) finds good points: it solves the
relaxation of each node and, with the integers fixed, the continuous rest. It proves nothing. What is called optimal or
infeasible rests on linear bounds of the equations as written that hold on the whole box of a node (``relaxation.py``),
combined by the multipliers of an LP in rational arithmetic. For convex models they are as sharp as the relaxation.
Where they leave a gap, as for most nonconvex models, the best point found is reported as an integer solution only.
"""

from __future__ import annotations

import heapq
import math
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Optional, Sequence, Union

from opengams.errors import OpenGAMSError, SolverError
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
    _slack_unless_different,
    exact_residual,
    verify_primal_feasibility,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.external import HiGHSSolver
from opengams.solvers.ipopt import IPOPTSolver, _equation_level
from opengams.solvers.mip import BranchAndBoundMIPSolver
from opengams.solvers.nlp import AugmentedLagrangianNLPSolver, _find_eliminable_obj_eq
from opengams.solvers.relaxation import (
    INF,
    ROW_TOLERANCE,
    Box,
    Infeasible,
    Line,
    Relaxation,
    rows_of,
    tighten,
)
from opengams.solvers.simplex import SimplexLPSolver

FEAS_TOL = 1e-6
INT_TOL = 1e-6
PROOF_TOL = 1e-6  # accuracy of a nonlinear optimum, relative to the size of the objective without its constant
CORRECTIONS = 20  # of multipliers, each of which may bring up another column, or a cut that does not fit
MAX_LEVEL = 100  # shortcut: no bound if more unbounded columns need a correction; sparse elimination would allow more
MAX_DIRECTIONS = 20
REACH = 1e3
CUT_ROUNDS = 30  # as long as they help
NLP_ITERATIONS = 1000  # auglag needs a few hundred, or stalls

_INTERRUPTS = (SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT)
_ERRORS = (ArithmeticError, ValueError, RecursionError)
_Cut = tuple[EqSense, Line]


def _has_valid_sign(sense: EqSense, weight: Union[float, Fraction]) -> bool:
    """Whether weight*cut is not positive where the cut holds."""
    return sense == EqSense.EQ or (weight > 0) == (sense == EqSense.LE)


def _solve_exactly(rows: list[tuple[list[Fraction], Fraction]]) -> Optional[list[Fraction]]:
    """A solution of linear equations, given as coefficients and right side, that uses the first columns it can."""
    size = len(rows[0][0])
    solved: list[tuple[int, list[Fraction], Fraction]] = []
    for coefficients, value in rows:
        row = list(coefficients)
        for pivot, other, right in solved:
            if factor := row[pivot]:
                row = [a - factor * b if b else a for a, b in zip(row, other)]
                value -= factor * right
        found = next((k for k, a in enumerate(row) if a), None)
        if found is None:
            if value:
                return None
            continue
        scale = row[found]
        solved.append((found, [a / scale if a else a for a in row], value / scale))
    solution = [Fraction(0)] * size
    for pivot, row, value in reversed(solved):
        solution[pivot] = value - sum(a * b for a, b in zip(row, solution) if a and b)
    return solution


@dataclass
class _Incumbent:
    value: float  # to be minimized
    x: list[float]
    result: Optional[SolveResult]  # of the NLP with fixed integers


@dataclass(order=True)
class _Node:
    bound: float  # proven: nothing in the box is better
    estimate: float  # local optimum of the relaxation of the parent
    order: int
    box: Box
    start: list[float]


class BranchAndBoundMINLPSolver(SolverBackend):
    name = "minlp"
    description = "Built-in branch and bound for MINLP and MIQCP (relaxations by IPOPT or auglag, bounds proven separately)"
    supported_types = (ProblemType.MINLP, ProblemType.MIQCP)
    is_builtin = True

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if problem.is_linear:
            result = BranchAndBoundMIPSolver().solve(replace(problem, problem_type=ProblemType.MIP))
            result.message = f"The model is linear, solved as MIP: {result.message}"
            return result
        return _Search(problem).run()


class _Search:
    def __init__(self, problem: OptimizationProblem) -> None:
        self.started = time.perf_counter()
        self.problem = problem
        options = problem.options
        self.deadline = self.started + float(options.get("reslim", 60.0))  # type: ignore[arg-type]
        self.iterlim = int(options.get("iterlim", 100000))  # type: ignore[call-overload]
        self.nodlim = max(1, int(options.get("nodlim", 10000)))  # type: ignore[call-overload]
        self.optca = float(options.get("optca", 1e-9))  # type: ignore[arg-type]
        self.optcr = float(options.get("optcr", 1e-6))  # type: ignore[arg-type]
        self.sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        self.goal = problem.objective_col
        self.integers = frozenset(v.col for v in problem.variables if v.var_type in (VarType.BINARY, VarType.INTEGER))
        self.free = [v.col for v in problem.variables if v.lower < v.upper and v.col not in self.integers and v.col != self.goal]
        self.solvers: list[SolverBackend] = [AugmentedLagrangianNLPSolver()]
        if IPOPTSolver().is_available():
            self.solvers.insert(0, IPOPTSolver())
        self.lp_solvers: list[SolverBackend] = [SimplexLPSolver()]
        if HiGHSSolver().is_available():
            self.lp_solvers.insert(0, HiGHSSolver())
        self.objective_row, self.objective_factor, _ = _find_eliminable_obj_eq(problem)

        self.best: Optional[_Incumbent] = None
        self.open: list[_Node] = []
        self.floor = INF  # the least bound of the nodes that are done without being infeasible
        self.offset = 0.0  # constant of the objective
        self.width = INF  # range of the objective at the root
        self.order = 0
        self.nodes = self.iterations = 0
        self.heuristic = False  # a gap remains anyway, so nodes are dropped by what the local solver says
        self.unresolved: Optional[ModelStatus] = None  # why a node without a solution is not known to be infeasible
        self.solved: dict[tuple[float, ...], tuple[list[float], Optional[SolveResult]]] = {}

    # -- limits and tolerances --------------------------------------------------

    def expired(self) -> bool:
        return time.perf_counter() >= self.deadline

    @property
    def is_stopped(self) -> bool:
        return self.expired() or self.iterations >= self.iterlim

    @property
    def interrupt(self) -> Optional[SolveStatus]:
        if self.expired() or self.nodes >= self.nodlim:
            return SolveStatus.RESOURCE_INTERRUPT
        return SolveStatus.ITERATION_INTERRUPT if self.is_stopped else None

    @property
    def scale(self) -> float:
        """The size of the objective: neither its constant nor a tiny range may hide a gap, but rounding is none."""
        if self.best is None:
            return min(1.0, self.width or 1.0)
        value = abs(self.sign * self.best.value - self.offset)
        rounding = 1e-13 * value + 4.0 * math.ulp(self.best.value)
        return max(min(max(1.0, value), self.width or 1.0), rounding / PROOF_TOL)

    def good_enough(self, bound: float) -> bool:
        """Whether the bound shows that nothing better than the incumbent, by optca and optcr, is left."""
        if self.best is None:
            return False
        value = self.best.value
        return bound >= value - max(self.optca, self.optcr * abs(value), 1e-3 * PROOF_TOL * self.scale)

    # -- search -------------------------------------------------------------------

    def prepare(self) -> Optional[SolveResult]:
        """Set up the root node. Returns a result if the bounds already contradict each other."""
        box = Box([v.lower for v in self.problem.variables], [v.upper for v in self.problem.variables], self.integers)
        for v in self.problem.variables:
            if v.col in self.integers:
                unit = (0.0, 1.0) if v.var_type == VarType.BINARY else (-INF, INF)
                low, high = max(v.lower, unit[0]), min(v.upper, unit[1])
                box.low[v.col] = float(math.ceil(low - 1e-9)) if math.isfinite(low) else low
                box.high[v.col] = float(math.floor(high + 1e-9)) if math.isfinite(high) else high
            if box.low[v.col] > box.high[v.col]:
                return self.finish(ModelStatus.INTEGER_INFEASIBLE if self.integers else ModelStatus.INFEASIBLE,
                                   f"Conflicting bounds on {v.full_name}: [{v.lower}, {v.upper}]")
        self.rows = rows_of(self.problem.equations, self.problem.variables)
        if self.objective_row is not None:
            name = self.problem.equations[self.objective_row].full_name
            for row in self.rows:
                if row.name == name and row.form.lin.get(self.goal):
                    with suppress(OverflowError):
                        self.offset = -float(row.form.const / row.form.lin[self.goal])
        self.root = box
        return None

    def run(self) -> SolveResult:
        if (failed := self.prepare()) is not None:
            return failed
        box = self.root
        start = [min(max(v.initial, low), high) for v, low, high in zip(self.problem.variables, box.low, box.high)]
        self.push(_Node(-INF, -INF, 0, box, start))
        while self.open and self.interrupt is None:
            # Straight down to a first solution, then the most promising node
            node = self.open.pop() if self.best is None else heapq.heappop(self.open)
            if self.good_enough(node.bound):
                self.floor = min(self.floor, node.bound)
                continue
            self.nodes += 1
            had_none = self.best is None
            try:
                if self.process(node):
                    return self.finish(ModelStatus.UNBOUNDED, "The objective is unbounded for fixed integer variables")
            except Infeasible:
                pass
            if had_none and self.best is not None:
                heapq.heapify(self.open)
        return self.conclude()

    def push(self, node: _Node) -> None:
        if self.best is None:
            self.open.append(node)
        else:
            heapq.heappush(self.open, node)

    def narrowed(self, box: Box) -> Box:
        """What is left of the box if only better points than the incumbent count.

        Points that are a little worse count, too. Else little more than rounding would be left around an optimum.
        """
        box = box.copy()
        if self.best is not None:
            value = self.sign * (self.best.value + 1e-3 * self.scale + 1e-9 * abs(self.best.value))
            box.restrict(self.goal, (-INF, value) if self.sign > 0 else (value, INF))
        tighten(self.rows, box, 20 if self.nodes == 1 else 5, self.expired)
        return box

    def process(self, node: _Node) -> bool:
        """Search one node; raises ``Infeasible`` if it is proven to have nothing better. True if it is unbounded."""
        box = self.narrowed(node.box)
        if self.nodes == 1:
            self.width = max(0.0, box.high[self.goal] - box.low[self.goal] - 2.0 * ROW_TOLERANCE)
        # The cheap proof first: often it saves the local solver, which needs longest where nothing is feasible
        bound, _ = self.bound(box, node.start, -INF, rounds=2)
        if self.good_enough(bound):
            self.floor = min(self.floor, bound)
            return False
        is_leaf = self.is_fixed(box)
        point, result = self.solve_fixed(box, node.start) if is_leaf else self.solve_continuous(box, node.start)
        status = result.model_status if result is not None else ModelStatus.OPTIMAL
        if is_leaf and status == ModelStatus.UNBOUNDED:
            return True
        estimate = INF if status == ModelStatus.LOCALLY_INFEASIBLE else -INF
        if status in (ModelStatus.LOCALLY_OPTIMAL, ModelStatus.OPTIMAL):
            estimate = self.sign * point[self.goal]
        before = self.best
        if is_leaf:
            self.accept(point, result)
        elif self.nodes == 1 or all(abs(point[col] - round(point[col])) <= INT_TOL for col in self.integers):
            self.try_rounded(box, point)
        if self.best is not before:
            box = self.narrowed(box)
            is_leaf = self.is_fixed(box)
        found, other = self.bound(box, point, -INF if is_leaf else estimate)
        bound = max(bound, found)
        if other is not None and (is_leaf or self.heuristic) and not self.good_enough(bound) and not self.is_stopped:
            # The relaxation knows of all basins, the local solver only of the one it started in
            if is_leaf:
                self.accept(other[:len(point)], None, gain=PROOF_TOL * self.scale)
            if not self.good_enough(bound):
                second, again = self.solve_continuous(box, other)
                if again.model_status == ModelStatus.LOCALLY_OPTIMAL:
                    estimate = min(estimate, self.sign * second[self.goal])
                if is_leaf:
                    self.accept(second, again)
        if self.nodes == 1 and self.best is None and not self.is_stopped:
            self.round_by_mip(box, point)
        bound = max(bound, node.bound)
        if is_leaf or self.good_enough(bound):
            self.floor = min(self.floor, bound)
            if is_leaf and not self.good_enough(bound):
                # Leave the search to the local solver only if this gap stays, whatever else is found
                if self.best is None or bound < self.best.value - PROOF_TOL * self.scale:
                    self.heuristic = True
                if self.best is None:
                    failed = status if status == ModelStatus.LOCALLY_INFEASIBLE else ModelStatus.INTERMEDIATE_NONOPTIMAL
                    self.unresolved = max(self.unresolved or failed, failed)
            return False
        if self.heuristic and self.good_enough(estimate):
            self.floor = min(self.floor, bound)
            return False
        self.branch(box, point, other, bound, estimate)
        return False

    def is_fixed(self, box: Box) -> bool:
        return all(box.low[col] == box.high[col] for col in self.integers)

    def try_rounded(self, box: Box, point: list[float]) -> None:
        """Try the integers next to a point."""
        fixed = box.copy()
        for col in self.integers:
            fixed.low[col] = fixed.high[col] = float(round(min(max(point[col], box.low[col]), box.high[col])))
        try:
            fixed = self.narrowed(fixed)
            self.bound(fixed, point, -INF, rounds=2)
        except Infeasible:
            return
        self.accept(*self.solve_fixed(fixed, point))

    def round_by_mip(self, box: Box, point: list[float]) -> None:
        """Try the integers that solve the linear relaxation, which satisfy the linear equations at least."""
        cuts: list[_Cut] = []
        self.add_cuts(cuts, Relaxation(box.low, box.high, point))
        mip = self.linear_problem(cuts, box.low, box.high, self.goal, self.sign)
        if mip is None:
            return
        mip.problem_type = ProblemType.MIP
        for col in self.integers:
            mip.variables[col].var_type = VarType.INTEGER
        solver = HiGHSSolver() if len(self.lp_solvers) > 1 else BranchAndBoundMIPSolver()
        mip.options = {"reslim": 0.2 * max(0.0, self.deadline - time.perf_counter()), "nodlim": 500, "optcr": 0.05}
        try:
            result = solver.solve(mip)
        except SolverError:
            return
        if result.has_feasible_solution and len(result.primal) == len(point) and all(map(math.isfinite, result.primal)):
            self.try_rounded(box, result.primal)

    def branch(self, box: Box, point: list[float], other: Optional[list[float]], bound: float, estimate: float) -> None:
        """Split the most fractional variable, in the relaxation or else in the LP, or else the one with fewest values."""
        columns = [col for col in self.integers if box.low[col] < box.high[col]]

        def split(x: Sequence[float]) -> Optional[tuple[int, float]]:
            values = [(col, min(max(x[col], box.low[col]), box.high[col])) for col in columns]
            found = max(values, key=lambda item: (abs(item[1] - round(item[1])), -item[0]))
            return found if abs(found[1] - round(found[1])) > INT_TOL else None

        chosen = split(point) or (split(other) if other else None)
        if chosen is not None:
            col, value = chosen
            pieces = [(box.low[col], float(math.floor(value))), (float(math.ceil(value)), box.high[col])]
            if value - math.floor(value) < 0.5:
                pieces.reverse()
        else:
            col = min(columns, key=lambda c: (box.high[c] - box.low[c], c))
            value = float(round(min(max(point[col], box.low[col]), box.high[col])))
            pieces = [(box.low[col], value - 1.0), (value + 1.0, box.high[col]), (value, value)]
        for low, high in pieces:
            if low <= high:
                child = box.copy()
                child.low[col], child.high[col] = low, high
                self.order -= 1  # of equally good nodes, the last one first
                self.push(_Node(bound, estimate, self.order, child, point))

    # -- points -------------------------------------------------------------------

    def solve_continuous(self, box: Box, start: Sequence[float]) -> tuple[list[float], SolveResult]:
        """Solve the relaxation in the box locally. The bounds of continuous variables stay those of the model."""
        variables = []
        for v in self.problem.variables:
            low, high = (box.low[v.col], box.high[v.col]) if v.col in self.integers else (v.lower, v.upper)
            variables.append(replace(
                v, var_type=VarType.FREE, lower=low, upper=high, initial=min(max(start[v.col], low), high)))
        result = None
        for solver in self.solvers:
            # Half of the time left, so that one hard subproblem does not end the search
            options = {**self.problem.options, "reslim": 0.5 * max(0.0, self.deadline - time.perf_counter()),
                       "iterlim": min(NLP_ITERATIONS, max(1, self.iterlim - self.iterations))}
            found = solver.solve(replace(self.problem, problem_type=ProblemType.NLP, variables=variables, options=options))
            self.iterations += found.iterations
            usable = len(found.primal) == len(variables) and all(map(math.isfinite, found.primal))
            if result is None or usable and found.model_status in (ModelStatus.LOCALLY_OPTIMAL, ModelStatus.UNBOUNDED):
                result = found
            if usable and found.model_status in (ModelStatus.LOCALLY_OPTIMAL, ModelStatus.UNBOUNDED) or self.is_stopped:
                break
        assert result is not None
        point = result.primal if len(result.primal) == len(variables) and all(map(math.isfinite, result.primal)) else start
        return [min(max(value, v.lower), v.upper) for value, v in zip(point, variables)], result

    def solve_fixed(self, box: Box, start: Sequence[float]) -> tuple[list[float], Optional[SolveResult]]:
        """The continuous problem for fixed integers, from two starts if the first fails. There may be nothing to solve."""
        key = tuple(box.low[col] for col in sorted(self.integers))
        if key not in self.solved:
            if not self.free and self.objective_row is not None:
                self.solved[key] = list(box.low), None
            else:
                found = self.solve_continuous(box, start)
                if found[1].model_status not in (ModelStatus.LOCALLY_OPTIMAL, ModelStatus.UNBOUNDED) and not self.is_stopped:
                    again = self.solve_continuous(box, [v.initial for v in self.problem.variables])
                    found = again if again[1].model_status == ModelStatus.LOCALLY_OPTIMAL else found
                self.solved[key] = found
        point, result = self.solved[key]
        point = list(point)
        for col in self.integers:
            point[col] = box.low[col]
        return point, result

    def accept(self, point: list[float], result: Optional[SolveResult], gain: float = 0.0) -> None:
        """Make the point the incumbent if it is better, by more than ``gain``, and satisfies the model as written."""
        x = list(point)
        if self.objective_row is not None:
            row = self.problem.equations[self.objective_row]
            x[self.goal] = x[self.goal] if math.isfinite(x[self.goal]) else 0.0
            try:
                for _ in range(3):  # the residual is exact, but the step to the level that removes it is rounded
                    residual = exact_residual(row, x)
                    if residual is None:
                        residual = row.eval_residual(x)[0]
                    x[self.goal] -= residual / self.objective_factor
            except (OpenGAMSError, *_ERRORS):
                return
        value = self.sign * x[self.goal]
        if not math.isfinite(value) or self.best is not None and value >= self.best.value - gain:
            return
        if verify_primal_feasibility(self.problem, x, feas_tol=FEAS_TOL, int_tol=0.0)[0] and not any(
            _slack_unless_different(eq, x) is None for eq in self.problem.equations if eq.sense != EqSense.FREE
        ):
            self.best = _Incumbent(value, x, result)

    # -- proofs -------------------------------------------------------------------

    def bound(self, box: Box, point: list[float], estimate: float, rounds: int = CUT_ROUNDS) -> tuple[float, Optional[list[float]]]:
        """A proven lower bound of the objective in the box, and the solution of the LP that gave it."""
        ends = box.low[self.goal], box.high[self.goal]
        bound = ends[0] if self.sign > 0 else -ends[1]
        # Beyond the local optimum of the relaxation there is nothing to gain, and beyond the incumbent no need
        target = min(estimate if estimate > -INF else INF, self.best.value if self.best is not None else INF)
        target -= PROOF_TOL * self.scale * (1e-3 if self.good_enough(target) else 1.0)
        cuts: list[_Cut] = []
        primal: Optional[list[float]] = None
        infeasible = estimate == INF
        start = point
        for n in range(rounds):
            # What single equations say about the box includes their tolerance, so an LP confirms it
            enough = target if n else self.best.value if self.best is not None else INF
            if self.expired() or bound >= enough or n and self.good_enough(bound):
                break
            if n == 1:
                self.add_cuts_around(cuts, box, start)
            self.add_cuts(cuts, Relaxation(box.low, box.high, point))
            found, primal = self.lp_bound(cuts, box, elastic=infeasible)
            if infeasible and found > ROW_TOLERANCE:
                raise Infeasible("no point of the linear relaxation is feasible")
            if primal is None:
                if found == INF:
                    infeasible = True  # so it seems; the elastic LP may prove it
                elif n:
                    break
                continue
            if not infeasible:
                if n > 3 and found - bound < 0.05 * (target - bound):
                    break
                bound = max(bound, found)
            # Far out, where a tiny slope may lead, tangents are too steep for LP solvers
            point = [min(max(value, at - REACH * (1.0 + abs(at))), at + REACH * (1.0 + abs(at))) if math.isinf(low) or math.isinf(high)
                     else value for value, at, low, high in zip(primal, start, box.low, box.high)]
        return bound, primal

    def add_cuts(self, cuts: list[_Cut], relaxation: Relaxation) -> None:
        first = not cuts
        for row in self.rows:
            try:
                if not row.form.is_affine:
                    cuts += ((EqSense.LE, line) for line in relaxation.cuts(row.form, row.sense))
                elif first:
                    cuts.append((row.sense, (row.form.const, row.form.lin)))
            except _ERRORS:
                continue

    def add_cuts_around(self, cuts: list[_Cut], box: Box, point: Sequence[float]) -> None:
        """Cuts on both sides of the point in each unbounded direction, without which the LP may be unbounded.

        One tangent is enough only at the exact optimum. A slope that is off by 1e-15 already leads to infinity.
        """
        endless = [col for row in self.rows if not row.form.is_affine for col in row.form.columns()
                   if math.isinf(box.low[col]) or math.isinf(box.high[col])]
        for col in list(dict.fromkeys(endless))[:MAX_DIRECTIONS]:
            for step in (1.0, -1.0):
                moved = list(point)
                moved[col] = min(max(point[col] + step * max(1.0, abs(point[col])), box.low[col]), box.high[col])
                self.add_cuts(cuts, Relaxation(box.low, box.high, moved))

    def lp_bound(self, cuts: list[_Cut], box: Box, elastic: bool = False) -> tuple[float, Optional[list[float]]]:
        """The least objective that the cuts allow, or with ``elastic`` the least violation, and a point that has it.

        The LP solver only proposes multipliers. The bound they prove is evaluated in rational numbers. Without a
        point, infinity means that the LP seems to be infeasible, which is no proof. An elastic LP always has a
        solution, so there it only means that the LP solver failed.
        """
        low, high, goal, sign = box.low, box.high, self.goal, self.sign
        if elastic:
            goal, sign = len(low), 1.0
            low, high = [*low, 0.0], [*high, INF]
            relaxed: list[_Cut] = []
            for sense, (const, line) in cuts:
                slack = min(Fraction(1), max(map(abs, line.values()), default=Fraction(1))) or Fraction(1)
                if sense != EqSense.GE:
                    relaxed.append((EqSense.LE, (const, {**line, goal: -slack})))
                if sense != EqSense.LE:
                    relaxed.append((EqSense.GE, (const, {**line, goal: slack})))
            cuts = relaxed
        lp = self.linear_problem(cuts, low, high, goal, sign)
        if lp is None:
            return -INF, None
        seems_infeasible = False
        best: tuple[float, Optional[list[float]]] = -INF, None
        for solver in self.lp_solvers:
            lp.options = {"reslim": max(0.0, self.deadline - time.perf_counter())}
            try:
                result = solver.solve(lp)
            except SolverError:  # HiGHS refuses very large coefficients
                continue
            if (result.model_status == ModelStatus.OPTIMAL and len(result.duals) == len(cuts)
                    and len(result.primal) == len(low) and all(map(math.isfinite, result.primal))):
                bound = self.dual_bound(cuts, result.duals, low, high, goal, sign)
                if best[1] is None or bound > best[0]:
                    best = bound, result.primal
                value = sign * result.primal[goal]
                if bound >= value - ROW_TOLERANCE * max(1.0, abs(value)):
                    break  # else the multipliers of another solver may prove more
            seems_infeasible |= result.model_status == ModelStatus.INFEASIBLE
        return (INF, None) if seems_infeasible and best[1] is None and not elastic else best

    @staticmethod
    def linear_problem(
        cuts: list[_Cut], low: Sequence[float], high: Sequence[float], goal: int, sign: float
    ) -> Optional[OptimizationProblem]:
        try:
            equations = [EquationIR(n, "cut", (str(n),), sense, {col: float(c) for col, c in line.items() if float(c)}, -float(const))
                         for n, (sense, (const, line)) in enumerate(cuts)]
        except OverflowError:
            return None
        return OptimizationProblem(
            "bound", ProblemType.LP, ObjSense.MIN if sign > 0 else ObjSense.MAX, "z", goal,
            [VariableIR(n, "x", (str(n),), lower=a, upper=b) for n, (a, b) in enumerate(zip(low, high))], equations)

    @staticmethod
    def dual_bound(
        cuts: Sequence[_Cut], duals: Sequence[float], low: Sequence[float], high: Sequence[float], goal: int, sign: float
    ) -> float:
        """The least value of sign*x[goal] + sum(multiplier*cut) in the box. No feasible point can be below it.

        A slope towards an infinite bound has no least value, however small it is. The multipliers of the LP solver
        are rounded, so they are corrected first, in rational numbers, such that these slopes vanish if they can.
        """
        weights: dict[int, Fraction] = {}
        for n, ((sense, _), dual) in enumerate(zip(cuts, duals)):
            factor = -sign * dual
            if math.isfinite(factor) and factor and _has_valid_sign(sense, factor):
                weights[n] = Fraction(factor)
        usable = set(range(len(cuts)))
        level: set[int] = set()  # columns whose slope has to be 0
        for _ in range(CORRECTIONS):
            const, slopes = Fraction(0), {goal: Fraction(sign)}
            for n, weight in weights.items():
                offset, line = cuts[n][1]
                const += weight * offset
                for col, c in line.items():
                    slopes[col] = slopes.get(col, Fraction(0)) + weight * c
            endless = {col for col, slope in slopes.items() if slope and math.isinf(low[col] if slope > 0 else high[col])}
            if not endless:
                const += sum(slope * Fraction(low[col] if slope > 0 else high[col]) for col, slope in slopes.items() if slope)
                try:
                    bound = float(const)
                except OverflowError:
                    return -INF
                return bound if Fraction(bound) <= const else math.nextafter(bound, -INF)
            level |= endless
            # Equations first, whose multipliers may have any sign, then the largest multipliers
            order = sorted(usable, key=lambda n: (cuts[n][0] != EqSense.EQ, -abs(weights.get(n, 0)), n))
            change = _solve_exactly([([cuts[n][1][1].get(col, Fraction(0)) for n in order], -slopes.get(col, Fraction(0)))
                                     for col in sorted(level)]) if len(level) <= MAX_LEVEL else None
            if change is None:
                return -INF
            for n, step in zip(order, change):
                weight = weights.pop(n, Fraction(0)) + step
                if weight and _has_valid_sign(cuts[n][0], weight):
                    weights[n] = weight
                elif weight:
                    usable.discard(n)
        return -INF

    # -- results ------------------------------------------------------------------

    def conclude(self) -> SolveResult:
        best, interrupt = self.best, self.interrupt if self.open or self.is_stopped else None
        if best is None:
            if interrupt is not None and (self.open or self.unresolved is not None):
                return self.finish(ModelStatus.NO_SOLUTION, "Stopped by a limit before an integer solution was found", interrupt)
            if self.unresolved is None:
                return self.finish(ModelStatus.INTEGER_INFEASIBLE if self.integers else ModelStatus.INFEASIBLE,
                                   "Proven infeasible")
            if self.unresolved == ModelStatus.LOCALLY_INFEASIBLE:
                return self.finish(self.unresolved, "The local solver found no feasible point, which does not prove that there is none")
            return self.finish(self.unresolved, "No feasible point was found, but the model may have one", SolveStatus.TERMINATED_BY_SOLVER)
        floor = min([self.floor, best.value, *(node.bound for node in self.open)])
        gap = best.value - floor
        relative = gap / max(1.0, abs(best.value))
        found = f"bound {self.sign * floor:.12g}, relative gap {relative:.2g}" if math.isfinite(gap) else "no bound"
        if not self.open and gap <= PROOF_TOL * self.scale:
            status, message, interrupt = ModelStatus.OPTIMAL, f"Proven optimal ({found})", None
        elif interrupt is not None:
            status, message = ModelStatus.INTEGER_SOLUTION, f"Stopped by a limit; feasible, but not proven optimal ({found})"
        elif not self.integers:
            status, message = ModelStatus.LOCALLY_OPTIMAL, f"Not proven to be globally optimal ({found})"
            if best.result is None or best.result.model_status != ModelStatus.LOCALLY_OPTIMAL:
                status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            why = "within optca or optcr" if relative <= self.optcr or gap <= self.optca else "not proven to be globally optimal"
            status, message = ModelStatus.INTEGER_SOLUTION, f"Integer solution, {why} ({found})"
        result = self.finish(status, message, interrupt or SolveStatus.NORMAL_COMPLETION)
        result.objective_value, result.primal = best.x[self.goal], best.x
        result.equation_levels = [_equation_level(eq, best.x) for eq in self.problem.equations]
        result.mip_gap = relative if math.isfinite(relative) else None
        result.best_bound = self.sign * floor if math.isfinite(floor) else None
        if best.result is not None:
            result.duals, result.reduced_costs = best.result.duals, best.result.reduced_costs
        return result

    def finish(
        self, status: ModelStatus, message: str, solve_status: SolveStatus = SolveStatus.NORMAL_COMPLETION
    ) -> SolveResult:
        return SolveResult(
            solver_name=BranchAndBoundMINLPSolver.name, solve_status=solve_status, model_status=status,
            iterations=self.iterations, nodes=self.nodes, solve_time=time.perf_counter() - self.started,
            message=f"{message}; {self.nodes} nodes, relaxations by {self.solvers[0].name}")
