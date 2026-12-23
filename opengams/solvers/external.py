"""External open-source solver adapters (HiGHS, SciPy, GLPK) and LP/MPS exporters."""

from __future__ import annotations

import importlib.util
import math
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from opengams.errors import SolverError
from opengams.ir import (
    EqSense,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VarType,
)
from opengams.solvers.base import SolverBackend


def _fmt_float(val: float) -> str:
    """Format a finite float at full IEEE-754 precision with -0.0 normalized to 0.0."""
    f = float(val)
    if f == 0.0:
        f = 0.0
    return repr(f)


def _clean_zero(val: float, tol: float = 1e-12) -> float:
    return 0.0 if abs(val) < tol else float(val)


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


def export_cplex_lp(problem: OptimizationProblem) -> str:
    """Export a linear/MIP OptimizationProblem to standard CPLEX .lp format."""
    if not problem.is_linear:
        raise SolverError("Cannot export nonlinear problem to CPLEX LP format")

    include_integrality = problem.problem_type != ProblemType.RMIP
    lines: list[str] = []
    lines.append(f"\\ OpenGAMS LP Export: {problem.model_name}")
    lines.append("Minimize" if problem.sense == ObjSense.MIN else "Maximize")
    obj_var = problem.variables[problem.objective_col]
    lines.append(f" obj: {obj_var.lp_name}")
    lines.append("Subject To")

    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        terms: list[str] = []
        for col, coef in eq.linear_coeffs.items():
            c = float(coef)
            if c == 0.0:
                continue
            vname = problem.variables[col].lp_name
            if not terms:
                terms.append(f"{_fmt_float(c)} {vname}")
            else:
                sign = "+" if c >= 0.0 else "-"
                terms.append(f"{sign} {_fmt_float(abs(c))} {vname}")
        lhs = " ".join(terms) if terms else "0"
        rel = {"=e=": "=", "=l=": "<=", "=g=": ">="}[eq.sense.value]
        lines.append(f" {eq.lp_name}: {lhs} {rel} {_fmt_float(eq.rhs)}")

    lines.append("Bounds")
    binaries: list[str] = []
    generals: list[str] = []
    for v in problem.variables:
        lo, up = v.lower, v.upper
        name = v.lp_name
        if include_integrality:
            if v.var_type == VarType.BINARY:
                binaries.append(name)
            elif v.var_type == VarType.INTEGER:
                generals.append(name)

        if not math.isfinite(lo) and not math.isfinite(up):
            lines.append(f" {name} free")
        elif math.isfinite(lo) and math.isfinite(up):
            if abs(lo - up) <= 1e-12:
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


def export_mps(problem: OptimizationProblem) -> str:
    """Export a linear/MIP OptimizationProblem to standard MPS format (with OBJSENSE)."""
    if not problem.is_linear:
        raise SolverError("Cannot export nonlinear problem to MPS format")

    include_integrality = problem.problem_type != ProblemType.RMIP
    lines: list[str] = []
    lines.append(f"NAME          {problem.model_name.upper()[:16]}")
    lines.append("OBJSENSE")
    lines.append(" MIN" if problem.sense == ObjSense.MIN else " MAX")
    lines.append("ROWS")
    lines.append(" N  OBJ")
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        code = {"=e=": "E", "=l=": "L", "=g=": "G"}[eq.sense.value]
        lines.append(f" {code}  {eq.lp_name}")

    lines.append("COLUMNS")
    col_entries: dict[int, list[tuple[str, float]]] = {v.col: [] for v in problem.variables}
    col_entries[problem.objective_col].append(("OBJ", 1.0))
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        for col, coef in eq.linear_coeffs.items():
            c = float(coef)
            if c != 0.0:
                col_entries[col].append((eq.lp_name, c))

    in_int = False
    for v in problem.variables:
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
            lines.append(f"    {v.lp_name:<12} {'OBJ':<12} 0.0")
        else:
            for rname, val in entries:
                lines.append(f"    {v.lp_name:<12} {rname:<12} {_fmt_float(val)}")
    if in_int:
        lines.append("    MARK0001  'MARKER'                 'INTEND'")

    lines.append("RHS")
    for eq in problem.equations:
        if eq.sense == EqSense.FREE or float(eq.rhs) == 0.0:
            continue
        lines.append(f"    RHS1         {eq.lp_name:<12} {_fmt_float(eq.rhs)}")

    lines.append("BOUNDS")
    for v in problem.variables:
        lo, up = v.lower, v.upper
        name = v.lp_name
        is_fixed = math.isfinite(lo) and math.isfinite(up) and abs(lo - up) <= 1e-12
        if include_integrality and v.var_type == VarType.BINARY:
            lines.append(f" BV BND1         {name}")
            if is_fixed:
                lines.append(f" FX BND1         {name:<12} {_fmt_float(lo)}")
            else:
                if math.isfinite(lo) and lo > 0.0:
                    lines.append(f" LO BND1         {name:<12} {_fmt_float(lo)}")
                if math.isfinite(up) and up < 1.0:
                    lines.append(f" UP BND1         {name:<12} {_fmt_float(up)}")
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
# Optional External Solver Backends (auto-detected if installed)
# ---------------------------------------------------------------------------


