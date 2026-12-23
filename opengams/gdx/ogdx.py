"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import Any, Optional

from opengams.errors import OpenGAMSError
from opengams.ir import VarType
from opengams.lang.runtime import ExecutionContext, ParamSymbol, SetSymbol, VarSymbol


def _clean_num(val: float) -> Any:
    if math.isnan(val):
        return None
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    return 0.0 if val == 0.0 else val


def _parse_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, str):
        up = val.strip().upper()
        if up in ("+INF", "INF"):
            return float("inf")
        if up == "-INF":
            return float("-inf")
        if up == "NA":
            return float("nan")
    return float(val)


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

    for name, sym in ctx.sets.items():
        if want is not None and name not in want:
            continue
        payload["sets"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "elements": [list(e) for e in sym.elements],
        }

    for name, sym in ctx.params.items():
        if want is not None and name not in want:
            continue
        payload["parameters"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "is_scalar": sym.is_scalar,
            "values": [
                {"key": list(k), "value": _clean_num(v)}
                for k, v in sym.values.items()
            ],
        }

    for name, sym in ctx.vars.items():
        if want is not None and name not in want:
            continue
        keys = _var_record_keys(sym)
        payload["variables"][name] = {
            "domain": sym.domain,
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
        keys = sorted(set(sym.level.keys()) | set(sym.marginal.keys()))
        payload["equations"][name] = {
            "domain": sym.domain,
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
) -> Path:
    """Save sets, parameters, variables, and equations from ctx into an OGDX JSON file."""
    target = Path(path)
    payload = context_to_ogdx_dict(ctx, symbols=symbols)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def load_ogdx(
    ctx: ExecutionContext,
    path: str | Path,
    symbols: Optional[list[str]] = None,
) -> None:
    """Load sets, parameters, and variables from an OGDX JSON file into an ExecutionContext."""
    target = Path(path)
    if not target.exists():
        raise OpenGAMSError(f"OGDX file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))

    sets_map = {name.lower(): sdata for name, sdata in data.get("sets", {}).items()}
    params_map = {name.lower(): pdata for name, pdata in data.get("parameters", {}).items()}
    vars_map = {name.lower(): vdata for name, vdata in data.get("variables", {}).items()}
    all_available = set(sets_map) | set(params_map) | set(vars_map)

    want: Optional[set[str]] = None
    if symbols is not None:
        want = set()
        for name in symbols:
            low = name.lower()
            if low not in all_available:
                raise OpenGAMSError(f"Symbol {name!r} not found in OGDX file")
            want.add(low)

    for low, sdata in sets_map.items():
        if want is not None and low not in want:
            continue
        sym = ctx.sets.get(low)
        if sym is None:
            sym = SetSymbol(
                name=low,
                domain=sdata.get("domain", []),
                description=sdata.get("description", ""),
            )
        else:
            sym.elements.clear()
            sym.element_set.clear()
            sym.element_descs.clear()
        for elem in sdata.get("elements", []):
            sym.add(tuple(str(x).lower() for x in elem))
        ctx.sets[low] = sym

    for low, pdata in params_map.items():
        if want is not None and low not in want:
            continue
        sym = ctx.params.get(low)
        if sym is None:
            sym = ParamSymbol(
                name=low,
                domain=pdata.get("domain", []),
                description=pdata.get("description", ""),
                is_scalar=bool(pdata.get("is_scalar", False)),
            )
        else:
            sym.values.clear()
            if hasattr(sym, "eps_keys"):
                sym.eps_keys.clear()
        for rec in pdata.get("values", []):
            key = tuple(str(x).lower() for x in rec.get("key", []))
            val = _parse_num(rec.get("value"))
            if val is not None:
                sym.set(key, val)
        ctx.params[low] = sym

    for low, vdata in vars_map.items():
        if want is not None and low not in want:
            continue
        vtype_str = str(vdata.get("type", "free")).lower()
        try:
            vtype = VarType(vtype_str)
        except ValueError:
            vtype = VarType.FREE
        sym = ctx.vars.get(low)
        if sym is None:
            sym = VarSymbol(
                name=low,
                domain=vdata.get("domain", []),
                var_type=vtype,
                description=vdata.get("description", ""),
            )
        else:
            sym.level.clear()
            sym.marginal.clear()
            sym.lower.clear()
            sym.upper.clear()
            if hasattr(sym, "fixed"):
                sym.fixed.clear()
        dlo, dup = sym.default_bounds()
        for rec in vdata.get("records", []):
            key = tuple(str(x).lower() for x in rec.get("key", []))
            lvl = _parse_num(rec.get("level"))
            mrg = _parse_num(rec.get("marginal"))
            lo = _parse_num(rec.get("lower"))
            up = _parse_num(rec.get("upper"))
            if lvl is not None:
                sym.level[key] = lvl
            if mrg is not None:
                sym.marginal[key] = mrg
            if (
                lo is not None
                and up is not None
                and math.isfinite(lo)
                and math.isfinite(up)
                and abs(lo - up) <= 1e-12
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
            writer.writerow(list(k) + [v])
        return buf.getvalue()

    if name in ctx.vars:
        v = ctx.vars[name]
        headers = list(v.domain) + ["lower", "level", "upper", "marginal"]
        writer.writerow(headers)
        keys = _var_record_keys(v)
        for k in keys:
            lo, up = v.effective_bounds(k)
            writer.writerow(list(k) + [lo, v.level.get(k, 0.0), up, v.marginal.get(k, 0.0)])
        return buf.getvalue()

    if name in ctx.eqs:
        e = ctx.eqs[name]
        headers = list(e.domain) + ["level", "marginal"]
        writer.writerow(headers)
        keys = sorted(set(e.level.keys()) | set(e.marginal.keys()))
        for k in keys:
            writer.writerow(list(k) + [e.level.get(k, 0.0), e.marginal.get(k, 0.0)])
        return buf.getvalue()

    raise OpenGAMSError(f"Unknown symbol {symbol_name!r} for CSV export")
