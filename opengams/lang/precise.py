"""High-precision value of an expression graph, to certify solutions where floats would cancel.

The graph has to be the expression as written. Once ``1e16 + 1`` is folded to a float, the 1 is lost.
"""

from __future__ import annotations

import math
from decimal import Context, Decimal, localcontext
from typing import Optional, Sequence

from opengams.errors import EvaluationError
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLSmoothMin, NLUnaryOp, NLVar

# A value counts as known if its uncertainty is far below the tolerance of 1e-6 it is compared with
_KNOWN = 1e-9
_ERRORS = (EvaluationError, ArithmeticError, ValueError)


class _Unsupported(Exception):
    """A function that decimal does not provide."""


def precise_value(root: NLNode, x: Sequence[float]) -> Optional[float]:
    """The value of the graph at x, rounded once at the end; None if it cannot be determined.

    Columns from len(x) on are variables that are not in the model, because their coefficients cancelled. The
    value must not depend on them.
    """
    order = _post_order(root)
    absent = {node.col for node in order if isinstance(node, NLVar) and node.col >= len(x)}
    if not absent:
        return _value(order, x)
    ends = [_value(order, [*x, *[fill] * (max(absent) + 1 - len(x))]) for fill in (0.0, 1.0)]
    if ends[0] is None or ends[1] is None or abs(ends[0] - ends[1]) > _KNOWN:
        return None
    return ends[0]


def _post_order(root: NLNode) -> list[NLNode]:
    order: list[NLNode] = []
    seen: set[int] = set()
    stack = [(root, False)]
    while stack:
        node, expanded = stack.pop()
        if expanded:
            order.append(node)
        elif id(node) not in seen:
            seen.add(id(node))
            stack.append((node, True))
            stack.extend((child, False) for child in node.children())
    return order


def _value(order: list[NLNode], x: Sequence[float]) -> Optional[float]:
    try:
        digits = 60
        value, top = _decimal(order, x, digits)
        # Every product can raise an error by the largest magnitude, so carry digits for several of them
        while 4 * top + 40 > digits:
            digits = 4 * top + 60
            value, top = _decimal(order, x, digits)
        if top > 8 and abs(value - _decimal(order, x, 2 * digits)[0]) > _KNOWN:
            return None
        result = float(value)
    except _Unsupported:
        return _float(order, x)
    except _ERRORS:
        return None
    return result if math.isfinite(result) else None


def _decimal(order: list[NLNode], x: Sequence[float], digits: int) -> tuple[Decimal, int]:
    """The value with so many digits, and the largest decimal exponent on the way."""
    values: dict[int, Decimal] = {}
    top = 0
    with localcontext(Context(prec=digits)):
        for node in order:
            if isinstance(node, NLConst):
                value = Decimal(node.value)
            elif isinstance(node, NLVar):
                value = Decimal(x[node.col])
            elif isinstance(node, NLUnaryOp):
                value = _unary(node.op, values[id(node.arg)])
            elif isinstance(node, NLBinOp):
                value = _binary(node, values[id(node.left)], values[id(node.right)])
            else:
                raise _Unsupported(type(node).__name__)
            if value and value.adjusted() > top:
                top = value.adjusted()
            values[id(node)] = value
    return values[id(order[-1])], top


def _unary(op: str, v: Decimal) -> Decimal:
    if op == "-":
        return -v
    if op == "+":
        return +v
    if op == "sqr":
        return v * v
    if op == "abs":
        return abs(v)
    if op == "sqrt":
        return v.sqrt()
    if op == "exp":
        return v.exp()
    if op in ("log", "log10", "log2"):
        if v <= 0:
            raise EvaluationError(f"Domain error in {op}({v})")
        return v.ln() if op == "log" else v.log10() if op == "log10" else v.ln() / Decimal(2).ln()
    if op == "sigmoid":
        return 1 / (1 + (-v).exp())
    raise _Unsupported(op)


def _binary(node: NLBinOp, a: Decimal, b: Decimal) -> Decimal:
    op = node.op
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        return a / b
    if op == "min":
        return min(a, b)
    if op == "max":
        return max(a, b)
    if op == "**":
        if not a or not b:
            if b < 0:
                raise EvaluationError(f"Division by zero in 0 ** {b}")
            return Decimal(0 if b else 1)
        if a < 0:  # as in evaluation with floats
            if abs(b - round(b)) >= Decimal("1e-12"):
                raise EvaluationError(f"Negative base ({a}) raised to non-integer exponent ({b})")
            b = Decimal(round(b))
        return a**b
    if isinstance(node, NLSmoothMin):
        mu = Decimal(node.mu)
        if abs(a - b) >= mu:
            return min(a, b)
        if op == "ncpvupow":
            zz = ((a - b) / mu) ** 2
            return (a + b - mu * (3 + zz * (6 - zz)) / 8) / 2
    raise _Unsupported(op)


def _float(order: list[NLNode], x: Sequence[float]) -> Optional[float]:
    """The value with floats, if a bound on their rounding shows that this is accurate enough."""
    values: dict[int, float] = {}
    adjoints: dict[int, float] = {id(order[-1]): 1.0}
    error = 0.0
    try:
        for node in order:
            values[id(node)] = node._forward(x, values)  # type: ignore[arg-type]
        for node in reversed(order):
            adjoint = adjoints.get(id(node), 0.0)
            if not isinstance(node, (NLConst, NLVar)):
                error += 2.0 * abs(adjoint) * math.ulp(values[id(node)])
            node._backward(adjoint, values, adjoints, {})
    except _ERRORS:
        return None
    return values[id(order[-1])] if error <= _KNOWN else None
