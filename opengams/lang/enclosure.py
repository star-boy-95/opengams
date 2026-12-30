"""Enclose the two directed Decimal evaluations of current CNS rows in batches.

Only a whole interval within the original limits can save a scalar check. NaN at
either end means to use that check, as do an unsupported operation or a large DAG.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import numpy as np

from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar

if TYPE_CHECKING:
    from opengams.ir import EquationIR

# Same exponent band as ir._cns_enclosure.
_MIN, _MAX = 2.0**-400, 2.0**400


def _log(x: Any) -> Any:
    """Natural log on [2^-10, 2^10], with absolute error below 1e-13."""
    m, k = np.frexp(x)
    m *= 2
    # m in [1,2), z in [0,1/3]. The tail of 2 atanh(z) is at most
    # 2 (1/3)^37 / (37 (1-1/9)) < 2e-19. Subtraction is exact.
    z = (m - 1) / (m + 1)
    w = z * z
    s = 1 / 35
    for i in range(33, 0, -2):
        s = 1 / i + w * s
    # No cancellation in the series. Each monomial sees fewer than 160
    # rounding factors, counting the reused z and w with multiplicity.
    # (1 +/- 2^-53)^160 differs from 1 by < 2e-14. The series is < 1
    # and the exponent term (including its rounded constant) is < 8.
    return (k - 1) * 0.6931471805599453 + 2 * z * s


def _exp(x: Any) -> Any:
    """Exponential on [-10,10], with relative error below 5e-13."""
    z = x / 16
    # |z| <= 5/8. Taylor remainder < 2 (5/8)^19 / 19! < 3e-21.
    # Each term has <= 55 rounding factors. Even for negative z the
    # absolute sum is < 2, so the absolute error is < 1.3e-14.
    s = 1.0
    for i in range(18, 0, -1):
        s = 1 + (z / i) * s
    # exp(z) > 1/2. Four squarings amplify relative error by at most
    # 16 copies of that error and 15 more rounding factors.
    for _ in range(4):
        s = s * s
    return s


def _power(a: Any, b: Any, c: Any, d: Any) -> tuple[Any, Any]:
    """Positive bases only. No assumption on libm pow, log or exp."""
    # The margins also cover directed Decimal arithmetic at >= 40 digits.
    # On this domain rounding the log arguments, the log and its neighbours
    # costs < 1e-34 in absolute log units. Products have magnitude < 140.
    low, high = _log(a) - 1e-12, _log(b) + 1e-12
    u, v, w, z = low * c, low * d, high * c, high * d
    left = np.minimum(np.minimum(u, v), np.minimum(w, z)) - 1e-12
    right = np.maximum(np.maximum(u, v), np.maximum(w, z)) + 1e-12
    valid = (a >= 1 / 1024) & (b <= 1024) & (c >= -20) & (d <= 20) & (left >= -10) & (right <= 10)
    # Decimal exp may use exp(left) * (1 + 2 * spread) for the upper
    # endpoint. Its spread is bounded by right-left. Integer powers here
    # cannot hit the overflow/underflow shortcuts and round by < 1e-34.
    lo = _exp(left) * (1 - 1e-12)
    hi = _exp(right) * (1 + 1e-12 + 2 * (right - left))
    return np.where(valid, lo, np.nan), np.where(valid, hi, np.nan)


def _operation(op: str, a: Any, b: Any, c: Any, d: Any) -> tuple[Any, Any]:
    if op == "log":
        valid = (a >= 1 / 1024) & (b <= 1024)
        return np.where(valid, _log(a) - 1e-12, np.nan), np.where(valid, _log(b) + 1e-12, np.nan)
    if op == "exp":
        valid = (a >= -10) & (b <= 10)
        # Same directed Decimal spread allowance as in _power.
        return (np.where(valid, _exp(a) * (1 - 1e-12), np.nan),
                np.where(valid, _exp(b) * (1 + 1e-12 + 2 * (b - a)), np.nan))
    if op == "abs":
        return np.maximum(np.maximum(a, -b), 0.0), np.maximum(-a, b)
    if op == "neg":
        return -b, -a
    if op == "max":
        return np.maximum(a, c), np.maximum(b, d)
    if op == "**":
        return _power(a, b, c, d)
    if op == "+":
        lo, hi = a + c, b + d
    elif op == "-":
        lo, hi = a - d, b - c
    else:
        f = np.multiply if op == "*" else np.divide
        u, v, w, z = f(a, c), f(a, d), f(b, c), f(b, d)
        lo = np.minimum(np.minimum(u, v), np.minimum(w, z))
        hi = np.maximum(np.maximum(u, v), np.maximum(w, z))
        if op == "/":
            lo[(c <= 0) & (d >= 0)] = np.nan

    # As in ir._cns_enclosure, one binary step covers float rounding and
    # one covers directed Decimal rounding. Zero in this band is exact.
    return (np.where(lo == 0, lo, np.nextafter(np.nextafter(lo, -np.inf), -np.inf)),
            np.where(hi == 0, hi, np.nextafter(np.nextafter(hi, np.inf), np.inf)))


def _outside(x: Any) -> Any:
    return (x != 0) & ~((np.abs(x) >= _MIN) & (np.abs(x) <= _MAX))


class _Batch:
    """A fresh schedule per batch. At a given depth all inputs are already available."""

    def __init__(self, x: list[float]) -> None:
        self.columns = len(x)
        # Repeated literal leaves need no new slot. Unsupported rows use NaN.
        self.zero, self.one, self.unknown = len(x), len(x) + 1, len(x) + 2
        self.values = x + [0.0, 1.0, np.nan]
        self.remaining = 0
        self.level = [0] * len(self.values)
        self.groups: dict[tuple[int, str], tuple[list[int], list[int], list[int]]] = defaultdict(lambda: ([], [], []))

    def emit(self, node: NLNode) -> int:
        return self.row(node)[0]

    def row(self, node: NLNode) -> tuple[int, int]:
        """One partial suffices. Differentiate every occurrence of the first column,
        using the same outward operations as for the value. Never use a folded slope.
        """
        self.column = -1
        return self._pair(node)

    def _pair(self, node: NLNode) -> tuple[int, int]:
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError
        zero = self.zero
        if type(node) is NLVar and 0 <= node.col < self.columns:
            if self.column < 0:
                self.column = node.col
            return node.col, self.one if node.col == self.column else zero
        if type(node) is NLConst:
            if node.value == 0.0:
                return zero, zero
            if node.value == 1.0:
                return self.one, zero
            self.values.append(node.value)
            self.level.append(0)
            return len(self.values) - 1, zero
        if type(node) is NLUnaryOp and node.op in ("-", "abs", "exp", "log", "sqr"):
            i, di = self._pair(node.arg)
            op = "neg" if node.op == "-" else node.op
            if op == "sqr":
                return self._op("*", i, i), zero if di == zero else self._op("*", self._op("+", i, i), di)
            value = self._op(op, i, i)
            if di == zero:
                return value, zero
            if op == "log":
                return value, self._op("/", di, i)
            if op == "exp":
                return value, self._op("*", di, value)
            return value, self._op("neg", di, di) if op == "neg" else self.unknown
        if type(node) is not NLBinOp or node.op not in ("+", "-", "*", "/", "max", "**"):
            raise ValueError
        i, di = self._pair(node.left)
        j, dj = self._pair(node.right)
        op = node.op
        value = self._op(op, i, j)
        if di == dj == zero:
            return value, zero
        if op in ("+", "-"):
            return value, di if dj == zero else self._op(op, di, dj)
        if op == "*":
            left = self._op("*", di, j) if di != zero else zero
            right = self._op("*", dj, i) if dj != zero else zero
        elif op == "/":
            left = self._op("/", di, j) if di != zero else zero
            right = self._op("*", dj, self._op("/", value, j)) if dj != zero else zero
            return value, left if right == zero else self._op("-", left, right)
        elif op == "**":
            left = self._op("*", di, self._op("/", self._op("*", j, value), i)) if di != zero else zero
            right = self._op("*", dj, self._op("*", value, self._op("log", i, i))) if dj != zero else zero
        else:
            return value, self.unknown
        return value, right if left == zero else left if right == zero else self._op("+", left, right)

    def _op(self, op: str, i: int, j: int) -> int:
        level = 1 + max(self.level[i], self.level[j])
        left, right, out = self.groups[level, op]
        k = len(self.values)
        left.append(i)
        right.append(j)
        out.append(k)
        self.level.append(level)
        self.values.append(0.0)
        return k

    def evaluate(self, roots: list[int]) -> Iterator[tuple[float, float]]:
        low = np.array(self.values)
        low[_outside(low)] = np.nan
        high = low.copy()
        for key in sorted(self.groups):
            i, j, k = map(np.asarray, self.groups[key])
            lo, hi = _operation(key[1], low[i], high[i], low[j], high[j])
            bad = _outside(lo) | _outside(hi)
            lo[bad] = hi[bad] = np.nan
            low[k], high[k] = lo, hi
        return zip(low[roots].tolist(), high[roots].tolist())


def unresolved(equations: Iterator[EquationIR], x: list[float], tol: float) -> Iterator[EquationIR]:
    """Only skip a row if its residual fits the allowance proved by a single partial."""
    from opengams.ir import EqSense, is_defined

    batch = _Batch(x)
    rows: list[EquationIR] = []
    roots: list[int] = []
    slopes: list[int] = []

    def remaining() -> Iterator[EquationIR]:
        with np.errstate(all="ignore"):
            bounds = batch.evaluate(roots + slopes)
        same = x == batch.values[:len(x)]
        values = [next(bounds) for _ in rows]
        for eq, (lo, hi), (a, b) in zip(rows, values, bounds, strict=True):
            # _float_slack is at least tol * min(1, norm). Any one
            # nonzero partial gives a lower bound on that norm.
            size = a if a > 0 else -b if b < 0 else 0.0
            limit = tol * min(1.0, size)
            if not (same and size and (eq.sense == EqSense.LE or lo >= -limit)
                    and (eq.sense == EqSense.GE or hi <= limit)):
                yield eq

    for eq in equations:
        batch.remaining = 512
        node = eq.exact() if eq.exact is not None and is_defined(eq, x) else None
        try:
            root, slope = batch.row(node) if node is not None else (batch.unknown, batch.unknown)
        except (ValueError, RecursionError):
            root = slope = batch.unknown
        rows.append(eq)
        roots.append(root)
        slopes.append(slope)
        if len(batch.values) - len(x) >= 170_000 or len(rows) >= 10_000:
            yield from remaining()
            batch = _Batch(x)
            rows.clear()
            slopes.clear()
            roots.clear()
    if rows:
        yield from remaining()
