"""Language coverage found by the corpus sweep (docs/CORPUS_SWEEP.md), and economic models built on it.

All models are written from textbook formulas for this file. Their results are compared with closed-form
solutions or with a second formulation of the same problem, never with recorded numbers.
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import random
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from opengams import _backend
from opengams.errors import EvaluationError, LexError, NotSupportedError, OpenGAMSError, ParseError
from opengams.gdx.model import is_eps
from opengams.ir import (
    EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveResult, SolveStatus, VariableIR,
    exact_residual, misjudged_rows,
)
from opengams.lang.ad import NLBinOp, NLConst, NLFunction, NLUnaryOp, NLVar
from opengams.lang.arith import FUNCTIONS
from opengams.lang.precise import _amplified, affine_intervals, loses_constants, precise_interval, precise_value
from opengams.lang.preprocessor import preprocess_gams
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.base import SolverBackend
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import SolverRegistry

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
HAS_IPOPT = IPOPTSolver().is_available()
NLP_SOLVERS = ("auglag", "ipopt") if HAS_IPOPT else ("auglag",)
SQUARE_SOLVERS = ("mcp", "ipopt") if HAS_IPOPT else ("mcp",)
UNDECIDED = (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.INTERMEDIATE_INFEASIBLE)
RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here
GOOD = (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTEGER_SOLUTION, ModelStatus.SOLVED)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def run_source(self, source, solver=None, **files):
        for name, content in files.items():
            data = content if isinstance(content, bytes) else content.encode()
            (self.dir / name.replace("__", ".")).write_bytes(data)
        runtime = GAMSRuntime(base_dir=str(self.dir), forced_solver=solver)
        return runtime.run_source(source)

    def solved(self, source, solver=None, **files):
        """Run, and require that every solve found a solution."""
        ctx = self.run_source(source, solver, **files)
        self.assertTrue(ctx.solves)
        for solve in ctx.solves:
            self.assertIn(solve.result.model_status, GOOD, f"{solve.result.solver_name}: {solve.result.message}")
        return ctx

    def values(self, source, name, **files):
        """Records of a parameter; EPS as the text "eps"."""
        found = self.run_source(source, **files).params[name].values
        return {".".join(key): "eps" if is_eps(value) else value for key, value in found.items()}

    def elements(self, source, name="s"):
        return [".".join(key) for key in self.run_source(source).sets[name].elements]

    def rejects(self, message, source, error=OpenGAMSError, **files):
        with self.assertRaisesRegex(error, message):
            self.run_source(source, **files)


def level(ctx, name, *key):
    return ctx.vars[name].level[tuple(key)]


# ---------------------------------------------------------------------------
# Model lists, symbol references and solver options
# ---------------------------------------------------------------------------


class ModelAllTests(Case):
    HEAD = "Positive Variable y; Variable z; Equations o; o.. z =e= y; "
    LATE = "Equation late; late.. y =g= 9; "
    SOLVE = "Solve m using lp minimizing z;"

    def test_equations_declared_later_are_left_out(self):
        for text, expected in (
            ("Model m /all/; " + self.LATE, 0.0),
            (self.LATE + "Model m /all/; ", 9.0),
            ("Equation late; Model m /all/; late.. y =g= 9; ", 9.0),  # what counts is the declaration
            ("Model m / all, late /; " + self.LATE, 9.0),
            ("Model m; " + self.LATE + "Model m /all/; ", 9.0),
            (self.LATE + "Model m / all - late /; ", 0.0),
            (self.LATE + "Model b /all/, m / b - late /; ", 0.0),
            (self.LATE + "Model b / all - late /, m / b + all /; ", 9.0),  # brings back what was removed
            ("Model b /all/; " + self.LATE + "Model m / b /; ", 0.0),
            ("Model m /all/;\n" + self.LATE + "\n$onMultiR\nModel m /all/;\n", 9.0),
        ):
            with self.subTest(text):
                self.assertAlmostEqual(level(self.solved(self.HEAD + text + self.SOLVE), "z"), expected)

    def test_order_and_undefined_equations(self):
        ctx = self.solved(
            "Variables x, z; Equations a, b, c; c.. x =g= 1; b.. x =g= 2; a.. z =e= x; "
            "Model m / b, all /; Solve m using lp min z;")
        self.assertEqual(ctx.models["m"].equations, ["a", "b", "c"])
        self.assertEqual([eq.symbol for eq in ctx.solves[0].problem.equations], ["a", "b", "c"])
        for model in ("a, never", "all"):  # GAMS error 71: https://www.gams.com/latest/docs/UG_FixingErrors.html
            self.rejects("never defined", "Variable z; Equations a, never; a.. z =e= 1; "
                                          f"Model m / {model} /; Solve m using lp min z;")

    def test_a_failed_declaration_keeps_the_model(self):
        runtime = GAMSRuntime(base_dir=str(self.dir))
        with self.assertRaisesRegex(OpenGAMSError, "already defined"):
            runtime.run_source(self.HEAD + "Model m /all/; " + self.LATE + "Model n / o /, m / late /;")
        self.assertEqual(runtime.ctx.models["m"].equations, ["o"])
        self.assertNotIn("n", runtime.ctx.models)


# ---------------------------------------------------------------------------
# Data statements
# ---------------------------------------------------------------------------


class DelimitedDataTests(Case):
    SETS = "Set i / a, b, c /, j / x, y /, t / 2000, 2001 /;\n"

    def table(self, domain, *lines):
        body = "\n".join(lines)
        return self.values(f"{self.SETS}Table p({domain}) 'text, with a comma'\n$onDelim\n{body}\n$offDelim\n;", "p")

    def test_tables(self):
        self.assertEqual(self.table("i,j", ",x,y,", "a,1,2,", "", 'b,,"3.5"', "c,-inf,eps"),
                         {"a.x": 1.0, "a.y": 2.0, "b.y": 3.5, "c.x": -math.inf, "c.y": "eps"})
        three = {"a.x.2000": 1.0, "b.y.2001": 4.0}
        for lines in ((",,2000,2001", "a,x,1,", "b,y,,4"),  # one cell per label, or labels joined by a dot
                      ("i,j,2000,2001", "a,x,1,", "b,y,,4"),
                      ("dummy,2000,2001", "a.x,1,0", "b.y,,4"),
                      (",x.2000,y.2001", "a,1,", "b,,4"),
                      ("\t2000\t2001", "a.x\t1", "b.y\t\t4")):
            with self.subTest(lines):
                self.assertEqual(self.table("i,j,t", *lines), three)
        self.assertEqual(self.table("*,*", ",v1.0", "a (b),7"), {"a (b).v1.0": 7.0})

    def test_wrong_tables(self):
        for lines, message in (((",x", "a,1,2"), "no column label"), ((",x,,y", "a,1,5"), "no column label"),
                               ((",x", "a.b.c,1"), "Domain violation"), ((",x", "a,1 2"), "Invalid numeric"),
                               ((",x,x", "a,1,2"), "two values"), ((",x", "a,1", "a,2"), "two values"),
                               ((",x", '"a,1'), "Invalid comma delimited"), ((",x", "zz,1"), "Domain violation")):
            with self.subTest(lines), self.assertRaisesRegex(OpenGAMSError, message):
                self.table("i,j", *lines)
        self.rejects("as a whole", self.SETS + "Table p(i,j)\n   x\na  1\n$onDelim\nb,2\n$offDelim\n;")

    def test_lists(self):
        source = self.SETS + """
            Parameter p(i,j) /
            $onDelim
            $include data.csv
            $offDelim
            c.x 7 /;
            Set s 'two dimensions' / a.x /, u /
            $onDelim
            k,"some, text"
            'l m'
            $offDelim
            n plain /;"""
        ctx = self.run_source(source, data__csv='a,x,1.5\nb.y,2\n\n"c","y",3,\n')
        self.assertEqual(ctx.params["p"].values, {("a", "x"): 1.5, ("b", "y"): 2.0, ("c", "y"): 3.0, ("c", "x"): 7.0})
        self.assertEqual(ctx.sets["u"].elements, [("k",), ("l m",), ("n",)])
        self.assertEqual(ctx.sets["u"].element_descs, {("k",): "some, text", ("n",): "plain"})
        for line in ("a,1", "a,b,x,1", "a,,1"):
            with self.subTest(line):
                self.rejects("Expected 2 label", f"{self.SETS}Parameter p(i,j) /\n$onDelim\n{line}\n$offDelim\n/;")

    def test_the_compile_time_tables_see_the_same(self):
        source = "Set s /\n$onDelim\na,text\nb,\n$offDelim\nc/;\nTable p(s,*)\n$onDelim\n,u,w\na,0,1\n$offDelim\n;\n" \
                 "$eval n card(s)\nScalar n / %n% /;\n$if uelexist w Scalar found / 1 /;"
        ctx = self.run_source(source)
        self.assertEqual((ctx.params["n"].get(()), ctx.params["found"].get(())), (3.0, 1.0))


class EpsAndEmptyTests(Case):
    def test_only_entered_zeros_become_eps(self):
        source = """
            Set i / a, b, c, d /;
            Table t(i,*)
               x  y
            a  0
            $onEps
            b  0  1
            ;
            Parameter p(i) / a 0, b 1
            $offEps
            c 0, d eps /;
            Scalar s / 0 /;
            Variable v(i);
            $onEps
            Scalar r / 0 /;
            Variable w(i) / a.m 0, b.l 2 /;
            $offEps"""
        ctx = self.run_source(source)
        self.assertEqual({k: is_eps(v) for k, v in ctx.params["t"].values.items()}, {("b", "x"): True, ("b", "y"): False})
        self.assertEqual({k: is_eps(v) for k, v in ctx.params["p"].values.items()},
                         {("a",): True, ("b",): False, ("d",): True})
        self.assertFalse(is_eps(ctx.params["s"].get(())) or is_eps(ctx.params["r"].get(())))  # scalars are left alone
        self.assertTrue(is_eps(ctx.vars["w"].marginal["a",]))

    def test_loads_and_compile_time(self):
        self.run_source("Set i / a, b /; Parameter p(i) / a 1 /; execute_unload 'd.ogdx.json', i, p;")
        ctx = self.run_source("Set i / a, b /; Parameter q(i) /\n$onEps\na 0\n$offEps\n/;\n$gdxOut d.gdx\n$unload i q\n$gdxOut\n"
                              "Parameter r(i);\n$gdxIn d.gdx\n$onEps\n$load r=q\n$offEps\n$gdxIn\nScalar n; n = card(r);")
        self.assertEqual(ctx.params["n"].get(()), 1.0)

    def test_empty_data(self):
        ctx = self.run_source("$onEmpty\nSet i / /; Set j(i) //; Parameter p(i) / /; Table t(i,*)\n;\n$offEmpty\nScalar n; "
                              "n = card(i) + card(j) + card(p) + card(t) + sum(i, 1);")
        self.assertEqual(ctx.params["n"].get(()), 0.0)


class LabelTests(Case):
    def test_ranges(self):
        for data, expected in (
            ("1 * 3", "1 2 3"), ("h01 *h03", "h01 h02 h03"), ("t1* t3", "t1 t2 t3"), ("2002*2000", "2002 2001 2000"),
            ("a1b*a3b", "a1b a2b a3b"), ("x08*x11", "x08 x09 x10 x11"), ("98*101", "98 99 100 101"),
            ("'u 1'*'u 2'", "u 1.u 2"), ("a, 1*2, b", "a 1 2 b"), ("(a,b).1*2", "a.1 a.2 b.1 b.2"),
            ("1*2.(x,y)", "1.x 1.y 2.x 2.y"), ("(a,b).(c,d)", "a.c a.d b.c b.d"), ("a*c, F*D", "a b c f e d"), ("a.(b, c*c).d", None),
        ):
            with self.subTest(data):
                if expected is None:
                    self.rejects("Invalid set range", f"Set s / {data} /;", ParseError)
                elif data.startswith("'u"):
                    self.assertEqual(self.elements(f"Set s / {data} /;"), ["u 1", "u 2"])
                else:
                    self.assertEqual(self.elements(f"Set s / {data} /;"), expected.split())
        for data in ("a1*b3", "a1x1*a9x9", "ab*ad", "01*0003", "*3", "1*", "1**3"):
            with self.subTest(data):
                self.rejects("range|'\\*'", f"Set s / {data} /;", ParseError)
        self.rejects("exceeding maximum", "Set s / 1*2000002 /;", ParseError)
        self.assertEqual(
            self.elements("Set i / a, b /, j / c, d /, s(i,j) / #i:#j /;", "s"),
            ["a.c", "b.d"],
        )

    def test_apostrophes(self):
        ctx = self.run_source("""
            Set i  j's items (farmer's) / a farmer's field, b baker's shop
                 c the bakers' /, k / x /;
            Parameter p(i)  region's share / a 1, 'b  ' 2 /;
            Table t(i,k)  DMU's own / data
                   x
            'c  '  3;""")
        self.assertEqual(ctx.sets["i"].elements, [("a",), ("b",), ("c",)])
        self.assertEqual(ctx.sets["i"].element_descs["a",], "farmer's field")
        self.assertEqual(ctx.params["p"].values, {("a",): 1.0, ("b",): 2.0})
        self.rejects("Unterminated string", "Scalar a; a = 'x;", LexError)
        self.rejects("Unterminated string", "Set i / a /; Parameter p(i); p('a) = 1;", LexError)
        ctx = self.run_source("$onEolCom\nSet i  it's one !! isn't it?\n / a /;\nFile f / 'o.txt' /; put f; loop(i, put i.tl' ' 's'); putclose;")
        self.assertEqual(ctx.sets["i"].elements, [("a",)])
        self.assertEqual((self.dir / "o.txt").read_text().split(), ["a", "s"])

    def test_other_characters_in_text(self):
        ctx = self.run_source("Scalar s  O&M cost? 100% yes! / 3 /;\nSet i  \xa7 5 / 'R&D'  research & more, b /;\n"
                              "Parameter p(i) / 'R&D' 2 /;")
        self.assertEqual(ctx.sets["i"].elements, [("r&d",), ("b",)])
        self.assertEqual((ctx.params["s"].get(()), ctx.params["p"].values), (3.0, {("r&d",): 2.0}))
        for source in ("Scalar a; a = 1 & 2;", "Scalar a; a = 1 ? 2;", "& a = 1;"):
            with self.subTest(source):
                self.rejects("Unexpected character", source, LexError)

    def test_blanks_before_the_dot_of_a_tuple(self):
        head = "Set i / a, b, c /, t / u, 5 /;\n"
        self.assertEqual(self.values(head + "Parameter p(i,t) / a .u 2, b .5 .25, (a,c) .5  7, b . u 1 /;", "p"),
                         {"a.u": 2.0, "b.5": 0.25, "a.5": 7.0, "c.5": 7.0, "b.u": 1.0})
        self.assertEqual(self.values(head + "Parameter p(i) / a .5, b .25 /;", "p"), {"a": 0.5, "b": 0.25})

    def test_trailing_blanks_in_labels(self):
        self.assertEqual(self.values("Set i / 'a b  ' /; Parameter p(i); p('a b') = 1; p('a b ') = p('a b   ') + 1;", "p"),
                         {"a b": 2.0})

    def test_tables(self):
        head = "Set i / a, b /, j / x, y /, t / t1*t3 /;\n"
        both = {f"{i}.{j}.{t}": v for i, j, t, v in [
            ("a", "x", "t1", 1.0), ("a", "x", "t2", 1.0), ("a", "x", "t3", 2.0), ("b", "y", "t1", 3.0), ("b", "y", "t2", 3.0)]}
        for text in ("Table p(i,j,t)\n       t1*t2  t3\na.x      1     2\nb.y      3\n;",
                     "Table p(i,j,t)\n       t1 * t2  t3\na .x      1     2\nb. y      3\n;",
                     "Table p(i,j,t)\n      x.(t1,t2)  y.(t1*t2)\na        1\nb                     3\n+     x.t3\na      2\n;"):
            with self.subTest(text):
                self.assertEqual(self.values(head + text, "p"), both)
        # ".2" is a label as long as the row needs one, and a value after that
        text = "Table p(i,*,t)\n        t1    t2\na .2   1     .5\nb.x    .25   3;"
        self.assertEqual(self.values(head + text, "p"), {"a.2.t1": 1.0, "a.2.t2": 0.5, "b.x.t1": 0.25, "b.x.t2": 3.0})
        grouped = self.values("Table p(*,*)\n          (c,d)   e\n(a,b)       1    2;", "p")
        self.assertEqual(grouped, {"a.c": 1.0, "a.d": 1.0, "a.e": 2.0, "b.c": 1.0, "b.d": 1.0, "b.e": 2.0})

    def test_data_without_domain(self):
        head = "Set i / a, b /, m(i,i) / a.b /;\n"
        for text, expected in (
            ("Parameter p(i,i); Parameter p / a.a 1, a.b 2 /;", {"a.a": 1.0, "a.b": 2.0}),
            ("Parameter p(m); Parameter p / a.b 2 /;", {"a.b": 2.0}),
            ("Parameter p / a 1, z 2 /;", {"a": 1.0, "z": 2.0}),
            ("Parameter p / 'a' 8,'b' 6 /;", {"a": 8.0, "b": 6.0}),
            ("Parameter p(i,i); Table p\n   a  b\nb  1  2;", {"b.a": 1.0, "b.b": 2.0}),
            ("Parameter p(i,i); Parameter p /\n$onDelim\na,b,3\n$offDelim\n/;", {"a.b": 3.0}),
        ):
            with self.subTest(text):
                self.assertEqual(self.values(head + text, "p"), expected)
        self.rejects("Domain violation", head + "Parameter p(i); Parameter p / z 1 /;")
        self.rejects("Invalid numeric", head + "Parameter p / - 5 /;")
        self.assertEqual(self.values("Set pi / a /; Parameter gamma(pi) / a 2 /, r; r = gamma('a') + card(pi);", "r"), {"": 3.0})
        self.assertAlmostEqual(self.values("Parameter r; r = sin(pi/2);", "r")[""], 1.0)
        self.assertEqual(self.values("Set w / a /; Parameter pi(w) / a 3 /, r; r = sum(w, pi(w));", "r"), {"": 3.0})


# ---------------------------------------------------------------------------
# Preprocessor
# ---------------------------------------------------------------------------


class PreprocessorTests(Case):
    def scalar(self, source, **files):
        return self.values("Scalar r / 0 /;\n" + source, "r", **files).get("", 0.0)

    def test_setargs_and_shift(self):
        part = "$setArgs first second\nr = r + %first%*100 + %2;\n$shift\nr = r + %1*1000;\n$if '%2'=='' r = r + 0.5;\n"
        self.assertEqual(self.scalar("$batInclude part.gms 3 4\n", part__gms=part), 3 * 100 + 4 + 4000 + 0.5)
        for directive in ("$setArgs a", "$shift"):
            self.rejects("included with arguments", directive, LexError)

    def test_comment_character(self):
        source = "$comment c\nC r = 1;\nc r = 2;\n$include part.gms\nr = r + 4;\nc gone\n$comment *\n* gone, too\n"
        self.assertEqual(self.scalar(source, part__gms="c gone\n$comment #\n# gone\nr = 8;\n"), 12.0)

    def test_conditions(self):
        for condition, expected in (
            ("$ifE set x", 1), ("$ifE not set y", 1), ("$ifE set y", 0), ("$ifE '%x%=5'", 1), ("$ifE '%x%=6'", 0),
            ("$ifE not '%x%=6'", 1), ("$ifE %x%>4", 1), ("$if dimension 2 p", 1), ("$if dimension 1 p", 0),
            ("$if not dimension 3 p", 1), ("$if gamsVersion 200", 1), ("$if gamsVersion 999", 0), ("$if filType f", 1),
            ("$if filType p", 0), ("$if acrType low", 1), ("$if parType p", 1), ("$if varType p", 0), ("$if declared p", 1),
            ("$if defined p", 0), ("$if setGlobal g", 1), ("$if setLocal g", 0),
        ):
            with self.subTest(condition):
                head = "$set x 5\n$setGlobal g 1\nParameter p(*,*); File f; Acronym low;\n"
                self.assertEqual(self.scalar(f"{head}{condition} r = 1;\n"), expected)
        self.rejects("dimension", "$if dimension x p r = 1;", LexError)

    def test_constants(self):
        self.assertEqual(self.scalar("r = 100*%modelStat.locallyOptimal% + 10*%SOLVESTAT.NormalCompletion% + %solPrint.quiet%;"), 212)
        self.rejects("Unknown constant", "Scalar r; r = %modelStat.fine%;", LexError)
        for family, statuses in (("modelStat", ModelStatus), ("solveStat", SolveStatus)):
            for status in statuses:
                name = status.name.replace("_", "")
                with self.subTest(family, name=name):
                    try:
                        value = preprocess_gams(f"%{family}.{name}%").text
                    except LexError:
                        continue  # GAMS spells some of them differently
                    self.assertEqual(value, str(status.value))
        self.assertIn("null", preprocess_gams("$setGlobal f %system.nullFile%\n").global_vars["f"].lower() + "null")

    def test_files(self):
        text = "* gr\xf6\xdfe\nSet s 'L\xe4nge' / 'k\xf6ln' /;\nr = card(s);\n"
        for encoding in ("cp1252", "utf-8", "utf-8-sig"):
            with self.subTest(encoding):
                ctx = self.run_source("Scalar r;\n$include part.inc\n", part__inc=text.encode(encoding))
                self.assertEqual((ctx.sets["s"].elements, ctx.sets["s"].description), ([("k\xf6ln",)], "L\xe4nge"))
        source = "$echo r = 1; > part.inc\n$echoN 'r = r + ' >> part.inc\n$echo 2; >> part.inc\n$include part.inc\n"
        self.assertEqual(self.scalar(source), 3.0)
        self.rejects("may only write below", "$echo text > ../out.txt\n", LexError)
        with self.assertRaisesRegex(OpenGAMSError, "restricted"):
            GAMSRuntime(base_dir=str(self.dir), allow_file_io=False).run_source("$echo text > out.txt\n")

    def test_stop_and_error(self):
        self.assertEqual(self.scalar("r = 1;\n$include part.gms\nr = 3;\n", part__gms="r = 2;\n$stop here\nr = 9;\n"), 2.0)
        self.rejects(r"\$error: no data", "$error no data", LexError)

    def test_listing_directives_do_nothing(self):
        names = ("double single eject show showVariables onSymList offSymList onSymXRef offSymXRef onUelList offUelList "
                 "onUelXRef offUelXRef onMargin offMargin onDollar offDollar offListing onListing")
        lines = [f"${name}" for name in names.split()] + ["$lines 5", "$stars ##**", "$remark text", "$hidden text", "$maxGoTo 9"]
        self.assertEqual(self.scalar("\n".join(lines) + "\nr = 1;\n"), 1.0)


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------


class StatementTests(Case):
    def test_lag_in_the_head_of_an_equation(self):
        head = "Set t / t1*t4 /, s(t) / t2*t4 /; Variables x(t), z; Parameter lag(t) / t1 1, t2 0 /;\nEquations o, e(t);\n" \
               "o.. z =e= sum(t, sqr(x(t) - ord(t)));\n"
        tail = " Model m /all/; solve m using nlp min z;"
        for body, rows in (
            ("e(t+1).. x(t+1) =g= x(t) + 2;", {"t2": "t1", "t3": "t2", "t4": "t3"}),
            ("e(t-1)$(ord(t) ne 3).. x(t-1) =g= x(t);", {"t1": "t2", "t3": "t4"}),
            ("e(t++1).. x(t++1) =g= x(t);", {"t2": "t1", "t3": "t2", "t4": "t3", "t1": "t4"}),
            ("e(s+1).. x(s+1) =g= x(s);", {"t3": "t2", "t4": "t3"}),
        ):
            with self.subTest(body):
                ctx = GAMSRuntime(check_only=True).run_source(head + body + tail)
                problem = ctx.solves[0].problem
                found, columns = {}, {v.indices: v.col for v in problem.variables if v.symbol == "x"}
                for eq in problem.equations[1:]:
                    self.assertEqual(eq.linear_coeffs[columns[eq.indices]], 1.0)
                    other, = set(eq.linear_coeffs) - {columns[eq.indices]}
                    found[eq.indices[0]] = problem.variables[other].indices[0]
                self.assertEqual(found, rows)
        self.rejects("give 't2' twice", head + "e(t+lag(t)).. x(t) =g= 0;" + tail)

    def test_vacuous_inequalities(self):
        source = """
            Set i / a, b, c /; Parameter up(i) / a 1, b inf, c 3 /, low(i) / a 0, b -inf, c 2 /;
            Variables x(i), z; Equations o, u(i), l(i);
            o.. z =e= sum(i, x(i)*(-1)$(not sameas(i,'b'))) + sqr(x('b') - 7);
            u(i).. x(i) =l= up(i);  l(i).. low(i) =l= x(i);
            Model m /all/; Solve m using nlp min z;"""
        ctx = self.solved(source)
        for key, value in {"a": 1.0, "b": 7.0, "c": 3.0}.items():
            self.assertAlmostEqual(level(ctx, "x", key), value, places=4)
        free = [eq.full_name for eq in ctx.solves[0].problem.equations if eq.sense == EqSense.FREE]
        self.assertEqual(free, ["u(b)", "l(b)"])
        linear = self.solved("Positive Variable x; Variable z; Equations o, u, l; o.. z =e= x; u.. x =l= inf; l.. x =g= 2; "
                             "Model m /all/; Solve m using lp min z; x.up = 5; Solve m using rmip max z;")
        self.assertAlmostEqual(level(linear, "z"), 5.0)
        for row in ("x =e= inf", "x =g= inf", "x =l= -inf", "x + inf =l= 5", "1 =l= inf"):
            with self.subTest(row):
                self.rejects("Non-finite", f"Variable x, z; Equations o, e; o.. z =e= x; e.. {row}; Model m /all/; "
                                           "Solve m using lp min z;")

    def test_loops(self):
        source = """
            Set i / 1*3 /, j / 1*3 /; Scalars n / 0 /, m / 0 /, a, up / 0 /, down / 0 /;
            loop(i, loop(j, n = n + 1; break$(ord(j) = 2); ); );
            loop(i, loop(j, m = m + 1; if(ord(i) = 2, break 2;); ); );
            for(a = 1 to 2 by 0.25, up = up + a);
            for(a = 3 downto 1, down = 10*down + a);"""
        ctx = self.run_source(source)
        self.assertEqual([ctx.params[p].get(()) for p in ("n", "m", "up", "down")], [6.0, 4.0, 7.5, 321.0])
        self.rejects("more loops than there are", "Set i / 1 /; loop(i, break 2);")

    def test_variable_types(self):
        ctx = self.run_source("NonPositive Variable x; Free Variable y; NonNegative Variables p, q; Negative Variable n;")
        bounds = {name: v.effective_bounds(()) for name, v in ctx.vars.items()}
        inf = math.inf
        self.assertEqual(bounds, {"x": (-inf, 0.0), "y": (-inf, inf), "p": (0.0, inf), "q": (0.0, inf), "n": (-inf, 0.0)})
        for kind in ("SOS1", "SOS2", "SemiCont", "SemiInt"):
            with self.subTest(kind):
                self.rejects(f"{kind} variables are not supported", f"{kind} Variable x;", NotSupportedError)

    def test_options(self):
        ignored = "dispWidth = 20, eject, measure, memoryStat, dmpSym, solSlack = 1, bRatio = 1, work = 100000, solver = cplex"
        ctx = self.solved(f"option {ignored}, solveOpt = merge, intVarUp = 0, threads = -1, sysOut = on, limRow = 0, limCol = 0, "
                          "solPrint = off, decimals = 4, profile = 0, optCr = 0, optCa = 0, resLim = 100, iterLim = 1000;\n"
                          "Positive Variable x; Variable z; Equation e; e.. z =e= x; Model m /all/; Solve m using lp minimize z;")
        self.assertIn("'cplex' is not available; using", ctx.solves[0].result.message)
        # it concerns only the types that the solver takes
        square = "Variables x, y; Equations e, f; e.. x =e= 1; f.. x*y =e= 2; Model m /all/; "
        self.solved("option solver = cplex; " + square + "y.l = 1; Solve m using mcp;")
        self.rejects("Unknown solver", "option solver = cplexx; " + square + "Solve m using mcp;")
        for option in ("solveOpt = replace", "intVarUp = 1", "zeroToEps = 1", "nonsense = 1"):
            with self.subTest(option):
                self.rejects("not supported|unsupported", f"option {option};")

    def test_solve_statements(self):
        head = "Integer Variable n; Variable z; Equations o, c; n.up = 9; c.. n =l= 2.5; {} Model m /all/;"
        linear, square = "o.. z =e= n;", "o.. z =e= 5*n - sqr(n);"
        for definition, solve, expected in (
            (linear, "using mip maximize z", 2.0), (linear, "us rmip maximum z", 2.5), (linear, "max z using rmip", 2.5),
            (square, "using rminlp maximizing z", 6.25), (square, "using rmiqcp max z", 6.25), (linear, "using mip mininimizing z", 0.0),
        ):
            with self.subTest(solve):
                self.assertAlmostEqual(level(self.solved(head.format(definition) + f" Solve m {solve};"), "z"), expected, places=4)
        for kind in ("mpec", "emp"):
            self.rejects(f"{kind.upper()} are not supported", head.format(square) + f" Solve m using {kind} max z;", NotSupportedError)
        self.rejects("NLP", head.format(square) + " Solve m using nlp max z;")

    def test_display_and_log(self):
        ctx = self.run_source("Scalars a / 1 /, b / 2 /;\nFile log / '' /;\nput log 'n = ' a:0:0 / 'next';\n"
                              "display a\nb\n'text';\ndisplay a\nb = 3;\nputclose log;")
        self.assertEqual([record.label or record.data for record in ctx.displays], ["a", "b", "text", "a"])
        self.assertEqual((ctx.params["b"].get(()), ctx.log), (3.0, ["n = 1", "next"]))
        self.assertEqual(list(self.dir.iterdir()), [])


# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------

SMOOTH = {  # name -> (GAMS text, points inside the domain)
    "sinh": ("sinh(x)", (-2.0, 0.0, 1.5)), "cosh": ("cosh(x)", (-2.0, 0.0, 1.5)), "tanh": ("tanh(x)", (-2.0, 0.0, 1.5)),
    "errorf": ("errorf(x)", (-1.5, 0.0, 2.0)), "entropy": ("entropy(x)", (0.1, 1.0, 3.0)),
    "signpower 1.5": ("signpower(x,1.5)", (-2.0, -0.3, 1.7)), "signpower 3": ("signpower(x,3)", (-2.0, 0.0, 1.7)),
    "signpower 1": ("signpower(x,1)", (-2.0, 0.0, 1.7)), "poly": ("poly(x,1,-2,3,0.5)", (-2.0, 0.0, 1.7)),
    "div0": ("div0(1,x)", (-2.0, 0.5)), "centropy": ("centropy(x,0.4)", (0.1, 1.0, 3.0)),
}


class FunctionTests(Case):
    def node(self, text):
        ctx = GAMSRuntime(check_only=True).run_source(
            f"Variables x, y, z; Equation e; e.. {text} + 0*z =e= y; Model m /all/; y.l = 1; Solve m using nlp min y;")
        problem = ctx.solves[0].problem
        return problem, ctx.vars["x"].columns[()], ctx.vars["y"].columns[()]

    def test_values(self):
        for text, expected in (
            ("signpower(-2,3)", -8.0), ("signpower(-4,0.5)", -2.0), ("signpower(0,2)", 0.0), ("entropy(0)", 0.0),
            ("entropy(0.5)", 0.5 * math.log(2)), ("centropy(0,2)", 0.0), ("poly(2,1,2,3)", 17.0), ("poly(2,1,0,0,1)", 9.0),
            ("arctan2(1,-1)", 0.75 * math.pi), ("gamma(5)", 24.0), ("gamma(0.5)", math.sqrt(math.pi)),
            ("loggamma(10)", math.log(362880)), ("binomial(5,2)", 10.0), ("binomial(4.5,2)", 7.875), ("div(6,3)", 2.0),
            ("div0(6,0)", 1e299), ("round(2.345,2)", 2.35), ("round(515.5,-1)", 520.0), ("round(-2.5)", -3.0),
            ("sinh(1) + cosh(1)", math.e), ("tanh(0.5)", math.tanh(0.5)), ("sign(-3)", -1.0),
        ):
            with self.subTest(text):
                self.assertAlmostEqual(self.values(f"Scalar r; r = {text};", "r").get("", 0.0), expected, delta=1e-12 * max(1, abs(expected)))
        for text in ("signpower(2,0)", "signpower(2,-1)", "entropy(-1)", "loggamma(0)", "gamma(-1)", "binomial(2,4)", "poly(1,2)", "div(1,0)"):
            with self.subTest(text):
                self.rejects("", f"Scalar r; r = {text};", EvaluationError)
        for value in ("na", "undf"):
            source = f"$onUndf\nScalar r; r = signpower({value}, 2) + entropy({value}) + poly({value},1,2,3);"
            self.assertNotEqual(*[self.values(source, "r")[""]] * 2)

    def test_first_derivatives(self):
        for name, (text, points) in SMOOTH.items():
            problem, x, y = self.node(text)
            for at in points:
                with self.subTest(name, x=at):
                    def f(value):
                        point = [0.0] * problem.num_vars
                        point[x] = value
                        return problem.equations[0].nl_node.eval_and_grad(point)
                    h = 1e-5
                    slope = (f(at + h)[0] - f(at - h)[0]) / (2 * h)
                    self.assertAlmostEqual(f(at)[1].get(x, 0.0), slope, delta=1e-6 * max(1.0, abs(slope)))

    @unittest.skipUnless(HAS_NUMPY, "numpy not installed")
    def test_second_derivatives(self):
        from opengams.solvers.nlsystem import CompiledNLSystem

        for name, (text, points) in SMOOTH.items():
            problem, x, y = self.node(text)
            system = CompiledNLSystem(problem)

            def at_point(value):
                point = [0.0] * problem.num_vars
                point[x] = value
                slope = sum(v for r, c, v in zip(system.jac_rows, system.jac_cols, system.jacobian(point)) if c == x)
                curve = sum(v for r, c, v in zip(system.hess_rows, system.hess_cols, system.hessian(point, [1.0])) if r == c == x)
                scalar = problem.equations[0].nl_node.eval_and_grad(point)
                self.assertAlmostEqual(system.constraints(point)[0], scalar[0], delta=1e-12 * max(1.0, abs(scalar[0])))
                self.assertAlmostEqual(slope, scalar[1].get(x, 0.0), delta=1e-12 * max(1.0, abs(slope)))
                return slope, curve

            for value in points:
                with self.subTest(name, x=value):
                    h = 1e-5
                    curve = (at_point(value + h)[0] - at_point(value - h)[0]) / (2 * h)
                    self.assertAlmostEqual(at_point(value)[1], curve, delta=1e-5 * max(1.0, abs(curve)))

    def test_intervals_contain_the_value(self):
        rng = random.Random(1)
        x = NLVar(0)
        nodes = [NLUnaryOp(op, x) for op in ("sinh", "cosh", "tanh", "errorf")] + [
            NLBinOp("signpower", x, NLConst(p)) for p in (0.5, 1.0, 1.5, 3.0)]
        for node, _ in itertools.product(nodes, range(40)):
            low = rng.uniform(-3.0, 3.0)
            high = low + rng.choice((0.0, 1e-9, 0.5, 4.0))
            bounds = precise_interval(node, [(low, high)])
            for at in (low, high, 0.5 * (low + high), rng.uniform(low, high)):
                value = node.eval_and_grad([at or 1e-300])[0]
                self.assertLessEqual(bounds[0] - 1e-13, value)
                self.assertLessEqual(value, bounds[1] + 1e-13)
            if low == high:
                self.assertLess(bounds[1] - bounds[0], 1e-12)
        self.assertEqual(precise_interval(NLUnaryOp("entropy", x), [0.0]), (0.0, 0.0))
        # around the kink of the logarithm nothing is claimed
        self.assertEqual(precise_interval(NLUnaryOp("entropy", x), [(-1.0, 1.0)]), (-math.inf, math.inf))

    def test_undefined_derivatives_and_functions_are_errors(self):
        for node, at in ((NLUnaryOp("entropy", NLVar(0)), 0.0), (NLUnaryOp("entropy", NLVar(0)), -1.0),
                         (NLBinOp("signpower", NLVar(0), NLConst(0.5)), 0.0), (NLUnaryOp("cosh", NLVar(0)), 800.0)):
            with self.subTest(node.op, at=at), self.assertRaises(EvaluationError):
                node.eval_and_grad([at])
        for text, message in (("signpower(x,y)", "constant exponent"), ("signpower(x,-1)", "above 0"),
                              ("sign(x)", "unsupported function"), ("round(x)", "unsupported function"),
                              ("sllog10(x,y)", "constant"), ("slrec(x,0)", "s > 0"), ("poly(x,1)", "")):
            with self.subTest(text), self.assertRaisesRegex(OpenGAMSError, message):
                self.node(text)
        # of constants they are fine
        ctx = self.run_source("Variables x, y; Equation e; e.. gamma(3)*x + round(2.4)*sqr(x) =e= y; Model m /all/; Solve m using nlp min y;")
        self.assertAlmostEqual(level(ctx, "y"), -0.5, places=6)


# ---------------------------------------------------------------------------
# Economic models
# ---------------------------------------------------------------------------

# Two sectors and two factors in a small open economy: Cobb-Douglas value added, a CET split of output into domestic
# sales and exports, Armington demand for domestic goods and imports, Cobb-Douglas consumption. Prices are 1 in the data.
CGE = """
Set i 'sectors' / agr, man /, f 'factors' / lab, cap /, k(f) / cap /; Alias (i,ii);
Table sam(*,*) 'benchmark flows'
$onDelim
,agr,man
lab,60,80
cap,40,120
export,30,40
import,10,60
$offDelim
;
Parameters y0(i), q0(i), alpha(f,i), theta(i) 'share of domestic sales', gamma(i) 'share of domestic goods',
    beta(i), fs(f), omega / 2 /, sigma / 1.5 /;
