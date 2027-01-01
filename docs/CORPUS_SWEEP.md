# Corpus Sweep

This page is for developers. In short: OpenGAMS accepts about half of 304 public GAMS programs without changes; most of the others lack data files, need external commands, or are parts of larger programs.

`scripts/corpus_sweep.py` runs OpenGAMS over public GAMS models of economics, energy, climate and operations research and ranks what stops them ([#20](https://github.com/star-boy-95/opengams/issues/20)). The ranking decided which features were added.

```bash
# Public corpus failure-ranking sweep (47 repositories, 304 programs, default Rust engine vs Python fallback)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py \
    --backend rust --cache-dir ~/corpus --timeout 5 --json-out rust.json --markdown-out rust.md
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py \
    --backend python --cache-dir ~/corpus --timeout 5 --json-out python.json --markdown-out python.md
python3 -I scripts/corpus_sweep.py --cache ~/corpus --only DICE     # one repository

# Built-in 7-model solver comparison (wall-clock + peak RSS, instant, zero downloads, < 2s)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py \
    --backend rust --compare-solvers --builtin \
    --json-out /tmp/builtin-rust.json --markdown-out /tmp/builtin-rust.md

# Multi-solver comparison across the 47-repo public corpus
python3 -I scripts/corpus_sweep.py --compare-solvers --cache-dir ~/corpus \
    --json-out /tmp/corpus-compare.json --markdown-out /tmp/corpus-compare.md

# Regression check against a previous JSON baseline (exits nonzero on breach)
python3 -I scripts/corpus_sweep.py --compare-solvers --builtin \
    --compare-baseline /tmp/prev.json --max-pass-drop 0 --max-slowdown-factor 2.0
```

A full 47-repository sweep takes one to two minutes (the first run also downloads about 25 MB into `--cache` / `--cache-dir`). The built-in 7-model comparison runs in under two seconds with no network access.

## Rules

- **Licences.** The corpus has 47 repositories, each with an MIT, BSD, Apache-2.0 or CC0 licence file, at pinned commits ([list](#corpus)). The script downloads them to a folder that must lie outside this repository. No model is copied into OpenGAMS, and this page only holds counts and error messages. A copy of a GAMS Model Library file is not covered by the licence of the repository it was copied to; such files are recognised by the `SEQ=` in their title and left out. MANAGE-WB and GTAP files are not part of the corpus.
- **Clean room.** No GAMS system is involved. New features follow the public GAMS documentation.
- **Programs.** Every `.gms` file that no other file includes counts as a program. This heuristic also catches files that only work as a part of another program; they show up as undeclared symbols or undefined `%variables%`.
- **Limits.** Each program gets 5 seconds, no external commands (`--allow-exec` is off), and the files in its repository up to 500 KB. The P2 numbers below are from Python 3.15 and the `v0.4.0` numbers from Python 3.14.10, both without optional packages. A linear model that `simplex` cannot solve in time may take HiGHS a moment.
- **What it does not show.** A program that runs to the end has been accepted and executed. The sweep does not compare its results with GAMS. The results of new features are checked in `tests/test_p2_corpus_coverage.py` against closed-form solutions or a second formulation of the same problem.

## Results

304 programs from 47 repositories (4 GAMS Model Library copies excluded):
- **Before (`c1f88d1`):** baseline prior to P2 (Python 3.15, zero optional packages).
- **After P2 (`c9bd303`):** P2 checkpoint prior to P3 `MINLP`/`MIQCP` and rational verification (Python 3.15, zero optional packages).
- **`v0.4.0` (`3dd9917`):** pre-release checkpoint with `MINLP`/`MIQCP`, rational duality verification, smooth/special AD, and `#44`–`#55` (Python 3.14.10, zero optional packages, 5 s per-program timeout).
- **`v0.6.2` (`d4549ca`):** the release (Python 3.13.5 on Linux, zero optional packages, 5 s per-program timeout).
- **`v0.8.0` Python (`40aa8a08`):** `OPENGAMS_BACKEND=python` (`--backend python`, Python 3.12.15 on Linux x86\_64, single-threaded BLAS/OpenMP, with IPOPT, HiGHS and SciPy, 5 s per-program timeout, `--jobs 4`).
- **`v0.8.0` Rust (`40aa8a08`):** `OPENGAMS_BACKEND=rust` (`--backend rust`, `opengams-fast` `0.8.0` with bundled HiGHS, Clarabel and MPFR/GMP plus IPOPT, same host and 5 s timeout, `--jobs 4`).

| Outcome | Before (`c1f88d1`) | After P2 (`c9bd303`) | `v0.4.0` (`3dd9917`) | `v0.6.2` (`d4549ca`) | `v0.8.0` Python | `v0.8.0` Rust (`opengams-fast`) |
|---|---:|---:|---:|---:|---:|---:|
| runs to the end | 77 | 98 | 95 | 99 | 136 | **145** |
| is accepted; a solve or a later statement needs more time | 23 | 60 | 60 | 64 | 29 | **24** |
| stops in run | 76 | 54 | 58 | 50 | 50 | **46** |
| stops in parse | 39 | 13 | 12 | 12 | 13 | **13** |
| stops in preprocess | 89 | 79 | 79 | 79 | 76 | **76** |
| **Timeouts under 5 s cutoff** | 25 | 76 | 85 | — | 46 | **40** |
| **Sweep wall time (`--jobs 4`)** | — | — | — | — | 87.5 s | **72.8 s** |
| **Sum of per-program times (all 304)** | — | — | — | — | 342.5 s | **281.4 s** |
| **Sum on 133 common passing programs** | — | — | — | — | 83.1 s | **40.5 s (2.05× faster)** |
| **Median peak RSS (passing programs, `VmHWM`)** | — | — | — | — | 58.5 MiB | **43.7 MiB (25% less)** |

### `v0.8.0` Python vs Rust (`opengams-fast`) Corpus Comparison

Under the 5-second per-program cutoff on the same host and solver stack (`OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1`), switching from the pure-Python fallback (`--backend python`) to the default Rust engine (`--backend rust` / `auto`, which produce identical outcomes across all 304 programs):

- **Increases passing programs from 136 to 145 (+9 net; +50 vs `v0.4.0` zero-dependency):**
  - **9 programs move from 5 s timeout to full completion:** `SuCCESsIAM/CLASH/Ecological module/EcologicalModule.gms` (1.49 s), `SuCCESsIAM/SuCCESsIAM/CLASH/Ecological module/EcologicalModule.gms` (1.48 s), `datejada/generation-expansion-planning-models/Stochastic-GEP-Benders.gms` (2.81 s) and `Stochastic-GEP-Benders-Multicut.gms` (3.44 s), `demigod-ares/Microgrid-Basics-GAMS-codes/5 Unit Commitment/UCcost&DR.gms` (2.94 s), `maranasgroup/Optimization_Methods_in_Metabolic_Networks` (`3.5_Flux_tradeoff.gms` 2.32 s, `flux_tradeoff.gms` 2.24 s, `single_level_ko.gms` 3.96 s), and `tommytommytommy/electricity-models/fuel_constrained_unit_commitment/dispatch.gms` (2.03 s).
  - **3 programs execute built-in matrix inversion (`executeTool 'linalg.invert'`) without `--allow-exec`:** `TEP_GShF.gms` (0.12 s), `TEP_GShF_lineOutage.gms` (0.13 s), and `PTDF_PSDF_LODF_calculation.gms` (0.13 s).
  - **3 programs finish in Python but hit the 5 s cutoff in Rust** (`SICE_00MH.gms`, `Stochastic-GEP-Multistage.gms`, `AC-OPFwindESSloadShed.gms`), reflecting `0.8.0`'s expanded post-solve verification and optimum refinement checks (see [Whom it helps](RUST_ENGINE.md#whom-it-helps)).
- **Cuts 5 s timeouts from 46 (15 repositories) to 40 (12 repositories)** in both `rust` and `auto` modes. Compared with `v0.4.0`'s 85 timeouts, total timeouts drop by **53%**.
- **Speeds up the 133 programs passing in both engines by 2.05×** (sum of per-program wall times drops from `83.05 s` to `40.51 s`; full sweep wall-clock drops from `87.5 s` to `72.8 s`).
- **Peak RSS across the sweep (Linux `/proc/<pid>/status` `VmHWM`):** measuring each isolated worker and any child Rust engine process with `VmHWM` (which resets on `execve`, avoiding parent-process `ru_maxrss` inheritance), median passing-program peak RSS drops **25%** from `58.5 MiB` (Python) to `43.7 MiB` (Rust; `56.8 MiB` vs `43.1 MiB` on the 133 common passing programs). Overall max peak RSS across all 304 programs is `435.1 MiB` (`dispatchSystemStates.gms`, 223k lines, during `check()`'s shared Python AST parse pass), and for passing programs the single highest is `NumIntegration.gms` (`333.0 MiB` Python, `387.2 MiB` Rust because `check()` retains `ctx.solves` in Python). For CLI runs (`opengams run --quiet`), see the built-in and synthetic CLI comparisons below.

In a second run with IPOPT, HiGHS, SciPy and 60 seconds per program, 152 programs run to the end. All values of their sets, parameters, variables and equations agree between 0.6.1 and 0.6.2, 128 programs stop with the same message in both, and 24 need more time. In one integer model HiGHS proves the optimum in some runs only, with both versions.

One program can be compared with GAMS: the [steel industry model](https://github.com/eunseong-park/mm2004-replication) (an `MCP` with 29 scenarios) publishes the results of its author with GAMS 54.6.1 and PATH. OpenGAMS solves all 29 and agrees with every value that the author's page states, to the last digit: world output and emissions, the changes and the leakage of the three policies, and the changes in shipping. This needs OpenGAMS 0.6.3 or newer.

In December 2026, 70 public models from 19 repositories that publish listings of real GAMS were compared number by number. With 0.6.4, 51 of them run, and 92 % of 41,322 numbers agree with the listing. The other 8 % come mostly from other solutions that are equally good, from random data, which OpenGAMS draws differently, and from programs that were changed after their listing. The differences that remain are in [#178](https://github.com/star-boy-95/opengams/issues/178).

OpenGAMS accepted the whole program in 100 cases before P2, 158 at P2, and 155 in the `v0.4.0` zero-dependency 5-second run (where `model type minlp` and `model type miqcp` errors dropped from 5 to **0**, `stops in parse` dropped from 13 to **12**, distinct error categories dropped from 22 to **20**, and 9 additional programs reached the 5-second time limit before acceptance—raising total timeouts from 76 to 85 as newly runnable `MINLP`/`MIQCP` models and exact rational/interval checks ran within the 5 s cutoff).

### Before

The 25 categories in most repositories. One program can be in several.

| Rank | Category | Programs | Repositories |
|---:|---|---:|---:|
| 1 | input file missing from the repository | 44 | 18 |
| 2 | needs --allow-exec ($call, execute, embedded code) | 35 | 13 |
| 3 | undeclared symbol: a part of another program | 17 | 7 |
| 4 | time limit of the sweep | 25 | 5 |
| 5 | undefined %variable%: a part of another program | 6 | 4 |
| 6 | Unexpected token … at start of statement | 5 | 4 |
| 7 | Unterminated string literal | 5 | 3 |
| 8 | Domain violation for …: … is not a member of set … | 9 | 2 |
| 9 | Invalid compile-time expression …: unknown name … | 7 | 2 |
| 10 | Solve statement missing objective variable (minimizing/maximizing <var>) | 7 | 2 |
| 11 | A lag or lead cannot be part of an equation domain | 5 | 2 |
| 12 | Unknown solver …. Registered solvers: auglag, bnb, glpk, highs, ipopt, mcp, scipy, simplex | 4 | 2 |
| 13 | model type minlp | 3 | 2 |
| 14 | Expected OP(=), got IDENT(…) | 2 | 2 |
| 15 | Invalid compile-time expression …: expected a number, function or … at … | 2 | 2 |
| 16 | Unexpected character … | 2 | 2 |
| 17 | option work | 21 | 1 |
| 18 | option solver | 6 | 1 |
| 19 | Cannot read Define_sets_and_parameters.gms: … codec can't decode byte …x… in position …: invalid start byte | 4 | 1 |
| 20 | Non-finite numeric value (inf) in equation expression | 3 | 1 |
| 21 | Table entry … has dimension …, expected … | 3 | 1 |
| 22 | A put file that writes to the log (/…/) is not supported | 1 | 1 |
| 23 | Cannot read assert_that_set_is_empty.gms: … codec can't decode byte …xf… in position …: invalid start byte | 1 | 1 |
| 24 | Cannot read osemosys_dec.gms: … codec can't decode byte …xf… in position …: invalid start byte | 1 | 1 |
| 25 | Expected IDENT, got PUNCT(…) | 1 | 1 |

### After (`v0.4.0` at `3dd9917`)

| Rank | Category | Programs | Repositories |
|---:|---|---:|---:|
| 1 | input file missing from the repository | 50 | 18 |
| 2 | time limit of the sweep | 85 | 16 |
| 3 | needs --allow-exec ($call, execute, embedded code) | 36 | 13 |
| 4 | undeclared symbol: a part of another program | 19 | 7 |
| 5 | Unexpected token … at start of statement | 5 | 4 |
| 6 | undefined %variable%: a part of another program | 5 | 3 |
| 7 | Unexpected character … | 2 | 2 |
| 8 | $abort: ####### CAN NOT FIND DATA FILE ####### | 1 | 1 |
| 9 | Domain violation for …: … is not a member of set … | 1 | 1 |
| 10 | Expected IDENT, got PUNCT(…) | 1 | 1 |
| 11 | Expected OP(=), got IDENT(…) | 1 | 1 |
| 12 | Expected PUNCT()), got OP(…) | 1 | 1 |
| 13 | Invalid compile-time expression …: expected a number, function or … at … | 1 | 1 |
| 14 | Malformed parameter data entry: missing value after (…,) | 1 | 1 |
| 15 | Undeclared symbol … | 1 | 1 |
| 16 | Unterminated string literal | 1 | 1 |
| 17 | directive $sysinclude | 1 | 1 |
| 18 | model type mpec | 1 | 1 |
| 19 | needs the optional IPOPT | 1 | 1 |
| 20 | … is already declared as alias, so it cannot be declared as set | 1 | 1 |

Most of what is left is not about the language: data that the repository does not contain, external commands, timeouts under the 5-second zero-dependency limit, and parts of other programs. All `model type minlp` (4) and `model type miqcp` (1) errors from P2 are eliminated; the remaining unsupported features are `MPEC` (1 program), MPSGE (`$sysInclude mpsgeset`, 1 program), and programs with syntax errors of their own, such as unclosed quotes.

## What was added

| Gap | Seen in | Now |
|---|---|---|
| Ranges with blanks (`h01 *h24`), read as an element with a text | 20 files | Ranges with blanks, inside labels and descending; an impossible range is an error |
| Lags in the head of an equation (`kk(t+1)..`) | 10 files, among them DICE | A row for every element that exists |
| `%modelStat.optimal%`, `%solveLink.x%`, `%system.nullFile%` | 10 files | Supported |
| `$onDelim` data | 100 uses | Tables and lists |
| Options `solver`, `work`; solvers such as `cplex` | 31 programs | Options without effect here are accepted; the default solver stands in, with a warning |
| Files in the Windows code page | 6 programs | Read as Windows-1252 if they are not UTF-8 |
| Apostrophes, `&` and the like in descriptive text | 5 repositories | Accepted |
| Data for a parameter declared earlier with its domain | OSeMOSYS | Uses the declared domain, or that of the data |
| `x =l= inf` | 2 repositories | A row that always holds is not binding |
| Row labels such as `1 .2` or `coal .CH4` | 2 repositories | Read as tuples where the dimension asks for it |
| `maximize`, `minimum`, `us`; `display` without commas; `File log / '' /`; `$ifE set x`; a parameter called `pi`; `RMINLP` | 1 or 2 repositories each | Supported |

Requested in [#20](https://github.com/star-boy-95/opengams/issues/20) and subsequently implemented: implicit sets `i<`, the matching operator `:`, `$onEnd`, `$onPut`, and `abort.noError` ([#48](https://github.com/star-boy-95/opengams/issues/48), [#49](https://github.com/star-boy-95/opengams/issues/49)), and `sllog10`, `slrec`, `sqlog10`, `sqrec` ([#44](https://github.com/star-boy-95/opengams/issues/44)).

## Built-in Model Library & Public Synthetic Benchmarks (`v0.8.0`)

Measured on `40aa8a08` (`v0.8.0`, Linux x86\_64 16-core AMD EPYC, Python `3.12.15`, single-threaded `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1`, with `opengams-fast` `0.8.0`, `opengams-ipopt`, `highspy` `1.16.1`, `scipy` `1.18.1`).

### Reproducing Locally (Single Commands)

```bash
# 47-repo / 304-program public corpus sweep (5 s cutoff, Rust default vs Python fallback)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py --backend rust --cache-dir /tmp/opengams-corpus --timeout 5
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py --backend python --cache-dir /tmp/opengams-corpus --timeout 5

# Built-in 7-model multi-solver wall-clock + peak RSS comparison (Rust default vs Python fallback)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py --backend rust --compare-solvers --builtin
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python3 -I scripts/corpus_sweep.py --backend python --compare-solvers --builtin

# CLI startup + small LP benchmark (trnsport.gms)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 OPENGAMS_BACKEND=rust /usr/bin/time -v opengams run --quiet opengams/models/trnsport.gms
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 OPENGAMS_BACKEND=python /usr/bin/time -v opengams run --quiet opengams/models/trnsport.gms

# Public 9,200-equation x 3-year nonlinear CNS benchmark (IPOPT)
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 OPENGAMS_BACKEND=rust /usr/bin/time -v opengams run --quiet scripts/benchmarks/synthetic.gms
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 OPENGAMS_BACKEND=python /usr/bin/time -v opengams run --quiet scripts/benchmarks/synthetic.gms
```

### Built-in 7-Model Multi-Solver Comparison: `v0.8.0` Python vs Rust (`opengams-fast`)

All **19/19** compatible solver runs in Python (`6` active solvers) and **22/22** compatible solver runs in Rust (`7` active solvers — including bundled `clarabel` with zero extra Python packages) passed with **0 objective mismatches** (max cross-solver spread `Δ ≤ 2.04e-7`). Peak RSS is measured per isolated run via Linux `VmHWM`.

| Solver | Kind (Python / Rust) | Supported Types | Runs | Python Time (s) | Python Peak RSS (MiB) | Rust Time (s) | Rust Peak RSS (MiB) | Max Residual |
|---|---|---|---:|---:|---:|---:|---:|---:|
| `simplex` | built-in / built-in | LP, RMIP | 3 | 0.0555 | 44.3 | 0.1505 | 52.2 | 1.42e-14 |
| `bnb` | built-in / built-in | MIP | 2 | 0.1181 | 61.8 | 0.1016 | 52.4 | 7.11e-15 |
| `auglag` | built-in / built-in | NLP, QCP, DNLP, RMINLP, RMIQCP | 2 | 0.0607 | 44.4 | 0.1123 | 52.4 | 1.21e-08 |
| `highs` | optional / built-in | LP, MIP, RMIP | 5 | 0.2838 | 63.8 | 0.2746 | 52.4 | 4.26e-14 |
| `scipy` | optional / built-in | LP, MIP, RMIP | 5 | 1.0601 | 102.6 | 0.2667 | 52.2 | 4.26e-14 |
| `clarabel` | optional / built-in | LP, RMIP, QCP | 3 | *(not installed)* | — | 0.1514 | 52.3 | 9.05e-09 |
| `ipopt` | optional / optional | NLP, QCP, DNLP, RMINLP, RMIQCP, MCP, CNS | 2 | 0.1064 | 61.4 | 0.1151 | 52.3 | 4.44e-16 |
| **Total / Max** | — | — | **19 / 22** | **1.6846** | **102.6** | **1.1722** | **52.4** | **1.21e-08** |

*Each `(model, solver)` pair runs in a fresh isolated worker subprocess. For sub-10 ms built-in models, Rust's ~50 ms per-run time reflects starting the native worker process (`_native_worker.py`), while avoiding Python solver imports cuts `scipy` time by **4.0×** and max peak RSS across the suite from **102.6 MiB** to **52.4 MiB** (**2.0×** lower).*

### Public CLI Benchmarks: Startup, Small LP, and 9,200-Equation 3-Year CNS (`opengams run --quiet`)

Median of 3 paired single-threaded runs measured with `/usr/bin/time` on `v0.8.0`:

| Public Benchmark | Problem Size & Type | `v0.8.0` Python Wall | `v0.8.0` Rust Wall | Speedup | Python Peak RSS | Rust Peak RSS | Memory Reduction |
|---|---|---:|---:|---:|---:|---:|---:|
| `opengams/models/trnsport.gms` | 7 vars, 6 eqs (`LP`, CLI startup + solve) | 0.19 s | **0.13 s** | **1.5×** | 48.5 MiB | **40.9 MiB** | **16% less** |
| `scripts/benchmarks/synthetic.gms` | 9,200 vars, 9,200 eqs × 3 yrs (`CNS`, IPOPT) | 2.66 s | **0.48 s** | **5.5×** | 179.2 MiB | **80.7 MiB** | **2.2× less** |

## Built-in Model Library Multi-Solver Baseline (`075aec9` / `v0.4.0` pre-release)

Generated live from `.github/workflows/benchmark.yml` ([run `51761081977`](https://github.com/star-boy-95/opengams/actions/runs/51761081977) at `075aec9`, prior to the Clarabel `Fraction` dual-bound refinement in `#66`; `python -I scripts/corpus_sweep.py --compare-solvers --builtin`, Python `3.13.18` in `python:3.13-trixie` with 11 backends available and `bonmin` unavailable). All **34/34** compatible solver runs across the **9 backends applicable to the 7 built-in models** passed with **0 objective mismatches** (max cross-solver objective spread `Δ ≤ 2.04e-7`; `mcp` and `minlp` are available but have no matching model in the 7-model library).

### Solver Summary (All Built-in + Optional CI Backends)

| Solver | Kind | Supported Types | Attempted | Passed | Pass Rate | Total Time (s) | Max Residual |
|---|---|---|---:|---:|---:|---:|---:|
| `simplex` | built-in | LP, RMIP | 3 | 3 | 100.0% | 0.0154 | 1.42e-14 |
| `bnb` | built-in | MIP | 2 | 2 | 100.0% | 0.0261 | 7.11e-15 |
| `auglag` | built-in | NLP, QCP, DNLP, RMINLP, RMIQCP | 2 | 2 | 100.0% | 0.0288 | 1.21e-08 |
| `mcp` | built-in | MCP, CNS | 0 | 0 | — | 0.0000 | — |
| `minlp` | built-in | MINLP, MIQCP | 0 | 0 | — | 0.0000 | — |
| `highs` | optional | LP, MIP, RMIP | 5 | 5 | 100.0% | 0.2109 | 4.26e-14 |
| `scipy` | optional | LP, MIP, RMIP | 5 | 5 | 100.0% | 0.9716 | 7.59e-12 |
| `glpk` | optional | LP, MIP, RMIP | 5 | 5 | 100.0% | 0.0416 | 1.42e-14 |
| `scip` | optional | LP, RMIP, MIP, QCP, RMIQCP, MIQCP, NLP, RMINLP, MINLP | 7 | 7 | 100.0% | 0.3130 | 3.56e-08 |
| `clarabel` | optional | LP, RMIP, QCP | 3 | 3 | 100.0% | 0.2730 | 9.05e-09 |
| `ipopt` | optional | NLP, QCP, DNLP, RMINLP, RMIQCP, MCP, CNS | 2 | 2 | 100.0% | 0.6951 | 4.44e-16 |

### Model-by-Solver Agreement Summary

| Model | Type | Passing Solvers | Objective | Max Residual (across solvers) | Cross-Solver Agreement |
|---|---|---|---:|---:|---|
| `trnsport` | LP | `simplex`, `highs`, `scipy`, `glpk`, `scip`, `clarabel` (6/6) | 153.675 | 4.26e-14 | agree (`Δ=2.04e-07`) |
| `diet` | LP | `simplex`, `highs`, `scipy`, `glpk`, `scip`, `clarabel` (6/6) | 9.25 | 3.13e-15 | agree (`Δ=2.31e-10`) |
| `production` | LP | `simplex`, `highs`, `scipy`, `glpk`, `scip`, `clarabel` (6/6) | 14800 | 9.05e-09 | agree (`Δ=1.03e-07`) |
| `knapsack` | MIP | `bnb`, `highs`, `scipy`, `glpk`, `scip` (5/5) | 43 | 3.55e-15 | agree (`Δ=0.00e+00`) |
| `facility` | MIP | `bnb`, `highs`, `scipy`, `glpk`, `scip` (5/5) | 1445 | 7.59e-12 | agree (`Δ=4.77e-12`) |
| `portfolio` | NLP | `auglag`, `scip`, `ipopt` (3/3) | 0.0152718 | 1.21e-08 | agree (`Δ=1.02e-08`) |
| `cobb_douglas` | NLP | `auglag`, `scip`, `ipopt` (3/3) | 3.43689 | 3.56e-08 | agree (`Δ=3.76e-09`) |

## Comparison Table Format, JSON Diff Schema, and Regression Thresholds

### Markdown Comparison Columns

Every row in the **Model-by-Solver Comparison** table reports:

- **Model / Type / Solver:** benchmark identifier, instantiated GAMS problem type(s), and backend forced for compatible solves.
- **Result:** `PASS` only when the program finishes cleanly with at least one solve, every solve returns an acceptable status (`OPTIMAL`, `LOCALLY_OPTIMAL`, `INTEGER_SOLUTION`, or `SOLVED`), and `verify_primal_feasibility` confirms primal feasibility and integrality.
- **ModelStatus / SolveStatus:** GAMS-compatible termination statuses (`opengams.ir.ModelStatus`, `SolveStatus`).
- **Objective:** finite scalar objective value from the primary solve (`—` for `MCP`/`CNS` or failed runs).
- **Max Violation:** exact maximum primal residual norm across variable bounds, discrete integrality, and unscaled equation residuals (computed via `compute_primal_max_violation`).
- **Time (s):** end-to-end wall-clock seconds for the run.
- **Obj Agreement:** cross-solver objective consistency across all passing solvers on that model:
  - `agree (Δ=...)`: at least two passing solvers agree within `--obj-tol` (`max_diff <= obj_tol * max(1, max(|obj|))`, default `1e-4`).
  - `MISMATCH (Δ=...)`: two or more passing solvers disagree beyond `--obj-tol`.
  - `single`: only one available solver passed on that model.
  - `none`: no passing solver produced a finite objective.

### JSON Report & Diff Schema (`schema_version: 1`)

`--json-out` writes strictly valid JSON (no `NaN`/`Infinity`) with top-level keys:

```json
{
  "schema_version": 1,
  "mode": "compare_solvers",
  "scope": "builtin",
  "opengams_version": "0.4.0",
  "python_version": "3.13.x",
  "git_sha": "3dd9917",
  "timestamp_utc": "2026-12-25T00:00:00Z",
  "limit_seconds": 5.0,
  "obj_tol": 0.0001,
  "solvers": [{"name": "simplex", "available": true, "builtin": true, "supported_types": ["LP", "RMIP"], "selected": true}],
  "available_solvers": ["simplex", "bnb", "auglag", "mcp", "minlp"],
  "unavailable_solvers": ["highs", "scipy", "glpk", "ipopt", "bonmin"],
  "skipped_solvers": [],
  "models": [
    {
      "id": "trnsport",
      "problem_types": ["LP"],
      "compatible_solvers": ["simplex"],
      "results": {"simplex": {"passed": true, "model_status": "OPTIMAL", "solve_status": "NORMAL_COMPLETION", "objective": 153.675, "max_violation": 1.42e-14, "feasible": true, "seconds": 0.0035}},
      "agreement": {"status": "single", "solvers_compared": ["simplex"], "max_diff": 0.0, "rel_diff": 0.0, "tolerance": 0.0001}
    }
  ],
  "summary": {"total_models": 7, "total_runs": 7, "total_passed": 7, "overall_pass_rate": 1.0, "total_seconds": 0.05, "objective_mismatches": 0, "by_solver": {}},
  "baseline_comparison": {"passed": true, "thresholds": {}, "solver_deltas": {}, "regressions": [], "warnings": [], "improvements": []}
}
```

### Regression Thresholds (`--compare-baseline`)

Pass `--compare-baseline <prev.json>` to compare the current run against a prior JSON report. Both `--json-out` and `--markdown-out` are written even on failure, and the script exits with code `1` whenever any threshold is breached:

| Flag | Default | Condition Triggering Nonzero Exit (`1`) |
|---|---|---|
| `--max-pass-drop` | `0` | Any solver's or overall common pass count drops by more than `N`, or more than `N` individual `(model, solver)` pairs regress from `PASS` to `FAIL`. |
| `--max-slowdown-factor` | `2.0` | Any common passing `(model, solver)` or solver aggregate runtime exceeds `factor * baseline_seconds` (for entries with `baseline_seconds >= --min-baseline-seconds`). |
| `--min-baseline-seconds` | `0.05` | Minimum baseline duration (seconds) before slowdown ratios are enforced, avoiding false positives from sub-millisecond OS jitter. |
| `--obj-tol` | `1e-4` | Any cross-solver `MISMATCH`, or any passing `(model, solver)` objective drifting beyond `obj_tol * max(1, |base|, |curr|)`. |
| *(always enforced)* | — | Any status-rank downgrade on a passing run (e.g. `OPTIMAL` -> `INTEGER_SOLUTION`) or schema mismatch. |

## Automated Benchmark Workflow

[`.github/workflows/benchmark.yml`](../.github/workflows/benchmark.yml) automates solver comparisons and periodic corpus sweeps without committing any downloaded models:

- **Manual trigger (`workflow_dispatch`):** choose `scope` (`builtin` default, or `corpus` for all 47 repositories) and `timeout_seconds` (default `5`).
- **Monthly schedule (`cron: '0 6 1 * *'`):** runs the full built-in + 47-repo corpus comparison on the 1st of each month at 06:00 UTC.
- **Jobs & environment:**
  1. `solver-comparison` runs inside `container: python:3.13-trixie` with `coinor-libipopt-dev`, `glpk-utils`, `highspy`, `scipy`, `openpyxl`, `cyipopt`, and best-effort `pyscipopt`/`clarabel` (plus `coinor-bonmin` if packaged by apt). External repositories are cached strictly in `/tmp/opengams-corpus-cache` outside the checkout. Markdown tables are appended to `$GITHUB_STEP_SUMMARY`, and JSON + Markdown reports are uploaded via `actions/upload-artifact@v4`.
  2. `bonmin-check` runs inside `container: python:3.13-trixie`, inspects Debian 13 apt packaging for `coinor-bonmin`, and executes a live `bonmin` MINLP/MIQCP smoke solve when a `bonmin` executable is present (or verifies the built-in `minlp` fallback and `tests/test_minlp.py` when absent).

## Reproducing a Live `bonmin` Verification Container

OpenGAMS's optional `bonmin` adapter (`opengams/solvers/bonmin.py`) invokes a standalone `bonmin` executable supporting AMPL `.nl`/`.sol` files (`bonmin model.nl -AMPL`).

### 1. Checking Debian 13 (`python:3.13-trixie`)

In Debian 13 (Trixie), the `coinor-bonmin` source package provides C++ runtime and development libraries (`coinor-libbonmin4t64` and `coinor-libbonmin-dev`) rather than a standalone `/usr/bin/bonmin` AMPL executable. You can reproduce the CI environment check directly:

```bash
docker run --rm -v "$PWD:/work" -w /work python:3.13-trixie bash -euo pipefail -c '
  apt-get update -qq
  apt-get install -y -qq coinor-libipopt-dev pkg-config glpk-utils
  apt-cache policy coinor-bonmin coinor-libbonmin4t64 coinor-libbonmin-dev || true
  pip install -e ".[solvers,excel]" "cyipopt>=1.4" "numpy>=1.24"
  python -I scripts/corpus_sweep.py --compare-solvers --builtin
'
```

### 2. Running a Live `bonmin` Binary (CONDA-FORGE / `micromamba` Container)

To verify `opengams/solvers/bonmin.py` against a real compiled `bonmin` AMPL binary on Linux without building from source, use `conda-forge`'s `coin-or-bonmin` package inside `mambaorg/micromamba`:

```bash
docker run --rm -v "$PWD:/work" -w /work mambaorg/micromamba:latest bash -euo pipefail -c '
  micromamba install -y -n base -c conda-forge python=3.13 coin-or-bonmin
  eval "$(micromamba shell hook --shell bash)"
  micromamba activate base
  which bonmin
  pip install -e .
  python - << "PY"
from opengams import ModelStatus, run_gams
from opengams.ir import verify_primal_feasibility

minlp_src = """
Variables z, x; Integer Variable n;
x.lo = 0; x.up = 5; n.lo = 0; n.up = 5;
Equations obj, c1;
obj.. z =e= sqr(n - 2.6) + sqr(x - 1.2);
c1.. n + x =g= 3;
Model m /all/;
Solve m using MINLP minimizing z;
"""
ctx_ref = run_gams(minlp_src, solver="minlp")
ctx_bon = run_gams(minlp_src, solver="bonmin")
rec = ctx_bon.solves[-1]
ok, viol, msg = verify_primal_feasibility(rec.problem, rec.result.primal, check_integrality=True)
print("bonmin:", rec.result.model_status, rec.result.objective_value, "viol=", viol)
assert rec.result.model_status == ModelStatus.INTEGER_SOLUTION and ok, msg
assert abs(rec.result.objective_value - ctx_ref.solves[-1].result.objective_value) < 1e-4
PY
'
```

*(Alternatively, on `python:3.13-trixie`, a standalone ASL-linked `bonmin` binary can be compiled from source with COIN-OR's `coinbrew fetch Bonmin && coinbrew build Bonmin --prefix=/usr/local` after installing `build-essential gfortran liblapack-dev libblas-dev pkg-config git`.)*

## Corpus

| Repository | Commit | Licence | Programs |
|---|---|---|---:|
| [BTU-EnerEcon/EM.POWER-INVEST](https://github.com/BTU-EnerEcon/EM.POWER-INVEST/tree/1db1b8c647a5f8fd61e84e8d337184375371fa47) | `1db1b8c647` | MIT | 5 |
| [GEG-ETHZ/ReEDS](https://github.com/GEG-ETHZ/ReEDS/tree/6bd3128796b51aa7453f59edbf981366f7f7a65f) | `6bd3128796` | MIT | 4 |
| [H2020-newTRENDs/GEM-E3-Code](https://github.com/H2020-newTRENDs/GEM-E3-Code/tree/a4d3ab66bdbe370e0aa42bafd399b051eaae7e63) | `a4d3ab66bd` | MIT | 1 |
| [JustusvLiebig/GAMS_Optimization](https://github.com/JustusvLiebig/GAMS_Optimization/tree/67cc677830ad6044b0672fac50ddacfa804738d1) | `67cc677830` | Apache-2.0 | 1 |
| [KUAtmos/AIMTechnology_core](https://github.com/KUAtmos/AIMTechnology_core/tree/8b2b5204ae372875f16779e6e5fc5ad095ae970c) | `8b2b5204ae` | Apache-2.0 | 8 |
| [NicholasHRoy/Haikuv3_CarbonScore](https://github.com/NicholasHRoy/Haikuv3_CarbonScore/tree/4a93804d5379b3c061d9c979210638c5e901d2a8) | `4a93804d53` | MIT | 23 |
| [OSeMOSYS/OSeMOSYS_GAMS](https://github.com/OSeMOSYS/OSeMOSYS_GAMS/tree/8f2f3207190bea4fca683ca97573b75c682039d9) | `8f2f320719` | Apache-2.0 | 1 |
| [SLUTorbjornJansson/batmodel](https://github.com/SLUTorbjornJansson/batmodel/tree/4cb1ad9457b6bcfbf4de983a168d47f34342c5f0) | `4cb1ad9457` | CC0-1.0 | 1 |
| [SuCCESsIAM/CLASH](https://github.com/SuCCESsIAM/CLASH/tree/7af390c54b5d5f997715992a1c69d04b587e2d54) | `7af390c54b` | MIT | 5 |
| [SuCCESsIAM/SuCCESsIAM](https://github.com/SuCCESsIAM/SuCCESsIAM/tree/22a1c69432826c2b7e7e1e9fef31b481afbb1c2c) | `22a1c69432` | MIT | 8 |
| [V1aGK/GAMS_Profit](https://github.com/V1aGK/GAMS_Profit/tree/478b1c6083096cec2c8475b8173d71554a4abf5b) | `478b1c6083` | MIT | 1 |
| [bleibowicz/urban_climate_mitigation](https://github.com/bleibowicz/urban_climate_mitigation/tree/9a45903f479cad7fd5b16decf7557489b4837762) | `9a45903f47` | Apache-2.0 | 1 |
| [cga203/BiBiCo_land](https://github.com/cga203/BiBiCo_land/tree/41999e31910320a13bbc79d1045f511be394cb59) | `41999e3191` | Apache-2.0 | 1 |
| [chauenstein/COALMOD-World_v2.0](https://github.com/chauenstein/COALMOD-World_v2.0/tree/1582018a5c4efdc387c8c764247c552b56afa748) | `1582018a5c` | MIT | 2 |
| [chrismuris/S-DICE](https://github.com/chrismuris/S-DICE/tree/2fd91db3f91d99e2cedcd971e6398aba0b2cc392) | `2fd91db3f9` | MIT | 4 |
| [d2p-finance/cfmm-numopt](https://github.com/d2p-finance/cfmm-numopt/tree/b42e8629115e6570ea4c978686c3bb19173d5071) | `b42e862911` | MIT | 11 |
| [datejada/SCUC-using-LODF](https://github.com/datejada/SCUC-using-LODF/tree/882eb1abbf88cdd7e2f9dc32395939a3e383e124) | `882eb1abbf` | MIT | 1 |
| [datejada/SIGASUS](https://github.com/datejada/SIGASUS/tree/4aaf3616bcdb575eb6bea682b0b40d594c987a07) | `4aaf3616bc` | MIT | 1 |
| [datejada/generation-expansion-planning-models](https://github.com/datejada/generation-expansion-planning-models/tree/5c3e6f65799b975f137108ce8806e5f9138528e6) | `5c3e6f6579` | MIT | 9 |
| [demigod-ares/Microgrid-Basics-GAMS-codes](https://github.com/demigod-ares/Microgrid-Basics-GAMS-codes/tree/346830d755504dc7cde0996c13aabfbad1d31083) | `346830d755` | MIT | 71 |
| [diw-berlin/dieter_old](https://github.com/diw-berlin/dieter_old/tree/9cb0aabf0c17fb0c9eea2f8b1d57cf10637c651a) | `9cb0aabf0c` | MIT | 2 |
| [ds2010/Covid-19](https://github.com/ds2010/Covid-19/tree/4f38f3c98502a9b25102a27419af52e189dbc8de) | `4f38f3c985` | MIT | 4 |
| [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b6348834ee3ea3eea5803ea0ac90cacc52cff) | `fd4b634883` | BSD-3-Clause | 17 |
| [epri-dev/US-REGEN](https://github.com/epri-dev/US-REGEN/tree/5f0d2cca8d2eb2a9a20f3bf7c9b19394d75c9284) | `5f0d2cca8d` | BSD-3-Clause | 3 |
| [erezyerushalmi/Patent_Boxes_Tax_Credits](https://github.com/erezyerushalmi/Patent_Boxes_Tax_Credits/tree/cf0145d22fc1d8f2e5ccd95ef46727f8f07f898e) | `cf0145d22f` | MIT | 2 |
| [eunseong-park/mm2004-replication](https://github.com/eunseong-park/mm2004-replication/tree/100bb59fc883a44695be630096801fb73402d18f) | `100bb59fc8` | MIT | 1 |
| [frkunz/GAMS_PTDF_PSDF_LODF](https://github.com/frkunz/GAMS_PTDF_PSDF_LODF/tree/dbb761e0cab415d1215dacb6fd274a87824c5595) | `dbb761e0ca` | MIT | 1 |
| [frkunz/stELMOD](https://github.com/frkunz/stELMOD/tree/31c8a59f2d78bd751eebd7f260df74ca65a7a9a4) | `31c8a59f2d` | MIT | 1 |
| [highRES-model/highRES-GB](https://github.com/highRES-model/highRES-GB/tree/edad1399cb533f6da7c9b1cec9a886e5dab358e1) | `edad1399cb` | MIT | 1 |
| [iDesignRES/GGM](https://github.com/iDesignRES/GGM/tree/fa28dfd549011a91c15af2e2d8fe4fbfae24197b) | `fa28dfd549` | MIT | 7 |
| [iiasa/gams_stub](https://github.com/iiasa/gams_stub/tree/463a440ae3483ab241d7f1746ce38c086749f7fc) | `463a440ae3` | BSD-3-Clause | 1 |
| [jhultman/opti](https://github.com/jhultman/opti/tree/10d25d0bb7023d685709f1283f90198f32a8e67e) | `10d25d0bb7` | MIT | 7 |
| [kellinpelrine/VotingSim](https://github.com/kellinpelrine/VotingSim/tree/44b0b5e5f04f3897ef631a79efd4f0ddfe44c08b) | `44b0b5e5f0` | MIT | 1 |
| [lkarpavicius/Practice--vs-results-based-subsidies](https://github.com/lkarpavicius/Practice--vs-results-based-subsidies/tree/167fb2e38f772272cfd08d7778076a9c6da397c9) | `167fb2e38f` | MIT | 2 |
| [maranasgroup/Optimization_Methods_in_Metabolic_Networks](https://github.com/maranasgroup/Optimization_Methods_in_Metabolic_Networks/tree/f7577795b20ad9ea135108a7c4472da1785a446d) | `f7577795b2` | MIT | 28 |
| [merrickj/jmee2016](https://github.com/merrickj/jmee2016/tree/dcf767657302deae02b65a81e5d606d51d8667c8) | `dcf7676573` | MIT | 1 |
| [niclasmattsson/PhDenergymodels](https://github.com/niclasmattsson/PhDenergymodels/tree/58f0c08c20add806798f1c14cc33724fabdf6f81) | `58f0c08c20` | MIT | 5 |
| [paopis/REMES-EU](https://github.com/paopis/REMES-EU/tree/51799c64c01bc971875d1dd838a32b1bddd17d2e) | `51799c64c0` | Apache-2.0 | 1 |
| [paopis/REMES-EU-MultiFutures](https://github.com/paopis/REMES-EU-MultiFutures/tree/13d46a1bdb93ef54980e51ce56e8881773ee79f5) | `13d46a1bdb` | Apache-2.0 | 2 |
| [paopis/REMES-PATTERN](https://github.com/paopis/REMES-PATTERN/tree/43d9d743eb351a0ddb6581a47ed74a6fd2cc5a23) | `43d9d743eb` | Apache-2.0 | 4 |
| [ravulapreethi/Uncertainty_Optimization](https://github.com/ravulapreethi/Uncertainty_Optimization/tree/bf3223faff4cf6d83c220ab6b8aaa0e35d847eac) | `bf3223faff` | MIT | 4 |
| [shreeyashn20/Japan-Environmentally-Extended-Input-Output-Model](https://github.com/shreeyashn20/Japan-Environmentally-Extended-Input-Output-Model/tree/8bceb46b911fd3b23e6e92972bb98c9f60b858e6) | `8bceb46b91` | Apache-2.0 | 9 |
| [sina-04/GAMS-Optimization-Portfolio](https://github.com/sina-04/GAMS-Optimization-Portfolio/tree/8ebe1cade22a35fa40e0001cf7f5b1a70175dd13) | `8ebe1cade2` | MIT | 21 |
| [tommytommytommy/electricity-models](https://github.com/tommytommytommy/electricity-models/tree/6d9d79257e9352e0bac407f54cd87da5d3e723e7) | `6d9d79257e` | MIT | 2 |
| [witch-team/witch-cdr](https://github.com/witch-team/witch-cdr/tree/be34a2ee8c9da070eabfc90e074630ed2e75b173) | `be34a2ee8c` | Apache-2.0 | 5 |
| [witch-team/witchmodel](https://github.com/witch-team/witchmodel/tree/ae0804599f40c0f0bafbc4326e26a57a15008b09) | `ae0804599f` | Apache-2.0 | 9 |
| [xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives](https://github.com/xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives/tree/cbfe6fc60aaf963f50668ad491ca7b2fa00256ba) | `cbfe6fc60a` | Apache-2.0 | 4 |

