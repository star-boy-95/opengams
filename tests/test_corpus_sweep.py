"""Zero-dependency unit tests for scripts/corpus_sweep.py."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import math
import subprocess
import sys
import tempfile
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
        with mock.patch("opengams.solvers.registry.DEFAULT_REGISTRY.list_solvers", return_value=fake_list):
            info, skipped = cs.discover_solvers(["simplex", "highs", "bonmin", "scip", "clarabel", "not_a_solver"])
        self.assertEqual([s["name"] for s in info], ["simplex", "highs", "scip", "clarabel", "bonmin"])
        self.assertEqual(skipped, ["highs", "bonmin", "scip", "clarabel", "not_a_solver"])
        selected = [s["name"] for s in info if s["selected"]]
        self.assertEqual(selected, ["simplex"])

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
