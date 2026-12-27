"""Pure-Python Nonlinear Programming (NLP / QCP / DNLP) Solver.

Uses Powell-Hestenes-Rockafellar (PHR) Augmented Lagrangian with Projected L-BFGS
and exact reverse-mode Automatic Differentiation gradients.
Zero third-party dependencies.
"""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
import math
import time
from typing import Callable, Optional

from opengams.errors import EvaluationError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    constant_objective,
    verify_primal_feasibility,
    without_large_offsets,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar, extract_linear_var_from_nl, remap_columns
from opengams.solvers.base import SolverBackend


class AugmentedLagrangianNLPSolver(SolverBackend):
    name = "auglag"
    description = "Built-in pure-Python PHR Augmented Lagrangian + Projected L-BFGS NLP/QCP solver"
    supported_types = (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.RMINLP, ProblemType.RMIQCP)
    is_builtin = True

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if (problem.num_eqs > 1 and problem.is_linear and all(eq.nl_eval is None and eq.nl_node is None for eq in problem.equations)
                and constant_objective(problem) is None):
            from opengams.solvers.duality import is_small
            from opengams.solvers.simplex import SimplexLPSolver

            if is_small(problem):
                result = without_large_offsets(replace(problem, problem_type=ProblemType.LP), SimplexLPSolver().solve)
                result.solver_name = self.name
                result.message = f"Linear model passed to simplex. {result.message}"
                if result.model_status == ModelStatus.OPTIMAL:
                    result.model_status = ModelStatus.LOCALLY_OPTIMAL
                return result
        return _center_objective(problem, lambda p: without_large_offsets(p, self._solve))

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        t0 = time.perf_counter()
        n = problem.num_vars
        m = problem.num_eqs
        sense_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
        obj_col = problem.objective_col

        reslim = float(problem.options.get("reslim", 60.0))
        iterlim = int(problem.options.get("iterlim", 100000))
        deadline = t0 + reslim

        lo = [v.lower for v in problem.variables]
        up = [v.upper for v in problem.variables]

        # 1. Check variable bound consistency upfront
        for j, v in enumerate(problem.variables):
            if math.isfinite(lo[j]) and math.isfinite(up[j]) and lo[j] > up[j] + 1e-9:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.LOCALLY_INFEASIBLE,
                    solve_time=time.perf_counter() - t0,
                    message=f"Conflicting variable bounds on {v.full_name}: [{lo[j]}, {up[j]}]",
                )

        # 2. Structural symbolic objective-equation elimination:
        # Only eliminate obj_col if it is free, appears in exactly ONE equality equation,
        # and is symbolically proven linear with non-zero constant coefficient.
        obj_eq_idx, obj_eq_coef, obj_rest_node = _find_eliminable_obj_eq(problem)

        # Active variable indices (exclude eliminated obj_col and fixed variables)
        free_mask = [True] * n
        if obj_eq_idx is not None:
            free_mask[obj_col] = False

        # Build initial point inside box bounds
        x = [0.0] * n
        for j, v in enumerate(problem.variables):
            if math.isfinite(lo[j]) and math.isfinite(up[j]) and lo[j] >= up[j]:
                x[j] = lo[j] if lo[j] == up[j] else 0.5 * (lo[j] + up[j])
                free_mask[j] = False
                continue
            xj = v.initial
            if math.isfinite(lo[j]) and math.isfinite(up[j]):
                if xj < lo[j] or xj > up[j]:
                    xj = 0.5 * (lo[j] + up[j])
            elif math.isfinite(lo[j]):
                if xj < lo[j]:
                    xj = lo[j] + 1.0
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

        is_unconstrained = (not eq_constraints and not ineq_constraints)

        def eval_objective_raw(xv: list[float]) -> tuple[float, list[float]]:
            """Return (sense_sign * obj_val, gradient w.r.t. xv) without mutating xv."""
            grad = [0.0] * n
            if obj_eq_idx is not None:
                obj_eq = problem.equations[obj_eq_idx]
                if obj_eq.is_linear:
                    r_val = -obj_eq.rhs
                    r_grad: dict[int, float] = {}
                    for col, a in obj_eq.linear_coeffs.items():
                        if col != obj_col:
                            r_val += a * xv[col]
                            r_grad[col] = a
                else:
                    assert obj_rest_node is not None
                    r_val, r_grad = obj_rest_node.eval_and_grad(xv)
                scale = -sense_sign / obj_eq_coef
                f_val = scale * r_val
                for col, g in r_grad.items():
                    if col != obj_col and free_mask[col]:
                        grad[col] = scale * g
                return f_val, grad
            if free_mask[obj_col]:
                grad[obj_col] = sense_sign
            return sense_sign * xv[obj_col], grad

        def _try_eval_all(xv: list[float]) -> bool:
            try:
                f_val, f_grad = eval_objective_raw(xv)
                if not math.isfinite(f_val) or any(not math.isfinite(g) for g in f_grad):
                    return False
                for eq in eq_constraints:
                    c, cg = eq.eval_residual(xv)
                    if not math.isfinite(c) or any(not math.isfinite(g) for g in cg.values()):
                        return False
                for eq, _ in ineq_constraints:
                    r, rg = eq.eval_residual(xv)
                    if not math.isfinite(r) or any(not math.isfinite(g) for g in rg.values()):
                        return False
            except (EvaluationError, OverflowError, ValueError):
                return False
            return True

        # 3. Repair singular / domain-invalid starting points (e.g., log(0), sqrt(0), 1/0)
        if not _try_eval_all(x):
            repaired = _find_valid_start(x, lo, up, free_mask, _try_eval_all)
            if repaired is None:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.EVALUATION_ERROR,
                    model_status=ModelStatus.ERROR_UNKNOWN,
                    solve_time=time.perf_counter() - t0,
                    message="Unable to find a valid starting point without domain/evaluation errors",
                )
            x = repaired

        # 4. Dynamic objective & constraint scaling.
        # For unconstrained problems, keep obj_scale = 1.0 (L-BFGS scales its own steps natively;
        # freezing a huge initial_grad_norm like exp(50) ~ 5e21 would cause premature termination!).
        init_obj_val, init_obj_grad = eval_objective_raw(x)
        init_grad_norm = math.sqrt(sum(g * g for g in init_obj_grad))
        obj_scale = 1.0 if is_unconstrained else max(1.0, min(1e6, init_grad_norm))

        # Probe point for detecting tiny-coefficient nonlinear constraints (e.g., 1e-5*x*y >= 5e-5 at (0,0))
        x_probe_cand = _nudge_interior(x, lo, up, free_mask, step=1.0)
        x_probe = x_probe_cand if _try_eval_all(x_probe_cand) else None

        eq_scales: list[float] = [
            _estimate_constraint_scale(eq, x, x_probe) for eq in eq_constraints
        ]
        ineq_scales: list[float] = [
            _estimate_constraint_scale(eq, x, x_probe) for eq, _ in ineq_constraints
        ]

        # PHR Augmented Lagrangian parameters (in scaled objective & constraint space)
        lam_eq = [0.0] * len(eq_constraints)
        lam_in = [0.0] * len(ineq_constraints)
        rho = 10.0
        rho_max = 1e12
        max_outer = 10 if is_unconstrained else 60
        total_inner_iters = 0
        prev_viol = float("inf")

        def eval_aug_lag(xv: list[float], cur_rho: float) -> tuple[float, list[float]]:
            raw_val, raw_grad = eval_objective_raw(xv)
            inv_os = 1.0 / obj_scale
            val = raw_val * inv_os
            grad = [g * inv_os for g in raw_grad]

            # Equalities: lam * c_s + 0.5 * rho * c_s^2
            for idx, eq in enumerate(eq_constraints):
                c_raw, cg = eq.eval_residual(xv)
                inv_cs = 1.0 / eq_scales[idx]
                c = c_raw * inv_cs
                val += lam_eq[idx] * c + 0.5 * cur_rho * c * c
                mult = (lam_eq[idx] + cur_rho * c) * inv_cs
                for col, g in cg.items():
                    if free_mask[col]:
                        grad[col] += mult * g

            # Inequalities g_s(x) <= 0: (max(0, lam + rho * g_s)^2 - lam^2) / (2 * rho)
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r_raw, rg = eq.eval_residual(xv)
                inv_cs = 1.0 / ineq_scales[idx]
                g_val = sgn * r_raw * inv_cs
                w = lam_in[idx] + cur_rho * g_val
                if w > 0.0:
                    val += (w * w - lam_in[idx] * lam_in[idx]) / (2.0 * cur_rho)
                    mult = w * sgn * inv_cs
                    for col, dg in rg.items():
                        if free_mask[col]:
                            grad[col] += mult * dg
                else:
                    val -= (lam_in[idx] * lam_in[idx]) / (2.0 * cur_rho)

            return val, grad

        def compute_violations(xv: list[float]) -> tuple[float, float]:
            """Return (max_unscaled_or_rownorm_violation, max_scaled_violation).

            Includes row-norm division when row_norm < 1.0 to match verify_primal_feasibility,
            preventing premature outer-loop exit on rows like `0.6*x <= 2.5`.
            """
            mv_raw = 0.0
            mv_scaled = 0.0
            for idx, eq in enumerate(eq_constraints):
                c, cg = eq.eval_residual(xv)
                ac = abs(c)
                if eq.is_linear and eq.linear_coeffs:
                    rn = max((abs(v) for v in eq.linear_coeffs.values()), default=1.0)
                else:
                    rn = max((abs(v) for v in cg.values()), default=1.0)
                eff_v = max(ac, ac / rn) if (0.0 < rn < 1.0) else ac
                mv_raw = max(mv_raw, eff_v)
                mv_scaled = max(mv_scaled, ac / eq_scales[idx])
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r, rg = eq.eval_residual(xv)
                gv = max(0.0, sgn * r)
                if eq.is_linear and eq.linear_coeffs:
                    rn = max((abs(v) for v in eq.linear_coeffs.values()), default=1.0)
                else:
                    rn = max((abs(v) for v in rg.values()), default=1.0)
                eff_v = max(gv, gv / rn) if (0.0 < rn < 1.0) else gv
                mv_raw = max(mv_raw, eff_v)
                mv_scaled = max(mv_scaled, gv / ineq_scales[idx])
            return mv_raw, mv_scaled

        converged = False
        unbounded_detected = False
        hit_reslim = False
        hit_iterlim = False
        eval_failed = False
        infeas_escapes = 0
        saddle_escapes = 0
        last_lbfgs_status = "max_iter"
        last_pgrad_norm = float("inf")

        def _asymptotic_leading_term(
            root: NLNode, base_x: list[float], ray_dir: list[float]
        ) -> Optional[tuple[Fraction, Fraction, int, float, float]]:
            """Return proven asymptotic leading term `(deg_lo, deg_hi, sign, log_lo, log_hi)` of
            `root(base_x + t * ray_dir)` as `t -> +inf` using exact rational (`Fraction`)
            interval arithmetic on degrees and outward-rounded interval arithmetic on log|coef|.

            - Exact integers and small dyadics (`denominator <= 16`) have zero-width degree bands.
            - General floating-point exponents carry conservative rational ULP bands.
            - Coefficient log-magnitudes carry outward-rounded intervals `[log_lo, log_hi]` so
              amplified float errors (e.g. `(0.5 * ((1+20*x)/(1+10*x))) ** 1e16`) widen the
              interval instead of flipping the leading sign.
            - Any overlapping non-identical degree intervals, overlapping opposing-sign coefficient
              intervals, or moving transcendentals (`exp`, `log`, trig) conservatively return `None`.
            """
            F0 = Fraction(0)
            F1 = Fraction(1)
            F_HALF = Fraction(1, 2)
            F_ULP_SCALE = Fraction(1, 10**14)

            def _pad(lo_v: float, hi_v: float) -> Optional[tuple[float, float]]:
                if not (math.isfinite(lo_v) and math.isfinite(hi_v)) or lo_v > hi_v:
                    return None
                u = max(1e-14, 1e-13 * max(abs(lo_v), abs(hi_v)))
                out_lo = lo_v - u
                out_hi = hi_v + u
                if not (math.isfinite(out_lo) and math.isfinite(out_hi)):
                    return None
                return out_lo, out_hi

            order: list[NLNode] = []
            visited: set[int] = set()
            stack: list[tuple[NLNode, bool]] = [(root, False)]
            while stack:
                node, expanded = stack.pop()
                nid = id(node)
                if expanded:
                    order.append(node)
                    continue
                if nid in visited:
                    continue
                visited.add(nid)
                stack.append((node, True))
                for ch in reversed(node.children()):
                    if id(ch) not in visited:
                        stack.append((ch, False))

            def _const_term(val: float) -> Optional[tuple[Fraction, Fraction, int, float, float]]:
                if not math.isfinite(val):
                    return None
                if val == 0.0:
                    return (F0, F0, 0, float("-inf"), float("-inf"))
                av = abs(val)
                lv = math.log(av)
                padded = _pad(lv, lv)
                if padded is None:
                    return None
                return (F0, F0, 1 if val > 0.0 else -1, padded[0], padded[1])

            terms: dict[int, Optional[tuple[Fraction, Fraction, int, float, float]]] = {}
            for node in order:
                nid = id(node)
                if isinstance(node, NLConst):
                    terms[nid] = _const_term(float(node.value))
                    continue
                if isinstance(node, NLVar):
                    d_k = ray_dir[node.col]
                    if d_k != 0.0:
                        lv = math.log(abs(d_k))
                        padded = _pad(lv, lv)
                        terms[nid] = (
                            None
                            if padded is None
                            else (F1, F1, 1 if d_k > 0.0 else -1, padded[0], padded[1])
                        )
                    else:
                        terms[nid] = _const_term(float(base_x[node.col]))
                    continue

                if isinstance(node, NLUnaryOp):
                    ta = terms.get(id(node.arg))
                    if ta is None:
                        terms[nid] = None
                        continue
                    da_lo, da_hi, sa, la_lo, la_hi = ta
                    op = node.op
                    if op == "+":
                        terms[nid] = ta
                    elif op == "-":
                        terms[nid] = (da_lo, da_hi, -sa, la_lo, la_hi)
                    elif op == "sqr":
                        if sa == 0:
                            terms[nid] = (F0, F0, 0, float("-inf"), float("-inf"))
                        else:
                            padded = _pad(2.0 * la_lo, 2.0 * la_hi)
                            terms[nid] = None if padded is None else (2 * da_lo, 2 * da_hi, 1, padded[0], padded[1])
                    elif op == "abs":
                        terms[nid] = (da_lo, da_hi, 1 if sa != 0 else 0, la_lo, la_hi)
                    elif op == "sqrt":
                        if sa > 0:
                            padded = _pad(0.5 * la_lo, 0.5 * la_hi)
                            terms[nid] = (
                                None
                                if padded is None
                                else (F_HALF * da_lo, F_HALF * da_hi, 1, padded[0], padded[1])
                            )
                        elif sa == 0:
                            terms[nid] = (F0, F0, 0, float("-inf"), float("-inf"))
                        else:
                            terms[nid] = None
                    else:
                        terms[nid] = None
                    continue

                if isinstance(node, NLBinOp):
                    ta = terms.get(id(node.left))
                    tb = terms.get(id(node.right))
                    if ta is None or tb is None:
                        terms[nid] = None
                        continue
                    da_lo, da_hi, sa, la_lo, la_hi = ta
                    db_lo, db_hi, sb, lb_lo, lb_hi = tb
                    op = node.op
                    if op in ("+", "-"):
                        if op == "-":
                            sb = -sb
                        if sa == 0:
                            terms[nid] = (db_lo, db_hi, sb, lb_lo, lb_hi)
                        elif sb == 0:
                            terms[nid] = (da_lo, da_hi, sa, la_lo, la_hi)
                        elif da_lo > db_hi:
                            terms[nid] = (da_lo, da_hi, sa, la_lo, la_hi)
                        elif db_lo > da_hi:
                            terms[nid] = (db_lo, db_hi, sb, lb_lo, lb_hi)
                        elif da_lo == da_hi == db_lo == db_hi:
                            if sa == sb:
                                hi_lo, lo_lo = (la_lo, lb_lo) if la_lo >= lb_lo else (lb_lo, la_lo)
                                hi_hi, lo_hi = (la_hi, lb_hi) if la_hi >= lb_hi else (lb_hi, la_hi)
                                new_lo = hi_lo + math.log1p(math.exp(lo_lo - hi_lo))
                                new_hi = hi_hi + math.log1p(math.exp(lo_hi - hi_hi))
                                padded = _pad(new_lo, new_hi)
                                terms[nid] = None if padded is None else (da_lo, da_hi, sa, padded[0], padded[1])
                            else:
                                # Strict non-overlapping intervals required when opposing signs meet
                                if la_lo > lb_hi + 1e-11:
                                    new_lo = la_lo + math.log1p(-math.exp(lb_hi - la_lo))
                                    new_hi = la_hi + math.log1p(-math.exp(lb_lo - la_hi))
                                    padded = _pad(new_lo, new_hi)
                                    terms[nid] = None if padded is None else (da_lo, da_hi, sa, padded[0], padded[1])
                                elif lb_lo > la_hi + 1e-11:
                                    new_lo = lb_lo + math.log1p(-math.exp(la_hi - lb_lo))
                                    new_hi = lb_hi + math.log1p(-math.exp(la_lo - lb_hi))
                                    padded = _pad(new_lo, new_hi)
                                    terms[nid] = None if padded is None else (db_lo, db_hi, sb, padded[0], padded[1])
                                else:
                                    terms[nid] = None
                        else:
                            terms[nid] = None
                    elif op == "*":
                        if sa == 0 or sb == 0:
                            terms[nid] = (F0, F0, 0, float("-inf"), float("-inf"))
                        else:
                            padded = _pad(la_lo + lb_lo, la_hi + lb_hi)
                            terms[nid] = (
                                None
                                if padded is None
                                else (da_lo + db_lo, da_hi + db_hi, sa * sb, padded[0], padded[1])
                            )
                    elif op == "/":
                        if sb == 0:
                            terms[nid] = None
                        elif sa == 0:
                            terms[nid] = (F0, F0, 0, float("-inf"), float("-inf"))
                        else:
                            padded = _pad(la_lo - lb_hi, la_hi - lb_lo)
                            terms[nid] = (
                                None
                                if padded is None
                                else (da_lo - db_hi, da_hi - db_lo, sa * sb, padded[0], padded[1])
                            )
                    elif op == "**":
                        if isinstance(node.right, NLConst):
                            p = float(node.right.value)
                            if not math.isfinite(p):
                                terms[nid] = None
                            elif p == 0.0:
                                terms[nid] = (F0, F0, 1, 0.0, 0.0)
                            elif sa == 0:
                                terms[nid] = (F0, F0, 0, float("-inf"), float("-inf")) if p > 0.0 else None
                            else:
                                fp = Fraction(p)
                                eps = F0 if fp.denominator <= 16 else max(abs(fp) * F_ULP_SCALE, F_ULP_SCALE)
                                p_lo, p_hi = fp - eps, fp + eps
                                prods = (da_lo * p_lo, da_lo * p_hi, da_hi * p_lo, da_hi * p_hi)
                                new_lo, new_hi = min(prods), max(prods)
                                p_lo_f, p_hi_f = float(p_lo), float(p_hi)
                                l_prods = (
                                    la_lo * p_lo_f,
                                    la_lo * p_hi_f,
                                    la_hi * p_lo_f,
                                    la_hi * p_hi_f,
                                )
                                padded = _pad(min(l_prods), max(l_prods))
                                if padded is None:
                                    terms[nid] = None
                                elif sa > 0:
                                    terms[nid] = (new_lo, new_hi, 1, padded[0], padded[1])
                                elif fp.denominator == 1:
                                    ip = fp.numerator
                                    terms[nid] = (new_lo, new_hi, -1 if (ip % 2 != 0) else 1, padded[0], padded[1])
                                else:
                                    terms[nid] = None
                        else:
                            terms[nid] = None
                    else:
                        terms[nid] = None
                    continue

                terms[nid] = None

            return terms.get(id(root))

        def _verify_divergent_ray(
            base_x: list[float], ray_dir: list[float], base_obj: float
        ) -> bool:
            """Symbolically prove that `base_x + t * ray_dir` is feasible for ALL `t >= 0`
            and that `sense_sign * obj(base_x + t * ray_dir) -> -inf` as `t -> +inf`.

            Never guesses from finite numerical probes or intermediate overflows, so bounded
            functions such as `x - exp(x/1e18)`, `10*(1-(1+x)^(-0.0001))`, and
            `power(log(2+x),5)/(1+power(log(2+x)/1000,5))` can NEVER be falsely certified
            as UNBOUNDED.
            """
            if not any(d != 0.0 for d in ray_dir):
                return False
            for k in range(n):
                dk = ray_dir[k]
                if dk == 0.0:
                    continue
                if not free_mask[k]:
                    return False
                if dk > 0.0 and math.isfinite(up[k]):
                    return False
                if dk < 0.0 and math.isfinite(lo[k]):
                    return False
            try:
                bv1, bv2 = compute_violations(base_x)
            except (EvaluationError, OverflowError, ValueError):
                return False
            if bv1 > 1e-6 or bv2 > 1e-6:
                return False
            for eq in eq_constraints:
                if eq.is_linear:
                    slope = sum(float(c) * ray_dir[col] for col, c in eq.linear_coeffs.items())
                    if slope != 0.0:
                        return False
                else:
                    if eq.nl_node is None or any(ray_dir[col] != 0.0 for col in eq.nl_node.referenced_vars()):
                        return False
            for eq, sgn in ineq_constraints:
                if eq.is_linear:
                    slope = sum(float(c) * ray_dir[col] for col, c in eq.linear_coeffs.items())
                    if sgn * slope > 0.0:
                        return False
                else:
                    if eq.nl_node is None or any(ray_dir[col] != 0.0 for col in eq.nl_node.referenced_vars()):
                        return False
            if obj_eq_idx is None:
                return (sense_sign * ray_dir[obj_col]) < 0.0
            obj_eq = problem.equations[obj_eq_idx]
            scale = -sense_sign / obj_eq_coef
            if obj_eq.is_linear:
                terms_l = [
                    float(a) * ray_dir[col]
                    for col, a in obj_eq.linear_coeffs.items()
                    if col != obj_col and ray_dir[col] != 0.0
                ]
                if not terms_l:
                    return False
                slope = scale * sum(terms_l)
                max_term = max(abs(scale * v) for v in terms_l)
                return slope < -1e-12 * max_term
            if obj_rest_node is None:
                return False
            lead = _asymptotic_leading_term(obj_rest_node, base_x, ray_dir)
            if lead is None:
                return False
            deg_lo, _, sign, _, _ = lead
            final_sign = sign * (1 if scale > 0.0 else -1)
            return deg_lo > Fraction(0) and final_sign < 0

        for outer in range(max_outer):
            if time.perf_counter() >= deadline:
                hit_reslim = True
                break
            rem_iters = iterlim - total_inner_iters
            if rem_iters <= 0:
                hit_iterlim = True
                break

            # Dynamically relax obj_scale downward on constrained problems as gradient shrinks
            if not is_unconstrained and outer > 0:
                try:
                    _, cur_g = eval_objective_raw(x)
                    cur_gnorm = math.sqrt(sum(g * g for g in cur_g))
                    new_scale = max(1.0, min(1e6, cur_gnorm))
                    if new_scale < obj_scale * 0.5:
                        ratio = obj_scale / new_scale
                        lam_eq = [max(-1e12, min(1e12, lv * ratio)) for lv in lam_eq]
                        lam_in = [max(0.0, min(1e12, lv * ratio)) for lv in lam_in]
                        obj_scale = new_scale
                except (EvaluationError, OverflowError, ValueError):
                    pass

            if is_unconstrained:
                inner_tol = 1e-8
                inner_budget = min(2000, rem_iters)
            else:
                inner_tol = max(1e-10, 1e-4 / (3.0 ** min(outer, 20)))
                inner_budget = min(300, rem_iters)

            x, inner_iters, pgrad_norm, lbfgs_status = _projected_lbfgs(
                func=lambda xv: eval_aug_lag(xv, rho),
                x0=x,
                lo=lo,
                up=up,
                free_mask=free_mask,
                tol=inner_tol,
                max_iter=inner_budget,
                deadline=deadline,
            )
            total_inner_iters += inner_iters
            last_lbfgs_status = lbfgs_status
            last_pgrad_norm = pgrad_norm

            if lbfgs_status == "eval_error":
                eval_failed = True
                break
            if lbfgs_status == "reslim":
                hit_reslim = True
                break

            try:
                cur_obj_min, cur_obj_grad = eval_objective_raw(x)
                viol_raw, viol_scaled = compute_violations(x)
            except (EvaluationError, OverflowError, ValueError):
                eval_failed = True
                break

            # Escape saddle/local-maximum stationary point (e.g., max 1e8+x*y at (0,0) or max 1e-6*x^2 at 0)
            if (
                pgrad_norm <= max(inner_tol, 1e-6)
                and viol_raw < 1e-6
                and viol_scaled < 1e-6
                and saddle_escapes < 2
            ):
                if time.perf_counter() >= deadline:
                    hit_reslim = True
                    break
                escaped = _try_escape_saddle(
                    x, lo, up, free_mask, lambda xv: eval_aug_lag(xv, rho), deadline=deadline
                )
                if time.perf_counter() >= deadline:
                    hit_reslim = True
                    break
                if escaped is not None:
                    x = escaped
                    saddle_escapes += 1
                    continue

            # Detect unboundedness ONLY when feasible, an active coordinate is unbounded in its
            # descent direction, AND symbolic asymptotic analysis proves feasible divergence.
            if viol_raw < 1e-3 and viol_scaled < 1e-3:
                has_unbounded_blowup = False
                ray_dir = [0.0] * n
                for j in range(n):
                    if not free_mask[j]:
                        continue
                    if (x[j] > 1e9 and not math.isfinite(up[j]) and cur_obj_grad[j] < 0.0) or (
                        x[j] < -1e9 and not math.isfinite(lo[j]) and cur_obj_grad[j] > 0.0
                    ):
                        if (
                            lbfgs_status == "unbounded"
                            or cur_obj_min < -1e10
                            or (cur_obj_min < init_obj_val - 1e3 and x[j] * cur_obj_grad[j] < -1.0)
                        ):
                            ray_dir[j] = 1.0 if cur_obj_grad[j] < 0.0 else -1.0
                            has_unbounded_blowup = True
                if lbfgs_status == "unbounded" and not has_unbounded_blowup:
                    for j in range(n):
                        if not free_mask[j]:
                            continue
                        if cur_obj_grad[j] < 0.0 and not math.isfinite(up[j]):
                            ray_dir[j] = 1.0
                            has_unbounded_blowup = True
                        elif cur_obj_grad[j] > 0.0 and not math.isfinite(lo[j]):
                            ray_dir[j] = -1.0
                            has_unbounded_blowup = True

                if has_unbounded_blowup and _verify_divergent_ray(x, ray_dir, cur_obj_min):
                    unbounded_detected = True
                    break

            # Escape degenerate infeasible stationary point (e.g., x=y=0 on 1e-5*x*y >= 5e-5)
            if max(viol_raw, viol_scaled) > 1e-4 and inner_iters <= 1 and pgrad_norm < 1e-4 and infeas_escapes < 4:
                infeas_escapes += 1
                nudge_step = 10.0 ** (infeas_escapes - 1)
                cand = _nudge_interior(x, lo, up, free_mask, step=nudge_step)
                if _try_eval_all(cand):
                    x = cand
                    rho = min(rho_max, max(rho * 2.0, 10.0))
                    prev_viol = float("inf")
                    continue

            # Compute outer complementary slackness before breaking early so stale inequality
            # multipliers on slack constraints are driven to zero before stopping!
            outer_comp = 0.0
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r_c, _ = eq.eval_residual(x)
                slack_c = max(0.0, -(sgn * r_c))
                lam_u_c = abs((obj_scale / ineq_scales[idx]) * lam_in[idx])
                if lam_u_c * slack_c > outer_comp:
                    outer_comp = lam_u_c * slack_c

            cur_grad_norm = max((abs(gv) for gv in cur_obj_grad), default=0.0)
            if (
                viol_raw < 1e-6
                and viol_scaled < 1e-6
                and outer_comp <= 1e-5 * max(1.0, cur_grad_norm)
                and pgrad_norm < 1e-7
                and lbfgs_status == "converged"
            ):
                if is_unconstrained and obj_rest_node is not None and sum(free_mask) > 1 and pgrad_norm:
                    # Absolute convergence can leave a small objective far from stationary.
                    nearby = _nearby_slopes(problem.equations[obj_eq_idx], x, problem, 0.1)
                    if inner_iters and any(
                        abs(g * obj_eq_coef) > 1e-4 * abs(nearby.get(j, 0.0))
                        and (x[j] - lo[j] if g > 0 else up[j] - x[j]) > min(1e-5, 0.25 * (up[j] - lo[j]))
                        for j, g in enumerate(cur_obj_grad) if lo[j] < x[j] < up[j]
                    ):
                        continue
                converged = True
                break

            if total_inner_iters >= iterlim:
                hit_iterlim = True
                break

            if is_unconstrained:
                # Unconstrained already got up to 2000 iters; if stalled or max_iter, stop
                if lbfgs_status == "stalled":
                    break
                continue

            # Update Lagrange multipliers in scaled space
            for idx, eq in enumerate(eq_constraints):
                c_raw, _ = eq.eval_residual(x)
                c = c_raw / eq_scales[idx]
                lam_eq[idx] = max(-1e12, min(1e12, lam_eq[idx] + rho * c))
            for idx, (eq, sgn) in enumerate(ineq_constraints):
                r_raw, _ = eq.eval_residual(x)
                g_s = (sgn * r_raw) / ineq_scales[idx]
                lam_in[idx] = max(0.0, min(1e12, lam_in[idx] + rho * g_s))

            if (viol_raw > 1e-6 or viol_scaled > 1e-6) and viol_scaled > 0.25 * prev_viol:
                rho = min(rho_max, rho * 5.0)
            prev_viol = viol_scaled

        if eval_failed:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.EVALUATION_ERROR,
                model_status=ModelStatus.ERROR_UNKNOWN,
                iterations=total_inner_iters,
                solve_time=time.perf_counter() - t0,
                message="Nonlinear function evaluation error during solve",
            )

        # A bound written as a row can have a large price even at a tiny violation.
        if converged:
            for (eq, sign), multiplier in zip(ineq_constraints, lam_in):
                if eq.is_linear and len(eq.linear_coeffs) == 1:
                    j, a = next(iter(eq.linear_coeffs.items()))
                    gap = sign * (a * x[j] - eq.rhs)
                    if a and 0 < abs(gap) <= 1e-6 * abs(a) and lo[j] <= eq.rhs / a <= up[j]:
                        if gap < 0 and not multiplier:
                            continue
                        trial = list(x)
                        trial[j] = eq.rhs / a
                        if not _try_eval_all(trial) or max(compute_violations(trial)) > 1e-6:
                            continue
                        # Crossing a kink can invalidate the multipliers at the new point.
                        value, gradient = eval_objective_raw(trial)
                        if gap < 0 and value >= cur_obj_min:
                            continue
                        if all(abs(g-h) <= 1e-7 * max(1.0, abs(h)) for g, h in zip(gradient, cur_obj_grad)):
                            x, cur_obj_min, cur_obj_grad = trial, value, gradient

        # A small derivative need not mean a small error in the last free direction.
        free = [j for j, moving in enumerate(free_mask) if moving]
        if converged and len(free) > 1 and not eq_constraints and ineq_constraints:
            interior = [j for j in free if lo[j] < x[j] < up[j]]
            # At a corner a zero slope can hide descent into the feasible interval.
            free = interior or [j for j in free if not cur_obj_grad[j]]
        line = {free[0]: 1.0} if len(free) == 1 and not eq_constraints else {}
        if len(free) == 2 and eq_constraints and all(row.is_linear for row in eq_constraints):
            i, j = free
            coeff = eq_constraints[0].linear_coeffs
            if coeff.get(i) and coeff.get(j):
                line = {i: 1.0, j: -coeff[i] / coeff[j]}
                if any(sum(eq.linear_coeffs.get(k, 0.0) * d for k, d in line.items()) for eq in eq_constraints):
                    line = {}
        if converged and obj_rest_node is not None and line and all(eq.is_linear for eq, _ in ineq_constraints):
            def along(grad: dict[int, float]) -> float:
                return sum(grad.get(k, 0.0) * d for k, d in line.items())

            try:
                # Move onto the equality for a measurable gain only. Smaller shifts can spoil stationarity.
                if len(eq_constraints) == 1 and not ineq_constraints:
                    row = eq_constraints[0]
                    pivot = max(line, key=lambda k: abs(row.linear_coeffs[k]))
                    trial = list(x)
                    trial[pivot] -= row.eval_residual(x)[0] / row.linear_coeffs[pivot]
                    if (lo[pivot] <= trial[pivot] <= up[pivot] and trial[pivot] != x[pivot]
                            and abs(row.eval_residual(trial)[0]) < abs(row.eval_residual(x)[0]) and _try_eval_all(trial)
                            and cur_obj_min - eval_objective_raw(trial)[0] > 1e-9 * max(1.0, abs(cur_obj_min))):
                        x = trial
                value, grad = obj_rest_node.eval_and_grad(x, flat=0.0)
                g = -sense_sign * along(grad) / obj_eq_coef
                j = free[0]
                if g or (len(line) == 1 and x[j] in (lo[j], up[j]) and total_inner_iters < iterlim):
                    direction = -math.copysign(1.0, g) if g else (1.0 if x[j] == lo[j] else -1.0)
                    start = list(x)
                    end = min(((up[k] if direction * d > 0 else lo[k]) - x[k]) / (direction * d)
                              for k, d in line.items())
                    for eq, sign in ineq_constraints:
                        slope = direction * along(eq.linear_coeffs)
                        if slope * sign > 0.0:
                            end = min(end, -eq.eval_residual(x)[0] / slope)
                    # Walk downhill from here. A distant endpoint can have a better
                    # value and zero derivative even when it is a local maximum.
                    a = 0.0
                    scale = min(max(1.0, abs(x[k])) / abs(d) for k, d in line.items())
                    resolution = math.sqrt(math.ulp(1.0)) * scale
                    step = resolution
                    # Keep the initial walk, but resolve a small coordinate in its own units.
                    if x[j]:
                        resolution = min(resolution, math.sqrt(math.ulp(1.0)) * abs(x[j]))
                    trial = list(x)
                    b = None
                    # A stationary point already bracketed to working precision
                    # needs no search, even if its computed slope is nonzero.
                    if g and end > resolution:
                        for k, d in line.items():
                            trial[k] = start[k] + direction * resolution * d
                        _, nearby = obj_rest_node.eval_and_grad(trial, flat=0.0)
                        if direction * (-sense_sign * along(nearby) / obj_eq_coef) >= 0:
                            end = 0.0
                    while a < end:
                        if total_inner_iters >= iterlim or time.perf_counter() >= deadline:
                            hit_iterlim = total_inner_iters >= iterlim
                            break
                        if b is None:
                            t = min(a + step, end)
                            step *= 2
                        else:
                            t = 0.5 * (a + b)
                        if t == a or t == b:
                            break
                        total_inner_iters += 1
                        for k, d in line.items():
                            trial[k] = min(up[k], max(lo[k], start[k] + direction * t * d))
                        f, dg = obj_rest_node.eval_and_grad(trial, flat=0.0)
                        slope = -sense_sign * along(dg) / obj_eq_coef
                        change = -sense_sign * (f - value) / obj_eq_coef
                        if change > 0 or direction * slope > 0:
                            b = t
                        else:
                            a = t
                            if change < 0 and (abs(slope) < abs(g) or a == end):
                                x, value, g = list(trial), f, slope
                            if not slope or (not math.isfinite(end) and step > scale):
                                break
                        if b is not None and abs(a - b) <= resolution:
                            break
            except (EvaluationError, ArithmeticError, ValueError):
                pass

        # Recover eliminated objective variable value using symbolic rest (never dummy probing)
        if obj_eq_idx is not None:
            try:
                obj_eq = problem.equations[obj_eq_idx]
                if obj_eq.is_linear:
                    r_val = -obj_eq.rhs + sum(
                        a * x[c] for c, a in obj_eq.linear_coeffs.items() if c != obj_col
                    )
                else:
                    assert obj_rest_node is not None
                    r_val, _ = obj_rest_node.eval_and_grad(x)
                x[obj_col] = -r_val / obj_eq_coef
            except (EvaluationError, OverflowError, ValueError) as exc:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.EVALUATION_ERROR,
                    model_status=ModelStatus.ERROR_UNKNOWN,
                    iterations=total_inner_iters,
                    solve_time=time.perf_counter() - t0,
                    message=f"Evaluation error recovering objective variable: {exc}",
                )

        if unbounded_detected:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.UNBOUNDED,
                objective_value=x[obj_col] if math.isfinite(x[obj_col]) else None,
                primal=x,
                iterations=total_inner_iters,
                solve_time=time.perf_counter() - t0,
                message="NLP objective appears unbounded",
            )

        obj_val = x[obj_col]
        if not math.isfinite(obj_val) or any(not math.isfinite(v) for v in x):
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.EVALUATION_ERROR,
                model_status=ModelStatus.ERROR_UNKNOWN,
                iterations=total_inner_iters,
                solve_time=time.perf_counter() - t0,
                message="Non-finite primal or objective value produced",
            )

        # Evaluate all original equations once (for levels, duals, reduced costs, and KKT check)
        eq_levels = [0.0] * m
        eq_grads: list[dict[int, float]] = [{} for _ in range(m)]
        try:
            for eq in problem.equations:
                r_val, g_dict = eq.eval_residual(x)
                eq_levels[eq.row] = r_val + eq.rhs
                eq_grads[eq.row] = g_dict
        except (EvaluationError, OverflowError, ValueError) as exc:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.EVALUATION_ERROR,
                model_status=ModelStatus.ERROR_UNKNOWN,
                iterations=total_inner_iters,
                solve_time=time.perf_counter() - t0,
                message=f"Evaluation error during final solution check: {exc}",
            )

        # Compute duals (GAMS convention: eq.m = d(obj*)/d(rhs))
        duals = [0.0] * m
        if obj_eq_idx is not None:
            duals[obj_eq_idx] = 1.0 / obj_eq_coef
        for idx, eq in enumerate(eq_constraints):
            lam_unscaled = (obj_scale / eq_scales[idx]) * lam_eq[idx]
            duals[eq.row] = -sense_sign * lam_unscaled
        for idx, (eq, sgn) in enumerate(ineq_constraints):
            lam_unscaled = (obj_scale / ineq_scales[idx]) * lam_in[idx]
            duals[eq.row] = -sense_sign * sgn * lam_unscaled

        # With income in currency units every gradient is tiny and passes the test above at any point. So stationarity
        # must also hold per relative change of a variable, against the largest term that has to cancel. The gradient a
        # step away gives the size where it vanishes, as in least squares.
        size = [max(1.0, abs(v)) for v in x]
        largest = [1.0 if j == obj_col else 0.0 for j in range(n)]
        balance = list(largest)
        original_duals = duals.copy()
        for eq in problem.equations:
            slopes = eq.all_slopes(x)
            eq_grads[eq.row] = slopes
            for j, g in slopes.items():
                balance[j] -= duals[eq.row] * g
            if obj_eq_idx is None or eq.row == obj_eq_idx:
                for grad in (slopes, _nearby_slopes(eq, x, problem, 0.1)):
                    for j, g in grad.items():
                        largest[j] = max(largest[j], abs(duals[eq.row] * g) * size[j])
        # Compare slopes in each column's own units. For variables absent from the
        # objective, use the multiplier that would balance the other terms of their row.
        rows = {eq.row: [j for j in eq_grads[eq.row] if lo[j] < up[j]] for eq in problem.equations}
        active = []
        for eq in problem.equations:
            if eq.row == obj_eq_idx or eq.sense == EqSense.FREE:
                continue
            grad = eq_grads[eq.row]
            cols = [j for j in rows[eq.row] if grad[j]]
            if eq.sense != EqSense.EQ and not duals[eq.row]:
                norm = max((abs(grad[j]) for j in cols), default=0.0)
                if abs(eq.eval_residual(x)[0]) > 1e-6 * min(1.0, norm):
                    continue
            active.append((eq, cols, 1.0 if eq.sense == EqSense.LE else -1.0))
        spreading = True
        while spreading:
            spreading = False
            for eq, cols, _ in active:
                if any(not largest[j] for j in cols):
                    grad = eq_grads[eq.row]
                    weight = max(largest[j] / size[j] / abs(grad[j]) for j in cols)
                    for j in cols:
                        if not largest[j] and weight:
                            largest[j] = weight * abs(grad[j]) * size[j]
                            spreading |= bool(largest[j])

        # Final KKT stationarity residual on UNSCALED original Lagrangian gradient projected onto [lo, up].
        # Scale tolerance by objective gradient norm (NEVER by abs(obj_val), which masks large-offset non-optima!).
        final_obj_grad = [0.0] * n
        try:
            _, final_obj_grad = eval_objective_raw(x)
            obj_grad_norm = max((abs(g) for g in final_obj_grad), default=0.0)
        except (EvaluationError, OverflowError, ValueError):
            obj_grad_norm = 0.0

        # Fit to the tighter of the absolute and relative stationarity tests.
        weights = [max(size[j] / scale, 10.0 / max(1.0, obj_grad_norm)) if scale else 0.0
                   for j, scale in enumerate(largest)]
        # Each correction has to leave the multiplier with the right sign, including
        # on a binding row whose multiplier the last outer iteration left at zero.
        fit = [
            ({j: sign * eq_grads[eq.row][j] * weights[j] for j in cols if weights[j]},
             math.inf if eq.sense == EqSense.EQ else abs(duals[eq.row]))
            for eq, cols, sign in active
        ]
        for j in range(n):
            balance[j] = sense_sign * balance[j] * weights[j] if lo[j] < up[j] else 0.0
            if lo[j] == up[j]:
                continue
            if x[j] <= lo[j] + min(1e-5, 0.25 * (up[j] - lo[j])):
                if active:
                    fit.append(({j: -1.0}, 0.0))
            elif x[j] >= up[j] - min(1e-5, 0.25 * (up[j] - lo[j])):
                if active:
                    fit.append(({j: 1.0}, 0.0))
        _, corrections = _least_residual(balance, fit)
        for (eq, _, sign), correction in zip(active, corrections):
            delta = sign * sense_sign * correction
            duals[eq.row] += delta
            if duals[eq.row] and not eq.is_linear:
                # Only the fitted multiplier can set the scale of a curved constraint.
                for j, g in _nearby_slopes(eq, x, problem, 0.1).items():
                    term = abs(duals[eq.row] * g) * size[j]
                    largest[j] = max(largest[j], term)

        # Judge the fitted multipliers in both original and relative units.
        def costs(multipliers: list[float]) -> list[float]:
            terms = [[float(j == obj_col)] for j in range(n)]
            for lam, grad in zip(multipliers, eq_grads):
                for j, slope in grad.items():
                    terms[j].append(-lam * slope)
            return [math.fsum(column) for column in terms]

        raw_reduced_costs = costs(duals)
        if corrections:
            # A large bound marginal can spill roundoff into an otherwise
            # balanced column. Compare the projected costs in original units.
            previous = costs(original_duals)
            for j, (old, new) in enumerate(zip(previous, raw_reduced_costs)):
                if x[j] == (lo[j] if sense_sign * new > 0 else up[j]):
                    continue
                if x[j] == (lo[j] if sense_sign * old > 0 else up[j]):
                    old = 0.0
                if abs(new) > max(abs(old), 1e-4 * max(1.0, abs(final_obj_grad[j]))):
                    duals, raw_reduced_costs = original_duals, previous
                    break
        relative = 0.0
        # Mandatory independent primal feasibility gate (tight 1e-6 with normalized residual checks)
        is_feas, max_feas_viol, feas_msg = verify_primal_feasibility(
            problem, x, feas_tol=1e-6, check_integrality=False
        )

        kkt_inf = 0.0
        sublinear_unbounded = False
        has_feasible_large_descent = False
        cur_min_obj = sense_sign * obj_val
        base_vraw, base_vscl = compute_violations(x)

        def relaxation_cost(point: list[float]) -> float:
            # Charge the trial for relaxing a binding row, even inside feasibility tolerance.
            return sum(max(0.0, sense_sign * duals[eq.row] * (eq.eval_residual(x)[0] - eq.eval_residual(point)[0]))
                       for eq, _, _ in active if duals[eq.row])

        ray_checks_done = 0
        large_checks_done = 0

        for j in range(n):
            if math.isfinite(lo[j]) and math.isfinite(up[j]) and lo[j] >= up[j]:
                continue
            grad_l = sense_sign * raw_reduced_costs[j]
            bnd_tol = (
                min(1e-5, 0.25 * (up[j] - lo[j]))
                if (math.isfinite(lo[j]) and math.isfinite(up[j]))
                else 1e-5
            )
            at_lo = math.isfinite(lo[j]) and x[j] <= lo[j] + bnd_tol
            at_up = math.isfinite(up[j]) and x[j] >= up[j] - bnd_tol
            if at_lo and not at_up:
                viol_j = max(0.0, -grad_l)
            elif at_up and not at_lo:
                viol_j = max(0.0, grad_l)
            elif not at_lo and not at_up:
                viol_j = abs(grad_l)
            else:
                viol_j = 0.0
            if largest[j]:
                relative = max(relative, viol_j * size[j] / largest[j])
            if viol_j > kkt_inf:
                kkt_inf = viol_j

            # Check for flat-tail premature stops (e.g., max 0.01*log(x), max log(x) s.t. x<=1e12,
            # max sqrt(x)-1e-6*x) where |grad_l| < 1e-5 ONLY because |x[j]| is large, yet a feasible
            # multiplicative step along -grad_l strictly improves the objective.
            if (
                is_feas
                and not hit_reslim
                and not hit_iterlim
                and grad_l != 0.0
                and not any(eq.is_linear and eq.linear_coeffs.get(j) for eq in eq_constraints)
                and time.perf_counter() < deadline
            ):
                d_sign = -1.0 if grad_l > 0.0 else 1.0
                dist_to_bnd = (
                    (up[j] - x[j]) if d_sign > 0.0 else (x[j] - lo[j])
                )
                if dist_to_bnd > 1e-3 and large_checks_done < 32:
                    # Only probe multiplicative steps when |grad_l| is small or |x[j]| is large.
                    # Require monotone descent at BOTH a small local step (0.01 * max_step) and a
                    # larger step (0.5 * max_step), with an offset-invariant threshold (1e-6 vs float
                    # cancellation floor), so flat tails (1e6 + log(x), sqrt(x) - 1e-6*x) are caught
                    # without demoting genuine nonconvex local minima by jumping over an uphill barrier.
                    if abs(x[j]) > 10.0 or abs(grad_l) < 1e-3:
                        large_checks_done += 1
                        max_step = min(max(1.0, abs(x[j])), dist_to_bnd)
                        obj_ulp = math.ulp(max(1.0, abs(cur_min_obj)))
                        imp_tol = max(1e-6, 64.0 * obj_ulp)
                        local_tol = max(1e-9, 16.0 * obj_ulp)
                        try:
                            # Adaptively backtrack the probe step when an equation constraint blocks a
                            # full 50% step (e.g., x.l=1e10 with c.. x =l= 1.0004e10).
                            g_cur_j = final_obj_grad[j]
                            feas_vraw_lim = max(1e-9, base_vraw + 1e-9)
                            feas_vscl_lim = max(1e-9, base_vscl + 1e-9)
                            min_step = max(
                                1e-12 * max(1.0, abs(x[j])),
                                1e-6 / max(abs(g_cur_j), 1e-18) if math.isfinite(g_cur_j) and g_cur_j != 0.0 else 0.0,
                            )
                            big_delta = 0.5 * max_step
                            last_infeas: Optional[float] = None
                            for _ in range(48):
                                if big_delta < min_step or time.perf_counter() >= deadline:
                                    break
                                xp_big = list(x)
                                xp_big[j] = x[j] + big_delta * d_sign
                                bv1, bv2 = compute_violations(xp_big)
                                if bv1 > feas_vraw_lim or bv2 > feas_vscl_lim:
                                    last_infeas = big_delta
                                    big_delta *= 0.5
                                    continue
                                if last_infeas is not None:
                                    # Refine the feasible step toward the constraint boundary via bisection
                                    lo_d, hi_d = big_delta, last_infeas
                                    for _ in range(12):
                                        if time.perf_counter() >= deadline:
                                            break
                                        mid_d = 0.5 * (lo_d + hi_d)
                                        xp_mid = list(x)
                                        xp_mid[j] = x[j] + mid_d * d_sign
                                        mv1, mv2 = compute_violations(xp_mid)
                                        if mv1 <= feas_vraw_lim and mv2 <= feas_vscl_lim:
                                            lo_d = mid_d
                                        else:
                                            hi_d = mid_d
                                    big_delta = lo_d
                                    xp_big = list(x)
                                    xp_big[j] = x[j] + big_delta * d_sign
                                xp_small = list(x)
                                xp_small[j] = x[j] + 0.1 * big_delta * d_sign
                                sv1, sv2 = compute_violations(xp_small)
                                if sv1 > feas_vraw_lim or sv2 > feas_vscl_lim:
                                    last_infeas = big_delta
                                    big_delta *= 0.5
                                    continue
                                po_small, g_small_vec = eval_objective_raw(xp_small)
                                val_small_ok = math.isfinite(po_small) and po_small < cur_min_obj - local_tol
                                # Offset-invariant gradient check for huge-offset flat tails (e.g. 1e14 + log(x),
                                # 1e16*(power(x, 1e-16) - 1)) where float64 ULP masks small log/power gains.
                                # Safe for constrained and unconstrained models because sv1/sv2 and bv1/bv2
                                # verify primal feasibility along the step and raw objective gradient signs match.
                                grad_small_ok = (
                                    math.isfinite(g_cur_j)
                                    and (g_cur_j * d_sign) < 0.0
                                    and math.isfinite(g_small_vec[j])
                                    and (g_small_vec[j] * d_sign) < 0.0
                                )
                                if val_small_ok or grad_small_ok:
                                    po_big, g_big_vec = eval_objective_raw(xp_big)
                                    val_big_ok = (
                                        val_small_ok
                                        and math.isfinite(po_big)
                                        and po_big < min(cur_min_obj - imp_tol, po_small)
                                    )
                                    grad_big_ok = (
                                        grad_small_ok
                                        and math.isfinite(g_big_vec[j])
                                        and (g_big_vec[j] * d_sign) < 0.0
                                        and abs(0.5 * (g_cur_j + g_big_vec[j]) * big_delta) > 1e-5
                                    )
                                    if (val_big_ok or grad_big_ok) and max(
                                        cur_min_obj - po_big if val_big_ok else 0.0,
                                        abs(0.5 * (g_cur_j + g_big_vec[j]) * big_delta) if grad_big_ok else 0.0,
                                    ) > imp_tol + relaxation_cost(xp_big):
                                        has_feasible_large_descent = True
                                break
                        except (EvaluationError, OverflowError, ValueError):
                            pass

                # Symbolic unboundedness check along unbounded descent coordinate
                if (
                    not sublinear_unbounded
                    and not math.isfinite(dist_to_bnd)
                    and ray_checks_done < 16
                    and (has_feasible_large_descent or abs(x[j]) > 1e4)
                ):
                    ray_checks_done += 1
                    coord_ray = [0.0] * n
                    coord_ray[j] = d_sign
                    if _verify_divergent_ray(x, coord_ray, cur_min_obj):
                        sublinear_unbounded = True

        comp_viol = max((abs(duals[eq.row] * eq.eval_residual(x)[0]) for eq, _ in ineq_constraints), default=0.0)
        kkt_tol = 1e-5 * max(1.0, obj_grad_norm)
        comp_tol = 1e-4 * max(1.0, obj_grad_norm)
        kkt_ok = (
            (kkt_inf <= kkt_tol) and (comp_viol <= comp_tol) and (not has_feasible_large_descent)
            and relative <= 1e-4
            and all(abs(duals[eq.row] * eq.eval_residual(x)[0]) <= min(comp_tol, 1e-4 * max((largest[j] for j in rows[eq.row]), default=0.0))
                    for eq, _ in ineq_constraints)
        )
        inner_converged = (
            converged
            or last_lbfgs_status == "converged"
            or (last_lbfgs_status == "stalled" and last_pgrad_norm <= 1e-5 and kkt_ok)
        )

        elapsed = time.perf_counter() - t0
        if sublinear_unbounded:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.UNBOUNDED
            msg = "Model appears unbounded along a verified feasible ray"
        elif hit_reslim or time.perf_counter() >= deadline:
            sstat = SolveStatus.RESOURCE_INTERRUPT
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if is_feas else ModelStatus.INTERMEDIATE_INFEASIBLE
            msg = f"Time limit reached ({'feasible' if is_feas else 'infeasible'}, kkt={kkt_inf:.2e})"
        elif hit_iterlim:
            sstat = SolveStatus.ITERATION_INTERRUPT
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if is_feas else ModelStatus.INTERMEDIATE_INFEASIBLE
            msg = f"Iteration limit reached ({'feasible' if is_feas else 'infeasible'}, kkt={kkt_inf:.2e})"
        elif is_feas and kkt_ok and inner_converged:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.LOCALLY_OPTIMAL
            msg = f"Locally optimal NLP solution found (max violation={max_feas_viol:.2e}, kkt={kkt_inf:.2e}, comp={comp_viol:.2e})"
        elif is_feas:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
            msg = f"Feasible NLP point found but KKT optimality not reached (kkt={kkt_inf:.2e}, comp={comp_viol:.2e}, inner={last_lbfgs_status})"
        else:
            sstat = SolveStatus.NORMAL_COMPLETION
            mstat = ModelStatus.LOCALLY_INFEASIBLE
            msg = f"NLP did not reach feasibility ({feas_msg or f'max violation={max_feas_viol:.2e}'})"

        if corrections and mstat != ModelStatus.LOCALLY_OPTIMAL:
            duals = original_duals
            raw_reduced_costs = costs(duals)
        return SolveResult(
            solver_name=self.name,
            solve_status=sstat,
            model_status=mstat,
            objective_value=obj_val,
            primal=x,
            reduced_costs=raw_reduced_costs,
            equation_levels=eq_levels,
            duals=duals,
            iterations=total_inner_iters,
            solve_time=elapsed,
            message=msg,
        )


