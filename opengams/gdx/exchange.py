"""Choosing records from GDX and OGDX files: what $load and execute_load share."""

from __future__ import annotations

import os
from dataclasses import replace
from itertools import chain
from operator import itemgetter
from typing import Any, Callable, Collection, Iterable, Mapping, NamedTuple, Optional, Protocol, Sequence

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile, is_gdx
from opengams.gdx.model import GdxSymbol, Key, SymbolTable, first_key, fold_label, is_eps

_SUFFIXES = {"l": 0, "m": 1, "lo": 2, "up": 3, "scale": 4, "prior": 4}
KIND_NAMES = {"set": "set", "par": "parameter", "var": "variable", "equ": "equation"}

# For each domain position its size and its elements in lower case; None accepts everything.
Members = Sequence[Optional[tuple[int, Optional[Collection[Key]]]]]


class LoadItem(NamedTuple):
    """One entry of ``$load a, b=c, d<e.dim2, p(i<,j<)``: target, operator, source, suffix and implicit domains."""

    target: str
    source: str
    op: str = "="
    suffix: str = ""
    implicit: tuple[Optional[str], ...] = ()
    domain: tuple[str, ...] = ()


class DataFile(Protocol):
    path: str
    symbols: SymbolTable
    uels: list[str]
    acronyms: Sequence[str]  # of the reading program, in the order of declaration

    def load(self, name: str) -> GdxSymbol: ...

    def close(self) -> None: ...


def open_data(path: str) -> DataFile:
    """Open a binary GDX or an OGDX JSON file, whichever the content says."""
    if is_gdx(path):
        return GdxFile(path)
    try:
        with open(path, "rb") as handle:
            start = handle.read(64)
    except OSError as exc:
        raise OpenGAMSError(f"Cannot read {path}: {exc.strerror}") from exc
    if start.removeprefix(b"\xef\xbb\xbf").lstrip()[:1] == b"{":
        from opengams.gdx.context import OgdxFile

        return OgdxFile(path)
    raise OpenGAMSError(f"{path} is neither a GDX nor an OGDX JSON file")


def default_extension(path: str) -> str:
    """GAMS adds .gdx to a file name without extension."""
    return path if os.path.splitext(path)[1] else path + ".gdx"


def wants_compression(env: Mapping[str, Optional[str]]) -> bool:
    """The environment variable GDXCOMPRESS=1 asks for compressed files; ``env`` overrides the process."""
    return (env["GDXCOMPRESS"] if "GDXCOMPRESS" in env else os.environ.get("GDXCOMPRESS")) == "1"


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def domain_entries(item: LoadItem, domain: Sequence[str], implicit: Collection[int]) -> list[tuple[str, bool]]:
    """The domain that ``item`` is loaded over, and which sets its records fill: ``i`` of ``p(i<,j)``.

    ``domain`` and the positions ``implicit`` are those of the declaration, which the item may replace.
    """
    if item.implicit:
        return [(name or entry, name is not None)
                for entry, name in zip(item.domain or ("*",) * len(item.implicit), item.implicit)]
    return [(entry, n in implicit) for n, entry in enumerate(domain)]


def fill(name: str, symbol: GdxSymbol, records: Iterable[Key], entries: list[tuple[str, bool]],
         size: Callable[[str], int]) -> GdxSymbol:
    """The labels that ``records`` of ``symbol`` have in the positions of the set ``name``."""
    at, places = 0, []
    for entry, fills in entries:
        if fills and entry.lower() == name:
            places.append(at)
        at += 1 if fills or entry == "*" else size(entry)
    if at != symbol.dim:
        raise OpenGAMSError(f"{symbol.name}: expected {symbol.dim} domain position(s), got {at}")
    return GdxSymbol(name, "set", 1, domain=["*"], records=dict.fromkeys(((key[n],) for n in places for key in records), ""))


