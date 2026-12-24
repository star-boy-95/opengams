"""Moving symbols between the runtime's ExecutionContext and GDX or OGDX files."""

from __future__ import annotations

import os
from typing import Any, Iterable, Optional

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import write_gdx
from opengams.gdx.exchange import LoadItem
from opengams.gdx.model import EPS, VAR_DEFAULTS, GdxSymbol, Key, SymbolTable, is_eps
from opengams.gdx.ogdx import load_ogdx, save_ogdx
from opengams.ir import VarType
from opengams.lang.runtime import EqSymbol, ExecutionContext, ParamSymbol, SetSymbol, VarSymbol


class OgdxFile:
    """An OGDX JSON file with the interface of GdxFile."""

    def __init__(self, path: str) -> None:
        ctx = ExecutionContext()
        load_ogdx(ctx, path)
        self.symbols = SymbolTable(export_symbols(ctx, {}))
        self.uels = list(dict.fromkeys(label for s in self.symbols.values() for label in s.labels()))

    def load(self, name: str) -> GdxSymbol:
        return self.symbols[name.lower()]

    def close(self) -> None:
        pass


def store(
    ctx: ExecutionContext, name: str, symbol: GdxSymbol, records: dict[Key, Any], labels: dict[str, str], replace: bool = True
) -> None:
    """Put loaded records into a declared symbol; ``labels`` learns the spelling of new labels."""
    name = ctx.resolve_set_name(name)
    folded: dict[str, str] = {}
    for key in records:
        for label in key:
            if label not in folded:
                folded[label] = label.lower()
                labels.setdefault(folded[label], label)
    data = ((tuple([folded[label] for label in key]), value) for key, value in records.items())
    target = {"set": ctx.sets, "par": ctx.params, "var": ctx.vars, "equ": ctx.eqs}[symbol.kind][name]
    if not target.domain and symbol.dim > (symbol.kind == "set"):  # declared without domain: the data decide
        target.domain = ["*"] * symbol.dim
    if isinstance(target, SetSymbol):
        if replace:
            target.elements.clear()
            target.element_set.clear()
            target.element_descs.clear()
        for key, text in data:
            target.add(key, text)
    elif isinstance(target, ParamSymbol):
        target.is_scalar = not target.domain
        if replace:
            target.values.clear()
            target.eps_keys.clear()
        for key, value in data:
            target.set(key, value, is_eps=is_eps(value))
    else:
        if isinstance(target, EqSymbol):
            target.loaded_type = symbol.subtype
        fields = (target.level, target.marginal, target.lower, target.upper, target.scale)
        if replace:
            for values in fields:
                values.clear()
        low, up = target.default_bounds() if isinstance(target, VarSymbol) else (None, None)
        defaults = (0.0, 0.0, low, up, 1.0)
        for key, record in data:
            for values, value, default in zip(fields, record, defaults):
                if value != default or (is_eps(value) and not default):
                    values[key] = value


def check_declarable(symbol: GdxSymbol) -> None:
    if symbol.kind == "var" and symbol.subtype not in VarType._value2member_map_:
        raise OpenGAMSError(f"Variable type {symbol.subtype!r} of {symbol.name!r} is not supported")


def declare(ctx: ExecutionContext, symbol: GdxSymbol) -> None:
    """Declare a symbol that only the file knows (execute_load without a symbol list)."""
    check_declarable(symbol)
    name, domain = symbol.name.lower(), ["*"] * symbol.dim
    if symbol.kind == "set":
        ctx.sets[name] = SetSymbol(name, domain, symbol.text)
    elif symbol.kind == "par":
        ctx.params[name] = ParamSymbol(name, domain, symbol.text, is_scalar=not domain)
    elif symbol.kind == "var":
        ctx.vars[name] = VarSymbol(name, domain, VarType(symbol.subtype), symbol.text)
    elif symbol.kind == "equ":
        ctx.eqs[name] = EqSymbol(name, domain, symbol.text)


# ---------------------------------------------------------------------------
# Unloading
# ---------------------------------------------------------------------------


