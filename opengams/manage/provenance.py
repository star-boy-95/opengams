"""Run provenance collection and serialization for ``opengams manage``.

Every run directory receives a complete ``provenance.json`` capturing the runtime
environment, IPOPT backend details, pinned model identity, SHA-256 hashes of all
inputs, resolved settings, and per-step / per-solve diagnostics.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import math
import os
import platform
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union

from opengams._version import __version__
from opengams.ir import (
    EqSense,
    OptimizationProblem,
    ProblemType,
    accurate_residual,
    complementarity_failures,
    row_violations,
)
from opengams.lang.runtime import SolveRecord
from opengams.manage.trust import is_system_file

PROVENANCE_FILENAME = "provenance.json"
PROVENANCE_SCHEMA_VERSION = "1.0"
_IGNORED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache"})
_YEAR_RE = re.compile(r"^(19\d{2}|20\d{2}|21\d{2}|2200)$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: Union[Path, str]) -> str:
    """Return the hex SHA-256 digest of a file on disk."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def detect_ipopt_info() -> dict[str, Any]:
    """Return structured IPOPT backend metadata without raising if unavailable."""
    for module_name in ("opengams.solvers.ipopt", "opengams.solvers._ipopt_capi"):
        try:
            mod = importlib.import_module(module_name)
        except Exception:
            continue
        info_fn = getattr(mod, "ipopt_backend_info", None)
        if callable(info_fn):
            try:
                raw = info_fn()
                if isinstance(raw, Mapping):
                    return {
                        "available": bool(raw.get("available", False)),
                        "backend": raw.get("backend"),
                        "library_path": raw.get("library_path"),
                        "version": raw.get("version"),
                        "reason": raw.get("reason"),
                    }
            except Exception:
                pass

    has_numpy = importlib.util.find_spec("numpy") is not None
    if not has_numpy:
        return {
            "available": False,
            "backend": None,
            "library_path": None,
            "version": None,
            "reason": "numpy is not installed",
        }

    # Check bundled opengams-ipopt package if present
    if importlib.util.find_spec("opengams_ipopt") is not None:
        try:
            pkg = importlib.import_module("opengams_ipopt")
            pkg_info = pkg.info() if callable(getattr(pkg, "info", None)) else {}
            lib_path = pkg_info.get("library_path")
            if lib_path:
                return {
                    "available": True,
                    "backend": "bundled",
                    "library_path": str(lib_path),
                    "version": pkg_info.get("ipopt_version") or pkg_info.get("package_version"),
                    "reason": None,
                }
        except Exception:
            pass

    # Check cyipopt fallback
    if importlib.util.find_spec("cyipopt") is not None:
        try:
            cy = importlib.import_module("cyipopt")
            return {
                "available": True,
                "backend": "cyipopt",
                "library_path": getattr(cy, "__file__", None),
                "version": getattr(cy, "__version__", None),
                "reason": None,
            }
        except Exception as exc:
            return {
                "available": False,
                "backend": None,
                "library_path": None,
                "version": None,
                "reason": f"cyipopt failed to import: {exc}",
            }

    return {
        "available": False,
        "backend": None,
        "library_path": None,
        "version": None,
        "reason": "Neither libipopt nor cyipopt is installed",
    }


