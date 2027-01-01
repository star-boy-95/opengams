"""LP solvers may only say "optimal", "infeasible" or "unbounded" if rational numbers confirm it, MIP solvers if checks do.

``1000*x - 1000.0000000001*y`` with ``x = y`` falls by 1e-10 for each unit, which every solver takes for 0. Each class
below runs the same models with one solver, if it is installed, so that skipped ones can be seen.
"""

from __future__ import annotations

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

from opengams import _backend, run_gams
from opengams.gdx.model import NA
from opengams.ir import (
    EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveResult, SolveStatus, VariableIR, VarType,
)
from opengams.solvers.duality import _Claim, _solve_dense, _solve_exactly, confirm
from opengams.solvers.external import _highs_gave_up, _interpret_highs_result
from opengams.solvers.registry import DEFAULT_REGISTRY
from opengams.solvers.simplex import SimplexLPSolver, _solve_in_rationals

INF = math.inf
RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here
OPTIMAL, UNBOUNDED, UNDECIDED = ModelStatus.OPTIMAL, ModelStatus.UNBOUNDED, ModelStatus.INTERMEDIATE_NONOPTIMAL
UNPROVEN = (UNDECIDED, ModelStatus.INTERMEDIATE_INFEASIBLE)  # with a feasible point, and without one
CLAIMS_INFEASIBLE = (ModelStatus.INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE)

TINY = "1000*x - 1000.0000000001*y"  # times -1 where x and y cannot be positive
FREE, POSITIVE, NEGATIVE = "Variables x, y, z; ", "Positive Variables x, y; Variable z; ", "Negative Variables x, y; Variable z; "


def is_unproven(result):
    return result.model_status in UNPROVEN and result.solve_status == SolveStatus.TERMINATED_BY_SOLVER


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
            self.assertIn(result.model_status, (UNBOUNDED,) if self.settles else (UNBOUNDED, *UNPROVEN), result.message)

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
                self.assertIn(result.model_status, (OPTIMAL,) if rows == 248 else UNPROVEN, result.message)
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
                allowed = (expected,) if self.settles or expected == OPTIMAL else (UNBOUNDED, *UNPROVEN)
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

    def test_sign_of_a_coefficient_that_almost_cancels(self):
        """In floats, sqrt(2)*sqrt(2) - 2 is 4.4e-16. That turns 1e9*(... - 1e-16) from -1e-7 to 3.4e-7, which forces x = 0."""
        for rest, scale, expected in (("- 1e-16", "1e9", 1.0), ("+ 1e-16", "1e9", 0.0), ("- 1e-6", "1", 1.0), ("+ 1e-6", "1e6", 0.0)):
            declare, row = POSITIVE + "x.up = 1; ", f"obj.. z =e= x; e.. {scale}*(sqrt(2)*sqrt(2) - 2 {rest})*x + y =l= 0;"
            clear = rest.endswith("1e-6")
            for result in self.solves([(declare, row, "maximizing")]):
                if RUST and rest == "- 1e-16":  # it settles no product of roots so close to 2, but claims nothing either
                    self.assertIn(result.model_status, UNPROVEN if result.primal else UNPROVEN[1:], result.message)
                elif clear or self.settles and not any(kind in result.message for kind in ("MINLP", "MIQCP")):
                    self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertIn(result.model_status, (OPTIMAL, *UNPROVEN), result.message)
                if result.is_optimal:
                    self.assertAlmostEqual(result.objective_value, expected, msg=result.message)
            for result in self.solves([(declare + "x.lo = 0.8; ", row, "maximizing")]):
                if expected:
                    self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE, result.message)
                elif clear:
                    self.assertIn(result.model_status, CLAIMS_INFEASIBLE, result.message)

    def test_unbounded_between_rows_that_are_nearly_parallel(self):
        """Without sqrt(2)*sqrt(2)*x >= y >= 2.0000000000000004*x, only x = y = 0 is left."""
        for slope, is_unbounded in (("2.0000000000000004", False), ("2", True), ("1.5", True)):
            rows = f"obj.. z =e= x; e.. y =l= sqrt(2)*sqrt(2)*x; f.. y =g= {slope}*x;"
            for result in self.solves([(POSITIVE, rows, "maximizing")]):
                if RUST and self.settles and slope != "1.5":  # as above, it does not settle that sqrt(2)*sqrt(2) is 2
                    self.assertEqual((result.model_status, result.primal), (ModelStatus.INTERMEDIATE_INFEASIBLE, []), result.message)
                elif self.settles:
                    self.assertEqual(result.model_status, UNBOUNDED if is_unbounded else OPTIMAL, result.message)
                else:
                    self.assertNotEqual(result.model_status, OPTIMAL if is_unbounded else UNBOUNDED, result.message)

    def test_numbers_that_are_not_rational(self):
        """Ordinary discount factors keep their verdicts, also with a free variable for the cost of each year."""
        declare = ("Set t / 1*4 /; Positive Variable x(t); Variables z, c(t); Equations obj, cost(t), need(t); ")
        rows = ("obj.. z =e= sum(t, exp(-0.05*ord(t))*c(t)); cost(t).. c(t) =e= 3*x(t) - 2*x(t-1); need(t).. x(t) =g= ord(t)/3;")
        solver = {"solver": self.lp or None}
        for bound, sense, expected in (("", "minimizing", OPTIMAL), ("", "maximizing", UNBOUNDED), ("x.up(t) = 0.1; ", "minimizing", None)):
            result = run_gams(f"{declare}{rows} {bound}Model m /all/; Solve m using LP {sense} z;", **solver).solves[-1].result
            self.assertIn(result.model_status, (expected,) if expected else CLAIMS_INFEASIBLE, result.message)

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


