"""Pure-Python Two-Phase Simplex LP Solver with exact dual/marginal extraction.

Zero third-party dependencies. Supports:
- Free, positive, negative, box-bounded, and fixed variables
- Equality (=e=), <= (=l=), and >= (=g=) constraints
- Minimizing and maximizing objectives
- Phase I feasibility + Phase II optimality with Bland's anti-cycling safeguard
- Exact GAMS-convention primals (.l), equation duals (.m), and reduced costs (.m)
"""

from __future__ import annotations

import math
import time
from typing import Optional

from opengams.ir import (
    EqSense,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
)
from opengams.solvers.base import SolverBackend


TOL = 1e-9
PIVOT_TOL = 1e-10
FEAS_TOL = 1e-7


class SimplexLPSolver(SolverBackend):
    name = "simplex"
    description = "Built-in pure-Python Two-Phase Simplex LP solver"
    supported_types = (ProblemType.LP, ProblemType.RMIP)
    is_builtin = True

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        t0 = time.perf_counter()
        n_orig = problem.num_vars
        m_orig = problem.num_eqs
        iter_limit = int(problem.options.get("iterlim", 100000))

        # 1. Check variable bound consistency and build variable mapping
        # Each original variable j is represented as:
        #   x_j = shift_j + sum_k (coef * y_k)
        # where y_k >= 0 are standard-form structural variables.
        var_shift = [0.0] * n_orig
        var_terms: list[list[tuple[int, float]]] = [[] for _ in range(n_orig)]
        # Upper bound extra rows: (std_col, bound_val) -> y[std_col] <= bound_val
        ub_rows: list[tuple[int, float]] = []
        n_struct = 0

        for v in problem.variables:
            lo, up = v.lower, v.upper
            if math.isfinite(lo) and math.isfinite(up) and lo > up + FEAS_TOL:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.INFEASIBLE,
                    solve_time=time.perf_counter() - t0,
                    message=f"Conflicting bounds on {v.full_name}: [{lo}, {up}]",
                )
            if math.isfinite(lo) and math.isfinite(up) and abs(up - lo) <= 1e-12:
                # Fixed variable
                var_shift[v.col] = lo
            elif math.isfinite(lo) and not math.isfinite(up):
                # x = lo + y, y >= 0
                var_shift[v.col] = lo
                var_terms[v.col].append((n_struct, 1.0))
                n_struct += 1
            elif not math.isfinite(lo) and math.isfinite(up):
                # x = up - y, y >= 0
                var_shift[v.col] = up
                var_terms[v.col].append((n_struct, -1.0))
                n_struct += 1
            elif math.isfinite(lo) and math.isfinite(up):
                # lo <= x <= up -> x = lo + y, 0 <= y <= up - lo
                var_shift[v.col] = lo
                var_terms[v.col].append((n_struct, 1.0))
                ub_rows.append((n_struct, up - lo))
                n_struct += 1
            else:
                # Free variable: x = y+ - y-
                var_terms[v.col].append((n_struct, 1.0))
                var_terms[v.col].append((n_struct + 1, -1.0))
                n_struct += 2

        # 2. Build standard-form constraint rows: M y = d, y >= 0
        # Collect rows: list of (row_coeffs_dict, rhs, orig_eq_idx_or_None, was_flipped)
        std_rows: list[tuple[dict[int, float], float, Optional[int], bool, Optional[int]]] = []
        # Last field: slack_col if this row already has a +1 slack column that can serve as initial basic var

        n_cols = n_struct

        for eq in problem.equations:
            if eq.sense == EqSense.FREE:
                continue
            row_coeffs: dict[int, float] = {}
            rhs = eq.rhs
            for orig_col, a in eq.linear_coeffs.items():
                rhs -= a * var_shift[orig_col]
                for sc, mult in var_terms[orig_col]:
                    nv = row_coeffs.get(sc, 0.0) + a * mult
                    if abs(nv) <= 1e-15:
                        row_coeffs.pop(sc, None)
                    else:
                        row_coeffs[sc] = nv

            # Handle empty row (all fixed/zero coefficients)
            if not row_coeffs:
                infeas = False
                if eq.sense == EqSense.EQ and abs(rhs) > FEAS_TOL:
                    infeas = True
                elif eq.sense == EqSense.LE and 0.0 > rhs + FEAS_TOL:
                    infeas = True
                elif eq.sense == EqSense.GE and 0.0 < rhs - FEAS_TOL:
                    infeas = True
                if infeas:
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.NORMAL_COMPLETION,
                        model_status=ModelStatus.INFEASIBLE,
                        solve_time=time.perf_counter() - t0,
                        message=f"Infeasible empty equation {eq.full_name}",
                    )
                continue

            slack_col: Optional[int] = None
            if eq.sense == EqSense.LE:
                slack_col = n_cols
                row_coeffs[slack_col] = 1.0
                n_cols += 1
            elif eq.sense == EqSense.GE:
                surplus_col = n_cols
                row_coeffs[surplus_col] = -1.0
                n_cols += 1

            flipped = False
            if rhs < -1e-15:
                flipped = True
                rhs = -rhs
                row_coeffs = {k: -v for k, v in row_coeffs.items()}
                # If we had a +1 slack, it is now -1, so not an initial basis column
                slack_col = None
            elif eq.sense == EqSense.GE and rhs == 0.0:
                # Could flip -surplus to +surplus with rhs=0
                pass

            std_rows.append((row_coeffs, rhs, eq.row, flipped, slack_col))

        # Add upper-bound rows: y[sc] + s_ub = bound_val
        for sc, bound_val in ub_rows:
            s_ub = n_cols
            n_cols += 1
            std_rows.append(({sc: 1.0, s_ub: 1.0}, bound_val, None, False, s_ub))

        m_std = len(std_rows)

        # Objective in standard form: minimize sense_sign * (var_shift[obj_col] + sum terms)
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        c_obj = [0.0] * n_cols
        for sc, mult in var_terms[problem.objective_col]:
            c_obj[sc] += sense_sign * mult
        obj_const = sense_sign * var_shift[problem.objective_col]

        # Trivial case: no constraints at all
        if m_std == 0:
            for col in range(n_cols):
                if c_obj[col] < -TOL:
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.NORMAL_COMPLETION,
                        model_status=ModelStatus.UNBOUNDED,
                        solve_time=time.perf_counter() - t0,
                        message="Unbounded problem (no constraints)",
                    )
            primal = list(var_shift)
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.OPTIMAL,
                objective_value=primal[problem.objective_col],
                primal=primal,
                reduced_costs=[sense_sign * (1.0 if j == problem.objective_col else 0.0) for j in range(n_orig)],
                equation_levels=[0.0] * m_orig,
                duals=[0.0] * m_orig,
                iterations=0,
                solve_time=time.perf_counter() - t0,
            )

        # 3. Build Phase I tableau with artificial variables where needed
        art_cols: list[int] = []
        basis: list[int] = []
        n_total_p1 = n_cols
        for _, _, _, _, slack_col in std_rows:
            if slack_col is not None:
                basis.append(slack_col)
            else:
                art_cols.append(n_total_p1)
                basis.append(n_total_p1)
                n_total_p1 += 1

        # Tableau T has (m_std + 1) rows and (n_total_p1 + 1) cols; last col is RHS, last row is reduced costs
        # Convention: row m_std holds reduced cost row where z_cur = -T[m_std][rhs],
        # and optimality for MIN is T[m_std][j] >= -TOL for all j.
        T: list[list[float]] = [[0.0] * (n_total_p1 + 1) for _ in range(m_std + 1)]
        for i, (rc, rhs, _, _, slack_col) in enumerate(std_rows):
            row_i = T[i]
            for col, val in rc.items():
                row_i[col] = val
            if slack_col is None:
                row_i[basis[i]] = 1.0
            row_i[n_total_p1] = rhs

        art_set = set(art_cols)
        total_iters = 0

        # Run Phase I if artificial variables were added
        if art_cols:
            obj_row = T[m_std]
            for ac in art_cols:
                obj_row[ac] = 1.0
            # Eliminate basic artificial variables from Phase I objective row
            for i in range(m_std):
                if basis[i] in art_set:
                    row_i = T[i]
                    for j in range(n_total_p1 + 1):
                        obj_row[j] -= row_i[j]

            status, iters = _run_simplex(T, basis, m_std, n_total_p1, iter_limit)
            total_iters += iters
            if status == "iterlim":
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.ITERATION_INTERRUPT,
                    model_status=ModelStatus.INTERMEDIATE_INFEASIBLE,
                    iterations=total_iters,
                    solve_time=time.perf_counter() - t0,
                    message="Iteration limit reached in Phase I",
                )

            p1_obj = -T[m_std][n_total_p1]
            if p1_obj > FEAS_TOL:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.INFEASIBLE,
                    iterations=total_iters,
                    solve_time=time.perf_counter() - t0,
                    message=f"Model is infeasible (Phase I residual = {p1_obj:.3e})",
                )

            # Drive any degenerate basic artificial variables out of the basis
            active_rows: list[int] = []
            for i in range(m_std):
                if basis[i] in art_set:
                    # Find a non-artificial column with nonzero entry in row i
                    piv_col = -1
                    best_abs = PIVOT_TOL
                    row_i = T[i]
                    for j in range(n_cols):
                        if abs(row_i[j]) > best_abs:
                            best_abs = abs(row_i[j])
                            piv_col = j
                    if piv_col != -1:
                        _pivot(T, basis, m_std, n_total_p1, i, piv_col)
                        active_rows.append(i)
                    # else: row i is redundant (0 = 0), omit from Phase II!
                else:
                    active_rows.append(i)
        else:
            active_rows = list(range(m_std))

        # 4. Build Phase II tableau (dropping artificial cols and redundant rows)
        m_p2 = len(active_rows)
        T2: list[list[float]] = []
        basis2: list[int] = []
        active_std_rows = []
        for idx in active_rows:
            old_row = T[idx]
            new_row = old_row[:n_cols] + [old_row[n_total_p1]]
            T2.append(new_row)
            basis2.append(basis[idx])
            active_std_rows.append(std_rows[idx])

        # Phase II objective row
        obj_row2 = list(c_obj) + [0.0]
        for i in range(m_p2):
            cb = c_obj[basis2[i]]
            if abs(cb) > 1e-15:
                row_i = T2[i]
                for j in range(n_cols + 1):
                    obj_row2[j] -= cb * row_i[j]
        T2.append(obj_row2)

        status2, iters2 = _run_simplex(T2, basis2, m_p2, n_cols, max(1, iter_limit - total_iters))
        total_iters += iters2

        if status2 == "unbounded":
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.UNBOUNDED,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message="Model is unbounded",
            )
        if status2 == "iterlim":
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.ITERATION_INTERRUPT,
                model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message="Iteration limit reached in Phase II",
            )

        # 5. Extract primal values
        y = [0.0] * n_cols
        for i in range(m_p2):
            val = T2[i][n_cols]
            if abs(val) < 1e-12:
                val = 0.0
            y[basis2[i]] = val

        primal = [0.0] * n_orig
        for j in range(n_orig):
            xj = var_shift[j]
            for sc, mult in var_terms[j]:
                xj += mult * y[sc]
            if abs(xj) < 1e-12:
                xj = 0.0
            primal[j] = xj

        obj_val = primal[problem.objective_col]

        # Equation levels
        eq_levels = [0.0] * m_orig
        for eq in problem.equations:
            lvl = sum(coef * primal[col] for col, coef in eq.linear_coeffs.items())
            if abs(lvl) < 1e-12:
                lvl = 0.0
            eq_levels[eq.row] = lvl

        # 6. Extract exact duals by solving B^T * pi = c_B on the active standard rows
        duals = [0.0] * m_orig
        if m_p2 > 0:
            bt_mat = [[0.0] * m_p2 for _ in range(m_p2)]
            cb_vec = [c_obj[basis2[k]] for k in range(m_p2)]
            for r_idx, (rc, _, _, _, _) in enumerate(active_std_rows):
                for b_idx, b_col in enumerate(basis2):
                    val = rc.get(b_col, 0.0)
                    if val != 0.0:
                        bt_mat[b_idx][r_idx] = val
            pi_vec = _solve_linear_system(bt_mat, cb_vec)
            if pi_vec is not None:
                for r_idx, (_, _, orig_row, flipped, _) in enumerate(active_std_rows):
                    if orig_row is not None:
                        sign = -sense_sign if flipped else sense_sign
                        dval = sign * pi_vec[r_idx]
                        if abs(dval) < 1e-11:
                            dval = 0.0
                        duals[orig_row] = dval

        # Reduced costs (GAMS convention: d(obj_val)/d(x_j) = e_obj - A^T * duals)
        reduced_costs = [0.0] * n_orig
        for j in range(n_orig):
            rc_j = 1.0 if j == problem.objective_col else 0.0
            for eq in problem.equations:
                a_ij = eq.linear_coeffs.get(j, 0.0)
                if a_ij != 0.0:
                    rc_j -= duals[eq.row] * a_ij
            if abs(rc_j) < 1e-10:
                rc_j = 0.0
            reduced_costs[j] = rc_j

        return SolveResult(
            solver_name=self.name,
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=ModelStatus.OPTIMAL,
            objective_value=obj_val,
            primal=primal,
            reduced_costs=reduced_costs,
            equation_levels=eq_levels,
            duals=duals,
            iterations=total_iters,
            solve_time=time.perf_counter() - t0,
            message="Optimal solution found",
        )


