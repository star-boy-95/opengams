"""GAMS-style .lst report generator and JSON serializer."""

from __future__ import annotations

import math
import os
from itertools import chain, groupby
from typing import Any, Mapping, Optional, Sequence, TypeVar

from opengams._version import __version__
from opengams.gdx.model import is_eps, is_na
from opengams.ir import EqSense, EquationIR, ModelStatus, ProblemType, SolveStatus, VariableIR, distinct, quoted_label
from opengams.lang.arith import acronym_number
from opengams.lang.context import DisplayRecord, ExecutionContext, SolveRecord

_Single = TypeVar("_Single", VariableIR, EquationIR)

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
    ModelStatus.ERROR_UNKNOWN: "12 Error Unknown",
    ModelStatus.ERROR_NO_SOLUTION: "13 Error No Solution",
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


def _number(val: float, decimals: int, acronyms: Sequence[str] = (), width: int = 11) -> str:
    """A number as display shows it: in E-format where it would exceed the width or show as zero."""
    if 10.0 ** -decimals <= abs(val) < 1e11:  # most numbers: neither special nor too long
        out = f"{val:.{decimals}f}"
        if len(out) <= width:
            return out
    elif special := _special(val, acronyms):
        return special
    elif not val:
        return f"{0.0:.{decimals}f}"
    for digits in range(width - 5, -1, -1):
        mantissa, exponent = f"{val:.{digits}E}".split("E")
        out = f"{mantissa}E{int(exponent):+d}"
        if len(out) <= width:
            break
    return out


def _cell(val: float, acronyms: Sequence[str]) -> str:
    """A number in the solution report, where a dot stands for zero."""
    return "." if not val and not is_eps(val) else _number(val, 3, acronyms, width=12)


def _in_order(ctx: ExecutionContext, items: Sequence[_Single]) -> list[_Single]:
    """Single variables or equations by symbol, each in the order of its labels."""
    blocks: dict[str, dict[Any, _Single]] = {}
    for item in items:
        blocks.setdefault(item.symbol, {})[item.indices] = item
    return [block[key] for block in blocks.values() for key in ctx.in_order(block)]


def _label(ctx: ExecutionContext, rec: DisplayRecord) -> str:
    """The name of a displayed symbol as declared, with its suffix: x.L."""
    name, dot, attr = rec.label.partition(".")
    return ctx.names.get(name, name) + dot + (attr.upper() if attr in ("l", "m", "lo", "up") else attr)


def _format_eq_expr(eq: Any, var_names: list[str]) -> str:
    expr_txt = getattr(eq, "expr_text", "")
    if (not expr_txt or expr_txt == "<nonlinear expression>") and getattr(eq, "nl_node", None) is not None:
        return f"{eq.nl_node.to_gams_str(var_names)} {eq.sense.value} 0"
    return expr_txt


def _location(record: DisplayRecord | SolveRecord) -> str:
    if record.origin:
        file, line, included = record.origin
        if included or line != record.line:
            if file and os.path.isabs(file):
                file = os.path.basename(file)
            return f" [{file or '<source>'}:{line}]"
    return ""


def _lines(record: DisplayRecord | SolveRecord) -> dict:
    file, line, _ = record.origin or (None, record.line, False)
    return {"line": record.line, "source_file": file, "source_line": line}


def generate_listing(
    ctx: ExecutionContext, max_eq_preview: int = 50, displays: Optional[list[list[str]]] = None
) -> str:
    """Render a classic GAMS-style .lst listing report."""
    lines: list[str] = []

    lines.append("=" * 78)
    lines.append(f"OpenGAMS {__version__}   Open-Source General Algebraic Modeling System")
    if ctx.title:
        lines.append(f"Title: {ctx.title}")
    lines.append("=" * 78)
    lines.append("")

    lines.extend(line for msg in ctx.log for line in msg.splitlines() if line.startswith("gdxxrw: warning:"))
    for idx, sr in enumerate(ctx.solves, start=1):
        lines.extend(_format_solve_record(sr, ctx, idx, max_eq_preview))

    if ctx.displays:
        lines += ["E x e c u t i o n", "", "", *chain.from_iterable(displays or _format_displays(ctx)), ""]

    return "\n".join(lines)