def integer_thresholds():
    yield ("Integer Variables n,k; Variable z; Equations o,d,c; n.lo=-1e7; n.up=1e7; k.lo=-1e7; k.up=1e7;"
           "o.. z =e= 4*n+6*k; d.. n =g= 5; c.. k =g= 4;"), 44
    yield ("Positive Variables x,u; Binary Variable y; Variable z; Equations o,d,c; o.. z =e= 59*y+2.3*x+2e5*u;"
           "d.. x+u =g= 5e-4; c.. x =l= 1e6*y;"), 59.00115
    for far in ("1e4", "1e7", "1e8"):
        for scale, part in ((1, "1e-5"), (10, "5e-7")):
            yield (f"Integer Variable n; Variable z; Equations o,d; n.up={far}; o.. z =e= n;"
                   f"d.. {scale}*n =g= {scale}*(1000+{part});"), 1001


def borderline_minima():
    """Rounding may leave only a tiny violation, or cancellation may prevent verification."""
    for far in ("1e4", "1e7", "1e8"):
        yield (f"Integer Variable n; Variable z; Equations o,d; n.up={far}; o.. z =e= n;"
               "d.. n =g= 1000+5e-7;"), 1001
    for far, c, rhs, best in (("1e8", 1, "1000.0000005", 1001), ("1e9", 1, "1000.0000005", 1001),
                              ("1e7", 1000, "3.0000005", 4), ("1e7", 3, "3.000000002", 4)):
        yield (f"Integer Variable y; Positive Variable x; Variable z; Equations o,d; y.up={far}; x.up={far};"
               f"o.. z =e= y; d.. y-{c}*x =g= {rhs};"), best
    yield ("Set i /1*260/; Integer Variable n; Positive Variable w(i); Variables x,y,z; Equations o,a,b,e;"
           "n.up=100; o.. z =e= 4*n+24+sum(i,w(i)); b.. x-y =e= 1e8; a.. 3*x =e= 300000001; e.. n+3*y =g= 16;"), 84


def integer_minima():
    yield from integer_thresholds()
    for size, kind in ((250, "Integer"), (1, "Integer"), (1, "Binary")):
        yield (f"Set i /1*{size}/; {kind} Variable y; Positive Variables w(i),x,u; Variable z; Equations o,d,c,l;"
               f"{'y.up=1e8;' if kind == 'Integer' else ''} l.. sum(i,w(i)) =g= 1; d.. x+u =e= 1; c.. x =l= 1e6*y;"
               "o.. z =e= 1e6*sum(i,w(i))-1e6+0.2*y+0.01*x+u;"), 0.21
    for size in (1, 84):
        for constant in (0, 1000000000):
            yield (f"Set i /1*{size}/; Integer Variable y(i); Positive Variables x(i),u(i); Variable z; Equations o,d(i),c(i);"
                   f"x.up(i)=1e10; u.up(i)=1e10; y.up(i)=1e10; o.. z =e= {constant}+sum(i,y(i)+0.01*x(i)+5*u(i));"
                   "d(i).. x(i)+u(i) =g= 1; c(i).. x(i) =l= 1e6*y(i);"), constant + size * 1.01
    for constant in (0, 1000000000):
        yield ("Set i /1*250/; Integer Variable n(i); Variable z; Equation o; n.lo(i)=1; n.up(i)=1e10;"
               f"o.. z =e= {constant}+sum(i,n(i));"), constant + 250
    for pad in ("", "Set i /1*247/; Positive Variable w(i);"):
        for far, d in (("1e8", 1), ("1e6", 0.01)):
            yield (pad + "Binary Variable y; Positive Variables x,u; Integer Variables v,k; Variable z; Equations o,c,d,link;"
                   f"v.up={far}; k.up={far}; link.. v =g= k; o.. z =e= 13*y+x+7*u+v+k{'+sum(i,w(i))' if pad else ''};"
                   f"c.. x =l= 1e6*y; d.. x+u =e= {d};"), 7 * d
    yield ("Binary Variable y; Positive Variables x,u; Variable z; Equations o,c,d; x.up=1e4; u.up=1e4;"
           "o.. z =e= 13*y+x+7*u; c.. x =l= 1e6*y; d.. x+u =e= 0.001;"), 0.007
    for size in (0, 251):
        pad = f"Set i /1*{size}/; Positive Variable w(i);" if size else ""
        cost = "+sum(i,w(i))" if size else ""
        for kind in ("Integer", "Free"):
            yield (pad + f"Integer Variable y; {kind} Variable x; Variable z; Equations o,c; x.lo=-inf; x.up=1;"
                   f"y.lo=0.5; y.up=2; o.. z =e= 3*y-x{cost}; c.. x =l= 1e7*(y-0.5);"), 2
        yield (pad + "Integer Variable y; Positive Variables x,u; Variable z; Equations o,c,d; x.up=1;"
               f"y.lo=0.5; y.up=2; o.. z =e= 3*y+u{cost}; c.. x =l= 1e7*(y-0.5); d.. x+u =e= 1;"), 3
    yield ("Set i /1*260/; Positive Variable w(i); Integer Variables n,k; Variable z; Equations o,d,c;"
           "w.up(i)=10; n.lo=-5e5; n.up=5e5; k.lo=-5e5; k.up=5e5; o.. z =e= 1000+13*n+k+sum(i,w(i));"
           "d.. n =g= 10; c.. 0.01*k =g= 0.1;"), 1140
    yield ("Integer Variables n,k; Variable z; Equations o,d,c; n.lo=-1e5; n.up=1e5; k.up=1e5;"
           "o.. z =e= 5*n+5*k; d.. 10000*n =g= 20000; c.. 0.01*k =g= 0.07;"), 45
    yield ("Positive Variables x1,x2; Binary Variable y; Variable z; Equations o,c; x1.up=1e299; x2.up=1e299;"
           "o.. z =e= 1000*y+x1+x2; c.. x1+x2-1e10*y =l= 0;"), 0
    for seed in range(3):
        rng = random.Random(seed)
        half = [round(5e7 * rng.uniform(0.9, 1), rng.choice([1, 3])) for _ in range(50)]
        data = ", ".join(f"{i} {v}" for i, v in enumerate([*half, *(-v for v in half)], 1))
        yield (f"Set i /1*100/, p /1*200/; Parameter a(i) /{data}/; Integer Variables n,k; Variables x(i),z; Positive Variable w(p);"
               "Equations o,e,g,h(i); x.lo(i)=-6e7; x.up(i)=6e7; o.. z =e= 4*n+6*k+sum(p,w(p)); e.. n+sum(i,x(i)) =g= 5;"
               "g.. k =g= 4; h(i).. x(i) =e= a(i);"), 44


