"""Recursive-descent parser for the GAMS algebraic modeling language."""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from opengams.errors import LexError, ParseError
from opengams.gdx.exchange import LoadItem
from opengams.gdx.model import NA, UNDF
from opengams.lang import ast_nodes as ast
from opengams.lang.lexer import PreprocessedSource, Token, preprocess_gams, tokenize


DECL_KEYWORDS = {
    "set", "sets",
    "alias",
    "scalar", "scalars",
    "parameter", "parameters",
    "table",
    "variable", "variables",
    "free", "positive", "nonnegative", "negative", "binary", "integer",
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
    "execute_unload", "execute_load", "execute_loaddc", "execute",
}

VAR_TYPE_KEYWORDS = {"free", "positive", "nonnegative", "negative", "binary", "integer"}
AGGREGATE_FUNCS = {"sum", "prod", "smin", "smax"}
PROBLEM_TYPES = {"lp", "mip", "rmip", "nlp", "qcp", "dnlp", "minlp", "mcp", "cns"}


# Switches that change the meaning of data or statements in ways the runtime does not implement yet.
_UNIMPLEMENTED_MODES = {
    "delim", "dotscale", "embedded", "end", "eps", "epstozero", "undf", "uni", "warning",
}


def parse_gams(
    source: str,
    base_dir: Optional[str] = None,
    allow_file_io: bool = True,
    *,
    filename: Optional[str] = None,
    allow_exec: bool = False,
    gams_args: Optional[Mapping[str, str]] = None,
) -> ast.Program:
    """Parse GAMS source text into a Program AST."""
    pre = preprocess_gams(
        source,
        base_dir=base_dir,
        allow_file_io=allow_file_io,
        filename=filename,
        allow_exec=allow_exec,
        gams_args=gams_args,
    )
    _reject_unsupported(pre)
    try:
        return GAMSParser(tokenize(pre), pre).parse_program()
    except (LexError, ParseError) as exc:
        raise exc.locate(pre.source_map.origin(exc.line))


def _reject_unsupported(pre: PreprocessedSource) -> None:
    """Refuse sources whose switches would otherwise be silently lost."""
    for line, name, value in pre.modes.events:
        if value and name in _UNIMPLEMENTED_MODES:
            raise ParseError(f"$on{name} is not yet supported by the runtime", line, 1).locate(
                pre.source_map.origin(line)
            )


