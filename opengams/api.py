"""OpenGAMSPy — Pythonic algebraic modeling API inspired by GAMSPy.

Allows building LP, MIP, and NLP optimization models natively in Python with
operator overloading, indexed sets/parameters/variables/equations, solver
independence, and direct export to .gms GAMS source code.
"""

from __future__ import annotations

import functools
import math
import operator
from collections import OrderedDict
from collections.abc import MutableMapping
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import chain, product
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from opengams.errors import EvaluationError, ModelError
from opengams.ir import (
    NO_OBJECTIVE_TYPES,
    EqSense,
    EquationIR,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    VariableIR,
    VarType,
    match_pairs,
    validate_problem,
)
from opengams.lang.ad import (
    AffineExpr,
    NLAbsent,
    NLBinOp,
    NLConst,
    NLNode,
    NLUnaryOp,
    NLVar,
    SymExpr,
    _to_nl,
    additive_constant,
    format_affine_equation,
    remap_columns,
    sym_add,
    sym_const,
    sym_div,
    sym_mul,
    sym_neg,
    sym_pow,
    sym_sub,
    sym_unary_func,
    sym_var,
)
from opengams.lang.runtime import ExecutionContext, GAMSRuntime
from opengams.solvers.registry import solve_problem


def _fmt_gams_float(val: float) -> str:
    f = float(val)
    if f == 0.0:
        f = 0.0
    return repr(f)


def _default_var_bounds(var_type: VarType) -> tuple[float, float]:
    if var_type == VarType.POSITIVE:
        return (0.0, float("inf"))
    if var_type == VarType.NEGATIVE:
        return (float("-inf"), 0.0)
    if var_type == VarType.BINARY:
        return (0.0, 1.0)
    if var_type == VarType.INTEGER:
        return (0.0, float("inf"))
    return (float("-inf"), float("inf"))


# ---------------------------------------------------------------------------
# Python Algebraic Expression Wrapper
# ---------------------------------------------------------------------------


def _merge(left, right):
    # Link operands in constant time, including in long Python sums.
    return (left, right) if left and right else left or right


def _flatten(tree):
    """Visit shared subexpressions once, without recursion or retaining the tree."""
    if isinstance(tree, tuple) and len(tree) != 2:
        yield tree
        return
    stack, seen = [tree], set()
    while stack:
        node = stack.pop()
        # Branches are pairs or lists. Leaves contain kind, name, symbol
        # identity, key and value. Never hash an entire set for each term.
        branch = isinstance(node, list) or len(node) == 2
        key = id(node) if branch or node[0] == "set" else node
        if key in seen:
            continue
        seen.add(key)
        if branch:
            stack.extend(reversed(node))
        else:
            yield node


def _binary_value(op, reverse=False):
    def apply(self, other):
        if not isinstance(other, (int, float)):
            return NotImplemented
        value = float(other) if isinstance(other, _ParameterValue) else other
        result = op(value, float(self)) if reverse else op(float(self), value)
        return _snapshot(result, _merge(self._deps, getattr(other, "_deps", None)))
    return apply


def _snapshot(number, deps):
    if type(number) is not float or not deps:
        return number
    value = _ParameterValue(number)
    value._deps = deps
    return value


class _ParameterValue(float):
    """A number with its sources. Copies and outside calculations are plain numbers."""

    _deps = None

    def __reduce__(self):
        return float, (float(self),)

    __add__ = _binary_value(operator.add)
    __radd__ = _binary_value(operator.add, True)
    __sub__ = _binary_value(operator.sub)
    __rsub__ = _binary_value(operator.sub, True)
    __mul__ = _binary_value(operator.mul)
    __rmul__ = _binary_value(operator.mul, True)
    __truediv__ = _binary_value(operator.truediv)
    __rtruediv__ = _binary_value(operator.truediv, True)
    __mod__ = _binary_value(operator.mod)
    __rmod__ = _binary_value(operator.mod, True)
    __floordiv__ = _binary_value(operator.floordiv)
    __rfloordiv__ = _binary_value(operator.floordiv, True)
    __pow__ = _binary_value(operator.pow)
    __rpow__ = _binary_value(operator.pow, True)

    def __neg__(self):
        return _snapshot(-float(self), self._deps)

    def __pos__(self):
        return self

    def __abs__(self):
        return _snapshot(abs(float(self)), self._deps)


