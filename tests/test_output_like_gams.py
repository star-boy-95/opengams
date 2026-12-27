"""What programs show: display, listing, JSON, put files and exports, as the GAMS documentation describes them.

Expected blocks are copied from the examples of https://www.gams.com/latest/docs/; every class or test names its page.
Those made with 80 characters a line are run with ``pageWidth=80``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from opengams import context_to_dict, generate_listing, run_gams
from opengams.api import Container, Equation, Model, Set, Sum, Variable
from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile
from opengams.gdx.ogdx import context_to_ogdx_dict, export_symbol_csv, load_ogdx
from opengams.ir import export_names
from opengams.lang.put import format_number
from opengams.lang.runtime import ExecutionContext
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.studio.server import handle_export_request, handle_run_request

ROOT = Path(__file__).resolve().parent.parent


def shown(source: str, **args: str) -> str:
    """The displays of a program, as they are in its listing."""
    return generate_listing(run_gams(source, gams_args=args)).partition("E x e c u t i o n\n\n\n")[2].rstrip()


def put(source: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        run_gams(source, base_dir=folder)
        return Path(folder, "out.txt").read_text(encoding="utf-8")


def block(text: str) -> str:
    return text.strip("\n")


FOUR = """Set i   first index      / first, second /
    j   second index     / one, two, three /
    k   third index      / a, b /
    l   fourth index     / i, ii /  ;
Parameter
    x(i,j,k,l) a four dimensional structure /
               second.one.a.i      0.00013,   first .three.b.i       -6.3161
               first .one.b.i      5.63559,   second.two  .b.i    20000.00
               second.one.b.ii   -17.29948,   first .two  .b.ii      10.3457
               first .two.a.ii     0.02873,   second.one  .a.ii       1.0037
               second.two.a.ii        +inf,   first .two  .a.i       -2.9393
               first .one.a.ii     0.00000  /;
"""


class DisplayTest(unittest.TestCase):
    """UG_DisplayStatement."""

    maxDiff = None

    def test_kinds_of_symbols(self) -> None:
        text = shown("""Sets       s       / s1*s4 /
           t       / t5*t7 /
           st(s,t) / s1.t5, s1.t7, s2.t6, s3.t7, s4.t5 / ;
Parameters p(s)    / s1  0.33, s3  0.67 /
           q(t)    / t5  0.33, t7  0.67 / ;
Variable   v(s,t) ;
v.l(s,t) = p(s)*q(t);
display 'first a simple set', s, 'then a two-dimensional set', st, 'then a parameter', p,
        'then the activity level of a variable', v.l;
p(s)$(not p(s)) = EPS;
display p;""")
        self.assertEqual(text, block("""
----      8 first a simple set

----      8 SET s

s1,    s2,    s3,    s4


----      8 then a two-dimensional set

----      8 SET st

            t5          t6          t7

s1         YES                     YES
s2                     YES
s3                                 YES
s4         YES


----      8 then a parameter

----      8 PARAMETER p

s1 0.330,    s3 0.670


----      8 then the activity level of a variable

----      8 VARIABLE v.L

            t5          t7

s1       0.109       0.221
s3       0.221       0.449


----     11 PARAMETER p

s1 0.330,    s2   EPS,    s3 0.670,    s4   EPS
"""))

    def test_layouts_and_decimals_hold_from_their_place_in_the_program(self) -> None:
        """Also UG_OptionStatement, "Display Control"."""
        displays = shown(FOUR + """display x;
option decimals = 1; display x;
option x:5:3:1; display x;
option x:5:2:2; display x;
option x:0:1:1; display x;
option x:5:0:1; display x;
option x:5:0:2; display x;""").split("\n\n\n")
        expected = """
                  i          ii

one  .b       5.636
two  .a      -2.939       0.029
two  .b                  10.346
three.b      -6.316

INDEX 1 = second

                i          ii

one.a 1.300000E-4       1.004
one.b                 -17.299
two.a                    +INF
two.b   20000.000
=
                  i          ii

one  .b         5.6
two  .a        -2.9 2.873000E-2
two  .b                    10.3
three.b        -6.3

INDEX 1 = second

                i          ii

