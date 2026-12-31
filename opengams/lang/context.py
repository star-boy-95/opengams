"""What a program leaves behind: its symbols, models, displays and solves. Both engines fill it."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence, Union

from opengams.errors import EvaluationError
from opengams.gdx.model import Key, domain_dimension, in_order, ranking
from opengams.ir import EquationIR, OptimizationProblem, SolveResult, VariableIR, distinct, quoted_label
from opengams.lang.storage import EqSymbol, ParamSymbol, SetSymbol, VarSymbol


@dataclass(frozen=True)
class Match:
    """The variables an equation is matched with in an MCP, and whether it is flipped (`-eq.var`)."""

    variables: tuple[str, ...]
    flipped: bool = False

    def text(self, equation: str) -> str:
        """As written in a model list."""
        names = f".{self.variables[0]}" if len(self.variables) == 1 else f":({'|'.join(self.variables)})"
        return f"{'-' * self.flipped}{equation}{names}"


@dataclass
class ModelSymbol:
    name: str
    description: str = ""
    equations: list[str] = field(default_factory=list)
    excluded_equations: list[str] = field(default_factory=list)
    pairs: dict[str, Match] = field(default_factory=dict)  # of an MCP, by equation
    options: dict[str, Any] = field(default_factory=dict)
    results: dict[str, float] = field(default_factory=dict)  # of the last solve, or assigned
    last_problem: Optional[OptimizationProblem] = None
    last_result: Optional[SolveResult] = None
    defined: bool = False  # by a list; "Model m;" alone stands for all equations


@dataclass
class DisplayRecord:
    line: int
    label: str
    data: Any  # float, str, list[tuple[str, ...]] (a set) or dict[tuple[str, ...], float]
    dim: int = 0
    kind: str = ""  # PARAMETER, SET and so on; empty for text
    text: str = ""  # the explanatory text of the symbol
    default: Optional[float] = 0.0  # the value that is not shown; None shows all
    decimals: int = 3
    layout: tuple[int, ...] = ()  # index positions in the rows and in the columns, from "option x:d:r:c"
    width: int = 10  # of the labels in column headings: option dispWidth
    follows: bool = False  # another item of the same statement
    origin: tuple[str | None, int, bool] | None = None  # file, original line, inside an include


@dataclass
class SolveRecord:
    line: int
    model_name: str
    problem: OptimizationProblem
    result: SolveResult
    origin: tuple[str | None, int, bool] | None = None

    @classmethod
    def later(cls, line: int, model_name: str, load: Callable[[], OptimizationProblem], result: SolveResult) -> SolveRecord:
        """A record whose problem is built when somebody asks for it, as those of many solves need much memory."""
        record = cls.__new__(cls)
        record.line, record.model_name, record.result = line, model_name, result
        record.__dict__["_load"] = load
        return record

    def __getattr__(self, name: str) -> Any:
        if name == "problem" and "_load" in self.__dict__:
            self.problem = self.__dict__.pop("_load")()  # kept, because the caller may change it
            return self.problem
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def look(self) -> OptimizationProblem:
        """The problem for reading only. One that nobody has asked for before is not kept."""
        load = self.__dict__.get("_load")
        return self.problem if load is None or "problem" in self.__dict__ else load()


@dataclass
class ExecutionContext:
    """Full state of an executed GAMS program."""

    title: str = ""
    source: str = ""
    base_dir: str = "."
    sets: dict[str, SetSymbol] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)  # alias -> canonical set name
    params: dict[str, ParamSymbol] = field(default_factory=dict)
    initial_params: dict[str, ParamSymbol] = field(default_factory=dict)
    external_inputs: set[str] = field(default_factory=set)
    assigned: set[str] = field(default_factory=set)  # sets and parameters changed by statements
    applied_overrides: set[str] = field(default_factory=set)
    unknown_param_overrides: list[str] = field(default_factory=list)
    values_read: dict[str, list[str]] = field(default_factory=dict)  # of each compile-time %variable%
    vars: dict[str, VarSymbol] = field(default_factory=dict)
    eqs: dict[str, EqSymbol] = field(default_factory=dict)
    models: dict[str, ModelSymbol] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=lambda: {
        "decimals": 3,
        "optcr": 1e-6,
        "optca": 1e-9,
        "iterlim": 100000,
        "reslim": 60.0,
    })
    display_formats: dict[str, tuple[int, ...]] = field(default_factory=dict)  # decimals {, rows, columns}
    displays: list[DisplayRecord] = field(default_factory=list)
    solves: list[SolveRecord] = field(default_factory=list)
    log: list[str] = field(default_factory=list)  # output of put_utility, execute and embedded code
    acronyms: list[str] = field(default_factory=list)
    # The unique elements, lower case -> spelling, in entry order: that of the first occurrence in the program, in which
    # sets are visited and written. Those that only come up while the program runs follow
    labels: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # of declared symbols: lower case -> spelling
    page_width: int = 32767  # of the listing

    def spell(self, key: Key) -> Key:
        """The labels of a key as GAMS shows them: in the spelling of their first occurrence."""
        labels = self.labels
        return tuple([labels.get(label, label) for label in key])

    def spell_all(self, keys: Collection[Key]) -> list[Key]:
        """The same for many keys of one symbol: an index position at a time, which is faster."""
        names = self.labels
        if all(low == label for low, label in names.items()):
            return list(keys)
        columns = ([key[n] for key in keys] for n in range(len(next(iter(keys), ()))))
        return list(zip(*[map(names.get, column, column) for column in columns])) or [()] * len(keys)

    def in_order(self, keys: Collection[Key]) -> list[Key]:
        """Keys of one symbol by the entry order of their labels, the first index varying slowest."""
        return in_order(keys, ranking(self.labels))

    def file_labels(self, names: Iterable[str] = ()) -> dict[str, str]:
        """The labels that a GDX or OGDX file of these symbols needs, in entry order (UG_GamsCall, "gdxUels")."""
        used: dict[str, None] = {}
        for name in names or [*self.sets, *self.params, *self.vars, *self.eqs, *self.aliases]:
            name = self.resolve_set_name(name)
            if name == "*":  # an alias of the universe
                return dict(self.labels)
            keys: Iterable[Key] = ()
            if name in self.sets:
                keys = self.sets[name].elements
            elif name in self.params:
                keys = self.params[name].values
            elif single := self.vars.get(name) or self.eqs.get(name):
                single.expand(self.members)
                keys = itertools.chain.from_iterable(single.fields())
            used.update(dict.fromkeys(itertools.chain.from_iterable(keys)))
        return {low: label for low, label in self.labels.items() if low in used} | {
            low: low for low in used if low not in self.labels}

    def full_name(self, item: Union[VariableIR, EquationIR]) -> str:
        """x(i,j) of a single variable or equation, as spelled in the program."""
        name = self.names.get(item.symbol, item.symbol)
        return f"{name}({','.join(self.spell(item.indices))})" if item.indices else name

    def full_names(self, items: Sequence[Union[VariableIR, EquationIR]]) -> list[str]:
        """Their full names; those that look the same have quoted labels."""
        def quoted(item: Union[VariableIR, EquationIR]) -> str:
            name = self.names.get(item.symbol, item.symbol)
            return f"{name}({','.join(map(quoted_label, self.spell(item.indices)))})" if item.indices else name

        return distinct(items, self.full_name, quoted)

    def members(self, name: str) -> list[Key]:
        """Elements of a declared domain set, for output."""
        found = self.resolve_set(name)
        if found is None:
            raise EvaluationError(f"The elements of domain {name!r} cannot be listed")
        return found.elements

    def resolve_set(self, name: str) -> Optional[SetSymbol]:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return self.sets.get(low)

    def dimension(self, domain: Sequence[str], changed: Mapping[str, tuple[int, Any]] = {}) -> int:
        """Index positions of a domain; ``changed`` gives the dimension of sets about to change."""

        def find(name: str) -> Optional[tuple[int, Sequence[str]]]:
            found = self.resolve_set(name)
            if found is None:
                return None
            if found.name in changed:
                return changed[found.name][0], ()
            return len(found.elements[0]) if found.elements else 0, found.domain

        return domain_dimension(domain, find)

    def set_dimension(self, symbol: SetSymbol) -> int:
        return len(symbol.elements[0]) if symbol.elements else self.dimension(symbol.domain) or 1

    def resolve_set_name(self, name: str) -> str:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return low
