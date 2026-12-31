"""Custom country SAM Excel template generator and plain-English validator."""

from __future__ import annotations

import difflib
import importlib.util
import io
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional, Sequence

from opengams.errors import OpenGAMSError
from opengams.gdx import excel
from opengams.gdx.model import fold_label, is_eps

REQUIRED_SHEETS: tuple[str, ...] = ("Accounts", "SAM", "Macro Metadata")
_EXCEL_ERRORS = {"#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A"}
_SUMMARY_LABELS = {"total", "totals", "sum", "grand total", "row total", "col total"}
_VALID_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]{0,31}$")

# Account categories where negative SAM entries are economically valid
ALLOW_NEGATIVE_CATEGORIES = frozenset({
    "saving_investment",
    "savings",
    "investment",
    "tax",
    "taxes",
    "subsidy",
    "stock_change",
    "inventory",
    "rest_of_world",
})

# Account categories where negative SAM entries are NOT expected
DISALLOW_NEGATIVE_CATEGORIES = frozenset({
    "activity",
    "activities",
    "commodity",
    "commodities",
    "factor",
    "factors",
    "household",
    "households",
    "government",
    "enterprise",
    "enterprises",
})

# Account code prefixes/tokens recognized as saving/tax/stock-change/ROW if category is absent
_ALLOW_NEGATIVE_CODE_PATTERNS = (
    re.compile(r"(?:^|[_\-])(?:sav|s[\-_]i|sav[\-_]inv|inv|saving|savings|inv[\-_]sav)(?:$|[_\-])", re.IGNORECASE),
    re.compile(r"(?:^|[_\-])(?:tax|tx|subsidy|sub|tariff|duty)(?:$|[_\-])", re.IGNORECASE),
    re.compile(r"(?:^|[_\-])(?:dstk|stock|stocks|dstock|inv[\-_]chg|chg[\-_]inv)(?:$|[_\-])", re.IGNORECASE),
    re.compile(r"^(?:row|rest[\-_]of[\-_]world|foreign|ext)$", re.IGNORECASE),
)

# The tables of a bridge workbook, with the numbers of row and column labels that MANAGE-WB gives them
_BRIDGE_SYMBOLS = {
    name.lower(): (rdim, cdim)
    for rdim, cdim, names in (
        (1, 0, "is e debt l cap lnd natres inv ginv adpinv stb row nrgFac cohorts BaseYear GTAPVersion defPar EnTPar PhiRDtoes Supfgrowth"),
        (2, 0, "mapaGTAP mapcGTAP maptax mapis mapaagr"),
        (0, 1, "sigmacNest0"),
        (1, 1, "mapkNestShr subselas fmNest fmNestPar SAM0 comPar othpar labor0 emiInventory_OFF nutCont macc"),
        (2, 1, "pnest powerMix GHGMitigation regparIncomeCDE GDPComp xfmSupDistrInst"),
        (1, 2, "actPar hohPar"),
        (3, 1, "energyProj"),
    )
    for name in names.split()
}
# What inc/Base.inc loads from it; without one of them the model stops
_BRIDGE_NEEDED = (
    "is mapis inv ginv adpinv stb row debt nrgFac e l cap lnd natres cohorts maptax mapaagr mapkNestShr sigmacNest0 "
    "pnest subselas defPar actPar comPar hohPar othpar labor0 SAM0 GDPComp BaseYear"
).split()
# Lists in which column ``n`` has to name accounts of the model (the set ``is``)
_BRIDGE_ACCOUNT_LISTS = (
    ("mapis", 1), ("inv", 0), ("ginv", 0), ("adpinv", 0), ("stb", 0), ("row", 0), ("debt", 0), ("nrgFac", 0), ("e", 0),
    ("l", 0), ("cap", 0), ("lnd", 0), ("natres", 0), ("maptax", 1), ("mapaagr", 1), ("actPar", 0), ("comPar", 0),
    ("hohPar", 0),
)
_BRIDGE_PREFIXES = {
    "a-": "activity", "c-": "product", "f-": "factor", "h-": "household", "g-": "government", "e-": "enterprise",
}
BRIDGE_CHECKED = (
    "every sheet that MANAGE-WB needs is there, it reads every number in the tables, the account names agree with the lists in the "
    "sheets Sets and Maps, and every account of the sheet SAM balances"
)
BRIDGE_NOT_CHECKED = (
    "the signs in the SAM, whether the other sheets (labor, elasticities, growth, energy, emissions) fit your country, "
    "and whether the model can be solved with these data"
)
SMALL_FORM = (
    "This is the small form (sheets Accounts, SAM and Macro Metadata). MANAGE-WB cannot read it: it needs a bridge "
    "workbook, which has a sheet 'Layout'. To get one to fill in: opengams manage sam-template PROJECT/inputs/my_sam.xlsx, "
    "with your project folder as PROJECT."
)

_TRUE_TOKENS = {"yes", "y", "true", "1", "allow", "allowed"}
_FALSE_TOKENS = {"no", "n", "false", "0", "disallow", "disallowed"}


