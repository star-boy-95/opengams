"""How symbols of a file or of other code get into a context: names, domains and the order of labels."""

from __future__ import annotations

import itertools
from typing import Any, Callable, Collection, Iterator, Mapping, Optional, Sequence

from opengams.errors import EvaluationError, OpenGAMSError
from opengams.gdx.exchange import KIND_NAMES, LoadItem, domain_entries, domains_first, fill, in_domain, one_element
from opengams.gdx.model import GdxSymbol, Key, fold_label
from opengams.lang.context import ExecutionContext
from opengams.lang.storage import SetSymbol


class Loader:
    """Stores symbols in a context. A running program adds its files, switches and log."""

    ctx: ExecutionContext

    def __init__(self, ctx: ExecutionContext) -> None:
        self.ctx = ctx
        self._start_labels()

    def _start_labels(self) -> None:
        self._all = SetSymbol("*", [])
        self._ranks: dict[str, int] = {}
        self._same = SetSymbol("sameas", ["*", "*"])
        self._settled: dict[str, int] = {}  # index positions that symbols got while running, though they may be empty again

    def files(self) -> Collection[str]:
        """Names of the program's put files."""
        return ()

    def merging(self, line: int) -> bool:
        """Whether $onUni holds."""
        return False

    def domain_changed(self) -> None:
        """A symbol without a domain got one."""

    def report(self, message: str) -> None:
        self.ctx.log.append(message)

    def check_free(self, name: str, kind: str, line: int = 0) -> None:
        """A name stands for one symbol, so it cannot be declared again as another kind."""
        ctx = self.ctx
        tables: dict[str, Any] = {
            "alias": ctx.aliases, "set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
            "model": ctx.models, "acronym": ctx.acronyms, "file": self.files(),
        }
        for other, table in tables.items():
            if other != kind and name in table:
                raise EvaluationError(f"{name!r} is already declared as {other}, so it cannot be declared as {kind}", line)

    def undeclared(self, symbols: Sequence[GdxSymbol], line: int = 0) -> list[GdxSymbol]:
        """Those of a file that the program does not have, if all of them could be declared."""
        for symbol in symbols:
            self.check_free(symbol.name.lower(), KIND_NAMES[symbol.kind], line)
        return [symbol for symbol in symbols if self._kind_of(symbol.name) is None]

    def _kind_of(self, name: str) -> Optional[str]:
        name = self.ctx.resolve_set_name(name)
        kinds = (("set", self.ctx.sets), ("par", self.ctx.params), ("var", self.ctx.vars), ("equ", self.ctx.eqs))
        return next((kind for kind, symbols in kinds if name in symbols), None)

    def _dimension_of(self, name: str, sets: Mapping[str, tuple[int, set[Key]]]) -> Optional[int]:
        """Dimension of a declared symbol; None for a set declared without domain and still empty."""
        domain = self._get_symbol_domain(name)
        if domain or name not in self.ctx.sets:
            return self.ctx.dimension(domain, sets)
        elements = self.ctx.sets[name].elements
        return len(elements[0]) if elements else None

    def _get_symbol_domain(self, name: str) -> list[str]:
        if name in self.ctx.params:
            return self.ctx.params[name].domain
        if name in self.ctx.vars:
            return self.ctx.vars[name].domain
        if name in self.ctx.eqs:
            return self.ctx.eqs[name].domain
        if name in self.ctx.sets:
            return self.ctx.sets[name].domain
        return []

    def _validate_implicit_domains(
        self, domain: list[str], implicit_domains: list[int], line: int
    ) -> list[tuple[int, SetSymbol]]:
        """Validate implicit domain positions ``i<`` and return ``(domain_index, SetSymbol)`` pairs."""
        ctx = self.ctx
        other_tables: dict[str, Any] = {
            "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
            "model": ctx.models, "acronym": ctx.acronyms, "file": self.files(),
        }
        out: list[tuple[int, SetSymbol]] = []
        for pos in implicit_domains:
            if pos >= len(domain):
                continue
            dname = domain[pos]
            if dname == "*":
                raise EvaluationError("Cannot implicitly define the universal set '*<'", line)
            if dname in ctx.aliases:
                raise EvaluationError(f"Implicit domain {dname!r} cannot be an alias", line)
            if dname not in ctx.sets:
                for kind, table in other_tables.items():
                    if dname in table:
                        raise EvaluationError(
                            f"Implicit domain {dname!r} is declared as {kind}, not a set", line
                        )
                raise EvaluationError(f"Implicit domain set {dname!r} is not declared", line)
            ssym = ctx.sets[dname]
            dim = ctx.set_dimension(ssym)
            if dim != 1:
                raise EvaluationError(
                    f"Implicit domain set {dname!r} must be 1-dimensional, not {dim}-dimensional", line
                )
            out.append((pos, ssym))
        return out

    def in_domain(
        self, symbol: GdxSymbol, name: str, strict: bool, sets: Mapping[str, tuple[int, Optional[set[Key]]]],
        skip: Collection[str] = (), new_labels: bool = True, uni: bool = False,
    ) -> tuple[dict[Key, Any], int]:
        """Records inside the declared domain of ``name``, but for the sets ``skip``; ``sets`` holds sets about to change.

        Without ``new_labels``, the universe consists of the labels that the program has. UG_GDX, "execute_load": "only
        labels known to the GAMS program will be loaded". Under ``uni`` ($onUni), it is the domain of every symbol.
        """
        members: list[Optional[tuple[int, Optional[set[Key]]]]] = []
        for domain in (not uni and self._get_symbol_domain(name)) or ["*"] * symbol.dim:
            elements = self.ctx.resolve_set(domain) if domain != "*" else None
            if elements is None:
                members.append(None if new_labels else (1, self.universe().element_set))
            elif elements.name in skip:
                members.append((self.ctx.dimension([domain], sets), None))
            else:
                members.append(sets.get(elements.name) or (self.ctx.dimension([domain], sets), elements.element_set))
        return in_domain(symbol, name, members, strict)

    def store_all(
        self,
        items: list[LoadItem],
        fetch: Callable[[LoadItem, str, Optional[int]], tuple[GdxSymbol, bool, bool]],
        what: str,
        new: Sequence[GdxSymbol] = (),
        point: bool = False,
        line: int = 0,
        exact: bool = False,
        new_labels: bool = True,
    ) -> None:
        """Check the records of all items, then store them: a failure changes nothing.

        ``fetch`` gives an item's records, whether the domain is enforced, and whether they
        replace the old ones. ``new`` symbols are declared first. Of variables and equations, a
        ``point`` holds only the levels and marginals. ``exact`` keeps the order of the file and defaults.
        Without ``new_labels``, records with labels that the program does not have are outside the domain, too.
        """
        from opengams.gdx.context import check_declarable, declare, store

        fresh = {symbol.name.lower(): symbol for symbol in new}
        for symbol in new:
            check_declarable(symbol)
        sets: dict[str, tuple[int, set[Key]]] = {}  # dimension and elements after this load
        staged: list[tuple[str, GdxSymbol, dict[Key, Any], bool]] = []
        messages: list[str] = []
        uni = self.merging(line)

        def labels() -> Iterator[str]:
            """Those of the program, then those that it gets from this load."""
            yield from self._labels
            for _, _, records, _ in staged:
                yield from map(fold_label, itertools.chain.from_iterable(records))

        def taken(name: str, dim: int, records: dict[Key, Any], replace: bool) -> tuple[dict[Key, Any], bool]:
            """What a set takes; ``sets`` learns what it holds then, before it serves as a domain."""
            found = self.ctx.sets.get(name)
            old = set() if replace or found is None else sets[name][1] if name in sets else found.element_set
            if found is not None and found.singleton:
                strict = bool(self.ctx.options.get("strictsingleton", 1))
                records, first = one_element(name, records, old, strict, "option strictSingleton", labels())
                old, replace = set() if first else old, replace or first
            sets[name] = (dim, {tuple(map(fold_label, key)) for key in records} | old)
            return records, replace

        def entries(item: LoadItem) -> list[tuple[str, bool]]:
            if not exact:  # GAMS execution-time loads never define implicit sets. Keep load_ogdx's API.
                return []
            name = self.ctx.resolve_set_name(item.target)
            declared = next((table[name] for table in (self.ctx.sets, self.ctx.params, self.ctx.vars, self.ctx.eqs) if name in table), None)
            found = domain_entries(item, self._get_symbol_domain(name), getattr(declared, "implicit_domains", ()))
            filled = [name for name, fills in found if fills]
            self._validate_implicit_domains(filled, list(range(len(filled))), line)
            return found

        fetched: dict[LoadItem, tuple[GdxSymbol, bool, bool]] = {}
        for item, filled in domains_first(items, self.ctx.resolve_set_name, self._get_symbol_domain, entries):
            name = self.ctx.resolve_set_name(item.target)
            if name in fresh:
                kind, dim = fresh[name].kind, None
            else:
                kind, dim = self._kind_of(name) or "", self._dimension_of(name, sets)
            if not kind:
                raise OpenGAMSError(f"{item.target!r} is not a declared set, parameter, variable or equation")
            if item not in fetched:
                fetched[item] = fetch(item, kind, dim)
            symbol, strict, replace = fetched[item]
            if filled:  # a set takes the labels of all items over it, as under $onMulti
                domain = entries(item)
                skip = {name.lower() for name, fills in domain if fills}
                records = symbol.records if uni else self.in_domain(symbol, name, strict, sets, skip)[0]
                symbol = fill(filled, symbol, records, domain, lambda name: self.ctx.dimension([name], sets))
                name, kind, replace = filled, "set", replace and filled not in sets

            records, dropped = (
                (symbol.records, 0) if uni and new_labels else
                self.in_domain(symbol, name, strict, sets, new_labels=new_labels, uni=uni)
            )
            if dropped:
                hint = "" if new_labels or "*" not in (self._get_symbol_domain(name) or "*") else (
                    " (execute_load adds no labels to the program)")
                messages.append(f"{what} {filled or item.target}: {dropped} record(s) outside the domain left out{hint}")
            if kind == "set":
                records, replace = taken(name, symbol.dim, records, replace)
            staged.append((name, symbol, records, replace))
        for symbol in new:
            declare(self.ctx, symbol)
        for name, symbol, records, replace in staged:
            domain = self._get_symbol_domain(name)
            store(self.ctx, name, symbol, records, self._labels, replace, point, exact)
            if self._get_symbol_domain(name) != domain:
                self.domain_changed()
            self._settled.setdefault(name, symbol.dim)
            self.ctx.assigned.add(name)
            if name in self.ctx.sets and not exact:
                self.ctx.sets[name].arrange(self.rank)
        if not exact:
            self._learn_labels()
        for message in messages:
            self.report(message)

    @property
    def _labels(self) -> dict[str, str]:
        return self.ctx.labels

    def universe(self) -> SetSymbol:
        """All labels of the program: the set that ``*`` stands for."""
        self._learn_labels()
        return self._all

    def identity(self) -> SetSymbol:
        """The pairs of equal labels: sameas used as a set."""
        self._learn_labels()
        return self._same

    def _learn_labels(self) -> None:
        """Extend both sets in place: compiled code holds on to them."""
        if len(self._all.elements) != len(self._labels):
            for label in self._labels:
                self._all.add((label,))
                self._same.add((label, label))

    def rank(self, key: Key) -> list[int]:
        """Place of a key in the order of the program's labels, in which GAMS visits sets."""
        ranks = self._ranks
        if len(ranks) != len(self._labels):
            ranks = self._ranks = {label: n for n, label in enumerate(self._labels)}
        return [ranks.get(label, len(ranks)) for label in key]
