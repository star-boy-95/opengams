"""Silent wrong results and missing GAMS features in the language and the Python API."""

import copy
import math
import unittest
import warnings

from opengams.api import Container, Equation, Model, Parameter, PyExpr, Set, Sum, Variable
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
            "Equation e\ne.. 1 =l= s;",
            "Equation e(i)\ne(i)$(ord(i) > 1).. 1 =l= s;",
            "Model m /all/\nm.optfile = 1;",
            "Acronym high\ns = high;",
            "File f\nf.pc = 5;",
            "abort$0 'no'\ns = 2;",
            "abort$0 'no' s=2;",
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
            "Parameter p(i) (USD) = price /a 3/;",
            "Parameter q(i) (1000 t) = supply / a 1 /;",
            "Parameter q(i) $ millions = 2020 base / a 1 /;",
            "Scalar x (USD) = price / 1 /;",
            "Scalar x [USD] = price / 1 /;",
            "Scalar x $ per ton = cost / 5 /;",
            "Scalar s $(USD) = price / 5 /;",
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
            "Alias (i, k)\ns = 1;",
            "Set j the set p and s j2(i) a subset;",
        ]:
            with self.subTest(source):
                run(BASE + source)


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
        shown = [d.data for d in run("Variable f; Binary Variable b; display f.lo, f.up, b.up, f.l;").displays]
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


class ApiDataTest(unittest.TestCase):
    def setUp(self):
        self.c = c = Container()
        self.i = Set(c, "i", records=["a", "b"])
        self.p = Parameter(c, "p", records=4)
        self.x = Variable(c, "x")
        self.e = Equation(c, "e")
        self.m = Model(c, "m", sense="MAX", objective=self.x)

    def solve(self, *messages):
        """The optimum; the solve must give exactly these warnings, at this file."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            value = self.m.solve().objective_value
        self.assertEqual(len(caught), len(messages), [str(w.message) for w in caught])
        for w, message in zip(caught, messages):
            self.assertIn(message, str(w.message))
            self.assertEqual(w.filename, __file__)
        return value

    def test_changed_data_is_told_once_and_not_used(self):
        q = Parameter(self.c, "q", [self.i], records={"a": 1, "b": 2})
        rows = Equation(self.c, "rows", [self.i])

        def define():
            self.e.define(self.x <= self.p * 2)
            for k in self.i:
                rows[k] = self.x <= 100 + Sum(q[j] for j in self.i)

        define()
        self.assertEqual(self.solve(), 8)
        self.p[()] = 9
        q["a"], q["b"] = 3, 4
        told = ("p changed from 4.0 to 9.0 after being read for equation 'e'", "q['a'] changed from 1.0 to 3.0")
        self.assertEqual(self.solve(*told), 8)
        define()
        self.assertEqual(self.solve(), 18)
        self.i.records.append("c")
        self.assertEqual(self.solve("The elements of set 'i' changed"), 18)

    def test_data_computed_from_itself_is_no_change(self):
        q = Parameter(self.c, "q", [self.i], records={"a": 1, "b": 2})
        for k in self.i:
            q[k] = 2 * q[k]
        for bound in (8, 16):
            self.p[()] = 2 * self.p[()]
            self.e.define(self.x <= self.p)
            self.assertEqual(self.solve(), bound)
        self.p[()] = 9
        self.assertEqual(self.solve("p changed from 16.0 to 9.0"), 16)

    def test_the_last_bound_or_level_written_counts(self):
        i = Set(self.c, "k", records=["NY", 2020])
        y = Variable(self.c, "y", "positive", [i])
        self.e.define(self.x == Sum(y[k] for k in i))
        for key in ("NY", 2020):
            y.set_upper(key, 2)
            y.up[key] = 4
        self.assertEqual(self.solve(), 8)
        self.assertEqual(y.l["NY"], 4)
        y.l["NY"] = 1
        self.assertEqual([v.initial for v in self.m.build_ir().variables if v.symbol == "y"], [1, 4])
        y.up["NY"] = 5
        y.set_upper("NY", 3)
        self.assertEqual(self.solve(), 7)
        y.fix("NY", 1)
        self.assertEqual(self.solve(), 5)
        y.up.update({"NY": 6}, extra=1)
        self.assertEqual((y.up.pop("NY"), y.up.pop("NY", None), "extra" in y.up, y.up.setdefault("Extra", 2)), (6, None, True, 1))
        self.assertEqual(copy.deepcopy(y.up), y.up)

    def test_only_reads_of_a_definition_count(self):
        self.e.define(self.x <= 5)
        for _ in range(1000):
            self.p[()]
        self.assertEqual(len(self.c._reads), 1)
        self.solve()
        self.p[()] = 9
        self.e.define(self.x <= 6)
        self.assertEqual(self.solve(), 6)

    def test_an_unrelated_read_changes_no_result(self):
        float(self.p[()])
        self.e.define(self.x <= 5)
        self.p[()] = 9
        self.assertEqual(self.solve("if it was built from the old data"), 5)

    def test_plain_numbers(self):
        value = self.p[()]
        self.assertIs(type(value), float)
        self.e.define(self.x <= value + math.sqrt(value))
        self.assertEqual(self.solve(), 6)
        other = Parameter(Container(), "q", records=7)
        self.e.define(self.x <= other[()])
        self.assertEqual(self.solve(), 7)
        q = Parameter(self.c, "q", [self.i], records={"a": 1e16, "b": 1})
        self.e.define(self.x <= sum([q["a"], q["b"], -1e16]))
        self.assertEqual(self.solve(), sum([1e16, 1.0, -1e16]))  # 1 from Python 3.12 on, which sums exactly

    def test_instances_and_bounds_can_be_edited(self):
        self.e.define(self.x <= self.p)
        self.e.instances[()] = self.x <= 2
        self.p[()] = 9
        self.assertEqual(self.solve(), 2)
        y = Variable(self.c, "y", "positive", [self.i])
        self.e.define(self.x == y["a"])
        Equation(self.c, "f").define(self.x <= 10)
        y.up |= {"a": 9}
        self.assertEqual(self.solve(), 9)
        del y.up["a"]
        self.assertEqual(self.solve(), 10)

    def test_sum_equals_the_chain_of_additions(self):
        x, y = self.x[()], Variable(self.c, "y")[()]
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
