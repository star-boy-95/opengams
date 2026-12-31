"""Mixed complementarity problems: matching rules of the model statement, sign conventions, solvers and certification.

The solver tests run with the built-in solver and, where cyipopt is installed, with IPOPT.
ManageModelTests reads the model lists of MANAGE-WB (OPENGAMS_MANAGE_WB_DIR), which are never part of this repository.
"""

from __future__ import annotations

import itertools
import math
import os
import random
import re
import time
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from opengams import _backend, run_gams
from opengams.api import Container, Equation, Model, Set, Sum, Variable
from opengams.errors import EvaluationError, ModelError, OpenGAMSError, ParseError, SolverError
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
    complementarity_failures,
    written_gradient,
)
from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLSmoothMin, NLSmoothUnary, NLUnaryOp, NLVar
from opengams.lang.arith import FUNCTIONS
from opengams.lang.evaluator import SYMBOLIC_ARGS
from opengams.lang.precise import PRECISIONS, _Rules, _Undecided, precise_interval, precise_value
from opengams.lang.runtime import GAMSRuntime, Match
from opengams.reporting.listing import generate_listing
from opengams.solvers.base import SolverBackend
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.mcp import solve_sparse
from opengams.solvers.registry import LARGE_MCP, SolverRegistry

HAS_IPOPT = IPOPTSolver().is_available()
SOLVERS = ("mcp", "ipopt") if HAS_IPOPT else ("mcp",)
MANAGE = os.environ.get("OPENGAMS_MANAGE_WB_DIR", "")
INF = math.inf
RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here


def run(source, solver=None):
    return GAMSRuntime(forced_solver=solver).run_source(source)


def generate(source):
    return GAMSRuntime(check_only=True).run_source(source).solves[-1].problem


def outcome(ctx):
    return ctx.solves[-1].result


def one(body, bounds="", solver=None, model="e.x", kind="Variable"):
    """Solve the MCP with the equation ``body`` and the variable x."""
    return run(f"{kind} x; Equation e; e.. {body}; {bounds} Model m / {model} /; Solve m using MCP;", solver)


# Two scalar equations and variables to build model lists from
LISTS = """
Positive Variables x, y; Variables u, v; Equations e, f, g, h;
e.. x + y =g= 1;  f.. y - x =g= -1;  g.. u + x =e= 2;  h.. v - u =e= y;
"""


class ModelStatementTests(unittest.TestCase):
    def matches(self, declarations, name="m"):
        model = run(LISTS + declarations).models[name]
        return model.equations, {
            eq: ("-" if match.flipped else "") + "|".join(match.variables) for eq, match in model.pairs.items()}

    def test_lists(self):
        for text, equations, pairs in (
            ("Model m / e.x, f.y, g, h /;", "efgh", {"e": "x", "f": "y"}),
            ("Model m / e.x\n f . y\n g.u /;", "efg", {"e": "x", "f": "y", "g": "u"}),
            ("Model m / -e.x, f.y /;", "ef", {"e": "-x", "f": "y"}),  # GAMS: the flipped equation
            ("Model m / e:(x|y), (f | g):u /;", "efg", {"e": "x|y", "f": "u", "g": "u"}),
            ("Model m1 / e.x, f.y /, m / m1, g, h /;", "efgh", {"e": "x", "f": "y"}),
            ("Model m1 / e.x, f.y /, m / m1 - f + g.u /;", "eg", {"e": "x", "g": "u"}),
            ("Model m1 / e.x, f.y /, m / m1 - f + f.u /;", "ef", {"e": "x", "f": "u"}),
            ("Model m1 / e.x, f.y /, m / m1 -e +e /;", "fe", {"f": "y"}),  # removes the match
            ("Model m1 / e.x, f.y /, m2 / f.y /, m / m1 - m2 /;", "e", {"e": "x"}),
            ("Model m1 / e, f.y /, m / m1, e.x /;", "ef", {"e": "x", "f": "y"}),
            ("Model m1 / e.x /, m / m1, e.x, e /;", "e", {"e": "x"}),
        ):
            with self.subTest(text):
                self.assertEqual(self.matches(text), (list(equations), pairs))
        # "-eq" removes, matched or not, and "-eq.var" always adds the flipped equation, whatever separates them
        for text, equations, pairs in (
            ("m1 - e", "f", {"f": "y"}),
            ("m1, -e", "f", {"f": "y"}),
            ("m1 - g", "ef", {"e": "x", "f": "y"}),
            ("m1 - e, -e.x", "fe", {"f": "y", "e": "-x"}),
            ("m1 -e -e.x", "fe", {"f": "y", "e": "-x"}),
            ("m1 - e + (-e.x)", "fe", {"f": "y", "e": "-x"}),
            ("m1 - e + -e.x", "fe", {"f": "y", "e": "-x"}),
            ("m1 - e, ( - e : x )", "fe", {"f": "y", "e": "-x"}),
            ("m1 - e - e:(x|u)", "fe", {"f": "y", "e": "-x|u"}),
            ("m1 - g.u", "efg", {"e": "x", "f": "y", "g": "-u"}),
            ("(-e.x), f.y", "ef", {"e": "-x", "f": "y"}),
            ("-(e|f):x", "ef", {"e": "-x", "f": "-x"}),
            ("m2 - e + e.x", "fe", {"f": "y", "e": "x"}),
            ("m2, m2", "ef", {"e": "-x", "f": "y"}),
        ):
            with self.subTest(text):
                self.assertEqual(self.matches(f"Model m1 / e.x, f.y /, m2 / -e.x, f.y /, m / {text} /;"),
                                 (list(equations), pairs))
        equations, pairs = self.matches("Model m / all - e - e.x, f.y /;")
        self.assertEqual((equations, pairs), ([*"fghe"], {"e": "-x", "f": "y"}))
        equations, pairs = self.matches("Model m / all, e.x, f.y /;")
        self.assertEqual((equations, pairs), ([*"efgh"], {"e": "x", "f": "y"}))

    def test_errors(self):
        for text, message in (
            ("Model m / e.x, e.y /;", "has both 'e.x' and 'e.y'"),
            ("Model m1 / e.x /, m2 / e.y /, m / m1, m2 /;", "has both 'e.x' and 'e.y'"),
            ("Model m1 / e.x /, m2 / -e.x /, m / m1, m2 /;", "has both 'e.x' and '-e.x'"),
            ("Model m / -e.x, e.x /;", "has both '-e.x' and 'e.x'"),
            ("Model m / e.x, -e.x /;", "'-e.x' adds the flipped equation, but 'e' is already in the model"),
            ("Model m / e, -e.x /;", "'e' is already in the model"),
            ("Model m / -e.x, -e.x /;", "'e' is already in the model"),
            ("Model m1 / e.x /, m / m1 - e.x /;", "'-e' removes it, and '-e, -e.x' flips it"),
            ("Model m1 / e.x /, m / m1 - e.y /;", "'e' is already in the model"),
            ("Model m / all - e.x /;", "'e' is already in the model"),
            ("Model m / e.zz /;", "'zz', which is not a variable"),
            ("Model m / zz.x /;", "not a declared equation"),
            ("Model m1 / e.x /, m / m1.x /;", "not a declared equation"),
            ("Set i / a /; Variable w(i); Model m / e.w /;", "dimensions of the match e.w"),
        ):
            with self.subTest(text), self.assertRaisesRegex(EvaluationError, re.escape(message)):
                run(LISTS + "e.m = 0; x.m = 0;" + text)
        for text in ("all.x", "e:(x,y)", "(e|f)", "(e,f):(x,y)", "e.", "- f", "e.x - -f.y", "e.x + -f", "(-e.x", "(-e)", "-(-e.x)"):
            with self.subTest(text), self.assertRaises(ParseError):
                run(LISTS + f"Model m / {text} /;")

    def test_a_failed_declaration_changes_nothing(self):
        runtime = GAMSRuntime()
        runtime.run_source(LISTS + "Model m / e.x /;")
        for text in ("Model m2 / f.y /, m3 / e.x, e.y /;", "$onMultiR\nModel m / f.y /, m2 / g.zz /;"):
            with self.subTest(text), self.assertRaises(OpenGAMSError):
                runtime.run_source(text)
            self.assertEqual(list(runtime.ctx.models), ["m"])
            model = runtime.ctx.models["m"]
            self.assertEqual((model.equations, model.pairs), (["e"], {"e": Match(("x",))}))
        runtime.run_source("$onMultiR\nModel m / f.y /;")
        self.assertEqual(runtime.ctx.models["m"].pairs, {"f": Match(("y",))})

    def test_solve_statement(self):
        for goal in ("minimizing u", "maximizing u"):
            with self.subTest(goal), self.assertRaisesRegex(ParseError, "MCP takes no objective"):
                run(LISTS + f"Model m / e.x, f.y, g, h /; Solve m using MCP {goal};")

    def test_other_model_types_ignore_the_matches(self):
        problem = generate(LISTS + "Model m / -e.x, f.y, g, h /; Solve m using LP minimizing u;")
        self.assertEqual([(eq.pair_col, eq.sense) for eq in problem.equations][:2], [(-1, EqSense.GE)] * 2)

    def test_export_is_refused(self):
        problem = generate(LISTS + "Model m / e.x, f.y, g, h /; Solve m using MCP;")
        for export in (export_cplex_lp, export_mps):
            with self.assertRaisesRegex(SolverError, "MCP"):
                export(problem)


INDEXED = """
Set i / a, b, c /, s(i) / a, b /;
Positive Variables x(i), y(i); Variable z; Equations e(i), f(i), g;
"""


class MatchingTests(unittest.TestCase):
    """The rules by which GAMS turns rows, columns and matches into a square MCP."""

    def pairs(self, source):
        problem = generate(source + " Solve m using MCP;")
        return {eq.full_name: problem.variables[eq.pair_col].full_name if eq.pair_col >= 0 else ""
                for eq in problem.equations}

    def refuse(self, source, message):
        with self.assertRaisesRegex(ModelError, message):
            generate(source + " Solve m using MCP;")

    def test_rows_match_the_columns_with_their_labels(self):
        self.assertEqual(
            self.pairs(INDEXED + "e(i).. x(i) =g= z; g.. z =e= sum(i, x(i)) + 1; Model m / e.x, g /;"),
            {"e(a)": "x(a)", "e(b)": "x(b)", "e(c)": "x(c)", "g": ""})

    def test_several_equations_share_the_columns_of_one_variable(self):  # as MANAGE-WB's e_pap.pxFac, e_pxfac.pxFac
        self.assertEqual(
            self.pairs(INDEXED + "e(s).. x(s) =g= 1; f(i)$(not s(i)).. x(i) =g= 2; Model m / e.x, f.x /;"),
            {"e(a)": "x(a)", "e(b)": "x(b)", "f(c)": "x(c)"})

    def test_one_column_cannot_have_two_rows(self):
        self.refuse(INDEXED + "e(i).. x(i) =g= 1; f(s).. x(s) =g= 2; Model m / e.x, f.x /;",
                    r"x\(a\) is matched with two equations, e\(a\) and f\(a\)")

    def test_every_matched_row_needs_a_column(self):
        self.refuse(INDEXED + "e(i).. sum(s, x(s)) =g= 1; Model m / e.x /;", r"do not appear in the model: e\(c\) with x")

    def test_columns_without_a_row_must_be_fixed(self):
        source = INDEXED + "e(s).. sum(i, x(i)) =g= 1; Model m / e.x /;"
        self.refuse(source, r"variables with bounds must be matched with an equation or fixed: x\(c\)")
        self.assertEqual(self.pairs(source + "x.fx('c') = 1;"), {"e(a)": "x(a)", "e(b)": "x(b)"})

    def test_unmatched_rows_and_columns(self):
        for sense in "lgn":
            self.refuse(f"Variables x; Equation e; e.. x ={sense}= 1; Model m / e /;", "only =e= equations may be left")
        self.refuse("Variables x, y; Equation e; e.. x + y =e= 1; Model m / e /;",
                    r"not square: 1 unmatched equation\(s\) but 2 unmatched free")
        self.refuse("Variables x; Equations e, f; e.. x =e= 1; f.. 2*x =e= 1; Model m / e, f /;", "not square: 2 unmatched")
        self.refuse("Variables x, y; Equations e, f; e.. x + y =g= 1; f.. x =e= 1; Model m / e.x, f, /; y.fx = 1;",
                    "not square: 1 unmatched .* 0 unmatched")

    def test_senses_and_bounds(self):
        """Table 2 of the GAMS documentation on MCP."""
        bounds = {"lower": "x.lo = 0;", "upper": "x.up = 0;", "free": "", "double": "x.lo = 0; x.up = 1;", "fixed": "x.fx = 1;"}
        for (name, bound), sense in itertools.product(bounds.items(), "negl"):
            source = f"Variable x; Equation e; e.. x ={sense}= 0.5; {bound} Model m / e.x /;"
            with self.subTest(bound=name, sense=sense):
                if (name, sense) in (("lower", "l"), ("upper", "g")):
                    self.refuse(source, f"has only an? {name} bound. Use")
                else:
                    self.assertEqual(self.pairs(source), {"e": "x"})
                    self.assertEqual(outcome(run(source + "Solve m using MCP;")).model_status, ModelStatus.OPTIMAL)

    def test_discrete_variables_are_refused(self):
        self.refuse("Binary Variable x; Equation e; e.. x =g= 0.5; Model m / e.x /;", "discrete")

    def test_fixed_variables(self):
        """Fixing a variable obviates its equation; with holdfixed the row leaves the model, and counts stay equal."""
        source = INDEXED + """
        e(i).. x(i) - 1 =g= 0;  f(i).. y(i) =g= x(i);  x.fx('a') = 5; x.fx('b') = 0;
        Model m / e.x, f.y /; m.holdfixed = {}; Solve m using MCP;
        Scalars ne, nv; ne = m.numequ; nv = m.numvar;"""
        for hold, size in ((0, 6), (1, 4)):
            ctx = run(source.format(hold))
            with self.subTest(hold=hold):
                self.assertEqual(outcome(ctx).model_status, ModelStatus.OPTIMAL)
                self.assertEqual([ctx.params[name].get(()) for name in ("ne", "nv")], [size, size])
                self.assertEqual([ctx.vars["y"].level[key,] for key in "abc"], [5.0, 0.0, 1.0])
        slack = run(source.format(0)).vars["x"].marginal
        self.assertEqual([slack["a",], slack["b",]], [4.0, -1.0])  # either sign: x is at both bounds

    def test_rows_of_constants(self):
        source = "Variable x, c; Equations e, f; e.. c =n= {}; f.. x =e= 1; c.fx = 1; {} Model m / e.x, f.c /; m.holdfixed = 1; Solve m using MCP;"
        # e is a constant: it keeps x at the bound its sign belongs to, and is not tested as an equation
        for rhs, level in ((0, 2.0), (3, 7.0)):
            ctx = run(source.format(rhs, "x.lo = 2; x.up = 7;"))
            self.assertEqual((outcome(ctx).model_status, ctx.vars["x"].level[()]), (ModelStatus.OPTIMAL, level))
        for solver in (*SOLVERS, None):
            self.assertFalse(outcome(run(source.format(0, ""), solver)).is_optimal)

    def test_variable_list(self):  # as MANAGE-WB's e_einn:(einn | frontBGP)
        source = "Variables x, y; Equations e; e.. x + y =e= 3; {} Model m / e:(x|y) /; m.holdfixed = {}; Solve m using MCP;"
        for hold in (0, 1):
            ctx = run(source.format("x.fx = 1;", hold))
            self.assertEqual((ctx.vars["y"].level[()], outcome(ctx).model_status), (2.0, ModelStatus.OPTIMAL))
        self.assertEqual(outcome(run(source.format("x.fx = 1; y.fx = 7;", 1))).model_status, ModelStatus.OPTIMAL)
        with self.assertRaisesRegex(ModelError, "more than one unfixed variable: x, y"):
            generate(source.format("", 0))


