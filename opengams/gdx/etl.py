"""The agents of GAMS Connect that read and write CSV, GDX and raw Excel cells, or transform symbols.

Written from https://www.gams.com/latest/docs/UG_GAMSCONNECT.html, without pandas. Differences: labels that only
differ in case are the same, so an agent whose result would hold a record twice stops, and the options that pass
arguments to pandas are refused. ``RawExcelWriter``, ``asParameter`` of Projection, and ``prefix`` and ``suffix``
of LabelManipulator are extensions: GAMS does not have them.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import io
import logging
import math
import operator
import os
import re
import statistics
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Callable, Optional, Sequence

from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.gdx import excel
from opengams.gdx.binary import write_gdx
from opengams.gdx.connect import ConnectDatabase, Literal, Options, substitutions, symbol_options
from opengams.gdx.exchange import default_extension, open_data, stored
from opengams.gdx.model import EPS, FIELDS, NA, UNDF, GdxSymbol, Key, fold_label, is_eps, special_name, written_name
from opengams.gdx.transfer import Container, column_names

logger = logging.getLogger(__name__)

_SPECIAL = {"INF": math.inf, "+INF": math.inf, "-INF": -math.inf, "EPS": EPS, "NA": NA, "UNDEF": UNDF}


def add(records: dict[Key, Any], seen: set[Key], where: str, key: Key, value: Any, hint: str = "") -> None:
    """Add a record that must not be there yet; labels are compared without case, and have to be possible in GAMS."""
    for label in key:
        if len(label.encode()) > 63 or any(char < " " for char in label) or '"' in label and "'" in label:
            raise OpenGAMSError(f"Connect: {where}: {label[:30]!r} cannot be a label: it has more than 63 bytes, a line break "
                                "or TAB, or both kinds of quotes")
    folded = tuple(map(fold_label, key))
    if folded in seen:
        raise OpenGAMSError(f"Connect: {where}: record ({', '.join(key)}) occurs twice{hint}")
    seen.add(folded)
    records[key] = value


def chosen(options: Options, flag: str, check: Callable[[Options], Any] = lambda item: None) -> Optional[list[tuple[str, str]]]:
    """The symbols an agent works on as (name, new name), or None for all; ``flag`` is readAll or writeAll."""
    whole = options.get(flag, (bool, str), "auto")
    if isinstance(whole, str) and whole.lower() != "auto":
        raise OpenGAMSError(f"Connect: {options.where}: {flag} must be True, False or auto, not {whole!r}")
    items = symbol_options(options, required=False)
    options.finish()
    names = []
    for item in items:
        name = item.get("name", str)
        names.append((name, item.get("newName", str, name)))
        check(item)
        item.finish()
    if isinstance(options.given.get("symbols"), list):
        if whole is True or not items:
            raise OpenGAMSError(f"Connect: {options.where}: give either {flag}: True or a list of symbols")
        return names
    if whole is False:
        raise OpenGAMSError(f"Connect: {options.where}: {flag} is False and symbols is missing")
    return None


def one_of_each(options: Options) -> None:
    """duplicateRecords: there are none in this database, so only "none", which would drop all of them, matters."""
    options.get("duplicateRecords", str, "all", ("all", "first", "last"))


# ---------------------------------------------------------------------------- GAMS and GDX


def read_gams(db: ConnectDatabase, options: Options) -> None:
    names = chosen(options, "readAll")
    for name, new in names if names is not None else [(name, name) for name in db.gams.names()]:
        symbol = db.gams.read(name)
        if symbol is None:
            raise OpenGAMSError(f"Connect: GAMSReader: {name} is not a symbol of the program")
        if symbol.kind != "alias":
            db.put(new, replace(symbol, name=new))
        elif names is not None:
            raise NotSupportedError(f"Connect: GAMSReader: {name} is an alias of the universal set")


def read_gdx(db: ConnectDatabase, options: Options) -> None:
    path = db.input(options.where, default_extension(options.get("file", str)))
    names = chosen(options, "readAll")
    file = open_data(path)
    try:
        for name, new in names if names is not None else [(s.name, s.name) for s in file.symbols.values()]:
            if file.symbols.find(name) is None:
                raise OpenGAMSError(f"Connect: GDXReader: {name} is not in {path}")
            root = file.symbols.follow(name)
            if root is not None and root.kind != "alias":
                db.put(new, replace(file.load(root.name), name=new))
            elif names is not None:
                raise NotSupportedError(f"Connect: GDXReader: {name} is an alias of the universal set")
    finally:
        file.close()


def write_gdx_file(db: ConnectDatabase, options: Options) -> None:
    path = db.path(default_extension(options.get("file", str)))
    one_of_each(options)
    names = chosen(options, "writeAll", one_of_each)
    write_gdx(path, [replace(db.get(options.where, name), name=new) for name, new in names] if names is not None
              else list(db.container.values()))


# ---------------------------------------------------------------------------- CSV

# What pandas.read_csv takes for a missing value
_MISSING = {"", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN", "<NA>", "N/A", "NA",
            "NULL", "NaN", "n/a", "nan", "null"}


def _character(options: Options, name: str, default: str) -> str:
    value = options.get(name, str, default)
    if len(value) != 1:
        raise NotSupportedError(f"Connect: {options.where}: {name} must be one character, not {value!r} "
                                r'(for a TAB, write "\t" in double quotes)')
    return value


def _number_mark(options: Options, name: str, default: str) -> str:
    """A separator inside numbers, which must not be a part of a number itself."""
    value = _character(options, name, default)
    if value in "+-eE" or value.isdigit():
        raise OpenGAMSError(f"Connect: {options.where}: {name} cannot be {value!r}, which numbers contain")
    return value


def _columns(options: Options, name: str, given: Any, titles: Sequence[str], width: int) -> list[int]:
    """Column positions, from 0: 3, "1:2, 5:lastCol", [1, 2] or, by title, ["i", "j"]."""

    def refuse(what: Any) -> OpenGAMSError:
        return OpenGAMSError(f"Connect: {options.where}: {name}: no column {what!r}; the file has {width}")

    def position(text: str) -> int:
        text = text.strip()
        number = width if text == "lastCol" else int(text) if text.isdigit() else 0
        if not 1 <= number <= width:
            raise refuse(text)
        return number

    out: list[int] = []
    for part in given.split(",") if isinstance(given, str) else given if isinstance(given, list) else [given]:
        if isinstance(part, str) and isinstance(given, list):
            if list(titles).count(part) != 1:
                raise refuse(part)
            out.append(titles.index(part))
        elif isinstance(part, str) and ":" in part:
            first, last = map(position, part.split(":", 1))
            if last < first:
                raise refuse(part.strip())
            out += range(first - 1, last)
        elif isinstance(part, (int, str)) and not isinstance(part, bool):
            out.append(position(str(part)) - 1)
        else:
            raise refuse(part)
    if len(set(out)) < len(out):
        raise OpenGAMSError(f"Connect: {options.where}: {name} names a column twice")
    return out


def read_csv(db: ConnectDatabase, options: Options) -> None:
    name, file = options.get("name", str), options.get("file", str)
    separator, decimal = _character(options, "fieldSeparator", ","), _number_mark(options, "decimalSeparator", ".")
    thousands = _number_mark(options, "thousandsSeparator", "") if options.given.get("thousandsSeparator") is not None else ""
    quoting = options.get("quoting", int, 0)
    header = options.get("header", (bool, str, list), "infer")
    given_names: list[Any] = options.get("names", list, [])
    skip = options.get("skipRows", (int, list), 0)
    auto_row, auto_column = options.get("autoRow", str, None), options.get("autoColumn", str, None)
    index_columns, value_columns = (options.get(key, (int, str, list), None) for key in ("indexColumns", "valueColumns"))
    stack = options.get("stack", (bool, str), "infer")
    kind = "set" if options.get("type", str, "par", ("par", "set")) == "set" else "par"
    values = substitutions(name, options.get("valueSubstitutions", dict, {}), kind)
    labels: dict[Any, Any] = options.get("indexSubstitutions", dict, {})
    options.finish()
    where = f"CSVReader: {name}"
    if quoting not in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL, csv.QUOTE_NONE):
        raise NotSupportedError(f"Connect: {where}: only quoting 0, 1 and 3 are supported")
    if len({separator, decimal, thousands}) < 3:
        raise OpenGAMSError(f"Connect: {where}: fieldSeparator, decimalSeparator and thousandsSeparator must differ")
    for key, value in (("header", header), ("stack", stack)):
        if isinstance(value, str) and value.lower() != "infer":
            raise OpenGAMSError(f"Connect: {where}: invalid value {value!r} for {key}")

    rows: list[tuple[int, list[str]]] = []  # with the line at which each ends
    with open(db.input(options.where, file), encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter=separator, quoting=quoting, strict=True)
        try:
            for number, cells in enumerate(reader, 1):
                if cells and (number not in skip if isinstance(skip, list) else number > skip):
                    rows.append((reader.line_num, cells))
        except csv.Error as exc:
            raise OpenGAMSError(f"Connect: {where}: {file}, line {reader.line_num}: {exc}") from exc

    heads: list[list[str]] = []
    if isinstance(header, list):  # several header rows
        if not header or not all(isinstance(n, int) and 1 <= n <= len(rows) for n in header):
            raise OpenGAMSError(f"Connect: {where}: header must list rows of the data, not {header!r}")
        if kind == "set" or value_columns is not None or given_names or stack is False:
            raise OpenGAMSError(f"Connect: {where}: several header rows need a parameter, and all columns but the "
                                "indexColumns are its values")
        heads = [rows[n - 1][1] for n in header]
        rows, auto_row, auto_column = rows[max(header):], None, None
    elif rows and (header is True or header == "infer" and not given_names):
        heads = [rows[0][1]]
        rows = rows[1:]
    if not heads and not rows:
        raise OpenGAMSError(f"Connect: {where}: {file} holds no data")
    width = len(heads[0]) if heads else len(given_names) or len(rows[0][1])
    if any(len(head) != width for head in heads) or given_names and len(given_names) != width:
        raise OpenGAMSError(f"Connect: {where}: the header rows or names do not fit the {width} columns")
    titles = [str(title) for title in given_names] or [
        cell.rstrip() or f"Unnamed: {n}" for n, cell in enumerate(heads[0] if len(heads) == 1 else [])]
    index = _columns(options, "indexColumns", index_columns, titles, width) if index_columns is not None else []
    if isinstance(header, list):
        columns: list[int] = [n for n in range(width) if n not in index]
        if rows and all(n >= len(rows[0][1]) or rows[0][1][n] in _MISSING for n in columns):
            rows = rows[1:]  # the names of the index columns
    elif value_columns is not None:
        columns = _columns(options, "valueColumns", value_columns, titles, width)
    elif kind == "set":
        columns = []
    else:
        raise OpenGAMSError(f"Connect: {where}: option valueColumns is required for parameters")
    if set(index) & set(columns):
        raise OpenGAMSError(f"Connect: {where}: a column is in both indexColumns and valueColumns")

    absent: set[str] = set()  # texts such as NA that count as blank cells

    def label(text: str) -> Optional[str]:
        """A label after substitution, None if it is missing."""
        missing = text in _MISSING
        for old, new in labels.items():
            if (old != old and missing) or (old == old and excel._label(old) == text):
                return None if new is None or new != new else excel._label(new)
        if missing and text:
            absent.add(text)
        return None if missing else text.rstrip()

    stacked = isinstance(header, list) or (len(columns) > 1 if stack == "infer" else bool(stack))
    if not stacked and len(columns) > 1:
        raise OpenGAMSError(f"Connect: {where}: several valueColumns need stack: True")
    tails: dict[int, Optional[Key]] = {}
    for n, column in enumerate(columns, 1):
        if not stacked:
            tails[column] = ()
        elif auto_column is not None:
            tails[column] = (f"{auto_column}{n}",)
        elif not titles and not isinstance(header, list):
            raise OpenGAMSError(f"Connect: {where}: several valueColumns need a header, names or autoColumn")
        else:
            parts = [label(cell) for cell in ([head[column] for head in heads] if isinstance(header, list) else [titles[column]])]
            tails[column] = None if None in parts else tuple(part for part in parts if part is not None)

    point = re.escape(decimal)
    # 1.25 is no number if "." separates thousands, and neither is 0.125: groups have three digits and start with 1 to 9
    grouped = rf"|[1-9]\d{{0,2}}(?:{re.escape(thousands)}\d{{3}})+" if thousands else ""
    pattern = re.compile(rf"[-+]?(?:(?:\d+{grouped})(?:{point}\d*)?|{point}\d+)(?:[eE][-+]?\d+)?", re.ASCII)

    def number(line: int, text: str) -> Any:
        plain = text.strip()
        value: Any = float(plain.replace(thousands, "").replace(decimal, ".")) + 0.0 if pattern.fullmatch(plain) else text
        for old, new in values:
            if type(old) is type(value) is str and old == value or isinstance(old, (int, float)) and old == value:
                return new
        if isinstance(value, str) or not math.isfinite(value):
            raise OpenGAMSError(f"Connect: {where}: {file}, line {line}: {text[:30]!r} is not a finite number "
                                "with these separators (see valueSubstitutions)")
        return value

    def text(line: int, given: str) -> Any:
        for old, new in values:
            if excel._label(old) == given:
                return new
        if len(given.encode()) > 255:
            raise OpenGAMSError(f"Connect: {where}: {file}, line {line}: explanatory text of more than 255 bytes")
        return " ".join(given.splitlines())

    blank = next((new for old, new in values if old != old), None)
    convert = text if kind == "set" else number
    records: dict[Key, Any] = {}
    seen: set[Key] = set()
    for n, (line, cells) in enumerate(rows, 1):
        if len(cells) > width:
            raise OpenGAMSError(f"Connect: {where}: {file}, line {line}: {len(cells)} fields instead of {width}")
        cells = cells + [""] * (width - len(cells))
        key = [f"{auto_row}{n}"] if auto_row is not None else []
        for column in index:
            found = label(cells[column])
            if found is None:
                break
            key.append(found)
        else:
            if not columns:
                add(records, seen, f"{where}: {file}, line {line}", tuple(key), "")
            for column in columns:
                tail, cell = tails[column], cells[column]
                value = blank if cell in _MISSING else convert(line, cell)
                if value is None and cell in _MISSING and cell:
                    absent.add(cell)
                if tail is not None and value is not None:
                    add(records, seen, f"{where}: {file}, line {line}", (*key, *tail), value)
    if absent:
        logger.warning("Connect: %s: %s: cells with %s count as blank, as in GAMS; without a substitution for .nan their records "
                       "are left out", where, file, ", ".join(sorted(absent)))
    dim = (auto_row is not None) + len(index) + (max(len(heads), 1) if isinstance(header, list) else int(stacked))
    # GAMS Transfer calls the index columns so, which shows in the header of a CSVWriter
    known = ["*"] * (auto_row is not None) + [titles[n] if titles and re.fullmatch(r"[A-Za-z]\w{0,62}", titles[n], re.ASCII) else "*"
                                              for n in index]
    domain = [*known, *(f"level_{n}" for n in range(len(known), dim))]
    db.put(name, GdxSymbol(name, kind, dim, domain=domain, records=records))


def write_csv(db: ConnectDatabase, options: Options) -> None:
    name, path = options.get("name", str), db.path(options.get("file", str))
    separator, decimal = _character(options, "fieldSeparator", ","), _number_mark(options, "decimalSeparator", ".")
    header, set_header = options.get("header", bool, True), options.get("setHeader", str, None)
    quoting = options.get("quoting", int, 0)
    skip_text, unstack = options.get("skipText", bool, False), options.get("unstack", (bool, list), False)
    given: dict[Any, Any] = options.get("valueSubstitutions", dict, {})
    options.finish()
    where = f"CSVWriter: {name}"
    symbol = db.get("CSVWriter", name)
    if symbol.kind not in ("set", "par"):
        raise OpenGAMSError(f"Connect: {where} is a variable or equation; turn it into a parameter with a Projection")
    if quoting > 3:
        raise OpenGAMSError(f"Connect: {where}: quoting must be 0, 1, 2 or 3")
    if isinstance(unstack, list) and len(unstack) > 1:
        raise NotSupportedError(f"Connect: {where}: only one dimension can be unstacked")
    place = -1 if unstack is False or unstack == [] else symbol.dim - 1 if unstack is True else unstack[0] - 1
    if place >= 0 and symbol.dim < 2 or place >= symbol.dim or place < -1 or place >= 0 and skip_text:
        raise OpenGAMSError(f"Connect: {where}: unstack does not fit a symbol of {symbol.dim} dimension(s) with values")

    def shown(value: Any) -> Any:
        value = written_name(value) or value if symbol.kind == "par" else value
        for old, new in given.items():
            if type(old) is not bool and old == value:
                value = "" if new is None or new != new else new
                break
        return repr(value).replace(".", decimal) if isinstance(value, float) and decimal != "." else value

    titles = column_names(symbol.domain or ["*"] * symbol.dim)
    rows: list[list[Any]]
    if place >= 0:
        columns = list(dict.fromkeys(key[place] for key in symbol.records))
        table: dict[Key, dict[str, Any]] = {}
        for key, value in symbol.records.items():
            table.setdefault(key[:place] + key[place + 1:], {})[key[place]] = shown(value)
        titles = titles[:place] + titles[place + 1:] + columns
        rows = [[*key, *(cells.get(column, "") for column in columns)] for key, cells in table.items()]
    elif symbol.kind == "set" and skip_text:
        rows = [list(key) for key in symbol.records]
    else:
        titles = [*titles, "element_text" if symbol.kind == "set" else "value"]
        rows = [[*key, shown(value)] for key, value in symbol.records.items()]
    out = io.StringIO()
    if set_header is not None:
        out.write(set_header + "\n")
    writer = csv.writer(out, delimiter=separator, quoting=quoting, lineterminator="\n")
    try:
        writer.writerows([*([titles] if header and set_header is None else []), *rows])
    except csv.Error as exc:
        raise OpenGAMSError(f"Connect: {where}: {exc}") from exc
    temp = f"{path}.{os.urandom(6).hex()}.tmp"
    try:
        with open(temp, "x", encoding="utf-8", newline="") as handle:
            handle.write(out.getvalue())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


# ---------------------------------------------------------------------------- Projection

_SUFFIXES = {"l": 0, "m": 1, "lo": 2, "up": 3, "scale": 4}
_METHODS: dict[str, Callable[[list[float]], float]] = {
    "max": max, "min": min, "mean": statistics.fmean, "median": statistics.median, "prod": math.prod, "sum": math.fsum,
    "nunique": lambda values: float(len(set(values))), "std": lambda values: statistics.stdev(values) if len(values) > 1 else NA,
    "sem": lambda values: statistics.stdev(values) / math.sqrt(len(values)) if len(values) > 1 else NA,
}


def _index_space(text: str, where: str) -> tuple[str, str, Optional[list[str]]]:
    """name.suffix(i,j) as (name, suffix, indices)."""
    match = re.fullmatch(r"\s*([A-Za-z]\w*)(?:\.(\w+|\[[\w\s,]*\]))?\s*(?:\(([^()]*)\))?\s*", text)
    if not match:
        raise OpenGAMSError(f"Connect: {where}: {text!r} is not of the form symbol(i,j)")
    indices = None if match[3] is None else [part.strip() for part in match[3].split(",")] if match[3].strip() else []
    if indices is not None and not all(indices):
        raise OpenGAMSError(f"Connect: {where}: {text!r} has an empty index")
    return match[1], (match[2] or "").lower(), indices


def _aggregate(method: str, values: list[Any], where: str) -> Any:
    if method in ("first", "last"):
        return values[0 if method == "first" else -1]
    special = next((value for value in values if value != value), None)
    if special is not None:  # pandas would leave NA and UNDEF out
        return special
    if method in ("sum", "max", "min") and all(map(is_eps, values)):
        return EPS
    try:
        result = _METHODS[method](values)
    except (ValueError, OverflowError, AttributeError) as exc:  # INF - INF
        raise OpenGAMSError(f"Connect: {where}: {method} is undefined: {exc}") from exc
    if math.isinf(result) and all(map(math.isfinite, values)):
        raise OpenGAMSError(f"Connect: {where}: overflow in {method}")
    if result != result and method not in ("std", "sem"):
        raise OpenGAMSError(f"Connect: {where}: {method} is undefined for infinite values")
    return result if result != result else result + 0.0


def project(db: ConnectDatabase, options: Options) -> None:
    given = options.get("name", (str, list))
    target, target_suffix, wanted = _index_space(options.get("newName", str), "Projection")
    method = options.get("aggregationMethod", str, "", (*_METHODS, "first", "last"))
    as_set, as_parameter = options.get("asSet", bool, False), options.get("asParameter", bool, False)
    text = options.get("text", str, None)
    options.finish()
    where = f"Projection: {target}"
    if target_suffix or as_set and as_parameter:
        raise OpenGAMSError(f"Connect: {where}: " + ("newName takes no suffix" if target_suffix else "asSet and asParameter exclude each other"))
    if isinstance(given, list):  # scalars become the records of one symbol, which is then projected onto itself
        scalars = [db.get("Projection", str(name)) for name in given]
        if not scalars or len({s.kind for s in scalars}) > 1 or any(s.dim or s.kind == "set" for s in scalars):
            raise OpenGAMSError(f"Connect: {where}: a list of names needs scalars of the same type")
        if wanted is not None and len(wanted) != 1:
            raise OpenGAMSError(f"Connect: {where}: a list of scalars becomes a symbol with one index, not {len(wanted)}")
        records: dict[Key, Any] = {}
        seen: set[Key] = set()
        for name, scalar in zip(given, scalars):
            default = 0.0 if scalar.kind == "par" else None
            if (value := scalar.records.get((), default)) is None:
                raise OpenGAMSError(f"Connect: {where}: {name} has no record")
            if not as_set or scalar.kind != "par" or stored(value):  # a parameter that is 0 has no record in GAMS
                add(records, seen, where, (str(name),), value)
        source = replace(scalars[0], dim=1, domain=["*"], text="", records=records)
        name, suffix, wanted = str(given[0]), "", wanted or ["uni"]
        indices: Optional[list[str]] = wanted
    else:
        name, suffix, indices = _index_space(given, "Projection")
        source = db.get("Projection", name)
    indices = indices if indices is not None else []
    if len(indices) != source.dim or len(set(indices)) < len(indices):
        raise OpenGAMSError(f"Connect: {where}: {given!r} needs {source.dim} different indices")
    wanted = wanted if wanted is not None else []
    if missing := [index for index in wanted if index not in indices]:
        raise OpenGAMSError(f"Connect: {where}: index {missing[0]!r} does not occur in {given!r}")
    if len(wanted) > 20 - bool(suffix):
        raise OpenGAMSError(f"Connect: {where}: more than 20 dimensions")
    kind, items = source.kind, list(source.records.items())
    extra: list[str] = []
    if suffix:
        if kind not in ("var", "equ"):
            raise OpenGAMSError(f"Connect: {where}: {name} is no variable or equation, so it has no .{suffix}")
        fields = re.findall(r"\w+", suffix)
        fields = list(_SUFFIXES) if fields == ["all"] else fields
        if not fields or any(field not in _SUFFIXES for field in fields):
            raise OpenGAMSError(f"Connect: {where}: unknown suffix .{suffix}")
        kind = "par"
        if suffix == "all" or suffix.startswith("["):  # one more index holds the names of the fields
            extra = [f"level_{len(wanted)}"]
            items = [((*key, FIELDS[_SUFFIXES[field]]), value[_SUFFIXES[field]]) for key, value in items for field in fields]
        else:
            items = [(key, value[_SUFFIXES[suffix]]) for key, value in items]
    elif as_parameter and kind in ("var", "equ"):
        raise OpenGAMSError(f"Connect: {where}: name a suffix, as in {name}.l, to turn {name} into a parameter")
    if text is not None and not as_set and kind != "set":
        raise OpenGAMSError(f"Connect: {where}: text is only for sets")
    for index in re.findall(r"\{(\w+)\}", text or ""):  # also if there is no record that would get the text
        if index != "element_text" and index not in indices:
            raise OpenGAMSError(f"Connect: {where}: text refers to {{{index}}}, which is no index of {given!r}")

    places = [indices.index(index) for index in wanted] + [source.dim] * len(extra)

    def element_text(key: Key, value: Any) -> str:
        if text is None:
            return value if kind == "set" else ""

        def insert(match: re.Match[str]) -> str:
            if match[1] == "element_text":
                return value if kind == "set" else written_name(value) or str(value) if kind == "par" else ""
            return key[indices.index(match[1])]

        return re.sub(r"\{(\w+)\}", insert, text)

    to_set = as_set or kind == "set" and not as_parameter
    if to_set:
        items = [(key, element_text(key, value)) for key, value in items]
    elif kind == "set":  # asParameter
        items = [(key, 1.0) for key, _ in items]
    kind = "set" if to_set else "par" if as_parameter else kind
    if method not in ("", "first", "last") and kind != "par":
        raise OpenGAMSError(f"Connect: {where}: aggregationMethod {method} is only for parameters")
    if kind == "set" and not places:
        raise OpenGAMSError(f"Connect: {where}: a set needs an index")
    groups: dict[Key, tuple[Key, list[Any]]] = {}
    for key, value in items:
        short = tuple([key[place] for place in places])
        groups.setdefault(tuple(map(fold_label, short)), (short, []))[1].append(value)
    records = {}
    for key, values in groups.values():
        if not method and len(values) > 1 and not (kind == "set" and len(set(values)) == 1):
            raise OpenGAMSError(f"Connect: {where}: {len(values)} records become ({', '.join(key)}); choose an aggregationMethod")
        records[key] = _aggregate(method, values, where) if method else values[0]
    domain = [*(source.domain or ["*"] * source.dim), *extra]
    db.put(target, GdxSymbol(target, kind, len(places), source.text, [domain[place] for place in places],
                             source.subtype if kind == source.kind and kind != "set" else "", records))


# ---------------------------------------------------------------------------- Filter

_OPERATORS: dict[type, Callable[..., Any]] = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Mod: operator.mod,
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor,
    ast.Invert: operator.not_,
}


def _rule(text: str, identifier: str, where: str) -> Callable[[float], bool]:
    """Compile a rule such as ``(x>0) & (x<10)``. It is not run as Python: a number is no pandas Series."""
    refused = NotSupportedError(f"Connect: {where}: rule {text!r} may only compare and compute with numbers and {identifier}, "
                                "and join comparisons in parentheses with &, | and ~")

    def build(node: ast.AST) -> Callable[[float], Any]:
        if isinstance(node, ast.Name) and node.id == identifier:
            return lambda x: x
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return lambda x, value=node.value: value
        logical = isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor)) or (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op, parts = _OPERATORS.get(type(node.ops[0])), [node.left, node.comparators[0]]
        elif isinstance(node, ast.BinOp):
            op, parts = _OPERATORS.get(type(node.op)), [node.left, node.right]
        elif isinstance(node, ast.UnaryOp):
            op, parts = _OPERATORS.get(type(node.op)), [node.operand]
        else:
            raise refused
        if op is None or any(_is_logical(part) != logical for part in parts):
            raise refused
        built, apply = [build(part) for part in parts], op
        return lambda x: apply(*[part(x) for part in built])

    try:
        tree = ast.parse(text.strip(), mode="eval").body
    except SyntaxError as exc:
        raise OpenGAMSError(f"Connect: {where}: rule {text!r}: {exc.msg}") from exc
    if not _is_logical(tree):
        raise refused
    return build(tree)


def _is_logical(node: ast.AST) -> bool:
    return isinstance(node, ast.Compare) or isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor)) or (
        isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert))


def _dimensions(options: Options, dim: int, kinds: Any = (int, str)) -> list[int]:
    """The option dimension as positions from 0."""
    given = options.get("dimension", kinds, "all")
    if isinstance(given, str):
        if given.lower() != "all":
            raise OpenGAMSError(f"Connect: {options.where}: dimension must be all or a number, not {given!r}")
        return list(range(dim))
    out = given if isinstance(given, list) else [given]
    if not all(type(n) is int and 1 <= n <= dim for n in out):
        raise OpenGAMSError(f"Connect: {options.where}: there is no dimension {given}, only {dim}")
    return [n - 1 for n in out]


def filter_records(db: ConnectDatabase, options: Options) -> None:
    name = options.get("name", str)
    new = options.get("newName", str, None)
    label_filters, value_filters = (options.get(key, list, []) for key in ("labelFilters", "valueFilters"))
    options.finish()
    source = db.get("Filter", name)
    tests: list[Callable[[Key, Any], bool]] = []
    for given in label_filters:
        item = Options(f"Filter: {name}: labelFilters", given)
        places = _dimensions(item, source.dim)
        ways = [way for way in ("keep", "reject", "regex") if item.given.get(way) is not None]
        if len(ways) != 1:
            raise OpenGAMSError(f"Connect: {item.where}: give one of keep, reject and regex")
        if ways[0] == "regex":
            matches: Callable[[str], Any] = re.compile(item.get("regex", str)).fullmatch
        else:
            matches = {excel._label(label) for label in item.get(ways[0], list)}.__contains__
        item.finish()
        tests.append(lambda key, value, places=places, matches=matches, keep=ways[0] != "reject":
                     all(bool(matches(key[place])) == keep for place in places))
    for given in value_filters:
        item = Options(f"Filter: {name}: valueFilters", given)
        if source.kind == "set":
            raise OpenGAMSError(f"Connect: {item.where}: a set has no values")
        fields = ("value",) if source.kind == "par" else FIELDS
        attribute = item.get("attribute", str, "all", ("all", *fields))
        at = range(len(fields)) if attribute == "all" else [fields.index(attribute)]
        identifier, rule = item.get("ruleIdentifier", str, "x"), item.get("rule", str, None)
        special = item.get("rejectSpecialValues", (str, list), [])
        special = [special] if isinstance(special, str) else special
        item.finish()
        if unknown := [text for text in special if str(text).upper() not in _SPECIAL]:
            raise OpenGAMSError(f"Connect: {item.where}: rejectSpecialValues: {unknown[0]!r} is not one of {', '.join(_SPECIAL)}")
        rejected = {special_name(_SPECIAL[str(text).upper()]) for text in special}
        accepts = _rule(rule, identifier, item.where) if rule is not None else lambda x: True
        tests.append(lambda key, value, at=at, rejected=rejected, accepts=accepts, single=source.kind == "par": all(
            accepts(v) and special_name(v) not in rejected
            for v in ([value] if single else [value[n] for n in at])))
    kept = {key: value for key, value in source.records.items() if all(test(key, value) for test in tests)}
    db.put(new or name, replace(source, name=new or source.name, records=kept), over=new is None)


# ---------------------------------------------------------------------------- LabelManipulator


def manipulate_labels(db: ConnectDatabase, options: Options) -> None:
    ways = [way for way in ("case", "code", "map", "regex", "prefix", "suffix") if options.given.get(way) is not None]
    if len(ways) > 1 or not ways and not set(options.given) - {"symbols", "dimension", "trace"}:
        raise OpenGAMSError("Connect: LabelManipulator: give one of case, code, map, regex, prefix and suffix")
    output = ""
    change: Callable[[str], Any] = str
    if ways and ways[0] in ("prefix", "suffix"):
        fix = options.get(ways[0], str)
        change = (lambda label: fix + label) if ways[0] == "prefix" else (lambda label: label + fix)
    elif ways:
        item = Options(f"LabelManipulator: {ways[0]}", options.get(ways[0], dict))
        if ways[0] != "map":
            output = item.get("outputSet", str, "")
        if ways[0] == "case":
            rule = item.get("rule", str)
            if rule.lower() not in ("lower", "upper", "capitalize"):
                raise NotSupportedError(f"Connect: {item.where}: rule must be lower, upper or capitalize, not {rule!r}")
            change = getattr(str, rule.lower())
        elif ways[0] == "code":  # any Python, which only runs with --allow-exec, as all of Connect does
            identifier, code = item.get("ruleIdentifier", str, "x"), compile(item.get("rule", str).strip(), "<rule>", "eval")

            def change(label: str) -> Any:
                try:
                    return eval(code, {identifier: label})
                except Exception as exc:
                    raise OpenGAMSError(f"Connect: LabelManipulator: code failed for {label!r}: {type(exc).__name__}: {exc}") from exc
        elif ways[0] == "regex":
            pattern, by = re.compile(item.get("pattern", str)), item.get("replace", str)
            change = lambda label: pattern.sub(by, label)  # noqa: E731
        else:
            invert, table = item.get("invert", bool, False), db.get("LabelManipulator", item.get("setName", str))
            if table.kind != "set" or table.dim != 1:
                raise OpenGAMSError(f"Connect: {item.where}: {table.name} is not a one-dimensional set")
            pairs = [(text, key[0]) if invert else (key[0], text) for key, text in table.records.items() if text]
            if len({old for old, _ in pairs}) < len(pairs):
                raise OpenGAMSError(f"Connect: {item.where}: {table.name} has the same text twice")
            mapping = dict(pairs)
            change = lambda label: mapping.get(label, label)  # noqa: E731
        item.finish()
    whole = _symbol_list(db, options)
    options.finish()
    applied: dict[str, str] = {}

    def changed(label: str) -> str:
        new = change(label)
        if not isinstance(new, str):
            raise OpenGAMSError(f"Connect: LabelManipulator: {label!r} became {new!r}, which is not text")
        new = new.rstrip()
        if new != label:
            applied[label] = new
        return new

    planned = []
    for name, new_name, places in whole:
        source = db.get("LabelManipulator", name)
        records: dict[Key, Any] = {}
        seen: set[Key] = set()
        for key, value in source.records.items():
            new_key = tuple([changed(label) if n in places else label for n, label in enumerate(key)])
            add(records, seen, f"LabelManipulator: {name}", new_key, value, " after the change")
        planned.append((new_name or source.name, replace(source, name=new_name or source.name, records=records), not new_name))
    for symbol_name, symbol, over in planned:
        db.put(symbol_name, symbol, over)
    if output:
        db.put(output, GdxSymbol(output, "set", 1, domain=["*"], records={(old,): new for old, new in applied.items()}))


def _symbol_list(db: ConnectDatabase, options: Options) -> list[tuple[str, Optional[str], list[int]]]:
    """(name, new name or None, dimensions) of the symbols to change."""
    if not isinstance(options.given.get("symbols"), list):
        symbol_options(options, required=False)
        options.get("dimension", (int, str, list), "all")
        return [(symbol.name, None, _dimensions(options, symbol.dim, (int, str, list))) for symbol in db.container.values()]
    out = []
    for item in symbol_options(options):
        name = item.get("name", str)
        out.append((name, item.get("newName", str, None), _dimensions(item, db.get("LabelManipulator", name).dim, (int, str, list))))
        item.finish()
    options.get("dimension", (int, str, list), "all")
    return out


# ---------------------------------------------------------------------------- PythonCode


def run_python(db: ConnectDatabase, options: Options) -> None:
    """Run Python that sees ``connect.container``, ``instructions`` and ``gams``. Only sets and parameters are in the container."""
    code = options.get("code", str)
    options.finish()
    container = Container()
    other = {key: symbol for key, symbol in db.container.items() if symbol.kind not in ("set", "par")}
    for symbol in db.container.values():
        if symbol.kind in ("set", "par"):
            container.take(symbol)
    instructions: list[Any] = []
    try:
        db.gams.run_python(code, {"connect": SimpleNamespace(container=container), "instructions": instructions})
    except OpenGAMSError as exc:
        if isinstance(code, Literal):  # count from the start of the instructions, not of the code
            exc.embedded_line = code.line + (getattr(exc, "embedded_line", None) or 0)
        raise
    db.container = {}
    for symbol in [*container.symbols(), *other.values()]:
        db.put(symbol.name, symbol)
    db.execute(instructions)


# ---------------------------------------------------------------------------- raw Excel cells


def _raw_names(options: Options) -> tuple[dict[str, str], dict[str, str]]:
    """The names of the symbols and the first part of the labels."""
    names = {key: options.get(f"{key}Name", str, key) for key in ("s", "w", "ws", "r", "c", "vs", "vu", "vf")}
    labels = {key: options.get(option, str, key.upper())
              for key, option in (("s", "sheetLabel"), ("r", "rowLabel"), ("c", "columnLabel"))}
    return names, labels


def _cut(text: str) -> str:
    """At most 255 bytes, the limit of explanatory texts."""
    return " ".join(text.encode()[:255].decode(errors="ignore").splitlines())


def read_raw_excel(db: ConnectDatabase, options: Options) -> None:
    file = options.get("file", str)
    names, labels = _raw_names(options)
    merged = options.get("mergedCells", bool, False)
    options.finish()
    book = excel._Book(db.workbook(options.where, file))
    titles = book.titles
    texts: dict[Key, str] = {}
    uels: dict[Key, str] = {}
    numbers: dict[Key, float] = {}
    short: dict[str, str] = {}  # long texts and their labels
    last_row = last_column = 0
    for n, title in enumerate(titles, 1):
        sheet = book.sheet(title)
        sheet.check_xls(book.display_name, excel._Notes())

        def fail(at: tuple[int, int], message: str) -> OpenGAMSError:
            return OpenGAMSError(f"Connect: RawExcelReader: cell {title}!{excel._a1(*at)} {message}")

        if sheet.uncached:
            raise fail(min(sheet.uncached), "holds a formula that was saved without a result and that OpenGAMS cannot compute")
        cells = sheet.filled() if merged else sheet.values
        for at in sorted(cells):
            value = cells[at]
            key = (f"{labels['s']}{n}", f"{labels['r']}{at[0]}", f"{labels['c']}{at[1]}")
            last_row, last_column = max(last_row, at[0]), max(last_column, at[1])
            if isinstance(value, dt.datetime):
                day = value.hour * 3600 + value.minute * 60 + value.second + value.microsecond / 1e6
                numbers[key] = value.toordinal() + 1721424.5 + day / 86400.0  # the Julian date
                text = str(value)
            elif isinstance(value, (dt.date, dt.time, dt.timedelta)):
                raise fail(at, "holds a time without a date, which is not supported")
            elif isinstance(value, (bool, int, float)):
                if not math.isfinite(value):
                    raise fail(at, "holds a number that is not finite")
                numbers[key], text = float(value) + 0.0, excel._label(value)
            else:
                text = str(value).rstrip()
                if text in excel._ERRORS:
                    raise fail(at, f"holds the Excel error {text}")
                texts[key] = _cut(text)
                if text.upper() in _SPECIAL:
                    numbers[key] = _SPECIAL[text.upper()]
            label = " ".join(text.splitlines())
            if len(label.encode()) > 63:
                if label not in short:
                    ending = f"~{len(short) + 1}"
                    short[label] = label.encode()[:63 - len(ending)].decode(errors="ignore") + ending
                label = short[label]
            uels[(*key, label)] = _cut(text)
    sheets = [f"{labels['s']}{n}" for n in range(1, len(titles) + 1)]

    def put(key: str, kind: str, dim: int, records: dict[Key, Any]) -> None:
        db.put(names[key], GdxSymbol(names[key], kind, dim, domain=["*"] * dim, records=records))

    put("s", "set", 1, {(sheet,): "" for sheet in sheets})
    put("w", "set", 1, {(title,): "" for title in titles})
    put("ws", "set", 2, {pair: "" for pair in zip(sheets, titles)})
    put("r", "set", 1, {(f"{labels['r']}{n}",): "" for n in range(1, last_row + 1)})
    put("c", "set", 1, {(f"{labels['c']}{n}",): "" for n in range(1, last_column + 1)})
    put("vs", "set", 3, texts)
    put("vu", "set", 4, uels)
    put("vf", "par", 3, numbers)


def write_raw_excel(db: ConnectDatabase, options: Options) -> None:
    """The way back from RawExcelReader: the cells of vs and vf in the sheets of ws. Other cells of the workbook stay."""
    file = options.get("file", str)
    names, labels = _raw_names(options)
    options.finish()
    if os.path.splitext(file)[1].lower() != ".xlsx":
        raise NotSupportedError(f"Connect: RawExcelWriter: {file}: only .xlsx files can be written")

    def fail(message: str) -> OpenGAMSError:
        return OpenGAMSError(f"Connect: RawExcelWriter: {message}")

    def records(key: str, kind: str, dim: int, required: bool) -> dict[Key, Any]:
        symbol = db.container.get(names[key].lower())
        if symbol is None and not required:
            return {}
        symbol = symbol or db.get("RawExcelWriter", names[key])
        if (symbol.kind, symbol.dim) != (kind, dim):
            raise fail(f"{names[key]} must be a {'set' if kind == 'set' else 'parameter'} with {dim} dimensions")
        return symbol.records

    sheets: dict[str, str] = {}
    spelling: dict[str, str] = {}  # Excel does not tell Data from DATA
    for sheet, title in records("ws", "set", 2, True):
        title = spelling.setdefault(title.lower(), title)
        if sheets.setdefault(fold_label(sheet), title) != title or not title:
            raise fail(f"{names['ws']} must have one name for sheet {sheet!r}, not {sheets[fold_label(sheet)]!r} and {title!r}")

    def place(key: Key) -> tuple[str, int, int]:
        at = []
        for prefix, label, most in ((labels["r"], key[1], excel._MAX_ROW), (labels["c"], key[2], excel._MAX_COL)):
            digits = label[len(prefix):]
            if fold_label(label[:len(prefix)]) != fold_label(prefix) or not digits.isdigit() or not 1 <= int(digits) <= most:
                raise fail(f"{label!r} is not {prefix} and a number of the sheet")
            at.append(int(digits))
        if fold_label(key[0]) not in sheets:
            raise fail(f"{names['ws']} has no name for sheet {key[0]!r}")
        return sheets[fold_label(key[0])], at[0], at[1]

    def by_cell(records: dict[Key, Any]) -> dict[tuple[str, int, int], tuple[Key, Any]]:
        """The records by the cell they stand for, which R1 and R01 share."""
        out: dict[tuple[str, int, int], tuple[Key, Any]] = {}
        for key, value in records.items():
            if (other := out.setdefault(place(key), (key, value))[0]) != key:
                raise fail(f"({', '.join(other)}) and ({', '.join(key)}) are the same cell")
        return out

    texts, numbers = by_cell(records("vs", "set", 3, False)), by_cell(records("vf", "par", 3, False))
    cells: list[tuple[str, int, int, Any]] = []
    for at, (key, value) in numbers.items():
        special = written_name(value)
        text = texts.get(at, (key, None))[1]
        if special and text is not None and text.upper() in _SPECIAL and special_name(_SPECIAL[text.upper()]) == special:
            continue  # a text such as INF, which stands for the number
        if text is not None or special:
            raise fail(f"({', '.join(key)}) " + (
                "has both a text and a number" if text is not None else f"is {special}, which is not a finite number"))
        cells.append((*at, value))
    cells += [(*at, text) for at, (_, text) in texts.items()]
    if not cells:
        raise fail(f"there are no cells in {names['vs']} and {names['vf']}")
    excel.put_cells(db.path(file), cells)


AGENTS: dict[str, Callable[[ConnectDatabase, Options], None]] = {
    "CSVReader": read_csv, "CSVWriter": write_csv, "Filter": filter_records, "GAMSReader": read_gams, "GDXReader": read_gdx,
    "GDXWriter": write_gdx_file, "LabelManipulator": manipulate_labels, "Projection": project, "PythonCode": run_python,
    "RawExcelReader": read_raw_excel, "RawExcelWriter": write_raw_excel,
}
