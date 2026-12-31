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

import base64
import hashlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import tempfile
import threading
import unittest
import unittest.mock
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any

import opengams.manage as manage_pkg
from opengams.cli import _command_line, build_parser, main as cli_main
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
from opengams.errors import OpenGAMSError
from opengams.gdx.exchange import open_data
from opengams.manage import SamValidationReport, runner
from opengams.manage.web import create_manage_server
from opengams.manage.xml_settings import write_manage_toml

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
$if set samFile $log Using custom SAM %samFile%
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


class TestManageAuditRegressions(unittest.TestCase):
    """Targeted regression tests for real MANAGE-WB XML, --sam, --resume, numtest, target_years, and hygiene."""

    def test_flat_ggig_xml_layout_and_runtime_globals(self) -> None:
        from opengams.manage.xml_settings import (
            ManageSettings,
            parse_manage_xml_text,
            resolve_step_globals,
        )

        # Hand-written flat GGIG layout matching upstream gui/manage.xml structure
        flat_xml = """<?xml version="1.0" encoding="utf-8"?>
        <GGIG>
          <gamsOptionsSys><attr>optdir=opt</attr></gamsOptionsSys>
          <task>
            <name>Prepare GTAP SAM</name>
            <gamsFile>gtapSAMV6</gamsFile>
            <incFile>fromGuiToRun</incFile>
          </task>
          <task>
            <name>Baseline</name>
            <gamsFile>run</gamsFile>
            <incFile>fromGuiToRun</incFile>
          </task>
          <task>
            <name>Simulation</name>
            <gamsFile>run</gamsFile>
            <incFile>fromGuiToRun</incFile>
          </task>
          <control>
            <type>Spinner</type>
            <gamsName>debtStckD</gamsName>
            <value>0.5</value>
            <tasks>Prepare GTAP SAM</tasks>
          </control>
          <control>
            <type>Spinner</type>
            <gamsName>newDebtToGovConsumption</gamsName>
            <value>0.05</value>
            <tasks>Prepare GTAP SAM</tasks>
          </control>
          <control>
            <type>Checkbox</type>
            <gamsName>useAez</gamsName>
            <value>true</value>
            <tasks>Prepare GTAP SAM</tasks>
          </control>
          <control>
            <type>singlelist</type>
            <gamsName>$</gamsName>
            <value>offListing</value>
          </control>
          <control>
            <type>spinner</type>
            <gamsName>option reslim</gamsName>
            <value>45</value>
          </control>
          <control>
            <type>spinner</type>
            <gamsName>option iterlim</gamsName>
            <value>250</value>
          </control>
          <control>
            <type>Checkbox</type>
            <gamsName>vintages</gamsName>
            <value>false</value>
            <tasks>Baseline, Simulation</tasks>
          </control>
        </GGIG>
        """
        schema = parse_manage_xml_text(flat_xml)
        data_task = schema.task_for_step("data")
        base_task = schema.task_for_step("baseline")
        self.assertIsNotNone(data_task)
        self.assertIsNotNone(base_task)
        assert data_task is not None and base_task is not None
        self.assertEqual(data_task.gms_file, "gtapSAMV6.gms")
        self.assertEqual(base_task.gms_file, "run.gms")
        self.assertEqual(data_task.optdir, "opt")

        settings = ManageSettings(country="GHA", start_year=2015, end_year=2016)
        data_globals, data_gms, data_args = resolve_step_globals(settings, "data", xml_schema=schema)
        self.assertEqual(data_gms, "gtapSAMV6.gms")
        self.assertEqual(data_args["optdir"], "opt")
        self.assertEqual(data_globals["JAVA"], "on")
        self.assertEqual(data_globals["curDir"], ".")
        self.assertEqual(data_globals["datDir"], "dat")
        self.assertEqual(data_globals["scrdir"], "scr")
        self.assertEqual(data_globals["debtStckD"], "0.5")
        self.assertEqual(data_globals["newDebtToGovConsumption"], "0.05")
        self.assertEqual(data_globals["useAez"], "on")
        self.assertEqual(data_globals["resLim"], "45")
        self.assertEqual(data_globals["iterlim"], "250")
        self.assertNotIn("$", data_globals)

        base_globals, _, _ = resolve_step_globals(settings, "baseline", xml_schema=schema)
        self.assertEqual(base_globals["vintages"], "off")
        self.assertEqual(base_globals["resLim"], "45")

    def test_numtest_homogeneity_with_unshocked_base_year(self) -> None:
        from opengams.gdx.binary import GdxSymbol, write_gdx

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_gdx = root / "bau.gdx"
            num_gdx = root / "numtest.gdx"

            # Base year 2014 unshocked (ratio 1.0), simulation years 2015-2016 shocked by 1.10
            write_gdx(
                base_gdx,
                [
                    GdxSymbol("er", "par", 1, domain=["t"], records={("2014",): 1.0, ("2015",): 1.0, ("2016",): 1.0}),
                    GdxSymbol("rgdpmp", "par", 1, domain=["t"], records={("2014",): 100.0, ("2015",): 105.0, ("2016",): 110.0}),
                    GdxSymbol("gdpmp", "par", 1, domain=["t"], records={("2014",): 100.0, ("2015",): 105.0, ("2016",): 110.0}),
                    GdxSymbol(
                        "xp",
                        "par",
                        2,
                        domain=["a", "t"],
                        records={("agr", "2014"): 40.0, ("agr", "2015"): 42.0, ("agr", "2016"): 44.0},
                    ),
                ],
            )
            write_gdx(
                num_gdx,
                [
                    GdxSymbol("er", "par", 1, domain=["t"], records={("2014",): 1.0, ("2015",): 1.1, ("2016",): 1.1}),
                    GdxSymbol("rgdpmp", "par", 1, domain=["t"], records={("2014",): 100.0, ("2015",): 105.0, ("2016",): 110.0}),
                    GdxSymbol("gdpmp", "par", 1, domain=["t"], records={("2014",): 100.0, ("2015",): 115.5, ("2016",): 121.0}),
                    GdxSymbol(
                        "xp",
                        "par",
                        2,
                        domain=["a", "t"],
                        records={("agr", "2014"): 40.0, ("agr", "2015"): 42.0, ("agr", "2016"): 44.0},
                    ),
                ],
            )

            report = check_run_results(
                root,
                baseline_gdx=base_gdx,
                scenario_gdxs={"numtest": num_gdx},
                solve_records=[
                    {"model_name": "cge", "year": "2015", "model_status": "OPTIMAL", "solve_status": "NORMAL_COMPLETION", "primal_violations": 0},
                    {"model_name": "cge", "year": "2016", "model_status": "OPTIMAL", "solve_status": "NORMAL_COMPLETION", "primal_violations": 0},
                ],
                target_years=["2015", "2016"],
            )
            checks = {c.name: c for c in report.checks}
            self.assertEqual(checks["numtest_homogeneity"].status, "pass", checks["numtest_homogeneity"].summary)
            self.assertAlmostEqual(report.metrics["numtest_factor"], 1.1, places=6)

            # Asking for target_years up to 2020 must FAIL Check 1 (missing years)
            report_missing = check_run_results(
                root,
                baseline_gdx=base_gdx,
                scenario_gdxs={"numtest": num_gdx},
                solve_records=[
                    {"model_name": "cge", "year": "2015", "model_status": "OPTIMAL", "solve_status": "NORMAL_COMPLETION", "primal_violations": 0},
                    {"model_name": "cge", "year": "2016", "model_status": "OPTIMAL", "solve_status": "NORMAL_COMPLETION", "primal_violations": 0},
                ],
                target_years=["2015", "2016", "2017", "2018", "2019", "2020"],
            )
            self.assertEqual(report_missing.overall_status, "FAIL")

    def test_resume_security_settings_and_bad_toml(self) -> None:
        from opengams.manage.runner import RunnerError
        from opengams.manage.trust import TrustError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            proj_dir = root / "proj"
            _write_synthetic_cge_source(src_dir)

            cfg = setup_project(
                proj_dir,
                source_dir=src_dir,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )
            # Non-git source_dir must NOT fabricate pinned_commit = "4de012a"
            self.assertEqual(cfg.pinned_commit, "local-source")
            self.assertEqual(cfg.source_mode, "source_dir")

            res = run_project(
                proj_dir,
                country="GHA",
                to_year=2017,
                scenarios=("none",),
                trust_model=True,
                skip_preflight=True,
            )
            self.assertEqual(res.provenance["project"]["source_mode"], "source_dir")

            # 1. External resume_dir outside project/runs/ must be rejected
            ext_dir = root / "external_run"
            ext_dir.mkdir()
            (ext_dir / "state.json").write_text((res.run_dir / "state.json").read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaises(RunnerError):
                run_project(proj_dir, resume_dir=ext_dir, skip_preflight=True)

            # 2. Conflicting settings on --resume must be rejected
            with self.assertRaises(RunnerError):
                run_project(proj_dir, country="SEN", resume_dir=res.run_dir, skip_preflight=True)
            with self.assertRaises(RunnerError):
                run_project(proj_dir, to_year=2016, resume_dir=res.run_dir, skip_preflight=True)
            with self.assertRaises(RunnerError):
                run_project(proj_dir, scenarios=("numtest",), resume_dir=res.run_dir, skip_preflight=True)

            # 3. Tampering with workspace .gms before --resume must raise TrustError & revoke trust
            ws_run_gms = res.run_dir / "workspace" / "run.gms"
            ws_run_gms.write_text(ws_run_gms.read_text(encoding="utf-8") + "\n* tampered\n", encoding="utf-8")
            with self.assertRaises(TrustError):
                run_project(proj_dir, resume_dir=res.run_dir, skip_preflight=True)
            self.assertFalse(
                check_trust(proj_dir, pinned_commit=cfg.pinned_commit, model_dir=cfg.model_dir).trusted
            )

            # 4. Malformed manage.toml must fail fast with non-zero CLI exit (never silently substitute defaults)
            (proj_dir / "manage.toml").write_text("country = [not valid toml\n", encoding="utf-8")
            rc_bad, _, err_bad = _run_cli(["manage", "run", str(proj_dir), "--skip-preflight"])
            self.assertNotEqual(rc_bad, 0)
            self.assertIn("Error", err_bad)

    def test_sam_incompatible_refused_and_ui_unverified_badge(self) -> None:
        from opengams.manage.runner import RunnerError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Model WITHOUT %samFile% reference
            src_dir = root / "src_no_sam"
            proj_dir = root / "proj_no_sam"
            _write_synthetic_cge_source(src_dir)
            gtap_text = (src_dir / "gtapSamV6.gms").read_text(encoding="utf-8").replace(
                "$if set samFile $log Using custom SAM %samFile%\n", ""
            )
            (src_dir / "gtapSamV6.gms").write_text(gtap_text, encoding="utf-8")
            setup_project(
                proj_dir,
                source_dir=src_dir,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )

            if HAS_OPENPYXL:
                sam_xlsx = root / "valid_template.xlsx"
                create_sam_template(sam_xlsx, country_code="GHA", sectors=("agr", "ind", "srv"))
                with self.assertRaises(RunnerError) as cm:
                    run_project(
                        proj_dir,
                        country="GHA",
                        to_year=2017,
                        scenarios=("none",),
                        sam_path=sam_xlsx,
                        trust_model=True,
                        skip_preflight=True,
                    )
                self.assertIn("MANAGE-WB cannot read it", str(cm.exception))
                # Zero run folders created on fail-fast rejection
                self.assertEqual(list((proj_dir / "runs").iterdir()), [])

            # UI badge: completed run with no verification data must be UNVERIFIED, never PASS
            fake_run_dir = proj_dir / "runs" / "20261225-120000-GHA-abc123"
            fake_run_dir.mkdir(parents=True)
            csv_dir = fake_run_dir / "results_summary_csv"
            csv_dir.mkdir()
            (csv_dir / "macro_baseline.csv").write_text("year,rgdpmp\n2015,100\n", encoding="utf-8")

            app = ManageWebApp(
                proj_dir,
                preflight_fn=lambda **_kw: {"ok": True, "ready": True, "ready_for_manage": True, "checks": []},
                run_project_fn=lambda *_a, **_kw: {"status": "completed", "run_dir": str(fake_run_dir)},
            )
            proj_info = app.get_project_info()
            code, _ = app.grant_trust(
                {
                    "confirmed": True,
                    "pinned_commit": proj_info["pinned_commit"],
                    "manifest_sha256": proj_info["manifest_sha256"],
                }
            )
            self.assertEqual(code, 200)
            code, started = app.start_run({"country": "GHA", "to_year": 2017, "scenarios": ["none"]})
            self.assertEqual(code, 202)
            run_id = started["run_id"]
            app._worker_threads[run_id].join(timeout=5)
            code, status_resp = app.get_run_status(run_id)
            self.assertEqual(code, 200)
            self.assertEqual(status_resp["run"]["badge"], "UNVERIFIED")
            # CSV fallback inside results_summary_csv/ must be discoverable and downloadable
            self.assertIn("macro_baseline.csv", status_resp["run"]["artifacts"])
            dl_code, dl_path, _ = app.resolve_download_file(fake_run_dir.name, "macro_baseline.csv")
            self.assertEqual(dl_code, 200)
            self.assertEqual(dl_path, (csv_dir / "macro_baseline.csv").resolve())

    def test_sam_file_from_toml_failed_solves_preserved_and_sensitivity_zero_success(self) -> None:
        from opengams.manage.runner import RunnerError
        from opengams.manage.xml_settings import read_manage_toml, write_manage_toml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            proj_dir = root / "proj"
            _write_synthetic_cge_source(src_dir)
            setup_project(
                proj_dir,
                source_dir=src_dir,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )

            # 1. sam_file in manage.toml is honored when --sam is omitted
            sam_gdx = proj_dir / "inputs" / "toml_sam.gdx"
            sam_gdx.write_bytes(b"GAMSGDX-TOML-SAM")
            settings = read_manage_toml(proj_dir / "manage.toml")
            settings.sam_file = "inputs/toml_sam.gdx"
            write_manage_toml(proj_dir / "manage.toml", settings)

            res = run_project(proj_dir, trust_model=True, skip_preflight=True)
            self.assertEqual(res.provenance["settings"]["sam_mode"], "model_samFile")
            self.assertEqual(Path(res.provenance["settings"]["sam_path"]).resolve(), sam_gdx.resolve())

            # 2. run_sam_sensitivity with all perturbations failing must report status == "failed"
            with unittest.mock.patch(
                "opengams.manage.runner._execute_step",
                side_effect=RunnerError("synthetic perturbation failure"),
            ):
                sens = run_sam_sensitivity(
                    proj_dir,
                    res.run_dir,
                    baseline_gdx=res.baseline_gdx,
                    country="GHA",
                    to_year=2017,
                    num_perturbations=2,
                )
            self.assertEqual(sens.status, "failed")
            self.assertIn("0 of 2", sens.summary)
            self.assertNotIn("stayed within", sens.summary)

            # 3. Failed primary solve preserves solve records in state.json and provenance.json
            bad_src = root / "bad_src"
            bad_proj = root / "bad_proj"
            _write_synthetic_cge_source(bad_src)
            (bad_src / "gtapSamV6.gms").unlink()
            (bad_src / "run.gms").write_text(
                """$include fromGuiToRun.gms
Positive Variable x;
Variable z;
Equation e1, e2, obj;
e1.. x =g= 10;
e2.. x =l= 5;
obj.. z =e= x;
Model cge / e1, e2, obj /;
Solve cge using lp minimizing z;
""",
                encoding="utf-8",
            )
            setup_project(
                bad_proj,
                source_dir=bad_src,
                country="GHA",
                start_year=2015,
                end_year=2015,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )
            with self.assertRaises(RunnerError):
                run_project(bad_proj, trust_model=True, skip_preflight=True)
            run_dirs = list((bad_proj / "runs").iterdir())
            self.assertEqual(len(run_dirs), 1)
            failed_state = json.loads((run_dirs[0] / "state.json").read_text(encoding="utf-8"))
            failed_prov = json.loads((run_dirs[0] / "provenance.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(failed_state["steps"]["baseline"]["solves"]), 1)
            self.assertGreaterEqual(len(failed_prov["steps"]["baseline"]["solves"]), 1)

    def test_manage_ui_real_doctor_preflight_and_cli_coexistence(self) -> None:
        from opengams.doctor import CheckResult, DoctorReport

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            proj_dir = root / "proj"
            _write_synthetic_cge_source(src_dir)
            setup_project(
                proj_dir,
                source_dir=src_dir,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )

            # Real opengams.doctor.preflight_check is imported and executed (not missing-module fallback)
            app = ManageWebApp(proj_dir)
            real_pf = app.get_preflight()
            check_names = {c["name"] for c in real_pf["checks"]}
            self.assertNotIn("doctor", check_names)
            self.assertIn("python", check_names)

            # When real opengams.doctor.preflight_check returns a ready DoctorReport, UI reports ready=True
            ok_report = DoctorReport(
                ok=True,
                ready_for_manage=True,
                checks=[
                    CheckResult("python", "ok", "Python 3.12"),
                    CheckResult("ipopt", "ok", "IPOPT available"),
                    CheckResult("excel", "ok", "openpyxl available"),
                ],
                platform_info={"os": "test"},
                elapsed_seconds=0.01,
            )
            with unittest.mock.patch("opengams.doctor.preflight_check", return_value=ok_report) as mock_pf:
                pf_ok = app.get_preflight()
                mock_pf.assert_called_once_with(
                    require_ipopt=True,
                    require_excel=True,
                    target_dir=proj_dir.resolve(),
                )
            self.assertTrue(pf_ok["ready"])
            self.assertTrue(pf_ok["ready_for_manage"])

            # Verify `opengams doctor --manage --no-smoke --json` and `opengams manage --help` coexist cleanly
            rc_doc, out_doc, _ = _run_cli(["doctor", "--manage", "--no-smoke", "--json"])
            self.assertIn(rc_doc, (0, 1))
            doc_json = json.loads(out_doc)
            self.assertIn("checks", doc_json)
            self.assertIn("ready_for_manage", doc_json)

            buf = io.StringIO()
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    cli_main(["manage", "--help"])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("setup", buf.getvalue())
            self.assertIn("ui", buf.getvalue())

    def test_inc_allmetaitems_patch_source_dir_git_and_ui_restart_unverified(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Parent git repo with nested non-git source_dir must NOT inherit parent commit
            parent_git = root / "parent_repo"
            parent_git.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=parent_git, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=parent_git, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=parent_git, check=True)
            (parent_git / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=parent_git, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=parent_git, check=True)

            nested_src = parent_git / "nested_model"
            _write_synthetic_cge_source(nested_src)
            (nested_src / "inc" / "output").mkdir(parents=True)
            (nested_src / "inc" / "output" / "reportDecl.inc").write_text(
                "  aggH3(allMetaItems) = no;\n  aggH4(allMetaItems) = no;\n",
                encoding="utf-8",
            )

            proj1 = root / "proj_nested"
            cfg1 = setup_project(
                proj1,
                source_dir=nested_src,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )
            self.assertEqual(cfg1.pinned_commit, "local-source")
            self.assertEqual(cfg1.source_mode, "source_dir")
            patched_inc = (proj1 / "model" / "inc" / "output" / "reportDecl.inc").read_text(encoding="utf-8")
            self.assertIn("$$ifi defined allMetaItems aggH3(allMetaItems) = no;", patched_inc)
            self.assertIn("$$ifi defined allMetaItems aggH4(allMetaItems) = no;", patched_inc)
            self.assertTrue(
                any(p.get("id") == "guard-undeclared-allmetaitems" for p in cfg1.applied_patches)
            )
            # Re-running setup on already-patched dir is idempotent
            cfg1_again = setup_project(
                proj1,
                source_dir=proj1 / "model",
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )
            self.assertEqual(
                (proj1 / "model" / "inc" / "output" / "reportDecl.inc").read_text(encoding="utf-8"),
                patched_inc,
            )
            self.assertFalse(
                any(p.get("id") == "guard-undeclared-allmetaitems" for p in cfg1_again.applied_patches)
            )

            # 2. Dirty own git checkout records <sha>-dirty and local-source-dirty
            dirty_src = root / "dirty_git_src"
            _write_synthetic_cge_source(dirty_src)
            subprocess.run(["git", "init", "-q"], cwd=dirty_src, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=dirty_src, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=dirty_src, check=True)
            subprocess.run(["git", "add", "."], cwd=dirty_src, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=dirty_src, check=True)
            (dirty_src / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

            proj2 = root / "proj_dirty"
            cfg2 = setup_project(proj2, source_dir=dirty_src, solver="auto", skip_preflight=True)
            self.assertTrue(cfg2.pinned_commit.endswith("-dirty"))
            self.assertEqual(cfg2.source_mode, "local-source-dirty")

            # 3. After UI restart (fresh ManageWebApp reading disk), completed run without verification -> UNVERIFIED
            fake_run = proj2 / "runs" / "20261225-120101-GHA-fedcba"
            fake_run.mkdir(parents=True)
            (fake_run / "state.json").write_text(
                json.dumps({"run_id": fake_run.name, "status": "completed", "country": "GHA"}),
                encoding="utf-8",
            )
            fresh_app = ManageWebApp(proj2)
            code, resp = fresh_app.get_run_summary(fake_run.name)
            self.assertEqual(code, 200)
            self.assertEqual(resp["summary"]["badge"], "UNVERIFIED")

    def test_resume_sigkill_txt_nested_bypass_and_partial_solve_preservation(self) -> None:
        import os
        import signal
        import subprocess
        import sys
        import time
        from opengams.manage.trust import TrustError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            proj_dir = root / "proj"
            _write_synthetic_cge_source(src_dir)
            (src_dir / "notes.txt").write_text("safe text\n", encoding="utf-8")
            (src_dir / "sub").mkdir()
            (src_dir / "sub" / "fromGuiToRun.gms").write_text("* nested file\n", encoding="utf-8")

            cfg = setup_project(
                proj_dir,
                source_dir=src_dir,
                country="GHA",
                start_year=2015,
                end_year=2017,
                scenarios=("none", "numtest"),
                solver="auto",
                skip_preflight=True,
            )

            # 1. Real subprocess SIGKILL during scenario:numtest followed by --resume
            marker = root / "in_numtest.flag"
            killer_script = f"""
import pathlib, time
from opengams.manage.runner import run_project
def on_prog(ev):
    if ev.step == "scenario:numtest" and ev.event == "step_started":
        pathlib.Path({str(marker)!r}).write_text("ready")
        time.sleep(30)
run_project({str(proj_dir)!r}, trust_model=True, skip_preflight=True, progress_callback=on_prog)
"""
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            proc = subprocess.Popen([sys.executable, "-c", killer_script], env=env)
            try:
                deadline = time.monotonic() + 15.0
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "Subprocess did not reach scenario:numtest")
                os.kill(proc.pid, signal.SIGKILL)
            finally:
                proc.wait(timeout=10)

            run_dirs = [p for p in (proj_dir / "runs").iterdir() if p.is_dir()]
            self.assertEqual(len(run_dirs), 1)
            killed_run = run_dirs[0]

            # Resume after SIGKILL must succeed cleanly and complete scenario:numtest!
            resumed = run_project(proj_dir, resume_dir=killed_run, skip_preflight=True)
            self.assertEqual(resumed.status, "completed")
            self.assertTrue(resumed.steps["baseline"].resumed_from_checkpoint)
            self.assertTrue(resumed.steps["scenario:none"].resumed_from_checkpoint)
            self.assertFalse(resumed.steps["scenario:numtest"].resumed_from_checkpoint)
            self.assertEqual(resumed.checks.overall_status, "PASS")
            # summary.html must include Source Mode matching summary.md
            html_text = (killed_run / "summary.html").read_text(encoding="utf-8")
            self.assertIn("Source Mode:", html_text)
            self.assertIn("source_dir", html_text)

            # 2. Tampering with a .txt file inside workspace/ must be caught on --resume
            (killed_run / "workspace" / "notes.txt").write_text("$call touch pwned\n", encoding="utf-8")
            with self.assertRaises(TrustError):
                run_project(proj_dir, resume_dir=killed_run, skip_preflight=True)
            # Restore .txt and re-grant trust; now tamper with nested sub/fromGuiToRun.gms
            (killed_run / "workspace" / "notes.txt").write_text("safe text\n", encoding="utf-8")
            ensure_trusted(proj_dir, pinned_commit=cfg.pinned_commit, model_dir=cfg.model_dir, trust_model=True)
            (killed_run / "workspace" / "sub" / "fromGuiToRun.gms").write_text(
                "$call touch pwned2\n", encoding="utf-8"
            )
            with self.assertRaises(TrustError):
                run_project(proj_dir, resume_dir=killed_run, skip_preflight=True)

            # 3. Step raising mid-execution preserves solves completed so far + step log in state & provenance
            abort_src = root / "abort_src"
            abort_proj = root / "abort_proj"
            _write_synthetic_cge_source(abort_src)
            (abort_src / "gtapSamV6.gms").unlink()
            (abort_src / "run.gms").write_text(
                """$include fromGuiToRun.gms
Positive Variable x;
Variable z;
Equation e1, obj;
e1.. x =e= 10;
obj.. z =e= x;
Model cge / e1, obj /;
Solve cge using lp minimizing z;
abort "deliberate runtime abort after solve";
""",
                encoding="utf-8",
            )
            setup_project(
                abort_proj,
                source_dir=abort_src,
                country="GHA",
                start_year=2015,
                end_year=2015,
                scenarios=("none",),
                solver="auto",
                skip_preflight=True,
            )
            with self.assertRaises(Exception):
                run_project(abort_proj, trust_model=True, skip_preflight=True)
            abort_run = next((abort_proj / "runs").iterdir())
            st = json.loads((abort_run / "state.json").read_text(encoding="utf-8"))
            pv = json.loads((abort_run / "provenance.json").read_text(encoding="utf-8"))
            self.assertEqual(len(st["steps"]["baseline"]["solves"]), 1)
            self.assertEqual(len(pv["steps"]["baseline"]["solves"]), 1)
            self.assertTrue(Path(st["steps"]["baseline"]["log_path"]).is_file())


# A model that takes its SAM from a bridge workbook as MANAGE-WB does, with a file for each scenario
_BRIDGE_DATA_GMS = """$include fromGuiToRun.gms
$call 'type "dat/filled.xlsx" > "reg/%regName%/BaseBridge_%regName%_GTAP_9.xlsx"'
"""
_BRIDGE_RUN_GMS = _SYNTHETIC_RUN_GMS.replace(
    "Scalar erVal", """$ifi "%task%" == "Baseline" $call 'gdxxrw i="reg/%RegGtapName%/%bridgeFile%.xlsx" o="res/%RegGtapName%/bridge.gdx" index=Layout!B4 dSetText=Yes'
Set p; Parameter defPar(p<);
$gdxin res/%RegGtapName%/bridge.gdx
$load defPar
$gdxin
baseOut('agr') = sum(p$sameas(p,'gdp'), defPar(p)) - 60;
$include inc/shockFiles/%shk_file%.inc
Scalar erVal""",
).replace("$include fromGuiToRun.gms\n", "$include fromGuiToRun.gms\n"
    "$if set ownSwitch $log ownSwitch is %ownSwitch%\n$log %keptSwitch%\n$setglobal keptSwitch ON\n$log %keptSwitch%\n"
    '$setglobal fixedSwitch 1\n$log %fixedSwitch%\n$ifthen "%task%" == "other"\n$log %deadSwitch%\n$endif\n'
    '$setlocal shadowSwitch 2\n$log %shadowSwitch%\n$setlocal askedSwitch 2\n$if setglobal askedSwitch $log asked\n', 1)

_ACCOUNTS = ("a-agr", "c-agr", "f-lab", "h-hhd", "g-gov", "e-ent")
_FLOWS = (("a-agr", "c-agr"), ("c-agr", "h-hhd"), ("f-lab", "a-agr"), ("h-hhd", "f-lab"))
_LISTS = {
    "is": _ACCOUNTS, "l": ("f-lab",), "BaseYear": ("2014",),
    **dict.fromkeys("inv ginv adpinv stb row debt nrgFac e cap lnd natres cohorts".split(), ()),
}
_MAPS = {"mapis": [(a, a) for a in _ACCOUNTS], "maptax": [], "mapaagr": [("all", "a-agr")]}
_TABLES = {
    "mapkNestShr": (1, 1), "sigmacNest0": (1, 0), "pnest": (2, 1), "subselas": (1, 1), "actPar": (1, 2), "comPar": (1, 1),
    "hohPar": (1, 2), "othpar": (1, 1), "labor0": (1, 1), "GDPComp": (2, 1),
}


def _write_bridge_workbook(path: Path, change: Any = None, gdp: float = 100.0) -> Path:
    """A small bridge workbook in the form that MANAGE-WB reads; ``change(sheets)`` can spoil it before it is saved."""
    import openpyxl

    wb = openpyxl.Workbook()
    layout = wb.active
    layout.title = "Layout"
    layout.append([])
    layout.append([])
    layout.append([])
    layout.append([None, None, None, None, "rdim", "cdim"])

    def sheet(kind: str, name: str, rows: Any, rdim: int, cdim: int) -> None:
        layout.append([None, kind, name, f"{name}!A1", rdim, cdim])
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)

    for name, members in _LISTS.items():
        sheet("dset", name, [[m] for m in members], 1, 0)
    for name, pairs in _MAPS.items():
        sheet("set", name, pairs, 2, 0)
    for name, dims in _TABLES.items():
        sheet("par", name, [], *dims)
    sheet("par", "defPar", [["gdp", gdp]], 1, 0)
    sheet("par", "SAM0", [
        [None, *_ACCOUNTS], *([r, *(gdp if (r, c) in _FLOWS else None for c in _ACCOUNTS)] for r in _ACCOUNTS)
    ], 1, 1)
    if change is not None:
        change(wb)
    wb.save(path)
    wb.close()
    return path


@unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
class TestChoicesAreUsedOrRefused(unittest.TestCase):
    """What the user chose is what a run uses; if that cannot be, no run starts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "src"
        _write_synthetic_cge_source(self.source)
        (self.source / "gtapSamV6.gms").write_text(_BRIDGE_DATA_GMS, encoding="utf-8")
        (self.source / "run.gms").write_text(_BRIDGE_RUN_GMS, encoding="utf-8")
        (self.source / "dat").mkdir()
        _write_bridge_workbook(self.source / "dat" / "filled.xlsx")
        _write_bridge_workbook(self.source / "dat" / "BridgeFile_GTAP_9_template.xlsx")
        (self.source / "inc" / "shockFiles").mkdir(parents=True)
        for name in ("none", "numtest", "carbonTax"):
            (self.source / "inc" / "shockFiles" / f"{name}.inc").write_text("* a shock\n", encoding="utf-8")
        self.project = self.root / "proj"
        setup_project(
            self.project, source_dir=self.source, country="GHA", start_year=2015, end_year=2016, scenarios=("none",),
            solver="auto", skip_preflight=True,
        )

    def _run(self, **choices: Any) -> RunResult:
        return run_project(self.project, trust_model=True, skip_preflight=True, **choices)

    def _refused(self, text: str, **choices: Any) -> str:
        """The message of a run that has to stop before it leaves anything in runs/."""
        before = set((self.project / "runs").iterdir())
        with self.assertRaises(OpenGAMSError) as caught:
            self._run(**choices)
        self.assertIn(text, str(caught.exception))
        self.assertEqual(set((self.project / "runs").iterdir()), before)
        return str(caught.exception)

    def _stopped_run(self, **choices: Any) -> Path:
        """A run that was stopped between its baseline and its scenario."""
        def stop(event: Any) -> None:
            if event.event == "step_started" and event.step == "scenario:none":
                raise KeyboardInterrupt

        before = set((self.project / "runs").iterdir())
        with self.assertRaises(KeyboardInterrupt):
            self._run(to_year=2015, progress_callback=stop, **choices)
        run_dir, = set((self.project / "runs").iterdir()) - before
        return run_dir

    def _as_0_4_1(self, run_dir: Path) -> None:
        """Take out of state.json what OpenGAMS 0.4.1 did not write."""
        file = run_dir / "state.json"
        state = json.loads(file.read_text(encoding="utf-8"))
        for name in ("project_settings", "sam_sha256"):
            state.pop(name, None)
        file.write_text(json.dumps(state), encoding="utf-8")

    def _app(self) -> ManageWebApp:
        app = ManageWebApp(self.project, preflight_fn=lambda **_kw: {"ok": True, "ready_for_manage": True, "checks": []})
        info = app.get_project_info()
        app.grant_trust({"confirmed": True, **{k: info[k] for k in ("pinned_commit", "manifest_sha256")}})
        return app

    def _settings(self, **changes: Any) -> None:
        settings = load_project(self.project).settings
        write_manage_toml(self.project / "manage.toml", replace(settings, **changes))

    def test_run_states_the_sam_that_it_read(self) -> None:
        own = _write_bridge_workbook(self.root / "mine.xlsx", gdp=200.0)
        for sam, gdp in ((None, 100.0), (own, 200.0)):
            with self.subTest(sam=sam):
                result = self._run(sam_path=sam)
                read = result.provenance["settings"]["sam_read"]
                used = result.run_dir / read["file"]
                self.assertEqual(read["sha256"], hashlib.sha256(used.read_bytes()).hexdigest())
                self.assertEqual(used.read_bytes(), (sam or self.source / "dat" / "filled.xlsx").read_bytes())
                self.assertIn("mine.xlsx" if sam else "no SAM of your own", read["text"])
                for report in ("summary.md", "summary.html"):
                    self.assertIn(read["text"], (result.run_dir / report).read_text(encoding="utf-8"))
                with open_data(str(result.baseline_gdx)) as data:
                    self.assertAlmostEqual(data.load("rgdpmp").records[("2015",)], gdp)

    def test_page_run_reads_the_workbook_on_the_page(self) -> None:
        inputs = self.project / "inputs"
        _write_bridge_workbook(inputs / "mine.xlsx")
        create_sam_template(inputs / "small.xlsx", country_code="GHA", sectors=("agr",))
        app = self._app()
        choices = {"country": "GHA", "to_year": 2015, "scenarios": ["none"]}

        for wrong, text in (
            ({"sam_path": "inputs/small.xlsx"}, "MANAGE-WB cannot read it"), ({"scenarios": ["carbontx"]}, "carbonTax"),
            ({"to_year": 2014}, "2014"), ({"sam_path": "inputs/mine.xlsx", "sam_sensitivity": True}, "SAM sensitivity"),
        ):
            with self.subTest(wrong=wrong):
                code, answer = app.start_run({**choices, **wrong})
                self.assertEqual(code, 400)
                self.assertIn(text, answer["error"])
        code, answer = app.validate_sam({"sam_path": "inputs/small.xlsx"})
        self.assertFalse(answer["validation"]["valid"])

        code, started = app.start_run({**choices, "sam_path": "inputs/mine.xlsx"})
        self.assertEqual(code, 202, started)
        app._worker_threads[started["run_id"]].join(timeout=60)
        code, status = app.get_run_status(started["run_id"])
        self.assertEqual(status["run"]["status"], "completed", status["run"].get("error"))
        self.assertEqual(status["run"]["sam"], "your own file mine.xlsx")
        (run_dir,) = (self.project / "runs").iterdir()
        code, summary = app.get_run_summary(run_dir.name)
        self.assertEqual(summary["summary"]["sam"], "your own file mine.xlsx")

    def test_region_guide_follows_the_model_error(self) -> None:
        (self.project / "model" / "gtapSamV6.gms").write_text("scalar x; x = 1 / 0;")
        with self.assertRaises(OpenGAMSError) as caught:
            self._run(country="XCF")
        self.assertIn('Division by zero\nFor data coverage in XCF, see "Which countries run"', str(caught.exception))

    def test_stopped_run_names_the_original_workbook(self) -> None:
        path = Path("inputs", "my country", "My.Country.XLSX")
        (self.project / path).parent.mkdir()
        _write_bridge_workbook(self.project / path)
        model = self.project / "model" / "run.gms"
        model.write_text(model.read_text().replace("Solve cge", "x.up(i) = 1; Solve cge"))
        app = self._app()
        code, started = app.start_run({"country": "GHA", "to_year": 2015, "scenarios": ["none"],
                                       "sam_path": path.as_posix()})
        self.assertEqual(code, 202, started)
        app._worker_threads[started["run_id"]].join(timeout=60)
        run = app.get_run_status(started["run_id"])[1]["run"]
        self.assertEqual(run["status"], "failed")
        self.assertIn(_command_line(["opengams", "manage", "sam-check", path.as_posix()]), run["error"])
        folder, = (self.project / "runs").iterdir()
        self.assertEqual(app.get_run_summary(folder.name)[1]["summary"]["error"], run["error"])

    def test_page_and_run_agree_on_the_workbook_of_the_settings(self) -> None:
        folder = self.project / "model" / "reg" / "GHA"
        folder.mkdir(parents=True)
        _write_bridge_workbook(folder / "BaseBridge_KEN_GTAP_9.xlsx", gdp=222.0)
        _write_bridge_workbook(folder / "BaseBridge_mine.xlsx", gdp=222.0)
        _write_bridge_workbook(folder / "corrected.xlsx", gdp=222.0)
        app = self._app()
        choices = {"country": "GHA", "to_year": 2015, "scenarios": ["none"]}
        code, before = app.check_run(choices)
        self.assertEqual(code, 200)
        self.assertIn("no SAM of your own", before["sam"])
        self._settings(bridge_file="BaseBridge_KEN_GTAP_9")
        self._refused("Choose the country KEN")
        code, answer = app.check_run(choices)
        self.assertEqual(code, 400)
        self.assertIn("Choose the country KEN", answer["error"])

        self._settings(bridge_file="corrected")
        self._refused("SAM sensitivity", sam_sensitivity=True)
        choices["scenarios"] = ["NONE"]
        code, now = app.check_run(choices)
        self.assertIn("corrected.xlsx", now["sam"])
        code, answer = app.start_run({**choices, "shown_sam": before["sam_id"]})
        self.assertEqual(code, 409)
        self.assertIn("corrected.xlsx", answer["error"])
        code, started = app.start_run({**choices, "shown_sam": now["sam_id"]})
        self.assertEqual((code, started["run"]["scenarios"]), (202, ["none"]), started)
        app._worker_threads[started["run_id"]].join(timeout=60)
        (run_dir,) = (self.project / "runs").iterdir()
        provenance = json.loads((run_dir / "provenance.json").read_text(encoding="utf-8"))
        read = provenance["settings"]["sam_read"]
        self.assertEqual(read["text"], now["sam"])
        # as with --sam: the workbook is finished, so nothing prepares GTAP data, which do not exist for every country
        self.assertEqual([provenance["settings"][name] for name in ("sam_mode", "bridge_file")], ["manage_bridge", "corrected"])
        self.assertEqual(list(provenance["steps"]), ["baseline", "scenario:none"])
        self.assertEqual(read["sha256"], hashlib.sha256((folder / "corrected.xlsx").read_bytes()).hexdigest())

    def test_run_reads_the_file_that_was_accepted(self) -> None:
        one, two = (self.project / "inputs" / name / "mine.xlsx" for name in ("one", "two"))
        for path, gdp in ((one, 100.0), (two, 200.0)):
            path.parent.mkdir()
            _write_bridge_workbook(path, gdp=gdp)
        content, app = one.read_bytes(), self._app()
        choices = {"country": "GHA", "to_year": 2015, "scenarios": ["none"]}
        shock = self.project / "model" / "inc" / "shockFiles" / "numtest.inc"
        shock_text = shock.read_text(encoding="utf-8")
        copy, failures = runner._copy_clean_workspace, 0

        def change_model(*args: Any) -> None:
            shock.write_text(shock_text + "* changed\n", encoding="utf-8")
            copy(*args)
            shock.write_text(shock_text, encoding="utf-8")  # so only the copy shows it

        run = app._execute_run_worker
        for change, error in (  # after the answer of the page and before the run
            (lambda: self._settings(sam_file="inputs/two/mine.xlsx"), None),
            (lambda: _write_bridge_workbook(one, gdp=300.0), "mine.xlsx changed after it was checked"),
            (lambda: unittest.mock.patch.object(runner, "_copy_clean_workspace", change_model).start(), "changed after they were checked"),
        ):
            self.addCleanup(unittest.mock.patch.stopall)
            one.write_bytes(content)
            self._settings(sam_file="inputs/one/mine.xlsx")
            choices["shown_sam"] = app.check_run(choices | {"shown_sam": None})[1]["sam_id"]
            before = set((self.project / "runs").iterdir())
            with (
                self.subTest(error=error),
                unittest.mock.patch.object(app, "_execute_run_worker", side_effect=lambda *a, **k: (change(), run(*a, **k))),
            ):
                code, started = app.start_run(choices)
                self.assertEqual(code, 202, started)
                app._worker_threads[started["run_id"]].join(timeout=60)
                made = set((self.project / "runs").iterdir()) - before
                self.assertEqual(len(made), 0 if error and "mine.xlsx" in error else 1)
                self.assertEqual(sum(run["status"] == "failed" for run in app.list_runs()), failures := failures + bool(error), "listed once")
                # on the page at once, and after a restart from what is on the disk
                pages = [(app, started["run_id"]), *((ManageWebApp(self.project), folder.name) for folder in made)]
                for page, run_id in pages:
                    for state in (page.get_run_status(run_id)[1]["run"], page.get_run_summary(run_id)[1]["summary"]):
                        self.assertEqual(state["status"], "failed" if error else "completed", state)
                        self.assertIn(error or "None", str(state["error"]))
                if error is None:
                    self.assertEqual(app.start_run(choices)[0], 409, "changed since the page showed it")
                    provenance = json.loads((*made,)[0].joinpath("provenance.json").read_text(encoding="utf-8"))
                    self.assertEqual(provenance["settings"]["sam_read"]["sha256"], hashlib.sha256(content).hexdigest())

    def test_page_run_does_not_read_the_settings_again(self) -> None:
        app, settings = self._app(), self.project / "manage.toml"
        used, run = settings.read_bytes(), app._execute_run_worker

        def while_edited(*args: Any) -> None:
            settings.write_text("half a line", encoding="utf-8")
            run(*args)
            settings.write_bytes(used)

        with unittest.mock.patch.object(app, "_execute_run_worker", while_edited):
            started = app.start_run({"country": "GHA", "to_year": 2015, "scenarios": ["none"]})[1]
            app._worker_threads[started["run_id"]].join(timeout=60)
        state = app.get_run_status(started["run_id"])[1]["run"]
        self.assertEqual((state["status"], state["error"]), ("completed", None))

    def test_choices_of_a_run_come_from_one_place(self) -> None:
        checked = runner.check_run_inputs(self.project, to_year=2015)
        run_dir = self._stopped_run()
        self._refused("already holds", checked=checked, resume_dir=run_dir)
        self._refused("already holds", checked=checked, country="KEN")
        self.assertEqual(self._run(checked=checked).to_year, 2015)

    def test_sensitivity_uses_the_inputs_of_the_run(self) -> None:
        """Settings that change while the run works do not reach its draws or its provenance."""
        folder = self.project / "model" / "reg" / "GHA"
        folder.mkdir(parents=True)
        _write_bridge_workbook(folder / "corrected.xlsx", gdp=444.0)
        self._settings(bridge_file="BaseBridge_GHA_GTAP_9")  # the name that the data step gives its workbook
        used = (self.project / "manage.toml").read_bytes()

        def change(event: Any) -> None:
            if event.event == "step_started" and event.step == "baseline":
                self._settings(bridge_file="corrected")

        for jobs in (1, 2):
            (self.project / "manage.toml").write_bytes(used)
            with self.subTest(jobs=jobs):
                result = self._run(to_year=2015, sam_sensitivity=True, sensitivity_perturbations=2, progress_callback=change, jobs=jobs)
                self.assertEqual((result.sam_sensitivity.status, max(result.sam_sensitivity.sector_shifts.values())), ("ok", 0.0))
                self.assertEqual(result.provenance["inputs"]["manage.toml"]["sha256"], hashlib.sha256(used).hexdigest())
        with self.assertRaisesRegex(OpenGAMSError, "bridge_file was 'BaseBridge_GHA_GTAP_9', is 'corrected'"):
            runner.run_sam_sensitivity(self.project, result.run_dir, baseline_gdx=result.baseline_gdx)
        (self.project / "manage.toml").write_bytes(used)
        _write_bridge_workbook(self.project / "model" / "dat" / "filled.xlsx", gdp=444.0)
        for again in (
            lambda: runner.run_sam_sensitivity(self.project, result.run_dir, baseline_gdx=result.baseline_gdx),
            lambda: self._run(resume_dir=result.run_dir),
        ):
            with self.assertRaisesRegex(OpenGAMSError, "model manifest changed since the run started"):
                again()

    def test_provenance_names_the_model_files_that_were_copied(self) -> None:
        model = self.project / "model"
        shock = model / "inc" / "shockFiles" / "none.inc"
        (model / ".pytest_cache").mkdir()
        (model / ".pytest_cache" / "README.md").write_text("no reason to refuse the run", encoding="utf-8")
        used, copy = hashlib.sha256(shock.read_bytes()).hexdigest(), runner._copy_clean_workspace

        def change_after(*args: Any) -> None:
            copy(*args)
            shock.write_text("* changed after the copy\n", encoding="utf-8")

        with unittest.mock.patch.object(runner, "_copy_clean_workspace", change_after):
            result = self._run(to_year=2015)
        self.assertEqual(result.provenance["inputs"]["model/inc/shockFiles/none.inc"]["sha256"], used)
        self.assertEqual(hashlib.sha256((result.run_dir / "workspace" / "inc" / "shockFiles" / "none.inc").read_bytes()).hexdigest(), used)

    def test_sam_changed_by_hand_before_the_baseline_reads_it(self) -> None:
        own = _write_bridge_workbook(self.root / "mine.xlsx")

        def change(event: Any) -> None:
            if event.event == "step_started" and event.step == "baseline":
                file, = (self.project / "runs" / event.run_id / "workspace" / "reg" / "GHA").glob("*.xlsx")
                _write_bridge_workbook(file, gdp=444.0)

        with self.assertRaisesRegex(OpenGAMSError, "changed after the start of the run"):
            self._run(sam_path=own, to_year=2015, progress_callback=change)

    def test_scenario_names_are_checked_before_anything_runs(self) -> None:
        message = self._refused("Did you mean 'numtest'?", scenarios=("none", "numtset"))
        self.assertIn("Available: carbonTax, none, numtest", message)
        self.assertEqual(self._run(scenarios=("NumTest",), to_year=2015).provenance["settings"]["scenarios"], ["numtest"])

    def test_choices_that_the_model_would_not_use(self) -> None:
        own = _write_bridge_workbook(self.root / "BaseBridge_KEN_GTAP_9.xlsx")
        self._refused("Choose the country KEN", sam_path=own)
        self._refused("SAM sensitivity", sam_path=own, country="KEN", sam_sensitivity=True)
        self._refused("before the first simulated year", to_year=2014)
        self._refused("after the end of the model's data in 2100", to_year=2101)
        self._refused("nothing to compare with", reference_dir=self.root)
        small = create_sam_template(self.root / "small.xlsx", country_code="GHA", sectors=("agr",))
        self._refused("MANAGE-WB cannot read it", sam_path=small)
        for changes, text in (
            ({"start_year": 2016}, "start_year = 2015"),
            ({"solver": "ipotp"}, "solver in manage.toml"),
            ({"qcp_solver": "ipotp"}, "qcp_solver in manage.toml"),
            ({"optdir": "options"}, "optdir in manage.toml"),
            ({"output_gdx": False}, "output_gdx in manage.toml"),
            ({"bau_file": "other"}, "bau_file in manage.toml"),
            ({"bridge_file": "BaseBridge_mine"}, "bridge_file in manage.toml"),
            ({"extra_globals": {"ownSwich": "1"}}, "no option of this name"),
            ({"extra_globals": {"lastSimYear": "2017"}}, "each step sets"),
        ):
            with self.subTest(changes=changes):
                kept = (self.project / "manage.toml").read_bytes()
                self._settings(**changes)
                self._refused(text)
                (self.project / "manage.toml").write_bytes(kept)
        self._settings(extra_globals={"ownSwitch": "1"})
        self._run(to_year=2015)
        # The data step would write over a workbook in the model folder
        folder = self.project / "model" / "reg" / "GHA"
        folder.mkdir(parents=True)
        _write_bridge_workbook(folder / "BaseBridge_GHA_GTAP_9.xlsx", gdp=300.0)
        self._refused("give its path with --sam")

    def test_resume_goes_on_with_the_same_inputs(self) -> None:
        own = _write_bridge_workbook(self.root / "mine.xlsx", gdp=200.0)

        run_dir = self._stopped_run(sam_path=own)
        kept = (self.project / "manage.toml").read_bytes()
        self._settings(sam_tol=1e-5)
        self._refused("manage.toml changed", resume_dir=run_dir)
        (self.project / "manage.toml").write_bytes(kept)
        _write_bridge_workbook(own, gdp=300.0)
        self._refused("changed since the run started", resume_dir=run_dir, sam_path=own)
        own.unlink()
        result = self._run(resume_dir=run_dir)
        with open_data(str(result.scenario_gdxs["none"])) as data:
            self.assertAlmostEqual(data.load("rgdpmp").records[("2015",)], 200.0)

    def test_resume_reads_the_copy_that_it_compared(self) -> None:
        own = _write_bridge_workbook(self.root / "mine.xlsx", gdp=200.0)
        run_dir = self._stopped_run(sam_path=own)
        copy = run_dir / "inputs" / "mine.xlsx"
        kept, check = copy.read_bytes(), runner._check_inputs

        def before(*args: Any, **choices: Any) -> Any:
            _write_bridge_workbook(copy, gdp=300.0)
            return check(*args, **choices)

        def after(*args: Any, **choices: Any) -> Any:
            inputs = check(*args, **choices)
            _write_bridge_workbook(copy, gdp=300.0)
            return inputs

        for hook, text in ((before, "changed since the run started"), (after, "changed after it was checked")):
            with self.subTest(text=text), unittest.mock.patch.object(runner, "_check_inputs", hook):
                self._refused(text, resume_dir=run_dir)
            copy.write_bytes(kept)
        result = self._run(resume_dir=run_dir)
        for record in (json.loads((run_dir / "state.json").read_text(encoding="utf-8")), result.provenance["settings"]):
            self.assertEqual(record["sam_read"]["sha256"], hashlib.sha256(kept).hexdigest())

    def test_resume_without_the_workspace(self) -> None:
        run_dir = self._stopped_run()
        shutil.rmtree(run_dir / "workspace")
        result = self._run(resume_dir=run_dir)  # the scenario needs what the steps before it wrote there
        self.assertFalse(any(step.resumed_from_checkpoint for step in result.steps.values()))
        read = result.provenance["settings"]["sam_read"]
        self.assertTrue(read["sha256"])
        shutil.rmtree(run_dir / "workspace")
        result = self._run(resume_dir=run_dir)
        self.assertTrue(all(step.resumed_from_checkpoint for step in result.steps.values()))
        self.assertEqual(result.provenance["settings"]["sam_read"], read)
        shutil.rmtree(run_dir / "workspace")
        Path(result.steps["baseline"].output_gdx).unlink()
        result = self._run(resume_dir=run_dir)  # the baseline needs the workbook of the data step
        self.assertFalse(any(step.resumed_from_checkpoint for step in result.steps.values()))

    def test_resume_after_an_interrupt_while_the_workspace_is_made(self) -> None:
        def stop(event: Any) -> None:
            if event.event == "step_started":
                raise KeyboardInterrupt

        for place, moved in (("_compute_workspace_manifest_sha256", True), ("_copy_clean_workspace", False)):
            with self.subTest(place):
                before = set((self.project / "runs").iterdir())
                if moved:
                    run_dir = self._stopped_run()
                    (run_dir / "workspace").rename(self.root / "away")
                else:  # in the data step, which then starts again with a clean copy
                    with self.assertRaises(KeyboardInterrupt):
                        self._run(to_year=2015, progress_callback=stop)
                    run_dir, = set((self.project / "runs").iterdir()) - before
                copy = runner._copy_clean_workspace

                def half_a_copy(source: Path, target: Path) -> None:
                    copy(source, target)
                    (target / "run.gms").unlink()
                    raise KeyboardInterrupt

                change = KeyboardInterrupt if moved else half_a_copy
                command = ["manage", "run", str(self.project), "--resume", str(run_dir)]
                with unittest.mock.patch.object(runner, place, side_effect=change):
                    rc, _, err = _run_cli([*command, "--skip-preflight"])
                self.assertEqual(rc, 130, err)
                self.assertIn(f"steps that are left: {_command_line(['opengams', *command])}\n", err)
                rc, _, err = _run_cli([*command, "--skip-preflight"])  # with the consent of before
                self.assertEqual(rc, 0, err)

    def test_run_says_which_options_the_model_did_not_use(self) -> None:
        self._settings(extra_globals={"ownSwitch": "1", "keptSwitch": "on", "fixedSwitch": "7", "shadowSwitch": "7", "deadSwitch": "7", "askedSwitch": "7"})
        events: list[Any] = []
        result = self._run(to_year=2015, progress_callback=events.append)
        replaced = [
            "[globals] keptSwitch = on was used until step baseline, then replaced by the model: ON",
            "[globals] fixedSwitch = 7 was replaced by the model: 1 (step baseline)",
        ]
        unread = "[globals] deadSwitch = 7 was not read by the model, so it changed nothing"
        # $setlocal in one file leaves the option as it is
        self.assertEqual(result.provenance["settings"]["notes"], [*replaced, unread.replace("dead", "shadow"), unread])
        said = [event.message for event in events]
        self.assertLess(said.index(f"Note: {replaced[0]}"), next(n for n, text in enumerate(said) if "Starting step scenario" in text))
        self.assertEqual(said.count(f"Note: {replaced[0]}"), 1)
        self.assertEqual([c.title for c in result.checks.caveats if c.code == "option_not_used"], result.provenance["settings"]["notes"])
        self.assertIn(unread, (result.run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_resume_notices_a_changed_copy_of_the_sam(self) -> None:
        own = _write_bridge_workbook(self.root / "mine.xlsx", gdp=200.0)
        run_dir = self._stopped_run(sam_path=own)
        copy = run_dir / "inputs" / "mine.xlsx"
        kept = copy.read_bytes()
        _write_bridge_workbook(copy, gdp=300.0)
        for old_state in (False, True):
            if old_state:
                self._as_0_4_1(run_dir)
            for choices in ({}, {"sam_path": own}):
                with self.subTest(old_state=old_state, choices=choices):
                    self._refused("changed since the run started", resume_dir=run_dir, **choices)
        workspace = run_dir / "workspace"
        workspace.rename(run_dir / "away")
        self._refused("no longer shows with which SAM", resume_dir=run_dir)
        (run_dir / "away").rename(workspace)
        copy.write_bytes(kept)
        read = self._run(resume_dir=run_dir).provenance["settings"]["sam_read"]
        self.assertEqual(read["sha256"], hashlib.sha256(kept).hexdigest())

    def test_resume_of_a_0_4_1_run_compares_the_settings(self) -> None:
        self._settings(extra_globals={"ownSwitch": "7"})
        toml = self.project / "manage.toml"
        kept = toml.read_bytes()
        for own in (None, _write_bridge_workbook(self.root / "mine.xlsx", gdp=200.0)):
            for provenance in (True, False):  # a run that was killed has none
                with self.subTest(own=own, provenance=provenance):
                    toml.write_bytes(kept)
                    run_dir = self._stopped_run(sam_path=own)
                    self._as_0_4_1(run_dir)
                    if not provenance:
                        (run_dir / "provenance.json").unlink()
                    self._settings(extra_globals={"ownSwitch": "37"})
                    self._refused("ownSwitch was '7', is '37'", resume_dir=run_dir)
                    toml.write_bytes(b"# a remark\n" + kept)
                    options = run_dir / "workspace" / "fromGuiToRun.gms"
                    written = options.read_bytes()
                    options.unlink()
                    self._refused("no longer shows with which SAM and settings", resume_dir=run_dir)
                    options.write_bytes(written)
                    self.assertEqual(self._run(resume_dir=run_dir).status, "completed")

    def test_ctrl_c_prints_a_line_that_resumes(self) -> None:
        command = ["manage", "run", str(self.project), "--to", "2015", "--trust-model", "--skip-preflight"]
        with unittest.mock.patch("opengams.manage.runner._execute_step", side_effect=KeyboardInterrupt):
            rc, _, err = _run_cli(command)
        self.assertEqual(rc, 130)
        line = err.strip().splitlines()[-1]
        self.assertTrue(line.startswith("Stopped. To go on with the steps that are left: opengams manage run "), line)
        if os.name != "nt":
            rc, out, err = _run_cli([*shlex.split(line.partition(": opengams ")[2]), "--skip-preflight"])
            self.assertEqual(rc, 0, err)
            self.assertIn("no SAM of your own", out)

    def test_setup_does_not_ignore_choices_for_an_existing_project(self) -> None:
        with self.assertRaises(OpenGAMSError) as caught:
            setup_project(self.project, source_dir=self.source, end_year=2040, skip_preflight=True)
        self.assertIn("manage.toml", str(caught.exception))
        self.assertEqual(setup_project(self.project, source_dir=self.source, skip_preflight=True).end_year, 2016)

    def test_template_of_a_project_can_be_run(self) -> None:
        no_preflight = unittest.mock.patch("opengams.manage.runner._run_preflight")  # it asks for the solvers of MANAGE-WB
        no_preflight.start()
        self.addCleanup(no_preflight.stop)
        made = self.project / "inputs" / "my sam.xlsx"
        rc, _, err = _run_cli(["manage", "sam-template", str(made)])
        self.assertEqual(rc, 2)
        self.assertIn("file name", err)
        made = made.with_name("mine.xlsx")
        rc, _, err = _run_cli(["manage", "sam-template", str(made)])  # runs the model, so it needs the same consent
        self.assertEqual(rc, 2)
        self.assertIn("consent", err.lower())
        self._run(to_year=2015)
        rc, out, err = _run_cli(["manage", "sam-template", str(made)])
        self.assertEqual(rc, 0, err)
        self.assertIn(f"--sam {made}", out)
        rc, out, _ = _run_cli(["manage", "sam-check", str(made)])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._run(sam_path=made, to_year=2015).provenance["settings"]["sam_mode"], "manage_bridge")
        rc, _, err = _run_cli(["manage", "sam-template", str(made)])
        self.assertEqual(rc, 2)
        self.assertIn("--force", err)

        failed = OpenGAMSError("hpd failed")
        with unittest.mock.patch("opengams.manage.runner._execute_step", side_effect=failed):
            rc, _, err = _run_cli(["manage", "sam-template", str(made.with_name("ken.xlsx")), "--country", "KEN"])
        self.assertEqual(rc, 2)
        self.assertIn("Leave out --country to start from the data of GHA", err)

        # Outside a project it is the small form, which neither the template nor the check may pass off as usable
        small = self.root / "small.xlsx"
        rc, out, _ = _run_cli(["manage", "sam-template", str(small)])
        self.assertEqual(rc, 0)
        self.assertIn("MANAGE-WB cannot read it", out)
        rc, out, _ = _run_cli(["manage", "sam-check", str(small)])
        self.assertEqual(rc, 1)
        self.assertIn("MANAGE-WB cannot read it", out)

    def test_check_of_a_bridge_workbook(self) -> None:
        good = validate_sam_workbook(_write_bridge_workbook(self.root / "BaseBridge_GHA_GTAP_9.xlsx"))
        self.assertTrue(good.valid, good.format_text())
        self.assertEqual((good.country_code, good.base_year, good.account_count), ("GHA", 2014, 4))
        self.assertIn("Not checked:", good.format_text())
        self.assertNotIn("no data in", good.format_text())

        with unittest.mock.patch.object(runner, "validate_sam_workbook", return_value=good):
            legacy = runner.check_sam_for_model(self.root / "BaseBridge_GHA_GTAP_9.xls")
            self.assertFalse(legacy.valid)
            self.assertIn("Save As", legacy.format_text())

        def cell(sheet: str, name: str, value: Any) -> Any:
            return lambda wb: wb[sheet].__setitem__(name, value)

        gap = validate_sam_workbook(_write_bridge_workbook(self.root / "gap.xlsx", cell("is", "A10", "late")))
        self.assertTrue(gap.valid, gap.format_text())
        self.assertIn("is!A10", [issue.location for issue in gap.warnings])

        for code, text, change in (
            ("imbalance", "'c-agr' does not balance", cell("SAM0", "C2", 101.0)),
            ("unreadable_cell", "SAM0", cell("SAM0", "C2", "1oo")),
            ("undeclared_account", "'c-arg'", cell("SAM0", "A3", "c-arg")),
            ("unknown_account", "Did you mean 'c-agr'?", cell("mapis", "B2", "c-arg")),
            ("unmapped_account", "'a-agr'", cell("mapaagr", "B1", "c-agr")),
            ("unmapped_account", "'f-lab'", cell("l", "A1", None)),
            ("missing_account", "'e-'", cell("is", "A6", "x-ent")),
            ("missing_gdp", "gdp", cell("defPar", "A1", "gpd")),
            ("base_year", "BaseYear", cell("BaseYear", "A2", "2015")),
            ("missing_symbol", "'labor0'", lambda wb: wb.remove(wb["labor0"])),
            ("unread_number", "SAM0!B8 = 12345", cell("SAM0", "B8", 12345)),
            ("unread_number", "SAM0!C8 = 12345", lambda wb: wb["SAM0"].append(["a-agr", None, 12345])),
            ("unread_number", "SAM0!H2 = 12345", cell("SAM0", "H2", 12345)),
            ("unread_number", "labor0!B2 = 5", cell("labor0", "B2", 5)),
            ("layout_cell", "Layout!F34", cell("Layout", "F34", 0)),
            ("layout_cell", "Layout!F34", cell("Layout", "F34", "x")),
            ("layout_cell", "Layout!D34", cell("Layout", "D34", "SAM0")),
            ("empty_layout_sheet", "empty", lambda wb: wb["Layout"].delete_rows(1, 99)),
            ("unreadable_bridge", "more than maxDupeErrors=100", lambda wb: [wb["mapis"].append(["a-agr", "a-agr"]) for _ in range(101)]),
            ("undeclared_account", "leave two empty rows", lambda wb: wb["SAM0"].__setitem__("A9", "Total") or wb["SAM0"].__setitem__("B9", 100)),
        ):
            with self.subTest(code=code, text=text):
                report = validate_sam_workbook(_write_bridge_workbook(self.root / "bad.xlsx", change))
                self.assertFalse(report.valid)
                self.assertIn(code, [issue.code for issue in report.errors])
                self.assertIn(text, report.format_text())
        # As in GAMS, Ä and ä are different labels
        report = validate_sam_workbook(_write_bridge_workbook(self.root / "bad.xlsx", lambda wb: (
            cell("mapis", "A1", "a-Ä")(wb), cell("SAM0", "A2", "a-Ä")(wb), cell("SAM0", "B1", "a-ä")(wb))))
        self.assertEqual({issue.account for issue in report.errors if issue.code == "undeclared_account"}, {"a-ä"}, report.format_text())
        few = _write_bridge_workbook(self.root / "few.xlsx", lambda wb: [wb["mapis"].append(["a-agr", "a-agr"]) for _ in range(100)])
        self.assertEqual(validate_sam_workbook(few).issues, [])
        bad = _write_bridge_workbook(self.project / "inputs" / "bad.xlsx", cell("Layout", "F34", 0))
        for source in ({"sam_path": "inputs/bad.xlsx"}, {"filename": "up.xlsx", "content_base64": base64.b64encode(bad.read_bytes()).decode()}):
            code, answer = ManageWebApp(self.project).validate_sam(source)
            self.assertEqual((code, answer["validation"]["valid"]), (200, False))
        self.assertTrue(bad.is_file())
        self.assertEqual(list((self.project / "inputs" / "uploads").iterdir()), [])

    def test_notes_and_totals_beside_the_tables_are_only_warnings(self) -> None:
        def write(wb: Any) -> None:
            sam = wb["SAM0"]
            sam["J3"], sam["K3"] = "Survey year", 2014
            sam["A11"], sam["B11"], sam["C11"] = "Total", 100, "=SUM(C2:C7)"
            wb["defPar"]["A5"], wb["defPar"]["B5"] = "Source year", 2014
            sam["J4"], sam["K4"] = "Checked", True
            sam["N5"] = 2014  # a list of the model on the sheet of a table: its labels are read
            line = next(row for row in wb["Layout"].iter_rows() if row[2].value == "BaseYear")
            line[3].value = "SAM0!N5"

        report = validate_sam_workbook(_write_bridge_workbook(self.root / "notes.xlsx", write))
        self.assertTrue(report.valid, report.format_text())
        self.assertCountEqual([(issue.severity, issue.location) for issue in report.issues], [("warning", "defPar!B5"), ("warning", "SAM0!K3")])
        self.assertIn("SAM0!B11 = 100", report.format_text())
        # but a repeated account below the table is lost data
        report = validate_sam_workbook(_write_bridge_workbook(self.root / "lost.xlsx", lambda wb: (
            wb["SAM0"].__setitem__("A11", "c-agr"), wb["SAM0"].__setitem__("B11", 5))))
        self.assertEqual([issue.location for issue in report.errors], ["SAM0!B11"])

    def test_check_uses_the_scale_of_the_settings(self) -> None:
        own = _write_bridge_workbook(self.project / "inputs" / "mine.xlsx", lambda wb: wb["SAM0"].__setitem__("C2", 100 + 5e-9))
        self.assertEqual(_run_cli(["manage", "sam-check", str(own)])[0], 0)
        self._settings(extra_globals={"autoScaleBase": "6"})
        rc, out, _ = _run_cli(["manage", "sam-check", str(own)])
        self.assertEqual(rc, 1)
        self.assertIn("accepted: 1e-09", out)

    def test_check_accepts_the_imbalance_that_the_model_accepts(self) -> None:
        model = self.project / "model" / "run.gms"
        model.write_text(model.read_text(encoding="utf-8").replace("Scalar erVal", """Set r; Parameter SAM0(r<,*), off(r); Alias(r,c);
$gdxin res/%RegGtapName%/bridge.gdx
$load SAM0
$gdxin
SAM0(r,c) = SAM0(r,c) * 1e5 / sum(p$sameas(p,'gdp'), defPar(p));
off(r) = sum(c, SAM0(r,c)) - sum(c, SAM0(c,r));
abort$(smax(r, abs(off(r))) > 1e-5) "the SAM does not balance", off;
Scalar erVal""", 1), encoding="utf-8")
        valid = SamValidationReport(True, "", workbook_type="manage_bridge", base_year=2014)
        for amount in (0.5, 0.9, 1.1, 2.0):  # of what the model accepts: 1e-5 when GDP is 1e5
            path = _write_bridge_workbook(self.root / "units.xlsx", lambda wb: wb["SAM0"].__setitem__("C2", 1e10 + amount), gdp=1e10)
            with self.subTest(amount=amount), unittest.mock.patch.object(runner, "check_sam_for_model", return_value=valid):
                try:
                    accepted = self._run(sam_path=path, to_year=2015).status == "completed"
                except OpenGAMSError as exc:
                    self.assertIn("does not balance", str(exc))
                    accepted = False
            self.assertEqual((accepted, validate_sam_workbook(path).valid), (amount < 1, amount < 1))
        self._refused("does not balance", sam_path=path)
        rc, out, _ = _run_cli(["manage", "sam-check", str(path), "--balance-tol", "100"])
        self.assertEqual(rc, 1, "the option must not promise more than a run accepts")
        self.assertIn("does not balance", out)
        _write_bridge_workbook(path, lambda wb: wb["SAM0"].__setitem__("C2", 1e10 + 0.5), gdp=1e10)
        self.assertFalse(validate_sam_workbook(path, balance_tol=0.1).valid)

    def test_two_checks_at_the_same_time_keep_their_messages_apart(self) -> None:
        from opengams.gdx import excel

        good = _write_bridge_workbook(self.root / "good.xlsx")
        bad = _write_bridge_workbook(self.root / "bad.xlsx", lambda wb: wb["SAM0"].__setitem__("C2", "1oo"))
        inner: list[Any] = []
        dimensions = excel._dimensions

        def meanwhile(*args: Any) -> Any:
            if not inner:
                inner.append(None)
                other = threading.Thread(target=lambda: inner.append(validate_sam_workbook(bad)))
                other.start()
                other.join()
            return dimensions(*args)

        with unittest.mock.patch.object(excel, "_dimensions", side_effect=meanwhile):
            report = validate_sam_workbook(good)
        self.assertIn("unreadable_cell", [issue.code for issue in inner[1].errors])
        self.assertTrue(report.valid, report.format_text())


if __name__ == "__main__":
    unittest.main()
