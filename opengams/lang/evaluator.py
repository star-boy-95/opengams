"""Compiles GAMS expressions into Python closures and iterates over sparse index domains.

An expression is compiled once per statement and set of controlled indices. Its closures share a
*frame*: a list with one slot per index position and literal, so a key is built by one itemgetter
call. Domains of sums, assignments, loops and equations are joined: the planner starts from the
smallest set or parameter that restricts the domain and looks up the matching records of the
others through hash indexes, instead of testing every tuple of the Cartesian product.
"""

from __future__ import annotations

import itertools
import math
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Sequence, Union

from opengams.errors import EvaluationError
from opengams.gdx.model import EPS, UNDF, Key, fold_label, is_eps
from opengams.ir import _cns_decimal_context
from opengams.lang import ast_nodes as ast
from opengams.lang.ad import (
    SMOOTH_MIN_FUNCS,
    SMOOTH_UNARY_DEFAULTS,
    SMOOTH_UNARY_FUNCS,
    AffineExpr,
    NLBinOp,
    NLConst,
    NLFunction,
    NLNode,
    NLUnaryOp,
    SymExpr,
    _to_nl,
    sym_binary_func,
    sym_div,
    sym_minmax,
    sym_mul,
    sym_neg,
    sym_pow,
    sym_signpower,
    sym_smooth_min,
    sym_smooth_unary,
    sym_unary_func,
)
from opengams.lang.arith import (
    ACRONYM, ARITHMETIC, COMPARISONS, FUNCTIONS, INF, add, function, is_true, mapval, mul, neg
)
from opengams.lang.precise import is_nothing, loses_constants, precise_interval, rounded
from opengams.lang.storage import FIELD_NAMES, EqSymbol, Field, ParamSymbol, SetSymbol, VarSymbol, subkey

if TYPE_CHECKING:
    from opengams.lang.runtime import GAMSRuntime

Frame = list[Any]
Number = Callable[[Frame], float]
Step = Callable[[Frame], Iterator[None]]  # fills slots of the frame, once per tuple
Test = Callable[[Frame], bool]
IndexEnv = dict[str, tuple[str, Key]]  # controlled index -> (set name, labels)
Records = Union[ParamSymbol, Field, SetSymbol]


class Implied(tuple[str, Key]):
    """IndexEnv entry of a filter: ts(t) lets ts stand for t, but ts can still be controlled anew, as in sum(ts, ...)."""


LOGICAL_OPS = frozenset({"and", "or", "xor", "imp", "eqv"})
ADDITIVE_OPS = frozenset({"+", "-"})
VALUE_OPS = frozenset({*ARITHMETIC, *COMPARISONS})
FOLD = {"*": sym_mul, "/": sym_div}
RELATIONS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
REWRITTEN = ("ifthen", "centropy", "edist", "div", "poly")  # by _sym_call
# Functions of variables: fewest and most arguments
SYMBOLIC_ARGS = {
    **dict.fromkeys(("exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "sin", "cos", "tan", "arcsin", "arccos",
                     "arctan", "sigmoid", "sinh", "cosh", "tanh", "errorf", "entropy", "gamma", "loggamma"), (1, 1)),
    **dict.fromkeys(("signpower", "power", "rpower", "vcpower", "arctan2", "binomial"), (2, 2)), "min": (1, 99), "max": (1, 99),
    **dict.fromkeys(SMOOTH_UNARY_FUNCS, (1, 2)),
    **dict.fromkeys(SMOOTH_MIN_FUNCS, (2, 3)),
}
UNORDERED = ("is not ordered: its labels appear in another order earlier in the program. "
             "Declare the set before that place, or write $offOrder to use the order of the labels")
SET_ATTRS = {"val", "pos", "ord", "off", "len", "first", "last", "rev", "uel"}
TEXT_ATTRS = {"tl", "te", "ts"}
DERIVED_ATTRS = {"range", "slacklo", "slackup", "slack", "infeas"}  # computed from level and bounds, read only
BLANKET_SIZE = 100_000  # tuples from which a constant assignment to all of them is stored as a default
MAX_DIRECT_CHAIN = 4  # longer operator chains are evaluated in a loop, so recursion stays bounded


def unwind_left(expr: ast.Expr, ops: frozenset[str]) -> tuple[ast.Expr, list[ast.BinaryOp]]:
    """Split a left-leaning operator chain into its innermost left operand and the nodes to fold in order.

    The parser builds `a + b - c ...` as a left-deep spine, so walking it iteratively keeps
    recursion depth bounded by parenthesis nesting rather than by the number of terms.
    """
    spine: list[ast.BinaryOp] = []
    node = expr
    while isinstance(node, ast.BinaryOp) and node.op in ops:
        spine.append(node)
        node = node.left
    spine.reverse()
    return node, spine


def conjuncts(cond: Optional[ast.Expr]) -> list[ast.Expr]:
    """Conditions that must all hold: splits ``a and b`` and ``a $ b``."""
    if cond is None:
        return []
    if isinstance(cond, ast.DollarCond):
        return [*conjuncts(cond.cond), *conjuncts(cond.expr)]
    first, spine = unwind_left(cond, frozenset({"and"}))
    if not spine:
        return [cond]
    return [part for node in (first, *(n.right for n in spine)) for part in conjuncts(node)]


def has_varying_lag(ref: ast.SymbolRef) -> bool:
    """Whether a lag such as i+n takes its size from data."""
    return any(arg.lag_expr is not None and _constant(arg.lag_expr) is None for arg in ref.indices)


@dataclass
class Bind:
    """A controlled index: the set it runs over and the frame slots of its labels."""

    set: Optional[SetSymbol]
    slots: tuple[int, ...]


@dataclass
class KeyPart:
    """One position of an index list."""

    slot: int
    index: str = ""  # the plain index that fills the position
    set: Optional[SetSymbol] = None
    literal: Optional[str] = None
    offset: int = 0  # position within the tuple of a multi-dimensional set


@dataclass
class KeyPlan:
    parts: list[KeyPart]
    lags: list[Callable[[Frame], None]] = field(default_factory=list)
    filters: list[ast.SymbolRef] = field(default_factory=list)

    @property
    def slots(self) -> tuple[int, ...]:
        return tuple([p.slot for p in self.parts])


@dataclass(eq=False)
class Atom:
    """A set or parameter whose records restrict a domain."""

    symbol: Union[SetSymbol, ParamSymbol]
    parts: list[KeyPart]

    @property
    def records(self) -> Any:
        return self.symbol.element_set if isinstance(self.symbol, SetSymbol) else self.symbol.values


class Unit:
    """A compiled expression or statement with its frame layout."""

    def __init__(self) -> None:
        self.frame: Frame = []
        self.outer: dict[str, Bind] = {}  # indices controlled by surrounding statements
        self.singles: dict[str, Bind] = {}  # singleton sets used without control
        self.run: Callable[[Frame], Any] = lambda f: None

    def slot(self, value: Any = None) -> int:
        self.frame.append(value)
        return len(self.frame) - 1

    def start(self, env: IndexEnv) -> Frame:
        frame = self.frame.copy()
        for name, bind in self.outer.items():
            for slot, label in zip(bind.slots, env[name][1]):
                frame[slot] = label
        self.read_singles(frame)
        return frame

    def read_singles(self, frame: Frame) -> None:
        """Put the current elements of the singleton sets into the frame."""
        for bind in self.singles.values():
            if bind.set is not None:
                for slot, label in zip(bind.slots, bind.set.elements[0] if bind.set.elements else itertools.repeat(None)):
                    frame[slot] = label

    def __call__(self, env: IndexEnv) -> Any:
        return self.run(self.start(env))


@dataclass
class Scope:
    unit: Unit
    env: IndexEnv
    names: dict[str, Bind]  # indices controlled inside the unit
    in_equation: bool = False
    implied: dict[str, Bind] = field(default_factory=dict)  # set filters, which stand for their indices

    def inner(self) -> Scope:
        return Scope(self.unit, self.env, dict(self.names), self.in_equation, dict(self.implied))

    def controls(self, name: str) -> bool:
        return name in self.names or name in self.env and not isinstance(self.env[name], Implied)


