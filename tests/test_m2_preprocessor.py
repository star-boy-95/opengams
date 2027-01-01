"""Preprocessor tests.

Expected values follow the GAMS documentation, chapters "Dollar Control Options" and "The GAMS
Call". The last class runs on a MANAGE-WB checkout and is skipped unless OPENGAMS_MANAGE_WB_DIR
is set.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from opengams import _backend, run_gams
from opengams.cli import main as cli_main
from opengams.errors import EvaluationError, LexError, OpenGAMSError, ParseError
from opengams.lang.parser import parse_gams
from opengams.lang.preprocessor import preprocess_gams
from opengams.lang.runtime import GAMSRuntime
from opengams.studio.server import handle_export_request, handle_run_request

RUST = _backend.select()[1] is not None  # the engine of run_gams here

posix = unittest.skipIf(os.name == "nt", "POSIX shell commands")


def pp(src, **kw):
    return preprocess_gams(src, **kw)


def code(src, **kw):
    pre = pp(src, **kw) if isinstance(src, str) else src
    return [line.strip() for line in pre.lines if line.strip()]


def squash(pre):
    return "".join(pre.text.split())


def nonzero(symbol):
    return {key: value for key, value in symbol.values.items() if value != 0}


class TreeCase(unittest.TestCase):
    def tree(self, files=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        for name, content in (files or {}).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return str(root)


class SourceMapTests(TreeCase):
    def assert_at(self, error, line, file, chain):
        self.assertEqual(error.line, line, str(error))
        self.assertEqual(os.path.basename(error.file or ""), file, str(error))
        self.assertEqual([(os.path.basename(f or ""), n) for f, n in error.include_chain], chain)

    BROKEN = {
        "preprocessor": ("$bogusdirective", LexError),
        "tokenizer": ("x = 'unterminated;", LexError),
        "parser": ("Scalar q ; q = ) ;", ParseError),
        "runtime": ("undeclared_symbol = 1;", EvaluationError),
    }

    def test_nested_include_variants(self):
        for directive in ("$include", "$batinclude", "$libinclude"):
            for stage, (bad, cls) in self.BROKEN.items():
                with self.subTest(directive=directive, stage=stage):
                    lib = "inclib/" if directive == "$libinclude" else ""
                    base = self.tree({
                        lib + "outer.gms": f"* one\n$ontext\nskip\nskip\n$offtext\n{directive} inner\n",
                        lib + "inner.gms": f"$ifthen 1==0\nnever\n$endif\n\n{bad}\n",
                    })
                    src = f"Scalar a;\n{directive} outer\n"
                    with self.assertRaises(cls) as ctx:
                        run_gams(src, base_dir=base, filename="main.gms")
                    self.assert_at(ctx.exception, 5, "inner.gms", [("main.gms", 2), ("outer.gms", 6)])

    def test_after_multiline_macro_and_skipped_branch(self):
        head = "$macro m(a) a + \\\n   a + \\\n   a\n$ifthen 1==0\nskipped\nskipped\n$endif\n"
        for stage, (bad, cls) in self.BROKEN.items():
            with self.subTest(stage=stage):
                with self.assertRaises(cls) as ctx:
                    run_gams(head + bad + "\n", filename="main.gms")
                self.assert_at(ctx.exception, 8, "main.gms", [])

    def test_error_inside_macro_expansion_reports_call_line(self):
        for stage, body, cls in (
            ("parser", "y = ) + p", ParseError),
            ("runtime", "nosuch = p", EvaluationError),
        ):
            with self.subTest(stage=stage):
                with self.assertRaises(cls) as ctx:
                    run_gams(f"$macro m(p) {body}\nScalar y;\n\nm(1);\n")
                self.assertEqual(ctx.exception.line, 4, str(ctx.exception))

    def test_main_file_without_filename(self):
        for stage, (bad, cls) in self.BROKEN.items():
            with self.subTest(stage=stage):
                with self.assertRaises(cls) as ctx:
                    run_gams("$ontext\n\n$offtext\n" + bad)
                self.assertEqual((ctx.exception.line, ctx.exception.file, ctx.exception.include_chain), (4, None, ()))

    def test_origin_after_goto_loop(self):
        src = "$set n 0\n$label top\n$eval n %n%+1\nx%n% = 1;\n$if not %n% == 3 $goto top\ntail\n"
        pre = pp(src)
        lines = {line: pre.source_map.origin(i + 1).line for i, line in enumerate(pre.lines) if line}
        self.assertEqual(lines, {"x1 = 1;": 4, "x2 = 1;": 4, "x3 = 1;": 4, "tail": 6})

    def test_one_origin_per_line_across_features(self):
        base = self.tree({"inc.gms": "$onecho > o.txt\na\nb\n$offecho\ny\n$exit\nz\n"})
        src = (
            "$oninline\n/* multi\nline */ a\n$ontext\nc\n$offtext\n$macro m(a) a \\\n + 1\n"
            "$include inc\n$ifthen 1==0\nq\n$else\nr\n$endif\n$set k 0\n$label l\n$eval k %k%+1\n"
            "$if %k%==1 $goto l\n$if 1==0\ns\n\nm(2)\r\nlast"
        )
        pre = pp(src, base_dir=base)
        self.assertEqual(len(pre.lines), len(pre.source_map.origins))
        self.assertEqual(pre.text.split("\n"), pre.lines)
        last = next(i for i, line in enumerate(pre.lines) if line == "last")
        self.assertEqual(pre.source_map.origin(last + 1).line, src.split("\n").index("last") + 1)


class IncludeTests(TreeCase):
    def test_names(self):
        base = self.tree({"a.gms": "A", "with space.inc": "B", "sub/c.gms": "C"})
        for directive, expected in (
            ("$include a", "A"),
            ('$include "a.gms"', "A"),
            ("$include 'a'", "A"),
            ('$include "with space.inc"', "B"),
            ("$batinclude 'with space.inc' x", "B"),
            ("$include sub\\c", "C"),
            ('$batinclude "sub\\c.gms" x', "C"),
        ):
            with self.subTest(directive=directive):
                self.assertEqual(code(pp(directive, base_dir=base)), [expected])

    def test_search_order_is_working_directory_first(self):
        base = self.tree({
            "x.gms": "from_workdir",
            "sub/x.gms": "from_subdir",
            "sub/main.inc": "$include x.gms\n",
            "plain": "no_extension",
            "plain.gms": "with_extension",
        })
        self.assertEqual(code(pp("$include sub/main.inc", base_dir=base)), ["from_workdir"])
        self.assertEqual(code(pp("$include plain", base_dir=base)), ["no_extension"])

    def test_positional_arguments(self):
        base = self.tree({"p.gms": "[%1|%9|%10|%11|%12]\n"})
        pre = pp("$batinclude p a b c d e f g h i j k", base_dir=base)
        self.assertEqual(code(pre), ["[a|i|j|k|]"])

    def test_missing_args_star_and_zero(self):
        base = self.tree({"p.gms": "<%1%2%3>\nall: %*\nself: %0\n"})
        pre = pp("$batinclude p one two", base_dir=base)
        first, star, zero = code(pre)
        self.assertEqual((first, star), ("<onetwo>", "all: one two"))
        path = zero.split(": ", 1)[1]
        self.assertTrue(os.path.isabs(path), path)
        self.assertEqual(os.path.basename(path), "p.gms")

    def test_quoted_arguments_from_doc(self):
        base = self.tree({"file1.inc": "1=%1;\n2=%2;\n3=%3;\n4=%4;\n"})
        pre = pp('$batInclude "file1.inc" abcd "bbbb" "cccc dddd"', base_dir=base)
        self.assertEqual(code(pre), ["1=abcd;", "2=bbbb;", "3=cccc dddd;", "4=;"])

    def test_empty_quoted_argument_keeps_its_position(self):
        base = self.tree({"p.gms": "<%1><%2>\n"})
        self.assertEqual(code(pp('$batinclude p "" two', base_dir=base)), ["<><two>"])

    def test_doc_batinclude_example_end_to_end(self):
        base = self.tree({"inc2.inc": "%1 = sqr(%2) - %2 ;\n"})
        ctx = run_gams(
            'Parameter a,b,c ;\na = 1 ; b = 0 ; c = 2 ;\n$batInclude inc2.inc b a\n'
            '$batInclude inc2.inc b c\n$batInclude inc2.inc b "a+5"\n',
            base_dir=base,
        )
        self.assertEqual(ctx.params["b"].values[()], 40.0)

    def test_nested_frames_and_plain_include_without_args(self):
        base = self.tree({
            "a.gms": "a1=%1\n$batinclude b inner\na2=%1\n$include c\na3=%1\n",
            "b.gms": "b=%1\n",
            "c.gms": "c=<%1>\n",
        })
        pre = pp("$batinclude a outer\nmain=%1\n", base_dir=base)
        self.assertEqual(code(pre), ["a1=outer", "b=inner", "a2=outer", "c=<>", "a3=outer", "main=%1"])

    def test_parameters_in_comments_are_not_substituted(self):
        base = self.tree({"p.gms": "* keep %1\nx %1 !! keep %1\n"})
        pre = pp("$oneolcom\n$batinclude p V", base_dir=base)
        self.assertEqual(code(pre), ["x V"])

    def test_argument_case_is_preserved(self):
        base = self.tree({"p.gms": "$if %1==AbC yes\n$if %1==abc no\n"})
        self.assertEqual(code(pp("$batinclude p AbC", base_dir=base)), ["yes"])

    def test_cycles(self):
        base = self.tree({"self.gms": "$include self\n", "a.gms": "$batinclude b\n", "b.gms": "$include a.gms\n"})
        for name in ("self", "a"):
            with self.subTest(name=name), self.assertRaises(LexError):
                pp(f"$include {name}", base_dir=base)

    def test_onrecurse_with_terminating_condition(self):
        base = self.tree({"rec.gms": "$evalglobal n %n%+1\nv%n%\n$ife %n%<3 $include rec.gms\n"})
        src = "$setglobal n 0\n$onrecurse\n$include rec\n"
        self.assertEqual(code(pp(src, base_dir=base)), ["v1", "v2", "v3"])

    def test_missing_file(self):
        with self.assertRaises(LexError) as ctx:
            pp("\n$include nowhere_to_be_found\n", base_dir=self.tree())
        self.assertEqual(ctx.exception.line, 2)
        self.assertIn("nowhere_to_be_found", ctx.exception.message)

    def test_include_inside_data_statement(self):
        base = self.tree({"els.txt": "* comment in data\na, b\nc 'third'\n", "vals.txt": "a 1\nb 2\n"})
        ctx = run_gams(
            "Set i /\n$include els.txt\n/;\nParameter p(i) /\n$offlisting\n$include vals.txt\n$onlisting\n/;\n",
            base_dir=base,
        )
        self.assertEqual(ctx.sets["i"].elements, [("a",), ("b",), ("c",)])
        self.assertEqual(ctx.params["p"].values, {("a",): 1.0, ("b",): 2.0})

    def test_libinclude(self):
        base = self.tree({
            "abc.gms": "from_workdir\n",
            "inclib/abc.gms": "from_inclib %1 %2\n",
            "mylib/abc.gms": "from_mylib %1 %2\n",
        })
        self.assertEqual(code(pp("$libInclude abc x y", base_dir=base)), ["from_inclib x y"])
        for libdir in ("mylib", os.path.join(base, "mylib")):
            with self.subTest(libdir=libdir):
                pre = pp("$libinclude abc x y", base_dir=base, gams_args={"libincdir": libdir})
                self.assertEqual(code(pre), ["from_mylib x y"])


class ExitAbortGotoLogTests(TreeCase):
    def test_exit_returns_to_includer(self):
        base = self.tree({"e.gms": "in1\n$ifthen 1==1\n$exit\n$endif\n$bogus\n"})
        self.assertEqual(code(pp("a\n$include e\nb\n$exit\n$bogus\n", base_dir=base)), ["a", "in1", "b"])

    def test_exit_on_condition_line(self):
        self.assertEqual(code(pp("a\n$if 1==0 $exit\nb\n$if 1==1 $exit\nc\n")), ["a", "b"])

    def test_abort_message_location_and_incline(self):
        base = self.tree({"ab.gms": "\n\n$abort stopped at %system.incline%\n"})
        with self.assertRaises(LexError) as ctx:
            pp("x\n$include ab\n", base_dir=base, filename="main.gms")
        err = ctx.exception
        self.assertIn("stopped at 3", err.message)
        self.assertEqual((os.path.basename(err.file), err.line), ("ab.gms", 3))
        self.assertEqual([(os.path.basename(f), n) for f, n in err.include_chain], [("main.gms", 2)])

    def test_abort_only_in_taken_branch(self):
        self.assertEqual(code(pp("$if 1==0\n$abort no\nok\n")), ["ok"])
        with self.assertRaises(LexError):
            pp("$if 1==1\n$abort yes\n")

    def test_goto_doc_example(self):
        ctx = run_gams("Scalar a ;\na = 5;\n$goto next\na = a+5 ;\n$label next\na = a+10 ;\n")
        self.assertEqual(ctx.params["a"].values[()], 15.0)

    def test_first_label_wins(self):
        pre = pp("$goto l\nskipped\n$label l\nfirst\n$label l\nsecond\n")
        self.assertEqual(code(pre), ["first", "second"])

    def test_backward_loop_closed_by_ifthen_block(self):
        for src, expected in (
            ("$set n 0\n$label top\n$eval n %n%+1\nv%n%\n$ifthen not %n% == 3\n$goto top\n$endif\ndone\n",
             ["v1", "v2", "v3", "done"]),
            ("$ifthen 1==1\n$goto out\n$endif\nskipped\n$label out\ndone\n", ["done"]),
        ):
            with self.subTest(src=src):
                self.assertEqual(code(pp(src)), expected)

    def test_label_passed_as_parameter(self):
        base = self.tree({"g.gms": "$goto end\nskipped\n$label %1\nkept\n"})
        self.assertEqual(code(pp("$batinclude g end\n", base_dir=base)), ["kept"])

    def test_label_inside_comment_or_echo_block_is_not_a_target(self):
        for block in ("$ontext\n$label l\ncommented\n$offtext\n",
                      "$onechoV > o.gms\n$label l\nwritten\n$offecho\n"):
            with self.subTest(block=block):
                pre = pp(f"$goto l\n{block}$label l\nreal\n", base_dir=self.tree())
                self.assertEqual(code(pre), ["real"])

    def test_goto_label_from_batinclude_argument(self):
        base = self.tree({"g.gms": "$goto %1\n$label a\nA\n$exit\n$label b\nB\n"})
        self.assertEqual(code(pp("$batinclude g b\n$batinclude g a\n", base_dir=base)), ["B", "A"])

    def test_unknown_or_foreign_label(self):
        base = self.tree({"g.gms": "$goto outer\n"})
        for src in ("$goto nowhere\n", "$include g\n$label outer\n"):
            with self.subTest(src=src), self.assertRaises(LexError):
                pp(src, base_dir=base)

    def test_log_substitutes_and_stays_out_of_code(self):
        pre = pp("$set v 7\n$log value is %v%\n$if 1==0 $log never\n")
        self.assertEqual(pre.log, ["value is 7"])
        self.assertEqual(code(pre), [])


class EchoTests(TreeCase):
    def read(self, base, name):
        return Path(base, name).read_text(encoding="utf-8")

    def test_doc_substitution_and_verbatim(self):
        base = self.tree()
        block = "send %it% to external file\nline 2 to send\n$offEcho\n"
        pp(f"$set it TEST\n$onEchoS  > e1.txt\n{block}$onEchoV  > e2.txt\n{block}$onecho > e3.txt\n{block}",
           base_dir=base)
        self.assertEqual(self.read(base, "e1.txt"), "send TEST to external file\nline 2 to send\n")
        self.assertEqual(self.read(base, "e2.txt"), "send %it% to external file\nline 2 to send\n")
        self.assertEqual(self.read(base, "e3.txt"), "send TEST to external file\nline 2 to send\n")

    def test_overwrite_and_append(self):
        base = self.tree({"f.txt": "old\n"})
        pp("$onecho > f.txt\n1\n$offecho\n$onecho >> f.txt\n2\n$offecho\n", base_dir=base)
        self.assertEqual(self.read(base, "f.txt"), "1\n2\n")

    def test_doc_nested_tags(self):
        base = self.tree()
        inner = "$onEcho.inner > innerFile.txt\nLine 1 of text\nLine 2 of text\n$offEcho.inner\n"
        pre = pp(f"$onEcho.outer > outerFile.gms\n{inner}$offEcho.outer\nafter\n", base_dir=base)
        self.assertEqual(self.read(base, "outerFile.gms"), inner)
        self.assertFalse(Path(base, "innerFile.txt").exists())
        self.assertEqual(code(pre), ["after"])

    def test_writes_outside_are_refused(self):
        root = self.tree({"work/keep": "", "outside/victim.txt": "safe\n"})
        work, outside = os.path.join(root, "work"), os.path.join(root, "outside")
        targets = [os.path.join(outside, "abs.txt"), "../outside/up.txt", "..\\outside\\bs.txt",
                   "sub/../../outside/deep.txt"]
        if os.name != "nt":
            os.symlink(outside, os.path.join(work, "dirlink"))
            os.symlink(os.path.join(outside, "victim.txt"), os.path.join(work, "filelink"))
            os.symlink(os.path.join(outside, "new.txt"), os.path.join(work, "dangling"))
            targets += ["dirlink/x.txt", "filelink", "dangling"]
        for target in targets:
            for redirect in (">", ">>"):
                with self.subTest(target=target, redirect=redirect), self.assertRaises(LexError):
                    pp(f"$onecho {redirect} {target}\nevil\n$offecho\n", base_dir=work)
        self.assertEqual(os.listdir(outside), ["victim.txt"])
        self.assertEqual(self.read(outside, "victim.txt"), "safe\n")

    def test_scratch_directory_is_writable(self):
        src = "$onecho > %gams.scrdir%s.txt\nfrom_scratch\n$offecho\n$include %gams.scrdir%s.txt\n"
        self.assertEqual(code(pp(src, base_dir=self.tree())), ["from_scratch"])

    def test_blocked_without_file_io(self):
        base = self.tree()
        for directive in ("$onecho", "$onechos", "$onechov"):
            with self.subTest(directive=directive), self.assertRaises(LexError):
                pp(f"{directive} > f.txt\nx\n$offecho\n", base_dir=base, allow_file_io=False)
        self.assertEqual(os.listdir(base), [])

    def test_dry_run_keeps_output_in_memory(self):
        base = self.tree({"old.gms": "disk\n"})
        src = (
            "$onecho > new.gms\nfresh\n$offecho\n$onecho >> old.gms\nmore\n$offecho\n"
            "$include new\n$include old\n"
        )
        pre = pp(src, base_dir=base, dry_run=True)
        self.assertEqual(code(pre), ["fresh", "disk", "more"])
        self.assertEqual(os.listdir(base), ["old.gms"])
        self.assertEqual(self.read(base, "old.gms"), "disk\n")


DOC_SWITCHES = (
    "CheckErrorLevel Delim Digit Dollar DotL DotScale ECImplicitLoad Embedded Empty End EolCom Eps "
    "EpsToZero Expand ExternalInput ExternalOutput Filtered Global IDCProtect ImplicitAssign Include "
    "Inline Listing Local Log Macro Margin Multi NestCom Order Upper Recurse StrictSingleton "
    "SuffixDLVars SuffixAlgebraVars SymList SymXRef Troll UElList UElXRef UNDF Uni Verbatim Warning"
).split()


class ModeTests(TreeCase):
    def at_marker(self, pre, name, marker):
        return pre.modes.at(name, pre.lines.index(marker) + 1)

    def test_every_accepted_switch_is_recorded(self):
        for switch in DOC_SWITCHES:
            with self.subTest(switch=switch):
                try:
                    pre = pp(f"$on{switch}\nA\n$off{switch}\nB\n$on{switch}\nC\n")
                except LexError as exc:
                    self.assertIn(switch.lower(), exc.message.lower())
                    continue
                states = [self.at_marker(pre, switch.lower(), m) for m in "ABC"]
                self.assertEqual(states, [True, False, True])

    def test_include_restores_modes_unless_global(self):
        base = self.tree({"m.gms": "$ondotl\n$offlisting\n$eolcom ##\nIN ## gone\n"})
        for directive in ("$include m", "$batinclude m a"):
            with self.subTest(directive=directive):
                pre = pp(f"{directive}\nOUT ## kept\n", base_dir=base)
                self.assertEqual(code(pre), ["IN", "OUT ## kept"])
                self.assertTrue(self.at_marker(pre, "dotl", "IN "))
                self.assertFalse(self.at_marker(pre, "dotl", "OUT ## kept"))
                self.assertTrue(self.at_marker(pre, "listing", "OUT ## kept"))
                pre = pp(f"$onglobal\n{directive}\nOUT ## gone\n", base_dir=base)
                self.assertEqual(code(pre), ["IN", "OUT"])
                self.assertTrue(self.at_marker(pre, "dotl", "OUT "))
                self.assertFalse(self.at_marker(pre, "listing", "OUT "))

    def test_include_inherits_parent_settings(self):
        base = self.tree({"m.gms": "IN ## gone\n"})
        self.assertEqual(code(pp("$eolcom ##\n$include m\n", base_dir=base)), ["IN"])

    def test_several_options_on_one_line(self):
        pre = pp("$onsymxref onsymlist onuellist\nA\n$offsymxref offsymlist\nB\n")
        self.assertEqual([self.at_marker(pre, n, "A") for n in ("symxref", "symlist", "uellist")], [True] * 3)
        self.assertEqual([self.at_marker(pre, n, "B") for n in ("symxref", "symlist", "uellist")],
                         [False, False, True])

    def test_doc_comments_before_conditional_next_line(self):
        src = "$eolCom // inlineCom /*  */\n$if exist myfile.dat  /* in line comments */  // eol\na = 4 ;\nz\n"
        self.assertEqual(code(pp(src, base_dir=self.tree())), ["z"])
        self.assertEqual(code(pp(src, base_dir=self.tree({"myfile.dat": ""}))), ["a = 4 ;", "z"])

    def test_default_eolcom_marker(self):
        pre = pp("a !! x\n$oneolcom\nb !! y\n$set v 1 !! z\nc=%v%;\n$offeolcom\nd !! w\n")
        self.assertEqual(code(pre), ["a !! x", "b", "c=1;", "d !! w"])

    def test_redefined_markers(self):
        pre = pp("$eolcom #\na # x\n$inlinecom {{ }}\nSet {{ c }} i;\n$offinline\nb {{ d }}\n")
        self.assertEqual([" ".join(line.split()) for line in code(pre)], ["a", "Set i;", "b {{ d }}"])

    def test_multi_line_inline_comment(self):
        src = "$oninline\na /* don't\n$abort inside comment\n* still ' inside\nend */ b\n/* x */ c /* y */\n"
        pre = pp(src)
        self.assertEqual(" ".join(pre.text.split()), "a b c")
        self.assertEqual(len(pre.lines), len(src.split("\n")))

    def test_unclosed_inline_comment_reports_opening_line(self):
        with self.assertRaises(LexError) as ctx:
            pp("$oninline\nx\n/* open\ny\n")
        self.assertEqual(ctx.exception.line, 3)

    def test_markers_inside_quotes_are_text(self):
        src = "$eolcom //\n$oninline\nSet i 'a // b /* c' / x /; // cut\ny \"*/ //\" /* gone */ z\n"
        first, second = code(pp(src))
        self.assertEqual(first, "Set i 'a // b /* c' / x /;")
        self.assertEqual(" ".join(second.split()), 'y "*/ //" z')


DOC_MULTI = (
    "$eolCom //\nSet i / i1*i10 /;\nParameter x(i) / i1*i3  1 /   // c\n$onMulti{r}\n"
    "Parameter x(i) / i7*i9  2 /   // c\nParameter x(i) / i2*i6  3 /   // c\n"
    "Parameter x(i) / i3*i5  0 /   // c\n$offMulti\ndisplay x;\n"
)


class MultiAndDotLTests(TreeCase):
    def test_doc_onmulti_merges(self):
        ctx = run_gams(DOC_MULTI.format(r=""))
        expected = {"i1": 1, "i2": 3, "i6": 3, "i7": 2, "i8": 2, "i9": 2}
        self.assertEqual(nonzero(ctx.params["x"]), {(k,): float(v) for k, v in expected.items()})

    def test_reduced_domain_before_assignment(self):
        ctx = run_gams("Set i /a,b/; Parameter p(i) /#i 1/; p(i)=p(i)+1;\n"
                       "$onMultiR\nSet i /b,c/; Scalar r; r=sum(i,p(i));")
        self.assertEqual(ctx.initial_params["p"].values, {("b",): 1})
        self.assertEqual(ctx.params["p"].values, {("b",): 2, ("c",): 1})
        self.assertEqual(ctx.params["r"].get(()), 3)

    def test_clear_between_data_statements(self):
        ctx = run_gams("Set i /a,b/; Parameter p(i) /a 3/; p(i)=p(i)+1;\n$clear p\n"
                       "Parameter p(i) /b 4/; Scalar r; r=sum(i,p(i));")
        self.assertEqual(ctx.initial_params["p"].values, {("b",): 4})
        self.assertEqual(ctx.params["r"].get(()), 6)

    def test_table_and_attributes_see_domain_in_source_order(self):
        ctx = run_gams("Set i /a,b/; Table t(i,*)\n     k\na    3\nb    4;\n"
                       "Variable x(i) /#i.l 7/; Equation e(i) /#i.m 8/; Scalar r; "
                       "r=sum(i,t(i,'k')+x.l(i)+e.m(i));\n$onMultiR\nSet i /b,c/;")
        self.assertEqual(ctx.params["r"].get(()), 19)
        self.assertEqual(ctx.vars["x"].level, {("b",): 7})
        self.assertEqual(ctx.eqs["e"].marginal, {("b",): 8})

    def test_clear_at_compile_time(self):
        ctx = run_gams("Set i /a,b/; Scalar a /12/; a=5;\n$clear i a\n$eval n card(i)+a\nScalar n /%n%/;")
        self.assertEqual(ctx.sets["i"].elements, [])
        self.assertEqual([ctx.params[k].get(()) for k in ("a", "n")], [5, 0])

    def test_clear_keeps_earlier_expansions_and_resets_attributes(self):
        ctx = run_gams("Set i /a,b/, j /#i/; Variable x /l 3/; Equation e /m 7/;\n$clear i x e\n")
        self.assertEqual(ctx.sets["j"].members_1d(), ["a", "b"])
        self.assertEqual(ctx.vars["x"].level, {})
        self.assertEqual(ctx.eqs["e"].marginal, {})

    def test_clear_reduces_domain(self):
        ctx = run_gams("Set i /a,b/; Parameter p(i) /#i 1/;\n$onMultiR\n$clear i\n")
        self.assertEqual(ctx.params["p"].values, {})

    def test_clear_domain_after_empty_replacement(self):
        ctx = run_gams("Set i /a/; Variable x(i) /a.l 1/;\n$onMultiR\nVariable x(i) / /;\n$offMulti\n$clear i")
        self.assertEqual(ctx.sets["i"].elements, [])
        self.assertEqual(ctx.vars["x"].level, {})

    def test_clear_alias_and_following_directive(self):
        ctx = run_gams("Set i /a,b/; Alias(i,j);\n$clear j $eval n card(i)\nScalar n /%n%/;")
        self.assertEqual(ctx.params["n"].get(()), 0)
        self.assertEqual(ctx.sets["i"].elements, [])

    def test_setddlist(self):
        self.assertIn("done", pp("$setDDList foo $log done").log)
        pp("$setDDList foo\n$setDDList", gams_args={"--foo": "1"})
        self.assertIn("no effect", pp("$setDDList.Cont foo").log[-1])
        args = {"--One": "1", "--two": "2", "--three": "3"}
        pp("$log %one%\n$setDDList.Cont two\n$setDDList THREE", gams_args=args)
        with self.assertRaisesRegex(LexError, "--three"):
            pp("$log %one%\n$setDDList two\n$log %three%", gams_args=args)

    def test_doc_onmultir_replaces(self):
        ctx = run_gams(DOC_MULTI.format(r="R"))
        self.assertEqual(nonzero(ctx.params["x"]), {})

    def test_multir_replaces_each_time(self):
        ctx = run_gams(
            "Set i /a,b,c/;\nParameter p(i) /a 1, b 2/;\nSet s /x, y/;\n"
            "$onmultir\nParameter p(i) /c 3/;\nSet s /z/;\n"
        )
        self.assertEqual(nonzero(ctx.params["p"]), {("c",): 3.0})
        self.assertEqual(ctx.sets["s"].elements, [("z",)])

    def test_tables_and_sets(self):
        tables = "Set i /a,b/, j /x,y/;\nTable t(i,j)\n   x  y\na  1  2 ;\n{sw}\nTable t(i,j)\n   x\nb  5 ;\n"
        sets = "Set s /p, q/;\n{sw}\nSet s /r/;\n"
        for switch, table, members in (
            ("$onmulti", {("a", "x"): 1.0, ("a", "y"): 2.0, ("b", "x"): 5.0}, ["p", "q", "r"]),
            ("$onmultir", {("b", "x"): 5.0}, ["r"]),
        ):
            with self.subTest(switch=switch):
                self.assertEqual(nonzero(run_gams(tables.format(sw=switch)).params["t"]), table)
                elements = run_gams(sets.format(sw=switch)).sets["s"].elements
                self.assertEqual([e[0] for e in elements], members)

    def test_data_before_assignment(self):
        for switch in ("$onMulti", "$onMultiR"):
            with self.subTest(switch=switch):
                ctx = run_gams(f"Scalar a /12/;\na=a+1;\n{switch}\nScalar a /20/;\ndisplay a;\n")
                self.assertEqual(ctx.params["a"].get(()), 21)

    def test_late_initialization_cannot_supply_a_missing_value(self):
        with self.assertRaisesRegex(EvaluationError, "error 141"):
            run_gams("Scalar a, b; b = a;\n$onMulti\nScalar a /3/;")

    def test_lag_sees_the_complete_set(self):
        ctx = run_gams("Set i /a,b,c/, k; k(i+1) = yes;\n$eval n card(i)\n$onMulti\nSet i /e,d/; Scalar before /%n%/;")
        self.assertEqual(ctx.params["before"].get(()), 3)
        self.assertEqual(ctx.sets["k"].elements, [("b",), ("c",), ("e",), ("d",)])

    def test_multir_shrinking_a_domain_set(self):
        ctx = run_gams("Set i /a,b,c/, j(i) /a,c/; Alias(i,k); Parameter p(j,k) /a.c 1,c.a 2,c.c 3/; "
                       "Variable x(i) /#i.l 7/;\n$onMultiR\nSet i /c,d/;\n$eval n card(j)\nScalar n /%n%/;")
        self.assertEqual(ctx.params["n"].get(()), 1)
        self.assertEqual(ctx.sets["j"].elements, [("c",)])
        self.assertEqual(ctx.params["p"].values, {("c", "c"): 3})
        self.assertEqual(ctx.vars["x"].level, {("c",): 7})

    def test_multir_singleton_domain(self):
        """UG_DollarControlOptions, $onMultiR: "also the dependent symbol gets reduced ... also with $clear and $load"."""
        head = "Set i /a,b/; Singleton Set s(i) /b/; "
        mode = "\n$offStrictSingleton\n$onMultiR\n"
        replace = "Singleton Set s(i) /a,b/; "
        if RUST:  # the Python engine refuses the data statements and keeps the records after $clear
            for change in (replace, "Set k(s<) /a/;", "$clear s"):
                with self.subTest(change=change):
                    ctx = run_gams(head + "Parameter p(s) /b 9/; Variable x(s) /b.l 9/; Set j(s) /b/;" + mode + change
                                   + "\nSingleton Set s(i) /b/;")
                    self.assertEqual((ctx.params["p"].values, ctx.vars["x"].level, ctx.sets["j"].elements), ({}, {}, []))
            return
        for decl, value in (("Parameter p(s) /b 9/;", "p(s)"), ("Variable x(s) /b.l 9/;", "x.l(s)")):
            with self.subTest(decl=decl), self.assertRaisesRegex(OpenGAMSError, "removes elements of set 's'"):
                run_gams(head + decl + mode + replace + f"Singleton Set s(i) /b/; Scalar r; r=sum(s,{value});")
        with self.assertRaisesRegex(OpenGAMSError, "the domain of 'j': not supported"):
            run_gams(head + "Set j(s) /b/;" + mode + "Set k(s<) /a/;")

    def test_multir_singleton_domain_without_loss(self):
        head = "Set i /a,b/; Singleton Set s(i) /b/; "
        mode = "\n$offStrictSingleton\n$onMultiR\n"
        # The same element stays the first one, or there is nothing to lose
        for data in ("/a,b/", "/b,a/", "/a/"):
            with self.subTest(data=data):
                ctx = run_gams("Set i /a,b/; Singleton Set s(i) /a/; Parameter p(s) /a 9/; Set j(s) /a/;" + mode
                               + f"Singleton Set s(i) {data};\n$eval n card(j)\nScalar r,n /%n%/; r=sum(s,p(s));")
                self.assertEqual([ctx.params[k].get(()) for k in "rn"], [9, 1])
        self.assertEqual(run_gams(head + "Parameter p(s);\n$clear s\nScalar r; r=card(s);").params["r"].get(()), 0)

    def test_multir_implicit_domain(self):
        ctx = run_gams("Set food(*), fruit(food<) /apple,orange/\n$onMultiR\n meat(food<) /beef/;")
        self.assertEqual(ctx.sets["fruit"].elements, [])
        self.assertEqual(ctx.sets["food"].elements, [("beef",)])

    def test_ondotl(self):
        head = "positive variable x; x.l = 3; scalar y;\n"
        self.assertEqual(run_gams(head + "$ondotl\ny = x + 1;\n").params["y"].values[()], 4.0)
        for tail in ("y = x;\n", "$ondotl\n$offdotl\ny = x;\n"):
            with self.subTest(tail=tail), self.assertRaises(EvaluationError):
                run_gams(head + tail)

    def test_ondotl_keeps_variables_in_equations(self):
        ctx = run_gams(
            "$ondotl\npositive variable x; variable z; equation e, c;\nx.l = 100;\n"
            "e.. z =e= x;\nc.. x =g= 2;\nmodel m /all/;\nsolve m using lp minimizing z;\nscalar y; y = z;\n"
        )
        self.assertAlmostEqual(ctx.params["y"].values[()], 2.0)

    def test_unimplemented_switches_are_refused(self):
        with self.assertRaisesRegex(OpenGAMSError, "warning") as ctx:
            run_gams("Scalar a;\n$onwarning\na = 1;\n")
        self.assertEqual(ctx.exception.line, 2)


class MacroTests(TreeCase):
    def test_doc_reciprocal(self):
        head = "$macro reciprocal(y) 1/y\nscalar z, x1 /2/, x2 /3/;\n"
        self.assertEqual(code(pp(head + "z = reciprocal(x1) + reciprocal(x2);"))[-1], "z = 1/x1 + 1/x2;")
        self.assertEqual(run_gams(head + "z = reciprocal(x1+x2);").params["z"].values[()], 3.5)

    def test_doc_ratio(self):
        pre = pp("$macro ratio(x,y) x/y\nz = ratio(x1,x2);\n")
        self.assertEqual(code(pre), ["z = x1/x2;"])

    def test_macro_continuation_after_arguments(self):
        ctx = run_gams("Scalar a /3/, b;\n$macro Twice(v, out)\\\n   out = v + v;\nTwice(a,b)")
        self.assertEqual(ctx.params["b"].get(()), 6)

    def test_doc_myxor_continuations(self):
        for definition, expected in (
            ("$macro myxor(a,b)  (a or b) \\ \n               and (not a or not b)", "(1or0)and(not1ornot0)"),
            ("$macro myxor(a,b)  not a and b \\ \n                or a and not b", "not1and0or1andnot0"),
            ("$macro myxor(a,b)  not a and b \\ \n       &        or a and not b", "not1and0or1andnot0"),
        ):
            with self.subTest(definition=definition):
                src = f"{definition}\nscalar z;\nz = myxor(1,0);\n"
                self.assertIn(f"z={expected};".replace(" ", ""), squash(pp(src)))
                self.assertEqual(run_gams(src).params["z"].values[()], 1.0)

    def test_doc_nested_macros_in_any_definition_order(self):
        product, addup = "$macro product(a,b) a*b\n", "$macro addup(i,x,z) sum(i,product(x(i),z))\n"
        rest = "set j /j1*j10/;\nParameter a1(j) / j1*j10 1 /, z, x1 /5/;\nz = addup(j,a1,x1);\n"
        for src in (product + addup + rest, addup + product + rest):
            with self.subTest(src=src):
                self.assertEqual(code(pp(src))[-1], "z = sum(j,a1(j)*x1);")
                self.assertEqual(run_gams(src).params["z"].values[()], 50.0)

    def test_doc_ampersand_concatenation(self):
        src = (
            "$macro  f(i)  sum(j, x(i,j))\n$macro equ(q)  equation equ_&q;  \\ \n               "
            "equ_&q.. q =e= 0;\nequ(f(i))\n"
        )
        self.assertEqual(squash(pp(src)), "equationequ_f(i);equ_f(i)..sum(j,x(i,j))=e=0;")
        plain = pp("$macro equ(q) equation equ_q; equ_q.. q =e= 0;\nequ(v)\n")
        self.assertEqual(code(plain), ["equation equ_q; equ_q.. v =e= 0;"])

    def test_doc_double_ampersand(self):
        defs = "$macro d(q) display &&q;\n$macro ss(q) &&q)\n"
        for call, expected in (
            ("""d('"here it is" , i,k')""", 'display "here it is" , i,k;'),
            ("""d('"(zz"')""", 'display "(zz";'),
            ("z=ss('sum(i,a1(i)');", "z=sum(i,a1(i));"),
            ("z=ss('prod(i,a1(i)');", "z=prod(i,a1(i));"),
        ):
            with self.subTest(call=call):
                self.assertEqual(code(pp(defs + call)), [expected])

    def test_simultaneous_replacement(self):
        for definition, call, expected in (
            ("$macro swap(a,b) b,a", "swap(a,b)", "b,a"),
            ("$macro add(x,y) x+y", "add(y,x)", "y+x"),
            ("$macro f(a,b) a-b", "f(b*2,a)", "b*2-a"),
            ("$macro g(i) ii(i)+i1", "g(k)", "ii(k)+i1"),
        ):
            with self.subTest(call=call):
                self.assertEqual(code(pp(f"{definition}\n{call}")), [expected])

    def test_commas_inside_nesting_and_quotes(self):
        head = "$macro two(a,b) <a|b>\n"
        for call, expected in (
            ("two(g(1,2), h[3,4])", "<g(1,2)|h[3,4]>"),
            ('two("a,b", \'c)d\')', '<"a,b"|\'c)d\'>'),
            ("two({1,2}, sum((i,j), x(i,j)))", "<{1,2}|sum((i,j), x(i,j))>"),
            ("two (x, two(y,z))", "<x|<y|z>>"),
        ):
            with self.subTest(call=call):
                self.assertEqual(code(pp(head + call)), [expected])

    def test_no_expansion_in_quotes_after_dot_or_in_comments(self):
        src = "$macro l 99\ny = x.l + l; put 'l', \"l\";\n* l\n"
        self.assertEqual(code(pp(src)), ["y = x.l + 99; put 'l', \"l\";"])

    def test_no_expansion_of_data_labels(self):
        head = "$macro a zz\n"
        for data in (
            "Set i / a, b /;",
            "Set i /\n a\n b\n/;",
            "Set k /k1/, i(*) 'text' / b, a /;",
            "Set k /k1/;\nParameter p(*) / a 1, b 2 /;",
        ):
            with self.subTest(data=data):
                self.assertEqual(code(pp(head + data)), data.split("\n") if "\n" not in data
                                 else [line.strip() for line in data.split("\n")])
        ctx = run_gams(head + "Set i / a, b /;\nSet j / b /;\nParameter q(i) / a 4 /;\nscalar s, zz /3/;\ns = a/a;\n")
        self.assertEqual(ctx.sets["i"].elements, [("a",), ("b",)])
        self.assertEqual(ctx.params["q"].values, {("a",): 4.0})
        self.assertEqual(ctx.params["s"].values[()], 1.0)

    def test_recursion_raises(self):
        for src in (
            "$macro a  b,a\ndisplay a;",
            "$macro a a\nx = a;",
            "$macro f(x) f(x)+1\ny = f(1);",
            "$macro p q\n$macro q p\nx = p;",
        ):
            with self.subTest(src=src), self.assertRaises(LexError):
                pp(src)

    def test_wrong_argument_count(self):
        for call in ("f(1)", "f(1,2,3)", "f()"):
            with self.subTest(call=call), self.assertRaises(LexError) as ctx:
                pp(f"$macro f(a,b) a+b\n\nz = {call};")
            self.assertEqual(ctx.exception.line, 3)

    def test_call_must_not_span_lines(self):
        with self.assertRaises(LexError) as ctx:
            pp("$macro reciprocal(y) 1/y\nz = reciprocal(x1\n              +x2);")
        self.assertEqual(ctx.exception.line, 2)

    def test_offmacro(self):
        pre = pp("$macro m 1\n$offmacro\nm\n$onmacro\nm\n")
        self.assertEqual(code(pre), ["m", "1"])

    def test_redefinition(self):
        for switch in ("", "$onmulti\n"):
            with self.subTest(switch=switch), self.assertRaises(LexError):
                pp(f"$macro m 1\n{switch}$macro m 2\n")
        self.assertEqual(code(pp("$macro m 1\n$onmultir\n$macro m 2\nm\n")), ["2"])

    def test_macro_shares_symbol_namespace(self):
        with self.assertRaises(OpenGAMSError):
            run_gams("Scalar a /1/;\n$macro a 2\nScalar b; b = a;\n")

    @unittest.skipUnless(RUST, "the Python engine joins the comment line to the macro")
    def test_comment_line_in_a_continued_macro(self):
        # The section on macros does not say whether the comment ends the macro, belongs to it or is left out.
        with self.assertRaises(LexError) as caught:
            run_gams("scalar a;\n$macro update \\\n a=1; \\\n* previous formula\n a=2;\nupdate\n")
        self.assertEqual(caught.exception.line, 4)
        self.assertIn("Move it above the $macro", caught.exception.message)
        ctx = run_gams("scalar a;\n* previous formula\n$macro update \\\n a=1; \\\n a=a \\\n *6;\nupdate\n")
        self.assertEqual(ctx.params["a"].values[()], 6.0)

    def test_macro_from_include_is_visible(self):
        base = self.tree({"lib.gms": "$macro twice(x) 2*(x)\n"})
        ctx = run_gams("$include lib\nscalar y; y = TWICE(4);\n", base_dir=base)
        self.assertEqual(ctx.params["y"].values[()], 8.0)


class GdxAndEmbeddedTests(TreeCase):
    def items(self, spec, directive="$load"):
        pre = pp(f"$gdxin d.gdx\n{directive} {spec}\n", dry_run=True)
        action = pre.actions[-1]
        return [(i.target, i.op, i.source, i.suffix) for i in action.items]

    def test_load_forms(self):
        def same(*names):
            return [(n, "=", n, "") for n in names]

        for spec, expected in (
            ("i j a b d f", same("i", "j", "a", "b", "d", "f")),
            ("i, j,a , b", same("i", "j", "a", "b")),
            ("i jj=j uni=* a bb=b", [("i", "=", "i", ""), ("jj", "=", "j", ""), ("uni", "=", "*", ""),
                                     ("a", "=", "a", ""), ("bb", "=", "b", "")]),
            ("i = gdx_i, j= gdx_j", [("i", "=", "gdx_i", ""), ("j", "=", "gdx_j", "")]),
            ("i<=ii i1<ii.dim1", [("i", "<=", "ii", ""), ("i1", "<", "ii", "dim1")]),
            ("i < ii, i2 <= ii.dim2", [("i", "<", "ii", ""), ("i2", "<=", "ii", "dim2")]),
            ("i<data.dim1 j<data.dim2 data", [("i", "<", "data", "dim1"), ("j", "<", "data", "dim2")]
             + same("data")),
            ("storexlevel=x.l", [("storexlevel", "=", "x", "l")]),
        ):
            with self.subTest(spec=spec):
                self.assertEqual(self.items(spec), expected)

    def test_load_variants(self):
        for directive in ("$loadDC", "$loadM", "$loadDCM", "$loadR", "$loadDCR"):
            with self.subTest(directive=directive):
                self.assertEqual(self.items("j a=b", directive), [("j", "=", "j", ""), ("a", "=", "b", "")])

    def test_actions_record_origin(self):
        base = self.tree({"g.gms": "\n$gdxin %1\n$load a\n$gdxin\n"})
        pre = pp("x\n$batinclude g data.gdx\n", base_dir=base, dry_run=True)
        self.assertEqual([(a.kind, a.origin.line, a.done) for a in pre.actions],
                         [("gdxin", 2, False), ("load", 3, False), ("gdxin", 4, False)])
        self.assertEqual(pre.actions[0].text, "data.gdx")
        self.assertEqual(pre.pending, pre.actions)

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_gdxloadall(self):
        """"It compares the list of previous declared symbols with the symbols in the GDX file and loads all symbols
        that match. Symbols in GDX that don't exist in GAMS are just ignored." The example is the one of the User's
        Guide: https://www.gams.com/latest/docs/UG_DollarControlOptions.html#DOLLARgdxloadall"""
        base = self.tree()
        run_gams("Sets i / a, b /, j / c, d /, other / e /; Parameters c(i,j) / a.c 1, b.d 2 /, f / 90 /;\n"
                 "Variable x(i); x.up(i) = 5; x.l('b') = 3; Set k(i) / a /; Alias (i,ii);\n"
                 "execute_unload 'trnsport.gdx', c, f, x, i, j, other, k, ii;", base_dir=base, allow_file_io=True)

        def load(source):
            return run_gams(source, base_dir=base, allow_file_io=True)

        ctx = load("Set i,j,k;\nParameter c(i,j);\n$gdxLoadAll trnsport.gdx\nScalar n; n = card(i) + 10*card(k);")
        self.assertEqual(ctx.params["c"].values, {("a", "c"): 1.0, ("b", "d"): 2.0})
        self.assertEqual(ctx.params["n"].values[()], 12.0)
        self.assertNotIn("f", ctx.params)
        ctx = load("Set i; Alias (i,ii); Variable x(i);\n$gdxLoadAll trnsport\nScalar n; n = sum(ii, x.up(ii) + x.l(ii));")
        self.assertEqual(ctx.params["n"].values[()], 13.0)
        # A set of the file with the name of an alias here, as with $load
        for declared in ("Set s, j; Parameter c(s,j); Alias (s,i);", "Set j; Set s; Alias (s,i); Parameter c(i,j);"):
            with self.subTest(declared):
                ctx = load(f"{declared}\n$gdxLoadAll trnsport\nScalar n; n = sum((i,j), c(i,j)) + 10*card(s);")
                self.assertEqual(ctx.params["n"].values[()], 23.0)
        run_gams("Sets i / a /, k / a, b /; execute_unload 'two.gdx', i, k;", base_dir=base, allow_file_io=True)
        with self.assertLogs("opengams", "WARNING") as said:
            ctx = load("Set i; Alias (i,k);\n$gdxLoadAll two.gdx\nScalar n; n = card(i);")
        self.assertEqual(ctx.params["n"].values[()], 1.0)
        self.assertIn("the set k of the file is left out, since it is an alias of i here", "\n".join(said.output))
        # A variable of the file is no set, as $load says too; its labels are not those of the set by chance.
        run_gams("Set sec / a /; Variable i(sec); i.l(sec) = 12; Scalar rate / 7 /; Set k / a /;\n"
                 "execute_unload 'kinds.gdx', sec, i, rate, k;", base_dir=base, allow_file_io=True)
        for declared, name in (("Set sec; Alias (sec,i);", "i"), ("Alias (*,k);", "k")):
            for directive in ("$gdxLoadAll kinds.gdx", f"$gdxin kinds.gdx\n$load {name}"):
                with self.subTest(declared=declared, directive=directive), \
                        self.assertRaisesRegex(OpenGAMSError, rf"\b{name}\b"):
                    load(f"{declared} Scalar rate;\n{directive}")
        # The records outside of the domain are left out, as with $load
        self.assertEqual(load("Set i / a /, j; Parameter c(i,j);\n$onMulti\n$gdxLoadAll trnsport.gdx").params["c"].values,
                         {("a", "c"): 1.0, ("b", "d"): 2.0})
        for source in ("Set i / a /;\n$gdxLoadAll trnsport.gdx", "Parameter i;\n$gdxLoadAll trnsport.gdx",
                       "Set i;\n$gdxLoadAll trnsport.gdx i", "Set i;\n$gdxLoadAll", "Set i;\n$gdxLoadAll no.gdx"):
            with self.subTest(source=source), self.assertRaises(OpenGAMSError) as caught:
                load(source)
            self.assertEqual(caught.exception.line, 2)

    def test_load_without_gdxin(self):
        for src in ("$load a\n", "$gdxin d.gdx\n$gdxin\n$load a\n", "$gdxout o.gdx\n$load a\n"):
            with self.subTest(src=src), self.assertRaises(LexError):
                pp(src)

    def test_loaded_symbols_are_defined(self):
        src = (
            "Set i, j; Parameter a, b;\n$if defined a early\n$gdxin d.gdx\n$load i a=b\n"
            "$if defined a A\n$if defined I I\n$if defined b B\n$if not defined j J\n"
        )
        self.assertEqual(code(pp(src, dry_run=True)), ["Set i, j; Parameter a, b;", "A", "I", "J"])


