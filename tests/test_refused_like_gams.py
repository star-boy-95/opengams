"""Programs that GAMS refuses are refused, with the line, the symbol and what to write instead.

Every test names the page of the GAMS documentation (https://www.gams.com/latest/docs/<page>.html) that
has the rule. The programs next to the refused ones are valid and keep their results.
"""

from __future__ import annotations

import itertools
import math
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.model import EPS, GdxSymbol, is_eps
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

    def test_index_restricted_by_a_set(self):  # UG_CondExpr, "Filtering Sets"
        self.assertEqual(self.values(SETS + "Parameter p(sub); p(sub(i)) = ord(i);", "p"), {("i1",): 1, ("i2",): 2})
        self.refused(SETS + "Set o(i) / i3 /; Parameter p(sub);\np(o(i)) = ord(i);", "'p'", "error 171", line=3)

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

    def test_later_declaration_cannot_hide_a_forward_reference(self):
        for statement in ("r = q;", "q = 1;", "display q;", "r = card(q);", "execute_load 'x', q;",
                          "execute_unload 'x', q;", "option clear=q;", "if(0, r=q;);"):
            for tail in ("Scalar q /5/;", "Scalar q; Scalar t /1/;"):
                with self.subTest(statement=statement, tail=tail):
                    self.refused(f"Scalar r;\n{statement}\n{tail}", "'q'", "error 140", line=2)

    def test_late_set_data_cannot_validate_an_earlier_label(self):
        for statement in ("p('b') = 9;", "r = p('b');", "loop(i, r = p('b'););"):
            with self.subTest(statement=statement):
                self.refused(f"Set i /a/; Parameter p(i) /a 1/; Scalar r;\n{statement}\n$onMulti\nSet i /b/;",
                             "Domain violation", "'b'", "error 170", line=2)

    def test_model_matches_must_be_declared_before_the_list(self):
        for assignment in ("", "x.l=1;"):
            for entry in ("e.x", "-e.x"):
                self.refused(f"Variable x; {assignment}\nModel m /{entry}/;\nEquation e; e..x=e=7; solve m using mcp;",
                             "'e'", "not a declared equation", line=2)
            self.refused(f"Variable x; Equation e; e..x=g=1;\n{assignment}\nModel m /e.y/;\nVariable y;",
                         "'y'", "not a variable", line=3)

    def test_plain_model_entries_keep_forward_declarations(self):
        for entry in ("e", "all - e"):
            self.run_source(f"Variable x; x.l=1; Model m /{entry}/; Equation e; e..x=e=7;")

    def test_forward_names_in_options_and_output(self):
        self.refused("Scalar r;\noption q:3;\nScalar q /1/;", "'q'", "error 140", line=2)
        self.refused("Set i /a/, k(*,*);\noption k(i:j);\nSet j /b/;", "'j'", "error 140", line=2)
        self.refused("Scalar r;\nput f 'hello';\nFile f /out.txt/;", "'f'", "error 140", line=2)
        self.refused("Scalar r;\nr=m.modelstat;\nModel m /all/;", "'m'", "error 140", line=2)

    def test_order_of_references_and_declarations(self):
        self.refused("Scalar q,r;\nr=q;\nScalar q /5/;", "error 141", line=2)
        self.refused("Variable x;\nx.l=3;\nSet i /a/; Variable x(i);", "changes its dimension", line=3)
        self.refused("Set i /a/; Parameter p(i) /a 1/; Variable x; Equation e;\n"
                     "e.. x=e=p('b'); Model m /all/; solve m using lp min x;\n$onMulti\nSet i /b/;",
                     "error 170", line=2)

    def test_literal_after_multidimensional_index(self):
        self.refused("Set i/a,b/, j/c,d/, k/x,y/, map(i,j)/a.c/; Parameter p(i,j,k)/a.c.x 7/; Scalar r;\n"
                     "r=sum(map,p(map,'bad'));\n$onMulti\nSet k/bad/;", "error 170", "'bad'", line=2)

    def test_labels_after_runtime_set_changes(self):
        head = "Set u /a,b/, i(u), s(u) /a/; Parameter p(i); "
        for change in ("i(u)=yes;", "loop(u, i(u)=yes;);", "option i<s;", "option s>=i;", "option i(s);"):
            with self.subTest(change=change):
                self.assertEqual(self.values(head + change + " p('a')=5;", "p"), {("a",): 5})
        for option in ("clear", "kill"):
            self.refused("Set i /a/; Parameter p(i);\n" + f"option {option}=i;\np('a')=5;", "Domain violation", line=3)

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

    def test_symbols_as_such_in_an_equation(self):
        """card(p), and the text and the attributes of a symbol, need no data; the values do."""
        head = "Set i / a, b /; Parameter price(i) 'Price', q(i); Variable z; Equation e; Model m / e /;\n"
        self.assertEqual(self.value(
            head + "e.. z =e= card(price.ts) + card(price) + sum(i, i.val$sameas(i,'x'));\nSolve m using lp min z; Scalar r; r = z.l;"), 5)
        self.refused(head + "e.. z =e= card(price.ts) + sum(i, price(i));\nSolve m using lp min z;", "'price'", "error 66")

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

    def test_option_that_stores_permutations(self):
        """UG_OptionStatement: "option all > a" gives values to the left side only, "option a >= b" to the right side."""
        head = "Set n / 1*2 /, i / a, b /; Parameter q(n,i), p(i), r;\n"
        self.refused(head + "option q > p;\nr = sum(i, p(i));", "'p'", "error 141", line=3)
        self.assertEqual(self.value(head + "p(i) = ord(i); option q > p; r = q('2','a');"), 2)
        self.assertEqual(self.value(head + "q('1',i) = 3; option q >= p; r = sum(i, p(i));"), 6)

    def test_implicit_assignment_around_the_solve(self):  # UG_DollarControlOptions, "$onImplicitAssign"
        source = "Scalar a, r; Variable z; Equation e; e.. z =e= a + 2; Model m / e /;\n"
        self.assertEqual(self.value(source + "$onImplicitAssign\nSolve m using lp min z;\n$offImplicitAssign\nr = z.l;"), 2)

    def test_text_of_a_symbol_without_data(self):  # UG_Put: .ts is the text of the symbol, not of its records
        self.run_source("Set t; Parameter price(t) price of steel; File f / o.txt /; put f, price.ts, t.ts;")

    def test_table_without_rows(self):
        """UG_DataEntry: "Table t(i,j);" only declares; with a header the data are given, and empty."""
        self.refused("Set i, j; Table t(i,j);\nScalar r; r = sum((i,j), t(i,j));", "no elements", line=2)
        self.refused("Set i / a /; Table t(i,i);\nScalar r; r = t('a','a');", "'t'", "no values", line=2)
        self.assertEqual(self.value("Set i / a /; Table t(i,i)\n   a\n;\nScalar r; r = t('a','a') + 1;"), 1)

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
    def test_blank_row_with_quoted_dots(self):
        self.assertEqual(self.value("Table t(*,*,*)\n                x\n'v1.0'. b\n'v1.1'. c       3;\n"
                                    "Scalar r; r=t('v1.1','c','x');"), 3)

    def test_continuation_cannot_swallow_a_value(self):
        self.refused("Table t(*,*,*)\n       x\na.\nb.     2;", "Incomplete table row")

    def test_embedded_table_labels(self):
        for table, heading in (("Table t(*,*)", "x"), ("Variable Table t(*)", "l")):
            self.refused(f"$onEmbedded\n{table}\n             {heading}\n(a 2,b 3)    4;", "Embedded values")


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

    def test_column_in_two_parts(self):  # "A specific column can appear only once in the entire table"
        self.refused(self.HEAD + "       x\na      1\n+      x\nb      2;", "column label 'x'", "more than once", line=5)

    def test_a_statement_ends_the_table(self):
        """As in the test library (eval03, vardat05); such a line is a row if a value follows the word."""
        head = "Set u / a, b, set, display /; Table t(u,u)\n    a  b\n"
        for end in ("Scalar r; r = t('a','b');", "Parameters\n q(u) text\n r;\nr = t('a','b');"):
            with self.subTest(end):
                source = f"{head}a   1  2\n{end}"
                self.assertEqual(self.value(source), 2)
        found = self.run_source(f"{head}set inf 5\ndisplay\nset.a\n;".replace("set.a\n", "")).params["t"].values
        self.assertEqual(found, {("set", "a"): float("inf"), ("set", "b"): 5})
        self.assertEqual(self.value("Set i; Table t(i<,*)\n   a\nx  1\ny  2\nSet k / k1 /;\n$eval n card(i)\nScalar r / %n% /;"), 2)

    def test_continued_table(self):
        self.assertEqual(self.values(self.HEAD + "       x\na      1\nb      2\n+      y\na      3\nb      4;", "t"),
                         {("a", "x"): 1, ("b", "x"): 2, ("a", "y"): 3, ("b", "y"): 4})


