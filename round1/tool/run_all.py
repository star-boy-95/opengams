"""Run all GAMS-vs-OpenGAMS comparisons defined in manifest.json.

Usage:
    /data/workspace/refgams/.venv/bin/python -I /data/workspace/refgams/tool/run_all.py \
        [--manifest /data/workspace/refgams/manifest.json] \
        [--out-dir /data/workspace/refgams/out] \
        [--jobs 6] [--timeout 300] [--only SUBSTR]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from compare import compare_listing_with_og, run_opengams_isolated
from gams_lst_parser import parse_gams_lst

BASE_DIR = Path("/data/workspace/refgams")


def run_one(entry: dict[str, Any], out_dir: Path, timeout: int) -> dict[str, Any]:
    pid = entry["id"]
    gms = BASE_DIR / entry["gms"]
    lst = BASE_DIR / entry["lst"]
    root = BASE_DIR / entry["root"] if entry.get("root") else gms.parent
    allow_exec = bool(entry.get("allow_exec", False))
    solver = entry.get("solver", "auto")
    gams_args = entry.get("gams_args") or {}
    eff_timeout = int(entry.get("timeout", timeout))

    t0 = time.perf_counter()
    parsed = parse_gams_lst(lst)
    og = run_opengams_isolated(
        gms,
        workspace_root=root,
        timeout=eff_timeout,
        allow_exec=allow_exec,
        solver=solver,
        gams_args=gams_args,
        save_lst_to=out_dir / "og_lst" / f"{pid}.lst",
    )
    rep = compare_listing_with_og(parsed, og)
    rep["id"] = pid
    rep["source"] = entry.get("source", "")
    rep["license"] = entry.get("license", "")
    rep["gms"] = entry["gms"]
    rep["lst"] = entry["lst"]
    rep["allow_exec"] = allow_exec
    rep["wall_s"] = round(time.perf_counter() - t0, 3)

    (out_dir / "per_program").mkdir(parents=True, exist_ok=True)
    (out_dir / "per_program" / f"{pid}.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


def main() -> None:
    ap = argparse.ArgumentParser(description="Repeat all GAMS-vs-OpenGAMS comparisons")
    ap.add_argument("--manifest", type=Path, default=BASE_DIR / "manifest.json")
    ap.add_argument("--out-dir", type=Path, default=BASE_DIR / "out")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--only", default="", help="Substring filter on program id")
    args = ap.parse_args()

    jobs = max(1, min(args.jobs, 8))
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    entries = [e for e in manifest if not args.only or args.only.lower() in e["id"].lower()]

    args.out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    t_start = time.perf_counter()

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = {pool.submit(run_one, e, args.out_dir, args.timeout): e["id"] for e in entries}
        for fut in concurrent.futures.as_completed(futs):
            pid = futs[fut]
            rep = fut.result()
            results.append(rep)
            c = rep["counts"]
            mtypes = sorted({s["type"] for s in rep["solve_comparisons"]} or {"?"})
            st_flag = f" STATUS_DIFF({len(rep['status_mismatches'])})" if rep["status_mismatches"] else ""
            unp_flag = f" UNPARSED({len(rep['unparsed_lines'])})" if rep["unparsed_lines"] else ""
            print(
                f"[{rep['og_status']:7s}] {pid:42s} {'/'.join(mtypes):8s} "
                f"cmp={c['numbers_compared']:5d}/{c['total_gams_numbers']:5d} "
                f"eq={c['equal_exact']:5d} cl={c['equal_close']:4d} eps0={c['eps_vs_zero']:3d} "
                f"diff={c['different']:4d} miss={c['missing_in_og']:3d} "
                f"({rep['og_elapsed_s']}s){st_flag}{unp_flag}",
                flush=True,
            )

    # Sort back into manifest order
    order = {e["id"]: idx for idx, e in enumerate(entries)}
    results.sort(key=lambda r: order.get(r["id"], 99999))

    summary = {
        "total_programs": len(results),
        "run_ok": sum(1 for r in results if r["og_status"] == "ok"),
        "run_error": sum(1 for r in results if r["og_status"] == "error"),
        "run_timeout": sum(1 for r in results if r["og_status"] == "timeout"),
        "run_crash": sum(1 for r in results if r["og_status"] == "crash"),
        "total_gams_numbers": sum(r["counts"]["total_gams_numbers"] for r in results),
        "numbers_compared": sum(r["counts"]["numbers_compared"] for r in results),
        "numbers_not_compared": sum(r["counts"]["numbers_not_compared"] for r in results),
        "equal_exact": sum(r["counts"]["equal_exact"] for r in results),
        "equal_close": sum(r["counts"]["equal_close"] for r in results),
        "eps_vs_zero": sum(r["counts"]["eps_vs_zero"] for r in results),
        "different": sum(r["counts"]["different"] for r in results),
        "missing_in_og": sum(r["counts"]["missing_in_og"] for r in results),
        "extra_in_og": sum(r["counts"]["extra_in_og"] for r in results),
        "unparsed_total": sum(len(r["unparsed_lines"]) for r in results),
        "wall_s": round(time.perf_counter() - t_start, 2),
        "programs": results,
    }
    (args.out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"\nDONE in {summary['wall_s']}s: {summary['run_ok']}/{summary['total_programs']} ran OK | "
        f"compared={summary['numbers_compared']}/{summary['total_gams_numbers']} "
        f"(exact={summary['equal_exact']}, close={summary['equal_close']}, eps0={summary['eps_vs_zero']}, "
        f"diff={summary['different']}, unparsed={summary['unparsed_total']})"
    )


if __name__ == "__main__":
    main()