class SecurityTests(TreeCase):
    CMD = "echo ran >> marker.txt"

    def refused(self, base, fn):
        with self.assertRaises(LexError) as ctx:
            fn()
        self.assertIn("--allow-exec", ctx.exception.message)
        self.assertEqual(list(Path(base).rglob("marker.txt")), [])

    def test_call_refused_however_it_is_reached(self):
        base = self.tree({"c.gms": f"$call {self.CMD}\n", "b.gms": f"%1 {self.CMD}\n"})
        cmd = self.CMD
        for src in (
            f"$call {cmd}",
            f"$CALL {cmd}",
            f"  $call {cmd}",
            f"   $$call {cmd}",
            f"$if 1==1 $call {cmd}",
            f"$if 1==1\n$call {cmd}",
            f"$ifthen 1==0\n$else $call {cmd}\n$endif",
            f"$onlisting call {cmd}",
            f"$set c $call\n%c% {cmd}",
            f"$set c '$call {cmd}'\n%c%",
            "$include c",
            "$batinclude b $call",
            f"$call.checkerrorlevel {cmd}",
            f"$call ={cmd}",
            "$onembeddedcode Python:\nopen('marker.txt','w')\n$offembeddedcode",
            "$onembeddedcodeV Python:\n$offembeddedcode",
        ):
            with self.subTest(src=src):
                self.refused(base, lambda: pp(src, base_dir=base))
                self.refused(base, lambda: pp(src, base_dir=base, dry_run=True))

    def test_call_refused_by_library_entry_points(self):
        base = self.tree()
        src = f"$call {self.CMD}\n"
        for name, fn in (
            ("run_gams", lambda: run_gams(src, base_dir=base)),
            ("runtime", lambda: GAMSRuntime(base_dir=base).run_source(src)),
            ("parse", lambda: parse_gams(src, base_dir=base)),
        ):
            with self.subTest(name=name):
                self.refused(base, fn)

    def test_call_refused_by_cli(self):
        base = self.tree({"m.gms": f"$call {self.CMD}\n"})
        for command in ("run", "check", "export"):
            with self.subTest(command=command):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    status = cli_main([command, os.path.join(base, "m.gms")])
                self.assertNotEqual(status, 0)
                self.assertIn("--allow-exec", err.getvalue())
                self.assertFalse(Path(base, "marker.txt").exists())

    def studio(self, source):
        extra = {"allow_exec": True, "allow_file_io": True, "gams_args": {"scrdir": "."}}
        yield "run", handle_run_request({"source": source, **extra})
        for fmt in ("lp", "mps", "json"):
            yield fmt, handle_export_request({"source": source, "format": fmt, **extra})

    def test_studio_never_executes(self):
        marker = Path(self.tree()) / "marker.txt"
        for source in (f"$call echo ran > '{marker}'\n",
                       f"$onembeddedcode Python:\nopen(r'{marker}','w')\n$offembeddedcode\n"):
            for name, (status, body) in self.studio(source):
                with self.subTest(source=source, name=name):
                    self.assertEqual((status, body["ok"]), (400, False))
                    self.assertIn("--allow-exec", body["error"])
                    self.assertFalse(marker.exists())

    def test_studio_has_no_file_or_environment_access(self):
        secret = "s3cret-value-for-test"
        os.environ["OG_TEST_SECRET"] = secret
        self.addCleanup(os.environ.pop, "OG_TEST_SECRET")
        existing = self.tree({"there.gms": f"$log {secret}\n"}) + "/there.gms"
        for source in (
            "$abort %sysenv.OG_TEST_SECRET%",
            "$set v %SYSENV.OG_TEST_SECRET%\n$abort %v%",
            "$if setenv OG_TEST_SECRET $abort present",
            "$abort %gams.scrdir%",
            "$abort %gams.workdir%",
            "$abort %system.fp%",
            f"$if exist '{existing}' $abort found",
            "$if dexist . $abort found",
            f"$include '{existing}'",
            f"$batinclude '{existing}'",
            f"$libinclude '{existing}'",
            "$onecho > studio_should_not_write.txt\nx\n$offecho",
        ):
            for name, (status, body) in self.studio(source + "\n"):
                with self.subTest(source=source, name=name):
                    self.assertEqual((status, body["ok"]), (400, False))
                    self.assertIn("restricted/Studio", body["error"])
                    self.assertNotIn(secret, body["error"])
        self.assertFalse(os.path.exists("studio_should_not_write.txt"))

    @posix
    def test_allowed_call_runs_in_working_directory_and_sets_errorlevel(self):
        base = self.tree({"sub/c.gms": "$call echo in > where.txt\n"})
        src = (
            "$include sub/c\n$call exit 3\n$if errorlevel 1 one\n$if errorlevel 3 three\n"
            "$if errorlevel 4 four\n$call exit 0\n$if errorlevel 1 stale\n"
        )
        self.assertEqual(code(pp(src, base_dir=base, allow_exec=True)), ["one", "three"])
        self.assertTrue(Path(base, "where.txt").exists())
        self.assertFalse(Path(base, "sub", "where.txt").exists())

    @posix
    def test_checkerrorlevel_raises(self):
        for src in ("x\n$call.checkerrorlevel exit 2", "$oncheckerrorlevel\n$call exit 2"):
            with self.subTest(src=src), self.assertRaises(LexError) as ctx:
                pp(src, base_dir=self.tree(), allow_exec=True)
            self.assertEqual(ctx.exception.line, 2)

    @posix
    def test_setenv_reaches_child(self):
        base = self.tree()
        pp("$setenv OG_CHILD hello\n$call echo $OG_CHILD > out.txt\n", base_dir=base, allow_exec=True)
        self.assertEqual(Path(base, "out.txt").read_text(), "hello\n")
        self.assertNotIn("OG_CHILD", os.environ)

    @posix
    def test_direct_and_nested_quote_commands(self):
        base = self.tree()
        pp("""$call =touch direct\n$call '"touch" "with space"'\n""", base_dir=base, allow_exec=True)
        self.assertEqual(sorted(os.listdir(base)), ["direct", "with space"])

    @posix
    def test_output_of_call_can_be_included(self):
        src = "$call echo generated > g.inc\n$include g.inc\n"
        self.assertEqual(code(pp(src, base_dir=self.tree(), allow_exec=True)), ["generated"])

    @posix
    def test_dry_run_and_skipped_branches_run_nothing(self):
        base = self.tree()
        pre = pp(f"$call {self.CMD}\n", base_dir=base, allow_exec=True, dry_run=True)
        self.assertEqual([(a.kind, a.done) for a in pre.actions], [("call", False)])
        pp(f"$if 1==0 $call {self.CMD}\n$ifthen 1==0\n$call {self.CMD}\n$endif\n", base_dir=base, allow_exec=True)
        self.assertEqual(os.listdir(base), [])

    @posix
    def test_cli_runs_call_exactly_once(self):
        model = (
            f"$call {self.CMD}\npositive variable x; variable z; equation e, c;\n"
            "e.. z =e= x; c.. x =g= 1;\nmodel m /all/;\nsolve m using lp minimizing z;\n"
        )
        for argv in (["run"], ["check"], ["export"], ["export", "--format", "mps"], ["export", "--format", "json"]):
            with self.subTest(argv=argv):
                base = self.tree({"m.gms": model})
                with contextlib.redirect_stdout(io.StringIO()):
                    status = cli_main([*argv, os.path.join(base, "m.gms"), "--allow-exec"])
                self.assertEqual(status, 0)
                self.assertEqual(Path(base, "marker.txt").read_text(), "ran\n")


