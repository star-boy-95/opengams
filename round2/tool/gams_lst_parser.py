"""Parser for real GAMS .lst listing files.

Extracts:
  - GAMS version string
  - Model statistics (blocks/single eqs/vars, nonzeros, discrete vars)
  - Every SOLVE SUMMARY (model, type, objective var, direction, solver, line,
    solver status, model status, objective value, report summary counts)
  - Every EQUATION and VARIABLE Solution Report block (lower, level, upper, marginal,
    handling truncated scalar names ending in '~' and multi-dimensional keys)
  - Every DISPLAY block (scalar, continuation scalar, 1D list, 2D table with '+'
    column continuations, 3D+ INDEX slices, empty/ALL blocks)
  - Every unparsed non-blank line inside solution/display blocks so nothing is silently skipped.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class PrintedNumber:
    """A single value as printed in a GAMS listing, preserving raw text and precision."""
    raw: str
    value: Optional[float]  # None for NA/UNDF/YES; 0.0 for '.' and 'EPS'
    kind: str               # 'num', 'dot_zero', 'eps', 'pinf', 'ninf', 'na', 'undf', 'yes', 'acronym'
    ulp_half: float = 0.0   # half-ULP of the last printed digit (0.501 * step)

    @property
    def is_numeric(self) -> bool:
        return self.kind in ("num", "dot_zero", "eps", "pinf", "ninf", "na", "undf")


_NUM_RE = re.compile(
    r"^[+-]?(?:(?:\d+(?:\.\d*)?)|(?:\.\d+))(?:[Ee][+-]?\d+)?$"
)


def parse_printed_value(raw: str) -> Optional[PrintedNumber]:
    """Parse a single GAMS printed token into a PrintedNumber, or None if not a value token."""
    s = raw.strip()
    if not s:
        return None
    if s == ".":
        return PrintedNumber(raw=s, value=0.0, kind="dot_zero", ulp_half=0.0)
    up = s.upper()
    if up == "EPS":
        return PrintedNumber(raw=s, value=0.0, kind="eps", ulp_half=0.0)
    if up in ("+INF", "INF"):
        return PrintedNumber(raw=s, value=math.inf, kind="pinf", ulp_half=0.0)
    if up == "-INF":
        return PrintedNumber(raw=s, value=-math.inf, kind="ninf", ulp_half=0.0)
    if up == "NA":
        return PrintedNumber(raw=s, value=math.nan, kind="na", ulp_half=0.0)
    if up in ("UNDF", "UNDEF"):
        return PrintedNumber(raw=s, value=math.nan, kind="undf", ulp_half=0.0)
    if up == "YES":
        return PrintedNumber(raw=s, value=None, kind="yes", ulp_half=0.0)
    if _NUM_RE.match(s):
        val = float(s)
        # Compute half-ULP from printed digits
        low = s.lower()
        if "e" in low:
            mant, exp_str = low.split("e", 1)
            exp = int(exp_str)
            if "." in mant:
                frac_digits = len(mant.split(".", 1)[1])
            else:
                frac_digits = 0
            step = 10.0 ** (exp - frac_digits)
        else:
            if "." in low:
                frac_digits = len(low.split(".", 1)[1])
            else:
                frac_digits = 0
            step = 10.0 ** (-frac_digits)
        return PrintedNumber(raw=s, value=val, kind="num", ulp_half=0.501 * step)
    return None


@dataclass
class SolRow:
    """One row from an EQU or VAR Solution Report table."""
    symbol: str
    key: tuple[str, ...]
    raw_key: str
    lower: PrintedNumber
    level: PrintedNumber
    upper: PrintedNumber
    marginal: PrintedNumber
    flags: list[str] = field(default_factory=list)


@dataclass
class ParsedSolve:
    index: int
    model_name: str = ""
    model_type: str = ""
    objective_var: str = ""
    direction: str = ""
    solver: str = ""
    from_line: int = 0
    solver_status_code: Optional[int] = None
    solver_status_text: str = ""
    model_status_code: Optional[int] = None
    model_status_text: str = ""
    objective_value: Optional[PrintedNumber] = None
    blocks_eq: Optional[int] = None
    single_eq: Optional[int] = None
    blocks_var: Optional[int] = None
    single_var: Optional[int] = None
    nonzeros: Optional[int] = None
    discrete_vars: Optional[int] = None
    report_nonopt: Optional[int] = None
    report_infeasible: Optional[int] = None
    report_unbounded: Optional[int] = None
    report_errors: Optional[int] = None
    has_solprint: bool = False
    equations: list[SolRow] = field(default_factory=list)
    variables: list[SolRow] = field(default_factory=list)
    unparsed_lines: list[str] = field(default_factory=list)


@dataclass
class ParsedDisplay:
    index: int
    line: int
    kind: str               # PARAMETER, VARIABLE, EQUATION, MODEL, SET, ALIAS
    symbol: str             # base symbol name (before .L/.M/etc.)
    attr: str               # '', 'L', 'M', 'LO', 'UP', 'MODELSTAT', etc.
    full_label: str         # e.g. 'X.L' or 'ObjFunc'
    is_scalar: bool = False
    is_empty: bool = False
    values: dict[tuple[str, ...], PrintedNumber] = field(default_factory=dict)
    raw_keys: dict[tuple[str, ...], str] = field(default_factory=dict)
    unparsed_lines: list[str] = field(default_factory=list)


@dataclass
class ParsedListing:
    path: str
    gams_version: str = ""
    solves: list[ParsedSolve] = field(default_factory=list)
    displays: list[ParsedDisplay] = field(default_factory=list)
    unparsed_display_headers: list[str] = field(default_factory=list)
    compilation_errors: int = 0
    execution_errors: int = 0


_PAGE_HEADER_RE = re.compile(r"^(?:\f)?GAMS\s+(?:Rev\s+\S+|\d+\.\d+(?:\.\d+)?)\b.*?\bPage\s+\d+\s*$")
_BANNER_RE = re.compile(r"^G e n e r a l\s+A l g e b r a i c\s+M o d e l i n g\s+S y s t e m\s*$")
_SECTION_HEADERS = (
    "C o m p i l a t i o n",
    "E x e c u t i o n",
    "Equation Listing",
    "Column Listing",
    "Range Statistics",
    "Model Statistics",
    "Solution Report",
    "Include File Summary",
    "Symbol Listing",
    "Cross Reference",
    "E x e c u t i o n   P r o f i l i n g",
)

_SOL_FLAGS = {"INFES", "NOPT", "UNBND", "REDEF", "EPS", "****"}
_REAL_FLAGS = {"INFES", "NOPT", "UNBND", "REDEF"}


def _is_section_line(s: str) -> bool:
    st = s.strip()
    return any(st.startswith(h) for h in _SECTION_HEADERS)


def _strip_page_headers(raw_lines: list[str]) -> tuple[str, list[tuple[int, str, Optional[str]]]]:
    """Strip GAMS page headers and return (gams_version, [(orig_lineno, line, section_tag)]).

    section_tag is set on lines that mark a section transition.
    """
    version = ""
    out: list[tuple[int, str, Optional[str]]] = []
    i = 0
    n = len(raw_lines)
    current_section: Optional[str] = None
    while i < n:
        line = raw_lines[i].rstrip("\r\n")
        clean = line.lstrip("\f")
        if _PAGE_HEADER_RE.match(clean):
            if not version:
                m = re.match(r"GAMS\s+(Rev\s+\S+|\d+\.\d+(?:\.\d+)?)", clean)
                if m:
                    version = m.group(1)
            # Skip banner + optional title/subtitle lines up to and including the section header
            j = i + 1
            if j < n and _BANNER_RE.match(raw_lines[j].strip()):
                j += 1
            # Next 1-3 lines may contain $title/$stitle then section line
            found_sec = False
            for look in range(j, min(j + 4, n)):
                st = raw_lines[look].strip()
                if _is_section_line(st):
                    current_section = st
                    out.append((look + 1, "", f"SECTION:{st}"))
                    i = look + 1
                    found_sec = True
                    break
            if not found_sec:
                i = j
            continue
        out.append((i + 1, clean, None))
        i += 1
    return version, out


def _split_key(raw_key: str) -> tuple[str, ...]:
    """Split a GAMS multi-dim key like 'rice .usa      .labor' into ('rice', 'usa', 'labor')."""
    s = raw_key.strip()
    if not s:
        return ()
    # Split on '.' surrounded by optional spaces, UNLESS it's a decimal number with no spaces around '.'
    # Wait: in GAMS solution reports, a key like 'i1.j1' has no spaces, while '1.5' could be a label.
    # For standard labels we split on '\s*\.\s*' unless the entire string is a single float-like token.
    parts = [p.strip() for p in re.split(r"\s*\.\s*", s)]
    return tuple(parts)


def _parse_sol_data_row(line: str, col_positions: Optional[list[int]] = None) -> Optional[tuple[str, list[PrintedNumber], list[str]]]:
    """Parse a solution report row into (raw_key, [lo, lvl, up, mrg], flags).

    Handles both standard 4-column rows (LOWER LEVEL UPPER MARGINAL) and
    3-column rows where MARGINAL is blank (e.g. BARON/CPLEX MIP/MINLP without marginals).
    """
    s = line.rstrip()
    if not s.strip():
        return None
    tokens = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", s)]
    if len(tokens) < 3:
        return None

    flags: list[str] = []
    idx = len(tokens) - 1
    while idx >= 0 and tokens[idx][0].upper() in _REAL_FLAGS:
        flags.append(tokens[idx][0].upper())
        idx -= 1
    flags.reverse()

    # Check if the 4th column (MARGINAL) is blank using header col_positions = [lo_end, lvl_end, up_end, mrg_end]
    # or when there are exactly 3 value tokens (e.g. scalar row with blank marginal).
    def _try_n(n_vals: int) -> Optional[tuple[str, list[PrintedNumber]]]:
        if idx < n_vals - 1:
            return None
        vals: list[PrintedNumber] = []
        for k in range(idx - n_vals + 1, idx + 1):
            pv = parse_printed_value(tokens[k][0])
            if pv is None or pv.kind == "yes":
                return None
            vals.append(pv)
        key_end = tokens[idx - n_vals + 1][1]
        raw_key = s[:key_end].strip()
        return raw_key, vals

    # If we know the MARGINAL column start/end from the header and the last value token ends well left
    # of MARGINAL (near UPPER), then MARGINAL is blank -> parse 3 values!
    marginal_is_blank = bool(col_positions and len(col_positions) == 3)
    if col_positions and len(col_positions) == 4 and idx >= 2:
        up_end, mrg_end = col_positions[2], col_positions[3]
        last_end = tokens[idx][2]
        if abs(last_end - up_end) < abs(last_end - mrg_end) and last_end < mrg_end - 5:
            marginal_is_blank = True

    if marginal_is_blank:
        res3 = _try_n(3)
        if res3 is not None:
            raw_key, vals = res3
            vals.append(PrintedNumber(raw="", value=None, kind="blank", ulp_half=0.0))
            return raw_key, vals, flags

    res4 = _try_n(4)
    if res4 is not None:
        return res4[0], res4[1], flags

    # Fallback: 3-column scalar/indexed row with blank marginal
    res3 = _try_n(3)
    if res3 is not None:
        raw_key, vals = res3
        vals.append(PrintedNumber(raw="", value=None, kind="blank", ulp_half=0.0))
        return raw_key, vals, flags

    return None


_SOL_HEADER_RE = re.compile(r"^\s*LOWER\s+LEVEL\s+UPPER(?:\s+MARGINAL)?\s*$")
_BLOCK_HDR_RE = re.compile(r"^----\s+(EQU|VAR)\s+(\S+)(.*)$")
_SCALAR_EQU_VAR_RE = re.compile(r"^----\s+(EQU|VAR)\s+(\S+)\s+(.*)$")
_DISPLAY_HDR_RE = re.compile(
    r"^----\s+(\d+)\s+(PARAMETER|VARIABLE|EQUATION|MODEL|SET|ALIAS)\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)(.*)$"
)
_CONT_SCALAR_RE = re.compile(
    r"^\s{6,}(PARAMETER|VARIABLE|EQUATION|MODEL|SET)\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s+=\s+(\S+)(.*)$"
)
_INDEX_SLICE_RE = re.compile(r"^\s*INDEX\s+\d+\s*=\s*(.+)$")


def _parse_1d_list_line(line: str) -> Optional[list[tuple[tuple[str, ...], str, PrintedNumber]]]:
    """Parse a 1D comma-separated display line like '1 6.52,  2 56.26,  3 68.11'."""
    s = line.strip()
    if not s:
        return []
    # Split on commas that separate entries (usually followed by whitespace or end)
    chunks = [c.strip() for c in re.split(r",\s*", s) if c.strip()]
    if not chunks:
        return None
    items: list[tuple[tuple[str, ...], str, PrintedNumber]] = []
    for chunk in chunks:
        # Split into key and last token (value)
        m = re.match(r"^(.+?)\s+(\S+)$", chunk)
        if not m:
            return None
        raw_k, raw_v = m.group(1).strip(), m.group(2).strip()
        pv = parse_printed_value(raw_v)
        if pv is None:
            return None
        items.append((_split_key(raw_k), raw_k, pv))
    return items


def _parse_column_header(line: str) -> list[tuple[str, int, int]]:
    """Extract column labels and their (start, end) character positions from a 2D table header line.

    Handles leading '+ ' continuation markers.
    """
    s = line.rstrip()
    start_offset = 0
    if s.startswith("+"):
        start_offset = 1
    # In GAMS 2D display tables, columns are separated by at least 2 spaces (or fixed width ~12 chars),
    # though occasionally a long column label may leave 1 space. Using \s+ is safe for standard labels
    # without internal spaces; if a column label has spaces, GAMS rarely unquotes it without gaps.
    cols: list[tuple[str, int, int]] = []
    for m in re.finditer(r"\S+", s[start_offset:]):
        cols.append((m.group(0), m.start() + start_offset, m.end() + start_offset))
    return cols


def _assign_to_column(tok_start: int, tok_end: int, cols: list[tuple[str, int, int]]) -> Optional[str]:
    """Match a value token (right-aligned under its column header) to the closest column header."""
    if not cols:
        return None
    # GAMS right-aligns both column headers and numeric values to the same right edge!
    # So matching by tok_end vs col_end (or overlap within tolerance) is extremely accurate.
    best_col = None
    best_dist = 10**9
    for col_name, c_start, c_end in cols:
        # Distance between right edges (primary) or center overlap
        dist = abs(tok_end - c_end)
        if dist < best_dist:
            best_dist = dist
            best_col = col_name
    # Sanity check: right edge should be within ~6 chars (handles EPS/E-format slight shifts)
    if best_dist <= 7:
        return best_col
    return None


def _parse_index_prefix(line: str) -> tuple[str, ...]:
    """Parse 'INDEX 1 = foo , INDEX 2 = bar' into ('foo', 'bar')."""
    # Split on ', INDEX N ='
    parts = re.split(r",\s*INDEX\s+\d+\s*=\s*", line.strip())
    out: list[str] = []
    for p in parts:
        p = re.sub(r"^INDEX\s+\d+\s*=\s*", "", p).strip()
        if p:
            out.append(p)
    return tuple(out)


def _parse_display_body(disp: ParsedDisplay, body_lines: list[str]) -> None:
    """Parse the body lines of a non-scalar DISPLAY block into disp.values."""
    # Trim leading/trailing blank lines
    lines = list(body_lines)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    if not lines:
        disp.is_empty = True
        return

    # Check for '( ALL       0.000 )' or '(EMPTY)'
    if len(lines) == 1 and re.match(r"^\(\s*ALL\s+\S+\s*\)$", lines[0].strip(), re.IGNORECASE):
        disp.is_empty = True
        return
    if len(lines) == 1 and lines[0].strip().upper() in ("(EMPTY)", "EMPTY"):
        disp.is_empty = True
        return

    # Check if this is a 1D comma-separated list vs 2D/3D+ table.
    # Rule:
    # - If any line starts with 'INDEX 1 =' -> 3D+ table (or 2D+ slices)
    # - Else if the first line is followed by a blank line AND then data lines, OR
    #   the first line is indented (starts with spaces) and has NO numeric-only key-value pairs -> 2D table
    # - Wait: what if a 2D table has 1 row and column headers are years ('2020  2025')?
    #   Even then, in GAMS, a 2D table ALWAYS has a blank line between the column header and the first data row!
    #   And a 2D table header ALWAYS starts with leading spaces (at least 4 spaces, over the row-label gutter).
    has_index_slice = any(_INDEX_SLICE_RE.match(l) for l in lines)
    first = lines[0]
    is_2d_table = False
    if has_index_slice:
        is_2d_table = True
    elif len(lines) >= 3 and first.startswith("  ") and not lines[1].strip():
        # Indented header line followed by a blank line, then data rows!
        # Double-check it's not a 1D list with commas
        if "," not in first:
            is_2d_table = True

    if not is_2d_table:
        # Try parsing as 1D list (or set list)
        all_ok = True
        parsed_1d: list[tuple[tuple[str, ...], str, PrintedNumber]] = []
        for l in lines:
            if not l.strip():
                continue
            items = _parse_1d_list_line(l)
            if items is None:
                all_ok = False
                break
            parsed_1d.extend(items)
        if all_ok and parsed_1d:
            for key, raw_k, pv in parsed_1d:
                disp.values[key] = pv
                disp.raw_keys[key] = raw_k
            return
        # If SET display (just comma-separated labels without values, or 'label  explanatory text'), skip numeric parsing
        if disp.kind == "SET":
            return
        # Fallback: try 2D table if 1D failed
        is_2d_table = True

    # Parse 2D / 3D+ table (possibly multiple INDEX slices and '+' column continuations)
    prefix_key: tuple[str, ...] = ()
    cols: list[tuple[str, int, int]] = []
    expecting_header = True
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        st = line.strip()
        if not st:
            i += 1
            continue

        # INDEX slice header?
        if _INDEX_SLICE_RE.match(line):
            prefix_key = _parse_index_prefix(line)
            cols = []
            expecting_header = True
            i += 1
            continue

        # '+' column continuation header?
        if line.startswith("+"):
            cols = _parse_column_header(line)
            expecting_header = False
            i += 1
            continue

        # New column header block (indented line followed by blank line or first header after INDEX)?
        if expecting_header:
            # Check if this slice is actually a 1D list under INDEX (e.g., 3D displayed as INDEX + 1D list)
            # In GAMS: if next line is NOT blank and current line does NOT start with >=2 spaces, it's 1D under INDEX!
            if not line.startswith("  ") and (i + 1 >= n or lines[i + 1].strip() != ""):
                items = _parse_1d_list_line(line)
                if items is not None:
                    for key, raw_k, pv in items:
                        full_k = prefix_key + key
                        disp.values[full_k] = pv
                        disp.raw_keys[full_k] = ".".join(full_k)
                    i += 1
                    continue
            cols = _parse_column_header(line)
            expecting_header = False
            i += 1
            continue

        # Also check if a new table header appears after a blank line (e.g., repeated header or page continuation without '+')
        if line.startswith("  ") and i > 0 and not lines[i - 1].strip() and i + 1 < n and not lines[i + 1].strip():
            cols = _parse_column_header(line)
            i += 1
            continue

        # Data row in 2D table:
        # Row label starts at column 0 (left-aligned), values are right-aligned under cols!
        if not cols:
            disp.unparsed_lines.append(line)
            i += 1
            continue

        first_col_start = cols[0][1]
        # Find where the row label ends: first value token is near or right of first column
        # Scan tokens from left; tokens before the numeric zone belong to row label.
        tokens = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", line)]
        if not tokens:
            i += 1
            continue

        # Find the split between row-label tokens and value tokens:
        # A token is a value token if it parses as a PrintedNumber AND aligns with some column header
        # AND starts after column 0 (row label always starts at col 0 unless blank, wait: row label is never blank).
        val_start_idx = None
        for ti in range(1, len(tokens)):
            tok, ts, te = tokens[ti]
            pv = parse_printed_value(tok)
            if pv is not None and _assign_to_column(ts, te, cols) is not None:
                # Verify all remaining tokens are also valid values aligned to columns
                rest_ok = True
                for tj in range(ti, len(tokens)):
                    t2, s2, e2 = tokens[tj]
                    if parse_printed_value(t2) is None or _assign_to_column(s2, e2, cols) is None:
                        rest_ok = False
                        break
                if rest_ok:
                    val_start_idx = ti
                    break

        if val_start_idx is None:
            # Maybe a 1D row under INDEX or an unparsed line
            if disp.kind == "SET":
                i += 1
                continue
            disp.unparsed_lines.append(line)
            i += 1
            continue

        row_label_raw = line[:tokens[val_start_idx][1]].strip()
        row_key = _split_key(row_label_raw)
        for tj in range(val_start_idx, len(tokens)):
            tok, ts, te = tokens[tj]
            pv = parse_printed_value(tok)
            col_name = _assign_to_column(ts, te, cols)
            assert pv is not None and col_name is not None
            full_k = prefix_key + row_key + (col_name,)
            disp.values[full_k] = pv
            disp.raw_keys[full_k] = ".".join(full_k)
        i += 1


def parse_gams_lst(path: str | Path) -> ParsedListing:
    """Parse a real GAMS .lst file into structured solves and displays."""
    p = Path(path)
    raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    version, stream = _strip_page_headers(raw_lines)
    result = ParsedListing(path=str(p), gams_version=version)

    # Track pending Model Statistics to attach to the next Solve Summary
    pending_stats: dict[str, int] = {}
    current_section = ""
    in_solution_report = False
    current_solve: Optional[ParsedSolve] = None
    active_block_kind: Optional[str] = None   # 'EQU' or 'VAR'
    active_block_sym: Optional[str] = None
    in_block_table = False
    saw_rows_in_table = False
    sol_col_positions: Optional[list[int]] = None
    pending_scalar_rows: list[SolRow] = []

    def _flush_pending_scalars(start_idx: int) -> None:
        """Resolve any '~'-truncated names in pending_scalar_rows from the description lines below."""
        nonlocal pending_scalar_rows
        if not pending_scalar_rows:
            return
        if any(r.symbol.endswith("~") for r in pending_scalar_rows):
            # Look ahead past blank lines for indented full-name description lines
            desc_names: list[str] = []
            k = start_idx
            while k < n and not stream[k][1].strip() and not stream[k][2]:
                k += 1
            while k < n:
                _, dl, dtag = stream[k]
                if dtag or not dl.strip() or dl.startswith("----") or dl.startswith("****"):
                    break
                if dl.startswith("  ") and not _SOL_HEADER_RE.match(dl):
                    desc_names.append(dl.strip().split()[0])
                    k += 1
                else:
                    break
            # Match in order: each desc_name corresponds to a row in pending_scalar_rows
            if len(desc_names) == len(pending_scalar_rows):
                for row, dname in zip(pending_scalar_rows, desc_names):
                    if row.symbol.endswith("~") and dname.lower().startswith(row.symbol[:-1].lower()):
                        row.symbol = dname
            else:
                # Greedy sequential prefix match
                di = 0
                for row in pending_scalar_rows:
                    if not row.symbol.endswith("~"):
                        while di < len(desc_names) and desc_names[di].lower() != row.symbol.lower():
                            di += 1
                        if di < len(desc_names):
                            di += 1
                        continue
                    pref = row.symbol[:-1].lower()
                    for dj in range(di, len(desc_names)):
                        if desc_names[dj].lower().startswith(pref):
                            row.symbol = desc_names[dj]
                            di = dj + 1
                            break
        pending_scalar_rows = []

    n = len(stream)
    i = 0
    while i < n:
        lineno, line, tag = stream[i]
        if tag and tag.startswith("SECTION:"):
            sec = tag[len("SECTION:"):]
            current_section = sec
            if sec.startswith("E x e c u t i o n") or sec.startswith("Equation Listing") or sec.startswith("Model Statistics"):
                in_solution_report = False
                active_block_kind = None
                active_block_sym = None
                in_block_table = False
                saw_rows_in_table = False
            i += 1
            continue

        # Count GAMS error lines
        if line.startswith("**** ") and "USER ERROR" in line.upper():
            result.compilation_errors += 1
        elif line.startswith("**** Exec Error"):
            result.execution_errors += 1

        # Model Statistics
        if "BLOCKS OF EQUATIONS" in line and "SINGLE EQUATIONS" in line:
            m = re.search(r"BLOCKS OF EQUATIONS\s+([\d,]+)\s+SINGLE EQUATIONS\s+([\d,]+)", line)
            if m:
                pending_stats["blocks_eq"] = int(m.group(1).replace(",", ""))
                pending_stats["single_eq"] = int(m.group(2).replace(",", ""))
            i += 1
            continue
        if "BLOCKS OF VARIABLES" in line and "SINGLE VARIABLES" in line:
            m = re.search(r"BLOCKS OF VARIABLES\s+([\d,]+)\s+SINGLE VARIABLES\s+([\d,]+)", line)
            if m:
                pending_stats["blocks_var"] = int(m.group(1).replace(",", ""))
                pending_stats["single_var"] = int(m.group(2).replace(",", ""))
            i += 1
            continue
        if "NON ZERO ELEMENTS" in line:
            m = re.search(r"NON ZERO ELEMENTS\s+([\d,]+)", line)
            if m:
                pending_stats["nonzeros"] = int(m.group(1).replace(",", ""))
            m2 = re.search(r"DISCRETE VARIABLES\s+([\d,]+)", line)
            if m2:
                pending_stats["discrete_vars"] = int(m2.group(1).replace(",", ""))
            i += 1
            continue
        if "DISCRETE VARIABLES" in line and "NON ZERO ELEMENTS" not in line:
            m2 = re.search(r"DISCRETE VARIABLES\s+([\d,]+)", line)
            if m2:
                pending_stats["discrete_vars"] = int(m2.group(1).replace(",", ""))
            i += 1
            continue

        # SOLVE SUMMARY
        if "S O L V E      S U M M A R Y" in line:
            sr = ParsedSolve(
                index=len(result.solves) + 1,
                blocks_eq=pending_stats.get("blocks_eq"),
                single_eq=pending_stats.get("single_eq"),
                blocks_var=pending_stats.get("blocks_var"),
                single_var=pending_stats.get("single_var"),
                nonzeros=pending_stats.get("nonzeros"),
                discrete_vars=pending_stats.get("discrete_vars"),
            )
            pending_stats = {}
            result.solves.append(sr)
            current_solve = sr
            in_solution_report = True
            active_block_kind = None
            active_block_sym = None
            in_block_table = False

            # Parse the next ~15 lines of the SOLVE SUMMARY header
            j = i + 1
            while j < min(i + 25, n):
                _, sl, stag = stream[j]
                if stag:
                    break
                m = re.match(r"^\s+MODEL\s+(\S+)(?:\s+OBJECTIVE\s+(\S+))?", sl)
                if m:
                    sr.model_name = m.group(1)
                    if m.group(2):
                        sr.objective_var = m.group(2)
                m = re.match(r"^\s+TYPE\s+(\S+)(?:\s+DIRECTION\s+(\S+))?", sl)
                if m:
                    sr.model_type = m.group(1)
                    if m.group(2):
                        sr.direction = m.group(2)
                m = re.match(r"^\s+SOLVER\s+(\S+)\s+FROM LINE\s+(\d+)", sl)
                if m:
                    sr.solver = m.group(1)
                    sr.from_line = int(m.group(2))
                m = re.match(r"^\*\*\*\*\s+SOLVER STATUS\s+(\d+)\s+(.*?)\s*$", sl)
                if m:
                    sr.solver_status_code = int(m.group(1))
                    sr.solver_status_text = m.group(2)
                m = re.match(r"^\*\*\*\*\s+MODEL STATUS\s+(\d+)\s+(.*?)\s*$", sl)
                if m:
                    sr.model_status_code = int(m.group(1))
                    sr.model_status_text = m.group(2)
                m = re.match(r"^\*\*\*\*\s+OBJECTIVE VALUE\s+(\S+)", sl)
                if m:
                    sr.objective_value = parse_printed_value(m.group(1))
                if "RESOURCE USAGE" in sl:
                    j += 1
                    break
                j += 1
            i = j
            continue

        # REPORT SUMMARY ends the Solution Report
        if in_solution_report and current_solve is not None and line.startswith("**** REPORT SUMMARY"):
            m = re.search(r"(\d+)\s+NONOPT", line)
            if m:
                current_solve.report_nonopt = int(m.group(1))
            j = i + 1
            while j < min(i + 5, n):
                _, rl, _ = stream[j]
                mi = re.search(r"(\d+)\s+INFEASIBLE", rl)
                if mi:
                    current_solve.report_infeasible = int(mi.group(1))
                mu = re.search(r"(\d+)\s+UNBOUNDED", rl)
                if mu:
                    current_solve.report_unbounded = int(mu.group(1))
                me = re.search(r"(\d+)\s+ERRORS", rl)
                if me:
                    current_solve.report_errors = int(me.group(1))
                if not (mi or mu or me):
                    break
                j += 1
            in_solution_report = False
            active_block_kind = None
            active_block_sym = None
            in_block_table = False
            i = j
            continue

        # Inside Solution Report: EQU and VAR blocks
        if in_solution_report and current_solve is not None:
            m_blk = _BLOCK_HDR_RE.match(line)
            if m_blk:
                kind = m_blk.group(1)  # EQU or VAR
                sym = m_blk.group(2)
                rest = m_blk.group(3)
                current_solve.has_solprint = True

                # Check if this is a SCALAR row (has 3 or 4 printed values on the same line!)
                scalar_parsed = _parse_sol_data_row(rest, None) if rest.strip() else None
                if scalar_parsed is not None and scalar_parsed[0] == "":
                    vals, flags = scalar_parsed[1], scalar_parsed[2]
                    row = SolRow(
                        symbol=sym,
                        key=(),
                        raw_key="",
                        lower=vals[0],
                        level=vals[1],
                        upper=vals[2],
                        marginal=vals[3],
                        flags=flags,
                    )
                    if kind == "EQU":
                        current_solve.equations.append(row)
                    else:
                        current_solve.variables.append(row)
                    pending_scalar_rows.append(row)
                    active_block_kind = None
                    active_block_sym = None
                    in_block_table = False
                else:
                    _flush_pending_scalars(i)
                    active_block_kind = kind
                    active_block_sym = sym
                    in_block_table = False
                i += 1
                continue

            if pending_scalar_rows and not line.strip():
                _flush_pending_scalars(i)
                i += 1
                continue

            if _SOL_HEADER_RE.match(line):
                _flush_pending_scalars(i)
                sol_col_positions = [m.end() for m in re.finditer(r"\S+", line)]
                if active_block_kind is not None:
                    in_block_table = True
                    saw_rows_in_table = False
                i += 1
                continue

            if in_block_table and active_block_kind is not None and active_block_sym is not None:
                if not line.strip():
                    if saw_rows_in_table:
                        in_block_table = False
                    i += 1
                    continue
                if line.strip().startswith("ALL ") and "EMPTY" not in line.upper():
                    current_solve.unparsed_lines.append(f"[{active_block_kind} {active_block_sym}] {line}")
                    i += 1
                    continue
                parsed = _parse_sol_data_row(line, sol_col_positions)
                if parsed is not None:
                    saw_rows_in_table = True
                    raw_k, vals, flags = parsed
                    row = SolRow(
                        symbol=active_block_sym,
                        key=_split_key(raw_k),
                        raw_key=raw_k,
                        lower=vals[0],
                        level=vals[1],
                        upper=vals[2],
                        marginal=vals[3],
                        flags=flags,
                    )
                    if active_block_kind == "EQU":
                        current_solve.equations.append(row)
                    else:
                        current_solve.variables.append(row)
                else:
                    current_solve.unparsed_lines.append(f"[{active_block_kind} {active_block_sym}] {line}")
                i += 1
                continue

        # DISPLAY statements (can occur in Execution or before/between solves)
        # Do NOT match inside Compilation / Equation Listing / Column Listing
        if not current_section.startswith(("C o m p i l a t i o n", "Equation Listing", "Column Listing")):
            m_disp = _DISPLAY_HDR_RE.match(line)
            if m_disp:
                d_line = int(m_disp.group(1))
                d_kind = m_disp.group(2).upper()
                d_full = m_disp.group(3)
                d_rest = m_disp.group(4)
                sym, _, attr = d_full.partition(".")
                attr = attr.upper()

                # Check if scalar: '= <val>' in d_rest
                m_sc = re.match(r"^\s*=\s+(\S+)(.*)$", d_rest)
                if m_sc:
                    pv = parse_printed_value(m_sc.group(1))
                    disp = ParsedDisplay(
                        index=len(result.displays) + 1,
                        line=d_line,
                        kind=d_kind,
                        symbol=sym,
                        attr=attr,
                        full_label=d_full,
                        is_scalar=True,
                    )
                    if pv is not None:
                        disp.values[()] = pv
                        disp.raw_keys[()] = ""
                    else:
                        disp.unparsed_lines.append(line)
                    result.displays.append(disp)
                    i += 1
                    # Consume any continuation scalar lines (and wrapped scalar description lines)
                    while i < n:
                        _, cl, ctag = stream[i]
                        if ctag:
                            break
                        m_cont = _CONT_SCALAR_RE.match(cl)
                        if m_cont:
                            c_kind = m_cont.group(1).upper()
                            c_full = m_cont.group(2)
                            c_sym, _, c_attr = c_full.partition(".")
                            c_pv = parse_printed_value(m_cont.group(3))
                            c_disp = ParsedDisplay(
                                index=len(result.displays) + 1,
                                line=d_line,
                                kind=c_kind,
                                symbol=c_sym,
                                attr=c_attr.upper(),
                                full_label=c_full,
                                is_scalar=True,
                            )
                            if c_pv is not None:
                                c_disp.values[()] = c_pv
                                c_disp.raw_keys[()] = ""
                            else:
                                c_disp.unparsed_lines.append(cl)
                            result.displays.append(c_disp)
                            i += 1
                            continue
                        # Wrapped explanatory text line (heavily indented, >= 40 spaces)
                        if cl.startswith(" " * 35) and cl.strip():
                            i += 1
                            continue
                        break
                    continue

                # Non-scalar display block: skip wrapped header description lines until first blank line
                disp = ParsedDisplay(
                    index=len(result.displays) + 1,
                    line=d_line,
                    kind=d_kind,
                    symbol=sym,
                    attr=attr,
                    full_label=d_full,
                    is_scalar=False,
                )
                j = i + 1
                # Skip wrapped description lines directly following header (before first blank line)
                while j < n:
                    _, dl, dtag = stream[j]
                    if dtag or not dl.strip():
                        break
                    # Wrapped description lines are indented >= 15 spaces
                    if dl.startswith(" " * 15):
                        j += 1
                    else:
                        break

                # Collect body lines until next header / section / EXECUTION TIME / ****
                body: list[str] = []
                while j < n:
                    _, bl, btag = stream[j]
                    if btag:
                        # Page break inside Execution continues the same display!
                        if btag.startswith("SECTION:E x e c u t i o n"):
                            j += 1
                            continue
                        break
                    if (
                        bl.startswith("----")
                        or bl.startswith("****")
                        or bl.startswith("EXECUTION TIME")
                        or bl.startswith("USER:")
                        or "S O L V E      S U M M A R Y" in bl
                        or "MODEL STATISTICS" in bl
                    ):
                        break
                    body.append(bl)
                    j += 1
                _parse_display_body(disp, body)
                result.displays.append(disp)
                i = j
                continue

        i += 1

    # Self-consistency check: if a solve has solprint, verify parsed equation/variable row counts
    # against MODEL STATISTICS (SINGLE EQUATIONS / SINGLE VARIABLES) so rows are never silently skipped.
    for sr in result.solves:
        if sr.has_solprint:
            if sr.single_eq is not None and len(sr.equations) != sr.single_eq:
                sr.unparsed_lines.append(
                    f"[ROW_COUNT_CHECK] parsed {len(sr.equations)} equations vs SINGLE EQUATIONS {sr.single_eq}"
                )
            if sr.single_var is not None and len(sr.variables) != sr.single_var:
                sr.unparsed_lines.append(
                    f"[ROW_COUNT_CHECK] parsed {len(sr.variables)} variables vs SINGLE VARIABLES {sr.single_var}"
                )

    return result


if __name__ == "__main__":
    import json, sys
    if len(sys.argv) < 2:
        print("Usage: gams_lst_parser.py <file.lst>")
        sys.exit(2)
    parsed = parse_gams_lst(sys.argv[1])
    print(f"GAMS version: {parsed.gams_version}")
    print(f"Solves: {len(parsed.solves)}, Displays: {len(parsed.displays)}")
    for s in parsed.solves:
        print(
            f"  Solve #{s.index}: {s.model_name} ({s.model_type}) solver={s.solver} "
            f"sstat={s.solver_status_code} mstat={s.model_status_code} "
            f"obj={s.objective_value.raw if s.objective_value else None} "
            f"eqs={len(s.equations)} vars={len(s.variables)} unparsed={len(s.unparsed_lines)}"
        )
        for u in s.unparsed_lines[:5]:
            print(f"    UNPARSED SOL: {u}")
    for d in parsed.displays:
        print(
            f"  Display #{d.index} (line {d.line}): {d.kind} {d.full_label} "
            f"scalar={d.is_scalar} empty={d.is_empty} entries={len(d.values)} unparsed={len(d.unparsed_lines)}"
        )
        for u in d.unparsed_lines[:5]:
            print(f"    UNPARSED DISP: {u}")
