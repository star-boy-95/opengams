"""LP solvers may only say "optimal", "infeasible" or "unbounded" if rational numbers confirm it, MIP solvers if checks do.

``1000*x - 1000.0000000001*y`` with ``x = y`` falls by 1e-10 for each unit, which every solver takes for 0. Each class
below runs the same models with one solver, if it is installed, so that skipped ones can be seen.
"""

from __future__ import annotations

import itertools
import math
import random
import subprocess
import time
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from opengams import run_gams
from opengams.ir import (
    EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveResult, SolveStatus, VariableIR, VarType,
)
from opengams.solvers.duality import _Claim, _solve_exactly, is_doubtful, is_unproven, make_strict, reformulated, search, solve_and_confirm
from opengams.solvers.external import _highs_gave_up, _interpret_highs_result
from opengams.solvers.registry import DEFAULT_REGISTRY
from opengams.solvers.simplex import SimplexLPSolver, _solve_in_rationals

INF = math.inf
OPTIMAL, UNBOUNDED, UNDECIDED = ModelStatus.OPTIMAL, ModelStatus.UNBOUNDED, ModelStatus.INTERMEDIATE_NONOPTIMAL
CLAIMS_INFEASIBLE = (ModelStatus.INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE)

TINY = "1000*x - 1000.0000000001*y"  # times -1 where x and y cannot be positive
FREE, POSITIVE, NEGATIVE = "Variables x, y, z; ", "Positive Variables x, y; Variable z; ", "Negative Variables x, y; Variable z; "


def is_available(name):
    return DEFAULT_REGISTRY._solvers[name].is_available()


def source(kind, declare, rows, sense="minimizing"):
    """A model of the given type; those with integers get a binary that costs 1."""
    if kind != "LP":
        cost = "b" if sense == "minimizing" else "-b"
        declare, rows = declare + "Binary Variable b; ", rows.replace("z =e= ", f"z =e= {cost} + ", 1)
    names = ", ".join(row.split("..")[0].strip() for row in rows.split(";") if ".." in row)
    return f"{declare}Equations {names}; {rows} Model m /all/; Solve m using {kind} {sense} z;"


def unbounded_models():
    for declare, improving in ((FREE, TINY), (FREE, "1000.0000000001*x - 1000*y"), (POSITIVE, TINY), (NEGATIVE, f"-({TINY})")):
        yield declare, f"obj.. z =e= {improving}; e.. x =e= y;", "minimizing"
        yield declare, f"obj.. z =e= -({improving}); e.. x =e= y;", "maximizing"
    yield "Variables v, x, y, z; ", "obj.. z =e= x - v; e.. x =e= y; f.. v =e= 1.0000000000001*y;", "minimizing"


def far_models():
    """Feasible from x = y = 1e10 on, or -1e10."""
    for declare, tiny in ((FREE, TINY), (POSITIVE, TINY), (NEGATIVE, f"-({TINY})")):
        for row in (f"{tiny} =l= -1", f"-({tiny}) =g= 1", f"{tiny} =e= -1"):
            for sense in ("minimizing", "maximizing"):
                yield declare, f"obj.. z =e= 0; e.. x =e= y; f.. {row};", sense