class ConventionTests(unittest.TestCase):
    """F = lhs - rhs whatever the sense of the equation: the bounds alone decide which sign F may have."""

    def test_signs(self):
        # (equation, bounds) -> x, F
        for solver, (body, bounds, x, value) in itertools.product(SOLVERS, (
            ("x =g= 3", "x.lo = 0;", 3, 0),
            ("x =g= -3", "x.lo = 0;", 0, 3),  # at the lower bound with F > 0
            ("x =l= -3", "x.up = 0;", -3, 0),
            ("x =l= 3", "x.up = 0;", 0, -3),  # at the upper bound with F < 0
            ("x =n= 5", "x.lo = 0; x.up = 2;", 2, -3),
            ("x =n= 1", "x.lo = 0; x.up = 2;", 1, 0),
            ("x =n= -5", "x.lo = 0; x.up = 2;", 0, 5),
            ("x =e= 5", "x.lo = 0; x.up = 2;", 2, -3),  # =e= is complementarity too, and is redefined here
            ("x =g= 5", "x.lo = 0; x.up = 2;", 2, -3),
            ("x =l= -5", "x.lo = 0; x.up = 2;", 0, 5),
            ("2*x - 3 =n= x", "", 3, 0),
        )):
            with self.subTest(solver=solver, body=body, bounds=bounds):
                ctx = one(body, bounds, solver)
                self.assertEqual(outcome(ctx).model_status, ModelStatus.OPTIMAL)
                self.assertAlmostEqual(ctx.vars["x"].level[()], x, places=9)
                self.assertAlmostEqual(ctx.vars["x"].marginal[()], value, places=9)  # the slack of its row
                self.assertAlmostEqual(ctx.eqs["e"].marginal[()], x, places=9)  # the level of its variable

    def test_minimum_as_complementarity(self):
        """MANAGE-WB: rrat =l= ratio with rrat.up = 1 stands for rrat = min(ratio, 1)."""
        for ratio in (0.25, 1.0, 4.0):
            self.assertAlmostEqual(one(f"x =l= {ratio}", "x.up = 1;").vars["x"].level[()], min(ratio, 1.0), places=9)

    def test_flipped_equation(self):
        """The example of the GAMS documentation: -supply.price is price =g= 10."""
        ctx = one("10 =l= x", model="-e.x", kind="Positive Variable")
        self.assertEqual((ctx.vars["x"].level[()], ctx.eqs["e"].lower[()]), (10.0, 10.0))
        self.assertAlmostEqual(one("sqr(x) =l= 9", "x.up = 9; x.lo = 0; x.l = 1;", model="-e.x").vars["x"].level[()], 0.0)

    def test_redefined_rows_are_counted(self):
        for body, bounds, count in (("x =e= 5", "x.up = 2;", 1), ("x =e= 1", "x.up = 2;", 0), ("x =n= 5", "x.up = 2;", 0),
                                    ("x =g= 5", "x.lo = 0; x.up = 2;", 1), ("x =l= -5", "x.lo = 0; x.up = 2;", 1)):
            ctx = run(f"Variable x; Equation e; e.. {body}; {bounds} Model m / e.x /; Solve m using MCP; Scalar n; n = m.numredef;")
            self.assertEqual(ctx.params["n"].get(()), count, body)

    def test_redefined_rows_are_shown(self):
        source = ("Set i / a, b /; Variable x(i), y; Equation e(i), f; e(i).. x(i) =e= 5; f.. y =e= x('a'); {} "
                  "Model m / e.x, f.y /; Solve m using MCP;")
        ctx = run(source.format("x.up('a') = 2;"))
        note = "1 equation is not satisfied, because its variable is at its bound (REDEF): e(a) with x(a)"
        self.assertEqual(outcome(ctx).redefined, [0])
        self.assertIn(note, outcome(ctx).message)
        listing = generate_listing(ctx)
        self.assertEqual([line.split()[0] for line in listing.splitlines() if line.endswith(" REDEF")], ["e(a)"])
        self.assertIn("REPORT SUMMARY :        1  REDEFINED", listing)
        # a fixed variable is meant to drop its equation: it counts, without a sentence
        ctx = run(source.format("x.fx('a') = 2;"))
        self.assertEqual((outcome(ctx).redefined, "REDEF" in outcome(ctx).message), ([0], False))
        ctx = run(source.format(""))
        self.assertEqual((outcome(ctx).redefined, "REDEF" in outcome(ctx).message), ([], False))
        self.assertIn("REPORT SUMMARY :        0  REDEFINED", generate_listing(ctx))

    def test_levels_and_marginals_of_a_transport_model(self):
        for solver in SOLVERS:
            ctx = run(TRANSPORT, solver)
            with self.subTest(solver=solver):
                self.assertEqual(outcome(ctx).model_status, ModelStatus.OPTIMAL)
                level = ctx.vars["x"].level
                cost = sum(ctx.params["c"].values[key] * level[key] for key in ctx.params["c"].values)
                self.assertAlmostEqual(cost, 153.675, places=6)
                self.assertAlmostEqual(ctx.vars["p"].level["new-york",], 0.225, places=8)
                for key in ctx.params["c"].values:  # both are nonnegative and one of them is zero
                    slack = ctx.vars["x"].marginal[key]
                    self.assertGreaterEqual(min(level[key], slack), -1e-6)
                    self.assertLess(min(level[key], slack), 1e-6)
                self.assertAlmostEqual(ctx.eqs["demand"].level["topeka",], 275.0, places=5)
        listing = generate_listing(ctx)
        self.assertIn("TYPE    MCP", listing)
        self.assertIn("**** MODEL STATUS      1 Optimal", listing)


TRANSPORT = """
Sets i / seattle, san-diego /, j / new-york, chicago, topeka /;
Parameters a(i) / seattle 350, san-diego 600 /, b(j) / new-york 325, chicago 300, topeka 275 /;
Table c(i,j)
            new-york  chicago  topeka
seattle        0.225    0.153   0.162
san-diego      0.225    0.162   0.126 ;
Positive Variables x(i,j), w(i), p(j); Equations profit(i,j), supply(i), demand(j);
profit(i,j).. w(i) + c(i,j) =g= p(j);
supply(i)..   a(i) =g= sum(j, x(i,j));
demand(j)..   sum(i, x(i,j)) =g= b(j);
Model transport / profit.x, supply.w, demand.p /; Solve transport using MCP;
"""

# Kojima and Shindo: solutions (sqrt(6)/2, 0, 0, 1/2), where F2 or F3 = 0 = x, and (1, 0, 3, 0)
KOJIMA = """
Positive Variables x1, x2, x3, x4; Equations e1, e2, e3, e4;
e1.. 3*sqr(x1) + 2*x1*x2 + 2*sqr(x2) + x3 + 3*x4 =g= 6;
e2.. 2*sqr(x1) + x1 + sqr(x2) + {}*x3 + 2*x4 =g= 2;
e3.. 3*sqr(x1) + x1*x2 + 2*sqr(x2) + 2*x3 + {}*x4 =g= {};
e4.. sqr(x1) + 3*sqr(x2) + 2*x3 + 3*x4 =g= 3;
Model m / e1.x1, e2.x2, e3.x3, e4.x4 /; Solve m using MCP;
"""

# Arrow-Debreu economy: sectors of which some cannot compete, linked by inputs, and a price as numeraire
ECONOMY = """
Set i / i1*i{n} /; Alias (i,j); Set f / k, l /;
Parameters a(i,j), cost(i), share(i), e(f) / k 100, l 150 /;
option seed = 1;
a(i,j) = (uniform(0,0.8)/card(i)) $ (uniform(0,1) < {density});
cost(i) = uniform(0.5,2) * (1 + 0.7$(mod(ord(i),3) = 0));
share(i) = 1/card(i);
Positive Variables y(i), old(i), p(i), w(f); Variable income;
Equations zero(i), zeroOld(i), market(i), factor(f), budget;
zero(i)..    sum(j, a(j,i)*p(j)) + cost(i)*sqrt(w('k')*w('l')) =g= p(i);
zeroOld(i).. 1.3*cost(i)*w('l') =g= p(i);
market(i)..  y(i) + old(i) - sum(j, a(i,j)*y(j)) =g= share(i)*income/p(i);
factor(f)..  e(f) =g= sum(i, 0.5*cost(i)*y(i)*sqrt(w('k')*w('l'))/w(f) + 1.3*cost(i)*old(i)$sameas(f,'l'));
budget..     income =e= sum(f, w(f)*e(f));
p.lo(i) = 1e-6; w.lo(f) = 1e-6; p.l(i) = 1; w.l(f) = 1; y.l(i) = 1; income.l = 250; w.fx('l') = 1;
Model economy / zero.y, zeroOld.old, market.p, factor.w, budget /; Solve economy using MCP;
"""


