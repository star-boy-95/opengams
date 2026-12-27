"""Automated post-run verification checks and plain-English caveats for MANAGE runs."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from opengams.errors import OpenGAMSError
from opengams.gdx.exchange import open_data
from opengams.gdx.model import fold_label
from opengams.ir import ModelStatus, SolveStatus

CORE_VARIABLES: tuple[str, ...] = ("rgdpmp", "gdpmp", "er", "xp")
MACRO_VARIABLES: tuple[str, ...] = ("rgdpmp", "gdpmp", "er")

_CLEAN_MODEL_STATUSES = {
    ModelStatus.OPTIMAL.value,
    ModelStatus.LOCALLY_OPTIMAL.value,
    ModelStatus.SOLVED.value,
}

_MODEL_STATUS_NAMES: dict[str, int] = {
    member.name.lower(): member.value for member in ModelStatus
}
_MODEL_STATUS_NAMES.update({
    "optimal": ModelStatus.OPTIMAL.value,
    "locally_optimal": ModelStatus.LOCALLY_OPTIMAL.value,
    "locally optimal": ModelStatus.LOCALLY_OPTIMAL.value,
    "solved": ModelStatus.SOLVED.value,
    "infeasible": ModelStatus.INFEASIBLE.value,
    "locally_infeasible": ModelStatus.LOCALLY_INFEASIBLE.value,
    "locally infeasible": ModelStatus.LOCALLY_INFEASIBLE.value,
    "intermediate_infeasible": ModelStatus.INTERMEDIATE_INFEASIBLE.value,
    "intermediate_nonoptimal": ModelStatus.INTERMEDIATE_NONOPTIMAL.value,
    "unbounded": ModelStatus.UNBOUNDED.value,
    "no_solution": ModelStatus.NO_SOLUTION.value,
    "error_unknown": ModelStatus.ERROR_UNKNOWN.value,
})

_SOLVE_STATUS_NAMES: dict[str, int] = {
    member.name.lower(): member.value for member in SolveStatus
}
_SOLVE_STATUS_NAMES.update({
    "normal": SolveStatus.NORMAL_COMPLETION.value,
    "normal_completion": SolveStatus.NORMAL_COMPLETION.value,
    "normal completion": SolveStatus.NORMAL_COMPLETION.value,
})

_AUXILIARY_PATTERNS = (
    re.compile(r"^m_?ghg", re.IGNORECASE),
    re.compile(r"ghginv", re.IGNORECASE),
    re.compile(r"emiss.*inv", re.IGNORECASE),
    re.compile(r"^m_?balance", re.IGNORECASE),
    re.compile(r"^m_?aux", re.IGNORECASE),
    re.compile(r"^aux_", re.IGNORECASE),
)
_PREPROC_PATTERNS = (
    re.compile(r"^gtapsam", re.IGNORECASE),
    re.compile(r"^hpd$", re.IGNORECASE),
    re.compile(r"^sam$", re.IGNORECASE),
    re.compile(r"^m_?sam", re.IGNORECASE),
    re.compile(r"sambal", re.IGNORECASE),
)
_YEAR_RE = re.compile(r"(?:19|20|21)\d{2}")


@dataclass
class CheckItem:
    """Result of one automated post-run verification check."""

    name: str
    title: str
    status: str  # "pass" | "warn" | "fail" | "skip"
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    max_relative_error: Optional[float] = None
    tolerance: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CaveatItem:
    """Plain-English warning or 'Do Not Use' notice for run outputs."""

    code: str
    severity: str  # "do_not_use" | "warn" | "info"
    scope: str
    title: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationReport:
    """Structured outcome of all post-run verification checks."""

    overall_status: str  # "PASS" | "WARN" | "FAIL"
    checks: list[CheckItem] = field(default_factory=list)
    caveats: list[CaveatItem] = field(default_factory=list)
    years_checked: list[str] = field(default_factory=list)
    scenarios_checked: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    run_dir: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.overall_status in ("PASS", "WARN")

    @property
    def has_do_not_use_caveats(self) -> bool:
        return any(c.severity == "do_not_use" for c in self.caveats)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "passed": self.passed,
            "has_do_not_use_caveats": self.has_do_not_use_caveats,
            "run_dir": self.run_dir,
            "years_checked": list(self.years_checked),
            "scenarios_checked": list(self.scenarios_checked),
            "checks": [c.to_dict() for c in self.checks],
            "caveats": [c.to_dict() for c in self.caveats],
            "metrics": self.metrics,
        }


def _year_sort_key(year: str) -> tuple[int, Any]:
    s = str(year).strip()
    if s.isdigit():
        return (0, int(s))
    return (1, s)


def _format_status_label(code: Optional[int], raw: Any) -> str:
    if code is not None:
        try:
            return f"{ModelStatus(code).name} ({code})"
        except ValueError:
            return str(code)
    return str(raw) if raw is not None else "UNKNOWN"


def _parse_model_status(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, ModelStatus):
        return raw.value
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isdigit():
            return int(cleaned)
        key = cleaned.lower().replace("-", "_")
        if key in _MODEL_STATUS_NAMES:
            return _MODEL_STATUS_NAMES[key]
        key_nodot = key.split(".")[-1]
        if key_nodot in _MODEL_STATUS_NAMES:
            return _MODEL_STATUS_NAMES[key_nodot]
    return None


def _parse_solve_status(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, SolveStatus):
        return raw.value
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isdigit():
            return int(cleaned)
        key = cleaned.lower().replace("-", "_")
        if key in _SOLVE_STATUS_NAMES:
            return _SOLVE_STATUS_NAMES[key]
        key_nodot = key.split(".")[-1]
        if key_nodot in _SOLVE_STATUS_NAMES:
            return _SOLVE_STATUS_NAMES[key_nodot]
    return None


def _is_auxiliary_model(model_name: str, explicit_flag: Any = None) -> bool:
    if explicit_flag is True:
        return True
    if explicit_flag is False:
        return False
    return any(pat.search(model_name) for pat in _AUXILIARY_PATTERNS)


def _is_preproc_model(model_name: str) -> bool:
    return any(pat.search(model_name) for pat in _PREPROC_PATTERNS)


def _infer_year_from_record(rec: Mapping[str, Any]) -> Optional[str]:
    for key in ("year", "sim_year", "t"):
        val = rec.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    model_name = str(rec.get("model_name") or rec.get("model") or "")
    match = _YEAR_RE.search(model_name)
    if match:
        return match.group(0)
    return None


def _count(value: Any) -> int:
    """Malformed counts cannot establish that a solve was clean."""
    try:
        count = int(value)
        if count >= 0 and (isinstance(value, str) or value == count):
            return count
    except (TypeError, ValueError, OverflowError):
        pass
    return 1


def _extract_violations_count(rec: Mapping[str, Any]) -> int:
    for key in ("primal_violations", "row_violations", "num_violations", "violations"):
        val = rec.get(key)
        if val is not None:
            count = len(val) if isinstance(val, (list, tuple, set)) else _count(val)
            if count:
                return count
    for key in ("max_primal_violation", "max_residual"):
        if rec.get(key) is not None:
            try:
                if not 0 <= float(rec[key]) <= 1e-6:
                    return 1
            except (TypeError, ValueError, OverflowError):
                return 1
    return 0


def _extract_num_infes(rec: Mapping[str, Any]) -> int:
    return max((_count(rec[k]) for k in ("num_infes", "numinfes", "infeasibilities")
                if rec.get(k) is not None), default=0)


def _evaluate_record(rec: Mapping[str, Any]) -> tuple[bool, str, int, int, Optional[int]]:
    m_raw = rec.get("model_status", rec.get("modelstat"))
    s_raw = rec.get("solve_status", rec.get("solvestat"))
    m_code = _parse_model_status(m_raw)
    s_code = _parse_solve_status(s_raw)
    viols = _extract_violations_count(rec)
    infes = _extract_num_infes(rec)
    feasible = rec.get("has_feasible_solution")

    reasons: list[str] = []
    if m_code is None or m_code not in _CLEAN_MODEL_STATUSES:
        reasons.append(f"model status {_format_status_label(m_code, m_raw)}")
    if s_raw is not None and s_code != SolveStatus.NORMAL_COMPLETION.value:
        reasons.append(f"solve status {s_code if s_code is not None else s_raw}")
    holds = rec.get("equations_hold")
    if feasible is False:
        reasons.append("every equation holds, but the solver did not confirm the solution" if holds
                       else "no confirmed solution" if holds is None else "no feasible solution")
    if viols > 0 and not (reasons and holds):  # they are small for the size of the terms
        reasons.append(f"{viols} primal violation(s)")
    if infes > 0 and not (reasons and holds):
        reasons.append(f"{infes} infeasibility(ies)")
    return (not reasons), "; ".join(reasons), viols, infes, m_code


def superseded_solves(records: Sequence[Mapping[str, Any]]) -> set[int]:
    """Indices of failed solves that the model retried successfully, as MANAGE-WB's calCDE.inc does for ``ehcal``.

    Only an unbroken chain of immediately following solves with the same step, model, year and size counts, and it
    must end in a clean solve. A record that lacks any of these never matches, except that the data step has no years.
    """

    def key(rec: Mapping[str, Any]) -> Optional[tuple[Any, ...]]:
        parts = (
            rec.get("step"),
            str(rec.get("model_name") or rec.get("model") or "").lower() or None,
            _infer_year_from_record(rec) or ("no year" if rec.get("step") == "data" else None),
            rec.get("num_eqs"),
            rec.get("num_vars"),
        )
        return None if any(p is None or not str(p).strip() for p in parts) else parts

    superseded: set[int] = set()
    next_solved = False  # the following record succeeded, by itself or through its own retry
    for i in range(len(records) - 1, -1, -1):
        ok = _evaluate_record(records[i])[0]
        if not ok and next_solved and key(records[i]) is not None and key(records[i]) == key(records[i + 1]):
            superseded.add(i)
        next_solved = ok or i in superseded
    return superseded


def _normalize_solve_records(
    solve_records: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None,
    run_path: Path,
) -> tuple[Optional[list[dict[str, Any]]], str]:
    """Normalize solve records from caller or provenance.json.

    Returns ``(records_or_none, source_label)``. ``None`` means no solve metadata was supplied.
    """
    if solve_records is not None:
        if isinstance(solve_records, Mapping):
            out: list[dict[str, Any]] = []
            for step_name, items in solve_records.items():
                if not items:
                    continue
                for item in items:
                    rec = item.to_dict() if hasattr(item, "to_dict") else dict(item)
                    rec.setdefault("step", str(step_name))
                    out.append(rec)
            return out, "argument"
        out = []
        for item in solve_records:
            rec = item.to_dict() if hasattr(item, "to_dict") else dict(item)
            out.append(rec)
        return out, "argument"

    prov_path = run_path / "provenance.json"
    if prov_path.is_file():
        try:
            prov = json.loads(prov_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prov = None
        if isinstance(prov, dict):
            if isinstance(prov.get("solve_records"), list):
                return [dict(r) for r in prov["solve_records"]], "provenance.json"
            steps = prov.get("steps")
            collected: list[dict[str, Any]] = []
            found_any_key = False
            if isinstance(steps, Mapping):
                for step_name, info in steps.items():
                    if not isinstance(info, Mapping):
                        continue
                    for k in ("solves", "solve_records"):
                        if isinstance(info.get(k), list):
                            found_any_key = True
                            for item in info[k]:
                                if isinstance(item, Mapping):
                                    rec = dict(item)
                                    rec.setdefault("step", str(step_name))
                                    collected.append(rec)
            elif isinstance(steps, list):
                for info in steps:
                    if not isinstance(info, Mapping):
                        continue
                    step_name = str(info.get("name") or info.get("step") or "")
                    for k in ("solves", "solve_records"):
                        if isinstance(info.get(k), list):
                            found_any_key = True
                            for item in info[k]:
                                if isinstance(item, Mapping):
                                    rec = dict(item)
                                    if step_name:
                                        rec.setdefault("step", step_name)
                                    collected.append(rec)
            if found_any_key:
                return collected, "provenance.json"

    return None, "missing"


def read_gdx_levels(
    path: str | Path,
    symbols: Sequence[str] = CORE_VARIABLES,
) -> tuple[dict[str, dict[tuple[str, ...], float]], dict[str, dict[tuple[str, ...], tuple[str, ...]]]]:
    """Read variable levels or parameter values from a binary GDX or OGDX file.

    Returns ``(values, original_keys)`` keyed by lowercase symbol name and lowercase key tuple.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise OpenGAMSError(f"GDX file not found: {file_path}")
    data = open_data(str(file_path))
    values: dict[str, dict[tuple[str, ...], float]] = {}
    orig_keys: dict[str, dict[tuple[str, ...], tuple[str, ...]]] = {}
    try:
        for req in symbols:
            low_name = req.lower()
            found = data.symbols.find(low_name)
            if found is None:
                continue
            loaded = data.load(found.name)
            sym_vals: dict[tuple[str, ...], float] = {}
            sym_keys: dict[tuple[str, ...], tuple[str, ...]] = {}
            for key, rec in loaded.records.items():
                if loaded.kind in ("var", "equ"):
                    val = float(rec[0])
                elif loaded.kind == "par":
                    val = float(rec)
                else:
                    continue
                low_key = tuple(fold_label(str(k)) for k in key)
                sym_vals[low_key] = val
                sym_keys[low_key] = tuple(str(k) for k in key)
            values[low_name] = sym_vals
            orig_keys[low_name] = sym_keys
    finally:
        data.close()
    return values, orig_keys


