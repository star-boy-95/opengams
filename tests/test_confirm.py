"""Points that a solver could not confirm are accepted with a proof, and only with one."""

from __future__ import annotations

import importlib.util
import math
import random
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock

from opengams.ir import ModelStatus, OptimizationProblem, SolveResult, SolveStatus, verify_primal_feasibility
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers import confirm, ipopt
from opengams.solvers.base import lock_deadline
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import solve_problem

AVAILABLE = importlib.util.find_spec("highspy") is not None and importlib.util.find_spec("numpy") is not None

# Factor use by household, of which some cells are next to nothing: the coefficients in cost(a) are up to 1e12
TINY_CELLS = """Set a /1*6/, h /1*3/; Alias(a,aa);
    Parameters f(a) /1 {tiny}, 3 0.004, 4 3, 5 80, 6 2500/, c(h) /1 0.25, 2 0.25, 3 0.5/, y(h), t(h,a);
    y(h) = c(h)*sum(a, f(a)); t(h,a) = f(a)*c(h)*(1 + 0.3*sin(ord(h)*ord(a)));
    Variable z; Positive Variable x(h,a); Equations obj, cost(a), income(h);
    obj.. z*sum((h,a), 0.1) =e= sum((h,a), sqr((x(h,a) - t(h,a))/t(h,a)));
    cost(a).. 1 =e= sum(h, x(h,a))/f(a); income(h).. 1 =e= sum(a, x(h,a))/y(h);
    x.l(h,a) = t(h,a)*y(h)/sum(aa, t(h,aa));
    Model m /all/; option iterlim = 1000; Solve m using NLP min z;"""

def table(seed: int = 2) -> str:
    """A table to be balanced, with cells from 1e-7 to 1e6. One balance follows from the others."""
    rng, cells = random.Random(seed), []
    for i in range(1, 11):
        for j in range(1, 11):
            if i != j and (rng.random() < 0.5 or j == i % 10 + 1):
                cells.append(f"{i}.{j} {10 ** rng.uniform(-7, 6):.4e}")
    return f"""Set i /1*10/; Alias(i,j); Parameter t(i,j) /{", ".join(cells)}/;
        Variables z, x(i,j), r(i), c(i); Equations obj, row(i), col(i), bal(i);
        obj.. z*sum((i,j)$t(i,j), 1) =e= sum((i,j)$t(i,j), sqr((x(i,j)-t(i,j))/(t(i,j)+1e-6)));
        row(i).. r(i) =e= sum(j$t(i,j), x(i,j)); col(i).. c(i) =e= sum(j$t(j,i), x(j,i)); bal(i).. r(i) =e= c(i);
        x.l(i,j) = t(i,j); x.lo(i,j)$t(i,j) = 1e-6; x.fx(i,j)$(not t(i,j)) = 0;
        r.l(i) = sum(j, t(i,j)); c.l(i) = sum(j, t(j,i));
        Model sam /all/; sam.holdfixed = 1; Solve sam using QCP min z;"""


def shares(objective: str = "1", totals: str = "", rows: str = "") -> str:
    """Cells that keep the totals of their rows and columns, each as a share of its total, as factor supply by income and cost.

    The coefficients w/r and w/c are rounded, so one row follows from the others only but for rounding.
    """
    return f"""Set i /1*3/, j /1*3/; Parameters w(j) /1 3, 2 7, 3 11/, t(i,j), r(i), c(j);
        t(i,j) = (ord(i) + 2*ord(j))/7; r(i) = sum(j, w(j)*t(i,j)); c(j) = sum(i, w(j)*t(i,j)); {totals}
        Positive Variable x(i,j); Variable z; Equations obj, row(i), col(j);
        obj.. 9*z =e= {objective}*sum((i,j), sqr((x(i,j) - t(i,j))/t(i,j)));
        row(i).. sum(j, w(j)*x(i,j))/r(i) =e= 1; col(j).. sum(i, w(j)*x(i,j))/c(j) =e= 1; {rows}
        Model m /all/; Solve m using NLP min z;"""


