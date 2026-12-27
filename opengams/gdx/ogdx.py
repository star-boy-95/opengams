"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import Any, Iterable, Optional

from opengams.errors import OpenGAMSError
from opengams.gdx.model import EPS, EQU_TYPES, MAX_DIM, domain_dimension, is_eps
from opengams.ir import VarType
from opengams.lang.runtime import EqSymbol, ExecutionContext, ParamSymbol, SetSymbol, VarSymbol


def _clean_num(val: float) -> Any:
    if math.isnan(val):
        return None
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    return 0.0 if val == 0.0 else val


def _parse_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise OpenGAMSError(f"Invalid non-numeric OGDX value: {val!r}")
    if isinstance(val, str):
        up = val.strip().upper()
        if up in ("+INF", "INF"):
            return float("inf")
        if up == "-INF":
            return float("-inf")
    try:
        out = float(val)
    except (TypeError, ValueError) as exc:
        raise OpenGAMSError(f"Invalid non-numeric OGDX value: {val!r}") from exc
    if math.isnan(out):
        raise OpenGAMSError(f"Invalid NaN OGDX value: {val!r}")
    return out


def _in_order(ctx: ExecutionContext, keys: Iterable[tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Keys in the entry order of their labels, as in the listing."""
    return ctx.in_order(sorted(keys))


def _var_record_keys(ctx: ExecutionContext, sym: VarSymbol) -> list[tuple[str, ...]]:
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
    return _in_order(ctx, keys)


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
        return [ctx.names.get(d, d) for d in domain] if dim == len(domain) else ["*"] * dim

    for name, sym in ctx.sets.items():
        if want is not None and name not in want:
            continue
        payload["sets"][ctx.names.get(name, name)] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "elements": [list(ctx.spell(e)) for e in sym.elements],
        }

    for name, sym in ctx.params.items():
        if want is not None and name not in want:
            continue
        ordered = ctx.in_order(sym.values)
        entries = [
            {
                "key": list(k),
                "value": 0.0 if (eps_to_zero and is_eps(v)) else (_clean_num(v) if v else "EPS"),
            }
            for k, v in zip(ctx.spell_all(ordered), map(sym.values.__getitem__, ordered))
        ]
        payload["parameters"][ctx.names.get(name, name)] = {
            "domain": flat(sym.domain),
            "description": sym.description,
            "is_scalar": sym.is_scalar,
            "values": entries,
        }

    for name, sym in ctx.vars.items():
        if want is not None and name not in want:
            continue
        sym.expand(ctx.members)
        keys = _var_record_keys(ctx, sym)
        payload["variables"][ctx.names.get(name, name)] = {
            "domain": flat(sym.domain),
            "type": sym.var_type.value,
            "description": sym.description,
            "records": [
                {
                    "key": list(ctx.spell(k)),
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
        keys = _in_order(ctx, {*sym.level, *sym.marginal})
        payload["equations"][ctx.names.get(name, name)] = {
            "domain": flat(sym.domain),
            "type": sym.type_letter,
            "description": sym.description,
            "records": [
                {
                    "key": list(ctx.spell(k)),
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
    target = Path(path)
    if not target.exists():
        raise OpenGAMSError(f"OGDX file not found: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise OpenGAMSError(f"Malformed OGDX file {target}: root JSON value must be an object")
        for sec in ("sets", "parameters", "variables", "equations"):
            if sec in data and not isinstance(data[sec], dict):
                raise OpenGAMSError(f"Malformed OGDX file {target}: {sec!r} must be an object")
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValueError) as exc:
        raise OpenGAMSError(f"Invalid OGDX JSON file {target}: {exc}") from exc

    sets_map = {name.lower(): sdata for name, sdata in data.get("sets", {}).items()}
    params_map = {name.lower(): pdata for name, pdata in data.get("parameters", {}).items()}
    vars_map = {name.lower(): vdata for name, vdata in data.get("variables", {}).items()}
    eqs_map = {name.lower(): edata for name, edata in data.get("equations", {}).items()}
    all_available = set(sets_map) | set(params_map) | set(vars_map) | set(eqs_map)

    want: Optional[set[str]] = None
    if symbols is not None:
        want = set()
        for name in symbols:
            low = name.lower()
            if low not in all_available:
                raise OpenGAMSError(f"Symbol {name!r} not found in OGDX file")
            want.add(low)

    def _require_dict(val: Any, ctx_msg: str) -> dict[str, Any]:
        if not isinstance(val, dict):
            raise OpenGAMSError(f"Malformed OGDX file {target}: {ctx_msg} must be an object")
        return val

    def _require_list(val: Any, ctx_msg: str) -> list[Any]:
        if not isinstance(val, list):
            raise OpenGAMSError(f"Malformed OGDX file {target}: {ctx_msg} must be a list")
        return val

    def _parse_domain(val: Any, ctx_msg: str) -> list[str]:
        raw_dom = _require_list(val, ctx_msg)
        return [str(x).lower() for x in raw_dom]

    def _parse_key(val: Any, ctx_msg: str) -> tuple[str, ...]:
        raw_k = _require_list(val, ctx_msg)
        return tuple(str(x).lower() for x in raw_k)

    # Stage all validated symbol payloads BEFORE mutating ctx (fully transactional load)
    staged_sets: list[tuple[str, list[str], str, list[tuple[str, ...]]]] = []
    for low, sdata_raw in sets_map.items():
        if want is not None and low not in want:
            continue
        sdata = _require_dict(sdata_raw, f"set {low!r}")
        dom = _parse_domain(sdata.get("domain", []), f"set {low!r}.domain")
        desc = str(sdata.get("description", ""))
        elems_raw = _require_list(sdata.get("elements", []), f"set {low!r}.elements")
        elems = [_parse_key(el, f"set {low!r}.elements[{i}]") for i, el in enumerate(elems_raw)]
        if any(len(elem) > MAX_DIM for elem in elems):
            raise OpenGAMSError(f"Set {low!r} has elements with more than {MAX_DIM} index positions")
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

    for low, pdata_raw in params_map.items():
        if want is not None and low not in want:
            continue
        pdata = _require_dict(pdata_raw, f"parameter {low!r}")
        dom = _parse_domain(pdata.get("domain", []), f"parameter {low!r}.domain")
        desc = str(pdata.get("description", ""))
        is_scalar = bool(pdata.get("is_scalar", False))
        existing_sym = ctx.params.get(low)
        eff_domain = existing_sym.domain if existing_sym is not None else dom
        vals_raw = _require_list(pdata.get("values", []), f"parameter {low!r}.values")
        parsed_entries: list[tuple[tuple[str, ...], bool, Optional[float]]] = []
        for idx_r, rec_raw in enumerate(vals_raw):
            rec = _require_dict(rec_raw, f"parameter {low!r}.values[{idx_r}]")
            key = _parse_key(rec.get("key", []), f"parameter {low!r}.values[{idx_r}].key")
            _validate_staged_key("parameter", low, eff_domain, key, existing_sym is not None)
            raw_val = rec.get("value")
            is_eps = bool(rec.get("eps")) or (
                isinstance(raw_val, str) and raw_val.strip().upper() == "EPS"
            )
            if is_eps:
                parsed_entries.append((key, True, None))
            else:
                val = _parse_num(raw_val)
                parsed_entries.append((key, False, val))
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
        vdata = _require_dict(vdata_raw, f"variable {low!r}")
        dom = _parse_domain(vdata.get("domain", []), f"variable {low!r}.domain")
        desc = str(vdata.get("description", ""))
        raw_vtype = vdata.get("type", "free")
        if not isinstance(raw_vtype, str):
            raise OpenGAMSError(
                f"Malformed OGDX file {target}: variable {low!r}.type must be a string"
            )
        try:
            vtype = VarType(raw_vtype.strip().lower())
        except ValueError as exc:
            raise OpenGAMSError(
                f"Malformed OGDX file {target}: invalid variable type {raw_vtype!r} for {low!r}"
            ) from exc
        existing_var = ctx.vars.get(low)
        eff_domain = existing_var.domain if existing_var is not None else dom
        recs_raw = _require_list(vdata.get("records", []), f"variable {low!r}.records")
        parsed_vrecs: list[
            tuple[tuple[str, ...], Optional[float], Optional[float], Optional[float], Optional[float]]
        ] = []
        for idx_r, rec_raw in enumerate(recs_raw):
            rec = _require_dict(rec_raw, f"variable {low!r}.records[{idx_r}]")
            key = _parse_key(rec.get("key", []), f"variable {low!r}.records[{idx_r}].key")
            _validate_staged_key("variable", low, eff_domain, key, existing_var is not None)
            lvl = _parse_num(rec.get("level"))
            mrg = _parse_num(rec.get("marginal"))
            lo = _parse_num(rec.get("lower"))
            up = _parse_num(rec.get("upper"))
            parsed_vrecs.append((key, lvl, mrg, lo, up))
        staged_vars.append((low, dom, vtype, desc, parsed_vrecs))

    staged_eqs: list[
        tuple[str, list[str], str, str, list[tuple[tuple[str, ...], Optional[float], Optional[float]]]]
    ] = []
    for low, edata_raw in eqs_map.items():
        if want is not None and low not in want:
            continue
        edata = _require_dict(edata_raw, f"equation {low!r}")
        dom = _parse_domain(edata.get("domain", []), f"equation {low!r}.domain")
        desc = str(edata.get("description", ""))
        etype = edata.get("type", "")  # absent in files of OpenGAMS 0.1.2 and older
        if etype != "" and etype not in EQU_TYPES.values():
            raise OpenGAMSError(f"Malformed OGDX file {target}: invalid equation type {etype!r} for {low!r}")
        existing_eq = ctx.eqs.get(low)
        eff_domain = existing_eq.domain if existing_eq is not None else dom
        recs_raw = _require_list(edata.get("records", []), f"equation {low!r}.records")
        parsed_erecs: list[tuple[tuple[str, ...], Optional[float], Optional[float]]] = []
        for idx_r, rec_raw in enumerate(recs_raw):
            rec = _require_dict(rec_raw, f"equation {low!r}.records[{idx_r}]")
            key = _parse_key(rec.get("key", []), f"equation {low!r}.records[{idx_r}].key")
            _validate_staged_key("equation", low, eff_domain, key, existing_eq is not None)
            lvl = _parse_num(rec.get("level"))
            mrg = _parse_num(rec.get("marginal"))
            parsed_erecs.append((key, lvl, mrg))
        staged_eqs.append((low, dom, desc, etype, parsed_erecs))

    # Every domain must have a size, in the file itself and together with the sets of ctx
    file_domains = {low: dom for low, dom, _, _ in staged_sets}
    file_sizes: dict[str, int] = {}
    set_dims: dict[str, int] = {}
    for staged in (*staged_sets, *staged_params, *staged_vars, *staged_eqs):
        domain_dimension(staged[1], lambda name: (0, file_domains.get(name, ())), file_sizes)
        dim = domain_dimension(staged[1], _size_and_domain, sizes)
        set_dims.setdefault(staged[0], dim)  # sets come first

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
        keys = ctx.in_order(p.values)
        for k, shown in zip(keys, ctx.spell_all(keys)):
            writer.writerow([*shown, p.values[k] or "EPS"])
        return buf.getvalue()

    if name in ctx.vars:
        v = ctx.vars[name]
        v.expand(ctx.members)
        headers = list(v.domain) + ["lower", "level", "upper", "marginal"]
        writer.writerow(headers)
        keys = _var_record_keys(ctx, v)
        for k in keys:
            lo, up = v.effective_bounds(k)
            writer.writerow(list(ctx.spell(k)) + [lo, v.level.get(k, 0.0), up, v.marginal.get(k, 0.0)])
        return buf.getvalue()

    if name in ctx.eqs:
        e = ctx.eqs[name]
        e.expand(ctx.members)
        headers = list(e.domain) + ["level", "marginal"]
        writer.writerow(headers)
        keys = _in_order(ctx, {*e.level, *e.marginal})
        for k in keys:
            writer.writerow(list(ctx.spell(k)) + [e.level.get(k, 0.0), e.marginal.get(k, 0.0)])
        return buf.getvalue()

    raise OpenGAMSError(f"Unknown symbol {symbol_name!r} for CSV export")