class SolutionTests(unittest.TestCase):
    """Problems with known solutions, with every solver."""

    def solve(self, source):
        solved = []
        for solver in SOLVERS:
            with self.subTest(solver=solver):
                ctx = run(source, solver)
                result = outcome(ctx)
                self.assertEqual((result.solve_status, result.model_status),
                                 (SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL), result.message)
                solved.append(ctx)
        return solved

    def check(self, source, **levels):
        for ctx in self.solve(source):
            for name, level in levels.items():
                self.assertAlmostEqual(ctx.vars[name].level[()], level, delta=1e-6 * max(1.0, abs(level)), msg=name)

    def test_lcp_with_every_kind_of_variable(self):
        self.check("""
        Variables lower, upper, inside, open, fixed; Equations e1, e2, e3, e4, e5;
        lower.lo = 1; upper.up = 4; upper.lo = 0; inside.lo = 0; inside.up = 10; fixed.fx = 2;
        e1.. lower + inside =n= 0;  e2.. upper - 3*fixed =n= 0;  e3.. 2*inside - open =n= 1;
        e4.. open =e= fixed + lower;  e5.. lower + open =n= 0;
        Model m / e1.lower, e2.upper, e3.inside, e4, e5.fixed /; Solve m using MCP;""",
                   lower=1, upper=4, inside=2, open=3, fixed=2)

    def test_kojima_shindo(self):
        solutions = ((math.sqrt(6) / 2, 0, 0, 0.5), (1, 0, 3, 0))
        for numbers in ((10, 9, 9), (3, 3, 1)):  # with and without the degenerate solution
            for ctx in self.solve(KOJIMA.format(*numbers)):
                x = [ctx.vars[f"x{n}"].level[()] for n in range(1, 5)]
                self.assertTrue(any(math.dist(x, s) < 1e-5 for s in solutions), x)

    def test_economy(self):
        for ctx in self.solve(ECONOMY.format(n=12, density=0.5)):
            y, old = (ctx.vars[name].level for name in ("y", "old"))
            idle = [key for key in y if y[key] == 0.0], [key for key in old if old[key] == 0.0]
            self.assertTrue(all(y[key] + old[key] > 0.0 for key in y))
            self.assertTrue(idle[0] or idle[1])
            for name in ("k", "l"):  # Walras' law: the market of the numeraire clears as well
                self.assertAlmostEqual(ctx.vars["w"].marginal[name,], 0.0, places=5)

    def test_degenerate(self):  # x = 0 and F(x) = 0
        self.check("Positive Variables x, y; Equations e, f; e.. x + y =g= 0; f.. x + 2*y =g= 0; x.l = 3; y.l = 2;"
                   "Model m / e.x, f.y /; Solve m using MCP;", x=0, y=0)

    def test_offsets_and_scales(self):
        for body, bounds, x in (
            ("x =n= 1e6 + 0.5", "x.lo = 1e6; x.up = 1e6 + 1;", 1e6 + 0.5),
            ("x =n= 1e6 + 5", "x.lo = 1e6; x.up = 1e6 + 1;", 1e6 + 1),
            ("x =n= 0", "x.lo = 1e6; x.up = 1e6 + 1; x.l = 1e6 + 1;", 1e6),
            ("1e9*x =g= 5e9", "x.lo = 0;", 5),
            ("1e-9*x =g= 5e-9", "x.lo = 0;", 5),
            ("1e10 + x =g= 1e10 + 3", "x.lo = 0;", 3),
            ("exp(x) =n= 1e8", "x.lo = 0;", math.log(1e8)),
            ("x =n= 5e-7", "x.lo = 0; x.up = 1e-7; x.l = 0;", 1e-7),
            ("1e-6*sqr(x) =g= 9e-6", "x.lo = 0; x.l = 1;", 3),
        ):
            with self.subTest(body):
                self.check(f"Variable x; Equation e; e.. {body}; {bounds} Model m / e.x /; Solve m using MCP;", x=x)

    def test_starts_where_the_slope_all_but_vanishes(self):
        for body, start, x in (("exp(x) - 1", -720, 0), ("tanh(x) - 0.5", 360, math.atanh(0.5)), ("tanh(x) - 0.5", -30, math.atanh(0.5))):
            with self.subTest(body, start=start):
                result = run_gams(f"Variable x; Equation e; e.. {body} =n= 0; x.l = {start}; Model m / e.x /; Solve m using MCP;",
                                  solver="mcp").solves[0].result
                self.assertEqual(result.model_status, ModelStatus.OPTIMAL, result.message)
                self.assertAlmostEqual(result.primal[0], x, places=6)
        for source in (  # must not crash; a literal 1e-313 would become EPS under the default $offDigit
            "Variable x; Equation e; e.. 1e-160*1e-153*x =n= 1; Model m / e.x /; Solve m using MCP;",
            "Variables x, y; x.lo = 0; x.up = 1e-160*1e-155; Equations e, f; e.. 1e10*x =n= 1; f.. sqr(y) + 1 =n= 0;"
            "Model m / e.x, f.y /; Solve m using MCP;",
        ):
            run_gams(source, solver="mcp")

    def test_intervals_narrower_than_the_tolerance_of_a_residual(self):
        for body, width, start, x in (
            ("x =n= 1e-8", 1e-8, 0, 1e-8), ("x =n= 4e-9", 1e-8, 0, 4e-9), ("x =n= 4e-9", 1e-8, 1e-8, 4e-9),
            ("x =n= -1e-9", 1e-8, 1e-8, 0), ("1e3*x =n= 4e-6", 1e-8, 0, 4e-9), ("x + 1 =n= 1 + 5e-5", 1e-4, 0, 5e-5),
            ("sqr(x + 1) =n= sqr(1 + 5e-7)", 1e-6, 0, 5e-7),
        ):
            for hold in (0, 1):
                for ctx in self.solve(f"Variable x; Equation e; e.. {body}; x.lo = 0; x.up = {width}; x.l = {start};"
                                      f"Model m / e.x /; m.holdfixed = {hold}; Solve m using MCP;"):
                    self.assertAlmostEqual(ctx.vars["x"].level[()], x, delta=2e-3 * width, msg=body)

    def test_restarts_at_the_other_bound(self):  # F is positive everywhere, but smallest at the start
        for solver in ("mcp", None):
            ctx = one("-0.1*sqr(x) =n= -1.06e-5", "x.lo = 0; x.up = 1e-2; x.l = 1e-2;", solver)
            self.assertEqual((outcome(ctx).model_status, ctx.vars["x"].level[()]), (ModelStatus.OPTIMAL, 0.0))

    def test_large_coefficients_of_other_variables_do_not_hide_an_error(self):
        # c cannot move and y stays at 0, so x alone has to make up for the residual of 5e-9
        self.check("Positive Variables x, y; Equations e, f; e.. 1e-9*x + y =g= 5e-9; f.. y + 1 =g= 0;"
                   "Model m / e.x, f.y /; Solve m using MCP;", x=5, y=0)
        self.check("Positive Variable x; Variable c; c.fx = 1; Equation e; e.. 1e-9*x + c =g= 1 + 5e-9;"
                   "Model m / e.x /; Solve m using MCP;", x=5)

    def test_equations_undefined_outside_the_bounds(self):
        self.check("Positive Variable x; Equation e; e.. x*log(x) + x**1.5 =g= x + x**0.5; x.lo = 1e-9; x.l = 4;"
                   "Model m / e.x /; Solve m using MCP;", x=1.644486001)

    def test_a_start_that_is_the_solution_takes_no_iterations(self):
        for ctx in self.solve("option iterlim = 0;" + "Positive Variable x; Equation e; e.. x*x =g= 4; x.l = 2;"
                              "Model m / e.x /; Solve m using MCP;"):
            self.assertEqual(outcome(ctx).iterations, 0)

    def test_random_lcps_with_a_solution(self):
        rng = random.Random(3)
        for _ in range(40):
            n = rng.randint(2, 6)
            root = [[rng.uniform(-1, 1) for _ in range(n)] for _ in range(n)]
            matrix = [[sum(r[i] * r[j] for r in root) + (i == j) for j in range(n)] for i in range(n)]
            scale = [10.0 ** rng.randint(-3, 3) for _ in range(n)]
            low = [rng.uniform(-2, 0) for _ in range(n)]
            up = [lo + rng.uniform(0.5, 2) for lo in low]
            state = [rng.choice("LUI") for _ in range(n)]
            x = [lo if s == "L" else hi if s == "U" else rng.uniform(lo, hi) for s, lo, hi in zip(state, low, up)]
            f = [{"L": 1, "U": -1, "I": 0}[s] * rng.uniform(0, 3) for s in state]
            rows = [
                EquationIR(i, "e", (str(i),), EqSense.FREE, {j: scale[i] * matrix[i][j] for j in range(n)},
                           scale[i] * (sum(a * b for a, b in zip(matrix[i], x)) - f[i]), pair_col=i)
                for i in range(n)]
            variables = [VariableIR(i, "x", (str(i),), lower=low[i], upper=up[i]) for i in range(n)]
            problem = OptimizationProblem("m", ProblemType.MCP, ObjSense.MIN, "", -1, variables, rows)
            for solver in SOLVERS:
                result = SolverRegistry().solve(problem, solver)
                self.assertTrue(result.is_optimal, (solver, result.message))
                self.assertLess(math.dist(result.primal, x), 2e-3 * n)  # F has rows of size 1e-3