def near(problem: OptimizationProblem, off: float) -> SolveResult:
    """A refused result whose cells are off the targets of shares() by this much."""
    x = [0.0] * problem.num_vars
    for v in problem.variables:
        if v.symbol.lower() == "x":
            i, j = (int(label.strip("' ")) for label in v.full_name[2:-1].split(","))
            x[v.col] = (i + 2 * j) / 7 * (1 + off * (-1) ** (i + j))
    return SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL, primal=x)


def instantiate(source: str) -> OptimizationProblem:
    """The model of the last solve statement."""
    return GAMSRuntime(check_only=True).run_source(source).solves[-1].problem


def confirmed(problem: OptimizationProblem, values: dict[str, float]) -> object:
    """What the proof says about the point with these values, without a solve that would lead to another point."""
    x = [values.get(v.full_name.lower(), v.initial) for v in problem.variables]
    refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL, primal=x)
    with mock.patch.object(confirm, "_solve_sharply", mock.Mock(side_effect=ValueError)):
        return confirm.confirm_result(problem, refused, 0.0)


@unittest.skipUnless(AVAILABLE, "requires highspy and numpy")
class ProofTests(unittest.TestCase):
    """The proof by itself, at points that are given."""

    def check(self, model: str, values: dict[str, float], holds: bool, sense: str = "min") -> object:
        names = sorted({name.split("(")[0] for name in values} - {"z"})
        problem = instantiate(f"Variables z, {', '.join(names)}; {model} Model m /all/; Solve m using NLP {sense} z;")
        result = confirmed(problem, values)
        with self.subTest(model=model, values=values):
            self.assertEqual(result is not None, holds)
        return result

    def test_optimal_points_are_proven(self):
        for model, values, sense in (
            ("Equation e; e.. z =e= sqr(x-3);", {"x": 3, "z": 0}, "min"),
            ("Equation e; e.. z =e= 5 - sqr(x-3);", {"x": 3, "z": 5}, "max"),
            ("Equation e; e.. 0 =e= sqr(x) - 4*x - 2*z; x.up = 1;", {"x": 1, "z": -1.5}, "min"),
            ("Equation e; e.. z =e= 3*sqr(x) - 2*sqr(x) + sqr(2*x - 1)/4 + y; y.lo = 0;", {"x": 0.25, "y": 0, "z": 0.125}, "min"),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. x + y =g= 2;", {"x": 1, "y": 1, "z": 2}, "min"),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. 1 =e= (x + y)/2;", {"x": 1, "y": 1, "z": 2}, "min"),
        ):
            result = self.check(model, values, True, sense)
            self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL)
            self.assertAlmostEqual(result.objective_value, values["z"])

    def test_marginals_are_those_of_gams(self):
        """They are the change of the objective per unit of the right hand side, in the sense of the model."""
        for sense, sign in (("min", 1), ("max", -1)):
            source = f"""Variables z, x, y; Equations c, e; e.. 2*z =e= {sign}*(sqr(x) + sqr(y)); c.. x + 2*y =e= 5; y.lo = 3;
                Model m /all/; Solve m using NLP {sense} z;"""
            problem = instantiate(source)
            result = confirmed(problem, {"x": -1, "y": 3, "z": sign * 5})
            duals = {eq.symbol.lower(): result.duals[eq.row] for eq in problem.equations}
            costs = {v.symbol.lower(): result.reduced_costs[v.col] for v in problem.variables}
            for name, value in {"c": -sign, "e": 0.5}.items():
                self.assertAlmostEqual(duals[name], value)
            for name, value in {"x": 0, "y": 5 * sign, "z": 0}.items():
                self.assertAlmostEqual(costs[name], value)

    def test_only_binding_bounds_have_a_marginal(self):
        problem = instantiate("""Variables z, x; Positive Variables y, w; Equations obj, eq1; w.up = 5;
            obj.. z =e= 1e8*sqr(x - 1) + 1e8*sqr(y - 2) + sqr(w + 1) - 1; eq1.. x + y =e= 3;
            Model m /all/; Solve m using NLP min z;""")
        point = {"x": 1 + 1e-8, "y": 2 - 1e-8, "w": 0, "z": 2e-8}
        result = confirm.confirm_result(problem, SolveResult(
            "ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
            primal=[point[v.symbol] for v in problem.variables]), 0.1)
        self.assertIsNotNone(result)
        marginals = {v.symbol: result.reduced_costs[v.col] for v in problem.variables}
        self.assertEqual((marginals["x"], marginals["y"]), (0, 0))
        self.assertAlmostEqual(marginals["w"], 2)

    def test_multipliers_of_dependent_rows_are_found(self):
        self.check("Equations e, a, b, c; e.. z =e= sqr(x) + sqr(y); a.. x + y =e= 2; b.. 3*x + 3*y =e= 6; c.. x + y =g= 2;",
                   {"x": 1, "y": 1, "z": 2}, True)

    def at(self, source: str, off: float = 1e-8) -> object:
        """The proof with no iterations left, so without a sharper solve."""
        problem = instantiate(source)
        problem = replace(problem, options={**problem.options, "iterlim": 0})
        return confirm.confirm_result(problem, near(problem, off), 0.0)

    def test_the_targets_are_taken_where_rows_depend_on_each_other_but_for_rounding(self):
        """An exact point needs pivots on what rounding leaves, which lead far away. The targets need no multipliers."""
        problem = instantiate(shares())
        for off in (0.0, 1e-8, 1e-7):
            result = self.at(shares(), off)
            self.assertIsNotNone(result)
            self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL)
            self.assertLess(abs(result.objective_value), 1e-30)
            for v in problem.variables:
                if v.symbol.lower() == "x":
                    self.assertAlmostEqual(result.primal[v.col], near(problem, 0.0).primal[v.col], delta=1e-15)
            self.assertEqual(set(result.reduced_costs), {0.0})
            self.assertEqual([result.duals[eq.row] for eq in problem.equations if eq.symbol.lower() != "obj"], [0.0] * 6)
        self.assertIsNone(confirm._prove(confirm._Model(problem), near(problem, 0.0).primal, 30.0))  # else this shows nothing

    def test_a_start_at_the_targets_is_taken_after_the_solver_ran_out_far_from_them(self):
        problem = instantiate(shares().replace("Model m /all/;", "x.l(i,j) = t(i,j); Model m /all/; option iterlim = 100;"))
        far = SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN,
                          primal=[0.0] * problem.num_vars, iterations=100)
        result = confirm.confirm_result(problem, far, 0.0)
        self.assertEqual((result.model_status, result.iterations), (ModelStatus.LOCALLY_OPTIMAL, 100))
        self.assertLess(abs(result.objective_value), 1e-30)

    def test_rounding_the_targets_counts_against_the_tolerance(self):
        # In floats, 3*x misses 1e12 by 1/16384. At a weight of 100 that costs 3.7e-7, and at 1 too little to count.
        for weight, accepted in ((100, False), (1, True)):
            problem = instantiate(f"Variables x, z; Equation o; o.. z =e= {weight}*sqr(3*x - 1e12); Model m /all/; "
                                  "option iterlim = 0; Solve m using NLP min z;")
            values = {"x": 1e12 / 3}
            point = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                primal=[values.get(v.symbol, 0.0) for v in problem.variables])
            self.assertEqual(confirm.confirm_result(problem, point, 0.0) is not None, accepted)

    def test_a_retry_waits_for_another_solve_only_within_the_time_limit(self):
        problem = instantiate("Variables z,x; Equation e; e.. z =e= sqr(x-3); Model m /all/; solve m using nlp min z;")
        busy, done = threading.Event(), threading.Event()

        def other() -> None:
            with ipopt._LOCK:
                busy.set()
                done.wait(30)

        thread = threading.Thread(target=other)
        thread.start()
        try:
            busy.wait(30)
            started = time.perf_counter()
            with self.assertRaises(TimeoutError):
                confirm._solve_sharply(problem, [0.0, 1.0], True, 10, started + 0.3)
            self.assertLess(time.perf_counter() - started, 5)
        finally:
            done.set()
            thread.join()
        self.assertEqual(lock_deadline.get(), math.inf)
        with ipopt._LOCK:  # free again, with no limit
            pass

    def test_rows_with_an_exact_point_are_not_read_as_dependent(self):
        """The targets miss b by 9e-16 only, but the only point that keeps a and b exactly is another one."""
        problem = instantiate("""Variables z, x, y; Equations e, a, b; e.. z =e= sqr(x-1) + sqr(y); a.. x + y =e= 1;
            b.. x + (1 + 2**(-50))*y =e= 1 + 2**(-50); Model m /all/; Solve m using NLP min z;""")
        refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                              primal=[{"x": 1.0}.get(v.symbol, 0.0) for v in problem.variables])
        result = confirm.confirm_result(replace(problem, options={**problem.options, "iterlim": 0}), refused, 0.0)
        self.assertTrue(result is None or abs(result.objective_value - 2) < 1e-6)

    def test_nearly_dependent_rows_are_not_read_as_dependent(self):
        """The targets keep the rows to rounding, but the rows meet at x = 2, y = 3, where x is below its bound."""
        wide = "Set k /1*25/; Variable u(k); u.l(k) = 1; Equation big; big.. sum(k, u(k)) =e= 25;"
        for name, more, objective, rows in (
            ("two rows", "", "", "a.. x + y =e= 5; b.. x + (1 + 1e-13)*y =e= 5 + 3e-13;"),
            ("a difference of 5 units in the last place", "", "", "a.. x + y =e= 5; b.. x + (1 + 1e-15)*y =e= 5 + 3e-15;"),
            ("next to a long row", wide, "+ sum(k, sqr(u(k) - 1))", "a.. x + y =e= 5; b.. x + (1 + 1e-14)*y =e= 5 + 3e-14;"),
            ("with a large term", "Variable w; w.fx = 1e-3;", "",
             "a.. 1e3*w + 1e-7*x + 1e-7*y =e= 1 + 5e-7; b.. 1e3*w + 1e-7*x + (1e-7 + 1e-13)*y =e= 1 + 5e-7 + 3e-13;"),
            ("three rows", "Variable w; w.l = 1; Equation c; c.. y - w =e= 1.7;", "+ sqr(w - 1)",
             "a.. x + w =e= 3.3; b.. x + (1 + 1e-14)*y =e= 5 + 3e-14;"),
        ):
            with self.subTest(name):
                problem = instantiate(f"""{more} Variables z, x, y; Equations e, a, b; e.. z =e= sqr(x - 2.3) + sqr(y - 2.7) {objective};
                    {rows} x.lo = 2.1; x.l = 2.3; y.l = 2.7; Model m /all/; option iterlim = 0; Solve m using NLP min z;""")
                refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                      primal=[v.initial for v in problem.variables])
                self.assertIsNone(confirm.confirm_result(problem, refused, 0.0))

    def test_rows_with_small_coefficients_are_not_read_as_dependent(self):
        """Beside 1e6*x, the parts of y are below rounding. They still put y at 5e-4, not at its target of 1e-4."""
        problem = instantiate("""Variables z, x, y; y.up = 4e-4; Equations e, a, b; e.. z =e= sqr(x - 1e-6) + 1e10*sqr(y - 1e-4);
            a.. 1e6*x + 1e-10*y =e= 1 + 5e-14; b.. 1e6*x + 2e-10*y =e= 1 + 1e-13; x.l = 1e-6; y.l = 1e-4;
            Model m /all/; option iterlim = 0; Solve m using NLP min z;""")
        refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                              primal=[v.initial for v in problem.variables])
        self.assertIsNone(confirm.confirm_result(problem, refused, 0.0))

    def test_large_coefficients_that_cancel_hide_no_small_one(self):
        """y is 2 or 1.85, not its target of 1. The parts that say so are small beside the coefficients of the first two rows."""
        for rows in (
            "a.. x + v + y =e= 103; b.. x + (1 + 2**(-13))*v + y =e= 103 + 100*2**(-13); c.. v + y + w =e= 102; "
            "d.. 2*v + (1 + 2**(-44))*y + w =e= 202 + 2**(-43);",
            "a.. x + v + 1000*y =e= 1102; b.. x + 2*v + 1000*y =e= 1202; c.. v + 1e-13*y =e= 100 + 1.9e-13; d.. w =e= 1;",
        ):
            with self.subTest(rows):
                problem = instantiate(f"""Variables z, x, v, y, w; Equations e, a, b, c, d; x.l = 2; v.l = 100; y.l = 1; w.l = 1;
                    e.. z =e= sqr(x - 2) + sqr(v - 100) + 1e6*sqr(y - 1) + sqr(w - 1); {rows}
                    Model m /all/; option iterlim = 0; Solve m using NLP min z;""")
                refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                      primal=[v.initial for v in problem.variables])
                self.assertIsNone(confirm.confirm_result(problem, refused, 0.0))

    def test_the_units_of_the_objective_do_not_decide(self):
        for factor in ("1", "1e-10", "1e-6", "1e6"):
            with self.subTest(factor=factor):
                self.assertIsNotNone(self.at(shares(factor)))
                self.assertLess(abs(self.at(shares(factor), 0.01).objective_value), 1e-30 * float(factor))  # the targets, not that point
                # A minimum above 0, at a point that is not that minimum
                model = f"Equations e, c; e.. z =e= {factor}*(sqr(x - 3) + sqr(y - 2)); c.. x + y =e= 4;"
                self.check(model, {"x": 3.03, "y": 0.97, "z": float(factor) * 1.07}, False)

    def test_targets_that_do_not_keep_the_rows_are_no_proof(self):
        for totals in ("r('1') = r('1')*(1 + 1e-6);", "c('2') = c('2')*(1 - 1e-12);"):
            with self.subTest(totals=totals):
                self.assertIsNone(self.at(shares(totals=totals)))
        # A large term makes no room for a miss of 0.5
        big = "Equation big; big.. 1e15*x('1','1') + x('1','2') =e= 1e15*t('1','1') + t('1','2') + 0.5;"
        self.assertIsNone(self.at(shares(rows=big)))
        # Nor are targets beyond a bound, or targets that a linear term can lead away from
        self.assertIsNone(self.at(shares() + "x.up(i,j) = t(i,j); x.up('1','1') = t('1','1')*(1 - 1e-9); Solve m using NLP min z;"))
        linear = shares().replace("t(i,j)));", "t(i,j))) + y;").replace("Variable z;", "Variables z, y; y.lo = -1;")
        self.assertIsNone(self.at(linear))

    def test_wrong_points_are_refused(self):
        for model, values in (
            ("Equation e; e.. z =e= sqr(x-3);", {"x": 3.1, "z": 0.01}),  # not optimal
            ("Equation e; e.. z =e= sqr(x-3);", {"x": 3.002, "z": 4e-6}),
            ("Equation e; e.. z =e= -sqr(x); x.lo = -1; x.up = 1;", {"x": 0, "z": 0}),  # a maximum
            ("Equations e, c; e.. z =e= sqr(x) - 0.01*sqr(y); c.. x =e= 0;", {"x": 0, "y": 0, "z": 0}),  # a saddle
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. x + y =g= 2;", {"x": 1.5, "y": 0.5, "z": 2.5}),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. x + y =l= 2;", {"x": 1, "y": 1, "z": 2}),  # wrong sign
            ("Equation e; e.. z =e= -x; x.up = 1;", {"x": 1e-9, "z": -1e-9}),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. x + y =e= 2;", {"x": 0.9, "y": 0.9, "z": 1.62}),  # infeasible
            ("Equations e, c; e.. z =e= sqr(x); c.. 1e-3*x =e= 1e-3;", {"x": 0.999, "z": 0.998001}),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. 1e16*x + y - 1e16*x =e= 1;", {"x": 0, "y": 0, "z": 0}),
        ):
            self.check(model, values, False)

    def test_a_small_slope_can_gain_a_lot_far_away(self):
        for term, bounds in (
            ("1e-8*y", ""),
            ("1e-8*y", "y.lo = -1e12; y.up = 1e12;"),
            ("-1e-8*y", "y.lo = 0;"),
            ("1e-16*sqr(y-1e8)", ""),
            ("1e-18*sqr(y) - 1e-8*y", "y.lo = 0; y.up = 1e12;"),
        ):
            self.check(f"Equation e; e.. z =e= sqr(x-100) + {term}; {bounds}", {"x": 100, "y": 0}, False)

    def test_free_columns_require_exact_marginals(self):
        # A floating multiplier cannot represent 1/3, and a nonzero residual on a
        # free column would leave the Lagrangian unbounded below.
        problem = instantiate("""Variables z,x,y; Equations e, a; e.. z =e= sqr(x-1) + y; a.. 3*y =e= x;
            Model m /all/; solve m using nlp min z;""")
        result = confirmed(problem, {"x": 5/6, "y": 5/18})
        self.assertEqual(result.reduced_costs[next(v.col for v in problem.variables if v.symbol == "y")], 0.0)
        self.check("Equations e, a; e.. z =e= sqr(x-1) + y + w; a.. 3*y + (3+1e-15)*w =e= x;",
                   {"x": 5/6, "y": 5/18, "w": 0}, False)

    def test_rounding_does_not_hide_a_descent(self):
        """Floats lose the small curvature or slope next to the large one."""
        box = "x.lo = -1; x.up = 1; y.lo = -1; y.up = 1;"
        for objective, values in (
            ("1e16*sqr(x) - 1e16*sqr(x) - 0.01*sqr(x) + sqr(y)", {"x": 0, "y": 0, "z": 0}),
            ("1e16*sqr(x) - 0.01*sqr(x) - 1e16*sqr(x) + sqr(y)", {"x": 0, "y": 0, "z": 0}),
            ("1e16*sqr(y+1) + y - 1e16*sqr(y) - 2e16*y - 1e16 + sqr(x)", {"x": 0, "y": 0, "z": 0}),
            ("1e16*sqr(x+y) - 0.01*sqr(x-y)", {"x": 0, "y": 0, "z": 0}),
            ("1e16*sqr(x+y) - 0.01*sqr(x-y)", {"x": 1, "y": -1, "z": -0.04}),
        ):
            self.check(f"Equation e; e.. z =e= {objective}; {box}", values, False)
        # The slope of y disappears next to 4e16. The minimum is -0.877, at y = -1
        self.check(f"""Equations e, c; e.. z =e= 1e10*sqr(x-0.123) + x + v; {box} w.lo = -1; w.up = 1;
            c.. v =e= 1e16*sqr(y+w+1) + y + 1e16*sqr(y+w-1) - 2e16;""", {"x": 0.123, "y": 0, "w": 0, "v": 0, "z": 0.123}, False)

    def test_other_models_are_left_alone(self):
        """Also at their optima: only a convex separable quadratic objective and linear equations are covered."""
        for model, values in (
            ("Equation e; e.. z =e= exp(x) - x;", {"x": 0, "z": 1}),
            ("Equation e; e.. z =e= sqr(sqr(x));", {"x": 0, "z": 0}),
            ("Equation e; e.. z =e= sqr(x+y) + sqr(y);", {"x": 0, "y": 0, "z": 0}),
            ("Equations e, c; e.. z =e= sqr(x) + sqr(y); c.. x*y =e= 1;", {"x": 1, "y": 1, "z": 2}),
            ("Equations e, c; e.. z =e= sqr(x) + y; c.. y =g= sqr(x);", {"x": 0, "y": 0, "z": 0}),
            ("Equations e, c; e.. z =e= sqr(x); c.. z =l= 5;", {"x": 0, "z": 0}),
            ("Equation e; e.. sqr(z) + z =e= sqr(x);", {"x": 0, "z": 0}),
        ):
            self.check(model, values, False)

    def test_a_tiny_objective_is_not_taken_for_a_flat_one(self):
        """The optimum is 2/3. Every point is within 1e-6 of its value, but not next to the size of the objective."""
        source = "Equations e, c; e.. z =e= 1e-8*(sqr(x) + 2*sqr(y)); c.. x + y =e= 1; x.lo = 0; y.lo = 0;"
        self.check(source, {"x": 0.479, "y": 0.521, "z": 1e-8 * (0.479**2 + 2 * 0.521**2)}, False)
        self.check(source, {"x": 2 / 3, "y": 1 / 3, "z": 2e-8 / 3}, True)

    def test_rows_that_hold_at_any_value_must_be_linear(self):
        """Else they can be undefined at the point, and then main refuses it."""
        for row, holds in (("log(-x) =l= inf", False), ("sqrt(x-2) =g= -inf", False), ("1/(x-1) =l= inf", False),
                           ("log(-x) =n= 0", False), ("sqr(x) =l= inf", False), ("2*x =l= inf", True), ("2*x =n= 0", True)):
            self.check(f"Equations e, c, f; e.. z =e= sqr(x); c.. x =e= 1; f.. {row};", {"x": 1, "z": 1}, holds)

    def test_an_error_is_no_proof(self):
        problem = instantiate("Variables z, x; Equation e; e.. z =e= sqr(x); Model m /all/; Solve m using NLP min z;")
        for name in ("_Model", "_prove", "_rounded"):
            with self.subTest(name), mock.patch.object(confirm, name, side_effect=RuntimeError):
                self.assertIsNone(confirmed(problem, {"x": 0, "z": 0}))
        refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL, primal=[0.0])
        for wrong in (refused, replace(refused, primal=[float("nan")] * problem.num_vars)):
            self.assertIsNone(confirm.confirm_result(replace(problem, options={"reslim": 60.0, "iterlim": 0}), wrong, 0.0))
        self.assertIsNone(confirm.confirm_result(replace(problem, options={"reslim": "soon"}), refused, 0.0))

    def test_only_the_proven_point_is_returned(self):
        result = self.check("Equation e; e.. z =e= sqr(y-1) + 1e10*x; x.lo = 0;",
                            {"x": -1e-10, "y": 1, "z": -1}, True)
        self.assertEqual(result.objective_value, 0)
        self.assertNotIn(-1e-10, result.primal)

    def test_small_residuals_are_not_a_feasibility_proof(self):
        for row in ("x + 1.00000002*y =e= 1.000002", "x + y =e= 1.0000008"):
            problem = instantiate(f"""Variables z,x,y; Equations obj,a,b; obj.. z =e= sqr(y-1)+sqr(x);
                a.. x+y =e= 1; b.. {row}; Model m /all/; solve m using nlp min z;""")
            result = confirmed(problem, {"x": 0, "y": 1})
            if result is not None:
                self.assertIn("1.00000002", row)
                self.assertAlmostEqual(result.objective_value, 19602, delta=0.001)


