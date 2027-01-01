"""Zero-dependency unit tests for scripts/corpus_sweep.py."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "corpus_sweep.py"


def _load_corpus_sweep():
    spec = importlib.util.spec_from_file_location("corpus_sweep_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cs = _load_corpus_sweep()


class TestBuiltinSolverComparison(unittest.TestCase):
    """End-to-end checks for --compare-solvers --builtin on the 7 built-in models."""

    def test_builtin_comparison_end_to_end_cli_json_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "out" / "builtin.json"
            md_path = Path(tmp) / "out" / "builtin.md"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--json-out",
                    str(json_path),
                    "--markdown-out",
                    str(md_path),
                ])

            self.assertEqual(rc, 0)
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())

            raw_json = json_path.read_text(encoding="utf-8")
            # Ensure strictly valid JSON with no NaN/Infinity tokens
            data = json.loads(raw_json, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual(data["mode"], "compare_solvers")
            self.assertEqual(data["scope"], "builtin")
            self.assertEqual(len(data["models"]), 7)

            model_names = [m["id"] for m in data["models"]]
            self.assertEqual(
                set(model_names),
                {"trnsport", "diet", "production", "knapsack", "facility", "portfolio", "cobb_douglas"},
            )

            expected_objectives = {
                "trnsport": 153.675,
                "diet": 9.25,
                "production": 14800.0,
                "knapsack": 43.0,
                "facility": 1445.0,
                "portfolio": 0.0152718,
                "cobb_douglas": 3.43689,
            }
            for model in data["models"]:
                self.assertTrue(model["compatible_solvers"], f"No solver ran for {model['id']}")
                self.assertIn(model["agreement"]["status"], ("agree", "single"))
                for sname, res in model["results"].items():
                    self.assertTrue(res["passed"], f"{model['id']} failed on {sname}: {res}")
                    self.assertIn(res["model_status"], ("OPTIMAL", "LOCALLY_OPTIMAL"))
                    self.assertEqual(res["solve_status"], "NORMAL_COMPLETION")
                    self.assertTrue(res["feasible"])
                    self.assertIsNotNone(res["objective"])
                    self.assertAlmostEqual(res["objective"], expected_objectives[model["id"]], delta=1e-3)
                    self.assertIsNotNone(res["max_violation"])
                    self.assertLessEqual(res["max_violation"], 1e-5)
                    self.assertGreaterEqual(res["seconds"], 0.0)

            summary = data["summary"]
            self.assertEqual(summary["total_models"], 7)
            self.assertGreaterEqual(summary["total_runs"], 7)
            self.assertEqual(summary["total_passed"], summary["total_runs"])
            self.assertEqual(summary["objective_mismatches"], 0)

            md_text = md_path.read_text(encoding="utf-8")
            self.assertEqual(md_text, buf.getvalue())
            self.assertIn("# OpenGAMS Solver Comparison Report", md_text)
            self.assertIn("## Solver Summary", md_text)
            self.assertIn("## Model-by-Solver Comparison", md_text)
            for name in expected_objectives:
                self.assertIn(f"`{name}`", md_text)
            self.assertIn("NORMAL_COMPLETION", md_text)
            self.assertIn("Max Violation", md_text)

    def test_builtin_only_filter(self) -> None:
        data = cs.run_builtin_comparison(only="trnsport")
        self.assertEqual([m["id"] for m in data["models"]], ["trnsport"])
        self.assertEqual(data["summary"]["total_models"], 1)

    def test_subprocess_cli_entrypoint(self) -> None:
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH), "--compare-solvers", "--builtin", "--only", "diet"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("`diet`", done.stdout)
        self.assertIn("9.25", done.stdout)


class TestUnavailableSolversAndCleanRoom(unittest.TestCase):
    """Verify unavailable optional solvers are skipped cleanly and repo clean-room guard works."""

    def test_skips_unavailable_and_unknown_solvers_without_crashing(self) -> None:
        fake_list = [
            {"name": "simplex", "description": "LP", "available": True, "builtin": True, "supported_types": ["LP", "RMIP"]},
            {"name": "highs", "description": "HiGHS", "available": False, "builtin": False, "supported_types": ["LP", "MIP"]},
            {"name": "bonmin", "description": "Bonmin", "available": False, "builtin": False, "supported_types": ["MINLP"]},
            {"name": "scip", "description": "SCIP", "available": False, "builtin": False, "supported_types": ["LP", "MIP", "MINLP"]},
            {"name": "clarabel", "description": "Clarabel", "available": False, "builtin": False, "supported_types": ["LP", "QCP"]},
        ]
        with (
            mock.patch.dict(os.environ, {"OPENGAMS_BACKEND": "python"}),
            mock.patch("opengams.solvers.registry.DEFAULT_REGISTRY.list_solvers", return_value=fake_list),
        ):
            info, skipped = cs.discover_solvers(["simplex", "highs", "bonmin", "scip", "clarabel", "not_a_solver"])
        self.assertEqual([s["name"] for s in info], ["simplex", "highs", "scip", "clarabel", "bonmin"])
        self.assertEqual(skipped, ["highs", "bonmin", "scip", "clarabel", "not_a_solver"])
        selected = [s["name"] for s in info if s["selected"]]
        self.assertEqual(selected, ["simplex"])

    def test_backend_flag_and_engine_rss_reporting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "py.json"
            md_path = Path(tmp) / "py.md"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cs.main([
                    "--backend",
                    "python",
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "trnsport",
                    "--solvers",
                    "simplex",
                    "--json-out",
                    str(json_path),
                    "--markdown-out",
                    str(md_path),
                ])
            self.assertEqual(rc, 0)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data["backend"], "python")
            self.assertIn("Python", data["engine"])
            self.assertIn("Peak RSS (MiB)", md_path.read_text(encoding="utf-8"))
            self.assertIn("- **Engine:**", md_path.read_text(encoding="utf-8"))
            if os.name == "posix":
                rss = data["models"][0]["results"]["simplex"]["peak_rss_mb"]
                self.assertIsNotNone(rss)
                self.assertGreater(rss, 0.0)

    def test_report_includes_engine_time_and_rss_summary(self) -> None:
        rendered = cs.report(
            [{"repo": "r/a", "file": "r/a/m1.gms", "stage": "ok", "errors": [], "seconds": 1.25, "peak_rss_mb": 42.5}],
            skipped=0,
        )
        self.assertIn("Engine:", rendered)
        self.assertIn("Total program time: 1.2 s", rendered)
        self.assertIn("Max peak RSS: 42.5 MiB", rendered)

    def test_cli_skips_unavailable_requested_solvers_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "out.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "trnsport",
                    "--solvers",
                    "simplex,totally_missing_solver",
                    "--json-out",
                    str(json_path),
                ])
            self.assertEqual(rc, 0)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertIn("totally_missing_solver", data["skipped_solvers"])
            self.assertEqual(data["selected_solvers"], ["simplex"])
            self.assertEqual(data["summary"]["total_passed"], 1)
            self.assertIn("Requested but skipped (unavailable)", buf.getvalue())

    def test_clean_room_rejects_cache_inside_repo(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cs.main(["--cache-dir", str(REPO_ROOT / "corpus_cache_bad")])
        self.assertNotEqual(cm.exception.code, 0)
        self.assertIn("outside this repository", err.getvalue())

    def test_clean_room_rejects_case_variant_repo_path(self) -> None:
        for variant in (
            Path(str(REPO_ROOT).swapcase()) / "corpus_cache_bad",
            Path(str(REPO_ROOT).upper()) / "corpus_cache_bad",
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    cs.main(["--cache-dir", str(variant)])
            self.assertNotEqual(cm.exception.code, 0)
            self.assertIn("outside this repository", err.getvalue())

        sibling_outside = REPO_ROOT.parent / f"{REPO_ROOT.name}_outside_cache"
        self.assertFalse(cs._is_path_inside_repo(sibling_outside, REPO_ROOT))

    def test_clean_room_requires_cache_for_external_corpus(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cs.main(["--compare-solvers"])
        self.assertNotEqual(cm.exception.code, 0)


class TestAgreementAndBaselineRegression(unittest.TestCase):
    """Exercise cross-solver agreement, baseline diffing, and regression threshold enforcement."""

    @staticmethod
    def _sample_report() -> dict:
        return {
            "schema_version": 1,
            "mode": "compare_solvers",
            "scope": "builtin",
            "opengams_version": "0.3.0",
            "python_version": "3.13.0",
            "git_sha": "abc1234",
            "timestamp_utc": "2026-12-25T00:00:00Z",
            "limit_seconds": 5.0,
            "obj_tol": 1e-4,
            "solvers": [],
            "available_solvers": ["simplex", "highs"],
            "selected_solvers": ["simplex", "highs"],
            "unavailable_solvers": [],
            "skipped_solvers": [],
            "models": [
                {
                    "id": "trnsport",
                    "name": "trnsport",
                    "problem_types": ["LP"],
                    "compatible_solvers": ["simplex", "highs"],
                    "results": {
                        "simplex": {
                            "solver": "simplex",
                            "passed": True,
                            "model_status": "OPTIMAL",
                            "solve_status": "NORMAL_COMPLETION",
                            "objective": 153.675,
                            "max_violation": 1e-14,
                            "feasible": True,
                            "seconds": 1.0,
                        },
                        "highs": {
                            "solver": "highs",
                            "passed": True,
                            "model_status": "OPTIMAL",
                            "solve_status": "NORMAL_COMPLETION",
                            "objective": 153.675,
                            "max_violation": 0.0,
                            "feasible": True,
                            "seconds": 0.5,
                        },
                    },
                    "agreement": {
                        "status": "agree",
                        "solvers_compared": ["simplex", "highs"],
                        "min_objective": 153.675,
                        "max_objective": 153.675,
                        "max_diff": 0.0,
                        "rel_diff": 0.0,
                        "tolerance": 1e-4,
                    },
                },
                {
                    "id": "diet",
                    "name": "diet",
                    "problem_types": ["LP"],
                    "compatible_solvers": ["simplex", "highs"],
                    "results": {
                        "simplex": {
                            "solver": "simplex",
                            "passed": True,
                            "model_status": "OPTIMAL",
                            "solve_status": "NORMAL_COMPLETION",
                            "objective": 9.25,
                            "max_violation": 0.0,
                            "feasible": True,
                            "seconds": 0.5,
                        },
                        "highs": {
                            "solver": "highs",
                            "passed": True,
                            "model_status": "OPTIMAL",
                            "solve_status": "NORMAL_COMPLETION",
                            "objective": 9.25,
                            "max_violation": 0.0,
                            "feasible": True,
                            "seconds": 0.25,
                        },
                    },
                    "agreement": {
                        "status": "agree",
                        "solvers_compared": ["simplex", "highs"],
                        "min_objective": 9.25,
                        "max_objective": 9.25,
                        "max_diff": 0.0,
                        "rel_diff": 0.0,
                        "tolerance": 1e-4,
                    },
                },
            ],
            "summary": {
                "total_models": 2,
                "total_runs": 4,
                "total_passed": 4,
                "overall_pass_rate": 1.0,
                "total_seconds": 2.25,
                "objective_mismatches": 0,
                "by_solver": {},
            },
        }

    def test_objective_agreement_cases(self) -> None:
        agree = cs.compute_objective_agreement(
            {"simplex": {"passed": True, "objective": 100.0}, "highs": {"passed": True, "objective": 100.0001}},
            obj_tol=1e-4,
        )
        self.assertEqual(agree["status"], "agree")
        self.assertAlmostEqual(agree["max_diff"], 1e-4, places=10)

        mismatch = cs.compute_objective_agreement(
            {"simplex": {"passed": True, "objective": 100.0}, "highs": {"passed": True, "objective": 101.0}},
            obj_tol=1e-4,
        )
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertAlmostEqual(mismatch["max_diff"], 1.0)

        single = cs.compute_objective_agreement(
            {"simplex": {"passed": True, "objective": 10.0}, "highs": {"passed": False, "objective": 99.0}},
        )
        self.assertEqual(single["status"], "single")

        none_res = cs.compute_objective_agreement({"simplex": {"passed": False, "objective": None}})
        self.assertEqual(none_res["status"], "none")

    def test_baseline_passes_when_within_thresholds(self) -> None:
        base = self._sample_report()
        curr = copy.deepcopy(base)
        curr["models"][0]["results"]["simplex"]["seconds"] = 1.5  # 1.5x <= 2.0x
        diff = cs.compare_with_baseline(curr, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertTrue(diff["passed"])
        self.assertEqual(diff["regressions"], [])

    def test_baseline_detects_pass_rate_regression(self) -> None:
        base = self._sample_report()
        curr = copy.deepcopy(base)
        curr["models"][0]["results"]["simplex"]["passed"] = False
        curr["models"][0]["results"]["simplex"]["model_status"] = "ERROR_UNKNOWN"

        diff_strict = cs.compare_with_baseline(curr, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertFalse(diff_strict["passed"])
        kinds = {r["kind"] for r in diff_strict["regressions"]}
        self.assertIn("pass_drop", kinds)
        self.assertIn("status_regression", kinds)

        # Explicitly allowing a drop of 1 tolerates a single PASS -> FAIL drop
        diff_tol = cs.compare_with_baseline(curr, base, max_pass_drop=1, max_slowdown_factor=2.0)
        self.assertTrue(diff_tol["passed"])
        self.assertEqual(len(diff_tol["warnings"]), 1)

    def test_baseline_detects_status_downgrade(self) -> None:
        base = self._sample_report()
        curr = copy.deepcopy(base)
        curr["models"][0]["results"]["highs"]["model_status"] = "INTEGER_SOLUTION"
        diff = cs.compare_with_baseline(curr, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertFalse(diff["passed"])
        self.assertTrue(any(r["kind"] == "status_regression" for r in diff["regressions"]))

    def test_baseline_detects_slowdown_regression(self) -> None:
        base = self._sample_report()
        curr = copy.deepcopy(base)
        curr["models"][0]["results"]["simplex"]["seconds"] = 2.6  # 2.6x > 2.0x
        diff = cs.compare_with_baseline(curr, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertFalse(diff["passed"])
        kinds = {r["kind"] for r in diff["regressions"]}
        self.assertIn("slowdown", kinds)

    def test_baseline_detects_objective_drift_and_mismatch(self) -> None:
        base = self._sample_report()
        curr = copy.deepcopy(base)
        curr["models"][0]["results"]["highs"]["objective"] = 160.0
        curr["models"][0]["agreement"] = cs.compute_objective_agreement(curr["models"][0]["results"])
        diff = cs.compare_with_baseline(curr, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertFalse(diff["passed"])
        kinds = {r["kind"] for r in diff["regressions"]}
        self.assertIn("objective_mismatch", kinds)
        self.assertIn("objective_drift", kinds)

    def test_cli_compare_baseline_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = Path(tmp) / "baseline.json"
            out_pass = Path(tmp) / "pass.json"
            out_fail = Path(tmp) / "fail.json"
            md_fail = Path(tmp) / "fail.md"

            # Generate genuine baseline on built-in models
            with contextlib.redirect_stdout(io.StringIO()):
                rc_gen = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--json-out",
                    str(baseline_path),
                ])
            self.assertEqual(rc_gen, 0)

            # Matching run against itself passes (exit 0)
            with contextlib.redirect_stdout(io.StringIO()):
                rc_ok = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--compare-baseline",
                    str(baseline_path),
                    "--max-pass-drop",
                    "0",
                    "--max-slowdown-factor",
                    "5.0",
                    "--json-out",
                    str(out_pass),
                ])
            self.assertEqual(rc_ok, 0)
            pass_data = json.loads(out_pass.read_text(encoding="utf-8"))
            self.assertTrue(pass_data["baseline_comparison"]["passed"])

            # Mutate baseline so trnsport objective differs and triggers exit 1
            mutated = json.loads(baseline_path.read_text(encoding="utf-8"))
            for m in mutated["models"]:
                if m["id"] == "trnsport":
                    m["results"]["simplex"]["objective"] = 999.0
            mutated_path = Path(tmp) / "mutated_baseline.json"
            mutated_path.write_text(json.dumps(mutated), encoding="utf-8")

            err_buf = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                rc_fail = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--compare-baseline",
                    str(mutated_path),
                    "--max-pass-drop",
                    "0",
                    "--json-out",
                    str(out_fail),
                    "--markdown-out",
                    str(md_fail),
                ])
            self.assertEqual(rc_fail, 1)
            self.assertIn("REGRESSION:", err_buf.getvalue())
            self.assertTrue(out_fail.is_file())
            self.assertIn("FAIL", md_fail.read_text(encoding="utf-8"))

    def test_standard_sweep_baseline_diff(self) -> None:
        base = [
            {"repo": "r/a", "file": "r/a/m1.gms", "stage": "ok", "errors": [], "seconds": 1.0},
            {"repo": "r/a", "file": "r/a/m2.gms", "stage": "ok", "errors": [], "seconds": 0.5},
        ]
        curr_bad = [
            {"repo": "r/a", "file": "r/a/m1.gms", "stage": "run", "errors": ["err"], "seconds": 0.2},
            {"repo": "r/a", "file": "r/a/m2.gms", "stage": "ok", "errors": [], "seconds": 1.5},
        ]
        diff = cs.compare_with_baseline(curr_bad, base, max_pass_drop=0, max_slowdown_factor=2.0)
        self.assertFalse(diff["passed"])
        kinds = {r["kind"] for r in diff["regressions"]}
        self.assertIn("stage_regression", kinds)
        self.assertIn("pass_drop", kinds)
        self.assertIn("slowdown", kinds)

    def test_vanished_and_syntax_broken_programs_fail_baseline(self) -> None:
        base = self._sample_report()

        # Case 1: Program vanishes completely from current models list
        curr_vanished = copy.deepcopy(base)
        curr_vanished["models"] = [m for m in curr_vanished["models"] if m["id"] != "trnsport"]
        diff_vanished = cs.compare_with_baseline(curr_vanished, base, max_pass_drop=0)
        self.assertFalse(diff_vanished["passed"])
        self.assertEqual(diff_vanished["vanished_passing"], 2)
        self.assertEqual(diff_vanished["total_pass_delta"], -2)
        kinds_v = {r["kind"] for r in diff_vanished["regressions"]}
        self.assertIn("missing_result", kinds_v)
        self.assertIn("pass_drop", kinds_v)
        self.assertIn("total_pass_drop", kinds_v)

        # Case 2: Program stops parsing (probe_error set, results dict becomes empty)
        curr_broken = copy.deepcopy(base)
        for m in curr_broken["models"]:
            if m["id"] == "trnsport":
                m["probe_error"] = "Parse error at line 1"
                m["results"] = {}
                m["agreement"] = cs.compute_objective_agreement({})
        diff_broken = cs.compare_with_baseline(curr_broken, base, max_pass_drop=0)
        self.assertFalse(diff_broken["passed"])
        self.assertEqual(diff_broken["vanished_passing"], 2)
        self.assertEqual(diff_broken["total_pass_delta"], -2)
        self.assertTrue(
            any("Parse error at line 1" in r["message"] for r in diff_broken["regressions"])
        )

        # Case 3: Deliberate --only / --solvers narrowing scopes baseline cleanly,
        # but still fails if the narrowed program itself vanishes
        diff_narrow_ok = cs.compare_with_baseline(
            curr_vanished, base, max_pass_drop=0, only="diet", requested_solvers=["simplex"]
        )
        self.assertTrue(diff_narrow_ok["passed"])
        self.assertEqual(diff_narrow_ok["compared_pairs"], 1)

        diff_narrow_vanished = cs.compare_with_baseline(
            curr_vanished, base, max_pass_drop=0, only="trnsport"
        )
        self.assertFalse(diff_narrow_vanished["passed"])
        self.assertEqual(diff_narrow_vanished["vanished_passing"], 2)

        # Case 4: Standard sweep vanished ok program fails baseline
        sweep_base = [
            {"repo": "r/a", "file": "r/a/m1.gms", "stage": "ok", "errors": [], "seconds": 1.0},
            {"repo": "r/a", "file": "r/a/m2.gms", "stage": "ok", "errors": [], "seconds": 1.0},
        ]
        sweep_curr = [
            {"repo": "r/a", "file": "r/a/m2.gms", "stage": "ok", "errors": [], "seconds": 1.0},
        ]
        diff_sweep = cs.compare_with_baseline(sweep_curr, sweep_base, max_pass_drop=0)
        self.assertFalse(diff_sweep["passed"])
        self.assertEqual(diff_sweep["vanished_ok"], 1)
        self.assertEqual(diff_sweep["pass_delta"], -1)
        self.assertIn("missing_result", {r["kind"] for r in diff_sweep["regressions"]})

    def test_empty_overlap_fails_compare_baseline_cli_and_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = Path(tmp) / "baseline.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc_gen = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "trnsport",
                    "--solvers",
                    "simplex",
                    "--json-out",
                    str(baseline_path),
                ])
            self.assertEqual(rc_gen, 0)

            # Empty overlap via --only zzz
            out_zzz = Path(tmp) / "zzz.json"
            err_zzz = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_zzz):
                rc_zzz = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "zzz",
                    "--compare-baseline",
                    str(baseline_path),
                    "--json-out",
                    str(out_zzz),
                ])
            self.assertEqual(rc_zzz, 1)
            self.assertIn("No overlapping benchmark entries compared against baseline", err_zzz.getvalue())
            zzz_data = json.loads(out_zzz.read_text(encoding="utf-8"))
            self.assertFalse(zzz_data["baseline_comparison"]["passed"])

            # Empty overlap via unavailable/nonexistent --solvers
            out_sol = Path(tmp) / "sol.json"
            err_sol = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_sol):
                rc_sol = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--solvers",
                    "nonexistent_solver",
                    "--compare-baseline",
                    str(baseline_path),
                    "--json-out",
                    str(out_sol),
                ])
            self.assertEqual(rc_sol, 1)
            self.assertIn("No overlapping benchmark entries compared against baseline", err_sol.getvalue())
            sol_data = json.loads(out_sol.read_text(encoding="utf-8"))
            self.assertFalse(sol_data["baseline_comparison"]["passed"])

            # Valid narrowing to existing subset passes cleanly
            with contextlib.redirect_stdout(io.StringIO()):
                rc_narrow = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "trnsport",
                    "--solvers",
                    "simplex",
                    "--compare-baseline",
                    str(baseline_path),
                    "--max-slowdown-factor",
                    "10.0",
                ])
            self.assertEqual(rc_narrow, 0)

        # Standard sweep empty overlap also fails cleanly
        sweep_base = [{"repo": "r/a", "file": "r/a/m1.gms", "stage": "ok", "errors": [], "seconds": 1.0}]
        sweep_curr: list[dict] = []
        diff_empty = cs.compare_with_baseline(sweep_curr, sweep_base, only="zzz")
        self.assertFalse(diff_empty["passed"])
        self.assertTrue(
            any("No overlapping benchmark entries compared against baseline" in r["message"]
                for r in diff_empty["regressions"])
        )

    def test_preexisting_baseline_mismatch_self_comparison_passes_while_new_mismatch_fails(self) -> None:
        base_mismatch = self._sample_report()
        base_mismatch["models"][0]["results"]["highs"]["objective"] = 160.0
        base_mismatch["models"][0]["agreement"] = cs.compute_objective_agreement(
            base_mismatch["models"][0]["results"]
        )
        self.assertEqual(base_mismatch["models"][0]["agreement"]["status"], "mismatch")

        # Comparing a report containing a pre-existing mismatch against itself MUST pass
        self_diff = cs.compare_with_baseline(copy.deepcopy(base_mismatch), base_mismatch, max_pass_drop=0)
        self.assertTrue(self_diff["passed"], self_diff["regressions"])
        self.assertEqual(self_diff["regressions"], [])

        # A NEW mismatch (agreed in baseline, disagrees in current) MUST fail
        base_clean = self._sample_report()
        curr_new_mismatch = copy.deepcopy(base_clean)
        curr_new_mismatch["models"][0]["results"]["highs"]["objective"] = 160.0
        curr_new_mismatch["models"][0]["agreement"] = cs.compute_objective_agreement(
            curr_new_mismatch["models"][0]["results"]
        )
        new_diff = cs.compare_with_baseline(curr_new_mismatch, base_clean, max_pass_drop=0)
        self.assertFalse(new_diff["passed"])
        self.assertIn("objective_mismatch", {r["kind"] for r in new_diff["regressions"]})

    def test_standard_sweep_max_pass_drop_and_min_baseline_seconds(self) -> None:
        base = [
            {"repo": "r/a", "file": "r/a/m1.gms", "stage": "ok", "errors": [], "seconds": 1.0},
            {"repo": "r/a", "file": "r/a/m2.gms", "stage": "ok", "errors": [], "seconds": 1.0},
            {"repo": "r/a", "file": "r/a/m3.gms", "stage": "ok", "errors": [], "seconds": 1.0},
        ]

        # 1 drop: allowed when max_pass_drop=1, rejected when max_pass_drop=0
        curr_one_drop = copy.deepcopy(base)
        curr_one_drop[0]["stage"] = "run"
        curr_one_drop[0]["errors"] = ["err"]

        diff_drop0 = cs.compare_with_baseline(curr_one_drop, base, max_pass_drop=0)
        self.assertFalse(diff_drop0["passed"])

        diff_drop1_ok = cs.compare_with_baseline(curr_one_drop, base, max_pass_drop=1)
        self.assertTrue(diff_drop1_ok["passed"], diff_drop1_ok["regressions"])
        self.assertEqual(len(diff_drop1_ok["warnings"]), 1)

        # 2 drops: rejected when max_pass_drop=1
        curr_two_drops = copy.deepcopy(curr_one_drop)
        curr_two_drops[1]["stage"] = "run"
        curr_two_drops[1]["errors"] = ["err"]
        diff_drop1_fail = cs.compare_with_baseline(curr_two_drops, base, max_pass_drop=1)
        self.assertFalse(diff_drop1_fail["passed"])
        kinds = {r["kind"] for r in diff_drop1_fail["regressions"]}
        self.assertIn("pass_drop", kinds)
        self.assertIn("stage_regression", kinds)

        # Sub-threshold timing noise (0.1s -> 0.3s across multiple programs) must NOT fail
        # when min_baseline_seconds=0.5 (even though sum of 0.1s * 6 = 0.6s >= 0.5s)
        fast_base = [
            {"repo": "r/a", "file": f"r/a/fast{i}.gms", "stage": "ok", "errors": [], "seconds": 0.1}
            for i in range(6)
        ]
        fast_curr = [
            {"repo": "r/a", "file": f"r/a/fast{i}.gms", "stage": "ok", "errors": [], "seconds": 0.3}
            for i in range(6)
        ]
        diff_noise = cs.compare_with_baseline(
            fast_curr, fast_base, max_pass_drop=0, max_slowdown_factor=2.0, min_baseline_seconds=0.5
        )
        self.assertTrue(diff_noise["passed"], diff_noise["regressions"])

        # sweep() preserves unrounded timing precision (not coarsened to 0.1s)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            gms = folder / "tiny.gms"
            gms.write_text("Scalar x /1/;\n", encoding="utf-8")
            with mock.patch.object(cs, "run_file", return_value={"stage": "ok", "errors": []}), \
                 mock.patch.object(cs.time, "monotonic", side_effect=[100.0, 100.012345]):
                res = cs.sweep("r/a", folder, [gms], limit=5.0)
            self.assertAlmostEqual(res[0]["seconds"], 0.012345, places=6)


class TestIsolationAndTimeoutEnforcement(unittest.TestCase):
    """Regression tests for per-solver directory isolation, --builtin timeout, and process-group kill."""

    def test_per_solver_working_directory_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Companion include file must be available in every isolated run
            (folder / "base_cost.inc").write_text("Scalar base_cost /10/;\n", encoding="utf-8")
            gms = folder / "polluter.gms"
            gms.write_text(
                "$include base_cost.inc\n"
                "Scalar cost;\n"
                "cost = base_cost;\n"
                "$if exist polluted.inc cost = 999;\n"
                "Variables z, x;\n"
                "Positive Variable x;\n"
                "Equations obj, c1;\n"
                "obj.. z =e= cost * x;\n"
                "c1.. x =g= 1;\n"
                "Model m /all/;\n"
                "Solve m using LP minimizing z;\n"
                "File f /polluted.inc/;\n"
                'put f "polluted" /;\n'
                "putclose f;\n",
                encoding="utf-8",
            )

            # Run twice (using two available LP solvers if installed, or simplex twice)
            solvers_info, _ = cs.discover_solvers()
            lp_solvers = [s["name"] for s in solvers_info if s["available"] and "LP" in s["supported_types"]]
            self.assertTrue(lp_solvers)

            r1 = cs._run_file_with_solver(gms, lp_solvers[0], limit=10.0, workspace_root=folder)
            second_solver = lp_solvers[1] if len(lp_solvers) > 1 else lp_solvers[0]
            r2 = cs._run_file_with_solver(gms, second_solver, limit=10.0, workspace_root=folder)

            self.assertTrue(r1["passed"], r1)
            self.assertTrue(r2["passed"], r2)
            self.assertAlmostEqual(r1["objective"], 10.0, places=5)
            self.assertAlmostEqual(r2["objective"], 10.0, places=5)
            # Original folder must remain untouched by put output
            self.assertFalse((folder / "polluted.inc").exists())

    def test_builtin_enforces_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "timeout.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cs.main([
                    "--compare-solvers",
                    "--builtin",
                    "--only",
                    "trnsport",
                    "--solvers",
                    "simplex",
                    "--timeout",
                    "0.000001",
                    "--json-out",
                    str(json_path),
                ])
            self.assertEqual(rc, 0)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            res = data["models"][0]["results"]["simplex"]
            self.assertFalse(res["passed"])
            self.assertEqual(res["solve_status"], "RESOURCE_INTERRUPT")
            self.assertEqual(res["error"], "time limit of the sweep")

    @unittest.skipUnless(os.name == "posix", "POSIX process group test")
    def test_timeout_kills_child_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            survived_file = Path(tmp) / "grandchild.survived"
            # Worker spawns a grandchild process in the same session/process group that sleeps
            # past the worker timeout and then writes a marker file if it survived. Using a marker
            # file avoids false failures in containers whose PID 1 does not reap killed zombies.
            grandchild_code = (
                "import pathlib, time\n"
                "time.sleep(1.0)\n"
                f"pathlib.Path({str(survived_file)!r}).write_text('survived', encoding='utf-8')\n"
            )
            script = (
                "import pathlib, subprocess, sys, time\n"
                f"child = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
                "time.sleep(30)\n"
            )
            timed_out, _rc, _out, _err = cs._run_worker_subprocess(
                [sys.executable, "-c", script],
                cwd=Path(tmp),
                limit=0.4,
            )
            self.assertTrue(timed_out)
            self.assertTrue(pid_file.is_file(), "Worker did not spawn grandchild before timeout")
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # Wait past the grandchild's sleep duration to confirm it was terminated (not merely zombie)
            time.sleep(1.1)
            self.assertFalse(
                survived_file.exists(),
                f"Grandchild process {grandchild_pid} survived worker timeout and wrote marker file!",
            )


class TestProbeAndResidualHelpers(unittest.TestCase):
    """Unit tests for problem-type AST probing and exact residual computation."""

    def test_probe_problem_types_extracts_multiple_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gms = Path(tmp) / "multi.gms"
            gms.write_text(
                "Variables z, x; Positive Variable x; Integer Variable y;\n"
                "Equations obj, c1;\n"
                "obj.. z =e= x + y;\n"
                "c1.. x + y =g= 1;\n"
                "Model m1 /all/;\n"
                "Solve m1 using LP minimizing z;\n"
                "Solve m1 using MIP minimizing z;\n",
                encoding="utf-8",
            )
            probe = cs.probe_problem_types(str(gms))
            self.assertEqual(probe["stage"], "parsed")
            self.assertEqual(probe["problem_types"], ["LP", "MIP"])
            self.assertIsNone(probe["error"])

    def test_extract_solve_types_traverses_if_then_body_and_mixed_dispatch(self) -> None:
        mixed_src = (
            "Variables z1, z2, x, y;\n"
            "Positive Variable x;\n"
            "y.lo = 0; y.up = 5;\n"
            "Equations e1, c1, e2, c2;\n"
            "e1.. z1 =e= x;\n"
            "c1.. x =g= 2;\n"
            "e2.. z2 =e= sqr(y - 1.5);\n"
            "c2.. y =g= 1;\n"
            "Model m_lp /e1, c1/;\n"
            "Model m_nlp /e2, c2/;\n"
            "Solve m_lp using LP minimizing z1;\n"
            "if(1,\n"
            "  Solve m_nlp using NLP minimizing z2;\n"
            ");\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            gms = Path(tmp) / "cond_mixed.gms"
            gms.write_text(mixed_src, encoding="utf-8")
            probe = cs.probe_problem_types(str(gms))
            self.assertEqual(probe["stage"], "parsed")
            self.assertEqual(probe["problem_types"], ["LP", "NLP"])

        # Forcing simplex on a mixed LP + conditional NLP must not force simplex onto the NLP
        res = cs.benchmark_source(mixed_src, solver_name="simplex")
        self.assertTrue(res["passed"], res)
        self.assertEqual(len(res["solves"]), 2)
        self.assertEqual(res["solves"][0]["problem_type"], "LP")
        self.assertEqual(res["solves"][0]["solver_used"].lower(), "simplex")
        self.assertEqual(res["solves"][1]["problem_type"], "NLP")

        # Mixed-type callback must route through backend-aware solve_problem (so Rust-bundled clarabel works)
        solvers_info, _ = cs.discover_solvers(["clarabel"])
        if any(s["name"] == "clarabel" and s["available"] for s in solvers_info):
            res_cl = cs.benchmark_source(mixed_src, solver_name="clarabel")
            self.assertTrue(res_cl["passed"], res_cl)
            self.assertEqual(res_cl["solves"][0]["solver_used"].lower(), "clarabel")
            self.assertEqual(res_cl["solves"][1]["problem_type"], "NLP")

    def test_mixed_type_callback_calls_solve_problem(self) -> None:
        mixed_src = (
            "Variables z1, z2, x, y;\n"
            "Positive Variable x; y.lo = 0; y.up = 5;\n"
            "Equations e1, c1, e2, c2;\n"
            "e1.. z1 =e= x; c1.. x =g= 2;\n"
            "e2.. z2 =e= sqr(y - 1.5); c2.. y =g= 1;\n"
            "Model m_lp /e1, c1/; Model m_nlp /e2, c2/;\n"
            "Solve m_lp using LP minimizing z1;\n"
            "Solve m_nlp using NLP minimizing z2;\n"
        )
        from opengams.solvers import registry as reg

        with mock.patch.object(reg, "solve_problem", wraps=reg.solve_problem) as spy:
            res = cs.benchmark_source(mixed_src, solver_name="simplex")
        self.assertTrue(res["passed"], res)
        self.assertEqual(spy.call_count, 2)
        self.assertEqual(spy.call_args_list[0].kwargs.get("solver_name"), "simplex")
        self.assertIsNone(spy.call_args_list[1].kwargs.get("solver_name"))

    def test_parse_proc_status_vmhwm_mb(self) -> None:
        sample = (
            "Name:\tpython3\n"
            "VmPeak:\t  210000 kB\n"
            "VmHWM:\t   53248 kB\n"
            "VmRSS:\t   49152 kB\n"
        )
        self.assertEqual(cs._parse_proc_status_vmhwm_mb(sample), 52.0)
        self.assertIsNone(cs._parse_proc_status_vmhwm_mb("Name:\tpython3\nVmRSS:\t 1024 kB\n"))
        self.assertIsNone(cs._parse_proc_status_vmhwm_mb("VmHWM:\t 0 kB\n"))

    def test_track_native_rss_restores_worker_stop(self) -> None:
        from opengams import _native_client

        orig_stop = _native_client.Worker.stop
        lp_src = (
            "Variables z, x; Positive Variable x;\n"
            "Equations obj, cap; obj.. z =e= x; cap.. x =g= 1;\n"
            "Model m /all/; Solve m using LP minimizing z;\n"
        )
        with mock.patch.object(cs.sys, "platform", "linux"):
            # Normal benchmark_source completion restores Worker.stop
            res_ok = cs.benchmark_source(lp_src, solver_name="simplex")
            self.assertTrue(res_ok["passed"], res_ok)
            self.assertIs(_native_client.Worker.stop, orig_stop)

            # Unavailable solver early return also restores Worker.stop
            res_unavail = cs.benchmark_source(lp_src, solver_name="nonexistent_solver_xyz")
            self.assertEqual(res_unavail["stage"], "unavailable")
            self.assertIs(_native_client.Worker.stop, orig_stop)

            # check() also restores Worker.stop
            with tempfile.TemporaryDirectory() as tmp:
                gms = Path(tmp) / "tiny.gms"
                gms.write_text(lp_src, encoding="utf-8")
                chk = cs.check(str(gms))
            self.assertEqual(chk["stage"], "ok", chk)
            self.assertIs(_native_client.Worker.stop, orig_stop)

    def test_compute_primal_max_violation_reports_violation(self) -> None:
        from opengams import run_gams
        from opengams.models import MODELS_DIR, get_library_model_source

        ctx = run_gams(get_library_model_source("trnsport"), base_dir=str(MODELS_DIR), filename="trnsport.gms")
        rec = ctx.solves[-1]
        ok_good, viol_good, _ = cs.compute_primal_max_violation(rec.problem, rec.result.primal)
        self.assertTrue(ok_good)
        self.assertIsNotNone(viol_good)
        self.assertLessEqual(viol_good, 1e-6)

        bad_primal = [0.0] * len(rec.result.primal)
        ok_bad, viol_bad, _ = cs.compute_primal_max_violation(rec.problem, bad_primal)
        self.assertFalse(ok_bad)
        self.assertIsNotNone(viol_bad)
        self.assertGreater(viol_bad, 1.0)
        self.assertTrue(math.isfinite(viol_bad))


if __name__ == "__main__":
    unittest.main()
