"""MINLP, MIQCP and their relaxations, and rows with huge constants in all nonlinear models.

Expected values are closed forms, enumerations or a literature value (Duran and Grossmann 1986, example 1). Where IPOPT
or HiGHS is installed, the same tests run with them.
"""

from __future__ import annotations

import itertools
import math
import os
import random
import stat
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

from opengams import _backend, run_gams
from opengams.api import Container, Equation, Model, Variable, exp, log
from opengams.errors import OpenGAMSError, SolverError
from opengams.ir import (
    EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveResult, SolveStatus, VariableIR, VarType,
    verify_primal_feasibility,
)
from opengams.lang.ad import NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.precise import precise_interval
from opengams.solvers.bonmin import export_nl, read_sol
from opengams.solvers.duality import dual_bound
from opengams.solvers.external import HiGHSSolver
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.relaxation import Box, Infeasible, Relaxation, Row, _eliminate, _is_psd, form_of, tighten
from opengams.solvers.simplex import SimplexLPSolver

HAS_IPOPT = IPOPTSolver().is_available()
RUST = _backend.select()[1] is not None  # the engine of run_gams here
NLP_SOLVERS = ("auglag", "ipopt") if HAS_IPOPT else ("auglag",)
DEFAULT_NLP = "ipopt" if HAS_IPOPT else "auglag"
OPTIMAL, LOCAL, INTEGER = ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTEGER_SOLUTION
CLAIMS_POINT = (OPTIMAL, LOCAL, INTEGER, ModelStatus.INTERMEDIATE_NONOPTIMAL)
CLAIMS_INFEASIBLE = (ModelStatus.INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE)

DECLARE = "Binary Variable b; Integer Variable n; Positive Variable x; Variables y, z; n.up = 10; "
END = " Model m /all/; "


def solve(source, solver=None):
    return run_gams(source, solver=solver).solves[-1].result


class Case(unittest.TestCase):
    def check(self, source, objective, status=OPTIMAL, places=5):
        ctx = run_gams(source)
        result = ctx.solves[-1].result
        self.assertEqual(result.model_status, status, result.message)
        self.assertAlmostEqual(result.objective_value, objective, places=places)
        problem = ctx.solves[-1].problem
        self.assertTrue(verify_primal_feasibility(problem, result.primal, feas_tol=2e-6)[0])
        return ctx


class ConvexTests(Case):
    SYNTHESIS = """
            Positive Variables x1, x2, x3; Binary Variables y1, y2, y3; Variable z; x1.up = 2; x2.up = 2; x3.up = 1;
            Equations o, c1, c2, c3, c4, c5, c6;
            o..  z =e= 5*y1 + 6*y2 + 8*y3 + 10*x1 - 7*x3 - 18*log(x2 + 1) - 19.2*log(x1 - x2 + 1) + 10;
            c1.. 0.8*log(x2 + 1) + 0.96*log(x1 - x2 + 1) - 0.8*x3 =g= 0;
            c2.. log(x2 + 1) + 1.2*log(x1 - x2 + 1) - x3 - 2*y3 =g= -2;
            c3.. x2 - x1 =l= 0;  c4.. x2 - 2*y1 =l= 0;  c5.. x1 - x2 - 2*y2 =l= 0;  c6.. y1 + y2 =l= 1;
            Model m /all/; """

    def test_process_synthesis(self):
        ctx = self.check(self.SYNTHESIS + "Solve m using MINLP minimizing z;", 6.00976, places=4)
        self.assertEqual([round(ctx.vars[name].level[()]) for name in ("y1", "y2", "y3")], [0, 1, 0])

    def test_portfolio_with_few_assets(self):
        """Independent assets: the k with the least variance, weighted by their precision."""
        variances = [0.09, 0.04, 0.16, 0.05, 0.02]
        best = 1.0 / sum(sorted((1.0 / v for v in variances), reverse=True)[:2])
        data = ", ".join(f"{n} {v}" for n, v in enumerate(variances, 1))
        ctx = self.check(f"""
            Set i /1*5/; Parameter s(i) /{data}/; Positive Variable w(i); Binary Variable y(i); Variable z;
            Equations budget, link(i), few, risk; budget.. sum(i, w(i)) =e= 1; link(i).. w(i) =l= y(i);
            few.. sum(i, y(i)) =l= 2; risk.. z =e= sum(i, s(i)*sqr(w(i)));
            Model m /all/; Solve m using MIQCP minimizing z;""", best)
        self.assertEqual([round(ctx.vars["y"].level[(str(i),)]) for i in range(1, 6)], [0, 1, 0, 0, 1])

    def test_quadratic_knapsack(self):
        """Pure integer, with products of binaries, so the relaxation is not convex but all points can be checked."""
        value, weight = [5, 3, 8, 6, 2, 7], [2, 1, 4, 3, 1, 3]
        pairs = {(0, 1): 4, (1, 4): 3, (2, 5): 1, (3, 5): -5}
        best = max(
            sum(v * p for v, p in zip(value, pick)) + sum(q * pick[i] * pick[j] for (i, j), q in pairs.items())
            for pick in itertools.product((0, 1), repeat=6) if sum(w * p for w, p in zip(weight, pick)) <= 8)
        terms = " + ".join([f"{v}*x('{i}')" for i, v in enumerate(value)] + [f"({q})*x('{i}')*x('{j}')" for (i, j), q in pairs.items()])
        load = " + ".join(f"{w}*x('{i}')" for i, w in enumerate(weight))
        for kind in ("MINLP", "MIQCP"):
            self.check(f"Set i /0*5/; Binary Variable x(i); Variable z; Equations c, o; c.. {load} =l= 8; o.. z =e= {terms};"
                       f"Model m /all/; Solve m using {kind} maximizing z;", best)

    def test_exponentials_and_logarithms(self):
        def cost(n):  # the rest is convex in x, so x sits at its lower bound or at the root of the derivative
            low = max(0.0, 4.5 - n)
            xs = [low + k * (5.0 - low) / 20000 for k in range(20001)]
            return min(math.exp(0.5 * v) - math.log(1 + v) for v in xs) + (n - 2.6) ** 2

        self.check(DECLARE + "x.up = 5; Equations o, c; c.. x + n =g= 4.5; o.. z =e= exp(0.5*x) + sqr(n - 2.6) - log(1 + x);"
                   + END + "Solve m using MINLP minimizing z;", min(map(cost, range(11))))

    def test_free_variables_and_curved_constraints(self):
        self.check(DECLARE + "Equations o, c; c.. sqr(y) =l= n; o.. z =e= y - 0.3*n;" + END + "Solve m using MIQCP max z;",
                   max(math.sqrt(n) - 0.3 * n for n in range(11)))
        self.check(DECLARE + "Equations o, p; o.. z =g= sqr(n - 1.4) + sqr(x - 1); p.. z =g= n;" + END + "Solve m using MINLP min z;", 1.0)

    def test_product_with_binary(self):
        """Not convex until the binary is fixed, which the search does."""
        self.check(DECLARE + "x.up = 4; Equations o, c; c.. x =g= 1; o.. z =e= x*b + 3*(1 - b) + sqr(x - 1);" + END
                   + "Solve m using MINLP min z;", 1.0)

    def test_marginals_and_attributes(self):
        ctx = run_gams(DECLARE + "Equations o, c; c.. x + n =g= 2.5; o.. z =e= sqr(x) + 10*sqr(n - 2);" + END
                       + "Solve m using MINLP min z; Parameter s; s = m.modelStat; Parameter k; k = m.nodUsd;")
        self.assertAlmostEqual(ctx.eqs["c"].marginal[()], 1.0, places=4)
        self.assertEqual(ctx.params["s"].get(()), 1.0)
        self.assertGreaterEqual(ctx.params["k"].get(()), 1.0)

    def test_linear_model_goes_to_mip(self):
        result = solve(DECLARE + "Equations o, c; c.. 3*n + 2*x =l= 10.5; o.. z =e= 2*n + x;" + END + "Solve m using MINLP max z;")
        self.assertEqual((result.model_status, round(result.objective_value, 6)), (OPTIMAL, 6.75))
        self.assertNotEqual(result.solver_name, "minlp")
        chosen = solve(DECLARE + "Equations o, c; c.. 3*n + 2*x =l= 10.5; o.. z =e= 2*n + x;" + END + "Solve m using MINLP max z;", "minlp")
        self.assertEqual((chosen.model_status, round(chosen.objective_value, 6)), (OPTIMAL, 6.75))