def log(src, **kw):
    return pp(src, **kw).log


class Base(unittest.TestCase):
    def tmp(self, **files):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = os.path.realpath(directory.name)
        for name, text in files.items():
            path = os.path.join(root, name.replace("__", os.sep) + ".gms")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        return root

    def evals(self, table, prelude=""):
        for expr, want in table:
            with self.subTest(expr=expr):
                self.assertEqual(code(f"{prelude}$eval r {expr}\nx=%r%;"), code(prelude) + [f"x={want};"])

    def assertFails(self, src, line, **kw):
        with self.assertRaises(LexError) as ctx:
            pp(src, **kw)
        self.assertEqual(ctx.exception.line, line, ctx.exception.message)
        return ctx.exception


class Scopes(Base):
    def test_documented_lookup_order(self):
        src = ("$set XXX scoped\n$setLocal XXX local\n$setGlobal XXX global\n$log %XXX%\n"
               "$dropLocal XXX\n$log %XXX%\n$drop XXX\n$log %XXX%\n$dropGlobal XXX\n$log %XXX%\n")
        self.assertEqual(log(src), ["local", "scoped", "global", "%XXX%"])

    def test_visibility_across_include(self):
        root = self.tmp(
            child="$log c %l% %s% %g%\n$setlocal l2 1\n$set s2 1\n$setglobal g2 1\n$include grand\n",
            grand="$log gc %l2% %s2% %g2%\n",
        )
        src = "$setlocal l L\n$set s S\n$setglobal g G\n$include child\n$log p %l2% %s2% %g2%\n"
        self.assertEqual(log(src, base_dir=root), ["c %l% S G", "gc %l2% 1 1", "p %l2% %s2% 1"])

    def test_child_redefinition_does_not_change_parent(self):
        root = self.tmp(child="$set s child\n$setlocal l child\n$log %s% %l%\n")
        src = "$set s parent\n$setlocal l parent\n$include child\n$log %s% %l%\n"
        self.assertEqual(log(src, base_dir=root), ["child child", "parent parent"])

    def test_droplocal_in_child_keeps_parent_local_but_dropglobal_is_global(self):
        root = self.tmp(child="$droplocal l\n$dropglobal g\n")
        src = "$setlocal l 1\n$setglobal g 1\n$include child\n$log %l% %g%\n"
        self.assertEqual(log(src, base_dir=root), ["1 %g%"])

    def test_drop_only_removes_its_own_scope(self):
        for directive, want in (("$drop", "L"), ("$droplocal", "S"), ("$dropglobal", "L")):
            with self.subTest(directive=directive):
                src = f"$set v S\n$setlocal v L\n$setglobal v G\n{directive} v\n$log %v%\n"
                self.assertEqual(log(src), [want])

    def test_names_and_directives_are_case_insensitive(self):
        self.assertEqual(log("$SET MyVar 1\n$SetGlobal Other 2\n$log %myvar%%OTHER%\n$DROP MYVAR\n$log %MyVar%\n"),
                         ["12", "%MyVar%"])

    def test_doc_scoped_to_global_to_local(self):
        src = ("$set MYVAR xxx\n$ifThen set MYVAR\n$  setGlobal MYVAR %MYVAR%\n$  drop MYVAR\n$endIf\n"
               "$if setGlobal MYVAR $log global %MYVAR%\n$ifThen setGlobal MYVAR\n$  setLocal MYVAR %MYVAR%\n"
               "$  dropGlobal MYVAR\n$endIf\n$if setLocal MYVAR $log local %MYVAR%\n"
               "$if not setGlobal MYVAR $log no global\n")
        self.assertEqual(log(src), ["global xxx", "local xxx", "no global"])