class Evaluator:
    """Compiles and runs the expressions of one GAMSRuntime."""

    def __init__(self, runtime: GAMSRuntime) -> None:
        self.rt = runtime
        self.ctx = runtime.ctx
        self.epoch = 0  # changes with every declaration, which makes compiled code stale
        self._units: dict[tuple[int, str], tuple[Any, int, Any, Any]] = {}
        self._unfolded: Optional[Callable[[VarSymbol, Key], NLNode]] = None  # set while ``unfolded`` is active
        self.new_column: Callable[[VarSymbol, Key], int] = lambda symbol, key: -1

    # -- entry points ---------------------------------------------------

    def unit(self, node: Any, kind: str, env: IndexEnv, make: Callable[[Scope], Callable[[Frame], Any]],
             in_equation: bool = False) -> Unit:
        """The compiled form of ``node``, from the cache when it still fits."""
        shape = [(name, bound[0], len(bound[1])) for name, bound in env.items()]
        found = self._units.get((id(node), kind))
        if found is not None and found[1] == self.epoch and found[2] == shape:
            return found[3]
        unit = Unit()
        unit.run = make(Scope(unit, env, {}, in_equation))
        # self.epoch is read afterwards: compiling may supply the dimension of a symbol
        self._units[id(node), kind] = (node, self.epoch, shape, unit)
        return unit

    def number(self, expr: ast.Expr, env: IndexEnv) -> float:
        return self.unit(expr, "num", env, lambda sc: self.num(expr, sc))(env)

    def condition(self, expr: ast.Expr, env: IndexEnv) -> bool:
        return self.unit(expr, "cond", env, lambda sc: self.cond(expr, sc))(env)

    def string(self, expr: ast.Expr, env: IndexEnv) -> Optional[str]:
        """The text of a label, explanatory text or quoted string; None for a numeric expression."""
        if not self.is_text(expr):
            return None
        return self.unit(expr, "text", env, lambda sc: self.text(expr, sc))(env)

    # -- symbols and indices --------------------------------------------

    def find_set(self, name: str) -> Optional[SetSymbol]:
        """A set or alias; also the universe ``*`` and sameas as the set of pairs of equal labels."""
        found = self.ctx.resolve_set(name)
        if found is None and self.ctx.resolve_set_name(name) == "*":
            return self.rt.universe()
        if found is None and name == "sameas":
            return self.rt.identity()
        return found

    def _dim(self, symbol: SetSymbol) -> int:
        return self.ctx.set_dimension(symbol)

    def lookup(self, name: str, sc: Scope) -> Optional[Bind]:
        """The binding of a controlled index, or of a singleton set, which needs no control."""
        unit = sc.unit
        bind = sc.names.get(name) or sc.implied.get(name) or unit.outer.get(name) or unit.singles.get(name)
        if bind is not None:
            return bind
        if name in sc.env:
            set_name, labels = sc.env[name]
            bind = unit.outer[name] = Bind(self.find_set(set_name), tuple(unit.slot() for _ in labels))
            return bind
        symbol = self.find_set(name)
        if symbol is None or not symbol.singleton:
            return None
        bind = unit.singles[name] = Bind(symbol, tuple(unit.slot() for _ in range(self._dim(symbol))))
        return bind

    def key(self, args: Sequence[ast.IndexArg], sc: Scope, filters: bool = False) -> KeyPlan:
        plan = KeyPlan([])
        for arg in args:
            expr = arg.expr
            if arg.is_literal or isinstance(expr, ast.StringLit):
                assert isinstance(expr, ast.StringLit)
                label = fold_label(expr.value)
                plan.parts.append(KeyPart(sc.unit.slot(label), literal=label))
            elif not isinstance(expr, ast.SymbolRef):
                raise EvaluationError(f"Unsupported index argument: {arg}", arg.line)
            elif expr.indices:
                if not filters:
                    raise EvaluationError(
                        f"Set filter {expr.name}(...) is only allowed where indices are controlled", arg.line)
                inner = self.key(expr.indices, sc, filters=True)
                plan.parts += inner.parts
                plan.lags += inner.lags
                plan.filters += [*inner.filters, expr]
            else:
                self._index(arg, expr.name, plan, sc)
        return plan

    def _index(self, arg: ast.IndexArg, name: str, plan: KeyPlan, sc: Scope) -> None:
        bind = self.lookup(name, sc)
        if bind is None:
            raise EvaluationError(
                f"Uncontrolled set/index {name!r} (quote literal labels like '{name}')", arg.line)
        if arg.lag_expr is None and not arg.lag:
            plan.parts += [
                KeyPart(slot, name if len(bind.slots) == 1 else "", bind.set, offset=n) for n, slot in enumerate(bind.slots)
            ]
            return
        if len(bind.slots) != 1:
            raise EvaluationError(f"Lag/lead not supported on multi-dimensional set {name!r}", arg.line)
        symbol = bind.set
        if symbol is None:
            raise EvaluationError(f"Unknown set for lag/lead on {name!r}", arg.line)
        source, target, circular = bind.slots[0], sc.unit.slot(), arg.circular
        amount = _constant(arg.lag_expr) if arg.lag_expr is not None else float(arg.lag)
        offset = self.num(arg.lag_expr, sc) if amount is None and arg.lag_expr is not None else None

        def shift(f: Frame) -> None:
            lag = offset(f) if offset is not None else amount
            assert lag is not None
            if symbol.unordered and self.rt.needs_order(arg.line):
                raise EvaluationError(f"Lag/lead on {name!r}: set {symbol.name!r} {UNORDERED}", arg.line)
            if not math.isfinite(lag) or abs(lag - round(lag)) > 1e-9:
                raise EvaluationError(f"Lag/lead offset on {name!r} must be an integer, got {lag}", arg.line)
            f[target] = symbol.shifted(round(lag), circular).get(f[source]) if round(lag) else f[source]

        plan.lags.append(shift)
        plan.parts.append(KeyPart(target, set=symbol))

    def getter(self, plan: KeyPlan) -> Callable[[Frame], Key]:
        """Builds the key; a label outside a set (lag, empty singleton) is None, which no record has."""
        slots, lags = plan.slots, plan.lags
        if not slots:
            return lambda f: ()
        if len(slots) == 1:
            s = slots[0]
            build: Callable[[Frame], Key] = lambda f: (f[s],)
        else:
            build = itemgetter(*slots)
        if not lags:
            return build

        def lagged(f: Frame) -> Key:
            for shift in lags:
                shift(f)
            return build(f)

        return lagged

    def check(self, name: str, domain: list[str], plan: KeyPlan, line: int, scalar: bool = False,
              ) -> Callable[[Frame], Key]:
        """Validate the number of indices and their domain; returns the key builder.

        Indices whose set is a declared subset of the domain need no test. Others are tested when
        the key is built, and literals right here.
        """
        build = self.getter(plan)
        parts = plan.parts
        if scalar or not domain:
            if parts:
                raise EvaluationError(
                    f"Index arity mismatch for scalar {name!r}: expected 0, got {len(parts)}", line)
            return build
        expected = self.rt._domain_expanded_dim(domain, line)
        if len(parts) != expected:
            raise EvaluationError(f"Index arity mismatch for {name!r}: expected {expected}, got {len(parts)}", line)
        if self.rt._mode("uni", line):
            for p in parts:
                if p.literal is not None:
                    self.rt._labels.setdefault(p.literal, p.literal)
            self.rt._learn_labels()
            return build
        tests: list[tuple[int, int, SetSymbol, str]] = []
        at = 0
        for d in domain:
            if d == "*":
                at += 1
                continue
            symbol = self.find_set(d)
            if symbol is None:
                raise EvaluationError(f"Unknown domain set {d!r} for {name!r}", line)
            dim = self._dim(symbol)
            here = parts[at:at + dim]
            if all(p.literal is not None for p in here):
                self._member(name, tuple([p.literal or "" for p in here]), symbol, d, line)
            elif not all(p.set is not None and (
                    p.set is symbol and p.offset == n
                    or dim == 1 and self.rt._is_set_compatible_with_domain(p.set.name, symbol.name)
            ) for n, p in enumerate(here)):
                tests.append((at, at + dim, symbol, d))
            at += dim
        if not tests:
            return build

        def checked(f: Frame) -> Key:
            key = build(f)
            if None not in key:
                for low, high, symbol, d in tests:
                    self._member(name, key[low:high], symbol, d, line)
            return key

        return checked

    @staticmethod
    def _member(name: str, key: Key, symbol: SetSymbol, domain: str, line: int) -> None:
        if key not in symbol.element_set:
            raise EvaluationError(
                f"Domain violation for {name!r}: {'.'.join(key)!r} is not a member of set {domain!r}", line)

    def infer_domain(self, symbol: Any, dim: int) -> None:
        """A symbol declared without domain gets the dimension of its first use."""
        if not dim or symbol.domain:
            return
        if isinstance(symbol, ParamSymbol):
            if symbol.has_initial_data or symbol.always_scalar or symbol.values:
                return
            symbol.is_scalar = False
        elif symbol.elements if isinstance(symbol, SetSymbol) else symbol.always_scalar or any(symbol.fields()):
            return
        symbol.domain = ["*"] * dim
        symbol.domain_inferred = True
        self.epoch += 1

    def record_key(self, ref: ast.SymbolRef, symbol: Any, sc: Scope) -> Callable[[Frame], Key]:
        plan = self.key(ref.indices, sc)
        self.infer_domain(symbol, len(plan.parts))
        return self.check(ref.name, symbol.domain, plan, ref.line, not symbol.domain)

    def _set_key(self, ref: ast.SymbolRef, symbol: SetSymbol, plan: KeyPlan) -> Callable[[Frame], Key]:
        if len(plan.parts) > 1:
            self.infer_domain(symbol, len(plan.parts))
        if symbol.domain:
            return self.check(ref.name, [symbol.name] if symbol.self_domain else symbol.domain, plan, ref.line)
        expected = self._dim(symbol)
        if len(plan.parts) != expected:
            raise EvaluationError(
                f"Index arity mismatch for set {ref.name!r}: expected {expected}, got {len(plan.parts)}", ref.line)
        return self.getter(plan)

    # -- numbers --------------------------------------------------------

    def num(self, expr: ast.Expr, sc: Scope) -> Number:
        if isinstance(expr, ast.NumberLit):
            value = EPS if expr.is_eps else expr.value
            if value != value and not expr.converted and not self.rt.undf_allowed(value, expr.line):
                raise EvaluationError("UNDF needs $onUndf", expr.line)
            return lambda f: value
        if isinstance(expr, ast.SymbolRef):
            return self._symbol(expr, sc)
        if isinstance(expr, ast.BinaryOp):
            return self._binary(expr, sc)
        if isinstance(expr, ast.UnaryOp):
            if expr.op == "not":
                test = self.cond(expr, sc)
                return lambda f: 1.0 if test(f) else 0.0
            arg = self.num(expr.operand, sc)
            if expr.op == "+":
                return arg

            def negative(f: Frame) -> float:
                v = arg(f)
                return -v if v else v

            return negative
        if isinstance(expr, ast.DollarCond):
            test, value_of = self.cond(expr.cond, sc), self.num(expr.expr, sc)
            return lambda f: value_of(f) if test(f) else 0.0
        if isinstance(expr, ast.AggregateExpr):
            return self._aggregate(expr, sc)
        if isinstance(expr, ast.FuncCall):
            return self._call(expr, sc)
        if isinstance(expr, ast.StringLit):
            raise EvaluationError(f"Text {expr.value!r} cannot be used as a number", expr.line)
        raise EvaluationError(f"Cannot evaluate {type(expr).__name__} numerically", expr.line)

    def _binary(self, expr: ast.BinaryOp, sc: Scope) -> Number:
        if expr.op in LOGICAL_OPS or expr.op in COMPARISONS:
            test = self.cond(expr, sc)
            return lambda f: 1.0 if test(f) else 0.0
        first, spine = unwind_left(expr, VALUE_OPS)
        acc = self.num(first, sc)
        if len(spine) <= MAX_DIRECT_CHAIN:
            for node in spine:
                acc = self._operator(node, acc, self.num(node.right, sc))
            return acc
        steps = [(_operation(node.op, node.line), self.num(node.right, sc)) for node in spine]

        def chain(f: Frame) -> float:
            value = acc(f)
            for op, operand in steps:
                value = op(value, operand(f))
            return value

        return chain

    def _operator(self, node: ast.BinaryOp, left: Number, right: Number) -> Number:
        """The four hot operators inline their ordinary case; zero, infinite and NaN results take the exact path."""
        exact = _operation(node.op, node.line)
        if node.op == "+":
            def run(f: Frame) -> float:
                a, b = left(f), right(f)
                r = a + b
                return r if r and r - r == 0.0 else exact(a, b)
        elif node.op == "-":
            def run(f: Frame) -> float:
                a, b = left(f), right(f)
                r = a - b
                return r if r and r - r == 0.0 else exact(a, b)
        elif node.op == "*":
            def run(f: Frame) -> float:
                a, b = left(f), right(f)
                r = a * b
                return r if r and r - r == 0.0 else exact(a, b)
        elif node.op == "/":
            def run(f: Frame) -> float:
                a, b = left(f), right(f)
                r = a / b if b else 0.0
                return r if r and r - r == 0.0 else exact(a, b)
        else:
            def run(f: Frame) -> float:
                return exact(left(f), right(f))
        return run

    def _symbol(self, ref: ast.SymbolRef, sc: Scope) -> Number:
        name, attr, line, ctx = ref.name, ref.attr, ref.line, self.ctx
        if name in ctx.params and attr is None:
            symbol = ctx.params[name]
            build = self.record_key(ref, symbol, sc)
            get = symbol.values.get
            return lambda f: get(build(f), 0.0)
        root = ctx.resolve_set_name(name)
        if root in ctx.sets or root == "*":
            if attr is None:
                test = self._membership(ref, sc)
                return lambda f: 1.0 if test(f) else 0.0
            if attr in SET_ATTRS:
                return self._set_attribute(ref, sc)
            raise EvaluationError(f"Set {name!r} has no numeric attribute '.{attr}'", line)
        if name in ctx.vars or name in ctx.eqs:
            return self._field(ref, sc)
        if attr is not None and not ref.indices:
            if name in ctx.models:
                model = ctx.models[name]
                return lambda f: self.rt._get_model_attr(model, attr, line)
            if self.rt.put.is_file(name):
                return lambda f: self.rt.put.get_attr(name, attr)
        if name in ctx.models and attr is not None:
            raise EvaluationError(f"Model attribute {name}.{attr} cannot be indexed", line)
        if attr is None and not ref.indices:
            if name in ctx.acronyms:
                value = (ctx.acronyms.index(name) + 1) * ACRONYM
                return lambda f: value
            if name in ("execerror", "errorlevel"):
                return self._call(ast.FuncCall(line, name, []), sc)
        raise EvaluationError(f"Undeclared symbol {name!r}", line)

    def _field(self, ref: ast.SymbolRef, sc: Scope) -> Number:
        """x.l, x.lo, eq.m, ... of a variable or equation."""
        name, attr, line = ref.name, ref.attr, ref.line
        symbol: Any = self.ctx.vars.get(name)
        kind = "variable" if symbol is not None else "equation"
        if symbol is None:
            symbol = self.ctx.eqs[name]
        if attr is None and not sc.in_equation:
            if self.rt._mode("dotscale", line):
                attr = "scale"
            elif self.rt._mode("dotl", line):
                attr = "l"
        if attr is None:
            if sc.in_equation:
                raise EvaluationError(
                    f"Decision variable {name!r} cannot appear in an endogenous condition or unsupported function "
                    "inside an equation. To switch between two formulas, as with ifthen, use min, max or abs where possible", line)
            raise EvaluationError(
                f"{kind.capitalize()} {name!r} cannot be referenced in a numeric expression without an attribute "
                f"suffix (use {name}.l, {name}.m, {name}.lo, or {name}.up)", line)
        attr = symbol.attribute(attr, line)
        if attr not in FIELD_NAMES and attr not in DERIVED_ATTRS:
            raise EvaluationError(f"Unknown attribute '.{attr}' on {kind} {name!r}", line)
        build = self.record_key(ref, symbol, sc)
        if attr in DERIVED_ATTRS:
            return lambda f: symbol.derived(attr, key) if None not in (key := build(f)) else 0.0
        if attr in ("lo", "up") and kind == "variable":
            which = attr == "up"
            return lambda f: symbol.effective_bounds(key)[which] if None not in (key := build(f)) else 0.0
        values: Field = getattr(symbol, FIELD_NAMES[attr])
        if attr == "scale":
            return lambda f: values[build(f)]

        def level(f: Frame) -> float:
            key = build(f)
            return values[key] if None not in key else 0.0

        return level

    def _set_attribute(self, ref: ast.SymbolRef, sc: Scope) -> Number:
        name, attr, line = ref.name, ref.attr, ref.line
        if ref.indices:
            symbol = self.find_set(name)
            assert symbol is not None
            build = self._set_key(ref, symbol, self.key(ref.indices, sc))
        else:
            bind = self.lookup(name, sc)
            if bind is None:
                raise EvaluationError(f"{name}.{attr}: index {name!r} is not currently controlled", line)
            slots = bind.slots
            build = lambda f: tuple([f[s] for s in slots])  # noqa: E731
            symbol = bind.set
            assert symbol is not None
        if attr == "ord" and symbol.unordered and self._dim(symbol) == 1 and self.rt.needs_order(line):
            raise EvaluationError(f"{name}.ord: set {symbol.name!r} {UNORDERED}, or take .pos", line)

        def value(f: Frame) -> float:
            key = build(f)
            if None in key:
                return 0.0
            if len(key) != 1:
                raise EvaluationError(f"{name}.{attr} requires a 1-dimensional set index", line)
            if attr == "val":
                return _label_value(key[0], name, line)
            if attr == "len":
                return float(len(key[0]))
            if attr == "uel":
                return self.rt.rank(key)[0] + 1.0
            place = symbol.positions().get(key)
            if place is None:
                return 0.0
            if attr in ("pos", "ord"):
                return place + 1.0
            if attr == "off":
                return float(place)
            last = len(symbol.elements) - 1
            return float(last - place if attr == "rev" else place == (0 if attr == "first" else last))

        return value

    def _membership(self, ref: ast.SymbolRef, sc: Scope) -> Test:
        symbol = self.find_set(ref.name)
        assert symbol is not None
        build, members = self._set_key(ref, symbol, self.key(ref.indices, sc)), symbol.element_set
        return lambda f: build(f) in members

    # -- functions ------------------------------------------------------

    def _call(self, expr: ast.FuncCall, sc: Scope) -> Number:
        fn, args, line = expr.name, expr.args, expr.line
        if fn in ("ord", "card"):
            return self._ord_card(expr, sc)
        if fn in ("sameas", "diag"):
            if len(args) != 2:
                raise EvaluationError(f"{fn}() expects 2 arguments", line)
            one, two = (self._label(a, sc) for a in args)
            return lambda f: 1.0 if one(f) == two(f) else 0.0
        if fn == "ifthen":
            test, yes, no = self._three(expr, sc)
            return lambda f: yes(f) if test(f) else no(f)
        if fn.startswith("rel_") or fn.startswith("bool_"):
            test = self.cond(expr, sc)
            return lambda f: 1.0 if test(f) else 0.0
        if fn == "mapval":
            if len(args) != 1:
                raise EvaluationError("mapval() expects 1 argument(s)", line)
            arg = self.num(args[0], sc)
            return lambda f: mapval(arg(f))
        if fn == "readycollect":
            return self._ready_collect(expr, sc)
        numbers = [self.num(a, sc) for a in args]
        if fn in FUNCTIONS:
            func = function(fn, len(numbers), line)
        else:
            system = self.rt.system.function(fn) or self.rt.grid.function(fn)
            if system is None:
                raise EvaluationError(f"Unknown built-in function {fn!r}", line)
            func, count = system
            if len(numbers) != count:
                raise EvaluationError(f"{fn}() expects {count} argument(s), got {len(numbers)}", line)
            if sc.in_equation and count:
                raise EvaluationError(f"{fn}() cannot be used in an equation", line)
        if len(numbers) == 1:
            only = numbers[0]
            return lambda f: func(only(f))
        return lambda f: func(*[number(f) for number in numbers])

    def _ready_collect(self, expr: ast.FuncCall, sc: Scope) -> Number:
        """readyCollect(h) or readyCollect(m.handle), perhaps with the seconds to wait."""
        ref = expr.args[0] if 1 <= len(expr.args) <= 2 else None
        if not isinstance(ref, ast.SymbolRef) or ref.indices or not (
            ref.name in self.ctx.params and ref.attr is None or ref.name in self.ctx.models and ref.attr == "handle"
        ):
            raise EvaluationError("readyCollect(handles, maxWait) needs a parameter without indices or model.handle", expr.line)
        if sc.in_equation:
            raise EvaluationError("readyCollect() cannot be used in an equation", expr.line)
        limit = self.num(expr.args[1], sc) if len(expr.args) == 2 else lambda f: math.inf
        if ref.attr is None:
            values = self.ctx.params[ref.name].values
            return lambda f: self.rt.grid.ready(list(values.values()), limit(f))
        handle = self.num(ref, sc)
        return lambda f: self.rt.grid.ready([handle(f)] if handle(f) else [], limit(f))

    def _three(self, expr: ast.FuncCall, sc: Scope) -> tuple[Test, Number, Number]:
        if len(expr.args) != 3:
            raise EvaluationError("ifthen(cond, a, b) expects 3 arguments", expr.line)
        return self.cond(expr.args[0], sc), self.num(expr.args[1], sc), self.num(expr.args[2], sc)

    def _ord_card(self, expr: ast.FuncCall, sc: Scope) -> Number:
        fn, args, line, ctx = expr.name, expr.args, expr.line, self.ctx
        if args and self.is_text(args[0]):
            text = self.text(args[0], sc)
            if fn == "card":
                return lambda f: float(len(text(f)))
            place = self.num(args[1], sc) if len(args) == 2 else lambda f: 1.0

            def code(f: Frame) -> float:
                at, chars = int(place(f)), text(f)
                return float(ord(chars[at - 1])) if 1 <= at <= len(chars) else 0.0

            return code
        ref = args[0] if len(args) == 1 else None
        if not isinstance(ref, ast.SymbolRef) or ref.indices or ref.attr:
            what = "a single set index identifier" if fn == "ord" else "a single set or parameter name"
            raise EvaluationError(f"{fn}() expects {what}", line)
        name = ref.name
        if fn == "ord":
            bind = self.lookup(name, sc)
            if bind is None:
                raise EvaluationError(f"ord({name}): index is not currently controlled", line)
            if len(bind.slots) != 1:
                raise EvaluationError(f"ord({name}): only 1-dimensional sets are supported", line)
            symbol, slot = bind.set, bind.slots[0]
            assert symbol is not None
            if symbol.unordered and self.rt.needs_order(line):
                raise EvaluationError(f"ord({name}): set {symbol.name!r} {UNORDERED}", line)
            return lambda f: symbol.positions().get((f[slot],), -1) + 1.0
        if name in ctx.params:
            values = ctx.params[name].values
            return lambda f: float(len(values))
        found = self.find_set(name)
        if found is not None:
            elements = found.elements
            return lambda f: float(len(elements))
        if name in ctx.vars or name in ctx.eqs:
            symbol = ctx.vars.get(name) or ctx.eqs[name]
            fields = symbol.fields()

            def count(f: Frame) -> float:
                symbol.expand(ctx.members)
                return float(len({key for values in fields for key in values}))

            return count
        raise EvaluationError(f"card(): unknown set {name!r}", line)

    def _label(self, arg: ast.Expr, sc: Scope) -> Callable[[Frame], Any]:
        """The lower-case label meant by an argument of sameas and diag."""
        if isinstance(arg, ast.SymbolRef) and arg.attr is None and not arg.indices:
            bind = self.lookup(arg.name, sc)
            if bind is None:
                raise EvaluationError(
                    f"Uncontrolled set/index {arg.name!r} (quote literal labels like '{arg.name}')", arg.line)
            if len(bind.slots) == 1:
                return itemgetter(bind.slots[0])
            slots = bind.slots
            return lambda f: ".".join([str(f[s]) for s in slots])
        if self.is_text(arg):
            text = self.text(arg, sc)
            return lambda f: fold_label(text(f))
        number = self.num(arg, sc)
        return lambda f: str(number(f))

    # -- text -----------------------------------------------------------

    def is_text(self, expr: ast.Expr) -> bool:
        return isinstance(expr, ast.StringLit) or (
            isinstance(expr, ast.SymbolRef) and (expr.attr in TEXT_ATTRS or expr.name == "system" and bool(expr.attr)))

    def text(self, expr: ast.Expr, sc: Scope) -> Callable[[Frame], str]:
        """i.tl, i.te, s.te(i), x.ts, system.date and quoted strings."""
        if isinstance(expr, ast.StringLit):
            value = expr.value
            return lambda f: value
        assert isinstance(expr, ast.SymbolRef)
        name, attr, line = expr.name, expr.attr or "", expr.line
        if name == "system":
            fixed = self.rt.system_text(attr, line)
            return lambda f: fixed
        if attr == "ts":
            described = self.rt.symbol_text(name)
            if described is None:
                raise EvaluationError(f"Undeclared symbol {name!r}", line)
            return lambda f: described
        symbol = self.find_set(name)
        if symbol is None:
            raise EvaluationError(f"{name}.{attr}: {name!r} is not a set", line)
        if expr.indices:
            build = self.getter(self.key(expr.indices, sc))
        else:
            bind = self.lookup(name, sc)
            if bind is None:
                raise EvaluationError(f"{name}.{attr}: index {name!r} is not currently controlled", line)
            slots = bind.slots
            build = lambda f: tuple([f[s] for s in slots])  # noqa: E731

        def label(f: Frame) -> str:
            key = build(f)
            if None in key:
                return ""
            if attr == "te":
                return symbol.element_descs.get(key, "")
            return ".".join(self.rt.ctx.spell(key))

        return label

    # -- conditions -----------------------------------------------------

    def cond(self, expr: ast.Expr, sc: Scope) -> Test:
        """Truth of a condition: any stored value counts, EPS included."""
        if isinstance(expr, ast.SymbolRef) and expr.attr is None:
            if expr.name in self.ctx.params:
                symbol = self.ctx.params[expr.name]
                build = self.record_key(expr, symbol, sc)
                values = symbol.values
                return lambda f: build(f) in values
            if self.find_set(expr.name) is not None:
                return self._membership(expr, sc)
        if isinstance(expr, ast.UnaryOp) and expr.op == "not":
            test = self.cond(expr.operand, sc)
            return lambda f: not test(f)
        if isinstance(expr, ast.BinaryOp):
            if expr.op in LOGICAL_OPS:
                return self._logical(expr, sc)
            if expr.op in COMPARISONS:
                return self._comparison(expr.op, expr.left, expr.right, expr.line, sc)
        if isinstance(expr, ast.DollarCond):
            guard, value = self.cond(expr.cond, sc), self.cond(expr.expr, sc)
            return lambda f: guard(f) and value(f)
        if isinstance(expr, ast.FuncCall):
            if expr.name == "sameas" and len(expr.args) == 2:
                one, two = (self._label(a, sc) for a in expr.args)
                return lambda f: one(f) == two(f)
            kind, _, name = expr.name.partition("_")
            if kind == "rel" and len(expr.args) == 2:
                return self._comparison(RELATIONS[name], expr.args[0], expr.args[1], expr.line, sc)
            if kind == "bool" and len(expr.args) == (1 if name == "not" else 2):
                if name == "not":
                    return self.cond(ast.UnaryOp(expr.line, "not", expr.args[0]), sc)
                return self._logical(ast.BinaryOp(expr.line, name, expr.args[0], expr.args[1]), sc)
            if name and kind in ("rel", "bool"):
                raise EvaluationError(f"{expr.name}() has the wrong number of arguments", expr.line)
        number = self.num(expr, sc)

        def stored(f: Frame) -> bool:
            v = number(f)
            return True if v else is_eps(v)

        return stored

    def settled(self, expr: ast.Expr) -> Optional[bool]:
        """Truth of a condition that is the same whatever symbols and indices hold; None if they matter."""
        if isinstance(expr, ast.BinaryOp) and expr.op in LOGICAL_OPS:
            first, spine = unwind_left(expr, LOGICAL_OPS)
            acc = self.settled(first)
            for node in spine:
                b = self.settled(node.right)
                if node.op == "and" and False in (acc, b):
                    acc = False
                elif node.op == "or" and True in (acc, b) or node.op == "imp" and (acc is False or b is True):
                    acc = True
                elif acc is None or b is None:
                    acc = None
                else:
                    acc = {"and": True, "or": False, "imp": False, "xor": acc != b, "eqv": acc == b}[node.op]
            return acc
        if isinstance(expr, ast.UnaryOp) and expr.op == "not":
            value = self.settled(expr.operand)
            return None if value is None else not value
        if isinstance(expr, ast.DollarCond):
            return self.settled(ast.BinaryOp(expr.line, "and", expr.cond, expr.expr))
        for node in ast.walk(expr):
            if isinstance(node, (ast.SymbolRef, ast.AggregateExpr)) or isinstance(node, ast.FuncCall) and not (
                node.name in FUNCTIONS or node.name in ("sameas", "diag", "ifthen", "mapval")
                or node.name.startswith(("rel_", "bool_"))
            ):
                return None
        try:
            return self.condition(expr, {})
        except EvaluationError:  # an undefined operation, which the solve reports
            return None

    def _logical(self, expr: ast.BinaryOp, sc: Scope) -> Test:
        """Both sides are evaluated, as in GAMS, unless the right one cannot fail."""
        first, spine = unwind_left(expr, LOGICAL_OPS)
        start = self.cond(first, sc)
        steps = [(node.op, self.cond(node.right, sc)) for node in spine]
        params: list[Records] = []
        if len(steps) == 1 and self.is_safe_condition(spine[0].right, params):
            op, right = steps[0]
            if op == "and":
                return lambda f: start(f) & right(f) if special(params) else start(f) and right(f)
            if op == "or":
                return lambda f: start(f) | right(f) if special(params) else start(f) or right(f)

        def run(f: Frame) -> bool:
            acc = start(f)
            for op, test in steps:
                b = test(f)
                if op == "and":
                    acc = acc and b
                elif op == "or":
                    acc = acc or b
                elif op == "xor":
                    acc = acc != b
                elif op == "imp":
                    acc = not acc or b
                else:
                    acc = acc == b
            return acc

        return run

    def _comparison(self, op: str, left: ast.Expr, right: ast.Expr, line: int, sc: Scope) -> Test:
        a_of, b_of = self.num(left, sc), self.num(right, sc)
        exact = _located(COMPARISONS[op], line)
        if op == "<":
            return lambda f: a < b if (a := a_of(f)) == a and (b := b_of(f)) == b else exact(a, b_of(f))
        if op == ">":
            return lambda f: a > b if (a := a_of(f)) == a and (b := b_of(f)) == b else exact(a, b_of(f))
        return lambda f: exact(a_of(f), b_of(f))

    # -- sparse domains -------------------------------------------------

    def is_safe(self, expr: ast.Expr, params: list[Records]) -> bool:
        """Whether evaluating ``expr`` cannot fail or give a special value, so that a term with a
        zero factor may be skipped. ``params`` collects what must stay free of special values.

        shortcut: a product of finite factors that overflows to infinity counts as finite; check the
        result of ``mul`` if a program ever gets there.
        """
        if isinstance(expr, ast.NumberLit):
            return math.isfinite(expr.value)
        if isinstance(expr, ast.UnaryOp):
            return self.is_safe(expr.operand, params)
        if isinstance(expr, ast.DollarCond):
            return self.is_safe(expr.expr, params) and self.is_safe(expr.cond, params)
        if isinstance(expr, ast.BinaryOp):
            first, spine = unwind_left(expr, VALUE_OPS | LOGICAL_OPS)
            return self.is_safe(first, params) and all(
                self.is_safe(node.right, params) and node.op != "**" and (
                    node.op != "/" or abs(_constant(node.right) or 0.0) > 1e-300)
                for node in spine
            )
        if isinstance(expr, ast.AggregateExpr):
            return expr.func == "sum" and self.is_safe(expr.body, params) and all(
                self.is_safe(c, params) for c in conjuncts(expr.domain.cond))
        if isinstance(expr, ast.FuncCall):
            if expr.name in ("ord", "card"):  # of a symbol, whose values do not matter; not of a text
                return len(expr.args) == 1 and self.is_safe(expr.args[0], [])
            return expr.name in ("abs", "sqr", "sameas", "diag") and all(
                expr.name in ("sameas", "diag") and isinstance(a, ast.StringLit) or self.is_safe(a, params)
                for a in expr.args)
        if isinstance(expr, ast.SymbolRef):
            if not self._has_safe_lags(expr, params):
                return False
            if expr.name in self.ctx.params and expr.attr is None:
                params.append(self.ctx.params[expr.name])
                return True
            if self.find_set(expr.name) is not None:
                return expr.attr != "val"
            if expr.name in self.ctx.vars and expr.attr in (None, "l", "m"):  # bounds are often infinite
                params.append(getattr(self.ctx.vars[expr.name], FIELD_NAMES[expr.attr or "l"]))
                return True
        return False

    def is_safe_condition(self, cond: ast.Expr, params: list[Records]) -> bool:
        """The same for a condition: whether a record exists can be told whatever its value is."""
        if isinstance(cond, ast.SymbolRef):
            return cond.attr != "val" and self._has_safe_lags(cond, params)
        return self.is_safe(cond, params)

    def _has_safe_lags(self, ref: ast.SymbolRef, params: list[Records]) -> bool:
        """Whether all lags are integers known in advance; ``params`` then collects the sets, which must be ordered."""
        for arg in ref.indices:
            if arg.lag_expr is not None or arg.lag:
                lag = _constant(arg.lag_expr) if arg.lag_expr is not None else arg.lag
                symbol = self.find_set(arg.expr.name) if isinstance(arg.expr, ast.SymbolRef) else None
                if lag is None or symbol is None or not float(lag).is_integer():
                    return False
                params.append(symbol)
        return True

    def _atom(self, ref: Optional[ast.Expr], sc: Scope) -> Optional[Atom]:
        """``ref`` as an atom of the join, if it is a plain reference to a set or parameter."""
        if isinstance(ref, ast.FuncCall) and ref.name == "sameas" and all(
            isinstance(a, ast.StringLit) or isinstance(a, ast.SymbolRef) and not a.indices and a.attr is None
            and (bind := self.lookup(a.name, sc)) is not None and len(bind.slots) == 1 for a in ref.args
        ):  # a set of pairs, so that one index follows from the other
            ref = ast.SymbolRef(ref.line, "sameas", [
                ast.IndexArg(a.line, a, is_literal=isinstance(a, ast.StringLit)) for a in ref.args])
        if not isinstance(ref, ast.SymbolRef) or ref.attr is not None or not ref.indices:
            return None
        symbol = self.ctx.params.get(ref.name) or self.find_set(ref.name)
        if symbol is None or any(
            not isinstance(arg.expr, ast.StringLit)
            and (arg.lag or arg.lag_expr is not None or not isinstance(arg.expr, ast.SymbolRef) or arg.expr.indices)
            for arg in ref.indices
        ):
            return None
        plan = self.key(ref.indices, sc)
        if isinstance(symbol, SetSymbol) and symbol.self_domain:
            self._set_key(ref, symbol, plan)
        elif symbol.domain:
            self.check(ref.name, symbol.domain, plan, ref.line)
        return Atom(symbol, plan.parts)

    def _control(self, items: Sequence[ast.IndexArg], sc: Scope, line: int, strict: bool = True,
                 ) -> tuple[list[tuple[str, Bind]], list[ast.SymbolRef]]:
        """Put the free indices of a domain under control; returns them and the set filters."""
        free: list[tuple[str, Bind]] = []
        filters: list[ast.SymbolRef] = []

        def visit(args: Sequence[ast.IndexArg], top: bool) -> None:
            for arg in args:
                expr = arg.expr
                if arg.is_literal or not isinstance(expr, ast.SymbolRef):
                    continue
                if expr.indices:
                    if self.find_set(expr.name) is None:
                        raise EvaluationError(f"Unknown relation set {expr.name!r}", arg.line or line)
                    visit(expr.indices, False)
                    filters.append(expr)
                    continue
                name = expr.name
                known = any(name == other for other, _ in free)
                # On the left of an assignment, ts stands for the element that the loop over ts(t) is at
                controlled = sc.controls(name) or not strict and name in sc.env
                if controlled and (known or not arg.local):  # not: a singleton used without control
                    if top and strict:
                        raise EvaluationError(
                            f"Duplicate controlling index {name!r}"
                            + ("" if known else " (already controlled in outer scope)"), arg.line or line)
                    continue
                symbol = self.find_set(name)
                if symbol is None:
                    what = "Unknown set" if strict else "Uncontrolled or undeclared set/index"
                    raise EvaluationError(f"{what} {name!r}" + (
                        " in domain" if strict else f" (quote literal labels like '{name}')"), arg.line or line)
                bind = Bind(symbol, tuple(sc.unit.slot() for _ in range(self._dim(symbol))))
                sc.names[name] = bind
                free.append((name, bind))

        visit(items, True)
        return free, filters

    def domain(self, items: Sequence[ast.IndexArg], conds: Sequence[ast.Expr], sc: Scope, line: int,
               strict: bool = True) -> Domain:
        """Bind the indices of ``items`` in ``sc``; ``strict`` rejects indices that are already controlled."""
        free, filters = self._control(items, sc, line, strict)
        atoms: list[Atom] = []
        implied: dict[str, Bind] = {}
        for ref in filters:
            symbol, plan = self.find_set(ref.name), self.key(ref.indices, sc, filters=True)
            assert symbol is not None
            self._set_key(ref, symbol, plan)  # validates it
            if plan.lags:
                raise EvaluationError(f"Lag/lead is not supported inside the set filter {ref.name}(...)", ref.line)
            atoms.append(Atom(symbol, plan.parts))
            if not sc.controls(ref.name):
                sc.implied[ref.name] = implied[ref.name] = Bind(symbol, plan.slots)
        out = Domain(free, atoms, self.rt.rank, implied)
        filters_only, safe = len(atoms), True
        params: list[Records] = []
        for cond in conds:
            test, atom = self.cond(cond, sc), self._atom(cond, sc)
            exact = atom is not None  # the atom says all that the condition says
            atom = atom or self._atom(_implied(cond), sc)
            if atom is not None and safe:
                if params:
                    out.later.append(atom)
                    out.finite = list(params)
                else:
                    atoms.append(atom)
            if not (exact and safe):
                out.rest.append(test)
            if not (exact and safe and not params):
                out.tests.append(test)
            safe = safe and self.is_safe_condition(cond, params)
        out.filters = atoms[:filters_only]
        return out

    def _factors(self, body: ast.Expr, conds: Sequence[ast.Expr] = ()) -> tuple[list[ast.Expr], list[Records]]:
        """Factors of a product that may be used as drivers, and what must hold no special value.

        ``conds`` are its conditions, which a zero factor would leave unevaluated as well.
        """
        first, spine = unwind_left(body, frozenset({"*", "/"}))
        params: list[Records] = []
        if not self.is_safe(body, params) or not all([self.is_safe_condition(c, params) for c in conds]):
            return [], []
        factors: list[ast.Expr] = []
        for node in (first, *(n.right for n in spine if n.op == "*")):
            while isinstance(node, ast.DollarCond):
                factors += conjuncts(node.cond)
                node = node.expr
            if isinstance(node, ast.BinaryOp) and node.op in ("*", "/"):
                factors += self._factors(node)[0]
            else:
                factors.append(node)
        return factors, params

    def terms(self, expr: ast.AggregateExpr, sc: Scope, ordered: bool) -> tuple[Step, Scope, ast.Expr]:
        """Domain iterator, inner scope and body of an indexed operation.

        With ``ordered``, the last digits of a sum do not depend on the plan chosen for it.
        """
        inner, body, conds = sc.inner(), expr.body, conjuncts(expr.domain.cond)
        drivers: list[ast.Expr] = []
        params: list[Records] = []
        if expr.func == "sum":
            while isinstance(body, ast.DollarCond):  # the outermost condition comes first
                conds += conjuncts(body.cond)
                body = body.expr
            drivers, params = self._factors(body, conds)
        domain = self.domain(expr.domain.items, conds, inner, expr.line)
        atoms = [atom for ref in drivers if (atom := self._atom(ref, inner)) is not None]
        return domain.walk(atoms, params, ordered), inner, body

    def _aggregate(self, expr: ast.AggregateExpr, sc: Scope) -> Number:
        walk, inner, body_expr = self.terms(expr, sc, ordered=expr.func in ("sum", "prod"))
        body = self.num(body_expr, inner)
        if expr.func == "sum":
            plus = _located(add, expr.line)

            def total(f: Frame) -> float:
                acc = 0.0
                for _ in walk(f):
                    v = body(f)
                    if v:
                        acc += v
                    elif not acc and is_eps(v):
                        acc = EPS
                if acc - acc == 0.0:
                    return acc
                acc = 0.0  # INF, NA, UNDF, INF - INF or an overflow: follow the tables term by term
                for _ in walk(f):
                    acc = plus(acc, body(f))
                return acc

            return total
        if expr.func == "prod":
            times = _located(mul, expr.line)

            def product(f: Frame) -> float:
                acc = 1.0
                for _ in walk(f):
                    acc = times(acc, body(f))
                return acc

            return product
        if expr.func not in ("smin", "smax"):
            raise EvaluationError(f"Unknown aggregate {expr.func!r}", expr.line)
        choose, empty = function(expr.func[1:], 1, expr.line), INF if expr.func == "smin" else -INF

        def extreme(f: Frame) -> float:
            values = [body(f) for _ in walk(f)]
            return choose(*values) if values else empty

        return extreme

    # -- assignments ----------------------------------------------------

    def assignment(self, stmt: ast.AssignStmt, sc: Scope) -> Callable[[Frame], None]:
        """Compile x(i,j)$cond = expr. All values are computed before the first is stored, as in GAMS."""
        ref, line, ctx = stmt.target, stmt.line, self.ctx
        name, attr = ref.name, ref.attr
        root = ctx.resolve_set_name(name)
        symbol: Any = ctx.params.get(name) or ctx.sets.get(root) or ctx.vars.get(name) or ctx.eqs.get(name)
        if symbol is None:
            raise EvaluationError(f"Cannot assign to undeclared symbol {name!r}", line)
        plain = isinstance(symbol, (ParamSymbol, SetSymbol))
        if plain and attr is not None:
            kind = "Parameter" if isinstance(symbol, ParamSymbol) else "Set"
            raise EvaluationError(f"{kind} {name!r} does not support attribute '.{attr}'", line)
        if not plain and attr is None:
            if self.rt._mode("dotscale", line):
                attr = "scale"
            elif self.rt._mode("dotl", line):
                attr = "l"
            else:
                raise EvaluationError(
                    f"Cannot assign directly to variable {name!r}; use {name}.l, .lo, .up, .fx, or .m", line)
        written_as = attr
        if not plain:
            attr = symbol.attribute(attr, line)
        if not plain and attr not in FIELD_NAMES and (attr != "fx" or not isinstance(symbol, VarSymbol)):
            kind = "variable" if isinstance(symbol, VarSymbol) else "equation"
            raise EvaluationError(f"Unknown {kind} attribute '.{attr}' on {name!r}", line)

        conds = conjuncts(stmt.cond)
        domain = self.domain(ref.indices, conds, sc, line, strict=False)
        plan = self.key(ref.indices, sc, filters=True)
        if isinstance(symbol, SetSymbol):
            build = self._set_key(ref, symbol, plan)
        else:
            self.infer_domain(symbol, len(plan.parts))
            build = self.check(name, symbol.domain, plan, line, not symbol.domain)
            if not plain and not symbol.domain:  # also when the value is the default, which leaves no record
                symbol.always_scalar = True
        existing = [Atom(symbol, plan.parts)] if plain and plan.parts and not plan.lags else []
        constant = _constant(stmt.expr)
        erase = bool(existing) and constant == 0.0 and not is_eps(constant)
        factors: list[Atom] = []
        finite: list[Records] = []
        if existing and not erase and isinstance(symbol, ParamSymbol):
            refs, finite = self._factors(stmt.expr, conds)
            factors = [atom for factor in refs if (atom := self._atom(factor, sc)) is not None]
        if erase and not getattr(symbol, "singleton", False) and all(
                [self.is_safe_condition(c, finite) for c in conds]):
            walk = domain.walk(existing, finite)  # only records that exist can be erased
        else:
            walk = domain.walk(factors, finite, ordered=isinstance(symbol, SetSymbol))
        value = self.num(stmt.expr, sc)
        lagged = bool(plan.lags)

        def staged(f: Frame) -> list[tuple[Key, float]]:
            if lagged:
                return [(key, value(f)) for _ in walk(f) if None not in (key := build(f))]
            return [(build(f), value(f)) for _ in walk(f)]

        if isinstance(symbol, SetSymbol):
            return lambda f: self.rt.assign_set(symbol, [(k, is_true(v)) for k, v in staged(f)], line)
        if isinstance(symbol, ParamSymbol):
            if not factors:
                return lambda f: symbol.update(staged(f))
            old = domain.walk(existing)

            def update(f: Frame) -> None:
                """Only tuples for which all factors have records were visited: the others become zero."""
                records = dict(staged(f))
                gone = [key for _ in old(f) if (key := build(f)) not in records]
                symbol.update([(key, 0.0) for key in gone])
                symbol.update(records.items())

            return update
        # .scale must neither relax a discrete variable nor take its relaxation back
        guarded = written_as == "scale" and isinstance(symbol, VarSymbol) and symbol.discrete
        blanket = None if guarded else self._blanket(stmt.expr, symbol, conds, domain, plan)
        targets = [symbol.lower, symbol.upper, symbol.level] if attr == "fx" else [
            getattr(symbol, FIELD_NAMES[attr or ""])]
        written = symbol.written.get(attr) if isinstance(symbol, EqSymbol) else None

        def store(f: Frame) -> None:
            if blanket is not None:
                keys = blanket[1]()
                for values in targets:
                    values.cover(blanket[0], keys)
                if written is not None:
                    written.cover(1, keys)
                return
            records = staged(f)
            if guarded:
                symbol.check_scale(records, line)
            if attr != "fx" and written is None:
                values = targets[0]
                default = values.default
                # Finite, non-default records need neither deletion nor special-value tracking.
                for _, v in records:
                    if v == default or not math.isfinite(v):
                        break
                else:
                    values.update(records)
                    return
            for _, v in records:
                if v != v:
                    raise EvaluationError(f"NaN is not allowed for {name}.{attr}", line)
                if attr == "fx" and v - v != 0.0:
                    raise EvaluationError(f"Variable bound {name}.fx must be finite, got {v}", line)
            if written is not None:
                written.update((key, 1) for key, _ in records)
            for values in targets:
                default = values.default
                for key, v in records:
                    if v == default and is_eps(v) == is_eps(default):
                        values.pop(key, None)
                    else:
                        values[key] = v

        return store

    def _blanket(self, expr: ast.Expr, symbol: Any, conds: list[ast.Expr], domain: Domain, plan: KeyPlan,
                 ) -> Optional[tuple[float, Callable[[], list[Key]]]]:
        """Recognise x.a(i,j) = number and x.a(i,j)$(not p(i,j)) = number over a whole large domain.

        Returns the number and the keys that keep their values, so that nothing is stored per tuple.
        """
        value, names = _constant(expr), [part.index for part in plan.parts]
        sets = [self.find_set(d) for d in symbol.domain]
        if (
            value is None or not math.isfinite(value) or plan.lags or plan.filters or len(conds) > 1
            or sorted(names) != sorted({name for name, _ in domain.free})
            or any(part.set is not found for part, found in zip(plan.parts, sets))
            or math.prod(len(found.elements) for found in sets if found is not None) < BLANKET_SIZE
        ):
            return None
        if not conds:
            return value, list
        cond = conds[0]
        inner = cond.operand if isinstance(cond, ast.UnaryOp) and cond.op == "not" else None
        if not isinstance(inner, ast.SymbolRef) or sorted(
            a.expr.name if isinstance(a.expr, ast.SymbolRef) and not a.expr.indices and a.lag_expr is None else ""
            for a in inner.indices
        ) != sorted(names):
            return None
        source: Any = self.ctx.params.get(inner.name) or self.find_set(inner.name)
        if source is None or inner.attr is not None:
            return None
        order = [a.expr.name for a in inner.indices]  # type: ignore[attr-defined]
        reorder = subkey(tuple([order.index(name) for name in names]))
        records = source.values if isinstance(source, ParamSymbol) else source.element_set
        members = [found.element_set for found in sets if found is not None]

        def exceptions() -> list[Key]:
            keys = map(reorder, records)
            return [key for key in keys if all([(label,) in allowed for label, allowed in zip(key, members)])]

        return value, exceptions

    # -- equations ------------------------------------------------------

    def has_variable(self, expr: ast.Expr) -> bool:
        """Whether a decision variable appears as such, without attribute, outside conditions."""
        if isinstance(expr, ast.SymbolRef):
            return expr.attr is None and expr.name in self.ctx.vars
        if isinstance(expr, ast.BinaryOp):
            first, spine = unwind_left(expr, VALUE_OPS | LOGICAL_OPS)
            return self.has_variable(first) or any(self.has_variable(node.right) for node in spine)
        if isinstance(expr, ast.UnaryOp):
            return self.has_variable(expr.operand)
        if isinstance(expr, ast.DollarCond):
            return self.has_variable(expr.expr)
        if isinstance(expr, ast.AggregateExpr):
            return self.has_variable(expr.body)
        if isinstance(expr, ast.FuncCall):
            return any(self.has_variable(a) for a in expr.args)
        return False

    @contextmanager
    def unfolded(self, variable: Callable[[VarSymbol, Key], NLNode]) -> Iterator[None]:
        """Let ``sym`` compile equations to graphs of all operations as written, without folding any constants."""
        self._unfolded = variable
        try:
            yield
        finally:
            self._unfolded = None

    def _unfolded_constant(self, expr: ast.Expr, sc: Scope, value: Number) -> Callable[[Frame], SymExpr]:
        expr = _operator(expr)
        if isinstance(expr, ast.SymbolRef) and expr.attr == "range":
            return self.sym(ast.BinaryOp(expr.line, "-", replace(expr, attr="up"), replace(expr, attr="lo")), sc)
        if isinstance(expr, ast.BinaryOp) and (expr.op in COMPARISONS or expr.op in LOGICAL_OPS) or (
            isinstance(expr, ast.UnaryOp) and expr.op == "not"
        ):
            truth = self._truth(expr, sc)
            return lambda f: UNDECIDED if (found := truth(f)) is None else NLConst(1.0 if found else 0.0)
        if isinstance(expr, ast.FuncCall) and expr.name in FUNCTIONS and not (
            expr.name in SYMBOLIC_ARGS or expr.name in REWRITTEN
        ):
            name, args = expr.name, [self.sym(arg, sc) for arg in expr.args]
            return lambda f: NLFunction(name, tuple(_to_nl(arg(f)) for arg in args), value(f))
        if not (
            isinstance(expr, ast.BinaryOp) and (expr.op in ADDITIVE_OPS or expr.op in FOLD or expr.op == "**")
            or isinstance(expr, ast.UnaryOp) and expr.op in ADDITIVE_OPS
            or isinstance(expr, ast.AggregateExpr) and expr.func in ("sum", "prod", "smin", "smax")
            or isinstance(expr, ast.FuncCall) and (expr.name in SYMBOLIC_ARGS or expr.name in REWRITTEN)
            or isinstance(expr, ast.DollarCond)
        ):
            return lambda f: _constant_node(value(f))
        parts = self._sym_parts(expr, sc)

        def constant(f: Frame) -> SymExpr:
            try:
                return parts(f)
            except EvaluationError:  # such as smin over nothing, which is infinite and may be part of something finite
                return _constant_node(v) if math.isinf(v := value(f)) else UNDECIDED

        return constant

    def is_doubtful(self, indices: Sequence[ast.IndexArg], condition: ast.Expr, line: int) -> bool:
        """Whether a condition on the rows of an equation cancels so that floats, which chose the rows, do not settle it."""
        parts = conjuncts(condition)
        computed = [cond for cond in parts if _computes(cond)]
        if not computed:
            return False
        scope = Scope(Unit(), {}, {}, in_equation=True)
        with self.unfolded(lambda symbol, key: NLConst(symbol.effective_bounds(key)[0])):  # not used: no condition has variables
            walk = self.domain(indices, [cond for cond in parts if not _computes(cond)], scope, line, strict=False).walk()
            truths = [self._truth(cond, scope) for cond in computed]
        frame = scope.unit.start({})
        for _ in walk(frame):
            found: list[Optional[bool]] = []
            for truth in truths:
                try:
                    found.append(truth(frame))
                except EvaluationError:  # which a condition before this one prevents
                    break
                if found[-1] is False:
                    break
            if None in found and False not in found:
                return True
        return False

    def _truth(self, cond: ast.Expr, sc: Scope) -> Callable[[Frame], Optional[bool]]:
        """A condition inside an equation as written; None if floats, which built the model, do not settle it."""
        test = self.cond(cond, sc)
        if self._unfolded is None:
            return test
        cond = _operator(cond)
        if isinstance(cond, ast.UnaryOp) and cond.op == "not":
            inner = self._truth(cond.operand, sc)
            return lambda f: None if (found := inner(f)) is None else not found
        if isinstance(cond, ast.BinaryOp) and cond.op in LOGICAL_OPS:
            first, second = self._truth(cond.left, sc), self._truth(cond.right, sc)
            decisive = {"and": False, "or": True}.get(cond.op)

            def both(f: Frame) -> Optional[bool]:
                found = first(f)
                if found is not None and found == decisive:
                    return found
                other = second(f)
                return other if other is not None and other == decisive else None if found is None or other is None else test(f)

            return both
        compare = isinstance(cond, ast.BinaryOp) and cond.op in COMPARISONS
        if not compare and not _computes(cond) or compare and not (_computes(cond.left) or _computes(cond.right)):
            return test
        sides = [cond.left, cond.right] if compare else [cond, ast.NumberLit(cond.line, 0.0)]
        left, right = (self.sym(side, sc) for side in sides)
        holds = COMPARISONS[cond.op if compare else "<>"]

        def truth(f: Frame) -> Optional[bool]:
            a, b = _to_nl(left(f)), _to_nl(right(f))
            if all(error <= 1e-12 * abs(value) + 1e-290 for value, error in map(rounded, (a, b))):
                return test(f)  # Ordinary arithmetic, as in a sum of shares that is 1: floats decide, as in GAMS
            low, high = precise_interval(gap := NLBinOp("-", a, b), ())
            if low <= 0.0 <= high and low < high and is_nothing(gap):
                low = high = 0.0
            if low <= 0.0 <= high and low < high:  # undecided, unless both sides are infinite
                ends = {*precise_interval(a, ()), *precise_interval(b, ())}
                if len(ends) > 1 or math.isfinite(low := ends.pop()):
                    return None
                low = 0.0
            found = test(f)
            # With decimal numbers, 0.01 + 0.02 and 0.03 are a tie. The floats next to them are not
            return found if holds(low, 0.0) == found or holds(0.0, 0.0) == found and is_nothing(gap, written=True) else None

        return truth

    def sym(self, expr: ast.Expr, sc: Scope) -> Callable[[Frame], SymExpr]:
        """Compile an equation expression: closures return a float, AffineExpr or NLNode."""
        if self._unfolded is not None:  # no float may get into the functions that fold them
            part = self._sym_parts(expr, sc) if self.has_variable(expr) else self._unfolded_constant(expr, sc, self.num(expr, sc))
            return lambda f: _to_nl(part(f))
        if not self.has_variable(expr):
            number, line = self.num(expr, sc), expr.line

            def constant(f: Frame) -> float:
                v = number(f)
                if v - v != 0.0:
                    raise EvaluationError(f"Non-finite numeric value ({v}) in equation expression", line)
                return v or 0.0

            return constant
        return self._sym_parts(expr, sc)

    def _sym_parts(self, expr: ast.Expr, sc: Scope) -> Callable[[Frame], SymExpr]:
        if isinstance(expr, ast.SymbolRef):
            symbol = self.ctx.vars[expr.name]
            build = self.record_key(expr, symbol, sc)
            columns = symbol.columns
            if (unfolded := self._unfolded) is not None:
                return lambda f: 0.0 if None in (key := build(f)) else unfolded(symbol, key)

            def variable(f: Frame) -> SymExpr:
                key = build(f)
                col = columns.get(key)
                if col is None:
                    if None in key:
                        return 0.0
                    col = self.new_column(symbol, key)
                if col < 0:  # fixed, under holdfixed
                    return symbol.lower[key] or 0.0
                return AffineExpr(0.0, {col: 1.0})

            return variable
        if isinstance(expr, ast.UnaryOp):
            arg = self.sym(expr.operand, sc)
            if expr.op == "+":
                return arg
            if expr.op == "-":
                return lambda f: sym_neg(arg(f))
            raise EvaluationError(f"Unsupported unary op {expr.op!r} in equation", expr.line)
        if isinstance(expr, ast.BinaryOp):
            return self._sym_binary(expr, sc)
        if isinstance(expr, ast.DollarCond):
            test, term = self._truth(expr.cond, sc), self.sym(expr.expr, sc)
            return lambda f: term(f) if (found := test(f)) else UNDECIDED if found is None else 0.0
        if isinstance(expr, ast.AggregateExpr):
            return self._sym_aggregate(expr, sc)
        if isinstance(expr, ast.FuncCall):
            return self._sym_call(expr, sc)
        raise EvaluationError(f"Unsupported expression {type(expr).__name__} in equation", expr.line)

    def _sym_binary(self, expr: ast.BinaryOp, sc: Scope) -> Callable[[Frame], SymExpr]:
        if expr.op in ADDITIVE_OPS:
            first, spine = unwind_left(expr, ADDITIVE_OPS)
            start = self.sym(first, sc)
            steps = [(1.0 if n.op == "+" else -1.0, self.sym(n.right, sc)) for n in spine]

            if self._unfolded is not None:
                # The operands are already nodes. There is no affine part to collect.
                ops = [("+" if sign > 0 else "-", term) for sign, term in steps]

                def chain(f: Frame) -> SymExpr:
                    node = _to_nl(start(f))
                    for op, term in ops:
                        node = NLBinOp(op, node, _to_nl(term(f)))
                    return node

                return chain

            def total(f: Frame) -> SymExpr:
                acc = _Total(in_order=True)
                acc.add(1.0, start(f))
                for sign, term in steps:
                    acc.add(sign, term(f))
                return acc.result()

            return total
        if expr.op == "**":
            base, exponent, raised = self.sym(expr.left, sc), self.sym(expr.right, sc), _located(sym_pow, expr.line)
            return lambda f: raised(base(f), exponent(f))
        if expr.op not in FOLD:
            raise EvaluationError(f"Unsupported binary op {expr.op!r} in equation", expr.line)
        first, spine = unwind_left(expr, frozenset(FOLD))
        steps = [("*", sym_mul, first)] + [(n.op, _located(FOLD[n.op], n.line), n.right) for n in spine]
        fixed = [(op, combine, self.sym(e, sc)) for op, combine, e in steps if not self.has_variable(e)]
        varying = [(op, combine, self.sym(e, sc)) for op, combine, e in steps if self.has_variable(e)]
        checks: list[tuple[Callable[[Frame], SymExpr], bool, list[Records]]] = []
        for part in [part for _, _, e in steps if self.has_variable(e) for part in self._constants(e)]:
            params: list[Records] = []
            safe = self.is_safe(part, params)
            if params or not safe:
                checks.append((self.sym(part, sc), safe, params))

        if self._unfolded is not None:
            # Keep the same constants-first order and zero test, without trying to fold nodes.
            def unfolded(f: Frame) -> SymExpr:
                acc = None
                for op, _, factor in fixed:
                    part = _to_nl(factor(f))
                    acc = part if acc is None and op == "*" else NLBinOp(op, acc or NLConst(1.0), part)
                if acc is not None and varying and _zero_factor(acc):
                    return 0.0
                for op, _, factor in varying:
                    acc = NLBinOp(op, acc or NLConst(1.0), _to_nl(factor(f)))
                assert acc is not None
                return acc

            return unfolded

        def product(f: Frame) -> SymExpr:
            """Constants first: the variables of a term with coefficient zero are not in the model.

            Its other constants are still evaluated where they may fail.
            """
            acc: SymExpr = 1.0
            for op, combine, factor in fixed:
                part = factor(f)
                acc = combine(acc, part)
            if isinstance(acc, AffineExpr):
                acc = acc.const
            if not acc:
                for check, safe, params in checks:
                    if not safe or special(params):
                        check(f)
                return 0.0
            for op, combine, factor in varying:
                acc = combine(acc, factor(f))
            return acc

        return product

    def _constants(self, expr: ast.Expr) -> list[ast.Expr]:
        """The largest parts without variables of an expression, under the conditions they stand under."""
        if not self.has_variable(expr):
            return [expr]
        if isinstance(expr, ast.BinaryOp):
            first, spine = unwind_left(expr, VALUE_OPS | LOGICAL_OPS)
            start = next((n for n, node in enumerate(spine) if self.has_variable(node.right)), len(spine))
            if self.has_variable(first):
                start = 0
            elif start:  # a constant beginning such as (a + b) in (a + b)*x stays whole
                first = spine[start - 1]
            return [*self._constants(first), *(part for node in spine[start:] for part in (
                [ast.BinaryOp(node.line, "/", ast.NumberLit(node.line, 1.0), node.right)]
                if node.op == "/" and not self.has_variable(node.right) else self._constants(node.right)))]
        if isinstance(expr, ast.UnaryOp):
            return self._constants(expr.operand)
        if isinstance(expr, ast.DollarCond):
            return [replace(expr, expr=part)
                    for part in [ast.NumberLit(expr.line, 0.0), *self._constants(expr.expr)]]
        if isinstance(expr, ast.AggregateExpr):
            return [replace(expr, func="sum", body=part)
                    for part in [ast.NumberLit(expr.line, 0.0), *self._constants(expr.body)]]
        if isinstance(expr, ast.FuncCall):
            args = expr.args
            if expr.name == "ifthen" and len(args) == 3:  # only the chosen branch counts
                args = [ast.DollarCond(expr.line, args[1], args[0]),
                        ast.DollarCond(expr.line, args[2], ast.UnaryOp(expr.line, "not", args[0]))]
            return [part for arg in args for part in self._constants(arg)]
        # a variable: reading some attribute evaluates its lags
        return [replace(expr, attr="scale")] if any(a.lag or a.lag_expr is not None for a in expr.indices) else []

    def _sym_aggregate(self, expr: ast.AggregateExpr, sc: Scope) -> Callable[[Frame], SymExpr]:
        if self._unfolded is not None:
            expr = _conditions_inside(expr)
        # As written, a constant sum has to add in the order in which ``_aggregate`` does
        walk, inner, body_expr = self.terms(expr, sc, ordered=self._unfolded is not None and not self.has_variable(expr))
        body = self.sym(body_expr, inner)
        if expr.func == "sum":
            def total(f: Frame) -> SymExpr:
                acc = _Total()
                for _ in walk(f):
                    acc.add(1.0, body(f))
                return acc.result()

            return total
        if expr.func == "prod":
            def product(f: Frame) -> SymExpr:
                acc: SymExpr = 1.0
                for _ in walk(f):
                    acc = sym_mul(acc, body(f))
                return acc

            return product
        name = expr.func[1:]

        def extreme(f: Frame) -> SymExpr:
            values = [body(f) for _ in walk(f)]
            if not values:
                raise EvaluationError(f"{expr.func}() over an empty domain in an equation", expr.line)
            return sym_minmax(name, values)

        return extreme

    def _sym_call(self, expr: ast.FuncCall, sc: Scope) -> Callable[[Frame], SymExpr]:
        fn, args, line = expr.name, expr.args, expr.line
        if fn == "ifthen":
            if len(args) != 3:
                raise EvaluationError("ifthen(cond, a, b) expects 3 arguments", line)
            test, yes, no = self._truth(args[0], sc), self.sym(args[1], sc), self.sym(args[2], sc)
            return lambda f: yes(f) if (found := test(f)) else UNDECIDED if found is None else no(f)
        if fn == "centropy" and len(args) in (2, 3):  # x * log((x + z) / (y + z))
            x, y, z = args[0], args[1], args[2] if len(args) == 3 else ast.NumberLit(line, 1e-20)
            return self.sym(ast.BinaryOp(line, "*", x, ast.FuncCall(line, "log", [ast.BinaryOp(
                line, "/", ast.BinaryOp(line, "+", x, z), ast.BinaryOp(line, "+", y, z))])), sc)
        if fn == "edist" and args:
            total: ast.Expr = ast.FuncCall(line, "sqr", [args[0]])
            for arg in args[1:]:
                total = ast.BinaryOp(line, "+", total, ast.FuncCall(line, "sqr", [arg]))
            return self.sym(ast.FuncCall(line, "sqrt", [total]), sc)
        if fn == "poly" and 4 <= len(args) <= 22:  # a0 + x*(a1 + x*(a2 + ..))
            value = args[-1]
            for coefficient in reversed(args[1:-1]):
                value = ast.BinaryOp(line, "+", coefficient, ast.BinaryOp(line, "*", args[0], value))
            return self.sym(value, sc)
        if fn in ("div", "div0") and len(args) == 2:  # a variable divisor must not reach 0
            return self.sym(ast.BinaryOp(line, "/", args[0], args[1]), sc)
        if fn not in SYMBOLIC_ARGS:
            self.num(expr, sc)  # raises: a variable needs an attribute there
            raise EvaluationError(f"{fn}() of a variable is not supported in an equation", line)
        low, high = SYMBOLIC_ARGS[fn]
        if not low <= len(args) <= high:
            raise EvaluationError(f"{fn}() expects {low if low == high else f'{low} to {high}'} argument(s)", line)
        parts = [self.sym(a, sc) for a in args]
        if fn in (*SMOOTH_MIN_FUNCS, *SMOOTH_UNARY_FUNCS) and self._unfolded is not None:
            return lambda f: NLFunction(fn, tuple(_to_nl(part(f)) for part in parts), 0.0)
        if fn in ("min", "max"):
            return lambda f: sym_minmax(fn, [part(f) for part in parts])
        if fn in SMOOTH_MIN_FUNCS:
            return lambda f: sym_smooth_min(
                fn, parts[0](f), parts[1](f), parts[2](f) if len(parts) > 2 else 0.0)
        if fn in SMOOTH_UNARY_FUNCS:
            default_s = SMOOTH_UNARY_DEFAULTS[fn]
            build = _located(sym_smooth_unary, line)
            return lambda f: build(fn, parts[0](f), parts[1](f) if len(parts) > 1 else default_s)
        if fn == "signpower":
            if self._unfolded is not None:
                return lambda f: NLBinOp(fn, _to_nl(parts[0](f)), _to_nl(parts[1](f)))
            return lambda f: sym_signpower(parts[0](f), parts[1](f))
        if fn in ("arctan2", "binomial"):
            build = _located(sym_binary_func, line)
            return lambda f: build(fn, parts[0](f), parts[1](f))
        if fn == "power" and not self.has_variable(args[1]):
            def whole(f: Frame) -> SymExpr:
                n = parts[1](f)
                if isinstance(n, float) and n != round(n):
                    raise EvaluationError(f"power(x,{n}): the exponent must be an integer. For other exponents write x**({n})", line)
                return sym_pow(parts[0](f), n)

            return whole
        if len(parts) == 2:
            return lambda f: sym_pow(parts[0](f), parts[1](f))
        only = parts[0]
        return lambda f: sym_unary_func(fn, only(f))


