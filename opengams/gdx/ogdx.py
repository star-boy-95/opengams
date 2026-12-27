"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from pathlib import Path
from typing import TYPE_CHECKING, AbstractSet, Any, Callable, Iterator, Optional, Sequence, Union

from opengams.errors import OpenGAMSError
from opengams.gdx.binary import reader_acronym
from opengams.gdx.exchange import one_element
from opengams.gdx.model import ACRONYM, EPS, EQU_TYPES, MAX_DIM, NA, UNDF, domain_dimension, fold_label, is_eps, is_na
from opengams.ir import VarType
from opengams.lang.arith import acronym_number
from opengams.lang.runtime import EqSymbol, ExecutionContext, ParamSymbol, SetSymbol, VarSymbol

if TYPE_CHECKING:
    from opengams.gdx.context import OgdxFile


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


def _parse_num(val: Any, where: str, acronyms: Sequence[str], adopt: Callable[[float], float]) -> float:
    """``acronyms`` are those of the file, in lower case; ``adopt`` gives the reader's number of one."""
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
    try:
        return adopt(out) if 0.0 < out < math.inf else out
    except (OpenGAMSError, ValueError) as exc:
        raise OpenGAMSError(f"{where}: {exc}") from exc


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

    def number(value: float) -> Any:
        return _written(value, ctx.acronyms, eps_to_zero)

    def flat(domain: list[str]) -> list[str]:
        """One entry per position: the file may lack the multi-dimensional sets of the domain."""
        dim = ctx.dimension(domain)
        return domain if dim == len(domain) else ["*"] * dim

    # an alias that is asked for is written as a set of its own, as to GDX files
    aliases = {name: ctx.resolve_set(name) for name in ctx.aliases if want is not None and name in want}
    for name, sym in {**ctx.sets, **aliases}.items():
        if want is not None and name not in want:
            continue
        if sym is None:
            raise OpenGAMSError(f"{name!r} is an alias of the universe, which only GDX files can hold")
        payload["sets"][name] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "elements": [list(e) for e in sym.elements],
        }
        if any(sym.element_descs.values()):
            payload["sets"][name]["texts"] = [sym.element_descs.get(e, "") for e in sym.elements]
        if sym.singleton:
            payload["sets"][name]["singleton"] = True

    for name, sym in ctx.params.items():
        if want is not None and name not in want:
            continue
        entries = [{"key": list(k), "value": number(v)} for k, v in sym.values.items()]
        payload["parameters"][name] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "is_scalar": sym.is_scalar,
            "values": entries,
        }

    for name, sym in ctx.vars.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        payload["variables"][name] = {
            "domain": flat(sym.domain),
            "type": sym.var_type.value,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": number(sym.level[k]),
                    "marginal": number(sym.marginal[k]),
                    "lower": number(sym.lower[k]),
                    "upper": number(sym.upper[k]),
                    **({"scale": number(sym.scale[k])} if k in sym.scale else {}),
                }
                for k in _record_keys(sym)
            ],
        }

    for name, sym in ctx.eqs.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        payload["equations"][name] = {
            "domain": flat(sym.domain),
            "type": sym.type_letter,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": number(sym.level[k]),
                    "marginal": number(sym.marginal[k]),
                    # the defaults of the bounds depend on the type of the equation
                    **{field: number(getattr(sym, field)[k]) for field in ("lower", "upper", "scale") if k in getattr(sym, field)},
                }
                for k in _record_keys(sym)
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


def load_ogdx(
    ctx: ExecutionContext,
    path: str | Path,
    symbols: Optional[list[str]] = None,
    *,
    _file: Optional[OgdxFile] = None,
) -> set[str]:
    """Load sets, parameters, variables, and equations from an OGDX JSON file into an ExecutionContext.

    Returns the names of the loaded sets and parameters.
    """
    try:
        return _load(ctx, Path(path), symbols, _file)
    except OpenGAMSError as exc:
        if str(path) in str(exc):
            raise
        raise OpenGAMSError(f"OGDX file {path}: {exc}") from exc


