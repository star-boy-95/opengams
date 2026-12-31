"""GAMS Connect: its instructions, its database, and the agents for GAMS and tables in Excel workbooks.

Written from the public documentation. This module has PandasExcelReader, GAMSWriter, ExcelWriter and
PandasExcelWriter; the other agents are in ``etl.py``. Any other agent or option raises NotSupportedError. Workbooks
are read and written with the code of ``excel.py`` (openpyxl and xlrd, no pandas), and instructions are parsed by the YAML
subset below.

Where pandas would guess, the reader stops: text, truth values, OOXML dates and Excel errors in place of a number,
data below a blank column label, and formulas whose result is unknown are errors that name the cell.
"""

from __future__ import annotations

import datetime as dt
import functools
import logging
import math
import os
import re
from typing import Any, Callable, Mapping, Optional, Protocol

from opengams.errors import NotSupportedError, OpenGAMSError, naming
from opengams.gdx import excel
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, Key, fold_label

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------- YAML subset

_KEY = re.compile(r"""("(?:[^"\\]|\\.)*"\s*|'(?:[^']|'')*'\s*|(?!-\s)[^\s'"\[\]{}].*?):(?:\s+|$)""")
_QUOTED = re.compile(r"""'(?:[^']|'')*'|"(?:[^"\\]|\\.)*\"""")
_FLOAT = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+)(?:[eE][-+]?\d+)?\Z")
_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "/": "/", "0": "\0", " ": " "}


class Literal(str):
    """The text of a ``|`` block, which remembers the line above it."""

    line = 0


class YamlError(OpenGAMSError):
    def __init__(self, message: str, line: int) -> None:
        super().__init__(message)
        self.embedded_line = line


def _strip_comment(text: str) -> str:
    at, last, dashes, nested = 0, "", True, False  # of the text before: last character, only "- ", with a bracket
    while at < len(text):
        if text[at] == "#" and (not at or text[at - 1] in " \t"):
            return text[:at]
        # a quote opens quoted text only where a value or key can start
        starts = dashes or last in "[{" or last == ":" and text[at - 1] in " \t" or last == "," and nested
        quoted = _QUOTED.match(text, at) if starts else None
        piece = quoted[0] if quoted else text[at]
        at += len(piece)
        last = piece.rstrip()[-1:] or last
        dashes = dashes and not piece.strip("- \t")
        nested = nested or "[" in piece or "{" in piece
    return text


def _opens_literal(body: str) -> Optional[tuple[str, bool, str]]:
    """The "- " before the ``|`` that ends a line, whether a key stands between them, and the sign after it."""
    text = body.rstrip("+-") if body[-2:] in ("|+", "|-") else body
    if not text.endswith("|"):
        return None
    head = text[:-1]
    dashes = re.match(r"(?:-\s+)*", head)[0]  # type: ignore[index]
    key = head[len(dashes):]
    name, colon, _ = key.rstrip().rpartition(":")
    if key and not (colon and key[-1].isspace() and key.rstrip().endswith(":") and name.rstrip()[-1:] not in ("", ":")):
        return None
    return (dashes, bool(key), body[len(text):]) if dashes or key else None


