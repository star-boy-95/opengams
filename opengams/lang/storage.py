"""Sparse storage of sets, parameters, variables and equations, with hash indexes on key positions."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from operator import itemgetter
from typing import Any, Callable, Iterable, Optional

from opengams.errors import EvaluationError
from opengams.gdx.model import EPS, Key, is_eps
from opengams.ir import INF, VarType
from opengams.lang import ast_nodes as ast
from opengams.lang.arith import sub

FIELD_NAMES = {"l": "level", "m": "marginal", "lo": "lower", "up": "upper", "scale": "scale"}


def subkey(positions: tuple[int, ...]) -> Callable[[Key], Key]:
    """Function that takes the labels at ``positions`` out of a key, always as a tuple."""
    if not positions:
        return lambda key: ()
    if len(positions) == 1:
        p = positions[0]
        return lambda key: (key[p],)
    return itemgetter(*positions)


def snapshot(symbol: Any) -> dict[str, Any]:
    """The state of a symbol, for ``restore``."""
    return {name: value.copy() if isinstance(value, (dict, list, set)) else value for name, value in vars(symbol).items()}


def restore(symbol: Any, state: dict[str, Any]) -> None:
    vars(symbol).update(state)
    if hasattr(symbol, "keys"):
        symbol.keys = Keys()  # it was updated in place


class Bucket:
    """Keys with the same labels at some positions; listed in the order of the program's labels."""

    __slots__ = ("keys", "order")

    def __init__(self) -> None:
        self.keys: dict[Key, None] = {}
        self.order: Optional[list[Key]] = None


class Keys:
    """Hash indexes over the keys of a symbol, built on first use and then kept up to date."""

    def __init__(self) -> None:
        self.maps: dict[tuple[int, ...], tuple[Callable[[Key], Key], dict[Key, Bucket]]] = {}
        self._labels: tuple[int, list[int]] = (-1, [])

    def index(self, positions: tuple[int, ...], keys: Iterable[Key]) -> dict[Key, Bucket]:
        """Keys grouped by their labels at ``positions``."""
        found = self.maps.get(positions)
        if found is None:
            part = subkey(positions)
            groups: dict[Key, Bucket] = {}
            for key in keys:
                sub = part(key)
                bucket = groups.get(sub)
                if bucket is None:
                    bucket = groups[sub] = Bucket()
                bucket.keys[key] = None
            found = self.maps[positions] = (part, groups)
        return found[1]

    def match(
        self, positions: tuple[int, ...], labels: Key, keys: Iterable[Key], rank: Callable[[Key], Any]
    ) -> list[Key]:
        """Keys with ``labels`` at ``positions``. GAMS adds in label order, which decides the last digits."""
        bucket = self.index(positions, keys).get(labels)
        if bucket is None:
            return []
        if bucket.order is None:
            bucket.order = sorted(bucket.keys, key=rank) if len(bucket.keys) > 1 else list(bucket.keys)
        return bucket.order

    def add(self, key: Key) -> None:
        for part, groups in self.maps.values():
            sub = part(key)
            bucket = groups.get(sub)
            if bucket is None:
                bucket = groups[sub] = Bucket()
            bucket.keys[key] = None
            bucket.order = None

    def remove(self, key: Key) -> None:
        for part, groups in self.maps.values():
            sub = part(key)
            bucket = groups[sub]
            del bucket.keys[key]
            bucket.order = None
            if not bucket.keys:
                del groups[sub]

    def distinct(self, keys: Any) -> list[int]:
        """Number of different labels per position; recounted once the size has doubled or halved."""
        size, counts = self._labels
        if not size <= 2 * len(keys) <= 4 * size:
            counts = [len(set(labels)) for labels in zip(*keys)]
            self._labels = (len(keys), counts)
        return counts