def _load(
    ctx: ExecutionContext,
    target: Path,
    symbols: Optional[list[str]],
    _file: Optional[OgdxFile],
) -> set[str]:
    if not target.exists():
        raise OpenGAMSError(f"OGDX file not found: {target}")
    try:
        text = target.read_text(encoding="utf-8-sig")
        data = json.loads(text, object_pairs_hook=_unique,
                          parse_constant=lambda name: {"Infinity": "+INF", "-Infinity": "-INF"}.get(name, name))
        if re.search(r"\\u[dD]", text):  # half of a surrogate pair is no text, and could not be written anywhere
            json.dumps(data, ensure_ascii=False).encode()
    except (OSError, RecursionError, ValueError) as exc:
        raise OpenGAMSError(f"Invalid OGDX JSON file {target}: {exc}") from exc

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
    _require_dict(data, "root JSON value", set(), {"format", "version", "title", "acronyms", *sections})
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

    want: Optional[set[str]] = None
    if symbols is not None:
        want = set()
        for name in symbols:
            low = name.lower()
            if low not in all_available:
                raise OpenGAMSError(f"Symbol {name!r} not found in OGDX file")
            want.add(low)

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
    if _file is not None:
        ctx.acronyms = acronyms

    def adopt(value: float) -> float:
        if _file is not None:  # which learns later what the reading program declares
            _file.has_acronyms = True
            return value
        return adopted(value, acronyms, ctx.acronyms or acronyms)

    def _number(val: Any, where: str) -> float:
        return _parse_num(val, where, acronyms, adopt)

    def _parse_domain(val: Any, ctx_msg: str) -> list[str]:
        names = list(_parse_key(val, ctx_msg))
        for name in names:
            if name != "*" and not _NAME.fullmatch(name):
                raise OpenGAMSError(f"{ctx_msg}: {name!r} is not the name of a set")
        return names

    # Stage all validated symbol payloads BEFORE mutating ctx (fully transactional load)
    staged_sets: list[tuple[str, list[str], str, bool, dict[tuple[str, ...], str]]] = []
    for low, sdata_raw in sets_map.items():
        if want is not None and low not in want:
            continue
        sdata = _require_dict(sdata_raw, f"set {low!r}", {"domain", "elements"}, {"description", "texts", "singleton"})
        dom = _parse_domain(sdata["domain"], f"set {low!r}.domain")
        desc = _require_str(sdata.get("description", ""), f"set {low!r}.description")
        elems_raw = _require_list(sdata["elements"], f"set {low!r}.elements")
        elems = [_parse_key(el, f"set {low!r}.elements[{i}]") for i, el in enumerate(elems_raw)]
        if any(len(elem) > MAX_DIM for elem in elems):
            raise OpenGAMSError(f"Set {low!r} has elements with more than {MAX_DIM} index positions")
        first_at: dict[tuple[str, ...], int] = {}
        for i, elem in enumerate(elems):
            if not elem:
                raise OpenGAMSError(f"set {low!r}.elements[{i}] has no label")
            if len(elem) != len(elems[0]):
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} has {len(elem)} label(s), {elems[0]!r} has {len(elems[0])}")
            if first_at.setdefault(elem, i) != i:
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} occurs twice")
        texts = _require_list(sdata.get("texts", [""] * len(elems)), f"set {low!r}.texts")
        if len(texts) != len(elems):
            raise OpenGAMSError(f"set {low!r} has {len(elems)} elements, but {len(texts)} texts")
        singleton = sdata.get("singleton", False)
        if not isinstance(singleton, bool) or singleton and len(elems) > 1:
            raise OpenGAMSError(f"set {low!r}: singleton must be true or false, and true only with at most one element")
        elements = {elem: _require_str(text, f"set {low!r}.texts[{i}]") for i, (elem, text) in enumerate(zip(elems, texts))}
        if low in ctx.sets and ctx.sets[low].singleton:
            elements = one_element(low, elements, (), bool(ctx.options.get("strictsingleton", 1)), "option strictSingleton")
        staged_sets.append((low, dom, desc, singleton, elements))

    staged_params: list[tuple[str, list[str], str, bool, dict[tuple[str, ...], float]]] = []
    # Build a temporary set lookup including staged sets for domain validation
    staged_set_elems = {low: elems for low, *_, elems in staged_sets}
    staged_domains = {low: ctx.sets[low].domain if low in ctx.sets else dom for low, dom, *_ in staged_sets}

    def _size_and_domain(name: str) -> Optional[tuple[int, list[str]]]:
        name = ctx.resolve_set_name(name)
        if name in staged_set_elems:
            return len(next(iter(staged_set_elems[name]), ())), staged_domains[name]
        found = ctx.sets.get(name)
        return (len(found.elements[0]) if found.elements else 0, found.domain) if found else None

    sizes: dict[str, int] = {}

    def _size(name: str) -> int:
        if name not in sizes:
            domain_dimension([name], _size_and_domain, sizes)
        return sizes[name]

    def _validate_staged_key(
        kind: str,
        sym_name: str,
        eff_domain: list[str],
        key: tuple[str, ...],
        check_ctx_domain: bool,
    ) -> None:
        if not eff_domain:
            if key != ():
                raise OpenGAMSError(
                    f"Scalar {kind} {sym_name!r} cannot load indexed key {key!r}"
                )
            return
        dim = sum(map(_size, eff_domain))
        if len(key) != dim:
            raise OpenGAMSError(
                f"{kind.capitalize()} {sym_name!r} expects {dim} index(es) "
                f"for domain {eff_domain}, got {key!r}"
            )
        end = 0
        for dom_name in eff_domain:
            start, end = end, end + _size(dom_name)
            element = key[start:end]
            if dom_name == "*":
                continue
            canon_dom = ctx.resolve_set_name(dom_name)
            if canon_dom in staged_set_elems:
                if element not in staged_set_elems[canon_dom]:
                    raise OpenGAMSError(
                        f"Domain violation loading {kind} {sym_name!r}: "
                        f"element {'.'.join(element)!r} is not in set {dom_name!r}"
                    )
            elif check_ctx_domain:
                dset = ctx.resolve_set(dom_name)
                if dset is not None and element not in dset.element_set:
                    raise OpenGAMSError(
                        f"Domain violation loading {kind} {sym_name!r}: "
                        f"element {'.'.join(element)!r} is not in set {dom_name!r}"
                    )

    def _records(
        kind: str, sym_name: str, data: dict[str, Any], field: str, existing: Any, required: AbstractSet[str], optional: AbstractSet[str] = frozenset()
    ) -> Iterator[tuple[str, tuple[str, ...], dict[str, Any]]]:
        """Place, key and content of each record."""
        eff_domain = existing.domain if existing is not None else dom
        place = f"{kind} {sym_name!r}.{field}"
        seen: set[tuple[str, ...]] = set()
        for idx_r, rec_raw in enumerate(_require_list(data[field], place)):
            where = f"{place}[{idx_r}]"
            rec = _require_dict(rec_raw, where, required, optional)
            key = _parse_key(rec["key"], where)
            _validate_staged_key(kind, sym_name, eff_domain, key, existing is not None)
            if key in seen:
                raise OpenGAMSError(f"{where}: key {key!r} occurs twice")
            seen.add(key)
            yield where, key, rec

    for low, pdata_raw in params_map.items():
        if want is not None and low not in want:
            continue
        pdata = _require_dict(pdata_raw, f"parameter {low!r}", {"domain", "values"}, {"description", "is_scalar"})
        dom = _parse_domain(pdata["domain"], f"parameter {low!r}.domain")
        desc = _require_str(pdata.get("description", ""), f"parameter {low!r}.description")
        is_scalar = pdata.get("is_scalar", False)
        if not isinstance(is_scalar, bool):
            raise OpenGAMSError(f"parameter {low!r}.is_scalar must be true or false")
        values = {key: _number(rec["value"], where) for where, key, rec in _records(
            "parameter", low, pdata, "values", ctx.params.get(low), {"key", "value"})}
        staged_params.append((low, dom, desc, is_scalar, values))

    # the values of a record by the name of their attribute
    Values = list[tuple[tuple[str, ...], dict[str, float]]]
    staged_vars: list[tuple[str, list[str], VarType, str, Values]] = []
    for low, vdata_raw in vars_map.items():
        if want is not None and low not in want:
            continue
        vdata = _require_dict(vdata_raw, f"variable {low!r}", {"domain", "type", "records"}, {"description"})
        dom = _parse_domain(vdata["domain"], f"variable {low!r}.domain")
        desc = _require_str(vdata.get("description", ""), f"variable {low!r}.description")
        raw_vtype = _require_str(vdata["type"], f"variable {low!r}.type")
        try:
            vtype = VarType(raw_vtype.strip().lower())
        except ValueError as exc:
            raise OpenGAMSError(f"invalid variable type {raw_vtype!r} for {low!r}") from exc
        vrecs = [(key, {field: _number(rec[field], where) for field in rec if field != "key"}) for where, key, rec in _records(
            "variable", low, vdata, "records", ctx.vars.get(low), {"key", "level", "marginal", "lower", "upper"}, {"scale"})]
        staged_vars.append((low, dom, vtype, desc, vrecs))

    staged_eqs: list[tuple[str, list[str], str, str, Values]] = []
    for low, edata_raw in eqs_map.items():
        if want is not None and low not in want:
            continue
        edata = _require_dict(edata_raw, f"equation {low!r}", {"domain", "records"}, {"type", "description"})
        dom = _parse_domain(edata["domain"], f"equation {low!r}.domain")
        desc = _require_str(edata.get("description", ""), f"equation {low!r}.description")
        etype = edata.get("type", "")  # absent in files of OpenGAMS 0.1.2 and older
        if etype != "" and etype not in EQU_TYPES.values():
            raise OpenGAMSError(f"invalid equation type {etype!r} for {low!r}")
        erecs = [(key, {field: _number(rec[field], where) for field in rec if field != "key"}) for where, key, rec in _records(
            "equation", low, edata, "records", ctx.eqs.get(low), {"key", "level", "marginal"}, {"lower", "upper", "scale"})]
        staged_eqs.append((low, dom, desc, etype, erecs))

    # Every domain must have a size, in the file itself and together with the sets of ctx
    file_domains = {low: dom for low, dom, *_ in staged_sets}
    file_sizes: dict[str, int] = {}
    set_dims: dict[str, int] = {}
    for staged in (*staged_sets, *staged_params, *staged_vars, *staged_eqs):
        domain_dimension(staged[1], lambda name: (0, file_domains.get(name, ())), file_sizes)
        dim = domain_dimension(staged[1], _size_and_domain, sizes)
        set_dims.setdefault(staged[0], dim)  # sets come first
    for low, dom, *_, elems in staged_sets:
        dom = ctx.sets[low].domain or dom if low in ctx.sets else dom
        first = next(iter(elems), None)
        if dom and first is not None and len(first) != domain_dimension(dom, _size_and_domain, sizes):
            raise OpenGAMSError(f"set {low!r}.elements[0]: {first!r} does not fit the domain {dom}")

    tables = {"set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs, "set alias": ctx.aliases}
    for kind, staged_kind in (("set", staged_sets), ("parameter", staged_params), ("variable", staged_vars), ("equation", staged_eqs)):
        for low, *_ in staged_kind:
            other = next((name for name, table in tables.items() if name != kind and low in table), None)
            if other:
                raise OpenGAMSError(f"{low!r} is a {other} in the program, but a {kind} in the file")

    # Commit staged symbols atomically now that all validation succeeded
    ctx.acronyms = ctx.acronyms or acronyms  # like symbols, those of the file are declared in a context without any
    for low, dom, desc, singleton, elems in staged_sets:
        sym = ctx.sets.get(low)
        if sym is None:
            sym = SetSymbol(name=low, domain=dom, description=desc, singleton=singleton)
        else:
            sym.clear()
            if not sym.domain and set_dims[low] > 1:
                sym.domain = ["*"] * set_dims[low]
        for elem, text in elems.items():
            sym.add(elem, text)
        ctx.sets[low] = sym

    for low, dom, desc, is_scalar, values in staged_params:
        sym = ctx.params.get(low)
        if sym is None:
            sym = ParamSymbol(name=low, domain=dom, description=desc, is_scalar=is_scalar)
        sym.clear()
        sym.update(values.items())
        if _file is not None:
            _file.param_records[low] = values
        ctx.params[low] = sym

    for low, dom, vtype, desc, vrecs in staged_vars:
        sym = ctx.vars.get(low)
        if sym is None:
            sym = VarSymbol(name=low, domain=dom, var_type=vtype, description=desc)
        sym.clear()
        for key, fields in vrecs:
            for field, value in fields.items():
                target = getattr(sym, field)
                if field in ("level", "marginal") or not target.is_base(value):
                    target[key] = value
        ctx.vars[low] = sym

    for low, dom, desc, etype, erecs in staged_eqs:
        sym = ctx.eqs.get(low)
        if sym is None:
            sym = EqSymbol(name=low, domain=dom, description=desc)
        sym.clear()
        sym.loaded_type = etype
        for key, fields in erecs:
            for field, value in fields.items():
                getattr(sym, field)[key] = value
        ctx.eqs[low] = sym

    return {staged[0] for staged in (*staged_sets, *staged_params)}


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
        for k, v in p.values.items():
            writer.writerow([*k, cell(v)])
        return buf.getvalue()

    if name in ctx.vars:
        v = ctx.vars[name]
        v.expand(ctx.members)
        headers = list(v.domain) + ["lower", "level", "upper", "marginal"]
        writer.writerow(headers)
        for k in _record_keys(v):
            lo, up = v.effective_bounds(k)
            writer.writerow([*k, *map(cell, (lo, v.level[k], up, v.marginal[k]))])
        return buf.getvalue()

    if name in ctx.eqs:
        e = ctx.eqs[name]
        e.expand(ctx.members)
        headers = list(e.domain) + ["level", "marginal"]
        writer.writerow(headers)
        for k in sorted(set(e.level) | set(e.marginal)):
            writer.writerow([*k, *map(cell, (e.level[k], e.marginal[k]))])
        return buf.getvalue()

    raise OpenGAMSError(f"Unknown symbol {symbol_name!r} for CSV export")
