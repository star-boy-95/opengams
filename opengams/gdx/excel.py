"""In-process replacement for the Windows tool GDXXRW (GDX <-> Excel), with optional Excel readers.

xlrd reads saved values from .xls. For .xlsx and .xlsm, openpyxl reads the workbook and
_Formulas handles a subset of formulas saved without results. Writing edits the sheet XML
directly to keep cached results, drawings and comments.
https://www.gams.com/latest/docs/T_GDXXRW.html
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import math
import os
import re
import shutil
import sys
import warnings
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Optional
from xml.dom import minidom
from xml.etree import ElementTree

from ..errors import OpenGAMSError, naming
from .model import ACRONYM, EPS, FIELDS, NA, UNDF, VAR_DEFAULTS, GdxSymbol, fold_label, is_eps, is_na, written_name

_log = logging.getLogger(__name__)

_TOKEN = re.compile(r""""[^"]*"|'[^']*'|[^\s"']""")
_WORD = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")
_CELL = re.compile(r"\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$")
_MAX_ROW, _MAX_COL = 1_048_576, 16_384
_MAX_UNZIPPED = 1 << 29
_MAX_MERGED = 1 << 22  # cells
_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_ERRORS = {"#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A"}
_BAD_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

_KINDS = ("par", "set", "dset", "var", "equ")
_IGNORED = {"log", "logappend", "updlinks", "rwait", "filter"}
_FLAGS = {"merge", "clear", "dsettext", "squeeze"}
_INTS = {"trace", "acronyms", "rdim", "cdim", "dim", "skipempty", "cmerge", "maxdupeerrors"}
_OUT = {"epsout": "Eps", "naout": "NA", "pinfout": "+Inf", "minfout": "-Inf", "undfout": "Undf", "zeroout": "0"}
_ALIASES = {"input": "i", "output": "o", "range": "rng", "se": "skipempty", "sq": "squeeze"}
_VALUES = {"auto": "auto", "yn": "yn", "sparse": "sparse", "dense": "dense", "string": "dense", "all": "dense",
           "nodata": "nodata"}
_ATTRIBUTES = {"rng", "rdim", "cdim", "dim", "values", "merge", "clear"}  # meaningless without a symbol
_SUFFIXES = {"l": "level", "m": "marginal", "lo": "lower", "up": "upper", "scale": "scale"}


@dataclass
class _Entry:
    kind: str
    name: str
    suffix: str = ""
    opts: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------------- command line


def _unquote(word: str) -> str:
    return re.sub(r""""([^"]*)"|'([^']*)'""", lambda m: m.group(1) or m.group(2) or "", word)


def _words(text: str) -> list[str]:
    """Split like GDXXRW: quotes group, backslashes are ordinary, blanks around '=' are allowed."""
    if _TOKEN.sub("", text).strip():
        raise OpenGAMSError(f"unterminated quote in {text!r}")
    words: list[str] = []
    for word in _WORD.findall(text):
        if words and (word.startswith("=") or words[-1].endswith("=")):
            words[-1] += word
        else:
            words.append(word)
    return [_unquote(w) for w in words]


def _is_shell(command: str) -> bool:
    quote = ""
    for i, char in enumerate(command):
        if quote:
            if char == quote:
                quote = ""
            elif quote == '"' and (char == "`" or command.startswith("$(", i)):
                return True
        elif char in "\"'":
            quote = char
        elif char in ";|&<>`\n" or command.startswith("$(", i):
            return True
    return False


def is_gdxxrw(command: str) -> bool:
    """True for a plain GDXXRW call, false for anything that needs a shell."""
    text = command.strip().removeprefix("=").lstrip()
    match = _WORD.match(text)
    if not match or _is_shell(text):
        return False
    return re.split(r"[\\/]", _unquote(match.group()).lstrip("="))[-1].lower() in ("gdxxrw", "gdxxrw.exe")


def _flag(key: str, value: str) -> bool:
    text = value.strip().lower()
    if text in ("", "y", "yes", "1", "true", "on"):
        return True
    if text in ("n", "no", "0", "false", "off"):
        return False
    raise OpenGAMSError(f"gdxxrw: {key} expects yes or no, not {value!r}")


def _option(key: str, value: str) -> Optional[tuple[str, Any]]:
    """Canonical (name, value) of one option; None if it only concerns logging or the Excel window."""
    key = _ALIASES.get(key.strip().lower(), key.strip().lower())
    if key in ("runmacros", "runmarcos"):
        if _flag(key, value):
            raise OpenGAMSError(f"gdxxrw: {key} is not supported. Save the values in Excel before importing.")
        return None
    if key in _IGNORED:
        return None
    if key in _FLAGS:
        return key, _flag(key, value)
    if key in _INTS:
        try:
            number = int(value.strip())
        except ValueError:
            number = -1
        if number < 0 or (key == "cmerge" and number > 2) or (key == "trace" and number > 4):
            raise OpenGAMSError(f"gdxxrw: invalid value {value!r} for {key}")
        return key, number
    if key == "values":
        if value.lower() not in _VALUES:
            raise OpenGAMSError(f"gdxxrw: unsupported values={value!r}")
        return key, _VALUES[value.lower()]
    if key == "recalc":
        if _flag(key, value):
            raise OpenGAMSError("gdxxrw: reCalc=yes is not supported (formulas are not evaluated)")
        return None
    if key in _OUT or key in ("i", "o", "index", "rng"):
        if not value:
            raise OpenGAMSError(f"gdxxrw: {key}= needs a value")
        return key, value
    raise OpenGAMSError(f"gdxxrw: unknown or unsupported option {key!r}")


class _Command:
    def __init__(self) -> None:
        self.opts: dict[str, Any] = {}  # options given before the first symbol
        self.entries: list[_Entry] = []

    def add(self, word: str) -> None:
        key, sep, value = word.partition("=")
        name = key.strip().lower()
        if name in _KINDS:
            symbol, _, suffix = value.strip().partition(".")
            suffix = suffix.lower()
            if not symbol or (suffix and (name in ("set", "dset") or suffix not in _SUFFIXES)):
                raise OpenGAMSError(f"gdxxrw: invalid symbol {word!r}")
            self.entries.append(_Entry(name, symbol, suffix))
            return
        if not sep and name not in _FLAGS and name not in _IGNORED:
            raise OpenGAMSError(f'gdxxrw: unknown argument {word!r}. Put filenames with spaces in double quotes, '
                                'e.g. "tax results.xlsx".')
        option = _option(key, value)
        if option is None:
            return
        key, parsed = option
        if key in ("i", "o") and key in self.opts:
            kind = "input" if key == "i" else "output"
            raise OpenGAMSError(f"gdxxrw: two {kind} files: {self.opts[key]!r} and {parsed!r}. "
                                'Give one of each. Put filenames with spaces in double quotes, e.g. "tax results.xlsx".')
        if key in ("i", "o", "index", "trace", "acronyms") or key in _OUT:
            self.opts[key] = parsed
        elif self.entries:
            self.entries[-1].opts[key] = parsed
        elif key in _ATTRIBUTES:
            raise OpenGAMSError(f"gdxxrw: {key} must follow the symbol it belongs to")
        else:
            self.opts[key] = parsed


def _parse(command: str, resolve: Callable[[str], str]) -> _Command:
    words = _words(command.strip().removeprefix("=").lstrip())
    result = _Command()

    def feed(items: list[str], depth: int) -> None:
        tokens = iter(items)
        for word in tokens:
            if word.lower() in ("trace", "acronyms"):
                word += "=" + next(tokens, "")
            if not word.startswith("@"):
                if "i" not in result.opts and "=" not in word and word.lower() not in _FLAGS | _IGNORED:
                    word = "i=" + word
                result.add(word)
                continue
            if depth >= 8:
                raise OpenGAMSError("gdxxrw: parameter files are nested too deeply")
            path = resolve(word[1:])
            with open(path, "rb") as handle:
                raw = handle.read()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            for line in text.splitlines():
                if not line.lstrip().startswith("*"):
                    feed(_words(line), depth + 1)

    feed(words[1:], 0)
    return result


def _without_unranged(entries: list[_Entry], notes: _Notes) -> list[_Entry]:
    """`par=x @file` where the file names x again with a range: the bare mention adds nothing."""
    ranged = {(e.name.lower(), e.suffix) for e in entries if "rng" in e.opts}
    keep = []
    for entry in entries:
        if "rng" not in entry.opts and (entry.name.lower(), entry.suffix) in ranged:
            notes.warn(f"{entry.kind}={entry.name} without rng ignored: it is listed again with a range")
        else:
            keep.append(entry)
    return keep


class _Notes(list):
    def notice(self, message: str) -> None:
        """An empty or incomplete table can be intentional, for example in a MANAGE bridge."""
        self.warn(message)

    def warn(self, message: str) -> None:
        _log.warning("gdxxrw: %s", message)
        self.append(f"warning: {message}")


# ---------------------------------------------------------------------------------- cells and ranges


def _column(letters: str) -> int:
    number = 0
    for char in letters.upper():
        number = number * 26 + ord(char) - 64
    return number


def _a1(row: int, col: int) -> str:
    letters = ""
    while col:
        col, rest = divmod(col - 1, 26)
        letters = chr(65 + rest) + letters
    return f"{letters}{row}"


def _cell(text: str) -> tuple[int, int]:
    match = _CELL.match(text.strip())
    if match:
        row, col = int(match.group(2)), _column(match.group(1))
        if 1 <= row <= _MAX_ROW and col <= _MAX_COL:
            return row, col
    raise OpenGAMSError(f"gdxxrw: {text!r} is not a cell reference (named ranges are not supported)")


def _range(text: str) -> tuple[str, int, int, Optional[int], Optional[int]]:
    """(sheet or "", first row, first column, last row or None, last column or None)."""
    sheet, _, cells = str(text).strip().rpartition("!")
    sheet = sheet.strip()
    if len(sheet) > 1 and sheet[0] == sheet[-1] == "'":
        sheet = sheet[1:-1].replace("''", "'")
    parts = re.split(r":|\.\.", cells.strip()) if cells.strip() else ["A1"]
    if len(parts) > 2:
        raise OpenGAMSError(f"gdxxrw: bad range {text!r}")
    row, col = _cell(parts[0])
    if len(parts) == 1:
        return sheet, row, col, None, None
    last_row, last_col = _cell(parts[1])
    if last_row < row or last_col < col:
        raise OpenGAMSError(f"gdxxrw: bad range {text!r}")
    return sheet, row, col, last_row, last_col


# ---------------------------------------------------------------------------------- reading a workbook


def require_openpyxl(context: str = "gdxxrw") -> Any:
    """Verify openpyxl is importable before opening, truncating, creating, or writing any workbook."""
    try:
        import openpyxl
    except ImportError:
        raise OpenGAMSError(
            f'{context} needs openpyxl for Excel files. Run pip install "opengams[excel]" '
            '(or uv tool install "opengams[manage]")'
        ) from None
    return openpyxl


def _openpyxl() -> Any:
    return require_openpyxl("gdxxrw")


def check_excel_output(path: str) -> None:
    if path.lower().endswith(".xls"):
        raise OpenGAMSError(f"{path}: .xls is read-only. Choose an .xlsx output file.")


def _parts(path: str) -> dict[str, bytes]:
    """All parts of an untrusted workbook; refuses bombs and DTDs (entity expansion)."""
    check_excel_output(path)
    with open(path, "rb") as stream:
        if stream.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            raise OpenGAMSError(f"{path}: this looks like an .xls file. Rename it to end in .xls. "
                                "If the workbook is encrypted, save an unprotected copy instead.")
    with warnings.catch_warnings(), zipfile.ZipFile(path) as archive:
        warnings.simplefilter("ignore")  # about parts that overlap; their checksums tell whether they are damaged
        if sum(i.file_size for i in archive.infolist()) > _MAX_UNZIPPED:
            raise OpenGAMSError(f"{path}: workbook is implausibly large")
        parts, left = {}, _MAX_UNZIPPED
        for info in archive.infolist():  # in pieces, because the stated sizes need not be true
            pieces = []
            with archive.open(info) as part:
                while piece := part.read(1 << 20):
                    pieces.append(piece)
                    left -= len(piece)
                    if left < 0:
                        raise OpenGAMSError(f"{path}: workbook is implausibly large")
            parts[info.filename] = b"".join(pieces)
    for name, data in parts.items():
        if name.endswith((".xml", ".rels", ".vml")) and (
            b"<!DOCTYPE" in data or b"<!ENTITY" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff")
        ):
            raise OpenGAMSError(f"{path}: {name} declares a DTD or is not UTF-8, refusing to read it")
    return parts


