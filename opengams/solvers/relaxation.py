"""Bounds on nonlinear equations that hold on a whole box, for proofs of global optimality and infeasibility.

A local NLP solver proves nothing about points it has not seen. What this module derives does: every equation is taken
as written, with exact rational constants, and gives

- linear inequalities that all its solutions within the box satisfy (tangents where a term is convex, secants where it
  is concave, McCormick planes for products), see ``Relaxation.cuts``, and
- tighter bounds of its variables, see ``tighten``.

Where nothing can be derived, a cut is missing or a bound infinite. That weakens a proof, but never makes it wrong.
"""

from __future__ import annotations

import math
import sys
from collections import Counter
from decimal import Decimal
from fractions import Fraction
from typing import Any, Callable, Iterable, Optional, Sequence

from opengams.ir import EqSense, EquationIR, VariableIR
from opengams.lang.ad import NLAbsent, NLConst, NLNode, NLUnaryOp, NLVar
from opengams.lang.precise import PRECISIONS, _outward, _Rules, _Undecided

Range = tuple[float, float]
Line = tuple[Fraction, dict[int, Fraction]]  # constant and coefficients of an affine function

INF = math.inf
_LARGEST, _SMALLEST = sys.float_info.max, 5e-324
ANY: Range = (-INF, INF)
ROW_TOLERANCE = 1e-6  # solvers may violate a row by this, so nothing within it is called infeasible
_ZERO, _ONE = Fraction(0), Fraction(1)
_EXACT_PSD = 40  # columns up to which a singular matrix is examined in rational numbers


class Infeasible(Exception):
    """No point of the box satisfies the equations, even with ``ROW_TOLERANCE``."""


class Atom:
    """A nonlinear operation on forms. ``param`` is the exponent of ``pow``."""

    __slots__ = ("op", "args", "param", "node")

    def __init__(self, op: str, args: tuple[Form, ...], param: float = 0.0, node: Optional[NLNode] = None) -> None:
        self.op, self.args, self.param, self.node = op, args, param, node


class Form:
    """constant + linear terms + products of two variables + multiples of atoms, all with exact coefficients."""

    __slots__ = ("const", "lin", "quad", "atoms", "psd")

    def __init__(self, const: Fraction = _ZERO, lin: Optional[dict[int, Fraction]] = None) -> None:
        self.const = const
        self.lin: dict[int, Fraction] = {} if lin is None else lin
        self.quad: dict[tuple[int, int], Fraction] = {}  # by columns i <= j
        self.atoms: dict[Atom, Fraction] = {}
        self.psd: dict[tuple[int, bool, frozenset[int]], bool] = {}

    @property
    def is_affine(self) -> bool:
        return not self.quad and not self.atoms

    @property
    def is_constant(self) -> bool:
        return self.is_affine and not self.lin

    def columns(self) -> set[int]:
        found = set(self.lin) | {col for pair in self.quad for col in pair}
        return found.union(*(arg.columns() for atom in self.atoms for arg in atom.args))

    def add(self, other: Form, factor: Fraction) -> Form:
        self.const += factor * other.const
        terms: list[tuple[dict[Any, Fraction], dict[Any, Fraction]]] = [
            (self.lin, other.lin), (self.quad, other.quad), (self.atoms, other.atoms)]
        for mine, theirs in terms:
            for key, value in theirs.items():
                total = mine.get(key, _ZERO) + factor * value
                if total:
                    mine[key] = total
                else:
                    mine.pop(key, None)
        return self

    def times(self, factor: Fraction) -> Form:
        return Form().add(self, factor)


def _of_atom(atom: Atom) -> Form:
    form = Form()
    form.atoms[atom] = _ONE
    return form


def _product(a: Form, b: Form) -> Form:
    if a.is_constant or b.is_constant:
        return b.times(a.const) if a.is_constant else a.times(b.const)
    if a.is_affine and b.is_affine:
        if a is b and (a.const or len(a.lin) > 1):  # its range is sharper than that of the products
            return _of_atom(Atom("pow", (a,), 2.0))
        return _expanded(a, b)
    for x, log in ((a, b), (b, a)):  # x*log(x) is convex, which the product of the two does not show
        if x.is_affine and not (log.lin or log.quad or log.const) and len(log.atoms) == 1:
            ((atom, factor),) = log.atoms.items()
            if atom.op == "log" and (atom.args[0].const, atom.args[0].lin) == (x.const, x.lin) and atom.args[0].is_affine:
                return _of_atom(Atom("entropy", (x,))).times(-factor)
    return _of_atom(Atom("*", (a, b)))


