"""Whether an equation has a finite limit where variables reach their bounds, as p*log(p) has at 0 and p**(-0.5) has not.

Every operation gets the leading terms c * t**a * L**k of its value, with the distance t -> 0 of the variables to their
bounds and L = -log(t). So the answer rests on which term dominates in the end, not on values close to the bound.
"""

from __future__ import annotations

from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow
from fractions import Fraction
from typing import Mapping, NamedTuple, Optional, Sequence, Union

from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLNode, NLSmoothMin, NLUnaryOp, NLVar
from opengams.lang.precise import _post_order, _Rules, _Undecided

_Order = tuple[Fraction, Fraction]  # (a, -k) of t**a * L**k: the smaller, the larger the term as t -> 0

# All arithmetic goes through this context: a plain -a or a*b would round to the 28 digits of the default one
_DIGITS = Context(prec=60, traps=[DivisionByZero, InvalidOperation, Overflow])
_ZERO, _ONE = Decimal(0), Decimal(1)
_CONSTANT: _Order = (Fraction(0), Fraction(0))
_LOG: _Order = (Fraction(0), Fraction(-1))
_VANISHES: _Order = (Fraction(10**6), Fraction(0))  # exp(-1/t): below any power that an equation contains
_TERMS = 6  # kept of each series: so many can cancel, as in (exp(t) - 1 - t)/t**2
_NOTHING = Decimal("1e-45")  # what is left of two equal coefficients, relative to them


class _Series(NamedTuple):
    terms: dict[_Order, Decimal]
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


def _series(terms: Mapping[_Order, Decimal], *rests: Optional[_Order]) -> _Series:
    rest = min((order for order in rests if order is not None), default=None)
    kept = sorted(order for order, factor in terms.items() if factor and (rest is None or order < rest))
    if len(kept) > _TERMS:
        rest = kept[_TERMS]
    return _Series({order: terms[order] for order in kept[:_TERMS]}, rest)


def _number(value: Decimal) -> _Series:
    return _series({_CONSTANT: value})


def _exponent(value: Union[Decimal, Fraction]) -> Fraction:
    """The exponent that is meant: 1/3 and -1/0.3 come rounded to a float, but 3 * (1/3) and 0.3/0.3 have to be 1."""
    exact = Fraction(value)
    meant = exact.limit_denominator(10**6)
    return meant if abs(meant - exact) < Fraction(1, 10**13) else round(exact, 15)


def _times(a: _Order, b: _Order) -> _Order:
    return _exponent(a[0] + b[0]), _exponent(a[1] + b[1])


def _largest(a: _Series) -> Optional[_Order]:
    """No term is larger than this; None for exactly 0."""
    return min([*a.terms, *([a.rest] if a.rest is not None else [])], default=None)


def _add(a: _Series, b: _Series) -> _Series:
    terms = dict(a.terms)
    for order, factor in b.terms.items():
        known = terms.get(order, _ZERO)
        total = _DIGITS.add(known, factor)
        terms[order] = total if total.copy_abs() > _DIGITS.multiply(_NOTHING, factor.copy_abs()) else _ZERO
    return _series(terms, a.rest, b.rest)


def _mul(a: _Series, b: _Series) -> _Series:
    total = _Series({})
    for order, factor in a.terms.items():
        total = _add(total, _Series({_times(order, other): _DIGITS.multiply(factor, f) for other, f in b.terms.items()}))
    rests = [total.rest]
    for one, two in ((a, b), (b, a)):
        if one.rest is not None and (two.terms or two.rest is not None):
            rests.append(_times(one.rest, _largest(two)))  # type: ignore[arg-type]
    return _series(total.terms, *rests)


def _compose(factors: Sequence[Decimal], small: _Series) -> _Series:
    """The sum of factors[n] * small**n, the beginning of a power series."""
    total, power = _Series({}), _number(_ONE)
    for factor in factors:
        total = _add(total, _mul(_number(factor), power))
        power = _mul(power, small)
    return _series(total.terms, total.rest, _largest(power))


def _split(a: _Series) -> tuple[_Order, Decimal, _Series]:
    """a = c * t**a * L**k * (1 + small)"""
    lead = a.lead()
    factor = a.terms[lead]
    inverse = _Series({(-lead[0], -lead[1]): _DIGITS.divide(_ONE, factor)})
    return lead, factor, _add(_mul(a, inverse), _number(-_ONE))


def _power(a: _Series, exponent: Decimal) -> _Series:
    if not exponent:
        return _number(_ONE)
    if not a.terms and a.rest is None:
        if exponent > 0:
            return a
        raise _Undecided("0 to a negative power")
    lead, factor, small = _split(a)
    whole = exponent == exponent.to_integral_value()
    if factor < 0 and not whole:
        raise _Undecided("a negative base")
    head = _DIGITS.power(factor.copy_abs(), exponent)
    if factor < 0 and exponent % 2:
        head = head.copy_negate()
    factors = [_ONE]
    for n in range(_TERMS):
        factors.append(_DIGITS.multiply(factors[-1], _DIGITS.divide(_DIGITS.subtract(exponent, n), n + 1)))
    order = _exponent(lead[0] * _exponent(exponent)), _exponent(lead[1] * _exponent(exponent))
    return _mul(_Series({order: head}), _compose(factors, small))