def checked_parts(path: str) -> dict[str, bytes]:
    """The parts of an untrusted workbook that openpyxl can open without using up the memory. Call it before openpyxl does."""
    from openpyxl.utils import range_boundaries

    parts, merged = _parts(path), 0
    for data in parts.values():  # openpyxl makes an object of every merged cell
        for ref in re.findall(rb'''<(?:\w+:)?mergeCell\b[^>]*?\bref=["']([^"']*)''', data) if b"mergeCell" in data else ():
            c1, r1, c2, r2 = range_boundaries(ref.decode())
            merged += (abs(r2 - r1) + 1) * (abs(c2 - c1) + 1)
    if merged > _MAX_MERGED:
        raise OpenGAMSError(f"{path}: merged areas are implausibly large")
    return parts


def _elements(node: Any, tag: str, ns: str = _NS) -> list:
    return node.getElementsByTagNameNS(ns, tag)


def _sheet_parts(parts: dict[str, bytes]) -> tuple[str, dict[str, str]]:
    """The workbook part and {sheet name: part name}, in workbook order."""
    root = minidom.parseString(parts["_rels/.rels"])
    book = next((r.getAttribute("Target").lstrip("/") for r in root.getElementsByTagName("Relationship")
                 if r.getAttribute("Type").endswith("/officeDocument")), "xl/workbook.xml")
    folder = book.rpartition("/")[0]
    targets = {}
    rels = minidom.parseString(parts[f"{folder}/_rels/{book.rpartition('/')[2]}.rels"])
    for rel in rels.getElementsByTagName("Relationship"):
        target = rel.getAttribute("Target")
        targets[rel.getAttribute("Id")] = target.lstrip("/") if target.startswith("/") else f"{folder}/{target}"
    sheets = {s.getAttribute("name"): targets[s.getAttributeNS(_REL_NS, "id")]
              for s in _elements(minidom.parseString(parts[book]), "sheet")}
    if not sheets:
        raise ValueError("not a workbook this tool understands (strict Open XML?)")
    return book, sheets