class _Yaml:
    """Block mappings and sequences, plain, quoted and literal (|) scalars, and flow collections on one line."""

    def __init__(self, text: str) -> None:
        self.lines: list[tuple[int, int, str]] = []  # line number, indentation, content
        self.literals: dict[int, Literal] = {}  # by the line of their "|"
        source = iter(enumerate(raws := text.splitlines(), 1))
        for number, raw in source:
            content = _strip_comment(raw).rstrip()
            if not content.strip():
                continue
            body = content.lstrip(" ")
            if body.startswith("\t"):
                raise YamlError("YAML does not allow tabs for indentation", number)
            if body in ("---", "...") or body.startswith("--- "):
                raise YamlError("YAML document markers are not supported", number)
            self.lines.append((number, len(content) - len(body), body))
            if opened := _opens_literal(body):
                dashes, has_key, chomp = opened
                parent = len(content) - len(body) + (len(dashes) if has_key else len(dashes.rstrip()) - 1)
                for _ in range(self._literal(raws, number, parent, chomp)):
                    next(source)
        self.at = 0

    def _literal(self, raws: list[str], number: int, parent: int, chomp: str) -> int:
        """Read the lines indented deeper than ``parent`` below line ``number`` as they are; returns how many."""
        lines: list[str] = []
        for raw in map(raws.__getitem__, range(number, len(raws))):
            if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= parent:
                break
            lines.append(raw)
        while not chomp == "+" and lines and not lines[-1].strip():
            lines.pop()
        first = next((n for n, line in enumerate(lines) if line.strip()), 0)
        indent = len(lines[first]) - len(lines[first].lstrip(" ")) if lines else 0
        for n, line in enumerate(lines, number + 1):
            if line[:indent].strip():
                raise YamlError("a line of the text is indented less than its first line", n)
        text = "\n".join(line[indent:] for line in lines)
        self.literals[number] = Literal(text + ("\n" if lines and chomp != "-" else ""))
        self.literals[number].line = number
        return len(lines)

    def parse(self) -> Any:
        if not self.lines:
            return None
        value = self._block(self.lines[0][1])
        if self.at < len(self.lines):
            raise YamlError("unexpected indentation", self.lines[self.at][0])
        return value

    def _block(self, indent: int) -> Any:
        number, _, body = self.lines[self.at]
        if body == "-" or body.startswith("- "):
            return self._sequence(indent)
        if _KEY.match(body):
            return self._mapping(indent)
        self.at += 1
        return self._scalar(body, number)

    def _sequence(self, indent: int) -> list[Any]:
        out = []
        while self.at < len(self.lines):
            number, here, body = self.lines[self.at]
            if here != indent or not (body == "-" or body.startswith("- ")):
                break
            rest = body[1:].lstrip(" ")
            if rest:  # what follows "- " is a block of its own, indented to where it starts
                inner = indent + len(body) - len(rest)
                self.lines[self.at] = (number, inner, rest)
                out.append(self._block(inner))
            else:
                self.at += 1
                out.append(self._nested(indent))
        self._ends(indent)
        return out

    def _mapping(self, indent: int) -> dict[Any, Any]:
        out: dict[Any, Any] = {}
        while self.at < len(self.lines):
            number, here, body = self.lines[self.at]
            match = _KEY.match(body)
            if here != indent or body == "-" or body.startswith("- "):
                break
            if not match:
                raise YamlError(f"expected 'key: value', got {body!r}", number)
            key = self._scalar(match[1].rstrip(), number)
            if key in out:
                raise YamlError(f"key {key!r} is given twice", number)
            rest = body[match.end():]
            self.at += 1
            if rest:
                out[key] = self._scalar(rest, number)
            elif self.at < len(self.lines) and self.lines[self.at][1] == indent and (
                self.lines[self.at][2] == "-" or self.lines[self.at][2].startswith("- ")
            ):
                out[key] = self._sequence(indent)  # a sequence may start in the column of its key
            else:
                out[key] = self._nested(indent)
        self._ends(indent)
        return out

    def _nested(self, indent: int) -> Any:
        if self.at < len(self.lines) and self.lines[self.at][1] > indent:
            return self._block(self.lines[self.at][1])
        return None

    def _ends(self, indent: int) -> None:
        if self.at < len(self.lines) and self.lines[self.at][1] > indent:
            raise YamlError("unexpected indentation", self.lines[self.at][0])

    def _scalar(self, text: str, number: int) -> Any:
        if number in self.literals and text in ("|", "|-", "|+"):
            return self.literals[number]
        value, end = self._flow(text, 0, number, inside=False)
        if text[end:].strip():
            raise YamlError(f"unexpected text {text[end:].strip()!r}", number)
        return value

    def _flow(self, text: str, at: int, number: int, inside: bool) -> tuple[Any, int]:
        """The value that starts at ``at`` and where it ends; ``inside`` a flow collection commas end it."""
        while text[at:at + 1] == " ":
            at += 1
        first = text[at:at + 1]
        if first in ("'", '"') and first:
            match = re.compile(r"'((?:[^']|'')*)'" if first == "'" else r'"((?:[^"\\]|\\.)*)"').match(text, at)
            if not match:
                raise YamlError(f"unterminated quote in {text!r}", number)
            if first == "'":
                return match[1].replace("''", "'"), match.end()

            def unescape(found: re.Match[str]) -> str:
                if found[1] not in _ESCAPES:
                    raise YamlError(f"escape \\{found[1]} is not supported (use single quotes for paths)", number)
                return _ESCAPES[found[1]]

            return re.sub(r"\\(.)", unescape, match[1]), match.end()
        if first in ("[", "{") and first:
            return self._collection(text, at, number)
        if first in ("&", "*", "!", "|", ">", "%", "@", "`", "?") and first:
            raise YamlError(f"YAML syntax {text[at:]!r} is not supported; quote it if it is text", number)
        match = re.compile(r"(?:(?!:\s)[^,\[\]{}])*" if inside else r".*").match(text, at)
        assert match is not None
        plain = match[0].strip()
        if not inside and re.search(r":(\s|$)", plain):
            raise YamlError(f"unquoted text {plain!r} contains ': '", number)
        return self._plain(plain), match.end()

    def _collection(self, text: str, at: int, number: int) -> tuple[Any, int]:
        opener, closer = text[at], {"[": "]", "{": "}"}[text[at]]
        sequence: list[Any] = []
        mapping: dict[Any, Any] = {}
        at += 1
        while True:
            while text[at:at + 1] == " ":
                at += 1
            if text[at:at + 1] == closer:
                return (sequence if opener == "[" else mapping), at + 1
            if text[at:at + 1] == ",":
                raise YamlError(f"empty item in {text!r}", number)
            value, at = self._flow(text, at, number, inside=True)
            if opener == "{":
                if isinstance(value, (list, dict)):
                    raise YamlError(f"a list or mapping cannot be a key: {text!r}", number)
                match = re.compile(r"\s*:\s*").match(text, at)
                if not match:
                    raise YamlError(f"expected 'key: value' in {text!r}", number)
                if value in mapping:
                    raise YamlError(f"key {value!r} is given twice", number)
                mapping[value], at = self._flow(text, match.end(), number, inside=True)
            else:
                sequence.append(value)
            while text[at:at + 1] == " ":
                at += 1
            if text[at:at + 1] == ",":
                at += 1
            elif text[at:at + 1] != closer:
                raise YamlError(f"unterminated {opener!r} in {text!r} (it must end on its line)", number)

    @staticmethod
    def _plain(text: str) -> Any:
        low = text.lower()
        if low in ("", "~", "null"):
            return None
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
        if re.fullmatch(r"[-+]?(0|[1-9]\d*)", text):
            return int(text)
        if _FLOAT.match(text):
            if math.isinf(float(text)):
                raise ValueError(f"{text} is too large")
            return float(text)
        if re.fullmatch(r"[-+]?\.inf", low):
            return -math.inf if low[0] == "-" else math.inf
        return math.nan if low == ".nan" else text


