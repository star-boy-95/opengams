# OpenGAMS 0.6.3 vs. Real GAMS Comparison Tool

This directory contains the standalone comparison suite used to compare OpenGAMS 0.6.3 against published `.lst` listings from real GAMS runs.

## Environment

Created with `uv` in `/data/workspace/refgams/.venv`:
- Python 3.12 (`uv venv --python 3.12 /data/workspace/refgams/.venv`)
- `opengams[all]==0.6.3` installed from PyPI (`highs`, `scipy`, `scip`, `clarabel`, `ipopt`, `mcp`, `minlp`, `simplex`, `bnb`, `auglag`, `openpyxl`).
- Always invoked with `python -I` so the OpenGAMS source worktree is never imported on `sys.path`.

## Files

- `gams_lst_parser.py` — Parses real GAMS `.lst` files (GAMS versions Rev 145 through 54.7.0), extracting Model Statistics, every `SOLVE SUMMARY`, every Equation/Variable Solution Report row (3-column blank-marginal and 4-column formats, plus `~`-truncated scalar names), and every `DISPLAY` block (scalar, continuation scalar, 1D lists, 2D tables with column alignment and `+` continuations, 3D+ `INDEX` slices). Performs an automatic `ROW_COUNT_CHECK` against `SINGLE EQUATIONS` / `SINGLE VARIABLES` and records any unparsed line so nothing is silently skipped.
- `compare.py` — Runs a single `.gms` program in an isolated temporary directory with `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1` (without `--allow-exec` unless explicitly enabled), extracts OpenGAMS `ExecutionContext` solves and displays at full precision, and compares every number against the parsed GAMS `.lst` within the printed digits (`0.501 * ULP`), separating exact matches, solver-tolerance close matches (`max(1e-5, 1e-4 * rel)`), `EPS` vs `0`, genuine differences, and missing/extra entries.
- `run_all.py` — Runs the entire 70-program manifest (`/data/workspace/refgams/manifest.json`) in parallel (capped at `<= 8` workers) and writes per-program JSONs, OpenGAMS `.lst` files, and `out/summary.json`.
- `verify_findings.py` — Runs the 12 minimal self-contained reproducers for all OpenGAMS 0.6.3 findings in clean temporary directories.

## Repeat Everything with One Command

```bash
cd /data/workspace/refgams && \
  .venv/bin/python -I tool/run_all.py --manifest manifest.json --out-dir out --jobs 6 --timeout 300 && \
  .venv/bin/python -I tool/verify_findings.py
```

To compare a single program:

```bash
/data/workspace/refgams/.venv/bin/python -I /data/workspace/refgams/tool/compare.py \
  --gms /data/workspace/refgams/sources/Mo-in-ul__PyDICE-2023/replication/eta_letter/gams_check/dice2023_eta1p50.gms \
  --lst /data/workspace/refgams/sources/Mo-in-ul__PyDICE-2023/replication/eta_letter/gams_check/dice2023_eta1p50.lst
```