def _run_simplex(
    T: list[list[float]],
    basis: list[int],
    m: int,
    n: int,
    iter_limit: int,
) -> tuple[str, int]:
    """Run tableau simplex iterations. Uses Dantzig rule and switches to Bland's rule on degeneracy."""
    iters = 0
    degenerate_streak = 0
    use_bland = False

    while iters < iter_limit:
        obj_row = T[m]

        # Choose entering column
        enter_col = -1
        if use_bland:
            for j in range(n):
                if obj_row[j] < -TOL:
                    enter_col = j
                    break
        else:
            best_rc = -TOL
            for j in range(n):
                if obj_row[j] < best_rc:
                    best_rc = obj_row[j]
                    enter_col = j

        if enter_col == -1:
            return "optimal", iters

        # Minimum ratio test
        leave_row = -1
        min_ratio = float("inf")
        for i in range(m):
            a_ik = T[i][enter_col]
            if a_ik > PIVOT_TOL:
                rhs_i = T[i][n]
                if rhs_i < 0.0 and rhs_i > -1e-11:
                    rhs_i = 0.0
                ratio = rhs_i / a_ik
                if ratio < min_ratio - 1e-12:
                    min_ratio = ratio
                    leave_row = i
                elif abs(ratio - min_ratio) <= 1e-12:
                    # Tie-breaking: Bland's rule (smallest basic variable index)
                    if leave_row == -1 or basis[i] < basis[leave_row]:
                        leave_row = i

        if leave_row == -1:
            return "unbounded", iters

        if min_ratio <= 1e-12:
            degenerate_streak += 1
            if degenerate_streak >= 8:
                use_bland = True
        else:
            degenerate_streak = 0
            use_bland = False

        _pivot(T, basis, m, n, leave_row, enter_col)
        iters += 1

    return "iterlim", iters


