"""Run a GAMS program with OpenGAMS 0.6.3 and compare results against a real GAMS .lst file.

Usage:
    /data/workspace/refgams/.venv/bin/python -I /data/workspace/refgams/tool/compare.py \
        --gms path/to/model.gms --lst path/to/model.lst [--root path/to/data_dir] \
        [--timeout 300] [--allow-exec] [--solver auto] [--json-out out.json]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from gams_lst_parser import ParsedDisplay, ParsedListing, ParsedSolve, PrintedNumber, SolRow, parse_gams_lst

VENV_PYTHON = Path("/data/workspace/refgams/.venv/bin/python")


# ---------------------------------------------------------------------------
# Worker: runs inside isolated subprocess using OpenGAMS 0.6.3
# ---------------------------------------------------------------------------

def _encode_og_val(val: Any) -> dict[str, Any]:
    from opengams.gdx.model import is_eps, is_na

    if val is None:
        return {"kind": "none", "val": None}
    f = float(val)
    if is_eps(f):
        return {"kind": "eps", "val": 0.0}
    if math.isnan(f):
        return {"kind": "na" if is_na(f) else "undf", "val": None}
    if math.isinf(f):
        return {"kind": "pinf" if f > 0 else "ninf", "val": None}
    return {"kind": "num", "val": f}


def _worker_run(
    gms_path: str,
    solver: Optional[str],
    allow_exec: bool,
    gams_args: dict[str, str],
    out_json: str,
    lst_out: Optional[str],
) -> None:
    import opengams
    from opengams.errors import OpenGAMSError
    from opengams.ir import EqSense
    from opengams.reporting.listing import generate_listing

    p = Path(gms_path)
    source = p.read_text(encoding="utf-8", errors="replace")
    t0 = time.perf_counter()
    payload: dict[str, Any] = {
        "opengams_version": opengams.__version__,
        "opengams_file": opengams.__file__,
        "status": "ok",
        "error": None,
        "error_type": None,
        "elapsed_s": 0.0,
        "solves": [],
        "displays": [],
        "log": [],
    }
    try:
        ctx = opengams.run_gams(
            source,
            solver=None if (not solver or solver == "auto") else solver,
            base_dir=str(p.parent),
            allow_file_io=True,
            allow_exec=allow_exec,
            gams_args=gams_args or None,
            filename=p.name,
        )
        payload["elapsed_s"] = round(time.perf_counter() - t0, 4)
        payload["log"] = list(ctx.log[-50:])

        if lst_out:
            Path(lst_out).write_text(generate_listing(ctx), encoding="utf-8")

        # Extract all solves at full precision
        for idx, sr in enumerate(ctx.solves, start=1):
            prob = sr.problem
            res = sr.result
            eq_rows = []
            if res.primal:
                for eq in prob.equations:
                    if eq.sense == EqSense.EQ:
                        lo, up = eq.rhs - eq.level_shift, eq.rhs - eq.level_shift
                    elif eq.sense == EqSense.LE:
                        lo, up = float("-inf"), eq.rhs - eq.level_shift
                    elif eq.sense == EqSense.GE:
                        lo, up = eq.rhs - eq.level_shift, float("inf")
                    else:
                        lo, up = float("-inf"), float("inf")
                    lvl = res.equation_levels[eq.row] - eq.level_shift if eq.row < len(res.equation_levels) else 0.0
                    mrg = res.duals[eq.row] if eq.row < len(res.duals) else 0.0
                    eq_rows.append({
                        "symbol": ctx.names.get(eq.symbol, eq.symbol),
                        "key": list(eq.indices),
                        "lower": _encode_og_val(lo),
                        "level": _encode_og_val(lvl),
                        "upper": _encode_og_val(up),
                        "marginal": _encode_og_val(mrg),
                    })
            var_rows = []
            if res.primal:
                for v in prob.variables:
                    lvl = res.primal[v.col] if v.col < len(res.primal) else 0.0
                    mrg = res.reduced_costs[v.col] if v.col < len(res.reduced_costs) else 0.0
                    var_rows.append({
                        "symbol": ctx.names.get(v.symbol, v.symbol),
                        "key": list(v.indices),
                        "lower": _encode_og_val(v.lower),
                        "level": _encode_og_val(lvl),
                        "upper": _encode_og_val(v.upper),
                        "marginal": _encode_og_val(mrg),
                    })
            payload["solves"].append({
                "index": idx,
                "line": sr.line,
                "model_name": ctx.names.get(prob.model_name, prob.model_name),
                "model_type": prob.problem_type.value.upper(),
                "sense": prob.sense.value.upper() if prob.sense else "",
                "objective_var": ctx.names.get(prob.objective_var, prob.objective_var) if prob.objective_var else "",
                "solver_name": res.solver_name,
                "solver_status_code": int(res.solve_status.value),
                "solver_status_name": res.solve_status.name,
                "model_status_code": int(res.model_status.value),
                "model_status_name": res.model_status.name,
                "objective_value": _encode_og_val(res.objective_value) if res.objective_value is not None else None,
                "num_eqs": prob.num_eqs,
                "num_vars": prob.num_vars,
                "num_nonzeros": prob.num_nonzeros,
                "num_discrete_vars": prob.num_discrete_vars,
                "solve_time": round(float(res.solve_time), 4),
                "iterations": int(res.iterations),
                "message": res.message or "",
                "equations": eq_rows,
                "variables": var_rows,
            })

        # Extract all displays at full precision
        for idx, rec in enumerate(ctx.displays, start=1):
            if isinstance(rec.data, str):
                continue  # text message
            name, dot, attr = rec.label.partition(".")
            full_label = ctx.names.get(name, name) + dot + (attr.upper() if attr else "")
            if isinstance(rec.data, (int, float)):
                payload["displays"].append({
                    "index": idx,
                    "line": rec.line,
                    "kind": rec.kind.upper(),
                    "symbol": ctx.names.get(name, name),
                    "attr": attr.upper(),
                    "full_label": full_label,
                    "is_scalar": True,
                    "decimals": rec.decimals,
                    "value": _encode_og_val(rec.data),
                })
            elif isinstance(rec.data, dict):
                entries = []
                for k, v in rec.data.items():
                    key_list = list(k) if isinstance(k, tuple) else [str(k)]
                    if isinstance(v, (int, float)):
                        entries.append({"key": key_list, "value": _encode_og_val(v)})
                    else:
                        entries.append({"key": key_list, "value": {"kind": "yes", "val": None}})
                payload["displays"].append({
                    "index": idx,
                    "line": rec.line,
                    "kind": rec.kind.upper(),
                    "symbol": ctx.names.get(name, name),
                    "attr": attr.upper(),
                    "full_label": full_label,
                    "is_scalar": False,
                    "decimals": rec.decimals,
                    "entries": entries,
                })
            else:
                # Set or list
                payload["displays"].append({
                    "index": idx,
                    "line": rec.line,
                    "kind": rec.kind.upper() or "SET",
                    "symbol": ctx.names.get(name, name),
                    "attr": attr.upper(),
                    "full_label": full_label,
                    "is_scalar": False,
                    "decimals": rec.decimals,
                    "entries": [],
                })
    except (OpenGAMSError, RecursionError) as exc:
        payload["elapsed_s"] = round(time.perf_counter() - t0, 4)
        payload["status"] = "error"
        payload["error_type"] = type(exc).__name__
        payload["error"] = str(exc)
    except Exception as exc:
        payload["elapsed_s"] = round(time.perf_counter() - t0, 4)
        payload["status"] = "crash"
        payload["error_type"] = type(exc).__name__
        payload["error"] = str(exc)

    Path(out_json).write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# Subprocess runner in isolated temp dir
# ---------------------------------------------------------------------------

def run_opengams_isolated(
    gms_path: Path,
    workspace_root: Optional[Path] = None,
    timeout: int = 300,
    allow_exec: bool = False,
    solver: Optional[str] = None,
    gams_args: Optional[dict[str, str]] = None,
    save_lst_to: Optional[Path] = None,
) -> dict[str, Any]:
    """Copy program + data into an isolated temp directory and run OpenGAMS 0.6.3."""
    gms_resolved = gms_path.resolve()
    root_resolved = workspace_root.resolve() if workspace_root else gms_resolved.parent
    rel_gms = gms_resolved.relative_to(root_resolved)

    with tempfile.TemporaryDirectory(prefix="refgams-run-") as tmp:
        tmp_path = Path(tmp)
        work_dir = tmp_path / "work"
        out_json = tmp_path / "result.json"
        lst_tmp = tmp_path / "og.lst" if save_lst_to else None

        def _ignore(dirpath: str, names: list[str]) -> set[str]:
            ignored = set()
            for name in names:
                if name in (".git", "__pycache__") or name.endswith(".pyc"):
                    ignored.add(name)
            return ignored

        shutil.copytree(root_resolved, work_dir, ignore=_ignore, symlinks=False)
        target_gms = work_dir / rel_gms

        cmd = [
            str(VENV_PYTHON),
            "-I",
            str(Path(__file__).resolve()),
            "--_worker",
            str(target_gms),
            "--_out",
            str(out_json),
        ]
        if solver:
            cmd += ["--solver", solver]
        if allow_exec:
            cmd += ["--allow-exec"]
        if lst_tmp:
            cmd += ["--_lst-out", str(lst_tmp)]
        for k, v in (gams_args or {}).items():
            cmd += ["--gams-arg", f"{k}={v}"]

        env = {
            **os.environ,
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
        }
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            cwd=str(target_gms.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            return {
                "status": "timeout",
                "error_type": "TimeoutExpired",
                "error": f"Timed out after {timeout}s",
                "elapsed_s": round(time.perf_counter() - t0, 4),
                "solves": [],
                "displays": [],
            }

        if lst_tmp and lst_tmp.exists() and save_lst_to:
            save_lst_to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(lst_tmp, save_lst_to)

        if out_json.exists():
            return json.loads(out_json.read_text(encoding="utf-8"))

        return {
            "status": "crash",
            "error_type": f"ExitCode{proc.returncode}",
            "error": (stderr or stdout)[-500:],
            "elapsed_s": round(time.perf_counter() - t0, 4),
            "solves": [],
            "displays": [],
        }


# ---------------------------------------------------------------------------
# Number-by-number comparison engine
# ---------------------------------------------------------------------------

def compare_one_value(
    gams: PrintedNumber,
    og: dict[str, Any],
    close_abs: float = 1e-5,
    close_rel: float = 1e-4,
) -> tuple[str, float, float]:
    """Compare one GAMS PrintedNumber against one OpenGAMS value dict.

    Returns (verdict, abs_diff, rel_diff) where verdict is one of:
      'equal_exact'  - matches within GAMS printed digits (or exact special value match)
      'equal_close'  - outside printed digits, but within (close_abs, close_rel) solver tolerance
      'eps_vs_zero'  - one is EPS and the other is 0 (or <= 1e-9)
      'different'    - genuine mismatch
    """
    gk = gams.kind
    ok = og["kind"]

    if gk in ("pinf", "ninf", "na", "undf"):
        return ("equal_exact", 0.0, 0.0) if gk == ok else ("different", math.inf, math.inf)
    if ok in ("pinf", "ninf", "na", "undf", "none"):
        return ("different", math.inf, math.inf)

    if gk == "eps":
        if ok == "eps":
            return ("equal_exact", 0.0, 0.0)
        if ok == "num":
            ov = abs(float(og["val"]))
            if ov <= 1e-9:
                return ("eps_vs_zero", ov, ov)
            if ov <= close_abs:
                return ("equal_close", ov, ov)
            return ("different", ov, ov)
        return ("different", math.inf, math.inf)

    if gk == "dot_zero":
        if ok == "eps":
            return ("eps_vs_zero", 0.0, 0.0)
        if ok == "num":
            ov = abs(float(og["val"]))
            if ov <= 1e-9:
                return ("equal_exact", ov, ov)
            if ov <= close_abs:
                return ("equal_close", ov, ov)
            return ("different", ov, ov)
        return ("different", math.inf, math.inf)

    # gk == 'num'
    assert gams.value is not None
    gv = gams.value
    if ok == "eps":
        if abs(gv) <= gams.ulp_half + 1e-12:
            return ("eps_vs_zero", abs(gv), abs(gv))
        return ("different", abs(gv), 1.0)

    ov = float(og["val"])
    diff = abs(ov - gv)
    scale = max(1.0, abs(gv), abs(ov))
    rel = diff / scale

    # Exact within printed digits (plus tiny float rounding cushion)
    if diff <= gams.ulp_half + 1e-12 * max(1.0, abs(gv)):
        return ("equal_exact", diff, rel)

    # Within solver tolerance
    if diff <= max(close_abs, close_rel * max(abs(gv), abs(ov))):
        return ("equal_close", diff, rel)

    return ("different", diff, rel)


def _key_variants(sym: str, key: tuple[str, ...]) -> tuple[tuple[str, tuple[str, ...]], tuple[str, str]]:
    s = sym.lower()
    t = tuple(k.lower() for k in key)
    j = ".".join(t)
    return (s, t), (s, j)


def _norm_disp_key(key: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(k.lower() for k in key)


def compare_listing_with_og(parsed: ParsedListing, og: dict[str, Any]) -> dict[str, Any]:
    """Compare parsed GAMS .lst against OpenGAMS run payload, counting EVERY number."""
    report: dict[str, Any] = {
        "gams_version": parsed.gams_version,
        "og_status": og.get("status"),
        "og_error": og.get("error"),
        "og_error_type": og.get("error_type"),
        "og_elapsed_s": og.get("elapsed_s"),
        "gams_solves": len(parsed.solves),
        "og_solves": len(og.get("solves", [])),
        "gams_displays": len(parsed.displays),
        "og_displays": len(og.get("displays", [])),
        "unparsed_lines": [],
        "counts": {
            "total_gams_numbers": 0,
            "numbers_compared": 0,
            "numbers_not_compared": 0,
            "equal_exact": 0,
            "equal_close": 0,
            "eps_vs_zero": 0,
            "different": 0,
            "missing_in_og": 0,
            "extra_in_og": 0,
            "sparse_zeros_omitted": 0,
        },
        "by_category": {
            cat: {
                "compared": 0, "equal_exact": 0, "equal_close": 0,
                "eps_vs_zero": 0, "different": 0, "missing_in_og": 0, "extra_in_og": 0,
            }
            for cat in ("objective", "eq_bounds", "eq_level", "eq_marginal", "var_bounds", "var_level", "var_marginal", "display")
        },
        "solve_comparisons": [],
        "display_comparisons": [],
        "status_mismatches": [],
        "worst_diffs": [],
        "notes": [],
    }

    # Gather unparsed lines from parser
    for gs in parsed.solves:
        for u in gs.unparsed_lines:
            report["unparsed_lines"].append(f"Solve#{gs.index}: {u}")
    for gd in parsed.displays:
        for u in gd.unparsed_lines:
            report["unparsed_lines"].append(f"Display#{gd.index} ({gd.full_label}): {u}")

    def _record(cat: str, verdict: str, where: str, g_raw: str, og_val: Any, diff: float, rel: float) -> None:
        c = report["counts"]
        bc = report["by_category"][cat]
        c["numbers_compared"] += 1
        bc["compared"] += 1
        c[verdict] += 1
        bc[verdict] += 1
        if verdict in ("different", "equal_close"):
            report["worst_diffs"].append({
                "category": cat,
                "verdict": verdict,
                "where": where,
                "gams": g_raw,
                "og": og_val,
                "abs_diff": diff if math.isfinite(diff) else str(diff),
                "rel_diff": rel if math.isfinite(rel) else str(rel),
            })

    # Count ALL numbers in GAMS .lst first so nothing is ever lost
    for gs in parsed.solves:
        if gs.objective_value is not None and gs.objective_value.is_numeric:
            report["counts"]["total_gams_numbers"] += 1
        for row in gs.equations:
            report["counts"]["total_gams_numbers"] += sum(
                1 for pn in (row.lower, row.level, row.upper, row.marginal) if pn.is_numeric
            )
        for row in gs.variables:
            report["counts"]["total_gams_numbers"] += sum(
                1 for pn in (row.lower, row.level, row.upper, row.marginal) if pn.is_numeric
            )
    for gd in parsed.displays:
        if gd.kind == "SET":
            continue
        for pv in gd.values.values():
            if pv.is_numeric:
                report["counts"]["total_gams_numbers"] += 1

    if og.get("status") != "ok":
        report["counts"]["numbers_not_compared"] = report["counts"]["total_gams_numbers"]
        report["notes"].append(f"OpenGAMS did not complete ({og.get('status')}: {og.get('error')})")
        return report

    # ---- Compare Solves ----
    og_solves = og.get("solves", [])
    n_solves = min(len(parsed.solves), len(og_solves))
    if len(parsed.solves) != len(og_solves):
        report["notes"].append(f"Solve count mismatch: GAMS={len(parsed.solves)}, OpenGAMS={len(og_solves)}")

    for si in range(n_solves):
        gs = parsed.solves[si]
        os_ = og_solves[si]
        sc: dict[str, Any] = {
            "index": si + 1,
            "model": gs.model_name,
            "type": gs.model_type,
            "gams_solver": gs.solver,
            "og_solver": os_["solver_name"],
            "gams_sstat": gs.solver_status_code,
            "og_sstat": os_["solver_status_code"],
            "gams_mstat": gs.model_status_code,
            "og_mstat": os_["model_status_code"],
            "gams_obj": gs.objective_value.raw if gs.objective_value else None,
            "og_obj": os_["objective_value"]["val"] if os_["objective_value"] else None,
            "obj_verdict": None,
            "gams_size": {"eq": gs.single_eq, "var": gs.single_var, "nz": gs.nonzeros},
            "og_size": {"eq": os_["num_eqs"], "var": os_["num_vars"], "nz": os_["num_nonzeros"]},
            "has_solprint": gs.has_solprint,
        }

        if gs.solver_status_code != os_["solver_status_code"] or gs.model_status_code != os_["model_status_code"]:
            report["status_mismatches"].append({
                "solve": si + 1,
                "model": gs.model_name,
                "gams": (gs.solver_status_code, gs.model_status_code, gs.model_status_text),
                "og": (os_["solver_status_code"], os_["model_status_code"], os_["model_status_name"]),
            })

        # Objective value
        if gs.objective_value is not None and gs.objective_value.is_numeric:
            if os_["objective_value"] is not None:
                v, d, r = compare_one_value(gs.objective_value, os_["objective_value"])
                sc["obj_verdict"] = v
                _record("objective", v, f"Solve#{si+1} {gs.model_name} OBJ", gs.objective_value.raw, os_["objective_value"]["val"], d, r)
            else:
                report["counts"]["numbers_not_compared"] += 1
                report["counts"]["missing_in_og"] += 1
                report["by_category"]["objective"]["missing_in_og"] += 1

        # Solution report rows (equations & variables)
        if gs.has_solprint:
            for kind_label, g_rows, og_rows, cat_bnd, cat_lvl, cat_mrg in (
                ("EQU", gs.equations, os_["equations"], "eq_bounds", "eq_level", "eq_marginal"),
                ("VAR", gs.variables, os_["variables"], "var_bounds", "var_level", "var_marginal"),
            ):
                og_by_tuple: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
                og_by_joined: dict[tuple[str, str], dict[str, Any]] = {}
                for row in og_rows:
                    kt, kj = _key_variants(row["symbol"], tuple(row["key"]))
                    og_by_tuple[kt] = row
                    og_by_joined[kj] = row

                matched_og_keys: set[tuple[str, tuple[str, ...]]] = set()
                for gr in g_rows:
                    kt, kj = _key_variants(gr.symbol, gr.key)
                    orow = og_by_tuple.get(kt) or og_by_joined.get(kj)
                    # Fallback for scalar names truncated with '~' when GAMS omitted explanatory text
                    if orow is None and gr.symbol.endswith("~") and gr.key == ():
                        pref = gr.symbol[:-1].lower()
                        for cand_kt, cand_row in og_by_tuple.items():
                            if cand_kt not in matched_og_keys and cand_kt[1] == () and cand_kt[0].startswith(pref):
                                orow = cand_row
                                break
                    if orow is None:
                        report["counts"]["missing_in_og"] += 4
                        report["counts"]["numbers_not_compared"] += 4
                        report["by_category"][cat_bnd]["missing_in_og"] += 2
                        report["by_category"][cat_lvl]["missing_in_og"] += 1
                        report["by_category"][cat_mrg]["missing_in_og"] += 1
                        report["worst_diffs"].append({
                            "category": cat_lvl,
                            "verdict": "missing_in_og",
                            "where": f"Solve#{si+1} {kind_label} {gr.symbol}({'.'.join(gr.key)})",
                            "gams": gr.level.raw,
                            "og": None,
                            "abs_diff": "missing",
                            "rel_diff": "missing",
                        })
                        continue
                    matched_og_keys.add(_key_variants(orow["symbol"], tuple(orow["key"]))[0])
                    key_str = f"({'.'.join(gr.key)})" if gr.key else ""
                    base_where = f"Solve#{si+1} {kind_label} {gr.symbol}{key_str}"
                    for field_name, g_pn, cat_name in (
                        ("lower", gr.lower, cat_bnd),
                        ("level", gr.level, cat_lvl),
                        ("upper", gr.upper, cat_bnd),
                        ("marginal", gr.marginal, cat_mrg),
                    ):
                        if not g_pn.is_numeric:
                            continue  # e.g. blank marginal on BARON/CPLEX MIP/MINLP
                        v, d, r = compare_one_value(g_pn, orow[field_name])
                        _record(cat_name, v, f"{base_where}.{field_name}", g_pn.raw, orow[field_name]["val"], d, r)

                # Check if OpenGAMS had extra rows not in GAMS solution report
                for kt, orow in og_by_tuple.items():
                    if kt not in matched_og_keys:
                        report["counts"]["extra_in_og"] += 4
                        report["by_category"][cat_bnd]["extra_in_og"] += 2
                        report["by_category"][cat_lvl]["extra_in_og"] += 1
                        report["by_category"][cat_mrg]["extra_in_og"] += 1

        report["solve_comparisons"].append(sc)

    # Account for any uncompared extra GAMS solves
    for si in range(n_solves, len(parsed.solves)):
        gs = parsed.solves[si]
        cnt = (1 if (gs.objective_value and gs.objective_value.is_numeric) else 0) + 4 * (len(gs.equations) + len(gs.variables))
        report["counts"]["numbers_not_compared"] += cnt

    # ---- Compare Displays ----
    g_num_disps = [d for d in parsed.displays if d.kind != "SET"]
    og_num_disps = [d for d in og.get("displays", []) if d["kind"] != "SET"]

    # Sequential greedy matching by (full_label.lower())
    og_idx = 0
    matched_disp_pairs: list[tuple[ParsedDisplay, Optional[dict[str, Any]]]] = []
    for gd in g_num_disps:
        found = None
        g_lbl = gd.full_label.lower()
        # Look ahead in og_num_disps for matching label
        for look in range(og_idx, len(og_num_disps)):
            if og_num_disps[look]["full_label"].lower() == g_lbl:
                found = og_num_disps[look]
                og_idx = look + 1
                break
        matched_disp_pairs.append((gd, found))

    for gd, od in matched_disp_pairs:
        dc: dict[str, Any] = {
            "gams_index": gd.index,
            "label": gd.full_label,
            "kind": gd.kind,
            "gams_entries": len(gd.values),
            "matched": od is not None,
            "equal_exact": 0,
            "equal_close": 0,
            "eps_vs_zero": 0,
            "different": 0,
        }
        if od is None:
            cnt = sum(1 for pv in gd.values.values() if pv.is_numeric)
            report["counts"]["numbers_not_compared"] += cnt
            report["counts"]["missing_in_og"] += cnt
            report["by_category"]["display"]["missing_in_og"] += cnt
            report["notes"].append(f"Display #{gd.index} ({gd.full_label}) not found in OpenGAMS displays")
            report["display_comparisons"].append(dc)
            continue

        if gd.is_scalar and od["is_scalar"]:
            pv = gd.values.get(())
            if pv is not None and pv.is_numeric:
                v, d, r = compare_one_value(pv, od["value"])
                dc[v] += 1
                _record("display", v, f"Display#{gd.index} {gd.full_label}", pv.raw, od["value"]["val"], d, r)
        elif not gd.is_scalar and not od["is_scalar"]:
            # Build lookup for OpenGAMS entries
            dec = int(od.get("decimals", 3))
            zero_thresh = 0.501 * (10.0 ** (-dec))
            og_by_t: dict[tuple[str, ...], dict[str, Any]] = {}
            og_by_j: dict[str, dict[str, Any]] = {}
            for ent in od["entries"]:
                kt = tuple(k.lower() for k in ent["key"])
                og_by_t[kt] = ent["value"]
                og_by_j[".".join(kt)] = ent["value"]

            matched_og_disp: set[tuple[str, ...]] = set()
            for gk, pv in gd.values.items():
                if not pv.is_numeric:
                    continue
                nt = _norm_disp_key(gk)
                nj = ".".join(nt)
                ov = og_by_t.get(nt)
                if ov is not None:
                    matched_og_disp.add(nt)
                elif nj in og_by_j:
                    ov = og_by_j[nj]
                    # mark matching tuple
                    for kt2 in og_by_t:
                        if ".".join(kt2) == nj:
                            matched_og_disp.add(kt2)
                            break
                else:
                    # Missing in OpenGAMS sparse dict -> value is 0.0
                    ov = {"kind": "num", "val": 0.0}
                v, d, r = compare_one_value(pv, ov)
                dc[v] += 1
                _record("display", v, f"Display#{gd.index} {gd.full_label}({nj})", pv.raw, ov["val"], d, r)

            # Check OpenGAMS entries not printed by GAMS (must be sparse zeros!)
            for kt, ov in og_by_t.items():
                if kt in matched_og_disp:
                    continue
                if ov["kind"] == "num" and abs(float(ov["val"])) <= zero_thresh:
                    report["counts"]["sparse_zeros_omitted"] += 1
                    continue
                if ov["kind"] == "eps":
                    # GAMS did not print EPS (so GAMS had 0), OpenGAMS had EPS
                    dc["eps_vs_zero"] += 1
                    report["counts"]["eps_vs_zero"] += 1
                    report["by_category"]["display"]["eps_vs_zero"] += 1
                    continue
                # Genuine extra nonzero in OpenGAMS!
                dc["different"] += 1
                report["counts"]["different"] += 1
                report["counts"]["extra_in_og"] += 1
                report["by_category"]["display"]["different"] += 1
                report["by_category"]["display"]["extra_in_og"] += 1
                report["worst_diffs"].append({
                    "category": "display",
                    "verdict": "extra_nonzero_in_og",
                    "where": f"Display#{gd.index} {gd.full_label}({'.'.join(kt)})",
                    "gams": "(omitted/0)",
                    "og": ov["val"] if ov["kind"] == "num" else ov["kind"],
                    "abs_diff": abs(float(ov["val"])) if ov["kind"] == "num" else "inf",
                    "rel_diff": 1.0,
                })
        else:
            cnt = sum(1 for pv in gd.values.values() if pv.is_numeric)
            report["counts"]["numbers_not_compared"] += cnt
            report["notes"].append(f"Display#{gd.index} ({gd.full_label}) scalar/indexed mismatch: gams={gd.is_scalar}, og={od['is_scalar']}")

        report["display_comparisons"].append(dc)

    # Sort worst_diffs: 'different' first, then by rel_diff descending
    def _sort_key(item: dict[str, Any]) -> tuple[int, float]:
        prio = 0 if item["verdict"] in ("different", "missing_in_og", "extra_nonzero_in_og") else 1
        rd = item["rel_diff"]
        rval = float(rd) if isinstance(rd, (int, float)) else 1e30
        return (prio, -rval)

    report["worst_diffs"].sort(key=_sort_key)
    # Keep top 50 worst diffs in report
    report["worst_diffs"] = report["worst_diffs"][:50]
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Compare OpenGAMS 0.6.3 against a real GAMS .lst file")
    ap.add_argument("--gms", type=Path)
    ap.add_argument("--lst", type=Path)
    ap.add_argument("--root", type=Path, default=None, help="Workspace root directory to copy into temp dir")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--allow-exec", action="store_true")
    ap.add_argument("--solver", default="auto")
    ap.add_argument("--gams-arg", action="append", default=[])
    ap.add_argument("--save-og-lst", type=Path, default=None)
    ap.add_argument("--json-out", type=Path, default=None)
    # Internal worker mode
    ap.add_argument("--_worker", default=None)
    ap.add_argument("--_out", default=None)
    ap.add_argument("--_lst-out", default=None)
    args = ap.parse_args()

    gams_args: dict[str, str] = {}
    for item in args.gams_arg:
        k, _, v = item.partition("=")
        gams_args[k] = v

    if args._worker:
        _worker_run(args._worker, args.solver, args.allow_exec, gams_args, args._out, args._lst_out)
        return

    if not args.gms or not args.lst:
        ap.error("--gms and --lst are required")

    parsed = parse_gams_lst(args.lst)
    og = run_opengams_isolated(
        args.gms,
        workspace_root=args.root,
        timeout=args.timeout,
        allow_exec=args.allow_exec,
        solver=args.solver,
        gams_args=gams_args,
        save_lst_to=args.save_og_lst,
    )
    rep = compare_listing_with_og(parsed, og)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(rep, indent=2), encoding="utf-8")

    # Human-readable summary
    c = rep["counts"]
    print(f"GAMS {rep['gams_version']} vs OpenGAMS 0.6.3 ({rep['og_status']}, {rep['og_elapsed_s']}s)")
    print(
        f"Solves: {rep['gams_solves']} vs {rep['og_solves']} | "
        f"Displays: {rep['gams_displays']} vs {rep['og_displays']} | "
        f"Unparsed lines: {len(rep['unparsed_lines'])}"
    )
    print(
        f"Numbers: total_gams={c['total_gams_numbers']}, compared={c['numbers_compared']}, "
        f"not_compared={c['numbers_not_compared']} | "
        f"exact={c['equal_exact']}, close={c['equal_close']}, eps_vs_0={c['eps_vs_zero']}, "
        f"diff={c['different']}, miss={c['missing_in_og']}, extra={c['extra_in_og']}"
    )
    if rep["status_mismatches"]:
        print("Status mismatches:", rep["status_mismatches"])
    if rep["unparsed_lines"]:
        print("UNPARSED LINES (first 5):", rep["unparsed_lines"][:5])
    if rep["worst_diffs"]:
        print("Top diffs (up to 10):")
        for d in rep["worst_diffs"][:10]:
            print(f"  [{d['verdict']}] {d['where']}: GAMS={d['gams']} vs OG={d['og']} (abs={d['abs_diff']}, rel={d['rel_diff']})")
    if rep["notes"]:
        print("Notes:", rep["notes"])


if __name__ == "__main__":
    main()