@dataclass
class SetSymbol:
    name: str
    domain: list[str]
    description: str = ""
    elements: list[Key] = field(default_factory=list)
    element_set: set[Key] = field(default_factory=set)
    element_descs: dict[Key, str] = field(default_factory=dict)
    singleton: bool = False
    unordered: bool = False  # the data came in another order than the labels, so GAMS defines no ord and lag
    implicit_domains: list[int] = field(default_factory=list)
    self_domain: bool = False  # i(i) checks references against i, but its own data introduce labels

    def __post_init__(self) -> None:
        self.keys = Keys()
        self.version = 0
        self.grown = 0  # number of additions, by which a loop notices that more tuples may meet its condition
        self._cached: dict[Any, tuple[int, Any]] = {}

    @property
    def special(self) -> bool:
        """As in ParamSymbol: a lag on this set fails, which 0 * x(i+1) must not hide."""
        return self.unordered

    def add(self, key: Key, desc: str = "") -> None:
        if key not in self.element_set:
            self.elements.append(key)
            self.element_set.add(key)
            self.version += 1
            self.grown += 1
            if self.keys.maps:
                self.keys.add(key)
        if desc:
            self.element_descs[key] = desc

    def remove(self, key: Key) -> None:
        self.discard((key,))

    def discard(self, keys: Iterable[Key]) -> None:
        gone = [key for key in keys if key in self.element_set]
        if not gone:
            return
        self.element_set.difference_update(gone)
        self.elements[:] = [e for e in self.elements if e in self.element_set]
        self.version += 1
        for key in gone:
            self.element_descs.pop(key, None)
            if self.keys.maps:
                self.keys.remove(key)

    def arrange(self, rank: Callable[[Key], Any], data: bool = False, new: Optional[int] = None) -> None:
        """Order the elements by ``rank``, as GAMS stores them; ``data`` tells that they come from data.

        ``new`` says how many elements were added at the end of an ordered set.
        """
        ranks = [rank(key) for key in (self.elements if new is None else self.elements[-new - 1:])]
        if any(b < a for a, b in zip(ranks, ranks[1:])):
            self.elements.sort(key=rank)
            self.version += 1
            self.unordered = self.unordered or data

    def clear(self) -> None:
        self.elements.clear()
        self.element_set.clear()
        self.element_descs.clear()
        self.keys = Keys()
        self.version += 1
        self.unordered = False

    def members_1d(self) -> list[str]:
        return [e[0] for e in self.elements]

    def cached(self, what: Any, make: Callable[[], Any]) -> Any:
        """A value derived from the elements, made again only after they have changed."""
        found = self._cached.get(what)
        if found is None or found[0] != self.version:
            found = self._cached[what] = (self.version, make())
        return found[1]

    def labels(self) -> list[str]:
        """Labels of a one-dimensional set in order."""
        return self.cached("labels", self.members_1d)

    def positions(self) -> dict[Key, int]:
        return self.cached("positions", lambda: {key: n for n, key in enumerate(self.elements)})

    def shifted(self, lag: int, circular: bool) -> dict[str, str]:
        """Label -> label ``lag`` elements later; missing when that is outside the set."""

        def make() -> dict[str, str]:
            labels = self.labels()
            size = len(labels)
            if circular:
                return {label: labels[(n + lag) % size] for n, label in enumerate(labels)}
            return {label: labels[n + lag] for n, label in enumerate(labels) if 0 <= n + lag < size}

        return self.cached((lag, circular), make)


@dataclass
class ParamSymbol:
    """A parameter. ``values`` holds every record, EPS as -0.0; an absent key is zero."""

    name: str
    domain: list[str]
    description: str = ""
    values: dict[Key, float] = field(default_factory=dict)
    is_scalar: bool = False
    has_initial_data: bool = False
    always_scalar: bool = False  # from a Scalar statement, so its use cannot supply a domain
    implicit_domains: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.domain_inferred = False  # from its use or data, until a declaration supplies one
        self.keys = Keys()
        # may hold NA, UNDF or an infinity, for which 0 * x is not 0
        self.special = not all(map(math.isfinite, self.values.values()))

    @property
    def eps_keys(self) -> set[Key]:
        return {key for key, value in self.values.items() if value == 0.0}

    def get(self, key: Key) -> float:
        return self.values.get(key, 0.0)

    def set(self, key: Key, val: float, is_eps: bool = False) -> None:
        self.update(((key, EPS if is_eps else float(val)),))

    def update(self, records: Iterable[tuple[Key, float]]) -> None:
        """Store values; a zero that is not EPS removes the record."""
        values, keys = self.values, self.keys if self.keys.maps else None
        for key, val in records:
            if val != 0.0 or is_eps(val):
                if keys is not None and key not in values:
                    keys.add(key)
                values[key] = val
                if val - val != 0.0:
                    self.special = True
            elif values.pop(key, None) is not None and keys is not None:
                keys.remove(key)

    def load(self, vals: list[float], keys: Iterable[Key]) -> None:
        """Store many records at once."""
        if self.keys.maps or 0.0 in vals:
            self.update(zip(keys, vals))
        else:
            self.values.update(zip(keys, vals))
            self.special = self.special or not all(map(math.isfinite, vals))

    def clear(self) -> None:
        self.values.clear()
        self.keys = Keys()
        self.special = False

    def is_nonzero_or_eps(self, key: Key) -> bool:
        return key in self.values

    def clone(self) -> ParamSymbol:
        copy = ParamSymbol(
            self.name, list(self.domain), self.description, dict(self.values), self.is_scalar, self.has_initial_data,
            self.always_scalar,
        )
        copy.domain_inferred = self.domain_inferred
        return copy


