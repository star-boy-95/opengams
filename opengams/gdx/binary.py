"""Binary GDX (version 7) reader and writer.

The byte format follows the MIT licensed GDX library of GAMS (gxfile.cpp, gdlib/gmsstrm.cpp);
see THIRD_PARTY_LICENSES. All numbers in the file are little-endian. A file is::

    header, 6 section offsets, data of each symbol, symbols, set texts, UELs, acronyms, domains

In a compressed file every section (and the data of every symbol of dimension > 0) is a chain of
blocks: type (0 stored, 1 zlib), 16-bit big-endian length, payload of at most 32 KiB when unpacked.
"""

from __future__ import annotations

import gc
import math
import os
import re
import struct
import zlib
from bisect import bisect_right
from contextlib import contextmanager
from itertools import pairwise
from typing import Any, Iterable, Iterator, Mapping, Sequence

from opengams._version import __version__
from opengams.errors import OpenGAMSError
from opengams.gdx.model import ACRONYM, EPS, EQU_TYPES, NA, UNDF, VAR_TYPES, GdxSymbol, SymbolTable, fold_label, is_na

_VERSION = 7
_BYTE_ORDER = struct.pack("<BHBiBd", 2, 0x1234, 4, 0x12345678, 8, math.pi)
_MAGIC = b"\x7b\x07GAMSGDX"
_BOI = 19510624
_BLOCK = 32 * 1024
_KINDS = ("set", "par", "var", "equ", "alias")  # file type codes
_NVALS = (1, 1, 5, 5, 0)
_EQU_BASE = 53
# value byte -> value; byte 10 announces a double
_SPECIAL = (UNDF, NA, math.inf, -math.inf, EPS, 0.0, 1.0, -1.0, 0.5, 2.0)
_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_BLANKS = "".join(map(chr, range(33)))
_INT_MAX = 2**31 - 1

# shortcut: fixed ceilings so hostile counts cannot exhaust memory; raise them for larger models.
_MAX_RECORDS = 1 << 26  # per symbol
_MAX_SECTION = 1 << 30  # unpacked bytes of one symbol
_MAX_META = 1 << 28  # unpacked bytes of a metadata section
_MAX_SYMBOLS = 1 << 20
_MAX_UELS = 1 << 24

_I32 = struct.Struct("<i")
_I64 = struct.Struct("<q")
_F64 = struct.Struct("<d")
_TAGGED_F64 = struct.Struct("<Bd")
_SMALL_VALUE_TAG = {1.0: 6, -1.0: 7, 0.5: 8, 2.0: 9, math.inf: 2, -math.inf: 3}


def is_gdx(path: str | os.PathLike) -> bool:
    """Does the file start like a GDX file?"""
    try:
        with open(path, "rb") as f:
            head = f.read(len(_BYTE_ORDER) + len(_MAGIC))
    except OSError:
        return False
    return head[:1] == _BYTE_ORDER[:1] and head[len(_BYTE_ORDER):].upper() == _MAGIC.upper()


