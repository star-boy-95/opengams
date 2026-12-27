"""Pinned MANAGE-WB project setup, safe archive extraction, and project metadata loading.

OpenGAMS never bundles World Bank MANAGE-WB or GTAP model/data files. This module
downloads (or ingests offline via ``--archive`` / ``--source-dir``) the pinned upstream
``worldbank/MANAGE-WB`` commit, verifies SHA-256 integrity prior to extraction, applies
only minimal idempotent portability patches not already covered natively by OpenGAMS,
and initializes a clean workspace layout (``model/``, ``runs/``, ``inputs/``,
``manage.toml``, ``project.json``).
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import logging
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Optional, Sequence

from opengams.errors import OpenGAMSError
from opengams.manage.trust import is_system_file, is_unchanged, raise_unreadable
from opengams.manage.xml_settings import (
    ManageSettings,
    ManageXmlSchema,
    parse_manage_xml,
    read_manage_toml,
    write_manage_toml,
)

logger = logging.getLogger(__name__)

# Pinned upstream World Bank MANAGE-WB source (never bundled in OpenGAMS).
UPSTREAM_REPO = "worldbank/MANAGE-WB"
PINNED_COMMIT = "4de012a"
PINNED_COMMIT_FULL = "4de012abe131d5ad2ab82133c07f7029b7c24d8f"
PINNED_ARCHIVE_URL = f"https://github.com/{UPSTREAM_REPO}/archive/{PINNED_COMMIT}.tar.gz"
# compute_manifest_sha256 of the files in that archive, before the patches: tells a local copy of them
PINNED_FILES_SHA256 = "27af4e58999092284a25a33d082a2ebddde8efcdf3acc5625c385711547f6c41"
# Expected SHA-256 hex digest of PINNED_ARCHIVE_URL (verified against upstream GitHub archive).
PINNED_ARCHIVE_SHA256 = "7bdb26985a7c1d8b083e4e98c913b8fbc6832086a036968d613ef5c8e24ec4bc"

PROJECT_SCHEMA_VERSION = 1
PROJECT_DISCLAIMER = (
    "Independent open-source OpenGAMS project workspace. "
    "Not affiliated with or endorsed by the World Bank or GAMS Development Corp."
)

# Portability capabilities already handled natively by OpenGAMS 0.4.0+ so the
# extracted MANAGE-WB model requires zero invasive rewrites for them.
NATIVE_OPENGAMS_CAPABILITIES: tuple[str, ...] = (
    "case-insensitive-paths",
    "builtin-gdxxrw",
    "solver-fallback-conopt4-to-ipopt",
    "ondelim-support",
    "builtin-windows-type-copy",
    "builtin-lhs",
    "nested-gams-dispatch",
)

# Extraction & download safety bounds.
MAX_ARCHIVE_MEMBERS = 50_000
MAX_MEMBER_BYTES = 256 * 1024 * 1024  # 256 MiB per file
MAX_TOTAL_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB total extracted
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB download cap
DOWNLOAD_TIMEOUT_SECONDS = 120
DOWNLOAD_ATTEMPTS = 3

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_PATCH_MARKER = "* [opengams-portability:"
_FILESYS_GUARD_RE = re.compile(r"%system\.filesys%", re.IGNORECASE)

_CALL_COPY_RE = re.compile(
    r"""^([ \t]*\$\$?call[ \t]+)copy(?:\s+/y)?\s+("[^"]+"|\S+)\s+("[^"]+"|\S+)\s*$""",
    re.IGNORECASE,
)
# the same with the whole command in one pair of quotes: $call "copy a b"
_CALL_QUOTED_COPY_RE = re.compile(
    r'''^([ \t]*\$\$?call[ \t]+)"copy(?:\s+/y)?\s+([^"\s]+)\s+([^"\s]+)\s*"\s*$''',
    re.IGNORECASE,
)
_CALL_DEL_RE = re.compile(
    r"""^([ \t]*\$\$?call[ \t]+)del(?:\s+/[qfsp]+)*\s+("[^"]+"|\S+)\s*$""",
    re.IGNORECASE,
)
_CALL_MD_RE = re.compile(
    r"""^([ \t]*\$\$?call[ \t]+)(?:md|mkdir)\s+("[^"]+"|\S+)\s*$""",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: str | Path) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


_MANIFEST_EXCLUDED_DIRS = frozenset({".git", "__pycache__"})


def _iter_manifest_files(model_dir: str | Path) -> list[tuple[str, Path]]:
    """Return sorted ``[(posix_relpath, path), ...]`` for all regular files in ``model_dir``.

    Excludes only ``.git/`` and ``__pycache__/`` directories and rejects any symlink
    so modifying ``.gms``, ``.inc``, ``.py``, ``.xml``, ``.opt``, or data files always
    changes ``manifest_sha256``.
    """
    root = Path(model_dir).resolve()
    if not root.is_dir():
        raise OpenGAMSError(f"Model directory does not exist: {model_dir}")

    files: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=raise_unreadable, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _MANIFEST_EXCLUDED_DIRS:
                continue
            d_path = cur / d
            if d_path.is_symlink():
                raise OpenGAMSError(f"Symlink directory is not permitted in model manifest: {d_path}")
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink():
                raise OpenGAMSError(f"Symlink file is not permitted in model manifest: {fpath}")
            if fpath.is_file() and not is_system_file(fpath):
                rel = fpath.relative_to(root).as_posix()
                files.append((rel, fpath))

    files.sort(key=lambda item: item[0])
    return files


def collect_manifest_files(model_dir: str | Path) -> dict[str, str]:
    """Return sorted ``{posix_relpath: sha256_hex}`` for all regular files under ``model_dir``.

    Excludes ``.git/`` and ``__pycache__/`` and raises :class:`OpenGAMSError` on symlinks.
    """
    return {rel: sha256_file(p) for rel, p in _iter_manifest_files(model_dir)}


