"""Redeclaring an equation keeps its definition, attributes and type, or is an error (#30)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile
from opengams.gdx.context import export_symbol
from opengams.lang.runtime import GAMSRuntime

MODES = ("", "$onMulti", "$onMultiR")
HEAD = ("Set i / u, v /, j / outside /, sub(i) / u /, m(i,i) / u.v /; Alias (i,ii);\n"
        "Positive Variables x(i), two(i,i); Variables y, z; Equation obj; obj.. z =e= sum(i, x(i)) + sum((i,ii), two(i,ii)) + y;\n")
ROWS = "e(i).. x(i) =g= 2;"
SCALAR = "e.. y =e= 5;"
SOLVE = "y.lo = 0; Model mod / all /; Solve mod using lp minimizing z;"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.runtime = GAMSRuntime()

    def run_lines(self, *lines):
        self.runtime = GAMSRuntime(base_dir=str(self.dir))
        return self.runtime.run_source(HEAD + "\n".join(lines) + "\n")

    @property
    def equation(self):
        return self.runtime.ctx.eqs["e"]


class RedeclarationTests(Case):
    def test_equation_is_still_enforced(self):
        for first, again, rows, objective in (
            ("Equation e(i);", "Equation e(i);", ROWS, 4.0),
            ("Equation e(i);", "Equation e(ii);", ROWS, 4.0),
            ("Equation e(i);", "Equation e;", ROWS, 4.0),
            ("Equation e;", "Equation e(i);", ROWS, 4.0),
            ("Equation e;", "Equation e(i); Equation e; Equation e(i);", ROWS, 4.0),
            ("Equation e;", "Equation e;", ROWS, 4.0),
            ("", "Equation e(i);", ROWS, 4.0),
            ("Equation e;", "Equation e(i);", "e(sub).. x(sub) =g= 3;", 3.0),
            ("Equation e;", "Equation e(i);", "e('u').. x('u') =g= 3;", 3.0),
            ("Equation e;", "Equation e;", SCALAR, 5.0),
            ("Equation e;", "Equation e(m);", "e(m).. two(m) =g= 7;", 7.0),
            ("Equation e;", "Equation e(m);", "e(m(i,ii)).. two(i,ii) =g= 7;", 7.0),
            ("Equation e;", "Equation e(i,i);", "e(m(i,ii)).. two(i,ii) =g= 7;", 7.0),
            ("Equation e(m);", "Equation e(m);", "e(m).. two(m) =g= 7;", 7.0),
        ):
            for mode in MODES:
                with self.subTest(first=first, rows=rows, again=again, mode=mode):
                    ctx = self.run_lines(first, rows, mode, again, SOLVE)
                    self.assertAlmostEqual(ctx.vars["z"].level[()], objective)
                    self.assertIn("e", {row.symbol for row in ctx.solves[0].problem.equations})

    def test_redeclaration_between_two_solves(self):
        ctx = self.run_lines("Equation e(i);", ROWS, SOLVE, "Equation e(i);", "Solve mod using lp minimizing z;")
        self.assertEqual([solve.problem.num_eqs for solve in ctx.solves], [3, 3])
        self.assertAlmostEqual(ctx.vars["z"].level[()], 4.0)

    def test_attributes_and_text_are_kept(self):
        for mode in MODES:
            for again in ("Equation e(i);", "Equation e;", "Equation e(i) 'second';"):
                with self.subTest(mode=mode, again=again):
                    self.run_lines("Equation e(i) 'first';", ROWS, "e.l('u') = 5; e.m('v') = 6; e.lo('u') = -1; "
                                   "e.up('u') = 8; e.scale('v') = 9;", mode, again)
                    kept = self.equation
                    self.assertEqual(kept.fields(), ({("u",): 5.0}, {("v",): 6.0}, {("u",): -1.0}, {("u",): 8.0}, {("v",): 9.0}))
                    self.assertEqual((kept.domain, kept.description), (["i"], "first"))
        self.run_lines("Equation e(i);", ROWS, "Equation e(i) 'late';")
        self.assertEqual(self.equation.description, "late")

    def test_inferred_domain_becomes_explicit(self):
        for lines in (("Equation e;", ROWS), ("Equation e; e.l('u') = 1;",), ("Equation e; e.scale(i) = 2;",)):
            with self.subTest(lines=lines):
                self.run_lines(*lines, "Equation e(i);")
                self.assertEqual((self.equation.domain, self.equation.domain_inferred), (["i"], False))
                with self.assertRaisesRegex(OpenGAMSError, "Domain violation for 'e'"):
                    self.run_lines(*lines, "Equation e(i);", "e.l('outside') = 1;")


class RejectionTests(Case):
    def rejects(self, message, first, rows, attribute, again):
        """The error leaves the equation as it was."""
        for mode in MODES:
            with self.subTest(first=first, rows=rows, again=again, mode=mode):
                self.run_lines(first, rows, attribute)
                before = self.equation
                with self.assertRaisesRegex(OpenGAMSError, message):
                    self.run_lines(first, rows, attribute, mode, again)
                after = self.equation
                self.assertEqual((after.domain, after.domain_inferred, after.fields(), after.definition is None),
                                 (before.domain, before.domain_inferred, before.fields(), before.definition is None))
                if before.definition:
                    self.assertEqual((after.definition.sense, after.definition.lhs), (before.definition.sense, before.definition.lhs))

    def test_dimension_cannot_change(self):
        message = "'e' changes its dimension"
        for again in ("Equation e(i,i);", "Equation e(m);", "Equation e(i,i,i);"):
            for first in ("Equation e(i);", "Equation e;", ""):
                self.rejects(message, first, ROWS, "e.m('u') = 3;", again)
        for again in ("Equation e(i);", "Equation e(m);", "Equation e(*);"):
            self.rejects(message, "Equation e;", SCALAR, "e.m = 3;", again)
        self.rejects(message, "Equation e(m);", "e(m).. two(m) =g= 7;", "e.l(m) = 3;", "Equation e(i);")
        self.rejects(message, "Equation e;", "", "e.l('u') = 3;", "Equation e(m);")
        self.rejects(message, "Equation e;", "", "e.l = 3;", "Equation e(i);")

    def test_declared_domain_cannot_change(self):
        """GAMS wants the same sets again; another domain would otherwise be ignored."""
        for again in ("j", "sub", "*"):
            self.rejects(r"changes its domain from \(i\)", "Equation e(i);", ROWS, "e.m('u') = 3;", f"Equation e({again});")
        self.rejects("changes its domain", "Equation e(i,i);", "e(m).. two(m) =g= 7;", "e.l(m) = 3;", "Equation e(m);")

    def test_definition_must_fit_the_late_domain(self):
        for again in ("Equation e(j);", "Equation e(sub);"):
            self.rejects("Domain mismatch in equation 'e'", "Equation e;", ROWS, "e.m('u') = 3;", again)
        self.rejects("'v' is not a member of set 'sub'", "Equation e;", "e('v').. x('v') =g= 2;", "", "Equation e(sub);")
        self.rejects("'outside' is not a member of set 'i'", "Equation e;", "", "e.l('outside') = 3;", "Equation e(i);")

    def test_unknown_set(self):
        self.rejects("Unknown domain set 'nope'", "Equation e(i);", ROWS, "e.m('u') = 3;", "Equation e(nope);")

    def test_scalar_definition_fixes_the_dimension(self):
        with self.assertRaisesRegex(OpenGAMSError, "arity mismatch for scalar 'e'"):
            self.run_lines("Equation e;", SCALAR, "e.l('u') = 3;")
        self.assertEqual(self.equation.domain, [])
        with self.assertRaisesRegex(OpenGAMSError, "'e' changes its dimension"):
            self.run_lines("Equation e;", "e.l = 3;", ROWS)
        self.assertEqual((self.equation.domain, self.equation.definition), ([], None))

    def test_only_onmultir_replaces_a_definition(self):
        for rows, other in ((ROWS, "e(i).. x(i) =g= 9;"), (SCALAR, "e.. y =e= 9;")):
            for mode in MODES[:2]:
                with self.subTest(rows=rows, mode=mode):
                    with self.assertRaisesRegex(OpenGAMSError, "'e' is already defined"):
                        self.run_lines("Equation e;", rows, mode, other)
                    self.assertEqual(self.equation.definition.sense, rows.split()[2])
            ctx = self.run_lines("Equation e;", rows, "$onMultiR", other, SOLVE)
            self.assertAlmostEqual(ctx.vars["z"].level[()], 18.0 if rows == ROWS else 9.0)
        with self.assertRaisesRegex(OpenGAMSError, "changes its dimension"):
            self.run_lines("Equation e;", SCALAR, "$onMultiR", ROWS)
        self.assertEqual(self.equation.definition.sense, "=e=")


class HeadLabelTests(Case):
    """Labels in the head of a definition are checked before it is stored."""

    BAD = (("Equation e(i);", "e('w')"), ("Equation e(i,i);", "e('u','w')"), ("Equation e(i,i);", "e(i,'w')"),
           ("Equation e(i,i);", "e('w',i)"), ("Equation e(i,i);", "e(m(i,'w'))"), ("Equation e(m);", "e('v','u')"),
           ("Equation e(m);", "e(i,'u')"), ("Equation e(m,i);", "e(m,'w')"))

    def test_first_definition(self):
        for declared, head in self.BAD:
            with self.subTest(declared=declared, head=head):
                with self.assertRaisesRegex(OpenGAMSError, "Domain violation for 'e'"):
                    self.run_lines(declared, f"{head}.. y =l= 3;")
                self.assertIsNone(self.equation.definition)

    def test_replacement(self):
        good = {"Equation e(i);": "e(i)", "Equation e(i,i);": "e(i,ii)", "Equation e(m);": "e(m)", "Equation e(m,i);": "e(m,ii)"}
        for declared, head in self.BAD:
            for first in (declared, "Equation e;"):
                with self.subTest(first=first, declared=declared, head=head):
                    with self.assertRaisesRegex(OpenGAMSError, "Domain violation for 'e'"):
                        self.run_lines(first, f"{good[declared]}.. y =g= 1;", "$onMultiR", f"{head}.. y =l= 3;")
                    self.assertEqual(self.equation.definition.sense, "=g=")

    def test_late_domain(self):
        for declared, head in self.BAD[:4] + self.BAD[5:7]:
            with self.subTest(declared=declared, head=head):
                with self.assertRaisesRegex(OpenGAMSError, "Domain violation for 'e'"):
                    self.run_lines("Equation e;", f"{head}.. y =l= 3;", declared)
                self.assertTrue(self.equation.domain_inferred)

    def test_failed_replacement_is_not_exported(self):
        lines = ("Equation e(i);", "e(i).. y =g= 1;", "e.l('u') = 4;")
        with self.assertRaisesRegex(OpenGAMSError, "'w' is not a member of set 'i'"):
            self.run_lines(*lines, "$onMultiR", "e('w').. y =l= 3;", "Equation e(i);", "execute_unload 'bad.gdx', e;")
        self.assertFalse((self.dir / "bad.gdx").exists())
        kept = export_symbol(self.runtime.ctx, "e", {})
        self.run_lines(*lines, "execute_unload 'good.gdx', e;")
        with GdxFile(self.dir / "good.gdx") as file:
            good = file.load("e")
        self.assertEqual((kept.subtype, kept.domain, kept.records), (good.subtype, good.domain, good.records))
        self.assertEqual((good.subtype, list(good.records)), ("g", [("u",)]))

    def test_valid_labels(self):
        for declared, head, rows in (("Equation e(i);", "e('u')", 1), ("Equation e(i,i);", "e(i,'v')", 2), ("Equation e(m);", "e('u','v')", 1),
                                     ("Equation e(m,i);", "e(m,'u')", 1)):
            with self.subTest(declared=declared, head=head):
                ctx = self.run_lines(declared, f"{head}.. y =g= 3;", SOLVE)
                self.assertEqual(sum(row.symbol == "e" for row in ctx.solves[0].problem.equations), rows)


class MixedDimensionTests(Case):
    """A symbol without domain is a scalar or indexed from its first assignment on, whichever attribute that sets."""

    FIELDS = ("l", "m", "lo", "up", "scale")
    BASE = {"l": 0, "m": 0, "lo": 0, "up": 0, "scale": 1}  # an equation stores no record for these

    def rejects(self, message, *lines):
        """Every line but the last one works, and the last one changes nothing."""
        with self.subTest(lines=lines):
            def state():
                symbol = self.runtime.ctx.eqs.get("e") or self.runtime.ctx.vars["w"]
                return (symbol.domain, symbol.domain_inferred, symbol.fields(), getattr(symbol, "var_type", None),
                        getattr(symbol, "definition", None))

            self.run_lines(*lines[:-1])
            before = state()
            with self.assertRaisesRegex(OpenGAMSError, message):
                self.run_lines(*lines)
            self.assertEqual(state(), before)

    def test_assignments(self):
        for name, declared in (("e", "Equation e;"), ("w", "Variable w;"), ("w", "Positive Variable w;")):
            for first in self.FIELDS:
                for second in self.FIELDS:
                    for value in (7, self.BASE[first]):
                        self.rejects("arity mismatch for scalar", declared, f"{name}.{first} = {value};", f"{name}.{second}('u') = 2;")
                    self.rejects("expected 1, got 0", declared, f"{name}.{first}('u') = 2;", f"{name}.{second} = 7;")
        self.rejects("arity mismatch for scalar", "Variable w;", "w.fx = 7;", "w.m('u') = 2;")
        self.rejects("arity mismatch for scalar", "Equation e;", "e.m = 7;", "y.l = e.l('u');")

    def test_definitions_and_declarations(self):
        for field in self.FIELDS:
            for value in (7, self.BASE[field]):
                self.rejects("changes its dimension", "Equation e;", f"e.{field} = {value};", ROWS)
                self.rejects("changes its dimension", "Equation e;", f"e.{field} = {value};", "Equation e(i);")
                self.rejects("changes its dimension", "Variable w;", f"w.{field} = {value};", "Positive Variable w(i);")
            self.rejects("defined with index arity 0", "Equation e;", f"e.{field}('u') = 7;", SCALAR)
            if field != "scale":
                for value in (0, 7):
                    with self.subTest(field=field, value=value), self.assertRaisesRegex(OpenGAMSError, "arity mismatch for scalar"):
                        self.run_lines(f"Variable w / {field} {value}, u.l 3 /;")

    def test_loads(self):
        self.run_lines("Variable w(i); Equation e(i); w.l(i) = 3; e.l(i) = 3; execute_unload 'd.gdx', w, e;")
        for name, declared in (("e", "Equation e;"), ("w", "Variable w;")):
            for field in self.FIELDS:
                self.rejects("has 0 dimension", declared, f"{name}.{field} = 7;", f"execute_load 'd.gdx', {name};")
        for mode in MODES[1:]:
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(OpenGAMSError, "'w' is a scalar"):
                    self.run_lines("Variable w / m 5 /;", mode, "$gdxin d.gdx", "$load w", "$gdxin")
                self.assertEqual((self.runtime.ctx.vars["w"].domain, self.runtime.ctx.vars["w"].marginal), ([], {(): 5.0}))

    def test_consistent_use_is_exported(self):
        for name, declared in (("e", "Equation e;"), ("w", "Variable w;")):
            for index, key in (("", ()), ("('u')", ("u",))):
                with self.subTest(name=name, index=index):
                    fields = " ".join(f"{name}.{field}{index} = {n};" for n, field in enumerate(self.FIELDS, 2))
                    self.run_lines(declared, fields, declared, f"execute_unload 'a.gdx', {name};")
                    with GdxFile(self.dir / "a.gdx") as file:
                        self.assertEqual(file.load(name).records, {key: (2, 3, 4, 5, 6)})


class DataFileTests(Case):
    def setUp(self):
        super().setUp()
        self.run_lines("Equation e(i);", ROWS, "e.l(i) = 5; e.m('u') = 2; e.scale('v') = 3;",
                       "execute_unload 'e.gdx', e; execute_unload 'e.json', e;")

    LOADS = ("Equation e;\n$gdxin e.gdx\n$load e\n$gdxin", "Equation e(i);\n$gdxin e.gdx\n$load e\n$gdxin",
             "Equation e(i); execute_load 'e.gdx', e;", "Equation e(i); execute_load 'e.json', e;",
             "execute_load 'e.gdx';", "execute_load 'e.json';")

    def test_records_and_type_survive(self):
        for load in self.LOADS:
            for mode in MODES:
                with self.subTest(load=load, mode=mode):
                    self.run_lines(load, mode, "Equation e(i); Equation e;", "execute_unload 'out.gdx', e;")
                    self.assertEqual((self.equation.domain, self.equation.domain_inferred), (["i"], False))
                    with GdxFile(self.dir / "out.gdx") as file:
                        symbol = file.load("e")
                    self.assertEqual((symbol.subtype, symbol.domain), ("g", ["i"]))
                    self.assertEqual({key: record[:2] for key, record in symbol.records.items()}, {("u",): (5, 2), ("v",): (5, 0)})

    def test_defined_before_and_after_the_load(self):
        for load in self.LOADS:
            for lines in ((load, "Equation e(i);", ROWS, "Equation e(i);"), (load, ROWS, "Equation e(i);")):
                with self.subTest(lines=lines):
                    self.assertAlmostEqual(self.run_lines(*lines, SOLVE).vars["z"].level[()], 4.0)
        ctx = self.run_lines("Equation e;", ROWS, "execute_load 'e.gdx', e;", "Equation e(i);", SOLVE)
        self.assertAlmostEqual(ctx.vars["z"].level[()], 4.0)

    def test_redeclaration_must_fit_the_records(self):
        for load in (self.LOADS[0], *self.LOADS[4:]):
            for again, message in (("Equation e(sub);", "Domain violation"), ("Equation e(m);", "changes its dimension")):
                with self.subTest(load=load, again=again):
                    with self.assertRaisesRegex(OpenGAMSError, message):
                        self.run_lines(load, again)
                    self.assertEqual((self.equation.type_letter, self.equation.level), ("g", {("u",): 5.0, ("v",): 5.0}))


if __name__ == "__main__":
    unittest.main()