def _extract_years(gdx_data: Mapping[str, Mapping[tuple[str, ...], float]]) -> list[str]:
    years: set[str] = set()
    for sym in MACRO_VARIABLES:
        for key in gdx_data.get(sym, {}):
            if key:
                years.add(key[-1])
    if not years:
        for key in gdx_data.get("xp", {}):
            if key:
                years.add(key[-1])
    return sorted(years, key=_year_sort_key)


def _find_non_finite(
    label: str,
    gdx_data: Mapping[str, Mapping[tuple[str, ...], float]],
) -> list[str]:
    bad: list[str] = []
    for sym, records in gdx_data.items():
        for key, val in records.items():
            if not math.isfinite(val):
                bad.append(f"{label}:{sym}({'.'.join(key)})={val}")
                if len(bad) >= 10:
                    return bad
    return bad


def _compare_variables(
    base_data: Mapping[str, Mapping[tuple[str, ...], float]],
    scen_data: Mapping[str, Mapping[tuple[str, ...], float]],
    factors: Mapping[str, float],
    *,
    tolerance: float,
    target_years: Optional[Sequence[str]] = None,
) -> tuple[bool, float, dict[str, Any], list[str]]:
    """Compare scenario variables against ``factor * baseline`` across overlapping years."""
    base_years = set(_extract_years(base_data))
    scen_years = set(_extract_years(scen_data))
    if target_years is not None:
        wanted_years = {fold_label(str(y)) for y in target_years}
        missing_in_scen = sorted(wanted_years - scen_years, key=_year_sort_key)
        missing_in_base = sorted(wanted_years - base_years, key=_year_sort_key)
        compare_years = sorted(wanted_years & base_years & scen_years, key=_year_sort_key)
    else:
        missing_in_scen = []
        missing_in_base = sorted(scen_years - base_years, key=_year_sort_key)
        compare_years = sorted(scen_years & base_years, key=_year_sort_key)

    errors_msg: list[str] = []
    if missing_in_base:
        errors_msg.append(f"Years missing from baseline GDX: {', '.join(missing_in_base)}")
    if missing_in_scen:
        errors_msg.append(f"Target years missing from scenario GDX: {', '.join(missing_in_scen)}")
    if not compare_years:
        errors_msg.append("No overlapping simulation years found between baseline and scenario GDX files.")
        return False, float("inf"), {"years": [], "variables": {}}, errors_msg

    compare_set = set(compare_years)
    per_var: dict[str, Any] = {}
    overall_max = 0.0
    all_ok = not errors_msg

    for sym, factor in factors.items():
        if sym not in base_data:
            errors_msg.append(f"Symbol '{sym}' missing from baseline GDX.")
            all_ok = False
            per_var[sym] = {"status": "missing_baseline", "expected_factor": factor}
            continue
        if sym not in scen_data:
            errors_msg.append(f"Symbol '{sym}' missing from scenario GDX.")
            all_ok = False
            per_var[sym] = {"status": "missing_scenario", "expected_factor": factor}
            continue

        b_map = {k: v for k, v in base_data[sym].items() if k and k[-1] in compare_set}
        s_map = {k: v for k, v in scen_data[sym].items() if k and k[-1] in compare_set}
        keys = sorted(set(b_map) | set(s_map))
        if not keys:
            errors_msg.append(f"Symbol '{sym}' has no records for years {', '.join(compare_years)}.")
            all_ok = False
            per_var[sym] = {"status": "empty", "expected_factor": factor, "count": 0}
            continue

        worst_err = 0.0
        worst_key: Optional[str] = None
        checked = 0
        for k in keys:
            b_val = b_map.get(k, 0.0)
            s_val = s_map.get(k, 0.0)
            expected = factor * b_val
            if not (math.isfinite(b_val) and math.isfinite(s_val) and math.isfinite(expected)):
                worst_err = float("inf")
                worst_key = ".".join(k)
                all_ok = False
                checked += 1
                continue
            if abs(expected) > 1e-6:
                err = abs(s_val - expected) / abs(expected)
            else:
                err = abs(s_val - expected)
            checked += 1
            if err >= worst_err:
                worst_err = err
                worst_key = ".".join(k)

        overall_max = max(overall_max, worst_err)
        var_ok = math.isfinite(worst_err) and worst_err < tolerance
        if not var_ok:
            all_ok = False
            errors_msg.append(
                f"'{sym}' max relative error {worst_err:.2e} at {worst_key} "
                f"(expected factor {factor:g}, tolerance {tolerance:.1e})"
            )
        per_var[sym] = {
            "status": "pass" if var_ok else "fail",
            "expected_factor": factor,
            "max_relative_error": worst_err if math.isfinite(worst_err) else None,
            "worst_key": worst_key,
            "count": checked,
        }

    return all_ok, overall_max, {"years": compare_years, "variables": per_var}, errors_msg