class Field(dict[Key, float]):
    """One attribute of a variable or equation: explicit values and ``default`` for all other keys.

    An assignment such as ``x.fx(i,j)$(not a(i,j)) = 0`` over millions of tuples only changes the
    default; ``blanket`` then tells that the default is not the one of the variable's type.
    ``special`` is as in ParamSymbol.
    """

    __slots__ = ("base", "default", "blanket", "special")

    def __init__(self, base: float, values: Iterable[Any] = ()) -> None:
        super().__init__(values)
        self.base = self.default = base
        self.blanket = False
        self.special = not all(map(math.isfinite, (base, *self.values())))

    def __setitem__(self, key: Key, value: float) -> None:
        super().__setitem__(key, value)
        if value - value != 0.0:
            self.special = True

    def load(self, keys: Iterable[Key], values: list[float]) -> None:
        """Store many values at once."""
        self.update(zip(keys, values))
        self.special = self.special or not all(map(math.isfinite, values))

    def __missing__(self, key: Key) -> float:
        return self.default

    def copy(self) -> Field:
        out = Field(self.base)
        dict.update(out, self)
        out.default, out.blanket, out.special = self.default, self.blanket, self.special
        return out

    def clear(self) -> None:
        super().clear()
        self.default = self.base
        self.blanket = False
        self.special = not math.isfinite(self.base)

    def is_base(self, value: float) -> bool:
        return value == self.base and is_eps(value) == is_eps(self.base)

    def rebase(self, base: float) -> None:
        """Follow a changed variable type."""
        self.base = base
        self.special = self.special or not math.isfinite(base)
        if not self.blanket:
            self.default = base

    def cover(self, value: float, exceptions: Iterable[Key]) -> None:
        """Give every key the value, except for ``exceptions``, which keep theirs."""
        kept = {key: self[key] for key in exceptions}
        super().clear()
        self.update(kept)
        self.default = value
        self.blanket = not self.is_base(value)
        if not self.blanket:
            self.drop_base()

    def drop_base(self) -> None:
        """Remove values that are not worth a record; under a blanket they had to be stored."""
        for key in [key for key, value in self.items() if self.is_base(value)]:
            del self[key]

    def reset(self, key: Key) -> None:
        """Give a key the value it has without any assignment."""
        if self.blanket:
            self[key] = self.base
        else:
            self.pop(key, None)


