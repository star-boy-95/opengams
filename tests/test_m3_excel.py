"""Built-in GDXXRW replacement (opengams/gdx/excel.py)."""

from __future__ import annotations

import importlib.util
import math
import os
import re
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from opengams.errors import OpenGAMSError
from opengams.gdx import excel
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.excel import is_gdxxrw, run_gdxxrw
from opengams.gdx.model import ACRONYM, EPS, NA, UNDF, GdxSymbol, is_eps, is_na

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None


class _Dir(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def text(self, name: str, content: str) -> None:
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w", encoding="utf-8") as handle:
            handle.write(content)

    def run_(self, command: str) -> str:
        with self.assertLogs("opengams", "DEBUG") as logs:
            excel._log.debug("start")  # assertLogs fails when nothing at all is logged
            out = run_gdxxrw(command, self.dir)
        self.logs = "\n".join(logs.output)
        return out

    def assertFails(self, command: str, pattern: str) -> None:
        with self.assertRaisesRegex(OpenGAMSError, pattern):
            self.run_(command)


class CommandLineTests(_Dir):
    def test_is_gdxxrw(self) -> None:
        for command in (
            "gdxxrw a.xlsx",
            "GDXXRW.EXE input=%x%/a.gdx O=b.xlsx",
            "=gdxxrw a.gdx",
            "'=gdxxrw.exe' a.gdx",
            r'"C:\GAMS dir\GdxXrw.exe" i="a & b.xlsx"',
            "gdxxrw 'i=a;b.xlsx' rng='x|y'!A1",
        ):
            self.assertTrue(is_gdxxrw(command), command)
        for command in (
            "gdxxrw a; rm x",
            "gdxxrw a | tee log",
            "gdxxrw a > log",
            "gdxxrw a && b",
            "gdxxrw `id`",
            "gdxxrw $(id)",
            'gdxxrw "i=$(id)"',
            "gdxxrw a\nrm x",
            "cp a b",
            "gdxdump a.gdx",
            "",
        ):
            self.assertFalse(is_gdxxrw(command), command)

    def test_quotes_blanks_parameter_files(self) -> None:
        self.assertEqual(
            excel._words("""i='a b.xlsx' input="c d" "o=e f" MaxDupeErrors = 100 x =1 p= q rng='Proto-Sam'!A1 r\\s"""),
            ["i=a b.xlsx", "input=c d", "o=e f", "MaxDupeErrors=100", "x=1", "p=q", "rng=Proto-Sam!A1", "r\\s"],
        )
        self.text("sub/one.txt", "* comment with ; and '\n  @sub//two.txt\n   par=a rng=S!A1 rDim=1\n")
        self.text("sub/two.txt", "set=b rng=S!C1 RDIM=2 trace=3\n")
        command = excel._parse(r"gdxxrw dir\in.xlsx @sub//one.txt SE=0", lambda p: self.path(os.path.normpath(p)))
        self.assertEqual(command.opts, {"i": r"dir\in.xlsx", "trace": 3})
        self.assertEqual([(e.kind, e.name) for e in command.entries], [("set", "b"), ("par", "a")])
        self.assertEqual(command.entries[0].opts, {"rng": "S!C1", "rdim": 2})
        self.assertEqual(command.entries[1].opts, {"rng": "S!A1", "rdim": 1, "skipempty": 0})

    def test_ranges(self) -> None:
        self.assertEqual(excel._range("Proto-Sam!A1"), ("Proto-Sam", 1, 1, None, None))
        self.assertEqual(excel._range("'My ''x'''!b2:D9"), ("My 'x'", 2, 2, 9, 4))
        self.assertEqual(excel._range("Sheet!"), ("Sheet", 1, 1, None, None))
        self.assertEqual(excel._range("$AA$10..AB11"), ("", 10, 27, 11, 28))
        for bad in ("S!A0", "S!B2:A1", "myName", "S!A1:B2:C3"):
            with self.assertRaises(OpenGAMSError, msg=bad):
                excel._range(bad)

    def test_errors_before_openpyxl_is_needed(self) -> None:
        self.text("a.xlsx", "")
        self.assertFails("gdxxrw a.xlsx par=x bogus=1", "unknown or unsupported option 'bogus'")
        self.assertFails("gdxxrw a.xlsx par=x reCalc=y", "reCalc")
        self.assertFails("gdxxrw a.xlsx runMacros=1 par=x", "runmacros.*Save the values")
        self.assertFails("gdxxrw a.xlsx rdim=1 par=x", "must follow")
        self.assertFails("gdxxrw a.xlsx par=x stray", "unknown argument")
        self.assertFails("gdxxrw a.xlsx 'par=x", "unterminated")
        self.assertFails("gdxxrw missing.xlsx par=x", "file not found")
        self.assertFails("gdxxrw a.xlsx @missing.txt", "file not found")
        self.assertFails("gdxxrw a.xlsx; rm x", "not a plain gdxxrw call")

    def test_missing_openpyxl(self) -> None:
        self.text("a.xlsx", "")
        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            self.assertFails("gdxxrw a.xlsx par=x rng=S!A1", re.escape('pip install "opengams[excel]"'))

    def test_xls_missing_reader_and_refused_output_leave_files_alone(self):
        self.text("in.xls", "original")
        self.text("out.gdx", "previous")
        with mock.patch.dict(sys.modules, {"xlrd": None}):
            self.assertFails("gdxxrw in.xls o=out.gdx par=p", re.escape('in.xls: reading .xls needs xlrd. Run pip install "opengams[excel]"'))
        self.assertFails("gdxxrw out.gdx o=in.xls par=p", "in.xls.*read-only.*xlsx")
        for name, expected in (("in.xls", "original"), ("out.gdx", "previous")):
            with open(self.path(name), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), expected)

    def test_find_file(self) -> None:
        asked = []

        def find(path: str):
            asked.append(path)
            return None

        with self.assertRaisesRegex(OpenGAMSError, "file not found"):
            run_gdxxrw(r"gdxxrw dat\x.xlsx par=a", self.dir, find)
        self.assertEqual(asked, [os.path.normpath("dat/x.xlsx")])

    @unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
    def test_output_is_never_a_file_found_elsewhere(self) -> None:
        import openpyxl

        self.text("template/out.xlsx", "keep")
        write_gdx(self.path("d.gdx"), [GdxSymbol("p", "par", 1, domain=["*"], records={("a",): 1.0})])
        finder = lambda name: self.path("d.gdx" if name == "d.gdx" else "template/out.xlsx")
        run_gdxxrw("gdxxrw d.gdx o=out.xlsx par=p", self.dir, finder)
        self.assertEqual(openpyxl.load_workbook(self.path("out.xlsx")).active["A1"].value, "a")
        with open(self.path("template/out.xlsx")) as handle:
            self.assertEqual(handle.read(), "keep")


@unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
class _Excel(_Dir):
    def book(self, name: str = "in.xlsx", **sheets: list) -> None:
        import openpyxl

        workbook = openpyxl.Workbook()
        workbook.remove(workbook.active)
        for title, rows in sheets.items():
            sheet = workbook.create_sheet(title)
            for row in rows:
                sheet.append(row)
        workbook.save(self.path(name))

    def gdx(self, name: str) -> dict:
        with GdxFile(self.path(name)) as handle:
            return {s.name: handle.load(s.name).records for s in list(handle.symbols.values())}

    def make_gdx(self, name: str, *symbols: tuple) -> None:
        write_gdx(self.path(name), [GdxSymbol(n, k, d, domain=["*"] * d, records=r) for n, k, d, r in symbols])

    def cells(self, name: str, sheet: str) -> dict:
        import openpyxl

        book = openpyxl.load_workbook(self.path(name), data_only=True)
        return {c.coordinate: c.value for row in book[sheet].iter_rows() for c in row if c.value is not None}

    def formulas(self, name: str, sheet: str) -> dict:
        import openpyxl

        return {c.coordinate: c.value for row in openpyxl.load_workbook(self.path(name))[sheet].iter_rows() for c in row}

    def patch_xml(self, name: str, part: str, old: str, new: str) -> None:
        with zipfile.ZipFile(self.path(name)) as archive:
            parts = {n: archive.read(n) for n in archive.namelist()}
        text = parts.get(part, b"").decode()
        if old:
            self.assertRegex(text, old)
            parts[part] = re.sub(old, new, text, count=1).encode()
        else:
            parts[part] = new.encode()
        with zipfile.ZipFile(self.path(name), "w") as archive:
            for key, data in parts.items():
                archive.writestr(key, data)


