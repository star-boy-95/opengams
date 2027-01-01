"""Integration tests: GDX, Excel and embedded Python in preprocessor and runtime.

The last class runs MANAGE-WB's compile phase for real and is skipped unless
OPENGAMS_MANAGE_WB_DIR is set.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from opengams import _backend, run_gams
from opengams.cli import main as cli_main
from opengams.errors import EvaluationError, LexError, NotSupportedError, OpenGAMSError, ParseError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.ogdx import load_ogdx
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, is_eps, is_na
from opengams.lang.runtime import GAMSRuntime
from opengams.lang.external import fix_case, ignore_case
from opengams.lang.parser import parse_gams
from opengams.lang.preprocessor import preprocess_gams
from opengams.studio.server import handle_export_request, handle_run_request

RUST = _backend.select()[1] is not None  # the engine of run_gams here

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None
posix = unittest.skipIf(os.name == "nt", "POSIX shell commands")


def one_dim(*labels):
    return {(label,): "" for label in labels}


class DataCase(unittest.TestCase):
    """A working directory with ``data.gdx``."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        write_gdx(self.path("data.gdx"), [
            GdxSymbol("i", "set", 1, "places", ["*"], records={("Seattle",): "north west", ("Topeka",): "", ("Chicago",): ""}),
            GdxSymbol("j", "alias", 1, alias_of="i"),
            GdxSymbol("d", "par", 2, "distance", ["i", "t"], records={
                ("Topeka", "2020"): 2.5, ("Seattle", "2021"): EPS, ("Chicago", "2019"): math.inf}),
            GdxSymbol("s", "par", records={(): 7.0}),
            GdxSymbol("x", "var", 1, "", ["i"], "positive", {("Seattle",): (1.0, EPS, 0.0, 9.0, 2.0),
                                                              ("Topeka",): (0.0, 3.0, 0.0, math.inf, 1.0)}),
            GdxSymbol("e", "equ", 1, "", ["*"], "g", {("Topeka",): (4.0, 5.0, 4.0, math.inf, 1.0)}),
        ])

    def path(self, *names):
        return os.path.join(self.dir, *names)

    def pp(self, src, **kw):
        return preprocess_gams(src, base_dir=self.dir, **kw)

    def run_gams(self, src, **kw):
        return run_gams(src, base_dir=self.dir, **kw)

    def code(self, src, **kw):
        return [line.strip() for line in self.pp(src, **kw).lines if line.strip()]


class CompileTimeLoadTests(DataCase):
    def test_loaded_data_drive_directives_and_model(self):
        ctx = self.run_gams(
            "Set i; Parameter d(i,*); Scalar s, n / 0 /, found / 0 /;\n"
            "$gdxin data.gdx\n$load i d s\n$gdxin\n"
            "$if defined i $eval n card(i)\n$ife %n%=3 n = %n%;\n$if uelexist topeka found = 1;\n"
            "$ife s=7 found = found + 1;\nScalar eps_seen / 0 /;\neps_seen$d('seattle','2021') = 1;\n"
        )
        self.assertEqual(ctx.sets["i"].members_1d(), ["seattle", "topeka", "chicago"])
        self.assertEqual(ctx.sets["i"].element_descs, {("seattle",): "north west"})
        self.assertEqual(ctx.params["d"].values[("chicago", "2019")], math.inf)
        self.assertEqual(ctx.params["d"].eps_keys, {("seattle", "2021")})
        self.assertEqual([ctx.params[p].get(()) for p in ("n", "found", "eps_seen", "s")], [3, 2, 1, 7])

    def test_nothing_stays_pending(self):
        pre = self.pp("Set i;\n$gdxin data\n$load i\n$gdxin\n$ife card(i)=3 x=1;\n")
        self.assertEqual((pre.pending, pre.assumptions), ([], []))

    def test_projection_rename_and_universe(self):
        src = (
            "Set a, t, back, u, k, one;\n$gdxin data.gdx\n"
            "$load a=i t<d.dim2 back<d.dim1 u=* one<j\n$gdxin\n"
        )
        sets = self.run_gams(src).sets
        self.assertEqual(sets["a"].members_1d(), ["seattle", "topeka", "chicago"])
        self.assertEqual(sorted(sets["t"].members_1d()), ["2019", "2020", "2021"])
        self.assertEqual(sorted(sets["back"].members_1d()), ["chicago", "seattle", "topeka"])
        self.assertEqual(len(sets["u"].elements), 6)
        self.assertEqual(sets["one"].element_descs, {("seattle",): "north west"})

    def test_projection_by_domain_name(self):
        write_gdx(self.path("p.gdx"), [GdxSymbol("c", "par", 3, "", ["i", "k", "i"], records={("a", "b", "z"): 1.0})])
        for op, expected in (("<", ["z"]), ("<=", ["a"])):
            with self.subTest(op=op):
                ctx = self.run_gams(f"Set i;\n$gdxin p.gdx\n$load i{op}c\n")
                self.assertEqual(ctx.sets["i"].members_1d(), expected)
        with self.assertRaisesRegex(LexError, "give the position"):
            self.pp("Set q;\n$gdxin p.gdx\n$load q<c\n")

    def test_dimension_suffix_out_of_range(self):
        for suffix in ("dim0", "dim3", "dimx", "foo"):
            with self.subTest(suffix=suffix), self.assertRaises(LexError):
                self.pp(f"Set q;\n$gdxin data.gdx\n$load q<d.{suffix}\n")

    def test_domain_filter_and_check(self):
        head = "Set r / Topeka /; Parameter d(r,*);\n$gdxin data.gdx\n"
        self.assertEqual(self.run_gams(head + "$load d").params["d"].values, {("topeka", "2020"): 2.5})
        self.assertIn("2 record(s) outside the domain", self.pp(head + "$load d").log[0])
        for strict in ("$loaddc d", "$loaddcm d", "$loaddcr d", "$offfiltered\n$load d"):
            with self.subTest(strict=strict), self.assertRaisesRegex(LexError, "Domain violation.*'d'") as ctx:
                self.pp(head + strict)
            self.assertEqual(ctx.exception.line, 3 + strict.count("\n"))

    def test_gdxload_preserves_open_input(self):
        write_gdx(self.path("other file.gdx"), [GdxSymbol("s", "par", records={(): 11.0})])
        ctx = self.run_gams("Scalar a,b;\n$gdxIn data\n$gdxLoad 'other file.gdx' a=s\n$load b=s\n")
        self.assertEqual([ctx.params[k].get(()) for k in "ab"], [11, 7])

    def test_gdxload_followed_by_directive(self):
        ctx = self.run_gams("Scalar a,b;\n$gdxIn data\n$gdxLoad data a=s $load b=s\n")
        self.assertEqual([ctx.params[k].get(()) for k in "ab"], [7, 7])

    def test_loads_on_both_sides_of_reduction(self):
        for load in ("$load", "$loadR"):
            with self.subTest(load=load):
                ctx = self.run_gams("Set i /Seattle,Topeka/; Parameter p(i), q(i); Variable x(i); Equation e(i);\n"
                                    f"$gdxin data\n{load} p=x.m x e\nScalar r; r=sum(i,x.l(i)+e.m(i)+p(i)+q(i));\n"
                                    f"$onMultiR\nSet i /Topeka,Chicago/;\n{load} q=x.m\n$gdxLoad data x\n")
                self.assertEqual(ctx.params["p"].values, {("topeka",): 3})
                self.assertEqual(ctx.params["q"].values, ctx.params["p"].values)
                self.assertEqual(ctx.params["r"].get(()), 11)
                self.assertEqual(ctx.vars["x"].level, {})
                self.assertEqual(ctx.eqs["e"].marginal, {("topeka",): 5})

    def test_gdxload_after_reduction_and_reintroduction(self):
        ctx = self.run_gams("Set i /Seattle,Topeka/; Positive Variable x(i); Equation e(i);\n"
                            "$onMultiR\nSet i /Chicago/; Set i /Seattle,Topeka/;\n$gdxLoad data x e\n")
        self.assertEqual(ctx.vars["x"].level, {("seattle",): 1})
        self.assertEqual(ctx.eqs["e"].marginal, {("topeka",): 5})

    def test_replacing_load_reduces_domains_only_under_multir(self):
        self.run_gams("Set i /b/; execute_unload 'only',i;")
        for load in ("$loadR", "$loadDCR"):
            with self.subTest(load=load):
                ctx = self.run_gams("Set i /a,b/; Parameter p(i) /a 3,b 5/; Set j(i) /a,b/;\n"
                                    f"$onMultiR\n$gdxIn only\n{load} i\n$gdxIn\n$eval n card(j)\n"
                                    "Scalar r,n /%n%/; r=card(p);")
                self.assertEqual(ctx.sets["i"].elements, [("b",)])
                self.assertEqual([ctx.params[k].get(()) for k in "rn"], [1, 1])

    def test_replacing_load_of_a_domain_set_cannot_strand_records(self):
        self.run_gams("Set i /b,c/; execute_unload 'bc',i;")
        for load in ("$loadR", "$loadDCR"):
            for data in ("Parameter p(i) /a 3/;", "Set j(i) /a/;", "Positive Variable x(i) /a.up 3/;",
                         "Equation e(i) /a.m 1/;", "Alias (i,h); Parameter p(h,h) /b.a 1/;"):
                for mode in ("", "$onMulti"):
                    with self.subTest(load=load, data=data, mode=mode), self.assertRaisesRegex(
                            EvaluationError, "removes elements of set 'i'.*\\$onMultiR"):
                        self.run_gams(f"Set i /a,b/; {data}\n{mode}\n$gdxIn bc\n{load} i\n")
            # Nothing is lost: records stay inside, symbols have none or are loaded too, the set was empty
            for head in ("Set i /a,b/; Parameter p(i) /b 5/;", "Set i /c/; Parameter p(i) /c 5/;",
                         "Set i /a,b/; Parameter p(i), q(i); Variable x(i); Equation e(i);",
                         "Set i /a,b/; Parameter p(i) /a 3/;\n$clear p", "Set i; Parameter p(i);",
                         "Set i;\n$onUni\nParameter p(i) /a 3/;\n$offUni"):
                with self.subTest(load=load, head=head):
                    ctx = self.run_gams(f"{head}\n$gdxIn bc\n{load} i\n")
                    self.assertEqual(set(ctx.sets["i"].elements), {("b",), ("c",)})
        self.run_gams("Set i /b,c/; Parameter p(i) /b 7/; execute_unload 'ip',i,p;")
        ctx = self.run_gams("Set i /a,b/; Parameter p(i) /a 3/;\n$gdxIn ip\n$loadR i p\n")
        self.assertEqual(ctx.params["p"].values, {("b",): 7})

    def test_replacing_load_of_a_singleton_domain(self):
        self.run_gams("Set i /a,b/; Singleton Set s(i) /b/; execute_unload 'pick',s;")
        for load in ("$load", "$loadR", "$loadDCR"):
            with self.subTest(load=load):
                ctx = self.run_gams("Set i /a,b/; Singleton Set s(i) /a/; Parameter p(s);\n$onMultiR\n$gdxIn pick\n"
                                    f"{load} s\n$gdxIn\np(s)=9; Scalar r; r=p('b');")
                self.assertEqual(ctx.params["r"].get(()), 9)

    def test_multir_load_reduces_domain(self):
        ctx = self.run_gams("Set i /Seattle,Boston/; Parameter p(i) /#i 2/;\n$onMultiR\n$gdxin data\n$load i\n")
        self.assertEqual(ctx.params["p"].values, {("seattle",): 2})

    def test_existing_data_needs_multi(self):
        head = "Set i / Boston /;\n$gdxin data.gdx\n"
        with self.assertRaisesRegex(LexError, "already has data"):
            self.pp(head + "$load i")
        merged = ["boston", "seattle", "topeka", "chicago"]
        for load, expected in (("$loadm i", merged), ("$onmulti\n$load i", merged),
                               ("$loadr i", merged[1:]), ("$onmultir\n$load i", merged[1:])):
            with self.subTest(load=load):
                self.assertEqual(self.run_gams(head + load).sets["i"].members_1d(), expected)
                self.assertEqual(self.pp(f"{head}{load}\n$eval n card(i)\n$log %n%").log, [str(len(expected))])

    def test_errors(self):
        for load, message in (
            ("$load nope", "not a declared"), ("$load i=nope", "not in the file"), ("$load i=s", "is a parameter"),
            ("$load p=d", "dimension"), ("$load p<d.dim1", "only a set"), ("$load i=x.l", "into a parameter"),
        ):
            with self.subTest(load=load), self.assertRaisesRegex(LexError, message) as ctx:
                self.pp(f"Set i; Parameter p(i);\n$gdxin data.gdx\n{load}\n", filename="m.gms")
            self.assertEqual((ctx.exception.file, ctx.exception.line), ("m.gms", 3))
        Path(self.path("bad.gdx")).write_text("hello")
        for name, message in (("missing.gdx", "not found"), ("bad.gdx", "neither a GDX nor")):
            with self.subTest(name=name), self.assertRaisesRegex(LexError, message):
                self.pp(f"$gdxin {name}\n")

    def test_statements_before_the_load_see_the_data(self):
        ctx = self.run_gams("Scalar s, a;\na = s;\ns = 1;\n$gdxin data.gdx\n$load s\n")
        self.assertEqual([ctx.params[p].get(()) for p in ("a", "s")], [7, 1])

    def test_domain_loaded_inside_a_declaration(self):
        ctx = self.run_gams("Set i\n$gdxin data.gdx\n$load i\n  sub(i) / Topeka /;\n")
        self.assertEqual(ctx.sets["sub"].members_1d(), ["topeka"])

    def test_variables_equations_and_fields(self):
        ctx = self.run_gams(
            "Set i; Parameter lev(i); Positive Variable x(i); Equation e(i);\n$gdxin data.gdx\n$load i x e lev=x.l\n"
        )
        x = ctx.vars["x"]
        self.assertEqual((x.level, x.upper, x.scale), ({("seattle",): 1.0}, {("seattle",): 9.0}, {("seattle",): 2.0}))
        self.assertTrue(is_eps(x.marginal[("seattle",)]))
        self.assertEqual(ctx.eqs["e"].marginal, {("topeka",): 5.0})
        self.assertEqual(ctx.params["lev"].values, {("seattle",): 1.0})

    def test_overrides_do_not_reset_existing_values_on_bare_redeclaration(self):
        runtime = GAMSRuntime(base_dir=self.dir, param_overrides={"q": 9, "p": {"a": 8}})
        runtime.run_source("Set i /a/; Scalar q; Parameter p(i); q=1; p(i)=2;")
        ctx = runtime.run_source("Scalar q; Parameter p(i); Scalar r,s; r=q; s=p('a');")
        self.assertEqual((ctx.params["r"].get(()), ctx.params["s"].get(())), (1, 2))

    def test_partial_overrides_follow_all_loads(self):
        self.run_gams("Set i /a,b/; Parameter p(i) /a 1,b 2/; execute_unload 'z',p;")
        source = ("Set i /a,b/; Parameter p(i) /a 10/;\n$onMulti\nParameter p(i) /a 99/;\n"
                  "$gdxIn z.gdx\n$loadR p\n$gdxIn\n")
        for override in ({}, {"b": 5}):
            ctx = self.run_gams(source, param_overrides={"p": override})
            self.assertEqual(ctx.params["p"].values, {("a",): 1, ("b",): override.get("b", 2)})
            self.assertEqual(ctx.initial_params["p"].values, ctx.params["p"].values)

    def test_parameter_override_wins_over_load(self):
        ctx = self.run_gams("Scalar s;\n$gdxin data.gdx\n$load s\n", param_overrides={"s": 3})
        self.assertEqual(ctx.params["s"].get(()), 3)

    def test_list_contents(self):
        log = self.pp("$gdxin data.gdx\n$load\n").log[0]
        for part in ("i (set, 1)", "d (par, 2)", "x (var, 1)"):
            self.assertIn(part, log)

    def test_unload(self):
        self.pp("Set i 'cities' / Aa 'text', Bb /, k(i) / bb /;\nParameter p(i) / aa 1, bb eps /;\n"
                "Table t(i,*)\n     X1  x2\nAa   1\nBb       4\n;\n"
                "$gdxout out\n$unload i k p=q t\n$gdxout\n")
        with GdxFile(self.path("out.gdx")) as gdx:
            symbols = gdx.load_all()
        self.assertEqual([s.name for s in symbols.values()], ["i", "k", "q", "t"])
        self.assertEqual((symbols["i"].text, symbols["i"].records), ("cities", {("Aa",): "text", ("Bb",): ""}))
        self.assertEqual(symbols["k"].domain, ["i"])
        self.assertTrue(is_eps(symbols["q"].records[("Bb",)]))
        self.assertEqual(symbols["t"].records, {("Aa", "X1"): 1.0, ("Bb", "x2"): 4.0})

    def test_unload_everything_and_containment(self):
        self.pp("Set i / a /; Scalar s / 2 /;\n$gdxout all.gdx\n$unload\n")
        with GdxFile(self.path("all.gdx")) as gdx:
            self.assertEqual(list(gdx.symbols), ["i", "s"])
        with self.assertRaisesRegex(LexError, "may only write below"):
            self.pp("$gdxout ../escape.gdx\n")

    def test_set_references_in_data_are_known(self):
        log = self.pp(
            "Set a / X, y /, none(*) / /, b / set.a, #a, z, set.none /, m(*,*) / l.set.a, (set.a).r /;\n"
            "$eval n card(b)\n$eval m card(m)\n$log %n% %m%\n"
        ).log
        self.assertEqual(log, ["3 4"])


