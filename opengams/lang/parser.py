"""Recursive-descent parser for the GAMS algebraic modeling language."""

from __future__ import annotations

import csv
import itertools
import json
import logging
import math
import re
from array import array
from contextlib import suppress
from typing import Any, Collection, Iterable, Iterator, Mapping, NoReturn, Optional, Sequence

from opengams.errors import LexError, NotSupportedError, ParseError, SourceError, nesting
from opengams.gdx.exchange import LoadItem
from opengams.gdx.model import EPS, NA, UNDF, fold_label, is_eps as _is_eps, is_na
from opengams.lang import ast_nodes as ast
from opengams.lang.arith import ACRONYM, FUNCTIONS, mul
from opengams.lang.ctexpr import LOGICAL, WORD_RELATIONS, CTExpr, CTExprError
from opengams.lang.preprocessor import DataSwitches
from opengams.lang.symbols import APOSTROPHE, RESERVED_VALUES, SUFFIXED, TABLE_ENDS, begins_cell, no_table
from opengams.lang.lexer import PreprocessedSource, Token, preprocess_gams, tokenize


DECL_KEYWORDS = {
    "set", "sets",
    "alias",
    "scalar", "scalars",
    "parameter", "parameters",
    "table",
    "variable", "variables",
    "free", "positive", "nonnegative", "negative", "nonpositive", "binary", "integer",
    "sos1", "sos2", "semicont", "semiint",
    "equation", "equations",
    "model", "models",
    "solve",
    "display",
    "option", "options",
    "loop",
    "if",
    "while",
    "for",
    "abort",
    "execute_unload", "execute_load", "execute_loaddc", "execute_loadpoint", "execute_loadhandle", "execute",
    "singleton", "acronym", "acronyms", "file", "files", "repeat", "break", "continue",
    "put", "puttl", "puttitle", "puthd", "putheader", "putclose", "putpage", "put_utility", "put_utilities",
}
PUT_ACTIONS = {
    "put": "put", "puttl": "puttl", "puttitle": "puttl", "puthd": "puthd", "putheader": "puthd",
    "putclose": "putclose", "putpage": "putpage", "putclear": "putclear", "putfmcl": "putclear", "put_utility": "put_utility", "put_utilities": "put_utility",
}
# Attributes of set elements and identifiers that take no index: the "(" after them starts another put item
UNINDEXED_ATTRS = {"tl", "ts"}

VAR_TYPE_KEYWORDS = {
    "free", "positive", "nonnegative", "negative", "nonpositive", "binary", "integer", "sos1", "sos2", "semicont", "semiint",
}
AGGREGATE_FUNCS = {"sum", "prod", "smin", "smax"}
PROBLEM_TYPES = {"lp", "mip", "rmip", "nlp", "qcp", "dnlp", "minlp", "miqcp", "mcp", "cns", "rminlp", "rmiqcp"}
KNOWN_PROBLEM_TYPES = {"mpec", "rmpec", "emp"}  # of GAMS, but not of OpenGAMS


# An unquoted Windows file name, set off by blanks. A POSIX folder substituted into it brings its own "/"
_UNQUOTED_PATH = re.compile(r"""/[ \t]+([^\s'",;]*\\[^\s'",;]*)[ \t]+/(?=[ \t]*(?:[;,\n]|\Z))""")

# Names of values: as names of symbols they would be read as the value
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}")
_DECLARATIONS = (
    ast.SetDecl, ast.AliasDecl, ast.AcronymDecl, ast.FunctionDecl, ast.FileDecl, ast.ScalarDecl, ast.ParamDecl,
    ast.TableDecl, ast.VarDecl, ast.EqDecl, ast.EqDef, ast.ModelDecl,
)
END_KEYWORDS = frozenset({"endif", "endloop", "endwhile", "endfor"})

# Switches that change the meaning of data or statements in ways the runtime does not implement yet.
_UNIMPLEMENTED_MODES = {
    "warning": "$onwarning is not supported: domain and compile errors are not downgraded to warnings",
}


def parse_gams(
    source: str,
    base_dir: Optional[str] = None,
    allow_file_io: bool = True,
    *,
    filename: Optional[str] = None,
    allow_exec: bool = False,
    gams_args: Optional[Mapping[str, str]] = None,
    applied: Optional[Collection[str]] = None,
) -> ast.Program:
    """Parse GAMS source text into a Program AST."""
    pre = preprocess_gams(
        source,
        base_dir=base_dir,
        allow_file_io=allow_file_io,
        filename=filename,
        allow_exec=allow_exec,
        gams_args=gams_args,
        applied=applied,
    )
    _reject_unsupported(pre)
    try:
        parser = GAMSParser(tokenize(pre), pre)
        with nesting(lambda: parser.tokens[parser.statement].line):
            return parser.parse_program()
    except (LexError, NotSupportedError, ParseError) as exc:
        raise exc.locate(pre.source_map.origin(exc.line))


def _reject_unsupported(pre: PreprocessedSource) -> None:
    """Refuse sources whose switches would otherwise be silently lost."""
    for line, name, value in pre.modes.events:
        if value and name in _UNIMPLEMENTED_MODES:
            raise ParseError(_UNIMPLEMENTED_MODES[name], line, 1).locate(
                pre.source_map.origin(line)
            )


def _describe(tok: Token) -> str:
    """A token as an error message names it."""
    if tok.kind in ("EOF", "NEWLINE"):
        return "the end of the file" if tok.kind == "EOF" else "the end of the line"
    return {"STRING": "the quoted string " + repr(tok.value), "CODE": "embedded code", "PUTBLOCK": "a put block"}.get(
        tok.kind, repr(tok.value))


