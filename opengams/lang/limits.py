"""Whether an equation has a finite limit where variables reach their bounds, as p*log(p) has at 0 and p**(-0.5) has not.

Every operation gets the leading terms c * t**a * L**k of its value, with the distance t -> 0 of the variables to their
bounds and L = -log(t). So the answer rests on which term dominates in the end, not on values close to the bound.
Exponents, and coefficients as far as they are rational, are exact. Irrational ones have 60 digits, or 700 if a sum
needs more: no two numbers made of a few floats differ by so little. What cannot be decided counts as no limit.
"""

from __future__ import annotations

from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, getcontext, localcontext
from fractions import Fraction
from functools import lru_cache
from typing import Mapping, NamedTuple, Optional, Sequence, Union

from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLNode, NLSmoothMin, NLVar
from opengams.lang.precise import _post_order, _Rules, _Undecided

_Factor = Union[Fraction, Decimal]  # Decimal: irrational
_Order = tuple[Fraction, Fraction]  # (a, -k) of t**a * L**k: the smaller, the larger the term as t -> 0

_PRECISIONS = (60, 700)
_ZERO, _ONE = Fraction(0), Fraction(1)
_CONSTANT: _Order = (_ZERO, _ZERO)
_LOG: _Order = (_ZERO, -_ONE)
_VANISHES: _Order = (Fraction(10**6), _ZERO)  # exp(-1/t): below any power that an equation contains
_TERMS = 6  # kept of each series: so many can cancel, as in (exp(t) - 1 - t)/t**2
_SAME = Fraction(1, 2**50)  # exponents may be off by so much of their size, as floats have rounded 0.7 + 0.3 or rho * (1/rho)
_SIMPLE = 1000  # largest denominator of a fraction that such an exponent is taken for
_LONG = 2000  # bits of a fraction that is not worth keeping exact

# Continuous wherever they are defined. The others jump, so that their value depends on the side of the approach
_CONTINUOUS = frozenset({
    "sin", "cos", "tan", "arctan", "arcsin", "arccos", "sinh", "cosh", "tanh", "sigmoid", "errorf", "gamma", "loggamma",
    "ncpvupow", "ncpvusin", "sllog10", "sqlog10", "slrec", "sqrec", "slexp", "sqexp", "entropy",
})


class _Doubt(Exception):
    """A sum of irrational numbers has lost almost all digits, or one of the numbers."""


def _decimal(value: _Factor) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value.numerator) / Decimal(value.denominator)


def _short(value: Fraction) -> _Factor:
    return value if value.denominator.bit_length() + value.numerator.bit_length() < _LONG else _decimal(value)


def _product(a: _Factor, b: _Factor) -> _Factor:
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        return _short(a * b)
    return _decimal(a) * _decimal(b) if a and b else _ZERO


@lru_cache(maxsize=4096)
def _function(name: str, a: Decimal, b: Decimal, digits: int) -> Decimal:
    """Thousands of rows often share their constants, and 700 digits take time."""
    return a.ln() if name == "ln" else a.exp() if name == "exp" else a**b


def _irrational(name: str, a: _Factor, b: _Factor = _ZERO) -> Decimal:
    return _function(name, _decimal(a), _decimal(b), getcontext().prec)


class _Series(NamedTuple):
    terms: dict[_Order, _Factor]
    rest: Optional[_Order] = None  # order of what is left out; None if nothing is

    def lead(self) -> _Order:
        if self.terms and (self.rest is None or min(self.terms) < self.rest):
            return min(self.terms)
        raise _Undecided("no leading term is known")

    @property
    def sign(self) -> int:
        """Of the value close to the bound."""
        if not self.terms and self.rest is None:
            return 0
        return 1 if self.terms[self.lead()] > 0 else -1

    def largest(self) -> Optional[_Order]:
        """No term is larger than this; None for exactly 0."""
        return min([*self.terms, *([self.rest] if self.rest is not None else [])], default=None)


def _series(terms: Mapping[_Order, _Factor], *rests: Optional[_Order]) -> _Series:
    rest = min((order for order in rests if order is not None), default=None)
    kept = sorted(order for order, factor in terms.items() if factor and (rest is None or order < rest))
    if len(kept) > _TERMS:
        rest = kept[_TERMS]
    return _Series({order: terms[order] for order in kept[:_TERMS]}, rest)


def _number(value: _Factor) -> _Series:
    return _series({_CONSTANT: value})


_MINUS = _number(-_ONE)


def _exponent(value: Fraction, *sources: Fraction) -> Fraction:
    """The exponent that is meant by a value computed from those sources: a simple fraction if only rounding is between."""
    spread = _SAME * sum(abs(source) for source in sources if source.denominator > _SIMPLE)
    simple = value.limit_denominator(_SIMPLE)
    if abs(simple - value) <= spread:
        return simple
    return value if value.denominator.bit_length() < _LONG else value.limit_denominator(10**80)