class GAMSParser:
    def __init__(self, tokens: list[Token], pre: PreprocessedSource) -> None:
        self.tokens = tokens
        self.pre = pre
        self.pos = 0

    # ------------------------------------------------------------------
    # Token navigation helpers
    # ------------------------------------------------------------------

    def peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def peek_non_nl(self, offset: int = 0) -> Token:
        """Peek the offset-th non-NEWLINE token ahead."""
        idx = self.pos
        seen = 0
        while idx < len(self.tokens):
            tok = self.tokens[idx]
            if tok.kind != "NEWLINE":
                if seen == offset:
                    return tok
                seen += 1
            idx += 1
        return self.tokens[-1]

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
            exp = f"{kind}({value})" if value else kind
            raise ParseError(f"Expected {exp}, got {got.kind}({got.value!r})", got.line, got.col)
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
            labels=self.pre.labels,
        )

    def parse_statement(self) -> ast.Statement:
        self.skip_newlines()
        tok = self.peek()
        if tok.kind == "CODE":
            self.advance()
            self.consume_optional_semicolon()
            return ast.EmbeddedCodeStmt(line=tok.line, block=self.pre.code_blocks[tok.line])
        if tok.kind != "IDENT":
            raise ParseError(f"Unexpected token {tok.value!r} at start of statement", tok.line, tok.col)

        kw = tok.value.lower()

        if kw in ("set", "sets"):
            return self.parse_set_decl()
        if kw == "alias":
            return self.parse_alias_decl()
        if kw in ("scalar", "scalars"):
            return self.parse_scalar_decl()
        if kw in ("parameter", "parameters"):
            return self.parse_param_decl()
        if kw == "table":
            return self.parse_table_decl()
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
        if kw in ("execute_unload", "execute_load", "execute_loaddc"):
            return self.parse_gdx_stmt()
        if kw == "execute":
            return self.parse_execute_stmt()

        # Otherwise: either an Equation Definition (`name(i).. lhs =e= rhs;`)
        # or an Assignment (`name(i) = expr;` / `x.up(i,j) = expr;`).
        if self._looks_like_eq_def():
            return self.parse_eq_def()
        return self.parse_assign_stmt()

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

    def _parse_optional_domain(self) -> list[str]:
        """Parse optional (i, j, k) domain list on the current item (without crossing newline)."""
        if self.peek().kind == "PUNCT" and self.peek().value == "(":
            self.advance()
            dom: list[str] = []
            while True:
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ")":
                    self.advance()
                    break
                if self.peek().kind == "OP" and self.peek().value == "*":
                    self.advance()
                    dom.append("*")
                else:
                    t = self.expect("IDENT")
                    dom.append(t.value.lower())
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ",":
                    self.advance()
                    continue
                if self.peek().kind == "PUNCT" and self.peek().value == ")":
                    self.advance()
                    break
                raise ParseError(f"Expected ',' or ')' in domain, got {self.peek().value!r}", self.peek().line, self.peek().col)
            return dom
        return []

    def _read_description_until_delim(self, stop_on_slash: bool = True) -> str:
        """Read optional GAMS description (quoted string or unquoted text until newline, ',', ';', or '/')."""
        tok = self.peek()
        if tok.kind == "STRING":
            self.advance()
            return tok.value

        parts: list[str] = []
        while self.pos < len(self.tokens):
            t = self.peek()
            if t.kind in ("NEWLINE", "EOF"):
                break
            if t.kind == "PUNCT" and t.value in (",", ";"):
                break
            if stop_on_slash and t.kind == "OP" and t.value == "/":
                break
            parts.append(t.value)
            self.advance()
        return " ".join(parts).strip()

    def _extract_slash_block(self) -> str:
        """Consume a '/ ... /' data block and return the raw text inside the slashes."""
        slash_tok = self.expect("OP", "/", skip_nl=True)
        start_off = slash_tok.raw_offset + 1

        # Scan raw text from start_off until matching unquoted '/'
        src = self.pre.text
        n = len(src)
        i = start_off
        in_quote: Optional[str] = None
        while i < n:
            ch = src[i]
            if in_quote:
                if ch == in_quote:
                    in_quote = None
            else:
                if ch in ("'", '"'):
                    in_quote = ch
                elif ch == "/":
                    break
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

    def parse_set_decl(self) -> ast.SetDecl:
        kw = self.advance()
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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            domain = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)

            elements: list[ast.SetEntry] = []
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block()
                elements = _parse_set_data(raw, name_tok.line)
                has_data = True

            items.append(
                ast.SetDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    elements=elements,
                    has_data=has_data,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        return ast.SetDecl(line=kw.line, items=items)

    def parse_alias_decl(self) -> ast.AliasDecl:
        kw = self.advance()
        self.expect("PUNCT", "(")
        names: list[str] = []
        while True:
            t = self.expect("IDENT")
            names.append(t.value.lower())
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()
                continue
            break
        self.expect("PUNCT", ")")
        self.consume_optional_semicolon()
        return ast.AliasDecl(line=kw.line, names=names)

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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            desc = self._read_description_until_delim(stop_on_slash=True)
            val: Optional[float] = None
            is_eps = False
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block().strip()
                has_data = True
                if raw:
                    is_eps = raw.lower() == "eps"
                    val = _parse_gams_number(raw, name_tok.line)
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

        return ast.ScalarDecl(line=kw.line, items=items)

    def parse_param_decl(self) -> ast.ParamDecl:
        kw = self.advance()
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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            domain = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)

            data: dict[tuple[str, ...], float] = {}
            eps_keys: set[tuple[str, ...]] = set()
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block()
                data, eps_keys = _parse_param_data(raw, len(domain), name_tok.line)
                has_data = True

            items.append(
                ast.ParamDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    data=data,
                    eps_keys=eps_keys,
                    has_data=has_data,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        return ast.ParamDecl(line=kw.line, items=items)

    def parse_table_decl(self) -> ast.TableDecl:
        kw = self.advance()
        name_tok = self.expect("IDENT")
        domain = self._parse_optional_domain()
        desc = self._read_description_until_delim(stop_on_slash=False)

        # Capture raw lines from the line AFTER the header line up to ';'
        header_line_idx = name_tok.line  # 1-indexed; lines[header_line_idx] is next line
        raw_start_pos = self.pos
        semi_tok: Optional[Token] = None
        while self.pos < len(self.tokens):
            t = self.tokens[self.pos]
            if t.kind == "PUNCT" and t.value == ";":
                semi_tok = t
                self.pos += 1
                break
            if t.kind == "EOF":
                break
            self.pos += 1

        if semi_tok is None:
            raise ParseError(f"Unterminated Table {name_tok.value!r} (missing ';')", name_tok.line, name_tok.col)

        # Extract the exact source slice for the table body
        start_off = self.tokens[raw_start_pos].raw_offset
        end_off = semi_tok.raw_offset
        raw_table = self.pre.text[start_off:end_off]

        data, eps_keys = _parse_table_body(raw_table, len(domain), name_tok.line)
        return ast.TableDecl(
            line=kw.line,
            name=name_tok.value.lower(),
            domain=domain,
            description=desc,
            data=data,
            eps_keys=eps_keys,
        )

    # ------------------------------------------------------------------
    # Variables & Equations declarations
    # ------------------------------------------------------------------

    def parse_var_decl(self) -> ast.VarDecl:
        first = self.advance()
        var_type = "free"
        if first.value.lower() in VAR_TYPE_KEYWORDS:
            var_type = first.value.lower()
            if var_type == "nonnegative":
                var_type = "positive"
            # Expect 'variable' or 'variables'
            self.skip_newlines()
            nxt = self.peek()
            if nxt.kind == "IDENT" and nxt.value.lower() in ("variable", "variables"):
                self.advance()
            else:
                raise ParseError(
                    f"Expected 'Variable(s)' after {first.value!r}",
                    nxt.line,
                    nxt.col,
                )

        items: list[ast.VarDeclItem] = []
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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            domain = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=True)
            initial_attrs: list[tuple[tuple[str, ...], str, float]] = []
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block()
                initial_attrs = _parse_var_data(raw, name_tok.line)
            items.append(
                ast.VarDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    initial_attrs=initial_attrs,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        return ast.VarDecl(line=first.line, var_type=var_type, items=items)

    def parse_eq_decl(self) -> ast.EqDecl:
        kw = self.advance()
        items: list[ast.EqDeclItem] = []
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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            domain = self._parse_optional_domain()
            desc = self._read_description_until_delim(stop_on_slash=False)
            items.append(
                ast.EqDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        return ast.EqDecl(line=kw.line, items=items)

    def parse_eq_def(self) -> ast.EqDef:
        name_tok = self.expect("IDENT")
        indices: list[str] = []
        if self.peek().kind == "PUNCT" and self.peek().value == "(":
            indices = self._parse_optional_domain()

        cond: Optional[ast.Expr] = None
        if self.match("OP", "$"):
            cond = self._parse_dollar_cond_expr()

        self.expect("OP", "..")
        lhs = self.parse_expr()
        sense_tok = self.peek_non_nl()
        if sense_tok.kind != "OP" or sense_tok.value not in ("=e=", "=l=", "=g=", "=n="):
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
            cond=cond,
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
            if tok.kind == "IDENT" and tok.value.lower() in DECL_KEYWORDS and items:
                break

            name_tok = self.expect("IDENT")
            desc = self._read_description_until_delim(stop_on_slash=True)
            eqs: list[str] = ["all"]
            excluded_eqs: list[str] = []
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block()
                eqs, excluded_eqs = _parse_model_equations(raw, name_tok.line)
            items.append(
                ast.ModelDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    description=desc,
                    equations=eqs,
                    excluded_equations=excluded_eqs,
                )
            )
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()

        if not items:
            raise ParseError("Empty Model declaration", kw.line, kw.col)

        first = items[0]
        return ast.ModelDecl(
            line=kw.line,
            name=first.name,
            description=first.description,
            equations=first.equations,
            excluded_equations=first.excluded_equations,
            items=items,
        )

    def parse_solve_stmt(self) -> ast.SolveStmt:
        kw = self.advance()
        model_tok = self.expect("IDENT")

        problem_type = "lp"
        sense = "minimizing"
        objective = ""

        # GAMS allows either:
        #   solve m using lp minimizing z;
        #   solve m minimizing z using lp;
        for _ in range(2):
            self.skip_newlines()
            nxt = self.peek()
            if nxt.kind != "IDENT":
                break
            low = nxt.value.lower()
            if low == "using":
                self.advance()
                pt = self.expect("IDENT").value.lower()
                if pt not in PROBLEM_TYPES:
                    raise ParseError(f"Unknown problem type {pt!r}", nxt.line, nxt.col)
                problem_type = pt
            elif low in ("minimizing", "minimising", "min"):
                self.advance()
                sense = "minimizing"
                objective = self.expect("IDENT").value.lower()
            elif low in ("maximizing", "maximising", "max"):
                self.advance()
                sense = "maximizing"
                objective = self.expect("IDENT").value.lower()
            else:
                break

        self.consume_optional_semicolon()
        if problem_type == "cns":
            if objective:
                raise ParseError("Solve ... using CNS takes no objective variable or direction", kw.line, kw.col)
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
        items: list[ast.Expr] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                break
            if self.peek().kind == "EOF":
                break
            items.append(self.parse_expr())
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()
                continue
            self.consume_optional_semicolon()
            break
        return ast.DisplayStmt(line=kw.line, items=items)

    def parse_option_stmt(self) -> ast.OptionStmt:
        kw = self.advance()
        opts: dict[str, Any] = {}
        items: list[tuple[str, str, Any]] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                break
            if self.peek().kind == "EOF":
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
                else:
                    raise ParseError(f"Invalid option value {t.value!r}", t.line, t.col)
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
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()
                continue
            self.consume_optional_semicolon()
            break
        return ast.OptionStmt(line=kw.line, options=opts, items=items)

    def parse_loop_stmt(self) -> ast.LoopStmt:
        kw = self.advance()
        self.expect("PUNCT", "(")
        domain = self._parse_domain_spec()
        self.expect("PUNCT", ",")
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                continue
            if self.peek().kind == "PUNCT" and self.peek().value == ")":
                self.advance()
                break
            if self.peek().kind == "EOF":
                raise ParseError("Unterminated loop(...) statement", kw.line, kw.col)
            body.append(self.parse_statement())
        self.consume_optional_semicolon()
        return ast.LoopStmt(line=kw.line, domain=domain, body=body)

    def parse_if_stmt(self) -> ast.IfStmt:
        kw = self.advance()
        self.expect("PUNCT", "(")
        cond = self.parse_expr()
        self.expect("PUNCT", ",")

        def _parse_branch_body() -> list[ast.Statement]:
            stmts: list[ast.Statement] = []
            while True:
                self.skip_newlines()
                tok = self.peek()
                if tok.kind == "PUNCT" and tok.value == ";":
                    self.advance()
                    continue
                if tok.kind == "PUNCT" and tok.value == ")":
                    break
                if tok.kind == "IDENT" and tok.value.lower() in ("elseif", "else"):
                    break
                if tok.kind == "EOF":
                    raise ParseError("Unterminated if(...) statement", kw.line, kw.col)
                stmts.append(self.parse_statement())
            return stmts

        then_body = _parse_branch_body()
        elif_branches: list[tuple[int, ast.Expr, list[ast.Statement]]] = []
        else_body: list[ast.Statement] = []
        had_internal_else = False

        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok.kind == "IDENT" and tok.value.lower() == "elseif":
                etok = self.advance()
                e_cond = self.parse_expr()
                self.expect("PUNCT", ",")
                e_body = _parse_branch_body()
                elif_branches.append((etok.line, e_cond, e_body))
            elif tok.kind == "IDENT" and tok.value.lower() == "else":
                self.advance()
                had_internal_else = True
                else_body = _parse_branch_body()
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
        self.expect("PUNCT", "(")
        cond = self.parse_expr()
        self.expect("PUNCT", ",")
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                continue
            if self.peek().kind == "PUNCT" and self.peek().value == ")":
                self.advance()
                break
            if self.peek().kind == "EOF":
                raise ParseError("Unterminated while(...) statement", kw.line, kw.col)
            body.append(self.parse_statement())
        self.consume_optional_semicolon()
        return ast.WhileStmt(line=kw.line, cond=cond, body=body)

    def parse_for_stmt(self) -> ast.ForStmt:
        kw = self.advance()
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
        step: Optional[ast.Expr] = None
        self.skip_newlines()
        if self.peek().kind == "IDENT" and self.peek().value.lower() == "by":
            self.advance()
            step = self.parse_expr()
        self.expect("PUNCT", ",")
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                continue
            if self.peek().kind == "PUNCT" and self.peek().value == ")":
                self.advance()
                break
            if self.peek().kind == "EOF":
                raise ParseError("Unterminated for(...) statement", kw.line, kw.col)
            body.append(self.parse_statement())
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

    def parse_abort_stmt(self) -> ast.AbortStmt:
        kw = self.advance()
        cond: Optional[ast.Expr] = None
        if self.match("OP", "$"):
            cond = self._parse_dollar_cond_expr()
        msg = ""
        self.skip_newlines()
        if self.peek().kind == "STRING":
            msg = self.advance().value
        self.consume_optional_semicolon()
        return ast.AbortStmt(line=kw.line, cond=cond, message=msg)

    def parse_gdx_stmt(self) -> ast.GdxStmt:
        kw = self.advance()
        cond = self._parse_dollar_cond_expr() if self.match("OP", "$") else None
        fname = self.expect("STRING").value
        items: list[LoadItem] = []
        while True:  # commas between the symbols are optional
            comma = self.match("PUNCT", ",")
            self.skip_newlines()
            tok = self.peek()
            if tok.kind != "IDENT" or (not comma and tok.value.lower() in DECL_KEYWORDS):
                break
            items.append(self._parse_load_item())
        if comma:
            self.expect("IDENT")
        self.consume_optional_semicolon()
        return ast.GdxStmt(
            line=kw.line, action=kw.value.lower().removeprefix("execute_"), filename=fname, items=items, cond=cond
        )

    def _parse_load_item(self) -> LoadItem:
        """``a``, ``a=b``, ``a=b.l``, ``a<b.dim1``, ``a<=b`` or ``a=*``."""
        target = self.expect("IDENT").value
        op = next((op for op in ("=", "<=", "<") if self.match("OP", op)), "")
        if not op:
            return LoadItem(target, target)
        source = "*" if self.match("OP", "*") else self.expect("IDENT").value
        suffix = self.expect("IDENT").value.lower() if self.match("OP", ".", skip_nl=False) else ""
        return LoadItem(target, source, op, suffix)

    def parse_execute_stmt(self) -> ast.ExecuteStmt:
        kw = self.advance()
        check = False
        if self.match("OP", ".", skip_nl=False):
            tok = self.expect("IDENT", skip_nl=False)
            check = tok.value.lower() == "checkerrorlevel"
            if not check:
                raise ParseError(f"Unsupported statement execute.{tok.value}", tok.line, tok.col)
        command = self.expect("STRING").value
        self.consume_optional_semicolon()
        return ast.ExecuteStmt(line=kw.line, command=command, check=check)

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
        return self._parse_or()

    def _parse_or(self) -> ast.Expr:
        left = self._parse_xor()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "IDENT" and tok.value.lower() == "or":
                self.skip_newlines()
                self.advance()
                right = self._parse_xor()
                left = ast.BinaryOp(line=tok.line, op="or", left=left, right=right)
            else:
                break
        return left

    def _parse_xor(self) -> ast.Expr:
        left = self._parse_and()
        while True:
            tok = self.peek_non_nl()
            if tok.kind == "IDENT" and tok.value.lower() == "xor":
                self.skip_newlines()
                self.advance()
                right = self._parse_and()
                left = ast.BinaryOp(line=tok.line, op="xor", left=left, right=right)
            else:
                break
        return left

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
        cmp_map = {
            "=": "=", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">=",
            "eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
        }
        while True:
            tok = self.peek_non_nl()
            op = None
            if tok.kind == "OP" and tok.value in ("=", "<>", "<", "<=", ">", ">="):
                op = tok.value
            elif tok.kind == "IDENT" and tok.value.lower() in ("eq", "ne", "lt", "le", "gt", "ge"):
                op = cmp_map[tok.value.lower()]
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
            return ast.NumberLit(line=tok.line, value=float(tok.value))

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
            if low == "pi":
                self.advance()
                return ast.NumberLit(line=tok.line, value=3.141592653589793)
            if low == "yes":
                self.advance()
                return ast.NumberLit(line=tok.line, value=1.0)
            if low == "no":
                self.advance()
                return ast.NumberLit(line=tok.line, value=0.0)

            # Aggregation: sum(domain, expr), prod(...), smin(...), smax(...)
            # Disambiguate e.g. variable `prod(t)` from aggregate `prod(t, expr)` by checking
            # for a top-level comma inside the matching parentheses.
            if low in AGGREGATE_FUNCS and self._is_aggregate_call():
                return self._parse_aggregate()

            # Built-in math / set functions
            if low in BUILTIN_FUNCTIONS and self.peek(1).kind == "PUNCT" and self.peek(1).value == "(":
                return self._parse_func_call()

            return self._parse_symbol_ref()

        raise ParseError(f"Unexpected token {tok.value!r} in expression", tok.line, tok.col)

    def _is_aggregate_call(self) -> bool:
        """Check whether `ident(...)` has a top-level ',' inside its parentheses."""
        if self.peek(1).kind != "PUNCT" or self.peek(1).value != "(":
            return False
        idx = self.pos + 2
        depth = 1
        while idx < len(self.tokens):
            t = self.tokens[idx]
            if t.kind == "EOF":
                return False
            if t.kind == "PUNCT" and t.value == "(":
                depth += 1
            elif t.kind == "PUNCT" and t.value == ")":
                depth -= 1
                if depth == 0:
                    return False
            elif depth == 1 and t.kind == "PUNCT" and t.value == ",":
                return True
            idx += 1
        return False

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
        """Parse domain in sum(domain, ...):
        - i
        - (i, j)
        - i$(cond)
        - (i, j)$(cond)
        - arc(i, j)
        """
        self.skip_newlines()
        start_tok = self.peek()
        indices: list[str] = []
        set_ref: Optional[str] = None
        cond: Optional[ast.Expr] = None

        if start_tok.kind == "PUNCT" and start_tok.value == "(":
            self.advance()
            while True:
                t = self.expect("IDENT")
                indices.append(t.value.lower())
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ",":
                    self.advance()
                    continue
                break
            self.expect("PUNCT", ")")
        else:
            first = self.expect("IDENT").value.lower()
            if self.peek().kind == "PUNCT" and self.peek().value == "(":
                # Subset/relation like arc(i, j)
                set_ref = first
                self.advance()
                while True:
                    t = self.expect("IDENT")
                    indices.append(t.value.lower())
                    self.skip_newlines()
                    if self.peek().kind == "PUNCT" and self.peek().value == ",":
                        self.advance()
                        continue
                    break
                self.expect("PUNCT", ")")
            else:
                indices.append(first)

        if self.match("OP", "$"):
            cond = self._parse_dollar_cond_expr()

        return ast.DomainSpec(line=start_tok.line, indices=indices, set_ref=set_ref, cond=cond)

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
        return ast.FuncCall(line=fn_tok.line, name=fn_tok.value.lower(), args=args)

    def _parse_symbol_ref(self) -> ast.SymbolRef:
        name_tok = self.expect("IDENT")
        attr: Optional[str] = None
        indices: list[ast.IndexArg] = []

        # Attribute before indices: x.up(i,j) or x.l(i,j)
        if self.peek().kind == "OP" and self.peek().value == ".":
            self.advance()
            attr = self.expect("IDENT", skip_nl=False).value.lower()

        # Indices: (i, j) or ('seattle', t-1)
        if self.peek().kind == "PUNCT" and self.peek().value == "(":
            self.advance()
            while True:
                indices.append(self._parse_index_arg())
                self.skip_newlines()
                if self.peek().kind == "PUNCT" and self.peek().value == ",":
                    self.advance()
                    continue
                break
            self.expect("PUNCT", ")")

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
                expr=ast.StringLit(line=tok.line, value=tok.value.lower()),
                is_literal=True,
            )

        # Identifier with optional lead/lag: t-1, t+1, t--1, t++1, t-k, t+k
        if tok.kind == "IDENT":
            ident = self.advance()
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
                # Handle chained additive terms like t - k + 1
                while self.peek().kind == "OP" and self.peek().value in ("+", "-"):
                    op2 = self.advance().value
                    rhs2 = self._parse_multiplicative()
                    lag_expr = ast.BinaryOp(line=ident.line, op=op2, left=lag_expr, right=rhs2)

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
                    expr=ast.SymbolRef(line=ident.line, name=ident.value.lower()),
                    lag=static_lag,
                    lag_expr=lag_expr,
                    circular=circular,
                )
            return ast.IndexArg(
                line=ident.line,
                expr=ast.SymbolRef(line=ident.line, name=ident.value.lower()),
            )

        # Fallback: numeric literal index like '1'
        if tok.kind == "NUMBER":
            self.advance()
            return ast.IndexArg(
                line=tok.line,
                expr=ast.StringLit(line=tok.line, value=tok.value),
                is_literal=True,
            )

        raise ParseError(f"Invalid index argument {tok.value!r}", tok.line, tok.col)


