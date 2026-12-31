"""What the message of a solve says when it gives no solution: the limit that ended it, or the equation to blame."""

import unittest

from opengams import _backend, run_gams
from opengams.solvers.external import HiGHSSolver
from opengams.solvers.ipopt import IPOPTSolver

HAS_IPOPT = IPOPTSolver().is_available()
RUST = _backend.select()[1] is not None  # the engine of run_gams here
HAS_HIGHS = RUST or HiGHSSolver().is_available()  # part of the Rust engine

KNAPSACK = """Set i / 1*40 /; Binary Variables x(i); Variable z; Equations o, c; o.. z =e= sum(i, (17 + mod(ord(i)*7, 23))*x(i));
    c.. sum(i, (17.3 + mod(ord(i)*11, 29))*x(i)) =l= 400; Model m / all /; m.optCr = 0; """
SPLIT = """Set i / 1*4 /, j / 1*30 /; Parameter a(i,j); a(i,j) = floor(uniform(0, 100)); Binary Variables x(j);
    Positive Variables s(i), t(i); Variable z; Equations o, c(i); o.. z =e= sum(i, s(i) + t(i));
    c(i).. sum(j, a(i,j)*x(j)) + s(i) - t(i) =e= floor(sum(j, a(i,j))/2); Model m / all /; m.optCr = 0; """
ROUNDED = """Set i / 1*8 /; Integer Variables x(i); Variable z; Equations o, c; o.. z =e= sum(i, sqr(x(i) - ord(i)*0.37));
    c.. sum(i, (17.3 + mod(ord(i)*11, 29))*x(i)) =g= 400.5; Model m / all /; m.optCr = 0; """


def last(source, solver=None):
    return run_gams(source, solver=solver).solves[-1].result


def status(result):
    return int(result.solve_status), int(result.model_status)


class LimitTests(unittest.TestCase):
    def ends(self, source, solver, expected, rust, python):
        result = last(source, solver)
        self.assertEqual(status(result), expected, result.message)
        # Each engine has its own words. The built-in solvers of Python do not tell nodes from time.
        self.assertTrue(result.message.startswith(rust if RUST else python), result.message)
        return result

    def test_node_limit(self):
        nodes, both = "Stopped at the node limit", "Node/time limit reached before finding integer solution"
        self.ends(KNAPSACK + "m.nodLim = 1; Solve m using mip max z;", "bnb", (3, 14), nodes, both)
        if HAS_HIGHS:
            self.ends(SPLIT + "m.nodLim = 1; Solve m using mip min z;", "highs", (4, 8), nodes, "HighsModelStatus.kSolutionLimit")
        if HAS_IPOPT:
            self.ends(ROUNDED + "m.nodLim = 1; Solve m using miqcp min z;", None, (3, 8), nodes, "Stopped by a limit")

    def test_time_limit(self):
        clock, both = "Stopped at the time limit", "Node/time limit reached before finding integer solution"
        self.ends(KNAPSACK + "m.resLim = 0.05; Solve m using mip max z;", "bnb", (3, 14), clock, both)
        if HAS_HIGHS:
            result = self.ends(SPLIT + "m.resLim = 1; Solve m using mip min z;", "highs", (3, 8), clock, "HighsModelStatus.kTimeLimit")
            # No time is left for the prices, which must not hide the limit
            self.assertTrue(result.message.endswith("; fixed-model marginals unavailable"), result.message)

    def test_iteration_limit(self):
        self.ends(KNAPSACK + "m.iterLim = 5; Solve m using mip max z;", "bnb", (2, 14), "Stopped at the iteration limit",
                  "Root LP relaxation interrupted: Iteration limit reached")

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_iteration_limit_of_a_sum_of_squares(self):
        # Python still finds the minimum from the squares alone, which the Rust engine does not do. It says where it stopped.
        for limit, expected in ((1, (2, 12)), (2, (2, 12)), (3, (1, 2))):
            result = last(f"option iterLim = {limit}; Variables x, z; Equation e; e.. z =e= sqr(x - 2); Model m / all /; "
                          "Solve m using nlp min z;")
            self.assertEqual(status(result), expected if RUST else (1, 2), result.message)
            if status(result) == (1, 2):
                self.assertAlmostEqual(result.objective_value, 0.0)
            else:
                self.assertTrue(result.message.startswith("Stopped at the iteration limit"), result.message)

    def test_both_limits(self):
        # The nodes of a search that is far from its time limit
        self.ends(KNAPSACK + "m.nodLim = 3; m.resLim = 1000; Solve m using mip max z;", "bnb", (3, 14),
                  "Stopped at the node limit", "Node/time limit reached")