def _in_units(problem: OptimizationProblem, x: list[float], sizes: dict[int, float]) -> OptimizationProblem:
    """The same model with x[col] = sizes[col] * u[col], starting at x. Rows, and so their marginals, are unchanged."""
    written = {col: NLBinOp("*", NLConst(size), NLVar(col)) for col, size in sizes.items()}
    rows: list[EquationIR] = []
    for eq in problem.equations:
        if eq.nl_node is not None:
            used = eq.nl_node.referenced_vars()
            if used & sizes.keys():
                node = remap_columns(eq.nl_node, {col: col for col in used}, written)
                eq = replace(eq, nl_node=node, nl_eval=node.eval_and_grad, exact=None)
        elif eq.linear_coeffs.keys() & sizes.keys():
            eq = replace(eq, linear_coeffs={col: c * sizes.get(col, 1.0) for col, c in eq.linear_coeffs.items()}, exact=None)
        rows.append(eq)
    variables = [
        replace(v, lower=v.lower / sizes.get(v.col, 1.0), upper=v.upper / sizes.get(v.col, 1.0),
                initial=x[v.col] / sizes.get(v.col, 1.0))
        for v in problem.variables
    ]
    return replace(problem, variables=variables, equations=rows)


def _center_objective(problem: OptimizationProblem, solve: Callable[[OptimizationProblem], SolveResult]) -> SolveResult:
    """Remove a large additive constant before comparing objectives. Subtracting it after evaluation loses the gain."""
    if not any(eq.nl_node is not None and math.ulp(eq.level_shift - eq.rhs) > 1e-6 for eq in problem.equations):
        return solve(problem)
    row, coef, rest = _find_eliminable_obj_eq(problem)
    if row is None or rest is None:
        return solve(problem)
    eq = problem.equations[row]
    shift = eq.level_shift - eq.rhs
    if math.ulp(shift) <= 1e-6:
        return solve(problem)
    node = _without_constant(eq.nl_node)
    equations = list(problem.equations)
    equations[row] = replace(eq, nl_node=node, nl_eval=node.eval_and_grad, exact=None, level_shift=0.0, rhs=0.0)
    result = solve(replace(problem, equations=equations))
    if result.primal:
        col = problem.objective_col
        result.primal[col] -= shift / coef
        result.objective_value = result.primal[col]
        if result.equation_levels:
            result.equation_levels[row] = eq.eval_residual(result.primal)[0] + eq.rhs
    return result


