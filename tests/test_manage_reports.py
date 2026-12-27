"""Tests for MANAGE post-run checks, Excel/HTML/MD reports, and custom SAM template & validator.

Uses only a synthetic fictional country (SYN / Testland) — zero external country or GTAP data.
"""

from __future__ import annotations

import csv
import dataclasses
import importlib.util
import json
import math
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from opengams import run_gams
from opengams.errors import OpenGAMSError
from opengams.gdx.binary import write_gdx
from opengams.gdx.model import GdxSymbol
from opengams.ir import ModelStatus, SolveStatus
from opengams.manage.checks import CaveatItem, _check_reference, _evaluate_record, check_run_results, read_gdx_levels
from opengams.manage.custom_sam import create_sam_template, validate_sam_workbook
from opengams.manage.provenance import compute_max_residual, summarize_solve_record
from opengams.manage.reports import generate_reports
from opengams.manage.runner import _extract_sector_outputs, _step_has_failure

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None


def _make_synthetic_gdx(
    path: Path,
    *,
    years: tuple[str, ...] = ("2020", "2021", "2022", "2023", "2024"),
    sectors: tuple[str, ...] = ("agr", "ind", "srv"),
    er_factor: float = 1.0,
    gdpmp_factor: float = 1.0,
    rgdpmp_factor: float = 1.0,
    xp_factor: float = 1.0,
    xp_overrides: dict[tuple[str, str], float] | None = None,
    rgdpmp_overrides: dict[str, float] | None = None,
) -> Path:
    """Create a real binary GDX file for synthetic country SYN (Testland)."""
    base_rgdp = {y: 1000.0 * (1.035 ** i) for i, y in enumerate(years)}
    base_er = {y: 1.0 for y in years}
    base_sec = {"agr": 220.0, "ind": 340.0, "srv": 440.0, "ene": 120.0}

    rgdp_rec: dict[tuple[str, ...], tuple[float, float, float, float, float]] = {}
    ngdp_rec: dict[tuple[str, ...], tuple[float, float, float, float, float]] = {}
    er_rec: dict[tuple[str, ...], tuple[float, float, float, float, float]] = {}
    xp_rec: dict[tuple[str, ...], tuple[float, float, float, float, float]] = {}

    for i, y in enumerate(years):
        r_val = (rgdpmp_overrides or {}).get(y, base_rgdp[y] * rgdpmp_factor)
        # Mild baseline inflation of 2% per year in nominal GDP
        n_val = base_rgdp[y] * (1.02 ** i) * gdpmp_factor
        e_val = base_er[y] * er_factor
        rgdp_rec[(y,)] = (r_val, 0.0, 0.0, math.inf, 1.0)
        ngdp_rec[(y,)] = (n_val, 0.0, 0.0, math.inf, 1.0)
        er_rec[(y,)] = (e_val, 0.0, -math.inf, math.inf, 1.0)
        for sec in sectors:
            base_val = base_sec.get(sec, 100.0) * (1.03 ** i)
            val = (xp_overrides or {}).get((sec, y), base_val * xp_factor)
            xp_rec[(sec, y)] = (val, 0.0, 0.0, math.inf, 1.0)

    symbols = [
        GdxSymbol("t", "set", 1, records={(y,): "" for y in years}),
        GdxSymbol("a", "set", 1, records={(s,): "" for s in sectors}),
        GdxSymbol("rgdpmp", "var", 1, domain=["t"], subtype="free", records=rgdp_rec),
        GdxSymbol("gdpmp", "var", 1, domain=["t"], subtype="free", records=ngdp_rec),
        GdxSymbol("er", "var", 1, domain=["t"], subtype="free", records=er_rec),
        GdxSymbol("xp", "var", 2, domain=["a", "t"], subtype="positive", records=xp_rec),
    ]
    write_gdx(path, symbols)
    return path


def _make_clean_solves(years: tuple[str, ...] = ("2020", "2021", "2022", "2023", "2024")) -> list[dict]:
    return [
        {
            "step": "baseline",
            "model_name": f"cge_{y}",
            "year": y,
            "model_status": ModelStatus.SOLVED.value,
            "solve_status": SolveStatus.NORMAL_COMPLETION.value,
            "primal_violations": 0,
            "has_feasible_solution": True,
        }
        for y in years
    ]


