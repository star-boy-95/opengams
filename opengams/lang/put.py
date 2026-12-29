"""The put writing facility: put files, their pages, cursor, attributes and number formats.

Follows the public GAMS documentation ("The Put Writing Facility"). A file is written when it
is closed (``putclose``) or by ``close_all``. ``ren`` and ``inc`` of ``put_utility`` change put
files and are handled here; every other command goes to the ``utility`` callback.
"""

from __future__ import annotations

import math
import os
from decimal import Decimal
from typing import Any, Callable, Optional, Union

from opengams.errors import EvaluationError
from opengams.gdx.model import is_eps, is_na
from opengams.lang import ast_nodes as ast
from opengams.lang.preprocessor import scratch_dir

_DEFAULTS = {
    "ap": 0, "bm": 0, "case": 0, "lcase": 0, "lj": 2, "lm": 0, "lw": 12, "nd": 2, "nj": 1, "nr": 1,
    "nw": 12, "nz": 1e-10, "pc": 2, "pdir": 0, "ps": 60, "pw": 32767, "sj": 1, "sw": 12, "tf": 2, "tj": 2,
    "tm": 0, "tw": 0,
}
_RANGES = {
    "ap": (0, 1), "bm": (0, 1000), "case": (0, 2), "lcase": (0, 2), "lj": (1, 3), "lm": (0, 1000),
    "lw": (0, 32767), "nd": (0, 20), "nj": (1, 3), "nr": (0, 4), "nw": (0, 32767), "pc": (0, 8),
    "pdir": (0, 32767), "ps": (1, 1_000_000), "pw": (1, 32767), "sj": (1, 3), "sw": (0, 32767), "tf": (0, 6), "tj": (1, 3),
    "tm": (0, 1000), "tw": (0, 32767),
}
# Cursor attributes: name -> (area, what)
_CURSOR = {
    "cc": ("window", "col"), "cr": ("window", "row"), "ll": ("window", "last"),
    "hdcc": ("header", "col"), "hdcr": ("header", "row"), "hdll": ("header", "last"),
    "tlcc": ("title", "col"), "tlcr": ("title", "row"), "tlll": ("title", "last"),
}
_AREAS = {"puttl": "title", "puthd": "header"}
_DELIMITERS = {4: " ", 5: ",", 6: "\t", 8: " "}
_PAGED = (0, 1, 3)  # print controls that break pages at .ps
_JUSTIFY = {1: ">", 2: "<", 3: "<>"}


class SymbolName(str):
    """The name of a variable or equation, printed as a text."""


class _PageNumber(str):
    """The value of system.page. A title or header shows it with the number of each page."""


PAGE_NUMBER = _PageNumber("1")
_Piece = Union[str, Callable[[int], str]]  # text to write, or what makes it from the number of the page


class _Run:
    """Text written in one go that has a page number: what follows the number moves with its width."""

    def __init__(self, row: int, start: int) -> None:
        self.row, self.start, self.end = row, start, start
        self.pieces: list[_Piece] = []
        self.covered: set[tuple[int, int]] = set()  # columns with text that was written later