one.a 1.300000E-4         1.0
one.b                   -17.3
two.a                    +INF
two.b     20000.0
=
                         i          ii

first .one  .b     5.63559
first .two  .a    -2.93930     0.02873
first .two  .b                10.34570
first .three.b    -6.31610
second.one  .a     0.00013     1.00370
second.one  .b               -17.29948
second.two  .a                    +INF
second.two  .b 20000.00000
=
                     a.i        a.ii         b.i        b.ii

first .one                               5.63559
first .two      -2.93930     0.02873                10.34570
first .three                            -6.31610
second.one       0.00013     1.00370               -17.29948
second.two                      +INF 20000.00000
=
            i

b           6

INDEX 1 = first  INDEX 2 = two

            i          ii

a          -3 2.873000E-2
b                      10

INDEX 1 = first  INDEX 2 = three

            i

b          -6

INDEX 1 = second  INDEX 2 = one

            i          ii

a 1.300000E-4           1
b                     -17

INDEX 1 = second  INDEX 2 = two

            i          ii

a                    +INF
b       20000
=
first .one  .b.i      5.63559
first .two  .a.i     -2.93930
first .two  .a.ii     0.02873
first .two  .b.ii    10.34570
first .three.b.i     -6.31610
second.one  .a.i      0.00013
second.one  .a.ii     1.00370
second.one  .b.ii   -17.29948
second.two  .a.ii        +INF
second.two  .b.i  20000.00000
=
first .one  .b.i      5.63559,    first .two  .a.i     -2.93930
first .two  .a.ii     0.02873,    first .two  .b.ii    10.34570
first .three.b.i     -6.31610,    second.one  .a.i      0.00013
second.one  .a.ii     1.00370,    second.one  .b.ii   -17.29948
second.two  .a.ii        +INF,    second.two  .b.i  20000.00000
""".split("=\n")
        heads = ["INDEX 1 = first\n\n"] * 2 + [""] * 2 + ["INDEX 1 = first  INDEX 2 = one\n\n"] + [""] * 2
        self.assertEqual(len(displays), 7)
        for line, (display, table, head) in enumerate(zip(displays, expected, heads), start=13):
            title = f"----{line:7d} PARAMETER x  a four dimensional structure\n\n"
            self.assertEqual(display, title + head + table.strip("\n"))

    def test_width_of_columns(self) -> None:
        source = """Set i1 'South African cities' / Johannesburg, Cape_Town /
    j1 'other African cities' / Maputo, Dar_es_Salaam /
    f(i1,j1) 'direct flight connections' / Johannesburg.Maputo, Johannesburg.Dar_es_Salaam, Cape_Town.Maputo /;
display f; option dispWidth = 15; display f;"""
        self.assertEqual(shown(source), block("""
----      4 SET f  direct flight connections

                  Maputo  Dar_es_Sa~

Johannesburg         YES         YES
Cape_Town            YES


----      4 SET f  direct flight connections

                       Maputo    Dar_es_Salaam

Johannesburg              YES              YES
Cape_Town                 YES
"""))
        for width in (9, 32):
            with self.assertRaisesRegex(OpenGAMSError, "(?i)dispwidth"):
                run_gams(f"option dispWidth = {width};")

    def test_a_text_and_scalars_of_one_statement(self) -> None:
        self.assertEqual(shown("""Scalars x, y;
x = 7;
y = 10;
display$(x-y < 0) "display if x minus y is less than 0", x, y;"""), block("""
----      4 display if x minus y is less than 0
            PARAMETER x                    =        7.000
            PARAMETER y                    =       10.000
"""))

    def test_a_small_number_never_looks_like_zero(self) -> None:
        text = shown("""Set i /a, b, c, d, e/; Parameter p(i) /a 0.0004, b 1e-13, c -1e-300, d 0.0006, e 1e-3/, q(i,i) /a.a 1e-13/;