class _Sheet:
    """The non-empty cells of a sheet; iteration never depends on the sheet's claimed size."""

    def __init__(self, name: str, values: dict, merged: list, uncached: set) -> None:
        self.name, self.values, self.merged, self.uncached = name, values, merged, uncached
        self._filled: Optional[dict] = None
        self.serials: dict[tuple[int, int], float] = {}  # exact BIFF dates, before conversion for labels
        self.stored: dict[tuple[int, int], float] = {}  # numbers that an .xlsx file only shows as dates
        self.empty_text: list[tuple[int, int]] = []
        self.invalid_dates: dict[tuple[int, int], float] = {}

    def number(self, at: tuple[int, int], value: Any, epoch: dt.datetime) -> Optional[float]:
        """The parameter value of a cell. A date format must not round it."""
        return _number(self.serials.get(at, self.stored.get(at, value)), epoch)

    def check_xls(self, filename: str, notes: _Notes, bounds: tuple[int, int, int, int] | None = None,
                  used: set | None = None) -> None:
        if not self.empty_text and not self.invalid_dates:
            return
        top, left, bottom, right = bounds or (1, 1, _MAX_ROW, _MAX_COL)
        for (r, c), value in self.invalid_dates.items():
            if top <= r <= bottom and left <= c <= right and (used is None or (r, c) in used):
                raise OpenGAMSError(f"{filename}: invalid date at {self.name}!{_a1(r, c)}: {value}. "
                                    "Check the date or change the number format in Excel.")
        count, first = 0, []
        for r, c in self.empty_text:
            if top <= r <= bottom and left <= c <= right:
                count += 1
                if count <= 5:
                    first.append(_a1(r, c))
        if count:
            notes.warn(f"{filename}: {self.name}: {count} empty text cell(s) treated as blank, "
                       f"first at {', '.join(first)}. Recalculate and save any formulas in Excel.")

    def filled(self) -> dict:
        """Cells with merged areas taking the value of their top left cell."""
        if self._filled is None:
            self._filled = dict(self.values)
            last_row = max((r for r, _ in self.values), default=0)
            last_col = max((c for _, c in self.values), default=0)
            budget = 2_000_000
            for c1, r1, c2, r2 in self.merged:
                value = self.values.get((r1, c1))
                # an area beyond the used cells cannot add a label row or column of its own
                r2, c2 = min(r2, max(last_row, r1) + 1000), min(c2, max(last_col, c1) + 1000)
                budget -= (r2 - r1 + 1) * (c2 - c1 + 1)
                if budget < 0:
                    raise OpenGAMSError(f"gdxxrw: sheet {self.name}: merged areas are implausibly large")
                if value is not None:
                    area = [(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
                    self._filled.update(dict.fromkeys(area, value))
                    for numbers in (self.serials, self.stored):
                        if (r1, c1) in numbers:
                            numbers.update(dict.fromkeys(area, numbers[r1, c1]))
        return self._filled


# ---------------------------------------------------------------------------------- formulas without a result

_FORMULA = re.compile(
    r"""\s*(?:
      (?P<num>(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)(?![\w.])
    | "(?P<str>(?:[^"]|"")*)"
    | (?:(?:'(?P<quoted>(?:[^']|'')+)'|(?P<plain>[^\W\d][\w.]*))!)?
      (?P<ref>\$?[A-Za-z]{1,3}\$?[0-9]{1,7}(?::\$?[A-Za-z]{1,3}\$?[0-9]{1,7})?)(?![\w.(!])
    | (?P<func>[A-Za-z][A-Za-z0-9.]*)\(
    | (?P<bool>TRUE|FALSE)\b
    | (?P<op><=|>=|<>|[-+*/&=<>(),])
    )""", re.X | re.I)
_LEVELS = (("=", "<>", "<", ">", "<=", ">="), ("&",), ("+", "-"), ("*", "/"))  # loosest binding first


class _Unknown(Exception):
    """A formula beyond the supported subset. The cell stays without a result."""


class _Failed(Exception):
    """The formula yields an Excel error value."""


class _Missing(Exception):
    """The formula reads cells whose own formulas must be computed first."""


_NUM_TEXT = re.compile(r"\s*[+-]?(\d+\.?\d*|\.\d+)([Ee][+-]?\d+)?\s*")
_PCT_TEXT = re.compile(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*%\s*")


def _parse_wildcard(pattern: str) -> list[tuple[str, str]]:
    """Tokenize an Excel wildcard pattern (*, ?, and ~ escapes) into literal/wildcard ops."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "~":
            if i + 1 < n:
                tokens.append(("lit", pattern[i + 1]))
                i += 2
            else:
                tokens.append(("lit", "~"))
                i += 1
        elif ch == "*":
            if not tokens or tokens[-1][0] != "*":
                tokens.append(("*", ""))
            i += 1
        elif ch == "?":
            tokens.append(("?", ""))
            i += 1
        else:
            tokens.append(("lit", ch))
            i += 1
    return tokens


def _wildcard_match(pattern: str, text: str) -> bool:
    """Case-insensitive Excel wildcard match (*, ?, ~*, ~?, ~~) without regex backtracking."""
    tokens = _parse_wildcard(pattern.lower())
    s = text.lower()
    ti = si = 0
    star_ti = -1
    star_si = 0
    nt, ns = len(tokens), len(s)
    while si < ns:
        if ti < nt and (tokens[ti][0] == "?" or (tokens[ti][0] == "lit" and tokens[ti][1] == s[si])):
            ti += 1
            si += 1
        elif ti < nt and tokens[ti][0] == "*":
            star_ti = ti
            star_si = si
            ti += 1
        elif star_ti != -1:
            ti = star_ti + 1
            star_si += 1
            si = star_si
        else:
            return False
    while ti < nt and tokens[ti][0] == "*":
        ti += 1
    return ti == nt


class _Formulas:
    """Computes formulas that were saved without a result, as openpyxl and GAMS Connect do.

    Knows + - * / & and comparisons, references within the workbook, IF, AND, OR, NOT, SUM,
    AVERAGE, MIN, MAX, SUMIF, SUMIFS, INDEX, MATCH (exact match), VLOOKUP (exact match),
    HLOOKUP (exact match), ABS, ROUND, SUBSTITUTE, ADDRESS and COLUMN. Anything else raises
    _Unknown rather than guess.
    """

    def __init__(self, sheets: dict[str, tuple[dict, dict]], *, warning_limit: int | None = None) -> None:
        self.sheets = {k.lower(): v for k, v in sheets.items()}  # lower-case sheet name -> values, formulas
        self.failures: dict[tuple, str] = {}
        self._warnings_left = warning_limit
        self.done: dict[tuple, Any] = {}  # (sheet, row, column) -> value, or _Unknown

    def _warn(self, message: str, *args: Any) -> None:
        if self._warnings_left is not None:
            if not self._warnings_left:  # _read gives a count for the range
                return
            self._warnings_left -= 1
        _log.warning(message, *args)

    def compute(self, sheet: str, cell: tuple[int, int]) -> Any:
        """The value of one cell, or _Unknown. Works through long chains of cells without recursion."""
        start = (sheet.lower(), cell[0], cell[1])
        stack = [start]
        active: list[tuple[str, int, int]] = []
        active_set: set[tuple[str, int, int]] = set()
        trees: dict[tuple[str, int, int], Any] = {}
        while stack:
            here = stack[-1]
            if here in self.done:
                stack.pop()
                continue
            if here not in active_set:
                active.append(here)
                active_set.add(here)
            try:
                if here not in trees:
                    trees[here] = self._parse(self.sheets.get(here[0], ({}, {}))[1].get(here[1:]))
                value = self._scalar(trees[here], here)
                if isinstance(value, float) and not math.isfinite(value):
                    raise _Failed("#NUM!")
                self.done[here] = 0 if value is None else value  # =A1 of a blank cell is 0
            except _Missing as need:
                cycle = next((dep for dep in need.args[0] if dep in active_set), None)
                if cycle is not None:
                    self._warn(
                        "gdxxrw: circular reference in formula at %s!%s (references %s!%s); reading as blank",
                        here[0], _a1(*here[1:]), cycle[0], _a1(*cycle[1:]),
                    )
                    self.done[here] = _Unknown
                else:
                    stack.extend(need.args[0])
                    continue
            except _Failed as error:
                self._warn("gdxxrw: formula at %s!%s evaluated to %s", here[0], _a1(*here[1:]), error)
                self.done[here] = str(error)
            except _Unknown as exc:
                self.failures[here] = str(exc)
                detail = f" ({exc})" if str(exc) else ""
                self._warn("gdxxrw: cannot compute formula at %s!%s%s; reading as blank", here[0], _a1(*here[1:]), detail)
                self.done[here] = _Unknown
            except (OpenGAMSError, OverflowError, RecursionError):  # also malformed references
                self._warn("gdxxrw: cannot compute formula at %s!%s; reading as blank", here[0], _a1(*here[1:]))
                self.done[here] = _Unknown
            active_set.discard(here)
            if active and active[-1] == here:
                active.pop()
            stack.pop()
        return self.done[start]

    # Trees: ("value", v), ("range", sheet, r1, c1, r2, c2), ("call", name, [tree or None]),
    # ("negate", tree), ("chain", tree, [(operator, tree)])

    def _parse(self, text: Any) -> Any:
        if not isinstance(text, str) or not text.startswith("="):
            raise _Unknown  # array formulas and data tables are objects
        tokens, pos, text = [], 1, text.rstrip()
        while pos < len(text):
            match = _FORMULA.match(text, pos)
            if not match:
                raise _Unknown(f"unsupported operator {text[pos]!r}")
            tokens.append(match)
            pos = match.end()
        tokens.reverse()  # consumed from the end

        def symbol() -> str:
            return tokens[-1]["op"] or "" if tokens else ""

        def expect(op: str) -> None:
            if symbol() != op:
                raise _Unknown
            tokens.pop()

        def operators(level: int = 0) -> Any:
            if level == len(_LEVELS):
                return operand()
            first, rest = operators(level + 1), []
            while symbol() in _LEVELS[level]:
                op = tokens.pop()["op"]
                rest.append((op, operators(level + 1)))
            return ("chain", first, rest) if rest else first

        def operand() -> Any:
            minus = 0
            while symbol() in ("+", "-"):
                minus += tokens.pop()["op"] == "-"
            if symbol() == "(":
                tokens.pop()
                tree = operators()
                expect(")")
            elif not tokens or symbol():
                raise _Unknown
            else:
                tree = atom(tokens.pop())
            for _ in range(2 - minus % 2 if minus else 0):  # --x is x as a number
                tree = ("negate", tree)
            return tree

        def atom(token: Any) -> Any:
            if token["num"]:
                if not math.isfinite(float(token["num"])):
                    raise _Unknown
                return "value", float(token["num"])
            if token["str"] is not None:
                return "value", token["str"].replace('""', '"')
            if token["bool"]:
                return "value", token["bool"].upper() == "TRUE"
            if token["ref"]:
                sheet = (token["quoted"] or "").replace("''", "'") or token["plain"]
                corners = [_cell(part) for part in token["ref"].split(":")]
                (r1, c1), (r2, c2) = corners[0], corners[-1]
                return "range", sheet and sheet.lower(), min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)
            args: list[Any] = []
            if symbol() == ")":
                tokens.pop()
                return "call", token["func"].upper(), args
            while True:
                args.append(None if symbol() in (",", ")") else operators())  # an argument may be left out
                if symbol() == ")":
                    tokens.pop()
                    return "call", token["func"].upper(), args
                expect(",")

        tree = operators()
        if tokens:
            raise _Unknown
        return tree

    def _cells(self, tree: Any, here: tuple) -> dict[tuple[int, int], Any]:
        """The filled cells of a reference."""
        _, sheet, r1, c1, r2, c2 = tree
        sheet = sheet or here[0]
        if sheet not in self.sheets:
            raise _Failed("#REF!")
        values, formulas = self.sheets[sheet]

        def inside(cells: dict) -> list:
            if (r2 - r1 + 1) * (c2 - c1 + 1) <= len(cells):
                return [k for r in range(r1, r2 + 1) for c in range(c1, c2 + 1) if (k := (r, c)) in cells]
            return [k for k in cells if r1 <= k[0] <= r2 and c1 <= k[1] <= c2]

        found = {k: values[k] for k in inside(values)}
        stale = inside(formulas)
        missing = [(sheet, *k) for k in stale if (sheet, *k) not in self.done]
        if missing:
            raise _Missing(missing)
        for k in stale:
            found[k] = self.done[(sheet, *k)]
            if found[k] is _Unknown:
                raise _Unknown
        if any(isinstance(v, float) and not math.isfinite(v) for v in found.values()):
            raise _Unknown  # a stored number beyond the range of Excel
        return found

    def _scalar(self, tree: Any, here: tuple) -> Any:
        kind = tree[0]
        if kind == "value":
            return tree[1]
        if kind == "range":
            if tree[2:4] != tree[4:6]:
                raise _Unknown
            value = self._cells(tree, here).get(tree[2:4])
            if isinstance(value, str) and value in _ERRORS:
                raise _Failed(value)
            if value is not None and not isinstance(value, (bool, int, float, str)):
                raise _Unknown  # dates
            return value
        if kind == "negate":
            return -self._number(self._scalar(tree[1], here))
        if kind == "call":
            function = getattr(self, "_do_" + tree[1].lower(), None)
            if function is None:
                raise _Unknown(tree[1])
            return function(tree[2], here)
        value = self._scalar(tree[1], here)
        for op, right in tree[2]:
            value = self._apply(op, value, self._scalar(right, here))
        return value

    def _apply(self, op: str, a: Any, b: Any) -> Any:
        if op == "&":
            return self._text(a) + self._text(b)
        if op in _LEVELS[0]:
            blank = "" if isinstance(a if b is None else b, str) else 0
            a, b = (blank if v is None else v.lower() if isinstance(v, str) else v for v in (a, b))
            if not all(isinstance(v, (bool, int, float, str)) for v in (a, b)) and not isinstance(b, str):
                raise _Unknown  # dates
            if isinstance(a, str) != isinstance(b, str) or isinstance(a, bool) != isinstance(b, bool):
                if op not in ("=", "<>"):
                    raise _Unknown
                return op == "<>"  # values of different types are never equal
            if isinstance(a, str) and op not in ("=", "<>"):
                raise _Unknown  # Excel sorts text by locale
            return {"=": a == b, "<>": a != b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        x, y = self._number(a), self._number(b)
        if op == "/" and y == 0.0:
            raise _Failed("#DIV/0!")
        value = x + y if op == "+" else x - y if op == "-" else x * y if op == "*" else x / y
        if not math.isfinite(value):
            raise _Failed("#NUM!")
        return value

    @staticmethod
    def _number(value: Any) -> float:
        if value is None:
            return 0.0
        if isinstance(value, str):
            if _NUM_TEXT.fullmatch(value):
                num = float(value)
                if math.isfinite(num):
                    return num
            raise _Unknown  # #VALUE!, or a date, percentage or currency that Excel would convert
        if isinstance(value, (bool, int, float)):
            num = float(value)
            if not math.isfinite(num):
                raise _Unknown
            return num
        raise _Unknown

    @staticmethod
    def _fsum(numbers: list[float]) -> float:
        try:
            total = math.fsum(numbers)
        except OverflowError:
            raise _Failed("#NUM!") from None
        if not math.isfinite(total):
            raise _Failed("#NUM!")
        return total

    def _numbers(self, args: list, here: tuple) -> list[float]:
        """Collect finite numeric values from variadic range/scalar arguments."""
        if not args:
            raise _Unknown
        numbers: list[float] = []
        for arg in args:
            if arg is not None and arg[0] == "range":  # text, truth values and blanks in cells do not count
                for value in self._cells(arg, here).values():
                    if isinstance(value, str) and value in _ERRORS:
                        raise _Failed(value)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        num = float(value)
                        if not math.isfinite(num):
                            raise _Unknown
                        numbers.append(num)
                    elif not isinstance(value, (bool, str)):
                        raise _Unknown  # dates
            else:
                numbers.append(0.0 if arg is None else self._number(self._scalar(arg, here)))
        return numbers

    @staticmethod
    def _logical(value: Any) -> bool:
        """Convert a direct scalar argument to an Excel boolean."""
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            if not math.isfinite(float(value)):
                raise _Unknown
            return value != 0
        if isinstance(value, str):
            folded = value.strip().upper()
            if folded == "TRUE":
                return True
            if folded == "FALSE":
                return False
            raise _Failed("#VALUE!")
        raise _Unknown

    def _logicals(self, args: list, here: tuple) -> list[bool]:
        """Collect logical values for AND/OR, evaluating every argument so errors always propagate."""
        if not args:
            raise _Unknown
        values: list[bool] = []
        for arg in args:
            if arg is not None and arg[0] == "range":
                for value in self._cells(arg, here).values():
                    if isinstance(value, str) and value in _ERRORS:
                        raise _Failed(value)
                    if isinstance(value, bool):
                        values.append(value)
                    elif isinstance(value, (int, float)):
                        if not math.isfinite(float(value)):
                            raise _Unknown
                        values.append(value != 0)
                    elif not isinstance(value, str):
                        raise _Unknown  # dates
            else:
                values.append(False if arg is None else self._logical(self._scalar(arg, here)))
        if not values:
            raise _Failed("#VALUE!")
        return values

    @staticmethod
    def _cell_as_num(v: Any) -> Optional[float]:
        """Convert a number or numeric string cell value to finite float, ignoring booleans."""
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            num = float(v)
            return num if math.isfinite(num) else None
        if isinstance(v, str) and _NUM_TEXT.fullmatch(v):
            num = float(v)
            return num if math.isfinite(num) else None
        return None

    @staticmethod
    def _criteria_matcher(criteria: Any) -> Callable[[Any], bool]:
        """Build a predicate implementing Excel SUMIF/SUMIFS criteria semantics."""
        if criteria is None:
            criteria = 0.0
        if isinstance(criteria, bool):
            return lambda v: isinstance(v, bool) and v is criteria
        if isinstance(criteria, (int, float)):
            num = float(criteria)
            if not math.isfinite(num):
                raise _Unknown
            return lambda v: (nv := _Formulas._cell_as_num(v)) is not None and nv == num
        if not isinstance(criteria, str):
            raise _Unknown
        op = "="
        rhs = criteria
        for candidate in (">=", "<=", "<>", ">", "<", "="):
            if criteria.startswith(candidate):
                op = candidate
                rhs = criteria[len(candidate):]
                break

        def parse_rhs_num(text: str) -> Optional[tuple[float, bool]]:
            if _NUM_TEXT.fullmatch(text):
                val = float(text)
                if not math.isfinite(val):
                    raise _Unknown(f"non-finite criteria {criteria!r}")
                return val, False
            if pct := _PCT_TEXT.fullmatch(text):
                val = float(pct.group(1)) / 100.0
                if not math.isfinite(val):
                    raise _Unknown(f"non-finite criteria {criteria!r}")
                return val, True
            return None

        if op in (">", ">=", "<", "<="):
            parsed = parse_rhs_num(rhs)
            if parsed is None:
                raise _Unknown(f"unsupported criteria {criteria!r}")
            target = parsed[0]
            ops = {
                ">": lambda x: x > target,
                ">=": lambda x: x >= target,
                "<": lambda x: x < target,
                "<=": lambda x: x <= target,
            }
            cmp_fn = ops[op]
            return lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and cmp_fn(v)

        if rhs == "":
            match_eq: Callable[[Any], bool] = lambda v: v is None or v == ""
        elif any(ch in rhs for ch in "*?~"):
            match_eq = lambda v: isinstance(v, str) and v not in _ERRORS and _wildcard_match(rhs, v)
        elif (parsed := parse_rhs_num(rhs)) is not None:
            target, is_pct = parsed
            if is_pct:
                rhs_folded = rhs.strip().lower()
                match_eq = lambda v: (
                    ((nv := _Formulas._cell_as_num(v)) is not None and nv == target)
                    or (isinstance(v, str) and v not in _ERRORS and v.strip().lower() == rhs_folded)
                )
            else:
                match_eq = lambda v: (nv := _Formulas._cell_as_num(v)) is not None and nv == target
        elif (upper := rhs.upper()) in ("TRUE", "FALSE"):
            want_bool = upper == "TRUE"
            rhs_folded = rhs.lower()
            match_eq = lambda v: (
                (v is want_bool) if isinstance(v, bool) else (isinstance(v, str) and v.lower() == rhs_folded)
            )
        else:
            rhs_folded = rhs.lower()
            match_eq = lambda v: isinstance(v, str) and v.lower() == rhs_folded

        return (lambda v: not match_eq(v)) if op == "<>" else match_eq

    def _sum_filtered(self, sum_range: tuple, pairs: list[tuple[tuple, Any]], here: tuple,
                      mismatch_error: bool) -> float:
        _, _, sr1, sc1, sr2, sc2 = sum_range
        shape = (sr2 - sr1 + 1, sc2 - sc1 + 1)
        for crit_range, _ in pairs:
            _, _, cr1, cc1, cr2, cc2 = crit_range
            if (cr2 - cr1 + 1, cc2 - cc1 + 1) != shape:
                if mismatch_error:
                    raise _Failed("#VALUE!")
                raise _Unknown("SUMIF range and sum_range dimensions differ")
        specs: list[tuple[dict, int, int, Callable[[Any], bool]]] = []
        for crit_range, crit_tree in pairs:
            _, _, cr1, cc1, _, _ = crit_range
            matcher = self._criteria_matcher(self._scalar(crit_tree, here))
            crit_cells = self._cells(crit_range, here)
            for value in crit_cells.values():
                if not isinstance(value, (bool, int, float, str)):
                    raise _Unknown  # dates
            specs.append((crit_cells, cr1, cc1, matcher))
        sum_cells = self._cells(sum_range, here)
        matched: list[float] = []
        for (r, c), sval in sum_cells.items():
            dr, dc = r - sr1, c - sc1
            if all(matcher(crit_cells.get((cr1 + dr, cc1 + dc))) for crit_cells, cr1, cc1, matcher in specs):
                if isinstance(sval, str) and sval in _ERRORS:
                    raise _Failed(sval)
                if isinstance(sval, (int, float)) and not isinstance(sval, bool):
                    num = float(sval)
                    if not math.isfinite(num):
                        raise _Unknown
                    matched.append(num)
                elif not isinstance(sval, (bool, str)):
                    raise _Unknown  # dates
        return self._fsum(matched)

    @staticmethod
    def _text(value: Any) -> str:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value and not 1e-4 <= abs(value) < 1e15:
            raise _Unknown  # Excel may switch to its own exponent format
        return value if isinstance(value, str) else _label(value)

    def _args(self, args: list, here: tuple, least: int, most: int) -> list:
        """Evaluated arguments, None for those left out."""
        if not least <= len(args) <= most:
            raise _Unknown
        return [None if arg is None else self._scalar(arg, here) for arg in args] + [None] * (most - len(args))

    def _do_if(self, args: list, here: tuple) -> Any:
        if not 2 <= len(args) <= 3 or args[0] is None:
            raise _Unknown
        if self._number(self._scalar(args[0], here)):
            chosen = args[1]
        elif len(args) == 2:
            return False
        else:
            chosen = args[2]
        return 0 if chosen is None else self._scalar(chosen, here)

    def _do_and(self, args: list, here: tuple) -> bool:
        return all(self._logicals(args, here))

    def _do_or(self, args: list, here: tuple) -> bool:
        return any(self._logicals(args, here))

    def _do_not(self, args: list, here: tuple) -> bool:
        value, = self._args(args, here, 1, 1)
        return not self._logical(value)

    def _do_sum(self, args: list, here: tuple) -> float:
        return self._fsum(self._numbers(args, here))

    def _do_average(self, args: list, here: tuple) -> float:
        numbers = self._numbers(args, here)
        if not numbers:
            raise _Failed("#DIV/0!")
        result = self._fsum(numbers) / len(numbers)
        if not math.isfinite(result):
            raise _Failed("#NUM!")
        return result

    def _do_min(self, args: list, here: tuple) -> float:
        return min(self._numbers(args, here), default=0.0)

    def _do_max(self, args: list, here: tuple) -> float:
        return max(self._numbers(args, here), default=0.0)

    def _do_sumif(self, args: list, here: tuple) -> float:
        if not 2 <= len(args) <= 3 or args[0] is None or args[1] is None or args[0][0] != "range":
            raise _Unknown
        sum_range = args[0] if len(args) == 2 or args[2] is None else args[2]
        if sum_range[0] != "range":
            raise _Unknown
        return self._sum_filtered(sum_range, [(args[0], args[1])], here, mismatch_error=False)

    def _do_sumifs(self, args: list, here: tuple) -> float:
        if len(args) < 3 or (len(args) - 1) % 2 != 0 or args[0] is None or args[0][0] != "range":
            raise _Unknown
        pairs: list[tuple[tuple, Any]] = []
        for i in range(1, len(args), 2):
            crit_range, crit = args[i], args[i + 1]
            if crit_range is None or crit is None or crit_range[0] != "range":
                raise _Unknown
            pairs.append((crit_range, crit))
        return self._sum_filtered(args[0], pairs, here, mismatch_error=True)

    def _do_index(self, args: list, here: tuple) -> Any:
        if not 2 <= len(args) <= 3 or args[0] is None or args[0][0] != "range":
            raise _Unknown
        _, sheet, r1, c1, r2, c2 = args[0]
        nrows, ncols = r2 - r1 + 1, c2 - c1 + 1
        if len(args) == 2:
            if args[1] is None:
                raise _Unknown
            pos = self._number(self._scalar(args[1], here))
            if nrows == 1:
                row_num, col_num = 1.0, pos
            elif ncols == 1:
                row_num, col_num = pos, 1.0
            else:
                raise _Unknown("INDEX with one index on a 2D range returns an array")
        else:
            if args[1] is None:
                if nrows != 1:
                    raise _Unknown("INDEX with omitted row_num on multi-row range returns an array")
                row_num = 1.0
            else:
                row_num = self._number(self._scalar(args[1], here))
            if args[2] is None:
                if ncols != 1:
                    raise _Unknown("INDEX with omitted col_num on multi-column range returns an array")
                col_num = 1.0
            else:
                col_num = self._number(self._scalar(args[2], here))
        if row_num < 1 or col_num < 1:
            raise _Failed("#VALUE!")
        row_idx, col_idx = int(row_num), int(col_num)
        if row_idx > nrows or col_idx > ncols:
            raise _Failed("#REF!")
        target_r, target_c = r1 + row_idx - 1, c1 + col_idx - 1
        return self._scalar(("range", sheet, target_r, target_c, target_r, target_c), here)

    def _do_match(self, args: list, here: tuple) -> float:
        if not 2 <= len(args) <= 3 or args[0] is None or args[1] is None or args[1][0] != "range":
            raise _Unknown
        if len(args) == 2:
            raise _Unknown("MATCH default match_type=1 (approximate) is not supported")
        if args[2] is not None and self._number(self._scalar(args[2], here)) != 0.0:
            raise _Unknown("MATCH only supports exact match (match_type=0)")
        wanted = self._scalar(args[0], here)
        if wanted is None or (isinstance(wanted, str) and re.search(r"[*?~]", wanted)):
            raise _Unknown("MATCH wildcards or blank lookup_value are not supported")
        _, sheet, r1, c1, r2, c2 = args[1]
        if r1 != r2 and c1 != c2:
            raise _Failed("#N/A")
        cells = self._cells(args[1], here)
        for value in cells.values():
            if not isinstance(value, (bool, int, float, str)):
                raise _Unknown  # dates
        for r, c in sorted(cells):
            val = cells[r, c]
            if isinstance(val, str) and val in _ERRORS:
                continue
            if self._apply("=", val, wanted):
                return float((r - r1) + (c - c1) + 1)
        raise _Failed("#N/A")

    def _do_vlookup(self, args: list, here: tuple) -> Any:
        if len(args) != 4 or None in args[:3] or args[1][0] != "range":
            raise _Unknown("VLOOKUP requires exact match (range_lookup=FALSE or 0)")
        wanted, col = self._scalar(args[0], here), self._number(self._scalar(args[2], here))
        if args[3] is not None and self._number(self._scalar(args[3], here)):
            raise _Unknown("VLOOKUP approximate match is not supported")
        if wanted is None or (isinstance(wanted, str) and re.search(r"[*?~]", wanted)):
            raise _Unknown("VLOOKUP wildcards or blank lookup_value are not supported")
        _, sheet, r1, c1, r2, c2 = args[1]
        if col < 1:
            raise _Failed("#VALUE!")
        target = c1 + int(col) - 1
        if target > c2:
            raise _Failed("#REF!")
        keys = self._cells(("range", sheet, r1, c1, r2, c1), here)
        for value in keys.values():
            if not isinstance(value, (bool, int, float, str)):
                raise _Unknown  # dates
        for r, c in sorted(keys):
            val = keys[r, c]
            if isinstance(val, str) and val in _ERRORS:
                continue
            if self._apply("=", val, wanted):
                return self._scalar(("range", sheet, r, target, r, target), here)
        raise _Failed("#N/A")

    def _do_hlookup(self, args: list, here: tuple) -> Any:
        if len(args) != 4 or None in args[:3] or args[1][0] != "range":
            raise _Unknown
        wanted, row = self._scalar(args[0], here), self._number(self._scalar(args[2], here))
        if args[3] is not None and self._number(self._scalar(args[3], here)):
            raise _Unknown  # approximate match
        if wanted is None or isinstance(wanted, str) and re.search(r"[*?~]", wanted):
            raise _Unknown  # wildcards
        _, sheet, r1, c1, r2, c2 = args[1]
        target = r1 + int(row) - 1
        if row < 1:
            raise _Failed("#VALUE!")
        if target > r2:
            raise _Failed("#REF!")
        heads = self._cells(("range", sheet, r1, c1, r1, c2), here)
        for value in heads.values():
            if not isinstance(value, (bool, int, float, str)):
                raise _Unknown  # dates
        for r, c in sorted(heads):
            val = heads[r, c]
            if isinstance(val, str) and val in _ERRORS:
                continue
            if self._apply("=", val, wanted):
                return self._scalar(("range", sheet, target, c, target, c), here)
        raise _Failed("#N/A")

    def _do_abs(self, args: list, here: tuple) -> float:
        value, = self._args(args, here, 1, 1)
        result = abs(self._number(value))
        if not math.isfinite(result):
            raise _Failed("#NUM!")
        return result

    def _do_round(self, args: list, here: tuple) -> float:
        raw_num, raw_digits = self._args(args, here, 2, 2)
        num = self._number(raw_num)
        digits_f = self._number(raw_digits)
        if not math.isfinite(num) or not math.isfinite(digits_f):
            raise _Failed("#NUM!")
        if digits_f > 350:
            return num + 0.0
        if digits_f < -309:
            return 0.0
        digits = int(digits_f)
        with localcontext() as ctx:
            ctx.prec = 700
            dec = Decimal(str(num))
            quantum = Decimal(1).scaleb(-digits)
            rounded = dec.quantize(quantum, rounding=ROUND_HALF_UP)
        result = float(rounded) + 0.0
        if not math.isfinite(result):
            raise _Failed("#NUM!")
        return result

    def _do_substitute(self, args: list, here: tuple) -> str:
        text, old, new = map(self._text, self._args(args, here, 3, 3))
        return text.replace(old, new) if old else text

    def _do_address(self, args: list, here: tuple) -> str:
        row, col, form = self._args(args, here, 2, 3)
        r, c = int(self._number(row)), int(self._number(col))
        kind = 1 if len(args) == 2 or form is None else int(self._number(form))
        if not (1 <= r <= _MAX_ROW and 1 <= c <= _MAX_COL and 1 <= kind <= 4):
            raise _Failed("#VALUE!")
        name = _a1(r, c)
        letters = name.rstrip("0123456789")
        return ("$" if kind in (1, 3) else "") + letters + ("$" if kind in (1, 2) else "") + str(r)

    def _do_column(self, args: list, here: tuple) -> float:
        if not args:
            return float(here[2])
        if len(args) > 1 or args[0] is None or args[0][0] != "range":
            raise _Unknown
        return float(args[0][3])


def _open_xls(path: str) -> Any:
    try:
        import xlrd
    except ImportError:
        raise OpenGAMSError(f'{path}: reading .xls needs xlrd. Run pip install "opengams[excel]"') from None
    if os.path.getsize(path) > _MAX_UNZIPPED:
        raise OpenGAMSError(f"{path}: workbook is implausibly large")
    try:
        # formatting_info supplies merged ranges. Keep loader diagnostics out of JSON on stdout.
        book = xlrd.open_workbook(path, formatting_info=True, ragged_rows=True, logfile=sys.stderr)
    except Exception as exc:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                if "xl/workbook.xml" in archive.namelist():
                    suffix = ".xlsm" if "xl/vbaProject.bin" in archive.namelist() else ".xlsx"
                    raise OpenGAMSError(f"{path}: this is an {suffix} file. Rename it to end in {suffix}.") from exc
        raise OpenGAMSError(f"{path}: cannot read .xls workbook ({exc}). Check the format and remove any password.") from exc
    if not book.nsheets:
        raise OpenGAMSError(f"{path}: no worksheets in .xls workbook")
    return book


def _xls_sheet(book: Any, name: str) -> _Sheet:
    import xlrd

    ws = book.sheet_by_name(name)
    merged = [(c + 1, r + 1, end_c, end_r) for r, end_r, c, end_c in ws.merged_cells]
    sheet = _Sheet(name, {}, merged, set())
    for r in range(ws.nrows):
        for c, cell in enumerate(ws.row(r)):
            value = cell.value
            if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                continue
            at = r + 1, c + 1
            if cell.ctype == xlrd.XL_CELL_DATE:
                try:
                    date = xlrd.xldate_as_datetime(value, book.datemode)
                except (ValueError, OverflowError):
                    sheet.invalid_dates[at] = value
                    value = "#VALUE!"
                else:
                    sheet.serials[at] = value
                    value = date.time() if 0 <= value < 1 and not book.datemode else date
            elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                value = bool(value)
            elif cell.ctype == xlrd.XL_CELL_ERROR:
                value = xlrd.error_text_from_code.get(value, "#VALUE!")
            elif cell.ctype == xlrd.XL_CELL_TEXT and not value.strip():
                if not value:  # xlrd cannot distinguish an empty result from an unsaved formula result
                    sheet.empty_text.append(at)
                continue
            sheet.values[at] = value
    return sheet


class _Book:
    def __init__(self, path: str) -> None:
        self.path = path
        self.display_name = os.path.basename(path)
        self._sheets: dict[str, _Sheet] = {}
        self.acronyms: dict[str, tuple[str, float]] = {}
        self._xls = path.lower().endswith(".xls")
        if self._xls:
            self._book = _open_xls(path)
            self.titles = self._book.sheet_names()
            self.first = self.titles[0]
            self.epoch = dt.datetime(1904, 1, 1) if self._book.datemode else dt.datetime(1899, 12, 30)
            return
        openpyxl = _openpyxl()
        self._parts = checked_parts(path)
        with warnings.catch_warnings(), open(path, "rb") as file:  # openpyxl keeps a damaged file open: locked on Windows
            warnings.simplefilter("ignore")  # openpyxl warns about extensions that reading does not need
            self._book = openpyxl.load_workbook(file, data_only=True, keep_links=False)
        self.epoch = self._book.epoch
        self._names = _sheet_parts(self._parts)[1]
        self._formulas: Optional[_Formulas] = None
        self.titles = [ws.title for ws in self._book.worksheets]
        self.first = self.titles[0]

    def has(self, sheet: str) -> bool:
        return (sheet or self.first).lower() in map(str.lower, self.titles)

    def sheet(self, name: str, bounds: tuple[int, int, int, int] | None = None) -> _Sheet:
        name = name or self.first
        key = name.lower()
        if key not in self._sheets:
            title = next((s for s in self.titles if s.lower() == key), None)
            if title is None:
                raise OpenGAMSError(f"gdxxrw: {self.path}: no sheet named {name!r}. "
                                    f"Choose one of: {', '.join(self.titles)}")
            if self._xls:
                self._sheets[key] = _xls_sheet(self._book, title)
                return self._sheets[key]
            ws = self._book[title]
            # _cells holds only cells present in the file, iter_rows() would walk max_row x max_column
            values = {k: c.value for k, c in ws._cells.items()
                      if c.value is not None and not (isinstance(c.value, str) and not c.value.strip())}
            uncached = self._uncached(self._names[ws.title])
            merged = [m.bounds for m in ws.merged_cells.ranges]
            sheet = self._sheets[key] = _Sheet(ws.title, values, merged, uncached)
            shown = {k for k, v in values.items() if v == "#VALUE!" or isinstance(v, (dt.date, dt.time, dt.timedelta))}
            if shown:
                sheet.stored = _stored_numbers(self._parts[self._names[ws.title]], shown)
        sheet = self._sheets[key]
        # Leave unrelated formulas for later ranges. compute follows references across the workbook.
        for cell in sorted(sheet.uncached):
            if bounds:
                top, left, bottom, right = bounds
                if not (top <= cell[0] <= bottom and left <= cell[1] <= right):
                    continue
            value = self._stale().compute(key, cell)
            if value is not _Unknown:
                sheet.uncached.discard(cell)
                if not isinstance(value, str) or value.strip():
                    sheet.values[cell] = value
        return sheet

    def _stale(self) -> _Formulas:
        """The formulas without a result in the whole workbook, because formulas refer to other sheets."""
        if self._formulas is None:
            with warnings.catch_warnings(), open(self.path, "rb") as file:
                warnings.simplefilter("ignore")
                source = _openpyxl().load_workbook(file, keep_links=False)
            sheets = {}
            for ws in self._book.worksheets:
                cells = source[ws.title]._cells
                stale = self._uncached(self._names[ws.title])
                raw = {k: c.value for k, c in ws._cells.items() if c.value is not None}  # " " is not blank to a formula
                sheets[ws.title.lower()] = (raw, {k: cells[k].value for k in stale if k in cells})
            self._formulas = _Formulas(sheets, warning_limit=5)
        return self._formulas

    def _uncached(self, part: str) -> set:
        found = set()
        xml = self._parts[part].decode("utf-8", "replace")
        for attrs, body in re.findall(r"<(?:\w+:)?c\b([^>]*?)(?<!/)>(.*?)</(?:\w+:)?c>", xml, re.S):
            if re.search(r"<(?:\w+:)?f\b", body) and not re.search(r"<(?:\w+:)?v>[^<]", body) and 't="str"' not in attrs:
                ref = re.search(r'\br="([A-Z]+[0-9]+)"', attrs)
                if ref:
                    found.add(_cell(ref.group(1)))
        return found


def _stored_numbers(xml: bytes, wanted: set[tuple[int, int]]) -> dict[tuple[int, int], float]:
    """The numbers in the cells ``wanted`` as the file has them: openpyxl rounds those with a date format."""
    found = {}
    r = c = 0
    for event, node in ElementTree.iterparse(io.BytesIO(xml), ("start", "end")):
        tag = node.tag.rpartition("}")[2]
        if event == "start" and tag == "row":
            r, c = int(node.get("r") or r + 1), 0
        elif event == "end" and tag == "c":
            r, c = _cell(node.get("r")) if node.get("r") else (r, c + 1)
            if (r, c) in wanted and node.get("t", "n") == "n":
                found[r, c] = float(next(part.text for part in node if part.tag.endswith("}v")))
        elif event == "end" and tag == "row":
            node.clear()
    return found


def _label(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else format(value, ".15g")
    if isinstance(value, dt.datetime) and value.time() == dt.time():
        value = value.date()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    return str(value).strip()


_ACRONYM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_SPECIAL = {"eps": EPS, "na": NA, "undf": UNDF, "undef": UNDF, "inf": math.inf, "+inf": math.inf, "-inf": -math.inf}


def _number(value: Any, epoch: dt.datetime) -> Optional[float]:
    """The parameter value of a cell, None if it is not one."""
    if isinstance(value, bool):
        return -1.0 if value else 0.0  # GDXXRW's (Visual Basic) truth values
    if isinstance(value, (int, float)):
        return float(value) + 0.0 if math.isfinite(value) else None  # a stored -0.0 is zero, not EPS
    if isinstance(value, (dt.date, dt.time, dt.timedelta)):
        from openpyxl.utils.datetime import to_excel

        return float(to_excel(value, epoch))
    return _SPECIAL.get(str(value).strip().lower())


def _within(cells: dict, first: int, last: Optional[int], along: int, across: range, skip: int) -> list[int]:
    """Rows (along=0) or columns (along=1) of a block that have a label in one of ``across``.

    Without an end cell the block ends once more than ``skip`` empty ones follow each other.
    """
    used = sorted({key[along] for key in cells if key[1 - along] in across and key[along] >= first})
    if last is not None:
        return [i for i in used if i <= last]
    result, previous = [], first - 1
    for index in used:
        if index - previous - 1 > skip:
            break
        result.append(index)
        previous = index
    return result


def _dimensions(entry: _Entry) -> tuple[int, int]:
    rdim, cdim, dim = (entry.opts.get(k) for k in ("rdim", "cdim", "dim"))
    if rdim is None and cdim is None:
        if dim is None:
            rdim, cdim = 1, 0 if entry.kind == "dset" else 1
        else:
            cdim = 1 if dim > 1 else 0
            rdim = dim - cdim
    elif rdim is None:
        rdim = 0 if dim is None else dim - cdim
    elif cdim is None:
        cdim = 0 if dim is None else dim - rdim
    if rdim < 0 or cdim < 0 or rdim + cdim > 20 or (dim is not None and rdim + cdim != dim):
        raise OpenGAMSError(f"gdxxrw: {entry.name}: rdim, cdim and dim do not fit together")
    if entry.kind == "dset" and rdim + cdim != 1:
        raise OpenGAMSError(f"gdxxrw: dset {entry.name} needs exactly one of rdim=1 or cdim=1")
    return rdim, cdim


def _read(book: _Book, entry: _Entry, opts: dict, notes: _Notes, cells: Optional[list] = None) -> tuple[int, list[tuple[tuple, Any]]]:
    """The dimension and records (with duplicates) of one symbol; ``cells`` takes the entry, labels, row and column of each number."""
    if "rng" in entry.opts:
        sheet_name, row, col, last_row, last_col = _range(entry.opts["rng"])
    else:
        sheet_name, row, col, last_row, last_col = "", 1, 1, None, None
    rdim, cdim = _dimensions(entry)
    cmerge, skip = opts.get("cmerge", 0), opts.get("skipempty", 1)
    # A merged label can start outside the rectangle.
    bounds = None if cmerge else (row, col, last_row or _MAX_ROW, last_col or _MAX_COL)
    sheet = book.sheet(sheet_name, bounds)
    heads = sheet.filled() if cmerge else sheet.values
    data = sheet.filled() if cmerge == 2 else sheet.values
    top, left = row + cdim, col + rdim  # first data cell
    # Without labels in columns (rows) the data stand in one column (row), which the range may leave out.
    beyond = max(0, 0 if cdim else left - (last_col or _MAX_COL), 0 if rdim else top - (last_row or _MAX_ROW))
    if beyond > 1 or beyond == 1 and entry.kind == "par":
        raise OpenGAMSError(f"gdxxrw: {entry.name}: the range {entry.opts['rng']} ends before the "
                            + (f"numbers, which start at {_a1(top, left)}" if beyond == 1 else "labels do")
                            + ". Extend the range, or check rdim and cdim.")
    header_rows, label_cols = range(row, top), range(col, left)
    columns = _within(heads, left, last_col, 1, header_rows, skip) if cdim else [left]
    rows = _within(heads, top, last_row, 0, label_cols, skip) if rdim else [top]
    seen: set = set()  # cells this symbol takes something from
    bad: list[str] = []  # error cells used as labels

    def labels(cells: list[tuple[int, int]]) -> Optional[tuple]:
        # a blank among filled levels is the label "" (MANAGE-WB reads actPar(a,"depr",""))
        seen.update(cells)
        values = tuple(_label(heads.get(c)) for c in cells)
        if not _ERRORS.intersection(values):
            return values
        bad.append(_a1(*cells[0]))
        return None

    column_keys = [(c, labels([(r, c) for r in header_rows])) for c in columns]
    row_keys = [(r, labels([(r, c) for c in label_cols])) for r in rows]

    mode = entry.opts.get("values", "auto")
    if mode == "auto":
        mode = "yn" if rdim and cdim else "dense"
    squeeze = opts.get("squeeze", True)
    records = []
    unread: list[str] = []
    populated = False

    for r, row_key in row_keys:
        for c, column_key in column_keys:
            if row_key is None or column_key is None:
                continue
            key = row_key + column_key
            if beyond:  # labels alone
                records.append((key, ""))
                continue
            value = data.get((r, c))
            if entry.kind != "dset" and mode != "nodata" or opts.get("dsettext"):
                seen.add((r, c))
            if entry.kind == "par":
                if value is None:
                    continue
                populated = True
                number = sheet.number((r, c), value, book.epoch)
                if opts.get("acronyms"):
                    if number is None and _ACRONYM_NAME.fullmatch(str(value).strip()):
                        name = str(value).strip()
                        _, number = book.acronyms.setdefault(name.lower(), (name, ACRONYM * (len(book.acronyms) + 1)))
                    elif number is not None and ACRONYM <= number < math.inf:
                        raise OpenGAMSError(f"gdxxrw: {sheet.name}!{_a1(r, c)}: number reserved for acronyms")
                if number is None:
                    unread.append(f"{sheet.name}!{_a1(r, c)}={str(value)[:20]!r}")
                    number = UNDF
                if number == 0.0 and not is_eps(number) and squeeze:
                    continue
                records.append((key, number))
                if cells is not None:
                    cells.append((entry, key, r, c))
                continue
            text = _label(value)
            if entry.kind == "dset":
                text = text if opts.get("dsettext") else ""
            elif mode == "yn":
                if not text or text.lower() in ("0", "n", "no", "false"):
                    continue
                text = ""
            elif mode == "sparse" and not text:
                continue
            elif mode == "nodata":
                text = ""
            text = " ".join(text.splitlines())
            if len(text.encode()) > 255:
                text = text.encode()[:255].decode(errors="ignore")
                notes.warn(f"{entry.name}: explanatory text at {sheet.name}!{_a1(r, c)} cut to 255 bytes")
            records.append((key, text))
    # also the rows and columns that ended the block: a label formula without a result looks blank
    end_row = last_row or max(rows, default=top) + skip + 1
    end_col = last_col or max(columns, default=left) + skip + 1
    sheet.check_xls(book.display_name, notes, (row, col, last_row or (end_row if rdim else top),
                                               last_col or (end_col if cdim else left)), seen)
    if entry.kind == "par":
        used_rows, used_cols = set(rows), set(columns)
        skipped = []
        numbers = []
        after_gap = None
        for (r, c), value in sheet.values.items():
            if last_row is None and rdim and r > end_row and c in used_cols:
                if after_gap is None or r < after_gap:
                    after_gap = r
            elif (top <= r <= (end_row if rdim else top) and left <= c <= (end_col if cdim else left)
                  and (r not in used_rows or c not in used_cols)):
                number = sheet.number((r, c), value, book.epoch)
                if number is not None:
                    numbers.append(number)
                    if len(skipped) < 5:
                        skipped.append(_a1(r, c))
        if after_gap is not None:
            notes.notice(f"{book.display_name}: {entry.name}: stopped at empty rows on {sheet.name}. "
                         f"Row {after_gap} is the first populated row not read. Give an end cell or increase skipEmpty.")
        if skipped:
            try:
                total = f"{math.fsum(x for x in numbers if math.isfinite(x)):.15g}"
            except OverflowError:
                total = "outside numeric range"
            notes.notice(f"{book.display_name}: {entry.name}: missing row or column label on {sheet.name}. "
                         f"Skipped {len(numbers)} value(s), first at {', '.join(skipped)} (numeric sum {total}). "
                         "Fill the missing labels or narrow the range.")
        if not populated and not skipped:
            notes.notice(f"{book.display_name}: {entry.name}: no data in {sheet.name} at {_a1(row, col)}. Check the range.")
    missing = sorted(
        (r, c) for r, c in sheet.uncached
        if row <= r <= end_row and col <= c <= end_col and ((r, c) in seen or r not in rows or c not in columns)
    )
    if missing:
        def problem(cell: tuple[int, int]) -> str:
            reason = book._stale().failures.get((sheet.name.lower(), *cell))
            return f"{sheet.name}!{_a1(*cell)}" + (f" ({reason})" if reason else "")

        # A missing label can exclude the entire row or column from 'seen'.
        required = [(r, c) for r, c in missing if (r, c) in seen
                    or c in label_cols and any((r, j) in data for j in columns)
                    or r in header_rows and any((i, c) in data for i in rows)]
        stop = last_row is not None and bool(required)
        affected = required if stop else missing
        message = (f"{book.display_name}: {entry.name}: {len(affected)} formula cell(s) without a stored result that "
                   f"OpenGAMS cannot compute, first {', '.join(map(problem, affected[:5]))}. "
                   "Recalculate and save the workbook in Excel.")
        if stop:
            raise OpenGAMSError(f"gdxxrw: {message}")
        notes.warn(f"{message} Uncomputed cells were read as blank.")
    if bad:
        notes.warn(f"{entry.name}: {len(bad)} row(s)/column(s) with an Excel error as label skipped, "
                   f"first at {sheet.name}!{bad[0]}")
    if unread:
        notes.warn(f"{entry.name}: {book.display_name}: {len(unread)} cell(s) are not numbers, stored as Undf: "
                   f"{', '.join(unread[:5])}. Use numeric cells in Excel, or NA for missing values.")
    return rdim + cdim, records


def _index(book: _Book, where: str, command: _Command, notes: _Notes) -> None:
    """Append the symbols listed on an index sheet to the command."""
    sheet_name, row, col, last_row, _ = _range(where)
    sheet = book.sheet(sheet_name)
    sheet.check_xls(book.display_name, notes, (row, col, last_row or _MAX_ROW, _MAX_COL))
    lines: dict[int, dict[int, str]] = {}
    for (r, c), value in sheet.values.items():
        if r >= row and c >= col and (last_row is None or r <= last_row):
            lines.setdefault(r, {})[c - col] = _label(value)
    heads = {c: text.lower() for c, text in lines.pop(row, {}).items() if c >= 3}
    persistent: dict[str, Any] = {}
    for r in sorted(lines):
        line = lines[r]
        options = {}
        for c, value in sorted(line.items()):
            if c < 3 or not value:
                continue
            key, _, value = (heads[c], "=", value) if c in heads else value.partition("=")
            option = _option(key, value)
            if option:
                options[option[0]] = option[1]
        kind = line.get(0, "").lower()
        if not kind:
            persistent.update(options)
            continue
        if kind not in _KINDS or not line.get(1):
            raise OpenGAMSError(f"gdxxrw: index sheet {sheet.name} row {r}: expected par, set or dset and a name")
        name, location = line[1], line.get(2, "")
        if location:
            target = _range(location)[0]
            if not book.has(target):
                notes.warn(f"index: no sheet for {name} ({location}), skipped")
                continue
            options["rng"] = location
        elif (r, col + 2) in sheet.uncached:
            raise OpenGAMSError(f"gdxxrw: {sheet.name}!{_a1(r, col + 2)}: the range is a formula without a result")
        else:
            notes.warn(f"index: {name} has no range, reading the first sheet")
        command.entries.append(_Entry(kind, name, opts={**persistent, **options}))


def _create_output_folder(target: str) -> None:
    path = Path(target)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        for folder in path.parents:
            if folder.is_file():
                raise OpenGAMSError(f"gdxxrw: {folder} is a file, not a folder. Choose another output folder.") from exc
        raise


def _to_gdx(source: str, target: str, command: _Command, notes: _Notes) -> None:
    from .binary import write_gdx

    book = _Book(source)
    if not os.path.isabs(command.opts["i"]):
        book.display_name = command.opts["i"]
    if "index" in command.opts:
        _index(book, command.opts["index"], command, notes)
    entries = _without_unranged(command.entries, notes)
    if not entries:
        raise OpenGAMSError("gdxxrw: no symbols to read (give par=, set=, dset= or index=)")
    symbols = _symbols(book, command, entries, notes)
    _create_output_folder(target)
    write_gdx(target, symbols, acronyms=[name for name, _ in book.acronyms.values()])
    notes.append(f"read {len(symbols)} symbol(s) from {source} into {target}")


def _symbols(book: _Book, command: _Command, entries: list[_Entry], notes: _Notes, cells: Optional[list] = None) -> list[GdxSymbol]:
    """The symbols as they go into the GDX file; ``cells`` as in :func:`_read`."""
    symbols: dict[str, GdxSymbol] = {}
    spellings: dict[str, dict] = {}
    duplicates: dict[str, int] = {}
    for entry in entries:
        if entry.kind in ("var", "equ") or entry.suffix:
            raise OpenGAMSError(f"gdxxrw: {entry.name}: variables and equations cannot be read from Excel")
        if any(entry.opts.get(k) for k in ("merge", "clear")):
            raise OpenGAMSError("gdxxrw: merge and clear apply to writing only")
        opts = {**command.opts, **entry.opts}
        dim, records = _read(book, entry, opts, notes, cells)
        kind = "par" if entry.kind == "par" else "set"
        name = entry.name.lower()
        symbol = symbols.setdefault(name, GdxSymbol(entry.name, kind, dim, domain=["*"] * dim))
        if (symbol.kind, symbol.dim) != (kind, dim):
            raise OpenGAMSError(f"gdxxrw: {entry.name} is listed twice with different type or dimension")
        seen = spellings.setdefault(name, {})
        for key, value in records:
            folded = tuple(fold_label(label) for label in key)
            if folded not in seen:
                seen[folded] = key
                symbol.records[key] = value
            elif entry.kind != "dset":
                duplicates[name] = duplicates.get(name, 0) + 1
                if duplicates[name] > opts.get("maxdupeerrors", 0):
                    raise OpenGAMSError(
                        f"gdxxrw: {entry.name}: duplicate record ({', '.join(key)}), "
                        f"more than maxDupeErrors={opts.get('maxdupeerrors', 0)}"
                    )
    for name, count in duplicates.items():
        notes.warn(f"{symbols[name].name}: {count} duplicate record(s), first one kept")
    return list(symbols.values())


# ---------------------------------------------------------------------------------- writing a workbook


def _children(node: Any, tag: str) -> list:
    return [n for n in node.childNodes if n.nodeType == n.ELEMENT_NODE and n.localName == tag]


def _serialize(doc: Any) -> bytes:
    """minidom writes newlines in attributes literally, which a reparse would turn into blanks."""
    marks = {"\t": "\ue009", "\n": "\ue00a", "\r": "\ue00d"}
    stack = [doc.documentElement]
    while stack:
        node = stack.pop()
        if node.nodeType == node.ELEMENT_NODE:
            for attr in node.attributes.values():
                attr.value = attr.value.translate(str.maketrans(marks))
            stack.extend(node.childNodes)
        elif node.nodeType == node.TEXT_NODE:
            node.data = node.data.replace("\r", marks["\r"])
    data = doc.toxml(encoding="UTF-8")
    for char, mark in marks.items():
        data = data.replace(mark.encode(), f"&#{ord(char)};".encode())
    return data


class _SheetXml:
    def __init__(self, data: bytes, name: str) -> None:
        self.name = name
        self.doc = minidom.parseString(data)
        self.root = self.doc.documentElement
        self.data = _elements(self.root, "sheetData")[0]
        self.prefix = f"{self.data.prefix}:" if self.data.prefix else ""
        self.rows: dict[int, Any] = {}
        self.cells: dict[tuple[int, int], Any] = {}
        self.arrays: list[str] = []  # the cells of each formula that fills several
        self._shared: Optional[dict[str, list]] = None  # shared formula index -> cells copying it
        self.written: set[tuple[int, int]] = set()  # holds a value from this run
        self.touched: set[tuple[int, int]] = set()
        self.covered: list[tuple[int, int, int, int]] = []  # areas that a table replaces as a whole
        r = 0
        for row in _children(self.data, "row"):
            r = int(row.getAttribute("r") or r + 1)
            row.setAttribute("r", str(r))
            self.rows[r] = row
            c = 0
            for cell in _children(row, "c"):
                c = _cell(cell.getAttribute("r"))[1] if cell.getAttribute("r") else c + 1
                cell.setAttribute("r", _a1(r, c))
                self.cells[r, c] = cell
                for formula in _children(cell, "f"):
                    if formula.getAttribute("t") in ("array", "dataTable") and formula.getAttribute("ref"):
                        self.arrays.append(formula.getAttribute("ref"))
        self.styles = [(int(c.getAttribute("min")), int(c.getAttribute("max")), c.getAttribute("style"))
                       for c in _elements(self.root, "col") if c.getAttribute("style")]

    def _element(self, tag: str) -> Any:
        return self.doc.createElementNS(_NS, self.prefix + tag)

    def content(self) -> list[tuple[int, int]]:
        return [k for k, cell in self.cells.items() if any(_children(cell, t) for t in ("f", "v", "is"))]

    def _unshare(self, master: Any, formula: Any) -> None:
        """Give every user of a shared formula its own copy before the master disappears."""
        from openpyxl.formula.translate import Translator

        if self._shared is None:
            self._shared = {}
            for cell in self.cells.values():
                for other in _children(cell, "f"):
                    if other.getAttribute("t") == "shared" and not other.firstChild:
                        self._shared.setdefault(other.getAttribute("si"), []).append(cell)
        source = Translator("=" + formula.firstChild.data, origin=master.getAttribute("r"))
        for cell in self._shared.pop(formula.getAttribute("si"), ()):
            for other in _children(cell, "f"):  # gone if the cell was overwritten meanwhile
                other.appendChild(self.doc.createTextNode(source.translate_formula(cell.getAttribute("r"))[1:]))
                for name in ("t", "si"):
                    other.removeAttribute(name)

    def put(self, r: int, c: int, value: Any) -> None:
        """Set a cell to a str, a float or nothing, keeping its format."""
        self.touched.add((r, c))
        cell = self.cells.get((r, c))
        if cell is None:
            if value is None:
                return
            row = self.rows.get(r)
            if row is None:
                row = self.rows[r] = self._element("row")
                row.setAttribute("r", str(r))
                self.data.appendChild(row)
            cell = self.cells[r, c] = row.appendChild(self._element("c"))
            cell.setAttribute("r", _a1(r, c))
            style = row.getAttribute("s") if row.getAttribute("customFormat") in ("1", "true") else next(
                (s for low, high, s in self.styles if low <= c <= high), "")
            if style:
                cell.setAttribute("s", style)
        for formula in _children(cell, "f"):
            if formula.getAttribute("t") == "shared" and formula.firstChild:
                self._unshare(cell, formula)
        for tag in ("f", "v", "is"):
            for child in _children(cell, tag):
                cell.removeChild(child)
        for name in ("t", "cm", "vm"):
            if cell.hasAttribute(name):
                cell.removeAttribute(name)
        if value is None:
            return
        self.written.add((r, c))
        if isinstance(value, str):
            if _BAD_XML.search(value):
                raise OpenGAMSError(f"gdxxrw: text {value!r} cannot be stored in Excel")
            cell.setAttribute("t", "inlineStr")
            text = self._element("t")
            text.setAttribute("xml:space", "preserve")
            text.appendChild(self.doc.createTextNode(value))
            cell.appendChild(self._element("is")).appendChild(text)
        else:
            cell.appendChild(self._element("v")).appendChild(self.doc.createTextNode(repr(float(value))))

    def _check_areas(self) -> None:
        """Refuse what would destroy a formula of several cells in part, or write where Excel shows nothing."""
        def inside(at: tuple[int, int], area: tuple[int, int, int, int]) -> bool:
            return area[0] <= at[0] <= area[2] and area[1] <= at[1] <= area[3]

        for ref in self.arrays:
            _, r1, c1, r2, c2 = _range(ref)
            area = r1, c1, r2 or r1, c2 or c1
            if any(whole[0] <= area[0] and whole[1] <= area[1] and area[2] <= whole[2] and area[3] <= whole[3] for whole in self.covered):
                continue
            if any(inside(at, area) for at in self.touched) and not all(
                (r, c) in self.touched or any(inside((r, c), whole) for whole in self.covered)
                for r in range(area[0], area[2] + 1) for c in range(area[1], area[3] + 1)
            ):
                raise OpenGAMSError(f"gdxxrw: {self.name}!{ref} holds one formula for all its cells, and the output covers "
                                    "only part of them. Choose a range beside them, or one that covers them all.")
        for merge in _elements(self.root, "mergeCell"):
            _, r1, c1, r2, c2 = _range(merge.getAttribute("ref"))
            area = r1, c1, r2 or r1, c2 or c1
            lost = min((at for at in self.written if at != (r1, c1) and inside(at, area)), default=None)
            if lost:
                raise OpenGAMSError(f"gdxxrw: cannot write to {self.name}!{_a1(*lost)}: it belongs to the merged cells "
                                    f"{merge.getAttribute('ref')}, and Excel shows only {_a1(r1, c1)}. "
                                    "Unmerge the cells in Excel or choose another range.")

    def save(self) -> bytes:
        self._check_areas()
        by_row: dict[int, list[int]] = {}
        for r, c in self.cells:
            by_row.setdefault(r, []).append(c)
        for r in sorted(self.rows):  # appendChild moves a node: this restores the required order
            row = self.data.appendChild(self.rows[r])
            for c in sorted(by_row.get(r, ())):
                row.appendChild(self.cells[r, c])
            if row.hasAttribute("spans"):
                row.removeAttribute("spans")
        if self.cells:
            rows, columns = [k[0] for k in self.cells], [k[1] for k in self.cells]
            for dimension in _elements(self.root, "dimension"):
                dimension.setAttribute("ref", f"{_a1(min(rows), min(columns))}:{_a1(max(rows), max(columns))}")
        return _serialize(self.doc)


class _Workbook:
    """Edits a workbook in place: parts that are not written to stay byte for byte."""

    def __init__(self, parts: dict[str, bytes]) -> None:
        self.parts = parts
        self.part, self.names = _sheet_parts(parts)
        self.sheets: dict[str, _SheetXml] = {}  # by part name
        folder, _, base = self.part.rpartition("/")
        self.folder, self.rels = folder, f"{folder}/_rels/{base}.rels"

    def sheet(self, name: str) -> _SheetXml:
        if not name:
            part = next(iter(self.names.values()))
        else:
            part = next((p for n, p in self.names.items() if n.lower() == name.lower()), "")
            if not part:
                part = self._new_sheet(name)
        if part not in self.sheets:
            self.sheets[part] = _SheetXml(self.parts[part], name or next(iter(self.names)))
        return self.sheets[part]

    def _new_sheet(self, name: str) -> str:
        if len(name) > 31 or re.search(r"[\[\]:*?/\\]", name) or _BAD_XML.search(name):
            raise OpenGAMSError(f"gdxxrw: invalid sheet name {name!r}")
        number = 1
        while f"{self.folder}/worksheets/sheet{number}.xml" in self.parts:
            number += 1
        part = f"{self.folder}/worksheets/sheet{number}.xml"
        self.parts[part] = f'<worksheet xmlns="{_NS}"><sheetData/></worksheet>'.encode()
        rels = minidom.parseString(self.parts[self.rels])
        rel = rels.documentElement.appendChild(rels.createElement("Relationship"))
        rel.setAttribute("Id", f"rIdGdx{number}")
        rel.setAttribute("Type", f"{_REL_NS}/worksheet")
        rel.setAttribute("Target", f"/{part}")
        self.parts[self.rels] = _serialize(rels)
        types = minidom.parseString(self.parts["[Content_Types].xml"])
        override = types.documentElement.appendChild(types.createElement("Override"))
        override.setAttribute("PartName", f"/{part}")
        override.setAttribute("ContentType",
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml")
        self.parts["[Content_Types].xml"] = _serialize(types)
        book = minidom.parseString(self.parts[self.part])
        sheets = _elements(book, "sheets")[0]
        sheet = sheets.appendChild(book.createElementNS(_NS, f"{sheets.prefix}:sheet" if sheets.prefix else "sheet"))
        sheet.setAttribute("name", name)
        ids = [int(s.getAttribute("sheetId")) for s in _elements(sheets, "sheet") if s.getAttribute("sheetId")]
        sheet.setAttribute("sheetId", str(max(ids, default=0) + 1))
        sheet.setAttribute("xmlns:gdx", _REL_NS)
        sheet.setAttributeNS(_REL_NS, "gdx:id", f"rIdGdx{number}")
        self.parts[self.part] = _serialize(book)
        self.names[name] = part
        return part

    def _recalculate_on_open(self) -> None:
        book = minidom.parseString(self.parts[self.part])
        root = book.documentElement
        found = _children(root, "calcPr")
        if found:
            calc = found[0]
        else:
            calc = book.createElementNS(_NS, f"{root.prefix}:calcPr" if root.prefix else "calcPr")
            later = ("oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr", "smartTagTypes",
                     "webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst")
            root.insertBefore(calc, next((n for n in root.childNodes if n.localName in later), None))
        calc.setAttribute("fullCalcOnLoad", "1")
        self.parts[self.part] = _serialize(book)
        # a calculation chain that names a cell which lost its formula makes Excel "repair" the file
        if self.parts.pop(f"{self.folder}/calcChain.xml", None) is not None:
            for name in (self.rels, "[Content_Types].xml"):
                doc = minidom.parseString(self.parts[name])
                for node in list(doc.documentElement.childNodes):
                    if node.nodeType == node.ELEMENT_NODE and "calcChain" in (
                        node.getAttribute("Target") + node.getAttribute("PartName")
                    ):
                        doc.documentElement.removeChild(node)
                self.parts[name] = _serialize(doc)

    def save(self, path: str) -> None:
        for part, sheet in self.sheets.items():
            self.parts[part] = sheet.save()
        self._recalculate_on_open()
        temp = f"{path}.{os.urandom(6).hex()}.tmp"
        try:
            with zipfile.ZipFile(temp, "x", zipfile.ZIP_DEFLATED) as archive:
                for name, data in self.parts.items():
                    archive.writestr(name, data)
            if os.path.exists(path):
                shutil.copymode(path, temp)
            os.replace(temp, path)
        except PermissionError as exc:
            raise OpenGAMSError(f"Cannot write {path}. Close the workbook in Excel and check write permissions.") from exc
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def _blank_workbook(title: str) -> dict[str, bytes]:
    book = _openpyxl().Workbook()
    book.active.title = title
    buffer = io.BytesIO()
    book.save(buffer)
    with zipfile.ZipFile(buffer) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


def _cell_value(entry: _Entry, symbol: GdxSymbol, record: Any, opts: dict) -> Any:
    """What a record puts in its cell: a str, a float or None."""
    if symbol.kind == "set":
        mode = entry.opts.get("values", "auto")
        if mode == "auto":
            mode = opts["set_mode"]
        if mode == "nodata":
            return None
        return "Y" if mode == "yn" else record or None
    if symbol.kind == "par":
        value = record
    else:
        position = FIELDS.index(_SUFFIXES[entry.suffix])
        value = record[position]
        default = VAR_DEFAULTS[symbol.subtype or "free"] if symbol.kind == "var" else (0.0, 0.0)
        if opts.get("squeeze", True) and position < len(default) and value == default[position] and not is_eps(value):
            return None
    if ACRONYM <= value < math.inf and "acronym_names" in opts:
        name = opts["acronym_names"][round(value / ACRONYM) - 1]
        if not opts.get("acronyms"):
            raise OpenGAMSError(f"gdxxrw: {entry.name} contains the acronym {name!r}. Use acronyms=1 to write its name.")
        if name.lower() in _SPECIAL or not _ACRONYM_NAME.fullmatch(name):
            raise OpenGAMSError(f"gdxxrw: acronyms=1 cannot preserve {name!r} in Excel. Rename the acronym or use GDX.")
        return name
    if written_name(value) == "EPS":
        key = "epsout"
    elif is_na(value):
        key = "naout"
    elif value != value:
        key = "undfout"
    elif math.isinf(value):
        key = "pinfout" if value > 0 else "minfout"
    elif value == 0.0 and "zeroout" in opts:
        key = "zeroout"
    else:
        return float(value)
    text = opts.get(key, _OUT[key])
    try:
        number = float(text)
    except ValueError:
        return text
    return number if math.isfinite(number) else text


def _write_symbol(sheet: _SheetXml, old: Optional[_Book], entry: _Entry, symbol: GdxSymbol, order: dict,
                  opts: dict, notes: _Notes, target: str = "") -> None:
    rng = entry.opts.get("rng")
    sheet_name, row, col, last_row, last_col = _range(rng) if rng else ("", 1, 1, None, None)
    rdim, cdim = entry.opts.get("rdim"), entry.opts.get("cdim")
    if rdim is None and cdim is None:
        cdim = min(symbol.dim, 1)
    if rdim is None:
        rdim = symbol.dim - cdim
    if cdim is None:
        cdim = symbol.dim - rdim
    if rdim < 0 or cdim < 0 or rdim + cdim != symbol.dim or entry.opts.get("dim", symbol.dim) != symbol.dim:
        raise OpenGAMSError(f"gdxxrw: {symbol.name} has dimension {symbol.dim}, rdim/cdim do not fit")
    opts = {**opts, "set_mode": "yn" if rdim and cdim else "dense"}
    top, left = row + cdim, col + rdim

    def place(label: str) -> int:
        return order.get(fold_label(label), len(order))

    values = {}
    row_keys, column_keys = {}, {}  # folded key -> key
    for key, record in symbol.records.items():
        head, tail = key[:rdim], key[rdim:]
        row_fold, column_fold = tuple(map(fold_label, head)), tuple(map(fold_label, tail))
        row_keys.setdefault(row_fold, head)
        column_keys.setdefault(column_fold, tail)
        values[row_fold, column_fold] = _cell_value(entry, symbol, record, opts)
    if not symbol.dim and not values and symbol.kind == "par":  # a zero scalar has no record
        values[(), ()] = _cell_value(entry, symbol, 0.0, opts)
        row_keys[()] = column_keys[()] = ()

    merge, clear = entry.opts.get("merge"), entry.opts.get("clear")
    if merge or clear:
        if not cdim and left > (last_col or _MAX_COL) or not rdim and top > (last_row or _MAX_ROW):
            raise OpenGAMSError(f"gdxxrw: {symbol.name} does not fit into the range {rng}")
        rows_at: dict[tuple, int] = {}
        columns_at: dict[tuple, int] = {}
        if old is not None and old.has(sheet_name):
            found = old.sheet(sheet_name)
            cells, skip = found.filled() if opts.get("cmerge") else found.values, opts.get("skipempty", 1)
            columns = _within(cells, left, last_col, 1, range(row, top), skip) if cdim else [left]
            rows = _within(cells, top, last_row, 0, range(col, left), skip) if rdim else [top]
            row_labels = [tuple(fold_label(_label(cells.get((r, c)))) for c in range(col, left)) for r in rows]
            column_labels = [tuple(fold_label(_label(cells.get((r, c)))) for r in range(row, top)) for c in columns]
            rows_at, columns_at = dict(zip(row_labels, rows)), dict(zip(column_labels, columns))
            for labels, used, line in ((row_labels, row_keys, "row"), (column_labels, column_keys, "column")):
                for key, count in Counter(labels).items() if len(set(labels)) < len(labels) else ():
                    if count > 1 and key in used:
                        notes.warn(f"{symbol.name}: {count} {line}s have the label '{'.'.join(used[key])}'. Only the last one gets the new value, "
                                   f"the others {'are empty now' if clear else 'keep their old one'}")
            if clear:
                for r in rows:
                    for c in columns:
                        if (r, c) not in sheet.written:
                            sheet.put(r, c, None)
        written = 0
        for (row_fold, column_fold), value in values.items():
            r, c = rows_at.get(row_fold), columns_at.get(column_fold)
            if r is not None and c is not None:
                sheet.put(r, c, value)
                written += 1
        if written < len(values):
            notes.warn(f"{symbol.name}: {len(values) - written} record(s) have no matching labels in the sheet "
                       f"and were not written")
        return

    def ordered(keys: dict) -> list:
        return sorted(keys, key=lambda k: tuple(map(place, keys[k])))

    rows, columns = ordered(row_keys), ordered(column_keys)
    bottom = top + (len(rows) if rdim else 1) - 1
    right = left + (len(columns) if cdim else 1) - 1
    if bottom > (last_row or _MAX_ROW) or right > (last_col or _MAX_COL):
        raise OpenGAMSError(f"gdxxrw: {symbol.name} does not fit into the range {rng or 'of the sheet'}")
    if rng and not entry.opts.get("overlay"):
        sheet.covered.append((row, col, last_row or _MAX_ROW, last_col or _MAX_COL))
        # no old rows or columns may survive; without rng that would wipe the first sheet
        clear = [(r, c) for r, c in sheet.content()
                 if row <= r <= (last_row or _MAX_ROW) and col <= c <= (last_col or _MAX_COL)
                 and (r, c) not in sheet.written]
        extra = [(r, c) for r, c in clear if r > bottom or c > right]
        if extra:
            end = _a1(last_row or max(r for r, _ in clear), last_col or max(c for _, c in clear))
            notes.warn(f"{target}: {sheet.name}!{_a1(row, col)}:{end} will clear {len(extra)} occupied "
                       f"cell(s) outside {symbol.name}, including {_a1(*extra[0])}. "
                       "Limit the output range to the table or choose a new sheet.")
        for r, c in clear:
            sheet.put(r, c, None)
    for j, column_fold in enumerate(columns):
        for k, label in enumerate(column_keys[column_fold]):
            sheet.put(row + k, left + j, label or None)
    for i, row_fold in enumerate(rows):
        for k, label in enumerate(row_keys[row_fold]):
            sheet.put(top + i, col + k, label or None)
        if entry.opts.get("overlay"):  # no old value may show through a gap of the table
            for j in range(len(columns)):
                sheet.put(top + i, left + j, None)
    row_at = {key: top + i for i, key in enumerate(rows)}
    column_at = {key: left + j for j, key in enumerate(columns)}
    for (row_fold, column_fold), value in values.items():
        if value is not None:
            sheet.put(row_at[row_fold], column_at[column_fold], value)


def _to_excel(source: str, target: str, command: _Command, notes: _Notes) -> None:
    from .binary import GdxFile

    require_openpyxl("gdxxrw")
    if "index" in command.opts:
        raise OpenGAMSError("gdxxrw: index= is only supported when reading Excel")
    entries = _without_unranged(command.entries, notes)
    if not entries:
        raise OpenGAMSError("gdxxrw: no symbols to write (give par=, set=, var= or equ=)")
    with GdxFile(source) as gdx:
        if gdx._acronyms:
            names = list(gdx._acronyms.values())
            gdx.acronyms = [name.lower() for name in names]
            command.opts["acronym_names"] = names
        order = {fold_label(label): i for i, label in enumerate(gdx.uels)}
        loaded = []
        for entry in entries:
            found = gdx.symbols.follow(entry.name)
            if found is None:
                raise OpenGAMSError(f"gdxxrw: {source}: no symbol named {entry.name!r}")
            symbol = gdx.load(found.name)
            variable = symbol.kind in ("var", "equ")
            expected = {"par": ("par", "var", "equ"), "set": ("set",), "var": ("var",), "equ": ("equ",)}
            if symbol.kind not in expected.get(entry.kind, ()) or variable != bool(entry.suffix):
                hint = " (name a field such as .l)" if variable and not entry.suffix else ""
                raise OpenGAMSError(f"gdxxrw: {entry.kind}={entry.name} does not fit a {symbol.kind}{hint}")
            loaded.append((entry, symbol))

    target = os.path.realpath(target)
    exists = os.path.exists(target)
    if not exists and not target.lower().endswith(".xlsx"):
        raise OpenGAMSError(f"gdxxrw: cannot create a new macro workbook {target}")
    first = next((s for s in (_range(e.opts["rng"])[0] for e, _ in loaded if "rng" in e.opts) if s), "Sheet1")
    book = _Workbook(_parts(target) if exists else _blank_workbook(first))
    needs_labels = any(e.opts.get("merge") or e.opts.get("clear") for e, _ in loaded)
    old = _Book(target) if exists and needs_labels else None
    shown = command.opts.get("o") or os.path.basename(target)
    if os.path.isabs(shown):
        shown = os.path.basename(shown)
    for entry, symbol in loaded:
        sheet = book.sheet(_range(entry.opts["rng"])[0] if "rng" in entry.opts else "")
        _write_symbol(sheet, old, entry, symbol, order, {**command.opts, **entry.opts}, notes, shown)
    _create_output_folder(target)
    book.save(target)
    notes.append(f"wrote {len(loaded)} symbol(s) from {source} into {target}")


def overlay(path: str, items: list[tuple[GdxSymbol, str, int]]) -> None:
    """Write (symbol, range, rdim) over the cells of a workbook, new or old; other cells stay, as with GAMS Connect."""
    check_excel_output(path)
    require_openpyxl("Excel overlay")
    path = os.path.realpath(path)
    first = _range(items[0][1])[0] or "Sheet1" if items else "Sheet1"
    book = _Workbook(_parts(path) if os.path.exists(path) else _blank_workbook(first))
    texts = {"epsout": "EPS", "naout": "NA", "pinfout": "INF", "minfout": "-INF", "undfout": "UNDEF"}
    for symbol, where, rdim in items:
        entry = _Entry("par", symbol.name, opts={"rng": where, "rdim": rdim, "overlay": True})
        _write_symbol(book.sheet(_range(where)[0]), None, entry, symbol, {}, texts, _Notes())
    book.save(path)


def put_cells(path: str, cells: list[tuple[str, int, int, Any]]) -> None:
    """Set single cells (sheet, row, column, text or number) of a workbook, new or old."""
    check_excel_output(path)
    require_openpyxl("Excel cell update")
    path = os.path.realpath(path)
    book = _Workbook(_parts(path) if os.path.exists(path) else _blank_workbook(cells[0][0]))
    for sheet, row, column, value in cells:
        book.sheet(sheet).put(row, column, value)
    book.save(path)


# ---------------------------------------------------------------------------------- entry point


def run_gdxxrw(command: str, work_dir: str, find_file: Callable[[str], Optional[str]] | None = None) -> str:
    """Execute a whole GDXXRW command line and return a short log. Raises OpenGAMSError."""
    if not is_gdxxrw(command):
        raise OpenGAMSError(f"not a plain gdxxrw call: {command!r}")

    def plain(path: str) -> str:
        return os.path.normpath(path.replace("\\", "/") if os.sep == "/" else path)

    def locate(path: str) -> Optional[str]:
        path = plain(path)
        found = find_file(path) if find_file else path
        if found is None:
            return None
        found = os.path.join(work_dir, found)
        return found if os.path.isfile(found) else None

    def existing(path: str) -> str:
        found = locate(path)
        if found is None:
            raise OpenGAMSError(f"gdxxrw: file not found: {path}")
        return found

    notes, files = _Notes(), [command]
    try:
        parsed = _parse(command, existing)
        files = [parsed.opts[key] for key in ("i", "o") if key in parsed.opts]
        if "i" not in parsed.opts:
            raise OpenGAMSError("gdxxrw: no input file")
        source = existing(parsed.opts["i"])
        stem, extension = os.path.splitext(os.path.basename(source))
        to_excel = extension.lower() == ".gdx"
        if not to_excel and extension.lower() not in (".xlsx", ".xlsm", ".xls"):
            raise OpenGAMSError(f"gdxxrw: cannot tell the direction from input {source!r} (.gdx, .xls, .xlsx or .xlsm)")
        wanted = (".xlsx", ".xlsm") if to_excel else (".gdx",)
        output = parsed.opts.get("o", stem)
        if not os.path.splitext(output)[1]:
            output += wanted[0]
        check_excel_output(output)
        if os.path.splitext(output)[1].lower() not in wanted:
            raise OpenGAMSError(f"gdxxrw: output {output!r} should end in {' or '.join(wanted)}")
        target = os.path.join(work_dir, plain(output))
        found = locate(output)
        # only a different spelling of the same path: a finder may search include folders too
        if found and os.path.abspath(found).lower() == os.path.abspath(target).lower():
            target = found
        with naming(*files):
            (_to_excel if to_excel else _to_gdx)(source, target, parsed, notes)
        trace = parsed.opts.get("trace", 1)
        if trace == 0:
            notes[:] = [note for note in notes if note.startswith("warning:")]
        elif trace >= 2:
            for entry in parsed.entries:
                notes.append(f"{entry.kind}={entry.name} rng={entry.opts.get('rng', 'A1')}")
            if trace > 2:
                notes.warn(f"trace={trace}: OpenGAMS lists symbols and ranges only. Use trace=2.")
    except OpenGAMSError:
        raise
    except Exception as error:  # openpyxl may raise anything on a damaged workbook
        raise OpenGAMSError(f"gdxxrw failed: {' to '.join(files)}: {type(error).__name__}: {error}") from error
    return "\n".join(f"gdxxrw: {note}" for note in notes)