y0(i) = sum(f, sam(f,i));  alpha(f,i) = sam(f,i)/y0(i);  fs(f) = sum(i, sam(f,i));
q0(i) = y0(i) - sam('export',i) + sam('import',i);
theta(i) = 1 - sam('export',i)/y0(i);  gamma(i) = (y0(i) - sam('export',i))/q0(i);
beta(i) = q0(i)/sum(ii, q0(ii));
Positive Variables Y(i), PY(i), PD(i), PQ(i), W(f), ER, INC;
Equations zero(i), cet(i), arm(i), dom(i), faccap(f), bop, income;
zero(i)..  prod(f, W(f)**alpha(f,i)) =e= PY(i);
cet(i)..   PY(i) =e= (theta(i)*PD(i)**(1+omega) + (1-theta(i))*ER**(1+omega))**(1/(1+omega));
arm(i)..   (gamma(i)*PD(i)**(1-sigma) + (1-gamma(i))*ER**(1-sigma))**(1/(1-sigma)) =e= PQ(i);
dom(i)..   theta(i)*Y(i)*(PD(i)/PY(i))**omega =e= gamma(i)*beta(i)*INC/PQ(i)*(PQ(i)/PD(i))**sigma;
faccap(k(f)).. fs(f) =e= sum(i, alpha(f,i)*PY(i)*Y(i))/W(f);
bop..      sum(i, (1-theta(i))*Y(i)*(ER/PY(i))**omega) =e= sum(i, (1-gamma(i))*beta(i)*INC/PQ(i)*(PQ(i)/ER)**sigma);
income..   INC =e= sum(f, W(f)*fs(f));
Scalar num 'numeraire' / 1 /;
Y.l(i) = y0(i); PY.l(i) = 1; PD.l(i) = 1; PQ.l(i) = 1; W.l(f) = 1; ER.l = 1; INC.l = sum(f, fs(f));
PY.lo(i) = 0.01; PD.lo(i) = 0.01; PQ.lo(i) = 0.01; W.lo(f) = 0.01; ER.lo = 0.01; Y.lo(i) = 0.01;
* the market for labour is left out in both: by Walras' law it clears when the others do
Model square / zero, cet, arm, dom, bop, income, faccap /;
Model mcp / zero.PY, cet.PD, arm.PQ, dom.Y, faccap.W, bop.ER, income.INC /;
Scalar walras; Parameter report(*,*);
$macro keep(run) W.fx('lab') = num; solve MODEL using TYPE; walras = sum(i, alpha('lab',i)*PY.l(i)*Y.l(i))/W.l('lab') - fs('lab'); \\
  report(run,'walras') = walras; report(run,i) = Y.l(i); report(run,'er') = ER.l; report(run,'cap') = W.l('cap'); report(run,'inc') = INC.l;
