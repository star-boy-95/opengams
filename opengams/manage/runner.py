"""Turnkey multi-step runner for ``opengams manage run``.

Provides:
- Fail-fast preflight and pinned-hash execution consent before touching files.
- Immutable run folders (``runs/<YYYYMMDD-HHMMSS>-<country>-<shortid>/``) with
  isolated workspaces so the base ``model/`` directory stays untouched.
- Atomic checkpointing (``state.json``) and ``--resume`` skipping completed steps.
- Live step-by-step and year-by-year progress callbacks.
- Deterministic tight-tolerance SAM balancing under single-threaded BLAS/OpenMP.
- Optional flat-valley SAM sensitivity diagnostics (informational findings only;
  never tuned toward GAMS).
"""

from __future__ import annotations

import ctypes
import difflib
import fnmatch
import importlib
import json
import math
import os
import random
import re
import secrets
import shutil
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache, partial, wraps
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, TypeVar, Union

from opengams.errors import OpenGAMSError
from opengams.gdx.exchange import open_data
from opengams.ir import (
    NO_OBJECTIVE_TYPES,
    EqSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    accurate_residual,
    verify_primal_feasibility,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLVar
from opengams.lang.external import read_source
from opengams.lang.runtime import ExecutionContext, GAMSRuntime, SolveRecord
from opengams.manage.checks import _evaluate_record, superseded_solves
from opengams.manage.custom_sam import SMALL_FORM, SamIssue, SamValidationReport, read_bridge_workbook, validate_sam_workbook
from opengams.manage.provenance import (
    build_provenance,
    collect_input_hashes,
    detect_ipopt_info,
    infer_solve_year,
    summarize_solve_record,
    write_provenance,
)
from opengams.manage.trust import (
    TrustError,
    TrustPrompt,
    compute_manifest_sha256,
    ensure_trusted,
    is_system_file,
    is_unchanged,
    raise_unreadable,
    revoke_trust,
)
from opengams.manage.setup import sha256_file, shock_files
from opengams.manage.workers import Workers, hold_run
from opengams.manage.xml_settings import STEP_GLOBALS, _CANONICAL_TASK_NAMES
from opengams.solvers.registry import (
    DEFAULT_REGISTRY,
    IPOPT_STANDS_IN_FOR,
    OTHER_LP_SOLVERS,
    OTHER_MINLP_SOLVERS,
    PROPRIETARY_MCP_SOLVERS,
    solve_problem,
)

STATE_FILENAME = "state.json"
SENSITIVITY_FILENAME = "sam_sensitivity.json"

DEFAULT_SAM_TOL = 1e-11
DEFAULT_SAM_CONSTR_VIOL_TOL = 1e-9
DEFAULT_SENSITIVITY_THRESHOLD = 0.05
DEFAULT_SENSITIVITY_EPSILON = 1e-3
DEFAULT_SENSITIVITY_PERTURBATIONS = 3
DEFAULT_SENSITIVITY_OBJ_REL_TOL = 1e-2

_SINGLE_THREAD_ENV_VARS: tuple[str, ...] = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "BLIS_NUM_THREADS",
)
_OPENMP_LIBS: tuple[str, ...] = ("libgomp.so.1", "libgomp.1.dylib", "libomp.so", "libiomp5.so", "libomp.dylib")
_OPENBLAS_LIBS: tuple[str, ...] = (
    "libopenblas.so.0",
    "libopenblas.so",
    "libopenblas.0.dylib",
    "libopenblas.dylib",
    "libblas.3.dylib",
)
_IGNORED_WORKSPACE_PATTERNS = (".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".DS_Store")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_FORBIDDEN_GAMS_CHARS = frozenset("\r\n\"';$%`\\\x00")


class RunnerError(OpenGAMSError):
    """Raised when project configuration, resume state, or step execution fails."""


@dataclass
class ProgressEvent:
    """Structured progress notification emitted during a manage run."""

    event: str
    run_id: str
    step: str
    step_index: int
    total_steps: int
    year: Optional[str] = None
    model_name: Optional[str] = None
    solve_index: Optional[int] = None
    total_years: Optional[int] = None
    pct: float = 0.0
    message: str = ""
    status: Optional[str] = None
    elapsed_seconds: float = 0.0
    timestamp: str = field(default_factory=lambda: _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "run_id": self.run_id,
            "step": self.step,
            "step_index": self.step_index,
            "total_steps": self.total_steps,
            "year": self.year,
            "model_name": self.model_name,
            "solve_index": self.solve_index,
            "total_years": self.total_years,
            "pct": round(float(self.pct), 2),
            "message": self.message,
            "status": self.status,
            "elapsed_seconds": round(float(self.elapsed_seconds), 6),
            "timestamp": self.timestamp,
        }


@dataclass
class StepResult:
    """Execution record for one pipeline step (``data``, ``baseline``, or ``scenario:<name>``)."""

    step: str
    status: str
    wall_seconds: float = 0.0
    resumed_from_checkpoint: bool = False
    entry_file: Optional[str] = None
    output_gdx: Optional[str] = None
    log_path: Optional[str] = None
    year_solve_count: int = 0
    total_solve_count: int = 0
    max_residual: Optional[float] = None
    solves: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "status": self.status,
            "wall_seconds": round(float(self.wall_seconds), 6),
            "resumed_from_checkpoint": bool(self.resumed_from_checkpoint),
            "entry_file": self.entry_file,
            "output_gdx": self.output_gdx,
            "log_path": self.log_path,
            "year_solve_count": int(self.year_solve_count),
            "total_solve_count": int(self.total_solve_count),
            "max_residual": self.max_residual,
            "solves": list(self.solves),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StepResult:
        return cls(
            step=str(data["step"]),
            status=str(data.get("status", "pending")),
            wall_seconds=float(data.get("wall_seconds") or 0.0),
            resumed_from_checkpoint=bool(data.get("resumed_from_checkpoint", False)),
            entry_file=data.get("entry_file"),
            output_gdx=data.get("output_gdx"),
            log_path=data.get("log_path"),
            year_solve_count=int(data.get("year_solve_count") or 0),
            total_solve_count=int(data.get("total_solve_count") or 0),
            max_residual=data.get("max_residual"),
            solves=list(data.get("solves") or []),
            error=data.get("error"),
        )


@dataclass
class FlaggedSector:
    """Informational data-flatness finding for a sector sensitive to near-optimal SAM variation."""

    sector: str
    max_rel_shift: float
    threshold: float
    worst_year: Optional[str]
    nominal_value: float
    perturbed_value: float
    perturbation_index: int
    severity: str = "info"
    finding: str = ""

    def to_dict(self) -> dict[str, Any]:
        pct = self.max_rel_shift * 100.0
        return {
            "sector": self.sector,
            "activity": self.sector,
            "max_rel_shift": round(float(self.max_rel_shift), 6),
            "max_rel_diff": round(float(self.max_rel_shift), 6),
            "max_pct_diff": round(float(pct), 4),
            "threshold": float(self.threshold),
            "worst_year": self.worst_year,
            "nominal_value": float(self.nominal_value),
            "perturbed_value": float(self.perturbed_value),
            "perturbation_index": int(self.perturbation_index),
            "severity": self.severity,
            "finding": self.finding,
        }


@dataclass
class SamSensitivityReport:
    """Result of probing near-optimal SAM-balancing flat-valley sensitivity."""

    status: str  # "ok" or "advisory" — never an error
    threshold: float
    epsilon: float
    num_perturbations: int
    perturbations: list[dict[str, Any]] = field(default_factory=list)
    sector_shifts: dict[str, float] = field(default_factory=dict)
    flagged_sectors: list[FlaggedSector] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "informational": True,
            "threshold": float(self.threshold),
            "epsilon": float(self.epsilon),
            "num_perturbations": int(self.num_perturbations),
            "perturbations": list(self.perturbations),
            "sector_shifts": {k: round(float(v), 6) for k, v in sorted(self.sector_shifts.items())},
            "flagged_sectors": [f.to_dict() for f in self.flagged_sectors],
            "summary": self.summary,
        }


