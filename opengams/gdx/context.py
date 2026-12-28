"""Moving symbols between the runtime's ExecutionContext and GDX or OGDX files."""

from __future__ import annotations

import math
import os
from itertools import chain
from operator import itemgetter
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import write_gdx
from opengams.gdx.exchange import LoadItem
from opengams.gdx.model import ACRONYM, GdxSymbol, Key, SymbolTable, equation_bounds, fold_label, is_eps
from opengams.gdx.ogdx import adopted, read_ogdx, save_ogdx
from opengams.ir import VarType
from opengams.lang.runtime import EqSymbol, ExecutionContext, ParamSymbol, SetSymbol, VarSymbol


class OgdxFile:
    """An OGDX JSON file with the interface of GdxFile."""

    acronyms: Sequence[str] = ()

    def __init__(self, path: str) -> None:
        self.path = path
        symbols, self.domains, self.names, self.labels = read_ogdx(Path(path))
        self._loaded: set[str] = set()
        self.symbols = SymbolTable(symbols)
        self.uels = list(dict.fromkeys(chain(self.labels, *(s.labels() for s in symbols))))

    def load(self, name: str) -> GdxSymbol:
        symbol = self.symbols[name.lower()]
        if symbol.name in self._loaded:
            return symbol

        def adopt(value: float) -> float:
            return adopted(value, self.names, self.acronyms) if ACRONYM <= value < math.inf else value

        if symbol.kind != "set":
            try:
                symbol.records = {key: tuple(map(adopt, value)) if isinstance(value, tuple) else adopt(value)
                                  for key, value in symbol.records.items()}
            except OpenGAMSError as exc:
                raise OpenGAMSError(f"{self.path}, symbol {symbol.name}: {exc}") from exc
        self._loaded.add(symbol.name)
        return symbol

    def close(self) -> None:
        pass


def store(
    ctx: ExecutionContext, name: str, symbol: GdxSymbol, records: dict[Key, Any], labels: dict[str, str], replace: bool = True,
    point: bool = False, exact: bool = False,
) -> None:
    """Put loaded records into a declared symbol; ``labels`` learns the spelling of new labels.

    With ``point``, a variable or equation takes only levels and marginals, also those that are 0. With
    ``exact``, all levels, marginals and fixed values of the records are listed, also defaults, and what
    the file does not give of an equation stays.
    """
    name = ctx.resolve_set_name(name)
    folded = {label: fold_label(label) for label in dict.fromkeys(chain.from_iterable(records))}
    for label, low in folded.items():
        labels.setdefault(low, label)
    if symbol.dim and (
        any(label != low for label, low in folded.items())
        or any(len(key) != symbol.dim for key in records)
    ):
        keys = zip(*[map(folded.__getitem__, map(itemgetter(n), records)) for n in range(symbol.dim)])
    else:
        keys = iter(records)
    data = zip(keys, records.values())
    target = {"set": ctx.sets, "par": ctx.params, "var": ctx.vars, "equ": ctx.eqs}[symbol.kind][name]
    if not target.domain and symbol.dim > (symbol.kind == "set"):  # declared without domain: the data decide
        if isinstance(target, (VarSymbol, EqSymbol)) and (target.always_scalar or any(target.fields())):
            raise OpenGAMSError(f"{name!r} is a scalar, but the loaded symbol has {symbol.dim} dimension(s)")
        target.domain = ["*"] * symbol.dim
        target.domain_inferred = True
    if isinstance(target, SetSymbol):
        target.data_dimension = symbol.dim
        if replace:
            target.clear()
        for key, text in data:
            target.add(key, text)
    elif isinstance(target, ParamSymbol):
        target.is_scalar = not target.domain
        if replace:
            target.clear()
        target.load(list(records.values()), keys)
    else:
        partial = ()
        if isinstance(target, EqSymbol):
            if replace or not target.loaded_type:
                target.loaded_type = symbol.subtype
            if point:
                partial = (target.written["l"], target.written["m"])
            elif exact and symbol.absent:
                # Older OGDX files leave some fields of the previous load in place.
                written = tuple(target.written.values())
                partial = tuple(field for n, field in enumerate(written) if n not in symbol.absent)
                if replace:
                    for n in symbol.absent:
                        written[n].update((key, 1) for key in target.loaded)
            if replace:
                target.loaded.clear()
        fields = tuple({} if exact and n in symbol.absent else values for n, values in enumerate(target.fields()))
        if replace:
            for values in fields:
                values.clear()
        low, up = target.default_bounds() if isinstance(target, VarSymbol) else (None, None)
        defaults = (0.0, 0.0, low, up, 1.0)
        if point:
            fields, defaults = fields[:2], (None, None)
        elif exact:
            defaults = (None, None, low, up, 1.0)
        for key, record in data:
            if isinstance(target, EqSymbol):
                if partial:
                    for field in partial:
                        field[key] = 1
                else:
                    target.loaded.add(key)
            for values, value, default in zip(fields, record, (None,) * 4 + (1.0,) if exact and record[2] == record[3] else defaults):
                if value != default or (is_eps(value) and not default):
                    values[key] = value
                elif not replace:  # a merged record takes the place of the old one
                    values.reset(key)


