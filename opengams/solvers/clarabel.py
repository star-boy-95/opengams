"""Optional Clarabel conic interior-point solver adapter (via clarabel + scipy.sparse) for LP, RMIP, and convex QCP.

Translates linear and convex quadratic models into Clarabel's conic standard form:
    min 0.5 x^T P x + q^T x   s.t.   A x + s = b,   s in K
using ZeroConeT, NonnegativeConeT, and SecondOrderConeT (for convex quadratic inequality constraints).

Nonconvex objectives, nonconvex quadratic inequalities, and non-eliminable quadratic equalities are
explicitly rejected before calling Clarabel. LP/RMIP claims are verified in rational arithmetic via
``opengams.solvers.duality.confirm``, and QCP solutions are verified via strict primal feasibility
and ``misjudged_rows`` gates.
"""

from __future__ import annotations

import importlib.util
import math
import time
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Mapping, Optional, Sequence

from opengams.errors import EvaluationError, SolverError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    misjudged_rows,
    verify_primal_feasibility,
    without_large_offsets,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLSmoothMin, NLUnaryOp, NLVar
from opengams.solvers.base import SolverBackend
from opengams.solvers.duality import as_written, confirm
from opengams.solvers.external import (
    _clean_zero,
    _compute_obj_shift,
    _eval_eq_level,
    _tighten_discrete_bounds,
)
from opengams.solvers.relaxation import _is_psd

_ZERO = Fraction(0)
_ONE = Fraction(1)
_DEFINITE_STATUSES = (
    ModelStatus.OPTIMAL,
    ModelStatus.LOCALLY_OPTIMAL,
    ModelStatus.INFEASIBLE,
    ModelStatus.LOCALLY_INFEASIBLE,
    ModelStatus.UNBOUNDED,
)


@dataclass
class QuadPoly:
    """Exact quadratic polynomial: const + sum(lin[i]*x_i) + sum(quad[(i,j)]*x_i*x_j) with i <= j."""

    const: Fraction
    lin: dict[int, Fraction]
    quad: dict[tuple[int, int], Fraction]

    @property
    def degree(self) -> int:
        if self.quad:
            return 2
        if self.lin:
            return 1
        return 0

    def scaled(self, factor: Fraction) -> QuadPoly:
        if not factor:
            return QuadPoly(_ZERO, {}, {})
        return QuadPoly(
            self.const * factor,
            {k: v * factor for k, v in self.lin.items() if v * factor},
            {k: v * factor for k, v in self.quad.items() if v * factor},
        )

    def add(self, other: QuadPoly, sign: int = 1) -> QuadPoly:
        const = self.const + sign * other.const
        lin = dict(self.lin)
        for k, v in other.lin.items():
            nv = lin.get(k, _ZERO) + sign * v
            if nv:
                lin[k] = nv
            else:
                lin.pop(k, None)
        quad = dict(self.quad)
        for k, v in other.quad.items():
            nv = quad.get(k, _ZERO) + sign * v
            if nv:
                quad[k] = nv
            else:
                quad.pop(k, None)
        return QuadPoly(const, lin, quad)

    def multiply(self, other: QuadPoly, context: str) -> QuadPoly:
        if self.degree + other.degree > 2:
            raise SolverError(
                f"Clarabel only supports linear and quadratic expressions (degree > 2 in {context})"
            )
        if self.degree == 0:
            return other.scaled(self.const)
        if other.degree == 0:
            return self.scaled(other.const)
        const = self.const * other.const
        lin: dict[int, Fraction] = {}
        for k, v in self.lin.items():
            nv = v * other.const
            if nv:
                lin[k] = lin.get(k, _ZERO) + nv
        for k, v in other.lin.items():
            nv = v * self.const
            if nv:
                lin[k] = lin.get(k, _ZERO) + nv
        lin = {k: v for k, v in lin.items() if v}
        quad: dict[tuple[int, int], Fraction] = {}
        for i, a in self.lin.items():
            for j, b in other.lin.items():
                key = (min(i, j), max(i, j))
                nv = quad.get(key, _ZERO) + a * b
                if nv:
                    quad[key] = nv
                else:
                    quad.pop(key, None)
        return QuadPoly(const, lin, quad)

    def substitute_fixed_in_quad(self, fixed: Mapping[int, Fraction]) -> QuadPoly:
        """Substitute fixed variable values into quadratic terms so bilinear terms with fixed vars become affine."""
        if not self.quad or not fixed:
            return self
        const = self.const
        lin = dict(self.lin)
        quad: dict[tuple[int, int], Fraction] = {}
        for (i, j), c in self.quad.items():
            fi = i in fixed
            fj = j in fixed
            if fi and fj:
                const += c * fixed[i] * fixed[j]
            elif fi:
                nv = lin.get(j, _ZERO) + c * fixed[i]
                if nv:
                    lin[j] = nv
                else:
                    lin.pop(j, None)
            elif fj:
                nv = lin.get(i, _ZERO) + c * fixed[j]
                if nv:
                    lin[i] = nv
                else:
                    lin.pop(i, None)
            else:
                quad[(i, j)] = c
        return QuadPoly(const, lin, quad)

    def eval_float(self, x: Sequence[float]) -> float:
        total = float(self.const)
        total += math.fsum(float(c) * x[col] for col, c in self.lin.items())
        total += math.fsum(float(c) * x[i] * x[j] for (i, j), c in self.quad.items())
        return total


