"""Compile-time symbol table behind ``defined``/``declared``/``card``, ``$load`` and embedded code.

GAMS evaluates ``$if defined x`` while compiling, so the preprocessor has to know what the
source emitted so far has declared. This scanner only recognises declarations, data
statements, assignments and equation definitions; full parsing stays in ``parser.py``.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from itertools import chain
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping, Optional, Union

from opengams.errors import OpenGAMSError
from opengams.gdx.model import (
    ACRONYM, EPS, EQU_TYPES, GdxSymbol, Key, arranged, domain_dimension, equation_bounds, first_key, fold_label, in_order, is_eps,
    ranking,
)

if TYPE_CHECKING:
    from opengams.lang.preprocessor import ModeLog

# In "farmer's" the apostrophe quotes nothing. "farmers' share" cannot be told from "put i.tl' '", unless it has no partner
APOSTROPHE = re.compile(r"(?<=\w)'(?:s|t|re|ll|ve|d|m)(?=[\s,.;)]|\Z)", re.IGNORECASE)
_TOKEN = re.compile(
    APOSTROPHE.pattern + r"""|'[^'\n]*(?:''[^'\n]*)*'|"[^"\n]*(?:""[^"\n]*)*"|[A-Za-z_]\w*|\d[\w.]*|\.\.|=[a-zA-Z]=|==|<>|<=|>=|\n|[^\s]"""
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
    "singleton": "set", "free": "var", "positive": "var", "nonnegative": "var", "negative": "var", "nonpositive": "var",
    "binary": "var", "integer": "var", "sos1": "var", "sos2": "var", "semicont": "var", "semiint": "var",
}
RESERVED_VALUES = frozenset(("eps", "inf", "na", "no", "undf", "yes"))
# Keywords that begin a statement and so end a table without ";". A label with the same name must be quoted
TABLE_ENDS = frozenset((*_KINDS, *_PREFIXES, *"""
    abort break continue display embeddedcode execute execute_load execute_loaddc execute_loadhandle execute_loadpoint
    execute_unload execute_unloaddi execute_unloadidx executetool for function functions if loop option options put
    put_utilities put_utility putclear putclose putfmcl puthd putheader putpage puttitle puttl repeat solve while""".split()))
# The same with a suffix; after another word the dot belongs to a label
SUFFIXED = ("abort.noerror", "execute.checkerrorlevel", "execute.async", "executetool.checkerrorlevel", "executetool.async")
_TABLE_END = re.compile(r"[ \t]*([a-z]\w*)[ \t]*(.*)", re.IGNORECASE)
_IDENT = re.compile(r"[A-Za-z_]\w*\Z")
_SET_REFERENCE = re.compile(r"""'[^']*'|"[^"]*"|(?<![\w+-])(?:set\s*\.\s*|\#)([A-Za-z_]\w*)(?![\w+-])""", re.IGNORECASE)
_NOTHING = "\0"  # stands for the elements of an empty set

Records = dict[Key, Any]


def begins_cell(text: str, acronyms: Iterable[str]) -> bool:
    """Whether the text after the first word of a table row continues its label or is a value."""
    word = re.match(r"\w+", text)
    if word and not word[0][0].isdigit():
        return word[0].lower() in RESERVED_VALUES or word[0].lower() in acronyms
    return bool(word) or text[0] in ".+-*:="


def no_table(text: str, acronyms: Iterable[str]) -> bool:
    """Whether the lines after the heading of a table are a statement, and the table has no rows.

    Keywords are also seen as column labels, as in "free  used", and then there are values in the lines below.
    """
    end = re.match(r"""(?:'[^'\n]*'|"[^"\n]*"|[^;])*""", text)
    lines = [line for line in (end[0] if end else "").split("\n") if line.strip()]
    match = _TABLE_END.match(lines[0]) if lines else None
    if not match or match[1].lower() not in TABLE_ENDS:
        return False
    after = (match[2] or (lines[1] if len(lines) > 1 else "")).strip()
    if after[:1] in ("(", "[", "{"):
        return match[1].lower() in ("loop", "if", "while", "for", "repeat", "abort", "display", "alias", "put")
    below = re.sub(r"""'[^'\n]*'|"[^"\n]*\"""", "", "\n".join(lines[1:]))
    return after[:1] == "$" or not any(begins_cell(word, acronyms) for word in re.findall(r"\w+", below))


def removed_records(domain, keys, removed, resolve, dimension) -> set[Key]:
    """Project each occurrence of a reduced domain set, including aliases and tuple sets."""
    spans = []
    offset = 0
    for index in domain:
        root = resolve(index)
        width = dimension(root) or 1
        if root in removed:
            spans.append((offset, offset + width, removed[root]))
        offset += width
    return {key for key in keys if any(key[a:b] in gone for a, b, gone in spans)} if spans else set()


class SymbolScanner:
    """Consumes emitted source line by line and tracks declared and defined symbols."""

    def __init__(self, modes: ModeLog) -> None:
        self.kinds: dict[str, str] = {}
        self.defined: set[str] = set()
        self.loaded: set[str] = set()
        self.modes = modes
        self.line = 0  # line of the program being fed
        self._first_line = 0  # of the data statement
        self._bracket = ""  # what closes the brackets of the constant expression that the data are in
        # Compile-time content by data statements, $load and embedded code. Labels have the spelling
        # they were first seen with. None: cannot be known here.
        self.data: dict[str, Optional[Records]] = {}
        # $unload needs the declaration defaults even after a replacing load.
        self._equation_data: dict[str, dict[Key, dict[str, float]]] = {}
        self.spelled: dict[str, str] = {}  # declared names as spelled
        self.texts: dict[str, str] = {}
        self.types: dict[str, str] = {}  # declared variable types, types of equation definitions
        self.loaded_types: dict[str, str] = {}  # of equations without definition
        self.domains: dict[str, list[str]] = {}
        self.implicit_domains: dict[str, list[int]] = {}  # domain positions declared with '<'
        self.scalars: set[str] = set()
        self.singletons: set[str] = set()
        # The unique elements: lower case -> spelling, both of the first occurrence in the text. This is the entry order
        # of GAMS (User's Guide, "Ordered and Unordered Sets") for the whole program, also when it runs
        self.labels: dict[str, str] = {}
        self._ranks: dict[str, int] = {}  # their places, see _places
        self._unsure = False  # some data could not be read, so labels may be missing
        self._name_multi: Union[bool, str] = False
        self._after_name = False
        self._alias: dict[str, str] = {}
        self._state = "start"
        self._kind = ""
        self._table = False
        self._text: list[str] = []
        self._name: Optional[str] = None
        self._raw: list[str] = []  # tokens of the data statement
        self._table_word: Optional[tuple[int, str]] = None  # a line of the table that may start a statement
        self._first_name = True  # no name follows the keyword so far
        self._depth = 0  # of the parentheses in a text
        self._domain_depth = 0
        self._firsts: list[Optional[str]] = [None]  # first identifier of the statement, per paren level
        self._indices = [False]  # whether the paren level holds the indices of a symbol
        self._before = ("", "")  # the two tokens before, in a statement
        self._keyword = ""
        self._in_domain = False
        self._alias_names: list[str] = []
        self._line_start = True

    # -- queries --------------------------------------------------------

    @property
    def in_data(self) -> bool:
        return self._state in ("data", "table")

    def would_be_in_data(self, text: str) -> bool:
        """Whether ``text``, fed next, would end inside a data statement."""
        probe = SymbolScanner(self.modes)
        probe.line = self.line
        for name in ("_state", "_kind", "_table", "_name", "_depth", "_keyword", "_after_name", "_bracket", "_first_name"):
            setattr(probe, name, getattr(self, name))
        probe._firsts = list(self._firsts)
        probe.feed(text, self.line + 1, partial=True)
        return probe.in_data

    def resolve(self, name: str) -> str:
        name = name.lower()
        return self._alias.get(name, name)

    @property
    def acronyms(self) -> list[str]:
        """Lower-case names in the order of declaration, which is how their values are numbered."""
        return [name for name, kind in self.kinds.items() if kind == "acr"]

    @contextmanager
    def all_or_nothing(self, names: Iterable[str]) -> Iterator[None]:
        """If the block fails, forget what it stored into ``names``."""
        names = [self.resolve(name) for name in names]
        defined, labels = set(self.defined), dict(self.labels)
        domains, types = dict(self.domains), dict(self.loaded_types)
        data = {name: None if self.data[name] is None else dict(self.data[name]) for name in names if name in self.data}
        try:
            yield
        except Exception:
            self.defined, self.labels, self.domains, self.loaded_types = defined, labels, domains, types
            self._ranks = {}
            for name in names:
                self.data.pop(name, None)
            self.data.update(data)
            raise

    def _places(self) -> dict[str, int]:
        if len(self._ranks) != len(self.labels):  # labels only join at the end
            self._ranks = ranking(self.labels.values())
        return self._ranks

    def is_defined(self, name: str) -> bool:
        return self.resolve(name) in self.defined

    def mark_loaded(self, name: str) -> None:
        """Note a load that is not carried out: its result is unknown."""
        name = self.resolve(name)
        self.loaded.add(name)
        self._unsure = True
        self.store(name, None)

    def equation_defaults(self, name: str) -> dict[Key, dict[str, float]]:
        """Declaration values behind a replacing equation load, as of this directive."""
        return {key: attrs.copy() for key, attrs in self._equation_data.get(name, {}).items()}

    def clear(self, name: str) -> None:
        self._equation_data.pop(name, None)
        self.store(name, {}, replace=True)

    def store(self, name: str, records: Optional[Mapping[Key, Any]], replace: bool = False,
              *, reduce_domain: bool = True) -> None:
        """Add records to a symbol's compile-time content, or replace it."""
        name = self.resolve(name)
        self.defined.add(name)
        old = {} if replace else self.data.get(name, {})
        if records is None or old is None:
            self.data[name] = None
            return
        spelling = {label: self.labels.setdefault(fold_label(label), label) for label in dict.fromkeys(chain.from_iterable(records))}
        for key, value in records.items():
            key = tuple(map(spelling.__getitem__, key))
            if value == 0.0 and not is_eps(value):  # erases, as in the runtime
                old.pop(key, None)
            elif value != "" or key not in old:  # an element without text keeps the old text
                old[key] = value
        if name in self.singletons and len(old) > 1:  # the runtime refuses this, or does the same
            first = first_key(old, self.labels)
            old = {first: old[first]}
        if replace and reduce_domain and self.kinds.get(name) == "set" and name not in self.singletons and self.data.get(name):
            gone = set(self.data[name] or ()) - old.keys()
            if gone:
                self._reduce_domains({name: gone})
        self.data[name] = old

    def _reduce_domains(self, removed: dict[str, set[Key]]) -> None:
        while removed:
            more = {}
            for name, domain in self.domains.items():
                for records in (self.data.get(name), self._equation_data.get(name)):
                    if records:
                        gone = removed_records(domain, records, removed, self.resolve, self.dimension)
                        for key in gone:
                            del records[key]
                        if gone and self.kinds.get(name) == "set":
                            more[name] = gone
            removed = more

    def content(self, name: str) -> Optional[Records]:
        """Compile-time records, or None when they cannot be known here."""
        name = self.resolve(name)
        loaded = self.data.get(name, {})
        if loaded is None or name not in self._equation_data:
            return loaded
        records = dict(loaded)
        lo, up = equation_bounds(self.types.get(name) or self.loaded_types.get(name, "e"))
        defaults = {"lo": lo, "up": up, "scale": 1.0}
        for key, attrs in self._equation_data[name].items():
            if key in loaded:  # Compile-time loads supply all five attributes, even defaults.
                continue
            # Like Field.is_base, omit default values but keep EPS.
            values = {a: v for a, v in attrs.items() if v != defaults.get(a, 0.0) or is_eps(v)}
            if values:
                records[key] = (values.get("l", 0.0), values.get("m", 0.0), values.get("lo", lo),
                                values.get("up", up), values.get("scale", 1.0))
        return records

    def card(self, name: str) -> Optional[int]:
        """Number of compile-time elements of a set, or None when it cannot be known here."""
        content = self.content(name) if self.kinds.get(self.resolve(name)) == "set" else None
        return None if content is None else len(content)

    def has_label(self, label: str) -> Optional[bool]:
        """Whether the program has ``label`` so far; None when that cannot be told here."""
        if fold_label(label) in self.labels:
            return True
        return None if self._unsure else False

    def scalar(self, name: str) -> Optional[float]:
        if self.kinds.get(name) != "par" or self.domains.get(name) or name not in self.data:
            return None
        content = self.data[name]
        return None if content is None or any(content) else content.get((), 0.0)

    def dimension(self, name: str) -> Optional[int]:
        """Number of index positions, or None for a symbol declared without domain or data."""
        name = self.resolve(name)
        if domain := self.domains.get(name):
            return domain_dimension(domain, self._size_and_domain)
        if content := self.data.get(name) or self._equation_data.get(name):
            return len(next(iter(content)))
        return 0 if name in self.scalars else None

    def _size_and_domain(self, name: str) -> tuple[int, list[str]]:
        name = self.resolve(name)
        content = self.data.get(name)
        return len(next(iter(content))) if content else 0, self.domains.get(name, [])

    def symbol(self, name: str, records: bool = True) -> Optional[GdxSymbol]:
        """A set, parameter, variable or equation with its compile-time content; None if not declared."""
        low = name.lower()
        root = self.resolve(low)
        kind = self.kinds.get(root, "")
        if kind not in ("set", "par", "var", "equ"):
            return None
        name = self.spelled[low]
        if low != root:
            return GdxSymbol(name, "alias", 1, alias_of=self.spelled[root])
        found = self.dimension(low)
        dim = found if found is not None else 1 if kind == "set" else 0
        domain = self.domains.get(low, [])
        out = GdxSymbol(name, kind, dim, self.texts.get(low, ""), list(domain) if len(domain) == dim else ["*"] * dim)
        out.open_dim = found is None
        out.subtype = "singleton" if low in self.singletons else (
            self.types.get(low) or self.loaded_types.get(low) or {"var": "free", "equ": "e"}.get(kind, ""))
        if records:
            content = self.content(low)
            if content is None:
                raise OpenGAMSError(f"The content of {name!r} is not known at compile time")
            out.records = dict(arranged(content, self._places()))
        return out

    def names(self) -> list[str]:
        return [self.spelled[n] for n in self.kinds if self.kinds.get(self.resolve(n)) in ("set", "par", "var", "equ")]

    # -- data statements ------------------------------------------------

    def _add_data(self, name: str, raw: str) -> None:
        kind = self.kinds.get(name)
        if kind != self._kind:  # The runtime diagnoses conflicting declarations.
            return
        records = self._parse_data(raw) if kind in ("set", "par", "var", "equ") else {}
        if name in self.implicit_domains:
            self._populate_implicit_domains(name, records)
        # As in the runtime: a set grows unless $onMultiR, a parameter only grows under $onMulti
        replace = self._name_multi == "r" or (kind == "par" and not self._name_multi)
        if kind in ("set", "par"):
            self.store(name, records, replace)
        elif kind == "var" and replace and records == {}:
            self.store(name, {}, replace=True)
        elif kind == "equ" and records is not None:
            self.defined.add(name)
            defaults = self._equation_data.setdefault(name, {})
            if replace:
                defaults.clear()
            for key, attrs in records.items():
                spelled = tuple(self.labels[fold_label(label)] for label in key)
                defaults.setdefault(spelled, {}).update(attrs)
        else:
            self.store(name, None)

    def _populate_implicit_domains(self, name: str, records: Optional[Iterable[Key]]) -> None:
        """Populate sets referenced with '<' in ``name``'s domain from its compile-time records; None: unknown."""
        doms = self.domains.get(name, ())
        offsets: list[int] = []
        offset = 0
        for d in doms:
            offsets.append(offset)
            offset += 1 if d == "*" else (self.dimension(d) or 1)
        by_target: dict[str, dict[Key, str]] = {}
        for pos in self.implicit_domains.get(name, ()):
            if pos >= len(doms):
                continue
            dname = doms[pos]
            if dname == "*" or dname in self._alias or self.kinds.get(dname) != "set":
                continue
            coord = offsets[pos]
            bucket = by_target.setdefault(dname, {})
            for key in records or ():
                if coord < len(key):
                    bucket.setdefault((key[coord],), "")
        for dname, extracted in by_target.items():
            if extracted or records is None:
                self.store(dname, extracted if records is not None else None, replace=self._name_multi == "r")

    def _parse_data(self, raw: str) -> Optional[Records]:
        """The records of a data statement, None if they cannot be known here. All its labels join the program."""
        from opengams.errors import ParseError
        from opengams.lang.parser import (
            Found, _is_scalar_data, _parse_param_data, _parse_set_data, _parse_table_body, _parse_var_data, _table_attributes,
            _undelimited,
        )
        from opengams.lang.preprocessor import EVERY_ROW, DataSwitches

        unknown = "%" in raw  # unresolved %variables%

        def elements(match: re.Match[str]) -> str:
            nonlocal unknown
            if match[1] is None:
                return match[0]
            content = self.content(match[1]) if self.kinds.get(self.resolve(match[1])) == "set" else None
            unknown = unknown or content is None
            keys = in_order(content or {}, self._places())
            quoted = (".".join("'" + label.replace("'", "''") + "'" for label in key) for key in keys)
            nothing = ".".join([f"'{_NOTHING}'"] * (self.dimension(match[1]) or 1))
            return f"({','.join(quoted) or nothing})"

        switches = DataSwitches.of(self.modes, self._first_line, raw)._replace(multi=EVERY_ROW, undf=EVERY_ROW)
        raw = _SET_REFERENCE.sub(elements, raw)
        dim = self.dimension(self._name or "") or 0
        if self._kind == "par" and not dim and not self._table and not _is_scalar_data(raw):
            dim = 1  # "Parameter p / a 1 /"
        levels = self._kind in ("var", "equ")  # its data end with an attribute
        found: Found = []
        try:
            if self._kind == "set" and not self._table:
                raw = _undelimited(raw, dim, switches, "set", 0)
                records: Records = {e.key: e.description for e in _parse_set_data(raw, 0, False, switches, found)}
            elif levels:
                kind = "equation" if self._kind == "equ" else "variable"
                if self._table:
                    cells = _parse_table_body(raw, dim + 1 if dim else dim, 0, False, switches=switches, found=found)
                    found = [entry for entry in found if entry[1] != -1]
                    attrs = _table_attributes(*cells, kind)
                else:
                    attrs = _parse_var_data(raw, 0, switches, kind, False, found)
                if self._kind == "equ":
                    records = {}
                    for key, attr, value, _ in attrs:
                        records.setdefault(key, {})[attr] = value
                else:
                    records = {key: "" for key, _, _, _ in attrs}
            else:
                parse = _parse_table_body if self._table else _parse_param_data
                acronyms = {name: ACRONYM for name in self.acronyms}
                values, eps, _ = parse(raw, dim, 0, False, acronyms, switches, found)
                unknown = unknown or ACRONYM in values.values()
                if self._kind == "set":
                    records = {key: "" if value or key in eps else 0.0 for key, value in values.items()}  # 0 removes
                else:
                    records = {key: EPS if key in eps else value for key, value in values.items()}
        except ParseError:
            unknown = self._unsure = True
        for label in dict.fromkeys(label for label, _ in found):
            if label != _NOTHING:
                self.labels.setdefault(fold_label(label), label)
        return None if unknown else {key: value for key, value in records.items() if _NOTHING not in key}

    # -- scanning -------------------------------------------------------

    def feed(self, line: str, number: int, partial: bool = False) -> None:
        """``number``: of the line in the program; empty lines before it may be left out."""
        end = 0
        self._line_start = True
        if self._state == "table":
            self._end_table(line)
        if self._state in ("data", "table"):
            self._raw += ["\n"] * (number - self.line - 1)
        self.line = number
        for match in _TOKEN.finditer(line if partial else line + "\n"):
            token = match.group()
            if self._state in ("data", "table"):
                self._raw.append(line[end:match.start()])
            end = match.end()
            self._scan(token)
            self._line_start = False

    def _end_table(self, line: str) -> None:
        """End a table before ``line`` or the one above, if a statement starts there; as in the parser."""
        if (above := self._table_word) and line.strip():
            self._table_word = None
            del self._raw[above[0]:]
            self._in_table(";", ";")
            self._in_start(above[1], above[1])
            return
        match = _TABLE_END.match(line)
        if not match or match[1].lower() not in TABLE_ENDS or self.modes.at("delim", self.line + 1) or not "".join(self._raw).strip():
            return
        if not match[2].strip():
            self._table_word = len(self._raw), match[1].lower()
        elif f"{match[1]}{match[2]}".lower().startswith(SUFFIXED) or not begins_cell(match[2], self.acronyms):
            self._in_table(";", ";")

    def _start_data(self, line: int) -> None:
        self._raw, self._first_line, self._bracket, self._table_word = [], line, "", None

    def _begin(self, keyword: str) -> None:
        self._kind = _PREFIXES.get(keyword) or _KINDS[keyword]
        self._keyword = keyword
        self._table = keyword == "table"
        self._first_name = True
        self._state = "alias" if self._kind == "alias" else "prefix" if keyword in _PREFIXES else "name"
        self._alias_names, self._depth = [], 0

    def _scan(self, token: str) -> None:
        getattr(self, f"_in_{self._state}")(token, token.lower())

    def _in_start(self, token: str, low: str) -> None:
        if token in (";", "\n"):
            return
        if low in _KINDS or low in _PREFIXES:
            self._begin(low)
            return
        self._state = "exec"
        self._firsts, self._indices, self._before = [None], [False], ("", "")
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
        elif low == "table" and self._first_name and self._kind in ("set", "var", "equ"):  # "Set Table s(i,j)"
            self._table = True
        elif low in _KINDS or low in _PREFIXES:
            self._begin(low)
        elif _IDENT.match(token):
            if self._table and self.kinds.get(low) in ("set", "var", "equ"):  # "Set s(i,j); Table s(i,j)"
                self._kind = self.kinds[low]
            self._name, self._first_name = low, False
            self._name_multi = self.modes.at("multi", self.line)  # the runtime also reads the switch at the name
            self._after_name = True
            if low not in self.kinds:
                self.kinds[low] = self._kind
                self.spelled[low] = token
            if self._kind == "var" and (low not in self.types or self._keyword in _PREFIXES):
                self.types[low] = {"variable": "free", "variables": "free", "nonnegative": "positive",
                    "nonpositive": "negative"}.get(
                    self._keyword, self._keyword
                )
            elif self._keyword == "singleton":
                self.singletons.add(low)
            elif self._keyword in ("scalar", "scalars"):
                self.scalars.add(low)
            self._depth = self._domain_depth = 0
            self._text = []
            self._state = "text"

    def _in_text(self, token: str, low: str) -> None:
        """After a declared name: optional (domain), which may have [ ] or { }, optional text, optional / data /."""
        if self._after_name and token in ("(", "[", "{") and self._name and self._name not in self.scalars:
            if set(self.domains.get(self._name, ())) <= {"*"}:
                self.domains[self._name] = []
                self.implicit_domains.pop(self._name, None)
                self._in_domain = True
            self._domain_depth = 1
            self._after_name = False
            return
        self._after_name = False
        if self._domain_depth:
            self._domain_depth += (token in ("(", "[", "{")) - (token in (")", "]", "}"))
            self._in_domain = self._in_domain and self._domain_depth > 0
            if self._in_domain and self._name:
                if token == "<" and self.domains.get(self._name):
                    idx = len(self.domains[self._name]) - 1
                    self.implicit_domains.setdefault(self._name, []).append(idx)
                elif token == "*" or _IDENT.match(token):
                    self.domains[self._name].append(low if low != self._name else "*")  # "Set s(s)" occurs
        elif token == "/" and not self._table:
            self._state = "data"
            self._start_data(self.line)
        elif token == ";":
            self._state = "start"
        elif token == "\n":
            self._state = "table" if self._table else "after"
            self._start_data(self.line + 1)
            if self._table and self._name:
                self.defined.add(self._name)
        elif token == ",":
            self._state = "name"
        elif token in ("(", ")"):  # in a text they mean nothing
            self._depth = max(self._depth + (1 if token == "(" else -1), 0)
        elif self._depth == 0:
            self._text.append(token[1:-1] if token[0] in "'\"" else token)
            if self._name:
                self.texts[self._name] = " ".join(self._text)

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
        if token != "/" or self._bracket:  # "[1/3]" is a number
            self._raw.append(token)
            if self._kind != "set":
                if token in ("[", "{"):
                    self._bracket += "]" if token == "[" else "}"
                elif token == "\n":
                    self._bracket = ""
                elif self._bracket.endswith(token):
                    self._bracket = self._bracket[:-1]
            return
        if self._name:
            self._add_data(self._name, "".join(self._raw))
        self._state = "name"

    def _in_table(self, token: str, low: str) -> None:
        if token != ";":
            self._raw.append(token)
            return
        raw = "".join(self._raw)
        self._state = "start"
        if not self.modes.at("delim", self._first_line) and no_table(raw, self.acronyms):
            for match in _TOKEN.finditer(raw + ";"):
                self._scan(match.group())
        elif self._name:
            self._add_data(self._name, raw)

    def _in_alias(self, token: str, low: str) -> None:
        if token in ("(", "[", "{", ")", "]", "}"):
            self._depth = 1 if token in "([{" else 0
        if _IDENT.match(token) or (token == "*" and self._depth):
            if not self._depth:  # the next statement: the ";" may be missing
                self._state = "start"
                self._in_start(token, low)
                return
            self._alias_names.append(low)
            if token != "*":
                self.spelled.setdefault(low, token)
        elif token in ";\n)]}" and self._alias_names:
            known = [
                self.resolve(n)
                for n in self._alias_names
                if self.resolve(n) == "*" or self.resolve(n) in self.kinds
            ]
            root = known[0] if known else self._alias_names[0]
            for name in self._alias_names:
                if name != root and name != "*":
                    self._alias[name] = root
                    self.kinds.setdefault(name, "set")
            self._alias_names = []
        if token == ";":
            self._state = "start"

    def _in_exec(self, token: str, low: str) -> None:
        firsts, before = self._firsts, self._before
        if token != "\n":
            self._before = before[1], token
        if self._indices[-1] and before[1] in ("(", "[", "{", ",") and token[0] in "'\"0123456789":
            label = token
            if token[0] in "'\"":
                label = token[1:-1].replace(token[0] * 2, token[0]).rstrip()
            self.labels.setdefault(fold_label(label), label)
        if token in "([{":
            firsts.append(None)
            self._indices.append(self._takes_indices(*before))
        elif token in ")]}":
            if len(firsts) > 1:
                firsts.pop()
                self._indices.pop()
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
            if low in ("then", "do", "else", "endif", "endloop", "endwhile", "endfor"):
                firsts[-1] = None
                return
            if self._keyword in ("execute_load", "execute_loaddc", "option", "options"):
                if firsts[-1] is not None or self._keyword.startswith("execute"):
                    self._assign(low)
            if firsts[-1] is None:
                firsts[-1] = low
        elif token in ("=", "..") and firsts[-1] is not None:
            self._assign(firsts[-1])
        elif low[0] == "=" and low[1:2] in EQU_TYPES.values() and firsts[0] is not None:
            self.types[firsts[0]] = low[1]

    def _takes_indices(self, dot: str, name: str) -> bool:
        """Whether the "(" after these two tokens opens the indices of a symbol, whose quoted ones are labels."""
        from opengams.lang.parser import UNINDEXED_ATTRS

        name = name.lower()
        if dot == ".":
            return _IDENT.match(name) is not None and name not in UNINDEXED_ATTRS
        return self.kinds.get(self.resolve(name), "mod") not in ("mod", "fil", "acr")  # not declared: a function

    def _assign(self, name: str) -> None:
        name = self.resolve(name)
        if name in self.kinds:
            self.defined.add(name)
