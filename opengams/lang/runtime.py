"""GAMS runtime interpreter, symbol table, and algebraic model instantiator."""

from __future__ import annotations

import functools
import itertools
import json
import logging
import math
import os
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, Optional, Sequence, Union

from opengams.errors import (
    EvaluationError, ModelError, NotSupportedError, OpenGAMSError, ParseError, SourceError, naming, nesting
)
from opengams.gdx.binary import write_gdx
from opengams.gdx.connect import run_block
from opengams.gdx.exchange import (
    KIND_NAMES, LoadItem, checked, default_extension, domain_entries, domains_first, fill, in_domain, one_element, open_data, select,
    wants_compression,
)
from opengams.gdx.model import NA, GdxSymbol, Key, domain_dimension, equation_bounds, fold_label, in_order, is_na, ranking
from opengams.ir import (
    DISCRETE_TYPES,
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
    distinct,
    holds,
    match_pairs,
    quoted_label,
    row_violations,
    validate_problem,
)
from opengams.lang import ast_nodes as ast
from opengams.lang.ad import (
    AffineExpr, NLAbsent, NLBinOp, NLConst, NLNode, NLUnaryOp, NLVar, SymExpr, _to_nl, additive_constant,
    format_affine_equation, sym_neg, sym_sub,
)
from opengams.lang.arith import INF, SystemState, acronym_number, add as arith_add
from opengams.lang.compile_check import Checker, check_program
from opengams.lang.evaluator import (
    DERIVED_ATTRS, LOGICAL_OPS, VALUE_OPS, Evaluator, Frame, Implied, IndexEnv, Records, Scope, Unit, conjuncts,
    has_varying_lag, special, unwind_left
)
from opengams.lang.parser import MATCH_EXPR, SET_REFERENCE, _split_label_tuple, parse_gams
from opengams.lang.dimensions import Dimensions
from opengams.lang.embedded import EmbeddedPython, PythonGlobals
from opengams.lang.external import ignore_case, run_command, start_command
from opengams.lang.grid import ASYNC_LINKS, GRID_TEST, THREADS_TEST, SolveGrid, SolveJob
from opengams.lang.precise import precise_interval
from opengams.lang.preprocessor import CompileLoad, ModeLog, scratch_dir
from opengams.lang.put import PAGE_NUMBER, PutFiles, SymbolName
from opengams.lang.symbols import removed_records
from opengams.lang.storage import FIELD_NAMES, EqSymbol, ParamSymbol, SetSymbol, VarSymbol, restore, snapshot

logger = logging.getLogger(__name__)

_ANY = math.inf
_COUNT, _INTEGER, _SWITCH = (True, 0, _ANY), (True, -_ANY, _ANY), (True, 0, 1)
_AMOUNT, _REAL = (False, 0, _ANY), (False, -_ANY, _ANY)
_CELLS = {f"{kind}{n}": limits for kind, limits in (("integer", _INTEGER), ("real", _REAL)) for n in range(1, 6)}

# Numbers that options and model attributes of the same name take: whether whole, the least and the largest
_SHARED: dict[str, tuple[bool, float, float]] = {
    "bratio": _AMOUNT, "domlim": _COUNT, "fddelta": _AMOUNT, "fdopt": _COUNT, "holdfixed": _SWITCH, "iterlim": _COUNT,
    "limcol": _COUNT, "limrow": _COUNT, "mcprholdfx": _SWITCH, "nodlim": _COUNT, "optca": _AMOUNT, "optcr": _AMOUNT,
    "reform": _INTEGER, "requestmarginals": (True, -1, 2), "reslim": _AMOUNT, "savepoint": (True, 0, 4),
    "solprint": (True, 0, 2), "solvelink": (True, 0, 7), "sysout": _SWITCH, "threads": _INTEGER, "workfactor": _AMOUNT,
    "workspace": _AMOUNT, **_CELLS,
}
OPTION_NUMBERS = {
    **_SHARED, "asyncsollst": _SWITCH, "checkerrorlevel": _SWITCH, "decimals": (True, 0, 8), "dispwidth": (True, 10, 31),
    "dualcheck": _SWITCH, "ecimplicitload": _SWITCH, "execseed": _COUNT, "forlim": _COUNT, "holdfixedasync": _SWITCH, "maxgenericfiles": _COUNT,
    "profile": _COUNT, "profiletol": _AMOUNT, "seed": _COUNT, "solslack": _SWITCH, "sparserun": _SWITCH,
    "strictsingleton": _SWITCH, "threadsasync": _INTEGER, "work": _COUNT,
    **dict.fromkeys(("sys11", "sys15", "sys16", "sys17", "sys19"), _INTEGER),  # how GAMS stores and sorts records
}
MODEL_NUMBERS = {
    **_SHARED, "cheat": _AMOUNT, "cutoff": _REAL, "defpoint": (True, 0, 2), "dictfile": _COUNT, "optfile": _COUNT,
    "prioropt": _REAL, "scaleopt": _REAL, "tolinfeas": _AMOUNT, "tolinfrep": _AMOUNT, "tolopt": _AMOUNT, "tolproj": _AMOUNT,
    "tryint": _REAL, "trylinear": _REAL,
}
# What a model attribute is if neither it nor the option has been set
OPTION_DEFAULTS = {
    "bratio": 0.25, "limcol": 3, "limrow": 3, "requestmarginals": -1, "solprint": 1, "solvelink": 2, "tolinfrep": 1e-13,
    "workfactor": 1, "solveopt": 1,
}
OPTION_WORDS = {
    "solprint": {"off": 0, "on": 1, "silent": 2}, "sysout": {"off": 0, "on": 1}, "ecimplicitload": {"off": 0, "on": 1}}

# Set before a solve and meant for the solver, but without effect on those of OpenGAMS
UNUSED_ATTRS = {
    "cheat": "every solution counts, however small the improvement", "cutoff": "no part of the search is left out",
    "defpoint": "solvers start from the current levels", "prioropt": "solvers choose the branching order themselves",
    "tolinfeas": "rows without variables may be off by 1e-6", "tolproj": "levels are stored as the solver returns them",
    "tryint": "solvers start from the current levels",
}

# Results of the last solve, which a program may overwrite (as MANAGE-WB does to steer its retries)
MODEL_RESULT_ATTRS = {
    "solvestat", "modelstat", "objval", "objest", "absgap", "relgap", "resusd", "resgen", "iterusd", "numvar", "numdvar",
    "numequ", "numnz", "numinfes", "suminfes", "maxinfes", "meaninfes", "numnopt", "nodusd", "numredef", "marginals", "line",
    "procused", "linkused", "etsolve", "etsolver", "number", "handle", "domusd", "etalg", "numdepnd", "numvarproj",
    "numnlnz", "numnlins", "rescalc", "resderiv", "resin", "resout", "robj", "sysident", "sysver",
    "rngbndmax", "rngbndmin", "rngmatmax", "rngmatmin", "rngrhsmax", "rngrhsmin",
}
# The values of m.procUsed
MODEL_TYPE_NUMBERS = dict(zip(
    "lp mip rmip nlp mcp mpec rmpec cns dnlp rminlp minlp qcp miqcp rmiqcp emp".split(), range(1, 16)))

# These print something in GAMS, and take no value
FLAG_OPTIONS = {"dmpopt", "dmpsym", "dmpusersym", "eject", "measure", "memorystat", "subsystems"}
# Only these values mean what OpenGAMS does
FIXED_OPTIONS = {"solveopt": ("merge", 1), "intvarup": (0,)}


def check_number(name: str, value: Any, limits: tuple[bool, float, float], what: str, line: int) -> Union[int, float]:
    """``value`` as an int or float, if the option or attribute can have it."""
    whole, least, most = limits
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or whole and value != int(value):
        raise EvaluationError(f"{what} requires a finite {'integer' if whole else 'numeric'} value, got {value!r}", line)
    if not least <= value <= most:
        allowed = "non-negative" if most == _ANY else f"between {least} and {most}"
        raise EvaluationError(f"{what} must be {allowed}, got {value!r}", line)
    return int(value) if whole else float(value)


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
        self.doubtful: list[str] = []  # equations with a condition that floats may get wrong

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
    data: Any  # float, str, list[tuple[str, ...]] (a set) or dict[tuple[str, ...], float]
    dim: int = 0
    kind: str = ""  # PARAMETER, SET and so on; empty for text
    text: str = ""  # the explanatory text of the symbol
    default: Optional[float] = 0.0  # the value that is not shown; None shows all
    decimals: int = 3
    layout: tuple[int, ...] = ()  # index positions in the rows and in the columns, from "option x:d:r:c"
    width: int = 10  # of the labels in column headings: option dispWidth
    follows: bool = False  # another item of the same statement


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
    external_inputs: set[str] = field(default_factory=set)
    assigned: set[str] = field(default_factory=set)  # sets and parameters changed by statements
    applied_overrides: set[str] = field(default_factory=set)
    unknown_param_overrides: list[str] = field(default_factory=list)
    values_read: dict[str, list[str]] = field(default_factory=dict)  # of each compile-time %variable%
    vars: dict[str, VarSymbol] = field(default_factory=dict)
    eqs: dict[str, EqSymbol] = field(default_factory=dict)
    models: dict[str, ModelSymbol] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=lambda: {
        "decimals": 3,
        "optcr": 1e-6,
        "optca": 1e-9,
        "iterlim": 100000,
        "reslim": 60.0,
    })
    display_formats: dict[str, tuple[int, ...]] = field(default_factory=dict)  # decimals {, rows, columns}
    displays: list[DisplayRecord] = field(default_factory=list)
    solves: list[SolveRecord] = field(default_factory=list)
    log: list[str] = field(default_factory=list)  # output of put_utility, execute and embedded code
    acronyms: list[str] = field(default_factory=list)
    # The unique elements, lower case -> spelling, in entry order: that of the first occurrence in the program, in which
    # sets are visited and written. Those that only come up while the program runs follow
    labels: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # of declared symbols: lower case -> spelling
    page_width: int = 32767  # of the listing

    def spell(self, key: Key) -> Key:
        """The labels of a key as GAMS shows them: in the spelling of their first occurrence."""
        labels = self.labels
        return tuple([labels.get(label, label) for label in key])

    def spell_all(self, keys: Collection[Key]) -> list[Key]:
        """The same for many keys of one symbol: an index position at a time, which is faster."""
        names = self.labels
        if all(low == label for low, label in names.items()):
            return list(keys)
        columns = ([key[n] for key in keys] for n in range(len(next(iter(keys), ()))))
        return list(zip(*[map(names.get, column, column) for column in columns])) or [()] * len(keys)

    def in_order(self, keys: Collection[Key]) -> list[Key]:
        """Keys of one symbol by the entry order of their labels, the first index varying slowest."""
        return in_order(keys, ranking(self.labels))

    def file_labels(self, names: Iterable[str] = ()) -> dict[str, str]:
        """The labels that a GDX or OGDX file of these symbols needs, in entry order (UG_GamsCall, "gdxUels")."""
        used: dict[str, None] = {}
        for name in names or [*self.sets, *self.params, *self.vars, *self.eqs, *self.aliases]:
            name = self.resolve_set_name(name)
            if name == "*":  # an alias of the universe
                return dict(self.labels)
            keys: Iterable[Key] = ()
            if name in self.sets:
                keys = self.sets[name].elements
            elif name in self.params:
                keys = self.params[name].values
            elif single := self.vars.get(name) or self.eqs.get(name):
                single.expand(self.members)
                keys = itertools.chain.from_iterable(single.fields())
            used.update(dict.fromkeys(itertools.chain.from_iterable(keys)))
        return {low: label for low, label in self.labels.items() if low in used} | {
            low: low for low in used if low not in self.labels}

    def full_name(self, item: Union[VariableIR, EquationIR]) -> str:
        """x(i,j) of a single variable or equation, as spelled in the program."""
        name = self.names.get(item.symbol, item.symbol)
        return f"{name}({','.join(self.spell(item.indices))})" if item.indices else name

    def full_names(self, items: Sequence[Union[VariableIR, EquationIR]]) -> list[str]:
        """Their full names; those that look the same have quoted labels."""
        def quoted(item: Union[VariableIR, EquationIR]) -> str:
            name = self.names.get(item.symbol, item.symbol)
            return f"{name}({','.join(map(quoted_label, self.spell(item.indices)))})" if item.indices else name

        return distinct(items, self.full_name, quoted)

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