class RefusalTests(unittest.TestCase):
    """A point that is not a solution is never reported as one."""

    def test_bound_at_which_the_equation_is_undefined(self):
        """A price index p**(-0.5) is +inf at p = 0, which must not count as a price held at its lower bound."""
        def failures(body, x, bounds=""):
            problem = generate(f"Positive Variable p; Equation e; {bounds} e.. {body}; Model m / e.p /; Solve m using MCP;")
            return complementarity_failures(problem, [x])

        self.assertEqual(failures("p**(-0.5) =e= 0.8", 1.5625), [])
        for body in (
            "p**(-0.5) =e= 0.8", "p**(-0.0001) =e= p", "-log(p) =g= 2", "10000 - log(p) =e= 10000*p", "log(-log(p)) =g= 1",
            "0.001*p**(-0.02) + p**0.02 =e= 1.001*p", "(1 - exp(-p))/p**1.5 =e= 1", "(p + p**2)**(-0.5) =g= 1",
            "exp(-sqrt(-log(p)))/sqrt(p) =e= 2", "(p**(1/3))**3/p**1.001 =g= 1", "abs(log(p)) =g= 1",
            "p**(1 - 1.00000000000001) =e= p", "(1 + 1e-50)*p**(-0.5) - p**(-0.5) =e= p - 1",
            "(arctan2(p,-1) - arctan2(-p,-1))/p**0.25 =e= 1",
            "(p**(-1e-16) - 1)/p =e= 0", "1 + sqrt(2)*(1 + 1e-50)*p**(-0.5) =g= 2**0.5*p**(-0.5)",
            "((4 + p)**1.5 - 8.000000001)/p + 1e7 =g= 0",
            "log(1 + p + exp(-150))/p =e= log(2 + exp(-150))", "log(1 + p + 1e-70)/p =e= 0.5",
            "(p + 1 - 1/3 - 1/3 - 1/3)**(-0.5) =e= 1", "(p + 1 - (1/3 + 1/3 + 1/3))**(-0.5) =e= 1",
            "(p + 0.1 + 0.2 - 0.2 - 0.1)**(-0.5) =e= 1", "(p + sqrt(2)*sqrt(2) - 2)**(-0.5) =e= 1",
            "(1e16 + 1 - 1e16)/sqrt(p) =e= p", "(exp(40) + 1 - exp(40))/sqrt(p) =e= p", "(1 + 1e-50 - 1)*p**(-0.5) + 1 =e= p",
        ):
            with self.subTest(body):
                self.assertIn("undefined there", failures(body, 1e-15)[0][1])
        self.assertIn("undefined there", failures("log(1 - p) =e= 0.5 - p", 1 - 1e-15, "p.up = 1;")[0][1])
        # A value or a finite limit at the bound can hold the price there
        for body in (
            "p + 1 =g= 0", "p*log(p) + 1 =g= 0", "(p - p**1.1)/p =e= 0", "1 + 1/log(p) =g= 0", "exp(-1/p) + 1 =g= 0",
            "1 + 1/(1 + 0.001*p**(-0.05)) =e= 0", "(exp(p) - 1 - p)/p**2 =g= 0", "(p**(-0.5) + 1)/(p**(-0.5) + 2) =g= 0",
            "((p**0.3)**1.5)*log(p) + 1 =g= 0", "max(p, p**2)/p =g= 0", "p**p =g= 0", "log(p + p**2) - log(p) + 1 =g= 0",
            "1 + (0.5*p**(-1/3) + 0.5)**(-3)/p =e= 0", "1 + (0.5*p**(-0.3) + 0.5)**(-1/0.3)/p =e= 0",
            "1 + (0.5*p**(-1.6270587) + 0.5)**(-1/1.6270587)/p =e= 0", "sqrt(2*p)*p**(-0.5) =g= 1",
            "((4 + p)**1.5 - 8)/p =e= 2", "(log(2 + p) - log(2))/p =e= 0", "(sqrt(2 + p) - sqrt(2))/p =e= 0",
            "(exp(1 + p) - exp(1))/p =e= 0", "p**0.7*p**0.3/p =e= 0",
            "(log(1 + p + exp(-150)) - log(1 + exp(-150)))/p =e= 0",
            "(p + 1.01 - 1/3 - 1/3 - 1/3)**(-0.5) =e= 1",
            "1 + max(0, exp(-1/p)) =e= 0", "1 + abs(exp(-1/p)) =e= 0",
        ):
            with self.subTest(body):
                self.assertEqual(failures(body, 1e-15), [])
        self.assertEqual(failures("-1 - (1 - p)*log(1 - p) =e= 0", 1 - 1e-15, "p.up = 1;"), [])
        # An elasticity and its reciprocal, which floats have rounded
        calibrated = "Scalars rho / 0.424050331465 /, inverse; inverse = -1/rho;"
        self.assertEqual(failures("1 + (0.5*p**(-rho) + 0.5)**inverse/p =e= 0", 1e-15, calibrated), [])

    def test_solutions_close_to_a_bound_at_which_an_equation_is_undefined(self):
        def failures(body, x):
            problem = generate(f"Positive Variable p; Equation e; e.. {body}; Model m / e.p /; Solve m using MCP;")
            return complementarity_failures(problem, [x])

        for body, x in (("p**(-0.5) =e= 1e4", 1e-8), ("1e-3*p**(-0.5) =e= 1e3", 1e-12)):
            for factor in (1.0, 1 - 1e-12, 1 + 1e-12):
                with self.subTest(body, factor=factor):
                    self.assertEqual(failures(body, x * factor), [])
        # Exactly 0 as written, while floats divide by 0
        self.assertEqual(failures("1/(p - 1 + (1e16 + 1 - 1e16)) =e= 1", 1.0), [])

    def test_small_flow_is_an_interior_solution(self):
        # At x = 1e-7 the correction to y is too small to represent. Projecting x to zero would invalidate h.
        source = """Positive Variables x, y; Equations e, h; x.l = 1e-7; y.l = 1;
        e.. 1e-10*x + y =e= 1; h.. y + 1e-7/x =e= 2;
        Model m / e.x, h.y /; Solve m using MCP;"""
        for solver in (*SOLVERS, None):
            with self.subTest(solver=solver):
                result = outcome(run(source, solver))
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(result.primal[0], 1e-7, delta=1e-19)
                self.assertAlmostEqual(result.primal[1], 1.0, delta=1e-12)

    def test_equation_of_a_fixed_variable_needs_no_slope(self):
        for solver in SOLVERS:
            result = outcome(run("Positive Variables p, q; Equations e, h; p.fx = 0; e.. sqrt(p) =e= 0; h.. q =e= 1;"
                                 "Model m / e.p, h.q /; m.holdfixed = 0; Solve m using MCP;", solver))
            self.assertTrue(result.is_optimal, result.message)

    def test_several_variables_at_bounds_where_an_equation_is_undefined(self):
        source = """Positive Variables x, y; Equations e, h; e.. {}; h.. {}; Model m / e.x, h.y /; Solve m using MCP;"""
        for first, second, count in (
            ("(x + y)**(-0.5) =e= 1", "(x + y)**(-0.5) =e= 1", 2),
            ("x + 1 =g= 0", "y =e= x**(-0.5)", 1),  # y belongs to x = 1e-15, but not to x = 0
            ("x + 1 =g= 0", "y + 1 =g= x*log(x)", 0),
            ("x + 1 =g= 0", "y + 1 =e= 1/(1 + 0.001*x**(-0.05))", 0),  # a share, with both activities idle
            ("x/(x + y) + 1 =g= 0", "y/(x + y) + 1 =g= 0", 0),
        ):
            with self.subTest(first):
                y = 1e-15 if count != 1 else 1e-15**-0.5
                found = complementarity_failures(generate(source.format(first, second)), [1e-15, y])
                self.assertEqual(len(found), count, found)

    def assertUnsolved(self, source, *statuses):
        for solver in SOLVERS:
            with self.subTest(solver=solver, source=source):
                ctx = run(source, solver)
                result = outcome(ctx)
                self.assertFalse(result.is_optimal or result.has_feasible_solution, result.message)
                self.assertIn(result.model_status, statuses or (
                    ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INFEASIBLE, ModelStatus.INTERMEDIATE_INFEASIBLE))

    def test_problems_without_a_solution(self):
        # The equations of these come within 1e-6 of holding, so Rust cannot tell them from tiny models that have a solution.
        # It says that none is confirmed. Python denies a solution.
        near = ("sqr(x) =e= -1e-7", "1/(1 + sqr(x)) =e= 0", "-1/(1 + x) =g= 0")
        for body, bounds in (
            ("-1 - 1/(1 + x) =g= 0", "x.lo = 0;"),
            ("-1 - 1e-3*x =g= 0", "x.lo = 0;"),
            ("sqr(x) =e= -1", "x.l = 2;"),
            ("sqr(x) =e= -1e-7", "x.l = 2;"),
            ("1/(1 + sqr(x)) =e= 0", "x.l = 1;"),  # only in the limit
            ("-1/(1 + x) =g= 0", "x.lo = 0;"),  # so is this
        ):
            source = f"Variable x; Equation e; e.. {body}; {bounds} Model m / e.x /; Solve m using MCP;"
            if body in near:
                for solver in SOLVERS:
                    with self.subTest(solver=solver, source=source):
                        result = outcome(run(source, solver))
                        self.assertIn(result.model_status, (7,) if RUST else (5,), result.message)
            else:
                self.assertUnsolved(source)
        self.assertUnsolved("Variables x, y; Equations e, f; e.. x + y =e= 1; f.. x + y =e= 2; Model m / e, f /; Solve m using MCP;")
        self.assertUnsolved("Positive Variable x; Equation e; e.. x =g= 1; x.up = -1; Model m / e.x /; Solve m using MCP;")

    def test_infeasibilities_are_counted(self):
        ctx = run("Variables x, y; Equations e, f; e.. x + y =e= 1; f.. x + y =e= 2; Model m / e, f /; Solve m using MCP;"
                  "Scalars n, s; n = m.numinfes; s = m.suminfes;")
        self.assertGreaterEqual(ctx.params["n"].get(()), 1)
        self.assertAlmostEqual(ctx.params["s"].get(()), 1.0, places=5)

    def test_limits(self):
        source = "option {}; Positive Variables x, y; Equations e, f; e.. exp(x) + y =g= 40; f.. y*y - x =g= 9; Model m / e.x, f.y /; Solve m using MCP;"
        for solver in SOLVERS:
            for limit, status in (("iterlim = 1", SolveStatus.ITERATION_INTERRUPT), ("iterlim = 0", SolveStatus.ITERATION_INTERRUPT),
                                  ("reslim = 0", SolveStatus.RESOURCE_INTERRUPT)):
                with self.subTest(solver=solver, limit=limit):
                    result = outcome(run(source.format(limit), solver))
                    self.assertEqual((result.solve_status, result.model_status), (status, ModelStatus.INTERMEDIATE_INFEASIBLE))
        self.assertTrue(outcome(run(source.format("iterlim = 1000"))).is_optimal)

    def test_a_solver_cannot_certify_a_wrong_point(self):
        class Liar(SolverBackend):
            name = "liar"
            supported_types = (ProblemType.MCP,)
            point = 0.0

            def solve(self, problem):
                return SolveResult("liar", SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL, primal=[self.point])

        registry = SolverRegistry()
        registry.register(Liar())
        for body, bounds, good, wrong in (
            ("x =g= 1", "x.lo = 0;", 1, (0, 1 + 1e-5, 2, -1, math.nan)),
            ("1e9 + x =g= 0", "x.lo = 0;", 0, (1e-5, 5e-7)),  # a tiny distance times a huge F
            ("1e-8*x =g= 5e-8", "x.lo = 0;", 5, (0, 4.99, 6)),  # a tiny F
            ("1e-7 + 1e-9*x =g= 0", "x.lo = 0;", 0, (5,)),
            ("x =g= 1e6 - 7", "x.lo = 1e6; x.up = 1e6 + 1;", 1e6, (1e6 + 1e-3, 1e6 + 1, 1e6 - 1e-3)),
            ("x =n= -1", "x.lo = 0; x.up = 1e-7;", 0, (1e-7,)),  # at the wrong bound of a narrow interval
            ("1e12*x =g= 1e12", "x.lo = 0;", 1, (1 + 1e-9,)),
            ("sqr(x - 1) =g= -1e-9", "x.lo = 0;", 0, (1,)),
        ):
            problem = generate(f"Variable x; Equation e; e.. {body}; {bounds} Model m / e.x /; Solve m using MCP;")
            for point in (good, *wrong):
                Liar.point = float(point)
                with self.subTest(body=body, point=point):
                    self.assertEqual(registry.solve(problem, "liar").is_optimal, point == good)
        self.assertIsNone(complementarity_failures(problem, [1.0, 2.0]))