def extract_quadratic_poly(eq: EquationIR) -> QuadPoly:
    """Extract an exact QuadPoly representing (lhs - rhs) of an EquationIR.

    Raises SolverError if the equation is non-quadratic or lacks a symbolic expression tree.
    """
    if eq.is_linear and eq.nl_node is None:
        if eq.nl_eval is not None:
            raise SolverError(f"Clarabel requires symbolic expression trees (nl_node) for equation {eq.full_name}")
        return QuadPoly(
            -as_written(eq.rhs),
            {col: as_written(c) for col, c in eq.linear_coeffs.items() if float(c) != 0.0},
            {},
        )
    if eq.nl_node is None:
        raise SolverError(f"Clarabel requires symbolic expression trees (nl_node) for QCP equation {eq.full_name}")

    root = eq.nl_node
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
        for child in reversed(node.children()):
            if id(child) not in visited:
                stack.append((child, False))

    polys: dict[int, QuadPoly] = {}
    ctx = f"equation {eq.full_name}"
    for node in order:
        nid = id(node)
        if isinstance(node, NLConst):
            polys[nid] = QuadPoly(as_written(node.value), {}, {})
        elif isinstance(node, NLVar):
            if node.col < 0:
                raise SolverError(f"Clarabel does not support absent variable node in {ctx}")
            polys[nid] = QuadPoly(_ZERO, {node.col: _ONE}, {})
        elif isinstance(node, NLUnaryOp):
            arg = polys[id(node.arg)]
            if node.op == "+":
                polys[nid] = arg
            elif node.op == "-":
                polys[nid] = arg.scaled(-_ONE)
            elif node.op == "sqr":
                polys[nid] = arg.multiply(arg, ctx)
            else:
                raise SolverError(
                    f"Clarabel only supports linear/quadratic expressions; unsupported op {node.op!r} in {ctx}"
                )
        elif isinstance(node, NLSmoothMin):
            raise SolverError(
                f"Clarabel only supports linear/quadratic expressions; unsupported op {node.op!r} in {ctx}"
            )
        elif isinstance(node, NLBinOp):
            left = polys[id(node.left)]
            right = polys[id(node.right)]
            op = node.op
            if op == "+":
                polys[nid] = left.add(right, 1)
            elif op == "-":
                polys[nid] = left.add(right, -1)
            elif op == "*":
                polys[nid] = left.multiply(right, ctx)
            elif op == "/":
                if right.degree != 0:
                    raise SolverError(f"Clarabel does not support division by a variable expression in {ctx}")
                if right.const == 0:
                    raise SolverError(f"Division by zero in {ctx}")
                polys[nid] = left.scaled(_ONE / right.const)
            elif op == "**":
                if right.degree != 0:
                    raise SolverError(f"Clarabel does not support variable exponents in {ctx}")
                exp = right.const
                if exp == 0:
                    polys[nid] = QuadPoly(_ONE, {}, {})
                elif exp == 1:
                    polys[nid] = left
                elif exp == 2:
                    polys[nid] = left.multiply(left, ctx)
                elif left.degree == 0:
                    try:
                        base_val = float(left.const)
                        exp_val = float(exp)
                    except (OverflowError, ValueError) as exc:
                        raise SolverError(f"Constant power error in {ctx}: {exc}") from exc
                    if not math.isfinite(base_val) or not math.isfinite(exp_val):
                        raise SolverError(f"Non-finite constant power in {ctx}")
                    if base_val < 0.0 and (exp.denominator != 1 or exp_val != math.trunc(exp_val)):
                        raise SolverError(
                            f"Domain error in constant power ({base_val} ** {exp_val}) in {ctx}: "
                            "negative base requires an exact integer exponent"
                        )
                    try:
                        val = math.pow(base_val, exp_val)
                    except (OverflowError, ValueError, ZeroDivisionError, TypeError) as exc:
                        raise SolverError(f"Constant power error in {ctx}: {exc}") from exc
                    if isinstance(val, complex) or not math.isfinite(val):
                        raise SolverError(f"Non-finite constant power in {ctx}")
                    polys[nid] = QuadPoly(as_written(val), {}, {})
                else:
                    raise SolverError(
                        f"Clarabel only supports quadratic powers (exponent 2), got exponent {float(exp)} in {ctx}"
                    )
            else:
                raise SolverError(
                    f"Clarabel only supports linear/quadratic expressions; unsupported op {op!r} in {ctx}"
                )
        else:
            raise SolverError(f"Clarabel does not support expression node {type(node).__name__!r} in {ctx}")
    return polys[id(root)]


def _congruence_exps_and_scaled(
    cols: list[int],
    quad: Mapping[tuple[int, int], Fraction],
    diag: Mapping[int, Fraction],
    sign: int,
    label: str,
) -> tuple[list[int], list[list[float]]]:
    """Compute exact power-of-2 diagonal congruence scaling S H S with diagonal in [0.5, 4.0].

    For symmetric Hessian H (representing 0.5 x^T H x = sign * quad) with strictly positive
    diagonals H_aa = 2 * diag[a] > 0, sets exp_a = floor((bit_length(num) - bit_length(den)) / 2)
    and shift_a = 2^(-exp_a). Verifies exact 2x2 Cauchy-Schwarz H_ab^2 <= H_aa * H_bb before
    converting S H S to float64 so tiny, subnormal, and ill-conditioned forms never lose accuracy.
    """
    k = len(cols)
    pos = {c: idx for idx, c in enumerate(cols)}
    h_diag = [2 * diag[c] for c in cols]
    exps = [(d.numerator.bit_length() - d.denominator.bit_length()) // 2 for d in h_diag]
    shifts = [Fraction(2) ** (-e) for e in exps]

    off_exact: dict[tuple[int, int], Fraction] = {}
    for (i, j), val in quad.items():
        sv = sign * val
        if not sv or i == j:
            continue
        a, b = pos[i], pos[j]
        if a > b:
            a, b = b, a
        off_exact[(a, b)] = off_exact.get((a, b), _ZERO) + sv

    mat = [[0.0] * k for _ in range(k)]
    for a in range(k):
        try:
            mat[a][a] = float(h_diag[a] * shifts[a] * shifts[a])
        except OverflowError as exc:
            raise SolverError(f"Clarabel cannot represent extreme quadratic scaling in {label}") from exc

    for (a, b), sv in off_exact.items():
        if not sv:
            continue
        if sv * sv > h_diag[a] * h_diag[b]:
            raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)")
        try:
            scaled_val = float(sv * shifts[a] * shifts[b])
        except OverflowError as exc:
            raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)") from exc
        mat[a][b] = scaled_val
        mat[b][a] = scaled_val
    return exps, mat