def parse_yaml(text: str) -> Any:
    yaml = _Yaml(text)
    try:
        return yaml.parse()
    except (RecursionError, ValueError) as exc:  # nested too deeply, or a number of thousands of digits
        raise YamlError(f"cannot read the YAML text: {exc}", yaml.lines[min(yaml.at, len(yaml.lines) - 1)][0]) from exc


# ---------------------------------------------------------------------------- options


class GamsSymbols(Protocol):
    """The GAMS side: symbols by name, and what to do with those an agent writes."""

    def names(self) -> list[str]: ...

    def declared(self, name: str) -> bool: ...

    def read(self, name: str) -> Optional[GdxSymbol]: ...

    def accept(self, name: str, symbol: GdxSymbol) -> None:
        """Raise if ``write`` could not take the symbol."""

    def write(self, name: str, symbol: GdxSymbol, merge: Optional[str], check: Optional[str]) -> None: ...

    def run_python(self, code: str, names: dict[str, Any]) -> None:
        """Run the code of a PythonCode agent, which sees ``names`` besides ``gams``."""


Write = tuple[str, GdxSymbol, Optional[str], Optional[str]]
_SPECIAL = {"eps": EPS, "na": NA, "undef": UNDF, "inf": math.inf, "-inf": -math.inf}
_REQUIRED = object()