keep('base')
fs('cap') = fs('cap')*1.1;
keep('shock')
num = 2;  PY.l(i) = 2*PY.l(i)*1.05; ER.l = 2;
keep('double')
"""


class EconomicModelTests(Case):
    def test_cge_as_cns_and_mcp(self):
        reports = {}
        # IPOPT minimizes the complementarity gap of an MCP and may end in a local minimum. It does here, and reports the
        # model as unsolved. The automatic choice (None) asks it only where the built-in solver fails.
        for solver, kind, model in [*((name, "cns", "square") for name in SQUARE_SOLVERS), *((name, "mcp", "mcp") for name in ("mcp", None))]:
            with self.subTest(kind, solver=solver):
                ctx = self.solved(CGE.replace("MODEL", model).replace("TYPE", kind), solver)
                r = reports[kind, solver] = ctx.params["report"].values
                for run in ("base", "shock", "double"):
                    self.assertAlmostEqual(r.get((run, "walras"), 0.0), 0.0, places=5)  # Walras' law
                for name, value in {"agr": 100.0, "man": 200.0, "er": 1.0, "cap": 1.0, "inc": 300.0}.items():
                    self.assertAlmostEqual(r["base", name], value, places=5)  # the data are an equilibrium
                    # twice the numeraire doubles all prices and incomes, and no quantity
                    scale = 1.0 if name in ("agr", "man") else 2.0
                    self.assertAlmostEqual(r["double", name], scale * r["shock", name], places=4)
                self.assertLess(r["shock", "cap"], 1.0)  # capital has become cheaper, which helps its main user
                self.assertGreater(r["shock", "man"] / 200.0, r["shock", "agr"] / 100.0)
        first, *others = reports.values()
        for other in others:
            for key, value in first.items():
                self.assertAlmostEqual(other.get(key, 0.0), value, places=4)

    def test_ramsey_growth(self):
        """Log utility and full depreciation: the savings rate of the finite horizon is known."""
        periods, alpha, beta, k0 = 6, 0.3, 0.95, 0.1
        source = f"""
            Set t / t1*t{periods} /; Scalars alpha / {alpha} /, beta / {beta} /, k0 / {k0} /;
            Variables U; Positive Variables C(t), K(t), I(t); Equations util, out(t), kk(t);
            util..     U =e= sum(t, beta**(ord(t)-1)*log(C(t)));
            out(t)..   C(t) + I(t) =e= K(t)**alpha;
            kk(t+1)..  K(t+1) =l= I(t);
            K.fx(t)$(ord(t) = 1) = k0; I.fx(t)$(ord(t) = card(t)) = 0;
            K.lo(t) = min(k0, 1e-3); C.lo(t) = 1e-3; C.l(t) = 0.2; K.l(t)$(ord(t) > 1) = 0.1; I.l(t)$(ord(t) < card(t)) = 0.1;
            Model ramsey /all/; Solve ramsey using nlp maximizing U;"""
        ab = alpha * beta
        for solver in NLP_SOLVERS:
            with self.subTest(solver):
                ctx = self.solved(source, solver)
                capital = k0
                for t in range(1, periods + 1):
                    output = capital ** alpha
                    left = periods - t
                    saving = ab * (1 - ab ** left) / (1 - ab ** (left + 1))
                    self.assertAlmostEqual(level(ctx, "k", f"t{t}"), capital, places=4)
                    self.assertAlmostEqual(level(ctx, "c", f"t{t}"), (1 - saving) * output, places=4)
                    capital = saving * output

    def test_leontief(self):
        """The LP, the square system and the power series of the input-output matrix give the same outputs."""
        source = """
            Set i / s1*s3 /; Alias (i,j);
            Table a(i,j)
                 s1    s2    s3
            s1  0.1   0.3   0.05
            s2  0.2   0.1   0.3
            s3  0.05  0.2   0.1 ;
            Parameters d(i) / s1 50, s2 30, s3 80 /, l(i) / s1 0.3, s2 0.4, s3 0.5 /, total(i), wave(i), next(i), byLP(i);
            Positive Variable x(i); Variable jobs; Equations use(i), obj;
            use(i).. x(i) - sum(j, a(i,j)*x(j)) =g= d(i);
            obj..    jobs =e= sum(i, l(i)*x(i));
            Model plan /all/; Solve plan using lp minimizing jobs;  byLP(i) = x.l(i);
            wave(i) = d(i); total(i) = d(i); Scalar n;
            repeat( next(i) = sum(j, a(i,j)*wave(j)); wave(i) = next(i); total(i) = total(i) + wave(i);
            until smax(i, wave(i)) < 1e-12 );
            Equation bal(i); bal(i).. x(i) =e= sum(j, a(i,j)*x(j)) + d(i);
            Model open / bal /; x.l(i) = 1; Solve open using cns;"""
        ctx = self.solved(source)
        total = ctx.params["total"].values
        for key, value in total.items():
            self.assertAlmostEqual(ctx.params["bylp"].values[key], value, places=6)
            self.assertAlmostEqual(level(ctx, "x", *key), value, places=6)
        # The marginals of the LP are the labour contents, v = l + a'v, so they price demand at the optimum
        self.assertAlmostEqual(sum(ctx.eqs["use"].marginal[k] * {"s1": 50, "s2": 30, "s3": 80}[k[0]] for k in total),
                               level(ctx, "jobs"), places=6)

    def test_spatial_price_equilibrium(self):
        """Trade between regions as an MCP, and as the quadratic program whose first order conditions it states."""
        source = """
            Set r / north, east, south /; Alias (r,s);
            Table cost(r,s)
            $onDelim
            ,north,east,south
            north,0,2,9
            east,2,0,3
            south,9,3,0
            $offDelim
            ;
            Parameters a(r) / north 20, east 14, south 30 /, b / 0.5 /, c(r) / north 2, east 6, south 12 /, g / 0.4 /;
            Positive Variables q(r) 'supply', d(r) 'demand', x(r,s) 'trade', ps(r), pd(r);
            Equations sup(r), dem(r), arb(r,s), out(r), in(r);
            sup(r).. c(r) + g*q(r) =g= ps(r);       dem(s).. pd(s) =g= a(s) - b*d(s);
            arb(r,s).. ps(r) + cost(r,s) =g= pd(s);
            out(r).. q(r) =g= sum(s, x(r,s));       in(s).. sum(r, x(r,s)) =g= d(s);
            Model trade / sup.q, dem.d, arb.x, out.ps, in.pd /; ps.l(r) = 10; pd.l(r) = 10;
            Solve trade using mcp;
            Parameter first(*,r); first('q',r) = q.l(r); first('d',r) = d.l(r); first('pd',r) = pd.l(r);
            Scalar gap; gap = smax((r,s)$x.l(r,s), abs(ps.l(r) + cost(r,s) - pd.l(s)));
            Variable welfare; Equation w;
            w.. welfare =e= sum(r, a(r)*d(r) - b/2*sqr(d(r)) - c(r)*q(r) - g/2*sqr(q(r))) - sum((r,s), cost(r,s)*x(r,s));
            Model planner / w, out, in /; Solve planner using qcp maximizing welfare;"""
        ctx = self.solved(source)
        first = ctx.params["first"].values
        self.assertLess(ctx.params["gap"].get(()), 1e-6)
        for r in ("north", "east", "south"):
            self.assertAlmostEqual(level(ctx, "q", r), first.get(("q", r), 0.0), places=3)
            self.assertAlmostEqual(level(ctx, "d", r), first.get(("d", r), 0.0), places=3)
            self.assertAlmostEqual(abs(ctx.eqs["in"].marginal[r,]), first["pd", r], places=3)  # prices are the shadow prices

    def test_cournot(self):
        """Firms with costs above the price leave the market; the others produce what the formula says."""
        a, b, costs = 100.0, 2.0, {"f1": 10.0, "f2": 20.0, "f3": 25.0, "f4": 90.0}
        source = f"""
            Set f / f1*f4 /; Parameter c(f) / {', '.join(f'{k} {v}' for k, v in costs.items())} /; Scalars a / {a} /, b / {b} /;
            Positive Variables q(f); Variable p; Equations foc(f), demand;
            foc(f)..  c(f) + b*q(f) =g= p;     demand.. p =e= a - b*sum(f, q(f));
            Model cournot / foc.q, demand.p /; q.l(f) = 1; p.l = 50; Solve cournot using mcp;"""
        active = [k for k in costs if k != "f4"]
        price = (a + sum(costs[k] for k in active)) / (len(active) + 1)
        self.assertGreater(costs["f4"], price)
        for solver in SQUARE_SOLVERS:
            with self.subTest(solver):
                ctx = self.solved(source, solver)
                self.assertAlmostEqual(level(ctx, "p"), price, places=5)
                for k, cost in costs.items():
                    self.assertAlmostEqual(level(ctx, "q", k), max(0.0, (price - cost) / b), places=5)

    def test_sam_balancing(self):
        """RAS scales rows and columns in turn, and its limit minimizes the cross entropy."""
        source = """
            Set i / agr, ind, srv /; Alias (i,ii,j,jj);
            Table prior(i,j)
            $onDelim
            ,agr,ind,srv
            agr,10,30,5
            ind,15,60,40
            srv,5,25,70
            $offDelim
            ;
            Parameters row(i) / agr 50, ind 120, srv 110 /, col(j) / agr 33, ind 125, srv 122 /, q(i,j), ras(i,j);
            Scalar total, n; total = sum(i, row(i)); abort$(abs(total - sum(j, col(j))) > 1e-9) 'totals differ';
            ras(i,j) = prior(i,j);
            for(n = 1 to 60, ras(i,j) = ras(i,j)*row(i)/sum(jj, ras(i,jj)); ras(i,j) = ras(i,j)*col(j)/sum(ii, ras(ii,j)); );
            q(i,j) = prior(i,j)/sum((ii,jj), prior(ii,jj));
            Positive Variable p(i,j); Variable ce; Equations obj, rows(i), cols(j);
            obj..     ce =e= sum((i,j), OBJECTIVE);
            rows(i).. sum(j, p(i,j)) =e= row(i)/total;    cols(j).. sum(i, p(i,j)) =e= col(j)/total;
            p.lo(i,j) = 1e-6; p.l(i,j) = q(i,j);
            Model balance /all/; Solve balance using nlp minimizing ce;"""
        for solver, objective in itertools.product(NLP_SOLVERS, ("centropy(p(i,j), q(i,j))", "-entropy(p(i,j)) - p(i,j)*log(q(i,j))")):
            with self.subTest(objective, solver=solver):
                ctx = self.solved(source.replace("OBJECTIVE", objective), solver)
                for key, value in ctx.params["ras"].values.items():
                    self.assertAlmostEqual(280.0 * level(ctx, "p", *key), value, places=2)

    def test_recursive_dynamics(self):
        """A one-sector model solved year by year follows the law of motion of Solow's model."""
        year = """$setArgs year
            solve static using mcp;
            path('%year%','k') = kap; path('%year%','y') = Y.l;
            kap = (1 - delta)*kap + save*Y.l;
            $shift
            $if not '%1'=='' $batInclude year.gms %1 %2 %3
            """.replace("            ", "")
        source = """
            $onEmpty
            Set t / 2020*2023 /, f / lab, cap /, flag(f,t) / (lab,cap).2020*2021 /, off(f) / /;
            $offEmpty
            Parameters fs(f), path(t,*), tax(f) /
            $onEps
            lab 0, cap 0.1
            $offEps
            /;
            Scalars alpha / 0.4 /, delta / 0.1 /, save / 0.3 /, kap / 2 /, seen;
            seen = card(flag) + 10*card(off) + 100*sum(f$tax(f), 1);
            Positive Variables Y, W(f), P; Equations cost, use(f), market;
            cost..   (W('lab')/(1-alpha))**(1-alpha)*(W('cap')/alpha)**alpha =g= P;
            use(f).. 1$sameas(f,'lab') + kap$sameas(f,'cap') =g= (alpha$sameas(f,'cap') + (1-alpha)$sameas(f,'lab'))*P*Y/W(f);
            market.. P*Y =g= sum(f, W(f)*(1$sameas(f,'lab') + kap$sameas(f,'cap')));
            Model static / cost.Y, use.W, market.P /;
            W.lo(f) = 1e-3; W.l(f) = 1; Y.l = 1; P.fx = 1;
            $onRecurse
            $batInclude year.gms 2020 2021 2022 2023
            """
        ctx = self.solved(source, year__gms=year)
        self.assertEqual(ctx.params["seen"].get(()), 4 + 0 + 200)
        capital = 2.0
        for t in range(2020, 2024):
            output = capital ** 0.4
            self.assertAlmostEqual(ctx.params["path"].values[str(t), "k"], capital, places=5)
            self.assertAlmostEqual(ctx.params["path"].values[str(t), "y"], output, places=5)
            capital = 0.9 * capital + 0.3 * output

    def test_plant_location(self):
        """A MIP against the enumeration of its 16 designs."""
        fixed, ship = [40.0, 55.0, 30.0, 65.0], [[4, 9, 12], [8, 3, 7], [11, 8, 4], [2, 5, 9]]
        demand = [6.0, 9.0, 7.0]
        rows = "\n".join(f"p{n + 1}," + ",".join(map(str, row)) for n, row in enumerate(ship))
        source = f"""
            Set p / p1*p4 /, c / c1*c3 /;
            Parameters f(p) / {', '.join(f'p{n + 1} {v}' for n, v in enumerate(fixed))} /, d(c) / c1 6, c2 9, c3 7 /;
            Table ship(p,c)
            $onDelim
            ,c1,c2,c3\n{rows}
            $offDelim
            ;
            Binary Variable open(p); Positive Variable x(p,c); Variable total; Equations cost, meet(c), link(p,c);
            cost..      total =e= sum(p, f(p)*open(p)) + sum((p,c), ship(p,c)*d(c)*x(p,c));
            meet(c)..   sum(p, x(p,c)) =e= 1;      link(p,c).. x(p,c) =l= open(p);
            Model location /all/; option optCr = 0, mip = gurobi; Solve location using mip minimizing total;"""
        best = min(
            sum(fixed[p] for p in chosen) + sum(demand[c] * min(ship[p][c] for p in chosen) for c in range(3))
            for size in range(1, 5) for chosen in itertools.combinations(range(4), size))
        self.assertAlmostEqual(level(self.solved(source), "total"), best, places=6)

    def test_portfolio(self):
        """A QCP: the minimum variance portfolio of independent assets weighs them by their precision."""
        variance = {"a": 0.04, "b": 0.09, "c": 0.01}
        source = f"""
            Set i / a, b, c /; Parameter v(i) / {', '.join(f'{k} {x}' for k, x in variance.items())} /;
            Positive Variable w(i); Variable risk; Equations o, one;
            o.. risk =e= sum(i, v(i)*sqr(w(i))); one.. sum(i, w(i)) =e= 1; w.l(i) = 1/3;
            Model m /all/; Solve m using qcp minimizing risk;"""
        total = sum(1 / x for x in variance.values())
        for solver in NLP_SOLVERS:
            ctx = self.solved(source, solver)
            for key, x in variance.items():
                self.assertAlmostEqual(level(ctx, "w", key), 1 / x / total, places=4)