class RuntimeLoadTests(DataCase):
    def test_domain_labels_after_execution_time_loads(self):
        head = "Set i, known / Seattle, Topeka, Chicago /; Parameter p(i);\n"
        for action in ("execute_load 'data.gdx', i;", "execute_loaddc 'data.gdx', i;",
                       "embeddedCode Connect:\n- GDXReader: {file: data.gdx, symbols: [{name: i}]}\n"
                       "- GAMSWriter: {writeAll: True}\nendEmbeddedCode"):
            with self.subTest(action=action):
                ctx = self.run_gams(head + action + "\np('Seattle')=5;", allow_exec=True)
                self.assertEqual(ctx.params["p"].get(("seattle",)), 5)
        with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
            self.run_gams(head + "execute_loadpoint 'data.gdx'; p('Seattle')=5;")

    def test_unlisted_load_does_not_make_every_set_a_domain_with_data(self):
        ctx = self.run_gams("Scalar a /1/; execute_unload 'only.gdx', a; Set i, known / Topeka /; Parameter p(i); "
                            "execute_load 'only.gdx'; execute_load 'data.gdx', i;")
        self.assertIn(("topeka",), ctx.sets["i"].elements)

    def test_empty_domains_can_be_reloaded(self):
        for declaration in ("Parameter p(i) /old 1/; option clear=p;", "Parameter p(i); option kill=p;",
                            "$onEmpty\nParameter p(i) / /;"):
            ctx = self.run_gams("Set i /old/, known / Topeka /;\n" + declaration + "\nexecute_load 'data.gdx', i;")
            self.assertIn(("topeka",), ctx.sets["i"].elements)

    def test_restricted_targets_across_runs(self):
        runtime = GAMSRuntime(base_dir=self.dir)
        runtime.run_source("Set i /old/; Parameter p(i) /old 1/;\n$onExternalInput\nScalar s /2/;")
        with self.assertRaisesRegex(OpenGAMSError, "domain of 'p'"):
            runtime.run_source("execute_load 'data.gdx', i;")
        with self.assertRaisesRegex(OpenGAMSError, "protected external input"):
            runtime.run_source("execute_load 'data.gdx', s;")
        runtime.run_source("option clear=p;")
        runtime.run_source("execute_load 'data.gdx', i;")

    def test_restricted_targets(self):  # load15
        for load in ("execute_load", "execute_loaddc"):
            for head, item, reason in (
                ("Set j; Alias(j,i);", "i", "alias"),
                ("Set i /old/; Parameter p(i) /old 1/;", "i", "domain of 'p'"),
                ("$onExternalInput\nScalar s /0/;\n$offExternalInput", "s", "protected external input"),
            ):
                with self.subTest(load=load, item=item), self.assertRaisesRegex(OpenGAMSError, reason):
                    self.run_gams(f"{head}\n{load} 'data.gdx', {item};")
            ctx = self.run_gams("$onExternalInput\nScalar s /0/;\n$offExternalInput\n$offIDCProtect\n"
                                f"{load} 'data.gdx', s;")
            self.assertNotEqual(ctx.params["s"].get(()), 0)

    def test_gdxcompress(self):
        for value in ("0", "1"):
            self.run_gams(f"$setenv GDXCOMPRESS {value}\nSet i / a /;\n$gdxout c.gdx\n$unload i\n$gdxout\n"
                          "execute_unload 'r.gdx', i;")
            for name in ("c.gdx", "r.gdx"):
                with GdxFile(self.path(name)) as gdx:
                    self.assertEqual((gdx.compressed, len(gdx.load("i").records)), (value == "1", 1))

    def test_round_trip_keeps_values_text_and_spelling(self):
        self.run_gams(
            "Set i 'cities' / Seattle 'north west', Topeka /, t / 2020*2021 /;\nAlias (i, ip);\n"
            "Parameter d(i,t) 'dist' / Seattle.2020 0.1, Topeka.2021 eps /, big / inf /, low / -inf /, miss / na /;\n"
            "Positive Variable x(i); x.l(i) = 3; x.up('topeka') = 8;\n"
            "Equation g(i); g(i).. x(i) =g= 1;\nexecute_unload 'out.gdx';\n"
        )
        with GdxFile(self.path("out.gdx")) as gdx:
            s = gdx.load_all()
        self.assertEqual(s["i"].records, {("Seattle",): "north west", ("Topeka",): ""})
        self.assertEqual((s["ip"].kind, s["ip"].alias_of), ("alias", "i"))
        self.assertEqual((s["d"].text, s["d"].domain), ("dist", ["i", "t"]))
        self.assertEqual(s["d"].records[("Seattle", "2020")], 0.1)
        self.assertTrue(is_eps(s["d"].records[("Topeka", "2021")]))
        self.assertEqual((s["big"].records[()], s["low"].records[()]), (math.inf, -math.inf))
        self.assertTrue(is_na(s["miss"].records[()]))
        self.assertEqual((s["x"].subtype, s["x"].records[("Topeka",)]), ("positive", (3.0, 0.0, 0.0, 8.0, 1.0)))
        self.assertEqual(s["g"].subtype, "g")
        ctx = self.run_gams(
            "Set i, t, known / Seattle, Topeka, 2020, 2021 /; Parameter d(i,t), big, low, miss; Positive Variable x(i);\n"
            "execute_load 'out.gdx', i, t, d, big low miss, x;\nScalar isna / 0 /; isna$(miss = na) = 1;\n"
        )
        self.assertEqual(ctx.params["d"].values[("seattle", "2020")], 0.1)
        self.assertEqual(ctx.params["d"].eps_keys, {("topeka", "2021")})
        self.assertEqual((ctx.params["big"].get(()), ctx.params["isna"].get(())), (math.inf, 1.0))
        self.assertEqual(ctx.vars["x"].upper, {("topeka",): 8.0})

    def test_sparse_variable_export_preserves_field_order_and_defaults(self):
        self.run_gams("""
            Set i /alpha,beta,gamma/; Positive variable x(i);
            x.l('gamma') = 7; x.m('beta') = 3; x.up('alpha') = 4; x.scale('alpha') = 2;
            execute_unload 'out.gdx', i, x;
        """)
        with GdxFile(self.path("out.gdx")) as gdx:
            records = gdx.load("x").records
        self.assertEqual(records, {
            ("alpha",): (0, 0, 0, 4, 2),
            ("beta",): (0, 3, 0, math.inf, 1),
            ("gamma",): (7, 0, 0, math.inf, 1),
        })

    def test_filter_check_rename_and_projection(self):
        head = "Set r / Topeka /, t, known / Seattle, 2019*2021 /; Parameter q(r,*); Parameter lv(*);\n"
        ctx = self.run_gams(head + "execute_load 'data', q=d t<d.dim2, lv=x.l;")
        self.assertEqual(ctx.params["q"].values, {("topeka", "2020"): 2.5})
        self.assertEqual(sorted(ctx.sets["t"].members_1d()), ["2019", "2020", "2021"])
        self.assertEqual(ctx.params["lv"].values, {("seattle",): 1.0})
        self.assertIn("2 record(s) outside", ctx.log[0])
        with self.assertRaisesRegex(EvaluationError, "Domain violation.*Seattle|Domain violation.*Chicago") as err:
            self.run_gams(head + "\nexecute_loaddc 'data.gdx', q=d;", filename="m.gms")
        self.assertEqual((err.exception.file, err.exception.line), ("m.gms", 3))

    def test_failed_load_changes_nothing(self):
        src = "Set i / keep /; Parameter p(*) / a 1 /;\n%s\n"
        from opengams.lang.runtime import GAMSRuntime

        runtime = GAMSRuntime(base_dir=self.dir)
        with self.assertRaises(EvaluationError):
            runtime.run_source(src % "execute_load 'data.gdx', i, p=nope;")
        self.assertEqual(runtime.ctx.sets["i"].members_1d(), ["keep"])

    def test_set_and_its_dependents_in_one_statement(self):
        ctx = self.run_gams("Set i / old /, known / Seattle, Topeka, Chicago, 2019*2021 /; Parameter d(i,*);\nexecute_loaddc 'data.gdx', i, d;")
        self.assertEqual(len(ctx.params["d"].values) + len(ctx.params["d"].eps_keys - set(ctx.params["d"].values)), 3)

    def test_statement_forms(self):
        ctx = self.run_gams(
            "Scalar s, a / 0 /;\nexecute_load$(a = 1) 'missing.gdx' s;\nexecute_load 'data.gdx' s\nScalar b;\n"
            "b = s;\nexecute_unload$(s = 7) 'c.gdx' s=renamed b;\n"
        )
        self.assertEqual(ctx.params["b"].get(()), 7)
        with GdxFile(self.path("c.gdx")) as gdx:
            self.assertEqual(list(gdx.symbols), ["renamed", "b"])
        with self.assertRaises(ParseError):
            self.run_gams("Scalar s; execute_load 'data.gdx', s, ;")

    def test_ogdx_by_name_and_content(self):
        self.run_gams("Set i / A, b /; Parameter p(i) / a 1, b eps /; execute_unload 'x.ogdx.json', i, p;")
        self.assertTrue(Path(self.path("x.ogdx.json")).read_text().startswith("{"))
        os.rename(self.path("x.ogdx.json"), self.path("y.gdx"))
        ctx = self.run_gams("Set i, k; Parameter p(i);\n$gdxin y.gdx\n$load i k<p.dim1\n$gdxin\nexecute_load 'y.gdx', p;")
        self.assertEqual(ctx.params["p"].values.get(("a",)), 1.0)
        self.assertEqual(ctx.params["p"].eps_keys, {("b",)})
        self.assertEqual(ctx.sets["k"].members_1d(), ["a", "b"])

    def test_no_targets_load_nothing(self):
        for load in ("execute_load", "execute_loaddc"):
            ctx = self.run_gams(f"{load} 'data.gdx'; Scalar s /1/, r; r=s;")
            self.assertEqual(ctx.params["r"].get(()), 1)
            self.assertFalse(ctx.sets)
            self.assertIn("nothing loaded", ctx.log[0])
            with self.assertRaisesRegex(OpenGAMSError, "error 141"):
                self.run_gams(f"Scalar s,r; {load} 'data.gdx'; r=s;")

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_unload_lists_a_symbol_twice(self):
        # PEP w-1 (https://www.pep-net.org) lists FishPMX twice. The file is the same with either meaning.
        with tempfile.TemporaryDirectory() as folder:
            ctx = run_gams("Scalar a / 1 /, b / 2 /; Variable x; x.l = 3;\nexecute_unload 'o.gdx', a, b, A, x, x.l;\n"
                           "a = 0; x.l = 0; execute_load 'o.gdx', a, x;", base_dir=folder, allow_file_io=True)
            self.assertEqual((ctx.params["a"].values[()], ctx.vars["x"].level[()]), (1.0, 3.0))
            self.assertEqual([m for m in ctx.log if "twice" in m],
                             ["Line 2: execute_unload lists A twice; the file contains it once"])
            with self.assertRaises(OpenGAMSError) as caught:
                run_gams("Scalar a / 1 /, b / 2 /;\nexecute_unload 'o.gdx', a, b=a;", base_dir=folder, allow_file_io=True)
            self.assertEqual(caught.exception.line, 2)

    def test_unload_suffix_writes_all_fields(self):
        for suffix in ("l", "M", "lo", "up", "scale"):
            self.run_gams(f"""
                Variable z; Equation e;
                z.l=3; z.up=8; e.l=4; e.m=7;
                execute_unload 'fields.gdx', z.{suffix}, e.{suffix}, Z.{suffix}, z.up;
            """)
            with GdxFile(self.path("fields.gdx")) as gdx:
                self.assertEqual(gdx.load("z").records[()][:4], (3, 0, -math.inf, 8))
                self.assertEqual(gdx.load("e").records[()][:2], (4, 7))
        with self.assertRaisesRegex(OpenGAMSError, "branching priority"):
            self.run_gams("Variable z; execute_unload 'fields.gdx', z.prior;")
        for bad in ("z.bad", "p.l"):
            with self.assertRaisesRegex(OpenGAMSError, "not a field"):
                self.run_gams(f"Variable z; Scalar p /1/; execute_unload 'fields.gdx', {bad};")

    def test_na_and_undf(self):
        write_gdx(self.path("n.gdx"), [GdxSymbol("p", "par", 1, records={("a",): NA, ("b",): UNDF, ("c",): 1.0})])
        head = "Parameter p(*); Scalar n / 0 /;\n$gdxin n.gdx\n$load p\n$gdxin\n"
        ctx = self.run_gams(head + "n$p('a') = n + 1; n$p('b') = n + 1; n$(p('a') <> 1) = n + 1; p('c') = p('a') + 1;"
                                   "execute_unload 'o.gdx', p;")
        self.assertEqual(ctx.params["n"].get(()), 3)
        with GdxFile(self.path("o.gdx")) as gdx:
            records = gdx.load("p").records
        self.assertTrue(is_na(records[("a",)]) and math.isnan(records[("b",)]) and not is_na(records[("b",)]))
        with self.assertRaisesRegex(EvaluationError, "Cannot order NA"):
            self.run_gams(head + "n$(p('a') > 1) = 1;")


