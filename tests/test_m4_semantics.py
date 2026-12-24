"""M4: runtime semantics of whole programs, judged by the public GAMS User's Guide."""

import importlib.util
import math
import os
import tempfile
import unittest
from unittest import mock

from opengams import run_gams
from opengams.errors import EvaluationError, OpenGAMSError
from opengams.gdx.model import is_eps, is_na
from opengams.lang.runtime import GAMSRuntime
from opengams.reporting.listing import generate_listing
from opengams.solvers.registry import DEFAULT_REGISTRY
from opengams.studio.server import handle_export_request, handle_run_request

INF = math.inf


def run(source, **kw):
    return GAMSRuntime(**kw).run_source(source)


def tag(v):
    """A value as the name of its special value, or the number."""
    if v != v:
        return "NA" if is_na(v) else "UNDF"
    if v in (INF, -INF):
        return "INF" if v > 0 else "-INF"
    if v == 0:
        return "EPS" if is_eps(v) else 0.0
    return round(float(v), 9)


def value(ctx, name, *key):
    if name in ctx.params:
        return tag(ctx.params[name].values.get(key, 0.0))
    return tag(ctx.vars[name].level[key])


def labels(ctx, name):
    return [".".join(k) for k in ctx.sets[name].elements]


class Case(unittest.TestCase):
    def expect(self, ctx, **expected):
        self.assertEqual({k: value(ctx, k) for k in expected}, expected)


# ---------------------------------------------------------------------------
# 1. Extended range arithmetic (UG_Parameters, tables 11-15)
# ---------------------------------------------------------------------------

# classes: F finite, Z zero, E eps, P +inf, M -inf, N na, U undf
CLASSES = "FZEPMNU"
LITERAL = {"Z": "0", "E": "eps", "P": "inf", "M": "(-inf)", "N": "na", "U": "undf"}
SPECIAL = {"Z": 0.0, "E": "EPS", "P": "INF", "M": "-INF", "N": "NA", "U": "UNDF"}
# cells: f finite result, a/b that operand, 0 E P M N U, x execution error (GAMS: UNDF and an error),
# s/S infinity with the sign of the finite operand / the opposite sign, ? not judged
TABLES = {
    "+": ["faaPMNU", "b0EPMNU", "bEEPMNU", "PPPP0NU", "MMM0MNU", "NNNNNNU", "UUUUUUU"],
    "-": ["faaMPNU", "B0EMPNU", "BEEMPNU", "PPP0PNU", "MMMM0NU", "NNNNNNU", "UUUUUUU"],
    "*": ["f00sSNU", "000xxNU", "00ExxNU", "txxPMNU", "TxxMPNU", "NNNNNNU", "UUUUUUU"],
    # UNDF / 0 is not judged: "the resulting UNDF ... does not trigger additional error messages"
    "/": ["fxx00NU", "0xx00NU", "0xx00NU", "txxpmNU", "TxxmpNU", "NxxNNNU", "U??UUUU"],
}


def cell(code, fa, fb, op):
    """The expected tag for a table cell, with finite operands fa (left) and fb (right)."""
    if code == "f":
        return tag({"+": fa + fb, "-": fa - fb, "*": fa * fb, "/": fa / fb}[op])
    sign = lambda x: "INF" if x > 0 else "-INF"  # noqa: E731
    return {
        "a": lambda: tag(fa), "b": lambda: tag(fb), "B": lambda: tag(-fb), "0": lambda: 0.0, "E": lambda: "EPS",
        "P": lambda: "INF", "M": lambda: "-INF", "N": lambda: "NA", "U": lambda: "UNDF", "p": lambda: 1.0,
        "m": lambda: -1.0, "s": lambda: sign(fa), "S": lambda: sign(-fa), "t": lambda: sign(fb),
        "T": lambda: sign(-fb),
    }[code]()


def table_cells(op):
    for i, a in enumerate(CLASSES):
        for j, b in enumerate(CLASSES):
            code = TABLES[op][i][j]
            if code != "?":
                yield a, b, code