def _expanded(a: Form, b: Form) -> Form:
    form = Form(a.const * b.const)
    form.add(Form(_ZERO, dict(a.lin)), b.const).add(Form(_ZERO, dict(b.lin)), a.const)
    for i, p in a.lin.items():
        for j, q in b.lin.items():
            key = (min(i, j), max(i, j))
            form.quad[key] = form.quad.get(key, _ZERO) + p * q
    form.quad = {key: value for key, value in form.quad.items() if value}
    return form


def _power(base: Form, exponent: Form, node: NLNode) -> Form:
    if not exponent.is_constant:
        if base.is_constant and base.const > 0 and exponent.is_affine:
            return _of_atom(Atom("base", (exponent,), float(base.const)))
        return _of_atom(Atom("?", (base, exponent), node=node))
    p = exponent.const
    if p in (0, 1):
        return base.times(_ONE) if p else Form(_ONE)
    if base.is_constant and p.denominator == 1 and abs(p) <= 64 and base.const:
        return Form(base.const ** int(p))
    if p == 2:
        return _product(base, base) if base.is_affine else _of_atom(Atom("pow", (base,), 2.0))
    if float(p) == round(p) != p:  # an integer in floats only
        return _of_atom(Atom("?", (base, exponent), node=node))
    return _of_atom(Atom("pow", (base,), float(p)))


# Operations whose shape is known; all others only have a range
_CURVED = {"exp", "log", "log2", "log10", "sqrt", "abs", "entropy", "cosh"}


def form_of(root: NLNode, fixed: dict[int, float], number: Callable[[float], Fraction] = Fraction) -> Form:
    """The expression with exact constants. ``fixed`` gives the values of columns that count as constants.

    ``number`` says what a float in the expression stands for.
    """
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
    uses = Counter(id(child) for node in order for child in node.children())
    forms: dict[int, Form] = {}
    for node in order:
        args = [forms[id(child)] for child in node.children()]
        op = getattr(node, "op", "")
        if isinstance(node, NLConst):
            form = Form(number(node.value))
        elif isinstance(node, NLAbsent):
            form = _of_atom(Atom("absent", (), node=node))
        elif isinstance(node, NLVar):
            form = Form(Fraction(fixed[node.col])) if node.col in fixed else Form(_ZERO, {node.col: _ONE})
        elif isinstance(node, NLUnaryOp):
            if op in ("+", "-"):
                form = args[0].times(_ONE if op == "+" else -_ONE)
            elif op == "sqr":
                form = _power(args[0], Form(Fraction(2)), node)
            else:
                form = _of_atom(Atom(op if op in _CURVED else "?", (args[0],), node=node))
        elif op in ("+", "-"):
            left = args[0]
            if uses[id(node.children()[0])] > 1:
                left = left.times(_ONE)
            form = left.add(args[1], _ONE if op == "+" else -_ONE)  # in place, so that long sums are not copied
        elif op == "*":
            form = _product(args[0], args[1])
        elif op == "/" and args[1].is_constant and args[1].const:
            form = args[0].times(1 / args[1].const)
        elif op == "/":
            form = _product(args[0], _of_atom(Atom("pow", (args[1],), -1.0)))
        elif op == "**":
            form = _power(args[0], args[1], node)
        elif op in ("min", "max"):
            form = _of_atom(Atom(op, (args[0], args[1])))
        else:
            form = _of_atom(Atom("?", tuple(args), node=node))
        forms[id(node)] = form
    return forms[id(root)]


# ---------------------------------------------------------------------------
# Ranges. Every operation rounds outward; the C library is trusted to a few units in the last place.
# ---------------------------------------------------------------------------


def _down(value: float) -> float:
    return value if math.isinf(value) else value - 1e-15 * abs(value) - 1e-300 if value else 0.0


def _up(value: float) -> float:
    return -_down(-value)


def _call(f: Callable[[float], float], x: float, overflow: float = INF) -> float:
    try:
        return f(x)
    except OverflowError:
        return overflow


def _mul(a: float, b: float) -> float:
    return a * b if a and b else 0.0  # 0 times an unbounded range is 0


def _enclosed(value: Fraction) -> Range:
    """The value between two floats. They are equal if it is one, and may be 0 or infinite if it is out of their reach."""
    try:
        nearest = float(value)
    except OverflowError:
        return (_LARGEST, INF) if value > 0 else (-INF, -_LARGEST)
    exact = Fraction(nearest)
    return (nearest if exact <= value else math.nextafter(nearest, -INF),
            nearest if exact >= value else math.nextafter(nearest, INF))


def _reachable(low: float, high: float) -> Range:
    """A lower end that overflowed is only known to be beyond the largest float, and likewise an upper one."""
    return min(low, _LARGEST), max(high, -_LARGEST)


def _times(a: Range, b: Range) -> Range:
    ends = [_mul(p, q) for p in a for q in b]
    low, high = _down(min(ends)), _up(max(ends))
    if 0.0 in ends and any(p and q and not p * q for p in a for q in b):  # not 0, but too small for a float
        low, high = min(low, -_SMALLEST), max(high, _SMALLEST)
    return _reachable(low, high)


