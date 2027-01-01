"""External open-source solver adapters (HiGHS, SciPy, GLPK) and LP/MPS exporters."""

from __future__ import annotations

import importlib.util
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

from opengams.errors import SolverError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
    VarType,
    check_complete,
    export_names,
)
from opengams.solvers.base import import_in_thread, interruptible
from opengams.solvers.duality import LinearSolver


def _fmt_float(val: float) -> str:
    """Format a finite float at full IEEE-754 precision with -0.0 normalized to 0.0."""
    f = float(val)
    if f == 0.0:
        f = 0.0
    return repr(f)


def _clean_zero(val: float, tol: float = 1e-12) -> float:
    return 0.0 if abs(val) < tol else float(val)


def _eval_eq_level(eq: Any, primal: list[float]) -> float:
    """Evaluate linear equation level without wiping genuine small non-zero values."""
    val = 0.0
    term_max = 0.0
    for col, coef in eq.linear_coeffs.items():
        term = float(coef) * primal[col]
        val += term
        at = abs(term)
        if at > term_max:
            term_max = at
    if val == 0.0 or (term_max > 0.0 and abs(val) < 1e-14 * term_max):
        return 0.0
    return float(val)


def _compute_obj_shift(
    problem: OptimizationProblem,
    tight_bounds: list[tuple[float, float]],
) -> tuple[Optional[int], float]:
    """Detect a free objective variable with a large constant RHS offset in its single defining equality.

    When z is free and appears only in a single equality `a_z * z + sum a_j x_j = rhs` with a large
    constant offset, substituting z = z' + rhs / a_z eliminates catastrophic cancellation in external
    solvers (e.g. `z =e= 1e10 + 1e-5*y`) without changing the feasible set, optimizer, or duals.
    """
    obj_col = problem.objective_col
    lo, up = tight_bounds[obj_col]
    if math.isfinite(lo) or math.isfinite(up):
        return None, 0.0
    if problem.problem_type == ProblemType.MIP and problem.variables[obj_col].var_type in (
        VarType.BINARY,
        VarType.INTEGER,
    ):
        return None, 0.0
    obj_rows = [
        eq.row
        for eq in problem.equations
        if eq.sense != EqSense.FREE and abs(float(eq.linear_coeffs.get(obj_col, 0.0))) > 0.0
    ]
    if len(obj_rows) != 1:
        return None, 0.0
    eq = problem.equations[obj_rows[0]]
    if eq.sense != EqSense.EQ or eq.rhs == 0.0:
        return None, 0.0
    a_z = float(eq.linear_coeffs.get(obj_col, 0.0))
    if a_z == 0.0:
        return None, 0.0
    shift = float(eq.rhs) / a_z
    if abs(shift) > 1e4:
        return eq.row, shift
    return None, 0.0


def _lp_col_order(problem: OptimizationProblem) -> list[int]:
    """Return IR column indices in exact first-appearance order in export_cplex_lp(problem)."""
    seen: set[int] = set()
    order: list[int] = []

    def _add(col: int) -> None:
        if col not in seen:
            seen.add(col)
            order.append(col)

    _add(problem.objective_col)
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        for col, coef in eq.linear_coeffs.items():
            if float(coef) != 0.0:
                _add(col)
    for v in problem.variables:
        _add(v.col)
    return order


def _lp_row_order(problem: OptimizationProblem) -> list[int]:
    """Return IR row indices for non-FREE rows in export_cplex_lp(problem) order."""
    return [eq.row for eq in problem.equations if eq.sense != EqSense.FREE]


# ---------------------------------------------------------------------------
# Standard LP (CPLEX LP) & MPS Exporters
# ---------------------------------------------------------------------------


# Names that LP or MPS files give a meaning: section names and other keywords, bound types, numbers, and what could be
# read as the exponent of the number before it. Both formats avoid all of them, in any case.
_NOT_PLAIN = re.compile(
    r"(?i)(?:e(?![a-df-z_]).*|(?:inf(?:inity)?|nan)(?:\(.*)?"  # C reads nan(a) as a number, too
    r"|st\.?|s\.t\.?|such|subject|to|that|bounds?|free|fixed"
    r"|min(?:imi[sz]e|imum)?|max(?:imi[sz]e|imum)?|bin(?:ary|aries)?|gen(?:erals?)?|int(?:egers?)?"
    r"|semis?|semi.?continuous|semi.?integers?|sos[12]?|s[12]|sets?|sec|end|lazy|user|cuts?|constraints?|lazycons|usercuts"
    r"|multi.?objectives?|pwl(?:obj|nam|con)?|gencons?|scenarios?|name|rows|columns|rhs|ranges|endata"
    r"|obj(?:sense|sensemax|sensemin|section|name)|marker|intorg|intend|refrow"
    r"|quad(?:obj|s|ratic)?|qmatrix|qsection|qcmatrix|csection|indicators?|branch|priorities"
    r"|[negl]|up|lo|fx|fr|mi|pl|bv|li|ui|sc|si)\Z")
_Names = Callable[[Sequence[Union[VariableIR, EquationIR]]], list[str]]


def _full_names(items: Sequence[Union[VariableIR, EquationIR]]) -> list[str]:
    return [item.full_name for item in items]


def _lp_file_name(name: str) -> str:
    if len(name) > 255 or re.search(r"[^A-Za-z0-9_(),.]", name):
        name = re.sub(r"[^A-Za-z0-9_(),.]", "_", name)[:240]
    return "" if _NOT_PLAIN.match(name) or not re.match("[A-Za-z]", name) else name


def _mps_file_name(name: str) -> str:
    if len(name) > 255 or re.search("[^!-~]", name):
        name = re.sub("[^!-~]", "_", name)[:240]
    return "" if _NOT_PLAIN.match(name) or not re.match("[A-Za-z]", name) else name


def _named(
    problem: OptimizationProblem, names: _Names, legal: Callable[[str], str]
) -> tuple[list[str], list[str], str, list[str]]:
    """Names of the columns and rows of an export, one for the objective row, and the table of changed names."""
    columns, changed = export_names(names(problem.variables), legal, ("MARK0000", "MARK0001", "RHS1", "BND1"), "v")
    rows, changed_rows = export_names(names(problem.equations), legal, ("RHS1", "BND1"), "r")
    objective = "obj"
    while objective in map(str.lower, rows):
        objective += "_"
    return columns, rows, objective, changed + changed_rows


def _check_export(problem: OptimizationProblem, what: str) -> None:
    check_complete(problem)
    if problem.missed:
        raise SolverError(
            f"Cannot export to {what} format: {max(problem.missed)[1]} has only fixed variables and does not hold, and the file would not show that")
    if not problem.is_linear:
        raise SolverError(f"Cannot export nonlinear problem to {what} format")