Scalar s /1e-13/, z /0/; display p, q, s, z; option decimals = 0; display p;""")
        self.assertIn("a 4.000000E-4,    b 1.00000E-13,    c -1.000E-300,    d 6.000000E-4,    e       0.001", text)
        self.assertIn("a 1.00000E-13", text)
        self.assertIn("PARAMETER s                    =  1.00000E-13", text)
        self.assertIn("PARAMETER z                    =        0.000", text)
        self.assertIn("e 1.000000E-3", text)

    def test_large_numbers_and_special_values(self) -> None:
        """Also UG_Parameters, "Extended Range Arithmetic"."""
        text = shown("""Set i /a, b, c, d, e, f, g, h/; Acronym later;
Parameter p(i) /a 1234567.891, b 12345678.912, c -123456789, d inf, e -inf, f na, g eps, h later/; display p;""")
        self.assertIn("a 1234567.891,    b 1.234568E+7,    c -1.23457E+8,    d        +INF,    e        -INF,    f          NA,"
                      "    g         EPS,    h       later", text)

    def test_entry_order_and_spelling_of_labels(self) -> None:
        """Also UG_OrderedSets: labels are in the order of their first occurrence."""
        source = """Set T / t1, t2, t10 /, City / Seattle, Boston /;
Parameter D(City,t), One(t), Three(City,t,t);
One(t) = 1; D(City,t) = 1; Three('seattle',t,t) = 1;
display 'x', one, D, THREE;"""
        text = shown(source)
        self.assertIn("----      4 PARAMETER One\n\nt1  1.000,    t2  1.000,    t10 1.000", text)
        self.assertIn("D\n\n                 t1          t2         t10\n\nSeattle       1.000       1.000       1.000\nBoston ", text)
        self.assertIn("Three\n\n                     t1          t2         t10\n\nSeattle.t1        1.000\n", text)
        text = shown("Set i / a, b /; Parameter r(i,*), s(*); r(i,'Zed') = 1; r(i,'Early') = 2; s(\"It's\") = 3; display r, s;")
        self.assertIn("r\n\n          Zed       Early\n\na       1.000       2.000\nb       1.000       2.000\n", text)
        self.assertIn("s\n\nIt's 3.000", text)

    def test_many_dimensions(self) -> None:
        text = shown("Set T / t1, t2, t10 /; Parameter Five(t,t,t,t,t); Five(t,t,t,t,t) = 2; display five;")
        self.assertIn("INDEX 1 = t2  INDEX 2 = t2\n\n               t2\n\nt2.t2       2.000\n\nINDEX 1 = t10", text)

    def test_nothing_to_show(self) -> None:
        """Also UG_DynamicSets."""
        text = shown("""Set i / a /, e(i); e(i) = no; Parameter p(i); p(i) = 0; Variable x(i); x.up(i) = inf;
display e, p, x.l, x.up;""")
        self.assertIn("SET e\n\n" + " " * 54 + "( EMPTY )", text)
        self.assertIn("PARAMETER p\n\n" + " " * 54 + "( ALL       0.000 )", text)
        self.assertIn("VARIABLE x.L\n\n" + " " * 54 + "( ALL       0.000 )", text)
        self.assertIn("VARIABLE x.UP\n\n" + " " * 54 + "( ALL        +INF )", text)

    def test_padded_labels(self) -> None:
        """UG_DynamicSets, UG_DollarControlOptions ($onEps), UG_OptionStatement (labels at 80 characters a line)."""
        self.assertIn("ink     ,    lipstick,    pen     ,    pencil", shown(
            "set item / dish, ink, lipstick, pen, pencil /, s(item) / ink, lipstick, pen, pencil /; display s;"))
        self.assertIn("one   EPS,    three EPS", shown(
            "Set i / one, two, three, four /; Parameter a(i) /\n$onEps\n one 0\n$offEps\n two 0\n three EPS /; Display a;"))
        self.assertIn("i1   1.000,    i2   1.000,    i3   2.000,    i4   3.000,    i5   5.000\n"
                      "i6   8.000,    i7  13.000,    i8  21.000,    i9  34.000,    i10 55.000", shown(
            "set i / i1*i10 /; parameter f(i) / i1 1 /; loop(i$(ord(i)>=2), f(i) = f(i-2) + f(i-1)); display f;", pageWidth="80"))

    def test_a_table_wider_than_the_page_continues_below(self) -> None:
        """UG_GamsCall, pageWidth."""
        text = shown("Set i /i1*i9/; Parameter p(i,i); p(i,i) = 1; display p;", pageWidth="80")
        self.assertLessEqual(max(map(len, text.split("\n"))), 80)
        self.assertEqual(len(re.findall(r"(?m)^i\d +1\.000$", text)) + len(re.findall(r"(?m)^i\d  +1\.000", text)), 18)

    def test_index_matching_and_permutations(self) -> None:
        """UG_OptionStatement, "Index Matching" and "Permutation of Sets and Parameters"."""
        text = shown("""Set h / h1*h4 /, i / i1,i2 /, j / j1,j2,j3 /, k / k1*k5 /,
    ij(i,j), ijk(i,j,k), kij(k,i,j), hijk_1(h,i,j,k), hijk_2(h,i,j,k);
