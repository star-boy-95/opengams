"""GAMS-compatible tokenizer (the preprocessor lives in ``preprocessor.py``).

Handles GAMS conventions:
- Case-insensitive keywords and identifiers
- Equation operators (=e=, =l=, =g=, =n=), '..' definition, '++'/'--' circular lag/lead
- Raw preservation of source lines so Table blocks and slash data blocks can be
  parsed with full fidelity (including hyphenated labels and column alignment).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from opengams.errors import LexError
from opengams.lang.preprocessor import PreprocessedSource, preprocess_gams
from opengams.lang.symbols import APOSTROPHE

__all__ = ["PreprocessedSource", "Token", "preprocess_gams", "tokenize"]


@dataclass
class Token:
    kind: str  # IDENT, NUMBER, STRING, OP, PUNCT, NEWLINE, CODE (embeddedCode block, by first line), EOF,
    # STRAY (a lone quote or another character that only descriptive text and data may contain)
    value: str
    line: int
    col: int
    raw_offset: int = 0  # character offset in preprocessed source


MULTI_OPS = (
    "=e=", "=l=", "=g=", "=n=",
    "..", "**", "++", "--", "<=>", "->", "<>", "<=", ">=",
)

SINGLE_CHARS = set("+-*/^$()[]{},;:=<>.%|@#\\")  # "\\" occurs in unquoted file names
OPENING = {")": "(", "]": "[", "}": "{"}
# Runs matched at once: character-by-character scanning dominated the parse of long programs
_BLANKS = re.compile(r"[ \t\r]+")
_WORD = re.compile(r"\w+")
DIGITS = frozenset("0123456789")


def tokenize(pre: PreprocessedSource) -> list[Token]:
    """Tokenize preprocessed GAMS source into a stream of Tokens."""
    src = pre.text
    n = len(src)
    tokens: list[Token] = []
    brackets: list[int] = []  # token indices of the open ( [ {
    put_blocks = pre.put_blocks
    emitted_puts: set[int] = set()
    i = 0
    line = 1
    col = 1

    while i < n:
        if put_blocks and col == 1 and line in put_blocks and line not in emitted_puts:
            emitted_puts.add(line)
            tokens.append(Token("PUTBLOCK", str(line), line, 1, i))
        ch = src[i]

        # Newline
        if ch == "\n":
            if not tokens or tokens[-1].kind != "NEWLINE":  # runs of blank lines would slow the parser down
                tokens.append(Token("NEWLINE", "\n", line, col, i))
            i += 1
            line += 1
            col = 1
            continue

        # Whitespace
        if ch in (" ", "\t", "\r"):
            end = _BLANKS.match(src, i).end()
            col += end - i
            i = end
            continue

        # Quoted string ('...' or "...")
        if ch in ("'", '"'):
            quote = ch
            start_col = col
            start_off = i
            end = src.find("\n", i)
            if src.find(quote, i + 1, n if end < 0 else end) < 0 or APOSTROPHE.match(src, i):
                tokens.append(Token("STRAY", quote, line, col, i))  # as in "j's share"
                i += 1
                col += 1
                continue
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
        if ch in DIGITS or (ch == "." and i + 1 < n and src[i + 1] in DIGITS):
            start_col = col
            start_off = i
            start_i = i
            has_dot = ch == "."
            i += 1
            col += 1
            while i < n:
                c = src[i]
                if c in DIGITS:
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
                if exp_i < n and src[exp_i] in DIGITS:
                    while exp_i < n and src[exp_i] in DIGITS:
                        exp_i += 1
                    col += exp_i - i
                    i = exp_i
            tokens.append(Token("NUMBER", src[start_i:i], line, start_col, start_off))
            continue

        # Identifier
        if ch.isalpha() or ch == "_":
            start_col = col
            start_off = i
            start_i = i
            end = _WORD.match(src, i).end()
            col += end - i
            i = end
            if line in pre.code_blocks and src[start_i:i].lower().removeprefix("continue").startswith("embeddedcode"):
                block = pre.code_blocks[line]
                tokens.append(Token("CODE", str(line), line, start_col, start_off))
                for _ in range(block.last_line - line):
                    i = src.index("\n", i) + 1
                i += block.end_col
                line, col = block.last_line, block.end_col + 1
                continue
            tokens.append(Token("IDENT", src[start_i:i], line, start_col, start_off))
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

        # Single-character punctuation / operators
        if ch in SINGLE_CHARS:
            kind = "PUNCT" if ch in "()[]{},;:%" else "OP"
            tokens.append(Token(kind, ch, line, col, i))
            if ch in "([{":
                brackets.append(len(tokens) - 1)
            elif ch in OPENING and brackets and tokens[brackets[-1]].value == OPENING[ch]:
                # [ ] and { } mean ( ); a mismatched pair keeps its spelling, so the parser rejects it
                tokens[brackets.pop()].value, tokens[-1].value = "(", ")"
            i += 1
            col += 1
            continue

        tokens.append(Token("STRAY", ch, line, col, i))  # as in "O&M cost"
        i += 1
        col += 1

    if put_blocks and col == 1 and line in put_blocks and line not in emitted_puts:
        emitted_puts.add(line)
        tokens.append(Token("PUTBLOCK", str(line), line, 1, n))
    tokens.append(Token("EOF", "", line, col, n))
    return tokens
