"""``gams.transfer`` for embedded Python: containers of sets, parameters and aliases, read from and written to GDX.

Written from the public API documentation. pandas is optional: ``records`` accepts DataFrames, and is
returned as one if pandas is installed, else as a list of tuples. Everything else raises NotSupportedError.
"""

from __future__ import annotations

import importlib.util
import numbers
import os
from typing import Any, Iterator, Optional, Union

from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, Key, SymbolTable, is_eps


class SpecialValues:
    EPS, NA, UNDEF = EPS, NA, UNDF
    POSINF, NEGINF = float("inf"), float("-inf")


def _rows(records: Any, dim: int, is_set: bool) -> list[tuple]:
    """Any accepted form of records as tuples of labels, each perhaps followed by the value or text."""
    if hasattr(records, "itertuples"):  # DataFrame
        return [tuple(row) for row in records.itertuples(index=False, name=None)]
    if isinstance(records, dict):
        if records and all(hasattr(column, "__len__") and not isinstance(column, str) for column in records.values()):
            if len({len(column) for column in records.values()}) > 1:
                raise OpenGAMSError("the columns of records differ in length")
            return list(zip(*records.values()))
        return [(*(key if isinstance(key, tuple) else (key,)), value) for key, value in records.items()]
    if isinstance(records, (str, numbers.Real)):
        records = [records]
    if hasattr(records, "index") and hasattr(records, "items") and not isinstance(records, (list, tuple)):
        raise NotSupportedError("records given as a pandas Series are not supported; use a DataFrame or a list")
    if not hasattr(records, "__iter__"):
        raise OpenGAMSError(f"records cannot be a {type(records).__name__}")
    return [tuple(row) if isinstance(row, (list, tuple)) else (row,) for row in records]


def _parse(name: str, records: Any, dim: int, is_set: bool) -> dict[Key, Any]:
    out: dict[Key, Any] = {}
    seen: set[Key] = set()
    for row in _rows(records, dim, is_set):
        if len(row) != dim + 1 and not (is_set and len(row) == dim):
            raise OpenGAMSError(f"{name}: record {row!r} does not fit dimension {dim}")
        key = tuple([label if isinstance(label, str) else str(label) for label in row[:dim]])
        if any(label != label or label is None for label in row[:dim]):
            raise OpenGAMSError(f"{name}: record {row!r} has a missing label")
        value: Any = row[dim] if len(row) > dim else ""
        if is_set:
            value = "" if value is None or value != value else str(value)
        elif isinstance(value, numbers.Real) and not isinstance(value, bool):
            value = float(value)
        else:
            raise OpenGAMSError(f"{name}: the value of record {row!r} is not a number")
        folded = tuple([label.rstrip().lower() for label in key])
        if folded in seen:
            raise OpenGAMSError(f"{name}: duplicate record {key!r}")
        seen.add(folded)
        out[key] = value
    return out