Option ij(i:j), ijk(i,j:k), kij(k:i,j), hijk_1(h:ijk), hijk_2(h:i,j:k);
Option ij:0:0:1, ijk:0:0:1, kij:0:0:1, hijk_1:0:0:1, hijk_2:0:0:1;
Display ij, ijk, kij, hijk_1, hijk_2;""")
        for expected in ("ij\n\ni1.j1\ni2.j2\n", "ijk\n\ni1.j1.k1\ni1.j2.k2\ni1.j3.k3\ni2.j1.k4\ni2.j2.k5\n",
                         "kij\n\nk1.i1.j1\nk1.i1.j2\nk1.i1.j3\nk2.i2.j1\nk2.i2.j2\nk2.i2.j3\n",
                         "hijk_1\n\nh1.i1.j1.k1\nh2.i1.j2.k2\nh3.i1.j3.k3\nh4.i2.j1.k4\n",
                         "hijk_2\n\nh1.i1.j1.k1\nh1.i1.j2.k2\nh1.i1.j3.k3\nh2.i2.j1.k4\nh2.i2.j2.k5"):
            self.assertIn(f"SET {expected}", text)
        text = shown("""set i / i1*i3 /, p / p1*p6 /, pall(p,i,i), j / j1*j2 /, k / k1*k5 /;
option pall > i; option pall:0:0:1; display i, pall;
Parameter b(j,k) / j1.k3 1, j1.k5 2, j2.k1 3 /, pall_b(p,j,k);
option pall_b > b; option pall_b:0:1:2; display pall_b;""")
        self.assertIn("SET i\n\ni1,    i2,    i3\n", text)
        self.assertIn("\np3.i3.i3\np4.i1.i2\np4.i2.i3\np4.i3.i1\np5.i1.i3\n", text)
        self.assertIn("""
         j1.k3       j1.k5       j2.k1

