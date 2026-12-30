"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import AbstractSet, Any, Callable, Iterable, Optional, Sequence, Union

from opengams.errors import OpenGAMSError, naming
from opengams.gdx.binary import reader_acronym
from opengams.gdx.exchange import KIND_NAMES, LoadItem, select
from opengams.gdx.model import (
    ACRONYM, EPS, EQU_TYPES, MAX_DIM, NA, UNDF, GdxSymbol, domain_dimension, equation_bounds, fold_label, is_eps, is_na,
)
from opengams.ir import VarType
from opengams.lang.arith import acronym_number
from opengams.lang.context import ExecutionContext
from opengams.lang.storage import EqSymbol, VarSymbol


_NAME = re.compile(r"[^\W\d]\w*")  # what the language accepts, or some files it writes could not be read
_SPECIAL = {"NA": NA, "UNDF": UNDF, "EPS": EPS, "+INF": math.inf, "INF": math.inf, "-INF": -math.inf}


def _written(val: float, acronyms: Sequence[str], eps_to_zero: bool = False) -> Any:
    """A number, or the name of a special value or acronym."""
    if -ACRONYM < val < ACRONYM:
        return val if val else "EPS" if is_eps(val) and not eps_to_zero else 0.0
    if val != val:
        return "NA" if is_na(val) else "UNDF"
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    if val < 0:
        return val
    number = acronym_number(val)
    if number > len(acronyms) or val != ACRONYM * number:
        raise OpenGAMSError(f"{val!r} is in the range OGDX reserves for acronyms")
    if acronyms[number - 1].upper() in _SPECIAL:
        raise OpenGAMSError(f"OGDX files cannot hold the acronym {acronyms[number - 1]!r}, which has the name of a special value")
    return acronyms[number - 1]


def _parse_num(val: Any, where: str, acronyms: Sequence[str]) -> float:
    """``acronyms`` are those of the file, in lower case."""
    if val is None:  # how OpenGAMS 0.4.1 and older wrote both NA and UNDF
        return NA
    if isinstance(val, bool):
        raise OpenGAMSError(f"{where}: invalid non-numeric OGDX value: {val!r}")
    if isinstance(val, str):
        up = val.strip().upper()
        if up in _SPECIAL:
            return _SPECIAL[up]
        if val.strip().lower() in acronyms:
            val = ACRONYM * (acronyms.index(val.strip().lower()) + 1)
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise OpenGAMSError(f"{where}: invalid non-numeric OGDX value: {str(val)[:80]!r}") from exc
    if math.isnan(out):
        raise OpenGAMSError(f"{where}: invalid NaN OGDX value: {val!r}")
    if -ACRONYM < out < ACRONYM:
        return out + 0.0  # a written -0.0 is zero, not EPS
    if math.isinf(out) and not (isinstance(val, str) and "INF" in up):
        raise OpenGAMSError(f"{where}: number too large (infinity is written as \"+INF\")")
    return out


def adopted(value: float, names: Sequence[str], reader: Sequence[str]) -> float:
    """The reader's number of the acronym ``value``; ``names`` are those of the file.

    OpenGAMS 0.4.1 and older wrote no names: assume that the reader declares the same acronyms in the same order.
    """
    try:
        return reader_acronym(value, dict(enumerate(names or reader, 1)), reader)
    except (OpenGAMSError, ValueError) as exc:
        hint = "" if names else (f"; it stands for {value!r}, and OGDX files of OpenGAMS 0.4.1 and older do not tell acronyms from "
                                 "numbers of 1e301 and more")
        raise OpenGAMSError(f"{exc}{hint}") from exc


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) < len(pairs):
        for name, _ in pairs:
            if out.pop(name, pairs) is pairs:
                raise OpenGAMSError(f"{name!r} is given twice in one object")
    return out