def check_declarable(symbol: GdxSymbol) -> None:
    if symbol.kind == "var" and symbol.subtype not in VarType._value2member_map_:
        raise OpenGAMSError(f"Variable type {symbol.subtype!r} of {symbol.name!r} is not supported")


def declare(ctx: ExecutionContext, symbol: GdxSymbol, domain: Optional[list[str]] = None) -> None:
    """Declare a symbol that only the file knows (execute_load without a symbol list)."""
    check_declarable(symbol)
    inferred = domain is None
    name, domain = symbol.name.lower(), ["*"] * symbol.dim if domain is None else domain
    if symbol.kind == "set":
        ctx.sets[name] = SetSymbol(name, domain, symbol.text, singleton=symbol.subtype == "singleton")
    elif symbol.kind == "par":
        ctx.params[name] = ParamSymbol(name, domain, symbol.text, is_scalar=not domain)
    elif symbol.kind == "var":
        ctx.vars[name] = VarSymbol(name, domain, VarType(symbol.subtype), symbol.text)
    elif symbol.kind == "equ":
        ctx.eqs[name] = EqSymbol(name, domain, symbol.text)
    declared = ctx.params.get(name) or ctx.vars.get(name) or ctx.eqs.get(name)
    if declared is not None and domain and inferred:
        declared.domain_inferred = True


# ---------------------------------------------------------------------------
# Unloading
# ---------------------------------------------------------------------------


def export_symbol(ctx: ExecutionContext, name: str, labels: dict[str, str], records: bool = True) -> Optional[GdxSymbol]:
    """A runtime symbol with its current content; None when there is no such symbol."""
    name = name.lower()
    if name in ctx.aliases:
        return GdxSymbol(name, "alias", 1, alias_of=ctx.resolve_set_name(name))

    def spell(key: Key) -> Key:
        return tuple([labels.get(label) or ctx.first_labels.get(label, label) for label in key])

    if name in ctx.sets:
        elements = ctx.sets[name]
        dim = ctx.set_dimension(elements)
        out = GdxSymbol(name, "set", dim, elements.description, _domain(elements.domain, dim))
        out.subtype = "singleton" if elements.singleton else ""
        if records:
            texts = elements.element_descs
            out.records = {spell(key): texts.get(key, "") for key in elements.elements}
    elif name in ctx.params:
        parameter = ctx.params[name]
        dim = len(next(iter(parameter.values), ())) or ctx.dimension(parameter.domain)
        out = GdxSymbol(name, "par", dim, parameter.description, _domain(parameter.domain, dim))
        if records:
            out.records = {spell(key): value for key, value in parameter.values.items()}
    elif name in ctx.vars or name in ctx.eqs:
        variable = ctx.vars.get(name) or ctx.eqs[name]
        dim = ctx.dimension(variable.domain)
        out = GdxSymbol(name, "equ", dim, variable.description, _domain(variable.domain, dim))
        if isinstance(variable, VarSymbol):
            out.kind, out.subtype = "var", variable.var_type.value
            low, up = variable.default_bounds()
        else:
            out.subtype = variable.type_letter
            low, up = equation_bounds(out.subtype)
        if records:
            variable.expand(ctx.members)
            fields = variable.fields()
            level, marginal, lower, upper, scale = fields
            for key in dict.fromkeys(chain.from_iterable(fields)):
                out.records[spell(key)] = (
                    level.get(key, 0.0), marginal.get(key, 0.0), lower.get(key, low),
                    upper.get(key, up), scale.get(key, 1.0),
                )
    else:
        return None
    return out


