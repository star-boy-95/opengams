"""OpenGAMSPy — Pythonic algebraic modeling API inspired by GAMSPy.

Allows building LP, MIP, and NLP optimization models natively in Python with
operator overloading, indexed sets/parameters/variables/equations, solver
independence, and direct export to .gms GAMS source code.
"""

from __future__ import annotations

import functools
import math
import re
from collections.abc import MutableMapping
from dataclasses import dataclass
from itertools import product
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from opengams.errors import EvaluationError, ModelError, OpenGAMSError
from opengams.gdx.model import fold_label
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
    export_names,
    match_pairs,
    quoted_label,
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
from opengams.lang.context import ExecutionContext
from opengams.lang.session import Runtime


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
            v = val.records.get((), 0.0)
            return PyExpr(sym_const(v), val.name)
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

    def __bool__(self) -> bool:
        raise TypeError(
            "Chained comparisons like '2 <= x <= 5' are not supported; define two separate constraints instead."
        )


def Sum(iterable: Iterable[Any]) -> PyExpr:
    """Sum an iterable of OpenGAMSPy expressions (e.g. `Sum(c[i,j]*x[i,j] for i in I for j in J)`)."""
    terms = map(PyExpr.wrap, iterable)
    first = next(terms, None)
    if first is None:
        return PyExpr(sym_const(0.0), "0")
    # As the chain t0 + t1 + ... gives it, without copying the partial sums
    total = first.inner
    if isinstance(total, AffineExpr):
        total = total.copy()
    exact = first.exact
    text = [first.gams_text]
    for term in terms:
        text.append(f" + {term.gams_text})")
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
    if len(text) == 1:
        return first
    expression = "(" * (len(text) - 1) + "".join(text)
    return PyExpr(total.prune() if isinstance(total, AffineExpr) else total, expression, exact)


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
    if key is None:
        return ()
    if isinstance(key, (tuple, list)):
        return tuple(fold_label(str(k)) for k in key)
    return (fold_label(str(key)),)


_PLAIN_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+-]*")  # needs no quotes ("Labels" in UG_GAMSPrograms)


def _quote_gams_label(label: str) -> str:
    """Quote GAMS set element labels containing special characters cleanly for .gms export."""
    if not _PLAIN_LABEL.fullmatch(label) or label.lower() == "set":  # set.s are the elements of s
        if "'" in label and '"' not in label:
            return f'"{label}"'
        escaped = label.replace("'", "''")
        return f"'{escaped}'"
    return label


# "Reserved Words" in UG_GAMSPrograms; those of our own parser are RESERVED_WORDS
_GAMS_RESERVED = re.compile(
    "(?:abort|acronyms?|alias|all|and|binary|break|card|continue|diag|display|do|else|elseif|end(?:for|if|loop|while)|eps|equations?"
    "|execute(?:_.*)?|files?|for|free|functions?|gdxload|if|inf|integer|logic|loop|models?|na|negative|nonnegative|no|not|options?"
    "|ord?|parameters?|positive|procedures?|prod|put|put_utilit(?:y|ies)|put(?:clear|close|fmcl|hd|header|page|title|tl)|repeat"
    "|sameas|sand|scalars?|semicont|semiint|sets?|singleton|smax|smin|solve|sor|sos[12]|sum|system|tables?|then|undf|until"
    r"|variables?|while|xor|yes)\Z", re.IGNORECASE)


def _gams_identifier(name: str) -> str:
    """The name itself where GAMS allows it, else an identifier close to it."""
    from opengams.lang.parser import RESERVED_WORDS

    if not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,62}", name):
        name = re.sub("[^A-Za-z0-9]+", "_", name).strip("_")[:50]
        name = name if name[:1].isalpha() else f"n{name}"
    return f"{name[:62]}_" if _GAMS_RESERVED.match(name) or name.lower() in RESERVED_WORDS else name


def _wrapped(statement: str) -> list[str]:
    """The lines of a statement. GAMS reads up to 80,000 characters a line ("GAMS Programs" in the User's Guide)."""
    lines = [""]
    if len(statement) <= 80_000:
        return [statement]
    for word in re.findall(r"""(?:'[^']*'|"[^"]*"|[^ '"])+""", statement):
        if len(lines[-1]) + len(word) > 78:
            lines.append("   ")
        lines[-1] += f" {word}" if lines[-1] else word
    return lines