class DataListTests(Case):
    def test_acronym_in_tuple_is_a_single_value(self):
        head = "Acronym foo, bar;\n$onEmbedded\n"
        self.assertEqual(self.value(head + "Parameter p(*) /(a foo)/; Scalar r; r=p('a')=foo;"), 1)
        for data in ("(a foo) 2", "(a 2) foo", "(a foo).(b 2)"):
            self.refused(head + f"Parameter p /{data}/;", "acronym")

    def test_incomplete_group_continues_to_outer_value(self):
        ctx = self.run_source("$onEmbedded\nParameter p(*) / (a 2,b)\n 10 /;")
        self.assertEqual(ctx.params["p"].values, {("a",): 20, ("b",): 10})

    def test_outer_variable_factor_requires_switch(self):
        self.refused("Variable x(*) / (a 1,b 2).l 3 /;", "$onEmbedded")

    def test_embedded_values_are_not_label_positions(self):
        ctx = self.run_source("$onEmbedded\nParameter p(*,*) / (a = [1 + 2], b = 4) .3 4 /;")
        self.assertEqual(ctx.params["p"].values, {("a", "3"): 12, ("b", "3"): 16})
        ctx = self.run_source("Set i /x,y/; Parameter p(*,*) / ('value:1','value:2'):#i 5 /;")
        self.assertEqual(ctx.params["p"].values, {("value:1", "x"): 5, ("value:2", "y"): 5})
        self.refused("Parameter p(*,*) / (a 2,b 3).(c 5) 7 /;", "$onEmbedded")
        self.refused("Equation e(*,*) / 1.(a 2,b 3).l 5 /;", "$onEmbedded")

    def test_inner_products_without_switch(self):
        """GAMS test library vardat04 uses the same two inner factors for x.l and px without $onEmbedded."""
        src = ("Set i /1*3/, j /a*c/;\n$set update (1 1,2 2,3 3).(a 1.1,b 1.2,c 1.3).l\n"
               "Variable x(i,j) /%update%/; Parameter px(i,j,*) /%update%/; Equation e(i,j) /%update%/;")
        ctx = self.run_source(src)
        expected = {(str(i), j): i * factor for i in range(1, 4) for j, factor in zip("abc", (1.1, 1.2, 1.3))}
        self.assertEqual(ctx.vars["x"].level, expected)
        self.assertEqual(ctx.eqs["e"].level, expected)
        self.assertEqual(ctx.params["px"].values, {(*key, "l"): value for key, value in expected.items()})

    def test_complete_inner_values_end_at_newline(self):
        ctx = self.run_source("$onEmbedded\nParameter p(*) / (a 2,b 3)\n c 7 /;\n"
                              "$offEmbedded\nVariable x(*) / (a 2,b 3).l\n c.l 7 /;")
        self.assertEqual(ctx.params["p"].values, {("a",): 2, ("b",): 3, ("c",): 7})
        self.assertEqual(ctx.vars["x"].level, ctx.params["p"].values)
        self.refused("Parameter p(*) /(a 2,b)\n c 7/;", "missing value")
        self.refused("Parameter p(*) /(a 2,b 3) = /;", "Missing number")
        self.refused("$onEmbedded\nParameter p(*) / (a 10,b 20)\n 2 5\n 3 /;", "missing value")
        ctx = self.run_source("Variable x(*,*) /1.(a 1,b 2).l\n2.(a 3,b 4).l/;")
        self.assertEqual(ctx.vars["x"].level[("2", "a")], 3)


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

    def test_references_to_sets(self):
        head = "Set i / a, b /, one / a /;\n"
        self.refused(head + "Parameter p(i) / #one 1,\na 2 /;", "Label 'a'", "more than once", line=3)
        self.refused(head + "Parameter p(i) / #i 1,\n#i 2 /;", "Label '#i'", "more than once", line=3)
        self.refused(head + "Parameter p(i,i) / #i:#i 1,\n#i:#i 2 /;", "Label '#i:#i'", line=3)
        self.assertEqual(self.values(head + "$onMulti\nParameter r(i) / a 1, #i 2, a 3 /;"), {("a",): 3, ("b",): 2})

    def test_switches_inside_the_data(self):
        """UG_DollarControlOptions: a switch counts from its line on, so for a value it is the state at the value."""
        head = "Set i / a, b /;\n"
        kind = "; Scalar r; r = mapVal(p('b'));"
        self.assertEqual(self.value(head + "Parameter p(i) / a 1\n$onUNDF\nb undf\n$offUNDF\n/" + kind), 4)
        self.assertEqual(self.value(head + "Parameter p(i) / a 1\nb\n$onUNDF\nundf\n$offUNDF\n/" + kind), 4)
        self.refused(head + "$onUNDF\nParameter p(i) / a 1\n$offUNDF\nb undf /;", "$onUNDF", line=5)
        self.assertEqual(self.value(head + "Parameter p(i) / a 1\nb\n$onEps\n0\n$offEps\n/" + kind), 8)
        self.assertEqual(self.value(head + "Parameter p(i) / a 1\n$onEps\nb\n$offEps\n0 /" + kind), 0)
        self.assertEqual(self.values(head + "Parameter r(i) / a 1\n$onMulti\na 2\n$offMulti\nb 3 /;"), {("a",): 2, ("b",): 3})
        self.refused(head + "$onMulti\nParameter p(i) / a 1\n$offMulti\na 2 /;", "'a'", "more than once", line=5)
        self.refused("Set i / a\n$onMulti\na\n$offMulti\na /;", "'a'", "more than once", line=5)
        self.assertEqual(self.values("Table r(*,*)\n     x\na    1\n$onMulti\na    2\n$offMulti\nb    3;"), {("a", "x"): 2, ("b", "x"): 3})
        self.assertEqual(self.run_source("Variable x(*) / a.lo 1\n$onMulti\na.lo 2\n$offMulti\n/;").vars["x"].lower[("a",)], 2)
        self.refused("Variable x(*) / a.lo 1\na.lo 2 /;", "'a.lo'", "more than once", line=2)

    def test_switches_inside_an_include(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "part.inc").write_text("$onMulti\n$onUNDF\na undf\n$offUNDF\n$onEps\nb 0\n$offEps\n$offMulti\n")
            head = "Set i / a, b, c /;\nParameter p(i) / a 1\n$include part.inc\nc "
            runtime = GAMSRuntime(base_dir=folder)
            found = runtime.run_source(head + "0 /; Scalar r; r = 100*mapVal(p('a')) + 10*mapVal(p('b')) + mapVal(p('c'));")
            self.assertEqual(found.params["r"].get(()), 480)
            for rest, message in (("undf /;", "$onUNDF"), ("1\nc 2 /;", "more than once")):
                with self.assertRaises(OpenGAMSError) as caught:
                    GAMSRuntime(base_dir=folder).run_source(head + rest)
                self.assertIn(message, str(caught.exception))

    def test_empty_lists(self):  # UG_DollarControlOptions, "$onEmpty"
        for statement, error in (("Set i / /;", 460), ("Parameter p(*) / /;", 460), ("Scalar a / /;", 460), ("Variable x / /;", 460),
                                 ("Table t(*,*)\n   x\n;", 462)):
            with self.subTest(statement):
                self.refused("$offEmpty\n" + statement, f"error {error}", line=2)
                self.run_source(statement)

    def test_many_constants(self):
        """Reading a slash in brackets does not go through all the data before it: 8,000 records took seconds."""
        records = "\n".join(f"i{n} [1/4]" for n in range(8000))
        start = time.process_time()
        found = self.run_source(f"Set i;\nParameter p(i<) /\n{records} /;\n$eval n card(i)\nScalar r / %n% /;")
        self.assertEqual((found.params["r"].get(()), sum(found.params["p"].values.values())), (8000, 2000))
        self.assertLess(time.process_time() - start, 1.5)

    def test_the_line_of_the_entry(self):
        self.refused("Set i / a /;\nParameter p(i) /\na\n\nx1 /;", "'x1'", line=5)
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
        self.assertEqual(self.run_source('Set i / "Ä", "ä" /;').sets["i"].elements, [("Ä",), ("ä",)])  # two labels
        self.assertEqual(self.values('Parameter r(*) / "Ä" 1, "ä" 2 /;'), {("Ä",): 1, ("ä",): 2})
        self.refused('Set i / "Äa", "ÄA" /;', "'Äa'", "more than once")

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
        self.refused("Scalar b / [1/0 > 2] /;", "division by zero")
        for text, expected in (("sqrt ( 4 )", 2), ("logit(0.75)", 1.0986122886681098), ("logit(0.5)", 0), ("fact(4)", 24)):
            with self.subTest(text):
                self.assertAlmostEqual(self.value(f"Parameter r / [{text}] /;"), expected, places=14)
        self.refused("Scalar b / [fact(3.5)] /;", "fact()", "whole number", "3.5")
        self.refused("Scalar b / [max(3)] /;", "max()", "1 argument")

    def test_constants_and_formulas_agree(self):  # UG_CondExpr, "Mixed Logical Conditions", Table 5
        for text, expected in (
            ("2 * -3**2", -18), ("3*-3**2", -27), ("-3**2", -9), ("2**-1", 0.5), ("2**3**2", 64), ("-2**2 + 5", 1), ("3 - -2", 5),
            ("0 -> 1", 1), ("1 -> 0", 0), ("1 <=> 0", 0), ("1 <= 0 <=> 0", 1), ("not not 0.5", 1), ("not 0 and 1", 1),
            ("1 or 1 xor 1", 0), ("6 / 2 * 3", 9), ("2 < 3 + 1", 1),
        ):
            for source in (f"Scalar r; r = {text};", f"Scalar r / [{text}] /;", f"$eval w {text}\nScalar r / %w% /;"):
                with self.subTest(source):
                    self.assertEqual(self.value(source), expected)

    def test_nested_brackets(self):
        source = ("Set i / a, b /; Parameter p(i) / a [ [1 + 2] / 3 ], b {[8/2]*2} /;\n$eval n card(i)\n"
                  "Table t(i,i)\n    a           b\na   [[6]/{3}]   [1/4] ;\nScalar r / [ [ [1] ] / 4 ] /; r = r + %n%;")
        found = self.run_source(source)
        self.assertEqual((found.params["p"].values, found.params["t"].values, found.params["r"].get(())),
                         ({("a",): 1, ("b",): 8}, {("a", "a"): 2, ("a", "b"): 0.25}, 2.25))
        self.refused("Scalar a / [ [1 + 2 / 3 ] /;", "missing ')'", line=1)

    def test_undefined_constants(self):
        """The test library of GAMS (eval03, eval04) has the results for UNDF and INF after $onUNDF."""
        self.refused("Scalar a / [0/0] /;", "division by zero", line=1)
        self.refused("Scalar a / [inf - inf] /;", "$onUNDF", line=1)
        for text, expected in (
            ("0/0", "undf"), ("undf + 5", "undf"), ("5/0", "inf"), ("max(0,undf)", "undf"), ("min(undf,0)", "undf"), ("not undf", "undf"),
            ("undf and undf", "undf"), ("undf <= inf", "undf"), ("undf = undf", "1"), ("undf <> 1", "1"), ("ceil(-inf)", "-inf"),
            ("trunc(inf)", "inf"), ("power(3,1.5)", "undf"), ("power(3,2)", "9"), ("ifthen(undf,1,2)", "undf"), ("sign(undf)", "undf"),
            ("fact(-1)", "undf"), ("fact(167)", "undf"), ("1e200*1e200", "inf"), ("na", "na"), ("eps", "eps")):
            with self.subTest(text):
                self.assertEqual(self.value(f"$onUNDF\nScalar a / [{text}] /, b / {expected} /, r;\nr = 1$(a = b and mapval(a) = mapval(b));"), 1)

    def test_special_value_equality(self):
        for left in ("na", "undf"):
            for right in ("na", "undf"):
                for op in ("=", "<>"):
                    expr = f"({left} {op} {right})"
                    with self.subTest(expr):
                        source = f"$onUNDF\n$eval k {expr}\nScalars a /%k%/, b /[{expr}]/, r; r = {expr};"
                        params = self.run_source(source).params
                        self.assertEqual([params[n].get(()) for n in "abr"], [int((left == right) == (op == "="))] * 3)

    def test_functions_at_compile_time(self):  # UG_DollarControlOptions, "$eval" lists sameas and uniform
        found = self.run_source("$eval a uniform(2,3)\n$eval b uniform(2,3)\n$eval c sameas('X y', \"x Y\") + sameas (u,v)\n"
                                "Scalars a / %a% /, b / %b% /, c / %c% /;").params
        a, b = found["a"].get(()), found["b"].get(())
        self.assertTrue(2 <= a <= 3 and 2 <= b <= 3 and a != b)
        self.assertEqual(found["c"].get(()), 1)
        self.refused("Scalar a / [uniform(0,1)] /;", "random numbers", "a = uniform(0,1)", line=1)
        self.refused("$eval a normal(0,1)", "random numbers", line=1)
        self.refused("$ifE 0/0 $abort", "undefined", line=1)

    def test_cells_that_remove_elements(self):  # test library, onmulti5
        rows = "\n    j1  j2  j3\ni1  1   1   yes\ni2  0   1   no\n;\n"
        later = "\n    j1  j2  j3\ni1  no      1\ni2  1   0\n;\n"
        for first, second in (("Set Table s(i,j)", "Table s"), ("Set s(i,j); Table s(i,j)", "Set Table s(i,j)")):
            with self.subTest(first):
                found = self.run_source(f"{SETS}{first}{rows}$onMulti\n{second}{later}")
                self.assertEqual(sorted(found.sets["s"].elements), [("i1", "j2"), ("i1", "j3"), ("i2", "j1")])
        self.assertEqual(self.value(  # the same at compile time
            "Set s(*,*);\nTable s\n   a  b\na  1  1;\n$onMulti\nTable s\n   a  b\na  0;\n$eval n card(s)\nScalar r / %n% /;"), 1)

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
            self.assertEqual(self.value(f"Scalar {name} / 3 /, r; r = {name} + 1;"), 4)

    def test_numbers(self):
        self.all_refused(("Scalar a / 1_000 /;", "Scalar a / \u0661\u0662 /;"))
        self.assertEqual(self.value("Scalar r / 1.e299 /;"), 1e299)

    def test_utf_16(self):
        self.refused("Scalar a;".encode("utf-16").decode("cp1252"), "UTF-16", "UTF-8")

    def test_undf(self):  # UG_DollarControlOptions, "$onUNDF"
        self.refused("Scalar a / undf /;", "$onUNDF")
        self.assertEqual(self.value("$onUNDF\nScalar a / undf /, r; r = mapVal(a);"), 4)

    def test_default_digit_mode(self):  # UG_GamsCall, digit
        for decl in ("Scalar a /1e300/;", "Scalar a; a = 1e300;", "Scalar a /[1e300]/;"):
            with self.subTest(decl):
                self.assertEqual(self.value(decl + " Scalar r; r = mapVal(a);"), 4)
        self.assertEqual(self.value("Scalar a /1e-285/, r; r = mapVal(a);"), 8)
        with self.assertLogs("opengams", level="WARNING") as log:
            self.assertAlmostEqual(self.value("$onDigit\nScalar a /1e-275/, r; r = a * 1e275;"), 1)
        self.assertIn("595", log.output[0])

    def test_digit_call_option_and_switches(self):
        with self.assertRaisesRegex(OpenGAMSError, "error 106"):
            self.run_source("Scalar a /1e300/;", gams_args={"digit": "on"})
        source = "$offDigit\nScalar a /1e300/;\n$onDigit\nScalar r; r = mapVal(a);"
        self.assertEqual(self.run_source(source, gams_args={"digit": "on"}).params["r"].get(()), 4)

    def test_numbers_out_of_range(self):  # UG_DollarControlOptions, "$offDigit", with its numbers
        for number, error in (("222e299", "error 106"), ("1.0e-285", "error 594")):
            for source in ("Scalar a /\n{} /;", "Parameter p(*) / x\n{} /;", "Table t(*,*)\n   x\na  {};", "Scalar a; a =\n{};"):
                with self.subTest(source, number=number):
                    self.refused("$onDigit\n" + source.format(number), error, "$offDigit")
        for number, kind in (("222e299", 4), ("-222e299", 4), ("1.0e-275", 0), ("1.0e-285", 8), ("0.0e-300", 0)):
            for source in ("Scalar a / {} /;", "Scalar a; a = {};", "Parameter p(*) / x {} /; Scalar a; a = p('x');"):
                with self.subTest(source, number=number):
                    self.assertEqual(self.value(f"$offDigit\n{source.format(number)} Scalar r; r = mapVal(a);"), kind)
        self.assertEqual(self.value("$offDigit\nScalar r / 1.0e-275 /;"), 1e-275)

    def test_numbers_in_brackets(self):
        """They follow the rules for numbers outside."""
        self.refused("$onDigit\nScalar a / [1e400] /;", "too large", "$offDigit", line=2)
        self.refused("$onDigit\nScalar a /\n [1 + 1e-290] /;", "too close to 0", line=3)
        found = self.run_source("$offDigit\nScalars a / [1e400 + 1] /, b / [-1e-290] /, c / [1e-280] /, d / [1 + 1e-290] /, r;\n$onUNDF\n"
                                "r = 1$(mapval(a) = mapval(undf)) + 2$(mapval(b) = mapval(eps));").params
        self.assertEqual([found[n].get(()) for n in "cdr"], [1e-280, 1, 3])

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
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("other threads have a smaller stack")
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


