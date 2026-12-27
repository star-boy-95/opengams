"""GAMS-style .lst report generator and JSON serializer."""

from __future__ import annotations

import math
from typing import Any, Sequence

from opengams._version import __version__
from opengams.gdx.model import is_eps, is_na
from opengams.ir import EqSense, ModelStatus, SolveStatus
from opengams.lang.arith import acronym_number
from opengams.lang.runtime import DisplayRecord, ExecutionContext, SolveRecord


SOLVE_STATUS_LABELS = {
    SolveStatus.NORMAL_COMPLETION: "1 Normal Completion",
    SolveStatus.ITERATION_INTERRUPT: "2 Iteration Interrupt",
    SolveStatus.RESOURCE_INTERRUPT: "3 Resource Interrupt",
    SolveStatus.TERMINATED_BY_SOLVER: "4 Terminated By Solver",
    SolveStatus.EVALUATION_ERROR: "5 Evaluation Error",
    SolveStatus.CAPABILITY_PROBLEM: "6 Capability Problem",
    SolveStatus.INTERNAL_ERROR: "10 Internal Solver Failure",
    SolveStatus.SYSTEM_FAILURE: "13 System Failure",
}

MODEL_STATUS_LABELS = {
    ModelStatus.OPTIMAL: "1 Optimal",
    ModelStatus.LOCALLY_OPTIMAL: "2 Locally Optimal",
    ModelStatus.UNBOUNDED: "3 Unbounded",
    ModelStatus.INFEASIBLE: "4 Infeasible",
    ModelStatus.LOCALLY_INFEASIBLE: "5 Locally Infeasible",
    ModelStatus.INTERMEDIATE_INFEASIBLE: "6 Intermediate Infeasible",
    ModelStatus.INTERMEDIATE_NONOPTIMAL: "7 Intermediate Nonoptimal",
    ModelStatus.INTEGER_SOLUTION: "8 Integer Solution",
    ModelStatus.INTERMEDIATE_NON_INTEGER: "9 Intermediate Non-Integer",
    ModelStatus.INTEGER_INFEASIBLE: "10 Integer Infeasible",
    ModelStatus.ERROR_UNKNOWN: "13 Error Unknown",
    ModelStatus.NO_SOLUTION: "14 No Solution Returned",
    ModelStatus.SOLVED: "16 Solved",
}


def _special(val: float, acronyms: Sequence[str] = ()) -> str:
    """Name of a special value or acronym, or ""."""
    if math.isnan(val):
        return "NA" if is_na(val) else "UNDF"
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    if 1 <= acronym_number(val) <= len(acronyms):
        return acronyms[acronym_number(val) - 1]
    return "EPS" if is_eps(val) else ""


def _fmt_num(val: float, decimals: int = 3, acronyms: Sequence[str] = ()) -> str:
    if special := _special(val, acronyms):
        return special
    if abs(val) < 1e-12:
        return "."
    return f"{val:.{decimals}f}"


def _fmt_num_strict(val: float, decimals: int = 4, acronyms: Sequence[str] = ()) -> str:
    if special := _special(val, acronyms):
        return special
    if abs(val) < 1e-12:
        return "0.0000"[: 2 + decimals]
    return f"{val:.{decimals}f}"


def _format_eq_expr(eq: Any, var_names: list[str]) -> str:
    expr_txt = getattr(eq, "expr_text", "")
    if (not expr_txt or expr_txt == "<nonlinear expression>") and getattr(eq, "nl_node", None) is not None:
        return f"{eq.nl_node.to_gams_str(var_names)} {eq.sense.value} 0"
    return expr_txt


def generate_listing(ctx: ExecutionContext, max_eq_preview: int | None = None) -> str:
    """Render a GAMS-style .lst report, previewing up to 50 rows unless limrow is zero or a limit is supplied."""
    decimals = int(ctx.options.get("decimals", 3))
    lines: list[str] = []

    lines.append("=" * 78)
    lines.append(f"OpenGAMS {__version__}   Open-Source General Algebraic Modeling System")
    if ctx.title:
        lines.append(f"Title: {ctx.title}")
    lines.append("=" * 78)
    lines.append("")

    for idx, sr in enumerate(ctx.solves, start=1):
        lines.extend(_format_solve_record(sr, ctx, idx, decimals, max_eq_preview))

    if ctx.displays:
        lines.append("---- E x e c u t i o n   (DISPLAY OUTPUT)")
        lines.append("")
        for rec in ctx.displays:
            lines.extend(_format_display(rec, decimals, ctx.acronyms))
            lines.append("")

    return "\n".join(lines)


