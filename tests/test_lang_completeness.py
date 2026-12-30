"""Tests for preprocessor/control completeness (#48) and language data/option features (#49)."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from opengams.cli import main as cli_main
from opengams.errors import EvaluationError, LexError, OpenGAMSError, ParseError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.model import EPS, GdxSymbol, is_eps
from opengams.lang.runtime import GAMSRuntime


class LangCompletenessCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_gams(self, source: str, **kwargs):
        kwargs.setdefault("base_dir", str(self.dir))
        rt = GAMSRuntime(**kwargs)
        return rt.run_source(source)


# ---------------------------------------------------------------------------
# Issue #48: $onPut / $onPutS / $onPutV / $offPut
# ---------------------------------------------------------------------------


class OnPutTests(LangCompletenessCase):
    def test_onput_onputs_onputv_variants(self) -> None:
        src = """
$set name World
File f / 'out.txt' /;
put f;
$onPut
raw %name%
line two
$offPut
$onPutS
hello %name%!
release=%system.gamsrelease%
$offPut
$onPutV
verbatim %name%
$offPut
putclose f;
"""
        self.run_gams(src)
        lines = (self.dir / "out.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines,
            [
                "raw %name%",
                "line two",
                "hello World!",
                "release=55.2",
                "verbatim %name%",
            ],
        )

    def test_onput_tags_blank_lines_and_control_flow(self) -> None:
        src = """
Set i / 1*2 /;
File f / 'flow.txt' /;
put f;
$onPut.outer
first
$offPut

last
$offPut.outer
loop(i,
$onPut
in-loop
$offPut
);
$ifThen 0 == 1
$onPut
$endif
$offPut
$endIf
putclose f;
"""
        self.run_gams(src)
        content = (self.dir / "flow.txt").read_text(encoding="utf-8")
        self.assertEqual(content, "first\n$offPut\n\nlast\nin-loop\nin-loop\n")

    def test_onput_errors(self) -> None:
        with self.assertRaisesRegex(EvaluationError, "no current put file"):
            self.run_gams("$onPut\nhello\n$offPut\n")
        with self.assertRaisesRegex(LexError, "without matching \\$offput"):
            self.run_gams("File f / 'a.txt' /; put f;\n$onPut\nhello\n")
        with self.assertRaisesRegex(LexError, "without matching \\$onput"):
            self.run_gams("$offPut\n")

    def test_onput_studio_disabled_and_sandbox(self) -> None:
        for directive in ("$onPut", "$onPutS", "$onPutV"):
            with self.subTest(directive=directive):
                with self.assertRaisesRegex(LexError, "disabled in restricted/Studio mode"):
                    self.run_gams(
                        f"File f / 'a.txt' /; put f;\n{directive}\nhello\n$offPut\nputclose f;\n",
                        allow_file_io=False,
                    )
        # Path traversal outside working/scratch directory is rejected by the put sandbox
        with self.assertRaisesRegex(EvaluationError, "outside the working and scratch directories"):
            self.run_gams(
                "File f / '../../escape.txt' /; put f;\n$onPut\nsecret\n$offPut\nputclose f;\n",
                allow_file_io=True,
                allow_exec=False,
            )
        # Symlink escape outside working directory is also blocked
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "stolen.txt"
            link = self.dir / "link.txt"
            os.symlink(target, link)
            with self.assertRaisesRegex(EvaluationError, "outside the working and scratch directories"):
                self.run_gams(
                    "File f / 'link.txt' /; put f;\n$onPut\nsecret\n$offPut\nputclose f;\n",
                    allow_file_io=True,
                    allow_exec=False,
                )
            self.assertFalse(target.exists())

    def test_onput_to_log_file(self) -> None:
        ctx = self.run_gams(
            "$set msg ok\nFile logf / '' /;\nput logf;\n$onPutS\nlog=%msg%\n$offPut\nputclose logf;\n"
        )
        self.assertIn("log=ok", ctx.log)

    def test_onput_immediately_after_put_without_semicolon(self) -> None:
        src = """
File f / 'nosemi.txt' /;
put f
$onPut
hello without semi
$offPut
putclose f;
"""
        self.run_gams(src)
        self.assertEqual((self.dir / "nosemi.txt").read_text(encoding="utf-8"), "hello without semi\n")


# ---------------------------------------------------------------------------
# Issue #48: $onEnd / $offEnd
# ---------------------------------------------------------------------------


class OnEndTests(LangCompletenessCase):
    def test_if_elseif_else_endif(self) -> None:
        src = """
$onEnd
Set i / 1*4 /;
Parameter res(i);
Scalar x;
loop i do
    x = ord(i);
    if x = 1 then
        res(i) = 10;
    elseif (x = 2) then
        res(i) = 20;
    elseif x = 3 then
        res(i) = 30;
    else
        res(i) = 40;
    endif;
endloop;
$offEnd
"""
        ctx = self.run_gams(src)
        self.assertEqual(
            ctx.params["res"].values,
            {("1",): 10.0, ("2",): 20.0, ("3",): 30.0, ("4",): 40.0},
        )

    def test_loop_while_for_nested_and_mixed(self) -> None:
        src = """
$onEnd
Set i / a, b /, j / 1, 2 /;
Parameter p(i,j);
Scalar s / 0 /, k / 0 /, w / 0 /, c / 0 /;

loop (i,j)$((ord(i) + ord(j)) <= 3) do
    p(i,j) = ord(i) * 10 + ord(j);
endloop;

loop ((i,j)$(ord(i) = 1)) do
    s = s + p(i,j);
endloop;

for k = 1 to 5 by 2 do
    w = w + k;
endfor;

for (k = 6 downto 2 by 2) do
    c = c + k;
endfor;

Scalar n / 0 /, acc / 0 /;
while n < 4 do
    n = n + 1;
    if n = 3 then
        continue;
    endif;
    acc = acc + n;
endwhile;

