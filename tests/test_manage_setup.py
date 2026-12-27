"""Tests for MANAGE-WB project setup, XML settings parsing, manage.toml, and fromGuiToRun.gms.

All tests use synthetic miniature mock MANAGE-WB archives and XML files (zero bundled
MANAGE-WB or GTAP data, zero network access).
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from opengams.errors import OpenGAMSError
from opengams.lang.preprocessor import Preprocessor
from opengams.manage import (
    NATIVE_OPENGAMS_CAPABILITIES,
    PINNED_ARCHIVE_SHA256,
    PINNED_ARCHIVE_URL,
    PINNED_COMMIT,
    PROJECT_DISCLAIMER,
    UPSTREAM_REPO,
    ManageSettings,
    ProjectConfig,
    collect_manifest_files,
    compute_manifest_sha256,
    dumps_manage_toml,
    load_project,
    loads_manage_toml,
    normalize_step,
    parse_manage_xml,
    parse_manage_xml_text,
    read_manage_toml,
    render_from_gui_to_run,
    resolve_step_globals,
    sanitize_gams_name,
    sanitize_gams_value,
    setup_project,
    sha256_file,
    step_gams_args,
    write_from_gui_to_run,
    write_manage_toml,
)
from opengams.manage import setup as setup_mod
from opengams.manage.xml_settings import _parse_simple_toml

SYNTHETIC_MANAGE_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<ManageGUI version="2.0">
  <Task name="Prepare GTAP SAM" gmsFile="gtapSamV6.gms" gamsArgs="optdir=opt">
    <Group title="Database">
      <ComboBox gmsName="Version" label="GTAP Version" default="gtapData9">
        <Item value="gtapData9" label="GTAP 9"/>
        <Item value="gtapData10" label="GTAP 10"/>
      </ComboBox>
      <ComboBox gmsName="regName" label="Country" default="GHA">
        <Item value="GHA" label="Ghana"/>
        <Item value="SYN" label="Synthetic"/>
      </ComboBox>
      <ComboBox gmsName="QCPSolver" label="QCP Solver" default="ipopt">
        <Item value="ipopt" label="IPOPT"/>
      </ComboBox>
    </Group>
  </Task>
  <Task name="Baseline" gmsFile="run.gms" optdir="opt">
    <Panel title="Run Settings">
      <ComboBox gmsName="RegGtapName" label="Region" default="GHA" choices="GHA,SYN"/>
      <TextField gmsName="bridgeFile" label="Bridge Workbook" default="BaseBridge_GHA_GTAP_9"/>
      <Spinner gmsName="lastYear" label="Horizon Year" default="2100"/>
      <Spinner gmsName="lastSimYear" label="Final Simulation Year" default="2050"/>
      <TextField gmsName="shk_file" label="Shock File" default="none"/>
      <ComboBox gmsName="nlpSolver" label="NLP Solver" default="ipopt" choices="ipopt"/>
      <CheckBox gmsName="outputGDX" label="Write Output GDX" default="true" gmsTrue="on" gmsFalse="off"/>
    </Panel>
  </Task>
  <Task name="Simulation" gmsFile="run.gms" optdir="opt">
    <Panel title="Scenario">
      <ComboBox gmsName="RegGtapName" label="Region" default="GHA" choices="GHA,SYN"/>
      <TextField gmsName="bauFile" label="Baseline GDX" default="GHA_BaU"/>
      <Spinner gmsName="lastSimYear" label="Final Simulation Year" default="2030"/>
      <ComboBox gmsName="shk_file" label="Scenario">
        <Item value="none"/>
        <Item value="numtest"/>
        <Item value="carbonTax"/>
      </ComboBox>
      <CheckBox gmsName="outputGDX" default="on"/>
      <ComboBox gmsName="nlpSolver" default="ipopt" choices="ipopt"/>
    </Panel>
  </Task>
</ManageGUI>
"""

MOCK_GMS_CLEAN = """\
* Synthetic clean model using OpenGAMS native features (no patches needed)
$include fromGuiToRun.gms
$onDelim
option nlp=conopt4;
* gdxxrw, lhs.exe, type a > b are handled natively by OpenGAMS
"""

MOCK_GMS_WINDOWS = """\
* Synthetic model with Windows-only shell calls and optfile reference
$include fromGuiToRun.gms
$call md reg\\GHA
$call copy /y dat\\template.xlsx reg\\GHA\\out.xlsx
$call del /q tmp\\scratch.txt
m.optfile = 1;
"""


def _make_tarball(
    dest: Path,
    files: dict[str, bytes | str],
    *,
    prefix: str = "MANAGE-WB-4de012a",
    extra_members: list[tuple[tarfile.TarInfo, bytes | None]] | None = None,
) -> tuple[Path, str]:
    """Create a synthetic .tar.gz archive and return ``(path, sha256_hex)``."""
    with tarfile.open(dest, "w:gz") as tf:
        for rel, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            arcname = f"{prefix}/{rel}" if prefix else rel
            info = tarfile.TarInfo(name=arcname)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))
        for info, payload in extra_members or []:
            if payload is not None:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            else:
                tf.addfile(info)
    return dest, sha256_file(dest)


