"""Environment diagnostics and fail-fast preflight checks for OpenGAMS."""

from __future__ import annotations

import ctypes
import importlib
import importlib.metadata
import os
import platform
import secrets
import shutil
import stat
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional, Union

from opengams._version import __version__
from opengams.errors import OpenGAMSError

CheckStatus = Literal["ok", "warn", "fail"]

MIN_PYTHON_VERSION = (3, 10)
OPTIONAL_LINEAR_SOLVERS = ("highs", "scipy", "scip", "clarabel", "glpk")
SMOKE_RESIDUAL_TOL = 1e-6

_SMOKE_LP_SOURCE = """
Option reslim = 5;
Positive Variables x, y;
Variable z;
Equations obj, c1, c2;
obj.. z =e= 2*x + 3*y;
c1..  x + 2*y =g= 6;
c2..  2*x + y =g= 6;
Model smoke_lp / all /;
Solve smoke_lp using lp minimizing z;
"""

_SMOKE_NLP_SOURCE = """
Option reslim = 5;
Variables x, y, z;
x.l = 0.5;
y.l = 0.5;
Equations obj, c1;
obj.. z =e= sqr(x - 1) + sqr(y - 2);
c1..  x + y =e= 4;
Model smoke_nlp / all /;
Solve smoke_nlp using nlp minimizing z;
"""