def _log(a: _Series) -> _Series:
    lead, factor, small = _split(a)
    if factor < 0 or lead[1]:
        raise _Undecided("log of a negative number, or of a logarithm")
    factors = [_ZERO, *(_DIGITS.divide(Decimal((-1) ** (n + 1)), n) for n in range(1, _TERMS + 1))]
    return _add(_Series({_CONSTANT: _DIGITS.ln(factor), _LOG: _DIGITS.divide(Decimal(-lead[0].numerator), Decimal(lead[0].denominator))}), _compose(factors, small))


def _exp(a: _Series) -> _Series:
    large = {order: factor for order, factor in a.terms.items() if order < _CONSTANT}
    if a.rest is not None and a.rest <= _CONSTANT:
        raise _Undecided("exp of an unknown number")
    if large and list(large) != [_LOG]:
        if a.sign > 0 or a.lead() >= _LOG:  # exp(-L**0.5) falls more slowly than any power, exp(-L**2) faster
            raise _Undecided("exp grows beyond any power, or like none")
        return _Series({}, _VANISHES)
    small = _series({order: factor for order, factor in a.terms.items() if order > _CONSTANT}, a.rest)
    factors = [_ONE]
    for n in range(1, _TERMS + 1):
        factors.append(_DIGITS.divide(factors[-1], n))
    head = _DIGITS.exp(a.terms.get(_CONSTANT, _ZERO))
    return _mul(_Series({(_exponent(-Fraction(large.get(_LOG, _ZERO))), Fraction(0)): head}), _compose(factors, small))  # exp(c*L) = t**(-c)


def _limit(a: _Series) -> Decimal:
    if any(order < _CONSTANT for order in a.terms) or a.rest is not None and a.rest <= _CONSTANT:
        raise _Undecided("no finite limit")
    return a.terms.get(_CONSTANT, _ZERO)


def _operation(node: NLNode, args: list[_Series]) -> _Series:
    a, b = args[0], args[-1]
    name = getattr(node, "op", None) or getattr(node, "name", "")
    plain = type(node) is not NLSmoothMin
    if name == "+":
        return _add(a, b) if isinstance(node, NLBinOp) else a
    if name == "-":
        negative = _mul(b, _number(-_ONE))
        return _add(a, negative) if isinstance(node, NLBinOp) else negative
    if name == "*":
        return _mul(a, b)
    if name == "/":
        return _mul(a, _power(b, -_ONE))
    if name in ("sqr", "sqrt"):
        return _power(a, Decimal(2) if name == "sqr" else Decimal("0.5"))
    if name in ("**", "cvpower", "signpower") and not set(b.terms) - {_CONSTANT} and b.rest is None:
        exponent = b.terms.get(_CONSTANT, _ZERO)
        if name == "signpower" and a.sign < 0:
            return _mul(_number(-_ONE), _power(_mul(a, _number(-_ONE)), exponent))
        return _power(a, exponent)
    if name in ("**", "cvpower") and a.sign:
        return _exp(_mul(b, _log(a)))
    if name == "exp":
        return _exp(a)
    if name in ("log", "log2", "log10"):
        base = {"log2": Decimal(2), "log10": Decimal(10)}.get(name)
        return _log(a) if base is None else _mul(_log(a), _number(_DIGITS.divide(_ONE, _DIGITS.ln(base))))
    if name == "entropy":
        return _mul(_mul(a, _number(-_ONE)), _log(a))
    if name in ("abs", "min", "max") and plain:
        gap = a if name == "abs" else _add(a, _mul(b, _number(-_ONE)))
        try:
            above = gap.sign >= 0
        except _Undecided:  # of a sign that is not known, but no larger than its largest term
            return _series({} if name == "abs" else a.terms, None if name == "abs" else a.rest, _largest(gap))
        if name == "abs":
            return a if above else _mul(a, _number(-_ONE))
        return a if above == (name == "max") else b
    # Any other function: its value at the limit of its arguments, which it approaches no slower than their square root
    limits = {id(child): (_limit(arg),) * 2 for child, arg in zip(node.children(), args)}
    low, high = _Rules(60).constant(node, limits, {})
    orders = [order for arg in args for order in (*arg.terms, arg.rest) if order is not None and order > _CONSTANT]
    rest = (min(orders)[0] / 2, min(orders)[1] / 2) if orders else None
    return _series({_CONSTANT: _DIGITS.divide(_DIGITS.add(low, high), 2)}, rest)


def has_limit(root: NLNode, x: Sequence[float], bounds: Mapping[int, float]) -> bool:
    """Whether the graph tends to a finite value as the variables in ``bounds`` go there from x, equally far from them."""
    found: dict[int, _Series] = {}
    order = _post_order(root)
    try:
        for node in order:
            if isinstance(node, NLAbsent):
                raise _Undecided("a variable without a value")
            if isinstance(node, NLVar):
                bound = bounds.get(node.col)
                found[id(node)] = _number(Decimal(x[node.col])) if bound is None else _series(
                    {_CONSTANT: Decimal(bound), (Fraction(1), Fraction(0)): Decimal(1 if x[node.col] > bound else -1)})
            elif isinstance(node, NLConst):
                found[id(node)] = _number(Decimal(node.value))
            else:
                found[id(node)] = _operation(node, [found[id(child)] for child in node.children()])
        _limit(found[id(root)])
    except (_Undecided, ArithmeticError, ValueError):
        return False
    return True
