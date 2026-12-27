"""Redeclaring an equation keeps its definition, attributes and type, or is an error."""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from pathlib import Path

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile
from opengams.gdx.context import export_symbol
from opengams.lang.parser import parse_gams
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
            for first in ("Equation e(i);", "Equation e;"):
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


class ModelTests(Case):
    """obj alone allows y = 0; e asks for 2 and f for 5."""

    ROWS = "Equations e, f; e.. y =g= 2; f.. y =g= 5; Model both / obj, e /, every / obj, e, f /;"

    def objective(self, *lines):
        return self.run_lines(self.ROWS, *lines, "y.lo = 0; Solve q using lp minimizing z;").vars["z"].level[()]

    def test_declaration_without_list_keeps_the_model(self):
        for mode in MODES:
            for again in ("Model q;", "Model q 'text';", "Models other, q;"):
                with self.subTest(mode=mode, again=again):
                    self.assertAlmostEqual(self.objective("Model q / obj /; q.optfile = 3; q.reslim = 7;", mode, again), 0.0)
                    model = self.runtime.ctx.models["q"]
                    self.assertEqual((model.equations, model.options["optfile"], model.options["reslim"]), (["obj"], 3, 7))
        self.assertAlmostEqual(self.objective("Model q / all - f /; Model q;"), 2.0)
        self.assertAlmostEqual(self.objective("Model q 'first' / obj, e /; Model q 'second';"), 2.0)
        self.assertEqual(self.runtime.ctx.models["q"].description, "first")

    def test_list_after_the_declaration(self):
        for lines in ("Model q; Model q / obj, e /;", "Model q 'text'; q.optfile = 3; Model q; Model q / both /;"):
            with self.subTest(lines=lines):
                self.assertAlmostEqual(self.objective(lines), 2.0)
        self.assertEqual((self.runtime.ctx.models["q"].description, self.runtime.ctx.models["q"].options["optfile"]), ("text", 3))
        self.assertAlmostEqual(self.objective("Model q;"), 5.0)

    def test_only_onmultir_replaces_the_list(self):
        for mode in MODES[:2]:
            for again in ("Model q / all /;", "Models new / all /, q / obj /;"):
                with self.subTest(mode=mode, again=again):
                    with self.assertRaisesRegex(OpenGAMSError, "Model 'q' is already defined"):
                        self.run_lines(self.ROWS, "Model q / obj, e /;", mode, again)
                    self.assertEqual(self.runtime.ctx.models["q"].equations, ["obj", "e"])
                    self.assertNotIn("new", self.runtime.ctx.models)
        self.assertAlmostEqual(self.objective("Model q / obj, e /; q.optfile = 3;", "$onMultiR", "Model q / q - e + f /;"), 5.0)
        self.assertEqual(self.runtime.ctx.models["q"].options["optfile"], 3)

    def test_names_count_in_their_order(self):
        """MANAGE-WB removes an equation and adds it again to change the variable it is paired with."""
        for names, objective in (("every - f", 2.0), ("every - f + f", 5.0), ("every - f  f", 5.0), ("every - f + f.y", 5.0), ("every + f - f", 2.0),
                                 ("every - both + obj + e - f", 2.0), ("every - both + both", 5.0), ("all - f", 2.0), ("all - f + f", 5.0),
                                 ("all - e - f + e", 2.0), ("obj, e, f, - e, - f", 0.0),
                                 ("every - f + all", 5.0), ("all - f + all", 5.0), ("all - f  all", 5.0), ("all - f + all - f", 2.0),
                                 ("every - f + all - f", 2.0), ("all - every + obj, e", 2.0)):
            with self.subTest(names=names):
                self.assertAlmostEqual(self.objective(f"Model q / {names} /;"), objective)

    def test_all_through_another_model(self):
        for names, objective in (("less", 2.0), ("less + all", 5.0), ("less + f", 5.0), ("less + all - f", 2.0), ("all - f + less", 2.0),
                                 ("less - e + all", 5.0), ("all - less + obj", 5.0), ("whole - f", 2.0), ("all - f + whole", 5.0), ("less - e + less", 2.0)):
            with self.subTest(names=names):
                self.assertAlmostEqual(self.objective(f"Models less / all - f /, whole / all /, q / {names} /;"), objective)
        with self.assertRaisesRegex(OpenGAMSError, "Cannot exclude 'all'"):
            self.run_lines(self.ROWS, "Model q / every - all + obj /;")

    def test_all_reported_in_the_audit(self):
        for names in ("m - e + all", "all - e + all"):
            with self.subTest(names=names):
                ctx = GAMSRuntime().run_source("Positive Variable y; Variable z; Equations e, o; e.. y =g= 5; o.. z =e= y;\n"
                                               f"Models m / e, o /, q / {names} /; Solve q using lp minimizing z;")
                self.assertAlmostEqual(ctx.vars["z"].level[()], 5.0)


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