p1           1           2           3
p2           1           3           2
p3           2           1           3
p4           2           3           1
p5           3           1           2
p6           3           2           1""", text)


ORDER = """Set T / t1, t2, t10 /, City / 'New York', Boston /; Alias (T,Tt);
Parameter Need(T) / t1 1, t2 2, t10 3 /;
Positive Variable X(City,T) 'shipped'; Variable Cost; Equation Total, Meet(T);
Total.. Cost =e= sum((City,T), X(City,T)); Meet(T).. sum(City, X(City,T)) =g= Need(T);
Model Ship / all /; X.lo('Boston',T) = 0.0001; X.l(City,T) = 1;
"""


class OrderAndSpellingTest(unittest.TestCase):
    """The listing, JSON, Studio, OGDX, GDX and put files agree: entry order, and the spelling of the first occurrence.

    UG_OrderedSets; UG_GAMSPrograms, "Case Sensitivity".
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.ctx = run_gams(ORDER + """solve ship using lp minimizing cost; display x.l;
execute_unload 'all.gdx'; file f / 'out.txt' /; put f; loop((city,t), put city.tl, t.tl /);""", base_dir=cls.folder.name)
        cls.listing = generate_listing(cls.ctx)

    def test_listing_of_a_solve(self) -> None:
        report = self.listing[self.listing.index("EQUATION  "):self.listing.index("E x e c")]
        names = re.findall(r"^(\w+(?:\(.*?\))?) .*\d", report, re.M)
        self.assertEqual(names, [
            "Total", "Meet(t1)", "Meet(t2)", "Meet(t10)", "Cost",
            *(f"X({city},{t})" for city in ("New York", "Boston") for t in ("t1", "t2", "t10"))])
        self.assertIn("1.0000000E-4", report)  # the lower bound
        self.assertRegex(self.listing, r"MODEL   Ship +OBJECTIVE  Cost\n")

    def test_json_and_studio(self) -> None:
        result = context_to_dict(self.ctx)
        self.assertEqual(list(result["parameters"]["Need"]["values"]), ["t1", "t2", "t10"])
        self.assertEqual(result["sets"]["City"]["elements"], ["New York", "Boston"])
        self.assertEqual(result["labels"], ["t1", "t2", "t10", "New York", "Boston"])
        self.assertIn(result["displays"][0]["text"], self.listing)
        variables = result["solves"][0]["variables"]
        self.assertEqual([v["name"] for v in variables][:4], ["Cost", "X(New York,t1)", "X(New York,t2)", "X(New York,t10)"])
        status, studio = handle_run_request({"source": ORDER + "solve ship using lp minimizing cost; display need;"})
        self.assertEqual(status, 200)
        self.assertIn('"Need"', json.dumps(studio))
        self.assertIn("t1  1.000,    t2  2.000,    t10 3.000", json.dumps(studio))

    def test_ogdx_and_csv(self) -> None:
        data = context_to_ogdx_dict(self.ctx)
        self.assertEqual([r["key"] for r in data["variables"]["X"]["records"]][:4],
                         [["New York", "t1"], ["New York", "t2"], ["New York", "t10"], ["Boston", "t1"]])
        self.assertEqual(data["parameters"]["Need"]["domain"], ["T"])
        self.assertEqual(export_symbol_csv(self.ctx, "need").split(), ["t,value", "t1,1.0", "t2,2.0", "t10,3.0"])
        path = Path(self.folder.name, "all.ogdx.json")
        path.write_text(json.dumps(data), encoding="utf-8")
        again = ExecutionContext()
        load_ogdx(again, path)
        self.assertEqual(again.params["need"].values, self.ctx.params["need"].values)
        self.assertEqual(again.vars["x"].level, self.ctx.vars["x"].level)

    def test_gdx_and_put(self) -> None:
        with GdxFile(Path(self.folder.name, "all.gdx")) as gdx:
            symbols = gdx.load_all()
        self.assertEqual([s.name for s in symbols.values()], ["T", "City", "Tt", "Need", "X", "Cost", "Total", "Meet"])
        self.assertEqual(symbols["x"].domain, ["City", "T"])
        self.assertEqual(list(symbols["need"].records), [("t1",), ("t2",), ("t10",)])
        self.assertEqual(Path(self.folder.name, "out.txt").read_text().split("\n")[2], "New York    t10")