BUILTIN_FUNCTIONS = {
    "ncpvupow", "ncpvusin", "sigmoid",
    "exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "power",
    "sin", "cos", "tan", "arcsin", "arccos", "arctan",
    "min", "max", "round", "floor", "ceil", "trunc", "mod", "sign",
    "ord", "card", "sameas", "diag", "ifthen",
}


# ----------------------------------------------------------------------
# Data block parsers (Sets, Parameters, Tables)
# ----------------------------------------------------------------------


def _parse_gams_number(text: str, line: int) -> float:
    s = text.strip().lower()
    if s in ("inf", "+inf"):
        return float("inf")
    if s == "-inf":
        return float("-inf")
    if s == "eps":
        return 0.0
    if s == "yes":
        return 1.0
    if s == "no":
        return 0.0
    if s in ("na", "undf"):
        return NA if s == "na" else UNDF
    try:
        return float(s)
    except ValueError as exc:
        raise ParseError(f"Invalid numeric literal {text!r}", line) from exc


MAX_RANGE_EXPANSION = 10000


def _expand_range_label(token: str, line: int = 0) -> list[str]:
    """Expand GAMS range syntax like t1*t5 or 1*10 -> ['t1','t2','t3','t4','t5']."""
    if "*" not in token:
        return [token]
    parts = token.split("*")
    if len(parts) != 2:
        return [token]
    left, right = parts[0].strip(), parts[1].strip()
    m1 = re.match(r"^(.*?)(\d+)$", left)
    m2 = re.match(r"^(.*?)(\d+)$", right)
    if m1 and m2 and m1.group(1).lower() == m2.group(1).lower():
        prefix = m1.group(1)
        start = int(m1.group(2))
        end = int(m2.group(2))
        if start > end:
            raise ParseError(f"Invalid descending set range {token!r}", line)
        if (end - start) > MAX_RANGE_EXPANSION:
            raise ParseError(
                f"Set range {token!r} expands to {end - start + 1} elements, exceeding maximum of {MAX_RANGE_EXPANSION}",
                line,
            )
        width = (
            len(m1.group(2))
            if (m1.group(2).startswith("0") and len(m1.group(2)) == len(m2.group(2)))
            else 0
        )
        out = []
        for k in range(start, end + 1):
            num_str = str(k).zfill(width) if width else str(k)
            out.append(f"{prefix}{num_str}")
        return out
    return [token]