* Standard loop(<domain>, ...); also works when $onEnd is active
Scalar std / 0 /;
loop(i, std = std + 1;);
$offEnd
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["p"].values, {("a", "1"): 11.0, ("a", "2"): 12.0, ("b", "1"): 21.0})
        self.assertEqual(ctx.params["s"].get(()), 23.0)
        self.assertEqual(ctx.params["w"].get(()), 9.0)  # 1 + 3 + 5
        self.assertEqual(ctx.params["c"].get(()), 12.0)  # 6 + 4 + 2
        self.assertEqual(ctx.params["acc"].get(()), 7.0)  # 1 + 2 + 4
        self.assertEqual(ctx.params["std"].get(()), 2.0)

    def test_onend_nested_tuple_loop_domains(self) -> None:
        src = """
$onEnd
Set i / a, b /, j / 1, 2 /, k / x, y /;
Scalar n1 / 0 /, n2 / 0 /, n3 / 0 /;
loop ((i, j), k) do
    n1 = n1 + 1;
endloop;
loop ((i, j)$(ord(i) = 1), k)$(ord(k) = 2) do
    n2 = n2 + 1;
endloop;
loop (k, (i, j)) do
    n3 = n3 + 1;
endloop;
$offEnd
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["n1"].get(()), 8.0)
        self.assertEqual(ctx.params["n2"].get(()), 2.0)
        self.assertEqual(ctx.params["n3"].get(()), 8.0)

    def test_onend_offend_toggling_and_symbol_names(self) -> None:
        src = """
$onEnd
Scalar x / 0 /;
if 1 then
    x = 5;
endif;
$offEnd
Scalar endif / 7 /, endloop / 8 /, do / 9 /;
Scalar total;
total = x + endif + endloop + do;
$onEnd
if total = 29 then
    x = 100;
endif;
$offEnd
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["total"].get(()), 29.0)
        self.assertEqual(ctx.params["x"].get(()), 100.0)

        # $onEnd inside an $include file is scoped unless $onGlobal is set
        (self.dir / "inc_end.gms").write_text("$onEnd\nif 1 then\n  x = 42;\nendif;\n", encoding="utf-8")
        ctx_inc = self.run_gams("Scalar x / 0 /;\n$include inc_end.gms\nScalar endif / 3 /;\nx = x + endif;\n")
        self.assertEqual(ctx_inc.params["x"].get(()), 45.0)

    def test_onend_syntax_errors(self) -> None:
        cases = [
            ("$onEnd\nScalar x;\nif 1 then\n  x = 1;\nendloop;\n", "Mismatched 'endloop'"),
            ("$onEnd\nSet i / a /; Scalar x;\nloop i do\n  x = 1;\nendif;\n", "Mismatched 'endif'"),
            ("$onEnd\nScalar x;\nwhile x < 1 do\n  x = 1;\nendfor;\n", "Mismatched 'endfor'"),
            ("$onEnd\nScalar x;\nfor x = 1 to 2 do\n  x = x;\nendwhile;\n", "Mismatched 'endwhile'"),
            ("$onEnd\nScalar x;\nif 1 then\n  x = 1;\n", "Unclosed 'if'"),
            ("$onEnd\nSet i / a /; Scalar x;\nloop i do\n  x = 1;\n", "Unclosed 'loop'"),
            ("$onEnd\nendif;\n", "Unexpected 'endif'"),
            ("Scalar x;\nif 1 then\n  x = 1;\nendif;\n", "expected"),
        ]
        for src, pattern in cases:
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ParseError, pattern):
                    self.run_gams(src)


# ---------------------------------------------------------------------------
# Issue #48: abort.noError (and $abort.noError)
# ---------------------------------------------------------------------------


class AbortNoErrorTests(LangCompletenessCase):
    def test_abort_noerror_clean_termination_and_displays(self) -> None:
        src = """
Set i / a, b /;
Parameter p(i) / a 3, b 7 /;
Scalar reached / 0 /;
reached = 1;
abort.noError 'stopping early', p, reached;
reached = 99;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["reached"].get(()), 1.0)
        self.assertEqual(ctx.params["p"].values, {("a",): 3.0, ("b",): 7.0})
        self.assertTrue(any(d.data == "stopping early" for d in ctx.displays))
        self.assertTrue(any(d.label == "p" for d in ctx.displays))
        self.assertTrue(any("stopping early" in line for line in ctx.log))

    def test_abort_noerror_conditional_bare_and_nested_closes_put(self) -> None:
        src = """
File f / 'early.txt' /;
put f 'before' /;
Scalar a / 0 /, b / 0 /;
abort.noError$(a > 0) 'should not fire';
a = 2;
loop(i$(0), a = 99;);
if(a = 2,
    b = 5;
    abort.noError;
);
b = 99;
"""
        # Add dummy set i for loop
        ctx = self.run_gams("Set i / 1 /;\n" + src)
        self.assertEqual(ctx.params["a"].get(()), 2.0)
        self.assertEqual(ctx.params["b"].get(()), 5.0)
        self.assertEqual((self.dir / "early.txt").read_text(encoding="utf-8"), "before\n")

    def test_abort_noerror_cli_exit_zero(self) -> None:
        gms = self.dir / "early_exit.gms"
        gms.write_text("Scalar x / 42 /;\nabort.noError 'done', x;\nx = 0;\n", encoding="utf-8")
        lst = self.dir / "early_exit.lst"
        rc = cli_main(["run", str(gms), "--lst", str(lst)])
        self.assertEqual(rc, 0)
        self.assertIn("done", lst.read_text(encoding="utf-8"))

    def test_listing_before_runtime_error(self):
        gms, lst = self.dir / "stop.gms", self.dir / "stop.lst"
        for stop, message in (("abort 'stop here';", "stop here"), ("scalar a; a=1/0;", "Division by zero")):
            gms.write_text("variable z; equation e; e.. z=e=3; model m/all/; solve m using lp min z; "
                           f"display z.l; {stop}", encoding="utf-8")
            for flags in ([], ["--quiet"], ["--json"]):
                with self.subTest(stop=stop, flags=flags):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = cli_main(["run", str(gms), "--lst", str(lst), *flags])
                    self.assertEqual(code, 2)
                    self.assertIn(message, err.getvalue())
                    prefix, diagnostic = lst.read_text(encoding="utf-8").split("**** EvaluationError")
                    self.assertIn("SOLVER STATUS", prefix)
                    self.assertIn("E x e c u t i o n", prefix)
                    self.assertIn("3.000", prefix)
                    self.assertIn(message, diagnostic)
                    self.assertEqual(out.getvalue(), "" if flags else prefix)

    def test_abort_noerror_preserves_solve_results(self) -> None:
        ctx = self.run_gams(
            """