class RelaxedTests(Case):
    MODEL = DECLARE + "Equations o, c; c.. n =l= 2.5; o.. z =e= 5*n - sqr(n) + b - 2*sqr(b);" + END

    def test_discrete_variables_become_continuous(self):
        for kind in ("RMINLP", "RMIQCP"):
            for solver in NLP_SOLVERS:
                result = solve(self.MODEL + f"Solve m using {kind} max z;", solver)
                self.assertEqual(result.model_status, LOCAL, result.message)
                self.assertAlmostEqual(result.objective_value, 6.25 + 0.125, places=4)
        self.check(self.MODEL + "Solve m using MIQCP max z;", 6.0)

    def test_bounds_of_binaries_stay(self):
        source = DECLARE + "b.up = 7; Equations o; o.. z =e= sqr(b - 3);" + END
        self.assertAlmostEqual(solve(source + "Solve m using RMINLP min z;").objective_value, 4.0, places=4)
        self.check(source + "Solve m using MINLP min z;", 4.0)

    def test_type_is_kept(self):
        ctx = run_gams(self.MODEL + "Solve m using RMINLP max z; Solve m using MINLP max z;")
        self.assertEqual([record.problem.problem_type for record in ctx.solves], [ProblemType.RMINLP, ProblemType.MINLP])


class NonconvexTests(Case):
    """Local optima must not be called global, and local failures not infeasible."""

    def test_local_basins(self):
        # The start leads to the worse basin near 2. The best is near -2, with b = 1
        result = solve(DECLARE + "y.lo = -3; y.up = 3; y.l = 2; Equations o; o.. z =e= power(y,4) - 8*sqr(y) + y + 2*b*y + b;"
                       + END + "Solve m using MINLP min z;")
        self.assertEqual((result.model_status, result.solve_status), (INTEGER, SolveStatus.NORMAL_COMPLETION), result.message)
        result = solve("Variables y, z; y.l = 2; Equation o; o.. z =e= power(y,4) - 8*sqr(y) + y; Model m /all/; Solve m using MINLP min z;")
        self.assertEqual(result.model_status, LOCAL)

    def test_never_optimal_with_continuous_basins(self):
        for objective in ("sin(3*y) + 0.1*sqr(y - 2) + b", "y*x + b*y", "sqr(sqr(y) - 4) + y + n", "cos(y) + 0.05*y*n"):
            for start in (-3, 0.1, 3):
                with self.subTest(objective, start=start):
                    result = solve(DECLARE + f"y.lo = -4; y.up = 4; x.up = 3; y.l = {start}; x.l = 1; Equations o, c; o.. z =e= {objective};"
                                   " c.. x + n =g= 1;" + END + "Solve m using MINLP min z;")
                    self.assertIn(result.model_status, (INTEGER, OPTIMAL))
                    if result.model_status == OPTIMAL:  # only with a proof, so nothing on a grid is better
                        def f(b, n, x, y):
                            return eval(objective, {"sin": math.sin, "cos": math.cos, "sqr": lambda v: v * v}, dict(b=b, n=n, x=x, y=y))

                        grid = min(f(b, n, x / 4, y / 10) for b in (0, 1) for n in range(11) for x in range(13)
                                   for y in range(-40, 41) if x / 4 + n >= 1)
                        self.assertLessEqual(result.objective_value, grid + 1e-6)

    def test_local_failure_is_not_infeasible(self):
        # Feasible only near y = 3.46 and for n >= 5, where the local solver rarely arrives
        result = solve(DECLARE + "y.lo = -4; y.up = 4; Equations o, c; c.. sin(5*y) + 0.1*y =g= 1.35 - 0.001*n; o.. z =e= sqr(n);"
                       + END + "m.resLim = 5; Solve m using MINLP min z;")
        self.assertNotIn(result.model_status, (OPTIMAL, *CLAIMS_INFEASIBLE))

    def test_proven_infeasible(self):
        for rows in ("c.. n*n =e= 47;", "c.. sqr(n) + sqr(x) =l= -1;", "c.. exp(x) + n =l= 0.5;", "c.. log(-x) =l= 5;"):
            with self.subTest(rows):
                result = solve(DECLARE + f"Equations o, c; {rows} o.. z =e= n + sqr(x);" + END + "Solve m using MINLP min z;")
                self.assertEqual((result.model_status, result.primal), (ModelStatus.INTEGER_INFEASIBLE, []), result.message)

    def test_unbounded(self):
        result = solve(DECLARE + "Equations o; o.. z =e= y - sqr(n);" + END + "Solve m using MINLP max z;")
        self.assertEqual(result.model_status, ModelStatus.UNBOUNDED, result.message)

    def test_random_models_against_enumeration(self):
        """No point of a grid may contradict a verdict."""
        rng = random.Random(5)
        names = {"exp": math.exp, "log": math.log, "sqr": lambda v: v * v, "sin": math.sin, "max": max, "abs": abs}
        seen = set()
        for _ in range(60):
            def term():
                a, v, w = round(rng.uniform(-3, 3), 1), rng.choice("nbx"), rng.choice("nx")
                return "(" + rng.choice((f"{a}*{v}", f"{abs(a)}*sqr({v}-{w}+{abs(a)})", f"{a}*{v}*{w}", f"{a}*exp(0.4*{v})", f"{a}*sin({v})",
                                         f"{a}*log({v}+1)", f"{abs(a)}*max({v},0.5*{w})", f"{a}*abs({v}-1.5)")) + ")"

            objective, row, limit = f"{term()}+{term()}", f"{term()}+{term()}", round(rng.uniform(-1, 5), 1)
            source = (DECLARE + f"n.up = 3; x.up = 2; Equations o, c; c.. {row} =l= {limit}; o.. z =e= {objective};" + END
                      + "m.optcr = 0; Solve m using MINLP min z;")
            result = solve(source)
            seen.add(result.model_status)
            points = [dict(n=n, b=b, x=k / 20) for n in range(4) for b in (0, 1) for k in range(41)]
            values = [eval(objective, names, p) for p in points if eval(row, names, p) <= limit]
            if values and result.model_status == OPTIMAL:
                self.assertLessEqual(result.objective_value, min(values) + 1e-5 * max(1.0, abs(min(values))), source)
            if values:
                self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE, source)
        self.assertLessEqual({OPTIMAL, INTEGER, ModelStatus.INTEGER_INFEASIBLE}, seen)


    def test_gap_beside_a_large_objective(self):
        """The best solution is 62 below 1e9. An open gap of 70 is within 1e-6 of the objective, but not within optcr = 0."""
        source = """Binary Variable b; Variables x, u, y, w, z; Equations c, q, o;
            y.lo = 0; y.up = 1; w.lo = 0; w.up = 1; x.lo = 0; x.up = 2; u.lo = 0; u.up = 4;
            c.. y + w =e= 1; q.. u =e= sqr(x); o.. z =e= 1e9*y + 1e9*w + b + 40*u - 60*u*x + 20*sqr(u);
            Model m /all/; m.optca = 0; m.optcr = %s; Solve m using miqcp min z;"""
        for optcr, statuses in (("0", (INTEGER,)), ("1e-6", (OPTIMAL,))):
            result = solve(source % optcr)
            if result.model_status == OPTIMAL:
                self.assertLessEqual(abs(result.objective_value - result.best_bound), float(optcr) * 1e9 + 11, result.message)
            else:
                self.assertIn(result.model_status, statuses, result.message)

    def test_small_gap_beside_a_large_objective(self):
        """With 1e9*(y + w) = 1e9 the best solution is 0.124 below 1e9. A point with a gap of 0.88 is no proven optimum."""
        source = """Binary Variable b; Variables x, u, y, w, z; Equations c, q, o;
            y.lo = 0; y.up = 1; w.lo = 0; w.up = 1; x.lo = 0; x.up = 2; u.lo = 0; u.up = 4;
            c.. y + w =e= 1; q.. u =e= sqr(x); o.. z =e= 1e9*y + 1e9*w + b + 0.4*u - 0.6*u*x + 0.2*sqr(u);
            Model m /all/; m.optca = 0; m.optcr = 0; Solve m using miqcp min z;"""
        result = solve(source)
        self.assertFalse(result.model_status == OPTIMAL and result.objective_value - result.best_bound > 0.1, result.message)

    def test_ordinary_models_are_proven_without_any_gap(self):
        """The first bound is what the row o says with its tolerance, 1e-6 too low. More tangents close that gap."""
        source = """Positive Variables x, y; Binary Variables b, c; Variable z; Equations o, d, u, v; x.up = 5; y.up = 5;
            o.. z =e= %s + 1.18*sqr(x - 3.46) + 0.9*y*log(y + 1) + 0.65*b + 2.84*c;
            d.. x + y =g= 1.94; u.. x =l= 5*b; v.. y =l= 5*c;
            Model m /all/; m.optca = 0; m.optcr = 0; Solve m using minlp min z;"""
        for constant in (0, 50000):
            result = solve(source % constant)
            self.assertEqual(result.model_status, OPTIMAL, result.message)
            self.assertAlmostEqual(result.objective_value, constant + 0.65, places=5)