def export_cplex_lp(problem: OptimizationProblem, names: _Names = _full_names) -> str:
    """Export a linear/MIP OptimizationProblem to standard CPLEX .lp format.

    Names that the format does not allow are changed; a table at the top gives the real ones.
    """
    _check_export(problem, "CPLEX LP")
    if problem.objective_col < 0:
        raise SolverError(f"Cannot export {problem.problem_type.value.upper()} problem to CPLEX LP format")

    include_integrality = problem.problem_type != ProblemType.RMIP
    lines: list[str] = []
    lines.append(f"\\ OpenGAMS LP Export: {' '.join(problem.model_name.split())}")
    lines.append("Minimize" if problem.sense == ObjSense.MIN else "Maximize")
    columns, rows, objective, changed = _named(problem, names, _lp_file_name)
    lines[1:1] = [f"\\ {line}" for line in ["Changed names:"] * bool(changed) + changed]
    obj_name = columns[problem.objective_col]
    lines.append(f" {objective}: {obj_name}")
    lines.append("Subject To")

    for eq, row_name in zip(problem.equations, rows):
        if eq.sense == EqSense.FREE:
            continue
        terms: list[str] = []
        for col, coef in eq.linear_coeffs.items():
            c = float(coef)
            if c == 0.0:
                continue
            vname = columns[col]
            if not terms:
                terms.append(f"{_fmt_float(c)} {vname}")
            else:
                sign = "+" if c >= 0.0 else "-"
                terms.append(f"{sign} {_fmt_float(abs(c))} {vname}")
        lhs = " ".join(terms) if terms else f"0 {obj_name}"
        rel = {"=e=": "=", "=l=": "<=", "=g=": ">="}[eq.sense.value]
        lines.append(f" {row_name}: {lhs} {rel} {_fmt_float(eq.rhs)}")

    lines.append("Bounds")
    binaries: list[str] = []
    generals: list[str] = []
    for v, name in zip(problem.variables, columns):
        lo, up = v.lower, v.upper
        if include_integrality:
            if v.var_type == VarType.BINARY:
                binaries.append(name)
                if lo <= 1.0 and up >= 0.0:
                    lo = max(0.0, lo)
                    up = min(1.0, up)
            elif v.var_type == VarType.INTEGER:
                generals.append(name)

        if not math.isfinite(lo) and not math.isfinite(up):
            lines.append(f" {name} free")
        elif math.isfinite(lo) and math.isfinite(up):
            if lo == up:
                lines.append(f" {name} = {_fmt_float(lo)}")
            else:
                lines.append(f" {_fmt_float(lo)} <= {name} <= {_fmt_float(up)}")
        elif math.isfinite(lo):
            lines.append(f" {name} >= {_fmt_float(lo)}")
        else:
            lines.append(f" -inf <= {name} <= {_fmt_float(up)}")

    if binaries:
        lines.append("Binary")
        lines.append(" " + " ".join(binaries))
    if generals:
        lines.append("General")
        lines.append(" " + " ".join(generals))

    lines.append("End")
    return "\n".join(lines) + "\n"


def export_mps(problem: OptimizationProblem, names: _Names = _full_names) -> str:
    """Export a linear/MIP OptimizationProblem to free MPS format (with OBJSENSE).

    Names that the format does not allow are changed; a table at the top gives the real ones.
    """
    _check_export(problem, "MPS")
    if problem.objective_col < 0:
        raise SolverError(f"Cannot export {problem.problem_type.value.upper()} problem to MPS format")

    include_integrality = problem.problem_type != ProblemType.RMIP
    columns, rows, objective, changed = _named(problem, names, _mps_file_name)
    objective = objective.upper()
    lines = [f"* {line}" for line in ["Changed names:"] * bool(changed) + changed]
    lines.append(f"NAME          {' '.join(problem.model_name.upper().split())[:16]}")
    lines.append("OBJSENSE")
    lines.append(" MIN" if problem.sense == ObjSense.MIN else " MAX")
    lines.append("ROWS")
    lines.append(f" N  {objective}")
    for eq, row_name in zip(problem.equations, rows):
        if eq.sense == EqSense.FREE:
            continue
        code = {"=e=": "E", "=l=": "L", "=g=": "G"}[eq.sense.value]
        lines.append(f" {code}  {row_name}")

    lines.append("COLUMNS")
    col_entries: dict[int, list[tuple[str, float]]] = {v.col: [] for v in problem.variables}
    col_entries[problem.objective_col].append((objective, 1.0))
    for eq, row_name in zip(problem.equations, rows):
        if eq.sense == EqSense.FREE:
            continue
        for col, coef in eq.linear_coeffs.items():
            c = float(coef)
            if c != 0.0:
                col_entries[col].append((row_name, c))

    in_int = False
    for v, name in zip(problem.variables, columns):
        is_disc = include_integrality and v.var_type in (VarType.BINARY, VarType.INTEGER)
        if is_disc and not in_int:
            lines.append("    MARK0000  'MARKER'                 'INTORG'")
            in_int = True
        elif not is_disc and in_int:
            lines.append("    MARK0001  'MARKER'                 'INTEND'")
            in_int = False
        entries = col_entries[v.col]
        if not entries:
            # Ensure column is declared in COLUMNS before BOUNDS
            lines.append(f"    {name:<12} {objective:<12} 0.0")
        else:
            for rname, val in entries:
                lines.append(f"    {name:<12} {rname:<12} {_fmt_float(val)}")
    if in_int:
        lines.append("    MARK0001  'MARKER'                 'INTEND'")

    lines.append("RHS")
    for eq, row_name in zip(problem.equations, rows):
        if eq.sense == EqSense.FREE or float(eq.rhs) == 0.0:
            continue
        lines.append(f"    RHS1         {row_name:<12} {_fmt_float(eq.rhs)}")

    lines.append("BOUNDS")
    for v, name in zip(problem.variables, columns):
        lo, up = v.lower, v.upper
        if include_integrality and v.var_type == VarType.BINARY and lo <= 1.0 and up >= 0.0:
            lo = max(0.0, lo)
            up = min(1.0, up)
        is_fixed = math.isfinite(lo) and math.isfinite(up) and lo == up
        if include_integrality and v.var_type == VarType.BINARY:
            if is_fixed:
                lines.append(f" FX BND1         {name:<12} {_fmt_float(lo)}")
            elif lo == 0.0 and up == 1.0:
                lines.append(f" BV BND1         {name}")
            else:
                if math.isfinite(lo):
                    lines.append(f" LO BND1         {name:<12} {_fmt_float(lo)}")
                else:
                    lines.append(f" MI BND1         {name}")
                if math.isfinite(up):
                    lines.append(f" UP BND1         {name:<12} {_fmt_float(up)}")
                else:
                    lines.append(f" PL BND1         {name}")
        elif not math.isfinite(lo) and not math.isfinite(up):
            lines.append(f" FR BND1         {name}")
        elif is_fixed:
            lines.append(f" FX BND1         {name:<12} {_fmt_float(lo)}")
        else:
            if math.isfinite(lo):
                lines.append(f" LO BND1         {name:<12} {_fmt_float(lo)}")
            else:
                lines.append(f" MI BND1         {name}")
            if math.isfinite(up):
                lines.append(f" UP BND1         {name:<12} {_fmt_float(up)}")
            elif include_integrality and v.var_type == VarType.INTEGER:
                # Prevent MPS readers from defaulting INTORG variables to [0, 1]
                lines.append(f" PL BND1         {name}")

    lines.append("ENDATA")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Pre-solve Discrete Bound Tightening, Row Equilibration, & Gap Helpers
# ---------------------------------------------------------------------------


def _tighten_discrete_bounds(
    problem: OptimizationProblem,
) -> tuple[list[tuple[float, float]], Optional[ModelStatus]]:
    """Intersect binary domains with [0, 1], tighten MIP discrete bounds, and detect bound infeasibility."""
    is_mip = problem.problem_type == ProblemType.MIP
    infeas_status = (
        ModelStatus.INTEGER_INFEASIBLE
        if (is_mip and problem.has_discrete_vars)
        else ModelStatus.INFEASIBLE
    )
    tightened: list[tuple[float, float]] = []
    for v in problem.variables:
        lo = float(v.lower)
        up = float(v.upper)
        if v.var_type == VarType.BINARY:
            lo = max(0.0, lo)
            up = min(1.0, up)
        if is_mip and v.var_type in (VarType.BINARY, VarType.INTEGER):
            if math.isfinite(lo):
                lo = float(math.ceil(lo - 1e-9))
            if math.isfinite(up):
                up = float(math.floor(up + 1e-9))
        if lo > up + 1e-9:
            return tightened, infeas_status
        if lo > up:
            mid = 0.5 * (lo + up)
            lo = mid
            up = mid
        tightened.append((lo, up))
    return tightened, None