def _in_range(text: str) -> str:
    """The text with numbers that GAMS reads: it takes 1e300 and more for special values and does not read 1e-275 and less."""
    def number(match: re.Match[str]) -> str:
        if match[1] is None or 1e-275 < float(match[1]) < 1e300:
            return match[0]
        if float(match[1]) < 1:
            return "0.0"
        raise ModelError(f"The model cannot be written as GAMS source: {match[1]} is too large, numbers must be smaller than 1e300")

    return re.sub(r"""'[^']*'|"[^"]*"|(?<![\w.])(\d[\d.]*e[+-]\d{3})""", number, text)


def _stays(text: str) -> bool:
    """Whether the preprocessor leaves the text alone: it replaces known %names% and runs embedded code, also between quotes."""
    if "%" not in text and "embeddedcode" not in text.lower():
        return True
    from opengams.lang.preprocessor import preprocess_gams

    line = f"x {text}"
    try:
        return preprocess_gams(line).text == line
    except OpenGAMSError:
        return False


def _are_gams_labels(labels: set[str]) -> bool:
    """Whether GAMS allows all of them, tells them apart and reads them as they are."""
    return len({fold_label(label.rstrip()) for label in labels}) == len(labels) and not any(
        len(label) > 63 or not label.strip() or "'" in label and '"' in label or not label.isprintable()
        or not _stays(label) for label in labels
    )


def _gams_text(text: str) -> str:
    """One line of explanatory text that is read as it is."""
    text = " ".join(text.split())
    if _stays(text):
        return text
    from opengams.lang.preprocessor import _CODE_BLOCK, _VARIABLE

    text = _VARIABLE.sub(lambda match: match[0].replace("%", "% "), text)
    return _CODE_BLOCK.sub(lambda match: match[0].replace(":", " "), text)


def _gams_names(prob: OptimizationProblem, taken: Iterable[str], flat: bool) -> tuple[list[str], list[str], list[str]]:
    """Names of the variables and the equations in the exported program, and the table of changed names.

    Variables keep their labels, as in x('seattle'). GAMS cannot define an equation for one label, so equations
    become scalar ones; so do variables with ``flat``, because matches cannot name a label either, and variables with
    more than 20 indices or labels that GAMS does not allow or takes for one: it ignores the case and the blanks at the end.
    """
    if flat or any(len(v.indices) > 20 for v in prob.variables) or not _are_gams_labels({label for v in prob.variables for label in v.indices}):
        names, table = export_names([v.full_name for v in prob.variables], _gams_identifier, taken, limit=63)
        symbols = names
    else:
        wanted = list(dict.fromkeys(v.symbol for v in prob.variables))
        symbols, table = export_names(wanted, _gams_identifier, taken, limit=63)
        symbol = dict(zip(wanted, symbols))
        names = [symbol[v.symbol] + (f"({','.join(map(quoted_label, v.indices))})" if v.indices else "") for v in prob.variables]
    rows, changed = export_names([eq.full_name for eq in prob.equations], _gams_identifier, [*taken, *symbols], limit=63)
    return names, rows, table + changed


def _set_dim(s: Set) -> int:
    if s.records:
        first = s.records[0]
        return len(first) if isinstance(first, (tuple, list)) else 1
    if s.domain:
        return sum(_set_dim(d) for d in s.domain)
    return 1


def _set_domain(s: Set, names: Mapping[str, str]) -> list[str]:
    """Names of the domain sets of ``s``, and "*" for those without a name or without one of the elements of ``s``."""
    out: list[str] = []
    for d in s.domain:
        start, dim = len(out), _set_dim(d)
        members = {_norm_key(r) for r in d.records}
        fits = d.name in names and all(_norm_key(r)[start : start + dim] in members for r in s.records)
        out += [names[d.name]] + [""] * (dim - 1) if fits else ["*"] * dim
    return [name for name in out if name]