class Substitution(Base):
    def test_values(self):
        for setting, want in (
            ("a b   c", "a b   c"),
            ("  padded   ", "padded"),
            ('"a b"', "a b"),
            ("'a b'", "a b"),
            ("'a','b'", "'a','b'"),
            ("", ""),
        ):
            with self.subTest(setting=setting):
                self.assertEqual(code(f"$set v {setting}\nx<%v%>;"), [f"x<{want}>;"])

    def test_quoted_value_followed_by_directive(self):
        r = pp("$set x 'c d' $log hello\n$log %x%\n")
        self.assertEqual(r.log, ["hello", "c d"])

    def test_undefined_and_lone_percent_left_alone(self):
        self.assertEqual(code("x = '%nope% 50% %';"), ["x = '%nope% 50% %';"])

    def test_adjacent_references(self):
        self.assertEqual(code("$set a 1\n$set b 2\nx%a%%b%y"), ["x12y"])

    def test_single_pass_documented_example(self):
        src = "$if not set xxx $set xxx silent\nmymodel.solPrint = %solPrint.%xxx%%;\n"
        self.assertEqual(code(src), ["mymodel.solPrint = %solPrint.silent%;"])

    def test_replacement_is_not_rescanned(self):
        src = "$set a %b%\n$set b deep\nx=%a%;\n"
        self.assertEqual(code(src), ["x=%b%;"])

    def test_substitution_precedes_directive_recognition(self):
        self.assertEqual(log("$set d $$log hi\n%d%\n"), ["hi"])
        self.assertEqual(code("$set e $exit\na;\n%e%\nb;\n"), ["a;"])
        self.assertEqual(code("$set h $$hidden\n   %h% secret\nb;\n"), ["b;"])

    def test_substituted_directive_name_and_variable_name(self):
        self.assertEqual(log("$set d set\n$set n v\n$%d% %n% 7\n$log %v%\n"), ["7"])


