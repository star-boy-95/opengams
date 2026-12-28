"""Symbols and records as exchanged between GDX files, Excel, embedded Python and the runtime."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from itertools import islice, repeat
from operator import is_, itemgetter, le
from typing import Any, Callable, Collection, Iterable, Mapping, Optional, Sequence

from opengams.errors import OpenGAMSError

Key = tuple[str, ...]

# Special values are floats, so records stay plain numbers. EPS is negative zero: it counts as 0
# in arithmetic and survives storage, but only is_eps() tells it from 0. NA and UNDF are NaNs that
# differ in their payload.
EPS = -0.0
UNDF = math.nan
NA: float = struct.unpack("<d", struct.pack("<Q", 0x7FF8_0000_0000_07A2))[0]
_NA_BITS = struct.pack("<d", NA)

ACRONYM = 1e301  # acronyms are stored as in GDX files, as numbers no computation reaches: ACRONYM * n for the n-th one

MAX_DIM = 20
FIELDS = ("level", "marginal", "lower", "upper", "scale")  # order of variable and equation records

# GDX subtypes: the variable type, or the equation type (GMS_EQUTYPE_*).
VAR_TYPES = ("unknown", "binary", "integer", "positive", "negative", "free", "sos1", "sos2", "semicont", "semiint")
_INF = math.inf
VAR_DEFAULTS: dict[str, tuple[float, ...]] = {
    "unknown": (0.0, 0.0, 0.0, 0.0, 1.0),
    "binary": (0.0, 0.0, 0.0, 1.0, 1.0),
    "integer": (0.0, 0.0, 0.0, _INF, 1.0),
    "positive": (0.0, 0.0, 0.0, _INF, 1.0),
    "negative": (0.0, 0.0, -_INF, 0.0, 1.0),
    "free": (0.0, 0.0, -_INF, _INF, 1.0),
    "sos1": (0.0, 0.0, 0.0, _INF, 1.0),
    "sos2": (0.0, 0.0, 0.0, _INF, 1.0),
    "semicont": (0.0, 0.0, 1.0, _INF, 1.0),
    "semiint": (0.0, 0.0, 1.0, _INF, 1.0),
}
EQU_TYPES = {53: "e", 54: "g", 55: "l", 56: "n", 57: "x", 58: "c", 59: "b"}


_ASCII_LOWER = {ord(letter): letter.lower() for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}


def fold_label(label: str) -> str:
    """The form in which labels are compared. As in GAMS, A is a, but the labels Ä and ä are different ones."""
    return label.lower() if label.isascii() else label.translate(_ASCII_LOWER)


def is_eps(value: float) -> bool:
    return value == 0.0 and math.copysign(1.0, value) < 0.0


def is_na(value: float) -> bool:
    return value != value and struct.pack("<d", value) == _NA_BITS


def equation_bounds(letter: str) -> tuple[float, float]:
    """The bounds of an equation of this type unless a record says otherwise."""
    return -math.inf if letter in ("l", "n") else 0.0, math.inf if letter in ("g", "n") else 0.0


def first_key(keys: Iterable[Key], labels: Iterable[str]) -> Key:
    """The element that a singleton set takes: the first in the order in which the program met its ``labels``."""
    rank = {label: n for n, label in enumerate(labels)}
    return min(keys, key=lambda key: [rank.get(fold_label(label), len(rank)) for label in key])


def ranking(labels: Iterable[str]) -> dict[str, int]:
    """The places of the program's labels."""
    return {label: n for n, label in enumerate(labels)}


def in_order(keys: Collection[Key], ranks: Mapping[str, int]) -> list[Key]:
    """Keys of one symbol by the entry order of the labels, see ``ranking``, the first index varying slowest."""
    keys, unknown = list(keys), len(ranks)
    places = [0] * len(keys)  # one number for each key
    for n in range(len(keys[0]) if keys else 0):
        column = map(ranks.get, map(itemgetter(n), keys), repeat(unknown))
        places = [place * (unknown + 1) + rank for place, rank in zip(places, column)]
    if all(map(le, places, islice(places, 1, None))):
        return keys
    return [keys[n] for n in sorted(range(len(keys)), key=places.__getitem__)]