def _domain_key(symbol_name: str, domain: list[Set], raw: Any) -> tuple[str, ...]:
    """Normalize an index and check it against the current set records."""
    key = _norm_key(raw)
    if not domain:
        if key != ():
            raise EvaluationError(f"Scalar symbol {symbol_name!r} cannot be indexed with {key!r}")
        return key
    # In a loop the label usually comes directly from the set.
    # Python equates True, 1 and 1.0, but their GAMS labels differ.
    strings = isinstance(raw, str) or (isinstance(raw, tuple) and all(isinstance(k, str) for k in raw))
    if strings and len(domain) == 1 and len(key) == _set_dim(domain[0]) and raw in domain[0].records:
        return key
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
        if not d.records:
            continue
        label = sub_key if dim > 1 else sub_key[0]
        if label not in d.records and not any(_norm_key(r) == sub_key for r in d.records):
            raise EvaluationError(
                f"Index {label!r} is not a member of domain set {d.name!r} for symbol {symbol_name!r}"
            )
    return key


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
        rt = Runtime(forced_solver=solver, param_overrides=param_overrides)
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
            tuple(fold_label(str(x)) for x in r) if isinstance(r, (tuple, list)) else fold_label(str(r))
            for r in (records or [])
        ]
        container.sets[self.name] = self

    def __iter__(self):
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)

    def __repr__(self) -> str:
        return f"Set({self.name!r}, {self.records!r})"