class ExportTest(unittest.TestCase):
    """LP, MPS and .gms files with the names of the model."""

    MIXED = """Set i / Seattle, 'San-Diego', 'New York', e5 /, k / a_b, 'a-b', 'a b' /;
Free variable z, e3, Bounds; Positive variable X(i), y(k); Binary variable b(i);
Equation Obj, Cap(i), dem(k);
Obj.. z =e= sum(i, ord(i)*X(i) + 5*b(i)) + sum(k, ord(k)*y(k)) + e3 + 2*Bounds;
Cap(i).. X(i) + 9*b(i) =g= ord(i); dem(k).. y(k) + e3 =g= 1; e3.lo = 0; Bounds.lo = -5;
Model m / all /; solve m using mip min z;"""

    def test_lp_and_mps_files(self) -> None:
        """T_CONVERT names the single variables x(seattle) as well."""
        ctx = run_gams(self.MIXED)
        problem = ctx.solves[0].problem
        lp, mps = export_cplex_lp(problem, ctx.full_name), export_mps(problem, ctx.full_name)
        self.assertIn(" Cap(Seattle): 1.0 X(Seattle) + 9.0 b(Seattle) >= 1.0", lp)
        for line in ("\\ X(San_Diego) = X(San-Diego)", "\\ _e3 = e3", "\\ _Bounds = Bounds", "\\ y(a_b)_2 = y(a-b)", "\\ y(a_b)_3 = y(a b)"):
            self.assertIn(line + "\n", lp)
        self.assertIn("* X(New_York) = X(New York)\n", mps)
        self.assertNotIn("* X(San-Diego)", mps)
        self.assertIn(" G  Cap(San-Diego)\n", mps)
        for kind, text in (("lp", lp), ("mps", mps)):
            status, answer = handle_export_request({"source": self.MIXED, "format": kind})
            self.assertEqual((status, answer["content"]), (200, text))
        try:
            import highspy
        except ImportError:
            return
        with tempfile.TemporaryDirectory() as folder:
            for kind, text in (("lp", lp), ("mps", mps)):
                path = Path(folder, f"m.{kind}")
                path.write_text(text, encoding="utf-8")
                solver = highspy.Highs()
                solver.setOptionValue("output_flag", False)
                self.assertEqual(solver.readModel(str(path)), highspy.HighsStatus.kOk)
                solver.run()
                self.assertAlmostEqual(solver.getObjectiveValue(), ctx.solves[0].result.objective_value)

    def test_names_in_files_are_distinct(self) -> None:
        self.assertEqual(export_names(["x(a,b)", "x(a,b)", "X-1", "x_1", "OBJ"], lambda name: name.replace("-", "_"), ["obj"]),
                         (["x(a,b)", "x(a,b)_2", "X_1_2", "x_1", "OBJ_2"], ["x(a,b)_2 = x(a,b)", "X_1_2 = X-1", "OBJ_2 = OBJ"]))

    @staticmethod
    def model(names: str = "x") -> Model:
        c = Container()
        i = Set(c, "i", records=["seattle", "san-diego", "new york", "it's"])
        x, z = Variable(c, names, "positive", [i]), Variable(c, "z")
        supply, total = Equation(c, "supply", [i]), Equation(c, "total")
        for n, label in enumerate(i):
            supply[label] = x[label] >= n + 1
        x.set_lower("it's", 7)
        total.define(z == Sum(x[label] for label in i))
        return Model(c, "m", problem="LP", sense="MIN", objective=z)

    def test_gms_file(self) -> None:
        """UG_GAMSPrograms (identifiers, reserved words), UG_Equations (an equation has no label of its own)."""
        text = self.model().to_gams()
        self.assertIn("   x(*)\n", text)
        self.assertIn('x.lo("it\'s") = 7.0;', text)
        self.assertIn("supply_san_diego..  x('san-diego') =g= 2.0 ;", text)
        self.assertIn("* supply_san_diego = supply(san-diego)\n", text)
        self.assertNotRegex(text, r"\b[vr]\d\b")
        self.assertAlmostEqual(run_gams(text).solves[0].result.objective_value, 13)
        for name, changed in (("free", "free_"), ("i", "i_2"), ("two words", "two_words")):
            text = self.model(name).to_gams()
            self.assertIn(f"* {changed} = {name}\n", text)
            self.assertAlmostEqual(run_gams(text).solves[0].result.objective_value, 13)