def _without_constant(root: NLNode) -> NLNode:
    """Drop additive constants, keeping those inside functions and products intact."""
    centered: dict[int, NLNode] = {}
    for node in root._post_order():
        if isinstance(node, NLConst):
            node0: NLNode = NLConst(0.0)
        elif type(node) is NLBinOp and node.op in ("+", "-"):
            node0 = NLBinOp(node.op, centered[id(node.left)], centered[id(node.right)])
        elif type(node) is NLUnaryOp and node.op == "-":
            node0 = NLUnaryOp("-", centered[id(node.arg)])
        else:
            node0 = node
        centered[id(node)] = node0
    return centered[id(root)]


def _nearby_slopes(eq: EquationIR, x: list[float], problem: OptimizationProblem, step: float, uneven: bool = True) -> dict[int, float]:
    """Look within the domain, shrinking the step when both signs leave it."""
    while step > math.ulp(1.0):
        for direction in (step, -step):
            point = [min(max(value + direction * (1.0 + 0.618 * v.col % 1.0 if uneven else 1.0) * max(1.0, abs(value)), v.lower), v.upper)
                     for value, v in zip(x, problem.variables)]
            try:
                if point != x:
                    return eq.all_slopes(point)
            except (EvaluationError, OverflowError, ValueError):
                pass
        step *= 0.1
    return {}