@dataclass
class SamIssue:
    """One plain-English validation issue found in a custom SAM workbook."""

    severity: str  # "error" | "warning"
    code: str
    sheet: str
    location: str
    account: Optional[str] = None
    message: str = ""
    suggestion: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SamValidationReport:
    """Plain-English validation report for a custom country SAM workbook."""

    valid: bool
    path: str
    country_code: Optional[str] = None
    account_count: int = 0
    accounts: list[str] = field(default_factory=list)
    total_transactions: float = 0.0
    max_imbalance: float = 0.0
    balance_tol: float = 1e-4
    workbook_type: str = "custom_sam"
    issues: list[SamIssue] = field(default_factory=list)
    base_year: Optional[int] = None

    @property
    def errors(self) -> list[SamIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[SamIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def summary(self) -> str:
        """What the check covers, and what it does not."""
        if not self.valid:
            return f"{len(self.errors)} error(s) found."
        if self.workbook_type == "manage_bridge":
            return f"Checked: {BRIDGE_CHECKED}. Not checked: {BRIDGE_NOT_CHECKED}."
        return "Every account balances and all entries are valid."

    def format_text(self) -> str:
        kind = "type=manage_bridge, " if self.workbook_type == "manage_bridge" else ""
        lines = [
            f"SAM Validation: {'PASS' if self.valid else 'FAIL'} — {self.path} "
            f"({kind}country={self.country_code or 'unknown'}, accounts={self.account_count}, "
            f"max imbalance={self.max_imbalance:.6g}, tol={self.balance_tol:.1e})"
        ]
        if self.valid:
            lines.append(self.summary)
        for idx, issue in enumerate(self.issues, start=1):
            tag = "ERROR" if issue.severity == "error" else "WARNING"
            lines.append(f"  {idx}. [{tag}] {issue.location}: {issue.message}")
            if issue.suggestion:
                lines.append(f"     How to fix: {issue.suggestion}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "path": self.path,
            "workbook_type": self.workbook_type,
            "country_code": self.country_code,
            "account_count": self.account_count,
            "accounts": list(self.accounts),
            "total_transactions": self.total_transactions,
            "max_imbalance": self.max_imbalance,
            "balance_tol": self.balance_tol,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "base_year": self.base_year,
            "summary": self.summary,
            "issues": [i.to_dict() for i in self.issues],
        }


def _require_openpyxl() -> Any:
    if importlib.util.find_spec("openpyxl") is None:
        raise OpenGAMSError(
            "openpyxl is required to create or validate Excel SAM workbooks. "
            "Install it with: pip install \"opengams[excel]\""
        )
    import openpyxl

    return openpyxl


def _col_letter(col_idx: int) -> str:
    """Convert 1-based column index to Excel column letters (1 -> A, 27 -> AA)."""
    out = []
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _cell_ref(sheet: str, row: int, col: int) -> str:
    return f"{sheet}!{_col_letter(col)}{row}"


def _clean_label(raw: Any) -> str:
    if raw is None:
        return ""
    return str(raw).strip()


def _account_allows_negative(code: str, category: Optional[str], explicit_flag: Optional[bool]) -> bool:
    if explicit_flag is True:
        return True
    if explicit_flag is False:
        return False
    if category:
        norm = category.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in ALLOW_NEGATIVE_CATEGORIES:
            return True
        if norm in DISALLOW_NEGATIVE_CATEGORIES:
            return False
    return any(pat.search(code) for pat in _ALLOW_NEGATIVE_CODE_PATTERNS)


def create_sam_template(
    output_path: str | Path,
    *,
    country_code: str = "NEW",
    country_name: str = "New Country",
    base_year: int = 2020,
    currency_unit: str = "Millions of local currency",
    sectors: Sequence[str] = ("agr", "ind", "srv"),
    overwrite: bool = False,
) -> Path:
    """Generate a clean, balanced, well-documented starter `.xlsx` SAM workbook.

    Includes four sheets:
      - ``Instructions``: plain-English guide for economists
      - ``Macro Metadata``: country code, base year, currency unit, scaling metadata
      - ``Accounts``: account directory with categories and sign rules
      - ``SAM``: balanced starter Social Accounting Matrix ready to edit
    """
    code_clean = str(country_code).strip().upper()
    if not code_clean or not _VALID_CODE_RE.match(code_clean):
        raise OpenGAMSError(
            f"Invalid country_code {country_code!r}: use letters, digits, underscores, or hyphens."
        )
    clean_sectors: list[str] = []
    seen_sec: set[str] = set()
    for sec in sectors:
        s = str(sec).strip().lower()
        if not s or not _VALID_CODE_RE.match(s):
            raise OpenGAMSError(
                f"Invalid sector code {sec!r}: use short identifiers starting with a letter."
            )
        if s in seen_sec:
            raise OpenGAMSError(f"Duplicate sector code {s!r} in sectors list.")
        seen_sec.add(s)
        clean_sectors.append(s)
    if not clean_sectors:
        raise OpenGAMSError("At least one sector is required to create a SAM template.")

    excel.check_excel_output(str(output_path))
    openpyxl = _require_openpyxl()
    from openpyxl.styles import Alignment, Font, PatternFill

    out_path = Path(output_path)
    exists_message = f"{out_path} already exists; pass --force to overwrite it"
    if not overwrite and os.path.lexists(out_path):  # it may hold the user's own SAM
        raise OpenGAMSError(exists_message)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Build account list: activities, commodities, factors, institutions, taxes, savings, stock, ROW
    accounts: list[tuple[str, str, str, str]] = []
    for s in clean_sectors:
        accounts.append((f"a_{s}", "activity", f"Production activity: {s}", "no"))
    for s in clean_sectors:
        accounts.append((f"c_{s}", "commodity", f"Marketed commodity: {s}", "no"))
    accounts.extend([
        ("f_lab", "factor", "Labor factor income", "no"),
        ("f_cap", "factor", "Capital factor income", "no"),
        ("hhd", "household", "Households", "no"),
        ("gov", "government", "Government", "no"),
        ("tax_ind", "tax", "Indirect production and product taxes (negative allowed for subsidies)", "yes"),
        ("tax_dir", "tax", "Direct income taxes (negative allowed for net tax credits)", "yes"),
        ("sav_inv", "saving_investment", "Savings and investment account (negative allowed for dissaving)", "yes"),
        ("dstk", "stock_change", "Changes in inventories/stocks (negative allowed for stock drawdown)", "yes"),
        ("row", "rest_of_world", "Rest of World / external account (negative allowed for net transfers)", "yes"),
    ])

    acct_codes = [a[0] for a in accounts]
    n_sec = len(clean_sectors)

    # Populate a genuinely balanced synthetic starter SAM (row = receipt, col = expenditure)
    flows: dict[tuple[str, str], float] = {}
    for s in clean_sectors:
        a = f"a_{s}"
        c = f"c_{s}"
        # Activity a_s: receipts = domestic supply to c_s (100); outlays = intermed(30)+lab(40)+cap(25)+tax(5)
        flows[(a, c)] = 100.0
        flows[(c, a)] = 30.0
        flows[("f_lab", a)] = 40.0
        flows[("f_cap", a)] = 25.0
        flows[("tax_ind", a)] = 5.0
        # Commodity c_s: supply = a_s(100) + imports(20) + commodity tax(5) = 125
        # demand = intermed(30) + hhd(55) + gov(10) + investment(11) + stock(1) + exports(18) = 125
        flows[("row", c)] = 20.0
        flows[("tax_ind", c)] = 5.0
        flows[(c, "hhd")] = 55.0
        flows[(c, "gov")] = 10.0
        flows[(c, "sav_inv")] = 11.0
        flows[(c, "dstk")] = 1.0
        flows[(c, "row")] = 18.0

    # Factors -> households
    flows[("hhd", "f_lab")] = 40.0 * n_sec
    flows[("hhd", "f_cap")] = 25.0 * n_sec
    # Taxes -> government
    flows[("gov", "tax_ind")] = 10.0 * n_sec
    flows[("tax_dir", "hhd")] = 5.0 * n_sec
    flows[("gov", "tax_dir")] = 5.0 * n_sec
    # Savings -> sav_inv
    flows[("sav_inv", "hhd")] = 5.0 * n_sec
    flows[("sav_inv", "gov")] = 5.0 * n_sec
    flows[("sav_inv", "row")] = 2.0 * n_sec
    # Stock financing
    flows[("dstk", "sav_inv")] = 1.0 * n_sec

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    title_font = Font(size=13, bold=True, color="1E3A5F")
    bold_font = Font(bold=True)

    # Sheet 1: Instructions
    ws_inst = wb.active
    ws_inst.title = "Instructions"
    instructions_rows = [
        ["OpenGAMS Custom Country SAM Starter Template"],
        [""],
        ["How to use this workbook:"],
        ["1. Edit 'Macro Metadata' with your country code, base year, and currency units."],
        ["2. Review or customize your sectors and accounts in the 'Accounts' sheet."],
        ["   Every account listed in 'SAM' must appear in 'Accounts' with a valid category."],
        ["3. Enter your national Social Accounting Matrix values in the 'SAM' sheet."],
        ["   - Rows represent RECEIPTS (incomes)."],
        ["   - Columns represent EXPENDITURES (payments)."],
        ["   - Every account's row total MUST equal its column total (within tolerance)."],
        ["4. Sign rules:"],
        ["   - Output, intermediate inputs, factor payments, and consumption must be non-negative."],
        ["   - Negative entries are allowed ONLY for savings/investment, taxes/subsidies, stock changes,"],
        ["     or rest-of-world net transfers (marked allow_negative = yes on the Accounts sheet)."],
        ["5. Avoid leaving uncalculated Excel formulas or text notes inside the numeric SAM grid."],
        ["6. Validate your workbook before running a model using:"],
        ["   opengams manage sam-check <path-to-this-file.xlsx>"],
        [""],
        ["Note: Starter values in this file are balanced synthetic placeholders for illustration only."],
        ["This template is provided by OpenGAMS (independent open-source software)."],
    ]
    for r_idx, row in enumerate(instructions_rows, start=1):
        cell = ws_inst.cell(row=r_idx, column=1, value=row[0])
        if r_idx == 1:
            cell.font = title_font
        elif r_idx in (3, 11):
            cell.font = bold_font
    ws_inst.column_dimensions["A"].width = 96

    # Sheet 2: Macro Metadata
    ws_meta = wb.create_sheet(title="Macro Metadata")
    meta_rows = [
        ["Field", "Value", "Notes"],
        ["country_code", code_clean, "Short ISO3 or custom country identifier (e.g. SYN, NEW)"],
        ["country_name", str(country_name), "Human-readable country name for reports"],
        ["base_year", int(base_year), "Base year of the Social Accounting Matrix"],
        ["currency_unit", str(currency_unit), "Units of SAM monetary values"],
        ["scale_factor", 1.0, "Optional numeric multiplier (default 1.0)"],
        ["notes", "Starter balanced placeholder SAM; replace with country data.", "Optional documentation"],
    ]
    for r_idx, row in enumerate(meta_rows, start=1):
        for c_idx, val in enumerate(row, start=1):
            cell = ws_meta.cell(row=r_idx, column=c_idx, value=val)
            if r_idx == 1:
                cell.fill = header_fill
                cell.font = header_font
    ws_meta.freeze_panes = "A2"
    ws_meta.column_dimensions["A"].width = 20
    ws_meta.column_dimensions["B"].width = 40
    ws_meta.column_dimensions["C"].width = 58

    # Sheet 3: Accounts
    ws_acct = wb.create_sheet(title="Accounts")
    acct_headers = ["code", "category", "description", "allow_negative"]
    for c_idx, h in enumerate(acct_headers, start=1):
        cell = ws_acct.cell(row=1, column=c_idx, value=h)
        cell.fill = header_fill
        cell.font = header_font
    for r_idx, row in enumerate(accounts, start=2):
        for c_idx, val in enumerate(row, start=1):
            ws_acct.cell(row=r_idx, column=c_idx, value=val)
    ws_acct.freeze_panes = "A2"
    ws_acct.column_dimensions["A"].width = 16
    ws_acct.column_dimensions["B"].width = 22
    ws_acct.column_dimensions["C"].width = 56
    ws_acct.column_dimensions["D"].width = 16

    # Sheet 4: SAM matrix
    ws_sam = wb.create_sheet(title="SAM")
    corner = ws_sam.cell(row=1, column=1, value="Account")
    corner.fill = header_fill
    corner.font = header_font
    for idx, code in enumerate(acct_codes, start=2):
        ch = ws_sam.cell(row=1, column=idx, value=code)
        ch.fill = header_fill
        ch.font = header_font
        ch.alignment = Alignment(horizontal="right")
        rh = ws_sam.cell(row=idx, column=1, value=code)
        rh.font = bold_font

    for r_idx, r_code in enumerate(acct_codes, start=2):
        for c_idx, c_code in enumerate(acct_codes, start=2):
            val = flows.get((r_code, c_code))
            if val is not None:
                cell = ws_sam.cell(row=r_idx, column=c_idx, value=val)
                cell.number_format = "#,##0.00"

    ws_sam.freeze_panes = "B2"
    ws_sam.column_dimensions["A"].width = 16
    for idx in range(2, len(acct_codes) + 2):
        ws_sam.column_dimensions[_col_letter(idx)].width = 12

    if overwrite:
        wb.save(out_path)
        return out_path
    data = io.BytesIO()
    wb.save(data)
    try:
        out = open(out_path, "xb")  # the check above can miss a file, or one that was made since
    except FileExistsError as exc:
        raise OpenGAMSError(exists_message) from exc
    with out:  # no cleanup on failure: by then the path may hold someone else's file
        out.write(data.getvalue())
    return out_path


_ROUNDING = 1e-4  # of the total of an account: published tables are rounded


class _Notes(excel._Notes):
    """What gdxxrw has to say about a workbook, kept for the report instead of logged."""

    def notice(self, message: str) -> None:
        # Empty optional tables are valid. _check_unread checks the individual amounts.
        pass

    def warn(self, message: str) -> None:
        self.append(message)


def _bridge_command() -> Any:
    """The command with which the model reads a bridge workbook (inc/opt.inc)."""
    return excel._parse("gdxxrw i=bridge.xlsx o=bridge.gdx dSetText=Yes index=Layout!B4 MaxDupeErrors=100", str)


def _read_tables(book: Any, entries: Sequence[Any], notes: _Notes) -> tuple[dict[str, dict], dict[str, dict], set]:
    """Read tables as the model does: ``{table: {labels: value}}``, ``{table: {labels: cell}}`` and the cells whose labels were used before."""
    cells: list[tuple[Any, tuple[str, ...], int, int]] = []
    symbols = {symbol.name.lower(): symbol.records for symbol in excel._symbols(book, _bridge_command(), list(entries), notes, cells)}
    places: dict[str, dict] = {name: {} for name in symbols}
    repeated = set()
    for entry, key, *cell in cells:
        if places[entry.name.lower()].setdefault(tuple(map(fold_label, key)), cell) != cell:  # the first one counts
            repeated.add((book.sheet(excel._range(entry.opts["rng"])[0]).name, *cell))
    return symbols, places, repeated


def read_base_year(path: Path) -> Optional[int]:
    """The year in the table BaseYear of a bridge workbook."""
    book, command = excel._Book(str(path)), _bridge_command()
    excel._index(book, command.opts["index"], command, _Notes())
    years = _read_tables(book, [entry for entry in command.entries if entry.name.lower() == "baseyear"], _Notes())[0].get("baseyear", ())
    return int(year) if len(years) == 1 and (year := next(iter(years))[0]).isdigit() else None


def _check_layout(book: Any, error: Any, notes: _Notes) -> list[Any]:
    """The tables that the sheet Layout lists, after a check of the cells that describe them."""
    sheet = book.sheet("Layout")
    heads = {_clean_label(sheet.values.get((4, column))).lower(): column for column in range(5, 9)}
    columns = {head: heads[head] for head in ("rdim", "cdim", "dim") if head in heads}
    rows = {_clean_label(sheet.values.get((r, 3))).lower(): r for r, c in sorted(sheet.values) if r > 4 and c == 2}
    fine = True
    for row in rows.values():
        for head, column in columns.items():
            value = sheet.values.get((row, column))
            if value is not None and not (isinstance(value, (int, float)) and 0 <= value <= 20 and value == int(value)):
                fine = False
                error("layout_cell", "Layout", _cell_ref("Layout", row, column),
                      f"'{head}' has to be a small whole number; the cell holds {value!r}.", "Type the number, or leave the cell blank.")
        try:
            excel._range(_clean_label(sheet.values.get((row, 4))))
        except OpenGAMSError:
            fine = False
            error("layout_cell", "Layout", _cell_ref("Layout", row, 4), f"The cell holds {sheet.values[row, 4]!r}, which is not the place of a table.",
                  "Type the sheet and the first cell, as in SAM!A1.")
    if not fine:
        return []
    command = _bridge_command()
    excel._index(book, command.opts["index"], command, notes)
    for entry in command.entries:
        row = rows[entry.name.lower()]
        if "rng" not in entry.opts:
            error("layout_cell", "Layout", _cell_ref("Layout", row, 4), f"The place of '{entry.name}' is missing.",
                  "Type the sheet and the first cell, as in SAM!A1.")
        wanted = _BRIDGE_SYMBOLS.get(entry.name.lower())
        try:
            given: Any = excel._dimensions(entry)
        except OpenGAMSError:
            given = None
        if given is None or wanted and sum(given) != sum(wanted):
            wrong = [columns[head] for n, head in enumerate(("rdim", "cdim")) if head in columns and given and wanted and given[n] != wanted[n]]
            error("layout_cell", "Layout", _cell_ref("Layout", row, (wrong or [5])[0]),
                  f"The numbers of label columns (rdim) and label rows (cdim) do not fit the table '{entry.name}'.",
                  f"Type rdim {wanted[0]} and cdim {wanted[1]}, and leave dim blank." if wanted else "Make dim the sum of rdim and cdim.")
    return command.entries


def _check_unread(book: Any, entries: Sequence[Any], symbols: Any, places: Any, repeated: set, issues: list[SamIssue]) -> None:
    """Numbers that the model does not read: an error if they belong to a table, else (a note, a total) a warning."""
    tables = defaultdict(list)
    for entry in entries:
        tables[book.sheet(excel._range(entry.opts["rng"])[0]).name].append(entry)
    accounts = {fold_label(label) for key in symbols.get("is", ()) for label in key}
    for name, on_sheet in tables.items():
        values = book.sheet(name).values
        read = {tuple(cell) for entry in on_sheet for cell in places[entry.name.lower()].values()}
        lost, beside = [], set()
        for entry in sorted(on_sheet, key=lambda entry: entry.kind == "par"):  # first the lists: their labels can be numbers
            _, top, left, last_row, last_column = excel._range(entry.opts["rng"])
            rdim, cdim = excel._dimensions(entry)
            known = accounts.union(*places[entry.name.lower()])
            skip = entry.opts.get("skipempty", 1)
            rows = excel._within(values, top + cdim, last_row, 0, range(left, left + rdim), skip) if rdim else [top]
            columns = excel._within(values, left + rdim, last_column, 1, range(top, top + cdim), skip) if cdim else [left + rdim]
            if entry.kind != "par":
                if rdim and last_row is None:
                    end_row = max(rows, default=top + cdim - 1) + skip + 1
                    first = min(((r, c) for r, c in values if r > end_row and left <= c < left + rdim), default=None)
                    if first:
                        issues.append(SamIssue(
                            "warning", "unread_label", name, _cell_ref(name, *first), None,
                            f"MANAGE-WB stopped at empty rows in {entry.name}. Row {first[0]} is the first label not read.",
                            "Remove the empty rows or give an end cell in Layout.",
                        ))
                read.update((r, c) for r in (*range(top, top + cdim), *rows) for c in (*range(left, left + rdim), *columns))
                continue
            end = max(rows, default=top + cdim - 1), max(columns, default=left + rdim - 1)

            def belongs(row: int, column: int) -> bool:
                outside = [[(row, c) for c in range(left, left + rdim)]] * (row not in rows)
                outside += [[(r, column) for r in range(top, top + cdim)]] * (column not in columns)
                for place in outside:
                    labels = [label for cell in place if (label := fold_label(excel._label(values.get(cell))))]
                    if known.issuperset(labels) if labels else row <= end[0] + 1 and column <= end[1] + 1:
                        return True
                return (name, row, column) in repeated

            for (row, column), value in values.items():
                if (
                    isinstance(value, (int, float)) and value and value is not True and (row, column) not in read and row >= top + cdim
                    and column >= left + rdim and row <= (last_row or row) and column <= (last_column or column)
                ):
                    (lost.append if belongs(row, column) else beside.add)((row, column))
        for severity, found, advice in (
            ("error", set(lost), "Each needs its own labels in the first row(s) and column(s), without empty rows or columns in between."),
            ("warning", beside.difference(lost), "This is fine for a note or a total. A number of the table has to stand in it, with its labels."),
        ):
            if found:
                first = sorted(found)[:5]
                text = ", ".join(f"{_cell_ref(name, *cell)} = {values[cell]:.10g}" for cell in first) + ", ..." * (len(found) > 5)
                issues.append(SamIssue(
                    severity, "unread_number", name, _cell_ref(name, *first[0]), None,
                    f"MANAGE-WB does not read {len(found)} number(s) of this sheet: {text}.", advice,
                ))


def _validate_bridge_workbook(path: Path, balance_tol: Optional[float], options: Mapping[str, Any],
                              book: excel._Book | None = None) -> SamValidationReport:
    """Check a MANAGE-WB bridge workbook against what ``inc/Base.inc`` of the model stops at."""
    issues: list[SamIssue] = []
    named = re.search(r"BaseBridge_([A-Za-z0-9-]+?)(?:_|$)", path.stem, re.IGNORECASE)
    report = SamValidationReport(
        valid=False, path=str(path), country_code=named.group(1) if named else None,
        balance_tol=balance_tol or 0.0, workbook_type="manage_bridge", issues=issues,
    )

    def error(code: str, sheet: str, location: str, message: str, suggestion: str, account: Optional[str] = None) -> None:
        issues.append(SamIssue("error", code, sheet, location, account, message, suggestion))

    try:
        book = book or excel._Book(str(path))
        if not book.sheet("Layout").values:
            error("empty_layout_sheet", "Layout", "Layout!A1", f"MANAGE-WB bridge workbook '{path.name}' has an empty 'Layout' sheet.",
                  "Copy the sheet 'Layout' from a bridge workbook that MANAGE-WB made.")
            return report
        notes = _Notes()
        entries = _check_layout(book, error, notes)
        if issues:
            return report
        symbols, places, repeated = _read_tables(book, entries, notes)
    except (OpenGAMSError, OSError, KeyError, ValueError, IndexError, TypeError) as exc:
        if not issues:
            error("unreadable_bridge", "Layout", "Layout", f"MANAGE-WB cannot read the workbook: {exc}",
                  "Compare the sheet 'Layout' and the sheets it names with a workbook from: opengams manage sam-template")
        return report

    tops: dict[str, tuple[str, str]] = {}
    for entry in entries:
        sheet_name, top, left = excel._range(entry.opts["rng"])[:3]
        tops.setdefault(entry.name.lower(), ((sheet := book.sheet(sheet_name)).name, _cell_ref(sheet.name, top, left)))

    def place(symbol: str) -> tuple[str, str]:
        return tops.get(symbol.lower(), ("Layout", "Layout"))

    _check_unread(book, entries, symbols, places, repeated, issues)
    missing = [name for name in _BRIDGE_NEEDED if name.lower() not in symbols]
    for name in missing:
        error("missing_symbol", "Layout", "Layout", f"The list or table '{name}' is missing, and MANAGE-WB stops without it.",
              f"Add the sheet that holds '{name}', and its line in the sheet 'Layout'.")
    for message in notes:
        if not message.startswith("index: no sheet") and " duplicate record(s)" not in message:  # reported where they matter
            error("unreadable_cell", *place(message.partition(":")[0]), f"MANAGE-WB does not read what the cell shows: {message}.",
                  "Type a number, or leave the cell blank for zero. Paste values instead of formulas.")
    if missing:
        return report

    accounts = {fold_label(key[0]): key[0] for key in symbols["is"]}

    def similar(name: str, names: Any) -> str:
        close = difflib.get_close_matches(name.lower(), [n.lower() for n in names], 1)
        return f" Did you mean '{close[0]}'?" if close else ""

    for symbol, column in _BRIDGE_ACCOUNT_LISTS:
        for name in sorted({key[column] for key in symbols[symbol.lower()]}):
            if fold_label(name) not in accounts:
                sheet_name, location = place(symbol)
                error("unknown_account", sheet_name, f"{location} ('{name}')",
                      f"'{symbol}' names the account '{name}', which is not in the list 'is' ({place('is')[1]}).",
                      f"Correct the name, or add it to the list 'is'.{similar(name, accounts)}", name)
    for prefix, meaning in _BRIDGE_PREFIXES.items():
        if not any(name.startswith(prefix) for name in accounts):
            error("missing_account", *place("is"), f"There is no {meaning}: no account in 'is' starts with '{prefix}'.",
                  f"Add the {meaning} account; its name has to start with '{prefix}'.")
    grouped = Counter(fold_label(key[1]) for key in symbols["mapaagr"])
    kinds = Counter(fold_label(key[0]) for name in ("l", "cap", "lnd", "natres") for key in symbols[name])
    for low, name in accounts.items():
        if low.startswith("a-") and grouped[low] != 1:
            error("unmapped_account", *place("mapaagr"), f"The activity '{name}' is in {grouped[low]} groups of 'mapaagr' instead of one.",
                  "Give each activity exactly one group.", name)
        if low.startswith("f-") and low != "f-top" and kinds[low] != 1:
            error("unmapped_account", *place("l"), f"The factor '{name}' is in {kinds[low]} of the lists 'l' (labor), 'cap', 'lnd' and 'natres' instead of one.",
                  "Put each factor in exactly one of these lists.", name)
    years = [key[0] for key in symbols["baseyear"]]
    if len(years) == 1 and years[0].isdigit():
        report.base_year = int(years[0])
    else:
        error("base_year", *place("BaseYear"), f"'BaseYear' has to hold one year; it holds: {', '.join(years) or 'nothing'}.",
              "Type the year of your SAM.")

    _check_bridge_sam(symbols, places["sam0"], place, balance_tol, options, report, error, similar)
    report.valid = not report.errors
    return report


def _check_bridge_sam(
    symbols: dict[str, dict[tuple[str, ...], Any]], cells: dict[tuple[str, ...], tuple[int, int]], place: Any,
    balance_tol: Optional[float], options: Mapping[str, Any], report: SamValidationReport, error: Any, similar: Any,
) -> None:
    sheet = place("SAM0")[0]
    flows = {key: value for key, value in symbols["sam0"].items() if math.isfinite(value) and not is_eps(value)}
    display = {fold_label(name): name for key in symbols["sam0"] for name in key}
    report.accounts = list(display.values())
    report.account_count = len(display)
    report.total_transactions = math.fsum(map(abs, flows.values()))
    if not display:
        error("empty_sam", sheet, sheet, f"The sheet '{sheet}' holds no SAM.", "Fill in the SAM, with the account names in the first row and column.")
        return

    def location(name: str) -> str:
        row = next((cell[0] for key, cell in cells.items() if key[0] == name), None)
        column = next((cell[1] for key, cell in cells.items() if key[1] == name), None)
        found = [f"row {row}"] * (row is not None) + [f"column {_col_letter(column or 1)}"] * (column is not None)
        return f"{sheet} {' / '.join(found)} ('{name}')"

    final: dict[str, list[str]] = defaultdict(list)
    for original, account in symbols["mapis"]:
        final[fold_label(original)].append(fold_label(account))
    for low, name in display.items():
        if len(final[low]) > 1:
            error("undeclared_account", sheet, location(low), f"'mapis' lists the account '{name}' of the SAM {len(final[low])} times ({place('mapis')[1]}).",
                  "Keep one of them.", name)
        elif not final[low]:
            error("undeclared_account", sheet, location(low), f"The account '{name}' of the SAM is not in 'mapis' ({place('mapis')[1]}).",
                  f"Correct the name, or add it to 'mapis'.{similar(name, [n for n in final if final[n]])} "
                  "If it is a total or a note, leave two empty rows or columns before it; the model reads on across one.", name)
    for name in {fold_label(name): name for key in symbols["labor0"] for name in key}.values():
        if not final[fold_label(name)]:
            error("undeclared_account", *place("labor0"), f"The account '{name}' of 'labor0' is not in 'mapis' ({place('mapis')[1]}).",
                  f"Correct the name.{similar(name, [n for n in final if final[n]])}", name)

    # inc/Base.inc scales GDP to 1e5, adds up the accounts that 'mapis' puts together, and stops if one is off by 1e-5
    settings = {name.lower(): str(value) for name, value in options.items()}
    macro = {key[0].lower(): value for key, value in symbols["defpar"].items()}
    gdp = macro.get("gdp", 0.0)
    if not (math.isfinite(gdp) and gdp > 0):
        error("missing_gdp", *place("defPar"), "'defPar' has no positive number for 'gdp'; the model scales the SAM with it.",
              "Type the GDP of the base year, in the unit of the SAM.")
        return
    base = settings.get("autoscalebase", "5")
    scale = macro.get("inscale", 1.0) if settings.get("scalesam", "on").lower() != "on" else float(f"1e{base}") / gdp if base.isdigit() else math.nan
    if not scale > 0:
        error("scale", "Layout", "manage.toml", f"The model cannot scale the SAM: autoScaleBase is {base!r}, 'inscale' in 'defPar' is {macro.get('inscale')}.",
              "Set autoScaleBase in manage.toml to a whole number, or remove it.")
        return
    report.balance_tol = min(1e-5 / scale, math.inf if balance_tol is None else balance_tol)
    members: dict[str, list[str]] = defaultdict(list)
    for low in display:
        members[(final[low] or [low])[0]].append(low)
    received: dict[str, list[float]] = defaultdict(list)
    paid: dict[str, list[float]] = defaultdict(list)
    for (receiver, payer), value in flows.items():
        received[(final[fold_label(receiver)] or [fold_label(receiver)])[0]].append(value)
        paid[(final[fold_label(payer)] or [fold_label(payer)])[0]].append(value)
    for account, names in members.items():
        difference = math.fsum(received[account] + [-value for value in paid[account]])
        report.max_imbalance = max(report.max_imbalance, abs(difference))
        if abs(difference) > report.balance_tol:
            title = f"Account '{display[names[0]]}' does" if len(names) == 1 else f"The accounts {', '.join(display[n] for n in names)} together ('{account}') do"
            error("imbalance", sheet, location(names[0]),
                  f"{title} not balance: row total (receipts) is {math.fsum(received[account]):,.10g}, column total (expenditures) is "
                  f"{math.fsum(paid[account]):,.10g} (difference: {difference:+.6g}; accepted: {report.balance_tol:.3g}).",
                  "Correct the entries so that both totals are equal.", display[names[0]])

    demand = math.fsum(v for (r, c), v in flows.items() if r[:2].lower() == "c-" and c[:2].lower() in ("h-", "g-", "i-", "w-"))
    imports = math.fsum(v for (r, c), v in flows.items() if r[:2].lower() == "w-" and c[:2].lower() == "c-")
    if not report.errors and abs(demand - imports - gdp) > 0.01 * gdp:
        report.issues.append(SamIssue(
            "warning", "gdp_mismatch", *place("defPar"), None,
            f"'gdp' in 'defPar' is {gdp:,.6g}, but the SAM gives {demand - imports:,.6g}.",
            "After a change of the SAM, change gdp and the other data that belong to it too.",
        ))


def validate_sam_workbook(
    sam_path: str | Path,
    *,
    balance_tol: Optional[float] = None,
    options: Mapping[str, Any] = MappingProxyType({}),
) -> SamValidationReport:
    """Validate a custom country SAM workbook with plain-English diagnostics.

    A workbook with a sheet ``Layout`` is a MANAGE-WB bridge workbook: ``summary`` of the report says what is
    checked in it. Checks of the small form of :func:`create_sam_template`:
      1. Missing required sheets (``Accounts``, ``SAM``, ``Macro Metadata``) or headers.
      2. Duplicate account labels in ``Accounts`` or ``SAM`` row/column headers.
      3. Account consistency between ``SAM`` rows, ``SAM`` columns, and ``Accounts``.
      4. Non-numeric, NaN, infinite, Excel error, or uncached formula cells inside the SAM matrix.
      5. Row totals != column totals beyond the tolerance (reports exact totals and imbalance).
      6. Unexpected negative entries (distinguishing allowable saving/tax/stock-change/ROW accounts
         from invalid negative production, consumption, or factor entries).
      7. Empty / zero-sum orphan accounts.

    A run accepts what is accepted here: in a bridge workbook what MANAGE-WB itself accepts with ``options``, the
    ``[globals]`` of the project, where ``balance_tol`` can only make the check stricter; in the small form a difference
    of one ten-thousandth of the total of the account, or ``balance_tol`` if it is given.
    """
    if balance_tol is not None and (not math.isfinite(balance_tol) or balance_tol < 0):
        raise OpenGAMSError("SAM balance tolerance must be finite and nonnegative")
    openpyxl = _require_openpyxl()
    accepted = balance_tol or 0.0
    path = Path(sam_path)
    issues: list[SamIssue] = []

    if not path.is_file():
        issues.append(
            SamIssue(
                severity="error",
                code="file_not_found",
                sheet="Workbook",
                location=str(path),
                message=f"The SAM workbook file could not be found at '{path}'.",
                suggestion="Check the path. To get a workbook to fill in: opengams manage sam-template",
            )
        )
        return SamValidationReport(
            valid=False,
            path=str(path),
            balance_tol=accepted,
            issues=issues,
        )

    try:
        legacy = excel._Book(str(path)) if path.suffix.lower() == ".xls" else None
        titles = legacy.titles if legacy else excel._sheet_parts(excel.checked_parts(str(path)))[1]
        if "layout" in map(str.lower, titles):
            return _validate_bridge_workbook(path, balance_tol, options, legacy)
        if legacy:
            # The small-form validator expects worksheets. xlrd supplies only saved values.
            wb_values = wb_formulas = openpyxl.Workbook()
            wb_values.remove(wb_values.active)
            for title in legacy.titles:
                ws = wb_values.create_sheet(title)
                if title.strip().lower() in ("accounts", "sam", "macro metadata"):
                    sheet = legacy.sheet(title)
                    sheet.check_xls(legacy.display_name, excel._Notes())
                    for (r, c), value in sheet.values.items():
                        ws.cell(r, c, value)
        else:
            with open(path, "rb") as file:  # openpyxl keeps a damaged file open: locked on Windows
                wb_values = openpyxl.load_workbook(file, data_only=True)
                wb_formulas = openpyxl.load_workbook(file, data_only=False)
    except Exception as exc:
        issues.append(
            SamIssue(
                severity="error",
                code="unreadable_workbook",
                sheet="Workbook",
                location=str(path),
                message=f"Could not open '{path.name}' as an Excel workbook: {exc}",
                suggestion="Ensure the file is a valid .xls or .xlsx workbook and is not corrupted or password-protected.",
            )
        )
        return SamValidationReport(
            valid=False,
            path=str(path),
            balance_tol=accepted,
            issues=issues,
        )

    try:
        sheet_lookup = {name.strip().lower(): name for name in wb_values.sheetnames}
        missing_sheets = [req for req in REQUIRED_SHEETS if req.lower() not in sheet_lookup]

        for req in missing_sheets:
            issues.append(
                SamIssue(
                    severity="error",
                    code="missing_sheet",
                    sheet=req,
                    location=f"Workbook ({path.name})",
                    message=(
                        f"Required worksheet '{req}' is missing from '{path.name}'. "
                        f"Found sheets: {', '.join(wb_values.sheetnames) or 'none'}."
                    ),
                    suggestion=f"Add a worksheet named '{req}' or start from the official SAM template.",
                )
            )

        # --------------------------------------------------------------
        # 1. Macro Metadata sheet
        # --------------------------------------------------------------
        country_code: Optional[str] = None
        if "macro metadata" in sheet_lookup:
            meta_name = sheet_lookup["macro metadata"]
            ws_meta = wb_values[meta_name]
            meta_headers = [_clean_label(ws_meta.cell(1, c).value).lower() for c in range(1, (ws_meta.max_column or 0) + 1)]
            if "field" not in meta_headers or "value" not in meta_headers:
                issues.append(
                    SamIssue(
                        severity="error",
                        code="missing_header",
                        sheet=meta_name,
                        location=f"{meta_name}!A1:B1",
                        message=(
                            f"Worksheet '{meta_name}' is missing required header columns 'Field' and 'Value' in row 1."
                        ),
                        suggestion="Put 'Field' in cell A1 and 'Value' in cell B1 of the 'Macro Metadata' sheet.",
                    )
                )
            else:
                f_col = meta_headers.index("field") + 1
                v_col = meta_headers.index("value") + 1
                meta_map: dict[str, Any] = {}
                for r in range(2, (ws_meta.max_row or 1) + 1):
                    fkey = _clean_label(ws_meta.cell(r, f_col).value).lower()
                    if fkey:
                        meta_map[fkey] = ws_meta.cell(r, v_col).value
                raw_cc = _clean_label(meta_map.get("country_code"))
                if raw_cc:
                    country_code = raw_cc
                else:
                    issues.append(
                        SamIssue(
                            severity="error",
                            code="missing_metadata",
                            sheet=meta_name,
                            location=f"{meta_name}!B2",
                            message="The 'country_code' field in 'Macro Metadata' is blank or missing.",
                            suggestion="Set 'country_code' (for example, 'SYN') in the 'Macro Metadata' sheet.",
                        )
                    )

        # --------------------------------------------------------------
        # 2. Accounts sheet
        # --------------------------------------------------------------
        declared_accounts: dict[str, dict[str, Any]] = {}
        declared_order: list[str] = []
        if "accounts" in sheet_lookup:
            acct_name = sheet_lookup["accounts"]
            ws_acct = wb_values[acct_name]
            raw_headers = [_clean_label(ws_acct.cell(1, c).value).lower() for c in range(1, (ws_acct.max_column or 0) + 1)]
            missing_acct_hdrs = [h for h in ("code", "category") if h not in raw_headers]
            if missing_acct_hdrs:
                issues.append(
                    SamIssue(
                        severity="error",
                        code="missing_header",
                        sheet=acct_name,
                        location=f"{acct_name}!1:1",
                        message=(
                            f"Worksheet '{acct_name}' is missing required column header(s): "
                            f"{', '.join(missing_acct_hdrs)}."
                        ),
                        suggestion="Ensure row 1 of the 'Accounts' sheet includes columns 'code' and 'category'.",
                    )
                )
            else:
                code_col = raw_headers.index("code") + 1
                cat_col = raw_headers.index("category") + 1
                neg_col = raw_headers.index("allow_negative") + 1 if "allow_negative" in raw_headers else None

                seen_acct_rows: dict[str, int] = {}
                for r in range(2, (ws_acct.max_row or 1) + 1):
                    code = _clean_label(ws_acct.cell(r, code_col).value)
                    cat = _clean_label(ws_acct.cell(r, cat_col).value)
                    if not code and not cat:
                        continue
                    if not code:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="missing_account_code",
                                sheet=acct_name,
                                location=_cell_ref(acct_name, r, code_col),
                                message=f"Row {r} of '{acct_name}' has a category ('{cat}') but no account code.",
                                suggestion="Fill in the account code or delete the incomplete row.",
                            )
                        )
                        continue
                    low = fold_label(code)
                    if low in seen_acct_rows:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="duplicate_account",
                                sheet=acct_name,
                                location=f"{acct_name}!{_col_letter(code_col)}{r}",
                                account=code,
                                message=(
                                    f"Duplicate account code '{code}' found in '{acct_name}' at row {r} "
                                    f"(already defined at row {seen_acct_rows[low]})."
                                ),
                                suggestion="Remove or rename the duplicate account so every account code is unique.",
                                details={"first_row": seen_acct_rows[low], "duplicate_row": r},
                            )
                        )
                        continue
                    seen_acct_rows[low] = r
                    explicit_neg: Optional[bool] = None
                    if neg_col is not None:
                        raw_neg = _clean_label(ws_acct.cell(r, neg_col).value).lower()
                        if raw_neg in _TRUE_TOKENS:
                            explicit_neg = True
                        elif raw_neg in _FALSE_TOKENS:
                            explicit_neg = False
                    if not cat:
                        issues.append(
                            SamIssue(
                                severity="warning",
                                code="missing_category",
                                sheet=acct_name,
                                location=_cell_ref(acct_name, r, cat_col),
                                account=code,
                                message=f"Account '{code}' at row {r} of '{acct_name}' has no category.",
                                suggestion="Assign a category (such as activity, commodity, factor, household, government, tax, saving_investment, stock_change, or rest_of_world).",
                            )
                        )
                    declared_accounts[low] = {
                        "code": code,
                        "category": cat,
                        "allow_negative": explicit_neg,
                        "row": r,
                    }
                    declared_order.append(low)

        # --------------------------------------------------------------
        # 3. SAM matrix sheet
        # --------------------------------------------------------------
        max_imbalance = 0.0
        total_transactions = 0.0
        sam_account_display: list[str] = []

        if "sam" in sheet_lookup:
            sam_name = sheet_lookup["sam"]
            ws_sam = wb_values[sam_name]
            ws_sam_f = wb_formulas[sam_name]
            max_row = ws_sam.max_row or 0
            max_col = ws_sam.max_column or 0

            # Read row headers (col A, rows 2..max_row) and col headers (row 1, cols 2..max_col)
            row_entries: list[tuple[int, str, str]] = []  # (excel_row, display, low)
            col_entries: list[tuple[int, str, str]] = []  # (excel_col, display, low)

            for r in range(2, max_row + 1):
                label = _clean_label(ws_sam.cell(r, 1).value)
                if not label:
                    continue
                if label.lower() in _SUMMARY_LABELS:
                    continue
                row_entries.append((r, label, fold_label(label)))

            for c in range(2, max_col + 1):
                label = _clean_label(ws_sam.cell(1, c).value)
                if not label:
                    continue
                if label.lower() in _SUMMARY_LABELS:
                    continue
                col_entries.append((c, label, fold_label(label)))

            if not row_entries or not col_entries:
                issues.append(
                    SamIssue(
                        severity="error",
                        code="missing_header",
                        sheet=sam_name,
                        location=f"{sam_name}!A1",
                        message=(
                            f"Worksheet '{sam_name}' must contain account labels in column A (starting at A2) "
                            f"and row 1 (starting at B1)."
                        ),
                        suggestion="List your SAM account codes down column A and across row 1 in the same order.",
                    )
                )
            else:
                # Duplicate check in SAM rows
                seen_rows: dict[str, int] = {}
                unique_rows: list[tuple[int, str, str]] = []
                for r, disp, low in row_entries:
                    if low in seen_rows:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="duplicate_account",
                                sheet=sam_name,
                                location=f"{sam_name}!A{r}",
                                account=disp,
                                message=(
                                    f"Duplicate row account '{disp}' in '{sam_name}' at row {r} "
                                    f"(already appears at row {seen_rows[low]})."
                                ),
                                suggestion="Merge or remove the duplicate row so each account appears only once.",
                                details={"first_row": seen_rows[low], "duplicate_row": r},
                            )
                        )
                    else:
                        seen_rows[low] = r
                        unique_rows.append((r, disp, low))

                # Duplicate check in SAM columns
                seen_cols: dict[str, int] = {}
                unique_cols: list[tuple[int, str, str]] = []
                for c, disp, low in col_entries:
                    if low in seen_cols:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="duplicate_account",
                                sheet=sam_name,
                                location=f"{sam_name}!{_col_letter(c)}1",
                                account=disp,
                                message=(
                                    f"Duplicate column account '{disp}' in '{sam_name}' at column "
                                    f"{_col_letter(c)} (already appears at column {_col_letter(seen_cols[low])})."
                                ),
                                suggestion="Merge or remove the duplicate column so each account appears only once.",
                                details={"first_col": _col_letter(seen_cols[low]), "duplicate_col": _col_letter(c)},
                            )
                        )
                    else:
                        seen_cols[low] = c
                        unique_cols.append((c, disp, low))

                row_map = {low: (r, disp) for r, disp, low in unique_rows}
                col_map = {low: (c, disp) for c, disp, low in unique_cols}
                sam_account_display = [disp for _, disp, _ in unique_rows]
                for _, disp, low in unique_cols:
                    if low not in row_map:
                        sam_account_display.append(disp)

                # Row vs column axis match
                for low, (r, disp) in row_map.items():
                    if low not in col_map:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="axis_mismatch",
                                sheet=sam_name,
                                location=f"{sam_name}!A{r}",
                                account=disp,
                                message=(
                                    f"Account '{disp}' appears as a row in '{sam_name}' (row {r}) "
                                    f"but has no matching column in row 1."
                                ),
                                suggestion=f"Add a matching column labeled '{disp}' in row 1 of '{sam_name}', or remove the row.",
                            )
                        )
                for low, (c, disp) in col_map.items():
                    if low not in row_map:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="axis_mismatch",
                                sheet=sam_name,
                                location=f"{sam_name}!{_col_letter(c)}1",
                                account=disp,
                                message=(
                                    f"Account '{disp}' appears as a column in '{sam_name}' (column {_col_letter(c)}) "
                                    f"but has no matching row in column A."
                                ),
                                suggestion=f"Add a matching row labeled '{disp}' in column A of '{sam_name}', or remove the column.",
                            )
                        )

                # Cross-check SAM accounts vs Accounts sheet
                if declared_accounts:
                    all_sam_lows = set(row_map) | set(col_map)
                    for low in sorted(all_sam_lows):
                        if low not in declared_accounts:
                            disp = row_map[low][1] if low in row_map else col_map[low][1]
                            loc = (
                                f"{sam_name}!A{row_map[low][0]}"
                                if low in row_map
                                else f"{sam_name}!{_col_letter(col_map[low][0])}1"
                            )
                            issues.append(
                                SamIssue(
                                    severity="error",
                                    code="undeclared_account",
                                    sheet=sam_name,
                                    location=loc,
                                    account=disp,
                                    message=(
                                        f"Account '{disp}' is used in '{sam_name}' but is missing from the 'Accounts' sheet."
                                    ),
                                    suggestion=f"Add '{disp}' with its category to the 'Accounts' sheet.",
                                )
                            )
                    for low in declared_order:
                        if low not in all_sam_lows:
                            info = declared_accounts[low]
                            issues.append(
                                SamIssue(
                                    severity="warning",
                                    code="orphan_account",
                                    sheet="Accounts",
                                    location=f"Accounts!A{info['row']}",
                                    account=info["code"],
                                    message=(
                                        f"Account '{info['code']}' is listed on the 'Accounts' sheet "
                                        f"but does not appear in the '{sam_name}' matrix."
                                    ),
                                    suggestion="Add this account to the SAM matrix or remove it from 'Accounts' if unused.",
                                )
                            )

                # Scan matrix cells for numeric validity, unexpected negatives, sums, and orphans
                rows: dict[str, list[float]] = {low: [] for low in row_map}
                cols: dict[str, list[float]] = {low: [] for low in col_map}
                sizes = dict.fromkeys(row_map, 0.0)
                decimals = 0  # of the numbers in the table
                row_nonzero: dict[str, bool] = {low: False for low in row_map}
                col_nonzero: dict[str, bool] = {low: False for low in col_map}

                for r, r_disp, r_low in unique_rows:
                    r_meta = declared_accounts.get(r_low, {})
                    r_allow_neg = _account_allows_negative(
                        r_disp, r_meta.get("category"), r_meta.get("allow_negative")
                    )
                    for c, c_disp, c_low in unique_cols:
                        val = ws_sam.cell(r, c).value
                        raw_f = ws_sam_f.cell(r, c).value
                        coord = _cell_ref(sam_name, r, c)

                        # Uncached formula detection
                        if val is None and isinstance(raw_f, str) and raw_f.startswith("="):
                            issues.append(
                                SamIssue(
                                    severity="error",
                                    code="uncached_formula",
                                    sheet=sam_name,
                                    location=coord,
                                    account=r_disp,
                                    message=(
                                        f"Cell {coord} (row '{r_disp}', column '{c_disp}') contains a formula "
                                        f"'{raw_f}' with no saved numeric result."
                                    ),
                                    suggestion="Open and re-save the file in Excel/LibreOffice, or paste values instead of formulas.",
                                    details={"row_account": r_disp, "col_account": c_disp, "formula": raw_f},
                                )
                            )
                            continue

                        if val is None or (isinstance(val, str) and not val.strip()):
                            continue

                        if isinstance(val, bool):
                            issues.append(
                                SamIssue(
                                    severity="error",
                                    code="non_numeric",
                                    sheet=sam_name,
                                    location=coord,
                                    account=r_disp,
                                    message=(
                                        f"Cell {coord} (row '{r_disp}', column '{c_disp}') contains a boolean "
                                        f"({val!r}) instead of a number."
                                    ),
                                    suggestion="Replace this cell with a numeric flow value or leave it blank for zero.",
                                    details={"row_account": r_disp, "col_account": c_disp, "value": val},
                                )
                            )
                            continue

                        if isinstance(val, str):
                            stripped = val.strip()
                            if stripped.upper() in _EXCEL_ERRORS:
                                issues.append(
                                    SamIssue(
                                        severity="error",
                                        code="excel_error",
                                        sheet=sam_name,
                                        location=coord,
                                        account=r_disp,
                                        message=(
                                            f"Cell {coord} (row '{r_disp}', column '{c_disp}') contains an Excel "
                                            f"error value '{stripped}'."
                                        ),
                                        suggestion="Fix the broken formula or replace the cell with a valid number.",
                                        details={"row_account": r_disp, "col_account": c_disp, "value": stripped},
                                    )
                                )
                                continue
                            try:
                                num = float(stripped)
                            except ValueError:
                                issues.append(
                                    SamIssue(
                                        severity="error",
                                        code="non_numeric",
                                        sheet=sam_name,
                                        location=coord,
                                        account=r_disp,
                                        message=(
                                            f"Cell {coord} (row '{r_disp}', column '{c_disp}') contains text "
                                            f"'{stripped}' instead of a number."
                                        ),
                                        suggestion="Replace text with a plain number (or leave blank for zero).",
                                        details={"row_account": r_disp, "col_account": c_disp, "value": stripped},
                                    )
                                )
                                continue
                        elif isinstance(val, (int, float)):
                            num = float(val)
                        else:
                            issues.append(
                                SamIssue(
                                    severity="error",
                                    code="non_numeric",
                                    sheet=sam_name,
                                    location=coord,
                                    account=r_disp,
                                    message=(
                                        f"Cell {coord} (row '{r_disp}', column '{c_disp}') contains an unsupported "
                                        f"non-numeric value ({val!r})."
                                    ),
                                    suggestion="Enter a plain number or leave blank for zero.",
                                )
                            )
                            continue

                        if not math.isfinite(num):
                            issues.append(
                                SamIssue(
                                    severity="error",
                                    code="non_numeric",
                                    sheet=sam_name,
                                    location=coord,
                                    account=r_disp,
                                    message=(
                                        f"Cell {coord} (row '{r_disp}', column '{c_disp}') is not a finite number ({num})."
                                    ),
                                    suggestion="Replace NaN or Infinity with a valid finite number.",
                                    details={"row_account": r_disp, "col_account": c_disp, "value": str(num)},
                                )
                            )
                            continue

                        if num != 0.0:
                            row_nonzero[r_low] = True
                            col_nonzero[c_low] = True
                            rows[r_low].append(num)
                            cols[c_low].append(num)
                            if not num.is_integer():  # repr(12.0) shows a decimal, the table does not
                                decimals = max(decimals, -int(Decimal(repr(num)).as_tuple().exponent))
                            if r_low != c_low:  # what an account pays to itself does not make it larger
                                sizes[r_low] += abs(num)
                        total_transactions += abs(num)
                        if not math.isfinite(total_transactions):
                            raise OpenGAMSError("SAM transaction total overflow")

                        # Unexpected negative entry check
                        if num < 0.0:
                            c_meta = declared_accounts.get(c_low, {})
                            c_allow_neg = _account_allows_negative(
                                c_disp, c_meta.get("category"), c_meta.get("allow_negative")
                            )
                            if not (r_allow_neg or c_allow_neg):
                                issues.append(
                                    SamIssue(
                                        severity="error",
                                        code="unexpected_negative",
                                        sheet=sam_name,
                                        location=coord,
                                        account=r_disp,
                                        message=(
                                            f"Unexpected negative entry ({num:,.4f}) at {coord} "
                                            f"(payment from '{c_disp}' to '{r_disp}'). Negative values are "
                                            f"normally allowed only for saving/investment, tax/subsidy, "
                                            f"stock-change, or rest-of-world accounts."
                                        ),
                                        suggestion=(
                                            "Verify the sign of this entry. If this account legitimately allows "
                                            "negative flows (such as a subsidy or stock change), set allow_negative = yes "
                                            "on the 'Accounts' sheet."
                                        ),
                                        details={
                                            "row_account": r_disp,
                                            "col_account": c_disp,
                                            "value": num,
                                        },
                                    )
                                )

                # Row sum == column sum balance check & orphan account check
                worst, rounded = (0.0, accepted), (0.0, "")
                negligible = _ROUNDING * max(sizes.values(), default=0.0)
                for r, disp, low in unique_rows:
                    if low not in col_map:
                        continue
                    # A small net flow can disappear if the two totals are rounded separately.
                    try:
                        imbalance = math.fsum(rows[low] + [-v for v in cols[low]])
                        r_tot, c_tot = math.fsum(rows[low]), math.fsum(cols[low])
                    except OverflowError as exc:
                        raise OpenGAMSError(f"SAM totals overflow for account {disp!r}") from exc
                    if balance_tol is None:
                        # In a small account, half a unit of the last decimal in each number can be more than its share.
                        unit = min(0.5 * 10.0**-decimals * (len(rows[low]) + len(cols[low])), negligible)
                        accepted = max(_ROUNDING * sizes[low], unit + 1e-10 * sizes[low])
                    worst = max(worst, (abs(imbalance), accepted))
                    if 1e-10 * sizes[low] < abs(imbalance) <= accepted:  # less is the error of adding up
                        rounded = max(rounded, (abs(imbalance), disp))

                    if abs(imbalance) > accepted:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="imbalance",
                                sheet=sam_name,
                                location=f"{sam_name} row {r} / col {_col_letter(col_map[low][0])} ('{disp}')",
                                account=disp,
                                message=(
                                    f"Account '{disp}' does not balance: row total (receipts) is "
                                    f"{r_tot:,.10g}, column total (expenditures) is {c_tot:,.10g} "
                                    f"(difference: {imbalance:+.6g}; accepted: {accepted:.3g})."
                                ),
                                suggestion=(
                                    f"Check entries in row {r} and column {_col_letter(col_map[low][0])} "
                                    f"for '{disp}' so total receipts equal total expenditures."
                                ),
                                details={
                                    "row_total": r_tot,
                                    "col_total": c_tot,
                                    "imbalance": imbalance,
                                    "tolerance": accepted,
                                },
                            )
                        )
                    elif not row_nonzero[low] and not col_nonzero[low]:
                        issues.append(
                            SamIssue(
                                severity="warning",
                                code="orphan_account",
                                sheet=sam_name,
                                location=f"{sam_name} row {r} / col {_col_letter(col_map[low][0])} ('{disp}')",
                                account=disp,
                                message=(
                                    f"Account '{disp}' is completely empty (row total = 0 and column total = 0 "
                                    f"with no non-zero entries). Empty orphan accounts can cause calibration issues."
                                ),
                                suggestion=f"Either populate transactions for '{disp}' or remove it from both 'SAM' and 'Accounts'.",
                            )
                        )
                max_imbalance, accepted = worst
                if rounded[1]:
                    issues.append(SamIssue(
                        "warning", "rounding", sam_name, sam_name, rounded[1],
                        f"Row and column totals differ a little, which is accepted as rounding. The largest difference is {rounded[0]:.6g} (account '{rounded[1]}').",
                    ))
    finally:
        wb_values.close()
        wb_formulas.close()

    has_errors = any(i.severity == "error" for i in issues)
    return SamValidationReport(
        valid=not has_errors,
        path=str(path),
        country_code=country_code,
        account_count=len(sam_account_display),
        accounts=sam_account_display,
        total_transactions=total_transactions,
        max_imbalance=max_imbalance,
        balance_tol=accepted,
        issues=issues,
    )