def _pivoted_cholesky_scaled_rows(
    cols: list[int],
    scaled_mat: Sequence[Sequence[float]],
    exps: Sequence[int],
    label: str,
) -> list[list[tuple[int, float]]]:
    """Pure-Python pivoted Cholesky factorization on congruence-scaled PSD matrix S H S = F_s^T F_s."""
    k = len(cols)
    mat = [list(row) for row in scaled_mat]
    max_diag = max((abs(mat[i][i]) for i in range(k)), default=0.0)
    if max_diag <= 0.0 or not math.isfinite(max_diag):
        raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (degenerate Hessian)")
    tol = 1e-12 * max_diag
    perm = list(range(k))
    rows: list[list[tuple[int, float]]] = []

    for p in range(k):
        best = max(range(p, k), key=lambda idx: mat[perm[idx]][perm[idx]])
        pivot = mat[perm[best]][perm[best]]
        if pivot < -tol:
            raise SolverError(
                f"Clarabel requires convex quadratic forms; {label} is nonconvex (negative scaled pivot {pivot:.3e})"
            )
        if pivot <= tol:
            for a_idx in range(p, k):
                ra = perm[a_idx]
                for b_idx in range(a_idx, k):
                    rb = perm[b_idx]
                    if abs(mat[ra][rb]) > tol:
                        raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)")
            break
        perm[p], perm[best] = perm[best], perm[p]
        rp = perm[p]
        root = math.sqrt(pivot)
        row_entries: list[tuple[int, float]] = []
        unscaled_root = math.ldexp(root, exps[rp])
        if not math.isfinite(unscaled_root):
            raise SolverError(f"Clarabel cannot represent extreme quadratic scaling in {label}")
        if unscaled_root != 0.0:
            row_entries.append((cols[rp], unscaled_root))
        inv_root = 1.0 / root
        factors: list[tuple[int, float]] = []
        for idx in range(p + 1, k):
            ri = perm[idx]
            val = mat[rp][ri] * inv_root
            if abs(val) > 0.0:
                unscaled_val = math.ldexp(val, exps[ri])
                if not math.isfinite(unscaled_val):
                    raise SolverError(f"Clarabel cannot represent extreme quadratic scaling in {label}")
                if unscaled_val != 0.0:
                    row_entries.append((cols[ri], unscaled_val))
                factors.append((ri, val))
        if row_entries:
            rows.append(row_entries)
        for a_i, (ra, va) in enumerate(factors):
            for rb, vb in factors[a_i:]:
                mat[ra][rb] -= va * vb
                if ra != rb:
                    mat[rb][ra] = mat[ra][rb]
    return rows


def check_psd_and_factor_rows(
    quad: Mapping[tuple[int, int], Fraction],
    sign: int,
    label: str,
    need_factor: bool,
) -> list[list[tuple[int, float]]]:
    """Verify sign * quad (representing 0.5 x^T H x) is PSD and optionally return sparse factor rows F (H = F^T F).

    Uses exact diagonal/off-diagonal checks, exact 2x2 Cauchy-Schwarz checks, power-of-2 diagonal
    congruence scaling S H S, and ``relaxation._is_psd`` before eigendecomposition or pure-Python
    pivoted Cholesky for SOC factorization.
    """
    nonzero_quad = {(i, j): val for (i, j), val in quad.items() if val}
    cols = sorted({col for pair in nonzero_quad for col in pair})
    if not cols:
        return []

    # Fast exact necessary checks (negative diagonal, or zero diagonal with nonzero off-diagonal)
    diag: dict[int, Fraction] = {c: _ZERO for c in cols}
    has_offdiag = False
    offdiag_col: dict[int, bool] = {c: False for c in cols}
    for (i, j), val in nonzero_quad.items():
        sv = sign * val
        if i == j:
            diag[i] += sv
        else:
            has_offdiag = True
            offdiag_col[i] = True
            offdiag_col[j] = True
    for c in cols:
        if diag[c] < 0 or (diag[c] == 0 and offdiag_col[c]):
            raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)")

    # O(k) exact fast-path for diagonal quadratic forms (no dense matrix needed)
    if not has_offdiag:
        if not need_factor:
            return []
        out_diag: list[list[tuple[int, float]]] = []
        for c in cols:
            if diag[c] > 0:
                d = 2 * diag[c]
                exp = (d.numerator.bit_length() - d.denominator.bit_length()) // 2
                d_scaled = float(d * (Fraction(2) ** (-2 * exp)))
                val = math.ldexp(math.sqrt(d_scaled), exp)
                if not math.isfinite(val) or val == 0.0:
                    raise SolverError(f"Clarabel cannot represent extreme quadratic scaling in {label}")
                out_diag.append([(c, val)])
        if not out_diag:
            raise SolverError(f"Clarabel failed to factorize quadratic form in {label}")
        return out_diag

    col_set = frozenset(cols)
    exact_psd = _is_psd(dict(nonzero_quad), col_set, sign)
    k = len(cols)
    if k <= 40 and not exact_psd:
        raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)")

    if not need_factor and exact_psd:
        return []

    # Exact power-of-2 diagonal congruence scaling S H S before float eigendecomposition / Cholesky
    exps, scaled_mat = _congruence_exps_and_scaled(cols, nonzero_quad, diag, sign, label)

    if importlib.util.find_spec("numpy") is not None:
        import numpy as np  # type: ignore

        H_scaled = np.array(scaled_mat, dtype=np.float64)
        eigvals, eigvecs = np.linalg.eigh(H_scaled)
        max_scaled_eig = float(np.max(eigvals))
        min_scaled_eig = float(np.min(eigvals))
        if not math.isfinite(max_scaled_eig) or not math.isfinite(min_scaled_eig) or max_scaled_eig <= 0.0:
            raise SolverError(f"Clarabel requires convex quadratic forms; {label} is nonconvex (degenerate Hessian)")
        if not exact_psd and min_scaled_eig < -1e-12 * max_scaled_eig:
            raise SolverError(
                f"Clarabel requires convex quadratic forms; {label} is nonconvex "
                f"(scaled min eigenvalue {min_scaled_eig:.3e})"
            )
        if not need_factor:
            return []
        keep = eigvals > 1e-13 * max_scaled_eig
        if not np.any(keep):
            raise SolverError(f"Clarabel failed to factorize quadratic form in {label}")
        F_scaled = np.sqrt(eigvals[keep])[:, None] * eigvecs[:, keep].T
        out: list[list[tuple[int, float]]] = []
        for row_k in range(F_scaled.shape[0]):
            entries: list[tuple[int, float]] = []
            for idx in range(k):
                val_s = float(F_scaled[row_k, idx])
                if val_s != 0.0:
                    unscaled = math.ldexp(val_s, exps[idx])
                    if not math.isfinite(unscaled):
                        raise SolverError(f"Clarabel cannot represent extreme quadratic scaling in {label}")
                    if unscaled != 0.0:
                        entries.append((cols[idx], unscaled))
            if entries:
                out.append(entries)
        if not out:
            raise SolverError(f"Clarabel failed to factorize quadratic form in {label}")
        return out

    # Pure-Python pivoted Cholesky fallback on congruence-scaled matrix (zero-dep environments)
    rows = _pivoted_cholesky_scaled_rows(cols, scaled_mat, exps, label)
    if need_factor and not rows:
        raise SolverError(f"Clarabel failed to factorize quadratic form in {label}")
    return rows if need_factor else []