def domains_first(
    items: Sequence[LoadItem], root: Callable[[str], str], domain: Callable[[str], Sequence[str]],
    entries: Callable[[LoadItem], list[tuple[str, bool]]],
) -> list[tuple[LoadItem, str]]:
    """The steps of one load, each set ahead of the symbols declared over it.

    Records are checked against the sets as the load leaves them, however the items are listed. A step
    stores an item, or fills the set that it names from the item: a set takes the labels of all items
    that fill it before anything is checked against it.
    """
    waiting: dict[str, list[LoadItem]] = {}
    fillers: dict[str, dict[LoadItem, list[str]]] = {}  # with the other sets of their domains
    parents: dict[str, list[str]] = {}
    for item in items:
        target, over = root(item.target), entries(item)
        waiting.setdefault(target, []).append(item)
        filled = dict.fromkeys(root(name) for name, fills in over if fills)
        parents.setdefault(target, []).extend(filled)  # which the declared domain may not have
        for name in filled:
            fillers.setdefault(name, {})[item] = [
                d for d in (*domain(target), *(entry for entry, _ in over)) if root(d) not in filled]
    steps: list[tuple[LoadItem, str]] = []
    done: dict[str, bool] = {}
    todo = [(name, "", False) for name in reversed(waiting)]
    while todo:
        name, child, domain_done = todo.pop()
        if domain_done:
            steps.extend((item, "") for item in waiting.get(name, ()))
            steps.extend((item, name) for item in fillers.get(name, ()))
            done[name] = True
        elif name not in done:
            done[name] = False
            todo.append((name, "", True))
            for names in (*fillers.get(name, {}).values(), parents.get(name, ()), domain(name)):
                todo.extend((root(parent), name, False) for parent in reversed(names))
        elif fillers and not done[name] and (child in waiting or child in fillers):
            raise OpenGAMSError(f"the labels of the sets {name!r} and {child!r} would depend on each other: load them one by one")
    return steps


def select(file: DataFile, item: LoadItem, kind: str, dim: Optional[int]) -> GdxSymbol:
    """The records ``item`` asks for, as a symbol of the target's kind; ``dim`` None accepts any."""
    if item.source == "*":
        return checked(item, GdxSymbol(item.target, "set", 1, domain=["*"], records=dict.fromkeys(
            ((label,) for label in file.uels), "")), kind, dim)
    source = file.symbols.find(item.source)
    if source is None:
        raise OpenGAMSError(f"Symbol {item.source!r} is not in the file")
    root = file.symbols.follow(item.source)
    if root is None or root.kind == "alias":  # an alias of the universe
        return select(file, item._replace(source="*"), kind, dim)
    if item.suffix.startswith("dim") or item.op in ("<", "<="):
        if kind != "set":
            raise OpenGAMSError(f"{item.target} {item.op} {item.source}: only a set can take the labels of a symbol")
        return checked(item, _project(file, item, root), kind, dim)
    if item.suffix:
        if item.suffix not in _SUFFIXES or root.kind not in ("var", "equ"):
            raise OpenGAMSError(f"{item.source}.{item.suffix} is not a field of a variable or equation")
        if item.suffix == "prior" and root.subtype not in ("binary", "integer"):
            raise OpenGAMSError(f"{item.source}.prior: only binary and integer variables have a branching priority")
        if kind != "par":
            raise OpenGAMSError(f"{item.source}.{item.suffix} can only be loaded into a parameter, not {item.target}")
        at = _SUFFIXES[item.suffix]
        records = {key: value[at] for key, value in file.load(root.name).records.items() if stored(value[at])}
        return checked(item, GdxSymbol(item.target, "par", root.dim, root.text, root.domain, records=records), kind, dim)
    symbol = file.load(root.name)
    if kind == "set" and symbol.kind == "par" and symbol.dim:  # the tuples that have a value
        records = dict.fromkeys((key for key, value in symbol.records.items() if stored(value)), "")
        symbol = GdxSymbol(item.target, "set", symbol.dim, symbol.text, symbol.domain, records=records)
    return checked(item, symbol, kind, dim)


def stored(value: float) -> bool:
    return value != 0.0 or is_eps(value)