def _scaled(a: Range, factor: Fraction) -> Range:
    return _times(a, _enclosed(factor))


def _total(parts: Iterable[Range]) -> Range:
    low = high = size = 0.0
    count = 0
    for count, (a, b) in enumerate(parts, 1):
        low, high = low + a, high + b
        size += (abs(a) if a > -INF else 0.0) + (abs(b) if b < INF else 0.0)
    pad = 2e-16 * (count + 4) * size
    if math.isnan(low) or math.isnan(high) or pad == INF:
        return ANY
    return _reachable(low - pad, high + pad)


def _pow(u: float, p: float) -> float:
    if u == 0.0:
        return 0.0 if p > 0.0 else INF
    if math.isinf(u):
        return (0.0 if p < 0.0 else INF) if u > 0.0 or p % 2.0 == 0.0 else (0.0 if p < 0.0 else -INF)
    return _call(lambda v: math.pow(v, p), u, INF if u > 0.0 or p % 2.0 == 0.0 else -INF)


def _entropy(u: float) -> float:
    return -INF if u == INF else -u * math.log(u) if u > 0.0 else 0.0


_LOGS: dict[str, tuple[Callable[[float], float], float]] = {
    "log": (math.log, 1.0), "log2": (math.log2, math.log(2.0)), "log10": (math.log10, math.log(10.0))}


def _domain(atom: Atom, u: Range) -> Range:
    """The part of the argument's range in which the operation is defined."""
    op, p = atom.op, atom.param
    if op in _LOGS or op in ("sqrt", "entropy") or op == "pow" and (p != round(p) or p < 0.0 <= u[0]):
        if u[1] < 0.0 or u[1] == 0.0 and (op in _LOGS or op == "pow" and p < 0.0):
            raise Infeasible(f"the argument of {op} is negative")
        return max(u[0], 0.0), u[1]
    return u


def _curvature(atom: Atom, u: Range) -> int:
    """1 if the operation is convex on the range, -1 if it is concave, 0 if neither is known."""
    op, p = atom.op, atom.param
    if op in ("exp", "abs", "cosh", "base"):
        return 1
    if op in _LOGS or op in ("sqrt", "entropy"):
        return -1
    if op != "pow" or abs(p - 1.0) < 1e-9:  # there a curve is hardly distinguishable from a rounded tangent
        return 0
    if p > 0.0 and p % 2.0 == 0.0:
        return 1
    if u[0] >= 0.0:
        return -1 if 0.0 < p < 1.0 else 1
    if u[1] <= 0.0 and p == round(p):
        return 1 if p % 2.0 == 0.0 else -1
    return 0


def _value(atom: Atom, u: float) -> float:
    """The operation in floats, including the ends of its range."""
    op = atom.op
    if op == "exp":
        return 0.0 if u == -INF else _call(math.exp, u)
    if op == "base":
        return _value(Atom("exp", ()), _mul(u, math.log(atom.param)))
    if op == "cosh":
        return _call(math.cosh, u)
    if op == "abs":
        return abs(u)
    if op == "sqrt":
        return math.sqrt(u) if u < INF else INF
    if op in _LOGS:
        return -INF if u <= 0.0 else _LOGS[op][0](u)
    return _entropy(u) if op == "entropy" else _pow(u, atom.param)


def _slope(atom: Atom, u: float) -> float:
    op = atom.op
    if op == "exp":
        return math.exp(u)
    if op == "base":
        return math.log(atom.param) * _value(atom, u)
    if op == "cosh":
        return math.sinh(u)
    if op == "abs":
        return math.copysign(1.0, u) if u else 0.0
    if op == "sqrt":
        return 0.5 / math.sqrt(u)
    if op in _LOGS:
        return 1.0 / (u * _LOGS[op][1])
    return -1.0 - math.log(u) if op == "entropy" else atom.param * _pow(u, atom.param - 1.0)


def _error(atom: Atom, u: float, value: float) -> float:
    """A generous bound on the rounding error of ``_value``."""
    if atom.op in ("exp", "base", "cosh"):  # the argument is rounded, too
        return 4e-15 * (1.0 + abs(u) + abs(math.log(atom.param) * u if atom.op == "base" else 0.0)) * abs(value) + 1e-300
    if atom.op == "pow" and 0.0 < abs(u) < INF:  # so is the exponent
        return 4e-15 * (1.0 + abs(math.log(abs(u)))) * abs(value) + 1e-300
    return 4e-15 * (abs(value) + (abs(u) if atom.op == "entropy" else 0.0)) + 1e-300