def _decode(raw: bytes) -> str:
    # GAMS stores bytes without an encoding. Newer files are UTF-8; older Windows ones are
    # cp1252, and latin-1 takes the few bytes cp1252 leaves undefined.
    for encoding in ("utf-8", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


@contextmanager
def _no_gc() -> Iterator[None]:
    """Collections triggered by millions of new tuples would dominate the run time."""
    collect = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if collect:
            gc.enable()


class _Cursor:
    """Sequential reads from an unpacked section. Running past the end raises."""

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def byte(self) -> int:
        self.pos += 1
        return self.buf[self.pos - 1]

    def int(self) -> int:
        self.pos += 4
        return _I32.unpack_from(self.buf, self.pos - 4)[0]

    def int64(self) -> int:
        self.pos += 8
        return _I64.unpack_from(self.buf, self.pos - 8)[0]

    def raw(self) -> bytes:
        n = self.byte()
        self.pos += n
        if self.pos > len(self.buf):
            raise IndexError("string runs past the end")
        return self.buf[self.pos - n:self.pos]

    def str(self) -> str:
        return _decode(self.raw())

    def strings(self, n: int) -> list[str]:
        buf, pos = self.buf, self.pos
        out = []
        for _ in range(n):  # as str(), in line because files hold many of them
            end = pos + 1 + buf[pos]
            out.append(_decode(buf[pos + 1:end]))
            pos = end
        if pos > len(buf):
            raise IndexError("string runs past the end")
        self.pos = pos
        return out

    def count(self, limit: int = _INT_MAX) -> int:
        n = self.int()
        if not 0 <= n <= limit:
            raise ValueError(f"impossible count {n}")
        return n

    def mark(self, mark: str) -> None:
        if self.raw() != mark.encode():
            raise ValueError(f"section marker {mark} not found")


class GdxFile:
    """An open GDX file. Symbol metadata is read at once, records on ``load``.

    Every program numbers its acronyms itself, so ``load`` matches them by name: set ``acronyms`` to
    the lower-case names of the reading program, in the order of their declaration.
    """

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = os.fspath(path)
        self.acronyms: Sequence[str] = ()
        self._loaded: set[str] = set()
        try:
            self._file = open(self.path, "rb")
        except OSError as e:
            raise OpenGAMSError(f"cannot open GDX file {self.path}: {e.strerror or e}") from e
        try:
            with self._guard():
                self._parse()
        except BaseException:
            self._file.close()
            raise

    def __enter__(self) -> GdxFile:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._file.close()

    @contextmanager
    def _guard(self, symbol: str = "") -> Iterator[None]:
        where = f"{self.path}, symbol {symbol}" if symbol else self.path
        try:
            yield
        except OpenGAMSError as e:
            raise OpenGAMSError(f"{where}: {e}") from e
        except (IndexError, ValueError, TypeError, OverflowError, struct.error, zlib.error) as e:
            raise OpenGAMSError(f"{where}: corrupt or truncated GDX file ({e})") from e
        except OSError as e:
            raise OpenGAMSError(f"{where}: cannot read ({e})") from e

    def _region(self, start: int, packed: bool, budget: int) -> bytes:
        """The unpacked bytes from ``start`` up to the next section, at most ``budget``."""
        i = bisect_right(self._offsets, start)
        end = self._offsets[i] if i < len(self._offsets) else self._size
        self._file.seek(start)
        if not packed:
            return self._file.read(min(end - start, budget))
        parts: list[bytes] = []
        total, left = 0, end - start
        while left >= 3 and total < budget:
            kind, size = struct.unpack(">BH", self._file.read(3))
            left -= 3 + size
            if left < 0 or kind > 1:
                break  # stale bytes or truncation: the parser notices if anything is missing
            part = self._file.read(size)
            if kind:
                stream = zlib.decompressobj()
                try:
                    part = stream.decompress(part, _BLOCK + 1)
                except zlib.error:
                    break
                if len(part) <= _BLOCK and not stream.eof:
                    break  # without its end, the checksum was not compared
            if len(part) > _BLOCK:
                raise ValueError("compressed block is larger than the format allows")
            parts.append(part)
            total += len(part)
        return b"".join(parts)

    def _section(self, start: int, mark: str) -> _Cursor:
        cur = _Cursor(self._region(start, self.compressed, _MAX_META))
        cur.mark(mark)
        return cur

    def _parse(self) -> None:
        self._size = os.fstat(self._file.fileno()).st_size
        head = self._file.read(1024)
        order, magic = len(_BYTE_ORDER), len(_BYTE_ORDER) + len(_MAGIC)
        if head[:1] != _BYTE_ORDER[:1] or head[order:magic].upper() != _MAGIC.upper():
            raise OpenGAMSError("not a GDX file")
        if head[:order] != _BYTE_ORDER:
            raise OpenGAMSError("unsupported byte order or number format (only little-endian IEEE)")
        cur = _Cursor(head)
        cur.pos = magic
        self.version = cur.int()
        if self.version != _VERSION:
            raise OpenGAMSError(f"GDX version {self.version} is not supported (only version {_VERSION})")
        self.compressed = cur.int() > 0
        cur.raw()  # library version
        self.producer = cur.str()
        if cur.int() != _BOI:
            raise ValueError("section index not found")
        symbols_at, uels_at, texts_at, acronyms_at, end_at, domains_at = (cur.int64() for _ in range(6))
        sections = (symbols_at, uels_at, texts_at, acronyms_at)
        if not all(0 < o < self._size for o in sections) or not (0 <= domains_at < self._size and 0 <= end_at <= self._size):
            raise ValueError("section offset outside the file")
        self._offsets = sorted({*sections, end_at, domains_at})
        positions = set()

        cur = self._section(symbols_at, "_SYMB_")
        symbols: list[GdxSymbol] = []
        self._info: dict[str, tuple[int, int, bool, int]] = {}  # position, records, packed, type
        domain_nrs: list[list[int]] = []
        aliased: list[int] = []
        for nr in range(1, cur.count(_MAX_SYMBOLS) + 1):
            name = cur.str()
            position, dim, code, user, records = cur.int64(), cur.int(), cur.byte(), cur.int(), cur.int()
            cur.int()  # error count
            cur.byte()  # has set texts
            text = cur.str()
            packed = bool(cur.byte())
            if not (_IDENT.fullmatch(name) and (0 if code else 1) <= dim <= 20 and code <= 4 and 0 <= records <= _MAX_RECORDS):
                raise ValueError(f"bad symbol table entry {name!r}")
            domain_nrs.append([cur.int() for _ in range(dim)] if cur.byte() else [])
            for _ in range(cur.count()):
                cur.raw()  # comment
            symbol = GdxSymbol(name, _KINDS[code], dim, text, ["*"] * dim)
            aliased.append(user if code == 4 else 0)
            if code == 0:
                types: Mapping[int, str] = {0: "", 1: "singleton"}
            elif code == 2:
                types = dict(enumerate(VAR_TYPES))
            else:
                types = {0: "e", **EQU_TYPES}  # 0: from programs that leave the type out
            if code in (0, 2, 3):
                if user not in types:
                    raise ValueError(f"symbol {name} has the unknown type {user}")
                symbol.subtype = types[user]
            if code == 4:
                records = 0
            elif not 0 < position < self._size:
                raise ValueError(f"data of symbol {name!r} is outside the file")
            else:
                positions.add(position)
            if code == 4:
                # an alias may only point back, which also rules out cycles
                if not (user == 0 or 0 < user < nr and symbols[user - 1].kind in ("set", "alias")):
                    raise ValueError(f"alias {name!r} does not name an earlier set")
                symbol.alias_of = symbols[user - 1].name if user else "*"
            symbols.append(symbol)
            self._info[name.lower()] = (position, records, packed, code)
        cur.mark("_SYMB_")
        self._offsets = sorted(positions.union(self._offsets))
        if len(self._info) != len(symbols):
            raise ValueError("duplicate symbol name")

        cur = self._section(texts_at, "_SETT_")
        self._texts = cur.strings(cur.count(_MAX_UELS))
        cur.mark("_SETT_")

        cur = self._section(uels_at, "_UEL_")
        self.uels = cur.strings(cur.count(_MAX_UELS))
        cur.mark("_UEL_")
        self._clashes: bool | None = None  # whether labels differ only in case, once records are read

        cur = self._section(acronyms_at, "_ACRO_")
        self._acronyms: dict[int, str] = {}
        for _ in range(cur.count()):
            name, _text, index = cur.str(), cur.str(), cur.int()
            self._acronyms[index] = name
        cur.mark("_ACRO_")

        if domains_at:
            cur = self._section(domains_at, "_DOMS_")
            names = [cur.str() for _ in range(cur.count(_MAX_SYMBOLS))]
            cur.mark("_DOMS_")
        for symbol, numbers in zip(symbols, domain_nrs):
            if any(n and not (0 < n <= len(symbols) and symbols[n - 1].kind in ("set", "alias")) for n in numbers):
                raise ValueError(f"bad domain of symbol {symbol.name!r}")
            if numbers:
                symbol.domain = [symbols[n - 1].name if n else "*" for n in numbers]
        if domains_at:  # relaxed domains, which win over the above
            while (nr := cur.int()) > 0:
                symbol = symbols[nr - 1]
                numbers = [cur.int() for _ in range(symbol.dim)]
                if any(not 0 <= n <= len(names) for n in numbers):
                    raise ValueError(f"bad domain of symbol {symbol.name!r}")
                symbol.domain = [names[n - 1] if n else "*" for n in numbers]
            cur.mark("_DOMS_")
        self.symbols = SymbolTable(symbols)

    def _symbol(self, name: str) -> GdxSymbol:
        symbol = self.symbols.find(name)
        if symbol is None:
            raise OpenGAMSError(f"{self.path}: no symbol named {name!r}")
        return symbol

    def record_count(self, name: str) -> int:
        return self._info[self._symbol(name).name.lower()][1]

    def load(self, name: str) -> GdxSymbol:
        symbol = self._symbol(name)
        key = symbol.name.lower()
        if key in self._loaded or symbol.kind == "alias":
            return symbol
        if self._file.closed:
            raise OpenGAMSError(f"{self.path}: file is closed, cannot load {symbol.name}")
        with self._guard(symbol.name), _no_gc():
            if self._clashes is None:
                self._clashes = len(set(map(fold_label, self.uels))) < len(self.uels)
            records = self._read_records(symbol.dim, *self._info[key])
            if symbol.subtype == "singleton" and len(records) > 1:
                records = dict([next(iter(records.items()))])  # OpenGAMS 0.4.1 and older wrote such files
            if self._clashes and len({tuple(map(fold_label, labels)) for labels in records}) < len(records):
                raise ValueError("two records differ only in case")
            symbol.records = records
        self._loaded.add(key)
        return symbol

    def load_all(self) -> SymbolTable:
        for symbol in list(self.symbols.values()):
            self.load(symbol.name)
        return self.symbols

    def _read_records(self, dim: int, position: int, count: int, packed: bool, code: int) -> dict:
        nvals = _NVALS[code]
        # the longest possible encoding of the declared records bounds what gets unpacked
        budget = min(_MAX_SECTION, 64 + 8 * dim + count * (1 + 4 * dim + 9 * nvals))
        buf = self._region(position, packed, budget)
        cur = _Cursor(buf)
        cur.mark("_DATA_")
        if cur.byte() != dim:
            raise ValueError("dimension differs from the symbol table")
        cur.int()  # record count before duplicates were dropped

        mins, lows, widths, highs = [], [], [], []
        for _ in range(dim):
            low, high = cur.int(), cur.int()
            span = high - low + 1
            mins.append(low)
            lows.append(max(low, 1))  # some writers declare 0..INT_MAX
            highs.append(high)
            widths.append(1 if 0 < span <= 255 else 2 if 0 < span <= 65535 else 4)

        records: dict = {}
        if dim == 0 and count == 0:
            return records
        labels = [None, *self.uels]
        ones = [None, *((u,) for u in self.uels)] if dim else [()]
        label = labels.__getitem__
        texts = self._texts
        special = _SPECIAL
        unpack_f64, unpack_i32 = _F64.unpack_from, _I32.unpack_from
        inf, acronym = math.inf, ACRONYM
        is_set, one_value, five = code == 0, nvals == 1, range(5)
        values = [0.0] * 5
        # element numbers so far; len(labels) is out of range, so a bogus first record fails
        numbers = [len(labels)] * dim
        last = len(labels) if dim else 0
        # None until spelled out, so a first record that skips dimensions fails too
        prefix: tuple | None = () if dim < 2 else None
        pos = cur.pos
        top = highs[-1] if dim else 0

        while True:
            first = buf[pos]
            pos += 1
            if first > dim:  # only the last dimension moved
                if first == 255:
                    break
                if dim:
                    last += first - dim
            else:  # dimensions from `first` on are spelled out
                if not first:
                    raise ValueError("bad record code")
                if last > top and records:  # it only grew since the last dimension was spelled out
                    raise ValueError("element number above the declared range")
                for d in range(first - 1, dim):
                    width = widths[d]
                    if width == 1:
                        number = buf[pos]
                        pos += 1
                    elif width == 2:
                        number = buf[pos] | buf[pos + 1] << 8
                        pos += 2
                    else:
                        number = unpack_i32(buf, pos)[0]
                        pos += 4
                    number += mins[d]
                    if not lows[d] <= number <= highs[d]:
                        raise ValueError("element number outside the declared range")
                    numbers[d] = number
                last = numbers[-1]
                if first < dim:
                    prefix = tuple(map(label, numbers[:-1]))
            key = prefix + ones[last]

            if one_value:
                sv = buf[pos]
                if sv == 10:
                    value = unpack_f64(buf, pos + 1)[0]
                    pos += 9
                    if acronym <= value < inf:
                        value = self._acronym(value)
                else:
                    value = special[sv]
                    pos += 1
                if is_set:
                    if value:
                        index = int(value)
                        if index != value or index < 0:
                            raise ValueError("bad set text number")
                        value = texts[index]
                    else:
                        value = ""
                records[key] = value
            else:
                for field in five:
                    sv = buf[pos]
                    if sv == 10:
                        value = unpack_f64(buf, pos + 1)[0]
                        pos += 9
                        if acronym <= value < inf:
                            value = self._acronym(value)
                    else:
                        value = special[sv]
                        pos += 1
                    values[field] = value
                records[key] = tuple(values)

        if last > top and records:
            raise ValueError("element number above the declared range")
        if len(records) != count:
            raise ValueError(f"{len(records)} records where the symbol table says {count}")
        return records

    def _acronym(self, value: float) -> float:
        return reader_acronym(value, self._acronyms, self.acronyms)


def reader_acronym(value: float, names: Mapping[int, str], reader: Sequence[str]) -> float:
    """The number that the reading program gave the acronym stored as ``value``; ``names`` are those of the file."""
    index = round(value / ACRONYM)
    if not math.isclose(value, index * ACRONYM):
        raise ValueError(f"impossible value {value!r}")
    name = names.get(index) or f"number {index}"
    if name.lower() not in reader:
        raise OpenGAMSError(f"acronym {name} is not declared by the reading program")
    return ACRONYM * (reader.index(name.lower()) + 1)


def _string(text: str, what: str, limit: int = 255) -> bytes:
    try:
        raw = text.encode("utf-8")
    except (AttributeError, UnicodeError) as e:
        raise OpenGAMSError(f"{what}: not a valid string: {text!r}") from e
    if len(raw) > limit:
        raise OpenGAMSError(f"{what}: longer than {limit} bytes: {text[:80]!r}")
    return bytes((len(raw),)) + raw


def _pack(data: bytes | bytearray, packed: bool) -> bytes | bytearray:
    if not packed:
        return data
    out = bytearray()
    view = memoryview(data)
    for start in range(0, len(data), _BLOCK):
        chunk = view[start:start + _BLOCK]
        small = zlib.compress(chunk)
        kind, body = (1, small) if len(small) < len(chunk) else (0, chunk)
        out += struct.pack(">BH", kind, len(body))
        out += body
    return out


class _Uels:
    """Element numbering: without case, first spelling wins."""

    def __init__(self) -> None:
        self.number: dict[str, int] = {}  # any spelling seen -> number
        self.labels: list[bytes] = []
        self._folded: dict[str, int] = {}

    def add(self, label: str, what: str) -> None:
        if not isinstance(label, str):
            raise OpenGAMSError(f"{what}: element label is not a string: {label!r}")
        text = label.rstrip(_BLANKS)
        folded = fold_label(text)
        nr = self._folded.get(folded)
        if nr is None:
            raw = _string(text, what, 63)
            if any(c < " " for c in text) or ('"' in text and "'" in text):
                raise OpenGAMSError(f"{what}: invalid element label {text!r}")
            self.labels.append(raw)
            nr = self._folded[folded] = len(self.labels)
        self.number[label] = nr


def _put_value(out: bytearray, value: float, what: str, acronyms: int) -> None:
    tag = _SMALL_VALUE_TAG.get(value)
    if tag is not None:
        out.append(tag)
    elif value == 0.0:
        out.append(4 if math.copysign(1.0, value) < 0 else 5)
    elif value != value:
        out.append(1 if is_na(value) else 0)
    elif value >= ACRONYM and value not in [ACRONYM * (n + 1) for n in range(acronyms)]:
        raise OpenGAMSError(f"{what}: {value!r} is in the range GDX reserves for acronyms")
    else:
        out += _TAGGED_F64.pack(10, value)


def _records(symbol: GdxSymbol, uels: _Uels, texts: dict[str, int]) -> list[tuple[tuple, Any]]:
    """Records as (element numbers, values), sorted the way the file needs them."""
    what = f"symbol {symbol.name}"
    number = uels.number.__getitem__
    kind = symbol.kind
    rows = []
    for key, value in symbol.records.items():
        try:
            if kind == "set":
                if not isinstance(value, str):
                    raise TypeError
                values: Any = (float(texts.setdefault(value, len(texts))),)
            elif kind == "par":
                values = (float(value),)
            else:
                values = tuple(map(float, value))
                if len(values) != 5:
                    raise TypeError
        except (TypeError, ValueError) as e:
            raise OpenGAMSError(f"{what}: bad value {value!r} for record {key!r}") from e
        rows.append((tuple(map(number, key)), values))
    rows.sort(key=lambda row: row[0])
    for before, after in pairwise(rows):
        if before[0] == after[0]:
            raise OpenGAMSError(f"{what}: two records differ only in case or trailing blanks")
    return rows


def _data(what: str, dim: int, rows: list[tuple[tuple, Any]], acronyms: int) -> bytearray:
    out = bytearray(b"\x06_DATA_")
    out.append(dim)
    out += _I32.pack(len(rows))
    bounds = []
    for d in range(dim):
        if not rows:
            low, high = _INT_MAX, 0
        elif d == 0:  # rows are sorted lexicographically
            low, high = rows[0][0][0], rows[-1][0][0]
        else:
            column = [row[0][d] for row in rows]
            low, high = min(column), max(column)
        out += struct.pack("<ii", low, high)
        span = high - low + 1
        bounds.append((low, struct.Struct("<B" if 0 < span <= 255 else "<H" if 0 < span <= 65535 else "<i")))
    previous: tuple = ()
    max_step = 254 - dim
    for key, values in rows:
        first = 0
        if previous:
            while key[first] == previous[first]:  # keys are unique, so this stops
                first += 1
        if not dim:
            out.append(1)
        elif previous and first == dim - 1 and key[first] - previous[first] <= max_step:
            out.append(dim + key[first] - previous[first])
        else:
            out.append(first + 1)
            for d in range(first, dim):
                low, packer = bounds[d]
                out += packer.pack(key[d] - low)
        for value in values:
            _put_value(out, value, what, acronyms)
        previous = key
    out.append(255)
    return out


def write_gdx(
    path: str | os.PathLike,
    symbols: Iterable[GdxSymbol],
    uels: Iterable[str] = (),
    compress: bool = False,
    acronyms: Sequence[str] = (),
) -> None:
    """Write a GDX file; the value 1e301 * n stands for the n-th acronym.

    The old file, if any, survives a failed write.
    """
    path = os.fspath(path)
    temp = f"{path}.{os.urandom(6).hex()}.tmp"
    try:
        try:
            with open(temp, "xb") as f, _no_gc():
                _write(f, list(symbols), uels, compress, acronyms)
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    except OSError as e:
        raise OpenGAMSError(f"cannot write GDX file {path}: {e.strerror or e}") from e


def _write(
    f: Any, symbols: list[GdxSymbol], uels: Iterable[str], compress: bool, acronyms: Sequence[str]
) -> None:
    table = _Uels()
    for label in uels:
        table.add(label, "uels")
    names: set[str] = set()
    for symbol in symbols:
        what = f"symbol {symbol.name}"
        if not _IDENT.fullmatch(symbol.name):
            raise OpenGAMSError(f"invalid symbol name {symbol.name!r}")
        if symbol.name.lower() in names:
            raise OpenGAMSError(f"{what}: defined twice")
        names.add(symbol.name.lower())
        if symbol.kind not in _KINDS or not (1 if symbol.kind == "set" else 0) <= symbol.dim <= 20:
            raise OpenGAMSError(f"{what}: invalid kind {symbol.kind!r} or dimension {symbol.dim}")
        if symbol.kind == "alias":
            if symbol.records:
                raise OpenGAMSError(f"{what}: an alias has no records")
            continue
        for key in symbol.records:
            if not isinstance(key, tuple) or len(key) != symbol.dim:
                raise OpenGAMSError(f"{what}: record key {key!r} does not have {symbol.dim} elements")
            for label in key:
                if label not in table.number:
                    table.add(label, what)

    version = f"OpenGAMS {__version__}"
    # the official reader treats "2001" at offset 15 of the library string as a buggy old file
    f.write(_BYTE_ORDER + _MAGIC + struct.pack("<ii", _VERSION, int(compress)))
    f.write(_string(f"GDX Library V7 {version}", "header") + _string(version, "header"))
    index_at = f.tell()
    f.write(bytes(80))

    texts = {"": 0}
    entries = bytearray()
    domain_names: dict[str, int] = {}
    relaxed = bytearray()
    # lower name -> (number, symbol name, dimension, members or None for any element)
    sets: dict[str, tuple[int, str, int, set | None]] = {}
    for nr, symbol in enumerate(symbols, 1):
        what = f"symbol {symbol.name}"
        kind, dim, text = symbol.kind, symbol.dim, symbol.text
        position = count = has_text = 0
        user = 0
        numbers: list[int] = []
        if kind == "alias":
            if symbol.alias_of == "*":
                dim = 1
                text = text or "Aliased with *"
                sets[symbol.name.lower()] = (nr, symbol.name, 1, None)
            else:
                target = sets.get(symbol.alias_of.lower())
                if target is None:
                    raise OpenGAMSError(f"{what}: alias of {symbol.alias_of!r}, which is not an earlier set")
                user, name, dim, members = target
                text = text or f"Aliased with {name}"
                sets[symbol.name.lower()] = (nr, symbol.name, dim, members)
        else:
            if kind == "set":
                if symbol.subtype not in ("", "singleton"):
                    raise OpenGAMSError(f"{what}: invalid set subtype {symbol.subtype!r}")
                user = int(symbol.subtype == "singleton")
                if user and len(symbol.records) > 1:
                    raise OpenGAMSError(f"{what}: a singleton set has at most one element")
            elif kind == "var":
                if (symbol.subtype or "free") not in VAR_TYPES:
                    raise OpenGAMSError(f"{what}: invalid variable type {symbol.subtype!r}")
                user = VAR_TYPES.index(symbol.subtype or "free")
            elif kind == "equ":
                codes = {v: k for k, v in EQU_TYPES.items()}
                if (symbol.subtype or "e") not in codes:
                    raise OpenGAMSError(f"{what}: invalid equation type {symbol.subtype!r}")
                user = codes[symbol.subtype or "e"]
            rows = _records(symbol, table, texts)
            count = len(rows)
            if count > _MAX_RECORDS:
                raise OpenGAMSError(f"{what}: more than {_MAX_RECORDS} records")
            has_text = int(kind == "set" and any(values[0] for _, values in rows))
            position = f.tell()
            f.write(_pack(_data(what, dim, rows, len(acronyms)), compress and dim > 0))
            if kind == "set":  # aliases may name any set, domains only one-dimensional ones
                members = {key[0] for key, _ in rows} if dim == 1 else None
                sets[symbol.name.lower()] = (nr, symbol.name, dim, members)

            domain = list(symbol.domain) or ["*"] * dim
            if len(domain) != dim:
                raise OpenGAMSError(f"{what}: {len(domain)} domain sets for {dim} dimensions")
            # real domain references when every one checks out, else names only (relaxed)
            real = True
            for d, name in enumerate(domain):
                found = sets.get(name.lower()) if name != "*" else None
                if found and found[1] == name and found[2] == 1:
                    members = found[3]
                    if members is None or all(key[d] in members for key, _ in rows):
                        numbers.append(found[0])
                        continue
                numbers.append(0)
                real = real and name == "*"
            if not real:
                numbers = []
                relaxed += _I32.pack(nr)
                for name in domain:
                    if name != "*" and not _IDENT.fullmatch(name):
                        raise OpenGAMSError(f"{what}: invalid domain name {name!r}")
                    index = 0 if name == "*" else domain_names.setdefault(name, len(domain_names) + 1)
                    relaxed += _I32.pack(index)
            elif not any(numbers):
                numbers = []

        entries += _string(symbol.name, what)
        entries += struct.pack("<qiBiiiB", position, dim, _KINDS.index(kind), user, count, 0, has_text)
        entries += _string(text, f"{what}, explanatory text")
        entries += bytes((int(compress and dim > 0 and kind != "alias"), int(bool(numbers))))
        entries += b"".join(map(_I32.pack, numbers))
        entries += _I32.pack(0)  # comments

    def section(mark: str, body: bytes | bytearray) -> int:
        position = f.tell()
        tag = _string(mark, "marker")
        f.write(_pack(tag + body + tag, compress))
        return position

    symbols_at = section("_SYMB_", _I32.pack(len(symbols)) + entries)
    set_texts = b"".join(_string(t, "set text") for t in texts)
    texts_at = section("_SETT_", _I32.pack(len(texts)) + set_texts)
    uels_at = section("_UEL_", _I32.pack(len(table.labels)) + b"".join(table.labels))
    acronyms_at = section("_ACRO_", _I32.pack(len(acronyms)) + b"".join(
        _string(name, "acronym") + _string("", "acronym") + _I32.pack(n) for n, name in enumerate(acronyms, 1)))
    doms = _I32.pack(len(domain_names)) + b"".join(_string(n, "domain") for n in domain_names)
    domains_at = section("_DOMS_", doms + _string("_DOMS_", "marker") + relaxed + _I32.pack(-1))

    f.seek(index_at)
    # the fifth offset is where the symbol data ends
    f.write(struct.pack("<i6q", _BOI, symbols_at, uels_at, texts_at, acronyms_at, symbols_at, domains_at))
