"""Runtime semantics of whole programs, judged by the public GAMS User's Guide."""

import contextlib
import itertools
import logging
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from opengams import _backend, run_gams
from opengams.cli import _parse_gams_args, _source_options, build_parser
from opengams.errors import EvaluationError, NotSupportedError, OpenGAMSError, ParseError
from opengams.gdx.binary import write_gdx
from opengams.gdx.model import NA, UNDF, GdxSymbol, is_eps, is_na
from opengams.ir import ModelStatus, SolveResult, SolveStatus, VariableIR
from opengams.lang.runtime import GAMSRuntime, _at_fixed_values
from opengams.lang.session import Runtime
from opengams.reporting.listing import generate_listing
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import DEFAULT_REGISTRY
from opengams.studio.server import handle_export_request, handle_run_request

RUST = _backend.select()[1] is not None  # the engine of run_gams here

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
    # the documented tables have 0 for a number times EPS and for EPS / number; GAMS 55.2 gives EPS
    "*": ["f0EsSNU", "000xxNU", "E0ExxNU", "txxPMNU", "TxxMPNU", "NNNNNNU", "UUUUUUU"],
    # UNDF / 0 is not judged: "the resulting UNDF ... does not trigger additional error messages"
    "/": ["fxx00NU", "0xx00NU", "Exx00NU", "txxpmNU", "TxxmpNU", "NxxNNNU", "U??UUUU"],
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

    def test_stored_specials_and_comparisons(self):
        run("""$onundf
            Scalar a /na/, u /undf/, r /0/;
            r$(a and u) = 1;
            abort$(r <> 1 or not eps or not inf or not (-inf)) 'missing record';
            abort$(eps <> 0 or inf <= 5 or -inf >= 5) 'numeric comparison';
            abort$(not (a = na) or not (u = undf) or a = u) 'special equality';
        """)

    def test_not_of_a_missing_value(self):
        """The guide calls NA true, so "not NA" would be false; in published results of GAMS 32.2 (EUmod) it is true."""
        for source in ("r = not a;", "r = bool_not(a);", "p(i)$(not q(i)) = 5;", "p(i) = 5$(not q(i));", "r = sum(i$(not q(i)), 1);"):
            with self.subTest(source=source):
                source = "Set i /1, 2/; Scalar a /na/, r; Parameter p(i), q(i) /1 na/;\n" + source
                if RUST:
                    with self.assertRaisesRegex(EvaluationError, "'not' of NA.*mapVal"):
                        run(source)
                else:  # the Python engine takes it as false without a word
                    run(source)

    # a condition with "not u", the number of labels where it holds, and True if "not NA" decides it
    NOT_OF_MISSING = [
        ("mapVal(u(i))=5 or not u(i)", 2, False),
        ("not u(i) or mapVal(u(i))=5", 2, False),
        ("mapVal(u(i))<>5 and not u(i)", 1, False),
        ("not u(i) and mapVal(u(i))<>5", 1, False),
        ("(not u(i)) -> (mapVal(u(i))=5)", 2, False),
        ("(mapVal(u(i))<>5) -> not u(i)", 2, False),
        ("(not u(i))$(mapVal(u(i))<>5)", 1, False),
        ("(mapVal(u(i))<>5)$(not u(i))", 1, False),
        ("(u(i)$(mapVal(u(i))=5)) or not u(i)", 2, False),
        ("not (mapVal(u(i))<>5 and not u(i))", 2, False),
        ("mapVal(u(i))=5 or (0 xor (mapVal(u(i))<>5 and not u(i)))", 2, False),
        ("1 or not u(i)", 3, False),
        ("0 and not u(i)", 0, False),
        ("bool_or(mapVal(u(i))=5, bool_not(u(i)))", 2, False),
        ("bool_and(bool_not(u(i)), mapVal(u(i))<>5)", 1, False),
        ("not u(i)", 1, True),
        ("mapVal(u(i))=5 and not u(i)", 0, True),
        ("mapVal(u(i))<>5 or not u(i)", 2, True),
        ("(mapVal(u(i))=5) xor not u(i)", 2, True),
        ("(mapVal(u(i))=5) <=> not u(i)", 1, True),
        ("(mapVal(u(i))=5) -> not u(i)", 2, True),
    ]
    NOT_OF_MISSING_USES = [
        "p(i)$(%) = 1; total = sum(i, p(i));",
        "p(i) = 1$(%); total = sum(i, p(i));",
        "total = sum(i$(%), 1);",
        "total = sum(i, (%));",
        "total = sum(i, 1$(%));",
        "loop(i$(%), total = total + 1);",
        "loop(i, if(%, total = total + 1));",
        "s(i)$(%) = yes; total = card(s);",
        "e(i)$(%).. x(i) =e= 1; o.. z =e= sum(i, x(i)); solve m using lp min z; total = m.numEqu - 1;",
        "e(i).. x(i) =e= 1$(%); o.. z =e= sum(i, x(i)); solve m using lp min z; total = z.l;",
        "e(i).. x(i) =e= 1; o.. z =e= sum(i$(%), x(i)); solve m using lp min z; total = z.l;",
        "e(i).. x(i) =e= 1; o.. z =e= sum(i, x(i)$(%)); solve m using lp min z; total = z.l;",
    ]

    def test_not_of_a_missing_value_counts_where_it_decides(self):
        """The logical operators in the guide: "or" is 1 with one true side, "and" is 0 with one false side."""
        few, many = "/a, b, c/", "/a0*a9, b0*b9, c0*c9/"
        for (condition, count, decides), use in itertools.product(self.NOT_OF_MISSING, self.NOT_OF_MISSING_USES):
            for labels, data, times in ((few, "a NA, c 9", 1), (many, "(a0*a9) NA, (c0*c9) 9", 10)):
                with self.subTest(condition, use=use, labels=labels):
                    source = (
                        f"set i {labels}, s(i); parameter u(i) /{data}/, p(i); scalar total /0/;"
                        "variables z, x(i); equations o, e(i); model m /all/;" + use.replace("%", condition))
                    if decides and RUST:
                        with self.assertRaisesRegex(EvaluationError, "'not' of NA decides the result here.*if.mapVal"):
                            run_gams(source)
                    else:  # the Python engine takes "not NA" as false without a word
                        self.assertEqual(run_gams(source).params["total"].get(()), count * times)

    def test_not_of_a_missing_scalar(self):
        for condition, result in (
                ("mapVal(a)=5 or not a", 1), ("not a or mapVal(a)=5", 1), ("mapVal(a)<>5 and not a", 0),
                ("mapVal(b)=4 or not b", 1), ("not (not a or 1)", 0), ("(not a and 0) or 1", 1)):
            with self.subTest(condition):
                run(f"$onUndf\nscalars a /NA/, b /UNDF/, r /7/, q /7/; r = ({condition}); q$({condition}) = 1;"
                    f"abort$(r <> {result} or q <> {1 if result else 7}) 'wrong', r, q;")

    def test_not_of_a_missing_value_before_a_random_draw(self):
        """With "not NA" as 0 or as 1 the number of draws differs, so the error stays even if the result is 0."""
        def results(source, reading):
            source = "option seed=5; set i /1*3/; scalars cost /NA/, a, b, r; parameter p(i);" + source
            ctx = run_gams(source.replace("%", reading) + "r = uniform(0,1);")
            return [ctx.params[name].get(()) for name in "abr"]

        for body in ("(uniform(0,1)<0.2)", "round(uniform(0,0.4))", "(0*uniform(0,1))"):
            source = f"a = {body}$(%); b = {body}$(not (%));"
            with self.subTest(source):
                self.assertEqual(results(source, "0"), results(source, "1"))
                if RUST:
                    with self.assertRaisesRegex(EvaluationError, "'not' of NA decides"):
                        results(source, "not cost")
                else:
                    self.assertEqual(results(source, "not cost"), results(source, "0"))
        for source in (
                "p(i) = (0*uniform(0,1))$(%);", "p(i)$((%) and uniform(0,1)<0) = 1;",
                "loop(i$((%) and uniform(0,1)<0), a = 1);", "a = sum(i$((%) and uniform(0,1)<0), 1);",
                "a = sum(i$(%), 0*uniform(0,1));", "a = sum(i, (0*uniform(0,1))$(%));"):
            with self.subTest(source):
                self.assertNotEqual(results(source, "0"), results(source, "1"))
                if RUST:
                    with self.assertRaisesRegex(EvaluationError, "'not' of NA decides"):
                        results(source, "not cost")
        for source in ("a = (%) and uniform(0,1)<0;", "a = 0$((%) and uniform(0,1)<0.5);"):  # drawn in both readings
            with self.subTest(source):
                self.assertEqual(results(source, "not cost"), results(source, "0"))
                self.assertEqual(results(source, "0"), results(source, "1"))

    def test_report_only_available_node_counts(self):
        run("""
            Set i /first, second/;
            Parameter nodes(i) /first 17, second NA/, report(i);
            report(i)$(nodes(i) <> NA) = nodes(i);
            abort$(report('first') <> 17 or report('second') <> 0) 'unexpected report';
            abort$(not rel_ne(17,NA) or not rel_eq(NA,NA) or rel_ne(NA,NA)) 'missing value';
        """)

    def test_ordering_missing_values(self):
        for op in ("<", "<=", ">", ">="):
            for expr in (f"na {op} 5", f"5 {op} undf"):
                with self.assertRaisesRegex(EvaluationError, f"Cannot order NA or UNDF with '{op}'.*mapVal"):
                    run(f"$onundf\nScalar r; r = 1$({expr});")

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

    # what holds a special value for b, where p has no record: declaration, reference
    PLACES = {
        "parameter": ("q(i)$sameas(i,'b') = {};", "q(i)"), "level": ("x.l('b') = {};", "x.l(i)"),
        "marginal": ("x.m('b') = {};", "x.m(i)"), "lower": ("x.fx(i) = 1; x.lo('b') = -{};", "x.lo(i)"),
        "upper": ("x.fx(i) = 1; x.up('b') = {};", "x.up(i)"), "data": ("", "c(i)"),
        "loaded": ("execute_unload 'x.gdx', w=x; execute_load 'x.gdx', x;", "x.l(i)"),
    }
    PRODUCTS = ("z = sum(i, p(i)*{0});", "z = sum(i, {0}*p(i));", "r(i) = p(i)*{0}; z = sum(i, r(i));",
                "r(i) = {0}*2*p(i)/2; z = sum(i, r(i));", "z = sum(i, p(i)*({0} + 1)) - 1;",
                "z = sum(i, sum(k$sameas(i,k), p(k)*{0}));", "z = sum(i$p(i), 0) + sum(i, (p(i)$1)*{0});",
                "r(i)$(ord(i) and p(i)*{0}) = 1; z = 2*sum(i, r(i));", "z = 2$(1 or sum(i, p(i)*{0}));",
                "z = sum(i$(p(i)*{0} >= 0), p(i)) + 1;", "r(i)$(p(i)*{0} >= 0) = p(i); z = 2*sum(i, r(i));")

    def places(self, value):
        for place, (setup, ref) in self.PLACES.items():
            head = (f"$onUndf\nSet i /a,b/; Alias (i,k); Parameter p(i) /a 1/, q(i) /a 2/, c(i) /a 2, b {value}/, r(i);\n"
                    f"Scalar z; r(i) = 0; Variable x(i), w(i); x.l('a') = 2; x.m('a') = 2; w.l(i) = 2; w.l('b') = {value};\n")
            if place in ("lower", "upper"):
                setup += " x.fx('a') = 2;"
            yield place, head + setup.format(value) + "\n", ref

    def outcome_in(self, source):
        with tempfile.TemporaryDirectory() as directory:
            try:
                return value(run(source, base_dir=directory), "z")
            except EvaluationError as exc:
                return "error" if "zero and infinity" in str(exc) or "Division by" in str(exc) else str(exc)

    def test_zero_factor_does_not_hide_infinity(self):
        for bad, wants in (("inf", "error"), ("5", 2.0)):
            for place, head, ref in self.places(bad):
                for product in self.PRODUCTS:
                    with self.subTest(place=place, value=bad, product=product):
                        self.assertEqual(self.outcome_in(head + product.format(ref)), wants)

    def test_default_bounds_are_infinite(self):
        head = "Set i /a,b/; Parameter p(i) /a 1/; Scalar z; Variable x(i); Positive Variable y(i); x.fx('a') = 2;\n"
        for ref, want in (("x.up", "error"), ("x.lo", "error"), ("y.up", "error"), ("y.lo", 0.0)):
            with self.subTest(ref):
                self.assertEqual(self.outcome_in(head + f"z = sum(i, p(i)*{ref}(i));"), want)

    def test_zero_factor_does_not_hide_na_and_undf(self):
        """Statements cannot store NA or UNDF in a variable, but a file can hold them."""
        for bad in ("na", "undf"):
            head = f"$onUndf\nSet i /a,b/; Parameter p(i) /a 1/, q(i) /a 2, b {bad}/, r(i); Scalar z;\n"
            for text in ("z = sum(i, p(i)*q(i));", "z = sum(i, q(i)*p(i));", "r(i) = p(i)*q(i); z = sum(i, r(i));"):
                with self.subTest(value=bad, text=text):
                    self.assertEqual(self.outcome_in(head + text), bad.upper())
        for attr in range(2):
            for bad in (NA, UNDF):
                record = [2.0, 2.0, -INF, INF, 1.0]
                spoiled = list(record)
                spoiled[attr] = bad
                symbol = GdxSymbol("x", "var", 1, "", ["*"])
                symbol.subtype = "free"
                symbol.records = {("a",): tuple(record), ("b",): tuple(spoiled)}
                with self.subTest(attr="lm"[attr], value=bad), tempfile.TemporaryDirectory() as directory:
                    write_gdx(os.path.join(directory, "x.gdx"), [symbol])
                    ctx = run("$onUndf\nSet i /a,b/; Parameter p(i) /a 1/; Scalar z; Variable x(i);\n"
                              f"execute_load 'x.gdx', x;  z = sum(i, p(i)*x.{'lm'[attr]}(i));", base_dir=directory)
                    self.assertEqual(value(ctx, "z"), tag(bad))

    def test_zero_numerator_does_not_hide_a_zero_divisor(self):
        for bad, want in (("0", "error"), ("eps", "error"), ("inf", 0.5), ("4", 0.5)):
            for place, head, ref in self.places(bad):
                for text in ("z = sum(i, p(i)/{0});", "r(i) = p(i)/{0}; z = sum(i, r(i));", "z = sum(i, p(i)*(1/{0}));"):
                    with self.subTest(place=place, value=bad, text=text):
                        self.assertEqual(self.outcome_in(head + text.format(ref)), want)

    # p and t have no record for b, whose label is no number either; none has no record at all
    SPARSE = ("Set i /1,b/, all /1,2,3/, u(all) /3,1/; Alias (i,k); Parameter p(i) /1 1/, q(i) /b 1/, t(i) /1 1/, r(i);\n"
              "Parameter none(i), c(i) /1 2, b inf/, w(all); Scalar z, n /0.5/; Variable x(i), o; Equation e;\n"
              "none(i) = 0; w(all) = 0; x.l(i) = 0; z = 0;\n")
    SOLVE = " Model m /e/; solve m using nlp minimizing o;"

    def test_condition_of_one_factor_does_not_leave_out_the_term(self):
        """"In case the logical condition is not satisfied the value of zero is assigned", and 0*NA is NA in the table of
        the extended range arithmetic: https://www.gams.com/latest/docs/UG_CondExpr.html and UG_Parameters.html"""
        for n in (2, 40):
            head = f"Set i / 1*{n} /; Parameter p(i) / 1 2, 2 NA /, q(i) / 1 4 /; Scalar z;\n"
            for body in ("(1$q(i))*p(i)", "p(i)*(1$q(i))", "(1$(sqr(q(i))>0))*p(i)"):
                with self.subTest(body=body, n=n):
                    self.expect(run_gams(head + f"z = sum(i, {body});"), z="NA")
            for body in ("1$q(i)*q(i)**(-0.5)", "(1$q(i))*(1/q(i))"):  # as in PEP 1-1, https://www.pep-net.org
                with self.subTest(body=body, n=n), self.assertRaises(EvaluationError) as caught:
                    run_gams(head + f"z = sum(i, {body});")
                self.assertEqual(caught.exception.line, 2)
                if RUST:
                    self.assertIn("move the condition to the index: sum(i$x(i), ...)", caught.exception.message)
            self.expect(run_gams(head + "z = sum(i$q(i), q(i)**(-0.5));"), z=0.5)

    def test_zero_factor_does_not_hide_a_failing_lag_or_label(self):
        lag, label = "Division by zero", "Cannot convert set label"
        cases = {
            "z = sum(i$q(i+(1/t(i))), p(i));": lag,
            "z = sum(i$i.val, p(i));": label,
            "r(i)$q(i+(1/t(i))) = p(i);": lag,
            "r(i)$i.val = p(i);": label,
            "z = sum(i$q(i+(1/t(i))), 5$p(i));": lag,
            "z = sum(i$i.val, (1/t(i))$t(i));": label,
            "z = sum(i$(none(i)*c(i) >= 0), 5$p(i));": "zero and infinity",
            "z = sum(i$(i.val > 0), p(i));": label,
            "z = sum(i, p(i)$q(i+(1/t(i))));": lag,
            "z = sum(i, p(i)*q(i+(1/t(i))));": lag,
            "z = sum(i, p(i)*i.val);": label,
            "z = sum(i$q(i+n), none(i));": "must be an integer",
            "z = sum(i$q(i+1.5), none(i));": "must be an integer",
            "w(u) = 0*w(u) + 1; z = sum(u$w(u+1), 0*w(u));": "not ordered",
            "z = sum(i, p(i)*sameas(i,1/t(i)));": lag,
            "z = sum(i, p(i)*ord(i.tl,1/t(i)));": lag,
            "z = 1$(0 and q('1') and sum(i, q(i+(1/t(i)))));": lag,
            "z = 1$(n and sum(i$i.val, 1));": label,
            # only records that exist can be erased, but the condition is evaluated for all
            "r(i)$(1/t(i)) = 0;": lag,
            "r(i)$i.val = 0;": label,
            "r(i)$q(i+(1/t(i))) = 0;": lag,
        }
        for text, message in cases.items():
            with self.subTest(text), self.assertRaisesRegex(EvaluationError, message):
                run(self.SPARSE + text)

    def test_conditions_apply_in_order(self):
        """An inner or later filter does not hide an outer or earlier condition that fails; the other way round it does."""
        solve = " Model m /all/; solve m using nlp minimizing o;"
        failing = {"1/t(i)": "Division by zero", "i.val": "Cannot convert set label",
                   "p(i)*c(i) >= 0": "zero and infinity", "p(i+(1/t(i)))": "Division by zero"}
        cases = [  # with the failing condition first; with the filter first
            ("z = sum(i, (5$p(i))$({0}));", "z = sum(i, (5$({0}))$p(i));"),
            ("z = sum(i, ((5$p(i))$t(i))$({0}));", "z = sum(i, ((5$({0}))$t(i))$p(i));"),
            ("z = sum(i$({0}), 5$p(i));", "z = sum(i$p(i), 5$({0}));"),
            ("z = sum(i$(p(i)$({0})), 5);", "z = sum(i$(({0})$p(i)), 5);"),
            ("z = sum(i$(({0}) and p(i)), 5);", "z = sum(i$(p(i) and ({0})), 5);"),
            ("z = sum(i$(({0}) and p(i) > 0), 5);", "z = sum(i$(p(i) > 0 and ({0})), 5);"),
            ("z = smax(i$(({0}) and d(i)), 5);", "z = smax(i$(d(i) and ({0})), 5);"),
            ("r(i) = (5$p(i))$({0}); z = sum(i, r(i));", "r(i) = (5$({0}))$p(i); z = sum(i, r(i));"),
            ("r(i)$(p(i)$({0})) = 5; z = sum(i, r(i));", "r(i)$(({0})$p(i)) = 5; z = sum(i, r(i));"),
            ("r(i)$({0}) = 5$p(i); z = sum(i, r(i));", "r(i)$p(i) = 5$({0}); z = sum(i, r(i));"),
            ("none(i)$(({0}) and p(i)) = 0; z = 5;", "none(i)$(p(i) and ({0})) = 0; z = 5;"),
            ("d(i)$(({0}) and p(i)) = no; z = 5;", "d(i)$(p(i) and ({0})) = no; z = 5;"),
            ("loop(i$(({0}) and d(i)), z = 5;);", "loop(i$(d(i) and ({0})), z = 5;);"),
            ("loop(i$(({0}) and p(i)), z = 5;);", "loop(i$(p(i) and ({0})), z = 5;);"),
            ("loop(i$(({0}) and p(i) > 0), z = 5;);", "loop(i$(p(i) > 0 and ({0})), z = 5;);"),
            ("loop(i$(p(i)$({0})), z = 5;);", "loop(i$(({0})$p(i)), z = 5;);"),
            ("loop(i$(d(i)$({0})), z = 5;);", "loop(d(i)$({0}), z = 5;);"),
            ("z = 5; e.. o =e= sum(i, (x(i)$p(i))$({0}));" + solve, "z = 5; e.. o =e= sum(i, (x(i)$({0}))$p(i));" + solve),
            ("z = 5; e.. o =e= 1; Equation g(i); g(i)$(({0}) and p(i)).. x(i) =e= 1;" + solve,
             "z = 5; e.. o =e= 1; Equation g(i); g(i)$(p(i) and ({0})).. x(i) =e= 1;" + solve),
        ]
        head = self.SPARSE + "Set d(i) /1/;\n"
        for condition, message in failing.items():
            for first, second in cases:
                with self.subTest(first.format(condition)), self.assertRaisesRegex(EvaluationError, message):
                    run(head + first.format(condition), check_only=" solve" in first)
                if condition == "p(i+(1/t(i)))":  # false for the only tuple
                    continue
                with self.subTest(second.format(condition)):
                    self.expect(run(head + second.format(condition), check_only=" solve" in second), z=5.0)

    def test_loop_guard_after_its_set_has_grown(self):
        """From then on the loop visits every later tuple, and d still guards the condition after it."""
        head = "Set i /1*4/, d(i) /1/; Parameter t(i) /1 1, 2 1, 4 1/; Scalar z / 0 /;\n"
        for condition in ("d(i) and 1/t(i)", "(1/t(i))$d(i)"):
            with self.subTest(condition):
                ctx = run(head + f"loop(i$({condition}), z = z + 1; d('2') = yes; d('4') = yes;);")
                self.expect(ctx, z=3.0)  # 3 is not in d, and t has no record for it
                with self.assertRaisesRegex(EvaluationError, "Division by zero"):
                    run(head + f"loop(i$({condition}), z = z + 1; d('3') = yes;);")

    def test_loop_meets_infinity_on_the_way(self):
        """The filter d chooses the tuples until the condition before it can fail."""
        ctx = run(self.SPARSE + "Set d(i) /1/; c('b') = 3; loop(i$(p(i)*c(i) >= 0 and d(i)), z = z + 1; d('b') = yes;);")
        self.expect(ctx, z=2.0)
        with self.assertRaisesRegex(EvaluationError, "zero and infinity"):
            run(self.SPARSE + "Set d(i) /1/; c('b') = 3; loop(i$(p(i)*c(i) >= 0 and d(i)), c('b') = inf;);")

    def test_zero_coefficient_does_not_hide_a_failing_constant(self):
        lag, label = "Division by zero", "Cannot convert set label"
        cases = {
            "p(i)*(x(i) + 1/t(i))": lag, "p(i)*x(i)/t(i)": lag, "p(i)*(x(i)/t(i))": lag, "p(i)*x(i+(1/t(i)))": lag,
            "p(i)*x(i)**(1/t(i))": lag, "p(i)*exp(x(i)/t(i))": lag, "p(i)*(x(i)$i.val)": label,
            "p(i)*(x(i)$q(i+(1/t(i))))": lag, "p(i)*sum(k, x(k)*(1/t(k)))": lag, "p(i)*sum(k$(1/t(k)), x(k))": lag,
            "p(i)*(x(i) + c(i))": "Non-finite", "p(i)*ifthen(q(i), x(i)/t(i), x(i))": lag,
        }
        for term, message in cases.items():
            with self.subTest(term), self.assertRaisesRegex(EvaluationError, message):
                run(f"{self.SPARSE}e.. o =e= sum(i, {term});{self.SOLVE}", check_only=True)

    def test_zero_factor_still_skips_what_cannot_fail(self):
        cases = {"z = sum(i$q(i+1), p(i));": 1.0, "z = sum(i, p(i)$c(i));": 1.0, "z = sum(i$c(i), p(i)*x.l(i)) + 1;": 1.0,
                 "z = sum(i, p(i)*sameas(i,'1'));": 1.0, "z = sum(i, p(i)*ord(i)*card(c));": 2.0,
                 "z = sum(i, (p(i)/t(i))$t(i));": 1.0, "r(i) = 3; r(i)$(c(i) > 5) = 0; z = sum(i, r(i));": 3.0}
        for text, want in cases.items():
            with self.subTest(text):
                self.expect(run(self.SPARSE + text), z=want)
        for term in ("p(i)*(x(i)$c(i))", "p(i)*((x(i)/t(i))$t(i))", "p(i)*ifthen(t(i), x(i)/t(i), x(i))",
                     "p(i)*sum(k$t(k), x(i)/t(k))", "p(i)*x(i+1) + p(i)*x(i)",
                     "p(i)*((c(i) - c(i) + 1)*x(i))", "p(i)*((c(i) or 1)*x(i))", "p(i)*(x(i)*(c(i) or 1))", "p(i)*ifthen(c(i), x(i), 1)"):
            with self.subTest(term):
                ctx = run(f"{self.SPARSE}e.. o =e= sum(i, {term});{self.SOLVE}", check_only=True)
                self.assertIn(("1",), [v.indices for v in ctx.solves[0].problem.variables])

    def test_infinite_level_in_an_equation(self):
        source = ("Set i /a,b/; Parameter p(i) /a 1/; Variable x(i), z; Equation e; x.l('b') = inf;\n"
                  "e.. z =e= sum(i, p(i)*x.l(i)*x(i)); Model m /e/; solve m using lp minimizing z;")
        with self.assertRaisesRegex(EvaluationError, "Non-finite"):
            run(source, check_only=True)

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
Scalar a, b, c, d, n, m, w / 0 /, k / eps /, l / 0 /, g;  Set s(i), t(i);  Parameter q(i);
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
Scalar s, sc, sq, sm, sl / 0 /;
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
Scalar z1, z2, s, l / 0 /, c;  Variable x(i);  Parameter r(i);
z1 = n(k);  z2 = n(k) + 100*n(h);  r(k) = 7;  x.fx(k) = 4;  x.l(h) = n(k) + n(h);
s = sum(k, n(k));  loop(k, l = l + n(k));  c = card(k);
""")
        self.expect(ctx, z1=3.0, z2=203.0, s=3.0, l=3.0, c=1.0)
        self.assertEqual(ctx.params["r"].values, {("b",): 7.0})
        self.assertEqual((ctx.vars["x"].lower[("b",)], ctx.vars["x"].upper[("b",)]), (4.0, 4.0))
        self.assertEqual(ctx.vars["x"].level[("a",)], 5.0)

    def test_empty_and_assignment_clears(self):
        ctx = run(self.HEAD + """
