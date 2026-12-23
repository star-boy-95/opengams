"""Pure-Python Nonlinear Programming (NLP / QCP) Solver.

Uses Powell-Hestenes-Rockafellar (PHR) Augmented Lagrangian with Projected L-BFGS
and exact reverse-mode Automatic Differentiation gradients.
Zero third-party dependencies.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Optional

from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
)
from opengams.solvers.base import SolverBackend


class AugmentedLagrangianNLPSolver(SolverBackend):
    name = "auglag"
    description = "Built-in pure-Python PHR Augmented Lagrangian + Projected L-BFGS NLP/QCP solver"
    supported_types = (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP)
    is_builtin = True

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        t0 = time.perf_counter()
        n = problem.num_vars
        m = problem.num_eqs
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        obj_col = problem.objective_col

        lo = [v.lower for v in problem.variables]
        up = [v.upper for v in problem.variables]

        # Attempt GAMS objective-equation elimination:
        # If obj_col is free and appears linearly with coefficient a != 0 in a single
        # equality equation `obj_eq` (and nowhere else), eliminate obj_col cleanly!
        obj_eq_idx, obj_eq_coef = _find_eliminable_obj_eq(problem)

        # Build initial point inside box bounds
        x = [0.0] * n
        for j, v in enumerate(problem.variables):
            xj = v.initial
            if math.isfinite(lo[j]) and math.isfinite(up[j]):
                if xj <= lo[j] or xj >= up[j]:
                    xj = 0.5 * (lo[j] + up[j])
            elif math.isfinite(lo[j]):
                if xj < lo[j]:
                    xj = lo[j] + (1.0 if lo[j] >= 0 else 0.0)
            elif math.isfinite(up[j]):
                if xj > up[j]:
                    xj = up[j] - 1.0
            x[j] = xj

        # Active constraints (excluding eliminated objective equation & =n= rows)
        eq_constraints: list[EquationIR] = []
        ineq_constraints: list[tuple[EquationIR, float]] = []  # (eq, sign so sign * residual <= 0)
        for eq in problem.equations:
            if eq.row == obj_eq_idx or eq.sense == EqSense.FREE:
                continue
            if eq.sense == EqSense.EQ:
                eq_constraints.append(eq)
            elif eq.sense == EqSense.LE:
                ineq_constraints.append((eq, 1.0))
            elif eq.sense == EqSense.GE:
                ineq_constraints.append((eq, -1.0))

        def eval_objective(xv: list[float]) -> tuple[float, list[float]]:
            """Return (sense_sign * obj_val, gradient w.r.t. xv)."""
            grad = [0.0] * n
            if obj_eq_idx is not None:
                # eq: a * x[obj_col] + h(x_other) = 0  =>  x[obj_col] = -h(x_other) / a
                # Evaluate eq with x[obj_col] = 0 to get h(x_other) and its gradient
                x_tmp = list(xv)
                x_tmp[obj_col] = 0.0
                r_val, r_grad = problem.equations[obj_eq_idx].eval_residual(x_tmp)
                scale = -sense_sign / obj_eq_coef
                f_val = scale * r_val
                for col, g in r_grad.items():
                    if col != obj_col:
                        grad[col] = scale * g
                return f_val, grad
            grad[obj_col] = sense_sign
            return sense_sign * xv[obj_col], grad

        # Active variable indices (exclude eliminated obj_col and fixed variables)
        free_mask = [True] * n
        if obj_eq_idx is not None:
            free_mask[obj_col] = False
        for j in range(n):
            if math.isfinite(lo[j]) and math.isfinite(up[j]) and abs(up[j] - lo[j]) <= 1e-12:
                x[j] = lo[j]
                free_mask[j] = False

        # PHR Augmented Lagrangian parameters
        lam_eq = [0.0] * len(eq_constraints)
        lam_in = [0.0] * len(ineq_constraints)
        rho = 10.0
        rho_max = 1e8
        max_outer = 35
        total_inner_iters = 0
        prev_viol = float("inf")

        def eval_aug_lag(xv: list[float], cur_rho: float) -> tuple[float, list[float]]:
            val, grad = eval_objective(xv)

            # Equalities: lam * c + 0.5 * rho * c^2
            for idx, eq in enumerate(eq_constraints):
                c, cg = eq.eval_residual(xv)
                val += lam_eq[idx] * c + 0.5 * cur_rho * c * c
                mult = lam_eq[idx] + cur_rho * c
                for col, g in cg.items():
                    if free_mask[col]:
                        grad[col] += mult * g

            # Inequalities g(x) <= 0: (max(0, lam + rho * g)^2 - lam^2) / (2 * rho)
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r, rg = eq.eval_residual(xv)
                g_val = sgn * r
                w = lam_in[idx] + cur_rho * g_val
                if w > 0.0:
                    val += (w * w - lam_in[idx] * lam_in[idx]) / (2.0 * cur_rho)
                    mult = w * sgn
                    for col, dg in rg.items():
                        if free_mask[col]:
                            grad[col] += mult * dg
                else:
                    val -= (lam_in[idx] * lam_in[idx]) / (2.0 * cur_rho)

            return val, grad

        def max_violation(xv: list[float]) -> float:
            mv = 0.0
            for eq in eq_constraints:
                c, _ = eq.eval_residual(xv)
                mv = max(mv, abs(c))
            for eq, sgn in ineq_constraints:
                r, _ = eq.eval_residual(xv)
                mv = max(mv, max(0.0, sgn * r))
            return mv

        converged = False
        for outer in range(max_outer):
            inner_tol = max(1e-8, 1e-3 / (2.5 ** outer))
            x, inner_iters, pgrad_norm = _projected_lbfgs(
                func=lambda xv: eval_aug_lag(xv, rho),
                x0=x,
                lo=lo,
                up=up,
                free_mask=free_mask,
                tol=inner_tol,
                max_iter=200,
            )
            total_inner_iters += inner_iters

            viol = max_violation(x)
            if viol < 1e-6 and pgrad_norm < 1e-5:
                converged = True
                break

            # Update Lagrange multipliers
            for idx, eq in enumerate(eq_constraints):
                c, _ = eq.eval_residual(x)
                lam_eq[idx] = max(-1e9, min(1e9, lam_eq[idx] + rho * c))
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r, _ = eq.eval_residual(x)
                lam_in[idx] = max(0.0, min(1e9, lam_in[idx] + rho * (sgn * r)))

            if viol > 0.25 * prev_viol:
                rho = min(rho_max, rho * 5.0)
            prev_viol = viol

        # Recover eliminated objective variable value
        if obj_eq_idx is not None:
            x[obj_col] = 0.0
            r_val, _ = problem.equations[obj_eq_idx].eval_residual(x)
            x[obj_col] = -r_val / obj_eq_coef

        final_viol = max_violation(x)
        obj_val = x[obj_col]

        # Compute equation levels and duals (GAMS convention: d(obj)/d(rhs))
        eq_levels = [0.0] * m
        duals = [0.0] * m
        for eq in problem.equations:
            r_val, _ = eq.eval_residual(x)
            eq_levels[eq.row] = r_val + eq.rhs

        if obj_eq_idx is not None:
            duals[obj_eq_idx] = 1.0 / obj_eq_coef
        for idx, eq in enumerate(eq_constraints):
            # In AL we had +lam * (lhs - rhs), so d(sense*obj)/d(rhs) = lam => d(obj)/d(rhs) = sense_sign * lam
            duals[eq.row] = sense_sign * lam_eq[idx]
        for idx, (eq, sgn) in enumerate(ineq_constraints):
            # For <= (sgn=+1): g = lhs - rhs <= 0, lam_in >= 0, d(sense*obj)/d(rhs) = -lam_in -> d(obj)/d(rhs) = -sense_sign * lam_in
            # For >= (sgn=-1): g = rhs - lhs <= 0, lam_in >= 0, d(sense*obj)/d(rhs) = +lam_in -> d(obj)/d(rhs) = +sense_sign * lam_in
            duals[eq.row] = -sense_sign * sgn * lam_in[idx]

        # Compute variable reduced costs from Lagrangian gradient
        reduced_costs = [0.0] * n
        for j in range(n):
            rc = 1.0 if j == obj_col else 0.0
            for eq in problem.equations:
                _, g = eq.eval_residual(x)
                if j in g:
                    rc -= duals[eq.row] * g[j]
            if abs(rc) < 1e-8:
                rc = 0.0
            reduced_costs[j] = rc

        if final_viol < 1e-4:
            mstat = ModelStatus.LOCALLY_OPTIMAL if converged or final_viol < 1e-5 else ModelStatus.LOCALLY_OPTIMAL
            msg = f"Locally optimal NLP solution found (max violation={final_viol:.2e})"
        else:
            mstat = ModelStatus.LOCALLY_INFEASIBLE
            msg = f"NLP did not reach feasibility (max violation={final_viol:.2e})"

        return SolveResult(
            solver_name=self.name,
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=mstat,
            objective_value=obj_val,
            primal=x,
            reduced_costs=reduced_costs,
            equation_levels=eq_levels,
            duals=duals,
            iterations=total_inner_iters,
            solve_time=time.perf_counter() - t0,
            message=msg,
        )


def _find_eliminable_obj_eq(problem: OptimizationProblem) -> tuple[Optional[int], float]:
    """Check if problem.objective_col is a free variable defined linearly by a single equality equation."""
    obj_col = problem.objective_col
    v = problem.variables[obj_col]
    if math.isfinite(v.lower) or math.isfinite(v.upper):
        return None, 1.0

    # Test with two probe points to detect where obj_col appears and whether it's linear with constant coeff
    n = problem.num_vars
    x0 = [0.37] * n
    x1 = [0.37] * n
    x1[obj_col] = 1.37

    containing: list[tuple[int, float]] = []
    for eq in problem.equations:
        r0, g0 = eq.eval_residual(x0)
        r1, g1 = eq.eval_residual(x1)
        c0 = g0.get(obj_col, 0.0)
        c1 = g1.get(obj_col, 0.0)
        if abs(c0) > 1e-12 or abs(c1) > 1e-12 or abs(r1 - r0) > 1e-12:
            if eq.sense != EqSense.EQ or abs(c0 - c1) > 1e-9 or abs((r1 - r0) - c0) > 1e-9:
                return None, 1.0
            containing.append((eq.row, c0))

    if len(containing) == 1 and abs(containing[0][1]) > 1e-12:
        return containing[0]
    return None, 1.0


def _project(x: list[float], lo: list[float], up: list[float], free_mask: list[bool]) -> list[float]:
    out = list(x)
    for j in range(len(x)):
        if not free_mask[j]:
            continue
        if out[j] < lo[j]:
            out[j] = lo[j]
        elif out[j] > up[j]:
            out[j] = up[j]
    return out


def _projected_grad_norm(
    x: list[float],
    g: list[float],
    lo: list[float],
    up: list[float],
    free_mask: list[bool],
) -> float:
    """Infinity norm of projected gradient: ||x - P(x - g)||_inf."""
    m = 0.0
    for j in range(len(x)):
        if not free_mask[j]:
            continue
        xj_step = x[j] - g[j]
        if xj_step < lo[j]:
            xj_step = lo[j]
        elif xj_step > up[j]:
            xj_step = up[j]
        m = max(m, abs(x[j] - xj_step))
    return m


def _projected_lbfgs(
    func: Callable[[list[float]], tuple[float, list[float]]],
    x0: list[float],
    lo: list[float],
    up: list[float],
    free_mask: list[bool],
    tol: float = 1e-7,
    max_iter: int = 200,
    memory: int = 10,
) -> tuple[list[float], int, float]:
    """Projected L-BFGS with Armijo backtracking line search along projected arc."""
    n = len(x0)
    x = _project(x0, lo, up, free_mask)
    f, g = func(x)
    s_hist: list[list[float]] = []
    y_hist: list[list[float]] = []
    rho_hist: list[float] = []

    pnorm = _projected_grad_norm(x, g, lo, up, free_mask)
    if pnorm <= tol:
        return x, 0, pnorm

    iters = 0
    for it in range(max_iter):
        iters = it + 1
        # Identify free-set coordinates (not pinned against active box bound)
        active_free = [False] * n
        for j in range(n):
            if not free_mask[j]:
                continue
            if x[j] <= lo[j] + 1e-12 and g[j] > 0.0:
                continue
            if x[j] >= up[j] - 1e-12 and g[j] < 0.0:
                continue
            active_free[j] = True

        # L-BFGS two-loop recursion restricted to active_free coordinates
        q = [g[j] if active_free[j] else 0.0 for j in range(n)]
        k_len = len(s_hist)
        alphas = [0.0] * k_len
        for idx in range(k_len - 1, -1, -1):
            s_i = s_hist[idx]
            a_i = rho_hist[idx] * sum(s_i[j] * q[j] for j in range(n) if active_free[j])
            alphas[idx] = a_i
            y_i = y_hist[idx]
            for j in range(n):
                if active_free[j]:
                    q[j] -= a_i * y_i[j]

        if k_len > 0:
            s_last = s_hist[-1]
            y_last = y_hist[-1]
            yy = sum(y_last[j] * y_last[j] for j in range(n) if active_free[j])
            sy = sum(s_last[j] * y_last[j] for j in range(n) if active_free[j])
            gamma = (sy / yy) if (yy > 1e-18 and sy > 1e-18) else 1.0
        else:
            gnorm = math.sqrt(sum(q[j] * q[j] for j in range(n)))
            gamma = 1.0 / max(1.0, gnorm)

        r = [gamma * q[j] for j in range(n)]
        for idx in range(k_len):
            y_i = y_hist[idx]
            s_i = s_hist[idx]
            beta = rho_hist[idx] * sum(y_i[j] * r[j] for j in range(n) if active_free[j])
            diff = alphas[idx] - beta
            for j in range(n):
                if active_free[j]:
                    r[j] += s_i[j] * diff

        d = [-r[j] if active_free[j] else 0.0 for j in range(n)]
        # Ensure descent direction; fall back to negative projected gradient
        gd = sum(g[j] * d[j] for j in range(n))
        if gd >= -1e-16:
            d = [-g[j] if active_free[j] else 0.0 for j in range(n)]
            s_hist.clear()
            y_hist.clear()
            rho_hist.clear()

        # Projected Armijo backtracking line search
        step = 1.0
        accepted = False
        x_new = x
        f_new = f
        g_new = g
        for _ in range(30):
            cand = _project([x[j] + step * d[j] for j in range(n)], lo, up, free_mask)
            fc, gc = func(cand)
            if not math.isfinite(fc):
                step *= 0.3
                continue
            dir_deriv = sum(g[j] * (cand[j] - x[j]) for j in range(n))
            if fc <= f + 1e-4 * dir_deriv or abs(fc - f) <= 1e-14 * max(1.0, abs(f)):
                x_new, f_new, g_new = cand, fc, gc
                accepted = True
                break
            step *= 0.5

        if not accepted:
            break

        s_vec = [x_new[j] - x[j] for j in range(n)]
        y_vec = [g_new[j] - g[j] for j in range(n)]
        sy = sum(s_vec[j] * y_vec[j] for j in range(n))
        if sy > 1e-14:
            if len(s_hist) >= memory:
                s_hist.pop(0)
                y_hist.pop(0)
                rho_hist.pop(0)
            s_hist.append(s_vec)
            y_hist.append(y_vec)
            rho_hist.append(1.0 / sy)

        step_norm = max((abs(v) for v in s_vec), default=0.0)
        x, f, g = x_new, f_new, g_new
        pnorm = _projected_grad_norm(x, g, lo, up, free_mask)
        if pnorm <= tol or step_norm <= 1e-12:
            break

    return x, iters, pnorm
