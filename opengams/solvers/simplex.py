"""Pure-Python Two-Phase Simplex LP Solver with exact dual/marginal extraction.

Zero third-party dependencies. Supports:
- Free, positive, negative, box-bounded, and fixed variables
- Equality (=e=), <= (=l=), and >= (=g=) constraints
- Minimizing and maximizing objectives
- Row equilibration scaling & objective normalization for numerical stability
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
    verify_primal_feasibility,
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
        obj_col = problem.objective_col
        iter_limit = int(problem.options.get("iterlim", 100000))
        reslim = float(problem.options.get("reslim", 60.0))
        deadline = t0 + reslim

        # 1. Check variable bound consistency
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

        # 1b. Structural elimination of a free objective variable defined by a single linear equality.
        # This keeps objective coefficients directly in c_obj so objective normalization works even
        # when objective coefficients are tiny (e.g. max 1e-10 * x s.t. x <= 1e12).
        obj_eq_idx: Optional[int] = None
        obj_eq_coef = 1.0
        v_obj = problem.variables[obj_col]
        if not math.isfinite(v_obj.lower) and not math.isfinite(v_obj.upper):
            containing = [
                eq for eq in problem.equations
                if abs(eq.linear_coeffs.get(obj_col, 0.0)) > 1e-15
            ]
            if (
                len(containing) == 1
                and containing[0].sense == EqSense.EQ
                and abs(containing[0].linear_coeffs[obj_col]) > 1e-12
            ):
                obj_eq_idx = containing[0].row
                obj_eq_coef = containing[0].linear_coeffs[obj_col]

        # Build variable mapping:
        #   x_j = shift_j + sum_k (coef * y_k),  y_k >= 0
        var_shift = [0.0] * n_orig
        var_terms: list[list[tuple[int, float]]] = [[] for _ in range(n_orig)]
        # Upper bound extra rows: (std_col, bound_val) -> y[std_col] <= bound_val
        ub_rows: list[tuple[int, float]] = []
        n_struct = 0

        for v in problem.variables:
            if obj_eq_idx is not None and v.col == obj_col:
                # Eliminated free objective variable; recovered from obj_eq after solve
                continue
            lo, up = v.lower, v.upper
            if math.isfinite(lo) and math.isfinite(up) and abs(up - lo) <= 1e-12:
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

        # 2. Build row-equilibrated standard-form constraint rows: M y = d, y >= 0
        # Tuple: (row_coeffs, rhs, orig_eq_idx_or_None, flipped, slack_col, row_scale, orig_rhs)
        std_rows: list[tuple[dict[int, float], float, Optional[int], bool, Optional[int], float, float]] = []
        n_cols = n_struct

        for eq in problem.equations:
            if eq.sense == EqSense.FREE or eq.row == obj_eq_idx:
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

            # Handle empty row (all fixed/zero coefficients) before scaling
            if not row_coeffs:
                rhs_tol = FEAS_TOL * max(1.0, abs(eq.rhs))
                infeas = False
                if eq.sense == EqSense.EQ and abs(rhs) > rhs_tol:
                    infeas = True
                elif eq.sense == EqSense.LE and 0.0 > rhs + rhs_tol:
                    infeas = True
                elif eq.sense == EqSense.GE and 0.0 < rhs - rhs_tol:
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

            # Equilibrate structural row coefficients BEFORE adding slack/surplus so that
            # max structural |a_ij| = 1.0 and the slack/surplus column has unit entry +-1.0.
            row_scale = max(abs(v) for v in row_coeffs.values())
            if row_scale > 0.0:
                inv_scale = 1.0 / row_scale
                row_coeffs = {k: v * inv_scale for k, v in row_coeffs.items()}
                rhs *= inv_scale
            else:
                row_scale = 1.0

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

            std_rows.append((row_coeffs, rhs, eq.row, flipped, slack_col, row_scale, eq.rhs))

        # Add upper-bound rows: y[sc] + s_ub = bound_val
        for sc, bound_val in ub_rows:
            s_ub = n_cols
            n_cols += 1
            std_rows.append(({sc: 1.0, s_ub: 1.0}, bound_val, None, False, s_ub, 1.0, bound_val))

        m_std = len(std_rows)

        # Objective in standard form: minimize sense_sign * x[obj_col]
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        c_obj = [0.0] * n_cols
        if obj_eq_idx is not None:
            obj_eq = problem.equations[obj_eq_idx]
            scale_obj = -sense_sign / obj_eq_coef
            for orig_col, a in obj_eq.linear_coeffs.items():
                if orig_col == obj_col:
                    continue
                coef = scale_obj * a
                for sc, mult in var_terms[orig_col]:
                    c_obj[sc] += coef * mult
        else:
            for sc, mult in var_terms[obj_col]:
                c_obj[sc] += sense_sign * mult

        c_norm = max((abs(c) for c in c_obj), default=0.0)

        # Trivial case: no active standard-form constraints
        if m_std == 0:
            if c_norm > 0.0:
                for col in range(n_cols):
                    if c_obj[col] / c_norm < -TOL:
                        return SolveResult(
                            solver_name=self.name,
                            solve_status=SolveStatus.NORMAL_COMPLETION,
                            model_status=ModelStatus.UNBOUNDED,
                            solve_time=time.perf_counter() - t0,
                            message="Unbounded problem (no constraints)",
                        )
            primal = list(var_shift)
            if obj_eq_idx is not None:
                obj_eq = problem.equations[obj_eq_idx]
                rem = obj_eq.rhs - sum(
                    a * primal[c] for c, a in obj_eq.linear_coeffs.items() if c != obj_col
                )
                val_obj = rem / obj_eq_coef
                primal[obj_col] = 0.0 if abs(val_obj) < 1e-15 else val_obj

            eq_levels = _compute_equation_levels(problem, primal)
            duals = [0.0] * m_orig
            if obj_eq_idx is not None:
                duals[obj_eq_idx] = 1.0 / obj_eq_coef
            reduced_costs = _compute_reduced_costs(problem, duals, c_norm)

            is_feas, _, feas_msg = verify_primal_feasibility(
                problem, primal, feas_tol=1e-5, check_integrality=False
            )
            if not is_feas:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                    model_status=ModelStatus.INTERMEDIATE_INFEASIBLE,
                    objective_value=primal[obj_col] if math.isfinite(primal[obj_col]) else None,
                    primal=primal,
                    reduced_costs=reduced_costs,
                    equation_levels=eq_levels,
                    duals=duals,
                    iterations=0,
                    solve_time=time.perf_counter() - t0,
                    message=f"Feasibility verification failed: {feas_msg}",
                )

            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.OPTIMAL,
                objective_value=primal[obj_col],
                primal=primal,
                reduced_costs=reduced_costs,
                equation_levels=eq_levels,
                duals=duals,
                iterations=0,
                solve_time=time.perf_counter() - t0,
                message="Optimal solution found",
            )

        # 3. Build Phase I tableau with artificial variables where needed
        art_cols: list[int] = []
        basis: list[int] = []
        n_total_p1 = n_cols
        for _, _, _, _, slack_col, _, _ in std_rows:
            if slack_col is not None:
                basis.append(slack_col)
            else:
                art_cols.append(n_total_p1)
                basis.append(n_total_p1)
                n_total_p1 += 1

        # Tableau T has (m_std + 1) rows and (n_total_p1 + 1) cols; last col is RHS, last row is reduced costs
        T: list[list[float]] = [[0.0] * (n_total_p1 + 1) for _ in range(m_std + 1)]
        for i, (rc, rhs, _, _, slack_col, _, _) in enumerate(std_rows):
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
            for i in range(m_std):
                if basis[i] in art_set:
                    row_i = T[i]
                    for j in range(n_total_p1 + 1):
                        obj_row[j] -= row_i[j]

            status, iters = _run_simplex(T, basis, m_std, n_total_p1, iter_limit, deadline=deadline)
            total_iters += iters
            if status == "reslim":
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.RESOURCE_INTERRUPT,
                    model_status=ModelStatus.INTERMEDIATE_INFEASIBLE,
                    iterations=total_iters,
                    solve_time=time.perf_counter() - t0,
                    message="Time limit reached in Phase I",
                )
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
                # Verify violation in unscaled row space (guards against large scaled RHS roundoff)
                genuinely_infeas = False
                for i in range(m_std):
                    if basis[i] in art_set:
                        aval = max(0.0, T[i][n_total_p1])
                        _, _, _, _, _, rscale, orig_rhs = std_rows[i]
                        if aval * rscale > FEAS_TOL * max(1.0, abs(orig_rhs)):
                            genuinely_infeas = True
                            break
                if genuinely_infeas:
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
                    # else: row i is redundant (0 = 0), omit from Phase II
                else:
                    active_rows.append(i)
        else:
            active_rows = list(range(m_std))

        if time.perf_counter() >= deadline:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.RESOURCE_INTERRUPT,
                model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message="Time limit reached before Phase II",
            )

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

        # Normalize c_obj during Phase II pivots so tiny objective coefficients are not masked by TOL
        if c_norm > 0.0:
            inv_c_norm = 1.0 / c_norm
            c_p2 = [c * inv_c_norm for c in c_obj]
        else:
            c_p2 = list(c_obj)

        obj_row2 = list(c_p2) + [0.0]
        for i in range(m_p2):
            cb = c_p2[basis2[i]]
            if abs(cb) > 1e-15:
                row_i = T2[i]
                for j in range(n_cols + 1):
                    obj_row2[j] -= cb * row_i[j]
        T2.append(obj_row2)

        rem_iters = max(0, iter_limit - total_iters)
        status2, iters2 = _run_simplex(T2, basis2, m_p2, n_cols, rem_iters, deadline=deadline)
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
        if status2 == "reslim":
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.RESOURCE_INTERRUPT,
                model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message="Time limit reached in Phase II",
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
            if abs(val) < 1e-15:
                val = 0.0
            y[basis2[i]] = val

        primal = [0.0] * n_orig
        for j in range(n_orig):
            if obj_eq_idx is not None and j == obj_col:
                continue
            xj = var_shift[j]
            for sc, mult in var_terms[j]:
                xj += mult * y[sc]
            if abs(xj) < 1e-15:
                xj = 0.0
            primal[j] = xj

        if obj_eq_idx is not None:
            obj_eq = problem.equations[obj_eq_idx]
            rem = obj_eq.rhs - sum(
                a * primal[c] for c, a in obj_eq.linear_coeffs.items() if c != obj_col
            )
            val_obj = rem / obj_eq_coef
            primal[obj_col] = 0.0 if abs(val_obj) < 1e-15 else val_obj

        obj_val = primal[obj_col]
        eq_levels = _compute_equation_levels(problem, primal)

        # 6. Independent primal feasibility & finiteness verification
        is_feas, _, feas_msg = verify_primal_feasibility(
            problem, primal, feas_tol=1e-5, check_integrality=False
        )
        if not is_feas:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                model_status=ModelStatus.INTERMEDIATE_INFEASIBLE,
                objective_value=obj_val if math.isfinite(obj_val) else None,
                primal=primal,
                equation_levels=eq_levels,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message=f"Simplex solution failed feasibility verification: {feas_msg}",
            )

        # 7. Extract exact duals by solving B_scaled^T * pi = c_B (using unscaled c_obj)
        # and unscaling pi_orig[i] = pi_scaled[i] / row_scale[i].
        duals = [0.0] * m_orig
        if obj_eq_idx is not None:
            duals[obj_eq_idx] = 1.0 / obj_eq_coef
        if m_p2 > 0:
            bt_mat = [[0.0] * m_p2 for _ in range(m_p2)]
            cb_vec = [c_obj[basis2[k]] for k in range(m_p2)]
            for r_idx, (rc, _, _, _, _, _, _) in enumerate(active_std_rows):
                for b_idx, b_col in enumerate(basis2):
                    val = rc.get(b_col, 0.0)
                    if val != 0.0:
                        bt_mat[b_idx][r_idx] = val
            pi_vec = _solve_linear_system(bt_mat, cb_vec)
            if pi_vec is not None:
                for r_idx, (_, _, orig_row, flipped, _, rscale, _) in enumerate(active_std_rows):
                    if orig_row is not None:
                        sign = -sense_sign if flipped else sense_sign
                        dval = (sign * pi_vec[r_idx]) / rscale
                        clean_tol = 1e-12 * max(1e-15, (c_norm / rscale) if c_norm > 0.0 else 1.0)
                        if abs(dval) < clean_tol:
                            dval = 0.0
                        duals[orig_row] = dval

        # Reduced costs (GAMS convention: d(obj_val)/d(x_j) = e_obj - A^T * duals)
        reduced_costs = _compute_reduced_costs(problem, duals, c_norm)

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


def _compute_equation_levels(problem: OptimizationProblem, primal: list[float]) -> list[float]:
    eq_levels = [0.0] * problem.num_eqs
    for eq in problem.equations:
        lvl = sum(coef * primal[col] for col, coef in eq.linear_coeffs.items())
        if abs(lvl) < 1e-15:
            lvl = 0.0
        eq_levels[eq.row] = lvl
    return eq_levels


def _compute_reduced_costs(
    problem: OptimizationProblem,
    duals: list[float],
    c_norm: float,
) -> list[float]:
    n_orig = problem.num_vars
    obj_col = problem.objective_col
    clean_tol = 1e-11 * max(1e-15, c_norm if c_norm > 0.0 else 1.0)
    reduced_costs = [0.0] * n_orig
    for j in range(n_orig):
        rc_j = 1.0 if j == obj_col else 0.0
        for eq in problem.equations:
            a_ij = eq.linear_coeffs.get(j, 0.0)
            if a_ij != 0.0:
                rc_j -= duals[eq.row] * a_ij
        if abs(rc_j) < clean_tol:
            rc_j = 0.0
        reduced_costs[j] = rc_j
    return reduced_costs


def _run_simplex(
    T: list[list[float]],
    basis: list[int],
    m: int,
    n: int,
    iter_limit: int,
    deadline: Optional[float] = None,
) -> tuple[str, int]:
    """Run tableau simplex iterations. Uses Dantzig rule and switches to Bland's rule on degeneracy."""
    iters = 0
    degenerate_streak = 0
    use_bland = False

    if deadline is not None and time.perf_counter() >= deadline:
        return "reslim", 0

    while iters < iter_limit:
        if deadline is not None and iters > 0 and (iters & 63) == 0:
            if time.perf_counter() >= deadline:
                return "reslim", iters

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
        if factor == 0.0:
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
        if max_val < 1e-14:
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