class Options:
    """The options of an agent or symbol: each is checked, and an unknown one is refused."""

    def __init__(self, where: str, given: Any, root: Optional[Options] = None) -> None:
        if not isinstance(given, dict):
            raise OpenGAMSError(f"Connect: {where} needs options, got {given!r}")
        self.where, self.given, self.root, self.known = where, given, root, set()

    def get(self, name: str, kind: Any, default: Any = _REQUIRED, choices: tuple = ()) -> Any:
        self.known.add(name)
        value = self.given.get(name)
        if value is None:
            if self.root is not None and self.root.given.get(name) is not None:
                return self.root.get(name, kind, default, choices)
            if default is _REQUIRED:
                raise OpenGAMSError(f"Connect: {self.where}: option {name} is required")
            return default
        if kind is str and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)  # a sheet named 2030
        if not isinstance(value, kind) or (kind is int and (isinstance(value, bool) or value < 0)):
            raise OpenGAMSError(f"Connect: {self.where}: invalid value {value!r} for {name}")
        if choices and value.lower() not in choices:
            raise OpenGAMSError(f"Connect: {self.where}: {name} must be one of {', '.join(choices)}, not {value!r}")
        return value.lower() if choices else value

    def finish(self) -> None:
        for name in self.given:
            if name not in self.known:
                raise NotSupportedError(f"Connect: {self.where}: option {name} is not supported")


def symbol_options(options: Options, required: bool = True) -> list[Options]:
    items = options.get("symbols", (list, str), _REQUIRED if required else "all")
    if isinstance(items, str):
        if required or items.lower() != "all":
            raise OpenGAMSError(f"Connect: {options.where}: symbols must be a list, not {items!r}")
        return []
    return [Options(f"{options.where}: symbol {item.get('name') if isinstance(item, dict) else item}", item, options)
            for item in items]


# ---------------------------------------------------------------------------- agents


