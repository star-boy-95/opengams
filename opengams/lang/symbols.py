"""Lightweight symbol scanner behind the preprocessor's ``defined``/``declared``/``card`` tests.

GAMS evaluates ``$if defined x`` while compiling, so the preprocessor has to know what the
source emitted so far has declared. This scanner only recognises declarations, data
statements, assignments and equation definitions; full parsing stays in ``parser.py``.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional, Union

_TOKEN = re.compile(
    r"""'[^'\n]*'|"[^"\n]*"|[A-Za-z_]\w*|\d[\w.]*|\.\.|=[a-zA-Z]=|==|<>|<=|>=|\n|[^\s]"""
)
_KINDS = {
    "set": "set", "sets": "set",
    "scalar": "par", "scalars": "par", "parameter": "par", "parameters": "par", "table": "par",
    "variable": "var", "variables": "var",
    "equation": "equ", "equations": "equ",
    "model": "mod", "models": "mod",
    "file": "fil", "files": "fil",
    "acronym": "acr", "acronyms": "acr",
    "alias": "alias",
}
_PREFIXES = {
    "singleton": "set", "free": "var", "positive": "var", "nonnegative": "var", "negative": "var",
    "binary": "var", "integer": "var", "sos1": "var", "sos2": "var", "semicont": "var", "semiint": "var",
}
_IDENT = re.compile(r"[A-Za-z_]\w*\Z")


