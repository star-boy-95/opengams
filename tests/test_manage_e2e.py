"""End-to-end integration tests for the combined ``opengams manage`` pipeline.

Exercises the real modules together with zero core-pipeline mocks:
- Public exports from ``opengams.manage``
- ``opengams manage setup`` CLI against a synthetic miniature CGE model
- ``opengams manage sam-template`` and ``opengams manage sam-check`` CLI (when openpyxl is available)
- ``opengams manage run`` CLI executing real solves, GDX outputs, checks, reports, and provenance
- ``--resume`` on completed and partially-completed runs
- ``ManageWebApp`` inspecting the real run folder over HTTP and downloading
  ``results_summary.xlsx`` / ``summary.html`` byte-for-byte
"""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import threading
import unittest
import unittest.mock
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import opengams.manage as manage_pkg
from opengams.cli import build_parser, main as cli_main
from opengams.manage import (
    ManageWebApp,
    ProjectConfig,
    RunResult,
    check_run_results,
    check_trust,
    compute_manifest_sha256,
    create_sam_template,
    ensure_trusted,
    generate_reports,
    load_project,
    run_project,
    run_sam_sensitivity,
    serve_manage_ui,
    setup_project,
    validate_sam_workbook,
)
from opengams.manage.web import create_manage_server

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None


_SYNTHETIC_MANAGE_XML = """<?xml version="1.0" encoding="utf-8"?>
<manage>
  <task name="Prepare GTAP SAM" gms="gtapSamV6.gms" optdir="opt">
    <control name="Version" default="gtapData9"/>
    <control name="regName" default="GHA"/>
    <control name="QCPSolver" default="auto"/>
    <control name="samTol" default="1e-8"/>
  </task>
  <task name="Baseline" gms="run.gms" optdir="opt">
    <control name="RegGtapName" default="GHA"/>
    <control name="firstSimYear" default="2015"/>
    <control name="lastYear" default="2020"/>
    <control name="lastSimYear" default="2017"/>
    <control name="shk_file" default="none"/>
    <control name="outputGDX" default="on"/>
  </task>
  <task name="Simulation" gms="run.gms" optdir="opt">
    <control name="RegGtapName" default="GHA"/>
    <control name="firstSimYear" default="2015"/>
    <control name="lastSimYear" default="2017"/>
    <control name="shk_file" default="none"/>
    <control name="outputGDX" default="on"/>
  </task>
</manage>
"""

_SYNTHETIC_GTAP_SAM_GMS = """$include fromGuiToRun.gms
Set a / agr, ind, srv /;
Parameter sam0(a) / agr 40, ind 35, srv 25 /;
Positive Variable s(a);
Variable obj;
Equation eq_tot, eq_obj;
eq_tot.. sum(a, s(a)) =e= 100;
eq_obj.. obj =e= sum(a, sqr(s(a) - sam0(a)));
s.l(a) = sam0(a);
Model hpd / eq_tot, eq_obj /;
Solve hpd using qcp minimizing obj;
Parameter samBal(a);
samBal(a) = s.l(a);
execute_unload 'reg/%regName%/sam_%regName%.gdx', samBal;
"""

_SYNTHETIC_RUN_GMS = """$include fromGuiToRun.gms
Set t / 2015, 2016, 2017 /;
Set i / agr, ind, srv /;
Parameter grow(t) / 2015 1.00, 2016 1.04, 2017 1.08 /;
Parameter baseOut(i) / agr 40, ind 35, srv 25 /;

Scalar erVal / 1.0 /;
$iftheni "%task%" == "Simulation"
$iftheni "%shk_file%" == "numtest"
erVal = 1.10;
$endif
$endif

Parameter er_out(t), rgdpmp_out(t), gdpmp_out(t), xp_out(i,t);
Scalar g_now;

Positive Variable x(i), rgdp_v, gdp_v;
Variable z;
Equation eq_x(i), eq_rgdp, eq_gdp, eq_obj;

eq_x(i).. x(i) =e= baseOut(i) * g_now;
eq_rgdp.. rgdp_v =e= sum(i, x(i));
eq_gdp.. gdp_v =e= erVal * rgdp_v;
eq_obj.. z =e= gdp_v;

Model cge / eq_x, eq_rgdp, eq_gdp, eq_obj /;

loop(t$(ord(t) <= (%lastSimYear% - 2014)),
    g_now = grow(t);
    x.l(i) = baseOut(i) * g_now;
    rgdp_v.l = 100 * g_now;
    gdp_v.l = erVal * rgdp_v.l;
    Solve cge using lp minimizing z;
    er_out(t) = erVal;
    rgdpmp_out(t) = rgdp_v.l;
    gdpmp_out(t) = gdp_v.l;
    xp_out(i,t) = x.l(i);
);

Parameter er(t), rgdpmp(t), gdpmp(t), xp(i,t);
er(t) = er_out(t);
rgdpmp(t) = rgdpmp_out(t);
gdpmp(t) = gdpmp_out(t);
xp(i,t) = xp_out(i,t);

$iftheni "%task%" == "Baseline"
execute_unload 'res/%RegGtapName%/%RegGtapName%_BaU.gdx', er, rgdpmp, gdpmp, xp;
$else
execute_unload 'res/%RegGtapName%/%shk_file%.gdx', er, rgdpmp, gdpmp, xp;
$endif
"""