class AttributeDataTests(Case):
    """UG_Variables, "Variable Attributes", UG_Equations and vardat01 to vardat05 of the test library."""

    @staticmethod
    def attributes(symbol):
        return {name: dict(getattr(symbol, name)) for name in ("level", "marginal", "lower", "upper", "scale") if getattr(symbol, name)}

    def test_lists_and_tables(self):
        """Variables and equations, lists and tables, give the same attributes."""
        head = "Set i / a, b, c /; Variable x(i); Equation e(i);\n"
        data = "/ a.l 1, (a,b).up 9, b.scale 5, c.m eps, b.(lo,m) [-1/2], a.lo 0 /;"
        table = "\n    l   m    up  lo    scale\na   1        9   0\nb       -0.5 9   -0.5  5\nc       eps\n;"
        for kind, name in (("Variable", "x"), ("Equation", "e")):
            expected = {"level": {("a",): 1}, "marginal": {("b",): -0.5, ("c",): 0}, "lower": {("a",): 0, ("b",): -0.5},
                        "upper": {("a",): 9, ("b",): 9}, "scale": {("b",): 5}}
            if kind == "Equation":
                del expected["lower"]["a",]  # its default
            for statement in (f"{kind} {name}(i) text {data}", f"{kind} Table {name}(i) text{table}", f"Table {name}(i){table}"):
                with self.subTest(statement):
                    ctx = self.run_source(head + statement)
                    symbol = (ctx.vars if name == "x" else ctx.eqs)[name]
                    self.assertEqual(self.attributes(symbol), expected)
                    self.assertTrue(is_eps(symbol.marginal["c",]))
        self.assertEqual(self.value("Set i / a, b /; Variable x(i) / #i.l 3 /; Scalar r; r = sum(i, x.l(i));"), 6)

    def test_clear_before_equation_definition_discards_explicit_zero(self):
        self.assertEqual(self.value("Variable x; Equation e /lo 0/;\n$clear e\ne.. x =l= 1; Scalar r; r=e.lo;"),
                         -float("inf"))

    def test_clear_equation_restores_type_bounds(self):
        for sense, expected in (("l", (-float("inf"), 0)), ("g", (0, float("inf")))):
            ctx = self.run_source(f"Variable x; Equation e /lo -2, up 7, m 3/; e.. x ={sense}= 1; "
                                  "Scalar a,b; a=e.lo; b=e.up;\n$clear e\n")
            self.assertEqual(tuple(ctx.params[n].get(()) for n in "ab"), expected)
            self.assertEqual(ctx.eqs["e"].marginal, {})

    def test_late_types_do_not_depend_on_trailing_data(self):
        for tail in ("", "Scalar t /1/;"):
            ctx = self.run_source("Variable x; Equation w; Scalars a,b,c; a=w.lo; b=w.up; c=x.lo; "
                                  "w.. x =l= 10; Positive Variable x; " + tail)
            self.assertEqual([ctx.params[n].get(()) for n in "abc"], [float("-inf"), 0, 0])

    def test_explicit_zero_bound_in_declaration(self):
        ctx = self.run_source("Set i /a,b/; Variable x(i); Equation w(i) /a.lo 0/, g /up 0/, n /lo 0, up 0/; "
                              "w(i).. x(i) =l= 10; g.. x('a') =g= 1; n.. x('b') =n= 2;")
        self.assertEqual(ctx.eqs["w"].bounds(("a",)), (0, 0))
        self.assertEqual(ctx.eqs["w"].bounds(("b",)), (float("-inf"), 0))
        for name in "gn":
            self.assertEqual(ctx.eqs[name].bounds(()), (0, 0))

    def test_explicit_zero_bound_before_definition(self):
        for sense, attr in (("l", "lo"), ("g", "up")):
            for tail in ("", "Scalar t /5/;"):
                source = f"Variable x; Equation e; e.{attr}=0; e.. x ={sense}= 1; Scalar r; r=e.{attr}; {tail}"
                self.assertEqual(self.value(source), 0)

    def test_equation_bounds_before_solve(self):  # vardat01
        inf = float("inf")
        for sense, bounds in (("l", (-inf, 0)), ("g", (0, inf)), ("e", (0, 0)), ("n", (-inf, inf))):
            with self.subTest(sense=sense), tempfile.TemporaryDirectory() as folder:
                ctx = GAMSRuntime(base_dir=folder).run_source(
                    f"Variable x; Equation w /l 5/; w.. x ={sense}= 10; Scalars a,b; a=w.lo; b=w.up; "
                    "display w.lo,w.up; execute_unload 'w.gdx', w; w.lo = -2; w.up = 3;")
                self.assertEqual(tuple(ctx.params[n].get(()) for n in "ab"), bounds)
                self.assertEqual(tuple(d.data for d in ctx.displays), bounds)
                with GdxFile(Path(folder, "w.gdx")) as gdx:
                    self.assertEqual(gdx.load("w").records[()][2:4], bounds)
                self.assertEqual(ctx.eqs["w"].bounds(()), (-2, 3))

    def test_data_of_an_equation_start_the_solve(self):
        source = "Variables x, z / fx 3 /; Equation e 'rule' / l 3, m -9, up 0 /; e.. x =g= z; Scalar r; r = e.l + e.m + z.lo + z.up;"
        self.assertEqual(self.value(source), 0)

    def test_equation_data_before_assignment_and_solve(self):
        for mode in ("", "$onMulti", "$onMultiR"):
            data = f"\n{mode}\nEquation e / l 2 /;\n"
            for before, after in ((data, ""), ("", data)):
                with self.subTest(mode=mode, before=before):
                    self.assertEqual(self.value(f"Equation e;{before}e.l = 4;{after}Scalar r; r = e.l;"), 4)
                    source = ("Variable z; Equation e; e.. z =e= 1; Model m /e/;"
                              f"{before}solve m using lp min z;{after}"
                              "Scalar r; r = e.l; Variable w; Equation price; price.. w =e= r;"
                              "Model nextModel /price/; solve nextModel using lp min w;")
                    ctx = self.run_source(source)
                    self.assertEqual([s.result.objective_value for s in ctx.solves], [1, 1])

    def test_equation_data_keep_assigned_records(self):
        attrs = ("l", "m", "lo", "up", "scale")
        data = "a.(l,m,lo,up,scale) 3, b.(l,m,lo,up,scale) 6"
        for mode, attr, default in itertools.product(("$onMulti", "$onMultiR"), attrs, (True, False)):
            value = int(attr == "scale") if default else 5
            with self.subTest(mode=mode, attr=attr, value=value):
                source = (f"Set i /a,b/; Equation e(i) /a.l 1/; e.{attr}('a') = {value};\n"
                          f"{mode}\nEquation e(i) /{data}/;")
                e = self.run_source(source).eqs["e"]
                for name, field in zip(attrs, e.fields()):
                    self.assertEqual((field["a",], field["b",]), (value if name == attr else 3, 6))

    def test_equation_data_keep_solved_records(self):
        source = ("Set i /a,b/; Variable z; Equation e(i); e('a').. z =e= 1; Model m /e/; "
                  "solve m using lp min z;\n$onMultiR\nEquation e(i) /(a,b).(l,m,lo,up,scale) 3/;")
        e = self.run_source(source).eqs["e"]
        self.assertEqual([tuple(f[k,] for f in e.fields()) for k in "ab"], [(1, 1, 1, 1, 3), (3, 3, 3, 3, 3)])

    def test_equation_data_keep_derived_values(self):
        source = ("Equation e; e.l = 5; e.lo = 2; e.up = 9; Equation e /l 1, lo 0, up 3/; "
                  "Scalar r; r = 10*e.range + e.slack;")
        self.assertEqual(self.value(source), 73)
        for attr in ("range", "slack"):
            self.refused(f"Equation e /{attr} 3/;", "Expected an attribute")

    def test_equation_data_after_a_bulk_assignment(self):
        runtime = GAMSRuntime()
        with unittest.mock.patch("opengams.lang.evaluator.BLANKET_SIZE", 1):
            e = runtime.run_source("Set i /a,b/, skip(i) /b/; Equation e(i); e.l(i)$(not skip(i)) = 0; e.m(i) = 4;\n"
                                   "$onMultiR\nEquation e(i) /a.l 2,b.l 3,a.m 5,b.m 6/;").eqs["e"]
        self.assertEqual([(e.level[k,], e.marginal[k,]) for k in "ab"], [(0, 4), (3, 4)])

    def test_equation_data_after_an_assignment_in_an_earlier_program(self):
        start = "Set i /a,b/, skip(i) /b/; Equation e(i); "
        for size, mode in itertools.product((1, 10 ** 5), ("$onMulti", "$onMultiR")):
            with self.subTest(size=size, mode=mode), unittest.mock.patch("opengams.lang.evaluator.BLANKET_SIZE", size):
                runtime = GAMSRuntime()
                runtime.run_source(start + "e.l(i)$(not skip(i)) = 0; e.m(i) = 4;")
                e = runtime.run_source(f"{mode}\nEquation e(i) /a.l 2,b.l 3,a.m 5,b.m 6/;").eqs["e"]
                self.assertEqual([(e.level[k,], e.marginal[k,]) for k in "ab"], [(0, 4), (3, 4)])
        # Over more than 100000 tuples the Rust engine stores such an assignment as a whole
        for first, expected in (("e.l(i) = 0;", (0, 0)), ("e.l(i)$(not skip(i)) = 0;", (3, 0)), ("e.l(i)$(not skip(i)) = 7;", (3, 7))):
            with self.subTest(first=first):
                runtime = GAMSRuntime()
                runtime.run_source(f"Set i /b,1*100001/, skip(i) /b/; Equation e(i); {first}")
                e = runtime.run_source("$onMulti\nEquation e(i) /b.l 3, 7.l 2/;").eqs["e"]
                self.assertEqual((e.level["b",], e.level["7",]), expected)

    def test_equation_data_after_a_solve_or_load_in_an_earlier_program(self):
        solve = "Variable z; Equation e; e.. z =e= 1; Model m /e/; solve m using lp min z;"
        with tempfile.TemporaryDirectory() as folder:
            GAMSRuntime(base_dir=folder).run_source(solve + "e.l = 8; execute_unload 'level.gdx', e;")
            for first, expected in ((solve, (1, 1, 7)), ("Equation e; execute_load 'level.gdx', e;", (8, 1, 1)),
                                    ("Equation e; execute_loadpoint 'level.gdx', e;", (8, 1, 7))):
                with self.subTest(first=first):
                    runtime = GAMSRuntime(base_dir=folder)
                    runtime.run_source(first)
                    e = runtime.run_source("$onMultiR\nEquation e /l 5, m 6, scale 7/;").eqs["e"]
                    self.assertEqual((e.level[()], e.marginal[()], e.scale[()]), expected)

    def test_bounds_of_an_equation_that_a_later_program_defines(self):
        runtime = GAMSRuntime()
        runtime.run_source("Set i /a,b/; Variable x(i); Equation e(i); e.lo('a') = 0;")
        ctx = runtime.run_source("e(i).. x(i) =l= 4; Parameter r(i); r(i) = e.lo(i);")
        self.assertEqual([ctx.params["r"].get((k,)) for k in "ab"], [0, -math.inf])

    def test_equation_data_fill_only_unloaded_records(self):
        with tempfile.TemporaryDirectory() as folder:
            attrs = ("l", "m", "lo", "up", "scale")
            for indexed, attr in itertools.product((False, True), attrs):
                head, domain, key, index = ("Set i /a,b/; ", "(i)", "a.", "('a')") if indexed else ("", "", "", "")
                head += f"Equation e{domain};\n"
                GAMSRuntime(base_dir=folder).run_source(
                    f"{head} Variable x; e{domain}.. x =e= 8; e.{attr}{index} = 8; execute_unload 'level.gdx', e;")
                data = f"Equation e{domain} /{key}(l,m,lo,up,scale) 3" + (", b.(l,m,lo,up,scale) 5" if indexed else "") + "/;\n"
                for directive, first in itertools.product(("$load", "$loadM", "$loadR", "$loadDC"), (True, False)):
                    with self.subTest(indexed=indexed, attr=attr, directive=directive, load_first=first):
                        load = f"$gdxin level.gdx\n{directive} e\n$gdxin\n"
                        source = (head + "$onMulti\n" + (load + data if first else data + load)
                                  + "$gdxout out.gdx\n$unload e\n$gdxout\n"
                                  + f"Variables x, y; Equation price; e{domain}.. x =e= 8; Scalar r; r = e.{attr}{index}; "
                                  "price.. y =e= r; Model report /price/; solve report using lp minimizing y; "
                                  "execute_unload 'runtime.gdx', e;")
                        ctx = GAMSRuntime(base_dir=folder).run_source(source)
                        self.assertEqual((ctx.params["r"].get(()), ctx.solves[0].result.objective_value), (8, 8))
                        expected = {("a",) if indexed else (): tuple(8 if a == attr else int(a == "scale") for a in attrs)}
                        if indexed:
                            expected["b",] = (5,) * 5
                        for file in ("out.gdx", "runtime.gdx"):
                            with GdxFile(Path(folder, file)) as gdx:
                                self.assertEqual(gdx.load("e").records, expected)

    def test_equation_defaults_do_not_reset_loaded_values(self):
        with tempfile.TemporaryDirectory() as folder:
            row = (0, 8, 2, 10, 5)
            write_gdx(Path(folder, "input.gdx"), [
                GdxSymbol("e", "equ", 1, domain=["i"], subtype="e", records={("a",): row})])
            ctx = GAMSRuntime(base_dir=folder).run_source(
                "Set i /a,b/; Equation e(i) /a.l 3, a.lo 0, a.scale 1, b.l 5/;\n"
                "$gdxin input.gdx\n$loadR e\n$gdxin\n$gdxout out.gdx\n$unload e\n$gdxout\n"
                "execute_unload 'runtime.gdx', e;")
            self.assertEqual(tuple(f["a",] for f in ctx.eqs["e"].fields()), row)
            for file in ("out.gdx", "runtime.gdx"):
                with GdxFile(Path(folder, file)) as gdx:
                    self.assertEqual(gdx.load("e").records, {("a",): row, ("b",): (5, 0, 0, 0, 1)})

    def test_replacing_load_leaves_other_equation_table_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            write_gdx(Path(folder, "level.gdx"), [
                GdxSymbol("e", "equ", 1, domain=["i"], subtype="e", records={("A",): (0, 8, 0, 0, 1)})])
            GAMSRuntime(base_dir=folder).run_source(
                "Set i /a,b,c/; Equation Table e(i)\n    l   m   scale\na   3   4\nb   5   eps\nc   0   0   1\n;\n"
                "$gdxin level.gdx\n$loadR e\n$gdxin\n$gdxout out.gdx\n$unload e\n$gdxout\n"
                "execute_unload 'runtime.gdx', e;")
            for file in ("out.gdx", "runtime.gdx"):
                with GdxFile(Path(folder, file)) as gdx:
                    records = gdx.load("e").records
                    self.assertEqual(records, {("a",): (0, 8, 0, 0, 1), ("b",): (5, EPS, 0, 0, 1)})
                    self.assertTrue(is_eps(records["b",][1]))

    def test_equation_data_after_execution_load(self):
        with tempfile.TemporaryDirectory() as folder:
            GAMSRuntime(base_dir=folder).run_source("Equation e; e.m = 8; execute_unload 'level.gdx', e;")
            for load in ("execute_load", "execute_loadpoint"):
                with self.subTest(load=load):
                    ctx = GAMSRuntime(base_dir=folder).run_source(
                        f"Equation e; {load} 'level.gdx', e;\n$onMultiR\nEquation e /l 3, m 4, lo 5, up 6, scale 7/;")
                    bounds = (0, 0, 1) if load == "execute_load" else (5, 6, 7)
                    self.assertEqual(tuple(f[()] for f in ctx.eqs["e"].fields()), (0, 8, *bounds))

    def test_compile_load_is_consumed_once(self):
        for indexed in (False, True):
            with tempfile.TemporaryDirectory() as folder:
                if indexed:
                    head = ("Set i /a,b/; Variable x(i), z; Equations e(i), obj; e(i).. x(i) =e= 1; "
                            "obj.. z =e= x('a'); Model m /e,obj/;")
                    var, domain, index = "x", "(i)", "('a')"
                else:
                    head = "Variable z; Equation e; e.. z =e= 1; Model m /e/;"
                    var, domain, index = "z", "", ""
                GAMSRuntime(base_dir=folder).run_source(
                    f"{head} e.l{domain} = 8; {var}.l{domain} = 8; execute_unload 'start.gdx', e, {var};")
                for load, mode, (kind, name), solve, key in itertools.product(
                    ("$load", "$loadM", "$loadR"), ("$onMulti", "$onMultiR"), (("Variable", var), ("Equation", "e")),
                    (True, False), ("a.", "b.") if indexed else ("",),
                ):
                    with self.subTest(load=load, mode=mode, name=name, solve=solve, key=key):
                        level = f"{name}.l{index}"
                        action = "solve m using lp min z;" if solve else f"{level} = 5;"
                        source = (f"{head} Scalars first, saved, finalVal; first = {level}; {action} saved = {level};\n"
                                  f"{mode}\n{kind} {name}{domain} /{key}m 9/;\n$gdxIn start.gdx\n{load} {name}\n$gdxIn\n"
                                  f"finalVal = {level}; Variable w; Equation price; price.. w =e= finalVal; "
                                  "Model nextModel /price/; solve nextModel using lp min w;")
                        ctx = GAMSRuntime(base_dir=folder).run_source(source)
                        expected = 1 if solve else 5
                        self.assertEqual([ctx.params[n].get(()) for n in ("first", "saved", "finalval")],
                                         [8, expected, expected])
                        self.assertEqual(ctx.solves[-1].result.objective_value, expected)

    def test_empty_replacing_attribute_lists(self):
        ctx = self.run_source("Set i /a/; Variable x(i) /a.l 3/; Equation e(i) /a.m 7/;\n"
                              "$onMultiR\nVariable x(i) / /; Equation e(i) / /;")
        self.assertEqual(ctx.vars["x"].level, {})
        self.assertEqual(ctx.eqs["e"].marginal, {})

    def test_multir_replaces_variable_lists_and_tables(self):
        ctx = self.run_source("Set i /a,b,c/; Variable v(i) /#i.l 3/; Variable Table w(i)\n"
                              "   l\na  1\nb  2\nc  3;\n$onMultiR\nVariable v(i) /c.l 3/; "
                              "Variable Table w(i)\n   l\nb  2;")
        self.assertEqual(ctx.vars["v"].level, {("c",): 3})
        self.assertEqual(ctx.vars["w"].level, {("b",): 2})
        self.assertEqual(self.value("Variable x /lo 3/;\n$onMultiR\nVariable x /l 2/; Scalar r; r=x.lo;"), -float("inf"))

    def test_variable_data_precede_assignments(self):
        for mode in ("$onMulti", "$onMultiR"):
            with self.subTest(mode=mode):
                head = f"Variable x /lo 3/; x.l = 5;\n{mode}\n"
                self.assertEqual(self.value(head + "Variable x /lo 4/; Scalar r; r = x.l + x.lo;"), 9)
                self.assertEqual(self.value(head + "Variable x /l 2/; Scalar r; r = x.l + x.lo;"),
                                 8 if mode == "$onMulti" else -float("inf"))

    def test_late_data_do_not_change_an_earlier_solve(self):
        for mode in ("$onMulti", "$onMultiR"):
            with self.subTest(mode=mode):
                source = ("Set i /a/; Alias(i,ii); Variable x(i) /a.lo 1/, z; Equation obj; obj.. z =e= x('a'); "
                          f"Model m /obj/; solve m using lp min z;\n{mode}\n"
                          "Variable x(i) /a.lo 2/; Variable x(ii) /a.lo 1/; solve m using lp min z;")
                self.assertEqual([s.result.objective_value for s in self.run_source(source).solves], [1, 1])

    def test_late_data_keep_symbols_in_step(self):
        source = ("Set i /a/; Alias(i,ii); Variables x(i) /a.l 1/, y(i) /a.l 1/; "
                  "abort$(x.l('a') <> y.l('a')) 'different starts';\n$onMulti\n"
                  "Variables x(i) /a.l 3/, y(ii) /a.l 3/; Scalar r; r = sum(i,x.l(i)+y.l(i));")
        self.assertEqual(self.value(source), 6)

    def test_attribute_data_do_not_move_other_declarations(self):
        for mode in ("$onMulti", "$onMultiR"):
            for data in ("Variable x /l 0/;", "Equation e /m 2/;"):
                for decl, value in (("Scalar d /{}/;", "d"), ("Parameter d(*) /a {}/;", "d('a')"),
                                    ("Set d /i1*i{}/;", "card(d)")):
                    if value == "card(d)" and mode != "$onMultiR":
                        continue
                    with self.subTest(mode=mode, data=data, decl=decl):
                        source = (f"{decl.format(1)} Variable x; Equation e; e.. x =e= {value}; Model m /e/;\n"
                                  f"solve m using lp min x;\n{mode}\n{decl.format(2)}\n{data}\n"
                                  f"{decl.format(1)}\nsolve m using lp min x;")
                        self.assertEqual([s.result.objective_value for s in self.run_source(source).solves], [1, 1])

    def test_late_attributes_and_parameter_data_precede_assignment(self):
        for mode in ("$onMulti", "$onMultiR"):
            for extra in ("", "Variable x /l 1/;", "Equation e /m 1/;"):
                with self.subTest(mode=mode, extra=extra):
                    source = f"Variable x; Equation e; Parameter p; p = 5;\n{mode}\nParameter p /2/; {extra}"
                    self.assertEqual(self.value(source, "p"), 5)

    def test_late_attributes_fill_implicit_sets_before_assignment(self):
        source = ("Set i; Variable x(i<) /a.l 1/; Scalar r; r = card(i); x.l('a') = 5;\n"
                  "$onMulti\nVariable x(i) /a.l 2, b.l 3/; r = 100*r + 10*card(i) + sum(i,x.l(i));")
        self.assertEqual(self.value(source), 228)

    def test_late_type_sets_the_defaults_before_data(self):
        source = ("Variable x; Scalar q; q = 1; Integer Variable x /lo -inf/; "
                  "Equation e; e.. x =g= -5; Model m /e/; solve m using mip min x;")
        ctx = self.run_source(source)
        self.assertEqual(ctx.vars["x"].lower[()], float("-inf"))
        self.assertEqual(ctx.solves[0].result.objective_value, -5)
        self.assertEqual(self.value("Variable x; Scalar r; r = 1; Integer Variable x; r = x.lo; Variable x /lo 3/;"), 3)

    def test_late_data_supply_the_domain(self):
        self.assertEqual(self.value("Set i /a/; Variable x; Scalar r; r = x.l('a'); Variable x(i) /a.l 3/;"), 3)
        for kind in ("Variable", "Equation"):
            for split in (False, True):
                with self.subTest(kind=kind, split=split):
                    runtime = GAMSRuntime()
                    head = f"Set i; {kind} x; Scalar q, r;"
                    if split:
                        runtime.run_source(head)
                        head = ""
                    ctx = runtime.run_source(f"{head} q = 1; {kind} x(i<) /a.l 3/; r = x.l('a');")
                    self.assertEqual(ctx.params["r"].get(()), 3)
                    self.assertEqual(ctx.sets["i"].elements, [("a",)])

    def test_late_data_use_the_current_set(self):
        for ref in ("#j", "set.j"):
            for mode in ("$onMulti", "$onMultiR"):
                with self.subTest(ref=ref, mode=mode):
                    source = ("Set i /a,b/; Set j(i) /a/; Variable x(i); Scalar q, r; q = 1;\n"
                              f"{mode}\nSet j(i) /b/; Variable x(i) /{ref}.lo 3/; r = x.lo('b');")
                    self.assertEqual(self.value(source), 3)

    def test_late_data_wait_for_labels_and_keep_order(self):
        source = ("Set i /a/; Variable x(i); Scalar r; r = x.l('a');\n"
                  "$onMulti\nSet i /b/; Variable x(i) /b.l 3/; Variable x(i) /a.l 4/; "
                  "r = 100*r + sum(i,x.l(i));")
        self.assertEqual(self.value(source), 407)

    def test_late_attributes_keep_data_order(self):
        source = ("Scalar r; r = 0; Variable x /lo 3, up 7/; x.l = x.lo;\n"
                  "$onMulti\nVariable x /lo 4/;\n$onMultiR\nVariable x /lo 6, up 9/;\n"
                  "$onMulti\nVariable x /up 8/;\n$offMulti\nr = x.l + x.up;")
        self.assertEqual(self.value(source), 14)

    def test_loop_and_include_keep_their_order(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "more.inc").write_text("Scalar d /2/;\nVariable x /lo 3, l 2/;\n", encoding="utf-8")
            source = ("Set i /a,b/; Scalar d /1/; Variable x /lo 0/; Parameter r(i);\n"
                      "loop(i, x.l = d + x.lo; r(i) = x.l;);\n$onMulti\n$include more.inc\n"
                      "Scalar d /1/; Scalar t; t = x.l;")
            ctx = GAMSRuntime(base_dir=folder).run_source(source)
            self.assertEqual(ctx.params["r"].values, {("a",): 4, ("b",): 4})
            self.assertEqual(ctx.params["t"].get(()), 4)

    def test_nested_models_keep_replacements_in_order(self):
        for models in ("Model m /b/; Model k /m/;", "Models m /b/, n /b/; Model k /n/;"):
            with self.subTest(models):
                source = ("Variable z; Equations a,b; a.. z =e= 1; b.. z =e= 3; Model m /a/; z.l = 1;\n"
                          f"$onMultiR\n{models}\nVariable z /lo 0/; solve k using lp min z;")
                self.assertEqual(self.run_source(source).solves[0].result.objective_value, 3)

    def test_data_do_not_move_a_model_replacement(self):
        source = ("Variable z; Equation a; a.. z =e= 1; Model m /all/; solve m using lp min z;\n"
                  "$onMultiR\nEquation b; b.. z =e= 3; Model m /all - a/; Equation c; c.. z =e= 5; "
                  "Scalar r /2/; solve m using lp min z;")
        self.assertEqual([s.result.objective_value for s in self.run_source(source).solves], [1, 3])

    def test_variable_load_after_redeclaration(self):
        with tempfile.TemporaryDirectory() as folder:
            GAMSRuntime(base_dir=folder).run_source("Variable x; x.l=7; execute_unload 'x.gdx',x;")
            source = ("Variable x; Scalar a; a=x.l;\n$onMulti\nVariable x /l 2/;\n"
                      "$gdxIn x.gdx\n$load x\n$gdxIn\n")
            self.assertEqual(GAMSRuntime(base_dir=folder).run_source(source).params["a"].get(()), 7)

    def test_data_do_not_move_an_equation_replacement(self):
        source = ("Variable z; Equation e; e.. z =e= 1; Model m /all/; solve m using lp min z;\n"
                  "$onMultiR\ne.. z =e= 3; Equation e /l 2/; solve m using lp min z;")
        self.assertEqual([s.result.objective_value for s in self.run_source(source).solves], [1, 3])

    def test_the_type_stays(self):  # vardat01
        found = self.run_source("Integer Variable b; Variable b / up 1000 /; Positive Variable p; Free Variable p;").vars
        self.assertEqual((found["b"].var_type.value, found["b"].bounds(()), found["p"].var_type.value), ("integer", (0, 1000), "free"))

    def test_several_statements(self):
        head = "Equation z / l 30, up=500, m=-9 /;\n"
        self.refused(head + "Equation z / up 100 /;", "'z' already got its data", "$onMulti", line=2)
        self.assertEqual(self.attributes(self.run_source(head + "$onMulti\nEquation z / up 100, l 0 /;").eqs["z"]),
                         {"marginal": {(): -9}, "upper": {(): 100}})
        self.assertEqual(self.attributes(self.run_source(head + "$onMultiR\nEquation z / up 100 /;").eqs["z"]), {"upper": {(): 100}})

    def test_errors(self):
        head = "Set i / a, b /;\n"
        self.refused(head + "Variable x(i) /\na.l 1\nb 3 /;", "attribute", "'b'", "a.up 5", line=4)
        self.refused(head + "Equation e(i) / a.fx 3 /;", "attribute", "equation", line=2)
        self.refused(head + "Variable Table x(i)\n   l   red\na  1   2;", "attribute", "red", line=4)
        self.refused(head + "Variable x(i);\nTable x(i,i)\n   a\na  1;", "'x' is declared as one", "attributes")
        self.refused(head + "Variable x(i) /\na.l 1\nc.l 3 /;", "Domain violation", "'c'", line=4)
        self.refused("Variable b / prior 2 /;", ".prior", "binary and integer", line=1)
        self.refused("Equation e / prior 2 /;", "attribute", "equation", line=1)

    def test_ord_needs_an_ordered_set(self):
        """UG_SetDefinition, "Set Attributes": .ord is "Same as .pos but for ordered sets only"."""
        head = "Set j / b, a /, i / a, b /; Parameter r(i);\n"
        self.refused(head + "r(i) = i.ord;", "i.ord", "not ordered", line=2)
        self.assertEqual(self.run_source(head + "r(i) = i.pos;").params["r"].values, {("b",): 1.0, ("a",): 2.0})