class LinearCase:
    """The models for one solver. ``settles`` is whether it has to find the answer itself."""

    lp = mip = ""
    settles = False
    TYPES = ("LP", "MIP")

    def solves(self, models):
        """The results, with the model in their messages."""
        for declare, rows, sense in models:
            for kind in self.TYPES:
                text = source(kind, declare, rows, sense)
                result = run_gams(text, solver=(self.lp if kind == "LP" else self.mip) or None).solves[-1].result
                result.message = f"{text}\n{result.message}"
                yield result

    def test_unbounded_is_not_optimal(self):
        for result in self.solves(unbounded_models()):
            self.assertIn(result.model_status, (UNBOUNDED,) if self.settles else (UNBOUNDED, UNDECIDED), result.message)

    def test_feasible_far_out_is_not_infeasible(self):
        for result in self.solves(far_models()):
            self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE, result.message)
            if self.settles:
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, 0.0)
                self.assertGreater(min(abs(value) for value in result.primal if abs(value) > 1.0), 9e9)

    def test_unbounded_needs_a_ray(self):
        """x - 0.99999999999999*y bounds x = y, at 1e14. With many rows no rational simplex method settles that."""
        for rows, sense in ((248, "maximizing"), (249, "maximizing"), (300, "maximizing")):
            text = (f"Set i / i1*i{rows} /; Positive Variables x, y; Variable z; Equations o, t, e(i); o.. z =e= x; t.. x =e= y; "
                    "e(i).. x - 0.99999999999999*y =l= 1; Model m /all/; Solve m using LP " + sense + " z;")
            result = run_gams(text, solver=self.lp or None).solves[-1].result
            if self.settles:
                self.assertEqual(result.model_status, OPTIMAL if rows == 248 else UNDECIDED, result.message)
            self.assertNotIn(result.model_status, (UNBOUNDED, *CLAIMS_INFEASIBLE), result.message)

    def test_unbounded_is_proven(self):
        """Also for many rows, but not without a feasible point."""
        many = "Set i / i1*i300 /; Equation g(i); g(i).. x =g= -ord(i); "
        for declare, rows, sense in (
            (POSITIVE, "obj.. z =e= x + y; e.. x - y =l= 3;", "maximizing"), (NEGATIVE, "obj.. z =e= 0.1*x + y; e.. x =e= 3*y;", "minimizing"),
            (FREE, "obj.. z =e= x; e.. x + y =e= 1;", "minimizing"), (POSITIVE + many, "obj.. z =e= x + y; e.. x - y =l= 3;", "maximizing"),
        ):
            for result in self.solves([(declare, rows, sense)]):
                # HiGHS says "unbounded or infeasible" of a MIP, which is no claim
                allowed = (UNBOUNDED,) if self.settles or "using LP" in result.message else (UNBOUNDED, ModelStatus.ERROR_UNKNOWN)
                self.assertIn(result.model_status, allowed, result.message)
        for result in self.solves([(POSITIVE, "obj.. z =e= x + y; e.. x - y =l= 3; f.. x - y =g= 4;", "maximizing")]):
            self.assertNotEqual(result.model_status, UNBOUNDED, result.message)

    def test_unbounded_needs_an_exact_point(self):
        """y <= 0 and y >= 1e-9 hold within the tolerances of all solvers, but there is no such y."""
        for declare, rows in (
            (FREE, "obj.. z =e= x; e.. y =l= 0; f.. y =g= 1e-9;"),
            (FREE + "Binary Variable c; ", "obj.. z =e= x; e.. y =l= c; f.. y =g= 1e-9; g.. c =l= 0.5;"),  # the LP has one, with c = 0.5
        ):
            for kind in ("MIP",) if "Binary" in declare else ("LP", "MIP"):
                text = source(kind, declare, rows, "maximizing")
                result = run_gams(text, solver=(self.lp if kind == "LP" else self.mip) or None).solves[-1].result
                self.assertNotEqual(result.model_status, UNBOUNDED, result.message)

    def test_zero_gap_needs_an_exact_point(self):
        """y <= 0 and y >= 1e-9 hold within tolerances only, so without any tolerance for the gap nothing is optimal."""
        for kind in ("LP", "MIP"):
            text = source(kind, POSITIVE, "obj.. z =e= x; e.. y =l= 0; f.. y =g= 1e-9;").replace("Solve", "m.optCa = 0; m.optCr = 0; Solve")
            result = run_gams(text, solver=(self.lp if kind == "LP" else self.mip) or None).solves[-1].result
            self.assertNotIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), result.message)

    def test_zero_gap_does_not_round_integers(self):
        """b cannot be the integer that floats round to: 1 - 1e-17 is 1, and 1e9 - 1e-8 is 1e9."""
        for declare, objective, row, expected in (
            ("Binary Variable b;", "b", "b =g= 1e-13", 1.0), ("Binary Variable b;", "-b", "b =l= 0.9999999999999", 0.0),
            ("Binary Variable b; Positive Variable y; y.lo = 1e-17;", "-b", "b + y =l= 1", 0.0),
            ("Integer Variable b; b.up = 1e9; Positive Variable y; y.lo = 1e-8;", "-b", "b + y =l= 1e9", 1.0 - 1e9),
            ("Integer Variables b, c; b.up = 1e9; c.up = 3; Positive Variable y; y.lo = 1e-8;", "-b - c", "b + y =l= 1e9", -2.0 - 1e9),
            ("Integer Variable b; b.lo = 1e-10; b.up = 5;", "b", "b =l= 4", 1.0), ("Integer Variable b; b.up = 2.9999999999;", "-b", "b =g= 1", -2.0),
        ):
            text = (f"{declare} Variable z; Equations o, e; o.. z =e= {objective}; e.. {row}; Model m /all/;"
                    "m.optCa = 0; m.optCr = 0; Solve m using MIP minimizing z;")
            result = run_gams(text, solver=self.mip or None).solves[-1].result
            if result.model_status in (OPTIMAL, ModelStatus.INTEGER_SOLUTION):
                self.assertEqual(result.objective_value, expected, result.message)
            self.assertFalse(self.settles and result.model_status not in (OPTIMAL, ModelStatus.INTEGER_SOLUTION), result.message)

    def test_rows_that_exclude_a_rounded_integer(self):
        """As above, with the small number in a row of its own."""
        for declare, up, small in (("Binary Variable x;", "1", "1e-17"), ("Integer Variable x; x.up = 1e9;", "1e9", "1e-8")):
            text = (f"{declare} Positive Variable y; Variable z; Equations o, e, f; o.. z =e= -x; e.. x + y =l= {up}; f.. y =g= {small};"
                    "Model m /all/; m.optCa = 0; m.optCr = 0; Solve m using MIP minimizing z;")
            result = run_gams(text, solver=self.mip or None).solves[-1].result
            if self.settles or result.model_status in (OPTIMAL, ModelStatus.INTEGER_SOLUTION):
                self.assertIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), result.message)
                self.assertEqual(result.objective_value, 1.0 - float(up), result.message)

    def test_far_from_zero_a_gap_is_no_rounding(self):
        """1000 more is not much for 1e14, but improves the objective by 1e-7."""
        for gap in ("0", "1e-9"):
            text = ("Positive Variables x, y; Variable z; x.lo = 1e14; y.lo = 1e14; x.up = 1e14 + 1000; y.up = 1e14 + 1000; Equations o, e;"
                    f"o.. z =e= {TINY}; e.. x =e= y; Model m /all/; m.optCa = {gap}; m.optCr = 0; Solve m using LP minimizing z;")
            result = run_gams(text, solver=self.lp or None).solves[-1].result
            if self.settles or result.model_status == OPTIMAL:
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertEqual(result.primal, [-10000.0000001, 1e14 + 1000, 1e14 + 1000])

    def test_zero_gap(self):
        """x = y = 1000 is better than x = y = 0, but only by 1e-7."""
        for kind, declare in (("MIP", "Integer Variables x, y; "), ("LP", "Positive Variables x, y; ")):
            for sense, objective in (("minimizing", TINY), ("maximizing", f"-({TINY})")):
                result = run_gams(
                    f"{declare} Variable z; x.up = 1000; y.up = 1000; Equations o, e; o.. z =e= {objective}; e.. x =e= y; Model m /all/;"
                    f"m.optCa = 0; m.optCr = 0; Solve m using {kind} {sense} z;",
                    solver=(self.lp if kind == "LP" else self.mip) or None).solves[-1].result
                if self.settles or result.model_status == OPTIMAL:
                    self.assertEqual(result.model_status, OPTIMAL, result.message)
                    self.assertAlmostEqual(abs(result.objective_value), 1e-7, delta=2e-9)

    def test_decimal_numbers_are_taken_as_written(self):
        """0.1 + 0.2 - 0.3 is 5.6e-17 in floats, but 0 as written."""
        for row, expected in (
            ("0.1*x + 0.2*x - 0.3*y", OPTIMAL), ("(0.1 + 0.2)*x - 0.3*y", OPTIMAL), ("x/3 + 2*x/3 - y", OPTIMAL), ("1.1*1.1*x - 1.21*y", OPTIMAL),
            ("sqrt(2)*x - sqrt(2)*y", OPTIMAL), ("0.1*x + 0.2*x - 0.3000000000001*y", UNBOUNDED), (TINY, UNBOUNDED),
        ):
            for result in self.solves([(FREE, f"obj.. z =e= {row}; e.. x =e= y;", "minimizing")]):
                allowed = (expected,) if self.settles or expected == OPTIMAL else (UNBOUNDED, UNDECIDED)
                self.assertIn(result.model_status, allowed, result.message)

    def test_far_bounds_do_not_hide_it(self):
        """Between -1e12 and 1e12 the optimum is about -100, not 0 and not 100."""
        box = FREE + "x.lo = -1e12; x.up = 1e12; y.lo = -1e12; y.up = 1e12; "
        for result in self.solves([(box, f"obj.. z =e= {TINY}; e.. x =e= y;", "minimizing")]):
            if self.settles or result.model_status == OPTIMAL:
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertLess(result.objective_value, -99.0)
            else:
                self.assertTrue(is_unproven(result), result.message)

    def test_exact_zero_slope_is_optimal(self):
        for declare, rows, sense, expected in (
            (FREE, "obj.. z =e= 1000*x - 1000*y; e.. x =e= y;", "minimizing", 0.0),
            (FREE, "obj.. z =e= 5 - 1000*x + 1000*y; e.. x =e= y;", "maximizing", 5.0),
            (POSITIVE, "obj.. z =e= 2*x + 3*y; e.. x + y =g= 1;", "minimizing", 2.0),
            (NEGATIVE, "obj.. z =e= 2*x + 3*y; e.. x + y =l= -1;", "maximizing", -2.0),
            (FREE, "obj.. z =e= 0.1*x + 0.3*y; e.. 0.1*x + 0.3*y =g= 0.7;", "minimizing", 0.7),
            (FREE, "obj.. z =e= 0.7*x + 1.3*y; e.. 0.3*x + 0.9*y =e= 2.1; f.. 1.1*x - 0.7*y =g= 0.3;", "minimizing", 3.42),
            (FREE, f"obj.. z =e= {TINY}; e.. x =e= y; f.. x =l= 0;", "minimizing", 0.0),  # falls, but not beyond x = 0
            (POSITIVE, f"obj.. z =e= -({TINY}); e.. x =e= y;", "minimizing", 0.0),  # rises
        ):
            for result in self.solves([(declare, rows, sense)]):
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, expected, places=6)

    def test_infeasible_is_still_proven(self):
        for declare, rows in (
            (FREE, "obj.. z =e= x; e.. 3*x - y =e= 7; f.. 9*x - 3*y =l= 20;"),
            (FREE, "obj.. z =e= 0; e.. x =e= y; f.. 1000*x - 1000*y =l= -1;"),
            (POSITIVE, "obj.. z =e= x; e.. x + y =l= 1; f.. x + 2*y =g= 3;"),
            (POSITIVE, "obj.. z =e= x; e.. 0.1*x - 0.3*y =g= 1; f.. 0.2*x - 0.6*y =l= 1.9;"),
        ):
            for result in self.solves([(declare, rows, "minimizing")]):
                self.assertIn(result.model_status, CLAIMS_INFEASIBLE, result.message)
                self.assertFalse(any(result.duals))

    def test_known_optimum(self):
        """Degenerate models that were built around their solution, with numbers that floats represent exactly."""
        for seed in range(60):
            problem, optimum = random_lp(seed, 4 + seed % 9 if seed < 50 else 60)
            with self.subTest(seed=seed):
                result = DEFAULT_REGISTRY.solve(problem, self.lp or None)
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, optimum, delta=1e-6 * max(1.0, abs(optimum)))


class BuiltInTests(LinearCase, unittest.TestCase):
    lp, mip, settles = "simplex", "bnb", True


class AutomaticChoiceTests(LinearCase, unittest.TestCase):
    """Whatever is installed. Linear MINLP and MIQCP models are solved as MIP."""

    settles = True
    TYPES = ("LP", "MIP", "RMIP", "MINLP", "MIQCP")


@unittest.skipUnless(is_available("highs"), "highspy not installed")
class HighsTests(LinearCase, unittest.TestCase):
    lp = mip = "highs"


@unittest.skipUnless(is_available("scipy"), "scipy not installed")
class ScipyTests(LinearCase, unittest.TestCase):
    lp = mip = "scipy"


@unittest.skipUnless(is_available("glpk"), "glpsol not installed")
class GlpkTests(LinearCase, unittest.TestCase):
    lp = mip = "glpk"