def integer_maxima():
    yield ("Integer Variables n,k; Variable z; Equations o,d,c,e; n.lo=-1e4; n.up=1e4; k.lo=-1e4; k.up=1e4;"
           "o.. z =e= -9*n-6*k; d.. 10000*n =g= 60000; c.. 0.1*k =g= 1.1; e.. 10000*n+0.1*k =g= 60001.3;"), -129
    for size in (0, 260):
        pad = f"Set i /1*{size}/; Positive Variable w(i);" if size else ""
        yield (pad + "Integer Variable y; Variables x,z; Equations o,c; x.lo=-4.5e5; x.up=10; y.lo=0.4; y.up=5;"
               f"o.. z =e= x-1000*y{'-sum(i,w(i))' if size else ''}; c.. x-1e6*y =l= -399995;"), -990
    for n in (1000, 1500, 2500):
        yield (f"Set i /1*{n}/; Binary Variables x(i),y; Variable z; Equations o,c;"
               f"o.. z =e= sum(i,x(i))+y; c.. 100*sum(i,x(i))+y =l= {50*n+50};"), n // 2 + 1
    yield ("Set i /1*250/; Binary Variables x(i),a,b; Variable z; Equations o,c;"
           "o.. z =e= sum(i,x(i))+251*(a+b); c.. sum(i,x(i))+1100*(a+b) =l= 1150;"), 301


