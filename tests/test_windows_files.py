"""Files as people have them on Windows: open in Excel, on another drive, in folders with any letters, in the old code page."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import opengams

HAS_EXCEL = importlib.util.find_spec("openpyxl") is not None
READ = "$call gdxxrw {book} output=in.gdx par=p rng=Trade!A1:C3 rdim=1 cdim=1\n"
LOAD = "set i / a, b /, j / x, y /; parameter p(i,j);\n$gdxin in.gdx\n$load p\n$gdxin\n"


class FilesTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def book(self, path: Path, rows=((None, "x", "y"), ("a", 1, 2), ("b", 3, 4))) -> Path:
        import openpyxl

        book = openpyxl.Workbook()
        book.active.title = "Trade"
        for row in rows:
            book.active.append(row)
        book.save(path)
        return path

    def run_model(self, folder: Path, source: "str | bytes", *args: str, code: int = 0) -> "tuple[str, str]":
        """Run a program as from a terminal, with the output going to a file as in ``opengams run m.gms > out.txt``."""
        (folder / "m.gms").write_bytes(source if isinstance(source, bytes) else source.encode())
        env = {key: value for key, value in os.environ.items() if key not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        env["PYTHONPATH"] = str(Path(opengams.__file__).resolve().parents[1])  # also without an installation
        if os.name != "nt":
            env["PYTHONIOENCODING"] = "cp1252"  # what Windows uses in Western Europe and America
        with open(self.root / "out.txt", "wb") as out, open(self.root / "err.txt", "wb") as err:
            done = subprocess.run([sys.executable, "-m", "opengams", "run", "m.gms", *args], cwd=folder, env=env, stdout=out, stderr=err)
        text, errors = ((self.root / name).read_text(encoding="cp1252", errors="replace") for name in ("out.txt", "err.txt"))
        self.assertEqual(done.returncode, code, errors)
        return text, errors


@unittest.skipUnless(HAS_EXCEL, "needs openpyxl")
class ExcelFiles(FilesTest):
    def test_folder_with_letters_that_the_output_cannot_show(self):
        folder = self.root / "Łódź σχέδιο 2025"
        folder.mkdir()
        self.book(folder / "data.xlsx", ((None, "x", "y"), ("a", 1, 2), (None, 3, 4)))
        (folder / "tax.inc").write_text("scalar tax / 7 /;\n")
        source = READ.format(book="data.xlsx") + "$include tax.inc\n" + LOAD + "display p, tax;"
        for args in ((), ("--gams-arg", "curdir=."), ("--lst", "m.lst")):
            with self.subTest(args=args):
                text, errors = self.run_model(folder, source, "--allow-exec", *args)
                self.assertIn("7.000", text)
                self.assertIn("missing row or column label", text)

    def test_names_with_spaces_and_accents_and_backslashes(self):
        for name in ("Données", "ein gabe"):
            (self.root / name).mkdir()
            self.book(self.root / name / "Außen handel.xlsx")
            text, _ = self.run_model(self.root, READ.format(book=f'"{name}\\Außen handel.xlsx"') + LOAD + "display p;", "--allow-exec")
            self.assertIn("4.000", text)

    def test_import_that_is_checked_works_with_param(self):
        self.book(self.root / "in.xlsx")
        source = ("$call gdxxrw in.xlsx par=p rng=Trade!A1:C3 rdim=1 cdim=1\n$if not exist in.gdx $abort 'import failed'\n"
                  + LOAD + "scalar tax / 1 /; display p, tax;")
        text, _ = self.run_model(self.root, source, "--allow-exec", "--param", "tax=2")
        self.assertRegex(text, r"PARAMETER tax +=? +2\.000")

    @unittest.skipUnless(os.name == "nt", "other systems replace an open file")
    def test_workbook_that_is_open(self):
        out = self.book(self.root / "out.xlsx", ((None, "x"), ("a", 99)))
        before = out.read_bytes()
        source = "set i / a /; parameter q(i) / a 5 /; execute_unload 'q.gdx', q; execute 'gdxxrw q.gdx output=out.xlsx par=q rng=Trade!A1:B9 rdim=1';"
        # Excel lets others read the file, but not replace it. So does this.
        with open(out, "rb"):
            _, errors = self.run_model(self.root, source, "--allow-exec", code=2)
        self.assertIn("out.xlsx", errors)
        self.assertRegex(errors, "[Cc]lose", "say that the workbook has to be closed")
        self.assertEqual(out.read_bytes(), before)
        self.assertEqual(sorted(path.name for path in self.root.glob("*.xlsx*")), ["out.xlsx"], "a temporary file is left")
        self.run_model(self.root, source, "--allow-exec")
        self.assertNotEqual(out.read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "locks of Windows")
    def test_workbook_that_is_open_can_be_read(self):
        with open(self.book(self.root / "in.xlsx"), "rb"):
            text, _ = self.run_model(self.root, READ.format(book="in.xlsx") + LOAD + "display p;", "--allow-exec")
        self.assertIn("4.000", text)


class ProgramFiles(FilesTest):
    def test_program_and_include_in_the_old_code_page(self):
        (self.root / "Szenario ä").mkdir()
        (self.root / "Szenario ä" / "tax.inc").write_bytes("scalar tax 'Steuersätze für Öl' / 7 /;\r\n".encode("cp1252"))
        source = "* Zölle\r\n$include tax.inc\r\nset i / Öl /; parameter p(i) / Öl 3 /; display tax, p;\r\n".encode("cp1252")
        text, _ = self.run_model(self.root, source, "--gams-arg", "curdir=Szenario ä")
        self.assertIn("7.000", text)
        self.assertIn("Öl", text)

    @unittest.skipUnless(os.name == "nt", "drives of Windows")
    def test_working_folder_on_another_drive(self):
        try:
            place = tempfile.TemporaryDirectory(dir="C:\\" if self.root.drive.upper() != "C:" else "D:\\")
        except OSError:
            self.skipTest("only one drive")
        self.addCleanup(place.cleanup)
        for name, value in ((place.name, 7), (self.root, 1)):
            Path(name, "tax.inc").write_text(f"scalar tax / {value} /;\n")
        (self.root / "own.inc").write_text("scalar own / 5 /;\n")
        text, _ = self.run_model(self.root, "$include tax.inc\n$include own.inc\ndisplay tax, own;", "--gams-arg", f"curdir={place.name}")
        self.assertIn("7.000", text)
        self.assertIn("5.000", text)


if __name__ == "__main__":
    unittest.main()