class _Area:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.row = 1
        self.col = 1
        self.runs: list[_Run] = []

    def write(self, piece: _Piece, page: int, limit: int) -> bool:
        """Write at the cursor; false if the text does not fit the page width."""
        out = piece if isinstance(piece, str) else piece(page)
        start, end = self.col - 1, self.col - 1 + len(out)
        if end > limit:
            return False
        line = self.lines[self.row - 1]
        self.lines[self.row - 1] = line[:start].ljust(start) + out + line[end:]
        self.col = end + 1
        run = self.runs[-1] if self.runs else None
        if run is None or (run.row, run.end) != (self.row, start):
            run = None if isinstance(piece, str) else _Run(self.row, start)
        for other in self.runs:
            if other is not run and other.row == self.row and start < other.end and end > other.start:
                other.covered.add((start, end))
        self.runs = [r for r in self.runs if not any(a <= r.start and r.end <= b for a, b in r.covered)]
        if run is not None:
            run.pieces.append(piece)
            run.end = end
            if run not in self.runs:
                self.runs.append(run)
        return True

    def on_page(self, page: int) -> list[str]:
        """The lines as they are on this page."""
        lines = list(self.lines)
        for run in self.runs:
            text = "".join(piece if isinstance(piece, str) else piece(page) for piece in run.pieces)
            old = lines[run.row - 1]
            line = list(old.ljust(run.start + len(text)))
            for n, char in enumerate(text.ljust(run.end - run.start), run.start):
                later = n >= run.end and line[n] != " " or any(a <= n < b for a, b in run.covered)
                if not later:
                    line[n] = char
            lines[run.row - 1] = "".join(line)
        return lines

    def cut(self, last: int) -> None:
        if last < len(self.lines):
            del self.lines[last:]
        self.runs = [run for run in self.runs if run.row <= last]
        if self.row > last:  # the cursor's line is gone
            self.row, self.col = last + 1, 1


class _File:
    def __init__(self, name: str, path: str) -> None:
        self.name = name
        self.path = path  # as declared, or renamed; "" stands for the log
        self.target: Optional[str] = None  # resolved path while open
        self.attrs: dict[str, float] = dict(_DEFAULTS)
        self.areas = {kind: _Area() for kind in ("title", "header", "window")}
        self.top: Optional[list[str]] = None  # title and header of the current page, once it has a window
        self.pages: list[list[str]] = []  # finished pages, not yet written
        self.page_count = 0  # pages of the file, for .lp