class GAMSParser:
    def __init__(self, tokens: list[Token], pre: PreprocessedSource) -> None:
        self.tokens = tokens
        self.pre = pre
        self.pos = 0
        self.declared: set[str] = set()  # a declared symbol wins over a built-in function of its name
        self.statement = 0  # position of the statement being parsed
        self.without_value: dict[str, str] = {}  # the variables and equations among them, with their kind
        self.dims: dict[str, int] = {}  # of the sets and parameters declared so far, as far as the source tells
        self.set_names: set[str] = set()
        self.files: set[str] = set()
        self.functions: dict[str, str] = {}  # declared name -> library.function
        self.acronyms: dict[str, float] = {}  # name -> value, numbered in the order of declaration
        self._comma_parens: set[int] = set()  # "(" tokens with a "," directly inside
        stack: list[int] = []
        for index, token in enumerate(tokens):
            if token.kind == "PUNCT":
                if token.value == "(":
                    stack.append(index)
                elif token.value == ")" and stack:
                    stack.pop()
                elif token.value == "," and stack:
                    self._comma_parens.add(stack[-1])

    # ------------------------------------------------------------------
    # Token navigation helpers
    # ------------------------------------------------------------------

    def peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        tok = self.tokens[idx]
        if tok.kind == "STRAY":
            raise LexError("Unterminated string literal" if tok.value in "'\"" else f"Unexpected character {tok.value!r}",
                           tok.line, tok.col)
        return tok

    def peek_non_nl(self) -> Token:
        """The next token that is not a NEWLINE."""
        tok = self.tokens[self.pos]
        return self.peek(1) if tok.kind == "NEWLINE" else tok  # the lexer emits no two NEWLINEs in a row

    def _at(self, value: str) -> bool:
        """Whether the next token on this line is the punctuation or operator ``value``."""
        tok = self.peek()
        return tok.value == value and tok.kind in ("PUNCT", "OP")

    def _ends_statement(self) -> bool:
        tok = self.peek()
        return tok.kind in ("EOF", "PUTBLOCK", "CODE") or (tok.kind == "PUNCT" and tok.value in (";", ")"))

    def _on_end(self, line: int) -> bool:
        """Whether $onEnd alternative block syntax is active at ``line``."""
        return bool(self.pre.modes.at("end", line))

    def _at_keyword(self) -> bool:
        """Whether a reserved word follows, which ends a statement that lacks its ';'."""
        tok = self.peek()
        if tok.kind != "IDENT" or (self.peek(1).value == "." and tok.value.lower() == "file"):
            return False
        low = tok.value.lower()
        if low in ("else", "elseif", "until") or self._next_statement(tok):
            return True
        return self._on_end(tok.line) and low in END_KEYWORDS

    def skip_newlines(self) -> None:
        while self.pos < len(self.tokens) and self.tokens[self.pos].kind == "NEWLINE":
            self.pos += 1

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        if self.pos < len(self.tokens) - 1:
            self.pos += 1
        return tok

    def match(self, kind: str, value: Optional[str] = None, skip_nl: bool = True) -> Optional[Token]:
        if skip_nl:
            self.skip_newlines()
        tok = self.peek()
        if tok.kind != kind:
            return None
        if value is not None and tok.value.lower() != value.lower():
            return None
        return self.advance()

    def expect(self, kind: str, value: Optional[str] = None, skip_nl: bool = True) -> Token:
        tok = self.match(kind, value, skip_nl=skip_nl)
        if tok is None:
            got = self.peek()
            exp = repr(value) if value else {"IDENT": "a name", "NUMBER": "a number", "STRING": "a quoted string"}[kind]
            raise ParseError(f"expected {exp} but found {_describe(got)}", got.line, got.col)
        return tok

    def consume_optional_semicolon(self) -> None:
        self.skip_newlines()
        if self.peek().kind == "PUNCT" and self.peek().value == ";":
            self.advance()

    # ------------------------------------------------------------------
    # Top-level program & statements
    # ------------------------------------------------------------------

    def parse_program(self) -> ast.Program:
        stmts: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                continue
            stmts.append(self.parse_statement())
        return ast.Program(
            line=1,
            title=self.pre.title,
            statements=stmts,
            source=self.pre.text,
            source_map=self.pre.source_map,
            modes=self.pre.modes,
            loads=self.pre.loads,
            env=self.pre.env,
            values_read=self.pre.values_read,
            labels=self.pre.labels,
            names=self.pre.names,
            aborted_no_error=self.pre.aborted_no_error,
            compile_log=list(self.pre.log),
            python=self.pre.python,
        )

    def parse_statement(self) -> ast.Statement:
        self.skip_newlines()
        self.statement = self.pos
        tok = self.peek()
        if tok.kind == "CODE":
            self.advance()
            self.consume_optional_semicolon()
            return ast.EmbeddedCodeStmt(line=tok.line, block=self.pre.code_blocks[tok.line])
        if tok.kind == "PUTBLOCK":
            self.advance()
            self.consume_optional_semicolon()
            return ast.PutBlockStmt(line=tok.line, lines=self.pre.put_blocks[tok.line])
        if tok.kind != "IDENT":
            raise ParseError(f"Unexpected {_describe(tok)} at start of statement", tok.line, tok.col)

        kw = tok.value.lower()

        if self._on_end(tok.line) and kw in END_KEYWORDS:
            raise ParseError(f"Unexpected {tok.value!r} without matching opening block", tok.line, tok.col)
        if self._on_end(tok.line) and kw in ("else", "elseif"):
            raise ParseError(f"Unexpected {tok.value!r} without matching 'if' block", tok.line, tok.col)

        if kw in PUT_ACTIONS:
            return self.parse_put_stmt()
        if kw == "singleton":
            self.advance()
            nxt = self.peek_non_nl()
            if nxt.value.lower() not in ("set", "sets"):
                raise ParseError(f"Expected 'Set(s)' after 'singleton', got {nxt.value!r}", nxt.line, nxt.col)
            self.skip_newlines()
            return self.parse_set_decl(singleton=True)
        if kw in ("acronym", "acronyms"):
            return self.parse_acronym_decl()
        if kw in ("file", "files") and self.peek(1).value != ".":  # "file.pw = 80;" sets the current file
            return self.parse_file_decl()
        if kw == "repeat":
            return self.parse_repeat_stmt()
        if kw in ("break", "continue"):
            return self.parse_jump_stmt()
        if kw in ("set", "sets"):
            return self.parse_set_decl()
        if kw == "alias":
            return self.parse_alias_decl()
        if kw in ("scalar", "scalars"):
            return self.parse_scalar_decl()
        if kw in ("parameter", "parameters"):
            return self.parse_param_decl()
        if kw == "table":
            name = self._name_after_table()
            if kind := self.without_value.get(name):
                try:
                    return self._levels_table(tok.line, kind)
                except ParseError as exc:
                    raise ParseError(
                        f"This is the table of a {kind}, since {name!r} is declared as one, so its last labels "
                        f"are attributes (l, m, lo, up, ...): {exc.message}", exc.line) from exc
            table = self.parse_table_decl()
            return self._set_table(table) if table.name in self.set_names else table
        if kw in ("variable", "variables") or kw in VAR_TYPE_KEYWORDS:
            return self.parse_var_decl()
        if kw in ("equation", "equations"):
            return self.parse_eq_decl()
        if kw in ("model", "models"):
            return self.parse_model_decl()
        if kw == "solve":
            return self.parse_solve_stmt()
        if kw == "display":
            return self.parse_display_stmt()
        if kw in ("option", "options"):
            return self.parse_option_stmt()
        if kw == "loop":
            return self.parse_loop_stmt()
        if kw == "if":
            return self.parse_if_stmt()
        if kw == "while":
            return self.parse_while_stmt()
        if kw == "for":
            return self.parse_for_stmt()
        if kw == "abort":
            return self.parse_abort_stmt()
        if kw in ("function", "functions") and self.peek(2 if self.peek(1).kind == "NEWLINE" else 1).kind == "IDENT":
            return self.parse_function_decl()
        if kw in ("execute_unload", "execute_load", "execute_loaddc", "execute_loadpoint", "execute_loadhandle"):
            return self.parse_gdx_stmt()
        if kw == "execute" or kw == "executetool" and (  # not a reserved word, so it can also be a symbol
                self.peek(1).kind == "STRING"
                or self.peek(1).value == "." and self.peek(2).value.lower() in ("checkerrorlevel", "async")):
            return self.parse_execute_stmt()

        # Otherwise: either an Equation Definition (`name(i).. lhs =e= rhs;`)
        # or an Assignment (`name(i) = expr;` / `x.up(i,j) = expr;`).
        if self._looks_like_eq_def():
            return self.parse_eq_def()
        return self.parse_assign_stmt()

    def _starts_statement(self) -> bool:
        """Whether an assignment or equation definition follows, rather than another item of a list."""
        depth = 0
        for tok in itertools.islice(self.tokens, self.pos, None):
            if tok.kind in ("NEWLINE", "EOF") or (tok.value in (";", ",") and not depth):
                return False
            depth += {"(": 1, ")": -1}.get(tok.value, 0) if tok.kind == "PUNCT" else 0
            if not depth and tok.kind == "OP" and tok.value in ("=", "..", "$"):
                return True
        return False

    def _looks_like_eq_def(self) -> bool:
        """Scan ahead to see if '..' appears before '=' or ';' at depth 0."""
        idx = self.pos
        depth = 0
        while idx < len(self.tokens):
            t = self.tokens[idx]
            if t.kind == "EOF":
                return False
            if t.kind == "PUNCT" and t.value == "(":
                depth += 1
            elif t.kind == "PUNCT" and t.value == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                if t.kind == "OP" and t.value == "..":
                    return True
                if t.kind == "OP" and t.value == "=":
                    return False
                if t.kind == "PUNCT" and t.value == ";":
                    return False
            idx += 1
        return False

    # ------------------------------------------------------------------
    # Declaration helpers
    # ------------------------------------------------------------------

    def _parse_optional_domain(self) -> tuple[list[str], list[int]]:
        """Parse optional (i, j<, k) domain list on the current item (without crossing newline).

        Returns ``(domain_names, implicit_positions)`` where ``implicit_positions`` are 0-based
        indices into ``domain_names`` that carried the domain-defining ``<`` suffix.
        """
        first = self.tokens[self.pos]  # or the text, which may start with any character
        if first.kind == "PUNCT" and first.value == "(":
            self.advance()
            dom: list[str] = []
            implicit: list[int] = []
            while True:
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ")":
                    if dom:
                        raise ParseError("A set name is missing after ',' in the domain", self.peek().line, self.peek().col)
                    self.advance()
                    break
                if self.peek().kind == "OP" and self.peek().value == "*":
                    star_tok = self.advance()
                    if self.match("OP", "<", skip_nl=False):
                        raise ParseError("Cannot implicitly define the universal set '*<'", star_tok.line, star_tok.col)
                    dom.append("*")
                else:
                    t = self.expect("IDENT")
                    if self.match("OP", "<", skip_nl=False):
                        implicit.append(len(dom))
                        self.declared.add(t.value.lower())
                    dom.append(t.value.lower())
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ",":
                    self.advance()
                    continue
                if self.peek().kind == "PUNCT" and self.peek().value == ")":
                    self.advance()
                    break
                raise ParseError(f"Expected ',' or ')' in domain, got {self.peek().value!r}", self.peek().line, self.peek().col)
            if len(dom) > 20:
                raise ParseError(f"{len(dom)} indices in one domain, but GAMS allows 20", first.line, first.col)
            return dom, implicit
        return [], []

    def _read_description_until_delim(self, stop_on_slash: bool = True) -> str:
        """Read optional GAMS description (quoted string or unquoted text until newline, ',', ';', or '/')."""
        tok = self.tokens[self.pos]
        if tok.kind == "STRING":
            self.advance()
            return tok.value
        dots = tok.value == ".." and self.tokens[self.pos + 1].value not in (".", "..")  # "..." is seen in texts
        if tok.kind == "OP" and (tok.value == "=" or dots):  # GAMS User's Guide, "Text"
            raise ParseError(
                f"explanatory text cannot start with {tok.value!r}; is a ';' missing before this statement?", tok.line, tok.col)

        parts: list[str] = []
        while self.pos < len(self.tokens):
            t = self.tokens[self.pos]  # not peek(), which refuses "j's" and "O&M"
            if t.kind in ("NEWLINE", "EOF"):
                break
            if t.kind == "PUNCT" and t.value in (",", ";"):
                break
            if stop_on_slash and t.kind == "OP" and t.value == "/":
                break
            parts.append(t.value)
            self.advance()
        return " ".join(parts).strip()

    def _switches(self, first_line: int, raw: str) -> DataSwitches:
        """The switches for the data ``raw`` that start in ``first_line``."""
        if not raw.strip() and not self.pre.modes.at("empty", first_line):
            raise ParseError("Empty data statement: not allowed after $offEmpty (GAMS error 460)", first_line)
        return DataSwitches.of(self.pre.modes, first_line, raw)

    def _extract_slash_block(self, constants: bool = False) -> str:
        """Consume a '/ ... /' data block and return the raw text inside the slashes.

        ``constants``: the block may hold expressions in brackets, where "/" divides.
        """
        slash_tok = self.expect("OP", "/", skip_nl=True)
        start_off = slash_tok.raw_offset + 1

        # Scan raw text from start_off until matching unquoted '/'
        src = self.pre.text
        n = len(src)
        i = start_off
        while i < n and src[i] != "/":
            if constants and src[i] in "[{" and (bracket := _BRACKETS.match(src, i)):
                i = bracket.end()
                continue
            if src[i] in "'\"" and not APOSTROPHE.match(src, i):  # skip quoted text; an apostrophe without a partner in its line is just that
                end = src.find("\n", i)
                i = max(src.find(src[i], i + 1, n if end < 0 else end), i)
            i += 1
        if i >= n:
            raise ParseError("Unterminated '/' data block", slash_tok.line, slash_tok.col)

        raw_inner = src[start_off:i]
        end_off = i  # position of closing '/'

        # Advance token pointer past the closing '/'
        while self.pos < len(self.tokens):
            t = self.tokens[self.pos]
            if t.raw_offset > end_off or t.kind == "EOF":
                break
            self.pos += 1
        return raw_inner

    # ------------------------------------------------------------------
    # Sets & Aliases
    # ------------------------------------------------------------------

    def parse_set_decl(self, singleton: bool = False) -> ast.SetDecl:
        kw = self.advance()
        if self.peek_non_nl().value.lower() == "table":
            self.skip_newlines()
            self.set_names.add(self._name_after_table())
            return self._set_table(self.parse_table_decl(), singleton)
        items: list[ast.SetDeclItem] = []

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                break
            if tok.kind == "PUNCT" and tok.value == ",":
                self.advance()
                continue
            if items and self._next_statement(tok):
                break

            name_tok = self._expect_name()
            domain, implicit_domains = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)

            elements: list[ast.SetEntry] = []
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                data_line = self.peek_non_nl().line
                raw = self._extract_slash_block()
                switches = self._switches(data_line, raw)
                dim = self._dimension(name_tok.value, domain, "set")
                elements = _parse_set_data(
                    _undelimited(raw, dim, switches, "set", data_line), data_line, switches=switches)
                has_data = True
                if not domain and elements and not any(
                    p.startswith((SET_REFERENCE, MATCH_EXPR)) for p in elements[0].key
                ):
                    self.dims[name_tok.value.lower()] = len(elements[0].key)
            else:
                self._dimension(name_tok.value, domain, "set")

            items.append(
                ast.SetDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    elements=elements,
                    has_data=has_data,
                    singleton=singleton,
                    implicit_domains=implicit_domains,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        self._refuse_empty(kw, items)
        self.set_names.update(item.name for item in items)
        return ast.SetDecl(line=kw.line, items=items)

    def _name_after_table(self) -> str:
        """The name a table statement declares, without reading it."""
        after = (t for t in itertools.islice(self.tokens, self.pos + 1, None) if t.kind != "NEWLINE")
        return next(after).value.lower()

    @staticmethod
    def _set_table(table: ast.TableDecl, singleton: bool = False) -> ast.SetDecl:
        """Set Table s(i,j): the nonzero cells are the elements."""
        elements = [
            ast.SetEntry(line=line, key=key, remove=not value and key not in table.eps_keys)
            for (key, value), line in zip(table.data.items(), table.lines)]
        return ast.SetDecl(line=table.line, items=[ast.SetDeclItem(
            line=table.line, name=table.name, domain=table.domain, description=table.description, elements=elements,
            has_data=table.has_data, singleton=singleton, implicit_domains=table.implicit_domains)])

    @staticmethod
    def _refuse_empty(kw: Token, items: Sequence[Any], what: str = "") -> None:
        if not items:
            raise ParseError(f"Empty {what or kw.value} declaration: a name is missing", kw.line, kw.col)

    def _dimension(self, name: str, domain: list[str], kind: str) -> int:
        """Labels per record of a symbol with this domain, or as it was declared before; 0 for a scalar or if unknown."""
        name = name.lower()
        if domain or name not in self.dims:
            unknown = 1 if kind == "set" else 0
            self.dims[name] = sum(self.dims.get(d, 1) for d in domain if d != name) + domain.count(name) or unknown
        return self.dims[name]

    def _expect_name(self) -> Token:
        """The name of a symbol being declared."""
        if self.peek_non_nl().value.lower() in self.declared:
            # "x.up(i) = 5" would pass for x and its text; the first name and one after a comma cannot start a statement
            before = (self.tokens[k] for k in range(self.statement, self.pos))
            first = all(t.kind == "NEWLINE" or t.value.lower() in DECL_KEYWORDS for t in before)
            last = next(t for k in range(self.pos - 1, -1, -1) if (t := self.tokens[k]).kind != "NEWLINE")
            if not first and last.value != ",":
                self._reject_statement(in_list=True)
        tok = self.expect("IDENT")
        name = tok.value.lower()
        if name in RESERVED_VALUES:
            raise ParseError(
                f"{tok.value!r} is a reserved word in GAMS and stands for a value, so it cannot name a symbol. "
                "Choose another name", tok.line, tok.col)
        if not _IDENTIFIER.fullmatch(name):
            raise ParseError(
                f"{tok.value[:70]!r} is not a valid name: a letter from a to z comes first, then letters, digits or underscores, "
                "63 characters at most", tok.line, tok.col)
        self.declared.add(name)
        return tok

    def _reject_statement(self, at: Optional[int] = None, in_list: bool = False) -> None:
        """Refuse a complete assignment or equation definition where a list goes on: it would be lost.

        ``in_list``: of declarations, where what cannot be meant as an assignment is a name with its text.
        """
        start = self.pos
        self.pos = start if at is None else at
        try:
            self.skip_newlines()
            first = self.peek()
            stmt = self.parse_eq_def() if self._looks_like_eq_def() else self.parse_assign_stmt()
            complete = self.tokens[self.pos - 1].value in (";", "\n") or self._ends_statement() or self._at_keyword()
            if in_list and isinstance(stmt, ast.AssignStmt) and (
                stmt.target.attr is None and stmt.target.name in self.without_value  # those are assigned by attribute
                or isinstance(stmt.cond, ast.NumberLit)  # "price $2010 = 100"
                or any(isinstance(a.expr, ast.SymbolRef) and a.expr.name not in self.declared  # "price (USD) = cost"
                       for a in stmt.target.indices)
            ):
                complete = False
        except SourceError:
            complete = False
        self.pos = start
        if complete:
            raise ParseError(f"missing ';' before {first.value!r}", first.line, first.col)

    def parse_alias_decl(self) -> ast.AliasDecl:
        first = self.advance()
        groups: list[list[str]] = []
        while not groups or self.peek_non_nl().value == "(":
            self.skip_newlines()
            self.expect("PUNCT", "(")
            names: list[str] = []
            while True:
                if self.match("OP", "*"):
                    names.append("*")
                else:
                    names.append(self._expect_name().value.lower())
                if not self.match("PUNCT", ","):
                    break
            self.expect("PUNCT", ")")
            groups.append(names)
            self.match("PUNCT", ",")  # optional between groups
        self.consume_optional_semicolon()
        return ast.AliasDecl(line=first.line, groups=groups)

    def parse_acronym_decl(self) -> ast.AcronymDecl:
        kw = self.advance()
        names: list[str] = []
        while True:
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if self._ends_statement() or (names and self._at_keyword()):
                break
            names.append(self._expect_name().value.lower())
            self.acronyms.setdefault(names[-1], ACRONYM * (len(self.acronyms) + 1))
            self._read_description_until_delim()
        self.consume_optional_semicolon()
        self._refuse_empty(kw, names)
        return ast.AcronymDecl(line=kw.line, names=names)

    def parse_file_decl(self) -> ast.FileDecl:
        kw = self.advance()
        items: list[ast.FileDeclItem] = []
        while True:
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if self._ends_statement() or (items and self._at_keyword()):
                break
            name_tok = self._expect_name()
            item = ast.FileDeclItem(line=name_tok.line, name=name_tok.value.lower())
            item.description = self._read_description_until_delim()
            if self.peek_non_nl().value == "/":
                self.skip_newlines()
                unquoted = _UNQUOTED_PATH.match(self.pre.text, self.peek().raw_offset)
                if unquoted:  # MANAGE-WB: / %scrdir%\curScen.gms /, where %scrdir% may contain "/"
                    path = unquoted[1]
                    while self.peek().raw_offset < unquoted.end() and self.peek().kind != "EOF":
                        self.advance()
                else:
                    path = self._extract_slash_block().strip()
                if path[:1] in ("'", '"') and path[-1:] == path[:1]:
                    path = path[1:-1]
                item.path = path
                if not (self.peek().kind == "NEWLINE" or self.peek().value == "," or self._ends_statement()):
                    raise ParseError("Quote a file name that contains '/'", item.line)
            self.files.add(item.name)
            items.append(item)
        self.consume_optional_semicolon()
        self._refuse_empty(kw, items)
        return ast.FileDecl(line=kw.line, items=items)

    # ------------------------------------------------------------------
    # Scalars, Parameters, Tables
    # ------------------------------------------------------------------

    def parse_scalar_decl(self) -> ast.ScalarDecl:
        kw = self.advance()
        items: list[ast.ScalarDeclItem] = []

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                break
            if tok.kind == "PUNCT" and tok.value == ",":
                self.advance()
                continue
            if items and self._next_statement(tok):
                break

            name_tok = self._expect_name()
            desc = self._read_description_until_delim(stop_on_slash=True)
            val: Optional[float] = None
            is_eps = False
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                data_line = self.peek_non_nl().line
                raw = self._extract_slash_block(constants=True)
                has_data = True
                switches = self._switches(data_line, raw)
                if raw.strip():
                    val = _parse_scalar_data(raw, data_line, self.acronyms, switches)
                    is_eps, val = _is_eps(val), val or 0.0
            items.append(
                ast.ScalarDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    description=desc,
                    value=val,
                    is_eps=is_eps,
                    has_data=has_data,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        self._refuse_empty(kw, items)
        return ast.ScalarDecl(line=kw.line, items=items)

    def parse_param_decl(self) -> ast.ParamDecl | ast.TableDecl:
        kw = self.advance()
        after = [t for t in self.tokens[self.pos:self.pos + 6] if t.kind != "NEWLINE"][:3]  # no two NEWLINEs in a row
        if (len(after) == 3 and after[0].value.lower() == "table" and after[1].kind == "IDENT"
                and after[2].value in ("(", "[", "{")):
            self.skip_newlines()  # "Parameter Table p(i,j)"
            return self.parse_table_decl()
        items: list[ast.ParamDeclItem] = []

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                break
            if tok.kind == "PUNCT" and tok.value == ",":
                self.advance()
                continue
            if items and self._next_statement(tok):
                break

            name_tok = self._expect_name()
            domain, implicit_domains = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)

            data: dict[tuple[str, ...], float] = {}
            eps_keys: set[tuple[str, ...]] = set()
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                data_line = self.peek_non_nl().line
                raw = self._extract_slash_block(constants=True)
                if not domain and _is_scalar_data(raw):
                    dim = 0
                else:  # "Parameter p / a 1 /": the declaration or the data supply the domain
                    dim = self._dimension(name_tok.value, domain, "parameter") or 1
                data, eps_keys, lines = _parse_param_data(
                    raw, dim, data_line, acronyms=self.acronyms, switches=self._switches(data_line, raw))
                has_data = True
            else:
                lines = ()
                self._dimension(name_tok.value, domain, "parameter")

            items.append(
                ast.ParamDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    data=data,
                    eps_keys=eps_keys,
                    has_data=has_data,
                    implicit_domains=implicit_domains,
                    lines=lines,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        self._refuse_empty(kw, items)
        return ast.ParamDecl(line=kw.line, items=items)

    def parse_table_decl(self, kind: str = "parameter") -> Any:
        """Table t(i,j) ...; the caller turns it into a set if the name is one.

        The table of a variable or an equation has the attributes (l, up, ...) as its last position.
        """
        kw = self.advance()
        name_tok = self._expect_name()
        domain, implicit_domains = self._parse_optional_domain()
        text_pos = self.pos
        desc = self._read_description_until_delim(stop_on_slash=False)
        text = [t for t in self.tokens[text_pos:self.pos] if t.kind != "NEWLINE"]

        # Capture raw lines from the line AFTER the header line up to ';'
        header_line_idx = name_tok.line  # 1-indexed; lines[header_line_idx] is next line
        raw_start_pos = self.pos
        semi_tok: Optional[Token] = None
        row = rows = 0
        while self.pos < len(self.tokens):
            t = self.tokens[self.pos]
            if t.kind == "PUNCT" and t.value == ";":
                semi_tok = t
                self.pos += 1
                break
            if t.kind == "EOF":
                break
            if self.pos == row and t.kind != "NEWLINE" and (self._ends_table() if rows else row and not self.pre.modes.at(
                    "delim", t.line) and no_table(self.pre.text[t.raw_offset:], self.acronyms)):
                semi_tok = t
                break
            self.pos += 1
            if t.kind == "NEWLINE":
                rows += self.pos - row > 1 and row > 0
                row = self.pos
            elif t.kind == "OP" and t.value in ("=", "..") and row:  # the row "s=5" would pass for blank cells
                self._reject_statement(row)

        if semi_tok is None:
            raise ParseError(f"Unterminated Table {name_tok.value!r} (missing ';')", name_tok.line, name_tok.col)

        # Extract the exact source slice for the table body
        start_off = self.tokens[raw_start_pos].raw_offset
        end_off = semi_tok.raw_offset
        raw_table = self.pre.text[start_off:end_off]
        first_line = self.tokens[raw_start_pos].line
        has_data = bool(raw_table.strip())  # else ";" ended the first line, and the table is only declared
        if not has_data and text and text[-1].value == "/" and sum(t.kind == "OP" and t.value == "/" for t in text) > 1:
            raise ParseError("A table takes its data in rows and columns, not between slashes", text[-1].line, text[-1].col)

        dim = self._dimension(name_tok.value, domain, kind)
        data, eps_keys, lines = _parse_table_body(
            raw_table, dim if kind == "parameter" or not dim else dim + 1, first_line, acronyms=self.acronyms,
            switches=DataSwitches.of(self.pre.modes, first_line, raw_table))
        if has_data and not raw_table.strip().count("\n") and not self.pre.modes.at("empty", first_line):
            raise ParseError("The table has no rows: not allowed after $offEmpty (GAMS error 462)", first_line)
        if kind != "parameter":
            self.without_value[name_tok.value.lower()] = kind
            return (ast.VarDeclItem if kind == "variable" else ast.EqDeclItem)(
                line=kw.line, name=name_tok.value.lower(), domain=domain, description=desc,
                has_data=has_data, initial_attrs=_table_attributes(data, eps_keys, lines, kind), implicit_domains=implicit_domains)
        return ast.TableDecl(
            line=kw.line,
            name=name_tok.value.lower(),
            domain=domain,
            description=desc,
            data=data,
            eps_keys=eps_keys,
            implicit_domains=implicit_domains,
            lines=lines,
            has_data=has_data,
        )

    def _next_statement(self, tok: Token) -> bool:
        """Whether a list without ";" ends here. Three of the words may be names of the program,
        with a text only after a comma or with data."""
        if tok.kind != "IDENT" or tok.value.lower() not in ("executetool", "execute_unloaddi", "execute_unloadidx"):
            return tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS
        before = next((t for t in reversed(self.tokens[:self.pos]) if t.kind != "NEWLINE"), tok)
        data = ("/", ",") if tok.value.lower() == "executetool" else ("/",)  # the others have a comma after the file
        return before.value != "," and (self.peek(1).kind == "STRING" and self.peek(2).value not in data
                                        or self.peek(1).value == "." and self.peek(2).value.lower() == "checkerrorlevel")

    def _ends_table(self) -> bool:
        """Whether a line of a table begins the next statement.

        "The semicolon at the end of a statement can be omitted if a new GAMS keyword follows", and "GAMS keywords may be
        used as labels if they are quoted". A keyword with a value after it is still read as a label.
        """
        word = self.tokens[self.pos]
        if word.kind != "IDENT" or word.value.lower() not in TABLE_ENDS or self.pre.modes.at("delim", word.line):
            return False
        after = [t for t in self.tokens[self.pos + 1:self.pos + 40] if t.kind != "NEWLINE"][:2]
        if not after or after[0].kind == "EOF":
            return True
        if after[0].line == word.line:
            return after[0].kind == "STRING" or not begins_cell(after[0].value, self.acronyms) or (
                after[0].value == "." and f"{word.value}.{after[1].value}".lower() in SUFFIXED)
        # The keyword stands alone in its line, as a row without values does
        if (after[0].kind in ("IDENT", "NUMBER") and after[1].line == after[0].line and after[1].value not in ("=", ".")
                and after[1].kind != "EOF" and begins_cell(after[1].value, self.acronyms)):
            raise ParseError(
                f"{word.value!r} is a GAMS keyword. Quote it if it is a row label of the table, or write ';' before it "
                "if it begins a statement", word.line, word.col)
        return True

    # ------------------------------------------------------------------
    # Variables & Equations declarations
    # ------------------------------------------------------------------

    def parse_var_decl(self) -> ast.VarDecl:
        first = self.advance()
        var_type = ""
        if first.value.lower() in VAR_TYPE_KEYWORDS:
            var_type = first.value.lower()
            var_type = {"nonnegative": "positive", "nonpositive": "negative"}.get(var_type, var_type)
            # Expect 'variable' or 'variables'
            self.skip_newlines()
            nxt = self.peek()
            if nxt.kind == "IDENT" and nxt.value.lower() in ("variable", "variables"):
                self.advance()
                if var_type in ("sos1", "sos2", "semicont", "semiint"):
                    raise NotSupportedError(f"{first.value} variables are not supported", first.line)
            else:
                raise ParseError(
                    f"Expected 'Variable(s)' after {first.value!r}",
                    nxt.line,
                    nxt.col,
                )

        if self.peek_non_nl().value.lower() == "table":
            self.skip_newlines()
            return self._levels_table(first.line, "variable", var_type)
        return ast.VarDecl(line=first.line, var_type=var_type, items=self._levels_items(first, "variable", ast.VarDeclItem))

    def _levels_table(self, line: int, kind: str, var_type: str = "") -> ast.VarDecl | ast.EqDecl:
        """``Variable Table x(i)``, or ``Table x(i)`` for a declared variable or equation."""
        items = [self.parse_table_decl(kind)]
        return ast.VarDecl(line, var_type, items) if kind == "variable" else ast.EqDecl(line, items)

    def _levels_items(self, kw: Token, kind: str, item: type) -> list[Any]:
        """The variables or equations of a declaration, with their initial values."""
        items: list[Any] = []
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                break
            if tok.kind == "PUNCT" and tok.value == ",":
                self.advance()
                continue
            if items and self._next_statement(tok):
                break

            name_tok = self._expect_name()
            self.without_value[name_tok.value.lower()] = kind
            domain, implicit_domains = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)
            initial_attrs: list[tuple[tuple[str, ...], str, float, int]] = []
            has_data = self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/"
            if has_data:
                data_line = self.peek_non_nl().line
                raw = self._extract_slash_block(constants=True)
                switches = self._switches(data_line, raw)
                if switches.delim:
                    raise ParseError(f"Comma delimited data ($onDelim) are not supported for {kind}s", name_tok.line)
                initial_attrs = _parse_var_data(raw, data_line, switches, kind)
            items.append(item(
                line=name_tok.line, name=name_tok.value.lower(), domain=domain, description=desc,
                has_data=has_data, initial_attrs=initial_attrs, implicit_domains=implicit_domains))
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        self._refuse_empty(kw, items, "Variable" if kind == "variable" else "")
        return items

    def parse_eq_decl(self) -> ast.EqDecl:
        kw = self.advance()
        if self.peek_non_nl().value.lower() == "table":
            self.skip_newlines()
            return self._levels_table(kw.line, "equation")
        return ast.EqDecl(line=kw.line, items=self._levels_items(kw, "equation", ast.EqDeclItem))

    def parse_eq_def(self) -> ast.EqDef:
        name_tok = self.expect("IDENT")
        indices: list[ast.IndexArg] = []
        if self._at("("):
            self.advance()
            indices = self._parse_index_list()
        conds: list[ast.Expr] = []
        self._parse_conditions(conds)

        self.expect("OP", "..")
        start = self.pos
        lhs = self.parse_expr()
        sense_tok = self.peek_non_nl()
        if sense_tok.kind != "OP" or sense_tok.value not in ("=e=", "=l=", "=g=", "=n="):
            for i in range(start, self.pos - 2):
                a, word, b = self.tokens[i:i + 3]
                if a.value == b.value == "=" and word.value.lower() == "ee":
                    raise ParseError("Unknown equation relation =ee=. Use =e= for equality.", a.line, a.col)
            raise ParseError(
                f"Expected equation relation (=e=, =l=, =g=, =n=), got {sense_tok.value!r}",
                sense_tok.line,
                sense_tok.col,
            )
        self.skip_newlines()
        sense = self.advance().value
        rhs = self.parse_expr()
        self.consume_optional_semicolon()
        return ast.EqDef(
            line=name_tok.line,
            name=name_tok.value.lower(),
            indices=indices,
            cond=_all_of(conds),
            lhs=lhs,
            sense=sense,
            rhs=rhs,
        )

    # ------------------------------------------------------------------
    # Model, Solve, Display, Option, Control Flow, GDX
    # ------------------------------------------------------------------

    def parse_model_decl(self) -> ast.ModelDecl:
        kw = self.advance()
        items: list[ast.ModelDeclItem] = []

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "EOF":
                break
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
                break
            if tok.kind == "PUNCT" and tok.value == ",":
                self.advance()
                continue
            if items and self._next_statement(tok):
                break

            name_tok = self._expect_name()
            desc = self._read_description_until_delim(stop_on_slash=True)
            eqs: list[str] = ["all"]
            pairs: dict[int, tuple[str, ...]] = {}
            has_data = self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/"
            if has_data:
                raw = self._extract_slash_block()
                eqs, pairs = _parse_model_equations(raw, name_tok.line)
            items.append(
                ast.ModelDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    description=desc,
                    equations=eqs,
                    pairs=pairs,
                    has_data=has_data,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        self._refuse_empty(kw, items)
        return ast.ModelDecl(line=kw.line, items=items)

    def parse_solve_stmt(self) -> ast.SolveStmt:
        kw = self.advance()
        model_tok = self.expect("IDENT")

        problem_type = "lp"
        sense = "minimizing"
        objective = ""

        # "using" and the direction may come in either order
        seen: set[str] = set()
        while True:
            self.skip_newlines()
            nxt = self.peek()
            low = nxt.value.lower() if nxt.kind == "IDENT" else ""
            if low in ("using", "use", "us"):
                part = "using"
            elif low.startswith(("min", "max")):  # minimizing, maximize, max, ...
                part = "direction"
            else:
                break
            if part in seen:
                raise ParseError(f"Solve statement repeats {nxt.value!r}", nxt.line, nxt.col)
            seen.add(part)
            self.advance()
            value = self.expect("IDENT").value.lower()
            if part == "using":
                if value in KNOWN_PROBLEM_TYPES:
                    raise NotSupportedError(f"Models of type {value.upper()} are not supported", nxt.line)
                if value not in PROBLEM_TYPES:
                    raise ParseError(f"Unknown problem type {value!r}", nxt.line, nxt.col)
                problem_type = value
            else:
                sense = "minimizing" if low.startswith("min") else "maximizing"
                objective = value

        self.consume_optional_semicolon()
        if "using" not in seen:
            raise ParseError(
                f"Solve statement without model type: write 'solve {model_tok.value} using lp ...' (or nlp, mip, ...)",
                kw.line, kw.col)
        if problem_type in ("mcp", "cns"):
            if objective:
                raise ParseError(f"Solve ... using {problem_type.upper()} takes no objective variable or direction", kw.line, kw.col)
        elif not objective:
            raise ParseError("Solve statement missing objective variable (minimizing/maximizing <var>)", kw.line, kw.col)

        return ast.SolveStmt(
            line=kw.line,
            model_name=model_tok.value.lower(),
            problem_type=problem_type,
            sense=sense,
            objective=objective,
        )

    def parse_display_stmt(self) -> ast.DisplayStmt:
        kw = self.advance()
        conds: list[ast.Expr] = []
        self._parse_conditions(conds)
        items: list[ast.Expr] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                break
            if self.peek().kind == "EOF":
                break
            items.append(self.parse_expr())
            on_new_line = self.peek().kind == "NEWLINE"
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if on_new_line and self.peek().kind in ("IDENT", "STRING") and not self._at_keyword() \
                    and not self._starts_statement():
                continue  # a line end separates items, too
            if (not on_new_line and self.peek().kind == "IDENT" and self.peek(1).value in (",", ";") and not self._at_keyword()
                    and self.peek().value.lower() not in {*PUT_ACTIONS, *END_KEYWORDS}):
                continue  # "display a b, c;": no statement is a name alone
            self.consume_optional_semicolon()
            break
        return ast.DisplayStmt(line=kw.line, items=items, cond=_all_of(conds))

    def parse_option_stmt(self) -> ast.OptionStmt:
        kw = self.advance()
        opts: dict[str, Any] = {}
        items: list[tuple[str, str, Any]] = []
        while True:  # commas between the options are optional
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if self._ends_statement() or (items and self._at_keyword()):
                break
            key = self.expect("IDENT").value.lower()
            val: Any = True
            kind = "flag"
            if self.match("OP", "="):
                kind = "assign"
                self.skip_newlines()
                neg = False
                if self.peek().kind == "OP" and self.peek().value == "-":
                    self.advance()
                    neg = True
                t = self.peek()
                if t.kind == "NUMBER":
                    self.advance()
                    num = float(t.value) if ("." in t.value or "e" in t.value.lower()) else int(t.value)
                    val = -num if neg else num
                elif not neg and t.kind in ("IDENT", "STRING"):
                    self.advance()
                    val = t.value.lower() if t.kind == "IDENT" else t.value
                    if t.kind == "IDENT" and self.match("OP", ".", skip_nl=False):  # kill=x.l
                        val += "." + self.expect("IDENT", skip_nl=False).value.lower()
                else:
                    raise ParseError(f"Invalid option value: {_describe(t)}", t.line, t.col)
            elif self.peek().kind == "OP" and self.peek().value in ("<", "<=", ">", ">="):
                # GAMS projection / aggregation / permutation: option a < b; option a <= b; option a > b; option a >= b;
                op = self.advance().value
                rhs = self.expect("IDENT").value.lower()
                kind = "project"
                val = (op, rhs)
            elif self.peek().kind == "PUNCT" and self.peek().value == "(":
                # GAMS index matching: option a(i:j); option b(i:j, k);
                self.advance()
                groups: list[list[str]] = []
                while True:
                    self.skip_newlines()
                    chain: list[str] = []
                    while True:
                        if self.match("OP", "*"):
                            chain.append("*")
                        else:
                            chain.append(self.expect("IDENT").value.lower())
                        if not self.match("PUNCT", ":"):
                            break
                    groups.append(chain)
                    self.skip_newlines()
                    if self.match("PUNCT", ","):
                        continue
                    self.expect("PUNCT", ")")
                    break
                kind = "match"
                val = groups
            elif self.peek().kind == "PUNCT" and self.peek().value == ":":
                # GAMS symbol display format specifier: option x:2; or option x:2:1:1;
                kind = "format"
                fmt_parts: list[int] = []
                while self.peek().kind == "PUNCT" and self.peek().value == ":":
                    self.advance()
                    self.skip_newlines()
                    num_tok = self.expect("NUMBER")
                    fmt_parts.append(int(float(num_tok.value)))
                val = fmt_parts[0] if len(fmt_parts) == 1 else tuple(fmt_parts)
            opts[key] = val
            items.append((key, kind, val))
        self.consume_optional_semicolon()
        return ast.OptionStmt(line=kw.line, options=opts, items=items)

    def _parse_body(self, kw: Token, stops: tuple[str, ...] = ()) -> list[ast.Statement]:
        """Statements of a loop or branch, up to ")" or one of the words in ``stops``."""
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
            elif (tok.kind == "PUNCT" and tok.value == ")") or (tok.kind == "IDENT" and tok.value.lower() in stops):
                return body
            elif tok.kind == "EOF":
                raise ParseError(f"Unterminated {kw.value.lower()}(...) statement", kw.line, kw.col)
            else:
                body.append(self._inner_statement(kw))

    def _inner_statement(self, kw: Token) -> ast.Statement:
        """A statement inside loop, if, while, for or repeat, where GAMS allows no declaration."""
        stmt = self.parse_statement()
        if isinstance(stmt, _DECLARATIONS):
            what = f"Equation {stmt.name!r} is defined" if isinstance(stmt, ast.EqDef) else "A symbol is declared"
            raise ParseError(
                f"{what} inside {kw.value.lower()!r} (line {kw.line}). GAMS allows declarations and equation definitions only "
                "outside: move this statement before it", stmt.line)
        return stmt

    def _close_body(self) -> None:
        self.expect("PUNCT", ")")
        self.consume_optional_semicolon()

    def _parse_end_body(self, kw: Token, stops: tuple[str, ...]) -> list[ast.Statement]:
        """Statements of a $onEnd block up to one of the closing words in ``stops``."""
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "PUNCT" and tok.value == ";":
                self.advance()
            elif tok.kind == "IDENT" and tok.value.lower() in stops:
                return body
            elif tok.kind == "IDENT" and tok.value.lower() in END_KEYWORDS:
                expected = " or ".join(repr(s) for s in stops)
                raise ParseError(
                    f"Mismatched {tok.value!r}: expected {expected} to close {kw.value.lower()!r} (line {kw.line})",
                    tok.line,
                    tok.col,
                )
            elif tok.kind == "IDENT" and tok.value.lower() in ("else", "elseif"):
                raise ParseError(
                    f"Unexpected {tok.value!r} inside {kw.value.lower()!r} block (line {kw.line})",
                    tok.line,
                    tok.col,
                )
            elif tok.kind == "EOF":
                raise ParseError(
                    f"Unclosed {kw.value.lower()!r} block (missing {stops[-1]!r})",
                    kw.line,
                    kw.col,
                )
            else:
                body.append(self._inner_statement(kw))

    def _paren_followed_by_do(self) -> bool:
        """Whether the '(' at self.pos closes and is followed (after optional $cond) by 'do'."""
        idx = self.pos
        depth = 0
        n = len(self.tokens)
        while idx < n:
            tok = self.tokens[idx]
            if tok.kind == "PUNCT":
                if tok.value == "(":
                    depth += 1
                elif tok.value == ")":
                    depth -= 1
                    if depth == 0:
                        idx += 1
                        break
            elif tok.kind == "EOF":
                return False
            idx += 1
        while idx < n:
            while idx < n and self.tokens[idx].kind == "NEWLINE":
                idx += 1
            if idx < n and self.tokens[idx].kind == "OP" and self.tokens[idx].value == "$":
                idx += 1
                while idx < n and self.tokens[idx].kind == "NEWLINE":
                    idx += 1
                if idx < n and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == "(":
                    d = 0
                    while idx < n:
                        if self.tokens[idx].kind == "PUNCT":
                            if self.tokens[idx].value == "(":
                                d += 1
                            elif self.tokens[idx].value == ")":
                                d -= 1
                                if d == 0:
                                    idx += 1
                                    break
                        elif self.tokens[idx].kind == "EOF":
                            return False
                        idx += 1
                elif idx < n and self.tokens[idx].kind == "IDENT":
                    idx += 1
                    if idx < n and self.tokens[idx].kind == "OP" and self.tokens[idx].value == ".":
                        idx += 2
                    if idx < n and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == "(":
                        d = 0
                        while idx < n:
                            if self.tokens[idx].kind == "PUNCT":
                                if self.tokens[idx].value == "(":
                                    d += 1
                                elif self.tokens[idx].value == ")":
                                    d -= 1
                                    if d == 0:
                                        idx += 1
                                        break
                            elif self.tokens[idx].kind == "EOF":
                                return False
                            idx += 1
                else:
                    return False
                continue
            break
        return idx < n and self.tokens[idx].kind == "IDENT" and self.tokens[idx].value.lower() == "do"

    def parse_loop_stmt(self) -> ast.LoopStmt:
        kw = self.advance()
        self.skip_newlines()
        if self._on_end(kw.line):
            if not self._at("(") or self._paren_followed_by_do():
                domain = self._parse_domain_spec()
                self.expect("IDENT", "do")
                body = self._parse_end_body(kw, ("endloop",))
                self.expect("IDENT", "endloop")
                self.consume_optional_semicolon()
                return ast.LoopStmt(line=kw.line, domain=domain, body=body)
            if self.pos not in self._comma_parens:
                raise ParseError("Expected 'do' after loop(...) under $onEnd", kw.line, kw.col)
        self.expect("PUNCT", "(")
        domain = self._parse_domain_spec()
        self.expect("PUNCT", ",")
        body = self._parse_body(kw)
        self._close_body()
        return ast.LoopStmt(line=kw.line, domain=domain, body=body)

    def parse_repeat_stmt(self) -> ast.RepeatStmt:
        kw = self.advance()
        self.skip_newlines()
        enclosed = self.match("PUNCT", "(")  # GAMS documents its grid facility with "repeat ... until card(h) = 0;"
        body = self._parse_body(kw, ("until",))
        self.expect("IDENT", "until")
        cond = self.parse_expr()
        if enclosed:
            self._close_body()
        else:
            self.consume_optional_semicolon()
        return ast.RepeatStmt(line=kw.line, body=body, cond=cond)

    def parse_jump_stmt(self) -> ast.Statement:
        kw = self.advance()
        conds: list[ast.Expr] = []
        self._parse_conditions(conds)
        self.skip_newlines()
        levels = 1
        if kw.value.lower() == "break" and self.peek().kind == "NUMBER":
            tok = self.advance()
            if not tok.value.isdigit() or not int(tok.value):
                raise ParseError(f"break needs a positive whole number, got {tok.value}", tok.line, tok.col)
            levels = int(tok.value)
            self.skip_newlines()
        if not (self._ends_statement() or self._at_keyword()):
            tok = self.peek()
            raise ParseError(f"Unexpected {tok.value!r} after {kw.value}", tok.line, tok.col)
        self.consume_optional_semicolon()
        if kw.value.lower() == "break":
            return ast.BreakStmt(line=kw.line, cond=_all_of(conds), levels=levels)
        return ast.ContinueStmt(line=kw.line, cond=_all_of(conds))

    def parse_if_stmt(self) -> ast.IfStmt:
        kw = self.advance()
        self.skip_newlines()
        if self._on_end(kw.line) and not (self._at("(") and self.pos in self._comma_parens):
            cond = self.parse_expr()
            self.expect("IDENT", "then")
            then_body = self._parse_end_body(kw, ("elseif", "else", "endif"))
            elif_branches: list[tuple[int, ast.Expr, list[ast.Statement]]] = []
            else_body: list[ast.Statement] = []
            while True:
                self.skip_newlines()
                tok = self.peek()
                if tok.kind == "IDENT" and tok.value.lower() == "elseif":
                    etok = self.advance()
                    e_cond = self.parse_expr()
                    self.expect("IDENT", "then")
                    e_body = self._parse_end_body(kw, ("elseif", "else", "endif"))
                    elif_branches.append((etok.line, e_cond, e_body))
                elif tok.kind == "IDENT" and tok.value.lower() == "else":
                    self.advance()
                    else_body = self._parse_end_body(kw, ("endif",))
                    break
                else:
                    break
            self.expect("IDENT", "endif")
            self.consume_optional_semicolon()
            tail_else = else_body
            for eline, e_cond, e_body in reversed(elif_branches):
                tail_else = [ast.IfStmt(line=eline, cond=e_cond, then_body=e_body, else_body=tail_else)]
            return ast.IfStmt(line=kw.line, cond=cond, then_body=then_body, else_body=tail_else)

        self.expect("PUNCT", "(")
        cond = self.parse_expr()
        self.expect("PUNCT", ",")

        then_body = self._parse_body(kw, ("elseif", "else"))
        elif_branches = []
        else_body = []
        had_internal_else = False

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "IDENT" and tok.value.lower() == "elseif":
                etok = self.advance()
                e_cond = self.parse_expr()
                self.expect("PUNCT", ",")
                e_body = self._parse_body(kw, ("elseif", "else"))
                elif_branches.append((etok.line, e_cond, e_body))
            elif tok.kind == "IDENT" and tok.value.lower() == "else":
                self.advance()
                had_internal_else = True
                else_body = self._parse_body(kw, ("elseif", "else"))
                break
            else:
                break

        self.expect("PUNCT", ")")

        # Also support legacy/outside-paren syntax: if(cond, ...;) else stmt;
        if not had_internal_else:
            self.skip_newlines()
            if self.peek().kind == "IDENT" and self.peek().value.lower() == "else":
                self.advance()
                else_body = [self.parse_statement()]

        self.consume_optional_semicolon()

        # Fold elseif branches right-to-left into nested IfStmt nodes
        tail_else = else_body
        for eline, e_cond, e_body in reversed(elif_branches):
            tail_else = [ast.IfStmt(line=eline, cond=e_cond, then_body=e_body, else_body=tail_else)]

        return ast.IfStmt(line=kw.line, cond=cond, then_body=then_body, else_body=tail_else)

    def parse_while_stmt(self) -> ast.WhileStmt:
        kw = self.advance()
        self.skip_newlines()
        if self._on_end(kw.line) and not (self._at("(") and self.pos in self._comma_parens):
            cond = self.parse_expr()
            self.expect("IDENT", "do")
            body = self._parse_end_body(kw, ("endwhile",))
            self.expect("IDENT", "endwhile")
            self.consume_optional_semicolon()
            return ast.WhileStmt(line=kw.line, cond=cond, body=body)
        self.expect("PUNCT", "(")
        cond = self.parse_expr()
        self.expect("PUNCT", ",")
        body = self._parse_body(kw)
        self._close_body()
        return ast.WhileStmt(line=kw.line, cond=cond, body=body)

    def parse_for_stmt(self) -> ast.ForStmt:
        kw = self.advance()
        self.skip_newlines()
        if self._on_end(kw.line) and not (self._at("(") and self.pos in self._comma_parens):
            grouped = bool(self.match("PUNCT", "("))
            var_tok = self.expect("IDENT")
            self.expect("OP", "=")
            start = self.parse_expr()
            dir_tok = self.expect("IDENT")
            dir_low = dir_tok.value.lower()
            if dir_low not in ("to", "downto"):
                raise ParseError(
                    f"Expected 'to' or 'downto' in for header, got {dir_tok.value!r}",
                    dir_tok.line,
                    dir_tok.col,
                )
            downto = dir_low == "downto"
            end = self.parse_expr()
            step: Optional[ast.Expr] = None
            self.skip_newlines()
            if self.peek().kind == "IDENT" and self.peek().value.lower() == "by":
                self.advance()
                step = self.parse_expr()
            if grouped:
                self.expect("PUNCT", ")")
            self.expect("IDENT", "do")
            body = self._parse_end_body(kw, ("endfor",))
            self.expect("IDENT", "endfor")
            self.consume_optional_semicolon()
            return ast.ForStmt(
                line=kw.line,
                var_name=var_tok.value.lower(),
                start=start,
                end=end,
                step=step,
                downto=downto,
                body=body,
            )
        self.expect("PUNCT", "(")
        var_tok = self.expect("IDENT")
        self.expect("OP", "=")
        start = self.parse_expr()
        dir_tok = self.expect("IDENT")
        dir_low = dir_tok.value.lower()
        if dir_low not in ("to", "downto"):
            raise ParseError(
                f"Expected 'to' or 'downto' in for(...) header, got {dir_tok.value!r}",
                dir_tok.line,
                dir_tok.col,
            )
        downto = dir_low == "downto"
        end = self.parse_expr()
        step = None
        self.skip_newlines()
        if self.peek().kind == "IDENT" and self.peek().value.lower() == "by":
            self.advance()
            step = self.parse_expr()
        self.expect("PUNCT", ",")
        body = self._parse_body(kw)
        self._close_body()
        return ast.ForStmt(
            line=kw.line,
            var_name=var_tok.value.lower(),
            start=start,
            end=end,
            step=step,
            downto=downto,
            body=body,
        )

    def parse_abort_stmt(self) -> ast.AbortStmt:
        kw = self.advance()
        no_error = False
        if self.match("OP", ".", skip_nl=False):
            suf = self.expect("IDENT", skip_nl=False)
            if suf.value.lower() != "noerror":
                raise ParseError(f"Unsupported abort suffix '.{suf.value}' (expected '.noError')", suf.line, suf.col)
            no_error = True
        conds: list[ast.Expr] = []
        self._parse_conditions(conds)
        msg = ""
        self.skip_newlines()
        if self._at("("):
            raise ParseError(
                f"abort takes names and quoted texts; a condition needs a '$' before it: {kw.value}$(...)", kw.line, kw.col)
        if self.peek().kind == "STRING":
            msg = self.advance().value
        items: list[ast.Expr] = []
        while True:  # commas between the items are optional
            comma = self.match("PUNCT", ",")
            self.skip_newlines()
            if self._ends_statement() or (not comma and self._at_keyword()):
                break
            if not comma:  # "s = 2" would pass for a comparison
                self._reject_statement()
            items.append(self.parse_expr())
        self.consume_optional_semicolon()
        return ast.AbortStmt(line=kw.line, cond=_all_of(conds), message=msg, items=items, no_error=no_error)

    def parse_put_stmt(self) -> ast.PutStmt:
        kw = self.advance()
        action = PUT_ACTIONS[kw.value.lower()]
        conds: list[ast.Expr] = []
        self._parse_conditions(conds)
        files: list[tuple[str, list[ast.PutItem]]] = []
        utility: Optional[ast.Expr] = None
        if action == "put_utility":
            self.skip_newlines()
            files.append((self.advance().value.lower() if self._at_file() else "", []))
            self.match("PUNCT", ",")
            utility = self._parse_unary()
            self.expect("OP", "/")
        while True:  # blanks or commas separate the items
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if self._ends_statement() or self._at_keyword():
                break
            if self._at_file():
                name = self.advance().value.lower()
                if action == "put_utility":
                    raise ParseError("put_utility takes its file before the command", kw.line, kw.col)
                files.append((name, []))
                continue
            if not files:
                files.append(("", []))
            files[-1][1].append(self._parse_put_item())
        self.consume_optional_semicolon()
        return ast.PutStmt(line=kw.line, action=action, cond=_all_of(conds), files=files, utility=utility)

    def _at_file(self) -> bool:
        tok = self.peek()
        return tok.kind == "IDENT" and tok.value.lower() in self.files and self.peek(1).value not in (".", "(")

    def _parse_put_item(self) -> ast.PutItem:
        tok = self.peek()
        if tok.kind == "OP" and tok.value == "/":
            self.advance()
            return ast.PutItem(line=tok.line, kind="/")
        if tok.kind == "OP" and tok.value in ("@", "#"):
            self.advance()
            return ast.PutItem(line=tok.line, kind=tok.value, expr=self._parse_unary())
        item = ast.PutItem(line=tok.line, expr=self._parse_unary())
        if self._at(":"):
            self.advance()
            if self.peek().value in ("<", ">", "<>"):
                item.justify = self.advance().value
            item.width = self._parse_put_format()
            if self._at(":"):
                self.advance()
                item.decimals = self._parse_put_format()
        return item

    def _parse_put_format(self) -> Optional[ast.Expr]:
        """A width or precision; a name counts only when nothing separates it from the ':' or '<'."""
        tok, before = self.peek(), self.tokens[self.pos - 1]
        adjacent = tok.raw_offset == before.raw_offset + len(before.value)
        if tok.kind == "NUMBER" or self._at("(") or (tok.kind == "IDENT" and adjacent):
            return self._parse_primary()
        return None

    def parse_gdx_stmt(self) -> ast.GdxStmt:
        kw = self.advance()
        cond = self._parse_dollar_cond_expr() if self.match("OP", "$") else None
        name = self.match("STRING")
        fname = name.value if name else ""
        if not name and kw.value.lower() == "execute_unload":
            # Without a filename the statement can start with a list of symbols.
            for i in range(self.pos, len(self.tokens) - 1):
                part = self.tokens[i]
                if part.value in (",", ";") or part.kind == "NEWLINE":
                    break
                if part.value.endswith(".") and self.tokens[i + 1].value.lower() in ("gdx", "ogdx"):
                    raise ParseError('Put the filename in quotes, e.g. execute_unload "tax results.gdx", tax;',
                                     kw.line, kw.col)
        items: list[LoadItem] = []
        while True:  # commas between the symbols are optional
            comma = self.match("PUNCT", ",")
            self.skip_newlines()
            tok = self.peek()
            if tok.kind != "IDENT" or (not comma and self._next_statement(tok)):
                break
            item = self._parse_load_item()
            if kw.value.lower() == "execute_unload" and not item.suffix and self.match("OP", ".", skip_nl=False):
                item = item._replace(suffix=self.expect("IDENT").value.lower())
            items.append(item)
        if comma:
            self.expect("IDENT")
        self.consume_optional_semicolon()
        return ast.GdxStmt(
            line=kw.line, action=kw.value.lower().removeprefix("execute_"), filename=fname, items=items, cond=cond
        )

    def _parse_load_item(self) -> LoadItem:
        """``a``, ``a(i<,j<)``, ``a=b``, ``a=b.l``, ``a<b.dim1``, ``a<=b`` or ``a=*``."""
        target = self.expect("IDENT").value
        implicit: tuple[Optional[str], ...] = ()
        inline_domain: tuple[str, ...] = ()
        if self._at("("):
            dom, imp = self._parse_optional_domain()
            imp_set = set(imp)
            implicit = tuple(d if idx in imp_set else None for idx, d in enumerate(dom))
            inline_domain = tuple(dom)
        op = next((op for op in ("=", "<=", "<") if self.match("OP", op)), "")
        if not op:
            return LoadItem(target, target, "=", "", implicit, inline_domain)
        source = "*" if self.match("OP", "*") else self.expect("IDENT").value
        suffix = self.expect("IDENT").value.lower() if self.match("OP", ".", skip_nl=False) else ""
        return LoadItem(target, source, op, suffix, implicit, inline_domain)

    def parse_execute_stmt(self) -> ast.ExecuteStmt:
        kw = self.advance()
        check, wait = False, True
        if self.match("OP", ".", skip_nl=False):
            tok = self.expect("IDENT", skip_nl=False)
            check = tok.value.lower() == "checkerrorlevel"
            wait = tok.value.lower() != "async"
            if not check and (wait or kw.value.lower() == "executetool"):
                raise ParseError(f"Unsupported statement {kw.value}.{tok.value}", tok.line, tok.col)
        command = self.expect("STRING").value
        self.consume_optional_semicolon()
        return ast.ExecuteStmt(line=kw.line, command=command, check=check, wait=wait, tool=kw.value.lower() == "executetool")

    def parse_function_decl(self) -> ast.FunctionDecl:
        """``Function pdf / stolib.pdfNormal /;`` names functions of the libraries that $funcLibIn opened."""
        kw = self.advance()
        while True:
            self.skip_newlines()
            if self.match("PUNCT", ","):
                continue
            if self._ends_statement() or self._at_keyword():
                break
            name = self._expect_name()
            self._read_description_until_delim()
            self.expect("OP", "/")
            library = self.expect("IDENT")
            self.expect("OP", ".")
            function = self.expect("IDENT")
            self.expect("OP", "/")
            root = self.pre.libraries.get(library.value.lower())
            if root is None:
                raise ParseError(f"Function library {library.value!r} is not known ($funcLibIn)", library.line, library.col)
            full = f"{root}.{function.value.lower()}"
            if full not in FUNCTIONS:
                raise NotSupportedError(f"Function {function.value!r} of the library {root} is not supported", function.line)
            self.functions[name.value.lower()] = full
            self.declared.discard(name.value.lower())
        self.consume_optional_semicolon()
        return ast.FunctionDecl(line=kw.line)

    def parse_assign_stmt(self) -> ast.AssignStmt:
        target = self._parse_symbol_ref()
        cond: Optional[ast.Expr] = None
        if self.match("OP", "$"):
            cond = self._parse_dollar_cond_expr()
        self.expect("OP", "=")
        expr = self.parse_expr()
        self.consume_optional_semicolon()
        return ast.AssignStmt(line=target.line, target=target, cond=cond, expr=expr)

    # ------------------------------------------------------------------
    # Expressions (precedence climbing)
    # ------------------------------------------------------------------

    def parse_expr(self) -> ast.Expr:
        """or, xor, imp and eqv bind equally and from left to right (User's Guide, "Mixed Logical Conditions", Table 5)."""
        left = self._parse_and()
        while True:
            tok = self.peek_non_nl()
            op = LOGICAL.get(tok.value.lower())
            if op is None or tok.kind not in ("IDENT", "OP"):
                return left
            self.skip_newlines()
            self.advance()
            left = ast.BinaryOp(line=tok.line, op=op, left=left, right=self._parse_and())

    def _parse_and(self) -> ast.Expr:
        left = self._parse_not()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "IDENT" and tok.value.lower() == "and":
                self.skip_newlines()
                self.advance()
                right = self._parse_not()
                left = ast.BinaryOp(line=tok.line, op="and", left=left, right=right)
            else:
                break
        return left

    def _parse_not(self) -> ast.Expr:
        tok = self.peek_non_nl()
        if tok.kind == "IDENT" and tok.value.lower() == "not":
            self.skip_newlines()
            self.advance()
            return ast.UnaryOp(line=tok.line, op="not", operand=self._parse_not())
        return self._parse_comparison()

    def _parse_comparison(self) -> ast.Expr:
        left = self._parse_additive()
        while True:
            tok = self.peek_non_nl()
            op = None
            if tok.kind == "OP" and tok.value in ("=", "<>", "<", "<=", ">", ">="):
                op = tok.value
            elif tok.kind == "IDENT":
                op = WORD_RELATIONS.get(tok.value.lower())
            if op is not None:
                self.skip_newlines()
                self.advance()
                right = self._parse_additive()
                left = ast.BinaryOp(line=tok.line, op=op, left=left, right=right)
            else:
                break
        return left

    def _parse_additive(self) -> ast.Expr:
        left = self._parse_multiplicative()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "OP" and tok.value in ("+", "-"):
                self.skip_newlines()
                self.advance()
                right = self._parse_multiplicative()
                left = ast.BinaryOp(line=tok.line, op=tok.value, left=left, right=right)
            else:
                break
        return left

    def _parse_multiplicative(self) -> ast.Expr:
        left = self._parse_unary()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "OP" and tok.value in ("*", "/"):
                self.skip_newlines()
                self.advance()
                right = self._parse_unary()
                left = ast.BinaryOp(line=tok.line, op=tok.value, left=left, right=right)
            else:
                break
        return left

    def _parse_unary(self) -> ast.Expr:
        tok = self.peek_non_nl()
        if tok.kind == "OP" and tok.value in ("+", "-"):
            self.skip_newlines()
            self.advance()
            return ast.UnaryOp(line=tok.line, op=tok.value, operand=self._parse_unary())
        return self._parse_power()

    def _parse_power(self) -> ast.Expr:
        # GAMS exponentiation (** and ^) is LEFT-associative: 2**3**2 == (2**3)**2 == 64
        base = self._parse_dollar()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "OP" and tok.value in ("**", "^"):
                self.skip_newlines()
                self.advance()
                exp = self._parse_power_operand()
                base = ast.BinaryOp(line=tok.line, op="**", left=base, right=exp)
            else:
                break
        return base

    def _parse_power_operand(self) -> ast.Expr:
        tok = self.peek_non_nl()
        if tok.kind == "OP" and tok.value in ("+", "-"):
            self.skip_newlines()
            self.advance()
            return ast.UnaryOp(line=tok.line, op=tok.value, operand=self._parse_power_operand())
        return self._parse_dollar()

    def _parse_dollar(self) -> ast.Expr:
        expr = self._parse_primary()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "OP" and tok.value == "$":
                self.skip_newlines()
                tok = self.advance()
                cond = self._parse_dollar_cond_expr()
                expr = ast.DollarCond(line=tok.line, expr=expr, cond=cond)
            else:
                break
        return expr

    def _parse_dollar_cond_expr(self) -> ast.Expr:
        """Parse condition right after '$': either '(expr)' or a symbol/func reference."""
        self.skip_newlines()
        if self.peek().kind == "PUNCT" and self.peek().value == "(":
            self.advance()
            cond = self.parse_expr()
            self.expect("PUNCT", ")")
            return cond
        return self._parse_primary()

    def _parse_primary(self) -> ast.Expr:
        self.skip_newlines()
        tok = self.peek()

        if tok.kind == "NUMBER":
            self.advance()
            digit = bool(self.pre.modes.at("digit", tok.line))
            value = _in_range(float(tok.value), tok.value, tok.line, digit)
            return ast.NumberLit(line=tok.line, value=value, converted=not digit)

        if tok.kind == "STRING":
            self.advance()
            return ast.StringLit(line=tok.line, value=tok.value)

        if tok.kind == "PUNCT" and tok.value == "(":
            self.advance()
            expr = self.parse_expr()
            self.expect("PUNCT", ")")
            return expr

        if tok.kind == "IDENT":
            low = tok.value.lower()
            if low == "inf":
                self.advance()
                return ast.NumberLit(line=tok.line, value=float("inf"))
            if low == "eps":
                self.advance()
                return ast.NumberLit(line=tok.line, value=0.0, is_eps=True)
            if low == "na":
                self.advance()
                return ast.NumberLit(line=tok.line, value=NA)
            if low == "pi" and low not in self.declared:
                self.advance()
                return ast.NumberLit(line=tok.line, value=3.141592653589793)
            if low == "yes":
                self.advance()
                return ast.NumberLit(line=tok.line, value=1.0)
            if low == "no":
                self.advance()
                return ast.NumberLit(line=tok.line, value=0.0)

            if low == "undf":
                self.advance()
                return ast.NumberLit(line=tok.line, value=UNDF)

            if low not in self.declared:
                call = self.peek(1).value == "(" and self.peek(1).kind == "PUNCT"
                if low in NULLARY_FUNCTIONS and not call:
                    self.advance()
                    return ast.FuncCall(line=tok.line, name=low)
                # Aggregation: sum(domain, expr). Without a "," directly inside, prod(t) is a symbol.
                if low in AGGREGATE_FUNCS and call and self.pos + 1 in self._comma_parens:
                    return self._parse_aggregate()
                if (low in self.functions or low in BUILTIN_FUNCTIONS) and call:
                    return self._parse_func_call()

            return self._parse_symbol_ref()

        raise ParseError(f"Unexpected {_describe(tok)} in expression", tok.line, tok.col)

    def _parse_aggregate(self) -> ast.AggregateExpr:
        fn_tok = self.advance()
        self.expect("PUNCT", "(")
        domain = self._parse_domain_spec()
        self.expect("PUNCT", ",")
        body = self.parse_expr()
        self.expect("PUNCT", ")")
        return ast.AggregateExpr(
            line=fn_tok.line,
            func=fn_tok.value.lower(),
            domain=domain,
            body=body,
        )

    def _parse_domain_spec(self) -> ast.DomainSpec:
        """i, (i,j), arc(i,j) or (arc(i,j),k), each item and the whole with optional $conditions."""
        self.skip_newlines()
        start = self.peek()
        conds: list[ast.Expr] = []
        items: list[ast.IndexArg] = []
        grouped = self._at("(")
        if grouped:
            self.advance()
        while True:
            self.skip_newlines()
            if grouped and self._at("("):
                nested = self._parse_domain_spec()
                items.extend(nested.items)
                if nested.cond is not None:
                    conds.append(nested.cond)
            else:
                item = self._parse_index_arg()
                if item.is_literal or item.lag_expr is not None:
                    raise ParseError("Expected a set or index in the domain of a loop or aggregation", item.line)
                if self._at(".") and self.peek(1).kind == "IDENT" and self.peek(1).value.lower() == "local":
                    self.pos += 2
                    item.local = True
                items.append(item)
            self._parse_conditions(conds)
            if not (grouped and self.match("PUNCT", ",")):
                break
        if grouped:
            self.expect("PUNCT", ")")
            self._parse_conditions(conds)
        return ast.DomainSpec(line=start.line, items=items, cond=_all_of(conds))

    def _parse_conditions(self, conds: list[ast.Expr]) -> None:
        while self.match("OP", "$"):
            conds.append(self._parse_dollar_cond_expr())

    def _parse_index_list(self) -> list[ast.IndexArg]:
        """Index arguments up to and including ")"; the "(" is already consumed."""
        args = [self._parse_index_arg()]
        while self.match("PUNCT", ","):
            args.append(self._parse_index_arg())
        self.expect("PUNCT", ")")
        return args

    def _parse_func_call(self) -> ast.FuncCall:
        fn_tok = self.advance()
        self.expect("PUNCT", "(")
        args: list[ast.Expr] = []
        self.skip_newlines()
        if not (self.peek().kind == "PUNCT" and self.peek().value == ")"):
            while True:
                args.append(self.parse_expr())
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ",":
                    self.advance()
                    continue
                break
        self.expect("PUNCT", ")")
        name = fn_tok.value.lower()
        return ast.FuncCall(line=fn_tok.line, name=self.functions.get(name, name), args=args)

    def _parse_symbol_ref(self) -> ast.SymbolRef:
        name_tok = self.expect("IDENT")
        attr: Optional[str] = None
        indices: list[ast.IndexArg] = []

        # Attribute before indices: x.up(i,j) or x.l(i,j)
        if self.peek().kind == "OP" and self.peek().value == ".":
            self.advance()
            attr = self.expect("IDENT", skip_nl=False).value.lower()

        # Indices: (i, j) or ('seattle', t-1) or (arc(i,j), k)
        if self._at("(") and attr not in UNINDEXED_ATTRS:
            self.advance()
            indices = self._parse_index_list()

        # Attribute after indices: x(i,j).l (less common, still nice to support)
        if attr is None and self.peek().kind == "OP" and self.peek().value == ".":
            self.advance()
            attr = self.expect("IDENT", skip_nl=False).value.lower()

        return ast.SymbolRef(
            line=name_tok.line,
            name=name_tok.value.lower(),
            indices=indices,
            attr=attr,
        )

    def _parse_index_arg(self) -> ast.IndexArg:
        self.skip_newlines()
        tok = self.peek()

        # Quoted literal label like 'seattle' or "new-york"
        if tok.kind == "STRING":
            self.advance()
            return ast.IndexArg(
                line=tok.line,
                expr=ast.StringLit(line=tok.line, value=fold_label(tok.value.rstrip())),
                is_literal=True,
            )

        # Identifier or set filter arc(i,j), with optional lead/lag: t-1, t+1, t--1, t++1, t-k, t+k
        if tok.kind == "IDENT":
            ident = self.advance()
            ref = ast.SymbolRef(line=ident.line, name=ident.value.lower())
            if self._at("("):
                self.advance()
                ref.indices = self._parse_index_list()
            nxt = self.peek()
            if nxt.kind == "OP" and nxt.value in ("+", "-", "++", "--"):
                op = self.advance().value
                circular = op in ("++", "--")
                is_neg = op in ("-", "--")
                self.skip_newlines()
                rhs_expr = self._parse_multiplicative()
                lag_expr: ast.Expr = (
                    ast.UnaryOp(line=ident.line, op="-", operand=rhs_expr)
                    if is_neg
                    else rhs_expr
                )
                if self.peek().kind == "OP" and self.peek().value in ("+", "-"):
                    raise ParseError(
                        f"A lag or lead of several terms needs parentheses: {ident.value}{op}(...)", ident.line, ident.col)

                static_lag = 0
                if isinstance(rhs_expr, ast.NumberLit) and lag_expr is rhs_expr:
                    static_lag = int(round(rhs_expr.value))
                elif (
                    isinstance(lag_expr, ast.UnaryOp)
                    and lag_expr.op == "-"
                    and isinstance(lag_expr.operand, ast.NumberLit)
                ):
                    static_lag = -int(round(lag_expr.operand.value))

                return ast.IndexArg(
                    line=ident.line,
                    expr=ref,
                    lag=static_lag,
                    lag_expr=lag_expr,
                    circular=circular,
                )
            return ast.IndexArg(line=ident.line, expr=ref)

        # Fallback: numeric literal index like '1'
        if tok.kind == "NUMBER":
            self.advance()
            return ast.IndexArg(
                line=tok.line,
                expr=ast.StringLit(line=tok.line, value=tok.value),
                is_literal=True,
            )

        raise ParseError(f"Invalid index argument: {_describe(tok)}", tok.line, tok.col)


BUILTIN_FUNCTIONS = {
    "ncpvupow", "ncpvusin", "sigmoid",
    "exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "power",
    "sin", "cos", "tan", "arcsin", "arccos", "arctan",
    "min", "max", "round", "floor", "ceil", "trunc", "mod", "sign",
    "ord", "card", "sameas", "diag", "ifthen",
    "mapval", "uniform", "uniformint", "normal", "randtriangle", "centropy", "entropy", "edist", "errorf",
    "frac", "fact", "div", "div0", "sinh", "cosh", "tanh", "signpower", "vcpower", "rpower", "cvpower",
    "poly", "arctan2", "gamma", "loggamma", "binomial",
    "slexp", "sqexp", "sllog10", "sqlog10", "slrec", "sqrec",
    "gyear", "gmonth", "gday", "ghour", "gminute", "gsecond",
    "bool_and", "bool_or", "bool_not", "bool_xor", "bool_imp", "bool_eqv",
    "jobstatus", "jobkill", "jobterminate", "sleep",
    "handlecollect", "handledelete", "handlestatus", "handlesubmit", "readycollect",
    "rel_eq", "rel_ne", "rel_gt", "rel_ge", "rel_lt", "rel_le",
}
# Functions without arguments, written with or without "()"
NULLARY_FUNCTIONS = {
    "timeelapsed", "timeexec", "timecomp", "timestart", "timeclose", "execerror", "errorlevel", "heapsize",
    "heapfree", "heaplimit", "jnow", "jstart", "execseed", "gamsrelease", "gamsversion", "jobhandle",
}
BUILTIN_FUNCTIONS |= NULLARY_FUNCTIONS
# Words that this parser may take for something else than the name of a symbol
RESERVED_WORDS = frozenset({
    *DECL_KEYWORDS, *PUT_ACTIONS, *VAR_TYPE_KEYWORDS, *AGGREGATE_FUNCS, *END_KEYWORDS, *BUILTIN_FUNCTIONS,
    "else", "elseif", "until", "then", "do", "to", "downto", "by", "using", "use", "us", "local", "all",
    "and", "or", "xor", "not", "imp", "eqv", "eq", "ne", "lt", "le", "gt", "ge", "inf", "eps", "na", "undf", "yes", "no", "pi",
})


def _all_of(conds: list[ast.Expr]) -> Optional[ast.Expr]:
    """Several $conditions joined with "and"."""
    out: Optional[ast.Expr] = None
    for cond in conds:
        out = cond if out is None else ast.BinaryOp(line=out.line, op="and", left=out, right=cond)
    return out


# ----------------------------------------------------------------------
# Data block parsers (Sets, Parameters, Tables)
# ----------------------------------------------------------------------


def _constant(text: str, line: int, switches: DataSwitches, row: int) -> float:
    """The value of ``[expression]`` or ``{expression}`` in a data statement (User's Guide, "Constant Evaluation")."""
    inner = " ".join(text[1:-1].split()).translate(str.maketrans("[{]}", "(())"))
    if _NUMBER.fullmatch(inner) or inner in ("eps", "na", "undf"):
        return _parse_gams_number(inner, line, switches=switches, row=row)
    converted: list[float] = []  # numbers out of range under $offDigit

    def number(literal: str) -> float:
        value = float(literal)
        if 1e-275 < abs(value) < 1e300:
            return value
        value = _in_range(value, literal, line, row in switches.digit)
        if value != value or _is_eps(value):
            converted.append(value)
        return value

    undf = row in switches.undf
    try:
        expr = CTExpr(inner, lambda name, arg: None, constant=not undf, nonstop=undf, number=number)
        value = expr.evaluate()
        if inner[expr.pos:].strip():
            raise CTExprError(f"unexpected {inner[expr.pos:].strip()!r}")
        if not undf and not converted and not is_na(value) and (value != value or math.isinf(value) and "inf" not in inner):
            raise CTExprError("the result is undefined, which data can only be after $onUNDF")
    except CTExprError as exc:
        raise ParseError(f"Invalid constant expression {text!r}: {exc}", line) from exc
    if value != value:
        return NA if is_na(value) else UNDF
    return value or (EPS if converted else 0.0)  # -0.0 stands for EPS


def _in_range(value: float, text: str, line: int, digit: bool) -> float:
    """``value``, read from ``text``. $offDigit makes numbers out of range UNDF or EPS (User's Guide, "$offDigit")."""
    size = abs(value)
    if 1e-275 < size < 1e300:
        return value
    if size >= 1e300:
        if digit:
            raise ParseError(
                f"Invalid numeric literal {text!r}: too large, numbers must be smaller than 1e300 (GAMS error 106). Write INF, "
                "or $offDigit to read it as UNDF", line)
        return UNDF
    if not text.lower().partition("e")[0].strip("+-.0 \t\r\n"):
        return 0.0
    if size > 1e-285:
        if digit:
            logging.getLogger(__name__).warning("Line %d: very small exponent in %r (GAMS warning 595)", line, text)
        return value
    if digit:
        raise ParseError(
            f"Invalid numeric literal {text!r}: too close to 0 (GAMS error 594). Write 0 or EPS, or $offDigit to "
            "read it as EPS", line)
    return EPS


def _parse_gams_number(
    text: str, line: int, acronyms: Mapping[str, float] = {}, switches: DataSwitches = DataSwitches(), row: int = 0
) -> float:
    """The value of a data entry in ``line``, which is ``row`` of the data that ``switches`` are for."""
    s = text.strip().lower()
    if _NUMBER.fullmatch(s):
        value = float(s)
        return value if 1e-275 < abs(value) < 1e300 else _in_range(value, text, line, row in switches.digit)
    if s[:1] in ("[", "{") and s[-1:] == {"[": "]", "{": "}"}[s[0]]:
        return _constant(s, line, switches, row)
    if s in acronyms:
        return acronyms[s]
    if s in ("inf", "+inf"):
        return float("inf")
    if s == "-inf":
        return float("-inf")
    if s == "eps":
        return EPS
    if s == "yes":
        return 1.0
    if s == "no":
        return 0.0
    if s == "undf" and row not in switches.undf:
        raise ParseError("UNDF can only be entered after $onUNDF; use NA for a value that is not available", line)
    if s in ("na", "undf"):
        return NA if s == "na" else UNDF
    hint = ". Use a decimal point, for example 1.25." if "," in text else ""
    raise ParseError(f"Invalid numeric literal {text!r}{hint}", line)


_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", re.ASCII)


def _nested(depth: int) -> str:
    """A regular expression for a text in brackets with others inside, down to ``depth``."""
    inner = _nested(depth - 1) if depth else "(?!)"
    return rf"(?:\[(?:[^][{{}}\n]|{inner})*\]|\{{(?:[^][{{}}\n]|{inner})*\}})"


_BRACKETS = re.compile(_nested(4))  # a constant expression in data


def _is_scalar_data(raw: str) -> bool:
    """Whether ``/ ... /`` of a parameter without domain holds one number, not labels with values."""
    words = raw.split()
    if (constant := _BRACKETS.match(raw.strip())) is not None:
        return constant.end() == len(raw.strip())
    return (len(words) <= 1 or words[0] in ("+", "-")) and "'" not in raw and '"' not in raw and "=" not in raw and "," not in raw


def _parse_scalar_data(raw: str, line: int, acronyms: Mapping[str, float], switches: DataSwitches) -> float:
    """The number in ``/ ... /``; $onEps leaves scalars alone."""
    row = raw.count("\n", 0, len(raw) - len(raw.lstrip()))
    return _parse_gams_number(raw, line + row, acronyms, switches, row)


# The labels of data in the order in which the text has them, with their places in the label expression: from 0 on, or
# up to -1 in the columns of a table. The last place holds the attributes in the data of variables and equations.
Found = list[tuple[str, int]]


def _csv_cells(text: str, line: int) -> list[str]:
    """The cells of a line under $onDelim, without empty ones at the end, where GAMS allows a comma."""
    try:
        reader = csv.reader([text], delimiter="," if "," in text else "\t", skipinitialspace=True, strict=True)
        cells = [cell.strip() for cell in next(reader, [])]
    except csv.Error as exc:
        raise ParseError(f"Invalid comma delimited data {text.strip()!r}: {exc}", line) from exc
    while cells and not cells[-1]:
        cells.pop()
    return [c[1:-1] if len(c) > 1 and c[0] == c[-1] == "'" else c for c in cells]  # csv knows double quotes only


def _split_at_dots(cells: list[str], count: int) -> tuple[str, ...]:
    """``count`` labels from the cells; a dot separates labels, too, unless that gives another number of them."""
    parts = tuple(cells) if len(cells) == count else tuple(part.strip() for cell in cells for part in cell.split("."))
    return parts if len(parts) == count and all(parts) else ()


def _undelimited(raw: str, dim: int, switches: DataSwitches, kind: str, line: int) -> str:
    """List data with the lines under $onDelim written as ``'a'.'b' value`` or ``'a'.'b' "text"``."""
    if not switches.delim:
        return raw
    lines = raw.split("\n")
    for n, text in enumerate(lines):
        if n not in switches.delim:
            continue
        cells = _csv_cells(text, line + n)
        if not cells:
            lines[n] = ""
            continue
        count = dim or 1  # a set without domain has one label per element
        if kind == "set":
            labels, last = _split_at_dots(cells, count), ""
            if not labels:
                labels, last = _split_at_dots(cells[:count], count), _quoted_text(" ".join(cells[count:]))
        else:
            labels, last = _split_at_dots(cells[:-1], count), cells[-1]
        if not labels:
            raise ParseError(
                f"Expected {count} label(s) and a {'text' if kind == 'set' else 'value'} in the comma delimited line "
                f"{lines[n].strip()!r}", line + n)
        lines[n] = f"{'.'.join(map(_quoted_label, labels))} {last}"
    return "\n".join(lines)


def _delimited_table(
    rows: list[str], at: list[int], dim: int, fold: bool, found: Optional[Found] = None
) -> list[tuple[tuple[str, ...], str, int]]:
    """(key, value, line) for the cells of a comma delimited table: a header, whose first cells do not count, and rows.

    ``at`` holds the line of each row.
    """
    header, *body = [_csv_cells(row, line) for row, line in zip(rows, at)]
    line = at[0]
    if not header:
        raise ParseError("The first line of a comma delimited table must hold its column labels", line)
    depth = len(header[-1].split("."))
    if dim and depth >= dim:
        depth = 1  # the dot belongs to the label
    blank = next(n for n, cell in enumerate(header) if cell)
    row_dim = dim - depth if dim else max(blank, 1)
    if blank:
        n_label = blank
    else:  # "dummy,c1,c2" or "i,j,c1,c2": the first row tells whether each row label has a cell of its own
        n_label = 1 if row_dim == 1 or (body and len(_split_at_dots(body[0][:1], row_dim)) == row_dim) else row_dim
    columns = [_split_at_dots([cell], depth) if cell else None for cell in header[n_label:]]
    if () in columns:
        raise ParseError(f"Expected {depth} label(s) per column in the comma delimited line {rows[0].strip()!r}", line)
    if found is not None:
        found += [(label, place - depth) for column in columns if column for place, label in enumerate(column)]
    out: list[tuple[tuple[str, ...], str, int]] = []
    for n, cells in enumerate(body, 1):
        if not cells:
            continue
        line = at[n]
        labels = _split_at_dots(cells[:n_label], row_dim)
        if not labels:
            raise ParseError(f"Expected {row_dim} row label(s) in the comma delimited line {rows[n].strip()!r}", line)
        if found is not None:
            found += [(label, 0) for label in labels]
        for place, value in enumerate(cells[n_label:]):
            if not value:
                continue
            column = columns[place] if place < len(columns) else None
            if column is None:
                raise ParseError(f"Value {value!r} has no column label in the comma delimited line {rows[n].strip()!r}", line)
            key = labels + column
            out.append((tuple(map(fold_label, key)) if fold else key, value, line))
    return out


def _quoted_label(label: str) -> str:
    return "'" + label.replace("'", "''") + "'"


def _quoted_text(text: str) -> str:
    """Element text, in the quotes it does not contain."""
    return f'"{text}"' if '"' not in text else f"'{text}'" if "'" not in text else text


MAX_RANGE_EXPANSION = 1_000_000
MAX_PRODUCT = 10_000_000  # tuples of an entry such as (1*100).(1*100)
# Prefix of a key component that stands for the elements of a set: set.c or #c in a data block
SET_REFERENCE = "\0set:"
# Prefix of a key component that encodes a deferred matching expression (e.g. #i:#j)
MATCH_EXPR = "\0match:"
_SET_NAME = re.compile(r"\s*\.\s*([A-Za-z_]\w*)")
_HASH_NAME = re.compile(r"#\s*([A-Za-z_]\w*)")
_STAR = re.compile(r"[ \t]*\*")
_RANGE_END = re.compile(r"""[ \t]*(?:'([^']+)'|"([^"]+)"|([^\s.,:()='"*]+))""")
_DOT = re.compile(r"\.\s*|[ \t]+\.(?=[\s'\"(#A-Za-z_])\s*")  # blanks may surround the dot of a tuple, "a .5" is a value
_DOT_DIGIT = re.compile(r"[ \t]+\.(?=\d)")  # except where the dimension asks for another label
_PLAIN_LABEL = re.compile(r"[^\W_][\w+-]*")
_COLON = re.compile(r"[ \t]*:[ \t]*")


def _has_dynamic(tuples: list[tuple[str, ...]]) -> bool:
    return any(label.startswith((SET_REFERENCE, MATCH_EXPR)) for tup in tuples for label in tup)


def _has_match(tuples: list[tuple[str, ...]]) -> bool:
    return any(label.startswith(MATCH_EXPR) for tup in tuples for label in tup)


def _to_expr_tree(tuples: list[tuple[str, ...]]) -> Any:
    """Serialize a list of label tuples (possibly containing SET_REFERENCE / MATCH_EXPR) for runtime evaluation."""
    if any(isinstance(part, _Embedded) for key in tuples for part in key):
        raise ParseError("Embedded values with dynamic matching are not supported")
    if not _has_dynamic(tuples):
        return ["lit", [list(t) for t in tuples]]
    if len(tuples) == 1 and len(tuples[0]) == 1:
        part = tuples[0][0]
        if part.startswith(MATCH_EXPR):
            return json.loads(part[len(MATCH_EXPR):])
        if part.startswith(SET_REFERENCE):
            return ["set", part[len(SET_REFERENCE):]]
    branches: list[Any] = []
    for tup in tuples:
        if len(tup) == 1 and tup[0].startswith(MATCH_EXPR):
            branches.append(json.loads(tup[0][len(MATCH_EXPR):]))
        elif len(tup) == 1 and tup[0].startswith(SET_REFERENCE):
            branches.append(["set", tup[0][len(SET_REFERENCE):]])
        elif any(p.startswith((SET_REFERENCE, MATCH_EXPR)) for p in tup):
            node: Any = None
            for p in tup:
                if p.startswith(MATCH_EXPR):
                    cur: Any = json.loads(p[len(MATCH_EXPR):])
                elif p.startswith(SET_REFERENCE):
                    cur = ["set", p[len(SET_REFERENCE):]]
                else:
                    cur = ["lit", [[p]]]
                node = cur if node is None else ["dot", node, cur]
            branches.append(node)
        else:
            branches.append(["lit", [list(tup)]])
    return branches[0] if len(branches) == 1 else ["union", branches]


def _expand_range(left: str, right: str, line: int = 0) -> list[str]:
    """The labels of ``left*right``, which differ in one number only: t1*t5, 1*10, a1b*a20b or 2010*2000; or a*e."""
    token = f"{left}*{right}"
    if re.fullmatch(r"[a-z]\*[a-z]|[A-Z]\*[A-Z]", token) and left != right:  # only seen in the test library of GAMS, such as vardat02
        step = 1 if left <= right else -1
        return [chr(k) for k in range(ord(left), ord(right) + step, step)]
    ends = [re.fullmatch(r"(.*?)(\d+)(\D*)", end, re.DOTALL) for end in (left, right)]
    if None in ends or any(fold_label(ends[0][n]) != fold_label(ends[1][n]) for n in (1, 3)):
        raise ParseError(f"Invalid set range {token!r}: its ends must differ in one number only", line)
    prefix, suffix, digits = ends[0][1], ends[0][3], [end[2] for end in ends]
    start, end = map(int, digits)
    if abs(end - start) > MAX_RANGE_EXPANSION:
        raise ParseError(
            f"Set range {token!r} expands to {abs(end - start) + 1} elements, exceeding maximum of {MAX_RANGE_EXPANSION}", line)
    width = max((len(d) for d in digits if d[0] == "0" and len(d) > 1), default=0)
    if [str(start).zfill(width), str(end).zfill(width)] != digits:
        raise ParseError(f"Invalid set range {token!r}: its numbers have leading zeros of different width", line)
    step = 1 if start <= end else -1
    return [f"{prefix}{str(k).zfill(width)}{suffix}" for k in range(start, end + step, step)]


# Keep embedded values alongside their labels through Cartesian products and ranges.
class _Embedded(str):
    """A factor or text attached to a tuple, never a label or an index position."""


_GROUP_TEXT = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|[^,()'"]+""")
_GROUP_NUMBER = re.compile(r"[^,()\s=]+")


def _consume_label_expr(
    text: str, pos: int, line: int, fold: bool = True, strict: bool = True, embedded: str = "",
    found: Optional[Found] = None, place: int = 0,
) -> tuple[list[tuple[str, ...]], int]:
    """Consume a GAMS label/tuple expression starting at `pos`; ``fold`` makes labels lower case.

    ``found`` collects the labels, of which the first stands at ``place``.

    Supports:
    - Quoted single labels preserving internal dots: 'v1.0' -> [('v1.0',)]
    - Dotted tuples: 'a'.'b' -> [('a', 'b')], a.b -> [('a', 'b')]
    - Tuple grouping: a.(b,c) -> [('a', 'b'), ('a', 'c')]
    - Cartesian tuple grouping: (a,b).(c,d) -> [('a','c'), ('a','d'), ('b','c'), ('b','d')]
    - Unquoted ranges: t1*t3 -> [('t1',), ('t2',), ('t3',)]
    """
    n = len(text)

    def _parse_factor(idx: int) -> tuple[list[tuple[str, ...]], int]:
        """The next factor, whose labels go to ``found``."""
        nonlocal place
        factor, end = _read_factor(idx)
        if found is not None:
            if text[idx] != "(":  # whose entries are there already
                found.extend([(key[0], place) for key in factor if not key[0].startswith(SET_REFERENCE)])
            place += _width(factor)
        return factor, end

    def _read_factor(idx: int) -> tuple[list[tuple[str, ...]], int]:
        if idx >= n:
            raise ParseError("Expected label in data block", line)
        ch = text[idx]

        # Quoted label (literal: do NOT split on '.' or expand '*')
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            buf: list[str] = []
            while idx < n:
                c = text[idx]
                if c == quote:
                    if idx + 1 < n and text[idx + 1] == quote:
                        buf.append(quote)
                        idx += 2
                        continue
                    idx += 1
                    break
                buf.append(c)
                idx += 1
            else:
                raise ParseError("Unterminated quoted label in data block", line)
            label = "".join(buf).rstrip()  # blanks at the end of a label do not count
            _check_length(label, line)
            label = fold_label(label) if fold else label
            if star := _STAR.match(text, idx):
                return _range(label, star.end())
            return [(label,)], idx

        if ch == "#" and (match := _HASH_NAME.match(text, idx)):
            return [(SET_REFERENCE + match[1].lower(),)], match.end()

        # Parenthesized tuple group: (b, c, d1*d3)
        if ch == "(":
            idx += 1
            group_tuples: list[tuple[str, ...]] = []
            while idx < n:
                while idx < n and text[idx] in (" ", "\t", "\r", "\n"):
                    idx += 1
                if idx < n and text[idx] == ")":
                    idx += 1
                    break
                sub_tuples, idx = _consume_label_expr(text, idx, line, fold, strict, embedded, found, place)
                if embedded:
                    while idx < n and text[idx].isspace():
                        idx += 1
                    if idx < n and text[idx] not in ",)":
                        if embedded == "text":
                            match = _GROUP_TEXT.match(text, idx)
                        else:
                            if text[idx] == "=":
                                idx += 1
                                while idx < n and text[idx].isspace():
                                    idx += 1
                            match = _BRACKETS.match(text, idx) or _GROUP_NUMBER.match(text, idx)
                        if not match:
                            raise ParseError("Expected embedded value in tuple", line)
                        value = match[0].strip()
                        if embedded == "text" and value.startswith(("'", '"')):
                            value = value[1:-1]
                        sub_tuples = [key + (_Embedded(value),) for key in sub_tuples]
                        idx = match.end()
                group_tuples.extend(sub_tuples)
                while idx < n and text[idx] in (" ", "\t", "\r", "\n"):
                    idx += 1
                if idx < n and text[idx] == ",":
                    idx += 1
                    continue
                if idx < n and text[idx] == ")":
                    idx += 1
                    break
                raise ParseError(f"Expected ',' or ')' in tuple group at {text[idx:idx+10]!r}", line)
            else:
                raise ParseError("Unterminated '(' in tuple group", line)
            if not group_tuples:
                raise ParseError("Empty tuple group '()' in data block", line)
            return group_tuples, idx

        # Unquoted label atom (runs until whitespace or structural delimiter)
        start = idx
        while idx < n and text[idx] not in (" ", "\t", "\r", "\n", ".", ":", ",", "(", ")", "=", "'", '"'):
            idx += 1
        if idx == start:
            raise ParseError(f"Unexpected character {text[idx]!r} in data label", line)
        atom = fold_label(text[start:idx]) if fold else text[start:idx]
        if atom.lower() == "set" and (match := _SET_NAME.match(text, idx)):
            return [(SET_REFERENCE + match[1].lower(),)], match.end()
        if "*" in atom:
            left, _, right = atom.partition("*")
            if left and not right:  # "1* 5"
                return _range(left, idx)
            if "*" in right or not left:
                raise ParseError(f"Unexpected '*' in data label {atom!r}", line)
            return [(item,) for item in _expand_range(left, right, line)], idx
        if star := _STAR.match(text, idx):
            return _range(atom, star.end())
        if len(atom) > 63:
            _check_length(atom, line)
        if strict and not _PLAIN_LABEL.fullmatch(atom):
            raise ParseError(
                f"Label {atom!r} needs quotes: without them, a label has only letters, digits, '_', '+' and '-', and starts "
                "with a letter or digit", line)
        return [(atom,)], idx

    def _range(left: str, idx: int) -> tuple[list[tuple[str, ...]], int]:
        """The labels from ``left`` to the one that follows the star, with or without blanks and quotes."""
        end = _RANGE_END.match(text, idx)
        if end is None:
            raise ParseError(f"Expected a label after '*' in the set range {left!r}*", line)
        right = end[1] or end[2] or end[3]
        return [(item,) for item in _expand_range(left, fold_label(right) if fold else right, line)], end.end()

    tuples, pos = _parse_factor(pos)
    while True:
        if dot := _DOT.match(text, pos):
            next_factor, pos = _parse_factor(dot.end())
            if _has_match(tuples) or _has_match(next_factor):
                tuples = [(MATCH_EXPR + json.dumps(["dot", _to_expr_tree(tuples), _to_expr_tree(next_factor)]),)]
            elif len(tuples) * len(next_factor) > MAX_PRODUCT:
                raise ParseError(
                    f"{len(tuples)} times {len(next_factor)} elements in one data entry, exceeding maximum of {MAX_PRODUCT}", line)
            else:
                tuples = [lhs + rhs for lhs in tuples for rhs in next_factor]
        elif colon := _COLON.match(text, pos):
            next_factor, pos = _parse_factor(colon.end())
            if _has_dynamic(tuples) or _has_dynamic(next_factor):
                tuples = [(MATCH_EXPR + json.dumps(["match", _to_expr_tree(tuples), _to_expr_tree(next_factor)]),)]
            else:
                tuples = [lhs + rhs for lhs, rhs in zip(tuples, next_factor)]
        else:
            break
    return tuples, pos


def _width(tuples: list[tuple[str, ...]]) -> int:
    """Labels per tuple, without embedded values."""
    return sum(not isinstance(part, _Embedded) for part in tuples[0])


def _split_label_tuple(
    raw_label: str, line: int = 0, fold: bool = True, strict: bool = True, found: Optional[Found] = None
) -> list[tuple[str, ...]]:
    """Split a GAMS label/tuple expression into a list of element tuples; ``strict`` asks for quotes where GAMS does."""
    s = raw_label.strip()
    if not s:
        return []
    tuples, end_pos = _consume_label_expr(s, 0, line, fold, strict, found=found)
    if s[end_pos:].strip():
        raise ParseError(f"Unexpected trailing text {s[end_pos:]!r} in label {raw_label!r}", line)
    return tuples


def _check_length(label: str, line: int) -> None:
    if len(label) > 63:
        raise ParseError(f"Label {label!r} has {len(label)} characters; GAMS allows 63", line)


def _shown(key: Iterable[str]) -> str:
    """The labels of a data entry as written, with #i for the elements of set i."""

    def tree(node: Any) -> str:
        kind, *parts = node
        if kind == "set":
            return "#" + parts[0]
        if kind == "lit":
            labels = [".".join(label) for label in parts[0]]
            return labels[0] if len(labels) == 1 else f"({','.join(labels)})"
        return (":" if kind == "match" else ".").join(map(tree, parts))

    return ".".join(
        "#" + label[len(SET_REFERENCE):] if label.startswith(SET_REFERENCE)
        else tree(json.loads(label[len(MATCH_EXPR):])) if label.startswith(MATCH_EXPR) else label
        for label in key)


def _repeated(what: str, key: tuple[str, ...], line: int) -> NoReturn:
    raise ParseError(f"{what} {_shown(key)!r} appears more than once in the data of one statement. Remove one of them", line)


def _parse_set_data(
    raw: str, line: int, fold: bool = True, switches: DataSwitches = DataSwitches(), found: Optional[Found] = None
) -> list[ast.SetEntry]:
    """Parse contents inside `/ ... /` for a Set declaration."""
    entries: list[ast.SetEntry] = []
    seen: set[tuple[str, ...]] = set()
    for chunk, row in _split_entries(raw):
        c = chunk.strip()
        if not c:
            continue
        at = line + row
        tuples, next_pos = _consume_label_expr(c, 0, at, fold, embedded="text" if row in switches.embedded else "", found=found)
        desc = c[next_pos:].strip()
        if desc[:1] in ("'", '"') and desc and (rest := _TEXT_END[desc[0]].match(desc)) is not None:
            raise ParseError(
                f"Unexpected {rest[1].strip()!r} after the text of element {_shown(tuples[0])!r}. "
                "Is a comma or a closing quote missing?", at)
        desc = desc.strip("'\"")
        for tup in tuples:
            description = desc
            if row in switches.embedded:
                texts = [str(part) for part in tup if isinstance(part, _Embedded)]
                description = " ".join(filter(None, [*texts, desc]))
                tup = tuple(part for part in tup if not isinstance(part, _Embedded))
            if tup in seen and row not in switches.multi:
                _repeated("Element", tup, at)
            seen.add(tup)
            entries.append(ast.SetEntry(line=at, key=tup, description=description))
    return entries


# What follows a quoted text, other than blanks
_TEXT_END = {q: re.compile(rf"{q}(?:[^{q}]|{q}{q})*{q}(?!{q})\s*(\S.*)", re.DOTALL) for q in "'\""}


def _value_start(raw: str, pos: int, tuples: list[tuple[str, ...]], grouped: bool, embedded: bool) -> int:
    """A complete inner entry ends at a newline. A plain label can still await its value."""
    while pos < len(raw) and raw[pos].isspace():
        if grouped and raw[pos] == "\n":
            # Only $onEmbedded permits an outer value on a partially filled group.
            complete = all if embedded else any
            if complete(any(isinstance(part, _Embedded) for part in key) for key in tuples):
                return pos
        pos += 1
    if pos < len(raw) and raw[pos] == "=":
        pos += 1
        while pos < len(raw) and raw[pos].isspace():
            pos += 1
        if pos == len(raw) or raw[pos] == ",":
            raise ParseError("Missing number after '=' in data entry")
    return pos


def _tuple_values(
    tuples: list[tuple[str, ...]], token: str, line: int, switches: DataSwitches, row: int,
    acronyms: Mapping[str, float], kind: str,
) -> Iterator[tuple[tuple[str, ...], float]]:
    """Multiply inner factors and the optional outer value, in source order."""
    outer = _parse_gams_number(token, line, acronyms, switches, row) if token else None
    for key in tuples:
        factors = [str(part) for part in key if isinstance(part, _Embedded)]
        value = outer
        if factors:
            # VARDAT04 multiplies inner factors alone without $onEmbedded.
            if outer is not None and row not in switches.embedded:
                raise ParseError(f"Use $onEmbedded to combine inner and outer {kind} values", line)
            if len(factors) + bool(token) > 1 and any(
                    part.strip().lower() in acronyms for part in (*factors, token)):
                raise ParseError("Cannot multiply an acronym by another data value", line)
            key = tuple(part for part in key if not isinstance(part, _Embedded))
            value = 1.0
            for factor in factors:
                value = mul(value, _parse_gams_number(factor, line, acronyms, switches, row))
            if outer is not None:
                value = mul(value, outer)
        if value is None:
            raise ParseError(f"Malformed {kind} data entry: missing value after {_shown(key)!r}", line)
        yield key, EPS if value == 0.0 and row in switches.eps else value


def _parse_param_data(
    raw: str,
    dim: int,
    line: int,
    fold: bool = True,
    acronyms: Mapping[str, float] = {},
    switches: DataSwitches = DataSwitches(),
    found: Optional[Found] = None,
) -> tuple[dict[tuple[str, ...], float], set[tuple[str, ...]], Sequence[int]]:
    """Parse contents inside `/ ... /` for a Parameter declaration into (values, eps_keys, line of each value)."""
    data: dict[tuple[str, ...], float] = {}
    lines = array("l")
    eps_keys: set[tuple[str, ...]] = set()
    if dim == 0:
        if raw.strip():
            val = _parse_scalar_data(raw, line, acronyms, switches)
            data[()] = val or 0.0
            lines.append(line)
            if _is_eps(val):
                eps_keys.add(())
        return data, eps_keys, lines
    raw = _undelimited(raw, dim, switches, "parameter", line)

    n = len(raw)
    pos = counted = 0
    first_line = line
    sets = False  # whether there are references to sets
    while pos < n:
        # Skip whitespace and commas
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        line += raw.count("\n", counted, pos)
        counted = pos
        # Consume label/tuple expression
        tuples, pos = _consume_label_expr(raw, pos, line, fold, embedded="number", found=found)
        while (dot := _DOT_DIGIT.match(raw, pos)) and not _has_dynamic(tuples) and (
                _width(tuples) < dim):
            more, pos = _consume_label_expr(raw, dot.end(), line, fold, found=found)
            tuples = [left + right for left in tuples for right in more]

        # Skip whitespace and optional '='
        grouped = "(" in raw[counted:pos]
        pos = _value_start(raw, pos, tuples, grouped, line - first_line in switches.embedded)

        # Read numeric value token up to whitespace or comma
        val_token, pos = _value_token(raw, pos)
        value_line = line + raw.count("\n", counted, pos)
        sets = sets or _has_dynamic(tuples)
        row = value_line - first_line
        if grouped:
            entries = _tuple_values(tuples, val_token, value_line, switches, row, acronyms, "parameter")
        else:
            if not val_token:
                raise ParseError(f"Malformed parameter data entry: missing value after {_shown(tuples[0])!r}", line)
            val = _parse_gams_number(val_token, value_line, acronyms, switches, row)
            is_eps = val == 0.0 and (_is_eps(val) or row in switches.eps)
            val = val or 0.0
        for tup in tuples:
            if grouped:
                tup, val = next(entries)
                is_eps = _is_eps(val)
                val = val or 0.0
            if len(tup) < dim and not any(label.startswith((SET_REFERENCE, MATCH_EXPR)) for label in tup):
                raise ParseError(
                    f"Parameter data entry {_shown(tup)!r} has dimension {len(tup)}, expected {dim}",
                    line,
                )
            if tup not in data:
                lines.append(line)
            elif line - first_line not in switches.multi:
                _repeated("Label", tup, line)
            elif sets:  # the order counts: in "a 1, #i 2, a 3" a is 3
                del lines[list(data).index(tup)], data[tup]
                lines.append(line)
            data[tup] = val
            if is_eps:
                eps_keys.add(tup)
            elif eps_keys:
                eps_keys.discard(tup)

    return data, eps_keys, lines


def _value_token(raw: str, pos: int) -> tuple[str, int]:
    """The number or the constant expression in brackets at ``pos``, and where it ends."""
    match = _VALUE.match(raw, pos)
    if match[0][:1] in ("[", "{"):
        match = _BRACKETS.match(raw, pos) or match
    return match[0], match.end()


_VALUE = re.compile(r"[^ \t\r\n,]*")


def _data_attribute(key: tuple[str, ...], kind: str, line: int) -> str:
    """The attribute at the end of a label in the data of a variable or equation, such as ``a.up``."""
    attr = fold_label(key[-1])
    if attr not in ("l", "m", "lo", "up", "scale") and (attr not in ("fx", "prior") or kind == "equation"):
        raise ParseError(
            f"Expected an attribute (l, m, lo, up{'' if kind == 'equation' else ', fx, prior'} or scale) at the end of {_shown(key)!r}: "
            f"the data of a {kind} are the values of its attributes, for example up 5, or a.up 5 for the element a", line)
    return attr


def _table_attributes(
    data: Mapping[tuple[str, ...], float], eps_keys: set[tuple[str, ...]], lines: Sequence[int], kind: str
) -> list[tuple[tuple[str, ...], str, float, int]]:
    """The cells of ``Variable Table x(i)``, whose last label is an attribute, as ``_parse_var_data`` gives them."""
    return [(key[:-1], _data_attribute(key, kind, line), EPS if key in eps_keys else value, line)
            for (key, value), line in zip(data.items(), lines)]


def _parse_var_data(
    raw: str,
    line: int,
    switches: DataSwitches = DataSwitches(),
    kind: str = "variable",
    fold: bool = True,
    found: Optional[Found] = None,
) -> list[tuple[tuple[str, ...], str, float, int]]:
    """The (key, attribute, value, line) in the ``/ ... /`` of a variable or equation, such as ``/ a.lo 1, (a,b).up 5 /``."""
    entries: list[tuple[tuple[str, ...], str, float, int]] = []
    seen: set[tuple[str, ...]] = set()
    n = len(raw)
    pos = counted = 0
    first_line = line
    while pos < n:
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        line += raw.count("\n", counted, pos)
        counted = pos
        labels: Optional[Found] = None if found is None else []
        tuples, pos = _consume_label_expr(raw, pos, line, fold, embedded="number", found=labels)
        if found is not None:
            attributes = _width(tuples) - 1
            found += [entry for entry in labels or () if entry[1] != attributes]

        grouped = "(" in raw[counted:pos]
        pos = _value_start(raw, pos, tuples, grouped, line - first_line in switches.embedded)

        val_token, pos = _value_token(raw, pos)
        value_line = line + raw.count("\n", counted, pos)
        for tup, val in _tuple_values(tuples, val_token, value_line, switches, value_line - first_line, {}, kind):
            attr = _data_attribute(tup, kind, line)
            if tup in seen and line - first_line not in switches.multi:
                _repeated("Label", tup, line)
            seen.add(tup)
            entries.append((tup[:-1], attr, val, line))

    return entries


def _parse_model_equations(raw: str, line: int) -> tuple[list[str], dict[int, tuple[str, ...]]]:
    """Parse contents inside `/ ... /` for a Model declaration.

    Supports equation lists (`eq1, eq2`), `all`, additions (`+ eq1`), exclusions (`all - c2`,
    `all -c2 -c3`) and the MCP matches `eq.var`, `eq:(var1|var2)` and `(eq1|eq2):var`, returned as
    {position in the list: variables}. The names keep their order, since a name may be removed and
    added again. "-" marks those to remove, or with a match the equation to flip: `-eq.var`, which may
    also follow "+" or stand in parentheses.
    """
    eqs: list[str] = []
    pairs: dict[int, tuple[str, ...]] = {}
    n = len(raw)
    pos = 0
    while pos < n:
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        if flipped := _FLIPPED.match(raw, pos):
            pairs[len(eqs)] = _alternatives(flipped[3] or flipped[4], line)
            eqs.append(f"-{flipped[2].lower()}")
            pos = flipped.end()
            continue

        sign = "+"
        if raw[pos] in ("+", "-"):
            sign = raw[pos]
            pos += 1
            while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
                pos += 1
            if pos >= n:
                raise ParseError(f"Expected equation name after {sign!r} in Model declaration", line)

        if group := _EQUATION_LIST.match(raw, pos):
            for name in _alternatives(group[1], line):
                pairs[len(eqs)] = (group[2].lower(),)
                eqs.append(name if sign == "+" else f"-{name}")
            pos = group.end()
            continue
        if not (raw[pos].isalpha() or raw[pos] == "_"):
            raise ParseError(f"Unexpected token {raw[pos]!r} in Model equation list", line)

        start = pos
        while pos < n and (raw[pos].isalnum() or raw[pos] == "_"):
            pos += 1
        ident = raw[start:pos].lower()
        if pair := _PAIR.match(raw, pos):
            if ident == "all":
                raise ParseError("Cannot match 'all' with a variable in Model declaration", line)
            pairs[len(eqs)] = _alternatives(pair[1] or pair[2], line)
            pos = pair.end()

        if sign == "-":
            if ident == "all":
                raise ParseError("Cannot exclude 'all' in Model declaration", line)
            eqs.append(f"-{ident}")
        else:
            eqs.append(ident)

    if not eqs:
        eqs = ["all"]
    elif all(ident.startswith("-") and n not in pairs for n, ident in enumerate(eqs)):
        raise ParseError(
            "Model declaration excludes equations without specifying base equations (e.g. 'all - eq')",
            line,
        )
    return eqs, pairs


def _alternatives(text: str, line: int) -> tuple[str, ...]:
    names = tuple(name.strip().lower() for name in text.split("|"))
    for name in names:
        if not re.fullmatch(r"[a-z_]\w*", name):
            raise ParseError(f"Expected names separated by '|' in the match of a Model declaration, got {text!r}", line)
    return names


_FLIPPED = re.compile(  # -eq.var, + -eq.var or (-eq.var)
    r"(?:\+\s*)?(\()?\s*-\s*([A-Za-z_]\w*)\s*(?:[.:]\s*([A-Za-z_]\w*)|:\s*\(([^()]*)\))(?(1)\s*\))")
_PAIR = re.compile(r"\s*(?:[.:]\s*([A-Za-z_]\w*)|:\s*\(([^()]*)\))")
_EQUATION_LIST = re.compile(r"\(([^()]*)\)\s*:\s*([A-Za-z_]\w*)")
_TABLE_TOKEN_RE = re.compile(_BRACKETS.pattern + r"|(?:'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|[^\s'\"])+")


_CALL = re.compile(r"\s*([A-Za-z_]\w*)\s*\(")


def _parse_table_body(
    raw: str,
    dim: int,
    line: int,
    fold: bool = True,
    acronyms: Mapping[str, float] = {},
    switches: DataSwitches = DataSwitches(),
    found: Optional[Found] = None,
) -> tuple[dict[tuple[str, ...], float], set[tuple[str, ...]], Sequence[int]]:
    """Parse a column-aligned or (under $onDelim) comma delimited Table body.

    Returns ({(row..., col...): value}, eps_keys, line of each value); ``line`` is the one where ``raw`` starts.
    """
    first_line = line
    lines = [(n, ln.expandtabs(8)) for n, ln in enumerate(raw.split("\n")) if ln.strip()]
    if not lines:
        return {}, set(), ()

    def _labels(toks: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
        """Join the pieces of labels written as "a.  b" or "(a, b).c"."""
        out: list[tuple[str, int, int]] = []
        for text, start, end in toks:
            if out:
                prev = out[-1][0]
                dotted = prev.endswith((".", "*", ":")) or text.startswith(("*", ":")) or (
                    text.startswith(".") and not text[1:2].isdigit())
                if dotted or prev.count("(") > prev.count(")"):
                    if not dotted and not prev.endswith(("(", ",")) and not text.startswith((",", ")")):
                        raise ParseError("Embedded values in table labels are not supported", line)
                    out[-1] = (prev + text, out[-1][1], end)
                    continue
            out.append((text, start, end))
        return out

    def _tokens(text_line: str) -> list[tuple[str, int, int]]:
        return [(m.group(0), m.start(), m.end()) for m in _TABLE_TOKEN_RE.finditer(text_line)]

    def _expand(label: str, what: str, seen: set[tuple[str, ...]]) -> list[tuple[str, ...]]:
        """The labels of a row or a column; none of them may head another one."""
        labels: Optional[Found] = None if found is None else []
        tuples = _split_label_tuple(label, line, fold, found=labels)
        if found is not None:
            width = _width(tuples) if what == "column" else 0
            found.extend([(text, place - width) for text, place in labels or ()])
        _reject_set_references(tuples, "table", line)
        for tup in tuples:
            if tup in seen and line - first_line not in switches.multi:
                _repeated(f"The {what} label", tup, line)
            seen.add(tup)
        return tuples

    data: dict[tuple[str, ...], float] = {}
    eps_keys: set[tuple[str, ...]] = set()
    at = array("l")

    def _store(key: tuple[str, ...], value: float, line: int) -> None:
        is_eps_val = value == 0.0 and (_is_eps(value) or line - first_line in switches.eps)
        if key not in data:
            at.append(line)
        elif line - first_line not in switches.multi:
            raise ParseError(f"The table has two values for {'.'.join(key)!r}", line)
        data[key] = value or 0.0
        if is_eps_val:
            eps_keys.add(key)
        else:
            eps_keys.discard(key)

    delimited = [n for n, _ in lines if n in switches.delim]
    if delimited:
        if len(delimited) < len(lines):
            raise ParseError("A table must be comma delimited ($onDelim) as a whole", line)
        source = raw.split("\n")
        for key, text, line in _delimited_table([source[n] for n in delimited], [first_line + n for n in delimited], dim, fold, found):
            _store(key, _parse_gams_number(text, line, acronyms, switches, line - first_line), line)
        return data, eps_keys, at

    col_headers: list[tuple[list[tuple[str, ...]], int, int]] = []
    seen_columns: set[tuple[str, ...]] = set()  # of the whole table
    seen_rows: set[tuple[str, ...]] = set()  # of the part under one header
    row_dim = 0  # labels per row, if known
    expect_headers = True

    def _row_width(parts: list[tuple[str, int, int]]) -> int:
        """Count index positions, ignoring dots inside quoted labels and tuple alternatives."""
        label = "".join(text for text, _, _ in parts).removesuffix(".")
        keys = _split_label_tuple(label, line, fold)
        return len(keys[0]) if keys else 0

    prefix = ""
    for row_number, row_line in lines:
        line = first_line + row_number
        # Continuation table headers with '+' at start (GAMS multi-panel tables)
        if not expect_headers and row_line.lstrip().startswith("+"):
            if prefix:
                raise ParseError("Incomplete table row label before continuation header", line)
            row_line = row_line.replace("+", " ", 1)
            expect_headers = True
        if expect_headers:
            col_headers = [
                (_expand(text, "column", seen_columns), start, end) for text, start, end in _labels(_tokens(row_line))]
            seen_rows = set()
            row_dim = dim - len(col_headers[0][0][0]) if dim and col_headers else 0
            expect_headers = not col_headers  # "+" may stand on a line of its own
            continue

        toks = _tokens(row_line)
        if prefix:
            # Keep cell offsets relative to the physical line containing the values.
            text, start, end = toks[0]
            toks[0] = (prefix + text, start, end)
            prefix = ""
        # The row label is one token, plus more while dots or parentheses continue it
        n_label = 1
        while n_label < len(toks) and (
            len(_labels(toks[: n_label + 1])) == 1
            # "1 .2" is a label as long as the row needs more of them, else ".2" is a value
            or row_dim and toks[n_label][0].startswith(".") and _row_width(toks[:n_label]) < row_dim
        ):
            n_label += 1
        if len(toks) <= n_label:
            if row_dim and n_label > 1 and toks[-2][0].endswith(".") and _row_width(toks[:-1]) >= row_dim:
                raise ParseError("Incomplete table row label before a value", line)
            if toks and toks[-1][0].endswith("."):
                prefix = "".join(text for text, _, _ in toks)
            elif match := _CALL.match(row_line):  # not a label, but a statement such as loop(...), which would be lost
                raise ParseError(f"missing ';' before {match[1]!r}: the table above has no end", line)
            elif found is not None:
                with suppress(ParseError):
                    _split_label_tuple("".join(text for text, _, _ in toks), line, fold, strict=False, found=found)
            continue  # all cells blank

        label = "".join(text for text, _, _ in toks[:n_label])
        row_tuples = _expand(label, "row", seen_rows)

        used_cols: set[int] = set()
        complete = len(toks) - n_label == len(col_headers)
        for place, (raw_val, v_start, v_end) in enumerate(toks[n_label:]):
            overlaps = [
                idx
                for idx, (_, h_start, h_end) in enumerate(col_headers)
                if v_start < h_end and h_start < v_end
            ]
            if len(overlaps) > 1:
                raise ParseError(
                    f"Ambiguous table value {raw_val!r} on row {label!r} overlaps multiple column headers",
                    line,
                )
            if not overlaps and complete:
                # The published models REMES-EU and CLASH have such values: with one per column, there is no doubt
                overlaps = [place]
            if not overlaps:
                near = min(col_headers, key=lambda head: max(head[1] - v_end, v_start - head[2]))
                raise ParseError(
                    f"Table value {raw_val!r} on row {label!r} stands under no column label. "
                    f"Move it under its label (the nearest one is {'.'.join(near[0][0])!r})", line)
            best_idx = overlaps[0]

            if best_idx in used_cols:
                raise ParseError(f"Multiple table values map to the same column on row {label!r}", line)
            used_cols.add(best_idx)

            val = _parse_gams_number(raw_val, line, acronyms, switches, row_number)
            for row_tup in row_tuples:
                for h_tup in col_headers[best_idx][0]:
                    full_key = row_tup + h_tup
                    if dim > 0 and len(full_key) < dim:
                        raise ParseError(
                            f"Table entry {'.'.join(full_key)!r} has dimension {len(full_key)}, expected {dim}",
                            line,
                        )
                    _store(full_key, val, line)

    if prefix:
        raise ParseError(f"Incomplete table row label {prefix!r}", line)
    return data, eps_keys, at


def _reject_set_references(tuples: list[tuple[str, ...]], what: str, line: int) -> None:
    if any(label.startswith((SET_REFERENCE, MATCH_EXPR)) for tup in tuples for label in tup):
        raise ParseError(f"Set references (set.x, #x) are not supported in {what} data", line)


def _split_entries(raw: str) -> Iterable[tuple[str, int]]:
    """Split set data at commas and line ends that are outside quotes and tuple groups; with the row of each entry."""
    row = start = 0
    cur: list[str] = []
    in_q: Optional[str] = None
    depth = 0
    for at, ch in enumerate(raw):
        if ch == "\n":
            row += 1
            in_q = None  # an apostrophe in element text ends with its line
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
            continue
        if depth == 0 and ch in ",\n":
            yield "".join(cur), start
            cur = []
            start = row
            continue
        if ch in ("'", '"') and not APOSTROPHE.match(raw, at):
            in_q = ch
        # Only a "(" that starts an entry or follows a dot or colon opens a group; element text may hold others
        elif ch == "(" and (depth or "".join(cur).rstrip()[-1:] in ("", ".", ":")):
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        cur.append(" " if ch == "\n" else ch)
    yield "".join(cur), start
