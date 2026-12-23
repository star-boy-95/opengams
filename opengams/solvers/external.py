"""External open-source solver adapters (HiGHS, SciPy, GLPK, CBC) and LP/MPS exporters."""

from __future__ import annotations

import importlib.util
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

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


# ---------------------------------------------------------------------------
# Standard LP (CPLEX LP) & MPS Exporters
# ---------------------------------------------------------------------------


def export_cplex_lp(problem: OptimizationProblem) -> str:
    """Export a linear/MIP OptimizationProblem to standard CPLEX .lp format."""
    if not problem.is_linear:
        raise SolverError("Cannot export nonlinear problem to CPLEX LP format")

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
            vname = problem.variables[col].lp_name
            if not terms:
                terms.append(f"{coef:g} {vname}")
            else:
                sign = "+" if coef >= 0 else "-"
                terms.append(f"{sign} {abs(coef):g} {vname}")
        lhs = " ".join(terms) if terms else "0"
        rel = {"=e=": "=", "=l=": "<=", "=g=": ">="}[eq.sense.value]
        lines.append(f" {eq.lp_name}: {lhs} {rel} {eq.rhs:g}")

    lines.append("Bounds")
    binaries: list[str] = []
    generals: list[str] = []
    for v in problem.variables:
        lo, up = v.lower, v.upper
        name = v.lp_name
        if v.var_type == VarType.BINARY:
            binaries.append(name)
        elif v.var_type == VarType.INTEGER:
            generals.append(name)

        if not math.isfinite(lo) and not math.isfinite(up):
            lines.append(f" {name} free")
        elif math.isfinite(lo) and math.isfinite(up):
            if abs(lo - up) <= 1e-12:
                lines.append(f" {name} = {lo:g}")
            else:
                lines.append(f" {lo:g} <= {name} <= {up:g}")
        elif math.isfinite(lo):
            lines.append(f" {name} >= {lo:g}")
        else:
            lines.append(f" -inf <= {name} <= {up:g}")

    if binaries:
        lines.append("Binary")
        lines.append(" " + " ".join(binaries))
    if generals:
        lines.append("General")
        lines.append(" " + " ".join(generals))

    lines.append("End")
    return "\n".join(lines) + "\n"