class IntegerSolutionTests(unittest.TestCase):
    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_closed_capacity_cannot_supply_tiny_demand(self):
        for kind, solver, domain, row in (
            ("mip", "highs", "Binary", "x =l= 100000*y"),
            ("minlp", None, "Integer", "100000*y =g= x"),
            ("miqcp", None, "Binary", "x =e= 100000*y"),
        ):
            text = (f"{domain} Variable y; Positive Variables x,u; Variable z; Equations o,d,c;"
                    f"o.. z =e= 11*y + 35*x + 36*u; d.. x + u =e= 1e-5; c.. {row};"
                    f"Model m /all/; Solve m using {kind} minimizing z;")
            with self.subTest(kind=kind):
                run = run_gams(text, solver=solver).solves[-1]
                self.assertEqual((run.result.model_status, run.result.objective_value), (OPTIMAL, 0.00036))
                levels = {v.symbol: run.result.primal[v.col] for v in run.problem.variables}
                self.assertEqual((levels["x"], levels["u"], levels["y"]), (0, 1e-5, 0))

    @unittest.skipUnless(is_available("scipy"), "needs SciPy")
    def test_tiny_balance_cannot_disappear(self):
        text = ("Binary Variable y; Positive Variables x,u; Variable z; Equations o,d,c;"
                "o.. z =e= 19*y + 32*x + 58*u; c.. 1e6*y =g= x; d.. x + u =e= 1e-7;"
                "Model m /all/; Solve m using mip minimizing z;")
        answer = run_gams(text, solver="scipy").solves[-1].result
        self.assertEqual((answer.model_status, answer.objective_value), (OPTIMAL, 5.8e-6))

    @unittest.skipUnless(is_available("scipy"), "needs SciPy")
    def test_wide_bounds_do_not_change_integer_costs(self):
        for kind, cost, sense, best in (
            ("mip", "o.. z =e= 6*x + 20*y;", "minimizing", 68),
            ("minlp", "o.. -z =e= 6*x + 20*y;", "maximizing", -68),
            ("miqcp", "Variable t; Equation a; o.. z =e= t; a.. t =e= 6*x + 20*y;", "minimizing", 68),
        ):
            text = ("Integer Variables x,y; x.lo=-1e10; y.lo=-1e10; x.up=1e10; y.up=1e10;"
                    f"Variable z; Equations o,d,c; {cost} d.. x =g= 8; c.. y =g= 1;"
                    f"Model m /all/; Solve m using {kind} {sense} z;")
            with self.subTest(kind=kind):
                run = run_gams(text, solver="scipy").solves[-1]
                self.assertEqual((run.result.model_status, run.result.objective_value), (OPTIMAL, best))
                self.assertEqual(run.result.primal[run.problem.objective_col], best)
                self.assertEqual(run.result.equation_levels[0], 0)

    @unittest.skipUnless(is_available("scipy"), "needs SciPy")
    def test_unrelated_balances_do_not_stop_the_recovery_of_costs(self):
        text = ("Integer Variables x,y; x.lo=-1e10; y.lo=-1e10; x.up=1e10; y.up=1e10; Positive Variables u,v;"
                "Variable z,t; Equations o,d,c,h,g; o.. z =e= 6*x + 20*y; d.. x =g= 8; c.. y =g= 1; h.. u + v =e= 1;"
                "g.. 13*t =e= 123456789; Model m /all/; Solve m using mip minimizing z;")
        answer = run_gams(text, solver="scipy").solves[-1].result
        self.assertEqual((answer.model_status, answer.objective_value), (OPTIMAL, 68))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_unrelated_balances_cost_the_second_solve_no_time(self):
        text = ("Set i /i1*i600/; Integer Variables n,k; n.lo=-1e7; n.up=1e7; k.lo=-1e7; k.up=1e7; Positive Variable x(i);"
                "Variables z,t; Equations o,d(i),c,g,h; o.. z =e= 4*n + 6*k; g.. n =g= 5; h.. k =g= 4; c.. 13*t =e= 123456789;"
                "d(i).. 10*x(i) + x(i++1) + x(i++17) + x(i++41) + x(i++97) =e= 0; Model m /all/; m.reslim=3;"
                "Solve m using mip minimizing z;")
        self.assertEqual(run_gams(text, solver="highs").solves[-1].result.objective_value, 44)

    def check_unchanged(self, text, solver, result):
        """A residual within tolerance or a rejected challenger can leave an inherited error."""
        with mock.patch("opengams.solvers.duality._Claim.recheck", lambda claim, highs: claim.result):
            first = run_gams(text, solver=solver).solves[-1].result
        self.assertEqual(replace(result, solve_time=0.0), replace(first, solve_time=0.0))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_integer_optima(self):
        for sense, cases in (("minimizing", integer_minima()), ("maximizing", integer_maxima())):
            for text, best in cases:
                with self.subTest(model=text, best=best):
                    model = f"{text} Model m /all/; Solve m using mip {sense} z;"
                    answer = run_gams(model, solver="highs").solves[-1].result
                    self.assertIn(answer.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), answer.message)
                    self.assertAlmostEqual(answer.objective_value, best, delta=1e-5)

    def test_all_routes(self):
        borderline = list(borderline_minima())
        for text, best in [*integer_thresholds(), *borderline]:
            for kind, solver in (*(("mip", name) for name in ("highs", "scipy", "scip", "glpk") if is_available(name)),
                                 ("mip", None), ("minlp", None), ("miqcp", None)):
                with self.subTest(model=text, solver=solver, kind=kind):
                    model = f"{text} Model m /all/; Solve m using {kind} minimizing z;"
                    answer = run_gams(model, solver=solver).solves[-1].result
                    if answer.objective_value != best and ((text, best) in borderline or
                                                           solver == "glpk" and answer.model_status == ModelStatus.INTERMEDIATE_INFEASIBLE):
                        self.check_unchanged(model, solver, answer)
                        continue
                    self.assertIn(answer.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), answer.message)
                    self.assertAlmostEqual(answer.objective_value, best, delta=1e-6)
                    if answer.model_status == ModelStatus.INTEGER_SOLUTION:
                        self.assertIsNone(answer.mip_gap)
                        self.assertIsNone(answer.best_bound)
                        self.assertIn("tighter bounds", answer.message)

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_large_mixed_rows_are_checked_as_written(self):
        for body, best in (
            ("y.lo=1e9; y.up=1e9+10; o.. z =e= y-1e9+x+sum(i,w(i));"
             "c.. 0.0001*(y-1e9)-10000*x =g= 0.0001*(1+1e-5); d.. x =l= 1;", 2),
            ("y.up=1e6; x.up=1e6; o.. z =e= y+sum(i,w(i)); c.. y-1e7*x+t =g= 1e10+3.0000005; d.. t =e= 1e10;", 4),
        ):
            text = ("Set i /1*251/; Positive Variables w(i),x,t; Integer Variable y; Variable z; Equations o,c,d;"
                    f"{body} Model m /all/; Solve m using mip minimizing z;")
            with self.subTest(best=best):
                result = run_gams(text, solver="highs").solves[-1].result
                self.assertEqual((result.model_status, result.objective_value), (OPTIMAL, best))

    @unittest.skipUnless(is_available("scipy"), "needs SciPy")
    def test_unrelated_roundoff_does_not_disqualify_an_integer_solution(self):
        text = ("Set i /1*251/; Positive Variables w(i),x,u,t,h; Binary Variable y; Variable z; Equations o,c,e,a,b,f;"
                "o.. z =e= 0.001*y+2*u+sum(i,w(i)); c.. x =l= 1000*y; e.. x+u =e= 999.9999;"
                "a.. h =e= 1000; b.. t+h =e= 1000.00001; f.. t =g= 0.00001; Model m /all/; Solve m using mip minimizing z;")
        result = run_gams(text, solver="scipy").solves[-1].result
        self.assertEqual(result.model_status, OPTIMAL)
        self.assertAlmostEqual(result.objective_value, 0.001, delta=1e-9)

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_an_almost_integral_solution_stays(self):
        backend = type(DEFAULT_REGISTRY.get("highs"))
        for sense, demand in (("l", 1e-9), ("e", 1e-5)):
            text = ("Set i /1*251/; Positive Variables w(i),x,t; Binary Variable y; Variable z; Equations o,c,d;"
                    f"o.. z =e= 0.001*y+sum(i,w(i)); c.. x ={sense}= 1000*y; d.. t =g= {demand};"
                    "Model m /all/; m.requestMarginals=0; Solve m using mip minimizing z;")

            def answer(self, part):
                fixed = part.problem_type == ProblemType.LP
                y = 1.0 if fixed else 0.9999999
                t = demand - 2.5e-14 if fixed else (demand if sense == "e" else 0.0)
                values = dict(z=0.001 * y, y=y, x=1000 * y, t=t, w=0.0)
                return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, values["z"],
                                   [values[v.symbol] for v in part.variables], iterations=1, mip_gap=0.0)

            with self.subTest(sense=sense), mock.patch.object(backend, "solve", autospec=True, side_effect=answer) as solve:
                result = run_gams(text, solver="highs").solves[-1].result
                self.assertEqual(solve.call_count, 1)  # 0.9999999 is a 1
                self.assertEqual((result.model_status, result.objective_value, result.iterations), (OPTIMAL, 0.001 * 0.9999999, 1))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_zero_gap_does_not_turn_roundoff_into_an_improvement(self):
        text = ("Set i /1*260/; Positive Variable w(i); Integer Variable n; Variable z; Equations o,c,d(i); n.up=1e6;"
                "o.. z =e= 3*n+sum(i,0.1*w(i)); c.. n =g= 5; d(i).. w(i) =g= 0.1*(1+0.01*ord(i));"
                "Model m /all/; m.optCa=0; m.optCr=0; Solve m using mip minimizing z;")
        result = run_gams(text, solver="highs").solves[-1].result
        self.assertEqual(result.model_status, OPTIMAL)
        self.assertAlmostEqual(result.objective_value, 20.993)

    def test_linear_minlp_routes(self):
        text, best = next(integer_thresholds())
        for solver in ("highs", "scipy", "glpk"):
            if is_available(solver):
                for kind in ("minlp", "miqcp"):
                    answer = run_gams(f"{text} Model m /all/; Solve m using {kind} minimizing z;", solver=solver).solves[-1].result
                    self.assertEqual((answer.model_status, answer.objective_value), (OPTIMAL, best))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_only_a_strict_improvement_counts(self):
        text = ("Integer Variable y; Positive Variable x; Variable z; Equations o,d; y.up=1e7; x.up=1e7;"
                "o.. z =e= y; d.. y-1000*x =g= 3.0000005; Model m /all/; m.requestMarginals=0; Solve m using mip minimizing z;")
        backend = type(DEFAULT_REGISTRY.get("highs"))
        for candidate in ([3.0, 3.0, -5e-10], [4.0, 4.0, 0.0001], [5.0, 5.0, 0.0], []):
            primary = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 4.0, [4.0, 4.0, 0.0], best_bound=4.0,
                                  mip_gap=0.0, nodes=1, iterations=4, equation_levels=[0.0, 4.0], message="first")
            other = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, candidate[0] if candidate else None,
                                candidate, nodes=2, iterations=7)
            expected = replace(primary, duals=[NA] * 2, reduced_costs=[NA] * 3, message="first; fixed-model marginals unavailable")
            with self.subTest(candidate=candidate), mock.patch.object(backend, "_solve", side_effect=[primary, other]):
                result = run_gams(text, solver="highs").solves[-1].result
                self.assertEqual(replace(result, solve_time=0.0), expected)

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_ordinary_knapsack_needs_one_solve(self):
        backend = DEFAULT_REGISTRY.get("highs")
        text = ("Set i /1*1000/; Binary Variables x(i),y; Variable z; Equations o,c;"
                "o.. z =e= sum(i,x(i))+y; c.. 100*sum(i,x(i))+y =l= 50050; Model m /all/; m.requestMarginals=0; Solve m using mip maximizing z;")
        with mock.patch.object(type(backend), "_solve", wraps=backend._solve) as solve:
            result = run_gams(text, solver="highs").solves[-1].result
            self.assertEqual((result.model_status, result.objective_value), (OPTIMAL, 501.0))
            if not RUST:  # the calls of the solver in Python
                self.assertEqual(solve.call_count, 1)

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_an_open_gap_stays_open(self):
        rng = random.Random(101)
        a, b, c = [[rng.randint(low, high) for _ in range(45)] for low, high in ((100, 300), (100, 300), (1, 99))]

        def data(values):
            return ", ".join(f"{i} {v}" for i, v in enumerate(values, 1))

        text = (f"Set i /1*45/, j /1*260/; Parameter a(i) /{data(a)}/, b(i) /{data(b)}/, c(i) /{data(c)}/;"
                "Binary Variable x(i); Integer Variable n; Variables u,v1,z; Positive Variable w(j);"
                "n.lo=-1e8; n.up=1e8; u.lo=-1e8; u.up=1e8; v1.lo=-1e8; v1.up=1e8; Equations o,r1,r2,d,e;"
                "o.. z =e= sum(i,(a(i)+b(i)+c(i)/10000)*x(i))-sum(j,w(j));"
                f"r1.. sum(i,a(i)*x(i)) =l= {sum(a)//2}; r2.. sum(i,b(i)*x(i)) =l= {sum(b)//2};"
                "d.. u-v1 =e= n; e.. n =g= 5; Model m /all/; m.requestMarginals=0; Solve m using mip maximizing z;")
        backend = DEFAULT_REGISTRY.get("highs")
        with mock.patch.object(type(backend), "_solve", wraps=backend._solve) as solve:
            result = run_gams(text, solver="highs").solves[-1].result
            if not RUST:  # the calls of the solver in Python
                self.assertEqual(solve.call_count, 1)
            if result.model_status == OPTIMAL:
                self.assertGreater(result.objective_value, 8869.159)

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_lost_incumbent_at_node_limit(self):
        text = ("Binary Variable y; Positive Variable x; Variable z; Equations o,d,c; o.. z =e= 59*y+x;"
                "d.. x =g= 5e-4; c.. x =l= 1e6*y; Model m /all/; m.nodLim=1; Solve m using mip minimizing z;")
        backend = type(DEFAULT_REGISTRY.get("highs"))
        primary = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 0.0005, [0.0005, 5e-10, 0.0005], nodes=1, mip_gap=0.0)
        fixed = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, ModelStatus.INFEASIBLE)
        with mock.patch.object(backend, "_solve", side_effect=[primary, fixed]):
            result = run_gams(text, solver="highs").solves[-1].result
        self.assertEqual((result.solve_status, result.model_status), (SolveStatus.RESOURCE_INTERRUPT, ModelStatus.NO_SOLUTION))
        self.assertEqual((result.primal, result.objective_value, result.mip_gap, result.best_bound), ([], None, None, None))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_integer_rows_are_exact_even_on_large_models(self):
        text = ("Set i /1*250/; Positive Variable w(i); Integer Variable n; Variable z; Equations o,d; n.up=1e8;"
                "o.. z =e= n+sum(i,w(i)); d.. n =g= 1000.0000000001; Model m /all/; Solve m using mip minimizing z;")
        backend = type(DEFAULT_REGISTRY.get("highs"))

        def answer(self, part):
            n = 1000.0 if part.options.get("_without_presolve") else 1001.0
            return SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, n, [n, n] + [0.0] * 250)

        with mock.patch.object(backend, "_solve", answer):
            result = run_gams(text, solver="highs").solves[-1].result
            self.assertEqual((result.model_status, result.objective_value), (OPTIMAL, 1001.0))

    @unittest.skipUnless(is_available("highs"), "needs HiGHS")
    def test_challenger_limits_and_interrupt(self):
        text, _ = next(integer_thresholds())
        text += " Model m /all/; m.resLim=0.3; m.nodLim=3; m.iterLim=20; Solve m using mip minimizing z;"
        backend = type(DEFAULT_REGISTRY.get("highs"))
        primary = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 44.0, [44.0, 5.0, 4.0], nodes=2, iterations=7)
        with mock.patch.object(backend, "_solve", side_effect=[primary, KeyboardInterrupt]) as solve:
            with self.assertRaises(KeyboardInterrupt):
                run_gams(text, solver="highs")
            options = solve.call_args.args[0].options
            self.assertLessEqual(options["reslim"], 0.3)
            self.assertEqual(options["nodlim"], 1)
            self.assertEqual(options["iterlim"], 13)

    @unittest.skipUnless(is_available("scipy"), "needs SciPy")
    def test_node_budget(self):
        text = ("Integer Variable y; Positive Variables x,u; Variable z; Equations o,d,c; x.up=1e10; u.up=1e10; y.up=1e10;"
                "o.. z =e= y+0.01*x+5*u; d.. x+u =g= 1; c.. x =l= 1e6*y; Model m /all/; m.nodLim={}; Solve m using mip minimizing z;")
        for limit in (1, 2, 3):
            result = run_gams(text.format(limit), solver="scipy").solves[-1].result
            self.assertLessEqual(result.nodes, limit)
            if result.model_status == OPTIMAL:
                self.assertAlmostEqual(result.objective_value, 1.01, places=6)
            elif result.primal:
                self.assertEqual(result.model_status, ModelStatus.INTEGER_SOLUTION)
                self.assertIn(result.objective_value, (1.01, 5.0))


    def test_switch_with_the_solver_named(self):
        """A tiny flow needs its switch, also if the built-in solver is chosen by name."""
        declare = "Binary Variable b; Positive Variable y; Variable z; Equations obj, need, use; y.up = 10; "
        for need, cost in (("5e-8", 1000), ("0.5", 1000.5), ("0", 0)):
            result = run_gams(f"{declare} obj.. z =e= 1000*b + y; need.. y =g= {need}; use.. y =l= 1e8*b; "
                              "Model m /all/; option mip = bnb; Solve m using mip min z;").solves[-1].result
            self.assertAlmostEqual(result.objective_value, cost, places=5)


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