def _compute_row_scales(problem: OptimizationProblem) -> list[float]:
    """Compute per-row equilibration scale = max_j |a_ij| (or 1.0 for empty/free rows)."""
    scales: list[float] = []
    for eq in problem.equations:
        if eq.sense == EqSense.FREE or not eq.linear_coeffs:
            scales.append(1.0)
        else:
            max_abs = max(abs(float(c)) for c in eq.linear_coeffs.values())
            scales.append(max_abs if max_abs > 0.0 else 1.0)
    return scales


def _compute_ruiz_scales(
    problem: OptimizationProblem,
    tight_bounds: list[tuple[float, float]],
) -> tuple[list[float], list[float]]:
    """Compute 4-sweep Ruiz row + continuous-column equilibration scales (x_j = z_j / col_scale[j]).

    Discrete variables (BINARY/INTEGER in MIP) keep col_scale = 1.0 so integrality is preserved.
    Continuous variables with extreme bounds or mixed-scale matrix entries are scaled to O(1) so
    external solvers (HiGHS, SciPy) never drop tiny decisive coefficients (e.g. 1e-11*y, 1e-15*y).
    """
    n = problem.num_vars
    m = problem.num_eqs
    is_mip = problem.problem_type == ProblemType.MIP
    obj_col = problem.objective_col

    row_scales = [1.0] * m
    col_scales = [1.0] * n

    scalable = [True] * n
    if is_mip:
        for v in problem.variables:
            if v.var_type in (VarType.BINARY, VarType.INTEGER):
                scalable[v.col] = False

    # Identify single defining equality for free objective variable (if any) so constraint rows
    # determine structural column scales first, then obj_col adapts cleanly to the objective row.
    obj_eq_row: Optional[int] = None
    if scalable[obj_col] and not math.isfinite(tight_bounds[obj_col][0]) and not math.isfinite(tight_bounds[obj_col][1]):
        obj_containing = [
            eq.row for eq in problem.equations
            if eq.sense != EqSense.FREE and abs(float(eq.linear_coeffs.get(obj_col, 0.0))) > 0.0
        ]
        if len(obj_containing) == 1 and problem.equations[obj_containing[0]].sense == EqSense.EQ:
            obj_eq_row = obj_containing[0]

    for j in range(n):
        if not scalable[j]:
            continue
        lo, up = tight_bounds[j]
        finite_mag = 0.0
        if math.isfinite(lo) and lo != 0.0:
            finite_mag = max(finite_mag, abs(lo))
        if math.isfinite(up) and up != 0.0:
            finite_mag = max(finite_mag, abs(up))
        if finite_mag > 0.0 and (finite_mag > 1e4 or finite_mag < 1e-4):
            col_scales[j] = 1.0 / finite_mag

    col_rows_constr_multi: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    col_rows_constr: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    col_rows_all: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    active_rows: list[int] = []
    for eq in problem.equations:
        if eq.sense == EqSense.FREE or not eq.linear_coeffs:
            continue
        is_triv_nonneg = False
        if len(eq.linear_coeffs) == 1 and eq.rhs == 0.0:
            only_c, only_a = next(iter(eq.linear_coeffs.items()))
            lo_c = tight_bounds[only_c][0]
            if lo_c >= 0.0 and ((eq.sense == EqSense.GE and only_a > 0.0) or (eq.sense == EqSense.LE and only_a < 0.0)):
                is_triv_nonneg = True
        active_rows.append(eq.row)
        if not is_triv_nonneg:
            nnz_in_row = sum(1 for v in eq.linear_coeffs.values() if v != 0.0)
            for col, val in eq.linear_coeffs.items():
                if val != 0.0:
                    col_rows_all[col].append((eq.row, float(val)))
                    if eq.row != obj_eq_row:
                        col_rows_constr[col].append((eq.row, float(val)))
                        if nnz_in_row > 1:
                            col_rows_constr_multi[col].append((eq.row, float(val)))

    # Pre-normalize single-variable constraint rows (e.g. `1e6 * x <= 1e6`) by their single
    # coefficient BEFORE the column sweep so redundant row multipliers never distort col_scales[x]
    # and crush `x`'s coefficient in the objective row (e.g. `z = x - 1e6*y; 1e6*x <= 1e6`).
    for r in active_rows:
        if r == obj_eq_row:
            continue
        eq = problem.equations[r]
        nz_vals = [abs(float(v)) for v in eq.linear_coeffs.values() if float(v) != 0.0]
        if len(nz_vals) == 1 and nz_vals[0] > 0.0:
            row_scales[r] = nz_vals[0]

    # Run continuous-column infinity-norm sweep BEFORE row sweep so continuous variables
    # (e.g. 1e6*y or 1e9*y in MIPs) absorb their own scale before row scaling shrinks fixed
    # discrete columns (which must keep col_scale=1.0) or small RHS values.
    for _ in range(4):
        for j in range(n):
            if not scalable[j] or j == obj_col:
                continue
            entries = col_rows_constr_multi[j] or col_rows_constr[j] or col_rows_all[j]
            if not entries:
                continue
            cs = col_scales[j]
            cscale_factor = max(abs(val) / (row_scales[r] * cs) for r, val in entries)
            if cscale_factor > 0.0:
                new_cs = cs * cscale_factor
                lo, up = tight_bounds[j]
                finite_mag = max(
                    abs(lo) if (math.isfinite(lo) and lo != 0.0) else 0.0,
                    abs(up) if (math.isfinite(up) and up != 0.0) else 0.0,
                )
                if finite_mag > 0.0:
                    scaled_bnd = finite_mag * new_cs
                    if scaled_bnd > 1e11:
                        new_cs = 1e11 / finite_mag
                    elif scaled_bnd < 1e-8:
                        new_cs = 1e-8 / finite_mag
                col_scales[j] = new_cs
        for r in active_rows:
            eq = problem.equations[r]
            rs = row_scales[r]
            rmax = max(abs(float(val)) / (rs * col_scales[col]) for col, val in eq.linear_coeffs.items() if val != 0.0)
            if rmax > 0.0:
                row_scales[r] *= rmax

    # Scale free objective variable to match the magnitude of other terms in obj_eq_row
    if obj_eq_row is not None:
        obj_eq = problem.equations[obj_eq_row]
        other_mags = [
            abs(float(val)) / col_scales[col]
            for col, val in obj_eq.linear_coeffs.items()
            if col != obj_col and val != 0.0
        ]
        obj_a = abs(float(obj_eq.linear_coeffs.get(obj_col, 1.0)))
        if other_mags and obj_a > 0.0:
            target_mag = max(other_mags)
            col_scales[obj_col] = obj_a / target_mag

    for r in active_rows:
        eq = problem.equations[r]
        rs = row_scales[r]
        rmax = max(abs(float(val)) / (rs * col_scales[col]) for col, val in eq.linear_coeffs.items() if val != 0.0)
        if rmax > 0.0:
            row_scales[r] *= rmax

    # Safety check: if Ruiz scaling pushed any nonzero coefficient below 1e-11 (risking HiGHS
    # small_matrix_value drops) while the unscaled matrix had min_nz >= 1e-11, fall back to
    # row-only scaling or unscaled matrices.
    def _min_scaled_nz(rscales: list[float], cscales: list[float]) -> float:
        mn = float("inf")
        for r in active_rows:
            eq = problem.equations[r]
            rs = rscales[r]
            for col, val in eq.linear_coeffs.items():
                av = abs(float(val))
                if av > 0.0:
                    sv = av / (rs * cscales[col])
                    if sv < mn:
                        mn = sv
        return mn

    min_scaled = _min_scaled_nz(row_scales, col_scales)
    if min_scaled < 1e-11:
        ones_r = [1.0] * m
        ones_c = [1.0] * n
        min_unscaled = _min_scaled_nz(ones_r, ones_c)
        row_only = _compute_row_scales(problem)
        min_row_only = _min_scaled_nz(row_only, ones_c)
        if min_row_only > min_scaled and min_row_only >= 1e-11:
            return row_only, ones_c
        if min_unscaled > min_scaled:
            return ones_r, ones_c

    return row_scales, col_scales