class Environment(Base):
    def test_documented_setenv_dropenv_sequence(self):
        name = "OPENGAMS_T_GEORGE"
        src = (f"$log %sysEnv.{name}%\n$setEnv {name} Dantzig\n$log %sysEnv.{name}%\n"
               f"$dropEnv {name}\n$log %sysEnv.{name}%\n")
        with mock.patch.dict(os.environ):
            os.environ.pop(name, None)
            self.assertEqual(log(src), [f"%sysEnv.{name}%", "Dantzig", f"%sysEnv.{name}%"])
            self.assertNotIn(name, os.environ)

    def test_process_environment_read_but_never_modified(self):
        with mock.patch.dict(os.environ, {"OPENGAMS_T_V": "outer"}):
            src = ("$log %sysenv.OPENGAMS_T_V%\n$setenv OPENGAMS_T_V in ner\n$log %sysenv.OPENGAMS_T_V%\n"
                   "$dropenv OPENGAMS_T_V\n$if not setenv OPENGAMS_T_V $log gone\n")
            self.assertEqual(log(src), ["outer", "in ner", "gone"])
            self.assertEqual(os.environ["OPENGAMS_T_V"], "outer")

    def test_setenv_persists_out_of_include(self):
        root = self.tmp(child="$setenv OPENGAMS_T_C 1\n")
        self.assertEqual(log("$include child\n$log %sysenv.OPENGAMS_T_C%\n", base_dir=root), ["1"])

    def test_env_argument_overrides_and_setenv_condition(self):
        src = "$if setenv OPENGAMS_T_E $log %sysenv.OPENGAMS_T_E%\n"
        self.assertEqual(log(src, env={"OPENGAMS_T_E": "over"}), ["over"])


class CommandLine(Base):
    def test_double_dash_is_scoped_and_suppresses_default(self):
        root = self.tmp(child="$log child %n%\n")
        src = "$if not set n $set n 50\n$log %N%\n$include child\n$if not setglobal n $log not global\n$drop n\n$log %n%\n"
        self.assertEqual(log(src, base_dir=root, gams_args={"--N": "5"}), ["5", "child 5", "not global", "%n%"])

    def test_double_dash_hidden_by_local(self):
        self.assertEqual(log("$setlocal n L\n$log %n%\n", gams_args={"--n": "5"}), ["L"])

    def test_double_dash_empty_and_spaces(self):
        src = '$if set e $log [%e%]\n$log %s%\n'
        self.assertEqual(log(src, gams_args={"--e": "", "--s": "display x;"}), ["[]", "display x;"])

    def test_gams_options(self):
        root = self.tmp()
        src = "$log %gams.optdir%\n$log %GAMS.OptDir%\n$log %gams.user1%\n$log [%gams.user2%]\n"
        out = log(src, base_dir=root, gams_args={"optDir": "opt", "user1": "100"})
        self.assertEqual(out, [os.path.join(root, "opt", "")] * 2 + ["100", "[]"])

    def test_directory_options_end_with_separator(self):
        root = self.tmp()
        for name in ("scrdir", "wdir", "workdir", "optdir", "scrDir"):
            with self.subTest(name=name):
                (value,) = log(f"$log %gams.{name}%\n", base_dir=root)
                self.assertTrue(value.endswith(os.sep) and os.path.isabs(value), value)
        self.assertEqual(log("$log %gams.wdir%\n", base_dir=root), [os.path.join(root, "")])