@dataclass
class ConicSpec:
    """Pure-Python Clarabel conic problem specification (independent of scipy/numpy)."""

    n_orig: int
    n_eff: int
    orig_to_eff: dict[int, int]
    eff_to_orig: list[int]
    obj_eq_row: Optional[int]
    obj_eq_az: float
    obj_eq_poly: Optional[QuadPoly]
    obj_shift: float
    P_triplets: list[tuple[int, int, float]]  # upper-triangular (row <= col, val)
    q: list[float]
    A_rows_count: int
    A_triplets: list[tuple[int, int, float]]
    b: list[float]
    cones: list[tuple[str, int]]  # ("zero"|"nonneg"|"soc", dim)
    eq_dual_map: list[tuple[int, str, float, int, int]]  # (eq_row, kind, factor, z_start, z_end)
    bound_dual_map: list[tuple[int, float, int]]  # (orig_col, factor, z_idx)
    infeasible_msg: Optional[str] = None


def build_conic_spec(problem: OptimizationProblem) -> ConicSpec:
    """Validate convexity and compile an LP/RMIP/QCP OptimizationProblem into a pure-Python ConicSpec."""
    n = problem.num_vars
    obj_col = problem.objective_col
    sign = 1 if problem.sense == ObjSense.MIN else -1

    tight_bounds, infeas_status = _tighten_discrete_bounds(problem)
    if infeas_status is not None:
        return ConicSpec(
            n_orig=n, n_eff=0, orig_to_eff={}, eff_to_orig=[], obj_eq_row=None, obj_eq_az=1.0,
            obj_eq_poly=None, obj_shift=0.0, P_triplets=[], q=[], A_rows_count=0, A_triplets=[],
            b=[], cones=[], eq_dual_map=[], bound_dual_map=[], infeasible_msg="Infeasible variable bounds",
        )

    is_lp = problem.problem_type in (ProblemType.LP, ProblemType.RMIP)
    obj_shift_row, obj_shift = _compute_obj_shift(problem, tight_bounds) if is_lp else (None, 0.0)

    fixed_frac: dict[int, Fraction] = {
        v.col: as_written(lo)
        for v, (lo, up) in zip(problem.variables, tight_bounds)
        if math.isfinite(lo) and lo == up
    }

    polys: dict[int, QuadPoly] = {}
    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        poly = extract_quadratic_poly(eq)
        if not is_lp and poly.quad:
            poly = poly.substitute_fixed_in_quad(fixed_frac)
        polys[eq.row] = poly

    # For QCP, eliminate a free objective variable defined by a single equality `a_z * z + rest(x) = 0`
    obj_eq_row: Optional[int] = None
    obj_eq_az = 1.0
    obj_eq_poly: Optional[QuadPoly] = None
    if not is_lp:
        obj_lo, obj_up = tight_bounds[obj_col]
        if not math.isfinite(obj_lo) and not math.isfinite(obj_up):
            containing = [
                row for row, poly in polys.items()
                if (obj_col in poly.lin) or any(obj_col in pair for pair in poly.quad)
            ]
            if len(containing) == 1:
                cand_row = containing[0]
                cand_eq = problem.equations[cand_row]
                cand_poly = polys[cand_row]
                in_quad = any(obj_col in pair for pair in cand_poly.quad)
                az = cand_poly.lin.get(obj_col, _ZERO)
                if cand_eq.sense == EqSense.EQ and not in_quad and az != 0:
                    obj_eq_row = cand_row
                    obj_eq_az = float(az)
                    obj_eq_poly = cand_poly

    eff_to_orig = [j for j in range(n) if not (obj_eq_row is not None and j == obj_col)]
    orig_to_eff = {orig: eff for eff, orig in enumerate(eff_to_orig)}
    n_eff = len(eff_to_orig)

    q = [0.0] * n_eff
    P_triplets: list[tuple[int, int, float]] = []

    if obj_eq_row is not None and obj_eq_poly is not None:
        az_frac = obj_eq_poly.lin[obj_col]
        alpha = Fraction(-sign) / az_frac
        obj_quad: dict[tuple[int, int], Fraction] = {}
        for (i, j), c in obj_eq_poly.quad.items():
            val = alpha * c
            if val:
                obj_quad[(i, j)] = val
        if obj_quad:
            check_psd_and_factor_rows(
                obj_quad, 1, f"objective equation {problem.equations[obj_eq_row].full_name}", need_factor=False
            )
            for (i, j), val in obj_quad.items():
                ei, ej = orig_to_eff[i], orig_to_eff[j]
                if ei > ej:
                    ei, ej = ej, ei
                P_triplets.append((ei, ej, 2.0 * float(val) if ei == ej else float(val)))
        for col, c in obj_eq_poly.lin.items():
            if col == obj_col:
                continue
            q[orig_to_eff[col]] += float(alpha * c)
    else:
        q[orig_to_eff[obj_col]] = float(sign)

    zero_rows: list[tuple[list[tuple[int, float]], float]] = []
    zero_meta: list[tuple[str, int, float]] = []

    nonneg_rows: list[tuple[list[tuple[int, float]], float]] = []
    nonneg_meta: list[tuple[str, int, float]] = []

    soc_blocks: list[tuple[int, list[tuple[list[tuple[int, float]], float]], int, float]] = []

    for eq in problem.equations:
        if eq.sense == EqSense.FREE or eq.row == obj_eq_row:
            continue
        poly = polys[eq.row]
        if poly.quad:
            if eq.sense == EqSense.EQ:
                raise SolverError(
                    f"Clarabel cannot solve nonconvex quadratic equality constraint {eq.full_name}"
                )
            # Standardize to: 0.5 x^T H x + c^T x + d <= 0
            c_sign = 1 if eq.sense == EqSense.LE else -1
            factor_rows = check_psd_and_factor_rows(
                poly.quad, c_sign, f"constraint {eq.full_name}", need_factor=True
            )
            if not factor_rows:
                raise SolverError(
                    f"Clarabel failed to factorize quadratic constraint {eq.full_name}; refusing to drop quadratic terms"
                )
            c_vec = {col: float(c_sign * coef) for col, coef in poly.lin.items()}
            d_val = float(c_sign * poly.const)
            f_max = max((abs(v) for r_entries in factor_rows for _, v in r_entries), default=0.0)
            f_max_sq = f_max * f_max
            c_max = max((abs(v) for v in c_vec.values()), default=0.0)
            lin_const_scale = max(c_max, abs(d_val))
            # Prefer scaling by max(|c|, |d|) when positive so d_scaled and c_scaled stay O(1)
            # relative to the +/- 0.5 SOC lifting constants (preventing 0.5 - d_scaled cancellation
            # on both tiny constraints like 1e-17*x^2 <= 1e-17 and ill-conditioned 1e14*x^2 + y^2 <= 1).
            if lin_const_scale > 0.0 and math.isfinite(lin_const_scale):
                sqrt_lc = math.sqrt(lin_const_scale)
                if sqrt_lc > 0.0 and math.isfinite(f_max / sqrt_lc) and (f_max / sqrt_lc) <= 1e100:
                    scale = lin_const_scale
                else:
                    scale = max(f_max_sq, lin_const_scale)
            else:
                scale = f_max_sq
            if scale <= 0.0 or not math.isfinite(scale):
                raise SolverError(
                    f"Clarabel cannot scale quadratic constraint {eq.full_name} (scale={scale!r})"
                )
            sqrt_scale = math.sqrt(scale)
            c_entries = [(orig_to_eff[col], val / scale) for col, val in c_vec.items() if val != 0.0]
            d_scaled = d_val / scale
            if not math.isfinite(d_scaled) or any(not math.isfinite(v) for _, v in c_entries):
                raise SolverError(
                    f"Clarabel cannot scale quadratic constraint {eq.full_name} without overflow"
                )

            # Exact SOC lifting for 0.5 ||F' x||^2 + c'^T x + d' <= 0:
            # s_0 = 0.5 - d' - c'^T x   => A_0 = c'^T,  b_0 = 0.5 - d'
            # s_1 = -0.5 - d' - c'^T x  => A_1 = c'^T,  b_1 = -0.5 - d'
            # s_{2..r+1} = F' x         => A_k = -F'_k, b_k = 0
            block_rows: list[tuple[list[tuple[int, float]], float]] = [
                (c_entries, 0.5 - d_scaled),
                (c_entries, -0.5 - d_scaled),
            ]
            for f_row in factor_rows:
                scaled_entries = [(orig_to_eff[col], -val / sqrt_scale) for col, val in f_row if val != 0.0]
                block_rows.append((scaled_entries, 0.0))
            dual_factor = (-sign if eq.sense == EqSense.LE else sign) / scale
            soc_blocks.append((len(factor_rows) + 2, block_rows, eq.row, dual_factor))
            continue

        # Linear constraint
        eff_const = _ZERO if (obj_shift_row is not None and eq.row == obj_shift_row) else poly.const
        entries = [(orig_to_eff[col], float(coef)) for col, coef in poly.lin.items() if float(coef) != 0.0]
        rhs = float(-eff_const)
        if not entries:
            viol = abs(rhs) if eq.sense == EqSense.EQ else max(0.0, -rhs) if eq.sense == EqSense.LE else max(0.0, rhs)
            if viol > 1e-9:
                return ConicSpec(
                    n_orig=n, n_eff=n_eff, orig_to_eff=orig_to_eff, eff_to_orig=eff_to_orig,
                    obj_eq_row=obj_eq_row, obj_eq_az=obj_eq_az, obj_eq_poly=obj_eq_poly, obj_shift=obj_shift,
                    P_triplets=[], q=[], A_rows_count=0, A_triplets=[], b=[], cones=[],
                    eq_dual_map=[], bound_dual_map=[], infeasible_msg=f"Constant equation {eq.full_name} is infeasible",
                )
            continue

        if eq.sense == EqSense.EQ:
            zero_rows.append((entries, rhs))
            zero_meta.append(("eq", eq.row, float(-sign)))
        elif eq.sense == EqSense.LE:
            nonneg_rows.append((entries, rhs))
            nonneg_meta.append(("eq", eq.row, float(-sign)))
        else:
            neg_entries = [(col, -val) for col, val in entries]
            nonneg_rows.append((neg_entries, -rhs))
            nonneg_meta.append(("eq", eq.row, float(sign)))

    # Variable bounds
    for orig_col, (lo, up) in enumerate(tight_bounds):
        if orig_col not in orig_to_eff:
            continue
        eff_col = orig_to_eff[orig_col]
        if math.isfinite(lo) and math.isfinite(up) and lo == up:
            zero_rows.append(([(eff_col, 1.0)], float(lo)))
            zero_meta.append(("bound", orig_col, float(-sign)))
        else:
            if math.isfinite(lo):
                nonneg_rows.append(([(eff_col, -1.0)], float(-lo)))
                nonneg_meta.append(("bound", orig_col, float(sign)))
            if math.isfinite(up):
                nonneg_rows.append(([(eff_col, 1.0)], float(up)))
                nonneg_meta.append(("bound", orig_col, float(-sign)))

    A_triplets: list[tuple[int, int, float]] = []
    b_list: list[float] = []
    cones: list[tuple[str, int]] = []
    eq_dual_map: list[tuple[int, str, float, int, int]] = []
    bound_dual_map: list[tuple[int, float, int]] = []

    row_idx = 0
    if zero_rows:
        cones.append(("zero", len(zero_rows)))
        for (entries, rhs), (kind, idx, factor) in zip(zero_rows, zero_meta):
            for col, val in entries:
                A_triplets.append((row_idx, col, val))
            b_list.append(rhs)
            if kind == "eq":
                eq_dual_map.append((idx, "linear", factor, row_idx, row_idx + 1))
            else:
                bound_dual_map.append((idx, factor, row_idx))
            row_idx += 1

    if nonneg_rows:
        cones.append(("nonneg", len(nonneg_rows)))
        for (entries, rhs), (kind, idx, factor) in zip(nonneg_rows, nonneg_meta):
            for col, val in entries:
                A_triplets.append((row_idx, col, val))
            b_list.append(rhs)
            if kind == "eq":
                eq_dual_map.append((idx, "linear", factor, row_idx, row_idx + 1))
            else:
                bound_dual_map.append((idx, factor, row_idx))
            row_idx += 1

    for dim, block_rows, eq_row, factor in soc_blocks:
        cones.append(("soc", dim))
        z_start = row_idx
        for entries, rhs in block_rows:
            for col, val in entries:
                A_triplets.append((row_idx, col, val))
            b_list.append(rhs)
            row_idx += 1
        eq_dual_map.append((eq_row, "soc", factor, z_start, row_idx))

    return ConicSpec(
        n_orig=n,
        n_eff=n_eff,
        orig_to_eff=orig_to_eff,
        eff_to_orig=eff_to_orig,
        obj_eq_row=obj_eq_row,
        obj_eq_az=obj_eq_az,
        obj_eq_poly=obj_eq_poly,
        obj_shift=obj_shift,
        P_triplets=P_triplets,
        q=q,
        A_rows_count=row_idx,
        A_triplets=A_triplets,
        b=b_list,
        cones=cones,
        eq_dual_map=eq_dual_map,
        bound_dual_map=bound_dual_map,
    )