def _extract_mip_gap(
    obj: Any,
    dual_attr: str = "mip_dual_bound",
    obj_attr: str = "fun",
) -> Optional[float]:
    """Extract relative MIP gap from solver result/info, falling back to dual bound vs objective."""
    raw_gap = getattr(obj, "mip_gap", None)
    if raw_gap is not None:
        try:
            g = float(raw_gap)
            if math.isfinite(g):
                return max(0.0, g)
        except (TypeError, ValueError):
            pass
    dual_b = getattr(obj, dual_attr, None)
    primal_obj = getattr(obj, obj_attr, None)
    if dual_b is not None and primal_obj is not None:
        try:
            db = float(dual_b)
            po = float(primal_obj)
            if math.isfinite(db) and math.isfinite(po):
                diff = abs(po - db)
                if diff <= 1e-12:
                    return 0.0
                return diff / max(1e-10, abs(po))
        except (TypeError, ValueError):
            pass
    return None


# ---------------------------------------------------------------------------
# Optional External Solver Backends (auto-detected if installed)
# ---------------------------------------------------------------------------


class HiGHSSolver(LinearSolver):
    name = "highs"
    description = "HiGHS open-source LP/MIP solver (via highspy)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return importlib.util.find_spec("highspy") is not None

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("highspy is not installed (pip install highspy)")
        highspy = import_in_thread("highspy")

        t0 = time.perf_counter()
        tight_bounds, infeas_status = _tighten_discrete_bounds(problem)
        if infeas_status is not None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=infeas_status,
                solve_time=time.perf_counter() - t0,
                message="Infeasible variable bounds or discrete domain",
            )

        opts = problem.options or {}
        k_error = getattr(getattr(highspy, "HighsStatus", None), "kError", None)
        k_warning = getattr(getattr(highspy, "HighsStatus", None), "kWarning", None)
        inf = highspy.kHighsInf
        is_mip = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP

        obj_shift_row, obj_shift = _compute_obj_shift(problem, tight_bounds)
        ruiz_r, ruiz_c = _compute_ruiz_scales(problem, tight_bounds)

        def _build_and_run_highs(
            r_scales: list[float], c_scales: list[float]
        ) -> tuple[Any, Any, Any, bool]:
            h = highspy.Highs()
            h.silent()
            h.setOptionValue("primal_feasibility_tolerance", 1e-9)
            h.setOptionValue("dual_feasibility_tolerance", 1e-9)
            h.setOptionValue("mip_feasibility_tolerance", 1e-9)
            if opts.get("_without_presolve"):
                h.setOptionValue("presolve", "off")
            # HiGHS enforces small_matrix_value >= 1e-12 (values below 1e-12 are rejected and revert to 1e-9)
            h.setOptionValue("small_matrix_value", 1e-12)
            if "reslim" in opts and opts["reslim"] is not None:
                h.setOptionValue("time_limit", float(opts["reslim"]))
            if "optcr" in opts and opts["optcr"] is not None:
                h.setOptionValue("mip_rel_gap", float(opts["optcr"]))
            if "optca" in opts and opts["optca"] is not None:
                h.setOptionValue("mip_abs_gap", float(opts["optca"]))
            if "iterlim" in opts and opts["iterlim"] is not None:
                h.setOptionValue("simplex_iteration_limit", int(opts["iterlim"]))
            if opts.get("nodlim"):
                h.setOptionValue("mip_max_nodes", int(opts["nodlim"]))
            if threads := int(opts.get("threads") or 0):  # -n leaves n processors free
                cpus = os.cpu_count() or 1
                h.setOptionValue("threads", min(threads, cpus) if threads > 0 else max(1, cpus + threads))
            elif not is_mip:  # HiGHS solves an LP on one thread anyway, and starting the others takes longer than a small one
                h.setOptionValue("threads", 1)

            def _check_status(st: Any, op_name: str) -> None:
                if k_error is not None and st == k_error:
                    raise SolverError(f"HiGHS {op_name} returned error status: {st}")

            h.changeObjectiveSense(
                highspy.ObjSense.kMinimize
                if problem.sense == ObjSense.MIN
                else highspy.ObjSense.kMaximize
            )
            for v, (tlo, tup) in zip(problem.variables, tight_bounds):
                cs = c_scales[v.col]
                lo = (tlo * cs) if math.isfinite(tlo) else -inf
                up = (tup * cs) if math.isfinite(tup) else inf
                _check_status(h.addVar(lo, up), f"addVar({v.full_name})")
            _check_status(
                h.changeColCost(problem.objective_col, 1.0 / c_scales[problem.objective_col]),
                "changeColCost",
            )
            if is_mip:
                for v in problem.variables:
                    if v.var_type in (VarType.BINARY, VarType.INTEGER):
                        _check_status(
                            h.changeColIntegrality(v.col, highspy.HighsVarType.kInteger),
                            f"changeColIntegrality({v.full_name})",
                        )

            dropped_coeff = False
            for eq in problem.equations:
                scale = r_scales[eq.row]
                eff_rhs = 0.0 if (obj_shift_row is not None and eq.row == obj_shift_row) else float(eq.rhs)
                if eq.sense == EqSense.EQ:
                    rhs_s = eff_rhs / scale
                    rlo, rup = rhs_s, rhs_s
                elif eq.sense == EqSense.LE:
                    rlo, rup = -inf, eff_rhs / scale
                elif eq.sense == EqSense.GE:
                    rlo, rup = eff_rhs / scale, inf
                else:
                    rlo, rup = -inf, inf
                cols = [int(c) for c, val in eq.linear_coeffs.items() if float(val) != 0.0]
                vals = [float(eq.linear_coeffs[c]) / (scale * c_scales[c]) for c in cols]
                if any(0.0 < abs(v) <= 1e-12 for v in vals):
                    dropped_coeff = True
                st_row = h.addRow(rlo, rup, len(cols), cols, vals)
                _check_status(st_row, f"addRow({eq.full_name})")
                if k_warning is not None and st_row == k_warning:
                    dropped_coeff = True

            if dropped_coeff:
                return None, None, None, True
            if "_deadline" in opts:
                h.setOptionValue("time_limit", max(0.0, float(opts["_deadline"]) - time.perf_counter()))

            def run() -> None:
                h.run()
                # The workers that HiGHS keeps for this thread end here: on Windows, they could block the end of the thread
                getattr(highspy.Highs, "resetGlobalScheduler", lambda blocking: None)(True)

            interruptible(run, stop=lambda: h.setOptionValue("time_limit", 0.0))
            return h.getModelStatus(), h.getSolution(), h.getInfo(), False

        row_scales, col_scales = ruiz_r, ruiz_c
        status, sol, info, dropped = _build_and_run_highs(row_scales, col_scales)
        if dropped:
            # Retry unscaled if Ruiz equilibration triggered a small-coefficient drop
            ones_r = [1.0] * problem.num_eqs
            ones_c = [1.0] * problem.num_vars
            if row_scales != ones_r or col_scales != ones_c:
                row_scales, col_scales = ones_r, ones_c
                status, sol, info, dropped = _build_and_run_highs(row_scales, col_scales)
        if dropped:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                model_status=ModelStatus.ERROR_UNKNOWN,
                solve_time=time.perf_counter() - t0,
                message="HiGHS dropped nonzero matrix coefficient(s) at or below small_matrix_value=1e-12",
            )

        return _interpret_highs_result(
            problem=problem,
            highspy_mod=highspy,
            status=status,
            sol=sol,
            info=info,
            elapsed=time.perf_counter() - t0,
            solver_name=self.name,
            row_scales=row_scales,
            col_scales=col_scales,
            obj_shift=obj_shift,
        )