Positive Variable x;
Variable z;
Equation obj, lim;
obj.. z =e= 2 * x;
lim.. x =g= 3;
Model m / all /;
Solve m using lp minimizing z;
abort.noError$(m.modelstat = 1) 'optimal stop', z.l;
x.l = 999;
"""
        )
        self.assertEqual(len(ctx.solves), 1)
        self.assertAlmostEqual(ctx.vars["x"].level[()], 3.0)
        self.assertAlmostEqual(ctx.vars["z"].level[()], 6.0)

    def test_compile_time_dollar_abort_noerror(self) -> None:
        side = self.dir / "side.txt"
        src = (
            f"File f / '{side.name}' /;\n"
            "put f 'ran';\n"
            "putclose;\n"
            "Scalar x / 5 /;\n"
            "$abort.noError dry run\n"
            "x = 999;\n"
        )
        ctx = self.run_gams(src)
        self.assertFalse(side.exists(), "$abort.noError must not execute put statements above it")
        self.assertNotIn("x", ctx.params, "$abort.noError must skip the execution phase")
        self.assertTrue(any("dry run" in line for line in ctx.log))

        # CLI exit code is 0 and side.txt is still not created
        gms = self.dir / "compile_abort.gms"
        gms.write_text(src, encoding="utf-8")
        lst = self.dir / "compile_abort.lst"
        rc = cli_main(["run", str(gms), "--lst", str(lst), "--quiet"])
        self.assertEqual(rc, 0)
        self.assertFalse(side.exists())

        # External execute above $abort.noError must not run either
        marker = self.dir / "exec_ran.txt"
        exec_src = (
            f"execute 'echo ran > \"{marker.name}\"';\n"
            "$abort.noError dry run\n"
        )
        rt = GAMSRuntime(base_dir=str(self.dir), allow_exec=True)
        rt.run_source(exec_src)
        self.assertFalse(marker.exists(), "$abort.noError must not execute commands above it")

        # Contrast: $stop still executes statements parsed before $stop
        ctx_stop = self.run_gams("Scalar x / 5 /;\n$stop\nx = 999;\n")
        self.assertEqual(ctx_stop.params["x"].get(()), 5.0)

    def test_invalid_abort_suffix_rejected(self) -> None:
        with self.assertRaisesRegex(ParseError, "Unsupported abort suffix"):
            self.run_gams("abort.bogus 'nope';\n")


# ---------------------------------------------------------------------------
# Issue #48: Audited $on/$off switches
# ---------------------------------------------------------------------------


class AuditedSwitchTests(LangCompletenessCase):
    def test_onepstozero_in_memory_unchanged_and_gdx_writes_explicit_zero(self) -> None:
        # $onEpsToZero must NEVER alter in-memory EPS values (data, tables, vars, assignments, options)
        src = """
$onEpsToZero
Set i / a, b /;
Scalar s / EPS /;
Parameter p(i) / a EPS, b 1 /, n;
n = sum(i$p(i), 1);
Table t(i, i)
    a    b
