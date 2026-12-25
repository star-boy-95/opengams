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
                self.assertIn("Refusing to ignore --sam", str(cm.exception))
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

    def test_bridge_workbook_validation_and_sam_sensitivity_skip(self) -> None:
        if not HAS_OPENPYXL:
            self.skipTest("openpyxl not installed")
        import openpyxl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge_xlsx = root / "BaseBridge_GHA_GTAP_9.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            assert ws is not None
            ws.title = "Layout"
            ws["B4"] = "par=sam rng=SAM!A1"
            wb.save(bridge_xlsx)
            wb.close()

            # validate_sam_workbook must recognize valid MANAGE-WB bridge workbooks
            rep = validate_sam_workbook(bridge_xlsx)
            self.assertTrue(rep.valid, rep.format_text())
            self.assertEqual(rep.workbook_type, "manage_bridge")
            self.assertEqual(rep.country_code, "GHA")

            # Bridge workbook + --sam-sensitivity must skip GTAP sensitivity cleanly (never run GTAP!)
            src_dir = root / "bridge_src"
            proj_dir = root / "bridge_proj"
            _write_synthetic_cge_source(src_dir)
            run_gms = (src_dir / "run.gms").read_text(encoding="utf-8")
            (src_dir / "run.gms").write_text(
                "* Uses %bridgeFile%\n" + run_gms,
                encoding="utf-8",
            )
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
            res = run_project(
                proj_dir,
                country="GHA",
                to_year=2017,
                scenarios=("none",),
                sam_path=bridge_xlsx,
                sam_sensitivity=True,
                trust_model=True,
                skip_preflight=True,
            )
            self.assertEqual(res.provenance["settings"]["sam_mode"], "manage_bridge")
            self.assertNotIn("data", res.steps)
            self.assertIsNotNone(res.sam_sensitivity)
            assert res.sam_sensitivity is not None
            self.assertEqual(res.sam_sensitivity.status, "skipped")
            self.assertIn("bridge", res.sam_sensitivity.summary.lower())


if __name__ == "__main__":
    unittest.main()