class _Symbol:
    kind = ""

    def __init__(self, container: Container, name: str, domain: Any, records: Any, description: str) -> None:
        if not isinstance(container, Container):
            raise OpenGAMSError(f"{type(self).__name__}: the first argument must be a Container")
        if isinstance(domain, (str, _Symbol, Alias)):
            domain = [domain]
        self.container, self.name, self.description = container, name, description
        self.domain: list[Union[str, _Symbol]] = list(domain)
        for item in self.domain:
            if not isinstance(item, (str, Set, Alias)):
                raise OpenGAMSError(f"{name}: a domain is a set, an alias or a name, not {item!r}")
            if isinstance(item, (Set, Alias)):
                if container._resolve(item, name).dimension != 1:
                    raise OpenGAMSError(f"{name}: domain set {item.name} is not one-dimensional")
        self._records: dict[Key, Any] = {}
        if records is not None:
            self.setRecords(records)
        container._add(self)

    @property
    def dimension(self) -> int:
        return len(self.domain)

    @property
    def domain_names(self) -> list[str]:
        return [item if isinstance(item, str) else item.name for item in self.domain]

    @property
    def number_records(self) -> int:
        return len(self._records)

    @property
    def records(self) -> Any:
        """A DataFrame with the documented columns, or a list of tuples without pandas; None if empty."""
        rows = [(*key, value) for key, value in self._records.items()]
        if not rows or importlib.util.find_spec("pandas") is None:
            return rows or None
        import pandas

        names = ["uni" if name == "*" else name for name in self.domain_names]
        if len(set(names)) < len(names) or "uni" in names and len(names) > 1:
            names = [f"{name}_{i}" for i, name in enumerate(names)]
        return pandas.DataFrame(rows, columns=[*names, "element_text" if self.kind == "set" else "value"])

    @records.setter
    def records(self, records: Any) -> None:
        self.setRecords(records)

    def setRecords(self, records: Any) -> None:  # noqa: N802 (name of the API)
        self._records = {} if records is None else _parse(self.name, records, self.dimension, self.kind == "set")

    def _check_domain(self) -> None:
        for at, item in enumerate(self.domain):
            if isinstance(item, str):
                continue
            source = self.container._resolve(item, self.name)
            if source.dimension != 1:
                raise OpenGAMSError(f"{self.name}: domain set {item.name} is not one-dimensional")
            members = {key[0].rstrip().lower() for key in source._records}
            for key in self._records:
                if key[at].rstrip().lower() not in members:
                    raise OpenGAMSError(f"{self.name}: {key[at]!r} in record {key!r} is not in the domain set {item.name}")

    def _export(self, eps_to_zero: bool) -> GdxSymbol:
        self._check_domain()
        records = self._records
        if eps_to_zero and self.kind == "par":
            records = {key: 0.0 if is_eps(value) else value for key, value in records.items()}
        return GdxSymbol(self.name, self.kind, self.dimension, self.description, self.domain_names, records=records)


class Set(_Symbol):
    kind = "set"

    def __init__(self, container: Container, name: str, domain: Any = ("*",), is_singleton: bool = False,
                 records: Any = None, domain_forwarding: bool = False, description: str = "",
                 uels_on_axes: bool = False) -> None:
        _refuse(domain_forwarding=domain_forwarding, uels_on_axes=uels_on_axes)
        self.is_singleton = is_singleton
        super().__init__(container, name, domain, records, description)

    def _export(self, eps_to_zero: bool) -> GdxSymbol:
        out = super()._export(eps_to_zero)
        if self.is_singleton:
            if len(self._records) > 1:
                raise OpenGAMSError(f"{self.name}: a singleton set has at most one element")
            out.subtype = "singleton"
        return out


class Parameter(_Symbol):
    kind = "par"

    def __init__(self, container: Container, name: str, domain: Any = (), records: Any = None,
                 domain_forwarding: bool = False, description: str = "", uels_on_axes: bool = False) -> None:
        _refuse(domain_forwarding=domain_forwarding, uels_on_axes=uels_on_axes)
        super().__init__(container, name, domain, records, description)


class Alias:
    kind, dimension = "alias", 1

    def __init__(self, container: Container, name: str, alias_with: Union[Set, Alias]) -> None:
        alias_with = container._resolve(alias_with, name)
        self.container, self.name, self.alias_with = container, name, alias_with
        self.dimension = alias_with.dimension
        container._add(self)

    records = property(lambda self: self.alias_with.records)

    def _export(self, eps_to_zero: bool) -> GdxSymbol:
        return GdxSymbol(self.name, "alias", 1, alias_of=self.container._resolve(self, self.name).name)


def _refuse(**options: Any) -> None:
    for name, value in options.items():
        if value:
            raise NotSupportedError(f"gams.transfer: {name} is not supported")


