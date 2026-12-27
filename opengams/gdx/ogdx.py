"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from pathlib import Path
from typing import AbstractSet, Any, Iterator, Optional

from opengams.errors import OpenGAMSError
from opengams.gdx.model import EPS, EQU_TYPES, MAX_DIM, domain_dimension, is_eps
from opengams.ir import VarType
from opengams.lang.runtime import EqSymbol, ExecutionContext, ParamSymbol, SetSymbol, VarSymbol


_NAME = re.compile(r"[^\W\d]\w*")


def _clean_num(val: float) -> Any:
    if math.isnan(val):
        return None
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    return 0.0 if val == 0.0 else val


def _parse_num(val: Any, where: str) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise OpenGAMSError(f"{where}: invalid non-numeric OGDX value: {val!r}")
    if isinstance(val, str):
        up = val.strip().upper()
        if up in ("+INF", "INF"):
            return float("inf")
        if up == "-INF":
            return float("-inf")
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise OpenGAMSError(f"{where}: invalid non-numeric OGDX value: {str(val)[:80]!r}") from exc
    if math.isnan(out):
        raise OpenGAMSError(f"{where}: invalid NaN OGDX value: {val!r}")
    if math.isinf(out) and not (isinstance(val, str) and "INF" in up):
        raise OpenGAMSError(f"{where}: number too large (infinity is written as \"+INF\")")
    return out


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) < len(pairs):
        names = [name for name, _ in pairs]
        raise OpenGAMSError(f"{next(name for name in names if names.count(name) > 1)!r} is given twice in one object")
    return out


def _var_record_keys(sym: VarSymbol) -> list[tuple[str, ...]]:
    """Collect all variable keys across levels, marginals, and explicit bounds."""
    keys = (
        set(sym.level.keys())
        | set(sym.marginal.keys())
        | set(sym.lower.keys())
        | set(sym.upper.keys())
    )
    fixed_map = getattr(sym, "fixed", None)
    if fixed_map:
        keys |= set(fixed_map.keys())
    return sorted(keys)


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

    def flat(domain: list[str]) -> list[str]:
        """One entry per position: the file may lack the multi-dimensional sets of the domain."""
        dim = ctx.dimension(domain)
        return domain if dim == len(domain) else ["*"] * dim

    for name, sym in ctx.sets.items():
        if want is not None and name not in want:
            continue
        payload["sets"][name] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "elements": [list(e) for e in sym.elements],
        }

    for name, sym in ctx.params.items():
        if want is not None and name not in want:
            continue
        entries = [
            {
                "key": list(k),
                "value": 0.0 if (eps_to_zero and is_eps(v)) else (_clean_num(v) if v else "EPS"),
            }
            for k, v in sym.values.items()
        ]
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
        keys = _var_record_keys(sym)
        payload["variables"][name] = {
            "domain": flat(sym.domain),
            "type": sym.var_type.value,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": _clean_num(sym.level.get(k, 0.0)),
                    "marginal": _clean_num(sym.marginal.get(k, 0.0)),
                    "lower": _clean_num(sym.effective_bounds(k)[0]),
                    "upper": _clean_num(sym.effective_bounds(k)[1]),
                }
                for k in keys
            ],
        }

    for name, sym in ctx.eqs.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        keys = sorted(set(sym.level.keys()) | set(sym.marginal.keys()))
        payload["equations"][name] = {
            "domain": flat(sym.domain),
            "type": sym.type_letter,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": _clean_num(sym.level.get(k, 0.0)),
                    "marginal": _clean_num(sym.marginal.get(k, 0.0)),
                }
                for k in keys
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
    _param_records: Optional[dict[str, dict[tuple[str, ...], float]]] = None,
) -> set[str]:
    """Load sets, parameters, variables, and equations from an OGDX JSON file into an ExecutionContext.

    Returns the names of the loaded sets and parameters.
    """
    try:
        return _load(ctx, Path(path), symbols, _param_records)
    except OpenGAMSError as exc:
        if str(path) in str(exc):
            raise
        raise OpenGAMSError(f"OGDX file {path}: {exc}") from exc