class PyExpr:
    """Operator-overloaded symbolic expression for OpenGAMSPy."""

    def __init__(self, inner: SymExpr, gams_text: str = "", exact: Optional[NLNode] = None) -> None:
        self.inner = inner
        self.gams_text = gams_text
        self.exact = exact or _to_nl(inner)  # all operations as written, where ``inner`` folds constants

    _deps = None

    @staticmethod
    def wrap(val: Any) -> PyExpr:
        if isinstance(val, PyExpr):
            return val
        if isinstance(val, Parameter) and not val.domain:
            return PyExpr.wrap(val[()])
        if isinstance(val, (int, float)):
            number = float(val)
            expr = PyExpr(sym_const(number), _fmt_gams_float(number), NLConst(number))
            if isinstance(val, _ParameterValue):
                expr._deps = val._deps
            return expr
        if isinstance(val, Variable) and not val.domain:
            return val[()]
        raise TypeError(f"Unsupported operand type in OpenGAMSPy expression: {type(val).__name__}")

    def _with(self, deps) -> PyExpr:
        self._deps = deps
        return self

    def __neg__(self) -> PyExpr:
        result = PyExpr(sym_neg(self.inner), f"-({self.gams_text})", NLUnaryOp("-", self.exact))
        return result._with(self._deps)

    def __pos__(self) -> PyExpr:
        return self

    def _binary(self, other: Any, op: str, fold: Callable) -> PyExpr:
        o = PyExpr.wrap(other)
        result = PyExpr(
            fold(self.inner, o.inner), f"({self.gams_text} {op} {o.gams_text})", NLBinOp(op, self.exact, o.exact))
        return result._with(_merge(self._deps, o._deps))

    def __add__(self, other: Any) -> PyExpr:
        # Python's sum() builds a long left-hand chain. Keep the terms until
        # first use rather than copying all prior coefficients on each addition.
        right = PyExpr.wrap(other)
        result = object.__new__(PyExpr)
        result._pair = (vars(self).get("_pair", self), right.inner, right.gams_text, right.exact)
        return result._with(_merge(self._deps, right._deps))

    def __getattr__(self, name):
        if name not in ("inner", "exact", "gams_text") or "_pair" not in vars(self):
            raise AttributeError(name)
        return getattr(self._fold(), name)

    def _fold(self):
        terms = []
        first = self._pair
        while isinstance(first, tuple):
            terms.append(first)
            first = first[0]
        terms.append((None, first.inner, first.gams_text, first.exact))
        total = Sum(PyExpr(*term[1:]) for term in reversed(terms))
        self.inner, self.exact, self.gams_text = total.inner, total.exact, total.gams_text
        del self._pair
        return self

    def __radd__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__add__(self)

    def __sub__(self, other: Any) -> PyExpr:
        return self._binary(other, "-", sym_sub)

    def __rsub__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__sub__(self)

    def __mul__(self, other: Any) -> PyExpr:
        return self._binary(other, "*", sym_mul)

    def __rmul__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__mul__(self)

    def __truediv__(self, other: Any) -> PyExpr:
        return self._binary(other, "/", sym_div)

    def __rtruediv__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__truediv__(self)

    def __pow__(self, other: Any) -> PyExpr:
        return self._binary(other, "**", sym_pow)

    def __rpow__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__pow__(self)

    def __le__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return ConstraintSpec(self, EqSense.LE, PyExpr.wrap(other))

    def __ge__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return ConstraintSpec(self, EqSense.GE, PyExpr.wrap(other))

    def __eq__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return ConstraintSpec(self, EqSense.EQ, PyExpr.wrap(other))


@dataclass
class ConstraintSpec:
    lhs: PyExpr
    sense: EqSense
    rhs: PyExpr
    indices: Optional[list] = None

    def __post_init__(self):
        # Finish pending sums before storing or copying an equation.
        for side in self.lhs, self.rhs:
            if side._deps:
                side._deps = list(_flatten(side._deps))
            if "_pair" in vars(side):
                side._fold()

    def __bool__(self) -> bool:
        raise TypeError(
            "Chained comparisons like '2 <= x <= 5' are not supported; define two separate constraints instead."
        )


# A Python generator cannot be restarted. Record only the sets actually iterated
# while consuming this Sum, including an empty one, without watching ordinary reads.
_sum_sets: ContextVar[Optional[list]] = ContextVar("sum_sets", default=None)


def Sum(iterable: Iterable[Any]) -> PyExpr:
    """Sum an iterable of OpenGAMSPy expressions (e.g. `Sum(c[i,j]*x[i,j] for i in I for j in J)`)."""
    deps = []
    token = _sum_sets.set(deps)
    try:
        # Accumulate in iteration order without keeping every expanded term.
        total = None
        text = []
        for item in iterable:
            term = PyExpr.wrap(item)
            if term._deps:
                deps.append(term._deps)
            inner = term.inner
            if total is None:
                exact = term.exact
                total = inner.copy() if isinstance(inner, AffineExpr) else inner
                text.append(term.gams_text)
                continue
            text.append(f" + {term.gams_text})")
            exact = NLBinOp("+", exact, term.exact)
            if isinstance(total, AffineExpr) and isinstance(inner, AffineExpr):
                total.const += inner.const
                for col, c in inner.coeffs.items():
                    total.coeffs[col] = total.coeffs.get(col, 0.0) + c
                    if total.coeffs[col] == 0.0:
                        del total.coeffs[col]  # a variable that comes back goes to the end
            else:
                total = sym_add(total.prune() if isinstance(total, AffineExpr) else total, inner)
    finally:
        _sum_sets.reset(token)
    if total is None:
        return PyExpr(sym_const(0.0), "0")._with(deps)
    expr = "(" * (len(text) - 1) + "".join(text)
    return PyExpr(total.prune() if isinstance(total, AffineExpr) else total, expr, exact)._with(deps)


def exp(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("exp", p.inner), f"exp({p.gams_text})", NLUnaryOp("exp", p.exact))._with(p._deps)


def log(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("log", p.inner), f"log({p.gams_text})", NLUnaryOp("log", p.exact))._with(p._deps)