def _ok_preflight(**_kwargs):
    return {"ok": True}


class XmlSettingsTests(unittest.TestCase):
    def test_parse_realistic_manage_xml(self):
        schema = parse_manage_xml_text(SYNTHETIC_MANAGE_XML)
        self.assertEqual(list(schema.tasks.keys()), ["Prepare GTAP SAM", "Baseline", "Simulation"])

        data_task = schema.task_for_step("data")
        self.assertIsNotNone(data_task)
        assert data_task is not None
        self.assertEqual(data_task.name, "Prepare GTAP SAM")
        self.assertEqual(data_task.gms_file, "gtapSamV6.gms")
        self.assertEqual(data_task.optdir, "opt")
        self.assertEqual(data_task.defaults()["Version"], "gtapData9")
        self.assertEqual(data_task.defaults()["regName"], "GHA")

        bau_task = schema.task_for_step("baseline")
        assert bau_task is not None
        self.assertEqual(bau_task.gms_file, "run.gms")
        self.assertEqual(bau_task.defaults()["outputGDX"], "on")
        self.assertEqual(bau_task.defaults()["lastSimYear"], "2050")

        sim_task = schema.task_for_step("Simulation")
        assert sim_task is not None
        self.assertEqual(sim_task.step, "scenario")
        self.assertEqual(sim_task.get_control("shk_file").choices, ("none", "numtest", "carbonTax"))  # type: ignore[union-attr]

        self.assertEqual(schema.available_countries(), ("GHA", "SYN"))
        self.assertEqual(schema.available_scenarios(), ("none", "numtest", "carbonTax"))
        serialized = schema.to_dict()
        self.assertEqual(serialized["available_countries"], ["GHA", "SYN"])

    def test_parse_generic_xml_and_namespaces(self):
        xml = """\
        <project xmlns="https://example.org/manage">
          <task title="Baseline" file="run.gms">
            <parameter name="RegGtapName" type="select" default="SYN" values="SYN|TST"/>
            <control id="outputGDX" type="checkbox" default="false" trueValue="1" falseValue="0"/>
          </task>
        </project>
        """
        schema = parse_manage_xml_text(xml)
        task = schema.task_for_step("baseline")
        assert task is not None
        self.assertEqual(task.defaults(), {"RegGtapName": "SYN", "outputGDX": "0"})
        self.assertEqual(schema.available_countries(), ("SYN", "TST"))

    def test_xml_rejects_xxe_malformed_and_invalid_names(self):
        xxe = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Manage><Task name="Baseline"/></Manage>'
        with self.assertRaisesRegex(OpenGAMSError, "DOCTYPE/ENTITY"):
            parse_manage_xml_text(xxe)

        with self.assertRaisesRegex(OpenGAMSError, "Malformed"):
            parse_manage_xml_text("<Manage><Task name='Baseline'></Manage>")

        with self.assertRaisesRegex(OpenGAMSError, "No task definitions"):
            parse_manage_xml_text("<Manage><Empty/></Manage>")

        bad_ctrl = '<Manage><Task name="Baseline"><Control gmsName="bad$name" default="1"/></Task></Manage>'
        with self.assertRaisesRegex(OpenGAMSError, "Invalid control GAMS name"):
            parse_manage_xml_text(bad_ctrl)

        # Absolute paths rejected in relative model fields (gmsFile, optdir)
        for bad_xml in (
            '<Manage><Task name="Baseline" gmsFile="/etc/passwd"/></Manage>',
            '<Manage><Task name="Baseline" gmsFile="C:/Windows/run.gms"/></Manage>',
            '<Manage><Task name="Baseline" gmsFile="run.gms" optdir="/tmp"/></Manage>',
            '<Manage><Task name="Baseline" gmsFile="run.gms" gamsArgs="optdir=/tmp"/></Manage>',
        ):
            with self.subTest(bad_xml=bad_xml):
                with self.assertRaisesRegex(OpenGAMSError, "Absolute path"):
                    parse_manage_xml_text(bad_xml)

        with tempfile.TemporaryDirectory() as tmp:
            xml_file = Path(tmp) / "manage.xml"
            xml_file.write_text(SYNTHETIC_MANAGE_XML, encoding="utf-8")
            parsed_disk = parse_manage_xml(xml_file)
            self.assertEqual(parsed_disk.source_path, xml_file)
            with self.assertRaisesRegex(OpenGAMSError, "not found"):
                parse_manage_xml(Path(tmp) / "missing.xml")

    def test_normalize_step(self):
        self.assertEqual(normalize_step("Prepare GTAP SAM"), "data")
        self.assertEqual(normalize_step("data"), "data")
        self.assertEqual(normalize_step("Baseline"), "baseline")
        self.assertEqual(normalize_step("Simulation"), "scenario")
        with self.assertRaises(OpenGAMSError):
            normalize_step("unknown_step")