class OffsetTests(unittest.TestCase):
    """Large constants excuse no error that a variable could repair, or that none can."""

    def solve(self, source):
        solved = []
        for solver, hold in itertools.product((*SOLVERS, None), (0, 1)):
            with self.subTest(source=source, solver=solver, holdfixed=hold):
                limit = "option reslim = 0.5;" if solver == "ipopt" else ""  # which iterates on rounding noise for long
                ctx = run(f"{limit} {source} Model m / e.x /; m.holdfixed = {hold}; Solve m using MCP;", solver)
                solved.append((solver, ctx.vars["x"].level[()], outcome(ctx)))
        return solved

    def check(self, source, solution, accuracy=0.0):
        for solver, x, result in self.solve(source):
            if solver != "ipopt":  # which cannot resolve the last digits of 1e14, but must not call it a solution
                self.assertTrue(result.is_optimal, result.message)
            if result.is_optimal:
                self.assertLessEqual(abs(x - solution), accuracy)

    def refuse(self, source, *statuses):
        for _, _, result in self.solve(source):
            self.assertFalse(result.is_optimal or result.has_feasible_solution, result.message)
            self.assertIn(result.model_status, statuses or (
                ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INTERMEDIATE_INFEASIBLE, ModelStatus.INTERMEDIATE_NONOPTIMAL))

    def test_an_offset_in_a_fixed_variable(self):
        for body, y in (
            ("y - x =n= 1e14 + 0.75", "1e14"), ("y - x =n= 1e14 + 0.1", "1e14"), ("y - 1e-3*x =n= 1e12 + 1e-3", "1e12"),
            ("sqr(y) - x =n= 1e14 + 0.75", "1e7"),
            # nonlinear, where a float cannot tell the residual from 0
            ("y - x - sqr(x) =n= 1e16 + 16", "1e16"), ("y - x - sqr(x) =g= 1e16 + 2", "1e16"),
            ("sqr(y) - x - sqr(x) =n= 1e16 + 1", "1e8"), ("y*(1 - exp(-x)) - x*y =n= 1e-3", "1e16"),
            # constants that cancel, or would be rounded away, in the equation
            ("y - x - 1e16 =n= 1", "1e16"), ("y - x - 1e16 - 1 =n= 0", "1e16"), ("y - 1e16 =n= x + 1", "1e16"),
            ("y - x =n= 1e16 + 1", "1e16"), ("(y - (1e16 + 1)) - x =n= 0", "1e16"), ("-1 - x + y =n= 1e16", "1e16"),
            ("1e16 - x - 1 - 1e16 =n= 0", "0"), ("3*(1e16 - 1e16 - 1/3) - x =n= 0", "0"),
            ("y - x - sum(i, c(i)) =n= 0", "0"), ("y - x - sum(i, c(i)) - sqr(x) =n= 0", "0"),
            ("(1e16*x + x - 1e16*x)*0 - x =n= 1", "0"), ("y - x - 1e60 =n= 1", "1e60"), ("y/3 - x =n= 1e16/3 + 1e-3", "1e16"),
        ):
            self.refuse("Set i / 1*3 /; Parameter c(i) / 1 1e16, 2 1, 3 -1e16 /;"
                        f"Positive Variable x; Variable y; y.fx = {y}; Equation e; e.. {body};")
        for body, y, x in (
            ("x - y =n= 0.75 - 1e14", "1e14", 0.75), ("y - x - sqr(x) =n= 1e16", "1e16", 0), ("y - x =n= 1e16", "1e16", 0),
            ("x + sqr(x) - y =n= 6 - 1e16", "1e16", 2), ("x - y + 1e16 =n= 1", "1e16", 1), ("x - y =n= 2 - 1e16", "1e16", 2),
            ("1e16 + x =n= y + 1", "1e16", 1), ("y + exp(x) - 1e16 =n= 1", "1e16", 0),
        ):
            self.check(f"Positive Variable x; Variable y; y.fx = {y}; Equation e; e.. {body};", x, 1e-6)

    def test_what_cannot_be_checked_is_refused(self):
        self.refuse("Positive Variable x; Variable y; y.fx = 1e10; Equation e; e.. y*sin(y) - x =n= 1e10*sin(1e10) + 1e-5;")
        self.assertTrue(one("sin(x) + x =n= 0.5", "x.lo = 0;").solves[0].result.is_optimal)  # small enough for floats

    def test_undecided_is_not_solved_and_not_infeasible(self):
        undecided, wrong = (ModelStatus.INTERMEDIATE_NONOPTIMAL,), (ModelStatus.LOCALLY_INFEASIBLE,)
        for rhs, statuses in (  # x cannot be negative, and with floats every right-hand side is 0
            ("(1 + 1e-100 - 1)/1e-100", wrong),
            ("(1 + 1e-200 - 1)/1e-200", undecided),  # needs more digits than allowed
            ("sqr((1e16 + 1) - 1e16) + sin(0)", wrong),
            ("sqr((1e16 + 1) - 1e16) + sin(1e10) - sin(1e10)", wrong),
            ("exp((1e16 + 1) - 1e16) - 1", wrong),
            ("errorf((1e16 + 1) - 1e16) - 0.5", wrong),
            ("tanh((1e16 + 1) - 1e16)", wrong),
            # floats and exact values are on different sides of a jump
            ("round((1e16 + 1) - 1e16)", undecided),
            ("round((1e16 + 1) - 1e16)*sign(3)", undecided),
            ("floor((1e16 + 1) - 1e16)", undecided),
            ("mod((1e16 + 1) - 1e16, 3)", undecided),
            ("sign((1e16 + 1) - 1e16)", undecided),
            ("ifthen((1e16 + 1) - 1e16, 1, 0)", undecided),
            ("ifthen(ifthen((1e16 + 1) - 1e16, 1, 0), 1, 0)", undecided),
            ("1$((1e16 + 1) - 1e16)", undecided),
            ("((1e16 + 1) > 1e16)", undecided),
            ("(not ((1e16 + 1) = 1e16))", undecided),
            ("rel_gt(1e16 + 1, 1e16)", undecided),
            ("bool_and((1e16 + 1) - 1e16, 1)", undecided),
            ("bool_not(bool_not((1e16 + 1) - 1e16))", undecided),
            ("sum(i, 1$((1e16 + 1) - 1e16))", undecided),
            ("sum(i$((1e16 + 1) - 1e16), 1)", undecided),
            ("prod(i$((1e16 + 1) - 1e16), 2) - 1", undecided),
            ("smax(i$((1e16 + 1) - 1e16 + ord(i) > 0), ord(i)$((1e16 + 1) - 1e16))", undecided),
            ("round(0.4, (1e16 + 1) - 1e16)", undecided),
            ("min(inf, (1e16 + 1) - 1e16)", wrong),
            ("5/inf + ((1e16 + 1) - 1e16)", wrong),
            ("(w.range - 1e16)", wrong),
            ("(power(2, (1e16 + 1) - 1e16) - 1)", wrong),
            ("-centropy(1, 1 + ((1e16 + 1) - 1e16))", wrong),
            ("edist((1e16 + 1) - 1e16, 0)", wrong),
            ("(slexp(1, (1e16 + 1) - 1e16/2 - 1e16/2) - 2)", wrong),
        ):
            for solver, _, result in self.solve(
                    f"Set i / a, b /; Variable w; w.lo = -1; w.up = 1e16; Positive Variable x; Equation e; e.. -x =n= {rhs};"):
                self.assertFalse(result.is_optimal or result.has_feasible_solution, (rhs, result.message))
                if solver != "ipopt":  # which may run into its limits
                    self.assertIn(result.model_status, statuses, (rhs, result.message))

    def test_functions_of_constants_that_agree(self):
        for rhs in ("round(2.4) - 2", "round(2.345, 2) - 2.35", "floor(-2.5) + 3", "ceil(3) - 3", "trunc(-2.5) + 2", "frac(2.5) - 0.5",
                    "mod(7, 3) - 1", "sign(-3) + 1", "fact(5) - 120", "errorf(0) - 0.5", "div0(1, 0) - 1e299", "entropy(1)", "cvpower(0, 0)",
                    "signpower(-2, 2) + 4", "ifthen(2 - 1, 0, 5)", "5$(2 - 2)", "(2 + 1 > 3)", "max(1, 2) - 2", "mapval(3)", "card(i) - 2",
                    "sum(i$(ord(i) > card(i) - 1), 1) - 1", "sinh(1) - (exp(1) - exp(-1))/2", "slexp(2) - exp(2)", "sqexp(2) - exp(2)", "min(inf, 0)", "1/inf",
                    "1$(x.up - 1 < inf)", "1$(x.up + 1 = inf) - 1", "x.up$(2 - 2)", "rel_gt(2 + 1, 2) - 1", "bool_or(0, 2 - 1) - 1",
                    "sum(i$(ord(i)*0.5 > 0.75), 1) - 1", "smin(i$(ord(i)*0.5 > 0.75), ord(i)) - 2", "prod(i$(1 + 1), 1) - 1",
                    "ncpvupow(0, 0, 1) + 0.1875", "ncpvusin(3, 0, 2)", "ncpvupow(1, 0)", "cos(5$0) - 1"):
            ctx = run(f"Set i / a, b /; Positive Variable x; Equation e; e.. -x =n= {rhs}; Model m / e.x /; Solve m using MCP;")
            self.assertTrue(outcome(ctx).is_optimal, (rhs, outcome(ctx).message))

    def test_a_solution_between_two_numbers(self):
        """3*x = 1e14 + 1 holds for no float x within 1e-6. Python says that. Rust computes the solution to more digits,
        checks the equation there and returns the number next to it. Equations that contradict each other stay open."""
        for _, x, result in self.solve("Positive Variable x; Equation e; e.. 3*x =n= 1e14 + 1; x.l = 1e13;"):
            if RUST:
                self.assertEqual((result.model_status, x), (ModelStatus.OPTIMAL, float(Fraction(10**14 + 1, 3))), result.message)
                continue
            self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)
            self.assertIn("scale the model", result.message)
        for gap, solver in itertools.product((1, 0.25), (*SOLVERS, None)):
            with self.subTest(gap=gap, solver=solver):
                result = outcome(run(f"Variables x, y; Equations e, f; e.. x + y =n= 1e14 + 1; f.. x + y =n= 1e14 + 1 + {gap}; "
                                     "x.l = 1e13; Model m / e.x, f.y /; Solve m using MCP;", solver))
                self.assertIn(result.model_status, (ModelStatus.INTERMEDIATE_INFEASIBLE, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                                    ModelStatus.LOCALLY_INFEASIBLE, ModelStatus.INFEASIBLE), result.message)

    def test_an_offset_in_the_bounds(self):
        for body, solution in (("x =n= 1e14 + 0.75", 1e14 + 0.75), ("1e9*x =n= 1e9*1e14 + 5e8", 1e14 + 0.5),
                               ("x =n= 1e14 + 1/64", 1e14 + 1 / 64)):
            self.check(f"Variable x; x.lo = 1e14; x.up = 1e14 + 1; Equation e; e.. {body};", solution, math.ulp(1e14))

    def test_certificate(self):
        def failures(body, bounds, *points):
            problem = generate(f"Variables x, y; Equation e; e.. {body}; {bounds} Model m / e.x /; Solve m using MCP;")
            for point in points:
                x = [{"x": point, "y": 1e14}[v.symbol] for v in problem.variables]
                yield point, complementarity_failures(problem, x)

        for body, bounds, solutions, wrong in (
            # outside the bounds, however little, and although |F| or the distance is small
            ("1e10*x =n= -20", "x.lo = 0;", (0,), (-1e-9, -2e-9)),
            ("x =n= 1", "x.up = 0;", (0,), (1e-12,)),
            ("x =n= 1e-8", "x.lo = 0; x.up = 1e-8;", (1e-8,), (0, 5e-9, 0.99e-8, 1.01e-8)),
            ("x =n= -1e-7", "x.lo = 0; x.up = 1e-8;", (0,), (1e-8, 5e-9)),
            ("x =n= 5e-5", "x.lo = 0; x.up = 1e-4;", (5e-5,), (5e-5 + 5e-7, 0, 1e-4)),
            ("x =n= 1e14 + 0.75", "x.lo = 1e14; x.up = 1e14 + 1;", (1e14 + 0.75,), (1e14, 1e14 + 0.5, 1e14 + 1)),
            ("1e9*x =n= 1e9*1e14 + 5e8", "x.lo = 1e14; x.up = 1e14 + 1;", (1e14 + 0.5,), (1e14, 1e14 + 0.25, 1e14 + 1)),
            ("8e9*x =n= 8e9*1001 - 3e-4", "x.lo = 1; x.up = 1001;", (), (1, 1001, 1001 - 1e-6)),  # the root is no number
            ("x + sqr(x) =n= 1e16 + 1e8 + 1", "x.lo = 0;", (), (1e8,)),
            ("x - y =n= 3 - 1e14", "x.lo = 0; y.fx = 1e14;", (3,), (0, 2.99, 3.01)),
            ("1e-16*sqr(x) =n= 4e-16", "x.lo = -5; x.up = 5;", (2, -2), (0, 1, 3)),
        ):
            for point, found in itertools.chain(failures(body, bounds, *solutions), failures(body, bounds, *wrong)):
                with self.subTest(body=body, point=point):
                    self.assertEqual(found == [], point in solutions, found)