def arranged(records: dict[Key, Any], ranks: Mapping[str, int]) -> dict[Key, Any]:
    """The records of a symbol in entry order, see ``in_order``."""
    keys = in_order(records, ranks)
    return records if all(map(is_, keys, records)) else {key: records[key] for key in keys}


def special_name(value: float) -> str:
    """How GAMS Connect writes a special value; empty for an ordinary number."""
    if value != value:
        return "NA" if is_na(value) else "UNDEF"
    return "EPS" if is_eps(value) else "INF" if value == math.inf else "-INF" if value == -math.inf else ""


def written_name(value: float) -> str:
    """``special_name`` of a value that becomes text or a cell, where an acronym would turn into the number 1e301."""
    if ACRONYM <= value < math.inf:
        raise OpenGAMSError("only GDX and OGDX files can hold acronyms")
    return special_name(value)


def domain_dimension(
    domain: Sequence[str],
    find: Callable[[str], Optional[tuple[int, Sequence[str]]]],
    known: Optional[dict[str, int]] = None,
) -> int:
    """Number of index positions of ``domain``, whose sets may be multi-dimensional or nested.

    ``find`` gives the length of a set's elements (0 when it is empty) and the set's own domain,
    which decides for an empty set; None for an unknown set, which counts as one position.
    ``known`` keeps the sizes found, for further calls over the same sets.
    """
    known = {} if known is None else known
    known["*"] = 1
    opened: set[str] = set()
    todo = list(domain)
    while todo:  # not recursive: chains may be longer than the recursion limit
        name = todo[-1]
        if name in known:
            todo.pop()
            continue
        size, parents = find(name) or (1, ())
        missing = [parent for parent in parents if parent not in known]
        if not missing:
            known[name] = size or sum(known[parent] for parent in parents) or 1
            if not size and known[name] > MAX_DIM:  # also stops domains that double at every level
                raise OpenGAMSError(f"Set {name!r} has more than {MAX_DIM} index positions")
        elif name in opened:
            raise OpenGAMSError(f"The domain of set {name!r} is circular")
        else:
            opened.add(name)
            todo.extend(missing)
    total = sum(known[name] for name in domain)
    if total > MAX_DIM:
        raise OpenGAMSError(f"The domain ({', '.join(domain)}) has more than {MAX_DIM} index positions")
    return total


@dataclass
class GdxSymbol:
    """One symbol. Labels keep their spelling, but are compared without case.

    Record values: explanatory text (set), a float (par), or a 5-tuple in the order of FIELDS
    (var, equ). A scalar has the single key ``()``. An alias has no records; ``alias_of`` names
    its set, or is ``"*"``.
    """

    name: str
    kind: str  # set, par, var, equ, alias
    dim: int = 0
    text: str = ""
    domain: list[str] = field(default_factory=list)  # set names or "*", one per dimension
    subtype: str = ""  # var: one of VAR_TYPES; equ: a value of EQU_TYPES; set: "singleton" or ""
    records: dict[Key, Any] = field(default_factory=dict)
    alias_of: str = ""
    absent: Collection[int] = ()  # fields of an equation that no record of an OGDX file gives, by their place in the records
    open_dim: bool = False  # declared without domain and empty: ``dim`` is only what GAMS takes for an empty symbol

    def labels(self) -> Iterable[str]:
        for key in self.records:
            yield from key


class SymbolTable(dict[str, GdxSymbol]):
    """Symbols in file order, looked up without case."""

    def __init__(self, symbols: Iterable[GdxSymbol] = ()) -> None:
        super().__init__((s.name.lower(), s) for s in symbols)

    def find(self, name: str) -> Optional[GdxSymbol]:
        return self.get(name.lower())

    def follow(self, name: str) -> Optional[GdxSymbol]:
        """Like find, but an alias yields its set."""
        symbol = self.find(name)
        while symbol is not None and symbol.kind == "alias" and symbol.alias_of != "*":
            symbol = self.find(symbol.alias_of)
        return symbol
