"""The profiler measures the ordinary execution path, including failed runs."""

import io
import json
import unittest
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from opengams import run_gams
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import IPOPTSolver
from scripts import profile_run


class ProfileTests(unittest.TestCase):
    def test_report_collisions_rejected_before_running(self):
        with TemporaryDirectory() as folder, patch("sys.stderr"), patch.object(profile_run.cli, "main") as run:
            model = Path(folder) / "model.gms"
            model.write_text("scalar foo /42/;", encoding="utf-8")
            link = model.with_suffix(".link")
            link.hardlink_to(model)
            source = Path(folder) / "model" / "run.gms"
            source.parent.mkdir()
            source.write_text("scalar x;", encoding="utf-8")
            output = model.with_suffix(".out")
            for args in (
                [model, "--json-out", output, "--markdown-out", output],
                [model, "--json-out", output, "--ogdx", output],
                [model, "--markdown-out", output, "--lst", output],
                [model, "--lst", output, "--ogdx", output],
                [model, "--json-out", source.parent / "missing" / "out.json"],
                [model, "--json-out", model],
                [model, "--markdown-out", link],
                ["--builtin", "--json-out", model, "--markdown-out", link],
                ["--manage", folder, "--json-out", source],
            ):
                for flag in ("--json-out", "--markdown-out"):
                    if flag not in args:
                        args.extend([flag, Path(folder) / flag[2:]])
                with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                    profile_run.main(list(map(str, args)))
                self.assertEqual(error.exception.code, 2)
            run.assert_not_called()
            self.assertEqual(model.read_text(encoding="utf-8"), "scalar foo /42/;")
            self.assertEqual(source.read_text(encoding="utf-8"), "scalar x;")

    def test_model_output_created_during_run_is_preserved(self):
        for report in ("--json-out", "--markdown-out"):
            with self.subTest(report=report), TemporaryDirectory() as folder, patch("sys.stderr"):
                model = Path(folder) / "model.gms"
                model.write_text("scalar foo /42/; execute_unload 'out.gdx', foo;", encoding="utf-8")
                output = model.parent / "out.gdx"
                other = "--markdown-out" if report == "--json-out" else "--json-out"
                with patch("sys.stdout", new_callable=io.StringIO) as stdout, self.assertRaises(SystemExit) as error:
                    profile_run.main([str(model), report, str(output), other, str(model.with_suffix(".other"))])
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(json.loads(stdout.getvalue())["name"], model.name)
                with profile_run.binary.GdxFile(output) as data:
                    self.assertEqual(data.load("foo").records[()], 42.0)

    def test_report_path_error_is_usage_error(self):
        with TemporaryDirectory() as folder, patch("sys.stderr"), patch.object(profile_run.cli, "main") as run:
            loop = Path(folder) / "loop"
            try:
                loop.symlink_to(loop)
            except OSError as exc:
                self.skipTest(str(exc))
            with self.assertRaises(SystemExit) as error:
                profile_run.main(["model.gms", "--json-out", str(loop / "out")])
            self.assertEqual(error.exception.code, 2)
            run.assert_not_called()

    def test_report_cannot_alias_future_listing(self):
        with TemporaryDirectory() as folder, patch("sys.stderr"), patch.object(profile_run.cli, "main") as run:
            listing = Path(folder) / "future.lst"
            alias = listing.with_suffix(".link")
            try:
                alias.symlink_to(listing)
            except OSError as exc:
                self.skipTest(str(exc))
            with self.assertRaises(SystemExit) as error:
                profile_run.main(["model.gms", "--lst", str(listing), "--json-out", str(alias)])
            self.assertEqual(error.exception.code, 2)
            run.assert_not_called()

    def test_exclusive_phases_and_restoration(self):
        source = """
            variable z; equation e; e.. z =e= 1; model m /all/;
            solve m using lp minimizing z;
            solve m using lp minimizing z;
            scalar out; out = z.l;
        """
        original = GAMSRuntime.instantiate_model
        with patch.object(profile_run, "perf_counter", side_effect=count()), \
                patch.object(profile_run, "process_time", side_effect=[3.0, 5.5]):
            row, ctx = profile_run.Profile().measure("twice", lambda: run_gams(source, solver="simplex"))
        self.assertIs(GAMSRuntime.instantiate_model, original)
        self.assertEqual(row["cpu_seconds"], 2.5)
        self.assertEqual(ctx.params["out"].get(()), 1)
        self.assertEqual(row["solvers"], {"simplex": 2})
        self.assertEqual(row["calls"]["instantiate"], 2)
        self.assertEqual(sum(row["seconds"].values()), row["wall_seconds"])
        for phase in ("parse", "preprocess", "data_calibration", "inter_solve", "instantiate",
                      "solve", "verify", "reporting"):
            self.assertGreater(row["seconds"][phase], 0, phase)

    def test_cli_gdx_and_failure(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "one.gms"
            path.write_text("scalar x /1/; execute_unload 'out.gdx', x;", encoding="utf-8")
            report, table = path.with_suffix(".json"), path.with_suffix(".md")
            args = ["--solver", "simplex", str(path), "--json-out", str(report), "--markdown-out", str(table)]
            self.assertEqual(profile_run.main(args), 0)
            row = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(row["name"], "one.gms")
            self.assertGreater(row["calls"]["gdx_io"], 0)
            self.assertTrue((path.parent / "out.gdx").is_file())
            self.assertIn(f"{row['wall_seconds']:.6f}", table.read_text(encoding="utf-8"))
            self.assertEqual(row["seconds"]["reporting"], 0)
            report.unlink()
            table.unlink()
            path.write_text("abort 'expected';", encoding="utf-8")
            with patch("sys.stderr"):
                self.assertNotEqual(profile_run.main(args), 0)
            self.assertNotEqual(json.loads(report.read_text(encoding="utf-8"))["exit_code"], 0)

    def test_parallel_profiling_rejects_incomplete_phase_counts(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as error:
            profile_run.main(["--manage", "proj", "--jobs", "2"])
        self.assertEqual(error.exception.code, 2)

    def test_failed_manage_step_is_timed(self):
        profile = profile_run.Profile()
        with patch.object(profile_run.runner, "_execute_step", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                profile.measure("manage", lambda: profile_run.runner._execute_step(step_name="baseline"))
        step, = profile.steps
        self.assertEqual(step["name"], "baseline")
        self.assertAlmostEqual(sum(step["seconds"].values()), step["wall_seconds"])

    def test_builtin(self):
        report = profile_run.builtin()
        self.assertEqual(len(report["steps"]), 7)
        self.assertAlmostEqual(sum(report["seconds"].values()), report["wall_seconds"])
        self.assertTrue(all(row["solvers"] for row in report["steps"]))

    def test_manage_steps_are_separate_and_consent_is_explicit(self):
        def command(args):
            self.assertEqual(args, ["manage", "run", "proj", "-j", "1", "--to", "2050"])
            for name in ("data", "baseline"):
                profile_run.runner._execute_step(step_name=name)
            return 0

        def execute(**kwargs):
            run_gams("variable z; equation e; e.. z =e= 1; model m /all/; solve m using lp minimizing z;",
                     solver="simplex")

        with TemporaryDirectory() as folder, patch.object(profile_run.cli, "main", command), \
                patch.object(profile_run.runner, "_execute_step", execute):
            report = Path(folder) / "profile.json"
            profile_run.main(["--manage", "proj", "--to", "2050", "--json-out", str(report),
                              "--markdown-out", str(report.with_suffix(".md"))])
            row = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual([step["name"] for step in row["steps"]], ["data", "baseline"])
            self.assertEqual(row["solvers"], {"simplex": 2})
            for step in row["steps"]:
                self.assertEqual(step["solvers"], {"simplex": 1})
                self.assertAlmostEqual(sum(step["seconds"].values()), step["wall_seconds"])

    @unittest.skipUnless(IPOPTSolver().is_available(), "IPOPT not installed")
    def test_ipopt_minimum_is_separate_from_solve(self):
        row = profile_run.benchmark("quadratic", """
            variables z, x; equation e; e.. z =e= sqr(x-2);
            model m /all/; solve m using nlp minimizing z;
        """, "ipopt")
        self.assertEqual(row["calls"]["confirm_minimum"], 1)
        self.assertGreater(row["calls"]["compile_tape"], 0)
        self.assertAlmostEqual(sum(row["seconds"].values()), row["wall_seconds"])