def snapshot(ctx):
    return repr((ctx.sets, ctx.params, ctx.vars, ctx.eqs, ctx.assigned, ctx.log))


def over(*domain, entry="elements"):
    """An empty OGDX symbol."""
    return {"domain": domain, entry: []}


class LoadConsistencyTests(DataCase):
    """One load is one step, whatever the order and the file format."""

    FORMATS = ("gdx", "ogdx.json")

    def test_case_counts_in_letters_beyond_ascii(self):
        data = "Set i / 'Ä' upper, 'ä' lower, Bb /; Parameter p(i) / 'Ä' 1, 'ä' 2, bB 3 /; "
        expected = {("Ä",): 1.0, ("ä",): 2.0, ("bb",): 3.0}
        for fmt in self.FORMATS:
            self.run_gams(f"{data} execute_unload 'x.{fmt}', i, p;")
            for load in (f"execute_loaddc 'x.{fmt}', i, p;", f"\n$gdxin x.{fmt}\n$loaddc i p\n"):
                with self.subTest(fmt=fmt, load=load):
                    ctx = self.run_gams(f"Set i, known / 'Ä', 'ä', Bb /; Parameter p(i); {load}")
                    self.assertEqual(ctx.params["p"].values, expected)
                    self.assertEqual(ctx.sets["i"].element_descs, {("Ä",): "upper", ("ä",): "lower"})
        ctx = self.run_gams(data + "p(i)$sameas(i,'Ä') = 7; p('BB') = 8;")
        self.assertEqual(ctx.params["p"].values, {**expected, ("Ä",): 7.0, ("bb",): 8.0})
        with self.assertRaisesRegex(OpenGAMSError, "ends must differ in one number"):
            self.run_gams("Set i / 'Ä1'*'ä3' /;")
        self.assertEqual(self.run_gams("Set i / 'ÄA1'*'Äa2' /;").sets["i"].elements, [("Äa1",), ("Äa2",)])
        with self.assertRaisesRegex(EvaluationError, "'ä' is not a member"):
            self.run_gams("Set i / 'Ä' /; Parameter p(i); p('ä') = 1;")

    def test_singleton_sets_take_one_element(self):
        for fmt in self.FORMATS:
            self.run_gams(f"Set s / b, a /; Singleton Set one / b /; execute_unload 'x.{fmt}';")
            ctx = self.run_gams(f"Set s, known / b, a /; Singleton Set one; execute_load 'x.{fmt}', s, one; one('c') = yes;")
            self.assertEqual((ctx.sets["one"].elements, ctx.sets["s"].singleton), ([("c",)], False), fmt)
            head, load = "Set known / b, a /; Singleton Set s;\n", f"\n$gdxin x.{fmt}\n$load s\n"
            for source, message in ((f"{head}execute_load 'x.{fmt}', s;", "option strictSingleton"), (head + load, "onStrictSingleton"),
                                    (f"Singleton Set s / c /;\n$onMulti{load.replace('$load', '$loadm')}", "onStrictSingleton"),
                                    (f"{head}Set d(s); execute_loaddc 'x.{fmt}', s, d=one;", "option strictSingleton")):
                with self.subTest(fmt=fmt, source=source), self.assertRaisesRegex(OpenGAMSError, f"(?i)singleton set 's' .*{message}"):
                    self.run_gams(source)
            for source in (f"{head}option strictSingleton = 0; execute_load 'x.{fmt}', s;", f"$offStrictSingleton\n{head}{load}"):
                with self.subTest(fmt=fmt, source=source):
                    self.assertEqual(self.run_gams(source).sets["s"].elements, [("b",)])
        ctx = self.run_gams("Singleton Set s / c /;")
        with self.assertRaisesRegex(OpenGAMSError, "singleton set 's' cannot take more"):
            load_ogdx(ctx, self.path("x.ogdx.json"), ["s"])
        self.assertEqual(ctx.sets["s"].elements, [("c",)])

    def test_a_singleton_set_is_cut_before_it_serves_as_a_domain(self):
        for fmt in self.FORMATS:
            self.run_gams(f"Set s / b, a /; Parameter p(s) / b 1, a 2 /; execute_unload 'x.{fmt}', s, p;")
            for domain, items in (("s", "s, p"), ("s", "p, s"), ("s<", "p")):
                run_time = f"Set known / b, a /; Singleton Set s; Parameter p({domain}); option strictSingleton = 0; "
                compile_time = f"$offStrictSingleton\nSingleton Set s; Parameter p({domain});\n$gdxin x.{fmt}\n"
                runtime_items = "s, p" if domain == "s<" else items
                for source in (f"{run_time}execute_load 'x.{fmt}', {runtime_items};", f"{compile_time}$load {items}\n"):
                    with self.subTest(source=source):
                        ctx = self.run_gams(source)
                        self.assertEqual((ctx.sets["s"].elements, ctx.params["p"].values), ([("b",)], {("b",): 1.0}))
                for source in (f"{run_time}execute_loaddc 'x.{fmt}', {runtime_items};", f"{compile_time}$loaddc {items}\n"):
                    with self.subTest(source=source), self.assertRaisesRegex(OpenGAMSError, "Domain violation loading 'p': 'a'"):
                        self.run_gams(source)
        merge = ("Singleton Set s / a /; Parameter p(s); option strictSingleton = 0;\nembeddedCode Connect:\n- GDXReader: {file: x.gdx}\n"
                 "- GAMSWriter: {writeAll: true, mergeType: merge, domainCheckType: %s}\nendEmbeddedCode\n")
        ctx = self.run_gams(merge % "filtered", allow_exec=True)
        self.assertEqual((ctx.sets["s"].elements, ctx.params["p"].values), ([("a",)], {("a",): 2.0}))
        with self.assertRaisesRegex(OpenGAMSError, "Domain violation loading 'p': 'b'"):
            self.run_gams(merge % "checked", allow_exec=True)

    def test_alias_in_the_list_is_written_as_a_set(self):
        for fmt in self.FORMATS:
            self.run_gams(f"Set i / a 'text', b /; Alias (i, k); execute_unload 'x.{fmt}', k;")
            self.assertEqual(self.run_gams(f"Set k, known / a, b /; execute_load 'x.{fmt}', k;").sets["k"].element_descs, {("a",): "text"}, fmt)
        source = "Set i / a, b /; Alias (*, u); "
        self.run_gams(source + "execute_unload 'x.gdx', u;")
        self.assertEqual(self.run_gams("Set u, known / a, b /; execute_load 'x.gdx', u;").sets["u"].elements, [("a",), ("b",)])
        with self.assertRaisesRegex(OpenGAMSError, "'u' is an alias of the universe.*x.json"):
            self.run_gams(source + "execute_unload 'x.json', u;")

    def test_messages_name_the_file(self):
        self.run_gams("Set i / a, b /; Parameter p(i) / b 1 /; execute_unload 'data.gdx';")
        for source in ("Parameter q; execute_load 'data.gdx', q;", "Parameter i; execute_load 'data.gdx', i;",
                       "Set i / a /; Parameter p(i); execute_loaddc 'data.gdx', p;", "Set q;\n$gdxin data.gdx\n$load q\n",
                       "Set i / a /; Parameter p(i);\n$gdxin data.gdx\n$loaddc p\n", "execute_unload 'data.gdx', nosuch;",
                       "Parameter p(*) / a 1 /;\n$gdxout data.gdx\n$unload nosuch\n$gdxout\n",
                       "Acronym red; Parameter p(*) / a red /;\n$gdxout data.gdx\n$unload p\n$gdxout\n",
                       "embeddedCode Python:\ngams.ws.add_database_from_gdx('data.gdx')['q']\nendEmbeddedCode\n",
                       "embeddedCode Python:\nimport gams.transfer as gt\ngt.Container('data.gdx').read('data.gdx', 'q')\nendEmbeddedCode\n"):
            with self.subTest(source=source), self.assertRaisesRegex(OpenGAMSError, "data.gdx"):
                self.run_gams(source, allow_exec=True)

    def write(self, source, fmt):
        self.run_gams(f"{source}\nexecute_unload 'x.{fmt}';")
        return f"x.{fmt}"

    def runtime(self, src, **kw):
        from opengams.lang.runtime import GAMSRuntime

        runtime = GAMSRuntime(base_dir=self.dir, **kw)
        with self.assertRaises(EvaluationError) as err:
            runtime.run_source(src)
        return runtime.ctx, str(err.exception)

    def test_domain_check_uses_the_sets_of_the_same_load(self):
        for fmt in self.FORMATS:
            name = self.write("Set i / b /; Parameter p(*) / a 7 /;", fmt)
            head = "Set i / a /, known / b /; Parameter p(i);\n"
            for order in ("p, i", "i, p"):
                with self.subTest(fmt=fmt, order=order):
                    ctx, message = self.runtime(f"{head}execute_loaddc '{name}', {order};")
                    self.assertIn("Domain violation", message)
                    self.assertEqual((ctx.sets["i"].members_1d(), ctx.params["p"].values, ctx.log), (["a"], {}, []))
                    ctx = self.run_gams(f"{head}execute_load '{name}', {order};")
                    self.assertEqual((ctx.sets["i"].members_1d(), ctx.params["p"].values), (["b"], {}))
                    with self.assertRaisesRegex(LexError, "Domain violation"):
                        self.pp(f"{head}$gdxin {name}\n$loaddcr {order}\n")
                    pre = self.pp(f"{head}$gdxin {name}\n$loadr {order}\n")
                    self.assertEqual(next(x for x in pre.loads if x.name == "p").symbol.records, {})

    def test_records_of_a_later_listed_domain_are_kept(self):
        source = ("Set i / b /, s(i) / b /, ij(i,i) / b.b /; Parameter p(s) / b 7 /, q(i,i) / b.b 3 /;\n"
                  "Variable x(i); x.l('b') = 2; Equation e(i); e(i).. x(i) =g= 1;")
        old = "Set known / b /, i / a /, s(i), ij(i,i); Alias (i, k); Parameter p(s), q(k,i); Variable x(k); Equation e(i);\n"
        for fmt in self.FORMATS:
            name = self.write(source, fmt)
            for load in ("execute_load", "execute_loaddc"):
                for target in ("i", "k=i"):
                    with self.subTest(fmt=fmt, load=load, target=target):
                        source_load = f"{old}{load} '{name}', p, q, x, e, ij, s, {target};"
                        if target == "k=i":
                            with self.assertRaisesRegex(OpenGAMSError, "alias"):
                                self.run_gams(source_load)
                            continue
                        ctx = self.run_gams(source_load)
                        self.assertEqual((ctx.params["p"].values, ctx.params["q"].values),
                                         ({("b",): 7.0}, {("b", "b"): 3.0}))
                        self.assertEqual((ctx.vars["x"].level, ctx.sets["ij"].elements), ({("b",): 2.0}, [("b", "b")]))
                        self.assertEqual(ctx.log, [])
            ctx = self.run_gams(f"{old.replace('/ a /', '')}$gdxin {name}\n$loaddc p q ij s i\n")
            self.assertEqual((ctx.params["p"].values, ctx.sets["s"].elements), ({("b",): 7.0}, [("b",)]))

    def test_embedded_outputs_in_any_order(self):
        code = "gams.set('p', [('b', 7.0)])\ngams.set('i', ['b'])\n"
        for block in (f"$onEmbeddedCode Python:\n{code}$offEmbeddedCode p i\n",
                      f"embeddedCode Python:\n{code}endEmbeddedCode p i\n"):
            with self.subTest(block=block):
                ctx = self.run_gams("Set i; Parameter p(i);\n" + block, allow_exec=True)
                self.assertEqual(ctx.params["p"].values, {("b",): 7.0})
        ctx, _ = self.runtime("Set i / a /; Parameter p(i);\nembeddedCode Python:\n"
                              "gams.set('i', ['b'])\nendEmbeddedCode i p\n", allow_exec=True)
        self.assertEqual(ctx.sets["i"].members_1d(), ["a"])

    def test_unlisted_load_ignores_incompatible_symbols(self):
        write_gdx(self.path("sos.gdx"), [GdxSymbol("i", "set", 1), GdxSymbol("v", "var", 0, subtype="sos1")])
        self.assertEqual(self.run_gams("execute_load 'sos.gdx';").sets, {})

    def test_equation_type_survives(self):
        for letter in "eglnxcb":
            write_gdx(self.path("e.gdx"), [
                GdxSymbol("e", "equ", 1, "", ["*"], letter, {("a",): (1.0, 2.0, 3.0, 4.0, 5.0)}), GdxSymbol("f", "equ", 0, "", [], letter)])
            for load in ("Set known / a /; Equation e(*), f; execute_load 'e.gdx', e, f;",
                         "Equation e(*), f;\n$gdxin e.gdx\n$load e f\n$gdxout c.gdx\n$unload e f\n$gdxout\n"):
                with self.subTest(letter=letter, load=load):
                    self.run_gams(load + "\nexecute_unload 'out.gdx', e, f; execute_unload 'out.ogdx.json', e, f;")
                    self.run_gams("Set known / a /; Equation e(*), f; execute_load 'out.ogdx.json', e, f; execute_unload 'again.gdx';")
                    for name in ["out.gdx", "again.gdx"] + ["c.gdx"] * ("$unload" in load):
                        with GdxFile(self.path(name)) as gdx:
                            self.assertEqual([gdx.load(s).subtype for s in "ef"], [letter] * 2, name)
                            if name != "again.gdx":  # OGDX keeps level and marginal of an equation only
                                self.assertEqual(gdx.load("e").records, {("a",): (1.0, 2.0, 3.0, 4.0, 5.0)})

    def test_replacing_load_updates_the_equation_type(self):
        for letter in "gl":
            write_gdx(self.path(f"{letter}.gdx"), [GdxSymbol("e", "equ", 1, "", ["*"], letter, {
                (letter,): (1.0, 0.0, 0.0, 0.0, 1.0)})])
        for second, expected in (("$loadr e", "l"), ("$loaddcr e", "l"), ("$onmultir\n$load e", "l"),
                                 ("$loadm e", "g"), ("$onmulti\n$load e", "g")):
            for definition, wanted in (("", expected), ("e(k).. x =n= 1;\n", "n")):
                for before in (True, False)[:1 + bool(definition)]:
                    with self.subTest(second=second, definition=definition, before=before):
                        self.run_gams(
                            f"Set k / g, l /; Variable x; Equation e(k);\n{definition if before else ''}$gdxin g.gdx\n$load e\n"
                            f"$gdxin l.gdx\n{second}\n$gdxin\n{'' if before else definition}"
                            "$gdxout c.gdx\n$unload e\n$gdxout\nexecute_unload 'r.gdx', e;")
                        for name in ("c.gdx", "r.gdx"):
                            with GdxFile(self.path(name)) as gdx:
                                self.assertEqual(gdx.symbols["e"].subtype, wanted, name)
        self.run_gams("Equation e(*);\nexecute_load 'g.gdx', e; execute_load 'l.gdx', e; execute_unload 'r.gdx', e;")
        with GdxFile(self.path("r.gdx")) as gdx:
            self.assertEqual(gdx.symbols["e"].subtype, "l")

    NESTED = ("Set i / a, b /{f}; Set ij(i,i){f0}; Set sub(ij){f1}; Set deep(sub,i){f2};\n"
              "Parameter p(sub), q(deep,*); Positive Variable x(deep); Equation e(sub);\n")

    def test_nested_domains_round_trip(self):
        empty = self.NESTED.format(f="", f0="", f1="", f2="")
        full = self.NESTED.format(f="", f0=" / a.b /", f1=" / a.b /", f2=" / a.b.a /")
        data = ("p('a','b') = 2; q('a','b','a','z') = 3; x.l('a','b','a') = 4; x.up('a','b','a') = 5;\n"
                "Equation e; e(sub).. 0 =e= 0;\n")
        dims = {"i": 1, "ij": 2, "sub": 2, "deep": 3, "p": 2, "q": 4, "x": 3, "e": 2}
        names = ", ".join(dims)
        for populated, source in ((False, empty), (True, full + data.partition("\n")[0])):
            for fmt in self.FORMATS:
                self.run_gams(f"{source}\nexecute_unload 'x.{fmt}'; execute_unload 'only.{fmt}', p, q, x, e;")
                loads = [f"execute_loaddc 'x.{fmt}', {names};",
                         f"execute_loaddc 'x.{fmt}', e, x, q, p, deep, sub, ij, i;", f"execute_load 'only.{fmt}', p, q, x, e;",
                         f"\n$gdxin x.{fmt}\n$loaddcr e x q p deep sub ij i\n$gdxin\n"]
                programs = [source + "\n" + load for load in loads]
                programs += ["Set known / a, b, z /;\n" + empty.replace(" / a, b /", "") + load for load in loads[:2] + loads[3:]]
                for program in programs:
                    with self.subTest(populated=populated, fmt=fmt, program=program):
                        if populated and program.startswith(full) and "execute_loaddc" in program:
                            with self.assertRaisesRegex(OpenGAMSError, "domain of"):
                                self.run_gams(program)
                            continue
                        ctx = self.run_gams(program + "\nexecute_unload 'o.gdx';")
                        with GdxFile(self.path("o.gdx")) as gdx:
                            symbols = gdx.load_all()
                        symbols.pop("known", None)
                        self.assertEqual({n: s.dim for n, s in symbols.items()}, {n: dims[n] for n in symbols})
                        self.assertEqual(len(symbols), 8)
                        self.assertEqual(ctx.log, [])
                        if populated:
                            self.assertEqual(symbols["p"].records, {("a", "b"): 2.0})
                            self.assertEqual(symbols["q"].records, {("a", "b", "a", "z"): 3.0})
                            self.assertEqual(symbols["x"].records[("a", "b", "a")][:4], (4.0, 0.0, 0.0, 5.0))

    def test_audited_nested_program(self):
        for fmt in self.FORMATS:
            with self.subTest(fmt=fmt):
                ctx = self.run_gams("Set i / a /, ij(i,i), sub(ij);\nParameter p(sub);\n"
                                    f"execute_unload 'x.{fmt}';\nexecute_load 'x.{fmt}', p;\n")
                self.assertEqual(ctx.params["p"].values, {})

    def test_nested_domain_of_a_set_sized_by_the_same_load(self):
        self.run_gams("Set ij(*,*); Parameter p(*,*); execute_unload 'x.gdx', ij, p;")
        self.run_gams("Set ij, sub(ij); Parameter p(sub); execute_load 'x.gdx', p, ij; execute_unload 'o.gdx';")
        with GdxFile(self.path("o.gdx")) as gdx:
            self.assertEqual([gdx.symbols[n].dim for n in ("ij", "sub", "p")], [2, 2, 2])

    def test_long_chain_and_hostile_domains(self):
        chain = "Set s0(*,*)" + "".join(f", s{n}(s{n - 1})" for n in range(1, 1100)) + "; Parameter p(s1099);"
        for fmt in self.FORMATS:
            self.run_gams(f"{chain}\nexecute_unload 'x.{fmt}'; execute_load 'x.{fmt}', p;\nexecute_load 'x.{fmt}';")
        sets = {"a": ["b"], "b": ["a"]}
        bomb = {"t0": ["*"], **{f"t{n}": [f"t{n - 1}"] * 2 for n in range(1, 60)}}
        for domains, top, message in ((sets, "a", "is circular"), (bomb, "t59", "more than 20 index positions")):
            Path(self.path("h.ogdx.json")).write_text(json.dumps({
                "sets": {name: {"domain": domain, "elements": []} for name, domain in domains.items()},
                "parameters": {"p": {"domain": [top], "values": [{"key": ["x"], "value": 1}]}}}))
            with self.subTest(top=top):
                self.assertIn(message, self.runtime("execute_load 'h.ogdx.json';")[1])

    def test_direct_ogdx_load_with_a_bad_domain_changes_nothing(self):
        path = Path(self.path("bad.ogdx.json"))
        circular = {"a": {"domain": ["b"], "elements": []}, "b": {"domain": ["a"], "elements": []}}
        filled = {name: {**data, "elements": [["x"]]} for name, data in circular.items()}
        double = {"t0": over("*"), **{f"t{n}": over(f"t{n - 1}", f"t{n - 1}") for n in range(1, 60)}}
        good = {"i": {"domain": ["*"], "elements": [["new"]]}}
        value = {"values": [{"key": ["new"], "value": 1}]}
        cases = {
            "existing set over a circle": {"sets": {**good, **circular, "ij": over("a")}},
            "existing set in the circle": {"sets": {**good, "ij": over("b"), "b": over("ij")}},
            "circle with elements": {"sets": {**good, **filled}},
            "self": {"sets": {**good, "s": over("s")}},
            "doubling": {"sets": {**good, **double}},
            "parameter": {"sets": {**good, **circular}, "parameters": {"p": {"domain": ["i"], **value}, "q": over("a", entry="values")}},
            "variable": {"sets": {**good, **circular}, "variables": {"x": {**over("a", entry="records"), "type": "free"}}},
            "equation": {"sets": {**good, **circular}, "equations": {"e": {"domain": ["a"], "records": []}}},
        }
        source = ("Set i / old /, ij / old.old 'text' /; Parameter p(i) / old eps /; Variable x(i); x.l(i) = 3;\n"
                  "Equation e(i); e(i).. x(i) =g= 1;")
        for name, payload in cases.items():
            with self.subTest(name=name):
                path.write_text(json.dumps(payload))
                ctx = self.run_gams(source)
                before = snapshot(ctx)
                with self.assertRaisesRegex(OpenGAMSError, "is circular|more than 20 index positions"):
                    load_ogdx(ctx, path)
                self.assertEqual(snapshot(ctx), before)

    def test_direct_ogdx_load_with_an_oversized_domain_changes_nothing(self):
        path = Path(self.path("big.ogdx.json"))
        source = ("Set i / old /, ij(i,i) / old.old /, s / old /; Parameter p(i) / old 5 /; Variable x(i); x.l(i) = 3;\n"
                  "Equation e(i); e(i).. x(i) =g= 1;")
        new_i = {"i": {"domain": ["*"], "elements": [["new"]]}}
        new_ij = {**new_i, "ij": {"domain": ["i", "i"], "elements": [["new", "new"]]}}
        empty_ij = {**new_i, "ij": {"domain": ["i", "i"], "elements": []}}

        def payload(section, name, domain, sets):
            data = {"sets": dict(sets)}
            data.setdefault(section, {})[name] = over(*domain, entry={"sets": "elements", "parameters": "values"}.get(section, "records"))
            if section == "variables":
                data[section][name]["type"] = "free"
            return data

        def attempt(data):
            path.write_text(json.dumps(data))
            ctx = self.run_gams(source)
            before = snapshot(ctx)
            with self.assertRaisesRegex(OpenGAMSError, r"more than 20 index positions|has 1 dimension\(s\)"):
                load_ogdx(ctx, path)
            self.assertEqual(snapshot(ctx), before)

        symbols = (("sets", "s", "t"), ("parameters", "p", "q"), ("variables", "x", "y"), ("equations", "e", "f"))
        for section, old, new in symbols:
            for name in (old, new):
                for sets in (new_i, new_ij, empty_ij):  # ij only in the model, filled, empty
                    with self.subTest(section=section, name=name, sets=list(sets)):
                        attempt(payload(section, name, ["ij"] * 11, sets))
            with self.subTest(section=section, stars=21):
                attempt(payload(section, new, ["*"] * 21, new_i))
            path.write_text(json.dumps(payload(section, new, ["ij"] * 10, new_ij)))  # 20 positions are fine
            ctx = self.run_gams(source)
            load_ogdx(ctx, path)
            table = {"sets": ctx.sets, "parameters": ctx.params, "variables": ctx.vars, "equations": ctx.eqs}[section]
            self.assertEqual(ctx.dimension(table[new].domain), 20)
        with self.subTest(elements=21):
            attempt({"sets": {**new_i, "t": {"domain": [], "elements": [["a"] * 21]}}})

    def test_many_chained_sets_load_in_linear_time(self):
        sets = {"s0": over("*", "*"), **{f"s{n}": over(f"s{n - 1}") for n in range(1, 20_000)}}
        Path(self.path("long.ogdx.json")).write_text(json.dumps({"sets": dict(reversed(sets.items()))}))
        start = time.perf_counter()
        load_ogdx(self.run_gams("Set s19999;"), self.path("long.ogdx.json"))
        self.assertLess(time.perf_counter() - start, 5)  # a walk per set would take minutes

    def test_equation_over_a_long_chain_of_sets(self):
        depth = 1100
        chain = "Set i / a /, j / b /, s0(i,j)" + "".join(f", s{n}(s{n - 1})" for n in range(1, depth)) + ";\n"
        top = f"s{depth - 1}"
        ctx = self.run_gams(f"{chain}Equation e({top});\ne(i,j).. 0 =e= 0;\n")
        self.assertEqual(ctx.eqs["e"].domain, [top])
        with self.assertRaisesRegex(EvaluationError, "Domain violation for 'e'"):
            self.run_gams(f"{chain}Equation e({top});\ne(j,i).. 0 =e= 0;\n")
        fill = "".join(f"s{n}('a','b') = yes;\n" for n in range(depth))
        ctx = self.run_gams(f"{chain}{fill}Parameter p({top}), n; p('a','b') = 2;\n"
                            f"n = sum({top}(i,j), p(i,j));\nVariable z; Equation e({top}); e({top}).. z =g= p({top});\n")
        self.assertEqual(ctx.params["n"].get(()), 2)

    def test_alias_of_a_multidimensional_set(self):
        for data in ("", " / a.a /"):
            self.run_gams(f"Set i / a /, ij(i,i){data}; Alias (ij, k); Parameter p(k); execute_unload 'x.gdx';")
            with self.subTest(data=data), GdxFile(self.path("x.gdx")) as gdx:
                self.assertEqual([(gdx.symbols["k"].alias_of, gdx.symbols[n].dim) for n in ("k", "p")], [("ij", 2)] * 2)
                self.assertEqual(gdx.symbols["p"].domain, ["*", "*"])
            ctx = self.run_gams("Set known / a /, i, k(i,i); execute_loaddc 'x.gdx', i, k;")
            self.assertEqual(len(ctx.sets["k"].elements), int(bool(data)))

    def test_definition_decides_the_equation_type(self):
        write_gdx(self.path("e.gdx"), [GdxSymbol("e", "equ", subtype="g")])
        self.run_gams("Variable x; Equation e;\n$gdxin e.gdx\n$load e\n$gdxin\ne.. x =l= 1;\n"
                      "execute_load 'e.gdx', e; execute_unload 'out.gdx', e;")
        with GdxFile(self.path("out.gdx")) as gdx:
            self.assertEqual(gdx.symbols["e"].subtype, "l")

    def test_bad_equation_type_in_ogdx(self):
        Path(self.path("b.ogdx.json")).write_text('{"equations": {"e": {"type": "q", "domain": [], "records": []}}}')
        self.assertIn("invalid equation type", self.runtime("execute_load 'b.ogdx.json';")[1])

    def test_empty_symbols_keep_their_dimension(self):
        for fmt in self.FORMATS:
            for dim in (1, 2, 3):
                stars = ",".join("*" * dim)
                name = self.write(f"Set ij({stars}); Parameter p({stars});", fmt)
                for load in (f"Set ij; execute_load '{name}', ij;", f"Set ij({stars}); execute_load '{name}', ij;",
                             f"Set ij;\n$gdxin {name}\n$load ij\n$gdxout c.gdx\n$unload ij\n$gdxout\n",
                             f"Set ij;\n$gdxin {name}\n$load ij\n$gdxin\nexecute_loaddc '{name}', ij;"):
                    with self.subTest(fmt=fmt, dim=dim, load=load):
                        self.run_gams(load + "\nexecute_unload 'out.gdx', ij; execute_unload 'out.ogdx.json', ij;")
                        self.run_gams("Set ij; execute_load 'out.ogdx.json', ij; execute_unload 'again.gdx';")
                        for out in ["out.gdx", "again.gdx"] + ["c.gdx"] * ("$unload" in load):
                            with GdxFile(self.path(out)) as gdx:
                                self.assertEqual(gdx.symbols["ij"].dim, dim, out)
                with self.subTest(fmt=fmt, dim=dim, symbol="parameter"):
                    ctx = self.run_gams(f"Parameter p;\n$gdxin {name}\n$load p\n")
                    self.assertEqual(ctx.params["p"].domain, ["*"] * dim)

    def test_loaded_dimension_is_enforced_and_refined(self):
        name = self.write("Set ij(*,*);", "gdx")
        head = f"Set ij;\n$gdxin {name}\n$load ij\n$gdxin\n"
        with self.assertRaisesRegex(EvaluationError, "arity"):
            self.run_gams(head + "ij('a') = yes;")
        self.assertEqual(self.run_gams(head + "Set i / a /; Set ij(i,i);").sets["ij"].domain, ["i", "i"])
        self.run_gams("Set i / a /, ij(i,i), sub(ij); execute_unload 'sub.gdx', sub;")  # empty, over a 2-D set
        with GdxFile(self.path("sub.gdx")) as gdx:
            self.assertEqual(gdx.symbols["sub"].dim, 2)


