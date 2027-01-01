"""Algebraic expression representation: exact Affine (linear) + Nonlinear Expression DAG with iterative reverse-mode AD."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Mapping, Optional, Union

from opengams.errors import EvaluationError


EPS_COEFF = 0.0


@dataclass
class AffineExpr:
    """Exact affine expression: const + sum_col coeffs[col] * x[col]."""

    const: float = 0.0
    coeffs: dict[int, float] = field(default_factory=dict)

    def is_constant(self) -> bool:
        return not self.coeffs

    def copy(self) -> AffineExpr:
        return AffineExpr(self.const, dict(self.coeffs))

    def prune(self) -> AffineExpr:
        self.coeffs = {k: v for k, v in self.coeffs.items() if v != 0.0}
        if self.const == 0.0:
            self.const = 0.0
        return self

    def eval(self, x: list[float]) -> tuple[float, dict[int, float]]:
        val = self.const
        for col, c in self.coeffs.items():
            val += c * x[col]
        return val, dict(self.coeffs)

    def to_nl(self) -> NLNode:
        if not self.coeffs:
            return NLConst(self.const)
        terms: list[NLNode] = []
        if abs(self.const) > EPS_COEFF:
            terms.append(NLConst(self.const))
        for col, c in self.coeffs.items():
            if abs(c - 1.0) <= EPS_COEFF:
                terms.append(NLVar(col))
            else:
                terms.append(NLBinOp("*", NLConst(c), NLVar(col)))
        acc = terms[0]
        for t in terms[1:]:
            acc = NLBinOp("+", acc, t)
        return acc


# ---------------------------------------------------------------------------
# Nonlinear Expression DAG with iterative reverse-mode Automatic Differentiation
# ---------------------------------------------------------------------------


class NLNode:
    """Base node in a differentiable expression graph."""

    def value_at(self, x: list[float]) -> float:
        """The value alone, which may exist where the gradient does not."""
        return self._sweep(x)[1][id(self)]

    def _sweep(self, x: list[float]) -> tuple[list[NLNode], dict[int, float]]:
        """All nodes below this one, children first, and their values."""
        order: Optional[list[NLNode]] = self.__dict__.get("_order")
        if order is None:  # graphs do not change, and solvers evaluate them thousands of times
            order = self.__dict__["_order"] = self._post_order()

        values: dict[int, float] = {}
        for node in order:
            val = node._forward(x, values)
            if not math.isfinite(val):
                raise EvaluationError(f"Non-finite value ({val}) during nonlinear evaluation")
            values[id(node)] = val
        return order, values

    def _post_order(self) -> list[NLNode]:
        # Iterative post-order topological sort (avoids Python RecursionError on large sums)
        order: list[NLNode] = []
        visited: set[int] = set()
        stack: list[tuple[NLNode, bool]] = [(self, False)]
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
        return order

    def eval_and_grad(self, x: list[float], flat: float = 1e-18) -> tuple[float, dict[int, float]]:
        """Evaluate value and exact sparse gradient via iterative reverse-mode AD, without slopes of ``flat`` or less."""
        order, values = self._sweep(x)
        adjoints: dict[int, float] = {id(self): 1.0}
        grad: dict[int, float] = {}

        for node in reversed(order):
            adj = adjoints.get(id(node), 0.0)
            if adj == 0.0:
                continue
            node._backward(adj, values, adjoints, grad)

        # The solvers scale by these slopes and take a missing one for flat; the compiled tape keeps them all
        grad = {k: v for k, v in grad.items() if abs(v) > flat}
        for k, v in grad.items():
            if not math.isfinite(v):
                raise EvaluationError(f"Non-finite derivative ({v}) during nonlinear evaluation")
        return values[id(self)], grad

    def children(self) -> tuple[NLNode, ...]:
        return ()

    def referenced_vars(self) -> set[int]:
        """Collect all variable column indices appearing in this expression graph (iteratively)."""
        out: set[int] = set()
        seen: set[int] = set()
        stack: list[NLNode] = [self]
        while stack:
            node = stack.pop()
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            if isinstance(node, NLVar):
                out.add(node.col)
            else:
                stack.extend(node.children())
        return out

    def to_gams_str(self, var_names: list[str]) -> str:
        """Render this expression DAG iteratively as valid GAMS expression text using var_names."""
        order: list[NLNode] = []
        visited: set[int] = set()
        stack: list[tuple[NLNode, bool]] = [(self, False)]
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

        rendered: dict[int, str] = {}
        for node in order:
            nid = id(node)
            if isinstance(node, NLConst):
                rendered[nid] = repr(node.value)
            elif isinstance(node, NLVar):
                rendered[nid] = var_names[node.col]
            elif isinstance(node, NLSmoothUnary):
                inner = rendered[id(node.arg)]
                rendered[nid] = f"{node.op}({inner}, {node.s!r})"
            elif isinstance(node, NLUnaryOp):
                inner = rendered[id(node.arg)]
                if node.op in ("+", "-"):
                    rendered[nid] = f"({node.op}{inner})"
                else:
                    rendered[nid] = f"{node.op}({inner})"
            elif isinstance(node, NLBinOp):
                lstr = rendered[id(node.left)]
                rstr = rendered[id(node.right)]
                if isinstance(node, NLSmoothMin):
                    rendered[nid] = f"{node.op}({lstr}, {rstr}, {node.mu!r})"
                elif node.op in ("min", "max", "signpower", "arctan2", "binomial"):
                    rendered[nid] = f"{node.op}({lstr}, {rstr})"
                elif node.op == "+":
                    # Flatten associative '+' chains so exported large sums do not deeply nest parentheses
                    l_flat = lstr[1:-1] if (isinstance(node.left, NLBinOp) and node.left.op == "+" and lstr.startswith("(") and lstr.endswith(")")) else lstr
                    r_flat = rstr[1:-1] if (isinstance(node.right, NLBinOp) and node.right.op == "+" and rstr.startswith("(") and rstr.endswith(")")) else rstr
                    rendered[nid] = f"({l_flat} + {r_flat})"
                else:
                    rendered[nid] = f"({lstr} {node.op} {rstr})"
            else:
                raise EvaluationError(f"Unsupported NLNode for to_gams_str: {type(node).__name__}")
        return rendered[id(self)]

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        raise NotImplementedError

    def _backward(
        self,
        adj: float,
        values: dict[int, float],
        adjoints: dict[int, float],
        grad: dict[int, float],
    ) -> None:
        raise NotImplementedError


def shape_of(root: Optional[NLNode]) -> Optional[bytes]:
    """A short text for the operations, numbers and variables of an expression in their places. Any later change of a node changes it."""
    if root is None:
        return None
    place: dict[int, int] = {}
    text = hashlib.blake2b(digest_size=16)
    for count, node in enumerate(root._post_order()):
        place[id(node)] = count
        own = [getattr(node, name) for name in ("op", "name", "value", "col", "lower", "upper", "s", "mu") if hasattr(node, name)]
        text.update(repr((type(node).__name__, own, [place[id(child)] for child in node.children()])).encode())
    return text.digest()


class NLConst(NLNode):
    __slots__ = ("value",)

    def __init__(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise EvaluationError(f"Non-finite constant ({val}) in algebraic expression")
        self.value = 0.0 if abs(val) <= EPS_COEFF else val

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return self.value

    def _backward(self, adj, values, adjoints, grad) -> None:
        return


class NLVar(NLNode):
    __slots__ = ("col",)

    def __init__(self, col: int) -> None:
        self.col = col

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return x[self.col]

    def _backward(self, adj, values, adjoints, grad) -> None:
        grad[self.col] = grad.get(self.col, 0.0) + adj


class NLAbsent(NLVar):
    """A variable of an equation as written that the model does not have, because its coefficients cancelled.

    So it may take any value within its bounds. ``col`` only tells such variables apart, and is negative.
    """

    __slots__ = ("lower", "upper")

    def __init__(self, col: int, lower: float, upper: float) -> None:
        super().__init__(col)
        self.lower = lower
        self.upper = upper


def sigmoid(v: float) -> float:
    """1 / (1 + exp(-v)) without overflow for large negative v."""
    if v >= 0.0:
        return 1.0 / (1.0 + math.exp(-v))
    e = math.exp(v)
    return e / (1.0 + e)


SMOOTH_MIN_FUNCS = ("ncpvupow", "ncpvusin")
SMOOTH_UNARY_FUNCS = ("sllog10", "sqlog10", "slrec", "sqrec")
SMOOTH_UNARY_DEFAULTS: dict[str, float] = {
    "sllog10": 1e-150,
    "sqlog10": 1e-150,
    "slrec": 1e-10,
    "sqrec": 1e-10,
}

_LN10 = math.log(10.0)
_DIGAMMA_ASYMP = (
    -1.0 / 12.0,
    1.0 / 120.0,
    -1.0 / 252.0,
    1.0 / 240.0,
    -1.0 / 132.0,
    691.0 / 32760.0,
    -1.0 / 12.0,
    3617.0 / 8160.0,
)
_TRIGAMMA_ASYMP = (
    1.0 / 6.0,
    -1.0 / 30.0,
    1.0 / 42.0,
    -1.0 / 30.0,
    5.0 / 66.0,
    -691.0 / 2730.0,
    7.0 / 6.0,
    -3617.0 / 510.0,
)


def digamma(x: float) -> float:
    """Digamma function psi(x) = d/dx log(gamma(x)) via recurrence + Bernoulli asymptotic series."""
    if not math.isfinite(x):
        raise EvaluationError(f"Non-finite argument in digamma({x})")
    if x <= 0.0:
        r = x - math.floor(x + 0.5)
        if r == 0.0:
            raise EvaluationError(f"Pole at non-positive integer {x} in digamma()")
        cot_term = 0.0 if abs(r) == 0.5 else math.pi * (math.cos(math.pi * r) / math.sin(math.pi * r))
        res = digamma(1.0 - x) - cot_term
        if not math.isfinite(res):
            raise EvaluationError(f"Overflow in digamma({x})")
        return res
    result = 0.0
    while x < 12.0:
        result -= 1.0 / x
        x += 1.0
    inv = 1.0 / x
    inv2 = inv * inv
    poly = 0.0
    for c in reversed(_DIGAMMA_ASYMP):
        poly = poly * inv2 + c
    res = result + math.log(x) - 0.5 * inv + inv2 * poly
    if not math.isfinite(res):
        raise EvaluationError(f"Overflow in digamma({x})")
    return res


def trigamma(x: float) -> float:
    """Trigamma function psi_1(x) = d^2/dx^2 log(gamma(x)) via recurrence + Bernoulli asymptotic series."""
    if not math.isfinite(x):
        raise EvaluationError(f"Non-finite argument in trigamma({x})")
    if x <= 0.0:
        r = x - math.floor(x + 0.5)
        if r == 0.0:
            raise EvaluationError(f"Pole at non-positive integer {x} in trigamma()")
        pi_over_sin = math.pi if abs(r) == 0.5 else math.pi / math.sin(math.pi * r)
        res = pi_over_sin * pi_over_sin - trigamma(1.0 - x)
        if not math.isfinite(res):
            raise EvaluationError(f"Overflow in trigamma({x})")
        return res
    result = 0.0
    while x < 12.0:
        inv = 1.0 / x
        result += inv * inv
        x += 1.0
    inv = 1.0 / x
    inv2 = inv * inv
    poly = 0.0
    for c in reversed(_TRIGAMMA_ASYMP):
        poly = poly * inv2 + c
    res = result + inv * (1.0 + 0.5 * inv + inv2 * poly)
    if not math.isfinite(res):
        raise EvaluationError(f"Overflow in trigamma({x})")
    return res


def smooth_unary_value(name: str, x: float, s: float) -> float:
    """Official GAMS smooth functions: sllog10/sqlog10 (default S=1e-150) and slrec/sqrec (default S=1e-10)."""
    if not (s > 0.0 and math.isfinite(s)):
        raise EvaluationError(f"{name}() requires a finite smoothing parameter s > 0, got {s}")
    if x >= s:
        return math.log10(x) if name in ("sllog10", "sqlog10") else 1.0 / x
    t = (x - s) / s
    if name == "sllog10":
        return math.log10(s) + t / _LN10
    if name == "sqlog10":
        return math.log10(s) + (t - 0.5 * t * t) / _LN10
    if name == "slrec":
        return (1.0 - t) / s
    if name == "sqrec":
        return (1.0 - t + t * t) / s
    raise EvaluationError(f"Unsupported smooth unary function: {name}")


def smooth_unary_deriv1(name: str, x: float, s: float) -> float:
    """Exact first derivative d/dx of sllog10, sqlog10, slrec, sqrec."""
    if not (s > 0.0 and math.isfinite(s)):
        raise EvaluationError(f"{name}() requires a finite smoothing parameter s > 0, got {s}")
    if x >= s:
        return 1.0 / _LN10 / x if name in ("sllog10", "sqlog10") else -(1.0 / x) / x
    t = (x - s) / s
    if name == "sllog10":
        return 1.0 / _LN10 / s
    if name == "sqlog10":
        return (1.0 - t) / _LN10 / s
    if name == "slrec":
        return -(1.0 / s) / s
    if name == "sqrec":
        return ((-1.0 + 2.0 * t) / s) / s
    raise EvaluationError(f"Unsupported smooth unary function: {name}")


def _binomial_eval(n: float, k: float) -> float:
    if not (math.isfinite(n) and math.isfinite(k) and n > -1.0 and -1.0 < k < n + 1.0):
        raise EvaluationError(f"Domain error in binomial({n}, {k}): needs finite n > -1 and -1 < k < n + 1")
    if n == math.floor(n) and k == math.floor(k) and n <= 1000.0:
        return float(math.comb(int(n), int(k)))
    try:
        return math.exp(math.lgamma(n + 1.0) - math.lgamma(k + 1.0) - math.lgamma(n - k + 1.0))
    except OverflowError as exc:
        raise EvaluationError(f"Overflow in binomial({n}, {k})") from exc


def smooth_min(name: str, r: float, s: float, mu: float) -> tuple[float, float]:
    """GAMS ncpVUpow / ncpVUsin (Veelken-Ulbrich smoothed min): return (value, d value / d r).

    min(r, s) where |r - s| >= mu, else (r + s - mu * h((r - s) / mu)) / 2 with h a C2 smoothing of |.|.
    The derivative with respect to s is always 1 - d/dr.
    """
    if not mu >= 0.0:
        raise EvaluationError(f"{name}() requires a smoothing parameter mu >= 0, got {mu}")
    t = r - s
    if abs(t) >= mu:
        return (r, 1.0) if t < 0.0 else (s, 0.0 if t > 0.0 else 0.5)
    z = t / mu
    if name == "ncpvupow":
        zz = z * z
        h = (3.0 + zz * (6.0 - zz)) / 8.0
        dh = 0.5 * z * (3.0 - zz)
    else:
        h = 1.0 - 2.0 / math.pi * math.cos(0.5 * math.pi * z)
        dh = math.sin(0.5 * math.pi * z)
    # Halve each term before adding, so nothing overflows for arguments or mu near 1e308
    return 0.5 * r + 0.5 * s - 0.5 * mu * h, 0.5 * (1.0 - dh)


class NLUnaryOp(NLNode):
    __slots__ = ("op", "arg")

    def __init__(self, op: str, arg: NLNode) -> None:
        self.op = op
        self.arg = arg

    def children(self) -> tuple[NLNode, ...]:
        return (self.arg,)

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        v = values[id(self.arg)]
        op = self.op
        if op == "-":
            return -v
        if op == "+":
            return v
        if op == "exp":
            if v > 709.0:
                raise EvaluationError(f"Overflow in exp({v})")
            return math.exp(v)
        if op == "log":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log({v}): argument must be > 0")
            return math.log(v)
        if op == "log10":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log10({v}): argument must be > 0")
            return math.log10(v)
        if op == "log2":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log2({v}): argument must be > 0")
            return math.log2(v)
        if op == "sqrt":
            if v < 0.0:
                raise EvaluationError(f"Domain error in sqrt({v}): argument must be >= 0")
            return math.sqrt(v)
        if op == "sqr":
            return v * v
        if op == "abs":
            return abs(v)
        if op == "sin":
            return math.sin(v)
        if op == "cos":
            return math.cos(v)
        if op == "tan":
            return math.tan(v)
        if op == "arctan":
            return math.atan(v)
        if op == "arcsin":
            if v < -1.0 or v > 1.0:
                raise EvaluationError(f"Domain error in arcsin({v}): argument must be in [-1, 1]")
            return math.asin(v)
        if op == "arccos":
            if v < -1.0 or v > 1.0:
                raise EvaluationError(f"Domain error in arccos({v}): argument must be in [-1, 1]")
            return math.acos(v)
        if op == "sigmoid":
            return sigmoid(v)
        if op in ("sinh", "cosh"):
            try:
                return math.sinh(v) if op == "sinh" else math.cosh(v)
            except OverflowError as exc:
                raise EvaluationError(f"Overflow in {op}({v})") from exc
        if op == "tanh":
            return math.tanh(v)
        if op == "errorf":
            return 0.5 * math.erfc(-v / math.sqrt(2.0))
        if op == "entropy":
            if v < 0.0:
                raise EvaluationError(f"Domain error in entropy({v}): argument must be >= 0")
            return -v * math.log(v) if v else 0.0
        if op == "gamma":
            if not math.isfinite(v):
                raise EvaluationError(f"Non-finite argument in gamma({v})")
            if v <= 0.0 and v == math.floor(v):
                raise EvaluationError(f"Domain error in gamma({v}): pole at non-positive integer")
            try:
                return math.gamma(v)
            except (ValueError, OverflowError) as exc:
                raise EvaluationError(f"Domain/overflow error in gamma({v}): {exc}") from exc
        if op == "loggamma":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in loggamma({v}): argument must be > 0")
            try:
                return math.lgamma(v)
            except (ValueError, OverflowError) as exc:
                raise EvaluationError(f"Domain/overflow error in loggamma({v}): {exc}") from exc
        raise EvaluationError(f"Unsupported nonlinear unary op: {op}")

    def _backward(self, adj, values, adjoints, grad) -> None:
        v = values[id(self.arg)]
        op = self.op
        if op == "-":
            d = -1.0
        elif op == "+":
            d = 1.0
        elif op == "exp":
            d = values[id(self)]
        elif op == "log":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log({v})")
            d = 1.0 / v
        elif op == "log10":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log10({v})")
            d = (1.0 / math.log(10.0)) / v
        elif op == "log2":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log2({v})")
            d = (1.0 / math.log(2.0)) / v
        elif op == "sqrt":
            if v <= 0.0:
                raise EvaluationError(f"Singular derivative in sqrt({v}) at 0")
            d = 0.5 / math.sqrt(v)
        elif op == "sqr":
            d = 2.0 * v
        elif op == "abs":
            d = 1.0 if v >= 0.0 else -1.0
        elif op == "sin":
            d = math.cos(v)
        elif op == "cos":
            d = -math.sin(v)
        elif op == "tan":
            c = math.cos(v)
            if abs(c) <= 1e-15:
                raise EvaluationError(f"Singular derivative in tan({v})")
            d = 1.0 / (c * c)
        elif op == "arctan":
            d = (1.0 / v) / v if abs(v) > 1e154 else 1.0 / (1.0 + v * v)
        elif op == "arcsin":
            rem = 1.0 - v * v
            if rem <= 0.0:
                raise EvaluationError(f"Singular derivative in arcsin({v})")
            d = 1.0 / math.sqrt(rem)
        elif op == "arccos":
            rem = 1.0 - v * v
            if rem <= 0.0:
                raise EvaluationError(f"Singular derivative in arccos({v})")
            d = -1.0 / math.sqrt(rem)
        elif op == "sigmoid":
            d = sigmoid(v) * sigmoid(-v)
        elif op == "sinh":
            d = math.cosh(v)
        elif op == "cosh":
            d = math.sinh(v)
        elif op == "tanh":
            e = math.exp(-2.0 * abs(v))
            d = 4.0 * e / (1.0 + e) ** 2
        elif op == "errorf":
            d = math.exp(-0.5 * v * v) / math.sqrt(2.0 * math.pi)
        elif op == "entropy":
            if v <= 0.0:
                raise EvaluationError(f"Singular derivative in entropy({v}) at 0")
            d = -1.0 - math.log(v)
        elif op == "gamma":
            d = values[id(self)] * digamma(v)
        elif op == "loggamma":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx loggamma({v}): argument must be > 0")
            d = digamma(v)
        else:
            d = 0.0
        aid = id(self.arg)
        adjoints[aid] = adjoints.get(aid, 0.0) + adj * d


class NLSmoothUnary(NLUnaryOp):
    """sllog10(arg, s), sqlog10(arg, s), slrec(arg, s), or sqrec(arg, s) with constant s > 0."""

    __slots__ = ("s",)

    def __init__(self, op: str, arg: NLNode, s: float) -> None:
        super().__init__(op, arg)
        self.s = s

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return smooth_unary_value(self.op, values[id(self.arg)], self.s)

    def _backward(self, adj, values, adjoints, grad) -> None:
        aid = id(self.arg)
        d = smooth_unary_deriv1(self.op, values[aid], self.s)
        adjoints[aid] = adjoints.get(aid, 0.0) + adj * d


class NLBinOp(NLNode):
    __slots__ = ("op", "left", "right")

    def __init__(self, op: str, left: NLNode, right: NLNode) -> None:
        self.op = op
        self.left = left
        self.right = right

    def children(self) -> tuple[NLNode, ...]:
        return (self.left, self.right)

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        a = values[id(self.left)]
        b = values[id(self.right)]
        op = self.op
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0.0:
                raise EvaluationError("Division by zero in nonlinear expression")
            return a / b
        if op == "**":
            if a == 0.0:
                if b < 0.0:
                    raise EvaluationError(f"Division by zero in 0 ** {b}")
                return 1.0 if b == 0.0 else 0.0
            if a < 0.0:
                if abs(b - round(b)) < 1e-12:
                    try:
                        return float(a ** int(round(b)))
                    except OverflowError as exc:
                        raise EvaluationError(f"Overflow in ({a}) ** {b}") from exc
                raise EvaluationError(f"Domain error: negative base ({a}) raised to non-integer exponent ({b})")
            try:
                return math.pow(a, b)
            except (ValueError, OverflowError) as exc:
                raise EvaluationError(f"Power evaluation error in ({a}) ** ({b}): {exc}") from exc
        if op == "min":
            return a if a <= b else b
        if op == "max":
            return a if a >= b else b
        if op == "signpower":  # sign(a) * abs(a)**b, with a constant b > 0
            try:
                return math.copysign(math.pow(abs(a), b), a)
            except OverflowError as exc:
                raise EvaluationError(f"Overflow in signpower({a}, {b})") from exc
        if op == "arctan2":
            if a == 0.0 and b == 0.0:
                raise EvaluationError("Domain error in arctan2(0, 0)")
            return math.atan2(a + 0.0, b + 0.0)
        if op == "binomial":
            return _binomial_eval(a, b)
        raise EvaluationError(f"Unsupported nonlinear binary op: {op}")

    def _backward(self, adj, values, adjoints, grad) -> None:
        a = values[id(self.left)]
        b = values[id(self.right)]
        lid = id(self.left)
        rid = id(self.right)
        op = self.op

        if op == "+":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj
            adjoints[rid] = adjoints.get(rid, 0.0) + adj
        elif op == "-":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj
            adjoints[rid] = adjoints.get(rid, 0.0) - adj
        elif op == "*":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj * b
            adjoints[rid] = adjoints.get(rid, 0.0) + adj * a
        elif op == "/":
            if b == 0.0:
                raise EvaluationError("Division by zero in derivative")
            adjoints[lid] = adjoints.get(lid, 0.0) + adj / b
            # Compute -(adj * (a / b)) / b to avoid spurious b*b underflow when |b| ~ 1e-200
            adjoints[rid] = adjoints.get(rid, 0.0) - (adj * (a / b)) / b
        elif op == "**":
            if isinstance(self.right, NLConst):
                if b == 0.0:
                    da = 0.0
                elif b == 1.0:
                    da = 1.0
                elif b == 2.0:
                    da = 2.0 * a
                elif a == 0.0:
                    if b < 1.0:
                        raise EvaluationError(f"Singular derivative at 0 for power {b}")
                    da = 0.0
                elif a < 0.0 and abs(b - round(b)) < 1e-12:
                    da = b * float(a ** (int(round(b)) - 1))
                else:
                    try:
                        da = b * math.pow(a, b - 1.0)
                    except (ValueError, OverflowError) as exc:
                        raise EvaluationError(f"Derivative error in ({a}) ** ({b}): {exc}") from exc
                adjoints[lid] = adjoints.get(lid, 0.0) + adj * da
            else:
                if a <= 0.0:
                    raise EvaluationError(f"Domain error in variable-exponent derivative for base {a}")
                val = values[id(self)]
                adjoints[lid] = adjoints.get(lid, 0.0) + adj * b * math.pow(a, b - 1.0)
                adjoints[rid] = adjoints.get(rid, 0.0) + adj * val * math.log(a)
        elif op == "signpower":
            if a == 0.0 and b < 1.0:
                raise EvaluationError(f"Singular derivative at 0 for signpower with exponent {b}")
            adjoints[lid] = adjoints.get(lid, 0.0) + adj * b * math.pow(abs(a), b - 1.0)
        elif op == "min":
            if a <= b:
                adjoints[lid] = adjoints.get(lid, 0.0) + adj
            else:
                adjoints[rid] = adjoints.get(rid, 0.0) + adj
        elif op == "max":
            if a >= b:
                adjoints[lid] = adjoints.get(lid, 0.0) + adj
            else:
                adjoints[rid] = adjoints.get(rid, 0.0) + adj
        elif op == "arctan2":
            m = max(abs(a), abs(b))
            if m == 0.0:
                raise EvaluationError("Singular derivative in arctan2(0, 0)")
            u = b / m
            v = a / m
            s = u * u + v * v
            adjoints[lid] = adjoints.get(lid, 0.0) + adj * ((u / s) / m)
            adjoints[rid] = adjoints.get(rid, 0.0) + adj * ((-v / s) / m)
        elif op == "binomial":
            val = values[id(self)]
            pn = digamma(a + 1.0)
            pk = digamma(b + 1.0)
            pd = digamma(a - b + 1.0)
            adjoints[lid] = adjoints.get(lid, 0.0) + adj * val * (pn - pd)
            adjoints[rid] = adjoints.get(rid, 0.0) + adj * val * (pd - pk)


class NLSmoothMin(NLBinOp):
    """ncpvupow(left, right, mu) or ncpvusin(left, right, mu) with constant mu."""

    __slots__ = ("mu",)

    def __init__(self, op: str, left: NLNode, right: NLNode, mu: float) -> None:
        super().__init__(op, left, right)
        self.mu = mu

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return smooth_min(self.op, values[id(self.left)], values[id(self.right)], self.mu)[0]

    def _backward(self, adj, values, adjoints, grad) -> None:
        lid, rid = id(self.left), id(self.right)
        dr = smooth_min(self.op, values[lid], values[rid], self.mu)[1]
        adjoints[lid] = adjoints.get(lid, 0.0) + adj * dr
        adjoints[rid] = adjoints.get(rid, 0.0) + adj * (1.0 - dr)


class NLFunction(NLNode):
    """A function that no solver sees, kept for checking an equation as written; ``value`` is what floats make of it."""

    __slots__ = ("name", "args", "value")

    def __init__(self, name: str, args: tuple[NLNode, ...], value: float) -> None:
        self.name = name
        self.args = args
        self.value = value

    def children(self) -> tuple[NLNode, ...]:
        return self.args


def remap_columns(root: NLNode, col_map: Mapping[int, int], replaced: Mapping[int, NLNode] = {}) -> NLNode:
    """Iteratively clone an NLNode DAG with variable columns remapped via col_map, or ``replaced`` by other nodes."""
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

    cloned: dict[int, NLNode] = {}
    for node in order:
        nid = id(node)
        if isinstance(node, NLConst):
            cloned[nid] = NLConst(node.value)
        elif isinstance(node, NLVar):
            cloned[nid] = replaced.get(node.col) or NLVar(col_map[node.col])
        elif isinstance(node, NLSmoothUnary):
            cloned[nid] = NLSmoothUnary(node.op, cloned[id(node.arg)], node.s)
        elif isinstance(node, NLUnaryOp):
            cloned[nid] = NLUnaryOp(node.op, cloned[id(node.arg)])
        elif isinstance(node, NLSmoothMin):
            cloned[nid] = NLSmoothMin(node.op, cloned[id(node.left)], cloned[id(node.right)], node.mu)
        elif isinstance(node, NLBinOp):
            cloned[nid] = NLBinOp(node.op, cloned[id(node.left)], cloned[id(node.right)])
        else:
            raise EvaluationError(f"Unsupported NLNode type during variable remapping: {type(node).__name__}")
    return cloned[id(root)]


# ---------------------------------------------------------------------------
# Structural symbolic separability analysis (for exact NLP objective elimination)
# ---------------------------------------------------------------------------


def extract_linear_var_from_nl(node: NLNode, target_col: int) -> Optional[tuple[float, NLNode]]:
    """Symbolically prove whether `node == coef * x[target_col] + rest(x_other)`.

    Returns (coef, rest_node) if `target_col` appears ONLY linearly with a non-zero
    constant coefficient `coef` and `rest_node` does not depend on `target_col`.
    Returns None otherwise (e.g., for `x * z`, `z**2`, `log(z)`, etc.).
    """
    result = _decompose_linear_var(node, target_col)
    if result is None:
        return None
    coef, rest = result
    if abs(coef) <= EPS_COEFF:
        return None
    return coef, rest


def _decompose_linear_var(root: NLNode, target_col: int) -> Optional[tuple[float, NLNode]]:
    """Iteratively return (coef, rest_node) where root == coef * x[target_col] + rest_node, or None if nonlinear."""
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

    has_target: dict[int, bool] = {}
    decomp: dict[int, Optional[tuple[float, NLNode]]] = {}

    for node in order:
        nid = id(node)
        if isinstance(node, NLConst):
            has_target[nid] = False
            decomp[nid] = (0.0, node)
        elif isinstance(node, NLVar):
            if node.col == target_col:
                has_target[nid] = True
                decomp[nid] = (1.0, NLConst(0.0))
            else:
                has_target[nid] = False
                decomp[nid] = (0.0, node)
        elif isinstance(node, NLUnaryOp):
            aid = id(node.arg)
            ht = has_target[aid]
            has_target[nid] = ht
            if not ht:
                decomp[nid] = (0.0, node)
            elif node.op == "+":
                decomp[nid] = decomp[aid]
            elif node.op == "-":
                sub = decomp[aid]
                decomp[nid] = None if sub is None else (-sub[0], NLUnaryOp("-", sub[1]))
            else:
                decomp[nid] = None
        elif isinstance(node, NLBinOp):
            lid = id(node.left)
            rid = id(node.right)
            l_has = has_target[lid]
            r_has = has_target[rid]
            has_target[nid] = l_has or r_has
            if not (l_has or r_has):
                decomp[nid] = (0.0, node)
            elif node.op == "+":
                ld, rd = decomp[lid], decomp[rid]
                if ld is None or rd is None:
                    decomp[nid] = None
                else:
                    decomp[nid] = (ld[0] + rd[0], NLBinOp("+", ld[1], rd[1]))
            elif node.op == "-":
                ld, rd = decomp[lid], decomp[rid]
                if ld is None or rd is None:
                    decomp[nid] = None
                else:
                    decomp[nid] = (ld[0] - rd[0], NLBinOp("-", ld[1], rd[1]))
            elif node.op == "*":
                if l_has and not r_has and isinstance(node.right, NLConst):
                    ld = decomp[lid]
                    decomp[nid] = None if ld is None else (ld[0] * node.right.value, NLBinOp("*", ld[1], node.right))
                elif r_has and not l_has and isinstance(node.left, NLConst):
                    rd = decomp[rid]
                    decomp[nid] = None if rd is None else (rd[0] * node.left.value, NLBinOp("*", node.left, rd[1]))
                else:
                    decomp[nid] = None
            elif node.op == "/":
                if l_has and not r_has and isinstance(node.right, NLConst) and node.right.value != 0.0:
                    ld = decomp[lid]
                    decomp[nid] = None if ld is None else (ld[0] / node.right.value, NLBinOp("/", ld[1], node.right))
                else:
                    decomp[nid] = None
            else:
                decomp[nid] = None
        else:
            has_target[nid] = False
            decomp[nid] = None

    return decomp[id(root)]


SymExpr = Union[float, AffineExpr, NLNode]


def sym_const(val: float) -> AffineExpr:
    fval = float(val)
    if not math.isfinite(fval):
        raise EvaluationError(f"Non-finite numeric value ({fval}) in expression")
    return AffineExpr(const=0.0 if abs(fval) <= EPS_COEFF else fval)


def sym_var(col: int) -> AffineExpr:
    return AffineExpr(const=0.0, coeffs={col: 1.0})


def additive_constant(node: NLNode, rhs: float, *, scaled: bool = False) -> float:
    """``rhs`` plus the constant terms of a sum, which GAMS moves to the right hand side of an equation."""
    terms, weights = [rhs], {id(node): 1.0}
    for n in reversed(node._post_order()):  # each node once: a graph may share its sums
        w = weights.get(id(n))
        if w is None:
            continue
        if isinstance(n, NLConst):
            terms.append(w * n.value)
        elif type(n) is NLBinOp and n.op in ("+", "-"):
            for child, sign in ((n.left, w), (n.right, w if n.op == "+" else -w)):
                weights[id(child)] = weights.get(id(child), 0.0) + sign
        elif type(n) is NLUnaryOp and n.op == "-":
            weights[id(n.arg)] = weights.get(id(n.arg), 0.0) - w
        elif scaled and type(n) is NLBinOp and n.op in ("*", "/"):
            if isinstance(n.right, NLConst) and (n.op == "*" or n.right.value):
                child = n.left
                weight = w * n.right.value if n.op == "*" else w / n.right.value
            elif n.op == "*" and isinstance(n.left, NLConst):
                child, weight = n.right, w * n.left.value
            else:
                continue
            if not math.isfinite(weight):
                return additive_constant(node, rhs)
            weights[id(child)] = weights.get(id(child), 0.0) + weight
    try:
        value = math.fsum(terms)
    except (OverflowError, ValueError):  # infinite terms
        value = sum(terms)
    # Beyond 5e8 rounding would hide differences between the level and the bounds that solvers tell apart
    return additive_constant(node, rhs) if scaled and not math.ulp(value) <= 1e-7 else value


def _to_nl(e: SymExpr) -> NLNode:
    if isinstance(e, NLNode):
        return e
    if isinstance(e, AffineExpr):
        return e.to_nl()
    return NLConst(float(e))


def _as_affine(e: SymExpr) -> Optional[AffineExpr]:
    if isinstance(e, AffineExpr):
        return e
    if isinstance(e, (int, float)):
        return sym_const(float(e))
    return None


def sym_neg(e: SymExpr) -> SymExpr:
    aff = _as_affine(e)
    if aff is not None:
        return AffineExpr(-aff.const, {k: -v for k, v in aff.coeffs.items()}).prune()
    return NLUnaryOp("-", _to_nl(e))


def sym_add(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        coeffs = dict(aa.coeffs)
        for k, v in ab.coeffs.items():
            nv = coeffs.get(k, 0.0) + v
            if abs(nv) <= EPS_COEFF:
                coeffs.pop(k, None)
            else:
                coeffs[k] = nv
        return AffineExpr(aa.const + ab.const, coeffs).prune()
    return NLBinOp("+", _to_nl(a), _to_nl(b))


def sym_sub(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        coeffs = dict(aa.coeffs)
        for k, v in ab.coeffs.items():
            nv = coeffs.get(k, 0.0) - v
            if abs(nv) <= EPS_COEFF:
                coeffs.pop(k, None)
            else:
                coeffs[k] = nv
        return AffineExpr(aa.const - ab.const, coeffs).prune()
    return NLBinOp("-", _to_nl(a), _to_nl(b))


def sym_mul(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        if aa.is_constant():
            c = aa.const
            if abs(c) <= EPS_COEFF:
                return AffineExpr(0.0)
            return AffineExpr(c * ab.const, {k: c * v for k, v in ab.coeffs.items()}).prune()
        if ab.is_constant():
            c = ab.const
            if abs(c) <= EPS_COEFF:
                return AffineExpr(0.0)
            return AffineExpr(c * aa.const, {k: c * v for k, v in aa.coeffs.items()}).prune()
    return NLBinOp("*", _to_nl(a), _to_nl(b))


def sym_div(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None and ab.is_constant():
        if abs(ab.const) <= 1e-300:
            raise EvaluationError("Division by zero in equation expression")
        inv = 1.0 / ab.const
        return AffineExpr(aa.const * inv, {k: v * inv for k, v in aa.coeffs.items()}).prune()
    return NLBinOp("/", _to_nl(a), _to_nl(b))


def sym_pow(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        if aa.is_constant() and ab.is_constant():
            node = NLBinOp("**", NLConst(aa.const), NLConst(ab.const))
            val, _ = node.eval_and_grad([])
            return sym_const(val)
        if ab.is_constant():
            if abs(ab.const) <= EPS_COEFF:
                return AffineExpr(1.0)
            if abs(ab.const - 1.0) <= EPS_COEFF:
                return aa.copy()
    return NLBinOp("**", _to_nl(a), _to_nl(b))


def sym_unary_func(name: str, a: SymExpr) -> SymExpr:
    aa = _as_affine(a)
    if aa is not None and aa.is_constant():
        node = NLConst(aa.const)
        val = NLUnaryOp(name, node)._forward([], {id(node): aa.const})
        return sym_const(val)
    return NLUnaryOp(name, _to_nl(a))


def sym_signpower(a: SymExpr, b: SymExpr) -> SymExpr:
    """Symbolic signpower(x, p); as in GAMS, p must be a positive constant."""
    aa, ab = _as_affine(a), _as_affine(b)
    if ab is None or not ab.is_constant() or not ab.const > 0.0:
        raise EvaluationError("signpower() needs a constant exponent above 0 inside an equation")
    if aa is not None and aa.is_constant():
        return sym_const(math.copysign(math.pow(abs(aa.const), ab.const), aa.const))
    return NLBinOp("signpower", _to_nl(a), NLConst(ab.const))


def sym_minmax(name: str, args: list[SymExpr]) -> SymExpr:
    """Symbolic min/max across 2+ arguments (evaluates to constant if all args are constant)."""
    if not args:
        raise EvaluationError(f"{name}() requires at least one argument")
    acc = args[0]
    for nxt in args[1:]:
        aa, ab = _as_affine(acc), _as_affine(nxt)
        if aa is not None and ab is not None and aa.is_constant() and ab.is_constant():
            val = min(aa.const, ab.const) if name == "min" else max(aa.const, ab.const)
            acc = sym_const(val)
        else:
            acc = NLBinOp(name, _to_nl(acc), _to_nl(nxt))
    return acc


def sym_smooth_min(name: str, r: SymExpr, s: SymExpr, mu: SymExpr) -> SymExpr:
    """Symbolic ncpvupow / ncpvusin; the smoothing parameter must not depend on variables."""
    am = _as_affine(mu)
    if am is None or not am.is_constant():
        raise EvaluationError(f"{name}() smoothing parameter must be constant inside an equation")
    ar, as_ = _as_affine(r), _as_affine(s)
    if ar is not None and as_ is not None and ar.is_constant() and as_.is_constant():
        return sym_const(smooth_min(name, ar.const, as_.const, am.const)[0])
    if not am.const >= 0.0:
        raise EvaluationError(f"{name}() requires a smoothing parameter mu >= 0, got {am.const}")
    return NLSmoothMin(name, _to_nl(r), _to_nl(s), am.const)


def sym_smooth_unary(name: str, x: SymExpr, s: SymExpr) -> SymExpr:
    """Symbolic sllog10 / sqlog10 / slrec / sqrec; the smoothing parameter must be a positive constant."""
    as_ = _as_affine(s)
    if as_ is None or not as_.is_constant():
        raise EvaluationError(f"{name}() smoothing parameter must be constant inside an equation")
    if not (as_.const > 0.0 and math.isfinite(as_.const)):
        raise EvaluationError(f"{name}() requires a finite smoothing parameter s > 0, got {as_.const}")
    ax = _as_affine(x)
    if ax is not None and ax.is_constant():
        return sym_const(smooth_unary_value(name, ax.const, as_.const))
    return NLSmoothUnary(name, _to_nl(x), as_.const)


def sym_binary_func(name: str, a: SymExpr, b: SymExpr) -> SymExpr:
    """Symbolic binary function such as arctan2(y, x) or binomial(n, k)."""
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None and aa.is_constant() and ab.is_constant():
        left, right = NLConst(aa.const), NLConst(ab.const)
        val = NLBinOp(name, left, right)._forward([], {id(left): aa.const, id(right): ab.const})
        return sym_const(val)
    return NLBinOp(name, _to_nl(a), _to_nl(b))


def sym_sum(first: SymExpr, rest: list[tuple[str, SymExpr]]) -> SymExpr:
    """Fold a +/- chain left to right, accumulating affine terms in place (linear, not quadratic, time)."""
    acc = first
    owned = False
    for op, term in rest:
        aa, at = _as_affine(acc), _as_affine(term)
        if aa is None or at is None:
            acc = sym_add(acc, term) if op == "+" else sym_sub(acc, term)
            owned = False
            continue
        if not owned:
            acc = aa = aa.copy()
            owned = True
        sign = 1.0 if op == "+" else -1.0
        aa.const += sign * at.const
        for k, v in at.coeffs.items():
            nv = aa.coeffs.get(k, 0.0) + sign * v
            if nv == 0.0:
                aa.coeffs.pop(k, None)
            else:
                aa.coeffs[k] = nv
    return acc


def format_affine_equation(
    coeffs: dict[int, float],
    rhs: float,
    sense: str,
    var_names: list[str],
    max_terms: int = 12,
    full_precision: bool = False,
) -> str:
    """Format a linear equation nicely for GAMS listing or .to_gams() output."""
    parts: list[str] = []
    items = list(coeffs.items())
    for idx, (col, c) in enumerate(items[:max_terms]):
        name = var_names[col]
        sign = "+" if c >= 0 else "-"
        ac = abs(c)
        if full_precision:
            coef_str = "" if ac == 1.0 else f"{repr(ac)}*"
        else:
            coef_str = "" if abs(ac - 1.0) < 1e-12 else f"{ac:g}*"
        if idx == 0:
            prefix = "-" if c < 0 else ""
            parts.append(f"{prefix}{coef_str}{name}")
        else:
            parts.append(f" {sign} {coef_str}{name}")
    if len(items) > max_terms:
        parts.append(f" + ... ({len(items) - max_terms} more terms)")
    lhs_str = "".join(parts) if parts else "0"
    rhs_str = repr(rhs) if full_precision else f"{0.0 if abs(rhs) < 1e-15 else rhs:g}"
    return f"{lhs_str} {sense} {rhs_str}"
