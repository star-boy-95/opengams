"""Comprehensive tests for opengams.doctor, CLI `opengams doctor`, and fail-fast Excel pre-checks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from opengams._version import __version__
from opengams.cli import main as cli_main
from opengams.doctor import (
    CheckResult,
    DoctorReport,
    PreflightError,
    _ipopt_remediation,
    preflight_check,
    run_doctor,
)
from opengams.errors import OpenGAMSError
from opengams.gdx import excel
from opengams.gdx.binary import write_gdx
from opengams.gdx.model import GdxSymbol
from opengams.ir import ModelStatus, SolveResult, SolveStatus


_DiskUsage = namedtuple("usage", ["total", "used", "free"])
_HEALTHY_DISK = _DiskUsage(total=100 * 1024**3, used=20 * 1024**3, free=80 * 1024**3)
_LOW_DISK = _DiskUsage(total=10 * 1024**3, used=9900 * 1024**2, free=100 * 1024**2)


def _fake_module(name: str, **attrs: object) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, val in attrs.items():
        setattr(mod, key, val)
    return mod


def _snapshot_tree(root: Path) -> dict[str, tuple[bytes, int]]:
    """Return {relpath: (bytes, mtime_ns)} for every file under *root*."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[bytes, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            snap[rel] = (full.read_bytes(), full.stat().st_mtime_ns)
    return snap


class TestDoctorDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cge_install_hint_below_status(self):
        report = DoctorReport([CheckResult("openpyxl", "warn", "missing")], True, False, {}, 0)
        self.assertIn('pip install "opengams[ipopt,excel]"', report.format_text().splitlines()[3])

    def test_healthy_run_with_builtin_lp_smoke_and_no_stray_files(self) -> None:
        fake_openpyxl = _fake_module("openpyxl", __version__="3.1.5")
        fake_numpy = _fake_module("numpy", __version__="2.1.0")
        ipopt_info = {
            "available": True,
            "backend": "bundled",
            "library_path": "/opt/mock/libipopt.3.dylib",
            "version": "3.14.16",
            "reason": None,
        }

        def fake_ipopt_smoke() -> CheckResult:
            return CheckResult(
                name="smoke_ipopt",
                status="ok",
                summary="IPOPT NLP smoke solve passed in 4.2 ms (max residual 1.00e-12)",
                detail="Solver: ipopt; objective=0.500000",
                fix="",
            )

        with (
            mock.patch.dict(sys.modules, {"openpyxl": fake_openpyxl, "numpy": fake_numpy}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_info),
            mock.patch("opengams.doctor._check_smoke_ipopt", side_effect=fake_ipopt_smoke),
            # Probing solvers imports real packages (pyscipopt needs real numpy), so fake that too.
            mock.patch(
                "opengams.doctor._check_linear_solvers",
                return_value=CheckResult(name="linear_solvers", status="ok", summary="mocked", detail="", fix=""),
            ),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            report = run_doctor(manage=True, target_dir=self.tmp_dir, run_smoke=True)

        self.assertIsInstance(report, DoctorReport)
        self.assertTrue(report.ok)
        self.assertTrue(report.ready_for_manage)
        self.assertEqual(report.failures, [])
        self.assertLess(report.elapsed_seconds, 5.0)

        by_name = {c.name: c for c in report.checks}
        self.assertEqual(by_name["python"].status, "ok")
        self.assertEqual(by_name["opengams"].status, "ok")
        self.assertIn(__version__, by_name["opengams"].summary)
        self.assertEqual(by_name["ipopt"].status, "ok")
        self.assertIn("bundled", by_name["ipopt"].summary)
        self.assertIn("3.14.16", by_name["ipopt"].summary)
        self.assertIn("/opt/mock/libipopt.3.dylib", by_name["ipopt"].detail)
        self.assertEqual(by_name["openpyxl"].status, "ok")
        self.assertIn("3.1.5", by_name["openpyxl"].summary)
        self.assertEqual(by_name["disk_space"].status, "ok")
        self.assertEqual(by_name["write_permission"].status, "ok")
        self.assertEqual(by_name["smoke_lp"].status, "ok")
        self.assertEqual(by_name["smoke_ipopt"].status, "ok")
        # Write probe must leave ZERO stray files behind
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    def test_smoke_ipopt_passes_and_fails_on_residual(self) -> None:
        from opengams.doctor import _check_smoke_ipopt
        from opengams.solvers.registry import DEFAULT_REGISTRY

        ipopt_backend = DEFAULT_REGISTRY._solvers["ipopt"]

        # Exact solution of min (x-1)^2 + (y-2)^2 s.t. x+y=4 is x=1.5, y=2.5, z=0.5
        seen_reslim: list[float] = []

        def solve_exact(problem):
            seen_reslim.append(float(problem.options.get("reslim", 0.0)))
            primal = [0.0] * problem.num_vars
            for v in problem.variables:
                if v.full_name == "x":
                    primal[v.col] = 1.5
                elif v.full_name == "y":
                    primal[v.col] = 2.5
                elif v.full_name == "z":
                    primal[v.col] = 0.5
            return SolveResult(
                solver_name="ipopt",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.LOCALLY_OPTIMAL,
                objective_value=0.5,
                primal=primal,
                message="IPOPT: optimal",
            )

        def solve_inaccurate(problem):
            primal = [0.0] * problem.num_vars
            for v in problem.variables:
                if v.full_name == "x":
                    primal[v.col] = 1.6
                elif v.full_name == "y":
                    primal[v.col] = 2.5
                elif v.full_name == "z":
                    primal[v.col] = 0.5
            return SolveResult(
                solver_name="ipopt",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.LOCALLY_OPTIMAL,
                objective_value=0.5,
                primal=primal,
                message="IPOPT: inaccurate",
            )

        with (
            mock.patch.object(ipopt_backend, "is_available", return_value=True),
            mock.patch.object(ipopt_backend, "solve", side_effect=solve_exact),
        ):
            ok_res = _check_smoke_ipopt()
            self.assertEqual(ok_res.status, "ok")
            self.assertIn("passed", ok_res.summary)
            self.assertEqual(seen_reslim, [5.0])

        with (
            mock.patch.object(ipopt_backend, "is_available", return_value=True),
            # Inject the final result. A solver retry can otherwise repair the bad residual.
            mock.patch.object(DEFAULT_REGISTRY, "solve", lambda problem, solver_name: solve_inaccurate(problem)),
        ):
            bad_res = _check_smoke_ipopt()
            self.assertEqual(bad_res.status, "fail")

    def test_missing_ipopt_warn_by_default_fail_in_manage_mode(self) -> None:
        fake_openpyxl = _fake_module("openpyxl", __version__="3.1.5")
        missing_ipopt = {
            "available": False,
            "backend": None,
            "library_path": None,
            "version": None,
            "reason": "No IPOPT backend installed",
        }

        with (
            mock.patch.dict(sys.modules, {"openpyxl": fake_openpyxl}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=missing_ipopt),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            core_report = run_doctor(manage=False, target_dir=self.tmp_dir, run_smoke=False)
            manage_report = run_doctor(manage=True, target_dir=self.tmp_dir, run_smoke=False)

        self.assertTrue(core_report.ok)
        self.assertFalse(core_report.ready_for_manage)
        core_ipopt = next(c for c in core_report.checks if c.name == "ipopt")
        self.assertEqual(core_ipopt.status, "warn")
        self.assertIn('uv tool install "opengams[manage]"', core_ipopt.fix)
        self.assertIn('pip install "opengams[ipopt,excel]"', core_ipopt.fix)

        self.assertFalse(manage_report.ok)
        self.assertFalse(manage_report.ready_for_manage)
        manage_ipopt = next(c for c in manage_report.checks if c.name == "ipopt")
        self.assertEqual(manage_ipopt.status, "fail")

    def test_missing_openpyxl_warn_by_default_fail_in_manage_mode(self) -> None:
        ipopt_info = {
            "available": True,
            "backend": "cyipopt",
            "library_path": "/mock/cyipopt/__init__.py",
            "version": "1.5.0",
            "reason": None,
        }
        with (
            mock.patch.dict(sys.modules, {"openpyxl": None}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_info),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            core_report = run_doctor(manage=False, target_dir=self.tmp_dir, run_smoke=False)
            manage_report = run_doctor(manage=True, target_dir=self.tmp_dir, run_smoke=False)

        self.assertTrue(core_report.ok)
        self.assertFalse(core_report.ready_for_manage)
        core_xl = next(c for c in core_report.checks if c.name == "openpyxl")
        self.assertEqual(core_xl.status, "warn")
        self.assertIn('pip install "opengams[excel]"', core_xl.fix)

        self.assertFalse(manage_report.ok)
        self.assertFalse(manage_report.ready_for_manage)
        manage_xl = next(c for c in manage_report.checks if c.name == "openpyxl")
        self.assertEqual(manage_xl.status, "fail")

    def test_ipopt_backend_info_discovery_and_fallback(self) -> None:
        from opengams.doctor import _probe_ipopt_backend
        from opengams.solvers import ipopt as ipopt_mod

        custom_info = {
            "available": True,
            "backend": "system_capi",
            "library_path": "/usr/lib/libipopt.so.3",
            "version": "3.14.12",
            "reason": None,
        }
        with mock.patch.object(ipopt_mod, "ipopt_backend_info", create=True, return_value=custom_info):
            got = _probe_ipopt_backend()
        self.assertEqual(got, custom_info)

        # Fallback path: bundled opengams_ipopt + numpy
        fake_lib = self.tmp_dir / "libipopt.3.dylib"
        fake_lib.write_bytes(b"mock")
        fake_bundled = _fake_module(
            "opengams_ipopt",
            library_path=lambda: fake_lib,
            info=lambda: {"package_version": "0.4.0", "ipopt_version": "3.14.16"},
        )
        fake_numpy = _fake_module("numpy", __version__="2.0.0")
        with (
            mock.patch.dict(
                sys.modules,
                {
                    "opengams.solvers._ipopt_capi": None,
                    "opengams_ipopt": fake_bundled,
                    "numpy": fake_numpy,
                    "cyipopt": None,
                },
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("OPENGAMS_IPOPT_LIB", None)
            if hasattr(ipopt_mod, "ipopt_backend_info"):
                with mock.patch.object(ipopt_mod, "ipopt_backend_info", None):
                    got_bundled = _probe_ipopt_backend()
            else:
                got_bundled = _probe_ipopt_backend()
        self.assertTrue(got_bundled["available"])
        self.assertEqual(got_bundled["backend"], "bundled")
        self.assertEqual(got_bundled["version"], "3.14.16")

        # Fallback path: missing OPENGAMS_IPOPT_LIB file
        with (
            mock.patch.dict(
                sys.modules,
                {"opengams.solvers._ipopt_capi": None, "opengams_ipopt": None, "cyipopt": None, "numpy": fake_numpy},
            ),
            mock.patch.dict(os.environ, {"OPENGAMS_IPOPT_LIB": str(self.tmp_dir / "missing.so")}),
        ):
            if hasattr(ipopt_mod, "ipopt_backend_info"):
                with mock.patch.object(ipopt_mod, "ipopt_backend_info", None):
                    got_env_bad = _probe_ipopt_backend()
            else:
                got_env_bad = _probe_ipopt_backend()
        self.assertFalse(got_env_bad["available"])
        self.assertIn("OPENGAMS_IPOPT_LIB", got_env_bad["reason"])

    def test_unwritable_target_dir_and_file_target(self) -> None:
        ro_dir = self.tmp_dir / "readonly_dir"
        ro_dir.mkdir()
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: ro_dir.exists() and ro_dir.chmod(stat.S_IRWXU))

        with mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK):
            report = run_doctor(manage=False, target_dir=ro_dir, run_smoke=False)

        self.assertFalse(report.ok)
        perm_chk = next(c for c in report.checks if c.name == "write_permission")
        self.assertEqual(perm_chk.status, "fail")
        self.assertTrue(perm_chk.fix)

        # Passing a regular file as target_dir must also fail cleanly
        regular_file = self.tmp_dir / "not_a_dir.txt"
        regular_file.write_text("hello", encoding="utf-8")
        with mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK):
            file_report = run_doctor(manage=False, target_dir=regular_file, run_smoke=False)
        self.assertFalse(file_report.ok)
        file_perm = next(c for c in file_report.checks if c.name == "write_permission")
        self.assertEqual(file_perm.status, "fail")

    def test_low_disk_space_fails_check(self) -> None:
        with mock.patch("shutil.disk_usage", return_value=_LOW_DISK):
            report = run_doctor(manage=False, target_dir=self.tmp_dir, run_smoke=False, min_free_mb=500)

        self.assertFalse(report.ok)
        disk_chk = next(c for c in report.checks if c.name == "disk_space")
        self.assertEqual(disk_chk.status, "fail")
        self.assertIn("Low disk space", disk_chk.summary)
        self.assertIn("MB", disk_chk.fix)

        with self.assertRaises(OpenGAMSError):
            run_doctor(min_free_mb=-1)

    def test_os_aware_remediation_and_no_implied_endorsement(self) -> None:
        win_fix = _ipopt_remediation("Windows")
        mac_fix = _ipopt_remediation("Darwin")
        lin_fix = _ipopt_remediation("Linux")

        self.assertIn("ipopt-3.dll", win_fix)
        self.assertIn("libipopt.3.dylib", mac_fix)
        self.assertIn("libipopt.so.3", lin_fix)
        for text in (win_fix, mac_fix, lin_fix):
            self.assertIn('uv tool install "opengams[manage]"', text)
            self.assertIn('pip install "opengams[ipopt,excel]"', text)
            self.assertIn("--find-links", text)
            self.assertNotIn("endorsed", text.lower())
            self.assertNotIn("official", text.lower())

    def test_json_output_and_cli_exit_codes(self) -> None:
        fake_openpyxl = _fake_module("openpyxl", __version__="3.1.5")
        fake_numpy = _fake_module("numpy", __version__="2.1.0")
        ipopt_ok = {
            "available": True,
            "backend": "bundled",
            "library_path": "/mock/libipopt.so.3",
            "version": "3.14.16",
            "reason": None,
        }
        ipopt_missing = {
            "available": False,
            "backend": None,
            "library_path": None,
            "version": None,
            "reason": "missing",
        }

        # 1. Core doctor passes (exit 0) even without IPOPT/openpyxl
        with (
            mock.patch.dict(sys.modules, {"openpyxl": None}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_missing),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            code, stdout, _ = self._run_cli(["doctor", "--no-smoke", "--dir", str(self.tmp_dir), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(stdout)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["ready_for_manage"])
            self.assertEqual(
                set(payload.keys()),
                {"ok", "ready_for_manage", "platform_info", "elapsed_seconds", "checks"},
            )
            for item in payload["checks"]:
                self.assertEqual(set(item.keys()), {"name", "status", "summary", "detail", "fix"})
                self.assertIn(item["status"], ("ok", "warn", "fail"))

            # 2. --manage fails (exit 1) when IPOPT/openpyxl missing, still emits valid JSON
            code_m, stdout_m, _ = self._run_cli(
                ["doctor", "--manage", "--no-smoke", "--dir", str(self.tmp_dir), "--json"]
            )
            self.assertEqual(code_m, 1)
            payload_m = json.loads(stdout_m)
            self.assertFalse(payload_m["ok"])
            self.assertFalse(payload_m["ready_for_manage"])

        # 3. --manage passes (exit 0) when IPOPT + openpyxl are available
        with (
            mock.patch.dict(sys.modules, {"openpyxl": fake_openpyxl, "numpy": fake_numpy}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_ok),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            code_ok, stdout_ok, _ = self._run_cli(
                ["doctor", "--manage", "--no-smoke", "--dir", str(self.tmp_dir)]
            )
            self.assertEqual(code_ok, 0)
            self.assertIn("OpenGAMS Doctor", stdout_ok)
            self.assertIn("MANAGE workflows: READY", stdout_ok)

        # 4. Low disk space fails core doctor (exit 1)
        with mock.patch("shutil.disk_usage", return_value=_LOW_DISK):
            code_low, _, _ = self._run_cli(["doctor", "--no-smoke", "--dir", str(self.tmp_dir)])
            self.assertEqual(code_low, 1)

    def test_cli_subprocess_entrypoint(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "opengams.cli", "doctor", "--no-smoke", "--json", "--dir", str(self.tmp_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertIn(proc.returncode, (0, 1))
        parsed = json.loads(proc.stdout)
        self.assertIn("checks", parsed)
        self.assertIn("platform_info", parsed)


class TestPreflightZeroMutations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)

    def test_preflight_missing_deps_fast_and_zero_file_mutations(self) -> None:
        existing_file = self.tmp_dir / "keep.txt"
        existing_file.write_text("unchanged-content", encoding="utf-8")
        before_snap = _snapshot_tree(self.tmp_dir)
        before_dir_mtime = self.tmp_dir.stat().st_mtime_ns
        uncreated_project = self.tmp_dir / "new_project" / "nested"

        missing_ipopt = {
            "available": False,
            "backend": None,
            "library_path": None,
            "version": None,
            "reason": "IPOPT missing",
        }

        t0 = time.perf_counter()
        with (
            mock.patch.dict(sys.modules, {"openpyxl": None}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=missing_ipopt),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            with self.assertRaises(PreflightError) as ctx:
                preflight_check(require_ipopt=True, require_excel=True, target_dir=uncreated_project)
        elapsed = time.perf_counter() - t0

        self.assertIsInstance(ctx.exception, OpenGAMSError)
        self.assertLess(elapsed, 5.0)
        msg = str(ctx.exception)
        self.assertIn("[ipopt]", msg)
        self.assertIn("[openpyxl]", msg)
        self.assertIn("Fix:", msg)
        self.assertEqual({c.name for c in ctx.exception.report.failures}, {"ipopt", "openpyxl"})

        # ZERO files or directories created, existing files & dir mtime untouched
        self.assertFalse(uncreated_project.exists())
        self.assertFalse((self.tmp_dir / "new_project").exists())
        self.assertEqual(_snapshot_tree(self.tmp_dir), before_snap)
        self.assertEqual(self.tmp_dir.stat().st_mtime_ns, before_dir_mtime)

    def test_preflight_pass_also_creates_zero_files(self) -> None:
        fake_openpyxl = _fake_module("openpyxl", __version__="3.1.5")
        fake_numpy = _fake_module("numpy", __version__="2.1.0")
        ipopt_ok = {
            "available": True,
            "backend": "bundled",
            "library_path": "/mock/libipopt.so.3",
            "version": "3.14.16",
            "reason": None,
        }
        before_dir_mtime = self.tmp_dir.stat().st_mtime_ns
        uncreated_dir = self.tmp_dir / "will_not_be_created"

        with (
            mock.patch.dict(sys.modules, {"openpyxl": fake_openpyxl, "numpy": fake_numpy}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_ok),
            mock.patch("shutil.disk_usage", return_value=_HEALTHY_DISK),
        ):
            report = preflight_check(require_ipopt=True, require_excel=True, target_dir=uncreated_dir)

        self.assertTrue(report.ok)
        self.assertTrue(report.ready_for_manage)
        self.assertLess(report.elapsed_seconds, 5.0)
        self.assertFalse(uncreated_dir.exists())
        self.assertEqual(list(self.tmp_dir.iterdir()), [])
        self.assertEqual(self.tmp_dir.stat().st_mtime_ns, before_dir_mtime)

    def test_preflight_unwritable_and_low_disk(self) -> None:
        fake_openpyxl = _fake_module("openpyxl", __version__="3.1.5")
        ipopt_ok = {
            "available": True,
            "backend": "cyipopt",
            "library_path": "/mock/cyipopt.py",
            "version": "1.5.0",
            "reason": None,
        }
        ro_dir = self.tmp_dir / "ro"
        ro_dir.mkdir()
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: ro_dir.exists() and ro_dir.chmod(stat.S_IRWXU))

        with (
            mock.patch.dict(sys.modules, {"openpyxl": fake_openpyxl}),
            mock.patch("opengams.doctor._probe_ipopt_backend", return_value=ipopt_ok),
            mock.patch("shutil.disk_usage", return_value=_LOW_DISK),
        ):
            with self.assertRaises(PreflightError) as ctx:
                preflight_check(target_dir=ro_dir / "child", min_free_mb=500)

        failed_names = {c.name for c in ctx.exception.report.failures}
        self.assertEqual(failed_names, {"disk_space", "write_permission"})


class TestGdxxrwExcelFailFast(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)

    def _make_sample_gdx(self, name: str = "input.gdx") -> Path:
        gdx_path = self.tmp_dir / name
        sym = GdxSymbol("p", "par", 1, domain=["*"])
        sym.records[("a",)] = 42.0
        write_gdx(str(gdx_path), [sym])
        return gdx_path

    def test_gdxxrw_gdx_to_excel_missing_openpyxl_does_not_mutate_existing_workbook(self) -> None:
        self._make_sample_gdx("input.gdx")
        template = self.tmp_dir / "template.xlsx"
        sentinel = b"ORIGINAL-TEMPLATE-BYTES-MUST-NOT-BE-TOUCHED"
        template.write_bytes(sentinel)
        before_snap = _snapshot_tree(self.tmp_dir)

        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.run_gdxxrw("gdxxrw input.gdx o=template.xlsx par=p rng=Sheet1!A1 rdim=1", str(self.tmp_dir))

        self.assertEqual(template.read_bytes(), sentinel)
        self.assertEqual(_snapshot_tree(self.tmp_dir), before_snap)

    def test_gdxxrw_gdx_to_new_excel_missing_openpyxl_creates_zero_files(self) -> None:
        self._make_sample_gdx("input.gdx")
        before_snap = _snapshot_tree(self.tmp_dir)

        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.run_gdxxrw("gdxxrw input.gdx o=brand_new.xlsx par=p rng=Sheet1!A1 rdim=1", str(self.tmp_dir))

        self.assertFalse((self.tmp_dir / "brand_new.xlsx").exists())
        self.assertEqual(_snapshot_tree(self.tmp_dir), before_snap)

    def test_gdxxrw_excel_to_gdx_missing_openpyxl_creates_zero_files(self) -> None:
        workbook = self.tmp_dir / "source.xlsx"
        workbook.write_bytes(b"SOURCE-XLSX-BYTES")
        before_snap = _snapshot_tree(self.tmp_dir)

        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.run_gdxxrw("gdxxrw source.xlsx o=output.gdx par=p rng=Sheet1!A1 rdim=1", str(self.tmp_dir))

        self.assertFalse((self.tmp_dir / "output.gdx").exists())
        self.assertEqual(_snapshot_tree(self.tmp_dir), before_snap)

    def test_overlay_and_put_cells_fail_fast_without_mutating_existing_workbook(self) -> None:
        existing = self.tmp_dir / "existing.xlsx"
        sentinel = b"EXISTING-WORKBOOK-SENTINEL"
        existing.write_bytes(sentinel)
        sym = GdxSymbol("p", "par", 1, domain=["*"])
        sym.records[("a",)] = 1.0
        before_snap = _snapshot_tree(self.tmp_dir)

        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.overlay(str(existing), [(sym, "Sheet1!A1", 1)])
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.put_cells(str(existing), [("Sheet1", 1, 1, "hello")])
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.overlay(str(self.tmp_dir / "new_overlay.xlsx"), [(sym, "Sheet1!A1", 1)])
            with self.assertRaisesRegex(OpenGAMSError, r'pip install "opengams\[excel\]"'):
                excel.put_cells(str(self.tmp_dir / "new_put.xlsx"), [("Sheet1", 1, 1, "hello")])

        self.assertEqual(existing.read_bytes(), sentinel)
        self.assertEqual(_snapshot_tree(self.tmp_dir), before_snap)


if __name__ == "__main__":
    unittest.main()