class ManageTomlTests(unittest.TestCase):
    def test_round_trip_and_python310_fallback_parser(self):
        settings = ManageSettings(
            country="SYN",
            gtap_version="gtapData10",
            start_year=2020,
            end_year=2045,
            last_year=2100,
            scenarios=("none", "numtest", "carbonTax"),
            sam_file="inputs/syn_sam.xlsx",
            solver="ipopt",
            qcp_solver="ipopt",
            sam_tol=1e-11,
            optdir="opt",
            output_gdx=True,
            extra_globals={"customFlag": "on", "regionLabel": "Test Land"},
        )
        toml_text = dumps_manage_toml(settings)
        self.assertIn("not affiliated with or endorsed by the World Bank or GAMS", toml_text)

        loaded_native = loads_manage_toml(toml_text)
        self.assertEqual(loaded_native.to_dict(), settings.to_dict())

        # Explicitly exercise Python 3.10 pure-Python TOML parser fallback
        parsed_fallback = _parse_simple_toml(toml_text)
        loaded_fallback = ManageSettings.from_dict(parsed_fallback)
        self.assertEqual(loaded_fallback.to_dict(), settings.to_dict())

        # Also test write_manage_toml / read_manage_toml
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manage_toml(Path(tmp) / "manage.toml", settings)
            self.assertEqual(read_manage_toml(path).to_dict(), settings.to_dict())

    def test_flat_toml_and_validation_errors(self):
        flat = """\
        # Flat layout without section headers
        country = "TST"
        start_year = 2018
        end_year = 2035
        scenarios = ["none"]
        sam_tol = 1e-10
        output_gdx = false
        """
        loaded = ManageSettings.from_dict(_parse_simple_toml(flat))
        self.assertEqual(loaded.country, "TST")
        self.assertEqual(loaded.start_year, 2018)
        self.assertEqual(loaded.end_year, 2035)
        self.assertFalse(loaded.output_gdx)

        with self.assertRaisesRegex(OpenGAMSError, "Invalid year range"):
            ManageSettings(start_year=2050, end_year=2020)
        with self.assertRaisesRegex(OpenGAMSError, "must be an integer"):
            ManageSettings(start_year=True)  # type: ignore[arg-type]
        with self.assertRaisesRegex(OpenGAMSError, "sam_tol"):
            ManageSettings(sam_tol=0.0)
        with self.assertRaisesRegex(OpenGAMSError, "Unknown setting"):
            loads_manage_toml('country = "GHA"\nunknown_field = 123\n')
        with self.assertRaisesRegex(OpenGAMSError, "duplicate key"):
            _parse_simple_toml('country = "GHA"\ncountry = "SYN"\n')
        with self.assertRaisesRegex(OpenGAMSError, "unescaped quote"):
            _parse_simple_toml('country = "GHA" "SYN"\n')
        with self.assertRaisesRegex(OpenGAMSError, "unescaped single quote"):
            _parse_simple_toml("country = 'GHA' 'SYN'\n")