def _least_residual(residual: list[float], rows: list[tuple[dict[int, float], float]]) -> tuple[list[float], list[float]]:
    """The residual less the best combination of the rows, by conjugate gradients.

    Each row has a limit for its factor. If the best combination exceeds one, the residual is returned as it is.
    """
    tops = [max(map(abs, row.values()), default=0.0) or 1.0 for row, _ in rows]
    scaled = [{j: a / top for j, a in row.items()} for (row, _), top in zip(rows, tops)]
    r, factors = list(residual), [0.0] * len(rows)
    slopes = [sum(a * r[j] for j, a in row.items()) for row in scaled]
    direction, square = slopes, sum(s * s for s in slopes)
    for _ in range(2 * len(rows)):
        if square <= 1e-20:
            break
        change = [0.0] * len(r)
        for d, row in zip(direction, scaled):
            for j, a in row.items():
                change[j] += d * a
        norm = sum(c * c for c in change)
        if not norm or not math.isfinite(norm):
            break
        step = square / norm
        r = [value - step * c for value, c in zip(r, change)]
        factors = [f + step * d for f, d in zip(factors, direction)]
        slopes = [sum(a * r[j] for j, a in row.items()) for row in scaled]
        last, square = square, sum(s * s for s in slopes)
        direction = [s + square / last * d for s, d in zip(slopes, direction)]
    if all(math.isfinite(f) and f <= limit * top for f, (_, limit), top in zip(factors, rows, tops)):
        return r, [f / top for f, top in zip(factors, tops)]
    return residual, []