@unittest.skipUnless(AVAILABLE and IPOPTSolver().is_available(), "requires IPOPT and highspy")
class SolveTests(unittest.TestCase):
    """Whole solves of the kinds of model for which IPOPT finds the optimum, but its answer proves nothing."""

    def solve(self, source: str, **options: object) -> tuple[OptimizationProblem, SolveResult]:
        problem = instantiate(source)
        problem = replace(problem, options={**problem.options, **options})
        result = solve_problem(problem, solver_name="ipopt")
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
        self.assertTrue(verify_primal_feasibility(problem, result.primal, feas_tol=1e-6)[0])
        return problem, result

    def test_balancing_a_table_with_tiny_and_huge_cells(self):
        self.solve(table(), ipopt_options={"tol": 1e-11, "constr_viol_tol": 1e-9})

    def test_a_cell_near_zero_does_not_hide_its_equation(self):
        """IPOPT scales a row with such coefficients down until any gap in it looks closed."""
        for tiny in ("2e-12, 2 7e-12", "2e-8, 2 7e-8"):
            with self.subTest(tiny=tiny):
                self.solve(TINY_CELLS.format(tiny=tiny).replace("iterlim = 1000", "iterlim = 10000"))

    def test_what_the_solver_confirms_is_not_touched(self):
        problem = instantiate("Variables z, x; Equation e; e.. z =e= sqr(x-1); Model m /all/; Solve m using NLP min z;")
        with mock.patch("opengams.solvers.registry.confirm_result", side_effect=AssertionError):
            self.assertTrue(solve_problem(problem).is_optimal)

    def test_points_of_other_solvers_stay_refused(self):
        problem = instantiate(table())
        with mock.patch("opengams.solvers.registry.confirm_result", side_effect=AssertionError):
            solve_problem(replace(problem, options={**problem.options, "iterlim": 5}), solver_name="auglag")

    def test_a_solve_that_was_cut_short_gets_no_more_iterations(self):
        problem = instantiate(table())
        result = solve_problem(replace(problem, options={**problem.options, "iterlim": 2}), solver_name="ipopt")
        self.assertFalse(result.is_optimal)
        self.assertLessEqual(result.iterations, 2)
        problem = instantiate("""Set i /1*6/; Parameter a(i) /1 1e-6, 2 1e-4, 3 1e-2, 4 1, 5 100, 6 1e4/;
            Variables z, x(i); x.lo(i) = 1e-6; x.l(i) = 1000; Equations obj, bal;
            obj.. z =e= sum(i, sqr((x(i) - a(i))/a(i))); bal.. sum(i, x(i)) =e= sum(i, a(i));
            Model m /all/; option iterlim = 20; Solve m using NLP min z;""")
        self.assertLessEqual(solve_problem(problem, solver_name="ipopt").iterations, 20)

    def test_an_explicit_ipopt_limit_is_preserved(self):
        problem = instantiate("Variables z,x; Equation e; e.. z =e= sqr(x-3); Model m /all/; solve m using nlp min z;")
        problem = replace(problem, options={**problem.options, "ipopt_options": {"max_iter": 0}})
        result = solve_problem(problem, solver_name="ipopt")
        self.assertFalse(result.is_optimal)
        self.assertEqual(result.iterations, 0)

    def test_a_proof_is_charged_even_when_time_runs_out(self):
        from opengams.solvers import registry

        problem = instantiate("Variables z,x; Equation e; e.. z =e= sqr(x-3); Model m /all/; solve m using nlp min z;")
        problem = replace(problem, options={"reslim": 0.025})
        refused = SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN, primal=[0, 3])
        success = replace(refused, model_status=ModelStatus.LOCALLY_OPTIMAL)
        with (
            mock.patch.object(registry, "confirm_result", return_value=success),
            mock.patch.object(registry, "verify_primal_feasibility", return_value=(True, [])),
            mock.patch.object(registry, "misjudged_rows", return_value=[]),
            mock.patch.object(registry.time, "perf_counter", side_effect=[1.0, 1.03, 1.04]),
        ):
            result = registry.DEFAULT_REGISTRY._confirm(problem, "ipopt", refused, 0.01)
        self.assertIs(result, refused)
        self.assertGreaterEqual(result.solve_time, 0.04)


if __name__ == "__main__":
    unittest.main()