def compute_manifest_sha256(model_dir: str | Path) -> str:
    """Compute the deterministic length-framed SHA-256 manifest hash over all files in ``model_dir``.

    Hashes every regular file under ``model_dir`` (excluding ``.git/`` and ``__pycache__/``;
    symlinks are rejected). Framing per file (sorted by POSIX relative path):
    ``f"{len(rel)}:".encode("ascii") + rel + b"\\0" + f"{len(data)}:".encode("ascii") + data + b"\\n"``
    """
    return _hash_manifest_files(_iter_manifest_files(model_dir))


def _hash_manifest_files(files: Sequence[tuple[str, Path]]) -> str:
    h = hashlib.sha256()
    for rel_posix, path in files:
        rel = rel_posix.encode("utf-8")
        data = path.read_bytes()
        h.update(f"{len(rel)}:".encode("ascii") + rel + b"\0" + f"{len(data)}:".encode("ascii") + data + b"\n")
    return h.hexdigest()


def shock_files(model_dir: Path, country: str, *, own_workbook: bool = False) -> tuple[str, ...]:
    """Names of the scenarios that the model has a shock file for; empty if it does not keep them as MANAGE-WB does."""

    def names(*parts: str) -> set[str]:
        folder = model_dir
        for part in parts:
            found = [p for p in folder.iterdir() if p.name.lower() == part.lower()] if folder.is_dir() else []
            if not found:
                return set()
            folder = found[0]
        return {p.stem for p in folder.iterdir() if p.suffix.lower() == ".inc"} if folder.is_dir() else set()

    shared, own = names("inc", "shockFiles"), names("reg", country, "sim")
    if "none" in own and not own_workbook:  # then the data step does not copy the shared ones
        shared = set()
    return tuple(sorted(shared | own, key=str.lower))


@dataclass
class ProjectConfig:
    """Loaded metadata and settings for an initialized OpenGAMS MANAGE-WB project."""

    project_dir: Path
    model_dir: Path
    runs_dir: Path
    inputs_dir: Path
    upstream_repo: str
    pinned_commit: str
    pinned_commit_full: str
    archive_sha256: Optional[str]
    manifest_sha256: str
    manifest_file_count: int
    applied_patches: list[dict[str, Any]] = field(default_factory=list)
    native_capabilities: list[str] = field(default_factory=lambda: list(NATIVE_OPENGAMS_CAPABILITIES))
    created_at: str = ""
    updated_at: str = ""
    source_mode: str = "download"
    settings: ManageSettings = field(default_factory=ManageSettings)
    xml_schema: Optional[ManageXmlSchema] = None

    @property
    def country(self) -> str:
        return self.settings.country

    @property
    def start_year(self) -> int:
        return self.settings.start_year

    @property
    def end_year(self) -> int:
        return self.settings.end_year

    @property
    def last_year(self) -> int:
        return self.settings.last_year

    @property
    def scenarios(self) -> tuple[str, ...]:
        return self.settings.scenarios

    @property
    def sam_file(self) -> Optional[str]:
        return self.settings.sam_file

    @property
    def solver(self) -> str:
        return self.settings.solver

    @property
    def sam_tol(self) -> float:
        return self.settings.sam_tol

    @property
    def optdir(self) -> str:
        return self.settings.optdir

    @property
    def countries(self) -> tuple[str, ...]:
        found = list(self.xml_schema.available_countries()) if self.xml_schema is not None else []
        if self.settings.country not in found:
            found.insert(0, self.settings.country)
        return tuple(found)

    @property
    def available_scenarios(self) -> tuple[str, ...]:
        found = list(self.xml_schema.available_scenarios()) if self.xml_schema is not None else []
        found += [scen for scen in self.settings.scenarios if scen not in found]
        files = shock_files(self.model_dir, self.country)
        if files:  # the model can only run what has a file; the usual ones first
            names = {name.lower(): name for name in files}
            found = [names.pop(scen.lower()) for scen in found if scen.lower() in names] + list(names.values())
        return tuple(found)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_dir": str(self.project_dir),
            "model_dir": str(self.model_dir),
            "runs_dir": str(self.runs_dir),
            "inputs_dir": str(self.inputs_dir),
            "upstream_repo": self.upstream_repo,
            "pinned_commit": self.pinned_commit,
            "pinned_commit_full": self.pinned_commit_full,
            "archive_sha256": self.archive_sha256,
            "manifest_sha256": self.manifest_sha256,
            "manifest_file_count": self.manifest_file_count,
            "applied_patches": list(self.applied_patches),
            "native_capabilities": list(self.native_capabilities),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source_mode": self.source_mode,
            "country": self.country,
            "start_year": self.start_year,
            "end_year": self.end_year,
            "last_year": self.last_year,
            "scenarios": list(self.scenarios),
            "sam_file": self.sam_file,
            "solver": self.solver,
            "sam_tol": self.sam_tol,
            "optdir": self.optdir,
            "countries": list(self.countries),
            "available_scenarios": list(self.available_scenarios),
            "settings": self.settings.to_dict(),
            "has_xml_schema": self.xml_schema is not None,
            "disclaimer": PROJECT_DISCLAIMER,
        }


# ---------------------------------------------------------------------------
# Preflight integration (zero file mutation before checks pass)
# ---------------------------------------------------------------------------