class ExactnessTests(Case):
    def test_integers_are_exact_and_within_bounds(self):
        for bounds, expected in (("n.lo = 1.5; n.up = 2.7;", 2), ("n.lo = -5; n.up = -1.5;", -2), ("n.fx = 4;", 4)):
            ctx = run_gams(DECLARE + bounds + "Equations o; o.. z =e= sqr(n - 1) + sqr(x - 0.5);" + END + "Solve m using MINLP min z;")
            self.assertEqual((ctx.solves[0].result.model_status, ctx.vars["n"].level[()]), (OPTIMAL, expected))
        for bounds in ("n.lo = 1.5; n.up = 1.7;", "n.fx = 0.5;"):
            result = solve(DECLARE + bounds + "Equations o; o.. z =e= sqr(n);" + END + "Solve m using MINLP min z;")
            self.assertEqual(result.model_status, ModelStatus.INTEGER_INFEASIBLE)

    def test_big_m_does_not_leak(self):
        """b = 1e-7 would allow x = 1, but is not integral."""
        ctx = self.check(DECLARE + "Equations o, c; c.. x =l= 1e7*b; o.. z =e= sqr(x - 1) + 0.5*b;" + END + "Solve m using MINLP min z;", 0.5)
        self.assertEqual(ctx.vars["b"].level[()], 1.0)

    def test_verification(self):
        variables = [VariableIR(0, "z", ()), VariableIR(1, "n", (), var_type=VarType.INTEGER)]
        row = EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1))))
        for kind in (ProblemType.MINLP, ProblemType.MIQCP):
            problem = OptimizationProblem("m", kind, ObjSense.MIN, "z", 0, variables, [row])
            self.assertTrue(verify_primal_feasibility(problem, [4.0, 2.0])[0])
            self.assertFalse(verify_primal_feasibility(problem, [4.41, 2.1])[0])
            self.assertFalse(verify_primal_feasibility(problem, [4.1, 2.0])[0])
        relaxed = OptimizationProblem("m", ProblemType.RMINLP, ObjSense.MIN, "z", 0, variables, [row])
        self.assertTrue(verify_primal_feasibility(relaxed, [4.41, 2.1])[0])

    def test_undefined_points_are_no_solutions(self):
        self.check(DECLARE + "Equations o; o.. z =e= log(n) + 0.01*sqr(n - 5);" + END + "Solve m using MINLP min z;", 0.16)
        # The row says nothing but that log(n) exists
        ctx = run_gams(DECLARE + "Equations o, f; f.. log(n) =n= 0; o.. z =e= sqr(n);" + END + "Solve m using MINLP min z;")
        self.assertEqual((ctx.solves[0].result.model_status, ctx.vars["n"].level[()]), (INTEGER, 1.0))
        # sqrt(0) has a value, though no derivative
        self.check(DECLARE + "Equations o; o.. z =e= sqrt(n) + n;" + END + "Solve m using MINLP min z;", 0.0)

    def test_gap_behind_a_constant(self):
        """1e-6 of 1e10 is more than the whole objective, so optcr stops early, but not with a claim."""
        rows = "Equations o, c; c.. x =l= 0.4 + 0.6*b; o.. z =e= 1e10 + sqr(x) - 0.9*b;"
        result = solve(DECLARE + rows + END + "Solve m using MINLP max z;")
        if result.model_status == OPTIMAL:
            self.assertAlmostEqual(result.objective_value - 1e10, 0.16, places=4)
        result = solve("option optcr = 0, optca = 0;" + DECLARE + rows + END + "Solve m using MINLP max z;")
        self.assertAlmostEqual(result.objective_value - 1e10, 0.16, places=4)

    def test_tiny_objective(self):
        result = solve("option optcr = 0, optca = 0;" + DECLARE + "x.up = 1; Equations o, c; c.. x =l= 1.4 - b; o.. z =e= 1e-9*(x + sqr(x) + 0.1*b);"
                       + END + "Solve m using MINLP max z;")
        if result.model_status == OPTIMAL:
            self.assertAlmostEqual(result.objective_value * 1e9, 2.0, places=3)

    def test_cancelled_constants(self):
        for row, best in (("sqr(x) + 1e16 - 1e16 =g= 4", 2.0), ("(1e16 + 1) - 1e16 - x =l= 0", 1.0)):
            for hold in (0, 1):
                result = solve(DECLARE + f"Equations o, c; c.. {row}; o.. z =e= x + sqr(n);" + END
                               + f"m.holdFixed = {hold}; Solve m using MINLP min z;")
                self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE)
                if result.model_status in (OPTIMAL, INTEGER):
                    self.assertAlmostEqual(result.objective_value, best, places=4)


