"""The object API that embedded Python code sees: ``gams.get``, ``gams.set``, ``gams.db``, ``gams.ws``.

Embedded code is arbitrary Python and is run as such; whether it may run at all is the caller's
decision. Behaviour follows the GAMS "Embedded Code Facility" documentation and, where that is
silent (formats of ``str(record)``), the MIT-licensed ``gamsapi`` package. ``import gams.transfer`` and
``import gams.connect`` give the parts of these packages that OpenGAMS has; other ``gams`` modules are refused.
"""

from __future__ import annotations

import ast
import builtins
import functools
import importlib.abc
import io
import math
import numbers
import os
import struct
import sys
import threading
import traceback
import types
import weakref
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from types import CodeType
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, Optional, Protocol

from opengams.errors import NotSupportedError, OpenGAMSError, SourceError, naming
from opengams.gdx import connect, transfer
from opengams.gdx.exchange import LoadItem, select
from opengams.gdx.model import EPS, MAX_DIM, NA, UNDF, VAR_DEFAULTS, GdxSymbol, Key, SymbolTable, fold_label, is_eps, is_na

# How GAMS shows its special values to Python: EPS is the smallest denormal, NA is any NaN.
SV_EPS = 4.94066e-324
SV_UNDEF = 1e300

_EQU_BOUNDS = {"g": (0.0, math.inf), "l": (-math.inf, 0.0), "n": (-math.inf, math.inf), "c": (0.0, math.inf)}
_LOCK = threading.RLock()  # environment, directory and stdout are process-wide


class KeyType:
    STRING, INT = "string", "int"


class KeyFormat:
    TUPLE, FLAT, SKIP, AUTO = "tuple", "flat", "skip", "auto"


class ValueFormat:
    TUPLE, FLAT, SKIP, AUTO = "tuple", "flat", "skip", "auto"


class RecordFormat:
    TUPLE, FLAT, AUTO = "tuple", "flat", "auto"


class MergeType:
    REPLACE, MERGE, DEFAULT = "replace", "merge", "default"


class DomainCheckType:
    FILTERED, CHECKED, DEFAULT = "filtered", "checked", "default"


def _choice(kind: type, value: Any) -> str:
    if isinstance(value, str) and value in vars(kind).values():
        return value
    raise OpenGAMSError(f"invalid {kind.__name__}: {value!r}")


def _read(value: float, eps: float = SV_EPS) -> float:
    if is_eps(value):
        return eps
    if value != value and not is_na(value):
        return SV_UNDEF
    return float(value)


def _write(value: Any) -> float:
    result = float(value)
    if result != result:
        return NA
    if result == SV_UNDEF:
        return UNDF
    if result == SV_EPS:
        return EPS
    return result + 0.0  # a plain -0.0 from Python is zero, not EPS


def _bits(value: Any) -> bytes:
    """Tells NA from UNDF and EPS from 0."""
    return b"".join(struct.pack("<d", number) for number in (value if isinstance(value, tuple) else (value,)))


def _defaults(info: GdxSymbol) -> tuple[float, ...]:
    if info.kind == "equ":
        return (0.0, 0.0, *_EQU_BOUNDS.get(info.subtype, (0.0, 0.0)), 1.0)
    return VAR_DEFAULTS[info.subtype or "free"]


class SymbolStore(Protocol):
    def names(self) -> list[str]:
        """Declared sets, parameters, variables, equations and aliases in declaration order."""

    def symbol(self, name: str, records: bool = True) -> Optional[GdxSymbol]:
        """A symbol by name (any case), None if not declared; ``records=False`` is metadata only."""


# --- the object-oriented view (gams.db and GDX databases) -----------------------------------


class _Record:
    def __init__(self, symbol: _Symbol, keys: Key, value: Any) -> None:
        self._symbol, self._keys, self._value = symbol, keys, value

    @property
    def symbol(self) -> _Symbol:
        return self._symbol

    @property
    def keys(self) -> list[str]:
        return list(self._keys)

    def key(self, index: int) -> str:
        return self._keys[index]

    def __str__(self) -> str:
        keys = f"({', '.join(self._keys)})" if self._symbol.dimension else ""
        return self._symbol.name + keys + self._tail()

    def _tail(self) -> str:
        raise NotImplementedError


class GamsSetRecord(_Record):
    @property
    def text(self) -> str:
        return self._value

    def _tail(self) -> str:
        return "  " + (self.text if self.text not in ("", " ") else "yes")