def _consume_label_expr(
    text: str, pos: int, line: int, fold: bool = True
) -> tuple[list[tuple[str, ...]], int]:
    """Consume a GAMS label/tuple expression starting at `pos`; ``fold`` makes labels lower case.

    Supports:
    - Quoted single labels preserving internal dots: 'v1.0' -> [('v1.0',)]
    - Dotted tuples: 'a'.'b' -> [('a', 'b')], a.b -> [('a', 'b')]
    - Tuple grouping: a.(b,c) -> [('a', 'b'), ('a', 'c')]
    - Cartesian tuple grouping: (a,b).(c,d) -> [('a','c'), ('a','d'), ('b','c'), ('b','d')]
    - Unquoted ranges: t1*t3 -> [('t1',), ('t2',), ('t3',)]
    """
    n = len(text)

    def _parse_factor(idx: int) -> tuple[list[tuple[str, ...]], int]:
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
            label = "".join(buf)
            return [(label.lower() if fold else label,)], idx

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
                sub_tuples, idx = _consume_label_expr(text, idx, line, fold)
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
        while idx < n and text[idx] not in (" ", "\t", "\r", "\n", ".", ",", "(", ")", "=", "'", '"'):
            idx += 1
        if idx == start:
            raise ParseError(f"Unexpected character {text[idx]!r} in data label", line)
        atom = text[start:idx].lower() if fold else text[start:idx]
        expanded = _expand_range_label(atom, line)
        return [(item,) for item in expanded], idx

    tuples, pos = _parse_factor(pos)
    while pos < n and text[pos] == ".":
        pos += 1
        next_factor, pos = _parse_factor(pos)
        tuples = [lhs + rhs for lhs in tuples for rhs in next_factor]
    return tuples, pos