def export_symbol(ctx: ExecutionContext, name: str, labels: dict[str, str], records: bool = True) -> Optional[GdxSymbol]:
    """A runtime symbol with its current content; None when there is no such symbol."""
    name = name.lower()
    if name in ctx.aliases:
        return GdxSymbol(name, "alias", 1, alias_of=ctx.resolve_set_name(name))

    def spell(key: Key) -> Key:
        return tuple([labels.get(label, label) for label in key])

    if name in ctx.sets:
        elements = ctx.sets[name]
        dim = _set_dimension(ctx, elements)
        out = GdxSymbol(name, "set", dim, elements.description, _domain(ctx, elements.domain, dim))
        if records:
            texts = elements.element_descs
            out.records = {spell(key): texts.get(key, "") for key in elements.elements}
    elif name in ctx.params:
        parameter = ctx.params[name]
        dim = len(next(iter(parameter.values or parameter.eps_keys), ())) or _dimension(ctx, parameter.domain)
        out = GdxSymbol(name, "par", dim, parameter.description, _domain(ctx, parameter.domain, dim))
        if records:
            eps = parameter.eps_keys
            out.records = {spell(key): EPS if key in eps else value for key, value in parameter.values.items()}
            out.records.update((spell(key), EPS) for key in eps if key not in parameter.values)
    elif name in ctx.vars or name in ctx.eqs:
        variable = ctx.vars.get(name) or ctx.eqs[name]
        dim = _dimension(ctx, variable.domain)
        out = GdxSymbol(name, "equ", dim, variable.description, _domain(ctx, variable.domain, dim))
        if isinstance(variable, VarSymbol):
            out.kind, out.subtype = "var", variable.var_type.value
            low, up = variable.default_bounds()
        else:
            out.subtype = variable.type_letter
            low, up = {"g": (0.0, VAR_DEFAULTS["free"][3]), "l": (VAR_DEFAULTS["free"][2], 0.0),
                       "n": VAR_DEFAULTS["free"][2:4]}.get(out.subtype, (0.0, 0.0))
        if records:
            fields = (variable.level, variable.marginal, variable.lower, variable.upper, variable.scale)
            defaults = (0.0, 0.0, low, up, 1.0)
            for key in dict.fromkeys(key for values in fields for key in values):
                out.records[spell(key)] = tuple(
                    [values.get(key, default) for values, default in zip(fields, defaults)]
                )
    else:
        return None
    return out


def _dimension(ctx: ExecutionContext, domain: list[str]) -> int:
    sets = (ctx.resolve_set(name) for name in domain)
    return sum(_set_dimension(ctx, s) if s is not None else 1 for s in sets)


def _set_dimension(ctx: ExecutionContext, elements: SetSymbol) -> int:
    if elements.elements or not elements.domain:
        return elements.dim
    return _dimension(ctx, elements.domain)


def _domain(ctx: ExecutionContext, domain: list[str], dim: int) -> list[str]:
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
        if symbol.kind == "alias" and items:  # its set may not be in the file
            root = export_symbol(ctx, symbol.alias_of, labels)
            assert root is not None
            symbol = root
        symbol.name = item.source
        out.append(symbol)
    return out


def unload(
    ctx: ExecutionContext,
    path: str,
    labels: dict[str, str],
    items: Optional[list[LoadItem]] = None,
    compress: bool = False,
) -> None:
    """Write a GDX file, or OGDX JSON when the file name ends in .json."""
    if path.lower().endswith(".json"):
        if any(item.target.lower() != item.source.lower() for item in items or ()):
            raise OpenGAMSError("Symbols can only be renamed in GDX files, not in OGDX JSON")
        names = [item.target.lower() for item in items or ()]
        for name in names:
            if name not in symbol_names(ctx):
                raise OpenGAMSError(f"Cannot unload undeclared symbol {name!r}")
        save_ogdx(ctx, path, symbols=names or None)
        return
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    write_gdx(path, export_symbols(ctx, labels, items), uels=labels.values(), compress=compress)


class ContextStore:
    """What embedded code sees of the running model (the SymbolStore protocol)."""

    def __init__(self, ctx: ExecutionContext, labels: dict[str, str]) -> None:
        self.ctx = ctx
        self.labels = labels

    def names(self) -> list[str]:
        return symbol_names(self.ctx)

    def symbol(self, name: str, records: bool = True) -> Optional[GdxSymbol]:
        return export_symbol(self.ctx, name, self.labels, records)