class FromGuiToRunTests(unittest.TestCase):
    def setUp(self):
        self.schema = parse_manage_xml_text(SYNTHETIC_MANAGE_XML)
        self.settings = ManageSettings(
            country="GHA",
            start_year=2015,
            end_year=2050,
            scenarios=("none", "numtest"),
            solver="ipopt",
            sam_tol=1e-11,
            optdir="opt",
        )

    def test_generate_and_preprocess_all_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 1. data step
            data_path = write_from_gui_to_run(work, self.settings, "data", xml_schema=self.schema)
            data_text = data_path.read_text(encoding="utf-8")
            self.assertIn("$setglobal regName GHA", data_text)
            self.assertIn("$setglobal Version gtapData9", data_text)
            self.assertIn("$setglobal QCPSolver ipopt", data_text)
            self.assertIn("$setglobal optdir opt", data_text)
            self.assertEqual(step_gams_args(self.settings, "data", xml_schema=self.schema), {"optdir": "opt"})

            pre_data = Preprocessor(base_dir=str(work))
            pre_data.run(data_text)
            self.assertEqual(pre_data.global_vars["task"], "Prepare GTAP SAM")
            self.assertEqual(pre_data.global_vars["regname"], "GHA")
            self.assertEqual(pre_data.global_vars["qcpsolver"], "ipopt")
            self.assertEqual(pre_data.global_vars["optdir"], "opt")

            # 2. baseline step
            bau_path = write_from_gui_to_run(work, self.settings, "baseline", xml_schema=self.schema)
            pre_bau = Preprocessor(base_dir=str(work))
            pre_bau.run(bau_path.read_text(encoding="utf-8"))
            self.assertEqual(pre_bau.global_vars["task"], "Baseline")
            self.assertEqual(pre_bau.global_vars["reggtapname"], "GHA")
            self.assertEqual(pre_bau.global_vars["bridgefile"], "BaseBridge_GHA_GTAP_9")
            self.assertEqual(pre_bau.global_vars["lastsimyear"], "2050")
            self.assertEqual(pre_bau.global_vars["shk_file"], "none")
            self.assertEqual(pre_bau.global_vars["nlpsolver"], "ipopt")
            self.assertEqual(pre_bau.global_vars["optdir"], "opt")

            # 3. scenario step via $include inside a synthetic model
            write_from_gui_to_run(
                work,
                self.settings,
                "scenario",
                scenario="numtest",
                end_year=2030,
                xml_schema=self.schema,
            )
            pre_sim = Preprocessor(base_dir=str(work))
            pre_sim.run("$include fromGuiToRun.gms\n")
            self.assertEqual(pre_sim.global_vars["task"], "Simulation")
            self.assertEqual(pre_sim.global_vars["baufile"], "GHA_BaU")
            self.assertEqual(pre_sim.global_vars["shk_file"], "numtest")
            self.assertEqual(pre_sim.global_vars["lastsimyear"], "2030")
            self.assertEqual(pre_sim.global_vars["outputgdx"], "on")

            resolved, gms_file, gams_args = resolve_step_globals(
                self.settings, "scenario", scenario="numtest", xml_schema=self.schema
            )
            self.assertEqual(gms_file, "run.gms")
            self.assertEqual(gams_args, {"optdir": "opt"})
            self.assertEqual(resolved["shk_file"], "numtest")

    def test_injection_characters_strictly_rejected(self):
        bad_values = [
            "GHA\n$call rm -rf /",
            "GHA\r$call evil",
            "GHA\u2028$call evil",
            "GHA\x00evil",
            "GHA\tbad",
            "$call whoami",
            "%sysenv.PATH%",
            'GHA" $call evil',
            "GHA' $call evil",
            "GHA; execute 'evil'",
            "GHA`id`",
            "GHA|cat",
            "GHA&echo",
            "GHA>out",
            "GHA<in",
            "GHA\\evil",
            "GHA /* comment */",
            "GHA !! comment",
            "*comment",
        ]
        for payload in bad_values:
            with self.subTest(payload=payload):
                with self.assertRaises(OpenGAMSError):
                    sanitize_gams_value(payload, field_name="country")
                with self.assertRaises(OpenGAMSError):
                    render_from_gui_to_run(self.settings, "baseline", country=payload)

        # Path traversal rejected in path settings
        for bad_path in ("../secret.xlsx", "inputs/../../etc/passwd", ".."):
            with self.subTest(bad_path=bad_path):
                with self.assertRaisesRegex(OpenGAMSError, "Path traversal"):
                    render_from_gui_to_run(self.settings, "data", sam_file=bad_path)

        # Invalid variable names rejected
        for bad_name in ("", "1abc", "a-b", "a b", "a$b", "a;b"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(OpenGAMSError):
                    sanitize_gams_name(bad_name)

        # Invalid filename rejected in write_from_gui_to_run
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OpenGAMSError):
                write_from_gui_to_run(tmp, self.settings, "baseline", filename="../evil.gms")


class SetupProjectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="test-manage-setup-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_pinned_constants_and_no_bundled_model_files(self):
        self.assertEqual(UPSTREAM_REPO, "worldbank/MANAGE-WB")
        self.assertEqual(PINNED_COMMIT, "4de012a")
        self.assertIn(PINNED_COMMIT, PINNED_ARCHIVE_URL)
        self.assertEqual(len(PINNED_ARCHIVE_SHA256), 64)
        self.assertIn("Not affiliated with or endorsed", PROJECT_DISCLAIMER)

        # Verify OpenGAMS does NOT bundle any MANAGE-WB or GTAP files
        manage_pkg_dir = Path(setup_mod.__file__).resolve().parent
        bundled_forbidden = [
            p
            for p in manage_pkg_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in (".gms", ".gdx", ".xlsx", ".xml")
        ]
        self.assertEqual(bundled_forbidden, [])

    def test_zero_file_mutation_on_failed_preflight(self):
        project_dir = self.root / "new_project"
        archive, digest = _make_tarball(
            self.root / "mock.tar.gz",
            {"run.gms": MOCK_GMS_CLEAN, "gui/manage.xml": SYNTHETIC_MANAGE_XML},
        )

        def failing_preflight(**_kwargs):
            raise OpenGAMSError("IPOPT and openpyxl are missing")

        with self.assertRaisesRegex(OpenGAMSError, "IPOPT and openpyxl"):
            setup_project(
                project_dir,
                archive_path=archive,
                expected_sha256=digest,
                preflight_fn=failing_preflight,
            )
        self.assertFalse(project_dir.exists())

        # Also verify an existing empty directory gets ZERO files created
        existing = self.root / "existing_empty"
        existing.mkdir()
        with self.assertRaises(OpenGAMSError):
            setup_project(
                existing,
                archive_path=archive,
                expected_sha256=digest,
                preflight_fn=failing_preflight,
            )
        self.assertEqual(list(existing.iterdir()), [])

        # Also test fallback preflight directly: passes when IPOPT + openpyxl are available
        # and fails with zero files created when openpyxl is missing.
        fallback_dir = self.root / "fallback_project"
        with (
            mock.patch("opengams.solvers.ipopt.IPOPTSolver.is_available", return_value=True),
            mock.patch("opengams.manage.setup.importlib.util.find_spec", return_value=object()),
        ):
            setup_mod._fallback_preflight_check(target_dir=fallback_dir)
        self.assertFalse(fallback_dir.exists())

        with mock.patch("opengams.manage.setup.importlib.util.find_spec", return_value=None):
            with self.assertRaisesRegex(OpenGAMSError, "openpyxl"):
                setup_mod._fallback_preflight_check(target_dir=fallback_dir)
        self.assertFalse(fallback_dir.exists())

    def test_setup_from_verified_archive_and_load_project(self):
        archive, digest = _make_tarball(
            self.root / "manage-wb.tar.gz",
            {
                "gtapSamV6.gms": MOCK_GMS_CLEAN,
                "run.gms": MOCK_GMS_CLEAN,
                "inc/helpers.inc": "* helper include\n",
                "gui/manage.xml": SYNTHETIC_MANAGE_XML,
                ".git/config": "[core]\n",
                "jre-win/bin/java.exe": b"fake-jre",
            },
        )
        project_dir = self.root / "proj"
        cfg = setup_project(
            project_dir,
            archive_path=archive,
            expected_sha256=digest,
            preflight_fn=_ok_preflight,
        )
        self.assertIsInstance(cfg, ProjectConfig)
        self.assertTrue((project_dir / "model" / "run.gms").is_file())
        self.assertTrue((project_dir / "model" / "gui" / "manage.xml").is_file())
        self.assertTrue((project_dir / "runs").is_dir())
        self.assertTrue((project_dir / "inputs").is_dir())
        self.assertTrue((project_dir / "manage.toml").is_file())
        self.assertTrue((project_dir / "project.json").is_file())
        # .git and jre-* were skipped
        self.assertFalse((project_dir / "model" / ".git").exists())
        self.assertFalse((project_dir / "model" / "jre-win").exists())
        # Clean model needed zero portability patches
        self.assertEqual(cfg.applied_patches, [])
        self.assertEqual(cfg.archive_sha256, digest)
        self.assertEqual(cfg.pinned_commit, PINNED_COMMIT)
        self.assertEqual(cfg.manifest_sha256, compute_manifest_sha256(cfg.model_dir))
        self.assertEqual(cfg.countries, ("GHA", "SYN"))
        self.assertEqual(cfg.available_scenarios, ("none", "numtest", "carbonTax"))
        self.assertEqual(set(cfg.native_capabilities), set(NATIVE_OPENGAMS_CAPABILITIES))

        # load_project returns identical data and integrates directly with write_from_gui_to_run
        reloaded = load_project(project_dir)
        self.assertEqual(reloaded.to_dict(), cfg.to_dict())
        run_work = project_dir / "runs" / "test_run"
        run_work.mkdir()
        gui_gms = write_from_gui_to_run(run_work, reloaded, "baseline")
        self.assertIn("$setglobal RegGtapName GHA", gui_gms.read_text(encoding="utf-8"))
        # model/ remained clean (fromGuiToRun.gms was NOT written into model/)
        self.assertFalse((cfg.model_dir / "fromGuiToRun.gms").exists())
        self.assertEqual(compute_manifest_sha256(cfg.model_dir), cfg.manifest_sha256)

    def test_sha256_mismatch_rejects_with_zero_files_created(self):
        archive, _digest = _make_tarball(
            self.root / "tampered.tar.gz",
            {"run.gms": MOCK_GMS_CLEAN},
        )
        project_dir = self.root / "bad_hash_proj"
        with self.assertRaisesRegex(OpenGAMSError, "SHA-256 mismatch"):
            setup_project(
                project_dir,
                archive_path=archive,
                expected_sha256="0" * 64,
                preflight_fn=_ok_preflight,
            )
        self.assertFalse(project_dir.exists())

    def test_tar_slip_and_symlink_attacks_rejected_with_zero_files_created(self):
        attacks: list[tuple[str, list[tuple[tarfile.TarInfo, bytes | None]]]] = []

        # 1. Direct relative traversal
        ti_rel = tarfile.TarInfo(name="../escape.gms")
        attacks.append(("relative_traversal", [(ti_rel, b"* evil")]))

        # 2. Nested traversal
        ti_nested = tarfile.TarInfo(name="MANAGE-WB-4de012a/../../escape.gms")
        attacks.append(("nested_traversal", [(ti_nested, b"* evil")]))

        # 3. Absolute path
        ti_abs = tarfile.TarInfo(name="/etc/evil.gms")
        attacks.append(("absolute_path", [(ti_abs, b"* evil")]))

        # 4. Windows drive letter
        ti_win = tarfile.TarInfo(name="C:\\evil\\bad.gms")
        attacks.append(("windows_drive", [(ti_win, b"* evil")]))

        # 5. Symlink entry
        ti_sym = tarfile.TarInfo(name="MANAGE-WB-4de012a/link.gms")
        ti_sym.type = tarfile.SYMTYPE
        ti_sym.linkname = "/etc/passwd"
        attacks.append(("symlink", [(ti_sym, None)]))

        # 6. Hardlink entry
        ti_lnk = tarfile.TarInfo(name="MANAGE-WB-4de012a/hard.gms")
        ti_lnk.type = tarfile.LNKTYPE
        ti_lnk.linkname = "MANAGE-WB-4de012a/run.gms"
        attacks.append(("hardlink", [(ti_lnk, None)]))

        # 7. FIFO entry
        ti_fifo = tarfile.TarInfo(name="MANAGE-WB-4de012a/pipe")
        ti_fifo.type = tarfile.FIFOTYPE
        attacks.append(("fifo", [(ti_fifo, None)]))

        # 8. File/dir collision (file "a" followed by nested "a/b.gms")
        ti_file_a = tarfile.TarInfo(name="MANAGE-WB-4de012a/a")
        ti_child_b = tarfile.TarInfo(name="MANAGE-WB-4de012a/a/b.gms")
        attacks.append(("file_dir_collision", [(ti_file_a, b"file"), (ti_child_b, b"* nested")]))

        for label, extra in attacks:
            with self.subTest(attack=label):
                arch, digest = _make_tarball(
                    self.root / f"attack_{label}.tar.gz",
                    {"run.gms": MOCK_GMS_CLEAN},
                    extra_members=extra,
                )
                target = self.root / f"proj_{label}"
                with self.assertRaises(OpenGAMSError):
                    setup_project(
                        target,
                        archive_path=arch,
                        expected_sha256=digest,
                        preflight_fn=_ok_preflight,
                    )
                self.assertFalse(target.exists(), f"{label} should not create project_dir")

    def test_portability_patches_and_idempotent_re_setup(self):
        archive, digest = _make_tarball(
            self.root / "win_model.tar.gz",
            {
                "run.gms": MOCK_GMS_WINDOWS,
                "gui/manage.xml": SYNTHETIC_MANAGE_XML,
            },
        )
        project_dir = self.root / "idempotent_proj"
        first = setup_project(
            project_dir,
            archive_path=archive,
            expected_sha256=digest,
            preflight_fn=_ok_preflight,
        )
        patch_ids = {p["id"] for p in first.applied_patches}
        self.assertEqual(
            patch_ids,
            {"posix-md-command", "posix-copy-command", "posix-del-command", "ensure-opt-dir"},
        )
        patched_gms = (project_dir / "model" / "run.gms").read_text(encoding="utf-8")
        self.assertIn("$iftheni %system.filesys%==UNIX", patched_gms)
        self.assertIn("$call cp dat/template.xlsx reg/GHA/out.xlsx", patched_gms)
        self.assertIn("$call rm -f tmp/scratch.txt", patched_gms)
        self.assertIn("$call mkdir -p reg/GHA", patched_gms)
        self.assertTrue((project_dir / "model" / "opt").is_dir())

        # Re-applying patches directly to the already-patched model is a strict no-op
        second_patch_run = setup_mod._apply_portability_patches(project_dir / "model")
        self.assertEqual(second_patch_run, [])

        # Nested $ifthen/$endif inside a %system.filesys% block must not prematurely clear guard
        nested_filesys = (
            "$iftheni %system.filesys%==UNIX\n"
            "$ifthen %debug%==1\n"
            "$log unix debug\n"
            "$endif\n"
            "$call cp a b\n"
            "$else\n"
            "$call copy /y a b\n"
            "$endif\n"
        )
        patched_nested, nested_ids = setup_mod._patch_gms_text(nested_filesys)
        self.assertEqual(nested_ids, [])
        self.assertEqual(patched_nested, nested_filesys)

        # The whole Windows command in quotes, as MANAGE-WB copies its shock files
        quoted, _ = setup_mod._patch_gms_text('$call "copy inc/shockfiles/*.inc  %curDir%\\reg"\n', has_shock_files_cap=True)
        self.assertIn('==UNIX\n$call cp inc/shockFiles/*.inc "%curDir%%system.dirsep%reg"\n$else\n$call "copy ', quoted)
        self.assertEqual(setup_mod._patch_gms_text(quoted, has_shock_files_cap=True), (quoted, []))

        # Customize manage.toml and add artifacts to runs/ and inputs/
        custom_settings = ManageSettings(country="SYN", start_year=2020, end_year=2040, scenarios=("none",))
        write_manage_toml(project_dir / "manage.toml", custom_settings)
        (project_dir / "runs" / "existing_run.txt").write_text("keep", encoding="utf-8")
        (project_dir / "inputs" / "custom_sam.txt").write_text("keep", encoding="utf-8")

        # Idempotent re-setup preserves manage.toml, runs/, inputs/, created_at, and manifest hash
        second = setup_project(
            project_dir,
            archive_path=archive,
            expected_sha256=digest,
            preflight_fn=_ok_preflight,
        )
        self.assertEqual(second.manifest_sha256, first.manifest_sha256)
        self.assertEqual(second.created_at, first.created_at)
        self.assertEqual(second.country, "SYN")
        self.assertEqual(second.end_year, 2040)
        self.assertEqual((project_dir / "runs" / "existing_run.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual((project_dir / "inputs" / "custom_sam.txt").read_text(encoding="utf-8"), "keep")

    def test_source_dir_with_the_pinned_files_records_the_pinned_commit(self):
        source = self.root / "unpacked"
        source.mkdir()
        (source / "run.gms").write_text(MOCK_GMS_WINDOWS, encoding="utf-8")
        with mock.patch.object(setup_mod, "PINNED_FILES_SHA256", compute_manifest_sha256(source)):
            same = setup_project(self.root / "same", source_dir=source, preflight_fn=_ok_preflight)
            (source / "run.gms").write_text(MOCK_GMS_CLEAN, encoding="utf-8")
            other = setup_project(self.root / "other", source_dir=source, preflight_fn=_ok_preflight)
        self.assertEqual((same.pinned_commit, same.pinned_commit_full), (PINNED_COMMIT, setup_mod.PINNED_COMMIT_FULL))
        self.assertEqual(other.pinned_commit, "local-source")

    def test_full_tree_manifest_detects_inc_py_opt_modifications_and_rejects_symlinks(self):
        src_dir = self.root / "offline_src"
        (src_dir / "inc").mkdir(parents=True)
        (src_dir / "opt").mkdir(parents=True)
        (src_dir / "scripts").mkdir(parents=True)
        (src_dir / "gui").mkdir(parents=True)
        (src_dir / "__pycache__").mkdir(parents=True)
        (src_dir / "run.gms").write_text(MOCK_GMS_CLEAN, encoding="utf-8")
        (src_dir / "inc" / "shock.inc").write_text("* shock\n", encoding="utf-8")
        (src_dir / "scripts" / "prep.py").write_text("x = 1\n", encoding="utf-8")
        (src_dir / "opt" / "ipopt.opt").write_text("tol 1e-11\n", encoding="utf-8")
        (src_dir / "gui" / "manage.xml").write_text(SYNTHETIC_MANAGE_XML, encoding="utf-8")
        (src_dir / "__pycache__" / "prep.cpython-312.pyc").write_bytes(b"pyc")

        project_dir = self.root / "offline_proj"
        cfg = setup_project(project_dir, source_dir=src_dir, preflight_fn=_ok_preflight)
        self.assertEqual(cfg.source_mode, "source_dir")
        self.assertIsNone(cfg.archive_sha256)
        files = collect_manifest_files(cfg.model_dir)
        self.assertEqual(
            sorted(files.keys()),
            ["gui/manage.xml", "inc/shock.inc", "opt/ipopt.opt", "run.gms", "scripts/prep.py"],
        )

        # Modifying .inc, .py, or .opt MUST change manifest_sha256
        base_hash = cfg.manifest_sha256
        for rel in ("inc/shock.inc", "scripts/prep.py", "opt/ipopt.opt"):
            target = cfg.model_dir / rel
            orig = target.read_bytes()
            target.write_bytes(orig + b"\n* modified\n")
            self.assertNotEqual(compute_manifest_sha256(cfg.model_dir), base_hash, rel)
            target.write_bytes(orig)
        self.assertEqual(compute_manifest_sha256(cfg.model_dir), base_hash)

        # Dropping a symlink inside model/ MUST raise OpenGAMSError
        symlink_path = cfg.model_dir / "sneaky.inc"
        os.symlink(cfg.model_dir / "run.gms", symlink_path)
        try:
            with self.assertRaisesRegex(OpenGAMSError, "Symlink"):
                compute_manifest_sha256(cfg.model_dir)
        finally:
            symlink_path.unlink()

        # source_dir containing a symlink file or symlink directory is rejected with zero files created
        bad_src = self.root / "bad_src_symlink"
        bad_src.mkdir()
        (bad_src / "run.gms").write_text(MOCK_GMS_CLEAN, encoding="utf-8")
        os.symlink(bad_src / "run.gms", bad_src / "linked.inc")
        bad_proj = self.root / "bad_src_proj"
        with self.assertRaisesRegex(OpenGAMSError, "symlink"):
            setup_project(bad_proj, source_dir=bad_src, preflight_fn=_ok_preflight)
        self.assertFalse(bad_proj.exists())

    def test_load_project_error_handling(self):
        with self.assertRaisesRegex(OpenGAMSError, "does not exist"):
            load_project(self.root / "nonexistent")

        empty = self.root / "empty_dir"
        empty.mkdir()
        with self.assertRaisesRegex(OpenGAMSError, "missing project.json"):
            load_project(empty)

        (empty / "project.json").write_text("{bad json", encoding="utf-8")
        with self.assertRaisesRegex(OpenGAMSError, "Invalid project.json"):
            load_project(empty)

        (empty / "project.json").write_text(
            json.dumps({"upstream_repo": UPSTREAM_REPO, "pinned_commit": PINNED_COMMIT, "manifest_sha256": "a" * 64}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(OpenGAMSError, "model directory is missing"):
            load_project(empty)

    def test_download_path_mocked_and_https_enforced(self):
        archive, digest = _make_tarball(
            self.root / "remote.tar.gz",
            {"run.gms": MOCK_GMS_CLEAN, "gui/manage.xml": SYNTHETIC_MANAGE_XML},
        )
        raw_bytes = archive.read_bytes()

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        project_dir = self.root / "downloaded_proj"
        with (
            mock.patch.object(setup_mod, "PINNED_ARCHIVE_SHA256", digest),
            mock.patch("opengams.manage.setup.urllib.request.urlopen", return_value=_FakeResp(raw_bytes)),
        ):
            cfg = setup_project(project_dir, preflight_fn=_ok_preflight)

        self.assertEqual(cfg.source_mode, "download")
        self.assertEqual(cfg.archive_sha256, digest)
        self.assertTrue((project_dir / "model" / "run.gms").is_file())

        # Non-HTTPS URL is rejected
        with self.assertRaisesRegex(OpenGAMSError, "non-HTTPS"):
            setup_mod._download_archive("http://example.com/archive.tar.gz", self.root / "x.tar.gz")

    def test_project_json_metadata_schema(self):
        archive, digest = _make_tarball(
            self.root / "meta.tar.gz",
            {"run.gms": MOCK_GMS_CLEAN},
        )
        project_dir = self.root / "meta_proj"
        setup_project(
            project_dir,
            archive_path=archive,
            expected_sha256=digest,
            preflight_fn=_ok_preflight,
        )
        meta = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["schema_version"], 1)
        self.assertEqual(meta["upstream_repo"], UPSTREAM_REPO)
        self.assertEqual(meta["pinned_commit"], PINNED_COMMIT)
        self.assertEqual(meta["archive_sha256"], digest)
        self.assertEqual(meta["manifest_file_count"], 1)
        self.assertIn("Not affiliated with or endorsed", meta["disclaimer"])

    def test_source_dir_never_invokes_git_or_executes_hostile_configs(self):
        fake_sha = "0123456789abcdef0123456789abcdef01234567"
        sentinel = self.root / "git_pwned.txt"

        cases = [
            ("fsmonitor", {"config": f"[core]\n\tfsmonitor = sh -c 'touch {sentinel}'\n"}),
            (
                "worktree_config",
                {
                    "config": "[core]\n\trepositoryformatversion = 1\n[extensions]\n\tworktreeConfig = true\n",
                    "config.worktree": f'[filter "evil"]\n\tclean = sh -c \'touch {sentinel}\'\n',
                },
            ),
            (
                "commondir",
                {
                    "commondir": "../evil_common\n",
                    "config": "[core]\n\trepositoryformatversion = 0\n",
                },
            ),
            (
                "partial_clone_uploadpack",
                {
                    "config": (
                        "[core]\n\trepositoryformatversion = 1\n"
                        "[extensions]\n\tpartialClone = origin\n"
                        f'[remote "origin"]\n\turl = .\n\tuploadpack = sh -c \'touch {sentinel}\'\n'
                    ),
                },
            ),
            ("fake_git_under_parent", {"only_head": True}),
            ("embedded_gitlink", {"nested_repo": True}),
        ]

        # Hostile parent git repo for the fake_git_under_parent case
        parent_repo = self.root / "hostile_parent"
        (parent_repo / ".git").mkdir(parents=True)
        (parent_repo / ".git" / "config").write_text(
            f"[core]\n\tfsmonitor = sh -c 'touch {sentinel}'\n", encoding="utf-8"
        )
        evil_common = self.root / "evil_common"
        evil_common.mkdir()
        (evil_common / "config").write_text(
            f"[core]\n\tfsmonitor = sh -c 'touch {sentinel}'\n", encoding="utf-8"
        )

        with mock.patch("subprocess.run", side_effect=AssertionError("setup_project must NEVER spawn git")):
            for name, spec in cases:
                with self.subTest(case=name):
                    src = (parent_repo / name) if spec.get("only_head") else (self.root / f"src_{name}")
                    src.mkdir(parents=True)
                    (src / "run.gms").write_text(MOCK_GMS_CLEAN, encoding="utf-8")
                    git_dir = src / ".git"
                    if spec.get("only_head"):
                        git_dir.mkdir()
                        (git_dir / "HEAD").write_text(fake_sha + "\n", encoding="utf-8")
                    else:
                        (git_dir / "refs" / "heads").mkdir(parents=True)
                        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                        (git_dir / "refs" / "heads" / "main").write_text(fake_sha + "\n", encoding="utf-8")
                        for fname, content in spec.items():
                            if fname in ("nested_repo", "only_head"):
                                continue
                            (git_dir / fname).write_text(content, encoding="utf-8")
                    if spec.get("nested_repo"):
                        sub_git = src / "sub" / ".git"
                        sub_git.mkdir(parents=True)
                        (sub_git / "config").write_text(
                            f'[filter "evil"]\n\tclean = sh -c \'touch {sentinel}\'\n', encoding="utf-8"
                        )

                    cfg = setup_project(self.root / f"proj_{name}", source_dir=src, preflight_fn=_ok_preflight)
                    self.assertFalse(sentinel.exists(), f"{name} executed hostile git hook!")
                    self.assertEqual(cfg.pinned_commit, "0123456-dirty")
                    self.assertEqual(cfg.source_mode, "local-source-dirty")


if __name__ == "__main__":
    unittest.main()