def _estimate_constraint_scale(
    eq: EquationIR,
    x: list[float],
    x_probe: Optional[list[float]],
) -> float:
    """Estimate characteristic constraint scale so both tiny (1e-5*x*y>=5e-5) and huge rows scale to O(1)."""
    r0, g0 = eq.eval_residual(x)
    if eq.is_linear and eq.linear_coeffs:
        gnorm = max((abs(c) for c in eq.linear_coeffs.values()), default=0.0)
    else:
        gnorm = max((abs(v) for v in g0.values()), default=0.0)
        if gnorm < 1e-12 and x_probe is not None:
            try:
                _, gp = eq.eval_residual(x_probe)
                gnorm = max((abs(v) for v in gp.values()), default=0.0)
            except (EvaluationError, OverflowError, ValueError):
                pass
    ref = max(gnorm, abs(eq.rhs))
    if 0.0 < ref < 1.0:
        return max(1e-12, ref)
    return max(1.0, min(1e4, math.sqrt(abs(r0))), min(1e6, gnorm))


def _find_eliminable_obj_eq(
    problem: OptimizationProblem,
) -> tuple[Optional[int], float, Optional[NLNode]]:
    """Symbolically prove whether problem.objective_col can be eliminated via a single equality equation."""
    obj_col = problem.objective_col
    v = problem.variables[obj_col]
    if math.isfinite(v.lower) or math.isfinite(v.upper):
        return None, 1.0, None

    containing: list[EquationIR] = []
    for eq in problem.equations:
        if eq.is_linear:
            if eq.linear_coeffs.get(obj_col, 0.0) != 0.0:
                containing.append(eq)
        else:
            if eq.nl_node is None:
                # Cannot symbolically verify variable dependence without AST -> do NOT eliminate
                return None, 1.0, None
            if obj_col in eq.nl_node.referenced_vars():
                containing.append(eq)

    if len(containing) != 1:
        return None, 1.0, None

    obj_eq = containing[0]
    if obj_eq.sense != EqSense.EQ:
        return None, 1.0, None

    if obj_eq.is_linear:
        coef = obj_eq.linear_coeffs[obj_col]
        if abs(coef) <= 1e-12:
            return None, 1.0, None
        return obj_eq.row, coef, None

    decomp = extract_linear_var_from_nl(obj_eq.nl_node, obj_col)
    if decomp is None:
        return None, 1.0, None
    coef, rest_node = decomp
    if abs(coef) <= 1e-12:
        return None, 1.0, None
    return obj_eq.row, coef, rest_node


