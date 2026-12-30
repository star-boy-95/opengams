"""Identify a clean reference even when git archive left no .git directory."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEGACY = "719404a00b23b520e187b5623aad65b78e10cf5a"

# Fingerprint the package and the inputs used by the parity harness. A version
# string alone cannot distinguish the release from later changes on main.
PINS = {
    LEGACY: (
        "0.6.3",
        "53f5fde010ae16a7e758372244c23dc8d41097bfb6cc124353f4c777b8bcbbcb",
    ),
    "e1f53d87131b88a6db6384d908374cb92a835780": (
        "0.6.4",
        "0eb5435c7cfc31ede03292544b8b408892eb46eea5bb61f214219288ab620b6b",
    ),
    "3f6d686272aa240392e94033d2ea30a40b5c6b1d": (
        "0.7.0",
        "727877093956fe797cfc45a88d2e34f97f30b245269b9b210f99286f183acc6d",
    ),
    "0e34ef8603e8874ddc4a380ac5e3a496e63cd914": (
        "0.7.2",
        "e3ad645533ca94a989a5839bd078d92085758538ea7422a117e7b9553b69bc62",
    ),
    "a0c8d555a3b338183303c2e3cc7fa6d1b69ff7f3": (
        "0.7.3",
        "21d078dc3f8d3e9bf59a7e8ce202fe111212631c2695f414120abc1794ad6e9a",
    ),
}


def fingerprint(root):
    files = [root / "scripts/corpus_sweep.py"]
    for folder in ("opengams", "tests", "docs/tutorials"):
        files.extend(
            p
            for p in (root / folder).rglob("*")
            if "__pycache__" not in p.parts and p.is_file()
        )
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


@dataclass(frozen=True)
class Reference:
    root: Path
    commit: str
    version: str

    def load(self):
        sys.path.insert(0, str(self.root))
        # Since 0.8.0 the package runs the Rust engine if it can.
        os.environ["OPENGAMS_BACKEND"] = "python"
        import opengams

        if (
            Path(opengams.__file__).resolve().parent != self.root / "opengams"
            or opengams.__version__ != self.version
        ):
            raise RuntimeError(f"Expected OpenGAMS {self.version} from {self.root}")
        return opengams

    def check_recording(self, recording):
        marker = recording / "reference.json"
        if not marker.exists() and self.commit == LEGACY:
            return
        if not marker.is_file() or json.loads(marker.read_text()) != {
            "commit": self.commit,
            "version": self.version,
        }:
            raise ValueError("Different or missing MANAGE reference pin")

    def check_cache(self, work):
        """Only 0.6.3 predates the marker. Never relabel an unmarked old cache."""
        oracle = work / "oracle"
        oracle.mkdir(parents=True, exist_ok=True)
        marker = oracle / "reference.json"
        identity = {"commit": self.commit, "version": self.version}
        if not marker.exists():
            if self.commit != LEGACY and (
                any(oracle.glob("*.gz")) or any(work.glob("*.jsonl"))
            ):
                raise ValueError(
                    "Unpinned observations, use a separate --work directory"
                )
            try:
                with marker.open("x") as stream:
                    json.dump(identity, stream)
            except FileExistsError:
                pass
        if json.loads(marker.read_text()) != identity:
            raise ValueError("Different reference pin, use a separate --work directory")


def identify(root, expected=None):
    root = root.resolve()
    try:
        digest = fingerprint(root)
    except OSError as exc:
        raise ValueError(f"Cannot read reference at {root}: {exc}") from exc
    for commit, (version, known) in PINS.items():
        if known == digest and (expected is None or expected == commit):
            return Reference(root, commit, version)
    raise ValueError(
        f"Expected a clean git archive of {expected or 'a pinned reference'} at {root}"
    )


def selected():
    root = os.environ.get("OPENGAMS_REFERENCE_ROOT")
    expected = os.environ.get("OPENGAMS_REFERENCE_COMMIT", None if root else LEGACY)
    return identify(Path(root) if root else ROOT, expected)
