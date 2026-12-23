"""Recursive-descent parser for the GAMS algebraic modeling language."""

from __future__ import annotations

import re
from typing import Any, Optional

from opengams.errors import ParseError
from opengams.lang import ast_nodes as ast
from opengams.lang.lexer import PreprocessedSource, Token, preprocess_gams, tokenize


DECL_KEYWORDS = {
    "set", "sets",
    "alias",
    "scalar", "scalars",
    "parameter", "parameters",
    "table",
    "variable", "variables",
    "free", "positive", "negative", "binary", "integer",
    "equation", "equations",
    "model", "models",
    "solve",
    "display",
    "option", "options",
    "loop",
    "if",
    "abort",
    "execute_unload", "execute_load",
}

VAR_TYPE_KEYWORDS = {"free", "positive", "negative", "binary", "integer"}
AGGREGATE_FUNCS = {"sum", "prod", "smin", "smax"}
PROBLEM_TYPES = {"lp", "mip", "rmip", "nlp", "qcp", "dnlp", "minlp", "mcp", "cns"}


def parse_gams(source: str, base_dir: Optional[str] = None) -> ast.Program:
    """Parse GAMS source text into a Program AST."""
    pre = preprocess_gams(source, base_dir=base_dir)
    tokens = tokenize(pre)
    parser = GAMSParser(tokens, pre)
    return parser.parse_program()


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
        )

    def parse_statement(self) -> ast.Statement:
        self.skip_newlines()
        tok = self.peek()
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
        if kw == "abort":
            return self.parse_abort_stmt()
        if kw in ("execute_unload", "execute_load"):
            return self.parse_gdx_stmt()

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
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block().strip()
                if raw:
                    val = _parse_gams_number(raw, name_tok.line)
            items.append(
                ast.ScalarDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    description=desc,
                    value=val,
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
            has_data = False
            if self.peek_non_nl().kind == "OP" and self.peek_non_nl().value == "/":
                raw = self._extract_slash_block()
                data = _parse_param_data(raw, len(domain), name_tok.line)
                has_data = True

            items.append(
                ast.ParamDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
                    data=data,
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

        data = _parse_table_body(raw_table, len(domain), name_tok.line)
        return ast.TableDecl(
            line=kw.line,
            name=name_tok.value.lower(),
            domain=domain,
            description=desc,
            data=data,
        )

    # ------------------------------------------------------------------
    # Variables & Equations declarations
    # ------------------------------------------------------------------

    def parse_var_decl(self) -> ast.VarDecl:
        first = self.advance()
        var_type = "free"
        if first.value.lower() in VAR_TYPE_KEYWORDS:
            var_type = first.value.lower()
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
            desc = self._read_description_until_delim(stop_on_slash=False)
            items.append(
                ast.VarDeclItem(
                    line=name_tok.line,
                    name=name_tok.value.lower(),
                    domain=domain,
                    description=desc,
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
        name_tok = self.expect("IDENT")
        desc = self._read_description_until_delim(stop_on_slash=True)
        raw = self._extract_slash_block()
        eqs = [
            e.strip().lower()
            for e in re.split(r"[\s,]+", raw.strip())
            if e.strip()
        ]
        if not eqs:
            eqs = ["all"]
        self.consume_optional_semicolon()
        return ast.ModelDecl(
            line=kw.line,
            name=name_tok.value.lower(),
            description=desc,
            equations=eqs,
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
        if not objective:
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
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ";":
                self.advance()
                break
            if self.peek().kind == "EOF":
                break
            key = self.expect("IDENT").value.lower()
            val: Any = True
            if self.match("OP", "="):
                self.skip_newlines()
                t = self.peek()
                if t.kind == "NUMBER":
                    self.advance()
                    val = float(t.value) if ("." in t.value or "e" in t.value.lower()) else int(t.value)
                elif t.kind in ("IDENT", "STRING"):
                    self.advance()
                    val = t.value.lower() if t.kind == "IDENT" else t.value
                else:
                    raise ParseError(f"Invalid option value {t.value!r}", t.line, t.col)
            opts[key] = val
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ",":
                self.advance()
                continue
            self.consume_optional_semicolon()
            break
        return ast.OptionStmt(line=kw.line, options=opts)

    def parse_loop_stmt(self) -> ast.LoopStmt:
        kw = self.advance()
        self.expect("PUNCT", "(")
        domain = self._parse_domain_spec()
        self.expect("PUNCT", ",")
        body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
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
        then_body: list[ast.Statement] = []
        while True:
            self.skip_newlines()
            if self.peek().kind == "PUNCT" and self.peek().value == ")":
                self.advance()
                break
            if self.peek().kind == "EOF":
                raise ParseError("Unterminated if(...) statement", kw.line, kw.col)
            then_body.append(self.parse_statement())
        else_body: list[ast.Statement] = []
        self.skip_newlines()
        if self.peek().kind == "IDENT" and self.peek().value.lower() == "else":
            self.advance()
            else_body.append(self.parse_statement())
        self.consume_optional_semicolon()
        return ast.IfStmt(line=kw.line, cond=cond, then_body=then_body, else_body=else_body)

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
        action = "unload" if kw.value.lower() == "execute_unload" else "load"
        fname = self.expect("STRING").value
        symbols: list[str] = []
        while self.match("PUNCT", ","):
            symbols.append(self.expect("IDENT").value.lower())
        self.consume_optional_semicolon()
        return ast.GdxStmt(line=kw.line, action=action, filename=fname, symbols=symbols)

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
        base = self._parse_dollar()
        tok = self.peek_non_nl()
        if tok.kind == "OP" and tok.value in ("**", "^"):
            self.skip_newlines()
            self.advance()
            exp = self._parse_unary()
            return ast.BinaryOp(line=tok.line, op="**", left=base, right=exp)
        return base

    def _parse_dollar(self) -> ast.Expr:
        expr = self._parse_primary()
        while self.peek().kind == "OP" and self.peek().value == "$":
            tok = self.advance()
            cond = self._parse_dollar_cond_expr()
            expr = ast.DollarCond(line=tok.line, expr=expr, cond=cond)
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
                return ast.NumberLit(line=tok.line, value=0.0)
            if low == "pi":
                self.advance()
                return ast.NumberLit(line=tok.line, value=3.141592653589793)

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

        # Identifier with optional lead/lag: t-1, t+1, t--1, t++1
        if tok.kind == "IDENT":
            ident = self.advance()
            nxt = self.peek()
            if nxt.kind == "OP" and nxt.value in ("+", "-", "++", "--"):
                op = self.advance().value
                # Parse lag integer or simple expression
                num_tok = self.expect("NUMBER")
                offset = int(float(num_tok.value))
                circular = op in ("++", "--")
                signed_lag = -offset if op in ("-", "--") else offset
                return ast.IndexArg(
                    line=ident.line,
                    expr=ast.SymbolRef(line=ident.line, name=ident.value.lower()),
                    lag=signed_lag,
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
    "exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "power",
    "sin", "cos", "tan", "arcsin", "arccos", "arctan",
    "min", "max", "round", "floor", "ceil", "mod", "sign",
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
    if s in ("na", "undf"):
        return float("nan")
    try:
        return float(s)
    except ValueError as exc:
        raise ParseError(f"Invalid numeric literal {text!r}", line) from exc


def _expand_range_label(token: str) -> list[str]:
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
        width = len(m1.group(2)) if (m1.group(2).startswith("0") and len(m1.group(2)) == len(m2.group(2))) else 0
        if start <= end and (end - start) <= 10000:
            out = []
            for k in range(start, end + 1):
                num_str = str(k).zfill(width) if width else str(k)
                out.append(f"{prefix}{num_str}")
            return out
    return [token]


def _split_label_tuple(raw_label: str) -> list[tuple[str, ...]]:
    """Split a possibly dotted tuple with optional ranges, e.g. 'a.b' or 't1*t3'."""
    # Remove outer quotes from each dotted segment
    segs: list[list[str]] = []
    # Split by '.' outside quotes
    parts: list[str] = []
    cur: list[str] = []
    in_q: Optional[str] = None
    for ch in raw_label:
        if in_q:
            if ch == in_q:
                in_q = None
            else:
                cur.append(ch)
        else:
            if ch in ("'", '"'):
                in_q = ch
            elif ch == ".":
                parts.append("".join(cur).strip().lower())
                cur = []
            else:
                cur.append(ch)
    parts.append("".join(cur).strip().lower())

    for p in parts:
        segs.append(_expand_range_label(p))

    # Cartesian product of segments
    result: list[tuple[str, ...]] = [()]
    for seg in segs:
        result = [r + (item,) for r in result for item in seg]
    return result


def _parse_set_data(raw: str, line: int) -> list[ast.SetEntry]:
    """Parse contents inside `/ ... /` for a Set declaration."""
    entries: list[ast.SetEntry] = []
    # Split by newlines first, then by commas outside quotes
    for raw_line in raw.split("\n"):
        s = raw_line.strip()
        if not s:
            continue
        chunks = _split_outside_quotes(s, ",")
        for chunk in chunks:
            c = chunk.strip()
            if not c:
                continue
            # First token is label (may be quoted or unquoted with hyphens/dots/*);
            # remainder on the same chunk is optional description
            label, desc = _split_first_label_and_rest(c)
            if not label:
                continue
            desc = desc.strip().strip("'\"")
            for tup in _split_label_tuple(label):
                entries.append(ast.SetEntry(line=line, key=tup, description=desc))
    return entries


def _parse_param_data(raw: str, dim: int, line: int) -> dict[tuple[str, ...], float]:
    """Parse contents inside `/ ... /` for a Parameter declaration."""
    data: dict[tuple[str, ...], float] = {}
    if dim == 0:
        s = raw.strip()
        if s:
            data[()] = _parse_gams_number(s, line)
        return data

    # Split by newlines and commas outside quotes
    items: list[str] = []
    for raw_line in raw.split("\n"):
        s = raw_line.strip()
        if not s:
            continue
        items.extend(_split_outside_quotes(s, ","))

    for item in items:
        s = item.strip()
        if not s:
            continue
        # Expect "<label> <value>" (optionally with '=' between them)
        label, rest = _split_first_label_and_rest(s)
        rest = rest.strip()
        if rest.startswith("="):
            rest = rest[1:].strip()
        if not label or not rest:
            raise ParseError(f"Malformed parameter data entry: {s!r}", line)
        # Value is the first whitespace token of rest
        val_token = rest.split()[0]
        val = _parse_gams_number(val_token, line)
        for tup in _split_label_tuple(label):
            data[tup] = val
    return data


def _parse_table_body(raw: str, dim: int, line: int) -> dict[tuple[str, ...], float]:
    """Parse a column-aligned GAMS Table body into {(row..., col...): value}."""
    lines = [ln for ln in raw.split("\n") if ln.strip()]
    if not lines:
        return {}

    # First non-empty line contains column headers (with column start/end spans)
    header_line = lines[0]
    col_matches = list(re.finditer(r"'(?:[^']*)'|\"(?:[^\"]*)\"|[^\s]+", header_line))
    if not col_matches:
        return {}

    col_headers: list[tuple[tuple[str, ...], int, int]] = []
    for m in col_matches:
        raw_h = m.group(0).strip().strip("'\"")
        # Handle dotted column headers like a.b
        h_tup = tuple(p.strip().lower() for p in raw_h.split("."))
        col_headers.append((h_tup, m.start(), m.end()))

    # Compute column midpoints / boundaries for accurate alignment even with missing cells
    col_centers = [(s + e) / 2.0 for _, s, e in col_headers]

    data: dict[tuple[str, ...], float] = {}
    for row_line in lines[1:]:
        # Continuation table headers with '+' at start (GAMS multi-panel tables)
        stripped = row_line.lstrip()
        if stripped.startswith("+"):
            # Re-parse column headers for continuation panel
            panel_line = stripped[1:]
            offset = len(row_line) - len(panel_line)
            col_matches = list(re.finditer(r"'(?:[^']*)'|\"(?:[^\"]*)\"|[^\s]+", panel_line))
            col_headers = []
            for m in col_matches:
                raw_h = m.group(0).strip().strip("'\"")
                h_tup = tuple(p.strip().lower() for p in raw_h.split("."))
                col_headers.append((h_tup, m.start() + offset, m.end() + offset))
            col_centers = [(s + e) / 2.0 for _, s, e in col_headers]
            continue

        toks = list(re.finditer(r"'(?:[^']*)'|\"(?:[^\"]*)\"|[^\s]+", row_line))
        if len(toks) < 2:
            continue

        row_label_raw = toks[0].group(0).strip().strip("'\"")
        row_tup = tuple(p.strip().lower() for p in row_label_raw.split("."))
        val_toks = toks[1:]

        # If exact count matches number of columns, map 1-to-1;
        # otherwise use column alignment proximity (supports sparse tables!)
        if len(val_toks) == len(col_headers):
            for vt, (h_tup, _, _) in zip(val_toks, col_headers):
                val = _parse_gams_number(vt.group(0), line)
                data[row_tup + h_tup] = val
        else:
            for vt in val_toks:
                center = (vt.start() + vt.end()) / 2.0
                best_idx = min(
                    range(len(col_centers)),
                    key=lambda idx: abs(col_centers[idx] - center),
                )
                h_tup = col_headers[best_idx][0]
                val = _parse_gams_number(vt.group(0), line)
                data[row_tup + h_tup] = val

    return data


def _split_outside_quotes(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_q: Optional[str] = None
    for ch in text:
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
        else:
            if ch in ("'", '"'):
                in_q = ch
                cur.append(ch)
            elif ch == sep:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
    parts.append("".join(cur))
    return parts


def _split_first_label_and_rest(text: str) -> tuple[str, str]:
    s = text.strip()
    if not s:
        return "", ""
    if s[0] in ("'", '"'):
        q = s[0]
        end = s.find(q, 1)
        if end == -1:
            return s[1:], ""
        return s[1:end], s[end + 1 :].strip()
    # Unquoted label runs until first whitespace
    m = re.match(r"^([^\s]+)\s*(.*)$", s)
    if not m:
        return s, ""
    return m.group(1), m.group(2)
