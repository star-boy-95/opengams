"""OpenGAMSPy — Pythonic algebraic modeling API inspired by GAMSPy.

Allows building LP, MIP, and NLP optimization models natively in Python with
operator overloading, indexed sets/parameters/variables/equations, solver
independence, and direct export to .gms GAMS source code.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence, Union

from opengams.errors import ModelError
from opengams.ir import (
    EqSense,
    EquationIR,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    VariableIR,
    VarType,
    validate_problem,
)
from opengams.lang.ad import (
    AffineExpr,
    NLNode,
    SymExpr,
    format_affine_equation,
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

    def __init__(self, inner: SymExpr, gams_text: str = "") -> None:
        self.inner = inner
        self.gams_text = gams_text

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
        return PyExpr(sym_neg(self.inner), f"-({self.gams_text})")

    def __pos__(self) -> PyExpr:
        return self

    def __add__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(sym_add(self.inner, o.inner), f"({self.gams_text} + {o.gams_text})")

    def __radd__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__add__(self)

    def __sub__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(sym_sub(self.inner, o.inner), f"({self.gams_text} - {o.gams_text})")

    def __rsub__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__sub__(self)

    def __mul__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(sym_mul(self.inner, o.inner), f"({self.gams_text} * {o.gams_text})")

    def __rmul__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__mul__(self)

    def __truediv__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(sym_div(self.inner, o.inner), f"({self.gams_text} / {o.gams_text})")

    def __rtruediv__(self, other: Any) -> PyExpr:
        return PyExpr.wrap(other).__truediv__(self)

    def __pow__(self, other: Any) -> PyExpr:
        o = PyExpr.wrap(other)
        return PyExpr(sym_pow(self.inner, o.inner), f"({self.gams_text} ** {o.gams_text})")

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
    acc: Optional[PyExpr] = None
    for item in iterable:
        expr = PyExpr.wrap(item)
        acc = expr if acc is None else (acc + expr)
    return acc if acc is not None else PyExpr(sym_const(0.0), "0")


def exp(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("exp", p.inner), f"exp({p.gams_text})")


def log(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("log", p.inner), f"log({p.gams_text})")


def sqrt(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqrt", p.inner), f"sqrt({p.gams_text})")


def sqr(e: Any) -> PyExpr:
    p = PyExpr.wrap(e)
    return PyExpr(sym_unary_func("sqr", p.inner), f"sqr({p.gams_text})")


# ---------------------------------------------------------------------------
# Modeling Container & Symbols
# ---------------------------------------------------------------------------


def _norm_key(key: Any) -> tuple[str, ...]:
    if key is None or key == ():
        return ()
    if isinstance(key, tuple):
        return tuple(str(k).lower() for k in key)
    return (str(key).lower(),)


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
                    self.records[_norm_key(k)] = float(v)
        container.parameters[self.name] = self

    def __getitem__(self, key: Any) -> float:
        return self.records.get(_norm_key(key), 0.0)

    def __setitem__(self, key: Any, value: float) -> None:
        self.records[_norm_key(key)] = float(value)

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
        self.lo: dict[tuple[str, ...], float] = {}
        self.up: dict[tuple[str, ...], float] = {}
        self.fx: dict[tuple[str, ...], float] = {}
        self.l: dict[tuple[str, ...], float] = {}
        self.m: dict[tuple[str, ...], float] = {}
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
        fx = self._lookup_attr(self.fx, key)
        if fx is not None:
            return (fx, fx)
        dlo, dup = _default_var_bounds(self.var_type)
        lo = self._lookup_attr(self.lo, key)
        up = self._lookup_attr(self.up, key)
        lo_val = dlo if lo is None else lo
        up_val = dup if up is None else up
        if self.var_type == VarType.BINARY:
            lo_val = max(0.0, lo_val)
            up_val = min(1.0, up_val)
        return (lo_val, up_val)

    def __getitem__(self, key: Any) -> PyExpr:
        k = _norm_key(key)
        col = self.container._alloc_var_col(self, k)
        idx_str = f"({','.join(k)})" if k else ""
        return PyExpr(sym_var(col), f"{self.name}{idx_str}")

    def set_lower(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        self.lo[k] = float(value)
        self._sync_bounds(k)

    def set_upper(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        self.up[k] = float(value)
        self._sync_bounds(k)

    def fix(self, key: Any, value: float) -> None:
        k = _norm_key(key)
        self.fx[k] = float(value)
        self._sync_bounds(k)

    def _sync_bounds(self, k: tuple[str, ...]) -> None:
        vk = (self.name, k)
        if vk in self.container._var_key_to_col:
            col = self.container._var_key_to_col[vk]
            lo, up = self._effective_bounds(k)
            self.container._col_to_var[col].lower = lo
            self.container._col_to_var[col].upper = up

    @property
    def records(self) -> list[dict[str, Any]]:
        out = []
        keys = sorted(
            {_norm_key(k) for k in self.l}
            | {_norm_key(k) for k in self.m}
            | {_norm_key(k) for k in self.lo}
            | {_norm_key(k) for k in self.up}
            | {_norm_key(k) for k in self.fx}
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
        self.instances[_norm_key(key)] = spec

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
    ) -> None:
        self.container = container
        self.name = name.lower()
        self.equations_spec = equations
        self.problem_type = ProblemType(problem.lower())
        self.sense = ObjSense.MIN if sense.lower().startswith("min") else ObjSense.MAX
        self.objective = objective
        self.description = description
        self.options: dict[str, Any] = dict(options or {})
        self.last_result: Optional[SolveResult] = None
        self.last_problem: Optional[OptimizationProblem] = None
        container.models[self.name] = self

    def build_ir(self, options: Optional[dict[str, Any]] = None) -> OptimizationProblem:
        if self.objective is None:
            raise ModelError(f"Model {self.name!r} has no objective variable set")
        obj_col = self.container._alloc_var_col(self.objective, ())

        eq_objs = (
            list(self.container.equations.values())
            if self.equations_spec == "all"
            else list(self.equations_spec)  # type: ignore[arg-type]
        )

        # Ensure all variable bounds and starting levels (.l) are synced
        for v in self.container.variables.values():
            for (vname, key), col in self.container._var_key_to_col.items():
                if vname == v.name:
                    lo, up = v._effective_bounds(key)
                    vir = self.container._col_to_var[col]
                    vir.lower = lo
                    vir.upper = up
                    vir.initial = v._initial_level(key)

        eq_irs: list[EquationIR] = []
        for eq in eq_objs:
            for key, spec in eq.instances.items():
                diff = sym_sub(spec.lhs.inner, spec.rhs.inner)
                row = len(eq_irs)
                if isinstance(diff, AffineExpr):
                    diff.prune()
                    rhs_val = 0.0 if abs(diff.const) < 1e-15 else -diff.const
                    eq_irs.append(
                        EquationIR(
                            row=row,
                            symbol=eq.name,
                            indices=key,
                            sense=spec.sense,
                            linear_coeffs=dict(diff.coeffs),
                            rhs=rhs_val,
                            is_linear=True,
                            description=eq.description,
                        )
                    )
                else:
                    assert isinstance(diff, NLNode)
                    node = diff
                    rhs_const = 0.0
                    if isinstance(spec.rhs.inner, AffineExpr) and spec.rhs.inner.is_constant():
                        rhs_const = 0.0 if abs(spec.rhs.inner.const) < 1e-15 else float(spec.rhs.inner.const)
                    eq_irs.append(
                        EquationIR(
                            row=row,
                            symbol=eq.name,
                            indices=key,
                            sense=spec.sense,
                            rhs=rhs_const,
                            is_linear=False,
                            nl_node=node,
                            nl_eval=lambda xv, n=node: n.eval_and_grad(xv),
                            description=eq.description,
                            expr_text=f"{spec.lhs.gams_text} {spec.sense.value} {spec.rhs.gams_text}",
                        )
                    )

        var_names = [v.full_name for v in self.container._col_to_var]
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
            objective_var=self.objective.name,
            objective_col=obj_col,
            variables=list(self.container._col_to_var),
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

        if res.primal:
            for v in prob.variables:
                vsym = self.container.variables[v.symbol]
                vsym.l[v.indices] = res.primal[v.col]
                if v.col < len(res.reduced_costs):
                    vsym.m[v.indices] = res.reduced_costs[v.col]

        for eq in prob.equations:
            esym = self.container.equations[eq.symbol]
            if eq.row < len(res.equation_levels):
                esym.l[eq.indices] = res.equation_levels[eq.row]
            if eq.row < len(res.duals):
                esym.m[eq.indices] = res.duals[eq.row]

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
                        ".".join(r) if isinstance(r, tuple) else str(r)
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
            if math.isfinite(lo) and math.isfinite(up) and abs(lo - up) <= 1e-12:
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

        lines.append(f"\nModel {self.name} / all / ;")
        lines.append(
            f"Solve {self.name} using {self.problem_type.value.upper()} "
            f"{self.sense.value} {prob.variables[prob.objective_col].lp_name} ;"
        )
        return "\n".join(lines) + "\n"
