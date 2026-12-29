"""What programs show: display, listing, JSON, put files and exports, as the GAMS documentation describes them.

Expected blocks are copied from the examples of https://www.gams.com/latest/docs/; every class or test names its page.
Those made with 80 characters a line are run with ``pageWidth=80``.
"""

from __future__ import annotations

import ast
import csv
import importlib.util
import io
import itertools
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from opengams import context_to_dict, generate_listing, run_gams
from opengams.api import Container, Equation, Model, Set, Sum, Variable, log
from opengams.errors import EvaluationError, ModelError, OpenGAMSError
from opengams.gdx.binary import GdxFile
from opengams.gdx.model import fold_label
from opengams.gdx.ogdx import context_to_ogdx_dict, export_symbol_csv, load_ogdx
from opengams.ir import ModelStatus, export_names
from opengams.lang.put import format_number
from opengams.lang.runtime import ExecutionContext
from opengams.reporting.listing import MODEL_STATUS_LABELS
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
        text = shown("""Set i /a, b, c, d, e/; Parameter p(i) /a 0.0004, b 1e-13, c -1e-270, d 0.0006, e 1e-3/, q(i,i) /a.a 1e-13/;
Scalar s /1e-13/, z /0/; display p, q, s, z; option decimals = 0; display p;""")
        self.assertIn("a 4.000000E-4,    b 1.00000E-13,    c -1.000E-270,    d 6.000000E-4,    e       0.001", text)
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
        text = shown("""Parameter r(*); r('beta') = 1; Variable x(*) / Zeta.l 1, alpha.up 5 /;
r('gamma') = 1; Set k / gamma, zeta, delta /; r(k) = 2; display r;""")  # labels of initial values count, too
        self.assertIn("r\n\nbeta  1.000,    Zeta  2.000,    gamma 2.000,    delta 2.000", text)
        text = shown("Set i / a, b /; Parameter r(i,*), s(*); r(i,'Zed') = 1; r(i,'Early') = 2; s(\"It's\") = 3; display r, s;")
        self.assertIn("r\n\n          Zed       Early\n\na       1.000       2.000\nb       1.000       2.000\n", text)
        self.assertIn("s\n\nIt's 3.000", text)

    def test_many_dimensions(self) -> None:
        text = shown("Set T / t1, t2, t10 /; Parameter Five(t,t,t,t,t); Five(t,t,t,t,t) = 2; display five;")
        self.assertIn("INDEX 1 = t2  INDEX 2 = t2\n\n               t2\n\nt2.t2       2.000\n\nINDEX 1 = t10", text)

    def test_derived_attributes(self) -> None:
        """UG_Variables: "the default for range (which won't be displayed) is +inf", so the 0 of a fixed variable is shown."""
        program = """Set i / 1*3 /; Free variable x(i); Positive variable p(i); Binary variable b(i); Equation e(i), g(i);
e(i).. x(i) =e= 0; g(i).. x(i) =g= 0;
x.fx('2') = 2; p.up(i) = 5; p.l('1') = 5; p.l('2') = 7; b.fx('3') = 1; x.up('3') = 4; x.l('3') = 5; g.l('2') = -3; e.up('1') = 2;
"""
        for name, expected in {
            "x.range": "2 0.000", "p.range": "1 5.000,    2 5.000,    3 5.000", "b.range": "3 0.000",
            "x.slack": "2 0.000,    3 0.000", "p.slack": " " * 54 + "( ALL       0.000 )", "p.slacklo": "1 5.000,    2 7.000",
            "p.slackup": "1 0.000,    2 0.000,    3 5.000", "x.slackup": "2 0.000,    3 0.000", "x.slacklo": "2 0.000",
            "x.infeas": "3 1.000", "p.infeas": "2 2.000", "e.range": "1 2.000", "g.infeas": "2 3.000",
        }.items():
            with self.subTest(name):
                self.assertEqual(shown(f"{program}display {name};").split("\n", 2)[2], expected)

    def test_fixed_values(self) -> None:
        """UG_Variables, .fx: a variable that is not fixed has none."""
        text = shown("Set i / 1*2 /; Variable x(i), y; display x.fx, y.fx; x.fx('2') = 0; y.fx = 3; display x.fx, y.fx;")
        empty = "\n\n" + " " * 54 + "( EMPTY )"
        self.assertEqual(text.split("\n\n\n"), [
            f"----      1 VARIABLE x.fx{empty}", f"----      1 VARIABLE y.fx{empty}", "----      1 VARIABLE x.fx\n\n2 0.000",
            "----      1 VARIABLE y.fx                  =        3.000"])

    def test_a_long_acronym_in_a_table(self) -> None:
        text = shown("""Acronym InteriorPointMethod, Simplex; Set i / a, bb /, j / x, y /;
Parameter p(i,j); p('a',j) = InteriorPointMethod; p('bb','y') = Simplex; p('bb','x') = 1; Scalar s; s = InteriorPointMethod;
display p, s;""")
        self.assertIn(block("""
                     x                   y

a  interiorpointmethod interiorpointmethod
bb               1.000             simplex
"""), text)
        self.assertIn("= interiorpointmethod", text)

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

    def test_a_product_is_made_as_far_as_it_is_matched(self) -> None:
        """UG_OptionStatement, "Index Matching": hijk_1(i,j:k). The whole product would have 10^10 elements."""
        ctx = run_gams("Set i / i1*i100000 /, j / j1*j100000 /, k / k1*k3 /, ijk(i,j,k); option ijk(i,j:k);")
        self.assertEqual(ctx.sets["ijk"].elements, [("i1", f"j{n}", f"k{n}") for n in (1, 2, 3)])

    def test_only_permutations_of_the_same_indices(self) -> None:
        """UG_OptionStatement, "Permutation of Sets and Parameters"."""
        declared = """Set i / i1, i2 /, k / k1, k2 /, n / n1*n9 /, sub(k) / k1 /, ijk(i,i,k) / i1.i1.k1 /, pk(n,i,k) / n1.i1.k1 /,
two(i,k) / i1.k1 /, few(n,k,k) / n9.k1.k1 /; Parameter a(k) / k1 1 /, m(i,k) / i1.k1 1 /, b(n,k) / n9.k1 1 /, s / 1 /; {}"""
        for refused in ("ijk > sub", "pk > sub", "two > k", "b > sub", "few > a", "a > s", "s > a", "few > two", "two > two"):
            with self.subTest(refused), self.assertRaisesRegex(OpenGAMSError, "lists permutations"):
                run_gams(declared.format(f"option {refused};"))
        for shape in ("n,*,*", "n,*,i", "n,i,*", "*,i,i"):  # a position over * takes any label
            ctx = run_gams(f"Set i / i1, i2 /, n / n1*n9 /, all({shape}); option all > i;")
            self.assertEqual(len(ctx.sets["all"].elements), 4)
        ctx = run_gams(declared.format("option few > sub, b > a;"))
        self.assertEqual(ctx.sets["few"].elements, [("n1", "k1", "k1")])
        self.assertEqual(ctx.params["b"].values, {("n1", "k1"): 1})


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

    def test_the_first_occurrence_counts(self) -> None:
        """UG_OrderedSets: the entry order is the order in which labels first appear; UG_GAMSPrograms: so is their spelling."""
        for program, expected in {
            "Parameter P(*); P('ZeD') = 2; Set i / A, zed /; P('a') = 1; display i, P;": ["ZeD,    A", "ZeD 2.000,    A   1.000"],
            "Parameter P(*) / A 1, B 0, C 3 /; Set i / a, b, c /; display i;": ["A,    B,    C"],
            "Parameter P(*); Set i / A, zed /; P('ZED') = 2; P('new') = 1; Set j / Last, New /; display j;": ["new ,    Last"],
            "display 'Total'; Set i / a, total /; Parameter P(i); P('Total') = 1; display i;": ["a    ,    total"],
            "Parameter P(*); P('It''s') = 2; P('b') = 1; Set i / b, \"it's\" /; display i;": ["It's,    b"],
            "Parameter P(*); Set i / A /; P('B') = 1; Set j / b, c /; P('C') = 1; display j;": ["B,    c"],
        }.items():
            with self.subTest(program):
                text = shown(program)
                for line in expected:
                    self.assertIn(f"\n\n{line}", text)
        program = "Parameter P(*); P('ZeD') = 2; Set i / A, zed /; Parameter q(i); q(i) = 1; "
        self.assertEqual(put(program + "File f / out.txt /; put f; loop(i, put i.tl:0 ' ');"), "ZeD A\n")
        self.assertEqual(list(context_to_dict(run_gams(program))["parameters"]["q"]["values"]), ["ZeD", "A"])
        self.assertEqual(context_to_dict(run_gams(program))["labels"], ["ZeD", "A"])
        self.assertEqual(context_to_dict(run_gams(program))["sets"]["i"]["elements"], ["ZeD", "A"])
        with tempfile.TemporaryDirectory() as folder:
            run_gams(program + "\n$gdxout b.gdx\n$unload i\n$gdxout\nexecute_unload 'a.gdx', i, q;", base_dir=folder)
            for name in ("a.gdx", "b.gdx"):
                with GdxFile(Path(folder, name)) as gdx:
                    self.assertEqual(list(gdx.load_all()["i"].records), [("ZeD",), ("A",)])

    def test_texts_are_no_labels(self) -> None:
        """UG_OrderedSets: a label in a reference counts, and ord and lags are refused where it changes the order of a set."""
        source = """Parameter P(*); Variable x(*); Set j / 1 /; %s Set i / a, total, b /;
Parameter q(i), lag(i); P('Total') = 1;
q(i) = ord(i); lag(i) = q(i-1); display i;"""
        for before in ("loop(j, display 'Total';);", "if((1), abort$0 'Total';);", "P(j)$sameas(j,'Total') = 3;",
                       "File f; if((card(j) = 0), put f 'Total' /;);", "Scalar s ('Total') / 1 /;"):
            with self.subTest(before):
                ctx = run_gams(source % before)
                self.assertEqual(ctx.params["q"].values, {("a",): 1, ("total",): 2, ("b",): 3})
                self.assertEqual(ctx.params["lag"].values, {("total",): 1, ("b",): 2})
                self.assertIn("\na    ,    total,    b", generate_listing(ctx))
        for before in ("P('Total') = 3;", "x.fx('total') = 1;", "if(0, P('total') = 1;);"):
            with self.subTest(before):
                with self.assertRaisesRegex(EvaluationError, "ord.i.: set 'i' is not ordered"):
                    run_gams(source % before)
                ctx = run_gams("$offOrder\n" + source % before)
                self.assertEqual(ctx.params["q"].values, {("total",): 1, ("a",): 2, ("b",): 3})

    def test_keys_that_look_the_same(self) -> None:
        """Labels may contain the dots and commas that join them (UG_SetDefinition, "Elements")."""
        ctx = run_gams("""Set i / x, a, 'a.b', 'a,b' /, j / x, 'b.c', c, 'b,c' /, ij(i,j); ij(i,j) = yes;
Parameter p(i,j); p(i,j) = ord(i) * 10 + ord(j); Variable z, X(i,j); Equation e(i,j), o; e(i,j).. X(i,j) =g= p(i,j);
o.. z =e= sum(ij, X(ij)); Model m / all /; solve m using lp min z; display p, ij;""")
        result = context_to_dict(ctx)
        values = result["parameters"]["p"]["values"]
        self.assertEqual(len(values), 16)
        self.assertEqual((values["'a'.'b.c'"], values["'a.b'.'c'"], values["x.x"], values["a.x"]), (22, 33, 11, 21))
        for names in (result["sets"]["ij"]["elements"], result["displays"][0]["data"], result["displays"][1]["data"]):
            self.assertEqual(sorted(names), sorted(values))
        for kind in ("variables", "equations"):
            names = [row["name"] for row in result["solves"][0][kind]]
            self.assertEqual(len(set(names)), 17)
        self.assertIn("e('a','b,c')", names)
        self.assertIn("e(x,x)", names)
        self.assertIn("\nX('a,b','c') ", generate_listing(ctx))
        quoted = context_to_dict(run_gams("""Set i / "'a'", a, 'a.b' /, j / "'b.c'", 'b.c', c /;
Parameter p(i,j); p(i,j) = 1;"""))
        self.assertEqual(len(quoted["parameters"]["p"]["values"]), 9)

    def test_all_files_have_one_order_of_the_labels(self) -> None:
        """Also of those that only references have. UG_GAMSPrograms: the case of A to Z does not count, but Ä and ä are two labels."""
        with tempfile.TemporaryDirectory() as folder:
            ctx = run_gams("""Set i / Zed, 'Ä', B /, j / t10, t2, 'ä', b, zeD /; Parameter P(*,*);
                P('zed','T2') = na; P('b','b') = eps; P('ä','t10') = 2; P('Last','t2') = 4; P('Ä','t10') = 1;
                execute_unload 'p.gdx'; execute_unload 'p.ogdx.json';""", base_dir=folder)
            data = json.loads(Path(folder, "p.ogdx.json").read_text(encoding="utf-8"))
            values = data["parameters"]["P"]["values"]
            with GdxFile(Path(folder, "p.gdx")) as gdx:
                self.assertEqual(gdx.uels, ["Zed", "Ä", "B", "t10", "t2", "ä", "Last"])
                self.assertEqual(gdx.uels, data["labels"])
                self.assertEqual([list(key) for key in gdx.load_all()["p"].records], [e["key"] for e in values])
            self.assertEqual(data["labels"], context_to_dict(ctx)["labels"])
            records = [*csv.reader(io.StringIO(export_symbol_csv(ctx, "p")))][1:]
            self.assertEqual(records, [
                ["Zed", "t2", "NA"], ["Ä", "t10", "1.0"], ["B", "B", "EPS"], ["ä", "t10", "2.0"], ["Last", "t2", "4.0"]])
            self.assertEqual([[*e["key"], str(e["value"])] for e in values], records)
            again = ExecutionContext()
            load_ogdx(again, Path(folder, "p.ogdx.json"))
            self.assertEqual(context_to_ogdx_dict(again)["parameters"]["p"]["values"], [
                {**e, "key": [*map(fold_label, e["key"])]} for e in values])
            self.assertRegex(generate_listing(run_gams("Set i /'Ä', 'ä'/; display i;")), "Ä,    ä")

    def test_sets_in_ogdx_files_have_the_order_of_the_labels(self) -> None:
        """Whether a file gives a set itself or as the domain of a parameter; GDX files are the reference."""
        with tempfile.TemporaryDirectory() as folder:
            ctx = run_gams("""Set u / t1, t2, t3 /, r(*), s(*), d(*,*); Parameter p(*);
                r('last') = yes; r('new') = yes;
                s('t3') = yes; s('new') = yes; s('t1') = yes; s('last') = yes; p(s) = 1;
                d('t2','t3') = yes; d('t2','new') = yes; d('t1','t1') = yes;
                execute_unload 'a.gdx', r, s, d, p; execute_unload 'a.ogdx.json', r, s, d, p;""", base_dir=folder)
            ctx.sets["s"].element_descs[("new",)] = "text"
            data = json.loads(Path(folder, "a.ogdx.json").read_text(encoding="utf-8"))
            with GdxFile(Path(folder, "a.gdx")) as gdx:
                for name in ("s", "d"):
                    self.assertEqual(data["sets"][name]["elements"], [list(key) for key in gdx.load_all()[name].records])
            self.assertEqual(data["sets"]["s"]["elements"], [["t1"], ["t3"], ["last"], ["new"]])
            self.assertEqual(data["sets"]["s"]["elements"], [value["key"] for value in data["parameters"]["p"]["values"]])
            self.assertEqual(context_to_ogdx_dict(ctx)["sets"]["s"]["texts"], ["", "", "", "text"])
            for load in ("Set known / t1, t3, last, new /; execute_load 'a.ogdx.json', {};", "\n$gdxin a.ogdx.json\n$load {}\n"):
                lists = ("b=s", "b<s.dim1", "b<p.dim1") if "$" in load else ("b=s", "s, b=s")
                orders = [run_gams(f"Set b, s(*); Parameter n(*); {load.format(names)} n(b) = ord(b);",
                                   base_dir=folder).params["n"].values for names in lists]
                self.assertEqual(orders, orders[:1] * len(orders))
                self.assertEqual(orders[0], {("t1",): 1, ("t3",): 2, ("last",): 3, ("new",): 4})

    def test_gdx_and_ogdx_files_list_the_labels_in_the_same_order(self) -> None:
        """That of their first occurrence, and only the labels that the symbols need (UG_GamsCall, "gdxUels")."""
        for source in ("q('B') = 2; p('A') = 1; p('B') = 2;", "if(0, p('B') = 1;); p('A') = 1; p('B') = 2;",
                       "x.up('B') = 2; p('A') = 1; p('B') = 2; x.l('C') = 1;", "Set d /C/; q('B') = 3; p('A') = 1; p('B') = 2;"):
            for names in ("", ", q, p, x", ", p"):
                with self.subTest(source=source, names=names), tempfile.TemporaryDirectory() as folder:
                    run_gams(f"Parameter p(*), q(*); Variable x(*); {source}\n"
                             f"execute_unload 'a.gdx'{names}; execute_unload 'a.ogdx.json'{names};", base_dir=folder)
                    with GdxFile(Path(folder, "a.gdx")) as gdx:
                        needed = "C" in source and (not names or "x.l" in source and "x" in names)
                        self.assertEqual("".join(gdx.uels), ("CBA" if "d /C/" in source else "BAC").replace("C", "C" * needed))
                        self.assertEqual(gdx.uels, json.loads(Path(folder, "a.ogdx.json").read_text(encoding="utf-8"))["labels"])
                    gdx_sum, ogdx_sum = (
                        run_gams(f"Set known /B, A, C/, i; Parameter p(i), s; execute_load '{file}', i<p.dim1, p; s = sum(i, ord(i) * p(i));",
                                 base_dir=folder).params["s"].values[()] for file in ("a.gdx", "a.ogdx.json"))
                    self.assertEqual(gdx_sum, ogdx_sum)
                    self.assertEqual(gdx_sum, 4)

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