def _interpret_highs_result(
    problem: OptimizationProblem,
    highspy_mod: Any,
    status: Any,
    sol: Any,
    info: Any,
    elapsed: float,
    solver_name: str,
    row_scales: Optional[list[float]] = None,
    col_scales: Optional[list[float]] = None,
    obj_shift: float = 0.0,
) -> SolveResult:
    """Translate HiGHS status, primal, dual, and reduced cost vectors to SolveResult."""
    is_mip = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP
    ms_enum = highspy_mod.HighsModelStatus
    k_opt = ms_enum.kOptimal
    k_infeas = ms_enum.kInfeasible
    k_unbnd = ms_enum.kUnbounded
    k_unbnd_inf = ms_enum.kUnboundedOrInfeasible
    k_time = getattr(ms_enum, "kTimeLimit", None)
    k_iter = getattr(ms_enum, "kIterationLimit", None)
    k_nodes = getattr(ms_enum, "kSolutionLimit", None)  # also what a node limit ends with
    gave_up = [getattr(ms_enum, name, None) for name in ("kUnknown", "kSolveError", "kPresolveError", "kPostsolveError")]

    col_values = list(getattr(sol, "col_value", ()))
    col_duals = list(getattr(sol, "col_dual", ()))
    row_duals = list(getattr(sol, "row_dual", ()))

    mip_gap = (
        _extract_mip_gap(info, dual_attr="mip_dual_bound", obj_attr="objective_function_value")
        if is_mip
        else None
    )

    sol_status_enum = getattr(highspy_mod, "SolutionStatus", None)
    if sol_status_enum is not None and hasattr(info, "primal_solution_status"):
        has_primal = (
            len(col_values) == problem.num_vars
            and info.primal_solution_status == sol_status_enum.kSolutionStatusFeasible
        )
    else:
        has_primal = len(col_values) == problem.num_vars and status in (k_opt, k_time, k_iter)

    solve_status = SolveStatus.NORMAL_COMPLETION
    if status == k_opt:
        if is_mip and mip_gap is not None and mip_gap > 1e-9:
            mstat = ModelStatus.INTEGER_SOLUTION
        else:
            mstat = ModelStatus.OPTIMAL
    elif status == k_infeas:
        mstat = ModelStatus.INTEGER_INFEASIBLE if is_mip else ModelStatus.INFEASIBLE
    elif status == k_unbnd:
        mstat = ModelStatus.UNBOUNDED
    elif status == k_unbnd_inf:
        mstat = ModelStatus.ERROR_UNKNOWN
    elif status is not None and status in gave_up:  # perhaps at a point that is feasible
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
    elif k_time is not None and status == k_time:
        solve_status = SolveStatus.RESOURCE_INTERRUPT
        if has_primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_mip else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    elif k_nodes is not None and status == k_nodes:
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.INTEGER_SOLUTION if has_primal else ModelStatus.NO_SOLUTION
    elif k_iter is not None and status == k_iter:
        solve_status = SolveStatus.ITERATION_INTERRUPT
        if has_primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_mip else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    else:
        mstat = ModelStatus.NO_SOLUTION

    cscales = col_scales if (col_scales is not None and len(col_scales) == problem.num_vars) else [1.0] * problem.num_vars
    keep_primal = (
        mstat in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION, ModelStatus.INTERMEDIATE_NONOPTIMAL)
        and len(col_values) == problem.num_vars and (status not in gave_up or has_primal)
    )
    primal = [_clean_zero(float(v)) / cscales[j] for j, v in enumerate(col_values)] if keep_primal else []
    if primal and obj_shift != 0.0:
        primal[problem.objective_col] += obj_shift
    eq_levels = [_eval_eq_level(eq, primal) for eq in problem.equations] if primal else []

    rc: list[float] = []
    duals: list[float] = []
    if mstat == ModelStatus.OPTIMAL and not is_mip:
        if len(col_duals) == problem.num_vars:
            rc = [_clean_zero(float(v), 1e-10) * cscales[j] for j, v in enumerate(col_duals)]
        if len(row_duals) == problem.num_eqs:
            scales = row_scales if (row_scales is not None and len(row_scales) == problem.num_eqs) else [1.0] * problem.num_eqs
            duals = [
                0.0
                if eq.sense == EqSense.FREE
                else _clean_zero(row_duals[eq.row], 1e-11) / scales[eq.row]
                for eq in problem.equations
            ]

    obj_val: Optional[float] = None
    if primal:
        obj_val = primal[problem.objective_col]
    elif mstat in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION) and hasattr(info, "objective_function_value"):
        obj_val = float(info.objective_function_value) + obj_shift
    bound = float(getattr(info, "mip_dual_bound", math.nan)) + obj_shift if is_mip else math.nan

    return SolveResult(
        solver_name=solver_name,
        solve_status=solve_status,
        model_status=mstat,
        objective_value=obj_val,
        primal=primal,
        reduced_costs=rc,
        equation_levels=eq_levels,
        duals=duals,
        iterations=int(getattr(info, "simplex_iteration_count", 0)),
        nodes=max(0, int(getattr(info, "mip_node_count", 0))),  # -1 for an LP
        solve_time=elapsed,
        mip_gap=mip_gap,
        best_bound=bound if math.isfinite(bound) else None,
        message=str(status),
    )


def _extract_scipy_lp_duals(
    problem: OptimizationProblem,
    res: Any,
    sense_sign: float,
    eq_row_indices: list[int],
    ub_row_info: list[tuple[int, float]],
    row_scales: Optional[list[float]] = None,
    col_scales: Optional[list[float]] = None,
) -> tuple[list[float], list[float]]:
    """Extract GAMS-convention equation duals and variable reduced costs from SciPy linprog result."""
    scales = row_scales if (row_scales is not None and len(row_scales) == problem.num_eqs) else [1.0] * problem.num_eqs
    cscales = col_scales if (col_scales is not None and len(col_scales) == problem.num_vars) else [1.0] * problem.num_vars
    duals = [0.0] * problem.num_eqs
    eqlin = getattr(res, "eqlin", None)
    if eqlin is not None and getattr(eqlin, "marginals", None) is not None:
        eq_margs = eqlin.marginals
        for k, ir_row in enumerate(eq_row_indices):
            if k < len(eq_margs):
                duals[ir_row] = _clean_zero(sense_sign * float(eq_margs[k]), 1e-11) / scales[ir_row]

    ineqlin = getattr(res, "ineqlin", None)
    if ineqlin is not None and getattr(ineqlin, "marginals", None) is not None:
        ub_margs = ineqlin.marginals
        for k, (ir_row, row_sign) in enumerate(ub_row_info):
            if k < len(ub_margs):
                duals[ir_row] = _clean_zero(sense_sign * row_sign * float(ub_margs[k]), 1e-11) / scales[ir_row]

    # Ensure =n= (FREE) rows always have 0.0 dual
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            duals[eq.row] = 0.0

    reduced_costs = [0.0] * problem.num_vars
    lo_obj = getattr(res, "lower", None)
    up_obj = getattr(res, "upper", None)
    lo_margs = getattr(lo_obj, "marginals", None) if lo_obj is not None else None
    up_margs = getattr(up_obj, "marginals", None) if up_obj is not None else None
    if lo_margs is not None or up_margs is not None:
        for j in range(problem.num_vars):
            lm = float(lo_margs[j]) if (lo_margs is not None and j < len(lo_margs)) else 0.0
            um = float(up_margs[j]) if (up_margs is not None and j < len(up_margs)) else 0.0
            reduced_costs[j] = _clean_zero(sense_sign * (lm + um), 1e-10) * cscales[j]

    return duals, reduced_costs


def _highs_gave_up(res: Any) -> bool:
    """Whether HiGHS, called by SciPy, ended in a status that says nothing about the model."""
    return re.search(r"model_status is (Unknown|\w+ error)", str(getattr(res, "message", "")), re.IGNORECASE) is not None