a  EPS   4;
Parameter q(i), proj(i);
q('a') = EPS;
q('b') = 5;
option proj < q;
Variable v(i) / a.l EPS, b.l 2 /;
$offEpsToZero
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["n"].get(()), 2.0)
        self.assertTrue(is_eps(ctx.params["s"].get(())))
        self.assertTrue(is_eps(ctx.params["p"].values[("a",)]))
        self.assertTrue(is_eps(ctx.params["t"].values[("a", "a")]))
        self.assertTrue(is_eps(ctx.params["q"].values[("a",)]))
        self.assertTrue(is_eps(ctx.params["proj"].values[("a",)]))
        self.assertTrue(is_eps(ctx.vars["v"].level[("a",)]))

        # Official GAMS zero.gdx example: execute_unload under $onEpsToZero writes explicit 0.0 (not EPS, not dropped)
        gdx_path = self.dir / "zero.gdx"
        self.run_gams(
            f"""
Set i / zero, one, two /;
Parameter a(i) / zero eps, one 1, two 2 /;
Variable v(i) / zero.l eps, one.l 3 /;
$onEpsToZero
execute_unload '{gdx_path.name}', a, v;
$offEpsToZero
"""
        )
        with GdxFile(str(gdx_path)) as gdx:
            rec_a = gdx.load("a").records
            rec_v = gdx.load("v").records
        self.assertIn(("zero",), rec_a)
        self.assertEqual(rec_a[("zero",)], 0.0)
        self.assertFalse(is_eps(rec_a[("zero",)]))
        self.assertEqual(rec_a[("one",)], 1.0)
        self.assertEqual(rec_a[("two",)], 2.0)
        self.assertIn(("zero",), rec_v)
        self.assertEqual(rec_v[("zero",)][0], 0.0)
        self.assertFalse(is_eps(rec_v[("zero",)][0]))

        # Reloading zero.gdx with $load k<a.dim1 and execute_load preserves 'zero' in k, while a('zero') is 0 (not EPS)
        ctx_reload = self.run_gams(
            f"""
Set k, k2;
Parameter a(k), a2(k2);
$gdxin '{gdx_path.name}'
$load k<a.dim1 a
$gdxin
execute_load '{gdx_path.name}', k2<a.dim1, a2=a;
"""
        )
        self.assertEqual(ctx_reload.sets["k"].elements, [("zero",), ("one",), ("two",)])
        self.assertEqual(ctx_reload.sets["k2"].elements, [("zero",), ("one",), ("two",)])
        self.assertEqual(ctx_reload.params["a"].values, {("one",): 1.0, ("two",): 2.0})
        self.assertEqual(ctx_reload.params["a2"].values, {("one",): 1.0, ("two",): 2.0})

    def test_onepstozero_compile_time_unload_and_ogdx_and_loads_preserve_eps(self) -> None:
        # Compile-time $unload under $onEpsToZero vs $offEpsToZero
        gdx_zero = self.dir / "ct_zero.gdx"
        gdx_eps = self.dir / "ct_eps.gdx"
        self.run_gams(
            f"""
Set i / zero, one, two /;
Parameter a(i) / zero eps, one 1, two 2 /;
$onEpsToZero
$gdxout '{gdx_zero.name}'
$unload a
$gdxout
$offEpsToZero
$gdxout '{gdx_eps.name}'
$unload a
$gdxout
"""
        )
        with GdxFile(str(gdx_zero)) as gdx:
            rec_z = gdx.load("a").records
        self.assertEqual(list(rec_z.keys()), [("zero",), ("one",), ("two",)])
        self.assertEqual(rec_z[("zero",)], 0.0)
        self.assertFalse(is_eps(rec_z[("zero",)]))
        with GdxFile(str(gdx_eps)) as gdx:
            rec_e = gdx.load("a").records
        self.assertTrue(is_eps(rec_e[("zero",)]))

        # Loading EPS under $onEpsToZero must NOT drop or alter EPS in memory
        ctx_load = self.run_gams(
            f"""
$onEpsToZero
Set i / zero, one, two /;
Parameter a_ct(i), a_rt(i);
$gdxin '{gdx_eps.name}'
$load a_ct=a
$gdxin
execute_load '{gdx_eps.name}', a_rt=a;
"""
        )
        self.assertIn(("zero",), ctx_load.params["a_ct"].values)
        self.assertTrue(is_eps(ctx_load.params["a_ct"].values[("zero",)]))
        self.assertIn(("zero",), ctx_load.params["a_rt"].values)
        self.assertTrue(is_eps(ctx_load.params["a_rt"].values[("zero",)]))

        # OGDX JSON execute_unload under $onEpsToZero writes explicit 0.0 and preserves 'zero' on reload
        ogdx_path = self.dir / "zero.ogdx.json"
        self.run_gams(
            f"""
Set i / zero, one, two /;
Parameter a(i) / zero eps, one 1, two 2 /;
$onEpsToZero
execute_unload '{ogdx_path.name}', a;
$offEpsToZero
"""
        )
        import json

        payload = json.loads(ogdx_path.read_text(encoding="utf-8"))
        self.assertEqual(
            payload["parameters"]["a"]["values"],
            [
                {"key": ["zero"], "value": 0.0},
                {"key": ["one"], "value": 1.0},
                {"key": ["two"], "value": 2.0},
            ],
        )
        ctx_ogdx = self.run_gams(
            f"""
Set k, k2;
Parameter a(k), a2(k2);
$gdxin '{ogdx_path.name}'
$load k<a.dim1 a
$gdxin
execute_load '{ogdx_path.name}', k2<a.dim1, a2=a;
"""
        )
        self.assertEqual(ctx_ogdx.sets["k"].elements, [("zero",), ("one",), ("two",)])
        self.assertEqual(ctx_ogdx.sets["k2"].elements, [("zero",), ("one",), ("two",)])
        self.assertEqual(ctx_ogdx.params["a"].values, {("one",): 1.0, ("two",): 2.0})
        self.assertEqual(ctx_ogdx.params["a2"].values, {("one",): 1.0, ("two",): 2.0})

    def test_onuni_relaxes_domain_checks_and_offuni_restores(self) -> None:
        src = """
Set i / a, b /;
$onUni
Set s(i) / a, ghost /;
Parameter p(i) / a 1, extra 5 /;
p('more') = 9;
$offUni
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["s"].elements, [("a",), ("ghost",)])
        self.assertEqual(ctx.params["p"].values, {("a",): 1.0, ("extra",): 5.0, ("more",): 9.0})

        # After $offUni, domain checking is active again
        with self.assertRaisesRegex(EvaluationError, "Domain violation"):
            self.run_gams(src + "Parameter q(i) / extra 2 /;\n")

        # Index arity mismatch is still rejected even under $onUni
        with self.assertRaisesRegex(EvaluationError, "arity mismatch"):
            self.run_gams("$onUni\nSet i / a /; Parameter p(i); p('a','b') = 1;\n")

    def test_ondotscale_and_mutual_exclusion_with_ondotl(self) -> None:
        src = """
Set i / a, b /;
Positive Variable x(i);
Variable z;
Equation e, c(i);
$onDotScale
x('a') = 10;
c('a') = 20;
Scalar sx, sc;
sx = x('a');
sc = c('a');
e.. z =e= sum(i, x(i));
c(i).. x(i) =g= 1;
$offDotScale
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["sx"].get(()), 10.0)
        self.assertEqual(ctx.params["sc"].get(()), 20.0)
        self.assertEqual(ctx.vars["x"].scale[("a",)], 10.0)
        self.assertEqual(ctx.eqs["c"].scale[("a",)], 20.0)

        # $onDotScale and $onDotL are mutually exclusive
        ctx2 = self.run_gams(
            """
Positive Variable x;
x.l = 3; x.scale = 7;
Scalar a, b;
$onDotL
a = x;
$onDotScale
b = x;
"""
        )
        self.assertEqual(ctx2.params["a"].get(()), 3.0)
        self.assertEqual(ctx2.params["b"].get(()), 7.0)

        # After $offDotScale, bare variable reference fails
        with self.assertRaises(EvaluationError):
            self.run_gams("Positive Variable x; Scalar y;\n$onDotScale\n$offDotScale\ny = x;\n")

    def test_still_unsupported_switches_raise_explicit_error(self) -> None:
        with self.assertRaisesRegex(ParseError, "warning"):
            self.run_gams("Scalar x;\n$onwarning\nx = 1;\n")


# ---------------------------------------------------------------------------
# Issue #49: Implicit sets (i<)
# ---------------------------------------------------------------------------