# Stands for a part of an equation about which nothing can be said
UNDECIDED = NLFunction("undecided", (), 0.0)


def _finite_expression(node: NLNode, depth: int = 6) -> bool:
    """A small tree of finite constants with no operation that can introduce infinity."""
    if type(node) is NLConst:
        return True
    if not depth:
        return False
    if type(node) is NLUnaryOp and node.op in ("abs", "+", "-"):
        return _finite_expression(node.arg, depth - 1)
    return (type(node) is NLBinOp and node.op in ("+", "-", "*", "min", "max")
            and _finite_expression(node.left, depth - 1) and _finite_expression(node.right, depth - 1))


def _zero_factor(node: NLNode) -> bool:
    """Whether the original product can drop the rest of its factors."""
    if isinstance(node, NLConst):
        return node.value == 0.0
    # A nonzero literal divided by a finite expression cannot give [0, 0].
    # At most 64 binary64 leaves put the denominator below 10**(64*310)
    # even with directed rounding. A divisor containing zero is undecided.
    # In either case keep the whole division in the graph for verification.
    if (type(node) is NLBinOp and node.op == "/" and type(node.left) is NLConst and node.left.value
            and _finite_expression(node.right) and _cns_decimal_context()):
        return False
    return precise_interval(node, ()) == (0.0, 0.0) and not loses_constants(node, lambda _: (0.0, 0.0), 0.0, 0.0)