def _spec_to_scipy(spec: ConicSpec) -> tuple[Any, Any, Any, Any]:
    """Convert a pure-Python ConicSpec into (P_triu_csc, q_np, A_csc, b_np)."""
    import numpy as np  # type: ignore
    from scipy import sparse  # type: ignore

    p_r = [r for r, _, _ in spec.P_triplets]
    p_c = [c for _, c, _ in spec.P_triplets]
    p_v = [v for _, _, v in spec.P_triplets]
    P_csc = sparse.csc_matrix((p_v, (p_r, p_c)), shape=(spec.n_eff, spec.n_eff), dtype=np.float64)
    P_triu = sparse.triu(P_csc, format="csc")

    a_r = [r for r, _, _ in spec.A_triplets]
    a_c = [c for _, c, _ in spec.A_triplets]
    a_v = [v for _, _, v in spec.A_triplets]
    A_csc = sparse.csc_matrix((a_v, (a_r, a_c)), shape=(spec.A_rows_count, spec.n_eff), dtype=np.float64)

    q_vec = np.array(spec.q, dtype=np.float64)
    b_vec = np.array(spec.b, dtype=np.float64)
    return P_triu, q_vec, A_csc, b_vec


def _build_clarabel_cones(clarabel_mod: Any, cones: Sequence[tuple[str, int]]) -> list[Any]:
    out = []
    for kind, dim in cones:
        if kind == "zero":
            out.append(clarabel_mod.ZeroConeT(dim))
        elif kind == "nonneg":
            out.append(clarabel_mod.NonnegativeConeT(dim))
        elif kind == "soc":
            out.append(clarabel_mod.SecondOrderConeT(dim))
        else:
            raise SolverError(f"Unknown Clarabel cone type {kind!r}")
    return out


