"""Pure-Python Two-Phase Simplex LP Solver with exact dual/marginal extraction.

Zero third-party dependencies. Supports:
- Free, positive, negative, box-bounded, and fixed variables
- Equality (=e=), <= (=l=), and >= (=g=) constraints
- Minimizing and maximizing objectives
- Ruiz-style row + column equilibration scaling & objective normalization
- Phase I feasibility + Phase II optimality with Bland's anti-cycling safeguard
- Exact shadow-multiplier dual extraction (works even on degenerate redundant LPs)
- Exact GAMS-convention primals (.l), equation duals (.m), and reduced costs (.m)
"""

from __future__ import annotations

import math
import time
from fractions import Fraction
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
from opengams.solvers.duality import NOTHING, LinearSolver, as_written, confirm, is_huge, is_unproven, written_row


TOL = 1e-9
PHASE2_TOL = 1e-9
PIVOT_TOL = 1e-11
FEAS_TOL = 1e-7

# shortcut: disputed LPs beyond this size or time stay undecided; pivots on a factorization would allow larger ones
EXACT_SIZE = 250
EXACT_SECONDS = 10.0


class SimplexLPSolver(LinearSolver):
    name = "simplex"
    description = "Built-in pure-Python Two-Phase Simplex LP solver"
    supported_types = (ProblemType.LP, ProblemType.RMIP)
    is_builtin = True

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        started = time.perf_counter()
        result = self._solve(problem)
        if not self.prove:
            return result
        claimed_infeasible = result.model_status == ModelStatus.INFEASIBLE
        result = confirm(problem, result, self._solve)
        if is_unproven(result) and max(problem.num_vars, problem.num_eqs) <= EXACT_SIZE:
            left = float(problem.options.get("reslim", 60.0)) - (time.perf_counter() - started)
            exact = _solve_in_rationals(problem, time.perf_counter() + min(left, EXACT_SECONDS), claimed_infeasible)
            if exact is not None:
                exact.iterations += result.iterations
                exact.solve_time = time.perf_counter() - started
                return exact
        return result

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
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
        # This keeps objective coefficients directly in c_obj so scaling works even when objective
        # coefficients are tiny or mixed-scale (e.g. max x + 1e-10*y s.t. y <= 1e12).
        obj_eq_idx: Optional[int] = None
        obj_eq_coef = 1.0
        v_obj = problem.variables[obj_col]
        if not math.isfinite(v_obj.lower) and not math.isfinite(v_obj.upper):
            containing = [
                eq for eq in problem.equations
                if abs(eq.linear_coeffs.get(obj_col, 0.0)) > 0.0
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
        # Only fix a variable when lo == up (or tiny infeasible noise lo > up within FEAS_TOL).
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
            if math.isfinite(lo) and math.isfinite(up) and lo == up:
                var_shift[v.col] = lo
            elif math.isfinite(lo) and math.isfinite(up) and lo > up:
                # Within FEAS_TOL numerical noise (already rejected lo > up + FEAS_TOL above)
                var_shift[v.col] = 0.5 * (lo + up)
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
                # lo < up -> x = lo + y, 0 <= y <= up - lo
                var_shift[v.col] = lo
                var_terms[v.col].append((n_struct, 1.0))
                ub_rows.append((n_struct, up - lo))
                n_struct += 1
            else:
                # Free variable: x = y+ - y-
                var_terms[v.col].append((n_struct, 1.0))
                var_terms[v.col].append((n_struct + 1, -1.0))
                n_struct += 2

        # Raw structural objective in minimization form: minimize c_obj_struct^T y
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        c_obj_struct = [0.0] * n_struct
        if obj_eq_idx is not None:
            obj_eq = problem.equations[obj_eq_idx]
            scale_obj = -sense_sign / obj_eq_coef
            for orig_col, a in obj_eq.linear_coeffs.items():
                if orig_col == obj_col:
                    continue
                coef = scale_obj * a
                for sc, mult in var_terms[orig_col]:
                    c_obj_struct[sc] += coef * mult
        else:
            for sc, mult in var_terms[obj_col]:
                c_obj_struct[sc] += sense_sign * mult

        # 2. Collect raw structural rows (before row/column equilibration)
        # Tuple: (row_coeffs, rhs, orig_eq_row, sense, orig_rhs)
        raw_eq_rows: list[tuple[dict[int, float], float, int, EqSense, float]] = []

        for eq in problem.equations:
            if eq.sense == EqSense.FREE or eq.row == obj_eq_idx:
                continue
            row_coeffs: dict[int, float] = {}
            rhs = eq.rhs
            for orig_col, a in eq.linear_coeffs.items():
                rhs -= a * var_shift[orig_col]
                for sc, mult in var_terms[orig_col]:
                    nv = row_coeffs.get(sc, 0.0) + a * mult
                    if nv == 0.0:
                        row_coeffs.pop(sc, None)
                    else:
                        row_coeffs[sc] = nv

            # Handle empty row (all fixed/zero coefficients) using BOTH absolute & normalized checks
            if not row_coeffs:
                orig_row_scale = max((abs(a) for a in eq.linear_coeffs.values()), default=1.0)
                if orig_row_scale == 0.0:
                    orig_row_scale = 1.0
                if eq.sense == EqSense.EQ:
                    viol = abs(rhs)
                elif eq.sense == EqSense.LE:
                    viol = max(0.0, -rhs)
                elif eq.sense == EqSense.GE:
                    viol = max(0.0, rhs)
                else:
                    viol = 0.0
                abs_tol = FEAS_TOL * max(1.0, abs(eq.rhs))
                norm_viol = viol / orig_row_scale
                if viol > abs_tol or (orig_row_scale < 1.0 and norm_viol > FEAS_TOL):
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.NORMAL_COMPLETION,
                        model_status=ModelStatus.INFEASIBLE,
                        solve_time=time.perf_counter() - t0,
                        message=f"Infeasible empty equation {eq.full_name} (viol={viol:.3e}, norm={norm_viol:.3e})",
                    )
                continue

            # Skip trivially redundant single-variable non-negativity rows `a * y[sc] >= rhs`
            # (with a > 0, rhs <= 0) or `-a * y[sc] <= rhs` (with a > 0, rhs >= 0) since y[sc] >= 0
            # is already structural; keeping them distorts Ruiz column scaling on mixed-scale models.
            if len(row_coeffs) == 1:
                only_sc, only_a = next(iter(row_coeffs.items()))
                if (eq.sense == EqSense.GE and only_a > 0.0 and rhs <= 0.0) or (
                    eq.sense == EqSense.LE and only_a < 0.0 and rhs >= 0.0
                ):
                    continue

            raw_eq_rows.append((row_coeffs, rhs, eq.row, eq.sense, eq.rhs))

        # 2b. Ruiz-style row + column equilibration on structural matrix A
        # Substitute y[sc] = z[sc] / col_scale[sc] (z[sc] = col_scale[sc] * y[sc]).
        m_raw = len(raw_eq_rows)
        row_scale = [1.0] * m_raw
        col_scale = [1.0] * n_struct
        col_rows: list[list[tuple[int, float]]] = [[] for _ in range(n_struct)]
        for r_idx, (rc, _, _, _, _) in enumerate(raw_eq_rows):
            for sc, val in rc.items():
                col_rows[sc].append((r_idx, val))

        if m_raw > 0:
            # Prefer multi-variable rows over single-variable rows when computing column scales
            # so redundant single-variable bounds (e.g. y <= 1e12) do not distort mixed-scale rows,
            # and use infinity-norm (max) Ruiz equilibration so scaling never compounds across sweeps.
            eq_col_rows = [
                [(r, v) for r, v in ents if len(raw_eq_rows[r][0]) > 1] or ents
                for ents in col_rows
            ]
            for _ in range(4):
                for r_idx, (rc, _, _, _, _) in enumerate(raw_eq_rows):
                    rs = row_scale[r_idx]
                    rmax = max(abs(v) / (rs * col_scale[sc]) for sc, v in rc.items())
                    if rmax > 0.0:
                        row_scale[r_idx] *= rmax
                for sc in range(n_struct):
                    entries = eq_col_rows[sc]
                    if not entries:
                        continue
                    cs = col_scale[sc]
                    cscale = max(abs(v) / (row_scale[r_idx] * cs) for r_idx, v in entries)
                    if cscale > 0.0:
                        col_scale[sc] *= cscale
            # Final row normalization so max structural |A_scaled[i, sc]| == 1.0 (matches +-1 slack)
            for r_idx, (rc, _, _, _, _) in enumerate(raw_eq_rows):
                rs = row_scale[r_idx]
                rmax = max(abs(v) / (rs * col_scale[sc]) for sc, v in rc.items())
                if rmax > 0.0:
                    row_scale[r_idx] *= rmax

        # Scale structural columns that do NOT appear in structural rows using their upper bound
        # or objective coefficient so mixed-scale bounded/unconstrained variables stay O(1),
        # while avoiding blowing up `|c_j| / col_scale[j]` past 1e10 (which swamps small objective terms).
        ub_map = {sc: bval for sc, bval in ub_rows}
        for sc in range(n_struct):
            if col_rows[sc]:
                continue
            bval = ub_map.get(sc)
            c_abs = abs(c_obj_struct[sc])
            if bval is not None and bval > 0.0:
                if c_abs * bval <= 1e10:
                    col_scale[sc] = 1.0 / bval
                elif c_abs > 0.0:
                    col_scale[sc] = max(1.0 / bval, c_abs / 1e6)
            elif c_abs > 0.0:
                col_scale[sc] = c_abs

        # 2c. Build equilibrated standard-form rows: M z = d, z >= 0
        # Tuple: (row_coeffs, rhs, orig_eq_idx_or_None, flipped, slack_col, row_scale, orig_rhs)
        std_rows: list[tuple[dict[int, float], float, Optional[int], bool, Optional[int], float, float]] = []
        n_cols = n_struct

        for r_idx, (rc, rhs, orig_row, sense, orig_rhs) in enumerate(raw_eq_rows):
            rscale = row_scale[r_idx]
            scaled_rc: dict[int, float] = {}
            for sc, val in rc.items():
                sv = val / (rscale * col_scale[sc])
                if sv != 0.0:
                    scaled_rc[sc] = sv
            scaled_rhs = rhs / rscale

            slack_col: Optional[int] = None
            if sense == EqSense.LE:
                slack_col = n_cols
                scaled_rc[slack_col] = 1.0
                n_cols += 1
            elif sense == EqSense.GE:
                surplus_col = n_cols
                scaled_rc[surplus_col] = -1.0
                n_cols += 1

            flipped = False
            if scaled_rhs < -1e-15:
                flipped = True
                scaled_rhs = -scaled_rhs
                scaled_rc = {k: -v for k, v in scaled_rc.items()}
                # If we had a +1 slack, it is now -1, so not an initial basis column
                slack_col = None

            std_rows.append((scaled_rc, scaled_rhs, orig_row, flipped, slack_col, rscale, orig_rhs))

        # Add scaled upper-bound rows: z[sc] + s_ub = bound_val * col_scale[sc]
        for sc, bound_val in ub_rows:
            s_ub = n_cols
            n_cols += 1
            scaled_bound = bound_val * col_scale[sc]
            std_rows.append(({sc: 1.0, s_ub: 1.0}, scaled_bound, None, False, s_ub, 1.0, bound_val))

        m_std = len(std_rows)

        # Scaled objective in z-space: c_obj[sc] = c_obj_struct[sc] / col_scale[sc]
        c_obj = [0.0] * n_cols
        for sc in range(n_struct):
            c_obj[sc] = c_obj_struct[sc] / col_scale[sc]

        c_norm = max((abs(c) for c in c_obj), default=0.0)

        # Trivial case: no active standard-form constraints
        if m_std == 0:
            if c_norm > 0.0:
                for col in range(n_cols):
                    if c_obj[col] / c_norm < -PHASE2_TOL:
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
                rem_terms = [obj_eq.rhs]
                for c, a in obj_eq.linear_coeffs.items():
                    if c != obj_col:
                        rem_terms.append(-a * primal[c])
                rem = math.fsum(rem_terms)
                val_obj = rem / obj_eq_coef
                primal[obj_col] = 0.0 if val_obj == 0.0 else val_obj

            eq_levels = _compute_equation_levels(problem, primal)
            duals = [0.0] * m_orig
            if obj_eq_idx is not None:
                duals[obj_eq_idx] = 1.0 / obj_eq_coef
            reduced_costs = _compute_reduced_costs(problem, duals)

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

        # 3. Build Phase I tableau + shadow row-combination matrix U (m_std x m_std = I)
        # Invariant across ALL Phase I & II pivots: row r of tableau = sum_i U[r][i] * std_row[i].
        # This guarantees exact simplex multipliers even when redundant rows are dropped!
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
        U: list[list[float]] = [[0.0] * m_std for _ in range(m_std)]
        for i, (rc, rhs, _, _, slack_col, _, _) in enumerate(std_rows):
            row_i = T[i]
            for col, val in rc.items():
                row_i[col] = val
            if slack_col is None:
                row_i[basis[i]] = 1.0
            row_i[n_total_p1] = rhs
            U[i][i] = 1.0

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

            status, iters = _run_simplex(
                T, basis, m_std, n_total_p1, iter_limit,
                deadline=deadline, U=U, u_rows=m_std, u_cols=m_std, enter_tol=TOL,
            )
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

            # Check Phase I infeasibility directly in normalized equilibrated coordinates.
            # NEVER multiply back by tiny row_scale (which would mask tiny-coeff infeasibility!).
            p1_obj = -T[m_std][n_total_p1]
            max_rhs_scaled = max((abs(r[1]) for r in std_rows), default=1.0)
            p1_tol = max(FEAS_TOL, 1e-13 * max_rhs_scaled)
            if p1_obj > p1_tol:
                # The multipliers of the rows that contradict each other, from the columns of the first basis
                proof = [0.0] * m_orig
                art_of = iter(art_cols)
                for _, _, orig_row, flipped, slack_col, rscale, _ in std_rows:
                    pi_i = -T[m_std][slack_col] if slack_col is not None else 1.0 - T[m_std][next(art_of)]
                    if orig_row is not None:
                        proof[orig_row] = (-pi_i if flipped else pi_i) / rscale
                return SolveResult(
                    duals=proof if self.prove else [],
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
                        _pivot(T, basis, m_std, n_total_p1, i, piv_col, U=U, u_rows=m_std, u_cols=m_std)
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

        # 4. Build Phase II tableau + shadow matrix U2 (m_p2 + 1 rows x m_std cols)
        m_p2 = len(active_rows)
        T2: list[list[float]] = []
        U2: list[list[float]] = []
        basis2: list[int] = []
        for idx in active_rows:
            old_row = T[idx]
            T2.append(old_row[:n_cols] + [old_row[n_total_p1]])
            U2.append(U[idx][:])
            basis2.append(basis[idx])

        # Normalize c_obj during Phase II pivots so tiny objective coefficients are not masked
        if c_norm > 0.0:
            inv_c_norm = 1.0 / c_norm
            c_p2 = [c * inv_c_norm for c in c_obj]
        else:
            c_p2 = list(c_obj)

        obj_row2 = list(c_p2) + [0.0]
        u_obj2 = [0.0] * m_std
        for i in range(m_p2):
            cb = c_p2[basis2[i]]
            if cb != 0.0:
                row_i = T2[i]
                for j in range(n_cols + 1):
                    obj_row2[j] -= cb * row_i[j]
                u_i = U2[i]
                for k in range(m_std):
                    u_obj2[k] -= cb * u_i[k]
        T2.append(obj_row2)
        U2.append(u_obj2)

        rem_iters = max(0, iter_limit - total_iters)
        status2, iters2 = _run_simplex(
            T2, basis2, m_p2, n_cols, rem_iters,
            deadline=deadline, U=U2, u_rows=m_p2 + 1, u_cols=m_std, enter_tol=PHASE2_TOL,
        )
        total_iters += iters2

        # Helper to extract primal, duals, and reduced costs from current Phase II tableau
        def _extract_solution() -> tuple[list[float], list[float], list[float]]:
            z_vec = [0.0] * n_cols
            for i in range(m_p2):
                val = T2[i][n_cols]
                if abs(val) < 1e-15:
                    val = 0.0
                z_vec[basis2[i]] = val

            y_vec = [z_vec[sc] / col_scale[sc] for sc in range(n_struct)]
            prim = [0.0] * n_orig
            for j in range(n_orig):
                if obj_eq_idx is not None and j == obj_col:
                    continue
                xj = var_shift[j]
                tscale = abs(xj)
                for sc, mult in var_terms[j]:
                    term = mult * y_vec[sc]
                    xj += term
                    tscale = max(tscale, abs(term))
                if tscale > 0.0 and abs(xj) < 1e-14 * tscale:
                    xj = 0.0
                prim[j] = xj

            if obj_eq_idx is not None:
                obj_eq = problem.equations[obj_eq_idx]
                rem_terms = [obj_eq.rhs]
                for c, a in obj_eq.linear_coeffs.items():
                    if c != obj_col:
                        rem_terms.append(-a * prim[c])
                rem = math.fsum(rem_terms)
                val_obj = rem / obj_eq_coef
                prim[obj_col] = 0.0 if val_obj == 0.0 else val_obj

            # Exact duals directly from shadow objective row U2[m_p2]:
            # At optimality: c_p2 - pi_p2^T A = T2[m_p2] >= 0 with pi_p2 = -U2[m_p2],
            # so pi_scaled = -c_norm * U2[m_p2] and duals[orig_row] = sign * pi_scaled[i] / rscale[i].
            d_vec = [0.0] * m_orig
            if obj_eq_idx is not None:
                d_vec[obj_eq_idx] = 1.0 / obj_eq_coef
            if m_p2 > 0 and c_norm > 0.0:
                u_final = U2[m_p2]
                for i in range(m_std):
                    u_val = u_final[i]
                    if abs(u_val) < 1e-13:
                        continue
                    _, _, orig_row, flipped, _, rscale, _ = std_rows[i]
                    if orig_row is not None:
                        pi_i = -c_norm * u_val
                        sign = -sense_sign if flipped else sense_sign
                        d_vec[orig_row] = (sign * pi_i) / rscale

            rc_vec = _compute_reduced_costs(problem, d_vec)
            return prim, d_vec, rc_vec

        # Dual feasibility verification: if any variable reduced cost or equation dual still
        # violates dual feasibility (e.g. mixed scales below PHASE2_TOL), continue pivoting with
        # tighter enter_tol=1e-16 before deciding whether optimality is actually proven.
        if status2 == "optimal" and total_iters < iter_limit:
            primal_chk, duals_chk, rc_chk = _extract_solution()
            dual_ok, _ = _check_dual_feasibility(
                problem,
                primal_chk,
                duals_chk,
                rc_chk,
                sense_sign,
                obj_eq_idx,
                strict_interior=True,
            )
            if not dual_ok and any(T2[m_p2][j] < -1e-16 for j in range(n_cols)):
                rem_iters2 = max(0, iter_limit - total_iters)
                status2, iters3 = _run_simplex(
                    T2, basis2, m_p2, n_cols, rem_iters2,
                    deadline=deadline, U=U2, u_rows=m_p2 + 1, u_cols=m_std, enter_tol=1e-16,
                )
                total_iters += iters3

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

        # 5. Extract final primal, duals, reduced costs, and equation levels
        primal, duals, reduced_costs = _extract_solution()
        obj_val = primal[obj_col]
        eq_levels = _compute_equation_levels(problem, primal)

        # 6. Independent primal AND dual feasibility verification (NEVER certify OPTIMAL if dual fails!)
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

        dual_ok, dual_msg = _check_dual_feasibility(
            problem, primal, duals, reduced_costs, sense_sign, obj_eq_idx
        )
        if not dual_ok:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                objective_value=obj_val if math.isfinite(obj_val) else None,
                primal=primal,
                reduced_costs=reduced_costs,
                equation_levels=eq_levels,
                duals=duals,
                iterations=total_iters,
                solve_time=time.perf_counter() - t0,
                message=f"Simplex solution failed dual feasibility verification: {dual_msg}",
            )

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


