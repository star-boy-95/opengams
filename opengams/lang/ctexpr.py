"""Compile-time numeric expressions used by $eval*, $ife, $ifthene and $elseife."""

from __future__ import annotations

import math
import random
import re
from typing import Callable, Optional

from opengams.gdx.model import NA
from opengams.lang.arith import equal

NAN = math.nan

_NUMBER = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_IDENT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?")
_SAMEAS = re.compile(r"""\(\s*('[^']*'|"[^"]*"|[^\s,()'"]+)\s*,\s*('[^']*'|"[^"]*"|[^\s,()'"]+)\s*\)""")
_BEFORE_ARGUMENTS = re.compile(r"(?:[ \t]+(?=\())?")
_RELATIONS = ("==", "<>", "!=", "<=", ">=", "=", "<", ">")
WORD_RELATIONS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
# These bind equally, from left to right, and looser than "and" (User's Guide, "Mixed Logical Conditions", Table 5)
LOGICAL = {"or": "or", "xor": "xor", "imp": "imp", "->": "imp", "eqv": "eqv", "<=>": "eqv"}
_CONSTANTS = {"inf": math.inf, "eps": 0.0, "na": NA, "undf": NAN, "yes": 1.0, "no": 0.0, "pi": math.pi}


def _unquoted(word: str) -> str:
    return word[1:-1] if word[0] in "'\"" else word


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


def _checked(value: float, *operands: float) -> float:
    """An overflow is an error: as +INF it would make a bound or an inequality disappear."""
    if math.isinf(value) and all(map(math.isfinite, operands)):
        raise CTExprError("overflow")
    return value


def _to_whole(rounding: Callable[[float], int]) -> Callable[[float], float]:
    return lambda x: x if math.isinf(x) or x != x else float(rounding(x))


def _whole_power(x: float, y: float) -> float:
    """power(x,n): n is a whole number; undefined for others, unlike x**y."""
    return NAN if y != y or math.isfinite(y) and y != math.floor(y) else _power(x, y)


def _defined(function: Callable[..., float]) -> Callable[..., float]:
    """UNDF if an argument is, which min and max of Python would drop."""
    return lambda *args: next((x for x in args if x != x), None) or function(*args)


def _log(x: float, base: Optional[float] = None) -> float:
    if x == 0.0:
        return -math.inf
    return math.log(x) if base is None else {2.0: math.log2, 10.0: math.log10}[base](x)


def _fact(x: float) -> float:
    if x != x:
        return x
    if not 0 <= x <= 166 or x != math.floor(x):  # the next one is above 1e300
        raise CTExprError("overflow" if x > 166 else f"fact() needs a whole number that is not negative, not {format_number(x)}")
    return float(math.factorial(int(x)))