class SystemVariables(Base):
    def test_input_file_parts(self):
        root = self.tmp(child="$log %system.fn%|%system.fe%\n")
        src = "$log %system.fp%|%system.fn%|%system.fe%\n$include child\n"
        out = log(src, base_dir=root, filename="model.gms")
        self.assertEqual(out, [os.path.join(root, "") + "|model|.gms", "model|.gms"])

    def test_incline_is_line_of_current_file(self):
        root = self.tmp(child="\n$log %system.incLine%\n")
        src = "$ontext\nx\n$offtext\n$log %system.incline%\n$include child\n$log %system.incline%\n"
        self.assertEqual(log(src, base_dir=root), ["4", "2", "6"])

    def test_platform(self):
        out = log("$log %system.dirsep%|%system.fileSys%|%system.gamsrelease%\n")
        sep, filesys, release = out[0].split("|")
        self.assertEqual((sep, filesys), (os.sep, "MSNT" if os.name == "nt" else "UNIX"))
        self.assertRegex(release, r"^\d+\.\d+$")

    @unittest.skipUnless(RUST, "new features are only in the Rust engine")
    def test_options_that_the_call_does_not_set(self):
        """"If we do not specify the option on the command line we will get the default value for option page size and
        page width. %gams.mip% remains empty." "We can either use the short or long name."
        https://www.gams.com/latest/docs/UG_DollarControlOptions.html (Command Line Parameters in String Comparison Tests)"""
        def text(name, **args):
            return run_gams(f"Set s / a '%gams.{name}%' /;", gams_args=args).sets["s"].element_descs.get(("a",), "")

        for name, args, want in (("jt", {}, ""), ("jobTrace", {}, ""), ("ide", {}, "0"), ("ps", {}, "0"),
                                 ("pageWidth", {}, "32767"), ("jt", {"jobTrace": "run 1"}, "run 1"),
                                 ("jobTrace", {"jt": "run 1"}, "run 1"), ("pageSize", {"PS": "60"}, "60"),
                                 ("pw", {"-pw": "123"}, "123"), ("pw", {"-pageWidth": "123"}, "123"), ("jt", {"/JT": "run 1"}, "run 1")):
            with self.subTest(name=name, args=args):
                self.assertEqual(text(name, **args), want)
        self.assertEqual(run_gams("Scalar a / 1 /;\n$if not x%gams.jt%==x $exit\na = 2;").params["a"].values[()], 2.0)

    def test_directories_by_either_name(self):
        with tempfile.TemporaryDirectory() as root:
            for names in (("workDir", "wDir"), ("scrDir", "sd")):
                for given in (*names, f"-{names[0]}"):
                    for name in names:
                        with self.subTest(given=given, name=name):
                            self.assertEqual(log(f"$log %gams.{name}%\n", base_dir=root, gams_args={given: "sub"}),
                                             [os.path.join(root, "sub", "")])

    def test_unknown_system_and_gams_names_raise(self):
        for ref in ("%system.nosuchthing%", "%gams.nosuchthing%"):
            with self.subTest(ref=ref):
                self.assertFails(f"a;\nx = {ref};\n", 2)


class Eval(Base):
    def test_arithmetic_and_precedence(self):
        self.evals([
            ("2+3*4", "14"), ("(2+3)*4", "20"), ("2*3**2", "18"), ("2^3+1", "9"), ("10-4-3", "3"),
            ("24/4/2", "3"), ("-3+5", "2"), ("-(2+1)*2", "-6"), ("-2**2", "-4"), ("(-2)**2", "4"),
            ("2**(-1)", "0.5"), ("mod(7,3)", "1"), ("mod(-7,3)", "-1"),
        ])

    def test_rounding_functions(self):
        self.evals([
            ("round(2.5)", "3"), ("round(-2.5)", "-3"), ("round(2.25,1)", "2.3"), ("round(-2.25,1)", "-2.3"),
            ("round(1250,-2)", "1300"), ("floor(-1.5)", "-2"), ("ceil(-1.5)", "-1"), ("trunc(-1.5)", "-1"),
            ("min(3,1,2)", "1"), ("max(3,7,2)", "7"), ("ifthen(2>1,5,6)", "5"), ("ifthen(2<1,5,6)", "6"),
        ])

    def test_logic_and_relations(self):
        self.evals([
            ("1 and 0", "0"), ("1 or 0 and 0", "1"), ("1 xor 1", "0"), ("2 xor 0", "1"), ("not 5", "0"),
            ("not 1=2", "1"), ("(1)xor(1)", "0"), ("2<=2", "1"), ("3>=4", "0"), ("3<>3", "0"),
            ("2+2=4", "1"), ("1<2", "1"), ("2>2", "0"),
        ])

    def test_dollar_on_the_right(self):
        self.evals([("1$(2>1)", "1"), ("1$(1>2)", "0"), ("5$0", "0"), ("(1+4)$1", "5")])

    def test_number_format(self):
        self.evals([
            ("1/3", "0.333333333333333"), ("2/3", "0.666666666666667"), ("10/2", "5"), ("1.5*2", "3"),
            ("1e6", "1000000"), ("0.1+0.2", "0.3"), ("1/0", "+INF"), ("-1/0", "-INF"),
        ])

    def test_documented_compile_time_data(self):
        src = ("Scalar ac 'Avogadro constant' / 6.0221409e+23 /;\n$eval log_ac round(log10(ac))\n"
               "Set d / d0*d%log_ac% /;\n$eval card_d card(d)\n$log %log_ac% %card_d%\n")
        self.assertEqual(log(src), ["24 25"])

    def test_documented_user_symbol_hides_builtin(self):
        src = "Scalar pi /3/;\n$eval myPi pi\n$eval GAMSPi system.pi\n$log %myPi% %GAMSPi%\n"
        self.assertEqual(log(src), ["3 3.14159265358979"])

    def test_card_of_data_statements(self):
        for data, want in (
            ("Set i /i1*i5/;", 5),
            ("Set i 'plants' / a, b, c /;", 3),
            ("Set i /i1*i3, j, k1*k2/;", 6),
            ("Set i /i08*i11/;", 4),
            ("Set i\n/ a 'first, with comma'\n  b /;", 2),
            ("Sets h /x/\n     i /a,b/;", 2),
            ("Set h /x,y/;\nAlias (h, i);", 2),
        ):
            with self.subTest(data=data):
                self.assertEqual(log(f"{data}\n$eval c card(i)\n$log %c%\n"), [str(want)])

    def test_several_scalars(self):
        self.assertEqual(log("Scalars a /2/\n  b 'bee' /3/;\n$eval c a*b\n$log %c%\n"), ["6"])

    def test_eval_overflow(self):
        self.assertEqual(log("$eval a 1e200*1e200\n$eval b -1e200*1e200\n"
                             "$eval c 1e200*1e200-1e200*1e200\n$log %a% %b% %c%"), ["+INF -INF UNDF"])

    def test_eval_quoted_expressions(self):
        self.assertEqual(log("""$eval a '-0.9' $eval b "ceil( -0.9 )" $eval c 'floor(-0.9)'
$log %a% %b% %c%"""), ["-0.9 0 -1"])

    def test_eval_scopes(self):
        root = self.tmp(child="$eval s 1+1\n$evallocal l 1+1\n$evalglobal g 1+1\n$include grand\n",
                        grand="$log %s% %l% %g%\n")
        self.assertEqual(log("$include child\n$log %s% %l% %g%\n", base_dir=root), ["2 %l% 2", "%s% %l% 2"])

    def test_variables_in_expression(self):
        self.assertEqual(log("$set n 4\n$eval n %n%+1\n$eval n %n%*%n%\n$log %n%\n"), ["25"])

    def test_bad_expressions_report_line(self):
        for expr in ("1+", "(1+2", "1+2)", "nosuchname+1", "nosuchfunc(1)", "mod(1)", "card(nothere)", "2 3"):
            with self.subTest(expr=expr):
                self.assertFails(f"a;\n\n$eval x {expr}\n", 3)

    def test_error_inside_include_is_located(self):
        root = self.tmp(child="\n$eval x 1+\n")
        error = self.assertFails("a;\n$include child\n", 2, base_dir=root)
        self.assertEqual(os.path.basename(error.file), "child.gms")
        self.assertEqual([line for _, line in error.include_chain], [2])


class IfLine(Base):
    def test_trailing_code_and_directive(self):
        src = "$if 1==1 a;\n$if 1==2 b;\n$if not 1==2     $log yes\n$if 1==2 $include nothing_here\n"
        r = pp(src)
        self.assertEqual(([x.strip() for x in r.lines if x.strip()], r.log), (["a;"], ["yes"]))

    def test_bare_condition_governs_exactly_next_line(self):
        for head in ("$if", "$ifi", "$ife"):
            with self.subTest(head=head):
                self.assertEqual(code(f"{head} 1==2\na;\nb;\n{head} 1==1\nc;\nd;\n"), ["b;", "c;", "d;"])

    def test_bare_condition_governs_a_directive_line(self):
        self.assertEqual(log("$if set nope\n$log bad\n$log good\n"), ["good"])

    def test_star_after_condition_is_comment(self):
        self.assertEqual(code("$if 1==1   * 5\na;\n"), ["a;"])

    def test_case_sensitivity(self):
        for src, want in (
            ("$if abc==ABC", False), ("$ifi abc==ABC", True), ("$if not abc==ABC", True),
            ("$ifi not abc==ABC", False), ('$IF "A b"=="A b"', True), ('$if "A b"=="a b"', False),
        ):
            with self.subTest(src=src):
                self.assertEqual(code(src + " a;\n"), ["a;"] if want else [])

    def test_string_operators_and_operands(self):
        for cond, want in (
            ("a==a", True), ("a == b", False), ("a = a", True), ("a <> b", True), ("a != a", False),
            ('"a"==a', True), ("'a' == \"a\"", True), ('" a "==a', False), ('" a "==" a "', True),
            ('""==""', True), ("''==\"\"", True), ('""==a', False), ('""', True), ("''", True),
            ('"x"', False), ('"a == b"=="a == b"', True), ("1.0==1", False), ('"%nope%"==""', False),
            ('"%e%"==""', True), ('"%e%a"=="a"', True), ('not "%e%"==""', False),
        ):
            with self.subTest(cond=cond):
                self.assertEqual(code(f"$set e\n$if {cond} a;\n"), ["a;"] if want else [])

    def test_unquoted_empty_expansion_before_directive(self):
        self.assertEqual(log("$set e\n$if %e%== $log empty\n"), ["empty"])

    def test_documented_ife_example(self):
        src = ("Scalar a;\n$ifE (log2(16)^2)=16           a=0;\n$ifE log2(16)^2 == 16          a=1;\n"
               "$ifE NOT round(log2(16)^2-16)  a=2;\n$ifE round(log2(16)^2-16)      a=3;\n"
               "$ifE round(log2(16)^2-17)      a=4;\n")
        self.assertEqual(code(src), ["Scalar a;", "a=0;", "a=1;", "a=2;", "a=4;"])

    def test_ife_numeric_comparison(self):
        for cond, want in (
            ("1.0 == 1", True), ("1.0==1", True), ("1   ==   2", False), ("2+2 == 4", True),
            ("%n% > 3", True), ("%n%<=3", False), ("(1 + 1)=2", True), ("1/3*3 == 1", True),
            ("1e-3 == 0", False), ("not 0", True), ("errorlevel<>0", False),
        ):
            with self.subTest(cond=cond):
                self.assertEqual(code(f"$set n 4\n$ife {cond}  a;\n"), ["a;"] if want else [])


class Predicates(Base):
    def test_exist_and_dexist(self):
        root = self.tmp(data="", sub__inner="")
        for cond, want in (
            ("exist data.gms", True), ("exist data", True), ('exist "data.gms"', True), ("exist nope", False),
            ("exist sub", False), ("dexist sub", True), ("dexist data.gms", False), ("not exist nope", True),
        ):
            with self.subTest(cond=cond):
                self.assertEqual(code(f"$if {cond} a;\n", base_dir=root), ["a;"] if want else [])

    def test_exist_searches_input_file_directory(self):
        root = self.tmp(sub__child="$if exist sibling $log found\n", sub__sibling="")
        self.assertEqual(log("$include sub/child\n", base_dir=root), ["found"])

    def test_variable_predicates(self):
        src = "$set s 1\n$setlocal l 1\n$setglobal g\n"
        for cond, want in (
            ("set s", True), ("set L", True), ("set g", True), ("set nope", False), ("setlocal l", True),
            ("setlocal s", False), ("setglobal g", True), ("setglobal l", False), ("not setglobal s", True),
        ):
            with self.subTest(cond=cond):
                self.assertEqual(code(f"{src}$if {cond} a;\n"), ["a;"] if want else [])

    def test_documented_defined_and_declared(self):
        src = ("Set i;\n$if defined  i $log First: defined\n$if declared i $log First: declared\n"
               "Set i /seattle/;\n$if defined  i $log Second: defined\n$if declared i $log Second: declared\n")
        self.assertEqual(log(src), ["First: declared", "Second: defined", "Second: declared"])

    def test_declared_ignores_skipped_and_commented_declarations(self):
        src = ("$ifthen 1==2\nSet i;\n$endif\n* Set i;\n$ontext\nSet i;\n$offtext\n"
               "$if not declared i $log no\n")
        self.assertEqual(log(src), ["no"])

    def test_errorfree(self):
        self.assertEqual(log("$if errorfree $log ok\n$if not errorFree $log bad\n"), ["ok"])

    def test_unknown_condition_name(self):
        self.assertFails("a;\n$if frobnicated x $log y\n", 2)