class ReadTests(_Excel):
    def test_trace_options(self):
        self.book(S=[["a", 7]])
        for option in ("trace=2", "trace 2"):
            self.text("opts.txt", option)
            for arg in (option, "@opts.txt"):
                for files in ("in.xlsx o=out.gdx", "out.gdx o=out.xlsx"):
                    text = self.run_(f"gdxxrw {arg} {files} par=p rng=S!A1 rdim=1")
                    self.assertIn("par=p rng=S!A1", text)
        self.assertEqual(self.cells("out.xlsx", "S")["B1"], 7)

    def test_acronyms_survive_reordering(self):
        from opengams import run_gams

        self.book(S=[["a", "TaxFree"], ["b", "Deferred"], ["c", "taxfree"], ["d", 7], ["e", "NA"]])
        run_gams("""$call gdxxrw in.xlsx acronyms=1 par=p rng=S!A1 rdim=1
acronyms Deferred, TaxFree;
parameter p(*);
$gdxin in.gdx
$load p
$gdxin
abort$(p('a')<>TaxFree or p('b')<>Deferred) 'wrong acronym';
""", base_dir=self.dir, allow_exec=True)
        self.assertFails("gdxxrw in.gdx o=new/out.xlsx par=p rng=S!A1 rdim=1", "TaxFree.*acronyms=1")
        self.assertFalse(os.path.exists(self.path("new")))
        self.run_("gdxxrw in.gdx o=out.xlsx par=p rng=S!A1 rdim=1 acronyms=1")
        values = self.cells("out.xlsx", "S")
        self.assertEqual([values[f"B{i}"] for i in range(1, 6)], ["TaxFree", "Deferred", "TaxFree", 7, "NA"])
        write_gdx(self.path("special.gdx"), [GdxSymbol("p", "par", 0, records={(): ACRONYM})], acronyms=["inf"])
        self.assertFails("gdxxrw special.gdx o=out.xlsx par=p acronyms=1", "acronyms=1.*inf.*Rename")
        self.assertEqual(self.cells("out.xlsx", "S"), values)

    def test_input_and_output_cannot_be_replaced_by_later_arguments(self):
        from pathlib import Path

        self.book("m.xlsx", S=[["a", 7]])
        self.make_gdx("x.gdx", ("p", "par", 1, {("a",): 7}))
        self.book("report.xlsx", S=[["old", 42]])
        self.make_gdx("report.gdx", ("p", "par", 1, {("old",): 42}))
        self.text("opts.txt", "output=report.gdx")
        before = {p: p.read_bytes() for p in Path(self.dir).iterdir()}
        for args, kind in (
            ("o=report new.xlsx i=x.gdx", "input"),
            ("o=report new.gdx i=m.xlsx", "input"),
            ("i=m.xlsx i=x.gdx", "input"),
            ("input=x.gdx i=x.gdx", "input"),
            ("i=x.gdx o=other.xlsx o=report.xlsx", "output"),
            ("m.xlsx o=other.gdx @opts.txt", "output"),
        ):
            with self.subTest(args=args):
                self.assertFails(f"gdxxrw {args} par=p", f"two {kind} files.*double quotes")
                self.assertEqual({p: p.read_bytes() for p in Path(self.dir).iterdir()}, before)
        self.run_('gdxxrw o="report new.gdx" i=m.xlsx par=p rng=S!A1 rdim=1')
        self.run_('gdxxrw o="report new.xlsx" i=x.gdx par=p rng=S!A1 rdim=1')
        self.assertEqual(self.gdx("report new.gdx")["p"], {("a",): 7})
        self.assertEqual(self.cells("report new.xlsx", "S")["B1"], 7)

    def test_new_output_folders(self):
        self.book(S=[["a", 7]])
        self.assertFails("gdxxrw in.xlsx o=tmp/o.gdx par=p rng=NoSheet!A1", "no sheet")
        self.assertFalse(os.path.exists(self.path("tmp")))
        self.text("blocked", "old")
        self.assertFails("gdxxrw in.xlsx o=blocked/o.gdx par=p rng=S!A1 rdim=1", "blocked is a file, not a folder")
        self.run_("gdxxrw in.xlsx o=tmp/o.gdx par=p rng=S!A1 rdim=1")
        self.assertFails("gdxxrw tmp/o.gdx o=blocked/sub/o.xlsx par=p rdim=1", "blocked is a file, not a folder")
        self.run_("gdxxrw tmp/o.gdx o=reports/new/o.xlsx par=p rng=S!A1 rdim=1")
        self.assertEqual(self.cells("reports/new/o.xlsx", "S")["B1"], 7)

    def test_spaces_in_filenames(self):
        from opengams import run_gams

        self.book("base year.xlsx", S=[["a", 7]])
        self.text("tax rates.inc", "scalar tax /3/;")
        run_gams("""$include "tax rates.inc"
$call gdxxrw "base year.xlsx" o="trade data.gdx" par=p rng=S!A1 rdim=1 trace 2
$call gdxxrw "trade data.gdx" o="new report.xlsx" par=p rng=S!A1 rdim=1 trace=2
execute_unload "tax results.gdx", tax;
""", base_dir=self.dir, allow_exec=True)
        self.assertEqual(self.cells("new report.xlsx", "S")["B1"], 7)
        self.assertEqual(self.gdx("tax results.gdx")["tax"][()], 3)
        for code in ("$include tax rates.inc", "$call gdxxrw base year.xlsx par=p",
                     '$call gdxxrw "trade data.gdx" o=new report.xlsx par=p',
                     "scalar tax; execute_unload tax results.gdx, tax;",
                     "scalar tax; execute_unload tax results 2025.gdx, tax;",
                     "scalar tax; execute_unload tax results, tax;"):
            with self.subTest(code=code), self.assertRaisesRegex(OpenGAMSError, "quotes"):
                run_gams(code, base_dir=self.dir, allow_exec=True)

    def test_unlabelled_amounts_are_reported_in_the_listing(self):
        from opengams import run_gams
        from opengams.reporting.listing import generate_listing

        self.book(Trade=[[None, "y1", None, "y3"], ["a", 1, 45, None], [None, -2], ["b", 3, None, 4]])
        with self.assertLogs("opengams", "WARNING") as log:
            ctx = run_gams("$call gdxxrw in.xlsx par=p rng=Trade!A1:D4", base_dir=self.dir, allow_exec=True)
        for text in ("\n".join(log.output), generate_listing(ctx)):
            for token in ("in.xlsx", "Trade", "C2", "B3", "2 value(s)", "sum 43"):
                self.assertIn(token, text)
            self.assertNotIn("C4", text)
            self.assertNotIn(self.dir, text)
        self.assertEqual(len(self.gdx("in.gdx")["p"]), 3)

    def test_no_warning_for_blank_or_zero_amounts_with_labels(self):
        self.book(S=[[None, "x", None, "y"], ["a", 0], [], ["b", None, None, 0]])
        self.assertNotIn("warning", self.run_("gdxxrw in.xlsx par=p rng=S!A1:D4"))
        self.book(S=[[None, "x"]])
        self.assertIn("no data", self.run_("gdxxrw in.xlsx par=p rng=S!A1:B2"))
        self.assertFails("gdxxrw in.xlsx par=p rng=Miss!A1", "Choose one of: S")

    def test_empty_rows_and_unlabelled_totals(self):
        self.book(S=[[None, "x"], ["a", 1], ["b", 2], [None, "=PRODUCT(B2:B3)"], [None, "memo"], ["c", 3]])
        out = self.run_("gdxxrw in.xlsx par=p rng=S!A1:B5")
        self.assertIn("S!B4", out)
        self.assertNotIn("missing row", out)
        self.assertEqual(self.gdx("in.gdx")["p"], {("a", "x"): 1, ("b", "x"): 2})
        self.assertIn("Row 6 is the first populated row not read", self.run_("gdxxrw in.xlsx par=p rng=S!A1"))
        self.book(S=[[None, "x"], ["=NOW()", 2]])
        self.assertFails("gdxxrw in.xlsx par=p rng=S!A1:B2", "S!A2")

    def test_warning_examples_are_limited_to_five(self):
        self.book(S=[[None, "x"], ["a", 1]] + [[None, 2]] * 8)
        out = self.run_("gdxxrw in.xlsx par=p rng=S!A1:B10")
        self.assertIn("8 value(s), first at B3, B4, B5, B6, B7 (numeric sum 16)", out)
        self.book(S=[[str(i), "=NOW()"] for i in range(8)])
        out = self.run_("gdxxrw in.xlsx par=p rng=S!A1 rdim=1")
        self.assertIn("8 formula cell(s)", out)
        self.assertNotIn("B6", out + self.logs)

    def test_getting_started_trade_example(self):
        from pathlib import Path

        from opengams import run_gams

        guide = (Path(__file__).resolve().parents[1] / "docs/GETTING_STARTED.md").read_text(encoding="utf-8")
        example = guide.split("### A small Excel round trip")[1].split("```gams")[1].split("```")[0]
        self.book("Trade data.xlsx", Trade=[[None, "sigma", "eta"], ["grain", 1.4, 0.6], ["dairy", 1.6, 0.7]])
        run_gams(example, base_dir=self.dir, allow_exec=True)
        self.assertEqual(self.cells("checked.xlsx", "Trade"), self.cells("Trade data.xlsx", "Trade"))

    def test_1904_dates_match_the_workbook_serial(self):
        import datetime

        import openpyxl

        book = openpyxl.Workbook()
        book.epoch = openpyxl.utils.datetime.CALENDAR_MAC_1904
        book.active.append(["date", datetime.date(2025, 1, 1)])
        book.active.append(["raw", 44196])
        book.save(self.path("in.xlsx"))
        self.run_("gdxxrw in.xlsx par=p rng=Sheet!A1:B2 rdim=1")
        self.assertEqual(self.gdx("in.gdx")["p"], {("date",): 44196, ("raw",): 44196})

    def test_labels_trimmed_and_numbers(self) -> None:  # trap 1
        self.book(S=[[None, 2014.0, " x "], [" TOFP", 1, 2], [2014.0, 3, None], [True, 4, None], [2.5, 5, None]])
        self.run_("gdxxrw in.xlsx par=p rng=S!A1")
        self.assertEqual(
            self.gdx("in.gdx")["p"],
            {("TOFP", "2014"): 1, ("TOFP", "x"): 2, ("2014", "2014"): 3, ("TRUE", "2014"): 4, ("2.5", "2014"): 5},
        )

    def test_values_zeros_and_specials(self) -> None:  # trap 2
        texts = ["EPS", "+Inf", "-inf", "NA", "Undef", "12", "abc", "#DIV/0!", True, False, 0, None, "  "]
        self.book(S=[[f"k{i}", v] for i, v in enumerate(texts)])
        out = self.run_("gdxxrw in.xlsx par=p rng=S!A1 rdim=1")
        got = {k[0]: v for k, v in self.gdx("in.gdx")["p"].items()}
        self.assertEqual(sorted(got), sorted(f"k{i}" for i in range(9)))
        self.assertTrue(is_eps(got["k0"]) and is_na(got["k3"]))
        self.assertEqual((got["k1"], got["k2"], got["k8"]), (math.inf, -math.inf, -1.0))
        for key in ("k4", "k5", "k6", "k7"):  # text is never silently a number
            self.assertTrue(math.isnan(got[key]) and not is_na(got[key]), key)
        self.assertIn("Use numeric cells in Excel", out)
        self.assertRegex(out, "3 cell.s. are not numbers.*S!B6='12'")
        self.run_("gdxxrw in.xlsx par=p rng=S!A1 rdim=1 squeeze=n")
        self.assertEqual(len(self.gdx("in.gdx")["p"]), 11)

    def test_sets(self) -> None:  # trap 2
        self.book(
            S=[["a", "first"], ["b", None], ["c", 0]],
            T=[[None, "x", "y", "z", "w"], ["a", "Y", "no", 0, None], ["b", "yes", "N", 1, "text"]],
        )
        self.run_("gdxxrw in.xlsx set=s rng=S!A1 rdim=1 set=t rng=T!A1 rdim=1 cdim=1")
        got = self.gdx("in.gdx")
        self.assertEqual(got["s"], {("a",): "first", ("b",): "", ("c",): "0"})
        self.assertEqual(set(got["t"]), {("a", "x"), ("b", "x"), ("b", "z"), ("b", "w")})
        self.run_("gdxxrw in.xlsx dset=d rng=S!A1 rdim=1")
        self.assertEqual(set(self.gdx("in.gdx")["d"].values()), {""})
        self.run_("gdxxrw in.xlsx dset=d rng=S!A1 rdim=1 dSetText=Yes")
        self.assertEqual(self.gdx("in.gdx")["d"][("a",)], "first")

    def test_dimension_defaults(self) -> None:  # trap 3
        self.book(S=[[None, "x", "y"], ["a", 1, 2], ["b", 3, 4]], T=[["x", "y"], [1, 2]], U=[["a", 7]], V=[[5]])
        self.run_("gdxxrw in.xlsx par=both rng=S! par=rows rng=S!A2 rdim=1 par=cols rng=T!A1 cdim=1 "
                  "par=one rng=U!A1 dim=1 par=scalar rng=V!A1 dim=0")
        got = self.gdx("in.gdx")
        self.assertEqual(got["both"], {("a", "x"): 1, ("a", "y"): 2, ("b", "x"): 3, ("b", "y"): 4})
        self.assertEqual(got["rows"], {("a",): 1, ("b",): 3})
        self.assertEqual(got["cols"], {("x",): 1, ("y",): 2})
        self.assertEqual((got["one"], got["scalar"]), ({("a",): 7}, {(): 5}))
        self.assertFails("gdxxrw in.xlsx par=p rng=S! rdim=1 cdim=1 dim=3", "do not fit")
        self.assertFails("gdxxrw in.xlsx dset=p rng=S! rdim=2", "exactly one")

    def test_blank_levels(self) -> None:
        self.book(S=[[None, "va", "depr", None], [None, "old", None, None], ["a", 1, 2, 9], [None, 7, 7, None],
                     ["b", 3, None, None]])
        self.run_("gdxxrw in.xlsx par=p rng=S!A1 rdim=1 cdim=2")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a", "va", "old"): 1, ("a", "depr", ""): 2, ("b", "va", "old"): 3})

    def test_skip_empty(self) -> None:
        rows = [["a", 1], [None, None], ["b", 2], [None, None], [None, None], ["c", 3], [None, None, "note"]]
        self.book(S=rows)
        for option, expected in (("", "ab"), ("se=0", "a"), ("se=2", "abc"), ("rng=S!A1:B9", "abc")):
            self.run_(f"gdxxrw in.xlsx par=p rng=S!A1 rdim=1 {option}")
            self.assertEqual("".join(k[0] for k in self.gdx("in.gdx")["p"]), expected, option)

    def test_a_date_format_does_not_change_numbers(self) -> None:
        import openpyxl

        numbers = [60.0, 59.0, 0.0, 1e-9, 1 / 3, 45300.123456789, 2.4e-6, -5.5, 1e10]
        for form in ("0.00%", "yyyy-mm-dd", "hh:mm:ss", "[h]:mm"):
            with self.subTest(form):
                self.book(S=[[f"r{i}", x] for i, x in enumerate(numbers)])
                book = openpyxl.load_workbook(self.path("in.xlsx"))
                for (cell,) in book["S"]["B1:B9"]:
                    cell.number_format = form
                book["S"].merge_cells("B1:C1")
                book.save(self.path("in.xlsx"))
                self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1 squeeze=n par=q rng=S!C1 dim=0 cmerge=2")
                self.assertEqual(list(self.gdx("in.gdx")["p"].values()), numbers)
                self.assertEqual(self.gdx("in.gdx")["q"], {(): 60})

    def test_nothing_is_read_beyond_the_range(self) -> None:
        for rows, labels, both in (([["a", 10], ["b", 20]], "A1:A2 rdim=1", "A1:B2 rdim=1"), ([["a", "b"], [10, 20]], "A1:B1 cdim=1", "A1:B2 cdim=1")):
            self.book(S=rows)
            self.assertFails(f"gdxxrw in.xlsx par=p rng=S!{labels}", "ends before the numbers, which start at " + ("B1" if "rdim" in labels else "A2"))
            for option in ("", "values=yn", "values=sparse"):
                self.run_(f"gdxxrw in.xlsx set=s rng=S!{labels} {option}")
                self.assertEqual(self.gdx("in.gdx")["s"], {("a",): "", ("b",): ""}, option)
            self.run_(f"gdxxrw in.xlsx par=p rng=S!{both} set=s rng=S!{both}")
            self.assertEqual(self.gdx("in.gdx"), {"p": {("a",): 10, ("b",): 20}, "s": {("a",): "10", ("b",): "20"}})
        self.assertFails("gdxxrw in.xlsx set=s rng=S!A1:A2 rdim=2", "ends before the labels do")

    def test_merged_cells(self) -> None:
        import openpyxl

        self.book(S=[[None, "g", None], [None, "x", "y"], ["a", 1, 2]])
        workbook = openpyxl.load_workbook(self.path("in.xlsx"))
        workbook["S"].merge_cells("B1:C1")
        workbook.save(self.path("in.xlsx"))
        self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1 cdim=2")
        self.assertEqual(set(self.gdx("in.gdx")["p"]), {("a", "g", "x"), ("a", "", "y")})
        self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1 cdim=2 cMerge=1")
        self.assertEqual(set(self.gdx("in.gdx")["p"]), {("a", "g", "x"), ("a", "g", "y")})

    def test_duplicates(self) -> None:
        self.book(S=[["a", 1], ["A", 2], ["b", 3]])
        self.assertFails("gdxxrw in.xlsx par=p rng=S! rdim=1", "duplicate record")
        self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1 maxDupeErrors=1")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 1, ("b",): 3})
        self.run_("gdxxrw in.xlsx dset=d rng=S! rdim=1")
        self.assertEqual(list(self.gdx("in.gdx")["d"]), [("a",), ("b",)])
        self.assertFails("gdxxrw in.xlsx par=p rng=S!A1:B1 rdim=1 par=p rng=S!A2:B2 rdim=1", "duplicate record")

    def test_index_sheet(self) -> None:
        self.book(
            Layout=[
                ["title"],
                [None, None, None, "rdim", "cdim", "dim"],
                [None, None, None, None, None, None, "se=0"],
                ["par", "p", "data!A1", 1],
                [None, None, None],
                ["par ", "q", "data!D1", 1.0, " "],
                ["set", "gone", "nowhere!A1", 1],
                ["dset", "d", "Data!A1", 1],
                ["par", "scalar", "data!B1", None, None, 0],
            ],
            data=[["a", 1, None, "b", 2], [None, None, None, None, None], ["c", 3]],
        )
        out = self.run_("gdxxrw in.xlsx o=out.gdx index=Layout!A2")
        got = self.gdx("out.gdx")
        self.assertEqual(sorted(got), ["d", "p", "q", "scalar"])
        self.assertEqual(got["p"], {("a",): 1})  # se=0 from the sheet applies to what follows
        self.assertEqual((got["q"], got["scalar"]), ({("b",): 2}, {(): 1}))
        self.assertIn("no sheet for gone", out)

    @unittest.skipUnless(importlib.util.find_spec("xlrd"), "needs xlrd")
    def test_xls_notices_and_dates_only_in_the_range(self):
        from pathlib import Path

        from opengams import run_gams
        from opengams.reporting.listing import generate_listing

        source = Path(__file__).with_name("fixtures") / "blank-and-date.xls"
        shutil.copyfile(source, self.path("input.xls"))
        with self.assertLogs("opengams", "WARNING") as log:
            ctx = run_gams("$call gdxxrw input.xls par=p rng=S!A1:B8 rdim=1", base_dir=self.dir, allow_exec=True)
        for text in ("\n".join(log.output), generate_listing(ctx)):
            self.assertEqual(text.count("7 empty text cell(s)"), 1, text)
            self.assertIn("B2, B3, B4, B5, B6.", text)
            self.assertNotIn(self.dir, text)
        self.assertEqual(self.gdx("input.gdx")["p"], {("base",): 42})
        self.assertNotIn("empty text", self.run_("gdxxrw input.xls par=p rng=S!A1:B1 rdim=1"))
        self.assertFails("gdxxrw input.xls par=p rng=S!J10 dim=0", "invalid date at S!J10")

    @unittest.skipUnless(importlib.util.find_spec("xlrd"), "needs xlrd")
    def test_wrong_excel_extension(self):
        from pathlib import Path

        self.book("in.xls", S=[["a", 7]])
        self.assertFails("gdxxrw in.xls par=p", "Rename it to end in .xlsx")
        shutil.copyfile(Path(__file__).with_name("fixtures") / "trade1900.xls", self.path("in.xlsx"))
        self.assertFails("gdxxrw in.xlsx par=p", "Rename it to end in .xls")

    @unittest.skipUnless(importlib.util.find_spec("xlrd"), "needs xlrd")
    def test_xls_dates_and_range(self):
        from pathlib import Path

        from opengams import run_gams

        for year, serial in [(1900, 45658.5), (1904, 44196.5)]:
            source = Path(__file__).with_name("fixtures") / f"trade{year}.xls"
            shutil.copyfile(source, self.path("prix été.XLS"))
            run_gams('$call gdxxrw "prix été.XLS" o=data.gdx par=p rng="PRIX ÉTÉ!B2:D4" '
                     'par=q rng=Dates!A1:B2 rdim=1\n', allow_exec=True, base_dir=self.dir)
            got = self.gdx("data.gdx")
            self.assertEqual(got["p"], {("café", "rate"): 1.25, ("café", "date"): serial, ("grain", "rate"): -15})
            self.assertEqual(got["q"], {("2025-01-01",): 45, ("enabled",): -1})
            self.assertEqual(Path(self.path("prix été.XLS")).read_bytes(), source.read_bytes())
        self.assertFails('gdxxrw "prix été.XLS" par=p rng=missing!B2', "missing.*Prix été, Dates")
        self.text("bad.xls", "junk")
        self.assertFails("gdxxrw bad.xls par=p", "bad.xls.*cannot read .xls")

    def test_bad_input(self) -> None:
        self.book(S=[["a", 1]])
        self.assertFails("gdxxrw in.xlsx par=p rng=Nope!A1", "no sheet named 'Nope'")
        self.assertFails("gdxxrw in.xlsx", "no symbols")
        self.assertFails("gdxxrw in.xlsx var=x.l", "cannot be read")
        self.assertFails("gdxxrw in.xlsx par=p o=out.xlsx", "should end in")
        self.text("junk.xlsx", "junk")
        self.assertFails("gdxxrw junk.xlsx par=p", "junk.xlsx.*BadZipFile")
        self.patch_xml("in.xlsx", "xl/worksheets/sheet1.xml", "</sheetData>", '</sheetData><mergeCells><mergeCell ref="C1:XFD1048576"/></mergeCells>')
        self.assertFails("gdxxrw in.xlsx par=p", "in.xlsx: merged areas are implausibly large")
        self.patch_xml("in.xlsx", "xl/worksheets/sheet1.xml", '<mergeCell ref="C1:XFD1048576"/>',
                       '<mergeCell ref="Z1:A500000"/><mergeCell ref="A1:Z500000"/>')
        self.assertFails("gdxxrw in.xlsx par=p", "in.xlsx: merged areas are implausibly large")
        self.book(S=[["a" * 9000, 1]])
        with open(self.path("in.xlsx"), "rb") as handle:
            data = bytearray(handle.read())
        at = -1  # the sizes that the directory states need not be true
        while (at := data.find(b"PK\x01\x02", at + 1)) >= 0:
            data[at + 24:at + 28] = bytes(4)
        with open(self.path("in.xlsx"), "wb") as handle:
            handle.write(data)
        with mock.patch.object(excel, "_MAX_UNZIPPED", 5000):
            self.assertFails("gdxxrw in.xlsx par=p", "in.xlsx.*(implausibly large|BadZipFile)")
        self.book(S=[["a", 1]])
        self.patch_xml("in.xlsx", "xl/worksheets/sheet1.xml", "</sheetData>", "")
        self.assertFails("gdxxrw in.xlsx par=p", "in.xlsx: ParseError")
        self.patch_xml("in.xlsx", "xl/worksheets/sheet1.xml", "",
                       '<!DOCTYPE x [<!ENTITY a "aaaa">]><worksheet/>')
        self.assertFails("gdxxrw in.xlsx par=p rng=S!A1", "DTD")

    def test_huge_claimed_size(self) -> None:
        import openpyxl

        self.book(S=[["a", 1]])
        workbook = openpyxl.load_workbook(self.path("in.xlsx"))
        workbook["S"]["XFD1048576"].number_format = "0.00"
        workbook.save(self.path("in.xlsx"))
        self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 1})


