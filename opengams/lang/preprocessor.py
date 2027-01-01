"""GAMS compile-time preprocessor.

Expands includes, compile-time variables, macros and conditionals into plain GAMS source. GDX
loads and embedded code are carried out here, because later directives depend on them; their
records reach the runtime as ``CompileLoad`` entries. A dry run only lists such steps.
Semantics follow the public GAMS documentation, chapter "Dollar Control Options":

- a directive is ``$name`` in column 1 or ``$$name`` anywhere. As an extension, an indented
  ``$name`` also counts when ``name`` is a known directive that is not followed by ``(``, so
  continuation lines such as ``   $sum(i, x(i))`` or ``   $ flag(i)`` stay GAMS code;
- ``%name%`` is substituted once per line (no re-substitution) before the line is interpreted,
  looking up local, then scoped, then global variables; an undefined name is left as is;
- branches that are not taken are skipped without substitution.
"""

from __future__ import annotations

import functools
import logging
import os
import random
import re
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import (
    TYPE_CHECKING, Any, Callable, Collection, Container, Iterator, Mapping, NamedTuple, NoReturn, Optional, Union,
)

from opengams.errors import LexError, NotSupportedError, OpenGAMSError, SourceOrigin, naming
from opengams.gdx.binary import write_gdx
from opengams.gdx.connect import run_block
from opengams.gdx.exchange import (
    DataFile, LoadItem, Members, checked, default_extension, domain_entries, domains_first, fill, in_domain, one_element, open_data, select,
    wants_compression,
)
from opengams.gdx.model import EPS, GdxSymbol, Key, fold_label, is_eps
from opengams.lang.ctexpr import CTExpr, CTExprError, format_number
from opengams.lang.embedded import EmbeddedPython, PythonGlobals
from opengams.lang.external import call_option_notice, call_options, ignore_case, option_name, read_source, run_command, scratch_dir
from opengams.lang.symbols import APOSTROPHE, SymbolScanner

if TYPE_CHECKING:
    from opengams.lang.dimensions import Dimensions

logger = logging.getLogger(__name__)

GAMS_RELEASE = "55.2"  # language level reported by %system.gamsrelease%
MAX_LINE = 80_000  # GAMS maximum input line length
MAX_INCLUDE_DEPTH = 40
MAX_JUMPS = 100_000  # $goto jumps, same limit as the runtime's while loops
MAX_MACRO_EDITS = 1_000  # per line, catches recursive macros

# $on<name>/$off<name> switches that are recorded in PreprocessedSource.modes.
MODES = frozenset(
    "checkerrorlevel delim digit dollar dotl dotscale ecimplicitload embedded empty end eolcom eps "
    "epstozero externalinput externaloutput filtered global idcprotect implicitassign include inline "
    "listing local log macro margin multi multir order recurse strictsingleton suffixalgebravars suffixdlvars "
    "symlist symxref troll uellist uelxref undf uni upper verbatim warning".split()
)
_DEFAULT_ON = frozenset(
    "ecimplicitload empty filtered idcprotect include listing local log macro order "
    "strictsingleton suffixalgebravars symlist".split()
)
_LOADS = frozenset("load loaddc loaddcm loaddcr loadm loadr".split())
# Documented directives without support: named so that their indented form is reported, too.
_UNSUPPORTED = frozenset(
    "calltool clearerror clearerrors compress decompress dollar "
    "encrypt escape expose gdxloadall gdxunload hiddencall hiddencalltool hide "
    "kill loadfiltered loadfilteredm loadfilteredr loadidx maxcol mincol offexpand "
    "offnestcom onexpand onnestcom phantom prefixpath "
    "protect purge save scratchfilename setcomps setnames "
    "slice splitoption sysinclude terminate use205 use225 "
    "version xsave".split()
)
# GAMS call options that are empty unless given; any other unset %gams.x% is an error.
_EMPTY_GAMS_OPTIONS = frozenset(
    "docfile gdx restart save user1 user2 user3 user4 user5 lp mip rmip nlp dnlp cns mcp qcp miqcp "
    "rmiqcp minlp rminlp mpec rmpec emp".split()
)



def _numbered(names: str, first: int = 1) -> dict[str, int]:
    return {name: n for n, name in enumerate(names.split(), first)}


# %modelStat.optimal% and the like, from the chapter "Model and Solve Statements"
_CONSTANTS = {
    "modelstat": _numbered(
        "optimal locallyoptimal unbounded infeasible locallyinfeasible intermediateinfeasible feasiblesolution "
        "integersolution intermediatenoninteger integerinfeasible licensingproblem errorunknown errornosolution "
        "nosolutionreturned solvedunique solved solvedsingular unboundednosolution infeasiblenosolution"),
    "solvestat": _numbered(
        "normalcompletion iterationinterrupt resourceinterrupt terminatedbysolver evaluationinterrupt "
        "capabilityproblems licensingproblems userinterrupt setupfailure solverfailure internalsolverfailure "
        "solveprocessingskipped systemfailure"),
    "handlestatus": _numbered("unknown running ready failure", 0),
    "solprint": _numbered("off on silent", 0) | _numbered("summary report quiet", 0),
    "solveopt": _numbered("replace merge clear", 0),
    # "threads" is an extension: GAMS only documents asyncThreads
    "solvelink": _numbered("chainscript callscript callmodule asyncgrid asyncsimulate loadlibrary "
                           "asyncthreads threadssimulate", 0) | {"threads": 6},
}
# Conditions of $if that $ifE understands, too
_PREDICATES = frozenset(
    "acrtype declared defined dexist dimension equtype errorfree exist filtype gamsversion mactype modtype partype set "
    "setenv setglobal setlocal settype solver uelexist vartype".split()
)

_DIRECTIVE = re.compile(r"([ \t]*)(\$\$?)([ \t]*)([A-Za-z]\w*)((?:\.\w+)*)")
_VARIABLE = re.compile(r"%(?:([0-9]+)|(\*)|([A-Za-z_]\w*(?:\.\w+)?)%)")
def _env_name(name: str) -> str:
    """On Windows an environment variable has one name, whatever its case."""
    return name.upper() if os.name == "nt" else name


_UNRESOLVED_ENV = re.compile(r"%sysenv\.(\w+)%", re.IGNORECASE)
_CODE_TOKEN = re.compile(r"""'[^']*'|"[^"]*"|[A-Za-z_]\w*|\d[\w.]*|.""", re.DOTALL)
_BODY_TOKEN = re.compile(r"""(&&|&)?([A-Za-z_]\w*)|&&?|'[^']*'|"[^"]*"|\d[\w.]*|.""", re.DOTALL)
_CODE_BLOCK = re.compile(r"\b(?:continue)?embeddedcode([sv]?)(?:\.\w+)?\b[^;'\"]*:", re.IGNORECASE)
_CODE_BLOCK_END = re.compile(r"\s*(end|pause)embeddedcode[sv]?(?:\.\w+)?(?=[\s;]|\Z)([^;]*)", re.IGNORECASE)
_BLOCK_START = re.compile(r"on(text|echo|embeddedcode|put)[sv]?\Z")
_BRANCH = re.compile(r"(?:elseif[ie]?|else|endif)\Z")
_LOAD_ITEM = re.compile(
    r"([A-Za-z_]\w*)(?:\(([^()]*)\))?(?:\.(\w+))?(?:\s*(<=|<|=)\s*(\*|[A-Za-z_]\w*)(?:\.(\w+))?)?(?=[\s,]|\Z)"
)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


class SourceMap:
    """Maps 1-based lines of the preprocessed text to where they came from."""

    def __init__(self) -> None:
        self.origins: list[SourceOrigin] = []

    def origin(self, line: int) -> Optional[SourceOrigin]:
        if line < 1 or not self.origins:
            return None
        return self.origins[min(line, len(self.origins)) - 1]


EVERY_ROW: Container[int] = range(1 << 60)
NO_ROW: Container[int] = range(0)


class ModeLog:
    """State of the $on/$off switches at every preprocessed line (True, False, or 'r' for $onMultiR)."""

    def __init__(self) -> None:
        self.events: list[tuple[int, str, Union[bool, str]]] = []
        self._read = 0  # events that _by_name knows
        self._by_name: dict[str, tuple[list[int], list[Union[bool, str]]]] = {}

    def _changes(self, name: str) -> tuple[list[int], list[Union[bool, str]]]:
        """Lines from which on a switch has a new state, and these states."""
        for event_line, event_name, value in self.events[self._read:]:
            lines, values = self._by_name.setdefault(event_name, ([], []))
            lines.append(event_line)
            values.append(value)
        self._read = len(self.events)
        return self._by_name.get(name, ([], []))

    def at(self, name: str, line: int) -> Union[bool, str]:
        lines, values = self._changes(name)
        n = bisect_right(lines, line)
        return values[n - 1] if n else name in _DEFAULT_ON

    def within(self, name: str, first: int, rows: int) -> Container[int]:
        """The rows, counted from 0, of ``rows`` lines from ``first`` on where a switch is on. False if there are none."""
        lines, values = self._changes(name)
        start, end = bisect_right(lines, first), bisect_right(lines, first + rows - 1)
        state = values[start - 1] if start else name in _DEFAULT_ON
        if start == end:
            return EVERY_ROW if state else NO_ROW
        out: set[int] = set()
        row = 0
        for line, value in [*zip(lines[start:end], values[start:end]), (first + rows, False)]:
            if state:
                out.update(range(row, line - first))
            row, state = line - first, value
        return frozenset(out)


class DataSwitches(NamedTuple):
    """Rows of a data statement, counted from 0, under the switches that change how data are read.

    A value goes by the switch at its own row, which may change inside the statement and by an include file.
    """

    embedded: Container[int] = NO_ROW
    delim: Container[int] = NO_ROW
    eps: Container[int] = NO_ROW  # zeros are EPS
    multi: Container[int] = NO_ROW  # $onMulti[R]: a later value replaces an earlier one
    undf: Container[int] = NO_ROW  # UNDF may be entered
    digit: Container[int] = NO_ROW  # UG_GamsCall: digit defaults to off

    @classmethod
    def of(cls, modes: ModeLog, first_line: int, raw: str) -> DataSwitches:
        """For the data ``raw`` that start in ``first_line`` of the program."""
        rows = raw.count("\n") + 1
        return cls(*[modes.within(name, first_line, rows) for name in cls._fields])


@dataclass
class CompileLoad:
    """Records that a $load or embedded code gave the declared symbol ``name``."""

    name: str
    symbol: GdxSymbol
    replace: bool
    line: int  # after which it stands
    clear: bool = False
    equation_defaults: Optional[dict[Key, dict[str, float]]] = None
    # For $loadR without $onMultiR, what the same statement loads: no other symbol may lose records
    keeps: Optional[frozenset[str]] = None


@dataclass
class CodeBlock:
    """An execution-time embeddedCode ... endEmbeddedCode block in the preprocessed text."""

    language: str  # empty for continueEmbeddedCode
    args: str
    body: str
    last_line: int
    end_col: int  # 0-based column in the last line where GAMS code goes on
    pause: bool
    outputs: list[LoadItem]