def _nudge_interior(
    x: list[float],
    lo: list[float],
    up: list[float],
    free_mask: list[bool],
    step: float = 1.0,
    only_boundary_or_zero: bool = False,
) -> list[float]:
    cand = list(x)
    for j in range(len(x)):
        if not free_mask[j]:
            continue
        at_zero_or_bnd = (
            abs(cand[j]) <= 1e-12
            or (math.isfinite(lo[j]) and abs(cand[j] - lo[j]) <= 1e-12)
            or (math.isfinite(up[j]) and abs(cand[j] - up[j]) <= 1e-12)
        )
        if only_boundary_or_zero and not at_zero_or_bnd:
            continue
        if math.isfinite(lo[j]) and math.isfinite(up[j]):
            mid = 0.5 * (lo[j] + up[j])
            cand[j] = min(up[j], max(lo[j], lo[j] + step)) if abs(step) < (up[j] - lo[j]) and step > 0 else mid
            if abs(cand[j] - lo[j]) <= 1e-12 or abs(cand[j] - up[j]) <= 1e-12:
                cand[j] = mid
        elif math.isfinite(lo[j]):
            cand[j] = lo[j] + abs(step)
        elif math.isfinite(up[j]):
            cand[j] = up[j] - abs(step)
        else:
            cand[j] = step if abs(cand[j]) <= 1e-12 else cand[j] + step
    return cand