class Container:
    def __init__(self, load_from: Any = None, system_directory: Any = None) -> None:
        self.data: dict[str, Union[Set, Parameter, Alias]] = {}
        if load_from is not None:
            self.read(load_from)

    def _add(self, symbol: Any) -> None:
        if self._find(symbol.name) is not None:
            raise OpenGAMSError(f"symbol {symbol.name!r} already exists in the container")
        self.data[symbol.name] = symbol

    def _resolve(self, item: Any, user: str) -> Set:
        """The set behind a set or alias. Files refer to them by name, so each must be of this container."""
        passed: set[int] = set()
        while True:
            if not isinstance(item, (Set, Alias)):
                raise OpenGAMSError(f"{user}: {item!r} is not a Set or an Alias")
            if item.container is not self or self._find(item.name) is not item:
                raise OpenGAMSError(f"{user}: {item.name} is not a set or alias of the same container")
            if isinstance(item, Set):
                return item
            if id(item) in passed:
                raise OpenGAMSError(f"{user}: the alias {item.name} refers to itself")
            passed.add(id(item))
            item = item.alias_with

    def _find(self, name: str) -> Any:
        return next((s for key, s in self.data.items() if key.lower() == name.lower()), None)

    def __getitem__(self, name: str) -> Any:
        found = self._find(name)
        if found is None:
            raise KeyError(name)
        return found

    def __contains__(self, name: str) -> bool:
        return self._find(name) is not None

    def __iter__(self) -> Iterator[Any]:
        return iter(self.data.values())

    def __len__(self) -> int:
        return len(self.data)

    def listSymbols(self) -> list[str]:  # noqa: N802
        return list(self.data)

    def addSet(self, name: str, *args: Any, **options: Any) -> Set:  # noqa: N802
        return Set(self, name, *args, **options)

    def addParameter(self, name: str, *args: Any, **options: Any) -> Parameter:  # noqa: N802
        return Parameter(self, name, *args, **options)

    def addAlias(self, name: str, alias_with: Union[Set, Alias]) -> Alias:  # noqa: N802
        return Alias(self, name, alias_with)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotSupportedError(f"gams.transfer: Container.{name} is not supported")

    def read(self, load_from: Any, symbols: Any = "all", records: bool = True) -> None:
        if not isinstance(load_from, (str, os.PathLike)):
            raise NotSupportedError("gams.transfer: a container can only be read from a GDX file")
        with GdxFile(load_from) as file:
            wanted = list(file.symbols) if symbols == "all" else [symbols] if isinstance(symbols, str) else list(symbols)
            staged = []
            for name in wanted:
                info = file.symbols.find(name)
                if info is None:
                    raise OpenGAMSError(f"symbol {name!r} is not in {os.fspath(load_from)}")
                if info.kind not in ("set", "par") and not (info.kind == "alias" and info.alias_of != "*"):
                    raise NotSupportedError(f"gams.transfer: {info.name} is a {info.kind}; only sets and parameters "
                                            "are supported (name those you need with symbols=)")
                staged.append(file.load(info.name) if records and info.kind != "alias" else info)
        known = dict(self.data)
        try:
            for symbol in staged:
                if symbol.kind == "alias":
                    Alias(self, symbol.name, self[symbol.alias_of])
                    continue
                domain = [self[d] if d in self and self[d].kind != "par" and self[d].dimension == 1 else d
                          for d in symbol.domain]
                target: Any = (Set(self, symbol.name, domain, symbol.subtype == "singleton", description=symbol.text)
                               if symbol.kind == "set" else
                               Parameter(self, symbol.name, domain, description=symbol.text))
                target._records = dict(symbol.records)
        except KeyError as exc:
            self.data = known
            raise OpenGAMSError(f"the set {exc} of an alias was not read") from exc
        except Exception:
            self.data = known
            raise

    def write(self, write_to: Any, symbols: Optional[Any] = None, compress: bool = False,
              eps_to_zero: bool = True) -> None:
        if not isinstance(write_to, (str, os.PathLike)):
            raise NotSupportedError("gams.transfer: a container can only be written to a GDX file")
        names = [symbols] if isinstance(symbols, str) else self.data if symbols is None else symbols
        chosen = {self[name].name.lower() for name in names}
        table = SymbolTable(s._export(eps_to_zero) for s in self.data.values() if s.name.lower() in chosen)
        write_gdx(write_to, list(table.values()), compress=compress)