class SquareSystemTests(Case):
    def test_builtin_solver(self):
        source = "Variables x, y; Equations e, f; e.. x*y =e= 6; f.. x + y =e= 5; x.l = 1; y.l = 4; {} Model m /all/; Solve m using cns;"
        ctx = self.solved(source.format("x.lo = 0;"), "mcp")
        self.assertAlmostEqual(level(ctx, "x"), 2.0)
        # a root outside the bounds, or against an inequality, is no solution
        for limit in ("x.up = 1.5;", "Equation g; g.. x =l= 1.5;"):
            with self.subTest(limit):
                result = self.run_source(source.format(limit), "mcp").solves[0].result
                self.assertEqual(result.model_status, ModelStatus.LOCALLY_INFEASIBLE)
        result = self.run_source("Variable x; Equation e; e.. sqr(x) =e= -1; x.l = 2; Model m /all/; Solve m using cns;", "mcp").solves[0].result
        self.assertNotIn(result.model_status, GOOD)

    def test_problem_is_not_changed(self):
        variables = [VariableIR(0, "x", (), lower=0.0, upper=9.0, initial=1.0)]
        row = EquationIR(0, "e", (), EqSense.EQ, linear_coeffs={0: 2.0}, rhs=6.0)
        problem = OptimizationProblem("m", ProblemType.CNS, ObjSense.MIN, "", -1, variables, [row])
        from opengams.solvers.mcp import SemismoothMCPSolver

        result = SemismoothMCPSolver().solve(problem)
        self.assertEqual((result.model_status, result.primal, result.equation_levels), (ModelStatus.SOLVED, [3.0], [6.0]))
        self.assertEqual((variables[0].lower, variables[0].upper, problem.problem_type), (0.0, 9.0, ProblemType.CNS))