class HugeConstantTests(Case):
    """y - x = 1e16 + 8 is off by 8 for x = 0, which is little beside 1e16, but nothing can make up for it."""

    def run_all(self, bounds, row, holds=(0, 1)):
        """The results of all model types and solvers, collected before anything is checked."""
        results = []
        for kind, hold in itertools.product(("NLP", "QCP", "DNLP", "RMINLP", "MINLP", "MIQCP"), holds):
            for solver in (None,) if kind.startswith("M") else NLP_SOLVERS:
                extra = " + sqr(n)" if "MI" in kind else ""
                results.append(solve(
                    f"Integer Variable n; n.up = 3; Positive Variable x; Variables y, z; {bounds} Equations e, o; e.. {row}; "
                    f"o.. z =e= x{extra}; Model m /all/; m.holdFixed = {hold}; Solve m using {kind} minimizing z;", solver))
        return results

    def test_infeasible_by_a_little_of_a_lot(self):
        for row in ("y - x =e= 1e16 + 8", "y - x =g= 1e16 + 8", "1e-9*y - 1e-9*x =e= 1e7 + 8e-9"):
            for result in self.run_all("y.fx = 1e16;", row):
                self.assertNotIn(result.model_status, (OPTIMAL, LOCAL, INTEGER), result.message)
        for bounds in ("y.up = 1e16;", "y.lo = 1e16 - 4; y.up = 1e16;"):
            for result in self.run_all(bounds, "y - x =e= 1e16 + 8", holds=(0,)):
                self.assertNotIn(result.model_status, (OPTIMAL, LOCAL, INTEGER), result.message)

    def test_valid_solution_still_passes(self):
        for result in self.run_all("y.fx = 1e16;", "y - x =e= 1e16"):
            self.assertIn(result.model_status, (OPTIMAL, LOCAL, INTEGER), result.message)
            self.assertAlmostEqual(result.objective_value, 0.0, places=5)

    def test_what_floats_cannot_tell(self):
        """1e16 - 1 is no float. The solution is x = 1, and x = 0 looks as good to a solver."""
        for result in self.run_all("y.fx = 1e16;", "y - x =e= 1e16 - 1", holds=(0,)):
            if RUST and result.solver_name == "minlp":  # its search takes no point that floats cannot check
                self.assertEqual((result.model_status, result.primal), (ModelStatus.INTERMEDIATE_NONOPTIMAL, []), result.message)
                continue
            self.assertIn(result.model_status, (OPTIMAL, LOCAL, INTEGER), result.message)
            self.assertAlmostEqual(result.objective_value, 1.0, places=5)
        for result in self.run_all("y.fx = 1e16;", "y - x =e= 1e16 - 1", holds=(1,)):
            if result.model_status in (OPTIMAL, LOCAL, INTEGER):
                self.assertAlmostEqual(result.objective_value, 1.0, places=5)

    def test_offsets_are_undone(self):
        """Levels and marginals are those of the model, also where the fixed variable is in a nonlinear row as well."""
        for solver in NLP_SOLVERS:
            for extra in ("", " + 1e-20*y*x"):
                ctx = run_gams(f"Positive Variable x; Variables y, w, z; y.fx = 1e12; w.fx = 3; Equations e, o; e.. 2*y - x + w =l= 2e12 - 4;"
                               f"o.. z =e= sqr(x){extra}; Model m /all/; Solve m using NLP min z;", solver=solver)
                self.assertEqual(ctx.solves[0].result.model_status, LOCAL, ctx.solves[0].result.message)
                self.assertEqual((ctx.vars["y"].level[()], ctx.vars["w"].level[()]), (1e12, 3.0))
                self.assertAlmostEqual(ctx.vars["x"].level[()], 7.0, places=5)
                self.assertAlmostEqual(ctx.eqs["e"].level[()], 2e12 - 4, places=2)
                self.assertAlmostEqual(ctx.eqs["e"].marginal[()], -14.0, places=3)
                self.assertAlmostEqual(ctx.vars["y"].marginal[()], 28.0, places=3)

    def test_offset_in_nonlinear_rows(self):
        for solver in (*NLP_SOLVERS, "minlp"):
            kind = "MINLP" if solver == "minlp" else "NLP"
            for value in ("1e12", "1e16"):
                result = solve(f"Positive Variable x; Variables y, z; y.fx = {value}; Equations e, o; e.. y - x =e= {value} - 4;"
                               f"o.. z =e= sqr(x) + y/{value} + log(y)*x; Model m /all/; Solve m using {kind} min z;", solver)
                self.assertIn(result.model_status, (LOCAL, OPTIMAL), result.message)
                self.assertAlmostEqual(result.objective_value, 17 + 4 * math.log(float(value)), places=4)

    def test_tolerance_needs_a_variable_that_can_move(self):
        def off(low, high, value, residual, sense=EqSense.EQ, kind=ProblemType.NLP):
            variables = [VariableIR(0, "z", ()), VariableIR(1, "y", (), lower=low, upper=high)]
            row = EquationIR(0, "e", (), sense, {1: 1.0}, value - residual)
            return verify_primal_feasibility(OptimizationProblem("m", kind, ObjSense.MIN, "z", 0, variables, [row]), [0.0, value], 1e-6)[0]

        self.assertTrue(off(0.0, math.inf, 1e9, 0.5))
        self.assertFalse(off(0.0, math.inf, 1e9, 5.0))
        self.assertFalse(off(1e9, 1e9 + 1, 1e9, 0.5))  # y would have to fall below its bound
        self.assertTrue(off(1e9, 1e9 + 1, 1e9, -0.5))
        self.assertTrue(off(1e9, 1e9 + 1, 1e9, 0.5, EqSense.GE))
        self.assertFalse(off(1e9, 1e9, 1e9, 0.5))

    def test_solution_beyond_a_large_bound(self):
        """IPOPT relaxes bounds by 1e-10 of their size. Then the row has to hold on the bound."""
        variables = [VariableIR(0, "x", (), lower=0.0), VariableIR(1, "y", (), upper=1e16)]
        row = EquationIR(0, "e", (), EqSense.EQ, {1: 1.0, 0: -1.0}, 1e16 + 8)
        problem = OptimizationProblem("m", ProblemType.NLP, ObjSense.MIN, "x", 0, variables, [row])
        self.assertFalse(verify_primal_feasibility(problem, [0.0, 1e16 + 8], 1e-6)[0])