class WrittenSlopeTests(unittest.TestCase):
    def test_equilibrium_for_each_symbolic_function(self):
        # Keep this list tied to the evaluator, including calls expanded before AD.
        args = {name: "p" for name, (_, high) in SYMBOLIC_ARGS.items() if high == 1}
        args.update(dict.fromkeys(("power", "rpower", "vcpower", "signpower", "arctan2", "min"), "p,2"))
        args.update(max="p,0", binomial="3,p", ncpvusin="p,1,1", ncpvupow="p,1,1",
                    sllog10="p,1", sqlog10="p,1", slrec="p,1", sqrec="p,1",
                    centropy="p,2", edist="p,2", poly="p,1,2,3", div="p,2", div0="p,2", ifthen="1,p,0")
        self.assertEqual(set(args), set(SYMBOLIC_ARGS) | {"centropy", "edist", "poly", "div", "div0", "ifthen"})
        for name, operands in args.items():
            with self.subTest(name=name):
                # No binary64 p is the exact fraction 3/5. A missing rule would
                # invalidate the only column, even with its linear contribution.
                ctx = run(f"""
                    Positive Variable p; Equation e; p.lo=0.4; p.up=0.9; p.l=0.55;
                    e.. 10*p+{name}({operands}) =e= 6+{name}({operands.replace("p", "0.6")});
                    Model m /e.p/; Solve m using MCP;
                """, "mcp")
                result = outcome(ctx)
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(result.primal[0], 0.6, delta=1e-6)
                if not RUST:  # the slope as the proofs of the Python engine see it
                    self.assertGreater(written_gradient(ctx.solves[-1].problem.equations[0], [0.6])[0], 1)

    def test_variable_that_drops_out_beside_a_fixed_one(self):
        # With holdfixed, w leaves the model where its factor is fixed at 0. The row keeps its other slopes.
        for term, declare in (
            ("- w(i)*u(i)", "u.fx(i) = 0;"),
            ("- w(i)*u(i)", "u.fx(i) = 0.3; w.fx(i) = 2;"),
            ("- sum(j, ord(j)*w(j)*u(j))", "u.fx(i) = 0;"),
            ("+ exp(y(i)/3 - w(i)*u(i))", "u.fx(i) = 0;"),
            ("+ (1.1 + w(i)*u(i))**1.3", "u.fx(i) = 0;"),
            ("- (w(i)*u(i))$(ord(i) > 1)", "u.fx(i) = 0;"),
        ):
            for solver, (kind, pairs) in itertools.product(SOLVERS, (("CNS", "e, f"), ("MCP", "e.x, f.y"))):
                with self.subTest(term=term, declare=declare, solver=solver, kind=kind):
                    solve = run(f"""
                        Set i / 1*5 /; Alias (i, j); Variables x(i), y(i), u(i), w(i); Equations e(i), f(i);
                        x.l(i) = 1; y.l(i) = 1; {declare}
                        e(i).. 2*x(i) =e= sqrt(2)*sqr(y(i)) + 0.7*y(i--1) {term};
                        f(i).. sqr(y(i)) =e= 2 + ord(i)/7;
                        Model m / {pairs} /; m.holdfixed = 1; Solve m using {kind};
                    """, solver).solves[-1]
                    self.assertTrue(solve.result.is_optimal, solve.result.message)
                    level = dict(zip((v.full_name for v in solve.problem.variables), solve.result.primal))
                    self.assertAlmostEqual(level["y(1)"], math.sqrt(2 + 1/7), delta=1e-6)

    def test_dropped_variable_that_cancels(self):
        # With EXR fixed at 1, w drops out of the row. w - w is 0 for any w, also in the check of the slopes.
        for term in ("EXR*w - w", "Y*(w - w)", "sqrt(Y + EXR*w - w) - sqrt(Y)"):
            for solver, (kind, pairs) in itertools.product(SOLVERS, (("CNS", "inc, sv"), ("MCP", "inc.Y, sv.S"))):
                with self.subTest(term=term, solver=solver, kind=kind):
                    solve = run(f"""
                        Variables Y, EXR, w, S; Equations inc, sv; EXR.fx = 1; Y.l = 1; S.l = 1;
                        inc.. sqr(Y) =e= 2; sv.. 0.2*S*Y =e= 0.2*Y + {term};
                        Model m / {pairs} /; m.holdfixed = 1; Solve m using {kind};
                    """, solver).solves[-1]
                    self.assertTrue(solve.result.is_optimal, solve.result.message)
                    level = dict(zip((v.full_name for v in solve.problem.variables), solve.result.primal))
                    self.assertAlmostEqual(level["y"], math.sqrt(2), delta=1e-6)
                    self.assertAlmostEqual(level["s"], 1.0, delta=1e-6)

    def test_undefined_slope_beside_dropped_variables(self):
        # At q = 0 the root has no slope. The dropped w1 to w3 are no columns of the model.
        for solver in SOLVERS:
            with self.subTest(solver=solver):
                result = outcome(run("""
                    Variables x, w1, w2, w3, u; Positive Variable q; Equations a, b; u.fx = 0; x.l = 1;
                    a.. sqrt(2)*sqr(x) + sqrt(q + u*w1 + u*w2 + u*w3) =e= 3; b.. q =e= 0*x;
                    Model m / a.x, b.q /; m.holdfixed = 1; Solve m using MCP;
                """, solver))
                self.assertTrue(result.is_optimal, result.message)

    def test_open_slopes_are_seen_in_the_row(self):
        # At a kink the graph has no single slope. A step shows whether the row follows the variable.
        for body, point, slope in (
            ("3*min(x, 1.7) =e= 3*1.7", 1.7, 3),
            ("3*max(x, 1.7) =e= 3*1.7", 1.7, 3),
            ("5*abs(x) =e= 0", 0.0, None),
            ("min(x, 1.7)*(1e16 + 1 - 1e16 - 1) =e= 0", 1.7, 0),
        ):
            with self.subTest(body=body):
                eq = generate(f"Variable x; Equation e; e.. {body}; Model m / e.x /; Solve m using MCP;").equations[0]
                found = (written_gradient(eq, [point]) or {}).get(0, 0.0)
                seen = eq.eval_residual([point])[1].get(0, 0.0)
                self.assertIn(found, (0.0, seen))
                if slope is not None:
                    self.assertEqual(abs(found), slope if seen else 0.0)
        for row, solver in itertools.product(("3*min(x, 1.7) =e= 3*1.7", "u*y + 0.1 + 0.2 =e= 0.3 + 0*x"), SOLVERS):
            # The second row holds no variable that can move, so rounding of its constants is accepted.
            with self.subTest(row=row, solver=solver):
                solve = run(f"""
                    Variables x, y, u; Equations e, f; x.l = 1.3; y.l = 0.4; u.fx = 0;
                    e.. {row}; f.. sqr(y) + x$({int("0*x" in row)}) =e= 2 + 1/7;
                    Model m / e, f /; Solve m using CNS;
                """, solver).solves[-1]
                if "u*y" in row and solver == "mcp" and not RUST:
                    # The built-in solver of Python still denies this solution, for a residual of 2.8e-17
                    self.assertEqual(solve.result.model_status, 5, solve.result.message)
                else:
                    self.assertEqual(solve.result.model_status, 16, solve.result.message)

    def test_smoothed_minimum_and_idle_factor(self):
        # An unknown derivative must override even a separate linear occurrence of y.
        # At a minimum tie the partial is bounded by [0, 1], so y still contributes 1.
        for term, slope in (("sqrt(y)", 0), ("ncpvusin(y,0)", 1), ("ncpvupow(y,0,0)", 1)):
            problem = generate(f"""
                Positive Variables p,y; Equations a,b;
                a.. p*p+y+{term} =e= 3.3; b.. y =g= p-7;
                Model m /a.p,b.y/; Solve m using MCP;
            """)
            self.assertEqual(written_gradient(problem.equations[0], [1, 0]), {0: 2, 1: slope})
        for solver in SOLVERS:
            for op, root in (("ncpvusin", 1.881735), ("ncpvupow", 1.885404)):
                result = outcome(one(f"{op}(x,2,1)*x =e= 3.3", "x.lo=0.01; x.up=9; x.l=1;", solver))
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(result.primal[0], root, delta=1e-6)
            for term in ("y**0.3*w**0.7", "sqrt(y)", "entropy(y)"):
                result = outcome(run(f"""
                    Positive Variables p,y,w; Equations e1,e2; p.lo=0.01; p.up=9; p.l=1; w.fx=2;
                    e1.. p*p+p*{term} =e= 3.3; e2.. y =g= p-7;
                    Model m /e1.p,e2.y/; Solve m using MCP;
                """, solver))
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(result.primal[0], math.sqrt(3.3), delta=1e-5)
                self.assertAlmostEqual(result.primal[1], 0, delta=1e-6)

    def test_ordinary_functions_and_zero_partials(self):
        for body, pairs, expected in (
            ("""Positive Variable p; Equation e; p.lo=0.01; p.l=1;
                e.. 2*log10(1+p) =e= 1/p;""", "e.p", 1.34848214),
            ("""Positive Variables p,y,w; Equations e1,e2,e3; p.l=1; y.l=1; w.l=1; w.lo=0.001;
                e1.. p*p+y*log(w) =e= 3.3; e2.. y =e= 2; e3.. w =e= 1;""", "e1.p,e2.y,e3.w", math.sqrt(3.3)),
            ("""Positive Variables p,y,w,q; Equations e1,e2,e3,e4;
                p.lo=0.001; w.lo=0.001; q.lo=0.001; p.l=1; y.l=1; w.l=1; q.l=1;
                e1.. p+y*(w**0.5*q**0.5-w) =e= 2.1; e2.. y =e= 3/p; e3.. w =e= 2; e4.. q =e= 2;""",
             "e1.p,e2.y,e3.w,e4.q", 2.1),
        ):
            for kind, solver in itertools.product(("mcp", "cns"), SOLVERS):
                with self.subTest(pairs=pairs, kind=kind, solver=solver):
                    rows = pairs if kind == "mcp" else re.sub(r"\.\w+", "", pairs)
                    result = outcome(run(f"{body} Model m /{rows}/; Solve m using {kind};", solver))
                    self.assertEqual((result.model_status, result.solve_status), (1 if kind == "mcp" else 16, 1),
                                     result.message)
                    self.assertAlmostEqual(result.primal[0], expected, delta=1e-6)

    def test_cancelled_terms_cannot_raise_the_other_variables_allowance(self):
        def model(extra):
            return f"""
                Positive Variables p,y; Equations e1,e2; p.l=0.5; p.up=8; y.l=0.001;
                e1.. 1e-8*(p-1)+(y-0.001)+{extra} =e= 0; e2.. y =e= 0.001;
                Model m /e1.p,e2.y/; Solve m using MCP;
            """

        source = model("(1e16+1-1e16-1)*sqr(p)")
        for variant in (source, model("1e6*exp(p)-1e6*exp(p)"), model("1e6*sqr(p)-1e6*sqr(p)")):
            self.assertTrue(complementarity_failures(generate(variant), [0.5, 0.001]))
        result = outcome(run(source, "mcp"))
        self.assertTrue(result.is_optimal, result.message)
        self.assertAlmostEqual(result.primal[0], 1, delta=1e-6)

    def test_underflowed_slope_earns_no_cns_tolerance(self):
        problem = generate("""
            Positive Variable p; Equation e; p.l=0.5; p.up=8;
            e.. sqr(1e-170*p) =e= sqr(1e-170);
            Model m /e/; Solve m using CNS;
        """)
        self.assertTrue(complementarity_failures(problem, [0.5]))

    def test_partial_enclosures_against_central_differences(self):
        x, y = NLVar(0), NLVar(1)
        unary = "log10 log2 tan arctan arcsin arccos sigmoid sinh cosh errorf gamma loggamma entropy"
        cases = [(NLUnaryOp(op, x), [0.6]) for op in unary.split()]
        cases.extend((NLSmoothUnary(op, x, 0.5), [a])
                     for op in ("sllog10", "sqlog10", "slrec", "sqrec") for a in (0.2, 0.8))
        cases.extend((NLBinOp(op, x, y), [3.2, 1.1]) for op in ("min", "max", "binomial", "**"))
        cases.append((NLBinOp("signpower", x, NLConst(1.5)), [-0.7]))
        cases.extend((NLSmoothMin(op, x, y, 1.0), [a, 1.0])
                     for op in ("ncpvupow", "ncpvusin") for a in (-1.0, 0.6, 2.5))
        h = 1e-5
        for node, point in cases:
            args = [(Decimal(child.value_at(point)),) * 2 for child in node.children()]
            for i in range(len(point)):
                with self.subTest(op=node.op, point=point, i=i):
                    plus, minus = point.copy(), point.copy()
                    plus[i] += h
                    minus[i] -= h
                    diff = (node.value_at(plus) - node.value_at(minus)) / (2 * h)
                    low, high = _Rules(40).partial(node, args, i)
                    self.assertLessEqual(float(low) - 1e-7, diff)
                    self.assertGreaterEqual(float(high) + 1e-7, diff)
                    self.assertLess(float(high - low), 0.2)

    def test_cancellation_does_not_certify_the_start(self):
        for term in (
            "1e-8*(p-1)+(1e16+1-1e16-1)*p",
            "(1e16+1-1e16-1+1e-8)*p-1e-8",
            "1e-8*(p-1)+(sum(i,c(i))-1)*p",
            "1e-8*(p-1)+(a*a+1-a*a-1)*sqr(p)",
            "1e-8*(p-1)+(1e16+1-1e16-1)",
            "1e-7*1e7*p-1",
        ):
            for kind, rows in (("mcp", "e.p"), ("cns", "e")):
                for solver in SOLVERS:
                    with self.subTest(term=term, kind=kind, solver=solver):
                        result = outcome(run(f"""
                            Set i /1*3/; Parameter c(i) /1 1e16, 2 1, 3 -1e16/;
                            Scalar a /1e8/; Positive Variable p; Equation e; p.l=0.5; p.up=2;
                            e.. {term}=e=0; Model m /{rows}/; Solve m using {kind};
                        """, solver))
                        if solver == "ipopt" and not result.is_optimal:
                            self.assertEqual((result.model_status, result.solve_status), (7, 4), result.message)
                        else:
                            self.assertTrue(result.is_optimal, result.message)
                            self.assertAlmostEqual(result.primal[0], 1, delta=1e-6)

    def test_other_price_at_zero_does_not_hide_the_wrong_bound(self):
        for offset, expected in (("5e-7", 1), ("0", 0)):
            result = outcome(run(f"""
                Variable y; Positive Variable x; x.up=1; Equations a,b;
                a.. y=e=0; b.. 1e6*y+1e-8*x-{offset}=e=0;
                Model m/a.y,b.x/; Solve m using mcp;
            """, "mcp"))
            self.assertTrue(result.is_optimal, result.message)
            self.assertAlmostEqual(result.primal[1], expected, delta=1e-6)