class ExecuteTests(DataCase):
    def test_refused_by_default_and_in_studio(self):
        marker = self.path("marker")
        for src in (f"execute 'echo x > {marker}';", f"embeddedCode Python:\nopen(r'{marker}','w')\nendEmbeddedCode\n",
                    "execute 'gdxxrw i=a.xlsx o=b.gdx';"):
            with self.subTest(src=src):
                with self.assertRaisesRegex(EvaluationError, "--allow-exec"):
                    self.run_gams(src)
                with self.assertRaisesRegex(OpenGAMSError, "--allow-exec|restricted"):
                    self.run_gams(src, allow_exec=True, allow_file_io=False)
                for handler in (handle_run_request, handle_export_request):
                    status, _ = handler({"source": src, "format": "json", "allow_exec": True})
                    self.assertGreaterEqual(status, 400)
                self.assertFalse(os.path.exists(marker))

    def test_studio_reads_and_writes_no_data_files(self):
        for src in (f"$gdxin {self.path('data.gdx')}\n", f"$gdxout {self.path('o.gdx')}\n",
                    f"Scalar s; execute_load '{self.path('data.gdx')}', s;",
                    f"Scalar s / 1 /; execute_unload '{self.path('o.gdx')}', s;",
                    "$onembeddedcode Python:\n$offembeddedcode\n", "$call gdxxrw i=a.xlsx\n"):
            with self.subTest(src=src):
                self.assertGreaterEqual(handle_run_request({"source": src})[0], 400)
        self.assertFalse(os.path.exists(self.path("o.gdx")))

    def test_check_only_runs_nothing(self):
        from opengams.lang.runtime import GAMSRuntime

        runtime = GAMSRuntime(base_dir=self.dir, allow_exec=True, check_only=True)
        runtime.run_source("execute 'echo x > a';\nembeddedCode Python:\nopen('b','w')\nendEmbeddedCode\n"
                           "Scalar s / 1 /; execute_unload 'c.gdx', s;")
        self.assertEqual(os.listdir(self.dir), ["data.gdx"])

    @posix
    def test_lp_export_carries_out_what_the_model_needs(self):
        model = "Free Variable z; Equation e; e.. z =e= s; Model m / all /; Solve m minimizing z using lp;\n"
        for name, steps in (
            ("execute", "execute 'cp seven.gdx s.gdx';\nexecute_load 's.gdx', s;\n"),
            ("embedded", "embeddedCode Python:\ngams.set('s', 7)\nendEmbeddedCode s;\n"),
            ("unload", "Scalar t / 7 /;\nexecute_unload 's.gdx', t=s;\nexecute_load 's.gdx', s;\n"),
        ):
            with self.subTest(name=name):
                write_gdx(self.path("seven.gdx"), [GdxSymbol("s", "par", records={(): 7.0})])
                write_gdx(self.path("s.gdx"), [GdxSymbol("s", "par", records={(): 1.0})])
                Path(self.path("m.gms")).write_text(f"Scalar s / 0 /;\n{steps}{model}")
                out = self.path("m.lp")
                self.assertEqual(cli_main(["export", self.path("m.gms"), "--format", "lp", "--allow-exec", "-o", out]), 0)
                self.assertRegex(Path(out).read_text(), r"= 7\b")

    @posix
    def test_execute_and_errorlevel(self):
        ctx = self.run_gams(
            "$setenv MODE on\nScalar a, b;\nexecute 'echo $MODE > made.txt';\na = errorlevel;\n"
            "execute 'exit 3';\nb = errorlevel;\nexecute 'echo hello';\n", allow_exec=True)
        self.assertEqual(Path(self.path("made.txt")).read_text(), "on\n")
        self.assertEqual([ctx.params[p].get(()) for p in "ab"], [0, 3])
        self.assertEqual(ctx.log, ["hello"])
        with self.assertRaisesRegex(EvaluationError, "return code 3"):
            self.run_gams("execute.checkErrorLevel 'exit 3';", allow_exec=True)

    @unittest.skipUnless(HAS_OPENPYXL, "openpyxl is not installed")
    def test_gdxxrw_in_call_and_execute(self):
        ctx = self.run_gams(
            "Set i / Aa, Bb /; Parameter p(i,*) / Aa.x 1.5, Bb.y 2 /;\nexecute_unload 'p.gdx', p;\n"
            "$onecho > how.txt\npar=p rng=Data!B2 rdim=1 cdim=1\n$offecho\n"
            "execute 'GDXXRW.EXE i=p.gdx o=p.xlsx @how.txt';\n", allow_exec=True)
        self.assertIn("gdxxrw", " ".join(ctx.log).lower())
        ctx = self.run_gams(
            "Parameter p(*,*);\n$call 'gdxxrw.exe input=\"p.xlsx\" output=back.gdx par=p rng=Data!B2 rdim=1 cdim=1'\n"
            "$gdxin back.gdx\n$loaddc p\n$gdxin\n$if errorlevel 1 $abort failed\n", allow_exec=True)
        self.assertEqual(ctx.params["p"].values, {("aa", "x"): 1.5, ("bb", "y"): 2.0})

    @unittest.skipIf(HAS_OPENPYXL, "openpyxl is installed")
    def test_missing_openpyxl_is_named(self):
        Path(self.path("p.xlsx")).write_bytes(b"")
        with self.assertRaisesRegex(LexError, r'pip install "opengams\[excel\]"'):
            self.pp("$call gdxxrw i=p.xlsx o=p.gdx par=p rng=A1\n", allow_exec=True)


