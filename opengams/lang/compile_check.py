"""What GAMS refuses while it compiles: wrong indices, data that was never given, equations without definition.

GAMS reads the whole program once before it runs the first statement, so these errors also count in
branches that are never executed, and an assignment counts from its place in the text on, whether or
not it is executed. ``check_program`` does the same, once per program: no inner loop pays for it.

The numbers in the messages are those of GAMS. What only the data can tell, such as whether a quoted
label is in a set, is left to the runtime, as is every symbol whose domain the text does not show.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Optional, Sequence

from opengams.gdx.model import fold_label
from opengams.errors import EvaluationError, ParseError, nesting
from opengams.lang import ast_nodes as ast
from opengams.lang.parser import MATCH_EXPR, SET_REFERENCE

if TYPE_CHECKING:
    from opengams.lang.context import ExecutionContext

UNIVERSE = "*"
Domain = Optional[list[str]]  # one-dimensional set of every index position; None: not known from the text
SOLUTION_ATTRS = frozenset({"l", "m", "infeas", "slack", "slacklo", "slackup"})  # what a solve provides
ORDER_ATTRS = frozenset({"+", "-", "*", "/", "**", "<", "<=", ">", ">="})
WITHOUT_INDEX = frozenset({"card", "ord", "sameas", "diag", "readycollect"})  # functions of a symbol or index as such


@dataclass
class Symbol:
    kind: str  # 'set', 'parameter', 'variable' or 'equation'
    domain: Domain
    line: int = 0
    comma: bool = False  # the item after this one may be the rest of its text, with its data
    assigned_dim: Optional[int] = None


@dataclass
class Model:
    equations: list[str] = field(default_factory=list)
    variables: set[str] = field(default_factory=set)  # matched with equations
    known: bool = True


def check_program(program: ast.Program, ctx: ExecutionContext, provided: Iterable[str] = (), files: Iterable[str] = ()) -> Checker:
    """Raise the first error. ``provided`` names the symbols that get their data from outside the text."""
    checker = Checker(program, ctx, provided, files)
    try:
        with nesting(lambda: stmt.line):
            for checker.position, stmt in enumerate(program.statements):
                checker.statement(stmt)
        return checker
    except (EvaluationError, ParseError) as exc:
        if program.source_map is not None:
            exc.locate(program.source_map.origin(exc.line or stmt.line))
        raise


class Checker:
    def __init__(self, program: ast.Program, ctx: ExecutionContext, provided: Iterable[str], files: Iterable[str]) -> None:
        self.program = program
        self.symbols: dict[str, Symbol] = {}
        self.aliases = dict(ctx.aliases)
        self.models: dict[str, Model] = {}
        self.acronyms = set(ctx.acronyms)
        self.definitions: dict[str, ast.EqDef] = {}
        self.given = {name.lower() for name in provided}
        self.loaded = {load.name for load in program.loads}
        self.loaded.update(item.name for stmt in program.statements if isinstance(stmt, (ast.VarDecl, ast.EqDecl))
                           for item in stmt.items if item.has_data)
        self.names = ctx.names
        self.position = 0
        self.labels: dict[int, list[tuple[str, str, str, int]]] = {}
        self.changed_sets: set[str] = set()
        self.implicit_off = ctx.options.get("ecimplicitload") == 0
        self.dynamic: set[str] = set()
        # An implicit GAMSWriter output might supply any symbol, but cannot prove a domain is in use.
        self.populated = self.loaded | self.given
        self.external = set(ctx.external_inputs)
        self.fills: dict[str, list[str]] = {}  # the sets i that the data of a symbol declared over i< define
        self.over: dict[str, Sequence[str]] = {}  # the domain of a symbol in its first declaration that has one
        self.loops: list[list[str]] = []  # controlling sets of the loops around the statement
        self._needs: dict[int, dict[str, int]] = {}
        self.others: dict[str, str] = {name: "file" for name in files}  # names that are no symbols with records
        self.clears = [(load.line, load.name) for load in reversed(program.loads) if load.clear]
        self.data_at: dict[str, int] = {}  # line of the statement that gave a symbol its data
        self._start_from(ctx)

    def _start_from(self, ctx: ExecutionContext) -> None:
        """What earlier programs of the same runtime left."""
        self.given.update(ctx.assigned)
        for name, a_set in ctx.sets.items():
            self.symbols[name] = Symbol("set", None)
            if a_set.elements:
                self.populated.add(name)
                self.given.add(name)
        for name, a_set in ctx.sets.items():
            self.symbols[name].domain = self._components(a_set.domain) if a_set.domain else (
                [UNIVERSE] * len(a_set.elements[0]) if a_set.elements else None)
        for name, parameter in ctx.params.items():
            scalar = parameter.always_scalar or parameter.is_scalar and bool(parameter.values)
            self.symbols[name] = Symbol("parameter", self._components(parameter.domain) if parameter.domain or scalar else None)
            if parameter.values:
                self.populated.add(name)
            if parameter.has_initial_data or parameter.values:
                self.given.add(name)
        for kind, table in (("variable", ctx.vars), ("equation", ctx.eqs)):
            for name, item in table.items():
                if any(item.fields()):
                    self.populated.add(name)
                known = item.domain or item.always_scalar
                self.symbols[name] = Symbol(kind, self._components(item.domain) if known else None)
                self.given.add(name)
        for name, equation in ctx.eqs.items():
            if equation.definition is not None:
                self.definitions[name] = equation.definition
        for symbols in (ctx.sets, ctx.params, ctx.vars, ctx.eqs):
            self.over.update((name, item.domain) for name, item in symbols.items() if item.domain)
            self.fills.update((name, [item.domain[n] for n in item.implicit_domains if n < len(item.domain)])
                              for name, item in symbols.items() if item.implicit_domains)
        for name in ctx.models:
            self.models[name] = Model(known=False)

    # -- names and domains ----------------------------------------------

    def _mode(self, name: str, line: int) -> bool:
        modes = self.program.modes
        return modes is not None and bool(modes.at(name, line))

    def _root(self, name: str) -> str:
        while name in self.aliases:
            name = self.aliases[name]
        return name

    def _set(self, name: str) -> Optional[Symbol]:
        symbol = self.symbols.get(self._root(name))
        return symbol if symbol is not None and symbol.kind == "set" else None

    def _positions(self, name: str) -> Domain:
        """The one-dimensional sets that an index or domain entry ``name`` stands for."""
        root = self._root(name)
        if root == UNIVERSE:
            return [UNIVERSE]
        found = self._set(root)
        if found is None or found.domain is None:
            return None
        return [root] if len(found.domain) == 1 else found.domain

    def _components(self, domain: Sequence[str]) -> Domain:
        out: list[str] = []
        for name in domain:
            here = self._positions(name)
            if here is None:
                return None
            out += here
        return out

    def _fits(self, name: str, declared: str) -> bool:
        """Whether set ``name`` is ``declared``, an alias, or a subset of it by declaration."""
        name, declared = self._root(name), self._root(declared)
        seen: set[str] = set()
        while name not in seen:
            if name == declared or declared == UNIVERSE:
                return True
            seen.add(name)
            found = self._set(name)
            if found is None or found.domain is None:
                return found is None and name != UNIVERSE
            if len(found.domain) != 1:
                return False
            name = self._root(found.domain[0])
        return False

    # -- statements -----------------------------------------------------

    def statement(self, stmt: ast.Statement) -> None:
        check = getattr(self, "_" + type(stmt).__name__, None)
        if check is not None:
            check(stmt)

    def _body(self, statements: Iterable[ast.Statement]) -> None:
        for stmt in statements:
            self.statement(stmt)

    def _declare(self, kind: str, item: ast.Node, name: str, domain: Sequence[str], has_data: bool, more: bool = False) -> None:
        old, itself = self.symbols.get(name), False
        if self._mode("externalinput", item.line):
            self.external.add(name)
        if kind == "set" and name in domain and (old is None or list(domain) == [name]):  # "Set s(s)" occurs
            domain = [UNIVERSE if d == name else d for d in domain]
            itself = len(domain) == 1
        found = [name] if itself else self._components(domain) if domain else [] if isinstance(item, ast.ScalarDeclItem) else None
        if old is None or old.kind != kind:
            self.symbols[name] = Symbol(kind, found, item.line, more)
        elif domain:
            if old.domain is None and old.assigned_dim is not None and found is not None and old.assigned_dim != len(found):
                raise EvaluationError(f"Redeclaration of {name!r} changes its dimension (index arity mismatch)", item.line)
            old.domain = found
        if implicit := getattr(item, "implicit_domains", ()):
            before = self.over.get(name, ())
            if name not in self.fills and set(before) - {UNIVERSE}:
                raise EvaluationError(
                    f"{name!r} is already declared over ({','.join(before)}); a second declaration cannot add '<'. "
                    f"Write {name}({','.join(d + '<' * (n in implicit) for n, d in enumerate(domain))}) in the first one", item.line)
            self.fills[name] = [self._root(domain[n]) for n in implicit if n < len(domain)]
        if domain:
            self.over.setdefault(name, domain)
        if has_data and self._data(item):
            while self.clears and self.clears[-1][0] < item.line:
                self.data_at.pop(self.clears.pop()[1], None)
            if name in self.data_at and old is not None and old.kind == kind and not self._mode("multi", item.line):
                raise EvaluationError(
                    f"{name!r} already got its data in an earlier statement, and a second one would replace them. Remove one of "
                    "them, or write $onMulti before this line to merge both ($onMultiR to replace the first)", item.line)
            self.data_at[name] = item.line
            self.populated.add(name)
        if has_data or name in self.loaded:
            self._gets_data(name)

    def _gets_data(self, name: str) -> None:
        self.given.add(name)
        self.given.update(self.fills.get(name, ()))

    @staticmethod
    def _cut_short(items: Sequence[Any], n: int) -> bool:
        """Whether a comma in the text may have ended the declaration of item ``n`` before its data."""
        return bool(items[n].description) and not items[n].has_data and n + 1 < len(items) and items[n + 1].has_data

    @staticmethod
    def _data(item: ast.Node) -> Any:
        """The data of a declaration, false for the empty list ``/ /``."""
        if isinstance(item, ast.SetDeclItem):
            return item.elements
        return item.value is not None if isinstance(item, ast.ScalarDeclItem) else getattr(
            item, "data" if isinstance(item, (ast.ParamDeclItem, ast.TableDecl)) else "initial_attrs", None)

    @staticmethod
    def _dimension(keys: Iterable[tuple[str, ...]]) -> Domain:
        """``*`` for every label of a record, unless references to sets hide their number."""
        key = next(iter(keys), None)
        if key is None or any(label.startswith((SET_REFERENCE, MATCH_EXPR)) for label in key):
            return None
        return [UNIVERSE] * len(key)

    def _SetDecl(self, stmt: ast.SetDecl) -> None:
        for n, item in enumerate(stmt.items):
            self._declare("set", item, item.name, item.domain, item.has_data, self._cut_short(stmt.items, n))
            if not item.domain and self.symbols[item.name].domain is None:
                self.symbols[item.name].domain = self._dimension(entry.key for entry in item.elements)

    def _AliasDecl(self, stmt: ast.AliasDecl) -> None:
        for names in stmt.groups:
            known = [self._root(name) for name in names if name in self.aliases or self._set(name) or name == UNIVERSE]
            if known:
                self.aliases.update((name, known[0]) for name in names if name != known[0] and name not in self.symbols)

    def _AcronymDecl(self, stmt: ast.AcronymDecl) -> None:
        self.acronyms.update(stmt.names)

    def _FileDecl(self, stmt: ast.FileDecl) -> None:
        self.others.update((item.name.lower(), "file") for item in stmt.items)

    def _ScalarDecl(self, stmt: ast.ScalarDecl) -> None:
        for n, item in enumerate(stmt.items):
            self._declare("parameter", item, item.name, (), item.has_data, self._cut_short(stmt.items, n))

    def _ParamDecl(self, stmt: ast.ParamDecl) -> None:
        for n, item in enumerate(stmt.items):
            self._declare("parameter", item, item.name, item.domain, item.has_data, self._cut_short(stmt.items, n))
            if not item.domain and self.symbols[item.name].domain is None:
                self.symbols[item.name].domain = self._dimension(item.data)

    def _TableDecl(self, stmt: ast.TableDecl) -> None:
        self._declare("parameter", stmt, stmt.name, stmt.domain, stmt.has_data)
        if not stmt.domain and self.symbols[stmt.name].domain is None:
            self.symbols[stmt.name].domain = self._dimension(stmt.data)

    def _VarDecl(self, stmt: ast.VarDecl) -> None:
        for item in stmt.items:
            self._declare("variable", item, item.name, item.domain, item.has_data)
            # Reject an incompatible load before committing the scalar declaration.
            if not item.domain and item.initial_attrs and not item.initial_attrs[0][0]:
                for load in self.program.loads:
                    if load.name == item.name and load.line >= item.line and load.symbol.dim:
                        raise EvaluationError(
                            f"{item.name!r} is a scalar, but the loaded symbol has {load.symbol.dim} dimension(s)", load.line)

    def _EqDecl(self, stmt: ast.EqDecl) -> None:
        for item in stmt.items:
            self._declare("equation", item, item.name, item.domain, item.has_data)

    def _EqDef(self, stmt: ast.EqDef) -> None:
        symbol = self.symbols.get(stmt.name)
        self._check_free(stmt.name, "equation", stmt.line)
        if symbol is None:
            raise EvaluationError(
                f"Equation {stmt.name!r} is defined, but was never declared (GAMS error 140). Add it to an Equation "
                f"statement, or correct the name{self._similar(stmt.name)}", stmt.line)
        # The runtime checks the head against the declaration, including inferred domains.
        self._reference(ast.SymbolRef(line=stmt.line, name=stmt.name, indices=stmt.indices), bare=True)
        self._domain_expressions(stmt.indices)
        self.labels.pop(self.position, None)
        for expr in (stmt.cond, stmt.lhs, stmt.rhs):
            self.expression(expr, in_equation=True)
        self.definitions[stmt.name] = stmt

    def _check_free(self, name: str, kind: str, line: int) -> None:
        other = "alias" if name in self.aliases else "model" if name in self.models else (
            "acronym" if name in self.acronyms else self.others.get(name))
        if other:
            raise EvaluationError(f"{name!r} is already declared as {other}, so it cannot be declared as {kind}", line)

    def _similar(self, name: str) -> str:
        from difflib import get_close_matches

        near = get_close_matches(name, [n for n, s in self.symbols.items() if s.kind == "equation" and n not in self.definitions], 1)
        return f": did you mean {near[0]!r}?" if near else ""

    def _ModelDecl(self, stmt: ast.ModelDecl) -> None:
        for item in stmt.items:
            if not item.has_data:
                self.models.setdefault(item.name, Model(known=False))
                continue
            model = Model()
            equations: dict[str, None] = {}
            for n, entry in enumerate(item.equations):
                name, remove = entry.lstrip("-"), entry.startswith("-") and n not in item.pairs
                symbol = self.symbols.get(name)
                if n in item.pairs:
                    if symbol is None or symbol.kind != "equation":
                        raise EvaluationError(f"{name!r} is matched with a variable, but is not a declared equation", item.line)
                    for variable in item.pairs[n]:
                        if variable not in self.symbols or self.symbols[variable].kind != "variable":
                            raise EvaluationError(f"Equation {name!r} is matched with {variable!r}, which is not a variable", item.line)
                if name == "all" and (symbol is None or symbol.kind != "equation"):
                    names = [n for n, s in self.symbols.items() if s.kind == "equation"]
                elif name in self.models and (symbol is None or symbol.kind != "equation"):
                    other = self.models[name]
                    names, model.known = other.equations, model.known and other.known
                    model.variables |= other.variables
                else:
                    names = [name]
                for equation in names:
                    if remove:
                        equations.pop(equation, None)
                    else:
                        equations[equation] = None
                model.variables.update(item.pairs.get(n, ()))
            model.equations = list(equations)
            self.models[item.name] = model

    def _SolveStmt(self, stmt: ast.SolveStmt) -> None:
        self._visible(stmt.model_name.lower(), stmt.line)
        self._visible(stmt.objective.lower(), stmt.line)
        model = self.models.get(stmt.model_name.lower())
        if model is None or not model.known:  # the runtime knows more, or refuses it
            self.given.update(name for name, s in self.symbols.items() if s.kind in ("variable", "equation"))
            return
        solved = set(model.variables) | {stmt.objective.lower()}
        for name in model.equations:
            symbol, definition = self.symbols.get(name), self.definitions.get(name)
            if symbol is None or symbol.kind != "equation":
                continue
            if definition is None:
                raise EvaluationError(
                    f"Equation {name!r} of model {stmt.model_name!r} is declared, but never defined with '..' (GAMS error 71). "
                    f"Define it before the solve, or take it out of the model: Model {stmt.model_name} / all - {name} /",
                    stmt.line)
            solved.add(name)
            for used, line in self._data_of(definition).items():
                found = self.symbols[used]
                if found.kind == "variable":
                    solved.add(used)
                elif not self._is_given(used, line) and not self._is_given(used, stmt.line):
                    raise EvaluationError(
                        f"Equation {name!r} uses {found.kind} {used!r}, which has no {'elements' if found.kind == 'set' else 'values'} when model {stmt.model_name!r} is "
                        f"solved (GAMS error 66). {self._advice(used)}", stmt.line)
        self.given |= solved
        self.populated |= solved

    def _data_of(self, definition: ast.EqDef) -> dict[str, int]:
        """The sets, parameters and variables of an equation, with the line of their first use."""
        if id(definition) not in self._needs:
            names: dict[str, int] = {}
            as_such: set[int] = set()  # arguments as in card(p), which is 0 without data
            for node in ast.walk(definition):
                if isinstance(node, ast.FuncCall) and node.name in WITHOUT_INDEX:
                    as_such.update(id(arg) for arg in node.args if isinstance(arg, ast.SymbolRef) and not arg.indices)
                elif isinstance(node, ast.SymbolRef):
                    name = self._root(node.name)
                    kind = self.symbols[name].kind if name in self.symbols else "equation"
                    if kind == "variable" or kind != "equation" and node.attr is None and id(node) not in as_such:
                        names.setdefault(name, node.line)
            self._needs[id(definition)] = names
        return self._needs[id(definition)]

    def _AssignStmt(self, stmt: ast.AssignStmt) -> None:
        target = stmt.target
        self._reference(target)
        symbol = self.symbols.get(target.name)
        if symbol and symbol.domain is None and symbol.assigned_dim is None and symbol.kind != "set":
            indices = [self._restricted(arg) for arg in target.indices]
            if all(parts is not None for parts in indices):
                symbol.assigned_dim = sum(len(parts) for parts in indices if parts is not None)
        if target.indices:
            self._domain_expressions(target.indices)
            for index in self._index_names(target.indices):
                self._need(index, target.line)
        if stmt.cond is not None:
            self.expression(stmt.cond)
        self.expression(stmt.expr)
        self._assigned(target.name, stmt.line)

    def _assigned(self, name: str, line: int, loaded: bool = False) -> None:
        root = self._root(name)
        self.given.add(root)
        self.populated.add(root)
        if self._set(root) is None:
            return
        self.changed_sets.add(root)
        if not loaded:  # what is loaded has the order of the file
            self.dynamic.add(root)
        for controlling in self.loops:
            if root in controlling:
                raise EvaluationError(
                    f"Set {name!r} controls the loop around this statement and cannot change inside it. Loop over a copy "
                    "of the set, or collect the changes in another set", line)

    def _LoopStmt(self, stmt: ast.LoopStmt) -> None:
        self._control(stmt.domain)
        self.loops.append([self._root(name) for name in self._index_names(stmt.domain.items, filters=True)])
        self._body(stmt.body)
        self.loops.pop()

    def _IfStmt(self, stmt: ast.IfStmt) -> None:
        while True:  # elseif branches hang one below the other
            self.expression(stmt.cond)
            self._body(stmt.then_body)
            if len(stmt.else_body) != 1 or not isinstance(stmt.else_body[0], ast.IfStmt):
                return self._body(stmt.else_body)
            stmt = stmt.else_body[0]

    def _WhileStmt(self, stmt: ast.WhileStmt) -> None:
        self.expression(stmt.cond)
        self._body(stmt.body)

    def _RepeatStmt(self, stmt: ast.RepeatStmt) -> None:
        self._body(stmt.body)
        self.expression(stmt.cond)

    def _ForStmt(self, stmt: ast.ForStmt) -> None:
        self._check_free(stmt.var_name, "parameter", stmt.line)
        if stmt.var_name not in self.symbols:
            raise EvaluationError(
                f"{stmt.var_name!r} counts this for loop, but was never declared (GAMS error 140). "
                f"Write 'Scalar {stmt.var_name};' before the loop", stmt.line)
        for expr in (stmt.start, stmt.end, stmt.step):
            self.expression(expr)
        self._assigned(stmt.var_name, stmt.line)
        self._body(stmt.body)

    def _BreakStmt(self, stmt: ast.BreakStmt) -> None:
        self.expression(stmt.cond)

    _ContinueStmt = _BreakStmt

    def _DisplayStmt(self, stmt: ast.DisplayStmt) -> None:
        self.expression(stmt.cond)
        for item in stmt.items:
            self.expression(item, bare=True)

    _AbortStmt = _DisplayStmt

    def _PutStmt(self, stmt: ast.PutStmt) -> None:
        self.expression(stmt.cond)
        self.expression(stmt.utility, bare=True)
        for name, items in stmt.files:
            if name:
                self._visible(name, stmt.line)
            for item in items:
                for expr in (item.expr, item.width, item.decimals):
                    self.expression(expr, bare=True)

    def _OptionStmt(self, stmt: ast.OptionStmt) -> None:
        for name, kind, value in stmt.items:
            if kind == "assign" and name == "ecimplicitload":
                # A switch in a branch or loop may never execute.
                self.implicit_off = self.program.statements[self.position] is stmt and (
                    value == 0 or str(value).lower() == "off")
            elif kind == "format":
                self._visible(name, stmt.line)
            elif kind == "project":
                self._visible(name, stmt.line)
                self._visible(value[1], stmt.line)
                # "<" and "<=" project onto the left side, ">" stores permutations there
                self._assigned(value[1] if value[0] == ">=" else name, stmt.line)
            elif kind == "match" or name in ("clear", "kill") and isinstance(value, str):
                target = name if kind == "match" else value.lower().partition(".")[0]
                self._visible(target, stmt.line)
                if kind == "match":
                    for group in value:
                        for index in group:
                            self._visible(index, stmt.line)
                if target in self.symbols or target in self.aliases:
                    self._assigned(target, stmt.line)
                    if kind != "match" and "." not in value:
                        self.populated.discard(self._root(target))

    def _GdxStmt(self, stmt: ast.GdxStmt) -> None:
        self.expression(stmt.cond)
        for item in stmt.items:
            self._visible(item.target.lower(), stmt.line)
        if stmt.action == "unload":
            return
        if not stmt.items and stmt.action == "loadpoint":
            self.given.update(name for name, s in self.symbols.items() if s.kind in ("variable", "equation"))
        if stmt.action in ("load", "loaddc"):
            for item in stmt.items:
                name = item.target.lower()
                if name in self.aliases:
                    raise EvaluationError(
                        f"Cannot load alias {name!r}. Load the set {self._root(name)!r} instead", stmt.line)
                if name in self.external and self._mode("idcprotect", stmt.line):
                    raise EvaluationError(
                        f"Cannot load protected external input {name!r} at execution time (see $offIDCProtect)", stmt.line)
                if self._set(name):
                    for other, domain in self.over.items():
                        if other != name and other in self.populated and any(self._root(d) == name for d in domain):
                            raise EvaluationError(
                                f"Cannot load set {name!r} at execution time. It is the domain of {other!r}, "
                                "which already has data. Use $load at compile time", stmt.line)
        self._outputs(stmt.items, stmt.line)

    def _outputs(self, items: Sequence[Any], line: int) -> None:
        """Only compile-time data can define domain sets implicitly."""
        targets = {item.target.lower() for item in items}
        for item in items:
            name = item.target.lower()
            self._visible(name, line)
            inline = [d for d in getattr(item, "implicit", ()) if d]
            for domain in inline or self.fills.get(name, ()):
                if inline or domain not in targets and domain not in self.given:
                    raise EvaluationError(
                        f"Cannot define implicit set {domain!r} from {name!r} at execution time. "
                        "Use $load at compile time or load the set explicitly", line)
            self._assigned(name, line, loaded=True)

    def _EmbeddedCodeStmt(self, stmt: ast.EmbeddedCodeStmt) -> None:
        if stmt.block is None:
            return
        if self.implicit_off and stmt.block.language.lower() in ("python", ""):
            # Python can then change only listed targets, including projections.
            self._outputs(stmt.block.outputs, stmt.line)
            return
        # Python can construct output names dynamically. Connect can write an entire
        # container. Only execution can check subsequent labels against those sets.
        self.changed_sets.update(name for name, symbol in self.symbols.items() if symbol.kind == "set")
        # Implicit outputs can supply the domain of a listed output.
        body = stmt.block.body.lower()
        for name in body.replace("'", " ").replace('"', " ").split():
            if (root := self._root(name)) in self.symbols:
                self.given.add(root)
        if "gamswriter" in body:
            self.given.update(self.symbols)
        self._outputs(stmt.block.outputs, stmt.line)

    # -- expressions ----------------------------------------------------

    def expression(self, expr: Optional[ast.Expr], in_equation: bool = False, bare: bool = False) -> None:
        """Check every reference; ``bare`` allows symbols without their indices, as in a display."""
        todo: list[Optional[ast.Expr]] = [expr]  # not recursive: sums may be longer than the recursion limit
        while todo:
            node = todo.pop()
            if isinstance(node, ast.SymbolRef):
                self._reference(node, bare)
                if not in_equation:
                    self._use(node)
                if node.indices:
                    todo += self._parts(node.indices)
            elif isinstance(node, ast.BinaryOp):
                if self.acronyms and node.op in ORDER_ATTRS:
                    self._no_acronym(node, node.left, node.right)
                todo += (node.right, node.left)
            elif isinstance(node, ast.UnaryOp):
                if node.op != "not":
                    self._no_acronym(node, node.operand)
                todo.append(node.operand)
            elif isinstance(node, ast.DollarCond):
                todo += (node.expr, node.cond)
            elif isinstance(node, ast.AggregateExpr):
                self._control(node.domain, in_equation)
                todo.append(node.body)
            elif isinstance(node, ast.FuncCall):
                if node.name in WITHOUT_INDEX:
                    for arg in node.args:
                        if isinstance(arg, ast.SymbolRef):
                            self._visible(arg.name, arg.line)
                if node.name == "ord" and len(node.args) == 1:
                    self._ordered(node.args[0], "ord")
                todo += [arg for arg in reversed(node.args) if node.name not in WITHOUT_INDEX or not (
                    isinstance(arg, ast.SymbolRef) and not arg.indices)]

    def _parts(self, indices: Iterable[ast.IndexArg]) -> Iterator[ast.Expr]:
        """What index arguments evaluate: lags, and the sets that filter."""
        for arg in indices:
            if arg.lag_expr is not None:
                self._ordered(arg.expr, "a lag or lead")
                yield arg.lag_expr
            if isinstance(arg.expr, ast.SymbolRef) and arg.expr.indices:
                yield arg.expr

    def _domain_expressions(self, indices: Iterable[ast.IndexArg]) -> None:
        for expr in self._parts(indices):
            self.expression(expr, in_equation=True)

    def _control(self, domain: ast.DomainSpec, in_equation: bool = False) -> None:
        for index in self._index_names(domain.items, filters=True):
            self._visible(index, domain.line)
        for expr in self._parts(domain.items):
            self.expression(expr, in_equation)
        if not in_equation:
            for name in self._index_names(domain.items):
                self._need(name, domain.line)
        self.expression(domain.cond, in_equation)

    def _index_names(self, indices: Iterable[ast.IndexArg], filters: bool = False) -> Iterator[str]:
        """The sets of an index list; in d(i) that is i, and with ``filters`` d too."""
        for arg in indices:
            if isinstance(arg.expr, ast.SymbolRef):
                if filters or not arg.expr.indices:
                    yield arg.expr.name
                yield from self._index_names(arg.expr.indices, filters)

    def _use(self, ref: ast.SymbolRef) -> None:
        symbol = self.symbols.get(self._root(ref.name))
        if symbol is None or symbol.kind == "set" and ref.attr is not None:
            return
        if symbol.kind == "set" or symbol.kind == "parameter" and ref.attr is None or ref.attr in SOLUTION_ATTRS:
            self._need(ref.name, ref.line, ref.attr)

    def _is_given(self, name: str, line: int) -> bool:
        if name in self.given or name == UNIVERSE:
            return True
        if self._mode("implicitassign", line):
            self.given.add(name)
            return True
        return False

    def _need(self, name: str, line: int, attr: Optional[str] = None) -> None:
        root = self._root(name)
        symbol = self.symbols.get(root)
        if symbol is None or self._is_given(root, line):
            return
        if symbol.kind in ("variable", "equation"):
            raise EvaluationError(
                f"{name}.{attr} is used, but {symbol.kind} {name!r} has no values yet (GAMS error 141): no assignment and no "
                "solve of a model with it stands before this line", line)
        what = "no elements" if symbol.kind == "set" else "no values"
        raise EvaluationError(
            f"{symbol.kind.capitalize()} {name!r} is declared, but has {what} at this point (GAMS error 141). {self._advice(root)}",
            line)

    def _advice(self, name: str) -> str:
        symbol = self.symbols[name]
        where = "elements" if symbol.kind == "set" else "a value"
        text = f"Give it {where} in its declaration, or assign or load it before this line"
        if symbol.comma:
            text += "; a comma in a text without quotes also ends the declaration of a symbol before its data"
        return text

    def _ordered(self, expr: ast.Expr, what: str) -> None:
        if not isinstance(expr, ast.SymbolRef) or expr.attr is not None:
            return
        root = self._root(expr.name)
        if root in self.dynamic and self._mode("order", expr.line):
            raise EvaluationError(
                f"{what[0].upper()}{what[1:]} needs a set with a fixed order, but the elements of {expr.name!r} are assigned by the program (GAMS "
                f"error 198). Use the set that {expr.name!r} was chosen from, or $offOrder if the order of assignment is meant",
                expr.line)

    def _no_acronym(self, node: ast.Expr, *operands: ast.Expr) -> None:
        for operand in operands:
            if isinstance(operand, ast.SymbolRef) and operand.name in self.acronyms:
                raise EvaluationError(
                    f"Acronym {operand.name!r} has no numerical value: only = and <> can be used with it, not "
                    f"{getattr(node, 'op', '')!r}", node.line)

    def _visible(self, name: str, line: int) -> None:
        # The runtime still diagnoses unknown builtins and other names. Catch declarations
        # further down here, before the data pass makes them visible to earlier statements.
        if (name in self.names and name not in self.symbols and name not in self.aliases
                and name not in self.models and name not in self.others and name not in self.acronyms):
            raise EvaluationError(f"Undeclared symbol {name!r} (GAMS error 140). Declare it before this line", line)

    def check_labels(self, position: int, ctx: ExecutionContext) -> None:
        """Check literals against sets as they stand at this point in the data pass."""
        for name, domain, label, line in self.labels.get(position, ()):
            symbol = ctx.sets.get(domain)
            if symbol is not None and (label,) not in symbol.element_set:
                raise EvaluationError(
                    f"Domain violation for {name!r}: {label!r} is not a member of set {domain!r} (GAMS error 170)", line)

    def _reference(self, ref: ast.SymbolRef, bare: bool = False) -> None:
        """Number and sets of the indices against the declaration."""
        self._visible(ref.name, ref.line)
        for index in self._index_names(ref.indices, filters=True):
            self._visible(index, ref.line)
        symbol = self.symbols.get(self._root(ref.name))
        if symbol is None or symbol.domain is None or not ref.indices and (not symbol.domain or bare or symbol.kind == "set"):
            return
        found: list[tuple[list[str], str]] = []  # per position the sets that restrict it, and the index as written
        literals = []
        for arg in ref.indices:
            if isinstance(arg.expr, ast.StringLit):
                literals.append((len(found), arg.expr.value))
            here = self._restricted(arg)
            if here is None:
                return
            found += here
        declared = symbol.domain
        written = f"{ref.name}({','.join(declared)})"
        if len(found) != len(declared):
            raise EvaluationError(
                f"Index arity mismatch for {ref.name!r}: expected {len(declared)}, got {len(found)} (GAMS error 148)"
                + (f". It is declared as {written}" if declared else ", since it is a scalar"), ref.line)
        if self._mode("uni", ref.line):
            return
        for offset, label in literals:
            root = self._root(declared[offset])
            if root != UNIVERSE and root not in self.changed_sets and root in self.symbols:
                self.labels.setdefault(self.position, []).append((ref.name, root, fold_label(label), ref.line))
        for (sets, index), wanted in zip(found, declared):
            if self._any_fits(sets, wanted):
                continue
            advice = f"Use {wanted!r}, an alias or a subset of it"
            if len(found) > 1 and self._permuted([sets for sets, _ in found], declared):
                advice = "The indices seem to be in the wrong order"
            raise EvaluationError(
                f"Domain violation for {ref.name!r}: it is declared over {wanted!r}, but {index!r} is used here (GAMS error 171). "
                f"{advice}: the declaration is {written}", ref.line)

    def _any_fits(self, sets: list[str], declared: str) -> bool:
        return not sets or any(self._fits(name, declared) for name in sets)

    def _permuted(self, found: list[list[str]], declared: list[str]) -> bool:
        left = list(declared)
        for sets in found:
            fit = next((d for d in left if self._any_fits(sets, d)), None)
            if fit is None:
                return False
            left.remove(fit)
        return True

    def _restricted(self, arg: ast.IndexArg) -> Optional[list[tuple[list[str], str]]]:
        """Per position of an index the sets that restrict it, none for a label, and its text: in x(sub(i)) sub and i."""
        if not isinstance(arg.expr, ast.SymbolRef):
            return [([], repr(getattr(arg.expr, "value", "")))]
        sets = self._positions(arg.expr.name)
        if not arg.expr.indices:
            return None if sets is None else [([name], arg.expr.name) for name in sets]
        out: list[tuple[list[str], str]] = []
        for inner in arg.expr.indices:
            here = self._restricted(inner)
            if here is None:
                return None
            out += here
        if sets is not None and len(sets) == len(out):
            out = [(within and [*within, name], index) for (within, index), name in zip(out, sets)]
        return out