def _domain(domain: list[str], dim: int) -> list[str]:
    return list(domain) if len(domain) == dim else ["*"] * dim


def symbol_names(ctx: ExecutionContext) -> list[str]:
    return [*ctx.sets, *ctx.aliases, *ctx.params, *ctx.vars, *ctx.eqs]


def export_symbols(
    ctx: ExecutionContext, labels: dict[str, str], items: Optional[Iterable[LoadItem]] = None
) -> list[GdxSymbol]:
    """Symbols to unload; ``items`` may rename them (``a=b`` writes a under the name b)."""
    out: list[GdxSymbol] = []
    for item in items or [LoadItem(name, name) for name in symbol_names(ctx)]:
        symbol = export_symbol(ctx, item.target, labels)
        if symbol is None:
            raise OpenGAMSError(f"Cannot unload undeclared symbol {item.target!r}")
        if symbol.kind == "alias" and items and symbol.alias_of != "*":  # its set may not be in the file
            root = export_symbol(ctx, symbol.alias_of, labels)
            assert root is not None
            symbol = root
        same = item.source.lower() == item.target.lower()
        symbol.name = ctx.names.get(item.source.lower(), item.source) if same else item.source
        symbol.domain = [ctx.names.get(name, name) for name in symbol.domain]
        symbol.alias_of = ctx.names.get(symbol.alias_of, symbol.alias_of)
        out.append(symbol)
    return out


def unload(
    ctx: ExecutionContext,
    path: str,
    labels: dict[str, str],
    items: Optional[list[LoadItem]] = None,
    compress: bool = False,
    eps_to_zero: bool = False,
) -> None:
    """Write a GDX file, or OGDX JSON when the file name ends in .json."""
    if path.lower().endswith(".json"):
        if any(item.target.lower() != item.source.lower() for item in items or ()):
            raise OpenGAMSError("Symbols can only be renamed in GDX files, not in OGDX JSON")
        names = [item.target.lower() for item in items or ()]
        for name in names:
            if name not in symbol_names(ctx):
                raise OpenGAMSError(f"Cannot unload undeclared symbol {name!r}")
        save_ogdx(ctx, path, symbols=names or None, eps_to_zero=eps_to_zero)
        return
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    symbols = export_symbols(ctx, labels, items)
    if eps_to_zero:
        for sym in symbols:
            if sym.kind == "par":
                sym.records = {k: (0.0 if is_eps(v) else v) for k, v in sym.records.items()}
            elif sym.kind in ("var", "equ"):
                sym.records = {
                    k: tuple(0.0 if is_eps(v) else v for v in vals)
                    for k, vals in sym.records.items()
                }
    uels = ctx.file_labels([item.target for item in items or ()]).values()
    write_gdx(path, symbols, uels=uels, compress=compress, acronyms=ctx.acronyms)


class ContextStore:
    """What embedded code sees of the running model (the SymbolStore protocol)."""

    def __init__(self, ctx: ExecutionContext, labels: dict[str, str]) -> None:
        self.ctx = ctx
        self.labels = labels

    def names(self) -> list[str]:
        return symbol_names(self.ctx)

    def check_embedded_labels(self, name: str, keys: Iterable[Key]) -> None:
        """Execution-time gams.set cannot extend the universe."""
        for label in dict.fromkeys(chain.from_iterable(keys)):
            if fold_label(label) not in self.labels:
                raise OpenGAMSError(f"gams.set('{name}'): unknown label {label!r} at execution time")

    def embedded_dimension(self, name: str) -> Optional[int]:
        """An unused declaration without a domain can still take its dimension from gams.set."""
        ctx = self.ctx
        if name in ctx.sets:
            sym = ctx.sets[name]
            if sym.domain or sym.data_dimension is not None or name in ctx.assigned:
                return ctx.set_dimension(sym)
            for table in (ctx.sets, ctx.params, ctx.vars, ctx.eqs):
                if any(name in map(ctx.resolve_set_name, other.domain) for other in table.values()):
                    return 1
            return None
        item = ctx.params.get(name) or ctx.vars.get(name) or ctx.eqs.get(name)
        if item is None:
            return None
        if item.domain or item.always_scalar or name in ctx.assigned:
            return ctx.dimension(item.domain)
        if name in ctx.params and ctx.params[name].has_initial_data:
            return 0
        return None

    def symbol(self, name: str, records: bool = True) -> Optional[GdxSymbol]:
        return export_symbol(self.ctx, name, self.labels, records)