class HeadSetTests(Case):
    """Every position of a multi-dimensional set in a head is checked before the definition is stored."""

    SETS = ("Sets ij(i,j) / u.outside /, si(sub,i) / u.v /, nm(m) / u.v /, vv(i,i) / v.v /, mi(m,i) / u.v.u /, mj(m,j) / u.v.outside /,\n"
            "any(*,*) / u.v /, stray(*,*) / u.zz /, none / u.v /, later(i,i); Alias (m,mm); later(i,i) = no;")
    GOOD = {"i,i": "e(i,ii)", "m": "e(m)", "i,i,i": "e(i,ii,'u')", "sub,i": "e(sub,i)", "i,j": "e(i,j)", "*,*": "e(i,ii)"}

    def test_replacement_reported_in_the_audit(self):
        lines = ("Sets a / u /, b / w /, ab(a,b) / u.w /; Alias (a,k);", "Equation e(a,a);", "e(a,k).. y =g= 1;")
        self.runtime = GAMSRuntime()
        with self.assertRaisesRegex(OpenGAMSError, "'e': it is declared over 'a', but 'ab' is used here"):
            self.run_lines(*lines)
            self.runtime.run_source("$onMultiR\ne(ab).. y =l= 3;")
        self.assertEqual((self.equation.definition.sense, self.equation.domain), ("=g=", ["a", "a"]))
        self.assertAlmostEqual(self.run_lines(*lines, SOLVE).vars["y"].level[()], 1.0)

    def test_rejected(self):
        mismatch = violation = "Domain (mismatch in equation|violation for) 'e'"
        for domain, head, message in (
            ("i,i", "ij", mismatch), ("i,i", "ij(i,j)", mismatch), ("i,i", "stray", violation), ("sub,i", "m", mismatch),
            ("m", "ij", mismatch), ("m", "vv", violation), ("m", "stray", violation), ("m", "i,ii", violation), ("m", "i,'v'", violation),
            ("i,i,i", "mj", mismatch), ("i,i,i", "m,j", mismatch), ("i,i,i", "j,m", mismatch), ("i,i,i", "m,'outside'", violation),
            ("i,i,i", "i,stray", violation),
        ):
            good = self.GOOD[domain]
            for lines, kept in ((("Equation e(%s);" % domain,), None),
                                (("Equation e(%s);" % domain, f"{good}.. y =g= 1;", "$onMultiR"), "=g=")):
                with self.subTest(domain=domain, head=head, replaced=kept):
                    with self.assertRaisesRegex(OpenGAMSError, message):
                        self.run_lines(self.SETS, *lines)
                        self.runtime.run_source(f"$onMultiR\ne({head}).. y =l= 3;")
                    definition = self.equation.definition
                    self.assertEqual(definition and definition.sense, kept)
            with self.subTest(domain=domain, head=head, late=True):
                with self.assertRaisesRegex(OpenGAMSError, message):
                    self.run_lines(self.SETS, "Equation e;", f"e({head}).. y =l= 3;", f"Equation e({domain});")
                self.assertTrue(self.equation.domain_inferred)

    def test_halves_of_two_tuples_are_not_a_tuple(self):
        for lines in (("Equation e(i,m,i);", "e(m,mm).. y =g= 1;"), ("Parameter q(i,m,i);", "q(m,mm) = 1;")):
            with self.subTest(lines=lines), self.assertRaisesRegex(OpenGAMSError, "'v.u' is not a member of set 'm'"):
                self.run_lines(self.SETS, *lines)
        ctx = self.run_lines(self.SETS, "Parameter q(m,m), r(i,m);", "q(m,mm) = 1; r(i,m) = 1;")
        self.assertEqual((len(ctx.params["q"].values), len(ctx.params["r"].values)), (1, 2))

    def test_condition_that_is_always_true(self):
        """Such a condition leaves nothing out, so the tuples are tested as without it."""
        lines = (self.SETS, "Scalar one / 1 /;", "Equation e(i,m,i);", "e('u',m,'v').. y =g= 1;")
        for cond in ("1", "(1 and 2)", "(not 0)", "(2 > 1)", "(1 or one)", "(one or 1)", "(one imp 1)", "(0 imp one)", "1$1", "(1$1)", "yes",
                     "eps", "inf", "(1 xor 0)", "(0 eqv 0)", "(max(1,2) = 2)", "sameas('a','a')", "rel_gt(2,1)", "bool_not(0)"):
            for head in ((f"$onMultiR\ne(m,mm)${cond}.. y =l= 3;"), f"Equation f(i,m,i); f(m,mm)${cond}.. y =l= 3;"):
                with self.subTest(head=head):
                    with self.assertRaisesRegex(OpenGAMSError, "'v.u' is not a member of set 'm'"):
                        self.run_lines(*lines, head)
                    self.assertEqual(self.equation.definition.sense, "=g=")
                    if "f" in self.runtime.ctx.eqs:
                        self.assertIsNone(self.runtime.ctx.eqs["f"].definition)
        self.assertAlmostEqual(self.run_lines(*lines, SOLVE).vars["y"].level[()], 1.0)

    def test_condition_that_may_be_false(self):
        """It may leave out what does not fit, and symbols may change until the solve."""
        lines = (self.SETS, "Scalar one / 1 /; Set never(i,i); never(i,i) = no;", "Equation e(i,m,i);", "e('u',m,'v').. y =g= 9;", "$onMultiR")
        for cond in ("0", "no", "(one and 0)", "(not 1)", "one", "(1 and one)", "never(m)", "(1 and never(mm))", "(card(never) > 0)", "sum(never, 1)"):
            with self.subTest(cond=cond):
                ctx = self.run_lines(*lines, f"e(m,mm)${cond}.. y =g= 3;", "one = 0;", SOLVE)
                self.assertNotIn("e", {row.symbol for row in ctx.solves[0].problem.equations})
        with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
            self.run_lines(*lines, "e(m,mm)$one.. y =g= 3;", SOLVE)

    def test_accepted(self):
        """What passes the check at the definition also passes the one at the solve."""
        for domain, head, rows in (
            ("i,i", "m", 1), ("i,i", "mm", 1), ("i,i", "nm", 1), ("i,i", "si", 1), ("i,i", "later", 0),
            ("i,j", "ij", 1), ("sub,i", "si", 1), ("*,*", "ij", 1), ("m", "nm", 1),
            ("m", "m(i,ii)", 1), ("m", "i,ii)$m(i,ii", 1), ("i,i,i", "mi", 1), ("i,i,i", "m,i", 2), ("i,i,i", "'v',m", 1),
        ):
            with self.subTest(domain=domain, head=head):
                ctx = self.run_lines(self.SETS, f"Equation e({domain});", f"{self.GOOD[domain]}.. y =g= 9;", "$onMultiR",
                                     f"e({head}).. y =g= 3;", SOLVE)
                self.assertEqual(sum(row.symbol == "e" for row in ctx.solves[0].problem.equations), rows)