def _record_keys(sym: Union[VarSymbol, EqSymbol]) -> list[tuple[str, ...]]:
    """All keys with a level, a marginal, an explicit bound or a scale."""
    return sorted(set().union(*sym.fields()))


def context_to_ogdx_dict(
    ctx: ExecutionContext,
    symbols: Optional[list[str]] = None,
    *,
    eps_to_zero: bool = False,
) -> dict[str, Any]:
    """Serialize an ExecutionContext into a 100% load_ogdx-compatible OGDX dictionary."""
    want = {s.lower() for s in symbols} if symbols is not None else None

    payload: dict[str, Any] = {
        "format": "ogdx",
        "version": "1.0",
        "title": ctx.title,
        "sets": {},
        "parameters": {},
        "variables": {},
        "equations": {},
    }

    if ctx.acronyms:
        payload["acronyms"] = [name for name in ctx.acronyms if name.upper() not in _SPECIAL]

    # Sets do not always tell their order. What load_ogdx took from a file without it keeps the order that it has
    labels = ctx.file_labels(symbols or ()) if ctx.labels else {}
    if labels:
        payload["labels"] = list({low.rstrip(): label.rstrip() for low, label in labels.items()}.values())
    rank = {label: n for n, label in enumerate(labels)}

    def ordered(keys: Iterable[tuple[str, ...]]) -> list[tuple[str, ...]]:
        """In the order of the labels, as in GDX files."""
        return sorted(keys, key=lambda key: [rank.get(label, len(rank)) for label in key])

    def number(value: float) -> Any:
        return _written(value, ctx.acronyms, eps_to_zero)

    def spelled(name: str) -> str:
        return ctx.names.get(name, name)

    def flat(domain: list[str]) -> list[str]:
        """One entry per position: the file may lack the multi-dimensional sets of the domain."""
        dim = ctx.dimension(domain)
        return list(map(spelled, domain)) if dim == len(domain) else ["*"] * dim

    # an alias that is asked for is written as a set of its own, as to GDX files
    aliases = {name: ctx.resolve_set(name) for name in ctx.aliases if want is not None and name in want}
    for name, sym in {**ctx.sets, **aliases}.items():
        if want is not None and name not in want:
            continue
        if sym is None:
            raise OpenGAMSError(f"{name!r} is an alias of the universe, which only GDX files can hold")
        elements = ordered(sym.elements)
        entry = payload["sets"][spelled(name)] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "elements": list(map(list, ctx.spell_all(elements))),
        }
        if any(sym.element_descs.values()):
            entry["texts"] = [sym.element_descs.get(e, "") for e in elements]
        if sym.singleton:
            entry["singleton"] = True

    for name, sym in ctx.params.items():
        if want is not None and name not in want:
            continue
        keys = ordered(sym.values)
        entries = [{"key": list(shown), "value": number(sym.values[k])} for k, shown in zip(keys, ctx.spell_all(keys))]
        payload["parameters"][spelled(name)] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "is_scalar": sym.is_scalar,
            "values": entries,
        }

    for name, sym in ctx.vars.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        payload["variables"][spelled(name)] = {
            "domain": flat(sym.domain),
            "type": sym.var_type.value,
            "description": sym.description,
            "records": [
                {
                    "key": list(ctx.spell(k)),
                    "level": number(sym.level[k]),
                    "marginal": number(sym.marginal[k]),
                    "lower": number(sym.lower[k]),
                    "upper": number(sym.upper[k]),
                    **({"scale": number(sym.scale[k])} if k in sym.scale else {}),
                }
                for k in ordered(_record_keys(sym))
            ],
        }

    for name, sym in ctx.eqs.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        payload["equations"][spelled(name)] = {
            "domain": flat(sym.domain),
            "type": sym.type_letter,
            "description": sym.description,
            "records": [
                {
                    "key": list(ctx.spell(k)),
                    "level": number(sym.level[k]),
                    "marginal": number(sym.marginal[k]),
                    # the defaults of the bounds depend on the type of the equation
                    **{field: number(getattr(sym, field)[k]) for field in ("lower", "upper", "scale") if k in getattr(sym, field)},
                }
                for k in ordered(_record_keys(sym))
            ],
        }

    return payload


