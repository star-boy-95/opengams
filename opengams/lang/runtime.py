"""GAMS runtime interpreter, symbol table, and algebraic model instantiator."""

from __future__ import annotations

import functools
import itertools
import logging
import math
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, Union

from opengams.errors import EvaluationError, ModelError, NotSupportedError, OpenGAMSError, SourceError
from opengams.gdx.exchange import (
    LoadItem, default_extension, domains_first, in_domain, open_data, select, wants_compression
)
from opengams.gdx.model import GdxSymbol, Key, domain_dimension
from opengams.ir import (
    INF,
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
    VarType,
    validate_problem,
)
from opengams.lang import ast_nodes as ast
from opengams.lang.ad import (
    AffineExpr,
    NLNode,
    NLVar,
    SMOOTH_MIN_FUNCS,
    SymExpr,
    format_affine_equation,
    sigmoid,
    smooth_min,
    sym_const,
    sym_div,
    sym_minmax,
    sym_mul,
    sym_neg,
    sym_pow,
    sym_smooth_min,
    sym_sub,
    sym_sum,
    sym_unary_func,
    sym_var,
)
from opengams.lang.parser import _split_label_tuple, parse_gams
from opengams.lang.embedded import EmbeddedPython
from opengams.lang.external import ignore_case, run_command
from opengams.lang.preprocessor import CompileLoad, ModeLog, scratch_dir

logger = logging.getLogger(__name__)

# Type alias: active index env maps index name -> (canonical_set_name, element_tuple)
IndexEnv = dict[str, tuple[str, tuple[str, ...]]]

MODEL_OPTION_ATTRS = {
    "optcr",
    "optca",
    "reslim",
    "iterlim",
    "nodlim",
    "holdfixed",
    "solprint",
    "limrow",
    "limcol",
    "scaleopt",
    "prioropt",
    "tolproj",
    "tolinfeas",
    "tolopt",
    # Domain errors are always recovered by step reduction, so this limit is accepted but never binding.
    "domlim",
}

SUPPORTED_OPTIONS = {
    "decimals",
    "optcr",
    "optca",
    "iterlim",
    "reslim",
    "nodlim",
    "lp",
    "mip",
    "rmip",
    "nlp",
    "qcp",
    "dnlp",
    "cns",
    "limrow",
    "limcol",
    "solprint",
    "sysout",
    "threads",
    "clear",
    "kill",
}


def _unwind_left(expr: ast.BinaryOp, ops: frozenset[str]) -> tuple[ast.Expr, list[ast.BinaryOp]]:
    """Split a left-leaning operator chain into its innermost left operand and the nodes to fold in order.

    The parser builds `a + b - c ...` as a left-deep spine, so walking it iteratively keeps
    recursion depth bounded by parenthesis nesting rather than by the number of terms.
    """
    spine: list[ast.BinaryOp] = []
    node: ast.Expr = expr
    while isinstance(node, ast.BinaryOp) and node.op in ops:
        spine.append(node)
        node = node.left
    spine.reverse()
    return node, spine


LOGICAL_OPS = frozenset({"and", "or", "xor"})
ADDITIVE_OPS = frozenset({"+", "-"})
MULTIPLICATIVE_FOLD = {"*": sym_mul, "/": sym_div, "**": sym_pow}
VALUE_OPS = frozenset({"+", "-", "*", "/", "**", "=", "<>", "<", "<=", ">", ">="})


def _nl_preview_stats(root: NLNode, max_nodes: int = 250) -> tuple[int, int]:
    """Count distinct referenced vars and visited DAG nodes (capped at max_nodes) iteratively."""
    ref_vars: set[int] = set()
    seen: set[int] = set()
    stack: list[NLNode] = [root]
    nodes = 0
    while stack:
        node = stack.pop()
        nid = id(node)
        if nid in seen:
            continue
        seen.add(nid)
        nodes += 1
        if nodes > max_nodes:
            return len(ref_vars), nodes
        if isinstance(node, NLVar):
            ref_vars.add(node.col)
        else:
            stack.extend(node.children())
    return len(ref_vars), nodes


# ---------------------------------------------------------------------------
# Runtime symbol containers
# ---------------------------------------------------------------------------


@dataclass
class SetSymbol:
    name: str
    domain: list[str]
    description: str = ""
    elements: list[tuple[str, ...]] = field(default_factory=list)
    element_set: set[tuple[str, ...]] = field(default_factory=set)
    element_descs: dict[tuple[str, ...], str] = field(default_factory=dict)

    def add(self, key: tuple[str, ...], desc: str = "") -> None:
        if key not in self.element_set:
            self.elements.append(key)
            self.element_set.add(key)
        if desc:
            self.element_descs[key] = desc

    def remove(self, key: tuple[str, ...]) -> None:
        if key in self.element_set:
            self.element_set.remove(key)
            self.elements = [e for e in self.elements if e != key]

    def members_1d(self) -> list[str]:
        return [e[0] for e in self.elements]


@dataclass
class ParamSymbol:
    name: str
    domain: list[str]
    description: str = ""
    values: dict[tuple[str, ...], float] = field(default_factory=dict)
    eps_keys: set[tuple[str, ...]] = field(default_factory=set)
    is_scalar: bool = False
    has_initial_data: bool = False

    def get(self, key: tuple[str, ...]) -> float:
        return self.values.get(key, 0.0)

    def set(self, key: tuple[str, ...], val: float, is_eps: bool = False) -> None:
        if is_eps:
            self.values[key] = 0.0
            self.eps_keys.add(key)
        elif val == 0.0:
            self.values.pop(key, None)
            self.eps_keys.discard(key)
        else:
            self.values[key] = float(val)
            self.eps_keys.discard(key)

    def is_nonzero_or_eps(self, key: tuple[str, ...]) -> bool:
        return (key in self.eps_keys) or not abs(self.values.get(key, 0.0)) <= 1e-12  # true for NA, too

    def clone(self) -> ParamSymbol:
        return ParamSymbol(
            name=self.name,
            domain=list(self.domain),
            description=self.description,
            values=dict(self.values),
            eps_keys=set(self.eps_keys),
            is_scalar=self.is_scalar,
            has_initial_data=self.has_initial_data,
        )


@dataclass
class VarSymbol:
    name: str
    domain: list[str]
    var_type: VarType = VarType.FREE
    description: str = ""
    # Sparse attribute overrides keyed by index tuple
    level: dict[tuple[str, ...], float] = field(default_factory=dict)
    marginal: dict[tuple[str, ...], float] = field(default_factory=dict)
    lower: dict[tuple[str, ...], float] = field(default_factory=dict)
    upper: dict[tuple[str, ...], float] = field(default_factory=dict)
    scale: dict[tuple[str, ...], float] = field(default_factory=dict)

    def default_bounds(self) -> tuple[float, float]:
        if self.var_type == VarType.POSITIVE:
            return (0.0, INF)
        if self.var_type == VarType.NEGATIVE:
            return (-INF, 0.0)
        if self.var_type == VarType.BINARY:
            return (0.0, 1.0)
        if self.var_type == VarType.INTEGER:
            return (0.0, INF)
        return (-INF, INF)

    def effective_bounds(self, key: tuple[str, ...]) -> tuple[float, float]:
        dlo, dup = self.default_bounds()
        lo = self.lower.get(key, dlo)
        up = self.upper.get(key, dup)
        if self.var_type == VarType.BINARY:
            lo = max(0.0, lo)
            up = min(1.0, up)
        return (lo, up)


@dataclass
class EqSymbol:
    name: str
    domain: list[str]
    description: str = ""
    definition: Optional[ast.EqDef] = None
    level: dict[tuple[str, ...], float] = field(default_factory=dict)
    marginal: dict[tuple[str, ...], float] = field(default_factory=dict)
    lower: dict[tuple[str, ...], float] = field(default_factory=dict)
    upper: dict[tuple[str, ...], float] = field(default_factory=dict)
    scale: dict[tuple[str, ...], float] = field(default_factory=dict)
    loaded_type: str = ""  # type letter from a data file, for an equation without definition

    @property
    def type_letter(self) -> str:
        """e, l, g or n as in =e=, or another GDX equation type."""
        return self.definition.sense[1].lower() if self.definition else self.loaded_type or "e"


@dataclass
class ModelSymbol:
    name: str
    description: str = ""
    equations: list[str] = field(default_factory=list)
    excluded_equations: list[str] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    last_problem: Optional[OptimizationProblem] = None
    last_result: Optional[SolveResult] = None


@dataclass
class DisplayRecord:
    line: int
    label: str
    data: Any  # float, str, or dict[tuple[str, ...], float]
    dim: int = 0


@dataclass
class SolveRecord:
    line: int
    model_name: str
    problem: OptimizationProblem
    result: SolveResult


@dataclass
class ExecutionContext:
    """Full state of an executed GAMS program."""

    title: str = ""
    source: str = ""
    base_dir: str = "."
    sets: dict[str, SetSymbol] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)  # alias -> canonical set name
    params: dict[str, ParamSymbol] = field(default_factory=dict)
    initial_params: dict[str, ParamSymbol] = field(default_factory=dict)
    assigned: set[str] = field(default_factory=set)  # sets and parameters changed by statements
    applied_overrides: set[str] = field(default_factory=set)
    unknown_param_overrides: list[str] = field(default_factory=list)
    vars: dict[str, VarSymbol] = field(default_factory=dict)
    eqs: dict[str, EqSymbol] = field(default_factory=dict)
    models: dict[str, ModelSymbol] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=lambda: {
        "decimals": 3,
        "optcr": 1e-6,
        "optca": 1e-9,
        "iterlim": 100000,
        "reslim": 60.0,
        "nodlim": 10000,
    })
    display_formats: dict[str, Any] = field(default_factory=dict)
    displays: list[DisplayRecord] = field(default_factory=list)
    solves: list[SolveRecord] = field(default_factory=list)
    log: list[str] = field(default_factory=list)  # output of execute and embedded code

    def resolve_set(self, name: str) -> Optional[SetSymbol]:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return self.sets.get(low)

    def dimension(self, domain: Sequence[str], changed: Mapping[str, tuple[int, Any]] = {}) -> int:
        """Index positions of a domain; ``changed`` gives the dimension of sets about to change."""

        def find(name: str) -> Optional[tuple[int, Sequence[str]]]:
            found = self.resolve_set(name)
            if found is None:
                return None
            if found.name in changed:
                return changed[found.name][0], ()
            return len(found.elements[0]) if found.elements else 0, found.domain

        return domain_dimension(domain, find)

    def set_dimension(self, symbol: SetSymbol) -> int:
        return len(symbol.elements[0]) if symbol.elements else self.dimension(symbol.domain) or 1

    def resolve_set_name(self, name: str) -> str:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return low


# ---------------------------------------------------------------------------
# Runtime Interpreter
# ---------------------------------------------------------------------------