class CertificationTests(Case):
    """No verdict may rest on an equation that floats changed, or on a loose tolerance."""

    LOST = "((1e16 + 1) - 1e16)"  # 1, but 0 in floats

    def verdicts(self, source, solvers):
        """Results for every solver, and with holdfixed off and on."""
        for solver, hold in itertools.product(solvers, (0, 1)):
            with self.subTest(source.strip()[:150], solver=solver, holdfixed=hold):
                yield self.run_source(source.replace("Solve m", f"m.holdfixed = {hold}; Solve m"), solver)

    def refused(self, source, solvers=(None, *SQUARE_SOLVERS), expected=None):
        for ctx in self.verdicts(source, solvers):
            status = ctx.solves[-1].result.model_status
            self.assertNotIn(status, GOOD, ctx.solves[-1].result.message)
            if expected is not None:
                self.assertIn(status, expected, ctx.solves[-1].result.message)
            if status == ModelStatus.INTERMEDIATE_NONOPTIMAL and not RUST:  # then the point satisfies the equations as written
                for eq in ctx.solves[-1].problem.equations:
                    off = exact_residual(eq, ctx.solves[-1].result.primal) or 0.0
                    off = {EqSense.LE: off, EqSense.GE: -off}.get(eq.sense, abs(off))
                    self.assertLessEqual(off, 1e-6, ctx.solves[-1].result.message)

    def accepted(self, source, value, solvers=(None, *SQUARE_SOLVERS), places=7, delta=None):
        for ctx in self.verdicts(source, solvers):
            self.assertIn(ctx.solves[-1].result.model_status, GOOD, ctx.solves[-1].result.message)
            self.assertAlmostEqual(level(ctx, "x"), value, places=places, delta=delta)

    # -- a lost number matters as much as the variables can make of it --------

    NL_SOLVERS = (None, "ipopt") if HAS_IPOPT else (None,)

    def test_lost_coefficients_of_variables_with_huge_bounds(self):
        # Once y is in the model with its coefficient of 1e-13, the optimum is x = -7 or there is none
        for bounds, sign in (("y.up = 1e14;", "-"), ("", "-"), ("y.lo = 0;", "-"), ("y.lo = -1e14; y.up = 0;", "+")):
            for upper, kind in itertools.product((1, 4), ("lp", "mip", "nlp")):
                self.refused(f"Variables x, y; x.up = {upper}; {bounds} Equation e; e.. x =g= 3 {sign} 1e-13*{self.LOST}*y; "
                             f"Model m /all/; Solve m using {kind} min x;", (None,), UNDECIDED)

    def test_lost_factors_of_what_vanishes_at_the_solution(self):
        head = "Set i / 1*3 /; Parameter p(i) / 1 1e16, 2 1, 3 -1e16 /; Positive Variable x; x.up = 1; Equation e; "
        gone = "sqr(max(0, 0.5 - x))"
        for lost in (f"10*{self.LOST}*{gone}", f"{gone}*{self.LOST}*10", f"10*(x + 1 + 1e16 - 1e16 - x)*{gone}",
                     f"10*(sqr(x) + 1 + 1e16 - 1e16)*{gone}", f"10*signpower({self.LOST}, 2)*{gone}", f"10*sum(i, p(i))*{gone}",
                     f"1e-20*{self.LOST}*1e21*{gone}", f"(1000 + 1e-14 - 1000)*(1e15*{gone})", f"10*round({self.LOST})*{gone}"):
            for kind in ("nlp", "qcp"):
                # IPOPT may also stop at x = 0, where sqr(x) is stationary, and says that this is no solution
                self.refused(f"{head}e.. sqr(x) =g= 2 - {lost}; Model m /all/; Solve m using {kind} min x;", self.NL_SOLVERS,
                             (*UNDECIDED, ModelStatus.ERROR_UNKNOWN))

    def test_lost_coefficients_in_nonlinear_rows(self):
        for factor in (f"1e-13*{self.LOST}*y", "1e-13*(y*1e16 + y - y*1e16)", "1e-17*(y*1e16 + y - y*1e16)"):
            self.refused(f"Variables x, y; x.up = 4; Equation e; e.. x + sqr(max(0, x - 5)) =g= 3 - {factor}; Model m /all/; "
                         "Solve m using nlp min x;", (None,), UNDECIDED)

    def test_tiny_losses_that_a_nonlinear_operation_amplifies(self):
        tiny = "(10 + 1e-16 - 10)"  # 1e-16, but 0 in floats
        # At the largest y, or at x = 0, each of these is far above 2, so that x = 0 is feasible
        for bound, lost in (("1e9", f"{tiny}*sqr(y)"), ("1e9", f"{tiny}*sqr(1e9*max(0, 0.5 - x))"), ("1e6", f"{tiny}*power(y, 3)"),
                            ("1e6", f"{tiny}*y*y*y"), ("50", f"{tiny}*exp(y)"), ("1e17", f"(exp({tiny}*y) - 1)*2"), ("1e9", f"{tiny}*y**2.5"),
                            ("1e9", f"sqr({tiny}*sqr(y))"), ("1e9", f"{tiny}*y*(y + 1)"), ("inf", f"{tiny}*sqr(y)"),
                            ("1", f"{tiny}/(1e-17 + y)"), ("1e9", "((1 + 1e-16)*sqr(y) - sqr(y))"), ("1e9", "(sqr((1 + 1e-16)*y) - y*y)")):
            for upper, kind in itertools.product((1, 4), ("nlp", "qcp")):
                self.refused(f"Positive Variables x, y; x.up = {upper}; y.up = {bound}; Equation e; e.. sqr(x) =g= 2 - {lost}; "
                             f"Model m /all/; Solve m using {kind} min x;", self.NL_SOLVERS, (*UNDECIDED, ModelStatus.ERROR_UNKNOWN))

    def test_the_effect_of_a_lost_number_is_bounded(self):
        """For random numbers and bounds, no point may differ by more than what counts as nothing lost."""
        rng = random.Random(7)
        x, y = NLVar(0), NLVar(1)
        rounded = NLBinOp("+", NLConst(1.0), NLConst(1e-16))
        lost = NLBinOp("-", NLBinOp("+", NLConst(10.0), NLConst(1e-16)), NLConst(10.0))
        shapes = [lambda t: NLUnaryOp(rng.choice(("sqr", "sqrt", "exp", "log", "abs", "sin", "tanh", "sinh", "entropy")), t),
                  lambda t: NLBinOp("*", t, y), lambda t: NLBinOp("/", t, y), lambda t: NLBinOp("/", y, t), lambda t: NLBinOp("+", t, x),
                  lambda t: NLBinOp("**", y, t), lambda t: NLBinOp("**", t, NLConst(rng.choice((-2.0, -0.5, 0.5, 1.5, 3.0)))),
                  lambda t: NLBinOp("max", t, x), lambda t: NLBinOp("**", NLBinOp("-", t, NLConst(0.7)), NLConst(rng.choice((2.0, 4.0)))),
                  lambda t: NLBinOp("-", t, NLBinOp("*", rounded, x)),
                  lambda t: NLBinOp("+", t, NLBinOp("*", x, NLUnaryOp("log", NLBinOp("*", rounded, x)))), lambda t: NLBinOp("*", NLConst(rng.choice((1e-3, 7.0, 1e8))), t)]
        cleared = unbounded = 0
        for number in 750 * [lost, rounded]:
            node = NLBinOp(rng.choice("*+"), number, rng.choice((x, y, NLUnaryOp("exp", x))))
            for _ in range(rng.randint(1, 4)):
                node = rng.choice(shapes)(node)
            boxes = [(low, low * rng.choice((1.0, 3.0, 1e3, math.inf))) for low in (10.0 ** rng.uniform(-3, 2) for _ in range(2))]
            if loses_constants(node, boxes.__getitem__, 1e-9, 1e-9):
                continue
            cleared += 1
            unbounded += math.inf in (boxes[0][1], boxes[1][1])
            boxes = [(low, min(high, 10.0 ** rng.uniform(3, 14))) for low, high in boxes]
            for _ in range(3):
                point = [rng.choice((*box, rng.uniform(*box))) for box in boxes]
                exact = precise_value(node, point)
                try:
                    value = node.value_at(point)
                except OpenGAMSError:
                    continue  # exp(448)**-2 underflows, and is a divisor
                if exact is not None:
                    self.assertAlmostEqual(value, exact, delta=2.2e-9 + 1e-12 * abs(exact))
        self.assertGreater(min(cleared, unbounded), 200)

    def test_rounded_coefficients_of_terms_that_cancel(self):
        # A local verdict may stand where y is small, since it says nothing about y = 1e9.
        # (1 + 1e-16)*sqr(y) is only rounded, but the other terms cancel sqr(y): 1e-16*1e18 = 100 decides at y = 1e9
        other = "(sqr(y + 1) - 2*y - 1)"
        base = f"(1 + 1e-16)*sqr(y) - {other}"
        for row in (f"2 - ({base})", f"2 - 10*({base})*max(0, 0.5 - x)", f"2 - ({base}) + w", f"2 - abs({base})",
                    f"2 - (abs((1 + 1e-16)*sqr(y)) - {other})", "2 - (power(y + (1 + 1e-16), 3) - power(y + 1, 3))"):
            for bound, upper, kind in itertools.product(("1e9", "inf"), (1, 4), ("nlp", "qcp")):
                self.never_global(f"Positive Variables x, y, w; x.up = {upper}; y.up = {bound}; Equation e; e.. sqr(x) =g= {row}; "
                             f"Model m /all/; Solve m using {kind} min x;", self.NL_SOLVERS)
        # Nor may other terms, bounds or equations hide it
        inner = "((1 + 1e-16)*sqr(y) - 1)", "(sqr(y) - 1)"
        for bounds, row, more in (("z.lo = 1; z.up = 2;", "sqr(x) =g= 2 - ({}/z - {}/z)".format(*inner), ""),
                                  ("z.lo = 1; z.up = 2;", "sqr(x) =g= 2 - ({}*z - {}*z)".format(*inner), ""),
                                  ("z.lo = 1; z.up = 2;", "sqr(x) =g= 2 - (abs{}/z - abs{}/z)".format(*inner), ""),
                                  ("z.lo = 1; z.up = 2; y.up = 1e9;", "sqr(x) =g= 2 - (abs{} - abs{})*z".format(*inner), ""),
                                  ("", f"sqr(x) =g= 2 - ({base}) + sqr(z)", ""), ("z.up = 1;", f"sqr(x) =g= 2 - ((1 + 1e-16)*sqr(y)*z - {other})", ""),
                                  ("z.up = 1; y.up = 1e9;", f"sqr(x) =g= 2 - ((1 + 1e-16)*sqr(y)*z - {other})", ""),
                                  ("", f"sqr(x) =g= 2 - (z - {other})", "Equation f; f.. z =e= (1 + 1e-16)*sqr(y);")):
            for upper, kind in itertools.product((4,) if more else (1, 4), ("nlp", "qcp")):  # the solver is slow on the other
                self.never_global(f"Positive Variables x, y, z; x.up = {upper}; {bounds} Equation e; e.. {row}; {more} Model m /all/; "
                             f"Solve m using {kind} min x;", self.NL_SOLVERS)
        self.never_global(f"Variable o; Positive Variables x, y; Equation e; e.. o =e= sqr(x) + 2 - ({base}); Model m /all/; Solve m using nlp min o;",
                     self.NL_SOLVERS)

    def never_global(self, source, solvers):
        for ctx in self.verdicts(source, solvers):
            solve = ctx.solves[-1]
            if solve.result.model_status == ModelStatus.LOCALLY_OPTIMAL:
                if not RUST:  # the problem from the Rust engine has the rows in floats only
                    self.assertTrue(misjudged_rows(solve.problem, solve.result.primal))
                for scale in (0.5, 1.0, 1.5):  # floats and the equations as written agree around the point
                    point = [min(max(scale * value, v.lower), v.upper)
                             for value, v in zip(solve.result.primal, solve.problem.variables)]
                    for eq in solve.problem.equations:
                        self.assertAlmostEqual(eq.eval_residual(point)[0], exact_residual(eq, point), delta=1e-5)
            else:
                self.assertIn(solve.result.model_status, (*UNDECIDED, ModelStatus.ERROR_UNKNOWN), solve.result.message)

    def test_rounding_that_matters_near_the_solution(self):
        base = "(1 + 1e-16)*sqr(y) - (sqr(y + 1) - 2*y - 1)"
        self.refused(f"Positive Variables x, y; x.up = 4; y.lo = 5e8; Equation e; e.. sqr(x) =g= 2 - ({base}); Model m /all/; "
                     "Solve m using nlp min x;", self.NL_SOLVERS, (*UNDECIDED, ModelStatus.ERROR_UNKNOWN))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_ipopt_follows_where_auglag_confirms_nothing(self):
        source = """Set i / a, b, c /; Parameters alpha(i) / a 0.4, b 0.25, c 0.35 /, beta(i) / a 0.3, b 0.5, c 0.2 /;
            Positive Variables p(i), y(i), k(i), l(i), r; Variables m, z; Equations out(i), cap(i), lab(i), mkt(i), sum_k, inc, obj;
            out(i).. y(i) =e= k(i)**beta(i)*l(i)**(1 - beta(i)); cap(i).. r*k(i) =e= beta(i)*p(i)*y(i);
            lab(i).. l(i) =e= (1 - beta(i))*p(i)*y(i); mkt(i).. p(i)*y(i) =e= alpha(i)*m; sum_k.. sum(i, k(i)) =e= 100000;
            inc.. m =e= r*100000 + 200000; obj.. z =e= 0; p.lo(i) = 0.01; y.lo(i) = 0.01; k.lo(i) = 0.01; l.lo(i) = 0.01; r.lo = 0.01;
            p.l(i) = 1; y.l(i) = 50000; k.l(i) = 33000; l.l(i) = 66000; r.l = 1; m.l = 300000; Model eco / all /; Solve eco using nlp min z;"""
        self.assertIn(self.run_source(source, "auglag").solves[-1].result.model_status, UNDECIDED)
        result = self.run_source(source, None).solves[-1].result
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.LOCALLY_OPTIMAL), result.message)

    def test_shares_in_equations_without_upper_bounds(self):
        # 1 - 0.3 is rounded, and prices and quantities have no upper bound: the usual form of a CES or Cobb-Douglas model
        for row in ("y =e= x**(1 - b)", "y =e= (1 - b)*sqr(x)", "y =e= (1 - b)*x*y + b", "y =e= (b*x**(-0.5) + (1 - b)*x**(-0.5))**(-2)"):
            self.accepted(f"Scalar b / 0.3 /; Positive Variables x, y; Variable z; x.lo = 0.01; y.lo = 0.01; x.l = 1; y.l = 1; "
                          f"Equations e, o; e.. {row}; o.. z =e= sqr(x - 1.25); Model m /all/; Solve m using nlp min z;",
                          1.25, self.NL_SOLVERS, 3)

    def test_rounding_does_not_matter_for_a_verified_solution(self):
        # Prices and quantities on both sides, without bounds; a solution of a square system is checked itself
        source = ("Scalar t / 0.15 /; Positive Variables x, p, q; p.l = 1; q.l = 1; x.l = 1; Equations e, f, g; "
                  "e.. (1 + t)*p*q =e= p*x*0.7*1.1; f.. p*q =e= 1/3*x*x; g.. p + q/3 =e= 2; Model m / {} /; Solve m using {};")
        ratio = 0.7 * 1.1 / 1.15  # q = ratio*x and p = x/(3*ratio)
        for models, kind in (("e, f, g", "cns"), ("e.x, f.p, g.q", "mcp")):
            self.accepted(source.format(models, kind), 2 / (1 / (3 * ratio) + ratio / 3))

    def test_rounded_coefficients_of_ordinary_rows(self):
        # Far more than rounding can do to them is needed to change what these rows say
        for row in ("x + y/3 + sqr(max(0, x - 5))", "x + 1/3*y + sqr(y)/7", "sqr(x) + sqr(y/3)", "x + sqr(y/3 + 0.1)",
                    "x*(0.3*p**(1/3) + (1 - 0.3)*q**(1/3))**3/(1 + t)", "x*(1 + t) + p*q*(1 + t)", "x + p/q/3",
                    "x*1.1 + p*log(p*0.7*1.1)/3", "x + sqr((p - 0.7)/(0.7 + 1e-6)) + power(q*1.1 - 0.7*1.1, 4)", "x + sum(i, 0.3**ord(i)*log(p + 1/3))"):
            for bound in ("100", "1e6", "inf"):
                with self.subTest(row, bound=bound):
                    problem = GAMSRuntime(check_only=True).run_source(
                        "Set i / 1*3 /; Scalar t / 0.15 /; Positive Variables x, y, p, q; x.lo = 0.1; x.up = 9; y.l = 1; p.l = 1; q.l = 1; "
                        f"y.up = {bound}; p.up = {bound}; q.up = {bound}; Equation e; e.. {row} =g= 1; Model m /all/; "
                        "Solve m using nlp min x;").solves[-1].problem
                    self.assertEqual(misjudged_rows(problem, []), [])
        # Prices and quantities on both sides could cancel, but they do not
        self.accepted("Scalar t / 0.15 /; Positive Variables x, y, p, q; x.lo = 0.1; x.up = 9; y.fx = 1; p.fx = 1; q.lo = 0.1; q.l = 1; "
                      "Equation e; e.. x*(1 + t) + p*q*(1 + t) =e= y*p*0.7*1.1 + 1.53 + q*(1 + t); "
                      "Model m /all/; Solve m using nlp min x;", 2.0, (None,), 5)

    def test_rounding_is_inherited_by_every_operation(self):
        """The same random expression with 1 + 1e-16, which floats round, minus that with 1: no error may get lost on the way."""
        rng = random.Random(11)
        x, y = NLVar(0), NLVar(1)
        cleared = refused = 0
        for _ in range(1500):
            steps = []
            for _ in range(rng.randint(1, 5)):
                other, c = rng.choice((x, y, NLUnaryOp("sqr", y), NLUnaryOp("sqrt", x))), NLConst(rng.choice((1.0, 3.0, 0.7)))
                f, n = rng.choice(("abs", "sqrt", "log", "sqr", "exp", "entropy", "arctan")), NLConst(rng.choice((-1.0, 0.5, 2.0, 3.0)))
                steps.append(rng.choice((
                    lambda t, c=c: NLBinOp("-", t, c), lambda t, o=other: NLBinOp("-", t, o), lambda t, o=other: NLBinOp("+", o, t),
                    lambda t, o=other: NLBinOp("*", t, o), lambda t, o=other: NLBinOp("/", t, o), lambda t, o=other: NLBinOp("/", o, t),
                    lambda t, f=f: NLUnaryOp(f, t), lambda t, n=n: NLBinOp("**", t, n), lambda t, o=other: NLBinOp("max", t, o),
                    lambda t, o=other: NLBinOp("min", o, t), lambda t, c=c: NLBinOp("**", c, t))))
            start = rng.choice((x, y, NLUnaryOp("sqr", y), NLUnaryOp("exp", x)))
            trees = [NLBinOp("*", one, start) for one in (NLBinOp("+", NLConst(1.0), NLConst(1e-16)), NLConst(1.0))]
            for step in steps:
                trees = [step(tree) for tree in trees]
            node = NLBinOp("-", *trees)
            boxes = [(low, low * rng.choice((3.0, 1e3, 1e9, math.inf))) for low in (10.0 ** rng.uniform(-3, 2) for _ in range(2))]
            if loses_constants(node, boxes.__getitem__, 1e-9, 1e-6):
                refused += 1
                continue
            cleared += 1
            for _ in range(4):
                exact = precise_value(node, [rng.choice((low, rng.uniform(low, min(high, 1e12)), min(high, 1e12))) for low, high in boxes])
                self.assertLess(abs(exact or 0.0), 2.2e-6, (node.to_gams_str(["x", "y"]), boxes))
        self.assertGreater(min(cleared, refused), 200)

    def test_the_error_of_every_operation_is_bounded(self):
        rng = random.Random(3)
        unary = ("abs", "sin", "cos", "arctan", "sigmoid", "tanh", "errorf", "exp", "sinh", "cosh", "sqrt", "log", "log2", "log10", "entropy")
        for op, _ in itertools.product((*unary, "*", "/", "min", "max", "**", "signpower"), range(400)):
            count = 1 if op in unary else 2
            lows = [rng.choice((0.0, rng.uniform(-3, 3), rng.uniform(0.01, 3))) for _ in range(count)]
            ranges = [(Decimal(low), Decimal(low + rng.choice((0.0, 0.5, 5.0)))) for low in lows]
            errors = [rng.choice((0.0, 1e-3, 0.3)) for _ in range(count)]
            if op in ("**", "signpower"):
                errors[1] = 0.0 if op == "signpower" else errors[1]
                ranges[1] = (Decimal(rng.choice((-2.0, -0.5, 0.0, 0.5, 1.0, 2.0, 2.5, 3.0))),) * 2
            bound = _amplified(op, ranges, errors)
            for _ in range(8):
                points = [rng.choice((float(low), float(high), rng.uniform(float(low), float(high)))) for low, high in ranges]
                moved = [point + rng.choice((-1.0, 1.0, rng.uniform(-1, 1))) * error for point, error in zip(points, errors)]
                nodes = [[NLConst(v) for v in at] for at in (points, moved)]
                try:
                    a, b = ((NLUnaryOp(op, *at) if count == 1 else NLBinOp(op, *at)).value_at([]) for at in nodes)
                except (OpenGAMSError, ArithmeticError, ValueError):
                    continue  # undefined at one of them
                self.assertLessEqual(abs(a - b), bound * (1 + 1e-9) + 1e-12 * (1 + abs(a)), (op, points, moved, ranges, errors))

    def test_ordinary_rounding_changes_no_verdict(self):
        head = ("Set i / 1*4 /; Parameter a(i) / 1 0.1, 2 0.2, 3 0.3, 4 0.4 /; Variable y; Positive Variables x, w; "
                "x.lo = 0.1; x.up = 9; w.lo = 0.1; w.up = 100; w.l = 1; Equation e; e.. ")
        for row, kind in (("x + 0.1*y - 0.1*y =g= 1", "lp"), ("x + y/3 - y/3 =g= 1", "lp"), ("x*exp(1 - sum(i, a(i))) =g= 1", "nlp"),
                          ("x*2**(1 - a('1') - a('2') - a('3') - a('4')) =g= 1", "nlp"),
                          ("x**(1 - sum(i, a(i)))*x =g= 1", "nlp"), ("x*w**(1 - sum(i, a(i))) =g= 1", "nlp"),
                          ("x + sqr(max(0, x - 5)) + y/3 - y/3 =g= 1", "nlp"), ("sqr(x)*(1 - 0.1 - 0.2 - 0.3 - 0.4) + x =g= 1", "nlp")):
            self.accepted(f"{head}{row}; Model m /all/; Solve m using {kind} min x;", 1.0, (None,), 5)

    # -- 1: bounds and inequalities of a CNS ---------------------------------

    def test_cns_bounds_are_absolute(self):
        model = "Variable x; {} Equation e; e.. x =e= {}; Model m /all/; Solve m using cns;"
        for bound, value in (("x.up = 999999999.5;", "1e9"), ("x.lo = 1000000000.5;", "1e9"), ("x.up = 1e16 - 8;", "1e16"),
                             ("x.lo = -1e12;", "-1e12 - 0.01")):
            self.refused(model.format(bound, value))
        self.accepted(model.format("x.up = 1e9;", "1e9"), 1e9)

    def test_cns_inequalities_are_exact(self):
        model = "Variables x, y; {} Equations e, f; e.. x =e= 1e16; f.. {}; Model m / e, f /; Solve m using cns;"
        for row in ("x =l= 1e16 - 8", "x =g= 1e16 + 8", "x + 8 =l= 1e16", "x - 1e16 =g= 8", "x + y =l= 1e16"):
            self.refused(model.format("y.fx = 8;", row))
        for row in ("x =l= 1e16", "x =g= 1e16 - 8", "x + y =g= 1e16 + 8"):
            self.accepted(model.format("y.fx = 8;", row), 1e16, ("mcp",))

    # -- 2: overflow is not infinity -------------------------------------------

    def test_an_overflow_does_not_remove_a_row(self):
        head = "Set i / 1*3 /; Parameter p(i) / 1 1e299, 2 1e299, 3 0 /; Scalar big / 1e299 /; "
        for bound in ("1e299*1e10/1e299", "(1e299*1e9 + 1e299*1e9)/1e299", "-(-1e299*1e9 - 1e299*1e9)/1e299", "1e299/1e-10/1e299",
                      "sum(i, p(i)*1e9)/1e299", "prod(i$(ord(i) < 3), p(i))/1e299", "sqr(1e200)/1e299", "sqr(1e200)", "big*1e10", "poly(1e200,0,0,1)", "1e400"):
            for kind in ("lp min x", "mip min x", "nlp min x", "cns", "mcp"):
                with self.subTest(bound, kind=kind):
                    self.rejects("Non-finite" if bound == "1e400" else "[Oo]verflow", f"{head}Variable x; Equations e, f; e.. x =e= 1000; f.. x =l= {bound}; "
                                                          f"Model m /all/; Solve m using {kind};")
        self.rejects("Overflow|Non-finite", "Variable x; Equation e; e.. x*1e299*1e10 =g= 1; Model m /all/; Solve m using lp min x;")
        for statement in ("r = 1e299*1e10;", "r = 1e299*1e9; r = r + r;", "r = 1e300;", "r = 1e400;", "Parameter q / 1e400 /;", "Parameter q / infinity /;"):
            with self.subTest(statement):
                self.rejects("[Oo]verflow|too large|Invalid numeric literal", f"$onDigit\nScalar r; {statement}")
        self.rejects("overflow", "$eval big 1e308*10\nScalar r / %big% /;", LexError)

    def test_a_genuine_infinity_still_does(self):
        for bound in ("inf", "2*inf", "up", "inf + 1e299", "smin(i$(ord(i) > 5), 1)", "sum(i, up)"):
            source = f"Set i / 1*2 /; Scalar up / inf /; Variable x; Equations e, f; e.. x =e= 1000; f.. x =l= {bound}; Model m /all/; "
            self.accepted(source + "Solve m using cns;", 1000.0)
            self.accepted(source + "Solve m using lp min x;", 1000.0, (None,))

    # -- 3: rows that always hold still need a value -----------------------------

    def test_undefined_rows_are_no_solution(self):
        model = "Variable x; {} Equations e, f; e.. x =e= 1; f.. {}; Model m /all/; Solve m using {};"
        rows = ("log(-x) =l= inf", "sqrt(x - 2) =g= -inf", "-inf =l= 1/(x - 1)", "log(-x) =n= 0", "log(x - 1) =l= 5")
        for row in rows:
            self.refused(model.format("", row, "cns"))
            self.refused(model.format("x.l = -1;", row, "nlp minimizing x"), (None, *NLP_SOLVERS))
        self.accepted(model.format("", "log(x) =l= inf", "cns"), 1.0, places=6)
        for row in ("sqrt(x - 1) =g= -inf", "entropy(x - 1) =l= inf"):  # defined, if only just, without a derivative
            self.accepted(model.format("", row, "cns"), 1.0, ("mcp",))
        self.rejects("log|Domain|domain", "Variable x; Equations e, f; x.fx = 1; Variable y; e.. y =e= x; f.. log(-x) =l= inf; "
                                          "Model m /all/; m.holdfixed = 1; Solve m using lp min y;")

    # -- 4: constants that floats lose --------------------------------------------

    def test_lost_constants(self):
        for text, value in ((self.LOST, 1.0), (f"signpower({self.LOST},2)", 1.0), (f"entropy({self.LOST}/2)", 0.5 * math.log(2)),
                            (f"sqr({self.LOST})", 1.0), (f"tanh({self.LOST})", math.tanh(1.0)), (f"poly({self.LOST},1,1,1)", 3.0)):
            for kind in ("cns", "mcp"):
                source = f"Variable x; Equation e; e.. x =e= {text}; Model m /all/; Solve m using {kind};"
                self.accepted(source, value, (None, "mcp"))
                for ctx in self.verdicts(source, SQUARE_SOLVERS):  # a solver that only knows floats must not call it infeasible
                    result = ctx.solves[0].result
                    self.assertNotEqual(result.model_status, ModelStatus.LOCALLY_INFEASIBLE, result.message)
                    if result.model_status in GOOD:
                        self.assertAlmostEqual(level(ctx, "x"), value, places=6)
            for sense, goal in (("=g=", "min"), ("=l=", "max"), ("=e=", "min")):
                for kind in ("lp", "mip", "rmip", "nlp", "qcp"):
                    self.refused(f"Variable x; Equation e; e.. x {sense} {text}; Model m /all/; Solve m using {kind} {goal} x;",
                                 (None,), UNDECIDED)
            self.refused(f"Variable x; Equations e, f; e.. x =g= {text}; f.. x =e= 0; Model m /all/; Solve m using cns;")

    def test_the_builtin_solver_steps_in_for_ipopt(self):
        class FloatsOnly(SolverBackend):
            name = "ipopt"
            supported_types = (ProblemType.CNS,)

            def is_available(self):
                return True

            def solve(self, problem):
                return SolveResult(self.name, SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN, primal=[0.0])

        registry = SolverRegistry()
        registry.register(FloatsOnly())
        for text, expected in ((self.LOST, "mcp"), ("1", "mcp")):  # any failure of IPOPT, not only where floats are to blame
            problem = GAMSRuntime(check_only=True).run_source(
                f"Variable x; Equation e; e.. x =e= {text}; Model m /all/; Solve m using cns;").solves[0].problem
            self.assertEqual(registry.solve(problem).solver_name, expected)
            self.assertEqual(registry.solve(problem, "ipopt").solver_name, "ipopt")

    def test_lost_constants_in_other_verdicts(self):
        doubt = UNDECIDED
        # feasible, but not in floats; and a coefficient whose sign floats change, which does not show at x = 0
        self.refused(f"Variable x; x.lo = 0.5; Equation e; e.. x =l= {self.LOST}; Model m /all/; Solve m using lp min x;", (None,), doubt)
        self.refused(f"Positive Variable x; Variable z; x.up = 9; Equation e; e.. z =e= (0.5 - {self.LOST})*x; Model m /all/; "
                     "Solve m using lp min z;", (None,), doubt)
        # ordinary data keep their verdicts, also large ones
        for text, value in (("1e16 + 4", 1e16), ("(1e9 + 0.25) - 1e9", 0.25), ("0.1 + 0.2 - 0.3 + 5", 5.0), ("1e-9*3", 3e-9)):
            self.accepted(f"Variable x; Equation e; e.. x =g= {text}; Model m /all/; Solve m using lp min x;", value, (None,), 6 if value < 1e9 else -2)

    def test_lost_coefficients(self):
        """The lost factor is multiplied by 1 - x, which vanishes at x = 1. Coefficients show it, one point need not."""
        doubt, half = UNDECIDED, 0.5 * math.log(2)
        for factor, lost in ((self.LOST, 1.0), (f"signpower({self.LOST},2)", 1.0), (f"entropy({self.LOST}/2)", half)):
            for text, up, value in ((f"{factor}*(1 - x)", 1, lost / (1 + lost)),  # floats: optimal at 0
                                    (f"3 + 3*{factor}*(1 - x)", 2, (3 + 3 * lost) / (1 + 3 * lost))):  # floats: infeasible
                model = f"Variable x; x.up = {up}; Equation e; e.. x {{}} {text}; Model m /all/; Solve m using {{}};"
                for kind in ("lp", "rmip", "mip", "nlp", "qcp"):
                    self.refused(model.format("=g=", f"{kind} min x"), (None,), doubt)
                self.refused(model.format("=g=", "nlp min x"), NLP_SOLVERS)
                # The Rust engine stops 4.4e-7 from this one solution, inside the tolerance of 1e-6 for an equation
                near = {"places": None, "delta": 4.5e-7} if RUST and lost == half and up == 2 else {}
                self.accepted(model.format("=e=", "cns"), value, (None, "mcp"), **near)
                self.accepted(model.format("=e=", "mcp").replace(f"x.up = {up};", ""), value, (None, "mcp"), **near)
                for ctx in self.verdicts(model.format("=e=", "cns"), SQUARE_SOLVERS):
                    self.assertNotEqual(ctx.solves[0].result.model_status, ModelStatus.LOCALLY_INFEASIBLE)
                    if ctx.solves[0].result.model_status in GOOD:
                        self.assertAlmostEqual(level(ctx, "x"), value, places=6)
        # the same in a nonlinear row, and with variables that floats leave out of the row or that may be large
        for source in (f"x.up = 1.9; Equation e; e.. x*abs(x) =g= 3 + 3*{self.LOST}*(1 - x); Model m /all/; Solve m using nlp min x;",
                       f"Variable y; y.fx = 1; Equation e; e.. x =g= y*{self.LOST}; Model m /all/; Solve m using lp min x;",
                       f"Variable y; y.lo = 1; Equation e; e.. x =g= y*{self.LOST}; Model m /all/; Solve m using lp min x;",
                       f"x.up = 1e12; Equation e; e.. x =g= {self.LOST}*(1 - x); Model m /all/; Solve m using lp min x;",
                       f"Variable y; y.lo = 1e12; Equation e; e.. x + 0*y =g= 1e-10*{self.LOST}*y; Model m /all/; Solve m using lp min x;"):
            self.refused("Variable x; " + source, (None,), doubt)

    def test_ordinary_rows_keep_their_verdicts(self):
        for body, value in (("0.1*3*x + (0.1 + 0.2 - 0.3)*y =g= 0.6", 2.0), ("x + 0*sqr(x)*x + (sqr(x) - x)*(2 - 2) =g= 1", 1.0),
                            ("x + y - y =g= 1e6/3*3e-6", 1.0), ("x**1 + x*(1 - 1) =g= 1$(1 > 0)", 1.0), ("(x - x + 2)*x =g= 2", 1.0),
                            ("x/3 =g= round(1/3, 2)", 0.99), ("sum(i, x/card(i)) =g= smax(i, ord(i))", 3.0)):
            source = f"Set i / 1*3 /; Variables x, y; y.lo = 0; y.up = 1e9; Equation e; e.. {body}; Model m /all/; Solve m using"
            self.accepted(f"{source} lp min x;", value, (None,), 6)
        infeasible = self.run_source("Variable x; x.up = 1; Equation e; e.. x =g= 3 + 3*0.1*(1 - x); Model m /all/; Solve m using lp min x;")
        self.assertEqual(infeasible.solves[0].result.model_status, ModelStatus.INFEASIBLE)

    def test_exact_coefficients(self):
        x, y = NLVar(0), NLVar(1)

        def times(a, b):
            return NLBinOp("*", a, b)

        lost = NLBinOp("-", NLBinOp("+", NLConst(1e16), NLConst(1.0)), NLConst(1e16))
        affine = NLBinOp("+", times(lost, NLBinOp("-", NLConst(1.0), x)), times(NLConst(2.0), y))
        self.assertEqual(affine_intervals(affine, {}), ((1.0, 1.0), {0: (-1.0, -1.0), 1: (2.0, 2.0)}))
        self.assertEqual(affine_intervals(affine, {1: 4.0}), ((9.0, 9.0), {0: (-1.0, -1.0)}))
        zero = NLBinOp("-", lost, NLConst(1.0))
        self.assertEqual(affine_intervals(NLBinOp("+", y, times(zero, times(x, x))), {}), ((0.0, 0.0), {1: (1.0, 1.0)}))
        self.assertEqual(affine_intervals(NLBinOp("**", x, lost), {}), ((0.0, 0.0), {0: (1.0, 1.0)}))
        for node in (times(x, y), NLUnaryOp("sqr", x), NLBinOp("+", x, NLFunction("undecided", (), 0.0)), NLBinOp("/", NLConst(1.0), x)):
            self.assertIsNone(affine_intervals(node, {}))

    def test_compile_time_overflow(self):
        for text in ("1e400", "-1e400", "exp(1000)", "10**400", "(-10)**401", "sqr(1e200)", "power(10,400)", "power(10,400)/1e200/1e200",
                     "1e308 + 1e308", "-1e308 - 1e308", "1e308*10", "1e308/1e-10", "fact(200)", "min(1, 1e400)", "1/power(10,400)"):
            with self.subTest(text):
                if text == "sqr(1e200)":
                    self.assertEqual(self.values(f"$eval big {text}\nScalar r / %big% /;", "r")[""], math.inf)
                else:
                    self.rejects("overflow", f"$eval big {text}\nScalar r / %big% /;", LexError)
                self.rejects("overflow", f"$ifE {text.replace(' ', '')}>1 Scalar r;\n", LexError)
        for text, expected in (("inf", math.inf), ("-inf", -math.inf), ("2*inf", math.inf), ("inf + 1", math.inf), ("max(inf, 1)", math.inf),
                               ("exp(688)", math.exp(688)), ("power(10,299)", 1e299), ("round(1e299,20)", 1e299), ("fact(166)", math.gamma(167.0))):
            with self.subTest(text):
                value = self.values(f"$eval big {text}\nScalar r / %big% /;", "r")[""]
                self.assertTrue(value == expected or abs(value / expected - 1.0) < 1e-13, value)
        # https://www.gams.com/latest/docs/UG_GAMSPrograms.html, "Numbers"
        self.rejects("smaller than 1e300", "$onDigit\n$eval big exp(700)\nScalar r / %big% /;")

    # -- 5 to 7: derivatives and intervals ------------------------------------------

    @unittest.skipUnless(HAS_NUMPY, "numpy not installed")
    def test_compiled_derivatives_reject_singular_points(self):
        from opengams.solvers.nlsystem import CompiledNLSystem

        def system(node):
            row = EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=node)
            return CompiledNLSystem(OptimizationProblem("m", ProblemType.CNS, ObjSense.MIN, "", -1, [VariableIR(0, "x", ())], [row]))

        x = NLVar(0)
        smooth, steep, entropy = (system(n) for n in (NLBinOp("signpower", x, NLConst(1.5)), NLBinOp("signpower", x, NLConst(0.5)),
                                                      NLUnaryOp("entropy", x)))
        self.assertEqual((smooth.constraints([0.0])[0], smooth.jacobian([0.0])[0], entropy.constraints([0.0])[0]), (0.0, 0.0, 0.0))
        for call in (lambda: smooth.hessian([0.0], [1.0]), lambda: steep.jacobian([0.0]), lambda: entropy.jacobian([0.0]),
                     lambda: entropy.hessian([0.0], [1.0]), lambda: entropy.jacobian([-1.0])):
            with self.assertRaisesRegex(EvaluationError, "singular or undefined"):
                call()
        self.assertAlmostEqual(entropy.hessian([2.0], [1.0])[0], -0.5)

    def test_hyperbolic_functions_up_to_the_largest_float(self):
        for name, function in (("sinh", math.sinh), ("cosh", math.cosh)):
            node = NLUnaryOp(name, NLVar(0))
            for at in (710.0, -710.0, 709.5):
                value, grad = node.eval_and_grad([at])
                self.assertEqual(value, function(at))
                self.assertEqual(grad[0], math.cosh(at) if name == "sinh" else math.sinh(at))
                low, high = precise_interval(node, [at])
                self.assertTrue(low <= value * (1 + 1e-12) and value * (1 - 1e-12) <= high or value < 0 and low <= value * (1 - 1e-12))
            with self.assertRaisesRegex(EvaluationError, "Overflow"):
                node.eval_and_grad([711.0])

    def test_constant_calls_certify(self):
        for text, value in (("gamma(5)", 24.0), ("gamma(2.5)", 0.75 * math.sqrt(math.pi)), ("gamma(0.3)", math.gamma(0.3)),
                            ("loggamma(5)", math.log(24)), ("loggamma(1)", 0.0), ("binomial(5,2)", 10.0), ("binomial(4.5,1.5)", None),
                            ("arctan2(1,1)", math.pi / 4), ("arctan2(-1,-1)", -0.75 * math.pi), ("arctan2(0,-1)", math.pi),
                            ("arctan2(eps,-1)", math.pi)):
            if value is None:
                value = math.gamma(5.5) / math.gamma(2.5) / math.gamma(4.0)
            for kind in ("cns", "mcp"):
                self.accepted(f"Variable x; Equation e; e.. x =e= {text}; Model m /all/; Solve m using {kind};", value, places=6)
            self.accepted(f"Variable x; Equation e; e.. x =g= {text}; Model m /all/; Solve m using lp min x;", value, (None,), 6)

    def test_new_intervals_are_sound(self):
        rng = random.Random(2)

        def interval(name, *ranges):
            return precise_interval(NLFunction(name, tuple(NLVar(n) for n in range(len(ranges))), 0.0), list(ranges))

        def widen(value):
            return value, value + rng.choice((0.0, 1e-12, 1e-3, 1.0))

        for _ in range(300):
            a, b = widen(rng.uniform(0.05, 30.0)), widen(rng.uniform(0.0, 5.0))
            y, x = widen(rng.uniform(-3.0, 3.0)), widen(rng.uniform(-3.0, 3.0))
            n = (a[0] + 6.0, a[1] + 6.0)
            for name, function, ranges in (("gamma", math.gamma, (a,)), ("loggamma", math.lgamma, (a,)), ("arctan2", math.atan2, (y, x)),
                                           ("binomial", FUNCTIONS["binomial"][0], (n, b))):
                low, high = interval(name, *ranges)
                for point in itertools.product(*((lo, 0.5 * (lo + hi), hi) for lo, hi in ranges)):
                    value = function(*point)
                    slack = 1e-12 * max(1.0, abs(value))
                    self.assertTrue(low - slack <= value <= high + slack, (name, ranges, point, low, high))
        self.assertLessEqual(interval("gamma", (1.0, 2.0))[0], 0.8856031944108887)
        unknown = (-math.inf, math.inf)
        for name, ranges in (("gamma", ((-0.5, -0.4),)), ("gamma", ((0.0, 1.0),)), ("gamma", ((180.0, 180.0),)), ("loggamma", ((0.0, 0.0),)),
                             ("binomial", ((2.0, 2.0), (4.0, 4.0))), ("arctan2", ((0.0, 0.0), (0.0, 0.0))),
                             ("arctan2", ((-1.0, 1.0), (-2.0, -1.0))), ("arctan2", ((-1.0, 1.0), (-1.0, 1.0)))):
            with self.subTest(name, ranges=ranges):
                self.assertEqual(interval(name, *ranges), unknown)
        # -1e-400 is 0 as a float, but on the other side of the jump
        tiny = NLBinOp("*", NLConst(-1e-200), NLConst(1e-200))
        self.assertEqual(precise_interval(NLFunction("arctan2", (tiny, NLConst(-1.0)), 0.0), ()), unknown)


if __name__ == "__main__":
    unittest.main()
