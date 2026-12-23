"""OGDX (Open GAMS Data Exchange) — open, human-readable JSON & CSV data container format."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import Any, Optional

from opengams.errors import OpenGAMSError
from opengams.lang.runtime import ExecutionContext, ParamSymbol, SetSymbol


def _clean_num(val: float) -> Any:
    if math.isnan(val):
        return None
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    return val


def save_ogdx(
    ctx: ExecutionContext,
    path: str | Path,
    symbols: Optional[list[str]] = None,
) -> Path:
    """Save sets, parameters, variables, and equations from ctx into an OGDX JSON file."""
    target = Path(path)
    want = {s.lower() for s in symbols} if symbols else None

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
        if want and name not in want:
            continue
        payload["sets"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "elements": [list(e) for e in sym.elements],
        }

    for name, sym in ctx.params.items():
        if want and name not in want:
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
        if want and name not in want:
            continue
        keys = sorted(set(sym.level.keys()) | set(sym.marginal.keys()))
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
        if want and name not in want:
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

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def load_ogdx(
    ctx: ExecutionContext,
    path: str | Path,
    symbols: Optional[list[str]] = None,
) -> None:
    """Load sets and parameters from an OGDX JSON file into an ExecutionContext."""
    target = Path(path)
    if not target.exists():
        raise OpenGAMSError(f"OGDX file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    want = {s.lower() for s in symbols} if symbols else None

    for name, sdata in data.get("sets", {}).items():
        low = name.lower()
        if want and low not in want:
            continue
        sym = ctx.sets.get(low) or SetSymbol(
            name=low,
            domain=sdata.get("domain", []),
            description=sdata.get("description", ""),
        )
        for elem in sdata.get("elements", []):
            sym.add(tuple(str(x).lower() for x in elem))
        ctx.sets[low] = sym

    for name, pdata in data.get("parameters", {}).items():
        low = name.lower()
        if want and low not in want:
            continue
        sym = ctx.params.get(low) or ParamSymbol(
            name=low,
            domain=pdata.get("domain", []),
            description=pdata.get("description", ""),
            is_scalar=bool(pdata.get("is_scalar", False)),
        )
        for rec in pdata.get("values", []):
            key = tuple(str(x).lower() for x in rec.get("key", []))
            val = rec.get("value", 0.0)
            if val is not None:
                sym.set(key, float(val))
        ctx.params[low] = sym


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
        keys = sorted(set(v.level.keys()) | set(v.marginal.keys()))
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