class EmbeddedCodeTests(DataCase):
    def test_compile_time_reads_and_writes_symbols(self):
        ctx = self.run_gams(
            "Set i; Set tag(*), pair(*,i); Scalar big;\n$gdxin data.gdx\n$load i\n$gdxin\n"
            "$onEmbeddedCode Python:\n  labels = gams.get('i')\n  gams.set('tag', ['c-' + s for s in labels])\n"
            "  gams.set('pair', [('c-' + s, s) for s in labels])\n  gams.set('big', [len(list(labels))])\n"
            "$offEmbeddedCode tag pair, big\n$eval n card(tag)\nScalar n / %n% /;\n", allow_exec=True)
        self.assertEqual(ctx.sets["tag"].members_1d(), ["c-seattle", "c-topeka", "c-chicago"])
        self.assertIn(("c-topeka", "topeka"), ctx.sets["pair"].element_set)
        self.assertEqual([ctx.params[p].get(()) for p in ("big", "n")], [3, 3])

    def test_labels_keep_their_spelling(self):
        pre = self.pp("Set r / GHA, Usa /;\n$onEmbeddedCode Python:\ngams.printLog(','.join(gams.get('r')))\n"
                      "$offEmbeddedCode\n", allow_exec=True)
        self.assertEqual(pre.log, ["GHA,Usa"])
        pre = self.pp("$onEmbeddedCode Python:\ngams.printLog(gams.wdir)\n$offEmbeddedCode\n$log %gams.wdir%\n",
                      allow_exec=True)
        self.assertEqual(pre.log[0], pre.log[1])

    def test_environment_reaches_directives_but_not_the_process(self):
        before = dict(os.environ)
        src = (
            "$onEmbeddedCode Python:\nimport os\nos.environ['OG_nutcont'] = 'on'\nos.environ['OG_Two'] = 'a'\n"
            "$offEmbeddedCode\n$ifi '%sysenv.OG_nutCont%'=='on' x=1;\n$if setenv OG_two y=1;\n"
        )
        self.assertEqual(self.code(src, allow_exec=True), ["x=1;", "y=1;"])
        self.assertEqual(dict(os.environ), before)

    def test_exact_case_has_priority(self):
        src = "$setenv Og_X lower\n$setenv OG_X upper\n$log %sysenv.Og_X% %sysenv.OG_X% %sysenv.og_x%\n"
        self.assertEqual(self.pp(src).log, ["lower upper upper"])
        self.assertEqual(self.pp("$setenv og_y 1\n$setenv OG_Y 2\n$dropenv OG_Y\n$if setenv OG_Y $log no\n").log, [])

    def test_domains_and_multi_apply_to_outputs(self):
        head = "Set i / a, b /, s(i);\n"
        block = "$onEmbeddedCode Python:\ngams.set('s', ['a', 'zz'])\n$offEmbeddedCode s\n"
        self.assertEqual(self.run_gams(head + block, allow_exec=True).sets["s"].members_1d(), ["a"])
        with self.assertRaisesRegex(LexError, "Domain violation"):
            self.pp(head + "$offfiltered\n" + block, allow_exec=True)
        with self.assertRaisesRegex(LexError, "already has data"):
            self.pp(head + block + block, allow_exec=True)

    def test_error_lines(self):
        src = "x\n\n$onEmbeddedCode Python:\na = 1\nb = 1 / 0\n$offEmbeddedCode\n"
        with self.assertRaisesRegex(LexError, "ZeroDivisionError") as err:
            self.pp(src, filename="m.gms", allow_exec=True)
        self.assertEqual((err.exception.file, err.exception.line), ("m.gms", 5))
        with self.assertRaisesRegex(EvaluationError, "ZeroDivisionError") as err:
            self.run_gams("$onecho > z.txt\n$offecho\n\nembeddedCode Python:\na = 1\nb = 1 / 0\nendEmbeddedCode\n",
                          filename="m.gms", allow_exec=True)
        self.assertEqual((err.exception.file, err.exception.line), ("m.gms", 6))

    def test_connect_and_other_languages(self):
        for src in ("$onEmbeddedCode Connect:\n- SQLReader:\n$offEmbeddedCode\n",
                    "embeddedCode Connect:\n- SQLReader:\nendEmbeddedCode\n",
                    "$onEmbeddedCode Python:\nfrom gams.magic import x\n$offEmbeddedCode\n"):
            with self.subTest(src=src), self.assertRaisesRegex(NotSupportedError, "not supported|only parts") as err:
                self.run_gams(src, allow_exec=True, filename="m.gms")
            self.assertEqual(err.exception.file, "m.gms")

    def test_runtime_block(self):
        ctx = self.run_gams(
            "Set i / Aa, Bb /; Parameter p(i), q(i); Scalar n / 2 /, after;\np('aa') = 4; p('bb') = eps;\n"
            "if(n = 2,\n  embeddedCode Python:\n    r = [(k, v * 2) for k, v in gams.get('p') if k == 'Aa']\n"
            "    keep = 5\n    gams.set('q', r + [('zz', 1.0)])\n  pauseEmbeddedCode q\n);\nn = q('aa');\n"
            "continueEmbeddedCode:\ngams.set('after', keep + list(gams.get('n'))[0])\nendEmbeddedCode after;\n",
            allow_exec=True)
        self.assertEqual(ctx.params["q"].values, {("aa",): 8.0})
        self.assertEqual(ctx.params["after"].get(()), 13)
        with self.assertRaisesRegex(EvaluationError, "without a preceding"):
            self.run_gams("continueEmbeddedCode:\nx = 1\nendEmbeddedCode\n", allow_exec=True)

    def test_runtime_environment_reaches_execute(self):
        src = "embeddedCode Python:\nimport os\nos.environ['OG_M'] = 'v1'\nendEmbeddedCode\nexecute 'echo $OG_M > m.txt';\n"
        if os.name != "nt":
            self.run_gams(src, allow_exec=True)
            self.assertEqual(Path(self.path("m.txt")).read_text(), "v1\n")
        self.assertNotIn("OG_M", os.environ)

    def test_database_view_at_compile_time(self):
        src = (
            "Set i 'cities' / a /; Alias (i, ii); Parameter p(i); Variable x(i); Equation e(i) 'bal';\nModel m / all /;\n"
            "$onEmbeddedCode Python:\nkinds = {GamsSet: 'S', GamsParameter: 'P', GamsVariable: 'V', GamsEquation: 'E'}\n"
            "for s in gams.db:\n    gams.printLog(s.name + kinds.get(type(s), '?') + s.text)\n$offEmbeddedCode\n"
        )
        log = self.pp(src, allow_exec=True).log
        for expected in ("iScities", "pP", "xV", "eEbal"):
            self.assertIn(expected, log)

    def test_unknown_output(self):
        with self.assertRaises(LexError):
            self.pp("Set a;\n$onEmbeddedCode Python:\npass\n$offEmbeddedCode a\n", allow_exec=True)
        with self.assertRaises(LexError):
            self.pp("$onEmbeddedCode Python:\ngams.set('zz', ['a'])\n$offEmbeddedCode zz\n", allow_exec=True)

    def python(self, *parts, base=""):
        """A program of GAMS text and of embedded code: ("c", code) at compile time, ("x", code) at execution time."""
        frames = {"c": "$onEmbeddedCode Python:\n%s\n$offEmbeddedCode\n", "x": "embeddedCode Python:\n%s\nendEmbeddedCode\n"}
        return base + "".join(part if isinstance(part, str) else frames[part[0]] % part[1] for part in parts)

    def test_sections_share_names(self):
        helpers = (
            "import math as m\nn = 2\n"
            "class Writer:\n    def save(self): gams.set('r', [n])\n    def read(self): return list(gams.get('q'))[0]\n"
            "def make(k):\n    return lambda: k + n + Writer().read()\nkept = [make(10), make(20)]")
        ctx = self.run_gams(self.python(
            "Scalar r /1/, q /3/, s;\n", ("c", helpers), "q = 4;\n", ("x", "n = 7\nWriter().save()"),
            ("x", "n += 1\ngams.set('s', [kept[1]() + m.floor(1.5)])")), allow_exec=True)
        self.assertEqual((ctx.params["r"].get(()), ctx.params["s"].get(())), (7, 33))

    def test_section_sets_its_names_anew(self):
        ctx = self.run_gams(self.python("Scalar r;\n", ("x", "gams = KeyFormat = 5"), (
            "x", "gams.set('r', [len(gams.get('r', keyFormat=KeyFormat.SKIP))])")), allow_exec=True)
        self.assertEqual(ctx.params["r"].get(()), 1)
        ctx = self.run_gams(  # a paused section keeps its gams object, whatever runs in between
            "Scalar r;\nembeddedCode Python:\ngams.mine = n = 1\npauseEmbeddedCode\nembeddedCode Python:\nn = 5\nendEmbeddedCode\n"
            "continueEmbeddedCode:\ngams.set('r', [gams.mine + n])\nendEmbeddedCode\n", allow_exec=True)
        self.assertEqual(ctx.params["r"].get(()), 6)

    def test_gams_object_of_an_ended_section(self):
        for keep, use in (("old = gams", "old.set('r', [3])"), ("old = gams.set", "old('r', [3])"),
                          ("old = gams.db['r']", "old.first_record()"), ("def f(g=gams): return g.get('r')", "f()")):
            with self.subTest(use), self.assertRaisesRegex(EvaluationError, "section that has ended"):
                self.run_gams(self.python("Scalar r /1/;\n", ("c", keep), ("x", use)), allow_exec=True)

    def test_jobs_do_not_share_names(self):
        src = self.python("Scalar r, q;\n", ("c", "n = 1"), ("x", "gams.set('q', ['late' in globals()])\nlate = 1\n%s"))
        program = parse_gams(src % "n += 1\ngams.set('r', [n])", allow_exec=True)
        ctx = GAMSRuntime(allow_exec=True)._run_program(program)
        self.assertEqual((ctx.params["r"].get(()), ctx.params["q"].get(())), (2, 0))
        with self.assertRaisesRegex(EvaluationError, "'n' was defined at compile time.*Parse the source again"):
            GAMSRuntime(allow_exec=True)._run_program(program)
        program = parse_gams(src % "", allow_exec=True)
        for again in (program, program, copy.deepcopy(program)):
            self.assertEqual(GAMSRuntime(allow_exec=True)._run_program(again).params["q"].get(()), 0)

        results = {}

        def job(n):
            loop = "Set t / 1*10 /; Scalar r;\nloop(t,\n%s);" % self.python(("x", "k += 1\ngams.set('r', [get()])"))
            ctx = run_gams(self.python(("c", f"k = {n}\ndef get(): return k")) + loop, allow_exec=True)
            results[n] = ctx.params["r"].get(())

        threads = [threading.Thread(target=job, args=(n,)) for n in (100, 200, 300, 400)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, {n: n + 10 for n in (100, 200, 300, 400)})

    def test_first_record_gives_the_dimension(self):
        five = "1, 0, 0, 10, 1"
        for word, record, keys in (
            ("Set", "'a'", [("a",)]), ("Set", "('a',)", [("a",)]), ("Set", "('a', 'b')", [("a", "b")]),
            ("Set", "('a', 'b', ('text',))", [("a", "b")]), ("Set", "(('a', 'b'), 'text')", [("a", "b")]),
            ("Set", "(('a',), 'text')", [("a",)]),
            ("Parameter", "3", [()]), ("Parameter", "(3,)", [()]), ("Parameter", "('a', 'b', 3)", [("a", "b")]),
            ("Parameter", "('a', (3,))", [("a",)]), ("Parameter", "(('a', 'b'), 3)", [("a", "b")]),
            ("Variable", f"({five})", [()]), ("Variable", f"('a', {five})", [("a",)]),
            ("Variable", f"('a', 'b', ({five}))", [("a", "b")]), ("Variable", f"(('a', 'b'), {five})", [("a", "b")]),
        ):
            for when in "cx":
                with self.subTest(word=word, record=record, when=when):
                    ctx = self.run_gams(self.python(
                        f"Set u / a, b /;\n{word} s;\n", (when, f"gams.set('s', [{record}])")), allow_exec=True)
                    found = {"Set": lambda: ctx.sets["s"].elements, "Parameter": lambda: ctx.params["s"].values,
                             "Variable": lambda: ctx.vars["s"].level}[word]()
                    self.assertEqual(list(found), keys)
        ctx = self.run_gams(self.python("Set m / a.b /, s, t;\n", (
            "c", "gams.set('s', gams.db['m'])\ngams.set('t', [('a', 'text')], dimension=1)")), allow_exec=True)
        self.assertEqual((ctx.sets["s"].elements, ctx.sets["t"].element_descs), ([("a", "b")], {("a",): "text"}))

    def test_known_dimension_stays(self):
        """A flat pair is a label with its text wherever the program shows that the set has one dimension."""
        write, empty = "gams.set('s', [('a', 'b')])", "gams.set('s', [])"
        labels = "Set u / a, b /; Alias (u, v); Parameter one(*) / a 1 /, r;\n"
        for parts in (
            ("Set s / a /;\ns(u) = no;\n", ("x", write)), ("Set s / a /;\n$clear s\n", ("c", write)),
            ("Set s / a /;\noption clear = s;\n", ("x", write)), ("Set s; Parameter p(s);\n", ("c", write)),
            ("Set s;\ns('b') = no;\n", ("c", write)), ("Set s;\n", ("x", write), "r = sum(u$s(u), 1);\n"),
            ("Set s;\n", ("x", write), "r = sum(s, one(s));\n"), ("Set s;\n", ("c", empty), ("c", write)),
            ("Set s;\n", ("x", empty), ("x", write)), ("Set s;\n", ("x", f"{empty}\n{write}")),
            ("Set s;\n", ("x", "gams.set('s', ['a'])"), "option clear = s;\n", ("x", write)),
            ("Set s;\noption s < one; option clear = s;\n", ("x", write)),
        ):
            with self.subTest(parts):
                ctx = self.run_gams(self.python(*parts, base=labels), allow_exec=True)
                self.assertEqual(ctx.sets["s"].element_descs, {("a",): "b"})
        for parts in (("Set s / b.a /;\n$clear s\n", ("c", write)), ("Set s;\n", ("x", write), "r = sum((u,v)$s(u,v), 1);\n"),
                      ("Set s / #u.#v /;\noption clear = s;\n", ("x", write))):
            with self.subTest(parts):
                self.assertEqual(self.run_gams(self.python(*parts, base=labels), allow_exec=True).sets["s"].elements, [("a", "b")])
        src = self.python("Set s;\n", ("x", "gams.set('r', [gams.db['s'].dimension])"), "display$sum(s(u,v), 1) r;\n", base=labels)
        ctx = self.run_gams(src, allow_exec=True)
        self.assertEqual(ctx.params["r"].get(()), 2)
        write = "gams.set('p', [('a', 1)])"
        for parts in (("Parameter p / 0 /;\n$onMultiR\n", ("c", write)), ("Parameter p; p = 0;\n", ("x", write)),
                      ("Parameter p;\n", ("c", "gams.set('p', [])"), ("c", write)), ("Parameter p;\n", ("x", write), "r = p;\n")):
            with self.subTest(parts), self.assertRaisesRegex(OpenGAMSError, "needs 1 numeric value"):
                self.run_gams(self.python(*parts, base=labels), allow_exec=True)

    def test_given_dimension_takes_known_labels(self):
        one = ("x", "gams.set('s', ['new'], dimension=1)")
        for parts in (("Set s;\n", one), ("Set s(*);\n", one),
                      ("Set s;\n", ("x", "gams.set('s', [], dimension=1)"), ("x", "gams.set('s', ['new'])"))):
            with self.subTest(parts), self.assertRaisesRegex(OpenGAMSError, "no label 'new'"):
                self.run_gams(self.python(*parts), allow_exec=True)

    def test_new_dimension_takes_known_labels(self):
        table = "Table t(*,*)\n    B   c\na       2;\nParameter p;\n"  # nothing stands under B
        ctx = self.run_gams(self.python(table, ("x", "gams.set('p', [('b', 7)])")), allow_exec=True)
        self.assertEqual(ctx.params["p"].values, {("b",): 7})
        for parts in (("Parameter p;\n", ("x", "gams.set('p', [('fresh', 7)])")),
                      ("Set p;\n", ("x", "gams.set('p', [('u', 'fresh')])")),
                      ("Set i / a /; Parameter p;\n", ("x", "gams.set('p', [('a', 7)])"), ("x", "gams.set('p', [('fresh', 7)])"))):
            with self.subTest(parts), self.assertRaisesRegex(EvaluationError, "the program has no label"):
                self.run_gams(self.python(*parts), allow_exec=True)
        ctx = self.run_gams(self.python("Set s; Parameter q(*);\n", (
            "x", "gams.set('s', ['fresh'])\ngams.set('q', [('new', 7)])")), allow_exec=True)  # as before
        self.assertEqual((ctx.sets["s"].elements, ctx.params["q"].values), ([("fresh",)], {("new",): 7}))
        if RUST:  # new in the Rust engine; UG_EmbeddedCode, gams.set: "The attempt will result in an execution error"
            self.assertRegex("\n".join(ctx.log), "did not have: 'fresh', 'new'. GAMS adds none at execution time")