class SymbolScanner:
    """Consumes emitted source line by line and tracks declared and defined symbols."""

    def __init__(self) -> None:
        self.kinds: dict[str, str] = {}
        self.defined: set[str] = set()
        self.loaded: set[str] = set()
        self.quoted: set[str] = set()  # quoted text in statements, which may be labels
        self.multi: Union[bool, str] = False  # state of $onMulti, or "r", for the line being fed
        # Data statements that make up the current value. Replaced ones move to _old_data,
        # because GAMS keeps their labels as unique elements.
        self.data: dict[str, list[str]] = {}
        self._old_data: list[tuple[str, str]] = []
        self._opaque: set[str] = set()  # current value includes a $load
        self._name_multi: Union[bool, str] = False
        self._after_name = False
        self._indexed: set[str] = set()
        self._alias: dict[str, str] = {}
        self._state = "start"
        self._kind = ""
        self._table = False
        self._has_table = False
        self._name: Optional[str] = None
        self._raw = ""
        self._depth = 0
        self._firsts: list[Optional[str]] = [None]  # first identifier of the statement, per paren level
        self._keyword = ""
        self._alias_names: list[str] = []
        self._line_start = True

    # -- queries --------------------------------------------------------

    @property
    def in_data(self) -> bool:
        return self._state in ("data", "table")

    def resolve(self, name: str) -> str:
        name = name.lower()
        return self._alias.get(name, name)

    def is_defined(self, name: str) -> bool:
        return self.resolve(name) in self.defined

    def mark_loaded(self, name: str) -> None:
        name = self.resolve(name)
        self.defined.add(name)
        self.loaded.add(name)
        self._opaque.add(name)

    def card(self, name: str) -> Optional[int]:
        """Number of compile-time elements of a set, or None when it cannot be known here."""
        name = self.resolve(name)
        if self.kinds.get(name) != "set" or name in self._opaque:
            return None
        labels = self._labels(self.data.get(name, ()))
        return None if labels is None else len(labels)

    def has_label(self, label: str) -> Optional[bool]:
        """Whether a data statement introduced ``label``; None when that cannot be told here."""
        unsure = bool(self.loaded) or self._has_table or label.lower() in self.quoted
        current = [(name, raw) for name, segments in self.data.items() for raw in segments]
        for name, raw in current + self._old_data:
            if self.kinds.get(name) not in ("set", "par"):
                continue
            labels = self._labels([raw])
            if labels is None:
                unsure = True
            elif any(label.lower() in key for key in labels):
                return True
        return None if unsure else False

    def scalar(self, name: str) -> Optional[float]:
        """Value from the last data statement: merging and replacing agree for a scalar."""
        segments = self.data.get(name)
        if self.kinds.get(name) != "par" or name in self._opaque or name in self._indexed or not segments:
            return None
        values = [raw for raw in segments if raw.strip()]
        try:
            return float(values[-1]) if values else 0.0
        except ValueError:
            return None

    @staticmethod
    def _labels(segments: Iterable[str]) -> Optional[set[tuple[str, ...]]]:
        from opengams.errors import ParseError
        from opengams.lang.parser import _parse_set_data

        labels: set[tuple[str, ...]] = set()
        for raw in segments:
            if re.search(r"\bset\s*\.|[#%]", raw, re.IGNORECASE):  # references or unresolved %variables%
                return None
            try:
                labels.update(entry.key for entry in _parse_set_data(raw, 0))
            except ParseError:
                return None
        return labels

    # -- scanning -------------------------------------------------------

    def feed(self, line: str, partial: bool = False) -> None:
        end = 0
        self._line_start = True
        for match in _TOKEN.finditer(line if partial else line + "\n"):
            token = match.group()
            if self._state == "data":
                self._raw += line[end:match.start()]
            end = match.end()
            self._scan(token)
            self._line_start = False

    def _begin(self, keyword: str) -> None:
        self._kind = _PREFIXES.get(keyword) or _KINDS[keyword]
        self._table = keyword == "table"
        self._has_table = self._has_table or self._table
        self._state = "alias" if self._kind == "alias" else "prefix" if keyword in _PREFIXES else "name"
        self._alias_names = []

    def _scan(self, token: str) -> None:
        getattr(self, f"_in_{self._state}")(token, token.lower())

    def _in_start(self, token: str, low: str) -> None:
        if token in (";", "\n"):
            return
        if low in _KINDS or low in _PREFIXES:
            self._begin(low)
            return
        self._state = "exec"
        self._firsts = [None]
        self._keyword = low
        self._in_exec(token, low)

    def _in_prefix(self, token: str, low: str) -> None:
        """After ``positive``/``singleton``: the optional ``variable(s)``/``set(s)`` keyword."""
        self._state = "name"
        if _KINDS.get(low) != self._kind:
            self._in_name(token, low)

    def _in_name(self, token: str, low: str) -> None:
        if token == ";":
            self._state = "start"
        elif low in _KINDS or low in _PREFIXES:
            self._begin(low)
        elif _IDENT.match(token):
            self._name = low
            self._name_multi = self.multi  # the runtime also reads the switch at the name
            self._after_name = True
            self.kinds.setdefault(low, self._kind)
            self._depth = 0
            self._state = "text"

    def _in_text(self, token: str, low: str) -> None:
        """After a declared name: optional (domain), optional text, optional / data /."""
        if self._after_name and token == "(" and self._name:
            self._indexed.add(self._name)
        self._after_name = False
        if token == "(":
            self._depth += 1
        elif token == ")":
            self._depth -= 1
        elif self._depth > 0:
            return
        elif token == "/" and not self._table:
            self._state = "data"
            self._raw = ""
        elif token == ";":
            self._state = "start"
        elif token == "\n":
            self._state = "table" if self._table else "after"
            if self._table and self._name:
                self.defined.add(self._name)
        elif token == ",":
            self._state = "name"

    def _in_after(self, token: str, low: str) -> None:
        """At a line start after a declared item: its data, more text, or the next item."""
        if token == "\n":
            return
        self._state = "text"
        if token == "(" or token == "/" or token[0] in "'\"" or token in ",;":
            self._in_text(token, low)
        else:
            self._in_name(token, low)

    def _in_data(self, token: str, low: str) -> None:
        if token != "/":
            self._raw += token
            return
        if self._name:
            self.defined.add(self._name)
            # As in the runtime: a set grows unless $onMultiR, a parameter only grows under $onMulti
            if self._name_multi == "r" or (self._kind == "par" and not self._name_multi):
                self._old_data += [(self._name, raw) for raw in self.data.pop(self._name, ())]
                self._opaque.discard(self._name)
            self.data.setdefault(self._name, []).append(self._raw)
        self._state = "name"

    def _in_table(self, token: str, low: str) -> None:
        if token == ";":
            self._state = "start"

    def _in_alias(self, token: str, low: str) -> None:
        if _IDENT.match(token):
            self._alias_names.append(low)
        elif token in ";\n)" and self._alias_names:
            known = [self.resolve(n) for n in self._alias_names if self.resolve(n) in self.kinds]
            root = known[0] if known else self._alias_names[0]
            for name in self._alias_names:
                if name != root:
                    self._alias[name] = root
                    self.kinds.setdefault(name, "set")
            self._alias_names = []
        if token == ";":
            self._state = "start"

    def _in_exec(self, token: str, low: str) -> None:
        firsts = self._firsts
        if token[0] in "'\"":
            self.quoted.add(low[1:-1])
        if token in "([":
            firsts.append(None)
        elif token in ")]":
            if len(firsts) > 1:
                firsts.pop()
        elif token == ";":
            if len(firsts) == 1:
                self._state = "start"
            firsts[-1] = None
        elif token == ",":
            if len(firsts) > 1:
                firsts[-1] = None
        elif self._line_start and len(firsts) == 1 and (low in _KINDS or low in _PREFIXES):
            self._begin(low)  # GAMS lets a declaration keyword end an unterminated statement
        elif _IDENT.match(token):
            if self._keyword in ("execute_load", "execute_loaddc", "option", "options"):
                if firsts[-1] is not None or self._keyword.startswith("execute"):
                    self._assign(low)
            if firsts[-1] is None:
                firsts[-1] = low
        elif token in ("=", "..") and firsts[-1] is not None:
            self._assign(firsts[-1])

    def _assign(self, name: str) -> None:
        name = self.resolve(name)
        if name in self.kinds:
            self.defined.add(name)