class ConditionTests(unittest.TestCase):
    def test_condition_that_rounding_decides(self):
        """sqrt(2)*sqrt(2) is 2, but 4.4e-16 more in floats: that leaves out a row, or adds one."""
        base = (POSITIVE + "Set i / 1*3 /; Parameter p(i) / 1 1, 2 0.1 /; Equations obj, c(i); x.up = 9; obj.. z =e= x; "
                "Parameter a(i) / 2 0.5 /; ")
        for condition, row, expected in (
            ("sqrt(2)*sqrt(2) - 2 - 1e-16 < 0", "x =l= 1", None), ("sqrt(2)*sqrt(2) - 2 - 1e-16 > 0", "x =g= 10", None),
            ("sqrt(2)*sqrt(2) > 2", "0*x =g= 1", None), ("p(i)*2 > 1 and sqrt(2)*sqrt(2) = 2", "x =l= 1", None),
            # Not these: the difference is large, exactly 0, or does not matter
            ("sqrt(2)*sqrt(2) - 2 - 1e-6 < 0", "x =l= 1", 1), ("1/3 + 1/3 - 2/3", "x =l= 1", 9), ("p(i) and 1/p(i) > 5", "x =l= 1", 1),
            ("0.01 + 0.02 > 0.03", "x =l= 1", 9), ("0.01 + 0.02 - 0.03 > 0", "x =l= 1", 9), ("p(i) + 0.2 >= 0.3", "x =l= 1", 1),  # ties of decimal numbers
            ("sin(a(i)) > 0", "x =l= 1", 1), ("cos(a(i)) < 1 and errorf(a(i)) > 0.5", "x =l= 1", 1), ("arctan(a(i)) < 0", "x =l= 1", 9),
            ("p(i) > 0 or sqrt(2)*sqrt(2) = 2", "x =l= 1", None), ("p(i) >= 0 or sqrt(2)*sqrt(2) = 2", "x =l= 1", 1),
            ("p(i) = 7 and sqrt(2)*sqrt(2) = 2", "x =l= 1", 9), ("sqrt(2)*sqrt(2) = 2 and p(i)*2 > 7", "x =l= 1", 9),
        ):
            for kind in ("lp", "mip", "nlp"):
                with self.subTest(condition=condition, kind=kind):
                    result = run_gams(f"{base} c(i)$({condition}).. {row}; Model m /all/; Solve m using {kind} max z;").solves[-1].result
                    if expected is None:
                        self.assertIn(result.model_status, UNPROVEN, result.message)
                    else:
                        self.assertTrue(result.is_optimal, result.message)
                        self.assertAlmostEqual(result.objective_value, expected, places=6)