def _write_synthetic_cge_source(src_dir: Path) -> None:
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "opt").mkdir(exist_ok=True)
    (src_dir / "opt" / "ipopt.opt").write_text("tol 1e-8\n", encoding="utf-8")
    (src_dir / "MANAGE.xml").write_text(_SYNTHETIC_MANAGE_XML, encoding="utf-8")
    (src_dir / "gtapSamV6.gms").write_text(_SYNTHETIC_GTAP_SAM_GMS, encoding="utf-8")
    (src_dir / "run.gms").write_text(_SYNTHETIC_RUN_GMS, encoding="utf-8")


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with unittest.mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _http_get(url: str) -> tuple[int, bytes, Any]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read(), resp.headers


class TestManagePublicSurface(unittest.TestCase):
    def test_public_exports_present(self) -> None:
        expected = [
            "setup_project",
            "load_project",
            "ProjectConfig",
            "compute_manifest_sha256",
            "run_project",
            "RunResult",
            "run_sam_sensitivity",
            "check_trust",
            "ensure_trusted",
            "check_run_results",
            "generate_reports",
            "create_sam_template",
            "validate_sam_workbook",
            "serve_manage_ui",
            "ManageWebApp",
        ]
        for sym in expected:
            self.assertIn(sym, manage_pkg.__all__)
            self.assertTrue(hasattr(manage_pkg, sym), f"Missing export: {sym}")

        # Verify direct top-level imports match module objects
        self.assertIs(setup_project, manage_pkg.setup_project)
        self.assertIs(load_project, manage_pkg.load_project)
        self.assertIs(ProjectConfig, manage_pkg.ProjectConfig)
        self.assertIs(compute_manifest_sha256, manage_pkg.compute_manifest_sha256)
        self.assertIs(run_project, manage_pkg.run_project)
        self.assertIs(RunResult, manage_pkg.RunResult)
        self.assertIs(run_sam_sensitivity, manage_pkg.run_sam_sensitivity)
        self.assertIs(check_trust, manage_pkg.check_trust)
        self.assertIs(ensure_trusted, manage_pkg.ensure_trusted)
        self.assertIs(check_run_results, manage_pkg.check_run_results)
        self.assertIs(generate_reports, manage_pkg.generate_reports)
        self.assertIs(create_sam_template, manage_pkg.create_sam_template)
        self.assertIs(validate_sam_workbook, manage_pkg.validate_sam_workbook)
        self.assertIs(serve_manage_ui, manage_pkg.serve_manage_ui)
        self.assertIs(ManageWebApp, manage_pkg.ManageWebApp)

    def test_cli_parser_wiring(self) -> None:
        parser = build_parser()
        ns_setup = parser.parse_args(
            [
                "manage",
                "setup",
                "/tmp/proj",
                "--source-dir",
                "/tmp/src",
                "--country",
                "GHA",
                "--to",
                "2050",
                "--scenarios",
                "none,numtest",
                "--skip-preflight",
            ]
        )
        self.assertEqual(ns_setup.command, "manage")
        self.assertEqual(ns_setup.manage_command, "setup")
        self.assertEqual(ns_setup.to_year, 2050)
        self.assertTrue(ns_setup.skip_preflight)

        ns_run = parser.parse_args(
            [
                "manage",
                "run",
                "/tmp/proj",
                "--country",
                "GHA",
                "--to",
                "2030",
                "--scenarios",
                "none,numtest",
                "--sam",
                "/tmp/sam.xlsx",
                "--reference-dir",
                "/tmp/ref",
                "--resume",
                "/tmp/run1",
                "--trust-model",
                "--sam-sensitivity",
                "--skip-preflight",
                "--json",
            ]
        )
        self.assertEqual(ns_run.manage_command, "run")
        self.assertTrue(ns_run.trust_model)
        self.assertTrue(ns_run.sam_sensitivity)
        self.assertTrue(ns_run.json)

        ns_tpl = parser.parse_args(
            ["manage", "sam-template", "/tmp/out.xlsx", "--country", "NEW", "--sectors", "agr,ind,srv"]
        )
        self.assertEqual(ns_tpl.manage_command, "sam-template")
        self.assertEqual(ns_tpl.country, "NEW")

        ns_chk = parser.parse_args(
            ["manage", "sam-check", "/tmp/out.xlsx", "--balance-tol", "1e-5", "--json"]
        )
        self.assertEqual(ns_chk.manage_command, "sam-check")
        self.assertAlmostEqual(ns_chk.balance_tol, 1e-5)
        self.assertTrue(ns_chk.json)

        ns_ui = parser.parse_args(
            ["manage", "ui", "/tmp/proj", "--host", "127.0.0.1", "--port", "8766", "--no-open"]
        )
        self.assertEqual(ns_ui.manage_command, "ui")
        self.assertEqual(ns_ui.port, 8766)
        self.assertTrue(ns_ui.no_open)


