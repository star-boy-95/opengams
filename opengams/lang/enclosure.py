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
    from opengams.ir import EquationIR, _Checks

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
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError
        if type(node) is NLVar and 0 <= node.col < self.columns:
            return node.col
        if type(node) is NLConst:
            if node.value == 0.0:
                return self.zero
            if node.value == 1.0:
                return self.one
            self.values.append(node.value)
            self.level.append(0)
            return len(self.values) - 1
        if type(node) is NLBinOp and node.op in ("+", "-", "*", "/", "max", "**"):
            i, j = self.emit(node.left), self.emit(node.right)
            op = node.op
        elif type(node) is NLUnaryOp and node.op in ("-", "abs"):
            i = j = self.emit(node.arg)
            op = "neg" if node.op == "-" else "abs"
        else:
            raise ValueError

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


def unresolved(checks: _Checks, x: list[float]) -> _Checks:
    """Pass through in order every row that still needs the ordinary scalar check."""
    batch = _Batch(x)
    # Keep the columns separately to avoid allocating a tracked tuple per row.
    rows: list[EquationIR] = []
    lower: list[float | None] = []
    upper: list[float] = []
    roots: list[int] = []

    def remaining() -> _Checks:
        with np.errstate(all="ignore"):
            bounds = batch.evaluate(roots)
        same = x == batch.values[:len(x)]  # a node of the user's own may have changed the point
        for eq, left, right, (lo, hi) in zip(rows, lower, upper, bounds, strict=True):
            if left is None:
                yield eq, None
            elif not (same and left <= lo and hi <= right):
                yield eq, (left, right)

    for eq, limits in checks:
        node = eq.exact() if limits is not None and eq.exact is not None else None
        batch.remaining = 512  # bound recursion and duplication of shared nodes
        try:
            root = batch.emit(node) if node is not None else batch.unknown
        except (ValueError, RecursionError):
            root = batch.unknown
        rows.append(eq)
        lower.append(limits[0] if limits is not None else None)
        upper.append(limits[1] if limits is not None else 0.0)
        roots.append(root)
        if len(batch.values) - len(x) >= 170_000 or len(rows) >= 10_000:
            yield from remaining()
            batch = _Batch(x)
            rows.clear()
            lower.clear()
            upper.clear()
            roots.clear()
    if rows:
        yield from remaining()