class ProofTests(unittest.TestCase):
    def test_reconstructed_objective_sets_the_gap(self):
        for kind, declaration, y in (("lp", "positive", 0.5), ("mip", "binary", 0.0)):
            p = run_gams(f"""
                positive variable x; {declaration} variable y; x.up=1; y.up=1;
                variable z; equation f; f.. z=e=1e16*x+y-1e16;
                model m/all/; solve m using {kind} max z;
            """).solves[0].problem
            self.assertEqual([v.symbol for v in p.variables], ["z", "x", "y"])
            for rel in (1e-6, 5e-7, 0.0):
                for level in (y, 1.0):
                    with self.subTest(kind=kind, optcr=rel, level=level):
                        z = -1e7 + level
                        rough = SolveResult("rough", SolveStatus.NORMAL_COMPLETION, OPTIMAL,
                                            primal=[z, 1 - 1e-9, level], objective_value=z, duals=[1.0])
                        exact = replace(rough, primal=[1.0, 1.0, 1.0], objective_value=1.0)
                        problem = replace(p, options={**p.options, "optcr": rel, "optca": 0.0 if not rel else 1e-9})
                        result = confirm(problem, rough, lambda lp: exact)
                        self.assertEqual(result.is_optimal, level == 1)
                        if result.is_optimal:
                            self.assertEqual(result.objective_value, 1)

    def test_a_fixed_variable_is_a_constant(self):
        """The row as written has 3*0.4 for 3*y, which is no difference. A coefficient that almost cancels is one."""
        for factor, is_misread in (("3", False), ("0.1", False), ("sqrt(2)", False), ("1e9*(sqrt(2)*sqrt(2) - 2 - 1e-16)", True)):
            solved = run_gams(f"{POSITIVE} Equations obj, e; x.up = 9; y.fx = 0.4; obj.. z =e= x; e.. x + {factor}*y + {factor}*x =l= 5; "
                              "Model m /all/; Solve m using lp max z;").solves[-1]
            claim = _Claim(solved.problem, solved.result, SimplexLPSolver(prove=False).solve)
            self.assertEqual(claim.is_misread, is_misread, factor)

    def test_dense_rows_with_numbers_that_are_not_rational(self):
        """60 digits for each number need not take long, and equations that depend on each other are left to the elimination."""
        size = 40
        rows = [({k: Fraction(math.sqrt(n + k + 1) / 10) + (10 if n == k else 0) for k in range(size)}, Fraction(n, 7)) for n in range(size)]
        rows = [({k: a + Fraction(1, 3**(n + k + 60)) for k, a in row.items()}, value) for n, (row, value) in enumerate(rows)]
        found = _solve_dense(rows, INF)
        assert found is not None
        self.assertTrue(all(sum(a * found[k] for k, a in row.items()) == value for row, value in rows))
        self.assertIsNone(_solve_dense([*rows[1:], rows[1]], INF))

    def test_sine_that_floats_cannot_tell_from_a_number(self):
        """sin(1) is 6.7e-18 more than the number, so x = 0 is the only solution, but floats leave out x."""
        for number, status in (("0.8414709848078965", UNDECIDED), ("0.5", OPTIMAL), ("0.9", OPTIMAL)):
            result = run_gams(f"{POSITIVE} Equations obj, e; x.up = 1; obj.. z =e= x; e.. 1e8*(sin(1) - {number})*x + y =l= 0; "
                              "Model m /all/; Solve m using lp max z;").solves[-1].result
            self.assertEqual(result.model_status, status, result.message)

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
        if RUST:  # its limit cannot be changed from here
            return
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
                self.assertTrue(is_unproven(run_gams(text, solver="highs").solves[-1].result))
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
                self.assertTrue(is_unproven(run_gams(text, solver="highs").solves[-1].result))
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
        """The solver reports z = 1 for x = 1, where z = 1.00000001. Its bound and gap are not proven, either."""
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
        self.assertLess(result.best_bound, 1e-9)
        self.assertGreater(result.mip_gap, 0.99)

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

    def test_rounding_in_a_row_of_integers(self):
        """0.1 + 0.2 - 0.3 is 3e-17 in floats. That is no reason to discard the solution."""
        text = ("Binary Variables a, b, y; Variable z; Equations o, c; o.. z =e= 3 - a - b - y; c.. 0.1*a + 0.2*b =e= 0.3*y;"
                "Model m /all/; m.iterLim = 0; Solve m using mip minimizing z;")
        for solver in (name for name in ("highs", "scipy", "glpk") if is_available(name)):
            with self.subTest(solver=solver):
                result = run_gams(text, solver=solver).solves[-1].result
                self.assertEqual((result.objective_value, result.model_status), (0.0, OPTIMAL), result.message)

    def test_noise_of_large_terms_is_no_contradiction(self):
        """The terms cancel to 1e-6, but all integers are integral."""
        for solver, text in (
            ("scipy", "Binary Variables a, b; Positive Variable y; Variable z; Equations o, c, d; z.lo = -1; z.up = 1; c.. a + b =g= 2;"
                      "d.. y =e= 1; o.. 0.0001*z =e= 1000000.4*a + 2000000.4*b - 3000000.8*y;"),
            *((name, "Binary Variables a, b, y; Variable z; Equations o, c; o.. z =e= 3 - a - b - y;"
                     "c.. 10000000000.9*a + 20000000000.5*b =e= 30000000001.4*y;") for name in ("highs", "scipy")),
            *((name, "Set i /1*251/; Positive Variables w(i), y; Binary Variables a, b; Variable z; Equations o, c, d; c.. a + b =g= 2;"
                     "d.. y =e= 1; o.. 0.0001*z =e= 2000002.1*a + 3000000.8*b - 5000002.9*y + sum(i, w(i)); z.lo = -1e6;") for name in ("highs", "scipy")),
        ):
            if is_available(solver):
                with self.subTest(text=text, solver=solver):
                    result = run_gams(text + "Model m /all/; Solve m using mip minimizing z;", solver=solver).solves[-1].result
                    self.assertEqual((result.objective_value, result.model_status), (0.0, OPTIMAL), result.message)

    @unittest.skipUnless(is_available("scipy"), "scipy is not installed")
    def test_no_better_point_is_no_contradiction(self):
        """The solver has y = 0.9999999. The LP with y = 1 reaches a limit, or misses another row by 1e-14."""
        chain = ("Binary Variable y; Positive Variables x, u; Variables t, z; Equations o, c, d, l; o.. z =e= t + 2*u; c.. x =l= 1000*y;"
                 "d.. x + u =e= 999.9999; l.. t =e= 1000*y;")
        for text in (
            chain + "Model m /all/; m.iterLim = 0;",
            chain + "Set i /1*251/; Positive Variable w(i); Equations e, f(i); w.up(i) = 1; f(i).. w(i) =e= 0.07;"
                    "e.. sum(i, 1e6*w(i)) =e= 17570000; Model m /all/;",
            "Integer Variable z; Positive Variables x, u; Equations c, d; c.. x =g= 1e6*(1 - z); d.. x + u =e= 0.1; Model m /all/;",
        ):
            with self.subTest(text=text):
                result = run_gams(text + "Solve m using mip minimizing z;", solver="scipy").solves[-1].result
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, 1000.0 if "=l= 1000" in text else 1.0, delta=1e-3)

    def test_better_only_by_a_magnified_rounding_error(self):
        """1e-5 of 3e10 is one unit of u. And 49.9999 for 50 = 1000 - 950 is no contradiction."""
        many = "Set i /1*251/; Positive Variable w(i); Binary Variable y;"
        for solvers, text, best in (
            (("highs", "glpk"), many + "Variables z, t, u; Equations o, v; u.lo = -1; t.lo = 3e10; v.. 1e-5*u =e= t - 3e10*y; o.. z =e= 1000*u + sum(i, w(i));", 0.0),
            (("highs", "scipy"), many + "Positive Variables x, u; Variable z; Equations o, c, d; o.. z =e= -950 + 1000*y + 2*u + sum(i, w(i)); c.. x =l= 1000*y;"
                    "d.. x + u =e= 999.9999;", 50.0),
            (("highs", "scipy", "glpk"), many + "Variables z, t, u, v, r; Equations o, d, e, f; t.lo = 3e5; u.lo = -0.0001; d.. v =e= t - 3e5*y;"
                                                "e.. r =e= 1000*v; f.. u =e= 1000*r; o.. z =e= 1000*u + sum(i, w(i));", 0.0),
            (("scipy",), many + "Positive Variables x, u; Variable z; Equations o, c, d, g; o.. z =e= -950 + 1000*y + 2*u + sum(i, w(i));"
                                "c.. x =l= 1000*y; d.. x + u =e= 999.9999; g.. z =g= 0;", 50.0),
            (("scipy",), "Set k /1*2/; Positive Variables x(k), u(k); Binary Variables y(k), a; Variables z, t, h, v, r; Equations o, c(k), d(k), e, f, g;"
                         "t.lo = 1; h.lo = -0.0001; v.lo = -1e-10; e.. v =e= 3e5*(t - a); f.. r =e= 1000*v; g.. h =e= 1000*r;"
                         "o.. z =e= -1900 + sum(k, 1000*y(k) + 2*u(k)) + 1000*h; c(k).. x(k) =l= 1000*y(k); d(k).. x(k) + u(k) =e= 999.9991;", 100.0),
            (("scipy",), many + "Positive Variables x, u; Variable z; Equations o, c, d;"
                         "o.. 0.01*z =e= -950 + 1000*y + 2*u + sum(i, w(i)); c.. x =l= 1000*y; d.. x + u =e= 999.9999;", 5000.0),
            (("scipy",), "Set k /1*2/, j /1*64/; Positive Variables x(k,j), u(k,j); Binary Variables a(k), b(k); Variables t(k), z;"
                         "Equations o, c(k), d(k,j), e(k), g(k); g(k).. 0.1*t(k) =e= 100*a(k); c(k).. sum(j, x(k,j)) =l= 1000*a(k);"
                         "d(k,j).. x(k,j) + u(k,j) =e= 15.6249859375; e(k).. a(k) + b(k) =e= 1;"
                         "o.. z =e= -1900 + sum(k, t(k) + 2*sum(j, u(k,j)) + 10*b(k));", 100.0),
            (("scipy",), "Set k /1*2/, j /1*64/; Positive Variables x(k,j), u(k,j); Binary Variables a(k), b(k); Variables t(k), z;"
                         "Equations o, c(k), d(k,j), e(k), g(k); g(k).. t(k) =e= 100*a(k); c(k).. sum(j, x(k,j)) =l= 1000*a(k);"
                         "d(k,j).. x(k,j) + u(k,j) =e= 15.6249859375; e(k).. a(k) + b(k) =e= 1;"
                         "o.. z =e= -2300 + sum(k, 12*t(k) + 2*sum(j, u(k,j)) + 10*b(k));", 100.0),
        ):
            for solver in filter(is_available, solvers):
                with self.subTest(text=text, solver=solver):
                    result = run_gams(text + "Model m /all/; Solve m using mip minimizing z;", solver=solver).solves[-1].result
                    if RUST and text.startswith("Set k /1*2/, j"):
                        # It returns the true optimum, without a proof. Python calls a point optimal that is 2e-3 better,
                        # as far as the tolerances allow.
                        self.assertEqual(result.model_status, ModelStatus.INTEGER_SOLUTION, result.message)
                        self.assertAlmostEqual(result.objective_value, best, places=6)
                        continue
                    self.assertEqual(result.model_status, OPTIMAL, result.message)
                    self.assertAlmostEqual(result.objective_value, best, delta=2e-2)

    def test_better_solution_of_a_large_model(self):
        """More than 250 columns, so without the rational simplex method: the point is repaired and checked exactly."""
        many = "Set i /1*260/; Positive Variable w(i); Equation p(i); p(i).. w(i) =g= 0.1*(1 + 0.01*ord(i));"
        for text, best in (
            ("Integer Variables n, k; Variable z; Equations o, a, b; n.lo = -1e7; n.up = 1e7; k.lo = -1e7; k.up = 1e7; a.. n =g= 5; b.. k =g= 4;"
             "o.. z =e= 4*n + 6*k + sum(i, 0.1*w(i));", 49.993),
            ("Binary Variable y; Positive Variables x, u; Variable z; Equations o, c, d; c.. x =l= 1e5*y; d.. x + u =e= 0.0005;"
             "o.. z =e= 59*y + 2.3*x + 1e6*u + sum(i, 0.1*w(i));", 64.99415),
        ):
            for solver in (name for name in ("highs", "scipy") if is_available(name)):
                with self.subTest(text=text, solver=solver):
                    result = run_gams(many + text + "Model m /all/; Solve m using mip minimizing z;", solver=solver).solves[-1].result
                    self.assertIn(result.model_status, (OPTIMAL, ModelStatus.INTEGER_SOLUTION), result.message)
                    self.assertAlmostEqual(result.objective_value, best, places=6)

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