class ConstantRowTests(unittest.TestCase):
    """An equation that contains only fixed variables is tested before it leaves the model, or by the solver."""

    GOALS = {"MCP": "", "CNS": "", "LP": "minimizing z", "NLP": "minimizing z", "MIP": "minimizing z"}

    def source(self, kind, body, hold, x="1e14"):
        return (f"Variables x, z; Equations e, g; x.fx = {x}; e.. {body}; g.. z =e= 1; Model m / e, g /;"
                f"m.holdfixed = {hold}; Solve m using {kind} {self.GOALS[kind]};")

    def test_violated_rows(self):
        for kind, (body, x) in itertools.product(self.GOALS, (
            ("x =e= 1e14 + 123", "1e14"), ("x =e= 1e14 + 0.1", "1e14"), ("x =l= 1e14 - 1", "1e14"), ("x =g= 1e14 + 1", "1e14"),
            ("0 =e= x - 1e9 - 1e-4", "1e9"), ("sqr(x) =e= 1e14 + 1", "1e7"), ("x =e= 1.00001", "1"),
            ("x =e= 1e16 + 8", "1e16"), ("x =l= 1e16 - 8", "1e16"), ("x =g= 1e16 + 8", "1e16"),
            ("x =e= 1e16 + 1", "1e16"), ("x - 1e16 =e= 1", "1e16"), ("x - 1 =e= 1e16", "1e16"), ("3*x =e= 1e14", "1e14/3"),
        )):
            if kind == "LP" and "sqr" in body:
                continue
            with self.subTest(kind=kind, body=body), self.assertRaisesRegex(EvaluationError, "only fixed variables or terms that cancel and is infeasible"):
                run(self.source(kind, body, 1, x))

    def test_without_holdfixed(self):
        rows = [(kind, body, x) for kind in ("LP", "NLP", "MIP") for body, x in (
            ("x =e= 1e14 + 123", "1e14"), ("x =l= 1e14 - 1", "1e14"), ("x =e= 1e16 + 8", "1e16"), ("x =l= 1e16 - 8", "1e16"),
            ("x =g= 1e16 + 8", "1e16"), ("x =e= 1e16 + 1", "1e16"), ("x - 1e16 =e= 1", "1e16"))]
        for kind, body, x in (*rows, ("NLP", "sqr(x) =e= 1e14 + 1", "1e7"), ("NLP", "sqr(x) =l= 1e16 - 1", "1e8")):
            with self.subTest(kind=kind, body=body):
                result = outcome(run(self.source(kind, body, 0, x)))
                self.assertEqual(result.model_status, ModelStatus.INFEASIBLE, (kind, body, result.message))
                self.assertIn("only fixed variables", result.message)
        for kind in ("MCP", "CNS"):
            with self.assertRaisesRegex(ModelError, "not square"):
                run(self.source(kind, "x =e= 1e14 + 123", 0))

    def test_rows_that_cannot_be_checked(self):
        for hold, kind in itertools.product((0, 1), ("NLP", "DNLP")):
            for body, status in (
                ("1e10*sin(x) =e= 1e10*sin(1)", ModelStatus.INTERMEDIATE_NONOPTIMAL),
                ("x =e= 1 + round((1e16 + 1) - 1e16)", ModelStatus.INTERMEDIATE_NONOPTIMAL),
                ("x - 1 =l= -(1 + 1e-200 - 1)/1e-200", ModelStatus.INTERMEDIATE_NONOPTIMAL),
                ("sin(x) =e= sin(1)", ModelStatus.LOCALLY_OPTIMAL),
                ("1e10*sin(x) =l= 1e10*sin(1) + 1", ModelStatus.LOCALLY_OPTIMAL),
            ):
                with self.subTest(hold=hold, kind=kind, body=body):
                    ctx = run(self.source("NLP", body, hold, "1").replace("using NLP", f"using {kind}"))
                    self.assertEqual(outcome(ctx).model_status, status, outcome(ctx).message)
                    self.assertEqual(ctx.vars["z"].level[()], 1.0)  # the point is kept
        self.assertEqual(outcome(run(self.source("NLP", "1e10*sin(x) =e= 1e10*sin(1) + 1", 0, "1"))).model_status, ModelStatus.INFEASIBLE)
        with self.assertRaisesRegex(EvaluationError, "infeasible by"):
            run(self.source("NLP", "1e10*sin(x) =e= 1e10*sin(1) + 1", 1, "1"))
        for kind in ("LP", "NLP", "MIP"):  # the solver, which sees x =e= 1 and x =g= 2 with floats, must not decide it either
            result = outcome(run(self.source(kind, "x =g= 2 - round((1e16 + 1) - 1e16)", 0, "1")))
            self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_INFEASIBLE, result.message)  # x = 1 is too small
            self.assertTrue(outcome(run(self.source(kind, "x =g= 2 - ((1e16 + 1) - 1e16)", 0, "1"))).is_optimal)
            self.assertTrue(outcome(run(self.source(kind, "x =e= 1", 0, "1"))).is_optimal)
        # floats cannot evaluate the derivative, which must neither stop the program nor make the model infeasible
        self.assertNotIn(outcome(run(self.source("NLP", "sqrt(x) =e= 0", 0, "0"))).model_status, (
            ModelStatus.INFEASIBLE, ModelStatus.LOCALLY_INFEASIBLE))
        for kind in ("LP", "MIP"):
            result = outcome(run(self.source(kind, "x =e= 1 + floor((1e16 + 1) - 1e16)", 0, "1")))
            self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)

    def test_variables_that_cancel(self):
        one = "((1e16 + 1) - 1e16)"  # 0 with floats
        undecided, wrong, solved = (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.INTERMEDIATE_INFEASIBLE), (ModelStatus.INFEASIBLE,), None
        for bounds, body, status in (
            ("x.lo = 2; y.up = -2;", f"{one}*(x - y) =e= 0", wrong),
            ("x.lo = 2; y.up = -2;", f"{one}*(x - y) =l= 3", wrong),
            ("x.lo = 2; y.up = -2;", f"{one}*(x - y) =g= 4", solved),
            ("", f"{one}*(x - y) =e= 0", undecided),
            ("x.lo = 0; y.lo = 0; x.up = 1; y.up = 1;", f"{one}*(x - y) =e= 0", undecided),
            ("x.lo = 1; x.up = 2;", f"{one}*x - {one}*x + {one}*y =e= 0", undecided),
            ("", "x + 1 =e= x + 1", solved),
            ("", "0.1*x + y - 0.1*x =e= y", solved),
            ("x.lo = 0; x.up = 1;", f"1e-9*{one}*x =e= 0", solved),
        ):
            for kind, hold, other in itertools.product(("LP", "NLP", "MIP"), (0, 1), ("", "k.. x + y =l= 100;")):
                source = (f"Variables x, y, z; {bounds} Equations e, g{', k' if other else ''}; e.. {body}; {other} g.. z =e= 1;"
                          f"Model m / all /; m.holdfixed = {hold}; Solve m using {kind} minimizing z;")
                with self.subTest(source=source):
                    if hold and status == wrong:
                        with self.assertRaisesRegex(EvaluationError, "infeasible by"):
                            run(source)
                        continue
                    result = outcome(run(source))
                    if status is solved:
                        self.assertTrue(result.is_optimal, result.message)
                    else:
                        self.assertIn(result.model_status, status, result.message)

    def test_smoothing_parameters(self):
        for name, value in (("ncpvupow", -0.1875), ("ncpvusin", -0.5 + 1/math.pi)):
            call = f"{name}(0, 0, (1e16 + 1) - 1e16)"  # 0 with floats
            for hold in (0, 1):
                for kind, (level, right) in itertools.product(("LP", "NLP", "MIP"), ((0, False), (value, True))):
                    source = self.source(kind, f"x =e= {call}", hold, repr(level))
                    with self.subTest(source=source):
                        if hold and not right:
                            with self.assertRaisesRegex(EvaluationError, "infeasible by"):
                                run(source)
                        else:
                            result = outcome(run(source))
                            self.assertEqual((result.is_optimal, result.model_status == ModelStatus.INFEASIBLE), (right, not right))
                for solver in SOLVERS:
                    ctx = run(f"option reslim = 2; Variable x; Equation e; e.. x =n= {call}; Model m / e.x /; m.holdfixed = {hold};"
                              "Solve m using MCP;", solver)
                    if solver == "mcp" or outcome(ctx).is_optimal:
                        self.assertTrue(outcome(ctx).is_optimal, outcome(ctx).message)
                        self.assertAlmostEqual(ctx.vars["x"].level[()], value, delta=1e-6)

    def test_rows_that_hold_up_to_rounding(self):
        for body, x in (("x =e= 1e14", "1e14"), ("x =e= 1e16", "1e16"), ("x =l= 1e16", "1e16"), ("x - 1e16 =g= 0", "1e16"),
                        ("3*x =e= 1e8", "1e8/3"), ("x =e= 0.3", "0.1*3"), ("x*x =e= 2", "sqrt(2)"),
                        ("x + 1 =e= min(inf, 4)", "3"), ("x =e= sin(1)", "sin(1)"), ("x + z - z =e= 1", "1")):
            for hold in (0, 1):
                self.assertTrue(outcome(run(self.source("NLP", body, hold, x))).is_optimal, body)
            if "z" not in body:
                self.assertTrue(outcome(run(self.source("MCP", body, 1, x))).is_optimal, body)


class RoutingTests(unittest.TestCase):
    SOURCE = "option mcp = {}; Positive Variable x; Equation e; e.. x*x =g= 4; x.l = 1; Model m / e.x /; Solve m using MCP;"

    def test_proprietary_solvers_are_replaced(self):
        for name in ("path", "miles", "nlpec"):
            with self.subTest(name), self.assertLogs("opengams", "WARNING") as logs:
                result = outcome(run(self.SOURCE.format(name)))
            self.assertEqual((result.solver_name, result.is_optimal), ("mcp", True))
            self.assertIn(f"Requested solver '{name}' is not available; using 'mcp' instead", logs.output[0])
            self.assertIn("using 'mcp' instead", result.message)

    def test_named_solvers(self):
        for name in SOLVERS:
            self.assertEqual(outcome(run(self.SOURCE.format(name))).solver_name, name)
        with self.assertRaisesRegex(SolverError, "does not support MCP"):
            run(self.SOURCE.format("simplex"))
        with self.assertRaisesRegex(SolverError, "Unknown solver"):
            run(self.SOURCE.format("nosuch"))

    def test_automatic_choice(self):
        class Fake(SolverBackend):
            is_builtin = False
            supported_types = (ProblemType.MCP,)

            def __init__(self, name, status):
                self.name, self.status, self.calls = name, status, 0
                self.solve_status = SolveStatus.NORMAL_COMPLETION

            def solve(self, problem):
                self.calls += 1
                self.reslim = problem.options.get("reslim")
                x = [2.0 if self.status == ModelStatus.OPTIMAL else 0.0] * problem.num_vars
                return SolveResult(self.name, self.solve_status, self.status, primal=x)

        def problem(n):
            return OptimizationProblem(
                "m", ProblemType.MCP, ObjSense.MIN, "", -1, [VariableIR(k, "x", (str(k),), lower=0.0) for k in range(n)],
                [EquationIR(k, "e", (str(k),), EqSense.GE, {k: 1.0}, 2.0, pair_col=k) for k in range(n)])

        for builtin, n, calls, chosen in (
            (ModelStatus.OPTIMAL, 2, (1, 0), "mcp"),
            (ModelStatus.LOCALLY_INFEASIBLE, 2, (1, 1), "ipopt"),
            (ModelStatus.OPTIMAL, LARGE_MCP + 1, (0, 1), "ipopt"),
        ):
            registry = SolverRegistry()
            first, second = Fake("mcp", builtin), Fake("ipopt", ModelStatus.OPTIMAL)
            registry.register(first)
            registry.register(second)
            result = registry.solve(problem(n))
            self.assertEqual(((first.calls, second.calls), result.solver_name, result.is_optimal), (calls, chosen, True))

        # A solver that gets lost leaves half of the time to the next one
        registry = SolverRegistry()
        first, second = Fake("mcp", ModelStatus.INTERMEDIATE_INFEASIBLE), Fake("ipopt", ModelStatus.OPTIMAL)
        first.solve_status = SolveStatus.RESOURCE_INTERRUPT
        registry.register(first)
        registry.register(second)
        limited = problem(2)
        limited.options["reslim"] = 10.0
        self.assertEqual(registry.solve(limited).solver_name, "ipopt")
        self.assertEqual(first.reslim, 5.0)
        self.assertGreater(second.reslim, 5.0)

    @unittest.skipUnless(HAS_IPOPT, "IPOPT not installed")
    def test_large_model_uses_ipopt(self):
        result = outcome(run(ECONOMY.format(n=400, density=0.01)))
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.OPTIMAL), result.message)
        self.assertGreater(len(result.primal), 1000)


class PythonAPITests(unittest.TestCase):
    def test_transport(self):
        c = Container()
        i, j = Set(c, "i", ["s1", "s2"]), Set(c, "j", ["n", "c", "t"])
        a, b = {"s1": 350, "s2": 600}, {"n": 325, "c": 300, "t": 275}
        cost = {("s1", "n"): 0.225, ("s1", "c"): 0.153, ("s1", "t"): 0.162, ("s2", "n"): 0.225, ("s2", "c"): 0.162, ("s2", "t"): 0.126}
        x = Variable(c, "x", "positive", [i, j])
        w, p = Variable(c, "w", "positive", [i]), Variable(c, "p", "positive", [j])
        profit, supply, demand = Equation(c, "profit", [i, j]), Equation(c, "supply", [i]), Equation(c, "demand", [j])
        for s, d in cost:
            profit[s, d] = w[s] + cost[s, d] >= p[d]
        for s in i:
            supply[s] = -Sum(x[s, d] for d in j) >= -a[s]
        for d in j:
            demand[d] = Sum(x[s, d] for s in i) >= b[d]
        model = Model(c, "t", problem="MCP", matches={profit: x, supply: w, demand: p})
        result = model.solve()
        self.assertEqual((result.model_status, result.objective_value), (ModelStatus.OPTIMAL, None))
        self.assertAlmostEqual(sum(cost[key] * x.l[key] for key in cost), 153.675, places=6)
        self.assertAlmostEqual(demand.m["n",], p.l["n",])
        again = run(model.to_gams())  # the exported model has the same matches
        self.assertEqual(outcome(again).model_status, ModelStatus.OPTIMAL)
        self.assertEqual([eq.pair_col for eq in again.solves[0].problem.equations],
                         [eq.pair_col for eq in model.last_problem.equations])

    def test_errors_and_variable_lists(self):
        c = Container()
        i = Set(c, "i", ["a"])
        x, y, z = Variable(c, "x"), Variable(c, "y"), Variable(c, "z", domain=[i])
        e = Equation(c, "e")
        e.define(x + y == 3)
        with self.assertRaisesRegex(ModelError, "MCP model 'm' cannot have an objective"):
            Model(c, "m", problem="MCP", objective=x).build_ir()
        with self.assertRaisesRegex(ModelError, "not square"):
            Model(c, "m", problem="MCP").build_ir()
        with self.assertRaisesRegex(ModelError, "dimensions"):
            Model(c, "m", problem="MCP", matches={e: z})
        x.fix((), 1.0)
        self.assertTrue(Model(c, "m", problem="MCP", matches={e: (x, y)}).solve().is_optimal)
        self.assertAlmostEqual(y.l[()], 2.0)


    def test_constants_are_not_lost(self):
        for level, bound, solved in ((1e16, 0.0, False), (1e16, -5.0, True)):
            c = Container()
            x, y = Variable(c, "x"), Variable(c, "y")
            e = Equation(c, "e")
            y.fix((), level)
            x.set_lower((), bound)
            e.define(y - x - 1e16 >= 1)  # x = -1
            result = Model(c, "m", problem="MCP", matches={e: x}).solve()
            self.assertEqual(result.is_optimal, solved, result.message)
        self.assertEqual(x.l[()], -1.0)
        for problem in ("LP", "NLP", "MIP"):
            c = Container()
            x, z = Variable(c, "x"), Variable(c, "z")
            x.fix((), 1e16)
            Equation(c, "e").define(x - 1e16 == 1)
            Equation(c, "g").define(z + x - x == 1)
            result = Model(c, "m", problem=problem, objective=z).solve()
            self.assertEqual(result.model_status, ModelStatus.INFEASIBLE)

    def test_variables_that_cancel(self):
        for problem, (low, up, status) in itertools.product(("LP", "NLP", "MIP"), (
            (2.0, -2.0, ModelStatus.INFEASIBLE), (-INF, INF, ModelStatus.INTERMEDIATE_NONOPTIMAL))):
            c = Container()
            x, y, z = Variable(c, "x"), Variable(c, "y"), Variable(c, "z")
            x.set_lower((), low)
            y.set_upper((), up)
            Equation(c, "e").define((1e16 * x + x) - 1e16 * x - ((1e16 * y + y) - 1e16 * y) == 0)  # x = y
            Equation(c, "g").define(z == 1)
            Equation(c, "h").define(0.1 * x + 1 - 0.1 * x == 1)
            self.assertEqual(Model(c, "m", problem=problem, objective=z).solve().model_status, status)
            self.assertTrue(Model(c, "n", [c.equations["g"], c.equations["h"]], problem, objective=z).solve().is_optimal)


