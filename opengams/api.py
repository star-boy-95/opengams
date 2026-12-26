"""OpenGAMSPy — Pythonic algebraic modeling API inspired by GAMSPy.

Allows building LP, MIP, and NLP optimization models natively in Python with
operator overloading, indexed sets/parameters/variables/equations, solver
independence, and direct export to .gms GAMS source code.
"""

from __future__ import annotations

import functools
import math
import sys
import warnings
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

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
    NLNode,
    NLUnaryOp,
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


class PyExpr:
    """Operator-overloaded symbolic expression for OpenGAMSPy."""

    def __init__(self, inner: SymExpr, gams_text: str = "", exact: Optional[NLNode] = None) -> None:
        self.inner = inner
        self.gams_text = gams_text
        self.exact = exact or _to_nl(inner)  # all operations as written, where ``inner`` folds constants

    @staticmethod
    def wrap(val: Any) -> PyExpr:
        if isinstance(val, PyExpr):
            return val
        if isinstance(val, (int, float)):
            return PyExpr(sym_const(float(val)), _fmt_gams_float(float(val)))
        if isinstance(val, Variable) and not val.domain:
            return val[()]
        if isinstance(val, Parameter) and not val.domain:
            return PyExpr(sym_const(val[()]), val.name)
        raise TypeError(f"Unsupported operand type in OpenGAMSPy expression: {type(val).__name__}")

    def __neg__(self) -> PyExpr:
        return PyExpr(sym_neg(self.inner), f"-({self.gams_text})", NLUnaryOp("-", self.exact))

    def __pos__(self) -> PyExpr:
        return self

    def __add__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(
            sym_add(self.inner, o.inner), f"({self.gams_text} + {o.gams_text})", NLBinOp("+", self.exact, o.exact))

    def __radd__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__add__(self)

    def __sub__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(
            sym_sub(self.inner, o.inner), f"({self.gams_text} - {o.gams_text})", NLBinOp("-", self.exact, o.exact))

    def __rsub__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__sub__(self)

    def __mul__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(
            sym_mul(self.inner, o.inner), f"({self.gams_text} * {o.gams_text})", NLBinOp("*", self.exact, o.exact))

    def __rmul__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__mul__(self)

    def __truediv__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(
            sym_div(self.inner, o.inner), f"({self.gams_text} / {o.gams_text})", NLBinOp("/", self.exact, o.exact))

    def __rtruediv__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__truediv__(self)

    def __pow__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(
            sym_pow(self.inner, o.inner), f"({self.gams_text} ** {o.gams_text})", NLBinOp("**", self.exact, o.exact))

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
    # The data read for it: ((parameter, key), value) and ((set, None), elements). Tuples, which the
    # garbage collector stops looking at, as large models have many
    reads: tuple[tuple[tuple[str, Any], Any], ...] = field(default=(), repr=False, compare=False)

    def __bool__(self) -> bool:
        raise TypeError(
            "Chained comparisons like '2 <= x <= 5' are not supported; define two separate constraints instead."
        )


def Sum(iterable: Iterable[Any]) -> PyExpr:
    """Sum an iterable of OpenGAMSPy expressions (e.g. `Sum(c[i,j]*x[i,j] for i in I for j in J)`)."""
    terms = [PyExpr.wrap(item) for item in iterable]
    if len(terms) < 2:
        return terms[0] if terms else PyExpr(sym_const(0.0), "0")
    # As the chain t0 + t1 + ... gives it, without copying the partial sums
    total = terms[0].inner
    if isinstance(total, AffineExpr):
        total = total.copy()
    exact = terms[0].exact
    for term in terms[1:]:
        exact = NLBinOp("+", exact, term.exact)
        inner = term.inner
        if isinstance(total, AffineExpr) and isinstance(inner, AffineExpr):
            total.const += inner.const
            for col, c in inner.coeffs.items():
                total.coeffs[col] = total.coeffs.get(col, 0.0) + c
                if total.coeffs[col] == 0.0:
                    del total.coeffs[col]  # a variable that comes back goes to the end
        else:
            total = sym_add(total.prune() if isinstance(total, AffineExpr) else total, inner)
    text = "(" * (len(terms) - 1) + terms[0].gams_text + "".join(f" + {t.gams_text})" for t in terms[1:])
    return PyExpr(total.prune() if isinstance(total, AffineExpr) else total, text, exact)


