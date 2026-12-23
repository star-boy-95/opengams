"""GAMS-compatible preprocessor and tokenizer.

Handles GAMS conventions:
- Column-1 '*' comment lines
- $title, $ontext/$offtext, $set/%macro%, $include, $eolcom
- Case-insensitive keywords and identifiers
- Equation operators (=e=, =l=, =g=, =n=), '..' definition, '++'/'--' circular lag/lead
- Raw preservation of source lines so Table blocks and slash data blocks can be
  parsed with full fidelity (including hyphenated labels and column alignment).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

from opengams.errors import LexError


@dataclass
class Token:
    kind: str  # IDENT, NUMBER, STRING, OP, PUNCT, NEWLINE, EOF
    value: str
    line: int
    col: int
    raw_offset: int = 0  # character offset in preprocessed source


MULTI_OPS = (
    "=e=", "=l=", "=g=", "=n=",
    "..", "**", "++", "--", "<>", "<=", ">=",
)

SINGLE_CHARS = set("+-*/^$()[]{},;:=<>.%")

SUPPORTED_DIRECTIVES = {
    "$title",
    "$stitle",
    "$ontext",
    "$offtext",
    "$set",
    "$setglobal",
    "$setlocal",
    "$eolcom",
    "$include",
    "$onempty",
    "$offempty",
    "$onlisting",
    "$offlisting",
    "$onsymlist",
    "$offsymlist",
}

SUPPORTED_NOOP_DIRECTIVES = {
    "$stitle",
    "$ontext",
    "$offtext",
    "$onempty",
    "$offempty",
    "$onlisting",
    "$offlisting",
    "$onsymlist",
    "$offsymlist",
}


def _expand_macros(text: str, macros: dict[str, str]) -> str:
    if not macros or "%" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1).lower()
        return macros.get(key, match.group(0))

    return re.sub(r"%([A-Za-z0-9_]+)%", _sub, text)


@dataclass
class PreprocessedSource:
    text: str
    title: str
    eolcom: Optional[str]
    lines: list[str]


def preprocess_gams(
    source: str,
    base_dir: Optional[str] = None,
    allow_file_io: bool = True,
    _include_stack: Optional[tuple[str, ...]] = None,
    _macros: Optional[dict[str, str]] = None,
) -> PreprocessedSource:
    """Preprocess GAMS source: handle $ontext/$offtext, $title, $set, $include, $eolcom, and col-1 '*'."""
    include_stack: tuple[str, ...] = _include_stack if _include_stack is not None else ()
    macros: dict[str, str] = _macros if _macros is not None else {}
    title = ""
    eolcom: Optional[str] = None
    in_block_comment = False
    out_lines: list[str] = []

    raw_lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    for line_no, line in enumerate(raw_lines, start=1):
        # Handle $ontext / $offtext
        stripped = line.strip()
        low_stripped = stripped.lower()

        if in_block_comment:
            if low_stripped == "$offtext" or low_stripped.startswith(("$offtext ", "$offtext\t")):
                in_block_comment = False
            out_lines.append("")
            continue

        if low_stripped == "$ontext" or low_stripped.startswith(("$ontext ", "$ontext\t")):
            in_block_comment = True
            out_lines.append("")
            continue

        # Column-1 '*' comment
        if line.startswith("*"):
            out_lines.append("")
            continue

        # Dollar control directives ONLY when '$' is followed by an alphabetic character
        # (so indented continuation lines like `$(0)` or `$(ord(i) > 1)` are never discarded!)
        if stripped.startswith("$") and len(stripped) > 1 and stripped[1].isalpha():
            parts = stripped.split(None, 2)
            directive = parts[0].lower()

            if directive not in SUPPORTED_DIRECTIVES:
                raise LexError(f"Unsupported GAMS directive {directive!r}", line_no, 1)

            if directive == "$title":
                title = _expand_macros(stripped[6:].strip(), macros)
                out_lines.append("")
                continue
            elif directive in ("$set", "$setglobal", "$setlocal"):
                if len(parts) >= 3:
                    val = _expand_macros(parts[2].strip(), macros)
                    macros[parts[1].lower()] = val
                elif len(parts) == 2:
                    macros[parts[1].lower()] = ""
                out_lines.append("")
                continue
            elif directive == "$eolcom":
                if len(parts) >= 2:
                    eolcom = parts[1].strip()
                out_lines.append("")
                continue
            elif directive == "$include":
                if not allow_file_io:
                    raise LexError("$include is disabled in restricted/Studio mode", line_no, 1)
                if len(parts) < 2:
                    raise LexError("$include directive missing filename", line_no, 1)
                inc_name = _expand_macros(parts[1].strip().strip("'\""), macros)
                inc_path = (
                    os.path.join(base_dir, inc_name)
                    if base_dir and not os.path.isabs(inc_name)
                    else inc_name
                )
                inc_abs = os.path.abspath(inc_path)
                if inc_abs in include_stack:
                    raise LexError(f"Circular $include detected: {inc_name}", line_no, 1)
                if not os.path.exists(inc_abs):
                    raise LexError(f"$include file not found: {inc_path}", line_no, 1)
                with open(inc_abs, "r", encoding="utf-8") as fh:
                    inc_src = fh.read()
                inc_pre = preprocess_gams(
                    inc_src,
                    base_dir=os.path.dirname(inc_abs),
                    allow_file_io=allow_file_io,
                    _include_stack=include_stack + (inc_abs,),
                    _macros=macros,
                )
                if inc_pre.title and not title:
                    title = inc_pre.title
                out_lines.extend(inc_pre.lines)
                continue
            elif directive in SUPPORTED_NOOP_DIRECTIVES:
                # Recognized benign GAMS directives ignored safely
                out_lines.append("")
                continue
            raise LexError(f"Unsupported GAMS directive {directive!r}", line_no, 1)

        # Substitute %macro% variables
        if macros and "%" in line:
            line = _expand_macros(line, macros)

        # Strip inline eolcom comment (respecting quotes)
        if eolcom and eolcom in line:
            line = _strip_inline_comment(line, eolcom)

        out_lines.append(line)

    text = "\n".join(out_lines)
    return PreprocessedSource(text=text, title=title, eolcom=eolcom, lines=out_lines)


def _strip_inline_comment(line: str, marker: str) -> str:
    in_quote: Optional[str] = None
    mlen = len(marker)
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif line[i : i + mlen] == marker:
                return line[:i]
        i += 1
    return line


def tokenize(pre: PreprocessedSource) -> list[Token]:
    """Tokenize preprocessed GAMS source into a stream of Tokens."""
    src = pre.text
    n = len(src)
    tokens: list[Token] = []
    i = 0
    line = 1
    col = 1

    while i < n:
        ch = src[i]

        # Newline
        if ch == "\n":
            tokens.append(Token("NEWLINE", "\n", line, col, i))
            i += 1
            line += 1
            col = 1
            continue

        # Whitespace
        if ch in (" ", "\t", "\r"):
            i += 1
            col += 1
            continue

        # Quoted string ('...' or "...")
        if ch in ("'", '"'):
            quote = ch
            start_col = col
            start_off = i
            i += 1
            col += 1
            buf: list[str] = []
            while i < n:
                c = src[i]
                if c == quote:
                    # Doubled quote escapes the quote in GAMS
                    if i + 1 < n and src[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        col += 2
                        continue
                    i += 1
                    col += 1
                    break
                if c == "\n":
                    raise LexError("Unterminated string literal", line, start_col)
                buf.append(c)
                i += 1
                col += 1
            else:
                raise LexError("Unterminated string literal", line, start_col)
            tokens.append(Token("STRING", "".join(buf), line, start_col, start_off))
            continue

        # Number (digits or leading '.' followed by digit)
        if ch.isdigit() or (ch == "." and i + 1 < n and src[i + 1].isdigit()):
            start_col = col
            start_off = i
            start_i = i
            has_dot = ch == "."
            i += 1
            col += 1
            while i < n:
                c = src[i]
                if c.isdigit():
                    i += 1
                    col += 1
                elif c == "." and not has_dot and not (i + 1 < n and src[i + 1] == "."):
                    has_dot = True
                    i += 1
                    col += 1
                else:
                    break
            # Optional exponent part (e.g. 1e-5, 2.5E+3)
            if i < n and src[i] in ("e", "E"):
                exp_i = i + 1
                if exp_i < n and src[exp_i] in ("+", "-"):
                    exp_i += 1
                if exp_i < n and src[exp_i].isdigit():
                    while exp_i < n and src[exp_i].isdigit():
                        exp_i += 1
                    col += exp_i - i
                    i = exp_i
            tokens.append(Token("NUMBER", src[start_i:i], line, start_col, start_off))
            continue

        # Multi-character operators (check case-insensitively for =e=, =l=, =g=, =n=)
        matched_op = None
        for op in MULTI_OPS:
            olen = len(op)
            if src[i : i + olen].lower() == op:
                matched_op = op
                break
        if matched_op is not None:
            tokens.append(Token("OP", matched_op, line, col, i))
            i += len(matched_op)
            col += len(matched_op)
            continue

        # Identifier
        if ch.isalpha() or ch == "_":
            start_col = col
            start_off = i
            start_i = i
            i += 1
            col += 1
            while i < n and (src[i].isalnum() or src[i] == "_"):
                i += 1
                col += 1
            tokens.append(Token("IDENT", src[start_i:i], line, start_col, start_off))
            continue

        # Single-character punctuation / operators
        if ch in SINGLE_CHARS:
            kind = "PUNCT" if ch in "()[]{},;:%" else "OP"
            tokens.append(Token(kind, ch, line, col, i))
            i += 1
            col += 1
            continue

        raise LexError(f"Unexpected character {ch!r}", line, col)

    tokens.append(Token("EOF", "", line, col, n))
    return tokens