def _configure_clarabel_settings(clarabel_mod: Any, problem: OptimizationProblem) -> Any:
    settings = clarabel_mod.DefaultSettings()
    settings.verbose = False
    settings.tol_gap_abs = 1e-10
    settings.tol_gap_rel = 1e-10
    settings.tol_feas = 1e-10
    if hasattr(settings, "tol_infeas_abs"):
        settings.tol_infeas_abs = 1e-10
    if hasattr(settings, "tol_infeas_rel"):
        settings.tol_infeas_rel = 1e-10

    opts = problem.options or {}
    if "reslim" in opts and opts["reslim"] is not None:
        settings.time_limit = max(0.0, float(opts["reslim"]))  # type: ignore[arg-type]
    if "iterlim" in opts and opts["iterlim"] is not None:
        iterlim = int(opts["iterlim"])  # type: ignore[arg-type]
        if iterlim > 0:
            settings.max_iter = min(iterlim, 2**31 - 1)
    return settings


def _eval_equation_level(eq: EquationIR, primal: list[float]) -> float:
    if eq.is_linear and eq.nl_node is None and eq.nl_eval is None:
        return _eval_eq_level(eq, primal)
    try:
        return float(eq.eval_residual(primal)[0]) + float(eq.rhs)
    except (EvaluationError, ArithmeticError, ValueError):
        return math.nan


def _reconstruct_primal(
    problem: OptimizationProblem,
    spec: ConicSpec,
    raw_x: Any,
) -> list[float]:
    """Map Clarabel effective primal vector x back into the full OpenGAMS variable space."""
    if raw_x is None or len(raw_x) != spec.n_eff:
        return []
    try:
        x_eff = [float(v) for v in raw_x]
    except (TypeError, ValueError):
        return []
    if not all(math.isfinite(v) for v in x_eff):
        return []
    primal = [0.0] * spec.n_orig
    for eff_idx, orig_col in enumerate(spec.eff_to_orig):
        primal[orig_col] = _clean_zero(x_eff[eff_idx])
    if spec.obj_eq_row is not None and spec.obj_eq_poly is not None:
        primal[problem.objective_col] = 0.0
        rest_val = spec.obj_eq_poly.eval_float(primal)
        obj_val = -rest_val / spec.obj_eq_az
        if not math.isfinite(obj_val):
            return []
        primal[problem.objective_col] = _clean_zero(obj_val)
    elif spec.obj_shift != 0.0:
        primal[problem.objective_col] += spec.obj_shift
        if not math.isfinite(primal[problem.objective_col]):
            return []
    return primal


