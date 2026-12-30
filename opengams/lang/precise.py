"""Interval arithmetic that decides whether an equation holds at a point, where floats would cancel.

Every operation rounds the lower end of its result down and the upper end up, so the true value always lies in the
interval. What this cannot narrow down with ``PRECISIONS`` digits stays wide, and the caller must not decide on it.

The graph has to be the expression as written. Once ``1e16 + 1`` is folded to a float, the 1 is lost.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow
from fractions import Fraction
from typing import Callable, Container, Mapping, Optional, Sequence, Union

from opengams.errors import OpenGAMSError
from opengams.lang.ad import (
    SMOOTH_MIN_FUNCS,
    SMOOTH_UNARY_DEFAULTS,
    SMOOTH_UNARY_FUNCS,
    NLAbsent,
    NLBinOp,
    NLConst,
    NLFunction,
    NLNode,
    NLSmoothMin,
    NLSmoothUnary,
    NLUnaryOp,
    NLVar,
    digamma,
    smooth_min,
    smooth_unary_value,
)

Interval = tuple[float, float]
_Range = tuple[Decimal, Decimal]
_Term = Union[int, tuple]
_Errors = tuple[float, float, float]  # from numbers that floats lose; from those they round; the latter relative to the value
_Form = tuple[_Range, dict[int, _Range]]  # constant and coefficients of variables that are only known as ranges

UNKNOWN: Interval = (-math.inf, math.inf)
PRECISIONS = (40, 128)  # digits; the second only where the first leaves too much open
_SHARP = Decimal("1e-20")  # an interval this narrow needs no more digits
_NOTHING = Decimal("1e-60")  # no two numbers made of a few floats differ by so little
_SIXTY = Context(prec=60)
_KNOWN = 1e-9  # and one this narrow stands for a number

_ZERO, _HALF, _ONE, _TWO = Decimal(0), Decimal("0.5"), Decimal(1), Decimal(2)
_ANY = Decimal("-inf"), Decimal("inf")
_LARGEST_LOG = {"log": Decimal(746), "log2": Decimal(1075), "log10": Decimal(324)}  # of any positive float
_EXACTLY: _Errors = (0.0, 0.0, 0.0)
_EXP_MAX = 711  # exp, sinh and cosh of more overflow a float
_TINY = Decimal("1e-400")  # bounds what underflows a float by far
_PI = (Decimal("3.14159265358979323846264338327950288419716939937510"), Decimal("3.14159265358979323846264338327950288419716939937511"))
_INVERSE_E = Decimal("0.3678794411714423215955237701614608674459")  # the maximum of entropy, rounded up
_BELOW_INVERSE_E = Decimal("0.3678794411714423215955237701614608674458")
_EXACT = Context(prec=5000)  # more digits than any float or sum of two floats has
_LIBM = Decimal(2) ** -49  # generous bound on the relative error of the functions of the C library

_COARSE = Decimal(2) ** -44  # the same for gamma, whose error grows with its argument


# Exact values of functions that are otherwise known as floats only. A parameter without an entry is 0
_AT_ZERO = {"sin": Decimal(0), "cos": Decimal(1), "tan": Decimal(0), "arctan": Decimal(0), "arcsin": Decimal(0), "errorf": Decimal("0.5")}


class _Undecided(Exception):
    """The value is undefined, too large, or not covered by the rules below."""


def precise_interval(root: NLNode, x: Sequence[Union[float, Interval]]) -> Interval:
    """An interval that contains the value of the graph at x; ``UNKNOWN`` if nothing can be said.

    An entry of x may be an interval, and an ``NLAbsent`` is one: then all values of the variable are covered.
    """
    found = _evaluate(root, x)
    return UNKNOWN if found is None else (_outward(found[0], -math.inf), _outward(found[1], math.inf))


def precise_gradient(root: NLNode, x: Sequence[float]) -> Optional[dict[int, float]]:
    """Differentiate the written graph, taking the endpoint nearest zero for each slope."""
    return precise_row(root, x)[1]


def precise_row(
    root: NLNode, x: Sequence[float], tol: Optional[float] = None,
) -> tuple[Interval, Optional[dict[int, float]]]:
    """Reuse the directed forward pass. With tol, only differentiate if the zero test needs it."""
    order = _post_order(root)
    for digits in PRECISIONS:
        try:
            rules = _Rules(digits)
            values: dict[int, _Range] = {}
            forms: dict[int, _Form] = {}
            domains: dict[int, _Range] = {}
            active: set[int] = set()
            for node in order:
                if isinstance(node, NLAbsent):  # any of its values, as in the residual; it has no slope of its own
                    values[id(node)] = domains[node.col] = Decimal(node.lower), Decimal(node.upper)
                    forms[id(node)] = (_ZERO, _ZERO), {node.col: (_ONE, _ONE)}
                elif isinstance(node, NLVar):
                    values[id(node)] = (Decimal(x[node.col]),) * 2
                    active.add(id(node))
                else:
                    form = rules.linear(node, values, forms) if forms else None
                    if form is None:
                        values[id(node)] = rules.constant(node, values, {})
                    else:  # w - w is 0 here too
                        forms[id(node)], value = form, form[0]
                        for col, factor in form[1].items():
                            value = rules.add(value, rules.mul(factor, domains[col]))
                        values[id(node)] = value
                    if any(id(child) in active for child in node.children()):
                        active.add(id(node))
            low, high = values[id(root)]
            if digits != PRECISIONS[-1] and high - low > _SHARP:
                continue
            interval = _outward(low, -math.inf), _outward(high, math.inf)
            if tol is not None and (low == high == 0 or interval[0] > tol or interval[1] < -tol):
                return interval, {}
            unknown: set[int] = set()
            adj = {id(root): (_ONE, _ONE)}
            grad: dict[int, _Range] = {}
            for node in reversed(order):
                if id(node) not in adj:
                    continue
                g = adj.pop(id(node))
                if not (g[0] or g[1]):  # nothing below it counts
                    continue
                if isinstance(node, NLVar):
                    grad[node.col] = rules.add(grad[node.col], g) if node.col in grad else g
                    continue
                args = [values[id(child)] for child in node.children()]
                for i, child in enumerate(node.children()):
                    key = id(child)
                    if key in active:
                        try:
                            term = rules.mul(g, rules.partial(node, args, i, values[id(node)]))
                        except (_Undecided, ArithmeticError, ValueError):
                            if digits != PRECISIONS[-1]:
                                raise
                            # An undefined partial (e.g. sqrt at zero) invalidates every
                            # path to these columns, including other occurrences of them.
                            unknown.update(col for col in child.referenced_vars() if col >= 0)
                            continue
                        adj[key] = rules.add(adj[key], term) if key in adj else term
            result = {}
            for col, (low, high) in grad.items():
                if low > 0 or high < 0:
                    result[col] = _outward(low, -math.inf) if low > 0 else _outward(high, math.inf)
                elif low != high:
                    if digits != PRECISIONS[-1]:
                        raise _Undecided
                    result[col] = 0.0  # its size is unknown: it earns nothing
            for col in unknown:
                result[col] = 0.0
            return interval, result
        except (_Undecided, ArithmeticError, ValueError):
            continue
    return precise_interval(root, x), None


def seen_slopes(root: NLNode, x: Sequence[float], slopes: Mapping[int, float]) -> Optional[dict[int, float]]:
    """The given slopes if a small step along the variable shows them in the exact value of the graph, else 0.

    If terms cancel, the value does not follow the variable, whatever slope floats give. None if x has no value.
    """
    open_slopes = {col: g for col, g in slopes.items() if g and math.isfinite(g)}
    if not open_slopes:
        return {}
    low, high = precise_interval(root, x)
    if not (math.isfinite(low) and math.isfinite(high)):
        return None
    found, point = dict.fromkeys(open_slopes, 0.0), list(x)
    for col, g in open_slopes.items():
        for step in (1e-9, -1e-9):  # at a kink or the end of a domain one side is enough
            point[col] = x[col] + step * max(1.0, abs(x[col]))
            a, b = precise_interval(root, point)
            if max(a - high, low - b) >= 0.5 * abs(g * (point[col] - x[col])):
                found[col] = g
                break
        point[col] = x[col]
    return found


def precise_value(root: NLNode, x: Sequence[Union[float, Interval]]) -> Optional[float]:
    """The value of the graph at x if it is known, else None."""
    return middle(precise_interval(root, x))


def affine_intervals(root: NLNode, fixed: Mapping[int, float]) -> Optional[tuple[Interval, dict[int, Interval]]]:
    """Constant and coefficients of a graph that is affine in its variables; None if that cannot be shown.

    ``fixed`` gives the values of variables that count as constants.
    """
    found: Optional[_Form] = None
    for digits in PRECISIONS:
        try:
            found = _Rules(digits).affine(_post_order(root), fixed) or found
        except (_Undecided, ArithmeticError, ValueError):
            continue
        # A coefficient around 0 may be none, as in 0.1*x - 0.1*x, or a small one: more digits tell
        if found is not None and all(high - low <= _SHARP for low, high in (found[0], *found[1].values())) and not any(
            low < 0 < high for low, high in found[1].values()
        ):
            break
    if found is None:
        return None
    constant, *factors = ((_outward(low, -math.inf), _outward(high, math.inf)) for low, high in (found[0], *found[1].values()))
    return constant, dict(zip(found[1], factors))


def written_numbers(root: NLNode) -> Optional[tuple[dict[int, Fraction], dict[int, Interval]]]:
    """The coefficients of an affine graph, with its constant under column -1, for numbers that are not rational; None if it
    is not affine.

    Numbers count as the decimals they are written as, and results have 60 digits. No two results made of a few such
    numbers differ by so little, so what cancels to within that is 0, and sqrt(2)*sqrt(2) is 2. What is known less well,
    such as a sine, is returned as an interval instead. Variables that are not part of the model are left out.
    """
    try:
        form = _WrittenRules(PRECISIONS[-1]).affine(_post_order(root), {})
    except (_Undecided, ArithmeticError, ValueError):
        return None
    if form is None:
        return None
    known: dict[int, Fraction] = {}
    vague: dict[int, Interval] = {}
    for col, (low, high) in ((-1, form[0]), *((col, ends) for col, ends in form[1].items() if col >= 0)):
        gap = high - low
        if low <= 0 <= high and gap <= _NOTHING:
            continue
        if gap <= _NOTHING * min(abs(low), abs(high)):
            known[col] = Fraction(_SIXTY.plus(low))
        else:
            vague[col] = _outward(low, -math.inf), _outward(high, math.inf)
    return known, vague


def rounded(node: NLNode) -> tuple[float, float]:
    """The value of a graph of numbers and basic arithmetic in floats, and a bound on its error.

    That is infinity for anything else, and where a term is lost beside a much larger one.
    """
    if type(node) is NLConst:
        return node.value, 0.0
    if type(node) is not NLBinOp or node.op not in ("+", "-", "*", "/"):
        return 0.0, math.inf
    (a, error), (b, other) = rounded(node.left), rounded(node.right)
    if node.op in ("+", "-"):
        value, error = a + b if node.op == "+" else a - b, error + other
        if a and b and 2.3e-16 * abs(value) > 1e-6 * min(abs(a), abs(b)):  # as in 1e16 + 1, where the 1 is lost
            return value, math.inf
    elif node.op == "*":
        value, error = a * b, abs(a) * other + (abs(b) + other) * error
    elif abs(b) > 2.0 * other:
        value = a / b
        error = 2.0 * (error + abs(value) * other) / abs(b)
    else:
        return 0.0, math.inf
    return value, 1.01 * error + 2.3e-16 * abs(value) + 1e-300


def is_nothing(root: NLNode, written: bool = False) -> bool:
    """Whether a graph without variables is 0, as 1/3 + 1/3 - 2/3 is: all but the last of 128 digits cancel.

    With ``written``, 0.1 is the number that is written, so 0.1 + 0.2 - 0.3 is 0, too.
    """
    try:
        form = (_WrittenRules if written else _Rules)(PRECISIONS[-1]).affine(_post_order(root), {})
    except (_Undecided, ArithmeticError, ValueError):
        return False
    return form is not None and -_NOTHING <= form[0][0] <= 0 <= form[0][1] <= _NOTHING


def absent_bounds(root: NLNode) -> dict[int, Interval]:
    """Bounds of the variables that are written in the equation, but not part of the model, by their negative columns."""
    return {node.col: (node.lower, node.upper) for node in _post_order(root) if isinstance(node, NLAbsent)}


def loses_constants(
    root: NLNode, bounds: Callable[[int], Interval], limit: float, rounding: float, results: Container[int] = ()
) -> bool:
    """Whether constants or coefficients that floats change may change the value of the graph by too much.

    No point is sampled, since a lost factor does not show where its partner vanishes. The largest effect within the
    bounds of the variables is followed through every operation instead; without a bound for it, the answer is yes. For
    numbers that are lost it must stay below ``limit``, for those that are only rounded, such as 1/3, below ``rounding``.
    ``results`` are variables that occur in no other equation, such as an objective. If they are a term of their own,
    rounding only changes their value a little, and nothing cancels against them.
    """
    order = _post_order(root)
    # Most graphs change no number at all, and then the ranges are not needed
    return all(rules.loses(order) and rules.loses(order, bounds, limit, rounding, results) for rules in map(_Rules, PRECISIONS))


def middle(interval: Interval) -> Optional[float]:
    """The number an interval stands for, if it is as narrow as 1e-9 or a few steps between floats."""
    low, high = interval
    if not (math.isfinite(low) and math.isfinite(high) and high - low <= max(_KNOWN, 4.0 * math.ulp(low))):
        return None
    return low if low == high else 0.5 * low + 0.5 * high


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


def _evaluate(root: NLNode, x: Sequence[Union[float, Interval]]) -> Optional[_Range]:
    found: Optional[_Range] = None
    order = None
    for digits in PRECISIONS:
        try:
            rules = _Rules(digits)
            if order is None:
                try:
                    found = rules.tree(root, x)
                except (_Undecided, ArithmeticError, ValueError, RecursionError):
                    order = _post_order(root)
            if order is not None:
                found = rules.run(order, x)
        except (_Undecided, ArithmeticError, ValueError):
            continue
        if found[0] == found[1] or found[1] - found[0] <= _SHARP:
            break
    return found


def _outward(value: Decimal, direction: float) -> float:
    """The float next to value on the side of ``direction``."""
    nearest = float(value)
    wrong = Decimal(nearest) > value if direction < 0.0 else Decimal(nearest) < value
    return math.nextafter(nearest, direction) if wrong else nearest


def _gap(value: float, exact: _Range) -> float:
    if exact[0] == exact[1] == value:  # also where both are infinite
        return 0.0
    return float(max(abs(end - Decimal(value)) for end in exact))


def _times(a: float, b: float) -> float:
    return a * b if a and b else 0.0  # no error stays none, whatever multiplies it


def _all_errors(op: str, ranges: Sequence[_Range], found: Sequence[_Errors], square: bool = False) -> _Errors:
    """The errors of an operation, of which some keep relative errors relative. ``square``: a product of equal factors."""
    lost, rounded, shares = (list(errors) for errors in zip(*found))
    share = extra = 0.0
    if any(shares) or any(rounded):
        sizes = [float(max(map(abs, ends))) for ends in ranges]
        exponent = 2.0 if square else sizes[1] if op == "**" and float(ranges[1][0]) == float(ranges[1][1]) > 0.0 else 0.0
        if op in ("*", "/"):
            share, shares = sum(shares), []
        elif op in _LARGEST_LOG:  # log(u*(1 + share)) = log(u) + share
            extra, shares = 1.5 * shares[0], []
        elif op == "exp" and rounded[0] + _times(shares[0], sizes[0]) < math.inf:
            share, shares, rounded = rounded[0] + _times(shares[0], sizes[0]), [], [0.0]
        elif op in ("min", "max", "abs", "sqrt"):
            share, shares = max(shares), []
        elif op == "**" and sizes[1] < math.inf and (ranges[0][0] >= 0 or exponent and not (shares[1] or rounded[1])):
            # No positive float has a logarithm beyond 745. A rounded exponent is not 0, so that 0 stays 0 as well
            share, shares = sizes[1] * shares[0] + 745.0 * (sizes[1] * shares[1] + rounded[1]), []
            rounded[1] = 0.0
        if not shares and 1.0 <= exponent < 1e3 and rounded[0] < 1e-3 / exponent:
            # n*|u|**(n - 1)*error <= n*error*(1 + |u|**n): a small error, and a small relative one
            extra = 1.1 * exponent * rounded[0]
            share, rounded = share + extra, [0.0, 0.0]
        rounded = [error + _times(part, size) for error, part, size in zip(rounded, shares, sizes)] if shares else rounded
    return _amplified(op, ranges, lost), _amplified(op, ranges, rounded) + extra, share


def _amplified(op: str, ranges: Sequence[_Range], errors: Sequence[float]) -> float:
    """How far the result of an operation may be off if its operands in these ranges are; infinity if that is not known."""
    if not any(errors):
        return 0.0
    ends = [(_outward(low, -math.inf) - error, _outward(high, math.inf) + error) for (low, high), error in zip(ranges, errors)]
    sizes = [max(map(abs, end)) for end in ends]
    (low, high), size, error = ends[0], sizes[0], errors[0]
    least = 0.0 if low <= 0.0 <= high else min(abs(low), abs(high))
    if op == "*":
        return _times(size, errors[1]) + _times(sizes[1], error)
    if op in ("min", "max", *SMOOTH_MIN_FUNCS):
        return max(errors[:2])
    if op in ("abs", "sin", "cos", "arctan", "sigmoid", "tanh", "errorf"):  # none is steeper than 1
        return error
    try:
        if op == "/":
            divisor = 0.0 if ends[1][0] <= 0.0 <= ends[1][1] else min(map(abs, ends[1]))
            return (error + _times(size, errors[1]) / divisor) / divisor
        if op == "exp":
            return _times(math.exp(high), error)
        if op in ("sinh", "cosh"):
            return _times(math.cosh(size), error)
        if op == "sqrt":
            return min(math.sqrt(error), error / math.sqrt(low) if low > 0.0 else math.inf)
        if op in ("log", "log2", "log10"):
            return 1.5 * error / low if low > 0.0 else math.inf
        if op == "entropy":
            return _times(1.0 + max(abs(math.log(low)), abs(math.log(high))), error) if low > 0.0 else math.inf
        if op in SMOOTH_UNARY_FUNCS:
            s_lo, s_hi = ends[1] if len(ends) > 1 else (SMOOTH_UNARY_DEFAULTS[op], SMOOTH_UNARY_DEFAULTS[op])
            s_err = errors[1] if len(errors) > 1 else 0.0
            if s_lo > 0.0 and math.isfinite(s_lo) and math.isfinite(s_hi):
                ln10 = math.log(10.0)
                gap = max(0.0, s_hi - low)
                x_eff = max(low, s_lo)
                if op == "sllog10":
                    ds = _times(gap / (s_lo * s_lo * ln10), s_err) if s_err else 0.0
                    return 1.000001 * (_times(1.0 / (x_eff * ln10), error) + ds)
                if op == "sqlog10":
                    df_dx = 1.0 / (low * ln10) if low >= s_hi else (1.0 + gap / s_lo) / (s_lo * ln10)
                    ds = _times((gap / s_lo) ** 2 / (s_lo * ln10), s_err) if s_err else 0.0
                    return 1.000001 * (_times(df_dx, error) + ds)
                if op == "slrec":
                    ds = _times(2.0 * gap / (s_lo * s_lo * s_lo), s_err) if s_err else 0.0
                    return 1.000001 * (_times((1.0 / x_eff) / x_eff, error) + ds)
                df_dx = (1.0 / low) / low if low >= s_hi else (1.0 + 2.0 * gap / s_lo) / (s_lo * s_lo)
                ds = _times(3.0 * (gap / s_lo) ** 2 / (s_lo * s_lo), s_err) if s_err else 0.0
                return 1.000001 * (_times(df_dx, error) + ds)
            return math.inf
        if op == "arctan2":
            y_lo, y_hi = ends[0]
            x_lo, x_hi = ends[1]
            if not (y_lo <= 0.0 <= y_hi and x_lo <= 0.0):
                min_y = 0.0 if y_lo <= 0.0 <= y_hi else min(abs(y_lo), abs(y_hi))
                min_x = 0.0 if x_lo <= 0.0 <= x_hi else min(abs(x_lo), abs(x_hi))
                r_min = math.hypot(min_y, min_x)
                if r_min > 0.0:
                    return 1.000001 * (errors[0] + errors[1]) / r_min
            return math.inf
        if op == "loggamma":
            if 0.0 < low and high < 1e300:
                return _times(1.000001 * max(abs(digamma(low)), abs(digamma(high))), error)
            return math.inf
        if op == "gamma":
            if 0.0 < low and high <= 170.0:
                return _times(
                    1.000001 * max(math.gamma(low), math.gamma(high)) * max(abs(digamma(low)), abs(digamma(high))),
                    error,
                )
            return math.inf
        if op == "binomial":
            n_lo, n_hi = ends[0]
            k_lo, k_hi = ends[1]
            d_lo, d_hi = n_lo - k_hi, n_hi - k_lo
            if n_lo > -1.0 and k_lo > -1.0 and d_lo > -1.0 and n_hi <= 170.0:
                b_max = math.exp(max(math.lgamma(n_lo + 1.0), math.lgamma(n_hi + 1.0)) + 0.25)
                pn = max(abs(digamma(n_lo + 1.0)), abs(digamma(n_hi + 1.0)))
                pk = max(abs(digamma(k_lo + 1.0)), abs(digamma(k_hi + 1.0)))
                pd = max(abs(digamma(d_lo + 1.0)), abs(digamma(d_hi + 1.0)))
                return 1.000001 * b_max * (_times(pn + pd, errors[0]) + _times(pd + pk, errors[1]))
            return math.inf
        if op in ("**", "signpower"):
            first, last = ends[1]
            if not errors[1] and first == last and (op == "signpower" or first == round(first)) and not 0.0 < first < 1.0:
                if not first:
                    return 0.0 if op == "**" else math.inf  # signpower(x, 0) is the sign
                return _times(abs(first) * (size if first >= 1.0 else least) ** (first - 1.0), error)
            if low > 0.0:
                logs = math.log(low), math.log(high)
                top = math.exp(max(_times(power, log) for power in ends[1] for log in logs))
                return _times(top, _times(max(map(abs, logs)), errors[1]) + _times(sizes[1], error) / low)
    except (ArithmeticError, ValueError, OpenGAMSError):
        pass
    return math.inf


@dataclass
class _Part:
    """constant + factors*terms, each number as floats compute it and as an interval.

    The terms are variables, by their columns, and nonlinear operations, by tuples.
    """

    value: float
    exact: _Range
    factors: dict[_Term, tuple[float, _Range]] = field(default_factory=dict)
    peak: float = 0.0  # largest constant on the way, beside which floats lose the digits of what is added


class _Rules:
    """The range of every operation over intervals, with so many digits."""

    def __init__(self, digits: int) -> None:
        self.remaining = 256
        traps = [DivisionByZero, InvalidOperation, Overflow]
        self.down = Context(prec=digits, rounding=ROUND_FLOOR, traps=traps)
        self.up = Context(prec=digits, rounding=ROUND_CEILING, traps=traps)
        self.logs: dict[_Term, _Part] = {}  # what the terms that are logarithms take the logarithm of
        self.terms: dict[_Term, tuple[_Range, _Errors]] = {}  # range and errors of the terms of ``loses``

    def affine(self, order: list[NLNode], fixed: Mapping[int, float]) -> Optional[_Form]:
        """The last node as a linear form of all variables. Other nodes may be unknown as long as they cancel."""
        values: dict[int, _Range] = {}
        forms: dict[int, _Form] = {}
        uses = Counter(id(child) for node in order for child in node.children())
        for node in order:
            key, children = id(node), node.children()
            if isinstance(node, NLVar) and node.col not in fixed:
                forms[key] = (_ZERO, _ZERO), {node.col: (_ONE, _ONE)}
                continue
            if any(id(child) in forms for child in children):
                form = None
                if all(id(child) in forms or id(child) in values for child in children):
                    form = self.linear(node, values, forms, reuse=uses[id(children[0])] == 1)
                    if form is None and isinstance(node, NLBinOp) and node.op == "**" and id(node.right) in values:
                        power = values[id(node.right)]
                        if power[0] == power[1] and power[0] in (_ZERO, _ONE):
                            form = forms[id(node.left)] if power[0] else ((_ONE, _ONE), {})
                if form is not None and form[1]:
                    forms[key] = form
                    continue
                if form is not None:
                    values[key] = form[0]
                    continue
            elif all(id(child) in values for child in children):
                try:
                    values[key] = self.constant(node, values, fixed)
                    continue
                except (_Undecided, ArithmeticError, ValueError):
                    pass
            # What is not known, such as a product of variables, counts only if it is not multiplied by 0
            if isinstance(node, NLBinOp) and node.op == "*" and any(
                values.get(id(child)) in ((_ZERO, _ZERO),) for child in children
            ):
                values[key] = _ZERO, _ZERO
        last = id(order[-1])
        return forms.get(last) or ((values[last], {}) if last in values else None)

    def loses(
        self, order: list[NLNode], bounds: Optional[Callable[[int], Interval]] = None, limit: float = 0.0, rounding: float = 0.0,
        results: Container[int] = (),
    ) -> bool:
        """Follow constants and coefficients in floats and in intervals; without bounds, any difference counts."""
        parts: dict[int, _Part] = {}
        keys: dict[int, _Term] = {}  # equal for equal expressions
        names: dict[tuple, _Term] = {}
        uses = Counter(id(child) for node in order for child in node.children())
        plus, minus = _Part(1.0, (_ONE, _ONE)), _Part(-1.0, (-_ONE, -_ONE))
        try:
            for node in order:
                nodes = node.children()
                children = [parts[id(child)] for child in nodes]
                op = node.name if isinstance(node, NLFunction) else getattr(node, "op", "")
                if isinstance(node, NLVar):
                    keys[id(node)] = node.col
                    if bounds is not None:
                        low, high = (node.lower, node.upper) if isinstance(node, NLAbsent) else bounds(node.col)
                        self.terms[node.col] = (Decimal(low), Decimal(high)), _EXACTLY
                    parts[id(node)] = _Part(0.0, (_ZERO, _ZERO), {node.col: (1.0, (_ONE, _ONE))})
                    continue
                name = (op, getattr(node, "mu", None), getattr(node, "s", None),
                        node.value if isinstance(node, NLConst) else None,
                        *(keys[id(child)] for child in nodes))
                keys[id(node)] = names.setdefault(name, ("", len(names)))
                if not any(child.factors for child in children):
                    exact = self.constant(node, {id(c): p.exact for c, p in zip(nodes, children)}, {})
                    if isinstance(node, NLConst):
                        value = node.value
                    elif isinstance(node, NLFunction):
                        if op in SMOOTH_UNARY_FUNCS:
                            s = children[1].value if len(children) > 1 else SMOOTH_UNARY_DEFAULTS[op]
                            value = smooth_unary_value(op, children[0].value, s)
                            if not math.isfinite(value):
                                raise _Undecided(f"non-finite {op}")
                        elif op in SMOOTH_MIN_FUNCS:
                            mu = children[2].value if len(children) > 2 else 0.0
                            value = smooth_min(op, children[0].value, children[1].value, mu)[0]
                            if not math.isfinite(value):
                                raise _Undecided(f"non-finite {op}")
                        else:
                            value = node.value
                    else:
                        value = node._forward([], {id(c): p.value for c, p in zip(nodes, children)})
                    part = _Part(value, exact)
                elif op in ("+", "-"):
                    if op == "-" or len(children) == 1:  # also a copy, as a sum may grow its first operand in place
                        children[-1] = self.scaled(children[-1], minus if op == "-" else plus, "*")
                    part = self.summed(*children, reuse=uses[id(nodes[0])] == 1) if len(children) > 1 else children[0]
                elif op in ("*", "/") and not children[1].factors:
                    part = self.scaled(*children, op)
                elif op == "*" and not children[0].factors:
                    part = self.scaled(children[1], children[0], op)
                else:
                    part = self.term(node, op, children, [keys[id(child)] for child in nodes], names, bounds is not None)
                parts[id(node)] = part
            written = Counter(col for node in order if isinstance(node, NLVar) for col in uses[id(node)] * [node.col])
            once = {col for col, count in written.items() if count == 1 and col in results}
            lost, rounded, _ = self.effect(parts[id(order[-1])], root=True, results=once)
            return not (lost <= limit and rounded <= rounding)
        except (_Undecided, OpenGAMSError, ArithmeticError, ValueError):
            return True

    def term(
        self, node: NLNode, op: str, children: list[_Part], keys: list[_Term], names: dict[tuple, _Term], ranges: bool
    ) -> _Part:
        """A nonlinear operation as a new term. Factors of products are kept apart, so that they can cancel later."""
        nodes: Sequence[NLNode] = node.children()
        square = op == "sqr" or op == "**" and not children[1].factors and children[1].value == 2 and children[1].exact == (_TWO, _TWO)
        if square:
            op, children, keys, nodes = "*", [children[0]] * 2, [keys[0]] * 2, [nodes[0]] * 2
        factors: list[Optional[_Part]] = []
        operands: list[tuple[_Range, _Errors]] = []
        for i, child in enumerate(children):
            factor: Optional[_Part] = None
            operand = (_ONE, _ONE), _EXACTLY
            if op in ("*", "/") and len(child.factors) == 1 and not (child.value or any(child.exact) or child.peak):
                ((keys[i], number),) = child.factors.items()
                factor = _Part(*number)
                operand = self.terms.get(keys[i], operand)
            elif op == "/" and not child.factors:
                keys[i], factor = ("1",), child
            else:
                errors = self.effect(child)
                if not math.isfinite(errors[0]) or any(errors) and not ranges:
                    raise _Undecided("a constant or coefficient is lost")
                if ranges:
                    operand = self.span(child), errors
            factors.append(factor)
            operands.append(operand)
        if op == "*":
            keys.sort(key=repr)
        term = names.setdefault(("term", op, getattr(node, "mu", None), getattr(node, "s", None), *keys), ("", len(names)))
        if ranges and term not in self.terms:
            (a, *rest), found = zip(*operands)
            try:
                if op == "*":
                    span = self.sqr(a) if keys[0] == keys[1] else self.mul(a, rest[0])
                elif op == "/":
                    span = self.div(a, rest[0])
                else:
                    span = self.constant(node, {id(c): r for c, r in zip(nodes, (a, *rest))}, {})
            except (_Undecided, ArithmeticError, ValueError):
                span = _ANY  # but the sign may still be known, such as that of 1/x or x**0.3 for x >= 0
                even = op == "**" and rest[0][0] == rest[0][1] and rest[0][0] % 2 == 0
                if op in ("exp", "cosh") or even or op == "**" and a[0] >= 0 or op == "/" and a[0] >= 0 and rest[0][0] >= 0:
                    span = _ZERO, _ANY[1]
            if op in _LARGEST_LOG:
                self.logs[term] = children[0]
                span = max(span[0], -_LARGEST_LOG[op]), min(span[1], _LARGEST_LOG[op])
            err_ranges = (a, *rest, (Decimal(node.s),) * 2) if isinstance(node, NLSmoothUnary) else (a, *rest)
            err_found = (*found, _EXACTLY) if isinstance(node, NLSmoothUnary) else found
            errors = _all_errors(op, err_ranges, err_found, op == "*" and keys[0] == keys[1])
            if op == "*" and (known := self.times_own_log(keys)) is not None:
                span, errors = (max(span[0], known[0]), span[1]), known[1]
            self.terms[term] = span, errors
        part = _Part(0.0, (_ZERO, _ZERO), {term: (1.0, (_ONE, _ONE))})
        for i, factor in enumerate(factors):
            if factor is not None:
                part = self.scaled(part, factor, op if i else "*")
        return part

    def times_own_log(self, keys: list[_Term]) -> Optional[tuple[Decimal, _Errors]]:
        """The least value and the errors of x*log(b + x/c), if x, b >= 0 and c > 0, as in a cross entropy."""
        for x, log in (keys, keys[::-1]):
            part = self.logs.get(log)
            if part is None or part.factors.keys() != {x} or part.exact[0] < 0 or self.terms[x][0][0] < 0:
                continue
            slope = part.factors[x][1]
            errors, own = self.terms[log][1], self.terms[x][1]
            if slope[0] <= 0 or any((*errors[:1], *own[:2])):
                continue
            # x*log(x/c) >= -c/e. An error in the log matters less than the log itself, unless |log| < 1 and so x < c*e
            c = self.up.divide(_ONE, slope[0])
            return -self.up.multiply(c, _HALF), (0.0, 2.8 * float(c) * errors[1], errors[1] + errors[2] + own[2])
        return None

    def span(self, part: _Part) -> _Range:
        try:
            total = part.exact
            for term, (_, exact) in part.factors.items():
                total = self.add(total, self.mul(exact, self.terms[term][0]))
            return total
        except ArithmeticError:
            return _ANY

    def effect(self, part: _Part, root: bool = False, results: Container[int] = ()) -> _Errors:
        """How far the part may be off, see ``_Errors``."""
        entries = [((_ONE, _ONE), _EXACTLY, part.value, part.exact)]
        entries += [(*self.terms.get(term, (_ANY, _EXACTLY)), *number) for term, number in part.factors.items()
                    if term not in results or _gap(*number) > 1e-12 * abs(number[0])]
        lost = rounded = 0.0
        shares: list[float] = []  # relative errors
        sizes: list[tuple[float, float]] = []  # how far each term may be above and below 0
        for span, errors, value, exact in entries:
            factor, reach = (float(max(map(abs, ends))) for ends in (exact, span))
            if not factor and not value:
                continue
            lost += _times(factor, errors[0])
            rounded += _times(factor, errors[1])
            share, gap = errors[2], _gap(value, exact)
            # The last of 128 digits, as in x/3 - x/3, is no difference
            if gap and not (gap <= 1e-60 and exact[0] <= Decimal(value) <= exact[1]):
                if gap <= 1e-12 * factor:
                    share += gap / factor if gap > 1e-30 * factor else 0.0  # not the last of 40 digits either
                else:
                    lost += _times(gap, reach) if gap <= 1e-15 else math.inf
            shares.append(share)
            above, below = (_times(factor, float(max(end, _ZERO))) for end in (span[1], -span[0]))
            sizes.append((above, below) if value > 0 or not value and exact[1] > 0 else (below, above))
        # sqr(x) + 1e16 - 1e16 has no wrong constant, but sqr(x) is gone
        if part.peak and not abs(part.value) >= 1e-6 * part.peak and any(isinstance(term, tuple) for term in part.factors):
            digits = part.peak * 2.0**-52
            lost += digits if digits <= _KNOWN else math.inf
        if not root and (len(sizes) < 2 or not all(any(side) for side in zip(*sizes))):
            return lost, rounded, max(shares, default=0.0)  # nothing cancels
        for i, share in enumerate(shares):
            if share:  # it counts as far as terms of the other sign can cancel the term
                above, below = (sum(size[side] for j, size in enumerate(sizes) if j != i) for side in (0, 1))
                rounded += _times(share, max(min(sizes[i][0], below), min(sizes[i][1], above)))
        # The rest of a term is no larger than the sum itself, which another sum may cancel in turn
        return lost, rounded, max(shares, default=0.0)

    def summed(self, a: _Part, b: _Part, reuse: bool = False) -> _Part:
        factors = a.factors if reuse else dict(a.factors)
        for term, (value, exact) in b.factors.items():
            if term in factors:
                value, exact = factors[term][0] + value, self.add(factors[term][1], exact)
            if value or any(exact):
                factors[term] = value, exact
            else:
                factors.pop(term, None)
        value = a.value + b.value
        return _Part(value, self.add(a.exact, b.exact), factors, max(a.peak, b.peak, abs(a.value), abs(b.value)))

    def scaled(self, a: _Part, by: _Part, op: str) -> _Part:
        def scale(value: float, exact: _Range) -> tuple[float, _Range]:
            if op == "*":
                return value * by.value, self.mul(exact, by.exact)
            return value / by.value, self.div(exact, by.exact)

        value, exact = scale(a.value, a.exact)
        size = abs(by.value) if op == "*" else 1.0 / abs(by.value)
        return _Part(value, exact, {term: scale(*factor) for term, factor in a.factors.items()}, a.peak * size)

    def constant(self, node: NLNode, values: dict[int, _Range], fixed: Mapping[int, float]) -> _Range:
        """The value of a node whose operands are known."""
        if isinstance(node, NLVar):
            return (Decimal(fixed[node.col]),) * 2
        if isinstance(node, NLConst):
            return (Decimal(node.value),) * 2
        if isinstance(node, NLSmoothUnary):
            return self.smooth_unary(node.op, values[id(node.arg)], (Decimal(node.s),) * 2)
        if isinstance(node, NLUnaryOp):
            return self.function(node.op, [values[id(node.arg)]])
        if isinstance(node, NLSmoothMin):
            return self.smooth_min(node.op, values[id(node.left)], values[id(node.right)], (Decimal(node.mu),) * 2)
        if isinstance(node, NLBinOp):
            return self.binary(node.op, values[id(node.left)], values[id(node.right)])
        if isinstance(node, NLFunction) and node.name == "infinite" and math.isinf(node.value):
            return (Decimal(node.value),) * 2
        if isinstance(node, NLFunction):
            value = self.function(node.name, [values[id(arg)] for arg in node.args])
            if node.name in STEP_FUNCTIONS:
                # With floats the argument may be on the other side of a step. Then neither value is wrong
                floats = Decimal(node.value)
                value = min(value[0], floats), max(value[1], floats)
            return value
        raise _Undecided(type(node).__name__)

    def tree(self, node: NLNode, x: Sequence[float | Interval]) -> _Range:
        """Evaluate ordinary trees at a point without building an order and intermediate tables."""
        self.remaining -= 1
        if self.remaining < 0:  # limit recursion and repeated work on shared graphs
            raise _Undecided
        if type(node) is NLConst:
            return (Decimal(node.value),) * 2
        if type(node) is NLVar:
            value = x[node.col]
            if not isinstance(value, tuple):
                return (Decimal(value),) * 2
        if type(node) is NLBinOp:
            right = self.tree(node.right, x)  # same visit order as _post_order
            return self.binary(node.op, self.tree(node.left, x), right)
        if type(node) is NLUnaryOp:
            return self.function(node.op, [self.tree(node.arg, x)])
        raise _Undecided

    def run(self, order: list[NLNode], x: Sequence[Union[float, Interval]]) -> _Range:
        values: dict[int, _Range] = {}
        forms: dict[int, _Form] = {}
        domains: dict[int, _Range] = {}
        for node in order:
            if isinstance(node, NLVar):
                at = (node.lower, node.upper) if isinstance(node, NLAbsent) else x[node.col]
                if isinstance(at, tuple):
                    value = domains[node.col] = Decimal(at[0]), Decimal(at[1])
                    forms[id(node)] = (_ZERO, _ZERO), {node.col: (_ONE, _ONE)}
                else:
                    value = (Decimal(at),) * 2
            elif forms and (form := self.linear(node, values, forms)) is not None:
                forms[id(node)] = form
                value = form[0]
                for col, factor in form[1].items():
                    value = self.add(value, self.mul(factor, domains[col]))
            else:
                value = self.constant(node, values, {})
            values[id(node)] = value
        return values[id(order[-1])]

    def smooth_slope(self, name: str, a: _Range, threshold: _Range) -> _Range:
        # The continuation matches the first derivative at the join.
        one = (_ONE, _ONE)
        base = self.binary("max", a, threshold)
        inverse = self.div(one, base)
        if "log" in name:
            slope = self.div(inverse, self.log((Decimal(10),) * 2))
        else:
            slope = self.div(self.neg(inverse), base)
        if name.startswith("sq") and a[0] < threshold[1]:
            delta = self.div(self.sub(base, a), threshold)
            slope = self.mul(slope, self.add(one, delta if "log" in name else self.add(delta, delta)))
        return slope

    def digamma(self, a: _Range) -> _Range:
        # psi(a) = psi(a + n) - sum 1/(a + k); log(v) - 1/v < psi(v) < log(v) - 1/(2v)
        one, total = (_ONE, _ONE), (_ZERO, _ZERO)
        if a[0] <= 0:
            raise _Undecided("digamma outside the positive axis")
        while a[0] < 30:
            total, a = self.add(total, self.div(one, a)), self.add(a, one)
        log, inverse = self.log(a), self.div(one, a)
        return self.sub(self.sub(log, inverse), total)[0], self.sub(self.sub(log, self.mul((_HALF, _HALF), inverse)), total)[1]

    def partial(self, node: NLNode, args: list[_Range], i: int, value: Optional[_Range] = None) -> _Range:
        one, a = (_ONE, _ONE), args[0]
        if isinstance(node, NLBinOp):
            b = args[1]
            if node.op in ("+", "-"):
                return self.neg(one) if i and node.op == "-" else one
            if node.op == "*":
                return args[1 - i]
            if node.op == "/":
                return self.div(self.div(self.neg(a), b), b) if i else self.div(one, b)
            if node.op == "**":
                if i:
                    return self.mul(value or self.power(a, b), self.log(a))
                if value is not None and a[0] > 0:
                    return self.div(self.mul(b, value), a)
                return self.mul(b, self.power(a, self.sub(b, one)))
            if node.op in ("min", "max"):
                other = args[1 - i]
                if args[i][0] > other[1] or args[i][1] < other[0]:
                    return one if (args[i][0] > other[1]) == (node.op == "max") else (_ZERO, _ZERO)
                return _ZERO, _ONE
            if node.op == "signpower" and i == 0 and b[0] > 0:
                return self.mul(b, self.power(self.abs(a), self.sub(b, one)))
            if node.op == "binomial":
                common = self.digamma(self.add(self.sub(a, b), one))
                own = self.digamma(self.add(args[i], one))
                return self.mul(value or self.binomial(a, b), self.sub(common, own) if i else self.sub(own, common))
            if node.op == "arctan2":
                return self.div(self.neg(a) if i else b, self.add(self.sqr(a), self.sqr(b)))
        smooth = isinstance(node, NLSmoothMin) or isinstance(node, NLFunction) and node.name in SMOOTH_MIN_FUNCS
        if smooth and i < 2:
            mu = (Decimal(node.mu),) * 2 if isinstance(node, NLSmoothMin) else args[2] if len(args) > 2 else (_ZERO, _ZERO)
            t = self.sub(a, args[1])
            if t[0] > mu[1] or t[1] < mu[1].copy_negate():
                return one if (t[1] < 0) == (i == 0) else (_ZERO, _ZERO)
            if mu[0] <= 0:  # includes the kink of the unsmoothed minimum
                return _ZERO, _ONE
            # The derivative is constant beyond either join, even if t straddles it.
            z = self.binary("min", one, self.binary("max", self.neg(one), self.div(t, mu)))
            if (node.op if isinstance(node, NLSmoothMin) else node.name) == "ncpvupow":
                h = self.div(self.mul(z, self.sub((Decimal(3),) * 2, self.sqr(z))), (_TWO, _TWO))
            else:
                h = self.sine(math.sin, self.mul(self.div(_PI, (_TWO, _TWO)), z))
            return self.div(self.add(one, h) if i else self.sub(one, h), (_TWO, _TWO))
        # The original graph retains the smoothing parameter as a second operand.
        if isinstance(node, NLFunction) and node.name in SMOOTH_UNARY_FUNCS and i == 0:
            threshold = args[1] if len(args) > 1 else (Decimal(str(SMOOTH_UNARY_DEFAULTS[node.name])),) * 2
            return self.smooth_slope(node.name, a, threshold)
        if isinstance(node, NLSmoothUnary):
            return self.smooth_slope(node.op, a, (Decimal(node.s),) * 2)
        if isinstance(node, NLUnaryOp):
            if node.op in ("+", "-"):
                return one if node.op == "+" else self.neg(one)
            if node.op == "sqr":
                return self.add(a, a)
            if node.op == "sqrt":
                return self.div((_HALF, _HALF), self.sqrt(a))
            if node.op == "exp":
                return value or self.exp(a)
            if node.op == "log":
                return self.div(one, a)
            if node.op == "sin":
                return self.function("cos", [a])
            if node.op == "cos":
                return self.neg(self.function("sin", [a]))
            if node.op == "tanh":
                return self.sub(one, self.sqr(self.tanh(a)))
            if node.op == "abs" and (a[0] > 0 or a[1] < 0):
                return one if a[0] > 0 else self.neg(one)
            if node.op == "abs":
                return -_ONE, _ONE
            if node.op in ("log2", "log10"):
                return self.div(self.div(one, a), self.log((_TWO if node.op == "log2" else Decimal(10),) * 2))
            if node.op == "tan":
                return self.add(one, self.sqr(self.function("tan", [a])))
            if node.op == "arctan":
                return self.div(one, self.add(one, self.sqr(a)))
            if node.op in ("arcsin", "arccos"):
                slope = self.div(one, self.sqrt(self.sub(one, self.sqr(a))))
                return slope if node.op == "arcsin" else self.neg(slope)
            if node.op == "sigmoid":
                sigmoid = value or self.sigmoid(a)
                return self.mul(sigmoid, self.sub(one, sigmoid))
            if node.op in ("sinh", "cosh"):
                return self.cosh(a) if node.op == "sinh" else self.sinh(a)
            if node.op == "errorf":
                bell = self.exp(self.neg(self.div(self.sqr(a), (_TWO, _TWO))))
                return self.div(bell, self.sqrt(self.mul((_TWO, _TWO), _PI)))
            if node.op == "entropy":
                return self.neg(self.add(self.log(a), one))
            if node.op == "gamma" and a[0] > 0:
                return self.mul(value or self.gamma(a), self.digamma(a))
            if node.op == "loggamma" and a[0] > 0:
                return self.digamma(a)
        raise _Undecided

    def linear(
        self, node: NLNode, values: dict[int, _Range], forms: dict[int, _Form], reuse: bool = False
    ) -> Optional[_Form]:
        """The node as a linear form of the variables that are ranges, so that ``x - x`` is 0; None if it is not.

        ``reuse`` lets a sum grow the form of its first operand in place, which keeps long sums from being copied.
        """
        parts = [forms.get(id(child)) for child in node.children()]
        if parts.count(None) == len(parts):
            return None
        minus = (-_ONE, -_ONE)
        if isinstance(node, NLUnaryOp):
            return parts[0] if node.op == "+" else _each(parts[0], minus, self.mul) if node.op == "-" else None
        if not isinstance(node, NLBinOp):
            return None
        left, right = values.get(id(node.left)), values.get(id(node.right))  # None only where a part is a form
        if node.op in ("+", "-"):
            a, b = parts[0] or (left, {}), parts[1] or (right, {})
            if node.op == "-":
                b = _each(b, minus, self.mul)
            factors = a[1] if reuse else dict(a[1])
            for col, factor in b[1].items():
                if col in factors:
                    factor = self.add(factors[col], factor)
                if factor[0] or factor[1]:
                    factors[col] = factor
                else:
                    factors.pop(col, None)
            return self.add(a[0], b[0]), factors
        if node.op == "*" and None in parts:
            return _each(parts[0], right, self.mul) if parts[1] is None else _each(parts[1], left, self.mul)
        if node.op == "/" and parts[1] is None:
            return _each(parts[0], right, self.div)
        return None

    # -- arithmetic -----------------------------------------------------

    def add(self, a: _Range, b: _Range) -> _Range:
        return self.down.add(a[0], b[0]), self.up.add(a[1], b[1])

    def sub(self, a: _Range, b: _Range) -> _Range:
        return self.down.subtract(a[0], b[1]), self.up.subtract(a[1], b[0])

    def mul(self, a: _Range, b: _Range) -> _Range:
        if a[0] == a[1] and b[0] == b[1]:
            return self.down.multiply(a[0], b[0]), self.up.multiply(a[0], b[0])
        pairs = [(p, q) if p and q else (_ZERO, _ZERO) for p in a for q in b]  # 0 times an unbounded range is 0
        return min(self.down.multiply(p, q) for p, q in pairs), max(self.up.multiply(p, q) for p, q in pairs)

    def div(self, a: _Range, b: _Range) -> _Range:
        if b[0] <= 0 <= b[1]:
            raise _Undecided("division by an interval around 0")
        if a[0] is a[1] and b[0] is b[1] and a[0].is_finite() and b[0].is_finite():
            return self.down.divide(a[0], b[0]), self.up.divide(a[0], b[0])
        return (min(self.down.divide(p, q) for p in a for q in b), max(self.up.divide(p, q) for p in a for q in b))

    def binary(self, op: str, a: _Range, b: _Range) -> _Range:
        if op == "+":
            return self.add(a, b)
        if op == "-":
            return self.sub(a, b)
        if op == "*":
            return self.mul(a, b)
        if op == "/":
            return self.div(a, b)
        if op == "min":
            return min(a[0], b[0]), min(a[1], b[1])
        if op == "max":
            return max(a[0], b[0]), max(a[1], b[1])
        if op == "**":
            return self.power(a, b)
        if op in ("signpower", "arctan2", "binomial"):
            return self.function(op, [a, b])
        raise _Undecided(op)

    def wider(self, low: Decimal, high: Decimal) -> _Range:
        """decimal rounds exp, ln, log10 and sqrt to the nearest number, whatever the rounding mode."""
        return self.down.next_minus(low), self.up.next_plus(high)

    def monotone(self, f: Callable[[Decimal], _Range], a: _Range) -> _Range:
        low = f(a[0])
        return low if a[0] == a[1] else (low[0], f(a[1])[1])

    # -- powers ---------------------------------------------------------

    def power(self, a: _Range, b: _Range) -> _Range:
        if b[0] == b[1] == 0:
            return _ONE, _ONE
        if a[0] == a[1] == 0:
            if b[0] > 0:
                return _ZERO, _ZERO
            raise _Undecided("0 to a power that is not positive")
        n = round(b[0]) if abs(b[0]) < 10**9 else None
        if n is not None and b[0] == b[1] == n:
            return self.integer_power(a, n)
        if a[1] < 0 and n is not None and b[1] - b[0] < _HALF and all(abs(end - n) < Decimal("1e-12") for end in b):
            return self.integer_power(a, n)  # floats round such exponents, too
        if a[0] < 0:
            raise _Undecided("a negative base")
        if a[0] == 0:
            if b[0] <= 0:
                raise _Undecided("a base around 0")
            return _ZERO, max(self.exp(self.mul(b, self.log((a[1], a[1]))))[1], _ZERO)
        return self.exp(self.mul(b, self.log(a)))

    def integer_power(self, a: _Range, n: int) -> _Range:
        if n < 0 and a[0] <= 0 <= a[1]:
            raise _Undecided("division by an interval around 0")
        ends = [self._point_power(end, n) for end in a]
        low, high = min(end[0] for end in ends), max(end[1] for end in ends)
        return (_ZERO if n % 2 == 0 and a[0] < 0 < a[1] else low), high

    def _point_power(self, a: Decimal, n: int) -> _Range:
        if not a or not n:
            return (_ZERO, _ZERO) if n else (_ONE, _ONE)
        size = a.adjusted() if abs(a.adjusted()) > 300 else math.log10(abs(float(a)))
        if n * size > 400:
            raise _Undecided("overflow")
        if n * size < -400:
            return -_TINY, _TINY
        self.down.clear_flags()
        value = self.down.power(a, n)
        return self.wider(value, value) if self.down.flags[Inexact] else (value, value)

    # -- functions ------------------------------------------------------

    def exp(self, a: _Range) -> _Range:
        if a[1] > _EXP_MAX:
            raise _Undecided("overflow")

        def point(v: Decimal) -> _Range:
            if v < -2 * _EXP_MAX:
                return _ZERO, _TINY
            return self.rounded(Context.exp, v)

        spread = self.up.subtract(a[1], a[0])
        if 0 < spread < _HALF:  # exp(low + spread) <= exp(low) * (1 + 2*spread), which saves the second exp
            low, high = point(a[0])
            return low, self.up.multiply(high, self.up.add(_ONE, self.up.multiply(_TWO, spread)))
        return self.monotone(point, a)

    def rounded(self, f: Callable[[Context, Decimal], Decimal], v: Decimal) -> _Range:
        """An increasing function of decimal. A number with no more digits than the context has needs it once."""
        low, high = self.down.plus(v), self.up.plus(v)
        value = f(self.down, low)
        return self.wider(value, value if low == high else f(self.up, high))

    def log(self, a: _Range) -> _Range:
        if a[0] <= 0:
            raise _Undecided("log of a number that may not be positive")
        return self.monotone(lambda v: self.rounded(Context.ln, v), a)

    def sqrt(self, a: _Range) -> _Range:
        if a[0] < 0:
            raise _Undecided("sqrt of a number that may be negative")

        def point(v: Decimal) -> _Range:
            self.down.clear_flags()
            root = self.down.sqrt(v)
            return self.wider(root, root) if self.down.flags[Inexact] else (root, root)

        return self.monotone(point, a)

    def sqr(self, a: _Range) -> _Range:
        low, high = self.abs(a)
        return self.down.multiply(low, low), self.up.multiply(high, high)

    @staticmethod
    def abs(a: _Range) -> _Range:
        size = abs_exact(a[0]), abs_exact(a[1])
        return (_ZERO if a[0] <= 0 <= a[1] else min(size)), max(size)

    @staticmethod
    def neg(a: _Range) -> _Range:
        return a[1].copy_negate(), a[0].copy_negate()

    def sigmoid(self, a: _Range) -> _Range:
        def point(v: Decimal) -> _Range:
            if v < -_EXP_MAX:
                return _ZERO, self.exp((v, v))[1]
            return self.div((_ONE, _ONE), self.add((_ONE, _ONE), self.exp(self.neg((v, v)))))

        return self.monotone(point, a)

    def sinh(self, a: _Range) -> _Range:
        return self.monotone(
            lambda v: self.mul((_HALF, _HALF), self.sub(self.exp((v, v)), self.exp(self.neg((v, v))))), a)

    def cosh(self, a: _Range) -> _Range:
        return self.monotone(
            lambda v: self.mul((_HALF, _HALF), self.add(self.exp((v, v)), self.exp(self.neg((v, v))))), self.abs(a))

    def tanh(self, a: _Range) -> _Range:  # 2*sigmoid(2*a) - 1
        return self.sub(self.mul((_TWO, _TWO), self.sigmoid(self.mul((_TWO, _TWO), a))), (_ONE, _ONE))

    def sine(self, f: Callable[[float], float], a: _Range) -> _Range:
        """sin or cos: known as floats only, but they change no faster than their argument."""
        if self.up.subtract(a[1], a[0]) >= 7:
            return -_ONE, _ONE
        center = float(a[0]) / 2 + float(a[1]) / 2
        exact = Decimal(center)
        radius = self.up.add(max(self.up.subtract(a[1], exact), self.up.subtract(exact, a[0])), _LIBM)
        value = Decimal(f(center))
        return max(self.down.subtract(value, radius), -_ONE), min(self.up.add(value, radius), _ONE)

    def increasing(self, f: Callable[[float], float], a: _Range, ends: Interval = UNKNOWN) -> _Range:
        """An increasing function of the C library, on the domain between ``ends``."""
        if a[0] < ends[0] or a[1] > ends[1]:
            raise _Undecided("outside the domain")
        low = Decimal(f(max(_outward(a[0], -math.inf), ends[0])))
        high = Decimal(f(min(_outward(a[1], math.inf), ends[1])))
        return (self.down.subtract(low, self.up.multiply(_LIBM, max(abs(low), _ONE))),
                self.up.add(high, self.up.multiply(_LIBM, max(abs(high), _ONE))))

    def valley(self, f: Callable[[float], float], a: _Range, bottom: float, least: float) -> _Range:
        """gamma or loggamma, which fall up to ``bottom`` and rise from there, where their value is ``least``."""
        if not (1e-300 < a[0] and a[1] < Decimal("1e300")):
            raise _Undecided("a pole or an overflow")
        ends = [f(_outward(a[0], -math.inf)), f(_outward(a[0], math.inf)),
                f(_outward(a[1], -math.inf)), f(_outward(a[1], math.inf))]
        low, high = min(ends), max(ends)
        if a[0] <= bottom + 1e-6 and a[1] >= bottom - 1e-6:
            low = min(low, least)
        return self.around(low)[0], self.around(high)[1]

    def around(self, value: float) -> _Range:
        """A result of the C library for a function that it computes less sharply than exp or sin."""
        exact = Decimal(value)
        error = self.up.multiply(_COARSE, max(abs(exact), _ONE))
        return self.down.subtract(exact, error), self.up.add(exact, error)

    def gamma(self, a: _Range) -> _Range:
        if a[0] == a[1] == _whole(a[0], "trunc") and 1 <= a[0] <= 171:
            return (Decimal(math.factorial(int(a[0]) - 1)),) * 2
        return self.valley(math.gamma, a, 1.4616321449683623, 0.8856031944108886)

    def loggamma(self, a: _Range) -> _Range:
        return self.valley(math.lgamma, a, 1.4616321449683623, -0.12148629053584962)

    def binomial(self, n: _Range, k: _Range) -> _Range:
        if not (n[0] > -1 and k[0] > -1 and self.sub(n, k)[0] > -1):
            raise _Undecided("binomial outside its domain")
        if n[0] == n[1] == _whole(n[0], "trunc") and k[0] == k[1] == _whole(k[0], "trunc") and n[0] <= 1000:
            return (Decimal(math.comb(int(n[0]), int(k[0]))),) * 2
        one = (_ONE, _ONE)
        below = self.add(self.loggamma(self.add(k, one)), self.loggamma(self.add(self.sub(n, k), one)))
        return self.exp(self.sub(self.loggamma(self.add(n, one)), below))

    def arctan2(self, y: _Range, x: _Range) -> _Range:
        """Along each side of a rectangle the angle only rises or only falls, so its extremes are at the corners."""
        if y[0] <= 0 <= y[1] and x[0] <= 0 and (x[1] >= 0 or y[0] < 0):
            raise _Undecided("the origin, or a jump between -pi and pi")
        corners = []
        for v in y:
            for u in x:
                point = float(v) + 0.0, float(u) + 0.0
                if not 1e-300 < max(map(abs, point)) < math.inf or (v and not point[0]) or (u and not point[1]):
                    raise _Undecided("an angle too close to the origin, or a side that floats cannot tell")
                corners.append(math.atan2(*point))
        return self.around(min(corners))[0], self.around(max(corners))[1]

    def smooth_min(self, op: str, a: _Range, b: _Range, smoothing: _Range) -> _Range:
        """ncpvupow and ncpvusin increase in both arguments, and decrease in the smoothing parameter."""
        if smoothing[0] < 0:
            raise _Undecided("a smoothing parameter that may be negative")

        def point(r: Decimal, s: Decimal, mu: Decimal) -> _Range:
            smaller = min(r, s)
            t = self.sub((r, r), (s, s))
            size = self.abs(t)
            if size[0] >= mu:
                return smaller, smaller
            z = self.div(t, (mu, mu))
            if op == "ncpvupow":
                zz = self.sqr(z)
                h = self.div(self.add((Decimal(3),) * 2, self.mul(zz, self.sub((Decimal(6),) * 2, zz))), (Decimal(8),) * 2)
            elif op == "ncpvusin":
                angle = self.mul(self.div(_PI, (_TWO, _TWO)), z)
                h = self.sub((_ONE, _ONE), self.mul(self.div((_TWO, _TWO), _PI), self.sine(math.cos, angle)))
            else:
                raise _Undecided(op)
            low, high = self.mul((_HALF, _HALF), self.sub(self.add((r, r), (s, s)), self.mul((mu, mu), h)))
            return (min(low, smaller), max(high, smaller)) if size[1] >= mu else (low, high)

        return point(a[0], b[0], smoothing[1])[0], point(a[1], b[1], smoothing[0])[1]

    def smooth_unary(self, op: str, a: _Range, smoothing: _Range) -> _Range:
        """sllog10/sqlog10 increase in x and s; slrec/sqrec decrease in x and s."""
        if smoothing[0] <= 0 or not (smoothing[0].is_finite() and smoothing[1].is_finite()):
            raise _Undecided("a smoothing parameter that may not be positive and finite")
        ln10 = self.log((Decimal(10),) * 2) if op in ("sllog10", "sqlog10") else (_ONE, _ONE)

        def point(x: Decimal, s: Decimal) -> _Range:
            if not x.is_finite():
                if op in ("slrec", "sqrec") and x > 0:
                    return _ZERO, _ZERO
                raise _Undecided("unbounded argument in smooth function")
            if x >= s:
                if op in ("sllog10", "sqlog10"):
                    return self.div(self.log((x, x)), ln10)
                return self.div((_ONE, _ONE), (x, x))
            t = self.div(self.sub((x, x), (s, s)), (s, s))
            if op == "sllog10":
                return self.div(self.add(self.log((s, s)), t), ln10)
            if op == "sqlog10":
                poly = self.sub(t, self.mul((_HALF, _HALF), self.sqr(t)))
                return self.div(self.add(self.log((s, s)), poly), ln10)
            if op == "slrec":
                return self.div(self.sub((_ONE, _ONE), t), (s, s))
            if op == "sqrec":
                poly = self.add(self.sub((_ONE, _ONE), t), self.sqr(t))
                return self.div(poly, (s, s))
            raise _Undecided(op)

        if op in ("sllog10", "sqlog10"):
            if a[0] == a[1] and smoothing[0] == smoothing[1]:
                return point(a[0], smoothing[0])
            return point(a[0], smoothing[0])[0], point(a[1], smoothing[1])[1]
        if a[0] == a[1] and smoothing[0] == smoothing[1]:
            return point(a[0], smoothing[0])
        return point(a[1], smoothing[1])[0], point(a[0], smoothing[0])[1]

    def step(self, f: Callable[[Decimal], Decimal], a: _Range) -> _Range:
        return f(a[0]), f(a[1])

    def round(self, a: _Range, digits: _Range = (_ZERO, _ZERO)) -> _Range:
        if digits[0] != digits[1] or abs(digits[0]) > 400:
            raise _Undecided("round to an unknown number of digits")
        scale = (_ONE.scaleb(int(digits[0])),) * 2

        def half_up(v: Decimal) -> Decimal:
            return _whole(_EXACT.add(abs_exact(v), _HALF), ROUND_FLOOR).copy_sign(v)

        return self.div(self.step(half_up, self.mul(a, scale)), scale)

    def function(self, name: str, args: list[_Range]) -> _Range:
        a = args[0] if args else (_ZERO, _ZERO)
        b = args[1] if len(args) > 1 else a
        if a[0] == a[1] == 0 and name in _AT_ZERO:
            return (_AT_ZERO[name],) * 2
        if name == "-":
            return self.neg(a)
        if name == "+":
            return a
        if name in ("exp", "log", "sqrt", "sqr", "abs", "sigmoid", "sinh", "cosh", "tanh"):
            return getattr(self, name)(a)
        if name == "log2":
            return self.div(self.log(a), self.log((_TWO, _TWO)))
        if name == "log10":
            return self.div(self.log(a), self.log((Decimal(10),) * 2))
        if name in ("sin", "cos"):
            return self.sine(getattr(math, name), a)
        if name == "tan":
            return self.div(self.sine(math.sin, a), self.sine(math.cos, a))
        if name == "arctan":
            return self.increasing(math.atan, a)
        if name == "arcsin":
            return self.increasing(math.asin, a, (-1.0, 1.0))
        if name == "arccos":
            return self.neg(self.increasing(lambda v: -math.acos(v), a, (-1.0, 1.0)))
        if name == "errorf":
            return self.increasing(lambda v: 0.5 * math.erfc(-v / math.sqrt(2.0)), a)
        if name in SMOOTH_MIN_FUNCS:
            return self.smooth_min(name, a, b, args[2] if len(args) > 2 else (_ZERO, _ZERO))
        if name in SMOOTH_UNARY_FUNCS:
            default_s = Decimal(str(SMOOTH_UNARY_DEFAULTS[name]))
            return self.smooth_unary(name, a, args[1] if len(args) > 1 else (default_s, default_s))
        if name == "round":
            return self.round(*args)
        if name in ("floor", "ceil", "trunc"):
            return self.step(lambda v: _whole(v, name), a)
        if name == "frac":
            return self.sub(a, self.step(lambda v: _whole(v, "trunc"), a))
        if name == "mod":
            return self.sub(a, self.mul(b, self.step(lambda v: _whole(v, "trunc"), self.div(a, b))))
        if name == "sign":
            return self.step(lambda v: Decimal((v > 0) - (v < 0)), a)
        if name in ("gamma", "loggamma"):
            return getattr(self, name)(a)
        if name in ("binomial", "arctan2"):
            return getattr(self, name)(a, b)
        if name == "div0":
            return (Decimal(1e299),) * 2 if b[0] == b[1] == 0 else self.div(a, b)
        if name == "fact" and a[0] == a[1] == _whole(a[0], "trunc") and 0 <= a[0] <= 170:
            return (Decimal(math.factorial(int(a[0]))),) * 2
        if name == "entropy":
            if a[0] < 0:
                raise _Undecided("entropy of a number that may be negative")
            ends = [self.neg(self.mul((v, v), self.log((v, v)))) if v else (_ZERO, _ZERO) for v in a]
            inside = a[0] < _INVERSE_E and a[1] >= _BELOW_INVERSE_E and a[0] < a[1]
            top = _INVERSE_E if inside else max(end[1] for end in ends)
            return min(end[0] for end in ends), top
        if name == "cvpower" and (a[0] == a[1] == 0 or a[0] > 0 or b[0] > 0):  # 0 for a = 0, even if b = 0
            return a if a[0] == a[1] == 0 else self.power(a, b)
        if name == "signpower" and (a[0] >= 0 or a[1] <= 0):
            return self.power(a, b) if a[0] >= 0 else self.neg(self.power(self.neg(a), b))
        if name == "signpower" and b[0] > 0:  # increasing in a
            return self.neg(self.power((abs_exact(a[0]),) * 2, b))[0], self.power((a[1],) * 2, b)[1]
        if name in ("slexp", "sqexp"):
            s = args[1] if len(args) > 1 else (Decimal(150),) * 2
            if a[1] <= s[0]:
                return self.exp(a)
            if a[0] >= s[1]:  # continued by the first or second order expansion at s
                rest = self.sub(a, s)
                factor = self.add((_ONE, _ONE), rest)
                if name == "sqexp":
                    factor = self.add(factor, self.mul((_HALF, _HALF), self.sqr(rest)))
                return self.mul(self.exp(s), factor)
        raise _Undecided(name)


class _WrittenRules(_Rules):
    """With 0.1 as the number that is written, not as the float next to it."""

    def constant(self, node: NLNode, values: dict[int, _Range], fixed: Mapping[int, float]) -> _Range:
        return (Decimal(repr(node.value)),) * 2 if isinstance(node, NLConst) else super().constant(node, values, fixed)


# Functions that jump: the value of the equation with floats and as written may differ by a whole step
STEP_FUNCTIONS = frozenset({"round", "floor", "ceil", "trunc", "frac", "mod", "sign", "div0"})
_MODES = {"floor": ROUND_FLOOR, "ceil": ROUND_CEILING, "trunc": "ROUND_DOWN", ROUND_FLOOR: ROUND_FLOOR}


def _each(form: Optional[_Form], by: _Range, combine: Callable[[_Range, _Range], _Range]) -> _Form:
    assert form is not None
    factors = {col: combine(factor, by) for col, factor in form[1].items()}
    return combine(form[0], by), {col: factor for col, factor in factors.items() if factor[0] or factor[1]}


def abs_exact(value: Decimal) -> Decimal:
    return value.copy_abs()


def _whole(value: Decimal, mode: str) -> Decimal:
    return value.to_integral_value(rounding=_MODES[mode])
