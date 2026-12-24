"""GAMS runtime interpreter, symbol table, and algebraic model instantiator."""

from __future__ import annotations

import functools
import itertools
import logging
import math
import os
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, Union

from opengams.errors import EvaluationError, ModelError, NotSupportedError, OpenGAMSError, SourceError
from opengams.gdx.connect import run_block
from opengams.gdx.exchange import (
    KIND_NAMES, LoadItem, checked, default_extension, domains_first, in_domain, open_data, select, wants_compression
)
from opengams.gdx.model import NA, GdxSymbol, Key, domain_dimension, is_na
from opengams.ir import (
    NO_OBJECTIVE_TYPES,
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
    holds,
    match_pairs,
    row_violations,
    validate_problem,
)
from opengams.lang import ast_nodes as ast
from opengams.lang.ad import (
    AffineExpr, NLAbsent, NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar, SymExpr, _to_nl, format_affine_equation, sym_neg,
    sym_sub,
)
from opengams.lang.arith import INF, SystemState, acronym_number
from opengams.lang.evaluator import (
    LOGICAL_OPS, VALUE_OPS, Evaluator, Frame, Implied, IndexEnv, Records, Scope, Unit, conjuncts,
    has_varying_lag, special, unwind_left
)
from opengams.lang.parser import SET_REFERENCE, _split_label_tuple, parse_gams
from opengams.lang.embedded import EmbeddedPython
from opengams.lang.external import ignore_case, run_command, start_command
from opengams.lang.precise import precise_interval
from opengams.lang.preprocessor import CompileLoad, ModeLog, scratch_dir
from opengams.lang.put import PutFiles
from opengams.lang.storage import EqSymbol, ParamSymbol, SetSymbol, VarSymbol, restore, snapshot

logger = logging.getLogger(__name__)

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
    # These only affect reports and memory of GAMS
    "tolinfrep", "sysout", "workspace", "workfactor", "dictfile",
    # Every solve runs to completion in this process, and results stay in memory
    "solvelink",
    "optfile",
    "savepoint",
}

# Results of the last solve, which a program may overwrite (as MANAGE-WB does to steer its retries)
MODEL_RESULT_ATTRS = {
    "solvestat", "modelstat", "objval", "objest", "resusd", "resgen", "iterusd", "numvar", "numequ", "numnz",
    "numinfes", "suminfes", "maxinfes", "nodusd", "numredef",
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
    "mcp",
    "minlp",
    "rminlp",
    "rmiqcp",
    "limrow",
    "limcol",
    "solprint",
    "sysout",
    "threads",
    "clear",
    "kill",
    "seed",
    "strictsingleton",
    "solvelink",
    "savepoint",
    "forlim",
    "domlim",
    "mcprholdfx",
    "profile",
    "profiletol",
    "solver",
    "solveopt",
    "intvarup",
}
# These only change reports, memory or numerical derivatives of GAMS, so nothing follows from them here
IGNORED_OPTIONS = {
    "asyncsollst", "bratio", "dispwidth", "dmpopt", "dmpsym", "dmpusersym", "dualcheck", "eject", "fddelta", "fdopt",
    "maxgenericfiles", "measure", "memorystat", "reform", "solslack", "subsystems", "work", "workspace",
}
# Only these values mean what OpenGAMS does
FIXED_OPTIONS = {"solveopt": ("merge", 1), "intvarup": (0,)}

FIELD_OPTIONS = {"l": "level", "m": "marginal", "lo": "lower", "up": "upper", "scale": "scale"}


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


def _drop_unused(
    variables: list[VariableIR], equations: list[EquationIR], objective: int
) -> tuple[int, list[VariableIR]]:
    """Leave out variables whose coefficients all vanished, as GAMS does; returns the objective column, too."""
    used = {objective}
    for eq in equations:
        used.update(eq.linear_coeffs if eq.nl_node is None else eq.nl_node.referenced_vars())
    kept = [v for v in variables if v.col in used]
    if len(kept) == len(variables):
        return objective, variables
    place = {v.col: n for n, v in enumerate(kept)}
    seen: set[int] = set()
    for eq in equations:
        eq.linear_coeffs = {place[col]: c for col, c in eq.linear_coeffs.items()}
        todo = [eq.nl_node] if eq.nl_node is not None else []
        while todo:
            node = todo.pop()
            if id(node) not in seen:
                seen.add(id(node))
                if isinstance(node, NLVar):
                    node.col = place[node.col]
                todo.extend(node.children())
    for n, v in enumerate(kept):
        v.col = n
    return place.get(objective, -1), kept


@dataclass(frozen=True)
class Match:
    """The variables an equation is matched with in an MCP, and whether it is flipped (`-eq.var`)."""

    variables: tuple[str, ...]
    flipped: bool = False

    def text(self, equation: str) -> str:
        """As written in a model list."""
        names = f".{self.variables[0]}" if len(self.variables) == 1 else f":({'|'.join(self.variables)})"
        return f"{'-' * self.flipped}{equation}{names}"


class Originals:
    """The equations of a generated model as written, with every operation, built only if someone asks.

    That reads the parameters again, so it has to happen before the program changes them: see ``close``.
    """

    def __init__(self, runtime: GAMSRuntime, pairs: Mapping[str, Match]) -> None:
        self.runtime: Optional[GAMSRuntime] = runtime
        self.pairs = pairs
        self.columns: dict[tuple[str, Key], int] = {}
        self.rows: dict[str, dict[Key, NLNode]] = {}
        self.undecided: list[str] = []  # rows of fixed variables that were left out without knowing if they hold

    def get(self, equation: str, key: Key) -> Optional[NLNode]:
        """lhs - rhs, with an ``NLAbsent`` for each variable that the model does not have."""
        if equation not in self.rows:
            if self.runtime is None:
                return None
            self.rows[equation] = self.runtime.original_rows(equation, self.columns, self.pairs.get(equation))
        return self.rows[equation].get(key)

    def close(self) -> None:
        self.runtime = None


@dataclass
class ModelSymbol:
    name: str
    description: str = ""
    equations: list[str] = field(default_factory=list)
    excluded_equations: list[str] = field(default_factory=list)
    from_all: frozenset[str] = frozenset()  # equations that `all` stood for when the model was declared
    pairs: dict[str, Match] = field(default_factory=dict)  # of an MCP, by equation
    options: dict[str, Any] = field(default_factory=dict)
    results: dict[str, float] = field(default_factory=dict)  # of the last solve, or assigned
    last_problem: Optional[OptimizationProblem] = None
    last_result: Optional[SolveResult] = None
    defined: bool = False  # by a list; "Model m;" alone stands for all equations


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
    log: list[str] = field(default_factory=list)  # output of put_utility, execute and embedded code
    acronyms: list[str] = field(default_factory=list)

    def members(self, name: str) -> list[Key]:
        """Elements of a declared domain set, for output."""
        found = self.resolve_set(name)
        if found is None:
            raise EvaluationError(f"The elements of domain {name!r} cannot be listed")
        return found.elements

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


class LoopControl(Exception):
    """break, which ends ``levels`` loops, or continue (0)."""

    def __init__(self, levels: int) -> None:
        super().__init__()
        self.levels = levels