def _nearest_existing_ancestor(path: Path) -> Path:
    current = path.resolve()
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def _fallback_preflight_check(*, target_dir: Path) -> None:
    """Minimal preflight guard used only when ``opengams.doctor`` is not installed/merged yet."""
    failures: list[str] = []
    if sys.version_info < (3, 10):
        failures.append(f"Python >= 3.10 is required (found {sys.version.split()[0]})")

    try:
        from opengams.solvers.ipopt import IPOPTSolver

        if not IPOPTSolver().is_available():
            failures.append(
                "IPOPT solver backend is not available. "
                'Install with: pip install "opengams[manage]"'
            )
    except Exception as exc:
        failures.append(f"Could not inspect IPOPT solver availability: {exc}")

    if importlib.util.find_spec("openpyxl") is None:
        failures.append(
            "openpyxl is required for Excel workbooks. "
            'Install with: pip install "opengams[excel]"'
        )

    ancestor = _nearest_existing_ancestor(target_dir)
    if ancestor.exists() and not ancestor.is_dir():
        failures.append(f"Target path ancestor is not a directory: {ancestor}")
    elif not os.access(ancestor, os.W_OK | os.X_OK):
        failures.append(f"No write permission on target directory: {ancestor}")
    elif hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
        try:
            if os.statvfs(ancestor).f_flag & os.ST_RDONLY:
                failures.append(f"Target filesystem is mounted read-only: {ancestor}")
        except OSError:
            pass

    if failures:
        joined = "\n  - ".join(failures)
        raise OpenGAMSError(f"Preflight check failed (no project files were created):\n  - {joined}")


def _run_preflight(
    project_dir: Path,
    *,
    preflight_fn: Optional[Callable[..., Any]] = None,
) -> None:
    if preflight_fn is not None:
        preflight_fn(require_ipopt=True, require_excel=True, target_dir=project_dir)
        return
    try:
        from opengams.doctor import preflight_check
    except ImportError:
        _fallback_preflight_check(target_dir=project_dir)
        return
    preflight_check(require_ipopt=True, require_excel=True, target_dir=project_dir)


# ---------------------------------------------------------------------------
# Download, SHA-256 verification, and safe tar extraction
# ---------------------------------------------------------------------------


class _NetworkError(Exception):
    """Wraps what went wrong on the connection, which a retry may fix, unlike a local write error."""


def _response_chunks(req: urllib.request.Request) -> Iterator[bytes]:
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
            while chunk := resp.read(65536):
                yield chunk
            if getattr(resp, "length", None):  # read(n) does not raise when the server hangs up early
                raise http.client.IncompleteRead(b"", resp.length)
    except (OSError, http.client.HTTPException) as exc:
        raise _NetworkError(str(exc)) from exc


def _download_archive(url: str, dest_path: Path) -> Path:
    if not url.startswith("https://"):
        raise OpenGAMSError(f"Refusing non-HTTPS archive URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "opengams-manage-setup"},
    )
    logger.info("Downloading MANAGE-WB from %s", url)
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            total = 0
            shown = time.monotonic()
            with open(dest_path, "wb") as out:
                for chunk in _response_chunks(req):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise OpenGAMSError(
                            f"Downloaded archive exceeded safety limit ({MAX_DOWNLOAD_BYTES} bytes)"
                        )
                    out.write(chunk)
                    if time.monotonic() - shown >= 5:
                        shown = time.monotonic()
                        logger.info("  %.1f MB downloaded", total / 1e6)
            return dest_path
        except OSError as exc:
            raise OpenGAMSError(
                f"Cannot save the download in the temporary folder {dest_path.parent}: {exc}. "
                "Fix that, or set TMPDIR to a folder on another disk."
            ) from exc
        except _NetworkError as exc:
            if attempt < DOWNLOAD_ATTEMPTS and not isinstance(exc.__cause__, urllib.error.HTTPError):
                logger.info("Download interrupted (%s); retrying (%d of %d)", exc, attempt + 1, DOWNLOAD_ATTEMPTS)
                continue
            raise OpenGAMSError(
                f"Failed to download pinned MANAGE-WB archive from {url}: {exc}. "
                "For offline setup, pass --archive <tarball> or --source-dir <checkout>."
            ) from exc
    return dest_path


def _verify_archive_sha256(archive_path: Path, expected_sha256: str) -> str:
    if not expected_sha256 or not _SHA256_RE.match(expected_sha256.strip()):
        raise OpenGAMSError(
            "Archive SHA-256 verification requires a valid 64-character hex digest "
            "(pass expected_sha256 or verify_sha256=False only when using an unpinned local archive)."
        )
    actual = sha256_file(archive_path)
    expected = expected_sha256.strip().lower()
    if not hmac.compare_digest(actual.lower(), expected):
        raise OpenGAMSError(
            f"Archive SHA-256 mismatch for {archive_path.name}: "
            f"expected {expected}, got {actual.lower()}. Aborting without extracting."
        )
    return actual