def collect_input_hashes(
    project_dir: Union[Path, str],
    *,
    model_dir: Optional[Union[Path, str]] = None,
    extra_files: Sequence[Union[Path, str]] = (),
    model_files: Optional[Mapping[str, dict[str, Any]]] = None,
) -> dict[str, dict[str, Any]]:
    """Compute SHA-256 and byte sizes for project config, model files (unless ``model_files`` has them), and extra inputs."""
    proj = Path(project_dir).resolve()
    entries: dict[str, dict[str, Any]] = {f"model/{name}": entry for name, entry in (model_files or {}).items()}

    def _record(label: str, file_path: Path) -> None:
        if not file_path.is_file():
            return
        try:
            stat = file_path.stat()
            digest = sha256_file(file_path)
        except OSError:
            return
        entries[label] = {
            "path": str(file_path),
            "sha256": digest,
            "size_bytes": int(stat.st_size),
        }

    for config_name in ("project.json", "manage.toml", "manage.json"):
        cfg = proj / config_name
        if cfg.is_file():
            _record(config_name, cfg)

    mdir = Path(model_dir).resolve() if model_dir is not None else (proj / "model").resolve()
    if model_files is None and mdir.is_dir():
        for dirpath, dirnames, filenames in os.walk(mdir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
            cur = Path(dirpath)
            for fname in sorted(filenames):
                fpath = cur / fname
                if fpath.is_symlink() or not fpath.is_file() or is_system_file(fpath):
                    continue
                rel = fpath.relative_to(mdir).as_posix()
                _record(f"model/{rel}", fpath)

    for raw_extra in extra_files:
        epath = Path(raw_extra).resolve()
        if not epath.is_file():
            continue
        try:
            rel_label = epath.relative_to(proj).as_posix()
        except ValueError:
            rel_label = f"external/{epath.name}"
            suffix = 1
            while rel_label in entries and entries[rel_label]["path"] != str(epath):
                suffix += 1
                rel_label = f"external/{epath.stem}_{suffix}{epath.suffix}"
        _record(rel_label, epath)

    return dict(sorted(entries.items()))


def infer_solve_year(problem: OptimizationProblem) -> Optional[str]:
    """Infer the simulated calendar year (e.g. ``'2015'``) from equation or variable indices."""
    for eq in problem.equations:
        if eq.indices:
            last = str(eq.indices[-1])
            if _YEAR_RE.match(last):
                return last
    for var in problem.variables:
        if var.indices:
            last = str(var.indices[-1])
            if _YEAR_RE.match(last):
                return last
    return None


def unique_solve_year(problem: OptimizationProblem) -> Optional[str]:
    """A year safe to display, independent of the inference used for saved records and retries."""
    years = {label for rows in (problem.equations, problem.variables) for row in rows
             for label in row.indices if _YEAR_RE.fullmatch(label)}
    return years.pop() if len(years) == 1 else None


def compute_max_residual(problem: OptimizationProblem, primal: Sequence[float]) -> Optional[float]:
    """Compute the largest unscaled primal constraint or bound violation at ``primal``."""
    if not primal or len(primal) < problem.num_vars:
        return None
    x = [float(v) for v in primal]
    if not all(math.isfinite(v) for v in x):
        return None
    if problem.problem_type == ProblemType.MCP:  # a row may be nonzero where its variable is at a bound
        failures = complementarity_failures(problem, x)
        if failures is None:
            return None
        worst = max((amount for amount, _ in failures), default=0.0)
        return worst if worst > 0.0 or not failures else None  # a failure of 0 is a row that is not settled

    max_viol = 0.0
    for v in problem.variables:
        val = x[v.col]
        if math.isfinite(v.lower) and val < v.lower:
            max_viol = max(max_viol, v.lower - val)
        if math.isfinite(v.upper) and val > v.upper:
            max_viol = max(max_viol, val - v.upper)

    gap = largest_equation_gap(problem, x)
    return max(max_viol, gap[0]) if gap is not None else None


def largest_equation_gap(problem: OptimizationProblem, x: list[float]) -> Optional[tuple[float, str]]:
    """Unscaled equation gap, separate from any larger bound violation."""
    max_viol, name = 0.0, ""
    for eq in problem.equations:
        try:
            res = accurate_residual(eq, x)[0]
        except Exception:
            try:
                res = eq.eval_residual(x)[0]
            except Exception:
                return None
        if not math.isfinite(res):
            return None
        if eq.sense == EqSense.EQ:
            viol = abs(res)
        elif eq.sense == EqSense.LE:
            viol = max(0.0, res)
        elif eq.sense == EqSense.GE:
            viol = max(0.0, -res)
        else:
            viol = 0.0
        if viol > max_viol:
            max_viol, name = viol, eq.full_name
    return max_viol, name


def _clean_float(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def summarize_solve_record(
    record: SolveRecord,
    *,
    year: Optional[str] = None,
    step: Optional[str] = None,
    auxiliary: Optional[bool] = None,
    primal_tol: float = 1e-6,
) -> dict[str, Any]:
    """Convert a runtime :class:`SolveRecord` into a JSON-serializable summary."""
    prob = record.problem
    res = record.result
    resolved_year = year if year is not None else infer_solve_year(prob)
    max_res = compute_max_residual(prob, res.primal)
    if res.primal:
        try:
            viol_count = len(row_violations(prob, res.primal, primal_tol))
        except Exception:
            viol_count = 0 if res.has_feasible_solution else 1
    else:
        viol_count = 0 if res.has_feasible_solution else 1

    model_low = record.model_name.lower()
    if auxiliary is not None:
        is_aux = bool(auxiliary)
    elif step == "data":
        is_aux = False
    else:
        is_aux = resolved_year is None and not model_low.startswith("cge")
    summary: dict[str, Any] = {
        "model_name": record.model_name,
        "problem_type": prob.problem_type.value.upper(),
        "year": resolved_year,
        "num_eqs": prob.num_eqs,
        "num_vars": prob.num_vars,
        "solver_name": res.solver_name,
        "solve_status": res.solve_status.name,
        "solve_status_code": int(res.solve_status.value),
        "model_status": res.model_status.name,
        "model_status_code": int(res.model_status.value),
        "is_optimal": bool(res.is_optimal),
        "has_feasible_solution": bool(res.has_feasible_solution),
        "primal_violations": int(viol_count),
        "num_infes": int(viol_count),
        "auxiliary": is_aux,
        "iterations": int(res.iterations),
        "solve_time": _clean_float(res.solve_time),
        "objective_value": _clean_float(res.objective_value),
        "max_residual": _clean_float(max_res),
        "message": res.message,
    }
    if step is not None:
        summary["step"] = step
    return summary


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def build_provenance(
    *,
    run_id: str,
    project_dir: Union[Path, str],
    pinned_commit: str,
    manifest_sha256: str,
    input_hashes: Mapping[str, Mapping[str, Any]],
    settings: Mapping[str, Any],
    steps: Mapping[str, Mapping[str, Any]],
    created_at: str,
    completed_at: Optional[str] = None,
    applied_patches: Sequence[str] = (),
    source_mode: Optional[str] = None,
    ipopt_info: Optional[Mapping[str, Any]] = None,
    sam_sensitivity: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Assemble the full structured provenance dictionary for a manage run."""
    step_list = list(steps.values())
    total_wall = sum(float(s.get("wall_seconds") or 0.0) for s in step_list)
    total_solves = sum(int(s.get("total_solve_count") or 0) for s in step_list)
    total_year_solves = sum(int(s.get("year_solve_count") or 0) for s in step_list)
    residuals = [
        float(s["max_residual"])
        for s in step_list
        if s.get("max_residual") is not None and math.isfinite(float(s["max_residual"]))
    ]
    overall_max_res = max(residuals) if residuals else None
    all_ok = all(s.get("status") in ("completed", "skipped") for s in step_list) if step_list else False

    project_info: dict[str, Any] = {
        "project_dir": str(Path(project_dir).resolve()),
        "pinned_commit": pinned_commit,
        "manifest_sha256": manifest_sha256,
        "applied_patches": list(applied_patches),
    }
    if source_mode:
        project_info["source_mode"] = str(source_mode)

    payload: dict[str, Any] = {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "run_id": run_id,
        "created_at": created_at,
        "completed_at": completed_at or _utc_now_iso(),
        "opengams_version": __version__,
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "full_version": sys.version,
        },
        "platform": {
            "os": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "platform": platform.platform(),
        },
        "ipopt": dict(ipopt_info) if ipopt_info is not None else detect_ipopt_info(),
        "project": project_info,
        "inputs": dict(input_hashes),
        "settings": dict(settings),
        "steps": dict(steps),
        "totals": {
            "wall_seconds": round(total_wall, 6),
            "total_solve_count": total_solves,
            "year_solve_count": total_year_solves,
            "max_residual": _clean_float(overall_max_res),
            "all_steps_succeeded": all_ok,
        },
    }
    if sam_sensitivity is not None:
        payload["sam_sensitivity"] = dict(sam_sensitivity)
    return _sanitize_json(payload)


def write_provenance(run_dir: Union[Path, str], provenance: Mapping[str, Any]) -> Path:
    """Atomically write ``provenance.json`` inside ``run_dir``."""
    target_dir = Path(run_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / PROVENANCE_FILENAME
    clean = _sanitize_json(provenance)
    fd, tmp_name = tempfile.mkstemp(prefix=".provenance-", suffix=".tmp", dir=str(target_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(clean, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def load_provenance(run_dir: Union[Path, str]) -> dict[str, Any]:
    """Read ``provenance.json`` from ``run_dir``."""
    target = Path(run_dir).resolve() / PROVENANCE_FILENAME
    return json.loads(target.read_text(encoding="utf-8"))