DECLARATIONS: dict[type[ast.Statement], str] = {
    ast.SetDecl: "set", ast.AliasDecl: "alias", ast.ScalarDecl: "parameter", ast.ParamDecl: "parameter",
    ast.TableDecl: "parameter", ast.VarDecl: "variable", ast.EqDecl: "equation", ast.EqDef: "equation",
    ast.ModelDecl: "model", ast.FileDecl: "file", ast.AcronymDecl: "acronym",
}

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
        self._had_skipped_solve = False
        self.ctx = ExecutionContext(base_dir=base_dir)
        self.system = SystemState()
        self.put = PutFiles(self._put_path, self._put_text, self._put_number, self._put_utility)
        self.ev = Evaluator(self)
        self._all = SetSymbol("*", [])
        self._ranks: dict[str, int] = {}
        self._same = SetSymbol("sameas", ["*", "*"])
        self._notices: set[str] = set()
        self._te_labels: dict[int, ast.SymbolRef] = {}  # i.te in a put statement -> i.tl
        self._loads: dict[str, list[CompileLoad]] = {}
        self._env: dict[str, Optional[str]] = {}
        self._source_labels: Callable[[], dict[str, str]] = dict
        self._session: Optional[EmbeddedPython] = None  # paused embedded code
        self._gdx: dict[str, str] = {}  # files named by put_utility 'gdxin' and 'gdxout'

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
        try:
            for stmt in program.statements:
                self._exec_top(stmt, program)
        except Exception:
            with suppress(OpenGAMSError):  # what was put so far may explain the error
                self.put.close_all()
            raise
        with self._errors(0):
            self.put.close_all()
            self._check_execerror()
        self.ctx.unknown_param_overrides = sorted(
            k for k in self.param_overrides if k not in self.ctx.applied_overrides
        )
        return self.ctx

    def _check_execerror(self, line: int = 0) -> None:
        """Errors that were only counted must not go unnoticed: GAMS neither solves nor ends well with them."""
        if self.system.execerror > 0:
            raise EvaluationError(f"{self.system.execerror} execution error(s) (see the log)", line)

    def _exec_top(self, stmt: ast.Statement, program: ast.Program) -> None:
        try:
            self._exec_stmt(stmt, env={})
        except (EvaluationError, NotSupportedError) as exc:
            if program.source_map is None:
                raise
            raise exc.locate(program.source_map.origin(exc.line or stmt.line))
        except LoopControl as exc:
            raise EvaluationError("break or continue outside a loop, or break out of more loops than there are", stmt.line) from exc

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
        if type(stmt) in DECLARATIONS:
            self.ev.epoch += 1
            with self._all_or_nothing(stmt):
                self._exec_declaration(stmt)
        elif isinstance(stmt, ast.FunctionDecl):
            pass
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
                self._exec_display(ast.DisplayStmt(stmt.line, stmt.items), env)
                message = " ".join([stmt.message, *(i.value for i in stmt.items if isinstance(i, ast.StringLit))])
                names = ", ".join(i.name for i in stmt.items if isinstance(i, ast.SymbolRef))
                message = message.strip() or "condition triggered"
                raise EvaluationError(f"Aborted: {message}" + (f" ({names})" if names else ""), stmt.line)
        elif isinstance(stmt, ast.GdxStmt):
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                self._exec_gdx(stmt)
        elif isinstance(stmt, ast.ExecuteStmt):
            self._exec_execute(stmt)
        elif isinstance(stmt, ast.EmbeddedCodeStmt):
            self._exec_embedded(stmt)
        elif isinstance(stmt, ast.PutStmt):
            if not self.check_only and (stmt.cond is None or self._eval_cond(stmt.cond, env)):
                with self._errors(stmt.line):
                    self.put.execute(stmt, env)
        elif isinstance(stmt, ast.RepeatStmt):
            self._exec_repeat(stmt, env)
        elif isinstance(stmt, (ast.BreakStmt, ast.ContinueStmt)):
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                raise LoopControl(stmt.levels if isinstance(stmt, ast.BreakStmt) else 0)
        else:
            raise EvaluationError(f"Unsupported statement type: {type(stmt).__name__}", stmt.line)

    def _check_free(self, name: str, kind: str, line: int) -> None:
        """A name stands for one symbol, so it cannot be declared again as another kind."""
        ctx = self.ctx
        tables: dict[str, Any] = {
            "alias": ctx.aliases, "set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
            "model": ctx.models, "acronym": ctx.acronyms, "file": self.put.files,
        }
        for other, table in tables.items():
            if other != kind and name in table:
                raise EvaluationError(f"{name!r} is already declared as {other}, so it cannot be declared as {kind}", line)

    def _exec_declaration(self, stmt: ast.Statement) -> None:
        kind = DECLARATIONS[type(stmt)]
        if isinstance(stmt, ast.AcronymDecl):
            for name in stmt.names:
                self._check_free(name, kind, stmt.line)
        elif not isinstance(stmt, ast.AliasDecl):  # which tests its new names
            for item in getattr(stmt, "items", None) or (stmt,):
                self._check_free(item.name, kind, item.line)
        if isinstance(stmt, ast.SetDecl):
            self._exec_set_decl(stmt)
        elif isinstance(stmt, ast.AliasDecl):
            for names in stmt.groups:
                self._exec_alias_decl(names, stmt.line)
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
        elif isinstance(stmt, ast.FileDecl):
            for file in stmt.items:
                self.put.declare(file)
        elif isinstance(stmt, ast.AcronymDecl):
            self.ctx.acronyms += [name for name in dict.fromkeys(stmt.names) if name not in self.ctx.acronyms]

    def _expr_uses_model_attr(self, expr: Optional[ast.Expr]) -> bool:
        if expr is None:
            return False
        if isinstance(expr, ast.SymbolRef):
            return expr.name in self.ctx.models and expr.attr is not None
        if isinstance(expr, ast.UnaryOp):
            return self._expr_uses_model_attr(expr.operand)
        if isinstance(expr, ast.BinaryOp):
            first, spine = unwind_left(expr, VALUE_OPS | LOGICAL_OPS)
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
            if not self._run_body(stmt.body, env):
                break

    def _run_body(self, body: list[ast.Statement], env: IndexEnv) -> bool:
        """Run one iteration; false after ``break``."""
        try:
            for s in body:
                self._exec_stmt(s, env)
        except LoopControl as control:
            if control.levels > 1:
                raise LoopControl(control.levels - 1) from None
            return not control.levels
        return True

    def _exec_repeat(self, stmt: ast.RepeatStmt, env: IndexEnv) -> None:
        for _ in range(100_000):
            if not self._run_body(stmt.body, env) or self._eval_cond(stmt.cond, env):
                return
        raise EvaluationError("repeat loop exceeded maximum iteration limit (100000)", stmt.line)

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
            self._check_free(vname, "parameter", stmt.line)
            psym = ParamSymbol(name=vname, domain=[], is_scalar=True)
            self.ctx.params[vname] = psym
            self.ev.epoch += 1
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
            if not self._run_body(stmt.body, env):
                break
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

            if key in IGNORED_OPTIONS and kind != "format":
                continue
            if key not in SUPPORTED_OPTIONS:
                raise EvaluationError(f"Unknown or unsupported option {key!r}", stmt.line)

            if key in FIXED_OPTIONS and val not in FIXED_OPTIONS[key]:
                raise EvaluationError(f"Option {key} = {val} is not supported, only {FIXED_OPTIONS[key][0]}", stmt.line)

            if key in ("clear", "kill"):
                if kind != "assign" or not isinstance(val, str):
                    raise EvaluationError(
                        f"Option {key!r} requires a symbol target (e.g. option {key} = sym)",
                        stmt.line,
                    )
                self._clear_symbol(val.lower(), key, stmt.line)
                continue

            if key in ("decimals", "iterlim", "nodlim", "limrow", "limcol", "threads", "seed", "strictsingleton",
                       "solvelink", "savepoint", "forlim", "domlim", "mcprholdfx", "profile"):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise EvaluationError(f"Option {key!r} requires a finite integer value, got {val!r}", stmt.line)
                ival = int(val)
                if ival < 0 and key != "threads":  # -n: all but n cores
                    raise EvaluationError(f"Option {key!r} must be non-negative, got {val!r}", stmt.line)
                val = ival
            elif key in ("optcr", "optca", "reslim", "profiletol"):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise EvaluationError(f"Option {key!r} requires a finite numeric value, got {val!r}", stmt.line)
                fval = float(val)
                if fval < 0.0:
                    raise EvaluationError(f"Option {key!r} must be non-negative, got {val!r}", stmt.line)
                val = fval

            if key == "profile" and val:
                self.notice("option profile: execution profiles are not written")
            if key == "seed":
                self.system.seed(val)
            self.ctx.options[key] = val

    def _clear_symbol(self, sym_name: str, op: str, line: int) -> None:
        sym_name, _, attr = sym_name.partition(".")
        self.ctx.assigned.add(self.ctx.resolve_set_name(sym_name))
        symbol = self.ctx.params.get(sym_name) or self.ctx.resolve_set(sym_name)
        if symbol is not None and not attr:
            symbol.clear()
            return
        levels = self.ctx.vars.get(sym_name) or self.ctx.eqs.get(sym_name)
        if levels is None:
            raise EvaluationError(f"Cannot {op} undeclared symbol {sym_name!r}", line)
        if not attr:
            levels.clear()
        elif attr in FIELD_OPTIONS:
            getattr(levels, FIELD_OPTIONS[attr]).clear()
        else:
            raise EvaluationError(f"Cannot {op} attribute '.{attr}' of {sym_name!r}", line)

    @contextmanager
    def _all_or_nothing(self, stmt: Any) -> Iterator[None]:
        """If a declaration fails, undo what it did to its symbols: type, domain, records, all of it."""
        ctx = self.ctx
        names = [item.name for item in getattr(stmt, "items", None) or (stmt,) if hasattr(item, "name")]
        tables: tuple[dict[str, Any], ...] = (
            ctx.sets, ctx.params, ctx.vars, ctx.eqs, ctx.initial_params, ctx.models, self.put.files)
        states = [(table, name, table.get(name), snapshot(table[name]) if name in table else {})
                  for table in tables for name in names]
        loads, overrides = dict(self._loads), set(ctx.applied_overrides)
        aliases, acronyms = dict(ctx.aliases), list(ctx.acronyms)
        try:
            yield
        except Exception:
            for table, name, symbol, state in states:
                if symbol is None:
                    table.pop(name, None)
                else:
                    restore(symbol, state)
                    table[name] = symbol
            self._loads, ctx.applied_overrides = loads, overrides
            ctx.aliases, ctx.acronyms = aliases, acronyms
            self.ev.epoch += 1
            raise

    def _exec_set_decl(self, stmt: ast.SetDecl) -> None:
        for item in stmt.items:
            if item.name in item.domain and item.name not in self.ctx.sets:  # "Set s(s)" occurs
                item = replace(item, domain=["*" if d == item.name else d for d in item.domain])
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            sym = self.ctx.sets.get(item.name)
            if sym is None:
                sym = SetSymbol(
                    name=item.name,
                    domain=item.domain,
                    description=item.description,
                    singleton=item.singleton,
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
                records = [
                    (key, entry.description)
                    for entry in item.elements for key in self._expand_key(entry.key, item.line)
                ]
                if self._mode("multi", item.line) == "r":
                    self._check_replaceable(sym, {key for key, _ in records}, item.line)
                    sym.clear()
                for key, text in records:
                    if sym.domain:
                        self._validate_key(item.name, sym.domain, key, item.line)
                    sym.add(key, text)
                if sym.singleton and len(sym.elements) > 1:
                    if self._mode("strictsingleton", item.line) is not False or not self._switched("strictsingleton"):
                        raise EvaluationError(
                            f"Singleton set {item.name!r} with more than one element (see $onStrictSingleton)",
                            item.line)
                    sym.discard(sym.elements[1:])
                sym.arrange(self.rank, data=True)
            self._apply_loads(item.name)

    def _switched(self, name: str) -> bool:
        """Whether the program uses $on<name> or $off<name> at all."""
        return self._modes is not None and any(event[1] == name for event in self._modes.events)

    def _expand_key(self, key: Key, line: int) -> list[Key]:
        """Replace references to sets in data (set.x or #x, marked by the parser) by their elements."""
        if not any(part.startswith(SET_REFERENCE) for part in key):
            return [key]
        choices: list[list[Key]] = []
        for part in key:
            if not part.startswith(SET_REFERENCE):
                choices.append([(part,)])
                continue
            found = self.ctx.resolve_set(part[len(SET_REFERENCE):])
            if found is None:
                raise EvaluationError(f"Unknown set {part[len(SET_REFERENCE):]!r} in data", line)
            choices.append(found.elements)
        return [tuple(itertools.chain.from_iterable(combo)) for combo in itertools.product(*choices)]

    def _apply_loads(self, name: str) -> None:
        """Give a symbol what $load and compile-time code loaded, right after its declaration.

        GAMS loads while compiling, so every statement of the program sees the loaded records.
        """
        if name not in self._loads:
            return
        from opengams.gdx.context import store

        for load in self._loads.pop(name):
            store(self.ctx, name, load.symbol, load.symbol.records, self._labels, load.replace)
        if name in self.ctx.sets:
            self.ctx.sets[name].arrange(self.rank)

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

    def _exec_alias_decl(self, names: list[str], line: int) -> None:
        what = f"Alias({', '.join(names)})"
        if len(names) < 2:
            raise EvaluationError("Alias requires at least 2 set names", line)
        ctx = self.ctx
        known = {name: root for name in names if (root := ctx.resolve_set_name(name)) == "*" or root in ctx.sets}
        roots = list(dict.fromkeys(known.values()))
        if not roots:
            raise EvaluationError(f"Unknown set in {what}", line)
        if "*" in names and len(roots) > 1:
            name = next(name for name, root in known.items() if root != "*")
            raise EvaluationError(f"{what}: {name!r} is already a set", line)
        if len(roots) > 1:
            raise EvaluationError(f"{what} references multiple distinct sets", line)
        new = [name for name in names if name not in known]
        for name in new:
            self._check_free(name, "alias", line)
        ctx.aliases.update(dict.fromkeys(new, roots[0]))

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
                always_scalar=True,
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

    def _supply_domain(self, symbol: Union[ParamSymbol, VarSymbol, EqSymbol], domain: list[str], line: int) -> None:
        """A declared domain replaces one inferred from use or data; the dimension and the records must fit.

        For an equation the definition must fit too, and a declared domain cannot change to other sets.
        """
        if not domain:
            return
        if (symbol.domain or symbol.always_scalar) and self.ctx.dimension(domain) != self.ctx.dimension(symbol.domain):
            raise EvaluationError(f"Redeclaration of {symbol.name!r} changes its dimension", line)
        if symbol.domain and not symbol.domain_inferred:
            if isinstance(symbol, EqSymbol) and [*map(self.ctx.resolve_set_name, domain)] != [
                *map(self.ctx.resolve_set_name, symbol.domain)
            ]:
                raise EvaluationError(
                    f"Redeclaration of {symbol.name!r} changes its domain from ({','.join(symbol.domain)}) "
                    f"to ({','.join(domain)})", line)
            return
        if isinstance(symbol, EqSymbol) and symbol.definition:
            self._check_equation_head(symbol.definition, domain, line)
        if not isinstance(symbol, ParamSymbol):
            symbol.expand(lambda name: self.ev.find_set(name).elements)  # which knows the universe
            records: Iterable[Key] = dict.fromkeys(key for values in symbol.fields() for key in values)
        else:
            records = symbol.values
        for key in records:
            self._validate_key(symbol.name, domain, key, line)
        symbol.domain, symbol.domain_inferred = domain, False
        self.ev.epoch += 1

    def _redeclared(self, item: Any, has_data: bool) -> Optional[ParamSymbol]:
        """The existing parameter that this declaration adds to, or None if it starts afresh.

        A declaration without data never changes the values; one with data adds under $onMulti.
        """
        existing = self.ctx.params.get(item.name)
        multi = self._mode("multi", item.line)
        domain = getattr(item, "domain", [])
        scalar = isinstance(item, ast.ScalarDeclItem)
        if existing is not None and (domain or has_data or scalar) and (  # "Parameter p;" leaves the dimension open
            existing.domain or existing.values or existing.has_initial_data or existing.always_scalar
        ):
            if self.ctx.dimension(domain) != self.ctx.dimension(existing.domain):
                raise EvaluationError(f"Redeclaration of {item.name!r} changes its dimension", item.line)
            if existing.domain_inferred:
                self._supply_domain(existing, domain, item.line)
        if existing is None or (has_data and not multi):
            return None
        if has_data:
            self._check_data_order(item.name, item.line)
        if domain and not existing.domain:
            return None  # "Parameter p; Parameter p(i);" supplies the domain later
        if multi == "r" and has_data:
            return None
        existing.description = existing.description or item.description
        existing.has_initial_data = existing.has_initial_data or has_data
        existing.always_scalar = existing.always_scalar or scalar
        return existing

    def _exec_param_decl(self, stmt: ast.ParamDecl) -> None:
        for item in stmt.items:
            item = self._with_domain(item, item.data)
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
                for raw, v in item.data.items():
                    for k in self._expand_key(raw, item.line):
                        self._validate_key(item.name, item.domain, k, item.line, is_scalar=sym.is_scalar)
                        sym.set(k, v, is_eps=(raw in item.eps_keys))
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

    def _with_domain(self, item: Any, data: Mapping[Key, float]) -> Any:
        """A data statement without domain uses the declared one, or else the universe."""
        if item.domain or not data or () in data:
            return item
        existing = self.ctx.params.get(item.name)
        domain = existing.domain if existing is not None else []
        return replace(item, domain=list(domain) or ["*"] * max(
            len(full) for key in data for full in self._expand_key(key, item.line)))

    def _exec_table_decl(self, stmt: ast.TableDecl) -> None:
        stmt = self._with_domain(stmt, stmt.data)
        if stmt.domain:
            self._validate_domain_sets(stmt.domain, stmt.line)
        sym = ParamSymbol(
            name=stmt.name,
            domain=stmt.domain,
            description=stmt.description,
            has_initial_data=True,
        )
        sym = self._redeclared(stmt, True) or sym
        for raw, v in stmt.data.items():
            for k in self._expand_key(raw, stmt.line):
                self._validate_key(stmt.name, stmt.domain, k, stmt.line)
                sym.set(k, v, is_eps=(raw in stmt.eps_keys))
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
                self._supply_domain(existing, item.domain, item.line)
                existing.set_type(vtype)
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
                self.ev.infer_domain(vsym, len(key))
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
                vsym.always_scalar = not vsym.domain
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
            existing = self.ctx.eqs.get(item.name)
            if existing is not None:  # keeps its definition, attributes and type
                self._supply_domain(existing, item.domain, item.line)
                existing.description = existing.description or item.description
            else:
                self.ctx.eqs[item.name] = EqSymbol(
                    name=item.name,
                    domain=item.domain,
                    description=item.description,
                )
            self._apply_loads(item.name)

    def _exec_eq_def(self, stmt: ast.EqDef) -> None:
        # Auto-declare if omitted (convenient extension)
        eq = self.ctx.eqs.get(stmt.name) or EqSymbol(name=stmt.name, domain=[])
        if eq.definition is not None and self._mode("multi", stmt.line) != "r":
            raise EvaluationError(f"Equation {stmt.name!r} is already defined (use $onMultiR to replace it)", stmt.line)
        if stmt.indices and not eq.domain:  # the definition supplies the domain
            domain = [
                arg.expr.name if isinstance(arg.expr, ast.SymbolRef) and not arg.expr.indices else "*"
                for arg in stmt.indices
            ]
            if any(isinstance(arg.expr, ast.SymbolRef) and arg.expr.indices for arg in stmt.indices):
                scope = self._equation_scope(stmt)
                domain = ["*"] * len(self.ev.key(stmt.indices, scope, filters=True).parts)
            self._validate_domain_sets(domain, stmt.line)
            self._check_equation_head(stmt, domain, stmt.line)
            self._supply_domain(eq, domain, stmt.line)
            eq.domain_inferred = True
        else:
            self._check_equation_head(stmt, eq.domain, stmt.line)
            eq.always_scalar = not eq.domain
        self.ctx.eqs[stmt.name] = eq
        eq.definition = stmt
        for ref in ast.walk(stmt):  # a load may come before the first solve
            if isinstance(ref, ast.SymbolRef) and ref.indices:
                symbol = self.ctx.vars.get(ref.name) or self.ctx.params.get(ref.name)
                if symbol is not None and not symbol.domain:
                    self.ev.infer_domain(symbol, self._arity(ref.indices))

    def _arity(self, indices: list[ast.IndexArg]) -> int:
        """Number of positions that ``indices`` fill; x(arc(i,j)) and x(arc) fill two."""
        return sum(
            1 if not isinstance(arg.expr, ast.SymbolRef)
            else self._arity(arg.expr.indices) if arg.expr.indices else self.ctx.dimension([arg.expr.name])
            for arg in indices
        )

    def _equation_scope(self, stmt: ast.EqDef) -> Scope:
        scope = Scope(Unit(), {}, {}, in_equation=True)
        self.ev._control(stmt.indices, scope, stmt.line, strict=False)
        return scope

    def _check_equation_head(self, stmt: ast.EqDef, domain: list[str], line: int) -> None:
        """Validate number, domains and labels of the indices in an equation definition."""
        parts = self.ev.key(stmt.indices, self._equation_scope(stmt), filters=True).parts
        expected = self._domain_expanded_dim(domain, line)
        if len(parts) != expected:
            raise EvaluationError(
                f"Equation {stmt.name!r} defined with index arity {len(parts)}, declared with {expected}", line)
        own: list[Optional[str]] = []  # per position the set of its labels, as far as declarations tell
        while len(own) < len(parts):
            part = parts[len(own)]
            if part.index or part.set is None:
                own.append(part.set.name if part.set is not None else None)
            else:  # one position of a multi-dimensional set
                own += self._component_sets([part.set.name], line)
        declared_sets = self._component_sets(domain, line)
        open_ended = False  # whether only the tuples themselves can tell that they are in the domain
        for pos, (part, name, declared) in enumerate(zip(parts, own, declared_sets)):
            if name is None or declared == "*" or self._is_set_compatible_with_domain(name, declared):
                continue
            if name == "*" and not part.index:
                open_ended = True
                continue
            raise EvaluationError(
                f"Domain mismatch in equation {stmt.name!r} at position {pos + 1}: index set "
                f"{part.index or name!r} is not compatible with declared domain {declared!r}", line)
        at = 0
        for d in domain:
            found = self.ctx.resolve_set(d)  # None for "*"
            dim = self.ctx.set_dimension(found) if found is not None else 1
            here = parts[at:at + dim]
            at += dim
            if found is None:
                continue
            labels = [(n, part.literal) for n, part in enumerate(here) if part.literal is not None]
            if labels and not any(all(key[n] == label for n, label in labels) for key in found.elements):
                raise EvaluationError(
                    f"Domain violation for {stmt.name!r}: {'.'.join(label for _, label in labels)!r} "
                    f"is not a member of set {d!r}", line)
            if dim > 1 and found.elements and any(  # without elements, data may still come
                part.set is not found or part.offset != n for n, part in enumerate(here)
            ):
                open_ended = True
        # A condition may leave out the tuples that do not fit. Only the solve can tell, unless it is always true.
        if open_ended and (stmt.cond is None or self.ev.settled(stmt.cond)):
            scope = Scope(Unit(), {}, {}, in_equation=True)
            walk = self.ev.domain(stmt.indices, [], scope, line, strict=False).walk()
            build = self.ev.check(stmt.name, domain, self.ev.key(stmt.indices, scope, filters=True), line)
            frame = scope.unit.start({})
            for _ in walk(frame):
                build(frame)

    def _component_sets(self, domain: list[str], line: int) -> list[str]:
        """The one-dimensional set of every position; ``*`` where a multi-dimensional set declares none."""
        return [
            "*" if name == "*" or self._domain_expanded_dim([name], line) > 1 else name
            for name in self._expand_domain_atomic(domain, line)
        ]

    def _exec_model_decl(self, stmt: ast.ModelDecl) -> None:
        for item in stmt.items:
            equations: dict[str, None] = {}
            excluded: dict[str, None] = {}
            pairs: dict[str, Match] = {}
            from_all: set[str] = set()
            for n, entry in enumerate(item.equations):
                name, remove = entry.lstrip("-"), entry.startswith("-")
                matches: Mapping[str, Match] = {}
                if n in item.pairs:  # "-eq.var" never removes an equation: it matches the flipped one
                    match = self._model_match(name, item.pairs[n], remove, item.line)
                    if remove and name in equations:
                        raise EvaluationError(
                            f"Model {item.name!r}: '{match.text(name)}' adds the flipped equation, but {name!r} is already "
                            f"in the model. '-{name}' removes it, and '-{name}, {match.text(name)}' flips it", item.line)
                    remove = False
                    matches = {name: match}
                elif name in self.ctx.models and name not in self.ctx.eqs:
                    matches = self.ctx.models[name].pairs
                if name == "all" and "all" not in self.ctx.eqs:
                    # The equations declared up to here, also those removed before, in the order of declaration
                    equations = dict.fromkeys([*self.ctx.eqs, *equations])
                    from_all.update(self.ctx.eqs)
                    excluded.clear()
                    continue
                from_all.discard(name)
                target, other = (excluded, equations) if remove else (equations, excluded)
                for en in self._model_equations(name):
                    target[en] = None
                    other.pop(en, None)
                    if remove:
                        pairs.pop(en, None)
                for en, match in matches.items():
                    if not remove and pairs.setdefault(en, match) != match:
                        raise EvaluationError(
                            f"Model {item.name!r} has both {pairs[en].text(en)!r} and {match.text(en)!r}. "
                            f"Use '-{en}' first to change the match", item.line)
            model = self.ctx.models.setdefault(item.name, ModelSymbol(name=item.name, equations=["all"]))
            model.description = model.description or item.description
            if not item.has_data:
                continue
            if model.defined and self._mode("multi", item.line) != "r":
                raise EvaluationError(f"Model {item.name!r} is already defined (use $onMultiR to replace it)", item.line)
            model.equations, model.excluded_equations, model.defined = list(equations), list(excluded), True
            model.pairs, model.from_all = pairs, frozenset(from_all)

    def _model_match(self, equation: str, variables: tuple[str, ...], flipped: bool, line: int) -> Match:
        """Check the symbols of `equation.variable` in a model list; the labels are matched at the solve."""
        if equation not in self.ctx.eqs:
            raise EvaluationError(f"{equation!r} is matched with a variable, but is not a declared equation", line)
        esym = self.ctx.eqs[equation]
        for name in variables:
            if name not in self.ctx.vars:
                raise EvaluationError(f"Equation {equation!r} is matched with {name!r}, which is not a variable", line)
            vsym = self.ctx.vars[name]
            known = all(s.domain or s.always_scalar for s in (esym, vsym))
            if known and self.ctx.dimension(esym.domain) != self.ctx.dimension(vsym.domain):
                raise EvaluationError(f"The dimensions of the match {equation}.{name} do not agree", line)
        return Match(variables, flipped)

    def _model_equations(self, name: str) -> list[str]:
        """The equations a name in a model list stands for: itself, or those of another model."""
        model = self.ctx.models.get(name)
        if model is None or name in self.ctx.eqs:
            return [name]
        if "all" in model.equations:
            return [en for en in self.ctx.eqs if en not in model.excluded_equations]
        return model.equations

    def _exec_gdx(self, stmt: ast.GdxStmt) -> None:
        if not self.allow_file_io:
            raise EvaluationError(
                f"execute_{stmt.action} is disabled in restricted/Studio mode",
                stmt.line,
            )
        if self.check_only and (stmt.action == "unload" or not stmt.filename):
            return  # put_utility, which names the file, is not carried out either
        with self._errors(stmt.line):
            filename = stmt.filename or self._gdx.get("gdxout" if stmt.action == "unload" else "gdxin", "")
            if not filename:
                raise OpenGAMSError(f"execute_{stmt.action} without a file name needs put_utility "
                                    f"'{'gdxout' if stmt.action == 'unload' else 'gdxin'}' first")
            if stmt.action == "unload":
                from opengams.gdx.context import unload

                unload(self.ctx, self._path(default_extension(filename)), self._labels, stmt.items,
                       wants_compression(self._env))
            else:
                self._load(stmt, filename)

    def _load(self, stmt: ast.GdxStmt, filename: str) -> None:
        path = self._find_file(default_extension(filename))
        if path is None and not stmt.filename:
            # GAMS counts the error and goes on: after a batch of runs, a model asks execError which ones failed
            self._print(f"*** execute_{stmt.action}: file not found: {filename}")
            self.system.execerror += 1
            return
        if path is None:
            raise OpenGAMSError(f"File not found: {filename}")
        strict, point = stmt.action == "loaddc", stmt.action == "loadpoint"
        file = open_data(path)
        file.acronyms = self.ctx.acronyms
        try:
            items, new = stmt.items, []
            if point and not items:  # the variables and equations of the program; the others are left alone
                items = [LoadItem(s.name, s.name) for s in file.symbols.values()
                         if s.kind in ("var", "equ") and self._kind_of(s.name) == s.kind]
                if not items:
                    return
            if not items:
                known = [s for s in file.symbols.values() if s.kind != "alias"]
                for symbol in known:
                    self._check_free(symbol.name.lower(), KIND_NAMES[symbol.kind], stmt.line)
                items = [LoadItem(s.name, s.name) for s in known]
                new = [s for s in known if self._kind_of(s.name) is None]
            self._store_all(items, lambda item, kind, dim: (select(file, item, kind, dim), strict, not point),
                            f"execute_{stmt.action}", new, point)
        finally:
            file.close()

    def _store_all(
        self,
        items: list[LoadItem],
        fetch: Callable[[LoadItem, str, Optional[int]], tuple[GdxSymbol, bool, bool]],
        what: str,
        new: Sequence[GdxSymbol] = (),
        point: bool = False,
    ) -> None:
        """Check the records of all items, then store them: a failure changes nothing.

        ``fetch`` gives an item's records, whether the domain is enforced, and whether they
        replace the old ones. ``new`` symbols are declared first. Of variables and equations, a
        ``point`` holds only the levels and marginals.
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
            store(self.ctx, name, symbol, records, self._labels, replace, point)
            self.ctx.assigned.add(name)
            if name in self.ctx.sets:
                self.ctx.sets[name].arrange(self.rank)
        self._learn_labels()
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

    def universe(self) -> SetSymbol:
        """All labels of the program: the set that ``*`` stands for."""
        self._learn_labels()
        return self._all

    def identity(self) -> SetSymbol:
        """The pairs of equal labels: sameas used as a set."""
        self._learn_labels()
        return self._same

    def _learn_labels(self) -> None:
        """Extend both sets in place: compiled code holds on to them."""
        if len(self._all.elements) != len(self._labels):
            for label in self._labels:
                self._all.add((label,))
                self._same.add((label, label))

    def rank(self, key: Key) -> list[int]:
        """Place of a key in the order of the program's labels, in which GAMS visits sets."""
        ranks = self._ranks
        if len(ranks) != len(self._labels):
            ranks = self._ranks = {label: n for n, label in enumerate(self._labels)}
        return [ranks.get(label, len(ranks)) for label in key]

    def undf_allowed(self, value: float, line: int) -> bool:
        return is_na(value) or bool(self._mode("undf", line))

    def symbol_text(self, name: str) -> Optional[str]:
        """Explanatory text of a symbol; None when there is no such symbol."""
        ctx, root = self.ctx, self.ctx.resolve_set_name(name)
        for table in (ctx.params, ctx.vars, ctx.eqs, ctx.models):
            if name in table:
                return table[name].description
        return ctx.sets[root].description if root in ctx.sets else None

    def system_text(self, name: str, line: int) -> str:
        now = time.localtime()
        texts = {
            "date": time.strftime("%m/%d/%y", now), "time": time.strftime("%H:%M:%S", now),
            "title": self.ctx.title, "fn": os.path.splitext(self.filename or "")[0], "ifile": self.filename or "",
            "tab": "\t",
        }
        if name not in texts:
            raise EvaluationError(f"system.{name} is not supported", line)
        return texts[name]

    def _put_path(self, name: str) -> str:
        if not self.allow_file_io:
            raise OpenGAMSError("put files are disabled in restricted/Studio mode")
        path = os.path.abspath(self._path(name))
        roots = [os.path.realpath(root) for root in (self.base_dir, scratch_dir())]
        if not self.allow_exec and not any(
            os.path.commonpath([root, os.path.realpath(path)]) == root for root in roots
        ):
            raise OpenGAMSError(
                f"put file {name!r} lies outside the working and scratch directories: pass --allow-exec to permit it")
        return path

    def _put_text(self, expr: ast.Expr, env: IndexEnv) -> Optional[str]:
        if isinstance(expr, ast.SymbolRef) and expr.attr is None:
            root = self.ctx.resolve_set_name(expr.name)
            if root in self.ctx.sets and expr.indices:  # a set reference prints YES or NO
                return "YES" if self._eval_cond(expr, env) else "NO"
        text = self.ev.string(expr, env)
        if isinstance(expr, ast.SymbolRef) and expr.attr == "te" and self.put.current is not None:
            fill = self.put.get_attr("file", "tf")  # 0, 1: blank without text; 2: the label; 3: always the label
            if fill == 3 or fill == 2 and not text:
                label = self._te_labels.setdefault(id(expr), replace(expr, attr="tl"))
                return self.ev.string(label, env)
        if text is None:
            number = acronym_number(self._eval_numeric(expr, env))
            text = self.ctx.acronyms[number - 1] if 1 <= number <= len(self.ctx.acronyms) else None
        return text

    def _put_number(self, expr: ast.Expr, env: IndexEnv) -> float:
        return self._eval_numeric(expr, env)

    def _put_utility(self, kind: str, text: str, line: int) -> None:
        """Actions of put_utility; those that run commands need --allow-exec, as execute does."""
        kind = kind.lower()
        if kind in ("log", "msg", "msglog"):
            self._print(text)
        elif kind in ("exec", "shell", "exec.checkerrorlevel", "shell.checkerrorlevel"):
            self._exec_execute(ast.ExecuteStmt(line, text, kind.endswith("checkerrorlevel")), f"put_utility '{kind}'")
        elif kind == "exec.async":
            self._exec_execute(ast.ExecuteStmt(line, text, wait=False), f"put_utility '{kind}'")
        elif kind in ("gdxin", "gdxout"):
            self._gdx[kind] = text.strip()
        else:
            raise NotSupportedError(f"put_utility {kind!r} is not supported", line)

    def notice(self, message: str) -> None:
        """Log a message once."""
        if message not in self._notices:
            self._notices.add(message)
            self._print(message)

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

    def _exec_execute(self, stmt: ast.ExecuteStmt, what: str = "execute") -> None:
        self._require_exec(what, stmt.line)
        if self.check_only:
            return
        if not stmt.wait:
            with self._errors(stmt.line):
                self.system.start_job(start_command(
                    stmt.command, os.path.abspath(self.base_dir), self._env, self._find_file))
            return
        with self._errors(stmt.line):
            self.system.errorlevel, output = run_command(
                stmt.command, os.path.abspath(self.base_dir), self._env, self._find_file
            )
        if output:
            self._print(output)
        if self.system.errorlevel and stmt.check:
            raise EvaluationError(f"{what} failed with return code {self.system.errorlevel}: {stmt.command}", stmt.line)

    def _exec_embedded(self, stmt: ast.EmbeddedCodeStmt) -> None:
        self._require_exec("embeddedCode", stmt.line)
        block = stmt.block
        assert block is not None
        if self.check_only:
            return
        from opengams.gdx.context import ContextStore

        with self._errors(stmt.line):
            store = ContextStore(self.ctx, self._labels)
            if block.language.lower() == "connect":
                writes = run_block(block.body, store.symbol, os.path.abspath(self.base_dir), self._find_file)
                names = {self.ctx.resolve_set_name(write[0]) for write in writes}
                for item in block.outputs:
                    if self.ctx.resolve_set_name(item.target) not in names:
                        raise OpenGAMSError(f"{item.target!r} is listed after the Connect code, but no GAMSWriter wrote it")

                def connected(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, bool]:
                    name, symbol, merge, check = writes[int(item.source)]
                    return checked(LoadItem(name, symbol.name), symbol, kind, dim), check == "checked", merge == "replace"

                self._store_all([LoadItem(write[0], str(n)) for n, write in enumerate(writes)], connected, "Connect")
                return
            if block.language:
                if block.language.lower() != "python":
                    raise NotSupportedError(f"Embedded code for {block.language} is not supported (#21)")
                self._session = EmbeddedPython(
                    store, os.path.abspath(self.base_dir), scratch_dir(),
                    log=self._print, find_file=self._find_file,
                )
            elif self._session is None:
                raise OpenGAMSError("continueEmbeddedCode without a preceding pauseEmbeddedCode")
            session = self._session
            changed = session.run(block.body, self._env, args=block.args)
            staged = [(item.target, *write) for item in block.outputs for write in session.writes(item.target)]

            def written(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, bool]:
                _, symbol, merge, check = staged[int(item.source)]
                return symbol, check == "checked", merge != "merge"

            self._store_all([LoadItem(write[0], str(n)) for n, write in enumerate(staged)], written, "embeddedCode")
            for key, value in changed.items():
                self._env.pop(key, None)
                self._env[key] = value
            if not block.pause:
                self._session = None

    # ------------------------------------------------------------------
    # Assignments, Loops, Displays
    # ------------------------------------------------------------------

    def _exec_assign(self, stmt: ast.AssignStmt, env: IndexEnv) -> None:
        name, attr, line = stmt.target.name, stmt.target.attr, stmt.line
        if (name in self.ctx.models or self.put.is_file(name)) and attr is not None:
            if stmt.target.indices:
                kind = "Model" if name in self.ctx.models else "File"
                raise EvaluationError(f"{kind} attribute {name}.{attr} cannot be indexed", line)
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                value = self._eval_numeric(stmt.expr, env)
                if name in self.ctx.models:
                    self._set_model_attr(self.ctx.models[name], attr, value, line)
                else:
                    with self._errors(line):
                        self.put.set_attr(name, attr, value)
            return
        if name in ("execerror", "execseed") and name not in self.ctx.params and not stmt.target.indices:
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                value = self._eval_numeric(stmt.expr, env)
                if name == "execseed":
                    self.system.seed(value)
                else:
                    self.system.execerror = int(value)
            return
        self.ctx.assigned.add(self.ctx.resolve_set_name(name))
        self.ev.unit(stmt, "assign", env, lambda scope: self.ev.assignment(stmt, scope))(env)

    def _set_model_attr(self, model: ModelSymbol, attr: str, value: float, line: int) -> None:
        if attr in MODEL_RESULT_ATTRS:
            model.results[attr] = value
            return
        if attr not in MODEL_OPTION_ATTRS:
            raise EvaluationError(f"Unknown assignable model attribute '.{attr}' on {model.name!r}", line)
        if not math.isfinite(value):
            raise EvaluationError(f"Model attribute {model.name}.{attr} must be finite, got {value}", line)
        model.options[attr] = value

    def assign_set(self, symbol: SetSymbol, records: list[tuple[Key, bool]], line: int) -> None:
        """Store membership; an assignment to a singleton set empties it first."""
        added = [key for key, member in records if member]
        if symbol.singleton:
            symbol.clear()
            if len(added) > 1 and self.ctx.options.get("strictsingleton", 1):
                raise EvaluationError(
                    f"Multiple assignment to singleton set {symbol.name!r} not allowed (see option strictSingleton)",
                    line)
            del added[1:]
        symbol.discard([key for key, member in records if not member])
        for key in added:
            symbol.add(key)
        if added:
            symbol.arrange(self.rank, new=len(added))

    def _exec_loop(self, stmt: ast.LoopStmt, env: IndexEnv) -> None:
        """Visit the domain in the order of the labels; conditions are tested as the loop proceeds.

        Sets in the condition choose the tuples in advance, up to the first part that may fail. A tuple
        they left out can only be due after such a set, or a singleton set used as its index, has grown,
        or after an earlier part has met a special value; then all later tuples are visited.
        """
        conds = conjuncts(stmt.domain.cond)

        def compiled(scope: Scope) -> Callable[[Frame], tuple[list[tuple[str, str, type]], Iterator[list[Key]]]]:
            sets: list[ast.Expr] = []
            params: list[Records] = []
            finite: list[Records] = []  # what the parts before the last of the sets rely on
            for cond in conds:
                if isinstance(cond, ast.SymbolRef) and cond.attr is None and cond.name not in self.ctx.params \
                        and not has_varying_lag(cond):
                    sets.append(cond)
                    finite = list(params)
                if not self.ev.is_safe_condition(cond, params):
                    break
            watched = [found for c in sets if (found := self.ev.find_set(c.name)) is not None]
            domain = self.ev.domain(stmt.domain.items, sets, scope, stmt.line)
            walk, scan = domain.walk(), domain.scan()
            binds = [*domain.free, *domain.implied.items()]
            names = [
                (name, bind.set.name, tuple if n < len(domain.free) else Implied)
                for n, (name, bind) in enumerate(binds) if bind.set is not None
            ]

            def place(keys: list[Key]) -> list[list[int]]:
                return [self.rank(key) for key in keys]

            def tuples(f: Frame) -> Iterator[list[Key]]:
                last: Optional[list[list[int]]] = None
                symbols = [*watched, *(bind.set for bind in scope.unit.singles.values() if bind.set is not None)]
                before = [symbol.grown for symbol in symbols]
                if not special(finite):
                    found = [[tuple([f[slot] for slot in bind.slots]) for _, bind in binds] for _ in walk(f)]
                    found.sort(key=place)
                    for keys in found:
                        yield keys
                        if special(finite) or [symbol.grown for symbol in symbols] != before:
                            last = place(keys)
                            break
                    else:
                        return
                scope.unit.read_singles(f)
                for _ in scan(f):
                    keys = [tuple([f[slot] for slot in bind.slots]) for _, bind in binds]
                    if last is None or place(keys) > last:
                        yield keys
                        scope.unit.read_singles(f)

            return lambda f: (names, tuples(f))

        names, tuples = self.ev.unit(stmt, "loop", env, compiled)(env)
        for keys in tuples:
            inner = dict(env)
            for (name, set_name, entry), key in zip(names, keys):
                inner[name] = entry((set_name, key))
            if all(self._eval_cond(cond, inner) for cond in conds) and not self._run_body(stmt.body, inner):
                break

    def _exec_display(self, stmt: ast.DisplayStmt, env: IndexEnv) -> None:
        if stmt.cond is not None and not self._eval_cond(stmt.cond, env):
            return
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
            v.expand(self.ctx.members)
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
                    "scale": v.scale,
                    None: v.level,
                }.get(attr, v.level)
            if not v.domain:
                return DisplayRecord(line, label, table.get((), 0.0), dim=0)
            return DisplayRecord(line, label, dict(table), dim=self._domain_expanded_dim(v.domain, line))

        if name in self.ctx.eqs:
            eq = self.ctx.eqs[name]
            table = {"l": eq.level, "m": eq.marginal, "scale": eq.scale, None: eq.level}.get(attr, eq.level)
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

        s = self.ctx.resolve_set(name)
        if s is not None:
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

        no_objective = problem_type_str.lower() in NO_OBJECTIVE_TYPES
        pairs = m.pairs if problem_type_str.lower() == "mcp" else {}  # other model types ignore them
        obj_name = objective_var.lower()
        if no_objective:
            if obj_name:
                raise ModelError(f"{problem_type_str.upper()} model {model_name!r} cannot have an objective variable")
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
                    if en in m.from_all:
                        self.notice(f"Model {m.name!r}: equation {en!r} of 'all' has no definition and is left out")
                        continue
                    raise ModelError(f"Equation {en!r} declared but never defined with '..'")
                if en not in eq_names:
                    eq_names.append(en)

        # Variable registry (allocated lazily as referenced by equations, plus objective var first)
        var_list: list[VariableIR] = []
        hold_fixed = bool(m.options.get("holdfixed"))
        for vsym in self.ctx.vars.values():
            vsym.columns.clear()

        def add_column(vsym: VarSymbol, key: Key) -> int:
            lo, up = vsym.effective_bounds(key)
            if lo == up and hold_fixed and vsym.name != obj_name:
                vsym.columns[key] = -1  # a constant
                return -1
            init_val = vsym.level[key]
            if math.isfinite(lo) and init_val < lo:
                init_val = lo
            if math.isfinite(up) and init_val > up:
                init_val = up
            col = len(var_list)
            var_list.append(
                VariableIR(
                    col=col,
                    symbol=vsym.name,
                    indices=key,
                    var_type=vsym.var_type,
                    lower=lo,
                    upper=up,
                    initial=init_val,
                    description=vsym.description,
                    scale=vsym.scale[key],
                )
            )
            vsym.columns[key] = col
            return col

        # Ensure objective variable exists at column 0 (CNS and MCP have none)
        obj_col = -1 if no_objective else add_column(self.ctx.vars[obj_name], ())

        # Expand every equation over its index domain with endogenous-var numeric guard active
        equations_ir: list[EquationIR] = []
        self.ev.new_column = add_column
        originals = self._originals = Originals(self, pairs)
        for en in eq_names:
            self._generate_rows(self.ctx.eqs[en], equations_ir, hold_fixed, originals, pairs.get(en))
        obj_col, var_list = _drop_unused(var_list, equations_ir, obj_col)
        if pairs:
            def is_fixed(name: str, key: Key) -> bool:
                low, up = self.ctx.vars[name].effective_bounds(key)
                return low == up

            equations_ir = match_pairs(
                m.name, var_list, equations_ir, {en: match.variables for en, match in pairs.items()}, is_fixed)
        originals.columns.update({(v.symbol, v.indices): v.col for v in var_list})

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
        relaxed = {"rminlp": "nlp", "rmiqcp": "qcp"}.get(problem_type_str.lower())
        try:
            ptype = ProblemType(relaxed or problem_type_str.lower())
        except ValueError as exc:
            raise ModelError(f"Unsupported model type {problem_type_str!r}") from exc

        # The relaxed types make discrete variables continuous
        if ptype == ProblemType.RMIP or relaxed:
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
            undecided=originals.undecided,
        )
        validate_problem(problem)
        return problem

    def _generate_rows(
        self, esym: EqSymbol, rows: list[EquationIR], hold_fixed: bool, originals: Originals,
        match: Optional[Match] = None,
    ) -> None:
        """Expand one equation over its sparse domain.

        With holdfixed, rows left without variables are tested and not passed to the solver. Not so the rows
        ``match`` pairs with a variable: their sign decides at which bound it is.
        """
        edef = esym.definition
        assert edef is not None
        sense = EqSense(edef.sense)
        flipped = match is not None and match.flipped
        if flipped:
            sense = {EqSense.LE: EqSense.GE, EqSense.GE: EqSense.LE}.get(sense, sense)

        constant: dict[Key, EquationIR] = {}  # rows without variables
        try:
            for key, lhs, rhs, vacuous in self.ev.unit(edef, "equation", {}, self._equation_rows(esym), in_equation=True)({}):
                if vacuous and match is not None:
                    raise EvaluationError("An infinite side is not possible in an equation that is matched with a variable")
                if flipped:
                    lhs, rhs = (-side if isinstance(side, float) else sym_neg(side) for side in (lhs, rhs))
                diff = sym_sub(lhs, rhs)
                row = EquationIR(
                    row=len(rows), symbol=esym.name, indices=key, sense=EqSense.FREE if vacuous else sense,
                    description=esym.description,
                    scale=esym.scale[key], exact=functools.partial(originals.get, esym.name, key),
                )
                if isinstance(diff, (float, AffineExpr)):
                    diff = AffineExpr(diff) if isinstance(diff, float) else diff.prune()
                    if not all(map(math.isfinite, (diff.const, *diff.coeffs.values()))):
                        raise EvaluationError(f"Overflow in equation {row.full_name}")
                    row.linear_coeffs = diff.coeffs
                    row.rhs = 0.0 if diff.const == 0.0 else -diff.const
                    if hold_fixed and not diff.coeffs and match is None:
                        if not vacuous:
                            constant[key] = row
                        continue
                else:
                    assert isinstance(diff, NLNode)
                    row.is_linear, row.nl_node, row.nl_eval = False, diff, diff.eval_and_grad
                    # Preserve pure constant RHS for accurate GAMS listing & activity levels
                    row.rhs = rhs or 0.0 if isinstance(rhs, float) else 0.0
                    row.expr_text = "<nonlinear expression>"
                rows.append(row)
            if constant and sense != EqSense.FREE:
                for key, node in self.original_rows(esym.name, {}, match, set(constant)).items():
                    low, high = precise_interval(node, ())
                    verdict = holds(sense, (low, high))
                    if verdict is None:
                        originals.undecided.append(constant[key].full_name)
                    elif not verdict:
                        raise EvaluationError(f"Equation {constant[key].full_name} has only fixed variables or terms that cancel and is "
                                              f"infeasible by {max(low, -high):g}")
        except EvaluationError as exc:
            raise EvaluationError(exc.message, exc.line or edef.line) from exc

    def _equation_rows(
        self, esym: EqSymbol, keys: Optional[set[Key]] = None
    ) -> Callable[[Scope], Callable[[Frame], Iterator[tuple[Key, SymExpr, SymExpr, bool]]]]:
        """Compiles the labels, left and right side of all rows of an equation, or of those in ``keys``.

        The last item tells that the row always holds, as ``x =l= inf`` does; its infinite side is given as 0.
        """
        edef = esym.definition
        assert edef is not None

        def compiled(scope: Scope) -> Callable[[Frame], Iterator[tuple[Key, SymExpr, SymExpr, bool]]]:
            domain = self.ev.domain(edef.indices, conjuncts(edef.cond), scope, edef.line, strict=False)
            walk = domain.walk(ordered=True)
            plan = self.ev.key(edef.indices, scope, filters=True)
            build = self.ev.check(esym.name, esym.domain, plan, edef.line, not esym.domain)
            left, right = self.ev.sym(edef.lhs, scope), self.ev.sym(edef.rhs, scope)
            # The infinity that makes a side without variables hold for any finite value of the other one
            limits = {"=l=": (-INF, INF), "=g=": (INF, -INF)}.get(edef.sense)
            bounds = [
                (n, self.ev.num(side, scope), limits[n]) for n, side in enumerate((edef.lhs, edef.rhs))
                if not self.ev.has_variable(side)] if limits and self.ev.has_variable(
                    ast.BinaryOp(edef.line, "-", edef.lhs, edef.rhs)) else []

            def generate(f: Frame) -> Iterator[tuple[Key, SymExpr, SymExpr, bool]]:
                seen: set[Key] = set()
                for _ in walk(f):
                    key = build(f)
                    if plan.lags:  # e(t+1) has a row wherever t+1 exists
                        if None in key:
                            continue
                        if key in seen:
                            raise EvaluationError(
                                f"The lags in the head of equation {esym.name!r} give {'.'.join(key)!r} twice", edef.line)
                        seen.add(key)
                    if keys is not None and key not in keys:
                        continue
                    vacuous = next((n for n, value, limit in bounds if value(f) == limit), None)
                    yield key, 0.0 if vacuous == 0 else left(f), 0.0 if vacuous == 1 else right(f), vacuous is not None

            return generate

        return compiled

    def original_rows(
        self, equation: str, columns: Mapping[tuple[str, Key], int], match: Optional[Match],
        keys: Optional[set[Key]] = None,
    ) -> dict[Key, NLNode]:
        """lhs - rhs of the rows of an equation as written: no constants folded, and fixed variables as constants."""
        absent: dict[tuple[str, Key], NLAbsent] = {}

        def variable(symbol: VarSymbol, key: Key) -> NLNode:
            low, up = symbol.effective_bounds(key)
            if low == up:
                return NLConst(low)
            col = columns.get((symbol.name, key))
            return NLVar(col) if col is not None else absent.setdefault(
                (symbol.name, key), NLAbsent(-1 - len(absent), low, up))

        scope = Scope(Unit(), {}, {}, in_equation=True)
        with self.ev.unfolded(variable):
            generate = self._equation_rows(self.ctx.eqs[equation], keys)(scope)
        rows: dict[Key, NLNode] = {}
        for key, lhs, rhs, _ in generate(scope.unit.start({})):
            node: NLNode = NLBinOp("-", _to_nl(lhs), _to_nl(rhs))
            rows[key] = NLUnaryOp("-", node) if match is not None and match.flipped else node
        return rows

    def _exec_solve(self, stmt: ast.SolveStmt) -> None:
        self._check_execerror(stmt.line)
        started = time.perf_counter()
        problem = self.instantiate_model(
            model_name=stmt.model_name,
            problem_type_str=stmt.problem_type,
            sense_str=stmt.sense,
            objective_var=stmt.objective,
        )
        msym = self.ctx.models[stmt.model_name]
        msym.last_problem = problem
        generated = time.perf_counter() - started
        if msym.options.get("scaleopt") and any(v.scale != 1.0 for v in (*problem.variables, *problem.equations)):
            self.notice(f"{msym.name}.scaleOpt: the solvers of OpenGAMS scale the model themselves; .scale is not used")
        if msym.options.get("optfile"):
            number = msym.options["optfile"]
            self.notice(f"{msym.name}.optfile = {number:g}: solver option files are not read by OpenGAMS")
        savepoint = msym.options.get("savepoint", self.ctx.options.get("savepoint"))
        if savepoint:
            self.notice(f"{msym.name}.savepoint = {savepoint:g}: savepoint files are not written by OpenGAMS")

        if self.check_only:
            self._had_skipped_solve = True
            result = SolveResult(
                solver_name="check-only",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.NO_SOLUTION,
                message="Model checked (solve skipped)",
            )
            msym.last_result = result
            msym.results = self._solve_results(problem, result, generated)
            self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))
            return

        # Pick solver override: CLI forced_solver > GAMS option <problem_type> > default registry
        solver_pref = self.forced_solver or problem.options.get(stmt.problem_type)
        general = problem.options.get("solver")
        if general and not solver_pref:
            from opengams.solvers.registry import DEFAULT_REGISTRY

            solver_pref = general if DEFAULT_REGISTRY.applies(str(general), problem.problem_type) else None
        if self.solve_callback is not None:
            result = self.solve_callback(problem, str(solver_pref) if solver_pref else None)
        else:
            from opengams.solvers.registry import solve_problem

            result = solve_problem(problem, solver_name=str(solver_pref) if solver_pref else None)

        msym.last_result = result
        msym.results = self._solve_results(problem, result, generated)
        self._originals.close()  # from here on the program can change the data
        self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))

        # Write the solver's final point back into the symbol tables (.l, .m), feasible or not, as GAMS
        # does; without a point, clear stale values
        if result.primal:
            for v in problem.variables:
                vsym = self.ctx.vars[v.symbol]
                vsym.level[v.indices] = result.primal[v.col] + 0.0
                if result.reduced_costs and v.col < len(result.reduced_costs):
                    vsym.marginal[v.indices] = result.reduced_costs[v.col] + 0.0
                else:
                    vsym.marginal.reset(v.indices)

            for eq in problem.equations:
                esym = self.ctx.eqs[eq.symbol]
                if result.equation_levels and eq.row < len(result.equation_levels):
                    esym.level[eq.indices] = result.equation_levels[eq.row] + 0.0
                else:
                    esym.level.reset(eq.indices)
                if result.duals and eq.row < len(result.duals):
                    esym.marginal[eq.indices] = result.duals[eq.row] + 0.0
                else:
                    esym.marginal.reset(eq.indices)
        else:
            # Clear stale primal/dual values when solve returns no feasible solution
            for v in problem.variables:
                vsym = self.ctx.vars[v.symbol]
                vsym.level.reset(v.indices)
                vsym.marginal.reset(v.indices)
            for eq in problem.equations:
                esym = self.ctx.eqs[eq.symbol]
                esym.level.reset(eq.indices)
                esym.marginal.reset(eq.indices)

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

    @staticmethod
    def _solve_results(problem: OptimizationProblem, result: SolveResult, generated: float) -> dict[str, float]:
        """Model attributes after a solve. Infeasibilities are NA when the solver returned no point."""
        count, total, worst, redefined = 0.0, 0.0, 0.0, 0
        if problem.problem_type == ProblemType.MCP and result.has_feasible_solution:
            # rows that hold as complementarity, but not as the =e=, =g= or =l= they are written with
            for eq in problem.equations:
                if eq.pair_col >= 0:
                    slack = result.reduced_costs[eq.pair_col]
                    redefined += {EqSense.EQ: abs(slack), EqSense.GE: -slack, EqSense.LE: slack}.get(eq.sense, 0) > 1e-6
        if not result.has_feasible_solution:
            count = total = worst = NA
            violations = row_violations(problem, result.primal) if result.primal else None
            if violations is not None:
                count, total, worst = float(len(violations)), sum(violations), max(violations, default=0.0)
        return {
            "solvestat": float(result.solve_status.value), "modelstat": float(result.model_status.value),
            "objval": result.objective_value if result.objective_value is not None else 0.0,
            "resusd": result.solve_time, "resgen": generated, "iterusd": float(result.iterations),
            "nodusd": float(result.nodes), "numvar": float(problem.num_vars), "numequ": float(problem.num_eqs),
            "numnz": float(problem.num_nonzeros), "numinfes": count, "suminfes": total, "maxinfes": worst,
            "numredef": float(redefined),
        }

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
        """Check the sets of a domain; an alias of the universe becomes ``*``."""
        for n, d in enumerate(domain):
            if self.ctx.resolve_set_name(d) == "*":
                domain[n] = "*"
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

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------

    def _eval_cond(self, expr: ast.Expr, env: IndexEnv) -> bool:
        return self.ev.condition(expr, env)

    def _eval_numeric(self, expr: ast.Expr, env: IndexEnv) -> float:
        return self.ev.number(expr, env)

    def _get_model_attr(self, m: ModelSymbol, attr: str, line: int) -> float:
        if attr in MODEL_RESULT_ATTRS:
            return m.results.get(attr, 0.0)
        if attr in m.options:
            return float(m.options[attr])
        if attr in MODEL_OPTION_ATTRS:
            return float(self.ctx.options.get(attr, 0.0))
        raise EvaluationError(f"Unknown model attribute '.{attr}' on model {m.name!r}", line)