# name -> (min args, max args, implementation)
_FUNCTIONS: dict[str, tuple[int, int, Callable[..., float]]] = {
    "abs": (1, 1, abs),
    "ceil": (1, 1, _to_whole(math.ceil)),
    "cos": (1, 1, math.cos),
    "exp": (1, 1, math.exp),
    "fact": (1, 1, _fact),
    "floor": (1, 1, _to_whole(math.floor)),
    "frac": (1, 1, lambda x: x - math.trunc(x)),
    "ifthen": (3, 3, lambda c, a, b: c if c != c else a if c != 0.0 else b),
    "log": (1, 1, _log),
    "log10": (1, 1, lambda x: _log(x, 10.0)),
    "log2": (1, 1, lambda x: _log(x, 2.0)),
    "logit": (1, 1, lambda x: math.inf if x == 1.0 else _log(x / (1.0 - x))),
    "max": (2, 999, _defined(max)),
    "min": (2, 999, _defined(min)),
    "mod": (2, 2, lambda x, y: x if y == 0.0 else math.fmod(x, y)),
    "power": (2, 2, _defined(_whole_power)),
    "round": (1, 2, _round),
    "sign": (1, 1, _defined(lambda x: float((x > 0) - (x < 0)))),
    "sin": (1, 1, math.sin),
    "sqr": (1, 1, lambda x: x * x),
    "sqrt": (1, 1, math.sqrt),
    "tan": (1, 1, math.tan),
    "trunc": (1, 1, _to_whole(math.trunc)),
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
    ``constant=True`` (numbers in data) refuses a division by zero, which $eval turns into INF or UNDF.
    ``nonstop=True`` gives the results of GAMS for all operations that have no finite one, instead of an error.
    ``number`` reads a literal, and ``rng`` makes the numbers of ``uniform``, which are refused without it.
    ``lookup(name, arg)`` resolves ``card(arg)``, ``errorlevel`` and scalars, or returns None.
    """

    def __init__(
        self,
        text: str,
        lookup: Callable[[str, Optional[str]], Optional[float]],
        embedded: bool = False,
        constant: bool = False,
        nonstop: bool = False,
        number: Callable[[str], float] = lambda literal: _checked(float(literal)),
        rng: Optional[random.Random] = None,
        dollar_eval: bool = False,
    ) -> None:
        self.number = number
        self.rng = rng
        self.text = text
        self.lookup = lookup
        self.embedded = embedded
        self.constant = constant
        self.nonstop = nonstop
        self.dollar_eval = dollar_eval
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
            if self.text.startswith(sym, self.pos) and not (
                    sym in ("-", "<", "<=") and self.text.startswith(("->", "<=>"), self.pos)):  # a part of "->" or "<=>"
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
        left = self._and()
        while op := self._operator(("->", "<=>"), ("or", "xor", "imp", "eqv")):
            right = self._and()
            a, b = left != 0.0, right != 0.0
            left = self._truth({"or": a or b, "xor": a != b, "imp": not a or b, "eqv": a == b}[LOGICAL[op]], left, right)
        return left

    def _and(self) -> float:
        left = self._not()
        while self._operator((), ("and",)):
            right = self._not()
            left = self._truth(left != 0.0 and right != 0.0, left, right)
        return left

    def _not(self) -> float:
        if self._operator((), ("not",)):
            value = self._not()
            return self._truth(value == 0.0, value)
        return self._relation()

    def _relation(self) -> float:
        left = self._sum()
        while op := self._operator(_RELATIONS, tuple(WORD_RELATIONS)):
            op = WORD_RELATIONS.get(op, op)
            right = self._sum()
            if op in ("=", "==", "<>", "!="):
                # GAMS compares with a relative tolerance: (a-b)/(1+|b|) < 1e-12
                same = equal(left, right) or abs(left - right) / (1.0 + abs(right)) < 1e-12
                left = float(same == (op in ("=", "==")))
            else:
                left = self._truth(
                    {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[op], left, right)
        return left

    @staticmethod
    def _truth(value: bool, *operands: float) -> float:
        """1 or 0, or UNDF if an operand is."""
        return next((x for x in operands if x != x), float(value))

    def _sum(self) -> float:
        left = self._product()
        while op := self._operator(("+", "-"), glued=True):
            right = self._product()
            left = self._checked(left + right if op == "+" else left - right, left, right)
        return left

    def _product(self) -> float:
        left = self._unary()
        while not self.text.startswith("**", self.pos) and (op := self._operator(("*", "/"), glued=True)):
            right = self._unary()
            if self.constant and op == "/" and right == 0.0:
                raise CTExprError("division by zero")
            if op == "/" and right == 0.0:
                left = NAN if left == 0.0 or math.isnan(left) else math.copysign(math.inf, left)
            else:
                left = self._checked(left * right if op == "*" else left / right, left, right)
        return left

    def _unary(self) -> float:
        """A sign binds looser than a power: -3**2 is -9."""
        if sign := self._operator(("+", "-")):
            value = self._unary()
            return -value if sign == "-" else value
        return self._power()

    def _power(self) -> float:
        base = self._factor()
        while self._operator(("**", "^"), glued=True):
            base = self._call(_power, base, self._signed())
        return base

    def _signed(self) -> float:
        """The exponent, as in 2**-1."""
        if sign := self._operator(("+", "-")):
            value = self._signed()
            return -value if sign == "-" else value
        return self._factor()

    def _factor(self) -> float:
        base = self._primary()
        while self.text.startswith("$", self.pos):  # after a blank, "$" starts a directive
            self.pos += 1
            if self._signed() == 0.0:
                base = 0.0
        return base

    def _primary(self) -> float:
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
            return self.number(match.group())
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
        if (name in _FUNCTIONS or name in ("sameas", "uniform")) and not (self.embedded and self.depth == 0):
            self.pos = _BEFORE_ARGUMENTS.match(self.text, self.pos).end()  # type: ignore[union-attr]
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
        if name == "sameas" and (words := _SAMEAS.match(self.text, self.pos)):
            self.pos = words.end()
            left, right = (_unquoted(words[n]).lower() for n in (1, 2))
            return float(left == right)
        if name in ("uniform", "uniformint", "normal") and (self.rng is None or name != "uniform"):
            raise CTExprError(
                f"random numbers ({name}) are not available here; assign the value in the program, as in a = {name}(0,1)")
        if name not in _FUNCTIONS and name != "uniform":
            raise CTExprError(f"unsupported compile-time function {name!r}")
        self.pos += 1
        self.depth += 1
        args = [self.evaluate()]
        while self._operator((",",)):
            args.append(self.evaluate())
        self._close(")")
        low, high, impl = _FUNCTIONS[name] if name != "uniform" else (2, 2, self.rng.uniform)  # type: ignore[union-attr]
        if not low <= len(args) <= high:
            raise CTExprError(f"{name}() got {len(args)} argument(s)")
        return self._call(impl, *args)

    @staticmethod
    def _known(name: str, value: Optional[float]) -> float:
        if value is None:
            raise CTExprError(f"unknown name {name!r}")
        return value

    def _checked(self, value: float, *operands: float) -> float:
        # EVAL01: arithmetic on in-range operands in $eval can yield +/-INF, then UNDF.
        # Keep rejecting overflows involving numbers outside the GAMS literal range.
        if self.dollar_eval and math.isinf(value) and all(abs(x) < 1e300 for x in operands):
            return value
        return value if self.nonstop else _checked(value, *operands)

    def _call(self, impl: Callable[..., float], *args: float) -> float:
        """Domain errors give UNDF, and a pole such as log(0) or 0**-1 gives INF. An overflow is an error."""
        try:
            value = float(impl(*args))
        except CTExprError:
            if self.nonstop:
                return NAN
            raise
        except ValueError:
            return NAN
        except OverflowError as exc:
            if any(map(math.isinf, args)):
                return NAN
            raise CTExprError("overflow") from exc
        return value if 0.0 in args else self._checked(value, *args)