def _load(
    ctx: ExecutionContext,
    target: Path,
    symbols: Optional[list[str]],
    _param_records: Optional[dict[str, dict[tuple[str, ...], float]]],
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

    def _require_dict(val: Any, ctx_msg: str, known: AbstractSet[str]) -> dict[str, Any]:
        if not isinstance(val, dict):
            raise OpenGAMSError(f"{ctx_msg} must be an object")
        if not val.keys() <= known:
            raise OpenGAMSError(f"{ctx_msg} has an unknown entry {min(val.keys() - known)!r}")
        return val

    sections = ("sets", "parameters", "variables", "equations")
    _require_dict(data, "root JSON value", {"format", "version", "title", *sections})
    if data.get("format", "ogdx") != "ogdx" or str(data.get("version", "1")).split(".")[0] != "1":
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
        return tuple([str(x).lower() for x in raw_k])

    def _parse_domain(val: Any, ctx_msg: str) -> list[str]:
        names = list(_parse_key(val, ctx_msg))
        for name in names:
            if name != "*" and not _NAME.fullmatch(name):
                raise OpenGAMSError(f"{ctx_msg}: {name!r} is not the name of a set")
        return names

    # Stage all validated symbol payloads BEFORE mutating ctx (fully transactional load)
    staged_sets: list[tuple[str, list[str], str, list[tuple[str, ...]]]] = []
    for low, sdata_raw in sets_map.items():
        if want is not None and low not in want:
            continue
        sdata = _require_dict(sdata_raw, f"set {low!r}", {"domain", "description", "elements"})
        dom = _parse_domain(sdata.get("domain", []), f"set {low!r}.domain")
        desc = _require_str(sdata.get("description", ""), f"set {low!r}.description")
        elems_raw = _require_list(sdata.get("elements", []), f"set {low!r}.elements")
        elems = [_parse_key(el, f"set {low!r}.elements[{i}]") for i, el in enumerate(elems_raw)]
        if any(len(elem) > MAX_DIM for elem in elems):
            raise OpenGAMSError(f"Set {low!r} has elements with more than {MAX_DIM} index positions")
        first_at: dict[tuple[str, ...], int] = {}
        for i, elem in enumerate(elems):
            if len(elem) != len(elems[0]):
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} has {len(elem)} label(s), {elems[0]!r} has {len(elems[0])}")
            if first_at.setdefault(elem, i) != i:
                raise OpenGAMSError(f"set {low!r}.elements[{i}]: {elem!r} occurs twice")
        staged_sets.append((low, dom, desc, elems))

    staged_params: list[tuple[str, list[str], str, bool, list[tuple[tuple[str, ...], bool, Optional[float]]]]] = []
    # Build a temporary set lookup including staged sets for domain validation
    staged_set_elems = {low: set(elems) for low, _, _, elems in staged_sets}
    staged_domains = {low: ctx.sets[low].domain if low in ctx.sets else dom for low, dom, _, _ in staged_sets}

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
        kind: str, sym_name: str, data: dict[str, Any], field: str, existing: Any, *fields: str
    ) -> Iterator[tuple[str, tuple[str, ...], dict[str, Any]]]:
        """Place, key and content of each record."""
        eff_domain = existing.domain if existing is not None else dom
        place, known = f"{kind} {sym_name!r}.{field}", {"key", *fields}
        seen: set[tuple[str, ...]] = set()
        for idx_r, rec_raw in enumerate(_require_list(data.get(field, []), place)):
            where = f"{place}[{idx_r}]"
            rec = _require_dict(rec_raw, where, known)
            key = _parse_key(rec.get("key", []), where)
            _validate_staged_key(kind, sym_name, eff_domain, key, existing is not None)
            if key in seen:
                raise OpenGAMSError(f"{where}: key {key!r} occurs twice")
            seen.add(key)
            yield where, key, rec

    for low, pdata_raw in params_map.items():
        if want is not None and low not in want:
            continue
        pdata = _require_dict(pdata_raw, f"parameter {low!r}", {"domain", "description", "is_scalar", "values"})
        dom = _parse_domain(pdata.get("domain", []), f"parameter {low!r}.domain")
        desc = _require_str(pdata.get("description", ""), f"parameter {low!r}.description")
        is_scalar = pdata.get("is_scalar", False)
        if not isinstance(is_scalar, bool):
            raise OpenGAMSError(f"parameter {low!r}.is_scalar must be true or false")
        parsed_entries: list[tuple[tuple[str, ...], bool, Optional[float]]] = []
        for where, key, rec in _records("parameter", low, pdata, "values", ctx.params.get(low), "value", "eps"):
            raw_val, eps = rec.get("value"), rec.get("eps", False)
            if not isinstance(eps, bool) or not eps and "value" not in rec:
                raise OpenGAMSError(f"{where} needs a value")
            if eps or isinstance(raw_val, str) and raw_val.strip().upper() == "EPS":
                parsed_entries.append((key, True, None))
            else:
                parsed_entries.append((key, False, _parse_num(raw_val, where)))
        staged_params.append((low, dom, desc, is_scalar, parsed_entries))

    staged_vars: list[
        tuple[
            str,
            list[str],
            VarType,
            str,
            list[tuple[tuple[str, ...], Optional[float], Optional[float], Optional[float], Optional[float]]],
        ]
    ] = []
    for low, vdata_raw in vars_map.items():
        if want is not None and low not in want:
            continue
        vdata = _require_dict(vdata_raw, f"variable {low!r}", {"domain", "type", "description", "records"})
        dom = _parse_domain(vdata.get("domain", []), f"variable {low!r}.domain")
        desc = _require_str(vdata.get("description", ""), f"variable {low!r}.description")
        raw_vtype = _require_str(vdata.get("type", "free"), f"variable {low!r}.type")
        try:
            vtype = VarType(raw_vtype.strip().lower())
        except ValueError as exc:
            raise OpenGAMSError(f"invalid variable type {raw_vtype!r} for {low!r}") from exc
        parsed_vrecs: list[
            tuple[tuple[str, ...], Optional[float], Optional[float], Optional[float], Optional[float]]
        ] = []
        fields = ("level", "marginal", "lower", "upper")
        for where, key, rec in _records("variable", low, vdata, "records", ctx.vars.get(low), *fields):
            lvl, mrg, lo, up = [_parse_num(rec.get(name), where) for name in fields]
            parsed_vrecs.append((key, lvl, mrg, lo, up))
        staged_vars.append((low, dom, vtype, desc, parsed_vrecs))

    staged_eqs: list[
        tuple[str, list[str], str, str, list[tuple[tuple[str, ...], Optional[float], Optional[float]]]]
    ] = []
    for low, edata_raw in eqs_map.items():
        if want is not None and low not in want:
            continue
        edata = _require_dict(edata_raw, f"equation {low!r}", {"domain", "type", "description", "records"})
        dom = _parse_domain(edata.get("domain", []), f"equation {low!r}.domain")
        desc = _require_str(edata.get("description", ""), f"equation {low!r}.description")
        etype = edata.get("type", "")  # absent in files of OpenGAMS 0.1.2 and older
        if etype != "" and etype not in EQU_TYPES.values():
            raise OpenGAMSError(f"invalid equation type {etype!r} for {low!r}")
        parsed_erecs: list[tuple[tuple[str, ...], Optional[float], Optional[float]]] = []
        for where, key, rec in _records("equation", low, edata, "records", ctx.eqs.get(low), "level", "marginal"):
            parsed_erecs.append((key, _parse_num(rec.get("level"), where), _parse_num(rec.get("marginal"), where)))
        staged_eqs.append((low, dom, desc, etype, parsed_erecs))

    # Every domain must have a size, in the file itself and together with the sets of ctx
    file_domains = {low: dom for low, dom, _, _ in staged_sets}
    file_sizes: dict[str, int] = {}
    set_dims: dict[str, int] = {}
    for staged in (*staged_sets, *staged_params, *staged_vars, *staged_eqs):
        domain_dimension(staged[1], lambda name: (0, file_domains.get(name, ())), file_sizes)
        dim = domain_dimension(staged[1], _size_and_domain, sizes)
        set_dims.setdefault(staged[0], dim)  # sets come first
    for low, dom, _, elems in staged_sets:
        dom = ctx.sets[low].domain or dom if low in ctx.sets else dom
        if dom and elems and len(elems[0]) != domain_dimension(dom, _size_and_domain, sizes):
            raise OpenGAMSError(f"set {low!r}.elements[0]: {elems[0]!r} does not fit the domain {dom}")

    # Commit staged symbols atomically now that all validation succeeded
    for low, dom, desc, elems in staged_sets:
        sym = ctx.sets.get(low)
        if sym is None:
            sym = SetSymbol(name=low, domain=dom, description=desc)
        else:
            sym.clear()
            if not sym.domain and set_dims[low] > 1:
                sym.domain = ["*"] * set_dims[low]
        for elem in elems:
            sym.add(elem)
        ctx.sets[low] = sym

    for low, dom, desc, is_scalar, parsed_entries in staged_params:
        sym = ctx.params.get(low)
        if sym is None:
            sym = ParamSymbol(name=low, domain=dom, description=desc, is_scalar=is_scalar)
        sym.clear()
        raw_recs: dict[tuple[str, ...], float] = {}
        for key, is_eps_flag, val in parsed_entries:
            if is_eps_flag:
                sym.set(key, 0.0, True)
                raw_recs[key] = EPS
            elif val is not None:
                sym.set(key, val, False)
                raw_recs[key] = float(val) + 0.0
        if _param_records is not None:
            _param_records[low] = raw_recs
        ctx.params[low] = sym

    for low, dom, vtype, desc, parsed_vrecs in staged_vars:
        sym = ctx.vars.get(low)
        if sym is None:
            sym = VarSymbol(name=low, domain=dom, var_type=vtype, description=desc)
        else:
            sym.clear()
        dlo, dup = sym.default_bounds()
        for key, lvl, mrg, lo, up in parsed_vrecs:
            if lvl is not None:
                sym.level[key] = lvl
            if mrg is not None:
                sym.marginal[key] = mrg
            if (
                lo is not None
                and up is not None
                and math.isfinite(lo)
                and math.isfinite(up)
                and lo == up
            ):
                sym.lower[key] = lo
                sym.upper[key] = up
                if hasattr(sym, "fixed"):
                    sym.fixed[key] = lo
            else:
                if lo is not None and lo != dlo:
                    sym.lower[key] = lo
                if up is not None and up != dup:
                    sym.upper[key] = up
        ctx.vars[low] = sym

    for low, dom, desc, etype, parsed_erecs in staged_eqs:
        sym = ctx.eqs.get(low)
        if sym is None:
            sym = EqSymbol(name=low, domain=dom, description=desc)
        else:
            sym.level.clear()
            sym.marginal.clear()
        sym.loaded_type = etype
        for key, lvl, mrg in parsed_erecs:
            if lvl is not None:
                sym.level[key] = lvl
            if mrg is not None:
                sym.marginal[key] = mrg
        ctx.eqs[low] = sym

    return {staged[0] for staged in (*staged_sets, *staged_params)}