class TestManageEndToEndPipeline(unittest.TestCase):
    """Full pipeline: setup -> sam-template -> sam-check -> run -> reports -> resume -> UI."""

    def test_full_cli_and_web_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "synthetic_cge_src"
            proj_dir = root / "project"
            _write_synthetic_cge_source(src_dir)

            # 1. CLI: opengams manage setup
            rc, stdout, stderr = _run_cli(
                [
                    "manage",
                    "setup",
                    str(proj_dir),
                    "--source-dir",
                    str(src_dir),
                    "--country",
                    "GHA",
                    "--start-year",
                    "2015",
                    "--to",
                    "2017",
                    "--scenarios",
                    "none,numtest",
                    "--solver",
                    "auto",
                    "--skip-preflight",
                ]
            )
            self.assertEqual(rc, 0, f"setup failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
            self.assertIn("Initialized MANAGE project", stdout)

            cfg = load_project(proj_dir)
            self.assertEqual(cfg.country, "GHA")
            self.assertEqual(cfg.start_year, 2015)
            self.assertEqual(cfg.end_year, 2017)
            self.assertEqual(cfg.scenarios, ("none", "numtest"))
            self.assertEqual(cfg.manifest_sha256, compute_manifest_sha256(cfg.model_dir))

            # 2. CLI: opengams manage sam-template & sam-check (when openpyxl is installed)
            sam_arg: list[str] = []
            if HAS_OPENPYXL:
                sam_xlsx = proj_dir / "inputs" / "custom_gha_sam.xlsx"
                rc_tpl, out_tpl, err_tpl = _run_cli(
                    [
                        "manage",
                        "sam-template",
                        str(sam_xlsx),
                        "--country",
                        "GHA",
                        "--sectors",
                        "agr,ind,srv",
                    ]
                )
                self.assertEqual(rc_tpl, 0, f"sam-template failed:\n{out_tpl}\n{err_tpl}")
                self.assertTrue(sam_xlsx.is_file())

                rc_chk, out_chk, err_chk = _run_cli(
                    [
                        "manage",
                        "sam-check",
                        str(sam_xlsx),
                        "--balance-tol",
                        "1e-4",
                        "--json",
                    ]
                )
                self.assertEqual(rc_chk, 0, f"sam-check failed:\n{out_chk}\n{err_chk}")
                sam_report = json.loads(out_chk)
                self.assertTrue(sam_report["valid"])
                self.assertEqual(sam_report["country_code"], "GHA")
                sam_arg = ["--sam", str(sam_xlsx)]

                # Also verify sam-check returns exit code 1 on a deliberately imbalanced workbook
                import openpyxl

                bad_xlsx = root / "bad_sam.xlsx"
                wb = openpyxl.load_workbook(sam_xlsx)
                ws = wb["SAM"]
                # Perturb an off-diagonal entry so row and column sums diverge
                ws["C2"].value = float(ws["C2"].value or 0.0) + 25.0
                wb.save(bad_xlsx)
                wb.close()

                rc_bad, out_bad, _ = _run_cli(["manage", "sam-check", str(bad_xlsx), "--json"])
                self.assertEqual(rc_bad, 1)
                bad_report = json.loads(out_bad)
                self.assertFalse(bad_report["valid"])
                self.assertGreater(bad_report["error_count"], 0)

            # 3. CLI: opengams manage run fails without --trust-model (no interactive stdin)
            rc_untrusted, _, err_untrusted = _run_cli(
                [
                    "manage",
                    "run",
                    str(proj_dir),
                    "--skip-preflight",
                ]
            )
            self.assertNotEqual(rc_untrusted, 0)
            self.assertIn("consent", err_untrusted.lower())

            # 4. CLI: opengams manage run with --trust-model executes real miniature CGE
            rc_run, out_run, err_run = _run_cli(
                [
                    "manage",
                    "run",
                    str(proj_dir),
                    *sam_arg,
                    "--trust-model",
                    "--skip-preflight",
                    "--json",
                ]
            )
            self.assertEqual(rc_run, 0, f"manage run failed:\nSTDOUT:\n{out_run}\nSTDERR:\n{err_run}")
            run_payload = json.loads(out_run)
            self.assertEqual(run_payload["status"], "completed")
            self.assertEqual(run_payload["country"], "GHA")
            self.assertEqual(run_payload["to_year"], 2017)
            self.assertEqual(run_payload["scenarios"], ["none", "numtest"])

            run_id = run_payload["run_id"]
            run_dir = Path(run_payload["run_dir"])
            self.assertTrue(run_dir.is_dir())
            self.assertTrue((run_dir / "provenance.json").is_file())
            self.assertTrue((run_dir / "verification.json").is_file())
            self.assertTrue((run_dir / "summary.md").is_file())
            self.assertTrue((run_dir / "summary.html").is_file())

            # Verify automated checks passed on REAL GDX files
            verification = json.loads((run_dir / "verification.json").read_text(encoding="utf-8"))
            self.assertEqual(verification["overall_status"], "PASS")
            checks_by_name = {c["name"]: c for c in verification["checks"]}
            self.assertEqual(checks_by_name["year_solves"]["status"], "pass")
            self.assertEqual(checks_by_name["none_vs_baseline"]["status"], "pass")
            self.assertEqual(checks_by_name["numtest_homogeneity"]["status"], "pass")

            # Verify provenance fields are properly surfaced in summary.md and summary.html
            summary_md = (run_dir / "summary.md").read_text(encoding="utf-8")
            summary_html = (run_dir / "summary.html").read_text(encoding="utf-8")
            self.assertIn("GHA", summary_md)
            self.assertIn(cfg.pinned_commit, summary_md)
            self.assertIn(cfg.manifest_sha256, summary_md)
            self.assertIn("GHA", summary_html)
            self.assertIn(cfg.pinned_commit, summary_html)
            self.assertIn(cfg.manifest_sha256, summary_html)
            self.assertNotIn("MANAGE Run Summary — Unknown", summary_md)

            if HAS_OPENPYXL:
                self.assertTrue((run_dir / "results_summary.xlsx").is_file())
            else:
                self.assertTrue((run_dir / "results_summary_csv").is_dir())

            # Verify trust record persisted for exact manifest hash
            trust_status = check_trust(
                proj_dir,
                pinned_commit=cfg.pinned_commit,
                manifest_sha256=cfg.manifest_sha256,
                model_dir=cfg.model_dir,
            )
            self.assertTrue(trust_status.trusted)

            # 5. CLI: --resume on the completed run skips all completed steps cleanly
            rc_res, out_res, err_res = _run_cli(
                [
                    "manage",
                    "run",
                    str(proj_dir),
                    "--resume",
                    str(run_dir),
                    "--skip-preflight",
                    "--json",
                ]
            )
            self.assertEqual(rc_res, 0, f"resume failed:\nSTDOUT:\n{out_res}\nSTDERR:\n{err_res}")
            resumed_payload = json.loads(out_res)
            self.assertEqual(resumed_payload["run_id"], run_id)
            for step_name in ("data", "baseline", "scenario:none", "scenario:numtest"):
                self.assertTrue(
                    resumed_payload["steps"][step_name]["resumed_from_checkpoint"],
                    f"Expected step {step_name} to resume from checkpoint",
                )

            # Also verify partial resume: mark scenario:numtest pending and re-run --resume
            state_path = run_dir / "state.json"
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            state_data["status"] = "interrupted"
            state_data["steps"]["scenario:numtest"] = {"step": "scenario:numtest", "status": "pending"}
            state_path.write_text(json.dumps(state_data, indent=2), encoding="utf-8")

            rc_part, out_part, err_part = _run_cli(
                [
                    "manage",
                    "run",
                    str(proj_dir),
                    "--resume",
                    str(run_dir),
                    "--skip-preflight",
                    "--json",
                ]
            )
            self.assertEqual(rc_part, 0, f"partial resume failed:\n{out_part}\n{err_part}")
            part_payload = json.loads(out_part)
            self.assertTrue(part_payload["steps"]["baseline"]["resumed_from_checkpoint"])
            self.assertTrue(part_payload["steps"]["scenario:none"]["resumed_from_checkpoint"])
            self.assertFalse(part_payload["steps"]["scenario:numtest"]["resumed_from_checkpoint"])
            self.assertEqual(part_payload["checks"]["overall_status"], "PASS")

            # 6. ManageWebApp inspecting that exact real run folder & downloading artifacts
            app = ManageWebApp(proj_dir)
            server = create_manage_server(proj_dir, host="127.0.0.1", port=0, app=app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"

                # List runs -> sees our real run
                code, body, _ = _http_get(f"{base_url}/api/runs")
                self.assertEqual(code, 200)
                runs_resp = json.loads(body.decode("utf-8"))
                self.assertTrue(runs_resp["ok"])
                run_ids = [r["run_id"] for r in runs_resp["runs"]]
                self.assertIn(run_id, run_ids)

                # Run summary -> real country, pinned_commit, manifest_sha256, PASS badge, checks
                code, body, _ = _http_get(f"{base_url}/api/runs/{run_id}/summary")
                self.assertEqual(code, 200)
                summary_resp = json.loads(body.decode("utf-8"))
                self.assertTrue(summary_resp["ok"])
                summary = summary_resp["summary"]
                self.assertEqual(summary["run_id"], run_id)
                self.assertEqual(summary["badge"], "PASS")
                self.assertEqual(summary["country"], "GHA")
                self.assertEqual(summary["to_year"], 2017)
                self.assertEqual(summary["pinned_commit"], cfg.pinned_commit)
                self.assertEqual(summary["manifest_sha256"], cfg.manifest_sha256)
                self.assertIsNotNone(summary["elapsed_seconds"])
                self.assertIn("summary.html", summary["artifacts"])
                self.assertIn("provenance.json", summary["artifacts"])
                self.assertIn("verification.json", summary["artifacts"])

                # Download summary.html and verify exact bytes match disk
                code, html_bytes, headers = _http_get(
                    f"{base_url}/api/runs/{run_id}/download/summary.html"
                )
                self.assertEqual(code, 200)
                self.assertEqual(html_bytes, (run_dir / "summary.html").read_bytes())
                self.assertIn("text/html", headers.get("Content-Type", ""))

                # Download results_summary.xlsx when openpyxl is installed
                if HAS_OPENPYXL:
                    self.assertTrue(summary["has_excel"])
                    self.assertIn("results_summary.xlsx", summary["artifacts"])
                    code, xlsx_bytes, xheaders = _http_get(
                        f"{base_url}/api/runs/{run_id}/download/results_summary.xlsx"
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(xlsx_bytes, (run_dir / "results_summary.xlsx").read_bytes())
                    self.assertTrue(xlsx_bytes.startswith(b"PK\x03\x04"))
                    self.assertIn(
                        "spreadsheetml.sheet",
                        xheaders.get("Content-Type", ""),
                    )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