class PutFiles:
    def __init__(
        self,
        open_path: Callable[[str], str],
        text: Callable[[ast.Expr, Any], Optional[str]],
        number: Callable[[ast.Expr, Any], float],
        utility: Callable[[str, str, int], None],
    ) -> None:
        self.open_path = open_path
        self.text = text
        self.number = number
        self.utility = utility
        self.files: dict[str, _File] = {}
        self.current: Optional[str] = None
        self._frozen: dict[str, dict[str, float]] = {}  # cursor attributes change at the end of a statement
        self._line = 0

    # -- symbols and attributes ------------------------------------------

    def declare(self, item: ast.FileDeclItem) -> None:
        if item.name not in self.files:
            self.files[item.name] = _File(item.name, f"{item.name}.put" if item.path is None else item.path)

    def is_file(self, name: str) -> bool:
        """Whether ``name.attr`` is a put file attribute; "file" stands for the current file."""
        return name.lower() in self.files or name.lower() == "file"

    def _file(self, name: str, line: int = 0) -> _File:
        name = name.lower()
        if name in ("", "file"):
            if self.current is None:
                raise EvaluationError("There is no current put file", line)
            name = self.current
        if name not in self.files:
            raise EvaluationError(f"Unknown put file {name!r}", line)
        return self.files[name]

    def get_attr(self, file: str, attr: str, line: int = 0) -> float:
        f = self._file(file, line)
        attr = attr.lower()
        if attr in _CURSOR:
            area, what = _CURSOR[attr]
            if what == "last":
                return float(len(f.areas[area].lines))
            frozen = self._frozen.get(f.name)
            return float(frozen[attr] if frozen else getattr(f.areas[area], what))
        if attr in f.attrs:
            return float(f.attrs[attr])
        if attr == "lp":
            return float(f.page_count)
        if attr == "ws":
            return float(f.attrs["ps"] - len(f.areas["title"].lines) - len(f.areas["header"].lines))
        if attr == "errors":
            return 0.0  # every put error is raised
        raise EvaluationError(f"Put file attribute .{attr} is not supported", line)

    def set_attr(self, file: str, attr: str, value: float, line: int = 0) -> None:
        f = self._file(file, line)
        attr = attr.lower()

        def whole(low: int, high: int) -> int:
            if not math.isfinite(value) or not low <= round(value) <= high:
                raise EvaluationError(f"Invalid value {value} for put file attribute .{attr}", line)
            return round(value)

        if attr in _CURSOR:
            area, what = _CURSOR[attr]
            if what == "last":
                f.areas[area].cut(whole(0, 1_000_000))
            else:
                setattr(f.areas[area], what, whole(1, f.attrs["pw"] if what == "col" else 1_000_000))
        elif attr == "lp":
            f.page_count = whole(0, 1_000_000)
        elif attr == "nz":
            if not value >= 0:
                raise EvaluationError(f"Invalid value {value} for put file attribute .nz", line)
            f.attrs[attr] = value
        elif attr in _RANGES:
            low, high = _RANGES[attr]
            if attr == "pw" and value > high:
                value = high
            number = whole(low, high)
            lines = [ln for area in f.areas.values() for ln in area.lines]
            if attr == "pw" and any(len(ln) > number for ln in lines):
                raise EvaluationError(f"Put page width {number} is narrower than text already written", line)
            if attr == "ps" and f.attrs["pc"] in _PAGED and sum(len(a.lines) for a in f.areas.values()) > number:
                raise EvaluationError(f"Put page size {number} is shorter than the current page", line)
            f.attrs[attr] = number
        else:
            raise EvaluationError(f"Put file attribute .{attr} cannot be set", line)

    # -- statements -------------------------------------------------------

    def execute(self, stmt: ast.PutStmt, env: Any) -> None:
        """Carry out a put statement; the caller has checked its condition."""
        self._line = stmt.line
        self._frozen = {
            name: {a: getattr(f.areas[area], what) for a, (area, what) in _CURSOR.items() if what != "last"}
            for name, f in self.files.items()
        }
        try:
            if stmt.action == "put_utility":
                self._put_utility(stmt, env)
                return
            f: Optional[_File] = None
            for name, items in stmt.files or [("", [])]:
                f = self._file(name, stmt.line)
                self.current = f.name
                if stmt.action == "putclear":
                    for kind in _AREAS.values():
                        f.areas[kind] = _Area()
                self._open(f)
                area = _AREAS.get(stmt.action, "window")
                for item in items:
                    self._put(f, area, item, env)
            if f is not None and stmt.action == "putclose":
                self._close(f)
            elif f is not None and stmt.action == "putpage":
                self._end_page(f)
        finally:
            self._frozen = {}

    def write_block(self, lines: list[str], line: int) -> None:
        """Write raw text lines from a ``$onPut[S|V] ... $offPut`` block to the active put file."""
        self._line = line
        f = self._file("", line)
        self._open(f)
        area = f.areas["window"]
        for text in lines:
            if text:
                self._write(f, "window", text)
            else:
                self._reach(f, "window")
            area.row, area.col = area.row + 1, 1

    def close_all(self) -> None:
        for f in self.files.values():
            if f.target is not None:
                self._close(f)

    def _open(self, f: _File) -> None:
        if f.target is None:
            path = os.path.join(scratch_dir(), f.path) if f.attrs["pdir"] else f.path
            f.target = self.open_path(path) if f.path else ""

    def _put(self, f: _File, kind: str, item: ast.PutItem, env: Any) -> None:
        area = f.areas[kind]
        delimiter = _DELIMITERS.get(f.attrs["pc"])
        if item.kind == "/":
            self._reach(f, kind)
            area.row, area.col = area.row + 1, 1
        elif item.kind in ("@", "#"):
            if delimiter is not None:
                raise EvaluationError(f"'{item.kind}' is not supported in a delimited put file", self._line)
            position = self._whole(item.expr, env, 1, "cursor position")
            if item.kind == "@":
                if position > f.attrs["pw"]:
                    raise EvaluationError(f"Put column {position} is beyond the page width", self._line)
                area.col = position
            else:
                if kind == "window" and f.attrs["pc"] in _PAGED and position > self.get_attr(f.name, "ws"):
                    raise EvaluationError(f"Put row {position} is beyond the page size", self._line)
                area.row = position
        else:
            if delimiter is not None and area.col > 1:
                self._write(f, kind, delimiter)
            self._write(f, kind, self._render(f, item, env))

    def _reach(self, f: _File, kind: str) -> _Area:
        """Make the cursor's line part of the area, starting a new page when the window is full."""
        area = f.areas[kind]
        if kind == "window":
            if f.attrs["pc"] in _PAGED:
                size = int(self.get_attr(f.name, "ws"))
                if size < 1:
                    raise EvaluationError("Put title and header leave no room on the page", self._line)
                if area.row > size:
                    row, col = area.row - size, area.col
                    self._end_page(f)
                    area.row, area.col = min(row, size), col
            if f.top is None:
                f.top = [ln for kind in _AREAS.values() for ln in f.areas[kind].on_page(f.page_count + 1)]
                if any(len(ln) > f.attrs["pw"] for ln in f.top):
                    raise self._overflow(f)
        while len(area.lines) < area.row:
            area.lines.append("")
        return area

    def _write(self, f: _File, kind: str, out: _Piece) -> None:
        if f.attrs["case"] and isinstance(out, str):
            out = out.upper() if f.attrs["case"] == 1 else out.lower()
        area = self._reach(f, kind)
        page = f.page_count + 1
        if not area.write(out if kind != "window" or isinstance(out, str) else out(page), page, f.attrs["pw"]):
            raise self._overflow(f)

    def _overflow(self, f: _File) -> EvaluationError:
        return EvaluationError(f"Put line overflow in file {f.name!r}: .pw is {f.attrs['pw']}", self._line)

    def _whole(self, expr: Optional[ast.Expr], env: Any, low: int, what: str) -> int:
        value = self.number(expr, env)
        if not math.isfinite(value) or not low <= round(value) <= 32767:
            raise EvaluationError(f"Invalid put {what} {value}", self._line)
        return round(value)

    def _render(self, f: _File, item: ast.PutItem, env: Any) -> _Piece:
        """One value item, formatted to its field."""
        expr = item.expr
        attrs = f.attrs
        width = None if item.width is None else self._whole(item.width, env, 0, "field width")
        decimals = None if item.decimals is None else self._whole(item.decimals, env, 0, "number of decimals")
        delimited = attrs["pc"] in _DELIMITERS
        text = self.text(expr, env)
        if text is None:
            if decimals is not None and decimals > 20:
                raise EvaluationError(f"Invalid put number of decimals {decimals}", self._line)
            if width is None:
                width = attrs["nw"]
            out = format_number(
                self.number(expr, env), 0 if delimited else width,
                attrs["nd"] if decimals is None else decimals, attrs["nr"], attrs["nz"],
            )
            justify = attrs["nj"]
        else:
            attr = expr.attr if isinstance(expr, ast.SymbolRef) else ""
            if attr == "tl":  # set element labels
                default, justify = attrs["lw"], attrs["lj"]
                if attrs["lcase"]:
                    text = text.lower() if attrs["lcase"] == 1 else text.upper()
            elif attr is None and not isinstance(text, SymbolName):  # set values: YES or NO
                default, justify = attrs["sw"], attrs["sj"]
            else:
                default, justify = attrs["tw"], attrs["tj"]
            if delimited:
                quote = "" if attrs["pc"] == 8 else '"'
                if isinstance(text, _PageNumber):
                    return lambda page: f"{quote}{page}{quote}"
                return quote + text.replace('"', '""') + quote if quote else text
            if width is None:
                width = default
            if isinstance(text, _PageNumber):
                size, side = width, item.justify or _JUSTIFY[justify]
                return lambda page: self._fit(str(page), size, side)
            out = text[:width] if width else text
        if delimited:
            return out
        return self._fit(out, width, item.justify or _JUSTIFY[justify])

    @staticmethod
    def _fit(out: str, width: int, justify: str) -> str:
        if len(out) >= width:
            return out
        if justify == "<":
            return out.ljust(width)
        if justify == ">":
            return out.rjust(width)
        return " " * ((width - len(out)) // 2) + out + " " * ((width - len(out) + 1) // 2)

    # -- pages and files --------------------------------------------------

    def _end_page(self, f: _File) -> None:
        window = f.areas["window"]
        if window.lines:  # a page with an empty window is not written
            page = f.top + window.lines
            pc = f.attrs["pc"]
            if pc in _PAGED and len(page) > f.attrs["ps"]:
                raise EvaluationError(f"Put page of file {f.name!r} overflows .ps", self._line)
            page = [""] * f.attrs["tm"] + page
            if pc == 0:
                page += [""] * (f.attrs["tm"] + f.attrs["ps"] - len(page) + f.attrs["bm"])
            margin = " " * f.attrs["lm"]
            page = [margin + ln if ln else ln for ln in page]
            if pc == 1:  # FORTRAN carriage control: "1" in the first column starts a page
                page = [("1" if i == 0 else " ") + ln for i, ln in enumerate(page)]
            elif pc == 3 and f.page_count:
                page[0] = "\f" + page[0]
            elif pc == 7:
                page = [ln.ljust(f.attrs["pw"]) for ln in page]
            f.pages.append(page)
            f.page_count += 1
        window.lines, window.row, window.col = [], 1, 1
        f.top = None

    def _close(self, f: _File) -> None:
        """Write the file out; the symbol can be opened again."""
        self._open(f)
        self._end_page(f)
        if f.attrs["pc"] != 7:  # GAMS drops blanks at the end of a line; run_sens.gms counts on it
            f.pages = [[ln.rstrip(" ") for ln in page] for page in f.pages]
        content = "".join(ln + "\n" for page in f.pages for ln in page)
        if not f.target:
            for line in content.splitlines():
                self.utility("log", line, self._line)
        else:
            self._write_out(f, content)
        f.target, f.pages, f.page_count = None, [], 0
        f.areas = {kind: _Area() for kind in f.areas}

    def _write_out(self, f: _File, content: str) -> None:
        try:
            with open(f.target, "a" if f.attrs["ap"] else "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
        except OSError as exc:
            raise EvaluationError(f"Cannot write put file {f.path!r}: {exc.strerror}", self._line) from exc

    # -- put_utility --------------------------------------------------------

    def _put_utility(self, stmt: ast.PutStmt, env: Any) -> None:
        name, items = stmt.files[0]
        if name:
            self.current = self._file(name, stmt.line).name
        f = self.files.get(self.current or "")
        # "command" / "arguments" {/ "command" / "arguments"}
        parts: list[list[ast.PutItem]] = [[]]
        for item in items:
            if item.kind == "/":
                parts.append([])
            else:
                parts[-1].append(item)
        commands = [[ast.PutItem(line=stmt.line, expr=stmt.utility)]]
        arguments = [parts[0]]
        for i in range(1, len(parts), 2):
            if i + 1 == len(parts):
                if parts[i]:
                    raise EvaluationError("put_utility command without '/' and arguments", stmt.line)
                break
            commands.append(parts[i])
            arguments.append(parts[i + 1])
        for command, argument in zip(commands, arguments):
            kind = "".join(self.text(item.expr, env) or "" for item in command if item.expr is not None).strip()
            if not kind:
                raise EvaluationError("put_utility needs a command such as 'log'", stmt.line)
            self._run(kind.lower(), self._format(f, argument, env), env)

    def _format(self, f: Optional[_File], items: list[ast.PutItem], env: Any) -> str:
        """Arguments are formatted like put items, with the attributes of the current file."""
        scratch = _File(f.name if f else "put_utility", "")
        if f:
            scratch.page_count = f.page_count
            scratch.attrs.update(f.attrs, ps=1_000_000, pc=f.attrs["pc"] if f.attrs["pc"] in _DELIMITERS else 2)
        for item in items:
            self._put(scratch, "window", item, env)
        return "\n".join(scratch.areas["window"].lines)

    def _run(self, kind: str, argument: str, env: Any) -> None:
        if kind not in ("ren", "inc"):
            self.utility(kind, argument, self._line)
            return
        f = self._file("", self._line)
        path = argument.strip()
        if not path:
            raise EvaluationError(f"put_utility {kind!r} needs a file name", self._line)
        if kind == "ren":
            target = self.open_path(path)
            if f.target is not None:
                self._close(f)
            f.path, f.target = path, target
            return
        source = self.open_path(path)
        try:
            with open(source, encoding="utf-8") as handle:
                included = handle.read().splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise EvaluationError(f"Cannot include {os.path.basename(path)!r}: {exc}", self._line) from exc
        self._open(f)
        window = f.areas["window"]
        if window.col > 1:
            window.row, window.col = window.row + 1, 1
        for text in included:
            self._write(f, "window", text)
            window.row, window.col = window.row + 1, 1


def format_number(value: float, width: int, decimals: int, rounding: int = 1, tolerance: float = 1e-10) -> str:
    """A number as put writes it (without padding); ``rounding`` is .nr, ``width`` 0 is unlimited.

    Asterisks when the value does not fit into ``width``.
    """
    if is_eps(value):
        out = "EPS"
    elif value != value:
        out = "NA" if is_na(value) else "UNDF"
    elif math.isinf(value):
        out = "+INF" if value > 0 else "-INF"
    else:
        if value == 0 or abs(value) < tolerance:
            value = 0.0
        out = _format_finite(value, width, decimals, rounding)
    return "*" * width if width and len(out) > width else out


def _format_finite(value: float, width: int, decimals: int, rounding: int) -> str:
    def exponential(digits: int) -> str:
        mantissa, exponent = f"{value:.{digits}E}".split("E")
        power = f"{int(exponent):+03d}" if rounding == 2 else f"{int(exponent):+d}"
        sign = " " if rounding == 2 and not mantissa.startswith("-") else ""
        return f"{sign}{mantissa}E{power}"

    def fitted(most: int) -> str:
        """E format with as many digits as the width takes, up to ``most``."""
        out = exponential(most)
        for digits in range(most - 1, -1, -1):
            if not width or len(out) <= width:
                break
            out = exponential(digits)
        return out

    if rounding == 2:
        return fitted(min(decimals, 16))
    if rounding == 3:
        if not width:
            return repr(value).removesuffix(".0") if abs(value) < 1e17 else fitted(16)
        integer = len(f"{value:.0f}")
        if integer > width or abs(value) >= 1e17:
            return fitted(16)
        out = f"{value:.{max(width - integer - 1, 0)}f}"
        return out if len(out) <= width else f"{value:.{max(width - len(out.split('.')[0]) - 1, 0)}f}"

    if rounding == 4:  # as many significant digits as fit, in the shorter of the two formats
        out = ""
        for digits in range(len(Decimal(repr(value)).normalize().as_tuple().digits), 0, -1):
            rounded = Decimal(f"{value:.{digits - 1}E}").normalize()
            mantissa, exponent = f"{rounded:E}".split("E")
            out = min(f"{rounded:f}", f"{mantissa}E{int(exponent):+d}", key=len)
            if not width or len(out) <= width:
                break
        return out

    # .nr 0 and 1: fixed format, giving up decimals to fit; 0 also prefers E to showing only zeros
    for digits in range(decimals, -1, -1):
        out = f"{value:.{digits}f}"
        if not width or len(out) <= width:
            # zeros in place of a nonzero number: only .nr 1 shows them, and only if .nd alone causes them
            if value and not float(out) and (rounding == 0 or float(f"{value:.{decimals}f}")):
                break
            return out
    return fitted(16) if width else exponential(min(decimals, 16))