def _pivot(
    T: list[list[float]],
    basis: list[int],
    m: int,
    n: int,
    leave_row: int,
    enter_col: int,
) -> None:
    """Perform a Gauss-Jordan pivot on (leave_row, enter_col)."""
    piv_row = T[leave_row]
    piv_val = piv_row[enter_col]
    inv_piv = 1.0 / piv_val

    for j in range(n + 1):
        piv_row[j] *= inv_piv
    piv_row[enter_col] = 1.0

    for i in range(m + 1):
        if i == leave_row:
            continue
        row_i = T[i]
        factor = row_i[enter_col]
        if abs(factor) <= 1e-15:
            continue
        for j in range(n + 1):
            row_i[j] -= factor * piv_row[j]
        row_i[enter_col] = 0.0

    basis[leave_row] = enter_col


def _solve_linear_system(A: list[list[float]], b: list[float]) -> Optional[list[float]]:
    """Solve dense n x n linear system A x = b via Gaussian elimination with partial pivoting."""
    n = len(b)
    M = [A[i][:] + [b[i]] for i in range(n)]

    for col in range(n):
        piv = col
        max_val = abs(M[col][col])
        for r in range(col + 1, n):
            v = abs(M[r][col])
            if v > max_val:
                max_val = v
                piv = r
        if max_val < 1e-12:
            return None
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        for r in range(col + 1, n):
            f = M[r][col] / diag
            if f == 0.0:
                continue
            for c in range(col, n + 1):
                M[r][c] -= f * M[col][c]

    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        s = M[i][n]
        for c in range(i + 1, n):
            s -= M[i][c] * x[c]
        x[i] = s / M[i][i]
    return x