def _solve_in_rationals(problem: OptimizationProblem, deadline: float, claimed_infeasible: bool) -> Optional[SolveResult]:
    """Two-phase simplex method without any rounding, for the few LPs where tolerances do not settle the result.

    None if the time is up, if only tolerances make the problem feasible, so that rational numbers do not help, or if the
    result rests on the last digits of numbers that are not rational.
    """
    sign = 1 if problem.sense == ObjSense.MIN else -1
    # x = shift + sum(factor*y) with y >= 0
    shift: list[Fraction] = []
    parts: list[list[tuple[int, int]]] = []
    size = 0
    rows: list[tuple[dict[int, Fraction], Fraction, EqSense, int]] = []  # with the row of the equation, or -1
    for v in problem.variables:
        if v.lower > v.upper:
            return None
        has_lower = math.isfinite(v.lower)
        shift.append(as_written(v.lower if has_lower else v.upper if math.isfinite(v.upper) else 0))
        if v.lower == v.upper:
            parts.append([])
            continue
        parts.append([(size, 1 if has_lower or math.isinf(v.upper) else -1)])
        if has_lower and math.isfinite(v.upper):
            rows.append(({size: Fraction(1)}, as_written(v.upper) - as_written(v.lower), EqSense.LE, -1))
        size += 1
        if math.isinf(v.lower) and math.isinf(v.upper):
            parts[-1].append((size, -1))
            size += 1
    for eq in problem.equations:
        if eq.sense != EqSense.FREE:
            const, coefficients = written_row(eq)
            if "_unknown" in vars(eq):
                return None
            line = {k: factor * c for col, c in coefficients.items() for k, factor in parts[col]}
            rows.append((line, -const - sum(c * shift[col] for col, c in coefficients.items()), eq.sense, eq.row))

    # Each row gets a slack, and an artificial column where that cannot be basic. Column -1 is the right side
    tableau: list[dict[int, Fraction]] = []
    basis: list[int] = []
    unit: list[tuple[int, int]] = []  # the column that was basic first in a row, and by which sign the row was multiplied
    artificial: set[int] = set()
    for line, right, sense, _ in rows:
        flip = -1 if right < 0 or right == 0 and sense == EqSense.GE else 1
        row = {k: flip * a for k, a in line.items()}
        row[-1] = flip * right
        if sense != EqSense.EQ:
            row[size] = Fraction(flip if sense == EqSense.LE else -flip)
            size += 1
        if sense == EqSense.EQ or row[size - 1] < 0:
            artificial.add(size)
            row[size] = Fraction(1)
            size += 1
        basis.append(size - 1)
        unit.append((size - 1, flip))
        tableau.append(row)

    def subtract(target: dict[int, Fraction], factor: Fraction, row: dict[int, Fraction]) -> None:
        for k, a in row.items():
            if total := target.get(k, 0) - factor * a:
                target[k] = total
            else:
                target.pop(k, None)

    def pivot(n: int, col: int, costs: dict[int, Fraction]) -> None:
        scale = tableau[n][col]
        row = tableau[n] = {k: a / scale for k, a in tableau[n].items()}
        for target in (*tableau[:n], *tableau[n + 1:], costs):
            if factor := target.get(col):
                subtract(target, factor, row)
        basis[n] = col

    iterations = 0

    def minimize(costs: dict[int, Fraction], banned: set[int]) -> Optional[int]:
        """-1 at the minimum, else the column that improves the costs without end; None if the time is up."""
        nonlocal iterations
        stalled = 0
        while True:
            if time.perf_counter() >= deadline:
                return None
            improving = [k for k, c in costs.items() if c < 0 and k >= 0 and k not in banned]
            if not improving:
                return -1
            # The steepest column, but the first one after steps without progress, which cannot cycle
            col = min(improving, key=lambda k: costs[k]) if stalled < 10 else min(improving)
            ratios = [(row.get(-1, Fraction(0)) / row[col], basis[n], n) for n, row in enumerate(tableau) if row.get(col, 0) > 0]
            if not ratios:
                return col
            step, _, n = min(ratios)
            stalled = 0 if step else stalled + 1
            pivot(n, col, costs)
            iterations += 1

    if artificial:
        costs = {k: Fraction(1) for k in artificial}
        for n, col in enumerate(basis):
            if col in artificial:
                subtract(costs, Fraction(1), tableau[n])
        if minimize(costs, set()) is None:
            return None
        if costs.get(-1):
            return SolveResult(
                SimplexLPSolver.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.INFEASIBLE, iterations=iterations,
                message="Model is infeasible (proven in rational arithmetic)") if claimed_infeasible and abs(costs[-1]) > NOTHING else None
        for n, col in enumerate(basis):
            if col in artificial and (other := next((k for k in tableau[n] if k >= 0 and k not in artificial), None)) is not None:
                pivot(n, other, costs)
    costs = {k: Fraction(sign * factor) for k, factor in parts[problem.objective_col]}
    for n, col in enumerate(basis):
        if factor := costs.get(col):
            subtract(costs, factor, tableau[n])
    endless = minimize(costs, artificial)
    if endless is None:
        return None
    if endless >= 0:
        moves = {endless: Fraction(1), **{col: -row.get(endless, Fraction(0)) for col, row in zip(basis, tableau)}}
        fastest = max(abs(sum(factor * moves.get(k, 0) for k, factor in pieces)) for pieces in parts)
        if -costs[endless] <= NOTHING * fastest:
            return None
        rate = float(-costs[endless] / fastest)
        return SolveResult(
            SimplexLPSolver.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.UNBOUNDED, iterations=iterations,
            message=f"Model is unbounded: the objective improves by {rate:.3g} for each unit of the variable that moves most, "
                    "without end. If that is only rounding in the coefficients, give the variables bounds")
    values = {col: row.get(-1, Fraction(0)) for col, row in zip(basis, tableau)}
    if any(is_huge(value) for value in (*values.values(), *costs.values())):
        return None
    try:
        primal = [float(at + sum(factor * values.get(k, 0) for k, factor in pieces)) for at, pieces in zip(shift, parts)]
        duals = [0.0] * problem.num_eqs
        for (_, _, _, number), (col, flip) in zip(rows, unit):
            if number >= 0:
                duals[number] = float(-sign * flip * costs.get(col, Fraction(0)))
    except OverflowError:
        return None
    if not verify_primal_feasibility(problem, primal, feas_tol=1e-5, check_integrality=False)[0]:
        return None
    return SolveResult(
        SimplexLPSolver.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL, objective_value=primal[problem.objective_col],
        primal=primal, reduced_costs=_compute_reduced_costs(problem, duals), equation_levels=_compute_equation_levels(problem, primal),
        duals=duals, iterations=iterations, message="Optimal solution found in rational arithmetic")