class ImplicitSetTests(LangCompletenessCase):
    def test_param_table_set_and_var_implicit_sets(self) -> None:
        src = """
Set i, j, k, v;
Parameter p(i<) / b 2, a 1, c 3 /;
Table t(j<, k<)
     c2  c1
r2    4   3
r1    7   5;
Set r, m;
Set rm(r<, m<) / x.1, y.2, x.2 /;
Variable xvar(v<) / u1.up 5, u2.lo 1 /;
$eval n_i card(i)
Scalar ci / %n_i% /;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["i"].elements, [("b",), ("a",), ("c",)])
        self.assertEqual(ctx.sets["j"].elements, [("r2",), ("r1",)])
        self.assertEqual(ctx.sets["k"].elements, [("c2",), ("c1",)])
        self.assertEqual(ctx.sets["r"].elements, [("x",), ("y",)])
        self.assertEqual(ctx.sets["m"].elements, [("1",), ("2",)])
        self.assertEqual(ctx.sets["v"].elements, [("u1",), ("u2",)])
        self.assertEqual(ctx.params["ci"].get(()), 3.0)

    def test_deferred_data_repeated_set_and_onmulti(self) -> None:
        src = """
Set i, k;
Parameter p(i<, i<);
Parameter p / a.b 1, b.c 2 /;
Parameter q(k<) / k1 10 /;
$onMulti
Parameter r(k<) / k2 20 /;
$offMulti
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["i"].elements, [("a",), ("b",), ("c",)])
        self.assertEqual(ctx.sets["k"].elements, [("k1",), ("k2",)])

        # Without $onMulti, re-populating non-empty implicit set fails
        with self.assertRaisesRegex(EvaluationError, "already has data"):
            self.run_gams("Set k / k0 /;\nParameter q(k<) / k1 1 /;\n")

    def test_implicit_sets_with_compile_and_runtime_gdx_load(self) -> None:
        gdx_path = self.dir / "imp.gdx"
        write_gdx(
            str(gdx_path),
            [
                GdxSymbol(
                    "d",
                    "par",
                    2,
                    domain=["*", "*"],
                    records={("p1", "m1"): 2.5, ("p2", "m2"): 3.5},
                )
            ],
            uels=["p1", "p2", "m1", "m2"],
        )

        # Form A: declared Parameter d(i<, j<) + $load d
        ctx_a = self.run_gams(
            f"""
Set i, j;
Parameter d(i<, j<);
$gdxin '{gdx_path.name}'
$load d
$gdxin
"""
        )
        self.assertEqual(ctx_a.sets["i"].elements, [("p1",), ("p2",)])
        self.assertEqual(ctx_a.sets["j"].elements, [("m1",), ("m2",)])
        self.assertEqual(ctx_a.params["d"].values, {("p1", "m1"): 2.5, ("p2", "m2"): 3.5})

        # Form B: inline $load d(i<, j<)
        ctx_b = self.run_gams(
            f"""
Set i, j;
Parameter d(i, j);
$gdxin '{gdx_path.name}'
$load d(i<, j<)
$gdxin
"""
        )
        self.assertEqual(ctx_b.sets["i"].elements, [("p1",), ("p2",)])
        self.assertEqual(ctx_b.sets["j"].elements, [("m1",), ("m2",)])

        # At execution time a load can use existing members, but cannot create them.
        for decl, item in (("d(i<,j<)", "d"), ("d(i,j)", "d(i<,j<)")):
            with self.assertRaisesRegex(OpenGAMSError, "implicit set"):
                self.run_gams(f"Set i,j; Parameter {decl}; execute_load 'imp.gdx', {item};")
        ctx = self.run_gams("Set i /p1/, j /m1/; Parameter d(i<,j<); execute_load 'imp.gdx', d;")
        self.assertEqual(ctx.params["d"].values, {("p1", "m1"): 2.5})
        self.assertEqual(ctx.sets["i"].elements, [("p1",)])

    def test_implicit_set_error_cases(self) -> None:
        # Undeclared set
        with self.assertRaisesRegex(EvaluationError, "not declared"):
            self.run_gams("Parameter p(u<) / a 1 /;\n")
        # Conflicting symbol kind (parameter)
        with self.assertRaisesRegex(EvaluationError, "declared as parameter, not a set"):
            self.run_gams("Scalar s; Parameter p(s<) / a 1 /;\n")
        # Conflicting symbol kind (variable)
        with self.assertRaisesRegex(EvaluationError, "declared as variable, not a set"):
            self.run_gams("Variable v; Parameter p(v<) / a 1 /;\n")
        # Alias cannot be implicitly defined
        with self.assertRaisesRegex(EvaluationError, "cannot be an alias"):
            self.run_gams("Set i / a /; Alias(i, ip); Parameter p(ip<) / a 1 /;\n")
        # Universal set *<
        with self.assertRaisesRegex(ParseError, "universal set"):
            self.run_gams("Parameter p(*<) / a 1 /;\n")
        # Multi-dimensional set
        with self.assertRaisesRegex(EvaluationError, "1-dimensional"):
            self.run_gams("Set a / 1 /, b / 2 /, ab(a,b); Parameter p(ab<) / 1.2 5 /;\n")
        # Parent domain check on implicit subset
        with self.assertRaisesRegex(EvaluationError, "Domain violation"):
            self.run_gams("Set sup / a, b /; Set sub(sup); Parameter p(sub<) / a 1, bad 2 /;\n")

    def test_load_and_execute_load_do_not_leak_rejected_records_into_implicit_sets(self) -> None:
        gdx_path = self.dir / "leak.gdx"
        write_gdx(
            str(gdx_path),
            [
                GdxSymbol(
                    "p",
                    "par",
                    2,
                    domain=["*", "*"],
                    records={("a", "x"): 1.0, ("bad", "y"): 2.0},
                )
            ],
            uels=["a", "bad", "x", "y"],
        )

        # Compile-time $load with declared p(i, j<)
        ctx_ct_decl = self.run_gams(
            f"""
Set i / a /, j;
Parameter p(i, j<);
$gdxin '{gdx_path.name}'
$load p
$gdxin
"""
        )
        self.assertEqual(ctx_ct_decl.sets["j"].elements, [("x",)])
        self.assertEqual(ctx_ct_decl.params["p"].values, {("a", "x"): 1.0})

        # Compile-time $load with inline p(i, j<)
        ctx_ct_inline = self.run_gams(
            f"""
Set i / a /, j;
Parameter p(i, j);
$gdxin '{gdx_path.name}'
$load p(i, j<)
$gdxin
"""
        )
        self.assertEqual(ctx_ct_inline.sets["j"].elements, [("x",)])
        self.assertEqual(ctx_ct_inline.params["p"].values, {("a", "x"): 1.0})

        # A strict run-time load checks the existing domain without changing it.
        rt = GAMSRuntime(base_dir=str(self.dir))
        rt.run_source("Set i / a /, j / x /; Parameter p(i, j<);")
        with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
            rt.run_source("execute_loadDC 'leak.gdx', p;")
        self.assertEqual(rt.ctx.sets["j"].elements, [("x",)])

    def test_compile_time_implicit_set_after_multidim_domain(self) -> None:
        from opengams.lang.preprocessor import Preprocessor

        src = """
Set a / a1, a2 /, b / b1, b2 /, ab(a, b) / a1.b1, a2.b2 /, c;
Parameter p(ab, c<) / a1.b1.c1 1, a2.b2.c2 2 /;
$eval nc card(c)
Scalar ct_card / %nc% /;
"""
        pre = Preprocessor(base_dir=str(self.dir))
        pre.run(src)
        self.assertEqual(list(pre.symbols.content("c") or {}), [("c1",), ("c2",)])
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["c"].elements, [("c1",), ("c2",)])
        self.assertEqual(ctx.params["ct_card"].get(()), 2.0)

    def test_inline_load_implicit_set_after_multidim_domain(self) -> None:
        gdx_path = self.dir / "multidim_imp.gdx"
        write_gdx(
            str(gdx_path),
            [
                GdxSymbol(
                    "p",
                    "par",
                    3,
                    domain=["*", "*", "*"],
                    records={
                        ("a1", "b1", "c1"): 10.0,
                        ("a2", "b2", "c2"): 20.0,
                        ("a1", "bad", "c3"): 30.0,
                    },
                )
            ],
            uels=["a1", "a2", "b1", "b2", "bad", "c1", "c2", "c3"],
        )

        # Compile-time $load p(ab, c<)
        ctx_ct = self.run_gams(
            f"""
Set a / a1, a2 /, b / b1, b2 /, ab(a, b) / a1.b1, a2.b2 /, c;
Parameter p(ab, c);
$gdxin '{gdx_path.name}'
$load p(ab, c<)
$gdxin
"""
        )
        self.assertEqual(ctx_ct.sets["c"].elements, [("c1",), ("c2",)])
        self.assertEqual(
            ctx_ct.params["p"].values,
            {("a1", "b1", "c1"): 10.0, ("a2", "b2", "c2"): 20.0},
        )

        with self.assertRaisesRegex(OpenGAMSError, "implicit set"):
            self.run_gams("Set a / a1, a2 /, b / b1, b2 /, ab(a, b) / a1.b1, a2.b2 /, c; "
                          f"Parameter p(ab, c); execute_load '{gdx_path.name}', p(ab, c<);")

    def test_failed_deferred_data_rolls_back_implicit_set(self) -> None:
        cases = [
            (
                "Set i / a /, j;\nParameter p(i, j<);\nParameter p / a.x 1, bad.y 2 /;\n",
                "param",
            ),
            (
                "Set i / a /, j;\nSet s(i, j<);\nSet s / a.x, bad.y /;\n",
                "set",
            ),
            (
                "Set i / a /, j;\nParameter p(i, j<);\nTable p\n      x  y\na     1\nbad      2;\n",
                "table",
            ),
            (
                "Set i / a /, j;\nVariable v(i, j<);\nVariable v / a.x.l 1, bad.y.l 2 /;\n",
                "var",
            ),
        ]
        for src, label in cases:
            with self.subTest(kind=label):
                rt = GAMSRuntime(base_dir=str(self.dir))
                declarations, statement, data = src.split("\n", 2)
                rt.run_source(declarations + "\n" + statement)
                with self.assertRaisesRegex(EvaluationError, "Domain violation"):
                    rt.run_source(data)
                self.assertEqual(rt.ctx.sets["j"].elements, [])