def _format_solve_record(
    sr: SolveRecord,
    ctx: ExecutionContext,
    solve_num: int,
    max_eq_preview: int,
) -> list[str]:
    prob = sr.look()
    res = sr.result
    lines: list[str] = []
    var_names, eq_names = ctx.full_names(prob.variables), ctx.full_names(prob.equations)
    equations = _in_order(ctx, prob.equations)

    lines.append(f"---- Equation Listing   SOLVE #{solve_num} {prob.model_name.upper()} (line {sr.line}){_location(sr)}")
    lines.append("")
    shown = 0
    cur_block = None
    for eq in equations:
        if shown >= max_eq_preview:
            lines.append(f"  ... ({prob.num_eqs - shown} more equations omitted)")
            break
        if eq.symbol != cur_block:
            cur_block = eq.symbol
            desc = f"  {eq.description}" if eq.description else ""
            lines.append(f"---- {eq.symbol.upper()}  ={eq.sense.value[1].upper()}={desc}")
        lines.append(f"  {eq_names[eq.row]}..  {_format_eq_expr(eq, var_names)} ;")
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
    model = ctx.names.get(prob.model_name, prob.model_name)
    if prob.objective_var:
        lines.append(f"     MODEL   {model:<20} OBJECTIVE  {ctx.names.get(prob.objective_var, prob.objective_var)}")
        lines.append(f"     TYPE    {prob.problem_type.value.upper():<20} DIRECTION  {prob.sense.value.upper()}")
    else:
        lines.append(f"     MODEL   {model}")
        lines.append(f"     TYPE    {prob.problem_type.value.upper()}")
    lines.append(f"     SOLVER  {res.solver_name.upper():<20} FROM LINE  {sr.line}{_location(sr)}")
    lines.append("")
    lines.append(f"**** SOLVER STATUS     {SOLVE_STATUS_LABELS.get(res.solve_status, str(res.solve_status))}")
    lines.append(f"**** MODEL STATUS      {MODEL_STATUS_LABELS.get(res.model_status, str(res.model_status))}")
    obj_str = _number(res.objective_value, 4, width=20) if res.objective_value is not None else "N/A"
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
    redefined = set(res.redefined)
    for eq in equations:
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
            f"{eq_names[eq.row]:<28} {_cell(lo, ctx.acronyms):>12} {_cell(lvl, ctx.acronyms):>12} "
            f"{_cell(up, ctx.acronyms):>12} {_cell(mrg, ctx.acronyms):>12}{' REDEF' if eq.row in redefined else ''}"
        )
    lines.append("")

    # Variables solution report
    lines.append(f"{'VARIABLE':<28} {'LOWER':>12} {'LEVEL':>12} {'UPPER':>12} {'MARGINAL':>12}")
    lines.append("-" * 78)
    for v in _in_order(ctx, prob.variables):
        lvl = res.primal[v.col] if v.col < len(res.primal) else 0.0
        mrg = res.reduced_costs[v.col] if v.col < len(res.reduced_costs) else 0.0
        lines.append(
            f"{var_names[v.col]:<28} {_cell(v.lower, ctx.acronyms):>12} {_cell(lvl, ctx.acronyms):>12} "
            f"{_cell(v.upper, ctx.acronyms):>12} {_cell(mrg, ctx.acronyms):>12}"
        )
    lines.append("")
    if prob.problem_type == ProblemType.MCP and res.has_feasible_solution:
        lines += [f"**** REPORT SUMMARY : {len(redefined):>8}  REDEFINED", ""]
    return lines


def _format_displays(ctx: ExecutionContext) -> list[list[str]]:
    """The lines of each display, laid out as in the GAMS User's Guide, "The Display Statement"."""
    out: list[list[str]] = []
    before = ""  # what the item before is: a text, a scalar or data
    for rec in ctx.displays:
        prefix = f"----{rec.line:7d} "
        text = rec.text and f"  {rec.text}"
        if isinstance(rec.data, str):
            now, shown = "text", rec.data
        elif isinstance(rec.data, (int, float)):
            number = _number(float(rec.data), rec.decimals, ctx.acronyms)
            now, shown = "scalar", f"{f'{rec.kind} {_label(ctx, rec)} '.lstrip():<31}= {number:>12}{text}"
        else:
            now, shown = "data", f"{rec.kind} {_label(ctx, rec)}{text}"
        if rec.follows and now != "data" and before in ("text", "scalar"):
            prefix = " " * len(prefix)
        elif before == "data":
            out[-1] += ["", ""]
        elif before and not now == before == "scalar":
            out[-1].append("")
        out.append([(prefix + shown).rstrip() + (_location(rec) if prefix.strip() else "")])
        if now == "data":
            out[-1] += ["", *_format_data(ctx, rec)]
        before = now
    return out