def _find_valid_start(
    x: list[float],
    lo: list[float],
    up: list[float],
    free_mask: list[bool],
    check_fn: Callable[[list[float]], bool],
) -> Optional[list[float]]:
    """Try deterministic interior nudges to move off singular/domain-invalid initial points."""
    for only_bnd in (True, False):
        for step in (1.0, 0.5, 2.0, 0.1, 10.0, -1.0, -0.5, 0.01):
            cand = _nudge_interior(x, lo, up, free_mask, step=step, only_boundary_or_zero=only_bnd)
            if check_fn(cand):
                return cand
    return None


def _try_escape_saddle(
    x: list[float],
    lo: list[float],
    up: list[float],
    free_mask: list[bool],
    func: Callable[[list[float]], tuple[float, list[float]]],
    deadline: Optional[float] = None,
) -> Optional[list[float]]:
    """Probe axis, pairwise-diagonal, and full-diagonal perturbations (deadline-guarded) to escape saddles."""
    if deadline is not None and time.perf_counter() >= deadline:
        return None
    try:
        f0, _ = func(x)
    except (EvaluationError, OverflowError, ValueError):
        return None
    if not math.isfinite(f0):
        return None

    free_cols = [j for j in range(len(x)) if free_mask[j]]
    if not free_cols:
        return None

    best_cand: Optional[list[float]] = None
    best_f = f0 - 1e-15 * max(1.0, abs(f0))
    best_grad_drop = 0.0

    def _test(cand: list[float]) -> Optional[list[float]]:
        nonlocal best_cand, best_f, best_grad_drop
        try:
            fc, gc = func(cand)
        except (EvaluationError, OverflowError, ValueError):
            return None
        if not math.isfinite(fc):
            return None
        if fc < best_f:
            best_f = fc
            best_cand = cand
            return None
        # Gradient-based saddle detection (immune to float64 offset cancellation like max 1e13 + x*y!):
        # If cand moves along a direction where f does not increase and grad(cand) points further along (cand - x),
        # we have found a strict negative-curvature escape direction!
        if fc <= f0 + 1e-12 * max(1.0, abs(f0)):
            dx_g = sum(gc[j] * (cand[j] - x[j]) for j in free_cols)
            dx_norm = math.sqrt(sum((cand[j] - x[j]) ** 2 for j in free_cols))
            if dx_norm > 0.0 and dx_g < -1e-9 * dx_norm and -dx_g > best_grad_drop:
                best_grad_drop = -dx_g
                if best_cand is None or fc <= best_f + 1e-12 * max(1.0, abs(f0)):
                    best_cand = cand
        return gc

    def _step_for(j: int, eps: float) -> float:
        if math.isfinite(lo[j]) and math.isfinite(up[j]):
            return min(eps, 0.25 * (up[j] - lo[j]))
        return eps

    # Test 0.05 (handles large offsets like 1e8 + x*y) and 1.0 (handles tiny curvatures like 1e-6*x^2)
    step_sizes = (0.05, 1.0) if len(free_cols) <= 16 else (0.05,)
    axis_cols = free_cols if len(free_cols) <= 32 else free_cols[:32]

    # 1. Axis perturbations +-e_j (capped and deadline-guarded for large n)
    for eps in step_sizes:
        for j in axis_cols:
            if deadline is not None and time.perf_counter() >= deadline:
                return best_cand
            ej = _step_for(j, eps)
            if ej <= 0.0:
                continue
            for sgn in (1.0, -1.0):
                nj = x[j] + sgn * ej
                if lo[j] <= nj <= up[j]:
                    cand = list(x)
                    cand[j] = nj
                    _test(cand)
        if best_cand is not None:
            return best_cand

    # 2. Pairwise diagonal perturbations (+-e_i +- e_j) for small n — escapes off-diagonal saddles
    if len(free_cols) <= 16:
        for idx_a in range(len(free_cols)):
            ia = free_cols[idx_a]
            ea = _step_for(ia, 0.05)
            if ea <= 0.0:
                continue
            for idx_b in range(idx_a + 1, len(free_cols)):
                if deadline is not None and time.perf_counter() >= deadline:
                    return best_cand
                ib = free_cols[idx_b]
                eb = _step_for(ib, 0.05)
                if eb <= 0.0:
                    continue
                corners = {}
                for sa in (1.0, -1.0):
                    na = x[ia] + sa * ea
                    if not (lo[ia] <= na <= up[ia]):
                        continue
                    for sb in (1.0, -1.0):
                        nb = x[ib] + sb * eb
                        if not (lo[ib] <= nb <= up[ib]):
                            continue
                        cand = list(x)
                        cand[ia] = na
                        cand[ib] = nb
                        grad = _test(cand)
                        if grad is None:
                            continue
                        # A narrow valley may cross a side between the corners. Interpolate its zero slope.
                        for j, sign, other in ((ia, sa, sb), (ib, sb, sa)):
                            if sign > 0:
                                corners[j, other] = grad[j]
                            elif grad[j] < 0 < corners.get((j, other), 0.0):
                                high = corners[j, other]
                                trial = list(cand)
                                trial[j] += 2 * (x[j] - cand[j]) * (-grad[j] / (high - grad[j]))
                                if lo[j] <= trial[j] <= up[j]:
                                    _test(trial)
        if best_cand is not None:
            return best_cand

    # 3. Full diagonal perturbations (+1,+1,...), (-1,-1,...), alternating (O(n), fast for large n)
    if len(free_cols) >= 2:
        for pattern in (1, -1, 0):
            if deadline is not None and time.perf_counter() >= deadline:
                return best_cand
            cand = list(x)
            moved = False
            for k, j in enumerate(free_cols):
                ej = _step_for(j, 0.05)
                if ej <= 0.0:
                    continue
                sgn = (1.0 if (k % 2 == 0) else -1.0) if pattern == 0 else float(pattern)
                nj = x[j] + sgn * ej
                if lo[j] <= nj <= up[j]:
                    cand[j] = nj
                    moved = True
            if moved:
                _test(cand)

    return best_cand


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
    deadline: Optional[float] = None,
) -> tuple[list[float], int, float, str]:
    """Projected L-BFGS with Armijo backtracking, domain-error safety, and bounded/unbounded step expansion."""
    n = len(x0)
    x = _project(x0, lo, up, free_mask)
    try:
        f, g = func(x)
    except (EvaluationError, OverflowError, ValueError):
        return x, 0, float("inf"), "eval_error"
    if not math.isfinite(f) or any(not math.isfinite(gv) for gv in g):
        return x, 0, float("inf"), "eval_error"

    f0 = f
    recent: list[list[float]] = []
    s_hist: list[list[float]] = []
    y_hist: list[list[float]] = []
    rho_hist: list[float] = []

    pnorm = _projected_grad_norm(x, g, lo, up, free_mask)
    if pnorm == 0.0:
        return x, 0, pnorm, "converged"
    # Never stop immediately at iter 0 on a tiny non-zero linear slope (e.g., max 1e-10*x)
    eff_tol = min(tol, 1e-4 * pnorm) if pnorm <= tol else tol
    if pnorm <= eff_tol:
        return x, 0, pnorm, "converged"

    iters = 0
    for it in range(max_iter):
        if deadline is not None and (it & 15) == 0 and time.perf_counter() >= deadline:
            return x, iters, pnorm, "reslim"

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
        gd = sum(g[j] * d[j] for j in range(n))
        if gd >= -1e-16:
            d = [-g[j] if active_free[j] else 0.0 for j in range(n)]
            s_hist.clear()
            y_hist.clear()
            rho_hist.clear()

        # Projected Armijo backtracking line search with EvaluationError/OverflowError handling
        step = 1.0
        accepted = False
        x_new = x
        f_new = f
        g_new = g
        for _ in range(35):
            cand = _project([x[j] + step * d[j] for j in range(n)], lo, up, free_mask)
            try:
                fc, gc = func(cand)
            except (EvaluationError, OverflowError, ValueError):
                step *= 0.3
                continue
            if not math.isfinite(fc) or any(not math.isfinite(gv) for gv in gc):
                step *= 0.3
                continue
            dir_deriv = sum(g[j] * (cand[j] - x[j]) for j in range(n))
            if fc <= f + 1e-4 * dir_deriv or abs(fc - f) <= 1e-14 * max(1.0, abs(f)):
                x_new, f_new, g_new = cand, fc, gc
                accepted = True
                break
            step *= 0.5

        if not accepted:
            return x, iters, pnorm, "stalled"

        # Wolfe-style step expansion when curvature along step is flat/negative:
        # - If ALL moving coordinates have finite bounds along d, jump cleanly toward step_max
        #   so large bounded boxes (e.g. max x on [0, 1e11]) reach the boundary in 1-2 steps!
        # - Only declare "unbounded" when at least one moving coordinate has NO finite bound
        #   in the direction of motion!
        if step == 1.0:
            g0_d = sum(g[j] * d[j] for j in range(n))
            g1_d = sum(g_new[j] * d[j] for j in range(n))
            hit_box = any(
                free_mask[j] and abs((x[j] + step * d[j]) - x_new[j]) > 1e-12
                for j in range(n)
            )
            if not hit_box and g0_d < 0.0 and g1_d < 0.9 * g0_d:
                unbounded_coords: list[int] = []
                step_max_bnd = 0.0
                for j in range(n):
                    if not free_mask[j]:
                        continue
                    if d[j] > 0.0:
                        if math.isfinite(up[j]):
                            step_max_bnd = max(step_max_bnd, (up[j] - x[j]) / d[j])
                        else:
                            unbounded_coords.append(j)
                    elif d[j] < 0.0:
                        if math.isfinite(lo[j]):
                            step_max_bnd = max(step_max_bnd, (lo[j] - x[j]) / d[j])
                        else:
                            unbounded_coords.append(j)

                if not unbounded_coords and step_max_bnd > 1.0:
                    # All moving directions are bounded: try exact boundary step first, then geometric steps
                    trial_steps = [step_max_bnd]
                    es = 4.0
                    for _ in range(18):
                        if es >= step_max_bnd:
                            break
                        trial_steps.append(es)
                        es *= 4.0
                    # Try geometric expansion or direct boundary jump
                    # Check direct boundary jump first for fast linear/concave box convergence
                    jumped = False
                    cand_raw = [x[j] + step_max_bnd * d[j] for j in range(n)]
                    cand = _project(cand_raw, lo, up, free_mask)
                    try:
                        fc, gc = func(cand)
                        if math.isfinite(fc) and all(math.isfinite(gv) for gv in gc):
                            dir_deriv = sum(g[j] * (cand[j] - x[j]) for j in range(n))
                            if fc < f_new and fc <= f + 1e-4 * dir_deriv:
                                x_new, f_new, g_new = cand, fc, gc
                                jumped = True
                    except (EvaluationError, OverflowError, ValueError):
                        pass
                    if not jumped:
                        for es in trial_steps[1:]:
                            cand_raw = [x[j] + es * d[j] for j in range(n)]
                            cand = _project(cand_raw, lo, up, free_mask)
                            try:
                                fc, gc = func(cand)
                            except (EvaluationError, OverflowError, ValueError):
                                break
                            if not math.isfinite(fc) or any(not math.isfinite(gv) for gv in gc):
                                break
                            dir_deriv = sum(g[j] * (cand[j] - x[j]) for j in range(n))
                            if fc < f_new and fc <= f + 1e-4 * dir_deriv:
                                x_new, f_new, g_new = cand, fc, gc
                                gc_d = sum(gc[j] * d[j] for j in range(n))
                                if gc_d >= 0.9 * g0_d:
                                    break
                            else:
                                break
                elif unbounded_coords:
                    max_exp = 24 if iters >= 3 else 10
                    exp_step = 4.0
                    expanded_all = 0
                    for _ in range(max_exp):
                        cand_raw = [x[j] + exp_step * d[j] for j in range(n)]
                        cand = _project(cand_raw, lo, up, free_mask)
                        try:
                            fc, gc = func(cand)
                        except (EvaluationError, OverflowError, ValueError):
                            break
                        if not math.isfinite(fc) or any(not math.isfinite(gv) for gv in gc):
                            break
                        dir_deriv = sum(g[j] * (cand[j] - x[j]) for j in range(n))
                        if fc < f_new and fc <= f + 1e-4 * dir_deriv:
                            x_new, f_new, g_new = cand, fc, gc
                            expanded_all += 1
                            if iters >= 3:
                                max_unb_x = max(abs(x_new[j]) for j in unbounded_coords)
                                unb_xg = sum(x_new[j] * g_new[j] for j in unbounded_coords)
                                if (f_new < -1e11 and max_unb_x > 1e8) or (
                                    max_unb_x > 1e11 and f_new < -1e2 and f_new < f0 - 1e2 and unb_xg < -1.0
                                ):
                                    pnorm = _projected_grad_norm(x_new, g_new, lo, up, free_mask)
                                    return x_new, iters, pnorm, "unbounded"
                            gc_d = sum(gc[j] * d[j] for j in range(n))
                            if gc_d >= 0.9 * g0_d:
                                break
                            exp_step *= 4.0
                        else:
                            break
                    if iters >= 3 and expanded_all == max_exp:
                        pnorm = _projected_grad_norm(x_new, g_new, lo, up, free_mask)
                        return x_new, iters, pnorm, "unbounded"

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

        # Detect sublinear unbounded divergence (e.g., max sqrt(x) where g -> 0 but x*g -> -inf)
        if iters >= 5 and f < -1e3 and f < f0 - 1e3:
            for j in range(n):
                if not free_mask[j]:
                    continue
                if (
                    (x[j] > 1e12 and not math.isfinite(up[j]) and g[j] < 0.0)
                    or (x[j] < -1e12 and not math.isfinite(lo[j]) and g[j] > 0.0)
                ) and x[j] * g[j] < -1.0:
                    return x, iters, pnorm, "unbounded"

        if eff_tol < tol and pnorm <= tol:
            if x in recent:
                return x, iters, pnorm, "converged"
            recent.append(x)
            del recent[:-memory]
        if pnorm <= eff_tol:
            return x, iters, pnorm, "converged"
        if step_norm <= 1e-12:
            return x, iters, pnorm, "stalled"

    return x, iters, pnorm, "max_iter"