# ---------------------------------------------------------------------------
# Issue #49: Matching operator (:) in set / parameter / table data
# ---------------------------------------------------------------------------


class MatchingOperatorTests(LangCompletenessCase):
    def test_self_domain_after_universe_checks_membership(self):
        with self.assertRaisesRegex(EvaluationError, "Domain violation"):
            self.run_gams("Set i(*); Set i(i) /a/; Scalar r; r=i('zz');")

    def test_self_domain_before_later_extension(self):
        for first in ("i", "i(*)"):
            with self.subTest(first=first), self.assertRaisesRegex(EvaluationError, "170"):
                self.run_gams(f"Set {first}; Set i(i) /a/; Scalar r; r=i('b');\n$onMulti\nSet i /b/;")

    def test_self_domain_after_universe(self):
        ctx = self.run_gams("Set i(*), j(*) /a/; Parameter p(i); Set i(i) /b/;\n$onMulti\nSet j(j) /c/;")
        self.assertEqual(ctx.sets["i"].members_1d(), ["b"])
        self.assertEqual(ctx.sets["j"].members_1d(), ["a", "c"])

    def test_table_continued_row(self):
        ctx = self.run_gams("Table p(*,*,*,*)\n           x    y\n a.\n b.\n (c,d)          3;")
        self.assertEqual(ctx.params["p"].values, {("a", "b", k, "y"): 3 for k in "cd"})
        with self.assertRaisesRegex(ParseError, "Incomplete table row"):
            self.run_gams("Table p(*,*,*)\n      x\n a.;")

    def test_embedded_values_and_text(self):
        ctx = self.run_gams("$onEmbedded\nSet s(*,*) /(a 'one two',b three).(c four) five/; "
                            "Parameter p(*,*) /(a 1,b 2).(c 3) 4/;")
        self.assertEqual(ctx.sets["s"].element_descs[("a", "c")], "one two four five")
        self.assertEqual(ctx.params["p"].values, {("a", "c"): 12, ("b", "c"): 24})
        with self.assertRaises(ParseError):
            self.run_gams("$onEmbedded\n$offEmbedded\nSet s(*) /(a text)/;")

    def test_embedded_levels(self):
        ctx = self.run_gams("$onEmbedded\nVariable x(*,*) /1.(a 1,b 2,c 3).l/, y(*,*) /(1 2,2 4).(a 1.5,b 2).l/;")
        self.assertEqual(ctx.vars["x"].level, {("1", k): v for v, k in enumerate("abc", 1)})
        self.assertEqual(ctx.vars["y"].level[("2", "a")], 6)

    def test_set_param_and_table_matching_operator(self) -> None:
        src = """
Set s1 / (a, b):(1, 2) /;
Set s2 / i1*i3:j1*j3 /;
Set s3 / (a.b, c.d):(1, 2) /;
Set s4 / (a, b):(1, 2):(x, y) /;
Set s5 / ((a, b):(1, 2)).(x, y) /;
Set s6 / (a, b).(c, d):(1, 2, 3, 4) /;
Set i / p1, p2 /, j / q1, q2 /, k / r1, r2 /;
Set dyn1(i, j) / #i:#j /;
Set dyn2(i, j) / set.i:set.j /;
Set dyn3(i, j, k) / #i:#j.#k /;
Parameter pm(i, j) / (p1, p2):(q1, q2) 5 /;
Table tb(i, j)
        q1  q2
p1       1   2
p2       3   4;
Table tb2(*, *, *)
             (x,y):(1,2)
(p1,p2)          10;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["s1"].elements, [("a", "1"), ("b", "2")])
        self.assertEqual(ctx.sets["s2"].elements, [("i1", "j1"), ("i2", "j2"), ("i3", "j3")])
        self.assertEqual(ctx.sets["s3"].elements, [("a", "b", "1"), ("c", "d", "2")])
        self.assertEqual(ctx.sets["s4"].elements, [("a", "1", "x"), ("b", "2", "y")])
        self.assertEqual(
            ctx.sets["s5"].elements,
            [("a", "1", "x"), ("a", "1", "y"), ("b", "2", "x"), ("b", "2", "y")],
        )
        self.assertEqual(
            ctx.sets["s6"].elements,
            [("a", "c", "1"), ("a", "d", "2"), ("b", "c", "3"), ("b", "d", "4")],
        )
        self.assertEqual(ctx.sets["dyn1"].elements, [("p1", "q1"), ("p2", "q2")])
        self.assertEqual(ctx.sets["dyn2"].elements, [("p1", "q1"), ("p2", "q2")])
        self.assertEqual(
            ctx.sets["dyn3"].elements,
            [("p1", "q1", "r1"), ("p1", "q1", "r2"), ("p2", "q2", "r1"), ("p2", "q2", "r2")],
        )
        self.assertEqual(ctx.params["pm"].values, {("p1", "q1"): 5.0, ("p2", "q2"): 5.0})
        self.assertEqual(
            ctx.params["tb2"].values,
            {
                ("p1", "x", "1"): 10.0,
                ("p1", "y", "2"): 10.0,
                ("p2", "x", "1"): 10.0,
                ("p2", "y", "2"): 10.0,
            },
        )
        # Quoted colons remain literal labels, not matching operators
        ctx_q = self.run_gams("Set t / '10:30', '11:45' /;\n")
        self.assertEqual(ctx_q.sets["t"].elements, [("10:30",), ("11:45",)])

    def test_matching_operator_unequal_cardinalities(self) -> None:
        # GAMS UG_SetDefinition.html ij6a semantics: pair up to min(len(lhs), len(rhs))
        ctx = self.run_gams(
            """