def _format_data(ctx: ExecutionContext, rec: DisplayRecord) -> list[str]:
    """The elements of a set, or the values other than the default one, as a list or as tables."""
    default = rec.default
    if isinstance(rec.data, list):
        cells = {key: "YES" for key in rec.data}
        nothing = "( EMPTY )"
    else:
        cells = {
            key: _number(float(val), rec.decimals, ctx.acronyms)
            for key, val in rec.data.items() if val != default or is_eps(val)
        }
        nothing = "( EMPTY )" if default is None else f"( ALL{_number(default, 3):>12} )"
    if not cells:
        return [" " * 54 + nothing]
    keys = ctx.in_order(cells)
    dim = len(keys[0])
    rows, columns = rec.layout or ((0, 0) if dim == 1 else (min(dim - 1, 2), 1))
    if not rows:
        return _format_list(ctx, keys, cells, columns, isinstance(rec.data, list))
    lines: list[str] = []
    split = max(dim - rows - columns, 0)
    for page, group in groupby(keys, key=lambda key: key[:split]):
        if page:
            lines += [""] * bool(lines) + [
                "  ".join(f"INDEX {n} = {label}" for n, label in enumerate(ctx.spell(page), start=1)), ""]
        if columns:
            lines += _format_table(ctx, list(group), cells, split, split + rows, rec.width)
        else:  # no index left for the headings: a value per line
            shorter = {key[split:]: cells[key] for key in group}
            lines += _format_list(ctx, list(shorter), shorter, 1, isinstance(rec.data, list))
    return lines


def _aligned(ctx: ExecutionContext, keys: Sequence[Sequence[str]]) -> list[str]:
    """The labels of each key joined by dots, every index position in a width of its own."""
    spelled = ctx.spell_all(keys)
    widths = [max(map(len, labels)) for labels in zip(*spelled)]
    return [".".join(label.ljust(width) for label, width in zip(key, widths)) for key in spelled]