def _interpret_scipy_mip_result(
    problem: OptimizationProblem,
    res: Any,
    elapsed: float,
    solver_name: str,
    col_scales: Optional[list[float]] = None,
    obj_shift: float = 0.0,
) -> SolveResult:
    """Map SciPy milp OptimizeResult status codes accurately to OpenGAMS SolveResult."""
    cscales = col_scales if (col_scales is not None and len(col_scales) == problem.num_vars) else [1.0] * problem.num_vars
    status = int(getattr(res, "status", -1))
    has_x = getattr(res, "x", None) is not None and len(res.x) == problem.num_vars
    mip_gap = _extract_mip_gap(res, dual_attr="mip_dual_bound", obj_attr="fun")

    if status == 0:
        sstat = SolveStatus.NORMAL_COMPLETION
        if mip_gap is not None and mip_gap > 1e-9:
            mstat = ModelStatus.INTEGER_SOLUTION
        else:
            mstat = ModelStatus.OPTIMAL
    elif status == 1:
        sstat = SolveStatus.RESOURCE_INTERRUPT
        mstat = ModelStatus.INTEGER_SOLUTION if has_x else ModelStatus.NO_SOLUTION
    elif status == 2:
        sstat = SolveStatus.NORMAL_COMPLETION
        mstat = ModelStatus.INTEGER_INFEASIBLE
    elif status == 3:
        sstat = SolveStatus.NORMAL_COMPLETION
        mstat = ModelStatus.UNBOUNDED
    else:
        sstat = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.NO_SOLUTION if not has_x else ModelStatus.ERROR_UNKNOWN
        if _highs_gave_up(res):
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL

    keep_primal = mstat in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION) and has_x
    primal = [_clean_zero(float(x)) / cscales[j] for j, x in enumerate(res.x)] if keep_primal else []
    if primal and obj_shift != 0.0:
        primal[problem.objective_col] += obj_shift
    eq_levels = [_eval_eq_level(eq, primal) for eq in problem.equations] if primal else []
    dual_bound = getattr(res, "mip_dual_bound", None)
    bound = math.nan if dual_bound is None else (  # SciPy minimizes
        (1.0 if problem.sense == ObjSense.MIN else -1.0) * float(dual_bound) + obj_shift)

    return SolveResult(
        solver_name=solver_name,
        solve_status=sstat,
        model_status=mstat,
        objective_value=primal[problem.objective_col] if primal else None,
        primal=primal,
        equation_levels=eq_levels,
        nodes=int(getattr(res, "mip_node_count", None) or 0),
        solve_time=elapsed,
        mip_gap=mip_gap,
        best_bound=bound if math.isfinite(bound) else None,
        message=str(getattr(res, "message", "")),
    )


def run_scipy(call: Callable[[], Any]) -> Any:
    """``interruptible`` for milp and linprog, which offer no way to stop them."""
    threads: list[int] = []

    def run() -> Any:
        threads.append(threading.get_ident())
        try:
            return call()
        finally:
            threads.clear()  # the next thread can get the same number

    def stop() -> None:
        # The HiGHS of SciPy is a local variable. Left alone, it could crash when the program ends before it.
        frame = sys._current_frames().get(threads[0]) if threads else None
        while frame is not None and frame.f_code.co_name != "_highs_wrapper":
            frame = frame.f_back
        if frame is not None:
            frame.f_locals["highs"].setOptionValue("time_limit", 0.0)

    return interruptible(run, stop)