def _format_solve_record(
    sr: SolveRecord,
    ctx: ExecutionContext,
    solve_num: int,
    decimals: int,
    max_eq_preview: int | None,
) -> list[str]:
    prob = sr.problem
    res = sr.result
    lines: list[str] = []
    if max_eq_preview is None:
        max_eq_preview = 0 if prob.options.get("limrow") == 0 else 50
    var_names = [v.full_name for v in prob.variables] if max_eq_preview else []

    lines.append(f"---- Equation Listing   SOLVE #{solve_num} {prob.model_name.upper()} (line {sr.line})")
    lines.append("")
    shown = 0
    cur_block = None
    for eq in prob.equations:
        if shown >= max_eq_preview:
            lines.append(f"  ... ({prob.num_eqs - shown} more equations omitted)")
            break
        if eq.symbol != cur_block:
            cur_block = eq.symbol
            desc = f"  {eq.description}" if eq.description else ""
            lines.append(f"---- {eq.symbol.upper()}  ={eq.sense.value[1].upper()}={desc}")
        lines.append(f"  {eq.full_name}..  {_format_eq_expr(eq, var_names)} ;")
        shown += 1
    lines.append("")

    # Model statistics
    eq_blocks = len({eq.symbol for eq in prob.equations})
    var_blocks = len({v.symbol for v in prob.variables})
    lines.append("MODEL STATISTICS")
    lines.append("")
    lines.append(f"BLOCKS OF EQUATIONS      {eq_blocks:>6}     SINGLE EQUATIONS      {prob.num_eqs:>8}")
    lines.append(f"BLOCKS OF VARIABLES      {var_blocks:>6}     SINGLE VARIABLES      {prob.num_vars:>8}")
    lines.append(f"NON ZERO ELEMENTS        {prob.num_nonzeros:>6}     DISCRETE VARIABLES    {prob.num_discrete_vars:>8}")
    lines.append("")

    # Solve summary
    lines.append("               S O L V E      S U M M A R Y")
    lines.append("")
    if prob.objective_var:
        lines.append(f"     MODEL   {prob.model_name:<20} OBJECTIVE  {prob.objective_var}")
        lines.append(f"     TYPE    {prob.problem_type.value.upper():<20} DIRECTION  {prob.sense.value.upper()}")
    else:
        lines.append(f"     MODEL   {prob.model_name}")
        lines.append(f"     TYPE    {prob.problem_type.value.upper()}")
    lines.append(f"     SOLVER  {res.solver_name.upper():<20} FROM LINE  {sr.line}")
    lines.append("")
    lines.append(f"**** SOLVER STATUS     {SOLVE_STATUS_LABELS.get(res.solve_status, str(res.solve_status))}")
    lines.append(f"**** MODEL STATUS      {MODEL_STATUS_LABELS.get(res.model_status, str(res.model_status))}")
    obj_str = _fmt_num_strict(res.objective_value, max(4, decimals)) if res.objective_value is not None else "N/A"
    lines.append(f"**** OBJECTIVE VALUE   {obj_str}")
    lines.append("")
    lines.append(f" RESOURCE USAGE, LIMIT     {res.solve_time:>10.4f} s")
    lines.append(f" ITERATION COUNT           {res.iterations:>10}")
    if res.nodes:
        lines.append(f" BRANCH-AND-BOUND NODES    {res.nodes:>10}")
    if res.mip_gap is not None:
        lines.append(f" RELATIVE MIP GAP          {res.mip_gap:>10.6f}")
    if res.message:
        lines.append(f" SOLVER MESSAGE            {res.message}")
    lines.append("")

    if not res.primal:
        return lines

    # Equations solution report
    lines.append(f"{'EQUATION':<28} {'LOWER':>12} {'LEVEL':>12} {'UPPER':>12} {'MARGINAL':>12}")
    lines.append("-" * 78)
    for eq in prob.equations:
        if eq.sense == EqSense.EQ:
            lo, up = eq.rhs - eq.level_shift, eq.rhs - eq.level_shift
        elif eq.sense == EqSense.LE:
            lo, up = float("-inf"), eq.rhs - eq.level_shift
        elif eq.sense == EqSense.GE:
            lo, up = eq.rhs - eq.level_shift, float("inf")
        else:
            lo, up = float("-inf"), float("inf")
        lvl = res.equation_levels[eq.row] - eq.level_shift if eq.row < len(res.equation_levels) else 0.0
        mrg = res.duals[eq.row] if eq.row < len(res.duals) else 0.0
        lines.append(
            f"{eq.full_name:<28} {_fmt_num(lo, decimals):>12} {_fmt_num(lvl, decimals):>12} "
            f"{_fmt_num(up, decimals):>12} {_fmt_num(mrg, decimals):>12}"
        )
    lines.append("")

    # Variables solution report
    lines.append(f"{'VARIABLE':<28} {'LOWER':>12} {'LEVEL':>12} {'UPPER':>12} {'MARGINAL':>12}")
    lines.append("-" * 78)
    for v in prob.variables:
        lvl = res.primal[v.col] if v.col < len(res.primal) else 0.0
        mrg = res.reduced_costs[v.col] if v.col < len(res.reduced_costs) else 0.0
        lines.append(
            f"{v.full_name:<28} {_fmt_num(v.lower, decimals):>12} {_fmt_num(lvl, decimals):>12} "
            f"{_fmt_num(v.upper, decimals):>12} {_fmt_num(mrg, decimals):>12}"
        )
    lines.append("")
    return lines