class UnboundedColumnTests(Case):
    """A slope towards infinity counts, however small it is, but the rounding of the LP solver's multipliers does not."""

    FREE = "Variables x, y, z; Binary Variable b; "
    ZERO_GAP = END + "m.optCa = 0; m.optCr = 0; "
    TINY = "1000*x - 1000.0000000001*y"

    def both(self, source):
        return [solve(source + self.ZERO_GAP + f"Solve m using {kind} minimizing z;") for kind in ("MINLP", "MIQCP")]

    def test_unbounded_is_not_optimal(self):
        """x = y to infinity improves the objective by 1e-10 for each unit."""
        for declare in (self.FREE, "Positive Variables x, y; Variable z; Binary Variable b; "):
            for square in ("sqr(b)", "-sqr(b)"):
                for result in self.both(declare + f"Equations obj, e; obj.. z =e= {square} + {self.TINY}; e.. x =e= y;"):
                    self.assertIn(result.model_status, (INTEGER, ModelStatus.UNBOUNDED), result.message)

    def test_feasible_far_out_is_not_infeasible(self):
        """x = y = 2e10 is a solution."""
        for declare, objective in (("Variables x, y, z; ", "sqr(x - y)"), (self.FREE, "sqr(b)")):
            source = declare + f"Equations obj, e, f; obj.. z =e= {objective}; e.. x =e= y; f.. {self.TINY} =l= -1;"
            for result in self.both(source):
                self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE, result.message)

    def test_failure_of_the_lp_solver_is_no_proof(self):
        """Unbounded by 1.2e-4 for each unit. Near 1e12 the simplex method calls an LP infeasible that never is."""
        for result in self.both(self.FREE + "Equations o, e; e.. x + 2*y =e= 3;"
                                "o.. z =e= sqr(b - 0.25) + sqr(222*x + 444*y - 2) + 153.00006103515625*x + 306*y;"):
            self.assertIn(result.model_status, (INTEGER, ModelStatus.UNBOUNDED), result.message)

    def test_lp_solvers_cannot_make_claims(self):
        """Whatever the LP solvers say, a feasible model is not infeasible, and a refusal does not stop the search."""
        def lie(self, problem):
            return SolveResult("lp", SolveStatus.NORMAL_COMPLETION, ModelStatus.INFEASIBLE)

        def refuse(self, problem):
            raise SolverError("a coefficient is too large")

        def malformed(primal):
            def answer(self, problem):
                size = problem.num_vars if primal is None else primal
                return SolveResult("lp", SolveStatus.NORMAL_COMPLETION, OPTIMAL, 0.0, [math.nan if primal is None else 0.0] * size,
                                   duals=[0.0] * problem.num_eqs)
            return answer

        source = DECLARE + "Equations o, c; c.. x + n =g= 2.5; o.. z =e= sqr(x) + 10*sqr(n - 2);" + END + "Solve m using MINLP min z;"
        for answer in (lie, refuse, malformed(0), malformed(1), malformed(99), malformed(None)):
            with mock.patch.object(SimplexLPSolver, "solve", answer), mock.patch.object(HiGHSSolver, "solve", answer):
                result = solve(source)
            self.assertIn(result.model_status, (OPTIMAL, INTEGER), result.message)
            self.assertAlmostEqual(result.objective_value, 0.25, places=4)

    def test_exact_zero_slope_is_still_proven(self):
        for rows, expected in (
            ("o.. z =e= sqr(b - 0.3) + sqr(x - 1) + 10*x - 10*y; e.. x =e= y;", 0.09),
            ("o.. z =e= sqr(b) + sqr(x - 0.5) + 0.25*x + 0.75*y; e.. 0.5*x + 0.25*y =e= 0.75;", 1.234375),  # x = 1.125
            ("o.. z =e= sqr(b) + sqr(x + y - 2) + 8*x + 8*y; e.. 3*x + 3*y =g= 1.5;", 6.25),
        ):
            for result in self.both(self.FREE + "Equations o, e; " + rows):
                self.assertEqual(result.model_status, OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, expected, places=4)
        for result in self.both(self.FREE + "Equations o, e, f; o.. z =e= sqr(x - y) + b; e.. 3*x - y =e= 7; f.. 9*x - 3*y =l= 20;"):
            self.assertEqual(result.model_status, ModelStatus.INTEGER_INFEASIBLE, result.message)

    def test_bound_from_rounded_multipliers(self):
        """min z with z >= 3*x - y + 1 and 3*x = y, all free."""
        free = [-math.inf] * 3, [math.inf] * 3

        def bound(slope, duals):
            cuts = [(EqSense.LE, (Fraction(1), {0: Fraction(-1), 1: Fraction(3), 2: slope})),
                    (EqSense.EQ, (Fraction(0), {1: Fraction(3), 2: Fraction(-1)}))]
            return dual_bound(cuts, duals, *free, 0, 1.0)

        self.assertEqual(bound(Fraction(-1), [-1.0, 1.0]), 1.0)
        self.assertEqual(bound(Fraction(-1), [-1.0 + 1e-13, 1.0 + 1e-12]), 1.0)
        self.assertEqual(bound(Fraction(-1) - Fraction(1, 10**30), [-1.0, 1.0]), -math.inf)

    def test_nearly_convex_form(self):
        x, y = NLVar(0), NLVar(1)
        for factor, convex in ((2.0, True), (2.0000000000000004, False)):  # x*x + y*y - factor*x*y
            node = NLBinOp("-", NLBinOp("+", NLBinOp("*", x, x), NLBinOp("*", y, y)), NLBinOp("*", NLBinOp("*", NLConst(factor), x), y))
            line = Relaxation([-math.inf] * 2, [math.inf] * 2, [1.0, 2.0]).line(form_of(node, {}), 1)
            self.assertEqual(line is not None, convex)


