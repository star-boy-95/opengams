"""Silent wrong results and missing GAMS features in the language and the Python API."""

import math
import unittest

from opengams.api import Container, PyExpr, Sum, Variable
from opengams.errors import EvaluationError, ParseError
from opengams.ir import EqSense, EquationIR
from opengams.lang.ad import NLConst, _to_nl
from opengams.lang.parser import parse_gams
from opengams.lang.runtime import GAMSRuntime

BASE = "Set i /a, b/; Parameter p(i) /a 1/; Scalar s /0/;\n"


def run(source):
    return GAMSRuntime().run_source(source)


class MissingSemicolonTest(unittest.TestCase):
    def test_a_lost_statement_is_an_error(self):
        table = "Table t(i,i)\n   a b\na  1 2\n"
        for source in [
            "Scalar demand\ndemand = 500;",
            "Scalar demand = 500;",
            "Set j\nj(i) = yes;",
            "Parameter q(i) /a 1/\nq(i) = q(i) + 1;",
            "Parameter q\np(i)$(ord(i) > 1) = 2;",
            "Scalar q\np('a') = 2;",
            "Scalar q /1/ s = 2;",
            table + "s=5;",
            table + "s$1=5;",
            "Positive Variable x(i)\nx.up(i) = 5;",
            "Variable v; Positive Variable w\nv.up = 5;",
            "Variable v; Positive Variable w 'variable'\nv.up = 5;",
            "Variable v(i) output of the model\nv.up(i) = 5;",
            "Scalar q value of a set\np(i) = 2;",
            "Equation e\ne.. 1 =l= s;",
            "Equation e(i)\ne(i)$(ord(i) > 1).. 1 =l= s;",
            "Model m /all/\nm.optfile = 1;",
            "Acronym high\ns = high;",
            "File f\nf.pc = 5;",
            "abort$0 'no'\ns = 2;",
            "abort$0 'no' s=2;",
            "abort$0 'no'\ns$1=2;",
            "Parameter q(j<) /a 1/; Scalar r\nj('a') = no;",
            "Parameter q(j<) /a 1/, q2(j); Scalar r\nq2(j) = 1;",
            "abort$0 'no', s\n p(i)$s\n = 2;",
        ]:
            with self.subTest(source), self.assertRaisesRegex(ParseError, "missing"):
                parse_gams(BASE + source)

    def test_valid_programs_are_accepted(self):
        for source in [
            "Scalar demand total demand in tons / 500 /;",
            "Scalar q total (= sum) of s and p, r\n , t ;",
            "Scalar q units are $ per ton ... roughly / 2 /;",
            "Parameter q(i) text = here /a 1/;",
            "Parameter q(i) (USD) = price /a 3/;",
            "Parameter d(i) (USD) = price /a 3/;",
            "Parameter q(i) (1000 t) = supply / a 1 /;",
            "Parameter q(i) $ millions = 2020 base / a 1 /;",
            "Scalar x (USD) = price / 1 /;",
            "Scalar x [USD] = price / 1 /;",
            "Scalar x $ per ton = cost / 5 /;",
            "Scalar w $(USD) = price / 5 /;",
            "Scalar s O&M = it's;",
            "Table t(i,i) (1000 t) = output\n   a b\na  1 2;",
            "Equation e1 ... enforces x =e= 1 ;",
            "Scalar decimals /2/; option limrow=0,\n decimals=3;",
            "Scalar limcol; option limrow=0\n limcol=3;",
            "Scalar lp / 1 /; option limrow = 0,\nlp = highs;",
            "Scalar kill / 1 /; option limrow = 0\nkill = s;",
            "abort$0 'no' s\n p;",
            "Scalar a2, b2;",
            "Scalar demand\ndisplay s;",
            "Variable v; Positive Variable v $2010 = 100;",
            "Variable v(i); Positive Variable v(i) $2010 = 100;",
            "Variable v; Positive Variables w,\n v $2010 = 100;",
            "Variable v; Positive Variables w\n v $2010 = 100;",
            "Parameter q(i); Parameter q(i) $2010 = 100 /a 1/;",
            "Parameters q(i)\n p(i) $2010 = 100;",
            "Scalars q\n s $2010 = 100;",
            "Scalars q output of the model\n s (USD) = cost;",
            "Alias (i, k)\ns = 1;",
            "Set j the set p and s j2(i) a subset;",
        ]:
            with self.subTest(source):
                run(BASE + source)


class LocalTest(unittest.TestCase):
    def test_local_controls_a_set_anew(self):
        ctx = run("""
            Set h /l, k/; Parameter x(h) /l 1, k 2/, r(h), t(h); Scalar s; t(h) = 0;
            s = sum(h.local, x(h));
            r(h) = sum(h.local, x(h)) + x(h);
            loop(h, loop(h.local, t(h) = t(h) + 1); t(h) = t(h) * 10);
        """)
        self.assertEqual(ctx.params["s"].values[()], 3)
        self.assertEqual(ctx.params["r"].values, {("l",): 4, ("k",): 5})
        self.assertEqual(ctx.params["t"].values, {("l",): 11, ("k",): 20})

    def test_duplicates_in_one_domain_are_errors(self):
        for source in ["s = sum((i, i.local), 1);", "loop((i, i.local), s = 1);", "s = sum((i.local, i.local), 1);"]:
            with self.subTest(source), self.assertRaisesRegex(EvaluationError, "Duplicate controlling index"):
                run(BASE + source)
        with self.assertRaises(ParseError):
            run(BASE + "s = sum(i.'local', 1);")


