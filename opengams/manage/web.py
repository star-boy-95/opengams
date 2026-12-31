"""Dedicated, local-only web runner for ``opengams manage`` projects.

This module is deliberately separate from ``opengams.studio`` (which stays
permanently sandboxed with ``allow_exec=False`` and ``allow_file_io=False``).
It exposes a structured, non-programmer runner UI scoped to a single opened
MANAGE-WB project directory, enforcing:

- Loopback-only binding by default (``127.0.0.1`` / ``localhost`` / ``::1``).
- Per-session random CSRF token (``X-OpenGAMS-Manage-Token``) plus strict
  ``Host``, ``Origin`` / ``Referer`` / ``Sec-Fetch-Site``, and
  ``Content-Type`` validation on all mutating endpoints.
- Strict path confinement to ``project_dir`` (no ``..`` or symlink escape).
- Explicit one-time consent pinned to the live ``(pinned_commit, manifest_sha256)``
  before any model execution is permitted.
- Structured parameters only (no GAMS code editor, no arbitrary shell endpoint).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import inspect
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
import webbrowser
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Optional
from urllib.parse import unquote, urlparse

from opengams.errors import OpenGAMSError
from opengams.manage import trust


STATIC_DIR = Path(__file__).parent / "static"
SESSION_TOKEN_HEADER = "X-OpenGAMS-Manage-Token"
SESSION_TOKEN_PLACEHOLDER = "__OPENGAMS_MANAGE_TOKEN__"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_SAM_UPLOAD_BYTES = 28 * 1024 * 1024  # 28 MiB (base64 JSON envelope)
MAX_SAM_FILE_BYTES = 20 * 1024 * 1024  # 20 MiB decoded workbook
_ZIP_MAGIC = b"PK\x03\x04"
MAX_LOG_LINES = 500

_COUNTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,15}$")
_SCENARIO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_ALLOWED_RUN_PAYLOAD_KEYS = frozenset(
    {"country", "to_year", "scenarios", "sam_path", "sam_sensitivity", "shown_sam"}
)
_ALLOWED_DOWNLOAD_FILES = frozenset(
    {
        "results_summary.xlsx",
        "summary.html",
        "summary.md",
        "provenance.json",
        "verification.json",
        "checks.json",
        "state.json",
        "run.log",
    }
)
_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CONTENT_TYPES: dict[str, str] = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".html": "text/html; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
}

_TRUST_FILENAME = ".opengams-trust.json"
_DEFAULT_SCENARIOS = ("none", "numtest")


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower().strip("[]") in LOOPBACK_HOSTS


def _is_ipv6_host(host: str) -> bool:
    norm = host.strip().strip("[]")
    if ":" not in norm:
        return False
    addr_part = norm.split("%", 1)[0]
    try:
        return isinstance(ipaddress.ip_address(addr_part), ipaddress.IPv6Address)
    except ValueError:
        return True


def _normalize_extra_host(raw: str, bound_port: int) -> set[str]:
    cleaned = raw.strip().lower()
    if not cleaned:
        return set()
    if cleaned.startswith("["):
        if "]:" in cleaned:
            return {cleaned}
        if cleaned.endswith("]"):
            return {cleaned, f"{cleaned}:{bound_port}"}
        return {cleaned}
    if cleaned.count(":") > 1:
        bracketed = f"[{cleaned}]"
        return {bracketed, f"{bracketed}:{bound_port}"}
    if ":" in cleaned:
        _, port_part = cleaned.rsplit(":", 1)
        if port_part.isdigit():
            return {cleaned}
    return {cleaned, f"{cleaned}:{bound_port}"}


def _build_allowed_hosts(
    bound_host: str,
    bound_port: int,
    extra_hosts: Optional[Iterable[str]] = None,
) -> set[str]:
    allowed: set[str] = {
        f"127.0.0.1:{bound_port}",
        f"localhost:{bound_port}",
        f"[::1]:{bound_port}",
    }
    if bound_port == 80:
        allowed.update({"127.0.0.1", "localhost", "[::1]"})

    norm = bound_host.strip().lower().strip("[]")
    if norm and norm not in ("0.0.0.0", "::", *LOOPBACK_HOSTS):
        formatted = f"[{norm}]" if ":" in norm else norm
        allowed.add(f"{formatted}:{bound_port}")
        if bound_port == 80:
            allowed.add(formatted)

    if extra_hosts:
        for h in extra_hosts:
            allowed.update(_normalize_extra_host(h, bound_port))
    return allowed


def _to_plain_data(obj: Any) -> Any:
    """Convert dataclasses, objects with ``to_dict()``, Paths, etc. to JSON-safe data."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_plain_data(obj.to_dict())
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_plain_data(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _to_plain_data(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_plain_data(item) for item in obj]
    if hasattr(obj, "__dict__"):
        return {
            str(k): _to_plain_data(v)
            for k, v in vars(obj).items()
            if not str(k).startswith("_")
        }
    return str(obj)


def _resolve_within(root: Path, rel_path: str, *, allow_root: bool = False) -> Path:
    """Resolve ``rel_path`` strictly inside ``root``; raise ValueError on traversal/escape."""
    if not isinstance(rel_path, str):
        raise ValueError("Path must be a string")
    raw = rel_path.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise ValueError("Invalid path characters")
    if raw.startswith("/") or raw.startswith("~"):
        raise ValueError("Absolute paths are not permitted")
    if re.match(r"^[A-Za-z]:", raw):
        raise ValueError("Drive-qualified paths are not permitted")

    posix = PurePosixPath(raw)
    if posix.is_absolute():
        raise ValueError("Absolute paths are not permitted")
    for part in posix.parts:
        if part in ("..", ""):
            raise ValueError("Path traversal ('..') is not permitted")

    root_resolved = root.resolve()
    candidate = root_resolved.joinpath(*posix.parts)

    # Check every existing component for symlinks escaping root before resolving.
    cur = root_resolved
    for part in posix.parts:
        cur = cur / part
        if cur.is_symlink():
            target = cur.resolve()
            if not target.is_relative_to(root_resolved):
                raise ValueError("Symlink escapes project directory")

    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        raise ValueError("Resolved path escapes project directory")
    if not allow_root and resolved == root_resolved:
        raise ValueError("Path must refer to a file or subdirectory inside project")
    return resolved


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Invalid run ID")
    if ".." in run_id or "/" in run_id or "\\" in run_id or "\x00" in run_id:
        raise ValueError("Invalid run ID")
    if not _RUN_ID_RE.match(run_id):
        raise ValueError("Invalid run ID")
    return run_id


def _sanitize_upload_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Filename must be a non-empty string")
    raw = filename.strip()
    if "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        raise ValueError("Filename must not contain directory separators or traversal")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    if not cleaned or cleaned.startswith("."):
        cleaned = f"sam_{cleaned.lstrip('.')}"
    suffix = Path(cleaned).suffix.lower()
    if suffix not in (".xls", ".xlsx"):
        raise ValueError("Uploaded SAM workbook must have an .xls or .xlsx extension")
    return Path(cleaned).stem[:100 - len(suffix)] + suffix


def _compute_manifest_sha256_fallback(model_dir: Path) -> str:
    """The digest of ``opengams.manage.trust``; of nothing if there is no model yet."""
    return trust.compute_manifest_sha256(model_dir) if model_dir.is_dir() else hashlib.sha256(b"").hexdigest()


def _load_project_fallback(project_dir: Path) -> dict[str, Any]:
    """Read basic project metadata from ``project.json`` when setup module is absent."""
    model_dir = project_dir / "model"
    manifest_root = model_dir if model_dir.is_dir() else project_dir
    info: dict[str, Any] = {
        "project_dir": str(project_dir),
        "upstream_repo": "worldbank/MANAGE-WB",
        "repo": "worldbank/MANAGE-WB",
        "pinned_commit": "4de012a",
        "manifest_sha256": _compute_manifest_sha256_fallback(manifest_root),
        "country": "GHA",
        "countries": ["GHA"],
        "start_year": 2015,
        "end_year": 2050,
        "scenarios": list(_DEFAULT_SCENARIOS),
        "available_scenarios": list(_DEFAULT_SCENARIOS),
        "model_dir": str(model_dir),
        "runs_dir": str(project_dir / "runs"),
        "inputs_dir": str(project_dir / "inputs"),
    }
    project_json = project_dir / "project.json"
    if project_json.is_file():
        try:
            loaded = json.loads(project_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key in (
                    "upstream_repo",
                    "repo",
                    "pinned_commit",
                    "commit",
                    "manifest_sha256",
                    "country",
                    "countries",
                    "start_year",
                    "end_year",
                    "to_year",
                    "scenarios",
                    "available_scenarios",
                ):
                    if key in loaded and loaded[key] is not None:
                        target_key = (
                            "pinned_commit"
                            if key == "commit"
                            else ("end_year" if key == "to_year" else key)
                        )
                        info[target_key] = loaded[key]
        except (OSError, ValueError):
            pass
    return info


def _trust_record_path(project_dir: Path) -> Path:
    return project_dir / _TRUST_FILENAME


def _check_trust_fallback(
    project_dir: Path, pinned_commit: str, manifest_sha256: str
) -> dict[str, Any]:
    path = _trust_record_path(project_dir)
    if not path.is_file():
        return {
            "trusted": False,
            "reason": "Consent has not yet been granted for this pinned model.",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "trusted": False,
            "reason": "Trust record could not be read; consent must be re-granted.",
        }
    if not isinstance(data, dict):
        return {"trusted": False, "reason": "Invalid trust record."}

    stored_commit = str(data.get("pinned_commit") or data.get("commit") or "")
    stored_hash = str(data.get("manifest_sha256") or "")
    if (
        stored_commit
        and stored_hash
        and secrets.compare_digest(stored_commit, str(pinned_commit))
        and secrets.compare_digest(stored_hash, str(manifest_sha256))
    ):
        return {
            "trusted": True,
            "granted_at": data.get("granted_at"),
            "pinned_commit": stored_commit,
            "manifest_sha256": stored_hash,
        }
    # Auto-revoke stale consent record when commit or manifest hash no longer matches.
    try:
        path.unlink()
    except OSError:
        pass
    return {
        "trusted": False,
        "revoked": True,
        "reason": "Model files or pinned commit changed since previous consent; consent was revoked and re-confirmation is required.",
        "previous_manifest_sha256": stored_hash or None,
    }


def _grant_trust_fallback(
    project_dir: Path, pinned_commit: str, manifest_sha256: str
) -> dict[str, Any]:
    record = {
        "pinned_commit": str(pinned_commit),
        "manifest_sha256": str(manifest_sha256),
        "granted_at": datetime.now(timezone.utc).isoformat(),
        "granted_via": "manage-web-ui",
    }
    path = _trust_record_path(project_dir)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return {"trusted": True, **record}


def _revoke_trust_fallback(project_dir: Path) -> None:
    path = _trust_record_path(project_dir)
    if path.is_file():
        path.unlink()


def _call_with_accepted_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``fn`` passing only keyword arguments accepted by its signature (unless **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _normalize_preflight(raw: Any) -> dict[str, Any]:
    """Normalize DoctorReport or dict into a consistent preflight JSON structure."""
    data = _to_plain_data(raw)
    if not isinstance(data, dict):
        return {
            "ok": False,
            "ready": False,
            "checks": [
                {
                    "name": "preflight",
                    "status": "fail",
                    "summary": "Preflight returned unexpected data",
                    "detail": str(raw),
                    "fix": "Run `opengams doctor --manage` from your terminal for details.",
                }
            ],
            "elapsed_seconds": 0.0,
        }
    checks_raw = data.get("checks") or []
    checks: list[dict[str, Any]] = []
    for item in checks_raw:
        c = _to_plain_data(item)
        if isinstance(c, dict):
            checks.append(
                {
                    "name": str(c.get("name", "check")),
                    "status": str(c.get("status", "ok")).lower(),
                    "summary": str(c.get("summary", "")),
                    "detail": str(c.get("detail", "")),
                    "fix": str(c.get("fix", "")),
                }
            )
    has_fail = any(c["status"] == "fail" for c in checks)
    ready = bool(
        data.get("ready_for_manage", data.get("ready", data.get("ok", not has_fail)))
    ) and not has_fail
    ok = bool(data.get("ok", ready)) and not has_fail
    return {
        "ok": ok,
        "ready": ready,
        "ready_for_manage": ready,
        "checks": checks,
        "platform_info": data.get("platform_info") or {},
        "elapsed_seconds": float(data.get("elapsed_seconds") or 0.0),
    }


def _normalize_project_info(project_dir: Path, raw: Any, live_hash: str) -> dict[str, Any]:
    data = _to_plain_data(raw)
    if not isinstance(data, dict):
        data = {}

    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    pinned_commit = str(
        data.get("pinned_commit")
        or data.get("commit")
        or settings.get("pinned_commit")
        or "unknown"
    )
    recorded_hash = str(
        data.get("manifest_sha256")
        or settings.get("manifest_sha256")
        or ""
    )
    country = str(data.get("country") or settings.get("country") or "GHA")
    raw_countries = (
        data.get("countries")
        or data.get("available_countries")
        or settings.get("countries")
        or [country]
    )
    countries = [str(c) for c in raw_countries if isinstance(c, str) and c.strip()]
    if country not in countries:
        countries.insert(0, country)

    raw_scenarios = (
        data.get("scenarios")
        or settings.get("scenarios")
        or list(_DEFAULT_SCENARIOS)
    )
    scenarios = [str(s) for s in raw_scenarios if isinstance(s, str) and s.strip()]
    if not scenarios:
        scenarios = list(_DEFAULT_SCENARIOS)

    raw_avail_scenarios = (
        data.get("available_scenarios")
        or settings.get("available_scenarios")
        or scenarios
    )
    avail_scenarios = [
        str(s) for s in raw_avail_scenarios if isinstance(s, str) and s.strip()
    ]
    for sc in scenarios:
        if sc not in avail_scenarios:
            avail_scenarios.append(sc)

    start_year = int(data.get("start_year") or settings.get("start_year") or 2019)
    end_year = int(
        data.get("end_year")
        or data.get("to_year")
        or settings.get("end_year")
        or settings.get("to_year")
        or 2050
    )

    return {
        "project_dir": str(project_dir),
        "project_name": project_dir.name,
        "model_dir": str(data.get("model_dir") or (project_dir / "model")),
        "repo": str(data.get("upstream_repo") or data.get("repo") or "worldbank/MANAGE-WB"),
        "pinned_commit": pinned_commit,
        "manifest_sha256": live_hash or recorded_hash,
        "recorded_manifest_sha256": recorded_hash or live_hash,
        "manifest_changed": bool(recorded_hash and live_hash and recorded_hash != live_hash),
        "country": country,
        "countries": countries,
        "start_year": start_year,
        "end_year": end_year,
        "scenarios": scenarios,
        "available_scenarios": avail_scenarios,
        "sam_file": data.get("sam_file") or settings.get("sam_file"),
    }


def _normalize_sam_report(raw: Any, sam_rel_path: Optional[str] = None) -> dict[str, Any]:
    data = _to_plain_data(raw)
    if not isinstance(data, dict):
        return {
            "valid": False,
            "summary": "SAM validator returned an unexpected response.",
            "issues": [{"severity": "error", "message": str(raw)}],
            "warnings": [],
            "sam_path": sam_rel_path,
        }

    issues_raw = data.get("issues") or data.get("errors") or []
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for item in issues_raw:
        if isinstance(item, dict):
            sev = str(item.get("severity") or item.get("level") or "error").lower()
            loc_parts = [
                str(p)
                for p in (
                    item.get("location") or item.get("cell") or "",
                    f"account {item['account']}" if item.get("account") else "",
                )
                if p
            ]
            entry = {
                "severity": sev,
                "code": str(item.get("code") or ""),
                "sheet": str(item.get("sheet") or ""),
                "location": ", ".join(loc_parts),
                "account": str(item.get("account") or ""),
                "message": str(item.get("message") or item.get("detail") or ""),
                "suggestion": str(item.get("suggestion") or item.get("fix") or ""),
            }
            if sev in ("warn", "warning"):
                warnings.append(entry)
            else:
                issues.append(entry)
        else:
            issues.append(
                {
                    "severity": "error",
                    "code": "",
                    "sheet": "",
                    "location": "",
                    "account": "",
                    "message": str(item),
                    "suggestion": "",
                }
            )

    for item in data.get("warnings") or []:
        if isinstance(item, dict):
            warnings.append(
                {
                    "severity": "warning",
                    "code": str(item.get("code") or ""),
                    "sheet": str(item.get("sheet") or ""),
                    "location": str(
                        item.get("location")
                        or item.get("cell")
                        or item.get("account")
                        or ""
                    ),
                    "account": str(item.get("account") or ""),
                    "message": str(item.get("message") or item.get("detail") or ""),
                    "suggestion": str(item.get("suggestion") or item.get("fix") or ""),
                }
            )
        else:
            warnings.append(
                {
                    "severity": "warning",
                    "code": "",
                    "sheet": "",
                    "location": "",
                    "account": "",
                    "message": str(item),
                    "suggestion": "",
                }
            )

    has_error = any(i["severity"] in ("error", "fail") for i in issues)
    valid = bool(data.get("valid", data.get("ok", not has_error))) and not has_error
    summary = str(
        data.get("summary")
        or (
            "SAM workbook passed all validation checks."
            if valid
            else f"Found {len(issues)} issue(s) in the SAM workbook."
        )
    )
    return {
        "valid": valid,
        "ok": valid,
        "summary": summary,
        "country_code": data.get("country_code") or data.get("country"),
        "account_count": data.get("account_count") or data.get("num_accounts"),
        "max_imbalance": data.get("max_imbalance"),
        "issues": issues,
        "warnings": warnings,
        "sam_path": sam_rel_path,
    }


def _extract_badge_and_caveats(
    verification: Optional[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract normalized overall status badge, checks list, and Do Not Use / caveats list."""
    if not isinstance(verification, dict):
        return "UNKNOWN", [], []

    checks_raw = verification.get("checks") or []
    checks: list[dict[str, Any]] = []
    for item in checks_raw:
        c = _to_plain_data(item)
        if isinstance(c, dict):
            checks.append(
                {
                    "name": str(c.get("title") or c.get("name") or c.get("id") or "check"),
                    "status": str(c.get("status") or ("pass" if c.get("passed") else "fail")).upper(),
                    "summary": str(c.get("summary") or c.get("message") or ""),
                    "detail": str(c.get("detail") or c.get("details") or ""),
                }
            )

    caveats_raw = (
        verification.get("caveats")
        or verification.get("do_not_use")
        or verification.get("warnings")
        or []
    )
    caveats: list[dict[str, Any]] = []
    for item in caveats_raw:
        if isinstance(item, dict):
            sev_raw = str(item.get("severity") or "warning").lower()
            sev = "DO NOT USE" if sev_raw == "do_not_use" else sev_raw.upper()
            caveats.append(
                {
                    "severity": sev,
                    "scope": str(
                        item.get("title")
                        or item.get("scope")
                        or item.get("submodel")
                        or item.get("sector")
                        or "Notice"
                    ),
                    "message": str(
                        item.get("message")
                        or item.get("reason")
                        or item.get("detail")
                        or ""
                    ),
                }
            )
        elif isinstance(item, str) and item.strip():
            caveats.append(
                {"severity": "DO NOT USE", "scope": "Caveat", "message": item.strip()}
            )

    overall = str(
        verification.get("overall_status")
        or verification.get("badge")
        or verification.get("status")
        or ""
    ).upper()
    if overall in ("OK", "PASSED"):
        overall = "PASS"
    elif overall in ("WARNING", "PARTIAL"):
        overall = "WARN"
    elif overall in ("FAILED", "ERROR"):
        overall = "FAIL"

    if not overall:
        if any(c["status"] in ("FAIL", "ERROR") for c in checks):
            overall = "FAIL"
        elif any(c["severity"] != "INFO" for c in caveats) or any(c["status"] in ("WARN", "WARNING") for c in checks):
            overall = "WARN"
        elif checks:
            overall = "PASS"
        elif verification.get("ok") is True or verification.get("passed") is True:
            overall = "PASS"
        elif verification.get("ok") is False or verification.get("passed") is False:
            overall = "FAIL"
        else:
            overall = "UNKNOWN"

    return overall, checks, caveats


class ManageWebApp:
    """Stateful controller behind the ``opengams manage`` local runner UI.

    All underlying ``opengams manage`` and ``opengams doctor`` callables are
    injectable so unit tests can exercise every HTTP route, security guard,
    live progress stream, and report download cleanly with zero external deps.
    """

    def __init__(
        self,
        project_dir: str | Path,
        *,
        preflight_fn: Optional[Callable[..., Any]] = None,
        load_project_fn: Optional[Callable[[Path], Any]] = None,
        run_project_fn: Optional[Callable[..., Any]] = None,
        validate_sam_fn: Optional[Callable[..., Any]] = None,
        generate_reports_fn: Optional[Callable[..., Any]] = None,
        check_trust_fn: Optional[Callable[..., Any]] = None,
        grant_trust_fn: Optional[Callable[..., Any]] = None,
        revoke_trust_fn: Optional[Callable[..., Any]] = None,
        compute_manifest_fn: Optional[Callable[[Path], str]] = None,
    ) -> None:
        resolved = Path(project_dir).resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise OpenGAMSError(
                f"Project directory does not exist or is not a directory: {resolved}"
            )
        self.project_dir: Path = resolved
        self.runs_dir: Path = self.project_dir / "runs"
        self.inputs_dir: Path = self.project_dir / "inputs"

        self._preflight_fn = preflight_fn
        self._load_project_fn = load_project_fn
        self._run_project_fn = run_project_fn
        self._validate_sam_fn = validate_sam_fn
        self._generate_reports_fn = generate_reports_fn
        self._check_trust_fn = check_trust_fn
        self._grant_trust_fn = grant_trust_fn
        self._revoke_trust_fn = revoke_trust_fn
        self._compute_manifest_fn = compute_manifest_fn

        self._lock = threading.RLock()
        self._active_run_id: Optional[str] = None
        self._runs: dict[str, dict[str, Any]] = {}
        self._worker_threads: dict[str, threading.Thread] = {}

    # ------------------------------------------------------------------
    # Lazy adapters to sibling opengams modules
    # ------------------------------------------------------------------

    def _model_dir(self) -> Path:
        cand = self.project_dir / "model"
        return cand if cand.is_dir() else self.project_dir

    def _compute_live_manifest(self) -> str:
        model_dir = self._model_dir()
        if self._compute_manifest_fn is not None:
            return str(self._compute_manifest_fn(model_dir))
        from opengams.manage.setup import compute_manifest_sha256

        return compute_manifest_sha256(model_dir)

    def get_preflight(self) -> dict[str, Any]:
        fn = self._preflight_fn
        if fn is None:
            try:
                from opengams.doctor import preflight_check

                fn = preflight_check
            except ImportError:
                return {
                    "ok": False,
                    "ready": False,
                    "ready_for_manage": False,
                    "checks": [
                        {
                            "name": "doctor",
                            "status": "fail",
                            "summary": "opengams.doctor preflight module is not available",
                            "detail": "Could not import opengams.doctor.preflight_check.",
                            "fix": "Install or update OpenGAMS with manage extras: pip install \"opengams[manage]\"",
                        }
                    ],
                    "platform_info": {},
                    "elapsed_seconds": 0.0,
                }
        try:
            report = _call_with_accepted_kwargs(
                fn,
                require_ipopt=True,
                require_excel=True,
                target_dir=self.project_dir,
            )
            return _normalize_preflight(report)
        except Exception as exc:
            attached = getattr(exc, "report", None)
            if attached is not None:
                norm = _normalize_preflight(attached)
                norm["ok"] = False
                norm["ready"] = False
                norm["ready_for_manage"] = False
                return norm
            return {
                "ok": False,
                "ready": False,
                "ready_for_manage": False,
                "checks": [
                    {
                        "name": "preflight",
                        "status": "fail",
                        "summary": str(exc) or "Preflight check failed",
                        "detail": "",
                        "fix": "Run `opengams doctor --manage` to inspect missing prerequisites.",
                    }
                ],
                "platform_info": {},
                "elapsed_seconds": 0.0,
            }

    def get_project_info(self) -> dict[str, Any]:
        fn = self._load_project_fn
        raw: Any
        if fn is not None:
            raw = fn(self.project_dir)
        else:
            try:
                from opengams.manage.setup import load_project

                raw = load_project(self.project_dir)
            except ImportError:
                raw = _load_project_fallback(self.project_dir)
        live_hash = self._compute_live_manifest()
        return _normalize_project_info(self.project_dir, raw, live_hash)

    def get_trust_status(self, project_info: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        proj = project_info or self.get_project_info()
        pinned_commit = str(proj["pinned_commit"])
        manifest_sha256 = str(proj["manifest_sha256"])
        model_dir = self._model_dir()

        raw: Any = None
        if self._check_trust_fn is not None:
            raw = _call_with_accepted_kwargs(
                self._check_trust_fn,
                self.project_dir,
                pinned_commit=pinned_commit,
                manifest_sha256=manifest_sha256,
                model_dir=model_dir,
                auto_revoke=True,
            )
        else:
            try:
                from opengams.manage import trust as trust_mod

                checker = (
                    getattr(trust_mod, "check_trust", None)
                    or getattr(trust_mod, "is_trusted", None)
                )
                if callable(checker):
                    raw = _call_with_accepted_kwargs(
                        checker,
                        self.project_dir,
                        pinned_commit=pinned_commit,
                        manifest_sha256=manifest_sha256,
                        model_dir=model_dir,
                        auto_revoke=True,
                    )
            except ImportError:
                raw = None

        if raw is None:
            result = _check_trust_fallback(self.project_dir, pinned_commit, manifest_sha256)
        elif isinstance(raw, bool):
            result = {
                "trusted": raw,
                "reason": "" if raw else "Explicit consent required for this pinned model hash.",
            }
        else:
            data = _to_plain_data(raw)
            if isinstance(data, dict):
                trusted = bool(data.get("trusted", False))
                result = {
                    "trusted": trusted,
                    "reason": str(
                        data.get("reason")
                        or ("" if trusted else "Explicit consent required for this pinned model hash.")
                    ),
                    "granted_at": data.get("granted_at") or data.get("trusted_at"),
                    "revoked": bool(data.get("revoked", False)),
                    "exec_directives": list(data.get("exec_directives") or []),
                }
            else:
                result = {"trusted": bool(raw), "reason": ""}

        result["pinned_commit"] = pinned_commit
        result["manifest_sha256"] = manifest_sha256
        result["repo"] = proj["repo"]
        result.setdefault("exec_directives", [])
        return result

    def grant_trust(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if payload.get("confirmed") is not True:
            return 400, {
                "ok": False,
                "error": "Explicit confirmation ('confirmed': true) is required to grant trust.",
            }
        req_commit = payload.get("pinned_commit")
        req_hash = payload.get("manifest_sha256")
        if not isinstance(req_commit, str) or not req_commit.strip():
            return 400, {"ok": False, "error": "'pinned_commit' must be a non-empty string"}
        if not isinstance(req_hash, str) or not req_hash.strip():
            return 400, {"ok": False, "error": "'manifest_sha256' must be a non-empty string"}

        proj = self.get_project_info()
        live_commit = str(proj["pinned_commit"])
        live_hash = str(proj["manifest_sha256"])

        if not (
            secrets.compare_digest(req_commit.strip(), live_commit)
            and secrets.compare_digest(req_hash.strip(), live_hash)
        ):
            return 409, {
                "ok": False,
                "code": "MANIFEST_MISMATCH",
                "error": (
                    "The pinned model commit or SHA-256 manifest hash changed before consent "
                    "was recorded. Please review the updated hash and try again."
                ),
                "expected": {
                    "pinned_commit": live_commit,
                    "manifest_sha256": live_hash,
                },
            }

        if self._grant_trust_fn is not None:
            _call_with_accepted_kwargs(
                self._grant_trust_fn,
                self.project_dir,
                pinned_commit=live_commit,
                manifest_sha256=live_hash,
            )
        else:
            granted = False
            try:
                from opengams.manage import trust as trust_mod

                granter = (
                    getattr(trust_mod, "record_trust", None)
                    or getattr(trust_mod, "grant_trust", None)
                    or getattr(trust_mod, "save_trust", None)
                )
                if callable(granter):
                    _call_with_accepted_kwargs(
                        granter,
                        self.project_dir,
                        pinned_commit=live_commit,
                        manifest_sha256=live_hash,
                        method="web_ui",
                        summary="Confirmed via local OpenGAMS MANAGE web runner consent modal",
                    )
                    granted = True
            except ImportError:
                pass
            if not granted:
                _grant_trust_fallback(self.project_dir, live_commit, live_hash)

        trust_state = self.get_trust_status(proj)
        return 200, {"ok": True, "trust": trust_state}

    def revoke_trust(self) -> tuple[int, dict[str, Any]]:
        if self._revoke_trust_fn is not None:
            self._revoke_trust_fn(self.project_dir)
        else:
            revoked = False
            try:
                from opengams.manage import trust as trust_mod

                revoker = getattr(trust_mod, "revoke_trust", None)
                if callable(revoker):
                    revoker(self.project_dir)
                    revoked = True
            except ImportError:
                pass
            if not revoked:
                _revoke_trust_fallback(self.project_dir)
        return 200, {"ok": True, "trust": self.get_trust_status()}

    # ------------------------------------------------------------------
    # Custom SAM validation & scoped upload
    # ------------------------------------------------------------------

    def validate_sam(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        sam_rel_path: Optional[str] = None
        target_path: Optional[Path] = None

        has_upload = "content_base64" in payload and payload["content_base64"] is not None
        has_path = "sam_path" in payload and payload["sam_path"] is not None

        if has_upload and has_path:
            return 400, {
                "ok": False,
                "error": "Provide either 'sam_path' or 'content_base64', not both.",
            }
        if not has_upload and not has_path:
            return 400, {
                "ok": False,
                "error": "Provide 'sam_path' (relative to project) or 'filename' + 'content_base64'.",
            }

        if has_upload:
            raw_filename = payload.get("filename", "custom_sam.xlsx")
            try:
                safe_name = _sanitize_upload_filename(raw_filename)
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}

            b64 = payload.get("content_base64")
            if not isinstance(b64, str) or not b64.strip():
                return 400, {"ok": False, "error": "'content_base64' must be a non-empty base64 string"}
            try:
                decoded = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError):
                return 400, {"ok": False, "error": "Invalid base64 payload for SAM workbook"}
            if not decoded:
                return 400, {"ok": False, "error": "Uploaded SAM workbook is empty"}
            if len(decoded) > MAX_SAM_FILE_BYTES:
                return 413, {
                    "ok": False,
                    "error": f"Uploaded SAM workbook exceeds {MAX_SAM_FILE_BYTES} bytes",
                }
            if safe_name.endswith(".xls"):
                if not decoded.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
                    return 400, {"ok": False, "error": "Expected an Excel 97–2003 .xls file. Save as .xlsx and try again."}
            elif not decoded.startswith(_ZIP_MAGIC):
                return 400, {
                    "ok": False,
                    "error": "Uploaded file is not a valid .xlsx workbook (missing OOXML/ZIP header)",
                }

            uploads_dir = self.inputs_dir / "uploads"
            uploads_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            unique = secrets.token_hex(3)
            stored_name = f"{stamp}-{unique}-{safe_name}"
            rel = f"inputs/uploads/{stored_name}"
            try:
                target_path = _resolve_within(self.project_dir, rel)
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
            target_path.write_bytes(decoded)
            sam_rel_path = rel
        else:
            raw_path = payload.get("sam_path")
            try:
                target_path = _resolve_within(self.project_dir, str(raw_path))
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
            if target_path.suffix.lower() not in (".xls", ".xlsx", ".gdx"):
                return 400, {
                    "ok": False,
                    "error": "SAM file must be an .xls, .xlsx or .gdx file inside the project directory",
                }
            if not target_path.is_file():
                return 404, {"ok": False, "error": f"SAM file not found inside project: {raw_path}"}
            sam_rel_path = target_path.relative_to(self.project_dir).as_posix()

        validator = self._validate_sam_fn
        if validator is None:
            try:
                from opengams.manage.runner import check_sam_for_model

                validator = partial(check_sam_for_model, project=self.project_dir)
            except ImportError:
                return 501, {
                    "ok": False,
                    "error": "SAM validator module (opengams.manage.custom_sam) is not installed.",
                }

        report = None
        try:
            raw_report = validator(target_path)
            report = _normalize_sam_report(raw_report, sam_rel_path=sam_rel_path)
            return 200, {"ok": True, "validation": report}
        except OpenGAMSError as exc:
            return 400, {"ok": False, "error": str(exc)}
        except Exception as exc:
            return 500, {"ok": False, "error": f"SAM validation failed: {exc}"}
        finally:
            if has_upload and not (report and report["valid"]):  # nothing can use it
                target_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Run validation, execution, live status & past runs
    # ------------------------------------------------------------------

    def _validate_run_payload(
        self, payload: dict[str, Any]
    ) -> tuple[Optional[tuple[int, dict[str, Any]]], dict[str, Any]]:
        unknown = set(payload.keys()) - _ALLOWED_RUN_PAYLOAD_KEYS
        if unknown:
            return (
                400,
                {
                    "ok": False,
                    "error": f"Unsupported parameter(s): {', '.join(sorted(unknown))}",
                },
            ), {}

        project = self.get_project_info()
        country = payload.get("country", project["country"])
        if not isinstance(country, str) or not _COUNTRY_RE.match(country.strip()):
            return (
                400,
                {
                    "ok": False,
                    "error": "Country code must be 2–16 letters/digits/hyphens/underscores.",
                },
            ), {}
        country = country.strip()

        to_year = payload.get("to_year", project["end_year"])
        if isinstance(to_year, bool) or not isinstance(to_year, int):
            return (400, {"ok": False, "error": "'to_year' must be an integer year"}), {}
        if to_year < 2000 or to_year > 2150:
            return (400, {"ok": False, "error": "'to_year' must be between 2000 and 2150"}), {}

        raw_scenarios = payload.get("scenarios", project["scenarios"])
        if not isinstance(raw_scenarios, list) or not raw_scenarios:
            return (
                400,
                {"ok": False, "error": "'scenarios' must be a non-empty list of scenario names"},
            ), {}
        if len(raw_scenarios) > 20:
            return (400, {"ok": False, "error": "At most 20 scenarios may be selected per run"}), {}
        scenarios: list[str] = []
        for sc in raw_scenarios:
            if not isinstance(sc, str) or not _SCENARIO_RE.match(sc.strip()):
                return (
                    400,
                    {"ok": False, "error": f"Invalid scenario name: {sc!r}"},
                ), {}
            cleaned_sc = sc.strip()
            if cleaned_sc not in scenarios:
                scenarios.append(cleaned_sc)

        sam_path_val = payload.get("sam_path")
        resolved_sam: Optional[Path] = None
        rel_sam: Optional[str] = None
        if sam_path_val is not None and sam_path_val != "":
            if not isinstance(sam_path_val, str):
                return (400, {"ok": False, "error": "'sam_path' must be a string"}), {}
            try:
                resolved_sam = _resolve_within(self.project_dir, sam_path_val)
            except ValueError as exc:
                return (400, {"ok": False, "error": str(exc)}), {}
            if resolved_sam.suffix.lower() not in (".xls", ".xlsx", ".gdx"):
                return (
                    400,
                    {"ok": False, "error": "'sam_path' must refer to an .xls, .xlsx or .gdx file"},
                ), {}
            if not resolved_sam.is_file():
                return (
                    404,
                    {"ok": False, "error": f"Custom SAM file not found: {sam_path_val}"},
                ), {}
            rel_sam = resolved_sam.relative_to(self.project_dir).as_posix()

        sam_sensitivity = payload.get("sam_sensitivity", False)
        if not isinstance(sam_sensitivity, bool):
            return (400, {"ok": False, "error": "'sam_sensitivity' must be a boolean"}), {}

        return None, {
            "country": country,
            "to_year": to_year,
            "scenarios": tuple(scenarios),
            "sam_path": resolved_sam,
            "sam_rel_path": rel_sam,
            "sam_sensitivity": sam_sensitivity,
        }

    def check_run(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """What a run with these choices would use, or why it cannot start. Runs and writes nothing."""
        err_resp, params = self._validate_run_payload(payload)
        return err_resp or self._check_choices(params)

    def _check_choices(self, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """The answer for the page; ``params["checked"]`` is what the run then uses."""
        sam, params["checked"] = params["sam_rel_path"] or "the data that come with the model (no SAM of your own)", None
        country, sam_id = params["country"], str(params["sam_rel_path"])
        if self._run_project_fn is None:
            from opengams.manage.runner import check_run_inputs

            try:
                checked = params["checked"] = check_run_inputs(
                    self.project_dir, country=country, to_year=params["to_year"], scenarios=params["scenarios"],
                    sam_path=params["sam_path"], sam_sensitivity=params["sam_sensitivity"],
                )
            except OpenGAMSError as exc:
                return 400, {"ok": False, "error": str(exc)}
            country = params["country"] = checked.country
            params["scenarios"] = checked.scenarios
            sam, sam_id = checked.sam_text, f"{checked.sam} {checked.sam_sha256}"
        return 200, {"ok": True, "country": country, "sam": sam, "sam_id": sam_id}

    def start_run(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        err_resp, params = self._validate_run_payload(payload)
        if err_resp is not None:
            return err_resp

        # 1. Preflight check MUST pass before execution starts.
        preflight = self.get_preflight()
        if not preflight.get("ready"):
            return 412, {
                "ok": False,
                "code": "PREFLIGHT_FAILED",
                "error": "System readiness checks failed. Fix the items in the top readiness bar before running.",
                "preflight": preflight,
            }

        # 2. Live pinned-hash consent check MUST pass before execution starts.
        proj = self.get_project_info()
        trust = self.get_trust_status(proj)
        if not trust.get("trusted"):
            return 403, {
                "ok": False,
                "code": "CONSENT_REQUIRED",
                "error": (
                    "Execution consent is required for the current pinned model commit "
                    "and SHA-256 manifest hash before running."
                ),
                "trust": trust,
            }

        runner_fn = self._run_project_fn
        if runner_fn is None:
            try:
                from opengams.manage.runner import run_project

                runner_fn = run_project
            except ImportError:
                return 501, {
                    "ok": False,
                    "error": "MANAGE runner module (opengams.manage.runner) is not installed.",
                }
        status, checked = self._check_choices(params)
        if not checked["ok"]:
            return status, checked
        sam_text = checked["sam"]
        if payload.get("shown_sam") not in (None, checked["sam_id"]):
            return 409, {
                "ok": False,
                "error": f"The data for this run have changed since the page showed them. The run would now use {sam_text}. Click Run again to use them.",
            }

        with self._lock:
            if self._active_run_id is not None:
                active = self._runs.get(self._active_run_id)
                if active and active.get("status") in ("queued", "running"):
                    return 409, {
                        "ok": False,
                        "code": "RUN_IN_PROGRESS",
                        "error": f"Run {self._active_run_id} is already in progress.",
                        "active_run_id": self._active_run_id,
                    }

            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            run_id = f"{stamp}-{params['country']}-{secrets.token_hex(3)}"
            total_steps = 2 + len(params["scenarios"])
            now_iso = datetime.now(timezone.utc).isoformat()
            state: dict[str, Any] = {
                "run_id": run_id,
                "disk_run_id": None,
                "run_dir": None,
                "status": "running",
                "country": params["country"],
                "start_year": int(proj["start_year"]),
                "to_year": params["to_year"],
                "scenarios": list(params["scenarios"]),
                "sam_path": params["sam_rel_path"],
                "sam": sam_text,
                "sam_sensitivity": params["sam_sensitivity"],
                "pinned_commit": proj["pinned_commit"],
                "manifest_sha256": proj["manifest_sha256"],
                "started_at": now_iso,
                "finished_at": None,
                "started_monotonic": time.monotonic(),
                "elapsed_seconds": 0.0,
                "step": "initializing",
                "step_index": 0,
                "total_steps": total_steps,
                "year": None,
                "progress_pct": 0.0,
                "log_tail": [f"[{now_iso}] Starting run {run_id} ({params['country']}, to {params['to_year']})"],
                "error": None,
                "badge": "RUNNING",
                "checks": [],
                "caveats": [],
                "artifacts": {},
                "provenance": {},
            }
            self._runs[run_id] = state
            self._active_run_id = run_id

            thread = threading.Thread(
                target=self._execute_run_worker,
                args=(
                    run_id,
                    runner_fn,
                    params,
                    str(proj["pinned_commit"]),
                    str(proj["manifest_sha256"]),
                ),
                name=f"manage-run-{run_id}",
                daemon=True,
            )
            self._worker_threads[run_id] = thread
            thread.start()

        return 202, {
            "ok": True,
            "run_id": run_id,
            "status_url": f"/api/runs/{run_id}/status",
            "summary_url": f"/api/runs/{run_id}/summary",
            "run": self._public_run_status(state),
        }

    def has_active_run(self) -> bool:
        with self._lock:
            return self._active_run_id is not None

    def _append_log(self, state: dict[str, Any], message: str) -> None:
        cleaned = str(message).replace("\r", " ").strip()
        if not cleaned:
            return
        log = state["log_tail"]
        log.append(cleaned)
        if len(log) > MAX_LOG_LINES:
            del log[: len(log) - MAX_LOG_LINES]

    def _handle_progress_event(self, run_id: str, event: Any) -> None:
        ev = _to_plain_data(event)
        with self._lock:
            state = self._runs.get(run_id)
            if state is None:
                return
            state["elapsed_seconds"] = round(
                time.monotonic() - state["started_monotonic"], 2
            )
            if isinstance(ev, str):
                self._append_log(state, ev)
                return
            if not isinstance(ev, dict):
                self._append_log(state, str(event))
                return

            if ev.get("step"):
                state["step"] = str(ev["step"])
            if ev.get("step_index") is not None:
                try:
                    state["step_index"] = int(ev["step_index"])
                except (TypeError, ValueError):
                    pass
            if ev.get("total_steps") is not None:
                try:
                    state["total_steps"] = max(1, int(ev["total_steps"]))
                except (TypeError, ValueError):
                    pass
            if ev.get("year") is not None:
                try:
                    state["year"] = int(ev["year"])
                except (TypeError, ValueError):
                    pass
            pct_raw = ev.get("pct")
            if pct_raw is None:
                pct_raw = ev.get("progress_pct")
            if pct_raw is None:
                pct_raw = ev.get("percent")
            if pct_raw is not None:
                try:
                    pct = float(pct_raw)
                    state["progress_pct"] = max(0.0, min(100.0, round(pct, 1)))
                except (TypeError, ValueError):
                    pass
            else:
                total = max(1, int(state.get("total_steps") or 1))
                idx = max(0, int(state.get("step_index") or 0))
                year_frac = 0.0
                if state.get("year") is not None:
                    span = max(1, int(state["to_year"]) - int(state["start_year"]))
                    year_frac = max(
                        0.0,
                        min(1.0, (int(state["year"]) - int(state["start_year"])) / span),
                    )
                est = ((max(0, idx - 1) + year_frac) / total) * 100.0
                state["progress_pct"] = max(state["progress_pct"], min(99.0, round(est, 1)))

            folder = ev.get("run_dir")
            if not folder and _RUN_ID_RE.match(str(ev.get("run_id") or "")):
                folder = self.runs_dir / str(ev["run_id"])
            if folder and Path(str(folder)).is_dir():
                rdir = Path(str(folder)).resolve()
                if rdir.is_relative_to(self.project_dir):
                    state["run_dir"] = str(rdir)
                    state["disk_run_id"] = rdir.name

            msg = ev.get("message") or ev.get("detail")
            if msg:
                prefix = f"[{state['step']}"
                if state.get("year") is not None:
                    prefix += f" {state['year']}"
                prefix += "] "
                self._append_log(state, prefix + str(msg))

    def _execute_run_worker(
        self,
        run_id: str,
        runner_fn: Callable[..., Any],
        params: dict[str, Any],
        approved_commit: str,
        approved_manifest_sha256: str,
    ) -> None:
        def _progress(event: Any) -> None:
            self._handle_progress_event(run_id, event)

        def _deny_untrusted_reprompt(*_a: Any, **_kw: Any) -> bool:
            # Explicit consent was already persisted via /api/trust/grant for
            # (approved_commit, approved_manifest_sha256). runner.py only invokes
            # trust_callback when check_trust fails (e.g., TOCTOU file tampering or
            # revocation), so this callback must NEVER auto-approve execution.
            return False

        try:
            # Re-verify pinned commit, live manifest hash, and trust right before
            # invoking runner_fn to close TOCTOU races between start_run and start.
            # The run does not read manage.toml again, so this does not either.
            live_proj = (
                {"repo": "", "pinned_commit": params["checked"].project.pinned_commit, "manifest_sha256": self._compute_live_manifest()}
                if params["checked"] else self.get_project_info()
            )
            live_commit = str(live_proj["pinned_commit"])
            live_hash = str(live_proj["manifest_sha256"])
            live_trust = self.get_trust_status(live_proj)
            if not (
                live_trust.get("trusted")
                and secrets.compare_digest(live_commit, approved_commit)
                and secrets.compare_digest(live_hash, approved_manifest_sha256)
            ):
                raise OpenGAMSError(
                    "Execution consent was invalidated before the run started "
                    "(pinned commit or manifest hash changed or trust was revoked)."
                )

            names = ("checked",) if params["checked"] else ("country", "to_year", "scenarios", "sam_path", "sam_sensitivity")
            result = _call_with_accepted_kwargs(
                runner_fn,
                self.project_dir,
                **{name: params[name] for name in names},
                progress_callback=_progress,
                trust_model=False,
                trust_callback=_deny_untrusted_reprompt,
                skip_preflight=True,
            )
            res_data = _to_plain_data(result)
            if not isinstance(res_data, dict):
                res_data = {}

            run_dir_raw = res_data.get("run_dir")
            run_dir: Optional[Path] = None
            if run_dir_raw:
                cand = Path(str(run_dir_raw)).resolve()
                if cand.is_relative_to(self.project_dir):
                    run_dir = cand

            # Optionally trigger report generation if caller injected generate_reports_fn
            # and reports were not already created on disk.
            if (
                run_dir is not None
                and self._generate_reports_fn is not None
                and not (run_dir / "results_summary.xlsx").is_file()
            ):
                try:
                    _call_with_accepted_kwargs(
                        self._generate_reports_fn,
                        run_dir,
                        res_data.get("verification") or res_data.get("checks"),
                        baseline_gdx=res_data.get("baseline_gdx"),
                        scenario_gdxs=res_data.get("scenario_gdxs") or {},
                        provenance=res_data.get("provenance") or {},
                    )
                except Exception as rep_exc:
                    with self._lock:
                        self._append_log(self._runs[run_id], f"[reports] Warning: {rep_exc}")

            verification = (
                res_data.get("verification")
                or res_data.get("verification_report")
                or res_data.get("checks")
            )
            if isinstance(verification, list):
                verification = {"checks": verification}
            if verification is None and run_dir is not None:
                verification = self._read_run_json(run_dir, ("verification.json", "checks.json"))

            badge, checks, caveats = _extract_badge_and_caveats(
                verification if isinstance(verification, dict) else None
            )
            final_status = str(res_data.get("status") or "completed").lower()
            if final_status in ("failed", "error"):
                badge = "FAIL"
            elif badge == "UNKNOWN":
                badge = "UNVERIFIED"

            provenance = res_data.get("provenance")
            if not isinstance(provenance, dict) and run_dir is not None:
                provenance = self._read_run_json(run_dir, ("provenance.json",)) or {}

            with self._lock:
                state = self._runs[run_id]
                state["status"] = "failed" if final_status in ("failed", "error") else "completed"
                state["step"] = "completed" if state["status"] == "completed" else "failed"
                state["progress_pct"] = 100.0
                state["finished_at"] = datetime.now(timezone.utc).isoformat()
                state["elapsed_seconds"] = round(
                    time.monotonic() - state["started_monotonic"], 2
                )
                if run_dir is not None:
                    state["run_dir"] = str(run_dir)
                    state["disk_run_id"] = run_dir.name
                    url_run_id = (
                        run_dir.name
                        if self.runs_dir.is_dir() and run_dir.parent == self.runs_dir.resolve()
                        else run_id
                    )
                    state["artifacts"] = self._discover_artifacts(run_dir, url_run_id)
                    if run_dir.name != run_id and run_dir.name not in self._runs:
                        # Allow polling or summary lookup by either transient or disk run ID.
                        self._runs[run_dir.name] = state
                state["badge"] = badge
                state["checks"] = checks
                state["caveats"] = caveats
                state["provenance"] = provenance if isinstance(provenance, dict) else {}
                if res_data.get("error"):
                    state["error"] = str(res_data["error"])
                self._append_log(
                    state,
                    f"Run {state['status']} ({badge}) in {state['elapsed_seconds']}s.",
                )
                if self._active_run_id == run_id:
                    self._active_run_id = None
        except Exception as exc:
            with self._lock:
                state = self._runs[run_id]
                state["status"] = "failed"
                state["step"] = "failed"
                state["badge"] = "FAIL"
                state["error"] = str(exc)
                state["finished_at"] = datetime.now(timezone.utc).isoformat()
                state["elapsed_seconds"] = round(
                    time.monotonic() - state["started_monotonic"], 2
                )
                self._append_log(state, f"ERROR: {exc}")
                if self._active_run_id == run_id:
                    self._active_run_id = None

    def _public_run_status(self, state: dict[str, Any]) -> dict[str, Any]:
        elapsed = state["elapsed_seconds"]
        if state["status"] == "running" and "started_monotonic" in state:
            elapsed = round(time.monotonic() - state["started_monotonic"], 2)
        canonical_id = state.get("disk_run_id") or state["run_id"]
        return {
            "run_id": state["run_id"],
            "canonical_run_id": canonical_id,
            "status": state["status"],
            "badge": state["badge"],
            "country": state["country"],
            "start_year": state["start_year"],
            "to_year": state["to_year"],
            "scenarios": list(state["scenarios"]),
            "sam_path": state["sam_path"],
            "sam": state["sam"],
            "sam_sensitivity": state["sam_sensitivity"],
            "started_at": state["started_at"],
            "finished_at": state["finished_at"],
            "elapsed_seconds": elapsed,
            "step": state["step"],
            "step_index": state["step_index"],
            "total_steps": state["total_steps"],
            "year": state["year"],
            "progress_pct": state["progress_pct"],
            "log_tail": list(state["log_tail"]),
            "error": state["error"],
            "checks": list(state["checks"]),
            "caveats": list(state["caveats"]),
            "artifacts": dict(state["artifacts"]),
        }

    def _read_run_json(
        self, run_dir: Path, filenames: tuple[str, ...]
    ) -> Optional[dict[str, Any]]:
        for name in filenames:
            path = run_dir / name
            if path.is_file() and not path.is_symlink():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, ValueError):
                    continue
        return None

    def _discover_artifacts(self, run_dir: Path, run_id: str) -> dict[str, str]:
        found: dict[str, str] = {}
        if not run_dir.is_dir():
            return found
        for fname in sorted(_ALLOWED_DOWNLOAD_FILES):
            fpath = run_dir / fname
            if fpath.is_file() and not fpath.is_symlink():
                found[fname] = f"/api/runs/{run_id}/download/{fname}"
        for csv_path in sorted(run_dir.glob("*.csv")):
            if csv_path.is_file() and not csv_path.is_symlink() and _SAFE_FILENAME_RE.match(csv_path.name):
                found[csv_path.name] = f"/api/runs/{run_id}/download/{csv_path.name}"
        csv_subdir = run_dir / "results_summary_csv"
        if csv_subdir.is_dir() and not csv_subdir.is_symlink():
            for csv_path in sorted(csv_subdir.glob("*.csv")):
                if (
                    csv_path.is_file()
                    and not csv_path.is_symlink()
                    and _SAFE_FILENAME_RE.match(csv_path.name)
                    and csv_path.name not in found
                ):
                    found[csv_path.name] = f"/api/runs/{run_id}/download/{csv_path.name}"
        return found

    def _resolve_run_dir(self, run_id: str) -> Optional[Path]:
        _validate_run_id(run_id)
        with self._lock:
            mem = self._runs.get(run_id)
            if mem and mem.get("run_dir"):
                rdir = Path(mem["run_dir"]).resolve()
                if rdir.is_dir() and rdir.is_relative_to(self.project_dir):
                    return rdir
        if not self.runs_dir.is_dir():
            return None
        try:
            cand = _resolve_within(self.runs_dir, run_id)
        except ValueError:
            return None
        if cand.is_dir() and cand.parent == self.runs_dir.resolve():
            return cand
        return None

    def _summarize_disk_run(self, run_dir: Path) -> dict[str, Any]:
        run_id = run_dir.name
        provenance = self._read_run_json(run_dir, ("provenance.json",)) or {}
        verification = self._read_run_json(run_dir, ("verification.json", "checks.json"))
        state_json = self._read_run_json(run_dir, ("state.json",)) or {}

        badge, checks, caveats = _extract_badge_and_caveats(verification)
        settings = provenance.get("settings") if isinstance(provenance.get("settings"), dict) else {}
        project_meta = provenance.get("project") if isinstance(provenance.get("project"), dict) else {}
        totals = provenance.get("totals") if isinstance(provenance.get("totals"), dict) else {}
        country = str(
            provenance.get("country")
            or settings.get("country")
            or state_json.get("country")
            or "UNKNOWN"
        )
        to_year = (
            provenance.get("to_year")
            or settings.get("to_year")
            or settings.get("end_year")
            or state_json.get("to_year")
        )
        scenarios = (
            provenance.get("scenarios")
            or settings.get("scenarios")
            or state_json.get("scenarios")
            or []
        )
        started_at = (
            provenance.get("started_at")
            or provenance.get("created_at")
            or provenance.get("timestamp")
            or state_json.get("started_at")
            or state_json.get("created_at")
            or datetime.fromtimestamp(run_dir.stat().st_mtime, tz=timezone.utc).isoformat()
        )
        status = str(state_json.get("status") or ("failed" if badge == "FAIL" else "completed")).lower()
        if badge == "UNKNOWN":
            badge = {"completed": "UNVERIFIED", "failed": "FAIL", "interrupted": "INTERRUPTED"}.get(status, badge)
        artifacts = self._discover_artifacts(run_dir, run_id)

        summary_md = ""
        md_path = run_dir / "summary.md"
        if md_path.is_file() and not md_path.is_symlink():
            try:
                summary_md = md_path.read_text(encoding="utf-8")[:32768]
            except OSError:
                pass

        macro_rows = []
        if isinstance(verification, dict) and isinstance(verification.get("macro_summary"), list):
            macro_rows = verification["macro_summary"]

        elapsed = (
            provenance.get("elapsed_seconds")
            or provenance.get("total_seconds")
            or totals.get("wall_seconds")
        )
        pinned_commit = (
            provenance.get("pinned_commit")
            or provenance.get("commit")
            or project_meta.get("pinned_commit")
            or state_json.get("pinned_commit")
        )
        manifest_sha256 = (
            provenance.get("manifest_sha256")
            or project_meta.get("manifest_sha256")
            or state_json.get("manifest_sha256")
        )

        read = settings.get("sam_read") or state_json.get("sam_read")
        if isinstance(read, dict):
            sam = str(read.get("text") or "")
        elif settings:  # a run of OpenGAMS 0.4.1 or earlier
            own = settings.get("sam_path")
            sam = f"your own file {Path(str(own)).name}" if own else "the data that come with the model (no SAM of your own)"
        else:
            sam = ""

        return {
            "run_id": run_id,
            "canonical_run_id": run_id,
            "sam": sam,
            "error": state_json.get("error"),
            "status": status,
            "badge": badge,
            "country": country,
            "to_year": to_year,
            "scenarios": list(scenarios) if isinstance(scenarios, list) else [],
            "started_at": started_at,
            "elapsed_seconds": elapsed,
            "pinned_commit": pinned_commit,
            "manifest_sha256": manifest_sha256,
            "checks": checks,
            "caveats": caveats,
            "macro_summary": macro_rows,
            "summary_md": summary_md,
            "provenance": provenance,
            "artifacts": artifacts,
            "has_excel": "results_summary.xlsx" in artifacts,
            "excel_download_url": artifacts.get("results_summary.xlsx"),
        }

    def list_runs(self) -> list[dict[str, Any]]:
        entries_by_id: dict[str, dict[str, Any]] = {}

        if self.runs_dir.is_dir():
            for child in sorted(self.runs_dir.iterdir(), reverse=True):
                if child.is_symlink() or not child.is_dir():
                    continue
                if not _RUN_ID_RE.match(child.name):
                    continue
                summary = self._summarize_disk_run(child)
                entries_by_id[child.name] = {
                    "run_id": summary["run_id"],
                    "status": summary["status"],
                    "badge": summary["badge"],
                    "country": summary["country"],
                    "to_year": summary["to_year"],
                    "scenarios": summary["scenarios"],
                    "started_at": summary["started_at"],
                    "caveat_count": len(summary["caveats"]),
                    "alert_count": sum(c["severity"] != "INFO" for c in summary["caveats"]),
                    "has_excel": summary["has_excel"],
                    "excel_download_url": summary["excel_download_url"],
                }

        with self._lock:
            seen_states: set[int] = set()
            for state in self._runs.values():
                if id(state) in seen_states:
                    continue
                seen_states.add(id(state))
                key = state.get("disk_run_id") or state["run_id"]
                entries_by_id[key] = {
                    "run_id": key,
                    "status": state["status"],
                    "badge": state["badge"],
                    "country": state["country"],
                    "to_year": state["to_year"],
                    "scenarios": list(state["scenarios"]),
                    "started_at": state["started_at"],
                    "caveat_count": len(state["caveats"]),
                    "alert_count": sum(c["severity"] != "INFO" for c in state["caveats"]),
                    "has_excel": "results_summary.xlsx" in state["artifacts"],
                    "excel_download_url": state["artifacts"].get("results_summary.xlsx"),
                }

        return sorted(
            entries_by_id.values(),
            key=lambda r: str(r.get("started_at") or r["run_id"]),
            reverse=True,
        )

    def get_run_status(self, run_id: str) -> tuple[int, dict[str, Any]]:
        try:
            _validate_run_id(run_id)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}

        with self._lock:
            mem = self._runs.get(run_id)
            if mem is not None:
                return 200, {"ok": True, "run": self._public_run_status(mem)}

        run_dir = self._resolve_run_dir(run_id)
        if run_dir is None:
            return 404, {"ok": False, "error": f"Run not found: {run_id}"}

        summary = self._summarize_disk_run(run_dir)
        log_tail: list[str] = []
        log_path = run_dir / "run.log"
        if log_path.is_file() and not log_path.is_symlink():
            try:
                log_tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-MAX_LOG_LINES:]
            except OSError:
                pass
        return 200, {
            "ok": True,
            "run": {
                **summary,
                "step": summary["status"],
                "step_index": 1,
                "total_steps": 1,
                "year": summary["to_year"],
                "progress_pct": 100.0 if summary["status"] in ("completed", "failed") else 0.0,
                "log_tail": log_tail,
            },
        }

    def get_run_summary(self, run_id: str) -> tuple[int, dict[str, Any]]:
        try:
            _validate_run_id(run_id)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}

        run_dir = self._resolve_run_dir(run_id)
        if run_dir is not None:
            summary = self._summarize_disk_run(run_dir)
            with self._lock:
                mem = self._runs.get(run_id)
                if mem is not None:
                    if not summary["checks"] and mem["checks"]:
                        summary["checks"] = list(mem["checks"])
                    if not summary["caveats"] and mem["caveats"]:
                        summary["caveats"] = list(mem["caveats"])
                    if summary["badge"] == "UNKNOWN" and mem["badge"] != "UNKNOWN":
                        summary["badge"] = mem["badge"]
                    if not summary["provenance"] and mem["provenance"]:
                        summary["provenance"] = dict(mem["provenance"])
            return 200, {"ok": True, "summary": summary}

        with self._lock:
            mem = self._runs.get(run_id)
            if mem is not None:
                pub = self._public_run_status(mem)
                pub["summary_md"] = ""
                pub["macro_summary"] = []
                pub["provenance"] = dict(mem["provenance"])
                pub["has_excel"] = "results_summary.xlsx" in pub["artifacts"]
                pub["excel_download_url"] = pub["artifacts"].get("results_summary.xlsx")
                return 200, {"ok": True, "summary": pub}

        return 404, {"ok": False, "error": f"Run not found: {run_id}"}

    def resolve_download_file(self, run_id: str, filename: str) -> tuple[int, Optional[Path], str]:
        try:
            _validate_run_id(run_id)
        except ValueError as exc:
            return 400, None, str(exc)

        if (
            not isinstance(filename, str)
            or not filename
            or "/" in filename
            or "\\" in filename
            or ".." in filename
            or "\x00" in filename
            or not _SAFE_FILENAME_RE.match(filename)
        ):
            return 400, None, "Invalid artifact filename"

        allowed = filename in _ALLOWED_DOWNLOAD_FILES or filename.lower().endswith(".csv")
        if not allowed:
            return 403, None, f"Download of {filename!r} is not permitted"

        run_dir = self._resolve_run_dir(run_id)
        if run_dir is None:
            return 404, None, f"Run not found: {run_id}"

        direct = run_dir / filename
        if direct.is_symlink():
            return 400, None, "Symlinked artifacts are not permitted"

        try:
            target = _resolve_within(run_dir, filename)
        except ValueError as exc:
            return 400, None, str(exc)

        if target.parent != run_dir.resolve():
            return 400, None, "Artifact must reside directly inside the run directory"
        if not (
            target.name in _ALLOWED_DOWNLOAD_FILES or target.name.lower().endswith(".csv")
        ):
            return 403, None, f"Download of {target.name!r} is not permitted"

        if not target.is_file() and filename.lower().endswith(".csv"):
            csv_subdir = run_dir / "results_summary_csv"
            if csv_subdir.is_dir() and not csv_subdir.is_symlink():
                sub_direct = csv_subdir / filename
                if sub_direct.is_symlink():
                    return 400, None, "Symlinked artifacts are not permitted"
                try:
                    sub_target = _resolve_within(csv_subdir, filename)
                except ValueError as exc:
                    return 400, None, str(exc)
                if sub_target.parent == csv_subdir.resolve() and sub_target.is_file():
                    return 200, sub_target, ""

        if not target.is_file():
            return 404, None, f"Artifact not found: {filename}"
        return 200, target, ""

    def get_initial_state(self) -> dict[str, Any]:
        preflight = self.get_preflight()
        project = self.get_project_info()
        trust = self.get_trust_status(project)
        runs = self.list_runs()
        with self._lock:
            active_run = (
                self._public_run_status(self._runs[self._active_run_id])
                if self._active_run_id and self._active_run_id in self._runs
                else None
            )
        return {
            "ok": True,
            "preflight": preflight,
            "project": project,
            "trust": trust,
            "runs": runs,
            "active_run": active_run,
        }


class ManageHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a single ``ManageWebApp`` with per-session CSRF token."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        manage_app: ManageWebApp,
        session_token: Optional[str] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ) -> None:
        host, port = server_address
        bind_host = host.strip()
        if bind_host.startswith("[") and bind_host.endswith("]"):
            bind_host = bind_host[1:-1]
        if _is_ipv6_host(bind_host):
            self.address_family = socket.AF_INET6
        super().__init__((bind_host, port), RequestHandlerClass)
        self.manage_app: ManageWebApp = manage_app
        self.session_token: str = session_token or secrets.token_urlsafe(32)
        bound_host = str(self.server_address[0])
        bound_port = int(self.server_address[1])
        self.allowed_hosts: set[str] = _build_allowed_hosts(
            bound_host, bound_port, extra_hosts=allowed_hosts
        )


class ManageHTTPServerV6(ManageHTTPServer):
    """IPv6 variant of ``ManageHTTPServer``."""

    address_family = socket.AF_INET6


class ManageRequestHandler(BaseHTTPRequestHandler):
    """Strict HTTP handler for the local ``opengams manage`` runner UI."""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_security_headers(self, *, sandbox_html: bool = False) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if sandbox_html:
            csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'; sandbox"
        else:
            csp = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            )
        self.send_header("Content-Security-Policy", csp)

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(
        self,
        status: int,
        content: bytes,
        ctype: str,
        *,
        disposition: Optional[str] = None,
        sandbox_html: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self._send_security_headers(sandbox_html=sandbox_html)
        self.end_headers()
        self.wfile.write(content)

    def _allowed_origins(self) -> set[str]:
        allowed = getattr(self.server, "allowed_hosts", set())
        return {f"http://{h}" for h in allowed}

    def _validate_host(self) -> bool:
        host_header = (self.headers.get("Host") or "").strip().lower()
        allowed = getattr(self.server, "allowed_hosts", set())
        if not host_header or host_header not in allowed:
            self._send_json(
                HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Host header"}
            )
            return False
        return True

    def _validate_origin(self) -> bool:
        allowed_origins = self._allowed_origins()
        origin = self.headers.get("Origin")
        if origin is not None:
            if origin.strip().lower() not in allowed_origins:
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Origin header"}
                )
                return False
        else:
            referer = self.headers.get("Referer")
            if referer is not None:
                parsed = urlparse(referer.strip())
                ref_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
                if ref_origin not in allowed_origins:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Forbidden Referer header"},
                    )
                    return False

        sec_fetch_site = self.headers.get("Sec-Fetch-Site")
        if sec_fetch_site is not None:
            if sec_fetch_site.strip().lower() not in ("same-origin", "none"):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "Forbidden Sec-Fetch-Site header"},
                )
                return False
        return True

    def _validate_token(self) -> bool:
        expected = getattr(self.server, "session_token", "")
        provided = self.headers.get(SESSION_TOKEN_HEADER, "")
        if not expected or not provided:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": f"Missing or invalid {SESSION_TOKEN_HEADER}"},
            )
            return False
        try:
            valid = secrets.compare_digest(provided, expected)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": f"Missing or invalid {SESSION_TOKEN_HEADER}"},
            )
            return False
        return True

    def _validate_json_content_type(self) -> bool:
        raw_ct = (self.headers.get("Content-Type") or "").strip().lower()
        media_type = raw_ct.split(";", 1)[0].strip()
        if media_type != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"ok": False, "error": "Content-Type must be application/json"},
            )
            return False
        return True

    def _read_json_body(self, max_bytes: int) -> Optional[dict[str, Any]]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length header"})
            return None
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Negative Content-Length header"})
            return None
        if length > max_bytes:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": f"Request body exceeds maximum size of {max_bytes} bytes"},
            )
            return None

        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            self._send_json(400, {"ok": False, "error": "Request body must be valid UTF-8"})
            return None
        try:
            payload = json.loads(decoded)
        except (json.JSONDecodeError, RecursionError, ValueError):
            self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "Request body must be a JSON object"})
            return None
        return payload

    def _reject_unsupported_method(self) -> None:
        if not self._validate_host():
            return
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"ok": False, "error": f"Method {self.command} is not allowed"},
        )

    def do_PUT(self) -> None:
        self._reject_unsupported_method()

    def do_PATCH(self) -> None:
        self._reject_unsupported_method()

    def do_DELETE(self) -> None:
        self._reject_unsupported_method()

    def do_GET(self) -> None:
        if not self._validate_host():
            return
        try:
            self._handle_get()
        except OpenGAMSError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        raw_path = parsed.path

        if raw_path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            token = html.escape(getattr(self.server, "session_token", ""), quote=True)
            rendered = index_file.read_text(encoding="utf-8").replace(
                SESSION_TOKEN_PLACEHOLDER, token
            )
            self._send_bytes(200, rendered.encode("utf-8"), "text/html; charset=utf-8")
            return

        if raw_path in _STATIC_ASSETS:
            fname, ctype = _STATIC_ASSETS[raw_path]
            asset = STATIC_DIR / fname
            self._send_bytes(200, asset.read_bytes(), ctype)
            return

        app: ManageWebApp = self.server.manage_app  # type: ignore[attr-defined]

        if raw_path == "/api/state":
            self._send_json(200, app.get_initial_state())
            return

        if raw_path == "/api/preflight":
            self._send_json(200, {"ok": True, "preflight": app.get_preflight()})
            return

        if raw_path == "/api/project":
            self._send_json(200, {"ok": True, "project": app.get_project_info()})
            return

        if raw_path == "/api/trust":
            self._send_json(200, {"ok": True, "trust": app.get_trust_status()})
            return

        if raw_path == "/api/runs":
            self._send_json(200, {"ok": True, "runs": app.list_runs()})
            return

        if raw_path.startswith("/api/runs/"):
            rest = raw_path[len("/api/runs/") :]
            segments = rest.split("/")
            if len(segments) == 2 and segments[1] == "status":
                run_id = unquote(segments[0])
                if "/" in run_id or "\\" in run_id or ".." in segments[0]:
                    self._send_json(400, {"ok": False, "error": "Invalid run ID"})
                    return
                status, data = app.get_run_status(run_id)
                self._send_json(status, data)
                return

            if len(segments) == 2 and segments[1] == "summary":
                run_id = unquote(segments[0])
                if "/" in run_id or "\\" in run_id or ".." in segments[0]:
                    self._send_json(400, {"ok": False, "error": "Invalid run ID"})
                    return
                status, data = app.get_run_summary(run_id)
                self._send_json(status, data)
                return

            if len(segments) == 3 and segments[1] == "download":
                raw_run_id, _, raw_fname = segments
                run_id = unquote(raw_run_id)
                fname = unquote(raw_fname)
                if (
                    ".." in raw_run_id
                    or ".." in raw_fname
                    or "/" in run_id
                    or "\\" in run_id
                    or "/" in fname
                    or "\\" in fname
                ):
                    self._send_json(400, {"ok": False, "error": "Path traversal is not permitted"})
                    return
                status, target, err = app.resolve_download_file(run_id, fname)
                if status != 200 or target is None:
                    self._send_json(status, {"ok": False, "error": err})
                    return
                ctype = _CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
                self._send_bytes(
                    200,
                    target.read_bytes(),
                    ctype,
                    disposition=f'attachment; filename="{target.name}"',
                    sandbox_html=(target.suffix.lower() == ".html"),
                )
                return

            self._send_json(400, {"ok": False, "error": "Invalid runs endpoint path"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {raw_path}"})

    def do_POST(self) -> None:
        if not self._validate_host():
            return
        if not self._validate_origin():
            return
        if not self._validate_token():
            return
        if not self._validate_json_content_type():
            return
        try:
            self._handle_post()
        except OpenGAMSError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})

    def _handle_post(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        max_bytes = MAX_SAM_UPLOAD_BYTES if path == "/api/sam/validate" else MAX_JSON_BODY_BYTES
        payload = self._read_json_body(max_bytes)
        if payload is None:
            return

        app: ManageWebApp = self.server.manage_app  # type: ignore[attr-defined]

        if path == "/api/trust/grant":
            status, data = app.grant_trust(payload)
            self._send_json(status, data)
            return

        if path == "/api/trust/revoke":
            status, data = app.revoke_trust()
            self._send_json(status, data)
            return

        if path == "/api/sam/validate":
            status, data = app.validate_sam(payload)
            self._send_json(status, data)
            return

        if path == "/api/run/check":
            status, data = app.check_run(payload)
            self._send_json(status, data)
            return

        if path == "/api/run":
            status, data = app.start_run(payload)
            self._send_json(status, data)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})


def create_manage_server(
    project_dir: str | Path,
    host: str = "127.0.0.1",
    port: int = 8766,
    *,
    app: Optional[ManageWebApp] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> ManageHTTPServer:
    """Create a strictly loopback-only HTTP server for a single ``opengams manage`` project."""
    if not _is_loopback_host(host):
        raise OpenGAMSError(
            f"Refusing to bind OpenGAMS MANAGE runner UI to non-loopback host {host!r}. "
            "The MANAGE runner UI is strictly loopback-only (127.0.0.1, localhost, or ::1)."
        )
    manage_app = app if app is not None else ManageWebApp(project_dir)
    bind_host = host.strip()
    if bind_host.startswith("[") and bind_host.endswith("]"):
        bind_host = bind_host[1:-1]
    server_cls = ManageHTTPServerV6 if _is_ipv6_host(bind_host) else ManageHTTPServer
    return server_cls(
        (bind_host, port),
        ManageRequestHandler,
        manage_app=manage_app,
        allowed_hosts=allowed_hosts,
    )


def serve_manage_ui(
    project_dir: str | Path,
    host: str = "127.0.0.1",
    port: int = 8766,
    open_browser: bool = False,
    *,
    app: Optional[ManageWebApp] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> None:
    """Start the strictly loopback-only local ``opengams manage`` runner web UI."""
    server = create_manage_server(
        project_dir=project_dir,
        host=host,
        port=port,
        app=app,
        allowed_hosts=allowed_hosts,
    )
    actual_port = int(server.server_address[1])
    norm_host = host.strip().strip("[]")
    display_host = f"[{norm_host}]" if ":" in norm_host else norm_host
    url = f"http://{display_host}:{actual_port}"
    print(f"OpenGAMS MANAGE Runner UI listening at {url}  (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down OpenGAMS MANAGE Runner UI.")
        if server.manage_app.has_active_run():
            print("The run in progress stops too.")
    finally:
        server.server_close()