class GamsParameterRecord(_Record):
    @property
    def value(self) -> float:
        return _read(self._value)

    def _tail(self) -> str:
        return f"  value={self.value}" if self.value != 0 else ""


class _LevelRecord(_Record):
    level = property(lambda self: _read(self._value[0]))
    marginal = property(lambda self: _read(self._value[1]))
    lower = property(lambda self: _read(self._value[2]))
    upper = property(lambda self: _read(self._value[3]))
    scale = property(lambda self: _read(self._value[4]))

    def _tail(self) -> str:
        names = ("level", "marginal", "lower", "upper", "scale")
        return "".join(
            f"  {name}={getattr(self, name)}"
            for name, default in zip(names, _defaults(self._symbol._info))
            if getattr(self, name) != default
        )


class GamsVariableRecord(_LevelRecord):
    pass


class GamsEquationRecord(_LevelRecord):
    pass


class _Symbol:
    _record: type[_Record]

    def __init__(self, database: GamsDatabase, name: str, info: GdxSymbol) -> None:
        self._database, self._name, self._declared = database, name, info  # info: an alias is followed

    @functools.cached_property
    def _info(self) -> GdxSymbol:  # on first use: finding the dimension can take a look at the whole program
        return self._database._complete(self._declared)

    name = property(lambda self: self._name)
    text = property(lambda self: self._declared.text)
    dimension = property(lambda self: self._info.dim)
    database = property(lambda self: self._database)
    number_records = property(lambda self: len(self))

    @property
    def domains_as_strings(self) -> list[str]:
        return list(self._info.domain) or ["*"] * self._info.dim

    def _records(self) -> dict[Key, Any]:
        return self._database._load(self._declared.name).records

    def __len__(self) -> int:
        return len(self._records())

    def __iter__(self) -> Iterator[_Record]:
        for key, value in list(self._records().items()):
            yield self._record(self, key, value)

    def first_record(self) -> _Record:
        for record in self:
            return record
        raise OpenGAMSError(f"symbol '{self.name}' is empty")

    def find_record(self, keys: Any = None) -> _Record:
        wanted = [keys] if isinstance(keys, str) else list(keys or ())
        if len(wanted) != self.dimension:
            raise OpenGAMSError(f"symbol '{self.name}' has dimension {self.dimension}, got {len(wanted)} keys")
        folded = [fold_label(k) for k in wanted]
        for key, value in self._records().items():
            if [fold_label(k) for k in key] == folded:
                return self._record(self, key, value)
        raise OpenGAMSError(f"cannot find record {wanted} in symbol '{self.name}'")

    __getitem__ = find_record


class GamsSet(_Symbol):
    _record = GamsSetRecord


class GamsParameter(_Symbol):
    _record = GamsParameterRecord


class GamsVariable(_Symbol):
    _record = GamsVariableRecord


class GamsEquation(_Symbol):
    _record = GamsEquationRecord


_CLASSES: dict[str, type[_Symbol]] = {
    "set": GamsSet, "alias": GamsSet, "par": GamsParameter, "var": GamsVariable, "equ": GamsEquation,
}


def _follow(name: str, meta: Callable[[str], Optional[GdxSymbol]]) -> GdxSymbol:
    info = meta(name)
    while info is not None and info.kind == "alias" and info.alias_of != "*":
        info = meta(info.alias_of)
    if info is None:
        raise OpenGAMSError(f"no symbol named '{name}'")
    return info


class GamsDatabase:
    """Read-only symbols, by name in any case; records are fetched on first use."""

    def __init__(
        self,
        names: Callable[[], list[str]],
        meta: Callable[[str], Optional[GdxSymbol]],
        load: Callable[[str], GdxSymbol],
        file: str = "",
        complete: Callable[[GdxSymbol], GdxSymbol] = lambda info: info,
    ) -> None:
        self._names, self._meta, self._load, self._file, self._complete = names, meta, load, file, complete

    def get_symbol(self, name: str) -> _Symbol:
        with naming(*[self._file] if self._file else []):
            info = _follow(name, self._meta)
        return _CLASSES[info.kind](self, self._meta(name).name, info)

    __getitem__ = get_symbol

    def _typed(self, name: str, kind: type[_Symbol]) -> _Symbol:
        symbol = self.get_symbol(name)
        if type(symbol) is not kind:
            raise OpenGAMSError(f"symbol '{symbol.name}' is a {type(symbol).__name__}, not a {kind.__name__}")
        return symbol

    def get_set(self, name: str) -> _Symbol:
        return self._typed(name, GamsSet)

    def get_parameter(self, name: str) -> _Symbol:
        return self._typed(name, GamsParameter)

    def get_variable(self, name: str) -> _Symbol:
        return self._typed(name, GamsVariable)

    def get_equation(self, name: str) -> _Symbol:
        return self._typed(name, GamsEquation)

    def __iter__(self) -> Iterator[_Symbol]:
        for name in self._names():
            yield self.get_symbol(name)

    def __len__(self) -> int:
        return len(self._names())

    def __contains__(self, name: str) -> bool:
        return self._meta(name) is not None


