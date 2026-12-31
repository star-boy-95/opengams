"""Data loss and tracebacks that a new user of the CLI ran into."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from opengams.cli import main
from opengams.errors import OpenGAMSError
from opengams.gdx.binary import is_gdx
from opengams.lang.external import _ONE_NAME
from opengams.manage import custom_sam, trust, web
from opengams.manage import setup as setup_mod
from opengams.models import get_library_model_source


def run_cli(*argv: str) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, err.getvalue()


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class StudioTests(unittest.TestCase):
    def test_solvers_match_the_active_engine(self):
        from opengams._backend import solvers
        from opengams.studio.server import StudioRequestHandler

        request = mock.Mock(path="/api/solvers")
        StudioRequestHandler.do_GET(request)
        engine, available = solvers()
        request._send_json.assert_called_once_with(200, {"engine": engine or "Python", "solvers": available})


class OutputTests(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.model = self.root / "trnsport.gms"
        self.model.write_text(get_library_model_source("trnsport"), encoding="utf-8")

    def test_curdir_and_include_search(self):
        folder = self.root / "scenario"
        opts = [str(self.model), "--gams-arg", f"curdir={folder}"]
        self.model.write_text("$include rates.inc\ndisplay tax;")
        rates = self.root / "rates.inc"
        rates.write_text("scalar tax /0.2/;")
        for cmd in ("run", "check", "export"):
            code, message = run_cli(cmd, *opts)
            self.assertEqual(code, 2)
            self.assertIn(f"Invalid curdir {folder.resolve()}", message)
            self.assertNotIn("using Python", message)
        folder.mkdir()
        for used in (rates, folder / rates.name):
            used.write_text("scalar tax /0.3/;")
            with self.assertLogs("opengams", "INFO") as log:
                self.assertEqual(run_cli("run", *opts)[0], 0)
            self.assertIn(f"using {used.resolve()}", "\n".join(log.output))

    def test_typo_and_decimal_point_hints(self):
        self.model.write_text("variable x; equation tax;\ntax.. x =ee= 3;")
        code, err = run_cli("run", str(self.model))
        self.assertEqual(code, 2)
        self.assertIn("line 2, col 9", err)
        self.assertIn("Use =e=", err)
        self.model.write_text("scalar g /1,25/;")
        for flags in ((), ("--param", "g=1,25")):
            code, err = run_cli("run", str(self.model), *flags)
            self.assertEqual(code, 2)
            self.assertIn("decimal point", err)

    def test_reports_keep_original_and_expanded_lines(self):
        (self.root / "data.inc").write_text("scalar g /2/;\ndisplay g;\n* end")
        self.model.write_text("$include data.inc\nvariable x; equation e; e.. x=e=g; model m /all/;\n"
                              "solve m using cns;\ndisplay x.l;")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["run", str(self.model), "--json"]), 0)
        report = json.loads(out.getvalue())
        for rec, file, line in ((report["displays"][0], "data.inc", 2), (report["solves"][0], self.model.name, 3),
                                (report["displays"][1], self.model.name, 4)):
            self.assertEqual((rec["source_file"], rec["source_line"]), (file, line))
            self.assertIn(f"[{file}:{line}]", report["listing"])
        self.assertGreater(report["solves"][0]["line"], 3)
        listing = self.root / "out.lst"
        self.assertEqual(run_cli("run", str(self.model), "--lst", str(listing))[0], 0)
        self.assertIn("[data.inc:2]", listing.read_text())
        self.assertIn(f"[{self.model.name}:3]", listing.read_text())

    def test_call_options(self):
        self.model.write_text("variable x; equation e; e.. x=g=2; model m /all/; solve m using lp minimizing x; "
                              "display m.iterlim,m.reslim,m.optca,m.optcr,m.nodlim;")
        out = self.root / "test.lst"
        args = ["run", str(self.model), "--lst", str(out)]
        options = ["LP=simplex", "iterLim=11", "reslim=12", "optca=13", "optcr=0.25", "nodlim=15"]
        self.assertEqual(run_cli(*args, *("--gams-arg=" + x for x in options))[0], 0)
        text = out.read_text()
        self.assertIn("SOLVER  SIMPLEX", text)
        for name, number in (("iterlim", 11), ("reslim", 12), ("optca", 13), ("optcr", 0.25), ("nodlim", 15)):
            self.assertRegex(text, rf"m[.]{name}\s+=\s+{number:.3f}")
        for option in ("save=test", "restart=missing", "typo=1", "iterlim=1.5", "reslim=-1", "lp=", "pw=1"):
            code, err = run_cli(*args, "--gams-arg", option)
            self.assertEqual(code, 2, option)
            self.assertIn(option.split("=")[0].replace("pw", "pagewidth"), err)

    def test_compatibility_options_and_custom_substitutions(self):
        self.model.write_text("$include values.inc\nabort$(tax<>5) 'bad options';")
        (self.root / "values.inc").write_text("scalar tax; tax=%gams.user1%+%gams.foo%;")
        opts = ["lo=2", "limrow=0", "limcol=0", "optfile=1", "u1=2", "foo=3"]
        code, err = run_cli("run", str(self.model), *("--gams-arg=" + x for x in opts))
        self.assertEqual(code, 0, err)
        for name in ("lo", "limrow", "limcol", "optfile"):
            self.assertIn(f"{name} has no effect", err)
        self.model.write_text("$ifThen 1==0\nscalar tax /%gams.foo%/;\n$endIf\nscalar x;")
        code, err = run_cli("run", str(self.model), "--gams-arg=foo=3")
        self.assertEqual(code, 2)
        self.assertIn("did not read %gams.foo%", err)

    def test_an_option_is_told_once_and_by_every_name(self):
        """The command line and the engine both know the options; only one of them may speak."""
        self.model.write_text("scalar a, b; a = %gams.user1%; b = uniform(0,1);\nabort$(a <> 2) 'bad', a;")
        run = ["run", str(self.model), "--gams-arg=-u1=2"]
        code, err = run_cli(*run, "--gams-arg=pageSize=50", "--gams-arg=optfile=1", "--gams-arg=limrow=0")
        self.assertEqual(code, 0, err)
        for name in ("pagesize", "optfile", "limrow"):
            self.assertEqual(err.count(name), 1, err)
        for name in ("s", "-save", "r", "Restart"):
            self.assertIn("is unsupported", run_cli(*run, f"--gams-arg={name}=x")[1])
        self.assertIn("Invalid workdir", run_cli(*run, "--gams-arg=wdir=missing")[1])
        for option in ("holdfixed=1", "decimals=5", "dispwidth=12", "optcr=0.5"):
            self.assertEqual(run_cli(*run, "--gams-arg=" + option), (0, ""))

    def test_every_spelling_is_the_same_option(self):
        """"The GAMS Call" writes options plain, with a dash or a slash, in any case; the last one counts."""
        out = self.root / "test.lst"
        for folder, demand, factor in (("tax", 3, 3), ("tax/base", 4, 12), ("base", 5, 6)):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            (self.root / folder / "d.inc").write_text(f"scalar demand /{demand}/;")
            (self.root / folder / "f.inc").write_text(f"scalar factor /{factor}/;")

        def shown(source, *options):
            self.model.write_text(source)
            code, err = run_cli("run", str(self.model), "--lst", str(out), *("--gams-arg=" + x for x in options))
            self.assertEqual(code, 0, err)
            return [float(x) for x in re.findall(r"PARAMETER \w+\s+=\s+(\S+)", out.read_text())], err

        folders = "$include d.inc\n$include %gams.wdir%f.inc\ndisplay demand, factor;"
        solve = ("scalar cr /%gams.optcr%/, actual; variable z; equation e; e.. z=e=2; model m/all/;"
                 "solve m using lp min z; actual=m.optcr; display cr, actual;")
        for first, last in (("", "/"), ("/", "-"), ("-", "/"), ("/", "")):
            with self.subTest(first=first, last=last):
                self.assertEqual(shown(folders, f"{first}wdir={self.root}/base", f"{last}workDir={self.root}/tax")[0], [3, 3])
                self.assertEqual(shown("scalar r /%gams.user1%/; display r;", f"{first}u1=7", f"{last}USER1=12")[0], [12])
                self.assertEqual(shown("scalar r /%gams.foo%/; display r;", f"{first}foo=7", f"{last}Foo=15")[0], [15])
                self.assertEqual(shown(solve, f"{first}optcr=0.9", f"{last}OptCR=0.02")[0], [0.02, 0.02])
                shown(solve.replace("%gams.optcr%", "0"), f"{first}lp=simplex", f"{last}LP=default")
                chosen = re.search(r"SOLVER  \w+", out.read_text()).group()
                shown(solve.replace("%gams.optcr%", "0"))
                self.assertIn(chosen, out.read_text())
                shown(solve.replace("%gams.optcr%", "0"), f"{first}LP=nosuch", f"{last}lp=default")
                plain, said = shown("scalar draw; draw=uniform(0,1); display draw;", "seed=5")
                self.assertEqual(shown("scalar draw; draw=uniform(0,1); display draw;", f"{first}Seed=7", f"{last}SEED=5"), (plain, said))
                for one, two, name in (("limrow=1", "LimRow=2", "limrow"), ("ps=77", "pageSize=99", "pagesize"), ("lo=2", "logOption=3", "lo")):
                    self.assertEqual(shown("scalar x;", first + one, last + two)[1].count(f"{name} has no effect"), 1)
        code, err = run_cli("run", str(self.model), "--gams-arg=cdir=absent", f"--gams-arg=wdir={self.root}/tax")
        self.assertEqual(code, 2)
        self.assertIn("Invalid curdir", err)

    def test_every_documented_synonym(self):
        """Both engines know the same pairs, and a value is found by either name."""
        self.assertEqual(len(_ONE_NAME), 60 - 1 + 5)  # user1 to user5 are one entry in the list of the guide
        source = Path(__file__).resolve().parents[1] / "crates/opengams-engine/src/source/call.rs"
        if source.exists():
            table = source.read_text().partition("const SYNONYMS")[2].partition("];")[0]
            self.assertEqual(dict(re.findall(r'\["(\w+)", "(\w+)"\]', table)), _ONE_NAME)
        out = self.root / "test.lst"
        for one, two in (("al", "appendLog"), ("pc", "pageContr"), ("er", "errorLog"), ("jt", "jobTrace"), ("iDir", "inputDir"), ("a", "action")):
            for given, other in ((one, two), (two, one)):
                for asked in (one, two):
                    self.model.write_text(f"scalar x /%gams.{asked}%/; display x;")
                    for options in ([f"{given}=2"], [f"{other}=1", f"/{given}=2"]):
                        with self.subTest(asked=asked, options=options):
                            code, err = run_cli("run", str(self.model), "--lst", str(out), *("--gams-arg=" + x for x in options))
                            self.assertEqual(code, 0, err)
                            self.assertLessEqual(err.count("no effect"), 1)
                            self.assertRegex(out.read_text(), r"PARAMETER x\s+=\s+2\.000")

    def test_the_program_counts_more_than_the_call(self):
        self.model.write_text("option decimals = 1; scalar a /3.14159/; display a; option decimals = 4; display a;")
        out = self.root / "test.lst"
        for option, shown in (("decimals=2", "3.1"), ("optcr=0.5", "3.1")):
            self.assertEqual(run_cli("run", str(self.model), "--lst", str(out), "--gams-arg=" + option), (0, ""))
            self.assertRegex(out.read_text(), rf"=\s+{shown}\s")
        self.model.write_text("scalar a /3.14159/; display a;")
        self.assertEqual(run_cli("run", str(self.model), "--lst", str(out), "--gams-arg=decimals=2"), (0, ""))
        self.assertRegex(out.read_text(), r"=\s+3\.14\s")

    def test_check_overrides_and_warns_about_commands(self):
        self.model.write_text("scalar g /0/; scalar x; x=1/g;")
        code, err = run_cli("check", str(self.model), "--param", "g=2", "--allow-exec")
        self.assertEqual(code, 0, err)
        self.assertIn("$call", err)

    def test_bad_parameter_cannot_replace_a_result(self):
        self.model.write_text("$include data.inc\nfile f /marker/; put f 'changed'; putclose;\nexecute_unload 'out.gdx', tax;")
        (self.root / "data.inc").write_text("$if set policy scalar tax /2/;")
        for name in ("marker", "out.gdx", "old.lst"):
            (self.root / name).write_text("old")
        args = [str(self.model), "--gams-arg=--policy=1", "--param", "tax=4"]
        for command in ("run", "export"):
            opts = ["--lst", str(self.root / "old.lst")] if command == "run" else ["--format", "json"]
            code, err = run_cli(command, *args, *opts, "--param", "tx=5")
            self.assertEqual(code, 2)
            self.assertIn("Unknown parameter(s) in --param: 'tx'", err)
            for name in ("marker", "out.gdx", "old.lst"):
                self.assertEqual((self.root / name).read_text(), "old")
        self.assertEqual(run_cli("run", *args), (0, ""))
        self.assertTrue(is_gdx(self.root / "out.gdx"))
        self.model.write_text("$declareAndLoad out.gdx\ndisplay tax;")
        self.assertEqual(run_cli("run", *args), (0, ""))

    def test_override_uses_the_actual_compile_time_branch(self):
        self.model.write_text("$call gams write.gms\n$ifThen exist x.gdx\n$declareAndLoad x.gdx\n"
                              "$else\n$abort missing\n$endIf\nabort$(tax<>2) 'bad override';")
        (self.root / "write.gms").write_text("scalar tax /1/; execute_unload 'x.gdx',tax;")
        flags = ["--allow-exec", "--param", "tax=2"]
        self.assertEqual(run_cli("run", str(self.model), *flags)[0], 0)
        self.model.write_text("$call gams write.gms\n$include generated.inc\nabort$(tax<>2) 'bad override';")
        (self.root / "write.gms").write_text("file f /generated.inc/; put f 'scalar tax /1/;'/; putclose;")
        self.assertEqual(run_cli("run", str(self.model), *flags)[0], 0)
        self.model.write_text("$call gams write.gms\n$ifThen exist absent.txt\nscalar a /1/;\n"
                              "$else\nscalar b /1/;\n$endIf\nabort$(b<>2) 'bad override';")
        for command in ("run", "check", "export"):
            args = [command, str(self.model), "--allow-exec", "--param"]
            extra = ["--format", "json"] if command == "export" else []
            code, err = run_cli(*args, "a=2", *extra)
            self.assertEqual(code, 2)
            self.assertIn("Unknown parameter(s) in --param: 'a'", err)
            self.assertEqual(run_cli(*args, "b=2", *extra)[0], 0)

    def test_gdx_extension_writes_binary_gdx(self) -> None:
        out = self.root / "out.gdx"
        self.assertEqual(run_cli("run", str(self.model), "-q", "--ogdx", str(out))[0], 0)
        self.assertTrue(is_gdx(out))
        code, err = run_cli("export", str(self.model), "--format", "json", "-o", str(self.root / "e.gdx"))
        self.assertEqual(code, 2)
        self.assertIn("run --ogdx", err)

    def test_output_over_the_model_is_refused(self) -> None:
        source = self.model.read_bytes()
        for argv in (["run", "-q", "--lst"], ["run", "-q", "--ogdx"], ["export", "-o"]):
            code, err = run_cli(argv[0], str(self.model), *argv[1:], str(self.model))
            self.assertEqual((code, self.model.read_bytes()), (2, source), argv)
            self.assertIn("Refusing to overwrite", err)

    def test_run_on_a_directory_is_one_line(self) -> None:
        code, err = run_cli("run", str(self.root))
        self.assertEqual((code, len(err.strip().splitlines())), (2, 1), err)

    def test_busy_port_is_one_line(self) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = str(taken.getsockname()[1])
            for argv in (["studio"], ["manage", "ui", str(self.root)]):
                code, err = run_cli(*argv, "--port", port, "--no-open")
                self.assertEqual(code, 2)
                self.assertIn(f"Port {port} is already in use", err)
        denied = PermissionError(errno.EACCES, "forbidden")
        with mock.patch("opengams.studio.server.create_studio_server", side_effect=denied):
            self.assertIn("forbidden", run_cli("studio", "--port", port, "--no-open")[1])  # such as port 80 on Linux
        denied.winerror = 10013
        with mock.patch("opengams.studio.server.create_studio_server", side_effect=denied):
            self.assertIn(f"Port {port} is already in use or reserved by Windows", run_cli("studio", "--port", port, "--no-open")[1])


class ClosedPipeTests(TempDirTest):
    def run_closed(self, *args: str, unbuffered: str = "") -> tuple[int, str]:
        """Run Python with a stdout pipe that nobody reads."""
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            done = subprocess.run(
                [sys.executable, *args],
                stdout=write_end,
                stderr=subprocess.PIPE,
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "PYTHONUNBUFFERED": unbuffered},
                timeout=120,
            )
        finally:
            os.close(write_end)
        return done.returncode, done.stderr.decode()

    def test_closed_output_is_quiet(self) -> None:
        big = self.root / "big.gms"
        big.write_text("Set i / 1*20000 /;\nParameter p(i);\np(i) = ord(i);\nDisplay p;\n", encoding="utf-8")
        for unbuffered in ("", "1"):
            for argv in (["run", str(big)], ["library", "show", "trnsport"], ["library", "list"], ["solvers"], ["check", str(big)]):
                self.assertEqual(self.run_closed("-m", "opengams", *argv, unbuffered=unbuffered), (1, ""), argv)

    def test_another_closed_pipe_is_an_error(self) -> None:
        for exc in (BrokenPipeError(errno.EPIPE, "Broken pipe"), OSError(errno.EINVAL, "Invalid argument")):
            with mock.patch("opengams.cli._cmd_solvers", side_effect=exc):
                self.assertEqual(run_cli("solvers"), (2, f"OpenGAMS Error: {exc}\n"))

    def test_failed_write_is_reported_once(self) -> None:
        class Broken(io.StringIO):
            def write(self, text: str) -> int:
                raise self.error

            def flush(self) -> None:
                raise self.error

            def fileno(self) -> int:
                return self.fd

        read_end, pipe = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, pipe)
        report = os.open(self.root / "report.txt", os.O_WRONLY | os.O_CREAT)
        self.addCleanup(os.close, report)
        invalid = (2, "OpenGAMS Error: [Errno 22] Invalid\n")
        for platform, fd, error, expected in (
            (sys.platform, pipe, BrokenPipeError(errno.EPIPE, "Broken pipe"), (1, "")),
            (sys.platform, report, OSError(errno.ENOSPC, "No space left"), (2, "OpenGAMS Error: [Errno 28] No space left\n")),
            ("win32", pipe, OSError(errno.EINVAL, "Invalid"), (1, "")),
            ("win32", report, OSError(errno.EINVAL, "Invalid"), invalid),
            ("linux", pipe, OSError(errno.EINVAL, "Invalid"), invalid),
        ):
            stream = Broken()
            stream.error = error
            stream.fd = os.dup(fd)  # the command points it to the null device
            self.addCleanup(os.close, stream.fd)
            err = io.StringIO()
            with (
                mock.patch.object(sys, "platform", platform),
                contextlib.redirect_stdout(stream),
                contextlib.redirect_stderr(err),
            ):
                code = main(["library", "show", "trnsport"])
            self.assertEqual((code, err.getvalue()), expected)

    def test_closed_output_does_not_hide_a_failure(self) -> None:
        script = (
            "import sys; from opengams import cli; from opengams.errors import OpenGAMSError\n"
            "def fail(args):\n    print('partial output')\n    {}\n"
            "cli._cmd_solvers = fail; sys.exit(cli.main(['solvers']))"
        )
        self.assertEqual(
            self.run_closed("-c", script.format("raise OpenGAMSError('boom')")), (2, f"OpenGAMS Error: boom{os.linesep}")
        )
        self.assertEqual(self.run_closed("-c", script.format("return 3")), (3, ""))
        for exc in ("RuntimeError('boom')", "KeyboardInterrupt"):
            self.assertIn(exc.split("(")[0], self.run_closed("-c", script.format(f"raise {exc}"))[1])


class OverwriteTests(TempDirTest):
    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_sam_template_keeps_an_existing_workbook(self) -> None:
        book = self.root / "sam.xlsx"
        book.write_bytes(b"my edits")
        code, err = run_cli("manage", "sam-template", str(book))
        self.assertEqual((code, book.read_bytes()), (2, b"my edits"))
        self.assertIn("--force", err)
        self.assertEqual(run_cli("manage", "sam-template", str(book), "--force")[0], 0)
        self.assertNotEqual(book.read_bytes(), b"my edits")

    def link(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_sam_template_does_not_follow_a_dangling_link(self) -> None:
        book, target = self.root / "sam.xlsx", self.root / "target.xlsx"
        self.link(book, target)
        code, err = run_cli("manage", "sam-template", str(book))
        self.assertEqual((code, target.exists()), (2, False))
        self.assertIn("--force", err)

    def make_project(self) -> tuple[Path, list[str]]:
        """A project folder that setup has not touched yet, and the setup command for it."""
        source = self.root / "source"
        source.mkdir()
        (source / "run.gms").write_text("Scalar a / 1 /;\n", encoding="utf-8")
        project = self.root / "project"
        project.mkdir()
        return project, ["manage", "setup", str(project), "--source-dir", str(source), "--skip-preflight"]

    def test_setup_keeps_a_git_repository_in_model(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        for folder in (project / "model", project / "model" / "sub"):
            head = folder / ".git" / "HEAD"
            head.parent.mkdir(parents=True)
            head.write_text("ref: refs/heads/main\n", encoding="utf-8")
            code, err = run_cli(*argv)
            self.assertEqual((code, head.is_file()), (2, True))
            self.assertIn(".git", err)
            self.assertIn("--force", err)
            shutil.rmtree(head.parent)

    def test_setup_ignores_files_that_nobody_made_on_purpose(self) -> None:
        project, argv = self.make_project()
        # a worktree or submodule has a .git file, which setup itself copies
        (self.root / "source" / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        self.assertEqual(run_cli(*argv)[0], 0)
        (project / "model" / "__pycache__").mkdir()
        (project / "model" / "__pycache__" / "a.pyc").write_bytes(b"x")
        (project / "model" / ".DS_Store").write_bytes(b"x")
        self.assertEqual(run_cli(*argv)[0], 0)
        # Finder also leaves one in the checkout, and rewrites the copy when the user opens model/
        (self.root / "source" / ".DS_Store").write_bytes(b"x")
        self.assertEqual(run_cli(*argv)[0], 0)
        (project / "model" / ".DS_Store").write_bytes(b"y")
        self.assertEqual(run_cli(*argv)[0], 0)
        # only the content tells a file of macOS from one of the user
        (project / "model" / "._run.gms").write_bytes(b"\x00\x05\x16\x07")
        self.assertEqual(run_cli(*argv)[0], 0)
        (project / "model" / "._draft.inc").write_text("my draft", encoding="utf-8")
        code, err = run_cli(*argv)
        self.assertEqual((code, (project / "model" / "._draft.inc").is_file()), (2, True))
        self.assertIn("--force", err)

    def test_setup_keeps_a_file_named_model(self) -> None:
        project, argv = self.make_project()
        model = project / "model"
        model.write_text("my notes", encoding="utf-8")
        code, err = run_cli(*argv)
        self.assertEqual((code, [p.name for p in project.iterdir()]), (2, ["model"]))
        self.assertEqual(model.read_text(encoding="utf-8"), "my notes")
        self.assertIn("--force", err)
        self.assertEqual(run_cli(*argv, "--force")[0], 0)
        self.assertTrue((model / "run.gms").is_file())
        self.assertEqual(list(project.glob(".model_backup_*")), [])

    def test_setup_keeps_a_link_named_model(self) -> None:
        project, argv = self.make_project()
        elsewhere = self.root / "elsewhere"
        self.link(project / "model", elsewhere)
        for _ in range(2):  # dangling, then a folder
            self.assertEqual(run_cli(*argv)[0], 2)
            self.assertTrue((project / "model").is_symlink())
            elsewhere.mkdir(exist_ok=True)
        (elsewhere / "mine.gms").write_text("mine", encoding="utf-8")
        self.assertEqual(run_cli(*argv, "--force")[0], 0)
        self.assertFalse((project / "model").is_symlink())
        self.assertTrue((elsewhere / "mine.gms").is_file())  # only the link is replaced

    def test_interrupted_swap_restores_the_model(self) -> None:
        project, argv = self.make_project()

        def interrupted(src: str, dst: str) -> None:
            Path(dst).mkdir()
            (Path(dst) / "half.gms").write_text("half", encoding="utf-8")
            raise KeyboardInterrupt

        for before in ([], ["run.gms"]):
            with mock.patch.object(setup_mod.shutil, "move", interrupted), self.assertRaises(KeyboardInterrupt):
                run_cli(*argv)
            self.assertEqual([p.name for p in project.glob("model/*")], before)
            self.assertEqual(list(project.glob(".model_backup_*")), [])
            self.assertEqual(run_cli(*argv)[0], 0)

    def test_interrupt_at_any_later_step_is_harmless(self) -> None:
        def at_start(real, *args, **kwargs):
            raise KeyboardInterrupt

        def when_done(real, *args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        for first_setup in (True, False):
            for name, step, last_arg, model_after in (
                ("shutil.move", at_start, "new", "old"),
                ("os.rename", when_done, "model", "old"),
                ("os.replace", at_start, "project.json", "old"),
                ("shutil.rmtree", at_start, None, "new"),
            ):
                with self.subTest(name, first_setup=first_setup), tempfile.TemporaryDirectory() as tmp:
                    self.root = Path(tmp)
                    project, argv = self.make_project()
                    model = project / "model" / "run.gms"
                    if not first_setup:
                        self.assertEqual(run_cli(*argv)[0], 0)
                    before = model.read_bytes() if model.exists() else None
                    (self.root / "source" / "run.gms").write_text("Scalar b / 2 /;\n", encoding="utf-8")
                    module, function = name.split(".")
                    real = getattr({"os": os, "shutil": shutil}[module], function)
                    armed = [True]

                    def inject(*args, **kwargs):
                        path = Path(str(args[0] if last_arg is None else args[1]))
                        wanted = path.name.startswith(".model_backup_") if last_arg is None else path.name == last_arg
                        if armed and wanted:
                            armed.clear()
                            try:
                                step(real, *args, **kwargs)
                            finally:
                                if model_after == "old" and name != "shutil.move":
                                    (project / "model" / "mine.gms").write_text("mine", encoding="utf-8")
                        return real(*args, **kwargs)

                    with mock.patch(name, inject), self.assertRaises(KeyboardInterrupt):
                        run_cli(*argv)
                    if model_after == "old":
                        self.assertEqual(model.read_bytes() if model.exists() else None, before)
                        self.assertEqual(list(project.glob(".model_backup_*/old")), [])
                        # The new model was visible for a moment, and a file saved in it then is kept
                        saved = list(project.glob(".model_backup_*/new/mine.gms"))
                        self.assertEqual(len(saved), 0 if name == "shutil.move" else 1)
                    else:
                        self.assertIn(b"Scalar b", model.read_bytes())
                    self.assertEqual(run_cli(*argv), (0, ""))
                    self.assertIn(b"Scalar b", model.read_bytes())

    def test_interrupt_right_after_the_backup_restores_the_model(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        real = os.rename

        def interrupted(path: object, target: object) -> None:
            real(path, target)
            if Path(str(path)) == project.resolve() / "model":
                raise KeyboardInterrupt

        with mock.patch("os.rename", interrupted), self.assertRaises(KeyboardInterrupt):
            run_cli(*argv)
        self.assertEqual([p.name for p in project.glob("model/*")], ["run.gms"])

    def test_failed_rollback_keeps_the_backup(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        real = os.rename

        def stuck(path: object, target: object) -> None:
            if Path(str(target)) == project.resolve() / "model":
                raise PermissionError(errno.EACCES, "Permission denied", str(path), None, str(target))
            real(path, target)

        with mock.patch("os.rename", stuck):
            code, err = run_cli(*argv)
        self.assertEqual(code, 2)
        self.assertIn(".model_backup_", err)
        self.assertEqual(len(list(project.glob(".model_backup_*/old/run.gms"))), 1)

    def edited_project(self) -> tuple[Path, list[str]]:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        edited = project.resolve() / "model" / "run.gms"
        edited.write_text("Scalar a / 2 /;\n", encoding="utf-8")
        return edited, argv

    def test_failed_lookup_does_not_mean_that_there_is_no_model(self) -> None:
        edited, argv = self.edited_project()
        real, failures = os.lstat, [OSError(errno.EIO, "Input/output error")]

        def lstat(path: object, **kwargs: object) -> os.stat_result:
            if path in (edited.parent, str(edited.parent)) and failures:
                raise failures.pop()
            return real(path, **kwargs)

        with mock.patch("os.lstat", lstat):
            self.assertEqual(run_cli(*argv)[0], 2)
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 2 /;\n")

    def test_failed_lookup_during_the_rollback_keeps_the_model(self) -> None:
        edited, argv = self.edited_project()
        real_lstat, real_rename, interrupts = os.lstat, os.rename, [KeyboardInterrupt()]

        def lstat(path: object, **kwargs: object) -> os.stat_result:
            if Path(str(path)).parent.name.startswith(".model_backup_"):
                raise OSError(errno.EIO, "Input/output error")
            return real_lstat(path, **kwargs)

        def rename(src: object, dst: object, **kwargs: object) -> None:
            if Path(str(dst)) == edited.parent and interrupts:
                raise interrupts.pop()
            real_rename(src, dst, **kwargs)

        with mock.patch("os.lstat", lstat), mock.patch("os.rename", rename), self.assertRaises(KeyboardInterrupt):
            run_cli(*argv, "--force")
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 2 /;\n")

    def test_edit_during_the_download_is_kept(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        edited = project / "model" / "run.gms"

        def edit(**kwargs: object) -> None:  # runs after the first check
            edited.write_text("Scalar a / 2 /;\n", encoding="utf-8")

        with self.assertRaisesRegex(OpenGAMSError, "--force"):
            setup_mod.setup_project(project, source_dir=self.root / "source", preflight_fn=edit)
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 2 /;\n")
        self.assertEqual(list(project.glob(".model_backup_*")), [])
        setup_mod.setup_project(project, source_dir=self.root / "source", preflight_fn=edit, force=True)
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 1 /;\n")

    def test_unreadable_folder_is_not_skipped(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        mine = project / "model" / "locked" / "mine.gms"
        mine.parent.mkdir()
        mine.write_text("mine", encoding="utf-8")
        real = os.scandir

        def scandir(path: object = ".") -> object:
            if Path(str(path)).name == "locked":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real(path)

        with mock.patch("os.scandir", scandir):
            code, err = run_cli(*argv)
            for compute in (
                setup_mod.compute_manifest_sha256,
                trust.compute_manifest_sha256,
                web._compute_manifest_sha256_fallback,
            ):
                with self.assertRaisesRegex(OpenGAMSError, "locked"):
                    compute(project / "model")
        self.assertEqual((code, mine.is_file()), (2, True))
        self.assertIn("locked", err)

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_sam_template_keeps_a_file_that_its_check_missed(self) -> None:
        book = self.root / "sam.xlsx"
        book.write_bytes(b"my edits")
        with mock.patch("os.path.lexists", return_value=False), mock.patch("os.path.exists", return_value=False):
            code, err = run_cli("manage", "sam-template", str(book))
        self.assertEqual((code, book.read_bytes()), (2, b"my edits"))
        self.assertIn("--force", err)

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_failed_save_leaves_no_broken_sam_template(self) -> None:
        def save(book: object, target: object) -> None:
            with contextlib.nullcontext(target) if hasattr(target, "write") else open(target, "wb") as out:
                out.write(b"half")
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("openpyxl.workbook.workbook.Workbook.save", save):
            code, err = run_cli("manage", "sam-template", str(self.root / "sam.xlsx"))
        self.assertEqual((code, list(self.root.iterdir())), (2, []))
        self.assertIn("No space left", err)

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_failed_write_of_a_sam_template_deletes_nothing(self) -> None:
        book, theirs = self.root / "sam.xlsx", self.root / "theirs.xlsx"
        theirs.write_bytes(b"theirs")

        class FullDisk(io.FileIO):
            def write(self, data: object) -> int:
                if sys.platform != "win32":  # an open file cannot be replaced there
                    os.replace(theirs, book)
                raise OSError(errno.ENOSPC, "No space left on device")

        def open_full(path: Path, mode: str) -> io.BufferedWriter:
            return io.BufferedWriter(FullDisk(path, mode))

        with mock.patch.object(custom_sam, "open", open_full, create=True):
            code, err = run_cli("manage", "sam-template", str(book))
        self.assertEqual(code, 2)
        self.assertIn("No space left", err)
        self.assertEqual((theirs if theirs.exists() else book).read_bytes(), b"theirs")

    def test_setup_keeps_edited_model_files(self) -> None:
        project, argv = self.make_project()
        self.assertEqual(run_cli(*argv)[0], 0)
        self.assertEqual(run_cli(*argv)[0], 0)  # an untouched model is refreshed as before
        edited = project / "model" / "run.gms"
        edited.write_text("Scalar a / 2 /;\n", encoding="utf-8")
        code, err = run_cli(*argv)
        self.assertEqual((code, edited.read_text(encoding="utf-8")), (2, "Scalar a / 2 /;\n"))
        self.assertIn("--force", err)
        self.assertEqual(run_cli(*argv, "--force")[0], 0)
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 1 /;\n")


class DownloadTests(TempDirTest):
    def download(self, header: tuple[str, str], body: bytes) -> tuple[int, str]:
        """Fetch from a local server that hangs up early; returns the number of requests and the error."""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                requests.append(self.path)
                self.send_response(200)
                self.send_header(*header)
                self.send_header("Connection", "close")
                self.end_headers()
                with contextlib.suppress(ConnectionError):  # the full disk test hangs up first
                    self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        real = urllib.request.urlopen
        local = f"http://127.0.0.1:{server.server_address[1]}/a.tar.gz"
        try:
            with mock.patch("urllib.request.urlopen", lambda req, timeout: real(local, timeout=timeout)):
                with self.assertRaises(OpenGAMSError) as caught:
                    setup_mod._download_archive("https://example.invalid/a.tar.gz", self.root / "a.tar.gz")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        return len(requests), str(caught.exception)

    def test_broken_downloads_are_retried_then_reported(self) -> None:
        for header, body in ((("Transfer-Encoding", "chunked"), b"100\r\nshort"), (("Content-Length", "1000"), b"short")):
            count, message = self.download(header, body)
            self.assertEqual(count, setup_mod.DOWNLOAD_ATTEMPTS)
            self.assertIn("IncompleteRead", message)
            self.assertIn("--archive", message)
            self.assertNotIn("\n", message)

    def test_full_disk_is_not_a_network_error(self) -> None:
        class FullDisk(io.FileIO):
            def write(self, data: object) -> int:
                raise OSError(errno.ENOSPC, "No space left on device")

        def open_full(path: Path, mode: str) -> io.BufferedWriter:
            return io.BufferedWriter(FullDisk(path, mode))

        # a small body fails when the file is closed, a large one when it is written
        for body in (b"x" * 10, b"x" * 300_000):
            with mock.patch.object(setup_mod, "open", open_full, create=True):
                count, message = self.download(("Content-Length", str(len(body))), body)
            self.assertEqual(count, 1)
            self.assertIn("No space left on device", message)
            self.assertIn(str(self.root), message)
            self.assertNotIn("--archive", message)


if __name__ == "__main__":
    unittest.main()