class HiGHSSolver(SolverBackend):
    name = "highs"
    description = "HiGHS open-source LP/MIP solver (via highspy)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return importlib.util.find_spec("highspy") is not None

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("highspy is not installed (pip install highspy)")
        import highspy  # type: ignore

        t0 = time.perf_counter()
        h = highspy.Highs()
        h.silent()

        opts = problem.options or {}
        if "reslim" in opts and opts["reslim"] is not None:
            h.setOptionValue("time_limit", float(opts["reslim"]))
        if "optcr" in opts and opts["optcr"] is not None:
            h.setOptionValue("mip_rel_gap", float(opts["optcr"]))
        if "optca" in opts and opts["optca"] is not None:
            h.setOptionValue("mip_abs_gap", float(opts["optca"]))
        if "iterlim" in opts and opts["iterlim"] is not None:
            h.setOptionValue("simplex_iteration_limit", int(opts["iterlim"]))

        inf = highspy.kHighsInf
        h.changeObjectiveSense(
            highspy.ObjSense.kMinimize
            if problem.sense == ObjSense.MIN
            else highspy.ObjSense.kMaximize
        )

        # Build directly in exact IR column order 0..n-1
        is_mip = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP
        for v in problem.variables:
            lo = float(v.lower) if math.isfinite(v.lower) else -inf
            up = float(v.upper) if math.isfinite(v.upper) else inf
            h.addVar(lo, up)
        h.changeColCost(problem.objective_col, 1.0)

        if is_mip:
            for v in problem.variables:
                if v.var_type in (VarType.BINARY, VarType.INTEGER):
                    h.changeColIntegrality(v.col, highspy.HighsVarType.kInteger)

        # Build directly in exact IR row order 0..m-1 (including =n= rows as free rows)
        for eq in problem.equations:
            if eq.sense == EqSense.EQ:
                rlo, rup = float(eq.rhs), float(eq.rhs)
            elif eq.sense == EqSense.LE:
                rlo, rup = -inf, float(eq.rhs)
            elif eq.sense == EqSense.GE:
                rlo, rup = float(eq.rhs), inf
            else:
                rlo, rup = -inf, inf
            cols = [int(c) for c, val in eq.linear_coeffs.items() if float(val) != 0.0]
            vals = [float(eq.linear_coeffs[c]) for c in cols]
            h.addRow(rlo, rup, len(cols), cols, vals)

        h.run()
        status = h.getModelStatus()
        sol = h.getSolution()
        info = h.getInfo()

        return _interpret_highs_result(
            problem=problem,
            highspy_mod=highspy,
            status=status,
            sol=sol,
            info=info,
            elapsed=time.perf_counter() - t0,
            solver_name=self.name,
        )