class NormalAbort(Exception):
    """Clean early termination triggered by ``abort.noError``."""


def _is_elseif(body: list[ast.Statement]) -> bool:
    return len(body) == 1 and isinstance(body[0], ast.IfStmt)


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
        record_solve: Optional[Callable[[SolveRecord], None]] = None,
        max_passes: float = math.inf,
    ) -> None:
        self.solve_callback = solve_callback
        self.forced_solver = forced_solver
        self.base_dir = base_dir
        self.param_overrides = {k.lower(): v for k, v in (param_overrides or {}).items()}
        self.check_only = check_only
        self.allow_file_io = allow_file_io
        self.allow_exec = allow_exec
        self.gams_args = gams_args
        self.max_passes, self._passes = max_passes, 0  # of all loop statements together, whatever forLim says
        self.filename = filename
        self._modes: Optional[ModeLog] = None
        self._had_skipped_solve = False
        self.ctx = ExecutionContext(base_dir=base_dir)
        self.ran_in_rust = False
        self.record_solve = record_solve
        self.model_results_read: set[str] = set()  # only the current statement, including short-circuit conditions
        self.system = SystemState()
        self.put = PutFiles(self._put_path, self._put_text, self._put_number, self._put_utility)
        self.grid = SolveGrid(self._load_solution, self._count_error)
        self.ev = Evaluator(self)
        self._all = SetSymbol("*", [])
        self._ranks: dict[str, int] = {}
        self._same = SetSymbol("sameas", ["*", "*"])
        self._notices: set[str] = set()
        self._te_labels: dict[int, ast.SymbolRef] = {}  # i.te in a put statement -> i.tl
        self._pending: list[CompileLoad] = []
        self._env: dict[str, Optional[str]] = {}
        self._session: Optional[EmbeddedPython] = None  # paused embedded code
        self._program = ast.Program()
        self._python: Optional[PythonGlobals] = None  # of the running program, once it is needed
        self._dimensions: Optional[Dimensions] = None  # the same
        self._settled: dict[str, int] = {}  # index positions that symbols got while running, though they may be empty again
        self._gdx: dict[str, str] = {}  # files named by put_utility 'gdxin' and 'gdxout'

    def run_source(self, source: str) -> ExecutionContext:
        from opengams._backend import run

        ctx = run(self, source)
        return self.run_in_python(source) if ctx is None else ctx

    def run_in_python(self, source: str) -> ExecutionContext:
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
        from opengams._backend import check_continuation

        check_continuation(self)
        self._program, self._python, self._dimensions = program, None, None
        self._settled.update((name, self.ctx.set_dimension(symbol)) for name, symbol in self.ctx.sets.items())
        for table in (self.ctx.params, self.ctx.vars, self.ctx.eqs):  # what an earlier program left
            self._settled.update((name, self.ctx.dimension(symbol.domain)) for name, symbol in table.items())
        self.ctx.title = program.title
        self.ctx.source = program.source
        self._modes = program.modes
        self._env = dict(program.env)
        self.ctx.values_read = program.values_read
        self.ctx.names = program.names()
        for low, label in program.labels().items():  # after those of a program that ran before
            self._labels.setdefault(low, label)
        self.ctx.page_width = int(self._call_option(32767, 72, 32767, "pagewidth", "pw"))
        if program.aborted_no_error:
            for msg in program.compile_log:
                self._print(msg)
            return self.ctx
        checker = check_program(program, self.ctx, self.param_overrides, self.put.files)
        try:
            self._execute(program, checker)
        except NormalAbort:
            pass
        except Exception:
            with suppress(OpenGAMSError):  # what was put so far may explain the error
                self.put.close_all()
            raise
        except BaseException:  # Ctrl-C
            self.grid.interrupt()
            raise
        finally:
            left = self.grid.close()
        if left:
            self._print(f"{len(left)} asynchronous solve(s) ended without handleCollect: "
                        + ", ".join(left[:5]) + (", ..." if len(left) > 5 else ""))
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

    def _count_error(self, message: str) -> None:
        """An execution error in the sense of GAMS: the program goes on, but has to reset execError."""
        self._print(f"*** {message}")
        self.system.execerror += 1

    def _execute(self, program: ast.Program, checker: Checker) -> None:
        try:
            with nesting(lambda: stmt.line):
                # Compile declarations in order. Only replacements of model lists and
                # equation definitions need to stay between the solves that use them.
                self._pending = list(reversed(program.loads))
                executable = []
                for i, stmt in enumerate(program.statements):
                    self._loads_before(stmt.line)
                    checker.check_labels(i, self.ctx)
                    if type(stmt) not in DECLARATIONS:
                        executable.append(stmt)
                    elif isinstance(stmt, ast.ModelDecl) and executable:
                        # Keep model replacements between solves. Bind /all/ at its declaration.
                        executable.append(replace(stmt, all_equations=list(self.ctx.eqs)))
                    elif isinstance(stmt, ast.EqDef) and stmt.name in self.ctx.eqs and self.ctx.eqs[stmt.name].definition:
                        executable.append(stmt)
                    else:
                        self._exec_stmt(stmt, env={})
                while self._pending:
                    self._store_load(self._pending.pop())
                self.ctx.external_inputs.update(checker.external)
                if self.param_overrides:
                    self._apply_overrides(program)
                for stmt in executable:
                    self._exec_stmt(stmt, env={})
        except (EvaluationError, ModelError, NotSupportedError, ParseError) as exc:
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
        if not isinstance(stmt, ast.AbortStmt) or stmt.cond is not None:  # keep the guard of if(..., abort ...)
            self.model_results_read.clear()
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
            while not (met := self._eval_cond(stmt.cond, env)) and _is_elseif(stmt.else_body):
                stmt = stmt.else_body[0]
            for s in stmt.then_body if met else stmt.else_body:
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
                if stmt.no_error:
                    if stmt.message:
                        self.ctx.displays.append(DisplayRecord(stmt.line, "", stmt.message, dim=0))
                    if stmt.items:
                        self._exec_display(ast.DisplayStmt(stmt.line, stmt.items), env)
                    message = " ".join(
                        [stmt.message, *(i.value for i in stmt.items if isinstance(i, ast.StringLit))]
                    ).strip()
                    if message:
                        self._print(f"abort.noError: {message}")
                    raise NormalAbort()
                self._exec_display(ast.DisplayStmt(stmt.line, stmt.items), env)
                message = " ".join([stmt.message, *(i.value for i in stmt.items if isinstance(i, ast.StringLit))])
                names = ", ".join(i.name for i in stmt.items if isinstance(i, ast.SymbolRef))
                message = message.strip() or "condition triggered"
                raise EvaluationError(f"Aborted: {message}" + (f" ({names})" if names else ""), stmt.line)
        elif isinstance(stmt, ast.PutBlockStmt):
            if not self.allow_file_io:
                raise EvaluationError("$onPut is disabled in restricted/Studio mode", stmt.line)
            if not self.check_only:
                with self._errors(stmt.line):
                    self.put.write_block(stmt.lines, stmt.line)
        elif isinstance(stmt, ast.GdxStmt):
            if stmt.cond is None or self._eval_cond(stmt.cond, env):
                self._exec_gdx(stmt)
        elif isinstance(stmt, ast.ExecuteStmt):
            (self._exec_tool if stmt.tool else self._exec_execute)(stmt)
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
        self.model_results_read.clear()

    def check_free(self, name: str, kind: str, line: int = 0) -> None:
        """A name stands for one symbol, so it cannot be declared again as another kind."""
        ctx = self.ctx
        tables: dict[str, Any] = {
            "alias": ctx.aliases, "set": ctx.sets, "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
            "model": ctx.models, "acronym": ctx.acronyms, "file": self.put.files,
        }
        for other, table in tables.items():
            if other != kind and name in table:
                raise EvaluationError(f"{name!r} is already declared as {other}, so it cannot be declared as {kind}", line)

    def undeclared(self, symbols: Sequence[GdxSymbol], line: int = 0) -> list[GdxSymbol]:
        """Those of a file that the program does not have, if all of them could be declared."""
        for symbol in symbols:
            self.check_free(symbol.name.lower(), KIND_NAMES[symbol.kind], line)
        return [symbol for symbol in symbols if self._kind_of(symbol.name) is None]

    def _exec_declaration(self, stmt: ast.Statement) -> None:
        kind = DECLARATIONS[type(stmt)]
        if isinstance(stmt, ast.AcronymDecl):
            for name in stmt.names:
                self.check_free(name, kind, stmt.line)
        elif not isinstance(stmt, ast.AliasDecl):  # which tests its new names
            for item in getattr(stmt, "items", None) or (stmt,):
                self.check_free(item.name, kind, item.line)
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

    def _call_option(self, default: float, least: float, most: float, *names: str) -> float:
        """A number given on the command line (GAMS call options); outside its range, the default counts."""
        for key, value in (self.gams_args or {}).items():
            if not key.startswith("--") and key.lstrip("-").lower() in names:
                with suppress(ValueError):
                    if least <= float(value) <= most:
                        return float(value)
        return default

    @property
    def _loop_limit(self) -> float:
        """Passes that a while, repeat or for statement may make; no limit by default."""
        return self.ctx.options.get("forlim", self._call_option(math.inf, 0, math.inf, "forlim"))

    def _exec_while(self, stmt: ast.WhileStmt, env: IndexEnv) -> None:
        max_iters = self._loop_limit
        iters = 0
        while self._eval_cond(stmt.cond, env):
            iters += 1
            if iters > max_iters:
                raise EvaluationError(
                    f"while loop exceeded maximum iteration limit ({max_iters:g}), see option forLim",
                    stmt.line,
                )
            if not self._run_body(stmt.body, env):
                break

    def _run_body(self, body: list[ast.Statement], env: IndexEnv) -> bool:
        """Run one iteration; false after ``break``."""
        self._passes += 1
        if self._passes > self.max_passes:
            raise EvaluationError(
                f"the loops of the program exceed the limit of {self.max_passes:,.0f} passes", body[0].line if body else 0)
        try:
            for s in body:
                self._exec_stmt(s, env)
        except LoopControl as control:
            if control.levels > 1:
                raise LoopControl(control.levels - 1) from None
            return not control.levels
        return True

    def _exec_repeat(self, stmt: ast.RepeatStmt, env: IndexEnv) -> None:
        limit, passes = self._loop_limit, 0
        while passes < limit:
            passes += 1
            if not self._run_body(stmt.body, env) or self._eval_cond(stmt.cond, env):
                return
        raise EvaluationError(f"repeat loop exceeded maximum iteration limit ({limit:g}), see option forLim", stmt.line)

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
            self.check_free(vname, "parameter", stmt.line)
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

        if stmt.downto:
            step_val = -step_val
        # Exact arithmetic. A number of up to 16 digits is the decimal that was written, so that 0 to 100 by 0.01 reaches 100.
        # If one has more than 15, the numbers as they are stored count if only these meet the end, as in 0 to 2**-44 by 2**-46.
        values = [float(value) for value in (start_val, end_val, step_val)]
        stored = [Fraction(value) for value in values]
        numbers = [Fraction(repr(value)) if float(f"{value:.16g}") == value else exact for value, exact in zip(values, stored)]
        is_short = all(float(f"{value:.15g}") == value for value in values)
        if not is_short and (numbers[1] - numbers[0]) % numbers[2] and not (stored[1] - stored[0]) % stored[2]:
            numbers = stored
        scale = math.lcm(*[number.denominator for number in numbers])
        start, end, step = [int(number * scale) for number in numbers]
        max_iters = self._loop_limit
        iters = 0
        for unit in range(start, end + (1 if step > 0 else -1), step):
            cur = unit / scale
            iters += 1
            if iters > max_iters:
                raise EvaluationError(
                    f"for loop exceeded maximum iteration limit ({max_iters:g}), see option forLim",
                    stmt.line,
                )
            psym.set((), cur)
            if not self._run_body(stmt.body, env):
                break

    def _exec_option(self, stmt: ast.OptionStmt) -> None:
        entries = stmt.items if stmt.items else [(k, "assign", v) for k, v in stmt.options.items()]
        for key, kind, val in entries:
            if kind == "project":
                op, rhs = val
                self._exec_option_project(key, op, rhs, stmt.line)
                continue
            if kind == "match":
                self._exec_option_match(key, val, stmt.line)
                continue
            if kind == "format":
                if (
                    key in self.ctx.params
                    or key in self.ctx.vars
                    or key in self.ctx.eqs
                    or key in self.ctx.sets
                    or key in self.ctx.aliases
                ):
                    self._set_display_format(key, val if isinstance(val, tuple) else (val,), stmt.line)
                    continue
                raise EvaluationError(f"Unknown or unsupported option {key!r}", stmt.line)

            if key in FLAG_OPTIONS:
                continue
            if key in FIXED_OPTIONS:
                if val not in FIXED_OPTIONS[key]:
                    raise EvaluationError(
                        f"Option {key} = {val} is not supported, only {FIXED_OPTIONS[key][0]}", stmt.line)
                val = FIXED_OPTIONS[key][-1]
            elif key in ("clear", "kill"):
                if kind != "assign" or not isinstance(val, str):
                    raise EvaluationError(
                        f"Option {key!r} requires a symbol target (e.g. option {key} = sym)",
                        stmt.line,
                    )
                self._clear_symbol(val.lower(), key, stmt.line)
                continue
            elif key in MODEL_TYPE_NUMBERS or key == "solver":
                if not isinstance(val, str):
                    raise EvaluationError(f"Option {key!r} requires the name of a solver, got {val!r}", stmt.line)
                if val.lower() == "default":
                    self.ctx.options.pop(key, None)
                    continue
            elif key in OPTION_NUMBERS:
                words = OPTION_WORDS.get(key, {})
                val = words.get(val.lower(), val) if isinstance(val, str) else val
                val = check_number(key, val, OPTION_NUMBERS[key], f"Option {key!r}", stmt.line)
            else:
                raise EvaluationError(f"Unknown or unsupported option {key!r}", stmt.line)

            if key == "profile" and val:
                self.notice("option profile: execution profiles are not written")
            if key in ("seed", "execseed"):
                self.system.seed(val)
            self.ctx.options[key] = val

    def _set_display_format(self, name: str, parts: tuple[int, ...], line: int) -> None:
        """``option x:d`` and ``option x:d:r:c`` for the displays that follow."""
        name = self.ctx.resolve_set_name(name)
        if len(parts) not in (1, 3):
            raise EvaluationError(f"option {name}: a display format is {name}:d or {name}:d:r:c", line)
        check_number(name, parts[0], OPTION_NUMBERS["decimals"], f"Option {name}: the number of decimals", line)
        if name in self.ctx.sets:
            dim = self.ctx.set_dimension(self.ctx.sets[name])
        else:
            dim = self.ctx.dimension(self._get_symbol_domain(name))
        if len(parts) == 3 and parts[1] and sum(parts[1:]) > dim:
            raise EvaluationError(
                f"option {name}:{':'.join(map(str, parts))} asks for {sum(parts[1:])} index positions, "
                f"but {name!r} has {dim}", line)
        self.ctx.display_formats[name] = parts if len(parts) == 3 else parts + self.ctx.display_formats.get(name, ())[1:]

    def _root_set_name(self, name: str) -> str:
        """Outermost non-'*' domain ancestor of a set, for matching domains in option projections."""
        canon = self.ctx.resolve_set_name(name)
        if canon == "*":
            return "*"
        visited: set[str] = {canon}
        cur = self.ctx.sets.get(canon)
        while cur is not None and len(cur.domain) == 1:
            parent = cur.domain[0]
            if parent == "*":
                break
            pcanon = self.ctx.resolve_set_name(parent)
            if pcanon in visited:
                break
            visited.add(pcanon)
            canon = pcanon
            cur = self.ctx.sets.get(pcanon)
        return canon

    def _symbol_atomic_domain(self, sym: Union[SetSymbol, ParamSymbol], line: int) -> list[str]:
        if isinstance(sym, SetSymbol):
            if sym.domain:
                return self._expand_domain_atomic(sym.domain, line)
            return ["*"] * self.ctx.set_dimension(sym)
        if sym.domain:
            return self._expand_domain_atomic(sym.domain, line)
        if sym.is_scalar or not sym.values:
            return []
        return ["*"] * len(next(iter(sym.values)))

    def _key_in_symbol_domain(self, sym: Union[SetSymbol, ParamSymbol], key: Key, line: int) -> bool:
        if not sym.domain or self._mode("uni", line):
            return True
        offset = 0
        for d in sym.domain:
            if d == "*":
                offset += 1
                continue
            ssym = self.ctx.resolve_set(d)
            if ssym is None:
                raise EvaluationError(f"Unknown domain set {d!r} for {sym.name!r}", line)
            kdim = self.ctx.set_dimension(ssym)
            if key[offset : offset + kdim] not in ssym.element_set:
                return False
            offset += kdim
        return True

    def _exec_option_project(self, lhs_name: str, op: str, rhs_name: str, line: int) -> None:
        """Execute the projections ``option a < b;``, ``option a <= b;``, ``option b >= a;`` and ``option all > a;``."""
        left_to_right = op in ("<=", ">=")
        target_name, source_name = (lhs_name, rhs_name) if op in ("<", "<=") else (rhs_name, lhs_name)
        target: Optional[Union[SetSymbol, ParamSymbol]] = (
            self.ctx.params.get(target_name) or self.ctx.resolve_set(target_name)
        )
        source: Optional[Union[SetSymbol, ParamSymbol]] = (
            self.ctx.params.get(source_name) or self.ctx.resolve_set(source_name)
        )
        if target is None:
            raise EvaluationError(
                f"Option '{op}': target {target_name!r} must be a declared set or parameter", line
            )
        if source is None:
            raise EvaluationError(
                f"Option '{op}': source {source_name!r} must be a declared set or parameter", line
            )

        tgt_dom = self._symbol_atomic_domain(target, line)
        src_dom = self._symbol_atomic_domain(source, line)
        tgt_dim, src_dim = len(tgt_dom), len(src_dom)
        if op == ">":
            return self._permute(source, target, line)
        if tgt_dim > src_dim:
            raise EvaluationError(
                f"Option '{op}': target {target.name!r} (dim {tgt_dim}) cannot have higher dimension "
                f"than source {source.name!r} (dim {src_dim})",
                line,
            )

        mapping: list[int] = []
        if tgt_dim > 0:
            tgt_canon = [self.ctx.resolve_set_name(d) for d in tgt_dom]
            src_canon = [self.ctx.resolve_set_name(d) for d in src_dom]
            tgt_roots = [self._root_set_name(d) for d in tgt_canon]
            src_roots = [self._root_set_name(d) for d in src_canon]
            tgt_wildcards = [d == "*" for d in tgt_canon]
            if (
                isinstance(target, SetSymbol)
                and (not target.domain or target.domain == ["*"])
                and self.ctx.set_dimension(target) == 1
            ):
                t_canon = self.ctx.resolve_set_name(target.name)
                tgt_canon = [t_canon]
                tgt_roots = [self._root_set_name(t_canon)]
                tgt_wildcards = [True]
            avail = list(range(src_dim))
            for t_idx in range(tgt_dim):
                candidates = avail if left_to_right else list(reversed(avail))
                tc, tr = tgt_canon[t_idx], tgt_roots[t_idx]
                chosen = next((s for s in candidates if tc != "*" and src_canon[s] == tc), None)
                if chosen is None:
                    chosen = next((s for s in candidates if tr != "*" and src_roots[s] == tr), None)
                if chosen is None:
                    chosen = next(
                        (s for s in candidates if tgt_wildcards[t_idx] or src_canon[s] == "*"),
                        None,
                    )
                if chosen is None:
                    raise EvaluationError(
                        f"Option '{op}': cannot match domain {tgt_dom[t_idx]!r} of {target.name!r} "
                        f"in {source.name!r}",
                        line,
                    )
                avail.remove(chosen)
                mapping.append(chosen)

        self._settled[target.name] = tgt_dim
        if isinstance(source, SetSymbol):
            src_items: list[tuple[Key, float]] = [(k, 1.0) for k in source.elements]
        else:
            src_items = sorted(source.values.items(), key=lambda kv: self.rank(kv[0]))

        if isinstance(target, SetSymbol):
            seen: dict[Key, None] = {}
            for k, _ in src_items:
                pk = tuple(k[s] for s in mapping) if mapping else ()
                if self._key_in_symbol_domain(target, pk, line):
                    seen[pk] = None
            new_keys = list(seen)
            if target.singleton and len(new_keys) > 1:
                if self.ctx.options.get("strictsingleton", 1):
                    raise EvaluationError(
                        f"Multiple assignment to singleton set {target.name!r} not allowed "
                        "(see option strictSingleton)",
                        line,
                    )
                new_keys = [min(new_keys, key=self.rank)]
            target.clear()
            for pk in new_keys:
                target.add(pk)
            target.arrange(self.rank)
        else:
            acc: dict[Key, float] = {}
            for k, v in src_items:
                pk = tuple(k[s] for s in mapping) if mapping else ()
                if not self._key_in_symbol_domain(target, pk, line):
                    continue
                acc[pk] = arith_add(acc[pk], v) if pk in acc else v
            target.clear()
            target.update(acc.items())
        self.ctx.assigned.add(target.name)

    def _permute(self, out: Union[SetSymbol, ParamSymbol], given: Union[SetSymbol, ParamSymbol], line: int) -> None:
        """``option all > a;``: all permutations of a set or of the values of a parameter, counted by the first index."""
        domain = self._symbol_atomic_domain(out, line)
        places = [self._root_set_name(d) for d in domain[1:]]
        wanted = [self._root_set_name(d) for d in self._symbol_atomic_domain(given, line)]
        if isinstance(given, SetSymbol):
            if len(wanted) == 1:
                wanted = [self._root_set_name(given.name)]
            wanted *= 2
        if type(out) is not type(given) or not wanted or len(places) != len(wanted) or any(
            place not in ("*", root) and root != "*" for place, root in zip(places, wanted)
        ) or isinstance(given, SetSymbol) and any(
            "*" not in pair and pair[0] != pair[1] for pair in zip(places, places[len(wanted) // 2:])
        ):
            raise EvaluationError(
                f"option {out.name} > {given.name} lists permutations: {out.name!r} needs an index to count them, and then "
                f"the indices of {given.name!r}, twice for a set. A projection is written with <, <= or >=", line)
        keys = sorted(given.elements if isinstance(given, SetSymbol) else given.values, key=self.rank)
        new: list[tuple[Key, Key]] = []
        numbers = self.universe().elements if domain[0] == "*" else self.ctx.members(domain[0])
        for number, order in zip(numbers, itertools.permutations(keys)):
            for key, other in zip(keys, order):
                new.append((number + key + (other if isinstance(out, SetSymbol) else ()), other))
                self._validate_key(out.name, out.domain, new[-1][0], line)
        out.clear()
        if isinstance(out, SetSymbol):
            for key, _ in new:
                out.add(key)
        elif isinstance(given, ParamSymbol):
            out.update((key, given.values[other]) for key, other in new)
        self.ctx.assigned.add(out.name)

    def _exec_option_match(self, target_name: str, groups: list[list[str]], line: int) -> None:
        """Execute ``option a(i:j);`` / ``option b(i:j, k);`` index matching into a set."""
        target = self.ctx.resolve_set(target_name)
        if target is None:
            raise EvaluationError(
                f"Option index matching {target_name}(...) requires a declared set", line
            )
        def product(left: Iterable[Key], right: list[Key]) -> Iterator[Key]:
            return (a + b for a in left for b in right)

        def match(left: Iterable[Key], right: list[Key]) -> Iterator[Key]:
            return (a + b for a, b in zip(left, right))

        # Built from left to right: a comma multiplies, a colon matches. Of a product, only what is matched is made
        result: Iterable[Key] = [()]
        total_dim = 0
        for chain in groups:
            for n, sname in enumerate(chain):
                ssym = self.ev.find_set(sname)
                if ssym is None:
                    raise EvaluationError(
                        f"Unknown set {sname!r} in option {target_name}(...)", line
                    )
                total_dim += self.ctx.set_dimension(ssym)
                result = (match if n else product)(result, ssym.elements)

        if target.domain:
            expected_dim = self._domain_expanded_dim(target.domain, line)
            if total_dim != expected_dim:
                raise EvaluationError(
                    f"Option {target_name}(...): index arity mismatch (expected {expected_dim}, got {total_dim})",
                    line,
                )
        elif target.elements and len(target.elements[0]) != total_dim:
            raise EvaluationError(
                f"Option {target_name}(...): index arity mismatch (expected {len(target.elements[0])}, got {total_dim})",
                line,
            )

        result_tuples = list(result)
        if target.domain:
            for tup in result_tuples:
                self._validate_key(target.name, target.domain, tup, line)
        elif total_dim > 1 and not target.domain:
            target.domain = ["*"] * total_dim
            target.domain_inferred = True

        if target.singleton and len(result_tuples) > 1:
            if self.ctx.options.get("strictsingleton", 1):
                raise EvaluationError(
                    f"Multiple assignment to singleton set {target.name!r} not allowed "
                    "(see option strictSingleton)",
                    line,
                )
            result_tuples = [min(result_tuples, key=self.rank)]

        self._settled[target.name] = total_dim
        target.clear()
        for tup in result_tuples:
            target.add(tup)
        target.arrange(self.rank)
        self.ctx.assigned.add(target.name)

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
        elif levels.attribute(attr, line) in FIELD_NAMES:
            field = getattr(levels, FIELD_NAMES[levels.attribute(attr, line)])
            if attr == "scale":
                levels.check_scale([(key, field.default) for key in field], line)
            field.clear()
        else:
            raise EvaluationError(f"Cannot {op} attribute '.{attr}' of {sym_name!r}", line)

    @contextmanager
    def _all_or_nothing(self, stmt: Any) -> Iterator[None]:
        """If a declaration fails, undo what it did to its symbols: type, domain, records, all of it."""
        ctx = self.ctx
        items = getattr(stmt, "items", None) or (stmt,)
        names = [item.name for item in items if hasattr(item, "name")]
        for item in items:
            item_name = getattr(item, "name", None)
            existing = (
                ctx.params.get(item_name)
                or ctx.sets.get(item_name)
                or ctx.vars.get(item_name)
                or ctx.eqs.get(item_name)
            ) if item_name is not None else None
            dom = getattr(item, "domain", ()) or (
                getattr(existing, "domain", ()) if existing is not None else ()
            )
            imp = getattr(item, "implicit_domains", ()) or (
                getattr(existing, "implicit_domains", ()) if existing is not None else ()
            )
            for pos in imp:
                if pos < len(dom) and dom[pos] not in names:
                    names.append(dom[pos])
        tables: tuple[dict[str, Any], ...] = (
            ctx.sets, ctx.params, ctx.vars, ctx.eqs, ctx.initial_params, ctx.models, self.put.files)
        states = [(table, name, table.get(name), snapshot(table[name]) if name in table else {})
                  for table in tables for name in names]
        overrides = set(ctx.applied_overrides)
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
            ctx.applied_overrides = overrides
            ctx.aliases, ctx.acronyms = aliases, acronyms
            self.ev.epoch += 1
            raise

    def _validate_implicit_domains(
        self, domain: list[str], implicit_domains: list[int], line: int
    ) -> list[tuple[int, SetSymbol]]:
        """Validate implicit domain positions ``i<`` and return ``(domain_index, SetSymbol)`` pairs."""
        ctx = self.ctx
        other_tables: dict[str, Any] = {
            "parameter": ctx.params, "variable": ctx.vars, "equation": ctx.eqs,
            "model": ctx.models, "acronym": ctx.acronyms, "file": self.put.files,
        }
        out: list[tuple[int, SetSymbol]] = []
        for pos in implicit_domains:
            if pos >= len(domain):
                continue
            dname = domain[pos]
            if dname == "*":
                raise EvaluationError("Cannot implicitly define the universal set '*<'", line)
            if dname in ctx.aliases:
                raise EvaluationError(f"Implicit domain {dname!r} cannot be an alias", line)
            if dname not in ctx.sets:
                for kind, table in other_tables.items():
                    if dname in table:
                        raise EvaluationError(
                            f"Implicit domain {dname!r} is declared as {kind}, not a set", line
                        )
                raise EvaluationError(f"Implicit domain set {dname!r} is not declared", line)
            ssym = ctx.sets[dname]
            dim = ctx.set_dimension(ssym)
            if dim != 1:
                raise EvaluationError(
                    f"Implicit domain set {dname!r} must be 1-dimensional, not {dim}-dimensional", line
                )
            out.append((pos, ssym))
        return out

    def _populate_implicit_domains(
        self, domain: list[str], implicit_domains: list[int], keys: Sequence[Key], line: int
    ) -> None:
        """Populate sets referenced with ``<`` in ``domain`` from ``keys`` in order of appearance."""
        if not implicit_domains:
            return
        targets = self._validate_implicit_domains(domain, implicit_domains, line)
        if not keys:
            return
        # Compute atomic coordinate offset for each domain position
        offsets: list[int] = []
        cur = 0
        for d in domain:
            offsets.append(cur)
            if d == "*":
                cur += 1
            else:
                ssym = self.ctx.resolve_set(d)
                cur += self.ctx.set_dimension(ssym) if ssym is not None else 1

        # Group extracted labels per target set (handles repeated sets like p(i<, i<))
        by_set: dict[str, tuple[SetSymbol, list[Key]]] = {}
        for pos, ssym in targets:
            coord = offsets[pos]
            bucket = by_set.setdefault(ssym.name, (ssym, []))[1]
            for key in keys:
                if coord < len(key):
                    elem = (key[coord],)
                    bucket.append(elem)

        multi = self._mode("multi", line)
        for ssym, raw_elems in by_set.values():
            deduped = list(dict.fromkeys(raw_elems))
            if not deduped:
                continue
            if not multi and ssym.elements:
                raise EvaluationError(
                    f"Implicit set {ssym.name!r} already has data (use $onMulti to merge or $onMultiR to replace)",
                    line,
                )
            if multi == "r":
                self._reduce_domain(ssym, set(deduped), line)
                ssym.clear()
            for elem in deduped:
                self._labels.setdefault(elem[0], elem[0])
                if ssym.domain:
                    self._validate_key(ssym.name, ssym.domain, elem, line)
                ssym.add(elem)
            if ssym.singleton and len(ssym.elements) > 1:
                if self._mode("strictsingleton", line) is not False or not self._switched("strictsingleton"):
                    raise EvaluationError(
                        f"Singleton set {ssym.name!r} with more than one element (see $onStrictSingleton)",
                        line,
                    )
                ssym.arrange(self.rank)
                ssym.discard(ssym.elements[1:])
            ssym.arrange(self.rank, data=True)
        self._learn_labels()

    def _exec_set_decl(self, stmt: ast.SetDecl) -> None:
        for item in stmt.items:
            self._loads_before(item.line)
            self_domain = item.domain == [item.name]
            if self_domain or (item.name in item.domain and item.name not in self.ctx.sets):
                item = replace(item, domain=["*" if d == item.name else d for d in item.domain])
            if item.implicit_domains:
                self._validate_implicit_domains(item.domain, item.implicit_domains, item.line)
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            sym = self.ctx.sets.get(item.name)
            if sym is None:
                sym = SetSymbol(
                    name=item.name,
                    domain=item.domain,
                    description=item.description,
                    singleton=item.singleton,
                    self_domain=self_domain,
                    implicit_domains=list(item.implicit_domains),
                )
                self.ctx.sets[item.name] = sym
            else:
                if item.domain and (not sym.domain or sym.domain == ["*"] * len(item.domain)):
                    sym.domain = item.domain
                    sym.self_domain = sym.self_domain or self_domain
                    for existing_key in sym.elements:
                        self._validate_key(item.name, sym.domain, existing_key, item.line)
                if item.implicit_domains:
                    sym.implicit_domains = list(item.implicit_domains)
                if item.description:
                    sym.description = item.description
            if item.has_data:
                records = [
                    (key, entry) for entry in item.elements for key in self._expand_key(entry.key, entry.line)
                ]
                implicit = item.implicit_domains or sym.implicit_domains
                if implicit and sym.domain:
                    self._populate_implicit_domains(sym.domain, implicit, [key for key, _ in records], item.line)
                if self._mode("multi", item.line) == "r":
                    self._reduce_domain(sym, {key for key, entry in records if not entry.remove}, item.line)
                    sym.clear()
                for key, entry in records:
                    if sym.domain:
                        self._validate_key(item.name, sym.domain, key, entry.line)
                    if entry.remove:
                        sym.remove(key)
                        continue
                    for label in key:
                        self._labels.setdefault(label, label)
                    sym.add(key, entry.description)
                if sym.singleton and len(sym.elements) > 1:
                    if self._mode("strictsingleton", item.line) is not False or not self._switched("strictsingleton"):
                        raise EvaluationError(
                            f"Singleton set {item.name!r} with more than one element (see $onStrictSingleton)",
                            item.line)
                    sym.arrange(self.rank)
                    sym.discard(sym.elements[1:])
                self._learn_labels()
                sym.arrange(self.rank, data=True)

    def _switched(self, name: str) -> bool:
        """Whether the program uses $on<name> or $off<name> at all."""
        return self._modes is not None and any(event[1] == name for event in self._modes.events)

    def needs_order(self, line: int) -> bool:
        """Whether ord, lags and leads are refused for unordered sets: not under $offOrder."""
        return bool(self._mode("order", line)) or not self._switched("order")

    def _eval_match_tree(self, node: Any, line: int) -> list[Key]:
        kind = node[0]
        if kind == "lit":
            return [tuple(t) for t in node[1]]
        if kind == "set":
            found = self.ctx.resolve_set(node[1])
            if found is None:
                raise EvaluationError(f"Unknown set {node[1]!r} in data", line)
            return list(found.elements)
        if kind == "union":
            out: list[Key] = []
            for branch in node[1]:
                out.extend(self._eval_match_tree(branch, line))
            return out
        if kind == "dot":
            left = self._eval_match_tree(node[1], line)
            right = self._eval_match_tree(node[2], line)
            return [l + r for l in left for r in right]
        if kind == "match":
            left = self._eval_match_tree(node[1], line)
            right = self._eval_match_tree(node[2], line)
            return [l + r for l, r in zip(left, right)]
        raise EvaluationError(f"Invalid label expression node {kind!r}", line)

    def _expand_key(self, key: Key, line: int) -> list[Key]:
        """Replace references to sets and matching expressions in data by their elements."""
        if not any(part.startswith((SET_REFERENCE, MATCH_EXPR)) for part in key):
            return [key]
        choices: list[list[Key]] = []
        for part in key:
            if part.startswith(MATCH_EXPR):
                choices.append(self._eval_match_tree(json.loads(part[len(MATCH_EXPR):]), line))
                continue
            if not part.startswith(SET_REFERENCE):
                choices.append([(part,)])
                continue
            found = self.ctx.resolve_set(part[len(SET_REFERENCE):])
            if found is None:
                raise EvaluationError(f"Unknown set {part[len(SET_REFERENCE):]!r} in data", line)
            choices.append(found.elements)
        return [tuple(itertools.chain.from_iterable(combo)) for combo in itertools.product(*choices)]

    def _loads_before(self, line: int) -> None:
        # A directive can even stand between two items of the same declaration.
        while self._pending and self._pending[-1].line < line:
            self._store_load(self._pending.pop())

    def _store_load(self, load: CompileLoad) -> None:
        from opengams.gdx.context import store

        name = load.name
        if not self._kind_of(name):
            raise EvaluationError(f"Cannot load {name!r} inside its declaration", load.line)
        if load.symbol.kind == "set" and load.replace and not self.ctx.sets[name].singleton:
            new_keys = {tuple(map(fold_label, k)) for k in load.symbol.records}
            if self._mode("multi", load.line + 1) == "r":
                self._reduce_domain(self.ctx.sets[name], new_keys, load.line)
            elif load.keeps is not None:
                self._keep_domain(self.ctx.sets[name], new_keys, load.keeps, load.line)
        store(self.ctx, name, load.symbol, load.symbol.records, self._labels, load.replace)
        if load.symbol.kind == "equ" and load.replace:
            self.ctx.eqs[name].explicit_bounds.clear()
        if load.equation_defaults:
            eq = self.ctx.eqs[name]
            for labels, attrs in load.equation_defaults.items():
                key = tuple(map(fold_label, labels))
                if key not in eq.loaded:
                    for attr, value in attrs.items():
                        values = getattr(eq, FIELD_NAMES[attr])
                        if not values.is_base(value):
                            values[key] = value
                        elif attr in ("lo", "up") and eq.definition is None:
                            eq.explicit_bounds.add((attr, key))
        if name in self.ctx.sets:
            self.ctx.sets[name].arrange(self.rank)
        elif name in self.ctx.initial_params:
            self.ctx.initial_params[name] = self.ctx.params[name].clone()

    def _keep_domain(self, sym: SetSymbol, new_keys: set[Key], loaded: frozenset[str], line: int) -> None:
        """Only $onMultiR redefines a domain set: without it, $loadR must not strand records of another symbol."""
        ctx = self.ctx
        gone = sym.element_set - new_keys
        for other in (*ctx.sets.values(), *ctx.params.values(), *ctx.vars.values(), *ctx.eqs.values()) if gone else ():
            if other is not sym and other.name not in loaded and removed_records(
                    other.domain, self._record_keys(other), {sym.name: gone}, ctx.resolve_set_name,
                    lambda d: ctx.dimension([d])):
                raise EvaluationError(
                    f"$loadR removes elements of set {sym.name!r}, the domain of {other.name!r}, which has records over "
                    "them. Write $onMultiR to remove these records too, or $loadM to keep the elements", line)

    @staticmethod
    def _record_keys(symbol: SetSymbol | ParamSymbol | VarSymbol | EqSymbol) -> Iterable[Key]:
        """The tuples that ``symbol`` holds records for."""
        if isinstance(symbol, SetSymbol):
            return symbol.elements
        if isinstance(symbol, ParamSymbol):
            return symbol.values
        keys = itertools.chain.from_iterable(symbol.fields())
        if isinstance(symbol, EqSymbol):
            return itertools.chain(keys, symbol.loaded, (k for _, k in symbol.explicit_bounds))
        return keys

    def _reduce_domain(self, sym: SetSymbol, new_keys: set[Key], line: int) -> None:
        """$onMultiR removes records over deleted members, transitively through subsets."""
        ctx = self.ctx
        if sym.singleton:  # which candidate stays is decided later, so nothing is reduced here
            for other in (*ctx.sets.values(), *ctx.params.values(), *ctx.vars.values()) if not sym.element_set <= new_keys else ():
                if other is not sym and sym.name in map(ctx.resolve_set_name, other.domain):
                    raise EvaluationError(
                        f"$onMultiR removes elements of set {sym.name!r}, the domain of {other.name!r}: not supported", line)
            return
        removed = {sym.name: sym.element_set - new_keys} if not sym.element_set <= new_keys else {}
        while removed:
            more = {}
            for other in (*ctx.sets.values(), *ctx.params.values(), *ctx.vars.values(), *ctx.eqs.values()):
                if not any(ctx.resolve_set_name(d) in removed for d in other.domain):
                    continue
                gone = removed_records(
                    other.domain, self._record_keys(other), removed, ctx.resolve_set_name, lambda d: ctx.dimension([d]))
                if isinstance(other, SetSymbol):
                    if gone:
                        more[other.name] = gone
                        other.discard(gone)
                elif isinstance(other, ParamSymbol):
                    other.update((key, 0.0) for key in gone)
                    if other.name in ctx.initial_params:
                        ctx.initial_params[other.name].update((key, 0.0) for key in gone)
                else:
                    if isinstance(other, EqSymbol):
                        other.explicit_bounds = {(a, k) for a, k in other.explicit_bounds if k not in gone}
                        other.loaded.difference_update(gone)
                        other.solved.difference_update(gone)
                        for written in other.written.values():
                            for key in gone:
                                written.reset(key)
                    for values in other.fields():
                        for key in gone:
                            values.reset(key)
            removed = more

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
            self.check_free(name, "alias", line)
        ctx.aliases.update(dict.fromkeys(new, roots[0]))

    def _exec_scalar_decl(self, stmt: ast.ScalarDecl) -> None:
        for item in stmt.items:
            self._loads_before(item.line)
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
            sym.set((), val, is_eps=item.is_eps)
            self.ctx.params[item.name] = sym
            if sym.has_initial_data:
                self.ctx.initial_params[item.name] = sym.clone()

    def _apply_overrides(self, program: ast.Program) -> None:
        """Apply scenario inputs once, over the complete compile-time records."""
        declared = {}
        loaded = {load.name for load in program.loads}
        for stmt in program.statements:
            if isinstance(stmt, (ast.TableDecl, ast.ParamDecl, ast.ScalarDecl)):
                for item in (stmt,) if isinstance(stmt, ast.TableDecl) else stmt.items:
                    # A bare redeclaration in a later run preserves the previous run's assignments.
                    if item.has_data or item.name in loaded or item.name not in self.ctx.applied_overrides:
                        declared[item.name] = item
        for name, value in self.param_overrides.items():
            if name not in declared:
                continue
            item = declared[name]
            sym = self.ctx.params[name]
            if isinstance(value, dict) and not isinstance(item, ast.ScalarDeclItem):
                records = []
                for raw, number in value.items():
                    key = self._parse_override_key(raw, sym.domain, item.line)
                    self._validate_key(name, sym.domain, key, item.line, is_scalar=sym.is_scalar)
                    records.append((key, float(number)))
                sym.update(records)
            elif isinstance(value, (int, float)) and not sym.domain:
                sym.set((), float(value))
            else:
                raise EvaluationError(f"Incompatible override type for parameter {name!r}", item.line)
            sym.has_initial_data = True
            self.ctx.applied_overrides.add(name)
            self.ctx.initial_params[name] = sym.clone()

    def _parse_override_key(self, raw_k: Any, domain: list[str], line: int) -> tuple[str, ...]:
        expected_dim = self._domain_expanded_dim(domain, line) if domain else 0
        if expected_dim == 0:
            if raw_k in ("", (), []) or raw_k is None:
                return ()
            return (fold_label(str(raw_k).strip()),)
        if isinstance(raw_k, (tuple, list)):
            return tuple(fold_label(str(p).strip()) for p in raw_k)
        raw_str = str(raw_k)
        if expected_dim == 1:
            return (fold_label(raw_str.strip()),)

        # Multi-dimensional parameter override key
        if "'" in raw_str or '"' in raw_str:
            try:
                tuples = _split_label_tuple(raw_str, line, strict=False)
                if len(tuples) == 1 and len(tuples[0]) == expected_dim:
                    return tuples[0]
            except Exception:
                pass

        parts = tuple(fold_label(p.strip()) for p in raw_str.split("."))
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
                        fold_label(raw_str[bounds[k] + 1 : bounds[k + 1]].strip())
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
            self._loads_before(item.line)
            item = self._with_domain(item, item.data)
            if item.implicit_domains:
                self._validate_implicit_domains(item.domain, item.implicit_domains, item.line)
            if item.domain:
                self._validate_domain_sets(item.domain, item.line)
            sym = ParamSymbol(
                name=item.name,
                domain=item.domain,
                description=item.description,
                is_scalar=(len(item.domain) == 0),
                has_initial_data=item.has_data,
                implicit_domains=list(item.implicit_domains),
            )
            existing = self._redeclared(item, item.has_data)
            if existing is not None and not item.has_data:
                if item.implicit_domains:
                    existing.implicit_domains = list(item.implicit_domains)
                continue
            sym = existing or sym
            if item.implicit_domains:
                sym.implicit_domains = list(item.implicit_domains)
            if item.has_data:
                expanded_rows = self._expanded_rows(item)
                implicit = item.implicit_domains or sym.implicit_domains
                if implicit and item.domain:
                    self._populate_implicit_domains(
                        item.domain, implicit, [k for k, _, _, _ in expanded_rows], item.line
                    )
                for k, v, is_eps_val, line in expanded_rows:
                    self._validate_key(item.name, item.domain, k, line, is_scalar=sym.is_scalar)
                    sym.set(k, v, is_eps=is_eps_val)
            self.ctx.params[item.name] = sym
            if sym.has_initial_data:
                self.ctx.initial_params[item.name] = sym.clone()

    def _expanded_rows(self, item: ast.ParamDeclItem | ast.TableDecl) -> list[tuple[Key, float, bool, int]]:
        """(key, value, whether it is EPS, line) of the data, with references to sets replaced by their elements."""
        eps_keys = item.eps_keys
        rows = [(key, value, key in eps_keys, line) for (key, value), line in zip(item.data.items(), item.lines)]
        if not any("\0" in "".join(key) for key in item.data):
            return rows
        rows = [(key, value, eps, line) for raw, value, eps, line in rows for key in self._expand_key(raw, line)]
        seen: set[Key] = set()
        for key, _, _, line in rows:
            if key in seen and not self._mode("multi", line):
                raise EvaluationError(f"Label {'.'.join(key)!r} appears more than once in the data of {item.name!r}", line)
            seen.add(key)
        return rows

    def _with_domain(self, item: Any, data: Mapping[Key, float]) -> Any:
        """A data statement without domain uses the declared one, or else the universe. The "<" of i< stay in force."""
        if not data or () in data:
            return item
        existing = self.ctx.params.get(item.name)
        domain = existing.domain if existing is not None else []
        implicit = item.implicit_domains or (existing.implicit_domains if existing is not None else [])
        if item.domain:
            return replace(item, implicit_domains=implicit) if item.domain == domain and implicit else item
        return replace(
            item,
            domain=list(domain) or ["*"] * max(
                len(full) for key in data for full in self._expand_key(key, item.line)
            ),
            implicit_domains=list(implicit),
        )

    def _exec_table_decl(self, stmt: ast.TableDecl) -> None:
        stmt = self._with_domain(stmt, stmt.data)
        if stmt.implicit_domains:
            self._validate_implicit_domains(stmt.domain, stmt.implicit_domains, stmt.line)
        if stmt.domain:
            self._validate_domain_sets(stmt.domain, stmt.line)
        sym = ParamSymbol(
            name=stmt.name,
            domain=stmt.domain,
            description=stmt.description,
            has_initial_data=stmt.has_data,
            implicit_domains=list(stmt.implicit_domains),
        )
        sym = self._redeclared(stmt, stmt.has_data) or sym
        if stmt.implicit_domains:
            sym.implicit_domains = list(stmt.implicit_domains)
        expanded_rows = self._expanded_rows(stmt)
        implicit = stmt.implicit_domains or sym.implicit_domains
        if implicit and stmt.domain:
            self._populate_implicit_domains(
                stmt.domain, implicit, [k for k, _, _, _ in expanded_rows], stmt.line
            )
        for k, v, is_eps_val, line in expanded_rows:
            self._validate_key(stmt.name, stmt.domain, k, line)
            sym.set(k, v, is_eps=is_eps_val)
        self.ctx.params[stmt.name] = sym
        self.ctx.initial_params[stmt.name] = sym.clone()

    def _exec_var_decl(self, stmt: ast.VarDecl) -> None:
        for item in stmt.items:
            self._loads_before(item.line)
            symbol = self._declare_levels(
                self.ctx.vars, item, lambda: VarSymbol(item.name, item.domain, VarType(stmt.var_type or "free"), item.description))
            if stmt.var_type:  # "Positive Variable x;" after "Variable x(i,j);"; "Variable x;" keeps the type
                was_discrete = symbol.discrete
                symbol.set_type(VarType(stmt.var_type))
                if not was_discrete:
                    symbol.check_scale(symbol.scale.items(), item.line)
            self._store_attributes(symbol, "variable", item)

    def _exec_eq_decl(self, stmt: ast.EqDecl) -> None:
        for item in stmt.items:  # a declared one keeps its definition, attributes and type
            self._loads_before(item.line)
            symbol = self._declare_levels(self.ctx.eqs, item, lambda: EqSymbol(item.name, item.domain, item.description))
            self._store_attributes(symbol, "equation", item)

    def _declare_levels(self, table: dict[str, Any], item: ast.VarDeclItem | ast.EqDeclItem, make: Callable[[], Any]) -> Any:
        """The variable or equation of a declaration, which may be declared already."""
        if item.implicit_domains:
            self._validate_implicit_domains(item.domain, item.implicit_domains, item.line)
        if item.domain:
            self._validate_domain_sets(item.domain, item.line)
        symbol = table.get(item.name)
        if symbol is None:
            symbol = table[item.name] = make()
        else:
            self._supply_domain(symbol, item.domain, item.line)
            symbol.description = symbol.description or item.description
        if item.implicit_domains:
            symbol.implicit_domains = list(item.implicit_domains)
        return symbol

    def _store_attributes(
        self, symbol: VarSymbol | EqSymbol, kind: str, item: ast.VarDeclItem | ast.EqDeclItem,
    ) -> None:
        """Store the data of a variable or equation."""
        data = [(key, attr, value, line) for raw, attr, value, line in item.initial_attrs for key in self._expand_key(raw, line)]
        if data:
            if symbol.implicit_domains and symbol.domain:
                self._populate_implicit_domains(
                    symbol.domain, symbol.implicit_domains, [key for key, _, _, _ in data], item.line)
            self.ev.infer_domain(symbol, len(data[0][0]))
            symbol.always_scalar = not symbol.domain
        if getattr(symbol, "discrete", False) and {"prior", "scale"} <= {attr for _, attr, _, _ in data}:
            raise EvaluationError(
                f"{symbol.name!r} is binary or integer, so it has a priority (.prior) and no scale factor (.scale)", item.line)
        for key, attr, value, line in data:
            self._validate_key(symbol.name, symbol.domain, key, line, is_scalar=not symbol.domain)
            if math.isnan(value):
                raise EvaluationError(f"The value of {symbol.name}.{attr} in the data of the {kind} is not a number", line)
            if attr == "fx" and not math.isfinite(value):
                raise EvaluationError(f"Variable bound {symbol.name}.fx must be finite, got {value}", line)
        if item.has_data and isinstance(symbol, VarSymbol) and self._mode("multi", item.line) == "r":
            symbol.clear()
        if item.has_data and isinstance(symbol, EqSymbol) and self._mode("multi", item.line) == "r":
            symbol.explicit_bounds.clear()
            for name, field in FIELD_NAMES.items():
                values = getattr(symbol, field)
                for key in list(values):
                    if not symbol.has_result(name, key):
                        values.reset(key)
        for key, attr, value, line in data:
            if attr == "scale" and isinstance(symbol, VarSymbol):
                symbol.check_scale([(key, value)], line)
            elif attr == "prior":
                attr = symbol.attribute(attr, line)
            for name in ("lo", "up", "l") if attr == "fx" else (attr,):
                if isinstance(symbol, EqSymbol) and symbol.has_result(name, key):
                    continue
                values = getattr(symbol, FIELD_NAMES[name])
                if isinstance(symbol, EqSymbol) and symbol.definition is None and name in ("lo", "up"):
                    if values.is_base(value):
                        symbol.explicit_bounds.add((name, key))
                    else:
                        symbol.explicit_bounds.discard((name, key))
                if values.is_base(value):  # not worth a record
                    values.reset(key)
                else:
                    values[key] = value

    def _exec_eq_def(self, stmt: ast.EqDef) -> None:
        eq = self.ctx.eqs.get(stmt.name)
        if eq is None:
            raise EvaluationError(f"Equation {stmt.name!r} is defined, but was never declared", stmt.line)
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
        eq.definition = stmt
        low, up = equation_bounds(eq.type_letter)
        for name, key in eq.explicit_bounds:
            getattr(eq, FIELD_NAMES[name]).setdefault(key, 0.0)
        eq.explicit_bounds.clear()
        for attr, values, base in (("lo", eq.lower, low), ("up", eq.upper, up)):
            # An assignment of the old default left no sparse record. It still wins.
            written = eq.written[attr]
            if written.blanket:
                values.blanket = True
                for key in written:
                    if not written[key] and key not in values:
                        values[key] = base
            elif values.base != base:
                for key in written:
                    values.setdefault(key, values.default)
            values.rebase(base)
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
        if self._mode("uni", line):
            return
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
                    declared = self.ctx.eqs if stmt.all_equations is None else stmt.all_equations
                    equations = dict.fromkeys([*declared, *equations])
                    excluded.clear()
                    continue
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
            model.pairs = pairs

    def _model_match(self, equation: str, variables: tuple[str, ...], flipped: bool, line: int) -> Match:
        """Check the symbols of `equation.variable` in a model list; the labels are matched at the solve."""
        esym = self.ctx.eqs[equation]
        for name in variables:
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

    def _load_handle(self, stmt: ast.GdxStmt) -> None:
        """``execute_loadhandle m;`` loads the solution of the solve that m.handle names."""
        names = [item.target.lower() for item in stmt.items]
        if stmt.filename or len(names) != 1 or names[0] not in self.ctx.models or stmt.items[0].source.lower() != names[0]:
            raise EvaluationError("execute_loadhandle needs the name of one model", stmt.line)
        if self.check_only:
            return
        handle = self.ctx.models[names[0]].results.get("handle", 0.0)
        job, status = self.grid.jobs.get(handle), self.grid.status(handle)
        if job is None or job.model != names[0] or status == 1.0:
            why = "is unknown" if job is None else f"belongs to model {job.model}" if job.model != names[0] else (
                "is not ready yet: wait with readyCollect")
            raise EvaluationError(f"execute_loadhandle: {names[0]}.handle = {handle:g} {why}", stmt.line)
        if not self.grid.collect(handle):
            raise EvaluationError(f"execute_loadhandle: the solve failed: {job.error}", stmt.line)

    def _exec_gdx(self, stmt: ast.GdxStmt) -> None:
        if stmt.action == "loadhandle":
            self._load_handle(stmt)
            return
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
            with naming(filename):
                if stmt.action == "unload":
                    from opengams.gdx.context import unload

                    # A field on execute_unload still writes the entire symbol.
                    items = []
                    fields = set()
                    for item in stmt.items:
                        key = item.target.lower()
                        if item.suffix:
                            symbol = self.ctx.vars.get(key) or self.ctx.eqs.get(key)
                            if symbol is None or symbol.attribute(item.suffix, stmt.line) not in FIELD_NAMES:
                                raise OpenGAMSError(f"{item.target}.{item.suffix} is not a field of a variable or equation")
                            selection = (key, item.source.lower())
                            if selection in fields:
                                continue
                            fields.add(selection)
                        items.append(item)

                    unload(
                        self.ctx,
                        self._path(default_extension(filename)),
                        self._labels,
                        items,
                        wants_compression(self._env),
                        eps_to_zero=bool(self._mode("epstozero", stmt.line)),
                    )
                else:
                    self._load(stmt, filename)

    def _load(self, stmt: ast.GdxStmt, filename: str) -> None:
        path = self._find_file(default_extension(filename))
        if path is None and not stmt.filename:
            # GAMS counts the error and goes on: after a batch of runs, a model asks execError which ones failed
            self._count_error(f"execute_{stmt.action}: file not found: {filename}")
            return
        if path is None:
            raise OpenGAMSError(f"File not found: {filename}")
        strict, point = stmt.action == "loaddc", stmt.action == "loadpoint"
        file = open_data(path)
        file.acronyms = self.ctx.acronyms
        try:
            items = stmt.items
            if point and not items:
                items = [LoadItem(s.name, s.name) for s in file.symbols.values()
                         if s.kind in ("var", "equ") and self._kind_of(s.name) == s.kind]
            elif not items:
                self._print(f"execute_{stmt.action}: nothing loaded. List the symbols to load.")
                return
            self.store_all(items, lambda item, kind, dim: (select(file, item, kind, dim), strict, not point),
                           f"execute_{stmt.action}", point=point, line=stmt.line, new_labels=False)
        finally:
            file.close()

    def store_all(
        self,
        items: list[LoadItem],
        fetch: Callable[[LoadItem, str, Optional[int]], tuple[GdxSymbol, bool, bool]],
        what: str,
        new: Sequence[GdxSymbol] = (),
        point: bool = False,
        line: int = 0,
        exact: bool = False,
        new_labels: bool = True,
    ) -> None:
        """Check the records of all items, then store them: a failure changes nothing.

        ``fetch`` gives an item's records, whether the domain is enforced, and whether they
        replace the old ones. ``new`` symbols are declared first. Of variables and equations, a
        ``point`` holds only the levels and marginals. ``exact`` keeps the order of the file and defaults.
        Without ``new_labels``, records with labels that the program does not have are outside the domain, too.
        """
        from opengams.gdx.context import check_declarable, declare, store

        fresh = {symbol.name.lower(): symbol for symbol in new}
        for symbol in new:
            check_declarable(symbol)
        sets: dict[str, tuple[int, set[Key]]] = {}  # dimension and elements after this load
        staged: list[tuple[str, GdxSymbol, dict[Key, Any], bool]] = []
        messages: list[str] = []
        uni = bool(self._mode("uni", line)) if line else False

        def labels() -> Iterator[str]:
            """Those of the program, then those that it gets from this load."""
            yield from self._labels
            for _, _, records, _ in staged:
                yield from map(fold_label, itertools.chain.from_iterable(records))

        def taken(name: str, dim: int, records: dict[Key, Any], replace: bool) -> tuple[dict[Key, Any], bool]:
            """What a set takes; ``sets`` learns what it holds then, before it serves as a domain."""
            found = self.ctx.sets.get(name)
            old = set() if replace or found is None else sets[name][1] if name in sets else found.element_set
            if found is not None and found.singleton:
                strict = bool(self.ctx.options.get("strictsingleton", 1))
                records, first = one_element(name, records, old, strict, "option strictSingleton", labels())
                old, replace = set() if first else old, replace or first
            sets[name] = (dim, {tuple(map(fold_label, key)) for key in records} | old)
            return records, replace

        def entries(item: LoadItem) -> list[tuple[str, bool]]:
            if not exact:  # GAMS execution-time loads never define implicit sets. Keep load_ogdx's API.
                return []
            name = self.ctx.resolve_set_name(item.target)
            declared = next((table[name] for table in (self.ctx.sets, self.ctx.params, self.ctx.vars, self.ctx.eqs) if name in table), None)
            found = domain_entries(item, self._get_symbol_domain(name), getattr(declared, "implicit_domains", ()))
            filled = [name for name, fills in found if fills]
            self._validate_implicit_domains(filled, list(range(len(filled))), line)
            return found

        fetched: dict[LoadItem, tuple[GdxSymbol, bool, bool]] = {}
        for item, filled in domains_first(items, self.ctx.resolve_set_name, self._get_symbol_domain, entries):
            name = self.ctx.resolve_set_name(item.target)
            if name in fresh:
                kind, dim = fresh[name].kind, None
            else:
                kind, dim = self._kind_of(name) or "", self._dimension_of(name, sets)
            if not kind:
                raise OpenGAMSError(f"{item.target!r} is not a declared set, parameter, variable or equation")
            if item not in fetched:
                fetched[item] = fetch(item, kind, dim)
            symbol, strict, replace = fetched[item]
            if filled:  # a set takes the labels of all items over it, as under $onMulti
                domain = entries(item)
                skip = {name.lower() for name, fills in domain if fills}
                records = symbol.records if uni else self.in_domain(symbol, name, strict, sets, skip)[0]
                symbol = fill(filled, symbol, records, domain, lambda name: self.ctx.dimension([name], sets))
                name, kind, replace = filled, "set", replace and filled not in sets

            records, dropped = (
                (symbol.records, 0) if uni and new_labels else
                self.in_domain(symbol, name, strict, sets, new_labels=new_labels, uni=uni)
            )
            if dropped:
                hint = "" if new_labels or "*" not in (self._get_symbol_domain(name) or "*") else (
                    " (execute_load adds no labels to the program)")
                messages.append(f"{what} {filled or item.target}: {dropped} record(s) outside the domain left out{hint}")
            if kind == "set":
                records, replace = taken(name, symbol.dim, records, replace)
            staged.append((name, symbol, records, replace))
        for symbol in new:
            declare(self.ctx, symbol)
        for name, symbol, records, replace in staged:
            domain = self._get_symbol_domain(name)
            store(self.ctx, name, symbol, records, self._labels, replace, point, exact)
            if self._get_symbol_domain(name) != domain:
                self.ev.epoch += 1
            self._settled.setdefault(name, symbol.dim)
            self.ctx.assigned.add(name)
            if name in self.ctx.sets and not exact:
                self.ctx.sets[name].arrange(self.rank)
        if not exact:
            self._learn_labels()
        for message in messages:
            self._print(message)

    def in_domain(
        self, symbol: GdxSymbol, name: str, strict: bool, sets: Mapping[str, tuple[int, Optional[set[Key]]]],
        skip: Collection[str] = (), new_labels: bool = True, uni: bool = False,
    ) -> tuple[dict[Key, Any], int]:
        """Records inside the declared domain of ``name``, but for the sets ``skip``; ``sets`` holds sets about to change.

        Without ``new_labels``, the universe consists of the labels that the program has. UG_GDX, "execute_load": "only
        labels known to the GAMS program will be loaded". Under ``uni`` ($onUni), it is the domain of every symbol.
        """
        members: list[Optional[tuple[int, Optional[set[Key]]]]] = []
        for domain in (not uni and self._get_symbol_domain(name)) or ["*"] * symbol.dim:
            elements = self.ctx.resolve_set(domain) if domain != "*" else None
            if elements is None:
                members.append(None if new_labels else (1, self.universe().element_set))
            elif elements.name in skip:
                members.append((self.ctx.dimension([domain], sets), None))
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

    @property
    def _labels(self) -> dict[str, str]:
        return self.ctx.labels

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
            **dict.fromkeys(("rdate", "rfile", "sfile"), ""),  # no save and restart files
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
            if not expr.indices and (expr.name in self.ctx.vars or expr.name in self.ctx.eqs):
                return SymbolName(self.ctx.names.get(expr.name, expr.name))  # "put x x.l;", as Pyomo writes it, prints the name
        if isinstance(expr, ast.SymbolRef) and expr.attr == "tn":
            return self._name_with_labels(expr, env)
        if isinstance(expr, ast.SymbolRef) and expr.attr in ("tmodstat", "tsolstat") and expr.name in self.ctx.models:
            return self._status_text(self.ctx.models[expr.name], expr.attr)
        if isinstance(expr, ast.SymbolRef) and expr.name == "system" and expr.attr == "page":
            return PAGE_NUMBER
        text = self.ev.string(expr, env)
        if isinstance(expr, ast.SymbolRef) and expr.attr == "te" and self.put.current is not None:
            fill = self.put.get_attr("file", "tf")
            if fill >= 3 or fill and not text:  # 1, 2: the label if there is no text; 3 to 6: always the label
                label = self._te_labels.setdefault(id(expr), replace(expr, attr="tl"))
                if fill == 1 and expr.indices and not self._eval_cond(replace(label, attr=None), env):
                    return ""  # not an element of the set
                if fill < 4:
                    return self.ev.string(label, env)
                key = [self.ev.string(ast.SymbolRef(expr.line, expr.name, attr="tl"), env)] if not expr.indices \
                    else self._key_labels(expr, env)
                return {4: ",", 5: ".", 6: " "}[int(fill)].join(quoted_label(part) for part in key if part is not None)
        if text is None:
            number = acronym_number(self._eval_numeric(expr, env))
            text = self.ctx.acronyms[number - 1] if 1 <= number <= len(self.ctx.acronyms) else None
        return text

    def _key_labels(self, ref: ast.SymbolRef, env: IndexEnv) -> Key:
        """The labels that the indices of a reference stand for, as spelled in the program."""
        key = self.ev.unit(ref, "labels", env, lambda scope: self.ev.getter(self.ev.key(ref.indices, scope)))(env)
        return self.ctx.spell(tuple("" if label is None else label for label in key))

    def _name_with_labels(self, ref: ast.SymbolRef, env: IndexEnv) -> str:
        """x.tn(i,j): the name of an identifier with the current labels, x('seattle','topeka')."""
        if self.symbol_text(ref.name) is None:
            raise EvaluationError(f"Undeclared symbol {ref.name!r}", ref.line)
        dim = self.ctx.dimension(self._get_symbol_domain(self.ctx.resolve_set_name(ref.name)))
        labels = self._key_labels(ref, env)
        if dim and len(labels) != dim:
            raise EvaluationError(f"{ref.name}.tn expects {dim} index(es), got {len(labels)}", ref.line)
        name = self.ctx.names.get(ref.name, ref.name)
        return f"{name}({','.join(map(quoted_label, labels))})" if labels else name

    def _status_text(self, model: ModelSymbol, attr: str) -> str:
        """m.tModStat and m.tSolStat: the status in words, as in the listing."""
        from opengams.reporting.listing import MODEL_STATUS_LABELS, SOLVE_STATUS_LABELS

        labels = MODEL_STATUS_LABELS if attr == "tmodstat" else SOLVE_STATUS_LABELS
        number = self._get_model_attr(model, "modelstat" if attr == "tmodstat" else "solvestat", 0)
        return {status.value: text for status, text in labels.items()}.get(number, f"{number:g}")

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

    def _exec_tool(self, stmt: ast.ExecuteStmt) -> None:
        """Tools of GAMS are not available. The program can only go on without the one that opens a file for the user."""
        name = stmt.command.split(maxsplit=1)[0] if stmt.command.strip() else ""
        if name.lower() != "win32.shellexecute":
            raise NotSupportedError(f"executeTool: the GAMS tool {name!r} is not available in OpenGAMS", stmt.line)
        if self.check_only:
            return
        self.system.errorlevel = 1
        if stmt.check:
            raise EvaluationError(f"executeTool failed: the GAMS tool {name!r} is not available in OpenGAMS", stmt.line)
        message = f"executeTool: the GAMS tool {name!r} is not available in OpenGAMS and was left out"
        logger.warning("%s", message)
        self.ctx.log.append(message)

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
        if self.system.errorlevel and (stmt.check or self.ctx.options.get("checkerrorlevel")):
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
                writes = run_block(
                    block.body, store, os.path.abspath(self.base_dir), self._find_file, self._print, self._env)
                names = {self.ctx.resolve_set_name(write[0]) for write in writes}
                for item in block.outputs:
                    if self.ctx.resolve_set_name(item.target) not in names:
                        raise OpenGAMSError(f"{item.target!r} is listed after the Connect code, but no GAMSWriter wrote it")

                def connected(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, bool]:
                    name, symbol, merge, check = writes[int(item.source)]
                    return checked(LoadItem(name, symbol.name), symbol, kind, dim), check == "checked", merge == "replace"

                self.store_all([LoadItem(write[0], str(n)) for n, write in enumerate(writes)], connected, "Connect")
                return
            if block.language:
                if block.language.lower() != "python":
                    raise NotSupportedError(f"Embedded code for {block.language} is not supported")
                if self._python is None:
                    self._python = (self._program.python or PythonGlobals()).for_run()
                session = EmbeddedPython(
                    store, os.path.abspath(self.base_dir), scratch_dir(),
                    log=self._print, find_file=self._find_file, default_merge="merge",
                    shared=self._python, dimension=self._stated_dimension, is_label=lambda label: fold_label(label) in self._labels,
                )
            elif self._session is None:
                raise OpenGAMSError("continueEmbeddedCode without a preceding pauseEmbeddedCode")
            else:
                session = self._session
            changed = session.run(block.body, self._env, args=block.args)
            staged = session.outputs(block.outputs, bool(self.ctx.options.get("ecimplicitload", 1)))

            def written(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, bool]:
                _, symbol, merge, check = staged[int(item.source)]
                return symbol, check == "checked", merge == "replace"

            self.store_all([LoadItem(write[0], str(n)) for n, write in enumerate(staged)], written, "embeddedCode")
            for key, value in changed.items():
                self._env.pop(key, None)
                self._env[key] = value
            if block.pause:
                self._session = session
            elif session is self._session:  # another section may be paused
                self._session = None

    def _stated_dimension(self, name: str) -> Optional[int]:
        """Index positions of an empty symbol without domain, if anything in the program tells them."""
        name = self.ctx.resolve_set_name(name)
        if name in self._settled:
            return self._settled[name]
        if self._dimensions is None:
            self._dimensions = Dimensions(self._program)
        return self._dimensions.find(name)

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
            model.results[attr] = value if attr != "number" else float(
                check_number(attr, value, _COUNT, f"Model attribute {model.name}.number", line))
            return
        what = f"Model attribute {model.name}.{attr}"
        if attr == "solveopt" and value != 1:
            raise EvaluationError(f"{what} = {value:g} is not supported, only 1 (merge)", line)
        if attr not in MODEL_NUMBERS and attr != "solveopt":
            raise EvaluationError(f"Unknown assignable model attribute '.{attr}' on {model.name!r}", line)
        if is_na(value):  # back to the option
            model.options.pop(attr, None)
            return
        model.options[attr] = check_number(attr, value, MODEL_NUMBERS.get(attr, _SWITCH), what, line)

    def assign_set(self, symbol: SetSymbol, records: list[tuple[Key, bool]], line: int) -> None:
        """Store membership; an assignment to a singleton set empties it first."""
        added = [key for key, member in records if member]
        if symbol.singleton:
            symbol.clear()
            if len(added) > 1:
                if self.ctx.options.get("strictsingleton", 1):
                    raise EvaluationError(
                        f"Multiple assignment to singleton set {symbol.name!r} not allowed (see option strictSingleton)",
                        line)
                added = [min(added, key=self.rank)]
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
        for n, item in enumerate(stmt.items):
            text = self.ev.string(item, env)
            if text is not None:
                rec = DisplayRecord(stmt.line, "", text)
            elif isinstance(item, ast.SymbolRef) and not item.indices:
                rec = self._format_symbol_for_display(item, stmt.line)
            else:
                rec = DisplayRecord(stmt.line, "expr", self._eval_numeric(item, env))
            shown = self.ctx.options
            own = self.ctx.display_formats.get(self.ctx.resolve_set_name(rec.label.partition(".")[0].lower()), ())
            rec.decimals = own[0] if own else shown["decimals"]
            rec.layout, rec.width, rec.follows = own[1:], shown.get("dispwidth", 10), n > 0
            self.ctx.displays.append(rec)

    def _attribute_table(self, symbol: Any, attr: Optional[str], line: int) -> dict[Key, float]:
        """What ``display`` shows for an attribute of a variable or equation."""
        if attr in DERIVED_ATTRS:
            keys = dict.fromkeys(k for values in symbol.fields() for k in values) if symbol.domain else [()]
            return {k: symbol.derived(attr, k) for k in keys}
        name = symbol.attribute(attr or "l", line)
        if name not in FIELD_NAMES:
            raise EvaluationError(f"Unknown attribute '.{attr}' on {symbol.name!r}", line)
        values = getattr(symbol, FIELD_NAMES[name])
        if symbol.domain:
            return values
        return {(): symbol.bounds(())[attr == "up"] if attr in ("lo", "up") else values[()]}

    def _format_symbol_for_display(self, ref: ast.SymbolRef, line: int) -> DisplayRecord:
        name, attr, ctx = ref.name, ref.attr, self.ctx
        label, text = f"{name}.{attr}" if attr else name, self.symbol_text(name) or ""

        if name in ctx.vars or name in ctx.eqs:
            symbol: Any = ctx.vars.get(name) or ctx.eqs[name]
            kind = "VARIABLE" if name in ctx.vars else "EQUATION"
            symbol.expand(ctx.members)
            low, up = symbol.lower.base, symbol.upper.base
            if kind == "EQUATION":
                low, up = equation_bounds(symbol.type_letter)
            default = {"lo": low, "up": up, "scale": 1.0, "prior": 1.0, "fx": None}.get(attr or "l", 0.0)
            if attr in DERIVED_ATTRS:  # of a record without any assignment
                default = symbol.derive(attr, 0.0, low, up)
            if attr == "fx" and name in ctx.vars:
                table = {k: lo for k, lo in symbol.lower.items() if k in symbol.upper and symbol.upper[k] == lo}
            else:
                table = self._attribute_table(symbol, attr, line)
                if attr in DERIVED_ATTRS and symbol.domain and not default:
                    table = {k: value for k, value in table.items() if value}
            if not symbol.domain and table:
                return DisplayRecord(line, label, table[()], 0, kind, text)
            return DisplayRecord(
                line, label, dict(table), self._domain_expanded_dim(symbol.domain, line), kind, text, default)

        if name in ctx.params:
            p = ctx.params[name]
            if not p.domain:
                return DisplayRecord(line, label, p.get(()), 0, "PARAMETER", text)
            return DisplayRecord(
                line, label, dict(p.values), self._domain_expanded_dim(p.domain, line), "PARAMETER", text)

        if name in ctx.models and attr:
            return DisplayRecord(line, label, self._get_model_attr(ctx.models[name], attr, line), 0, "MODEL", text)
        if self.put.is_file(name) and attr:
            return DisplayRecord(line, label, self.put.get_attr(name, attr, line), 0, "FILE")

        s = ctx.resolve_set(name)
        if s is not None:
            return DisplayRecord(line, label, list(s.elements), ctx.set_dimension(s), "SET", text)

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
                    raise ModelError(f"Equation {en!r} declared but never defined with '..'")
                if en not in eq_names:
                    eq_names.append(en)

        # Variable registry (allocated lazily as referenced by equations, plus objective var first)
        var_list: list[VariableIR] = []
        hold_fixed = bool(self._model_option(m, "holdfixed"))
        if hold_fixed and self._model_option(m, "solvelink") in ASYNC_LINKS and not self.ctx.options.get("holdfixedasync"):
            self.notice(f"{m.name}.holdFixed is ignored by asynchronous solves (see option holdFixedAsync)")
            hold_fixed = False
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
            relaxed = vsym.discrete and vsym.scale[key] == math.inf  # .prior = inf
            var_list.append(
                VariableIR(
                    col=col,
                    symbol=vsym.name,
                    indices=key,
                    var_type=VarType.POSITIVE if relaxed else vsym.var_type,
                    lower=lo,
                    upper=up,
                    initial=init_val,
                    description=vsym.description,
                    scale=1.0 if relaxed else vsym.scale[key],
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
        var_names = self.ctx.full_names(var_list)
        for eq in equations_ir:
            if eq.is_linear:
                eq.expr_text = format_affine_equation(eq.linear_coeffs, eq.rhs, eq.sense.value, var_names)
            elif eq.nl_node is not None:
                n_vars, n_nodes = _nl_preview_stats(eq.nl_node, max_nodes=250)
                if n_vars <= 50 and n_nodes <= 250:
                    eq.expr_text = f"{eq.nl_node.to_gams_str(var_names)} {eq.sense.value} 0"
                else:
                    eq.expr_text = "<nonlinear expression>"

        try:
            ptype = ProblemType(problem_type_str.lower())
        except ValueError as exc:
            raise ModelError(f"Unsupported model type {problem_type_str!r}") from exc

        # The relaxed types make discrete variables continuous
        if ptype in (ProblemType.RMIP, ProblemType.RMINLP, ProblemType.RMIQCP):
            for v in var_list:
                if v.var_type in (VarType.BINARY, VarType.INTEGER):
                    v.var_type = VarType.POSITIVE

        sense_enum = ObjSense.MIN if sense_str.lower().startswith("min") else ObjSense.MAX
        merged_options = dict(self.ctx.options)
        merged_options.update(m.options)
        if not merged_options.get("nodlim"):  # 0 means "not set"
            merged_options.pop("nodlim", None)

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
            doubtful=originals.doubtful,
        )
        if ptype == ProblemType.MCP:
            problem.order_mcp_columns(self.ctx.vars, self._labels)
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
            if edef.cond is not None and self.ev.is_doubtful(edef.indices, edef.cond, edef.line):
                originals.doubtful.append(esym.name)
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
                    row.level_shift = additive_constant(diff, row.rhs, scaled=True)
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

    def _record(self, record: SolveRecord) -> None:
        if self.record_solve is None:
            self.ctx.solves.append(record)
        else:
            self.record_solve(record)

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
        generated = time.perf_counter() - started
        if msym.options.get("scaleopt") and any(v.scale != 1.0 for v in (*problem.variables, *problem.equations)):
            self.notice(f"{msym.name}.scaleOpt: the solvers of OpenGAMS scale the model themselves; .scale is not used")
        if msym.options.get("optfile"):
            number = msym.options["optfile"]
            self.notice(f"{msym.name}.optfile = {number:g}: solver option files are not read by OpenGAMS")
        for attr, instead in UNUSED_ATTRS.items():
            if msym.options.get(attr):
                self.notice(f"{msym.name}.{attr} has no effect: {instead}")

        job = SolveJob(
            stmt.model_name, stmt.line, problem, functools.partial(self._run_solver, problem, stmt.problem_type),
            self._model_option(msym, "solvelink"), int(msym.results.get("number", 0)) + 1, generated)
        if self.check_only:
            self._had_skipped_solve = True
            result = SolveResult(
                solver_name="check-only",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.NO_SOLUTION,
                message="Model checked (solve skipped)",
            )
            msym.last_problem, msym.last_result = problem, result
            msym.results = self._solve_results(job, result)
            self._record(SolveRecord(stmt.line, stmt.model_name, problem, result))
            return

        if job.link in ASYNC_LINKS:
            for eq in problem.equations:  # the program may change the data before the solver asks for them
                if eq.exact is not None:
                    eq.exact()
            self._originals.close()
            workers = self.ctx.options.get("threadsasync", -1)
            self.grid.submit(job, workers if workers > 0 else max(1, (os.cpu_count() or 1) + workers))
        msym.results.update(number=float(job.number), handle=job.handle)
        if not job.submitted:
            result = job.run()
            self._originals.close()  # from here on the program can change the data
            self._load_solution(job, result)
        elif job.link in (GRID_TEST, THREADS_TEST):  # the program waits. GAMS then forgets the handle; here it stays valid
            self._load_solution(job, self.grid.wait(job))

    def _run_solver(self, problem: OptimizationProblem, model_type: str) -> SolveResult:
        """Solve a generated model; asynchronous solves do so in a thread, so this only reads settings that stay."""
        # Pick solver override: CLI forced_solver > GAMS option <problem_type> > default registry
        solver_pref = self.forced_solver or problem.options.get(model_type)
        general = problem.options.get("solver")
        if general and not solver_pref:
            from opengams.solvers.registry import DEFAULT_REGISTRY

            solver_pref = general if DEFAULT_REGISTRY.applies(str(general), problem.problem_type) else None
        if self.solve_callback is not None:
            return self.solve_callback(problem, str(solver_pref) if solver_pref else None)
        from opengams.solvers.registry import solve_problem

        return solve_problem(problem, solver_name=str(solver_pref) if solver_pref else None)

    def _load_solution(self, job: SolveJob, result: SolveResult) -> None:
        """Store what a solve returned: levels, marginals and model attributes."""
        problem, msym = job.problem, self.ctx.models[job.model]
        msym.last_problem, msym.last_result = problem, result
        # another solve may have been submitted meanwhile
        msym.results = {**self._solve_results(job, result), **{k: msym.results[k] for k in ("number", "handle")}}
        if not job.collected:
            self._record(SolveRecord(job.line, job.model, problem, result))
        job.collected = True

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
                    esym.level[eq.indices] = result.equation_levels[eq.row] - eq.level_shift + 0.0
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
            esym.solved.add(eq.indices)
            # Record equation bounds for reporting
            rhs = eq.rhs - eq.level_shift
            if eq.sense == EqSense.EQ:
                esym.lower[eq.indices] = rhs
                esym.upper[eq.indices] = rhs
            elif eq.sense == EqSense.LE:
                esym.lower[eq.indices] = -INF
                esym.upper[eq.indices] = rhs
            elif eq.sense == EqSense.GE:
                esym.lower[eq.indices] = rhs
                esym.upper[eq.indices] = INF
            else:  # =n=
                esym.lower[eq.indices] = -INF
                esym.upper[eq.indices] = INF

        savepoint = self._model_option(msym, "savepoint")
        if savepoint:
            self._save_point(job, int(savepoint))

    def _save_point(self, job: SolveJob, mode: int) -> None:
        """Write the solution to a GDX file. 1, 3: of the last solve, 2, 4: of every solve; 3, 4: in the scratch directory."""
        name = f"{job.model}_p{job.number if mode in (2, 4) else ''}.gdx"
        if not self.allow_file_io:
            self.notice(f"savePoint: {name} is not written, because files are disabled in restricted/Studio mode")
            return
        points: dict[str, GdxSymbol] = {}
        for item in (*job.problem.variables, *job.problem.equations):
            is_var = isinstance(item, VariableIR)
            symbol: Any = (self.ctx.vars if is_var else self.ctx.eqs)[item.symbol]
            if item.symbol not in points:
                points[item.symbol] = GdxSymbol(
                    item.symbol, "var" if is_var else "equ", len(item.indices), symbol.description,
                    ["*"] * len(item.indices), symbol.var_type.value if is_var else symbol.type_letter)
            key = tuple([self._labels.get(label, label) for label in item.indices])
            low, up = (item.lower, item.upper) if isinstance(item, VariableIR) else (
                symbol.lower.get(item.indices, -INF), symbol.upper.get(item.indices, INF))
            points[item.symbol].records[key] = (symbol.level[item.indices], symbol.marginal[item.indices], low, up, 1.0)
        with self._errors(job.line):
            write_gdx(os.path.join(scratch_dir(), name) if mode > 2 else self._path(name), points.values(),
                      uels=self._labels.values(), compress=wants_compression(self._env))

    @staticmethod
    def _solve_results(job: SolveJob, result: SolveResult) -> dict[str, float]:
        """Model attributes after a solve. Infeasibilities are NA when the solver returned no point."""
        problem = job.problem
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
        objective = result.objective_value
        if objective is None:
            objective = 0.0 if problem.problem_type == ProblemType.CNS else NA
        # PATH's generalized minimum map x - project(x - F). Clamp F instead
        # to avoid losing small residuals at large x.
        if (problem.problem_type == ProblemType.MCP and len(result.primal) == len(result.reduced_costs) == problem.num_vars
                and all(map(math.isfinite, result.primal)) and all(map(math.isfinite, result.reduced_costs))):
            residual = max((abs(max(x - v.upper, min(f, x - v.lower)))
                            for v, x, f in zip(problem.variables, result.primal, result.reduced_costs)), default=0.0)
            objective = residual if residual or result.is_optimal else NA
        bound = result.best_bound
        if bound is None and problem.problem_type in DISCRETE_TYPES and result.model_status == ModelStatus.OPTIMAL:
            bound = objective
        gap = relative = NA
        if bound is not None and result.primal:
            gap = abs(objective - bound)
            relative = gap / max(abs(objective), abs(bound)) if gap else 0.0
        return {
            "solvestat": float(result.solve_status.value), "modelstat": float(result.model_status.value),
            "objval": objective, "objest": bound if bound is not None else NA,
            "absgap": gap, "relgap": relative,
            "resusd": result.solve_time, "resgen": job.generated, "etsolver": result.solve_time,
            "etsolve": job.generated + result.solve_time, "iterusd": float(result.iterations),
            "nodusd": float(result.nodes), "numvar": float(problem.num_vars), "numequ": float(problem.num_eqs),
            "numdvar": float(problem.num_discrete_vars), "numnz": float(problem.num_nonzeros),
            "numinfes": count, "suminfes": total, "maxinfes": worst, "meaninfes": total / count if count else 0.0,
            "numnopt": 0.0 if result.is_optimal else NA, "numredef": float(redefined),
            "marginals": float(any(not is_na(x) for x in (result.duals or result.reduced_costs))), "line": float(job.line),
            "procused": float(MODEL_TYPE_NUMBERS[problem.problem_type.value]), "linkused": float(job.link),
            "number": float(job.number), "handle": job.handle,
            # no domain violations are counted, no bounds projected and no dependencies looked for
            "domusd": 0.0, "numdepnd": 0.0, "numvarproj": 0.0, "etalg": result.solve_time,
            "rescalc": 0.0, "resderiv": 0.0, "resin": 0.0, "resout": 0.0,
            **dict.fromkeys(("numnlnz", "numnlins"), NA if any(not e.is_linear for e in problem.equations) else 0.0),
            **dict.fromkeys(("robj", "sysident", "sysver", "rngbndmax", "rngbndmin", "rngmatmax", "rngmatmin",
                             "rngrhsmax", "rngrhsmin"), NA),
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

        if self._mode("uni", line):
            for label in key:
                self._labels.setdefault(label, label)
            self._learn_labels()
            return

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
            self.model_results_read.add(m.name.lower())
            return m.results.get(attr, 0.0)
        if attr in MODEL_NUMBERS or attr == "solveopt":
            return float(self._model_option(m, attr))
        raise EvaluationError(f"Unknown model attribute '.{attr}' on model {m.name!r}", line)

    def _model_option(self, m: ModelSymbol, name: str) -> Any:
        """The setting that counts for a model: its attribute, else the option, else the default."""
        return m.options.get(name, self.ctx.options.get(name, OPTION_DEFAULTS.get(name, 0)))