def _constant_node(value: float) -> NLNode:
    return NLConst(value or 0.0) if math.isfinite(value) else NLFunction("infinite", (), value)  # or NA, UNDF: undecided


def _operator(expr: ast.Expr) -> ast.Expr:
    """rel_gt(a, b), bool_not(a) and the like, as the operators they stand for."""
    if isinstance(expr, ast.FuncCall):
        kind, _, name = expr.name.partition("_")
        if kind == "rel":
            return ast.BinaryOp(expr.line, RELATIONS[name], *expr.args)
        if kind == "bool":
            return ast.UnaryOp(expr.line, "not", *expr.args) if name == "not" else ast.BinaryOp(expr.line, name, *expr.args)
    return expr


def _conditions_inside(expr: ast.AggregateExpr) -> ast.AggregateExpr:
    """Move conditions that floats may get wrong from the domain into the terms, where ``_truth`` decides them."""
    conds, body = conjuncts(expr.domain.cond), expr.body
    while expr.func == "sum" and isinstance(body, ast.DollarCond):
        conds, body = [*conds, *conjuncts(body.cond)], body.expr
    keep = [cond for cond in conds if not _computes(cond)]
    if len(keep) == len(conds):
        return expr
    nothing = ast.NumberLit(expr.line, {"sum": 0.0, "prod": 1.0, "smin": math.inf, "smax": -math.inf}[expr.func])
    for cond in reversed(conds):
        if _computes(cond):
            body = ast.FuncCall(expr.line, "ifthen", [cond, body, nothing])
    cond = None
    for part in keep:
        cond = part if cond is None else ast.BinaryOp(expr.line, "and", cond, part)
    return replace(expr, domain=replace(expr.domain, cond=cond), body=body)


