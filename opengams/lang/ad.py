"""Algebraic expression representation: exact Affine (linear) + Nonlinear Expression DAG with iterative reverse-mode AD."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Union

from opengams.errors import EvaluationError


EPS_COEFF = 1e-15


@dataclass
class AffineExpr:
    """Exact affine expression: const + sum_col coeffs[col] * x[col]."""

    const: float = 0.0
    coeffs: dict[int, float] = field(default_factory=dict)

    def is_constant(self) -> bool:
        return not self.coeffs

    def copy(self) -> AffineExpr:
        return AffineExpr(self.const, dict(self.coeffs))

    def prune(self) -> AffineExpr:
        self.coeffs = {k: v for k, v in self.coeffs.items() if abs(v) > EPS_COEFF}
        if abs(self.const) <= EPS_COEFF:
            self.const = 0.0
        return self

    def eval(self, x: list[float]) -> tuple[float, dict[int, float]]:
        val = self.const
        for col, c in self.coeffs.items():
            val += c * x[col]
        return val, dict(self.coeffs)

    def to_nl(self) -> NLNode:
        if not self.coeffs:
            return NLConst(self.const)
        terms: list[NLNode] = []
        if abs(self.const) > EPS_COEFF:
            terms.append(NLConst(self.const))
        for col, c in self.coeffs.items():
            if abs(c - 1.0) <= EPS_COEFF:
                terms.append(NLVar(col))
            else:
                terms.append(NLBinOp("*", NLConst(c), NLVar(col)))
        acc = terms[0]
        for t in terms[1:]:
            acc = NLBinOp("+", acc, t)
        return acc


# ---------------------------------------------------------------------------
# Nonlinear Expression DAG with iterative reverse-mode Automatic Differentiation
# ---------------------------------------------------------------------------


class NLNode:
    """Base node in a differentiable expression graph."""

    def eval_and_grad(self, x: list[float]) -> tuple[float, dict[int, float]]:
        """Evaluate value and exact sparse gradient via iterative reverse-mode AD."""
        # Iterative post-order topological sort (avoids Python RecursionError on large sums)
        order: list[NLNode] = []
        visited: set[int] = set()
        stack: list[tuple[NLNode, bool]] = [(self, False)]

        while stack:
            node, expanded = stack.pop()
            nid = id(node)
            if expanded:
                order.append(node)
                continue
            if nid in visited:
                continue
            visited.add(nid)
            stack.append((node, True))
            for child in reversed(node.children()):
                if id(child) not in visited:
                    stack.append((child, False))

        values: dict[int, float] = {}
        for node in order:
            val = node._forward(x, values)
            if not math.isfinite(val):
                raise EvaluationError(f"Non-finite value ({val}) during nonlinear evaluation")
            values[id(node)] = val

        adjoints: dict[int, float] = {id(self): 1.0}
        grad: dict[int, float] = {}

        for node in reversed(order):
            adj = adjoints.get(id(node), 0.0)
            if adj == 0.0:
                continue
            node._backward(adj, values, adjoints, grad)

        grad = {k: v for k, v in grad.items() if abs(v) > 1e-18}
        for k, v in grad.items():
            if not math.isfinite(v):
                raise EvaluationError(f"Non-finite derivative ({v}) during nonlinear evaluation")
        return values[id(self)], grad

    def children(self) -> tuple[NLNode, ...]:
        return ()

    def referenced_vars(self) -> set[int]:
        """Collect all variable column indices appearing in this expression graph (iteratively)."""
        out: set[int] = set()
        seen: set[int] = set()
        stack: list[NLNode] = [self]
        while stack:
            node = stack.pop()
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            if isinstance(node, NLVar):
                out.add(node.col)
            else:
                stack.extend(node.children())
        return out

    def to_gams_str(self, var_names: list[str]) -> str:
        """Render this expression DAG as valid GAMS expression text using var_names."""
        raise NotImplementedError

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        raise NotImplementedError

    def _backward(
        self,
        adj: float,
        values: dict[int, float],
        adjoints: dict[int, float],
        grad: dict[int, float],
    ) -> None:
        raise NotImplementedError


class NLConst(NLNode):
    __slots__ = ("value",)

    def __init__(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise EvaluationError(f"Non-finite constant ({val}) in algebraic expression")
        self.value = 0.0 if abs(val) <= EPS_COEFF else val

    def to_gams_str(self, var_names: list[str]) -> str:
        return repr(self.value)

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return self.value

    def _backward(self, adj, values, adjoints, grad) -> None:
        return


class NLVar(NLNode):
    __slots__ = ("col",)

    def __init__(self, col: int) -> None:
        self.col = col

    def to_gams_str(self, var_names: list[str]) -> str:
        return var_names[self.col]

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        return x[self.col]

    def _backward(self, adj, values, adjoints, grad) -> None:
        grad[self.col] = grad.get(self.col, 0.0) + adj


class NLUnaryOp(NLNode):
    __slots__ = ("op", "arg")

    def __init__(self, op: str, arg: NLNode) -> None:
        self.op = op
        self.arg = arg

    def children(self) -> tuple[NLNode, ...]:
        return (self.arg,)

    def to_gams_str(self, var_names: list[str]) -> str:
        inner = self.arg.to_gams_str(var_names)
        if self.op in ("+", "-"):
            return f"({self.op}{inner})"
        return f"{self.op}({inner})"

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        v = values[id(self.arg)]
        op = self.op
        if op == "-":
            return -v
        if op == "+":
            return v
        if op == "exp":
            if v > 709.0:
                raise EvaluationError(f"Overflow in exp({v})")
            return math.exp(v)
        if op == "log":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log({v}): argument must be > 0")
            return math.log(v)
        if op == "log10":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log10({v}): argument must be > 0")
            return math.log10(v)
        if op == "log2":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in log2({v}): argument must be > 0")
            return math.log2(v)
        if op == "sqrt":
            if v < 0.0:
                raise EvaluationError(f"Domain error in sqrt({v}): argument must be >= 0")
            return math.sqrt(v)
        if op == "sqr":
            return v * v
        if op == "abs":
            return abs(v)
        if op == "sin":
            return math.sin(v)
        if op == "cos":
            return math.cos(v)
        if op == "tan":
            return math.tan(v)
        if op == "arctan":
            return math.atan(v)
        if op == "arcsin":
            if v < -1.0 or v > 1.0:
                raise EvaluationError(f"Domain error in arcsin({v}): argument must be in [-1, 1]")
            return math.asin(v)
        if op == "arccos":
            if v < -1.0 or v > 1.0:
                raise EvaluationError(f"Domain error in arccos({v}): argument must be in [-1, 1]")
            return math.acos(v)
        raise EvaluationError(f"Unsupported nonlinear unary op: {op}")

    def _backward(self, adj, values, adjoints, grad) -> None:
        v = values[id(self.arg)]
        op = self.op
        if op == "-":
            d = -1.0
        elif op == "+":
            d = 1.0
        elif op == "exp":
            d = values[id(self)]
        elif op == "log":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log({v})")
            d = 1.0 / v
        elif op == "log10":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log10({v})")
            d = 1.0 / (v * math.log(10.0))
        elif op == "log2":
            if v <= 0.0:
                raise EvaluationError(f"Domain error in d/dx log2({v})")
            d = 1.0 / (v * math.log(2.0))
        elif op == "sqrt":
            if v <= 0.0:
                raise EvaluationError(f"Singular derivative in sqrt({v}) at 0")
            d = 0.5 / math.sqrt(v)
        elif op == "sqr":
            d = 2.0 * v
        elif op == "abs":
            d = 1.0 if v >= 0.0 else -1.0
        elif op == "sin":
            d = math.cos(v)
        elif op == "cos":
            d = -math.sin(v)
        elif op == "tan":
            c = math.cos(v)
            if abs(c) <= 1e-15:
                raise EvaluationError(f"Singular derivative in tan({v})")
            d = 1.0 / (c * c)
        elif op == "arctan":
            d = 1.0 / (1.0 + v * v)
        elif op == "arcsin":
            rem = 1.0 - v * v
            if rem <= 0.0:
                raise EvaluationError(f"Singular derivative in arcsin({v})")
            d = 1.0 / math.sqrt(rem)
        elif op == "arccos":
            rem = 1.0 - v * v
            if rem <= 0.0:
                raise EvaluationError(f"Singular derivative in arccos({v})")
            d = -1.0 / math.sqrt(rem)
        else:
            d = 0.0
        aid = id(self.arg)
        adjoints[aid] = adjoints.get(aid, 0.0) + adj * d


class NLBinOp(NLNode):
    __slots__ = ("op", "left", "right")

    def __init__(self, op: str, left: NLNode, right: NLNode) -> None:
        self.op = op
        self.left = left
        self.right = right

    def children(self) -> tuple[NLNode, ...]:
        return (self.left, self.right)

    def to_gams_str(self, var_names: list[str]) -> str:
        lstr = self.left.to_gams_str(var_names)
        rstr = self.right.to_gams_str(var_names)
        if self.op in ("min", "max"):
            return f"{self.op}({lstr}, {rstr})"
        return f"({lstr} {self.op} {rstr})"

    def _forward(self, x: list[float], values: dict[int, float]) -> float:
        a = values[id(self.left)]
        b = values[id(self.right)]
        op = self.op
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if abs(b) <= 1e-300:
                raise EvaluationError("Division by zero in nonlinear expression")
            return a / b
        if op == "**":
            if a == 0.0:
                if b < 0.0:
                    raise EvaluationError(f"Division by zero in 0 ** {b}")
                return 1.0 if b == 0.0 else 0.0
            if a < 0.0:
                if abs(b - round(b)) < 1e-12:
                    try:
                        return float(a ** int(round(b)))
                    except OverflowError as exc:
                        raise EvaluationError(f"Overflow in ({a}) ** {b}") from exc
                raise EvaluationError(f"Domain error: negative base ({a}) raised to non-integer exponent ({b})")
            try:
                return math.pow(a, b)
            except (ValueError, OverflowError) as exc:
                raise EvaluationError(f"Power evaluation error in ({a}) ** ({b}): {exc}") from exc
        if op == "min":
            return a if a <= b else b
        if op == "max":
            return a if a >= b else b
        raise EvaluationError(f"Unsupported nonlinear binary op: {op}")

    def _backward(self, adj, values, adjoints, grad) -> None:
        a = values[id(self.left)]
        b = values[id(self.right)]
        lid = id(self.left)
        rid = id(self.right)
        op = self.op

        if op == "+":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj
            adjoints[rid] = adjoints.get(rid, 0.0) + adj
        elif op == "-":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj
            adjoints[rid] = adjoints.get(rid, 0.0) - adj
        elif op == "*":
            adjoints[lid] = adjoints.get(lid, 0.0) + adj * b
            adjoints[rid] = adjoints.get(rid, 0.0) + adj * a
        elif op == "/":
            if abs(b) <= 1e-300:
                raise EvaluationError("Division by zero in derivative")
            adjoints[lid] = adjoints.get(lid, 0.0) + adj / b
            adjoints[rid] = adjoints.get(rid, 0.0) - adj * a / (b * b)
        elif op == "**":
            if isinstance(self.right, NLConst):
                if abs(b) < 1e-15:
                    da = 0.0
                elif abs(b - 1.0) < 1e-15:
                    da = 1.0
                elif abs(b - 2.0) < 1e-15:
                    da = 2.0 * a
                elif a == 0.0:
                    if b < 1.0:
                        raise EvaluationError(f"Singular derivative at 0 for power {b}")
                    da = 0.0
                elif a < 0.0 and abs(b - round(b)) < 1e-12:
                    da = b * float(a ** (int(round(b)) - 1))
                else:
                    try:
                        da = b * math.pow(a, b - 1.0)
                    except (ValueError, OverflowError) as exc:
                        raise EvaluationError(f"Derivative error in ({a}) ** ({b}): {exc}") from exc
                adjoints[lid] = adjoints.get(lid, 0.0) + adj * da
            else:
                if a <= 0.0:
                    raise EvaluationError(f"Domain error in variable-exponent derivative for base {a}")
                val = values[id(self)]
                adjoints[lid] = adjoints.get(lid, 0.0) + adj * b * math.pow(a, b - 1.0)
                adjoints[rid] = adjoints.get(rid, 0.0) + adj * val * math.log(a)
        elif op == "min":
            if a <= b:
                adjoints[lid] = adjoints.get(lid, 0.0) + adj
            else:
                adjoints[rid] = adjoints.get(rid, 0.0) + adj
        elif op == "max":
            if a >= b:
                adjoints[lid] = adjoints.get(lid, 0.0) + adj
            else:
                adjoints[rid] = adjoints.get(rid, 0.0) + adj


# ---------------------------------------------------------------------------
# Structural symbolic separability analysis (for exact NLP objective elimination)
# ---------------------------------------------------------------------------


def extract_linear_var_from_nl(node: NLNode, target_col: int) -> Optional[tuple[float, NLNode]]:
    """Symbolically prove whether `node == coef * x[target_col] + rest(x_other)`.

    Returns (coef, rest_node) if `target_col` appears ONLY linearly with a non-zero
    constant coefficient `coef` and `rest_node` does not depend on `target_col`.
    Returns None otherwise (e.g., for `x * z`, `z**2`, `log(z)`, etc.).
    """
    result = _decompose_linear_var(node, target_col)
    if result is None:
        return None
    coef, rest = result
    if abs(coef) <= EPS_COEFF:
        return None
    return coef, rest


def _decompose_linear_var(node: NLNode, target_col: int) -> Optional[tuple[float, NLNode]]:
    """Return (coef, rest_node) where node == coef * x[target_col] + rest_node, or None if nonlinear in target_col."""
    if isinstance(node, NLConst):
        return (0.0, node)
    if isinstance(node, NLVar):
        if node.col == target_col:
            return (1.0, NLConst(0.0))
        return (0.0, node)
    if isinstance(node, NLUnaryOp):
        if node.op == "+":
            return _decompose_linear_var(node.arg, target_col)
        if node.op == "-":
            sub = _decompose_linear_var(node.arg, target_col)
            if sub is None:
                return None
            c, r = sub
            return (-c, NLUnaryOp("-", r))
        # Any nonlinear unary op is valid only if target_col does NOT appear inside it
        if target_col in node.referenced_vars():
            return None
        return (0.0, node)
    if isinstance(node, NLBinOp):
        if node.op == "+":
            l_res = _decompose_linear_var(node.left, target_col)
            r_res = _decompose_linear_var(node.right, target_col)
            if l_res is None or r_res is None:
                return None
            return (l_res[0] + r_res[0], NLBinOp("+", l_res[1], r_res[1]))
        if node.op == "-":
            l_res = _decompose_linear_var(node.left, target_col)
            r_res = _decompose_linear_var(node.right, target_col)
            if l_res is None or r_res is None:
                return None
            return (l_res[0] - r_res[0], NLBinOp("-", l_res[1], r_res[1]))
        if node.op == "*":
            l_has = target_col in node.left.referenced_vars()
            r_has = target_col in node.right.referenced_vars()
            if not l_has and not r_has:
                return (0.0, node)
            # Only linear if multiplied by a pure constant (not another variable!)
            if l_has and not r_has and isinstance(node.right, NLConst):
                l_res = _decompose_linear_var(node.left, target_col)
                if l_res is None:
                    return None
                k = node.right.value
                return (l_res[0] * k, NLBinOp("*", l_res[1], node.right))
            if r_has and not l_has and isinstance(node.left, NLConst):
                r_res = _decompose_linear_var(node.right, target_col)
                if r_res is None:
                    return None
                k = node.left.value
                return (r_res[0] * k, NLBinOp("*", node.left, r_res[1]))
            return None
        if node.op == "/":
            l_has = target_col in node.left.referenced_vars()
            r_has = target_col in node.right.referenced_vars()
            if not l_has and not r_has:
                return (0.0, node)
            if l_has and not r_has and isinstance(node.right, NLConst) and abs(node.right.value) > EPS_COEFF:
                l_res = _decompose_linear_var(node.left, target_col)
                if l_res is None:
                    return None
                k = node.right.value
                return (l_res[0] / k, NLBinOp("/", l_res[1], node.right))
            return None
        # **, min, max: only valid if target_col does not appear
        if target_col in node.referenced_vars():
            return None
        return (0.0, node)
    return None


SymExpr = Union[float, AffineExpr, NLNode]


def sym_const(val: float) -> AffineExpr:
    fval = float(val)
    if not math.isfinite(fval):
        raise EvaluationError(f"Non-finite numeric value ({fval}) in expression")
    return AffineExpr(const=0.0 if abs(fval) <= EPS_COEFF else fval)


def sym_var(col: int) -> AffineExpr:
    return AffineExpr(const=0.0, coeffs={col: 1.0})


def _to_nl(e: SymExpr) -> NLNode:
    if isinstance(e, NLNode):
        return e
    if isinstance(e, AffineExpr):
        return e.to_nl()
    return NLConst(float(e))


def _as_affine(e: SymExpr) -> Optional[AffineExpr]:
    if isinstance(e, AffineExpr):
        return e
    if isinstance(e, (int, float)):
        return sym_const(float(e))
    return None


def sym_neg(e: SymExpr) -> SymExpr:
    aff = _as_affine(e)
    if aff is not None:
        return AffineExpr(-aff.const, {k: -v for k, v in aff.coeffs.items()}).prune()
    return NLUnaryOp("-", _to_nl(e))


def sym_add(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        coeffs = dict(aa.coeffs)
        for k, v in ab.coeffs.items():
            nv = coeffs.get(k, 0.0) + v
            if abs(nv) <= EPS_COEFF:
                coeffs.pop(k, None)
            else:
                coeffs[k] = nv
        return AffineExpr(aa.const + ab.const, coeffs).prune()
    return NLBinOp("+", _to_nl(a), _to_nl(b))


def sym_sub(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        coeffs = dict(aa.coeffs)
        for k, v in ab.coeffs.items():
            nv = coeffs.get(k, 0.0) - v
            if abs(nv) <= EPS_COEFF:
                coeffs.pop(k, None)
            else:
                coeffs[k] = nv
        return AffineExpr(aa.const - ab.const, coeffs).prune()
    return NLBinOp("-", _to_nl(a), _to_nl(b))


def sym_mul(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        if aa.is_constant():
            c = aa.const
            if abs(c) <= EPS_COEFF:
                return AffineExpr(0.0)
            return AffineExpr(c * ab.const, {k: c * v for k, v in ab.coeffs.items()}).prune()
        if ab.is_constant():
            c = ab.const
            if abs(c) <= EPS_COEFF:
                return AffineExpr(0.0)
            return AffineExpr(c * aa.const, {k: c * v for k, v in aa.coeffs.items()}).prune()
    return NLBinOp("*", _to_nl(a), _to_nl(b))


def sym_div(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None and ab.is_constant():
        if abs(ab.const) <= 1e-300:
            raise EvaluationError("Division by zero in equation expression")
        inv = 1.0 / ab.const
        return AffineExpr(aa.const * inv, {k: v * inv for k, v in aa.coeffs.items()}).prune()
    return NLBinOp("/", _to_nl(a), _to_nl(b))


def sym_pow(a: SymExpr, b: SymExpr) -> SymExpr:
    aa, ab = _as_affine(a), _as_affine(b)
    if aa is not None and ab is not None:
        if aa.is_constant() and ab.is_constant():
            node = NLBinOp("**", NLConst(aa.const), NLConst(ab.const))
            val, _ = node.eval_and_grad([])
            return sym_const(val)
        if ab.is_constant():
            if abs(ab.const) <= EPS_COEFF:
                return AffineExpr(1.0)
            if abs(ab.const - 1.0) <= EPS_COEFF:
                return aa.copy()
    return NLBinOp("**", _to_nl(a), _to_nl(b))


def sym_unary_func(name: str, a: SymExpr) -> SymExpr:
    aa = _as_affine(a)
    if aa is not None and aa.is_constant():
        node = NLConst(aa.const)
        val = NLUnaryOp(name, node)._forward([], {id(node): aa.const})
        return sym_const(val)
    return NLUnaryOp(name, _to_nl(a))


def sym_minmax(name: str, args: list[SymExpr]) -> SymExpr:
    """Symbolic min/max across 2+ arguments (evaluates to constant if all args are constant)."""
    if not args:
        raise EvaluationError(f"{name}() requires at least one argument")
    acc = args[0]
    for nxt in args[1:]:
        aa, ab = _as_affine(acc), _as_affine(nxt)
        if aa is not None and ab is not None and aa.is_constant() and ab.is_constant():
            val = min(aa.const, ab.const) if name == "min" else max(aa.const, ab.const)
            acc = sym_const(val)
        else:
            acc = NLBinOp(name, _to_nl(acc), _to_nl(nxt))
    return acc


def format_affine_equation(
    coeffs: dict[int, float],
    rhs: float,
    sense: str,
    var_names: list[str],
    max_terms: int = 12,
    full_precision: bool = False,
) -> str:
    """Format a linear equation nicely for GAMS listing or .to_gams() output."""
    parts: list[str] = []
    items = list(coeffs.items())
    for idx, (col, c) in enumerate(items[:max_terms]):
        name = var_names[col]
        sign = "+" if c >= 0 else "-"
        ac = abs(c)
        if abs(ac - 1.0) < 1e-12:
            coef_str = ""
        else:
            coef_str = f"{repr(ac)}*" if full_precision else f"{ac:g}*"
        if idx == 0:
            prefix = "-" if c < 0 else ""
            parts.append(f"{prefix}{coef_str}{name}")
        else:
            parts.append(f" {sign} {coef_str}{name}")
    if len(items) > max_terms:
        parts.append(f" + ... ({len(items) - max_terms} more terms)")
    lhs_str = "".join(parts) if parts else "0"
    rhs_clean = 0.0 if abs(rhs) < 1e-15 else rhs
    rhs_str = repr(rhs_clean) if full_precision else f"{rhs_clean:g}"
    return f"{lhs_str} {sense} {rhs_str}"