def _should_skip_relpath(parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    first = parts[0].lower()
    if first == ".git" or first.startswith("jre-"):
        return True
    return any(p.lower() in (".git", "__pycache__") for p in parts)


def _validate_tar_member_parts(raw_name: str) -> tuple[str, ...]:
    if "\x00" in raw_name:
        raise OpenGAMSError(f"Archive member contains NUL byte: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or _WIN_DRIVE_RE.match(normalized):
        raise OpenGAMSError(f"Archive member uses absolute path (rejected): {raw_name!r}")
    pure = PurePosixPath(normalized)
    if pure.is_absolute():
        raise OpenGAMSError(f"Archive member uses absolute path (rejected): {raw_name!r}")
    parts: list[str] = []
    for part in pure.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise OpenGAMSError(f"Archive member attempts path traversal '..' (rejected): {raw_name!r}")
        parts.append(part)
    return tuple(parts)


def _safe_extract_tarball(archive_path: Path, target_dir: Path) -> None:
    """Safely extract a tar archive into ``target_dir``, guarding against tar-slip and symlinks."""
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)

    try:
        tf = tarfile.open(archive_path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise OpenGAMSError(f"Invalid or unreadable archive {archive_path}: {exc}") from exc

    with tf:
        members = tf.getmembers()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise OpenGAMSError(
                f"Archive contains too many entries ({len(members)} > {MAX_ARCHIVE_MEMBERS})"
            )

        validated: list[tuple[tarfile.TarInfo, tuple[str, ...]]] = []
        declared_total = 0

        for member in members:
            if member.issym() or member.islnk():
                raise OpenGAMSError(
                    f"Archive contains disallowed symlink/hardlink entry (rejected): {member.name!r}"
                )
            if member.isdev() or member.isfifo() or member.ischr() or member.isblk():
                raise OpenGAMSError(
                    f"Archive contains disallowed special device/FIFO entry (rejected): {member.name!r}"
                )
            if not (member.isfile() or member.isdir()):
                raise OpenGAMSError(
                    f"Archive contains unsupported entry type {member.type!r}: {member.name!r}"
                )
            parts = _validate_tar_member_parts(member.name)
            if not parts:
                continue
            if member.isfile():
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise OpenGAMSError(
                        f"Archive member {member.name!r} exceeds per-file size limit ({MAX_MEMBER_BYTES} bytes)"
                    )
                declared_total += member.size
                if declared_total > MAX_TOTAL_EXTRACT_BYTES:
                    raise OpenGAMSError(
                        f"Archive exceeds total extracted size limit ({MAX_TOTAL_EXTRACT_BYTES} bytes)"
                    )
            validated.append((member, parts))

        if not validated:
            raise OpenGAMSError(f"Archive {archive_path.name} contains no extractable files")

        # Strip common GitHub top-level wrapper folder (e.g. MANAGE-WB-4de012a/)
        top_levels = {parts[0] for _, parts in validated}
        has_nested = any(len(parts) > 1 for _, parts in validated)
        strip_prefix = len(top_levels) == 1 and has_nested

        extracted_total = 0
        for member, parts in validated:
            rel_parts = parts[1:] if strip_prefix else parts
            if not rel_parts or _should_skip_relpath(rel_parts):
                continue

            dest = (target_root.joinpath(*rel_parts)).resolve()
            if not dest.is_relative_to(target_root):
                raise OpenGAMSError(
                    f"Archive member escaped extraction root (rejected): {member.name!r}"
                )

            try:
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue

                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(dest, "wb") as out:
                    written = 0
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        extracted_total += len(chunk)
                        if written > MAX_MEMBER_BYTES or extracted_total > MAX_TOTAL_EXTRACT_BYTES:
                            raise OpenGAMSError(
                                f"Archive exceeded extraction byte cap while reading {member.name!r}"
                            )
                        out.write(chunk)
                try:
                    os.chmod(dest, 0o644)
                except OSError:
                    pass
            except OSError as exc:
                raise OpenGAMSError(
                    f"Cannot extract {member.name!r} from the archive: {exc}"
                ) from exc


def _safe_copy_source_dir(source_dir: Path, target_dir: Path) -> None:
    """Safely copy an offline model checkout into ``target_dir`` without following escaping symlinks."""
    src_root = source_dir.resolve()
    dst_root = target_dir.resolve()
    dst_root.mkdir(parents=True, exist_ok=True)

    for dirpath, dirnames, filenames in os.walk(src_root, onerror=raise_unreadable, followlinks=False):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src_root)
        # Prune .git, __pycache__, and bundled Windows JRE directories; reject symlinks
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            low = d.lower()
            if low in (".git", "__pycache__") or low.startswith("jre-"):
                continue
            if (cur / d).is_symlink():
                raise OpenGAMSError(f"Disallowed symlink directory in source_dir: {cur / d}")
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        if rel_dir != Path(".") and _should_skip_relpath(rel_dir.parts):
            continue

        out_dir = dst_root / rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)

        for fname in filenames:
            src_file = cur / fname
            if src_file.is_symlink():
                raise OpenGAMSError(f"Disallowed symlink file in source_dir: {src_file}")
            if src_file.is_file() and is_system_file(src_file):
                continue
            dest_file = (out_dir / fname).resolve()
            if not dest_file.is_relative_to(dst_root):
                raise OpenGAMSError(f"Source file escaped destination root: {src_file}")
            shutil.copy2(src_file, dest_file)


# ---------------------------------------------------------------------------
# Minimal idempotent portability patches
# ---------------------------------------------------------------------------


def _posix_arg(token: str) -> str:
    return token.replace("\\", "/")