class SciPySolver(LinearSolver):
    name = "scipy"
    description = "SciPy HiGHS LP/MIP solver (via scipy.optimize)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return importlib.util.find_spec("scipy") is not None and importlib.util.find_spec("numpy") is not None

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("scipy/numpy is not installed (pip install scipy)")
        import_in_thread("scipy.optimize")
        import numpy as np  # type: ignore
        from scipy.optimize import Bounds, LinearConstraint, linprog, milp  # type: ignore

        t0 = time.perf_counter()
        tight_bounds, infeas_status = _tighten_discrete_bounds(problem)
        if infeas_status is not None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=infeas_status,
                solve_time=time.perf_counter() - t0,
                message="Infeasible variable bounds or discrete domain",
            )

        n = problem.num_vars
        m = problem.num_eqs
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        opts = problem.options or {}

        obj_shift_row, obj_shift = _compute_obj_shift(problem, tight_bounds)
        has_int = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP

        # For SciPy MIPs, bypass Ruiz scaling on well-conditioned models (presolve=False handles
        # ordinary 1e+-3 MIPs cleanly without scaling distortion) and apply Ruiz only when extreme
        # coefficients or bounds are present (e.g. k=1e6 / k=1e9 MIPs).
        use_ruiz = True
        if has_int:
            min_nz = float("inf")
            max_nz = 0.0
            for eq in problem.equations:
                if eq.sense == EqSense.FREE:
                    continue
                for val in eq.linear_coeffs.values():
                    av = abs(float(val))
                    if av > 0.0:
                        min_nz = min(min_nz, av)
                        max_nz = max(max_nz, av)
            has_extreme_bnd = any(
                (math.isfinite(b) and b != 0.0 and (abs(b) > 1e5 or abs(b) < 1e-5))
                for lo_b, up_b in tight_bounds
                for b in (lo_b, up_b)
            )
            use_ruiz = (
                (max_nz > 0.0 and (min_nz < 1e-5 or max_nz > 1e5 or (max_nz / min_nz) >= 1e5))
                or has_extreme_bnd
            )

        if use_ruiz:
            row_scales, col_scales = _compute_ruiz_scales(problem, tight_bounds)
        else:
            row_scales, col_scales = [1.0] * m, [1.0] * n

        # Guard against SciPy/HiGHS default small_matrix_value=1e-9 dropping tiny scaled entries:
        # if Ruiz scaling creates a <= 1e-9 coefficient, retry with row-only scaling, then unscaled,
        # and return ERROR_UNKNOWN only if all three still have a <= 1e-9 nonzero entry.
        def _has_tiny_scipy_coeff(rscales: list[float], cscales: list[float]) -> bool:
            for eq in problem.equations:
                if eq.sense == EqSense.FREE:
                    continue
                sc = rscales[eq.row]
                for col, coef in eq.linear_coeffs.items():
                    if coef != 0.0 and abs(float(coef) / (sc * cscales[col])) <= 1e-9:
                        return True
            return False

        if _has_tiny_scipy_coeff(row_scales, col_scales):
            ones_c = [1.0] * n
            row_only = _compute_row_scales(problem)
            if not _has_tiny_scipy_coeff(row_only, ones_c):
                row_scales, col_scales = row_only, ones_c
            else:
                ones_r = [1.0] * m
                if not _has_tiny_scipy_coeff(ones_r, ones_c):
                    row_scales, col_scales = ones_r, ones_c
                else:
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                        model_status=ModelStatus.ERROR_UNKNOWN,
                        solve_time=time.perf_counter() - t0,
                        message="SciPy/HiGHS matrix coefficient at or below 1e-9 small_matrix_value threshold",
                    )

        c = np.zeros(n)
        c[problem.objective_col] = sense_sign / col_scales[problem.objective_col]

        lo = np.array(
            [b[0] * col_scales[j] if math.isfinite(b[0]) else b[0] for j, b in enumerate(tight_bounds)],
            dtype=float,
        )
        up = np.array(
            [b[1] * col_scales[j] if math.isfinite(b[1]) else b[1] for j, b in enumerate(tight_bounds)],
            dtype=float,
        )

        if has_int:
            A = np.zeros((m, n))
            lb = np.full(m, -np.inf)
            ub = np.full(m, np.inf)
            for eq in problem.equations:
                scale = row_scales[eq.row]
                eff_rhs = 0.0 if (obj_shift_row is not None and eq.row == obj_shift_row) else float(eq.rhs)
                for col, coef in eq.linear_coeffs.items():
                    A[eq.row, col] = coef / (scale * col_scales[col])
                if eq.sense == EqSense.EQ:
                    lb[eq.row] = eff_rhs / scale
                    ub[eq.row] = eff_rhs / scale
                elif eq.sense == EqSense.LE:
                    ub[eq.row] = eff_rhs / scale
                elif eq.sense == EqSense.GE:
                    lb[eq.row] = eff_rhs / scale

            integrality = np.array([
                1 if v.var_type in (VarType.BINARY, VarType.INTEGER) else 0
                for v in problem.variables
            ])
            mip_options: dict[str, Any] = {"presolve": False}
            if "reslim" in opts and opts["reslim"] is not None:
                mip_options["time_limit"] = float(opts["reslim"])
            if "optcr" in opts and opts["optcr"] is not None:
                mip_options["mip_rel_gap"] = float(opts["optcr"])
            if opts.get("nodlim"):
                mip_options["node_limit"] = int(opts["nodlim"])

            constraints = LinearConstraint(A, lb, ub) if m > 0 else ()
            res = run_scipy(lambda: milp(
                c=c,
                integrality=integrality,
                bounds=Bounds(lo, up),
                constraints=constraints,
                options=mip_options,
            ))
            return _interpret_scipy_mip_result(
                problem,
                res,
                time.perf_counter() - t0,
                self.name,
                col_scales=col_scales,
                obj_shift=obj_shift,
            )

        # LP via linprog (HiGHS) with Ruiz row + column equilibration
        A_ub_rows: list[list[float]] = []
        b_ub_vals: list[float] = []
        ub_row_info: list[tuple[int, float]] = []
        A_eq_rows: list[list[float]] = []
        b_eq_vals: list[float] = []
        eq_row_indices: list[int] = []

        for eq in problem.equations:
            if eq.sense == EqSense.FREE:
                continue
            scale = row_scales[eq.row]
            eff_rhs = 0.0 if (obj_shift_row is not None and eq.row == obj_shift_row) else float(eq.rhs)
            row = [eq.linear_coeffs.get(j, 0.0) / (scale * col_scales[j]) for j in range(n)]
            rhs_s = eff_rhs / scale
            if eq.sense == EqSense.EQ:
                A_eq_rows.append(row)
                b_eq_vals.append(rhs_s)
                eq_row_indices.append(eq.row)
            elif eq.sense == EqSense.LE:
                A_ub_rows.append(row)
                b_ub_vals.append(rhs_s)
                ub_row_info.append((eq.row, 1.0))
            elif eq.sense == EqSense.GE:
                A_ub_rows.append([-x for x in row])
                b_ub_vals.append(-rhs_s)
                ub_row_info.append((eq.row, -1.0))

        lp_options: dict[str, Any] = {
            "primal_feasibility_tolerance": 1e-9,
            "dual_feasibility_tolerance": 1e-9,
        }
        if "reslim" in opts and opts["reslim"] is not None:
            lp_options["time_limit"] = float(opts["reslim"])
        if "iterlim" in opts and opts["iterlim"] is not None:
            lp_options["maxiter"] = int(opts["iterlim"])

        res = run_scipy(lambda: linprog(
            c=c,
            A_ub=A_ub_rows or None,
            b_ub=b_ub_vals or None,
            A_eq=A_eq_rows or None,
            b_eq=b_eq_vals or None,
            bounds=list(zip(lo.tolist(), up.tolist())),
            method="highs",
            options=lp_options,
        ))

        status = int(getattr(res, "status", -1))
        has_x = getattr(res, "x", None) is not None and len(res.x) == n
        if status == 0:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.OPTIMAL
        elif status == 1:
            msg_low = str(getattr(res, "message", "")).lower()
            sstat = SolveStatus.RESOURCE_INTERRUPT if "time" in msg_low else SolveStatus.ITERATION_INTERRUPT
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if has_x else ModelStatus.NO_SOLUTION
        elif status == 2:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.INFEASIBLE
        elif status == 3:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.UNBOUNDED
        else:
            sstat = SolveStatus.TERMINATED_BY_SOLVER
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if _highs_gave_up(res) else ModelStatus.ERROR_UNKNOWN

        primal = (
            [_clean_zero(float(x)) / col_scales[j] for j, x in enumerate(res.x)]
            if (mstat == ModelStatus.OPTIMAL and has_x)
            else []
        )
        if primal and obj_shift != 0.0:
            primal[problem.objective_col] += obj_shift
        eq_levels = [_eval_eq_level(eq, primal) for eq in problem.equations] if primal else []
        duals: list[float] = []
        reduced_costs: list[float] = []
        if mstat == ModelStatus.OPTIMAL:
            duals, reduced_costs = _extract_scipy_lp_duals(
                problem,
                res,
                sense_sign,
                eq_row_indices,
                ub_row_info,
                row_scales=row_scales,
                col_scales=col_scales,
            )

        return SolveResult(
            solver_name=self.name,
            solve_status=sstat,
            model_status=mstat,
            objective_value=primal[problem.objective_col] if primal else None,
            primal=primal,
            reduced_costs=reduced_costs,
            equation_levels=eq_levels,
            duals=duals,
            iterations=int(getattr(res, "nit", 0)),
            solve_time=time.perf_counter() - t0,
            message=str(getattr(res, "message", "")),
        )


def _parse_glpk_names_from_output(out_text: str) -> tuple[Optional[list[int]], Optional[list[int]]]:
    """Extract exact GLPK 1-based row/col index -> IR row/col index maps from `glpsol -o` text."""
    row_map: dict[int, int] = {}
    col_map: dict[int, int] = {}
    row_re = re.compile(r"^\s*(\d+)\s+r(\d+)\b")
    col_re = re.compile(r"^\s*(\d+)\s+v(\d+)\b")
    for line in out_text.splitlines():
        rm = row_re.match(line)
        if rm:
            row_map[int(rm.group(1)) - 1] = int(rm.group(2))
            continue
        cm = col_re.match(line)
        if cm:
            col_map[int(cm.group(1)) - 1] = int(cm.group(2))
    rows = [row_map[i] for i in range(len(row_map))] if row_map and all(i in row_map for i in range(len(row_map))) else None
    cols = [col_map[i] for i in range(len(col_map))] if col_map and all(i in col_map for i in range(len(col_map))) else None
    return rows, cols