@dataclass
class _Levels:
    """Attributes that variables and equations have in common."""

    name: str
    domain: list[str]

    def _make_fields(self, low: float, up: float) -> None:
        self.domain_inferred = False  # as in ParamSymbol
        self.always_scalar = False  # assigned or defined without index, so its use cannot supply a domain
        self.implicit_domains: list[int] = []
        for name, base in (("level", 0.0), ("marginal", 0.0), ("lower", low), ("upper", up), ("scale", 1.0)):
            setattr(self, name, Field(base, getattr(self, name)))

    def fields(self) -> tuple[Field, ...]:
        return self.level, self.marginal, self.lower, self.upper, self.scale  # type: ignore[attr-defined]

    @property
    def discrete(self) -> bool:
        return getattr(self, "var_type", None) in (VarType.BINARY, VarType.INTEGER)

    def attribute(self, attr: str, line: int) -> str:
        """The field behind ``.attr``: as in GDX, ``.prior`` of a discrete variable is stored where ``.scale`` is."""
        if attr != "prior":
            return attr
        if not self.discrete:
            raise EvaluationError(f"{self.name}.prior: only binary and integer variables have a branching priority", line)
        return "scale"

    def check_scale(self, records: Iterable[tuple[Key, float]], line: int) -> None:
        """Only ``.prior`` may set or remove +INF on a discrete variable, which relaxes it."""
        for key, value in records:
            if self.discrete and math.inf in (value, self.scale[key]):  # type: ignore[attr-defined]
                raise EvaluationError(
                    f"{self.name}.scale: a binary or integer variable has no scale factor, and .prior = inf, "
                    "which shares its place, relaxes it. Use .prior", line)

    def clear(self) -> None:
        for values in self.fields():
            values.clear()

    def bounds(self, key: Key) -> tuple[float, float]:
        return self.lower[key], self.upper[key]  # type: ignore[attr-defined]

    def derived(self, attr: str, key: Key) -> float:
        """.range, .slacklo, .slackup, .slack or .infeas, as the GAMS User's Guide defines them."""
        return self.derive(attr, self.level[key], *self.bounds(key))  # type: ignore[attr-defined]

    @staticmethod
    def derive(attr: str, level: float, low: float, up: float) -> float:
        if attr == "range":
            return sub(up, low)

        def excess(a: float, b: float) -> float:
            d = sub(a, b)
            return d if d != d or d > 0 else 0.0  # NA and UNDF pass through

        if attr == "slacklo":
            return excess(level, low)
        if attr == "slackup":
            return excess(up, level)
        a, b = (excess(level, low), excess(up, level)) if attr == "slack" else (excess(low, level), excess(level, up))
        if a != a or b != b:
            return a if a != a else b
        return min(a, b) if attr == "slack" else max(a, b)

    def expand(self, members: Callable[[str], list[Key]]) -> None:
        """Make blanket defaults explicit, for output and card; ``members`` gives the elements of a domain set."""
        blanket = [values for values in self.fields() if values.blanket]
        if blanket:
            for combo in itertools.product(*map(members, self.domain)):
                key = tuple(itertools.chain.from_iterable(combo))
                for values in blanket:
                    values.setdefault(key, values.default)
            for values in blanket:
                values.default, values.blanket = values.base, False
                values.drop_base()


@dataclass
class VarSymbol(_Levels):
    var_type: VarType = VarType.FREE
    description: str = ""
    # Sparse attribute overrides keyed by index tuple
    level: dict[Key, float] = field(default_factory=dict)
    marginal: dict[Key, float] = field(default_factory=dict)
    lower: dict[Key, float] = field(default_factory=dict)
    upper: dict[Key, float] = field(default_factory=dict)
    scale: dict[Key, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._make_fields(*self.default_bounds())
        self.columns: dict[Key, int] = {}  # columns in the model being generated

    def default_bounds(self) -> tuple[float, float]:
        if self.var_type == VarType.POSITIVE:
            return (0.0, INF)
        if self.var_type == VarType.NEGATIVE:
            return (-INF, 0.0)
        if self.var_type == VarType.BINARY:
            return (0.0, 1.0)
        if self.var_type == VarType.INTEGER:
            return (0.0, INF)
        return (-INF, INF)

    def set_type(self, var_type: VarType) -> None:
        self.var_type = var_type
        low, up = self.default_bounds()
        self.lower.rebase(low)  # type: ignore[attr-defined]
        self.upper.rebase(up)  # type: ignore[attr-defined]

    def bounds(self, key: Key) -> tuple[float, float]:
        return self.effective_bounds(key)

    def effective_bounds(self, key: Key) -> tuple[float, float]:
        lo, up = self.lower[key], self.upper[key]
        if self.var_type == VarType.BINARY:
            lo = max(0.0, lo)
            up = min(1.0, up)
        return (lo, up)


@dataclass
class EqSymbol(_Levels):
    description: str = ""
    definition: Optional[ast.EqDef] = None
    level: dict[Key, float] = field(default_factory=dict)
    marginal: dict[Key, float] = field(default_factory=dict)
    lower: dict[Key, float] = field(default_factory=dict)
    upper: dict[Key, float] = field(default_factory=dict)
    scale: dict[Key, float] = field(default_factory=dict)
    loaded_type: str = ""  # type letter from a data file, for an equation without definition

    def __post_init__(self) -> None:
        self._make_fields(0.0, 0.0)
        # Assigning the default leaves no sparse record but still overrides declaration data.
        self.written = {attr: Field(0.0) for attr in FIELD_NAMES}
        self.explicit_bounds: set[tuple[str, Key]] = set()  # zero bounds awaiting the equation type
        self.solved: set[Key] = set()
        self.loaded: set[Key] = set()

    def has_result(self, attr: str, key: Key) -> bool:
        return key in self.loaded or (attr != "scale" and key in self.solved) or bool(self.written[attr][key])

    @property
    def type_letter(self) -> str:
        """e, l, g or n as in =e=, or another GDX equation type."""
        return self.definition.sense[1].lower() if self.definition else self.loaded_type or "e"