def export_mps(problem: OptimizationProblem) -> str:
    """Export a linear/MIP OptimizationProblem to standard MPS format."""
    if not problem.is_linear:
        raise SolverError("Cannot export nonlinear problem to MPS format")

    sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
    lines: list[str] = []
    lines.append(f"NAME          {problem.model_name.upper()[:16]}")
    lines.append("ROWS")
    lines.append(" N  OBJ")
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        code = {"=e=": "E", "=l=": "L", "=g=": "G"}[eq.sense.value]
        lines.append(f" {code}  {eq.lp_name}")

    lines.append("COLUMNS")
    # Group nonzeros by column
    col_entries: dict[int, list[tuple[str, float]]] = {v.col: [] for v in problem.variables}
    col_entries[problem.objective_col].append(("OBJ", sense_sign))
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        for col, coef in eq.linear_coeffs.items():
            col_entries[col].append((eq.lp_name, coef))

    in_int = False
    for v in problem.variables:
        is_disc = v.var_type in (VarType.BINARY, VarType.INTEGER)
        if is_disc and not in_int:
            lines.append("    MARK0000  'MARKER'                 'INTORG'")
            in_int = True
        elif not is_disc and in_int:
            lines.append("    MARK0001  'MARKER'                 'INTEND'")
            in_int = False
        for rname, val in col_entries[v.col]:
            lines.append(f"    {v.lp_name:<12} {rname:<12} {val:g}")
    if in_int:
        lines.append("    MARK0001  'MARKER'                 'INTEND'")

    lines.append("RHS")
    for eq in problem.equations:
        if eq.sense == EqSense.FREE or abs(eq.rhs) < 1e-15:
            continue
        lines.append(f"    RHS1         {eq.lp_name:<12} {eq.rhs:g}")

    lines.append("BOUNDS")
    for v in problem.variables:
        lo, up = v.lower, v.upper
        name = v.lp_name
        if v.var_type == VarType.BINARY:
            lines.append(f" BV BND1         {name}")
        elif not math.isfinite(lo) and not math.isfinite(up):
            lines.append(f" FR BND1         {name}")
        elif math.isfinite(lo) and math.isfinite(up) and abs(lo - up) <= 1e-12:
            lines.append(f" FX BND1         {name:<12} {lo:g}")
        else:
            if math.isfinite(lo):
                lines.append(f" LO BND1         {name:<12} {lo:g}")
            else:
                lines.append(f" MI BND1         {name}")
            if math.isfinite(up):
                lines.append(f" UP BND1         {name:<12} {up:g}")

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

        with tempfile.NamedTemporaryFile("w", suffix=".lp", delete=False) as tf:
            tf.write(export_cplex_lp(problem))
            lp_path = tf.name

        try:
            h.readModel(lp_path)
            h.run()
            status = h.getModelStatus()
            sol = h.getSolution()
            info = h.getInfo()

            opt_statuses = {highspy.HighsModelStatus.kOptimal}
            if status in opt_statuses:
                mstat = ModelStatus.OPTIMAL
            elif status == highspy.HighsModelStatus.kInfeasible:
                mstat = ModelStatus.INFEASIBLE
            elif status in (highspy.HighsModelStatus.kUnbounded, highspy.HighsModelStatus.kUnboundedOrInfeasible):
                mstat = ModelStatus.UNBOUNDED
            else:
                mstat = ModelStatus.NO_SOLUTION

            primal = list(sol.col_value) if mstat == ModelStatus.OPTIMAL else []
            rc = list(sol.col_dual) if mstat == ModelStatus.OPTIMAL else []
            duals = list(sol.row_dual) if mstat == ModelStatus.OPTIMAL else []
            eq_levels = [
                sum(c * primal[col] for col, c in eq.linear_coeffs.items())
                for eq in problem.equations
            ] if primal else []

            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=mstat,
                objective_value=float(info.objective_function_value) if mstat == ModelStatus.OPTIMAL else None,
                primal=primal,
                reduced_costs=rc,
                equation_levels=eq_levels,
                duals=duals,
                iterations=int(getattr(info, "simplex_iteration_count", 0)),
                nodes=int(getattr(info, "mip_node_count", 0)),
                solve_time=time.perf_counter() - t0,
                message=str(status),
            )
        finally:
            Path(lp_path).unlink(missing_ok=True)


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

        c = np.zeros(n)
        c[problem.objective_col] = sense_sign

        lo = np.array([v.lower for v in problem.variables], dtype=float)
        up = np.array([v.upper for v in problem.variables], dtype=float)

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

        has_int = problem.has_discrete_vars and problem.problem_type == ProblemType.MIP
        if has_int:
            integrality = np.array([
                1 if v.var_type in (VarType.BINARY, VarType.INTEGER) else 0
                for v in problem.variables
            ])
            res = milp(c=c, integrality=integrality, bounds=Bounds(lo, up), constraints=LinearConstraint(A, lb, ub))
            ok = bool(res.success)
            mstat = ModelStatus.OPTIMAL if ok else ModelStatus.INFEASIBLE
            primal = [float(x) for x in res.x] if ok else []
            eq_levels = [sum(coef * primal[col] for col, coef in eq.linear_coeffs.items()) for eq in problem.equations] if ok else []
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=mstat,
                objective_value=primal[problem.objective_col] if ok else None,
                primal=primal,
                equation_levels=eq_levels,
                solve_time=time.perf_counter() - t0,
                message=str(res.message),
            )

        # LP via linprog (HiGHS)
        A_ub_rows, b_ub_vals, A_eq_rows, b_eq_vals = [], [], [], []
        for eq in problem.equations:
            row = [eq.linear_coeffs.get(j, 0.0) for j in range(n)]
            if eq.sense == EqSense.EQ:
                A_eq_rows.append(row)
                b_eq_vals.append(eq.rhs)
            elif eq.sense == EqSense.LE:
                A_ub_rows.append(row)
                b_ub_vals.append(eq.rhs)
            elif eq.sense == EqSense.GE:
                A_ub_rows.append([-x for x in row])
                b_ub_vals.append(-eq.rhs)

        res = linprog(
            c=c,
            A_ub=A_ub_rows or None,
            b_ub=b_ub_vals or None,
            A_eq=A_eq_rows or None,
            b_eq=b_eq_vals or None,
            bounds=list(zip(lo.tolist(), up.tolist())),
            method="highs",
        )
        ok = bool(res.success)
        mstat = ModelStatus.OPTIMAL if ok else (ModelStatus.UNBOUNDED if res.status == 3 else ModelStatus.INFEASIBLE)
        primal = [float(x) for x in res.x] if ok else []
        eq_levels = [sum(coef * primal[col] for col, coef in eq.linear_coeffs.items()) for eq in problem.equations] if ok else []
        return SolveResult(
            solver_name=self.name,
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=mstat,
            objective_value=primal[problem.objective_col] if ok else None,
            primal=primal,
            equation_levels=eq_levels,
            iterations=int(getattr(res, "nit", 0)),
            solve_time=time.perf_counter() - t0,
            message=str(res.message),
        )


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
        with tempfile.TemporaryDirectory() as tmp:
            lp_path = Path(tmp) / "model.lp"
            sol_path = Path(tmp) / "solution.txt"
            lp_path.write_text(export_cplex_lp(problem), encoding="utf-8")
            proc = subprocess.run(
                ["glpsol", "--lp", str(lp_path), "-w", str(sol_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if not sol_path.exists():
                raise SolverError(f"glpsol failed: {proc.stderr or proc.stdout}")
            return _parse_glpk_solution(problem, sol_path.read_text(encoding="utf-8"), time.perf_counter() - t0, self.name)


def _parse_glpk_solution(
    problem: OptimizationProblem,
    sol_text: str,
    elapsed: float,
    solver_name: str,
) -> SolveResult:
    lines = [ln.strip() for ln in sol_text.splitlines() if ln.strip() and not ln.startswith("c ")]
    mstat = ModelStatus.NO_SOLUTION
    primal = [0.0] * problem.num_vars
    for ln in lines:
        parts = ln.split()
        if parts[0] == "s" and len(parts) >= 5:
            st = parts[4]
            if st in ("o", "f"):
                mstat = ModelStatus.OPTIMAL
            elif st in ("i", "n"):
                mstat = ModelStatus.INFEASIBLE
            elif st == "u":
                mstat = ModelStatus.UNBOUNDED
        elif parts[0] == "j" and len(parts) >= 3:
            col_idx = int(parts[1]) - 1
            if 0 <= col_idx < problem.num_vars:
                # For MIP: `j idx val`; for LP: `j idx stat val dual`
                val = float(parts[3]) if len(parts) >= 4 else float(parts[2])
                primal[col_idx] = val

    eq_levels = [
        sum(c * primal[col] for col, c in eq.linear_coeffs.items())
        for eq in problem.equations
    ] if mstat == ModelStatus.OPTIMAL else []

    return SolveResult(
        solver_name=solver_name,
        solve_status=SolveStatus.NORMAL_COMPLETION,
        model_status=mstat,
        objective_value=primal[problem.objective_col] if mstat == ModelStatus.OPTIMAL else None,
        primal=primal if mstat == ModelStatus.OPTIMAL else [],
        equation_levels=eq_levels,
        solve_time=elapsed,
        message="Solved via GLPK",
    )