def _interpret_highs_result(
    problem: OptimizationProblem,
    highspy_mod: Any,
    status: Any,
    sol: Any,
    info: Any,
    elapsed: float,
    solver_name: str,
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

    col_values = list(getattr(sol, "col_value", ()))
    col_duals = list(getattr(sol, "col_dual", ()))
    row_duals = list(getattr(sol, "row_dual", ()))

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
        mstat = ModelStatus.OPTIMAL
    elif status == k_infeas:
        mstat = ModelStatus.INTEGER_INFEASIBLE if is_mip else ModelStatus.INFEASIBLE
    elif status in (k_unbnd, k_unbnd_inf):
        mstat = ModelStatus.UNBOUNDED
    elif k_time is not None and status == k_time:
        solve_status = SolveStatus.RESOURCE_INTERRUPT
        if has_primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_mip else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    elif k_iter is not None and status == k_iter:
        solve_status = SolveStatus.ITERATION_INTERRUPT
        if has_primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_mip else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    else:
        mstat = ModelStatus.NO_SOLUTION

    keep_primal = (
        mstat in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION, ModelStatus.INTERMEDIATE_NONOPTIMAL)
        and len(col_values) == problem.num_vars
    )
    primal = [_clean_zero(v) for v in col_values] if keep_primal else []
    eq_levels = (
        [
            _clean_zero(sum(c * primal[col] for col, c in eq.linear_coeffs.items()))
            for eq in problem.equations
        ]
        if primal
        else []
    )

    rc: list[float] = []
    duals: list[float] = []
    if mstat == ModelStatus.OPTIMAL and not is_mip:
        if len(col_duals) == problem.num_vars:
            rc = [_clean_zero(v, 1e-10) for v in col_duals]
        if len(row_duals) == problem.num_eqs:
            duals = [
                0.0 if eq.sense == EqSense.FREE else _clean_zero(row_duals[eq.row], 1e-11)
                for eq in problem.equations
            ]

    mip_gap_raw = getattr(info, "mip_gap", None) if is_mip else None
    mip_gap = float(mip_gap_raw) if mip_gap_raw is not None and math.isfinite(float(mip_gap_raw)) else None

    obj_val: Optional[float] = None
    if primal:
        obj_val = primal[problem.objective_col]
    elif mstat == ModelStatus.OPTIMAL and hasattr(info, "objective_function_value"):
        obj_val = float(info.objective_function_value)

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
        nodes=int(getattr(info, "mip_node_count", 0)),
        solve_time=elapsed,
        mip_gap=mip_gap,
        message=str(status),
    )


def _extract_scipy_lp_duals(
    problem: OptimizationProblem,
    res: Any,
    sense_sign: float,
    eq_row_indices: list[int],
    ub_row_info: list[tuple[int, float]],
) -> tuple[list[float], list[float]]:
    """Extract GAMS-convention equation duals and variable reduced costs from SciPy linprog result."""
    duals = [0.0] * problem.num_eqs
    eqlin = getattr(res, "eqlin", None)
    if eqlin is not None and getattr(eqlin, "marginals", None) is not None:
        eq_margs = eqlin.marginals
        for k, ir_row in enumerate(eq_row_indices):
            if k < len(eq_margs):
                duals[ir_row] = _clean_zero(sense_sign * float(eq_margs[k]), 1e-11)

    ineqlin = getattr(res, "ineqlin", None)
    if ineqlin is not None and getattr(ineqlin, "marginals", None) is not None:
        ub_margs = ineqlin.marginals
        for k, (ir_row, row_sign) in enumerate(ub_row_info):
            if k < len(ub_margs):
                duals[ir_row] = _clean_zero(sense_sign * row_sign * float(ub_margs[k]), 1e-11)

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
            reduced_costs[j] = _clean_zero(sense_sign * (lm + um), 1e-10)

    return duals, reduced_costs