class GAMSRuntime:
    """Executes a GAMS Program AST and invokes solver backends on Solve statements."""

    def __init__(
        self,
        solve_callback: Optional[Callable[[OptimizationProblem, Optional[str]], SolveResult]] = None,
        forced_solver: Optional[str] = None,
        base_dir: str = ".",
        param_overrides: Optional[dict[str, Any]] = None,
        check_only: bool = False,
        allow_file_io: bool = True,
        allow_exec: bool = False,
        gams_args: Optional[Mapping[str, str]] = None,
        filename: Optional[str] = None,
    ) -> None:
        self.solve_callback = solve_callback
        self.forced_solver = forced_solver
        self.base_dir = base_dir
        self.param_overrides = {k.lower(): v for k, v in (param_overrides or {}).items()}
        self.check_only = check_only
        self.allow_file_io = allow_file_io
        self.allow_exec = allow_exec
        self.gams_args = gams_args
        self.filename = filename
        self._modes: Optional[ModeLog] = None
        self._in_equation_generation = False
        self._had_skipped_solve = False
        self.ctx = ExecutionContext(base_dir=base_dir)
        self.errorlevel = 0
        self._loads: dict[str, list[CompileLoad]] = {}
        self._env: dict[str, Optional[str]] = {}
        self._source_labels: Callable[[], dict[str, str]] = dict
        self._session: Optional[EmbeddedPython] = None  # paused embedded code

    def run_source(self, source: str) -> ExecutionContext:
        program = parse_gams(
            source,
            base_dir=self.base_dir,
            allow_file_io=self.allow_file_io,
            filename=self.filename,
            allow_exec=self.allow_exec,
            gams_args=self.gams_args,
        )
        return self.run_program(program)

    def run_program(self, program: ast.Program) -> ExecutionContext:
        self.ctx.title = program.title
        self.ctx.source = program.source
        self._modes = program.modes
        self._env = dict(program.env)
        self._source_labels = program.labels
        for load in program.loads:
            self._loads.setdefault(load.name, []).append(load)
        for stmt in program.statements:
            try:
                self._exec_stmt(stmt, env={})
            except (EvaluationError, NotSupportedError) as exc:
                if program.source_map is None:
                    raise
                raise exc.locate(program.source_map.origin(exc.line or stmt.line))
        self.ctx.unknown_param_overrides = sorted(
            k for k in self.param_overrides if k not in self.ctx.applied_overrides
        )
        return self.ctx

    def _mode(self, name: str, line: int) -> Union[bool, str]:
        """State of the $on<name>/$off<name> switch at a preprocessed source line."""
        return self._modes is not None and self._modes.at(name, line)

    # ------------------------------------------------------------------
    # Statement execution
    # ------------------------------------------------------------------

    def _exec_stmt(self, stmt: ast.Statement, env: IndexEnv) -> None:
        """Execute a statement.

        env maps active index variable name (e.g. 'i' or alias 'ip' or multi-dim 'arc')
        -> (canonical_set_name, element_tuple).
        """
        if isinstance(stmt, ast.SetDecl):
            self._exec_set_decl(stmt)
        elif isinstance(stmt, ast.AliasDecl):
            self._exec_alias_decl(stmt)
        elif isinstance(stmt, ast.ScalarDecl):
            self._exec_scalar_decl(stmt)
        elif isinstance(stmt, ast.ParamDecl):
            self._exec_param_decl(stmt)
        elif isinstance(stmt, ast.TableDecl):
            self._exec_table_decl(stmt)
        elif isinstance(stmt, ast.VarDecl):
            self._exec_var_decl(stmt)
        elif isinstance(stmt, ast.EqDecl):
            self._exec_eq_decl(stmt)
        elif isinstance(stmt, ast.EqDef):
            self._exec_eq_def(stmt)
        elif isinstance(stmt, ast.ModelDecl):
            self._exec_model_decl(stmt)
        elif isinstance(stmt, ast.OptionStmt):
            self._exec_option(stmt)
        elif isinstance(stmt, ast.AssignStmt):
            self._exec_assign(stmt, env)
        elif isinstance(stmt, ast.SolveStmt):
            self._exec_solve(stmt)
        elif isinstance(stmt, ast.DisplayStmt):
            self._exec_display(stmt, env)
        elif isinstance(stmt, ast.LoopStmt):
            self._exec_loop(stmt, env)
        elif isinstance(stmt, ast.IfStmt):
            branch = stmt.then_body if self._eval_cond(stmt.cond, env) else stmt.else_body
            for s in branch:
                self._exec_stmt(s, env)
        elif isinstance(stmt, ast.WhileStmt):
            self._exec_while(stmt, env)
        elif isinstance(stmt, ast.ForStmt):
            self._exec_for(stmt, env)
        elif isinstance(stmt, ast.AbortStmt):
            if self.check_only and (
                self._had_skipped_solve or self._expr_uses_model_attr(stmt.cond)
            ):
                return
            should_abort = True
            if stmt.cond is not None:
                should_abort = self._eval_cond(stmt.cond, env)
            if should_abort:
                raise EvaluationError(f"Aborted: {stmt.message or 'condition triggered'}", stmt.line)
        elif isinstance(stmt, ast.GdxStmt):
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                self._exec_gdx(stmt)
        elif isinstance(stmt, ast.ExecuteStmt):
            self._exec_execute(stmt)
        elif isinstance(stmt, ast.EmbeddedCodeStmt):
            self._exec_embedded(stmt)
        else:
            raise EvaluationError(f"Unsupported statement type: {type(stmt).__name__}", stmt.line)

    def _expr_uses_model_attr(self, expr: Optional[ast.Expr]) -> bool:
        if expr is None:
            return False
        if isinstance(expr, ast.SymbolRef):
            return expr.name in self.ctx.models and expr.attr is not None
        if isinstance(expr, ast.UnaryOp):
            return self._expr_uses_model_attr(expr.operand)
        if isinstance(expr, ast.BinaryOp):
            first, spine = _unwind_left(expr, VALUE_OPS | LOGICAL_OPS)
            return self._expr_uses_model_attr(first) or any(self._expr_uses_model_attr(n.right) for n in spine)
        if isinstance(expr, ast.DollarCond):
            return self._expr_uses_model_attr(expr.expr) or self._expr_uses_model_attr(expr.cond)
        if isinstance(expr, ast.FuncCall):
            return any(self._expr_uses_model_attr(a) for a in expr.args)
        if isinstance(expr, ast.AggregateExpr):
            return self._expr_uses_model_attr(expr.body) or self._expr_uses_model_attr(expr.domain.cond)
        return False

    def _exec_while(self, stmt: ast.WhileStmt, env: IndexEnv) -> None:
        max_iters = 100_000
        iters = 0
        while self._eval_cond(stmt.cond, env):
            iters += 1
            if iters > max_iters:
                raise EvaluationError(
                    f"while loop exceeded maximum iteration limit ({max_iters})",
                    stmt.line,
                )
            for s in stmt.body:
                self._exec_stmt(s, env)

    def _exec_for(self, stmt: ast.ForStmt, env: IndexEnv) -> None:
        vname = stmt.var_name
        if vname in self.ctx.vars or vname in self.ctx.sets or vname in self.ctx.eqs:
            raise EvaluationError(
                f"for-loop control variable {vname!r} must be a scalar parameter",
                stmt.line,
            )
        if vname in self.ctx.params:
            psym = self.ctx.params[vname]
            if not psym.is_scalar and psym.domain:
                raise EvaluationError(
                    f"for-loop control variable {vname!r} must be a scalar parameter",
                    stmt.line,
                )
        else:
            psym = ParamSymbol(name=vname, domain=[], is_scalar=True)
            self.ctx.params[vname] = psym
        self.ctx.assigned.add(vname)

        start_val = self._eval_numeric(stmt.start, env)
        end_val = self._eval_numeric(stmt.end, env)
        step_val = self._eval_numeric(stmt.step, env) if stmt.step is not None else 1.0
        if not (math.isfinite(start_val) and math.isfinite(end_val) and math.isfinite(step_val)):
            raise EvaluationError("Non-finite bound or step in for(...) statement", stmt.line)
        if step_val <= 0.0:
            raise EvaluationError(f"for(...) 'by' step must be positive, got {step_val}", stmt.line)

        cur = start_val
        max_iters = 100_000
        iters = 0
        tol = 1e-12
        while (cur >= end_val - tol) if stmt.downto else (cur <= end_val + tol):
            iters += 1
            if iters > max_iters:
                raise EvaluationError(
                    f"for loop exceeded maximum iteration limit ({max_iters})",
                    stmt.line,
                )
            psym.set((), cur)
            for s in stmt.body:
                self._exec_stmt(s, env)
            cur = (cur - step_val) if stmt.downto else (cur + step_val)

    def _exec_option(self, stmt: ast.OptionStmt) -> None:
        entries = stmt.items if stmt.items else [(k, "assign", v) for k, v in stmt.options.items()]
        for key, kind, val in entries:
            if kind == "format":
                if (
                    key in self.ctx.params
                    or key in self.ctx.vars
                    or key in self.ctx.eqs
                    or key in self.ctx.sets
                    or key in self.ctx.aliases
                ):
                    self.ctx.display_formats[key] = val
                    continue
                raise EvaluationError(f"Unknown or unsupported option {key!r}", stmt.line)

            if key not in SUPPORTED_OPTIONS:
                raise EvaluationError(f"Unknown or unsupported option {key!r}", stmt.line)

            if key in ("clear", "kill"):
                if kind != "assign" or not isinstance(val, str):
                    raise EvaluationError(
                        f"Option {key!r} requires a symbol target (e.g. option {key} = sym)",
                        stmt.line,
                    )
                self._clear_symbol(val.lower(), key, stmt.line)
                continue

            if key in ("decimals", "iterlim", "nodlim", "limrow", "limcol", "threads"):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise EvaluationError(f"Option {key!r} requires a finite integer value, got {val!r}", stmt.line)
                ival = int(val)
                if ival < 0:
                    raise EvaluationError(f"Option {key!r} must be non-negative, got {val!r}", stmt.line)
                val = ival
            elif key in ("optcr", "optca", "reslim"):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise EvaluationError(f"Option {key!r} requires a finite numeric value, got {val!r}", stmt.line)
                fval = float(val)
                if fval < 0.0:
                    raise EvaluationError(f"Option {key!r} must be non-negative, got {val!r}", stmt.line)
                val = fval

            self.ctx.options[key] = val

    def _clear_symbol(self, sym_name: str, op: str, line: int) -> None:
        self.ctx.assigned.add(self.ctx.resolve_set_name(sym_name))
        if sym_name in self.ctx.params:
            psym = self.ctx.params[sym_name]
            psym.values.clear()
            psym.eps_keys.clear()
            return
        if sym_name in self.ctx.sets or sym_name in self.ctx.aliases:
            ssym = self.ctx.resolve_set(sym_name)
            assert ssym is not None
            ssym.elements.clear()
            ssym.element_set.clear()
            ssym.element_descs.clear()
            return
        if sym_name in self.ctx.vars:
            vsym = self.ctx.vars[sym_name]
            vsym.level.clear()
            vsym.marginal.clear()
            vsym.lower.clear()
            vsym.upper.clear()
            return
        if sym_name in self.ctx.eqs:
            esym = self.ctx.eqs[sym_name]
            esym.level.clear()
            esym.marginal.clear()
            esym.lower.clear()
            esym.upper.clear()
            return
        raise EvaluationError(f"Cannot {op} undeclared symbol {sym_name!r}", line)

    def _exec_set_decl(self, stmt: ast.SetDecl) -> None:
        for item in stmt.items:
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            sym = self.ctx.sets.get(item.name)
            if sym is None:
                sym = SetSymbol(
                    name=item.name,
                    domain=item.domain,
                    description=item.description,
                )
                self.ctx.sets[item.name] = sym
            else:
                if item.domain and (not sym.domain or sym.domain == ["*"] * len(item.domain)):
                    sym.domain = item.domain
                    for existing_key in sym.elements:
                        self._validate_key(item.name, sym.domain, existing_key, item.line)
                if item.description:
                    sym.description = item.description
            if item.has_data:
                self._check_data_order(item.name, item.line)
                if self._mode("multi", item.line) == "r":
                    self._check_replaceable(sym, {entry.key for entry in item.elements}, item.line)
                    sym.elements.clear()
                    sym.element_set.clear()
                    sym.element_descs.clear()
                for entry in item.elements:
                    if sym.domain:
                        self._validate_key(item.name, sym.domain, entry.key, item.line)
                    sym.add(entry.key, entry.description)
            self._apply_loads(item.name)

    def _apply_loads(self, name: str) -> None:
        """Give a symbol what $load and compile-time code loaded, right after its declaration.

        GAMS loads while compiling, so every statement of the program sees the loaded records.
        """
        if name not in self._loads:
            return
        from opengams.gdx.context import store

        for load in self._loads.pop(name):
            store(self.ctx, name, load.symbol, load.symbol.records, self._labels, load.replace)

    def _check_data_order(self, name: str, line: int) -> None:
        """Data statements run in source order here, but before all other statements in GAMS."""
        if name in self.ctx.assigned and self._mode("multi", line):
            raise EvaluationError(
                f"Data statement for {name!r} under $onMulti[R] follows an assignment: GAMS would apply "
                "the data before the assignment, which is not supported",
                line,
            )

    def _check_replaceable(self, sym: SetSymbol, new_keys: set[tuple[str, ...]], line: int) -> None:
        """$onMultiR also drops removed elements from symbols over the set, which is not implemented."""
        if sym.element_set <= new_keys:
            return
        for other in (*self.ctx.sets.values(), *self.ctx.params.values(), *self.ctx.vars.values()):
            if other is not sym and any(self.ctx.resolve_set_name(d) == sym.name for d in other.domain):
                raise EvaluationError(
                    f"$onMultiR removes elements of set {sym.name!r}, the domain of {other.name!r}: not supported",
                    line,
                )

    def _exec_alias_decl(self, stmt: ast.AliasDecl) -> None:
        if len(stmt.names) < 2:
            raise EvaluationError("Alias requires at least 2 set names", stmt.line)
        roots: list[str] = []
        for nm in stmt.names:
            resolved = self.ctx.resolve_set_name(nm)
            if resolved in self.ctx.sets:
                roots.append(resolved)
        unique_roots = list(dict.fromkeys(roots))
        if not unique_roots:
            raise EvaluationError(
                f"Unknown set in Alias({', '.join(stmt.names)})",
                stmt.line,
            )
        if len(unique_roots) > 1:
            raise EvaluationError(
                f"Alias({', '.join(stmt.names)}) references multiple distinct sets",
                stmt.line,
            )
        root = unique_roots[0]
        for nm in stmt.names:
            if nm != root and self.ctx.resolve_set_name(nm) != root:
                self.ctx.aliases[nm] = root

    def _exec_scalar_decl(self, stmt: ast.ScalarDecl) -> None:
        for item in stmt.items:
            existing = self._redeclared(item, item.has_data)
            if existing is not None and item.value is None:
                continue
            sym = ParamSymbol(
                name=item.name,
                domain=[],
                description=item.description,
                is_scalar=True,
                has_initial_data=item.has_data,
            )
            val = item.value if item.value is not None else 0.0
            is_eps = item.is_eps
            overridden = False
            if item.name in self.param_overrides:
                ov = self.param_overrides[item.name]
                if not isinstance(ov, (int, float)):
                    raise EvaluationError(
                        f"Override for scalar {item.name!r} must be numeric, got {type(ov).__name__}",
                        item.line,
                    )
                val = float(ov)
                is_eps = False
                overridden = True
                self.ctx.applied_overrides.add(item.name)
                self._loads.pop(item.name, None)
            sym.set((), val, is_eps=is_eps)
            self.ctx.params[item.name] = sym
            self._apply_loads(item.name)
            if sym.has_initial_data or overridden:
                sym.has_initial_data = True
                self.ctx.initial_params[item.name] = sym.clone()

    def _parse_override_key(self, raw_k: Any, domain: list[str], line: int) -> tuple[str, ...]:
        expected_dim = self._domain_expanded_dim(domain, line) if domain else 0
        if expected_dim == 0:
            if raw_k in ("", (), []) or raw_k is None:
                return ()
            return (str(raw_k).strip().lower(),)
        if isinstance(raw_k, (tuple, list)):
            return tuple(str(p).strip().lower() for p in raw_k)
        raw_str = str(raw_k)
        if expected_dim == 1:
            return (raw_str.strip().lower(),)

        # Multi-dimensional parameter override key
        if "'" in raw_str or '"' in raw_str:
            try:
                tuples = _split_label_tuple(raw_str, line)
                if len(tuples) == 1 and len(tuples[0]) == expected_dim:
                    return tuples[0]
            except Exception:
                pass

        parts = tuple(p.strip().lower() for p in raw_str.split("."))
        if len(parts) == expected_dim:
            return parts

        # Handle dotted labels inside a multi-dimensional string key (e.g. "v1.0.c" for 2D domain)
        if len(parts) > expected_dim:
            dom_atomic = self._expand_domain_atomic(domain, line)
            dot_positions = [idx for idx, ch in enumerate(raw_str) if ch == "."]
            if len(dom_atomic) == expected_dim and len(dot_positions) >= expected_dim - 1:
                matches: list[tuple[str, ...]] = []
                for split_idxs in itertools.combinations(dot_positions, expected_dim - 1):
                    bounds = (-1,) + split_idxs + (len(raw_str),)
                    cand = tuple(
                        raw_str[bounds[k] + 1 : bounds[k + 1]].strip().lower()
                        for k in range(expected_dim)
                    )
                    valid = True
                    for dname, elem in zip(dom_atomic, cand):
                        if dname == "*":
                            continue
                        ssym = self.ctx.resolve_set(dname)
                        if ssym is not None and (elem,) not in ssym.element_set:
                            valid = False
                            break
                    if valid:
                        matches.append(cand)
                if len(matches) == 1:
                    return matches[0]
        return parts

    def _redeclared(self, item: Any, has_data: bool) -> Optional[ParamSymbol]:
        """The existing parameter that this declaration adds to, or None if it starts afresh.

        A declaration without data never changes the values; one with data adds under $onMulti.
        """
        existing = self.ctx.params.get(item.name)
        multi = self._mode("multi", item.line)
        if existing is None or (has_data and not multi):
            return None
        if has_data:
            self._check_data_order(item.name, item.line)
        domain = getattr(item, "domain", [])
        if domain and not existing.domain and not existing.values:
            return None  # "Parameter p; Parameter p(i);" supplies the domain later
        if domain and len(domain) != len(existing.domain):
            raise EvaluationError(f"Redeclaration of {item.name!r} changes its dimension", item.line)
        if multi == "r" and has_data:
            return None
        existing.description = existing.description or item.description
        existing.has_initial_data = existing.has_initial_data or has_data
        return existing

    def _exec_param_decl(self, stmt: ast.ParamDecl) -> None:
        for item in stmt.items:
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            sym = ParamSymbol(
                name=item.name,
                domain=item.domain,
                description=item.description,
                is_scalar=(len(item.domain) == 0),
                has_initial_data=item.has_data,
            )
            existing = self._redeclared(item, item.has_data)
            if existing is not None and not item.has_data:
                continue
            sym = existing or sym
            if item.has_data:
                for k, v in item.data.items():
                    self._validate_key(item.name, item.domain, k, item.line, is_scalar=sym.is_scalar)
                    sym.set(k, v, is_eps=(k in item.eps_keys))
            self.ctx.params[item.name] = sym
            self._apply_loads(item.name)
            # Apply MIRO/CLI parameter overrides if provided
            overridden = False
            if item.name in self.param_overrides:
                ov = self.param_overrides[item.name]
                if isinstance(ov, dict):
                    for raw_k, v in ov.items():
                        kt = self._parse_override_key(raw_k, item.domain, item.line)
                        self._validate_key(item.name, item.domain, kt, item.line, is_scalar=sym.is_scalar)
                        sym.set(kt, float(v))
                    overridden = True
                    self.ctx.applied_overrides.add(item.name)
                elif isinstance(ov, (int, float)) and not item.domain:
                    sym.set((), float(ov))
                    overridden = True
                    self.ctx.applied_overrides.add(item.name)
                else:
                    raise EvaluationError(
                        f"Incompatible override type for parameter {item.name!r}",
                        item.line,
                    )
            if sym.has_initial_data or overridden:
                sym.has_initial_data = True
                self.ctx.initial_params[item.name] = sym.clone()

    def _exec_table_decl(self, stmt: ast.TableDecl) -> None:
        if stmt.domain:
            self._validate_domain_sets(stmt.domain, stmt.line)
        sym = ParamSymbol(
            name=stmt.name,
            domain=stmt.domain,
            description=stmt.description,
            has_initial_data=True,
        )
        sym = self._redeclared(stmt, True) or sym
        for k, v in stmt.data.items():
            self._validate_key(stmt.name, stmt.domain, k, stmt.line)
            sym.set(k, v, is_eps=(k in stmt.eps_keys))
        self.ctx.params[stmt.name] = sym
        self._apply_loads(stmt.name)
        if stmt.name in self.param_overrides:
            ov = self.param_overrides[stmt.name]
            if not isinstance(ov, dict):
                raise EvaluationError(
                    f"Override for table {stmt.name!r} must be a dict",
                    stmt.line,
                )
            for raw_k, v in ov.items():
                kt = self._parse_override_key(raw_k, stmt.domain, stmt.line)
                self._validate_key(stmt.name, stmt.domain, kt, stmt.line)
                sym.set(kt, float(v))
            self.ctx.applied_overrides.add(stmt.name)
        self.ctx.initial_params[stmt.name] = sym.clone()

    def _exec_var_decl(self, stmt: ast.VarDecl) -> None:
        vtype = VarType(stmt.var_type)
        for item in stmt.items:
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            existing = self.ctx.vars.get(item.name)
            if existing is not None:
                # Re-declaring variable type (e.g. `Positive Variable x;` after `Variables x(i,j);`)
                existing.var_type = vtype
                if item.domain and not existing.domain:
                    existing.domain = item.domain
                if item.description and not existing.description:
                    existing.description = item.description
                vsym = existing
            else:
                vsym = VarSymbol(
                    name=item.name,
                    domain=item.domain,
                    var_type=vtype,
                    description=item.description,
                )
                self.ctx.vars[item.name] = vsym

            for key, attr, val in item.initial_attrs:
                self._validate_key(
                    vsym.name,
                    vsym.domain,
                    key,
                    item.line,
                    is_scalar=(len(vsym.domain) == 0),
                )
                if math.isnan(val):
                    raise EvaluationError(f"NaN is not allowed for {vsym.name}.{attr}", item.line)
                if attr == "fx" and not math.isfinite(val):
                    raise EvaluationError(
                        f"Variable bound {vsym.name}.fx must be finite, got {val}",
                        item.line,
                    )
                if attr == "l":
                    vsym.level[key] = val
                elif attr == "lo":
                    vsym.lower[key] = val
                elif attr == "up":
                    vsym.upper[key] = val
                elif attr == "fx":
                    vsym.lower[key] = val
                    vsym.upper[key] = val
                    vsym.level[key] = val
                elif attr == "m":
                    vsym.marginal[key] = val
                else:
                    raise EvaluationError(
                        f"Unknown variable attribute '.{attr}' on {vsym.name!r}",
                        item.line,
                    )
            self._apply_loads(item.name)

    def _exec_eq_decl(self, stmt: ast.EqDecl) -> None:
        for item in stmt.items:
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            self.ctx.eqs[item.name] = EqSymbol(
                name=item.name,
                domain=item.domain,
                description=item.description,
            )
            self._apply_loads(item.name)

    def _exec_eq_def(self, stmt: ast.EqDef) -> None:
        eq = self.ctx.eqs.get(stmt.name)
        if eq is None:
            # Auto-declare if omitted (convenient extension)
            if stmt.indices:
                self._validate_domain_sets(stmt.indices, stmt.line)
            eq = EqSymbol(name=stmt.name, domain=stmt.indices)
            self.ctx.eqs[stmt.name] = eq
        else:
            if stmt.indices:
                self._validate_domain_sets(stmt.indices, stmt.line)
            expected_dim = self._domain_expanded_dim(eq.domain, stmt.line)
            actual_dim = self._domain_expanded_dim(stmt.indices, stmt.line)
            if actual_dim != expected_dim:
                raise EvaluationError(
                    f"Equation {stmt.name!r} defined with index arity {actual_dim}, declared with {expected_dim}",
                    stmt.line,
                )
            self._validate_eq_def_domains(stmt.name, eq.domain, stmt.indices, stmt.line)
        eq.definition = stmt

    def _exec_model_decl(self, stmt: ast.ModelDecl) -> None:
        items = stmt.items if stmt.items else [
            ast.ModelDeclItem(
                line=stmt.line,
                name=stmt.name,
                description=stmt.description,
                equations=stmt.equations,
                excluded_equations=stmt.excluded_equations,
            )
        ]
        for item in items:
            self.ctx.models[item.name] = ModelSymbol(
                name=item.name,
                description=item.description,
                equations=list(item.equations),
                excluded_equations=list(item.excluded_equations),
            )

    def _exec_gdx(self, stmt: ast.GdxStmt) -> None:
        if not self.allow_file_io:
            raise EvaluationError(
                f"execute_{stmt.action} is disabled in restricted/Studio mode",
                stmt.line,
            )
        if self.check_only and stmt.action == "unload":
            return
        with self._errors(stmt.line):
            if stmt.action == "unload":
                from opengams.gdx.context import unload

                unload(self.ctx, self._path(default_extension(stmt.filename)), self._labels, stmt.items,
                       wants_compression(self._env))
            else:
                self._load(stmt, strict=stmt.action == "loaddc")

    def _load(self, stmt: ast.GdxStmt, strict: bool) -> None:
        path = self._find_file(default_extension(stmt.filename))
        if path is None:
            raise OpenGAMSError(f"File not found: {stmt.filename}")
        file = open_data(path)
        try:
            items, new = stmt.items, []
            if not items:
                known = [s for s in file.symbols.values() if s.kind != "alias"]
                items = [LoadItem(s.name, s.name) for s in known]
                new = [s for s in known if self._kind_of(s.name) is None]
            self._store_all(items, lambda item, kind, dim: (select(file, item, kind, dim), strict, True),
                            f"execute_{stmt.action}", new)
        finally:
            file.close()

    def _store_all(
        self,
        items: list[LoadItem],
        fetch: Callable[[LoadItem, str, Optional[int]], tuple[GdxSymbol, bool, bool]],
        what: str,
        new: Sequence[GdxSymbol] = (),
    ) -> None:
        """Check the records of all items, then store them: a failure changes nothing.

        ``fetch`` gives an item's records, whether the domain is enforced, and whether they
        replace the old ones. ``new`` symbols are declared first.
        """
        from opengams.gdx.context import check_declarable, declare, store

        fresh = {symbol.name.lower(): symbol for symbol in new}
        for symbol in new:
            check_declarable(symbol)
        sets: dict[str, tuple[int, set[Key]]] = {}  # dimension and elements after this load
        staged: list[tuple[str, GdxSymbol, dict[Key, Any], bool]] = []
        messages: list[str] = []
        for item in domains_first(items, self.ctx.resolve_set_name, self._get_symbol_domain):
            name = self.ctx.resolve_set_name(item.target)
            if name in fresh:
                kind, dim = fresh[name].kind, None
            else:
                kind, dim = self._kind_of(name) or "", self._dimension_of(name, sets)
            if not kind:
                raise OpenGAMSError(f"{item.target!r} is not a declared set, parameter, variable or equation")
            symbol, strict, replace = fetch(item, kind, dim)
            records, dropped = self._in_domain(symbol, name, strict, sets)
            if dropped:
                messages.append(f"{what} {item.target}: {dropped} record(s) outside the domain left out")
            if kind == "set":
                elements = {tuple(map(str.lower, key)) for key in records}
                if not replace:
                    elements |= sets[name][1] if name in sets else self.ctx.sets[name].element_set
                sets[name] = (symbol.dim, elements)
            staged.append((name, symbol, records, replace))
        for symbol in new:
            declare(self.ctx, symbol)
        for name, symbol, records, replace in staged:
            store(self.ctx, name, symbol, records, self._labels, replace)
            self.ctx.assigned.add(name)
        for message in messages:
            self._print(message)

    def _in_domain(
        self, symbol: GdxSymbol, name: str, strict: bool, sets: Mapping[str, tuple[int, set[Key]]]
    ) -> tuple[dict[Key, Any], int]:
        """Records inside the declared domain of ``name``; ``sets`` holds sets about to change."""
        members: list[Optional[tuple[int, set[Key]]]] = []
        for domain in self._get_symbol_domain(name):
            elements = self.ctx.resolve_set(domain) if domain != "*" else None
            if elements is None:
                members.append(None)
            else:
                members.append(sets.get(elements.name) or (self.ctx.dimension([domain], sets), elements.element_set))
        return in_domain(symbol, name, members, strict)

    def _kind_of(self, name: str) -> Optional[str]:
        name = self.ctx.resolve_set_name(name)
        kinds = (("set", self.ctx.sets), ("par", self.ctx.params), ("var", self.ctx.vars), ("equ", self.ctx.eqs))
        return next((kind for kind, symbols in kinds if name in symbols), None)

    def _dimension_of(self, name: str, sets: Mapping[str, tuple[int, set[Key]]]) -> Optional[int]:
        """Dimension of a declared symbol; None for a set declared without domain and still empty."""
        domain = self._get_symbol_domain(name)
        if domain or name not in self.ctx.sets:
            return self.ctx.dimension(domain, sets)
        elements = self.ctx.sets[name].elements
        return len(elements[0]) if elements else None

    # ------------------------------------------------------------------
    # Files and external code
    # ------------------------------------------------------------------

    @functools.cached_property
    def _labels(self) -> dict[str, str]:
        """Unique elements in the order GAMS would list them: lower case -> spelling."""
        return dict(self._source_labels())

    @contextmanager
    def _errors(self, line: int) -> Iterator[None]:
        """Give errors of the data layer and of embedded code their source line."""
        try:
            yield
        except EvaluationError:
            raise
        except OpenGAMSError as exc:
            line += getattr(exc, "embedded_line", None) or 0
            if isinstance(exc, NotSupportedError):
                raise NotSupportedError(exc.message, line) from exc
            raise EvaluationError(exc.message if isinstance(exc, SourceError) else str(exc), line) from exc

    def _path(self, name: str) -> str:
        if os.sep == "/":
            name = name.replace("\\", "/")
        return os.path.join(self.base_dir, name)

    def _find_file(self, name: str) -> Optional[str]:
        found = ignore_case(self._path(name))
        return found if found is not None and os.path.isfile(found) else None

    def _print(self, message: str) -> None:
        self.ctx.log.append(message)
        logger.info("%s", message)

    def _require_exec(self, what: str, line: int) -> None:
        if not (self.allow_exec and self.allow_file_io):
            raise EvaluationError(
                f"{what} runs external code and is disabled by default: "
                "pass --allow-exec (allow_exec=True) to permit it. It is never available in Studio",
                line,
            )

    def _exec_execute(self, stmt: ast.ExecuteStmt) -> None:
        self._require_exec("execute", stmt.line)
        if self.check_only:
            return
        with self._errors(stmt.line):
            self.errorlevel, output = run_command(
                stmt.command, os.path.abspath(self.base_dir), self._env, self._find_file
            )
        if output:
            self._print(output)
        if self.errorlevel and stmt.check:
            raise EvaluationError(f"execute failed with return code {self.errorlevel}: {stmt.command}", stmt.line)

    def _exec_embedded(self, stmt: ast.EmbeddedCodeStmt) -> None:
        self._require_exec("embeddedCode", stmt.line)
        block = stmt.block
        assert block is not None
        if self.check_only:
            return
        from opengams.gdx.context import ContextStore

        with self._errors(stmt.line):
            if block.language:
                if block.language.lower() != "python":
                    raise NotSupportedError(f"Embedded code for {block.language} is not supported (#21)")
                self._session = EmbeddedPython(
                    ContextStore(self.ctx, self._labels), os.path.abspath(self.base_dir), scratch_dir(),
                    log=self._print, find_file=self._find_file,
                )
            elif self._session is None:
                raise OpenGAMSError("continueEmbeddedCode without a preceding pauseEmbeddedCode")
            session = self._session
            for key, value in session.run(block.body, self._env, args=block.args).items():
                self._env.pop(key, None)
                self._env[key] = value
            def written(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, bool]:
                merge, check = session.options(item.target)
                return session.output(item.target), check == "checked", merge != "merge"

            self._store_all(block.outputs, written, "embeddedCode")
            if not block.pause:
                self._session = None

    # ------------------------------------------------------------------
    # Assignments, Loops, Displays
    # ------------------------------------------------------------------

    def _is_eps_expr(self, expr: ast.Expr, env: IndexEnv) -> bool:
        if isinstance(expr, ast.NumberLit):
            return expr.is_eps
        if isinstance(expr, ast.SymbolRef) and expr.attr is None and expr.name in self.ctx.params:
            key = self._resolve_index_tuple(expr.indices, env)
            if key is None:
                return False
            return key in self.ctx.params[expr.name].eps_keys
        if isinstance(expr, ast.DollarCond):
            return self._eval_cond(expr.cond, env) and self._is_eps_expr(expr.expr, env)
        return False

    def _exec_assign(self, stmt: ast.AssignStmt, env: IndexEnv) -> None:
        ref = stmt.target
        name = ref.name
        attr = ref.attr

        # Model attribute assignment (e.g. m.optcr = 0; m.reslim = 5; m.iterlim = 100;)
        if name in self.ctx.models and attr is not None:
            if ref.indices:
                raise EvaluationError(f"Model attribute {name}.{attr} cannot be indexed", stmt.line)
            if attr not in MODEL_OPTION_ATTRS:
                raise EvaluationError(f"Unknown assignable model attribute '.{attr}' on {name!r}", stmt.line)
            if stmt.cond is not None and not self._eval_cond(stmt.cond, env):
                return
            val = self._eval_numeric(stmt.expr, env)
            if not math.isfinite(val):
                raise EvaluationError(f"Model attribute {name}.{attr} must be finite, got {val}", stmt.line)
            self.ctx.models[name].options[attr] = val
            return

        # Verify target symbol exists and check target kind
        if name in self.ctx.vars:
            if attr is None:
                raise EvaluationError(
                    f"Cannot assign directly to variable {name!r}; use .{name}.l, .lo, .up, .fx, or .m",
                    stmt.line,
                )
            if attr not in ("l", "lo", "up", "fx", "m"):
                raise EvaluationError(f"Unknown variable attribute '.{attr}' on {name!r}", stmt.line)
            target_kind = "var"
        elif name in self.ctx.params:
            if attr is not None:
                raise EvaluationError(f"Parameter {name!r} does not support attribute '.{attr}'", stmt.line)
            target_kind = "param"
        elif name in self.ctx.sets:
            if attr is not None:
                raise EvaluationError(f"Set {name!r} does not support attribute '.{attr}'", stmt.line)
            target_kind = "set"
        else:
            raise EvaluationError(f"Cannot assign to undeclared symbol {name!r}", stmt.line)

        self.ctx.assigned.add(name)

        # Determine free index variables in target indices
        free_indices: list[tuple[str, str]] = []  # (idx_var_name, set_name)
        target_domain = self._get_symbol_domain(name)

        for pos, idx_arg in enumerate(ref.indices):
            if idx_arg.is_literal:
                continue
            if isinstance(idx_arg.expr, ast.SymbolRef):
                iname = idx_arg.expr.name
                if iname not in env:
                    sname = self._infer_set_for_index(iname, target_domain, pos, idx_arg.line or stmt.line)
                    if not any(fi[0] == iname for fi in free_indices):
                        free_indices.append((iname, sname))

        # GAMS parallel RHS-first semantics: evaluate ALL (key, val, is_eps) pairs first into staging!
        staged_updates: list[tuple[tuple[str, ...], float, bool]] = []
        for combo_env in self._iterate_bindings(free_indices, env):
            if stmt.cond is not None:
                if not self._eval_cond(stmt.cond, combo_env):
                    continue
            key = self._resolve_index_tuple(ref.indices, combo_env)
            if key is None:
                continue  # Out-of-bounds lag/lead -> skipped in GAMS

            # Validate arity & domain membership on target key
            if target_kind == "var":
                vsym = self.ctx.vars[name]
                self._validate_key(name, vsym.domain, key, stmt.line, is_scalar=(len(vsym.domain) == 0))
            elif target_kind == "param":
                psym = self.ctx.params[name]
                self._validate_key(name, psym.domain, key, stmt.line, is_scalar=psym.is_scalar)
            elif target_kind == "set":
                ssym = self.ctx.sets[name]
                if ssym.domain:
                    self._validate_key(name, ssym.domain, key, stmt.line)
                elif ssym.elements and len(key) != len(ssym.elements[0]):
                    raise EvaluationError(
                        f"Index arity mismatch for set {name!r}: expected {len(ssym.elements[0])}, got {len(key)}",
                        stmt.line,
                    )

            val = self._eval_numeric(stmt.expr, combo_env) + 0.0  # -0.0 would mean EPS in a GDX file
            is_eps = self._is_eps_expr(stmt.expr, combo_env) if target_kind == "param" else False

            if target_kind == "var":
                if math.isnan(val):
                    raise EvaluationError(f"NaN is not allowed for {name}.{attr}", stmt.line)
                if attr == "fx" and not math.isfinite(val):
                    raise EvaluationError(f"Variable bound {name}.fx must be finite, got {val}", stmt.line)

            staged_updates.append((key, val, is_eps))

        # Commit all staged updates after RHS evaluation completes
        if target_kind == "var":
            vsym = self.ctx.vars[name]
            for key, val, _ in staged_updates:
                if attr == "l":
                    vsym.level[key] = val
                elif attr == "lo":
                    vsym.lower[key] = val
                elif attr == "up":
                    vsym.upper[key] = val
                elif attr == "fx":
                    vsym.lower[key] = val
                    vsym.upper[key] = val
                    vsym.level[key] = val
                elif attr == "m":
                    vsym.marginal[key] = val
        elif target_kind == "param":
            psym = self.ctx.params[name]
            for key, val, is_eps in staged_updates:
                psym.set(key, val, is_eps=is_eps)
        elif target_kind == "set":
            ssym = self.ctx.sets[name]
            for key, val, _ in staged_updates:
                if abs(val) > 1e-12:
                    ssym.add(key)
                else:
                    ssym.remove(key)

    def _exec_loop(self, stmt: ast.LoopStmt, env: IndexEnv) -> None:
        for loop_env in self._iterate_domain_spec(stmt.domain, env):
            for body_stmt in stmt.body:
                self._exec_stmt(body_stmt, loop_env)

    def _exec_display(self, stmt: ast.DisplayStmt, env: IndexEnv) -> None:
        for item in stmt.items:
            if isinstance(item, ast.StringLit):
                self.ctx.displays.append(DisplayRecord(stmt.line, "", item.value, dim=0))
            elif isinstance(item, ast.SymbolRef) and not item.indices:
                rec = self._format_symbol_for_display(item, stmt.line)
                self.ctx.displays.append(rec)
            else:
                val = self._eval_numeric(item, env)
                self.ctx.displays.append(DisplayRecord(stmt.line, "expr", val, dim=0))

    def _format_symbol_for_display(self, ref: ast.SymbolRef, line: int) -> DisplayRecord:
        name = ref.name
        attr = ref.attr
        label = f"{name}.{attr}" if attr else name

        if name in self.ctx.vars:
            v = self.ctx.vars[name]
            if attr == "fx":
                table = {
                    k: lo
                    for k, lo in v.lower.items()
                    if k in v.upper and v.upper[k] == lo
                }
            else:
                table = {
                    "l": v.level,
                    "m": v.marginal,
                    "lo": v.lower,
                    "up": v.upper,
                    None: v.level,
                }.get(attr, v.level)
            if not v.domain:
                return DisplayRecord(line, label, table.get((), 0.0), dim=0)
            return DisplayRecord(line, label, dict(table), dim=self._domain_expanded_dim(v.domain, line))

        if name in self.ctx.eqs:
            eq = self.ctx.eqs[name]
            table = {"l": eq.level, "m": eq.marginal, None: eq.level}.get(attr, eq.level)
            if not eq.domain:
                return DisplayRecord(line, label, table.get((), 0.0), dim=0)
            return DisplayRecord(line, label, dict(table), dim=self._domain_expanded_dim(eq.domain, line))

        if name in self.ctx.params:
            p = self.ctx.params[name]
            if not p.domain:
                return DisplayRecord(line, label, p.get(()), dim=0)
            return DisplayRecord(line, label, dict(p.values), dim=self._domain_expanded_dim(p.domain, line))

        if name in self.ctx.models and attr:
            m = self.ctx.models[name]
            val = self._get_model_attr(m, attr, line)
            return DisplayRecord(line, label, val, dim=0)

        if name in self.ctx.sets:
            s = self.ctx.sets[name]
            return DisplayRecord(line, label, [e for e in s.elements], dim=self.ctx.set_dimension(s))

        raise EvaluationError(f"Unknown symbol {name!r} in display statement", line)

    # ------------------------------------------------------------------
    # Model Instantiation & Solve Execution
    # ------------------------------------------------------------------

    def instantiate_model(
        self,
        model_name: str,
        problem_type_str: str = "lp",
        sense_str: str = "minimizing",
        objective_var: str = "",
    ) -> OptimizationProblem:
        """Algebraically expand a declared Model into a solver-independent OptimizationProblem."""
        m = self.ctx.models.get(model_name.lower())
        if m is None:
            raise ModelError(f"Undeclared model {model_name!r}")

        is_cns = problem_type_str.lower() == "cns"
        obj_name = objective_var.lower()
        if is_cns:
            if obj_name:
                raise ModelError(f"CNS model {model_name!r} cannot have an objective variable")
        elif obj_name not in self.ctx.vars:
            raise ModelError(f"Objective variable {objective_var!r} is not declared")
        elif self.ctx.vars[obj_name].domain:
            raise ModelError(f"Objective variable {objective_var!r} must be a scalar variable")

        # Validate excluded equations
        excluded_set: set[str] = set()
        for ex in m.excluded_equations:
            if ex not in self.ctx.eqs:
                raise ModelError(f"Model {model_name!r} excludes unknown equation {ex!r}")
            excluded_set.add(ex)

        # Determine which equations are included in this model
        if "all" in m.equations:
            for en in m.equations:
                if en != "all" and en not in self.ctx.eqs:
                    raise ModelError(f"Model {model_name!r} references unknown equation {en!r}")
            eq_names = [
                en for en, es in self.ctx.eqs.items()
                if es.definition is not None and en not in excluded_set
            ]
        else:
            eq_names = []
            for en in m.equations:
                if en in excluded_set:
                    continue
                if en not in self.ctx.eqs:
                    raise ModelError(f"Model {model_name!r} references unknown equation {en!r}")
                if self.ctx.eqs[en].definition is None:
                    raise ModelError(f"Equation {en!r} declared but never defined with '..'")
                if en not in eq_names:
                    eq_names.append(en)

        # Variable registry (allocated lazily as referenced by equations, plus objective var first)
        var_list: list[VariableIR] = []
        var_map: dict[tuple[str, tuple[str, ...]], int] = {}

        def get_or_add_var(vname: str, key: tuple[str, ...]) -> int:
            vk = (vname, key)
            if vk in var_map:
                return var_map[vk]
            vsym = self.ctx.vars[vname]
            lo, up = vsym.effective_bounds(key)
            init_val = vsym.level.get(key, 0.0)
            if math.isfinite(lo) and init_val < lo:
                init_val = lo
            if math.isfinite(up) and init_val > up:
                init_val = up
            col = len(var_list)
            var_list.append(
                VariableIR(
                    col=col,
                    symbol=vname,
                    indices=key,
                    var_type=vsym.var_type,
                    lower=lo,
                    upper=up,
                    initial=init_val,
                    description=vsym.description,
                )
            )
            var_map[vk] = col
            return col

        # Ensure objective variable exists at column 0 (CNS has none)
        obj_col = -1 if is_cns else get_or_add_var(obj_name, ())

        # Expand every equation over its index domain with endogenous-var numeric guard active
        equations_ir: list[EquationIR] = []
        prev_guard = self._in_equation_generation
        self._in_equation_generation = True
        try:
            for en in eq_names:
                esym = self.ctx.eqs[en]
                edef = esym.definition
                assert edef is not None

                # Validate definition domain compatibility and determine bindings
                self._validate_eq_def_domains(en, esym.domain, edef.indices, edef.line)
                bindings: list[tuple[str, str]] = []
                for pos, idx_name in enumerate(edef.indices):
                    sname = self._infer_set_for_index(idx_name, esym.domain, pos, edef.line)
                    bindings.append((idx_name, sname))

                for eq_env in self._iterate_bindings(bindings, {}):
                    if edef.cond is not None:
                        if not self._eval_cond(edef.cond, eq_env):
                            continue

                    eq_key_parts: list[str] = []
                    for idx in edef.indices:
                        eq_key_parts.extend(eq_env[idx][1])
                    eq_key = tuple(eq_key_parts)
                    if esym.domain:
                        self._validate_key(en, esym.domain, eq_key, edef.line)

                    lhs_expr = self._eval_symbolic(edef.lhs, eq_env, get_or_add_var)
                    rhs_expr = self._eval_symbolic(edef.rhs, eq_env, get_or_add_var)
                    diff = sym_sub(lhs_expr, rhs_expr)

                    row = len(equations_ir)
                    sense = EqSense(edef.sense)

                    if isinstance(diff, AffineExpr):
                        diff.prune()
                        rhs_val = 0.0 if diff.const == 0.0 else -diff.const
                        equations_ir.append(
                            EquationIR(
                                row=row,
                                symbol=en,
                                indices=eq_key,
                                sense=sense,
                                linear_coeffs=dict(diff.coeffs),
                                rhs=rhs_val,
                                is_linear=True,
                                description=esym.description,
                            )
                        )
                    else:
                        assert isinstance(diff, NLNode)
                        nl_node = diff
                        # Preserve pure constant RHS for accurate GAMS listing & activity levels
                        nl_rhs = 0.0
                        if isinstance(rhs_expr, AffineExpr) and rhs_expr.is_constant():
                            nl_rhs = 0.0 if rhs_expr.const == 0.0 else rhs_expr.const

                        def _make_eval(node: NLNode) -> Callable[[list[float]], tuple[float, dict[int, float]]]:
                            return lambda x_vec: node.eval_and_grad(x_vec)

                        equations_ir.append(
                            EquationIR(
                                row=row,
                                symbol=en,
                                indices=eq_key,
                                sense=sense,
                                linear_coeffs={},
                                rhs=nl_rhs,
                                is_linear=False,
                                nl_node=nl_node,
                                nl_eval=_make_eval(nl_node),
                                description=esym.description,
                                expr_text="<nonlinear expression>",
                            )
                        )
        finally:
            self._in_equation_generation = prev_guard

        # Populate human-readable equation text (skip expensive rendering for huge nonlinear DAGs)
        var_names = [v.full_name for v in var_list]
        for eq in equations_ir:
            if eq.is_linear:
                eq.expr_text = format_affine_equation(eq.linear_coeffs, eq.rhs, eq.sense.value, var_names)
            elif eq.nl_node is not None:
                n_vars, n_nodes = _nl_preview_stats(eq.nl_node, max_nodes=250)
                if n_vars <= 50 and n_nodes <= 250:
                    eq.expr_text = f"{eq.nl_node.to_gams_str(var_names)} {eq.sense.value} 0"
                else:
                    eq.expr_text = "<nonlinear expression>"

        # Map problem type strictly (no silent MINLP -> NLP coercion)
        try:
            ptype = ProblemType(problem_type_str.lower())
        except ValueError as exc:
            raise ModelError(f"Unsupported model type {problem_type_str!r}") from exc

        # RMIP relaxes discrete variables to continuous
        if ptype == ProblemType.RMIP:
            for v in var_list:
                if v.var_type in (VarType.BINARY, VarType.INTEGER):
                    v.var_type = VarType.POSITIVE

        sense_enum = ObjSense.MIN if sense_str.lower().startswith("min") else ObjSense.MAX
        merged_options = dict(self.ctx.options)
        merged_options.update(m.options)

        problem = OptimizationProblem(
            model_name=model_name.lower(),
            problem_type=ptype,
            sense=sense_enum,
            objective_var=obj_name,
            objective_col=obj_col,
            variables=var_list,
            equations=equations_ir,
            options=merged_options,
        )
        validate_problem(problem)
        return problem

    def _exec_solve(self, stmt: ast.SolveStmt) -> None:
        problem = self.instantiate_model(
            model_name=stmt.model_name,
            problem_type_str=stmt.problem_type,
            sense_str=stmt.sense,
            objective_var=stmt.objective,
        )
        msym = self.ctx.models[stmt.model_name]
        msym.last_problem = problem

        if self.check_only:
            self._had_skipped_solve = True
            result = SolveResult(
                solver_name="check-only",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.NO_SOLUTION,
                message="Model checked (solve skipped)",
            )
            msym.last_result = result
            self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))
            return

        # Pick solver override: CLI forced_solver > GAMS option <problem_type> > default registry
        solver_pref = self.forced_solver or problem.options.get(problem.problem_type.value)
        if self.solve_callback is not None:
            result = self.solve_callback(problem, str(solver_pref) if solver_pref else None)
        else:
            from opengams.solvers.registry import solve_problem

            result = solve_problem(problem, solver_name=str(solver_pref) if solver_pref else None)

        msym.last_result = result
        self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))

        # Write solution back into symbol tables (.l, .m), or clear stale values on failed solves
        if result.has_feasible_solution and result.primal:
            for v in problem.variables:
                vsym = self.ctx.vars[v.symbol]
                vsym.level[v.indices] = result.primal[v.col] + 0.0
                if result.reduced_costs and v.col < len(result.reduced_costs):
                    vsym.marginal[v.indices] = result.reduced_costs[v.col] + 0.0
                else:
                    vsym.marginal.pop(v.indices, None)

            for eq in problem.equations:
                esym = self.ctx.eqs[eq.symbol]
                if result.equation_levels and eq.row < len(result.equation_levels):
                    esym.level[eq.indices] = result.equation_levels[eq.row] + 0.0
                else:
                    esym.level.pop(eq.indices, None)
                if result.duals and eq.row < len(result.duals):
                    esym.marginal[eq.indices] = result.duals[eq.row] + 0.0
                else:
                    esym.marginal.pop(eq.indices, None)
        else:
            # Clear stale primal/dual values when solve returns no feasible solution
            for v in problem.variables:
                vsym = self.ctx.vars[v.symbol]
                vsym.level.pop(v.indices, None)
                vsym.marginal.pop(v.indices, None)
            for eq in problem.equations:
                esym = self.ctx.eqs[eq.symbol]
                esym.level.pop(eq.indices, None)
                esym.marginal.pop(eq.indices, None)

        for eq in problem.equations:
            esym = self.ctx.eqs[eq.symbol]
            # Record equation bounds for reporting
            if eq.sense == EqSense.EQ:
                esym.lower[eq.indices] = eq.rhs
                esym.upper[eq.indices] = eq.rhs
            elif eq.sense == EqSense.LE:
                esym.lower[eq.indices] = -INF
                esym.upper[eq.indices] = eq.rhs
            elif eq.sense == EqSense.GE:
                esym.lower[eq.indices] = eq.rhs
                esym.upper[eq.indices] = INF

    # ------------------------------------------------------------------
    # Domain & Indexing helpers
    # ------------------------------------------------------------------

    def _get_symbol_domain(self, name: str) -> list[str]:
        if name in self.ctx.params:
            return self.ctx.params[name].domain
        if name in self.ctx.vars:
            return self.ctx.vars[name].domain
        if name in self.ctx.eqs:
            return self.ctx.eqs[name].domain
        if name in self.ctx.sets:
            return self.ctx.sets[name].domain
        return []

    def _validate_domain_sets(self, domain: list[str], line: int = 0) -> None:
        for d in domain:
            if d == "*":
                continue
            if self.ctx.resolve_set(d) is None:
                raise EvaluationError(f"Unknown domain set {d!r}", line)

    def _domain_expanded_dim(self, domain: list[str], line: int = 0) -> int:
        total = 0
        for d in domain:
            if d == "*":
                total += 1
            else:
                ssym = self.ctx.resolve_set(d)
                if ssym is None:
                    raise EvaluationError(f"Unknown domain set {d!r}", line)
                total += self.ctx.set_dimension(ssym)
        return total

    def _expand_domain_atomic(self, domain: list[str], line: int = 0) -> list[str]:
        """Expand a domain list (possibly containing multi-dim sets) into per-coordinate set names."""
        out: list[str] = []
        todo = [(d, 0) for d in reversed(domain)]  # not recursive: chains may be very long
        while todo:
            d, dim = todo.pop()
            if d == "*":
                out.append("*")
                continue
            ssym = self.ctx.resolve_set(d)
            if ssym is None:
                raise EvaluationError(f"Unknown domain set {d!r}", line)
            dim = dim or self.ctx.set_dimension(ssym)
            if dim <= 1:
                out.append(ssym.name)
            elif ssym.domain:
                # an only parent has the same size, so a chain is measured once
                todo.extend((p, dim if len(ssym.domain) == 1 else 0) for p in reversed(ssym.domain))
            else:
                out.extend([ssym.name] * dim)
        return out

    def _is_set_compatible_with_domain(self, idx_set_name: str, declared_dom_name: str) -> bool:
        """Return True if idx_set_name is the same set, an alias, a declared subset of declared_dom_name, or '*'."""
        if declared_dom_name == "*":
            return True
        idx_canon = self.ctx.resolve_set_name(idx_set_name)
        dom_canon = self.ctx.resolve_set_name(declared_dom_name)
        if idx_canon == dom_canon:
            return True

        visited: set[str] = {idx_canon}
        cur = self.ctx.sets.get(idx_canon)
        while cur is not None and len(cur.domain) == 1:
            parent = cur.domain[0]
            if parent == "*":
                break
            parent_canon = self.ctx.resolve_set_name(parent)
            if parent_canon == dom_canon:
                return True
            if parent_canon in visited:
                break
            visited.add(parent_canon)
            cur = self.ctx.sets.get(parent_canon)
        return False

    def _validate_eq_def_domains(
        self,
        eq_name: str,
        declared_domain: list[str],
        def_indices: list[str],
        line: int = 0,
    ) -> None:
        """Validate that equation definition index sets are compatible with declared equation domain."""
        if not declared_domain:
            return
        if len(def_indices) == len(declared_domain):
            pairs = list(zip(def_indices, declared_domain))
        else:
            def_atomic = self._expand_domain_atomic(def_indices, line)
            decl_atomic = self._expand_domain_atomic(declared_domain, line)
            pairs = list(zip(def_atomic, decl_atomic))

        for pos, (idx_name, decl_name) in enumerate(pairs):
            if decl_name == "*":
                continue
            if not self._is_set_compatible_with_domain(idx_name, decl_name):
                raise EvaluationError(
                    f"Domain mismatch in equation {eq_name!r} at position {pos + 1}: "
                    f"index set {idx_name!r} is not compatible with declared domain {decl_name!r}",
                    line,
                )

    def _validate_key(
        self,
        symbol_name: str,
        domain: list[str],
        key: tuple[str, ...],
        line: int = 0,
        is_scalar: bool = False,
    ) -> None:
        """Strictly validate index arity AND declared domain set membership."""
        if is_scalar or not domain:
            if len(key) != 0:
                raise EvaluationError(
                    f"Index arity mismatch for scalar {symbol_name!r}: expected 0, got {len(key)}",
                    line,
                )
            return

        expected_dim = self._domain_expanded_dim(domain, line)
        if len(key) != expected_dim:
            raise EvaluationError(
                f"Index arity mismatch for {symbol_name!r}: expected {expected_dim}, got {len(key)}",
                line,
            )

        offset = 0
        for d in domain:
            if d == "*":
                offset += 1
                continue
            ssym = self.ctx.resolve_set(d)
            if ssym is None:
                raise EvaluationError(f"Unknown domain set {d!r} for {symbol_name!r}", line)
            kdim = self.ctx.set_dimension(ssym)
            sub = key[offset : offset + kdim]
            if sub not in ssym.element_set:
                raise EvaluationError(
                    f"Domain violation for {symbol_name!r}: {'.'.join(sub)!r} is not a member of set {d!r}",
                    line,
                )
            offset += kdim

    def _infer_set_for_index(
        self,
        idx_name: str,
        declared_domain: list[str],
        pos: int,
        line: int = 0,
    ) -> str:
        resolved = self.ctx.resolve_set(idx_name)
        if resolved is not None:
            return resolved.name
        raise EvaluationError(
            f"Uncontrolled or undeclared set/index {idx_name!r} (quote literal labels like '{idx_name}')",
            line,
        )

    def _iterate_bindings(
        self,
        bindings: list[tuple[str, str]],
        base_env: IndexEnv,
    ) -> list[IndexEnv]:
        if not bindings:
            return [dict(base_env)]

        seen_local: set[str] = set()
        member_lists: list[list[tuple[str, ...]]] = []
        for idx_name, sname in bindings:
            if idx_name in base_env:
                raise EvaluationError(f"Duplicate controlling index {idx_name!r} (already controlled in outer scope)")
            if idx_name in seen_local:
                raise EvaluationError(f"Duplicate controlling index {idx_name!r}")
            seen_local.add(idx_name)
            ssym = self.ctx.resolve_set(sname)
            if ssym is None:
                raise EvaluationError(f"Unknown set {sname!r} for index {idx_name!r}")
            member_lists.append(ssym.elements)

        results: list[IndexEnv] = []
        for prod_tuple in itertools.product(*member_lists):
            new_env = dict(base_env)
            for (idx_name, sname), elem_tup in zip(bindings, prod_tuple):
                new_env[idx_name] = (sname, elem_tup)
            results.append(new_env)
        return results

    def _iterate_domain_spec(
        self,
        dom: ast.DomainSpec,
        base_env: IndexEnv,
    ) -> list[IndexEnv]:
        # Special case: explicit multi-dim set relation e.g. sum(arc(i,j), ...)
        if dom.set_ref is not None:
            rel_set = self.ctx.resolve_set(dom.set_ref)
            if rel_set is None:
                raise EvaluationError(f"Unknown relation set {dom.set_ref!r}", dom.line)
            rel_arity = self.ctx.set_dimension(rel_set)
            if rel_arity != len(dom.indices):
                raise EvaluationError(
                    f"Relation set {dom.set_ref!r} has arity {rel_arity}, got {len(dom.indices)}",
                    dom.line,
                )

            rel_dom_atomic = self._expand_domain_atomic(rel_set.domain, dom.line) if rel_set.domain else []
            resolved_idx_info: list[tuple[str, str, Optional[SetSymbol]]] = []
            for pos, idx_name in enumerate(dom.indices):
                idx_set = self.ctx.resolve_set(idx_name)
                if idx_set is None and idx_name not in base_env:
                    raise EvaluationError(
                        f"Undeclared set or index {idx_name!r} in relation domain "
                        f"{dom.set_ref}({', '.join(dom.indices)})",
                        dom.line,
                    )
                idx_set_name = idx_set.name if idx_set is not None else base_env[idx_name][0]
                if rel_dom_atomic and pos < len(rel_dom_atomic):
                    decl_dom = rel_dom_atomic[pos]
                    if decl_dom != "*":
                        compat = (
                            self._is_set_compatible_with_domain(idx_set_name, decl_dom)
                            or self._is_set_compatible_with_domain(decl_dom, idx_set_name)
                        )
                        if not compat:
                            raise EvaluationError(
                                f"Domain mismatch in relation {dom.set_ref}({', '.join(dom.indices)}): "
                                f"index {idx_name!r} is incompatible with declared domain {decl_dom!r}",
                                dom.line,
                            )
                resolved_idx_info.append((idx_name, idx_set_name, idx_set))

            out: list[IndexEnv] = []
            for tup in rel_set.elements:
                if len(tup) != len(dom.indices):
                    continue
                new_env = dict(base_env)
                conflict = False
                for (idx_name, sname, idx_set), elem in zip(resolved_idx_info, tup):
                    if idx_name in new_env and new_env[idx_name][1] != (elem,):
                        conflict = True
                        break
                    if idx_name not in base_env and idx_set is not None and (elem,) not in idx_set.element_set:
                        conflict = True
                        break
                    new_env[idx_name] = (sname, (elem,))
                if conflict:
                    continue
                if dom.cond is not None and not self._eval_cond(dom.cond, new_env):
                    continue
                out.append(new_env)
            return out

        # Standard case: indices i, (i, j), or multi-dim set name like arc
        bindings: list[tuple[str, str]] = []
        for idx_name in dom.indices:
            resolved = self.ctx.resolve_set(idx_name)
            if resolved is None:
                raise EvaluationError(f"Unknown set {idx_name!r} in domain", dom.line)
            bindings.append((idx_name, resolved.name))

        candidates = self._iterate_bindings(bindings, base_env)
        if dom.cond is None:
            return candidates
        return [e for e in candidates if self._eval_cond(dom.cond, e)]

    def _resolve_index_tuple(
        self,
        index_args: list[ast.IndexArg],
        env: IndexEnv,
    ) -> Optional[tuple[str, ...]]:
        """Resolve IndexArg list into concrete element tuple, returning None if lead/lag goes out of bounds."""
        out: list[str] = []
        for arg in index_args:
            if arg.is_literal:
                assert isinstance(arg.expr, ast.StringLit)
                out.append(arg.expr.value.lower())
                continue

            if isinstance(arg.expr, ast.SymbolRef):
                iname = arg.expr.name
                if iname not in env:
                    raise EvaluationError(f"Uncontrolled set/index {iname!r}", arg.line)

                sname, elem_tup = env[iname]
                if arg.lag_expr is not None:
                    lag_val = self._eval_numeric(arg.lag_expr, env)
                    if not math.isfinite(lag_val) or abs(lag_val - round(lag_val)) > 1e-9:
                        raise EvaluationError(
                            f"Lag/lead offset on {iname!r} must be an integer, got {lag_val}",
                            arg.line,
                        )
                    lag_int = int(round(lag_val))
                else:
                    lag_int = arg.lag

                if lag_int == 0:
                    out.extend(elem_tup)
                else:
                    if len(elem_tup) != 1:
                        raise EvaluationError(
                            f"Lag/lead not supported on multi-dimensional set {sname!r}",
                            arg.line,
                        )
                    ssym = self.ctx.resolve_set(sname)
                    if ssym is None:
                        raise EvaluationError(f"Unknown set {sname!r} for lag/lead on {iname!r}", arg.line)
                    members = ssym.members_1d()
                    if not members:
                        return None
                    pos = members.index(elem_tup[0])
                    target_pos = pos + lag_int
                    if arg.circular:
                        target_pos %= len(members)
                        out.append(members[target_pos])
                    else:
                        if target_pos < 0 or target_pos >= len(members):
                            return None
                        out.append(members[target_pos])
                continue

            raise EvaluationError(f"Unsupported index argument: {arg}", arg.line)
        return tuple(out)

    # ------------------------------------------------------------------
    # Numeric expression evaluator (parameters, conditions, assignments)
    # ------------------------------------------------------------------

    def _eval_cond(self, expr: ast.Expr, env: IndexEnv) -> bool:
        """Evaluate GAMS logical / dollar condition truthiness (preserving eps truthiness)."""
        if isinstance(expr, ast.NumberLit):
            return True if expr.is_eps else (abs(expr.value) > 1e-12)
        if isinstance(expr, ast.UnaryOp) and expr.op == "not":
            return not self._eval_cond(expr.operand, env)
        if isinstance(expr, ast.BinaryOp) and expr.op in ("and", "or", "xor"):
            first, spine = _unwind_left(expr, LOGICAL_OPS)
            acc = self._eval_cond(first, env)
            for node in spine:
                # Always evaluate the right side so the equation endogenous-var guard inspects it
                b = self._eval_cond(node.right, env)
                acc = (acc and b) if node.op == "and" else (acc or b) if node.op == "or" else (acc != b)
            return acc
        if isinstance(expr, ast.SymbolRef) and expr.attr is None and expr.name in self.ctx.params:
            psym = self.ctx.params[expr.name]
            key = self._resolve_index_tuple(expr.indices, env)
            if key is None:
                return False
            self._validate_key(expr.name, psym.domain, key, expr.line, is_scalar=psym.is_scalar)
            return psym.is_nonzero_or_eps(key)
        return not abs(self._eval_numeric(expr, env)) <= 1e-12  # NA and UNDF are true

    def _eval_numeric(self, expr: ast.Expr, env: IndexEnv) -> float:
        if isinstance(expr, ast.NumberLit):
            return expr.value

        if isinstance(expr, ast.UnaryOp):
            if expr.op == "not":
                return 0.0 if self._eval_cond(expr.operand, env) else 1.0
            v = self._eval_numeric(expr.operand, env)
            if expr.op == "+":
                return v
            if expr.op == "-":
                return -v
            raise EvaluationError(f"Unknown unary op {expr.op!r}", expr.line)

        if isinstance(expr, ast.BinaryOp):
            if expr.op in LOGICAL_OPS:
                return 1.0 if self._eval_cond(expr, env) else 0.0
            first, spine = _unwind_left(expr, VALUE_OPS)
            acc = self._eval_numeric(first, env)
            for node in spine:
                acc = self._apply_numeric_binop(node.op, acc, self._eval_numeric(node.right, env), node.line)
            return acc

        if isinstance(expr, ast.DollarCond):
            if self._eval_cond(expr.cond, env):
                return self._eval_numeric(expr.expr, env)
            return 0.0

        if isinstance(expr, ast.AggregateExpr):
            envs = self._iterate_domain_spec(expr.domain, env)
            if expr.func == "sum":
                return sum(self._eval_numeric(expr.body, e) for e in envs)
            if expr.func == "prod":
                acc = 1.0
                for e in envs:
                    acc *= self._eval_numeric(expr.body, e)
                return acc
            if expr.func == "smin":
                vals = [self._eval_numeric(expr.body, e) for e in envs]
                return min(vals) if vals else INF
            if expr.func == "smax":
                vals = [self._eval_numeric(expr.body, e) for e in envs]
                return max(vals) if vals else -INF
            raise EvaluationError(f"Unknown aggregate {expr.func!r}", expr.line)

        if isinstance(expr, ast.FuncCall):
            return self._eval_numeric_func(expr, env)

        if isinstance(expr, ast.SymbolRef):
            return self._eval_numeric_symbol(expr, env)

        raise EvaluationError(f"Cannot evaluate {type(expr).__name__} numerically", expr.line)

    def _apply_numeric_binop(self, op: str, a: float, b: float, line: int) -> float:
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if abs(b) <= 1e-300:
                raise EvaluationError("Division by zero", line)
            try:
                return a / b
            except (ZeroDivisionError, OverflowError) as exc:
                raise EvaluationError(f"Division error ({a} / {b}): {exc}", line) from exc
        if op == "**":
            if a == 0.0 and b < 0.0:
                raise EvaluationError(f"Division by zero in 0 ** {b}", line)
            try:
                res = a ** b
            except (ValueError, ZeroDivisionError, OverflowError) as exc:
                raise EvaluationError(f"Power evaluation error ({a} ** {b}): {exc}", line) from exc
            if isinstance(res, complex):
                raise EvaluationError(
                    f"Domain error: negative base ({a}) raised to non-integer exponent ({b})",
                    line,
                )
            if not math.isfinite(res):
                raise EvaluationError(f"Overflow/non-finite result in {a} ** {b}", line)
            return float(res)
        if a != a or b != b:  # NA or UNDF
            if op in ("=", "<>"):
                return 1.0 if (a != a and b != b) == (op == "=") else 0.0
            if op in ("<", "<=", ">", ">="):
                raise EvaluationError(f"Cannot order NA or UNDF with {op!r}", line)
        if a == b and op in ("=", "<>", "<", "<=", ">", ">="):  # INF - INF is not a number
            return 1.0 if op in ("=", "<=", ">=") else 0.0
        if op == "=":
            return 1.0 if abs(a - b) <= 1e-12 else 0.0
        if op == "<>":
            return 1.0 if abs(a - b) > 1e-12 else 0.0
        if op == "<":
            return 1.0 if a < b - 1e-12 else 0.0
        if op == "<=":
            return 1.0 if a <= b + 1e-12 else 0.0
        if op == ">":
            return 1.0 if a > b + 1e-12 else 0.0
        if op == ">=":
            return 1.0 if a >= b - 1e-12 else 0.0
        if op == "and":
            return 1.0 if (abs(a) > 1e-12 and abs(b) > 1e-12) else 0.0
        if op == "or":
            return 1.0 if (abs(a) > 1e-12 or abs(b) > 1e-12) else 0.0
        if op == "xor":
            return 1.0 if ((abs(a) > 1e-12) != (abs(b) > 1e-12)) else 0.0
        raise EvaluationError(f"Unknown operator {op!r}", line)

    def _eval_numeric_func(self, expr: ast.FuncCall, env: IndexEnv) -> float:
        fn = expr.name
        # Set-introspection functions
        if fn == "ord":
            if len(expr.args) != 1 or not isinstance(expr.args[0], ast.SymbolRef):
                raise EvaluationError("ord() expects a single set index identifier", expr.line)
            iname = expr.args[0].name
            if iname not in env:
                raise EvaluationError(f"ord({iname}): index is not currently controlled", expr.line)
            sname, elem_tup = env[iname]
            if len(elem_tup) != 1:
                raise EvaluationError(f"ord({iname}): only 1-dimensional sets are supported", expr.line)
            ssym = self.ctx.resolve_set(sname)
            assert ssym is not None
            return float(ssym.members_1d().index(elem_tup[0]) + 1)

        if fn == "card":
            if len(expr.args) != 1 or not isinstance(expr.args[0], ast.SymbolRef):
                raise EvaluationError("card() expects a single set name", expr.line)
            ssym = self.ctx.resolve_set(expr.args[0].name)
            if ssym is None:
                raise EvaluationError(f"card(): unknown set {expr.args[0].name!r}", expr.line)
            return float(len(ssym.elements))

        if fn in ("sameas", "diag"):
            if len(expr.args) != 2:
                raise EvaluationError(f"{fn}() expects 2 arguments", expr.line)
            s1 = self._resolve_label_arg(expr.args[0], env)
            s2 = self._resolve_label_arg(expr.args[1], env)
            return 1.0 if s1 == s2 else 0.0

        if fn == "ifthen":
            if len(expr.args) != 3:
                raise EvaluationError("ifthen(cond, a, b) expects 3 arguments", expr.line)
            return self._eval_numeric(
                expr.args[1] if self._eval_cond(expr.args[0], env) else expr.args[2],
                env,
            )

        args = [self._eval_numeric(a, env) for a in expr.args]

        def _require_argc(expected: int) -> None:
            if len(args) != expected:
                raise EvaluationError(f"{fn}() expects {expected} argument(s), got {len(args)}", expr.line)

        try:
            if fn == "exp":
                _require_argc(1)
                return math.exp(args[0])
            if fn == "log":
                _require_argc(1)
                return math.log(args[0])
            if fn == "log10":
                _require_argc(1)
                return math.log10(args[0])
            if fn == "log2":
                _require_argc(1)
                return math.log2(args[0])
            if fn == "sqrt":
                _require_argc(1)
                return math.sqrt(args[0])
            if fn == "abs":
                _require_argc(1)
                return abs(args[0])
            if fn == "sqr":
                _require_argc(1)
                return args[0] * args[0]
            if fn == "power":
                _require_argc(2)
                return self._apply_numeric_binop("**", args[0], args[1], expr.line)
            if fn == "sin":
                _require_argc(1)
                return math.sin(args[0])
            if fn == "cos":
                _require_argc(1)
                return math.cos(args[0])
            if fn == "tan":
                _require_argc(1)
                return math.tan(args[0])
            if fn == "arcsin":
                _require_argc(1)
                return math.asin(args[0])
            if fn == "arccos":
                _require_argc(1)
                return math.acos(args[0])
            if fn == "arctan":
                _require_argc(1)
                return math.atan(args[0])
            if fn == "sigmoid":
                _require_argc(1)
                return sigmoid(args[0])
            if fn in SMOOTH_MIN_FUNCS:
                if len(args) not in (2, 3):
                    raise EvaluationError(f"{fn}() expects 2 or 3 arguments", expr.line)
                return smooth_min(fn, args[0], args[1], args[2] if len(args) > 2 else 0.0)[0]
            if fn == "min":
                if not args:
                    raise EvaluationError("min() expects at least 1 argument", expr.line)
                return min(args)
            if fn == "max":
                if not args:
                    raise EvaluationError("max() expects at least 1 argument", expr.line)
                return max(args)
            if fn == "round":
                if len(args) not in (1, 2):
                    raise EvaluationError("round() expects 1 or 2 arguments", expr.line)
                x_val = args[0]
                if not math.isfinite(x_val):
                    return x_val
                if len(args) > 1:
                    if not math.isfinite(args[1]):
                        raise EvaluationError("round() digits argument must be finite", expr.line)
                    d_val = int(args[1])
                else:
                    d_val = 0
                if d_val == 0:
                    return float(math.floor(x_val + 0.5)) if x_val >= 0.0 else float(math.ceil(x_val - 0.5))
                scale = 10.0 ** d_val
                if x_val >= 0.0:
                    return float(math.floor(x_val * scale + 0.5) / scale)
                return float(math.ceil(x_val * scale - 0.5) / scale)
            if fn == "floor":
                _require_argc(1)
                return float(math.floor(args[0]))
            if fn == "ceil":
                _require_argc(1)
                return float(math.ceil(args[0]))
            if fn == "trunc":
                _require_argc(1)
                return float(math.trunc(args[0]))
            if fn == "mod":
                _require_argc(2)
                if abs(args[1]) <= 1e-300:
                    raise EvaluationError("Division by zero in mod()", expr.line)
                return math.fmod(args[0], args[1])
            if fn == "sign":
                _require_argc(1)
                return 1.0 if args[0] > 0 else (-1.0 if args[0] < 0 else 0.0)
        except EvaluationError:
            raise
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            raise EvaluationError(f"Math domain/overflow error in {fn}(): {exc}", expr.line) from exc

        raise EvaluationError(f"Unknown built-in function {fn!r}", expr.line)

    def _resolve_label_arg(self, arg: ast.Expr, env: IndexEnv) -> str:
        if isinstance(arg, ast.StringLit):
            return arg.value.lower()
        if isinstance(arg, ast.SymbolRef):
            if arg.name in env:
                elem_tup = env[arg.name][1]
                return elem_tup[0] if len(elem_tup) == 1 else ".".join(elem_tup)
            raise EvaluationError(
                f"Uncontrolled set/index {arg.name!r} (quote literal labels like '{arg.name}')",
                arg.line,
            )
        return str(self._eval_numeric(arg, env))

    def _eval_numeric_symbol(self, ref: ast.SymbolRef, env: IndexEnv) -> float:
        name = ref.name
        attr = ref.attr

        # Set element attributes: i.val, i.first, i.last, i.pos, i.ord
        if attr in ("val", "first", "last", "pos", "ord") and not ref.indices:
            if name in env:
                sname, elem_tup = env[name]
                if len(elem_tup) != 1:
                    raise EvaluationError(f"{name}.{attr} requires a 1-dimensional set index", ref.line)
                label = elem_tup[0]
                if attr == "val":
                    try:
                        return float(label)
                    except ValueError as exc:
                        raise EvaluationError(
                            f"Cannot convert set label {label!r} to number in {name}.val",
                            ref.line,
                        ) from exc
                ssym = self.ctx.resolve_set(sname)
                assert ssym is not None
                members = ssym.members_1d()
                idx_pos = members.index(label)
                if attr == "first":
                    return 1.0 if idx_pos == 0 else 0.0
                if attr == "last":
                    return 1.0 if idx_pos == len(members) - 1 else 0.0
                return float(idx_pos + 1)
            if self.ctx.resolve_set(name) is not None:
                raise EvaluationError(f"{name}.{attr}: index {name!r} is not currently controlled", ref.line)

        key = self._resolve_index_tuple(ref.indices, env)
        if key is None:
            return 0.0

        # Parameter / Scalar
        if name in self.ctx.params and attr is None:
            psym = self.ctx.params[name]
            self._validate_key(name, psym.domain, key, ref.line, is_scalar=psym.is_scalar)
            return psym.get(key)

        # Set membership test (e.g. used in dollar condition `$(arc(i,j))`)
        if name in self.ctx.sets and attr is None:
            ssym = self.ctx.sets[name]
            if ssym.domain:
                self._validate_key(name, ssym.domain, key, ref.line)
            else:
                expected = self.ctx.set_dimension(ssym)
                if len(key) != expected:
                    raise EvaluationError(
                        f"Index arity mismatch for set {name!r}: expected {expected}, got {len(key)}",
                        ref.line,
                    )
            return 1.0 if key in ssym.element_set else 0.0

        # Variable attribute (x.l, x.m, x.lo, x.up)
        if name in self.ctx.vars:
            if attr is None and not self._in_equation_generation and self._mode("dotl", ref.line):
                attr = "l"
            if attr is None:
                if self._in_equation_generation:
                    raise EvaluationError(
                        f"Decision variable {name!r} cannot appear in an endogenous condition or unsupported function inside an equation",
                        ref.line,
                    )
                raise EvaluationError(
                    f"Variable {name!r} cannot be referenced in a numeric expression without an attribute suffix (use {name}.l, {name}.m, {name}.lo, or {name}.up)",
                    ref.line,
                )
            vsym = self.ctx.vars[name]
            self._validate_key(name, vsym.domain, key, ref.line, is_scalar=(len(vsym.domain) == 0))
            if attr == "l":
                return vsym.level.get(key, 0.0)
            if attr == "m":
                return vsym.marginal.get(key, 0.0)
            if attr == "lo":
                return vsym.effective_bounds(key)[0]
            if attr == "up":
                return vsym.effective_bounds(key)[1]
            raise EvaluationError(f"Unknown attribute '.{attr}' on variable {name!r}", ref.line)

        # Equation attribute (eq.l, eq.m)
        if name in self.ctx.eqs:
            esym = self.ctx.eqs[name]
            self._validate_key(name, esym.domain, key, ref.line, is_scalar=(len(esym.domain) == 0))
            if attr == "l":
                return esym.level.get(key, 0.0)
            if attr == "m":
                return esym.marginal.get(key, 0.0)
            raise EvaluationError(f"Unknown attribute '.{attr}' on equation {name!r}", ref.line)

        # Model attribute (m.modelstat, m.solvestat, m.objval, m.optcr, etc.)
        if name in self.ctx.models and attr:
            if key:
                raise EvaluationError(f"Model attribute {name}.{attr} cannot be indexed", ref.line)
            return self._get_model_attr(self.ctx.models[name], attr, ref.line)

        if name == "errorlevel" and attr is None and not key:
            return float(self.errorlevel)
        raise EvaluationError(f"Undeclared symbol {name!r}", ref.line)

    def _get_model_attr(self, m: ModelSymbol, attr: str, line: int) -> float:
        res = m.last_result
        prob = m.last_problem
        if attr == "modelstat":
            return float(res.model_status.value) if res else 0.0
        if attr == "solvestat":
            return float(res.solve_status.value) if res else 0.0
        if attr == "objval":
            return float(res.objective_value) if (res and res.objective_value is not None) else 0.0
        if attr == "resusd":
            return res.solve_time if res else 0.0
        if attr == "iterusd":
            return float(res.iterations) if res else 0.0
        if attr == "numvar":
            return float(prob.num_vars) if prob else 0.0
        if attr == "numequ":
            return float(prob.num_eqs) if prob else 0.0
        if attr == "numnz":
            return float(prob.num_nonzeros) if prob else 0.0
        if attr in m.options:
            return float(m.options[attr])
        if attr in MODEL_OPTION_ATTRS and attr in self.ctx.options:
            return float(self.ctx.options[attr])
        raise EvaluationError(f"Unknown model attribute '.{attr}' on model {m.name!r}", line)

    # ------------------------------------------------------------------
    # Symbolic expression evaluator (equations -> AffineExpr / NLNode)
    # ------------------------------------------------------------------

    def _eval_symbolic(
        self,
        expr: ast.Expr,
        env: IndexEnv,
        get_var: Callable[[str, tuple[str, ...]], int],
    ) -> SymExpr:
        if isinstance(expr, ast.NumberLit):
            return sym_const(expr.value)

        if isinstance(expr, ast.UnaryOp):
            val = self._eval_symbolic(expr.operand, env, get_var)
            if expr.op == "+":
                return val
            if expr.op == "-":
                return sym_neg(val)
            raise EvaluationError(f"Unsupported unary op {expr.op!r} in equation", expr.line)

        if isinstance(expr, ast.BinaryOp):
            if expr.op in ADDITIVE_OPS:
                first, spine = _unwind_left(expr, ADDITIVE_OPS)
                return sym_sum(
                    self._eval_symbolic(first, env, get_var),
                    [(n.op, self._eval_symbolic(n.right, env, get_var)) for n in spine],
                )
            if expr.op not in MULTIPLICATIVE_FOLD:
                raise EvaluationError(f"Unsupported binary op {expr.op!r} in equation", expr.line)
            first, spine = _unwind_left(expr, frozenset(MULTIPLICATIVE_FOLD))
            acc = self._eval_symbolic(first, env, get_var)
            for node in spine:
                acc = MULTIPLICATIVE_FOLD[node.op](acc, self._eval_symbolic(node.right, env, get_var))
            return acc

        if isinstance(expr, ast.DollarCond):
            if self._eval_cond(expr.cond, env):
                return self._eval_symbolic(expr.expr, env, get_var)
            return sym_const(0.0)

        if isinstance(expr, ast.AggregateExpr):
            envs = self._iterate_domain_spec(expr.domain, env)
            if expr.func == "sum":
                return sym_sum(sym_const(0.0), [("+", self._eval_symbolic(expr.body, e, get_var)) for e in envs])
            if expr.func == "prod":
                acc = sym_const(1.0)
                for e in envs:
                    acc = sym_mul(acc, self._eval_symbolic(expr.body, e, get_var))
                return acc
            raise EvaluationError(f"Aggregate {expr.func!r} not supported inside equations", expr.line)

        if isinstance(expr, ast.FuncCall):
            fn = expr.name
            if fn in ("ord", "card", "sameas", "diag"):
                return sym_const(self._eval_numeric_func(expr, env))
            if fn == "ifthen":
                if len(expr.args) != 3:
                    raise EvaluationError("ifthen(cond, a, b) expects 3 arguments", expr.line)
                return self._eval_symbolic(
                    expr.args[1] if self._eval_cond(expr.args[0], env) else expr.args[2],
                    env,
                    get_var,
                )
            if fn == "power":
                if len(expr.args) != 2:
                    raise EvaluationError("power() expects 2 arguments", expr.line)
                a = self._eval_symbolic(expr.args[0], env, get_var)
                b = self._eval_symbolic(expr.args[1], env, get_var)
                return sym_pow(a, b)
            if fn in ("min", "max"):
                sym_args = [self._eval_symbolic(a, env, get_var) for a in expr.args]
                return sym_minmax(fn, sym_args)
            if fn in ("exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "sin", "cos", "tan", "arcsin", "arccos", "arctan", "sigmoid"):
                if len(expr.args) != 1:
                    raise EvaluationError(f"{fn}() expects 1 argument", expr.line)
                a = self._eval_symbolic(expr.args[0], env, get_var)
                return sym_unary_func(fn, a)
            if fn in SMOOTH_MIN_FUNCS:
                if len(expr.args) not in (2, 3):
                    raise EvaluationError(f"{fn}() expects 2 or 3 arguments", expr.line)
                sym_args = [self._eval_symbolic(a, env, get_var) for a in expr.args]
                return sym_smooth_min(fn, sym_args[0], sym_args[1], sym_args[2] if len(sym_args) > 2 else 0.0)
            # Numeric-only functions (floor, ceil, round, mod, sign):
            # guarded by _in_equation_generation so any bare decision variable raises EvaluationError!
            return sym_const(self._eval_numeric_func(expr, env))

        if isinstance(expr, ast.SymbolRef):
            name = expr.name
            attr = expr.attr

            # Set attributes like i.val / i.first / i.last
            if attr in ("val", "first", "last", "pos", "ord") and not expr.indices:
                return sym_const(self._eval_numeric_symbol(expr, env))

            key = self._resolve_index_tuple(expr.indices, env)
            if key is None:
                return sym_const(0.0)

            # Decision variable (without attribute) -> symbolic variable!
            if name in self.ctx.vars and attr is None:
                vsym = self.ctx.vars[name]
                self._validate_key(name, vsym.domain, key, expr.line, is_scalar=(len(vsym.domain) == 0))
                col = get_var(name, key)
                return sym_var(col)

            # Otherwise parameter, set, or variable attribute (.l, .lo, .up) -> numeric constant
            return sym_const(self._eval_numeric_symbol(expr, env))

        raise EvaluationError(f"Unsupported expression {type(expr).__name__} in equation", expr.line)
