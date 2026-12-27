"""Compiled sparse evaluator (values, exact Jacobian, exact Lagrangian Hessian) for nonlinear problems.

All constraint expression graphs are flattened once into a single tape of integer-indexed nodes, grouped
by depth and opcode so that every callback is a short sequence of numpy array operations.

Requires numpy, which every solver that uses this module already depends on.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Callable, Optional

import numpy as np

from opengams.errors import EvaluationError
from opengams.ir import EqSense, ObjSense, OptimizationProblem
from opengams.lang.ad import (
    NLBinOp,
    NLConst,
    NLNode,
    NLSmoothMin,
    NLSmoothUnary,
    NLUnaryOp,
    NLVar,
    digamma,
    trigamma,
)

LN2 = np.log(2.0)
LN10 = np.log(10.0)


# ---------------------------------------------------------------------------
# Opcode kernels: value, first partials, second partials
# ---------------------------------------------------------------------------


def _sigmoid(v: Any, p: Any) -> Any:
    e = np.exp(-np.abs(v))
    return np.where(v >= 0.0, 1.0, e) / (1.0 + e)


def _sigmoid_d1(v: Any, f: Any, p: Any) -> Any:
    e = np.exp(-np.abs(v))
    return e / (1.0 + e) ** 2


def _powc_d1(v: Any, f: Any, p: Any) -> Any:
    return np.where(p == 0.0, 0.0, p * np.power(v, p - 1.0))


def _powc_d2(v: Any, f: Any, p: Any) -> Any:
    coef = p * (p - 1.0)
    return np.where(coef == 0.0, 0.0, coef * np.power(v, p - 2.0))


def _entropy(v: Any, p: Any) -> Any:
    return np.where(v == 0.0, 0.0, -v * np.log(v))


def _signpow_d1(v: Any, f: Any, p: Any) -> Any:
    return p * np.power(np.abs(v), p - 1.0)


def _signpow_d2(v: Any, f: Any, p: Any) -> Any:
    coef = p * (p - 1.0)
    return np.where(coef == 0.0, 0.0, coef * np.sign(v) * np.power(np.abs(v), p - 2.0))


_errorf = np.vectorize(lambda v: 0.5 * math.erfc(-v / math.sqrt(2.0)), otypes=[float])


def _errorf_d1(v: Any, f: Any, p: Any) -> Any:
    return np.exp(-0.5 * v * v) / math.sqrt(2.0 * math.pi)


def _tan_d1(v: Any, f: Any, p: Any) -> Any:
    # Match the scalar derivative's pole guard.
    return np.where(np.abs(np.cos(v)) <= 1e-15, np.nan, 1.0 + f * f)


def _sllog10(v: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, np.log10(np.where(v >= s, v, 1.0)), np.where(v < s, np.log10(s) + t / LN10, np.nan))


def _sllog10_d1(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, 1.0 / LN10 / v, np.where(v < s, 1.0 / LN10 / s, np.nan))


def _sllog10_d2(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, -(1.0 / v) / (LN10 * v), np.where(v < s, 0.0, np.nan))


def _sqlog10(v: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, np.log10(np.where(v >= s, v, 1.0)), np.where(v < s, np.log10(s) + (t - 0.5 * t * t) / LN10, np.nan))


def _sqlog10_d1(v: Any, f: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, 1.0 / LN10 / v, np.where(v < s, (1.0 - t) / LN10 / s, np.nan))


def _sqlog10_d2(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, -(1.0 / v) / (LN10 * v), np.where(v < s, -(1.0 / s) / LN10 / s, np.nan))


def _slrec(v: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, 1.0 / v, np.where(v < s, (1.0 - t) / s, np.nan))


def _slrec_d1(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, -(1.0 / v) / v, np.where(v < s, -(1.0 / s) / s, np.nan))


def _slrec_d2(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, ((2.0 / v) / v) / v, np.where(v < s, 0.0, np.nan))


def _sqrec(v: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, 1.0 / v, np.where(v < s, (1.0 - t + t * t) / s, np.nan))


def _sqrec_d1(v: Any, f: Any, s: Any) -> Any:
    t = (v - s) / s
    return np.where(v >= s, -(1.0 / v) / v, np.where(v < s, ((-1.0 + 2.0 * t) / s) / s, np.nan))


def _sqrec_d2(v: Any, f: Any, s: Any) -> Any:
    return np.where(v >= s, ((2.0 / v) / v) / v, np.where(v < s, ((2.0 / s) / s) / s, np.nan))


def _gamma_scalar(x: float) -> float:
    if not math.isfinite(x) or (x <= 0.0 and x == math.floor(x)):
        return math.nan
    try:
        return math.gamma(x)
    except (ValueError, OverflowError):
        return math.nan


def _gamma_d1_scalar(x: float, fx: float) -> float:
    if not (math.isfinite(x) and math.isfinite(fx)):
        return math.nan
    try:
        res = fx * digamma(x)
        return res if math.isfinite(res) else math.nan
    except EvaluationError:
        return math.nan


def _gamma_d2_scalar(x: float, fx: float) -> float:
    if not (math.isfinite(x) and math.isfinite(fx)):
        return math.nan
    try:
        p = digamma(x)
        q = trigamma(x)
        res = fx * (p * p + q)
        return res if math.isfinite(res) else math.nan
    except EvaluationError:
        return math.nan


def _loggamma_scalar(x: float) -> float:
    if not (x > 0.0 and math.isfinite(x)):
        return math.nan
    try:
        return math.lgamma(x)
    except (ValueError, OverflowError):
        return math.nan


def _loggamma_d1_scalar(x: float) -> float:
    if not (x > 0.0 and math.isfinite(x)):
        return math.nan
    try:
        return digamma(x)
    except EvaluationError:
        return math.nan


def _loggamma_d2_scalar(x: float) -> float:
    if not (x > 0.0 and math.isfinite(x)):
        return math.nan
    try:
        return trigamma(x)
    except EvaluationError:
        return math.nan


def _gamma(v: Any, p: Any) -> Any:
    return np.fromiter((_gamma_scalar(float(x)) for x in v), dtype=float, count=len(v))


def _gamma_d1(v: Any, f: Any, p: Any) -> Any:
    return np.fromiter((_gamma_d1_scalar(float(x), float(fv)) for x, fv in zip(v, f)), dtype=float, count=len(v))


def _gamma_d2(v: Any, f: Any, p: Any) -> Any:
    return np.fromiter((_gamma_d2_scalar(float(x), float(fv)) for x, fv in zip(v, f)), dtype=float, count=len(v))


def _loggamma(v: Any, p: Any) -> Any:
    return np.fromiter((_loggamma_scalar(float(x)) for x in v), dtype=float, count=len(v))


def _loggamma_d1(v: Any, f: Any, p: Any) -> Any:
    return np.fromiter((_loggamma_d1_scalar(float(x)) for x in v), dtype=float, count=len(v))


def _loggamma_d2(v: Any, f: Any, p: Any) -> Any:
    return np.fromiter((_loggamma_d2_scalar(float(x)) for x in v), dtype=float, count=len(v))


# op -> (f(v, p), f'(v, f, p), f''(v, f, p) or None when identically zero); p is the opcode parameter
UNARY: dict[str, tuple[Callable, Callable, Optional[Callable]]] = {
    "exp": (lambda v, p: np.exp(v), lambda v, f, p: f, lambda v, f, p: f),
    "log": (lambda v, p: np.log(v), lambda v, f, p: 1.0 / v, lambda v, f, p: -1.0 / v / v),
    "log10": (lambda v, p: np.log10(v), lambda v, f, p: 1.0 / LN10 / v, lambda v, f, p: -1.0 / LN10 / v / v),
    "log2": (lambda v, p: np.log2(v), lambda v, f, p: 1.0 / LN2 / v, lambda v, f, p: -1.0 / LN2 / v / v),
    "sqrt": (lambda v, p: np.sqrt(v), lambda v, f, p: 0.5 / f, lambda v, f, p: -0.25 / f / v),
    "sqr": (lambda v, p: v * v, lambda v, f, p: 2.0 * v, lambda v, f, p: np.full_like(v, 2.0)),
    "abs": (lambda v, p: np.abs(v), lambda v, f, p: np.where(v >= 0.0, 1.0, -1.0), None),
    "sin": (lambda v, p: np.sin(v), lambda v, f, p: np.cos(v), lambda v, f, p: -f),
    "cos": (lambda v, p: np.cos(v), lambda v, f, p: -np.sin(v), lambda v, f, p: -f),
    "tan": (lambda v, p: np.tan(v), _tan_d1, lambda v, f, p: 2.0 * f * _tan_d1(v, f, p)),
    "arctan": (
        lambda v, p: np.arctan(v),
        lambda v, f, p: np.where(np.abs(v) > 1e154, 1.0 / v / v, 1.0 / (1.0 + v * v)),
        lambda v, f, p: -2.0 * (v / (1.0 + v * v)) / (1.0 + v * v),
    ),
    "arcsin": (
        lambda v, p: np.arcsin(v),
        lambda v, f, p: (1.0 - v * v) ** -0.5,
        lambda v, f, p: v * (1.0 - v * v) ** -1.5,
    ),
    "arccos": (
        lambda v, p: np.arccos(v),
        lambda v, f, p: -((1.0 - v * v) ** -0.5),
        lambda v, f, p: -v * (1.0 - v * v) ** -1.5,
    ),
    "sigmoid": (_sigmoid, _sigmoid_d1, lambda v, f, p: _sigmoid_d1(v, f, p) * -np.tanh(0.5 * v)),
    "sinh": (lambda v, p: np.sinh(v), lambda v, f, p: np.cosh(v), lambda v, f, p: f),
    "cosh": (lambda v, p: np.cosh(v), lambda v, f, p: np.sinh(v), lambda v, f, p: f),
    "tanh": (lambda v, p: np.tanh(v), lambda v, f, p: 4 * _sigmoid_d1(2 * v, f, p), lambda v, f, p: -8 * f * _sigmoid_d1(2 * v, f, p)),
    "errorf": (lambda v, p: _errorf(v), _errorf_d1, lambda v, f, p: -v * _errorf_d1(v, f, p)),
    "entropy": (_entropy, lambda v, f, p: -1.0 - np.log(v), lambda v, f, p: -1.0 / v),
    "gamma": (_gamma, _gamma_d1, _gamma_d2),
    "loggamma": (_loggamma, _loggamma_d1, _loggamma_d2),
    "sllog10": (_sllog10, _sllog10_d1, _sllog10_d2),
    "sqlog10": (_sqlog10, _sqlog10_d1, _sqlog10_d2),
    "slrec": (_slrec, _slrec_d1, _slrec_d2),
    "sqrec": (_sqrec, _sqrec_d1, _sqrec_d2),
    "signpowc": (lambda v, p: np.sign(v) * np.power(np.abs(v), p), _signpow_d1, _signpow_d2),  # signpower(v, p)
    "powc": (lambda v, p: np.power(v, p), _powc_d1, _powc_d2),  # v ** p with constant p
}


def _pow_d1(a: Any, b: Any, f: Any, p: Any) -> tuple:
    return b * np.power(a, b - 1.0), f * np.log(a)


def _pow_d2(a: Any, b: Any, f: Any, p: Any) -> tuple:
    la = np.log(a)
    return b * (b - 1.0) * np.power(a, b - 2.0), np.power(a, b - 1.0) * (1.0 + b * la), f * la * la


def _smooth_z(a: Any, b: Any, mu: Any) -> tuple:
    t = a - b
    inside = np.abs(t) < mu
    return inside, np.where(inside, t / mu, np.sign(t))


def _smooth_kernels(h: Callable, dh: Callable, d2h: Callable) -> tuple:
    """Kernels for (a + b - mu * h(z)) / 2 with z = (a - b) / mu; plain min(a, b) once |z| >= 1."""

    def value(a: Any, b: Any, mu: Any) -> Any:
        inside, z = _smooth_z(a, b, mu)
        return np.where(inside, 0.5 * a + 0.5 * b - 0.5 * mu * h(z), np.minimum(a, b))

    def first(a: Any, b: Any, f: Any, mu: Any) -> tuple:
        s = dh(_smooth_z(a, b, mu)[1])
        return 0.5 * (1.0 - s), 0.5 * (1.0 + s)

    def second(a: Any, b: Any, f: Any, mu: Any) -> tuple:
        inside, z = _smooth_z(a, b, mu)
        c = np.where(inside, 0.5 * d2h(z) / mu, 0.0)
        return -c, c, -c

    return value, first, second


def _arctan2(a: Any, b: Any, p: Any) -> Any:
    return np.where((a == 0.0) & (b == 0.0), np.nan, np.arctan2(a + 0.0, b + 0.0))


def _arctan2_d1(a: Any, b: Any, f: Any, p: Any) -> tuple:
    m = np.maximum(np.abs(a), np.abs(b))
    u = b / m
    v = a / m
    s = u * u + v * v
    return (u / s) / m, (-v / s) / m


def _arctan2_d2(a: Any, b: Any, f: Any, p: Any) -> tuple:
    m = np.maximum(np.abs(a), np.abs(b))
    u = b / m
    v = a / m
    s2 = (u * u + v * v) ** 2
    inv_m = 1.0 / m
    f_yy = ((-2.0 * u * v / s2) * inv_m) * inv_m
    f_yx = (((v * v - u * u) / s2) * inv_m) * inv_m
    return f_yy, f_yx, -f_yy


def _binomial_val(a: Any, b: Any, p: Any) -> Any:
    out = np.empty(len(a), dtype=float)
    for i, (n, k) in enumerate(zip(a, b)):
        nf, kf = float(n), float(k)
        if not (math.isfinite(nf) and math.isfinite(kf) and nf > -1.0 and -1.0 < kf < nf + 1.0):
            out[i] = math.nan
        elif nf == math.floor(nf) and kf == math.floor(kf) and nf <= 1000.0:
            out[i] = float(math.comb(int(nf), int(kf)))
        else:
            try:
                res = math.exp(math.lgamma(nf + 1.0) - math.lgamma(kf + 1.0) - math.lgamma(nf - kf + 1.0))
                out[i] = res if math.isfinite(res) else math.nan
            except OverflowError:
                out[i] = math.nan
    return out


def _binomial_d1(a: Any, b: Any, f: Any, p: Any) -> tuple:
    dn = np.empty(len(a), dtype=float)
    dk = np.empty(len(a), dtype=float)
    for i, (n, k, fv) in enumerate(zip(a, b, f)):
        nf, kf, ff = float(n), float(k), float(fv)
        if not (math.isfinite(nf) and math.isfinite(kf) and math.isfinite(ff) and nf > -1.0 and -1.0 < kf < nf + 1.0):
            dn[i] = dk[i] = math.nan
        else:
            try:
                pn = digamma(nf + 1.0)
                pk = digamma(kf + 1.0)
                pd = digamma(nf - kf + 1.0)
                dn[i] = ff * (pn - pd)
                dk[i] = ff * (pd - pk)
            except EvaluationError:
                dn[i] = dk[i] = math.nan
    return dn, dk


def _binomial_d2(a: Any, b: Any, f: Any, p: Any) -> tuple:
    dnn = np.empty(len(a), dtype=float)
    dnk = np.empty(len(a), dtype=float)
    dkk = np.empty(len(a), dtype=float)
    for i, (n, k, fv) in enumerate(zip(a, b, f)):
        nf, kf, ff = float(n), float(k), float(fv)
        if not (math.isfinite(nf) and math.isfinite(kf) and math.isfinite(ff) and nf > -1.0 and -1.0 < kf < nf + 1.0):
            dnn[i] = dnk[i] = dkk[i] = math.nan
        else:
            try:
                pn = digamma(nf + 1.0)
                pk = digamma(kf + 1.0)
                pd = digamma(nf - kf + 1.0)
                qn = trigamma(nf + 1.0)
                qk = trigamma(kf + 1.0)
                qd = trigamma(nf - kf + 1.0)
                ln = pn - pd
                lk = pd - pk
                dnn[i] = ff * (ln * ln + qn - qd)
                dnk[i] = ff * (ln * lk + qd)
                dkk[i] = ff * (lk * lk - qk - qd)
            except EvaluationError:
                dnn[i] = dnk[i] = dkk[i] = math.nan
    return dnn, dnk, dkk


# op -> (f(a, b, p), (f_a, f_b)(a, b, f, p), (f_aa, f_ab, f_bb)(a, b, f, p) or None when identically zero).
# A None entry in the second-partial tuple marks a structural zero.
BINARY: dict[str, tuple[Callable, Callable, Optional[Callable]]] = {
    "*": (lambda a, b, p: a * b, lambda a, b, f, p: (b, a), lambda a, b, f, p: (None, np.ones_like(a), None)),
    "/": (
        lambda a, b, p: a / b,
        lambda a, b, f, p: (1.0 / b, -f / b),
        lambda a, b, f, p: (None, -1.0 / b / b, 2.0 * f / b / b),
    ),
    "**": (lambda a, b, p: np.power(a, b), _pow_d1, _pow_d2),
    "arctan2": (_arctan2, _arctan2_d1, _arctan2_d2),
    "binomial": (_binomial_val, _binomial_d1, _binomial_d2),
    "min": (
        lambda a, b, p: np.minimum(a, b),
        lambda a, b, f, p: (np.where(a <= b, 1.0, 0.0), np.where(a <= b, 0.0, 1.0)),
        None,
    ),
    "max": (
        lambda a, b, p: np.maximum(a, b),
        lambda a, b, f, p: (np.where(a >= b, 1.0, 0.0), np.where(a >= b, 0.0, 1.0)),
        None,
    ),
    "ncpvupow": _smooth_kernels(
        lambda z: (3.0 + z * z * (6.0 - z * z)) / 8.0,
        lambda z: 0.5 * z * (3.0 - z * z),
        lambda z: 1.5 * (1.0 - z * z),
    ),
    "ncpvusin": _smooth_kernels(
        lambda z: 1.0 - 2.0 / np.pi * np.cos(0.5 * np.pi * z),
        lambda z: np.sin(0.5 * np.pi * z),
        lambda z: 0.5 * np.pi * np.cos(0.5 * np.pi * z),
    ),
}

# Structurally nonzero second partials (aa, ab, bb) per binary opcode
_SECOND = {
    "*": (1,), "/": (1, 2), "**": (0, 1, 2), "min": (), "max": (),
    "ncpvupow": (0, 1, 2), "ncpvusin": (0, 1, 2), "arctan2": (0, 1, 2), "binomial": (0, 1, 2),
}


def _ints(seq: Any) -> Any:
    return np.asarray(seq, dtype=np.int64)


def _group_starts(sorted_keys: Any) -> Any:
    """Start offsets of runs of equal keys (for np.add.reduceat)."""
    return np.flatnonzero(np.r_[True, sorted_keys[1:] != sorted_keys[:-1]]) if len(sorted_keys) else _ints([])


def _linear_parts(node: NLNode) -> Optional[list[tuple[NLNode, float]]]:
    """Return [(child, factor)] when node is a constant-coefficient combination of its children, else None."""
    if isinstance(node, NLUnaryOp):
        if node.op in ("+", "-"):
            return [(node.arg, 1.0 if node.op == "+" else -1.0)]
    elif isinstance(node, NLBinOp):
        left, right = node.left, node.right
        if node.op in ("+", "-"):
            return [(left, 1.0), (right, 1.0 if node.op == "+" else -1.0)]
        if node.op == "*":
            if isinstance(left, NLConst):
                return [(right, left.value)]
            if isinstance(right, NLConst):
                return [(left, right.value)]
        # Reciprocal of a subnormal overflows; leave such divisions to the "/" kernel
        if node.op == "/" and isinstance(right, NLConst) and abs(right.value) > 1e-300:
            return [(left, 1.0 / right.value)]
    return None


class CompiledNLSystem:
    """Residuals `lhs - rhs` of all non-=n= rows of a problem, with exact sparse first and second derivatives.

    Attributes:
        rows: the EquationIR of each compiled constraint, in constraint order.
        jac_rows, jac_cols: COO structure of `jacobian(x)`.
        hess_rows, hess_cols: COO structure of `hessian(x, lam)` (lower triangle, row >= col).

    Non-finite values of ``constraints`` mark points outside the domain. ``jacobian`` and ``hessian`` raise an
    EvaluationError where a derivative does not exist, as the scalar graphs do; ``raw_jacobian`` and
    ``raw_hessian``, for solvers that test their input, return NaN or infinity there.
    """

    def __init__(self, problem: OptimizationProblem) -> None:
        self.n = problem.num_vars
        self.rows = [eq for eq in problem.equations if eq.sense != EqSense.FREE]
        self.m = len(self.rows)
        self.obj_col = problem.objective_col  # -1: constant zero objective (CNS)
        self.obj_sign = 1.0 if problem.sense == ObjSense.MIN else -1.0

        # Tape under construction. Nodes 0..n-1 are the variables.
        self._level: list[int] = [0] * self.n
        self._const: list[tuple[int, float]] = []
        self._sums: dict[int, tuple[float, dict[int, float]]] = {}
        self._ops: dict[int, tuple[str, int, int, float]] = {}  # node -> (opcode, a, b or -1, parameter)

        roots: list[int] = []
        memo: dict[int, int] = {}
        for eq in self.rows:
            if eq.nl_node is not None:
                roots.append(self._compile(eq.nl_node, memo))
            else:
                roots.append(self._add_sum(-eq.rhs, dict(eq.linear_coeffs)))
        self._roots = _ints(roots)
        self._schedule_values()
        self._schedule_derivatives()
        del self._level, self._const, self._sums, self._ops
        self._x: Any = None

    # ------------------------------------------------------------------
    # Compilation
    # ------------------------------------------------------------------

    def _new_node(self, level: int) -> int:
        self._level.append(level)
        return len(self._level) - 1

    def _add_sum(self, const: float, terms: dict[int, float]) -> int:
        node = self._new_node(1 + max((self._level[c] for c in terms), default=0))
        self._sums[node] = (const, terms)
        return node

    def _compile(self, root: NLNode, memo: dict[int, int]) -> int:
        """Append the expression graph below root to the tape and return its node index."""
        order: list[NLNode] = []
        parents: dict[int, int] = defaultdict(int)
        seen: set[int] = set()
        stack: list[tuple[NLNode, bool]] = [(root, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                order.append(node)
                continue
            if id(node) in seen or id(node) in memo:
                continue
            seen.add(id(node))
            stack.append((node, True))
            for child in node.children():
                parents[id(child)] += 1
                stack.append((child, False))

        # A linear node used once, by another linear node, is folded into that node's n-ary sum
        linear = {id(node): parts for node in order if (parts := _linear_parts(node)) is not None}
        inlined = {
            id(child)
            for parts in linear.values()
            for child, _ in parts
            if id(child) in linear and parents[id(child)] == 1
        }

        for node in order:
            nid = id(node)
            if nid in inlined:
                continue
            if nid in linear:
                const = 0.0
                terms: dict[int, float] = {}
                todo = list(linear[nid])
                while todo:
                    child, factor = todo.pop()
                    if isinstance(child, NLConst):
                        const += factor * child.value
                    elif id(child) in inlined:
                        todo.extend((sub, factor * f) for sub, f in linear[id(child)])
                    else:
                        idx = memo[id(child)]
                        terms[idx] = terms.get(idx, 0.0) + factor
                memo[nid] = self._add_sum(const, terms)
            elif isinstance(node, NLVar):
                memo[nid] = node.col
            elif isinstance(node, NLConst):
                memo[nid] = self._new_node(0)
                self._const.append((memo[nid], node.value))
            elif isinstance(node, NLSmoothUnary):
                memo[nid] = self._add_op(node.op, memo[id(node.arg)], -1, node.s)
            elif isinstance(node, NLUnaryOp):
                memo[nid] = self._add_op(node.op, memo[id(node.arg)], -1, 0.0)
            elif isinstance(node, NLBinOp):
                a, b = memo[id(node.left)], memo[id(node.right)]
                if node.op in ("**", "signpower") and isinstance(node.right, NLConst):
                    memo[nid] = self._add_op("powc" if node.op == "**" else "signpowc", a, -1, node.right.value)
                else:
                    memo[nid] = self._add_op(node.op, a, b, node.mu if isinstance(node, NLSmoothMin) else 0.0)
            else:
                raise TypeError(f"Cannot compile {type(node).__name__}")
        return memo[id(root)]

    def _add_op(self, op: str, a: int, b: int, param: float) -> int:
        node = self._new_node(1 + max(self._level[a], self._level[b] if b >= 0 else 0))
        self._ops[node] = (op, a, b, param)
        return node

    def _schedule_values(self) -> None:
        """Group nodes by level (and opcode) into index arrays for the forward sweep."""
        self._num_nodes = len(self._level)
        self._const_idx = _ints([i for i, _ in self._const])
        self._const_val = np.array([v for _, v in self._const], dtype=float)

        sums: dict[int, list[int]] = defaultdict(list)
        ops: dict[tuple[int, str], list[int]] = defaultdict(list)
        for node in self._sums:
            sums[self._level[node]].append(node)
        for node, (op, *_) in self._ops.items():
            ops[self._level[node], op].append(node)

        self._forward: list[tuple] = []  # ("sum", out, const, starts, child, coef) or (opcode, out, a, b, param)
        for lvl in range(1, max(self._level, default=0) + 1):
            # Constant-only sums have no terms to reduce, which np.add.reduceat cannot express
            empty = [n for n in sums[lvl] if not self._sums[n][1]]
            nodes = [n for n in sums[lvl] if self._sums[n][1]]
            if empty:
                consts = np.array([self._sums[n][0] for n in empty])
                self._const_idx = np.r_[self._const_idx, _ints(empty)]
                self._const_val = np.r_[self._const_val, consts]
            if nodes:
                sizes = [len(self._sums[n][1]) for n in nodes]
                self._forward.append((
                    "sum",
                    _ints(nodes),
                    np.array([self._sums[n][0] for n in nodes]),
                    np.cumsum([0] + sizes[:-1]),
                    _ints([c for n in nodes for c in self._sums[n][1]]),
                    np.array([v for n in nodes for v in self._sums[n][1].values()]),
                ))
            for (op_level, op), op_nodes in ops.items():
                if op_level == lvl:
                    _, a, b, param = zip(*(self._ops[n] for n in op_nodes))
                    self._forward.append((op, _ints(op_nodes), _ints(a), _ints(b), np.array(param)))

    def _schedule_derivatives(self) -> None:
        """Lay out sparse node gradients, Jacobian and Hessian slots, and the index lists that fill them.

        Every node owns one gradient slot per variable it depends on; slots 0..n-1 are the variables' own unit
        gradients. Edge partials live in one vector D: [f_a per node | f_b per node | sum coefficients].
        """
        size = self._num_nodes
        slots: list[dict[int, int]] = [{j: j} for j in range(self.n)] + [{} for _ in range(size - self.n)]
        n_slots = self.n
        coefs: list[float] = []
        grad_edges: dict[int, tuple[list, list, list]] = defaultdict(lambda: ([], [], []))  # target, factor, source
        adj_edges: dict[int, tuple[list, list, list]] = defaultdict(lambda: ([], [], []))  # parent, factor, child
        pair: tuple[list, ...] = ([], [], [], [], [], [])  # node, second-partial index, slots, row, col

        # Degrees above two (including non-polynomials) need the local curvature check.
        degree = [1] * self.n + [0] * (size - self.n)
        for node in range(self.n, size):  # children always precede parents
            if node in self._sums:
                edges = []
                for child, coef in self._sums[node][1].items():
                    degree[node] = max(degree[node], degree[child])
                    edges.append((child, 2 * size + len(coefs)))
                    coefs.append(coef)
            elif node in self._ops:
                op, a, b, param = self._ops[node]
                if op == "*":
                    degree[node] = min(3, degree[a] + degree[b])
                elif op == "sqr" or (op == "powc" and param == 2):
                    degree[node] = min(3, 2 * degree[a])
                else:
                    degree[node] = 3
                edges = [(a, node)] if b < 0 else [(a, node), (b, size + node)]
            else:
                continue
            mine = slots[node]
            target, factor, source = grad_edges[self._level[node]]
            for child, fac in edges:
                for col, src in slots[child].items():
                    if col not in mine:
                        mine[col] = n_slots
                        n_slots += 1
                    target.append(mine[col])
                    factor.append(fac)
                    source.append(src)
                if child >= self.n and slots[child]:
                    for lst, val in zip(adj_edges[self._level[node]], (node, fac, child)):
                        lst.append(val)

            if node in self._ops:
                if b < 0:
                    combos = [(0, a, a)] if UNARY[op][2] else []
                else:
                    combos = [((0, a, a), (1, a, b), (2, b, b))[k] for k in _SECOND[op]]
                for kind, u, v in combos:
                    for ci, si in slots[u].items():
                        for cj, sj in slots[v].items():
                            # Outer products G_u G_v^T, plus the transpose for mixed partials, lower triangle only
                            if kind != 1 and ci < cj:
                                continue
                            repeat = 2 if kind == 1 and ci == cj else 1
                            entry = (node, kind * size + node, si, sj, max(ci, cj), min(ci, cj))
                            for _ in range(repeat):
                                for lst, val in zip(pair, entry):
                                    lst.append(val)

        self._n_slots = n_slots
        self._coefs = np.array(coefs, dtype=float)
        self._grad_steps = []
        for lvl in sorted(grad_edges):
            target, factor, source = map(_ints, grad_edges[lvl])
            if len(target):
                perm = np.argsort(target, kind="stable")
                starts = _group_starts(target[perm])
                self._grad_steps.append((target[perm][starts], starts, factor[perm], source[perm]))
        self._adj_steps = [tuple(map(_ints, adj_edges[lvl])) for lvl in sorted(adj_edges, reverse=True)]

        self._quadratic = max(degree, default=0) <= 2
        self.jac_rows = _ints([i for i, r in enumerate(self._roots) for _ in slots[r]])
        self.jac_cols = _ints([c for r in self._roots for c in slots[r]])
        self._jac_slots = _ints([s for r in self._roots for s in slots[r].values()])

        *pair_idx, rows, cols = map(_ints, pair)
        self._pair_node, self._pair_d2, self._pair_s1, self._pair_s2 = pair_idx
        keys, self._pair_out = np.unique(rows * max(self.n, 1) + cols, return_inverse=True)
        self.hess_rows, self.hess_cols = np.divmod(keys, max(self.n, 1))

    def is_convex_quadratic(self, x: Any, lam: Any) -> bool:
        """Whether convex_curvature can show convexity. Sufficient, not necessary."""
        curvature = self.convex_curvature(x, lam)
        return curvature is not None and bool(np.all(curvature >= 0.0))

    def convex_curvature(self, x: Any, lam: Any) -> Any:
        """A diagonal matrix below the constant Hessian of the Lagrangian, or None if not shown convex.

        Uses diagonal dominance, or nonnegative weights on squared affine terms. An entry is negative where rounding could
        hide that much negative curvature: 1e16*sqr(x + y) - 0.01*sqr(x - y) is no convex function, but has the same floats.
        A KKT point of such a problem is a global minimum if no entry is negative.
        """
        if not self._quadratic:
            return None
        adj, size = self._adjoints(x, lam), self._adjoints(x, lam, sizes=True)
        terms, sizes = self._hessian_terms(x, adj), np.abs(self._hessian_terms(x, size))
        vals = np.bincount(self._pair_out, weights=terms, minlength=len(self.hess_rows))
        if not np.all(np.isfinite(vals)):
            return None
        diag = self.hess_rows == self.hess_cols
        margin = np.zeros(self.n)
        margin[self.hess_rows[diag]] = vals[diag]
        off = np.abs(vals[~diag])
        margin -= np.bincount(self.hess_rows[~diag], weights=off, minlength=self.n)
        margin -= np.bincount(self.hess_cols[~diag], weights=off, minlength=self.n)
        # Every term may be off by a few units in its last digit, however much of it cancels
        rows, cols = self.hess_rows[self._pair_out], self.hess_cols[self._pair_out]
        off = rows != cols
        count = np.bincount(rows, minlength=self.n) + np.bincount(cols[off], minlength=self.n)
        unit = np.finfo(float).eps * (count + len(self._adj_steps) + 8)
        error = unit * (np.bincount(rows, weights=sizes, minlength=self.n)
                        + np.bincount(cols[off], weights=sizes[off], minlength=self.n))
        if np.all(margin >= error):
            return margin - error
        # A sum of squares can be rank deficient and far from diagonally dominant.
        # The degree check above ensures the operands of these squares are affine.
        if all(op == "sum" or (op in ("sqr", "powc") and np.all(adj[out] >= unit.max() * size[out])) for op, out, *_ in self._forward):
            alone = np.bincount(self._pair_node, minlength=self._num_nodes)[self._pair_node] == 1  # the square of one variable
            return np.bincount(rows[alone], weights=terms[alone], minlength=self.n) * (1.0 - unit)
        return margin - error if np.all(margin >= 0.0) else None

    # ------------------------------------------------------------------
    # Evaluation (results are cached for the most recent x)
    # ------------------------------------------------------------------

    def _values(self, x: Any) -> Any:
        x = np.asarray(x, dtype=float)
        if self._x is not None and np.array_equal(x, self._x):
            return self._v
        v = np.empty(self._num_nodes)
        v[: self.n] = x
        v[self._const_idx] = self._const_val
        with np.errstate(all="ignore"):
            for op, out, *args in self._forward:
                if op == "sum":
                    const, starts, child, coef = args
                    v[out] = const + np.add.reduceat(coef * v[child], starts)
                elif op in UNARY:
                    a, _, param = args
                    v[out] = UNARY[op][0](v[a], param)
                else:
                    a, b, param = args
                    v[out] = BINARY[op][0](v[a], v[b], param)
        self._x, self._v, self._g = x.copy(), v, None
        return v

    def _gradients(self, x: Any) -> Any:
        """Propagate sparse gradients of all nodes; returns the slot vector."""
        v = self._values(x)
        if self._g is not None:
            return self._g
        size = self._num_nodes
        d = np.zeros(2 * size + len(self._coefs))
        d[2 * size :] = self._coefs
        g = np.ones(self._n_slots)
        with np.errstate(all="ignore"):
            for op, out, *args in self._forward:
                if op in UNARY:
                    a, _, param = args
                    d[out] = UNARY[op][1](v[a], v[out], param)
                elif op != "sum":
                    a, b, param = args
                    d[out], d[size + out] = BINARY[op][1](v[a], v[b], v[out], param)
            for target, starts, factor, source in self._grad_steps:
                g[target] = np.add.reduceat(d[factor] * g[source], starts)
        self._d, self._g = d, g
        return g

    def same_nonlinear_inputs(self, x: Any, y: Any) -> bool:
        """Whether the segment between two points leaves every nonlinear operand unchanged."""
        a, b = self._values(x), self._values(y)
        for op, _, left, right, *_ in self._forward:
            if op == "sum":
                continue
            for slots in (left,) if op in UNARY else (left, right):
                if not np.allclose(a[slots], b[slots], rtol=0, atol=1e-10):
                    return False
        return True

    def objective(self, x: Any) -> float:
        """Objective to minimize: the signed objective variable, or 0.0 for CNS."""
        return self.obj_sign * float(x[self.obj_col]) if self.obj_col >= 0 else 0.0

    def gradient(self, x: Any) -> Any:
        grad = np.zeros(self.n)
        if self.obj_col >= 0:
            grad[self.obj_col] = self.obj_sign
        return grad

    def constraints(self, x: Any) -> Any:
        return self._values(x)[self._roots]

    def jacobian(self, x: Any) -> Any:
        return self._finite(self.raw_jacobian(x), "first")

    def hessian(self, x: Any, lam: Any) -> Any:
        return self._finite(self.raw_hessian(x, lam), "second")

    @staticmethod
    def _finite(values: Any, which: str) -> Any:
        if not np.all(np.isfinite(values)):
            raise EvaluationError(f"A {which} derivative is singular or undefined at this point")
        return values

    def raw_jacobian(self, x: Any) -> Any:
        return self._gradients(x)[self._jac_slots]

    def _adjoints(self, x: Any, lam: Any, sizes: bool = False) -> Any:
        """Derivatives of the Lagrangian by each node, or the sizes of the terms that add up to them."""
        self._gradients(x)
        lam, d = np.asarray(lam, dtype=float), self._d
        if sizes:
            lam, d = np.abs(lam), np.abs(d)
        adj = np.bincount(self._roots, weights=lam, minlength=self._num_nodes)
        with np.errstate(all="ignore"):
            for parent, factor, child in self._adj_steps:
                np.add.at(adj, child, adj[parent] * d[factor])
        return adj

    def raw_hessian(self, x: Any, lam: Any) -> Any:
        """Hessian of sum_i lam[i] * constraint_i(x); the objective is linear and contributes nothing."""
        return np.bincount(self._pair_out, weights=self._hessian_terms(x, self._adjoints(x, lam)), minlength=len(self.hess_rows))

    def _hessian_terms(self, x: Any, adj: Any) -> Any:
        """What each second partial of each node adds to the Hessian."""
        g = self._gradients(x)
        v, size = self._v, self._num_nodes
        d2 = np.zeros(3 * size)
        with np.errstate(all="ignore"):
            for op, out, *args in self._forward:
                if op == "sum":
                    continue
                a, b, param = args
                if op in UNARY:
                    second = UNARY[op][2]
                    if second is not None:
                        d2[out] = second(v[a], v[out], param)
                elif BINARY[op][2] is not None:
                    for k, val in enumerate(BINARY[op][2](v[a], v[b], v[out], param)):
                        if val is not None:
                            d2[k * size + out] = val
            return adj[self._pair_node] * d2[self._pair_d2] * g[self._pair_s1] * g[self._pair_s2]
