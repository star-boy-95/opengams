"""Compile-time numeric expressions used by $eval*, $ife, $ifthene and $elseife."""

from __future__ import annotations

import math
import re
from typing import Callable, Optional

NAN = math.nan

_NUMBER = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_IDENT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?")
_RELATIONS = ("==", "<>", "!=", "<=", ">=", "=", "<", ">")
_WORD_RELATIONS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
_CONSTANTS = {"inf": math.inf, "eps": 0.0, "na": NAN, "undf": NAN, "yes": 1.0, "no": 0.0, "pi": math.pi}


class CTExprError(ValueError):
    """Malformed or unsupported compile-time expression."""


def _round(x: float, digits: float = 0.0) -> float:
    scale = 10.0 ** int(digits)
    if math.isinf(x * scale):
        return x
    return math.copysign(math.floor(abs(x) * scale + 0.5) / scale, x)


def _power(x: float, y: float) -> float:
    try:
        value = x ** y
    except ZeroDivisionError:
        return math.inf
    return NAN if isinstance(value, complex) else value


def _divide(x: float, y: float) -> float:
    if y == 0.0:
        return NAN if x == 0.0 or math.isnan(x) else math.copysign(math.inf, x)
    return _checked(x / y, x, y)


def _checked(value: float, *operands: float) -> float:
    """An overflow is an error: as +INF it would make a bound or an inequality disappear."""
    if math.isinf(value) and all(map(math.isfinite, operands)):
        raise CTExprError("overflow")
    return value


def _log(x: float, base: Optional[float] = None) -> float:
    if x == 0.0:
        return -math.inf
    return math.log(x) if base is None else {2.0: math.log2, 10.0: math.log10}[base](x)


# name -> (min args, max args, implementation)
_FUNCTIONS: dict[str, tuple[int, int, Callable[..., float]]] = {
    "abs": (1, 1, abs),
    "ceil": (1, 1, lambda x: float(math.ceil(x))),
    "cos": (1, 1, math.cos),
    "exp": (1, 1, math.exp),
    "fact": (1, 1, lambda x: float(math.factorial(int(x)) if x <= 170 else math.gamma(x + 1.0))),
    "floor": (1, 1, lambda x: float(math.floor(x))),
    "frac": (1, 1, lambda x: x - math.trunc(x)),
    "ifthen": (3, 3, lambda c, a, b: a if c != 0.0 else b),
    "log": (1, 1, _log),
    "log10": (1, 1, lambda x: _log(x, 10.0)),
    "log2": (1, 1, lambda x: _log(x, 2.0)),
    "max": (1, 999, max),
    "min": (1, 999, min),
    "mod": (2, 2, lambda x, y: x if y == 0.0 else math.fmod(x, y)),
    "power": (2, 2, _power),
    "round": (1, 2, _round),
    "sign": (1, 1, lambda x: float((x > 0) - (x < 0))),
    "sin": (1, 1, math.sin),
    "sqr": (1, 1, lambda x: x * x),
    "sqrt": (1, 1, math.sqrt),
    "tan": (1, 1, math.tan),
    "trunc": (1, 1, lambda x: float(math.trunc(x))),
}


def format_number(value: float) -> str:
    """Format like GAMS writes a compile-time variable (15 significant digits)."""
    if math.isnan(value):
        return "UNDF"
    if math.isinf(value):
        return "+INF" if value > 0 else "-INF"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.15g}"