def checked(item: LoadItem, symbol: GdxSymbol, kind: str, dim: Optional[int]) -> GdxSymbol:
    """``symbol`` if it fits the kind and dimension of the target of ``item``."""
    if symbol.kind != kind:
        raise OpenGAMSError(
            f"{item.target!r} is a {KIND_NAMES.get(kind, kind)}, "
            f"but the loaded {item.source!r} is a {KIND_NAMES[symbol.kind]}"
        )
    if dim is not None and symbol.dim != dim:
        raise OpenGAMSError(f"{item.target!r} has {dim} dimension(s), but the loaded {item.source!r} has {symbol.dim}")
    if kind == "par" and not symbol.dim and not symbol.records:  # no record means 0, which $onMulti must not skip
        return replace(symbol, records={(): 0.0})
    return symbol


def _project(file: DataFile, item: LoadItem, source: GdxSymbol) -> GdxSymbol:
    """Distinct labels of one position of ``source``, in the order of the file's unique elements."""
    if item.suffix:
        position = int(item.suffix[3:] or 0) - 1 if item.suffix[3:].isdigit() else -1
        if not item.suffix.startswith("dim") or not 0 <= position < source.dim:
            raise OpenGAMSError(f"{item.source}.{item.suffix}: {item.source!r} has {source.dim} dimension(s)")
    else:
        wanted = [i for i, name in enumerate(source.domain) if name.lower() == item.target.lower()]
        if not wanted and source.dim == 1:
            wanted = [0]
        if not wanted:
            raise OpenGAMSError(
                f"{item.target} {item.op} {item.source}: no domain of {item.source!r} is named {item.target!r}; "
                f"give the position, such as {item.source}.dim1"
            )
        position = wanted[0] if item.op == "<=" else wanted[-1]
    records = file.load(source.name).records
    if source.kind == "set" and source.dim == 1:
        found: dict[Key, Any] = dict(records)
    else:
        found = {(label,): "" for label in {key[position] for key in records}}
    order = {label: i for i, label in enumerate(file.uels)}
    return GdxSymbol(item.target, "set", 1, domain=["*"],
                     records={key: found[key] for key in sorted(found, key=lambda k: order.get(k[0], len(order)))})


def one_element(
    name: str, records: dict[Key, Any], old: Iterable[Key], strict: bool, switch: str, labels: Iterable[str],
) -> tuple[dict[Key, Any], bool]:
    """The records that a singleton set takes, which holds ``old`` already, and whether they replace that.

    More than one element fail, or the first in the order of ``labels`` stays, which new labels follow.
    """
    known = {tuple(map(fold_label, key)) for key in old}
    new = {tuple(map(fold_label, key)): key for key in records}
    if len(known | new.keys()) < 2:
        return records, False
    if strict:
        raise OpenGAMSError(f"singleton set {name!r} cannot take more than one element (see {switch})")
    first = first_key((*known, *new), dict.fromkeys(chain(labels, chain.from_iterable(new))))
    return ({}, False) if first in known else ({new[first]: records[new[first]]}, True)


def in_domain(symbol: GdxSymbol, target: str, members: Members, strict: bool) -> tuple[dict[Key, Any], int]:
    """Records whose labels are in the target's domain, and how many are not; ``strict`` refuses those."""
    if not any(members):
        return symbol.records, 0
    checks: list[tuple[int, int, Collection[Key]]] = []
    at = 0
    for member in members:
        size = member[0] if member else 1
        if member and member[1] is not None:
            checks.append((at, at + size, member[1]))
        at += size
    if all(end - start == 1 for start, end, _ in checks) and all(
        (fold_label(label),) in elements  # labels repeat, so testing the different ones is much faster
        for start, _, elements in checks for label in set(map(itemgetter(start), symbol.records))
    ):
        return symbol.records, 0
    kept: dict[Key, Any] = {}
    for key, value in symbol.records.items():
        low = tuple([fold_label(label) for label in key])
        for start, end, elements in checks:
            if low[start:end] not in elements:
                if strict:
                    raise OpenGAMSError(
                        f"Domain violation loading {target!r}: {'.'.join(key)!r} "
                        f"(element {'.'.join(key[start:end])!r} in position {start + 1} is not in the domain)"
                    )
                break
        else:
            kept[key] = value
    return kept, len(symbol.records) - len(kept)