def _almost_solved_within_tol(
    problem: OptimizationProblem,
    solution: Any,
) -> tuple[bool, str]:
    """Verify Clarabel's primal-dual objective gap on AlmostSolved against optCa/optCr and conservative defaults."""
    raw_pobj = getattr(solution, "obj_val", None)
    raw_dobj = getattr(solution, "obj_val_dual", None)
    if raw_pobj is None or raw_dobj is None:
        return False, "missing primal/dual objective values on AlmostSolved"
    try:
        pobj = float(raw_pobj)
        dobj = float(raw_dobj)
    except (TypeError, ValueError):
        return False, "invalid primal/dual objective values on AlmostSolved"
    if not (math.isfinite(pobj) and math.isfinite(dobj)):
        return False, "non-finite primal/dual objective values on AlmostSolved"
    opts = problem.options or {}
    optca = max(0.0, float(opts["optca"])) if opts.get("optca") is not None else 1e-9
    optcr = max(0.0, float(opts["optcr"])) if opts.get("optcr") is not None else 1e-6
    eff_abs = min(optca, 1e-6)
    eff_rel = min(optcr, 1e-6)
    gap = abs(pobj - dobj)
    allowed = max(eff_abs, eff_rel * max(1.0, abs(pobj), abs(dobj)))
    if gap <= allowed:
        return True, f"primal-dual gap={gap:.3e} within tolerance"
    return False, f"AlmostSolved primal-dual gap={gap:.3e} exceeds tolerance {allowed:.3e}"


def _verify_qcp_dual_infeasible(
    problem: OptimizationProblem,
    spec: ConicSpec,
    result: SolveResult,
    feas_sol: Any,
) -> SolveResult:
    """Verify Clarabel's auxiliary feasibility check before certifying QCP UNBOUNDED."""
    feas_status = str(getattr(feas_sol, "status", "")).split(".")[-1]
    if feas_status == "PrimalInfeasible":
        result.model_status = ModelStatus.INFEASIBLE
        result.message += "; confirmed primal infeasible"
        return result
    if feas_status not in ("Solved", "AlmostSolved"):
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += f"; primal feasibility check returned {feas_status}"
        return result
    feas_primal = _reconstruct_primal(problem, spec, getattr(feas_sol, "x", None))
    if not feas_primal:
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += "; primal feasibility check returned no finite point"
        return result
    is_feas, max_viol, feas_msg = verify_primal_feasibility(
        problem,
        feas_primal,
        feas_tol=1e-6,
        check_integrality=False,
    )
    if not is_feas:
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += (
            f"; primal feasibility check point failed verification "
            f"(max violation={max_viol:.3e}): {feas_msg}"
        )
        return result
    if rows := misjudged_rows(problem, feas_primal):
        result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
        result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        result.message += (
            f"; {', '.join(rows[:5])}: constants cancel or are rounded away at feasibility point, "
            "so Clarabel could not verify unboundedness"
        )
        return result
    return result


def _interpret_clarabel_result(
    problem: OptimizationProblem,
    spec: ConicSpec,
    solution: Any,
    elapsed: float,
    solver_name: str,
) -> SolveResult:
    """Translate Clarabel solution (status, x, z, iterations) into OpenGAMS SolveResult."""
    status_name = str(getattr(solution, "status", "")).split(".")[-1]
    iterations = int(getattr(solution, "iterations", 0) or 0)
    is_lp = problem.problem_type in (ProblemType.LP, ProblemType.RMIP)

    raw_x = getattr(solution, "x", None)
    raw_z = getattr(solution, "z", None)

    solve_status = SolveStatus.NORMAL_COMPLETION
    extra_msg = ""
    if status_name == "Solved":
        mstat = ModelStatus.OPTIMAL
    elif status_name == "AlmostSolved":
        if is_lp:
            mstat = ModelStatus.OPTIMAL
        else:
            ok_gap, gap_note = _almost_solved_within_tol(problem, solution)
            if ok_gap:
                mstat = ModelStatus.LOCALLY_OPTIMAL
                extra_msg = f"; {gap_note}"
            else:
                solve_status = SolveStatus.TERMINATED_BY_SOLVER
                mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
                extra_msg = f"; {gap_note}"
    elif status_name == "PrimalInfeasible":
        mstat = ModelStatus.INFEASIBLE
    elif status_name == "AlmostPrimalInfeasible":
        mstat = ModelStatus.INFEASIBLE if is_lp else ModelStatus.INTERMEDIATE_NONOPTIMAL
        if not is_lp:
            solve_status = SolveStatus.TERMINATED_BY_SOLVER
    elif status_name == "DualInfeasible":
        mstat = ModelStatus.UNBOUNDED
    elif status_name == "AlmostDualInfeasible":
        mstat = ModelStatus.UNBOUNDED if is_lp else ModelStatus.INTERMEDIATE_NONOPTIMAL
        if not is_lp:
            solve_status = SolveStatus.TERMINATED_BY_SOLVER
    elif status_name == "MaxIterations":
        solve_status = SolveStatus.ITERATION_INTERRUPT
        mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if raw_x is not None else ModelStatus.NO_SOLUTION
    elif status_name == "MaxTime":
        solve_status = SolveStatus.RESOURCE_INTERRUPT
        mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if raw_x is not None else ModelStatus.NO_SOLUTION
    else:
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.ERROR_UNKNOWN

    primal: list[float] = []
    if mstat in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTERMEDIATE_NONOPTIMAL):
        primal = _reconstruct_primal(problem, spec, raw_x)

    if not primal and mstat in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL):
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.NO_SOLUTION

    eq_levels = [_eval_equation_level(eq, primal) for eq in problem.equations] if primal else []
    obj_val = primal[problem.objective_col] if primal else None

    duals: list[float] = []
    reduced_costs: list[float] = []
    if mstat in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL) and raw_z is not None and len(raw_z) == spec.A_rows_count:
        z_vec = [float(v) for v in raw_z]
        if all(math.isfinite(v) for v in z_vec):
            duals = [0.0] * problem.num_eqs
            if spec.obj_eq_row is not None:
                duals[spec.obj_eq_row] = _clean_zero(1.0 / spec.obj_eq_az, 1e-11)
            for eq_row, kind, factor, z_start, z_end in spec.eq_dual_map:
                if kind == "linear":
                    val = factor * z_vec[z_start]
                    if math.isfinite(val):
                        duals[eq_row] = _clean_zero(val, 1e-11)
                elif kind == "soc" and z_end - z_start >= 2:
                    val = factor * (z_vec[z_start] + z_vec[z_start + 1])
                    if math.isfinite(val):
                        duals[eq_row] = _clean_zero(val, 1e-11)

            reduced_costs = [0.0] * spec.n_orig
            for orig_col, factor, z_idx in spec.bound_dual_map:
                reduced_costs[orig_col] += factor * z_vec[z_idx]
            reduced_costs = [_clean_zero(v, 1e-10) for v in reduced_costs]

    return SolveResult(
        solver_name=solver_name,
        solve_status=solve_status,
        model_status=mstat,
        objective_value=obj_val,
        primal=primal,
        reduced_costs=reduced_costs,
        equation_levels=eq_levels,
        duals=duals,
        iterations=iterations,
        solve_time=elapsed,
        message=f"Clarabel status: {status_name}{extra_msg}",
    )