class WriteTests(_Excel):
    def test_layout_order_and_values(self) -> None:
        self.make_gdx(
            "d.gdx",
            ("p", "par", 2, {("b", "y"): 1.5, ("b", "x"): EPS, ("a", "x"): math.inf, ("a", "y"): NA}),
            ("one", "par", 1, {("2014",): -math.inf, ("u",): UNDF}),
            ("s", "set", 1, {("a",): "text", ("b",): ""}),
            ("t", "set", 2, {("a", "x"): ""}),
            ("z", "par", 0, {}),
        )
        self.run_("gdxxrw d.gdx par=p rng=P!A1 par=one rng=One! set=s rng=S! set=t rng=T! par=z rng=Z!B2")
        self.assertEqual(os.listdir(self.dir).count("d.xlsx"), 1)
        # rows and columns follow the order of the labels in the GDX file (b before a, y before x)
        cells = self.cells("d.xlsx", "P")
        labels = [cells["A2"], cells["A3"], cells["B1"], cells["C1"]]
        with GdxFile(self.path("d.gdx")) as handle:
            uels = handle.uels
        self.assertEqual(labels, sorted(["a", "b"], key=uels.index) + sorted(["x", "y"], key=uels.index))
        at = {(cells[f"A{r}"], cells[f"{c}1"]): cells[f"{c}{r}"] for r in (2, 3) for c in "BC"}
        self.assertEqual(at, {("b", "y"): 1.5, ("b", "x"): "Eps", ("a", "x"): "+Inf", ("a", "y"): "NA"})
        self.assertEqual(self.cells("d.xlsx", "One"), {"A1": "2014", "A2": "-Inf", "B1": "u", "B2": "Undf"})
        self.assertEqual(self.cells("d.xlsx", "S"), {"A1": "b", "B1": "a", "B2": "text"})  # b comes first in the file
        self.assertEqual(self.cells("d.xlsx", "T"), {"A2": "a", "B1": "x", "B2": "Y"})
        self.assertEqual(self.cells("d.xlsx", "Z"), {"B2": 0})
        self.run_("gdxxrw d.gdx o=eps.xlsx par=p rng=P!A1 epsOut=0")
        self.assertIn(0, self.cells("eps.xlsx", "P").values())

    def test_locked_workbook_keeps_previous_data(self):
        from pathlib import Path

        self.book(S=[["a", 1]])
        self.run_("gdxxrw in.xlsx par=p rng=S!A1 rdim=1")
        path = Path(self.path("in.xlsx"))
        before = path.read_bytes()
        with mock.patch.object(os, "replace", side_effect=PermissionError):
            self.assertFails("gdxxrw in.gdx o=in.xlsx par=p rng=S!A1 rdim=1", "in.xlsx.*Close the workbook")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_open_range_warns_before_clearing_and_keeps_the_rest(self):
        import openpyxl
        from openpyxl.chart import BarChart, Reference

        from opengams import run_gams
        from opengams.reporting.listing import generate_listing

        book = openpyxl.Workbook()
        sheet = book.active
        sheet["A1"] = "=1+2"
        sheet["H8"] = "=2+3"
        sheet["J20"] = 0
        other = book.create_sheet("Notes")
        other["A1"] = "=1+1"
        other["A1"].number_format = "0.00%"
        chart = BarChart()
        chart.add_data(Reference(other, min_col=1, min_row=1))
        other.add_chart(chart, "B1")
        book.save(self.path("out.xlsx"))
        self.make_gdx("d.gdx", ("p", "par", 2, {("a", "x"): 9}))
        command = "gdxxrw d.gdx o=out.xlsx par=p rng=Sheet!B2"
        with self.assertLogs("opengams", "WARNING") as log:
            ctx = run_gams(f"execute '{command}';", base_dir=self.dir, allow_exec=True)
        for text in (log.output[0], generate_listing(ctx)):
            self.assertIn("out.xlsx", text)
            self.assertIn("Sheet!B2:J20 will clear 2", text)
        book.save(self.path("out.xlsx"))
        self.assertIn("Sheet!B2:J21 will clear 2", self.run_(command + ":J21"))
        result = openpyxl.load_workbook(self.path("out.xlsx"))
        self.assertEqual(result.active["A1"].value, "=1+2")
        self.assertIsNone(result.active["H8"].value)
        self.assertEqual(result["Notes"]["A1"].value, "=1+1")
        self.assertEqual(result["Notes"]["A1"].number_format, "0.00%")
        self.assertEqual(len(result["Notes"]._charts), 1)
        self.assertNotIn("will clear", self.run_(command))

    def test_clears_old_cells(self) -> None:  # trap 4
        import openpyxl
        from openpyxl.styles import Font

        old = [["keep", "keep", "keep"], ["keep", None, "old", "old"], ["keep", "old", 1, 2], ["keep", "old", 3, 4]]
        self.book("out.xlsx", S=old, T=old)
        workbook = openpyxl.load_workbook(self.path("out.xlsx"))
        workbook["S"]["D4"].font = Font(bold=True)
        workbook.save(self.path("out.xlsx"))
        self.make_gdx("d.gdx", ("p", "par", 2, {("a", "x"): 9}))
        self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=S!B2 par=p rng=T!B2:C3")
        keep = {"A1": "keep", "B1": "keep", "C1": "keep", "A2": "keep", "A3": "keep", "A4": "keep"}
        new = {"C2": "x", "B3": "a", "C3": 9}
        self.assertEqual(self.cells("out.xlsx", "S"), {**keep, **new})
        self.assertEqual(self.cells("out.xlsx", "T"), {**keep, **new, "D2": "old", "D3": 2, "B4": "old", "C4": 3, "D4": 4})
        self.assertTrue(openpyxl.load_workbook(self.path("out.xlsx"))["S"]["D4"].font.bold)
        self.assertFails("gdxxrw d.gdx o=out.xlsx par=p rng=S!B2:B3", "does not fit")

    def sheet_with_areas(self) -> bytes:
        """A1:A3 with numbers, B1:B3 one formula over them, D1:E2 merged."""
        import openpyxl
        from openpyxl.worksheet.formula import ArrayFormula

        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "S"
        for r in (1, 2, 3):
            sheet.cell(r, 1, r)
            sheet.cell(r, 2, 0)
        sheet["B1"] = ArrayFormula("B1:B3", "=2*A1:A3")
        sheet["D1"] = "heading"
        sheet.merge_cells("D1:E2")
        book.save(self.path("out.xlsx"))
        with open(self.path("out.xlsx"), "rb") as file:
            return file.read()

    def test_part_of_an_array_formula_is_never_overwritten(self) -> None:
        before = self.sheet_with_areas()
        self.make_gdx("d.gdx", ("s", "par", 0, {(): 7}), ("p", "par", 1, {("a",): 5, ("b",): 6}),
                      ("q", "par", 1, {("a",): 5, ("b",): 6, ("c",): 7}))
        for what in ("s rng=S!B1:B1 dim=0", "s rng=S!B2:B2 dim=0", "s rng=S!B3 dim=0", "p rng=S!A1:B2 rdim=1", "p rng=S!B3:C4 rdim=1",
                     "p rng=S!A3:B4 cdim=1", "p rng=S!A1:B2 rdim=1 merge", "p rng=S!A1:B2 rdim=1 clear"):
            with self.subTest(what):
                if "merge" in what or "clear" in what:
                    self.sheet_with_areas()
                    self.patch_xml("out.xlsx", "xl/worksheets/sheet1.xml", '<c r="A1"[^>]*><v>1</v></c>',
                                   '<c r="A1" t="inlineStr"><is><t>a</t></is></c>')
                    with open(self.path("out.xlsx"), "rb") as file:
                        before = file.read()
                self.assertFails(f"gdxxrw d.gdx o=out.xlsx par={what}", "S!B1:B3 holds one formula for all its cells")
                with open(self.path("out.xlsx"), "rb") as file:
                    self.assertEqual(file.read(), before)
        for what in ("q rng=S!A1:B3 rdim=1", "p rng=S!A1:B3 rdim=1", "p rng=S!A1 rdim=1"):  # the formula goes as a whole
            self.sheet_with_areas()
            self.run_(f"gdxxrw d.gdx o=out.xlsx par={what}")
            self.assertEqual(self.cells("out.xlsx", "S")["B2"], 6, what)
        self.sheet_with_areas()
        self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=S!G1:H3 rdim=1")
        self.assertIn("ArrayFormula", str(self.formulas("out.xlsx", "S")["B1"]))

    def test_no_value_goes_into_the_inside_of_merged_cells(self) -> None:
        before = self.sheet_with_areas()
        self.make_gdx("d.gdx", ("s", "par", 0, {(): 7}), ("p", "par", 1, {("a",): 5, ("b",): 6}))
        for what, cell in (("s rng=S!E1:E1 dim=0", "E1"), ("s rng=S!D2:D2 dim=0", "D2"), ("p rng=S!C1:D2 rdim=1", "D2"),
                           ("p rng=S!D1:E2 rdim=1", "E1"), ("p rng=S!D2:E3 rdim=1", "D2")):
            with self.subTest(what):
                self.assertFails(f"gdxxrw d.gdx o=out.xlsx par={what}", f"cannot write to S!{cell}: .*merged cells D1:E2")
                with open(self.path("out.xlsx"), "rb") as file:
                    self.assertEqual(file.read(), before)
        self.run_("gdxxrw d.gdx o=out.xlsx par=s rng=S!D1:D1 dim=0")
        self.assertEqual(self.cells("out.xlsx", "S")["D1"], 7)

    def test_no_cell_outside_the_range_changes(self) -> None:
        import openpyxl

        self.make_gdx("d.gdx", ("p0", "par", 0, {(): 7}), ("p1", "par", 1, {("a",): 5, ("b",): 6}),
                      ("p2", "par", 2, {("a", "a"): 5, ("b", "b"): 6}), ("none", "par", 2, {}))
        labels = [["a", "b", "a", "b"], ["b", "a", "=1+2", 4], ["a", 3, "a", 5], ["b", 6, 7, "=A1"]]
        written = 0
        for name, rdim in (("p0", 0), ("p1", 0), ("p1", 1), ("p2", 0), ("p2", 1), ("p2", 2), ("none", 1)):
            for area in ("A1:A1", "A1:A2", "A1:B1", "B2:B2", "A1:B2", "B1:C4", "A2:D3", "A1:C3"):
                for option in ("", "merge", "clear"):
                    self.book("out.xlsx", S=labels, T=labels)
                    before = {t: self.formulas("out.xlsx", t) for t in "ST"}
                    try:
                        self.run_(f"gdxxrw d.gdx o=out.xlsx par={name} rng=T!{area} rdim={rdim} {option}")
                        written += 1
                    except OpenGAMSError:
                        inside = set()
                    else:
                        inside = {c.coordinate for row in openpyxl.Workbook().active[area.partition(":")[0]:area.partition(":")[2]] for c in row}
                    after = {t: self.formulas("out.xlsx", t) for t in "ST"}
                    changed = {c for c in before["T"] | after["T"] if before["T"].get(c) != after["T"].get(c)}
                    self.assertLessEqual(changed, inside, (name, rdim, area, option))
                    self.assertEqual(after["S"], before["S"])
        self.assertGreater(written, 50)

    def test_merge_and_clear_stay_within_the_range(self) -> None:
        self.make_gdx("d.gdx", ("p", "par", 1, {("a",): 5}))
        for what, rows in (("rng=S!A1:A2 rdim=1", [["a", "=1+2"], ["b", "=3+4"]]), ("rng=S!A1:B1 cdim=1", [["a", "b"], ["=1+2", "=3+4"]])):
            for option in ("merge", "clear"):
                with self.subTest(what, option=option):
                    self.book("out.xlsx", S=rows)
                    with open(self.path("out.xlsx"), "rb") as file:
                        before = file.read()
                    self.assertFails(f"gdxxrw d.gdx o=out.xlsx par=p {what} {option}", "p does not fit into the range")
                    with open(self.path("out.xlsx"), "rb") as file:
                        self.assertEqual(file.read(), before)

    def test_merge_and_clear(self) -> None:
        old = [[None, "x", "y"], ["a", 1, 2], ["b", 3, 4]]
        self.book("out.xlsx", S=old, T=old)
        self.make_gdx("d.gdx", ("p", "par", 2, {("B", "Y"): 9, ("c", "x"): 8}))
        out = self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=S!A1 merge par=p rng=T!A1 clear")
        base = {"B1": "x", "C1": "y", "A2": "a", "A3": "b"}
        self.assertEqual(self.cells("out.xlsx", "S"), {**base, "B2": 1, "C2": 2, "B3": 3, "C3": 9})
        self.assertEqual(self.cells("out.xlsx", "T"), {**base, "C3": 9})
        self.assertIn("1 record(s) have no matching labels", out)

    def test_a_label_that_is_there_twice_gives_a_warning(self) -> None:
        self.make_gdx("d.gdx", ("p", "par", 1, {("a",): 5}), ("q", "par", 1, {("b",): 5}))
        for option, rest in (("merge", 1), ("clear", None)):
            for what, rows, place in (("rdim=1", [["a", 1], ["A", 2], ["b", 3], ["b", 4]], "B"), ("cdim=1", [["a", "A", "b"], [1, 2, 3]], "2")):
                with self.subTest(what, option=option):
                    self.book("out.xlsx", S=rows)
                    out = self.run_(f"gdxxrw d.gdx o=out.xlsx par=p rng=S!A1 {what} {option}")
                    self.assertIn(f"p: 2 {'rows' if place == 'B' else 'columns'} have the label 'a'. Only the last one gets the new value", out)
                    self.assertNotIn("label 'b'", out)
                    cells = self.cells("out.xlsx", "S")
                    self.assertEqual([cells.get("B1" if place == "B" else "A2"), cells["B2"]], [rest, 5])

    def test_bare_symbol_before_parameter_file(self) -> None:  # as gtapSamV6.gms calls it
        self.book("out.xlsx", Layout=[["index"], ["par"]], macro=[["old"]])
        self.make_gdx("d.gdx", ("macro", "par", 1, {("gdp",): 2.0}), ("q", "par", 1, {("a",): 1.0}))
        self.text("how.txt", "par=q rng=Proto-Sam!A1 rdim=1\npar=macro rng=MACRO!A3 rdim=1\n")
        out = self.run_("gdxxrw d.gdx O=out.xlsx par=macro @how.txt")
        self.assertIn("without rng ignored", out)
        self.assertEqual(self.cells("out.xlsx", "Layout"), {"A1": "index", "A2": "par"})
        self.assertEqual(self.cells("out.xlsx", "macro"), {"A1": "old", "A3": "gdp", "B3": 2})
        self.assertEqual(self.cells("out.xlsx", "Proto-Sam"), {"A1": "a", "B1": 1})
        # without any range the first sheet is written from A1 and nothing else is removed
        self.run_("gdxxrw d.gdx o=out.xlsx par=q rdim=1")
        self.assertEqual(self.cells("out.xlsx", "Layout"), {"A1": "a", "B1": 1, "A2": "par"})

    def test_formulas_survive(self) -> None:  # trap 5
        import openpyxl
        from openpyxl.workbook.defined_name import DefinedName
        from openpyxl.worksheet.datavalidation import DataValidation

        self.book("out.xlsx", S=[["old"]], Other=[[1, "=A1+1"], [2, "=A2*2"], [3, "=A3*2"], [4, "=A4*2"]])
        workbook = openpyxl.load_workbook(self.path("out.xlsx"))
        workbook.defined_names["mine"] = DefinedName("mine", attr_text="Other!$A$1")
        check = DataValidation(type="list", formula1='"a,b"', prompt="line1\nline2", sqref="C1")
        workbook["Other"].add_data_validation(check)
        workbook["Other"].column_dimensions["A"].width = 33
        workbook.save(self.path("out.xlsx"))
        sheet = "xl/worksheets/sheet2.xml"
        for ref, result in (("B1", 2), ("B2", 4), ("B3", 6), ("B4", 8)):
            self.patch_xml("out.xlsx", sheet, rf'(<c r="{ref}"[^>]*><f>[^<]*</f>)<v\s*/?>(</v>)?', rf"\1<v>{result}</v>")
        self.patch_xml("out.xlsx", sheet, r"<f>A2\*2</f>", '<f t="shared" ref="B2:B4" si="0">A2*2</f>')
        for ref in ("B3", "B4"):
            self.patch_xml("out.xlsx", sheet, rf'(<c r="{ref}"[^>]*>)<f>[^<]*</f>', r'\1<f t="shared" si="0"/>')
        self.patch_xml("out.xlsx", "xl/vbaProject.bin", "", "opaque")
        self.make_gdx("d.gdx", ("p", "par", 1, {("a",): 5.0}))

        self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=S!A1 rdim=1")
        self.assertEqual(self.cells("out.xlsx", "Other"), {"A1": 1, "B1": 2, "A2": 2, "B2": 4, "A3": 3, "B3": 6,
                                                           "A4": 4, "B4": 8})
        workbook = openpyxl.load_workbook(self.path("out.xlsx"))
        self.assertEqual(workbook["Other"]["B1"].value, "=A1+1")
        self.assertIn("mine", workbook.defined_names)
        self.assertEqual(workbook["Other"].column_dimensions["A"].width, 33)
        self.assertEqual(workbook["Other"].data_validations.dataValidation[0].prompt, "line1\nline2")
        self.assertTrue(workbook.calculation.fullCalcOnLoad)
        with zipfile.ZipFile(self.path("out.xlsx")) as archive:
            self.assertEqual(archive.read("xl/vbaProject.bin"), b"opaque")

        # overwriting the master of a shared formula must not orphan the cells that copy it
        self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=Other!B1:C2 rdim=1")
        workbook = openpyxl.load_workbook(self.path("out.xlsx"))
        self.assertEqual([workbook["Other"][f"B{r}"].value for r in (3, 4)], ["=A3*2", "=A4*2"])
        self.assertEqual(self.cells("out.xlsx", "Other")["B4"], 8)

    def test_uncached_operator_in_an_explicit_range_stops_before_export(self):
        from opengams import run_gams
        from opengams.reporting.listing import generate_listing

        self.book(Trade=[["a", 100], ["b", "=B1*(1+5%)"], ["c", "=B1^2"]])
        command = "gdxxrw in.xlsx par=p rdim=1 rng=Trade!A1"
        self.run_(command + ":B1")
        self.assertFails(command + ":B3", "Trade!B2 .*operator '%'.*Trade!B3 .*operator .*Recalculate")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 100})
        with self.assertLogs("opengams", "WARNING") as log:
            ctx = run_gams("$call " + command, base_dir=self.dir, allow_exec=True)
        for text in ("\n".join(log.output), generate_listing(ctx)):
            self.assertIn("Trade!B2 (unsupported operator '%')", text)
            self.assertIn("Trade!B3 (unsupported operator '^')", text)

    def test_only_requested_formulas_and_their_inputs_are_evaluated(self):
        self.book(S=[["a", "=B3+1"], ["b", "=1/0"], ["c", "=3*2"], ["d", "=B1+2"]])
        self.run_("gdxxrw in.xlsx par=p rng=S!A1:B1 rdim=1 par=q rng=S!A4:B4 rdim=1")
        self.assertNotIn("#DIV/0!", self.logs)
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 7})
        self.assertEqual(self.gdx("in.gdx")["q"], {("d",): 9})

    def test_formula_without_result_is_reported(self) -> None:  # trap 5
        self.book(S=[["a", "=NOW()"], ["b", 2], ["=RAND()", 3]])
        out = self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1")
        self.assertIn("first S!B1", out)
        self.assertIn("S!B1", self.logs)
        self.assertEqual(self.gdx("in.gdx")["p"], {("b",): 2})

    def computed(self, formula: str, **sheets: list) -> object:
        """What a parameter or, for text, a set element reads from ``formula`` in S!B1; None if left out."""
        self.book(S=[["a", formula]], **sheets)
        out = self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1 dset=d rng=S!B1 rdim=1")
        got = self.gdx("in.gdx")
        value = got["p"].get(("a",))
        if value is not None and not math.isnan(value):
            return value
        self.assertEqual("cannot compute" in out, not got["d"], out)
        return next(iter(got["d"]), (None,))[0]

    def test_formulas_without_result_are_computed(self) -> None:
        data = {"T": [["x", "Y", 7, None], ["one", "two", "three", None], [5, "=A3-2.5", "=B3*2", "text"]]}
        for formula, expected in {
            "=1+1": 2, "=-2-3": -5, "=2-3-4": -5, "=8/4/2": 1, "=2+3*4": 14, "=(2+3)*-4": -20, "=1.5E1+.5": 15.5,
            "=1&2": "12", "=1+2&3": "33", '="a"&"b ""c"""': 'ab "c"', '=T!A1&1/4': "x0.25", '=" "&T!A2&TRUE': "oneTRUE",
            "=T!C3": 5, "='t'!$B$3+1": 3.5, "=T!D1+3": 3, "=+T!B1": "Y", '="3"+4': 7, '=--"3"': 3, "=---2": -2,
            '=IF(T!A1="X",1,1/0)': 1, "=IF(T!A3>=6,1,2)": 2, '=IF(1<>1,5)': "FALSE", "=IF(T!D1=0,4,)": 4,
            "=MAX(T!A3:D3,4)": 5, "=MAX(T!A1:B1,-3)": -3, "=MAX(1-2,0.0000000001)": 1e-10,
            "=SUM(T!A3:D3)": 12.5, "=AVERAGE(T!A3:D3)": 12.5 / 3, "=MIN(T!A3:D3)": 2.5,
            '=SUMIF(T!A1:C1,"y",T!A3:C3)': 2.5, '=SUMIFS(T!A3:C3,T!A3:C3,">=2.5",T!A1:C1,"<>x")': 7.5,
            "=INDEX(T!A1:C3,2,3)": "three", '=MATCH("y",T!A1:C1,0)': 2,
            '=VLOOKUP("one",T!A2:C3,2,FALSE)': "two",
            "=ABS(-7.5)": 7.5, "=ROUND(2.675,2)": 2.68, "=ROUND(125,-1)": 130,
            "=IF(AND(T!A3>0,OR(NOT(FALSE),FALSE)),9,0)": 9,
            '=HLOOKUP("y",T!$A$1:$C$3,2,)': "two", "=HLOOKUP(7,T!A1:C3,3,FALSE)": 5,
            '=SUBSTITUTE(ADDRESS(1,COLUMN(),4),"1","")': "B", "=SUBSTITUTE(ADDRESS(1,COLUMN(T!AB3),4),1,)": "AB",
            "=ADDRESS(2,3)": "$C$2", "=ADDRESS(2,3,2)": "C$2", "=ADDRESS(2,3,3)": "$C2",
        }.items():
            with self.subTest(formula):
                self.assertEqual(self.computed(formula, **data), expected)

    def test_formulas_beyond_the_subset_stay_blank(self) -> None:
        for formula in (
            "=STDEV(1,2)", "=2^3", "=50%", "=T!A1 T!A2", "=T!A:A", "=T!A1:A2", "={1,2}", "=name", "=[1]T!A1", "=1+", "=(1",
            '=HLOOKUP("x",T!A1:C2,2)', '=HLOOKUP("x*",T!A1:C2,2,0)', '=VLOOKUP("x",T!A1:C2,2)', '=MATCH("x",T!A1:C1,1)',
            '=IF("a"<"b",1,2)', '="1e3 USD"+1', "=1E20&1",
            "=B1", "=T!C1", "=1+T!B2", "=ZZZ1", "=" + "(" * 4000 + "1" + ")" * 4000, "=1E999",
        ):
            with self.subTest(formula[:40]):
                got = self.computed(formula, T=[["x", "y", "=S!B1"], [1, "=NOW()", 3]])
                self.assertIsNone(got)

    def test_formulas_see_whitespace_in_cells(self) -> None:
        data = {"T": [[" ", "", " x "], [None, "=A1", "=A1&C1"]]}
        for formula, expected in {
            '=IF(T!A1=" ",11,22)': 11, '=IF(T!A1="",11,22)': 22, '=IF(T!A2="",11,22)': 11, '=IF(T!B2=" ",11,22)': 11,
            '="a"&T!A1&"b"': "a b", '=IF(T!C2="  x ",11,22)': 11, '=HLOOKUP(" ",T!A1:C2,1,0)&"y"': "y",
        }.items():
            with self.subTest(formula):
                self.assertEqual(self.computed(formula, **data), expected)
        self.book(S=[["a", 1], ["=T!A1", 2], ["=T!C1", 3]], **data)  # labels are trimmed, and blank ones skipped
        self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 1, ("x",): 3})

    def test_formulas_never_yield_infinity(self) -> None:
        for formula in ('=--"1e999"', '="-1e999"+0', '=MAX("1e999",1)', '=IF("1e999">1,1,2)'):
            with self.subTest(formula):
                self.assertIsNone(self.computed(formula))
        for formula in ("=1e308*10", "=-1e308-1e308", "=1e308/1e-10", "=1e308*10-1e308*10", "=MAX(1e308*10,1)"):
            with self.subTest(formula):
                self.book(S=[["a", formula], ["b", 1]])
                out = self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1")
                got = self.gdx("in.gdx")["p"]
                self.assertIn("#NUM!", out)  # a warning, and Undf as for errors Excel has stored
                self.assertTrue(math.isnan(got["a",]) and not is_na(got["a",]))
                self.assertEqual(got["b",], 1)

    def test_errors_of_computed_formulas(self) -> None:
        self.book(S=[["a", 1], ['=HLOOKUP("q",S!A1:B1,1,0)', 2], ["c", "=1/0"], ["d", "=B3+1"], ["e", "=Nowhere!A1"]])
        out = self.run_("gdxxrw in.xlsx par=p rng=S! rdim=1")
        self.assertIn("Excel error as label skipped", out)
        got = self.gdx("in.gdx")["p"]
        self.assertEqual([k[0] for k in got], ["a", "c", "d", "e"])
        self.assertTrue(all(math.isnan(got[k,]) for k in "cde"))  # as with stored errors
        self.assertIn("#DIV/0!", out)
        self.assertIn("#REF!", out)

    def test_index_and_headings_from_formulas(self) -> None:
        # the layout of MANAGE-WB's bridge file: the index looks up the columns, which describe themselves
        letter = '=SUBSTITUTE(ADDRESS(1,COLUMN(),4),"1","")'
        find = '=IF(B{0}="dset","Sets!"&HLOOKUP(C{0},sets!$A$1:$J$2,2,)&4,IF(B{0}="par","Data!"&HLOOKUP(C{0},maps!A1:J2,2,)&1))'
        years = ["=" + chr(65 + i) + "1+1" for i in range(1, 25)]
        self.book(
            Layout=[[None, None, None, None], [None, "type", "symbol", "range", "rdim", "cdim"],
                    [None, "dset", "i", find.format(3), 1, None], [None, "par", "p", find.format(4), 1, 1]],
            sets=[["=A3", None, "=C3"], [letter, letter, letter], ["j", None, "i"], ["no", None, "a"], [None, None, "b"]],
            maps=[["=A3", "p"], ["Z", "=SUBSTITUTE(ADDRESS(1,COLUMN(A1),4),1,)"], ["q", None]],
            Data=[[None, 2014, *years], ["a", 0.05, *("=MAX(" + chr(65 + i) + "2-0.02,0.001)" for i in range(1, 25))]],
        )
        self.run_("gdxxrw i=in.xlsx o=in.gdx index=Layout!B2")
        got = self.gdx("in.gdx")
        self.assertEqual(list(got["i"]), [("a",), ("b",)])
        self.assertEqual(list(got["p"]), [("a", str(year)) for year in range(2014, 2039)])
        self.assertEqual(list(got["p"].values())[:5], [0.05, 0.05 - 0.02, 0.05 - 0.02 - 0.02, 0.001, 0.001])
        self.assertNotIn("cannot compute", self.logs)

    def test_long_formula_chains(self) -> None:
        self.book(S=[["a", *["=" + excel._a1(1, c + 1) + "+1" for c in range(2, 3000)], 1]])
        self.run_("gdxxrw in.xlsx par=p rng=S!A1:B1 rdim=1")
        self.assertEqual(self.gdx("in.gdx")["p"], {("a",): 2999})

    def test_failures_leave_the_file_alone(self) -> None:
        self.book("out.xlsx", S=[["old"]])
        self.make_gdx("d.gdx", ("p", "par", 1, {("a",): 5.0}), ("v", "var", 1, {("a",): (1, 0, 0, 9, 1)}))
        with open(self.path("out.xlsx"), "rb") as handle:
            before = handle.read()
        self.assertFails("gdxxrw d.gdx o=out.xlsx par=p rng=S! par=nope rng=S!", "no symbol named 'nope'")
        self.assertFails("gdxxrw d.gdx o=out.xlsx set=p", "does not fit")
        self.assertFails("gdxxrw d.gdx o=out.xlsx par=v", "name a field")
        self.assertFails("gdxxrw d.gdx o=out.xlsx par=p rdim=1 cdim=1", "do not fit")
        self.assertFails("gdxxrw d.gdx o=new.xlsm par=p", "macro workbook")
        with open(self.path("out.xlsx"), "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["d.gdx", "out.xlsx"])
        self.run_("gdxxrw d.gdx o=out.xlsx par=v.l rng=L! rdim=1 var=v.up rng=U! rdim=1")
        self.assertEqual(self.cells("out.xlsx", "L"), {"A1": "a", "B1": 1})
        self.assertEqual(self.cells("out.xlsx", "U"), {"A1": "a", "B1": 9})


MANAGE = os.environ.get("OPENGAMS_MANAGE_WB_DIR", "")


@unittest.skipUnless(MANAGE and HAS_OPENPYXL, "needs OPENGAMS_MANAGE_WB_DIR and openpyxl")
class ManageWorkbookTests(_Excel):
    def copy(self, name: str) -> None:
        shutil.copy(os.path.join(MANAGE, "dat", name), self.path(name))
        os.chmod(self.path(name), 0o644)

    def test_parameter_file_read_and_write_back(self) -> None:
        name = "BridgeFile_GTAP_9_template.xlsx"
        self.copy(name)
        self.text("howToRead.txt", "par=defPar rng=defPar!B2 rDim=1\npar=actPar rng=actPar!A1 rDim=1 cDim=2\n"
                                   "par=mapKNestShr rng=mapk!B5 rDim=1 cDim=1\nset=mapaAgr rng=Maps!R6 rDim=2\n")
        self.run_(f"gdxxrw.exe input={name} output=t.gdx @howToRead.txt")
        first = self.gdx("t.gdx")
        self.assertGreater(len(first["defPar"]), 30)
        self.assertTrue(any(key[1:] == ("depr", "") for key in first["actPar"]))  # read by the model

        import openpyxl

        def formulas() -> dict:
            books = [openpyxl.load_workbook(self.path(name), data_only=d) for d in (False, True)]
            return {(ws.title, c.coordinate): (c.value, books[1][ws.title][c.coordinate].value)
                    for ws in books[0] for row in ws.iter_rows() for c in row if c.data_type == "f"}

        before = formulas()
        self.run_(f"gdxxrw t.gdx o={name} par=defPar rng=defPar!B2 rdim=1 par=actPar rng=actPar!A1 rdim=1 cdim=2")
        self.assertEqual(formulas(), before)
        self.run_(f"gdxxrw.exe input={name} output=again.gdx @howToRead.txt")
        self.assertEqual(self.gdx("again.gdx"), first)

    def test_index_read(self) -> None:
        for name, cell in (("BridgeFile_GTAP_9_template.xlsx", "B4"), ("SAM_GTAP_STD_template.xlsx", "A4")):
            self.copy(name)
            self.run_(f"GDXXRW i='{name}' o=i.gdx dSetText=Yes index=Layout!{cell} MaxDupeErrors = 100")
            got = self.gdx("i.gdx")
            self.assertGreater(len(got), 30, name)
        self.assertGreater(len(got["macmap3"]), 100)


class FormulaEvaluatorTests(unittest.TestCase):
    """Zero-dependency unit tests for excel._Formulas using in-memory sheet dicts."""

    @staticmethod
    def _build_sheets(sheets: dict[str, list[list[object]]]) -> dict[str, tuple[dict, dict]]:
        built: dict[str, tuple[dict, dict]] = {}
        for name, rows in sheets.items():
            values: dict[tuple[int, int], object] = {}
            formulas: dict[tuple[int, int], object] = {}
            for r, row in enumerate(rows, 1):
                for c, cell in enumerate(row, 1):
                    if cell is None:
                        continue
                    if isinstance(cell, str) and cell.startswith("="):
                        formulas[r, c] = cell
                    else:
                        values[r, c] = cell
            built[name.lower()] = (values, formulas)
        return built

    def eval_(self, formula: str, sheets: dict[str, list[list[object]]] | None = None) -> object:
        book = {"S": [[formula]]}
        if sheets:
            book.update(sheets)
        return excel._Formulas(self._build_sheets(book)).compute("S", (1, 1))

    def eval_warns(self, formula: str, sheets: dict[str, list[list[object]]] | None = None,
                   pattern: str = "") -> object:
        with self.assertLogs("opengams", "WARNING") as logs:
            result = self.eval_(formula, sheets)
        if pattern:
            self.assertRegex("\n".join(logs.output), pattern)
        return result

    def test_sum_average_min_max(self) -> None:
        sheets = {
            "Data": [
                [10, 20, "text", True, None],
                [30, "=A2+10", False, "99", -5],
            ],
            "My Sheet": [
                [2.5, 7.5],
                [5.0, None],
            ],
            "TextOnly": [
                ["a", "b", True, None],
            ],
        }
        # 1D, 2D, cross-sheet (plain and quoted), scalars, omitted args, blanks/strings/bools in ranges
        self.assertEqual(self.eval_("=SUM(Data!A1:E1)", sheets), 30.0)
        self.assertEqual(self.eval_("=SUM(Data!A1:E2)", sheets), 95.0)  # 10+20+30+40+(-5)
        self.assertEqual(self.eval_("=SUM(Data!A1:B1, 'My Sheet'!A1:B2, 5)", sheets), 50.0)
        self.assertEqual(self.eval_("=SUM(1,,2,TRUE,\"3\")", sheets), 7.0)
        self.assertEqual(self.eval_("=SUM(TextOnly!A1:D1)", sheets), 0.0)
        self.assertEqual(self.eval_("=AVERAGE(Data!A1:E2)", sheets), 19.0)  # 95 / 5 numeric cells
        self.assertEqual(self.eval_("=AVERAGE('My Sheet'!A1:B2)", sheets), 5.0)
        self.assertEqual(self.eval_("=AVERAGE(2,,4)", sheets), 2.0)  # omitted arg counts as 0
        self.assertEqual(self.eval_("=MIN(Data!A1:E2)", sheets), -5.0)
        self.assertEqual(self.eval_("=MAX(Data!A1:E2)", sheets), 40.0)
        self.assertEqual(self.eval_("=MIN(TextOnly!A1:D1, -3)", sheets), -3.0)
        self.assertEqual(self.eval_("=MIN(TextOnly!A1:D1)", sheets), 0.0)
        self.assertEqual(self.eval_("=MAX(TextOnly!A1:D1)", sheets), 0.0)
        # Single-cell reference ignores text/blank in SUM/AVERAGE/MIN/MAX
        self.assertEqual(self.eval_("=AVERAGE(Data!C1, Data!A1)", sheets), 10.0)
        # Direct invalid text scalar warns and fails safe
        self.assertIs(self.eval_warns('=SUM("abc", 1)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=AVERAGE("abc", 1)', sheets), excel._Unknown)
        # AVERAGE over zero numeric cells warns and returns #DIV/0! (never 0)
        self.assertEqual(self.eval_warns("=AVERAGE(TextOnly!A1:D1)", sheets, r"#DIV/0!"), "#DIV/0!")

    def test_sumif_and_sumifs(self) -> None:
        sheets = {
            "T": [
                ["Apple", 10, "East", 100],
                ["apricot", 20, "West", 200],
                ["Banana", 15, "East", 300],
                ["apple", 30, "East", 400],
                [None, 5, "East", 50],
                ["a*b", 12, "North", 60],
                ["a?b", 8, "North", 70],
                ["a~b", 4, "North", 80],
            ],
            "Grid1": [
                [1, 5],
                [10, 2],
            ],
            "My Grid": [
                [100, 200],
                [300, 400],
            ],
            "Params": [[15]],
        }
        # Exact string (case-insensitive) & numeric & 2-arg form
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "APPLE", T!D1:D8)', sheets), 500.0)
        self.assertEqual(self.eval_("=SUMIF(T!B1:B8, 20, T!D1:D8)", sheets), 200.0)
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, ">=15")', sheets), 65.0)
        # Comparison operators & dynamic criteria expression
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, ">10", T!D1:D8)', sheets), 960.0)  # 200+300+400+60
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, ">="&Params!A1, T!D1:D8)', sheets), 900.0)  # 200+300+400
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, "<10", T!D1:D8)', sheets), 200.0)  # 50+70+80
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, "<=10", T!D1:D8)', sheets), 300.0)  # 100+50+70+80
        self.assertEqual(self.eval_('=SUMIF(T!C1:C8, "<>east", T!D1:D8)', sheets), 410.0)  # 200+60+70+80
        self.assertEqual(self.eval_('=SUMIF(T!B1:B8, "=12", T!D1:D8)', sheets), 60.0)
        # Empty / non-empty criteria
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "", T!D1:D8)', sheets), 50.0)
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "=", T!D1:D8)', sheets), 50.0)
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "<>", T!D1:D8)', sheets), 1210.0)
        # Wildcards: *, ?, ~*, ~?, ~~, negation
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "ap*", T!D1:D8)', sheets), 700.0)  # 100+200+400
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "a?b", T!D1:D8)', sheets), 210.0)  # a*b, a?b, a~b
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "a~*b", T!D1:D8)', sheets), 60.0)
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "a~?b", T!D1:D8)', sheets), 70.0)
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "a~~b", T!D1:D8)', sheets), 80.0)
        self.assertEqual(self.eval_('=SUMIF(T!A1:A8, "<>ap*", T!D1:D8)', sheets), 560.0)
        # 2D & cross-sheet
        self.assertEqual(self.eval_("=SUMIF(Grid1!A1:B2, \">=5\", 'My Grid'!A1:B2)", sheets), 500.0)
        # SUMIFS with multiple criteria
        self.assertEqual(
            self.eval_('=SUMIFS(T!D1:D8, T!A1:A8, "ap*", T!C1:C8, "east", T!B1:B8, ">15")', sheets),
            400.0,
        )
        self.assertEqual(
            self.eval_("=SUMIFS('My Grid'!A1:B2, Grid1!A1:B2, \">=2\", Grid1!A1:B2, \"<=5\")", sheets),
            600.0,
        )
        # Mismatched range dimensions warn & fail cleanly (never silently resize or read wrong cells)
        self.assertIs(self.eval_warns('=SUMIF(T!A1:A3, "apple", T!D1:D5)', sheets), excel._Unknown)
        self.assertEqual(self.eval_warns('=SUMIFS(T!D1:D5, T!A1:A3, "apple")', sheets, r"#VALUE!"), "#VALUE!")
        # Unsupported ordered text comparison warns & fails safe
        self.assertIs(self.eval_warns('=SUMIF(T!A1:A8, ">banana", T!D1:D8)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=SUMIF(T!B1:B8, ">=", T!D1:D8)', sheets), excel._Unknown)

    def test_sumif_numbers_stored_as_text_and_percentage_criteria(self) -> None:
        sheets = {
            "N": [
                ["2010", 1, "a"],
                [2010, 2, "a"],
                ["010", 10, "b"],
                [10, 20, "b"],
                ["-3.5", 4, "c"],
                [-3.5, 6, "c"],
                ["1e3", 7, "d"],
                [1000, 8, "d"],
                [True, 100, "e"],
                [False, 200, "e"],
                [None, 300, "e"],
            ],
            "P": [
                [0.5, 10],
                [0.25, 20],
                [0.75, 40],
                ["0.5", 5],
                ["50%", 3],
            ],
        }
        # Numbers stored as text match numeric and numeric-string equality/inequality criteria
        self.assertEqual(self.eval_("=SUMIF(N!A1:A2, 2010, N!B1:B2)", sheets), 3.0)
        self.assertEqual(self.eval_('=SUMIF(N!A1:A2, "2010", N!B1:B2)', sheets), 3.0)
        self.assertEqual(self.eval_('=SUMIF(N!A1:A2, "=2010", N!B1:B2)', sheets), 3.0)
        self.assertEqual(self.eval_('=SUMIF(N!A1:A2, "<>2010", N!B1:B2)', sheets), 0.0)
        self.assertEqual(self.eval_('=SUMIFS(N!B1:B2, N!A1:A2, 2010, N!C1:C2, "a")', sheets), 3.0)
        # Relational criteria remain numeric-cell-only per Excel
        self.assertEqual(self.eval_('=SUMIF(N!A1:A2, ">2000", N!B1:B2)', sheets), 2.0)
        # Leading zeros, negative decimals, scientific notation
        self.assertEqual(self.eval_("=SUMIF(N!A3:A4, 10, N!B3:B4)", sheets), 30.0)
        self.assertEqual(self.eval_('=SUMIF(N!A3:A4, "10", N!B3:B4)', sheets), 30.0)
        self.assertEqual(self.eval_('=SUMIF(N!A3:A4, "010", N!B3:B4)', sheets), 30.0)
        self.assertEqual(self.eval_("=SUMIF(N!A5:A6, -3.5, N!B5:B6)", sheets), 10.0)
        self.assertEqual(self.eval_('=SUMIF(N!A5:A6, "-3.5", N!B5:B6)', sheets), 10.0)
        self.assertEqual(self.eval_("=SUMIF(N!A7:A8, 1000, N!B7:B8)", sheets), 15.0)
        self.assertEqual(self.eval_('=SUMIF(N!A7:A8, "1e3", N!B7:B8)', sheets), 15.0)
        # Booleans and blanks must NOT match 1 or 0
        self.assertEqual(self.eval_("=SUMIF(N!A9:A11, 1, N!B9:B11)", sheets), 0.0)
        self.assertEqual(self.eval_("=SUMIF(N!A9:A11, 0, N!B9:B11)", sheets), 0.0)
        # Percentage criteria parse accurately as value / 100
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, "50%", P!B1:B3)', sheets), 10.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, "=50%", P!B1:B3)', sheets), 10.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, "<>50%", P!B1:B3)', sheets), 60.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, ">50%", P!B1:B3)', sheets), 40.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, ">=50%", P!B1:B3)', sheets), 50.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A3, "<50%", P!B1:B3)', sheets), 20.0)
        self.assertEqual(self.eval_('=SUMIF(P!A1:A5, "50%", P!B1:B5)', sheets), 18.0)
        # Non-finite / unsupported percentage criteria fail safe with warning
        self.assertIs(self.eval_warns('=SUMIF(P!A1:A3, ">1e309%", P!B1:B3)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=SUMIF(P!A1:A3, "1e309%", P!B1:B3)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=SUMIF(P!A1:A3, ">bad%", P!B1:B3)', sheets), excel._Unknown)

    def test_index_match_vlookup(self) -> None:
        sheets = {
            "Tbl": [
                ["Alpha", 10, "=B1*2"],
                ["Beta", 20, 40],
                ["gamma", 30, None],
                ["ALPHA", 99, 198],
            ],
            "Row": [["k1", "k2", "k3", 42]],
            "My Sheet": [[101, 102], [201, 202]],
        }
        # INDEX: 1D column, 1D row, 2D, cross-sheet, formula target, blank target
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:A4, 2)", sheets), "Beta")
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:A4, 2, 1)", sheets), "Beta")
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:A4, 2,)", sheets), "Beta")
        self.assertEqual(self.eval_("=INDEX(Row!A1:D1, 3)", sheets), "k3")
        self.assertEqual(self.eval_("=INDEX(Row!A1:D1, 1, 4)", sheets), 42)
        self.assertEqual(self.eval_("=INDEX(Row!A1:D1, , 2)", sheets), "k2")
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:C4, 1, 3)", sheets), 20.0)
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:C4, 3, 3)", sheets), 0)  # blank cell -> 0 at top level
        self.assertEqual(self.eval_("=INDEX('My Sheet'!A1:B2, 2, 1)", sheets), 201)
        self.assertEqual(self.eval_("=INDEX(Tbl!A1:A1, 1)", sheets), "Alpha")
        # INDEX bounds & negative wraparound guards
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:A4, 0)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:A4, -1)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:C4, 1, -1)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:C4, 0, 1)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:A4, 5)", sheets, r"#REF!"), "#REF!")
        self.assertEqual(self.eval_warns("=INDEX(Row!A1:D1, 5)", sheets, r"#REF!"), "#REF!")
        self.assertEqual(self.eval_warns("=INDEX(Tbl!A1:C4, 1, 4)", sheets, r"#REF!"), "#REF!")
        self.assertIs(self.eval_warns("=INDEX(Tbl!A1:C4, 2)", sheets), excel._Unknown)
        # MATCH: 1D column & row, case-insensitive, first-match-wins, strict types, INDEX+MATCH
        self.assertEqual(self.eval_('=MATCH("alpha", Tbl!A1:A4, 0)', sheets), 1.0)
        self.assertEqual(self.eval_('=MATCH("GAMMA", Tbl!A1:A4, FALSE)', sheets), 3.0)
        self.assertEqual(self.eval_('=MATCH("K2", Row!A1:D1,)', sheets), 2.0)
        self.assertEqual(self.eval_("=MATCH(42, Row!A1:D1, 0)", sheets), 4.0)
        self.assertEqual(self.eval_('=INDEX(Tbl!B1:B4, MATCH("beta", Tbl!A1:A4, 0))', sheets), 20)
        # MATCH type strictness, not-found, 2D array, unsupported match_type
        self.assertEqual(self.eval_warns('=MATCH("42", Row!A1:D1, 0)', sheets, r"#N/A"), "#N/A")
        self.assertEqual(self.eval_warns('=MATCH("missing", Tbl!A1:A4, 0)', sheets, r"#N/A"), "#N/A")
        self.assertEqual(self.eval_warns('=MATCH("Beta", Tbl!A1:C4, 0)', sheets, r"#N/A"), "#N/A")
        self.assertIs(self.eval_warns('=MATCH("Beta", Tbl!A1:A4)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=MATCH("Beta", Tbl!A1:A4, 1)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=MATCH("Beta", Tbl!A1:A4, -1)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=MATCH("Beta", Tbl!A1:A4, TRUE)', sheets), excel._Unknown)
        # VLOOKUP: exact match, formula target, case-insensitive, bounds & approximate-match guard
        self.assertEqual(self.eval_('=VLOOKUP("alpha", Tbl!A1:C4, 3, FALSE)', sheets), 20.0)
        self.assertEqual(self.eval_('=VLOOKUP("BETA", Tbl!A1:C4, 2, 0)', sheets), 20)
        self.assertEqual(self.eval_('=VLOOKUP("beta", Tbl!A1:C4, 3,)', sheets), 40)
        self.assertEqual(self.eval_warns('=VLOOKUP("missing", Tbl!A1:C4, 2, FALSE)', sheets, r"#N/A"), "#N/A")
        self.assertEqual(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, 0, FALSE)', sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, -1, FALSE)', sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, 4, FALSE)', sheets, r"#REF!"), "#REF!")
        self.assertIs(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, 2)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, 2, TRUE)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=VLOOKUP("beta", Tbl!A1:C4, 2, 1)', sheets), excel._Unknown)

    def test_abs_and_round(self) -> None:
        self.assertEqual(self.eval_("=ABS(-42.5)"), 42.5)
        self.assertEqual(self.eval_("=ABS(0)"), 0.0)
        self.assertEqual(self.eval_("=ABS(3-10)"), 7.0)
        self.assertEqual(self.eval_('=ABS("-12.25")'), 12.25)
        self.assertIs(self.eval_warns('=ABS("bad")'), excel._Unknown)
        # Excel half-away-from-zero (NOT Python banker's rounding)
        for formula, expected in (
            ("=ROUND(2.5, 0)", 3.0),
            ("=ROUND(-2.5, 0)", -3.0),
            ("=ROUND(1.5, 0)", 2.0),
            ("=ROUND(-1.5, 0)", -2.0),
            ("=ROUND(0.5, 0)", 1.0),
            ("=ROUND(-0.5, 0)", -1.0),
            # Binary float representation edge cases
            ("=ROUND(2.675, 2)", 2.68),
            ("=ROUND(-2.675, 2)", -2.68),
            ("=ROUND(1.005, 2)", 1.01),
            ("=ROUND(35.855, 2)", 35.86),
            ("=ROUND(1.15, 1)", 1.2),
            # Negative num_digits
            ("=ROUND(125, -1)", 130.0),
            ("=ROUND(-125, -1)", -130.0),
            ("=ROUND(1234.56, -2)", 1200.0),
            ("=ROUND(1250, -2)", 1300.0),
            ("=ROUND(-1250, -2)", -1300.0),
            # Truncation of non-integer num_digits & extreme num_digits
            ("=ROUND(1.239, 2.9)", 1.24),
            ("=ROUND(125, -1.9)", 130.0),
            ("=ROUND(1.23, 500)", 1.23),
            ("=ROUND(1.23, -500)", 0.0),
            ("=ROUND(-0.1, 0)", 0.0),
            ("=ROUND(2.5,)", 3.0),
        ):
            with self.subTest(formula):
                got = self.eval_(formula)
                self.assertEqual(got, expected)
                if expected == 0.0:
                    self.assertFalse(math.copysign(1.0, got) < 0)
        # Overflow on rounding up
        self.assertEqual(self.eval_warns("=ROUND(1.7e308, -308)", pattern=r"#NUM!"), "#NUM!")

    def test_and_or_not_and_error_propagation(self) -> None:
        sheets = {
            "L": [
                [True, False, 5, 0, "text", None],
                ["=1/0", "=NOW()", "=L!B2", None, None, None],
            ],
        }
        self.assertIs(self.eval_("=AND(TRUE, 1, 2>1)", sheets), True)
        self.assertIs(self.eval_("=AND(TRUE, 0, 2>1)", sheets), False)
        self.assertIs(self.eval_("=AND(L!A1, L!C1, L!E1:F1)", sheets), True)  # ignores text/blank in range
        self.assertIs(self.eval_("=AND(L!A1:F1)", sheets), False)
        self.assertIs(self.eval_("=OR(FALSE, 0, 1=2)", sheets), False)
        self.assertIs(self.eval_("=OR(FALSE, 0, 5)", sheets), True)
        self.assertIs(self.eval_("=OR(L!B1, L!D1, L!C1)", sheets), True)
        self.assertIs(self.eval_("=NOT(TRUE)", sheets), False)
        self.assertIs(self.eval_("=NOT(FALSE)", sheets), True)
        self.assertIs(self.eval_("=NOT(0)", sheets), True)
        self.assertIs(self.eval_("=NOT(3)", sheets), False)
        self.assertIs(self.eval_("=NOT(L!F1)", sheets), True)  # blank -> False -> NOT -> True
        self.assertEqual(self.eval_("=IF(AND(L!C1>0, OR(L!B1, NOT(L!D1))), 10, 20)", sheets), 10.0)
        # Empty logical range / non-boolean direct string -> #VALUE!
        self.assertEqual(self.eval_warns("=AND(L!E1:F1)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns("=OR(L!E1:F1)", sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns('=AND("notabool")', sheets, r"#VALUE!"), "#VALUE!")
        self.assertEqual(self.eval_warns('=NOT("notabool")', sheets, r"#VALUE!"), "#VALUE!")
        # Strict error & unevaluable propagation (NEVER silently short-circuit past errors!)
        self.assertEqual(self.eval_warns("=AND(FALSE, 1/0)", sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns("=OR(TRUE, 1/0)", sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns("=AND(FALSE, L!A2)", sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns("=OR(TRUE, L!A2)", sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertIs(self.eval_warns("=AND(FALSE, L!B2)", sheets), excel._Unknown)
        self.assertIs(self.eval_warns("=OR(TRUE, L!B2)", sheets), excel._Unknown)
        self.assertIs(self.eval_warns("=AND(FALSE, L!A1:B2)", sheets), excel._Unknown)
        self.assertIs(self.eval_warns("=OR(TRUE, L!A1:B2)", sheets), excel._Unknown)
        self.assertEqual(self.eval_warns("=NOT(L!A2)", sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertIs(self.eval_warns("=NOT(L!B2)", sheets), excel._Unknown)

    def test_circular_references(self) -> None:
        # Direct self-cycle: A1 = =A1+1
        self.assertIs(self.eval_warns("=A1+1", pattern=r"circular reference"), excel._Unknown)
        # Indirect 3-cell cycle: S!A1 -> S!B1 -> S!C1 -> S!A1
        book = self._build_sheets({"S": [["=B1+1", "=C1+1", "=A1+1"]]})
        with self.assertLogs("opengams", "WARNING") as logs:
            self.assertIs(excel._Formulas(book).compute("S", (1, 1)), excel._Unknown)
        self.assertRegex("\n".join(logs.output), r"circular reference")
        # Cross-sheet cycle: S!A1 -> S!B1 -> Sheet2!C1 -> S!A1
        book = self._build_sheets({
            "S": [["=B1", "=Sheet2!C1"]],
            "Sheet2": [[None, None, "=S!A1+5"]],
        })
        with self.assertLogs("opengams", "WARNING") as logs:
            self.assertIs(excel._Formulas(book).compute("S", (1, 1)), excel._Unknown)
        self.assertRegex("\n".join(logs.output), r"circular reference")
        # Cycle through SUM range
        book = self._build_sheets({"S": [["=SUM(A1:C1)", 1, 2]]})
        with self.assertLogs("opengams", "WARNING") as logs:
            self.assertIs(excel._Formulas(book).compute("S", (1, 1)), excel._Unknown)
        self.assertRegex("\n".join(logs.output), r"circular reference")
        # Cycle through VLOOKUP target
        book = self._build_sheets({"S": [["k", "=VLOOKUP(\"k\", A1:B1, 2, FALSE)"]]})
        with self.assertLogs("opengams", "WARNING") as logs:
            self.assertIs(excel._Formulas(book).compute("S", (1, 2)), excel._Unknown)
        self.assertRegex("\n".join(logs.output), r"circular reference")
        # Non-cyclic diamond & sibling dependencies must NOT false-positive as circular
        book = self._build_sheets({
            "S": [
                ["=SUM(B1:C1)", "=D1+1", "=D1+2", "=10"],
                ["=SUM(B2:C2)", "=C2+1", "=10", None],
                ["=SUM(B3:C3)", "=10", "=B3+1", None],
            ],
        })
        ev = excel._Formulas(book)
        self.assertEqual(ev.compute("S", (1, 1)), 23.0)
        self.assertEqual(ev.compute("S", (2, 1)), 21.0)
        self.assertEqual(ev.compute("S", (3, 1)), 21.0)

    def test_non_finite_guards_and_failure_propagation(self) -> None:
        # Division by zero & arithmetic/aggregation overflows
        self.assertEqual(self.eval_warns("=1/0", pattern=r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns("=0/0", pattern=r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns("=SUM(1e308, 1e308)", pattern=r"#NUM!"), "#NUM!")
        self.assertEqual(self.eval_warns("=AVERAGE(1e308, 1e308)", pattern=r"#NUM!"), "#NUM!")
        self.assertEqual(
            self.eval_warns('=SUMIF(T!A1:A2, ">0", T!B1:B2)', {"T": [[1, 1e308], [2, 1e308]]}, r"#NUM!"),
            "#NUM!",
        )
        # Stored NaN / +Inf / -Inf cells must fail safe (never leak nan/inf)
        for bad in (float("nan"), float("inf"), float("-inf")):
            raw = {"s": ({(2, 1): bad, (2, 2): 1.0}, {
                (1, 1): "=A2+1",
                (1, 2): "=SUM(A2:B2)",
                (1, 3): "=AVERAGE(A2:B2)",
                (1, 4): "=MIN(A2:B2)",
                (1, 5): "=ABS(A2)",
                (1, 6): "=ROUND(A2, 0)",
                (1, 7): "=AND(TRUE, A2)",
            })}
            ev = excel._Formulas(raw)
            for col in range(1, 8):
                with self.subTest((bad, col)):
                    with self.assertLogs("opengams", "WARNING"):
                        self.assertIs(ev.compute("s", (1, col)), excel._Unknown)
        # Propagation of failed cells (div/0, unsupported function, circular ref) through all functions
        sheets = {
            "Bad": [
                ["=1/0", "=NOW()", "=C1+1", "ok", 10],
            ],
        }
        for formula in (
            "=SUM(Bad!A1:E1)", "=AVERAGE(Bad!A1:E1)", "=MIN(Bad!A1:E1)", "=MAX(Bad!A1:E1)",
            '=SUMIF(Bad!D1:D1, "ok", Bad!A1:A1)', '=SUMIF(Bad!B1:B1, ">0", Bad!E1:E1)',
            '=SUMIFS(Bad!A1:A1, Bad!D1:D1, "ok")',
            "=INDEX(Bad!A1:E1, 1)", '=MATCH("ok", Bad!A1:D1, 0)',
            '=VLOOKUP("ok", Bad!D1:E1, 1, FALSE)',  # control check below
            "=ABS(Bad!A1)", "=ROUND(Bad!A1, 0)", "=IF(Bad!A1, 1, 2)",
        ):
            if formula == '=VLOOKUP("ok", Bad!D1:E1, 1, FALSE)':
                continue
            with self.subTest(formula):
                self.assertIn(self.eval_warns(formula, sheets), ("#DIV/0!", excel._Unknown))
        # VLOOKUP referencing div/0 target cell and unsupported formula cell
        self.assertEqual(
            self.eval_warns('=VLOOKUP("k", Bad!A1:B1, 2, FALSE)', {"Bad": [["k", "=1/0"]]}, r"#DIV/0!"),
            "#DIV/0!",
        )
        self.assertIs(
            self.eval_warns('=VLOOKUP("k", Bad!A1:B1, 2, FALSE)', {"Bad": [["k", "=NOW()"]]}),
            excel._Unknown,
        )
        # Propagating unsupported function cell (=NOW()) and circular ref (=C1+1)
        for bad_cell in ("Bad!B1", "Bad!C1"):
            for tmpl in (
                "=SUM({c}, 1)", "=AVERAGE({c}, 1)", "=MIN({c}, 1)", "=MAX({c}, 1)",
                "=ABS({c})", "=ROUND({c}, 0)", "=IF({c}, 1, 2)", "=AND(FALSE, {c})",
                "=OR(TRUE, {c})", "=NOT({c})", "=INDEX({c}, 1)",
            ):
                formula = tmpl.format(c=bad_cell)
                with self.subTest(formula):
                    self.assertIs(self.eval_warns(formula, sheets), excel._Unknown)

    def test_lookup_and_sumif_skip_nonmatching_errors_but_fail_safe_on_unknown(self) -> None:
        sheets = {
            "H": [
                ["#N/A", "=1/0", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "x"],
                [1, 2, 3, 4, 5, 6, 7],
            ],
            "V": [
                ["#N/A", 10],
                ["=1/0", 20],
                ["x", 7],
                ["bad_ret", "=1/0"],
            ],
            "SF": [
                ["#N/A", "=1/0", 100],
                ["=1/0", 5, 200],
                ["x", 10, 7],
                ["y", 15, "=1/0"],
            ],
            "U": [
                ["=NOW()", "x"],
                [1, 7],
            ],
            "UV": [
                ["=NOW()", 10],
                ["x", 7],
            ],
            "Cyc": [
                ["=A1+1", "x"],
                [1, 7],
            ],
        }
        # Non-matching error cells (#N/A, #DIV/0!, etc.) are skipped in HLOOKUP, VLOOKUP, MATCH, SUMIF, SUMIFS
        self.assertEqual(self.eval_('=HLOOKUP("x", H!A1:G2, 2, FALSE)', sheets), 7)
        self.assertEqual(self.eval_('=VLOOKUP("x", V!A1:B4, 2, FALSE)', sheets), 7)
        self.assertEqual(self.eval_('=MATCH("x", V!A1:A4, 0)', sheets), 3.0)
        self.assertEqual(self.eval_('=MATCH("x", H!A1:G1, 0)', sheets), 7.0)
        self.assertEqual(self.eval_('=SUMIF(SF!A1:A3, "x", SF!C1:C3)', sheets), 7.0)
        self.assertEqual(self.eval_('=SUMIF(SF!B1:B3, ">0", SF!C1:C3)', sheets), 207.0)
        self.assertEqual(self.eval_('=SUMIF(SF!A1:A3, "<>#N/A", SF!C1:C3)', sheets), 207.0)
        self.assertEqual(self.eval_('=SUMIF(SF!A1:A3, "*", SF!C1:C3)', sheets), 7.0)
        self.assertEqual(self.eval_('=SUMIFS(SF!C1:C3, SF!A1:A3, "x", SF!B1:B3, ">0")', sheets), 7.0)
        self.assertEqual(self.eval_('=SUMIF(SF!A1:A1, ">0", SF!C1:C1)', sheets), 0.0)

        # Matched error return/sum cells MUST still propagate errors with warning
        self.assertEqual(self.eval_warns('=VLOOKUP("bad_ret", V!A1:B4, 2, FALSE)', sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(self.eval_warns('=SUMIF(SF!A1:A4, "y", SF!C1:C4)', sheets, r"#DIV/0!"), "#DIV/0!")
        self.assertEqual(
            self.eval_warns('=SUMIFS(SF!C1:C4, SF!A1:A4, "y", SF!B1:B4, ">0")', sheets, r"#DIV/0!"),
            "#DIV/0!",
        )

        # CRITICAL FAIL-SAFE: _Unknown cells (=NOW(), circular ref) in lookup/criteria ranges MUST fail safe
        self.assertIs(self.eval_warns('=HLOOKUP("x", U!A1:B2, 2, FALSE)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=HLOOKUP("x", Cyc!A1:B2, 2, FALSE)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=VLOOKUP("x", UV!A1:B2, 2, FALSE)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=MATCH("x", UV!A1:A2, 0)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=SUMIF(UV!A1:A2, "x", UV!B1:B2)', sheets), excel._Unknown)
        self.assertIs(self.eval_warns('=SUMIFS(UV!B1:B2, UV!A1:A2, "x")', sheets), excel._Unknown)


if __name__ == "__main__":
    unittest.main()