def random_lp(seed, size):
    """An LP with a feasible point x and multipliers y that satisfy the conditions of optimality without any rounding."""
    rng = random.Random(seed)
    variables, x = [VariableIR(0, "z", ())], [Fraction(0)]
    for col in range(1, size + 1):
        low, high = rng.choice([(-INF, INF)] * 2 + [(0.0, INF)] * 3 + [(-INF, 4.0), (-2.0, 8.0)])
        ends = [end for end in (low, high) if math.isfinite(end)]
        x.append(Fraction(rng.choice(ends) if ends and rng.random() < 0.6 else rng.randint(-2, 4) if low else rng.randint(0, 9)))
        variables.append(VariableIR(col, f"x{col}", (), lower=low, upper=high))
    equations, cost = [EquationIR(0, "obj", (), EqSense.EQ)], [Fraction(0)] * (size + 1)
    for row in range(1, max(2, 2 * size // 3) + 1):
        line = {col: rng.choice([-1, 1]) * rng.randint(1, 80) / 8 for col in rng.sample(range(1, size + 1), min(size, rng.randint(1, 4)))}
        sense, tight = rng.choice([EqSense.EQ, EqSense.LE, EqSense.GE]), rng.random() < 0.7
        level = sum(Fraction(c) * x[col] for col, c in line.items())
        slack = 0 if tight or sense == EqSense.EQ else rng.randint(1, 9) * (1 if sense == EqSense.LE else -1)
        equations.append(EquationIR(row, f"e{row}", (), sense, line, float(level + slack)))
        if not slack and rng.random() < 0.8:
            dual = Fraction(rng.randint(1, 40), 4) * (rng.choice([-1, 1]) if sense == EqSense.EQ else -1 if sense == EqSense.LE else 1)
            for col, c in line.items():
                cost[col] += dual * Fraction(c)
    for v in variables[1:]:  # a reduced cost that keeps the variable at its bound; often there is none
        if rng.random() < 0.6 and x[v.col] in (v.lower, v.upper):
            cost[v.col] += rng.randint(1, 9) * (1 if x[v.col] == v.lower else -1)
    sign = rng.choice([1, -1])
    equations[0].linear_coeffs = {0: 1.0, **{col: float(-sign * c) for col, c in enumerate(cost) if c}}
    problem = OptimizationProblem("m", ProblemType.LP, ObjSense.MIN if sign > 0 else ObjSense.MAX, "z", 0, variables, equations)
    return problem, float(sign * sum(c * value for c, value in zip(cost, x)))


class ProofTests(unittest.TestCase):
    def test_rational_simplex(self):
        """It is only used for disputed models, so here it solves the others, too."""
        for seed in range(80):
            problem, optimum = random_lp(seed, 3 + seed % 8)
            with self.subTest(seed=seed):
                result = _solve_in_rationals(problem, INF, False)
                self.assertEqual(result.model_status, OPTIMAL)
                self.assertAlmostEqual(result.objective_value, optimum, delta=1e-12 * max(1.0, abs(optimum)))
                for v in problem.variables[1:]:  # GAMS marginals: they explain the objective
                    better = result.reduced_costs[v.col] * (1.0 if problem.sense == ObjSense.MIN else -1.0)
                    self.assertTrue(better > -1e-9 or result.primal[v.col] == v.upper, v)
                    self.assertTrue(better < 1e-9 or result.primal[v.col] == v.lower, v)

    def test_message_gives_the_slope(self):
        for kind, solver in (("LP", "simplex"), ("MIP", "bnb")):
            result = run_gams(source(kind, FREE, f"obj.. z =e= {TINY}; e.. x =e= y;"), solver=solver).solves[-1].result
            self.assertIn("improves by 1e-10 for each unit", result.message)

    def test_rational_simplex_stops_in_time(self):
        self.assertIsNone(_solve_in_rationals(random_lp(1, 9)[0], time.perf_counter() - 1.0, False))

    def test_tolerances_do_not_become_infeasible(self):
        """0.9 is off by 1e-16 in one row. No solver minds, so rational numbers must not, either."""
        ctx = run_gams("Variables x, y, z; Equations o, e, f; o.. z =e= x + y; e.. x + y =e= 0.3; f.. 3*x + 3*y =e= 0.9000000000000001;"
                       "Model m /all/; Solve m using LP minimizing z;", solver="simplex")
        result = ctx.solves[-1].result
        self.assertEqual(result.model_status, OPTIMAL, result.message)
        self.assertAlmostEqual(result.objective_value, 0.3)

    def test_exact_elimination(self):
        third = Fraction(1, 3)
        rows = [({0: Fraction(3), 1: Fraction(1)}, Fraction(1)), ({1: third, 2: Fraction(1)}, Fraction(2)), ({0: Fraction(6), 1: Fraction(2)}, Fraction(2))]
        for first in (True, False):
            solution = _solve_exactly(rows, first=first)
            for row, value in rows:
                self.assertEqual(sum(a * solution.get(k, 0) for k, a in row.items()), value)
            self.assertIsNone(_solve_exactly([*rows[:2], (rows[2][0], Fraction(2) + Fraction(1, 10**30))], first=first))
        self.assertEqual(rows[0], ({0: Fraction(3), 1: Fraction(1)}, Fraction(1)))

    def test_automatic_choice_settles_what_an_external_solver_claims(self):
        """An external solver that calls a feasible model infeasible, or any point optimal, does not have the last word."""
        def lie(status):
            def answer(self, problem):
                point = [0.0] * problem.num_vars if status == OPTIMAL else []
                return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, status, 0.0, point, duals=[0.0] * problem.num_eqs)
            return answer

        highs = type(DEFAULT_REGISTRY._solvers["highs"])
        for status in (OPTIMAL, ModelStatus.INFEASIBLE):
            for rows, expected in (("obj.. z =e= x; e.. x + y =e= 0; f.. y =l= 5;", -5.0), ("obj.. z =e= x; e.. x =e= y;", None)):
                with self.subTest(status=status, rows=rows), mock.patch.object(highs, "_solve", lie(status)), \
                        mock.patch.object(highs, "is_available", lambda self: True):
                    alone = run_gams(source("LP", FREE, rows), solver="highs").solves[-1].result
                    result = run_gams(source("LP", FREE, rows)).solves[-1].result
                self.assertTrue(is_unproven(alone), alone.message)
                self.assertEqual(result.solver_name, "simplex")
                self.assertEqual(result.model_status, UNBOUNDED if expected is None else OPTIMAL, result.message)
                self.assertEqual(result.objective_value, expected)

    def test_false_integer_infeasible(self):
        """Within narrow bounds the search of an external solver is trusted, but not if a solution is easy to find."""
        def lie(self, problem):
            return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, ModelStatus.INTEGER_INFEASIBLE)

        highs = type(DEFAULT_REGISTRY._solvers["highs"])
        text = ("Integer Variables n, k; Variable z; n.up = 9; k.up = 9; Equations o, e; o.. z =e= n; e.. 2*n + 4*k =e= {}; "
                "Model m /all/; Solve m using MIP minimizing z;")
        with mock.patch.object(highs, "_solve", lie), mock.patch.object(highs, "is_available", lambda self: True):
            self.assertTrue(is_unproven(run_gams(text.format(10), solver="highs").solves[-1].result))
            self.assertEqual(run_gams(text.format(10)).solves[-1].result.objective_value, 1.0)
            for solver in ("highs", None):
                self.assertEqual(run_gams(text.format(9), solver=solver).solves[-1].result.model_status, ModelStatus.INTEGER_INFEASIBLE)

    def test_too_large_to_settle(self):
        """Then the built-in solvers say that they do not know."""
        with mock.patch("opengams.solvers.simplex.EXACT_SIZE", 1):
            for kind, solver in (("LP", "simplex"), ("MIP", "bnb"), ("MINLP", "minlp")):
                for rows in (f"obj.. z =e= {TINY}; e.. x =e= y;", f"obj.. z =e= 0; e.. x =e= y; f.. {TINY} =l= -1;"):
                    result = run_gams(source(kind, FREE, rows), solver=solver).solves[-1].result
                    self.assertTrue(is_unproven(result), result.message)

    def test_unproven_nodes(self):
        """If a node of the search cannot be settled, its integers are neither optimal nor infeasible."""
        rows = f"obj.. z =e= 0; e.. x =e= y; f.. {TINY} =l= -b; g.. b =g= 0.5;"
        text = f"{FREE}Binary Variable b; Equations obj, e, f, g; {rows} Model m /all/; Solve m using MIP minimizing z;"
        self.assertEqual(run_gams(text, solver="bnb").solves[-1].result.model_status, OPTIMAL)
        with mock.patch("opengams.solvers.simplex.EXACT_SIZE", 1):
            result = run_gams(text, solver="bnb").solves[-1].result
        self.assertNotIn(result.model_status, (OPTIMAL, *CLAIMS_INFEASIBLE), result.message)

    def test_recheck_out_of_time_does_not_confirm(self):
        """Neither "unbounded" nor anything else, whatever the float simplex method says."""
        text = source("LP", POSITIVE, "obj.. z =e= x; e.. x =e= y; f.. x - 0.99999999999999*y =l= 1;", "maximizing")
        problem = run_gams(text, solver="simplex").solves[-1].problem
        self.assertEqual(SimplexLPSolver(prove=False).solve(problem).model_status, UNBOUNDED)
        self.assertEqual(SimplexLPSolver().solve(problem).model_status, OPTIMAL)
        with mock.patch("opengams.solvers.simplex.EXACT_SECONDS", -1.0):
            self.assertTrue(is_unproven(SimplexLPSolver().solve(problem)))

    def test_large_strict_mip(self):
        """What an external solver calls optimal is only feasible if a gap of 0 was asked for and nothing confirms it."""
        def answer(self, problem):
            point = [0.0, 0.0, 0.0] if problem.has_discrete_vars else [1.0, 1.0, 0.5]
            return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, point[0], point, duals=[0.0] * problem.num_eqs)

        highs = type(DEFAULT_REGISTRY._solvers["highs"])
        text = ("Set i / i1*i{} /; Binary Variable b; Positive Variable x; Variable z; Equations o, e(i); o.. z =e= b + x; "
                "e(i).. b + 2*x =l= 2; Model m /all/; m.optCa = {gap}; m.optCr = {gap}; Solve m using MIP minimizing z;")
        with mock.patch.object(highs, "_solve", answer), mock.patch.object(highs, "is_available", lambda self: True):
            for rows, gap, expected in ((1200, 0, ModelStatus.INTEGER_SOLUTION), (1200, 1e-6, OPTIMAL), (5, 0, OPTIMAL)):
                result = run_gams(text.format(rows, gap=gap), solver="highs").solves[-1].result
                self.assertEqual(result.model_status, expected, (rows, gap, result.message))

    def test_mip_with_a_small_gap(self):
        """An external solver finds x = y = low, but x = y = low + 1000 is better by 1e-7. That is more than was asked for."""
        highs = type(DEFAULT_REGISTRY._solvers["highs"])
        simplex = SimplexLPSolver(prove=False)
        for low, bound, optca, optcr in ((0, "z.lo = -1;", "1e-9", "0"), (0, "", "0", "1e-6"), (1000000, "", "0", "0"), (1000000, "", "1e-9", "0")):
            def answer(self, problem):
                if problem.problem_type != ProblemType.MIP:
                    return simplex.solve(problem)
                value = 1000 * low - 1000.0000000001 * low
                return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, value, [value, float(low), float(low)])

            text = (f"Integer Variables x, y; Variable z; x.lo = {low}; y.lo = {low}; x.up = {low + 1000}; y.up = {low + 1000}; {bound}"
                    f"Equations o, e; o.. z =e= {TINY}; e.. x =e= y; Model m /all/; m.optCa = {optca}; m.optCr = {optcr};"
                    "Solve m using MIP minimizing z;")
            with self.subTest(low=low, optca=optca, optcr=optcr), mock.patch.object(highs, "_solve", answer), \
                    mock.patch.object(highs, "is_available", lambda self: True):
                result = run_gams(text, solver="highs").solves[-1].result
                if low == 0 or result.model_status != OPTIMAL:  # with 1e6, bnb searches at once
                    self.assertTrue(is_unproven(result), result.message)
                else:
                    self.assertAlmostEqual(result.objective_value, -1e-10 * (low + 1000), delta=1e-12)
                result = run_gams(text).solves[-1].result
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, -1e-10 * (low + 1000), delta=1e-12)

    def test_mip_objective_that_no_exact_point_has(self):
        """The solver reports z = 0 and that all others are 1. There is no such point, so that nothing seems to be better."""
        def answer(self, problem):
            if problem.problem_type != ProblemType.MIP:
                return SimplexLPSolver(prove=False).solve(problem)
            point = [0.0 if v.symbol == "z" else 1.0 for v in problem.variables]
            return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 0.0, point)

        highs = type(DEFAULT_REGISTRY._solvers["highs"])
        for bound, objective in (("z.lo = 0;", "1e-8*x"), ("z.fx = 0;", "1e-8*x"), ("", "1e-5*x")):
            text = (f"Binary Variable x; Variable z; {bound} Equation o; o.. z =e= {objective}; Model m /all/; m.optCa = 0; m.optCr = 0;"
                    "Solve m using MIP minimizing z;")
            with self.subTest(bound=bound, objective=objective), mock.patch.object(highs, "_solve", answer), \
                    mock.patch.object(highs, "is_available", lambda self: True):
                result = run_gams(text, solver="highs").solves[-1].result
                self.assertTrue(is_unproven(result) or (result.model_status, result.primal) == (OPTIMAL, [0.0, 0.0]), result.message)
                result = run_gams(text).solves[-1].result
                self.assertEqual((result.model_status, result.primal), (OPTIMAL, [0.0, 0.0]), result.message)

    def test_mip_against_enumeration(self):
        """Small numbers that floats lose next to integers up to 1e9. Every choice of the integers is solved without rounding."""
        solvers = [name for name in ("bnb", "highs", "scipy", "glpk") if is_available(name)]
        for seed in range(150):
            rng = random.Random(seed)
            big, sign = rng.choice([0, 0, 10**6, 10**9]), rng.choice([1, -1])
            tiny = [0.0, 0.0, 1e-17, 1e-13, 1e-9, 1e-8, -1e-13, -1e-9]
            variables = [VariableIR(0, "z", ()), VariableIR(1, "i", (), VarType.INTEGER, float(big), float(big + rng.randint(1, 3))),
                         VariableIR(2, "j", (), VarType.INTEGER, float(big), float(big + rng.randint(1, 3))),
                         VariableIR(3, "x", (), VarType.FREE, rng.choice([0.0, 1e-17, 1e-8]), rng.choice([INF, 5.0]))]
            costs = {col: float(rng.choice([1, -1, 2, 1e-8, 1000])) for col in (1, 2, 3)}
            equations = [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0, **costs})]
            for row in range(1, rng.randint(2, 4)):
                line = {col: float(rng.choice([1, -1, 1, 2])) for col in rng.sample((1, 2, 3), rng.randint(1, 3))}
                level = sum(c * (big + rng.randint(0, 2)) for col, c in line.items() if col < 3)
                equations.append(EquationIR(row, f"e{row}", (), rng.choice([EqSense.LE, EqSense.GE, EqSense.EQ]), line, level + rng.choice(tiny)))
            problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN if sign > 0 else ObjSense.MAX, "z", 0, variables, equations,
                                          {"optca": 0.0, "optcr": 0.0, "reslim": 10.0})
            exact = []
            for i in range(big, int(variables[1].upper) + 1):
                for j in range(big, int(variables[2].upper) + 1):
                    fixed = [replace(v, var_type=VarType.FREE, lower=float(value), upper=float(value)) for v, value in zip(variables[1:3], (i, j))]
                    exact.append(_solve_in_rationals(
                        replace(problem, problem_type=ProblemType.LP, variables=[variables[0], *fixed, variables[3]]), INF, True))
            found = {result.model_status for result in exact}
            for name in (*solvers, None):
                with self.subTest(seed=seed, solver=name):
                    result = DEFAULT_REGISTRY.solve(problem, name)
                    if result.model_status == OPTIMAL:
                        self.assertEqual(found - {ModelStatus.INFEASIBLE}, {OPTIMAL}, result.message)
                        best = min(sign * other.objective_value for other in exact if other.objective_value is not None)
                        self.assertAlmostEqual(sign * result.objective_value, best, delta=4e-16 * max(1.0, abs(best)))
                    elif result.model_status == UNBOUNDED:
                        self.assertIn(UNBOUNDED, found, result.message)
                    elif result.model_status in CLAIMS_INFEASIBLE:
                        self.assertEqual(found, {ModelStatus.INFEASIBLE}, result.message)

    def test_large_numbers_do_not_cut_off_integers(self):
        """With a tolerance of 1e-9, HiGHS 1.16 took 6 for the least integer from 5.000000002 on, and gave 48 and 49.168."""
        rows = "Integer Variables n, k; Variable z; Equations o, e, g; o.. z =e= 4*n + 6*k; e.. n =g= 5; g.. k =g= 4; n.lo = -1e7; n.up = 1e7;"
        mixed = ("Variables z, x, y; Integer Variables n, k; Equations o, e, g; o.. z =e= -2*x + 10*y + 10*n + 10*k; e.. 1000*x + 2*k =e= 100;"
                 "g.. 250*y + 2*n + 10*k =l= 10; x.lo = 0; x.up = 1e6; y.lo = -1e6; y.up = 1e6; n.up = 3; k.up = 3;")
        solvers = [name for name in ("bnb", "highs", "scipy", "scip", "glpk") if is_available(name)]
        sums = ("Integer Variables n, k; Variable z; Equations o, e, g; o.. z =e= 4*n + 6*k; e.. n + k =g= 9; g.. k =g= 4; n.lo = -1e10; n.up = 1e10;"
                "k.lo = -1e10; k.up = 1e10;")
        chain = ("Set i /0*13/; Integer Variable v(i); Variable z; Equations o, e(i), f; v.lo(i) = 0; v.up(i) = 1e7; f.. v('0') =g= 1;"
                 "o.. z =e= sum(i, v(i)); e(i+1).. v(i+1) =g= 3$(ord(i) < 8)*v(i) + 1$(ord(i) >= 8)*v(i) + 2; ")
        for text, sense, best in ((rows, "minimizing", 44.0), (sums, "minimizing", 44.0), (mixed, "maximizing", 58.772), (chain, "minimizing", 32832.0)):
            for kind, solver in (*(("mip", name) for name in (*solvers, None)), ("minlp", None), ("miqcp", None)):
                with self.subTest(best=best, kind=kind, solver=solver):
                    result = run_gams(f"{text} Model m /all/; Solve m using {kind} {sense} z;", solver=solver).solves[-1].result
                    self.assertEqual(result.model_status, OPTIMAL, result.message)
                    self.assertAlmostEqual(result.objective_value, best, places=6)

    def test_least_integers_within_far_bounds(self):
        """Each integer has its own limit as a row, so that the optimum is known; about a third of these were wrong."""
        for seed in range(60):
            rng = random.Random(seed)
            sign, far = rng.choice([1, -1]), rng.choice([1e6, 1e7, 5e7, 1e9, 1e11])
            names = [f"n{i}" for i in range(rng.randint(2, 4))]
            costs, limits = [rng.randint(1, 30) for _ in names], [sign * rng.randint(0, 20) for _ in names]
            text = (f"Integer Variables {', '.join(names)}; Variable z; Equations o, {', '.join('e' + name for name in names)};"
                    f"o.. z =e= {' + '.join(f'{cost}*{name}' for cost, name in zip(costs, names))};"
                    + "".join(f"e{name}.. {name} ={'g' if sign > 0 else 'l'}= {limit}; {name}.lo = -{far}; {name}.up = {far};"
                              for name, limit in zip(names, limits))
                    + f"Model m /all/; Solve m using mip {'minimizing' if sign > 0 else 'maximizing'} z;")
            for solver in [None, *(["highs"] if is_available("highs") else [])]:
                with self.subTest(seed=seed, solver=solver):
                    result = run_gams(text, solver=solver).solves[-1].result
                    self.assertEqual(result.model_status, OPTIMAL, result.message)
                    self.assertAlmostEqual(result.objective_value, sum(map(float.__mul__, map(float, costs), map(float, limits))), places=5)

    def test_is_doubtful(self):
        """Large numbers next to integers count, and big-M factors next to small demands, but no objective and no row without integers."""
        for rows, doubtful in (
            ("e.. x =l= 1e7*b; f.. z =e= x + b + 1e9;", False), ("e.. x =l= 1e3*b; x.up = 1e7; f.. z =e= 1e9*x + b;", False),
            ("e.. 5*x + 0.5*b =g= 1; x.lo = -1e5; f.. z =e= b;", True), ("e.. x =l= 1e9; f.. z =e= x + 0.5*b;", False),
            ("e.. x =l= 1e6*b; x.up = 5; f.. z =e= x + b;", False), ("e.. x =l= 1e6*b; x.up = 0.5; f.. z =e= x + b;", True),
        ):
            text = f"Variables x, z; Binary Variable b; Equations e, f; {rows} Model m /all/; Solve m using mip minimizing z;"
            self.assertEqual(is_doubtful(run_gams(text, solver="bnb").solves[-1].problem, 1e-9), doubtful, rows)

    def test_reformulated(self):
        """Rows bring far bounds closer, without a known solution, and large factors down to what they limit."""
        text = ("Integer Variables n, k; Variable z; Equations o, e, f; o.. z =e= n + k; e.. n =g= 5; f.. n + k =l= 12; n.lo = -1e10; n.up = 1e10;"
                "k.lo = 1; k.up = 1e10; Model m /all/; Solve m using mip minimizing z;")
        problem = run_gams(text, solver="bnb").solves[-1].problem
        bounds = {v.symbol: (v.lower, v.upper) for v in reformulated(problem).variables}
        self.assertEqual(bounds, {"n": (5.0, 11.0), "k": (1.0, 7.0), "z": (-INF, INF)})  # the objective stays free
        big = ("Integer Variable y; Positive Variables x, u; Variable z; Equations o, c, d; y.up = 9; o.. z =e= y + x + u; c.. {} ;"
               "d.. x + u =e= 0.25; Model m /all/; Solve m using mip minimizing z;")
        for row, factors, rhs in (("x =l= 1e6*y", {"x": 1.0, "y": -0.25}, 0.0), ("1e6*y - x =g= 0", {"x": -1.0, "y": 0.25}, 0.0),
                                  ("x + 1e6*y =l= 9e6", {"x": 1.0, "y": 0.25}, 2.25), ("x =l= 0.125*y", {"x": 1.0, "y": -0.125}, 0.0)):
            with self.subTest(row=row):
                problem = run_gams(big.format(row), solver="bnb").solves[-1].problem
                eq = next(eq for eq in reformulated(problem).equations if eq.symbol == "c")
                sign = 1.0 if eq.linear_coeffs[next(v.col for v in problem.variables if v.symbol == "x")] == factors["x"] else -1.0
                names = {problem.variables[col].symbol: sign * c for col, c in eq.linear_coeffs.items()}
                self.assertEqual(names.keys(), factors.keys())
                for name, factor in factors.items():
                    self.assertAlmostEqual(names[name], factor, delta=1e-5)
                self.assertAlmostEqual(sign * eq.rhs, rhs, delta=1e-4)

    def test_the_same_integer_points_after_the_reformulation(self):
        """By enumeration: a point with integral integers keeps the rows if and only if it keeps the new ones."""
        for seed in range(300):
            rng = random.Random(seed)
            ends = [(low, low + rng.randint(1, 3)) for low in (rng.randint(-2, 1) for _ in range(3))]
            variables = [VariableIR(0, "z", ()), *(VariableIR(col, "n", (str(col),), VarType.INTEGER, float(low), float(high)) for col, (low, high) in enumerate(ends, 1))]
            rows = [EquationIR(row, "e", (str(row),), rng.choice([EqSense.LE, EqSense.GE]),
                               {col: float(rng.choice([-1000, -10, -7, -1, 1, 2, 5, 500])) for col in rng.sample((1, 2, 3), rng.randint(1, 3))}, float(rng.choice([rng.randint(-900, 900), rng.randint(-9, 9)])))
                    for row in range(3)]
            problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN, "z", 0, variables, rows)
            points = [[0.0, *map(float, point)] for point in itertools.product(*(range(low, high + 1) for low, high in ends))]
            nothing = SolveResult("", SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION)
            old, new = (_Claim(part, nothing, mock.Mock()) for part in (problem, reformulated(problem)))
            self.assertEqual([old.fits(point) for point in points], [new.fits(point) for point in points], seed)

    def test_solutions_are_strict(self):
        """y = 1e-6 opens a facility for nothing, and y = 5e-10 one for 5e-4. Rounded, it cannot supply anything, or at a higher
        cost than the bound."""
        def problem(penalty, demand, constant):
            variables = [VariableIR(0, "z", ()), VariableIR(1, "y", (), VarType.BINARY, 0.0, 1.0), VariableIR(2, "x", (), VarType.POSITIVE, 0.0),
                         VariableIR(3, "s", (), VarType.POSITIVE, 0.0, penalty and INF)]
            equations = [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0, 1: -1000.0, 2: -1.0, 3: -float(penalty)}, constant),
                         EquationIR(1, "c", (), EqSense.LE, {2: 1.0, 1: -1e6}), EquationIR(2, "d", (), EqSense.GE, {2: 1.0, 3: 1.0}, demand)]
            return OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN, "z", 0, variables, equations, {"reslim": 10.0})

        solve, feasible = SimplexLPSolver(prove=False).solve, ModelStatus.INTEGER_SOLUTION
        for penalty, demand, constant, y, after, best in (
            (0, 1.0, 0.0, 1e-6, ModelStatus.NO_SOLUTION, None), (100, 1.0, 0.0, 1e-6, feasible, 100.0), (100, 1.0, 1e9, 1e-6, feasible, 100.0),
            (0, 1.0, 0.0, 1 - 1e-12, OPTIMAL, 1001.0), (0, 1.0, 0.0, 1.0, OPTIMAL, 1001.0), (3e6, 5e-4, 0.0, 5e-10, feasible, 1000.0005),
        ):
            with self.subTest(penalty=penalty, demand=demand, constant=constant, y=y):
                value = constant + 1000 * y + demand
                result = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, value, [value, y, demand, 0.0], best_bound=value, mip_gap=0.0)
                make_strict(problem(penalty, demand, constant), result, solve)
                self.assertEqual(result.model_status, after)
                if best is None:
                    self.assertEqual((result.primal, result.objective_value, result.best_bound), ([], None, None))
                elif demand == 1.0:
                    self.assertAlmostEqual(result.objective_value, constant + best, places=5)
                    self.assertIn(result.primal[1], (0.0, 1.0))
                    self.assertEqual(result.best_bound, value)
                    self.assertAlmostEqual(result.mip_gap, abs(constant + best - value) / (constant + best))  # of this point

    def test_only_the_bound_proves_a_solution(self):
        """8869.159 is not optimal if 8869.16 may be possible, and a constant of 1e9 does not hide a gap."""
        for constant, value, bound, proven in ((0.0, 8869.159, 8869.16, False), (0.0, 8869.16, 8869.16, True), (1e9, 1e9 + 5, 1e9 + 1, False),
                                               (1e9, 1e9 + 5, 1e9 + 5, True), (0.0, 0.0, 1e-8, False), (0.0, 1.0, None, False)):
            with self.subTest(constant=constant, value=value, bound=bound):
                variables = [VariableIR(0, "z", ()), VariableIR(1, "n", (), VarType.INTEGER, 0.0, 1.0), VariableIR(2, "x", (), VarType.POSITIVE, 0.0)]
                equations = [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0, 1: -1.0, 2: -1.0}, constant)]
                problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MAX, "z", 0, variables, equations)
                result = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, value, [value, 0.0, value - constant], best_bound=bound)
                make_strict(problem, result, SimplexLPSolver(prove=False).solve)
                self.assertEqual(result.model_status, OPTIMAL if proven else ModelStatus.INTEGER_SOLUTION)

    def test_least_integer_above_a_fraction(self):
        """n = 1000 keeps n =g= 1000.0000005 within the usual tolerance, and bnb, too, took it for the least integer."""
        for step in (1, 10, 0.5):
            for far in ("1e4", "1e7", "1e8"):
                for part in ("1e-7", "5e-7", "1e-5", "1e-3"):
                    text = (f"Integer Variable n; Variable z; Equations o, d; o.. z =e= n; d.. {step}*n =g= {step}*(1000 + {part}); n.up = {far};"
                            "Model m /all/; Solve m using mip minimizing z;")
                    for solver in (*(name for name in ("bnb", "highs", "scipy", "glpk") if is_available(name)), None):
                        with self.subTest(step=step, far=far, part=part, solver=solver):
                            result = run_gams(text, solver=solver).solves[-1].result
                            if result.model_status != ModelStatus.NO_SOLUTION or solver is None:
                                self.assertEqual(result.objective_value, 1001.0, result.message)
                                self.assertIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION))

    def test_point_and_bound_belong_together(self):
        """The fake solution y = 1e-6 costs 0.01, y = 1 costs 0.21, and y = 0 costs 1. A sum of 1e6 that a constant takes away
        again made the last one look close enough to the first. bnb finds the optimum of the small models."""
        for size, kind in ((250, "Integer"), (1, "Integer"), (1, "Binary")):
            text = (f"Set i /1*{size}/; {kind} Variable y; Positive Variables w(i), x, u; Variable z; Equations o, d, c, l;"
                    f"{'y.up = 1e8;' if kind == 'Integer' else ''} l.. sum(i, w(i)) =g= 1; d.. x + u =e= 1; c.. x =l= 1e6*y;"
                    "o.. z =e= 1000000*sum(i, w(i)) - 1000000 + 0.2*y + 0.01*x + u; Model m /all/; Solve m using {} minimizing z;")
            for problem_type, solver in (*(("mip", name) for name in ("highs", "scipy", "glpk") if is_available(name)), ("mip", None),
                                         ("minlp", None), ("miqcp", None)):
                with self.subTest(size=size, kind=kind, type=problem_type, solver=solver):
                    result = run_gams(text.format(problem_type), solver=solver).solves[-1].result
                    if size == 1 and solver != "scipy" or result.model_status == OPTIMAL:
                        self.assertEqual(result.model_status, OPTIMAL, result.message)
                        self.assertAlmostEqual(result.objective_value, 0.21, places=6)
                    elif result.primal:
                        self.assertEqual(result.model_status, ModelStatus.INTEGER_SOLUTION)
                        self.assertGreaterEqual(result.objective_value, 0.21 - 1e-9)
                        self.assertLessEqual(result.best_bound, 0.21 + 1e-9)
                        self.assertAlmostEqual(result.mip_gap, abs(result.objective_value - result.best_bound))

    def test_one_search_within_the_limits(self):
        """The bound of SciPy counts 1e-6 of a facility, so that it proves nothing here. The model is not solved again."""
        text = ("Set i /1*84/; Integer Variable y(i); Positive Variables x(i), u(i); Variable z; Equations o, d(i), c(i);"
                "x.up(i) = 1e10; u.up(i) = 1e10; y.up(i) = 1e10; o.. z =e= {}*1e9 + sum(i, y(i) + 0.01*x(i) + 5*u(i));"
                "d(i).. x(i) + u(i) =g= 1; c(i).. x(i) =l= 1e6*y(i); Model m /all/; m.resLim = 9; Solve m using mip minimizing z;")
        for constant, name in ((constant, name) for constant in (0, 1) for name in ("highs", "scipy") if is_available(name)):
            backend = type(DEFAULT_REGISTRY._solvers[name])
            original, runs = backend._solve, []

            def solve(self, problem):
                result = original(self, problem)
                runs.append((problem.problem_type, problem.options["reslim"], result.nodes, result.iterations))
                return result

            with self.subTest(constant=constant, solver=name), mock.patch.object(backend, "_solve", solve):
                result = run_gams(text.format(constant), solver=name).solves[-1].result
                self.assertEqual(result.model_status, OPTIMAL if name == "highs" else ModelStatus.INTEGER_SOLUTION, result.message)
                self.assertGreaterEqual(result.objective_value, constant * 1e9 + 84.84 - 1e-5)
                self.assertLessEqual(result.best_bound, constant * 1e9 + 84.84 + 1e-5)
                self.assertEqual([run[0] for run in runs].count(ProblemType.MIP), 1)
                self.assertEqual((result.nodes, result.iterations), (sum(run[2] for run in runs), sum(run[3] for run in runs)))
                limits = [9.0, *(run[1] for run in runs)]
                self.assertEqual(limits, sorted(limits, reverse=True))

    def test_bounds_that_no_tolerance_covers(self):
        """With 1e11, HiGHS gave 10 for 9 even with a tolerance of 1e-6. In a large model, only the LP relaxation proves something."""
        for size in (1, 260):
            text = (f"Set i /1*{size}/; Integer Variables a, c; Positive Variables b, w(i); Variable z; Equations o, e, f, g; a.up = 1e11; b.up = 1e11;"
                    "c.up = 1e11; o.. z =e= 9*a + 5*b + c + sum(i, w(i)); e.. b - a =e= 1; f.. c =g= 3*b + 1; g.. a =g= -2;"
                    "Model m /all/; Solve m using mip minimizing z;")
            for solver in (*(name for name in ("highs", "scipy", "scip", "glpk") if is_available(name)), None):
                with self.subTest(size=size, solver=solver):
                    result = run_gams(text, solver=solver).solves[-1].result
                    if result.model_status == OPTIMAL or size == 1 and solver is None:
                        self.assertEqual(result.model_status, OPTIMAL, result.message)
                        self.assertAlmostEqual(result.objective_value, 9.0, places=6)

    def test_no_looser_tolerance(self):
        """With a tolerance above 1e-9, HiGHS took the fixed charge for free and cut off the optimum of these models."""
        charge = ("Set p /1*{pad}/; Binary Variable y; Positive Variables x, u, w(p); Integer Variables v, k; Variable z; Equations o, c, d, link; v.up = {far};"
                  "k.up = {far}; link.. v =g= k; o.. z =e= 13*y + x + 7*u + v + k + sum(p, w(p)); c.. x =l= 1e6*y; d.. x + u =e= {demand}; Model m /all/;")
        small = charge.replace("Integer Variables v, k;", "Positive Variables v, k;")
        for pad in (1, 247):
            for text, far, demand, best in ((charge, "1e8", 1, 7.0), (charge, "1e6", 0.01, 0.07), (charge, "1e9", 1, 7.0), (small, "1e4", 0.001, 0.007)):
                for solver in (*(name for name in ("bnb", "highs", "scipy", "scip") if is_available(name)), None):
                    with self.subTest(pad=pad, far=far, demand=demand, solver=solver):
                        result = run_gams(text.format(pad=pad, far=far, demand=demand) + "Solve m using mip minimizing z;", solver=solver).solves[-1].result
                        self.assertIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION) if pad > 1 else (OPTIMAL,), result.message)
                        self.assertAlmostEqual(result.objective_value, best, places=6)

    def test_bnb_does_not_replace_a_strict_solution(self):
        """x = -5e-7 made n = 1000 look better than 1001 for n - x =g= 1000.0000005, also far from 0."""
        for far in ("1e4", "1e8", "1e12"):
            text = (f"Integer Variable n; Positive Variable x; Variable z; Equations o, d; o.. z =e= n; d.. n - x =g= 1000.0000005; n.up = {far}; x.up = {far};"
                    "Model m /all/; Solve m using {} minimizing z;")
            for kind, solver in (*(("mip", name) for name in ("bnb", "highs", "scipy", "scip") if is_available(name)), ("mip", None), ("minlp", None)):
                with self.subTest(far=far, kind=kind, solver=solver):
                    result = run_gams(text.format(kind), solver=solver).solves[-1].result
                    self.assertIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), result.message)
                    self.assertAlmostEqual(result.objective_value, 1001.0, places=6)

    def test_numbers_of_a_row_add_up(self):
        """100 terms of 5e7 that cancel: each is harmless, but HiGHS rounded at every step and gave 48 for 44, also as its bound."""
        for seed in range(12):
            rng = random.Random(seed)
            half = [round(5e7 * rng.uniform(0.9, 1.0), rng.choice([1, 3])) for _ in range(50)]
            data = ", ".join(f"{i} {value!r}" for i, value in enumerate([*half, *(-value for value in half)], 1))
            text = (f"Set i /1*100/, p /1*200/; Parameter a(i) /{data}/; Integer Variables n, k; Variables x(i), z; Positive Variable w(p);"
                    "Equations o, e, g, h(i); x.lo(i) = -6e7; x.up(i) = 6e7; o.. z =e= 4*n + 6*k + sum(p, w(p)); e.. n + sum(i, x(i)) =g= 5;"
                    "g.. k =g= 4; h(i).. x(i) =e= a(i); Model m /all/; Solve m using mip minimizing z;")
            for solver in (*(name for name in ("highs", "scipy") if is_available(name)), None):
                with self.subTest(seed=seed, solver=solver):
                    result = run_gams(text, solver=solver).solves[-1].result
                    if result.model_status == OPTIMAL:
                        self.assertAlmostEqual(result.objective_value, 44.0, places=5)

    def test_numbers_of_rows_without_integers(self):
        """y is 1/3, but floats give 0.33333333 where numbers of 1e8 are substituted, so that n = 15 was cut off and gave 88 for 84."""
        for far in ("1e8", "1e7", "1e9"):
            for links in ("", "k1.. v =e= x; k2.. y =e= u;"):
                x, y = ("v", "u") if links else ("x", "y")
                text = (f"Set p /1*260/; Integer Variable n; Positive Variable w(p); Variables x, y, u, v, z; Equations o, a, b, e{', k1, k2' if links else ''};"
                        f"n.up = 100; o.. z =e= 4*n + 24 + sum(p, w(p)); b.. {x} - {y} =e= {far}; {links} a.. 3*x =e= 3*{far} + 1; e.. n + 3*y =g= 16;"
                        "Model m /all/; Solve m using mip minimizing z;")
                for solver in (*(name for name in ("highs", "scipy", "scip") if is_available(name)), None):
                    with self.subTest(far=far, links=links, solver=solver):
                        result = run_gams(text, solver=solver).solves[-1].result
                        if result.model_status == OPTIMAL:
                            self.assertAlmostEqual(result.objective_value, 84.0, places=5)
                        else:
                            self.assertIn(result.model_status, (ModelStatus.INTEGER_SOLUTION, ModelStatus.NO_SOLUTION, UNDECIDED), result.message)

    def test_search_says_that_it_was_interrupted(self):
        """bnb may stop at a limit: its solution, or that it found none, then comes with that status."""
        done, late, stopped = SolveStatus.NORMAL_COMPLETION, SolveStatus.RESOURCE_INTERRUPT, SolveStatus.ITERATION_INTERRUPT
        none, feasible, infeasible = ModelStatus.NO_SOLUTION, ModelStatus.INTEGER_SOLUTION, ModelStatus.INTEGER_INFEASIBLE
        problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN, "z", 0, [VariableIR(0, "z", ())], [])
        for known, found, expected in (
            ([], (late, none, []), (late, none, [])), ([], (stopped, none, []), (stopped, none, [])), ([], (late, feasible, [3.0]), (late, feasible, [3.0])),
            ([], (done, infeasible, []), (done, infeasible, [])), ([5.0], (late, feasible, [3.0]), (late, feasible, [3.0])),
            ([5.0], (late, feasible, [6.0]), (done, feasible, [5.0])), ([5.0], (late, none, []), (done, feasible, [5.0])),
            ([5.0], (done, OPTIMAL, [3.0]), (done, OPTIMAL, [3.0])),
        ):
            with self.subTest(known=known, found=found):
                result = SolveResult("highs", done, feasible if known else none, known[0] if known else None, known)
                other = SolveResult("bnb", found[0], found[1], found[2][0] if found[2] else None, found[2])
                with mock.patch("opengams.solvers.mip.BranchAndBoundMIPSolver.solve", return_value=other):
                    search(problem, result)
                self.assertEqual((result.solve_status, result.model_status, result.primal), expected)

    def test_optimal_without_a_point(self):
        """A solver that calls a model optimal and returns no point has proven nothing."""
        problem = run_gams("Integer Variable n; Variable z; Equation o; n.up = 3; o.. z =e= n; Model m /all/; Solve m using mip minimizing z;",
                           solver="bnb").solves[-1].problem
        result = solve_and_confirm(problem, lambda part: SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL))
        self.assertTrue(is_unproven(result), result.message)

    @unittest.skipUnless(is_available("scipy"), "needs scipy")
    def test_scipy_without_the_presolver(self):
        """It gave 3.0 for 1.91 where y may be 1e8. With the presolver, it gave 1080 where the coefficients are far apart."""
        far = ("Set p /1*251/, i /1*3/; Integer Variable y(i); Positive Variables w(p), x(i), u(i); Variable z; Equations l, o, d(i), c(i);"
               "Parameters f(i) /1 0.2, 2 0.7, 3 3/, q(i) /1 0.5, 2 0.5, 3 2/, g(i) /1 2, 2 2, 3 0.5/; y.up(i) = 1e8; l.. sum(p, w(p)) =g= 1;"
               "o.. z =e= sum(i, f(i)*y(i) + 0.01*x(i) + g(i)*u(i)); d(i).. x(i) + u(i) =e= q(i); c(i).. x(i) =l= 1e3*y(i);"
               "Model m /all/; Solve m using mip minimizing z;")
        scaled = ("Set p /1*251/; Binary Variable x; Positive Variables y, w(p); Variable z; Equations o, c, d; w.up(p) = 1; d.. 0.009*y =l= 0.00939;"
                  "o.. z =e= 1080*x + 4390*y - sum(p, w(p)); c.. -9490*x + 0.00722*y =l= 9.5; Model m /all/; Solve m using mip maximizing z;")
        for text, best in ((far, 1.91), (scaled, 1080 + 4390 * 0.00939 / 0.009)):
            result = run_gams(text, solver="scipy").solves[-1].result
            if result.model_status == OPTIMAL or text is scaled:
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, best, places=3)

    def test_bnb_gets_what_is_left_of_the_time(self):
        for spent, left in ((0.0, 0.05), (0.03, 0.02), (0.2, 0.0)):
            problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN, "z", 0, [VariableIR(0, "z", ())], [], {"reslim": 0.05})
            result = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 0.0, [0.0], solve_time=spent)
            with mock.patch("opengams.solvers.mip.BranchAndBoundMIPSolver.solve", lambda self, problem: problem.options["reslim"]):
                self.assertAlmostEqual(_Claim(problem, result, mock.Mock()).built_in(1.0), left)

    def test_bnb_gets_what_is_left_of_the_nodes(self):
        for spent, left in ((0, 5), (3, 2), (5, None), (9, None)):
            problem = OptimizationProblem("m", ProblemType.MIP, ObjSense.MIN, "z", 0, [VariableIR(0, "z", ())], [], {"nodlim": 5})
            result = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 0.0, [0.0], nodes=spent)
            with mock.patch("opengams.solvers.mip.BranchAndBoundMIPSolver.solve", lambda self, problem: problem.options["nodlim"]):
                found = _Claim(problem, result, mock.Mock()).built_in(1.0)
                self.assertEqual(found if left else (found.solve_status, found.primal), left or (SolveStatus.RESOURCE_INTERRUPT, []))

    def test_external_solver_does_not_leave_a_facility_half_open(self):
        """SciPy, whose tolerance cannot be changed, stopped at y = 5e-7 and at cost 5 instead of 1005, or far below the optimum."""
        text = ("Set i /1*3/; Positive Variable x(i); Binary Variable y(i); Variable z; Equations o, d, c(i); Parameter f(i) /1 1000, 2 250, 3 40/;"
                "o.. z =e= sum(i, f(i)*y(i) + ord(i)*x(i)); d.. sum(i, x(i)) =g= 7.5; c(i).. x(i) =l= {}*y(i);"
                "Model m /all/; Solve m using mip minimizing z;")
        tiny = ("Positive Variables x, u; Binary Variable y; Variable z; Equations o, d, c; o.. z =e= 59*y + 2.3*x + 2e5*u; d.. x + u =g= 5e-4;"
                "c.. x =l= 1e6*y; Model m /all/; Solve m using mip minimizing z;")
        for solver in (*(name for name in ("highs", "scipy", "scip", "glpk") if is_available(name)), None):
            with self.subTest(solver=solver):  # y = 5e-10, within every tolerance, is enough for that demand
                result = run_gams(tiny, solver=solver).solves[-1].result
                if solver is None or result.model_status == OPTIMAL:
                    self.assertAlmostEqual(result.objective_value, 59.00115, places=6)
        for big in ("1e5", "1e6", "1e7"):
            for solver in (*(name for name in ("highs", "scipy", "scip", "glpk") if is_available(name)), None):
                with self.subTest(big=big, solver=solver):
                    result = run_gams(text.format(big), solver=solver).solves[-1].result
                    if solver is None or result.model_status == OPTIMAL:
                        self.assertEqual(result.model_status, OPTIMAL, result.message)
                        self.assertAlmostEqual(result.objective_value, 62.5, places=5)
                    else:
                        self.assertIn(result.model_status, (UNDECIDED, ModelStatus.INTEGER_SOLUTION), result.message)

    def test_bound_after_a_node_limit(self):
        """The optimum is 2. After two nodes only 3 is found, and no gap of 0 may be reported."""
        text = ("Integer Variable x; x.lo = 1e-10; x.up = 2; Binary Variable b; Variable z; Equations e, f; e.. z =g= x + 2 - 4*b; f.. z =g= x + b;"
                "Model m /all/; m.optCa = 0; m.optCr = 0; m.nodLim = {}; Solve m using MIP minimizing z;")
        for limit in range(1, 12):
            result = run_gams(text.format(limit), solver="bnb").solves[-1].result
            if result.has_feasible_solution:
                self.assertLessEqual(result.best_bound, 2.0, (limit, result.message))
                self.assertAlmostEqual(result.mip_gap, (result.objective_value - result.best_bound) / max(1.0, result.objective_value))
        self.assertEqual((result.model_status, result.objective_value, result.best_bound), (ModelStatus.INTEGER_SOLUTION, 2.0, 2.0))

    def test_integer_solution_has_the_objective_of_its_exact_point(self):
        """The solver reports z = 1 for x = 1, where z = 1.00000001. The gap is that of this point."""
        highs = type(DEFAULT_REGISTRY._solvers["highs"])

        def answer(self, problem):
            if problem.problem_type != ProblemType.MIP:
                return SimplexLPSolver(prove=False).solve(problem)
            return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 1.0, [1.0, 1.0], equation_levels=[0.0], mip_gap=0.0, best_bound=1.0)

        text = ("Integer Variable x; x.lo = 1e-10; x.up = 2; Variable z; Equation o; o.. z =e= 1.00000001*x; Model m /all/;"
                "m.optCa = 0; m.optCr = 0; Solve m using MIP minimizing z;")
        with mock.patch.object(highs, "_solve", answer), mock.patch.object(highs, "is_available", lambda self: True):
            result = run_gams(text, solver="highs").solves[-1].result
        self.assertEqual((result.model_status, result.objective_value, result.primal), (ModelStatus.INTEGER_SOLUTION, 1.00000001, [1.00000001, 1.0]))
        self.assertEqual(result.best_bound, 1.0)
        self.assertAlmostEqual(result.mip_gap, 1e-8, delta=1e-12)

    def test_glpk_crash(self):
        """The presolver of GLPK 5.0 may abort. Without it GLPK works, or else the crash is a result, not an exception."""
        crash = "Assertion failed: q->lb < q->ub\nError detected in file npp/npp3.c at line 554\n"
        glpk = DEFAULT_REGISTRY._solvers["glpk"]
        for kind, options in (("LP", ["--nopresol"]), ("MIP", ["--nopresol", "--nointopt"])):
            problem = run_gams(source(kind, POSITIVE, "obj.. z =e= x; e.. x + y =g= 1;"), solver="simplex" if kind == "LP" else "bnb").solves[-1].problem
            for recovers in (True, False):
                commands = []

                def run(cmd, **settings):
                    commands.append(cmd)
                    if len(commands) == 1 or not recovers:
                        return subprocess.CompletedProcess(cmd, -6, "GLPSOL--GLPK LP/MIP Solver 5.0\n" + crash, "")
                    Path(cmd[cmd.index("-w") + 1]).write_text("s bas 2 3 f f 0\ne o f\n" if kind == "LP" else "s mip 2 4 o 0\ne o f\n")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with self.subTest(kind=kind, recovers=recovers), mock.patch("subprocess.run", run), \
                        mock.patch.object(type(glpk), "is_available", lambda self: True):
                    result = glpk._solve(problem)
                    self.assertEqual(commands[1], commands[0] + options)
                    self.assertEqual(len(commands), 2)
                    if recovers:
                        self.assertEqual(result.model_status, OPTIMAL)
                    else:
                        self.assertEqual((result.solve_status, result.model_status), (SolveStatus.INTERNAL_ERROR, ModelStatus.ERROR_UNKNOWN))
                        self.assertIn("npp3.c", result.message)

    def test_solver_errors(self):
        """HiGHS may give up with an error, which says nothing about the model."""
        problem = run_gams(source("LP", FREE, "obj.. z =e= x; e.. x =g= 1;"), solver="simplex").solves[-1].problem
        names = ("kOptimal", "kInfeasible", "kUnbounded", "kUnboundedOrInfeasible", "kUnknown", "kSolveError", "kPresolveError", "kPostsolveError")
        module = SimpleNamespace(HighsModelStatus=SimpleNamespace(**{name: name for name in names}))
        for status in ("kUnknown", "kSolveError", "kPresolveError", "kPostsolveError"):
            result = _interpret_highs_result(problem, module, status, SimpleNamespace(col_value=[1.0] * 3), SimpleNamespace(), 0.0, "highs")
            self.assertTrue(is_unproven(result), status)
        for message, expected in (("Unknown", True), ("Solve error", True), ("Unbounded or Infeasible", False)):
            self.assertEqual(_highs_gave_up(SimpleNamespace(message=f"(HiGHS Status 1: model_status is {message}; primal_status is None)")), expected)

    def test_verdict_of_the_glpk_presolver(self):
        """GLPK 5.0 only prints it. The solution file calls the solution undefined."""
        glpk = DEFAULT_REGISTRY._solvers["glpk"]
        problem = run_gams(source("LP", POSITIVE, "obj.. z =e= x; e.. x + y =l= 1; f.. x + 2*y =g= 3;"), solver="simplex").solves[-1].problem
        for text, expected in (
            ("PROBLEM HAS NO PRIMAL FEASIBLE SOLUTION", ModelStatus.INFEASIBLE), ("LP HAS NO PRIMAL FEASIBLE SOLUTION", ModelStatus.INFEASIBLE),
            ("PROBLEM HAS NO FEASIBLE SOLUTION", ModelStatus.INFEASIBLE), ("PROBLEM HAS NO DUAL FEASIBLE SOLUTION", UNBOUNDED),
            ("LP HAS UNBOUNDED PRIMAL SOLUTION", UNBOUNDED), ("PROBLEM HAS UNBOUNDED SOLUTION", UNBOUNDED), ("", ModelStatus.NO_SOLUTION),
        ):
            def run(cmd, **options):
                Path(cmd[cmd.index("-w") + 1]).write_text("s bas 3 3 u u 0\ne o f\n")
                return subprocess.CompletedProcess(cmd, 0, f"GLPK Simplex Optimizer\n{text}\n", "")

            with mock.patch("subprocess.run", run), mock.patch.object(type(glpk), "is_available", lambda self: True):
                self.assertEqual(glpk._solve(problem).model_status, expected)

    def test_large_model_is_fast(self):
        """A thousand free variables that depend on each other over time, with decimal numbers."""
        variables = [VariableIR(0, "z", ())]
        equations = [EquationIR(0, "obj", (), EqSense.EQ, {0: 1.0})]
        for t in range(40):
            stock, use, extra = 3 * t + 1, 3 * t + 2, 3 * t + 3
            variables += [VariableIR(stock, f"k{t}", ()), VariableIR(use, f"u{t}", ()), VariableIR(extra, f"i{t}", (), VarType.POSITIVE, 0.0)]
            equations[0].linear_coeffs[extra] = -round(1.03 ** -t, 4)
            line = {stock: 1.0, extra: -1.0, **({stock - 3: -0.95, use - 3: -0.07} if t else {})}
            equations.append(EquationIR(len(equations), "k", (str(t),), EqSense.EQ, line, 0.1))
            equations.append(EquationIR(len(equations), "u", (str(t),), EqSense.EQ, {use: 1.0, stock: -0.33}, 0.0))
            equations.append(EquationIR(len(equations), "d", (str(t),), EqSense.GE, {use: 1.0, stock: 0.2}, 1.0 + 0.02 * t))
        problem = OptimizationProblem("m", ProblemType.LP, ObjSense.MIN, "z", 0, variables, equations)
        plain, proven = SimplexLPSolver(prove=False).solve(problem), SimplexLPSolver().solve(problem)
        self.assertEqual((plain.model_status, proven.model_status), (OPTIMAL, OPTIMAL), proven.message)
        self.assertEqual(plain.objective_value, proven.objective_value)
        self.assertEqual(proven.message, plain.message)  # settled without the rational simplex method


if __name__ == "__main__":
    unittest.main()