class BlameTests(unittest.TestCase):
    LOST = "((1e16 + 1) - 1e16)"

    def test_lost_constants(self):
        advice = ("e(a): constants cancel or are rounded away, so the solver did not see the equation as written: "
                  "scale the model, or give its variables bounds")
        for row, kinds in ((f"x =g= {self.LOST}*(1 - x)", ("lp", "rmip", "mip", "nlp", "qcp")),
                           (f"x*abs(x) =g= 3 + 3*{self.LOST}*(1 - x)", ("nlp",))):
            for kind in kinds:
                with self.subTest(row=row, kind=kind):
                    result = last(f"Set i / a /; Variable x; x.up = 1.9; Equations e(i), f; e(i).. {row}; f.. x =l= 1.8; "
                                  f"Model m / all /; Solve m using {kind} min x;")
                    self.assertIn(status(result), ((4, 6), (4, 7)), result.message)
                    self.assertIn("; " + advice, result.message)  # and f is not named

    def test_ordinary_equations_get_no_blame(self):
        for row in ("x =g= 0.1*3*(1 - x)", "x =g= 1/3 + (0.1 + 0.2 - 0.3)*x"):
            result = last(f"Variable x; x.up = 1; Equation e; e.. {row}; Model m / all /; Solve m using lp min x;")
            self.assertEqual(status(result), (1, 1), result.message)
            self.assertNotIn("as written", result.message)

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_equation_out_of_reach(self):
        text = """Set i / a /; Variables z, t; Positive Variables x(i), y; x.up(i) = 1; y.up = 1; Equations o, e(i);
            o.. z =e= sum(i, sqr(x(i) - 1)) + exp(y) + sqr(t); e(i).. {}; Model m / all /; Solve m using nlp min z;"""
        reason = "; the model has no solution: e(a) cannot hold within the bounds of its variables"
        for row, impossible in (("x(i) + y =e= 3", True), ("x(i) + y =g= 3", True), ("x(i) + y =l= 3", False), ("x(i) + t =e= 3", False)):
            for solver in (None, "ipopt"):
                with self.subTest(row=row, solver=solver):
                    result = last(text.format(row), solver)
                    self.assertEqual(status(result), (1, 5) if impossible else (1, 2), result.message)
                    self.assertEqual(reason in result.message, impossible, result.message)


class FeasiblePointTests(unittest.TestCase):
    """Status 7 is a feasible point, since programs that test it use the levels. An unconfirmed point that is not one has 6."""

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_a_point_that_violates_an_equation(self):
        for kind in ("nlp", "dnlp"):
            # Rust also finds that the first has no solution near it. The second is within the tolerance
            for bound, expected in (("-1.1", (5, 6) if RUST else (6,)), ("-1 - 5e-7", (7,)), ("-0.9", (2,))):
                with self.subTest(kind=kind, bound=bound):
                    result = last(f"Variables x, z; Equations a, o; a.. cos(x) =e= {bound}; o.. z =e= sqr(x); x.l = 3; "
                                  f"Model m / all /; Solve m using {kind} min z;", "ipopt")
                    self.assertIn(int(result.model_status), expected, result.message)
                    self.assertEqual("violates a by 1.000e-01" in result.message, result.model_status == 6, result.message)

    def test_the_equation_as_written_decides(self):
        for kind in ("lp", "mip", "nlp"):  # the right-hand side is 1, but 0 in floats
            with self.subTest(kind=kind):
                ctx = run_gams("Variable x; Equation e; e.. x =g= ((1e16 + 1) - 1e16); Model m / all /; "
                               f"Solve m using {kind} min x;")
                result = ctx.solves[-1].result
                self.assertEqual(status(result), (4, 7 if ctx.vars["x"].level[()] >= 1 - 1e-6 else 6), result.message)


@unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
class ComplementarityPointTests(unittest.TestCase):
    """The same rule for equation systems. The iteration limit returns the start, so that the point is known."""

    def test_an_equation_without_a_value(self):
        for solver in ("mcp", "ipopt"):
            with self.subTest(solver=solver):
                ctx = run_gams(f"Variable x; x.lo = -1; x.up = 0; Equation f; f.. -2.5*sqrt(x) - log(x) =g= 2; Model m / f.x /; "
                               f"Option mcp = {solver}, iterLim = 0; Solve m using mcp;")
                result = ctx.solves[-1].result
                self.assertEqual(int(result.model_status), 6, result.message)

    def test_a_row_that_holdfixed_leaves_out(self):
        lost = "round(1e16 + 1 - 1e16)"
        for row, expected in ((f"{lost} =e= 1", 6), (f"{lost} =g= 1", 6), (f"-{lost} =l= -1", 6), (f"f + {lost} =g= 1", 6),
                              (f"{lost} =l= 0", 7)):
            for fixed in (0, 1):
                with self.subTest(row=row, holdfixed=fixed):
                    ctx = run_gams(f"Variables x, f, z; x.lo = 1; f.fx = 0; Equations a, c; a.. z =e= x; c.. {row}; Model m / all /; "
                                   f"m.holdfixed = {fixed}; Solve m using lp min z;")
                    result = ctx.solves[-1].result
                    self.assertEqual(int(result.model_status), expected, result.message)

    def test_a_row_without_variables_that_rounding_leaves_open(self):
        for row, expected in (("round(1e16 + 1 - 1e16) =g= 1", 6), ("-round(1e16 + 1 - 1e16) =l= -1", 6),
                              ("f + round(1e16 + 1 - 1e16) =g= 1", 6), ("round(1e16 + 1 - 1e16) =g= 0", 7)):
            with self.subTest(row=row):
                ctx = run_gams(f"Variables x, f; x.l = 3; f.fx = 0; Equations a, c; a.. x*x =e= 9; c.. {row}; Model m / a, c /; "
                               "Solve m using cns;")
                result = ctx.solves[-1].result
                self.assertIn(int(result.model_status), (expected, 16) if expected == 7 else (6,), result.message)


@unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
class SlowDescentTests(unittest.TestCase):
    def test_objective_that_falls_forever_but_hardly(self):
        """The largest coefficient for which the objective is convex, and a little more: it falls without end, but so slowly
        that a search in ever smaller units would only stop at its limits (77,616 iterations and 60 s for 80 variables)."""
        source = """Set i / i1*i{n} /; Alias (i, j); Variables x(i), z; Equation o;
            o.. z =e= 0.5*sum(i, sqr(x(i))) - {c:.17g}*sum((i, j)$(ord(i) < ord(j)), x(i)*x(j)); Model m / all /; Solve m using qcp min z;"""
        for n in (20, 41, 80, 120):
            for factor, expected in ((1 + 5e-13, (4, 7)), (0.9, (1, 2))):
                # In the Python engine the IPOPT build and the processor decide how the search stops, so only the verdict counts.
                either = not RUST and factor > 1
                with self.subTest(n=n, factor=factor):
                    result = last(("option resLim = 3; " if either else "") + source.format(n=n, c=factor/(n - 1)))
                    if either:
                        self.assertEqual(int(result.model_status), 7, result.message)
                        continue
                    self.assertEqual(status(result), expected, result.message)
                    self.assertLess(result.iterations, 10000)
                    self.assertNotIn("as written", result.message)  # rounding of large terms is nobody's mistake


if __name__ == "__main__":
    unittest.main()