def _format_list(
    ctx: ExecutionContext, keys: Sequence[Sequence[str]], cells: Mapping[Any, str], columns: int, is_set: bool
) -> list[str]:
    """Labels with their values, as many on a line as there is room for, or at most ``columns``."""
    items = _aligned(ctx, keys)
    if not is_set:
        width = max(len(cells[key]) for key in keys)
        items = [f"{item} {cells[key]:>{width}}" for item, key in zip(items, keys)]
    fitting = max((ctx.page_width + 5) // (len(items[0]) + 5), 1)
    step = min(columns, fitting) if columns else fitting
    return [",    ".join(items[at:at + step]).rstrip() for at in range(0, len(items), step)]


def _format_table(
    ctx: ExecutionContext, keys: Sequence[Sequence[str]], cells: Mapping[Any, str], first: int, last: int, width: int,
) -> list[str]:
    """A table with the index positions from ``first`` up to ``last`` in the rows and the others in the headings."""
    in_rows, in_columns = [key[first:last] for key in keys], [key[last:] for key in keys]
    rows = {row: n for n, row in enumerate(dict.fromkeys(in_rows))}
    columns = ctx.in_order(set(in_columns))
    pitch = max(width + 2, max(map(len, map(cells.__getitem__, keys))) + 1)  # a long acronym makes the columns wider
    names = _aligned(ctx, list(rows))
    margin = len(names[0])
    headings = ctx.spell_all(columns)
    if all(len(".".join(heading)) <= width for heading in headings):
        headings = [(".".join(heading),) for heading in headings]
    cut = [[label if len(label) <= width else label[:width - 1] + "~" for label in heading] for heading in headings]
    step = max((ctx.page_width - margin) // pitch, 1)
    blocks: list[dict[int, list[str]]] = [{} for _ in range(0, len(columns), step)]  # the cells of each row
    places = {column: divmod(n, step) for n, column in enumerate(columns)}
    blank = " " * pitch
    for key, in_row, in_column in zip(keys, in_rows, in_columns):
        (block, place), row = places[in_column], rows[in_row]
        line = blocks[block].setdefault(row, [names[row]])
        line += [blank] * (place + 1 - len(line))
        line.append(cells[key].rjust(pitch))
    lines: list[str] = []
    for at, block_lines in enumerate(blocks):  # what does not fit on the page goes below, marked by a plus
        for n in range(len(cut[0])):
            head = "   +".ljust(margin) if at and not n else " " * margin
            lines.append((head + "".join(f"{labels[n]:>{pitch}}" for labels in cut[at * step:(at + 1) * step])).rstrip())
        lines += ["", *map("".join, block_lines.values()), ""]
    return lines[:-1]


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

    def _name(name: str) -> str:
        return ctx.names.get(name, name)

    def _joined(keys: Sequence[Any]) -> list[str]:
        """Labels joined by dots, quoted where keys such as a.b, c and a, b.c would look the same."""
        spelled = ctx.spell_all(keys)
        return distinct(spelled, ".".join, lambda key: ".".join(map(quoted_label, key)))

    in_order: dict[tuple[Any, ...], tuple[list[Any], list[Any], list[str]]] = {}

    def _by_label(values: Mapping[Any, Any]) -> dict[str, Any]:
        """Values in the order and spelling of the listing."""
        given = list(values)
        known = in_order.get((len(given), *given[:1]))
        if known is None or known[0] != given:  # often the initial data, the data and a display have the same keys
            keys = ctx.in_order(given)
            known = in_order[(len(given), *given[:1])] = given, keys, _joined(keys)
        return {name: _safe_float(values[k]) for name, k in zip(known[2], known[1])}

    def _serialize_params(pmap: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, p in pmap.items():
            if hasattr(p, "is_scalar") and hasattr(p, "values"):
                out[_name(name)] = {
                    "description": p.description,
                    "domain": [_name(d) for d in p.domain],
                    "is_scalar": p.is_scalar,
                    "values": (
                        _safe_float(p.get(()))
                        if p.is_scalar
                        else _by_label(p.values)
                    ),
                }
            elif isinstance(p, dict):
                base = ctx.params.get(name)
                is_sc = base.is_scalar if base is not None else (list(p.keys()) == [()])
                out[_name(name)] = {
                    "description": base.description if base is not None else "",
                    "domain": [_name(d) for d in base.domain] if base is not None else [],
                    "is_scalar": is_sc,
                    "values": (
                        _safe_float(p.get((), 0.0))
                        if is_sc
                        else _by_label(p)
                    ),
                }
        return out

    sets_out = {
        _name(name): {
            "description": s.description,
            "domain": [_name(d) for d in s.domain],
            "elements": _joined(ctx.in_order(s.elements)),
        }
        for name, s in ctx.sets.items()
    }

    params_out = _serialize_params(ctx.params)
    initial_params_out = _serialize_params(getattr(ctx, "initial_params", ctx.params))

    solves_out = []
    for sr in ctx.solves:
        prob = sr.look()
        res = sr.result
        var_names, eq_names = ctx.full_names(prob.variables), ctx.full_names(prob.equations)
        var_rows = []
        for v in _in_order(ctx, prob.variables):
            var_rows.append({
                "symbol": _name(v.symbol),
                "name": var_names[v.col],
                "indices": list(ctx.spell(v.indices)),
                "type": v.var_type.value,
                "lower": _safe_float(v.lower),
                "level": _safe_float(res.primal[v.col]) if v.col < len(res.primal) else 0.0,
                "upper": _safe_float(v.upper),
                "marginal": _safe_float(res.reduced_costs[v.col]) if v.col < len(res.reduced_costs) else 0.0,
            })
        eq_rows = []
        for eq in _in_order(ctx, prob.equations):
            if eq.sense == EqSense.EQ:
                lo, up = eq.rhs - eq.level_shift, eq.rhs - eq.level_shift
            elif eq.sense == EqSense.LE:
                lo, up = float("-inf"), eq.rhs - eq.level_shift
            elif eq.sense == EqSense.GE:
                lo, up = eq.rhs - eq.level_shift, float("inf")
            else:
                lo, up = float("-inf"), float("inf")
            eq_rows.append({
                "symbol": _name(eq.symbol),
                "name": eq_names[eq.row],
                "indices": list(ctx.spell(eq.indices)),
                "sense": eq.sense.value,
                "lower": _safe_float(lo),
                "level": _safe_float(res.equation_levels[eq.row] - eq.level_shift) if eq.row < len(res.equation_levels) else 0.0,
                "upper": _safe_float(up),
                "marginal": _safe_float(res.duals[eq.row]) if eq.row < len(res.duals) else 0.0,
                "expr": _format_eq_expr(eq, var_names),
            })

        solves_out.append({
            **_lines(sr),
            "model": _name(prob.model_name),
            "type": prob.problem_type.value.upper(),
            "sense": prob.sense.value,
            "objective_var": _name(prob.objective_var),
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
    texts = _format_displays(ctx)
    for d, shown in zip(ctx.displays, texts):
        if isinstance(d.data, dict):
            data_val: Any = _by_label(d.data)
        elif isinstance(d.data, list):
            data_val = _joined(ctx.in_order(d.data))
        elif isinstance(d.data, float):
            data_val = _safe_float(d.data)
        else:
            data_val = d.data
        displays_out.append({**_lines(d), "label": _label(ctx, d), "dim": d.dim, "data": data_val, "text": "\n".join(shown).rstrip()})

    return {
        "title": ctx.title,
        "labels": list(ctx.labels.values()),  # in entry order
        "sets": sets_out,
        "parameters": params_out,
        "initial_parameters": initial_params_out,
        "solves": solves_out,
        "displays": displays_out,
        "listing": generate_listing(ctx, displays=texts),
    }