class Blocks(Base):
    def test_documented_tagged_example(self):
        src = ('$ifThen.one x == y\ndisplay "it1";\n$elseIf.one a == a\ndisplay "it2";\n$ifThen.two c == c\n'
               'display "it3";\n$endIf.two\n$elseIf.one b == b\ndisplay "it4";\n$endIf.one\n')
        self.assertEqual(code(src), ['display "it2";', 'display "it3";'])

    def test_documented_goto_loop_with_quoted_set(self):
        src = ("$set x a\n$label test\n$ifThen %x% == a $set x 'c' $log $ifThen   with x=%x%\n"
               "$elseIf %x% == b $set x 'k' $log $elseIf 1 with x=%x%\n"
               "$elseIf %x% == c $set x 'b' $log $elseIf 2 with x=%x%\n"
               "$else            $set x 'e' $log $else     with x=%x%\n"
               "$endIf $if not %x% == e $goTo test\n")
        self.assertEqual([m.lower() for m in log(src)],
                         ["$ifthen   with x=a", "$elseif 2 with x=c", "$elseif 1 with x=b", "$else     with x=k"])

    def test_first_true_branch_only(self):
        for value, want in (("1", "a;"), ("2", "b;"), ("3", "c;"), ("4", "d;")):
            with self.subTest(value=value):
                src = (f"$set v {value}\n$ifthene %v%=1\na;\n$elseife %v%=2\nb;\n"
                       "$elseifi %v%==3\nc;\n$else\nd;\n$endif\n")
                self.assertEqual(code(src), [want])

    def test_elseif_case_variants(self):
        src = "$ifthen a==b\n$elseif X==x\nbad;\n$elseifi X==x\ngood;\n$endif\n"
        self.assertEqual(code(src), ["good;"])
        self.assertEqual(code("$iftheni X==x\ngood;\n$endif\n"), ["good;"])

    def test_tags_case_insensitive(self):
        self.assertEqual(code("$ifThen.One 1==2\na;\n$ELSE.ONE\nb;\n$endIf.oNe\n"), ["b;"])

    def test_deep_nesting(self):
        for inner, want in (("1==1", ["deep;", "out;"]), ("1==2", ["out;"])):
            with self.subTest(inner=inner):
                src = ("$ifthen 1==1\n" * 60 + f"$ifthen {inner}\ndeep;\n$endif\n" + "$endif\n" * 60 + "out;\n")
                self.assertEqual(code(src), want)

    def test_nested_inside_false_branch_is_never_taken(self):
        src = ("$ifthen 1==2\n$ifthen 1==1\na;\n$else\nb;\n$endif $log bad\nc;\n"
               "$elseif 1==1\nd;\n$endif $log after\n")
        r = pp(src)
        self.assertEqual(([x.strip() for x in r.lines if x.strip()], r.log), (["d;"], ["after"]))

    def test_text_after_condition_and_else(self):
        src = "$ifthen 1==1 a;\n$else b;\n$endif\n$ifthen 1==2 c;\n$else d;\n$endif\n"
        self.assertEqual(code(src), ["a;", "d;"])

    def test_skipped_branch_is_not_interpreted(self):
        src = ("$ifThen x == y\n$the\n$compiler\ndoesn't\ncomplain \"\n$include nothing\n$abort no\n"
               "x = %system.nosuch%;\n$eval z 1+\n$exit\n$endIf\nok;\n")
        self.assertEqual(code(src), ["ok;"])

    def test_skipped_branch_is_not_substituted(self):
        src = "$set e $endif\n$ifthen a==b\n%e%\nhidden;\n$endif\nok;\n"
        self.assertEqual(code(src), ["ok;"])

    def test_exit_inside_open_ifthen(self):
        self.assertEqual(code("a;\n$ifthen 1==1\n$exit\n$endif\nb;\n"), ["a;"])
        root = self.tmp(child="$ifthen 1==1\n$exit\n$endif\nbad;\n")
        self.assertEqual(code("$include child\nparent;\n", base_dir=root), ["parent;"])

    def test_structural_errors(self):
        for src, line in (
            ("$ifthen.a 1==1\n$endif.b\n", 2),
            ("$ifthen 1==1\n$endif.a\n", 2),
            ("$ifthen.a 1==1\n$endif\n", 2),
            ("$ifthen.a 1==2\n$else.b\n$endif.a\n", 2),
            ("x;\n$else\n", 2),
            ("x;\n$elseif a==a\n", 2),
            ("x;\n$endif\n", 2),
            ("x;\n$ifthen 1==1\n$ifthen 1==1\n$endif\ny;\n", 2),
            ("x;\n$ifthen 1==2\ny;\n", 2),
            ("$ifthen 1==1\n$endif\n$endif\n", 3),
        ):
            with self.subTest(src=src):
                self.assertFails(src, line)

    def test_unclosed_ifthen_in_include_reports_that_file(self):
        root = self.tmp(child="\n$ifthen 1==1\n")
        error = self.assertFails("$include child\n$endif\n", 2, base_dir=root)
        self.assertEqual(os.path.basename(error.file), "child.gms")


class Recognition(Base):
    def test_double_dollar_at_any_column(self):
        for indent in ("", " ", "\t", " " * 40):
            with self.subTest(indent=indent):
                self.assertEqual(log(f"{indent}$$set v 1\n{indent}$$log %v%\n"), ["1"])

    def test_blank_after_dollar_in_column_one(self):
        self.assertEqual(log("$ set v 1\n$  log %v%\n$$ log %v%\n"), ["1", "1"])

    def test_indented_single_dollar_directives(self):
        src = "  $set v 1\n\t$ifthen %v%==1\n    $log yes\n  $else\n    bad;\n  $endif\nok;\n"
        r = pp(src)
        self.assertEqual(([x.strip() for x in r.lines if x.strip()], r.log), (["ok;"], ["yes"]))

    def test_dollar_conditions_stay_code(self):
        for line in (
            "   $(x > 0)", "a(i)$b(i) = 1;", "   $ flag(i)", "   $sum(i, x(i))", "   $myflag(i) = 1",
            "   $log(x(i)) > 0", "   $ if(i)", "   $error(i)", "   $(ord(i) > 1) = 1;",
            "x = y$(z) + 1$set_a(i);",
        ):
            with self.subTest(line=line):
                self.assertEqual(pp(f"x(i)\n{line}\n;").lines[1], line)

    def test_comment_and_ontext_hide_directives(self):
        src = "*$set v 1\n* $$set v 1\n$ontext\n$set v 1\n$$set v 1\n$offtext\n$log %v%\n"
        self.assertEqual(log(src), ["%v%"])

    def test_unknown_directive(self):
        for line in ("$frobnicate", "$$frobnicate", "   $$frobnicate"):
            with self.subTest(line=line):
                self.assertFails(f"a;\n{line} 1\n", 2)


class AuditRegressions(TreeCase):
    def test_execution_time_embedded_code_is_not_gams(self):
        src = (
            "$macro m 1\nembeddedCode Python:\n# see (note\nsets = [m]\n*args\nendEmbeddedCode\n"
            "parameter p; p = 1;\n$if declared p x=1;\n$if declared m y=1;\n$if not defined p z=1;\n"
        )
        self.assertEqual(
            code(src),
            ["embeddedCode Python:", "# see (note", "sets = [m]", "*args", "endEmbeddedCode",
             "parameter p; p = 1;", "x=1;", "y=1;"],
        )
        with self.assertRaises(LexError) as ctx:
            pp("a;\nembeddedCode Python:\npass\n")
        self.assertEqual(ctx.exception.line, 2)

    def test_embedded_code_substitution(self):
        for keyword, expected in (("embeddedCode", "print(5)"), ("embeddedCodeV", "print(%n%)")):
            with self.subTest(keyword=keyword):
                lines = code(f"$set n 5\n{keyword} Python:\nprint(%n%)\nendEmbeddedCode\n")
                self.assertEqual(lines[1], expected)

    def test_uelexist(self):
        for data, label, expected in (
            ("Set i /i1*i3/;", "I2", ["x=1;"]),
            ("Set i /i1*i3/;", "i4", []),
            ("Parameter p(*) / seattle 1 /;", "seattle", ["x=1;"]),
            ("Table t(*,*)\n   a\nb  1\n;", "seattle", []),
            ("Table t(*,*)\n   a\nb  1\n;", "A", ["x=1;"]),
            ("Set i(*);\ni('seattle') = yes;", "Seattle", ["x=1;"]),
            ("Set i(*); display 'seattle';", "seattle", []),
        ):
            with self.subTest(data=data, label=label):
                self.assertEqual(code(f"{data}\n$if uelexist {label} x=1;")[data.count("\n") + 1:], expected)

    def test_hostile_input_raises_lexerror(self):
        base = self.tree({"b.gms": "x = %" + "1" * 5000 + ";\n"})
        for name, src in {
            "parentheses": "$eval x " + "(" * 5000 + "1" + ")" * 5000,
            "signs": "$eval x " + "-" * 50000 + "1",
            "nested if": "$if 1==1 " * 5000 + "x;",
            "option chain": "$onlisting" + " onlisting" * 5000,
            "unicode digit": "$if errorlevel \u00b2 x=1;",
            "nul": "$onecho > a\0b\n$offecho",
        }.items():
            with self.subTest(name=name), self.assertRaises(LexError):
                pp(src, base_dir=base)
        self.assertEqual(code("$batinclude b", base_dir=base), ["x = ;"])

    def test_variable_bomb_is_stopped(self):
        src = "$set a xxxxxxxxxx\n" + "$set a %a%%a%\n" * 60
        with self.assertRaisesRegex(LexError, "exceeds"):
            pp(src)

    def test_line_break_in_a_value_is_refused(self):
        with self.assertRaisesRegex(LexError, "line break"):
            pp("x = %sysenv.V%;", env={"V": "1;\n$call x"})

    def test_goto_leaves_open_blocks(self):
        self.assertEqual(code("$ifthen 1==1\n$goto out\n$endif\nskipped;\n$label out\nx;"), ["x;"])
        with self.assertRaisesRegex(LexError, "into"):
            pp("$goto in\n$ifthen 1==1\n$label in\n$endif\n")

    def test_endless_goto_is_stopped(self):
        with mock.patch("opengams.lang.preprocessor.MAX_JUMPS", 50), self.assertRaisesRegex(LexError, "jumps"):
            pp("$label a\n$goto a\n")

    def test_directives_after_eval(self):
        self.assertEqual(log("$eval x 3 $log hi %x%\n$log %x%\n"), ["hi %x%", "3"])

    def test_repeated_else_never_runs(self):
        for condition, expected in (("1==1", ["a;"]), ("1==0", ["b;"])):
            with self.subTest(condition=condition), self.assertLogs("opengams.lang.preprocessor", "WARNING"):
                self.assertEqual(code(f"$ifthen {condition}\na;\n$else\nb;\n$else\nc;\n$endif\n"), expected)

    def test_unset_solver_option_is_empty(self):
        self.assertEqual(code("$if not '%gams.mip%'=='' x=1;\n$if '%gams.mip%'=='' y=1;"), ["y=1;"])

    def test_assumptions_need_pending_work(self):
        src = "Set i / %undefined% /;\n"
        with self.assertRaisesRegex(LexError, "not known at compile time"):
            pp(src + "$ife card(i)>0 x=1;")
        pre = pp("$gdxin a.gdx\nSet i;\n$load i\n$ife card(i)>0 x=1;\n$ife not card(i)>0 y=1;\n",
                 dry_run=True)
        self.assertEqual(code(pre), ["Set i;"])
        self.assertEqual([origin.line for origin, _ in pre.assumptions], [4, 5])

    def test_files_and_variables_of_pending_code(self):
        src = (
            "$onembeddedcode Python:\nos.environ['MODE'] = 'on'\nopen('made.gms', 'w')\n$offembeddedcode\n"
            "$if not exist made.gms $abort missing\n$include made.gms\n"
            '$ifi "%sysenv.mode%"=="on" x=1;\n$ife %sysenv.mode%>1 y=1;\nz=1;\n'
        )
        with mock.patch.dict(os.environ):
            os.environ.pop("mode", None)
            os.environ.pop("MODE", None)
            pre = pp(src, base_dir=self.tree(), allow_exec=True, dry_run=True)
            self.assertEqual(code(pre), ["z=1;"])
            self.assertEqual({origin.line for origin, _ in pre.assumptions}, {5, 6, 7, 8})
            self.assertEqual(code(src.replace("mode%>1", "mode%==2"), base_dir=self.tree(), allow_exec=True,
                                  dry_run=True, env={"mode": "2"}), ["y=1;", "z=1;"])