def save_ogdx(
    ctx: ExecutionContext,
    path: str | Path,
    symbols: Optional[list[str]] = None,
    *,
    eps_to_zero: bool = False,
) -> Path:
    """Save sets, parameters, variables, and equations from ctx into an OGDX JSON file."""
    target = Path(path)
    payload = context_to_ogdx_dict(ctx, symbols=symbols, eps_to_zero=eps_to_zero)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def load_ogdx(ctx: ExecutionContext, path: str | Path, symbols: Optional[list[str]] = None) -> set[str]:
    """Load sets, parameters, variables, and equations from an OGDX JSON file into an ExecutionContext.

    The rules are those of ``execute_loaddc``, but the order of the file stays, and symbols that ``ctx`` does not
    have are declared as in the file, and so are its acronyms if ``ctx`` has none. Returns the names of the loaded
    sets and parameters.
    """
    from opengams.gdx.context import OgdxFile, declare
    from opengams.lang.runtime import GAMSRuntime

    with naming(str(path)):
        file = OgdxFile(str(path))
        # New symbols go into a copy first: a load that fails changes nothing
        trial = replace(ctx, sets={**ctx.sets}, params={**ctx.params}, vars={**ctx.vars}, eqs={**ctx.eqs},
                        acronyms=ctx.acronyms or file.names, labels={**ctx.labels})
        file.acronyms = trial.acronyms
        runtime = GAMSRuntime()
        runtime.ctx = trial
        names = list(dict.fromkeys(map(str.lower, file.symbols if symbols is None else symbols)))
        if missing := [name for name in names if name not in file.symbols]:
            raise OpenGAMSError(f"Symbol {missing[0]!r} is not in the file")
        for name in trial.acronyms if not ctx.acronyms else ():
            runtime.check_free(name, "acronym")
        loaded = [file.symbols[name] for name in names]
        new = runtime.undeclared(loaded)
        for symbol in new:
            declare(trial, symbol, file.domains[symbol.name])
        sizes = {symbol.name: (symbol.dim, None) for symbol in loaded if symbol.kind == "set"}  # their elements are checked below
        for symbol in new:
            domain = file.domains[symbol.name]
            if domain and trial.dimension(domain, sizes) != symbol.dim or runtime.in_domain(symbol, symbol.name, False, sizes)[1]:
                declare(trial, symbol)  # the program has another set of this name
        if file.labels:
            used = {label for symbol in loaded for label in symbol.labels()}
            for label in file.uels:
                if label in used:
                    trial.labels.setdefault(label, label)
        runtime.store_all([LoadItem(name, name) for name in names],
                          lambda item, kind, dim: (select(file, item, kind, dim), True, True), "load_ogdx", exact=True)
        if file.labels:  # older files do not tell the order of the labels
            ctx.labels.update(trial.labels)
        ctx.sets.update(trial.sets)
        ctx.params.update(trial.params)
        ctx.vars.update(trial.vars)
        ctx.eqs.update(trial.eqs)
        ctx.acronyms = trial.acronyms
    return {symbol.name for symbol in loaded if symbol.kind in ("set", "par")}


def read_ogdx(path: Path) -> tuple[list[GdxSymbol], dict[str, list[str]], list[str], list[str]]:
    """The symbols of an OGDX file, their domains (with multi-dimensional sets), the acronyms and the labels in their order."""
    try:
        return _read(path)
    except OpenGAMSError as exc:
        raise OpenGAMSError(f"OGDX file {path}: {exc}") from exc