class SpecialValueTables(Case):
    FA, FB = 6.0, -3.0

    def outcome(self, source):
        try:
            return value(run("$onUndf\n" + source), "r")
        except EvaluationError as exc:
            self.assertEqual(exc.line, source.count("\n") + 2 - source.endswith("\n"), str(exc))
            return "error"
        except Exception as exc:  # an internal exception is always a failure
            return f"{type(exc).__name__}: {exc}"

    def check(self, ops, make):
        wrong = []
        for op in ops:
            for a, b, code in table_cells(op):
                la = LITERAL.get(a, f"({self.FA:g})")
                lb = LITERAL.get(b, f"({self.FB:g})")
                source = make(op, la, lb, a, b)
                if source is None:
                    continue
                want = "error" if code == "x" else cell(code, self.FA, self.FB, op)
                got = self.outcome(source)
                if got != want:
                    wrong.append(f"{a} {op} {b}: expected {want}, got {got}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_parameter_data(self):
        self.check(TABLES, lambda op, la, lb, *_: (
            f"Scalar a / {la.strip('()')} /, b / {lb.strip('()')} /, r;\nr = a {op} b;"))

    def test_literals(self):
        self.check(TABLES, lambda op, la, lb, *_: f"Scalar r;\nr = {la} {op} {lb};")

    def test_long_chain(self):
        # more than 4 operators of one chain take another path; "+ 0" keeps every value
        self.check(TABLES, lambda op, la, lb, *_: (
            f"Scalar a / {la.strip('()')} /, b / {lb.strip('()')} /, r;\nr = a {op} b + 0 + 0 + 0 + 0 + 0;"))

    def test_inside_sum(self):
        self.check(TABLES, lambda op, la, lb, *_: (
            f"Set i / i1 /; Parameter x(i) / i1 {la.strip('()')} /, y(i) / i1 {lb.strip('()')} /; Scalar r;\n"
            f"r = sum(i, x(i) {op} y(i));"))

    def test_inside_prod_smin_smax(self):
        def make(func):
            def source(op, la, lb, a, b):
                # prod, smin and smax of a single EPS are not documented
                code = TABLES[op][CLASSES.index(a)][CLASSES.index(b)]
                if {"E": True, "a": a == "E", "b": b == "E", "B": b == "E"}.get(code, False):
                    return None
                return (f"Set i / i1 /; Scalar a / {la.strip('()')} /, b / {lb.strip('()')} /, r;\n"
                        f"r = {func}(i, a {op} b);")
            return source

        for func in ("prod", "smin", "smax"):
            with self.subTest(func=func):
                self.check(TABLES, make(func))

    def test_sum_and_prod_fold_the_table(self):
        """sum adds and prod multiplies two records in turn."""
        for func, op in (("sum", "+"), ("prod", "*")):
            with self.subTest(func=func):
                self.check([op], lambda o, la, lb, a, b: None if func == "prod" and "E" in (a, b) else (
                    f"Set i / i1, i2 /; Parameter x(i) / i1 {la.strip('()')}, i2 {lb.strip('()')} /; Scalar r;\n"
                    f"r = {func}(i, x(i));"))

    def test_sum_driven_by_a_product_still_sees_special_values(self):
        head = "Set i / i1*i3 /; Parameter x(i) / i1 2 /, y(i) / i1 3, i2 inf /; Scalar r;\n"
        self.assertEqual(self.outcome(head + "r = sum(i, x(i) * y(i));"), "error")  # 0 * INF at i2
        head = head.replace("i2 inf", "i2 na")
        self.assertEqual(self.outcome(head + "r = sum(i, x(i) * y(i));"), "NA")

    # exponentiation: rows a in -4, 2.5, 0, EPS, INF, -INF, NA, UNDF; columns b as in table 15
    POWER_A = ["(-4)", "2.5", "0", "eps", "inf", "(-inf)", "na", "undf"]
    POWER_B = ["(-4)", "2.5", "0", "eps", "inf", "(-inf)", "na", "undf"]
    # "x": error. "n": the table says UNDF, the text says NA is sticky, so error, UNDF and NA all pass
    POWER = [
        ["x", "x", "x", "x", "x", "x", "n", "U"],
        [0.0256, 9.882117688, 1.0, 1.0, "x", "x", "N", "U"],
        ["x", 0.0, 1.0, 1.0, 0.0, "x", "N", "U"],
        ["x", "E", 1.0, 1.0, 0.0, "x", "N", "U"],
        [0.0, "P", 1.0, 1.0, "P", 0.0, "N", "U"],
        ["x", "x", "x", "x", "x", "x", "n", "U"],
        ["N", "N", "N", "N", "N", "N", "N", "U"],
        ["U", "U", "U", "U", "U", "U", "U", "U"],
    ]

    def power_cells(self, template):
        wrong = []
        names = {"N": "NA", "U": "UNDF", "P": "INF", "E": "EPS"}
        for a, row in zip(self.POWER_A, self.POWER):
            for b, want in zip(self.POWER_B, row):
                got = self.outcome(template(a.strip("()"), b.strip("()"), a, b))
                if want == "x":
                    ok = got == "error"
                elif want == "n":
                    ok = got in ("error", "UNDF", "NA")
                else:
                    want = names.get(want, want)
                    ok = got == want
                if not ok:
                    wrong.append(f"{a} ** {b}: expected {'error' if want == 'x' else want}, got {got}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_power_table_data(self):
        self.power_cells(lambda a, b, *_: f"Scalar a / {a} /, b / {b} /, r;\nr = a ** b;")

    def test_power_table_literals_and_chain(self):
        self.power_cells(lambda a, b, la, lb: f"Scalar r;\nr = {la} ** {lb};")
        self.power_cells(lambda a, b, la, lb: f"Scalar r;\nr = {la} ** {lb} + 0 + 0 + 0 + 0 + 0;")

    def test_table_16(self):
        """a ** b, power(a, b) and a / b for the documented selection."""
        rows = [  # a, b, a**b, power(a,b), a/b
            ("2", "2", 4.0, 4.0, 1.0), ("-2", "2", "error", 4.0, -1.0), ("2", "2.1", 4.28709385, "error", None),
            ("na", "2.5", "NA", "NA", "NA"), ("3", "0", 1.0, 1.0, "error"), ("inf", "2", "INF", "INF", "INF"),
            ("2", "inf", "error", "error", 0.0),
        ]
        wrong = []
        for a, b, *wants in rows:
            for expr, want in zip(("a ** b", "power(a, b)", "a / b"), wants):
                if want is None:
                    continue
                got = self.outcome(f"Scalar a / {a} /, b / {b} /, r;\nr = {expr};")
                if isinstance(want, float) and isinstance(got, float):
                    got, want = round(got, 6), round(want, 6)
                if got != want:
                    wrong.append(f"a={a} b={b} {expr}: expected {want}, got {got}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_min_max_abs_with_na_undf(self):
        ctx = run("$onUndf\nScalar a, b, c, d, e, f;\na = min(3, na); b = max(inf, na); c = min(na, undf);\n"
                  "d = abs(-inf); e = min(5, inf); f = max(5, -inf);")
        self.expect(ctx, a="NA", b="NA", c="UNDF", d="INF", e=5.0, f=5.0)
        ctx = run("Set i / i1*i3 /; Parameter p(i) / i1 4, i2 na, i3 -inf /; Scalar a, b;\n"
                  "a = smin(i, p(i)); b = smax(i, p(i));")
        self.expect(ctx, a="NA", b="NA")


# ---------------------------------------------------------------------------
# 2 and 3. EPS and exact truth
# ---------------------------------------------------------------------------


class Eps(Case):
    HEAD = "Set i / i1*i3 /; Scalar e / eps /; Parameter p(i) / i1 eps, i2 eps /;\n"

    def test_dollar_and_conditions(self):
        ctx = run(self.HEAD + """
Scalar a, b, c, d, n, m, w, k / eps /, l, g;  Set s(i), t(i);  Parameter q(i);
a = 1$e;  b = 1$(e*e);  c = 1$(e + 0);  d = 1$p('i1');
s(i)$p(i) = yes;  t(i) = p(i);
n = sum(i$p(i), 1);  m = sum(s, 1);  q(i)$p(i) = 5;
loop(i$p(i), l = l + 1);
if(e, g = 1);
while(k, w = w + 1; k = 0);
""")
        self.expect(ctx, a=1.0, b=1.0, c=1.0, d=1.0, n=2.0, m=2.0, l=2.0, g=1.0, w=1.0)
        self.assertEqual((labels(ctx, "s"), labels(ctx, "t")), (["i1", "i2"], ["i1", "i2"]))
        self.assertEqual(sorted(ctx.params["q"].values), [("i1",), ("i2",)])

    def test_sum_assignment_comparison_card(self):
        ctx = run(self.HEAD + """
Scalar s, sz, sd, one, cp, c1, c2, c3, c4, r;  Parameter z(i) / i1 eps, i3 0 /, q(i);
s = sum(i, p(i));  sz = sum(i, p(i) + 0);  sd = sum(i$p(i), p(i));  one = 1 + e - 1;
r = e;  q(i) = p(i);  cp = card(p) + 10*card(z) + 100*card(q);
c1 = e = 0;  c2 = e > 0;  c3 = e >= 0;  c4 = (5 > e) + 10*(5 > 0);
""")
        self.expect(ctx, s="EPS", sz="EPS", sd="EPS", one=0.0, r="EPS", cp=212.0, c1=1.0, c2=0.0, c3=1.0, c4=11.0)
        self.assertEqual([tag(v) for v in ctx.params["q"].values.values()], ["EPS", "EPS"])

    def test_gdx_roundtrip_put_display(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run(self.HEAD + """
Scalar back, n;  Parameter q(i);
execute_unload 'e.gdx', e, p;
execute_load 'e.gdx', back=e, q=p;
n = card(q);
file f / 'out.txt' /;  put f;  put e, q('i2');  putclose;
display e, p;
""", base_dir=tmp)
            with open(os.path.join(tmp, "out.txt")) as handle:
                self.assertEqual(handle.read().split(), ["EPS", "EPS"])
        self.expect(ctx, back="EPS", n=2.0)
        self.assertEqual([tag(v) for v in ctx.params["q"].values.values()], ["EPS", "EPS"])
        self.assertEqual(tag(ctx.displays[0].data), "EPS")
        self.assertEqual([tag(v) for v in ctx.displays[1].data.values()], ["EPS", "EPS"])
        self.assertIn("EPS", generate_listing(ctx))

    def test_equations(self):
        ctx = run(self.HEAD + """
Variables z, x(i);  Equations obj, bal(i);  Scalar rows;
x.lo(i) = 0;
obj..           z =e= sum(i, x(i)) + e*x('i1') + e;
bal(i)$p(i)..   x(i) + e =g= 2 + eps;
Model m / all /;  Solve m using lp min z;
rows = m.numequ;
""")
        self.expect(ctx, rows=3.0)
        self.assertEqual((value(ctx, "z"), value(ctx, "x", "i1"), value(ctx, "x", "i3")), (4.0, 2.0, 0.0))

    def test_truth_and_comparisons_are_exact(self):
        ctx = run("Scalar tiny / 1e-20 /, a, b, c, d;\n"
                  "a = 1$tiny;  b = (0.1 + 0.2 = 0.3);  c = (0.1 + 0.2 <> 0.3);  d = (tiny > 0) + 10*(1 + tiny = 1);")
        self.expect(ctx, a=1.0, b=0.0, c=1.0, d=11.0)

    def test_sums_accumulate_in_label_order(self):
        # labels enter as a1, a2, a3, so GAMS adds (1e16 - 1e16) + 1 = 1 whatever the set lists first
        ctx = run("""
Set order / a1, a2, a3 /, i / a3, a1, a2 /, k / k1 /, ik(i,k) / a3.k1, a1.k1, a2.k1 /;
Parameter p(i) / a1 1e16, a2 -1e16, a3 1 /, q(i,k);  q(i,k) = p(i);
Scalar s, sc, sq, sm, sl;
s = sum(i, p(i));  sc = sum(i$p(i), p(i));  sq = sum((i,k), q(i,k));  sm = sum(ik, q(ik));
loop(i, sl = sl + p(i));
""")
        self.expect(ctx, s=1.0, sc=1.0, sq=1.0, sm=1.0, sl=1.0)


# ---------------------------------------------------------------------------
# 4. Singleton sets (UG_SetDefinition "Singleton Sets", UG_DynamicSets)
# ---------------------------------------------------------------------------


class Singletons(Case):
    HEAD = "Set i / a, b, c /; Parameter n(i) / a 2, b 3, c 5 /;\nSingleton Set k(i) / b /, h(i) / a /;\n"

    def test_uncontrolled_use(self):
        ctx = run(self.HEAD + """
Scalar z1, z2, s, l, c;  Variable x(i);  Parameter r(i);
z1 = n(k);  z2 = n(k) + 100*n(h);  r(k) = 7;  x.fx(k) = 4;  x.l(h) = n(k) + n(h);
s = sum(k, n(k));  loop(k, l = l + n(k));  c = card(k);
""")
        self.expect(ctx, z1=3.0, z2=203.0, s=3.0, l=3.0, c=1.0)
        self.assertEqual(ctx.params["r"].values, {("b",): 7.0})
        self.assertEqual((ctx.vars["x"].lower[("b",)], ctx.vars["x"].upper[("b",)]), (4.0, 4.0))
        self.assertEqual(ctx.vars["x"].level[("a",)], 5.0)

    def test_empty_and_assignment_clears(self):
        ctx = run(self.HEAD + """
Scalar z, c, c2, s;  Singleton Set e(i);
z = 9;  z = n(e);  c = card(e);  s = 1 + sum(e, n(e));
k('c') = yes;  c2 = card(k);
h(i)$(n(i) > 100) = yes;
""")
        self.expect(ctx, z=0.0, c=0.0, c2=1.0, s=1.0)
        self.assertEqual((labels(ctx, "k"), labels(ctx, "h")), (["c"], []))

    def test_several_elements(self):
        for source in ("Set i / a, b /; Singleton Set s(i) / a, b /;",
                       "Set i / a, b /; Singleton Set s(i);\ns(i) = yes;"):
            with self.subTest(source=source), self.assertRaisesRegex(OpenGAMSError, "(?i)singleton"):
                run(source)
        ctx = run("Set i / a, b, c /; Singleton Set s(i) / c /;\noption strictSingleton = 0;\ns(i) = yes;")
        self.assertEqual(labels(ctx, "s"), ["a"])
        ctx = run("$offStrictSingleton\nSet i / a, b /; Singleton Set s(i) / b, a /;")
        self.assertEqual(len(labels(ctx, "s")), 1)
        with self.assertRaises(OpenGAMSError):
            run("$offStrictSingleton\n$onStrictSingleton\nSet i / a, b /; Singleton Set s(i) / a, b /;")

    def test_multidimensional(self):
        ctx = run("""
Set i / a, b /; Singleton Set l(i,i) / b.a /;  Parameter q(i,i) / a.b 1, b.a 6 /;  Scalar z, c;  Set m(i,i);
z = q(l);  c = card(l);  m(l) = yes;
""")
        self.expect(ctx, z=6.0, c=1.0)
        self.assertEqual(labels(ctx, "m"), ["b.a"])


# ---------------------------------------------------------------------------
# 5. Acronyms, the universe, set filters
# ---------------------------------------------------------------------------


class SetsAndAcronyms(Case):
    def test_acronyms_in_data_statements(self):
        ctx = run("Set i / a, b /;  Acronym mon, tue;\nParameter d(i) / a mon, b tue /;  Scalar s / tue /, c, e;\n"
                  "c = d('a') = mon;  e = s = tue;")
        self.expect(ctx, c=1.0, e=1.0)

    def test_acronyms(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run("""
Set i / a, b /;  Acronym mon, tue;  Parameter d(i);  Scalar s, same, diff, mv, back;
d('a') = mon;  d('b') = tue;  s = tue;  same = d('a') = mon;  diff = d('a') <> d('b');  mv = mapval(s);
file f / 'a.txt' /;  put f;  put d('a'), ' ', s;  putclose;
display s, d;
execute_unload 'a.gdx', d;
""", base_dir=tmp)
            with open(os.path.join(tmp, "a.txt")) as handle:
                self.assertEqual(handle.read().split(), ["mon", "tue"])
            listing = generate_listing(ctx)
            self.assertIn("mon", listing)
            self.assertIn("tue", listing)
            self.assertNotIn("e+301", listing.lower())
            try:
                again = run("Set i / a, b /; Parameter d(i);\nexecute_load 'a.gdx', d;\ndisplay d;", base_dir=tmp)
            except OpenGAMSError:
                pass  # refusing acronym values on read is acceptable; wrong numbers are not
            else:
                self.assertNotIn("e+301", generate_listing(again).lower())
        self.expect(ctx, same=1.0, diff=1.0)
        self.assertGreater(value(ctx, "mv"), 8.0)

    def test_alias_of_universe(self):
        ctx = run("Set i / a, b /, j / c /;  Alias (u, *);  Parameter p(u) / a 1, c 2 /;  Scalar s, n;\n"
                  "s = sum(u, p(u));  n = card(u);")
        self.expect(ctx, s=3.0, n=3.0)

    def test_sets_from_parameters_in_execute_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run("Set i / a, b, c /; Parameter p(i) / a 1, c eps /; Set s(i);\n"
                      "execute_unload 'p.gdx', p;\nexecute_load 'p.gdx', s=p;", base_dir=tmp)
        self.assertEqual(labels(ctx, "s"), ["a", "c"])

    FILTERS = """
Set i / i1*i3 /, j / j1*j2 /, sub(i) / i1, i3 /, inner(i) / i3 /, map(i,j) / i1.j1, i2.j2, i3.j2 /;
Set t / t1*t3 /, ts(t) / t2 /;  Parameter q(j) / j1 1, j2 10 /, v(t) / t1 1, t2 2, t3 4 /, w(i) / i1 1, i2 2, i3 4 /;
"""

    def test_set_filters_as_indices(self):
        ctx = run(self.FILTERS + """
Parameter x(i,j), y(i), z(t), lit(j);  Set k(i,j);  Scalar a, b, c, d;
x(sub(i),j) = 1;  k(map(i,j)) = yes;  y(i) = sum((map(i,j), t), q(j));
a = sum(sub(inner(i)), w(i));  b = sum(map(i,'j2'), w(i));  c = sum((map(sub(i),j)), q(j));
z(t) = 0;  z(t)$sum(ts, 1) = v(t);
d = sum(t, v(t)$ts(t));
""")
        self.assertEqual(sorted(ctx.params["x"].values), [("i1", "j1"), ("i1", "j2"), ("i3", "j1"), ("i3", "j2")])
        self.assertEqual(ctx.params["y"].values, {("i1",): 3.0, ("i2",): 30.0, ("i3",): 30.0})
        self.expect(ctx, a=4.0, b=6.0, c=11.0, d=2.0)
        self.assertEqual(labels(ctx, "k"), ["i1.j1", "i2.j2", "i3.j2"])

    def test_filter_then_control_the_filter_set(self):
        # eq(sub(i), ts(t)) declares indices through filters; ts must still be usable as an index afterwards
        ctx = run(self.FILTERS + """
Variables obj, x(i,t);  Equations o, eq(i,t);  Scalar rows, cols, total;
x.lo(i,t) = 0;
eq(sub(i), ts(t))..  x(i,t) =g= w(i) + v(t);
o..                  obj =e= sum((sub(i), ts(t)), x(i,t));
Model m / all /;  Solve m using lp min obj;
rows = m.numequ;  cols = m.numvar;  total = sum(ts, v(ts));
""")
        self.expect(ctx, rows=3.0, cols=3.0, total=2.0)
        self.assertEqual(value(ctx, "obj"), 9.0)

    def test_sameas_as_domain_and_self_domain(self):
        ctx = run("""
Set i / a, b, c /, j / b, c, d /;  Parameter p(i) / a 1, b 2, c 4 /, d(i,j);  d(i,j) = 1;
Scalar s1, s2, s3, n;  Set s(s) / x, y /;
s1 = sum(sameas(i,'b'), p(i));  s2 = sum(sameas(i,j), p(i) + d(i,j));  s3 = sum(sameas('c',i), p(i));
n = card(s);
""")
        self.expect(ctx, s1=2.0, s2=8.0, s3=4.0, n=2.0)


# ---------------------------------------------------------------------------
# 6. Domain taken from first use
# ---------------------------------------------------------------------------


class UndeclaredDomain(Case):
    def test_parameter_variable_equation(self):
        ctx = run("""
Set i / i1, i2 /;  Parameter p, q(i) / i1 3, i2 5 /;  Variable z, x;  Equations o, e;  Scalar s, n;
p('a','b') = 2;  s = p('a','b') + p('b','a');
x.lo(i) = 0;  e(i)..  x(i) =g= q(i);  o..  z =e= sum(i, x(i));
Model m / all /;  Solve m using lp min z;  n = m.numequ;
""")
        self.expect(ctx, s=2.0, n=3.0)
        self.assertEqual((value(ctx, "z"), value(ctx, "x", "i2")), (8.0, 5.0))

    def test_wrong_number_of_indices(self):
        sources = [
            "Parameter p;\np('a','b') = 1;\np('a') = 2;",
            "Scalar s;\ns('a') = 2;",
            "Variable x;\nx.l('a') = 1;\nx.l('a','b') = 2;",
            "Set i / a /; Parameter q(i);\nq('a','a') = 1;",
            "Set i / a /; Parameter q(i); Scalar s;\ns = q;",
            "Set i / a /; Variables z, x(i); Equation e(i);\ne(i).. z =e= x(i,i);\nModel m / all /; Solve m using lp min z;",
            "Set i / a /; Variables z, x(i); Equation e(i);\ne.. z =e= 1;",
        ]
        for source in sources:
            with self.subTest(source=source), self.assertRaises(EvaluationError):
                run(source)


# ---------------------------------------------------------------------------
# 7. Functions
# ---------------------------------------------------------------------------


class Functions(Case):
    def test_mapval(self):
        ctx = run("$onUndf\nScalar u / undf /, a, b, c, d, e, f, g;  Acronym acr;\n"
                  "a = mapval(3);  b = mapval(u);  c = mapval(na);  d = mapval(inf);  e = mapval(-inf);\n"
                  "f = mapval(eps);  g = mapval(acr);")
        self.expect(ctx, a=0.0, b=4.0, c=5.0, d=6.0, e=7.0, f=8.0)
        self.assertGreater(value(ctx, "g"), 8.0)

    def test_random(self):
        src = ("Set i / 1*200 /;  Parameter u(i), n(i), k(i);\n"
               "u(i) = uniform(2,3);  n(i) = normal(10,0.001);  k(i) = uniformInt(1,4);")
        one, two, three = run(src), run(src), run("option seed = 17;\n" + src)
        u = list(one.params["u"].values.values())
        self.assertEqual(len(u), 200)
        self.assertTrue(all(2 <= v <= 3 for v in u) and len(set(u)) > 190)
        self.assertTrue(all(9.9 < v < 10.1 for v in one.params["n"].values.values()))
        self.assertEqual(set(one.params["k"].values.values()), {1.0, 2.0, 3.0, 4.0})
        self.assertEqual(one.params["u"].values, two.params["u"].values)
        self.assertNotEqual(one.params["u"].values, three.params["u"].values)

    def test_system(self):
        ctx = run("Scalar t, a, b, c, el, h;  t = timeElapsed;  a = execError;  execError = 3;  b = execError;\n"
                  "execError = 0;  c = execError;  el = errorLevel;  h = heapSize;")
        self.expect(ctx, a=0.0, b=3.0, c=0.0, el=0.0)
        self.assertGreaterEqual(ctx.params["t"].get(()), 0.0)
        self.assertGreater(value(ctx, "h"), 0.0)

    def test_aggregates_over_empty_domains(self):
        ctx = run("Set i / a, b /, e(i);  Parameter p(i) / a 3, b -2 /;  Scalar lo, hi, pr, su, lo0, hi0, pr0;\n"
                  "lo = smin(i, p(i));  hi = smax(i, p(i));  pr = prod(i, p(i));\n"
                  "su = sum(e, p(e));  lo0 = smin(e, p(e));  hi0 = smax(e, p(e));  pr0 = prod(e, p(e));")
        self.expect(ctx, lo=-2.0, hi=3.0, pr=-6.0, su=0.0, lo0="INF", hi0="-INF", pr0=1.0)

    def test_numeric_text_and_logical(self):
        cases = {
            "centropy(2, 4, 0)": 2 * math.log(0.5), "centropy(2, 4)": 2 * math.log(0.5), "edist(3, 4)": 5.0,
            "frac(-2.5)": -0.5, "fact(5)": 120.0, "card('abc')": 3.0, "ord('abc', 2)": 98.0, "ord('abc')": 97.0,
            "bool_and(1, 0)": 0.0, "bool_or(1, 0)": 1.0, "bool_xor(1, 1)": 0.0, "bool_not(0)": 1.0,
            "rel_eq(1, 2)": 0.0,
            "rel_ne(1, 2)": 1.0, "rel_gt(2, 1)": 1.0, "rel_ge(2, 2)": 1.0, "rel_lt(2, 1)": 0.0,
            "rel_le(2, 2)": 1.0, "(1 imp 0)": 0.0, "(0 imp 1)": 1.0, "(0 eqv 0)": 1.0, "(1 eqv 0)": 0.0,
        }
        ctx = run("Scalar " + ", ".join(f"s{n}" for n in range(len(cases))) + ";\n"
                  + "\n".join(f"s{n} = {expr};" for n, expr in enumerate(cases)))
        got = {expr: value(ctx, f"s{n}") for n, expr in enumerate(cases)}
        self.assertEqual(got, {expr: tag(v) for expr, v in cases.items()})

    def test_bool_imp_eqv(self):
        ctx = run("Scalar a, b, c, d;\na = bool_imp(1, 0);  b = bool_imp(0, 0);  c = bool_eqv(0, 0);  d = bool_eqv(1, 0);")
        self.expect(ctx, a=0.0, b=1.0, c=1.0, d=0.0)

    def test_lengths_of_label_texts(self):
        ctx = run('Set i "my set" / abc "first one", de /;  Parameter a(i), b(i);  Scalar c;\n'
                  "a(i) = card(i.tl);  b(i) = card(i.te(i));  c = card(i.ts);")
        self.assertEqual(ctx.params["a"].values, {("abc",): 3.0, ("de",): 2.0})
        self.assertEqual(ctx.params["b"].values.get(("abc",)), 9.0)
        self.expect(ctx, c=6.0)


# ---------------------------------------------------------------------------
# 8. Attributes
# ---------------------------------------------------------------------------


class Attributes(Case):
    def test_set_attributes(self):
        ctx = run('Set i / 10 "ten", 200, 3000 /;  Parameter v(i), p(i), o(i), off(i), ln(i), f(i), l(i);\n'
                  "v(i) = i.val;  p(i) = i.pos;  o(i) = ord(i) + i.ord;  off(i) = i.off;  ln(i) = i.len;\n"
                  "f(i) = i.first;  l(i) = i.last;")
        get = lambda name: [ctx.params[name].values.get((k,), 0.0) for k in ("10", "200", "3000")]  # noqa: E731
        self.assertEqual(get("v"), [10, 200, 3000])
        self.assertEqual(get("p"), [1, 2, 3])
        self.assertEqual(get("o"), [2, 4, 6])
        self.assertEqual(get("off"), [0, 1, 2])
        self.assertEqual(get("ln"), [2, 3, 4])
        self.assertEqual((get("f"), get("l")), ([1, 0, 0], [0, 0, 1]))

    def test_tl_te_in_put(self):
        with tempfile.TemporaryDirectory() as tmp:
            run('Set i / Ab "text a", cD /;\nfile f / "t" /;  put f;  loop(i, put i.tl:0, "|", i.te(i):0, "|" /);',
                base_dir=tmp)
            with open(os.path.join(tmp, "t")) as handle:
                lines = handle.read().splitlines()
        self.assertEqual(lines[0], "Ab|text a|")
        self.assertTrue(lines[1].startswith("cD|"), lines[1])

    def test_variable_and_equation_fields(self):
        ctx = run("""
Set i / a, b /;  Variables z, x(i);  Equations e(i), o;
x.lo(i) = 1;  x.up(i) = 5;  x.l(i) = 2;  x.m('a') = 7;  x.scale(i) = 10;  e.scale('b') = 4;  e.l(i) = 3;  e.m(i) = 6;
Scalar r, l, m, lo, up, sc, es, el, em, c1, c2, c3, c4, c5;
r = x.range('a');  l = x.l('a');  m = x.m('a');  lo = x.lo('a');  up = x.up('a');  sc = x.scale('b');
es = e.scale('b') + 10*e.scale('a');  el = e.l('a');  em = e.m('b');
option kill = x.lo;  c1 = mapval(x.lo('a'));  c2 = x.up('a');
option clear = x;  c3 = x.up('a');  c4 = x.l('a') + x.m('a') + 100*x.scale('a');
Parameter p(i);  p(i) = 1;  option kill = p;  c5 = card(p);
""")
        self.expect(ctx, r=4.0, l=2.0, m=7.0, lo=1.0, up=5.0, sc=10.0, es=14.0, el=3.0, em=6.0,
                    c1=7.0, c2=5.0, c3="INF", c4=100.0, c5=0.0)

    LP = """
Variables z, x, y, w;  Equations o, c, d;
x.lo = 0;  y.lo = 0;  w.fx = 1;
o..  z =e= 2*x + 3*y + w;   c..  x + y =g= 4;   d..  x =l= {cap};
y.up = {yup};
Model m / all /;
"""
    ATTRS = ("solvestat modelstat objval objest resusd resgen iterusd numvar numequ numnz numinfes suminfes "
             "maxinfes nodusd numredef optcr optca reslim iterlim nodlim holdfixed solprint limrow limcol "
             "scaleopt prioropt tolproj tolinfeas tolopt domlim tolinfrep sysout workspace workfactor dictfile "
             "solvelink optfile savepoint").split()

    def reads(self, prefix):
        return "".join(f"{prefix}_{a} = m.{a};\n" for a in self.ATTRS)

    def declare(self, prefix):
        return "Scalar " + ", ".join(f"{prefix}_{a}" for a in self.ATTRS) + ";\n"

    def test_attributes_before_and_after_a_solve(self):
        ctx = run(self.LP.format(cap=3, yup=10) + self.declare("b") + self.declare("s") + self.reads("b")
                  + "Solve m using lp min z;\n" + self.reads("s"))
        got = {a: ctx.params[f"s_{a}"].get(()) for a in self.ATTRS}
        self.assertEqual(
            (got["solvestat"], got["modelstat"], got["objval"], got["numequ"], got["numvar"], got["numnz"],
             got["numinfes"], got["suminfes"], got["holdfixed"]),
            (1.0, 1.0, 10.0, 3.0, 4.0, 7.0, 0.0, 0.0, 0.0))
        self.assertGreater(got["resusd"], 0.0)
        self.assertGreater(got["resgen"], 0.0)
        self.assertGreaterEqual(got["iterusd"], 0.0)

    def test_holdfixed_drops_fixed_variables(self):
        ctx = run(self.LP.format(cap=3, yup=10) + "Scalar n, obj, h;\nm.holdfixed = 1;  h = m.holdfixed;\n"
                  "Solve m using lp min z;  n = m.numvar;  obj = m.objval;")
        self.expect(ctx, h=1.0, n=3.0, obj=10.0)

    def test_infeasible_solve(self):
        ctx = run(self.LP.format(cap=1, yup=1) + "Scalar ms, ss, ni, si;\n" + self.declare("b") + self.declare("s")
                  + self.reads("b") + "Solve m using lp min z;\n" + self.reads("s")  # every attribute stays readable
                  + "ms = m.modelstat;  ss = m.solvestat;  ni = m.numinfes;  si = m.suminfes;")
        self.assertIn(value(ctx, "ms"), (4.0, 19.0))
        self.assertEqual(value(ctx, "ss"), 1.0)
        for name in ("ni", "si"):
            got = value(ctx, name)
            self.assertTrue(got == "NA" or got != "UNDF" and got > 0, f"{name} = {got}")

    def test_result_attributes_are_assignable_and_unknown_ones_fail(self):
        ctx = run(self.LP.format(cap=3, yup=10) + "Scalar a, b, c, d;\nSolve m using lp min z;\n"
                  "m.solvestat = 4;  m.modelstat = 13;  m.numinfes = 2;  m.iterlim = 7;\n"
                  "a = m.solvestat;  b = m.modelstat;  c = m.numinfes;  d = m.iterlim;")
        self.expect(ctx, a=4.0, b=13.0, c=2.0, d=7.0)
        for tail in ("Scalar a;\na = m.nosuch;", "m.nosuch = 1;", "display m.nosuch;"):
            with self.subTest(tail=tail), self.assertRaisesRegex(EvaluationError, "(?i)attribute"):
                run(self.LP.format(cap=3, yup=10) + tail)

    def test_optfile_and_scaleopt_are_announced(self):
        ctx = run(self.LP.format(cap=3, yup=10) + "x.scale = 10;\nm.optfile = 1;  m.scaleopt = 1;\n"
                  "Solve m using lp min z;\nSolve m using lp min z;")
        log = "\n".join(ctx.log)
        self.assertIn("optfile", log)
        self.assertRegex(log, "(?i)scaleopt")


# ---------------------------------------------------------------------------
# 9. Solver names
# ---------------------------------------------------------------------------


class SolverMapping(Case):
    MODEL = ("Variables z, x; Equations o, e; o.. z =e= x; e.. x =e= 2; Model m / all /;\n"
             "option {kind} = {name};\nSolve m using {kind}{goal};\n")

    def sources(self):
        for kind in ("nlp", "qcp", "cns", "dnlp"):
            for name in ("conopt4", "knitro", "minos", "snopt"):
                yield kind, name, self.MODEL.format(kind=kind, name=name, goal="" if kind == "cns" else " min z")

    def test_without_ipopt_it_is_an_explicit_error(self):
        with mock.patch.object(DEFAULT_REGISTRY._solvers["ipopt"], "is_available", lambda: False):
            for kind, name, source in self.sources():
                with self.subTest(kind=kind, name=name), self.assertRaisesRegex(
                        OpenGAMSError, rf"{name}.*opengams\[ipopt\]"):
                    run(source)

    def test_with_ipopt_there_is_a_notice(self):
        ipopt = DEFAULT_REGISTRY._solvers["ipopt"]
        fake = DEFAULT_REGISTRY._solvers["auglag"].solve
        for kind, name, source in self.sources():
            with self.subTest(kind=kind, name=name), mock.patch.object(ipopt, "is_available", lambda: True), \
                    mock.patch.object(ipopt, "solve", fake), \
                    self.assertLogs("opengams.solvers.registry", "WARNING") as log:
                try:
                    ctx = run(source)
                except OpenGAMSError as exc:  # auglag, standing in for ipopt, does not solve CNS
                    self.assertEqual(kind, "cns", str(exc))
                else:
                    self.assertIn(name, ctx.solves[-1].result.message)
            self.assertIn(name, "\n".join(log.output))


# ---------------------------------------------------------------------------
# 10. Security
# ---------------------------------------------------------------------------


class Security(Case):
    def setUp(self):
        outside = tempfile.TemporaryDirectory(dir=os.path.expanduser("~"), prefix=".og-test-")
        base = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.addCleanup(base.cleanup)
        self.out, self.base = os.path.realpath(outside.name), os.path.realpath(base.name)

    def test_put_outside_the_working_directory(self):
        os.symlink(self.out, os.path.join(self.base, "link"))
        os.symlink(os.path.join(self.out, "target.txt"), os.path.join(self.base, "flink"))
        names = [os.path.join(self.out, "abs.txt"), os.path.relpath(os.path.join(self.out, "rel.txt"), self.base),
                 "link/sym.txt", "flink"]
        for name in names:
            sources = (f"file f / '{name}' /;\nput f;\nput 'x';\nputclose;",
                       f"file f / 'ok.txt' /;\nput f;\nput 'x';\nput_utility 'ren' / '{name}';\nput 'y';")
            for source in sources:
                with self.subTest(source=source), self.assertRaises(OpenGAMSError):
                    run(source, base_dir=self.base)
        # "link/.." is collapsed before the file is opened, so it stays inside
        run("file f / 'link/../up.txt' /;\nput f;\nput 'x';", base_dir=self.base)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "up.txt")))
        self.assertEqual(os.listdir(self.out), [])
        run(f"file f / '{os.path.join(self.out, 'abs.txt')}' /;\nput f;\nput 'x';", base_dir=self.base,
            allow_exec=True)
        self.assertEqual(os.listdir(self.out), ["abs.txt"])

    def test_put_utility_cannot_include_an_outside_file(self):
        secret = os.path.join(self.out, "secret.txt")
        with open(secret, "w") as handle:
            handle.write("secret\n")
        with self.assertRaises(OpenGAMSError):
            run(f"file f / 'ok.txt' /;\nput f;\nput_utility 'inc' / '{secret}';", base_dir=self.base)

    def test_nothing_written_without_file_io_or_in_check_mode(self):
        source = "file f / 'x.txt' /;\nput f;\nput 'x';\nputclose;\nScalar s;\ndisplay s;"
        with self.assertRaises(OpenGAMSError):
            run(source, base_dir=self.base, allow_file_io=False, allow_exec=True)
        run(source, base_dir=self.base, check_only=True)
        run("file f / 'y.txt' /;", base_dir=self.base, allow_file_io=False)
        self.assertEqual(os.listdir(self.base), [])

    def test_commands_refused(self):
        marker = os.path.join(self.base, "marker")
        head = "file f / 'ok.txt' /;\nput f;\n"
        sources = [head + f"put_utility '{kind}' / 'echo x > \"{marker}\"';"
                   for kind in ("shell", "exec", "shell.checkErrorLevel", "exec.checkErrorLevel")]
        sources += [f"execute 'echo x > \"{marker}\"';", f"execute.checkErrorLevel 'echo x > \"{marker}\"';"]
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaisesRegex(EvaluationError, "--allow-exec"):
                    run(source, base_dir=self.base)
                with self.assertRaises(OpenGAMSError):
                    run(source, base_dir=self.base, allow_exec=True, allow_file_io=False)
                for handler in (handle_run_request, handle_export_request):
                    for check_only in (False, True):
                        payload = {"source": source, "format": "json", "allow_exec": True, "allowExec": True,
                                   "allow_file_io": True, "check_only": check_only}
                        status, body = handler(payload)
                        if not check_only:
                            self.assertGreaterEqual(status, 400, body)
                            self.assertLess(status, 500, body)
                self.assertFalse(os.path.exists(marker))


# ---------------------------------------------------------------------------
# 11. Control flow
# ---------------------------------------------------------------------------


class ControlFlow(Case):
    def test_repeat_break_continue_nested(self):
        ctx = run("""
Set i / i1*i5 /, j / j1*j3 /;  Scalar n, r, a, w, k;
repeat( n = n + 1;  until n >= 3 );
repeat( r = r + 1;  continue$(r = 2);  break$(r = 5);  until 0 );
loop(i,
   continue$(ord(i) = 2);
   break$(ord(i) = 4);
   loop(j,  break$(ord(j) = 2);  a = a + 10;);
   a = a + 1;
);
while(1,  k = k + 1;  for(w = 1 to 10, if(w = 2, break));  break$(k = 3););
""")
        self.expect(ctx, n=3.0, r=5.0, a=22.0, k=3.0, w=2.0)

    def test_break_outside_a_loop(self):
        for source in ("break;", "Scalar s;\ncontinue;"):
            with self.subTest(source=source), self.assertRaises(EvaluationError):
                run(source)

    def test_loop_condition_is_evaluated_every_iteration(self):
        ctx = run("Set i / i1*i5 /;  Scalar go / 1 /, n;\nloop(i$go,  n = n + 1;  go$(n = 2) = 0;);")
        self.expect(ctx, n=2.0)

    def test_loop_on_solvestat(self):
        ctx = run("""
Set i / i1*i5 /;  Variables z, x;  Equations o;  x.lo = 1;  o.. z =e= x;  Model m / all /;  Scalar n;
m.solvestat = 0;
loop(i$(m.solvestat <> 1),  Solve m using lp min z;  n = n + 1;);
""")
        self.expect(ctx, n=1.0)

    def test_loop_order_follows_labels(self):
        ctx = run("Set all / a, b, c /, i / c, a, b /;  Parameter seen(all);  Alias (all, u);  Scalar n;\n"
                  "loop(i,  n = n + 1;  seen(u)$sameas(u,i) = n;);")
        self.assertEqual([ctx.params["seen"].values[(k,)] for k in "abc"], [1.0, 2.0, 3.0])

    def test_ord_and_lag_on_unordered_data_refused(self):
        head = "Set all / a, b, c /, i / c, a, b /;  Parameter p(i), q(i);  Scalar s;\n"
        for tail in ("p(i) = ord(i);", "p(i) = q(i-1);", "p(i) = q(i++1);", "loop(i, s = s + ord(i));"):
            with self.subTest(tail=tail), self.assertRaisesRegex(EvaluationError, "not ordered"):
                run(head + tail)


@unittest.skipUnless(importlib.util.find_spec("cyipopt"), "needs cyipopt")
class IPOPTTests(unittest.TestCase):
    def test_repeated_solves_are_identical(self):
        source = ("Set i /i1*i600/; Alias (i,j); Variable x(i), z; Equation e(i), o;\n"
                  "e(i).. sqr(x(i)) + 0.1*sum(j$(abs(ord(i)-ord(j)) le 3), x(j)) =e= 1 + 1/ord(i);\n"
                  "o.. z =e= sum(i, sqr(x(i) - 0.5)); x.l(i) = 1; Model m /all/; solve m using nlp minimizing z;\n")
        first, second = (run_gams(source, solver="ipopt").solves[0].result for _ in range(2))
        self.assertEqual((first.primal, first.iterations), (second.primal, second.iterations))


class RowTests(unittest.TestCase):
    def test_constants_cancel_before_rounding(self):
        """1 + (u - 1) keeps a tiny u, so that certification sees the same row as the solver."""
        ctx = run_gams("Variable x, z; Equation e; e.. z =e= 1 + (exp(x) - 1); x.fx = -40; Model m /all/;\n"
                       "solve m using nlp minimizing z;", check_only=True)
        row = ctx.solves[0].problem.equations[0]
        columns = {v.symbol: v.col for v in ctx.solves[0].problem.variables}
        point = [0.0, 0.0]
        point[columns["x"]] = -40.0
        self.assertAlmostEqual(-row.eval_residual(point)[0] / math.exp(-40.0), 1.0)


if __name__ == "__main__":
    unittest.main()