def _times(a: _Order, b: _Order) -> _Order:
    return (a[0] + b[0] if not a[0] or not b[0] else _exponent(a[0] + b[0], a[0], b[0]),
            a[1] + b[1] if not a[1] or not b[1] else _exponent(a[1] + b[1], a[1], b[1]))


def _add(a: _Series, b: _Series) -> _Series:
    terms = dict(a.terms)
    for order, factor in b.terms.items():
        known = terms.get(order, _ZERO)
        if isinstance(known, Fraction) and isinstance(factor, Fraction):
            terms[order] = _short(known + factor)
            continue
        if not known:
            terms[order] = factor
            continue
        one, two, digits = abs(_decimal(known)), abs(_decimal(factor)), getcontext().prec
        total, lost = _decimal(known) + _decimal(factor), max(one, two).scaleb(20 - digits)
        if digits < _PRECISIONS[-1] and min(one, two, abs(total)) <= lost:
            raise _Doubt
        if min(one, two) <= lost:
            raise _Undecided("numbers of too different size")
        terms[order] = Decimal(0) if abs(total) <= lost else total
    return _series(terms, a.rest, b.rest)


def _mul(a: _Series, b: _Series) -> _Series:
    total = _Series({})
    for order, factor in a.terms.items():
        total = _add(total, _series({_times(order, other): _product(factor, f) for other, f in b.terms.items()}))
    rests = [total.rest]
    for one, two in ((a, b), (b, a)):
        if one.rest is not None and (order := two.largest()) is not None:
            rests.append(_times(one.rest, order))
    return _series(total.terms, *rests)


def _compose(factors: Sequence[_Factor], small: _Series) -> _Series:
    """The sum of factors[n] * small**n, the beginning of a power series."""
    total, power = _Series({}), _number(_ONE)
    for factor in factors:
        total = _add(total, _mul(_number(factor), power))
        power = _mul(power, small)
    return _series(total.terms, total.rest, power.largest())


def _split(a: _Series) -> tuple[_Order, _Factor, _Series]:
    """a = c * t**a * L**k * (1 + small)"""
    lead = a.lead()
    factor = a.terms[lead]
    others = _Series({order: other for order, other in a.terms.items() if order != lead}, a.rest)
    return lead, factor, _mul(others, _Series({(-lead[0], -lead[1]): 1 / factor}))


def _power(a: _Series, exponent: _Factor) -> _Series:
    if not exponent:
        return _number(_ONE)
    if not a.terms and a.rest is None:
        if exponent > 0:
            return a
        raise _Undecided("0 to a negative power")
    lead, factor, small = _split(a)
    power = Fraction(exponent)
    whole = power.denominator == 1
    if factor < 0 and not whole:
        raise _Undecided("a negative base")
    size = abs(factor)
    if size == 1:
        head: _Factor = _ONE
    elif whole and abs(power) <= 8 and isinstance(size, Fraction):
        head = _short(size ** int(power))
    else:
        head = _irrational("**", size, exponent)
    if factor < 0 and power % 2:
        head = _product(head, -_ONE)
    factors: list[_Factor] = [_ONE]
    for n in range(_TERMS):
        factors.append(_product(factors[-1], _short((power - n) / (n + 1))))
    order = _exponent(lead[0] * power, lead[0] * power), _exponent(lead[1] * power, lead[1] * power)
    return _mul(_Series({order: head}), _compose(factors, small))


def _log(a: _Series) -> _Series:
    lead, factor, small = _split(a)
    if factor < 0 or lead[1]:
        raise _Undecided("log of a negative number, or of a logarithm")
    factors = [_ZERO, *(Fraction((-1) ** (n + 1), n) for n in range(1, _TERMS + 1))]
    head: _Factor = _ZERO if isinstance(factor, Fraction) and factor == 1 else _irrational("ln", factor)
    if head == 0 and isinstance(head, Decimal) and getcontext().prec < _PRECISIONS[-1]:
        raise _Doubt  # the number may differ from 1 beyond its digits
    return _add(_series({_CONSTANT: head, _LOG: -lead[0]}), _compose(factors, small))


def _exp(a: _Series) -> _Series:
    if a.rest is not None and a.rest <= _CONSTANT:
        raise _Undecided("exp of an unknown number")
    large = {order: factor for order, factor in a.terms.items() if order < _CONSTANT}
    if large and list(large) != [_LOG]:
        if a.sign > 0 or a.lead() >= _LOG:  # exp(-L**0.5) falls more slowly than any power, exp(-L**2) faster
            raise _Undecided("exp grows beyond any power, or like none")
        return _Series({}, _VANISHES)
    small = _series({order: factor for order, factor in a.terms.items() if order > _CONSTANT}, a.rest)
    factors = [_ONE]
    for n in range(1, _TERMS + 1):
        factors.append(factors[-1] / n)
    constant = a.terms.get(_CONSTANT, _ZERO)
    head = _irrational("exp", constant) if constant else _ONE
    return _mul(_Series({(-Fraction(large.get(_LOG, _ZERO)), _ZERO): head}), _compose(factors, small))  # exp(c*L) = t**(-c)