class ExtremeScaleTests(Case):
    """Exact coefficients may be too small or too large for floats, or for their full precision."""

    FREE = "Variables x, y, z; Binary Variable b; "

    def results(self, rows):
        names = ", ".join(row.split("..")[0] for row in rows.split(";") if ".." in row)
        for kind in ("MINLP", "MIQCP"):
            result = solve(self.FREE + f"Equations {names}; {rows}" + END + f"m.optCa = 0; m.optCr = 0; Solve m using {kind} minimizing z;")
            yield result, f"{kind} {rows}: {result.message}"

    def test_unbounded_is_not_optimal(self):
        for objective in (
            "sqr(1.7e-162*x) + sqr(y) - 4e-162*x*y",  # indefinite, but (1.7e-162)**2 has hardly a digit as a float
            "sqr(1e160*x) + sqr(y) - 2.0000001e160*x*y", "-sqr(1e-200*x)", "sqr(y) - sqr(1e-170*x)", "(1e-200*x)*(1e-200*y)",
        ):
            for result, message in list(self.results(f"obj.. z =e= sqr(b) + {objective};")):
                self.assertIn(result.model_status, (INTEGER, ModelStatus.UNBOUNDED), message)
                self.assertNotIn("bound -1.0", message)  # neither a wrong bound
        for result, message in list(self.results("obj.. z =e= sqr(b) - exp(1e-200*(1e-200*x));")):
            self.assertNotEqual(result.model_status, OPTIMAL, message)

    def test_feasible_far_out_is_not_infeasible(self):
        for row in ("sqr(1e-200*x) =g= 1", "(1e-170*x)*(1e-170*y) =g= 1"):
            for result, message in list(self.results(f"obj.. z =e= sqr(b); c.. {row};")):
                self.assertNotIn(result.model_status, CLAIMS_INFEASIBLE, message)

    def test_convex_is_still_proven(self):
        for objective in ("sqr(1.7e-162*x) + sqr(y) - 3e-162*x*y", "sqr(1e-160*x) + sqr(y)", "sqr(1e160*x) + sqr(y)"):
            for result, message in list(self.results(f"obj.. z =e= sqr(b - 0.3) + {objective};")):
                self.assertEqual(result.model_status, OPTIMAL, message)
                self.assertAlmostEqual(result.objective_value, 0.09, places=6)

    def test_definiteness_does_not_depend_on_units(self):
        rng = random.Random(2)
        seen = set()
        for _ in range(300):
            n = rng.randint(1, 5)
            factor = [[rng.randint(-3, 3) for _ in range(n)] for _ in range(rng.randint(1, n + 1))]
            tiny = rng.choice((0, 0, Fraction(1, 10**9), Fraction(1, 10**25)))
            units = [Fraction(10) ** rng.randint(-330, 330) for _ in range(n)]
            quad = {}
            for i, j in itertools.combinations_with_replacement(range(n), 2):
                entry = sum(row[i] * row[j] for row in factor) - (tiny if i == j == 0 else 0)
                if entry:
                    quad[i, j] = entry * units[i] * units[j] * (1 if i == j else 2)
            exact = [[quad.get((min(i, j), max(i, j)), Fraction(0)) / (1 if i == j else 2) for j in range(n)] for i in range(n)]
            verdict = _is_psd(quad, frozenset(range(n)), 1)
            self.assertEqual(verdict, _eliminate(exact), quad)
            seen.add((verdict, bool(tiny)))
        self.assertGreaterEqual(len(seen), 3)

    def test_ranges_enclose_what_floats_lose(self):
        free = [-math.inf], [math.inf]
        x = NLVar(0)
        for constant in (1e-200, 1.7e-162, 1e-300, 5e-324):
            square = form_of(NLUnaryOp("sqr", NLBinOp("*", NLConst(constant), x)), {})
            self.assertEqual(Relaxation(*free).range(square), (0.0, math.inf))
            low, high = Relaxation([1.0], [2.0]).range(square)
            self.assertTrue(low <= Fraction(constant) ** 2 and 4 * Fraction(constant) ** 2 <= Fraction(high))
        # x = -100 solves 1e200*sqrt(3.4e-162/(-1e200*x)) = 1e200*sqrt(3.4e-364), but the square of the root is no float
        root = NLUnaryOp("sqrt", NLBinOp("/", NLConst(3.4e-162), NLBinOp("*", NLConst(-1e200), x)))
        box = Box([-math.inf], [0.0])
        tighten([Row(EquationIR(0, "e", (), EqSense.EQ), _minus(form_of(NLBinOp("*", NLConst(1e200), root), {}), math.sqrt(3.4) * 1e18))],
                box, 3, lambda: False)
        self.assertTrue(box.low[0] <= -100.0 <= box.high[0], (box.low, box.high))
        low, high = Relaxation([1e200], [1e300]).range(form_of(NLUnaryOp("sqr", x), {}))
        self.assertTrue(math.isfinite(low) and high == math.inf)


class LimitTests(Case):
    MODEL = """Set i /1*30/; Alias(i,j); Parameter q(i,j); q(i,j) = uniform(-1, 1); Binary Variable y(i); Positive Variable w(i); Variable z;
        Equations o, l(i), s; w.up(i) = 1; l(i).. w(i) =l= y(i); s.. sum(i, y(i)) =l= 9;
        o.. z =e= sum((i,j), q(i,j)*w(i)*w(j)) + sum(i, sin(4*w(i))); Model m /all/; """

    def test_time(self):
        for limit in (0, 0.05, 1):
            start = time.perf_counter()
            result = solve(self.MODEL + f"m.resLim = {limit}; Solve m using MINLP min z;")
            self.assertLess(time.perf_counter() - start, limit + 6)  # with the generation of the model
            self.assertEqual(result.solve_status, SolveStatus.RESOURCE_INTERRUPT)
            self.assertIn(result.model_status, (INTEGER, ModelStatus.NO_SOLUTION))
            self.assertEqual(bool(result.primal), result.model_status == INTEGER)

    def test_nodes_and_iterations(self):
        rows = "Equations o, c; c.. x + 0.7*n =g= 4.4; o.. z =e= sqr(x - 1) + sqr(n - 2.5) + 0.3*sqr(x - n) + b*x;"
        self.check(DECLARE + rows + END + "Solve m using MINLP min z;", min(
            (x / 1e4 - 1) ** 2 + (n - 2.5) ** 2 + 0.3 * (x / 1e4 - n) ** 2
            for n in range(11) for x in range(0, 60000, 5) if x / 1e4 + 0.7 * n >= 4.4 - 1e-9), places=3)
        for option, status in (("nodLim = 1", SolveStatus.RESOURCE_INTERRUPT), ("iterLim = 1", SolveStatus.ITERATION_INTERRUPT)):
            result = solve(ConvexTests.SYNTHESIS + f"m.{option}; Solve m using MINLP minimizing z;")
            self.assertEqual(result.solve_status, status)
            self.assertIn(result.model_status, (INTEGER, ModelStatus.NO_SOLUTION))
            self.assertEqual(bool(result.primal), result.model_status == INTEGER)

    def test_optcr(self):
        result = solve(DECLARE + "Equations o, c; c.. x + n =g= 3.6; o.. z =e= 100 + sqr(x) + 0.8*n;" + END
                       + "m.optCr = 0.5; Solve m using MINLP min z;")
        self.assertIn(result.model_status, (INTEGER, OPTIMAL))
        self.assertLessEqual(result.mip_gap, 0.5)