class ClarabelSolver(SolverBackend):
    name = "clarabel"
    description = "Clarabel conic interior-point solver for LP, RMIP, and convex QCP (optional: pip install opengams[clarabel])"
    supported_types = (ProblemType.LP, ProblemType.RMIP, ProblemType.QCP)
    is_builtin = False

    def __init__(self, prove: bool = True) -> None:
        self.prove = prove

    def is_available(self) -> bool:
        return all(importlib.util.find_spec(mod) is not None for mod in ("clarabel", "scipy", "numpy"))

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("clarabel/scipy is not installed (pip install 'opengams[clarabel]')")
        if problem.problem_type in (ProblemType.LP, ProblemType.RMIP):
            result = self._solve_raw(problem)
            if self.prove:
                result = confirm(problem, result, self._solve_raw)
            return self._apply_misjudged_gate(problem, result)
        return without_large_offsets(problem, self._solve_qcp_gated)

    def _solve_qcp_gated(self, problem: OptimizationProblem) -> SolveResult:
        result = self._solve_raw(problem)
        if result.model_status in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL):
            is_feas, max_viol, feas_msg = verify_primal_feasibility(
                problem,
                result.primal,
                feas_tol=1e-6,
                check_integrality=False,
            )
            if not is_feas:
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                result.message += f"; primal feasibility gate failed (max violation={max_viol:.3e}): {feas_msg}"
        return self._apply_misjudged_gate(problem, result)

    @staticmethod
    def _apply_misjudged_gate(problem: OptimizationProblem, result: SolveResult) -> SolveResult:
        if result.model_status in _DEFINITE_STATUSES and (rows := misjudged_rows(problem, result.primal)):
            result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.message += (
                f"; {', '.join(rows[:5])}: constants cancel or are rounded away, so Clarabel did not see the "
                "equation as written: scale the model, or give its variables bounds"
            )
        return result

    def _solve_raw(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("clarabel/scipy is not installed (pip install 'opengams[clarabel]')")
        import clarabel  # type: ignore
        import numpy as np  # type: ignore
        from scipy import sparse  # type: ignore

        t0 = time.perf_counter()
        spec = build_conic_spec(problem)
        if spec.infeasible_msg is not None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.INFEASIBLE,
                solve_time=time.perf_counter() - t0,
                message=spec.infeasible_msg,
            )

        if spec.n_eff == 0:
            primal = [0.0] * spec.n_orig
            if spec.obj_eq_row is not None and spec.obj_eq_poly is not None:
                primal[problem.objective_col] = _clean_zero(-float(spec.obj_eq_poly.const) / spec.obj_eq_az)
            duals = [0.0] * problem.num_eqs
            if spec.obj_eq_row is not None:
                duals[spec.obj_eq_row] = _clean_zero(1.0 / spec.obj_eq_az, 1e-11)
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.OPTIMAL,
                objective_value=primal[problem.objective_col],
                primal=primal,
                reduced_costs=[0.0] * spec.n_orig,
                equation_levels=[_eval_equation_level(eq, primal) for eq in problem.equations],
                duals=duals,
                solve_time=time.perf_counter() - t0,
                message="Clarabel status: Solved (constant objective)",
            )

        P_triu, q_vec, A_csc, b_vec = _spec_to_scipy(spec)
        cones = _build_clarabel_cones(clarabel, spec.cones)
        settings = _configure_clarabel_settings(clarabel, problem)
        try:
            solver = clarabel.DefaultSolver(P_triu, q_vec, A_csc, b_vec, cones, settings)
            solution = solver.solve()
        except Exception as exc:
            raise SolverError(f"Clarabel optimization failed: {exc}") from exc

        result = _interpret_clarabel_result(
            problem=problem,
            spec=spec,
            solution=solution,
            elapsed=time.perf_counter() - t0,
            solver_name=self.name,
        )

        # For QCP, DualInfeasible only proves dual infeasibility, not primal feasibility.
        if problem.problem_type == ProblemType.QCP and result.model_status == ModelStatus.UNBOUNDED:
            try:
                zero_P = sparse.csc_matrix((spec.n_eff, spec.n_eff), dtype=np.float64)
                zero_q = np.zeros(spec.n_eff, dtype=np.float64)
                feas_solver = clarabel.DefaultSolver(zero_P, zero_q, A_csc, b_vec, cones, settings)
                feas_sol = feas_solver.solve()
                result = _verify_qcp_dual_infeasible(problem, spec, result, feas_sol)
            except Exception:
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        return result