def export_symbol_csv(ctx: ExecutionContext, symbol_name: str) -> str:
    """Export a parameter, variable, or equation from ctx to CSV text."""
    name = symbol_name.lower()
    buf = io.StringIO()
    writer = csv.writer(buf)

    if name in ctx.params:
        p = ctx.params[name]
        headers = list(p.domain) + ["value"]
        writer.writerow(headers)
        for k, v in p.values.items():
            writer.writerow(list(k) + [v or "EPS"])
        return buf.getvalue()

    if name in ctx.vars:
        v = ctx.vars[name]
        v.expand(ctx.members)
        headers = list(v.domain) + ["lower", "level", "upper", "marginal"]
        writer.writerow(headers)
        keys = _var_record_keys(v)
        for k in keys:
            lo, up = v.effective_bounds(k)
            writer.writerow(list(k) + [lo, v.level.get(k, 0.0), up, v.marginal.get(k, 0.0)])
        return buf.getvalue()

    if name in ctx.eqs:
        e = ctx.eqs[name]
        e.expand(ctx.members)
        headers = list(e.domain) + ["level", "marginal"]
        writer.writerow(headers)
        keys = sorted(set(e.level.keys()) | set(e.marginal.keys()))
        for k in keys:
            writer.writerow(list(k) + [e.level.get(k, 0.0), e.marginal.get(k, 0.0)])
        return buf.getvalue()

    raise OpenGAMSError(f"Unknown symbol {symbol_name!r} for CSV export")