class Relaxation:
    """Ranges and linear bounds of forms on one box. ``point`` is where the linear bounds should be sharp."""

    def __init__(self, low: Sequence[float], high: Sequence[float], point: Sequence[float] = ()) -> None:
        self.low, self.high, self.point = low, high, point
        self._ranges: dict[Atom, Range] = {}
        self._values: dict[Atom, float] = {}
        self._lines: dict[tuple[Atom, int], Optional[Line]] = {}

    # -- ranges -------------------------------------------------------------

    def column(self, col: int) -> Range:
        return self.low[col], self.high[col]

    def parts(self, form: Form) -> Iterable[tuple[object, Fraction, Range]]:
        """The terms of a form without its constant: key, coefficient, and range of the term."""
        for col, c in form.lin.items():
            yield col, c, _scaled(self.column(col), c)
        for (i, j), c in form.quad.items():
            yield (i, j), c, _scaled(self.pair(i, j), c)
        for atom, c in form.atoms.items():
            yield atom, c, _scaled(self.atom(atom), c)

    def pair(self, i: int, j: int) -> Range:
        a, b = self.column(i), self.column(j)
        if i != j:
            return _times(a, b)
        near, far = sorted(map(abs, a))
        return 0.0 if a[0] <= 0.0 <= a[1] else max(0.0, _times((near, near), (near, near))[0]), _times((far, far), (far, far))[1]

    def range(self, form: Form) -> Range:
        const = _enclosed(form.const)
        return const if form.is_constant else _total([const, *(part for _, _, part in self.parts(form))])

    def atom(self, atom: Atom) -> Range:
        found = self._ranges.get(atom)
        if found is None:
            found = self._ranges[atom] = self._atom(atom)
        return found

    def _atom(self, atom: Atom) -> Range:
        op = atom.op
        if op == "absent":
            assert isinstance(atom.node, NLAbsent)
            return atom.node.lower, atom.node.upper
        args = [self.range(arg) for arg in atom.args]
        if op == "*":
            return _times(args[0], args[1])
        if op == "min":
            return min(args[0][0], args[1][0]), min(args[0][1], args[1][1])
        if op == "max":
            return max(args[0][0], args[1][0]), max(args[0][1], args[1][1])
        if op == "?":
            return self._other(atom, args)
        u = _domain(atom, args[0])
        if op == "pow" and atom.param < 0.0 and u[0] < 0.0 < u[1]:
            return ANY
        if op == "pow" and atom.param < 0.0 and u[1] == 0.0:
            return (-INF, 0.0) if atom.param % 2.0 else (0.0, INF)
        ends = [_value(atom, end) for end in u]
        low, high = min(ends), max(ends)
        if op in ("abs", "cosh") or op == "pow" and atom.param > 0.0 and atom.param % 2.0 == 0.0:
            if u[0] < 0.0 < u[1]:
                low = 1.0 if op == "cosh" else 0.0
        if op == "entropy" and u[0] < math.exp(-1.0) < u[1]:
            high = math.exp(-1.0)
        largest = max((abs(v) for v in u if math.isfinite(v)), default=0.0)
        pads = [0.0 if math.isinf(end) else _error(atom, largest, end) for end in (low, high)]
        low, high = low - pads[0], high + pads[1]
        low, high = _reachable(low, high)
        return (max(low, 0.0) if op in ("exp", "base", "abs", "sqrt") or op == "pow" and u[0] >= 0.0 else low), high

    @staticmethod
    def _other(atom: Atom, args: Sequence[Range]) -> Range:
        assert atom.node is not None
        try:
            values = {id(child): (Decimal(low), Decimal(high)) for child, (low, high) in zip(atom.node.children(), args)}
            low, high = _Rules(PRECISIONS[0]).constant(atom.node, values, {})
            return _outward(low, -INF), _outward(high, INF)
        except (_Undecided, ArithmeticError, ValueError):
            return ANY

    # -- linear bounds --------------------------------------------------------

    def value(self, form: Form) -> float:
        """The form at the point, in floats; anything within its range if it is not defined there."""
        x = self.point
        total = float(form.const) + math.fsum(float(c) * x[col] for col, c in form.lin.items())
        total += math.fsum(float(c) * x[i] * x[j] for (i, j), c in form.quad.items())
        for atom, c in form.atoms.items():
            if atom not in self._values:
                self._values[atom] = self._atom_value(atom)
            total += float(c) * self._values[atom]
        return total

    def _atom_value(self, atom: Atom) -> float:
        low, high = self.atom(atom)
        middle = min(max(0.0, low), high) if math.isinf(low) or math.isinf(high) else 0.5 * low + 0.5 * high
        if atom.op in ("?", "absent"):
            return middle
        args = [self.value(arg) for arg in atom.args]
        try:
            value = args[0] * args[1] if atom.op == "*" else min(args) if atom.op == "min" else max(args) if atom.op == "max" else (
                _value(atom, args[0]))
        except (ArithmeticError, ValueError):
            value = middle
        return min(max(value, low), high) if math.isfinite(value) else middle

    def line(self, form: Form, sign: int) -> Optional[Line]:
        """An affine function that is nowhere in the box above sign*form, or None."""
        const, line = sign * form.const, {col: sign * c for col, c in form.lin.items()}

        def include(part: Optional[Line], factor: Fraction = _ONE) -> bool:
            nonlocal const
            if part is None:
                return False
            const += factor * part[0]
            for col, c in part[1].items():
                line[col] = line.get(col, _ZERO) + factor * c
            return True

        atoms = dict(form.atoms)
        # The squares of sums and the products may be convex only together
        squares = [atom for atom in atoms if atom.op == "pow" and atom.param == 2.0 and atom.args[0].is_affine]
        quad = form.quad
        if squares and (quad or any(sign * atoms[atom] < 0 for atom in squares)):
            whole = Form()
            whole.quad = dict(quad)
            for atom in squares:
                whole.add(_expanded(atom.args[0], atom.args[0]), atoms[atom])
            if self._is_convex(form, whole.quad, sign, expanded=True):
                quad = whole.quad
                include((sign * whole.const, {col: sign * c for col, c in whole.lin.items()}))
                for atom in squares:
                    del atoms[atom]
        if quad:
            if self._is_convex(form, quad, sign, expanded=quad is not form.quad):
                include(self._tangent(quad, sign))
            else:
                for (i, j), c in quad.items():
                    if not include(self._pair_line(i, j, 1 if sign * c > 0 else -1), abs(c)):
                        return None
        for atom, c in atoms.items():
            if not include(self._atom_line(atom, 1 if sign * c > 0 else -1), abs(c)):
                return None
        return const, line

    def _is_convex(self, form: Form, quad: dict[tuple[int, int], Fraction], sign: int, expanded: bool = False) -> bool:
        free = frozenset(col for pair in quad for col in pair if self.low[col] < self.high[col])
        key = sign, expanded, free
        if key not in form.psd:  # what is convex stays so if variables are fixed
            form.psd[key] = any(
                convex and known[:2] == key[:2] and free <= known[2] for known, convex in form.psd.items()
            ) or _is_psd(quad, free, sign)
        return form.psd[key]

    def _tangent(self, quad: dict[tuple[int, int], Fraction], sign: int) -> Line:
        # Of a fixed variable any value gives the tangent as long as it is the fixed one
        x = {col: Fraction(min(max(self.point[col], self.low[col]), self.high[col])) for pair in quad for col in pair}
        const, line = _ZERO, dict.fromkeys(x, _ZERO)
        for (i, j), c in quad.items():
            const -= sign * c * x[i] * x[j]
            line[i] += sign * c * x[j]
            line[j] += sign * c * x[i]
        return const, line

    def _pair_line(self, i: int, j: int, sign: int) -> Optional[Line]:
        if i == j:
            return self._curved(Atom("pow", (Form(_ZERO, {i: _ONE}),), 2.0), sign)
        return self._mccormick(Form(_ZERO, {i: _ONE}), Form(_ZERO, {j: _ONE}), self.column(i), self.column(j), sign)

    def _mccormick(self, a: Form, b: Form, u: Range, v: Range, sign: int) -> Optional[Line]:
        best, best_value = None, -INF
        for p, q in ((u[0], v[0]), (u[1], v[1])) if sign > 0 else ((u[0], v[1]), (u[1], v[0])):
            if math.isinf(p) or math.isinf(q):
                continue
            # sign*(a - p)*(b - q) >= 0, so sign*a*b >= sign*(q*a + p*b - p*q)
            p_, q_ = Fraction(p), Fraction(q)
            first = self.line(a, 1 if sign * q_ > 0 else -1) if q_ else (_ZERO, {})
            second = self.line(b, 1 if sign * p_ > 0 else -1) if p_ else (_ZERO, {})
            if first is None or second is None:
                continue
            found = _sum(((first, abs(q_)), (second, abs(p_))), -sign * p_ * q_)
            value = self._at_point(found)
            if value > best_value:
                best, best_value = found, value
        return best

    def _at_point(self, line: Line) -> float:
        return float(line[0]) + math.fsum(float(c) * self.point[col] for col, c in line[1].items())

    def _atom_line(self, atom: Atom, sign: int) -> Optional[Line]:
        key = (atom, sign)
        if key not in self._lines:
            line = None
            if atom.op == "*":
                a, b = atom.args
                line = self._mccormick(a, b, self.range(a), self.range(b), sign)
            elif atom.op in ("min", "max") and (sign > 0) == (atom.op == "max"):
                lines = [found for arg in atom.args if (found := self.line(arg, sign)) is not None]
                line = max(lines, key=self._at_point, default=None)
            elif atom.op not in ("min", "max", "?", "absent"):
                line = self._curved(atom, sign)
            if line is None:  # a constant is a bound, too
                low, high = self.atom(atom)
                end = low if sign > 0 else -high
                line = (Fraction(end), {}) if math.isfinite(end) else None
            self._lines[key] = line
        return self._lines[key]

    def _curved(self, atom: Atom, sign: int) -> Optional[Line]:
        """The tangent of a function of one argument where sign*f is convex, and the secant where it is concave."""
        u = _domain(atom, self.range(atom.args[0]))
        shape = _curvature(atom, u) * sign
        if shape == 0:
            return None
        try:
            if shape > 0:
                at = min(max(self.value(atom.args[0]), u[0]), u[1])
                if atom.op == "pow" and atom.param == 2.0:  # without any rounding
                    slope = Fraction(sign) * 2 * Fraction(at)
                    const = -sign * Fraction(at) ** 2
                else:
                    if _domain(atom, ANY)[0] == 0.0 or atom.param < 0.0:  # the slope at 0 may be infinite
                        at = min(max(at, 1e-9), u[1]) if u[0] >= 0.0 else max(min(at, -1e-9), u[0])
                    value, steep = _value(atom, at), _slope(atom, at)
                    if at and abs(steep) < 1e-290:  # too small for its accuracy to be known
                        return None
                    # The rounded slope lifts the line far from the point, by no more than this where it matters
                    reach = min(max(u[1] - at, at - u[0]), 1e6 * (1.0 + abs(at)))
                    pad = _error(atom, at, value) + 4e-15 * abs(steep) * (reach + abs(at))
                    slope = sign * Fraction(steep)
                    const = sign * Fraction(value) - slope * Fraction(at) - Fraction(pad)
            else:
                if math.isinf(u[0]) or math.isinf(u[1]):
                    return None
                ends = [sign * _value(atom, end) - _error(atom, end, _value(atom, end)) for end in u]
                if not all(map(math.isfinite, ends)):
                    return None
                width = Fraction(u[1]) - Fraction(u[0])
                slope = (Fraction(ends[1]) - Fraction(ends[0])) / width if width else _ZERO
                const = min(Fraction(ends[0]) - slope * Fraction(u[0]), Fraction(ends[1]) - slope * Fraction(u[1]))
        except (ArithmeticError, ValueError):
            return None
        inner = self.line(atom.args[0], 1 if slope > 0 else -1) if slope else (_ZERO, {})
        return None if inner is None else _sum(((inner, abs(slope)),), const)

    def cuts(self, form: Form, sense: EqSense) -> list[Line]:
        """Affine functions that are not positive at any point of the box at which ``form (sense) 0`` holds."""
        signs = {EqSense.LE: (1,), EqSense.GE: (-1,), EqSense.EQ: (1, -1)}.get(sense, ())
        return [line for sign in signs if (line := self.line(form, sign)) is not None]