class LanguageTests(Case):
    SQUARE = DECLARE + "Equations o; o.. z =e= sqr(n - 2.6) + sqr(x - 1);" + END

    def test_solver_options(self):
        names = ("bonmin", "dicopt", "sbb", "baron", "scip", "shot", "knitro", "antigone", "alphaecp", "xpress", "cplex")
        with (
            mock.patch("shutil.which", return_value=None),
            mock.patch("opengams.solvers.scip.SCIPSolver.is_available", return_value=False),
            self.assertLogs("opengams", "WARNING") as log,
        ):
            for name in names:
                for kind in ("minlp", "miqcp"):
                    result = solve(f"option {kind} = {name}; " + self.SQUARE + f"Solve m using {kind} min z;")
                    self.assertEqual((result.model_status, result.solver_name), (OPTIMAL, "minlp"))
                    self.assertIn(f"Requested solver {name!r} is not available; using 'minlp'", result.message)
            for kind in ("rminlp", "rmiqcp"):
                result = solve(f"option {kind} = dicopt; " + self.SQUARE + f"Solve m using {kind} min z;")
                self.assertEqual((result.model_status, result.solver_name), (LOCAL, DEFAULT_NLP))
        self.assertEqual(len(log.output), 2 * len(names) + 2)
        self.assertEqual(solve("option solver = sbb; " + self.SQUARE + "Solve m using minlp min z;").solver_name, "minlp")
        with self.assertRaisesRegex(SolverError, "does not support MINLP"):
            solve(self.SQUARE + "Solve m using minlp min z;", "auglag")
        with self.assertRaisesRegex(SolverError, "Unknown solver"):
            solve("option minlp = nonsense; " + self.SQUARE + "Solve m using minlp min z;")

    def test_rejected_models(self):
        for kind in ("NLP", "QCP", "DNLP", "LP"):
            with self.assertRaisesRegex(OpenGAMSError, "discrete variable|nonlinear"):
                solve(self.SQUARE + f"Solve m using {kind} min z;")
        for kind in ("MINLP", "MIQCP", "RMINLP", "RMIQCP"):
            with self.assertRaisesRegex(OpenGAMSError, "objective"):
                solve(self.SQUARE + f"Solve m using {kind};")

    def test_python_api(self):
        for kind, expected, status in (("MINLP", 0.16, OPTIMAL), ("MIQCP", 0.16, OPTIMAL), ("RMINLP", 0.0, LOCAL), ("RMIQCP", 0.0, LOCAL)):
            m = Container()
            n, x, z = Variable(m, "n", type="integer"), Variable(m, "x", type="positive"), Variable(m, "z", type="free")
            n.set_upper((), 5)
            Equation(m, "o").define(z == (n - 2.6) ** 2 + (x - 1) ** 2)
            model = Model(m, "m", problem=kind, sense="MIN", objective=z)
            result = model.solve()
            self.assertEqual(result.model_status, status, result.message)
            self.assertAlmostEqual(result.objective_value, expected, places=5)
            again = solve(model.to_gams())
            self.assertEqual(again.model_status, status)
            self.assertAlmostEqual(again.objective_value, expected, places=5)
        with self.assertRaisesRegex(OpenGAMSError, "no objective"):
            Model(m, "k", problem="MINLP").solve()

    def test_python_api_with_functions(self):
        m = Container()
        b, x, z = Variable(m, "b", type="binary"), Variable(m, "x", type="positive"), Variable(m, "z", type="free")
        Equation(m, "c").define(x <= 3 * b)
        Equation(m, "o").define(z == exp(x) - 4 * log(x + 1) + 0.5 * b)
        result = Model(m, "m", problem="MINLP", sense="MIN", objective=z).solve(options={"optcr": 0.0})
        best = min(1.0, min(math.exp(k / 1000) - 4 * math.log(k / 1000 + 1) + 0.5 for k in range(3001)))
        self.assertEqual(result.model_status, OPTIMAL, result.message)
        self.assertAlmostEqual(result.objective_value, best, places=5)


class BoundTests(unittest.TestCase):
    """What ``relaxation`` derives has to hold for every point of the box."""

    def random_graph(self, rng, depth):
        if not depth or rng.random() < 0.12:
            return NLVar(rng.randrange(3)) if rng.random() < 0.75 else NLConst(rng.choice((1, 2, 0.1, -3, 1e16, 7.25)))
        first = self.random_graph(rng, depth - 1)
        if rng.random() < 0.4:
            return NLUnaryOp(rng.choice("exp log sqrt sqr abs entropy cosh log10 log2 sin tanh sigmoid - sinh".split()), first)
        op = rng.choice("+-*/*-+") if rng.random() < 0.7 else rng.choice(("**", "min", "max"))
        if op == "**":
            return NLBinOp(op, first, NLConst(rng.choice((2, 3, 4, -1, -2, 0.5, 1.5, 1 / 3, 1))))
        return NLBinOp(op, first, self.random_graph(rng, depth - 1) if rng.random() < 0.9 else first)

    def test_random_expressions(self):
        rng = random.Random(3)
        checked = 0
        for _ in range(1500):
            node = self.random_graph(rng, rng.randint(1, 4))
            low = [rng.choice((0.0, -1.0, rng.uniform(-4, 4))) for _ in range(3)]
            high = [a + rng.choice((0.0, 1.0, rng.uniform(0, 6))) for a in low]

            def point():
                return [rng.choice((a, b, rng.uniform(a, b))) for a, b in zip(low, high)]

            try:
                form = form_of(node, {})
                relaxation = Relaxation(low, high, point())
                span, lines = relaxation.range(form), {sign: relaxation.line(form, sign) for sign in (1, -1)}
            except (ArithmeticError, ValueError):
                continue
            except Infeasible:
                span = None
            for x in (point() for _ in range(6)):
                a, b = precise_interval(node, x)
                try:
                    node.value_at(x)
                except OpenGAMSError:
                    continue
                if not (math.isfinite(a) and math.isfinite(b)):
                    continue
                text = f"{node.to_gams_str(['x', 'y', 'z'])} in {low}, {high} at {x}"
                self.assertIsNotNone(span, text)
                self.assertTrue(span[0] <= b and span[1] >= a, text)
                for sign, line in lines.items():
                    if line is not None:
                        checked += 1
                        value = line[0] + sum(c * Fraction(x[col]) for col, c in line[1].items())
                        self.assertLessEqual(value, max(sign * Fraction(a), sign * Fraction(b)), text)
                if b - a > 1e-7:
                    continue
                box = Box(low, high)
                tighten([Row(EquationIR(0, "e", (), EqSense.EQ), _minus(form, b))], box, 2, lambda: False)
                for value, lower, upper in zip(x, box.low, box.high):
                    self.assertTrue(lower - 1e-9 <= value <= upper + 1e-9, text)
        self.assertGreater(checked, 5000)

    def test_convex_quadratic_is_exact(self):
        """(x + y)**2 - x*y is convex, though x*y is not: the bound at a point is its tangent."""
        x, y = NLVar(0), NLVar(1)
        node = NLBinOp("-", NLUnaryOp("sqr", NLBinOp("+", x, y)), NLBinOp("*", x, y))
        const, slopes = Relaxation([-math.inf] * 2, [math.inf] * 2, [1.0, 2.0]).line(form_of(node, {}), 1)
        self.assertEqual((const, slopes), (-7, {0: 4, 1: 5}))