Scalar z, c, c2, s;  Singleton Set e(i);  e(i) = no;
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
        self.assertEqual(labels(ctx, "s"), ["a"])  # the first in the order of the labels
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

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_lead_in_the_filter_of_a_left_side(self):
        """"A lag or lead to the left of the '..' symbol is a modification of the domain of definition of the equation",
        and the equation kk(t+1) is listed as kk(t2), kk(t3) and so on:
        https://www.gams.com/latest/docs/UG_OrderedSets.html#UG_OrderedSets_LagsAndLeadsInEquations"""
        head = ("Sets i / a, b /, t / 1*40 /, on(i,t) / a.(2,5), b.(1,4,40) /; Variables x(i,t), z; Equations e(i,t), o;\n"
                "o.. z =e= 0; Parameters p(i,t), r(i,t); Model m / all /;\n")
        tail = "\nSolve m using lp min z; Scalar rows; rows = m.numEqu; r(i,t) = x.l(i,t); p(on(i,t+1)) = ord(t);"
        ctx = run_gams(head + "e(on(i,t+1)).. x(i,t+1) =e= ord(t);" + tail)
        want = {("a", "2"): 1.0, ("a", "5"): 4.0, ("b", "4"): 3.0, ("b", "40"): 39.0}  # b.1 has no t before it
        for name in "pr":
            self.assertEqual({k: v for k, v in ctx.params[name].values.items() if v}, want)
        self.expect(ctx, rows=5.0)
        ctx = run_gams(head + "e(i,t+1)$on(i,t+1).. x(i,t+1) =e= ord(t);" + tail)
        self.assertEqual({k: v for k, v in ctx.params["r"].values.items() if v}, want)
        for source, message in (("Scalar s; s = sum(on(i,t+1), 1);", "Write a condition"),
                                ("loop(on(i,t+1), p(i,t) = 1);", "Write a condition"),
                                ("p(on(i,t+1)) = ord(on);", "ord(on)")):
            with self.subTest(source=source), self.assertRaises(OpenGAMSError) as caught:
                run_gams(head + source)
            self.assertIn(message, str(caught.exception))
            self.assertEqual(caught.exception.line, 3)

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

    @unittest.skipUnless(RUST, "new functions are only in the Rust engine")
    def test_calendar(self):
        """Serial day 1 is 1 January 1900."""
        ctx = run("$eval d jdate(2024,2,29)\n$eval y gyear(%d%)\n"
                  "Set i / 1*3 /; Parameter p(i,*); Scalar first, d / %d% /, y / %y% /, t, h, m, s, ms, now;\n"
                  "first = jdate(1900,1,1); p(i,'day') = gday(d - 1 + ord(i)); p(i,'month') = gmonth(d - 1 + ord(i));\n"
                  "p(i,'leap') = gleap(jdate(1998 + ord(i),1,1)); t = jdate(2024,2,29) + jtime(14,30,5);\n"
                  "h = ghour(t); m = gminute(t); s = gsecond(t); ms = gmillisec(t);\n"
                  "now = jstart = jstart and jstart <= jnow and jnow - jstart < 0.1;")
        self.expect(ctx, first=1.0, d=45350.0, y=2024.0, h=14.0, m=30.0, s=5.0, ms=0.0, now=1.0)
        self.assertEqual(ctx.params["p"].values, {
            ("1", "day"): 28.0 + 1, ("2", "day"): 1.0, ("3", "day"): 2.0, ("1", "month"): 2.0, ("2", "month"): 3.0,
            ("3", "month"): 3.0, ("2", "leap"): 1.0})
        for wrong, message in (("jdate(2023,2,29)", "no day 29"), ("jdate(1800,1,1)", "1900"), ("gyear(0)", "serial day 0"),
                               ("gdow(1)", "mod(floor(d),7)"), ("betaReg(1,2,3)", "embedded Python"), ("heapFree", "heapSize")):
            with self.subTest(wrong=wrong), self.assertRaises(EvaluationError) as caught:
                run(f"Scalar a; a = {wrong};")
            self.assertIn(message, str(caught.exception))

    @unittest.skipUnless(RUST, "new functions are only in the Rust engine")
    def test_beta_and_logit(self):
        ctx = run("Scalar a, b, c; a = beta(2,3); b = logBeta(200,300); c = logit(0.2);")
        for name, expected in (("a", 1 / 12), ("b", math.lgamma(200) + math.lgamma(300) - math.lgamma(500)), ("c", math.log(0.25))):
            self.assertAlmostEqual(ctx.params[name].get(()), expected, places=11)
        # A symbol of the program keeps its name, as with gamma
        self.expect(run("Set i / a /; Parameter beta(i) / a 4 /, logit / 3 /; Scalar s; s = beta('a') + logit;"), s=7.0)
        big = run("Scalar a, b, c, d; a = 1e16*beta(1e16,1); b = logBeta(1e15,1) + log(1e15); c = gyear(jdate(2023,1,1) - 1e-9);")
        self.expect(big, a=1.0, b=0.0, c=2022.0)
        for wrong in ("beta(0,1)", "logBeta(1,-1)", "logit(1)"):
            with self.subTest(wrong=wrong), self.assertRaises(EvaluationError):
                run(f"Scalar a; a = {wrong};")
        solve = run_gams("Positive variables x, y; Variable z; Equations o, c; Scalars lx, ly, p / 0.3 /; x.lo = 0.01; x.up = 0.9; x.l = 0.5;\n"
                         "y.lo = 0.5; y.up = 3; y.l = 1; c.. x =l= gyear(jdate(2024,1,1))/2024;\n"
                         "o.. z =e= sqr(logit(x) - logit(p)) + sqr(logBeta(y,2) - logBeta(1.5,2)) + sqr(beta(y,2) - beta(1.5,2));\n"
                         "Model m / all /; Solve m using dnlp min z; lx = x.l; ly = y.l;")
        for name, expected in (("lx", 0.3), ("ly", 1.5)):
            self.assertAlmostEqual(solve.params[name].get(()), expected, places=3)

    def test_aggregates_over_empty_domains(self):
        ctx = run("Set i / a, b /, e(i);  Parameter p(i) / a 3, b -2 /;  Scalar lo, hi, pr, su, lo0, hi0, pr0;  e(i) = no;\n"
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
        ctx = run(self.LP.format(cap=3, yup=10) + "Scalar a, b, e, f;\nSolve m using lp min z;\n"
                  "m.solvestat = 4;  m.modelstat = 13;  m.numinfes = 2;  m.iterlim = 7;\n"
                  "a = m.solvestat;  b = m.modelstat;  e = m.numinfes;  f = m.iterlim;")
        self.expect(ctx, a=4.0, b=13.0, e=2.0, f=7.0)
        for tail in ("Scalar a;\na = m.nosuch;", "m.nosuch = 1;", "display m.nosuch;"):
            with self.subTest(tail=tail), self.assertRaisesRegex(EvaluationError, "(?i)attribute"):
                run(self.LP.format(cap=3, yup=10) + tail)

    def test_optfile_and_scaleopt_are_announced(self):
        ctx = run(self.LP.format(cap=3, yup=10) + "x.scale = 10;\nm.optfile = 1;  m.scaleopt = 1;\n"
                  "Solve m using lp min z;\nSolve m using lp min z;")
        log = "\n".join(ctx.log)
        self.assertIn("optfile", log)
        self.assertRegex(log, "(?i)scaleopt")


class EmptyEquations(Case):
    """UG_GamsCall, tolInfeas, and UG_ExecErrPerformance: a row without variables is checked, not handed to the solver."""

    SRC = ("Set i /a, b, c/; Alias (i, j); Positive Variable x(i,j); Variable z; x.up(i,j) = 4; Equations o, s(i,j);\n"
           "o.. z =e= sum((i,j), x(i,j));  s(i,j)$(ord(i) >= ord(j)).. x(i,j) =e= x(j,i);\n"
           "Model m / all /; Solve m using lp max z; Scalars n, v, k, r; n = m.numEqu; v = m.numVar; k = m.numNz; r = z.l;")

    def test_an_equation_in_which_every_variable_cancels(self):
        # The Python engine counts the three equations x(i,i) =e= x(i,i), as the Rust engine did before 0.8.0
        self.expect(run(self.SRC), n=4.0 if RUST else 7.0, v=10.0, k=16.0, r=36.0)

    def test_one_that_cannot_hold_is_reported(self):
        ctx = run("Variables x, z; Scalar q /0/, s; Equations a, b; a.. z =e= x; b.. q*x =e= 1; x.lo = 1;\n"
                  "Model m / all /; Solve m using lp min z; s = m.modelStat;")
        self.expect(ctx, s=4.0)


    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_one_that_is_slightly_off_stays_and_is_named(self):
        """By default tolInfeas is 10 times the machine precision."""
        src = ("Variables x, z; Scalar n; Equations a, b, c; a.. z =e= x; b.. 0*x =e= {}; c.. 0*x =l= 0; x.lo = 1;\n"
               "Model m / all /; {} Solve m using lp min z; n = m.numEqu;")
        for off, option, count, said in (("1e-7", "", 2.0, True), ("1e-15", "", 1.0, False), ("0", "", 1.0, False),
                                         ("1e-7", "m.holdFixed = 1;", 1.0, True), ("1e-7", "m.tolInfeas = 1e-6;", 1.0, False)):
            with self.subTest(off=off, option=option):
                ctx = run(src.format(off, option))
                self.expect(ctx, n=count)
                text = "In b no variable is left, and the sides differ by 1.0e-7. GAMS stops here"
                self.assertEqual(any(text in line for line in ctx.log), said, ctx.log)
        log = "\n".join(run(src.format("1e-5", "m.tolInfeas = 1e-4;")).log)
        self.assertIn("a row without variables may be off by 1e-6 at most", log)
        self.assertNotIn("GAMS stops", log)


class BranchingPriority(Case):
    """UG_Variables: ".prior" of a discrete variable, which shares its place with ".scale"; +inf relaxes it."""

    CAP = ("Binary Variable x; Variable z; Equations o, c;\no.. z =e= x;  c.. x =l= .5;  Model m / all /;\n"
           "{head}\nSolve m using mip max z;\nScalar r;  r = x.l;")

    def test_infinity_relaxes(self):
        for head, expected in (("x.prior = inf;", 0.5), ("x.prior = inf;  x.prior = 1;", 0.0),
                               ("x.prior = inf;  option clear = x.prior;", 0.0), ("x.prior = 3;  m.priorOpt = 1;", 0.0),
                               ("Binary Variable x / prior inf /;", 0.5)):
            with self.subTest(head=head):
                self.expect(run(self.CAP.format(head=head)), r=expected)

    def test_values_by_element(self):
        ctx = run("Set i / a, b /;  Integer Variable x(i) / b.prior 4 /;  Variable z;  Equation o;\n"
                  "o.. z =e= sum(i, x(i));  x.up(i) = 1.5;  x.prior('a') = inf;  Model m / all /;\n"
                  "Solve m using mip max z;\nScalar r, a, b;  r = z.l;  a = x.prior('a');  b = x.prior('b');\n"
                  "display x.prior;")
        self.expect(ctx, r=2.5, a="INF", b=4.0)
        self.assertEqual(ctx.displays[-1].data, {("a",): math.inf, ("b",): 4.0})

    def test_gdx_keeps_it_in_the_field_of_scale(self):
        for name in ("p.gdx", "p.ogdx.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                run(f"Binary Variable x;  x.prior = inf;  execute_unload '{name}', x;", base_dir=tmp)
                ctx = run(f"Binary Variable x;  execute_load '{name}', x;  Scalar r, s;  r = x.prior;\n"
                          f"execute_load '{name}', s = x.prior;", base_dir=tmp)
                self.expect(ctx, r="INF", s="INF")

    def test_only_discrete_variables_have_it(self):
        for text in ("Variable x;  x.prior = 1;", "Positive Variable x;  Scalar r;  r = x.prior;",
                     "Variable x;  display x.prior;", "Variable x / prior 1 /;", "Equation e;  e.prior = 1;",
                     "Variable x;  option kill = x.prior;"):
            with self.subTest(text=text), self.assertRaisesRegex(EvaluationError, "branching priority"):
                run(text)

    def test_data_cannot_give_both(self):
        with self.assertRaisesRegex(EvaluationError, "no scale factor"):
            run("Binary Variable x / prior 2, scale 5 /;")

    def test_scale_does_not_relax(self):
        with self.assertRaisesRegex(EvaluationError, "no scale factor"):
            run("Variable x / scale inf /;  Binary Variable x;")
        for text in ("x.scale = inf;", "Binary Variable x / scale inf /;", "x.prior = inf;  x.scale = 2;",
                     "x.prior = inf;  option clear = x.scale;", "$ondotscale\nx = inf;"):
            with self.subTest(text=text), self.assertRaisesRegex(EvaluationError, "Use .prior"):
                run("Binary Variable x;\n" + text)

    @unittest.skipUnless(RUST, "the Python engine takes .scale of a discrete variable as its priority")
    def test_scale_is_no_other_name(self):
        """UG_Variables, "Variable Attributes": .scale is "Only applicable for continuous variables"."""
        for text in ("Binary Variable x;  x.scale = 5;", "Integer Variable x;  Scalar r;  r = x.scale;",
                     "Binary Variable x / scale 5 /;", "Integer Variable x;  display x.scale;",
                     "Integer Variable x;  option clear = x.scale;", "Variable x;  x.scale = 5;  Binary Variable x;"):
            with self.subTest(text=text), self.assertRaisesRegex(EvaluationError, "Use .prior"):
                run(text)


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
        # Each engine looks for IPOPT in its own way
        with mock.patch.object(DEFAULT_REGISTRY._solvers["ipopt"], "is_available", lambda: False), \
                mock.patch.dict(os.environ, OPENGAMS_IPOPT_LIB="missing/libipopt.so"):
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
                    self.assertLogs("opengams", "WARNING") as log:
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
        source = "file f / 'x.txt' /;\nput f;\nput 'x';\nputclose;\nScalar s / 0 /;\ndisplay s;"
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
Set i / i1*i5 /, j / j1*j3 /;  Scalar n / 0 /, r / 0 /, a / 0 /, w, k / 0 /;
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
        ctx = run("Set i / i1*i5 /;  Scalar go / 1 /, n / 0 /;\nloop(i$go,  n = n + 1;  go$(n = 2) = 0;);")
        self.expect(ctx, n=2.0)

    def test_loop_condition_changed_by_the_body(self):
        head = ("Set i /a,b,c,e/, d(i) /a/; Alias (i,k), (d,dd); Singleton Set s(i) /a/; Set none(i), m(i,k) /a.a/; none(i) = no;\n"
                "Parameter p(i) /a 1/; Scalar z / 0 /, n / 0 /;\nexecute_unload 'd.gdx', i;\n")
        cases = {
            "loop(i$d(i), z = z + 1; d(i+1) = yes;);": 4,
            "loop(i$dd(i), z = z + 1; d(i+1) = yes;);": 4,  # through an alias
            "loop(i$d(i), z = z + 1; dd(i+1)$(ord(i) < 3) = yes;);": 3,
            "loop(i$(d(i) and ord(i) < 3), z = z + 1; d(i+1) = yes;);": 2,
            "loop(i$(d(i) or z), z = z + 1; d(k) = no;);": 4,
            "loop(i$(not d(i)), z = z + 1; d(i+1) = yes;);": 2,
            "loop(i$d(i-1), z = z + 1; d(i) = yes;);": 3,
            "loop(i$d(i+n), z = z + 1; n = -1;);": 2,  # the lag changes
            "loop(i$p(i), z = z + 1; p(i+1) = 1;);": 4,
            "loop(i$(p(i) > 0), z = z + 1; p(i+1) = 2 - z;);": 2,
            "d(i) = yes; loop(i$d(i), z = z + 1; d(i+1) = no;);": 2,
            "d(i) = yes; loop(i$d(i), z = z + 1; option clear = d;);": 1,
            "d(i) = yes; loop(i$d(i), z = z + 1; option kill = d;);": 1,
            "loop(i$none(i), z = z + 1; none(k) = yes;);": 0,  # no iteration, so no change
            "option clear = d; d('b') = yes; loop(i$d(i), z = z + 1; execute_load 'd.gdx', d=i;);": 3,
            "loop(i$sameas(i,s), z = z + 1; s(i+1) = yes;);": 4,
            "loop(i$s(i), z = z + 1; s(i+1) = yes;);": 4,
            "loop(i$m(i,s), z = z + 1; s(i+1) = yes; m(k,k) = yes;);": 4,
            "loop(i$m(i,s), z = z + 1; m(k,k) = yes; s(i+1) = yes; option clear = s;);": 1,
            "loop(i$m(i,s), z = z + 1; m(k,'a') = yes; if(z = 2, option clear = s););": 2,
            "loop((i,k)$m(i,k), z = z + 1; m(i,k+1) = yes; m(i+1,'e') = yes;);": 7,
            "loop((i,k)$(d(i) and d(k)), z = z + 1; d(i+1) = yes;);": 13,
            "loop(i$d(i), z = z + 1; loop(k$d(k), d(k+1) = yes;););": 4,
            "loop(i$d(i), z = z + 1; if(z = 2, break); d(i+1) = yes;);": 2,
        }
        for text, count in cases.items():
            with self.subTest(text), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(run(head + text, base_dir=directory).params["z"].get(()), count)

    def test_loop_condition_changed_by_embedded_code(self):
        ctx = run("Set i /a,b,c/, d(i) /a/; Scalar z / 0 /;\nloop(i$d(i), z = z + 1;\nembeddedCode Python:\n"
                  "gams.set('d', ['a', 'b', 'c'])\nendEmbeddedCode d\n);", allow_exec=True)
        self.expect(ctx, z=3.0)

    def test_loop_on_solvestat(self):
        ctx = run("""
Set i / i1*i5 /;  Variables z, x;  Equations o;  x.lo = 1;  o.. z =e= x;  Model m / all /;  Scalar n / 0 /;
m.solvestat = 0;
loop(i$(m.solvestat <> 1),  Solve m using lp min z;  n = n + 1;);
""")
        self.expect(ctx, n=1.0)

    def test_loop_order_follows_labels(self):
        ctx = run("Set all / a, b, c /, i / c, a, b /;  Parameter seen(all);  Alias (all, u);  Scalar n / 0 /;\n"
                  "loop(i,  n = n + 1;  seen(u)$sameas(u,i) = n;);")
        self.assertEqual([ctx.params["seen"].values[(k,)] for k in "abc"], [1.0, 2.0, 3.0])

    def test_ord_and_lag_on_unordered_data_refused(self):
        head = "Set all / a, b, c /, i / c, a, b /;  Parameter p(i), q(i);  Scalar s / 0 /;  q(i) = 0;\n"
        for tail in ("p(i) = ord(i);", "p(i) = q(i-1);", "p(i) = q(i++1);", "loop(i, s = s + ord(i));"):
            with self.subTest(tail=tail), self.assertRaisesRegex(EvaluationError, "not ordered"):
                run(head + tail)


@unittest.skipUnless(IPOPTSolver().is_available(), "needs IPOPT")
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


@unittest.skipUnless(RUST, "the advice is only in the messages of the Rust engine")
class WhatToWriteInstead(unittest.TestCase):
    def test_messages(self):
        model = "Variables x, y, z; Equations o, e; o.. z =e= x; e.. y =e= 1;"
        for source, message in (
            ("$sysinclude mpsgeset m", "write the model as an MCP"),
            ("$sysinclude tools", "$batInclude"),
            ("sos1 Variable x;", "binary variable"),
            ("semicont Variable x;", "x =g= lo*b"),
            (model + "Model m /(o,e):(x,y)/;", "Write e.x for every pair"),
            (model + "Model m /all/; Solve m using mpec min z;", "f*x =l= 0"),
            (model + "Model m /all/; Solve m using emp min z;", "MCP"),
            (model + "x.stage = 2;", "scenarios"),
            ("option solveOpt = replace;", "yourself"),
        ):
            with self.subTest(source=source), self.assertRaises(OpenGAMSError) as caught:
                run(source)
            self.assertIn(message, str(caught.exception))
        # A program of GAMS that other systems do not have
        if os.name != "nt":
            ctx = run_gams("execute 'cholesky a b c d'; Scalar e; e = errorLevel;", allow_exec=True)
            self.assertEqual(ctx.params["e"].get(()), 127.0)
            self.assertIn("numpy.linalg", ctx.log[-1])
        # The way out for a list of equations with a list of variables
        ctx = run_gams("Variables x, y; Positive variable p; Equations e, f, g; e.. x =e= 1; f.. x + y =e= 3; g.. p =g= 5;\n"
                       "Model m / e, f, g.p /; Solve m using mcp; Scalars a, b, c; a = x.l; b = y.l; c = p.l;")
        self.assertEqual([round(ctx.params[n].get(()), 6) for n in "abc"], [1.0, 2.0, 5.0])


@unittest.skipUnless(RUST, "the Python engine finds these mistakes only when a statement runs or a model is solved")
class CompileTimeChecks(unittest.TestCase):
    """GAMS compiles the whole program first. Error 149, "Uncontrolled set entered as constant", and error 140,
    "Unknown symbol", are in the example of the option multiPass:
    https://www.gams.com/latest/docs/UG_GamsCall.html#GAMSAOmultipass"""

    HEAD = ("Set i / a, b /, j / c, d /, k(i) / a /; Alias (i,ii); Singleton Set one(i) / a /;\n"
            "Parameter p(i) / a 1, b 2 /, q(j) / c 1 /; Scalar s / 1 /;\n"
            "Variables x(i), z; Equations e(i), o;\n")

    WRONG = (
        ("e(i).. x(i) =e= p(ii);", "Uncontrolled set/index 'ii'"),
        ("e(i).. x(i) =e= p(i+1) + p(ii-1);", "'ii'"),
        ("e(i).. x(i) =e= sum(i, p(i));", "Duplicate controlling index 'i'"),
        ("e(i).. x(i) =e= nn(i);", "Undeclared symbol 'nn'"),
        ("e(i)$(ord(ii) > 1).. x(i) =e= 1;", "ord(ii)"),
        ("o.. z =e= x('a')$sameas(i,'a');", "Uncontrolled set/index 'i'"),
        ("o.. z =e= power(2);", "power() expects 2"),
        ("o.. z =e= x.zz('a');", "'.zz'"),
        ("o.. z =e= i.val;", "not currently controlled"),
        ("o.. z =e= e(i);", "without an attribute"),
        ("if(0, s = p(i));", "Uncontrolled set/index 'i'"),
        ("loop(i$0, s = q(j));", "Uncontrolled set/index 'j'"),
        ("loop(i$0, loop(i, s = 1));", "Duplicate controlling index 'i'"),
        ("while(0, p(i) = p(ii));", "Uncontrolled set/index 'ii'"),
        ("o.. z =e= 1; Model m / o /; if(0, solve m using lp minimizing s);", "Objective variable 's'"),
        ("o.. z =e= 1; Model m / o /; if(0, solve m using lp minimizing x);", "scalar variable"),
        ("Model m / o, qq /;", "lists 'qq'"),
        ("Model m / o, p /;", "lists 'p'"),
        ("Model m / o, late /; Scalar late;", "lists 'late'"),
        ("if(0, loose = 1);", "undeclared symbol 'loose'"),
        ("loop(i$0, loose(i) = 1);", "undeclared symbol 'loose'"),
        ("Binary Variable y; if(0, y.scale = 2);", "Use .prior"),
    )

    def test_mistakes_in_what_never_runs(self):
        for source, message in self.WRONG:
            for check_only in (False, True):
                with self.subTest(source=source, check_only=check_only), self.assertRaises(OpenGAMSError) as caught:
                    run_gams(self.HEAD + source, check_only=check_only)
                self.assertIn(message, str(caught.exception))
                self.assertIn("line 4", str(caught.exception))

    def test_nothing_runs_before(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(EvaluationError):
                run_gams(self.HEAD + "execute_unload 'a.gdx', p;\ne(i).. x(i) =e= p(ii);", base_dir=folder)
            self.assertEqual(os.listdir(folder), [])

    def test_valid_programs(self):
        for source in (
            "e(i).. x(i) =e= sum(k(ii), p(ii)) + p(one) + sum(i.local, p(i));",
            "e(k(i)).. x(i) =e= p(k) + sum((ii,j)$q(j), p(ii)*q(j));",
            "e(i)$p(i).. x(i) =e= ifthen(sameas(i,'a'), 1, i.ord + card(j));",
            "o.. z =e= sign(z) + floor(z);",  # refused at a solve, not before
            "Set u, w(*,*); loop(i$0, u(i) = yes; w(i,'z') = yes); o.. z =e= sum(u, 1) + sum(w(i,ii), 1);",
            "Model m / o /; o.. z =e= 1; loop(j$0, solve m using lp minimizing z; s = m.modelStat; abort$(m.numEqu > 7) 'x');",
            "Model m / all, late /; Equation late; late.. z =e= 1;",
            "Model m \"SAM\" / o /; o.. z =e= 1; s = card(m.ts); if(s <> 3, abort 'ts');",
            "if(0, s = betaReg(0.5,2,2) + gdow(1) + gammaReg(1,2) + heapFree + heapLimit);",
            "Model m; File f; if(0, m.optCr = 0; f.nd = 2; execError = 0; execSeed = 1);",
        ):
            with self.subTest(source=source):
                run_gams(self.HEAD + source)


@unittest.skipUnless(RUST, "the Python engine refuses these names")
class SolverNames(unittest.TestCase):
    """The table of solvers and model types in https://www.gams.com/latest/docs/S_MAIN.html"""

    MODEL = ("Positive variable x; Variable z; Equations o, c, f; o.. z =e= x; c.. x =g= 1; f.. x =e= 1;\n"
             "Models m / o, c /, q / f /;")

    def test_names_of_the_manual(self):
        for kind, names in {"lp": "conopt conopt3 minos snopt knitro ipopt ipopth baron lindo quadminos cplex", "mip": "baron lindo odhcplex",
                            "nlp": "ipopth baron antigone lindo lindoglobal scip mosek xpress gurobi", "qcp": "ipopth baron",
                            "dnlp": "ipopth baron", "cns": "baron antigone path"}.items():
            solve = "solve q using cns;" if kind == "cns" else f"solve m using {kind} min z;"
            for name in names.split():
                with self.subTest(kind=kind, name=name):
                    result = run_gams(f"option {kind} = {name}; {self.MODEL} {solve}").solves[0].result
                    self.assertAlmostEqual(result.primal[0] if isinstance(result.primal, list) else 1.0, 1.0, places=6)
                    self.assertIn(int(result.model_status), (1, 2, 16))
                    self.assertIn(f"'{name}'", result.message)

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_last_choice_counts(self):
        """The option "solver" and "default" of https://www.gams.com/latest/docs/UG_GamsCall.html: the program counts more than the call."""
        loss = self.MODEL.replace("z =e= x;", "z =e= sqr(x);")
        for args, option, kind, said in (
            ({"solver": "baron"}, "", "nlp", "baron"),
            ({"solver": "conopt"}, "", "lp", "conopt"),
            ({"solver": "cbc"}, "", "nlp", None),
            ({"lp": "cplex", "solver": "soplex"}, "", "lp", "cplex"),
            ({"lp": "cplex", "solver": "soplex"}, "", "rmip", "soplex"),
            ({"lp": "cplex"}, "option solver = cbc;", "lp", "cbc"),
            ({"lp": "cplex"}, "option lp = cbc; option lp = default;", "lp", "cplex"),
            ({"solver": "gurobi"}, "option solver = cbc; option solver = default;", "lp", "gurobi"),
            ({}, "option lp = cbc; option lp = default;", "lp", None),
            ({}, "option lp = conopt, solver = soplex;", "lp", "soplex"),
            ({}, "option solver = conopt, solver = cbc;", "mip", "cbc"),
            ({}, "option solver = conopt, solver = cbc;", "nlp", "conopt"),
        ):
            with self.subTest(args=args, option=option, kind=kind):
                model = loss if kind == "nlp" else self.MODEL
                message = run_gams(f"{option} {model} solve m using {kind} min z;", gams_args=args).solves[0].result.message
                self.assertRegex(message, f"'{said}'") if said else self.assertNotIn("Requested solver", message)

    def test_misspelled_names(self):
        for kind, name in (("lp", "conoptt"), ("nlp", "cplex"), ("mip", "conopt")):
            with self.subTest(kind=kind, name=name), self.assertRaisesRegex(OpenGAMSError, "Unknown solver"):
                run_gams(f"option {kind} = {name}; {self.MODEL} solve m using {kind} min z;")


class MissingSemicolons(unittest.TestCase):
    """GAMS ends a statement at the next declaration; nothing may get lost where the ";" is missing."""

    def test_load_after_unterminated_declarations(self):
        with tempfile.TemporaryDirectory() as folder:
            gdx = os.path.join(folder, "input.gdx")
            load = f"\n$gdxin '{gdx}'\n$load x\n$gdxin\nscalar total; total = sum(k, x(k));"
            run_gams(f"set k /c/; parameter x(k) /c 42/; execute_unload '{gdx}', x;")
            for text in (
                "sets i /a/, j /b/, k /c/;\nalias(i,ii)\nalias(j,jj)\nalias(k,kk);\nparameter x(k);",
                "sets i /a/, j /b/, k /c/;\nalias(i,ii)\nalias(j,jj)\nalias(k,kk)\nparameter x(kk);",
                "set j /b/\nset k /c/\nalias (j,jj), (k,kk)\nset sub(kk) a subset\nparameter x(k)\nalias(j,j2)",
                "set j /b/\nset k /c/\nalias(j,jj)\nacronym yes1\nalias(k,kk)\nfile f\nparameter x(kk)\nmodel m /all/",
            ):
                with self.subTest(text):
                    ctx = run_gams(text + load)
                    self.assertEqual(ctx.params["x"].values, {("c",): 42})
                    self.assertEqual(ctx.params["total"].values, {(): 42})

    def test_statement_after_a_table(self):
        """The semicolon "can be omitted if a new GAMS keyword follows", and "GAMS keywords may be used as labels if they
        are quoted": https://www.gams.com/latest/docs/UG_GAMSPrograms.html"""
        head = "Set i / a, b /; Scalar z / 0 /; Parameter p(i); Variable v; Equation e; e.. v =e= 1; Model m / e /;\n"
        tables = ("Table t(i,*)\n   u  v\na  1  2", "Table t(i,*)\n   u  v", "Table t(i,*)", "Table t(i,*)\n   u  v\na  1  2\nb\n")
        statements = [f"{word}@{left}{body}{right}" for left, right in ("()", "[]", "{}") for word, body in (
            ("loop", "i, z=z+1"), ("if", "z=0, z=5"), ("while", "z<3,\n z=z+1"), ("for", "z=1 to 3, z=z"),
            ("repeat", "z=z+1; until z>3"))]
        statements += ["display@z", "display@'x'", "abort@$(z=0) 'x'", "option@limrow = 7", "solve@m using lp min v",
                       "scalar@q / 7 /", "scalars@q", "parameter@q(i)", "alias@(i,q)", "set@q / c /", "variable@q(i)",
                       "z@= 5", "p@(i) = 5", "v.l@= 5"]

        def state(source):
            try:
                ctx = run_gams(source)
            except OpenGAMSError as exc:
                return exc
            return ({n: p.values for n, p in ctx.params.items()}, {n: len(x.elements) for n, x in ctx.sets.items()},
                    list(ctx.vars), dict(ctx.aliases), len(ctx.solves), len(ctx.displays))

        ran = 0
        for table in tables:
            for statement in statements:
                for gap in (" ", "\n", "\n* a comment\n"):
                    text = statement.replace("@", gap)
                    with self.subTest(table=table, statement=text):
                        want, got = (state(f"{head}{table}{end}\n{text};\nz = z + 100;") for end in (";", ""))
                        if not isinstance(got, OpenGAMSError):
                            self.assertEqual(got, want)
                            ran += 1
                        elif not isinstance(want, OpenGAMSError):  # refused, with the line
                            self.assertGreaterEqual(got.line, 3)
        self.assertGreater(ran, 240)

    def test_keywords_as_labels_of_a_table(self):
        ctx = run_gams("Table t(*,*)\n        free  positive  file\nset        1         2\nloop                      3\n"
                       "'if';\nTable u(*,*)\n   'loop'\n'display'  5\n   ;\nScalar n; n = card(t);")
        self.assertEqual(ctx.params["n"].values[()], 3.0)
        self.assertEqual(ctx.params["t"].values[("loop", "file")], 3.0)
        with self.assertRaises(ParseError) as caught:
            run_gams("Table t(*,*)\n    u  v\na   1  2\nset\nb   3  4;")
        self.assertEqual(caught.exception.line, 4)
        self.assertIn("Quote it", caught.exception.message)

    def test_symbols_after_a_table_are_known_to_load(self):
        # The scan at compile time must end the table at the same place as the parser
        with tempfile.TemporaryDirectory() as folder:
            run_gams("Set k / d /; Parameter x(k) / d 42 /; execute_unload 'e.gdx', x;", base_dir=folder)
            for table in ("Table t(*,*)\n   u\na  1\n", "Table t(*,*)\n"):
                for text in ("Set k / d /", "Set\n k / d /", "loop{i, z = 1}; Set k / d /", "display\nz; Set k / d /"):
                    with self.subTest(table=table, text=text):
                        ctx = run_gams(f"Set i / a /; Scalar z / 0 /;\n{table}{text}; Parameter x(k);\n$gdxin e.gdx\n$load x\n",
                                       base_dir=folder)
                        self.assertEqual(ctx.params["x"].values, {("d",): 42.0})

    def test_execute_tool_after_data(self):
        for data in ("scalar p /1/", "parameter p 'text'", "set p /a/", "table p(*,*)\n    a\nb   1"):
            for word, text in (("executeTool", "csvread"), ("executeTool.checkErrorLevel", "csvread"),
                               ("execute.checkErrorLevel", "nothing"), ("execute_unloaddi", "(?i)execute_unloaddi|expected")):
                with self.subTest(data=data, word=word):
                    with self.assertRaisesRegex(OpenGAMSError, text if "Error" not in word or "Tool" in word else "(?i)exec") as caught:
                        run_gams(f"{data}\n{word} 'csvread x'{', p' if 'unload' in word else ''};")
                    self.assertNotIn("numeric", str(caught.exception))
        # With data the word is a name, as before
        self.assertEqual(run_gams("scalar p /1/\nexecuteTool 'quantity' /7/; scalar q; q = executeTool;").params["q"].get(()), 7)

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_a_tool_that_works_after_a_table(self):
        head = "set s /i/; parameter b(s,s); b(s,s) = 0; table a(s,s)\n    i\ni   5"
        for word in ("executeTool", "executeTool.checkErrorLevel"):
            for end in ("", ";"):
                with self.subTest(word=word, end=end):
                    ctx = run_gams(f"{head}{end}\n{word} 'linalg.invert s a b';")
                    self.assertAlmostEqual(ctx.params["b"].values[("i", "i")], 0.2)

    def test_a_program_that_ends_after_the_keyword(self):
        for word in ("if", "loop", "abort", "set", "scalar", "putclose", "execute", "function",
                     "executeTool", "executeTool.", "execute_unloaddi", "execute_unloadidx"):
            for end in ("", "\n", " ", "\n\n"):
                for table in ("table m(*,*)\n    a\na   1\n", "table m(*,*)\n    a\n", "table m(*,*)\n"):
                    with self.subTest(word=word, end=end, table=table), self.assertRaises(OpenGAMSError) as caught:
                        run_gams(table + word + end)
                    self.assertNotIn("panic", str(caught.exception))
                for data in ("", "scalar p /1/\n", "variable x\n"):
                    with self.subTest(word=word, end=end, data=data):
                        try:
                            run_gams(data + word + end)
                        except OpenGAMSError as error:  # after data, a word such as function is one more name
                            self.assertNotIn("unexpectedly", str(error))


class CommandLineOptions(unittest.TestCase):
    """Options of the GAMS call, by the User's Guide ("The GAMS Call"): the option statement takes precedence."""

    PROGRAM = (
        "variable z; equation e; e.. z =l= 3; model m /all/; {}solve m using lp max z;"
        "scalars cr, lim, u; cr = m.optcr; lim = m.iterlim; u = uniform(0, 1);")

    def values(self, args, option=""):
        with self.assertLogs("opengams") as said:
            logging.getLogger("opengams").warning("start")
            ctx = run_gams(self.PROGRAM.format(option), gams_args=args)
        return [ctx.params[name].get(()) for name in ("cr", "lim", "u")], "\n".join(
            text for text in (r.getMessage() for r in said.records) if "GAMS option" in text)

    def test_take_effect_or_say_so(self):
        (cr, lim, u), log = self.values({"optCR": "0.25", "-iterlim": "77", "seed": "5", "--optca": "3"})
        if RUST:
            self.assertEqual((cr, lim, log), (0.25, 77, ""))
            self.assertEqual(u, run_gams("option seed = 5; scalar u; u = uniform(0, 1);").params["u"].get(()))
            self.assertEqual(self.values({"optcr": "0.25"}, "option optcr = 0.5; ")[0][0], 0.5)
            with self.assertRaisesRegex(OpenGAMSError, "Unknown solver 'nosuch'"):
                self.values({"lp": "nosuch"})
            with self.assertRaisesRegex(OpenGAMSError, "'optcr' requires a finite numeric value"):
                self.values({"optcr": "x"})
        else:
            self.assertIn("optcr=0.25 has no effect with the Python engine; write option optcr = 0.25;", log)

    def test_dollar_options_of_the_call(self):
        """checkErrorLevel, strictSingleton and ECImplicitLoad also set the dollar control option for the start."""
        single = "set i /a,b/; singleton set t(i) /b,a/;"
        embedded = "set s(*);\n$onEmbeddedCode Python:\ngams.set('s',['fresh','new'])\n$offEmbeddedCode\nscalar n; n=card(s);"
        if not RUST:
            for key, word in (("checkErrorLevel", "$onCheckErrorLevel"), ("strictSingleton", "$onStrictSingleton")):
                with self.assertLogs("opengams") as said:
                    run_gams("scalar x;", gams_args={key: "1"})
                self.assertIn(word, "\n".join(said.output))
            return
        with self.assertRaisesRegex(OpenGAMSError, "(?i)singleton"):
            run_gams(single)
        self.assertEqual(len(run_gams(single, gams_args={"strictSingleton": "0"}).sets["t"].elements), 1)
        with self.assertRaisesRegex(OpenGAMSError, "ECImplicitLoad"):
            run_gams(embedded, gams_args={"ECImplicitLoad": "off"}, allow_exec=True)
        with self.assertRaisesRegex(OpenGAMSError, "return code 1"):
            run_gams("$call false\nscalar used /1/;", gams_args={"-checkErrorLevel": "1"}, allow_exec=True)
        self.assertIn("used", run_gams("$call false\nscalar used /1/;", allow_exec=True).params)

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_an_unsupported_choice_counts_only_for_a_solve(self):
        model = "integer variable x; variable z; equation e; e.. z =e= x; {} model m /all/; solve m using mip min z;"
        for args, text, refused in (
            ({"intVarUp": "1"}, "", True), ({"intVarUp": "1"}, "x.up = 5;", False), ({"intVarUp": "1"}, "option intVarUp = 0;", False),
            ({"solveOpt": "replace"}, "", True), ({"solveOpt": "replace"}, "option solveOpt = merge;", False),
        ):
            with self.subTest(args=args, text=text):
                if refused:
                    with self.assertRaisesRegex(OpenGAMSError, f"(?i)Option {next(iter(args))} = .* is not supported"):
                        run_gams(model.format(text), gams_args=args)
                else:
                    run_gams(model.format(text), gams_args=args)

    def test_the_last_of_two_counts(self):
        """"If an option is specified repeatedly, the last specification sets the option", by whichever name."""
        def shown(name, *pairs):
            options = _parse_gams_args([f"{key}={value}" for key, value in pairs])
            return run_gams(f"scalar r; r = %gams.{name}%;", gams_args=options).params["r"].get(())

        for name, one, two in (("user1", "user1", "u1"), ("pw", "pw", "pageWidth"), ("pageWidth", "-pw", "pw")):
            for first, second in ((one, two), (two, one)):
                with self.subTest(name=name, first=first):
                    self.assertEqual(shown(name, (first, 77), (second, 99)), 99)
        self.assertEqual(shown("user1", ("user1", 7), ("u1", 12), ("user1", 9)), 9)
        double = _parse_gams_args(["--N=5", "--n=6"])
        self.assertEqual(run_gams("scalar r / %n% /;", gams_args=double).params["r"].get(()), 6)
        if RUST:
            for args in (["optcr=0.9", "-optcr=0.02"], ["-optcr=0.9", "optcr=0.02"]):
                with self.subTest(args=args):
                    self.assertEqual(self.values(_parse_gams_args(args))[0][0], 0.02)
            loop = "scalar n /0/; while(n < 5, n = n + 1);"
            self.assertEqual(run_gams(loop, gams_args=_parse_gams_args(["forlim=2", "-forlim=6"])).params["n"].get(()), 5)
            with self.assertRaisesRegex(OpenGAMSError, "(?i)forlim"):
                run_gams(loop, gams_args=_parse_gams_args(["-forlim=6", "forlim=2"]))

    def test_the_folder_of_the_call(self):
        """curDir (CDir) is the folder of the run; workDir (WDir) the one "where GAMS creates and reads files from by
        default", which is curDir if it is not given. So another scenario is never read without a message."""
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)
            for folder, demand in ((".", 1), ("base", 7), ("tax", 12), ("base/tax", 3)):
                os.makedirs(os.path.join(root, folder), exist_ok=True)
                with open(os.path.join(root, folder, "demand.inc"), "w") as handle:
                    handle.write(f"scalar demand /{demand}/;")
            with open(os.path.join(root, "m.gms"), "w") as handle:
                handle.write("$include demand.inc\ndisplay demand;")
            base, tax = os.path.join(root, "base"), os.path.join(root, "tax")

            def demand(*options, extra=()):
                args = build_parser().parse_args(["run", os.path.join(root, "m.gms"), *extra, *(f"--gams-arg={o}" for o in options)])
                options = _source_options(args, Path(args.file))
                return Runtime(**options).run_source("$include demand.inc").params["demand"].get(())

            self.assertEqual(demand(), 1)
            for name in ("curDir", "-curDir", "cDir", "-CDIR", "workDir", "wDir", "-wdir"):
                with self.subTest(name=name):
                    self.assertEqual(demand(f"{name}={tax}"), 12)
            for one, two in (("curDir", "-curDir"), ("-curDir", "curDir"), ("curDir", "cDir"), ("wDir", "workDir")):
                with self.subTest(one=one, two=two):
                    self.assertEqual(demand(f"{one}={base}", f"{two}={tax}"), 12)
            self.assertEqual(demand(f"curDir={base}", "workDir=tax"), 3)
            self.assertEqual(demand(f"workDir={tax}", f"curDir={base}"), 12)
            self.assertEqual(demand(f"--curDir={tax}"), 1)
            with self.assertLogs("opengams", "WARNING") as said:
                self.assertEqual(demand(f"workDir={tax}", extra=("--allow-exec",)), 12)
            self.assertIn("GAMS runs them in curDir", "\n".join(said.output))
            # In the Python interface base_dir names the folder
            for name in ("curdir", "-wDir"):
                with self.subTest(name=name), self.assertLogs("opengams", "WARNING") as said:
                    ctx = run_gams("$include demand.inc", base_dir=base, gams_args={name: tax})
                    self.assertEqual(ctx.params["demand"].get(()), 7)
                    self.assertIn(f"{name}={tax} does not change where files are read", said.output[0])
            with self.assertNoLogs("opengams", "WARNING"):
                for folder in (base, "."):
                    run_gams("$include demand.inc", base_dir=base, gams_args={"curdir": folder})
            with self.assertLogs("opengams", "WARNING") as said:  # one option does not hide the other
                run_gams("$include demand.inc", base_dir=base, gams_args={"cdir": tax, "workdir": "."})
            self.assertIn(f"cdir={tax} does not change", said.output[0])
            # A relative folder starts from base_dir, as %gams.wdir% does
            with contextlib.chdir(root) if hasattr(contextlib, "chdir") else contextlib.nullcontext():
                with self.assertLogs("opengams", "WARNING"):
                    run_gams("$include demand.inc", base_dir=base, gams_args={"wdir": "base"})

    def test_without_effect(self):
        self.assertIn("gdx=all.gdx has no effect in OpenGAMS; use --ogdx all.gdx", self.values({"gdx": "all.gdx"})[1])
        self.assertEqual(self.values({"lo": "3", "user1": "x", "pageWidth": "100"})[1], "")

    def test_save_and_restart(self):
        for name in ("s", "save", "r", "restart"):
            with self.subTest(name), self.assertRaisesRegex(NotSupportedError, "Save and restart.*execute_unload"):
                self.values({name: "base"})


class LevelsOfFixedVariables(unittest.TestCase):
    """User's Guide, Variables: "A solve statement will project the activity level within the active bounds." """

    def levels(self, source, *names):
        ctx = run_gams(source)
        return [ctx.vars[name].level.get((), 0.0) for name in names]

    def test_fixed_variables_in_every_model_type(self):
        types = "cns mcp".split() + [f"{t} min z" for t in "lp mip rmip qcp miqcp rmiqcp nlp dnlp minlp rminlp".split()]
        for kind in types:
            for hold in (0, 1):
                with self.subTest(kind, holdfixed=hold):
                    x, y = self.levels(
                        "variables x, y, z; equations balance, cost; balance.. y =e= x; cost.. z =e= y;"
                        f"model m /{'all' if 'z' in kind else 'balance'}/; m.holdfixed = {hold};"
                        f"x.fx = 42; x.l = 10; solve m using {kind};", "x", "y")
                    self.assertEqual(x, 42)
                    self.assertAlmostEqual(y, 42, delta=1e-9)  # y is free: its level is that of the solver

    def test_the_next_scenario_reads_the_fixed_value(self):
        ctx = run_gams(
            "set t /1*3/; variables x, y; equation e; e.. y =e= x; model m /all/; m.holdfixed = 1; parameter p(t);"
            "loop(t, x.fx = ord(t); x.l = 10; solve m using cns; p(t) = x.l);")
        self.assertEqual(ctx.params["p"].values, {("1",): 1, ("2",): 2, ("3",): 3})

    def test_marginals_stay_and_other_variables_are_not_touched(self):
        ctx = run_gams(
            "set i /1, 2/; variables x(i), y, other; equation e; e.. y =e= x('1'); model m /all/; m.holdfixed = 1;"
            "x.fx(i) = 42; x.l(i) = 10; x.m(i) = 5; other.fx = 3; other.l = 1; solve m using cns;")
        self.assertEqual(dict(ctx.vars["x"].level.items()), {("1",): 42, ("2",): 10})
        self.assertEqual(ctx.vars["x"].marginal[("1",)], 5)
        self.assertEqual(ctx.vars["other"].level[()], 1)

    def test_without_a_solution(self):
        for hold in (0, 1):
            with self.subTest(holdfixed=hold):
                self.assertEqual(self.levels(
                    "variables x, w, y; equations e, g; e.. y =e= x + w; g.. w =g= 9; model m /all/;"
                    f"w.lo = 1; w.up = 2; x.fx = 4; x.l = 10; m.holdfixed = {hold}; solve m using lp min y;",
                    "x", "w"), [4, 1])

    def test_a_matched_variable_that_occurs_nowhere(self):
        for hold in (0, 1):
            with self.subTest(holdfixed=hold):
                self.assertEqual(self.levels(
                    "variables x, y; equations e, f; e.. x =g= 3; f.. x =e= 5; y.fx = 4; y.l = 10;"
                    f"model m /e.y, f.x/; m.holdfixed = {hold}; solve m using mcp;", "x", "y"), [5, 4])

    def test_savepoint_and_gdx(self):
        with tempfile.TemporaryDirectory() as folder:
            run_gams(
                "variables x, y; equation e; e.. y =e= x; model m /all/; m.holdfixed = 1; m.savepoint = 1;"
                "x.fx = 42; x.l = 10; solve m using cns; execute_unload 'all.gdx', x;", base_dir=folder)
            for load in ("execute_loadpoint 'm_p.gdx';", "execute_load 'all.gdx', x;"):
                with self.subTest(load):
                    ctx = run_gams("variables x, y; equation e; e.. y =e= x; " + load, base_dir=folder)
                    self.assertEqual(ctx.vars["x"].level[()], 42)

    def test_other_levels_are_those_of_the_solver(self):
        """The Rust engine has the same test in results/bounds.rs."""
        def variable(col, lower, upper):
            return VariableIR(col, "x", (str(col),), lower=lower, upper=upper)

        problem = mock.Mock(variables=[variable(0, 1.0, 2.0), variable(1, 3.0, 3.0), variable(2, 5e-6, 1.0)])
        result = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL, primal=[1 - 1e-9, 3 + 1e-9, 5e-6 - 1e-12])
        self.assertEqual(_at_fixed_values(problem, result).primal, [1 - 1e-9, 3.0, 5e-6 - 1e-12])

    @unittest.skipUnless(RUST or IPOPTSolver().is_available(), "needs IPOPT")
    def test_the_equations_hold_at_the_levels(self):
        """Balancing with weights 1/a: small cells end at a small lower bound, where the objective is steep."""
        ctx = run_gams(
            "option qcp = ipopt; set i /1*60/; parameter a(i); a(i) = 10**(-mod(ord(i),6)); variables x(i), z; equations o, b;"
            "x.lo(i) = 5e-6; x.l(i) = a(i); o.. z =e= sum(i, sqr(x(i) - a(i))/sqr(a(i)));"
            "b.. sum(i, x(i)) =e= 0.7*sum(i, a(i)); model m /all/; solve m using qcp min z;"
            "scalar gap; gap = abs(z.l - sum(i, sqr(x.l(i) - a(i))/sqr(a(i))));")
        self.assertLess(ctx.params["gap"].get(()), 1e-9)

    def test_background_solve(self):
        self.assertEqual(self.levels(
            "variables x, y; equation e; e.. y =e= x; model m /all/; m.holdfixed = 1; option holdfixedasync = 1;"
            "x.fx = 42; m.solvelink = 3; solve m using lp min y; x.l = 10; abort$readycollect(m.handle) 'not ready';"
            "execute_loadhandle m;", "x", "y"), [42, 42])


if __name__ == "__main__":
    unittest.main()