def _read(target: Path) -> tuple[list[GdxSymbol], dict[str, list[str]], list[str], list[str]]:
    if not target.exists():
        raise OpenGAMSError("file not found")
    try:
        text = target.read_text(encoding="utf-8-sig")
        data = json.loads(text, object_pairs_hook=_unique,
                          parse_constant=lambda name: {"Infinity": "+INF", "-Infinity": "-INF"}.get(name, name))
        if re.search(r"\\u[dD]", text):  # half of a surrogate pair is no text, and could not be written anywhere
            json.dumps(data, ensure_ascii=False).encode()
    except (OSError, RecursionError, ValueError) as exc:
        raise OpenGAMSError(f"invalid JSON: {exc}") from exc

    def _require_dict(val: Any, ctx_msg: str, required: AbstractSet[str], optional: AbstractSet[str]) -> dict[str, Any]:
        if not isinstance(val, dict):
            raise OpenGAMSError(f"{ctx_msg} must be an object")
        if val.keys() != required:
            if missing := required - val.keys():
                raise OpenGAMSError(f"{ctx_msg} has no {min(missing)!r}")
            if unknown := val.keys() - required - optional:
                raise OpenGAMSError(f"{ctx_msg} has an unknown entry {min(unknown)!r}")
        return val

    sections = ("sets", "parameters", "variables", "equations")
    _require_dict(data, "root JSON value", set(), {"format", "version", "title", "acronyms", "labels", *sections})
    if not isinstance(data.get("title", ""), str):
        raise OpenGAMSError("title must be a string")
    if data.get("format", "ogdx") != "ogdx" or not re.fullmatch(r"1(\.\d+)?", str(data.get("version", "1"))):
        raise OpenGAMSError(f"format {data.get('format')!r}, version {data.get('version')!r} is not supported (only ogdx 1.x)")
    all_available: set[str] = set()
    maps: list[dict[str, Any]] = []
    for sec in sections:
        maps.append({})
        section = data.get(sec, {})
        if not isinstance(section, dict):
            raise OpenGAMSError(f"{sec!r} must be an object")
        for name, content in section.items():
            low = name.lower()
            if not _NAME.fullmatch(name):
                raise OpenGAMSError(f"{name!r} in {sec!r} is not a symbol name")
            if low in all_available:
                raise OpenGAMSError(f"symbol {name!r} is given twice")
            all_available.add(low)
            maps[-1][low] = content
    sets_map, params_map, vars_map, eqs_map = maps

    def _require_list(val: Any, ctx_msg: str) -> list[Any]:
        if not isinstance(val, list):
            raise OpenGAMSError(f"{ctx_msg} must be a list")
        return val

    def _require_str(val: Any, ctx_msg: str) -> str:
        if not isinstance(val, str):
            raise OpenGAMSError(f"{ctx_msg} must be a string")
        return val

    def _parse_key(val: Any, ctx_msg: str) -> tuple[str, ...]:
        raw_k = _require_list(val, ctx_msg)
        for x in raw_k:
            if type(x) is not str and type(x) is not int:
                raise OpenGAMSError(f"{ctx_msg}: {str(x)[:80]!r} is not a label")
        return tuple([fold_label(x.rstrip()) if type(x) is str else str(x) for x in raw_k])  # as labels in a program

    acronyms = [_require_str(name, "acronyms").lower() for name in _require_list(data.get("acronyms", []), "acronyms")]
    if len({*acronyms, *map(str.lower, _SPECIAL)}) < len(acronyms) + len(_SPECIAL) or not all(map(_NAME.fullmatch, acronyms)):
        raise OpenGAMSError("acronyms must be different names, and not those of special values")
    def _parse_domain(val: Any, ctx_msg: str) -> list[str]:
        names = list(_parse_key(val, ctx_msg))
        for name in names:
            if name != "*" and not _NAME.fullmatch(name):
                raise OpenGAMSError(f"{ctx_msg}: {name!r} is not the name of a set")
        return names

    out: list[GdxSymbol] = []
    domains: dict[str, list[str]] = {}
    sizes: dict[str, int] = {}
    sets: dict[str, dict[tuple[str, ...], str]] = {}

    def _add(kind: str, low: str, data: dict[str, Any], records: dict[tuple[str, ...], Any], subtype: str = "") -> None:
        what, dom = KIND_NAMES[kind], domains[low]
        dim = domain_dimension(dom, lambda name: (len(next(iter(sets[name]), ())), domains[name]) if name in sets else None, sizes)
        if kind == "set" and records:
            dim = len(next(iter(records)))
        desc = _require_str(data.get("description", ""), f"{what} {low!r}.description")
        out.append(GdxSymbol(low, kind, dim or int(kind == "set"), desc, dom if len(dom) == dim else ["*"] * dim, subtype, records))

    for low, sdata_raw in sets_map.items():
        sdata = _require_dict(sdata_raw, f"set {low!r}", {"domain", "elements"}, {"description", "texts", "singleton"})
        domains[low] = _parse_domain(sdata["domain"], f"set {low!r}.domain")
        elems_raw = _require_list(sdata["elements"], f"set {low!r}.elements")
        elems = [_parse_key(el, f"set {low!r}.elements[{i}]") for i, el in enumerate(elems_raw)]
        if any(len(elem) > MAX_DIM for elem in elems):
            raise OpenGAMSError(f"Set {low!r} has elements with more than {MAX_DIM} index positions")
        texts = _require_list(sdata.get("texts", [""] * len(elems)), f"set {low!r}.texts")
        if len(texts) != len(elems):
            raise OpenGAMSError(f"set {low!r} has {len(elems)} elements, but {len(texts)} texts")
        sets[low] = {}
        for i, (elem, text) in enumerate(zip(elems, texts)):
            if not elem:
                raise OpenGAMSError(f"set {low!r}.elements[{i}] has no label")
            if len(elem) != len(elems[0]):
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} has {len(elem)} label(s), {elems[0]!r} has {len(elems[0])}")
            if elem in sets[low]:
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} occurs twice")
            sets[low][elem] = _require_str(text, f"set {low!r}.texts[{i}]")
        singleton = sdata.get("singleton", False)
        if not isinstance(singleton, bool) or singleton and len(elems) > 1:
            raise OpenGAMSError(f"set {low!r}: singleton must be true or false, and true only with at most one element")

    for low, elements in sets.items():
        _add("set", low, sets_map[low], elements, "singleton" if sets_map[low].get("singleton") else "")
        dim = sum(map(sizes.__getitem__, domains[low]))
        if dim and elements and out[-1].dim != dim:
            raise OpenGAMSError(f"set {low!r}.elements[0]: {next(iter(elements))!r} does not fit the domain {domains[low]}")

    def _records(kind: str, low: str, data: dict[str, Any], field: str, required: AbstractSet[str], optional: AbstractSet[str],
                 value: Callable[[dict[str, float]], Any], subtype: str = "") -> None:
        dom = domains[low] = _parse_domain(data["domain"], f"{KIND_NAMES[kind]} {low!r}.domain")
        records: dict[tuple[str, ...], Any] = {}
        _add(kind, low, data, records, subtype)
        place = f"{KIND_NAMES[kind]} {low!r}.{field}"
        for idx_r, rec_raw in enumerate(_require_list(data[field], place)):
            where = f"{place}[{idx_r}]"
            rec = _require_dict(rec_raw, where, required, optional)
            key = _parse_key(rec["key"], where)
            if len(key) != out[-1].dim:
                raise OpenGAMSError(f"{where} expects {out[-1].dim} index(es) for domain {dom}, got {key!r}")
            if key in records:
                raise OpenGAMSError(f"{where}: key {key!r} occurs twice")
            records[key] = value({name: _parse_num(number, where, acronyms) for name, number in rec.items() if name != "key"})

    for low, pdata_raw in params_map.items():
        pdata = _require_dict(pdata_raw, f"parameter {low!r}", {"domain", "values"}, {"description", "is_scalar"})
        if not isinstance(pdata.get("is_scalar", False), bool):
            raise OpenGAMSError(f"parameter {low!r}.is_scalar must be true or false")
        _records("par", low, pdata, "values", {"key", "value"}, set(), lambda rec: rec["value"])

    for low, vdata_raw in vars_map.items():
        vdata = _require_dict(vdata_raw, f"variable {low!r}", {"domain", "type", "records"}, {"description"})
        vtype = _require_str(vdata["type"], f"variable {low!r}.type").strip().lower()
        if vtype not in VarType._value2member_map_:
            raise OpenGAMSError(f"invalid variable type {vdata['type']!r} for {low!r}")
        _records("var", low, vdata, "records", {"key", "level", "marginal", "lower", "upper"}, {"scale"}, lambda rec: (
            rec["level"], rec["marginal"], rec["lower"], rec["upper"], rec.get("scale", 1.0)), vtype)

    for low, edata_raw in eqs_map.items():
        edata = _require_dict(edata_raw, f"equation {low!r}", {"domain", "records"}, {"type", "description"})
        etype = edata.get("type", "")  # absent in files of OpenGAMS 0.1.2 and older
        if etype != "" and etype not in EQU_TYPES.values():
            raise OpenGAMSError(f"invalid equation type {etype!r} for {low!r}")
        bounds = equation_bounds(etype)
        _records("equ", low, edata, "records", {"key", "level", "marginal"}, {"lower", "upper", "scale"}, lambda rec: (
            rec["level"], rec["marginal"], rec.get("lower", bounds[0]), rec.get("upper", bounds[1]), rec.get("scale", 1.0)), etype or "e")
        given = set().union(*edata["records"])
        out[-1].absent = [n for n, name in enumerate(("lower", "upper", "scale"), 2) if name not in given]

    labels = _parse_key(data.get("labels", []), "labels")
    if len(set(labels)) < len(labels):
        raise OpenGAMSError(f"labels: {Counter(labels).most_common(1)[0][0]!r} occurs twice")
    return out, domains, acronyms, list(labels)