class FailedDeclarationTests(Case):
    """A declaration that fails changes none of its symbols."""

    def rejects(self, message, before, statement):
        for mode in MODES:
            with self.subTest(before=before, statement=statement, mode=mode):
                def state():
                    ctx = self.runtime.ctx
                    return [{name: {k: v for k, v in vars(symbol).items() if k not in ("keys", "_cached")} for name, symbol in table.items()}
                            for table in (ctx.sets, ctx.params, ctx.vars, ctx.eqs, ctx.initial_params)]

                self.run_lines(before, mode)
                expected = state()
                with self.assertRaisesRegex(OpenGAMSError, message) as caught:
                    self.run_lines(before, mode, statement)
                if not mode and "already got its data" in str(caught.exception):
                    continue  # the program did not start
                self.assertNotIn("already got its data", str(caught.exception))
                self.assertEqual(state(), expected)

    def test_variables(self):
        self.rejects("arity mismatch for scalar 'w'", "Variable w; w.m = 7;", "Positive Variable w / m 9, u.l 3 /;")
        kept = self.runtime.ctx.vars["w"]
        self.assertEqual((kept.var_type.value, kept.marginal, kept.level, kept.lower[()]), ("free", {(): 7.0}, {}, float("-inf")))
        for data, message in (("u.m 9, outside.l 3", "Domain violation"), ("u.m 9, l 3", "arity mismatch"), ("u.m 9, u.v.l 3", "arity mismatch"),
                              ("u.up 9, v.fx inf", "must be finite")):
            self.rejects(message, "Variable w(i) 'text'; w.m('u') = 7; w.lo(i) = -2;", f"Positive Variable w / {data} /;")
            self.rejects(message, "Variable w; w.m('u') = 7;", f"Positive Variable w(i) 'text' / {data} /;")
        self.rejects("arity mismatch", "Variable w;", "Positive Variable w / u.l 3, m 9 /;")
        self.rejects("Domain violation", "Variable w; w.l('outside') = 7;", "Positive Variable w(i) / u.l 3 /;")
        self.rejects("arity mismatch", "Variable w, v; w.l = 1;", "Positive Variables v / m 5 /, new, w / u.l 3, m 9 /;")
        self.assertNotIn("new", self.runtime.ctx.vars)

    def test_blanket_values(self):
        with unittest.mock.patch("opengams.lang.evaluator.BLANKET_SIZE", 1):
            self.run_lines("Variable w; Alias (a,*); w.lo(a) = 5;")
            with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
                self.run_lines("Variable w; Alias (a,*); w.lo(a) = 5;", "Positive Variable w(i);")
        kept = self.runtime.ctx.vars["w"]
        self.assertEqual((kept.lower.default, kept.lower.blanket, kept.lower.base, dict(kept.lower)), (5.0, True, float("-inf"), {}))

    def test_equations(self):
        self.rejects("changes its dimension", "Equations e(i), f(i) 'text'; e(i).. y =g= 1;", "Equations new, f, e 'late', e(i,i);")

    def test_sets_and_parameters(self):
        # Without $onMulti a second data statement is an error of its own: UG_DollarControlOptions, "$onMulti"
        again = "already got its data"
        self.rejects(f"Domain violation|{again}", "Set s(i) / u /; Parameter q(s) / u 1 /;", "Set s(i) 'late' / u, v, zz /;")
        self.rejects("Domain violation", "Set s / u, zz /;", "Set s(i);")
        self.rejects(f"more than one element|{again}", "Singleton Set s(i) / u /;", "Set s(i) / u, v /;")
        self.rejects(f"Domain violation|{again}", "Parameter q(i) / u 1 /;", "Parameter q(i) / v 2, outside 3 /;")
        self.rejects("Domain violation|follows an assignment", "Parameter q; q('u') = 1;", "Parameter r / 5 /, q(i) / v 2, outside 3 /;")
        self.rejects(f"Domain violation|{again}", "Parameter q(i,i) / u.u 1 /;", "Table q(i,i)\n   u  outside\nu  2  3\n;")
        self.rejects(f"changes its dimension|{again}", "Scalar r / 1 /; Parameter q(i) / u 1 /;", "Scalars r / 2 /, q / 3 /;")

    def test_aliases(self):
        before = "Alias (*,all); Parameter p; Variable w; Model mod / all /; Acronym red; File out;"
        for statement, message in (
            ("Alias (*,a,i);", "'i' is already a set"), ("Alias (a,*,b,ii);", "'ii' is already a set"), ("Alias (a,b);", "Unknown set"),
            ("Alias (i,a,j);", "multiple distinct sets"), ("Alias (a,i,all);", "multiple distinct sets"), ("Alias (i,a), (*,b,i);", "'i' is already a set"),
            ("Alias (i,a) (a,b) (b,j);", "multiple distinct sets"), ("Alias (i,a), (j);", "at least 2"),
            ("Alias (i,a,p);", "'p' is already declared as parameter"), ("Alias (*,a,w);", "already declared as variable"),
            ("Alias (i,a,obj);", "already declared as equation"), ("Alias (i,a,mod);", "already declared as model"),
            ("Alias (i,a,red);", "already declared as acronym"), ("Alias (i,a,out);", "already declared as file"),
        ):
            with self.subTest(statement=statement):
                with self.assertRaisesRegex(OpenGAMSError, message):
                    self.run_lines(before, statement)
                self.assertEqual(self.runtime.ctx.aliases, {"ii": "i", "all": "*"})
        ctx = self.run_lines("Alias (i,a,a,i), (*,all), (all,every)\n(a,b); Alias (b,i); Alias (*,all,*);")
        self.assertEqual(ctx.aliases, {"ii": "i", "a": "i", "all": "*", "every": "*", "b": "i"})

    def test_every_declaration_is_undone(self):
        """Whatever a handler did before it failed."""
        before = "Model mod / obj /; mod.optfile = 3; File out / 'a.txt' /; Acronym red; Alias (i,a);"
        for statement in ("Models mod 'text', late / obj /;", "Files late, out / 'b.txt' /;", "Acronyms blue, red;", "Alias (i,b), (a,c);",
                          "Set s / u /;", "Scalar s / 1 /;", "Equation s;"):
            with self.subTest(statement=statement):
                self.run_lines(before)
                runtime, ctx = self.runtime, self.runtime.ctx

                def state():
                    return ([{name: dict(vars(symbol)) for name, symbol in table.items()} for table in (ctx.models, runtime.put.files)],
                            dict(ctx.aliases), list(ctx.acronyms), list(ctx.sets), list(ctx.params), list(ctx.eqs))

                expected, run = state(), runtime._exec_declaration

                def fail_late(stmt):
                    run(stmt)
                    self.assertNotEqual(state(), expected)
                    raise OpenGAMSError("late")

                with unittest.mock.patch.object(runtime, "_exec_declaration", fail_late), self.assertRaisesRegex(OpenGAMSError, "late"):
                    runtime._exec_stmt(parse_gams(statement).statements[0], {})
                self.assertEqual(state(), expected)

    def test_a_name_stands_for_one_symbol(self):
        """Nothing can be declared under the name of another kind of symbol, least of all under that of an alias."""
        declarations = {
            "alias": ("Alias (i,k);", "Alias (*,k);", "Alias (i,new,k);"), "set": ("Set k;", "Set k / w /;", "Set new / w /, k(i) / u /;"),
            "parameter": ("Parameter k;", "Parameter new, k(i) / u 1 /;", "Scalar k / 1 /;", "Table k(i,i)\n   u\nu  1\n;"),
            "variable": ("Variable k;", "Positive Variables new, k(i) / u.l 1 /;"), "equation": ("Equation k;", "Equations new, k(i);", "k.. y =e= 1;"),
            "model": ("Model k;", "Models new / all /, k / obj /;"), "acronym": ("Acronym k;", "Acronyms new, k;"), "file": ("File k;", "Files new, k / 'k.txt' /;"),
        }
        for kind, firsts in declarations.items():
            for other, seconds in declarations.items():
                for second in seconds if other != kind else ():
                    if kind in ("set", "variable", "equation") and second.startswith("Table"):
                        continue  # a table may give them data: UG_SetDefinition, "Multi-Dimensional Sets"; UG_Variables
                    with self.subTest(first=firsts[0], second=second):
                        with self.assertRaisesRegex(OpenGAMSError, f"'k' is already declared as {kind}, so it cannot be declared as {other}|"
                                                    "already a set|multiple distinct sets"):
                            self.run_lines(firsts[0], second)
                        if second == "k.. y =e= 1;":  # refused before the program runs
                            continue
                        ctx = self.runtime.ctx
                        tables = {"alias": ctx.aliases, "set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
                                  "model": ctx.models, "acronym": ctx.acronyms, "file": self.runtime.put.files}
                        self.assertEqual([name for name, table in tables.items() if "k" in table], [kind])
                        self.assertFalse([name for name, table in tables.items() if "new" in table])

    def test_set_under_the_name_of_an_alias(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(OpenGAMSError, "'a' is already declared as alias, so it cannot be declared as set"):
                    self.run_lines("Alias (i,a);", mode, "Set new / x /, a / w /;")
                ctx = self.runtime.ctx
                self.assertEqual((ctx.resolve_set("a").elements, "new" in ctx.sets), ([("u",), ("v",)], False))

    def test_repeated_acronym_is_numbered_once(self):
        ctx = self.run_lines("Acronyms red, red, blue; Parameter q, ok; q = blue; ok = (q = blue); execute_unload 'q.gdx', q;")
        self.assertEqual((ctx.acronyms, ctx.params["ok"].get(())), (["red", "blue"], 1.0))
        ctx = self.run_lines("Acronym blue; Parameter q, ok; execute_load 'q.gdx', q; ok = (q = blue);")
        self.assertEqual(ctx.params["ok"].get(()), 1.0)

    def test_program_can_go_on(self):
        """Lookups by index see the restored records."""
        self.run_lines("Set s(i,i) / u.v /; Parameter q(i), n; n = sum(s(i,ii), 1);")
        runtime = self.runtime
        with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
            runtime._exec_stmt(parse_gams("Set s(i,i) / v.v, u.zz /;").statements[0], {})
        for line in "n = sum(s('v',i), 1);", "n = n + 10 * sum(s('u',i), 1);":
            runtime._exec_stmt(parse_gams("Parameter n;" + line).statements[1], {})
        self.assertEqual(runtime.ctx.params["n"].get(()), 10.0)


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
                self.assertNotIn("w", self.runtime.ctx.vars)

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

    def test_load_of_a_whole_file_respects_other_symbols(self):
        """Without a list, execute_load declares what the file holds; one name that is taken stops all of it."""
        bodies = {"parameter": "Scalar k / 7 /;", "set": "Set k / u /;", "variable": "Variable k; k.l = 7;", "equation": "Equation k; k.l = 7;"}
        others = {**{kind: f"{kind} k;" for kind in bodies}, "model": "Model k;", "file": "File k;", "acronym": "Acronym k;",
                  "alias": "Set old / x /; Alias (old,k);"}
        for kind, body in bodies.items():
            GAMSRuntime(base_dir=str(self.dir)).run_source(
                f"Scalar before / 1 /; {body} Scalar fresh / 2 /; execute_unload 'k.gdx'; execute_unload 'k.json';")
            for other, declaration in others.items():
                for load in ("execute_load 'k.gdx';", "execute_loaddc 'k.gdx';", "execute_load 'k.json';"):
                    with self.subTest(kind=kind, other=other, load=load):
                        runtime = self.runtime = GAMSRuntime(base_dir=str(self.dir))
                        ctx, source = runtime.ctx, f"Scalar before / 5 /; {declaration} {load}"
                        if other == kind:
                            runtime.run_source(source)
                            self.assertEqual((ctx.params["before"].get(()), ctx.params["fresh"].get(())), (1.0, 2.0))
                            continue
                        with self.assertRaisesRegex(OpenGAMSError, f"'k' is already declared as {other}, so it cannot be declared as {kind}"):
                            runtime.run_source(source)
                        tables = {"set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs, "model": ctx.models,
                                  "file": runtime.put.files, "acronym": ctx.acronyms, "alias": ctx.aliases}
                        self.assertEqual([name for name, table in tables.items() if "k" in table], [other])
                        self.assertEqual((ctx.params["before"].get(()), "fresh" in ctx.params), (5.0, False))
                        if other == "alias":
                            self.assertEqual(ctx.sets["old"].elements, [("x",)])

    def test_aliases_in_the_file_are_no_obstacle(self):
        source = "Set s / u /; Alias (s,a); Scalar k / 7 /; {}"
        for name in ("s.gdx", "s.json"):
            with self.subTest(name=name):
                GAMSRuntime(base_dir=str(self.dir)).run_source(source.format(f"execute_unload '{name}';"))
                ctx = GAMSRuntime(base_dir=str(self.dir)).run_source(f"Set s; Alias (s,a); execute_load '{name}';")
                self.assertEqual((ctx.sets["s"].elements, ctx.params["k"].get(())), ([("u",)], 7.0))

    def test_loop_variable_respects_other_symbols(self):
        for other in ("Model k;", "File k;", "Acronym k;", "Alias (i,k);"):
            with self.subTest(other=other), self.assertRaisesRegex(OpenGAMSError, "'k' is already declared as"):
                self.run_lines(other, "Scalar n; for(k = 1 to 2, n = n + k);")

    def test_defined_before_and_after_the_load(self):
        for load in self.LOADS:
            for lines in ((load, "Equation e(i);", ROWS, "Equation e(i);"), (load, "Equation e;", ROWS, "Equation e(i);")):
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