def _format_display(rec: DisplayRecord, decimals: int, acronyms: Sequence[str] = ()) -> list[str]:
    lines: list[str] = []
    if isinstance(rec.data, str):
        lines.append(f"---- {rec.line:4d}  {rec.data}")
        return lines
    if isinstance(rec.data, (int, float)):
        lines.append(f"---- {rec.line:4d} {rec.label:<20} = {_fmt_num_strict(float(rec.data), decimals, acronyms)}")
        return lines
    if isinstance(rec.data, list):
        lines.append(f"---- {rec.line:4d} SET {rec.label}")
        elems = [".".join(e) for e in rec.data]
        lines.append("  " + ", ".join(elems))
        return lines
    if isinstance(rec.data, dict):
        lines.append(f"---- {rec.line:4d} {rec.label}")
        if not rec.data:
            lines.append("  (ALL 0.000)")
            return lines
        if rec.dim == 2:
            # Classic 2D matrix display
            rows = sorted({k[0] for k in rec.data if len(k) == 2})
            cols = sorted({k[1] for k in rec.data if len(k) == 2})
            if rows and cols:
                col_w = max(12, max(len(c) for c in cols) + 2)
                row_w = max(12, max(len(r) for r in rows) + 2)
                header = " " * row_w + "".join(f"{c:>{col_w}}" for c in cols)
                lines.append(header)
                for r in rows:
                    vals = []
                    for c in cols:
                        v = rec.data.get((r, c), 0.0)
                        vals.append(f"{_fmt_num(v, decimals, acronyms):>{col_w}}")
                    lines.append(f"{r:<{row_w}}" + "".join(vals))
                return lines
        # 1D or N-D list display
        for k, v in rec.data.items():
            if v == 0.0 and not is_eps(v):
                continue
            kstr = ".".join(k) if isinstance(k, tuple) else str(k)
            lines.append(f"  {kstr:<28} {_fmt_num_strict(float(v), decimals, acronyms):>14}")
        if len(lines) == 1:
            lines.append("  (ALL 0.000)")
        return lines
    lines.append(f"---- {rec.line:4d} {rec.label}: {rec.data}")
    return lines