class EntryOrderTest(unittest.TestCase):
    """The list of all labels. UG_OrderedSets: "the order in which the individual labels first appear in the GAMS program".

    UG_SetDefinition, "Set Attributes": .uel is the "element position in the unique element list".
    """

    def test_every_label_of_the_text_counts_where_it_stands(self) -> None:
        for source, labels in {
            "Set s / b 'x', 'c d', 3*5, a /;": "b,c d,3,4,5,a",
            "Set s(*,*) / (b,a).(d,c), z.(k2*k3) /;": "b,a,d,c,z,k2,k3",
            "Parameter p(*,*) / (b,a).(d,c) 1, z.(y 2, x eps) /;": "b,a,d,c,z,y,x",
            "Parameter p / b 1, a 2 /;": "b,a",
            "Parameter p(*) / b 1, '50%' 2, a inf /;": "b,50%,a",
            "Acronym red; Parameter p(*) / b red, a 2 /;": "b,a",
            "Variable x(*) / (b,l).up 3, a.l 1 /; Equation e(*) / m.m 2 /;": "b,l,a,m",
            "Set i; Parameter p(i<) / b 1, a 2 /;": "b,a",
            "Table t(*,*)\n     B    c    empty\nz\na    1    2\n+    d\nz    3\n;": "B,c,empty,z,a,d",
            "Table t(*,*,*)\n             x\n'v1.0'.(b,a)\nc.e1*e2   \n;": "x,v1.0,b,a,c,e1,e2",
            "Variable Table x(*)\n     l    up\nb\na    1\n;": "b,a",
            "$onDelim\nTable t(*,*)\ndummy,b,a\nd,,\nc,1,2\n;\n$offDelim": "b,a,d,c",
            "Parameter p(*); p('B') = 1; Set s / a, b /;": "B,a",
            "Variable x(*); Equation e; e.. x('b') =e= x.l('a'); Set s / a, b /;": "b,a",
            "$macro one(q) q('b')\nParameter p(*); one(p) = 1; Set s / a, b /;": "b,a",
            "Parameter p(*); if(0, p(\"b's\") = 1;); Set s / a, 'b''s' /;": "b's,a",
            "$ontext\nSet t / b /;\n$offtext\n$if 'b' == 'c' Set t / b /;\nScalar r 'b' / 1 /; display 'b'; r = max(1, 2); Set s / a, b /;": "a,b",
            "Set s(*);\n$onEmbeddedCode Python:\ngams.set('s', ['b', 'a'])\n$offEmbeddedCode s\nSet t / c, a /;": "b,a,c",
        }.items():
            with self.subTest(source):
                ctx = run_gams(source + "\nAlias (*,u); Parameter place(*); place(u) = u.uel;", allow_exec=True)
                self.assertEqual(",".join(ctx.labels.values()), labels)
                self.assertEqual([*ctx.params["place"].values.values()], [n + 1 for n in range(len(ctx.labels))])

    def test_brackets_and_texts(self) -> None:
        """[ ] and { } mean ( ) after a name; in an explanatory text no bracket means anything."""
        for text in ("Table p(*,*) t\n    b  z\na   2\n;", "Parameter r(*), p(*,*) / b.z 1, a.b 2 /;", "Set z / c, b, a /, p(z,z) 'x' / b.a 2 /;",
                     "$onDelim\nParameter p(*,*) /\nb,a,2\n/;\n$offDelim", "Set k / b /; Alias (k,m),(k,n); Set o(k) / b /;",
                     "Set k / b /; Table p(k,*)\n   z\nb  2\nParameter\nq(k) / b 3 /;"):
            expected = [*run_gams(text + " Set t / a, 1*3 /;").labels]
            for pair in "[]", "{}":
                with self.subTest(text, pair=pair):
                    other = text.translate(str.maketrans("()", pair))
                    self.assertEqual([*run_gams(other + " Set t / a, 1*3 /;").labels], expected)
        for text in ("range (b", "range [b", "range b)", "in (x, y", "in [x, y]", "in (x\n y)"):
            with self.subTest(text):
                self.assertEqual([*run_gams(f"Set i {text} / b /; Set t / a, b /;").labels], ["b", "a"])

    def test_labels_of_files(self) -> None:
        """Included text counts at its $include, loaded labels at the $load."""
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "more.inc").write_text("Set m / z, b /;\n", encoding="utf-8")
            run_gams("Set s / y, b /; execute_unload 's.gdx', s;", base_dir=folder)
            ctx = run_gams("Set a / a /, s;\n$include more.inc\n$gdxin s.gdx\n$load s\n$gdxin\nSet t / t, y /;", base_dir=folder)
            self.assertEqual("".join(ctx.labels), "azbyt")

    def test_programs_see_one_order_while_they_compile_and_run(self) -> None:
        """UG_OrderedSets: "The order of the elements in any one set is the same as the order of those elements in the unique element list"."""
        python = "gams.set('%s', [('x', ' '.join([*gams.get('j'), *(key for key, _ in gams.get('q'))]))])\n"
        with tempfile.TemporaryDirectory() as folder:
            ctx = run_gams(f"""Parameter p(*); p('B') = 2; Set j / a, b, c /, k / k1*k3 /, jk(*,*) / #j:#k /; Parameter q(*) / c 3, a 1, b 2 /; Set s(*), t(*);
$gdxOut c.gdx
$unload
$gdxOut
$onEmbeddedCode Python:
{python % "s"}$offEmbeddedCode s
embeddedCode Python:
{python % "t"}endEmbeddedCode t
execute_unload 'r.gdx';""", base_dir=folder, allow_exec=True)
            self.assertEqual([ctx.sets[name].element_descs[("x",)] for name in "st"], ["B a c B a c"] * 2)
            for name in ("c.gdx", "r.gdx"):
                with GdxFile(Path(folder, name)) as gdx:
                    symbols = gdx.load_all()
                    self.assertEqual([*symbols["j"].records], [("B",), ("a",), ("c",)])
                    self.assertEqual([*symbols["jk"].records], [("B", "k1"), ("a", "k2"), ("c", "k3")])

    def test_files_have_the_labels_of_their_symbols(self) -> None:
        """UG_GamsCall, "gdxUels": "only the UELs that are required by the exported symbols are exported"."""
        with tempfile.TemporaryDirectory() as folder:
            run_gams("Set z / z /, i / b, a /; Alias (*,u); execute_unload 'i.gdx', i; execute_unload 'u.gdx', i, u;", base_dir=folder)
            for name, labels in (("i.gdx", ["b", "a"]), ("u.gdx", ["z", "b", "a"])):
                with GdxFile(Path(folder, name)) as gdx:
                    self.assertEqual(gdx.uels, labels)

    def test_execute_load_adds_no_labels(self) -> None:
        """UG_GDX: "Note, that only labels known to the GAMS program will be loaded"; execute_loaddc makes them an error."""
        with tempfile.TemporaryDirectory() as folder:
            run_gams("Set i / a, new /; Parameter p(i) / a 1, new 2 /; execute_unload 'i.gdx', i, p;", base_dir=folder)
            head = "Set known / a /, i; Parameter p(*); "
            ctx = run_gams(head + "execute_load 'i.gdx', i, p;", base_dir=folder)
            self.assertEqual((ctx.sets["i"].elements, ctx.params["p"].values, [*ctx.labels]), ([("a",)], {("a",): 1}, ["a"]))
            self.assertIn("execute_load adds no labels to the program", "".join(ctx.log))
            for text in ("", "$onUni\n"):
                ctx = run_gams(f"Set i / a /, j;\n{text}execute_load 'i.gdx', j=*;", base_dir=folder)
                self.assertEqual(ctx.sets["j"].elements, [("a",)])
            with self.assertRaisesRegex(OpenGAMSError, "'new'"):
                run_gams(head + "execute_loaddc 'i.gdx', p;", base_dir=folder)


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
        lp, mps = export_cplex_lp(problem, ctx.full_names), export_mps(problem, ctx.full_names)
        self.assertIn(" Cap(Seattle): 1.0 X(Seattle) + 9.0 b(Seattle) >= 1.0", lp)
        for line in ("\\ X(San_Diego) = X(San-Diego)", "\\ v12 = e3", "\\ v13 = Bounds", "\\ y(a_b)_2 = y(a-b)",
                     "\\ y(a_b)_3 = y(a b)"):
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

    def test_no_name_is_read_as_a_keyword(self) -> None:
        """As the name of a variable and of an equation, in small and in capital letters."""
        try:
            import highspy
        except ImportError:
            self.skipTest("needs highspy")
        words = """name rows columns rhs ranges bounds endata objsense objsection objname max min maximize minimise sos
            sos1 sos2 s1 quadobj qmatrix qsection qcmatrix csection lazycons usercuts indicators gencons pwlobj scenarios
            refrow marker intorg intend up lo fx fr mi pl bv li ui sc si free inf infinity nan st such subject to end e e1 e9 bin binary binaries gen
            general generals int integer integers semi obj rhs1 bnd1 mark0000 v1 r1""".split() + list("abcdfghijklmnopqrstuvwxyz")
        with tempfile.TemporaryDirectory() as folder:
            for spell, role in itertools.product((str.lower, str.upper), ("variable", "equation")):
                names = [spell(word) for word in words]
                columns = names if role == "variable" else [f"x_{n}" for n in range(len(names))]
                rows = names if role == "equation" else [f"x_{n}" for n in range(len(names))]
                c = Container()
                cost, total = Variable(c, "cost"), Equation(c, "total")
                variables = [Variable(c, f"x_{n}", ("free", "positive", "integer", "binary")[n % 4]) for n in range(len(names))]
                for n, x in enumerate(variables):
                    Equation(c, f"x_{n}")[()] = 3 * x >= 1.5
                total[()] = cost == sum((n % 7 + 1) * x for n, x in enumerate(variables))
                problem = Model(c, "m", list(c.equations.values()), "mip", "min", cost).build_ir()
                for item in (*problem.variables, *problem.equations):
                    if item.symbol.startswith("x_"):
                        item.symbol = (columns if item in problem.variables else rows)[int(item.symbol[2:])]
                best = sum((n % 7 + 1) * (0.5 if n % 4 < 2 else 1) for n in range(len(names)))
                for kind, text in (("lp", export_cplex_lp(problem)), ("mps", export_mps(problem))):
                    with self.subTest(kind=kind, role=role, case=spell.__name__):
                        path = Path(folder, f"m.{kind}")
                        path.write_text(text, encoding="utf-8")
                        solver = highspy.Highs()
                        solver.setOptionValue("output_flag", False)
                        self.assertEqual(solver.readModel(str(path)), highspy.HighsStatus.kOk)
                        self.assertEqual(len(solver.getLp().a_matrix_.value_), 2 * len(names) + 1)
                        solver.run()
                        self.assertAlmostEqual(solver.getObjectiveValue(), best)

    def test_no_name_is_read_as_a_number(self) -> None:
        """C, and so SCIP, reads nan(a) as a number."""
        c = Container()
        i = Set(c, "i", records=["a", "b"])
        x = [Variable(c, name, "positive", [i]) for name in ("nan", "INF", "Infinity", "e1", "nano", "info", "n")]
        z, total = Variable(c, "z"), Equation(c, "total")
        total[()] = z == sum((n + 1) * v[label] for n, v in enumerate(x) for label in i)
        low = Equation(c, "NaN_", [i])
        for label in i:
            low[label] = sum(v[label] for v in x) >= 1
        problem = Model(c, "m", [total, low], "lp", "min", z).build_ir()
        for item in problem.equations:
            item.symbol = item.symbol.rstrip("_")
        for kind, text in (("lp", export_cplex_lp(problem)), ("mps", export_mps(problem))):
            body = "\n".join(line for line in text.splitlines() if line[:1] not in ("\\", "*"))
            self.assertNotRegex(body, r"(?i)\b(nan|inf|infinity|e1)\(")
            for name in ("nano(a)", "info(b)", "n(a)"):
                self.assertIn(name, body)
            if importlib.util.find_spec("pyscipopt"):
                from pyscipopt import Model as Scip
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder, f"m.{kind}")
                    path.write_text(text, encoding="utf-8")
                    solver = Scip()
                    solver.hideOutput()
                    solver.readProblem(str(path))
                    solver.optimize()
                    self.assertAlmostEqual(solver.getObjVal(), 2)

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


    def test_gms_file_with_labels_that_gams_takes_for_one(self) -> None:
        """UG_GAMSPrograms: labels that differ in case or in the blanks at the end are the same."""
        for pair in (["a", "a "], ["a", "A"], ["", " "]):
            c = Container()
            i = Set(c, "i", records=pair)
            x, z = Variable(c, "x", "positive", [i]), Variable(c, "z")
            low, total = Equation(c, "low", [i]), Equation(c, "total")
            for n, label in enumerate(pair):
                low[label] = x[label] >= n + 1
            total[()] = z == Sum(x[label] for label in i)
            model = Model(c, "m", [low, total], "lp", "min", z)
            text, best = model.to_gams(), model.solve().objective_value
            self.assertAlmostEqual(run_gams(text).solves[0].result.objective_value, best, msg=text)
            self.assertAlmostEqual(best, 4 if pair[1] == "A" else 3)  # the API ignores the case of labels, too

    def test_gms_file_is_not_refused(self) -> None:
        """Numbers (UG_GAMSPrograms, "Numbers"), indices, elements and domains that a GAMS program cannot have."""
        def model(labels: list, up: float = math.inf, level: float = 0.0, lo: float = 0.0) -> Model:
            c = Container()
            i = Set(c, "i", records=labels)
            empty = Set(c, "empty")
            Set(c, "part", records=labels[:1], domain=[i])
            Set(c, "other", records=["q"], domain=[i] if isinstance(labels[0], str) else [empty])
            Set(c, "late", records=["q", "Q"], domain=[empty])
            x, z = Variable(c, "x", "positive", [i]), Variable(c, "z")
            low, total = Equation(c, "low", [i]), Equation(c, "total")
            for n, label in enumerate(labels):
                x.lo[label], x.up[label], x.l[label] = lo, up, level
                low[label] = x[label] >= n + 1
            total[()] = z == Sum(x[label] for label in labels)
            return Model(c, "m", [low, total], "lp", "min", z)

        many = [("a",) * 21, ("b",) * 21]
        for case in (model(["a", "b"]), model(many), model([label[1:] for label in many]), model(["a", "b"], up=1e300),
                     model(["a", "b"], up=1.7e308, level=1e-290), model(["a", "b"], lo=-1e305), model(["a", "b"], lo=1e-280),
                     model(["yes", "eps"]), model(["1e-290", "1e+301"], level=1e-290)):
            text = case.to_gams()
            with self.subTest(text):
                self.assertAlmostEqual(run_gams(text).solves[0].result.objective_value, 3)
        for case in (model(["a", "b"], level=1e301), model(["a", "b"], lo=1e300)):
            with self.assertRaisesRegex(ModelError, "numbers must be smaller than 1e300"):
                case.to_gams()

    def test_gms_file_leaves_room_for_suffixes(self) -> None:
        for name in ("a" * 62, "b" * 63, "execute_" + "t" * 55):
            with self.subTest(name=name):
                c = Container()
                for n in range(2, 12):
                    suffix = f"_{n}"
                    Set(c, name[:63 - len(suffix)].upper() + suffix, records=["a"])
                z = Variable(c, name, "positive")
                e = Equation(c, name.upper())
                e[()] = z >= 3
                text = Model(c, name, [e], "lp", "min", z).to_gams()
                ctx = run_gams(text)
                self.assertAlmostEqual(ctx.solves[0].result.objective_value, 3)
                self.assertTrue(all(len(n) <= 63 for n in ctx.names))

    def test_gms_file_with_names_that_gams_does_not_allow(self) -> None:
        c = Container()
        i = Set(c, "my set", records=["a", "b"], description="two\nlines")
        part, loop_ = Set(c, "my-set", records=["b"], domain=[i]), Set(c, "loop", records=["a"])
        x, z = Variable(c, "x", "positive", [i]), Variable(c, "my model")
        low, total = Equation(c, "a low one", [i]), Equation(c, "total")
        for n, label in enumerate(i):
            low[label] = x[label] >= n + 1
        total[()] = z == Sum(x[label] for label in i)
        for name in ("my model", "solve", "2nd model\nof two", "my set"):
            text = Model(c, name, [low, total], "lp", "min", z).to_gams()
            ctx = run_gams(text)
            self.assertAlmostEqual(ctx.solves[0].result.objective_value, 3)
            self.assertEqual({len(ctx.sets[s].elements) for s in ("my_set", "loop_")}, {2, 1}, text)
            self.assertIn("* my_set = my set\n", text)

    def test_gms_file_with_the_words_of_the_parser_as_names(self) -> None:
        """UG_GAMSPrograms, "Reserved Words". The words are every text in the parser that could be a name."""
        tree = ast.parse(Path(ROOT, "opengams", "lang", "parser.py").read_text(encoding="utf-8"))
        texts = {node.value.lower() for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        words = sorted(filter(re.compile(r"[a-z]\w*\Z").match, texts))
        self.assertLess({"nonpositive", "eq", "endloop", "sum", "log", "until", "undf"}, set(words))
        for role in ("indexed variable", "variable", "equation", "set"):
            with self.subTest(role):
                c = Container()
                i = Set(c, "i_", records=["a", "b"])
                named = [word if role in ("variable", "indexed variable") else f"x_{word}" for word in words]
                if role == "set":
                    [Set(c, word, records=["a"], domain=[i]) for word in words]
                x = [Variable(c, name, "positive", [i] if role == "indexed variable" else []) for name in named]
                x = [v["b"] if role == "indexed variable" else v for v in x]
                z, total = Variable(c, "z_"), Equation(c, "total_")
                for n, word in enumerate(words):
                    Equation(c, word if role == "equation" else f"e_{word}")[()] = -x[n] - x[n - 1] <= -1 - n % 3
                total[()] = z == sum((n % 5 + 1) * v for n, v in enumerate(x))
                model = Model(c, "m_", list(c.equations.values()), "lp", "min", z)
                best = model.solve().objective_value
                self.assertAlmostEqual(run_gams(model.to_gams()).solves[0].result.objective_value, best)
        c = Container()
        x, z = Variable(c, "log", "positive"), Variable(c, "sqr")
        e = Equation(c, "exp")
        e[()] = z == (x - 2) ** 2 - log(x + 1)
        for word in ("max", "nonpositive", "solve"):
            text = Model(c, word, [e], "nlp", "min", z).to_gams()
            self.assertIn("log((1.0 + log_))", text)
            self.assertEqual(list(run_gams(text.partition("Solve")[0]).models), [f"{word}_"])

    def test_gms_file_with_labels_that_the_preprocessor_changes(self) -> None:
        """UG_DollarControlOptions: %name% is replaced, also between quotes."""
        for label in ("%system.gamsrelease%", "%gams.lp%", "%1", "%sysenv.PATH%", "embeddedCode Python:", "#i", "$include x", "100%"):
            c = Container()
            i = Set(c, "i", records=[label, "b"], description=label)
            x, z = Variable(c, label, "positive", [i]), Variable(c, "z")
            low, total = Equation(c, "low", [i]), Equation(c, "total")
            for n, element in enumerate(i):
                low[element] = x[element] >= n + 1
            total[()] = z == Sum(x[element] for element in i)
            model = Model(c, f"{label}\nm", [low, total], "lp", "min", z)
            with self.subTest(label):
                text = model.to_gams()
                ctx = run_gams(text)
                self.assertAlmostEqual(ctx.solves[0].result.objective_value, 3, msg=text)
                if ctx.sets["i"].elements:
                    self.assertEqual(ctx.sets["i"].elements, [(label,), ("b",)])
                problem = model.build_ir()
                self.assertIn(f"Export: {label.lower()} m\n", export_cplex_lp(problem))
                self.assertRegex(export_mps(problem), r"(?m)^NAME .*\nOBJSENSE$")

    def test_gms_file_leaves_out_only_what_cannot_be_read(self) -> None:
        c = Container()
        plain = Set(c, "plain", records=["myEmbeddedCodeBook", "embeddedCode", "50%off", "100%:x", "a:b", "x%y",
                                        "tariff %fuel.tax%", "10%20", "50%2025", "%unknown%", "%1"])
        pairs = Set(c, "pairs", records=[("a%b", "c%d"), ("embeddedCode", "12:00"), ("set", "plain"), ("Set", "x")])
        bad, code = Set(c, "bad", records=["%gams.lp%", "b"]), Set(c, "code", records=["embeddedCode Python:"])
        Set(c, "part", records=["b"], domain=[bad])
        x, z, total = Variable(c, "x", "positive", [plain]), Variable(c, "z"), Equation(c, "total")
        total[()] = z == Sum(x[label] for label in plain) + 1
        text = Model(c, "m", [total], "lp", "min", z).to_gams()
        ctx = run_gams(text)
        self.assertAlmostEqual(ctx.solves[0].result.objective_value, 1)
        self.assertEqual({name: set(symbol.elements) for name, symbol in ctx.sets.items()}, {
            "plain": {(label,) for label in plain}, "pairs": set(pairs), "bad": set(), "code": set(), "part": {("b",)}})
        self.assertIn("cannot be read: bad, code.", text)
        self.assertIn("x('50%off')", text)
        self.assertEqual(list(code), ["embeddedcode python:"])

    def test_gms_file_is_complete(self) -> None:
        """A line may have 80,000 characters (UG_GAMSPrograms)."""
        c = Container()
        i = Set(c, "i", records=[f"label {n}" for n in range(101)])
        x, z = Variable(c, "x", "positive", [i, i]), Variable(c, "z")
        total, small = Equation(c, "total"), Equation(c, "small")
        total[()] = z == Sum(x[a, b] for a in i for b in i)
        small[()] = z >= 1e-16
        model = Model(c, "m", [total, small], "lp", "min", z)
        text = model.to_gams()
        self.assertNotIn("more terms", text)
        self.assertLess(max(map(len, text.split("\n"))), 80_000)
        problem = run_gams(text.partition("Solve")[0] + "Solve m using lp min z;").solves[0].problem
        self.assertEqual(sorted(len(eq.linear_coeffs) for eq in problem.equations), [1, 10_202])
        self.assertIn(1e-16, [eq.rhs for eq in problem.equations])
        with mock.patch.object(Model, "build_ir") as build:
            build.return_value = replace(problem, equations=[replace(problem.equations[0], is_linear=False, nl_node=None)])
            with self.assertRaisesRegex(OpenGAMSError, "cannot be written"):
                model.to_gams()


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

    def test_passes_of_a_for_loop(self) -> None:
        """UG_FlowControl, "The For Statement": from the start value by the increment, not beyond the end value."""
        for bounds, passes, last in (
            ("-3.8 to -0.1 by 1.4", 3, -1.0), ("3.4 downto 0.3 by 1.4", 3, 0.6), ("0 to 100 by 0.01", 10001, 100.0),
            ("0 to 2e-13 by 1e-13", 3, 2e-13), ("1e16 to 1e16 by 0.5", 1, 1e16),
            ("1e15 to 1000000000000000.875 by 1", 1, 1e15), ("1e16 downto 1e16 by 0.5", 1, 1e16),
            ("0 to 1 by 0.1", 11, 1.0), ("1 downto 0 by 0.1", 11, 0.0), ("0 to 0.99999 by 0.1", 10, 0.9), ("2 to 1", 0, None),
            ("-1e299 to 1e299 by 1e299", 3, 1e299), ("1e299 downto -1e299 by 1e299", 3, -1e299),
            ("1e15 to 1000000000999999 by 1e6", 1, 1e15), ("1e15 downto 999999999000001 by 1e6", 1, 1e15),
            ("1e9 to 1000000000.9999995 by 1", 1, 1e9), ("1e9 downto 999999999.0000005 by 1", 1, 1e9),
            ("3e15 to 3000000000000009 by 10", 1, 3e15), ("1e5 to 100001-1/68719476736", 1, 1e5),
            ("8000000000.30 to 9000000000.30 by 1e8", 11, 9000000000.3), ("9000000000.30 downto 8000000000.30 by 1e8", 11, 8000000000.3),
            ("0 to 30000000000.03 by 10000000000.01", 4, 30000000000.03),
            ("1e-12 to 3000.000000000001 by 1000", 4, 3000.000000000001), ("100.000000000001 to 41100.05 by 8200.01", 5, 32900.040000000001),
            ("0.0000152587890625 to 500000000001 by 100000000000.2", 5, 400000000000.80001525878906),
            ("1e17 to 1e17+48 by 25", 2, 1e17 + 32), ("1e17+48 downto 1e17 by 25", 2, 1e17 + 16),
            ("1e15 to 1000000000000001.75 by 0.59375", 3, 1000000000000001.1875),
            ("1000000000000001.75 downto 1e15 by 0.59375", 3, 1000000000000000.5625),
            ("1 to 1+1/131072 by 1/131072", 2, 1 + 1 / 131072),
            ("1e17 to 1e17+32 by 16", 3, 1e17 + 32), ("1e17+32 downto 1e17 by 16", 3, 1e17),
            ("1e5 to 1e5-1/68719476736", 0, None),
            ("1e5 downto 99999+1/68719476736", 1, 1e5), ("1e14 to 100000000000000.98", 1, 1e14),
            ("0.1 to 1 by 0.3", 4, 1.0), ("1 downto 0.1 by 0.3", 4, 0.1), ("-1 to -0.1 by 0.3", 4, -0.1),
            ("0 downto -100 by 0.01", 10001, -100.0),
        ):
            with self.subTest(bounds):
                params = run_gams(f"Scalar n /0/, k, last; option forLim = 20000; for(k = {bounds}, n = n + 1; last = k);").params
                self.assertEqual(params["n"].get(()), passes)
                if passes:
                    self.assertEqual(params["last"].get(()), last)  # 1, not 0.9999999999999999
        for power, count, first in itertools.product((-60, -17, 0, 17), (0, 1, 7), (0, 1, 3 * 2**51)):
            step = 2.0 ** power
            start, end = first * step, (first + count) * step
            for word, one, other in (("to", start, end), ("downto", end, start)):
                with self.subTest(step=step, count=count, start=one, word=word):
                    loop = f"for(k = {one!r} {word} {other!r} by {step!r}, n = n + 1; last = k);"
                    params = run_gams(f"Scalar n /0/, k, last; {loop}").params
                    self.assertEqual((params["n"].get(()), params["last"].get(())), (count + 1, other))
        tenths = run_gams("Set i /1*5/; Parameter p(i); Scalar k; for(k = 0 to 0.4 by 0.1, p(i)$(ord(i) = round(10*k) + 1) = k);").params["p"]
        self.assertEqual([tenths.values.get((str(i),), 0) for i in range(1, 6)], [0, 0.1, 0.2, 0.3, 0.4])  # not 0.30000000000000004
        changed = run_gams("Scalar n /0/, k; for(k = 1 to 5, k = k + 2; n = n + 1);").params
        self.assertEqual(changed["n"].values[()], 5)  # the page does not say that assignments to the counter have an effect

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
                self.assertTrue(Path(folder, "started.txt").exists(), "the program did not reach its loop")
                time.sleep(0.3)
                self.assertIsNone(run.poll())
                run.send_signal(signal.SIGINT)
                run.communicate(timeout=30)
                self.assertNotEqual(run.returncode, 0)
            finally:
                run.kill()
                run.wait()

    def test_studio_stops_an_endless_loop(self) -> None:
        """Nobody can press Ctrl-C there: all loops together have a limit, which option forLim cannot raise."""
        with mock.patch("opengams.studio.server.MAX_LOOP_PASSES", 1000):
            for loops in ("while(1, n = n + 1);", "option forLim = 1000000000; repeat(n = n + 1; until 0);",
                          "loop((i,j), n = n + 1);", "for(k = 1 to 100, for(l = 1 to 100, n = n + 1));",
                          "loop(i, while(n < 2000, n = n + 1));"):
                source = f"Set i / 1*100 /; alias(i,j); Scalar n /0/, k, l; {loops}"
                answers = [handle_run_request({"source": source})]
                answers += [handle_export_request({"source": source, "format": kind}) for kind in ("lp", "json")]
                for _, answer in answers:
                    self.assertIn("exceed the limit of 1,000 passes", json.dumps(answer))
                self.assertGreater(run_gams(source.replace("while(1,", "while(n < 5000,").replace("until 0", "until n > 5000"))
                                   .params["n"].get(()), 1999)
        _, answer = handle_run_request({"source": "Scalar n /0/; option forLim = 9; while(1, n = n + 1);"})
        self.assertIn("(9)", json.dumps(answer))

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
        quotes = """Set i / "it's", 'say "a"', 'b''s "c"' /, j / a /; File out / out.txt /; out.tf = 5; put out;
loop((i,j), put i.te(i) /);"""
        labels = put(quotes).split("\n")[:3]
        self.assertEqual(labels, ['"it\'s"', "'say \"a\"'", """'b''s "c"'"""])
        again = run_gams(f"Set i / {', '.join(labels)} /;").sets["i"].elements
        self.assertEqual(again, [("it's",), ('say "a"',), ("b's \"c\"",)])

    def test_numbers_as_short_as_possible(self) -> None:
        """UG_Put, .nr: the last line of the table of examples."""
        self.assertEqual([format_number(value, 18, 0, 4, 0) for value in (1.2345678901e14, 3.141592653589793, 1.234567e-4, 1.234567e-13)],
                         ["123456789010000", "3.141592653589793", "1.234567E-4", "1.234567E-13"])

    def test_clearing_a_page_and_its_number(self) -> None:
        """UG_Put, putClear and system.page."""
        text = put("File out / out.txt /; out.ps = 5; put out; puttl 'title' /; putclear; puttl 'p. ' system.page /; put 'a' / #4 'b' / 'c';")
        self.assertNotIn("title", text)
        self.assertIn("p. 1", text)

    def test_page_numbers_of_two_digits(self) -> None:
        """UG_Put, system.page: only the number changes, and what follows it without a column of its own moves."""
        text = put("""Set i / 1*10 /; File out / out.txt /; out.ps = 4; put out;
puttl 'P' system.page ' of 10' @20 'A' @30 system.page:<4 'B' @40 system.page:>4 'C' /; puthd '\ue000 stays' /;
loop(i, put i.tl '\ue000' system.page; putpage);""").split("\n")
        self.assertEqual(text[0], "P1 of 10           A         1   B        1C")
        self.assertEqual(text[27], "P10 of 10          A         10  B       10C")
        self.assertEqual(text[1], "\ue000 stays")
        self.assertEqual((text[2], text[29]), ("1           \ue0001", "10          \ue00010"))
        text = put("""Set i / 1*10 /; File out / out.txt /; out.ps = 4; put out; puttl 'Page' system.page ' of 10';
loop(i, put i.tl:0; if(ord(i) = 5, out.tlcc = 1; puttl 'Side'; out.tlcc = 11; puttl '!'); putpage);
puttl #1 @1 'Nothing but this title';  put 'end';""").split("\n")
        self.assertEqual([text[n] for n in (0, 8, 10, 18, 20)],
                         ["Page1 of 10", "Page5 of 10", "Side6 of 1!", "Side10 of !0", "Nothing but this title"])


class TestPublishedListings(unittest.TestCase):
    """Forms that listings of GAMS published with public models show, but the documentation does not mention."""

    def test_put_prints_the_name_of_a_variable(self) -> None:
        """Pyomo writes ``put x x.l x.m /;``."""
        self.assertEqual(put("""Variable FR_A; FR_A.l = 3.5; Equation e; e.. FR_A =e= 1; File out / out.txt /; out.nd = 15; out.nw = 21;
put out; put fr_a FR_A.l / e /;"""), "FR_A    3.500000000000000\ne\n")
        with self.assertRaises(EvaluationError):  # with indices the value to print stays open
            put("Set i / a /; Variable x(i); File out / out.txt /; put out; loop(i, put x(i));")

    def test_parameter_table(self) -> None:
        for head in ("Parameter Table p(i,j) text", "Parameter Table\np(i,j)", "Parameters Table p(*,*)"):
            with self.subTest(head):
                program = "$onMulti\nSet i / a, b /, j / x, y /;\nParameter p(i,j) / a.x 9 /;\n" + head + "\n    x   y\na   1   2\nb   3   4;\n"
                self.assertEqual(run_gams(program).params["p"].values, {
                    ("a", "x"): 1, ("a", "y"): 2, ("b", "x"): 3, ("b", "y"): 4})

    def test_table_with_a_data_list(self) -> None:
        """The data were read as text, and the table was empty."""
        for head in ("Table p(i)", "Parameter Table p(i)"):
            with self.subTest(head), self.assertRaisesRegex(OpenGAMSError, "between slashes"):
                run_gams(f"Set i / a /; {head} / a 5 /;")
        run_gams("Set i / a /; Table p(i,i) cost in $/t of a/b;  Table q(i,i) 'x / y /';")

    def test_windows_tools_are_left_out(self) -> None:
        source = "Scalar a; a = 1; executeTool 'win32.ShellExecute \"plot.html\"'; a = errorLevel;"
        with self.assertLogs("opengams", "WARNING") as log:
            self.assertEqual(run_gams(source).params["a"].get(()), 1)
        self.assertIn("win32.ShellExecute", log.output[0])
        for tool in ("executeTool.checkErrorLevel 'win32.ShellExecute x'", "executeTool 'csvread a.csv'", "executeTool 'win32.ExcelMerge a b'", "executeTool.async 'win32.ShellExecute x'"):
            with self.subTest(tool), self.assertRaises(OpenGAMSError):
                run_gams(tool + ";")

    def test_symbols_named_like_the_new_forms(self) -> None:
        """Programs with such names ran before."""
        for source, name, key, value in (
                ("Parameter table price /5/;", "table", (), 5), ("Set i / a /; Parameter table(i) / a 5 /;", "table", ("a",), 5),
                ("Parameters\n  table\n  p\n  q / 5 /;", "q", (), 5), ("Parameter table", "table", (), 0),
                ("Scalar executeTool / 2 /; executeTool = 3;", "executetool", (), 3),
                ("Scalar executeTool, async / 3 /; executeTool = async;", "executetool", (), 3),
                ("Parameter executeTool(*); executeTool('async') = 5;", "executetool", ("async",), 5),
                ("Parameters a / 1 /, executeTool 'win32.ShellExecute'; Scalar r; r = errorLevel;", "r", (), 0)):
            with self.subTest(source):
                self.assertEqual(run_gams(source).params[name].get(key), value)

    def test_path_for_cns(self) -> None:
        """S_MAIN: PATH solves MCP and CNS."""
        with self.assertLogs("opengams.solvers.registry", "WARNING"):
            ctx = run_gams("Variable x; x.l = 1; Equation e; e.. sqr(x) =e= 4; Model m / e /; option cns = path; Solve m using cns;")
        self.assertAlmostEqual(ctx.solves[0].result.primal[0], 2.0)
        self.assertIn("'path'", ctx.solves[0].result.message)
        with self.assertRaises(OpenGAMSError):
            run_gams("Variable z; Equation e; e.. z =e= 4; Model m / e /; option nlp = path; Solve m using nlp minimizing z;")

    def test_number_of_error_unknown(self) -> None:
        """UG_GAMSOutput: 12 Error Unknown, 13 Error No Solution."""
        self.assertEqual((ModelStatus(12).name, MODEL_STATUS_LABELS[ModelStatus.ERROR_UNKNOWN]), ("ERROR_UNKNOWN", "12 Error Unknown"))



if __name__ == "__main__":
    unittest.main()