def _split_label_tuple(raw_label: str, line: int = 0, fold: bool = True) -> list[tuple[str, ...]]:
    """Split a GAMS label/tuple expression into a list of element tuples."""
    s = raw_label.strip()
    if not s:
        return []
    tuples, end_pos = _consume_label_expr(s, 0, line, fold)
    if s[end_pos:].strip():
        raise ParseError(f"Unexpected trailing text {s[end_pos:]!r} in label {raw_label!r}", line)
    return tuples


def _parse_set_data(raw: str, line: int, fold: bool = True) -> list[ast.SetEntry]:
    """Parse contents inside `/ ... /` for a Set declaration."""
    entries: list[ast.SetEntry] = []
    # Split by newlines first, then by commas outside quotes and parentheses
    for raw_line in raw.split("\n"):
        s = raw_line.strip()
        if not s:
            continue
        chunks = _split_outside_quotes_and_parens(s, ",")
        for chunk in chunks:
            c = chunk.strip()
            if not c:
                continue
            tuples, next_pos = _consume_label_expr(c, 0, line, fold)
            desc = c[next_pos:].strip().strip("'\"")
            for tup in tuples:
                entries.append(ast.SetEntry(line=line, key=tup, description=desc))
    return entries


def _parse_param_data(
    raw: str,
    dim: int,
    line: int,
    fold: bool = True,
) -> tuple[dict[tuple[str, ...], float], set[tuple[str, ...]]]:
    """Parse contents inside `/ ... /` for a Parameter declaration."""
    data: dict[tuple[str, ...], float] = {}
    eps_keys: set[tuple[str, ...]] = set()
    if dim == 0:
        s = raw.strip()
        if s:
            if s.lower() == "eps":
                data[()] = 0.0
                eps_keys.add(())
            else:
                data[()] = _parse_gams_number(s, line)
        return data, eps_keys

    n = len(raw)
    pos = 0
    while pos < n:
        # Skip whitespace and commas
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        # Consume label/tuple expression
        tuples, pos = _consume_label_expr(raw, pos, line, fold)

        # Skip whitespace and optional '='
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
            pos += 1
        if pos < n and raw[pos] == "=":
            pos += 1
            while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
                pos += 1

        # Read numeric value token up to whitespace or comma
        val_start = pos
        while pos < n and raw[pos] not in (" ", "\t", "\r", "\n", ","):
            pos += 1
        val_token = raw[val_start:pos].strip()
        if not val_token:
            raise ParseError(f"Malformed parameter data entry: missing value after {tuples[0]!r}", line)

        is_eps = val_token.lower() == "eps"
        val = _parse_gams_number(val_token, line)

        for tup in tuples:
            if len(tup) < dim:
                raise ParseError(
                    f"Parameter data entry {'.'.join(tup)!r} has dimension {len(tup)}, expected {dim}",
                    line,
                )
            data[tup] = val
            if is_eps:
                eps_keys.add(tup)
            else:
                eps_keys.discard(tup)

    return data, eps_keys


