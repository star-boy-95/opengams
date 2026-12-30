"""Semantic comparisons of generated files, with exact byte equality as a fast path.

The content store belongs to the private replay directory. A missing blob
can never turn a hash discrepancy into a match. Only changed outputs are
kept, never arbitrary inputs.
"""

from __future__ import annotations

import hashlib
import math
import re
import zipfile
from pathlib import Path
from tempfile import NamedTemporaryFile

MAX_FILE = 256 << 20
TOKEN = re.compile(
    r"""(?<![\w.'"])([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)(?![\w.'"])"""
)

WRITTEN = re.compile(
    rb"(<dcterms:(?:created|modified)\b[^<>]*>)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z"
)


def retain(work, root, files):
    if not files:
        return
    cache = work / "output-cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.is_symlink() or cache.stat().st_mode & 0o077:
        raise ValueError("Use a private output cache with mode 0700")
    for name, digest in files.items():
        if digest is None or (cache / digest).exists():
            continue
        path = root / name
        if (
            path.is_symlink()
            or root not in path.resolve().parents
            or path.stat().st_size > MAX_FILE
        ):
            continue
        contents = path.read_bytes()
        if hashlib.sha256(contents).hexdigest() != digest:
            raise ValueError("Output changed after hashing")
        with NamedTemporaryFile(dir=cache, delete=False) as tmp:
            tmp.write(contents)
        Path(tmp.name).replace(cache / digest)


def _path(work, digest):
    if not digest or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    path = work / "output-cache" / digest
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_FILE:
        return None
    with path.open("rb") as stream:
        return (
            path
            if hashlib.file_digest(stream, "sha256").hexdigest() == digest
            else None
        )


def _text(left, right, close):
    # Work in lockstep. Whitespace, separators, labels and record order
    # are part of the output. Do not recast integer identifiers as reals.
    i = j = 0
    for a, b in zip(TOKEN.finditer(left), TOKEN.finditer(right), strict=True):
        if left[i : a.start()] != right[j : b.start()]:
            return False
        x, y = a[0], b[0]
        if x != y:
            if not (set(".Ee") & set(x + y)) and (int(x) or int(y)):
                return False
            u, v = float(x), float(y)
            if not (math.isfinite(u) and math.isfinite(v) and close(u, v)):
                return False
        i, j = a.end(), b.end()
    return left[i:] == right[j:]


def _gdx(path):
    # Delayed import so the selected reference's reader is used.
    from reference import number

    from opengams.gdx.binary import GdxFile

    with GdxFile(path) as stream:
        acronyms = list(stream._acronyms.items())
        stream.acronyms = [name.lower() for _, name in acronyms]
        symbols = []
        for symbol in stream.load_all().values():
            meta = vars(symbol).copy()
            data = meta.pop("records")
            meta["absent"] = sorted(meta["absent"])
            records = []
            for key, value in data.items():
                if symbol.kind == "par":
                    value = number(value)
                elif symbol.kind in ("var", "equ"):
                    value = list(map(number, value))
                records.append([list(key), value])
            symbols.append([meta, records])
        return [stream.uels, acronyms, symbols]


def _workbook(path):
    """Every part of a workbook in order. Only the time of writing is ignored."""
    with zipfile.ZipFile(path) as archive:
        parts = archive.infolist()
        if sum(part.file_size for part in parts) > MAX_FILE:
            raise ValueError("Workbook too large to compare")
        return [
            (
                part.filename,
                WRITTEN.sub(rb"\1", archive.read(part))
                if part.filename == "docProps/core.xml"
                else archive.read(part),
            )
            for part in parts
        ]


def _parameter_records(a, b, compare, close):
    """Match the ordered union at implicit zero, without losing explicit zeros."""
    x, y = ({tuple(k): v for k, v in rows} for rows in (a, b))
    if len(x) != len(a) or len(y) != len(b):
        return False
    if [k for k in x if k in y] != [k for k in y if k in x]:
        return False
    for key in x.keys() | y.keys():
        if key in x and key in y:
            if compare(x[key], y[key], True):
                return False
        else:
            # An absent parameter record reads as zero. A written zero or
            # special value can carry information beyond its numeric value.
            v = x[key] if key in x else y[key]
            if type(v) is not float or v == 0.0 or not close(v, 0.0):
                return False
    return True


def _same_gdx(a, b, after, compare, close):
    uels, acronyms, symbols = a
    other_uels, other_acronyms, other_symbols = b
    if uels != other_uels or acronyms != other_acronyms:
        return False
    if len(symbols) != len(other_symbols):
        return False
    for (meta, x), (other_meta, y) in zip(symbols, other_symbols):
        if meta != other_meta:
            return False
        if after and meta["kind"] == "par" and meta["dim"] > 0:
            if not _parameter_records(x, y, compare, close):
                return False
        elif compare(x, y, after and meta["kind"] in {"par", "equ", "var"}):
            return False
    return True


def difference(left, right, work, *, after, compare, close):
    if left == right:
        return ""
    if left.keys() != right.keys():
        return "output file names"
    for name, digest in left.items():
        if digest == right[name]:
            continue
        a, b = _path(work, digest), _path(work, right[name])
        if not a or not b:
            return "output bytes unavailable"
        try:
            if name.lower().endswith(".gdx"):
                if _same_gdx(_gdx(a), _gdx(b), after, compare, close):
                    continue
            elif name.lower().endswith((".xlsx", ".xlsm")):
                if _workbook(a) == _workbook(b):
                    continue
            elif after and _text(
                a.read_bytes().decode("utf-8"), b.read_bytes().decode("utf-8"), close
            ):
                continue
        except Exception:  # noqa: BLE001 - malformed or unmatched files differ
            return "unreadable or mismatched output"
        return "output contents"
    return ""