def _interpret_scipy_mip_result(
    problem: OptimizationProblem,
    res: Any,
    elapsed: float,
    solver_name: str,
) -> SolveResult:
    """Map SciPy milp OptimizeResult status codes accurately to OpenGAMS SolveResult."""
    status = int(getattr(res, "status", -1))
    has_x = getattr(res, "x", None) is not None and len(res.x) == problem.num_vars

    if status == 0:
        sstat = SolveStatus.NORMAL_COMPLETION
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

    keep_primal = mstat in (ModelStatus.OPTIMAL, ModelStatus.INTEGER_SOLUTION) and has_x
    primal = [_clean_zero(float(x)) for x in res.x] if keep_primal else []
    eq_levels = (
        [
            _clean_zero(sum(coef * primal[col] for col, coef in eq.linear_coeffs.items()))
            for eq in problem.equations
        ]
        if primal
        else []
    )
    mip_gap_raw = getattr(res, "mip_gap", None)
    mip_gap = float(mip_gap_raw) if mip_gap_raw is not None and math.isfinite(float(mip_gap_raw)) else None

    return SolveResult(
        solver_name=solver_name,
        solve_status=sstat,
        model_status=mstat,
        objective_value=primal[problem.objective_col] if primal else None,
        primal=primal,
        equation_levels=eq_levels,
        solve_time=elapsed,
        mip_gap=mip_gap,
        message=str(getattr(res, "message", "")),
    )


