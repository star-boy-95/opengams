"""AST node definitions for the OpenGAMS algebraic modeling language."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Sequence

if TYPE_CHECKING:
    from opengams.gdx.exchange import LoadItem
    from opengams.lang.embedded import PythonGlobals
    from opengams.lang.preprocessor import CodeBlock, CompileLoad, ModeLog, SourceMap


@dataclass
class Node:
    line: int = 0


def walk(root: Node) -> Iterator[Node]:
    """``root`` and all nodes below it; not recursive, since sums may be longer than the recursion limit."""
    todo: list[Any] = [root]
    while todo:
        item = todo.pop()
        if isinstance(item, Node):
            yield item
            todo.extend(vars(item).values())
        elif isinstance(item, (list, tuple)):
            todo.extend(item)


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------


@dataclass
class Expr(Node):
    pass


@dataclass
class NumberLit(Expr):
    value: float = 0.0
    is_eps: bool = False
    converted: bool = False  # $offDigit: a number out of range is UNDF, also under $offUNDF


@dataclass
class StringLit(Expr):
    value: str = ""


@dataclass
class IndexArg(Node):
    """A single index argument such as i, 'seattle', t-1, t+1, t--1, t++1, t-k.

    ``expr`` is a StringLit, or a SymbolRef: an index, or a set filter with its own ``indices``
    such as arc(i,j) in ``x(arc(i,j)) = 1`` or ``sum((arc(i,j),k), ...)``.
    """

    expr: Expr = field(default_factory=Expr)
    lag: int = 0
    lag_expr: Optional[Expr] = None
    circular: bool = False
    is_literal: bool = False
    local: bool = False  # i.local: controlled anew even where i already is


@dataclass
class SymbolRef(Expr):
    """Reference to a set, parameter, scalar, variable, equation, or attribute (x.l, x.up)."""

    name: str = ""
    indices: list[IndexArg] = field(default_factory=list)
    attr: Optional[str] = None  # 'l', 'm', 'lo', 'up', 'fx', 'scale', 'modelstat', etc.


@dataclass
class UnaryOp(Expr):
    op: str = ""  # '+', '-', 'not'
    operand: Expr = field(default_factory=Expr)


@dataclass
class BinaryOp(Expr):
    op: str = ""  # '+', '-', '*', '/', '**', '=', '<>', '<', '<=', '>', '>=', 'and', 'or', 'xor', 'imp', 'eqv'
    left: Expr = field(default_factory=Expr)
    right: Expr = field(default_factory=Expr)


@dataclass
class DollarCond(Expr):
    """GAMS dollar conditional: expr$(cond)."""

    expr: Expr = field(default_factory=Expr)
    cond: Expr = field(default_factory=Expr)


@dataclass
class DomainSpec(Node):
    """Domain of an aggregation, loop or equation definition: i, (i,j)$(cond), arc(i,j), (arc(i,j),k)."""

    items: list[IndexArg] = field(default_factory=list)
    cond: Optional[Expr] = None  # several conditions are joined with "and"


@dataclass
class AggregateExpr(Expr):
    """sum(domain, body), prod(domain, body), smin(domain, body), smax(domain, body)."""

    func: str = "sum"  # 'sum', 'prod', 'smin', 'smax'
    domain: DomainSpec = field(default_factory=DomainSpec)
    body: Expr = field(default_factory=Expr)


@dataclass
class FuncCall(Expr):
    """Built-in function call: exp(x), log(x), sqrt(x), ord(i), card(i), sameas(i,j), etc."""

    name: str = ""
    args: list[Expr] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Statements & Declarations
# ---------------------------------------------------------------------------


@dataclass
class Statement(Node):
    pass


@dataclass
class SetEntry(Node):
    key: tuple[str, ...] = field(default_factory=tuple)
    description: str = ""
    remove: bool = False  # a cell with "no" or 0 in a table, which takes the element away under $onMulti


@dataclass
class SetDeclItem(Node):
    name: str = ""
    domain: list[str] = field(default_factory=list)
    description: str = ""
    elements: list[SetEntry] = field(default_factory=list)
    has_data: bool = False
    singleton: bool = False
    implicit_domains: list[int] = field(default_factory=list)


@dataclass
class SetDecl(Statement):
    items: list[SetDeclItem] = field(default_factory=list)


@dataclass
class AliasDecl(Statement):
    groups: list[list[str]] = field(default_factory=list)  # alias (a,b), (c,d);


@dataclass
class AcronymDecl(Statement):
    names: list[str] = field(default_factory=list)


@dataclass
class FunctionDecl(Statement):
    """Function declarations; the parser has already replaced the names."""


@dataclass
class FileDeclItem(Node):
    name: str = ""
    description: str = ""
    path: Optional[str] = None  # external name; None: <name>.put, empty: the log


@dataclass
class FileDecl(Statement):
    items: list[FileDeclItem] = field(default_factory=list)


@dataclass
class ScalarDeclItem(Node):
    name: str = ""
    description: str = ""
    value: Optional[float] = None
    is_eps: bool = False
    has_data: bool = False  # true for "/ /", too


@dataclass
class ScalarDecl(Statement):
    items: list[ScalarDeclItem] = field(default_factory=list)


@dataclass
class ParamDeclItem(Node):
    name: str = ""
    domain: list[str] = field(default_factory=list)
    description: str = ""
    data: dict[tuple[str, ...], float] = field(default_factory=dict)
    eps_keys: set[tuple[str, ...]] = field(default_factory=set)
    has_data: bool = False
    implicit_domains: list[int] = field(default_factory=list)
    lines: Sequence[int] = ()  # where each value of data stands


@dataclass
class ParamDecl(Statement):
    items: list[ParamDeclItem] = field(default_factory=list)


@dataclass
class TableDecl(Statement):
    name: str = ""
    domain: list[str] = field(default_factory=list)
    description: str = ""
    data: dict[tuple[str, ...], float] = field(default_factory=dict)
    eps_keys: set[tuple[str, ...]] = field(default_factory=set)
    implicit_domains: list[int] = field(default_factory=list)
    lines: Sequence[int] = ()  # where each value of data stands
    has_data: bool = True  # false: only declared


@dataclass
class VarDeclItem(Node):
    name: str = ""
    domain: list[str] = field(default_factory=list)
    description: str = ""
    has_data: bool = False
    initial_attrs: list[tuple[tuple[str, ...], str, float, int]] = field(default_factory=list)  # key, attribute, value, line
    implicit_domains: list[int] = field(default_factory=list)


@dataclass
class VarDecl(Statement):
    var_type: str = ""  # 'free', 'positive', 'negative', 'binary', 'integer', or '' if the statement names no type
    items: list[VarDeclItem] = field(default_factory=list)


@dataclass
class EqDeclItem(Node):
    name: str = ""
    domain: list[str] = field(default_factory=list)
    description: str = ""
    has_data: bool = False
    initial_attrs: list[tuple[tuple[str, ...], str, float, int]] = field(default_factory=list)  # as of variables
    implicit_domains: list[int] = field(default_factory=list)


@dataclass
class EqDecl(Statement):
    items: list[EqDeclItem] = field(default_factory=list)


@dataclass
class EqDef(Statement):
    """Equation definition: eq_name(i,j)$(cond).. lhs =e= rhs;"""

    name: str = ""
    indices: list[IndexArg] = field(default_factory=list)
    cond: Optional[Expr] = None
    lhs: Expr = field(default_factory=Expr)
    sense: str = "=e="  # '=e=', '=l=', '=g=', '=n='
    rhs: Expr = field(default_factory=Expr)


@dataclass
class ModelDeclItem(Node):
    name: str = ""
    description: str = ""
    equations: list[str] = field(default_factory=list)  # in order: 'all', an equation or a model, "-name" to remove
    # MCP matches eq.var and eq:(var|var): {position in equations: variables}
    pairs: dict[int, tuple[str, ...]] = field(default_factory=dict)
    has_data: bool = True  # whether the equations come from a list


@dataclass
class ModelDecl(Statement):
    items: list[ModelDeclItem] = field(default_factory=list)
    all_equations: Optional[list[str]] = None  # declaration order when the model list is applied later


@dataclass
class SolveStmt(Statement):
    model_name: str = ""
    problem_type: str = "lp"  # a value of ir.ProblemType
    sense: str = "minimizing"  # minimizing, maximizing
    objective: str = ""  # empty for mcp and cns


@dataclass
class AssignStmt(Statement):
    """Assignment: target(i,j)$(cond) = expr; or x.up(i,j) = expr;"""

    target: SymbolRef = field(default_factory=SymbolRef)
    cond: Optional[Expr] = None
    expr: Expr = field(default_factory=Expr)


@dataclass
class DisplayStmt(Statement):
    items: list[Expr] = field(default_factory=list)
    cond: Optional[Expr] = None


@dataclass
class OptionStmt(Statement):
    options: dict[str, Any] = field(default_factory=dict)
    items: list[tuple[str, str, Any]] = field(default_factory=list)


@dataclass
class LoopStmt(Statement):
    domain: DomainSpec = field(default_factory=DomainSpec)
    body: list[Statement] = field(default_factory=list)


@dataclass
class IfStmt(Statement):
    cond: Expr = field(default_factory=Expr)
    then_body: list[Statement] = field(default_factory=list)
    else_body: list[Statement] = field(default_factory=list)


@dataclass
class WhileStmt(Statement):
    cond: Expr = field(default_factory=Expr)
    body: list[Statement] = field(default_factory=list)


@dataclass
class RepeatStmt(Statement):
    """repeat( body until cond );"""

    body: list[Statement] = field(default_factory=list)
    cond: Expr = field(default_factory=Expr)


@dataclass
class BreakStmt(Statement):
    cond: Optional[Expr] = None
    levels: int = 1  # how many of the innermost loops end


@dataclass
class ContinueStmt(Statement):
    cond: Optional[Expr] = None


@dataclass
class ForStmt(Statement):
    var_name: str = ""
    start: Expr = field(default_factory=Expr)
    end: Expr = field(default_factory=Expr)
    step: Optional[Expr] = None
    downto: bool = False
    body: list[Statement] = field(default_factory=list)


@dataclass
class AbortStmt(Statement):
    cond: Optional[Expr] = None
    message: str = ""
    items: list[Expr] = field(default_factory=list)  # symbols to display after the message
    no_error: bool = False


@dataclass
class PutBlockStmt(Statement):
    """$onPut[S|V] ... $offPut block; writes raw text lines to the active put file."""

    lines: list[str] = field(default_factory=list)


@dataclass
class PutItem(Node):
    """One item of a put statement: a line break, a cursor move or a value with its format."""

    kind: str = "value"  # 'value', '/' (new line), '@' (column) or '#' (row)
    expr: Optional[Expr] = None  # text, number or set reference; the target of '@' and '#'
    justify: str = ""  # '<' left, '>' right, '<>' centred; empty: file default
    width: Optional[Expr] = None
    decimals: Optional[Expr] = None


@dataclass
class PutStmt(Statement):
    """put, puttl, puthd, putclose, putpage and put_utility[$cond] [file] items;"""

    action: str = "put"
    cond: Optional[Expr] = None
    files: list[tuple[str, list[PutItem]]] = field(default_factory=list)  # "" = the current file
    utility: Optional[Expr] = None  # first item of put_utility: 'log', 'shell', ...


@dataclass
class GdxStmt(Statement):
    """execute_unload, execute_load and execute_loaddc for GDX and OGDX JSON files."""

    action: str = "unload"  # 'unload', 'load', 'loaddc', 'loadpoint' or 'loadhandle'
    filename: str = ""  # empty: the file of put_utility 'gdxin' or 'gdxout'
    items: list[LoadItem] = field(default_factory=list)
    cond: Optional[Expr] = None


@dataclass
class ExecuteStmt(Statement):
    """execute[.checkErrorLevel | .async] 'command'; or executeTool[.checkErrorLevel] 'category.tool arguments';"""

    command: str = ""
    check: bool = False
    wait: bool = True
    tool: bool = False


@dataclass
class EmbeddedCodeStmt(Statement):
    """embeddedCode ... endEmbeddedCode; ``line`` is its first preprocessed line."""

    block: Optional[CodeBlock] = None


@dataclass
class Program(Node):
    title: str = ""
    statements: list[Statement] = field(default_factory=list)
    source: str = ""
    source_map: Optional[SourceMap] = None
    modes: Optional[ModeLog] = None
    # Results of the compile phase that execution starts from
    loads: list[CompileLoad] = field(default_factory=list)
    env: dict[str, Optional[str]] = field(default_factory=dict)
    labels: Callable[[], dict[str, str]] = dict  # all of them in entry order, see SymbolScanner
    values_read: dict[str, list[str]] = field(default_factory=dict)
    names: Callable[[], dict[str, str]] = dict
    aborted_no_error: bool = False
    compile_log: list[str] = field(default_factory=list)
    python: Optional[PythonGlobals] = field(default=None, repr=False, compare=False)  # what embedded code defined