VALID_VAR_DATA_ATTRS = {"lo", "up", "fx", "l", "m"}


def _parse_var_data(
    raw: str,
    line: int,
) -> list[tuple[tuple[str, ...], str, float]]:
    """Parse contents inside `/ ... /` for a Variable declaration.

    Supports scalar attributes (`up 10`, `lo 1, up 10, l 5, fx 3`) and indexed
    attributes (`a.lo 1, a.up 5`, `'a'.up 10`, `(a,b).up 10`).
    """
    entries: list[tuple[tuple[str, ...], str, float]] = []
    n = len(raw)
    pos = 0
    while pos < n:
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        tuples, pos = _consume_label_expr(raw, pos, line)

        while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
            pos += 1
        if pos < n and raw[pos] == "=":
            pos += 1
            while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
                pos += 1

        val_start = pos
        while pos < n and raw[pos] not in (" ", "\t", "\r", "\n", ","):
            pos += 1
        val_token = raw[val_start:pos].strip()
        if not val_token:
            raise ParseError(
                f"Malformed variable data entry: missing value after {'.'.join(tuples[0])!r}",
                line,
            )

        val = _parse_gams_number(val_token, line)
        for tup in tuples:
            attr = tup[-1]
            if attr not in VALID_VAR_DATA_ATTRS:
                raise ParseError(
                    f"Unknown variable attribute {attr!r} in variable data block (expected lo, up, fx, l, or m)",
                    line,
                )
            entries.append((tup[:-1], attr, val))

    return entries