class CaseFallbackTests(DataCase):
    def test_names_differing_in_case(self):
        os.makedirs(self.path("inc", "shockFiles"))
        Path(self.path("inc", "shockFiles", "None.inc")).write_text("x=1;\n")
        self.assertEqual(self.code("$include inc/shockfiles/none.inc\n"), ["x=1;"])
        self.assertEqual(self.code("$include INC\\SHOCKFILES\\NONE.inc\n"), ["x=1;"])
        self.assertEqual(self.code("$if exist Inc/shockfiles/none.INC y=1;\n$if dexist inc/ShockFiles z=1;\n"),
                         ["y=1;", "z=1;"])
        src = "Scalar s;\n$gdxin DATA.gdx\n$load s\n$gdxin\nexecute_load 'Data.GDX', s;"
        self.assertEqual(self.run_gams(src).params["s"].get(()), 7)

    def test_exact_name_wins_and_ambiguity_is_no_match(self):
        folder = self.path("c")
        os.makedirs(folder)
        for name in ("ab", "AB"):
            Path(folder, name).write_text(name)
        if len(os.listdir(folder)) < 2:
            self.skipTest("file system ignores case")
        self.assertEqual(ignore_case(os.path.join(folder, "AB")), os.path.join(folder, "AB"))
        with self.assertLogs("opengams.lang.external", "WARNING"):
            self.assertIsNone(ignore_case(os.path.join(folder, "Ab")))

    @posix
    def test_shell_commands(self):
        os.makedirs(self.path("dat"))
        Path(self.path("dat", "BridgeFile.txt")).write_text("b")
        for command in ('cp "dat/Bridgefile.txt" out1.txt', "cp Dat/bridgefile.txt out1.txt", "cp dat/bridge*.txt out1.txt"):
            with self.subTest(command=command):
                fixed = fix_case(command, self.dir)
                self.assertEqual(fixed.lower(), command.lower())
                if "*" not in command:
                    self.pp(f"$call {command}\n$if errorlevel 1 $abort failed\n", allow_exec=True)
                    self.assertEqual(Path(self.path("out1.txt")).read_text(), "b")
        self.assertEqual(fix_case("cp nowhere/x new/y", self.dir), "cp nowhere/x new/y")