def _failed_draws(sam_sensitivity: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None) -> Optional[CaveatItem]:
    """That draws of the SAM sensitivity check failed. Then it says less, or nothing, about the sectors."""
    raw = sam_sensitivity.to_dict() if hasattr(sam_sensitivity, "to_dict") else sam_sensitivity
    draws = raw.get("perturbations") if isinstance(raw, Mapping) else None
    failed = [draw for draw in draws or () if isinstance(draw, Mapping) and draw.get("solved") is False]
    if not failed:
        return None
    reason = next((f" The first one stopped with: {draw['error']}" for draw in failed if draw.get("error")), "")
    if len(failed) == len(draws):
        title = f"SAM sensitivity check without a result: all {len(draws)} draws failed"
        meaning = "It is not known how much the results depend on the way the SAM was balanced."
    else:
        title = f"SAM sensitivity check incomplete: {len(failed)} of {len(draws)} draws failed"
        meaning = "The results can depend more on the way the SAM was balanced than the other draws show."
    return CaveatItem(
        code="sam_sensitivity_incomplete", severity="warn", scope="SAM sensitivity", title=title, message=meaning + reason,
        details={"failed": len(failed), "draws": len(draws)},
    )


def _parse_sam_sensitivity(
    sam_sensitivity: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Extract normalized flagged high-sensitivity sectors from Item 6 output."""
    if sam_sensitivity is None:
        return []
    raw = sam_sensitivity.to_dict() if hasattr(sam_sensitivity, "to_dict") else sam_sensitivity

    flagged: list[dict[str, Any]] = []
    threshold = 0.05

    if isinstance(raw, Mapping):
        if raw.get("threshold") is not None:
            try:
                threshold = float(raw["threshold"])
            except (TypeError, ValueError):
                threshold = 0.05

        shifts_lookup: dict[str, float] = {}
        raw_shifts = raw.get("sector_shifts")
        if isinstance(raw_shifts, Mapping):
            for sec, val in raw_shifts.items():
                if isinstance(val, Mapping):
                    num = val.get("max_rel_diff", val.get("max_pct_diff", val.get("shift")))
                else:
                    num = val
                try:
                    shifts_lookup[str(sec)] = float(num)
                except (TypeError, ValueError):
                    pass
        elif isinstance(raw_shifts, Sequence) and not isinstance(raw_shifts, (str, bytes)):
            for item in raw_shifts:
                if isinstance(item, Mapping):
                    sec = item.get("sector") or item.get("activity") or item.get("name")
                    num = item.get("max_rel_diff", item.get("max_pct_diff", item.get("shift")))
                    if sec is not None and num is not None:
                        try:
                            shifts_lookup[str(sec)] = float(num)
                        except (TypeError, ValueError):
                            pass

        candidates = None
        for key in ("flagged_sectors", "high_sensitivity_sectors", "sectors"):
            if key in raw and raw[key] is not None:
                candidates = raw[key]
                break

        if isinstance(candidates, Mapping):
            for sec, val in candidates.items():
                try:
                    shift = float(val)
                except (TypeError, ValueError):
                    continue
                if abs(shift) >= threshold:
                    flagged.append({"sector": str(sec), "shift": abs(shift), "threshold": threshold})
        elif isinstance(candidates, Sequence) and not isinstance(candidates, (str, bytes)):
            for item in candidates:
                if isinstance(item, str):
                    flagged.append({
                        "sector": item,
                        "shift": shifts_lookup.get(item),
                        "threshold": threshold,
                    })
                elif isinstance(item, Mapping):
                    sec = item.get("sector") or item.get("activity") or item.get("name")
                    if not sec:
                        continue
                    shift = None
                    is_pct = False
                    for sk in ("max_rel_diff", "rel_diff", "relative_shift", "shift"):
                        if item.get(sk) is not None:
                            shift = float(item[sk])
                            break
                    if shift is None:
                        for pk in ("max_pct_diff", "pct_diff", "pct_change", "percent_shift"):
                            if item.get(pk) is not None:
                                shift = float(item[pk])
                                is_pct = True
                                break
                    item_thr = float(item.get("threshold", threshold))
                    flagged.append({
                        "sector": str(sec),
                        "shift": shift,
                        "is_pct": is_pct,
                        "threshold": item_thr,
                        "year": item.get("year"),
                    })
        elif shifts_lookup:
            for sec, shift in sorted(shifts_lookup.items()):
                if abs(shift) >= threshold:
                    flagged.append({"sector": sec, "shift": abs(shift), "threshold": threshold})

    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if isinstance(item, str):
                flagged.append({"sector": item, "shift": None, "threshold": threshold})
            elif isinstance(item, Mapping):
                sec = item.get("sector") or item.get("activity") or item.get("name")
                if not sec:
                    continue
                shift = None
                is_pct = False
                for sk in ("max_rel_diff", "rel_diff", "relative_shift", "shift"):
                    if item.get(sk) is not None:
                        shift = float(item[sk])
                        break
                if shift is None:
                    for pk in ("max_pct_diff", "pct_diff", "pct_change", "percent_shift"):
                        if item.get(pk) is not None:
                            shift = float(item[pk])
                            is_pct = True
                            break
                flagged.append({
                    "sector": str(sec),
                    "shift": shift,
                    "is_pct": is_pct,
                    "threshold": float(item.get("threshold", threshold)),
                    "year": item.get("year"),
                })

    return flagged


def _check_reference(
    reference_dir: Path,
    base_data: Mapping[str, Mapping[tuple[str, ...], float]],
    *,
    macro_tol: float,
    sector_tol: float,
) -> CheckItem:
    if not reference_dir.is_dir():
        return CheckItem(
            name="reference_comparison",
            title="Reference comparison",
            status="fail",
            summary=f"Reference directory does not exist: {reference_dir}",
            details={"reference_dir": str(reference_dir)},
        )

    macro_csv = reference_dir / "macro.csv"
    sector_csv = reference_dir / "sector_output_xp.csv"
    if not macro_csv.is_file() and not sector_csv.is_file():
        return CheckItem(
            name="reference_comparison",
            title="Reference comparison",
            status="fail",
            summary=(
                f"Neither macro.csv nor sector_output_xp.csv was found in {reference_dir}."
            ),
            details={"reference_dir": str(reference_dir)},
        )

    details: dict[str, Any] = {"reference_dir": str(reference_dir)}
    failures: list[str] = []
    worst_overall = 0.0

    if macro_csv.is_file():
        with open(macro_csv, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        if rows and "run" in rows[0]:
            bau_rows = [r for r in rows if (r.get("run") or "").strip().lower() in ("bau", "baseline")]
            if bau_rows:
                rows = bau_rows
        macro_details: dict[str, Any] = {}
        present_cols = [c for c in MACRO_VARIABLES if rows and c in rows[0]]
        if not rows or not present_cols:
            failures.append("macro.csv contains no comparable macro rows or columns (rgdpmp/gdpmp/er).")
        for var in present_cols:
            if var not in base_data:
                failures.append(f"Baseline GDX is missing '{var}' required by macro.csv.")
                macro_details[var] = {"status": "missing_baseline"}
                continue
            b_map = base_data[var]
            var_worst = 0.0
            worst_year: Optional[str] = None
            missing_years: list[str] = []
            checked = 0
            for row in rows:
                year = fold_label((row.get("year") or "").strip())
                raw_expected = (row.get(var) or "").strip()
                if not year or not raw_expected:
                    continue
                expected = float(raw_expected)
                if (year,) not in b_map:
                    missing_years.append(year)
                    continue
                actual = b_map[(year,)]
                err = abs(actual - expected) / abs(expected) if abs(expected) > 1e-6 else abs(actual - expected)
                checked += 1
                if err >= var_worst:
                    var_worst = err
                    worst_year = year
            if missing_years:
                failures.append(f"macro.csv '{var}' missing years in baseline GDX: {', '.join(missing_years[:5])}")
            ok = not missing_years and checked > 0 and var_worst < macro_tol
            if not ok and not missing_years:
                failures.append(
                    f"macro.csv '{var}' max relative error {var_worst:.2e} in {worst_year} (tol {macro_tol:.1e})"
                )
            worst_overall = max(worst_overall, var_worst)
            macro_details[var] = {
                "status": "pass" if ok else "fail",
                "max_relative_error": var_worst,
                "worst_year": worst_year,
                "count": checked,
                "tolerance": macro_tol,
            }
        details["macro"] = macro_details

    if sector_csv.is_file():
        with open(sector_csv, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        if rows and "run" in rows[0]:
            bau_rows = [r for r in rows if (r.get("run") or "").strip().lower() in ("bau", "baseline")]
            if bau_rows:
                rows = bau_rows
        if "xp" not in base_data:
            failures.append("Baseline GDX is missing 'xp' required by sector_output_xp.csv.")
            details["sector_output_xp"] = {"status": "missing_baseline"}
        else:
            xp_map = base_data["xp"]
            sec_worst = 0.0
            worst_pair: Optional[str] = None
            missing_pairs: list[str] = []
            checked = 0
            for row in rows:
                act = fold_label((row.get("activity") or row.get("sector") or "").strip())
                year = fold_label((row.get("year") or "").strip())
                raw_val = (row.get("level") or row.get("xp") or row.get("value") or "").strip()
                if not act or not year or not raw_val:
                    continue
                expected = float(raw_val)
                if abs(expected) <= 1e-6:
                    continue
                key = (act, year)
                if key not in xp_map:
                    missing_pairs.append(f"{act}.{year}")
                    continue
                actual = xp_map[key]
                err = abs(actual - expected) / abs(expected)
                checked += 1
                if err >= sec_worst:
                    sec_worst = err
                    worst_pair = f"{act} ({year})"
            if missing_pairs:
                failures.append(
                    f"sector_output_xp.csv missing {len(missing_pairs)} entries in baseline GDX "
                    f"(e.g. {', '.join(missing_pairs[:5])})"
                )
            ok = not missing_pairs and checked > 0 and sec_worst < sector_tol
            if not ok and not missing_pairs:
                failures.append(
                    f"sector_output_xp.csv max relative error {sec_worst:.2e} at {worst_pair} (tol {sector_tol:.1e})"
                )
            worst_overall = max(worst_overall, sec_worst)
            details["sector_output_xp"] = {
                "status": "pass" if ok else "fail",
                "max_relative_error": sec_worst,
                "worst_entry": worst_pair,
                "count": checked,
                "tolerance": sector_tol,
            }

    if failures:
        return CheckItem(
            name="reference_comparison",
            title="Reference comparison",
            status="fail",
            summary="Reference comparison exceeded tolerance: " + "; ".join(failures),
            details=details,
            max_relative_error=worst_overall,
            tolerance=sector_tol if sector_csv.is_file() else macro_tol,
        )

    parts: list[str] = []
    if "macro" in details:
        m_max = max(
            (v.get("max_relative_error", 0.0) for v in details["macro"].values() if isinstance(v, Mapping)),
            default=0.0,
        )
        parts.append(f"macro max rel err {m_max:.2e} (< {macro_tol:.1e})")
    if "sector_output_xp" in details:
        s_max = details["sector_output_xp"].get("max_relative_error", 0.0)
        parts.append(f"sector output max rel err {s_max:.2e} (< {sector_tol:.1e})")
    return CheckItem(
        name="reference_comparison",
        title="Reference comparison",
        status="pass",
        summary="Matches user reference files: " + ", ".join(parts) + ".",
        details=details,
        max_relative_error=worst_overall,
        tolerance=sector_tol if sector_csv.is_file() else macro_tol,
    )


def check_run_results(
    run_dir: str | Path,
    *,
    baseline_gdx: str | Path | None = None,
    scenario_gdxs: Mapping[str, str | Path] | None = None,
    solve_records: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    reference_dir: str | Path | None = None,
    sam_sensitivity: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    tolerance: float = 1e-6,
    numtest_factor: Optional[float] = None,
    reference_macro_tol: float = 1e-4,
    reference_sector_tol: float = 1e-3,
    target_years: Optional[Sequence[str | int]] = None,
    option_notes: Sequence[str] = (),
    write_json: bool = True,
) -> VerificationReport:
    """Run all 5 automated post-run verification checks and produce plain-English caveats.

    Checks performed:
      1. ``year_solves``: Every target simulation year solved cleanly with zero primal violations.
      2. ``none_vs_baseline``: No-shock (``none``) scenario reproduces baseline within ``tolerance``.
      3. ``numtest_homogeneity``: Exchange-rate shock moves nominal GDP proportionally while real GDP
         and real sector output stay unchanged within ``tolerance``.
      4. ``reference_comparison``: Optional comparison against user-supplied ``macro.csv`` /
         ``sector_output_xp.csv`` in ``reference_dir``.
      5. ``caveats_and_do_not_use``: Plain-English "Results Not to Use / Caveats" list covering
         infeasible auxiliary sub-models (e.g., ``m_ghgInv``), high-sensitivity SAM sectors, and
         any numerical or check failures.
    """
    run_path = Path(run_dir)
    checks: list[CheckItem] = []
    caveats: list[CaveatItem] = []
    metrics: dict[str, Any] = {}

    # Load baseline GDX if supplied
    base_data: dict[str, dict[tuple[str, ...], float]] = {}
    base_load_error: Optional[str] = None
    if baseline_gdx is not None:
        try:
            base_data, _ = read_gdx_levels(baseline_gdx, CORE_VARIABLES)
            non_finite = _find_non_finite("baseline", base_data)
            if non_finite:
                caveats.append(
                    CaveatItem(
                        code="non_finite_values",
                        severity="do_not_use",
                        scope="Baseline GDX",
                        title="Do NOT use baseline outputs containing NaN/Inf values",
                        message=(
                            "Non-finite values were detected in the baseline GDX results: "
                            + ", ".join(non_finite[:5])
                        ),
                        details={"entries": non_finite},
                    )
                )
        except OpenGAMSError as exc:
            base_load_error = str(exc)

    baseline_years = _extract_years(base_data) if base_data else []
    target_year_strs = [str(y).strip() for y in target_years] if target_years is not None else None

    # ------------------------------------------------------------------
    # Check 1: Every target simulation year solved cleanly
    # ------------------------------------------------------------------
    records, rec_source = _normalize_solve_records(solve_records, run_path)
    auxiliary_failures: list[dict[str, Any]] = []

    if records is None:
        if base_load_error:
            checks.append(
                CheckItem(
                    name="year_solves",
                    title="Simulation year solves",
                    status="fail",
                    summary=f"Could not read baseline results and no solve records were supplied: {base_load_error}",
                    details={"source": rec_source},
                )
            )
        else:
            checks.append(
                CheckItem(
                    name="year_solves",
                    title="Simulation year solves",
                    status="warn",
                    summary=(
                        "No per-year solve status records were supplied; unable to verify solver "
                        "status codes and primal residuals directly."
                    ),
                    details={"source": rec_source, "baseline_years": baseline_years},
                )
            )
    else:
        has_cge = any(
            str(r.get("model_name") or r.get("model") or "").lower().startswith("cge")
            for r in records
        )
        core_records: list[dict[str, Any]] = []
        aux_records: list[dict[str, Any]] = []
        preproc_records: list[dict[str, Any]] = []

        superseded = superseded_solves(records)
        for index, rec in enumerate(records):
            mname = str(rec.get("model_name") or rec.get("model") or "model")
            if rec.get("ipopt_retry"):
                caveats.append(CaveatItem(
                    code="ipopt_retry", severity="info", title="Annual solve retry",
                    scope=f"{mname} ({_infer_year_from_record(rec)}), step {rec.get('step')}",
                    message=str(rec["ipopt_retry"]),
                ))
            if index in superseded:
                status = _format_status_label(
                    _parse_model_status(rec.get("model_status", rec.get("modelstat"))),
                    rec.get("model_status", rec.get("modelstat")),
                )
                year = _infer_year_from_record(rec)
                when = f" ({year})" if year else ""
                caveats.append(
                    CaveatItem(
                        code="superseded_solve_attempt",
                        severity="info",
                        scope=f"{mname}{when}, step {rec.get('step')}",
                        title=f"Retried solve: {mname}{when} first ended {status}",
                        message=(
                            f"An attempt to solve '{mname}'{when} did not end cleanly "
                            f"({_evaluate_record(rec)[1]}). The model solved it again and that retry succeeded, "
                            f"so the failed attempt does not count against this run."
                        ),
                        details={"model_name": mname, "year": year, "step": rec.get("step"), "model_status": status},
                    )
                )
            elif _is_auxiliary_model(mname, rec.get("auxiliary")):
                aux_records.append(rec)
            elif has_cge and _is_preproc_model(mname):
                preproc_records.append(rec)
            elif has_cge and not mname.lower().startswith("cge"):
                # Non-cge sub-model alongside cge solves (e.g., auxiliary calibration model)
                aux_records.append(rec)
            else:
                core_records.append(rec)

        failed_core: list[dict[str, Any]] = []
        solved_years: set[str] = set()
        total_viols = 0
        for rec in core_records:
            ok, reason, viols, infes, m_code = _evaluate_record(rec)
            yr = _infer_year_from_record(rec)
            total_viols += viols
            if ok:
                if yr:
                    solved_years.add(yr)
            else:
                failed_core.append({
                    "model_name": str(rec.get("model_name") or rec.get("model") or ""),
                    "step": rec.get("step") or rec.get("scenario") or rec.get("run"),
                    "year": yr,
                    "model_status": m_code,
                    "primal_violations": viols,
                    "num_infes": infes,
                    "reason": reason,
                })

        # Also check preprocessing models (e.g. SAM balancing)
        failed_preproc: list[dict[str, Any]] = []
        for rec in preproc_records:
            ok, reason, viols, infes, m_code = _evaluate_record(rec)
            if not ok:
                failed_preproc.append({
                    "model_name": str(rec.get("model_name") or rec.get("model") or ""),
                    "reason": reason,
                    "model_status": m_code,
                })

        # Evaluate auxiliary sub-models (flagged in Check 5 as Do Not Use)
        for rec in aux_records:
            ok, reason, viols, infes, m_code = _evaluate_record(rec)
            if not ok:
                mname = str(rec.get("model_name") or rec.get("model") or "auxiliary")
                auxiliary_failures.append({
                    "model_name": mname,
                    "step": rec.get("step") or rec.get("scenario") or rec.get("run"),
                    "year": _infer_year_from_record(rec),
                    "model_status": _format_status_label(m_code, rec.get("model_status", rec.get("modelstat"))),
                    "primal_violations": viols,
                    "num_infes": infes,
                    "reason": reason,
                })

        missing_target_years: list[str] = []
        if target_year_strs is not None and core_records:
            if solved_years:
                missing_target_years = sorted(
                    set(target_year_strs) - solved_years, key=_year_sort_key
                )
            elif len(core_records) < len(target_year_strs):
                missing_target_years = target_year_strs[len(core_records):]

        if not core_records:
            checks.append(
                CheckItem(
                    name="year_solves",
                    title="Simulation year solves",
                    status="fail",
                    summary="No core simulation year solves were recorded.",
                    details={
                        "source": rec_source,
                        "core_solves": 0,
                        "auxiliary_solves": len(aux_records),
                    },
                )
            )
        elif failed_core or failed_preproc or missing_target_years:
            parts: list[str] = []
            if failed_core:
                sample = ", ".join(
                    f"{f['model_name'] or 'year ' + str(f['year'] or '?')} ({f['reason']})"
                    for f in failed_core[:3]
                )
                parts.append(f"{len(failed_core)} core solve(s) failed: {sample}")
            if failed_preproc:
                parts.append(
                    f"{len(failed_preproc)} data/SAM solve(s) failed: "
                    + ", ".join(f["model_name"] for f in failed_preproc[:3])
                )
            if missing_target_years:
                parts.append(f"missing target years: {', '.join(missing_target_years[:6])}")
            checks.append(
                CheckItem(
                    name="year_solves",
                    title="Simulation year solves",
                    status="fail",
                    summary="; ".join(parts) + ".",
                    details={
                        "source": rec_source,
                        "core_solves": len(core_records),
                        "failed_core": failed_core,
                        "failed_preproc": failed_preproc,
                        "missing_target_years": missing_target_years,
                        "total_primal_violations": total_viols,
                        "auxiliary_failures": len(auxiliary_failures),
                    },
                )
            )
        else:
            yr_note = (
                f" ({min(solved_years, key=_year_sort_key)}–{max(solved_years, key=_year_sort_key)})"
                if solved_years
                else ""
            )
            aux_note = (
                f" Note: {len(auxiliary_failures)} auxiliary sub-model(s) did not converge — see Caveats."
                if auxiliary_failures
                else ""
            )
            checks.append(
                CheckItem(
                    name="year_solves",
                    title="Simulation year solves",
                    status="pass",
                    summary=(
                        f"All {len(core_records)} simulation year solve(s){yr_note} converged cleanly "
                        f"with zero primal violations.{aux_note}"
                    ),
                    details={
                        "source": rec_source,
                        "core_solves": len(core_records),
                        "solved_years": sorted(solved_years, key=_year_sort_key),
                        "total_primal_violations": 0,
                        "auxiliary_failures": len(auxiliary_failures),
                    },
                )
            )
        metrics["core_solves"] = len(core_records)
        metrics["auxiliary_failures"] = len(auxiliary_failures)

    # Normalize scenario_gdxs lookup (case-insensitive)
    scen_paths: dict[str, Path] = {}
    scen_display_names: dict[str, str] = {}
    if scenario_gdxs:
        for name, path in scenario_gdxs.items():
            low = str(name).strip().lower()
            scen_paths[low] = Path(path)
            scen_display_names[low] = str(name)

    scenarios_checked: list[str] = []

    # ------------------------------------------------------------------
    # Check 2: No-shock ('none') scenario matches baseline
    # ------------------------------------------------------------------
    if "none" not in scen_paths:
        checks.append(
            CheckItem(
                name="none_vs_baseline",
                title="No-shock ('none') reproducibility",
                status="skip",
                summary="No-shock ('none') scenario was not included in this run.",
                tolerance=tolerance,
            )
        )
    elif base_load_error or not base_data:
        checks.append(
            CheckItem(
                name="none_vs_baseline",
                title="No-shock ('none') reproducibility",
                status="fail",
                summary=f"Cannot compare 'none' scenario because baseline GDX could not be loaded: {base_load_error or 'not provided'}",
                tolerance=tolerance,
            )
        )
    else:
        scenarios_checked.append(scen_display_names["none"])
        try:
            none_data, _ = read_gdx_levels(scen_paths["none"], CORE_VARIABLES)
            non_finite = _find_non_finite("none", none_data)
            if non_finite:
                caveats.append(
                    CaveatItem(
                        code="non_finite_values",
                        severity="do_not_use",
                        scope="Scenario: none",
                        title="Do NOT use 'none' scenario outputs containing NaN/Inf values",
                        message="Non-finite values were detected in 'none' scenario GDX: " + ", ".join(non_finite[:5]),
                        details={"entries": non_finite},
                    )
                )
            ok, max_err, detail, errs = _compare_variables(
                base_data,
                none_data,
                {v: 1.0 for v in CORE_VARIABLES},
                tolerance=tolerance,
                target_years=target_year_strs,
            )
            metrics["none_max_relative_error"] = max_err if math.isfinite(max_err) else None
            if ok:
                checks.append(
                    CheckItem(
                        name="none_vs_baseline",
                        title="No-shock ('none') reproducibility",
                        status="pass",
                        summary=(
                            f"No-shock ('none') scenario matches baseline across rgdpmp, gdpmp, er, and xp "
                            f"(max relative error {max_err:.2e} < {tolerance:.1e})."
                        ),
                        details=detail,
                        max_relative_error=max_err,
                        tolerance=tolerance,
                    )
                )
            else:
                checks.append(
                    CheckItem(
                        name="none_vs_baseline",
                        title="No-shock ('none') reproducibility",
                        status="fail",
                        summary="No-shock ('none') scenario diverged from baseline: " + "; ".join(errs),
                        details=detail,
                        max_relative_error=max_err if math.isfinite(max_err) else None,
                        tolerance=tolerance,
                    )
                )
        except OpenGAMSError as exc:
            checks.append(
                CheckItem(
                    name="none_vs_baseline",
                    title="No-shock ('none') reproducibility",
                    status="fail",
                    summary=f"Could not load 'none' scenario GDX: {exc}",
                    tolerance=tolerance,
                )
            )

    # ------------------------------------------------------------------
    # Check 3: Exchange-rate homogeneity test ('numtest')
    # ------------------------------------------------------------------
    if "numtest" not in scen_paths:
        checks.append(
            CheckItem(
                name="numtest_homogeneity",
                title="Exchange-rate homogeneity ('numtest')",
                status="skip",
                summary="Exchange-rate homogeneity ('numtest') scenario was not included in this run.",
                tolerance=tolerance,
            )
        )
    elif base_load_error or not base_data:
        checks.append(
            CheckItem(
                name="numtest_homogeneity",
                title="Exchange-rate homogeneity ('numtest')",
                status="fail",
                summary=f"Cannot run 'numtest' check because baseline GDX could not be loaded: {base_load_error or 'not provided'}",
                tolerance=tolerance,
            )
        )
    else:
        scenarios_checked.append(scen_display_names["numtest"])
        try:
            num_data, _ = read_gdx_levels(scen_paths["numtest"], CORE_VARIABLES)
            non_finite = _find_non_finite("numtest", num_data)
            if non_finite:
                caveats.append(
                    CaveatItem(
                        code="non_finite_values",
                        severity="do_not_use",
                        scope="Scenario: numtest",
                        title="Do NOT use 'numtest' scenario outputs containing NaN/Inf values",
                        message="Non-finite values were detected in 'numtest' GDX: " + ", ".join(non_finite[:5]),
                        details={"entries": non_finite},
                    )
                )

            b_er = base_data.get("er", {})
            s_er = num_data.get("er", {})
            overlap_er = sorted(set(b_er) & set(s_er), key=lambda k: _year_sort_key(k[-1]))

            year_ratios: dict[str, float] = {}
            for k in overlap_er:
                yr = fold_label(str(k[-1]))
                if abs(b_er[k]) > 1e-12 and math.isfinite(s_er[k]) and math.isfinite(b_er[k]):
                    year_ratios[yr] = s_er[k] / b_er[k]

            ordered_years = sorted(year_ratios.keys(), key=_year_sort_key)
            unshocked_years: list[str] = []
            shocked_years: list[str] = []
            saw_shocked = False
            post_shock_unshocked: list[str] = []
            for yr in ordered_years:
                ratio = year_ratios[yr]
                if abs(ratio - 1.0) <= 1e-4:
                    if saw_shocked:
                        post_shock_unshocked.append(yr)
                    else:
                        unshocked_years.append(yr)
                else:
                    saw_shocked = True
                    shocked_years.append(yr)

            factor = numtest_factor
            if factor is None and shocked_years:
                factor = year_ratios[shocked_years[0]]
            elif factor is None and ordered_years:
                factor = year_ratios[ordered_years[0]]

            if factor is None or not math.isfinite(factor) or factor <= 0.0:
                checks.append(
                    CheckItem(
                        name="numtest_homogeneity",
                        title="Exchange-rate homogeneity ('numtest')",
                        status="fail",
                        summary="Could not determine exchange-rate shock factor from 'er' in 'numtest' GDX.",
                        tolerance=tolerance,
                    )
                )
            elif not shocked_years or abs(factor - 1.0) <= 1e-4:
                checks.append(
                    CheckItem(
                        name="numtest_homogeneity",
                        title="Exchange-rate homogeneity ('numtest')",
                        status="fail",
                        summary=(
                            f"Exchange rate in 'numtest' did not change relative to baseline in any simulation year "
                            f"(observed factor {factor:.6f}); cannot verify price homogeneity."
                        ),
                        details={"observed_factor": factor, "years_observed": ordered_years},
                        tolerance=tolerance,
                    )
                )
            elif post_shock_unshocked:
                checks.append(
                    CheckItem(
                        name="numtest_homogeneity",
                        title="Exchange-rate homogeneity ('numtest')",
                        status="fail",
                        summary=(
                            "Exchange rate reverted to baseline after shock started in year(s): "
                            + ", ".join(post_shock_unshocked)
                        ),
                        details={
                            "observed_factor": factor,
                            "shocked_years": shocked_years,
                            "post_shock_unshocked": post_shock_unshocked,
                        },
                        tolerance=tolerance,
                    )
                )
            else:
                # Filter target years if provided: compare base years at 1.0x and shocked years at factor
                req_years = {fold_label(str(y)) for y in target_year_strs} if target_year_strs is not None else None
                base_cmp_years = [y for y in unshocked_years if req_years is None or y in req_years]
                shocked_cmp_years = [y for y in shocked_years if req_years is None or y in req_years]

                # Ensure every requested target year is accounted for in either base or shocked years
                missing_targets: list[str] = []
                if req_years is not None:
                    covered = set(base_cmp_years) | set(shocked_cmp_years)
                    missing_targets = sorted(req_years - covered, key=_year_sort_key)

                all_ok = not missing_targets
                errs: list[str] = []
                if missing_targets:
                    errs.append(
                        f"Target years missing from numtest/baseline comparison: {', '.join(missing_targets)}"
                    )
                max_err = 0.0
                detail: dict[str, Any] = {
                    "er_shock_factor": factor,
                    "er_shock_pct": (factor - 1.0) * 100.0,
                    "base_years": unshocked_years,
                    "shocked_years": shocked_years,
                }

                if base_cmp_years:
                    ok_base, err_base, detail_base, errs_base = _compare_variables(
                        base_data,
                        num_data,
                        {v: 1.0 for v in CORE_VARIABLES},
                        tolerance=tolerance,
                        target_years=base_cmp_years,
                    )
                    all_ok = all_ok and ok_base
                    if math.isfinite(err_base):
                        max_err = max(max_err, err_base)
                    detail["base_year_check"] = detail_base
                    errs.extend(errs_base)

                if shocked_cmp_years:
                    ok_shk, err_shk, detail_shk, errs_shk = _compare_variables(
                        base_data,
                        num_data,
                        {"er": factor, "gdpmp": factor, "rgdpmp": 1.0, "xp": 1.0},
                        tolerance=tolerance,
                        target_years=shocked_cmp_years,
                    )
                    all_ok = all_ok and ok_shk
                    if math.isfinite(err_shk):
                        max_err = max(max_err, err_shk)
                    detail["shocked_year_check"] = detail_shk
                    errs.extend(errs_shk)
                else:
                    all_ok = False
                    errs.append("No shocked simulation years overlapped the requested target years.")

                metrics["numtest_factor"] = factor
                metrics["numtest_max_relative_error"] = max_err if math.isfinite(max_err) else None
                pct_str = f"{(factor - 1.0) * 100.0:+.1f}%"
                if all_ok:
                    checks.append(
                        CheckItem(
                            name="numtest_homogeneity",
                            title="Exchange-rate homogeneity ('numtest')",
                            status="pass",
                            summary=(
                                f"Price homogeneity passed for {pct_str} ER shock across {len(shocked_cmp_years)} shocked year(s)"
                                + (f" (base year {', '.join(base_cmp_years)} unshocked)" if base_cmp_years else "")
                                + f": nominal GDP (gdpmp) scaled proportionally while real GDP (rgdpmp) and real sector output (xp) "
                                f"remained unchanged (max relative error {max_err:.2e} < {tolerance:.1e})."
                            ),
                            details=detail,
                            max_relative_error=max_err,
                            tolerance=tolerance,
                        )
                    )
                else:
                    checks.append(
                        CheckItem(
                            name="numtest_homogeneity",
                            title="Exchange-rate homogeneity ('numtest')",
                            status="fail",
                            summary=(
                                f"Price homogeneity failed for {pct_str} ER shock: " + "; ".join(errs)
                            ),
                            details=detail,
                            max_relative_error=max_err if math.isfinite(max_err) else None,
                            tolerance=tolerance,
                        )
                    )
        except OpenGAMSError as exc:
            checks.append(
                CheckItem(
                    name="numtest_homogeneity",
                    title="Exchange-rate homogeneity ('numtest')",
                    status="fail",
                    summary=f"Could not load 'numtest' scenario GDX: {exc}",
                    tolerance=tolerance,
                )
            )

    # Track any additional scenarios present beyond none/numtest
    for low, disp in scen_display_names.items():
        if disp not in scenarios_checked:
            scenarios_checked.append(disp)

    # ------------------------------------------------------------------
    # Check 4: Optional external reference comparison
    # ------------------------------------------------------------------
    if reference_dir is None:
        checks.append(
            CheckItem(
                name="reference_comparison",
                title="Reference comparison",
                status="skip",
                summary="No external reference directory provided (--reference-dir).",
            )
        )
    elif base_load_error or not base_data:
        checks.append(
            CheckItem(
                name="reference_comparison",
                title="Reference comparison",
                status="fail",
                summary=f"Cannot compare against reference directory because baseline GDX failed to load: {base_load_error or 'not provided'}",
            )
        )
    else:
        checks.append(
            _check_reference(
                Path(reference_dir),
                base_data,
                macro_tol=reference_macro_tol,
                sector_tol=reference_sector_tol,
            )
        )

    # ------------------------------------------------------------------
    # Check 5: Plain-English "Results Not to Use / Caveats"
    # ------------------------------------------------------------------
    for aux in auxiliary_failures:
        mname = aux["model_name"]
        is_ghg = "ghg" in mname.lower() or "emiss" in mname.lower()
        if is_ghg:
            caveats.append(
                CaveatItem(
                    code="auxiliary_submodel_infeasible",
                    severity="do_not_use",
                    scope=f"{mname} (GHG emissions inventory)",
                    title=f"Do NOT use GHG emissions inventory outputs ({mname})",
                    message=(
                        f"The auxiliary emissions inventory sub-model '{mname}' did not converge cleanly "
                        f"({aux['reason']}). Do NOT report or use GHG emissions inventory figures from "
                        f"this run. Core macroeconomic (GDP) and sectoral CGE outputs remain usable if "
                        f"the core simulation checks passed."
                    ),
                    details=aux,
                )
            )
        else:
            caveats.append(
                CaveatItem(
                    code="auxiliary_submodel_infeasible",
                    severity="do_not_use",
                    scope=mname,
                    title=f"Do NOT use outputs from auxiliary sub-model '{mname}'",
                    message=(
                        f"Auxiliary sub-model '{mname}' did not converge cleanly ({aux['reason']}). "
                        f"Do NOT use outputs generated by '{mname}' from this run."
                    ),
                    details=aux,
                )
            )

    if (failed := _failed_draws(sam_sensitivity)) is not None:
        caveats.append(failed)
    flagged_sectors = _parse_sam_sensitivity(sam_sensitivity)
    for item in flagged_sectors:
        sec = item["sector"]
        shift = item.get("shift")
        thr = float(item.get("threshold", 0.05))
        thr_pct = thr * 100.0 if thr <= 1.0 else thr
        if shift is not None:
            pct_val = shift if item.get("is_pct") else shift * 100.0
            shift_desc = f"shifted by {pct_val:.1f}% across near-optimal SAM balances (threshold {thr_pct:.1f}%)"
        else:
            shift_desc = f"exceeded the {thr_pct:.1f}% SAM-balancing sensitivity threshold"
        caveats.append(
            CaveatItem(
                code="sam_high_sensitivity",
                severity="warn",
                scope=f"Sector: {sec}",
                title=f"High SAM-balancing sensitivity in sector '{sec}'",
                message=(
                    f"Baseline output for sector '{sec}' {shift_desc}. Interpret small policy shocks "
                    f"for this sector with caution: this is an informational data-flatness finding in "
                    f"the SAM balancing step, not a solver failure."
                ),
                details=item,
            )
        )

    failed_check_names = [c.name for c in checks if c.status == "fail"]
    if failed_check_names:
        caveats.append(
            CaveatItem(
                code="failed_verification_checks",
                severity="do_not_use",
                scope="Run verification",
                title="Do NOT publish results until failed verification checks are resolved",
                message=(
                    "One or more core verification checks failed ("
                    + ", ".join(failed_check_names)
                    + "). Review the check details before relying on outputs from this run."
                ),
                details={"failed_checks": failed_check_names},
            )
        )

    caveats += [CaveatItem("option_not_used", "warn", "all", note, "Check this option in manage.toml.") for note in option_notes]
    do_not_use_count = sum(1 for c in caveats if c.severity == "do_not_use")
    warn_caveat_count = sum(1 for c in caveats if c.severity == "warn")
    if do_not_use_count or warn_caveat_count:
        checks.append(
            CheckItem(
                name="caveats_and_do_not_use",
                title="Results Not to Use & Caveats",
                status="warn",
                summary=(
                    f"{do_not_use_count} 'Do Not Use' warning(s) and {warn_caveat_count} advisory "
                    f"caveat(s) flagged. Read the Caveats section carefully before using affected outputs."
                ),
                details={
                    "do_not_use_count": do_not_use_count,
                    "warn_count": warn_caveat_count,
                    "scopes": [c.scope for c in caveats],
                },
            )
        )
    else:
        checks.append(
            CheckItem(
                name="caveats_and_do_not_use",
                title="Results Not to Use & Caveats",
                status="pass",
                summary="No unusable auxiliary outputs or high-sensitivity SAM caveats were detected."
                + (f" {len(caveats)} informational note(s) under Caveats." if caveats else ""),
                details={"do_not_use_count": 0, "warn_count": 0},
            )
        )

    # Determine overall status
    if any(c.status == "fail" for c in checks):
        overall = "FAIL"
    elif any(c.status == "warn" for c in checks) or any(
        c.severity in ("do_not_use", "warn") for c in caveats
    ):
        overall = "WARN"
    else:
        overall = "PASS"

    report = VerificationReport(
        overall_status=overall,
        checks=checks,
        caveats=caveats,
        years_checked=baseline_years,
        scenarios_checked=scenarios_checked,
        metrics=metrics,
        run_dir=str(run_path),
    )

    if write_json:
        run_path.mkdir(parents=True, exist_ok=True)
        (run_path / "verification.json").write_text(
            json.dumps(report.to_dict(), indent=2) + "\n",
            encoding="utf-8",
        )

    return report
