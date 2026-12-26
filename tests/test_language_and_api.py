"""Silent wrong results and missing GAMS features in the language and the Python API."""

import math
import unittest

from opengams.api import Container, Equation, Model, Parameter, Set, Sum, Variable
from opengams.errors import ModelError, ParseError
from opengams.lang.parser import parse_gams
from opengams.lang.runtime import GAMSRuntime

BASE = "Set i /a, b/; Parameter p(i) /a 1/; Scalar s /0/;\n"


def run(source):
    return GAMSRuntime().run_source(source)


class MissingSemicolonTest(unittest.TestCase):
    def test_a_declaration_cannot_run_into_a_statement(self):
        for source in [
            "Scalar demand\ndemand = 500;",
            "Scalar demand = 500;",
            "Set j\nj(i) = yes;",
            "Alias (i, k)\ns = 1;",
            "Parameter q(i) /a 1/\nq(i) = q(i) + 1;",
            "Parameter q\np(i)$(ord(i) > 1) = 2;",
            "Parameter q\np('a') = 2;",
            "Table t(i,i)\n   a b\na  1 2\ns=5;",
            "Positive Variable x(i)\nx.up(i) = 5;",
            "Equation e\ne.. 1 =l= s;",
            "Model m /all/\nm.optfile = 1;",
            "Acronym high\ns = high;",
            "File f\nf.pc = 5;",
            "option limrow = 0\ns = 2;",
            "abort$0 'no'\ns = 2;",
        ]:
            with self.subTest(source), self.assertRaisesRegex(ParseError, "missing ';' before"):
                parse_gams(BASE + source)

    def test_explanatory_text_stays_text(self):
        for source in [
            "Scalar demand total demand in tons / 500 /;",
            "Scalar q total (= sum) of s and p, r\n , t ;",
            "Scalar q units are $ per ton ... roughly / 2 /;",
            "Parameter q(i) text = here /a 1/;",
            "Scalar a2, b2;",
            "Scalar demand\ndisplay s;",
            "Set j the set p and s j2(i) a subset;",
        ]:
            with self.subTest(source):
                parse_gams(BASE + source)


class LocalTest(unittest.TestCase):
    def test_local_controls_a_set_anew(self):
        ctx = run("""
            Set h /l, k/; Parameter x(h) /l 1, k 2/, r(h), t(h); Scalar s;
            s = sum(h.local, x(h));
            r(h) = sum(h.local, x(h)) + x(h);
            loop(h, loop(h.local, t(h) = t(h) + 1); t(h) = t(h) * 10);
        """)
        self.assertEqual(ctx.params["s"].values[()], 3)
        self.assertEqual(ctx.params["r"].values, {("l",): 4, ("k",): 5})
        self.assertEqual(ctx.params["t"].values, {("l",): 11, ("k",): 20})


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


class MessageTest(unittest.TestCase):
    def test_parser_errors_use_words(self):
        with self.assertRaisesRegex(ParseError, r"expected '\)' but found ';'"):
            parse_gams("Scalar s; s = max(1, 2;")


class ApiDataTest(unittest.TestCase):
    def model(self):
        c = Container()
        i = Set(c, "i", records=["a", "b"])
        p = Parameter(c, "p", [i], records={"a": 3, "b": 5})
        x = Variable(c, "x", type="positive", domain=[i])
        z = Variable(c, "z")
        obj = Equation(c, "obj")
        obj.define(z == Sum(p[k] * 1 * x[k] for k in i))
        cap = Equation(c, "cap")
        cap.define(Sum(x[k] for k in i) <= 10)
        return c, i, p, x, Model(c, "m", sense="MAX", objective=z)

    def test_changed_data_reaches_the_next_solve(self):
        _, _, p, x, m = self.model()
        self.assertEqual(m.solve().objective_value, 50)
        p["a"] = 7
        self.assertEqual(m.solve().objective_value, 70)
        self.assertIn("7.0*v0", m.to_gams())
        x.up["a"] = 4
        x.set_upper("a", 2)
        x.up["a"] = 4
        self.assertAlmostEqual(m.solve().objective_value, 58)

    def test_data_assigned_from_data_is_not_watched(self):
        _, _, p, x, m = self.model()
        p["a"] = p["a"] * 2
        x.up["b"] = p["b"]
        extra = Equation(p.container, "extra")
        extra.define(x["a"] <= 4)
        self.assertAlmostEqual(m.solve().objective_value, 6 * 4 + 5 * 5)
        p["a"], p["b"] = 1, 2
        self.assertAlmostEqual(m.solve().objective_value, 1 * 4 + 2 * 5)

    def test_data_that_cannot_follow_raises(self):
        c, i, p, x, m = self.model()
        extra = Equation(c, "extra")
        extra.define(x["b"] <= math.sqrt(p["b"]))
        m.solve()
        p["b"] = 9
        with self.assertRaisesRegex(ModelError, "plain number"):
            m.solve()
        extra.define(x["b"] <= math.sqrt(p["b"]))
        self.assertAlmostEqual(m.solve().objective_value, 9 * 3 + 3 * 7)
        i.records.append("c")
        with self.assertRaisesRegex(ModelError, "define the equation again"):
            m.solve()


if __name__ == "__main__":
    unittest.main()