@dataclass
class CompileAction:
    """A compile-time side effect, in source order; ``line`` is the preprocessed line it precedes."""

    kind: str  # gdxin, gdxout, load*, unload, call, embeddedcode
    text: str
    line: int
    origin: SourceOrigin
    items: list[LoadItem] = field(default_factory=list)
    body: Optional[str] = None  # embedded code
    done: bool = False  # False only in a dry run
    returncode: Optional[int] = None


@dataclass
class PreprocessedSource:
    text: str
    title: str
    eolcom: Optional[str]
    lines: list[str]
    source_map: SourceMap = field(default_factory=SourceMap)
    modes: ModeLog = field(default_factory=ModeLog)
    actions: list[CompileAction] = field(default_factory=list)
    # Decisions that depend on pending actions and were made without their result.
    assumptions: list[tuple[SourceOrigin, str]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    env: dict[str, Optional[str]] = field(default_factory=dict)
    libraries: dict[str, str] = field(default_factory=dict)  # $funcLibIn: internal -> external name
    global_vars: dict[str, str] = field(default_factory=dict)
    values_read: dict[str, list[str]] = field(default_factory=dict)  # of each %variable%, without repetitions in a row
    loads: list[CompileLoad] = field(default_factory=list)
    code_blocks: dict[int, CodeBlock] = field(default_factory=dict)  # by first line
    put_blocks: dict[int, list[str]] = field(default_factory=dict)  # $onPut[S|V] lines by first line
    python: PythonGlobals = field(default_factory=PythonGlobals, repr=False, compare=False)  # what embedded code defined
    aborted_no_error: bool = False  # $abort.noError stops compilation cleanly without execution
    labels: Callable[[], dict[str, str]] = dict  # the unique elements of the program, see SymbolScanner
    names: Callable[[], dict[str, str]] = dict  # the same for declared symbols

    @property
    def pending(self) -> list[CompileAction]:
        return [a for a in self.actions if not a.done]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass
class _Macro:
    params: Optional[list[str]]
    body: str


@dataclass
class _If:
    tag: str
    line: int
    active: bool  # current branch is processed
    taken: bool  # a branch was already processed, or the whole block is skipped
    has_else: bool = False


@dataclass
class _Frame:
    """One open source file with its own variables and conditional blocks."""

    path: Optional[str]
    name: Optional[str]
    lines: list[str]
    chain: tuple[tuple[Optional[str], int], ...] = ()
    args: Optional[list[str]] = None  # None for the main file, where %1 is left alone
    pos: int = 0  # 0-based index of the next line
    line: int = 0  # 1-based line being processed
    local: dict[str, str] = field(default_factory=dict)
    scoped: dict[str, str] = field(default_factory=dict)
    ifs: list[_If] = field(default_factory=list)
    skip_next: bool = False
    labels: Optional[list[tuple[int, str, list[int]]]] = None  # see Preprocessor._labels


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] in "'\"" and text[-1] == text[0]:
        return text[1:-1]
    return text


def _take_word(text: str) -> tuple[str, str]:
    """Split off the first word, which may be quoted; quotes are removed."""
    text = text.lstrip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        if end > 0:
            return text[1:end], text[end + 1:]
    parts = text.split(None, 1)
    return (parts[0], parts[1] if len(parts) > 1 else "") if parts else ("", "")


# ---------------------------------------------------------------------------
# Preprocessor
# ---------------------------------------------------------------------------