MANAGE_WB = os.environ.get("OPENGAMS_MANAGE_WB_DIR")


@unittest.skipUnless(MANAGE_WB and HAS_OPENPYXL, "needs OPENGAMS_MANAGE_WB_DIR and openpyxl")
class ManageWBCompileGate(unittest.TestCase):
    """The compile phase of both programs, with GDX, Excel, embedded Python and $call carried out."""

    BASELINE = ["RegGtapName=GHA", "bridgeFile=BaseBridge_GHA_GTAP_9", "lastYear=2100", "lastSimYear=2050",
                "shk_file=none", "nlpSolver=ipopt"]

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        source, cls.root = Path(MANAGE_WB), Path(tmp.name).resolve()
        for folder in ("inc", "mac", "opt", "dat"):
            shutil.copytree(source / folder, cls.root / folder)
        for folder in ("gui", "reg", "sav", "res"):
            (cls.root / folder).mkdir()
        shutil.copy(source / "gui" / "manage.xml", cls.root / "gui")
        for name in ("gtapSamV6.gms", "run.gms"):
            shutil.copy(source / name, cls.root)

    def compile(self, name, task, *settings):
        subprocess.run([sys.executable, self.root / "mac" / "settings.py", task, *settings], check=True)
        start = time.perf_counter()
        pre = preprocess_gams((self.root / name).read_text(encoding="utf-8"), base_dir=str(self.root), filename=name,
                              allow_exec=True, gams_args={"optdir": "opt"})
        print(f"\n{name}: {time.perf_counter() - start:.2f} s, {len(pre.loads)} loads, "
              f"{sum(len(load.symbol.records) for load in pre.loads)} records")
        self.assertEqual((pre.pending, pre.assumptions), ([], []))
        return pre, {load.name: load.symbol.records for load in pre.loads}

    def test_compile_phase(self):
        pre, loads = self.compile("gtapSamV6.gms", "Prepare GTAP SAM", "Version=gtapData9", "regName=GHA", "QCPSolver=IPOPT")
        self.assertEqual((pre.env["GTAPPower"], pre.env["foundRegact"]), ("off", "true"))
        self.assertEqual((len(loads["ag"]), len(loads["rg"]), len(loads["sac0"])), (57, 140, 216))
        # run.gms reads the workbook that the first program has put into reg/GHA
        pre, loads = self.compile("run.gms", "Baseline", *self.BASELINE)
        self.assertEqual({k: pre.env[k] for k in ("baseYear", "GTAPVersion", "macc_found", "GTAP9", "skipGtapEmis")},
                         {"baseYear": "2014", "GTAPVersion": "GTAPData9", "macc_found": "on", "GTAP9": "on",
                          "skipGtapEmis": "off"})
        self.assertGreater(len(loads["is"]), 200)
        self.assertNotIn(" TOFP", {label for records in loads.values() for key in records for label in key})
        self.assertRegex(pre.text, r"(?i)kill=e_\w+")  # written by embedded code from gams.db