class EmbeddedCodeTests(Case):
    """UG_EmbeddedCode and UG_DollarControlOptions, "$onECImplicitLoad"; embpy03, embpy12 and embpy13 of the test library."""

    SETS = "Set i / a, b, c /, s(i), t(i); Alias (s,ss); Parameter p(i);\n"
    CODE = "gams.set('ss', ['a', 'b'])\ngams.set('p', [('c', 7)])\n"

    def both(self, code, after="", switch=("", "")):
        """The program with the code at compile time and at execution time."""
        yield f"{self.SETS}{switch[0]}\n$onEmbeddedCode Python:\n{code}$offEmbeddedCode {after}\n"
        yield f"{self.SETS}{switch[1]}\nEmbeddedCode Python:\n{code}endEmbeddedCode {after}\n"

    def test_all_that_the_code_sets_is_loaded(self):
        for after in ("", "p", "s p"):
            for source in self.both(self.CODE, after):
                with self.subTest(source):
                    self.assertEqual(self.value(source + "Scalar r; r = 10*card(s) + sum(i, p(i));", ), 27)

    def run_source(self, source, **options):
        return super().run_source(source, allow_exec=True, **options)

    def test_implicit_set_outputs_change_the_domain(self):
        for declaration in ("i(u)", "i(*)", "i /x/"):
            for end in ("endEmbeddedCode", "pauseEmbeddedCode"):
                source = (f"Set u /a,b/; Set {declaration}; Parameter p(i);\nembeddedCode Python:\n"
                          f"gams.set('i', ['a','b'])\n{end}\np('a')=5;")
                with self.subTest(declaration=declaration, end=end):
                    self.assertEqual(self.values(source, "p"), {("a",): 5})

    def test_execution_time_output_cannot_define_its_domain(self):
        for outputs in ("", "q", "q p"):
            with self.subTest(outputs):
                source = ("Set i; Parameter p(i<); Scalar q;\nEmbeddedCode Python:\n"
                          "gams.set('P', [('a', 3), ('b', 5)])\ngams.set('q', [1])\n"
                          f"endEmbeddedCode {outputs}\nScalar r; r = sum(i, p(i)) + card(i);")
                self.refused(source, "implicit set 'i'" if "p" in outputs else "Set 'i'")

    def test_unlisted_set_still_checked_when_implicit_loading_is_off(self):
        head = "Set i /a/; Parameter p(i); Scalar q;\noption ECImplicitLoad=off;\nEmbeddedCode Python:\n"
        source = head + "gams.set('q',[4])\nendEmbeddedCode q\np('b')=9;\n$onMulti\nSet i /b/;"
        self.refused(source, "error 170", "'b'", line=6)
        self.assertEqual(self.values(head + "gams.set('i',['b'])\nendEmbeddedCode i\np('b')=9;", "p"),
                         {("b",): 9})

    def test_implicit_loading_switched_off(self):
        off = "$offECImplicitLoad", "option ECImplicitLoad = off;"
        for source in self.both(self.CODE, "s", off):
            self.refused(source, "'p'", "not listed")
        for source in self.both(self.CODE, "s, p", off):
            self.assertEqual(self.value(source + "Scalar r; r = card(s) + card(p);"), 3)

    def test_later_declaration_cannot_supply_an_output(self):
        self.refused("EmbeddedCode Python:\ngams.set('q', [1])\nendEmbeddedCode q\nScalar q /2/;", "error 140")

    def test_listed_but_not_set(self):
        for source in self.both(self.CODE, "t"):
            self.refused(source, "'t'", "never stored")

    def test_sets_from_the_labels_of_a_parameter(self):  # implset1, embpy03
        source = ("Set a / a1, a2 /, b, c; Set xx(a,b<);{}\n$onEmbeddedCode Python:\n"
                  "gams.set('xx', [('a1', 'b1'), ('a2', 'b1'), ('a3', 'b2')])\n$offEmbeddedCode c<xx.dim2\n"
                  "Scalar r; r = 100*card(xx) + 10*card(b) + card(c);")
        self.assertEqual(self.value(source.format("")), 212)  # b takes the labels of the records inside a
        self.assertEqual(self.value(source.format("\n$offECImplicitLoad").replace("100*card(xx) + 10*card(b) + ", "")), 2)


