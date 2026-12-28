"""Index positions of symbols that are declared without a domain, as the text of a program gives them.

GAMS learns the dimension of ``Set s;`` from the data and from every use of ``s``, and it does so
while compiling: neither the place of the use nor emptying the symbol later matters.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional, Sequence

from opengams.gdx.model import domain_dimension
from opengams.lang import ast_nodes as ast
from opengams.lang.compile_check import WITHOUT_INDEX
from opengams.lang.parser import MATCH_EXPR, SET_REFERENCE

_ELEMENT_ATTRS = ("te", "tn")  # which a set of any dimension has


class Dimensions:
    """``find`` tells what the statements and compile-time loads of ``program`` say about a symbol."""

    def __init__(self, program: ast.Program) -> None:
        self._kinds: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._domains: dict[str, list[str]] = {}
        self._keys: dict[str, Sequence[str]] = {}  # one key of the data
        self._sizes: dict[str, int] = {}
        self._hosts: list[tuple[str, list[ast.IndexArg]]] = []  # references with indices
        self._ordered: set[str] = set()  # sets with a use that needs one dimension
        self._found: dict[str, Optional[int]] = {}
        nodes = [node for stmt in program.statements for node in ast.walk(stmt)]
        for node in nodes:
            self._declared(node)
        for node in nodes:
            if isinstance(node, ast.AliasDecl):
                for names in node.groups:
                    root = next((name for name in names if name in self._kinds or name in self._aliases), names[0])
                    self._aliases.update((name, root) for name in names if name != root and name not in self._kinds)
        for load in program.loads:
            if not load.symbol.open_dim:
                self._sizes.setdefault(load.name, load.symbol.dim)
        self._used(nodes)

    def _declared(self, node: ast.Node) -> None:
        kind = {ast.SetDeclItem: "set", ast.ScalarDeclItem: "par", ast.ParamDeclItem: "par", ast.TableDecl: "par",
                ast.VarDeclItem: "var", ast.EqDeclItem: "equ"}.get(type(node))
        if kind is None:
            return
        name, domain = node.name, getattr(node, "domain", ())  # type: ignore[attr-defined]
        self._kinds.setdefault(name, kind)
        if domain:
            self._domains.setdefault(name, ["*" if d == name else d for d in domain])
            self._ordered.update(domain)
        elif isinstance(node, ast.ScalarDeclItem):
            self._sizes[name] = 0
        elif node.has_data:  # type: ignore[attr-defined]
            if isinstance(node, ast.SetDeclItem):
                keys: Iterable[Any] = (entry.key for entry in node.elements)
            elif isinstance(node, (ast.VarDeclItem, ast.EqDeclItem)):
                keys = (entry[0] for entry in node.initial_attrs)
            else:
                keys = node.data  # type: ignore[attr-defined]
            key = next(iter(keys), None)
            if key is not None:
                self._keys.setdefault(name, key)
            elif not isinstance(node, ast.TableDecl):  # "/ /"
                self._sizes.setdefault(name, int(kind == "set"))

    def _used(self, nodes: list[ast.Node]) -> None:
        bare: set[int] = set()  # references to a symbol as a whole
        plain: list[ast.SymbolRef] = []
        for node in nodes:
            if isinstance(node, ast.SymbolRef):
                if node.indices:
                    if node.attr not in _ELEMENT_ATTRS:  # s.te(s) tells nothing about s
                        self._hosts.append((self._root(node.name), node.indices))
                else:
                    plain.append(node)
            elif isinstance(node, ast.FuncCall) and node.name in WITHOUT_INDEX:
                bare.update(map(id, node.args))
                if node.name != "card":
                    self._ordered.update(arg.name for arg in node.args if isinstance(arg, ast.SymbolRef))
            elif isinstance(node, (ast.DisplayStmt, ast.AbortStmt)):
                bare.update(map(id, node.items))
            elif isinstance(node, ast.PutItem):
                bare.add(id(node.expr))
            elif isinstance(node, ast.IndexArg):
                if isinstance(node.expr, ast.SymbolRef) and (node.lag or node.lag_expr is not None):
                    self._ordered.add(node.expr.name)
            elif isinstance(node, ast.EqDef):
                if node.indices:
                    self._hosts.append((node.name, node.indices))
                else:
                    self._sizes.setdefault(node.name, 0)
            elif isinstance(node, ast.ForStmt):
                self._sizes.setdefault(node.var_name, 0)
            elif isinstance(node, ast.SolveStmt):
                self._sizes.setdefault(node.objective.lower(), 0)
        for ref in plain:
            root = self._root(ref.name)
            if self._kinds.get(root) == "set":
                if ref.attr is not None and ref.attr not in _ELEMENT_ATTRS:
                    self._ordered.add(root)
            elif id(ref) not in bare:
                self._sizes.setdefault(root, 0)
        self._ordered = {self._root(name) for name in self._ordered}

    def _root(self, name: str) -> str:
        while name in self._aliases:
            name = self._aliases[name]
        return name

    def find(self, name: str) -> Optional[int]:
        """Index positions of ``name``, or None if the text leaves them open."""
        name = self._root(name.lower())
        if name not in self._found:
            self._found[name] = None  # for uses that depend on each other
            self._found[name] = self._find(name)
        return self._found[name]

    def _stated(self, name: str) -> Optional[int]:
        """By the declaration, data or loads, without looking at any use."""
        if name in self._domains:
            return domain_dimension(self._domains[name], self._size_and_domain)
        if name in self._keys:
            return sum(map(self._width, self._keys[name]))
        return self._sizes.get(name)

    def _size_and_domain(self, name: str) -> tuple[int, Sequence[str]]:
        name = self._root(name)
        return (0, self._domains[name]) if name in self._domains else (self.find(name) or 1, ())

    def _find(self, name: str) -> Optional[int]:
        stated = self._stated(name)
        if stated is not None:
            return stated
        for host, indices in self._hosts:
            if host == name:
                return self._arity(indices)
        if self._kinds.get(name) != "set":
            return None
        if name in self._ordered:
            return 1
        for host, indices in self._hosts:
            here = [arg for arg in indices if isinstance(arg.expr, ast.SymbolRef) and not arg.expr.indices
                    and self._root(arg.expr.name) == name]
            if here:  # p(s) takes what the other indices of p leave
                whole = self._stated(host)
                rest = 0 if whole is None else whole - self._arity([arg for arg in indices if arg not in here])
                return max(rest // len(here), 1)
        return None

    def _arity(self, indices: Iterable[ast.IndexArg]) -> int:
        return sum(1 if not isinstance(arg.expr, ast.SymbolRef) else self._arity(arg.expr.indices) if arg.expr.indices
                   else self.find(arg.expr.name) or 1 for arg in indices)

    def _width(self, part: str) -> int:
        """Of one entry of a key in the data, which may refer to sets."""
        if part.startswith(SET_REFERENCE):
            return self.find(part[len(SET_REFERENCE):]) or 1
        return self._tree_width(json.loads(part[len(MATCH_EXPR):])) if part.startswith(MATCH_EXPR) else 1

    def _tree_width(self, node: Any) -> int:
        if node[0] == "lit":
            return len(node[1][0]) if node[1] else 1
        if node[0] == "set":
            return self.find(node[1]) or 1
        if node[0] == "union":
            return self._tree_width(node[1][0])
        return self._tree_width(node[1]) + self._tree_width(node[2])
