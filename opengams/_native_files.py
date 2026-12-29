"""Private regular-file workspace for one speculative native run."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.digest()


def entries(root):
    # Unlike Path.rglob, propagate directory read errors. Never descend
    # through links, including Windows directory junctions.
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            if (
                getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise OSError(f"cannot stage reparse point {path.name}")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(f"cannot stage link or special file {path.name}")
            yield path, info


def snapshot(root, stage):
    """Copy inputs, never hard-link them. Decline unbounded or special trees."""
    before = {}
    total = 0
    if stage.is_relative_to(root):
        raise OSError("temporary directory inside model tree")
    for count, (path, info) in enumerate(entries(root), 1):
        rel = path.relative_to(root)
        total += info.st_size
        if count > 10000 or total > 512 * 1024**2:
            raise OSError("model directory too large to stage")
        if stat.S_ISDIR(info.st_mode):
            (stage / rel).mkdir()
        else:
            shutil.copy2(path, stage / rel)
            before[rel] = digest(stage / rel)
    return before


def sibling(source, parent, cleanup):
    fd, name = tempfile.mkstemp(dir=parent)
    os.close(fd)
    tmp = Path(name)
    cleanup.callback(tmp.unlink, missing_ok=True)
    shutil.copy2(source, tmp)
    return tmp


def publish(root, stage, before):
    """Prepare complete siblings first, then replace, rolling back on failure."""
    with ExitStack() as dirs, ExitStack() as cleanup, ExitStack() as rollback:
        replacements = []
        for path, info in entries(stage):
            rel = path.relative_to(stage)
            if stat.S_ISDIR(info.st_mode) or digest(path) == before.get(rel):
                continue
            dest = root / rel
            if dest.resolve() != dest or (
                digest(dest) if dest.exists() else None
            ) != before.get(rel):
                raise OSError(f"output changed during execution: {rel}")
            for parent in reversed(dest.parents):
                if not parent.exists():
                    parent.mkdir()
                    dirs.callback(parent.rmdir)

            new = sibling(path, dest.parent, cleanup)
            old = sibling(dest, dest.parent, cleanup) if dest.exists() else None
            replacements.append((dest, new, old))
        for dest, new, old in replacements:
            os.replace(new, dest)
            if old is None:
                rollback.callback(dest.unlink)
            else:
                rollback.callback(os.replace, old, dest)
        rollback.pop_all()
        dirs.pop_all()