class ImplicitSetTests(Case):
    """UG_SetDefinition, "Implicit Set Definition", and program 853 of the GAMS test library (implset2).

    Every record of the data defines an element, also one with the value 0 or the default of an attribute.
    """

    def elements(self, source, name="j", **options):
        return [key for key, in self.run_source(source, **options).sets[name].elements]

    def test_set_table_defines_domains_even_for_absent_elements(self):
        for head in ("Set Table s(i<,j<)", "Set s(i<,j<); Table s(i,j)"):
            for mode in ("", "$onMulti", "$onMultiR"):
                with self.subTest(head=head, mode=mode):
                    source = (f"Set i, j;\n{mode}\n{head}\n   x    y\na  no   0\nb  yes  no;\n"
                              "$eval n 100*card(i)+10*card(j)+card(s)\n"
                              "Scalars n /%n%/, r; r = 100*card(i)+10*card(j)+card(s);")
                    ctx = self.run_source(source)
                    self.assertEqual([ctx.params[n].get(()) for n in "nr"], [221, 221])
                    self.assertEqual(ctx.sets["s"].elements, [("b", "x")])

    def test_zeros_and_defaults_add_elements(self):
        for source, expected in (
            ("Set j; Parameter b(j<) / new-york 0, chicago 2, topeka 0, reno eps /;", ["new-york", "chicago", "topeka", "reno"]),
            ("Set i, j; Table d(i<,j<)\n    x  y  z  u\na   0  0     4\nb   0  1;", ["x", "y", "u"]),  # nothing but blanks below z
            ("Set j; Variable x(j<) / a.l 0, b.m 0, c.up +inf, d.lo -inf /;", ["a", "b", "c", "d"]),
        ):
            with self.subTest(source):
                self.assertEqual(self.elements(source), expected)
        ctx = self.run_source("Set j; Variable x(j<) / a.l 0, b.up inf /; Parameter n; n = card(x);")
        self.assertEqual(ctx.params["n"].get(()), 0)  # default records are not stored

    def test_other_domains_are_checked(self):
        self.refused("Set a / u /, j;\nParameter p(a,j<) / v.x 0 /;", "'v' is not a member of set 'a'", line=2)

    def test_loaded_data(self):
        """Case 4 of implset2 with a file of ours. Under $onMulti a zero also clears the value that was there."""
        with tempfile.TemporaryDirectory() as folder:
            zeros = GdxSymbol("q", "par", 1, domain=["*"], records={("m",): 0.0, ("n",): 2.0, ("o",): EPS})
            write_gdx(Path(folder, "z.gdx"), [zeros])
            for load in ("$load b=q", "$loadDC b=q"):
                with self.subTest(load):
                    runtime = GAMSRuntime(base_dir=folder)
                    found = runtime.run_source(f"Set j; Parameter b(j<);\n$gdxIn z.gdx\n{load}\n$gdxIn\ndisplay j;")
                    self.assertEqual(found.sets["j"].elements, [("m",), ("n",), ("o",)])
                    self.assertEqual(found.params["b"].values, {("n",): 2, ("o",): EPS})
                    found = GAMSRuntime(base_dir=folder).run_source(
                        f"$onMulti\nSet j; Parameter b(j<) / m 5 /;\n$gdxIn z.gdx\n{load}\n$gdxIn\ndisplay j;")
                    self.assertEqual(found.params["b"].values, {("n",): 2, ("o",): EPS})

    def test_load_applies_in_data_statement_order(self):
        with tempfile.TemporaryDirectory() as folder:
            write_gdx(Path(folder, "z.gdx"), [GdxSymbol("p", "par", 1, domain=["*"], records={("a",): 2.0, ("b",): 0.0})])
            data, load = "Parameter p(*) / a 1, b 5 /;\n", "$gdxIn z.gdx\n$load p\n$gdxIn\n"
            declare = "Parameter p(*);\n"
            for source, expected in ((data + load, {("a",): 2}),
                                     (declare + data + load, {("a",): 2}),
                                     (declare + load + data, {("a",): 1, ("b",): 5}),
                                     (declare + data + load + "Parameter p(*) / b 7 /;", {("a",): 2, ("b",): 7})):
                with self.subTest(source):
                    found = GAMSRuntime(base_dir=folder).run_source("$onMulti\n" + source + "\ndisplay p;")
                    self.assertEqual(found.params["p"].values, expected)

    def test_loaded_zeros_and_several_contributions(self):
        """The set has the labels of both items; a zero clears the value at a label that the other item brought."""
        with tempfile.TemporaryDirectory() as folder:
            write_gdx(Path(folder, "z.gdx"), [
                GdxSymbol("q", "par", 1, domain=["*"], records={("m",): 0.0, ("Ä",): 2.0, ("k",): 0.0}),
                GdxSymbol("p", "par", 1, domain=["*"], records={("m",): 7.0, ("ä",): 1.0})])
            for load in ("$load b=q c=p", "$loadDC b=q c=p"):
                with self.subTest(load):
                    found = GAMSRuntime(base_dir=folder).run_source(
                        f"$onMulti\nSet j; Parameter b(j<) / m 5 /, c(j<);\n$gdxIn z.gdx\n{load}\n$gdxIn\ndisplay j;")
                    self.assertEqual(sorted(found.sets["j"].elements), [("k",), ("m",), ("Ä",), ("ä",)])
                    self.assertEqual(found.params["b"].values, {("Ä",): 2})
                    self.assertEqual(found.params["c"].values, {("m",): 7, ("ä",): 1})

    def test_zeros_clear_values(self):
        for data in ("Parameter p(i<) / b 0 /;", "$onEmbeddedCode Python:\ngams.set('p', [('b', 0.0)])\n$offEmbeddedCode p"):
            with self.subTest(data):
                found = self.run_source(f"Set i; Parameter p(i<) / a 1, b 2 /;\n$onMulti\n{data}\nScalar r; r = p('b');", allow_exec=True)
                self.assertEqual((found.params["r"].get(()), found.params["p"].values), (0, {("a",): 1}))
                self.assertEqual(found.sets["i"].elements, [("a",), ("b",)])

    def test_defaults_reset_variables(self):
        source = "Set i, u / u1 /; Variable x(i<,u) / a.u1.lo 3, a.u1.l 4, a.u1.up 9 /;\n$onMulti\n"
        x = self.run_source(source + "Variable x(i,u) / a.u1.lo 0, a.u1.l 0 /;").vars["x"]
        self.assertEqual((x.lower[("a", "u1")], x.level[("a", "u1")], x.upper[("a", "u1")]), (0, 0, 9))
        self.refused(source + "Variable x(i,u) / a.bad.l 0 /;", "'bad' is not a member of set 'u'")
        self.assertEqual(self.elements(source + "Variable x(i,u) / b.u1.l 0 /;", "i"), ["a", "b"])

    def test_zero_updates_reach_the_model(self):
        with tempfile.TemporaryDirectory() as folder:
            write_gdx(Path(folder, "z.gdx"), [GdxSymbol("p", "par", 1, domain=["*"], records={("a",): 0.0, ("b",): 0.0})])
            model = ("Variable z; Equation e; e.. z =e= sum(i, p(i)); Model m / e /; Solve m using lp min z;\n"
                     "$eval n card(i)\nScalar n / %n% /, r; r = 100*n + 10*card(i) + z.l;")
            for mode, load in (("$onMulti", "$load p"), ("$onMultiR", "$load p"), ("$onMulti", "$load p(i<)")):
                with self.subTest(mode=mode, load=load):
                    found = GAMSRuntime(base_dir=folder).run_source(
                        f"{mode}\nSet i; Parameter p(i<) / a 1, b 1 /;\n$gdxIn z.gdx\n{load}\n$gdxIn\n{model}")
                    self.assertEqual(found.params["r"].get(()), 220)
        for data in ("Set i; Parameter p(i<) / a 0, b 1 /;", "Set i, s(i<) / a 'text', b /;", "Set i; Variable x(i<) / a.l 0, b.up 3 /;", "Set i; Variable Table x(i<)\n   l  up\na  0\nb      3;"):
            with self.subTest(data):
                self.assertEqual(self.value(data + "\n$eval n card(i)\nScalar r; r = 10*%n% + card(i);"), 22)

    def test_second_declaration(self):  # test library, implset1
        self.refused("Set i, p(i);\nSet p(i<) / a /;", "already declared over (i)", "Write p(i<)", line=2)

    def test_literal_in_a_set_over_itself(self):  # domain01
        head = "Set i(i) /i1/, j /j1/; Alias(i,ii); Parameter p(j);\n"
        for name in ("i", "ii"):
            self.refused(head + f"p(j)${name}('j1') = 1;", "Domain violation", "'j1'", line=2)
        self.assertEqual(self.value(head + "Scalar r; r = i('i1');"), 1)
        self.assertEqual(self.value(head + "$onUni\nScalar r; r = i('j1');"), 0)
        self.assertEqual(self.value("Set i(*) /i1/; Scalar r; r = i('j1');"), 0)

    def test_set_over_itself(self):  # test library, domain01
        self.refused("Set i(i) / i1 /, j / j1 /; Parameter p(j);\np(j)$i(j) = 1;", "Domain violation", "error 171", line=2)
        self.assertEqual(self.value("Set i(i) / i1 /, k(i) / i1 /; Scalar r; r = sum(k, 1$i(k)) + sum(i, 1$i(i));"), 2)

    def test_declaration_before_the_data(self):
        """The (i<) of an earlier declaration counts for later data and loads."""
        for source in ("Set i; Parameter p(i<); Parameter p / a 1, b 2 /;", "Set i, p(i<); Set p(i) / a, b /;",
                       "Set i; Parameter p(i<);\nParameter p(i) / a 1, b 2 /;"):
            with self.subTest(source):
                self.assertEqual(self.value(source + " Scalar r; r = card(i);"), 2)


if __name__ == "__main__":
    unittest.main()