@unittest.skipUnless(RUST, "new features are only in the Rust engine")
class InvertTests(unittest.TestCase):
    """The tool of GAMS for the inverse of a matrix. The first case is the example of its documentation."""

    def test_both_commands(self):
        data = ("Set i / i1*i3 /; Alias (i,j); Table a(i,j)\n    i1 i2 i3\ni1  1  2  3\ni2  1  3  4\ni3  1  4  3;\n"
                "Parameter inva(i,j) / i1.i1 7 /, unit(i,j); execute_unload 'a.gdx', i, a;\n")
        for command in ("executeTool.checkErrorLevel 'linalg.invert i a inva -gdxIn=a.gdx -gdxOut=b.gdx'; execute_load 'b.gdx', inva;",
                        "executeTool 'linalg.invert i a inva';", "execute 'invert a.gdx i a b.gdx inva'; execute_load 'b.gdx', inva;",
                        "execute '=invert a.gdx i a b.gdx inva'; execute_load 'b.gdx', inva;"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as folder:
                ctx = run_gams(data + command + " Alias (i,k); unit(i,j) = round(sum(k, a(i,k)*inva(k,j)), 12);", base_dir=folder, allow_exec=True)
                self.assertEqual(ctx.params["unit"].values, {(x, x): 1.0 for x in ("i1", "i2", "i3")})
                self.assertAlmostEqual(ctx.params["inva"].get(("i1", "i1")), 3.5, places=12)

    def test_refusals(self):
        data = "Set i / a, b /, k / c /; Parameter a(i,i) / a.a 1, a.b 2, b.a 2, b.b 4 /, b(i,i) / a.a 1 /, c(k,k) / c.c 1 /, v(i) / a 1 /;\n"
        for command, message in (("linalg.invert i a b", "has no inverse"), ("linalg.invert k a b", "outside the set"),
                                 ("invert i v b", "two dimensions"), ("invert i b", "write 'linalg.invert"),
                                 ("invert k c b", "not in the domain"), ("linalg.eigenvalue i a v", "numpy")):
            with self.subTest(command=command), self.assertRaises((EvaluationError, NotSupportedError)) as caught:
                run_gams(data + f"executeTool '{command}';")
            self.assertIn(message, str(caught.exception))

    def test_a_set_of_pairs_counts_as_two_dimensions(self):
        data = """Set i / a, b /, pair(i,i) / a.a, b.b /; Parameter d(i,i) / a.a 1, b.b 2 /, out(i,i), wide(pair,i) / a.a.a 9 /,
            m(pair,i) / a.a.a 1, a.a.b 5, b.b.a 2, b.b.b 4 /, none(pair,i);\n"""
        for command in ("i m out", "i none out", "i d wide"):
            with self.subTest(command), self.assertRaisesRegex(EvaluationError, "two dimensions"):
                run_gams(data + f"executeTool.checkErrorLevel 'linalg.invert {command}';")


if __name__ == "__main__":
    unittest.main()