class AttributeTest(unittest.TestCase):
    def test_bound_and_level_attributes(self):
        ctx = run("""
            Set i /a, b/; Positive Variable x(i); Variable z; Equation o, c(i), n;
            x.up(i) = 5; o.. z =e= sum(i, x(i)); c(i).. x(i) =l= 3; n.. x('a') =n= 2;
            Model m /all/; Solve m using lp maximizing z;
            Parameter r(*);
            r('slack') = x.slack('a'); r('lo') = x.slacklo('a'); r('up') = x.slackup('a');
            r('range') = x.range('a'); r('in') = x.infeas('a');
            r('crange') = c.range('a'); r('cup') = c.slackup('a'); r('clo') = c.slacklo('a'); r('nlo') = n.lo;
            x.l('a') = 9; r('out') = x.infeas('a'); r('over') = x.slackup('a');
            r('usd') = m.domUsd; r('alg') = m.etAlg >= 0; r('dep') = m.numDepnd;
            display x.slack, c.up;
        """)
        got = {k[0]: v for k, v in ctx.params["r"].values.items()}
        self.assertEqual(
            {k: got.get(k, 0) for k in "slack lo up range in cup nlo out over usd alg dep".split()},
            {"slack": 2, "lo": 3, "up": 2, "range": 5, "in": 0, "cup": 0, "nlo": -math.inf, "out": 4, "over": 0,
             "usd": 0, "alg": 1, "dep": 0})
        self.assertEqual((got["crange"], got["clo"]), (math.inf, math.inf))
        shown = {d.label: d.data for d in ctx.displays}
        self.assertEqual(shown["x.slack"], {("b",): 2})  # not the level
        self.assertEqual(shown["c.up"], {("a",): 3, ("b",): 3})

    def test_display_of_default_bounds(self):
        shown = [d.data for d in run("Variable f; Binary Variable b; f.l = 0; display f.lo, f.up, b.up, f.l;").displays]
        self.assertEqual(shown, [-math.inf, math.inf, 1, 0])

    def test_nonlinear_levels_keep_constants_on_the_right(self):
        ctx = run("""
            Positive Variable x, y; Variable z; Equation o, e, f; x.up = 3; y.up = 0;
            o.. z =e= x; e.. sqr(x) + 1 =l= 5; f.. sqr(x) + 1 =l= 20 + y;
            Model m /all/; Solve m using nlp maximizing z;
        """)
        for name, level, upper in (("e", 4, 4), ("f", 4, 19)):
            self.assertAlmostEqual(ctx.eqs[name].level[()], level, places=5)
            self.assertEqual(ctx.eqs[name].upper[()], upper)

    def test_large_constants_that_cancel(self):
        for lhs in ("sqr(x) + 1e16 - 1e16", "(sqr(x) + 1e16) - 1e16", "1e16 - (1e16 - sqr(x))"):
            with self.subTest(lhs):
                e = run(f"""
                    Positive Variable x; x.l = 1; Equation e; e.. {lhs} =e= 1;
                    Model m /e.x/; Solve m using mcp;
                """).eqs["e"]
                self.assertEqual((e.level[()], e.lower[()], e.upper[()]), (1, 1, 1))


class MessageTest(unittest.TestCase):
    def test_parser_errors_use_words(self):
        with self.assertRaisesRegex(ParseError, r"expected '\)' but found ';'"):
            parse_gams("Scalar s; s = max(1, 2;")


class ApiTest(unittest.TestCase):
    def test_sum_equals_the_chain_of_additions(self):
        c = Container()
        x, y = Variable(c, "x")[()], Variable(c, "y")[()]
        terms = [1e16, x * 0.1, y, 1.0, -x * 0.1, x * x, -1e16, x * 3, 0.5]
        for n in range(1, len(terms) + 1):
            chain = PyExpr.wrap(terms[0])
            for term in terms[1:n]:
                chain = chain + term
            total = Sum(terms[:n])
            self.assertEqual(total.gams_text, chain.gams_text)
            for one, other in ((total.inner, chain.inner), (total.exact, chain.exact)):
                self.assertEqual(_to_nl(one).to_gams_str(["x", "y"]), _to_nl(other).to_gams_str(["x", "y"]))

    def test_equation_row_takes_its_older_arguments_by_position(self):
        node = NLConst(1.0)
        self.assertIs(EquationIR(0, "e", (), EqSense.EQ, {}, 0.0, False, node).nl_node, node)


if __name__ == "__main__":
    unittest.main()