def _sum(parts: Iterable[tuple[Line, Fraction]], const: Fraction) -> Line:
    total: dict[int, Fraction] = {}
    for (c, line), factor in parts:
        const += factor * c
        for col, value in line.items():
            total[col] = total.get(col, _ZERO) + factor * value
    return const, total


def _is_psd(quad: dict[tuple[int, int], Fraction], free: frozenset[int], sign: int) -> bool:
    """Whether sign*quad is convex in the free columns, by elimination. The others are constants."""
    cols = sorted(free)
    n = len(cols)
    place = {col: k for k, col in enumerate(cols)}
    exact = [[_ZERO] * n for _ in range(n)]
    for (i, j), c in quad.items():
        if i in place and j in place:
            a, b = place[i], place[j]
            exact[a][b] += sign * c / 2
            exact[b][a] += sign * c / 2
    if any(exact[k][k] < 0 or not exact[k][k] and any(exact[k]) for k in range(n)):
        return False
    # In floats first. Powers of 2 bring the diagonal between 1/2 and 4, whatever its size. If the matrix stays definite after it is reduced by far more than the
    # rounding errors of the elimination, it is definite. The size of the pivots alone would not show that
    shift = [Fraction(2) ** -((exact[k][k].numerator.bit_length() - exact[k][k].denominator.bit_length()) // 2) for k in range(n)]
    margin = 1e-14 * n * n
    try:
        scaled = [[float(value * shift[i] * shift[j]) - (margin if i == j else 0.0) if value else 0.0 for j, value in enumerate(row)]
                  for i, row in enumerate(exact)]
    except OverflowError:  # an entry far beyond those on the diagonal
        return False
    return _eliminate(scaled) or n <= _EXACT_PSD and _eliminate(exact)


def _eliminate(m: list[list]) -> bool:
    """Whether a symmetric matrix is positive semidefinite. Overwrites it."""
    n = len(m)
    for k in range(n):
        pivot = m[k][k]
        if pivot < 0:
            return False
        if not pivot:
            if any(m[k][k + 1:]):
                return False
            continue
        for i in range(k + 1, n):
            if m[k][i]:
                factor = m[k][i] / pivot
                row, above = m[i], m[k]
                for j in range(i, n):
                    if above[j]:
                        row[j] -= factor * above[j]
    return True


# ---------------------------------------------------------------------------
# Bound tightening: what an equation says about each of its variables, given the ranges of the others
# ---------------------------------------------------------------------------


def _inverse(atom: Atom, wanted: Range, u: Range) -> Range:
    """Arguments in the range u for which the operation is in the wanted range."""
    op, p = atom.op, atom.param
    low, high = wanted
    if op == "base":
        rate = math.log(p)
        inner = _inverse(Atom("exp", ()), wanted, ANY)
        return _times(inner, (_down(1.0 / rate), _up(1.0 / rate))) if rate else ANY
    if op == "exp":
        if high <= 0.0:
            raise Infeasible("exp is not positive")
        return math.log(low) if low > 0.0 else -INF, math.log(high) if high < INF else INF
    if op in _LOGS:
        rate = _LOGS[op][1]
        return _value(Atom("exp", ()), _mul(low, rate)), _value(Atom("exp", ()), _mul(high, rate))
    if op == "sqrt":
        if high < 0.0:
            raise Infeasible("a square root is not negative")
        return max(low, 0.0) ** 2, _call(lambda v: v ** 2, high)
    even = op == "abs" or op == "pow" and p % 2.0 == 0.0 and p > 0.0
    if even:
        if high < 0.0:
            raise Infeasible("an even power is not negative")
        near, far = max(low, 0.0), high
        if op == "pow":
            near, far = _pow(near, 1.0 / p) * (1.0 - 1e-14), _pow(far, 1.0 / p) * (1.0 + 1e-14)
        return near if u[0] >= 0.0 else -far, -near if u[1] <= 0.0 else far
    if op == "pow" and u[0] >= 0.0:
        if high < 0.0:
            raise Infeasible("the power of a positive number is not negative")
        ends = _pow(max(low, 0.0), 1.0 / p), _pow(high, 1.0 / p)
        return min(ends) * (1.0 - 1e-14), max(ends) * (1.0 + 1e-14)
    return ANY


class Box:
    """Bounds of all columns, which ``tighten`` narrows. Integer columns only have integral bounds."""

    def __init__(self, low: Sequence[float], high: Sequence[float], integers: frozenset[int] = frozenset()) -> None:
        self.low, self.high, self.integers = list(low), list(high), integers

    def copy(self) -> Box:
        return Box(self.low, self.high, self.integers)

    def restrict(self, col: int, wanted: Range) -> bool:
        """Intersect a column with a range; tells whether that made it much smaller."""
        low, high = wanted
        old_low, old_high = self.low[col], self.high[col]
        if col in self.integers:
            low = math.ceil(low - 1e-6) if math.isfinite(low) else low
            high = math.floor(high + 1e-6) if math.isfinite(high) else high
        else:  # a margin for the rounding of the operations that led here
            low, high = (end - s * (1e-12 * abs(end) + 1e-300) if math.isfinite(end) else end for end, s in ((low, 1.0), (high, -1.0)))
        new_low, new_high = max(old_low, float(low)), min(old_high, float(high))
        if new_low > new_high:
            if new_low - new_high > 1e-9 * max(1.0, abs(new_low)):
                raise Infeasible(f"no value of column {col} is left")
            return False  # equal but for rounding
        self.low[col], self.high[col] = new_low, new_high
        width, old = new_high - new_low, old_high - old_low
        return width < 0.9 * old if old < INF else (new_low, new_high) != (old_low, old_high)


def _require(form: Form, wanted: Range, box: Box, depth: int = 0) -> bool:
    """Tighten the columns of a form whose value has to be in the wanted range."""
    ranges = Relaxation(box.low, box.high)
    parts = [(None, _ONE, _enclosed(form.const)), *ranges.parts(form)]
    total = _total(part for _, _, part in parts)
    if total[0] > wanted[1] or total[1] < wanted[0]:
        raise Infeasible("an equation cannot hold")
    if total[0] >= wanted[0] and total[1] <= wanted[1]:
        return False  # it holds anyway
    ends = [Counter({k: 1 for k, (_, _, part) in enumerate(parts) if math.isinf(part[side])}) for side in (0, 1)]
    size = sum(abs(end) for _, _, part in parts for end in part if math.isfinite(end))
    finite = [math.fsum(part[side] for _, _, part in parts if math.isfinite(part[side])) for side in (0, 1)]
    changed = False
    for k, (key, c, part) in enumerate(parts):
        if key is None:
            continue
        # The sum of the other terms, whose rounding error is far below the margin
        rest = [None if len(inf) > (k in inf) else total - (part[side] if k not in inf else 0.0)
                for side, inf, total in zip((0, 1), ends, finite)]
        margin = 2e-16 * (len(parts) + 50) * size
        low = -INF if rest[1] is None else wanted[0] - rest[1] - margin
        high = INF if rest[0] is None else wanted[1] - rest[0] + margin
        if low == -INF and high == INF:
            continue
        factor = _enclosed(c)
        if factor[0] <= 0.0 <= factor[1]:
            continue
        need = _quotient((low, high), factor)
        if isinstance(key, int):
            changed |= box.restrict(key, need)
        elif isinstance(key, tuple):
            i, j = key
            if i == j:
                changed |= box.restrict(i, _inverse(Atom("pow", (), 2.0), need, box_range(box, i)))
            else:
                for a, b in ((i, j), (j, i)):
                    other = box_range(box, b)
                    if other[0] > 0.0 or other[1] < 0.0:
                        changed |= box.restrict(a, _quotient(need, other))
        elif isinstance(key, Atom) and depth < 20:
            changed |= _require_atom(key, need, box, depth)
    return changed


def _quotient(a: Range, b: Range) -> Range:
    low, high = sorted((1.0 / b[0], 1.0 / b[1]))
    return _times(a, _reachable(_down(low), _up(high)))


def box_range(box: Box, col: int) -> Range:
    return box.low[col], box.high[col]


def _require_atom(atom: Atom, need: Range, box: Box, depth: int) -> bool:
    if atom.op in ("?", "absent"):
        return False
    ranges = Relaxation(box.low, box.high)
    if atom.op == "*":
        changed = False
        for a, b in (atom.args, atom.args[::-1]):
            other = ranges.range(b)
            if other[0] > 0.0 or other[1] < 0.0:
                changed |= _require(a, _quotient(need, other), box, depth + 1)
        return changed
    if atom.op in ("min", "max"):  # min(a, b) >= low says a >= low and b >= low
        side = (need[0], INF) if atom.op == "min" else (-INF, need[1])
        return any([_require(arg, side, box, depth + 1) for arg in atom.args])
    (arg,) = atom.args
    u = _domain(atom, ranges.range(arg))
    low, high = need
    pad = 1e-14 * max((abs(end) for end in need if math.isfinite(end)), default=0.0)
    inner = _inverse(atom, (low - pad, high + pad), u) if atom.op not in ("entropy", "cosh") else ANY
    inner = _reachable(inner[0] - 1e-300, inner[1] + 1e-300)  # the inverse may underflow or overflow, too
    inner = max(inner[0], u[0]) if u[0] == 0.0 else inner[0], inner[1]
    return inner != ANY and _require(arg, inner, box, depth + 1)


class Row:
    """An equation as written, for proofs."""

    def __init__(self, eq: EquationIR, form: Form) -> None:
        self.name, self.sense, self.form = eq.full_name, eq.sense, form
        self.wanted = (-INF if eq.sense == EqSense.LE else -ROW_TOLERANCE, INF if eq.sense == EqSense.GE else ROW_TOLERANCE)


def rows_of(equations: Iterable[EquationIR], variables: Sequence[VariableIR]) -> list[Row]:
    """All equations of which something is known. Those left out only make the proofs weaker."""
    fixed = {v.col: v.lower for v in variables if v.lower == v.upper}
    rows = []
    for eq in equations:
        if eq.sense == EqSense.FREE:
            continue
        node = eq.exact() if eq.exact is not None else None
        node = node if node is not None else eq.nl_node
        if node is not None:
            try:
                form = form_of(node, fixed)
            except (ArithmeticError, ValueError):
                continue
        elif eq.nl_eval is None:
            form = Form(-Fraction(eq.rhs))
            form.add(Form(_ZERO, {col: Fraction(c) for col, c in eq.linear_coeffs.items() if col not in fixed}), _ONE)
            form.const += sum(Fraction(c) * Fraction(fixed[col]) for col, c in eq.linear_coeffs.items() if col in fixed)
        else:
            continue
        rows.append(Row(eq, form))
    return rows


def tighten(rows: Iterable[Row], box: Box, rounds: int, expired: Callable[[], bool]) -> None:
    """Narrow the box as far as single equations tell; raises ``Infeasible`` if nothing is left."""
    rows = list(rows)
    for _ in range(rounds):
        changed = False
        for row in rows:
            if expired():
                return
            try:
                changed |= _require(row.form, row.wanted, box)
            except (ArithmeticError, ValueError, RecursionError):
                continue
        if not changed:
            return