class PreciseValueTests(unittest.TestCase):
    def test_operations_agree_with_floats(self):
        rng = random.Random(2)
        for op in ("+", "-", "*", "/", "**", "min", "max", "ncpvupow", "ncpvusin"):
            for _ in range(20):
                a, b = rng.uniform(0.1, 3), rng.uniform(-3, 3)
                node = (NLSmoothMin(op, NLVar(0), NLVar(1), 0.5) if op.startswith("ncp") else NLBinOp(op, NLVar(0), NLVar(1)))
                self.assertAlmostEqual(precise_value(node, [a, b]), node.eval_and_grad([a, b])[0], places=12, msg=op)
        for op in ("+", "-", "sqr", "abs", "sqrt", "exp", "log", "log10", "log2", "sigmoid", "sin", "cos", "tan", "arctan", "arcsin", "arccos"):
            node = NLUnaryOp(op, NLVar(0))
            self.assertAlmostEqual(precise_value(node, [0.7]), node.eval_and_grad([0.7])[0], places=14, msg=op)
        for a, b in ((-2.0, 3.0), (-2.0, -1.0), (0.0, 2.0), (5.0, 0.0)):
            node = NLBinOp("**", NLVar(0), NLConst(b))
            self.assertEqual(precise_value(node, [a]), node._forward([a], {id(node.left): a, id(node.right): b}))

    def test_cancellation(self):
        def total(*values):
            node = NLConst(values[0])
            for value in values[1:]:
                node = NLBinOp("+", node, NLConst(value))
            return node

        self.assertEqual(precise_value(total(1e16, 1.0, -1e16), ()), 1.0)
        self.assertEqual(precise_value(total(1e90, 1e-7, -1e90), ()), 1e-7)
        self.assertIsNone(precise_value(total(1e300, 1e-7, -1e300), ()))  # needs more than 128 digits
        self.assertEqual(precise_value(NLBinOp("/", total(1.0, 1e-100, -1.0), NLConst(1e-100)), ()), 1.0)
        self.assertEqual(precise_value(NLBinOp("*", NLConst(1e100), total(1e90, 1.0, -1e90)), ()), 1e100)
        # sin is only known as a float
        self.assertIsNone(precise_value(NLBinOp("*", NLConst(1e10), NLUnaryOp("sin", NLConst(1.0))), ()))
        self.assertIsNone(precise_value(NLUnaryOp("log", NLConst(-1.0)), ()))
        self.assertEqual(precise_interval(NLUnaryOp("log", NLConst(-1.0)), ()), (-INF, INF))

    def test_variables_that_the_model_does_not_have(self):
        x, y = NLAbsent(-1, 2.0, INF), NLAbsent(-2, -INF, -2.0)
        lost = NLBinOp("-", NLBinOp("+", NLConst(1e16), NLConst(1.0)), NLConst(1e16))  # 1, but 0 with floats
        self.assertEqual(precise_interval(NLBinOp("*", lost, NLBinOp("-", x, y)), ()), (4.0, INF))
        self.assertEqual(precise_interval(NLBinOp("-", x, x), ()), (0.0, 0.0))
        self.assertEqual(precise_interval(NLBinOp("-", NLBinOp("*", NLConst(0.1), x), NLBinOp("*", x, NLConst(0.1))), ()), (0.0, 0.0))
        self.assertEqual(precise_interval(NLBinOp("*", NLConst(0.0), NLUnaryOp("abs", y)), ()), (0.0, 0.0))
        self.assertEqual(precise_interval(NLBinOp("/", NLUnaryOp("-", x), NLConst(-4.0)), ()), (0.5, INF))
        self.assertEqual(precise_interval(NLBinOp("max", x, y), ()), (2.0, INF))
        self.assertEqual(precise_interval(NLBinOp("*", x, y), ()), (-INF, -4.0))
        self.assertEqual(precise_interval(NLVar(0), [(1.0, 3.0)]), (1.0, 3.0))
        offset = NLBinOp("-", NLConst(25.0), NLConst(1e18))  # which is no float
        self.assertEqual(precise_value(NLBinOp("+", offset, NLBinOp("-", x, x)), ()), 25 - 1e18)
        self.assertIsNone(precise_value(NLBinOp("+", offset, x), ()))

    def test_ranges_contain_the_values_inside_them(self):
        rng = random.Random(4)
        rules = [_Rules(digits) for digits in PRECISIONS]
        one = ("exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "sin", "cos", "tan", "arcsin", "arccos", "arctan", "sinh", "cosh",
               "tanh", "sigmoid", "errorf", "entropy", "slexp", "sqexp", "floor", "ceil", "sign")
        two = ("**", "min", "max", "/", "*", "signpower", "cvpower", "ncpvupow", "ncpvusin")
        binary = {"**": lambda a, b: a**b, "/": lambda a, b: a / b, "*": lambda a, b: a * b}
        decided = set()
        for name in (*one, *two) * 60:
            low = [rng.choice((rng.uniform(-3, 3), rng.uniform(0, 1), 0.0, 200 * rng.uniform(-1, 1))) for _ in range(2)]
            high = [v + rng.choice((0.0, 1e-9, 0.5, 4.0)) for v in low]
            box = [(Decimal(a), Decimal(b)) for a, b in zip(low, high)]
            f = binary.get(name) or FUNCTIONS[name][0]
            try:
                if name.startswith("ncp"):
                    found, f = rng.choice(rules).smooth_min(name, *box, (Decimal(0.25), Decimal(0.75))), lambda r, s, f=f: f(r, s, 0.5)
                elif name in two[:5]:
                    found = rng.choice(rules).binary(name, *box)
                else:
                    found = rng.choice(rules).function(name, box[: 1 if name in one else 2])
            except (_Undecided, ArithmeticError):
                continue
            decided.add(name)
            for _ in range(3):
                point = [rng.choice((a, b, min(b, rng.uniform(a, b)))) for a, b in zip(low, high)][: 1 if name in one else 2]
                try:
                    value = f(*point)
                except (EvaluationError, ArithmeticError, ValueError):
                    continue
                slack = 1e-11 * max(1.0, abs(value))
                self.assertTrue(float(found[0]) - slack <= value <= float(found[1]) + slack, (name, point, value, found))
        self.assertEqual(decided, {*one, *two})

    def test_huge_exponents_take_no_time(self):
        started = time.perf_counter()
        for node in (NLUnaryOp("exp", NLConst(1e6)), NLUnaryOp("exp", NLConst(1e300)), NLBinOp("**", NLConst(10.0), NLConst(1e9)),
                     NLBinOp("**", NLConst(1.5), NLConst(1e200)), NLBinOp("**", NLConst(-3.0), NLConst(999999999.0)),
                     NLUnaryOp("sigmoid", NLUnaryOp("exp", NLConst(1e6)))):
            self.assertIsNone(precise_value(node, ()))
        for node in (NLUnaryOp("exp", NLConst(-1e300)), NLBinOp("**", NLConst(0.5), NLConst(1e9)), NLBinOp("**", NLConst(2.0), NLConst(-1e9 + 1))):
            self.assertAlmostEqual(precise_value(node, ()), 0.0)
        self.assertLess(time.perf_counter() - started, 0.1)
        started = time.perf_counter()
        ctx = run("Positive Variable x; Equation e; e.. x =n= 1e-150*1e-150*exp(x*1e6); x.l = 1; x.up = 1; Model m / e.x /; Solve m using MCP;")
        self.assertFalse(ctx.vars["x"].level[()] == 1.0 and outcome(ctx).is_optimal)
        self.assertLess(time.perf_counter() - started, 1.0)


class LinearAlgebraTests(unittest.TestCase):
    def test_random_sparse_systems(self):
        rng = random.Random(1)
        for n in (1, 2, 10, 60):
            rows = [{j: rng.uniform(-1, 1) for j in {i, *rng.sample(range(n), min(n, 3))}} for i in range(n)]
            x = [rng.uniform(-5, 5) for _ in range(n)]
            found = solve_sparse(rows, [sum(a * x[j] for j, a in row.items()) for row in rows])
            self.assertLess(math.dist(found, x), 1e-8 * n)
        self.assertIsNone(solve_sparse([{0: 1.0, 1: 2.0}, {0: 2.0, 1: 4.0}], [1.0, 2.0]))
        self.assertIsNone(solve_sparse([{0: 1.0}, {}], [1.0, 2.0]))


# The way MANAGE-WB builds cge_%modelVariant%: a list of matches, whose copies change the closure
VARIANTS = """
Set a / a1, a2 /; Variables x(a), gdp, shift, einn, front; Positive Variable rrat(a);
Equations e_x(a), e_gdp, e_rrat(a), e_einn;
e_x(a)..    x(a) =e= shift*rrat(a);
e_gdp..     gdp =e= sum(a, x(a));
e_rrat(a).. rrat(a) =l= ord(a)/1.5;
e_einn..    einn + front =e= gdp;
rrat.up(a) = 1; front.fx = 1; shift.l = 1; x.l(a) = 1;
Model cge_ / e_x.x
             e_gdp.gdp,
             e_einn:(einn | front)
             e_rrat.rrat /;
$setglobal modelVariant BG
Model cge_%modelVariant%
/    cge_
     -e_gdp
     +e_gdp.shift /;
Model cge_free / cge_ -e_x +e_x /;
"""


class ManageModelTests(unittest.TestCase):
    def test_variants(self):
        ctx = run(VARIANTS + """
        cge_.holdfixed = 1; shift.fx = 3; Solve cge_ using mcp; Scalars gdp0, square; gdp0 = gdp.l; square = cge_.numequ - cge_.numvar;
        shift.lo = -inf; shift.up = inf; gdp.fx = 10;
        cge_%modelVariant%.holdfixed = 1; Solve cge_%modelVariant% using mcp;""")
        self.assertEqual([s.result.model_status for s in ctx.solves], [ModelStatus.OPTIMAL] * 2)
        self.assertAlmostEqual(ctx.params["gdp0"].get(()), 5.0)  # 3 * (min(1, 2/3) + min(1, 4/3))
        self.assertEqual(ctx.params["square"].get(()), 0.0)
        self.assertAlmostEqual(ctx.vars["shift"].level[()], 6.0)
        self.assertEqual(ctx.models["cge_bg"].pairs["e_gdp"], Match(("shift",)))
        self.assertNotIn("e_x", ctx.models["cge_free"].pairs)

    @unittest.skipUnless(MANAGE, "OPENGAMS_MANAGE_WB_DIR is not set")
    def test_model_lists_of_manage(self):
        """The real lists, with their symbols declared as scalars."""
        inc = Path(MANAGE) / "inc"
        text = (inc / "model_def.inc").read_text(encoding="latin-1")
        listed = re.findall(r"^\s*(e_\w+)\s*(?:\.\s*(\w+)|:\s*\((.*?)\))?", text, re.M | re.I)
        self.assertGreater(len(listed), 200)
        variables = {name.strip().lower() for _, one, many in listed for name in (one or many).split("|") if name.strip()}
        equations = {eq.lower() for eq, _, _ in listed}
        variables |= {"rrat", "chixfacl", "labprod"}
        equations |= {"e_rrat", "e_rgdpmp", "e_xfmsup", "e_pk", "e_emighg", "e_rshrgdpgov"}
        head = f"Variables {','.join(sorted(variables))}; Equations {','.join(sorted(equations))};\n"
        for settings in ("$setglobal task Baseline", "$setglobal task Simulation\n$setglobal endotech on"):
            source = f"{settings}\n{head}Model cge_ /\n$include 'inc/model_def.inc'\n e_rrat.rrat /;\n"
            for shock in ("BalGrowth", "redGhg", "fixSectSpecFac"):
                lists = re.findall(r"^\s*(model cge_.*?/;|model cge_.*?/\s*;)", (inc / "shockFiles" / f"{shock}.inc").read_text(
                    encoding="latin-1"), re.M | re.I | re.S)
                self.assertEqual(len(lists), 1, shock)
                source += lists[0].replace("%modelVariant%", shock) + "\n"
            ctx = GAMSRuntime(base_dir=MANAGE).run_source(source)
            base = ctx.models["cge_"]
            self.assertEqual(base.pairs["e_rrat"], Match(("rrat",)))
            self.assertGreater(len(base.pairs), 200)
            for shock, changed in (("balgrowth", {"e_rgdpmp"}), ("redghg", {"e_emighg"})):
                model = ctx.models[f"cge_{shock}"]
                self.assertEqual(set(base.pairs) - set(model.pairs) - {"e_rshrgdpgov"}, changed & set(base.pairs), shock)
        self.assertEqual(base.pairs["e_einn"], Match(("einn", "frontbgp")))


if __name__ == "__main__":
    unittest.main()
