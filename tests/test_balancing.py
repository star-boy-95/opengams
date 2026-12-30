"""Balancing a social accounting matrix: one balance follows from the others, so their prices are not unique."""

import math
import random
import unittest
from unittest.mock import patch

from opengams import run_gams
from opengams.ir import ModelStatus, SolveStatus
from opengams.solvers import registry
from opengams.solvers.ipopt import ipopt_backend_info

LOCAL, INFEASIBLE, WITHHELD = ModelStatus.LOCALLY_OPTIMAL, ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INTERMEDIATE_NONOPTIMAL
HAS_IPOPT = bool(ipopt_backend_info()["available"])
OBJECTIVES = {"squares": "sqr(x(i,j) - t(i,j))", "relative": "sqr(x(i,j)/t(i,j) - 1)", "entropy": "x(i,j)*log(x(i,j)/t(i,j))"}


def table(cells: dict, kind: str, rows: str = "", extra: str = "", sense: str = "min") -> str:
    """Cells are positive, except that rows can fix them. ``rows`` is the condition on the balances."""
    size = 1 + max(max(cell) for cell in cells)
    data = ", ".join(f"{i}.{j} {value!r}" for (i, j), value in cells.items())
    goal = f"sum((i,j)$t(i,j), {OBJECTIVES[kind]})"
    return (f"Set i / 0*{size - 1} /; Alias (i, j); Parameter t(i,j) / {data} /; Positive Variable x(i,j); Variable z; Equations o, b(i); "
            f"o.. z =e= {goal if sense == 'min' else '-' + goal}; "
            f"b(i){rows}.. sum(j$t(i,j), x(i,j)) =e= sum(j$t(j,i), x(j,i)); "
            f"x.l(i,j) = t(i,j); {'x.lo(i,j) = 1e-9*t(i,j);' if kind == 'entropy' else ''} {extra} "
            f"Model m / all /; option reslim = 30; Solve m using nlp {sense} z;")


# IPOPT stops at 0.92 instead of 0.1996 for relative squares, and calls the other model infeasible
FAR = {(0, 1): 27265.6, (0, 8): 16000.6, (1, 2): 37185.9, (2, 3): 24057.3, (2, 8): 114198, (3, 4): 26937.6, (4, 2): 30470.8,
       (4, 4): 1025.6, (4, 5): 153.358, (5, 6): 10034.7, (5, 7): 8244.83, (6, 7): 9105.86, (7, 2): 76387.4, (7, 8): 8829.24,
       (8, 5): 3386.22, (8, 6): 2601.95, (8, 7): 49620.4, (8, 9): 63344.8, (9, 0): 49939.4, (9, 5): 12983.4, (9, 9): 73835.4}


class BalancingTests(unittest.TestCase):
    def check(self, source: str, best: float) -> None:
        """The value is right, or, without IPOPT, no solution is claimed."""
        result = run_gams(source).solves[-1].result
        if HAS_IPOPT or result.model_status != WITHHELD:
            self.assertEqual(result.model_status, LOCAL, f"{result.message}\n{source}")
            self.assertLessEqual(abs(result.objective_value - best), 1e-6 * max(1.0, abs(best)), source)

    def test_far_from_the_optimum_every_point_looked_stationary(self):
        self.check(table(FAR, "relative"), 0.1996237026)
        if HAS_IPOPT:  # auglag takes seconds for each
            self.check(table(FAR, "relative", "$(ord(i) > 1)"), 0.1996237026)
            self.check(table(FAR, "relative", sense="max"), -0.1996237026)

    def test_tables_around_a_known_optimum(self):
        """Prices p are chosen first. The table is then the one from which they lead to the balanced table x."""
        r = random.Random(3)
        for seed in range(12 if HAS_IPOPT else 4):
            size, kind = r.choice((4, 8, 15)), r.choice(list(OBJECTIVES))
            units = 10.0 ** r.randint(-1, 5)
            x: dict = {}
            for _ in range(2 * size):  # cycles are balanced
                cycle, flow = r.sample(range(size), 3), units * r.randint(5, 100) / 10
                for cell in zip(cycle, cycle[1:] + cycle[:1]):
                    x[cell] = x.get(cell, 0.0) + flow
            price = [r.uniform(-0.1, 0.1) for _ in range(size)]
            t = {}
            for (i, j), value in x.items():
                pull = price[i] - price[j]
                if kind == "squares":
                    t[i, j] = value + pull * units
                elif kind == "relative":
                    t[i, j] = 2 * value / (1 + math.sqrt(1 - 2 * pull * value / units / 100))
                else:
                    t[i, j] = value * math.exp(1 + pull)
            best = math.fsum({"squares": (x[c] - t[c]) ** 2, "relative": (x[c] / t[c] - 1) ** 2,
                              "entropy": x[c] * math.log(x[c] / t[c])}[kind] for c in x)
            with self.subTest(seed=seed, size=size, kind=kind, units=units):
                self.check(table(t, kind), best)

    def test_a_table_without_solution_stays_infeasible(self):
        """Account 2 must pass at least 5 on to account 0, which then receives 11 and pays at most 9. No single row shows it."""
        cells = {(0, 1): 2.0, (1, 0): 6.0, (1, 2): 4.0, (2, 1): 3.0, (2, 0): 1.0}
        for kind in OBJECTIVES:
            result = run_gams(table(cells, kind, extra="x.up('0','1') = 9; x.lo('1',j) = 6; x.up('2','1') = 1;")).solves[-1].result
            self.assertIn(result.model_status, (INFEASIBLE, ModelStatus.INTERMEDIATE_INFEASIBLE)[:1 if HAS_IPOPT else 2], result.message)

    def test_infeasible_is_not_believed_without_a_linear_program(self):
        """Whatever a nonlinear solver says, a solution of the rows refutes it."""
        cells = {(0, 1): 2.0, (1, 0): 6.0, (1, 2): 4.0, (2, 1): 3.0, (2, 0): 1.0}
        solve = registry.SolverRegistry._solve

        def wrong(self, problem, *args):
            result = solve(self, problem, *args)
            result.solve_status, result.model_status = SolveStatus.NORMAL_COMPLETION, INFEASIBLE
            result.primal = [0.0] * problem.num_vars if own else []  # SCIP returns no point
            return result

        for own in (True, False):
            with patch.object(registry.SolverRegistry, "_solve", wrong):
                if own:
                    result = run_gams(table(cells, "squares")).solves[-1].result
                else:
                    with patch.object(registry, "own_optimum", lambda *_: None):
                        result = run_gams(table(cells, "squares")).solves[-1].result
            self.assertIn(result.model_status, (LOCAL, WITHHELD), result.message)
            self.assertGreater(max(result.primal), 0.1)


if __name__ == "__main__":
    unittest.main()