class CompileTimeMatchesRuntime(TreeCase):
    """$eval and $ife must see the same data as the running model after redeclarations."""

    SWITCHES = ("", "$onmulti\n", "$onmultir\n", "$offmulti\n")

    def values(self, body, expression):
        """The expression's value at compile time and at run time."""
        params = run_gams(f"{body}\n$eval n {expression}\nScalar c, r;\nc = %n%;\nr = {expression};\n").params
        return params["c"].get(()), params["r"].get(())

    def test_onmultir_replaces_set_members(self):
        src = (
            "Set i /a/;\n$onmultir\nSet i /b/;\n$eval n card(i)\nScalar c /%n%/, actual, taken;\nactual = card(i);\n"
            "$ife card(i)=1 taken = 1;\n$ife card(i)=2 taken = 2;\n"
        )
        params = run_gams(src).params
        self.assertEqual([params[name].get(()) for name in ("c", "actual", "taken")], [1.0, 1.0, 1.0])

    def test_switch_sequences(self):
        for body, expected in (
            ("Set i /a/;\n$onmulti\nSet i /b/;", 2),
            ("Set i /a,b/;\n$onmulti\nSet i /b,c/;", 3),
            ("Set i /a/;\n$onmultir\nSet i /b,c/;\n$offmulti\n$onmulti\nSet i /d/;", 3),
            ("Set i /a/;\n$onmulti\nSet i /b,c/;\n$onmultir\nSet i /d/;", 1),
            ("Set i /a/;\n$onmultir\nSet i /b,c/;\nSet i /d/;", 1),
            ("Set i /a/;\n$onmultir\n$offmultir\n$onmulti\nSet i /b/;", 2),
            ("Set i /a,b/;\n$onmultir\nSet i;", 2),
            ("Set i /a,b/;\n$onmultir\nSet i / /;", 0),
            ("Set i /a,b/, j /x/;\n$onmultir\nSet i /c/;\nAlias (i, k);", 1),
        ):
            with self.subTest(body=body):
                self.assertEqual(self.values(body, "card(i)"), (expected, expected))

    def test_scalars_and_parameters(self):
        for kind in ("Scalar", "Parameter"):
            for switch in self.SWITCHES:
                for second, expected in ((f"{kind} a /2/;", 2.0), (f"{kind} a;", 1.0)):
                    body = f"{kind} a /1/;\n{switch}{second}"
                    if "$onmulti" not in switch and "/" in second:
                        with self.subTest(body=body), self.assertRaisesRegex(EvaluationError, "already got its data"):
                            self.values(body, "a")
                        continue
                    with self.subTest(body=body):
                        self.assertEqual(self.values(body, "a"), (expected, expected))

    def test_every_redeclaration_sequence_agrees(self):
        for expression, declarations in (
            ("card(i)", ("Set i /a,b/;", "Set i /b,c,d/;", "Set i;", "Set i / /;")),
            ("a", ("Scalar a /1/;", "Scalar a /2/;", "Scalar a;", "Scalar a / /;")),
            ("a", ("Parameter a /1/;", "Parameter a /2/;", "Parameter a;", "Parameter a / /;")),
        ):
            steps = [switch + declaration + "\n" for switch in self.SWITCHES for declaration in declarations]
            for first, second in itertools.product(steps, repeat=2):
                body = declarations[0] + "\n" + first + second
                try:
                    compiled, actual = self.values(body, expression)
                except EvaluationError as exc:  # UG_DollarControlOptions, "$onMulti"
                    self.assertIn("already got its data", str(exc))
                    continue
                self.assertEqual(compiled, actual, body)

    def test_empty_data(self):
        for kind in ("Scalar", "Parameter"):
            for switches, expected in (
                ("$onmultir\n", 0.0),
                ("$onmultir\n$offmulti\n", 0.0),
                ("$onempty\n$onmultir\n", 0.0),
                ("$onmulti\n", 1.0),
            ):
                body = f"{kind} a /1/;\n{switches}{kind} a / /;"
                with self.subTest(body=body):
                    self.assertEqual(self.values(body, "a"), (expected, expected))
        for switches, expected in (("$onmultir\n", 0), ("$onempty\n$onmultir\n", 0), ("$onmulti\n", 2)):
            body = f"Set i /a,b/;\n{switches}Set i / /;"
            with self.subTest(body=body):
                self.assertEqual(self.values(body, "card(i)"), (expected, expected))

    def test_empty_indexed_parameter_is_not_a_scalar(self):
        with self.assertRaisesRegex(LexError, "value of p"):
            pp("Set i /a/;\nParameter p(i) / /;\n$eval n p\n")

    def test_empty_data_clears_indexed_parameter(self):
        for switch, expected in (("$onmulti", {("a",): 1.0}), ("$onmultir", {})):
            with self.subTest(switch=switch):
                ctx = run_gams(f"Set i /a/;\nParameter p(i) /a 1/;\n{switch}\nParameter p(i) / /;\n")
                self.assertEqual(nonzero(ctx.params["p"]), expected)

    def test_switch_inside_include_is_undone(self):
        for option, expected in (("", 2), ("$onglobal\n", 1)):
            with self.subTest(option=option):
                base = self.tree({"inc.gms": "$onmultir\n"})
                pre = pp(f"{option}Set i /a/;\n$include inc\nSet i /b/;\n$eval n card(i)\n$log %n%", base_dir=base)
                self.assertEqual(pre.log, [str(expected)])

    def test_replaced_labels_remain_unique_elements(self):
        self.assertEqual(code("Set i /a/;\n$onmultir\nSet i /b/;\n$if uelexist a x=1;")[-1], "x=1;")

    def test_data_replacing_a_load_is_known(self):
        head = "$gdxin f.gdx\nSet i;\n$load i\n"
        self.assertEqual(log(head + "$onmultir\nSet i /a,b/;\n$eval n card(i)\n$log %n%", dry_run=True), ["2"])
        added = pp(head + "$onmulti\nSet i /a,b/;\n$ife card(i)=2 x=1;", dry_run=True)
        self.assertEqual(len(added.assumptions), 1)

    def test_domain_supplied_by_a_later_declaration(self):
        ctx = run_gams("Set i /a/;\nParameter p;\nParameter p(i);\np(i) = 3;\n")
        self.assertEqual(ctx.params["p"].values, {("a",): 3.0})


class DataBeforeAssignments(TreeCase):
    """GAMS applies all data statements first."""

    SYMBOLS = {
        "scalar": ("Scalar a /1/;", "Scalar a;", "Scalar a /2/;", "a = {};"),
        "parameter": ("Parameter a /1/;", "Parameter a;", "Parameter a /2/;", "a = {};"),
        "indexed": ("Set i /x/;\nParameter a(i) /x 1/;", "Parameter a(i);", "Parameter a(i) /x 2/;", "a('x') = {};"),
        "table": ("Set i /x/;\nTable a(i,i)\n   x\nx  1\n;", "Parameter a(i,i);", "Table a(i,i)\n   x\nx  2\n;",
                  "a('x','x') = {};"),
    }

    def test_redeclaration_without_data_does_not_hide_an_assignment(self):
        for kind, (first, bare, data, assign) in self.SYMBOLS.items():
            for switch in ("$onmulti", "$onmultir"):
                for value in (9, 1):  # 1 repeats the initial value
                    with self.subTest(kind=kind, switch=switch, value=value):
                        ctx = run_gams("\n".join([first, assign.format(value), bare, switch, bare, data]))
                        self.assertEqual(list(nonzero(ctx.params["a"]).values()), [value])

    def test_redeclaration_without_data_keeps_values(self):
        for kind, (first, bare, data, assign) in self.SYMBOLS.items():
            for switch in ("", "$onmulti", "$onmultir"):
                with self.subTest(kind=kind, switch=switch):
                    ctx = run_gams("\n".join([first, assign.format(9), switch, bare]))
                    self.assertEqual(list(nonzero(ctx.params["a"]).values()), [9.0])
                    self.assertEqual(list(nonzero(ctx.initial_params["a"]).values()), [1.0])

    def test_data_before_any_assignment_is_accepted(self):
        for kind, (first, bare, data, assign) in self.SYMBOLS.items():
            for switch in ("$onmulti", "$onmultir"):
                with self.subTest(kind=kind, switch=switch):
                    ctx = run_gams("\n".join([first, bare, switch, data, assign.format(9)]))
                    self.assertEqual(list(nonzero(ctx.params["a"]).values()), [9.0])
                    self.assertEqual(list(nonzero(ctx.initial_params["a"]).values()), [2.0])

    def test_other_statements_that_change_a_symbol(self):
        for change in ("option clear=a;", "option kill=a;", "for(a = 1 to 1, b = 2);", "loop(i, a = 1);"):
            with self.subTest(change=change):
                ctx = run_gams(f"Set i /x/;\nScalar a /1/, b;\n{change}\n$onmulti\nScalar a /2/;")
                self.assertEqual(ctx.initial_params["a"].get(()), 2)
                self.assertEqual(ctx.params["b"].get(()) if change.startswith("for") else ctx.params["a"].get(()),
                                 2 if change.startswith("for") else int(change.startswith("loop")))

    def test_sets(self):
        for switch in ("$onmulti", "$onmultir"):
            for change in ("i('b') = yes;", "i('a') = no;", "option clear=i;"):
                with self.subTest(switch=switch, change=change):
                    ctx = run_gams(f"Set i(*) /a/;\n{change}\n{switch}\nSet i /a,c/;")
                    expected = "abc" if "yes" in change else "c" if "no" in change else ""
                    self.assertEqual(ctx.sets["i"].element_set, {(k,) for k in expected})

    def test_domain_supplied_after_a_change(self):
        for change in ("option clear=p;", "option kill=p;", "p = 0;"):
            for switch in ("$onmulti", "$onmultir"):
                for data in ("Parameter p(i) /x 2/;", "Table p(i,i)\n   x\nx  2\n;"):
                    with self.subTest(change=change, switch=switch, data=data):
                        source = f"Set i /x/;\nParameter p;\n{change}\n{switch}\n{data}"
                        if change == "p = 0;":
                            with self.assertRaisesRegex(EvaluationError, "arity mismatch"):
                                run_gams(source)
                            continue
                        ctx = run_gams(source)
                        self.assertFalse(ctx.params["p"].values)

    def test_domain_supplied_with_data_and_no_change(self):
        for switch in ("$onmulti", "$onmultir"):
            with self.subTest(switch=switch):
                ctx = run_gams(f"Set i /x/;\nParameter p;\n{switch}\nParameter p(i) /x 2/;")
                self.assertEqual(ctx.params["p"].values, {("x",): 2.0})

    def test_execute_load_marks_only_loaded_symbols(self):
        base = self.tree()
        run_gams("Set s /u/;\nScalar A /5/, other /6/;\nexecute_unload 'one.ogdx.json', A, s;\n"
                 "execute_unload 'two.ogdx.json', A, s, other;", base_dir=base)
        head = "Set i /x/, s /u/, r /v/;\nScalar a /1/, other /1/;\nParameter b(i) /x 1/;\nTable t(i,i)\n   x\nx  1\n;\n"
        untouched = {
            "other": "Scalar other /2/;",
            "b": "Parameter b(i) /x 2/;",
            "t": "Table t(i,i)\n   x\nx  2\n;",
        }
        for load in ("execute_load 'one.ogdx.json', A, s;", "execute_load 'two.ogdx.json', A, s;"):
            for switch in ("$onmulti", "$onmultir"):
                start = f"{head}{load}\n{switch}\n"
                with self.subTest(load=load, switch=switch):
                    for name, data in untouched.items():
                        params = run_gams(start + data, base_dir=base).params
                        self.assertEqual(list(params[name].values.values()), [2.0])
                        self.assertEqual(params["a"].get(()), 5.0)
                    self.assertIn(("w",), run_gams(start + "Set r /w/;", base_dir=base).sets["r"].elements)
                    for data in ("Scalar a /2/;", "Set s /w/;"):
                        ctx = run_gams(start + data, base_dir=base)
                        self.assertEqual(ctx.params["a"].get(()), 5)
                        self.assertEqual(ctx.sets["s"].elements, [("u",)])


MANAGE_WB = os.environ.get("OPENGAMS_MANAGE_WB_DIR")


@unittest.skipUnless(MANAGE_WB, "OPENGAMS_MANAGE_WB_DIR is not set")
class ManageWBGate(unittest.TestCase):
    """Preprocesses the real entry points in a disposable copy, without running anything."""

    BASELINE = ["RegGtapName=GHA", "bridgeFile=BaseBridge_GHA_GTAP_9", "lastYear=2100", "nlpSolver=ipopt"]

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        source, root = Path(MANAGE_WB), Path(cls._tmp.name).resolve()
        for folder in ("inc", "mac", "opt"):
            shutil.copytree(source / folder, root / folder)
        (root / "gui").mkdir()
        shutil.copy(source / "gui" / "manage.xml", root / "gui")
        for name in ("gtapSamV6.gms", "run.gms"):
            shutil.copy(source / name, root)
        os.symlink(source / "dat", root / "dat")
        # Left behind by "Prepare GTAP SAM" and by a baseline run
        shutil.copytree(root / "inc" / "shockFiles", root / "reg" / "GHA" / "sim")
        (root / "res" / "GHA").mkdir(parents=True)
        (root / "res" / "GHA" / "GHA_BaU.gdx").touch()
        cls.root = root

    def preprocess(self, name, task, *settings):
        subprocess.run([sys.executable, self.root / "mac" / "settings.py", task, *settings], check=True)
        before = sorted(self.root.rglob("*"))
        pre = pp(
            (self.root / name).read_text(encoding="utf-8"),
            base_dir=str(self.root),
            filename=name,
            allow_exec=True,
            dry_run=True,
            gams_args={"optdir": "opt"},
        )
        self.assertEqual(sorted(self.root.rglob("*")), before)
        self.assertEqual(len(pre.lines), len(pre.source_map.origins))
        self.assertNotRegex(pre.text, r"(?m)^\s*\$\$")
        self.assertFalse(any(a.done for a in pre.actions if a.kind == "call"))
        return pre

    def test_prepare_gtap_sam(self):
        pre = self.preprocess("gtapSamV6.gms", "Prepare GTAP SAM", "Version=gtapData9", "regName=GHA",
                              "QCPSolver=IPOPT")
        self.assertIn('vfm("land",ag,rg)  = 0;', pre.text)

    def test_baseline(self):
        pre = self.preprocess("run.gms", "Baseline", "lastSimYear=2050", "shk_file=none", *self.BASELINE)
        self.assertIn("option cns=ipopt;", pre.text)
        self.assertRegex(pre.text, r"xfac\(fpChl,a,v,t\)/max\(1\.E-3,abs\(xfac\.l\(fpChl,a,v,t-1\)\)\*1\)")

    def test_simulation(self):
        for shock in ("none", "numtest"):
            with self.subTest(shock=shock):
                pre = self.preprocess("run.gms", "Simulation", "lastSimYear=2030", f"shk_file={shock}",
                                      "bauFile=GHA_BaU", *self.BASELINE)
                self.assertIn(f"{shock}.inc", {os.path.basename(o.file) for o in pre.source_map.origins})


if __name__ == "__main__":
    unittest.main()