def _counts(expr: ast.Expr) -> bool:
    """Whether the expression only adds small whole numbers, which floats do exactly."""
    if isinstance(expr, ast.BinaryOp):
        return expr.op in ADDITIVE_OPS and _counts(expr.left) and _counts(expr.right)
    if isinstance(expr, ast.NumberLit):
        return expr.value == expr.value // 1 and abs(expr.value) < 1e9
    return isinstance(expr, ast.FuncCall) and expr.name in ("ord", "card")


def _computes(expr: ast.Expr) -> bool:
    """Whether arithmetic is done in the expression, so that floats may round."""
    expr = _operator(expr)
    if _counts(expr):
        return False
    if isinstance(expr, ast.SymbolRef):
        return expr.attr in DERIVED_ATTRS
    if isinstance(expr, ast.BinaryOp):
        return expr.op in ARITHMETIC or _computes(expr.left) or _computes(expr.right)
    if isinstance(expr, ast.UnaryOp):
        return _computes(expr.operand)
    if isinstance(expr, ast.DollarCond):
        return _computes(expr.expr) or _computes(expr.cond)
    return isinstance(expr, ast.AggregateExpr) or isinstance(expr, ast.FuncCall) and (
        expr.name in FUNCTIONS or expr.name in REWRITTEN)


