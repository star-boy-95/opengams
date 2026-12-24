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
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, is_eps, is_na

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
        self.assertEqual(command.opts, {"i": r"dir\in.xlsx"})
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
        self.assertFails("gdxxrw a.xlsx rdim=1 par=x", "must follow")
        self.assertFails("gdxxrw a.xlsx par=x stray", "unknown argument")
        self.assertFails("gdxxrw a.xlsx 'par=x", "unterminated")
        self.assertFails("gdxxrw missing.xlsx par=x", "file not found")
        self.assertFails("gdxxrw a.xlsx @missing.txt", "file not found")
        self.assertFails("gdxxrw a.xlsx; rm x", "not a plain gdxxrw call")

    def test_missing_openpyxl(self) -> None:
        self.text("a.xlsx", "")
        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            self.assertFails("gdxxrw a.xlsx par=x rng=S!A1", re.escape("pip install opengams[excel]"))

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

    def test_bad_input(self) -> None:
        self.book(S=[["a", 1]])
        self.assertFails("gdxxrw in.xlsx par=p rng=Nope!A1", "no sheet named 'Nope'")
        self.assertFails("gdxxrw in.xlsx", "no symbols")
        self.assertFails("gdxxrw in.xlsx var=x.l", "cannot be read")
        self.assertFails("gdxxrw in.xlsx par=p o=out.xlsx", "should end in")
        self.text("old.xls", "")
        self.assertFails("gdxxrw old.xls par=p", "old .xls format")
        self.text("junk.xlsx", "junk")
        self.assertFails("gdxxrw junk.xlsx par=p", "BadZipFile")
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

    def test_merge_and_clear(self) -> None:
        old = [[None, "x", "y"], ["a", 1, 2], ["b", 3, 4]]
        self.book("out.xlsx", S=old, T=old)
        self.make_gdx("d.gdx", ("p", "par", 2, {("B", "Y"): 9, ("c", "x"): 8}))
        out = self.run_("gdxxrw d.gdx o=out.xlsx par=p rng=S!A1 merge par=p rng=T!A1 clear")
        base = {"B1": "x", "C1": "y", "A2": "a", "A3": "b"}
        self.assertEqual(self.cells("out.xlsx", "S"), {**base, "B2": 1, "C2": 2, "B3": 3, "C3": 9})
        self.assertEqual(self.cells("out.xlsx", "T"), {**base, "C3": 9})
        self.assertIn("1 record(s) have no matching labels", out)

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
            '=HLOOKUP("y",T!$A$1:$C$3,2,)': "two", "=HLOOKUP(7,T!A1:C3,3,FALSE)": 5,
            '=SUBSTITUTE(ADDRESS(1,COLUMN(),4),"1","")': "B", "=SUBSTITUTE(ADDRESS(1,COLUMN(T!AB3),4),1,)": "AB",
            "=ADDRESS(2,3)": "$C$2", "=ADDRESS(2,3,2)": "C$2", "=ADDRESS(2,3,3)": "$C2",
        }.items():
            with self.subTest(formula):
                self.assertEqual(self.computed(formula, **data), expected)

    def test_formulas_beyond_the_subset_stay_blank(self) -> None:
        for formula in (
            "=SUM(1,2)", "=2^3", "=50%", "=T!A1 T!A2", "=T!A:A", "=T!A1:A2", "={1,2}", "=name", "=[1]T!A1", "=1+", "=(1",
            '=HLOOKUP("x",T!A1:C2,2)', '=HLOOKUP("x*",T!A1:C2,2,0)', '=IF("a"<"b",1,2)', '="1e3 USD"+1', "=1E20&1",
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


if __name__ == "__main__":
    unittest.main()