def context_to_dict(ctx: ExecutionContext) -> dict[str, Any]:
    """Serialize an ExecutionContext into clean JSON-safe structured data (for Studio/API/OGDX)."""
    def _safe_float(v: float | None) -> Any:
        if v is None:
            return None
        if math.isnan(v):
            return "NA" if is_na(v) else "UNDF"
        if math.isinf(v):
            return "+INF" if v > 0 else "-INF"
        if 1 <= acronym_number(v) <= len(ctx.acronyms):
            return ctx.acronyms[acronym_number(v) - 1]
        return 0.0 if v == 0.0 else v

    def _serialize_params(pmap: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, p in pmap.items():
            if hasattr(p, "is_scalar") and hasattr(p, "values"):
                out[name] = {
                    "description": p.description,
                    "domain": p.domain,
                    "is_scalar": p.is_scalar,
                    "values": (
                        _safe_float(p.get(()))
                        if p.is_scalar
                        else {".".join(k): _safe_float(v) for k, v in p.values.items()}
                    ),
                }
            elif isinstance(p, dict):
                base = ctx.params.get(name)
                is_sc = base.is_scalar if base is not None else (list(p.keys()) == [()])
                out[name] = {
                    "description": base.description if base is not None else "",
                    "domain": base.domain if base is not None else [],
                    "is_scalar": is_sc,
                    "values": (
                        _safe_float(p.get((), 0.0))
                        if is_sc
                        else {
                            ".".join(k) if isinstance(k, tuple) else str(k): _safe_float(v)
                            for k, v in p.items()
                        }
                    ),
                }
        return out

    sets_out = {
        name: {
            "description": s.description,
            "domain": s.domain,
            "elements": [".".join(e) for e in s.elements],
        }
        for name, s in ctx.sets.items()
    }

    params_out = _serialize_params(ctx.params)
    initial_params_out = _serialize_params(getattr(ctx, "initial_params", ctx.params))

    solves_out = []
    for sr in ctx.solves:
        prob = sr.problem
        res = sr.result
        var_names = [v.full_name for v in prob.variables]
        var_rows = []
        for v in prob.variables:
            var_rows.append({
                "symbol": v.symbol,
                "name": v.full_name,
                "indices": list(v.indices),
                "type": v.var_type.value,
                "lower": _safe_float(v.lower),
                "level": _safe_float(res.primal[v.col]) if v.col < len(res.primal) else 0.0,
                "upper": _safe_float(v.upper),
                "marginal": _safe_float(res.reduced_costs[v.col]) if v.col < len(res.reduced_costs) else 0.0,
            })
        eq_rows = []
        for eq in prob.equations:
            if eq.sense == EqSense.EQ:
                lo, up = eq.rhs - eq.level_shift, eq.rhs - eq.level_shift
            elif eq.sense == EqSense.LE:
                lo, up = float("-inf"), eq.rhs - eq.level_shift
            elif eq.sense == EqSense.GE:
                lo, up = eq.rhs - eq.level_shift, float("inf")
            else:
                lo, up = float("-inf"), float("inf")
            eq_rows.append({
                "symbol": eq.symbol,
                "name": eq.full_name,
                "indices": list(eq.indices),
                "sense": eq.sense.value,
                "lower": _safe_float(lo),
                "level": _safe_float(res.equation_levels[eq.row] - eq.level_shift) if eq.row < len(res.equation_levels) else 0.0,
                "upper": _safe_float(up),
                "marginal": _safe_float(res.duals[eq.row]) if eq.row < len(res.duals) else 0.0,
                "expr": _format_eq_expr(eq, var_names),
            })

        solves_out.append({
            "line": sr.line,
            "model": prob.model_name,
            "type": prob.problem_type.value.upper(),
            "sense": prob.sense.value,
            "objective_var": prob.objective_var,
            "solver": res.solver_name,
            "solve_status": SOLVE_STATUS_LABELS.get(res.solve_status, str(res.solve_status)),
            "solve_status_code": res.solve_status.value,
            "model_status": MODEL_STATUS_LABELS.get(res.model_status, str(res.model_status)),
            "model_status_code": res.model_status.value,
            "is_optimal": res.is_optimal,
            "has_feasible_solution": res.has_feasible_solution,
            "objective_value": _safe_float(res.objective_value),
            "iterations": res.iterations,
            "nodes": res.nodes,
            "solve_time": round(res.solve_time, 6),
            "mip_gap": _safe_float(res.mip_gap),
            "message": res.message,
            "stats": {
                "num_vars": prob.num_vars,
                "num_eqs": prob.num_eqs,
                "num_nonzeros": prob.num_nonzeros,
                "num_discrete": prob.num_discrete_vars,
            },
            "variables": var_rows,
            "equations": eq_rows,
        })

    displays_out = []
    for d in ctx.displays:
        if isinstance(d.data, dict):
            data_val: Any = {".".join(k) if isinstance(k, tuple) else str(k): _safe_float(v) for k, v in d.data.items()}
        elif isinstance(d.data, list):
            data_val = [".".join(e) for e in d.data]
        elif isinstance(d.data, float):
            data_val = _safe_float(d.data)
        else:
            data_val = d.data
        displays_out.append({"line": d.line, "label": d.label, "dim": d.dim, "data": data_val})

    return {
        "title": ctx.title,
        "sets": sets_out,
        "parameters": params_out,
        "initial_parameters": initial_params_out,
        "solves": solves_out,
        "displays": displays_out,
        "listing": generate_listing(ctx),
    }