def _parse_model_equations(raw: str, line: int) -> tuple[list[str], list[str]]:
    """Parse contents inside `/ ... /` for a Model declaration.

    Supports equation lists (`eq1, eq2`), `all`, additions (`+ eq1`), and
    exclusions (`all - c2`, `all -c2 -c3`).
    """
    eqs: list[str] = []
    excluded_eqs: list[str] = []
    n = len(raw)
    pos = 0
    while pos < n:
        while pos < n and raw[pos] in (" ", "\t", "\r", "\n", ","):
            pos += 1
        if pos >= n:
            break

        sign = "+"
        if raw[pos] in ("+", "-"):
            sign = raw[pos]
            pos += 1
            while pos < n and raw[pos] in (" ", "\t", "\r", "\n"):
                pos += 1
            if pos >= n:
                raise ParseError(f"Expected equation name after {sign!r} in Model declaration", line)

        if not (raw[pos].isalpha() or raw[pos] == "_"):
            raise ParseError(f"Unexpected token {raw[pos]!r} in Model equation list", line)

        start = pos
        while pos < n and (raw[pos].isalnum() or raw[pos] == "_"):
            pos += 1
        ident = raw[start:pos].lower()

        if sign == "-":
            if ident == "all":
                raise ParseError("Cannot exclude 'all' in Model declaration", line)
            if ident not in excluded_eqs:
                excluded_eqs.append(ident)
        else:
            if ident not in eqs:
                eqs.append(ident)

    if not eqs and not excluded_eqs:
        eqs = ["all"]
    elif not eqs and excluded_eqs:
        raise ParseError(
            "Model declaration excludes equations without specifying base equations (e.g. 'all - eq')",
            line,
        )
    return eqs, excluded_eqs