def _patch_gms_text(
    text: str,
    *,
    has_shock_files_cap: bool = False,
    has_bridge_file_cap: bool = False,
) -> tuple[str, list[str]]:
    """Apply minimal, idempotent POSIX portability guards to a single ``.gms`` file.

    OpenGAMS 0.4.0+ already handles case-insensitive includes, ``gdxxrw``,
    ``conopt4 -> ipopt``, ``$onDelim``, ``type a > b``, ``lhs.exe``, and nested
    ``gams`` calls natively. Only unguarded Windows-only ``$call copy/del/md``
    shell commands and case-sensitive shell ``$call cp`` paths need POSIX guards.
    """
    lines = text.splitlines(keepends=True)
    if not lines:
        return text, []

    out: list[str] = []
    applied_ids: list[str] = []
    if_stack: list[bool] = []
    prev_was_marker = False

    for line in lines:
        stripped = line.strip()
        low = stripped.lower()

        # Track full $ifthen*/$endif nesting stack so nested conditionals inside a
        # %system.filesys% block never prematurely clear the outer filesys guard.
        if re.match(r"^\$\$?ifthen[ie]?(?:\.\w+)?\b", low):
            if_stack.append(bool(_FILESYS_GUARD_RE.search(stripped)))
            prev_was_marker = False
            out.append(line)
            continue
        if re.match(r"^\$\$?endif(?:\.\w+)?\b", low):
            if if_stack:
                if_stack.pop()
            prev_was_marker = False
            out.append(line)
            continue

        if stripped.startswith(_PATCH_MARKER):
            prev_was_marker = True
            out.append(line)
            continue

        if any(if_stack) or prev_was_marker:
            prev_was_marker = False
            out.append(line)
            continue

        nl = "\n"
        if line.endswith("\r\n"):
            nl = "\r\n"
        elif line.endswith("\n"):
            nl = "\n"
        raw_no_nl = line.rstrip("\r\n")

        # Fix case-sensitive POSIX $call cp paths in upstream 4de012a (shockfiles -> shockFiles, Bridgefile_ -> BridgeFile_)
        if re.match(r"^\s*\$\$?call\b", raw_no_nl, re.IGNORECASE):
            updated = raw_no_nl
            if has_shock_files_cap and "shockfiles" in updated:
                updated = updated.replace("shockfiles", "shockFiles")
            if has_bridge_file_cap and "Bridgefile_" in updated:
                updated = updated.replace("Bridgefile_", "BridgeFile_")
            if "%curDir%\\" in updated:
                updated = updated.replace("%curDir%\\", "%curDir%%system.dirsep%")
            if updated != raw_no_nl:
                raw_no_nl, line = updated, f"{updated}{nl}"
                if "posix-call-case-and-sep" not in applied_ids:
                    applied_ids.append("posix-call-case-and-sep")

        m_quoted = _CALL_QUOTED_COPY_RE.match(raw_no_nl)
        m_copy = m_quoted or _CALL_COPY_RE.match(raw_no_nl)
        if m_copy:
            prefix, src, dst = m_copy.group(1), m_copy.group(2), m_copy.group(3)
            if m_quoted:
                dst = f'"{dst}"'  # the project folder may have spaces in its name
            out.append(f"{_PATCH_MARKER}posix-copy-command]{nl}")
            out.append(f"$iftheni %system.filesys%==UNIX{nl}")
            out.append(f"{prefix}cp {_posix_arg(src)} {_posix_arg(dst)}{nl}")
            out.append(f"$else{nl}")
            out.append(f"{raw_no_nl}{nl}")
            out.append(f"$endif{nl}")
            if "posix-copy-command" not in applied_ids:
                applied_ids.append("posix-copy-command")
            continue

        m_del = _CALL_DEL_RE.match(raw_no_nl)
        if m_del:
            prefix, target = m_del.group(1), m_del.group(2)
            out.append(f"{_PATCH_MARKER}posix-del-command]{nl}")
            out.append(f"$iftheni %system.filesys%==UNIX{nl}")
            out.append(f"{prefix}rm -f {_posix_arg(target)}{nl}")
            out.append(f"$else{nl}")
            out.append(f"{raw_no_nl}{nl}")
            out.append(f"$endif{nl}")
            if "posix-del-command" not in applied_ids:
                applied_ids.append("posix-del-command")
            continue

        m_md = _CALL_MD_RE.match(raw_no_nl)
        if m_md:
            prefix, folder = m_md.group(1), m_md.group(2)
            # Only patch if using Windows-only `md` or backslash path separator
            if re.search(r"\bmd\b", raw_no_nl, re.IGNORECASE) or "\\" in folder:
                out.append(f"{_PATCH_MARKER}posix-md-command]{nl}")
                out.append(f"$iftheni %system.filesys%==UNIX{nl}")
                out.append(f"{prefix}mkdir -p {_posix_arg(folder)}{nl}")
                out.append(f"$else{nl}")
                out.append(f"{raw_no_nl}{nl}")
                out.append(f"$endif{nl}")
                if "posix-md-command" not in applied_ids:
                    applied_ids.append("posix-md-command")
                continue

        out.append(line)

    return "".join(out), applied_ids


def _patch_inc_text(text: str) -> tuple[str, list[str]]:
    """Apply minimal, idempotent portability guards to a single ``.inc`` file.

    Currently guards undeclared ``allMetaItems`` references in upstream MANAGE-WB
    ``inc/output/reportDecl.inc`` with ``$$ifi defined allMetaItems``.
    """
    lines = text.splitlines(keepends=True)
    if not lines:
        return text, []

    out: list[str] = []
    applied_ids: list[str] = []
    for line in lines:
        stripped = line.strip()
        if (
            stripped
            and not stripped.startswith("*")
            and "allMetaItems" in line
            and not re.search(r"\$\$?ifi\b.*defined\s+allMetaItems\b", stripped, re.IGNORECASE)
        ):
            nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            raw_no_nl = line.rstrip("\r\n")
            indent = raw_no_nl[: len(raw_no_nl) - len(raw_no_nl.lstrip())]
            out.append(f"{indent}$$ifi defined allMetaItems {stripped}{nl}")
            if "guard-undeclared-allmetaitems" not in applied_ids:
                applied_ids.append("guard-undeclared-allmetaitems")
            continue
        out.append(line)

    return "".join(out), applied_ids