Set s_lit / (a, b):(1, 2, 3) /;
Set s_rng / i1*i2:j1*j3 /;
Set i / a, b /, j / c, d, e /, empty / /;
Set ij6a(i, j) / #i:#j /;
Set ji6a(j, i) / #j:#i /;
Set s_empty(i, empty) / #i:#empty /;
$eval n_ij6a card(ij6a)
Scalar ct_ij6a / %n_ij6a% /;
"""
        )
        self.assertEqual(ctx.sets["s_lit"].elements, [("a", "1"), ("b", "2")])
        self.assertEqual(ctx.sets["s_rng"].elements, [("i1", "j1"), ("i2", "j2")])
        self.assertEqual(ctx.sets["ij6a"].elements, [("a", "c"), ("b", "d")])
        self.assertEqual(ctx.sets["ji6a"].elements, [("c", "a"), ("d", "b")])
        self.assertEqual(ctx.sets["s_empty"].elements, [])
        self.assertEqual(ctx.params["ct_ij6a"].get(()), 2.0)


# ---------------------------------------------------------------------------
# Issue #49: Option data-manipulation forms (a < b, a <= b, a > b, a(i:j))
# ---------------------------------------------------------------------------


class OptionDataOpsTests(LangCompletenessCase):
    def test_option_projection_aggregation_and_permutation(self) -> None:
        src = """
Set i / i1, i2 /, j / j1, j2 /, k / k1, k2 /;
Set ijk(i, j, k) / i1.j1.k1, i1.j2.k1, i2.j1.k2 /;
Set ik(i, k), si(i);
Parameter cnt_i(i), tot;
option ik < ijk, si < ijk, cnt_i < ijk, tot < ijk;