def _minus(form, value):
    shifted = form.times(Fraction(1))
    shifted.const -= Fraction(value)
    return shifted


class BonminTests(Case):
    SQUARE = DECLARE + "Equations o; o.. z =e= sqr(n - 2.6) + sqr(x - 1);" + END
    MODEL = (DECLARE + "Equations o, c, d, f; c.. x + n =g= 2.5; d.. log(x + 1) + b =l= 3 - entropy(y); y.lo = 0.1; y.up = 2; f.. x =n= 1;"
             " o.. z =e= sqr(n - 1) + 2*x*x - log2(x + 1) + max(x, y) + 3;" + END)

    def problem(self):
        return run_gams(self.MODEL + "Solve m using MINLP min z;").solves[0].problem

    def test_nl_file(self):
        """Read the file back with a reader of its own, and compare rows, bounds and values with the model."""
        problem = self.problem()
        text, order = export_nl(problem)
        lines = text.splitlines()
        self.assertEqual(lines[0], "g3 1 1 0")
        counts = [[int(v) for v in line.split()] for line in lines[1:10]]
        rows = [eq for eq in problem.equations if eq.sense != EqSense.FREE]
        rows.sort(key=lambda eq: eq.is_linear)
        self.assertEqual(counts[0], [5, 3, 1, 0, 1])
        self.assertEqual((counts[1][0], counts[3], counts[5]), (2, [5, 0, 0], [0, 0, 0, 2, 0]))
        names = [problem.variables[col].symbol for col in order]
        self.assertEqual((set(names[:3]), set(names[3:])), ({"x", "y", "z"}, {"n", "b"}))  # the integers last

        def binary(f):
            return lambda read: f(read(), read())

        def listed(f):
            return lambda read: f([read() for _ in range(int(next(tokens)))])

        ops = {"o0": binary(lambda a, b: a + b), "o1": binary(lambda a, b: a - b), "o2": binary(lambda a, b: a * b),
               "o3": binary(lambda a, b: a / b), "o5": binary(lambda a, b: a ** b), "o16": lambda read: -read(),
               "o43": lambda read: math.log(read()), "o11": listed(min), "o12": listed(max)}
        point = [1.25, 0.5, 0.75, 2.0, 1.0]
        x = [0.0] * 5
        for col, value in zip(order, point):
            x[col] = value

        def read():
            token = next(tokens)
            return point[int(token[1:])] if token[0] == "v" else float(token[1:]) if token[0] == "n" else ops[token](read)

        linear = {n: 0.0 for n in range(3)}
        for at, line in enumerate(lines):
            if line.startswith("J"):
                n, size = int(line[1:].split()[0]), int(line.split()[1])
                linear[n] = sum(float(c) * point[int(v)] for v, c in (entry.split() for entry in lines[at + 1:at + 1 + size]))
        limits = lines[lines.index("r") + 1:lines.index("r") + 4]
        for n, eq in enumerate(rows):
            tokens = iter(lines[lines.index(f"C{n}") + 1:])
            code, limit = limits[n].split()
            self.assertEqual(code, {EqSense.LE: "1", EqSense.GE: "2", EqSense.EQ: "4"}[eq.sense])
            self.assertAlmostEqual(read() + linear[n] - float(limit), eq.eval_residual(x)[0], places=12)
        bounds = lines[lines.index("b") + 1:lines.index("b") + 6]
        self.assertEqual(sorted(bounds), sorted(["2 0.0", "0 0.1 2.0", "0 0.0 10.0", "3", "0 0.0 1.0"]))

    def fake(self, body):
        """A bonmin executable that writes this solution."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        script = Path(folder.name) / "bonmin"
        script.write_text(f"#!{sys.executable}\nimport sys\nassert sys.argv[2] == '-AMPL' and open('bonmin.opt').read()\n"
                          f"open(sys.argv[1][:-3] + '.sol', 'w').write({body!r})\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return mock.patch.dict(os.environ, {"PATH": folder.name + os.pathsep + os.environ["PATH"]})

    @staticmethod
    def solution(values, code=3):
        return "\nbonmin: Optimal\n\nOptions\n3\n1\n1\n0\n3\n0\n5\n5\n" + "\n".join(map(repr, values)) + f"\nobjno 0 {code}\n"

    @unittest.skipIf(os.name == "nt", "needs an executable script")
    def test_solutions_are_verified(self):
        _, order = export_nl(self.problem())
        source = "option minlp = bonmin; " + self.MODEL + "Solve m using MINLP min z;"
        good = dict(x=0.5, n=2.0000001, y=0.3, b=0.0, z=99.0)  # the objective is not believed
        names = [self.problem().variables[col].symbol for col in order]
        with self.fake(self.solution([good[name] for name in names])):
            result = solve(source)
            relaxed = solve("option rminlp = bonmin; " + self.SQUARE + "Solve m using RMINLP min z;")  # not one of its types
        self.assertEqual((relaxed.solver_name, relaxed.model_status), (DEFAULT_NLP, LOCAL), relaxed.message)
        self.assertEqual((result.solver_name, result.model_status), ("bonmin", INTEGER), result.message)
        self.assertAlmostEqual(result.objective_value, 1 + 0.5 - math.log2(1.5) + 0.5 + 3, places=4)
        with self.fake(self.solution([good[name] for name in names], code=421)):
            self.assertEqual(solve(source).solve_status, SolveStatus.RESOURCE_INTERRUPT)
        with self.fake(self.solution([], code=220).replace("\n5\n5\n", "\n5\n0\n")):
            self.assertEqual(solve(source).model_status, ModelStatus.LOCALLY_INFEASIBLE)
        with self.fake("nonsense\nOptions\n3\n"), self.assertRaisesRegex(SolverError, "cannot be read"):
            solve(source)

    def test_solution_file(self):
        self.assertEqual(read_sol(self.solution([1.0, 2.0, 3.0, 4.0, 5.0]), 5), ([1.0, 2.0, 3.0, 4.0, 5.0], 3))
        self.assertEqual(read_sol(self.solution([1.0, 2.0, 3.0, 4.0, math.inf]), 5), (None, 3))
        self.assertEqual(read_sol("\nbonmin: failed\n", 5), (None, -1))


if __name__ == "__main__":
    unittest.main()