def _apply_portability_patches(model_dir: Path) -> list[dict[str, Any]]:
    """Apply minimal, idempotent portability patches to ``model_dir`` and return patch records."""
    root = model_dir.resolve()
    records: list[dict[str, Any]] = []
    needs_opt_dir = False

    inc_dir = root / "inc"
    inc_entries = {p.name for p in inc_dir.iterdir()} if inc_dir.is_dir() else set()
    has_shock_files_cap = "shockFiles" in inc_entries and "shockfiles" not in inc_entries

    dat_dir = root / "dat"
    dat_entries = {p.name for p in dat_dir.iterdir()} if dat_dir.is_dir() else set()
    has_bridge_file_cap = any(n.startswith("BridgeFile_") for n in dat_entries) and not any(
        n.startswith("Bridgefile_") for n in dat_entries
    )

    gms_files = sorted(
        (p for p in root.rglob("*") if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".gms"),
        key=lambda p: p.relative_to(root).as_posix(),
    )

    for gms_path in gms_files:
        raw_bytes = gms_path.read_bytes()
        try:
            text = raw_bytes.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = raw_bytes.decode("cp1252", errors="replace")
            encoding = "cp1252"

        if re.search(r"\b(?:optdir|optfile)\b", text, re.IGNORECASE):
            needs_opt_dir = True

        patched_text, patch_ids = _patch_gms_text(
            text,
            has_shock_files_cap=has_shock_files_cap,
            has_bridge_file_cap=has_bridge_file_cap,
        )
        if patch_ids and patched_text != text:
            before_sha = hashlib.sha256(raw_bytes).hexdigest()
            new_bytes = patched_text.encode(encoding, errors="replace")
            after_sha = hashlib.sha256(new_bytes).hexdigest()
            gms_path.write_bytes(new_bytes)
            rel = gms_path.relative_to(root).as_posix()
            for pid in patch_ids:
                records.append(
                    {
                        "id": pid,
                        "file": rel,
                        "description": f"Added POSIX %system.filesys% guard ({pid})",
                        "before_sha256": before_sha,
                        "after_sha256": after_sha,
                    }
                )

    # Also patch known upstream .inc portability issues (e.g., undeclared allMetaItems in reportDecl.inc)
    inc_files = sorted(
        (p for p in root.rglob("*") if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".inc"),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    for inc_path in inc_files:
        raw_bytes = inc_path.read_bytes()
        if b"allMetaItems" not in raw_bytes:
            continue
        try:
            text = raw_bytes.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = raw_bytes.decode("cp1252", errors="replace")
            encoding = "cp1252"
        patched_text, patch_ids = _patch_inc_text(text)
        if patch_ids and patched_text != text:
            before_sha = hashlib.sha256(raw_bytes).hexdigest()
            new_bytes = patched_text.encode(encoding, errors="replace")
            after_sha = hashlib.sha256(new_bytes).hexdigest()
            inc_path.write_bytes(new_bytes)
            rel = inc_path.relative_to(root).as_posix()
            for pid in patch_ids:
                records.append(
                    {
                        "id": pid,
                        "file": rel,
                        "description": "Guarded undeclared allMetaItems symbol with $$ifi defined allMetaItems",
                        "before_sha256": before_sha,
                        "after_sha256": after_sha,
                    }
                )

    opt_dir = root / "opt"
    if needs_opt_dir and not opt_dir.exists():
        opt_dir.mkdir(parents=True, exist_ok=True)
        records.append(
            {
                "id": "ensure-opt-dir",
                "file": "opt/",
                "description": "Created missing solver option directory opt/",
                "before_sha256": None,
                "after_sha256": None,
            }
        )

    return records


def _find_manage_xml(model_dir: Path) -> Optional[Path]:
    """Locate ``gui/manage.xml`` inside ``model_dir`` (case-insensitive)."""
    direct = model_dir / "gui" / "manage.xml"
    if direct.is_file():
        return direct
    for candidate in sorted(model_dir.rglob("*")):
        if candidate.is_file() and not candidate.is_symlink() and candidate.name.lower() == "manage.xml":
            return candidate
    return None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".project_json_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _swap_model_dir(staged_model: Path, project_path: Path, force: bool, metadata: dict[str, Any]) -> None:
    """Replace ``model/`` by ``staged_model`` and write ``project.json``; a failure puts the old ``model/`` back."""
    # The order makes this safe, and each step on model/ is one rename:
    # 1. copy the new model next to model/ (slow; model/ is untouched)
    # 2. move model/ aside
    # 3. check what was moved aside: it may have been edited since the check before the download
    #    (an edit saved after this, through a file that is still open, is not seen)
    # 4. move the new model in and record it in project.json
    # 5. delete the old one, only now that the new one is in place
    model = project_path / "model"
    holder = Path(tempfile.mkdtemp(prefix=".model_backup_", dir=str(project_path)))
    old, new = holder / "old", holder / "new"
    placing = was_visible = False
    try:
        shutil.move(str(staged_model), str(new))
        with suppress(FileNotFoundError):  # a first setup
            os.rename(model, old)
        if not force:
            _refuse_edited_model(old, project_path)
        placing = True
        os.rename(new, model)
        _write_json_atomic(project_path / "project.json", metadata)
    except BaseException:
        if placing:  # before that, model/ is still the user's, also when there is no new one
            try:
                os.lstat(new)
            except FileNotFoundError:  # the new model is in place already
                os.rename(model, new)
                was_visible = True
            except OSError:  # unknown: if it is in place, the next rename fails and nothing is deleted
                pass
        with suppress(FileNotFoundError):  # nothing was moved aside
            os.rename(old, model)  # if this fails, the error names the folder that still has the old model
        if not was_visible:  # otherwise someone may have saved a file in it already: leave it in the holder
            shutil.rmtree(new, ignore_errors=True)
        with suppress(OSError):
            holder.rmdir()  # never rmtree: it must not delete an old model that is still there
        raise
    shutil.rmtree(holder, ignore_errors=True)


def _refuse_edited_model(model: Path, project_path: Path) -> None:
    """Raise if ``model``, the project's ``model/`` or what the swap moved aside, is not as setup left it."""
    name = project_path / "model"
    try:
        mode = os.lstat(model).st_mode
    except (FileNotFoundError, NotADirectoryError):  # any other error does not mean that it is absent
        return
    if not stat.S_ISDIR(mode):
        raise OpenGAMSError(
            f"{name} is a file or a link, not a folder that setup made; setup would delete it. "
            "Move or rename it, or pass --force."
        )
    if not any(model.iterdir()):
        return
    try:
        meta = json.loads((project_path / "project.json").read_text(encoding="utf-8"))
        recorded = meta["manifest_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        recorded = None
    # The manifest leaves .git out
    git = any(".git" in dirnames for _, dirnames, _ in os.walk(model, onerror=raise_unreadable))
    if git or not is_unchanged(model, str(recorded)):
        raise OpenGAMSError(
            f"{name} has files that setup did not write or that changed since"
            f"{' (a .git repository)' if git else ''}; "
            "setup would delete them. Copy what you need elsewhere, then pass --force."
        )


# ---------------------------------------------------------------------------
# Public API: setup_project & load_project
# ---------------------------------------------------------------------------


def _read_git_head_pure_python(git_dir: Path) -> Optional[str]:
    """Resolve HEAD commit SHA from ``git_dir`` purely in Python without invoking ``git``."""
    head_file = git_dir / "HEAD"
    if head_file.is_symlink():
        return None
    try:
        head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not head_text:
        return None
    if head_text.startswith("ref:"):
        ref_name = head_text[4:].strip()
        if not ref_name or ".." in ref_name or ref_name.startswith("/"):
            return None
        ref_file = git_dir / ref_name
        try:
            if not ref_file.is_symlink() and ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                if re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
                    return sha.lower()
        except OSError:
            pass
        packed = git_dir / "packed-refs"
        try:
            if not packed.is_symlink() and packed.is_file():
                for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or s.startswith("^"):
                        continue
                    parts = s.split()
                    if len(parts) >= 2 and parts[1] == ref_name and re.fullmatch(r"[0-9a-fA-F]{40,64}", parts[0]):
                        return parts[0].lower()
        except OSError:
            pass
        return None
    if re.fullmatch(r"[0-9a-fA-F]{40,64}", head_text):
        return head_text.lower()
    return None


def _detect_source_commit(source_dir: Path) -> tuple[str, str, str]:
    """Return ``(short_commit, full_commit, source_mode)`` for a local ``source_dir`` checkout.

    Only inspects git metadata when ``source_dir/.git`` is a direct non-symlink directory
    (never inherits an enclosing parent git repository). Resolves ``HEAD`` purely in Python
    and NEVER invokes ``git`` on an untrusted ``--source-dir`` (eliminating pre-consent
    execution via ``core.fsmonitor``, ``worktreeConfig``, ``commondir``, ``partialClone``,
    filters, or hooks). Because working-tree cleanliness is not checked via ``git``, any
    local git checkout is conservatively recorded as ``<sha>-dirty`` / ``local-source-dirty``.
    """
    dot_git = source_dir / ".git"
    if not dot_git.exists() or dot_git.is_symlink() or not dot_git.is_dir():
        return "local-source", "local-source", "source_dir"

    full_sha = _read_git_head_pure_python(dot_git)
    if not full_sha:
        return "local-source", "local-source", "source_dir"
    short_sha = full_sha[:7]
    return f"{short_sha}-dirty", f"{full_sha}-dirty", "local-source-dirty"


def setup_project(
    project_dir: str | Path,
    *,
    archive_path: Optional[str | Path] = None,
    source_dir: Optional[str | Path] = None,
    verify_sha256: bool = True,
    expected_sha256: Optional[str] = None,
    skip_preflight: bool = False,
    preflight_fn: Optional[Callable[..., Any]] = None,
    country: Optional[str] = None,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    scenarios: Optional[Sequence[str]] = None,
    solver: Optional[str] = None,
    force: bool = False,
) -> ProjectConfig:
    """Initialize a pinned MANAGE-WB project directory cleanly and idempotently.

    Preflight checks, archive SHA-256 verification, and safe tar extraction all run
    BEFORE creating or modifying any files in ``project_dir``.

    ``country``, ``start_year``, ``end_year``, ``scenarios`` and ``solver`` go into a new ``manage.toml`` (default: GHA,
    2015 to 2050, none and numtest, ipopt). An existing one is kept, so a different value here is an error.
    """
    if archive_path is not None and source_dir is not None:
        raise OpenGAMSError("Specify at most one of archive_path or source_dir, not both")

    project_path = Path(project_dir).resolve()
    if project_path.exists() and not project_path.is_dir():
        raise OpenGAMSError(f"Project path exists and is not a directory: {project_path}")

    # Validate default settings up front (zero disk mutation on invalid arguments)
    chosen: dict[str, Any] = {
        "country": country, "start_year": start_year, "end_year": end_year,
        "scenarios": None if scenarios is None else tuple(scenarios), "solver": solver, "qcp_solver": solver,
    }
    chosen = {name: value for name, value in chosen.items() if value is not None}
    default_settings = ManageSettings(**chosen)
    if (project_path / "manage.toml").is_file():
        kept = read_manage_toml(project_path / "manage.toml")
        for name in chosen:
            if name != "qcp_solver" and getattr(kept, name) != getattr(default_settings, name):
                raise OpenGAMSError(
                    f"{project_path / 'manage.toml'} says {name} = {getattr(kept, name)!r}, and setup keeps this file. "
                    f"Change {name} there, or leave it out here."
                )

    if archive_path is not None:
        arch = Path(archive_path)
        if not arch.is_file():
            raise OpenGAMSError(f"Archive file not found: {arch}")
    if source_dir is not None:
        src = Path(source_dir)
        if not src.is_dir():
            raise OpenGAMSError(f"Source directory not found: {src}")

    # A refresh replaces model/, which users edit (shock files, run.gms): check before the long download
    if not force:
        _refuse_edited_model(project_path / "model", project_path)

    # 1. Fail-fast preflight check BEFORE creating or modifying any files in project_dir
    if not skip_preflight:
        _run_preflight(project_path, preflight_fn=preflight_fn)

    # 2. Stage model in an isolated temporary directory so failures never pollute project_dir
    with tempfile.TemporaryDirectory(prefix="opengams-manage-stage-") as stage_root_str:
        stage_root = Path(stage_root_str)
        staged_model = stage_root / "model"
        staged_model.mkdir(parents=True, exist_ok=True)

        actual_archive_sha256: Optional[str] = None
        recorded_commit = PINNED_COMMIT
        recorded_commit_full = PINNED_COMMIT_FULL
        recorded_archive_url: Optional[str] = PINNED_ARCHIVE_URL
        if source_dir is not None:
            recorded_commit, recorded_commit_full, source_mode = _detect_source_commit(Path(source_dir))
            recorded_archive_url = None
            _safe_copy_source_dir(Path(source_dir), staged_model)
            if compute_manifest_sha256(staged_model) == PINNED_FILES_SHA256:
                recorded_commit, recorded_commit_full, source_mode = PINNED_COMMIT, PINNED_COMMIT_FULL, "source_dir"
        else:
            if archive_path is not None:
                source_mode = "archive"
                tarball = Path(archive_path)
            else:
                source_mode = "download"
                tarball = stage_root / f"manage-wb-{PINNED_COMMIT}.tar.gz"
                _download_archive(PINNED_ARCHIVE_URL, tarball)

            if verify_sha256:
                digest = expected_sha256 if expected_sha256 is not None else PINNED_ARCHIVE_SHA256
                actual_archive_sha256 = _verify_archive_sha256(tarball, digest)
            else:
                actual_archive_sha256 = sha256_file(tarball)
                if source_mode == "archive" and actual_archive_sha256 != PINNED_ARCHIVE_SHA256:
                    recorded_commit = "custom-archive"
                    recorded_commit_full = "custom-archive"
                    recorded_archive_url = None

            _safe_extract_tarball(tarball, staged_model)

        # 3. Apply minimal idempotent portability patches & verify manifest + XML
        applied_patches = _apply_portability_patches(staged_model)
        manifest_files = collect_manifest_files(staged_model)
        manifest_sha256 = compute_manifest_sha256(staged_model)

        # Validate gui/manage.xml if present before touching project_dir
        xml_path = _find_manage_xml(staged_model)
        if xml_path is not None:
            parse_manage_xml(xml_path)

        # 4. Everything verified — now create/update project layout atomically
        project_path.mkdir(parents=True, exist_ok=True)
        (project_path / "runs").mkdir(exist_ok=True)
        (project_path / "inputs").mkdir(exist_ok=True)

        project_json_path = project_path / "project.json"
        now_iso = _utc_now_iso()
        created_at = now_iso
        if project_json_path.is_file():
            try:
                existing_meta = json.loads(project_json_path.read_text(encoding="utf-8"))
                if isinstance(existing_meta, dict) and isinstance(existing_meta.get("created_at"), str):
                    created_at = existing_meta["created_at"]
            except (OSError, json.JSONDecodeError):
                pass

        metadata: dict[str, Any] = {
            "schema_version": PROJECT_SCHEMA_VERSION,
            "disclaimer": PROJECT_DISCLAIMER,
            "upstream_repo": UPSTREAM_REPO,
            "pinned_commit": recorded_commit,
            "pinned_commit_full": recorded_commit_full,
            "archive_url": recorded_archive_url,
            "archive_sha256": actual_archive_sha256,
            "source_mode": source_mode,
            "manifest_sha256": manifest_sha256,
            "manifest_file_count": len(manifest_files),
            "applied_patches": applied_patches,
            "native_capabilities": list(NATIVE_OPENGAMS_CAPABILITIES),
            "created_at": created_at,
            "updated_at": now_iso,
        }
        _swap_model_dir(staged_model, project_path, force, metadata)

        toml_path = project_path / "manage.toml"
        if not toml_path.exists():
            write_manage_toml(toml_path, default_settings)

    return load_project(project_path)


def load_project(project_dir: str | Path) -> ProjectConfig:
    """Load an initialized OpenGAMS MANAGE-WB project from ``project_dir``."""
    project_path = Path(project_dir).resolve()
    if not project_path.is_dir():
        raise OpenGAMSError(f"Project directory does not exist: {project_path}")

    project_json_path = project_path / "project.json"
    if not project_json_path.is_file():
        raise OpenGAMSError(
            f"Not an initialized OpenGAMS manage project (missing project.json): {project_path}"
        )

    try:
        meta = json.loads(project_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OpenGAMSError(f"Invalid project.json in {project_path}: {exc}") from exc

    if not isinstance(meta, dict):
        raise OpenGAMSError(f"Invalid project.json in {project_path}: expected JSON object")

    for required_key in ("upstream_repo", "pinned_commit", "manifest_sha256"):
        if not isinstance(meta.get(required_key), str) or not meta[required_key].strip():
            raise OpenGAMSError(f"project.json is missing required field {required_key!r}")

    model_dir = project_path / "model"
    if not model_dir.is_dir():
        raise OpenGAMSError(f"Project model directory is missing: {model_dir}")

    toml_path = project_path / "manage.toml"
    settings = read_manage_toml(toml_path) if toml_path.is_file() else ManageSettings()

    xml_path = _find_manage_xml(model_dir)
    xml_schema = parse_manage_xml(xml_path) if xml_path is not None else None

    return ProjectConfig(
        project_dir=project_path,
        model_dir=model_dir,
        runs_dir=project_path / "runs",
        inputs_dir=project_path / "inputs",
        upstream_repo=meta["upstream_repo"],
        pinned_commit=meta["pinned_commit"],
        pinned_commit_full=str(meta.get("pinned_commit_full") or meta["pinned_commit"]),
        archive_sha256=meta.get("archive_sha256"),
        manifest_sha256=meta["manifest_sha256"],
        manifest_file_count=int(meta.get("manifest_file_count", 0)),
        applied_patches=list(meta.get("applied_patches") or []),
        native_capabilities=list(meta.get("native_capabilities") or NATIVE_OPENGAMS_CAPABILITIES),
        created_at=str(meta.get("created_at") or ""),
        updated_at=str(meta.get("updated_at") or ""),
        source_mode=str(meta.get("source_mode") or "download"),
        settings=settings,
        xml_schema=xml_schema,
    )