@dataclass
class RunResult:
    """Structured return object from :func:`run_project`."""

    run_id: str
    run_dir: Path
    status: str
    country: str
    to_year: int
    scenarios: tuple[str, ...]
    steps: dict[str, StepResult] = field(default_factory=dict)
    baseline_gdx: Optional[Path] = None
    scenario_gdxs: dict[str, Path] = field(default_factory=dict)
    provenance_path: Optional[Path] = None
    provenance: dict[str, Any] = field(default_factory=dict)
    checks: Optional[Any] = None
    artifacts: Optional[Any] = None
    sam_sensitivity: Optional[SamSensitivityReport] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        def _maybe_dict(obj: Any) -> Any:
            if obj is None:
                return None
            if hasattr(obj, "to_dict") and callable(obj.to_dict):
                return obj.to_dict()
            return obj

        return {
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "status": self.status,
            "country": self.country,
            "to_year": self.to_year,
            "scenarios": list(self.scenarios),
            "steps": {k: v.to_dict() for k, v in self.steps.items()},
            "baseline_gdx": str(self.baseline_gdx) if self.baseline_gdx else None,
            "scenario_gdxs": {k: str(v) for k, v in self.scenario_gdxs.items()},
            "provenance_path": str(self.provenance_path) if self.provenance_path else None,
            "checks": _maybe_dict(self.checks),
            "artifacts": _maybe_dict(self.artifacts),
            "sam_sensitivity": self.sam_sensitivity.to_dict() if self.sam_sensitivity else None,
            "error": self.error,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def _single_thread_blas_openmp() -> Iterator[None]:
    """Force single-threaded BLAS and OpenMP execution for deterministic SAM balancing."""
    saved_env: dict[str, Optional[str]] = {var: os.environ.get(var) for var in _SINGLE_THREAD_ENV_VARS}
    for var in _SINGLE_THREAD_ENV_VARS:
        os.environ[var] = "1"

    restored_omp: list[tuple[Any, int]] = []
    restored_blas: list[tuple[Any, int]] = []
    if hasattr(os, "RTLD_NOLOAD"):
        for lib_name in _OPENMP_LIBS:
            with suppress(OSError, AttributeError):
                lib = ctypes.CDLL(lib_name, mode=os.RTLD_NOLOAD | os.RTLD_LAZY)
                prev = int(lib.omp_get_max_threads())
                lib.omp_set_num_threads(1)
                restored_omp.append((lib, prev))
        for lib_name in _OPENBLAS_LIBS:
            with suppress(OSError, AttributeError):
                lib = ctypes.CDLL(lib_name, mode=os.RTLD_NOLOAD | os.RTLD_LAZY)
                prev = int(lib.openblas_get_num_threads())
                lib.openblas_set_num_threads(1)
                restored_blas.append((lib, prev))
    try:
        yield
    finally:
        for lib, prev in reversed(restored_blas):
            with suppress(OSError, AttributeError):
                lib.openblas_set_num_threads(prev)
        for lib, prev in reversed(restored_omp):
            with suppress(OSError, AttributeError):
                lib.omp_set_num_threads(prev)
        for var, prev_val in saved_env.items():
            if prev_val is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = prev_val


def _validate_jobs(jobs: int) -> None:
    if type(jobs) is not int or jobs < 1:
        raise RunnerError("--jobs must be a positive integer")


def _validate_safe_identifier(value: str, label: str) -> str:
    clean = str(value).strip()
    if not clean or ".." in clean or clean.startswith(".") or not _SAFE_TOKEN_RE.match(clean):
        raise RunnerError(
            f"Invalid {label} {value!r}: only letters, digits, '.', '_', and '-' (without '..' or leading '.') are allowed."
        )
    return clean


def _sanitize_gams_value(value: Any, label: str) -> str:
    text = str(value)
    if any(ch in _FORBIDDEN_GAMS_CHARS or ord(ch) < 32 for ch in text):
        raise RunnerError(
            f"Unsafe character in GAMS setting {label!r}; control chars, quotes, '$', '%', '`', and ';' are disallowed."
        )
    return text


@dataclass
class _ResolvedProject:
    project_dir: Path
    model_dir: Path
    runs_dir: Path
    pinned_commit: str
    expected_manifest_sha256: Optional[str]
    applied_patches: list[str]
    start_year: int
    last_year: int
    solver: str
    sam_tol: float
    sam_constr_viol_tol: float
    optdir: str
    source_mode: str = "local"
    country: str = "GHA"
    end_year: int = 2050
    scenarios: tuple[str, ...] = ("none", "numtest")
    sam_file: Optional[str] = None
    qcp_solver: str = ""
    project_config: Optional[Any] = None
    xml_schema: Optional[Any] = None


def _resolve_project_info(project_dir: Union[Path, str]) -> _ResolvedProject:
    proj = Path(project_dir).resolve()
    if not proj.is_dir():
        raise RunnerError(f"Project directory does not exist: {project_dir}")

    # Validate manage.toml strictly whenever present — never swallow syntax/validation errors
    toml_path = proj / "manage.toml"
    toml_settings: Optional[Any] = None
    if toml_path.is_file():
        xml_mod = importlib.import_module("opengams.manage.xml_settings")
        toml_settings = xml_mod.read_manage_toml(toml_path)

    meta_path = proj / "project.json"
    raw_meta: Optional[dict[str, Any]] = None
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunnerError(f"Failed to read {meta_path}: {exc}") from exc
        if not isinstance(loaded, Mapping):
            raise RunnerError(f"Invalid {meta_path}: expected JSON object")
        raw_meta = dict(loaded)

    has_full_setup_meta = bool(
        raw_meta
        and all(
            isinstance(raw_meta.get(k), str) and raw_meta[k].strip()
            for k in ("upstream_repo", "pinned_commit", "manifest_sha256")
        )
    )

    if has_full_setup_meta:
        setup_mod = importlib.import_module("opengams.manage.setup")
        cfg = setup_mod.load_project(proj)
        patches = [
            p.get("name", p.get("id", str(p))) if isinstance(p, Mapping) else str(p)
            for p in (getattr(cfg, "applied_patches", None) or [])
        ]
        return _ResolvedProject(
            project_dir=proj,
            model_dir=Path(cfg.model_dir).resolve(),
            runs_dir=Path(cfg.runs_dir).resolve(),
            pinned_commit=str(cfg.pinned_commit),
            expected_manifest_sha256=getattr(cfg, "manifest_sha256", None),
            applied_patches=patches,
            start_year=int(getattr(cfg, "start_year", 2015)),
            last_year=int(getattr(cfg, "last_year", 2100)),
            solver=str(getattr(cfg, "solver", "ipopt")),
            sam_tol=float(getattr(cfg, "sam_tol", DEFAULT_SAM_TOL)),
            sam_constr_viol_tol=DEFAULT_SAM_CONSTR_VIOL_TOL,
            optdir=str(getattr(cfg, "optdir", "opt")),
            source_mode=str(getattr(cfg, "source_mode", "download")),
            country=str(getattr(cfg, "country", "GHA")),
            end_year=int(getattr(cfg, "end_year", 2050)),
            scenarios=tuple(getattr(cfg, "scenarios", ("none", "numtest"))),
            sam_file=getattr(cfg, "sam_file", None),
            qcp_solver=cfg.settings.qcp_solver,
            project_config=cfg,
            xml_schema=getattr(cfg, "xml_schema", None),
        )

    meta = raw_meta or {}
    model_dir = (proj / str(meta.get("model_dir", "model"))).resolve()
    if not model_dir.is_dir():
        raise RunnerError(f"Model directory not found inside project: {model_dir}")

    runs_dir = (proj / str(meta.get("runs_dir", "runs"))).resolve()
    pinned_commit = str(meta.get("pinned_commit") or "local").strip()
    expected_manifest = meta.get("manifest_sha256")
    patches = [
        p.get("name", p.get("id", str(p))) if isinstance(p, Mapping) else str(p)
        for p in (meta.get("applied_patches") or [])
    ]
    return _ResolvedProject(
        project_dir=proj,
        model_dir=model_dir,
        runs_dir=runs_dir,
        pinned_commit=pinned_commit,
        expected_manifest_sha256=str(expected_manifest).strip() if expected_manifest else None,
        applied_patches=patches,
        start_year=int(toml_settings.start_year if toml_settings else meta.get("start_year", 2015)),
        last_year=int(toml_settings.last_year if toml_settings else meta.get("last_year", 2100)),
        solver=str(toml_settings.solver if toml_settings else meta.get("solver", "auto")),
        sam_tol=float(toml_settings.sam_tol if toml_settings else meta.get("sam_tol", DEFAULT_SAM_TOL)),
        sam_constr_viol_tol=float(meta.get("sam_constr_viol_tol", DEFAULT_SAM_CONSTR_VIOL_TOL)),
        optdir=str(toml_settings.optdir if toml_settings else meta.get("optdir", "opt")),
        source_mode=str(meta.get("source_mode", "local")),
        country=str(toml_settings.country if toml_settings else meta.get("country", "GHA")),
        end_year=int(toml_settings.end_year if toml_settings else meta.get("end_year", 2050)),
        scenarios=tuple(toml_settings.scenarios if toml_settings else meta.get("scenarios", ("none", "numtest"))),
        sam_file=toml_settings.sam_file if toml_settings else meta.get("sam_file"),
        qcp_solver=toml_settings.qcp_solver if toml_settings else "",
    )


def _run_preflight(
    project_dir: Path,
    *,
    skip_preflight: bool,
    preflight_fn: Optional[Callable[..., Any]],
) -> None:
    if skip_preflight:
        return
    if preflight_fn is not None:
        preflight_fn(target_dir=project_dir)
        return
    try:
        doctor_mod = importlib.import_module("opengams.doctor")
        pf = getattr(doctor_mod, "preflight_check", None)
    except Exception:
        pf = None
    if callable(pf):
        pf(require_ipopt=True, require_excel=True, target_dir=project_dir)


def _generate_run_id(country: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    shortid = secrets.token_hex(3)
    return f"{stamp}-{country}-{shortid}"


def _create_immutable_run_dir(runs_dir: Path, country: str) -> tuple[str, Path]:
    runs_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        run_id = _generate_run_id(country)
        candidate = runs_dir / run_id
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return run_id, candidate
        except FileExistsError:
            continue
    raise RunnerError(f"Could not allocate unique run directory inside {runs_dir}")


def _copy_clean_workspace(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    ignored = shutil.ignore_patterns(*_IGNORED_WORKSPACE_PATTERNS)

    def ignore(folder: str, names: list[str]) -> set[str]:
        system = {n for n in names if (path := Path(folder, n)).is_file() and is_system_file(path)}
        return system | set(ignored(folder, names))

    shutil.copytree(src_dir, dst_dir, ignore=ignore, symlinks=False)


def _check_scenario_names(runs_dir: Path, names: Sequence[str]) -> None:
    """Refuse names that this disk or system cannot use, before there is a run folder."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".opengams-names-", dir=runs_dir) as probe:
        for name in names:
            usable = False
            with suppress(OSError):
                (Path(probe) / "folders" / name).mkdir(parents=True, exist_ok=True)
                (Path(probe) / f"scenario_{name}.gdx").touch()
                made = os.listdir(Path(probe) / "folders")  # Windows drops a final dot
                usable = name.lower() in map(str.lower, made)
            if not usable:
                raise RunnerError(f"Scenario name {name!r} cannot be a file name here. Choose a shorter or simpler one.")


def _detect_step_entry_file(workdir: Path, step_kind: str) -> Optional[str]:
    """Find the .gms entrypoint file for ``data``, ``baseline``, or ``scenario``."""
    candidates: tuple[str, ...]
    if step_kind == "data":
        candidates = ("gtapSamV6.gms", "data.gms", "sam.gms")
    else:
        candidates = ("run.gms", "model.gms")
    existing = {p.name.lower(): p.name for p in workdir.iterdir() if p.is_file()}
    for cand in candidates:
        found = existing.get(cand.lower())
        if found is not None:
            return found
    return None


def _find_case_insensitive_file(workdir: Path, filename: str) -> Optional[str]:
    direct = workdir / filename
    if direct.is_file():
        return filename
    target = filename.lower()
    for p in workdir.iterdir():
        if p.is_file() and p.name.lower() == target:
            return p.name
    return None


def _compute_workspace_manifest_sha256(run_dir: Path, *, system_files: bool = False) -> str:
    """Hash all non-output regular files inside ``run_dir/workspace/`` for ``--resume`` integrity.

    Hashes ONLY ``run_dir/workspace/`` (not transient ``workspace_scenarios/`` copies, which
    are regenerated from ``workspace/`` on resume) so SIGKILL mid-scenario never invalidates a
    clean workspace checkpoint. Excludes ONLY:
      - Exact top-level auto-generated ``fromGuiToRun.gms`` (nested ``sub/fromGuiToRun.gms`` IS hashed)
      - VCS / bytecode directories (``.git``, ``__pycache__``)
      - Non-code runtime outputs inside top-level ``res/``, ``sav/``, ``scr/``, ``htlm/``
        (any ``.gms`` or ``.inc`` file placed inside those directories IS hashed!)
      - Generated listing/GDX/log artifacts (``*.lst``, ``*.gdx``, ``*.log``)
      - Files of macOS and Windows (``is_system_file``), which no scenario or resumed run gets to see
    All other files (including ``.txt``, ``.gms``, ``.inc``, ``.xml``, ``.py``, ``.opt``) are hashed
    and any symlink inside ``workspace/`` is rejected.
    """
    import hashlib

    output_top_dirs = {"res", "sav", "scr", "htlm"}
    code_exts = {".gms", ".inc"}
    excluded_any_dirs = {".git", "__pycache__"}
    excluded_exts = {".lst", ".gdx", ".log"}

    ws_root = run_dir / "workspace"
    if ws_root.is_symlink():
        raise TrustError(f"Refusing to resume: symlinked workspace directory {ws_root}")
    if not ws_root.is_dir():
        return hashlib.sha256(b"").hexdigest()

    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(ws_root, onerror=raise_unreadable, followlinks=False):
        cur = Path(dirpath)
        rel_dir_parts = cur.relative_to(ws_root).parts
        in_output_top_dir = bool(rel_dir_parts) and rel_dir_parts[0].lower() in output_top_dirs
        kept: list[str] = []
        for d in sorted(dirnames):
            low_d = d.lower()
            if low_d in excluded_any_dirs:
                continue
            dpath = cur / d
            if dpath.is_symlink():
                raise TrustError(f"Refusing to resume: symlinked directory in workspace: {dpath}")
            kept.append(d)
        dirnames[:] = kept
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink():
                raise TrustError(f"Refusing to resume: symlinked file in workspace: {fpath}")
            rel_posix = fpath.relative_to(ws_root).as_posix()
            # Exclude ONLY exact top-level generated fromGuiToRun.gms (never nested files!)
            if rel_posix.lower() == "fromguitorun.gms":
                continue
            ext = fpath.suffix.lower()
            if ext in excluded_exts or (not system_files and fpath.is_file() and is_system_file(fpath)):
                continue
            # Inside generated output directories (res/, sav/, scr/, htlm/), still hash .gms/.inc
            # files so planted GAMS includes cannot bypass --resume integrity verification.
            if in_output_top_dir and ext not in code_exts:
                continue
            if fpath.is_file():
                entries.append((rel_posix, fpath))

    entries.sort(key=lambda item: item[0])
    h = hashlib.sha256()
    for rel_posix, path in entries:
        rel = rel_posix.encode("utf-8")
        data = path.read_bytes()
        h.update(f"{len(rel)}:".encode("ascii") + rel + b"\0" + f"{len(data)}:".encode("ascii") + data + b"\n")
    return h.hexdigest()


def _model_references_global(model_dir: Path, global_name: str) -> bool:
    """Return True if any ``.gms`` or ``.inc`` file in ``model_dir`` references ``%<global_name>%``."""
    pat = re.compile(rf"%{re.escape(global_name)}%", re.IGNORECASE)
    for p in model_dir.rglob("*"):
        if not p.is_file() or p.is_symlink() or is_system_file(p) or p.suffix.lower() not in {".gms", ".inc"}:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if pat.search(text):
            return True
    return False


_INCLUDE_RE = re.compile(r"""\$(?:bat|sys|lib)?include\s+(?:"([^"]+)"|'([^']+)'|(\S+))""")
_WRITE_RE = re.compile(r"""\$(?:set|eval|drop)(?:global|local)?\s+["']?([^\s"']+)(.*)""")
_BUILT_NAME_RE = re.compile(r"^\$(?:if|else).*\bset(?:global|local)?\s+[\w.]*%|(?<![\w.])%%\w+%%")


def _use_of_option(model_dir: Path, steps: Sequence[tuple[str, str]], name: str) -> str:
    """What the steps ``(file, task)`` do with a value for ``%name%``: ``used``, ``overwritten``, ``unused`` or ``unclear``.

    Reads the model line by line, as GAMS does, from the settings of the run on. Of the conditions it knows those on the
    task and on whether ``name`` is set; what stands under another one may or may not happen.
    """
    files = {
        path.relative_to(model_dir).as_posix().lower(): path for path in model_dir.rglob("*")
        if path.suffix.lower() in (".gms", ".inc") and path.is_file() and not is_system_file(path) and path.name.lower() != "fromguitorun.gms"
    }
    low = name.lower()
    read_re = re.compile(rf"%{re.escape(low)}%|^\$(?:if|else).*\bset(?:global|local)?\s+{re.escape(low)}(?![\w.])")
    known_re = re.compile(rf"""(not\s+)?(?:(set)(?:global|local)?\s+{re.escape(low)}|"%task%"\s*==\s*"([^"]*)")""")

    def file_pattern(text: str) -> str:
        return re.sub(r"%[\w.]+%", "*", text.replace("%system.dirsep%", "/").replace("\\", "/")).removeprefix("./")

    def one_step(entry: str, task: str) -> str:
        found: set[str] = set()
        seen: dict[str, bool] = {}
        waiting = "fromguitorun" in files[entry].read_text(encoding="utf-8", errors="ignore").lower()

        def holds(condition: str) -> Optional[bool]:
            known = known_re.fullmatch(condition.strip())
            return None if known is None else (bool(known[2]) or known[3] == task.lower()) != bool(known[1])

        def read(file: str, certain: bool) -> bool:
            """Go through a file. True as soon as the model has surely replaced the value."""
            nonlocal waiting
            if file in seen and seen[file] >= certain:
                return False
            seen[file] = certain
            blocks: list[tuple[Optional[bool], Optional[bool]]] = []  # of each $ifthen: this branch, and any branch so far
            in_text = False
            for raw in files[file].read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip().lower().replace("$$", "$")
                if re.match(r"\$(on|off)text\b", line):
                    in_text = line.startswith("$on")
                if in_text or raw.startswith("*"):
                    continue
                if waiting:
                    waiting = "fromguitorun" not in line
                    continue
                if line.startswith("$endif"):
                    del blocks[-1:]
                    continue
                branch = re.match(r"\$(ifthen|else)(\w*)(?:\.\S+)?(.*)", line)
                now: Optional[bool] = True
                if branch:
                    now = holds(branch[3]) if branch[1] == "ifthen" or branch[2].startswith("if") else True
                    before = blocks.pop()[1] if branch[1] == "else" and blocks else False
                    if before is not False and now is not False:
                        now = False if before else None
                    any_so_far = True if before or now else None if before is None or now is None else False
                elif line.startswith("$if"):
                    condition = re.match(r"\$if[ie]?\s+(.*?)(?=\s\$|$)", line)
                    now = holds(condition[1]) if condition else None
                outer = [block[0] for block in blocks]
                if branch:
                    blocks.append((now, any_so_far))
                if False in outer:
                    continue
                sure = certain and None not in outer and now is True
                write = _WRITE_RE.search(line)
                rest = line[:write.start()] + write[2] if write else line
                if read_re.search(rest):
                    found.add("read")
                if _BUILT_NAME_RE.search(rest):
                    found.add("maybe")
                if now is False:
                    continue
                if write and fnmatch.fnmatchcase(low, file_pattern(write[1])):
                    if sure and write[1] == low:
                        return True
                    found.add("maybe")
                include = _INCLUDE_RE.search(line)
                wanted = [next(filter(None, include.groups()))] if include else re.findall(r"[\w./%\\-]+\.(?:gms|inc)\b", line)
                for glob in map(file_pattern, wanted):
                    exact = sure and include is not None and "*" not in glob
                    for match in fnmatch.filter(files, glob) or fnmatch.filter(files, f"*/{glob}"):
                        if read(match, exact):
                            return True
            return False

        replaced = read(entry, True)
        if replaced:
            return "used" if "read" in found else "overwritten"
        return "unclear" if "maybe" in found else "used" if "read" in found else "unused"

    answers = {one_step(file.lower(), task) for file, task in steps}
    if "used" in answers:
        return "unclear" if "unclear" in answers else "used"
    return next((answer for answer in ("overwritten", "unclear") if answer in answers), "unused")


def check_sam_for_model(
    sam_path: Union[Path, str], model_dir: Optional[Union[Path, str]] = None, *, balance_tol: Optional[float] = None,
) -> SamValidationReport:
    """Check a SAM workbook, and that the model (default: MANAGE-WB) can read a workbook of this form."""
    report = validate_sam_workbook(sam_path, balance_tol=balance_tol)
    if any(issue.code in ("file_not_found", "unreadable_workbook") for issue in report.issues):
        return report
    model = Path(model_dir) if model_dir is not None else None
    if report.workbook_type == "manage_bridge" and (model is None or _model_references_global(model, "bridgeFile")):
        return report
    if model is not None and _model_references_global(model, "samFile"):
        return report
    if report.workbook_type == "manage_bridge":
        text = "This is a bridge workbook, but the model of this project does not read one (%bridgeFile%)."
    elif any(issue.code == "missing_sheet" for issue in report.issues):
        text = "MANAGE-WB cannot read this workbook: it needs a bridge workbook, which has a sheet 'Layout'." + (
            SMALL_FORM.partition("'Layout'.")[2]
        )
    else:
        text = SMALL_FORM
    report.issues[:] = [SamIssue("error", "wrong_form", "Workbook", Path(sam_path).name, message=text)]
    report.valid = False
    return report


def _validate_and_classify_sam(sam_path: Path, model_dir: Path) -> tuple[str, Optional[str], Optional[int]]:
    """Validate ``sam_path`` upfront and classify how it wires into ``model_dir``.

    Returns ``(sam_mode, bridge_stem, base_year)`` where ``sam_mode`` is one of:
      - ``"manage_bridge"``: MANAGE-WB bridge workbook (has ``Layout`` sheet) wired via ``bridgeFile``
      - ``"model_samFile"``: model explicitly references ``%samFile%``
    Raises :class:`RunnerError` if the workbook is invalid or incompatible with the model.
    """
    suffix = sam_path.suffix.lower()
    if suffix not in {".xlsx", ".gdx"}:
        raise RunnerError(
            f"Unsupported custom SAM format {sam_path.name!r}: expected an .xlsx workbook or .gdx file."
        )
    if suffix == ".gdx":
        if not _model_references_global(model_dir, "samFile"):
            raise RunnerError(
                f"Cannot use GDX custom SAM {sam_path.name!r}: this model does not reference %samFile%. "
                "For MANAGE-WB models, supply a bridge workbook (.xlsx containing a Layout sheet)."
            )
        return "model_samFile", None, None

    report = check_sam_for_model(sam_path, model_dir)
    if not report.valid:
        raise RunnerError(f"Custom SAM workbook failed validation:\n{report.format_text()}")
    if report.workbook_type == "manage_bridge" and _model_references_global(model_dir, "bridgeFile"):
        return "manage_bridge", _validate_safe_identifier(sam_path.stem, "bridge workbook name"), report.base_year
    return "model_samFile", None, None


@dataclass
class _RunInputs:
    """The choices for a run after their check: what the steps will really use."""

    country: str
    to_year: int
    scenarios: tuple[str, ...]
    sam: Optional[Path]
    sam_name: Optional[str]
    sam_mode: Optional[str]
    bridge_stem: Optional[str]
    reference: Optional[Path]
    sam_text: str
    notes: tuple[str, ...] = ()


def _pick(name: str, known: Sequence[str], what: str, where: str) -> str:
    """``name`` as ``known`` spells it, or an error that lists the known ones."""
    for candidate in known:
        if candidate.lower() == name.lower():
            return candidate
    close = difflib.get_close_matches(name.lower(), [k.lower() for k in known], 1)
    hint = f" Did you mean {next(k for k in known if k.lower() == close[0])!r}?" if close else ""
    raise RunnerError(f"There is no {what} {name!r}.{hint} Available: {', '.join(known)}. {where}")


def _check_solver_name(name: str, setting: str) -> None:
    if not name or name.lower() == "auto" or any(
        name.lower() in names for names in (IPOPT_STANDS_IN_FOR, OTHER_LP_SOLVERS, OTHER_MINLP_SOLVERS, PROPRIETARY_MCP_SOLVERS)
    ):
        return
    try:
        DEFAULT_REGISTRY.get(name)
    except OpenGAMSError as exc:
        raise RunnerError(f"{setting} in manage.toml: {exc}") from exc


def _check_project_settings(project: _ResolvedProject) -> tuple[str, ...]:
    """Refuse settings of manage.toml that no step would use. Returns what cannot be decided, to tell the user."""
    _check_solver_name(project.solver, "solver")
    _check_solver_name(project.qcp_solver, "qcp_solver")
    if project.optdir != "opt" and not (project.model_dir / project.optdir).is_dir():
        raise RunnerError(f"optdir in manage.toml: there is no folder {project.model_dir / project.optdir}")
    settings = getattr(project.project_config, "settings", None)
    if not getattr(settings, "output_gdx", True):
        raise RunnerError("output_gdx in manage.toml is false, but a run takes its results from the GDX files. Set it to true.")
    notes = []
    steps = [
        (entry, _CANONICAL_TASK_NAMES[kind]) for kind in ("data", "baseline", "scenario")
        if (entry := _detect_step_entry_file(project.model_dir, kind)) is not None
    ]
    for name in getattr(settings, "extra_globals", {}):
        if name.lower() in STEP_GLOBALS:
            raise RunnerError(
                f"[globals] in manage.toml sets {name}, which each step sets from the country, years, scenario and SAM "
                "of the run. Remove it there and make this choice in the usual place."
            )
        use = _use_of_option(project.model_dir, steps, name)
        if use == "unused":
            raise RunnerError(f"[globals] in manage.toml sets {name}, but the model has no option of this name. Check the spelling.")
        if use == "overwritten":
            raise RunnerError(f"[globals] in manage.toml sets {name}, but the model itself sets {name}, so your value would not count. Remove it there.")
        if use == "unclear":
            notes.append(f"[globals] in manage.toml sets {name}. It cannot be told from the model whether this value always counts; check it in the results.")
    return tuple(notes)


def _check_country_of(workbook: Path, country: str) -> None:
    named = re.search(r"BaseBridge_([A-Za-z0-9-]+?)(?:_|$)", workbook.stem, re.IGNORECASE)
    if named and named[1].lower() != country.lower():
        raise RunnerError(
            f"The name of the SAM workbook {workbook.name} says {named[1]}, but the country of the run is {country}. "
            f"Choose the country {named[1]}, or rename the workbook if it holds the data of {country}."
        )


def _check_inputs(
    project: _ResolvedProject,
    *,
    country: str,
    to_year: int,
    scenarios: Sequence[str],
    sam: Optional[Path],
    reference_dir: Optional[Union[Path, str]] = None,
    sam_sensitivity: bool = False,
    has_data_step: bool = True,
) -> _RunInputs:
    """Check every choice for a run before anything is written, so that none is found wrong late or silently not used."""
    notes = _check_project_settings(project)
    model = project.model_dir
    country = _validate_safe_identifier(country, "country")
    to_year = int(to_year)
    if to_year < 1900 or to_year > 2200:
        raise RunnerError(f"Target year out of valid range: {to_year}")
    scenarios = tuple(dict.fromkeys(_validate_safe_identifier(s, "scenario") for s in scenarios))

    sam_name = sam_mode = bridge_stem = None
    base_year: Optional[int] = None
    base_from = ""
    sam_text = "the data that come with the model (no SAM of your own)"
    if sam is not None:
        if not sam.is_file():
            raise RunnerError(f"Custom SAM file not found: {sam}")
        sam_name = _validate_safe_identifier(sam.name, "SAM filename")
        sam_mode, bridge_stem, base_year = _validate_and_classify_sam(sam, model)
        base_from = sam.name
        sam_text = f"your own file {sam.name}"

    settings = getattr(project.project_config, "settings", None)
    if settings is not None and _model_references_global(model, "bridgeFile"):
        regions = _gtap_regions(model / "dat" / f"{settings.gtap_version}.gdx")
        if country.upper() in regions:
            country = country.upper()
        if to_year > settings.last_year:
            raise RunnerError(f"The last year {to_year} is after the end of the model's data in {settings.last_year} (last_year in manage.toml).")
        if settings.bau_file and settings.bau_file.lower() != f"{country}_BaU".lower():
            raise RunnerError(
                f"bau_file in manage.toml is {settings.bau_file!r}, but the scenarios of a run always start from its own "
                f"baseline, {country}_BaU. Remove bau_file."
            )
        if sam is not None:
            if project.sam_file and settings.bridge_file:
                raise RunnerError("manage.toml names both sam_file and bridge_file. A run reads only one SAM: remove one of them.")
            _check_country_of(sam, country)
        elif has_data_step:
            built = replace(settings, bridge_file=None).resolved_bridge_file(country)
            chosen = settings.resolved_bridge_file(country)
            folder = model / "reg" / country
            if chosen.lower() != built.lower():
                file = folder / f"{chosen}.xlsx"
                if not file.is_file():
                    raise RunnerError(f"bridge_file in manage.toml: there is no workbook {file}. To use a SAM of your own, give its path with --sam.")
                _check_country_of(file, country)
                base_year, base_from = _validate_and_classify_sam(file, model)[2], file.name
                sam_text = f"the workbook {file.name} in the folder model/reg/{country} (bridge_file in manage.toml)"
            elif (folder / f"{built}.xlsx").is_file():
                raise RunnerError(
                    f"The model folder has a SAM workbook {folder / built}.xlsx, which a run would replace by GTAP data. "
                    "To use it, move it to the folder inputs of the project and give its path with --sam; otherwise delete it."
                )
            else:
                if regions and country not in regions:
                    raise RunnerError(
                        f"The GTAP data that come with the model have no country {country!r}. For a country of your own give a "
                        f"SAM workbook too (--sam). Countries and regions in the data: {', '.join(regions)}."
                    )
                template = model / "dat" / f"BridgeFile{built.removeprefix(f'BaseBridge_{country}')}_template.xlsx"
                if template.is_file():
                    base_year, base_from = _read_base_year(template), template.name
                sam_text = f"the GTAP data of {country} that come with the model (no SAM of your own)"
    own_workbook = sam_mode == "manage_bridge"
    if sam_sensitivity and (own_workbook or (sam is None and settings is not None and settings.bridge_file)):
        raise RunnerError(
            "The SAM sensitivity check changes how the model balances the GTAP data. This run reads a finished SAM workbook "
            "instead, so the check cannot say anything about it. Leave the check out (--sam-sensitivity)."
        )

    if base_year is not None and project.start_year != base_year + 1:
        raise RunnerError(
            f"start_year in manage.toml is {project.start_year}, but the model starts in {base_year + 1}, the year after the "
            f"base year {base_year} of {base_from}. Change it there to start_year = {base_year + 1}."
        )
    if to_year < project.start_year:
        raise RunnerError(f"The last year {to_year} is before the first simulated year {project.start_year}.")

    if files := shock_files(model, country, own_workbook=own_workbook):
        folder = model / "inc" / "shockFiles"
        scenarios = tuple(dict.fromkeys(
            _pick(name, files, "scenario", f"Each scenario is a file NAME.inc in {folder}.") for name in scenarios
        ))

    reference: Optional[Path] = None
    if reference_dir is not None:
        reference = Path(reference_dir).resolve()
        if not reference.is_dir():
            raise RunnerError(f"Reference directory not found: {reference_dir}")
        if not any((reference / name).is_file() for name in ("macro.csv", "sector_output_xp.csv")):
            raise RunnerError(f"The reference folder {reference} has neither macro.csv nor sector_output_xp.csv, so there is nothing to compare with.")
    return _RunInputs(country, to_year, scenarios, sam, sam_name, sam_mode, bridge_stem, reference, sam_text, notes)


@lru_cache(maxsize=4)
def _gtap_regions(data_file: Path) -> tuple[str, ...]:
    """Countries and regions of the GTAP data, or nothing if the file is not like that of MANAGE-WB."""
    if not data_file.is_file():
        return ()
    data = open_data(str(data_file))
    try:
        name = next((n for n in data.symbols if n.lower() == "vfm"), None)
        symbol = data.load(name) if name else None
        return tuple(sorted({key[-1].upper() for key in symbol.records})) if symbol is not None and symbol.dim == 3 else ()
    finally:
        data.close()


def _read_base_year(workbook: Path) -> Optional[int]:
    years = [key[0] for key in read_bridge_workbook(workbook)[0].get("baseyear", {})]
    return int(years[0]) if len(years) == 1 and years[0].isdigit() else None


def check_run_inputs(
    project_dir: Union[Path, str],
    *,
    country: Optional[str] = None,
    to_year: Optional[int] = None,
    scenarios: Optional[Sequence[str]] = None,
    sam_path: Optional[Union[Path, str]] = None,
    reference_dir: Optional[Union[Path, str]] = None,
    sam_sensitivity: bool = False,
) -> dict[str, Any]:
    """Check the choices for a new run as :func:`run_project` does, without running or writing anything.

    Returns the ``country``, ``to_year`` and ``scenarios`` that the run would use, ``sam``, which says what SAM it
    would read, and ``notes`` on what could not be decided. Raises :class:`RunnerError` if a choice cannot be used.
    """
    project = _resolve_project_info(project_dir)
    inputs = _check_inputs(
        project, **_new_run_choices(project, country, to_year, scenarios, sam_path),
        reference_dir=reference_dir, sam_sensitivity=sam_sensitivity,
        has_data_step=_detect_step_entry_file(project.model_dir, "data") is not None,
    )
    return {"country": inputs.country, "to_year": inputs.to_year, "scenarios": inputs.scenarios, "sam": inputs.sam_text, "notes": inputs.notes}


def _new_run_choices(
    project: _ResolvedProject, country: Optional[str], to_year: Optional[int], scenarios: Optional[Sequence[str]],
    sam_path: Optional[Union[Path, str]],
) -> dict[str, Any]:
    if sam_path is None and project.sam_file:
        sam_path = project.project_dir / project.sam_file
    return {
        "country": country if country is not None else project.country,
        "to_year": to_year if to_year is not None else project.end_year,
        "scenarios": tuple(scenarios) if scenarios is not None else project.scenarios,
        "sam": Path(sam_path).resolve() if sam_path is not None else None,
    }


def _write_step_gui_file(
    workdir: Path,
    project: _ResolvedProject,
    *,
    step_kind: str,
    country: str,
    to_year: int,
    scenario: Optional[str] = None,
    sam_file: Optional[str] = None,
    bridge_file: Optional[str] = None,
) -> tuple[Path, str, dict[str, str]]:
    """Write ``fromGuiToRun.gms`` in ``workdir`` and return ``(gui_path, entry_gms, gams_args)``."""
    safe_country = _validate_safe_identifier(country, "country")
    safe_scenario = _validate_safe_identifier(scenario, "scenario") if scenario else None
    safe_to_year = int(to_year)
    gams_args = {"optdir": _sanitize_gams_value(project.optdir, "optdir")}
    overrides: dict[str, str] = {}
    if bridge_file:
        overrides["bridgeFile"] = bridge_file

    # Use opengams.manage.xml_settings when available and project_config is loaded
    try:
        xml_mod = importlib.import_module("opengams.manage.xml_settings")
        write_fn = getattr(xml_mod, "write_from_gui_to_run", None)
        resolve_fn = getattr(xml_mod, "resolve_step_globals", None)
    except Exception:
        write_fn = None
        resolve_fn = None

    if callable(write_fn) and callable(resolve_fn) and project.project_config is not None:
        _, gms_file, resolved_args = resolve_fn(
            project.project_config,
            step_kind,
            scenario=safe_scenario,
            xml_schema=project.xml_schema,
            country=safe_country,
            start_year=project.start_year,
            end_year=safe_to_year,
            sam_file=sam_file,
            overrides=overrides or None,
        )
        gui_path = write_fn(
            workdir,
            project.project_config,
            step_kind,
            scenario=safe_scenario,
            xml_schema=project.xml_schema,
            country=safe_country,
            start_year=project.start_year,
            end_year=safe_to_year,
            sam_file=sam_file,
            overrides=overrides or None,
        )
        merged_args = {**gams_args, **{str(k): str(v) for k, v in (resolved_args or {}).items()}}
        matched = _find_case_insensitive_file(workdir, gms_file)
        entry = matched or _detect_step_entry_file(workdir, step_kind) or gms_file
        return Path(gui_path), entry, merged_args

    # Clean standalone sanitized fallback matching MANAGE-WB conventions
    task_name = _CANONICAL_TASK_NAMES.get(step_kind, step_kind)
    out_name = "bau" if step_kind == "baseline" else (safe_scenario or step_kind)
    globals_map: dict[str, str] = {
        "JAVA": "on",
        "curDir": ".",
        "datDir": "dat",
        "scrdir": "scr",
        "resLim": "30",
        "task": task_name,
        "RegGtapName": safe_country,
        "regName": safe_country,
        "lastYear": str(max(project.last_year, safe_to_year)),
        "lastSimYear": str(safe_to_year),
        "startYear": str(project.start_year),
        "bauFile": f"{safe_country}_BaU",
        "outputGDX": "on",
        "out": out_name,
    }
    if project.solver and project.solver.lower() != "auto":
        solver_clean = _sanitize_gams_value(project.solver, "solver")
        globals_map["nlpSolver"] = solver_clean
        globals_map["QCPSolver"] = solver_clean
    if step_kind == "data":
        globals_map["Version"] = "gtapData9"
    elif step_kind == "baseline":
        globals_map["shk_file"] = "none"
    elif step_kind == "scenario":
        globals_map["shk_file"] = safe_scenario or "none"
    if bridge_file:
        globals_map["bridgeFile"] = _sanitize_gams_value(bridge_file, "bridgeFile")
    if sam_file:
        globals_map["samFile"] = _sanitize_gams_value(sam_file, "samFile")

    lines = [
        "* Auto-generated by opengams manage runner (do not edit in base model/)",
    ]
    for key, val in globals_map.items():
        clean_key = _validate_safe_identifier(key, f"global key {key}")
        clean_val = _sanitize_gams_value(val, clean_key)
        lines.append(f"$setglobal {clean_key} {clean_val}")

    gui_path = workdir / "fromGuiToRun.gms"
    gui_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    entry_gms = _detect_step_entry_file(workdir, step_kind)
    if entry_gms is None:
        raise RunnerError(f"Could not locate entry .gms file for step {step_kind!r} in {workdir}")
    return gui_path, entry_gms, gams_args


def _snapshot_gdx_mtimes(workdir: Path) -> dict[Path, float]:
    out: dict[Path, float] = {}
    for p in workdir.rglob("*.gdx"):
        if p.is_file():
            with suppress(OSError):
                out[p.resolve()] = p.stat().st_mtime
    return out


def _discover_step_gdx(
    workdir: Path,
    *,
    step_kind: str,
    country: str,
    scenario: Optional[str],
    before_mtimes: Mapping[Path, float],
) -> Optional[Path]:
    """Locate the primary GDX file produced by a step."""
    preferred: list[Path] = []
    if step_kind == "baseline":
        preferred = [
            workdir / "res" / country / f"{country}_BaU.gdx",
            workdir / "res" / country / "bau.gdx",
            workdir / f"{country}_BaU.gdx",
            workdir / "bau.gdx",
            workdir / "baseline.gdx",
        ]
    elif step_kind == "scenario" and scenario:
        preferred = [
            workdir / "res" / country / f"{scenario}.gdx",
            workdir / "res" / country / f"{country}_{scenario}.gdx",
            workdir / f"{scenario}.gdx",
            workdir / f"{country}_{scenario}.gdx",
        ]
    elif step_kind == "data":
        preferred = [
            workdir / "reg" / country / f"sam_{country}.gdx",
            workdir / "sam_balanced.gdx",
            workdir / "sam.gdx",
        ]

    for cand in preferred:
        if cand.is_file():
            return cand.resolve()

    # Fallback: newest .gdx created or modified during the step
    changed: list[tuple[float, Path]] = []
    for p in workdir.rglob("*.gdx"):
        if not p.is_file() or is_system_file(p):
            continue
        rp = p.resolve()
        try:
            mtime = rp.stat().st_mtime
        except OSError:
            continue
        prev = before_mtimes.get(rp)
        if prev is None or mtime > prev:
            if step_kind == "scenario" and rp.name.lower() in (f"{country.lower()}_bau.gdx", "bau.gdx"):
                continue
            changed.append((mtime, rp))
    if changed:
        changed.sort(key=lambda item: item[0], reverse=True)
        return changed[0][1]
    return None


def _is_sam_balancing_problem(step_name: str, problem: OptimizationProblem) -> bool:
    if step_name == "data":
        return problem.problem_type in (ProblemType.QCP, ProblemType.NLP, ProblemType.DNLP)
    name = problem.model_name.lower()
    return name in {"hpd", "sam", "sambal", "sam_balance"} and problem.problem_type in (
        ProblemType.QCP,
        ProblemType.NLP,
    )


def _with_tight_sam_options(
    problem: OptimizationProblem,
    *,
    sam_tol: float,
    sam_constr_viol_tol: float,
) -> OptimizationProblem:
    opts = dict(problem.options)
    ipopt_opts = dict(opts.get("ipopt_options") or {}) if isinstance(opts.get("ipopt_options"), Mapping) else {}
    ipopt_opts["tol"] = float(sam_tol)
    ipopt_opts["constr_viol_tol"] = float(sam_constr_viol_tol)
    opts["ipopt_options"] = ipopt_opts
    opts["optcr"] = min(float(opts.get("optcr", 1e-6)), float(sam_tol))
    opts["optca"] = min(float(opts.get("optca", 1e-9)), float(sam_tol))
    return replace(problem, options=opts)


def _emit_progress(
    callback: Optional[Callable[[ProgressEvent], Any]],
    event: ProgressEvent,
) -> None:
    if callback is not None:
        callback(event)


def _step_has_failure(step_kind: str, solves: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Return an error message if a primary model solve in this step failed."""
    if not solves:
        return None
    superseded = superseded_solves(solves)
    for index, s in enumerate(solves):
        if index in superseded:
            continue
        # Auxiliary models (e.g. m_ghgInv) are allowed to fail without aborting the run;
        # reports/checks surface them prominently as Do-Not-Use caveats.
        if s.get("auxiliary"):
            continue
        clean, reason, *_ = _evaluate_record(s)
        if not clean or not s.get("has_feasible_solution", False):
            return (
                f"Primary model {s.get('model_name')!r} (year={s.get('year')}) failed in step "
                f"{step_kind!r}: model_status={s.get('model_status')}, solve_status={s.get('solve_status')} ({reason})"
            )
    return None


def _execute_step(
    *,
    run_id: str,
    step_name: str,
    step_kind: str,
    step_index: int,
    total_steps: int,
    workdir: Path,
    logs_dir: Path,
    outputs_dir: Path,
    project: _ResolvedProject,
    country: str,
    to_year: int,
    scenario: Optional[str],
    sam_file: Optional[str],
    bridge_file: Optional[str] = None,
    progress_callback: Optional[Callable[[ProgressEvent], Any]],
    run_started_perf: float,
    custom_solve_wrapper: Optional[Callable[[OptimizationProblem, Optional[str]], SolveResult]] = None,
) -> tuple[StepResult, ExecutionContext, Optional[Path]]:
    step_started = time.perf_counter()
    solver = (project.qcp_solver if step_kind == "data" else "") or project.solver
    # Pre-create reg/<country>, res/<country>, and scr/ so POSIX runs never trip on Windows idioms
    safe_ctry = _validate_safe_identifier(country, "country")
    (workdir / "reg" / safe_ctry).mkdir(parents=True, exist_ok=True)
    (workdir / "res" / safe_ctry).mkdir(parents=True, exist_ok=True)
    (workdir / "scr").mkdir(parents=True, exist_ok=True)
    gui_path, entry_gms, gams_args = _write_step_gui_file(
        workdir,
        project,
        step_kind=step_kind,
        country=country,
        to_year=to_year,
        scenario=scenario,
        sam_file=sam_file,
        bridge_file=bridge_file,
    )
    entry_path = workdir / entry_gms
    if not entry_path.is_file():
        raise RunnerError(f"Step {step_name!r} entry file not found: {entry_path}")

    expected_years = max(1, int(to_year) - int(project.start_year) + 1) if step_kind != "data" else None
    step_pct_base = ((step_index - 1) / max(1, total_steps)) * 100.0
    step_pct_span = 100.0 / max(1, total_steps)

    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="step_started",
            run_id=run_id,
            step=step_name,
            step_index=step_index,
            total_steps=total_steps,
            total_years=expected_years,
            pct=step_pct_base,
            message=f"Starting step {step_name} ({entry_gms})",
            status="running",
            elapsed_seconds=time.perf_counter() - run_started_perf,
        ),
    )

    before_mtimes = _snapshot_gdx_mtimes(workdir)
    solve_counter = 0
    year_counter = 0
    seen_years: set[str] = set()
    collected_solves: list[dict[str, Any]] = []
    solve_summaries: list[dict[str, Any]] = []
    pending: dict[tuple[int, int], dict[str, Any]] = {}
    collected_logs: list[str] = []

    def _solve_hook(problem: OptimizationProblem, solver_pref: Optional[str]) -> SolveResult:
        nonlocal solve_counter, year_counter
        solve_counter += 1
        year = infer_solve_year(problem)
        if year is not None and year not in seen_years:
            seen_years.add(year)
            year_counter += 1

        inner_frac = 0.0
        if expected_years and year_counter > 0:
            inner_frac = min(0.95, (year_counter - 1) / expected_years)
        pct = step_pct_base + step_pct_span * inner_frac

        _emit_progress(
            progress_callback,
            ProgressEvent(
                event="solve_started",
                run_id=run_id,
                step=step_name,
                step_index=step_index,
                total_steps=total_steps,
                year=year,
                model_name=problem.model_name,
                solve_index=solve_counter,
                total_years=expected_years,
                pct=pct,
                message=f"[{step_name}] Solving {problem.model_name}" + (f" (year {year})" if year else ""),
                status="running",
                elapsed_seconds=time.perf_counter() - run_started_perf,
            ),
        )

        is_sam_bal = _is_sam_balancing_problem(step_name, problem)
        effective_problem = (
            _with_tight_sam_options(
                problem,
                sam_tol=project.sam_tol,
                sam_constr_viol_tol=project.sam_constr_viol_tol,
            )
            if is_sam_bal
            else problem
        )
        effective_solver = solver_pref
        if not effective_solver and solver.lower() != "auto":
            effective_solver = solver

        def _invoke() -> SolveResult:
            if custom_solve_wrapper is not None:
                return custom_solve_wrapper(effective_problem, effective_solver)
            return solve_problem(effective_problem, solver_name=effective_solver)

        # Keep BLAS/OpenMP single-threaded across all solves for reproducibility and to avoid
        # multi-thread sparse linear-algebra contention on small fronts.
        with _single_thread_blas_openmp():
            res = _invoke()

        # Capture the original rows before the runtime closes them and changes parameter values.
        summary = summarize_solve_record(
            SolveRecord(model_name=problem.model_name, line=0, problem=effective_problem, result=res),
            year=year,
            step=step_name,
        )
        collected_solves.append(summary)
        pending[id(problem), id(res)] = summary
        collected_logs.append(
            f"[{step_name}] Solved {problem.model_name}"
            + (f" ({year})" if year else "")
            + f": {res.model_status.name}"
        )

        done_frac = 0.5
        if expected_years and year_counter > 0:
            done_frac = min(0.99, year_counter / expected_years)
        pct_done = step_pct_base + step_pct_span * done_frac
        _emit_progress(
            progress_callback,
            ProgressEvent(
                event="solve_completed",
                run_id=run_id,
                step=step_name,
                step_index=step_index,
                total_steps=total_steps,
                year=year,
                model_name=problem.model_name,
                solve_index=solve_counter,
                total_years=expected_years,
                pct=pct_done,
                message=(
                    f"[{step_name}] Solved {problem.model_name}"
                    + (f" ({year})" if year else "")
                    + f": {res.model_status.name}"
                ),
                status=res.model_status.name,
                elapsed_seconds=time.perf_counter() - run_started_perf,
            ),
        )
        return res

    def record_solve(rec: SolveRecord) -> None:
        # Async results can be collected out of order or left uncollected. Retain only summaries.
        summary = pending.pop((id(rec.problem), id(rec.result)), None)
        if summary is None:
            summary = summarize_solve_record(rec, step=step_name)
            collected_solves.append(summary)
        solve_summaries.append(summary)

    forced_solver = solver if solver and solver.lower() != "auto" else None
    rt = GAMSRuntime(
        solve_callback=_solve_hook,
        record_solve=record_solve,
        forced_solver=forced_solver,
        base_dir=str(workdir),
        filename=entry_gms,
        allow_file_io=True,
        allow_exec=True,
        gams_args=gams_args,
    )
    logs_dir.mkdir(parents=True, exist_ok=True)
    safe_step_file = step_name.replace(":", "_")
    log_path = logs_dir / f"{safe_step_file}.log"

    source = read_source(str(entry_path))
    try:
        ctx = rt.run_source(source)
    except BaseException as exc:
        wall = time.perf_counter() - step_started
        log_lines = [
            f"# step={step_name} entry={entry_gms} gui={gui_path.name} wall={wall:.3f}s status=failed",
            *collected_logs,
            f"ERROR: {exc}",
        ]
        with suppress(OSError):
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        years_so_far = [s["year"] for s in collected_solves if s.get("year") is not None]
        res_vals = [
            float(s["max_residual"])
            for s in collected_solves
            if s.get("max_residual") is not None and math.isfinite(float(s["max_residual"]))
        ]
        partial_res = StepResult(
            step=step_name,
            status="failed",
            wall_seconds=wall,
            resumed_from_checkpoint=False,
            entry_file=entry_gms,
            output_gdx=None,
            log_path=str(log_path),
            year_solve_count=len(years_so_far),
            total_solve_count=len(collected_solves),
            max_residual=max(res_vals) if res_vals else None,
            solves=collected_solves,
            error=str(exc) or exc.__class__.__name__,
        )
        with suppress(Exception):
            exc.step_result = partial_res  # type: ignore[attr-defined]
        raise
    wall = time.perf_counter() - step_started

    log_lines = [
        f"# step={step_name} entry={entry_gms} gui={gui_path.name} wall={wall:.3f}s",
        *ctx.log,
    ]
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    years_solved = [s["year"] for s in solve_summaries if s.get("year") is not None]
    residuals = [
        float(s["max_residual"])
        for s in solve_summaries
        if s.get("max_residual") is not None and math.isfinite(float(s["max_residual"]))
    ]
    max_res = max(residuals) if residuals else None

    discovered_gdx = _discover_step_gdx(
        workdir,
        step_kind=step_kind,
        country=country,
        scenario=scenario,
        before_mtimes=before_mtimes,
    )
    canonical_gdx: Optional[Path] = None
    if discovered_gdx is not None and discovered_gdx.is_file():
        outputs_dir.mkdir(parents=True, exist_ok=True)
        if step_kind == "baseline":
            canonical_gdx = outputs_dir / "baseline.gdx"
        elif step_kind == "scenario" and scenario:
            canonical_gdx = outputs_dir / f"scenario_{_validate_safe_identifier(scenario, 'scenario')}.gdx"
        else:
            canonical_gdx = outputs_dir / f"{safe_step_file}.gdx"
        shutil.copy2(discovered_gdx, canonical_gdx)

    step_err = _step_has_failure(step_kind, solve_summaries)
    status = "failed" if step_err else "completed"
    result = StepResult(
        step=step_name,
        status=status,
        wall_seconds=wall,
        resumed_from_checkpoint=False,
        entry_file=entry_gms,
        output_gdx=str(canonical_gdx) if canonical_gdx else None,
        log_path=str(log_path),
        year_solve_count=len(years_solved),
        total_solve_count=len(solve_summaries),
        max_residual=max_res,
        solves=solve_summaries,
        error=step_err,
    )
    if step_err:
        err = RunnerError(step_err)
        err.step_result = result  # type: ignore[attr-defined]
        raise err

    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="step_completed",
            run_id=run_id,
            step=step_name,
            step_index=step_index,
            total_steps=total_steps,
            total_years=expected_years,
            pct=step_pct_base + step_pct_span,
            message=f"Completed step {step_name} in {wall:.2f}s ({len(solve_summaries)} solve(s))",
            status="completed",
            elapsed_seconds=time.perf_counter() - run_started_perf,
        ),
    )
    return result, ctx, canonical_gdx


def _sam_checksum(run_dir: Path, state: Mapping[str, Any], country: str, name: str) -> Optional[str]:
    """The checksum of the SAM with which a run started, or None if it was stopped before it made its copies."""
    if state.get("sam_sha256"):
        return str(state["sam_sha256"])
    # 0.4.1 did not note it, but the copy in the workspace is under the checksum of the workspace
    copies = (run_dir / "workspace" / "reg" / country / name, run_dir / "workspace" / "inputs" / name)
    return next((sha256_file(copy) for copy in copies if copy.is_file()), None)


def _changed_settings(project: _ResolvedProject, run_dir: Path, state: Mapping[str, Any], country: str, to_year: int) -> list[str]:
    """What is different in manage.toml since the run started. Raises RunnerError if that cannot be found out."""
    if project.project_config is None:
        return []
    own = ("country", "end_year", "scenarios", "sam_file")  # these are kept with the run itself

    def differences(then: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
        return [
            f"{name} was {then.get(name, 'not set')!r}, is {now.get(name, 'not set')!r}"
            for name in sorted(then.keys() | now.keys()) if then.get(name) != now.get(name) and name not in own
        ]

    if state.get("project_settings"):
        return differences(state["project_settings"], project.project_config.settings.to_dict())

    # A run of OpenGAMS 0.4.1: it left the checksum of manage.toml, and the options that it gave to the last step
    if not any(isinstance(step, Mapping) and step.get("status") == "completed" for step in state.get("steps", {}).values()):
        return []
    record: Any = {}
    with suppress(OSError, ValueError):
        record = json.loads((run_dir / "provenance.json").read_text(encoding="utf-8"))
    toml = project.project_dir / "manage.toml"
    with suppress(KeyError, TypeError):
        if record["inputs"]["manage.toml"]["sha256"] == sha256_file(toml):
            return []

    def options(file: Path) -> dict[str, str]:
        return dict(re.findall(r"(?m)^\$setglobal (\S+) ?(.*)$", file.read_text(encoding="utf-8")))

    generated = run_dir / "workspace" / "fromGuiToRun.gms"
    step = re.search(r"(?m)^\* Step: (data|baseline|scenario)\b", generated.read_text(encoding="utf-8")) if generated.is_file() else None
    if step is None:
        raise RunnerError(
            f"Cannot resume run {run_dir.name}: OpenGAMS 0.4.1 started it and did not record its settings, and it cannot be shown "
            f"that {toml} is still the same. Start a new run."
        )
    then = options(generated)
    sam = Path(str(state["sam_path"])) if state.get("sam_path") else None
    bridge = state.get("sam_mode") == "manage_bridge"
    with tempfile.TemporaryDirectory(prefix="opengams-resume-") as work:
        now = options(_write_step_gui_file(
            Path(work), project, step_kind=step[1], country=country, to_year=to_year, scenario=then.get("shk_file") if step[1] == "scenario" else None,
            sam_file=f"inputs/{sam.name}" if sam and not bridge else None, bridge_file=sam.stem if sam and bridge else None,
        )[0])
    settings = record.get("settings") if isinstance(record, dict) else None
    known = {name: settings[name] for name in ("solver", "optdir", "sam_tol") if name in settings} if isinstance(settings, dict) else {}
    return differences(then, now) + differences(known, {name: getattr(project, name) for name in known})


def reads_bridge_workbook(project_dir: Union[Path, str]) -> bool:
    """Whether the model takes its SAM from a bridge workbook that a data step fills, as MANAGE-WB does."""
    model = _resolve_project_info(project_dir).model_dir
    return _model_references_global(model, "bridgeFile") and _detect_step_entry_file(model, "data") is not None


def create_bridge_template(
    project_dir: Union[Path, str], output_path: Union[Path, str], *, country: Optional[str] = None, overwrite: bool = False,
    trust_model: bool = False,
) -> tuple[Path, str]:
    """Write the bridge workbook that the model's data step makes from GTAP data: a complete SAM workbook to change.

    Returns its path and the country of the data: ``country``, or that of the project if there are no data for ``country``.
    """
    project = _resolve_project_info(project_dir)
    output = Path(output_path)
    _validate_safe_identifier(output.name, "file name")
    if output.suffix.lower() != ".xlsx":
        raise RunnerError(f"The name of the workbook has to end in .xlsx: {output}")
    exists = f"{output} already exists; pass --force to overwrite it"
    if not overwrite and os.path.lexists(output):  # it may hold the user's own SAM
        raise RunnerError(exists)
    config = project.project_config
    if config is None:
        raise RunnerError(f"{project.project_dir} was not made by opengams manage setup")
    config = replace(config, settings=replace(config.settings, bridge_file=None, sam_file=None))
    project = replace(project, project_config=config, sam_file=None)
    regions = _gtap_regions(project.model_dir / "dat" / f"{config.settings.gtap_version}.gdx")
    if country is None or (regions and country.upper() not in regions):
        country = project.country
    country = _check_inputs(project, country=country, to_year=project.end_year, scenarios=(), sam=None).country
    _run_preflight(project.project_dir, skip_preflight=False, preflight_fn=None)
    try:
        ensure_trusted(
            project.project_dir, pinned_commit=project.pinned_commit, model_dir=project.model_dir,
            expected_manifest_sha256=project.expected_manifest_sha256, trust_model=trust_model,
        )
    except TrustError as exc:
        raise TrustError(f"{exc}\nThe first 'opengams manage run {project.project_dir}' asks for this consent too.") from exc
    project.runs_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".opengams-template-", dir=project.runs_dir) as work:
        workdir = Path(work, "workspace")
        _copy_clean_workspace(project.model_dir, workdir)
        try:
            _execute_step(
                run_id="template", step_name="data", step_kind="data", step_index=1, total_steps=1, workdir=workdir,
                logs_dir=Path(work, "logs"), outputs_dir=Path(work, "outputs"), project=project, country=country,
                to_year=project.end_year, scenario=None, sam_file=None, progress_callback=None, run_started_perf=time.perf_counter(),
            )
        except OpenGAMSError as exc:
            if country == project.country:
                raise
            raise RunnerError(
                f"The model could not prepare the GTAP data of {country}: {exc}\nLeave out --country to start from the data of "
                f"{project.country}, and put in those of {country} yourself."
            ) from exc
        made = workdir / "reg" / country / f"{config.settings.resolved_bridge_file(country)}.xlsx"
        if not made.is_file():
            raise RunnerError(f"The data step of the model did not write {made.name}")
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(output, "wb" if overwrite else "xb") as target:
                target.write(made.read_bytes())
        except FileExistsError as exc:
            raise RunnerError(exists) from exc
    return output, country


def _run_scenario_worker(
    source: Path, workdir: Path, artifacts: Path, step_args: dict[str, Any], *, on_event: Callable[[ProgressEvent], Any],
) -> tuple[StepResult, ProgressEvent]:
    events: list[ProgressEvent] = []

    def progress(event: ProgressEvent) -> None:
        # The parent reports the end of a step after it has published the results.
        (events.append if event.event == "step_completed" else on_event)(event)

    _copy_clean_workspace(source, workdir)
    result, _, _ = _execute_step(
        **step_args, workdir=workdir, logs_dir=artifacts / "logs",
        outputs_dir=artifacts / "outputs", progress_callback=progress,
    )
    return result, events[0]


def _publish_worker_files(result: StepResult, run_dir: Path) -> None:
    for field_name, folder in (("log_path", "logs"), ("output_gdx", "outputs")):
        path = getattr(result, field_name)
        if path is not None:
            source = Path(path)
            # A failed step can name a log that could not be written.
            published = source.is_file() or result.status == "completed"
            setattr(result, field_name, str(source.replace(run_dir / folder / source.name)) if published else None)


# ---------------------------------------------------------------------------
# Item 6: Near-optimal SAM flat-valley sensitivity probing
# ---------------------------------------------------------------------------


def _find_objective_equation_index(problem: OptimizationProblem) -> Optional[int]:
    """Return index of the unique equality equation defining ``problem.objective_col``."""
    obj_col = problem.objective_col
    if obj_col < 0 or problem.problem_type in NO_OBJECTIVE_TYPES:
        return None
    hits: list[int] = []
    for idx, eq in enumerate(problem.equations):
        if eq.sense != EqSense.EQ:
            continue
        if eq.nl_node is None:
            if obj_col in eq.linear_coeffs:
                hits.append(idx)
        else:
            if obj_col in eq.nl_node.referenced_vars():
                hits.append(idx)
    return hits[0] if len(hits) == 1 else None


def _build_tilted_problem(
    problem: OptimizationProblem,
    *,
    obj_eq_idx: int,
    direction: Mapping[int, float],
    eta: float,
    start_x: Optional[Sequence[float]] = None,
) -> OptimizationProblem:
    """Add a small deterministic linear tilt ``eta * sum(d_j * x_j)`` to the objective row.

    Every balancing constraint remains untouched so every feasible solution of the tilted
    problem is strictly feasible for the original SAM-balancing constraints.
    """
    equations = list(problem.equations)
    orig_eq = equations[obj_eq_idx]

    # Determine sign of objective_col in orig_eq (usually +1 in z - f(x) = 0, or -1 in f(x) - z = 0)
    obj_col = problem.objective_col
    obj_sign = 1.0
    if orig_eq.nl_node is None:
        obj_sign = 1.0 if orig_eq.linear_coeffs.get(obj_col, 1.0) >= 0 else -1.0
    else:
        probe = list(start_x) if start_x is not None else [v.initial for v in problem.variables]
        try:
            _, grad = orig_eq.nl_node.eval_and_grad(probe)
            obj_sign = 1.0 if grad.get(obj_col, 1.0) >= 0 else -1.0
        except Exception:
            obj_sign = 1.0

    # We want z = f(x) + eta * sum(d_j * x_j)
    # If orig_eq is +z - f(x) = rhs, then +z - f(x) - eta * sum(d_j * x_j) = rhs
    # If orig_eq is -z + f(x) = rhs, then -z + f(x) + eta * sum(d_j * x_j) = rhs
    tilt_sign = -obj_sign * eta

    if orig_eq.nl_node is None:
        new_coeffs = dict(orig_eq.linear_coeffs)
        for col, dval in direction.items():
            new_coeffs[col] = new_coeffs.get(col, 0.0) + tilt_sign * dval
        new_eq = replace(orig_eq, linear_coeffs=new_coeffs, exact=None)
    else:
        tilt_node: Optional[NLNode] = None
        for col, dval in direction.items():
            coeff = tilt_sign * dval
            if coeff == 0.0:
                continue
            term: NLNode = NLBinOp("*", NLConst(coeff), NLVar(col))
            tilt_node = term if tilt_node is None else NLBinOp("+", tilt_node, term)
        new_nl = orig_eq.nl_node if tilt_node is None else NLBinOp("+", orig_eq.nl_node, tilt_node)
        new_eq = replace(
            orig_eq,
            nl_node=new_nl,
            nl_eval=lambda xv, n=new_nl: n.eval_and_grad(xv),
            exact=None,
        )
    equations[obj_eq_idx] = new_eq

    variables = list(problem.variables)
    if start_x is not None and len(start_x) == len(variables):
        variables = [
            replace(v, initial=min(max(float(start_x[v.col]), v.lower), v.upper))
            for v in variables
        ]

    return replace(problem, variables=variables, equations=equations)


def _evaluate_original_objective(
    problem: OptimizationProblem,
    obj_eq_idx: int,
    primal: Sequence[float],
) -> Optional[float]:
    """Compute the true unperturbed objective value at ``primal``."""
    obj_col = problem.objective_col
    eq = problem.equations[obj_eq_idx]
    x = list(primal)
    # Set z = 0 and evaluate residual to recover f(x)
    x_zero = list(x)
    x_zero[obj_col] = 0.0
    try:
        res0 = accurate_residual(eq, x_zero)[0]
        x_one = list(x)
        x_one[obj_col] = 1.0
        res1 = accurate_residual(eq, x_one)[0]
    except Exception:
        return None
    slope = res1 - res0
    if not math.isfinite(slope) or abs(slope) < 1e-15:
        return None
    val = -res0 / slope
    return val if math.isfinite(val) else None


def _extract_sector_outputs(
    gdx_path: Path,
    symbol_candidates: Sequence[str] = ("xp", "x"),
) -> dict[tuple[str, str], float]:
    """Read ``(sector, year) -> level`` from a baseline GDX file."""
    data = open_data(str(gdx_path))
    try:
        available = {name.lower(): name for name in data.symbols}
        chosen = None
        for cand in symbol_candidates:
            if cand.lower() in available:
                chosen = available[cand.lower()]
                break
        if chosen is None:
            return {}
        sym = data.load(chosen)
        out: dict[tuple[str, str], float] = {}
        for key, rec in sym.records.items():
            level = float(rec[0]) if isinstance(rec, tuple) else float(rec)
            if not math.isfinite(level):
                continue
            if len(key) >= 2:
                sector = str(key[0]).lower()
                year = str(key[-1])
            elif len(key) == 1:
                sector = str(key[0]).lower()
                year = ""
            else:
                continue
            out[(sector, year)] = level
        return out
    finally:
        data.close()


def _run_sensitivity_draw(
    k: int, *, seed: int, sens_root: Path, proj_info: _ResolvedProject,
    sam_path: Optional[Union[Path, str]], sam_file_arg: Optional[str],
    country: str, to_year: int, run_id: str, started: float,
    epsilon: float, obj_rel_tol: float, sector_symbols: Sequence[str], on_event: Any = None,
) -> tuple[dict[str, Any], dict[tuple[str, str], float]]:
    pert_seed = int(seed) + k * 997
    rng = random.Random(pert_seed)
    pert_dir = sens_root / f"pert_{k}"
    pert_ws = pert_dir / "workspace"
    pert_logs = pert_dir / "logs"
    pert_out = pert_dir / "outputs"
    _copy_clean_workspace(proj_info.model_dir, pert_ws)

    if sam_path is not None:
        spath = Path(sam_path).resolve()
        if spath.is_file():
            (pert_ws / "inputs").mkdir(parents=True, exist_ok=True)
            shutil.copy2(spath, pert_ws / "inputs" / spath.name)

    sam_obj_delta_rel: Optional[float] = None
    applied_eta: Optional[float] = None
    balanced_feasible = True

    def _pert_solve(problem: OptimizationProblem, solver_pref: Optional[str]) -> SolveResult:
        nonlocal sam_obj_delta_rel, applied_eta, balanced_feasible
        if not _is_sam_balancing_problem("data", problem):
            return solve_problem(problem, solver_name=solver_pref)

        obj_eq_idx = _find_objective_equation_index(problem)
        # First get nominal optimum cleanly under single-threaded deterministic tolerances
        tight_prob = _with_tight_sam_options(
            problem,
            sam_tol=proj_info.sam_tol,
            sam_constr_viol_tol=proj_info.sam_constr_viol_tol,
        )
        with _single_thread_blas_openmp():
            nom_res = solve_problem(tight_prob, solver_name=solver_pref)
        if not nom_res.has_feasible_solution or obj_eq_idx is None:
            return nom_res

        nom_obj = _evaluate_original_objective(problem, obj_eq_idx, nom_res.primal)
        if nom_obj is None:
            nom_obj = nom_res.objective_value

        # Build deterministic perturbation direction over free non-objective variables
        free_cols = [
            v.col
            for v in problem.variables
            if v.col != problem.objective_col and v.lower < v.upper
        ]
        if not free_cols:
            return nom_res

        # k=0: positive uniform scale tilt; k=1: negative uniform scale tilt;
        # k>=2: deterministic signed Rademacher/uniform direction
        direction: dict[int, float] = {}
        for col in free_cols:
            scale = max(1.0, abs(nom_res.primal[col]))
            if k == 0:
                direction[col] = 1.0 / scale
            elif k == 1:
                direction[col] = -1.0 / scale
            else:
                direction[col] = rng.choice((-1.0, 1.0)) * rng.uniform(0.5, 1.0) / scale

        # Adaptive damping guarantees perturbed point stays feasible & inside near-optimal envelope
        obj_scale = max(abs(nom_obj) if nom_obj is not None else 0.0, 1e-6)
        eta = float(epsilon) * obj_scale
        for _ in range(6):
            tilted = _build_tilted_problem(
                tight_prob,
                obj_eq_idx=obj_eq_idx,
                direction=direction,
                eta=eta,
                start_x=nom_res.primal,
            )
            with _single_thread_blas_openmp():
                cand = solve_problem(tilted, solver_name=solver_pref)
            if cand.has_feasible_solution and cand.primal and nom_obj is not None:
                # The runtime records the original model. Restore its objective before checking every row.
                cand_obj = _evaluate_original_objective(problem, obj_eq_idx, cand.primal)
                if cand_obj is not None:
                    primal = list(cand.primal)
                    primal[problem.objective_col] = cand_obj
                    rel_delta = abs(cand_obj - nom_obj) / max(abs(nom_obj), 1e-8)
                    if rel_delta <= obj_rel_tol and verify_primal_feasibility(problem, primal, feas_tol=1e-6)[0]:
                        sam_obj_delta_rel = rel_delta
                        applied_eta = eta
                        return replace(cand, primal=primal, objective_value=cand_obj)
            eta *= 0.25

        balanced_feasible = False
        raise RunnerError("No tilted SAM solve verified against the original model within the objective tolerance")

    pert_outputs: dict[tuple[str, str], float] = {}
    solved_ok = False
    pert_err: Optional[str] = None
    try:
        _execute_step(
            run_id=run_id,
            step_name="data",
            step_kind="data",
            step_index=1,
            total_steps=2,
            workdir=pert_ws,
            logs_dir=pert_logs,
            outputs_dir=pert_out,
            project=proj_info,
            country=country,
            to_year=to_year,
            scenario=None,
            sam_file=sam_file_arg,
            progress_callback=None,
            run_started_perf=started,
            custom_solve_wrapper=_pert_solve,
        )
        _, _, pert_bau_gdx = _execute_step(
            run_id=run_id,
            step_name="baseline",
            step_kind="baseline",
            step_index=2,
            total_steps=2,
            workdir=pert_ws,
            logs_dir=pert_logs,
            outputs_dir=pert_out,
            project=proj_info,
            country=country,
            to_year=to_year,
            scenario=None,
            sam_file=sam_file_arg,
            progress_callback=None,
            run_started_perf=started,
        )
        if pert_bau_gdx is not None and pert_bau_gdx.is_file():
            pert_outputs = _extract_sector_outputs(pert_bau_gdx, symbol_candidates=sector_symbols)
            solved_ok = bool(pert_outputs)
    except Exception as exc:
        pert_err = str(exc)

    return {
        "index": k,
        "seed": pert_seed,
        "eta": applied_eta,
        "sam_obj_delta_rel": sam_obj_delta_rel,
        "balanced_feasible": balanced_feasible,
        "solved": solved_ok,
        "max_sector_shift": 0.0,
        "error": pert_err,
    }, pert_outputs


_Function = TypeVar("_Function", bound=Callable[..., Any])


def _holds_run(function: _Function) -> _Function:
    """Every public call holds the run it works on, from its call of ``_hold`` until it returns."""
    @wraps(function)
    def call(*args: Any, **options: Any) -> Any:
        with ExitStack() as stack:
            options.setdefault("_hold", lambda *run: stack.enter_context(hold_run(*run)))
            return function(*args, **options)

    return call  # type: ignore[return-value]


@_holds_run
def run_sam_sensitivity(
    project_dir: Union[Path, str],
    run_dir: Union[Path, str],
    *,
    baseline_gdx: Union[Path, str],
    country: str = "GHA",
    to_year: int = 2050,
    sam_path: Optional[Union[Path, str]] = None,
    num_perturbations: int = DEFAULT_SENSITIVITY_PERTURBATIONS,
    epsilon: float = DEFAULT_SENSITIVITY_EPSILON,
    threshold: float = DEFAULT_SENSITIVITY_THRESHOLD,
    obj_rel_tol: float = DEFAULT_SENSITIVITY_OBJ_REL_TOL,
    seed: int = 202601,
    sector_symbols: Sequence[str] = ("xp", "x"),
    min_level: float = 1e-6,
    progress_callback: Optional[Callable[[ProgressEvent], Any]] = None,
    run_id: str = "",
    jobs: int = 1,
    _hold: Any = None,
) -> SamSensitivityReport:
    """Probe flat-valley SAM sensitivity with deterministic near-optimal perturbations.

    Re-solves the SAM-balancing data step under ``num_perturbations`` tiny deterministic
    near-optimal tilts (keeping all balancing constraints feasible and the balancing
    objective within ``obj_rel_tol`` of optimal), re-runs the baseline CGE model on each
    perturbed balanced SAM, and flags sectors whose baseline output shifts beyond
    ``threshold`` (default 5%) as an informational data-flatness finding (never an error).
    """
    _validate_jobs(jobs)
    rdir = Path(run_dir).resolve()
    _hold(rdir, jobs)
    proj_info = _resolve_project_info(project_dir)
    base_gdx_path = Path(baseline_gdx).resolve()
    if not base_gdx_path.is_file():
        raise RunnerError(f"Baseline GDX not found for SAM sensitivity: {base_gdx_path}")

    nominal_outputs = _extract_sector_outputs(base_gdx_path, symbol_candidates=sector_symbols)
    if not nominal_outputs:
        report = SamSensitivityReport(
            status="ok",
            threshold=threshold,
            epsilon=epsilon,
            num_perturbations=0,
            summary="No sector output records found in baseline GDX; skipped SAM sensitivity.",
        )
        _atomic_write_json(rdir / SENSITIVITY_FILENAME, report.to_dict())
        return report

    data_entry = _detect_step_entry_file(proj_info.model_dir, "data")
    if data_entry is None:
        report = SamSensitivityReport(
            status="ok",
            threshold=threshold,
            epsilon=epsilon,
            num_perturbations=0,
            summary="Project has no separate SAM-balancing data step; SAM sensitivity skipped.",
        )
        _atomic_write_json(rdir / SENSITIVITY_FILENAME, report.to_dict())
        return report

    started = time.perf_counter()
    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="sensitivity_started",
            run_id=run_id or rdir.name,
            step="sam_sensitivity",
            step_index=1,
            total_steps=1,
            pct=0.0,
            message=f"Running SAM flat-valley sensitivity ({num_perturbations} deterministic perturbations)",
            status="running",
            elapsed_seconds=0.0,
        ),
    )

    state_path = rdir / STATE_FILENAME
    state: Any = None
    with suppress(OSError, ValueError):
        state = json.loads(state_path.read_text(encoding="utf-8"))
    finished = isinstance(state, dict) and state.get("status") == "completed"  # not while its draws change
    if finished:
        _atomic_write_json(state_path, {**state, "status": "running"})

    sens_root = rdir / "sensitivity"
    sens_root.mkdir(parents=True, exist_ok=True)
    sam_file_arg: Optional[str] = None
    if sam_path is not None:
        spath_check = Path(sam_path).resolve()
        if not spath_check.is_file():
            raise RunnerError(f"Custom SAM file not found: {sam_path}")
        safe_sam_name = _validate_safe_identifier(spath_check.name, "SAM filename")
        sam_file_arg = f"inputs/{safe_sam_name}"

    pert_records: list[dict[str, Any]] = []
    worst_per_sector: dict[str, tuple[float, Optional[str], float, float, int]] = {}
    all_sectors = sorted({sec for sec, _ in nominal_outputs})
    sector_shifts: dict[str, float] = {sec: 0.0 for sec in all_sectors}

    draw = partial(
        _run_sensitivity_draw, seed=seed, sens_root=sens_root, proj_info=proj_info,
        sam_path=sam_path, sam_file_arg=sam_file_arg, country=country, to_year=to_year,
        run_id=run_id or rdir.name, started=started, epsilon=epsilon, obj_rel_tol=obj_rel_tol,
        sector_symbols=tuple(sector_symbols),
    )
    count = int(num_perturbations)
    names = [f"sensitivity draw {k + 1}" for k in range(count)]
    with ExitStack() as stack:
        parallel = jobs > 1 and count > 0
        if parallel:
            workers = stack.enter_context(Workers(rdir, jobs, lambda event: None))
            for k, name in enumerate(names):
                workers.add(name, draw, k)
            workers.start()

        for k, name in enumerate(names):
            record, pert_outputs = workers.result(name) if parallel else draw(k)
            pert_max_shift = 0.0
            for (sec, yr), nom_val in nominal_outputs.items():
                if abs(nom_val) < min_level:
                    continue
                pval = pert_outputs.get((sec, yr))
                if pval is None:
                    continue
                rel_shift = abs(pval - nom_val) / abs(nom_val)
                pert_max_shift = max(pert_max_shift, rel_shift)
                if rel_shift > sector_shifts.get(sec, 0.0):
                    sector_shifts[sec] = rel_shift
                    worst_per_sector[sec] = (rel_shift, yr or None, nom_val, pval, k)
            record["max_sector_shift"] = round(float(pert_max_shift), 6)
            pert_records.append(record)
            if parallel:
                _emit_progress(
                    progress_callback,
                    ProgressEvent(
                        event="sensitivity_draw_completed",
                        run_id=run_id or rdir.name,
                        step="sam_sensitivity",
                        step_index=1,
                        total_steps=1,
                        pct=100.0 * (k + 1) / count,
                        message=f"Finished SAM sensitivity draw {k + 1} of {count}",
                        status="completed" if record["solved"] else "failed",
                        elapsed_seconds=time.perf_counter() - started,
                    ),
                )

    flagged: list[FlaggedSector] = []
    for sec in sorted(sector_shifts, key=lambda s: sector_shifts[s], reverse=True):
        shift = sector_shifts[sec]
        if shift > threshold and sec in worst_per_sector:
            rel_shift, worst_yr, nom_val, pval, pert_idx = worst_per_sector[sec]
            flagged.append(
                FlaggedSector(
                    sector=sec,
                    max_rel_shift=rel_shift,
                    threshold=threshold,
                    worst_year=worst_yr,
                    nominal_value=nom_val,
                    perturbed_value=pval,
                    perturbation_index=pert_idx,
                    severity="info",
                    finding=(
                        f"Informational data-flatness finding: baseline output of sector '{sec}' "
                        f"shifted by {rel_shift * 100:.2f}% (threshold {threshold * 100:.1f}%) "
                        f"under a near-optimal balanced SAM perturbation. This reflects flat-valley "
                        f"sensitivity in the SAM balancing data, not a solver failure."
                    ),
                )
            )

    succeeded_count = sum(1 for r in pert_records if r.get("solved"))
    if succeeded_count == 0:
        status = "failed"
        first_err = next((str(r["error"]) for r in pert_records if r.get("error")), "all perturbations failed")
        summary = (
            f"SAM sensitivity failed: 0 of {num_perturbations} near-optimal SAM perturbations succeeded "
            f"({first_err})."
        )
    elif flagged:
        status = "advisory"
        names = ", ".join(f.sector for f in flagged[:5])
        summary = (
            f"Informational data-flatness finding: {len(flagged)} sector(s) shifted > "
            f"{threshold * 100:.1f}% across {succeeded_count}/{num_perturbations} near-optimal balanced SAM "
            f"perturbations ({names})."
        )
    elif succeeded_count < num_perturbations:
        status = "incomplete"
        max_seen = max(sector_shifts.values(), default=0.0)
        summary = (
            f"Incomplete SAM sensitivity: only {succeeded_count} of {num_perturbations} perturbations succeeded; "
            f"among completed runs, {len(sector_shifts)} sector(s) stayed within {threshold * 100:.1f}% "
            f"(max shift {max_seen * 100:.2f}%)."
        )
    else:
        status = "ok"
        max_seen = max(sector_shifts.values(), default=0.0)
        summary = (
            f"All {len(sector_shifts)} sector(s) stayed within {threshold * 100:.1f}% "
            f"(max shift {max_seen * 100:.2f}%) across {num_perturbations} near-optimal SAM perturbations."
        )

    report = SamSensitivityReport(
        status=status,
        threshold=float(threshold),
        epsilon=float(epsilon),
        num_perturbations=int(num_perturbations),
        perturbations=pert_records,
        sector_shifts=sector_shifts,
        flagged_sectors=flagged,
        summary=summary,
    )
    _atomic_write_json(rdir / SENSITIVITY_FILENAME, report.to_dict())
    if finished:
        _atomic_write_json(state_path, state)

    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="sensitivity_completed",
            run_id=run_id or rdir.name,
            step="sam_sensitivity",
            step_index=1,
            total_steps=1,
            pct=100.0,
            message=summary,
            status=status,
            elapsed_seconds=time.perf_counter() - started,
        ),
    )
    return report


# ---------------------------------------------------------------------------
# Main turnkey run orchestrator
# ---------------------------------------------------------------------------


def _invoke_reports(
    run_dir: Path,
    *,
    baseline_gdx: Optional[Path],
    scenario_gdxs: Mapping[str, Path],
    solve_records_by_step: Mapping[str, Sequence[Mapping[str, Any]]],
    reference_dir: Optional[Path],
    sam_sensitivity: Optional[SamSensitivityReport],
    provenance: Mapping[str, Any],
    reports_fn: Optional[Callable[..., Any]],
    target_years: Optional[Sequence[str]] = None,
) -> tuple[Optional[Any], Optional[Any]]:
    sens_dict = sam_sensitivity.to_dict() if sam_sensitivity is not None else None
    if reports_fn is not None:
        out = reports_fn(
            run_dir=run_dir,
            baseline_gdx=baseline_gdx,
            scenario_gdxs=dict(scenario_gdxs),
            solve_records=dict(solve_records_by_step),
            reference_dir=reference_dir,
            sam_sensitivity=sens_dict,
            provenance=dict(provenance),
        )
        if isinstance(out, tuple) and len(out) == 2:
            return out[0], out[1]
        return out, None

    try:
        checks_mod = importlib.import_module("opengams.manage.checks")
        reports_mod = importlib.import_module("opengams.manage.reports")
        check_fn = getattr(checks_mod, "check_run_results", None)
        gen_fn = getattr(reports_mod, "generate_reports", None)
    except Exception:
        return None, None

    if not callable(check_fn):
        return None, None

    verification = check_fn(
        run_dir,
        baseline_gdx=baseline_gdx,
        scenario_gdxs=dict(scenario_gdxs),
        solve_records=dict(solve_records_by_step),
        reference_dir=reference_dir,
        sam_sensitivity=sens_dict,
        target_years=target_years,
    )
    artifacts = None
    if callable(gen_fn):
        artifacts = gen_fn(
            run_dir,
            verification,
            baseline_gdx=baseline_gdx,
            scenario_gdxs=dict(scenario_gdxs),
            provenance=dict(provenance),
        )
    return verification, artifacts


@_holds_run
def run_project(
    project_dir: Union[Path, str],
    *,
    country: Optional[str] = None,
    to_year: Optional[int] = None,
    scenarios: Optional[Sequence[str]] = None,
    sam_path: Optional[Union[Path, str]] = None,
    reference_dir: Optional[Union[Path, str]] = None,
    resume_dir: Optional[Union[Path, str]] = None,
    trust_model: bool = False,
    trust_callback: Optional[Callable[[TrustPrompt], bool]] = None,
    progress_callback: Optional[Callable[[ProgressEvent], Any]] = None,
    sam_sensitivity: bool = False,
    jobs: int = 1,
    skip_preflight: bool = False,
    preflight_fn: Optional[Callable[..., Any]] = None,
    reports_fn: Optional[Callable[..., Any]] = None,
    sensitivity_threshold: float = DEFAULT_SENSITIVITY_THRESHOLD,
    sensitivity_perturbations: int = DEFAULT_SENSITIVITY_PERTURBATIONS,
    sensitivity_epsilon: float = DEFAULT_SENSITIVITY_EPSILON,
    _hold: Any = None,
) -> RunResult:
    """Execute a MANAGE project end-to-end inside a fresh immutable run folder (or resume one)."""
    _validate_jobs(jobs)
    proj_path = Path(project_dir).resolve()

    # 1. Fail-fast preflight BEFORE touching any files
    _run_preflight(proj_path, skip_preflight=skip_preflight, preflight_fn=preflight_fn)

    # 2. Load project metadata (strict on manage.toml and project.json)
    project = _resolve_project_info(proj_path)

    # 3. Handle --resume validation, path confinement, and original settings recovery FIRST
    resume_state: Optional[dict[str, Any]] = None
    resolved_resume_dir: Optional[Path] = None
    if resume_dir is not None:
        raw_resume = Path(resume_dir)
        if raw_resume.is_symlink():
            raise RunnerError(f"Cannot resume: symlinked run directory is not permitted: {resume_dir}")
        runs_root = project.runs_dir.resolve()
        cand_resume = raw_resume.resolve()
        if not cand_resume.is_relative_to(runs_root) or cand_resume == runs_root:
            raise RunnerError(
                f"Cannot resume: run directory {resume_dir!r} must reside strictly inside {runs_root}"
            )
        state_path = cand_resume / STATE_FILENAME
        if not cand_resume.is_dir() or not state_path.is_file() or state_path.is_symlink():
            raise RunnerError(f"Cannot resume: missing run directory or {STATE_FILENAME} in {resume_dir}")
        _hold(cand_resume, jobs)
        try:
            loaded_state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunnerError(f"Cannot resume: unreadable {state_path}: {exc}") from exc
        if not isinstance(loaded_state, dict):
            raise RunnerError(f"Cannot resume: malformed {state_path}")
        resume_state = loaded_state
        resolved_resume_dir = cand_resume

        orig_country = str(resume_state.get("country") or project.country)
        orig_to_year = int(resume_state.get("to_year") or project.end_year)
        orig_scenarios = tuple(str(s) for s in resume_state.get("scenarios", project.scenarios))  # can be empty
        orig_sam_path = resume_state.get("sam_path")

        if country is not None and country.lower() != orig_country.lower():
            raise RunnerError(
                f"Cannot resume run {resume_state.get('run_id', cand_resume.name)}: "
                f"requested country={country!r} conflicts with original run country={orig_country!r}."
            )
        if to_year is not None and int(to_year) != orig_to_year:
            raise RunnerError(
                f"Cannot resume run {resume_state.get('run_id', cand_resume.name)}: "
                f"requested to_year={to_year} conflicts with original run to_year={orig_to_year}."
            )
        if scenarios is not None and [s.lower() for s in dict.fromkeys(scenarios)] != [s.lower() for s in orig_scenarios]:
            raise RunnerError(
                f"Cannot resume run {resume_state.get('run_id', cand_resume.name)}: "
                f"requested scenarios={list(scenarios)!r} conflicts with original run scenarios={list(orig_scenarios)!r}."
            )
        if sam_path is not None:
            cand_sam_str = str(Path(sam_path).resolve())
            if orig_sam_path is None or cand_sam_str != str(Path(str(orig_sam_path)).resolve()):
                raise RunnerError(
                    f"Cannot resume run {resume_state.get('run_id', cand_resume.name)}: "
                    f"requested sam_path={sam_path!r} conflicts with original run sam_path={orig_sam_path!r}."
                )

        changed = _changed_settings(project, cand_resume, resume_state, orig_country, orig_to_year)
        if changed:
            raise RunnerError(
                f"Cannot resume run {resume_state.get('run_id', cand_resume.name)}: manage.toml changed since the run started "
                f"({'; '.join(changed)}). Undo the change, or start a new run."
            )
        choices: dict[str, Any] = {"country": orig_country, "to_year": orig_to_year, "scenarios": orig_scenarios, "sam": None}
        if orig_sam_path is not None:
            # The run goes on with its own copy of the SAM, whatever became of the original
            original = Path(str(orig_sam_path))
            copy = cand_resume / "inputs" / original.name
            choices["sam"] = copy if copy.is_file() else original.resolve()
            started_with = _sam_checksum(cand_resume, resume_state, orig_country, original.name)
            for file in (choices["sam"], original) if sam_path is not None else (choices["sam"],):
                if started_with and file.is_file() and sha256_file(file) != started_with:
                    raise RunnerError(f"Cannot resume run {cand_resume.name}: {file} changed since the run started. Start a new run instead.")
        sam_sensitivity = sam_sensitivity or bool(resume_state.get("sam_sensitivity"))
        if reference_dir is None:
            reference_dir = resume_state.get("reference_dir")
    else:
        choices = _new_run_choices(project, country, to_year, scenarios, sam_path)

    # 4. Check every choice upfront (read-only)
    model_has_data_step = _detect_step_entry_file(project.model_dir, "data") is not None
    inputs = _check_inputs(
        project, **choices, reference_dir=reference_dir, sam_sensitivity=sam_sensitivity, has_data_step=model_has_data_step,
    )
    safe_country, safe_to_year, safe_scenarios = inputs.country, inputs.to_year, inputs.scenarios
    if resume_dir is not None:  # its steps and folders have the names as they were typed then
        safe_country, safe_scenarios = orig_country, orig_scenarios
    resolved_sam, safe_sam_filename, sam_mode, bridge_stem = inputs.sam, inputs.sam_name, inputs.sam_mode, inputs.bridge_stem
    resolved_ref = inputs.reference

    # 5. Verify pinned execution consent BEFORE creating any run folder or executing code
    live_manifest_sha256 = compute_manifest_sha256(project.model_dir)
    ensure_trusted(
        proj_path,
        pinned_commit=project.pinned_commit,
        model_dir=project.model_dir,
        expected_manifest_sha256=project.expected_manifest_sha256,
        trust_model=trust_model,
        trust_callback=trust_callback,
    )

    # 6. Determine ordered step plan
    has_data_step = model_has_data_step and sam_mode != "manage_bridge"
    step_plan: list[tuple[str, str, Optional[str]]] = []
    if has_data_step:
        step_plan.append(("data", "data", None))
    step_plan.append(("baseline", "baseline", None))
    for sc in safe_scenarios:
        step_plan.append((f"scenario:{sc}", "scenario", sc))

    # 7. Allocate fresh immutable run folder OR verify existing workspace for --resume
    run_started_perf = time.perf_counter()
    if resolved_resume_dir is not None and resume_state is not None:
        run_dir = resolved_resume_dir
        state = resume_state
        run_id = str(state.get("run_id") or run_dir.name)
        created_at = str(state.get("created_at") or _utc_now_iso())
        prior_manifest = state.get("manifest_sha256")
        if prior_manifest and not is_unchanged(project.model_dir, str(prior_manifest)):
            raise RunnerError(
                f"Cannot resume run {run_id}: model manifest changed since the run started "
                f"({str(prior_manifest)[:12]} != {live_manifest_sha256[:12]}). Start a new run instead."
            )
        workspace_dir = run_dir / "workspace"
        if not workspace_dir.is_dir():
            _copy_clean_workspace(project.model_dir, workspace_dir)
            ws_hash = _compute_workspace_manifest_sha256(run_dir)
            state["workspace_manifest_sha256"] = ws_hash
        else:
            expected_ws_hash = state.get("workspace_manifest_sha256")
            live_ws_hash = _compute_workspace_manifest_sha256(run_dir)
            # OpenGAMS 0.4.1 also counted the files of the system
            recorded_by = (live_ws_hash, _compute_workspace_manifest_sha256(run_dir, system_files=True))
            if not expected_ws_hash or str(expected_ws_hash) not in recorded_by:
                revoke_trust(proj_path)
                raise TrustError(
                    f"Cannot resume run {run_id}: workspace files inside {run_dir} were modified "
                    "after the checkpoint was recorded (or workspace hash is missing). "
                    "Stored execution consent has been revoked; inspect the workspace or start a fresh run."
                )
            state["manifest_sha256"], state["workspace_manifest_sha256"] = live_manifest_sha256, live_ws_hash
            if resolved_sam is not None and not state.get("sam_sha256"):  # a run of 0.4.1, just checked
                state["sam_sha256"] = sha256_file(resolved_sam)
            if not state.get("project_settings") and project.project_config is not None:
                state["project_settings"] = project.project_config.settings.to_dict()
            _atomic_write_json(run_dir / STATE_FILENAME, state)
            for path in list(workspace_dir.rglob("*")):
                if path.is_file() and is_system_file(path):
                    path.chmod(0o600)  # Windows does not delete a file that is read-only
                    path.unlink()
    else:
        _check_scenario_names(project.runs_dir, safe_scenarios)
        run_id, run_dir = _create_immutable_run_dir(project.runs_dir, safe_country)
        try:
            _hold(run_dir, jobs)
        except BaseException:
            with suppress(OSError):
                run_dir.rmdir()
            raise
        created_at = _utc_now_iso()
        workspace_dir = run_dir / "workspace"
        _copy_clean_workspace(project.model_dir, workspace_dir)
        ws_hash = _compute_workspace_manifest_sha256(run_dir)
        state = {
            "schema_version": "1.0",
            "run_id": run_id,
            "status": "running",
            "created_at": created_at,
            "updated_at": created_at,
            "country": safe_country,
            "to_year": safe_to_year,
            "scenarios": list(safe_scenarios),
            "sam_path": str(resolved_sam) if resolved_sam else None,
            "sam_mode": sam_mode,
            "sam_sha256": sha256_file(resolved_sam) if resolved_sam else None,
            "sam_sensitivity": bool(sam_sensitivity),
            "reference_dir": str(resolved_ref) if resolved_ref else None,
            "project_settings": project.project_config.settings.to_dict() if project.project_config is not None else None,
            "pinned_commit": project.pinned_commit,
            "manifest_sha256": live_manifest_sha256,
            "workspace_manifest_sha256": ws_hash,
            "steps": {name: {"step": name, "status": "pending"} for name, _, _ in step_plan},
        }
        _atomic_write_json(run_dir / STATE_FILENAME, state)

    logs_dir = run_dir / "logs"
    outputs_dir = run_dir / "outputs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    outputs_dir.mkdir(parents=True, exist_ok=True)

    # Snapshot custom SAM into immutable run inputs/ and stage into workspace according to sam_mode
    staged_sam_name: Optional[str] = None
    if resolved_sam is not None and safe_sam_filename is not None:
        run_inputs_dir = run_dir / "inputs"
        run_inputs_dir.mkdir(parents=True, exist_ok=True)
        snap_sam = run_inputs_dir / safe_sam_filename
        if not snap_sam.exists():
            shutil.copy2(resolved_sam, snap_sam)
        if sha256_file(snap_sam) != state.get("sam_sha256", sha256_file(snap_sam)):
            raise RunnerError(f"{resolved_sam} changed while the run started. Start a new run.")
        resolved_sam = snap_sam
        if sam_mode == "manage_bridge" and bridge_stem is not None:
            ws_reg = workspace_dir / "reg" / safe_country
            ws_reg.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap_sam, ws_reg / f"{bridge_stem}.xlsx")
            ws_sim = ws_reg / "sim"
            ws_sim.mkdir(parents=True, exist_ok=True)
            for cand_shock_dir in (workspace_dir / "inc" / "shockFiles", workspace_dir / "inc" / "shockfiles"):
                if cand_shock_dir.is_dir():
                    for inc_file in cand_shock_dir.glob("*.inc"):
                        dest_inc = ws_sim / inc_file.name
                        if not dest_inc.exists():
                            shutil.copy2(inc_file, dest_inc)
                    break
            state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir)
            _atomic_write_json(run_dir / STATE_FILENAME, state)
        else:
            ws_inputs = workspace_dir / "inputs"
            ws_inputs.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap_sam, ws_inputs / safe_sam_filename)
            staged_sam_name = f"inputs/{safe_sam_filename}"
            state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir)
            _atomic_write_json(run_dir / STATE_FILENAME, state)

    # Collect SHA-256 of every input file (including --sam and reference files)
    extra_input_files: list[Path] = []
    if resolved_sam is not None:
        extra_input_files.append(resolved_sam)
    if resolved_ref is not None:
        for ref_file in sorted(resolved_ref.iterdir()):
            if ref_file.is_file():
                extra_input_files.append(ref_file)
    input_hashes = collect_input_hashes(
        proj_path,
        model_dir=project.model_dir,
        extra_files=extra_input_files,
    )
    ipopt_info = detect_ipopt_info()

    resolved_settings: dict[str, Any] = {
        "country": safe_country,
        "start_year": project.start_year,
        "to_year": safe_to_year,
        "last_year": max(project.last_year, safe_to_year),
        "scenarios": list(safe_scenarios),
        "sam_path": state.get("sam_path"),
        "sam_mode": sam_mode,
        "sam_read": {"text": inputs.sam_text, "file": None, "sha256": None},
        "bridge_file": bridge_stem,
        "reference_dir": str(resolved_ref) if resolved_ref else None,
        "solver": project.solver,
        "qcp_solver": project.qcp_solver or project.solver,
        "optdir": project.optdir,
        "sam_tol": project.sam_tol,
        "sam_constr_viol_tol": project.sam_constr_viol_tol,
        "sam_single_thread": True,
        "sam_sensitivity": bool(sam_sensitivity),
        "resumed": resume_dir is not None,
        "notes": list(inputs.notes),
    }

    total_steps = len(step_plan)
    step_results: dict[str, StepResult] = {}
    baseline_gdx: Optional[Path] = None
    scenario_gdxs: dict[str, Path] = {}
    run_error: Optional[str] = None
    final_status = "completed"

    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="run_started",
            run_id=run_id,
            step="init",
            step_index=0,
            total_steps=total_steps,
            pct=0.0,
            message=(
                f"{'Resuming' if resume_dir else 'Starting'} run {run_id} "
                f"(country={safe_country}, to_year={safe_to_year}, scenarios={list(safe_scenarios)}). "
                f"SAM: {inputs.sam_text}" + "".join(f"\nNote: {note}" for note in inputs.notes)
            ),
            status="running",
            elapsed_seconds=0.0,
        ),
    )

    def note_sam_read() -> None:
        """Record the file from which the baseline takes its SAM, as it is now."""
        file = run_dir / "inputs" / (safe_sam_filename or "")
        if project.project_config is not None and sam_mode != "model_samFile" and _model_references_global(project.model_dir, "bridgeFile"):
            stem = bridge_stem or project.project_config.settings.resolved_bridge_file(safe_country)
            file = workspace_dir / "reg" / safe_country / f"{stem}.xlsx"
        if file.is_file():
            resolved_settings["sam_read"].update(file=file.relative_to(run_dir).as_posix(), sha256=sha256_file(file))
        state["sam_read"] = resolved_settings["sam_read"]

    state_steps: dict[str, Any] = state.setdefault("steps", {})

    def completed_checkpoint(step_name: str) -> Optional[Mapping[str, Any]]:
        prior = state_steps.get(step_name)
        if resume_dir is not None and isinstance(prior, Mapping) and prior.get("status") == "completed":
            output = prior.get("output_gdx")
            if not output or Path(output).is_file():
                return prior
        return None

    parallel_scenarios = []
    if jobs > 1:
        parallel_scenarios = [
            (idx, name, scenario)
            for idx, (name, kind, scenario) in enumerate(step_plan, start=1)
            if kind == "scenario" and completed_checkpoint(name) is None
        ]
    if jobs > 1:
        resolved_settings["jobs"] = jobs

    parallel_pct = 0.0
    contributions: dict[str, float] = {}

    def parallel_progress(event: ProgressEvent) -> None:
        nonlocal parallel_pct
        # Each worker reports a percentage offset by its position in the serial plan.
        span = 100.0 / total_steps
        own = event.pct - (event.step_index - 1) * span
        contributions[event.step] = max(contributions.get(event.step, 0.0), own)
        parallel_pct = min(100.0, (total_steps - len(parallel_scenarios)) * span + sum(contributions.values()))
        _emit_progress(progress_callback, replace(event, pct=parallel_pct))

    workers: Optional[Workers] = None
    with ExitStack() as stack:
        for idx, (step_name, step_kind, scenario_name) in enumerate(step_plan, start=1):
            prior = completed_checkpoint(step_name)
            if prior is not None:
                if step_kind == "baseline":
                    if state.get("sam_read"):
                        resolved_settings["sam_read"] = state["sam_read"]
                    else:
                        note_sam_read()
                prior_gdx_raw = prior.get("output_gdx")
                prior_gdx = Path(prior_gdx_raw) if prior_gdx_raw else None
                restored = StepResult.from_dict(prior)
                restored.resumed_from_checkpoint = True
                step_results[step_name] = restored
                if step_kind == "baseline" and prior_gdx is not None:
                    baseline_gdx = prior_gdx
                elif step_kind == "scenario" and scenario_name and prior_gdx is not None:
                    scenario_gdxs[scenario_name] = prior_gdx
                _emit_progress(
                    progress_callback,
                    ProgressEvent(
                        event="step_skipped",
                        run_id=run_id,
                        step=step_name,
                        step_index=idx,
                        total_steps=total_steps,
                        pct=max(parallel_pct, (idx / max(1, total_steps)) * 100.0),
                        message=f"Skipping completed step {step_name} (resumed from checkpoint)",
                        status="skipped",
                        elapsed_seconds=time.perf_counter() - run_started_perf,
                    ),
                )
                continue

            # Mark step running in state.json atomically before execution
            state_steps[step_name] = {
                "step": step_name,
                "status": "running",
                "started_at": _utc_now_iso(),
            }
            state["status"] = "running"
            state["updated_at"] = _utc_now_iso()
            _atomic_write_json(run_dir / STATE_FILENAME, state)

            parallel_step = step_kind == "scenario" and jobs > 1

            # Isolate each scenario inside its own workspace copy of the post-baseline workspace;
            # if resuming an incomplete 'data' step, start from a fresh clean model/ copy.
            if step_kind == "scenario" and scenario_name is not None:
                step_workdir = run_dir / "workspace_scenarios" / scenario_name
                if not parallel_step:
                    _copy_clean_workspace(workspace_dir, step_workdir)
            else:
                if step_kind == "data" and resume_dir is not None:
                    _copy_clean_workspace(project.model_dir, workspace_dir)
                    if resolved_sam is not None:
                        ws_inputs = workspace_dir / "inputs"
                        ws_inputs.mkdir(parents=True, exist_ok=True)
                        snap_sam = run_dir / "inputs" / resolved_sam.name
                        if snap_sam.is_file():
                            shutil.copy2(snap_sam, ws_inputs / snap_sam.name)
                step_workdir = workspace_dir

            if step_kind == "baseline":
                note_sam_read()

            try:
                step_args = dict(
                    run_id=run_id,
                    step_name=step_name,
                    step_kind=step_kind,
                    step_index=idx,
                    total_steps=total_steps,
                    project=project,
                    country=safe_country,
                    to_year=safe_to_year,
                    scenario=scenario_name,
                    sam_file=staged_sam_name,
                    bridge_file=bridge_stem,
                    run_started_perf=run_started_perf,
                )
                completed_event = None
                if parallel_step:
                    if workers is None:
                        # Scenario names share filesystem paths on case-insensitive hosts.
                        distinct = len({name.casefold() for name in safe_scenarios}) == len(safe_scenarios)
                        workers = stack.enter_context(Workers(run_dir, jobs if distinct else 1, parallel_progress))
                        for planned_index, name, scenario in parallel_scenarios:
                            # Models can refer to their own workspace by name as well as by depth.
                            assert scenario is not None
                            workers.add(
                                name, _run_scenario_worker, workspace_dir, run_dir / "workspace_scenarios" / scenario,
                                workers.folder / str(planned_index),
                                dict(step_args, step_index=planned_index, step_name=name, scenario=scenario),
                            )
                        workers.start()
                    try:
                        sres, completed_event = workers.result(step_name)
                    except BaseException as exc:
                        if isinstance(partial_result := getattr(exc, "step_result", None), StepResult):
                            _publish_worker_files(partial_result, run_dir)
                        raise
                    _publish_worker_files(sres, run_dir)
                    out_gdx = Path(sres.output_gdx) if sres.output_gdx else None
                else:
                    sres, _, out_gdx = _execute_step(
                        **step_args, workdir=step_workdir, logs_dir=logs_dir, outputs_dir=outputs_dir,
                        progress_callback=progress_callback,
                    )
                step_results[step_name] = sres
                if step_kind == "baseline" and out_gdx is not None:
                    baseline_gdx = out_gdx
                elif step_kind == "scenario" and scenario_name and out_gdx is not None:
                    scenario_gdxs[scenario_name] = out_gdx

                state_steps[step_name] = {
                    **sres.to_dict(),
                    "completed_at": _utc_now_iso(),
                }
                state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir)
                state["updated_at"] = _utc_now_iso()
                _atomic_write_json(run_dir / STATE_FILENAME, state)
                if completed_event is not None:
                    parallel_progress(completed_event)
            except BaseException as exc:
                is_interrupt = isinstance(exc, KeyboardInterrupt)
                final_status = "interrupted" if is_interrupt else "failed"
                run_error = str(exc) or exc.__class__.__name__
                attached_res = getattr(exc, "step_result", None)
                if isinstance(attached_res, StepResult):
                    failed_rec = attached_res
                else:
                    failed_rec = StepResult(
                        step=step_name,
                        status="failed",
                        wall_seconds=0.0,
                        error=run_error,
                    )
                step_results[step_name] = failed_rec
                state_steps[step_name] = {
                    **failed_rec.to_dict(),
                    "failed_at": _utc_now_iso(),
                }
                state["status"] = final_status
                state["error"] = run_error
                with suppress(Exception):
                    state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir)
                state["updated_at"] = _utc_now_iso()
                _atomic_write_json(run_dir / STATE_FILENAME, state)

                # Persist partial provenance even on failure / interruption (preserving solve records!)
                partial_prov = build_provenance(
                    run_id=run_id,
                    project_dir=proj_path,
                    pinned_commit=project.pinned_commit,
                    manifest_sha256=live_manifest_sha256,
                    input_hashes=input_hashes,
                    settings=resolved_settings,
                    steps={k: v.to_dict() for k, v in step_results.items()},
                    created_at=created_at,
                    applied_patches=project.applied_patches,
                    source_mode=project.source_mode,
                    ipopt_info=ipopt_info,
                )
                write_provenance(run_dir, partial_prov)
                _emit_progress(
                    progress_callback,
                    ProgressEvent(
                        event="step_failed",
                        run_id=run_id,
                        step=step_name,
                        step_index=idx,
                        total_steps=total_steps,
                        pct=max(parallel_pct, ((idx - 1) / max(1, total_steps)) * 100.0),
                        message=f"Step {step_name} {final_status}: {run_error}",
                        status=final_status,
                        elapsed_seconds=time.perf_counter() - run_started_perf,
                    ),
                )
                raise

    if state.get("status") != "running":  # a resumed run whose steps are complete; its other files change from here on
        state["status"] = "running"
        state.pop("completed_at", None)
        _atomic_write_json(run_dir / STATE_FILENAME, state)

    # 6. Optional flat-valley SAM sensitivity (informational finding only)
    sensitivity_report: Optional[SamSensitivityReport] = None
    if sam_sensitivity and baseline_gdx is not None and baseline_gdx.is_file():
        sensitivity_report = run_sam_sensitivity(
            proj_path,
            run_dir,
            baseline_gdx=baseline_gdx,
            country=safe_country,
            to_year=safe_to_year,
            sam_path=resolved_sam,
            num_perturbations=sensitivity_perturbations,
            epsilon=sensitivity_epsilon,
            threshold=sensitivity_threshold,
            progress_callback=progress_callback,
            run_id=run_id,
            jobs=jobs,
            _hold=lambda *_: None,  # held already
        )

    # 7. Write full provenance.json
    provenance = build_provenance(
        run_id=run_id,
        project_dir=proj_path,
        pinned_commit=project.pinned_commit,
        manifest_sha256=live_manifest_sha256,
        input_hashes=input_hashes,
        settings=resolved_settings,
        steps={k: v.to_dict() for k, v in step_results.items()},
        created_at=created_at,
        applied_patches=project.applied_patches,
        source_mode=project.source_mode,
        ipopt_info=ipopt_info,
        sam_sensitivity=sensitivity_report.to_dict() if sensitivity_report else None,
    )
    provenance_path = write_provenance(run_dir, provenance)

    # 8. Invoke automated checks and reports with explicit target_years
    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="reports_started",
            run_id=run_id,
            step="reports",
            step_index=total_steps,
            total_steps=total_steps,
            pct=98.0,
            message="Running automated result checks and generating reports",
            status="running",
            elapsed_seconds=time.perf_counter() - run_started_perf,
        ),
    )
    solve_records_by_step = {k: list(v.solves) for k, v in step_results.items()}
    target_years = (
        [str(y) for y in range(project.start_year, safe_to_year + 1)]
        if project.start_year <= safe_to_year
        else [str(safe_to_year)]
    )
    checks_obj, artifacts_obj = _invoke_reports(
        run_dir,
        baseline_gdx=baseline_gdx,
        scenario_gdxs=scenario_gdxs,
        solve_records_by_step=solve_records_by_step,
        reference_dir=resolved_ref,
        sam_sensitivity=sensitivity_report,
        provenance=provenance,
        reports_fn=reports_fn,
        target_years=target_years,
    )
    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="reports_completed",
            run_id=run_id,
            step="reports",
            step_index=total_steps,
            total_steps=total_steps,
            pct=100.0,
            message="Completed checks and report generation",
            status="completed",
            elapsed_seconds=time.perf_counter() - run_started_perf,
        ),
    )

    state["status"] = final_status
    state.pop("error", None)  # of an earlier attempt
    state["completed_at"] = _utc_now_iso()
    state["updated_at"] = _utc_now_iso()
    state["baseline_gdx"] = str(baseline_gdx) if baseline_gdx else None
    state["scenario_gdxs"] = {k: str(v) for k, v in scenario_gdxs.items()}
    state["provenance_path"] = str(provenance_path)
    _atomic_write_json(run_dir / STATE_FILENAME, state)

    _emit_progress(
        progress_callback,
        ProgressEvent(
            event="run_completed",
            run_id=run_id,
            step="complete",
            step_index=total_steps,
            total_steps=total_steps,
            pct=100.0,
            message=f"Run {run_id} completed successfully",
            status=final_status,
            elapsed_seconds=time.perf_counter() - run_started_perf,
        ),
    )

    return RunResult(
        run_id=run_id,
        run_dir=run_dir,
        status=final_status,
        country=safe_country,
        to_year=safe_to_year,
        scenarios=safe_scenarios,
        steps=step_results,
        baseline_gdx=baseline_gdx,
        scenario_gdxs=scenario_gdxs,
        provenance_path=provenance_path,
        provenance=provenance,
        checks=checks_obj,
        artifacts=artifacts_obj,
        sam_sensitivity=sensitivity_report,
        error=run_error,
    )