class ConnectDatabase:
    """Carries out Connect tasks; symbols pass from one agent to the next through ``container``."""

    def __init__(self, gams: GamsSymbols, work_dir: str,
                 find_file: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.gams, self.work_dir, self.find_file = gams, work_dir, find_file
        self.container: dict[str, GdxSymbol] = {}  # by lower-case name

    def execute(self, instructions: Any) -> None:
        from opengams.gdx.etl import AGENTS

        tasks = instructions if isinstance(instructions, list) else [instructions]
        for task in tasks:
            if not isinstance(task, dict) or len(task) != 1:
                raise OpenGAMSError(f"Connect: each task must name one agent, got {task!r}")
            (agent, given), = task.items()
            run = {"PandasExcelReader": self._read_excel, "GAMSWriter": self._write_gams, "ExcelWriter": self._write_excel,
                   "PandasExcelWriter": self._write_excel}.get(agent) or (
                functools.partial(AGENTS[agent], self) if agent in AGENTS else None)
            if run is None:
                raise NotSupportedError(f"Connect agent {agent} is not supported")
            options = Options(agent, {} if given is None else given)
            options.get("trace", int, 0)
            before = dict(self.container)  # symbols are replaced, never changed
            files = [str(options.given["file"])] if options.given.get("file") else []
            try:
                with naming(*files):
                    run(options)
            except BaseException as exc:  # openpyxl may raise anything on a damaged workbook
                self.container = before
                if isinstance(exc, OpenGAMSError) or not isinstance(exc, Exception):
                    raise
                raise OpenGAMSError(f"Connect: {': '.join([agent, *files])} failed: {type(exc).__name__}: {exc}") from exc

    def put(self, name: str, symbol: GdxSymbol, over: bool = False) -> None:
        if not re.fullmatch(r"[A-Za-z]\w{0,62}", name, re.ASCII):
            raise OpenGAMSError(f"Connect: {name!r} is not a name for a symbol")
        if name.lower() in self.container and not over:
            raise OpenGAMSError(f"Connect: symbol {name} already exists in the Connect database")
        self.container[name.lower()] = symbol

    def path(self, name: str) -> str:
        return os.path.join(self.work_dir, name.replace("\\", "/") if os.sep == "/" else name)

    def get(self, agent: str, name: str) -> GdxSymbol:
        symbol = self.container.get(name.lower())
        if symbol is None:
            raise OpenGAMSError(f"Connect: {agent}: {name} is not in the Connect database")
        return symbol

    def input(self, agent: str, file: str) -> str:
        """The path of a file that an agent reads."""
        path = self.path(file)
        if not os.path.isfile(path):
            path = (self.find_file(file) if self.find_file else None) or path
        if not os.path.isfile(path):
            raise OpenGAMSError(f"Connect: {agent}: file not found: {file}")
        return path

    def workbook(self, agent: str, file: str) -> str:
        path = self.input(agent, file)
        if os.path.splitext(path)[1].lower() not in (".xls", ".xlsx", ".xlsm"):
            raise NotSupportedError(f"Connect: {agent}: {file}: choose an .xls, .xlsx or .xlsm workbook")
        return path

    # -- GAMS ----------------------------------------------------------------------------------

    def _write_gams(self, options: Options) -> None:
        def modes(item: Options) -> tuple[Optional[str], Optional[str]]:
            merge = item.get("mergeType", str, "default", ("default", "merge", "replace"))
            check = item.get("domainCheckType", str, "default", ("default", "checked", "filtered"))
            item.get("duplicateRecords", str, "all", ("all", "first", "last"))  # there are none in this database
            return None if merge == "default" else merge, None if check == "default" else check

        write_all = options.get("writeAll", (bool, str), "auto")
        if isinstance(write_all, str) and write_all.lower() != "auto":
            raise OpenGAMSError(f"Connect: GAMSWriter: writeAll must be True, False or auto, not {write_all!r}")
        default = modes(options)
        items = symbol_options(options, required=False)
        options.finish()
        chosen = []
        for item in items:
            name = item.get("name", str)
            chosen.append((name, item.get("newName", str, name), *modes(item)))
            item.finish()
        listed = isinstance(options.given.get("symbols"), list)
        if listed and (write_all is True or not items):
            raise OpenGAMSError("Connect: GAMSWriter: give either writeAll: True or a list of symbols")
        if not listed and write_all is False:
            raise OpenGAMSError("Connect: GAMSWriter: writeAll is False and symbols is missing")
        planned: list[Write] = []
        for name, new, merge, check in chosen:
            symbol = self.get("GAMSWriter", name)
            if not self.gams.declared(new):
                raise OpenGAMSError(f"Connect: GAMSWriter: {new} is not declared in the program")
            planned.append((new, symbol, merge, check))
        if not listed:
            for symbol in self.container.values():
                if self.gams.declared(symbol.name):
                    planned.append((symbol.name, symbol, *default))
                else:
                    logger.warning("Connect: GAMSWriter: %s is not declared in the program, skipped", symbol.name)
        for name, symbol, _, _ in planned:  # all of them, before the first is written
            self.gams.accept(name, symbol)
        for write in planned:
            self.gams.write(*write)

    # -- Excel ---------------------------------------------------------------------------------

    def _read_excel(self, options: Options) -> None:
        file = options.get("file", str)
        items = symbol_options(options)
        _layout(options)  # defaults for the symbols, checked even if every symbol has its own
        options.finish()
        book = excel._Book(self.workbook("PandasExcelReader", file))
        for item in items:
            name = item.get("name", str)
            self.put(name, _read_symbol(book, name, item))

    def _write_excel(self, options: Options) -> None:
        agent, pandas = options.where, options.where.startswith("Pandas")
        file = options.get("file", str)
        items = symbol_options(options)
        if not pandas and options.get("clearSheet", bool, False):
            raise NotSupportedError("Connect: ExcelWriter: clearSheet is not supported")
        options.finish()
        if os.path.splitext(file)[1].lower() != ".xlsx":
            raise NotSupportedError(f"Connect: {agent}: {file}: only .xlsx files can be written")
        planned = []
        for item in items:
            name = item.get("name", str)
            symbol = self.get(agent, name)
            place = _range(item, name, f"{name}!A1")
            if pandas:
                rows = item.get("rowDimension", int, symbol.dim - 1)
                arguments = item.get("toExcelArguments", dict, {})
                if arguments != {"merge_cells": False} and (arguments or rows > 1):
                    raise NotSupportedError(f"Connect: {item.where}: merged cells and other arguments are not supported; "
                                            "set toExcelArguments: {merge_cells: False}")
            else:
                rows = symbol.dim - item.get("columnDimension", int, 1)
            item.finish()
            if symbol.kind != "par" or not 0 < rows < symbol.dim:
                raise NotSupportedError(f"Connect: {item.where}: only parameters with labels in rows and columns can be written")
            planned.append((symbol, place, rows))
        excel.overlay(self.path(file), planned)


class _Block:
    """The GAMS side of an embedded Connect block: nothing is stored before the whole block has succeeded."""

    def __init__(self, store: Any, work_dir: str, find_file: Optional[Callable[[str], Optional[str]]],
                 log: Callable[[str], None], env: Mapping[str, Optional[str]]) -> None:
        self.store, self.work_dir, self.find_file, self.log, self.env = store, work_dir, find_file, log, env
        self.find = store.symbol
        self.names = store.names
        self.writes: list[Write] = []

    def declared(self, name: str) -> bool:
        return self.find(name, False) is not None

    def read(self, name: str) -> Optional[GdxSymbol]:
        symbol = self.find(name, True)
        if symbol is not None and symbol.kind == "alias" and symbol.alias_of != "*":
            symbol = self.find(symbol.alias_of, True)
        if symbol is not None and any(symbol.name.lower() == written.lower() for written, *_ in self.writes):
            raise NotSupportedError(f"Connect: GAMSReader: {name} was written earlier in the same block")
        return symbol

    def accept(self, name: str, symbol: GdxSymbol) -> None:
        pass  # the caller checks kinds and domains when it stores all writes of the block, or none

    def write(self, name: str, symbol: GdxSymbol, merge: Optional[str], check: Optional[str]) -> None:
        self.writes.append((name, symbol, merge, check))

    def run_python(self, code: str, names: dict[str, Any]) -> None:
        from opengams.lang.embedded import EmbeddedPython

        session = EmbeddedPython(self.store, self.work_dir, "", log=self.log, find_file=self.find_file)
        session._namespace.update(names)
        changed = session.run(code, self.env, "PythonCode")
        if session._written or changed:  # both would be lost
            raise NotSupportedError("Connect: PythonCode: " + (
                "gams.set is not supported; add the symbol to connect.container and use a GAMSWriter" if session._written
                else f"changes of environment variables ({', '.join(changed)}) are not kept"))


def run_block(code: str, store: Any, work_dir: str, find_file: Optional[Callable[[str], Optional[str]]] = None,
              log: Callable[[str], None] = print, env: Mapping[str, Optional[str]] = {}) -> list[Write]:
    """Carry out an embedded Connect block and return what its GAMSWriters write: (name, records, merge, check).

    ``store`` is a SymbolStore, the symbols of the program. ``log`` and ``env`` are for PythonCode.
    """
    instructions = parse_yaml(code)
    block = _Block(store, work_dir, find_file, log, env)
    if instructions is not None:
        if not isinstance(instructions, list):
            raise OpenGAMSError("Connect: the instructions must be a list of agents, each with '- '")
        ConnectDatabase(block, work_dir, find_file).execute(instructions)
    return block.writes


def _range(options: Options, name: str, default: Any = _REQUIRED) -> str:
    where = options.get("range", str, default)
    if "!" not in where:
        raise OpenGAMSError(f"Connect: {name}: range {where!r} needs a sheet, as in Sheet1!A1")
    return where


def _layout(options: Options) -> tuple[int, int, str, bool]:
    """rowDimension, columnDimension, kind, and whether a blank row follows the headers."""
    rows, columns = options.get("rowDimension", int, 1), options.get("columnDimension", int, 1)
    kind = options.get("type", str, "par", ("par", "parameter", "set"))
    gap = options.get("multiColumnBlankRow", bool, True) and columns > 1
    return rows, columns, "set" if kind == "set" else "par", gap


def substitutions(name: str, given: dict[Any, Any], kind: str) -> list[tuple[Any, Any]]:
    """valueSubstitutions as (cell value, record value); NaN stands for a blank cell, None drops the record."""
    out: list[tuple[Any, Any]] = []
    for old, new in given.items():
        if old is None or isinstance(old, bool):  # yes would match 1
            raise OpenGAMSError(f"Connect: {name}: valueSubstitutions: {old!r} is not a number or text (.nan is a blank cell)")
        if isinstance(new, float) and new != new:
            new = None
        elif kind == "set":
            new = "" if new is None else str(new)
        else:
            new = _SPECIAL.get(new.lower(), new) if isinstance(new, str) else new
            if isinstance(new, bool) or not isinstance(new, (int, float)):
                raise OpenGAMSError(f"Connect: {name}: valueSubstitutions: {new!r} is not a number")
            new = float(new)
        out.append((old, new))
    return out


def _read_symbol(book: Any, name: str, options: Options) -> GdxSymbol:
    """One set or parameter of a PandasExcelReader."""
    where = _range(options, name)
    rows, columns, kind, gap = _layout(options)
    substitutes = substitutions(name, options.get("valueSubstitutions", dict, {}), kind)
    options.finish()
    blanks = [new for old, new in substitutes if isinstance(old, float) and old != old]
    dense = bool(blanks) and blanks[0] is not None  # blank cells give records, too
    if not rows and not columns:
        raise NotSupportedError(f"Connect: {name}: rowDimension and columnDimension are both 0")
    if rows + columns > 20:
        raise OpenGAMSError(f"Connect: {name}: more than 20 dimensions")
    sheet_name, row, col, last_row, last_col = excel._range(where)
    sheet = book.sheet(sheet_name)

    # without labels in rows or columns, one index row or column stands in their place
    top = row + (columns or 1) + gap
    left = col + (rows or 1)
    sheet.check_xls(book.display_name, excel._Notes(), (row, col, (last_row or excel._MAX_ROW) if rows else top,
                                                        (last_col or excel._MAX_COL) if columns else left))
    cells = {(r, c): value for (r, c), value in sheet.values.items()
             if r >= row and c >= col and (last_row is None or r <= last_row) and (last_col is None or c <= last_col)}
    if not columns:
        cells = {at: value for at, value in cells.items() if at[1] <= left}
    if not rows:
        cells = {at: value for at, value in cells.items() if at[0] <= top}

    def fail(at: tuple[int, int], message: str) -> OpenGAMSError:
        return OpenGAMSError(f"Connect: {name}: cell {sheet.name}!{excel._a1(*at)} {message}")

    for at in sorted(sheet.uncached):
        if at[0] >= row and at[1] >= col and at[0] <= (last_row or at[0]) and at[1] <= (last_col or at[1]) and (
            columns or at[1] <= left) and (rows or at[0] <= top):
            raise fail(at, "holds a formula that was saved without a result and that OpenGAMS cannot compute")

    def label(at: tuple[int, int]) -> str:
        value = cells[at]
        if isinstance(value, (dt.date, dt.time, dt.timedelta)) and at not in sheet.serials:
            raise fail(at, "holds a date, which cannot be a label; store it as text")
        if isinstance(value, float) and not math.isfinite(value):
            raise fail(at, "holds a number that is not finite")
        text = excel._label(value)
        if text in excel._ERRORS:
            raise fail(at, f"holds the Excel error {text}")
        return text

    heads: dict[int, Key] = {}
    used = {c for r, c in cells if c >= left and (r >= top or dense and r < row + columns)}
    for c in sorted(used) if columns else [left]:
        levels = [(r, c) for r in range(row, row + columns)]
        missing = next((at for at in levels if at not in cells), None)
        if missing:
            raise fail(missing, "is blank, but its column is not: every column needs its labels")
        heads[c] = tuple(map(label, levels))
    if gap and (extra := next((at for at in sorted(cells) if at[0] == top - 1 and at[1] >= left), None)):
        raise fail(extra, "must be blank: with columnDimension > 1 a blank row follows the headers "
                          "(or set multiColumnBlankRow: False)")

    def value_at(at: tuple[int, int]) -> Any:
        """The value of a cell after substitution, None to leave the record out."""
        value = cells.get(at)
        if value is None:
            return blanks[0] if dense else None
        if kind != "set" and at in sheet.serials:
            value = sheet.serials[at]
        for old, new in substitutes:
            if type(value) is not bool and value == old:
                return new
        if kind == "set":
            text = label(at)
            if len(text.encode()) > 255:
                raise fail(at, "holds more than 255 bytes of explanatory text")
            return " ".join(text.splitlines())
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise fail(at, f"holds {str(value)[:30]!r}, which is not a number (see valueSubstitutions)")
        if not math.isfinite(value):
            raise fail(at, "holds a number that is not finite (see valueSubstitutions)")
        return float(value) + 0.0  # a stored -0.0 is zero, not EPS

    records: dict[Key, Any] = {}
    seen: dict[Key, tuple[int, int]] = {}
    above: list[Optional[str]] = [None] * rows
    for r in sorted({at[0] for at in cells if at[0] >= top}) if rows else [top]:
        labels = [(r, c) for c in range(col, col + rows)]
        if rows and not any(at in cells for at in labels) and not any((r, c) in cells for c in heads):
            continue
        for level, at in enumerate(labels):  # a blank label repeats the one above, as documented
            if at in cells:
                above[level] = label(at)
        for c, tail in heads.items():
            value = value_at((r, c))
            if value is None:
                continue
            if None in above:
                raise fail(labels[above.index(None)], "is blank, but its row has data")
            key = (*above, *tail)
            folded = tuple(map(fold_label, key))
            if folded in seen:
                raise fail((r, c), f"repeats the record ({', '.join(key)}) of {excel._a1(*seen[folded])}")
            seen[folded] = (r, c)
            records[key] = value  # type: ignore[index]
    dim = rows + columns
    return GdxSymbol(name, kind, dim, domain=["*"] * dim, records=records)