class RefusedTest(unittest.TestCase):
    """Valid programs that were refused."""

    def test_loops_have_no_limit_of_their_own(self) -> None:
        """UG_OptionStatement and UG_GamsCall, forLim: the default is no limit."""
        for loop in ("while(n < 100001, n = n + 1)", "repeat(n = n + 1; until n > 100000)", "for(k = 1 to 100001, n = n + 1)"):
            self.assertEqual(run_gams(f"Scalar n /0/, k; {loop};").params["n"].values[()], 100001)
            with self.assertRaisesRegex(OpenGAMSError, "(?i)forLim"):
                run_gams(f"Scalar n /0/, k; option forLim = 9; {loop};")
            with self.assertRaisesRegex(OpenGAMSError, "(?i)forLim"):
                run_gams(f"Scalar n /0/, k; {loop};", gams_args={"forLim": "9"})

    @unittest.skipIf(sys.platform == "win32", "sends SIGINT")
    def test_an_endless_loop_can_be_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "endless.gms").write_text(
                "Scalar n /0/; file f / 'started.txt' /; put f 'x'; putclose f; while(1, n = n + 1);", encoding="utf-8")
            run = subprocess.Popen([sys.executable, "-m", "opengams", "run", "endless.gms"], cwd=folder, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(ROOT)})
            try:
                deadline = time.monotonic() + 60
                while not Path(folder, "started.txt").exists() and run.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                time.sleep(0.3)
                self.assertIsNone(run.poll())
                run.send_signal(signal.SIGINT)
                run.communicate(timeout=30)
                self.assertNotEqual(run.returncode, 0)
            finally:
                run.kill()
                run.wait()

    def test_studio_stops_an_endless_loop(self) -> None:
        """Nobody can press Ctrl-C there."""
        _, answer = handle_run_request({"source": "Scalar n /0/; while(1, n = n + 1);"})
        self.assertIn("forlim", json.dumps(answer).lower())

    def test_offorder(self) -> None:
        """UG_DollarControlOptions, $offOrder; UG_OrderedSets, "Ordered and Unordered Sets"."""
        program = """$offOrder
Set t1 / 1987, 1988, 1989, 1990, 1991 /, t2 / 1983, 1984, 1985, 1986, 1987 /;
Parameter p(t2), q(t2);
p(t2) = ord(t2); q(t2) = p(t2-1);
"""
        text = shown(program + "display p, q;")
        self.assertIn("1987 1.000,    1983 2.000,    1984 3.000,    1985 4.000,    1986 5.000", text)
        self.assertIn("1983 1.000,    1984 2.000,    1985 3.000,    1986 4.000", text)
        for refused in ("p(t2) = ord(t2);", "q(t2) = p(t2-1);"):
            with self.assertRaisesRegex(OpenGAMSError, "not ordered"):
                run_gams(f"{program}$onOrder\n{refused}")

    def test_names_with_labels(self) -> None:
        """UG_Put, .tn."""
        self.assertEqual(put("""Set m / blast-furn, openhearth /, i / ahmsa, sicartsa, fundidora /;
Parameter k(m,i) / blast-furn.ahmsa 3.25, blast-furn.fundidora 1.40, openhearth.fundidora 0.85 /;
File out / out.txt /; put out;
loop((m,i)$k(m,i), put k.tn(m,i), @30 '=' k(m,i) /;);"""), """k('blast-furn','ahmsa')      =        3.25
k('blast-furn','fundidora')  =        1.40
k('openhearth','fundidora')  =        0.85
""")

    def test_status_texts(self) -> None:
        """UG_Put, "Numeric Items: Model Attributes"."""
        self.assertEqual(put("""Variable z; Equation e; e.. z =g= 1; Model m / all /; solve m using lp min z;
File out / out.txt /; put out m.tmodstat / m.tsolstat /;"""), "1 Optimal\n1 Normal Completion\n")

    def test_missing_texts_of_elements(self) -> None:
        """UG_Put, .tf."""
        text = "Set i / i1 Seattle, i2 /, j / a /; File out / out.txt /; put out; {} loop((i,j), put i.tl, i.te(i) /);"
        for fill, last in ((0, "i2"), (2, "i2          i2")):
            self.assertEqual(put(text.format(f"out.tf = {fill};")).split("\n")[:2], ["i1          Seattle", last])

    def test_numbers_as_short_as_possible(self) -> None:
        """UG_Put, .nr: the last line of the table of examples."""
        self.assertEqual([format_number(value, 18, 0, 4, 0) for value in (1.2345678901e14, 3.141592653589793, 1.234567e-4, 1.234567e-13)],
                         ["123456789010000", "3.141592653589793", "1.234567E-4", "1.234567E-13"])

    def test_clearing_a_page_and_its_number(self) -> None:
        """UG_Put, putClear and system.page."""
        text = put("File out / out.txt /; out.ps = 5; put out; puttl 'title' /; putclear; puttl 'p. ' system.page /; put 'a' / #4 'b' / 'c';")
        self.assertNotIn("title", text)
        self.assertIn("p. 1", text)


if __name__ == "__main__":
    unittest.main()