def export_symbol_csv(ctx: ExecutionContext, symbol_name: str) -> str:
    """Export a parameter, variable, or equation from ctx to CSV text."""
    name = symbol_name.lower()
    buf = io.StringIO()
    writer = csv.writer(buf)

    def cell(value: float) -> Any:
        return value if math.isinf(value) else _written(value, ctx.acronyms)

    if name in ctx.params:
        p = ctx.params[name]
        headers = list(p.domain) + ["value"]
        writer.writerow(headers)
        keys = ctx.in_order(p.values)
        for k, shown in zip(keys, ctx.spell_all(keys)):
            writer.writerow([*shown, cell(p.values[k])])
        return buf.getvalue()

    if name in ctx.vars:
        v = ctx.vars[name]
        v.expand(ctx.members)
        headers = list(v.domain) + ["lower", "level", "upper", "marginal"]
        writer.writerow(headers)
        for k in ctx.in_order(_record_keys(v)):
            lo, up = v.effective_bounds(k)
            writer.writerow([*ctx.spell(k), *map(cell, (lo, v.level[k], up, v.marginal[k]))])
        return buf.getvalue()

    if name in ctx.eqs:
        e = ctx.eqs[name]
        e.expand(ctx.members)
        headers = list(e.domain) + ["level", "marginal"]
        writer.writerow(headers)
        for k in ctx.in_order(sorted({*e.level, *e.marginal})):
            writer.writerow([*ctx.spell(k), *map(cell, (e.level[k], e.marginal[k]))])
        return buf.getvalue()

    raise OpenGAMSError(f"Unknown symbol {symbol_name!r} for CSV export")
