"""Programs that GAMS refuses are refused, with the line, the symbol and what to write instead.

Every test names the page of the GAMS documentation (https://www.gams.com/latest/docs/<page>.html) that
has the rule. The programs next to the refused ones are valid and keep their results.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import write_gdx
from opengams.gdx.model import EPS, GdxSymbol
from opengams.lang.runtime import GAMSRuntime

SETS = "Set i / i1*i3 /, j / j1*j3 /, sub(i) / i1, i2 /, deep(sub) / i1 /, ij(i,j) / i1.j2, i2.j3 /; Alias (i,ii);\n"
F = SETS + "Parameter f(i), t(i,j); f(i) = ord(i); t(i,j) = 10*ord(i) + ord(j);\n"
LP = "Variables x, z; Equations obj, floor; obj.. z =e= x; floor.. x =g= 2;\n"


class Case(unittest.TestCase):
    def run_source(self, source, **options):
        with tempfile.TemporaryDirectory() as folder:
            self.runtime = GAMSRuntime(base_dir=folder, **options)
            return self.runtime.run_source(source)

    def value(self, source, name="r"):
        return self.run_source(source).params[name].get(())

    def values(self, source, name="r"):
        return dict(self.run_source(source).params[name].values)

    def refused(self, source, *parts, line=None):
        with self.assertRaises(OpenGAMSError) as caught:
            self.run_source(source)
        text = str(caught.exception)
        for part in parts:
            self.assertIn(part, text)
        if line is not None:
            self.assertIn(f"(line {line}", text)
        return text

    def all_refused(self, cases, *parts):
        for source in cases:
            with self.subTest(source):
                self.refused(source, *parts)


class DomainTests(Case):
    """UG_FixingErrors and UG_SetDefinition, "Domain Checking": errors 148 and 171."""

    def test_wrong_set(self):
        self.refused(F + "Parameter r;\nr = sum(j, f(j));", "Domain violation for 'f'", "declared over 'i'", "'j' is used here",
                     "error 171", "Use 'i'", line=4)

    def test_wrong_order(self):
        self.refused(F + "Parameter r;\nr = sum((i,j), t(j,i));", "wrong order", "t(i,j)", line=4)

    def test_everywhere(self):
        self.all_refused((
            F + "f(j) = 1;",
            F + "Parameter g(i); g(i) = 1; g(i)$f(i) = sum(j$f(j), 1);",
            F + "Variable x(i); x.up(j) = 1;",
            F + "Variables x(i), z; Equation e; e.. z =e= sum(j, x(j)); Model m /e/; Solve m using lp min z;",
            F + "Equation e(i); Variable z; e(j).. z =e= 1; Model m /e/; Solve m using lp min z;",
            F + "Parameter r; loop(j, r = f(j));",
            F + "Parameter r; r = 1; if(r > 5, r = sum(j, f(j)));",  # never executed
            F + "Parameter p(sub); p(i) = 1;",  # a superset
            F + "Parameter r; r = sum(j, f(j+1));",
        ), "omain")

    def test_number_of_indices(self):
        self.refused(F + "Parameter r;\nr = f('i1','j1');", "'f'", "expected 1, got 2", "f(i)", line=4)

    def test_valid_indices(self):
        for expression, expected in (
            ("sum(ii, f(ii))", 6), ("sum(sub, f(sub))", 3), ("sum(deep, f(deep))", 1), ("f('i2')", 2),
            ("sum(ij, t(ij))", 35), ("sum(ij(i,j), t(i,j))", 35), ("sum(i, f(i+1))", 5), ("sum((sub,j), t(sub,j+1))", 70),
            ("sum(ij(sub,j), t(sub,j))", 35),
        ):
            with self.subTest(expression):
                self.assertEqual(self.value(F + f"Parameter r; r = {expression};"), expected)

    def test_universe_and_relaxed_domains(self):
        self.assertEqual(self.value(SETS + "Parameter p(*), r; p(i) = 1; p(j) = 2; r = sum(i, p(i)) + sum(j, p(j));"), 9)
        self.assertEqual(self.value(SETS + "Alias (*,u); Parameter p(*), r; p(i) = 1; r = sum(u, p(u));"), 3)
        # UG_DollarControlOptions, "$onUni"
        self.assertEqual(self.value(F + "Parameter r;\n$onUni\nr = sum(j, f(j)) + 1;\n$offUni\n"), 1)
        self.refused(F + "Parameter r;\n$onUni\nr = sum(j, f(j)) + 1;\n$offUni\nr = sum(j, f(j));", "error 171", line=7)

    def test_sets_from_data(self):
        self.assertEqual(self.value("Set s; Parameter p(s<) / a 1, b 2 /, r; r = sum(s, p(s));"), 3)


class NoDataTests(Case):
    """UG_FixingErrors, "Error 141" and "Error 66"."""

    def test_parameter(self):
        self.refused("Scalar a;\nScalar b;\nb = a + 1;", "'a'", "no values", "error 141", line=3)
        self.refused("Set i /1/; Parameter p(i), q(i);\nq(i) = p(i);", "'p'", "error 141", line=2)

    def test_comma_in_the_text(self):
        self.refused("Scalar price of steel, in dollars / 5 /, b;\nb = price;", "'price'", "comma")

    def test_solution_values(self):
        self.refused(LP + "Parameter r; r = x.l;", "x.l", "error 141")
        self.assertEqual(self.value(LP + "Parameter r; x.l = 4; r = x.l;"), 4)
        self.assertEqual(self.value(LP + "Parameter r; x.up = 4; r = x.up;"), 4)

    def test_in_an_equation(self):
        source = "Scalar a; Variable z; Equation e; e.. z =e= a; Model m / e /;\n"
        self.refused(source + "Solve m using lp min z;", "'e'", "'a'", "error 66", line=2)
        self.assertEqual(self.run_source(source + "a = 3; Solve m using lp min z;").vars["z"].level[()], 3)

    def test_an_assignment_counts_from_its_place_in_the_text(self):
        for source in (
            "Scalar a, r; if(0, a = 1); r = a;",  # never executed
            "Set i /1,2/, none(i); Scalar a, r; none(i) = no; loop(none, a = 1); r = a;",
            "Scalar a, r; option clear = a; r = a;",
            "Scalar a, r;\n$onImplicitAssign\nr = a;\n$offImplicitAssign\n",  # UG_DollarControlOptions
        ):
            with self.subTest(source):
                self.assertEqual(self.value(source), 0)
        self.refused("Scalar a, r; r = a; a = 1;", "error 141")

    def test_data_from_outside(self):
        self.assertEqual(self.run_source("Scalar a, r; r = a;", param_overrides={"a": 7}).params["r"].get(()), 7)
        for statement in ("execute_load 'x', a;", "execute_loadpoint 'x', a;"):
            self.assertEqual(self.value(
                "Scalar b / 5 /, r; execute_unload 'x', b=a; Scalar a;\n" + statement + " r = a;"), 5)
        self.assertEqual(self.run_source(
            "Scalar a, r;\nEmbeddedCode Python:\ngams.set('a', [3.0])\nendEmbeddedCode a\nr = a;\n", allow_exec=True
        ).params["r"].get(()), 3)


class EquationTests(Case):
    """UG_FixingErrors: errors 71 and 140. UG_Equations: an equation is declared before it is defined."""

    def test_declared_but_not_defined(self):
        for model in ("/ all /", "/ obj, never /"):
            self.refused(LP + f"Equation never; Model m {model};\nSolve m using lp min z;", "'never'", "'m'", "never defined",
                         "error 71", "all - never", line=3)
        for source in ("Model m / all - never /;", "Model m / obj, floor /;"):
            self.assertEqual(self.run_source(LP + f"Equation never; {source} Solve m using lp min z;").vars["z"].level[()], 2)

    def test_defined_but_not_declared(self):
        self.refused(LP + "Equation limit;\nlimt.. x =l= 5;", "'limt'", "never declared", "error 140", "did you mean 'limit'", line=3)


class TableTests(Case):
    """UG_DataEntry, "Tables": a value overlaps its column heading, and labels are not repeated."""

    HEAD = "Set i / a, b /, j / x, y /;\nTable t(i,j)\n"

    def test_value_under_no_heading(self):
        self.refused(self.HEAD + "       x        y\na      1        2\nb           3     ;", "'3'", "row 'b'", "no column label",
                     line=5)

    def test_overlap(self):
        self.assertEqual(self.values(self.HEAD + "       x        y\na    100        2\nb      3        4.5;", "t"),
                         {("a", "x"): 100, ("a", "y"): 2, ("b", "x"): 3, ("b", "y"): 4.5})

    def test_complete_row(self):
        """The published models REMES-EU and CLASH, which GAMS ran, have such values in rows with one value per column."""
        self.assertEqual(self.values(self.HEAD + "       x        y\na   1.5   2.5\nb      3        4;", "t"),
                         {("a", "x"): 1.5, ("a", "y"): 2.5, ("b", "x"): 3, ("b", "y"): 4})
        self.refused(self.HEAD + "    x   y\na    123 ;", "no column label")
        self.refused(self.HEAD + "    x   y\na   12345 6;", "overlaps multiple")
        self.refused(self.HEAD + "    x   y\na       1 2;", "same column")

    def test_repeated_labels(self):
        self.refused(self.HEAD + "       x        y\na      1        2\na      3        4;", "row label 'a'", line=5)
        self.refused(self.HEAD + "       x        x\na      1        2;", "column label 'x'", line=3)

    def test_continued_table(self):
        self.assertEqual(self.values(self.HEAD + "       x\na      1\nb      2\n+      y\na      3\nb      4;", "t"),
                         {("a", "x"): 1, ("b", "x"): 2, ("a", "y"): 3, ("b", "y"): 4})


class DataListTests(Case):
    """UG_DataEntry, UG_SetDefinition and UG_DollarControlOptions ("$onMulti")."""

    def test_repeated_labels(self):
        self.refused("Set i / a,\nb,\na /;", "'a'", "more than once", line=3)
        self.refused("Set i / a, b /; Parameter p(i) / a 1\nb 2\na 3 /;", "'a'", "more than once", line=3)
        self.refused("Set i / 'A', 'a' /;", "more than once")
        self.refused("Set i / a, b /; Parameter p(i) / #i 1, a 3 /;", "'a'", "more than once")
        self.assertEqual(len(self.run_source("Set i / a, b /, j / b, c /, k / #i, set.j /;").sets["k"].elements), 3)

    def test_second_data_statement(self):
        for first, second in (("Scalar p / 1 /;", "Scalar p / 2 /;"), ("Set p / a /;", "Set p / b /;"),
                              ("Parameter p(*) / a 1 /;", "Parameter p(*) / b 1 /;")):
            with self.subTest(first):
                self.refused(f"{first}\n{second}", "'p'", "already got its data", "$onMulti", line=2)
                self.run_source(f"{first}\n$onMulti\n{second}")
        self.assertEqual(self.value("Scalar r; Scalar r / 2 /;"), 2)

    def test_the_line_of_the_entry(self):
        self.refused("Set i / a /;\nParameter p(i) /\na 1\nc 2 /;", "'c'", line=4)
        self.refused("Set i / a /;\nSet s(i) /\na\nc /;", "'c'", line=4)
        self.refused("Set i / a /;\nTable t(i,*)\n    x\na   1\nc   2;", "'c'", line=5)

    def test_text_after_a_quoted_text(self):
        self.refused("Set i / a 'first, b 'second' /;", "second", "closing quote")

    def test_labels(self):  # UG_GAMSPrograms, "Labels"
        self.refused(f"Set i / {'a' * 64} /;", "64 characters", "63")
        self.assertEqual(self.run_source(f"Set i / {'a' * 63}, 'x y', 2030, a-b+c_d /;").sets["i"].elements,
                         [("a" * 63,), ("x y",), ("2030",), ("a-b+c_d",)])
        for data in ("R&D", "a, _b", "a?", "50%"):
            self.refused(f"Set i / {data} /;", "needs quotes")
            self.refused(f"Parameter p(*) / {data.split()[-1]} 5 /;", "needs quotes")
        self.refused("Table t(*,*)\n    x$y\na   1;", "'x$y'", "needs quotes", line=2)
        self.refused('Set i / "Ä", "ä" /;', "does not tell")  # two labels in GAMS, one here

    def test_empty_set_in_the_data_of_another(self):
        """The preprocessor knows the elements of k (as in MANAGE-WB, where $loadDC checks a domain)."""
        ctx = self.run_source("$onEmpty\nSet i / a, b /, none(i) / /;\nSet k(i) / set.none, b /;\n$eval n card(k)\nScalar r / %n% /;")
        self.assertEqual(ctx.params["r"].get(()), 1)

    def test_products_are_limited(self):
        self.refused("Set s(*,*,*,*) / (1*100).(1*100).(1*100).(1*100) /;", "exceeding maximum")

    def test_constants(self):  # "Constant Evaluation"
        self.assertEqual(self.value("Scalar r / [ 1/4 + sqrt(4) ] /;"), 2.25)
        self.assertEqual(self.values("Parameter r(*) / a [pi/2], b {1/4}, c = [ 2 ** 3 ] /;"),
                         {("a",): 3.141592653589793 / 2, ("b",): 0.25, ("c",): 8})
        self.assertEqual(self.values("Table r(*,*)\n     x      y\na    [1/4]  2;"), {("a", "x"): 0.25, ("a", "y"): 2})
        self.assertEqual(self.run_source("Variable x / up [3*2] /;").vars["x"].upper[()], 6)
        self.refused("Scalar a / 5 /;\nScalar b\n/ [a*2] /;", "constant expression", "'a'", line=3)
        self.refused("Scalar b / [1/0] /;", "constant expression")

    def test_set_table(self):  # UG_SetDefinition, "Multi-Dimensional Sets"
        body = "\n      x      y\na     yes    no\nb            1;"
        for head in ("Set Table s(*,*)", "Set s(*,*);\nTable s(*,*)"):
            with self.subTest(head):
                self.assertEqual(self.run_source(head + body).sets["s"].elements, [("a", "x"), ("b", "y")])
        self.assertEqual(self.run_source(
            "Set Table s(*,*)" + body + "\n$ifthen setType s\n$set found 1\n$endif\nScalar r / %found% /;").params["r"].get(()), 1)


class NameAndNumberTests(Case):
    """UG_GAMSPrograms, "Identifiers", "Reserved Words" and "Numbers"."""

    def test_names_of_values(self):
        for name in ("eps", "inf", "na", "no", "undf", "yes", "EPS"):
            for kind in ("Set {} / a /;", "Scalar {} / 5 /;", "Variable {};", "Equation {};", "Set t / 1 /; Alias (t, {});"):
                with self.subTest(name=name, kind=kind):
                    self.refused(kind.format(name))
        self.refused("Scalar a;\nScalar eps / 0.5 /;", "reserved word", line=2)

    def test_identifiers(self):
        self.all_refused(("Scalar _a;", "Scalar é;", f"Scalar {'a' * 64};"), "not a valid name")
        for name in ("a" * 63, "a_1", "lt", "using", "sameas"):
            self.assertEqual(self.value(f"Scalar {name} / 3 /, r; r = 2;"), 2)

    def test_numbers(self):
        self.all_refused(("Scalar a / 1_000 /;", "Scalar a / 1e300 /;", "Scalar a; a = 1e300;", "Scalar a / \u0661\u0662 /;"))
        self.assertEqual(self.value("Scalar r / 1.e299 /;"), 1e299)

    def test_utf_16(self):
        self.refused("Scalar a;".encode("utf-16").decode("cp1252"), "UTF-16", "UTF-8")

    def test_undf(self):  # UG_DollarControlOptions, "$onUNDF"
        self.refused("Scalar a / undf /;", "$onUNDF")
        self.assertNotEqual(self.value("$onUNDF\nScalar r / undf /;"), self.value("$onUNDF\nScalar r / undf /;"))

    def test_dimensions(self):
        self.refused(f"Parameter p({','.join('*' * 21)});", "21", "20")
        self.run_source(f"Parameter p({','.join('*' * 20)});")


class ExpressionTests(Case):
    def test_or_xor_imp_eqv(self):
        """UG_CondExpr, Table 5: the same precedence, evaluated from left to right."""
        for text, expected in (
            ("1 or 1 xor 1", 0), ("1 xor 1 or 1", 1), ("0 imp 0 or 1", 1), ("1 or 1 imp 0", 0), ("0 eqv 1 or 1", 1),
            ("1 or 0 eqv 0", 0), ("1 or 1 and 0", 1), ("1 -> 0 or 1", 1), ("1 or (1 xor 1)", 1),
        ):
            with self.subTest(text):
                self.assertEqual(self.value(f"Scalar r; r = ({text});"), expected)
                if "->" not in text:
                    self.assertEqual(self.value(f"$eval x {text}\nScalar r / %x% /;"), expected)

    def test_lags(self):  # UG_OrderedSets
        self.refused(F + "Parameter r;\nr = sum(i, f(i+1+1));", "parentheses", line=4)
        self.assertEqual(self.value(F + "Parameter r; r = sum(i, f(i+(1+1)));"), 3)

    def test_order_of_a_dynamic_set(self):  # UG_OrderedSets, error 198
        source = SETS + "Set d(i); d('i2') = yes; Scalar r;\n"
        self.refused(source + "r = sum(d, ord(d));", "'d'", "error 198", "$offOrder", line=3)
        self.refused(source + "Parameter q(i); q(i) = 1; r = sum(d, q(d+1));", "'d'", "error 198")
        self.assertEqual(self.value(source + "r = sum(d(i), ord(i));"), 2)
        self.assertEqual(self.value(source + "$offOrder\nr = sum(d, ord(d));\n"), 1)

    def test_acronyms(self):  # UG_DataEntry, "Acronyms"
        source = "Acronym monday; Scalar a / monday /, r;\n"
        for expression in ("monday + 1", "monday < 2", "-monday"):
            with self.subTest(expression):
                self.refused(source + f"r = {expression};", "'monday'", "no numerical value", line=2)
        self.assertEqual(self.value(source + "r = (a = monday);"), 1)

    def test_nesting(self):
        deep = "(" * 90 + "1" + ")" * 90
        self.assertEqual(self.value(f"Scalar r; r = {deep};"), 1)
        self.assertEqual(self.value(f"Scalar r; r = {'abs(' * 80}-2{')' * 80};"), 2)
        chain = "".join(f"elseif r = {n}, r = 0;\n" for n in range(2, 3000))
        self.assertEqual(self.value(f"Scalar r / 5000 /; if(r = 1, r = 0;\n{chain}else r = 7);"), 7)
        self.refused(f"Scalar r;\nr = {'(' * 50000}1{')' * 50000};", "nested too deeply", line=2)


class StatementTests(Case):
    def test_declarations_inside_control_structures(self):
        """UG_FlowControl: neither declarations nor equation definitions."""
        inner = ("Scalar b;", "Set k / 1 /;", "Variable x;", "Equation e;", "Model m / all /;")
        outer = ("if(1,\n{});", "Set i / 1 /; loop(i,\n{});", "Scalar k; for(k = 1 to 2,\n{});", "while(0,\n{});", "repeat(\n{} until 1);")
        for frame in outer:
            for statement in inner:
                with self.subTest(frame=frame, statement=statement):
                    self.refused(frame.format(statement), "inside", "declar", line=2)
        self.refused(LP + "Equation e; if(1,\ne.. x =l= 1);", "'e'", "inside 'if'")

    def test_loop_set_changes(self):  # UG_FlowControl, "The Loop Statement"
        source = SETS + "Set d(i); d(i) = yes; Scalar r / 0 /;\n"
        self.refused(source + "loop(d,\nd('i2') = no; r = r + 1);", "'d'", "controls the loop", line=4)
        self.assertEqual(self.value(source + "loop(i, d(i) = no; r = r + 1);"), 3)
        # "The index_list is the controlling domain of the loop", so it holds for d(i); a condition may change
        self.refused(source + "loop(d(i), d(i) = no);", "controls the loop")
        self.assertEqual(self.value(source + "loop(i$d(i), d(i+1) = no; r = r + 1);"), 2)

    def test_for_needs_a_scalar(self):
        self.refused("Scalar r / 0 /;\nfor(kk = 1 to 3, r = r + 1);", "'kk'", "never declared", line=2)

    def test_solve_needs_a_type(self):  # UG_ModelSolve, "The Solve Statement"
        self.refused(LP + "Model m / all /;\nSolve m minimizing z;", "model type", "using", line=3)

    def test_abort_condition(self):  # UG_FlowControl, "The Abort Statement"
        self.refused("Scalar a / 1 /;\nabort.noError(a) 'text';", "'$'", line=2)
        self.run_source("Scalar a / 1 /; abort.noError$(a) 'text';")

    def test_empty_declarations(self):
        for kind in ("Set", "Sets", "Scalar", "Parameter", "Variable", "Positive Variable", "Equations", "Model", "File", "Acronym"):
            for end in (";", ""):
                with self.subTest(kind=kind, end=end):
                    self.refused(f"Scalar a;\n{kind}{end}", "name is missing", line=2)

    def test_domain_with_an_open_comma(self):
        self.refused("Set i / 1 /;\nParameter p(i,);", "after ','", line=2)

    def test_errors_of_a_solve_have_a_line(self):
        self.refused(LP + "Model m / all /;\nSolve m using lp minimizing nothing;", "'nothing'", line=3)
        self.refused(LP + "Positive Variable y; Equation q; q.. x*x =l= 9; Model m / all /;\nSolve m using lp minimizing z;", line=3)


class FilterTests(Case):
    """loop(i(jjj), ...): i stands for the element that the loop is at."""

    TREE = ("Set i / i1*i10 /, ii(i), j(i) / i1*i9 /, jj(j) / i1*i8 /, jjj(jj) / i1*i7 /;\n"
            "Parameter p(i), q(i), r; p(i) = ord(i);\n")

    def test_assignments_in_a_loop(self):  # UG_FlowControl, "The Loop Statement"
        elements = [f"i{n}" for n in range(1, 8)]
        found = self.run_source(self.TREE + "loop(i(jjj), ii(i) = yes);")
        self.assertEqual([key for key, in found.sets["ii"].elements], elements)
        for body in ("q(i) = p(jjj)", "q(i)$p(i) = p(i)", "if(1, q(i) = p(i))", "q(jjj) = p(i)", "q(i(jjj)) = p(i)"):
            with self.subTest(body):
                found = self.values(self.TREE + f"loop(i(jjj), {body});", "q")
                self.assertEqual(found, {(name,): n for n, name in enumerate(elements, 1)})
        found = self.run_source(self.TREE + "Variable x(i); loop(i(jjj), x.up(i) = p(jjj));").vars["x"]
        self.assertEqual([found.upper[f"i{n}",] for n in (1, 7, 8)], [1, 7, float("inf")])

    def test_results_of_solves_in_a_loop(self):  # UG_ModelSolve, "Loop: One Model, Different Data"
        source = LP.replace("x =g= 2", "x =g= 2*k") + "Model m / all /; Set pp / p1*p3 /, p(pp) / p1*p3 /; Parameter r(*,pp);\n"
        found = self.values("Scalar k / 0 /;\n" + source + "loop(p(pp), k = ord(pp); solve m using lp min z; r('z',p) = z.l);")
        self.assertEqual(found, {("z", f"p{n}"): 2.0 * n for n in (1, 2, 3)})

    def test_other_places(self):  # UG_CondExpr, "Filtering Sets"
        for source, value in (
            ("r = sum(i(jjj), p(i));", 28), ("r = sum(i(jjj), p(jjj));", 28), ("r = prod(i(jjj), 2);", 128),
            ("r = smin(i(jjj), p(i));", 1), ("r = smax(i(jjj), p(i));", 7), ("q(i(jjj)) = 1; r = sum(i, q(i));", 7),
            ("r = 0; loop(i(jjj)$(p(i) > 2), r = r + p(i));", 25),
            ("r = 0; loop(i(jjj), r = r + sum(i, 1));", 70),  # controlled again
            ("Variables x(i), z; Equations e(i), o; e(i(jjj)).. x(i) =g= p(i); o.. z =e= sum(i(jjj), x(i));"
             "Model m / all /; Solve m using lp min z; r = z.l;", 28),
        ):
            with self.subTest(source):
                self.assertEqual(self.value(self.TREE + source), value)


class ImplicitSetTests(Case):
    """UG_SetDefinition, "Implicit Set Definition": only non-zero elements, and EPS, define a set."""

    def elements(self, source, name="j", **options):
        return [key for key, in self.run_source(source, **options).sets[name].elements]

    def test_zeros_add_no_element(self):
        for source, expected in (
            ("Set j; Parameter b(j<) / new-york 325, chicago 0, topeka eps /;", ["new-york", "topeka"]),
            ("Set i, j; Table d(i<,j<)\n    x  y  z\na   1  0\nb   2  0  eps;", ["x", "z"]),
            ("Set j; $onEps\nParameter b(j<) / a 0, b 1 /;", ["a", "b"]),
            ("Set j; Positive Variable x(j<) / a.l 0, b.up 3, c.lo 0, d.fx 0 /;", ["b", "d"]),
            ("Set j; $onMulti\nParameter b(j<) / a 1, b 0 /; Parameter b(j<) / a 0, c 2 /;", ["a", "c"]),
        ):
            with self.subTest(source):
                self.assertEqual(self.elements(source.replace("; $", ";\n$")), expected)

    def test_other_domains_are_checked(self):
        self.refused("Set a / u /, j;\nParameter p(a,j<) / v.x 0 /;", "'v' is not a member of set 'a'", line=2)

    def test_loaded_data(self):
        with tempfile.TemporaryDirectory() as folder:
            zeros = GdxSymbol("q", "par", 1, domain=["*"], records={("m",): 0.0, ("n",): 2.0, ("o",): EPS})
            write_gdx(Path(folder, "z.gdx"), [zeros])
            for load in ("$load b=q", "$loadDC b=q"):
                with self.subTest(load):
                    runtime = GAMSRuntime(base_dir=folder)
                    found = runtime.run_source(f"Set j; Parameter b(j<);\n$gdxIn z.gdx\n{load}\n$gdxIn\ndisplay j;")
                    self.assertEqual(found.sets["j"].elements, [("n",), ("o",)])


if __name__ == "__main__":
    unittest.main()