def sqrt(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqrt", p.inner), f"sqrt({p.gams_text})", NLUnaryOp("sqrt", p.exact))._with(p._deps)


def sqr(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqr", p.inner), f"sqr({p.gams_text})", NLUnaryOp("sqr", p.exact))._with(p._deps)


# ---------------------------------------------------------------------------
# Modeling Container & Symbols
# ---------------------------------------------------------------------------


def _norm_key(key: Any) -> tuple[str, ...]:
    if key is None or (isinstance(key, tuple) and not key):
        return ()
    if isinstance(key, tuple):
        if len(key) == 1:
            return (str(key[0]).lower(),)
        if len(key) == 2:
            return (str(key[0]).lower(), str(key[1]).lower())
        return tuple(str(k).lower() for k in key)
    return (str(key).lower(),)


_SPECIAL_LABEL_CHARS = set("/'\" \t\r\n,*;.()=")


def _quote_gams_label(label: str) -> str:
    """Quote GAMS set element labels containing special characters cleanly for .gms export."""
    if not label or any(ch in _SPECIAL_LABEL_CHARS for ch in label):
        if "'" in label and '"' not in label:
            return f'"{label}"'
        escaped = label.replace("'", "''")
        return f"'{escaped}'"
    return label


def _set_dim(s: Set) -> int:
    if s.records:
        first = s.records[0]
        return len(first) if isinstance(first, tuple) else 1
    if s.domain:
        return sum(_set_dim(d) for d in s.domain)
    return 1


def _validate_domain_key(symbol_name: str, domain: list[Set], key: tuple[str, ...]) -> None:
    """Validate index key arity and membership against declared non-empty Set records."""
    if not domain:
        if key != ():
            raise EvaluationError(f"Scalar symbol {symbol_name!r} cannot be indexed with {key!r}")
        return
    if len(domain) == 1 and len(key) == _set_dim(domain[0]):
        d = domain[0]
        if not d.records or key in d._members():
            return
    expected_dim = sum(_set_dim(d) for d in domain)
    if len(key) != expected_dim:
        raise EvaluationError(
            f"Symbol {symbol_name!r} expects {expected_dim} index(es), got {len(key)}: {key!r}"
        )
    offset = 0
    for d in domain:
        dim = _set_dim(d)
        sub_key = key[offset : offset + dim]
        offset += dim
        if d.records and sub_key not in d._members():
            display_key = sub_key if dim > 1 else sub_key[0]
            raise EvaluationError(
                f"Index {display_key!r} is not a member of domain set {d.name!r} "
                f"for symbol {symbol_name!r}"
            )


class Container:
    """GAMSPy-compatible container holding Sets, Parameters, Variables, Equations, and Models."""

    def __init__(self) -> None:
        self.sets: dict[str, Set] = {}
        self.parameters: dict[str, Parameter] = {}
        self.variables: dict[str, Variable] = {}
        self.equations: dict[str, Equation] = {}
        self.models: dict[str, Model] = {}
        self._col_counter = 0
        self._col_to_var: list[VariableIR] = []
        self._var_key_to_col: dict[tuple[str, tuple[str, ...]], int] = {}

    def _alloc_var_col(self, var: Variable, key: tuple[str, ...]) -> int:
        vk = (var.name, key)
        if vk in self._var_key_to_col:
            return self._var_key_to_col[vk]
        col = self._col_counter
        self._col_counter += 1
        vir = VariableIR(col, var.name, key, var.var_type, description=var.description)
        self._col_to_var.append(vir)
        self._var_key_to_col[vk] = col
        return col

    def run_gams(
        self,
        source: str,
        solver: Optional[str] = None,
        param_overrides: Optional[dict[str, Any]] = None,
    ) -> ExecutionContext:
        """Execute raw GAMS (.gms) source code directly."""
        rt = GAMSRuntime(forced_solver=solver, param_overrides=param_overrides)
        return rt.run_source(source)


def _edit_labels(method):
    def edit(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        finally:
            self.snapshot = None
    return edit


class _Labels(list):
    """Invalidate the membership index on edit instead of comparing every label on each lookup."""

    snapshot = None
    __setitem__ = _edit_labels(list.__setitem__)
    __delitem__ = _edit_labels(list.__delitem__)
    __iadd__ = _edit_labels(list.__iadd__)
    __imul__ = _edit_labels(list.__imul__)
    append = _edit_labels(list.append)
    clear = _edit_labels(list.clear)
    extend = _edit_labels(list.extend)
    insert = _edit_labels(list.insert)
    pop = _edit_labels(list.pop)
    remove = _edit_labels(list.remove)
    reverse = _edit_labels(list.reverse)
    sort = _edit_labels(list.sort)


class _Label(str):
    """Remember the controlling set when a loop assigns individual rows."""


def _labels(records, dep):
    previous = None
    for record in records:
        sets = _sum_sets.get()
        if sets is not None:
            if sets is not previous:
                sets.append(dep)
                previous = sets
            yield record
        else:
            labels = tuple(_Label(k) for k in record) if isinstance(record, tuple) else (_Label(record),)
            for label in labels:
                label._dep = dep
            yield labels if isinstance(record, tuple) else labels[0]
    sets = _sum_sets.get()
    if sets is not None and sets is not previous:
        sets.append(dep)


def _indices(key):
    if isinstance(key, tuple):
        return [k._dep for k in key if isinstance(k, _Label)]
    return key._dep if isinstance(key, _Label) else None


class _Symbol:
    def __setstate__(self, state):
        if "_token" not in state:  # Upgrade the plain dictionaries in 0.4.1 pickles.
            self._token = object()
            for attr in ("lo", "up", "l", "m", "records"):
                if isinstance(state.get(attr), dict):
                    state[attr] = _AttributeMap(state[attr])
        vars(self).update(state)


class Set(_Symbol):
    def __init__(
        self,
        container: Container,
        name: str,
        records: Optional[Sequence[Any]] = None,
        domain: Optional[Sequence[Set]] = None,
        description: str = "",
    ) -> None:
        self.container = container
        self.name = name.lower()
        self.domain = list(domain or [])
        self.description = description
        self.records = _Labels(
            tuple(str(x).lower() for x in r) if isinstance(r, (tuple, list)) else str(r).lower()
            for r in (records or [])
        )
        self._token = object()
        container.sets[self.name] = self

    def _snapshot(self):
        labels = self.records
        if not isinstance(labels, _Labels):
            return tuple(map(_norm_key, labels))
        if labels.snapshot is None:
            labels.snapshot = tuple(map(_norm_key, labels))
            labels.members = set(labels.snapshot)
        return labels.snapshot

    def _members(self):
        labels = self._snapshot()
        return self.records.members if isinstance(self.records, _Labels) else set(labels)

    def __iter__(self):
        return _labels(iter(self.records), ("set", self.name, self._token, (), self._snapshot()))

    def __len__(self) -> int:
        return len(self.records)

    def __repr__(self) -> str:
        return f"Set({self.name!r}, {self.records!r})"


class Parameter(_Symbol):
    def __init__(
        self,
        container: Container,
        name: str,
        domain: Optional[Sequence[Set]] = None,
        records: Any = None,
        description: str = "",
    ) -> None:
        self.container = container
        self.name = name.lower()
        self.domain = list(domain or [])
        self.description = description
        self._token = object()
        self.records = _AttributeMap()
        if records is not None:
            if not self.domain and isinstance(records, (int, float)):
                OrderedDict.__setitem__(self.records, (), float(records))
            elif isinstance(records, dict):
                for k, v in records.items():
                    nk = _norm_key(k)
                    _validate_domain_key(self.name, self.domain, nk)
                    OrderedDict.__setitem__(self.records, nk, float(v))
        container.parameters[self.name] = self

    def __getitem__(self, key: Any) -> float:
        nk = _norm_key(key)
        _validate_domain_key(self.name, self.domain, nk)
        records = _normalized(self.records)
        value = dict.get(records, nk)
        dep = ("parameter", self.name, self._token, nk, value)
        return _snapshot(0.0 if value is None else value, _merge(_indices(key), dep))

    def __setitem__(self, key: Any, value: float) -> None:
        nk = _norm_key(key)
        _validate_domain_key(self.name, self.domain, nk)
        _store(self.records, nk, float(value))

    def _as_scalar_expr(self) -> PyExpr:
        if self.domain:
            raise TypeError(f"Indexed parameter {self.name!r} must be indexed before arithmetic operations")
        return PyExpr.wrap(self)

    def __float__(self) -> float:
        if self.domain:
            raise TypeError(f"Cannot convert indexed parameter {self.name!r} to float")
        return float(self[()])

    def __neg__(self) -> PyExpr:
        return -self._as_scalar_expr()

    def __pos__(self) -> PyExpr:
        return +self._as_scalar_expr()

    def __add__(self, other: Any) -> PyExpr:
        return self._as_scalar_expr() + other

    def __radd__(self, other: Any) -> PyExpr:
        return other + self._as_scalar_expr()

    def __sub__(self, other: Any) -> PyExpr:
        return self._as_scalar_expr() - other

    def __rsub__(self, other: Any) -> PyExpr:
        return other - self._as_scalar_expr()

    def __mul__(self, other: Any) -> PyExpr:
        return self._as_scalar_expr() * other

    def __rmul__(self, other: Any) -> PyExpr:
        return other * self._as_scalar_expr()

    def __truediv__(self, other: Any) -> PyExpr:
        return self._as_scalar_expr() / other

    def __rtruediv__(self, other: Any) -> PyExpr:
        return other / self._as_scalar_expr()

    def __pow__(self, other: Any) -> PyExpr:
        return self._as_scalar_expr() ** other

    def __rpow__(self, other: Any) -> PyExpr:
        return other ** self._as_scalar_expr()


class _AttributeMap(OrderedDict):
    """Store one entry per GAMS key, including on bulk updates and unions."""

    def __init__(self, *args, **kwargs):
        if args or kwargs:
            self.update(*args, **kwargs)

    def __getitem__(self, key):
        return dict.__getitem__(self, _norm_key(key))

    def __setitem__(self, key, value):
        OrderedDict.__setitem__(self, _norm_key(key), float(value) if value is not None else None)

    def __delitem__(self, key):
        OrderedDict.__delitem__(self, _norm_key(key))

    def __contains__(self, key):
        return dict.__contains__(self, _norm_key(key))

    # Unlike dict's C implementations these go through our normalized operations,
    # including repeated keys in an iterable of pairs.
    get = MutableMapping.get
    keys = MutableMapping.keys
    update = MutableMapping.update

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key, *default):
        return OrderedDict.pop(self, _norm_key(key), *default)

    def copy(self):
        return _AttributeMap(self)

    def __ior__(self, other):
        self.update(other)
        return self

    def __or__(self, other):
        if not isinstance(other, dict):
            return NotImplemented
        result = self.copy()
        result |= other
        return result

    def __ror__(self, other):
        if not isinstance(other, dict):
            return NotImplemented
        result = _AttributeMap(other)
        result |= self
        return result


def _normalized(mapping):
    """Read an assigned dictionary without replacing the caller's object."""
    if isinstance(mapping, _AttributeMap):
        return mapping
    result = {}
    for raw, value in mapping.items():
        key = _norm_key(raw)
        value = float(value)
        if key in result and result[key] != value:
            raise ModelError(f"Conflicting values for key {key!r}: {result[key]} and {value}")
        result[key] = value
    return result


def _store(mapping, key, value):
    # Write through the original spelling, including when returning solve results.
    keys = [key] if isinstance(mapping, _AttributeMap) else [k for k in mapping if _norm_key(k) == key]
    for k in keys or [key]:
        if value is None:
            mapping.pop(k, None)
        else:
            mapping[k] = value


class Variable(_Symbol):
    def __init__(
        self,
        container: Container,
        name: str,
        type: str = "free",
        domain: Optional[Sequence[Set]] = None,
        description: str = "",
    ) -> None:
        self.container = container
        self.name = name.lower()
        self.var_type = VarType(type.lower())
        self.domain = list(domain or [])
        self.description = description
        self.lo = _AttributeMap()
        self.up = _AttributeMap()
        self.l = _AttributeMap()
        self.m = _AttributeMap()
        self._token = object()
        container.variables[self.name] = self

    def _effective_bounds(self, key: tuple[str, ...]) -> tuple[float, float]:
        dlo, dup = _default_var_bounds(self.var_type)
        return dict.get(_normalized(self.lo), key, dlo), dict.get(_normalized(self.up), key, dup)

    def __getitem__(self, key: Any) -> PyExpr:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        col = self.container._alloc_var_col(self, k)
        idx_str = f"({','.join(k)})" if k else ""
        dep = ("variable", self.name, self._token, k, None)
        return PyExpr(sym_var(col), f"{self.name}{idx_str}", NLVar(col))._with(_merge(_indices(key), dep))

    def set_lower(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        _store(self.lo, k, float(value))

    def set_upper(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        _store(self.up, k, float(value))

    def fix(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        fval = float(value)
        _store(self.lo, k, fval)
        _store(self.up, k, fval)
        _store(self.l, k, fval)

    @property
    def records(self) -> list[dict[str, Any]]:
        lo, up, levels, marginals = map(_normalized, (self.lo, self.up, self.l, self.m))
        dlo, dup = _default_var_bounds(self.var_type)
        return [
            {"key": k, "lower": lo.get(k, dlo), "level": levels.get(k, 0.0),
             "upper": up.get(k, dup), "marginal": marginals.get(k, 0.0)}
            for k in sorted(levels.keys() | marginals.keys() | lo.keys() | up.keys())
        ]

    # Support using scalar Variable directly in expressions (e.g. `z == Sum(...)`, `-z`, `z/2`, `z**2`)
    def __neg__(self) -> PyExpr:
        return -self[()]

    def __pos__(self) -> PyExpr:
        return +self[()]

    def __add__(self, other: Any) -> PyExpr:
        return self[()] + other

    def __radd__(self, other: Any) -> PyExpr:
        return other + self[()]

    def __sub__(self, other: Any) -> PyExpr:
        return self[()] - other

    def __rsub__(self, other: Any) -> PyExpr:
        return other - self[()]

    def __mul__(self, other: Any) -> PyExpr:
        return self[()] * other

    def __rmul__(self, other: Any) -> PyExpr:
        return other * self[()]

    def __truediv__(self, other: Any) -> PyExpr:
        return self[()] / other

    def __rtruediv__(self, other: Any) -> PyExpr:
        return other / self[()]

    def __pow__(self, other: Any) -> PyExpr:
        return self[()] ** other

    def __rpow__(self, other: Any) -> PyExpr:
        return other ** self[()]

    def __le__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return self[()] <= other

    def __ge__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return self[()] >= other

    def __eq__(self, other: Any) -> ConstraintSpec:  # type: ignore[override]
        return self[()] == other


class Equation(_Symbol):
    _definition: Optional[Callable[..., ConstraintSpec]] = None

    def __getstate__(self):
        if self._definition is not None:
            raise ModelError(
                f"Cannot copy or pickle equation {self.name!r} defined by a function. "
                "Use a function that builds the model."
            )
        return vars(self)

    def __init__(
        self,
        container: Container,
        name: str,
        domain: Optional[Sequence[Set]] = None,
        description: str = "",
    ) -> None:
        self.container = container
        self.name = name.lower()
        self.domain = list(domain or [])
        self.description = description
        self._token = object()
        self.instances: dict[tuple[str, ...], ConstraintSpec] = {}
        self.l = _AttributeMap()
        self.m = _AttributeMap()
        container.equations[self.name] = self

    def __setitem__(self, key: Any, spec: ConstraintSpec) -> None:
        if not isinstance(spec, ConstraintSpec):
            raise ModelError("Equation assignment expects a comparison (==, <=, >=)")
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        if self._definition is not None and self.domain:
            raise ModelError("Cannot assign individual rows to an equation defined over its domain")
        self._definition = None
        deps = _indices(key)
        if deps:
            spec = ConstraintSpec(spec.lhs, spec.sense, spec.rhs, list(_flatten(deps)))
        self.instances[k] = spec

    def define(self, spec: Union[ConstraintSpec, Callable[..., ConstraintSpec]]) -> None:
        """Define a scalar comparison, or a function called for each current domain key at every build."""
        if callable(spec):
            self.instances.clear()
            self._definition = spec
        else:
            self[()] = spec

    def _stale(self, reason):
        args = ", ".join(f"k{j+1}" for j in range(sum(_set_dim(d) for d in self.domain)))
        signature = "lambda " + args if args else "lambda"
        raise ModelError(
            f"Equation {self.name!r}: {reason}. Define it again or use {self.name}.define({signature}: ...)."
        )

    def _check(self, key, spec):
        deps = chain(spec.indices or (), spec.lhs._deps or (), spec.rhs._deps or ())
        for kind, name, token, index, old in deps:
            symbol = getattr(self.container, kind + "s").get(name)
            if symbol is None or symbol._token is not token:
                self._stale(f"{kind} {name!r} is missing, replaced or belongs to another container")
            if kind == "set":
                if symbol._snapshot() != old:
                    self._stale(f"set {name!r} changed")
                continue
            if kind == "parameter":
                new = dict.get(_normalized(symbol.records), index)
                if old != new and not (old is None and new == 0):
                    before = 0.0 if old is None else old
                    after = "missing" if new is None else new
                    self._stale(f"parameter {name!r} at {index!r} changed from {before} to {after}. "
                                "Use float(p[k]) to keep a number fixed")
            if symbol.domain:
                self._check_domain(symbol, index)
        if self.domain:
            self._check_domain(self, key)

    def _check_domain(self, symbol, key):
        offset = 0
        for d in symbol.domain:
            end = offset + _set_dim(d)
            if key[offset:end] not in d._members():
                self._stale(f"set {d.name!r} no longer contains {key[offset:end]!r}")
            offset = end

    def _rows(self):
        if self._definition is not None:
            for labels in product(*self.domain):
                key = tuple(k for label in labels for k in _norm_key(label))
                spec = self._definition(*key)
                if not isinstance(spec, ConstraintSpec):
                    raise ModelError(f"Definition of {self.name!r} must return a comparison (==, <=, >=)")
                yield key, spec
        else:
            yield from self.instances.items()


class Model:
    def __init__(
        self,
        container: Container,
        name: str,
        equations: Union[str, Sequence[Equation]] = "all",
        problem: str = "LP",
        sense: str = "MIN",
        objective: Optional[Variable] = None,
        description: str = "",
        options: Optional[dict[str, Any]] = None,
        matches: Optional[Mapping[Equation, Union[Variable, Sequence[Variable]]]] = None,
    ) -> None:
        """``matches`` pairs equations with variables in an MCP: {eq: x}, or {eq: (x, y)} if for each
        instance of eq all but one of the variables are fixed. Matched equations are part of the model."""
        self.container = container
        self.name = name.lower()
        self.equations_spec = equations
        self.matches = {
            eq: (var,) if isinstance(var, Variable) else tuple(var) for eq, var in (matches or {}).items()
        }
        for eq, variables in self.matches.items():
            for var in variables:
                if len(var.domain) != len(eq.domain):
                    raise ModelError(f"The dimensions of the match {eq.name}.{var.name} do not agree")
        self.problem_type = ProblemType(problem.lower())
        self.sense = ObjSense.MIN if sense.lower().startswith("min") else ObjSense.MAX
        self.objective = objective
        self.description = description
        self.options: dict[str, Any] = dict(options or {})
        self.last_result: Optional[SolveResult] = None
        self.last_problem: Optional[OptimizationProblem] = None
        self._col_to_orig_var: list[tuple[Variable, tuple[str, ...]]] = []
        container.models[self.name] = self

    def build_ir(self, options: Optional[dict[str, Any]] = None) -> OptimizationProblem:
        no_objective = self.problem_type in NO_OBJECTIVE_TYPES
        if self.objective is None and not no_objective:
            raise ModelError(f"Model {self.name!r} has no objective variable set")
        if self.objective is not None and no_objective:
            raise ModelError(f"{self.problem_type.value.upper()} model {self.name!r} cannot have an objective variable")
        if self.objective is not None and self.objective.container is not self.container:
            raise ModelError("Objective belongs to another container")
        obj_col = -1 if self.objective is None else self.container._alloc_var_col(self.objective, ())

        eq_objs = (
            list(self.container.equations.values())
            if self.equations_spec == "all"
            else list(self.equations_spec)  # type: ignore[arg-type]
        )
        eq_objs += [eq for eq in self.matches if eq not in eq_objs]
        for eq in eq_objs:
            if eq.container is not self.container:
                raise ModelError(f"Equation {eq.name!r} belongs to another container")

        # Evaluate equation expressions and collect the exact set of referenced variable columns
        raw_eqs: list[tuple[Equation, tuple[str, ...], ConstraintSpec, SymExpr]] = []
        referenced_cols: set[int] = set() if no_objective else {obj_col}
        domains = []
        for eq in eq_objs:
            if eq._definition is not None:
                domains.extend((eq, d, d._snapshot()) for d in eq.domain)
            for key, spec in eq._rows():
                diff = sym_sub(spec.lhs.inner, spec.rhs.inner)
                if isinstance(diff, AffineExpr):
                    diff.prune()
                    referenced_cols.update(diff.coeffs.keys())
                else:
                    assert isinstance(diff, NLNode)
                    referenced_cols.update(diff.referenced_vars())
                raw_eqs.append((eq, key, spec, diff))

        # A later callback may have changed an earlier row or its domain.
        for eq, domain, labels in domains:
            if domain._snapshot() != labels:
                eq._stale(f"set {domain.name!r} changed during the build")
        for eq, key, spec, _ in raw_eqs:
            eq._check(key, spec)

        # Build dense 0..k-1 remapping strictly scoped to variables referenced by this model
        sorted_old_cols = sorted(referenced_cols)
        col_map = {old_col: new_col for new_col, old_col in enumerate(sorted_old_cols)}
        new_obj_col = -1 if no_objective else col_map[obj_col]

        model_vars: list[VariableIR] = []
        col_to_orig_var: list[tuple[Variable, tuple[str, ...]]] = []
        for new_col, old_col in enumerate(sorted_old_cols):
            orig_vir = self.container._col_to_var[old_col]
            vsym = self.container.variables[orig_vir.symbol]
            lo, up = vsym._effective_bounds(orig_vir.indices)
            init = dict.get(_normalized(vsym.l), orig_vir.indices, 0.0)
            orig_vir.lower = lo
            orig_vir.upper = up
            orig_vir.initial = init
            model_vars.append(
                VariableIR(
                    col=new_col,
                    symbol=orig_vir.symbol,
                    indices=orig_vir.indices,
                    var_type=vsym.var_type,
                    lower=lo,
                    upper=up,
                    initial=init,
                    description=vsym.description,
                )
            )
            col_to_orig_var.append((vsym, orig_vir.indices))
        self._col_to_orig_var = col_to_orig_var

        written = {col for _, _, spec, _ in raw_eqs for side in (spec.lhs, spec.rhs) for col in side.exact.referenced_vars()}
        absent = {}  # variables whose coefficients cancelled
        for col in written - col_map.keys():
            var = self.container._col_to_var[col]
            absent[col] = NLAbsent(-1 - col, *self.container.variables[var.symbol]._effective_bounds(var.indices))

        eq_irs: list[EquationIR] = []
        for eq, key, spec, diff in raw_eqs:
            row = len(eq_irs)
            exact = functools.partial(remap_columns, NLBinOp("-", spec.lhs.exact, spec.rhs.exact), col_map, absent)
            if isinstance(diff, AffineExpr):
                rhs_val = 0.0 if diff.const == 0.0 else -diff.const
                remapped_coeffs = {col_map[c]: val for c, val in diff.coeffs.items()}
                eq_irs.append(
                    EquationIR(
                        row=row,
                        symbol=eq.name,
                        indices=key,
                        sense=spec.sense,
                        linear_coeffs=remapped_coeffs,
                        rhs=rhs_val,
                        is_linear=True,
                        description=eq.description,
                        exact=exact,
                    )
                )
            else:
                assert isinstance(diff, NLNode)
                remapped_node = remap_columns(diff, col_map)
                rhs_const = 0.0
                if isinstance(spec.rhs.inner, AffineExpr) and spec.rhs.inner.is_constant():
                    rhs_const = 0.0 if spec.rhs.inner.const == 0.0 else float(spec.rhs.inner.const)
                eq_irs.append(
                    EquationIR(
                        row=row,
                        symbol=eq.name,
                        indices=key,
                        sense=spec.sense,
                        rhs=rhs_const,
                        level_shift=additive_constant(remapped_node, rhs_const),
                        is_linear=False,
                        nl_node=remapped_node,
                        nl_eval=remapped_node.eval_and_grad,
                        description=eq.description,
                        expr_text=f"{spec.lhs.gams_text} {spec.sense.value} {spec.rhs.gams_text}",
                        exact=exact,
                    )
                )

        if self.problem_type == ProblemType.MCP:
            def is_fixed(name: str, key: tuple[str, ...]) -> bool:
                low, up = self.container.variables[name]._effective_bounds(key)
                return low == up

            pairs = {eq.name: [var.name for var in variables] for eq, variables in self.matches.items()}
            eq_irs = match_pairs(self.name, model_vars, eq_irs, pairs, is_fixed)

        var_names = [v.full_name for v in model_vars]
        for eir in eq_irs:
            if eir.is_linear:
                eir.expr_text = format_affine_equation(eir.linear_coeffs, eir.rhs, eir.sense.value, var_names)

        merged_options: dict[str, object] = dict(self.options)
        if options:
            merged_options.update(options)

        prob = OptimizationProblem(
            model_name=self.name,
            problem_type=self.problem_type,
            sense=self.sense,
            objective_var="" if self.objective is None else self.objective.name,
            objective_col=new_obj_col,
            variables=model_vars,
            equations=eq_irs,
            options=merged_options,
        )
        validate_problem(prob)
        return prob

    def solve(
        self,
        solver: Optional[str] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> SolveResult:
        prob = self.build_ir(options=options)
        res = solve_problem(prob, solver_name=solver)
        self.last_problem = prob
        self.last_result = res

        feasible = res.has_feasible_solution
        for v, (vsym, indices) in zip(prob.variables, self._col_to_orig_var):
            _store(vsym.l, indices, res.primal[v.col] if feasible else None)
            _store(vsym.m, indices, res.reduced_costs[v.col] if feasible and v.col < len(res.reduced_costs) else None)
        for eq in prob.equations:
            esym = self.container.equations[eq.symbol]
            level = res.equation_levels[eq.row] - eq.level_shift if feasible and eq.row < len(res.equation_levels) else None
            _store(esym.l, eq.indices, level)
            _store(esym.m, eq.indices, res.duals[eq.row] if feasible and eq.row < len(res.duals) else None)

        return res

    def to_gams(self) -> str:
        """Export this Python-constructed model to standalone .gms GAMS source code."""
        prob = self.build_ir()
        lines: list[str] = [f"$title Generated by OpenGAMSPy: {self.name}", ""]
        if self.container.sets:
            lines.append("Sets")
            for s in self.container.sets.values():
                dom = f"({','.join(d.name for d in s.domain)})" if s.domain else ""
                desc = s.description.replace("'", "")
                if s.records:
                    elems = ", ".join(
                        ".".join(_quote_gams_label(str(x)) for x in r)
                        if isinstance(r, tuple)
                        else _quote_gams_label(str(r))
                        for r in s.records
                    )
                    lines.append(f"   {s.name}{dom}  '{desc}' / {elems} /")
                else:
                    lines.append(f"   {s.name}{dom}  '{desc}'")
            lines.append(";\n")

        # Emit scalar variables matching instantiated IR for exact fidelity
        by_type: dict[VarType, list[VariableIR]] = {}
        for v in prob.variables:
            by_type.setdefault(v.var_type, []).append(v)

        for vtype, vlist in by_type.items():
            kw = "Variables" if vtype == VarType.FREE else f"{vtype.value.capitalize()} Variables"
            lines.append(kw)
            for v in vlist:
                lines.append(f"   {v.lp_name}")
            lines.append(";\n")

        # Emit all effective variable bounds and non-zero initial levels at full precision
        for v in prob.variables:
            lo, up = v.lower, v.upper
            dlo, dup = _default_var_bounds(v.var_type)
            if math.isfinite(lo) and math.isfinite(up) and lo == up:
                lines.append(f"{v.lp_name}.fx = {_fmt_gams_float(lo)};")
            else:
                if math.isfinite(lo):
                    if lo != dlo:
                        lines.append(f"{v.lp_name}.lo = {_fmt_gams_float(lo)};")
                elif math.isfinite(dlo):
                    lines.append(f"{v.lp_name}.lo = -inf;")

                if math.isfinite(up):
                    if up != dup:
                        lines.append(f"{v.lp_name}.up = {_fmt_gams_float(up)};")
                elif math.isfinite(dup):
                    lines.append(f"{v.lp_name}.up = +inf;")

            if v.initial != 0.0:
                lines.append(f"{v.lp_name}.l = {_fmt_gams_float(v.initial)};")

        lines.append("\nEquations")
        for eq in prob.equations:
            lines.append(f"   {eq.lp_name}")
        lines.append(";\n")

        lp_var_names = [v.lp_name for v in prob.variables]
        for eq in prob.equations:
            if eq.is_linear:
                txt = format_affine_equation(
                    eq.linear_coeffs,
                    eq.rhs,
                    eq.sense.value,
                    lp_var_names,
                    max_terms=10000,
                    full_precision=True,
                )
                lines.append(f"{eq.lp_name}..  {txt} ;")
            elif eq.nl_node is not None:
                nl_txt = eq.nl_node.to_gams_str(lp_var_names)
                lines.append(f"{eq.lp_name}..  {nl_txt} {eq.sense.value} 0 ;")
            else:
                lines.append(f"{eq.lp_name}..  {eq.expr_text} ;")

        rows = ", ".join(
            eq.lp_name + (f".{prob.variables[eq.pair_col].lp_name}" if eq.pair_col >= 0 else "") for eq in prob.equations)
        lines.append(f"\nModel {self.name} / {rows if self.matches else 'all'} / ;")
        goal = f" {self.sense.value} {prob.variables[prob.objective_col].lp_name}" if self.objective is not None else ""
        lines.append(f"Solve {self.name} using {self.problem_type.value.upper()}{goal} ;")
        return "\n".join(lines) + "\n"