def _without(term: SymExpr, constant: float) -> Optional[NLNode]:
    """u when ``term`` is u + constant or u - (-constant), else None.

    1 + (u - 1) must become u: for a tiny u the rounding of u - 1 is larger than u.
    """
    if type(term) is NLBinOp and term.op in ("+", "-"):
        sides = [(term.left, term.right, constant if term.op == "+" else -constant)]
        if term.op == "+":
            sides.append((term.right, term.left, constant))
        for rest, other, value in sides:
            if isinstance(other, NLConst) and other.value == value:
                return rest
    return None


class _Total:
    """Sum of symbolic terms: collects the affine part in place and chains the nonlinear terms.

    With ``in_order`` everything after the first nonlinear term is chained, so that a written
    expression such as ``(x*x + 1e16) - 1e16`` keeps its order of evaluation.
    """

    __slots__ = ("in_order", "const", "coeffs", "node")

    def __init__(self, in_order: bool = False) -> None:
        self.in_order = in_order
        self.const = 0.0
        self.coeffs: dict[int, float] = {}
        self.node: Optional[NLNode] = None

    def add(self, sign: float, term: SymExpr) -> None:
        if self.in_order and (self.node is not None or isinstance(term, NLNode)):
            if type(term) is float and not term:
                return
            # After the first nonlinear term there is no affine part left to collect.
            before: SymExpr = self.node if self.node is not None else self.result()
            if self.node is None:
                self.const, self.coeffs = 0.0, {}
            if type(before) is float and before and sign > 0.0:
                rest = _without(term, -before)
                if rest is not None:
                    self.node = rest
                    return
            if type(before) is float and not before:
                self.node = _to_nl(term if sign > 0.0 else sym_neg(term))
            else:
                self.node = NLBinOp("+" if sign > 0.0 else "-", _to_nl(before), _to_nl(term))
        elif type(term) is float:
            self.const += sign * term
        elif isinstance(term, AffineExpr):
            self.const += sign * term.const
            coeffs = self.coeffs
            for col, c in term.coeffs.items():
                coeffs[col] = coeffs.get(col, 0.0) + sign * c
        elif self.node is None:
            self.node = term if sign > 0.0 else sym_neg(term)  # type: ignore[assignment]
        else:
            self.node = NLBinOp("+" if sign > 0.0 else "-", self.node, term)  # type: ignore[arg-type]

    def result(self) -> SymExpr:
        coeffs = self.coeffs
        if coeffs and 0.0 in coeffs.values():
            coeffs = {col: c for col, c in coeffs.items() if c != 0.0}
        if self.node is None:
            return AffineExpr(self.const, coeffs) if coeffs else self.const
        if not coeffs:
            return NLBinOp("+", self.node, NLConst(self.const)) if self.const else self.node
        return NLBinOp("+", AffineExpr(self.const, coeffs).to_nl(), self.node)


