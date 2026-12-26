"""Custom country SAM Excel template generator and plain-English validator."""

from __future__ import annotations

import importlib.util
import io
import math
import os
import re
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from opengams.errors import OpenGAMSError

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

    @property
    def errors(self) -> list[SamIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[SamIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    def format_text(self) -> str:
        if self.workbook_type == "manage_bridge":
            header = (
                f"SAM Validation: {'PASS' if self.valid else 'FAIL'} — {self.path} "
                f"(type=manage_bridge, country={self.country_code or 'unknown'})"
            )
            lines = [header]
            if not self.issues:
                lines.append("Valid MANAGE-WB bridge workbook detected (Layout sheet present and non-empty).")
                return "\n".join(lines)
        else:
            header = (
                f"SAM Validation: {'PASS' if self.valid else 'FAIL'} — {self.path} "
                f"(country={self.country_code or 'unknown'}, accounts={self.account_count}, "
                f"max imbalance={self.max_imbalance:.6g}, tol={self.balance_tol:.1e})"
            )
            lines = [header]
            if not self.issues:
                lines.append("All checks passed. Every account balances and all entries are valid.")
                return "\n".join(lines)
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
    created = os.fstat(out.fileno())
    try:
        with out:
            out.write(data.getvalue())
    except BaseException:
        with suppress(OSError):
            if os.path.samestat(created, os.lstat(out_path)):  # someone may have put another file there
                out_path.unlink()
        raise
    return out_path


def validate_sam_workbook(
    sam_path: str | Path,
    *,
    balance_tol: float = 1e-4,
) -> SamValidationReport:
    """Validate a custom country SAM `.xlsx` workbook with plain-English diagnostics.

    Checks:
      1. Missing required sheets (``Accounts``, ``SAM``, ``Macro Metadata``) or headers.
      2. Duplicate account labels in ``Accounts`` or ``SAM`` row/column headers.
      3. Account consistency between ``SAM`` rows, ``SAM`` columns, and ``Accounts``.
      4. Non-numeric, NaN, infinite, Excel error, or uncached formula cells inside the SAM matrix.
      5. Row totals != column totals beyond ``balance_tol`` (reports exact totals and imbalance).
      6. Unexpected negative entries (distinguishing allowable saving/tax/stock-change/ROW accounts
         from invalid negative production, consumption, or factor entries).
      7. Empty / zero-sum orphan accounts.
    """
    if not math.isfinite(balance_tol) or balance_tol < 0:
        raise OpenGAMSError("SAM balance tolerance must be finite and nonnegative")
    openpyxl = _require_openpyxl()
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
                suggestion="Check the file path or create a starter template with create_sam_template().",
            )
        )
        return SamValidationReport(
            valid=False,
            path=str(path),
            balance_tol=balance_tol,
            issues=issues,
        )

    try:
        wb_values = openpyxl.load_workbook(path, data_only=True)
        wb_formulas = openpyxl.load_workbook(path, data_only=False)
    except Exception as exc:
        issues.append(
            SamIssue(
                severity="error",
                code="unreadable_workbook",
                sheet="Workbook",
                location=str(path),
                message=f"Could not open '{path.name}' as an Excel (.xlsx) workbook: {exc}",
                suggestion="Ensure the file is a valid .xlsx workbook and is not corrupted or password-protected.",
            )
        )
        return SamValidationReport(
            valid=False,
            path=str(path),
            balance_tol=balance_tol,
            issues=issues,
        )

    try:
        sheet_lookup = {name.strip().lower(): name for name in wb_values.sheetnames}
        missing_sheets = [req for req in REQUIRED_SHEETS if req.lower() not in sheet_lookup]

        # Recognize valid MANAGE-WB bridge workbooks (e.g. BaseBridge_<country>_*.xlsx with a Layout sheet)
        if "layout" in sheet_lookup and missing_sheets:
            ws_layout = wb_values[sheet_lookup["layout"]]
            has_layout_content = any(
                cell is not None
                for row in ws_layout.iter_rows(max_row=25, values_only=True)
                for cell in row
            )
            m_ctry = re.search(r"BaseBridge_([A-Za-z0-9-]+?)(?:_|$)", path.stem, re.IGNORECASE)
            inferred_country = m_ctry.group(1) if m_ctry else None
            if not has_layout_content:
                issues.append(
                    SamIssue(
                        severity="error",
                        code="empty_layout_sheet",
                        sheet=sheet_lookup["layout"],
                        location=f"{sheet_lookup['layout']}!A1:Z25",
                        message=f"MANAGE-WB bridge workbook '{path.name}' has an empty 'Layout' sheet.",
                        suggestion="Ensure the 'Layout' index sheet is populated for GDXXRW loading.",
                    )
                )
            return SamValidationReport(
                valid=not any(i.severity == "error" for i in issues),
                path=str(path),
                country_code=inferred_country,
                balance_tol=balance_tol,
                workbook_type="manage_bridge",
                issues=issues,
            )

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
                    low = code.lower()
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
                row_entries.append((r, label, label.lower()))

            for c in range(2, max_col + 1):
                label = _clean_label(ws_sam.cell(1, c).value)
                if not label:
                    continue
                if label.lower() in _SUMMARY_LABELS:
                    continue
                col_entries.append((c, label, label.lower()))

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
                for r, disp, low in unique_rows:
                    if low not in col_map:
                        continue
                    # A small net flow can disappear if the two totals are rounded separately.
                    try:
                        imbalance = math.fsum(rows[low] + [-v for v in cols[low]])
                        r_tot, c_tot = math.fsum(rows[low]), math.fsum(cols[low])
                    except OverflowError as exc:
                        raise OpenGAMSError(f"SAM totals overflow for account {disp!r}") from exc
                    max_imbalance = max(max_imbalance, abs(imbalance))

                    if abs(imbalance) > balance_tol:
                        issues.append(
                            SamIssue(
                                severity="error",
                                code="imbalance",
                                sheet=sam_name,
                                location=f"{sam_name} row {r} / col {_col_letter(col_map[low][0])} ('{disp}')",
                                account=disp,
                                message=(
                                    f"Account '{disp}' does not balance: row total (receipts) is "
                                    f"{r_tot:,.4f}, column total (expenditures) is {c_tot:,.4f} "
                                    f"(difference: {imbalance:+,.4f}, exceeds tolerance {balance_tol:.1e})."
                                ),
                                suggestion=(
                                    f"Check entries in row {r} and column {_col_letter(col_map[low][0])} "
                                    f"for '{disp}' so total receipts equal total expenditures."
                                ),
                                details={
                                    "row_total": r_tot,
                                    "col_total": c_tot,
                                    "imbalance": imbalance,
                                    "tolerance": balance_tol,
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
        balance_tol=balance_tol,
        issues=issues,
    )