class GLPKCliSolver(LinearSolver):
    name = "glpk"
    description = "GNU Linear Programming Kit (via glpsol CLI)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return shutil.which("glpsol") is not None

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("glpsol executable not found in PATH")
        t0 = time.perf_counter()
        tight_bounds, infeas_status = _tighten_discrete_bounds(problem)
        if infeas_status is not None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=infeas_status,
                solve_time=time.perf_counter() - t0,
                message="Infeasible variable bounds or discrete domain",
            )

        opts = problem.options or {}
        is_mip = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP

        # Export using tightened bounds so GLPK respects intersected binary/integer domains
        from dataclasses import replace

        tight_vars = [
            replace(v, lower=tlo, upper=tup)
            for v, (tlo, tup) in zip(problem.variables, tight_bounds)
        ]
        tight_problem = replace(problem, variables=tight_vars)

        with tempfile.TemporaryDirectory() as tmp:
            lp_path = Path(tmp) / "model.lp"
            sol_path = Path(tmp) / "solution.txt"
            out_path = Path(tmp) / "report.txt"
            lp_path.write_text(export_cplex_lp(tight_problem, lambda items: [item.lp_name for item in items]), encoding="utf-8")

            cmd = ["glpsol", "--lp", str(lp_path), "-w", str(sol_path), "-o", str(out_path)]
            if "reslim" in opts and opts["reslim"] is not None:
                tmlim = max(1, int(math.ceil(float(opts["reslim"]))))
                cmd.extend(["--tmlim", str(tmlim)])
            if is_mip and "optcr" in opts and opts["optcr"] is not None:
                cmd.extend(["--mipgap", repr(float(opts["optcr"]))])

            # The presolver of GLPK 5.0 aborts for some bounds that are nearly equal
            for without_presolver in ([], ["--nopresol", "--nointopt"] if is_mip else ["--nopresol"]):
                proc = subprocess.run(cmd + without_presolver, capture_output=True, text=True, check=False)
                printed = f"{proc.stdout}\n{proc.stderr}"
                has_crashed = "Assertion failed" in printed or "Error detected in file" in printed
                if not has_crashed:
                    break
            if has_crashed:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.INTERNAL_ERROR,
                    model_status=ModelStatus.ERROR_UNKNOWN,
                    solve_time=time.perf_counter() - t0,
                    message=f"glpsol crashed, also without its presolver: {printed.strip()[-300:]}",
                )
            if not sol_path.exists():
                raise SolverError(f"glpsol failed: {proc.stderr or proc.stdout}")

            parsed_rows: Optional[list[int]] = None
            parsed_cols: Optional[list[int]] = None
            if out_path.exists():
                parsed_rows, parsed_cols = _parse_glpk_names_from_output(
                    out_path.read_text(encoding="utf-8", errors="replace")
                )

            col_order = parsed_cols if parsed_cols is not None else _lp_col_order(problem)
            row_order = parsed_rows if parsed_rows is not None else _lp_row_order(problem)
            timed_out = "TIME LIMIT EXCEEDED" in (proc.stdout + "\n" + proc.stderr).upper()

            result = _parse_glpk_solution(
                problem=problem,
                sol_text=sol_path.read_text(encoding="utf-8"),
                elapsed=time.perf_counter() - t0,
                solver_name=self.name,
                col_order=col_order,
                row_order=row_order,
                timed_out=timed_out,
            )
            # With its presolver, GLPK only prints that there is no solution; the solution file calls it undefined
            if result.model_status == ModelStatus.NO_SOLUTION and not timed_out:
                if re.search(r"HAS NO (PRIMAL |INTEGER )?FEASIBLE SOLUTION", proc.stdout):
                    result.model_status = ModelStatus.INTEGER_INFEASIBLE if is_mip else ModelStatus.INFEASIBLE
                elif re.search(r"HAS (NO DUAL FEASIBLE|UNBOUNDED( PRIMAL)?) SOLUTION", proc.stdout):
                    result.model_status = ModelStatus.UNBOUNDED  # if it is feasible, which is checked
            return result


def _parse_glpk_solution(
    problem: OptimizationProblem,
    sol_text: str,
    elapsed: float,
    solver_name: str,
    col_order: Optional[list[int]] = None,
    row_order: Optional[list[int]] = None,
    timed_out: bool = False,
) -> SolveResult:
    """Parse GLPK `-w` (`glp_write_sol` / `glp_write_mip`) solution files accurately."""
    lines = [ln.strip() for ln in sol_text.splitlines() if ln.strip() and not ln.startswith("c ")]
    col_map = col_order if col_order is not None else list(range(problem.num_vars))
    row_map = row_order if row_order is not None else _lp_row_order(problem)

    sol_kind = ""
    mstat = ModelStatus.NO_SOLUTION
    sstat = SolveStatus.RESOURCE_INTERRUPT if timed_out else SolveStatus.NORMAL_COMPLETION
    primal = [0.0] * problem.num_vars
    reduced_costs = [0.0] * problem.num_vars
    duals = [0.0] * problem.num_eqs

    for ln in lines:
        parts = ln.split()
        tag = parts[0]
        if tag == "s" and len(parts) >= 5:
            sol_kind = parts[1].lower()
            if sol_kind == "bas":
                # Format: s bas <m> <n> <p_stat> <d_stat> <obj_val>
                p_stat = parts[4].lower()
                d_stat = parts[5].lower() if len(parts) >= 6 else ""
                if timed_out:
                    if p_stat == "f":
                        mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
                    else:
                        mstat = ModelStatus.INTERMEDIATE_INFEASIBLE
                elif p_stat == "o" or (p_stat == "f" and d_stat == "f"):
                    mstat = ModelStatus.OPTIMAL
                elif p_stat == "f" and d_stat in ("n", "i"):
                    mstat = ModelStatus.UNBOUNDED
                elif p_stat == "f":
                    mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
                elif p_stat in ("n", "i"):
                    mstat = ModelStatus.INFEASIBLE
                else:
                    mstat = ModelStatus.NO_SOLUTION
            elif sol_kind == "mip":
                # Format: s mip <m> <n> <status> <obj_val>
                st = parts[4].lower()
                if timed_out:
                    if st == "f":
                        mstat = ModelStatus.INTEGER_SOLUTION
                    else:
                        mstat = ModelStatus.INTERMEDIATE_INFEASIBLE
                elif st == "o":
                    mstat = ModelStatus.OPTIMAL
                elif st == "f":
                    mstat = ModelStatus.INTEGER_SOLUTION
                elif st in ("n", "i"):
                    mstat = ModelStatus.INTEGER_INFEASIBLE
                else:
                    mstat = ModelStatus.NO_SOLUTION
            else:
                # Fallback for unknown solution header
                st = parts[4].lower()
                if timed_out:
                    mstat = (
                        ModelStatus.INTERMEDIATE_NONOPTIMAL
                        if st == "f"
                        else ModelStatus.INTERMEDIATE_INFEASIBLE
                    )
                elif st == "o":
                    mstat = ModelStatus.OPTIMAL
                elif st in ("n", "i"):
                    mstat = ModelStatus.INFEASIBLE
                else:
                    mstat = ModelStatus.NO_SOLUTION
        elif tag == "i" and sol_kind == "bas" and len(parts) >= 5:
            # Format: i <row_idx_1based> <stat> <prim> <dual>
            glpk_row = int(parts[1]) - 1
            if 0 <= glpk_row < len(row_map):
                ir_row = row_map[glpk_row]
                if 0 <= ir_row < problem.num_eqs and problem.equations[ir_row].sense != EqSense.FREE:
                    duals[ir_row] = _clean_zero(float(parts[4]), 1e-11)
        elif tag == "j" and len(parts) >= 3:
            glpk_col = int(parts[1]) - 1
            if 0 <= glpk_col < len(col_map):
                ir_col = col_map[glpk_col]
                if 0 <= ir_col < problem.num_vars:
                    if sol_kind == "bas" and len(parts) >= 5:
                        # Format: j <col_idx_1based> <stat> <prim> <dual>
                        primal[ir_col] = _clean_zero(float(parts[3]))
                        reduced_costs[ir_col] = _clean_zero(float(parts[4]), 1e-10)
                    elif sol_kind == "bas" and len(parts) >= 4:
                        primal[ir_col] = _clean_zero(float(parts[3]))
                    else:
                        # Format: j <col_idx_1based> <val>
                        primal[ir_col] = _clean_zero(float(parts[2]))

    has_primal = mstat in (
        ModelStatus.OPTIMAL,
        ModelStatus.INTEGER_SOLUTION,
        ModelStatus.INTERMEDIATE_NONOPTIMAL,
    )
    eq_levels = (
        [
            _clean_zero(sum(c * primal[col] for col, c in eq.linear_coeffs.items()))
            for eq in problem.equations
        ]
        if has_primal
        else []
    )
    keep_duals = sol_kind == "bas" and mstat == ModelStatus.OPTIMAL

    return SolveResult(
        solver_name=solver_name,
        solve_status=sstat,
        model_status=mstat,
        objective_value=primal[problem.objective_col] if has_primal else None,
        primal=primal if has_primal else [],
        reduced_costs=reduced_costs if keep_duals else [],
        equation_levels=eq_levels,
        duals=duals if keep_duals else [],
        solve_time=elapsed,
        message="Solved via GLPK",
    )