class CTExpr:
    """Recursive-descent evaluator over ``text``; ``pos`` is where the expression ended.

    With ``embedded=True`` (the $ife family) the expression is followed by a statement, so
    outside parentheses a blank ends it unless a relational or logical operator follows.
    ``lookup(name, arg)`` resolves ``card(arg)``, ``errorlevel`` and scalars, or returns None.
    """

    def __init__(
        self,
        text: str,
        lookup: Callable[[str, Optional[str]], Optional[float]],
        embedded: bool = False,
    ) -> None:
        self.text = text
        self.lookup = lookup
        self.embedded = embedded
        self.pos = 0
        self.depth = 0

    def evaluate(self) -> float:
        self._blanks()
        return self._logical()

    # -- scanning -----------------------------------------------------

    def _blanks(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t":
            self.pos += 1

    def _operator(self, symbols: tuple[str, ...], words: tuple[str, ...] = (), glued: bool = False) -> Optional[str]:
        """Consume and return the next operator if it is one of ``symbols``/``words``."""
        start = self.pos
        if not (glued and self.embedded and self.depth == 0):
            self._blanks()
        for sym in symbols:
            if self.text.startswith(sym, self.pos):
                self.pos += len(sym)
                self._blanks()
                return sym
        match = _IDENT.match(self.text, self.pos)
        if match and match.group().lower() in words:
            self.pos = match.end()
            self._blanks()
            return match.group().lower()
        self.pos = start
        return None

    # -- grammar, loosest binding first ---------------------------------

    def _logical(self) -> float:
        left = self._or()
        while op := self._operator((), ("imp", "eqv")):
            right = self._or()
            a, b = left != 0.0, right != 0.0
            left = float((not a or b) if op == "imp" else a == b)
        return left

    def _or(self) -> float:
        left = self._and()
        while op := self._operator((), ("or", "xor")):
            right = self._and()
            a, b = left != 0.0, right != 0.0
            left = float((a or b) if op == "or" else a != b)
        return left

    def _and(self) -> float:
        left = self._not()
        while self._operator((), ("and",)):
            right = self._not()
            left = float(left != 0.0 and right != 0.0)
        return left

    def _not(self) -> float:
        negate = False
        while self._operator((), ("not",)):
            negate = not negate
        value = self._relation()
        return float(value == 0.0) if negate else value

    def _relation(self) -> float:
        left = self._sum()
        while op := self._operator(_RELATIONS, tuple(_WORD_RELATIONS)):
            op = _WORD_RELATIONS.get(op, op)
            right = self._sum()
            if op in ("=", "==", "<>", "!="):
                # GAMS compares with a relative tolerance: (a-b)/(1+|b|) < 1e-12
                equal = left == right or abs(left - right) / (1.0 + abs(right)) < 1e-12
                left = float(equal == (op in ("=", "==")))
            else:
                left = float({"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[op])
        return left

    def _sum(self) -> float:
        sign = self._operator(("+", "-"), glued=True)
        left = self._product()
        if sign == "-":
            left = -left
        while op := self._operator(("+", "-"), glued=True):
            right = self._product()
            left = _checked(left + right if op == "+" else left - right, left, right)
        return left

    def _product(self) -> float:
        left = self._factor()
        while not self.text.startswith("**", self.pos) and (op := self._operator(("*", "/"), glued=True)):
            right = self._factor()
            left = _checked(left * right, left, right) if op == "*" else _divide(left, right)
        return left

    def _factor(self) -> float:
        base = self._primary()
        while self._operator(("**", "^"), glued=True):
            exponent = self._primary()
            base = self._call(_power, base, exponent)
        while self.text.startswith("$", self.pos):  # after a blank, "$" starts a directive
            self.pos += 1
            if self._primary() == 0.0:
                base = 0.0
        return base

    def _primary(self) -> float:
        if self._operator(("-",)):
            return -self._primary()
        if self._operator(("+",)):
            return self._primary()
        text, pos = self.text, self.pos
        if pos < len(text) and text[pos] in "([":
            close = ")" if text[pos] == "(" else "]"
            self.pos += 1
            self.depth += 1
            value = self.evaluate()
            self._close(close)
            return value
        if match := _NUMBER.match(text, pos):
            self.pos = match.end()
            return _checked(float(match.group()))
        if match := _IDENT.match(text, pos):
            self.pos = match.end()
            return self._name(match.group().lower())
        raise CTExprError(f"expected a number, function or '(' at {text[pos:pos + 20]!r}")

    def _close(self, bracket: str) -> None:
        self._blanks()
        if not self.text.startswith(bracket, self.pos):
            raise CTExprError(f"missing {bracket!r}")
        self.pos += 1
        self.depth -= 1

    def _name(self, name: str) -> float:
        builtin = name.startswith("system.")  # reaches a built-in hidden by a user's symbol
        name = name.removeprefix("system.")
        has_args = self.text.startswith("(", self.pos)
        if name == "card":
            match = re.compile(r"\(\s*([A-Za-z_]\w*)\s*\)").match(self.text, self.pos)
            if not match:
                raise CTExprError("card() expects a single symbol name")
            self.pos = match.end()
            return self._known(name, self.lookup("card", match.group(1).lower()))
        if not has_args:
            value = None if builtin and name in _CONSTANTS else self.lookup(name, None)
            return self._known(name, _CONSTANTS.get(name) if value is None else value)
        if name not in _FUNCTIONS:
            raise CTExprError(f"unsupported compile-time function {name!r}")
        self.pos += 1
        self.depth += 1
        args = [self.evaluate()]
        while self._operator((",",)):
            args.append(self.evaluate())
        self._close(")")
        low, high, impl = _FUNCTIONS[name]
        if not low <= len(args) <= high:
            raise CTExprError(f"{name}() got {len(args)} argument(s)")
        return self._call(impl, *args)

    @staticmethod
    def _known(name: str, value: Optional[float]) -> float:
        if value is None:
            raise CTExprError(f"unknown name {name!r}")
        return value

    @staticmethod
    def _call(impl: Callable[..., float], *args: float) -> float:
        """Domain errors give UNDF, and a pole such as log(0) or 0**-1 gives INF. An overflow is an error."""
        try:
            value = float(impl(*args))
        except ValueError:
            return NAN
        except OverflowError as exc:
            if any(map(math.isinf, args)):
                return NAN
            raise CTExprError("overflow") from exc
        return value if 0.0 in args else _checked(value, *args)