@dataclass
class Domain:
    """Indices under control, the records that restrict them, and the remaining conditions.

    Conditions apply in order: one that may fail is evaluated wherever the ones before it hold, so
    no atom of a later condition may rule out a tuple first. ``later`` are the atoms that may as
    long as nothing in ``finite`` holds a special value.
    """

    free: list[tuple[str, Bind]]
    atoms: list[Atom]
    rank: Callable[[Key], Any]
    implied: dict[str, Bind]
    filters: list[Atom] = field(default_factory=list)  # the atoms that are set filters, not conditions
    later: list[Atom] = field(default_factory=list)
    finite: list[Records] = field(default_factory=list)
    rest: list[Test] = field(default_factory=list)  # conditions to test besides atoms and later
    tests: list[Test] = field(default_factory=list)  # conditions to test besides atoms alone

    def walk(self, drivers: Sequence[Atom] = (), finite: Sequence[Records] = (), ordered: bool = False) -> Step:
        """Compile an iterator that fills the slots of the indices, tuple by tuple.

        ``drivers`` are factors: the result vanishes where they have no record, as long as nothing
        in ``finite`` holds a special value. With ``ordered`` the tuples come in the order
        of the Cartesian product.
        """
        def join(atoms: Sequence[Atom], tests: list[Test]) -> Step:
            plan = _Plan(self.free, [*self.atoms, *atoms], self.rank)
            walk = plan.compile()
            return _filtered(_sorted(walk, self.free) if ordered and not plan.in_order else walk, tests)

        sparse = join([*self.later, *drivers], self.rest)
        params = [*self.finite, *(finite if drivers else ())]
        if not params:
            return sparse
        dense = join([], self.tests)

        def choose(f: Frame) -> Iterator[None]:
            return dense(f) if special(params) else sparse(f)

        return choose

    def scan(self) -> Step:
        """Every tuple of the indices in label order, one at a time, without the conditions."""
        return _filtered(_nest([_scan(bind) for _, bind in self.free], []), [_test(atom) for atom in self.filters])