def _limit(a: _Series) -> _Factor:
    if any(order < _CONSTANT for order in a.terms) or a.rest is not None and a.rest <= _CONSTANT:
        raise _Undecided("no finite limit")
    return a.terms.get(_CONSTANT, _ZERO)


def _operation(node: NLNode, args: list[_Series]) -> _Series:
    a, b = args[0], args[-1]
    name = getattr(node, "op", None) or getattr(node, "name", "")
    if name == "+":
        return _add(a, b) if isinstance(node, NLBinOp) else a
    if name == "-":
        return _add(a, _mul(b, _MINUS)) if isinstance(node, NLBinOp) else _mul(a, _MINUS)
    if name == "*":
        return _mul(a, b)
    if name == "/":
        return _mul(a, _power(b, -_ONE))
    if name in ("sqr", "sqrt"):
        return _power(a, Fraction(2) if name == "sqr" else Fraction(1, 2))
    if name in ("**", "cvpower", "signpower") and not set(b.terms) - {_CONSTANT} and b.rest is None:
        exponent = b.terms.get(_CONSTANT, _ZERO)
        if name == "signpower" and a.sign < 0:
            return _mul(_MINUS, _power(_mul(a, _MINUS), exponent))
        return _power(a, exponent)
    if name in ("**", "cvpower") and a.sign:
        return _exp(_mul(b, _log(a)))
    if name == "exp":
        return _exp(a)
    if name in ("log", "log2", "log10"):
        base = {"log2": Decimal(2), "log10": Decimal(10)}.get(name)
        return _log(a) if base is None else _mul(_log(a), _number(1 / _irrational("ln", base)))
    if name == "entropy" and a.sign:
        return _mul(_mul(a, _MINUS), _log(a))
    if name in ("abs", "min", "max") and not isinstance(node, NLSmoothMin):
        gap = a if name == "abs" else _add(a, _mul(b, _MINUS))
        try:
            above = gap.sign >= 0
        except _Undecided:  # of a sign that is not known, but no larger than its largest term
            return _series({} if name == "abs" else a.terms, None if name == "abs" else a.rest, gap.largest())
        if name == "abs":
            return a if above else _mul(a, _MINUS)
        return a if above == (name == "max") else b
    # Any other function: its value at the limit of its arguments, which it approaches no slower than their square root
    orders = [order for arg in args for order in (*arg.terms, arg.rest) if order is not None and order > _CONSTANT]
    ends = [_decimal(_limit(arg)) for arg in args]
    if orders and name not in _CONTINUOUS and not (name == "arctan2" and (ends[0] or ends[-1] > 0)):
        raise _Undecided("a function that may jump")
    low, high = _Rules(getcontext().prec).constant(node, {id(child): (end, end) for child, end in zip(node.children(), ends)}, {})
    rest = (min(orders)[0] / 2, min(orders)[1] / 2) if orders else None
    return _series({_CONSTANT: (low + high) / 2}, rest)


def has_limit(root: NLNode, x: Sequence[float], bounds: Mapping[int, float]) -> bool:
    """Whether the graph tends to a finite value as the variables in ``bounds`` go there from x, equally far from them."""
    order = _post_order(root)
    for digits in _PRECISIONS:
        try:
            with localcontext(Context(prec=digits, traps=[DivisionByZero, InvalidOperation, Overflow])):
                largest = _expand(order, x, bounds).largest()
            return largest is None or largest >= _CONSTANT
        except _Doubt:
            continue
        except (_Undecided, ArithmeticError, ValueError):
            break
    return False


def _expand(order: list[NLNode], x: Sequence[float], bounds: Mapping[int, float]) -> _Series:
    found: dict[int, _Series] = {}
    for node in order:
        if isinstance(node, NLAbsent):
            raise _Undecided("a variable without a value")
        if isinstance(node, NLVar):
            bound = bounds.get(node.col)
            found[id(node)] = _number(Fraction(x[node.col])) if bound is None else _series(
                {_CONSTANT: Fraction(bound), (_ONE, _ZERO): Fraction(1 if x[node.col] > bound else -1)})
        elif isinstance(node, NLConst):
            found[id(node)] = _number(Fraction(node.value))
        else:
            found[id(node)] = _operation(node, [found[id(child)] for child in node.children()])
    return found[id(order[-1])]