class _AttributeMap(dict):
    """Store one entry per GAMS key, including on bulk updates and unions."""

    def __init__(self, *args, **kwargs):
        if args or kwargs:
            self.update(*args, **kwargs)

    def __getitem__(self, key):
        return dict.__getitem__(self, _norm_key(key))

    def __setitem__(self, key, value):
        dict.__setitem__(self, _norm_key(key), value)

    def __delitem__(self, key):
        dict.__delitem__(self, _norm_key(key))

    def __contains__(self, key):
        return dict.__contains__(self, _norm_key(key))

    # Apply each write in order, even when several spellings refer to one key.
    update = MutableMapping.update

    def get(self, key, default=None):
        return dict.get(self, _norm_key(key), default)

    def setdefault(self, key, default=None):
        return dict.setdefault(self, _norm_key(key), default)

    def pop(self, key, *default):
        return dict.pop(self, _norm_key(key), *default)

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
        self.records: dict[tuple[str, ...], float] = _AttributeMap()
        if records is not None:
            if not self.domain and isinstance(records, (int, float)):
                self.records[()] = float(records)
            elif isinstance(records, dict):
                for k, v in records.items():
                    nk = _domain_key(self.name, self.domain, k)
                    self.records[nk] = float(v)
        container.parameters[self.name] = self

    def __getitem__(self, key: Any) -> float:
        nk = _domain_key(self.name, self.domain, key)
        return self.records.get(nk, 0.0)

    def __setitem__(self, key: Any, value: float) -> None:
        nk = _domain_key(self.name, self.domain, key)
        self.records[nk] = float(value)

    def _as_scalar_expr(self) -> PyExpr:
        if self.domain:
            raise TypeError(f"Indexed parameter {self.name!r} must be indexed before arithmetic operations")
        return PyExpr.wrap(self)

    def __float__(self) -> float:
        if self.domain:
            raise TypeError(f"Cannot convert indexed parameter {self.name!r} to float")
        return float(self.records.get((), 0.0))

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
        self.lo: dict[tuple[str, ...], float] = _AttributeMap()
        self.up: dict[tuple[str, ...], float] = _AttributeMap()
        self.l: dict[tuple[str, ...], float] = _AttributeMap()
        self.m: dict[tuple[str, ...], float] = _AttributeMap()
        container.variables[self.name] = self

    @staticmethod
    def _lookup_attr(mapping: dict[Any, float], key: tuple[str, ...]) -> Optional[float]:
        if key in mapping:
            return float(mapping[key])
        if isinstance(mapping, _AttributeMap):
            return None  # The canonical key is the only possible spelling.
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
        k = _domain_key(self.name, self.domain, key)
        col = self.container._alloc_var_col(self, k)
        idx_str = f"({','.join(k)})" if k else ""
        return PyExpr(sym_var(col), f"{self.name}{idx_str}")

    def set_lower(self, key: Any, value: float) -> None:
        k = _domain_key(self.name, self.domain, key)
        self.lo[k] = float(value)
        self._sync_bounds(k)

    def set_upper(self, key: Any, value: float) -> None:
        k = _domain_key(self.name, self.domain, key)
        self.up[k] = float(value)
        self._sync_bounds(k)

    def fix(self, key: Any, value: float) -> None:
        k = _domain_key(self.name, self.domain, key)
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
        self.instances: dict[tuple[str, ...], ConstraintSpec] = {}
        self.l: dict[tuple[str, ...], float] = _AttributeMap()
        self.m: dict[tuple[str, ...], float] = _AttributeMap()
        container.equations[self.name] = self

    def __setitem__(self, key: Any, spec: ConstraintSpec) -> None:
        if not isinstance(spec, ConstraintSpec):
            raise ModelError("Equation assignment expects a comparison (==, <=, >=)")
        k = _domain_key(self.name, self.domain, key)
        if self._definition is not None and self.domain:
            raise ModelError("Cannot assign individual rows to an equation defined over its domain")
        self._definition = None
        self.instances[k] = spec

    def define(self, spec: Union[ConstraintSpec, Callable[..., ConstraintSpec]]) -> None:
        """Define a scalar comparison, or a function called for each current domain key at every build."""
        if callable(spec):
            self.instances.clear()
            self._definition = spec
        else:
            self[()] = spec

    def _rows(self):
        if self._definition is None:
            yield from self.instances.items()
            return
        seen = set()
        for labels in product(*self.domain):
            args = tuple(k for label in labels for k in (label if isinstance(label, (tuple, list)) else (label,)))
            key = _norm_key(args)
            if key in seen:
                raise ModelError(f"Equation {self.name!r} produces duplicate rows for key {key!r}")
            seen.add(key)
            spec = self._definition(*args)
            if not isinstance(spec, ConstraintSpec):
                raise ModelError(f"Definition of {self.name!r} must return a comparison (==, <=, >=)")
            yield key, spec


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
        container.models[self.name] = self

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

        # Evaluate equation expressions and collect the exact set of referenced variable columns
        raw_eqs: list[tuple[Equation, tuple[str, ...], ConstraintSpec, SymExpr]] = []
        referenced_cols: set[int] = set() if no_objective else {obj_col}
        for eq in eq_objs:
            for key, spec in eq._rows():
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
                    ).finish()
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
                        level_shift=additive_constant(remapped_node, rhs_const, scaled=True),
                        is_linear=False,
                        nl_node=remapped_node,
                        nl_eval=remapped_node.eval_and_grad,
                        description=eq.description,
                        expr_text=f"{spec.lhs.gams_text} {spec.sense.value} {spec.rhs.gams_text}",
                        exact=exact,
                    ).finish()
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
        if self.problem_type == ProblemType.MCP:
            labels = (i for s in self.container.sets.values() for key in s for i in _norm_key(key))
            prob.order_mcp_columns(self.container.variables, labels)
        validate_problem(prob)
        return prob

    def solve(
        self,
        solver: Optional[str] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> SolveResult:
        prob = self.build_ir(options=options)
        from opengams import _backend

        res = _backend.solve(prob, solver)
        if res is None:
            from opengams.solvers.registry import DEFAULT_REGISTRY

            res = DEFAULT_REGISTRY.solve(prob, solver_name=solver)
        self.last_problem = prob
        self.last_result = res

        if not res.has_feasible_solution:
            for v in prob.variables:
                vsym, indices = self.container.variables[v.symbol], v.indices
                vsym.l.pop(indices, None)
                vsym.m.pop(indices, None)
            for eq in prob.equations:
                esym = self.container.equations[eq.symbol]
                esym.l.pop(eq.indices, None)
                esym.m.pop(eq.indices, None)
            return res

        for v in prob.variables:
            vsym, indices = self.container.variables[v.symbol], v.indices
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
        lines: list[str] = [f"$title Generated by OpenGAMSPy: {_gams_text(self.name)}", ""]
        # GAMS has one name space for all symbols
        symbols, changed_symbols = export_names([*self.container.sets, self.name], _gams_identifier, limit=63)
        *_, model = symbols
        set_names = dict(zip(self.container.sets, symbols))
        if self.container.sets:
            unreadable = {s.name for s in self.container.sets.values() if _set_dim(s) > 20 or not _are_gams_labels({
                str(x) for r in s.records for x in (r if isinstance(r, (tuple, list)) else (r,))})}
            if unreadable:
                names = ", ".join(set_names[name] for name in self.container.sets if name in unreadable)
                lines.append(f"* Without elements, because some cannot be read: {names}. The model does not use them.")
            lines.append("Sets")
            readable = {name: short for name, short in set_names.items() if name not in unreadable}
            for s in self.container.sets.values():
                dom = ",".join(_set_domain(s, readable)) if _set_dim(s) <= 20 else ""
                dom = f"({dom})" if dom else ""
                desc = _gams_text(s.description.replace("'", ""))
                if s.records and s.name not in unreadable:
                    elems = ", ".join(dict.fromkeys(  # each element once
                        ".".join(_quote_gams_label(str(x)) for x in r)
                        if isinstance(r, (tuple, list))
                        else _quote_gams_label(str(r))
                        for r in s.records
                    ))
                    lines += _wrapped(f"   {set_names[s.name]}{dom}  '{desc}' / {elems} /")
                else:
                    lines.append(f"   {set_names[s.name]}{dom}  '{desc}'")
            lines.append(";\n")

        names, rows, changed = _gams_names(prob, symbols, bool(self.matches))
        if changed := changed_symbols + changed:
            lines += ["* Changed names:", *(f"* {line}" for line in changed), ""]

        # Emit all variables matching instantiated IR for exact fidelity
        by_type: dict[VarType, list[VariableIR]] = {}
        for v in prob.variables:
            by_type.setdefault(v.var_type, []).append(v)

        for vtype, vlist in by_type.items():
            kw = "Variables" if vtype == VarType.FREE else f"{vtype.value.capitalize()} Variables"
            lines.append(kw)
            declared = {names[v.col].split("(")[0]: v.indices if "(" in names[v.col] else () for v in vlist}
            for name, labels in declared.items():
                lines.append(f"   {name}({','.join('*' * len(labels))})" if labels else f"   {name}")
            lines.append(";\n")

        # Emit all effective variable bounds and non-zero initial levels at full precision
        for v in prob.variables:
            lo = v.lower if v.lower > -1e300 else -math.inf
            up = v.upper if v.upper < 1e300 else math.inf
            symbol, bracket, rest = names[v.col].partition("(")
            labels = bracket + rest
            dlo, dup = _default_var_bounds(v.var_type)
            if math.isfinite(lo) and math.isfinite(up) and lo == up:
                lines.append(f"{symbol}.fx{labels} = {_in_range(_fmt_gams_float(lo))};")
            else:
                if math.isfinite(lo):
                    if lo != dlo:
                        lines.append(f"{symbol}.lo{labels} = {_in_range(_fmt_gams_float(lo))};")
                elif math.isfinite(dlo):
                    lines.append(f"{symbol}.lo{labels} = -inf;")

                if math.isfinite(up):
                    if up != dup:
                        lines.append(f"{symbol}.up{labels} = {_in_range(_fmt_gams_float(up))};")
                elif math.isfinite(dup):
                    lines.append(f"{symbol}.up{labels} = +inf;")

            if v.initial != 0.0:
                lines.append(f"{symbol}.l{labels} = {_in_range(_fmt_gams_float(v.initial))};")

        lines.append("\nEquations")
        lines += [f"   {row}" for row in rows]
        lines.append(";\n")

        for eq, row in zip(prob.equations, rows):
            if eq.is_linear:
                txt = format_affine_equation(
                    eq.linear_coeffs,
                    eq.rhs,
                    eq.sense.value,
                    names,
                    max_terms=len(eq.linear_coeffs),
                    full_precision=True,
                )
                lines += _wrapped(_in_range(f"{row}..  {txt} ;"))
            elif eq.nl_node is not None:
                nl_txt = eq.nl_node.to_gams_str(names)
                lines += _wrapped(_in_range(f"{row}..  {nl_txt} {eq.sense.value} 0 ;"))
            else:
                raise ModelError(f"Equation {eq.full_name} cannot be written as GAMS source: its expression is not known")

        pairs = ", ".join(
            row + (f".{names[eq.pair_col]}" if eq.pair_col >= 0 else "") for eq, row in zip(prob.equations, rows))
        lines += ["", *_wrapped(f"Model {model} / {pairs if self.matches else 'all'} / ;")]
        goal = f" {self.sense.value} {names[prob.objective_col]}" if self.objective is not None else ""
        lines.append(f"Solve {model} using {self.problem_type.value.upper()}{goal} ;")
        return "\n".join(lines) + "\n"