class GamsWorkspace:
    def __init__(self, working_directory: str, system_directory: str,
                 find_file: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self._working_directory, self._system_directory = working_directory, system_directory
        self._find_file = find_file

    working_directory = property(lambda self: self._working_directory)
    system_directory = property(lambda self: self._system_directory)

    def add_database(self) -> GamsDatabase:
        # empty, and it stays so: adding symbols through the control API is not offered
        return GamsDatabase(list, lambda name: None, lambda name: GdxSymbol(name, "set"))

    def add_database_from_gdx(self, gdx_file_name: str) -> GamsDatabase:
        from opengams.gdx.binary import GdxFile

        path = os.path.join(self._working_directory, gdx_file_name)
        if not os.path.exists(path) and self._find_file:
            path = self._find_file(gdx_file_name) or path
        gdx = GdxFile(path)
        database = GamsDatabase(lambda: [s.name for s in gdx.symbols.values()], gdx.symbols.find, gdx.load, path)
        weakref.finalize(database, gdx.close)  # symbols refer to their database, so it outlives them
        return database


# --- the ``gams`` object --------------------------------------------------------------------


class ECSymbol:
    """What ``gams.get`` returns: the records in the requested format."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __iter__(self) -> Iterator[Any]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)


class ECGamsDatabase:
    arguments = ""
    epsAsZero = True
    wsWorkingDir: Optional[str] = None  # read when gams.ws is first used

    def __init__(self, session: EmbeddedPython) -> None:
        self._session = session
        self._system_directory = session.system_dir
        self._ws: Optional[GamsWorkspace] = None
        self._db = GamsDatabase(session.names, lambda name: session._stored(name, False), session._loaded, complete=session._complete)

    db = property(lambda self: self._db)
    wdir = property(lambda self: os.path.join(self._session.work_dir, ""))  # as %gams.wdir%

    @property
    def ws(self) -> GamsWorkspace:
        if self._ws is None:
            directory = os.path.join(self._session.work_dir, self.wsWorkingDir or "")
            self._ws = GamsWorkspace(directory, self._system_directory, self._session.find_file)
        return self._ws

    def printLog(self, msg: Any, end: str = "\n") -> None:
        print(msg, end=end)

    def get_env(self, name: str) -> Optional[str]:
        return os.environ.get(name)

    def _labels_by_number(self, *args: Any) -> None:
        raise NotSupportedError("label indexes (getUel, mergeUel, getUelCount) are not supported; use labels")

    getUel = mergeUel = getUelCount = _labels_by_number

    def get(self, symbolName: str, keyType: str = KeyType.STRING, keyFormat: str = KeyFormat.AUTO,
            valueFormat: str = ValueFormat.AUTO, recordFormat: str = RecordFormat.AUTO) -> ECSymbol:
        if _choice(KeyType, keyType) != KeyType.STRING:
            raise NotSupportedError("KeyType.INT (label indexes) is not supported; use labels")
        key_format = _choice(KeyFormat, keyFormat)
        value_format = _choice(ValueFormat, valueFormat)
        record_format = _choice(RecordFormat, recordFormat)
        info = _follow(symbolName, self._session._meta)
        dim, kind = info.dim, info.kind
        if key_format == KeyFormat.AUTO:
            key_format = KeyFormat.SKIP if dim == 0 else KeyFormat.FLAT if dim == 1 else KeyFormat.TUPLE
        if value_format == ValueFormat.AUTO:
            value_format = {"par": ValueFormat.FLAT, "var": ValueFormat.TUPLE, "equ": ValueFormat.TUPLE}.get(
                kind, ValueFormat.SKIP)
        count = 5 if kind in ("var", "equ") else 1
        width = {KeyFormat.TUPLE: 1, KeyFormat.FLAT: dim, KeyFormat.SKIP: 0}[key_format]
        width += {ValueFormat.TUPLE: 1, ValueFormat.FLAT: count, ValueFormat.SKIP: 0}[value_format]
        if record_format == RecordFormat.FLAT and width != 1:
            raise OpenGAMSError(f"cannot apply RecordFormat.FLAT to '{info.name}': a record has {width} items")

        records = self._session._current(info.name).records
        if not records and not dim and kind != "set":  # a scalar always has a value
            records = {(): 0.0 if kind == "par" else _defaults(info)}
        eps = 0.0 if self.epsAsZero else SV_EPS
        rows = []
        for key, value in records.items():
            if kind in ("var", "equ"):
                values: tuple = tuple(_read(v, eps) for v in value)
            else:
                values = (_read(value, eps) if kind == "par" else value,)
            row: list[Any] = []
            if key_format == KeyFormat.TUPLE:
                row.append(key)
            elif key_format == KeyFormat.FLAT:
                row.extend(key)
            if value_format == ValueFormat.TUPLE:
                row.append(values)
            elif value_format == ValueFormat.FLAT:
                row.extend(values)
            rows.append(row[0] if width == 1 and record_format != RecordFormat.TUPLE else tuple(row))
        return ECSymbol(rows)

    def set(self, symbolName: str, data: Any, mergeType: str = MergeType.DEFAULT,
            domCheck: str = DomainCheckType.DEFAULT, mapKeys: Callable[[Any], Any] = lambda x: x,
            dimension: Optional[int] = None) -> None:
        merge = _choice(MergeType, mergeType)
        check = _choice(DomainCheckType, domCheck)
        info = _follow(symbolName, self._session._meta)
        if hasattr(data, "__iter__") and not isinstance(data, (str, bytes, _Symbol)):
            data = list(data)  # the first record is looked at twice
        info = self._session._sized(info, data, dimension)
        if isinstance(data, _Symbol):
            if (data.dimension, data._info.kind) != (info.dim, info.kind):
                raise OpenGAMSError(f"cannot copy '{data.name}' into '{info.name}': type or dimension differs")
            records = dict(data._records())
        else:
            records = _parse_records(info, data, mapKeys)
        self._session._require_known(info, records)
        if (self._session.default_merge if merge == MergeType.DEFAULT else merge) != MergeType.MERGE:
            self._session._written.pop(info.name.lower(), None)
        self._session._keep(
            info.name, replace(info, records=records),
            None if merge == MergeType.DEFAULT else merge,
            None if check == DomainCheckType.DEFAULT else check,
        )


def _first_dimension(kind: str, data: Any) -> int:
    """Index positions by the rules of the User's Guide for gams.set: the first record decides."""
    if isinstance(data, _Symbol):
        return data.dimension
    record = data[0] if isinstance(data, list) and data else None
    if not isinstance(record, tuple) or not record:
        return int(kind == "set")
    if isinstance(record[0], tuple) and (kind == "set" or len(record) > 1):
        return len(record[0])
    if isinstance(record[-1], tuple):  # the text or the values
        return len(record) - 1
    return max(len(record) - {"set": 0, "par": 1}.get(kind, 5), 0)


def _parse_records(info: GdxSymbol, data: Any, map_keys: Callable[[Any], Any]) -> dict[Key, Any]:
    name, dim, kind = info.name, info.dim, info.kind

    def error(message: str) -> OpenGAMSError:
        return OpenGAMSError(f"gams.set('{name}'): {message}")

    if not dim and isinstance(data, numbers.Real):
        data = [data]
    if isinstance(data, (str, bytes)) or not hasattr(data, "__iter__"):
        raise error(f"data must be a list of records, not {type(data).__name__}")
    items = list(data)
    if not dim and len(items) > 1:
        raise error(f"a scalar takes one record, got {len(items)}")

    records: dict[Key, Any] = {}
    spellings: dict[Key, Key] = {}
    for item in items:
        record = item if isinstance(item, tuple) else (item,)
        if dim and record and isinstance(record[0], tuple):
            keys, rest = record[0], record[1:]
        else:
            keys, rest = record[:dim], record[dim:]
        if len(rest) == 1 and isinstance(rest[0], tuple):
            rest = rest[0]
        if len(keys) != dim:
            raise error(f"record {item!r} has {len(keys)} keys, the symbol has dimension {dim}")
        keys = tuple(map(map_keys, keys))
        if not all(isinstance(k, str) for k in keys):
            raise error(f"keys of {item!r} must be labels (str); convert numbers with mapKeys=str"
                        + ". Only an explanatory text can follow them" * (kind == "set"))
        if kind == "set":
            if len(rest) > 1 or (rest and not isinstance(rest[0], str)):
                raise error(f"a set record takes at most an explanatory text, got {item!r}")
            value: Any = str(rest[0]) if rest else ""
        else:
            count = 1 if kind == "par" else 5
            if len(rest) != count or not all(isinstance(v, numbers.Real) for v in rest):
                raise error(f"record {item!r} needs {count} numeric value(s) after its keys")
            value = _write(rest[0]) if kind == "par" else tuple(map(_write, rest))
        keys = tuple(str(k) for k in keys)
        key = spellings.setdefault(tuple(fold_label(k) for k in keys), keys)  # first spelling wins
        if kind != "set" and key in records and _bits(records[key]) != _bits(value):
            raise error(f"two different values for record {key}")
        records[key] = value
    return records


# --- running code ---------------------------------------------------------------------------


def _is_gams(module: str) -> bool:
    return module.partition(".")[0].startswith("gams")


def _refuse_import(name: str) -> None:
    raise NotSupportedError(f"import of '{name}': of the GAMS Python packages, only parts of gams.transfer and "
                            "gams.connect are supported")


class _GamsImportBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> None:
        if _is_gams(fullname):
            _refuse_import(fullname)


def _gams_modules() -> dict[str, types.ModuleType]:
    """Stand-ins for the GAMS packages, by name."""

    class ConnectDatabase(connect.ConnectDatabase):
        def __init__(self, system_directory: str, ecdb: Any = None) -> None:
            if not isinstance(ecdb, ECGamsDatabase):
                raise NotSupportedError("ConnectDatabase needs the gams object: ConnectDatabase(dir, ecdb=gams)")
            session = ecdb._session  # the class itself may come from an earlier section
            super().__init__(session, session.work_dir, session.find_file)

        def exec_task(self, task: Any) -> None:
            self.execute(task)

    def module(name: str, **content: Any) -> types.ModuleType:
        out = types.ModuleType(name)

        def missing(attribute: str) -> None:
            if attribute.startswith("__"):
                raise AttributeError(attribute)
            _refuse_import(f"{name}.{attribute}")

        out.__dict__.update(content, __path__=[], __getattr__=missing)
        return out

    api = ("Container", "Set", "Parameter", "Alias", "SpecialValues")
    shim = module("gams.transfer", **{item: getattr(transfer, item) for item in api})
    connector = module("gams.connect", ConnectDatabase=ConnectDatabase)
    old_connector = module("gams_connect.connectdatabase", ConnectDatabase=ConnectDatabase)
    return {
        "gams": module("gams", transfer=shim, connect=connector),
        "gams.transfer": shim,
        "gams.connect": connector,
        "gams_connect": module("gams_connect", connectdatabase=old_connector),
        "gams_connect.connectdatabase": old_connector,
    }


class _LogWriter(io.TextIOBase):
    """Turns what is written to stdout and stderr into one ``log`` call per line."""

    encoding = "utf-8"

    def __init__(self, log: Callable[[str], None]) -> None:
        self._log, self._pending = log, ""
        self._streams = sys.stdout, sys.stderr

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        *lines, self._pending = (self._pending + text).split("\n")
        for line in lines:
            self._emit(line)
        return len(text)

    def end(self) -> None:
        if self._pending:
            line, self._pending = self._pending, ""
            self._emit(line)

    def _emit(self, line: str) -> None:
        # a log function that prints must not write back into this object
        with redirect_stdout(self._streams[0]), redirect_stderr(self._streams[1]):
            self._log(line)


def _compile(code: str, filename: str) -> CodeType:
    first = next((s for s in code.splitlines() if s.strip() and not s.lstrip().startswith("#")), "")
    if not first[:1].isspace():
        return compile(code, filename, "exec")
    # an "if" block absorbs the indentation without rewriting any line (strings and comments stay)
    try:
        tree = ast.parse("if 1:\n" + code, filename)
    except SyntaxError as e:
        e.lineno = (e.lineno or 1) - 1
        raise
    tree.body[:1] = tree.body[0].body
    return compile(ast.increment_lineno(tree, -1), filename, "exec")


def _failure(error: BaseException, filename: str, tag: str, taken: Collection[str]) -> OpenGAMSError:
    if isinstance(error, SyntaxError) and error.filename == tag:
        line, detail = error.lineno, error.msg
    else:
        lines = [f.lineno for f in traceback.extract_tb(error.__traceback__) if f.filename == tag]
        line = lines[-1] if lines else None
        detail = error.message if isinstance(error, SourceError) else str(error)
    if isinstance(error, NameError) and error.name in taken:
        detail += (f". {error.name!r} was defined at compile time, and only the first run of a program gets these names. "
                   "Parse the source again for every run")
    where = f" at line {line} of the block" if line else ""
    message = f"{filename}: embedded Python code failed{where}: "
    if isinstance(error, NotSupportedError):  # renders its own class name
        failure: OpenGAMSError = NotSupportedError(message + detail)
    else:
        failure = OpenGAMSError(f"{message}{type(error).__name__}: {detail}")
    failure.embedded_line = line
    failure.embedded_type = type(error).__name__
    return failure


class _Written:
    """What a block stored, to be read like a data file."""

    path = "the embedded code"

    def __init__(self, records: Mapping[str, GdxSymbol]) -> None:
        self.symbols = SymbolTable(records.values())
        self.uels = list(dict.fromkeys(label for s in records.values() for key in s.records for label in key))
        self.acronyms: list[str] = []

    def load(self, name: str) -> GdxSymbol:
        return self.symbols[name.lower()]

    def close(self) -> None:
        pass


class PythonGlobals:
    """The global names of a job, which all its embedded Python sections share (User's Guide: "a single Python
    interpreter is used and the code "lives" in Python's global scope").

    Functions hold on to the dictionary itself, so there is one, and never a copy: only the first run of a
    program gets what its compile phase defined.
    """

    _API = (KeyType, KeyFormat, ValueFormat, RecordFormat, MergeType, DomainCheckType, GamsSet,
            GamsParameter, GamsVariable, GamsEquation, GamsDatabase, GamsWorkspace)

    def __init__(self, taken: Iterable[str] = (), sized: Iterable[str] = ()) -> None:
        self.names: dict[str, Any] = {}
        self.section: Optional[EmbeddedPython] = None  # whose ``gams`` object is valid
        self.runs = 0
        self.sized = set(sized)  # symbols that got their dimension from the records of gams.set
        self.taken = frozenset(taken)  # names that another run has
        self._compiled: Optional[tuple[frozenset[str], frozenset[str]]] = None

    def __reduce__(self) -> tuple[Any, ...]:  # of a copied program: modules and functions cannot be copied
        return PythonGlobals, self._left()

    def _left(self) -> tuple[frozenset[str], frozenset[str]]:
        """What a run without the names of the compile phase knows about them."""
        return self._compiled or (self.taken | self.names.keys(), frozenset(self.sized))

    def for_run(self) -> PythonGlobals:
        """The names for one run of the program: as compiling left them, or none of them in later runs."""
        with _LOCK:
            if self._compiled is not None:
                return PythonGlobals(*self._compiled)
            self._compiled = self._left()
            return self

    def enter(self, gams: ECGamsDatabase) -> None:
        """What every new section sets anew."""
        self.names.update({"__name__": "__main__", "__builtins__": builtins, "gams": gams},
                          **{item.__name__: item for item in self._API})


class EmbeddedPython:
    """One embedded Python section, which may be paused and continued: a ``gams`` object and what it stored."""

    def __init__(
        self,
        store: SymbolStore,
        work_dir: str,
        scratch_dir: str,
        system_dir: str = "",
        log: Callable[[str], None] = print,
        find_file: Optional[Callable[[str], Optional[str]]] = None,
        default_merge: Optional[str] = None,
        shared: Optional[PythonGlobals] = None,
        dimension: Callable[[str], Optional[int]] = lambda name: None,
        is_label: Optional[Callable[[str], bool]] = None,
    ) -> None:
        """``dimension`` tells the index positions of a symbol with ``open_dim``, None if they are unknown.

        ``is_label``, at execution time, tells the labels of the program.
        """
        self.store = store
        self.default_merge = default_merge
        self.work_dir = os.path.abspath(work_dir)
        self.scratch_dir = scratch_dir
        self.system_dir = system_dir
        self.log = log
        self.find_file = find_file
        self._written: dict[str, GdxSymbol] = {}
        self._writes: dict[str, list[tuple[GdxSymbol, Optional[str]]]] = {}  # with the domain check of each
        self._merge: dict[str, Optional[str]] = {}
        self._dimension, self._is_label = dimension, is_label
        self._gams = ECGamsDatabase(self)
        self._shared = PythonGlobals() if shared is None else shared
        self._namespace = self._shared.names
        self._shared.enter(self._gams)
        self._shared.section = self

    def _stored(self, name: str, records: bool) -> Optional[GdxSymbol]:
        self._require_open()
        return self._written.get(name.lower()) or self.store.symbol(name, records)

    def _complete(self, symbol: GdxSymbol) -> GdxSymbol:
        """With the dimension that the program tells for a symbol declared without domain."""
        if symbol.open_dim and (dim := self._dimension(symbol.name)) is not None:
            return replace(symbol, dim=dim, domain=["*"] * dim, open_dim=False)
        return symbol

    def _require_open(self) -> None:
        if self._shared.section is not self:
            raise OpenGAMSError("this gams object belongs to an embedded Python section that has ended. "
                                "Every section sets the name 'gams' anew: use that instead of a copy")

    def _sized(self, info: GdxSymbol, data: Any, dimension: Optional[int]) -> GdxSymbol:
        """A symbol about to receive ``data``; if its dimension is unknown, that of ``data``."""
        if dimension is not None and (isinstance(dimension, bool) or not isinstance(dimension, int) or not (
                info.kind == "set") <= dimension <= MAX_DIM):
            raise OpenGAMSError(f"gams.set('{info.name}'): invalid dimension: {dimension!r}")
        if dimension is not None:
            self._shared.sized.add(info.name.lower())
        if not info.open_dim:
            if dimension not in (None, info.dim):
                raise OpenGAMSError(f"gams.set('{info.name}'): the symbol has dimension {info.dim}, not {dimension}")
            return info
        dim = _first_dimension(info.kind, data) if dimension is None else dimension
        if dim > MAX_DIM:
            raise OpenGAMSError(f"gams.set('{info.name}'): {dim} keys, but a symbol has at most {MAX_DIM}")
        return replace(info, dim=dim, domain=["*"] * dim, open_dim=False)

    def _require_known(self, info: GdxSymbol, records: Iterable[Key]) -> None:
        """At execution time, a symbol that got its dimension from its records or uses, or from ``dimension=``, takes no new labels."""
        key = info.name.lower()
        plain = self.store.symbol(info.name, records=False)
        if plain is not None and plain.open_dim and plain.dim != info.dim:
            self._shared.sized.add(key)
        if self._is_label is None or key not in self._shared.sized:
            return
        for label in dict.fromkeys(label for record in records for label in record):
            if not self._is_label(label):
                raise OpenGAMSError(
                    f"gams.set('{info.name}'): the program has no label {label!r}, and embedded code cannot add one at "
                    f"execution time. {info.name!r} takes {info.dim} label(s) per record"
                    + (f"; for one label and its text, declare {info.name}(*)" if info.kind == "set" and info.dim > 1 else ""))

    def _meta(self, name: str) -> Optional[GdxSymbol]:
        symbol = self._stored(name, False)
        return symbol and self._complete(symbol)

    def _current(self, name: str) -> GdxSymbol:
        return self._complete(self._loaded(name))

    def _loaded(self, name: str) -> GdxSymbol:
        symbol = self._stored(name, True)
        if symbol is None:
            raise OpenGAMSError(f"no symbol named '{name}'")
        return symbol

    def declared(self, name: str) -> bool:
        return self._stored(name, False) is not None

    def names(self) -> list[str]:
        self._require_open()
        return self.store.names()

    def run_python(self, code: str, names: dict[str, Any]) -> None:
        """The code of a PythonCode agent, in a namespace of its own but with this ``gams``."""
        exec(_compile(code, "<PythonCode>"), {**self._namespace, **names})

    def read(self, name: str) -> Optional[GdxSymbol]:
        """A symbol with its records, an alias as its set; None if there is no such symbol."""
        if not self.declared(name):
            return None
        return self._current(_follow(name, self._meta).name)

    def accept(self, name: str, symbol: GdxSymbol) -> None:
        """Raise if a symbol cannot take the records of another."""
        info = _follow(name, self._meta)
        if (symbol.kind, symbol.dim) != (info.kind, info.dim) and (info.domain or info.kind != symbol.kind):
            raise OpenGAMSError(f"cannot write '{symbol.name}' into '{info.name}': type or dimension differs")

    def write(self, name: str, symbol: GdxSymbol, merge: Optional[str], check: Optional[str]) -> None:
        """Keep records for a symbol until the block ends, with those written before unless ``merge`` is "replace".

        The options are None unless asked for. Each write keeps its own domain check, and a later one
        does not take back that the old data were replaced.
        """
        self.accept(name, symbol)
        self._keep(name, symbol, merge, check)

    def _keep(self, name: str, symbol: GdxSymbol, merge: Optional[str], check: Optional[str]) -> None:
        name = _follow(name, self._meta).name
        key = name.lower()
        merge = merge or self.default_merge
        kept = key in self._written and merge != "replace"
        before = self._written[key].records if kept else {}
        self._written[key] = replace(symbol, name=name, records={**before, **symbol.records})
        self._writes[key] = [*(self._writes[key] if kept else ()), (symbol, check)]
        if self._merge.get(key) != "replace":
            self._merge[key] = merge

    def run(self, code: str, env: Mapping[str, Optional[str]], filename: str = "<embedded code>",
            args: str = "") -> dict[str, Optional[str]]:
        """Run one block and return the environment changes it made (None: variable deleted).

        ``env`` overlays the process environment (None removes a variable) for the run only; the
        environment and working directory of this process are restored afterwards. A failure
        raises OpenGAMSError (NotSupportedError for unsupported features) whose ``embedded_line``
        is the 1-based line inside ``code`` (or None) and ``embedded_type`` the exception name.
        KeyboardInterrupt passes through. What ``gams.set`` stored is read with ``output``.
        """
        with _LOCK:
            self._written, self._writes, self._merge = {}, {}, {}
            self._gams.arguments = args
            shared = self._shared
            if shared.section is not self:  # another one ran during a pause
                shared.section = self
                shared.enter(self._gams)
            shared.runs += 1
            tag = f"{filename}#{shared.runs}"  # tells frames of this block from earlier blocks
            environ, saved, cwd = os.environ, dict(os.environ), os.getcwd()
            output = _LogWriter(self.log)
            blocker = _GamsImportBlocker()
            hidden = {m: sys.modules.pop(m) for m in list(sys.modules) if _is_gams(m)}
            sys.meta_path.insert(0, blocker)
            sys.modules.update(_gams_modules())
            try:
                for name, value in env.items():
                    if value is None:
                        environ.pop(name, None)
                    else:
                        environ[name] = value
                before = dict(environ)
                os.chdir(self.work_dir)
                # shortcut: subprocesses write to the real stdout; capture file descriptors if that matters
                with redirect_stdout(output), redirect_stderr(output):
                    exec(_compile(code, tag), self._namespace)
                after = dict(os.environ)
                return {k: after.get(k) for k in dict.fromkeys([*before, *after]) if before.get(k) != after.get(k)}
            except KeyboardInterrupt:
                raise
            except BaseException as e:
                raise _failure(e, filename, tag, shared.taken) from e
            finally:
                os.environ = environ
                for name in [n for n in environ if n not in saved]:
                    del environ[name]
                for name, value in saved.items():
                    if environ.get(name) != value:
                        environ[name] = value
                os.chdir(cwd)
                if blocker in sys.meta_path:
                    sys.meta_path.remove(blocker)
                for module in [m for m in sys.modules if _is_gams(m)]:
                    del sys.modules[module]
                sys.modules.update(hidden)
                output.end()

    def output(self, name: str) -> GdxSymbol:
        """What ``gams.set`` stored in the last run; for a symbol listed after the code."""
        key = _follow(name, self._meta).name.lower()
        if key not in self._written:
            raise OpenGAMSError(f"'{name}' is listed after the embedded code, but gams.set never stored it")
        return self._written[key]

    def outputs(self, listed: list[LoadItem], implicit: bool) -> list[tuple[str, GdxSymbol, Optional[str], Optional[str]]]:
        """(target, symbol, merge, domain check) for what the last run stored: the symbols ``listed`` after the
        code and, unless ``implicit`` loading is off, all others that it set (User's Guide, "$onECImplicitLoad")."""
        projections = [item for item in listed if item.op != "=" or item.suffix]  # "$offEmbeddedCode i<p.dim1"
        names = [item.target for item in listed if item not in projections]
        known = {_follow(item.target, self._meta).name.lower() for item in listed}
        sources = {_follow(item.source, self._meta).name.lower() for item in projections if self.declared(item.source)}
        written = _Written(self._written)
        for key, symbol in self._written.items():
            if key not in known | sources and not implicit:
                raise OpenGAMSError(
                    f"gams.set stored {symbol.name!r}, which is not listed after the embedded code. Add it to the list, or "
                    "allow implicit loading (ECImplicitLoad)")
            if key not in known and implicit:
                names.append(symbol.name)
        return [
            *((item.target, select(written, item, info.kind, info.dim), None, None)
              for item in projections for info in [_follow(item.target, self._meta)]),
            *((name, *write) for name in names for write in self.writes(name))]

    def writes(self, name: str) -> list[tuple[GdxSymbol, Optional[str], Optional[str]]]:
        """What ``output`` is made of, to be stored in this order: (symbol, merge, domain check)."""
        key = self.output(name).name.lower()
        return [(symbol, "merge" if at else self._merge[key], check) for at, (symbol, check) in enumerate(self._writes[key])]