Parameter d(i, j, k) / i1.j1.k1 2, i1.j2.k1 3, i2.j1.k2 5, i2.j2.k2 -5, i2.j1.k1 EPS /;
Parameter pk(k), pik(i, k), pki(k, i), sum_all;
Set sk(k);
option pk < d, pik < d, pki < d, sum_all < d, sk < d;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["ik"].elements, [("i1", "k1"), ("i2", "k2")])
        self.assertEqual(ctx.sets["si"].elements, [("i1",), ("i2",)])
        self.assertEqual(ctx.params["cnt_i"].values, {("i1",): 2.0, ("i2",): 1.0})
        self.assertEqual(ctx.params["tot"].get(()), 3.0)
        self.assertEqual(ctx.params["pk"].values, {("k1",): 5.0})  # k2 cancels 5 + (-5) = 0
        self.assertEqual(ctx.params["pik"].values[("i1", "k1")], 5.0)
        self.assertTrue(is_eps(ctx.params["pik"].values[("i2", "k1")]))
        self.assertNotIn(("i2", "k2"), ctx.params["pik"].values)
        self.assertEqual(ctx.params["pki"].values[("k1", "i1")], 5.0)
        self.assertEqual(ctx.params["sum_all"].get(()), 5.0)
        self.assertEqual(ctx.sets["sk"].elements, [("k1",), ("k2",)])

    def test_option_left_vs_right_and_reverse_arrow(self) -> None:
        src = """
Set i / 1*3 /;
Alias(i, ip);
Parameter m(i, i) / 1.2 10, 1.3 20 /;
Parameter m_rtl(i, i), m_ltr(i, i), m_rev(i, i), m_self(i, i);
m_self(i, ip) = m(i, ip);

* < is right-to-left (transposes m(i,i)); <= is left-to-right (copies m(i,i))
option m_rtl < m, m_ltr <= m;
* In-place transpose
option m_self < m_self;
* > makes permutations; >= projects the left source into the right target, left-to-right
option m >= m_rev;

Set s3(i, i, i) / 1.2.3 /;
Set s_last(i), s_first(i), s_rev_first(i);
option s_last < s3, s_first <= s3, s3 >= s_rev_first;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["m_rtl"].values, {("2", "1"): 10.0, ("3", "1"): 20.0})
        self.assertEqual(ctx.params["m_ltr"].values, {("1", "2"): 10.0, ("1", "3"): 20.0})
        self.assertEqual(ctx.params["m_self"].values, {("2", "1"): 10.0, ("3", "1"): 20.0})
        self.assertEqual(ctx.params["m_rev"].values, {("1", "2"): 10.0, ("1", "3"): 20.0})
        self.assertEqual(ctx.sets["s_last"].elements, [("3",)])
        self.assertEqual(ctx.sets["s_first"].elements, [("1",)])
        self.assertEqual(ctx.sets["s_rev_first"].elements, [("1",)])

    def test_option_subset_domain_filtering(self) -> None:
        src = """
Set i / 1*4 /, sub(i) / 2, 4 /, j / a, b /;
Parameter p(i, j) / 1.a 1, 2.a 2, 2.b 3, 4.b 4 /;
Parameter q(sub);
option q < p;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.params["q"].values, {("2",): 5.0, ("4",): 4.0})

    def test_option_1d_root_set_matching_and_wildcard_fallback(self) -> None:
        src = """
Set i / 1*3 /, j / a, b /, s(i, j) / 1.a, 2.b /;
option i < s;
option j <= s;

Set i2 / 1*3 /, j2 / a, b /, s2(i2, j2) / 1.a, 2.b /;
Alias(i2, ip);
option ip < s2;

Set t, u;
option t < s2;
option u <= s2;

Set r / 1*3 /, sub(r) / 1, 2 /, k / a, b /, sr(sub, k) / 1.a, 2.b /;
option r < sr;
"""
        ctx = self.run_gams(src)
        self.assertEqual(ctx.sets["i"].elements, [("1",), ("2",)])
        self.assertEqual(ctx.sets["j"].elements, [("a",), ("b",)])
        self.assertEqual(ctx.sets["i2"].elements, [("1",), ("2",)])
        # Unrelated 1D root sets still use wildcard fallback (< rightmost, <= leftmost)
        self.assertEqual(ctx.sets["t"].elements, [("a",), ("b",)])
        self.assertEqual(ctx.sets["u"].elements, [("1",), ("2",)])
        # Root set matches a subset domain in the source
        self.assertEqual(ctx.sets["r"].elements, [("1",), ("2",)])

    def test_option_index_matching(self) -> None:
        src = """
Set i / i1*i4 /, j / j1*j5 /, k / k1, k2 /, h / h1*h3 /;
Set m(i, j), b(i, j, k), c(i, j, k, h);
option m(i:j), b(i:j, k), c(b:h);
"""
        ctx = self.run_gams(src)
        self.assertEqual(
            ctx.sets["m"].elements,
            [("i1", "j1"), ("i2", "j2"), ("i3", "j3"), ("i4", "j4")],
        )
        self.assertEqual(len(ctx.sets["b"].elements), 8)
        self.assertEqual(
            ctx.sets["c"].elements,
            [("i1", "j1", "k1", "h1"), ("i1", "j1", "k2", "h2"), ("i2", "j2", "k1", "h3")],
        )

    def test_option_data_ops_errors(self) -> None:
        # Target higher dim than source
        with self.assertRaisesRegex(EvaluationError, "higher dimension"):
            self.run_gams("Set i / a /, j / b /; Parameter p(i), q(i,j); option q < p;\n")
        # Incompatible domains
        with self.assertRaisesRegex(EvaluationError, "cannot match domain"):
            self.run_gams("Set i / a /, j / b /; Parameter p(i), q(j); option q < p;\n")
        # Non-set target for option a(i:j)
        with self.assertRaisesRegex(EvaluationError, "requires a declared set"):
            self.run_gams("Set i / a /, j / b /; Parameter p(i,j); option p(i:j);\n")
        # Arity mismatch for option a(i:j)
        with self.assertRaisesRegex(EvaluationError, "arity mismatch"):
            self.run_gams("Set i / a /, j / b /, k / c /, s(i,j); option s(i:j:k);\n")
        # Domain violation for option a(i:j)
        with self.assertRaisesRegex(EvaluationError, "Domain violation"):
            self.run_gams("Set i / a /, j / b /, s(i,i); option s(i:j);\n")
        # Variable cannot be target/source of option <
        with self.assertRaisesRegex(EvaluationError, "declared set or parameter"):
            self.run_gams("Set i / a /; Variable x(i); Parameter p(i); option p < x;\n")


if __name__ == "__main__":
    unittest.main()