class _Plan:
    """Join order for the free indices of a domain."""

    def __init__(self, free: list[tuple[str, Bind]], atoms: list[Atom], rank: Callable[[Key], Any]) -> None:
        self.free = free
        self.rank = rank
        self.atoms = atoms
        self.in_order = True

    def compile(self) -> Step:
        waiting = {name: bind for name, bind in self.free}
        unbound = {slot for _, bind in self.free for slot in bind.slots}
        steps: list[Step] = []
        open_atoms = list(self.atoms)
        before = self._ready(open_atoms, unbound)
        dense = math.prod(max(1, len(b.set.elements)) for b in waiting.values() if b.set is not None)
        # Outer indices often rule out every tuple: test that before iterating
        checks = [] if dense < 30 else [
            check for atom in open_atoms if (check := _has_match(atom, unbound)) is not None]
        chosen: list[str] = []
        while waiting:
            best: Optional[tuple[float, int, Any]] = None
            for n, (name, bind) in enumerate(waiting.items()):
                cost = float(len(bind.set.elements)) if bind.set is not None else INF
                if best is None or cost < best[0]:
                    best = (cost, n, (name, bind))
            for n, atom in enumerate(open_atoms):
                new = {p.index for p in atom.parts if p.index in waiting and p.slot in unbound}
                if not new or any(p.slot in unbound and p.index not in waiting for p in atom.parts):
                    continue
                cost = self._matches(atom, unbound) ** (1.0 / len(new))
                assert best is not None
                if cost < best[0] * (0.5 if best[1] >= 0 else 1.0):  # an index has to be worth building
                    best = (cost, -1 - n, atom)
            assert best is not None
            if best[1] >= 0:
                name, bind = best[2]
                bound = [name]
                step = _scan(bind)
            else:
                atom = open_atoms.pop(-1 - best[1])
                bound = list(dict.fromkeys(p.index for p in atom.parts if p.slot in unbound))
                step = _lookup(atom, unbound, {name: waiting[name] for name in bound}, self.rank)
            for name in bound:
                unbound.difference_update(waiting.pop(name).slots)
            chosen += bound
            steps.append(_filtered(step, self._ready(open_atoms, unbound)))
        # Sets and matching records are both visited in label order
        self.in_order = chosen == [name for name, _ in self.free]
        return _nest(steps, [*before, *checks])

    @staticmethod
    def _ready(atoms: list[Atom], unbound: set[int]) -> list[Test]:
        """Take out the atoms whose indices are all bound; they become membership tests."""
        ready = [atom for atom in atoms if not any(p.slot in unbound for p in atom.parts)]
        atoms[:] = [atom for atom in atoms if any(p.slot in unbound for p in atom.parts)]
        return [_test(atom) for atom in ready]

    @staticmethod
    def _matches(atom: Atom, unbound: set[int]) -> float:
        """Expected number of records that fit the labels bound so far."""
        count = float(len(atom.records))
        if not count:
            return 0.0
        distinct = atom.symbol.keys.distinct(atom.records)
        for n, part in enumerate(atom.parts):
            if part.slot not in unbound:
                count /= distinct[n]
        return count


def _test(atom: Atom) -> Test:
    records, slots = atom.records, tuple([p.slot for p in atom.parts])
    if len(slots) == 1:
        s = slots[0]
        return lambda f: (f[s],) in records
    build = itemgetter(*slots)
    return lambda f: build(f) in records


def _has_match(atom: Atom, unbound: set[int]) -> Optional[Test]:
    """Test whether any record fits the labels that are bound before the iteration starts."""
    positions = tuple([n for n, p in enumerate(atom.parts) if p.slot not in unbound])
    if not positions:
        return None
    build, symbol, records = _picker([atom.parts[n].slot for n in positions]), atom.symbol, atom.records
    return lambda f: build(f) in symbol.keys.index(positions, records)


def _picker(slots: list[int]) -> Callable[[Frame], Key]:
    if len(slots) == 1:
        s = slots[0]
        return lambda f: (f[s],)
    return itemgetter(*slots)


def _scan(bind: Bind) -> Step:
    symbol, slots = bind.set, bind.slots
    assert symbol is not None
    if len(slots) == 1:
        s = slots[0]

        def one(f: Frame) -> Iterator[None]:
            for f[s] in symbol.labels():
                yield

        return one

    def many(f: Frame) -> Iterator[None]:
        for key in symbol.elements:
            for slot, label in zip(slots, key):
                f[slot] = label
            yield

    return many


def _lookup(atom: Atom, unbound: set[int], new: dict[str, Bind], rank: Callable[[Key], Any]) -> Step:
    """Iterate over the records of ``atom`` that match the bound labels."""
    bound = tuple([n for n, p in enumerate(atom.parts) if p.slot not in unbound])
    fills: list[tuple[int, int]] = []
    repeats: list[tuple[int, int]] = []  # the same index twice, as in x(i,i)
    members: list[tuple[int, set[Key]]] = []
    seen: dict[int, int] = {}
    for n, part in enumerate(atom.parts):
        if n in bound:
            continue
        if part.slot in seen:
            repeats.append((n, seen[part.slot]))
            continue
        seen[part.slot] = n
        fills.append((part.slot, n))
        control = new[part.index].set
        if control is not None and control is not atom.symbol:
            members.append((n, control.element_set))
    symbol, records = atom.symbol, atom.records
    build = _picker([atom.parts[n].slot for n in bound]) if bound else lambda f: ()
    checks = bool(members or repeats)

    def run(f: Frame) -> Iterator[None]:
        for key in symbol.keys.match(bound, build(f), records, rank):
            if checks and not (
                all([(key[n],) in allowed for n, allowed in members]) and all([key[a] == key[b] for a, b in repeats])
            ):
                continue
            for slot, n in fills:
                f[slot] = key[n]
            yield

    return run


def _filtered(step: Step, tests: list[Test]) -> Step:
    if not tests:
        return step
    if len(tests) == 1:
        test = tests[0]

        def one(f: Frame) -> Iterator[None]:
            for _ in step(f):
                if test(f):
                    yield

        return one

    def many(f: Frame) -> Iterator[None]:
        for _ in step(f):
            for test in tests:
                if not test(f):
                    break
            else:
                yield

    return many


def _nest(steps: list[Step], before: list[Test]) -> Step:
    def nothing(f: Frame) -> Iterator[None]:
        yield

    walk = nothing if not steps else steps[-1]
    for step in reversed(steps[:-1]):
        walk = _nested(step, walk)
    if not before:
        return walk
    inner = walk

    def run(f: Frame) -> Iterator[None]:
        for test in before:
            if not test(f):
                return iter(())
        return inner(f)

    return run


def _nested(outer: Step, inner: Step) -> Step:
    def run(f: Frame) -> Iterator[None]:
        for _ in outer(f):
            yield from inner(f)

    return run


def _sorted(walk: Step, free: list[tuple[str, Bind]]) -> Step:
    """Bring joined tuples back into the order of the controlling sets."""

    def run(f: Frame) -> Iterator[None]:
        slots = [slot for _, bind in free for slot in bind.slots]
        found = [[f[slot] for slot in slots] for _ in walk(f)]
        ranks = [(bind.set.positions(), len(bind.slots)) for _, bind in free if bind.set is not None]

        def rank(labels: list[str]) -> list[int]:
            out, at = [], 0
            for positions, dim in ranks:
                out.append(positions[tuple(labels[at:at + dim])])
                at += dim
            return out

        if len(found) > 1:
            found.sort(key=rank)
        for labels in found:
            for slot, label in zip(slots, labels):
                f[slot] = label
            yield

    return run


def _implied(cond: ast.Expr) -> Optional[ast.Expr]:
    """x for a condition such as x > 0, which only a stored x can meet."""
    if not isinstance(cond, ast.BinaryOp):
        return None
    limit = _constant(cond.right)
    if limit is not None and (
        cond.op == ">" and limit >= 0.0 or cond.op == "<" and limit <= 0.0 or cond.op == "<>" and limit == 0.0
    ):
        return cond.left
    return None


def special(params: Sequence[Records]) -> bool:
    """Whether any of them may hold a value for which 0 * x is not 0."""
    for records in params:
        if records.special:
            return True
    return False


def _constant(expr: Optional[ast.Expr]) -> Optional[float]:
    if isinstance(expr, ast.NumberLit):
        return EPS if expr.is_eps else expr.value
    if isinstance(expr, ast.UnaryOp) and expr.op in ("+", "-"):
        value = _constant(expr.operand)
        return value if value is None or expr.op == "+" else neg(value)
    return None


def _located(func: Callable[..., Any], line: int) -> Callable[..., Any]:
    """``func`` whose errors carry the source line."""

    def run(*args: Any) -> Any:
        try:
            return func(*args)
        except EvaluationError as exc:
            if exc.line:
                raise
            raise EvaluationError(exc.message, line) from exc

    return run


def _operation(op: str, line: int) -> Callable[[float, float], float]:
    if op in COMPARISONS:
        compare = _located(COMPARISONS[op], line)
        return lambda a, b: 1.0 if compare(a, b) else 0.0
    return _located(ARITHMETIC[op], line)


def _label_value(label: str, name: str, line: int) -> float:
    special = {"inf": INF, "+inf": INF, "-inf": -INF, "eps": EPS}.get(label)
    if special is not None:
        return special
    try:
        value = float(label)
    except ValueError:
        value = UNDF
    if value != value or "_" in label:
        raise EvaluationError(f"Cannot convert set label {label!r} to number in {name}.val", line)
    return value
