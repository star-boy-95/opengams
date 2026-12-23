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

SINGLE_CHARS = set("+-*/^$()[]{},;:=<>.")


@dataclass
class PreprocessedSource:
    text: str
    title: str
    eolcom: Optional[str]
    lines: list[str]


def preprocess_gams(
    source: str,
    base_dir: Optional[str] = None,
    _seen_includes: Optional[set[str]] = None,
) -> PreprocessedSource:
    """Preprocess GAMS source: handle $ontext/$offtext, $title, $set, $include, $eolcom, and col-1 '*'."""
    if _seen_includes is None:
        _seen_includes = set()

    macros: dict[str, str] = {}
    title = ""
    eolcom: Optional[str] = None
    in_block_comment = False
    out_lines: list[str] = []

    raw_lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    for line in raw_lines:
        # Handle $ontext / $offtext
        stripped = line.strip()
        low_stripped = stripped.lower()

        if in_block_comment:
            if low_stripped.startswith("$offtext"):
                in_block_comment = False
            out_lines.append("")
            continue

        if low_stripped.startswith("$ontext"):
            in_block_comment = True
            out_lines.append("")
            continue

        # Column-1 '*' comment
        if line.startswith("*"):
            out_lines.append("")
            continue

        # Dollar control directives (column 1 or leading whitespace)
        if stripped.startswith("$"):
            parts = stripped.split(None, 2)
            directive = parts[0].lower()
            if directive == "$title":
                title = stripped[6:].strip()
                out_lines.append("")
                continue
            elif directive in ("$set", "$setglobal", "$setlocal"):
                if len(parts) >= 3:
                    macros[parts[1].lower()] = parts[2].strip()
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
                if len(parts) >= 2:
                    inc_name = parts[1].strip().strip("'\"")
                    inc_path = (
                        os.path.join(base_dir, inc_name)
                        if base_dir and not os.path.isabs(inc_name)
                        else inc_name
                    )
                    inc_abs = os.path.abspath(inc_path)
                    if inc_abs in _seen_includes:
                        raise LexError(f"Circular $include detected: {inc_name}")
                    if not os.path.exists(inc_abs):
                        raise LexError(f"$include file not found: {inc_path}")
                    _seen_includes.add(inc_abs)
                    with open(inc_abs, "r", encoding="utf-8") as fh:
                        inc_src = fh.read()
                    inc_pre = preprocess_gams(
                        inc_src,
                        base_dir=os.path.dirname(inc_abs),
                        _seen_includes=_seen_includes,
                    )
                    if inc_pre.title and not title:
                        title = inc_pre.title
                    out_lines.extend(inc_pre.lines)
                    continue
            elif directive in ("$stitle", "$if", "$endif", "$ontext", "$offtext", "$onempty", "$offempty", "$onlisting", "$offlisting", "$onsymlist", "$offsymlist"):
                # Recognized GAMS directives ignored safely
                out_lines.append("")
                continue
            else:
                # Unknown dollar directive at col 1: skip line gracefully
                out_lines.append("")
                continue

        # Substitute %macro% variables
        if macros and "%" in line:
            def _sub(match: re.Match[str]) -> str:
                key = match.group(1).lower()
                return macros.get(key, match.group(0))

            line = re.sub(r"%([A-Za-z0-9_]+)%", _sub, line)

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
            kind = "PUNCT" if ch in "()[]{},;:" else "OP"
            tokens.append(Token(kind, ch, line, col, i))
            i += 1
            col += 1
            continue

        raise LexError(f"Unexpected character {ch!r}", line, col)

    tokens.append(Token("EOF", "", line, col, n))
    return tokens