_TABLE_TOKEN_RE = re.compile(r"(?:'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|[^\s'\"])+")


def _parse_table_body(
    raw: str,
    dim: int,
    line: int,
    fold: bool = True,
) -> tuple[dict[tuple[str, ...], float], set[tuple[str, ...]]]:
    """Parse a column-aligned GAMS Table body into ({(row..., col...): value}, eps_keys)."""
    lines = [ln.expandtabs(8) for ln in raw.split("\n") if ln.strip()]
    if not lines:
        return {}, set()

    def _parse_headers(hdr_line: str, offset: int = 0) -> tuple[list[tuple[tuple[str, ...], int, int]], list[float]]:
        matches = list(_TABLE_TOKEN_RE.finditer(hdr_line))
        headers: list[tuple[tuple[str, ...], int, int]] = []
        for m in matches:
            tuples = _split_label_tuple(m.group(0), line, fold)
            if len(tuples) != 1:
                raise ParseError(f"Invalid table column header {m.group(0)!r}", line)
            headers.append((tuples[0], m.start() + offset, m.end() + offset))
        centers = [(s + e) / 2.0 for _, s, e in headers]
        return headers, centers

    col_headers, col_centers = _parse_headers(lines[0])
    if not col_headers:
        return {}, set()

    data: dict[tuple[str, ...], float] = {}
    eps_keys: set[tuple[str, ...]] = set()

    for row_line in lines[1:]:
        # Continuation table headers with '+' at start (GAMS multi-panel tables)
        stripped = row_line.lstrip()
        if stripped.startswith("+"):
            panel_line = stripped[1:]
            offset = len(row_line) - len(panel_line)
            col_headers, col_centers = _parse_headers(panel_line, offset=offset)
            continue

        toks = list(_TABLE_TOKEN_RE.finditer(row_line))
        if len(toks) < 2:
            continue

        row_tuples = _split_label_tuple(toks[0].group(0), line, fold)
        if len(row_tuples) != 1:
            raise ParseError(f"Invalid table row label {toks[0].group(0)!r}", line)
        row_tup = row_tuples[0]
        val_toks = toks[1:]

        used_cols: set[int] = set()
        for vt in val_toks:
            v_start, v_end = vt.start(), vt.end()
            # 1. Horizontal span overlap with header spans
            overlaps = [
                idx
                for idx, (_, h_start, h_end) in enumerate(col_headers)
                if v_start < h_end and h_start < v_end
            ]
            if len(overlaps) > 1:
                raise ParseError(
                    f"Ambiguous table value {vt.group(0)!r} on row {'.'.join(row_tup)!r} overlaps multiple column headers",
                    line,
                )
            elif len(overlaps) == 1:
                best_idx = overlaps[0]
            else:
                # 2. Fall back to nearest header center if unambiguous
                center = (v_start + v_end) / 2.0
                dists = sorted(
                    (abs(col_centers[idx] - center), idx)
                    for idx in range(len(col_headers))
                )
                if len(dists) >= 2 and abs(dists[0][0] - dists[1][0]) < 1e-9:
                    raise ParseError(
                        f"Ambiguous table value {vt.group(0)!r} on row {'.'.join(row_tup)!r} is equidistant between two column headers",
                        line,
                    )
                best_idx = dists[0][1]

            if best_idx in used_cols:
                raise ParseError(
                    f"Multiple table values map to the same column {'.'.join(col_headers[best_idx][0])!r} on row {'.'.join(row_tup)!r}",
                    line,
                )
            used_cols.add(best_idx)

            h_tup = col_headers[best_idx][0]
            full_key = row_tup + h_tup
            if dim > 0 and len(full_key) < dim:
                raise ParseError(
                    f"Table entry {'.'.join(full_key)!r} has dimension {len(full_key)}, expected {dim}",
                    line,
                )
            raw_val = vt.group(0)
            is_eps = raw_val.strip().lower() == "eps"
            val = _parse_gams_number(raw_val, line)
            data[full_key] = val
            if is_eps:
                eps_keys.add(full_key)
            else:
                eps_keys.discard(full_key)

    return data, eps_keys


def _split_outside_quotes_and_parens(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_q: Optional[str] = None
    depth = 0
    for ch in text:
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
        else:
            if ch in ("'", '"'):
                in_q = ch
                cur.append(ch)
            elif ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == sep and depth == 0:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
    parts.append("".join(cur))
    return parts