def _check_dual_feasibility(
    problem: OptimizationProblem,
    primal: list[float],
    duals: list[float],
    reduced_costs: list[float],
    sense_sign: float,
    obj_eq_idx: Optional[int],
    strict_interior: bool = False,
) -> tuple[bool, str]:
    """Verify both variable reduced costs AND equation dual signs / complementary slackness."""
    obj_col = problem.objective_col

    # 1. Equation dual sign & complementary slackness check
    max_dual = max((abs(d) for d in duals), default=0.0)
    dual_tol = 1e-9 * max(1.0, max_dual)
    for eq in problem.equations:
        if eq.sense in (EqSense.FREE, EqSense.EQ) or eq.row == obj_eq_idx:
            continue
        d_min = sense_sign * duals[eq.row]
        if eq.sense == EqSense.LE:
            if d_min > dual_tol:
                return False, f"Wrong-sign dual on <= equation {eq.full_name}: {duals[eq.row]:.3e}"
        elif eq.sense == EqSense.GE:
            if d_min < -dual_tol:
                return False, f"Wrong-sign dual on >= equation {eq.full_name}: {duals[eq.row]:.3e}"

        # Complementary slackness: a strictly slack inequality cannot carry a large nonzero dual
        lvl = sum(coef * primal[col] for col, coef in eq.linear_coeffs.items())
        slack = (eq.rhs - lvl) if eq.sense == EqSense.LE else (lvl - eq.rhs)
        row_scale = max((abs(c) for c in eq.linear_coeffs.values()), default=1.0)
        if slack > 1e-6 * max(1.0, abs(eq.rhs), row_scale) and abs(duals[eq.row]) > 1e-7 * max(1.0, max_dual):
            return (
                False,
                f"Complementary slackness violated on {eq.full_name} (slack={slack:.3e}, dual={duals[eq.row]:.3e})",
            )

    # 2. Variable reduced-cost dual feasibility check (scaled per column so tiny objective terms
    # like 1e-10*y on [0,1] are caught while normal float64 roundoff on 1e6 rows is accepted).
    for v in problem.variables:
        if obj_eq_idx is not None and v.col == obj_col:
            continue
        lo, up = v.lower, v.upper
        if math.isfinite(lo) and math.isfinite(up) and lo == up:
            continue
        val = primal[v.col]
        rc_min = sense_sign * reduced_costs[v.col]
        col_dual_scale = 0.0
        for eq in problem.equations:
            a_ij = eq.linear_coeffs.get(v.col, 0.0)
            if a_ij != 0.0:
                col_dual_scale = max(col_dual_scale, abs(duals[eq.row] * a_ij))
        tol = max(1e-12, 1e-10 * col_dual_scale)
        tight_tol = max(1e-15, 1e-12 * col_dual_scale)
        at_lo = math.isfinite(lo) and val <= lo + 1e-7 * max(1.0, abs(lo))
        at_up = math.isfinite(up) and val >= up - 1e-7 * max(1.0, abs(up))
        if at_lo and not at_up:
            if rc_min < -tol:
                return False, f"Negative reduced cost on {v.full_name} at lower bound: {rc_min:.3e}"
            if math.isfinite(up) and rc_min * (up - lo) < -tight_tol:
                return False, f"Improving reduced cost on bounded {v.full_name}: {rc_min:.3e}"
            if not math.isfinite(up) and rc_min < -tight_tol:
                return False, f"Improving reduced cost on unbounded-above {v.full_name}: {rc_min:.3e}"
        elif at_up and not at_lo:
            if rc_min > tol:
                return False, f"Positive reduced cost on {v.full_name} at upper bound: {rc_min:.3e}"
            if math.isfinite(lo) and rc_min * (up - lo) > tight_tol:
                return False, f"Improving reduced cost on bounded {v.full_name}: {rc_min:.3e}"
            if not math.isfinite(lo) and rc_min > tight_tol:
                return False, f"Improving reduced cost on unbounded-below {v.full_name}: {rc_min:.3e}"
        elif not at_lo and not at_up:
            interior_tol = (
                tight_tol
                if strict_interior
                else max(1e-11, 1e-8 * col_dual_scale)
            )
            if abs(rc_min) > interior_tol:
                return False, f"Nonzero reduced cost on interior {v.full_name}: {rc_min:.3e}"
    return True, ""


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
) -> list[float]:
    n_orig = problem.num_vars
    obj_col = problem.objective_col
    reduced_costs = [0.0] * n_orig
    for j in range(n_orig):
        rc_j = 1.0 if j == obj_col else 0.0
        term_scale = abs(rc_j)
        for eq in problem.equations:
            a_ij = eq.linear_coeffs.get(j, 0.0)
            if a_ij != 0.0:
                term = duals[eq.row] * a_ij
                rc_j -= term
                term_scale = max(term_scale, abs(term))
        if term_scale > 0.0 and abs(rc_j) < 1e-12 * term_scale:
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
    U: Optional[list[list[float]]] = None,
    u_rows: int = 0,
    u_cols: int = 0,
    enter_tol: float = TOL,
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
                if obj_row[j] < -enter_tol:
                    enter_col = j
                    break
        else:
            best_rc = -enter_tol
            for j in range(n):
                if obj_row[j] < best_rc:
                    best_rc = obj_row[j]
                    enter_col = j

        if enter_col == -1:
            return "optimal", iters

        # Minimum ratio test (relative tie-breaking so 0.0 strictly beats tiny positive ratios).
        # If no row exceeds PIVOT_TOL (1e-11), do a fallback pass down to 1e-13 * row_norm so
        # genuine tiny constraints (e.g. x + 1e-11*y <= 1 alongside 1e-11*x + y >= 1) are never
        # discarded as unbounded, while 1e-15 pivot cancellation noise is still rejected.
        leave_row = -1
        min_ratio = float("inf")
        for i in range(m):
            a_ik = T[i][enter_col]
            if a_ik > PIVOT_TOL:
                rhs_i = T[i][n]
                if rhs_i < 0.0 and rhs_i > -1e-11:
                    rhs_i = 0.0
                ratio = rhs_i / a_ik
                tie_tol = 1e-12 * max(1e-15, min(ratio, min_ratio) if math.isfinite(min_ratio) else ratio)
                if ratio < min_ratio - tie_tol:
                    min_ratio = ratio
                    leave_row = i
                elif abs(ratio - min_ratio) <= tie_tol:
                    # Tie-breaking: Bland's rule (smallest basic variable index)
                    if leave_row == -1 or basis[i] < basis[leave_row]:
                        leave_row = i

        if leave_row == -1:
            for i in range(m):
                a_ik = T[i][enter_col]
                if a_ik > 1e-14:
                    row_max_i = max((abs(v) for v in T[i][:n]), default=1.0)
                    if a_ik <= 1e-14 * max(1.0, row_max_i):
                        continue
                    rhs_i = T[i][n]
                    if rhs_i < 0.0 and rhs_i > -1e-11:
                        rhs_i = 0.0
                    ratio = rhs_i / a_ik
                    tie_tol = 1e-12 * max(1e-15, min(ratio, min_ratio) if math.isfinite(min_ratio) else ratio)
                    if ratio < min_ratio - tie_tol:
                        min_ratio = ratio
                        leave_row = i
                    elif abs(ratio - min_ratio) <= tie_tol:
                        if leave_row == -1 or basis[i] < basis[leave_row]:
                            leave_row = i

        if leave_row == -1:
            return "unbounded", iters

        if min_ratio <= 1e-14:
            degenerate_streak += 1
            if degenerate_streak >= 8:
                use_bland = True
        else:
            degenerate_streak = 0
            use_bland = False

        _pivot(T, basis, m, n, leave_row, enter_col, U=U, u_rows=u_rows, u_cols=u_cols)
        iters += 1

    return "iterlim", iters


def _pivot(
    T: list[list[float]],
    basis: list[int],
    m: int,
    n: int,
    leave_row: int,
    enter_col: int,
    U: Optional[list[list[float]]] = None,
    u_rows: int = 0,
    u_cols: int = 0,
) -> None:
    """Perform a Gauss-Jordan pivot on (leave_row, enter_col), mirroring ops on shadow matrix U."""
    piv_row = T[leave_row]
    piv_val = piv_row[enter_col]
    inv_piv = 1.0 / piv_val

    for j in range(n + 1):
        piv_row[j] *= inv_piv
    piv_row[enter_col] = 1.0

    u_piv_row = None
    if U is not None:
        u_piv_row = U[leave_row]
        for k in range(u_cols):
            u_piv_row[k] *= inv_piv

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
        if U is not None and i < u_rows:
            u_row_i = U[i]
            assert u_piv_row is not None
            for k in range(u_cols):
                u_row_i[k] -= factor * u_piv_row[k]

    basis[leave_row] = enter_col