class SciPySolver(SolverBackend):
    name = "scipy"
    description = "SciPy HiGHS LP/MIP solver (via scipy.optimize)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return importlib.util.find_spec("scipy") is not None and importlib.util.find_spec("numpy") is not None

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("scipy/numpy is not installed (pip install scipy)")
        import numpy as np  # type: ignore
        from scipy.optimize import Bounds, LinearConstraint, linprog, milp  # type: ignore

        t0 = time.perf_counter()
        n = problem.num_vars
        m = problem.num_eqs
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        opts = problem.options or {}

        c = np.zeros(n)
        c[problem.objective_col] = sense_sign

        lo = np.array([v.lower for v in problem.variables], dtype=float)
        up = np.array([v.upper for v in problem.variables], dtype=float)

        has_int = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP
        if has_int:
            A = np.zeros((m, n))
            lb = np.full(m, -np.inf)
            ub = np.full(m, np.inf)
            for eq in problem.equations:
                for col, coef in eq.linear_coeffs.items():
                    A[eq.row, col] = coef
                if eq.sense == EqSense.EQ:
                    lb[eq.row] = eq.rhs
                    ub[eq.row] = eq.rhs
                elif eq.sense == EqSense.LE:
                    ub[eq.row] = eq.rhs
                elif eq.sense == EqSense.GE:
                    lb[eq.row] = eq.rhs

            integrality = np.array([
                1 if v.var_type in (VarType.BINARY, VarType.INTEGER) else 0
                for v in problem.variables
            ])
            mip_options: dict[str, Any] = {}
            if "reslim" in opts and opts["reslim"] is not None:
                mip_options["time_limit"] = float(opts["reslim"])
            if "optcr" in opts and opts["optcr"] is not None:
                mip_options["mip_rel_gap"] = float(opts["optcr"])

            constraints = LinearConstraint(A, lb, ub) if m > 0 else ()
            res = milp(
                c=c,
                integrality=integrality,
                bounds=Bounds(lo, up),
                constraints=constraints,
                options=mip_options or None,
            )
            return _interpret_scipy_mip_result(problem, res, time.perf_counter() - t0, self.name)

        # LP via linprog (HiGHS)
        A_ub_rows: list[list[float]] = []
        b_ub_vals: list[float] = []
        ub_row_info: list[tuple[int, float]] = []
        A_eq_rows: list[list[float]] = []
        b_eq_vals: list[float] = []
        eq_row_indices: list[int] = []

        for eq in problem.equations:
            if eq.sense == EqSense.FREE:
                continue
            row = [eq.linear_coeffs.get(j, 0.0) for j in range(n)]
            if eq.sense == EqSense.EQ:
                A_eq_rows.append(row)
                b_eq_vals.append(eq.rhs)
                eq_row_indices.append(eq.row)
            elif eq.sense == EqSense.LE:
                A_ub_rows.append(row)
                b_ub_vals.append(eq.rhs)
                ub_row_info.append((eq.row, 1.0))
            elif eq.sense == EqSense.GE:
                A_ub_rows.append([-x for x in row])
                b_ub_vals.append(-eq.rhs)
                ub_row_info.append((eq.row, -1.0))

        lp_options: dict[str, Any] = {}
        if "reslim" in opts and opts["reslim"] is not None:
            lp_options["time_limit"] = float(opts["reslim"])
        if "iterlim" in opts and opts["iterlim"] is not None:
            lp_options["maxiter"] = int(opts["iterlim"])

        res = linprog(
            c=c,
            A_ub=A_ub_rows or None,
            b_ub=b_ub_vals or None,
            A_eq=A_eq_rows or None,
            b_eq=b_eq_vals or None,
            bounds=list(zip(lo.tolist(), up.tolist())),
            method="highs",
            options=lp_options or None,
        )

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
            mstat = ModelStatus.ERROR_UNKNOWN

        primal = [_clean_zero(float(x)) for x in res.x] if (mstat == ModelStatus.OPTIMAL and has_x) else []
        eq_levels = (
            [
                _clean_zero(sum(coef * primal[col] for col, coef in eq.linear_coeffs.items()))
                for eq in problem.equations
            ]
            if primal
            else []
        )
        duals: list[float] = []
        reduced_costs: list[float] = []
        if mstat == ModelStatus.OPTIMAL:
            duals, reduced_costs = _extract_scipy_lp_duals(
                problem, res, sense_sign, eq_row_indices, ub_row_info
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


class GLPKCliSolver(SolverBackend):
    name = "glpk"
    description = "GNU Linear Programming Kit (via glpsol CLI)"
    supported_types = (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP)
    is_builtin = False

    def is_available(self) -> bool:
        return shutil.which("glpsol") is not None

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("glpsol executable not found in PATH")
        t0 = time.perf_counter()
        opts = problem.options or {}
        is_mip = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP

        with tempfile.TemporaryDirectory() as tmp:
            lp_path = Path(tmp) / "model.lp"
            sol_path = Path(tmp) / "solution.txt"
            out_path = Path(tmp) / "report.txt"
            lp_path.write_text(export_cplex_lp(problem), encoding="utf-8")

            cmd = ["glpsol", "--lp", str(lp_path), "-w", str(sol_path), "-o", str(out_path)]
            if "reslim" in opts and opts["reslim"] is not None:
                tmlim = max(1, int(math.ceil(float(opts["reslim"]))))
                cmd.extend(["--tmlim", str(tmlim)])
            if is_mip and "optcr" in opts and opts["optcr"] is not None:
                cmd.extend(["--mipgap", repr(float(opts["optcr"]))])

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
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

            return _parse_glpk_solution(
                problem=problem,
                sol_text=sol_path.read_text(encoding="utf-8"),
                elapsed=time.perf_counter() - t0,
                solver_name=self.name,
                col_order=col_order,
                row_order=row_order,
                timed_out=timed_out,
            )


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
                if p_stat == "o" or (p_stat == "f" and d_stat == "f"):
                    mstat = ModelStatus.OPTIMAL
                elif p_stat == "f" and d_stat in ("i", "n"):
                    mstat = ModelStatus.UNBOUNDED
                elif p_stat == "f":
                    mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
                elif p_stat in ("i", "n"):
                    mstat = ModelStatus.INFEASIBLE
                else:
                    mstat = ModelStatus.NO_SOLUTION
            elif sol_kind == "mip":
                # Format: s mip <m> <n> <status> <obj_val>
                st = parts[4].lower()
                if st == "o":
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
                if st == "o":
                    mstat = ModelStatus.OPTIMAL
                elif st in ("i", "n"):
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