def _write_reference_csvs(
    ref_dir: Path,
    *,
    years: tuple[str, ...] = ("2020", "2021", "2022", "2023", "2024"),
    sectors: tuple[str, ...] = ("agr", "ind", "srv"),
    macro_scale: float = 1.0,
    sector_scale: float = 1.0,
) -> Path:
    ref_dir.mkdir(parents=True, exist_ok=True)
    base_sec = {"agr": 220.0, "ind": 340.0, "srv": 440.0, "ene": 120.0}
    with open(ref_dir / "macro.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["run", "year", "rgdpmp", "gdpmp", "er"])
        for i, y in enumerate(years):
            rgdp = 1000.0 * (1.035 ** i) * macro_scale
            ngdp = 1000.0 * (1.035 ** i) * (1.02 ** i) * macro_scale
            writer.writerow(["BaU", y, f"{rgdp:.10f}", f"{ngdp:.10f}", "1.0"])

    with open(ref_dir / "sector_output_xp.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["run", "activity", "year", "level"])
        for i, y in enumerate(years):
            for sec in sectors:
                val = base_sec.get(sec, 100.0) * (1.03 ** i) * sector_scale
                writer.writerow(["BaU", sec, y, f"{val:.10f}"])
    return ref_dir


class VerificationChecksTests(unittest.TestCase):
    """Tests for all 5 automated verification checks in opengams.manage.checks."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_dir = self.root / "run_001"
        self.run_dir.mkdir()
        self.years = ("2020", "2021", "2022", "2023", "2024")
        self.bau = _make_synthetic_gdx(self.run_dir / "SYN_BaU.gdx", years=self.years)
        self.none = _make_synthetic_gdx(self.run_dir / "SYN_none.gdx", years=self.years)
        self.numtest = _make_synthetic_gdx(
            self.run_dir / "SYN_numtest.gdx",
            years=self.years,
            er_factor=1.1,
            gdpmp_factor=1.1,
            rgdpmp_factor=1.0,
            xp_factor=1.0,
        )

    def _by_name(self, report) -> dict:
        return {c.name: c for c in report.checks}

    def test_all_five_checks_pass_cleanly_with_reference(self) -> None:
        ref_dir = _write_reference_csvs(self.root / "ref", years=self.years)
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            solve_records=_make_clean_solves(self.years),
            reference_dir=ref_dir,
            target_years=self.years,
        )
        self.assertEqual(report.overall_status, "PASS")
        self.assertTrue(report.passed)
        self.assertFalse(report.has_do_not_use_caveats)
        by_name = self._by_name(report)
        self.assertEqual(
            set(by_name),
            {
                "year_solves",
                "none_vs_baseline",
                "numtest_homogeneity",
                "reference_comparison",
                "caveats_and_do_not_use",
            },
        )
        for name, chk in by_name.items():
            self.assertEqual(chk.status, "pass", f"{name}: {chk.summary}")
        self.assertTrue((self.run_dir / "verification.json").is_file())
        parsed = json.loads((self.run_dir / "verification.json").read_text(encoding="utf-8"))
        self.assertEqual(parsed["overall_status"], "PASS")

    def test_year_solve_failure_and_primal_violations_fail_check_1(self) -> None:
        solves = _make_clean_solves(self.years)
        solves[2]["model_status"] = ModelStatus.INFEASIBLE.value
        solves[3]["primal_violations"] = 4
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            solve_records=solves,
        )
        self.assertEqual(report.overall_status, "FAIL")
        self.assertFalse(report.passed)
        chk = self._by_name(report)["year_solves"]
        self.assertEqual(chk.status, "fail")
        self.assertIn("2 core solve(s) failed", chk.summary)
        self.assertTrue(report.has_do_not_use_caveats)

    def test_none_scenario_divergence_fails_check_2(self) -> None:
        bad_none = _make_synthetic_gdx(
            self.run_dir / "SYN_bad_none.gdx",
            years=self.years,
            xp_overrides={("agr", "2023"): 999.0},
        )
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": bad_none},
            solve_records=_make_clean_solves(self.years),
        )
        self.assertEqual(report.overall_status, "FAIL")
        chk = self._by_name(report)["none_vs_baseline"]
        self.assertEqual(chk.status, "fail")
        self.assertIn("xp", chk.summary)
        self.assertGreater(chk.max_relative_error, 1e-6)

    def test_numtest_homogeneity_violation_fails_check_3(self) -> None:
        # Nominal GDP moves 1.1x, ER moves 1.1x, but real GDP erroneously shifts by 1.02x
        bad_num = _make_synthetic_gdx(
            self.run_dir / "SYN_bad_numtest.gdx",
            years=self.years,
            er_factor=1.1,
            gdpmp_factor=1.1,
            rgdpmp_factor=1.02,
            xp_factor=1.0,
        )
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"numtest": bad_num},
            solve_records=_make_clean_solves(self.years),
        )
        self.assertEqual(report.overall_status, "FAIL")
        chk = self._by_name(report)["numtest_homogeneity"]
        self.assertEqual(chk.status, "fail")
        self.assertIn("rgdpmp", chk.summary)

    def test_reference_comparison_detects_drift_and_skips_when_omitted(self) -> None:
        # Omitted reference_dir -> skip
        r_skip = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            solve_records=_make_clean_solves(self.years),
        )
        self.assertEqual(self._by_name(r_skip)["reference_comparison"].status, "skip")
        self.assertEqual(r_skip.overall_status, "PASS")

        # Drifted reference -> fail
        bad_ref = _write_reference_csvs(
            self.root / "bad_ref", years=self.years, macro_scale=1.05, sector_scale=1.02
        )
        r_fail = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={},
            solve_records=_make_clean_solves(self.years),
            reference_dir=bad_ref,
        )
        chk = self._by_name(r_fail)["reference_comparison"]
        self.assertEqual(chk.status, "fail")
        self.assertIn("macro.csv", chk.summary)
        self.assertIn("sector_output_xp.csv", chk.summary)

    def test_auxiliary_ghg_infeasibility_and_sam_sensitivity_emit_caveats_not_core_failure(self) -> None:
        solves = [
            {
                "step": "baseline",
                "model_name": "m_ghginv",  # lowercased as emitted by ctx.solves
                "model_status": ModelStatus.LOCALLY_INFEASIBLE.value,
                "solve_status": SolveStatus.NORMAL_COMPLETION.value,
                "num_infes": 4,
                "has_feasible_solution": False,
            },
            *_make_clean_solves(self.years),
        ]
        sam_sens = {
            "status": "advisory",
            "threshold": 0.05,
            "flagged_sectors": ["agr"],
            "sector_shifts": {"agr": 0.082, "ind": 0.004, "srv": 0.002},
        }
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            solve_records=solves,
            sam_sensitivity=sam_sens,
        )
        # Core checks pass, overall status is WARN due to Do Not Use & advisory caveats
        self.assertEqual(report.overall_status, "WARN")
        self.assertTrue(report.passed)
        self.assertTrue(report.has_do_not_use_caveats)
        by_name = self._by_name(report)
        self.assertEqual(by_name["year_solves"].status, "pass")
        self.assertEqual(by_name["none_vs_baseline"].status, "pass")
        self.assertEqual(by_name["numtest_homogeneity"].status, "pass")
        self.assertEqual(by_name["caveats_and_do_not_use"].status, "warn")

        codes = {c.code: c for c in report.caveats}
        self.assertIn("auxiliary_submodel_infeasible", codes)
        self.assertEqual(codes["auxiliary_submodel_infeasible"].severity, "do_not_use")
        self.assertIn("Do NOT", codes["auxiliary_submodel_infeasible"].message)
        self.assertIn("GHG", codes["auxiliary_submodel_infeasible"].message)

        self.assertIn("sam_high_sensitivity", codes)
        self.assertEqual(codes["sam_high_sensitivity"].severity, "warn")
        self.assertIn("agr", codes["sam_high_sensitivity"].message)
        self.assertIn("8.2%", codes["sam_high_sensitivity"].message)

    def test_mcp_with_a_variable_at_its_bound_is_a_clean_solve(self) -> None:
        source = "Positive Variable x; Equation e; e.. x + 5 =e= 0; Model m / e.x /; Solve m using MCP;"
        solved = run_gams(source, solver="mcp").solves[0]
        record = summarize_solve_record(solved)
        self.assertEqual(record["max_residual"], 0.0)
        self.assertTrue(_evaluate_record(record)[0], record)
        self.assertEqual(compute_max_residual(solved.problem, [2.0]), 2.0)
        source = "Variable x; Equation e; e.. exp(x) - exp(x) + 1e-10 =n= 0; x.l = 700; Model m / e.x /; Solve m using MCP;"
        self.assertIsNone(compute_max_residual(run_gams(source, solver="mcp").solves[0].problem, [700.0]))
        source = ("Variables x, y; Equations e, f; e.. sin(x) - 0.5 =e= 0; f.. y - 1000 =e= 0;"
                  "Model m / e.x, f.y /; Solve m using MCP;")
        solved = run_gams(source, solver="mcp").solves[0]
        self.assertEqual(compute_max_residual(solved.problem, solved.result.primal), 0.0)
        self.assertEqual(compute_max_residual(solved.problem, [math.asin(0.5), 0.0]), 1000.0)

    def test_failure_of_a_real_solve_names_the_account_that_does_not_balance(self) -> None:
        source = """Set a /farm, trade/; Variables z, x(a); Equations e, balance(a); x.lo(a) = 1; x.up(a) = 2;
            e.. z =e= sum(a, sqr(x(a))); balance(a).. x(a) =e= 1 + 8$sameas(a,'trade');
            Model hpd /all/; Solve hpd using QCP minimizing z;"""
        solved = run_gams(source, solver="auglag").solves[0]
        record = summarize_solve_record(solved, step="data")
        self.assertIs(record["equations_hold"], False)
        self.assertRegex(record["worst_violation"], r"^Equation balance\(trade\) violated by [7-8]\.\d+e\+00$")
        self.assertIn("balance(trade)", _step_has_failure("data", [record], country="KEN"))
        solved.result.primal = []
        self.assertNotIn("equations_hold", summarize_solve_record(solved, step="data"))

    def test_failure_blames_the_data_only_if_they_are_the_reason(self) -> None:
        def explain(step: str = "data", own_sam: str | None = None, **extra: object) -> str:
            record = {
                "step": step, "model_name": "hpd", "year": None if step == "data" else "2017", "auxiliary": False,
                "model_status": "INTERMEDIATE_NONOPTIMAL", "solve_status": "TERMINATED_BY_SOLVER",
                "has_feasible_solution": False, "equations_hold": False,
                "worst_violation": "Equation balance(trade) violated by 7.000e+00", "message": "stopped", **extra,
            }
            text = _step_has_failure(step, [record], country="KEN", own_sam=own_sam)
            assert text is not None
            return text

        infeasible = {"model_status": "LOCALLY_INFEASIBLE", "solve_status": "NORMAL_COMPLETION"}
        advice = ("Look at", "GTAP", "contradict")
        # what happened, what the text has to say, what it must not say
        cases = (
            (infeasible, ("data contradict each other for KEN", "balance(trade) violated by 7", "GTAP data of KEN"), ("report",)),
            ({**infeasible, "own_sam": "mine.xlsx"}, ("mine.xlsx", "balance(trade)"), ("GTAP", "Use your own SAM")),
            ({**infeasible, "step": "baseline"}, ("no values", "KEN in 2017", "growth rates"), ("contradict",)),
            ({**infeasible, "step": "baseline", "own_sam": "mine.xlsx"}, ("accounts of this equation in mine.xlsx",), ("GTAP",)),
            ({}, ("violated by 7", "two possible reasons", "did not get to the end"), ("not an error in the data",)),
            ({"equations_hold": True, "primal_violations": 3}, ("every equation holds", "not an error in the data"),
             (*advice, "no feasible solution", "primal violation")),
            ({"solve_status": "RESOURCE_INTERRUPT"}, ("limit of time", "resLim"), advice),
            ({"solve_status": "ITERATION_INTERRUPT"}, ("limit of iterations", "iterlim"), (*advice, "busy")),
            ({"equations_hold": None}, ("returned no values", "It said: stopped"), (*advice, "no feasible solution")),
        )
        for extra, said, unsaid in cases:
            with self.subTest(extra):
                text = explain(**extra)
                for part in said:
                    self.assertIn(part, text)
                for part in unsaid:
                    self.assertNotIn(part, text)

    def test_an_auxiliary_model_is_named_only_if_the_model_stopped_after_it(self) -> None:
        failed = {"model_name": "ehcal", "auxiliary": True, "model_status": "INTERMEDIATE_NONOPTIMAL",
                  "solve_status": "TERMINATED_BY_SOLVER", "has_feasible_solution": False, "equations_hold": True}
        solved = {**failed, "model_name": "cge", "auxiliary": False, "model_status": "SOLVED",
                  "solve_status": "NORMAL_COMPLETION", "has_feasible_solution": True}
        self.assertIsNone(_step_has_failure("baseline", [failed]))
        self.assertIsNone(_step_has_failure("baseline", [failed, solved], stopped=True))
        self.assertIn("Auxiliary model 'ehcal' failed", _step_has_failure("baseline", [solved, failed], stopped=True))

    def test_failed_sensitivity_draws_are_a_caveat(self) -> None:
        def report(*solved: bool) -> object:
            draws = [{"index": k, "solved": ok, "error": None if ok else "no SAM"} for k, ok in enumerate(solved)]
            return check_run_results(self.run_dir, sam_sensitivity={"status": "ok", "perturbations": draws}, write_json=False)

        for solved, title in (((False, False), "all 2 draws failed"), ((True, False), "1 of 2 draws failed")):
            with self.subTest(solved=solved):
                result = report(*solved)
                caveat = next(c for c in result.caveats if c.code == "sam_sensitivity_incomplete")
                self.assertIn(title, caveat.title)
                self.assertIn("no SAM", caveat.message)
                self.assertNotEqual(result.overall_status, "PASS")
        self.assertNotIn("sam_sensitivity_incomplete", {c.code for c in report(True, True).caveats})

    def test_retried_solve_supersedes_the_failed_attempt_only_if_the_next_one_solves_it(self) -> None:
        def solve(ok: bool = False, model: str = "ehcal", year: str = "2020", **extra: object) -> dict[str, object]:
            status = ModelStatus.LOCALLY_OPTIMAL if ok else ModelStatus.INTERMEDIATE_NONOPTIMAL
            return {
                "step": "baseline", "model_name": model, "year": year, "num_eqs": 101, "num_vars": 111,
                "model_status": status.name, "solve_status": "NORMAL_COMPLETION", "has_feasible_solution": ok,
                "auxiliary": False, **extra,
            }

        unsized = {"num_eqs": None, "num_vars": None}
        # name, solves of one primary model, whether every failure among them is superseded
        cases = (
            ("retry solves", [solve(), solve(True)], True),
            ("chain solves", [solve(), solve(), solve(True)], True),
            ("no retry", [solve()], False),
            ("unrecognized status", [solve(), solve(True, solve_status="unknown")], False),
            ("interrupted incumbent", [solve(True, solve_status=3)], False),
            ("contradictory counts", [solve(), solve(True, primal_violations=0, max_residual=1.0)], False),
            ("nonfinite count", [solve(), solve(True, num_infes=math.inf)], False),
            ("retry fails", [solve(), solve()], False),
            ("retry only feasible", [solve(), solve(has_feasible_solution=True)], False),
            ("other model between", [solve(), solve(True, "cge_"), solve(True)], False),
            ("other year between", [solve(), solve(True, year="2021"), solve(True)], False),
            ("other size", [solve(), solve(True, num_vars=112)], False),
            ("other year solves", [solve(), solve(True, year="2021")], False),
            ("other step", [solve(), solve(True, step="scenario:none")], False),
            ("no year", [solve(year=None), solve(True, year=None)], False),
            ("no sizes", [solve(**unsized), solve(True, **unsized)], False),
            ("no step", [solve(step=None), solve(True, step=None)], False),
            ("blank step", [solve(step=""), solve(True, step="")], False),
            ("blank sizes", [solve(num_eqs="", num_vars=" "), solve(True, num_eqs="", num_vars=" ")], False),
            ("zero sizes", [solve(num_eqs=0, num_vars=0), solve(True, num_eqs=0, num_vars=0)], True),
        )
        for name, solves, superseded in cases:
            with self.subTest(name):
                self.assertEqual(_step_has_failure("baseline", solves) is None, superseded)
                for model in ("cge_", "ehcal", "hpd"):  # core, auxiliary and data paths of the checks
                    records = [{**r, "model_name": model if r["model_name"] == "ehcal" else "cge_x"} for r in solves]
                    records.append(solve(True, "cge_", "2021"))
                    kept = [dict(r) for r in records]
                    report = check_run_results(self.run_dir, solve_records=records, write_json=False)
                    self.assertEqual(records, kept)
                    codes = {c.code for c in report.caveats}
                    year_solves = self._by_name(report)["year_solves"]
                    if superseded:
                        self.assertEqual((report.overall_status, year_solves.status), ("PASS", "pass"))
                        self.assertEqual(codes, {"superseded_solve_attempt"})
                        note = report.caveats[0]
                        self.assertEqual(note.severity, "info")
                        for part in (model, "2020", "INTERMEDIATE_NONOPTIMAL"):
                            self.assertIn(part, note.title)
                    elif model == "ehcal":
                        self.assertIn("auxiliary_submodel_infeasible", codes)
                    else:
                        self.assertEqual(year_solves.status, "fail")

        # The data step has no years
        balancing = [solve(ok, "hpd", None, step="data") for ok in (False, True)]
        self.assertIsNone(_step_has_failure("data", balancing))
        self.assertIsNotNone(_step_has_failure("data", balancing[::-1]))
        report = check_run_results(self.run_dir, solve_records=[*balancing, solve(True, "cge_")], write_json=False)
        self.assertIn("Retried solve: hpd first ended INTERMEDIATE_NONOPTIMAL (7)", [c.title for c in report.caveats])

        # A target year counts as solved only through the retry, and an unretried auxiliary stays Do Not Use
        records = [
            solve(model="m_ghginv", year=None, auxiliary=True),
            solve(model="cge_"),
            solve(True, "cge_"),
        ]
        report = check_run_results(self.run_dir, solve_records=records, target_years=["2020", "2021"], write_json=False)
        self.assertEqual(self._by_name(report)["year_solves"].details["missing_target_years"], ["2021"])
        self.assertEqual(report.metrics["core_solves"], 1)
        self.assertIn("do_not_use", {c.severity for c in report.caveats if "m_ghginv" in c.scope})

    def test_sectors_that_differ_only_in_the_case_of_other_letters(self) -> None:
        for name in ("sectors.gdx", "sectors.json"):
            run_gams(f"Parameter xp(*,*) / 'É'.2025 11, 'é'.2025 22, Agr.2025 5 /; execute_unload '{name}', xp;", base_dir=self.run_dir)
            data, _ = read_gdx_levels(self.run_dir / name, ["xp"])
            self.assertEqual(_extract_sector_outputs(self.run_dir / name), {("É", "2025"): 11.0, ("é", "2025"): 22.0, ("agr", "2025"): 5.0})
            for upper, status in ((22, "FAIL"), (11, "PASS")):
                (self.run_dir / "sector_output_xp.csv").write_text(
                    f"activity,year,level\nÉ,2025,{upper}\né,2025,22\nAGR,2025,5\n", encoding="utf-8")
                result = _check_reference(self.run_dir, data, macro_tol=0.01, sector_tol=0.01)
                self.assertEqual(result.status.upper(), status, (name, upper, result))

    def test_reads_solve_records_from_provenance_json_and_supports_ogdx(self) -> None:
        ogdx_path = self.run_dir / "SYN_BaU.ogdx"
        rest = {"marginal": 0.0, "lower": 0.0, "upper": "+INF"}
        ogdx_payload = {
            "format": "ogdx",
            "version": "1.0",
            "sets": {"t": {"domain": ["*"], "elements": [["2020"], ["2021"]]}},
            "parameters": {},
            "variables": {
                "rgdpmp": {"domain": ["t"], "type": "free", "records": [
                    {"key": ["2020"], "level": 500.0, **rest}, {"key": ["2021"], "level": 520.0, **rest}
                ]},
                "gdpmp": {"domain": ["t"], "type": "free", "records": [
                    {"key": ["2020"], "level": 500.0, **rest}, {"key": ["2021"], "level": 530.0, **rest}
                ]},
                "er": {"domain": ["t"], "type": "free", "records": [
                    {"key": ["2020"], "level": 1.0, **rest}, {"key": ["2021"], "level": 1.0, **rest}
                ]},
                "xp": {"domain": ["*", "t"], "type": "positive", "records": [
                    {"key": ["agr", "2020"], "level": 200.0, **rest}, {"key": ["agr", "2021"], "level": 210.0, **rest}
                ]},
            },
            "equations": {},
        }
        ogdx_path.write_text(json.dumps(ogdx_payload), encoding="utf-8")
        (self.run_dir / "provenance.json").write_text(
            json.dumps({
                "steps": {
                    "baseline": {
                        "solves": _make_clean_solves(("2020", "2021")),
                    }
                }
            }),
            encoding="utf-8",
        )
        report = check_run_results(
            self.run_dir,
            baseline_gdx=ogdx_path,
            scenario_gdxs={"none": ogdx_path},
        )
        self.assertEqual(report.overall_status, "PASS")
        self.assertEqual(self._by_name(report)["year_solves"].status, "pass")
        self.assertEqual(self._by_name(report)["none_vs_baseline"].status, "pass")

    def test_numtest_without_er_shock_and_missing_target_years_fail(self) -> None:
        # Unshocked ER in numtest must fail Check 3, and missing 2024 in solves must fail Check 1
        report = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"numtest": self.none},
            solve_records={"baseline": _make_clean_solves(("2020", "2021", "2022", "2023"))},
            target_years=self.years,
        )
        self.assertEqual(report.overall_status, "FAIL")
        by_name = self._by_name(report)
        self.assertEqual(by_name["year_solves"].status, "fail")
        self.assertIn("2024", by_name["year_solves"].summary)
        self.assertEqual(by_name["numtest_homogeneity"].status, "fail")
        self.assertIn("did not change", by_name["numtest_homogeneity"].summary)


class ReportGenerationTests(unittest.TestCase):
    """Tests for Excel, CSV fallback, Markdown, and XSS-safe HTML generation."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run_syn"
        self.run_dir.mkdir()
        self.years = ("2020", "2021", "2022", "2023")
        self.bau = _make_synthetic_gdx(self.run_dir / "SYN_BaU.gdx", years=self.years)
        self.none = _make_synthetic_gdx(self.run_dir / "SYN_none.gdx", years=self.years)
        self.numtest = _make_synthetic_gdx(
            self.run_dir / "SYN_numtest.gdx",
            years=self.years,
            er_factor=1.1,
            gdpmp_factor=1.1,
            rgdpmp_factor=1.0,
            xp_factor=1.0,
        )
        self.solves = [
            {
                "step": "baseline",
                "model_name": "m_ghgInv",
                "model_status": ModelStatus.INFEASIBLE.value,
                "num_infes": 2,
                "has_feasible_solution": False,
            },
            *_make_clean_solves(self.years),
        ]
        self.verification = check_run_results(
            self.run_dir,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            solve_records=self.solves,
            sam_sensitivity={"flagged_sectors": [{"sector": "agr", "max_rel_diff": 0.075}]},
        )
        self.provenance = {
            "run_id": "20261225-120000-SYN-abc123",
            "country": "SYN",
            "opengams_version": "0.4.0",
            "pinned_commit": "4de012a",
            "manifest_sha256": "deadbeef" * 8,
            "ipopt_backend": "bundled",
        }

    @unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
    def test_generates_excel_markdown_and_html_reports(self) -> None:
        import openpyxl

        artifacts = generate_reports(
            self.run_dir,
            self.verification,
            baseline_gdx=self.bau,
            scenario_gdxs={"none": self.none, "numtest": self.numtest},
            provenance=self.provenance,
        )
        self.assertFalse(artifacts.used_csv_fallback)
        self.assertIsNotNone(artifacts.excel_path)
        self.assertTrue(artifacts.excel_path.is_file())
        self.assertTrue(artifacts.markdown_path.is_file())
        self.assertTrue(artifacts.html_path.is_file())
        self.assertTrue(artifacts.verification_json_path.is_file())

        wb = openpyxl.load_workbook(artifacts.excel_path, data_only=True)
        self.addCleanup(wb.close)
        self.assertEqual(
            wb.sheetnames,
            [
                "Overview & Checks",
                "Macro GDP",
                "Sector Output",
                "Scenario Diffs",
                "Caveats & Provenance",
            ],
        )
        caveat_values = [
            str(cell)
            for row in wb["Caveats & Provenance"].iter_rows(values_only=True)
            for cell in row
            if cell is not None
        ]
        self.assertTrue(any("DO NOT USE" in v for v in caveat_values))
        self.assertTrue(any("m_ghgInv" in v for v in caveat_values))
        self.assertTrue(any("4de012a" in v for v in caveat_values))

        md = artifacts.markdown_path.read_text(encoding="utf-8")
        self.assertIn("`WARN`", md)
        self.assertIn("Do Not Use / Caveats", md)
        self.assertIn("m_ghgInv", md)
        self.assertIn("numtest", md)

        html_doc = artifacts.html_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html_doc)
        self.assertIn("badge-warn", html_doc)
        self.assertIn('role="alert"', html_doc)
        self.assertIn("Do Not Use / Caveats", html_doc)
        self.assertIn("m_ghgInv", html_doc)
        self.assertNotIn("http://", html_doc)
        self.assertNotIn("https://", html_doc)

    def test_graceful_csv_fallback_when_openpyxl_unavailable(self) -> None:
        with unittest.mock.patch("opengams.manage.reports.importlib.util.find_spec", return_value=None):
            artifacts = generate_reports(
                self.run_dir,
                self.verification,
                baseline_gdx=self.bau,
                scenario_gdxs={"none": self.none, "numtest": self.numtest},
                provenance=self.provenance,
            )
        self.assertTrue(artifacts.used_csv_fallback)
        self.assertIsNone(artifacts.excel_path)
        self.assertIsNotNone(artifacts.csv_dir)
        self.assertEqual(len(artifacts.csv_files), 5)
        for p in artifacts.csv_files.values():
            self.assertTrue(p.is_file())
        self.assertTrue(artifacts.markdown_path.is_file())
        self.assertTrue(artifacts.html_path.is_file())

    def test_html_xss_escaping_and_spreadsheet_formula_injection_guard(self) -> None:
        xss = '<script>alert("xss")</script>'
        attr_xss = '"><img src=x onerror=alert(1)>'
        formula_payload = "=CMD|' /C calc'!A0"
        evil_prov = {
            "run_id": attr_xss,
            "country": xss,
            "opengams_version": "0.4.0",
            "pinned_commit": formula_payload,
            "manifest_sha256": "abc123",
            "notes": formula_payload,
        }
        artifacts = generate_reports(
            self.run_dir,
            self.verification,
            baseline_gdx=self.bau,
            scenario_gdxs={xss: self.none},
            provenance=evil_prov,
            force_csv_fallback=True,
        )
        html_doc = artifacts.html_path.read_text(encoding="utf-8")
        self.assertNotIn("<script>", html_doc)
        self.assertNotIn("<img src=x", html_doc)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_doc)
        self.assertIn("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", html_doc)

        # Verify CSV formula neutralization
        prov_csv = artifacts.csv_files["Caveats & Provenance"].read_text(encoding="utf-8")
        self.assertIn("'=CMD|", prov_csv)

        if HAS_OPENPYXL:
            import openpyxl

            xlsx_artifacts = generate_reports(
                self.run_dir,
                self.verification,
                baseline_gdx=self.bau,
                scenario_gdxs={"none": self.none},
                provenance=evil_prov,
            )
            wb = openpyxl.load_workbook(xlsx_artifacts.excel_path, data_only=False)
            self.addCleanup(wb.close)
            ws = wb["Caveats & Provenance"]
            all_vals = [
                cell.value for row in ws.iter_rows() for cell in row if isinstance(cell.value, str)
            ]
            self.assertFalse(any(v.startswith("=CMD") for v in all_vals))
            self.assertTrue(any(v.startswith("'=CMD") for v in all_vals))

    def test_info_only_caveats_render_as_neutral_notes_not_alerts(self) -> None:
        def caveats_section(*severities: str) -> str:
            report = dataclasses.replace(
                self.verification,
                caveats=[CaveatItem(code="c", severity=s, scope="s", title="<t>", message="m") for s in severities],
            )
            artifacts = generate_reports(self.run_dir, report, baseline_gdx=self.bau, force_csv_fallback=True)
            html_doc = artifacts.html_path.read_text(encoding="utf-8")
            return "<section" + html_doc.split('aria-labelledby="caveats-heading"')[0].rsplit("<section", 1)[1] + \
                html_doc.split('aria-labelledby="caveats-heading"')[1].split("</section>")[0]

        note = caveats_section("info")
        for loud in ('role="alert"', "caveat-warn", "caveat-danger", "tag-warn", "tag-dnu"):
            self.assertNotIn(loud, note)
        self.assertIn("pill-skip", note)
        self.assertIn("&lt;t&gt;", note)
        for severity, box, tag in (("warn", "caveat-warn", "tag-warn"), ("do_not_use", "caveat-danger", "tag-dnu")):
            mixed = caveats_section("info", severity)
            for loud in ('role="alert"', box, tag, "pill-skip"):
                self.assertIn(loud, mixed)

    def test_failed_run_without_gdx_still_generates_reports(self) -> None:
        fail_dir = self.run_dir / "failed_run"
        fail_report = check_run_results(
            fail_dir,
            baseline_gdx=None,
            scenario_gdxs={},
            solve_records=[],
        )
        self.assertEqual(fail_report.overall_status, "FAIL")
        artifacts = generate_reports(
            fail_dir,
            fail_report,
            baseline_gdx=None,
            scenario_gdxs={},
            provenance={"country": "SYN", "run_id": "failed-01"},
            force_csv_fallback=True,
        )
        self.assertTrue(artifacts.html_path.is_file())
        self.assertTrue(artifacts.markdown_path.is_file())
        html_doc = artifacts.html_path.read_text(encoding="utf-8")
        self.assertIn("badge-fail", html_doc)
        self.assertIn("Do Not Use / Caveats", html_doc)


@unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
class CustomSamTemplateAndValidatorTests(unittest.TestCase):
    """End-to-end tests for Item 7 custom SAM template & plain-English validator using SYN (Testland)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _create_syn_sam(self, name: str = "SYN_sam.xlsx") -> Path:
        return create_sam_template(
            self.dir / name,
            country_code="SYN",
            country_name="Testland",
            base_year=2022,
            sectors=("agr", "ind", "srv", "ene"),
        )

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "requires openpyxl")
    def test_accounts_that_differ_only_in_the_case_of_other_letters(self) -> None:
        import openpyxl

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sam.xlsx"
            create_sam_template(path, country_code="GHA")
            book = openpyxl.load_workbook(path)
            for sheet in book:
                for cell in (cell for row in sheet.iter_rows() for cell in row):
                    cell.value = {"a_agr": "É", "a_ind": "é"}.get(cell.value, cell.value)
            book.save(path)
            self.assertEqual(validate_sam_workbook(path).issues, [])

    def test_valid_synthetic_sam_template_passes_cleanly(self) -> None:
        sam_path = self._create_syn_sam()
        self.assertTrue(sam_path.is_file())
        report = validate_sam_workbook(sam_path)
        self.assertTrue(report.valid, report.format_text())
        self.assertEqual(report.country_code, "SYN")
        self.assertEqual(report.issues, [])
        self.assertEqual(report.max_imbalance, 0.0)
        self.assertGreater(report.account_count, 10)
        self.assertGreater(report.total_transactions, 0.0)
        self.assertIn("PASS", report.format_text())

    def test_allows_negative_entries_in_savings_taxes_and_stock_changes(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_neg_ok.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        ws = wb["SAM"]
        rows = {ws.cell(r, 1).value: r for r in range(2, ws.max_row + 1)}
        cols = {ws.cell(1, c).value: c for c in range(2, ws.max_column + 1)}

        # Apply balanced allowable negatives:
        # 1. Government deficit (negative gov saving: sav_inv <- gov reduced by 25 to -5)
        #    offset by higher household saving (+25) and lower direct tax (-25) -> balanced!
        ws.cell(rows["sav_inv"], cols["gov"]).value = -5.0
        ws.cell(rows["sav_inv"], cols["hhd"]).value = ws.cell(rows["sav_inv"], cols["hhd"]).value + 25.0
        ws.cell(rows["tax_dir"], cols["hhd"]).value = -5.0
        ws.cell(rows["gov"], cols["tax_dir"]).value = -5.0
        # 2. Negative stock change on agr (dstk column) balanced via sav_inv -> dstk
        ws.cell(rows["c_agr"], cols["dstk"]).value = -2.0
        ws.cell(rows["c_agr"], cols["sav_inv"]).value = ws.cell(rows["c_agr"], cols["sav_inv"]).value + 3.0
        ws.cell(rows["dstk"], cols["sav_inv"]).value = ws.cell(rows["dstk"], cols["sav_inv"]).value - 3.0
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertTrue(report.valid, report.format_text())
        self.assertEqual(report.errors, [])

    def test_small_net_flows_survive_large_balanced_totals(self) -> None:
        import openpyxl

        path = self._create_syn_sam()
        wb = openpyxl.load_workbook(path)
        ws = wb["SAM"]
        for r in range(2, ws.max_row + 1):
            for c in range(2, ws.max_column + 1):
                ws.cell(r, c).value = 1e20 if r == c else 0
        ws.cell(2, 3).value = 1
        wb.save(path)
        wb.close()
        report = validate_sam_workbook(path)
        self.assertFalse(report.valid)
        self.assertEqual(report.max_imbalance, 1.0)
        for tol in (math.nan, math.inf, -1):
            with self.assertRaises(OpenGAMSError):
                validate_sam_workbook(path, balance_tol=tol)

    def test_balance_check_does_not_depend_on_the_unit(self) -> None:
        import openpyxl

        source = self._create_syn_sam()
        path = source.with_name("scaled.xlsx")
        for unit in (1e-6, 1.0, 1e9):
            for share, valid, note in ((1e-12, True, False), (1e-6, True, True), (1e-3, False, False)):
                wb = openpyxl.load_workbook(source)
                cells = [c for row in wb["SAM"].iter_rows(min_row=2, min_col=2) for c in row if isinstance(c.value, (int, float)) and c.value]
                for cell in cells:
                    cell.value *= unit
                max(cells, key=lambda c: c.value).value *= 1 + share
                wb.save(path)
                wb.close()
                with self.subTest(unit=unit, share=share):
                    report = validate_sam_workbook(path)
                    self.assertEqual((report.valid, [i.code for i in report.warnings]), (valid, ["rounding"] * note))
                    if note:
                        self.assertIn(f"The largest difference is {report.max_imbalance:.6g}", report.format_text())
                    # no model of its own stands behind this form, so the option decides alone
                    self.assertTrue(validate_sam_workbook(path, balance_tol=report.max_imbalance).valid)
                    self.assertFalse(validate_sam_workbook(path, balance_tol=report.max_imbalance / 2).valid and note)

    def test_balance_check_accepts_rounded_numbers_in_small_accounts(self) -> None:
        import openpyxl

        path = self._create_syn_sam()
        source = openpyxl.load_workbook(path)
        ws = source["SAM"]
        for row in ws.iter_rows(min_row=2, min_col=2, max_row=ws.max_row, max_col=ws.max_column):
            for cell in row:
                cell.value = None
        for largest, received, paid, valid in (
            (61.235, 0.013, 0.012, True), (61.235, 0.014, 0.012, False),  # billions
            (1_000_000, 13, 12, True), (1_000_000, 14, 12, False),
            (100, 13, 12, False),  # rounded, too, but not small in this economy
        ):
            ws["C2"], ws["B3"], ws["E4"], ws["D5"] = largest, largest, received, paid
            source.save(path)
            with self.subTest(largest=largest, received=received):
                report = validate_sam_workbook(path)
                self.assertEqual("imbalance" not in [i.code for i in report.errors], valid, report.format_text())
                self.assertEqual("rounding" in [i.code for i in report.warnings], valid)
        source.close()

    def test_totals_too_large_for_floats_are_a_plain_error(self) -> None:
        import openpyxl

        path = self._create_syn_sam()
        wb = openpyxl.load_workbook(path)
        ws = wb["SAM"]
        for r in range(2, ws.max_row + 1):
            for c in range(2, ws.max_column + 1):
                ws.cell(r, c).value = 0
        for r, value in enumerate((sys.float_info.max / 2, sys.float_info.max / 2, 6e291, 6e291), 2):
            ws.cell(r, 6).value = value
        ws.cell(6, 2).value = 9e291
        wb.save(path)
        wb.close()
        with self.assertRaises(OpenGAMSError):
            validate_sam_workbook(path)

    def test_detects_unbalanced_accounts_with_exact_totals(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_unbalanced.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        ws = wb["SAM"]
        rows = {ws.cell(r, 1).value: r for r in range(2, ws.max_row + 1)}
        cols = {ws.cell(1, c).value: c for c in range(2, ws.max_column + 1)}

        # Break balance between a_agr and c_agr by +12.5
        ws.cell(rows["a_agr"], cols["c_agr"]).value = 112.5
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertFalse(report.valid)
        imbalances = {i.account: i for i in report.errors if i.code == "imbalance"}
        self.assertIn("a_agr", imbalances)
        self.assertIn("c_agr", imbalances)
        self.assertAlmostEqual(imbalances["a_agr"].details["imbalance"], 12.5, places=6)
        self.assertAlmostEqual(imbalances["c_agr"].details["imbalance"], -12.5, places=6)
        self.assertIn("row total", imbalances["a_agr"].message)
        self.assertIn("column total", imbalances["a_agr"].message)

    def test_detects_unexpected_negative_entries_in_output_consumption_and_factors(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_bad_neg.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        ws = wb["SAM"]
        rows = {ws.cell(r, 1).value: r for r in range(2, ws.max_row + 1)}
        cols = {ws.cell(1, c).value: c for c in range(2, ws.max_column + 1)}

        ws.cell(rows["a_agr"], cols["c_agr"]).value = -10.0  # negative output
        ws.cell(rows["c_ind"], cols["hhd"]).value = -4.0     # negative household consumption
        ws.cell(rows["f_lab"], cols["a_srv"]).value = -3.0   # negative factor payment
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertFalse(report.valid)
        neg_issues = [i for i in report.errors if i.code == "unexpected_negative"]
        self.assertEqual(len(neg_issues), 3)
        pairs = {(i.details["row_account"], i.details["col_account"]) for i in neg_issues}
        self.assertEqual(pairs, {("a_agr", "c_agr"), ("c_ind", "hhd"), ("f_lab", "a_srv")})
        for issue in neg_issues:
            self.assertTrue(issue.location.startswith("SAM!"))
            self.assertIn("negative", issue.message.lower())

    def test_detects_non_numeric_nan_excel_error_and_uncached_formula(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_bad_cells.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        ws = wb["SAM"]
        ws.cell(2, 2).value = "TBD"
        ws.cell(2, 3).value = "#DIV/0!"
        ws.cell(3, 2).value = "NaN"
        ws.cell(3, 3).value = True
        ws.cell(4, 2).value = "=B2+C2"  # uncached formula when saved by openpyxl
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertFalse(report.valid)
        codes = {i.code for i in report.errors}
        self.assertIn("non_numeric", codes)
        self.assertIn("excel_error", codes)
        self.assertIn("uncached_formula", codes)
        locs = {i.location for i in report.errors}
        self.assertIn("SAM!B2", locs)
        self.assertIn("SAM!C2", locs)
        self.assertIn("SAM!B3", locs)
        self.assertIn("SAM!C3", locs)
        self.assertIn("SAM!B4", locs)

    def test_detects_missing_sheets_duplicate_accounts_and_missing_accounts(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_structural.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        # 1. Duplicate account in Accounts sheet
        ws_acct = wb["Accounts"]
        ws_acct.append(["a_agr", "activity", "Duplicate agriculture", "no"])
        # 2. Remove a column account in SAM -> axis mismatch, and add an undeclared row
        ws_sam = wb["SAM"]
        ws_sam.cell(1, 2).value = "a_ind"  # duplicates a_ind and drops a_agr from columns
        new_r = ws_sam.max_row + 1
        ws_sam.cell(new_r, 1).value = "mystery_acct"
        # 3. Remove Macro Metadata sheet
        del wb["Macro Metadata"]
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertFalse(report.valid)
        codes = {i.code for i in report.errors}
        self.assertIn("missing_sheet", codes)
        self.assertIn("duplicate_account", codes)
        self.assertIn("axis_mismatch", codes)
        self.assertIn("undeclared_account", codes)

    def test_detects_orphan_zero_sum_account_and_ignores_summary_total_row_col(self) -> None:
        import openpyxl

        sam_path = self._create_syn_sam("SYN_orphan.xlsx")
        wb = openpyxl.load_workbook(sam_path)
        ws_acct = wb["Accounts"]
        ws_acct.append(["a_empty", "activity", "Unused activity", "no"])
        ws_sam = wb["SAM"]
        n_r = ws_sam.max_row + 1
        n_c = ws_sam.max_column + 1
        ws_sam.cell(n_r, 1).value = "a_empty"
        ws_sam.cell(1, n_c).value = "a_empty"
        # Also add economist Total row & column — should be ignored cleanly
        ws_sam.cell(n_r + 1, 1).value = "Total"
        ws_sam.cell(1, n_c + 1).value = "TOTAL"
        wb.save(sam_path)
        wb.close()

        report = validate_sam_workbook(sam_path)
        self.assertTrue(report.valid, report.format_text())
        orphans = [i for i in report.warnings if i.code == "orphan_account"]
        self.assertEqual(len(orphans), 1)
        self.assertEqual(orphans[0].account, "a_empty")

    def test_missing_file_returns_plain_english_report(self) -> None:
        report = validate_sam_workbook(self.dir / "does_not_exist.xlsx")
        self.assertFalse(report.valid)
        self.assertEqual(report.errors[0].code, "file_not_found")
        self.assertIn("could not be found", report.errors[0].message)

    def test_corrupted_workbook_returns_plain_english_report(self) -> None:
        bad = self.dir / "not_really_excel.xlsx"
        bad.write_text("this is plain text, not a zip workbook", encoding="utf-8")
        report = validate_sam_workbook(bad)
        self.assertFalse(report.valid)
        self.assertEqual(report.errors[0].code, "unreadable_workbook")

    def test_create_sam_template_without_openpyxl_creates_no_files(self) -> None:
        from opengams.errors import OpenGAMSError

        target = self.dir / "never_created" / "SYN_sam.xlsx"
        with unittest.mock.patch("opengams.manage.custom_sam.importlib.util.find_spec", return_value=None):
            with self.assertRaisesRegex(OpenGAMSError, "openpyxl"):
                create_sam_template(target, country_code="SYN")
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists())


if __name__ == "__main__":
    unittest.main()
