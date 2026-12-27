"""Pinned execution consent and manifest integrity checks for ``opengams manage``.

Before running a model with ``allow_exec=True`` (which permits ``$call``, external
``execute``, and embedded Python code), OpenGAMS requires explicit user consent tied
to the exact ``(pinned_commit, manifest_sha256)`` of the model files on disk.

If any model file (``.gms`` or ``.xml``) is modified after consent is recorded, the
manifest hash changes and the stored trust record is automatically revoked so the user
must review and re-approve execution.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

from opengams.errors import OpenGAMSError

TRUST_FILENAME = ".opengams-trust.json"
MANIFEST_EXTENSIONS: Optional[tuple[str, ...]] = None  # None = all regular files under model_dir
_IGNORED_DIRS = frozenset({".git", "__pycache__"})

# Patterns for execution-capable GAMS constructs (excluding pure data I/O like execute_load/unload)
_EXEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("$call", re.compile(r"(?:^|\s)\$\$?(?:hidden)?call(?:\.[a-z0-9_]+)?\b(.*)$", re.IGNORECASE)),
    (
        "embeddedCode",
        re.compile(r"(?:^|\s)(?:\$\$?onEmbeddedCodeS?|embeddedCode|continueEmbeddedCode)\b(.*)$", re.IGNORECASE),
    ),
    (
        "execute",
        re.compile(r"(?:^|\s)execute(?:\.(?:sync|async|checkerrorlevel))?\s+['\"](.+)$", re.IGNORECASE),
    ),
    (
        "put_utility",
        re.compile(r"\bput_utility\s+['\"](?:shell|exec)['\"](.*)$", re.IGNORECASE),
    ),
)


class TrustError(OpenGAMSError):
    """Raised when model execution consent is missing, denied, or invalidated."""


@dataclass
class TrustRecord:
    """Persisted user consent bound to one exact pinned commit and manifest hash."""

    pinned_commit: str
    manifest_sha256: str
    trusted_at: str
    method: str = "explicit"
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "pinned_commit": self.pinned_commit,
            "manifest_sha256": self.manifest_sha256,
            "trusted_at": self.trusted_at,
            "method": self.method,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrustRecord:
        pinned_commit = str(data.get("pinned_commit") or "").strip()
        manifest_sha256 = str(data.get("manifest_sha256") or "").strip()
        trusted_at = str(data.get("trusted_at") or "").strip()
        if not pinned_commit or not manifest_sha256:
            raise TrustError("Malformed trust record: missing pinned_commit or manifest_sha256")
        return cls(
            pinned_commit=pinned_commit,
            manifest_sha256=manifest_sha256,
            trusted_at=trusted_at,
            method=str(data.get("method") or "explicit"),
            summary=str(data.get("summary") or ""),
        )


@dataclass
class TrustStatus:
    """Result of checking whether the current model files match recorded consent."""

    trusted: bool
    pinned_commit: str
    manifest_sha256: str
    stored_commit: Optional[str] = None
    stored_manifest_sha256: Optional[str] = None
    revoked: bool = False
    reason: str = ""
    exec_directives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trusted": self.trusted,
            "pinned_commit": self.pinned_commit,
            "manifest_sha256": self.manifest_sha256,
            "stored_commit": self.stored_commit,
            "stored_manifest_sha256": self.stored_manifest_sha256,
            "revoked": self.revoked,
            "reason": self.reason,
            "exec_directives": list(self.exec_directives),
        }


@dataclass
class TrustPrompt:
    """Structured prompt payload passed to consent callbacks or rendered in a TTY."""

    project_dir: Path
    pinned_commit: str
    manifest_sha256: str
    expected_manifest_sha256: Optional[str]
    modified_since_setup: bool
    revoked: bool
    reason: str
    exec_directives: list[str]
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_dir": str(self.project_dir),
            "pinned_commit": self.pinned_commit,
            "manifest_sha256": self.manifest_sha256,
            "expected_manifest_sha256": self.expected_manifest_sha256,
            "modified_since_setup": self.modified_since_setup,
            "revoked": self.revoked,
            "reason": self.reason,
            "exec_directives": list(self.exec_directives),
            "message": self.message,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def raise_unreadable(exc: OSError) -> None:
    """``onerror`` for ``os.walk``, which otherwise skips a folder it cannot read."""
    raise TrustError(f"Cannot read every file: {exc}") from exc


def is_system_file(path: Path) -> bool:
    """Files that macOS and Windows leave in any folder. Checksums skip them, so no run may ever see them."""
    name = path.name.lower()
    if name.startswith("._"):  # also a name that people use, so the content decides
        with path.open("rb") as stream:
            return stream.read(4) == b"\x00\x05\x16\x07"
    return name in {".ds_store", "thumbs.db", "desktop.ini"}


def _iter_manifest_files(
    model_dir: Path,
    extensions: Optional[Sequence[str]] = MANIFEST_EXTENSIONS,
    system_files: bool = False,
) -> list[tuple[str, Path]]:
    """Return sorted ``(posix_relpath, resolved_path)`` for all regular files in ``model_dir``.

    Excludes ``.git`` and ``__pycache__`` directories and rejects any symlinked file or
    directory so manifest hashes cannot be bypassed via symlinks or included ``.inc``/``.py`` files.
    """
    root = model_dir.resolve()
    if not root.is_dir():
        raise TrustError(f"Model directory does not exist: {model_dir}")
    ext_set = (
        {e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions}
        if extensions is not None
        else None
    )
    collected: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(root, onerror=raise_unreadable, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _IGNORED_DIRS:
                continue
            dpath = current / dname
            if dpath.is_symlink():
                raise TrustError(f"Refusing to hash symlinked directory in manifest: {dpath}")
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            candidate = current / name
            if candidate.is_symlink():
                raise TrustError(f"Refusing to hash symlinked model file in manifest: {candidate}")
            if ext_set is not None and candidate.suffix.lower() not in ext_set:
                continue
            if not candidate.is_file() or (not system_files and is_system_file(candidate)):
                continue
            rel = candidate.relative_to(root).as_posix()
            collected.append((rel, candidate))

    collected.sort(key=lambda item: item[0])
    return collected


def compute_manifest_sha256(
    model_dir: Union[Path, str],
    *,
    extensions: Optional[Sequence[str]] = MANIFEST_EXTENSIONS,
    system_files: bool = False,
) -> str:
    """Compute a deterministic SHA-256 digest over all regular files under ``model_dir``.

    Matches the canonical length-framed format used by ``opengams.manage.setup.compute_manifest_sha256``:
    hashes every regular file (excluding ``.git/``, ``__pycache__/`` and system files) so modifying any
    ``.gms``, ``.inc``, ``.xml``, ``.py``, or option file invalidates recorded trust.
    """
    return read_manifests(model_dir, extensions=extensions, system_files=system_files)[0][-1]


def read_manifests(
    model_dir: Union[Path, str], *, extensions: Optional[Sequence[str]] = MANIFEST_EXTENSIONS, system_files: bool = False,
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    """``digest_files`` of the files of a model."""
    return digest_files(_iter_manifest_files(Path(model_dir), extensions=extensions, system_files=system_files), system_files)


def digest_files(paths: Sequence[tuple[str, Path]], system_files: bool) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    """The digest of the files, with ``system_files`` also the one of OpenGAMS 0.4.1, which counted them, and the entry of
    each file for the provenance. All come from one reading, so they are of the same state."""
    hashers = [hashlib.sha256() for _ in range(1 + system_files)]
    files: dict[str, dict[str, Any]] = {}
    for rel_posix, path in paths:
        rel = rel_posix.encode("utf-8")
        data = path.read_bytes()
        framed = f"{len(rel)}:".encode("ascii") + rel + b"\0" + f"{len(data)}:".encode("ascii") + data + b"\n"
        of_system = system_files and is_system_file(path)
        if not of_system:
            files[rel_posix] = {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
        for hasher in hashers[of_system:]:
            hasher.update(framed)
    return tuple(hasher.hexdigest() for hasher in hashers), files


def is_unchanged(model_dir: Union[Path, str], recorded: str) -> bool:
    """Whether ``recorded`` is the digest of the model files. OpenGAMS 0.4.1 also counted the files of the system."""
    return any(hmac.compare_digest(recorded, compute_manifest_sha256(model_dir, system_files=old)) for old in (False, True))


def scan_exec_directives(model_dir: Union[Path, str], *, max_items: int = 40) -> list[str]:
    """Scan ``.gms``, ``.inc``, and ``.py`` files in ``model_dir`` for exec-capable code."""
    root = Path(model_dir)
    if not root.is_dir():
        return []
    findings: list[str] = []
    files = _iter_manifest_files(root, extensions=(".gms", ".inc", ".py"))
    for rel_posix, path in files:
        if path.suffix.lower() == ".py":
            findings.append(f"{rel_posix}: embedded/helper Python script")
            if len(findings) >= max_items:
                return findings
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or raw_line.startswith("*"):
                continue
            for _, pattern in _EXEC_PATTERNS:
                if pattern.search(raw_line):
                    snippet = stripped if len(stripped) <= 120 else stripped[:117] + "..."
                    findings.append(f"{rel_posix}:{lineno}: {snippet}")
                    break
            if len(findings) >= max_items:
                return findings
    return findings


def trust_file_path(project_dir: Union[Path, str]) -> Path:
    return Path(project_dir).resolve() / TRUST_FILENAME


def load_trust_record(project_dir: Union[Path, str]) -> Optional[TrustRecord]:
    """Load the persisted trust record from ``project_dir/.opengams-trust.json``, if present and valid."""
    path = trust_file_path(project_dir)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    try:
        return TrustRecord.from_dict(payload)
    except TrustError:
        return None


def record_trust(
    project_dir: Union[Path, str],
    *,
    pinned_commit: str,
    manifest_sha256: str,
    method: str = "explicit",
    summary: str = "",
) -> TrustRecord:
    """Persist user consent for ``(pinned_commit, manifest_sha256)`` atomically."""
    proj = Path(project_dir).resolve()
    if not proj.is_dir():
        raise TrustError(f"Project directory does not exist: {project_dir}")
    commit_clean = str(pinned_commit).strip()
    hash_clean = str(manifest_sha256).strip()
    if not commit_clean or not hash_clean:
        raise TrustError("Cannot record trust without both pinned_commit and manifest_sha256")
    record = TrustRecord(
        pinned_commit=commit_clean,
        manifest_sha256=hash_clean,
        trusted_at=_utc_now_iso(),
        method=str(method or "explicit"),
        summary=str(summary or ""),
    )
    target = proj / TRUST_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=".opengams-trust-", suffix=".tmp", dir=str(proj))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record.to_dict(), handle, indent=2, sort_keys=True)
            handle.write("\n")
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return record


def revoke_trust(project_dir: Union[Path, str]) -> bool:
    """Remove any stored trust record in ``project_dir``."""
    path = trust_file_path(project_dir)
    if path.exists():
        path.unlink()
        return True
    return False


def is_trusted(
    project_dir: Union[Path, str],
    *,
    pinned_commit: str,
    manifest_sha256: str,
) -> bool:
    """Return True iff stored consent matches both ``pinned_commit`` and ``manifest_sha256``."""
    commit_clean = str(pinned_commit).strip()
    hash_clean = str(manifest_sha256).strip()
    if not commit_clean or not hash_clean:
        return False
    rec = load_trust_record(project_dir)
    if rec is None:
        return False
    return (
        hmac.compare_digest(rec.pinned_commit, commit_clean)
        and hmac.compare_digest(rec.manifest_sha256, hash_clean)
    )


def check_trust(
    project_dir: Union[Path, str],
    *,
    pinned_commit: str,
    manifest_sha256: Optional[str] = None,
    model_dir: Optional[Union[Path, str]] = None,
    auto_revoke: bool = True,
) -> TrustStatus:
    """Verify trust against live model files on disk, revoking stale consent on hash mismatch."""
    proj = Path(project_dir).resolve()
    commit_clean = str(pinned_commit).strip()
    resolved_model_dir: Optional[Path] = None
    if model_dir is not None:
        resolved_model_dir = Path(model_dir).resolve()
    elif (proj / "model").is_dir():
        resolved_model_dir = (proj / "model").resolve()

    if resolved_model_dir is not None and resolved_model_dir.is_dir():
        digests = read_manifests(resolved_model_dir, system_files=True)[0]
        directives = scan_exec_directives(resolved_model_dir)
    else:
        digests = (str(manifest_sha256 or "").strip(),)
        directives = []
    live_hash = digests[0]

    expected_hash = str(manifest_sha256).strip() if manifest_sha256 else None
    stored = load_trust_record(proj)
    stored_commit = stored.pinned_commit if stored else None
    stored_hash = stored.manifest_sha256 if stored else None

    if not commit_clean or not live_hash:
        return TrustStatus(
            trusted=False,
            pinned_commit=commit_clean,
            manifest_sha256=live_hash,
            stored_commit=stored_commit,
            stored_manifest_sha256=stored_hash,
            revoked=False,
            reason="Missing pinned commit or model manifest hash.",
            exec_directives=directives,
        )

    if stored is None:
        reason = "Model execution has not been approved for this project yet."
        if expected_hash and not hmac.compare_digest(expected_hash, live_hash):
            reason = (
                "Model files on disk differ from the manifest recorded at setup, "
                "and no consent is recorded for the current files."
            )
        return TrustStatus(
            trusted=False,
            pinned_commit=commit_clean,
            manifest_sha256=live_hash,
            stored_commit=None,
            stored_manifest_sha256=None,
            revoked=False,
            reason=reason,
            exec_directives=directives,
        )

    commit_matches = hmac.compare_digest(stored.pinned_commit, commit_clean)
    hash_matches = any(hmac.compare_digest(stored.manifest_sha256, digest) for digest in digests)

    if commit_matches and hash_matches:
        return TrustStatus(
            trusted=True,
            pinned_commit=commit_clean,
            manifest_sha256=live_hash,
            stored_commit=stored_commit,
            stored_manifest_sha256=stored_hash,
            revoked=False,
            reason="Execution consent verified for pinned commit and manifest hash.",
            exec_directives=directives,
        )

    revoked = False
    if auto_revoke:
        revoked = revoke_trust(proj)

    if not hash_matches:
        reason = (
            "Model files changed since consent was recorded "
            f"(stored {stored.manifest_sha256[:12]} != live {live_hash[:12]}). "
            "Stored trust was automatically revoked; re-approval is required."
        )
    else:
        reason = (
            "Pinned commit changed since consent was recorded "
            f"(stored {stored.pinned_commit} != current {commit_clean}). "
            "Stored trust was automatically revoked; re-approval is required."
        )

    return TrustStatus(
        trusted=False,
        pinned_commit=commit_clean,
        manifest_sha256=live_hash,
        stored_commit=stored_commit,
        stored_manifest_sha256=stored_hash,
        revoked=revoked,
        reason=reason,
        exec_directives=directives,
    )


def _format_trust_message(
    *,
    project_dir: Path,
    pinned_commit: str,
    live_hash: str,
    expected_hash: Optional[str],
    modified_since_setup: bool,
    revoked: bool,
    reason: str,
    exec_directives: Sequence[str],
) -> str:
    lines = [
        "Execution consent required before running pinned model with allow_exec=True.",
        f"  Project:          {project_dir}",
        f"  Pinned commit:    {pinned_commit}",
        f"  Manifest SHA-256: {live_hash}",
    ]
    if modified_since_setup and expected_hash:
        lines.append(f"  Setup SHA-256:    {expected_hash} (WARNING: local model files differ from setup)")
    if revoked:
        lines.append(f"  Notice:           {reason}")
    if exec_directives:
        lines.append("  External commands / embedded code detected in model files:")
        for item in exec_directives[:12]:
            lines.append(f"    - {item}")
        if len(exec_directives) > 12:
            lines.append(f"    ... and {len(exec_directives) - 12} more")
    else:
        lines.append(
            "  External execution: allow_exec=True enables $call, execute, and embedded Python "
            "needed for data/Excel bridges (gdxxrw)."
        )
    lines.append(
        "  Consent is stored only for this exact (pinned_commit, manifest_sha256) and is "
        "automatically revoked if any model file changes."
    )
    return "\n".join(lines)


def ensure_trusted(
    project_dir: Union[Path, str],
    *,
    pinned_commit: str,
    model_dir: Union[Path, str],
    expected_manifest_sha256: Optional[str] = None,
    trust_model: bool = False,
    trust_callback: Optional[Callable[[TrustPrompt], bool]] = None,
    interactive: Optional[bool] = None,
) -> TrustRecord:
    """Ensure consent is recorded for the current model files, prompting once if needed.

    Raises :class:`TrustError` if consent is denied or cannot be obtained non-interactively.
    """
    proj = Path(project_dir).resolve()
    mdir = Path(model_dir).resolve()
    status = check_trust(
        proj,
        pinned_commit=pinned_commit,
        manifest_sha256=expected_manifest_sha256,
        model_dir=mdir,
        auto_revoke=True,
    )
    if status.trusted:
        rec = load_trust_record(proj)
        assert rec is not None
        if rec.manifest_sha256 != status.manifest_sha256:  # the digest of 0.4.1, with files of the system
            rec = record_trust(proj, pinned_commit=pinned_commit, manifest_sha256=status.manifest_sha256,
                               method=rec.method, summary=rec.summary)
        return rec

    live_hash = status.manifest_sha256
    modified_since_setup = bool(
        expected_manifest_sha256
        and live_hash
        and not is_unchanged(mdir, str(expected_manifest_sha256).strip())
    )
    message = _format_trust_message(
        project_dir=proj,
        pinned_commit=pinned_commit,
        live_hash=live_hash,
        expected_hash=expected_manifest_sha256,
        modified_since_setup=modified_since_setup,
        revoked=status.revoked,
        reason=status.reason,
        exec_directives=status.exec_directives,
    )
    prompt = TrustPrompt(
        project_dir=proj,
        pinned_commit=pinned_commit,
        manifest_sha256=live_hash,
        expected_manifest_sha256=expected_manifest_sha256,
        modified_since_setup=modified_since_setup,
        revoked=status.revoked,
        reason=status.reason,
        exec_directives=list(status.exec_directives),
        message=message,
    )
    summary = f"{len(status.exec_directives)} exec directive(s) scanned"

    if trust_model:
        return record_trust(
            proj,
            pinned_commit=pinned_commit,
            manifest_sha256=live_hash,
            method="flag",
            summary=summary,
        )

    if trust_callback is not None:
        approved = bool(trust_callback(prompt))
        if not approved:
            raise TrustError(
                f"Execution consent declined for commit {pinned_commit} (manifest {live_hash[:12]})."
            )
        return record_trust(
            proj,
            pinned_commit=pinned_commit,
            manifest_sha256=live_hash,
            method="callback",
            summary=summary,
        )

    # A service can have no input at all, or a closed one.
    has_terminal = sys.stdin is not None and not sys.stdin.closed and sys.stdin.isatty()
    can_prompt = has_terminal if interactive is None else bool(interactive)
    if can_prompt:
        print(message, file=sys.stderr)
        try:
            answer = input("Approve running this pinned model with allow_exec=True? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer in {"y", "yes"}:
            return record_trust(
                proj,
                pinned_commit=pinned_commit,
                manifest_sha256=live_hash,
                method="tty",
                summary=summary,
            )
        raise TrustError(
            f"Execution consent declined for commit {pinned_commit} (manifest {live_hash[:12]})."
        )

    raise TrustError(
        f"{message}\n\n"
        "Non-interactive session: cannot prompt for execution consent. "
        "Review the model files and re-run with --trust-model (or approve via the consent callback / UI)."
    )