@dataclass(frozen=True)
class CheckResult:
    """Result of a single environment or preflight diagnostic check."""

    name: str
    status: CheckStatus
    summary: str
    detail: str = ""
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Structured diagnostic report returned by :func:`run_doctor` and :func:`preflight_check`."""

    checks: list[CheckResult]
    ok: bool
    ready_for_manage: bool
    platform_info: dict[str, str]
    elapsed_seconds: float

    @property
    def failures(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def warnings(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == "warn"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "ready_for_manage": self.ready_for_manage,
            "platform_info": dict(self.platform_info),
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "checks": [c.to_dict() for c in self.checks],
        }

    def format_text(self) -> str:
        sys_name = self.platform_info.get("system", "unknown")
        arch = self.platform_info.get("machine", "unknown")
        py_ver = self.platform_info.get("python_version", "unknown")
        og_ver = self.platform_info.get("opengams_version", __version__)
        core_badge = "READY" if self.ok else "NOT READY"
        manage_badge = "READY" if self.ready_for_manage else "NOT READY"

        missing = [c.name for c in self.checks if c.name in ("ipopt", "openpyxl") and c.status != "ok"]
        advice = (f'CGE with Excel needs {", ".join(missing)}. Run pip install "opengams[ipopt,excel]"'
                  if missing else "")
        lines = [
            f"OpenGAMS Doctor (v{og_ver})",
            f"Platform: {sys_name} ({arch}) | Python {py_ver}",
            f"Status: {core_badge} | MANAGE workflows: {manage_badge} | Elapsed: {self.elapsed_seconds:.3f}s",
            *([advice] if advice else []),
            "",
        ]
        tag_map = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]"}
        for chk in self.checks:
            tag = tag_map.get(chk.status, f"[{chk.status.upper()}]")
            lines.append(f"{tag} {chk.name:<18} {chk.summary}")
            if chk.detail:
                lines.append(f"       Detail: {chk.detail}")
            if chk.fix:
                lines.append(f"       Fix:    {chk.fix}")
        return "\n".join(lines)


class PreflightError(OpenGAMSError):
    """Raised by :func:`preflight_check` when required dependencies or target checks fail."""

    def __init__(self, report: DoctorReport) -> None:
        self.report = report
        lines = [
            "OpenGAMS preflight check failed; no project files were created or modified.",
            "Failing checks:",
        ]
        for chk in report.failures:
            lines.append(f"  - [{chk.name}] {chk.summary}")
            if chk.detail:
                lines.append(f"      Detail: {chk.detail}")
            if chk.fix:
                lines.append(f"      Fix:    {chk.fix}")
        lines.append("Run `opengams doctor --manage` for a full environment diagnostic.")
        super().__init__("\n".join(lines))


# ---------------------------------------------------------------------------
# OS-aware remediation helpers
# ---------------------------------------------------------------------------


def _os_key(system_name: Optional[str] = None) -> str:
    raw = (system_name if system_name is not None else platform.system()).strip().lower()
    if raw.startswith("win"):
        return "windows"
    if raw == "darwin" or raw.startswith("mac"):
        return "macos"
    return "linux"


def _ipopt_remediation(system_name: Optional[str] = None) -> str:
    os_name = _os_key(system_name)
    if os_name == "windows":
        lib_hint = r'set OPENGAMS_IPOPT_LIB=C:\path\to\ipopt-3.dll'
        wheel_hint = r'pip install --find-links C:\path\to\wheels opengams-ipopt numpy'
    elif os_name == "macos":
        lib_hint = "export OPENGAMS_IPOPT_LIB=/path/to/libipopt.3.dylib"
        wheel_hint = "pip install --find-links /path/to/wheels opengams-ipopt numpy"
    else:
        lib_hint = "export OPENGAMS_IPOPT_LIB=/path/to/libipopt.so.3"
        wheel_hint = "pip install --find-links /path/to/wheels opengams-ipopt numpy"

    return (
        'Install IPOPT support with `uv tool install "opengams[manage]"` or '
        '`pip install "opengams[ipopt,excel]"`; '
        f"or install a prebuilt wheel with `{wheel_hint}`; "
        f"or point to a local IPOPT shared library via `{lib_hint}`."
    )


def _excel_remediation(system_name: Optional[str] = None) -> str:
    _ = _os_key(system_name)
    return (
        'Install Excel support with `pip install "opengams[excel]"` '
        'or `uv tool install "opengams[manage]"` (or `pip install "opengams[ipopt,excel]"`).'
    )


def _linear_solvers_remediation() -> str:
    return 'Optional: install fast LP/MIP solvers with `pip install "opengams[solvers]"` (HiGHS + SciPy).'


def _permission_remediation(path: Path, system_name: Optional[str] = None) -> str:
    os_name = _os_key(system_name)
    if os_name == "windows":
        return f'Grant write permissions to "{path}" or choose a writable directory with `--dir <path>`.'
    return f'Make "{path}" writable (e.g. `chmod u+rwx "{path}"`) or choose another directory with `--dir <path>`.'


# ---------------------------------------------------------------------------
# Safe module & environment probes
# ---------------------------------------------------------------------------


def _try_import(module_name: str) -> tuple[Optional[Any], Optional[str]]:
    """Safely import *module_name*, handling mocked ``sys.modules[name] = None`` cleanly."""
    if module_name in sys.modules:
        mod = sys.modules[module_name]
        if mod is None:
            return None, f"Module {module_name!r} is not installed"
        return mod, None
    try:
        return importlib.import_module(module_name), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _package_version(dist_name: str, module: Optional[Any] = None) -> Optional[str]:
    if module is not None:
        ver = getattr(module, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _collect_platform_info() -> dict[str, str]:
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "opengams_version": __version__,
    }


def _probe_ipopt_backend() -> dict[str, Any]:
    """Query ``ipopt_backend_info()`` if available, else probe ``opengams_ipopt`` / ``cyipopt`` / ``numpy``."""
    info_fn = None
    try:
        from opengams.solvers import ipopt as ipopt_mod

        info_fn = getattr(ipopt_mod, "ipopt_backend_info", None)
    except Exception:
        info_fn = None

    if info_fn is None:
        capi_mod, _ = _try_import("opengams.solvers._ipopt_capi")
        if capi_mod is not None:
            info_fn = getattr(capi_mod, "ipopt_backend_info", None)

    if callable(info_fn):
        try:
            raw = info_fn()
            if isinstance(raw, dict):
                return {
                    "available": bool(raw.get("available", False)),
                    "backend": raw.get("backend"),
                    "library_path": raw.get("library_path"),
                    "version": raw.get("version"),
                    "reason": raw.get("reason"),
                }
        except Exception as exc:
            return {
                "available": False,
                "backend": None,
                "library_path": None,
                "version": None,
                "reason": f"ipopt_backend_info() raised {type(exc).__name__}: {exc}",
            }

    return _probe_ipopt_fallback()


def _probe_ipopt_fallback() -> dict[str, Any]:
    """Fallback IPOPT probe when ``ipopt_backend_info()`` is not yet present."""
    numpy_mod, _ = _try_import("numpy")
    has_numpy = numpy_mod is not None

    env_lib = os.environ.get("OPENGAMS_IPOPT_LIB", "").strip()
    if env_lib:
        env_path = Path(env_lib)
        if not env_path.is_file():
            return {
                "available": False,
                "backend": None,
                "library_path": env_lib,
                "version": None,
                "reason": f"OPENGAMS_IPOPT_LIB does not point to an existing file: {env_lib}",
            }
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": str(env_path),
                "version": None,
                "reason": "numpy is not installed (required for OpenGAMS IPOPT interface)",
            }
        try:
            ctypes.CDLL(str(env_path))
        except OSError as exc:
            return {
                "available": False,
                "backend": None,
                "library_path": str(env_path),
                "version": None,
                "reason": f"Failed to load OPENGAMS_IPOPT_LIB ({env_path}): {exc}",
            }
        return {
            "available": True,
            "backend": "system_capi",
            "library_path": str(env_path),
            "version": None,
            "reason": None,
        }

    bundled_mod, _ = _try_import("opengams_ipopt")
    if bundled_mod is not None:
        bundled_info: dict[str, Any] = {}
        info_callable = getattr(bundled_mod, "info", None)
        if callable(info_callable):
            try:
                res = info_callable()
                if isinstance(res, dict):
                    bundled_info = res
            except Exception:
                bundled_info = {}
        lib_path_str: Optional[str] = None
        lib_fn = getattr(bundled_mod, "library_path", None)
        if callable(lib_fn):
            try:
                lib_candidate = Path(lib_fn())
                if lib_candidate.is_file():
                    lib_path_str = str(lib_candidate)
            except (FileNotFoundError, OSError, TypeError):
                lib_path_str = None
        if lib_path_str:
            ipopt_ver = bundled_info.get("ipopt_version") or bundled_info.get("package_version")
            if not has_numpy:
                return {
                    "available": False,
                    "backend": None,
                    "library_path": lib_path_str,
                    "version": ipopt_ver,
                    "reason": "numpy is not installed (required for OpenGAMS IPOPT interface)",
                }
            return {
                "available": True,
                "backend": "bundled",
                "library_path": lib_path_str,
                "version": ipopt_ver,
                "reason": None,
            }

    cyipopt_mod, _ = _try_import("cyipopt")
    if cyipopt_mod is not None:
        cy_ver = _package_version("cyipopt", cyipopt_mod)
        cy_file = getattr(cyipopt_mod, "__file__", None)
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": str(cy_file) if cy_file else None,
                "version": cy_ver,
                "reason": "numpy is not installed (required for OpenGAMS IPOPT interface)",
            }
        return {
            "available": True,
            "backend": "cyipopt",
            "library_path": str(cy_file) if cy_file else None,
            "version": cy_ver,
            "reason": None,
        }

    if not has_numpy:
        reason = "Neither IPOPT (opengams-ipopt / cyipopt) nor numpy is installed"
    else:
        reason = "No IPOPT backend found (neither opengams-ipopt nor cyipopt is installed)"
    return {
        "available": False,
        "backend": None,
        "library_path": None,
        "version": None,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Individual diagnostic checks
# ---------------------------------------------------------------------------


def _check_python() -> CheckResult:
    ver_info = sys.version_info
    ver_str = f"{ver_info.major}.{ver_info.minor}.{ver_info.micro}"
    if (ver_info.major, ver_info.minor) >= MIN_PYTHON_VERSION:
        return CheckResult(
            name="python",
            status="ok",
            summary=f"Python {ver_str}",
            detail=f"Executable: {sys.executable}",
            fix="",
        )
    req = f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
    return CheckResult(
        name="python",
        status="fail",
        summary=f"Python {ver_str} is unsupported (requires >= {req})",
        detail=f"Executable: {sys.executable}",
        fix=f"Install Python {req}+ (e.g. `uv python install 3.12`) and reinstall OpenGAMS.",
    )


def _check_engine() -> CheckResult:
    """Which engine runs a program, and why it is Python if it is."""
    from opengams import _backend

    try:
        mode = _backend.choice()
    except OpenGAMSError as exc:
        return CheckResult("engine", "fail", str(exc), fix="Set OPENGAMS_BACKEND=python")
    install = f"pip install opengams-fast=={__version__}"
    try:
        engine, reason, absent = _backend.load(), "", False
    except (ImportError, OSError) as exc:
        engine, reason, absent = None, str(exc), _backend.absent(exc)
        if absent and not _backend.without_engine(reason):
            reason = f"opengams-fast, the faster Rust engine, is not installed. {install} adds it"
    python = f"Engine: Python {__version__}"
    if mode == "python":
        detail = "OPENGAMS_BACKEND=python: every program runs in the Python engine"
        if engine:
            detail += f". Clear it to use Rust {engine.__version__}, which is installed"
        return CheckResult("engine", "ok", python, detail)
    if engine is None and mode == "auto":
        if absent and not _backend.chosen():
            return CheckResult("engine", "ok", python, reason)
        return CheckResult(
            "engine", "warn", python, f"The Rust engine cannot be used: {reason}",
            _backend.advice(reason),
        )
    if engine is None:
        return CheckResult(
            "engine", "fail", "OPENGAMS_BACKEND=rust, but the Rust engine cannot be used",
            reason, _backend.advice(reason),
        )
    limit = _backend.verification_limit(engine)
    detail = "OPENGAMS_BACKEND=rust: programs that Rust cannot run stop with an error"
    if mode == "auto":
        detail = "Programs that Rust cannot run use Python, and a message says why"
    return CheckResult("engine", "warn" if limit else "ok", f"Engine: Rust {engine.__version__}", limit or detail)


def _check_opengams() -> CheckResult:
    return CheckResult(
        name="opengams",
        status="ok",
        summary=f"OpenGAMS {__version__}",
        detail="Core compiler, runtime, and built-in solvers available",
        fix="",
    )


def _check_ipopt(*, required: bool) -> tuple[CheckResult, bool]:
    info = _probe_ipopt_backend()
    if info["available"]:
        backend = info.get("backend") or "unknown"
        version = info.get("version")
        lib_path = info.get("library_path")
        summary_parts = [f"IPOPT available ({backend})"]
        if version:
            summary_parts.append(f"v{version}")
        detail_parts = []
        if lib_path:
            detail_parts.append(f"library: {lib_path}")
        numpy_mod, _ = _try_import("numpy")
        numpy_ver = _package_version("numpy", numpy_mod)
        if numpy_ver:
            detail_parts.append(f"numpy: {numpy_ver}")
        return (
            CheckResult(
                name="ipopt",
                status="ok",
                summary=" ".join(summary_parts),
                detail="; ".join(detail_parts),
                fix="",
            ),
            True,
        )

    reason = info.get("reason") or "IPOPT backend is unavailable"
    lib_path = info.get("library_path")
    detail = f"{reason} (path: {lib_path})" if lib_path and lib_path not in reason else reason
    return (
        CheckResult(
            name="ipopt",
            status="fail" if required else "warn",
            summary="IPOPT is not available",
            detail=detail,
            fix=_ipopt_remediation(),
        ),
        False,
    )


def _check_openpyxl(*, required: bool) -> tuple[CheckResult, bool]:
    mod, err = _try_import("openpyxl")
    if mod is not None:
        ver = _package_version("openpyxl", mod) or "unknown"
        return (
            CheckResult(
                name="openpyxl",
                status="ok",
                summary=f"openpyxl {ver} available",
                detail="Excel (.xlsx/.xlsm) reading and writing enabled",
                fix="",
            ),
            True,
        )
    return (
        CheckResult(
            name="openpyxl",
            status="fail" if required else "warn",
            summary="openpyxl is not installed",
            detail=err or "Excel workbook I/O (gdxxrw and spreadsheet outputs) requires openpyxl.",
            fix=_excel_remediation(),
        ),
        False,
    )


def _check_linear_solvers() -> CheckResult:
    from opengams.solvers.registry import DEFAULT_REGISTRY

    available: list[str] = []
    missing: list[str] = []
    for name in OPTIONAL_LINEAR_SOLVERS:
        backend = DEFAULT_REGISTRY._solvers.get(name)
        is_avail = False
        if backend is not None:
            try:
                is_avail = bool(backend.is_available())
            except (ImportError, ValueError, OSError):
                is_avail = False
        if is_avail:
            available.append(name)
        else:
            missing.append(name)

    if available:
        detail = (
            f"Not installed: {', '.join(missing)}"
            if missing
            else "All optional linear solvers detected"
        )
        return CheckResult(
            name="linear_solvers",
            status="ok",
            summary=f"Available: {', '.join(available)}",
            detail=detail,
            fix="",
        )
    from opengams import _backend

    with suppress(OpenGAMSError, ImportError, OSError):
        if _backend.choice() != "python" and _backend.load().HAS_HIGHS:
            return CheckResult("linear_solvers", "ok", "HiGHS, part of the Rust engine", "Not installed for the Python engine: " + ", ".join(missing))
    return CheckResult(
        name="linear_solvers",
        status="warn",
        summary="No optional linear solvers installed (built-in simplex active)",
        detail=f"Checked: {', '.join(OPTIONAL_LINEAR_SOLVERS)}",
        fix=_linear_solvers_remediation(),
    )


def _resolve_target_dir(target_dir: Optional[Union[Path, str]]) -> Path:
    if target_dir is not None:
        return Path(target_dir).expanduser()
    try:
        return Path.cwd()
    except OSError:
        return Path(tempfile.gettempdir())


def _nearest_existing_ancestor(path: Path) -> Optional[Path]:
    """Return *path* if it exists, else walk parents without creating anything."""
    candidate = path.resolve(strict=False)
    while True:
        if candidate.exists():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent


def _check_disk_space(target_dir: Path, *, min_free_mb: int) -> CheckResult:
    ancestor = _nearest_existing_ancestor(target_dir)
    if ancestor is None:
        return CheckResult(
            name="disk_space",
            status="fail",
            summary=f"Cannot determine disk space for {target_dir}",
            detail="No existing ancestor directory was found.",
            fix="Specify an existing writable directory with `--dir <path>`.",
        )
    probe_dir = ancestor if ancestor.is_dir() else ancestor.parent
    try:
        usage = shutil.disk_usage(probe_dir)
    except OSError as exc:
        return CheckResult(
            name="disk_space",
            status="fail",
            summary=f"Could not inspect disk space at {probe_dir}",
            detail=str(exc),
            fix="Specify another writable directory with `--dir <path>`.",
        )

    free_mb = usage.free / (1024 * 1024)
    total_mb = usage.total / (1024 * 1024)
    if free_mb >= min_free_mb:
        return CheckResult(
            name="disk_space",
            status="ok",
            summary=f"{free_mb:.0f} MB free in {probe_dir} (minimum {min_free_mb} MB)",
            detail=f"Total capacity: {total_mb:.0f} MB; target: {target_dir}",
            fix="",
        )
    need_more = max(1, int(min_free_mb - free_mb) + 1)
    return CheckResult(
        name="disk_space",
        status="fail",
        summary=f"Low disk space: {free_mb:.0f} MB free in {probe_dir} (need >= {min_free_mb} MB)",
        detail=f"Total capacity: {total_mb:.0f} MB; target: {target_dir}",
        fix=f"Free at least {need_more} MB on {probe_dir} or choose another directory with `--dir <path>`.",
    )


def _is_readonly_fs(path: Path) -> bool:
    if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
        try:
            return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
        except OSError:
            return False
    return False


def _has_write_permission_readonly_check(probe_dir: Path) -> tuple[bool, str]:
    """Check write permission on *probe_dir* without creating or modifying any files."""
    if _is_readonly_fs(probe_dir):
        return False, f"Filesystem containing {probe_dir} is mounted read-only"

    mode_flags = os.W_OK | os.X_OK if os.name != "nt" else os.W_OK
    if not os.access(probe_dir, mode_flags):
        return False, f"OS reports no write permission for {probe_dir}"

    # When running as root on POSIX (e.g., containers), os.access ignores mode bits;
    # still honor an explicitly read-only directory mode (0o555/0o444).
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            st_mode = probe_dir.stat().st_mode
            if (st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) == 0:
                return False, f"Directory mode on {probe_dir} has no write bits set"
        except OSError as exc:
            return False, str(exc)

    return True, ""


def _check_write_permission(target_dir: Path, *, active_probe: bool) -> CheckResult:
    if target_dir.exists() and not target_dir.is_dir():
        return CheckResult(
            name="write_permission",
            status="fail",
            summary=f"Target path is not a directory: {target_dir}",
            detail="A regular file exists at the requested target directory path.",
            fix="Choose a directory path (not a file) with `--dir <path>`.",
        )

    ancestor = _nearest_existing_ancestor(target_dir)
    if ancestor is None:
        return CheckResult(
            name="write_permission",
            status="fail",
            summary=f"No existing parent directory for {target_dir}",
            detail="Cannot verify write permission on a path with no existing root.",
            fix="Choose a valid directory path with `--dir <path>`.",
        )
    if not ancestor.is_dir():
        return CheckResult(
            name="write_permission",
            status="fail",
            summary=f"Parent path is not a directory: {ancestor}",
            detail=f"Target path {target_dir} cannot be created under a non-directory.",
            fix="Choose a valid directory path with `--dir <path>`.",
        )

    can_write, reason = _has_write_permission_readonly_check(ancestor)
    if not can_write:
        return CheckResult(
            name="write_permission",
            status="fail",
            summary=f"Directory is not writable: {ancestor}",
            detail=reason,
            fix=_permission_remediation(ancestor),
        )

    if not active_probe:
        return CheckResult(
            name="write_permission",
            status="ok",
            summary=f"Writable: {ancestor}",
            detail=f"Permission verified without creating files (target: {target_dir})",
            fix="",
        )

    probe_file = ancestor / f".opengams-doctor-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    created = False
    try:
        fd = os.open(probe_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = True
        try:
            os.write(fd, b"")
        finally:
            os.close(fd)
    except OSError as exc:
        return CheckResult(
            name="write_permission",
            status="fail",
            summary=f"Directory write test failed: {ancestor}",
            detail=str(exc),
            fix=_permission_remediation(ancestor),
        )
    finally:
        if created:
            try:
                os.unlink(probe_file)
            except OSError:
                pass

    return CheckResult(
        name="write_permission",
        status="ok",
        summary=f"Writable: {ancestor}",
        detail=f"Verified temporary file create/delete without stray files (target: {target_dir})",
        fix="",
    )


def _check_smoke_lp() -> CheckResult:
    from opengams.ir import ModelStatus, verify_primal_feasibility
    from opengams.lang.session import Runtime

    t0 = time.perf_counter()
    try:
        rt = Runtime(forced_solver="simplex", allow_file_io=False, allow_exec=False)
        ctx = rt.run_source(_SMOKE_LP_SOURCE)
        if not ctx.solves:
            return CheckResult(
                name="smoke_lp",
                status="fail",
                summary="Built-in LP smoke solve produced no solve result",
                detail="Expected 1 solve result from built-in simplex solver.",
                fix="Reinstall OpenGAMS and re-run `opengams doctor`.",
            )
        sr = ctx.solves[-1]
        res = sr.result
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if res.model_status != ModelStatus.OPTIMAL or res.objective_value is None:
            return CheckResult(
                name="smoke_lp",
                status="fail",
                summary=f"Built-in LP smoke solve failed ({res.model_status.name})",
                detail=res.message or "",
                fix="Reinstall OpenGAMS and re-run `opengams doctor`.",
            )
        obj_err = abs(res.objective_value - 10.0)
        feasible, max_viol, feas_msg = verify_primal_feasibility(
            sr.problem, res.primal, feas_tol=SMOKE_RESIDUAL_TOL
        )
        max_err = max(obj_err, max_viol)
        if not feasible or max_err >= SMOKE_RESIDUAL_TOL:
            return CheckResult(
                name="smoke_lp",
                status="fail",
                summary=f"Built-in LP smoke residual too high ({max_err:.2e} >= {SMOKE_RESIDUAL_TOL:.0e})",
                detail=feas_msg or f"Expected obj=10.0, got {res.objective_value!r}",
                fix="Inspect your Python environment and re-run `opengams doctor`.",
            )
        return CheckResult(
            name="smoke_lp",
            status="ok",
            summary=f"Built-in LP smoke solve passed in {elapsed_ms:.1f} ms (max residual {max_err:.2e})",
            detail=f"Solver: {res.solver_name}; objective={res.objective_value:.6f}",
            fix="",
        )
    except Exception as exc:
        return CheckResult(
            name="smoke_lp",
            status="fail",
            summary=f"Built-in LP smoke solve raised {type(exc).__name__}",
            detail=str(exc),
            fix="Reinstall OpenGAMS and re-run `opengams doctor`.",
        )


def _check_smoke_ipopt() -> CheckResult:
    from opengams.ir import ModelStatus, verify_primal_feasibility
    from opengams.lang.session import Runtime

    t0 = time.perf_counter()
    try:
        rt = Runtime(forced_solver="ipopt", allow_file_io=False, allow_exec=False)
        ctx = rt.run_source(_SMOKE_NLP_SOURCE)
        if not ctx.solves:
            return CheckResult(
                name="smoke_ipopt",
                status="fail",
                summary="IPOPT NLP smoke solve produced no solve result",
                detail="Expected 1 solve result from IPOPT.",
                fix=_ipopt_remediation(),
            )
        sr = ctx.solves[-1]
        res = sr.result
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if (
            res.model_status not in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL)
            or res.objective_value is None
        ):
            return CheckResult(
                name="smoke_ipopt",
                status="fail",
                summary=f"IPOPT NLP smoke solve did not converge ({res.model_status.name})",
                detail=res.message or "",
                fix=_ipopt_remediation(),
            )
        obj_err = abs(res.objective_value - 0.5)
        feasible, max_viol, feas_msg = verify_primal_feasibility(
            sr.problem, res.primal, feas_tol=SMOKE_RESIDUAL_TOL
        )
        max_err = max(obj_err, max_viol)
        if not feasible or max_err >= SMOKE_RESIDUAL_TOL:
            return CheckResult(
                name="smoke_ipopt",
                status="fail",
                summary=f"IPOPT NLP smoke residual too high ({max_err:.2e} >= {SMOKE_RESIDUAL_TOL:.0e})",
                detail=feas_msg or f"Expected obj=0.5, got {res.objective_value!r}",
                fix=_ipopt_remediation(),
            )
        return CheckResult(
            name="smoke_ipopt",
            status="ok",
            summary=f"IPOPT NLP smoke solve passed in {elapsed_ms:.1f} ms (max residual {max_err:.2e})",
            detail=f"Solver: {res.solver_name}; objective={res.objective_value:.6f}",
            fix="",
        )
    except Exception as exc:
        return CheckResult(
            name="smoke_ipopt",
            status="fail",
            summary=f"IPOPT NLP smoke solve raised {type(exc).__name__}",
            detail=str(exc),
            fix=_ipopt_remediation(),
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def run_doctor(
    *,
    manage: bool = False,
    target_dir: Optional[Union[Path, str]] = None,
    run_smoke: bool = True,
    min_free_mb: int = 500,
) -> DoctorReport:
    """Run structured OpenGAMS environment diagnostics.

    Parameters
    ----------
    manage:
        If ``True``, treat IPOPT and ``openpyxl`` as required checks (``"fail"`` when missing).
        If ``False``, missing IPOPT or ``openpyxl`` are reported as ``"warn"`` while
        ``report.ready_for_manage`` still reflects full MANAGE workflow readiness.
    target_dir:
        Directory checked for disk space and write permissions (defaults to current working
        directory). Never created if missing.
    run_smoke:
        If ``True``, execute sub-second LP and (when IPOPT is available) IPOPT NLP smoke solves.
    min_free_mb:
        Minimum required free disk space in MiB.
    """
    if min_free_mb < 0:
        raise OpenGAMSError(f"min_free_mb must be non-negative, got {min_free_mb!r}")

    t0 = time.perf_counter()
    resolved_dir = _resolve_target_dir(target_dir)

    checks: list[CheckResult] = [
        _check_python(),
        _check_opengams(),
        _check_engine(),
    ]
    ipopt_check, ipopt_ok = _check_ipopt(required=manage)
    excel_check, excel_ok = _check_openpyxl(required=manage)
    checks.append(ipopt_check)
    checks.append(excel_check)
    checks.append(_check_linear_solvers())
    checks.append(_check_disk_space(resolved_dir, min_free_mb=min_free_mb))
    checks.append(_check_write_permission(resolved_dir, active_probe=True))

    if run_smoke:
        checks.append(_check_smoke_lp())
        if ipopt_ok:
            checks.append(_check_smoke_ipopt())

    ok = all(c.status != "fail" for c in checks)
    ready_for_manage = ok and ipopt_ok and excel_ok

    return DoctorReport(
        checks=checks,
        ok=ok,
        ready_for_manage=ready_for_manage,
        platform_info=_collect_platform_info(),
        elapsed_seconds=time.perf_counter() - t0,
    )


def preflight_check(
    *,
    require_ipopt: bool = True,
    require_excel: bool = True,
    target_dir: Optional[Union[Path, str]] = None,
    min_free_mb: int = 500,
) -> DoctorReport:
    """Fast fail-fast guard to call before creating or modifying any project files.

    Never creates, opens, or mutates any files or directories in ``target_dir``.
    Raises :class:`PreflightError` (a subclass of :class:`OpenGAMSError`) listing every
    failing check and its OS-aware remediation command if any required check fails.
    """
    if min_free_mb < 0:
        raise OpenGAMSError(f"min_free_mb must be non-negative, got {min_free_mb!r}")

    t0 = time.perf_counter()
    resolved_dir = _resolve_target_dir(target_dir)

    checks: list[CheckResult] = [
        _check_python(),
        _check_opengams(),
        _check_engine(),
    ]
    ipopt_check, ipopt_ok = _check_ipopt(required=require_ipopt)
    excel_check, excel_ok = _check_openpyxl(required=require_excel)
    checks.append(ipopt_check)
    checks.append(excel_check)
    checks.append(_check_disk_space(resolved_dir, min_free_mb=min_free_mb))
    checks.append(_check_write_permission(resolved_dir, active_probe=False))

    ok = all(c.status != "fail" for c in checks)
    ready_for_manage = ok and ipopt_ok and excel_ok

    report = DoctorReport(
        checks=checks,
        ok=ok,
        ready_for_manage=ready_for_manage,
        platform_info=_collect_platform_info(),
        elapsed_seconds=time.perf_counter() - t0,
    )
    if not report.ok:
        raise PreflightError(report)
    return report