class Preprocessor:
    def __init__(
        self,
        base_dir: Optional[str] = None,
        allow_file_io: bool = True,
        allow_exec: bool = False,
        dry_run: bool = False,
        gams_args: Optional[Mapping[str, str]] = None,
        env: Optional[Mapping[str, str]] = None,
        applied: Optional[Collection[str]] = None,
    ) -> None:
        self.work_dir = os.path.abspath(base_dir or os.getcwd())
        self.allow_file_io = allow_file_io
        self.allow_exec = allow_exec
        self.dry_run = dry_run
        self.env: dict[str, Optional[str]] = {_env_name(k): v for k, v in (env or {}).items()}  # None marks a dropped variable
        given = call_options(gams_args)
        self.gams_args = {k: str(v) for k, v in given.items() if not k.startswith("--")}
        self.double_dash = {k[2:]: str(v) for k, v in given.items() if k.startswith("--")}

        self._dd_pending: set[str] = set()
        self._dd_read: set[str] = set()
        self.global_vars: dict[str, str] = {}
        self.macros: dict[str, _Macro] = {}
        self.random = random.Random(3141)  # as at run time; the generator differs from that of GAMS
        self.modes: dict[str, Any] = {}
        self.eolcom: Optional[str] = None  # active marker
        self.eolcom_marker = "!!"
        self.inline_markers = ("/*", "*/")
        self.comment = "*"  # starts a comment line in column 1
        self.inline_open: Optional[int] = None  # line where an unclosed inline comment started
        self.frames: list[_Frame] = []
        self.out: list[str] = []
        self.result = PreprocessedSource("", "", None, self.out, env=self.env, global_vars=self.global_vars)
        if self.gams_args.get("digit", "").lower() == "on":
            self._switch("digit", True)
        for key, value in self.gams_args.items():
            if (text := call_option_notice(key, value, applied)) is not None:
                self.result.log.append(text)
                logger.warning("%s", text)
        self._scanner = SymbolScanner(self.result.modes)
        self._unscanned: list[tuple[str, int]] = []  # code and its line in the output
        self.virtual_files: dict[str, str] = {}
        self.gdx_open = {"gdxin": False, "gdxout": False}
        self.gdx_in: Optional[DataFile] = None
        self.gdx_out: Optional[tuple[str, list[GdxSymbol]]] = None
        self.errorlevel = 0
        self.jumps = 0

    def run(self, source: str, filename: Optional[str] = None) -> PreprocessedSource:
        path = os.path.abspath(os.path.join(self.work_dir, filename)) if filename else None
        self.frames.append(_Frame(path, filename, self._split(source), scoped=dict(self.double_dash)))
        try:
            self._run_frame()
            if self._dd_pending:
                self.result.log.append("$setDDList.Cont without a following $setDDList has no effect")
            self._close_gdx("gdxout")
        except RecursionError:
            self._fail("Input is too deeply nested")
        finally:
            self._close_gdx("gdxin")
        self.frames.pop()
        self.result.labels = lambda: self.symbols.labels
        self.result.names = lambda: self.symbols.spelled
        self.result.text = "\n".join(self.out)
        self.result.eolcom = self.eolcom
        return self.result

    # ------------------------------------------------------------------
    # Files and lines
    # ------------------------------------------------------------------

    @staticmethod
    def _split(source: str) -> list[str]:
        return source.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    @property
    def frame(self) -> _Frame:
        return self.frames[-1]

    def _origin(self, line: Optional[int] = None) -> SourceOrigin:
        frame = self.frame
        return SourceOrigin(frame.name, frame.line if line is None else line, frame.chain)

    def _fail(self, message: str, line: Optional[int] = None, col: int = 1) -> NoReturn:
        raise LexError(message, 1, col).locate(self._origin(line))

    def _run_frame(self) -> None:
        frame = self.frame
        if any("\0" in line for line in frame.lines):
            self._fail("Source contains NUL characters: a file in UTF-16, perhaps? Save it as UTF-8", 1)
        while frame.pos < len(frame.lines):
            text = self._next_line()
            if frame.skip_next:
                frame.skip_next = False
                self._emit("")
            elif frame.ifs and not frame.ifs[-1].active:
                self._skip_line(text)
            else:
                self._line(text)
        if self.inline_open is not None:
            self._fail(f"Unclosed inline comment {self.inline_markers[0]!r}", self.inline_open)
        if frame.ifs:
            tag = f".{frame.ifs[-1].tag}" if frame.ifs[-1].tag else ""
            self._fail(f"$ifthen{tag} without matching $endif{tag}", frame.ifs[-1].line)

    def _next_line(self) -> str:
        frame = self.frame
        text = frame.lines[frame.pos]
        frame.pos += 1
        frame.line = frame.pos
        return text

    def _emit(self, text: str, is_gams: bool = True) -> None:
        self.out.append(text)
        self.result.source_map.origins.append(self._origin())
        if text and is_gams:
            self._unscanned.append((text, len(self.out)))

    @property
    def symbols(self) -> SymbolScanner:
        """What the code emitted so far declares; scanned only when something asks."""
        for text, line in self._unscanned:
            self._scanner.feed(text, line)
        self._unscanned.clear()
        return self._scanner

    def _read_block(self, end: str, tag: str, what: str) -> tuple[list[str], str]:
        """Collect raw lines up to ``$end[.tag]``; return them and the rest of the closing line."""
        frame = self.frame
        start = frame.line
        wanted = f".{tag}" if tag else ""
        lines: list[str] = []
        while frame.pos < len(frame.lines):
            text = self._next_line()
            self._emit("")
            match = _DIRECTIVE.match(text)
            if match and match[4].lower() == end and match[5].lower() == wanted:
                return lines, text[match.end():]
            lines.append(text)
        self._fail(f"{what} without matching ${end}{wanted}", start)

    def _skip_line(self, text: str) -> None:
        """Look only for the directives that can end the skipped branch."""
        self._emit("")
        match = None if self._is_comment(text) else _DIRECTIVE.match(text)
        if not match:
            return
        name, tag = match[4].lower(), match[5][1:].lower()
        if name == "ontext":
            self._read_block("offtext", "", "$ontext")
        elif name in ("onput", "onputs", "onputv"):
            self._read_block("offput", tag, f"${name}")
        elif re.fullmatch(r"ifthen[ie]?", name):
            self.frame.ifs.append(_If(tag, self.frame.line, active=False, taken=True))
        elif _BRANCH.match(name):
            self._branch(name, tag, text, match.end(), raw=True)

    def _is_comment(self, text: str) -> bool:
        return text[:1].lower() == self.comment

    def _line(self, text: str) -> None:
        """Process one line of an active branch."""
        if self.inline_open is None and self._is_comment(text):
            self._emit("")
            return
        match = _DIRECTIVE.match(text) if self.inline_open is None else None
        if match and match[4].lower() == "ontext":
            self._emit("")
            self._read_block("offtext", "", "$ontext")
        elif match and _BRANCH.match(match[4].lower()):
            self._emit("")
            self._branch(match[4].lower(), match[5][1:].lower(), text, match.end(), raw=True)
        else:
            open_before = self.inline_open is not None
            text = self._substitute(self._strip_comments(text))
            if not open_before and self._is_comment(text):  # "%off%$include x.gms", where off is "*"
                self.inline_open = None
                self._emit("")
            else:
                self._statement(text)

    def _statement(self, text: str, governed: bool = False) -> None:
        """Run the directive in ``text`` or emit it as GAMS code.

        ``governed`` text follows a condition or directive on the same line: GAMS treats its
        first non-blank character as column 1. Code keeps its original column.
        """
        start = len(text) - len(text.lstrip()) if governed else 0
        if governed and self._is_comment(text[start:]):
            self._emit("")
            return
        match = self._directive(text, start, at_start=governed or not text[:1].isspace())
        if match is None:
            block = _CODE_BLOCK.search(text)
            if block:
                self._pass_code(text, verbatim=block[1].lower() == "v")
            else:
                self._emit(self._expand_macros(text))
            return
        name, tag, end = match
        handler = getattr(self, f"_do_{name}", None)
        if handler is not None:
            handler(name, tag, text, end)
        elif name in _LOADS:
            self._load(name, tag, text, end)
        elif _BRANCH.match(name):  # reached through %variable% substitution or after "$if ..."
            self._emit("")
            self._branch(name, tag, text, end, raw=False)
        else:
            self._mode(name, tag, text, end)

    def _pass_code(self, text: str, verbatim: bool) -> None:
        """Pass an execution-time embeddedCode block through: its lines are not GAMS."""
        frame = self.frame
        start = frame.line
        header = _CODE_BLOCK.search(text)
        assert header is not None
        language, _, args = header[0].partition(" ")[2].rstrip(": \t").strip().partition(" ")
        self._emit(text)
        first = len(self.out)
        while frame.pos < len(frame.lines):
            text = self._next_line()
            if _CODE_BLOCK_END.match(text):
                text = self._substitute(text)
                end = _CODE_BLOCK_END.match(text)
                assert end is not None
                outputs = self._load_items(end[2].strip(), f"{end[1]}EmbeddedCode")
                self.result.code_blocks[first] = CodeBlock(
                    language, args, "\n".join(self.out[first:]), len(self.out) + 1, end.end(),
                    end[1].lower() == "pause", outputs,
                )
                # What the symbol scanner should see: outputs count as assigned
                self._unscanned.append(("".join(f"; {item.target} = 0" for item in outputs) + ";", len(self.out) + 1))
                self._emit(text, is_gams=False)
                return
            self._emit(text if verbatim else self._substitute(text), is_gams=False)
        self._fail("embeddedCode without matching endEmbeddedCode", start)

    def _govern(self, text: str, start: int) -> None:
        """Process ``text[start:]`` as an input line of its own, keeping its column."""
        if text[start:].strip():
            self._statement(" " * start + text[start:], governed=True)

    def _directive(self, text: str, start: int, at_start: bool) -> Optional[tuple[str, str, int]]:
        match = _DIRECTIVE.match(text, start)
        if not match:
            return None
        indent, dollars, gap, name, tag = match.groups()
        name = name.lower()
        known = self._is_known(name)
        if dollars == "$" and not at_start:
            if not known or gap or text[match.end():match.end() + 1] == "(":
                return None
        if not known or name in _UNSUPPORTED:
            self._fail(f"Unsupported GAMS directive '${name}{tag.lower()}'", col=start + len(indent) + 1)
        return name, tag[1:].lower(), match.end()

    def _is_known(self, name: str) -> bool:
        return (
            hasattr(self, f"_do_{name}")
            or name in _LOADS
            or name in _UNSUPPORTED
            or _BRANCH.match(name) is not None
            or (name.startswith("on") and name[2:] in MODES)
            or (name.startswith("off") and name[3:] in MODES)
        )

    def _finish(self, text: str, end: int) -> None:
        """Handle what follows a complete directive: nothing, or further directives."""
        rest = text[end:].strip()
        if not rest or rest == ";":
            self._emit("")
        elif rest.startswith("$"):
            self._govern(text, end)
        elif self._is_known(re.split(r"\W", rest, maxsplit=1)[0].lower()):  # "$onsymxref onsymlist"
            self._statement("$" + rest)
        else:
            self._fail(f"Unexpected text after directive: {rest!r}")

    def _no_tag(self, name: str, tag: str) -> None:
        if tag:
            self._fail(f"Unsupported GAMS directive '${name}.{tag}'")

    def _strip_comments(self, text: str) -> str:
        """Blank out inline comments and cut end-of-line comments, outside quoted text."""
        opener, closer = self.inline_markers
        inline = bool(self.modes.get("inline"))
        eol = self.eolcom
        if self.inline_open is None and not (inline and opener in text) and not (eol and eol in text):
            return text
        out: list[str] = []
        quote: Optional[str] = None
        i = 0
        while i < len(text):
            ch = text[i]
            if self.inline_open is not None:
                end = text.find(closer, i)
                stop = len(text) if end < 0 else end + len(closer)
                out.append(" " * (stop - i))
                i = stop
                if end >= 0:
                    self.inline_open = None
                continue
            if quote:
                quote = None if ch == quote else quote
            elif ch in "'\"" and text.find(ch, i + 1) > 0 and not APOSTROPHE.match(text, i):  # a lone apostrophe quotes nothing
                quote = ch
            elif eol and text.startswith(eol, i):
                break
            elif inline and text.startswith(opener, i):
                self.inline_open = self.frame.line
                out.append(" " * len(opener))
                i += len(opener)
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    # ------------------------------------------------------------------
    # Compile-time variables
    # ------------------------------------------------------------------

    def _substitute(self, text: str) -> str:
        if "%" not in text:
            return text
        size = len(text)

        def replace(match: re.Match[str]) -> str:
            nonlocal size
            value = self._variable(match)
            if value is None:
                return match[0]
            if "\n" in value or "\r" in value:
                self._fail(f"The value of {match[0]} contains a line break")
            size += len(value) - len(match[0])
            if size > MAX_LINE:
                self._fail(f"Line exceeds {MAX_LINE} characters after %variable% substitution")
            return value

        return _VARIABLE.sub(replace, text)

    def _variable(self, match: re.Match[str]) -> Optional[str]:
        index, star, name = match.groups()
        if name is None:
            args = self.frame.args
            if args is None:
                return None
            if star:
                return " ".join(args)
            if index == "0":
                return self.frame.path or ""
            return args[int(index) - 1] if len(index) < 6 and int(index) <= len(args) else ""
        name = name.lower()
        family, dot, key = name.partition(".")
        if dot:
            if family == "system":
                return self._system_variable(key)
            if family == "gams":
                value = self._gams_option(key)
                return self._note(name, value) if option_name(key) in self.gams_args else value
            if family in _CONSTANTS:
                if key not in _CONSTANTS[family]:
                    self._fail(f"Unknown constant {match[0]}")
                return str(_CONSTANTS[family][key])
            return self._environment(match[3].partition(".")[2]) if family == "sysenv" else None
        value = self._value(name)
        if value is not None:
            return value
        # what the Windows interface of a model sets; "gams model.gms" in a command runs OpenGAMS
        return "gams" if name == "gamsexe" and self.allow_exec else None

    def _value(self, name: str) -> Optional[str]:
        """What ``name`` stands for here, noted in ``values_read``."""
        if name in self.frame.local:  # of this file only, so the variable that others see keeps its value
            return self.frame.local[name]
        scope = self._scope_of(name)
        if scope is self.frames[0].scoped and name in self.double_dash:
            self._dd_read.add(name)
        return self._note(name, (scope or self.global_vars).get(name))

    def _note(self, name: str, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in (read := self.result.values_read.setdefault(name, []))[-1:]:
            read.append(value)
        return value

    def _scope_of(self, name: str) -> Optional[dict[str, str]]:
        """The innermost file whose scoped ($set) variables contain ``name``."""
        return next((f.scoped for f in reversed(self.frames) if name in f.scoped), None)

    def _system_variable(self, key: str) -> str:
        if key == "incline":
            return str(self.frame.line)
        if key == "line":
            return str(len(self.out) + 1)
        if key == "dirsep":
            return os.sep
        if key == "filesys":
            return "MSNT" if os.name == "nt" else "UNIX"
        if key == "nullfile":
            return os.devnull
        if key == "gamsrelease":
            return GAMS_RELEASE
        if key in ("fn", "fp", "fe", "ifile", "incname"):
            frame = self.frame if key == "incname" else self.frames[0]
            path = frame.path or ""
            self._require_file_io(f"%system.{key}%")
            head, tail = os.path.split(path)
            root, ext = os.path.splitext(tail)
            return {"fn": root, "fe": ext, "fp": os.path.join(head, "") if head else ""}.get(key, path)
        self._fail(f"Unsupported system variable %system.{key}%")

    def _gams_option(self, key: str) -> str:
        key = option_name(key)
        if key in self.gams_args:
            value = self.gams_args[key]
            is_dir = key in ("scrdir", "wdir", "optdir")
            return os.path.join(self.work_dir, value, "") if is_dir else value
        if key in _EMPTY_GAMS_OPTIONS:
            return ""
        if key in ("scrdir", "wdir", "optdir"):
            self._require_file_io(f"%gams.{key}%")
            return os.path.join(scratch_dir() if key == "scrdir" else self.work_dir, "")
        self._fail(f"GAMS option %gams.{key}% is not set (pass it with --gams-arg {key}=value)")

    def _environment(self, name: str) -> Optional[str]:
        if _env_name(name) in self.env:
            return self.env[_env_name(name)]
        self._require_file_io(f"%sysenv.{name}%")  # the process environment may hold secrets
        value = os.environ.get(name)
        if value is None:  # like Windows, where MANAGE-WB sets nutcont and reads nutCont
            low = name.lower()
            for variables in (self.env, os.environ):
                found = [variables[key] for key in variables if key.lower() == low]
                if found:
                    return found[-1]  # the one set last
        if value is None and self._mentioned(name):
            self._assume(f"%sysenv.{name}% is set by code that has not been run")
        return value

    def _set(self, target: dict[str, str], text: str, end: int) -> None:
        match = re.compile(r"\s*([A-Za-z_]\w*)(?:\s+|\Z)").match(text, end)
        if not match:
            self._fail("Directive needs a variable name")
        rest = text[match.end():].strip()
        name = match[1].lower()
        if rest[:1] in ("'", '"'):
            word, tail = _take_word(rest)
            tail = tail.strip()
            if not tail or tail.startswith("$"):  # quoted text, maybe followed by directives
                target[name] = word
                self._finish(tail, 0)
                return
        target[name] = rest
        self._emit("")

    def _do_set(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        self._set(self.frame.scoped, text, end)

    def _do_setddlist(self, name: str, tag: str, text: str, end: int) -> None:
        if tag != "cont":
            self._no_tag(name, tag)
        tail = text.find("$", end)
        for word in text[end:tail if tail >= 0 else None].rstrip(" ;").split():
            if not re.fullmatch(r"[A-Za-z_]\w*", word):
                self._fail(f"Invalid $setDDList name {word!r}")
            self._dd_pending.add(word.lower())
        if not tag:
            unused = self.double_dash.keys() - self._dd_read - self._dd_pending
            if unused:
                self._fail("$setDDList: double dash variables not referenced: " + ", ".join("--" + k for k in sorted(unused)))
            self._dd_read.update(self._dd_pending)
            self._dd_pending.clear()
        self._finish(text, tail if tail >= 0 else len(text))

    def _do_setlocal(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        self._set(self.frame.local, text, end)

    def _do_setglobal(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        self._set(self.global_vars, text, end)

    def _do_setenv(self, name: str, tag: str, text: str, end: int) -> None:
        """Set a variable for %sysenv.x% and child processes; the parent environment is left alone."""
        self._no_tag(name, tag)
        key, value = _take_word(text[end:])
        if not key:
            self._fail("$setenv needs a variable name")
        self.env[_env_name(key)] = _unquote(value)
        self._emit("")

    def _drop(self, target: Optional[dict[str, Any]], text: str, end: int) -> None:
        word, rest = _take_word(text[end:])
        if not word:
            self._fail("Directive needs a variable name")
        if target is not None:
            target.pop(word.lower(), None)
        self._finish(rest, 0)

    def _do_drop(self, name: str, tag: str, text: str, end: int) -> None:
        self._drop(self._scope_of(_take_word(text[end:])[0].lower()), text, end)

    def _do_droplocal(self, name: str, tag: str, text: str, end: int) -> None:
        self._drop(self.frame.local, text, end)

    def _do_dropglobal(self, name: str, tag: str, text: str, end: int) -> None:
        self._drop(self.global_vars, text, end)

    def _do_dropenv(self, name: str, tag: str, text: str, end: int) -> None:
        self.env[_env_name(_take_word(text[end:])[0])] = None
        self._drop(None, text, end)

    def _evaluate(self, target: dict[str, str], name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        variable, expression = _take_word(text[end:])
        if not re.fullmatch(r"[A-Za-z_]\w*", variable) or not expression.strip():
            self._fail(f"${name} needs a variable name and an expression")
        expression = expression.strip()
        rest = ""
        quoted = expression.startswith(("'", '"'))
        if quoted:
            expression, rest = _take_word(expression)
        unknown: list[str] = []
        value, pos = self._run_expr(expression, unknown)
        if quoted and expression[pos:].strip():
            self._fail(f"Invalid compile-time expression {expression!r}")
        rest = rest or expression[pos:].strip()
        if unknown:
            self._assume(f"${name} {variable}: {'; '.join(unknown)}")
            target[variable.lower()] = f"({expression[:pos].strip()})"
        else:
            target[variable.lower()] = format_number(value)
        self._finish(rest, 0)

    def _do_eval(self, name: str, tag: str, text: str, end: int) -> None:
        self._evaluate(self.frame.scoped, name, tag, text, end)

    def _do_evallocal(self, name: str, tag: str, text: str, end: int) -> None:
        self._evaluate(self.frame.local, name, tag, text, end)

    def _do_evalglobal(self, name: str, tag: str, text: str, end: int) -> None:
        self._evaluate(self.global_vars, name, tag, text, end)

    def _is_true(self, value: float, text: str) -> bool:
        if value != value:
            self._fail(f"The value of the condition {text.strip()!r} is undefined")
        return value != 0.0

    def _run_expr(self, text: str, unknown: list[str], embedded: bool = False) -> tuple[float, int]:
        """Evaluate the expression ``text`` starts with; return its value and where it ends.

        Values that only a pending action can provide count as 0 and are named in ``unknown``.
        """
        pending = [m for m in _UNRESOLVED_ENV.finditer(text) if self._mentioned(m[1])]
        masked = _UNRESOLVED_ENV.sub(lambda m: "0" * len(m[0]) if self._mentioned(m[1]) else m[0], text)
        parser = CTExpr(masked, self._lookup_into(unknown), embedded, rng=self.random, dollar_eval=not embedded)
        try:
            value = parser.evaluate()
        except CTExprError as exc:
            self._fail(f"Invalid compile-time expression {text.strip()!r}: {exc}")
        unknown.extend(f"{m[0]} is not known" for m in pending if m.start() < parser.pos)
        return value, parser.pos

    def _lookup_into(self, unknown: list[str]) -> Any:
        """Expression lookup that reports values only a pending action could provide."""

        def lookup(name: str, arg: Optional[str]) -> Optional[float]:
            if name == "errorlevel":
                return float(self.errorlevel)
            if name == "card" and arg is not None:
                if self.symbols.resolve(arg) not in self.symbols.kinds:
                    raise CTExprError(f"card({arg}): {arg!r} is not declared")
                count = self.symbols.card(arg)
                if count is not None:
                    return float(count)
                unknown.append(f"card({arg}) is not known at compile time")
                return 0.0
            value = self.symbols.scalar(name)
            if value is None and name in self.symbols.kinds:
                unknown.append(f"the value of {name} is not known at compile time")
                return 0.0
            return value

        return lookup

    # ------------------------------------------------------------------
    # Pending work
    # ------------------------------------------------------------------

    def _mentioned(self, word: str) -> bool:
        """Whether a pending $call or embedded code block refers to ``word``."""
        low = word.lower()
        return any(
            low in (action.body or action.text).lower()
            for action in self.result.actions
            if not action.done and action.kind in ("call", "embeddedcode")
        )

    def _assume(self, message: str) -> None:
        """Note a decision that depends on a pending action; without one it is an error."""
        if not self.result.pending:
            self._fail(message)
        self.result.assumptions.append((self._origin(), message))

    def _inert(self) -> bool:
        """No external effects in a dry run, or once this source already needs unsupported steps."""
        return self.dry_run or bool(self.result.pending)

    def _record(self, kind: str, text: str, **extra: Any) -> CompileAction:
        action = CompileAction(kind, text, len(self.out) + 1, self._origin(), **extra)
        self.result.actions.append(action)
        return action

    # ------------------------------------------------------------------
    # Conditionals
    # ------------------------------------------------------------------

    def _condition(self, text: str, variant: str) -> tuple[bool, str]:
        """Evaluate ``[not] condition`` at the start of ``text``; return (result, rest of line).

        A condition whose value depends on pending work counts as false, also under ``not``.
        """
        match = re.match(r"\s*not(?=[\s(\"'%])\s*", text, re.IGNORECASE)
        body = text[match.end():] if match else text.lstrip()
        unknown: list[str] = []
        predicate = re.match(r"([A-Za-z]+)(?=\s+[\w'\"%\\/.]|\s*\Z)", body) if variant == "e" else None
        if predicate and predicate[1].lower() in _PREDICATES:
            result, rest = self._predicate(predicate[1].lower(), body[predicate.end():], unknown)
        elif variant == "e" and (quoted := re.match(r"(['\"])(.*?)\1(?!\s*(?:=|<|>|!))", body)):  # $ifE '%n%=1' ...
            value, pos = self._run_expr(quoted[2], unknown, embedded=True)
            if quoted[2][pos:].strip():
                self._fail(f"Invalid compile-time expression {quoted[0]}")
            result, rest = self._is_true(value, body), body[quoted.end():]
        elif variant == "e":
            value, pos = self._run_expr(body, unknown, embedded=True)
            result, rest = self._is_true(value, body), body[pos:]
        else:
            word = re.match(r"([A-Za-z]+)(?=\s|\Z)(?!\s*(?:==?|<>|!=))", body)
            if word:
                result, rest = self._predicate(word[1].lower(), body[word.end():], unknown)
            else:
                result, rest = self._compare(body, variant, unknown)
        if unknown:
            self._assume(f"condition treated as false: {'; '.join(unknown)}")
            return False, rest
        return result != bool(match), rest

    def _compare(self, text: str, variant: str, unknown: list[str]) -> tuple[bool, str]:
        """``a == b`` with quoted or unquoted strings; a lone string is true when it is empty."""

        def operand(at: int) -> tuple[str, int]:
            if text[at:at + 1] in ("'", '"'):
                end = text.find(text[at], at + 1)
                if end < 0:
                    self._fail(f"Unterminated string in condition: {text[at:]!r}")
                return text[at + 1:end], end + 1
            match = re.compile(r"(?:(?!==|<>|!=|=)\S)*").match(text, at)
            assert match is not None
            return match[0], match.end()

        left, pos = operand(0)
        match = re.compile(r"\s*(==|=|<>|!=)\s*").match(text, pos)
        if match:
            tail = _DIRECTIVE.match(text, match.end())
            if tail and self._is_known(tail[4].lower()):  # "$if %x%== $set ..." with an empty %x%
                right, pos = "", match.end()
            else:
                right, pos = operand(match.end())
            operands = left + right
            if variant == "i":
                left, right = left.lower(), right.lower()
            result = (left == right) == (match[1] in ("=", "=="))
        elif pos == 0 or (left and text[0] not in "'\""):
            self._fail(f"Invalid condition: {text.strip()!r}")
        else:
            operands, result = left, left == ""
        unknown.extend(
            f"{env[0]} is not known" for env in _UNRESOLVED_ENV.finditer(operands) if self._mentioned(env[1])
        )
        return result, text[pos:]

    def _predicate(self, name: str, text: str, unknown: list[str]) -> tuple[bool, str]:
        if name == "errorfree":  # the first error stops the preprocessor
            return True, text
        arg, rest = _take_word(text)
        if not arg:
            self._fail(f"Condition {name!r} needs an argument")
        low = arg.lower()
        types = {"settype": "set", "partype": "par", "vartype": "var", "equtype": "equ", "modtype": "mod",
                 "filtype": "fil", "acrtype": "acr"}
        if name == "set":
            found = self._value(low) is not None
        elif name == "setlocal":
            found = low in self.frame.local
        elif name == "setglobal":
            found = self._note(low, self.global_vars.get(low)) is not None  # also where another $set hides it
        elif name == "setenv":
            found = self._environment(arg) is not None
        elif name == "defined":
            found = self.symbols.is_defined(arg)
        elif name == "declared":
            found = low in self.symbols.kinds or low in self.macros
        elif name in types:
            found = self.symbols.kinds.get(low) == types[name]
        elif name == "mactype":
            found = low in self.macros
        elif name == "dimension":
            symbol, rest = _take_word(rest)
            if not re.fullmatch(r"[0-9]{1,2}", arg) or self.symbols.resolve(symbol) not in self.symbols.kinds:
                self._fail("Condition 'dimension' needs a number and a declared symbol")
            found = (self.symbols.dimension(symbol) or 0) == int(arg)
        elif name == "gamsversion":
            if not re.fullmatch(r"[0-9]{1,9}", arg):
                self._fail(f"gamsversion needs a number, got {arg!r}")
            found = int(arg) <= int(GAMS_RELEASE.replace(".", ""))
        elif name in ("exist", "dexist"):
            self._require_file_io(f"$if {name}")
            found = self._exists(arg, name)
        elif name == "errorlevel":
            if not re.fullmatch(r"[0-9]{1,9}", arg):
                self._fail(f"errorlevel needs a number, got {arg!r}")
            found = self.errorlevel >= int(arg)
        elif name == "uelexist":
            has_label = self.symbols.has_label(arg)
            if has_label is None:
                unknown.append(f"uelexist {arg} is not known at compile time")
            found = bool(has_label)
        else:
            self._fail(f"Unsupported condition {name!r}")
        return found, rest

    def _exists(self, name: str, kind: str) -> bool:
        path = self._find_file(name, os.path.isdir if kind == "dexist" else os.path.isfile)
        if path is not None:
            return True
        if self._file_pending(name):
            self._assume(f"{name!r} is taken to exist: code that has not been run refers to it")
            return True
        return False

    def _file_pending(self, name: str) -> bool:
        base = os.path.basename(name.replace("\\", "/").rstrip("/"))
        return bool(base) and self._mentioned(base)

    def _if(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        result, rest = self._condition(text[end:], name[2:])
        if not rest.strip():  # the condition governs the next line
            self.frame.skip_next = not result
        if result and rest.strip():
            self._govern(text, len(text) - len(rest))
        else:
            self._emit("")

    _do_if = _do_ifi = _do_ife = _if

    def _ifthen(self, name: str, tag: str, text: str, end: int) -> None:
        result, rest = self._condition(text[end:], name[len("ifthen"):])
        self.frame.ifs.append(_If(tag, self.frame.line, active=result, taken=result))
        self._emit("")
        if result:
            self._govern(text, len(text) - len(rest))

    _do_ifthen = _do_iftheni = _do_ifthene = _ifthen

    def _branch(self, name: str, tag: str, text: str, end: int, raw: bool) -> None:
        """$elseif*/$else/$endif: close the current branch and maybe start the next one.

        ``raw`` text has not been stripped of comments and substituted yet, because GAMS
        does not substitute while it skips a branch.
        """
        ifs = self.frame.ifs
        shown = f"${name}{'.' + tag if tag else ''}"
        if not ifs:
            self._fail(f"{shown} without matching $ifthen")
        block = ifs[-1]
        if block.tag != tag:
            opened = f"$ifthen{'.' + block.tag if block.tag else ''}"
            self._fail(f"{shown} does not match {opened} opened in line {block.line}")
        if name == "endif":
            ifs.pop()
            if ifs and not ifs[-1].active:
                return
        else:
            if block.has_else:  # GAMS accepts this; the first $else has already decided the block
                logger.warning("%s, line %d: %s after $else is never used", self.frame.name, self.frame.line, shown)
            block.has_else = block.has_else or name == "else"
            block.active = False
            if block.taken:
                return
        rest = text[end:]
        if raw:
            rest = self._substitute(self._strip_comments(rest))
        if name.startswith("elseif"):
            result, rest = self._condition(rest, name[len("elseif"):])
            block.active = block.taken = result
            if not result:
                return
        elif name == "else":
            block.active = block.taken = True
        self._govern(" " * end + rest, end)

    # ------------------------------------------------------------------
    # Includes and flow control
    # ------------------------------------------------------------------

    def _require_file_io(self, what: str) -> None:
        if not self.allow_file_io:
            self._fail(f"{what} is disabled in restricted/Studio mode")

    def _candidates(self, name: str, lib_dir: Optional[str] = None, extension: str = ".gms") -> list[str]:
        """Places to look for ``name``: working directory, then the including file's directory."""
        names = [name]
        if os.sep == "/" and "\\" in name:
            names.append(name.replace("\\", "/"))
        frame_dir = os.path.dirname(self.frame.path) if self.frame.path else self.work_dir
        roots = [lib_dir] if lib_dir else [self.work_dir, frame_dir]
        paths = [os.path.abspath(os.path.join(root, n)) for root in roots for n in names]
        return list(dict.fromkeys(p + ext for p in paths for ext in ("", extension)))

    def _find_file(
        self, name: str, test: Any = os.path.isfile, lib_dir: Optional[str] = None, extension: str = ".gms"
    ) -> Optional[str]:
        candidates = self._candidates(name, lib_dir, extension) if name else []
        for path in candidates:
            if path in self.virtual_files or test(path):
                return path
        for path in candidates:
            found = ignore_case(path)
            if found is not None and test(found):
                return found
        return None

    def _include(self, name: str, args: Optional[list[str]], directive: str, lib_dir: Optional[str] = None) -> None:
        self._require_file_io(f"${directive}")
        if not name:
            self._fail(f"${directive} directive missing filename")
        path = self._find_file(name, lib_dir=lib_dir)
        if path is None:
            if self._file_pending(name):
                self._assume(f"{name!r} is taken to be empty: it is written by code that has not been run")
                self._emit("")
                return
            hint = '. Put filenames with spaces in double quotes, e.g. "tax rates.inc".' if directive == "include" else ""
            self._fail(f"${directive} file not found: {name}{hint}")
        if not self.modes.get("recurse") and any(f.path == path for f in self.frames):
            self._fail(f"Circular ${directive} detected: {name}")
        if len(self.frames) >= MAX_INCLUDE_DEPTH:
            self._fail(f"${directive} nested deeper than {MAX_INCLUDE_DEPTH} files")
        if path in self.virtual_files:
            source = self.virtual_files[path]
        else:
            try:
                source = read_source(path)
            except OSError as exc:
                self._fail(f"Cannot read {name}: {exc}")
        if "curdir" in self.gams_args and not self.dry_run:
            self._print(f"${directive} {name}: using {path}")
        shown = os.path.relpath(path, self.work_dir) if os.path.splitdrive(path)[0] == os.path.splitdrive(self.work_dir)[0] else path
        if shown.startswith(".."):
            shown = path
        chain = self.frame.chain + ((self.frame.name, self.frame.line),)
        saved = (dict(self.modes), self.eolcom, self.eolcom_marker, self.inline_markers, self.comment)
        self.frames.append(_Frame(path, shown, self._split(source), chain, args or []))
        self._run_frame()
        self.frames.pop()
        if not self.modes.get("global"):
            self._restore_modes(*saved)

    def _do_include(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        file, rest = _take_word(text[end:])
        if file.endswith(";") and self._find_file(file) is None:
            file = file[:-1]
        self._include(file, None, name)
        if rest.strip() not in ("", ";"):
            self._finish(rest, 0)

    def _batinclude(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        file, rest = _take_word(text[end:])
        args: list[str] = []
        while rest.strip():
            word, rest = _take_word(rest)
            args.append(word)
        lib_dir = None
        if name == "libinclude":
            lib_dir = os.path.join(self.work_dir, self.gams_args.get("libincdir", "inclib"))
        self._include(file, args, name, lib_dir)

    _do_batinclude = _do_libinclude = _batinclude

    def _do_setargs(self, name: str, tag: str, text: str, end: int) -> None:
        """Name the arguments of a $batInclude file: ``$setArgs a b`` makes %a% stand for %1."""
        self._no_tag(name, tag)
        args = self._arguments(name)
        for n, word in enumerate(text[end:].split()):
            if not re.fullmatch(r"[A-Za-z_]\w*", word):
                self._fail(f"$setArgs: {word!r} is not a name")
            self.frame.scoped[word.lower()] = args[n] if n < len(args) else ""
        self._emit("")

    def _do_shift(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        del self._arguments(name)[:1]
        self._finish(text, end)

    def _arguments(self, directive: str) -> list[str]:
        if self.frame.args is None:
            self._fail(f"${directive} is only possible in a file included with arguments")
        return self.frame.args

    def _do_stop(self, name: str, tag: str, text: str, end: int) -> None:
        """End the input here, also that of the including files; what came before is run."""
        for frame in self.frames:
            frame.pos = len(frame.lines)
            frame.ifs.clear()
        self._emit("")

    def _do_error(self, name: str, tag: str, text: str, end: int) -> None:
        self._fail(f"$error: {_unquote(text[end:]) or 'compilation error'}")

    def _do_exit(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        self.frame.pos = len(self.frame.lines)
        self.frame.ifs.clear()
        self._emit("")

    def _do_abort(self, name: str, tag: str, text: str, end: int) -> None:
        if tag == "noerror":
            msg = _unquote(text[end:])
            if msg:
                self.result.log.append(msg)
                logger.info("%s", msg)
            self.result.aborted_no_error = True
            for frame in self.frames:
                frame.pos = len(frame.lines)
                frame.ifs.clear()
            self._emit("")
            return
        self._no_tag(name, tag)
        self._fail(f"$abort: {_unquote(text[end:]) or 'compilation aborted'}")

    def _do_label(self, name: str, tag: str, text: str, end: int) -> None:
        self._finish(_take_word(text[end:])[1], 0)

    def _labels(self) -> list[tuple[int, str, list[int]]]:
        """The file's ``$label`` lines outside comments and echo blocks: index, text, open $ifthen lines."""
        frame = self.frame
        if frame.labels is None:
            frame.labels = []
            opened: list[int] = []
            block = ""
            for index, line in enumerate(frame.lines):
                match = _DIRECTIVE.match(line)
                name = match[4].lower() if match else ""
                if block:
                    block = "" if name == block else block
                elif match and name == "label":
                    frame.labels.append((index, line[match.end():], list(opened)))
                elif start := _BLOCK_START.match(name):
                    block = f"off{start[1]}"
                elif re.fullmatch(r"ifthen[ie]?", name):
                    opened.append(index + 1)
                elif name == "endif" and opened:
                    opened.pop()
        return frame.labels

    def _do_goto(self, name: str, tag: str, text: str, end: int) -> None:
        frame = self.frame
        target = _take_word(text[end:])[0].lower()
        for index, label, opened in self._labels():
            if _take_word(self._substitute(label))[0].lower() == target:
                break
        else:
            self._fail(f"$goto label {target!r} not found in this file")
        self.jumps += 1
        if self.jumps > MAX_JUMPS:
            self._fail(f"More than {MAX_JUMPS} $goto jumps")
        kept = frame.ifs[:len(opened)]
        if [block.line for block in kept] != opened:
            self._fail(f"$goto {target} jumps into a $ifthen block")
        self._emit("")
        frame.ifs = kept
        frame.pos = index

    def _do_offtext(self, name: str, tag: str, text: str, end: int) -> None:
        self._fail("$offtext without matching $ontext")

    def _do_ontext(self, name: str, tag: str, text: str, end: int) -> None:
        self._emit("")
        self._read_block("offtext", "", "$ontext")

    # ------------------------------------------------------------------
    # Listing, comments and mode switches
    # ------------------------------------------------------------------

    def _do_title(self, name: str, tag: str, text: str, end: int) -> None:
        self.result.title = self.result.title or text[end:].strip()
        self._emit("")

    def _do_stitle(self, name: str, tag: str, text: str, end: int) -> None:
        self._emit("")

    # These only change the listing file of GAMS
    _do_hidden = _do_double = _do_single = _do_eject = _do_lines = _do_stars = _do_remark = _do_stitle
    _do_show = _do_showfiles = _do_showmacros = _do_showvariables = _do_use999 = _do_maxgoto = _do_stitle

    def _do_comment(self, name: str, tag: str, text: str, end: int) -> None:
        marker, rest = _take_word(text[end:])
        if len(marker) != 1:
            self._fail("$comment needs one character")
        self.comment = marker.lower()
        self._finish(rest, 0)

    def _do_log(self, name: str, tag: str, text: str, end: int) -> None:
        message = _unquote(text[end:])
        self.result.log.append(message)
        logger.info("%s", message)
        self._emit("")

    def _do_funclibin(self, name: str, tag: str, text: str, end: int) -> None:
        """Only the distributions of the normal distribution in stodclib exist; the parser refuses other functions."""
        self._no_tag(name, tag)
        internal, rest = _take_word(text[end:])
        external, rest = _take_word(rest)
        if not external:
            self._fail("$funcLibIn needs an internal and an external library name")
        if external.lower() != "stodclib":
            raise NotSupportedError(f"Function library {external!r} is not supported").locate(self._origin())
        self.result.libraries[internal.lower()] = external.lower()
        self._finish(rest, 0)

    def _do_eolcom(self, name: str, tag: str, text: str, end: int) -> None:
        marker, rest = _take_word(text[end:])
        if not marker:
            self._fail("$eolcom needs a comment marker")
        self.eolcom = self.eolcom_marker = marker
        self._switch("eolcom", True)
        self._finish(rest, 0)

    def _do_inlinecom(self, name: str, tag: str, text: str, end: int) -> None:
        opener, rest = _take_word(text[end:])
        closer, rest = _take_word(rest)
        if not closer:
            self._fail("$inlinecom needs an opening and a closing marker")
        self.inline_markers = (opener, closer)
        self._switch("inline", True)
        self._finish(rest, 0)

    def _switch(self, name: str, value: Union[bool, str]) -> None:
        if self.modes.get(name, name in _DEFAULT_ON) != value:
            self.result.modes.events.append((len(self.out) + 1, name, value))
        self.modes[name] = value

    def _mode(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        value: Union[bool, str] = name.startswith("on")
        name = name[2:] if value else name[3:]
        if name == "multir":
            name, value = "multi", "r" if value else False
        if name == "eolcom":
            self.eolcom = self.eolcom_marker if value else None
        if name == "dotscale" and value:
            self._switch("dotl", False)
        elif name == "dotl" and value:
            self._switch("dotscale", False)
        self._switch(name, value)
        self._finish(text, end)

    def _restore_modes(
        self, modes: dict[str, Any], eolcom: Optional[str], marker: str, inline: tuple[str, str], comment: str
    ) -> None:
        """Undo an include file's switches ($offglobal, the default)."""
        for name in list(self.modes):
            self._switch(name, modes.get(name, name in _DEFAULT_ON))
        self.eolcom, self.eolcom_marker, self.inline_markers, self.comment = eolcom, marker, inline, comment

    # ------------------------------------------------------------------
    # Files, GDX, external code
    # ------------------------------------------------------------------

    def _echo(self, name: str, tag: str, text: str, end: int) -> None:
        self._require_file_io(f"${name}")
        match = re.match(r"\s*(>>?)\s*", text[end:])
        file = _take_word(text[end + match.end():])[0] if match else ""
        if not match or not file:
            self._fail(f"${name} needs '> file' or '>> file'")
        self._writable_path(file, name)  # an error belongs to this line
        self._emit("")
        lines, _ = self._read_block("offecho", tag, f"${name}")
        if name != "onechov":
            lines = [self._substitute(line) for line in lines]
        self._write_file(file, name, "".join(line + "\n" for line in lines), match[1] == ">>")

    _do_onecho = _do_onechos = _do_onechov = _echo

    def _echo_line(self, name: str, tag: str, text: str, end: int) -> None:
        """``$echo text > file``; $echoN leaves the line open."""
        self._no_tag(name, tag)
        self._require_file_io(f"${name}")
        match = re.match(r"""\s*("[^"]*"|'[^']*'|[^>]*?)\s*(>>?)\s*""", text[end:])
        file = _take_word(text[end + match.end():])[0] if match else ""
        if not match or not file:
            self._fail(f"${name} needs a text and '> file' or '>> file'")
        self._write_file(file, name, _unquote(match[1]) + ("" if name == "echon" else "\n"), match[2] == ">>")
        self._emit("")

    _do_echo = _do_echon = _echo_line

    def _write_file(self, file: str, directive: str, content: str, append: bool) -> None:
        path = self._writable_path(file, directive)
        if self._inert():
            self.virtual_files[path] = (self._current_text(path) if append else "") + content
            return
        try:
            with open(path, "a" if append else "w", encoding="utf-8") as handle:
                handle.write(content)
        except OSError as exc:
            self._fail(f"Cannot write {file}: {exc}")

    def _current_text(self, path: str) -> str:
        if path in self.virtual_files or not os.path.isfile(path):
            return self.virtual_files.get(path, "")
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()

    def _writable_path(self, file: str, directive: str) -> str:
        """Resolve an output file; it must lie in the working or the scratch directory."""
        if os.sep == "/":
            file = file.replace("\\", "/")
        path = os.path.abspath(os.path.join(self.work_dir, file))
        real = os.path.realpath(path)
        for root in (self.work_dir, self._gams_option("scrdir")):
            if real.startswith(os.path.join(os.path.realpath(root), "")):
                return path
        self._fail(f"${directive} may only write below the working or scratch directory, not {file}")

    def _do_offecho(self, name: str, tag: str, text: str, end: int) -> None:
        self._fail("$offecho without matching $onecho")

    def _put_block(self, name: str, tag: str, text: str, end: int) -> None:
        """``$onPut[S|V][.tag] ... $offPut[.tag]``: writes text lines to the active put file at execution time."""
        self._require_file_io(f"${name}")
        rest = text[end:].strip()
        if rest and rest != ";":
            self._fail(f"Unexpected text after ${name}: {rest!r}")
        start_line = len(self.out) + 1
        self._emit("", is_gams=False)
        lines, tail = self._read_block("offput", tag, f"${name}")
        if name == "onputs":
            lines = [self._substitute(line) for line in lines]
        self.result.put_blocks[start_line] = lines
        tail_clean = tail.strip()
        if tail_clean and tail_clean != ";":
            self._fail(f"Unexpected text after $offput: {tail_clean!r}")

    _do_onput = _do_onputs = _do_onputv = _put_block

    def _do_offput(self, name: str, tag: str, text: str, end: int) -> None:
        self._fail("$offput without matching $onput")

    def _do_clear(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        tail = text.find("$", end)
        names = text[end:tail if tail >= 0 else None].lower().rstrip(" ;").split()
        if not names:
            self._fail("$clear needs at least one symbol")
        table = self.symbols
        for target in names:
            target = table.resolve(target)
            symbol = table.symbol(target, records=False)
            if symbol is None or symbol.kind == "alias":
                self._fail(f"$clear: {target!r} is not a declared set, parameter, variable or equation")
            reduces = symbol.kind == "set" and any(target in map(table.resolve, domain) and table.content(other) != {}
                                                   for other, domain in table.domains.items())
            if reduces and self.modes.get("multi") != "r":
                self._fail(f"$clear: {target!r} is a domain set with dependent data; use $onMultiR")
            table.clear(target)
            self.result.loads.append(CompileLoad(target, symbol, True, len(self.out), clear=True))
        self._finish(text, tail if tail >= 0 else len(text))

    def _do_gdxload(self, name: str, tag: str, text: str, end: int) -> None:
        """One $load with a temporary input file, preserving a surrounding $gdxIn."""
        self._no_tag(name, tag)
        name = "declareAndLoad" if name == "declareandload" else "gdxLoad"
        self._require_file_io(f"${name}")
        file, items = _take_word(text[end:])
        if not file:
            self._fail(f"${name} needs a file name")
        items, more, tail = items.partition("$")
        if name == "declareAndLoad" and items.strip(" ;"):
            self._fail("$declareAndLoad takes only a file name")
        previous, opened = self.gdx_in, self.gdx_open["gdxin"]
        self.gdx_in, self.gdx_open["gdxin"] = None, True
        try:
            if not self.dry_run:
                path = self._find_file(file, extension=".gdx")
                if path is None:
                    self._fail(f"${name} file not found: {file}")
                with self._errors():
                    self.gdx_in = open_data(path)
                    if name == "declareAndLoad":
                        items = self._declare_file(self.gdx_in)
            self._load("load", "", items, 0)
        finally:
            self._close_gdx("gdxin")
            self.gdx_in, self.gdx_open["gdxin"] = previous, opened
        if more:
            self._govern(text, len(text) - len(tail) - 1)

    _do_declareandload = _do_gdxload

    def _declare_file(self, file: DataFile) -> str:
        """Declare the file's symbols before loading their records, with domains before dependents."""
        from opengams.gdx.context import check_declarable

        table = self.symbols
        items = [LoadItem(s.name, s.name) for s in file.symbols.values()]
        domains = {}
        for key, symbol in file.symbols.items():
            check_declarable(symbol)
            domain = symbol.domain or ["*"] * symbol.dim
            if symbol.kind == "alias":
                domain = [symbol.alias_of]
            # Only identifiers may enter generated declarations. Descriptions are quoted separately.
            if not all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,62}", n) for n in [symbol.name, *(d for d in domain if d != "*")]):
                self._fail(f"$declareAndLoad: invalid name or domain of {symbol.name!r}")
            domains[key] = domain

        targets = []
        for item, _ in domains_first(items, str.lower, lambda n: domains.get(n, []), lambda _: []):
            key = item.target.lower()
            s = file.symbols[key]
            domain = domains[key]
            own = s.kind == "set" and len(domain) == 1 and domain[0].lower() == key
            for d in domain:
                d_key = d.lower()
                self_ref = d_key == key or (s.kind == "set" and table.resolve(d_key) == key)
                if self_ref and not own:
                    self._fail(f"$declareAndLoad: unknown or circular domain {d!r} of {s.name!r}")
                universe = table.resolve(d_key) == "*"
                if not own and not universe and table.kinds.get(d_key) != "set":
                    self._fail(f"$declareAndLoad: unknown or circular domain {d!r} of {s.name!r}")
            old = table.kinds.get(key)
            if s.kind == "alias":
                if old and table.resolve(key) != table.resolve(s.alias_of):
                    self._fail(f"$declareAndLoad: incompatible alias {s.name!r}")
                if not old:
                    self._emit(f"Alias ({s.alias_of},{s.name});")
                    table = self.symbols
                continue
            effective = ["*"] if own else domain
            if old:
                previous = table.domains.get(key)
                subtype = table.types.get(key) or table.loaded_types.get(key)
                if (old != s.kind or table.resolve(key) != key or table.dimension(key) not in (None, s.dim)
                        or previous and list(map(table.resolve, previous)) != list(map(table.resolve, effective))
                        or s.kind == "var" and subtype not in (None, "free", s.subtype)
                        or s.kind == "equ" and subtype not in (None, s.subtype)
                        or s.kind == "set" and (key in table.singletons) != (s.subtype == "singleton")):
                    self._fail(f"$declareAndLoad: incompatible declaration of {s.name!r}")
            kind = {"set": "Set", "par": "Parameter" if domain else "Scalar", "var": "Variable", "equ": "Equation"}[s.kind]
            if s.kind == "var" or s.kind == "set" and s.subtype == "singleton":
                kind = f"{s.subtype} {kind}"
            indices = f"({','.join(effective)})" if domain else ""
            description = " ".join(s.text.splitlines()).replace('"', '""')
            self._emit(f'{kind} {s.name}{indices} "{description}";')
            table = self.symbols
            targets.append(s.name)
        return " ".join(targets)

    def _gdx(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        self._require_file_io(f"${name}")
        file, rest = _take_word(text[end:])
        action = self._record(name, file)
        self.gdx_open[name] = bool(file)
        if not self.dry_run:
            self._close_gdx(name)
            if file and name == "gdxout":
                self.gdx_out = (self._writable_path(default_extension(file), name), [])
            elif file:
                path = self._find_file(file, extension=".gdx")
                if path is None:
                    self._fail(f"$gdxin file not found: {file}")
                with self._errors():
                    self.gdx_in = open_data(path)
            action.done = True
        self._finish(rest, 0)

    _do_gdxin = _do_gdxout = _gdx

    def _close_gdx(self, name: str) -> None:
        if name == "gdxin" and self.gdx_in is not None:
            self.gdx_in.close()
            self.gdx_in = None
        elif name == "gdxout" and self.gdx_out is not None:
            path, symbols = self.gdx_out
            self.gdx_out = None
            with self._errors(), naming(path):
                write_gdx(path, symbols, self.symbols.labels.values(), wants_compression(self.env), self.symbols.acronyms)

    @contextmanager
    def _errors(self, line: Optional[int] = None) -> Iterator[None]:
        """Give errors of the data layer and of embedded code their place in the source."""
        try:
            yield
        except NotSupportedError as exc:
            raise exc.locate(self._origin(line))
        except LexError:
            raise
        except OpenGAMSError as exc:
            embedded = getattr(exc, "embedded_line", None)
            self._fail(str(exc), line if line is None or embedded is None else line + embedded)

    def _load(self, name: str, tag: str, text: str, end: int) -> None:
        """$load family and $unload; without symbols, $load lists the file and $unload writes everything."""
        self._no_tag(name, tag)
        self._require_file_io(f"${name}")
        opener = "gdxout" if name == "unload" else "gdxin"
        if not self.gdx_open[opener]:
            self._fail(f"${name} without an open GDX file (use ${opener} first)")
        action = self._record(name, text[end:].strip())
        action.items = self._load_items(action.text, name)
        with self._errors():
            if self.dry_run:
                for item in action.items if name != "unload" else ():
                    self.symbols.mark_loaded(item.target)
            elif name == "unload":
                assert self.gdx_out is not None
                with naming(self.gdx_out[0]):
                    self._unload(action.items)
            else:
                assert self.gdx_in is not None
                self.gdx_in.acronyms = self.symbols.acronyms
                strict = name.startswith("loaddc") or not self.modes.get("filtered", True)
                mode = {"m": True, "r": "r"}.get(name[-1], self.modes.get("multi", False))
                file = self.gdx_in
                loads = len(self.result.loads)
                with naming(file.path):
                    self._store_all(action.items, lambda item, kind, dim: (select(file, item, kind, dim), strict, mode),
                                    f"${name}")
                if name in ("loadr", "loaddcr") and self.modes.get("multi") != "r":
                    targets = frozenset(self.symbols.resolve(item.target) for item in action.items)
                    for load in self.result.loads[loads:]:
                        load.keeps = targets
                if not action.items:
                    self.result.log.append(f"{action.text or name}: " + ", ".join(
                        f"{s.name} ({s.kind}, {s.dim})" for s in self.gdx_in.symbols.values()))
                action.done = True
        self._emit("")

    _do_unload = _load

    def _unload(self, items: list[LoadItem]) -> None:
        assert self.gdx_out is not None
        eps_to_zero = bool(self.modes.get("epstozero"))
        names = items or [LoadItem(self.symbols.spelled[n], self.symbols.spelled[n]) for n in self.symbols.kinds
                          if self.symbols.symbol(n, records=False) is not None]
        for item in names:
            symbol = self.symbols.symbol(self.symbols.resolve(item.target) if items else item.target)
            if symbol is None:
                self._fail(f"$unload: {item.target!r} is not declared")
            if eps_to_zero and symbol.kind in ("par", "var", "equ"):
                if symbol.kind == "par":
                    symbol.records = {
                        k: (0.0 if is_eps(v) else v) for k, v in symbol.records.items()
                    }
                else:
                    symbol.records = {
                        k: tuple(0.0 if is_eps(v) else v for v in vals)
                        for k, vals in symbol.records.items()
                    }
            symbol.name = item.source
            self.gdx_out[1].append(symbol)

    def _store_all(
        self, items: list[LoadItem],
        fetch: Callable[[LoadItem, str, Optional[int]], tuple[GdxSymbol, bool, Union[bool, str]]], what: str,
    ) -> None:
        """Store the records ``fetch`` gives for each item (symbol, strict, mode of $onMulti): all of them or none."""
        loads, table = len(self.result.loads), self.symbols
        fetched: dict[LoadItem, tuple[GdxSymbol, bool, Union[bool, str]]] = {}
        stored: set[str] = set()
        filled = {name.lower() for item in items for name, fills in self._entries(item, what) if fills}
        try:
            with table.all_or_nothing([*(item.target for item in items), *filled]):
                for item, target in domains_first(items, table.resolve, lambda name: table.domains.get(name, ()),
                                                  lambda item: self._entries(item, what)):
                    if item not in fetched:
                        fetched[item] = fetch(item, *self._target(item.target))
                    symbol, strict, mode = fetched[item]
                    name = table.resolve(item.target)
                    if target:
                        symbol = self._fill(target, item, symbol, strict, what)
                        if not mode and table.content(target) != {}:
                            self._fail(f"{what}: implicit set {target!r} already has data (use $onMulti to merge or $onMultiR to replace)")
                        if mode == "r" and target in stored:  # by this load: a set takes the labels of all items over it
                            mode = True
                        name = target
                    self._store(name, symbol, strict, mode, what)
                    stored.add(name)
        except Exception:
            del self.result.loads[loads:]
            raise

    def _entries(self, item: LoadItem, what: str) -> list[tuple[str, bool]]:
        """The domain that ``item`` is loaded over, and which sets it fills."""
        table = self.symbols
        name = table.resolve(item.target)
        entries = domain_entries(item, table.domains.get(name, ()), table.implicit_domains.get(name, ()))
        for dname in (name for name, fills in entries if fills):
            dlow = dname.lower()
            if dlow == "*":
                self._fail(f"{what}: cannot implicitly define the universal set '*'")
            if dlow in table._alias:
                self._fail(f"{what}: implicit domain {dname!r} cannot be an alias")
            dkind = table.kinds.get(dlow)
            if dkind is None:
                self._fail(f"{what}: implicit domain set {dname!r} is not declared")
            if dkind != "set":
                self._fail(f"{what}: implicit domain {dname!r} is declared as {dkind}, not a set")
            ddim = table.dimension(dlow)
            if ddim is not None and ddim != 1:
                self._fail(f"{what}: implicit domain set {dname!r} must be 1-dimensional, not {ddim}-dimensional")
        return entries

    def _fill(self, target: str, item: LoadItem, symbol: GdxSymbol, strict: bool, what: str) -> GdxSymbol:
        """The labels that the set ``target`` takes from ``symbol``, whose records are inside its other domains."""
        name, entries = self.symbols.resolve(item.target), self._entries(item, what)
        records, _ = in_domain(symbol, name, self._members(name, what, {d.lower() for d, fills in entries if fills}), strict)
        return fill(target, symbol, records, entries, lambda name: self.symbols.dimension(name) or 1)

    def _members(self, name: str, what: str, skip: Collection[str] = ()) -> Members:
        """The elements of the domains of ``name``, but for the sets ``skip``."""
        table = self.symbols
        members: list[Optional[tuple[int, Collection[Key]]]] = []
        for domain in () if self.modes.get("uni") else table.domains.get(name, ()):
            if table.resolve(domain) == "*" or table.resolve(domain) in skip:
                members.append(None)
                continue
            content = table.content(domain)
            if content is None:
                self._fail(f"{what}: the elements of {domain!r}, the domain of {name!r}, are not known")
            members.append((table.dimension(domain) or 1, {tuple(map(fold_label, key)) for key in content}))
        return members

    def _target(self, name: str) -> tuple[str, Optional[int]]:
        """Kind and dimension of a symbol that is about to receive records."""
        kind = self.symbols.kinds.get(self.symbols.resolve(name))
        if kind not in ("set", "par", "var", "equ"):
            self._fail(f"{name!r} is not a declared set, parameter, variable or equation")
        return kind, self.symbols.dimension(name)

    def _store(self, name: str, symbol: GdxSymbol, strict: bool, mode: Union[bool, str], what: str) -> None:
        """Add loaded records to a symbol now, and hand them to the runtime."""
        table = self.symbols
        if not mode and table.content(name) != {}:
            self._fail(f"{what}: {name!r} already has data (use $onMulti to merge or $onMultiR to replace)")
        records, dropped = in_domain(symbol, name, self._members(name, what), strict)
        if dropped:
            self.result.log.append(f"{what} {name}: {dropped} record(s) outside the domain left out")
            logger.info("%s", self.result.log[-1])
        if self.modes.get("eps") and symbol.dim:  # $onEps keeps the zeros of the data; scalars are left alone
            records = {
                key: tuple(v if v else EPS for v in value) if isinstance(value, tuple) else EPS if value == 0.0 else value
                for key, value in records.items()}
        replace = mode == "r"
        if name in table.singletons:
            strict = self.modes.get("strictsingleton", True) is not False
            old = () if replace else table.content(name) or ()
            records, first = one_element(name, records, old, strict, "$onStrictSingleton", table.labels)
            replace = replace or first
        table.store(name, records, replace, reduce_domain=self.modes.get("multi") == "r")
        if not table.domains.get(name) and symbol.dim > (symbol.kind == "set"):
            table.domains[name] = ["*"] * symbol.dim  # declared without domain: the data decide
        if symbol.kind == "equ" and (mode == "r" or not table.loaded_types.get(name)):
            table.loaded_types[name] = symbol.subtype
        loaded = GdxSymbol(name, symbol.kind, symbol.dim, subtype=symbol.subtype, records=dict(records))
        defaults = table.equation_defaults(name) if replace and symbol.kind == "equ" else None
        self.result.loads.append(CompileLoad(name, loaded, replace, len(self.out), equation_defaults=defaults))

    def _load_items(self, text: str, directive: str) -> list[LoadItem]:
        items: list[LoadItem] = []
        text = text.rstrip(" \t;")
        pos = 0
        while pos < len(text):
            match = _LOAD_ITEM.match(text, pos)
            if not match:
                self._fail(f"Invalid symbol list for ${directive}: {text[pos:]!r}")
            target, dom_text, attribute, op, source, suffix = match.groups()
            if attribute and op:
                self._fail(f"Invalid symbol list for ${directive}: {match[0]!r}")
            implicit: tuple[Optional[str], ...] = ()
            inline_domain: tuple[str, ...] = ()
            if dom_text is not None:
                parts = [p.strip() for p in dom_text.split(",")]
                parsed_dom: list[Optional[str]] = []
                parsed_names: list[str] = []
                for part in parts:
                    if not part:
                        self._fail(f"Invalid domain list in ${directive}: ({dom_text})")
                    if part.endswith("<"):
                        dname = part[:-1].strip()
                        if dname == "*":
                            self._fail(f"Cannot implicitly define the universal set '*<' in ${directive}")
                        if not re.fullmatch(r"[A-Za-z_]\w*", dname):
                            self._fail(f"Invalid implicit domain {part!r} in ${directive}")
                        parsed_dom.append(dname.lower())
                        parsed_names.append(dname.lower())
                    elif part == "*":
                        parsed_dom.append(None)
                        parsed_names.append("*")
                    elif re.fullmatch(r"[A-Za-z_]\w*", part):
                        parsed_dom.append(None)
                        parsed_names.append(part.lower())
                    else:
                        self._fail(f"Invalid domain entry {part!r} in ${directive}")
                implicit = tuple(parsed_dom)
                inline_domain = tuple(parsed_names)
            items.append(
                LoadItem(
                    target,
                    source or target,
                    op or "=",
                    (suffix or attribute or "").lower(),
                    implicit,
                    inline_domain,
                )
            )
            pos = re.compile(r"[\s,]*").match(text, match.end()).end()  # type: ignore[union-attr]
        return items

    def _require_exec(self, what: str) -> None:
        if not self.allow_exec:
            self._fail(
                f"{what} runs external code and is disabled by default: "
                "pass --allow-exec (allow_exec=True) to permit it. It is never available in Studio"
            )

    def _do_call(self, name: str, tag: str, text: str, end: int) -> None:
        if tag not in ("", "checkerrorlevel"):
            self._no_tag(name, tag)
        self._require_exec("$call")
        command, rest = text[end:].strip(), ""
        if command[:1] in ("'", '"'):
            quoted, tail = _take_word(command)
            if not tail.strip() or tail.lstrip().startswith("$"):
                command, rest = quoted, tail
        if not command.lstrip("= "):
            self._fail("$call needs a command")
        inert = self._inert()
        action = self._record("call", command)
        if not inert:
            self._run_command(action)
            if self.errorlevel and (tag or self.modes.get("checkerrorlevel")):
                self._fail(f"$call failed with return code {self.errorlevel}: {command}")
        self._finish(rest, 0)

    def _run_command(self, action: CompileAction) -> None:
        """Run a $call in the working directory; its output goes to the log, not to stdout."""
        with self._errors():
            self.errorlevel, output = run_command(
                action.text, self.work_dir, self.env, functools.partial(self._find_file, extension="")
            )
        action.done, action.returncode = True, self.errorlevel
        if output:
            self.result.log.append(output)

    def _embedded(self, name: str, tag: str, text: str, end: int) -> None:
        self._require_exec("$onembeddedcode")
        self._require_file_io("$onembeddedcode")
        start = self.frame.line
        action = self._record("embeddedcode", text[end:].strip(), body="")
        self._emit("")
        lines, outputs = self._read_block("offembeddedcode", tag, f"${name}")
        if name != "onembeddedcodev":
            lines = [self._substitute(line) for line in lines]
            outputs = self._substitute(outputs)
        action.body = "\n".join(lines)
        action.items = self._load_items(outputs.strip(), "offembeddedcode")
        if self.dry_run:
            for item in action.items:
                self.symbols.mark_loaded(item.target)
            if self.modes.get("ecimplicitload", True):
                for word in re.findall(r"\.set\(\s*['\"](\w+)['\"]", action.body):
                    if self.symbols.resolve(word) in self.symbols.kinds:
                        self.symbols.mark_loaded(word)
            if re.match(r"connect\b", action.text, re.IGNORECASE):  # GAMSWriter needs no list of outputs
                for word in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", action.body)):
                    if self.symbols.resolve(word) in self.symbols.kinds:
                        self.symbols.mark_loaded(word)
            return
        language, _, args = action.text.partition(":")[0].strip().partition(" ")
        with self._errors(start):
            def modes(merge: Optional[str], check: Optional[str]) -> tuple[bool, Union[bool, str]]:
                return (check == "checked" or (check is None and not self.modes.get("filtered", True)),
                        {"merge": True, "replace": "r"}.get(merge or "", self.modes.get("multi", False)))

            if language.lower() == "connect":
                writes = run_block(action.body, self.symbols, self.work_dir,
                                   functools.partial(self._find_file, extension=""), self._print, self.env)
                self._require_outputs(action.items, [write[0] for write in writes])

                def written(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, Union[bool, str]]:
                    name, symbol, merge, check = writes[int(item.source)]
                    return (checked(LoadItem(name, symbol.name), symbol, kind, dim), *modes(merge, check))

                self._store_all([LoadItem(write[0], str(n)) for n, write in enumerate(writes)], written, "Connect")
                action.done = True
                return
            if language.lower() != "python":
                raise NotSupportedError(f"Embedded code for {language or 'an unnamed language'} is not supported")
            session = EmbeddedPython(self.symbols, self.work_dir, self._gams_option("scrdir"), log=self._print,
                                     find_file=functools.partial(self._find_file, extension=""),
                                     default_merge={True: "merge", "r": "replace"}.get(self.modes.get("multi", False)),
                                     shared=self.result.python, dimension=self._stated_dimension())
            changed = session.run(action.body, self.env, args=args.strip())
            staged = session.outputs(action.items, bool(self.modes.get("ecimplicitload", True)))

            def stored(item: LoadItem, kind: str, dim: Optional[int]) -> tuple[GdxSymbol, bool, Union[bool, str]]:
                _, symbol, merge, check = staged[int(item.source)]
                return (symbol, *modes(merge, check))

            self._store_all([LoadItem(write[0], str(n)) for n, write in enumerate(staged)], stored, "$offEmbeddedCode")
            for key, value in changed.items():
                self.env.pop(key, None)  # keeps the order in which variables were set
                self.env[key] = value
        action.done = True

    def _stated_dimension(self) -> Callable[[str], Optional[int]]:
        """Looks up index positions that the program up to here gives a symbol without domain."""
        @functools.lru_cache(None)
        def dimensions() -> Optional[Dimensions]:
            from opengams.lang.dimensions import Dimensions
            from opengams.lang.parser import GAMSParser, tokenize

            here = replace(self.result, text="\n".join([*self.out, ";"]), eolcom=self.eolcom)
            try:
                return Dimensions(GAMSParser(tokenize(here), here).parse_program())
            except OpenGAMSError:  # inside a statement, or in a program that will be refused
                return None

        def find(name: str) -> Optional[int]:
            found = dimensions()
            if found is None:  # leave the symbol as it is
                return int(self.symbols.kinds[self.symbols.resolve(name)] == "set")
            return found.find(name)

        return find

    def _require_outputs(self, items: list[LoadItem], written: list[str]) -> None:
        names = {self.symbols.resolve(name) for name in written}
        for item in items:
            if self.symbols.resolve(item.target) not in names:
                self._fail(f"{item.target!r} is listed after the Connect code, but no GAMSWriter wrote it")

    def _print(self, message: str) -> None:
        self.result.log.append(message)
        logger.info("%s", message)

    _do_onembeddedcode = _do_onembeddedcodes = _do_onembeddedcodev = _embedded

    def _do_offembeddedcode(self, name: str, tag: str, text: str, end: int) -> None:
        self._fail("$offembeddedcode without matching $onembeddedcode")

    # ------------------------------------------------------------------
    # Macros
    # ------------------------------------------------------------------

    def _do_macro(self, name: str, tag: str, text: str, end: int) -> None:
        self._no_tag(name, tag)
        match = re.compile(r"\s*([A-Za-z_]\w*)(?:\(([^()]*)\))?(?=\s|\Z|(?<=\))\\\s*\Z)").match(text, end)
        if not match:
            self._fail(f"Invalid $macro definition: {text[end:].strip()!r}")
        params = None if match[2] is None else [p.strip().lower() for p in match[2].split(",") if p.strip()]
        if params and not all(re.fullmatch(r"[a-z_]\w*", p) for p in params):
            self._fail(f"Invalid $macro parameter list ({match[2]})")
        start = self._origin()
        body = text[match.end():].strip()
        extra = 0
        while body.endswith("\\"):
            if self.frame.pos >= len(self.frame.lines):
                self._fail("$macro continuation at end of file", start.line)
            line = self._substitute(self._strip_comments(self._next_line()))
            body = body[:-1] + line.strip()
            extra += 1
        macro = _Macro(params, body)
        key = match[1].lower()
        if key in self.symbols.kinds:
            self._fail(f"Macro name {match[1]!r} is already used by a symbol", start.line)
        if self.macros.get(key, macro) != macro and self.modes.get("multi") != "r":
            self._fail(f"Macro {match[1]!r} is already defined (use $onmultir to redefine it)", start.line)
        self.macros[key] = macro
        for _ in range(extra + 1):
            self._emit("")

    def _expand_macros(self, text: str) -> str:
        """Expand macro calls, rescanning each replacement so that macros can use macros."""
        if not self.macros or not self.modes.get("macro", True):
            return text
        edits = 0
        pos = 0
        previous = ""
        while match := _CODE_TOKEN.match(text, pos):
            token = match[0]
            macro = self.macros.get(token.lower()) if previous != "." else None
            if macro is None or (macro.params is None and self._is_label(text[:pos])):
                previous = token
                pos = match.end()
                continue
            args, end = self._macro_args(token, macro, text, match.end())
            if args is None:  # a parametric macro's name without arguments
                previous = token
                pos = match.end()
                continue
            replacement = self._macro_body(macro, args)
            edits += 1
            text = text[:pos] + replacement + text[end:]
            if edits > MAX_MACRO_EDITS or len(text) > MAX_LINE:
                self._fail(f"Too many macro expansions in one line; is macro {token!r} recursive?")
        return text

    def _is_label(self, prefix: str) -> bool:
        """Whether the text after ``prefix`` is inside a data statement, where names are labels."""
        return self.symbols.would_be_in_data(prefix)

    def _macro_args(self, name: str, macro: _Macro, text: str, pos: int) -> tuple[Optional[list[str]], int]:
        if macro.params is None:
            return [], pos
        match = re.compile(r"\s*\(").match(text, pos)
        if not match:
            return None, pos
        args: list[str] = []
        depth = 1
        begin = pos = match.end()
        while depth:
            token = _CODE_TOKEN.match(text, pos)
            if token is None:
                self._fail(f"Call of macro {name!r} must end on the line it starts")
            if token[0] in "([{":
                depth += 1
            elif token[0] in ")]}":
                depth -= 1
            if depth == 0 or (depth == 1 and token[0] == ","):
                args.append(text[begin:pos].strip())
                begin = token.end()
            pos = token.end()
        if not macro.params and args == [""]:
            args = []
        if len(args) != len(macro.params):
            self._fail(f"Macro {name!r} expects {len(macro.params)} argument(s), got {len(args)}")
        return args, pos

    @staticmethod
    def _macro_body(macro: _Macro, args: list[str]) -> str:
        """Replace all parameters at once. ``&`` separates tokens, ``&&x`` also drops x's quotes."""
        values = dict(zip(macro.params or [], args))

        def value(ampersands: str, name: str) -> str:
            text = values[name.lower()]
            return _unquote(text) if ampersands == "&&" else text

        def replace(match: re.Match[str]) -> str:
            token = match[0]
            if match[2]:
                return value(match[1] or "", match[2]) if match[2].lower() in values else match[2]
            if token in ("&", "&&"):
                return ""
            if token[0] in "'\"" and len(token) > 1:  # GAMS replaces parameters in quoted text, too
                return token[0] + _BODY_TOKEN.sub(replace, token[1:-1]) + token[-1]
            return token

        return _BODY_TOKEN.sub(replace, macro.body)


def preprocess_gams(
    source: str,
    base_dir: Optional[str] = None,
    allow_file_io: bool = True,
    *,
    filename: Optional[str] = None,
    allow_exec: bool = False,
    dry_run: bool = False,
    gams_args: Optional[Mapping[str, str]] = None,
    env: Optional[Mapping[str, str]] = None,
    applied: Optional[Collection[str]] = None,
) -> PreprocessedSource:
    """Preprocess GAMS source text.

    ``base_dir`` is the working directory. ``gams_args`` holds GAMS call options
    (``{"optdir": "opt"}`` for %gams.optdir%) and double-dash parameters (``{"--n": "5"}``
    for a scoped %n%). ``env`` overrides the process environment for %sysenv.x%.
    ``dry_run`` records $call without running it and keeps $onecho output in memory;
    it still needs ``allow_exec`` for sources that contain $call or embedded code.
    ``applied`` names the call options that the ``opengams`` command has set; see ``call_option_notice``.
    """
    preprocessor = Preprocessor(base_dir, allow_file_io, allow_exec, dry_run, gams_args, env, applied)
    return preprocessor.run(source, filename)