def exp(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("exp", p.inner), f"exp({p.gams_text})", NLUnaryOp("exp", p.exact))


def log(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("log", p.inner), f"log({p.gams_text})", NLUnaryOp("log", p.exact))


def sqrt(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqrt", p.inner), f"sqrt({p.gams_text})", NLUnaryOp("sqrt", p.exact))


def sqr(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqr", p.inner), f"sqr({p.gams_text})", NLUnaryOp("sqr", p.exact))


# ---------------------------------------------------------------------------
# Modeling Container & Symbols
# ---------------------------------------------------------------------------


def _norm_key(key: Any) -> tuple[str, ...]:
    if key is None or key == ():
        return ()
    if isinstance(key, tuple):
        return tuple(str(k).lower() for k in key)
    return (str(key).lower(),)


class _KeyedValues(dict):
    """Values by key, where ``x.up["NY"]`` and ``x.up[("ny",)]`` are one entry, so that the last one written counts."""

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(_norm_key(key))

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(_norm_key(key), value)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(_norm_key(key))

    def __contains__(self, key: Any) -> bool:
        return super().__contains__(_norm_key(key))

    def get(self, key: Any, default: Any = None) -> Any:
        return super().get(_norm_key(key), default)

    def pop(self, key: Any, *default: Any) -> Any:
        return super().pop(_norm_key(key), *default)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        return super().setdefault(_norm_key(key), default)

    def update(self, other: Any = (), /, **named: Any) -> None:
        for key, value in dict(other, **named).items():
            self[key] = value

    def __ior__(self, other: Any) -> Any:
        self.update(other)
        return self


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
        if d.records:
            members = {r if isinstance(r, tuple) else (r,) for r in d.records}
            if sub_key not in members:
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
        # Data read since the last equation was defined or model built, each with the first value seen since it was set
        self._reads: dict[tuple[str, Any], Any] = {}

    def _alloc_var_col(self, var: Variable, key: tuple[str, ...]) -> int:
        vk = (var.name, key)
        if vk in self._var_key_to_col:
            return self._var_key_to_col[vk]
        col = self._col_counter
        self._col_counter += 1
        lo, up = var._effective_bounds(key)
        vir = VariableIR(
            col=col,
            symbol=var.name,
            indices=key,
            var_type=var.var_type,
            lower=lo,
            upper=up,
            initial=var._initial_level(key),
            description=var.description,
        )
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


class Set:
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
        self.records: list[Union[str, tuple[str, ...]]] = [
            tuple(str(x).lower() for x in r) if isinstance(r, (tuple, list)) else str(r).lower()
            for r in (records or [])
        ]
        container.sets[self.name] = self

    def __iter__(self):
        if (self.name, None) not in self.container._reads:
            self.container._reads[self.name, None] = tuple(self.records)
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)

    def __repr__(self) -> str:
        return f"Set({self.name!r}, {self.records!r})"


class Parameter:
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
        self.records: dict[tuple[str, ...], float] = {}
        if records is not None:
            if not self.domain and isinstance(records, (int, float)):
                self.records[()] = float(records)
            elif isinstance(records, dict):
                for k, v in records.items():
                    nk = _norm_key(k)
                    _validate_domain_key(self.name, self.domain, nk)
                    self.records[nk] = float(v)
        container.parameters[self.name] = self

    def __getitem__(self, key: Any) -> float:
        nk = _norm_key(key)
        _validate_domain_key(self.name, self.domain, nk)
        value = self.records.get(nk, 0.0)
        self.container._reads.setdefault((self.name, nk), value)
        return value

    def __setitem__(self, key: Any, value: float) -> None:
        nk = _norm_key(key)
        _validate_domain_key(self.name, self.domain, nk)
        self.records[nk] = float(value)
        # Read before this, as in p["a"] = 2 * p["a"]: for the data, not for the next equation
        self.container._reads.pop((self.name, nk), None)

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


class Variable:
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
        self.lo: dict[tuple[str, ...], float] = _KeyedValues()
        self.up: dict[tuple[str, ...], float] = _KeyedValues()
        self.l: dict[tuple[str, ...], float] = _KeyedValues()
        self.m: dict[tuple[str, ...], float] = _KeyedValues()
        container.variables[self.name] = self

    @staticmethod
    def _lookup_attr(mapping: dict[Any, float], key: tuple[str, ...]) -> Optional[float]:
        if key in mapping:
            return float(mapping[key])
        if len(key) == 1 and key[0] in mapping:
            return float(mapping[key[0]])
        for mk, mv in mapping.items():
            if _norm_key(mk) == key:
                return float(mv)
        return None

    def _initial_level(self, key: tuple[str, ...]) -> float:
        val = self._lookup_attr(self.l, key)
        return val if val is not None else 0.0

    def _effective_bounds(self, key: tuple[str, ...]) -> tuple[float, float]:
        dlo, dup = _default_var_bounds(self.var_type)
        lo = self._lookup_attr(self.lo, key)
        up = self._lookup_attr(self.up, key)
        lo_val = dlo if lo is None else lo
        up_val = dup if up is None else up
        return (lo_val, up_val)

    def __getitem__(self, key: Any) -> PyExpr:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        col = self.container._alloc_var_col(self, k)
        idx_str = f"({','.join(k)})" if k else ""
        return PyExpr(sym_var(col), f"{self.name}{idx_str}")

    def set_lower(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        self.lo[k] = float(value)
        self._sync_bounds(k)

    def set_upper(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        self.up[k] = float(value)
        self._sync_bounds(k)

    def fix(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        fval = float(value)
        self.lo[k] = fval
        self.up[k] = fval
        self.l[k] = fval
        self._sync_bounds(k)

    def _sync_bounds(self, k: tuple[str, ...]) -> None:
        vk = (self.name, k)
        if vk in self.container._var_key_to_col:
            col = self.container._var_key_to_col[vk]
            lo, up = self._effective_bounds(k)
            self.container._col_to_var[col].lower = lo
            self.container._col_to_var[col].upper = up
            self.container._col_to_var[col].initial = self._initial_level(k)

    @property
    def records(self) -> list[dict[str, Any]]:
        out = []
        keys = sorted(
            {_norm_key(k) for k in self.l}
            | {_norm_key(k) for k in self.m}
            | {_norm_key(k) for k in self.lo}
            | {_norm_key(k) for k in self.up}
        )
        for k in keys:
            lo, up = self._effective_bounds(k)
            lvl = self._lookup_attr(self.l, k)
            mrg = self._lookup_attr(self.m, k)
            out.append({
                "key": k,
                "lower": lo,
                "level": lvl if lvl is not None else 0.0,
                "upper": up,
                "marginal": mrg if mrg is not None else 0.0,
            })
        return out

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


class Equation:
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
        self.instances: dict[tuple[str, ...], ConstraintSpec] = {}
        self.l: dict[tuple[str, ...], float] = {}
        self.m: dict[tuple[str, ...], float] = {}
        container.equations[self.name] = self

    def __setitem__(self, key: Any, spec: ConstraintSpec) -> None:
        if not isinstance(spec, ConstraintSpec):
            raise ModelError("Equation assignment expects a comparison (==, <=, >=)")
        k = _norm_key(key)
        _validate_domain_key(self.name, self.domain, k)
        spec.reads = tuple((self.container._reads | dict(spec.reads)).items())
        self.container._reads = {}
        self.instances[k] = spec

    def define(self, spec: ConstraintSpec) -> None:
        """Define a scalar (unindexed) equation."""
        self[()] = spec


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

    def _warn_of_changed_data(self, equations: Sequence[Equation]) -> None:
        """Equations hold the numbers of their definition: tell once per symbol if its data differ now."""
        self.container._reads = {}  # read since the last definition, so part of no equation
        told: set[tuple[str, bool]] = set()
        for eq in equations:
            for spec in eq.instances.values():
                for (name, key), value in spec.reads:
                    symbol: Any = (eq.container.sets if key is None else eq.container.parameters).get(name)
                    if symbol is None or (name, key is None) in told:
                        continue
                    now = tuple(symbol.records) if key is None else symbol.records.get(key, 0.0)
                    if now is value or now == value:
                        continue
                    told.add((name, key is None))
                    what = f"The elements of set {name!r} changed" if key is None else (
                        f"{name}{list(key) if key else ''} changed from {value} to {now}")
                    frame = sys._getframe(2)  # build_ir, called directly or by a method of this module
                    warnings.warn(
                        f"{what} after being read for equation {eq.name!r}. An equation keeps the numbers it was defined "
                        "with: if it was built from the old data, it still uses them; define it again.",
                        stacklevel=4 if frame.f_globals is globals() else 3)

    def build_ir(self, options: Optional[dict[str, Any]] = None) -> OptimizationProblem:
        no_objective = self.problem_type in NO_OBJECTIVE_TYPES
        if self.objective is None and not no_objective:
            raise ModelError(f"Model {self.name!r} has no objective variable set")
        if self.objective is not None and no_objective:
            raise ModelError(f"{self.problem_type.value.upper()} model {self.name!r} cannot have an objective variable")
        obj_col = -1 if self.objective is None else self.container._alloc_var_col(self.objective, ())

        eq_objs = (
            list(self.container.equations.values())
            if self.equations_spec == "all"
            else list(self.equations_spec)  # type: ignore[arg-type]
        )
        eq_objs += [eq for eq in self.matches if eq not in eq_objs]
        self._warn_of_changed_data(eq_objs)

        # Evaluate equation expressions and collect the exact set of referenced variable columns
        raw_eqs: list[tuple[Equation, tuple[str, ...], ConstraintSpec, SymExpr]] = []
        referenced_cols: set[int] = set() if no_objective else {obj_col}
        for eq in eq_objs:
            for key, spec in eq.instances.items():
                diff = sym_sub(spec.lhs.inner, spec.rhs.inner)
                if isinstance(diff, AffineExpr):
                    diff.prune()
                    referenced_cols.update(diff.coeffs.keys())
                else:
                    assert isinstance(diff, NLNode)
                    referenced_cols.update(diff.referenced_vars())
                raw_eqs.append((eq, key, spec, diff))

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
            init = vsym._initial_level(orig_vir.indices)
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

        def original(spec: ConstraintSpec) -> NLNode:
            return remap_columns(NLBinOp("-", spec.lhs.exact, spec.rhs.exact), col_map, absent)

        eq_irs: list[EquationIR] = []
        for eq, key, spec, diff in raw_eqs:
            row = len(eq_irs)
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
                        exact=functools.partial(original, spec),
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
                        nl_eval=lambda xv, n=remapped_node: n.eval_and_grad(xv),
                        description=eq.description,
                        expr_text=f"{spec.lhs.gams_text} {spec.sense.value} {spec.rhs.gams_text}",
                        exact=functools.partial(original, spec),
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

        if not res.has_feasible_solution:
            for vsym, indices in self._col_to_orig_var:
                vsym.l.pop(indices, None)
                vsym.m.pop(indices, None)
            for eq in prob.equations:
                esym = self.container.equations[eq.symbol]
                esym.l.pop(eq.indices, None)
                esym.m.pop(eq.indices, None)
            return res

        for v, (vsym, indices) in zip(prob.variables, self._col_to_orig_var):
            vsym.l[indices] = res.primal[v.col]
            if v.col < len(res.reduced_costs):
                vsym.m[indices] = res.reduced_costs[v.col]
            else:
                vsym.m.pop(indices, None)

        for eq in prob.equations:
            esym = self.container.equations[eq.symbol]
            if eq.row < len(res.equation_levels):
                esym.l[eq.indices] = res.equation_levels[eq.row] - eq.level_shift
            else:
                esym.l.pop(eq.indices, None)
            if eq.row < len(res.duals):
                esym.m[eq.indices] = res.duals[eq.row]
            else:
                esym.m.pop(eq.indices, None)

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
