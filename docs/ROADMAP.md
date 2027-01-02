# Roadmap

**Goal:** run the World Bank's [MANAGE-WB](https://github.com/worldbank/MANAGE-WB) model (commit `4de012a`, Ghana, GTAP 9) from start to finish without GAMS and with the same results, then support more of the GAMS language and become faster.

**Limits:** OpenGAMS does not aim to support all old GAMS syntax. The only package that `opengams` requires is its own engine, `opengams-fast`. What OpenGAMS does not support must stop with an error, not give a different result.

## Finished

| Milestone | Release | Content | Issues |
|---|---|---|---|
| M1 | 0.2.0 | IPOPT with exact derivatives; two test systems of MANAGE-WB solve | [#6](https://github.com/star-boy-95/opengams/issues/6), [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| M2 | 0.2.0 | Preprocessor: `$` directives, macros, includes | [#9](https://github.com/star-boy-95/opengams/issues/9), [#10](https://github.com/star-boy-95/opengams/issues/10), [#11](https://github.com/star-boy-95/opengams/issues/11) |
| M3 | 0.2.0 | GDX, Excel, embedded Python | [#12](https://github.com/star-boy-95/opengams/issues/12), [#13](https://github.com/star-boy-95/opengams/issues/13), [#14](https://github.com/star-boy-95/opengams/issues/14) |
| M4 | 0.2.0 | Data step of MANAGE-WB (`gtapSamV6.gms`), sparse execution | [#15](https://github.com/star-boy-95/opengams/issues/15), [#16](https://github.com/star-boy-95/opengams/issues/16) |
| M5 | 0.2.0 | Baseline 2015–2050 agrees with GAMS; see [below](#m5-results-december-2026) | [#17](https://github.com/star-boy-95/opengams/issues/17) |
| M6 | 0.2.0 | Scenarios `none` and `numtest`; baseline in less than 10 minutes | [#18](https://github.com/star-boy-95/opengams/issues/18) |
| P1 | 0.3.0 | `SAMest.gms`, random draws, Excel shock files, `MCP` | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| P2 | 0.3.0 | Test on public GAMS models; see the [corpus sweep](CORPUS_SWEEP.md) | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| P3 | 0.3.0 | `MINLP`, `MIQCP`, asynchronous solves, GAMS Connect | [#21](https://github.com/star-boy-95/opengams/issues/21) |
| Public release | 0.4.0 | SCIP and Clarabel, more functions and syntax, tutorials, PyPI | [#44](https://github.com/star-boy-95/opengams/issues/44)–[#55](https://github.com/star-boy-95/opengams/issues/55) |
| Corrections | 0.4.2 | Wrong optima of integer models with large numbers; HiGHS on Python 3.10 | [#132](https://github.com/star-boy-95/opengams/pull/132), [#130](https://github.com/star-boy-95/opengams/pull/130) |
| M8 | 0.5.0 | Measure where the time goes; faster checks, GDX and reports; scenarios at the same time (`manage run -j`); most [speed targets](#m8-speed-of-050) were missed | [#88](https://github.com/star-boy-95/opengams/issues/88), [#90](https://github.com/star-boy-95/opengams/issues/90), [#91](https://github.com/star-boy-95/opengams/issues/91) |
| Corrections | 0.5.0 | MANAGE uses the SAM and the settings you chose, or refuses to start; output as in GAMS; damaged data files; Python equations that follow the data; Ctrl+C; MANAGE-WB through 2016 for [110 of 140 regions](MANAGE_GUIDE.md#which-countries-run) | [#127](https://github.com/star-boy-95/opengams/pull/127), [#128](https://github.com/star-boy-95/opengams/pull/128), [#122](https://github.com/star-boy-95/opengams/pull/122), [#125](https://github.com/star-boy-95/opengams/pull/125), [#126](https://github.com/star-boy-95/opengams/pull/126), [#129](https://github.com/star-boy-95/opengams/pull/129), [#141](https://github.com/star-boy-95/opengams/pull/141) |
| Corrections | 0.5.1 | Optima of small nonlinear models with very small or very large numbers; integer models with tiny demands or very wide bounds. Some [rare cases](https://github.com/star-boy-95/opengams/issues/116) stay open | [#123](https://github.com/star-boy-95/opengams/pull/123), [#144](https://github.com/star-boy-95/opengams/pull/144) |
| M9 | 0.6.0 | Faster check of large solutions, less time for freeing memory, early stop of models without a solution: [45% less time](#m9-speed-of-060) for the baseline of MANAGE | [#150](https://github.com/star-boy-95/opengams/issues/150) |
| Corrections | 0.6.1 | All data before the first calculation, load rules and more data statements as in GAMS; no crash of IPOPT on Linux. Some [differences from GAMS](https://github.com/star-boy-95/opengams/issues/134) stay open | [#156](https://github.com/star-boy-95/opengams/pull/156), [#157](https://github.com/star-boy-95/opengams/pull/157), [#159](https://github.com/star-boy-95/opengams/pull/159) |
| Corrections | 0.6.2 | Order of labels, loads and embedded Python as in GAMS; `.uel` and `.prior`. A few [differences from GAMS](https://github.com/star-boy-95/opengams/issues/134) stay open | [#163](https://github.com/star-boy-95/opengams/pull/163), [#164](https://github.com/star-boy-95/opengams/pull/164), [#165](https://github.com/star-boy-95/opengams/pull/165) |
| Corrections | 0.6.3 | Equilibrium models (`MCP`) no longer end at a price of practically zero where an equation is undefined | [#171](https://github.com/star-boy-95/opengams/pull/171) |
| Corrections | 0.6.4 | Shadow prices of integer models, and other differences found with published results of GAMS for 70 public models | [#175](https://github.com/star-boy-95/opengams/pull/175), [#176](https://github.com/star-boy-95/opengams/pull/176), [#177](https://github.com/star-boy-95/opengams/pull/177) |
| Corrections | 0.6.5 | No wrong "optimal", "infeasible" or "unbounded" where numbers cancel almost completely | [#181](https://github.com/star-boy-95/opengams/pull/181), [#182](https://github.com/star-boy-95/opengams/pull/182), [#185](https://github.com/star-boy-95/opengams/pull/185) |
| M10 | 0.7.0 | Optional engine in Rust for whole programs (`opengams-fast`); see the [guide](RUST_ENGINE.md). Corrections for balancing social accounting matrices and for equilibrium models | [#94](https://github.com/star-boy-95/opengams/issues/94), [#95](https://github.com/star-boy-95/opengams/issues/95), [#96](https://github.com/star-boy-95/opengams/issues/96), [#97](https://github.com/star-boy-95/opengams/issues/97), [#98](https://github.com/star-boy-95/opengams/issues/98), [#188](https://github.com/star-boy-95/opengams/issues/188), [#116](https://github.com/star-boy-95/opengams/issues/116) |
| Corrections | 0.7.1 | The Python engine needs less time for large square systems (`CNS`) than in 0.7.0; newer library between Rust and Python | [#193](https://github.com/star-boy-95/opengams/pull/193), [#194](https://github.com/star-boy-95/opengams/pull/194) |
| Corrections | 0.7.2 | Faults found with models that others have published: IFPRI's standard CGE model runs in the Rust engine, and poorly scaled linear programs get a second attempt with HiGHS | [#197](https://github.com/star-boy-95/opengams/pull/197), [#198](https://github.com/star-boy-95/opengams/pull/198), [#199](https://github.com/star-boy-95/opengams/pull/199) |
| Corrections | 0.7.3 | The check of linear and mixed-integer linear programs uses the allowed gap of the corrected solution; the Rust engine reads the environment variables of the computer | [#202](https://github.com/star-boy-95/opengams/pull/202) |
| M11 | 0.8.0 | The Rust engine runs programs by default (including Intel Mac wheels for `opengams-fast` and `opengams-ipopt`, released 1 January 2027) | [#184](https://github.com/star-boy-95/opengams/issues/184), [#206](https://github.com/star-boy-95/opengams/pull/206) |
| Corrections | 0.8.1 | An independent check withdraws wrong optima of nonlinear models; less time for models with many similar solves; first version in the browser, for testing | [#214](https://github.com/star-boy-95/opengams/pull/214), [#215](https://github.com/star-boy-95/opengams/pull/215), [#216](https://github.com/star-boy-95/opengams/pull/216), [#217](https://github.com/star-boy-95/opengams/pull/217), [#219](https://github.com/star-boy-95/opengams/pull/219), [#225](https://github.com/star-boy-95/opengams/pull/225), [#227](https://github.com/star-boy-95/opengams/pull/227) |

[#22](https://github.com/star-boy-95/opengams/issues/22) is the tracking issue of these milestones. The [changelog](../CHANGELOG.md) lists all changes.

## Next: NLP certification, speed, and OpenGAMS in the browser

Issue [#104](https://github.com/star-boy-95/opengams/issues/104) has the complete plan and its reasons. The post-`0.8.0` nonlinear architecture plan is detailed in [NLP_CERTIFICATION_PLAN.md](NLP_CERTIFICATION_PLAN.md) and tracked in [#211](https://github.com/star-boy-95/opengams/issues/211).

| Milestone | Planned for | Content | Issues |
|---|---|---|---|
| Corrections | 0.8.2 | Wrong optima that remain: linear models with a tiny objective in Clarabel, and rare forms of nonlinear and quadratic models | [#223](https://github.com/star-boy-95/opengams/issues/223), [#222](https://github.com/star-boy-95/opengams/issues/222), [#224](https://github.com/star-boy-95/opengams/issues/224), [#226](https://github.com/star-boy-95/opengams/issues/226) |
| Scaling and presolve | later | Nonlinear models in better units, and without equations that only report. Only if tests show a clear benefit: the first version lost right optima and confirmed points that are no minimum. Then retire old heuristics one at a time | [#211](https://github.com/star-boy-95/opengams/issues/211), [#220](https://github.com/star-boy-95/opengams/pull/220) |
| Speed | after 0.8.0 | Data and equation building as fast as GAMS (target: 30 seconds or less for the baseline), plus follow-up equation-reuse optimizations (`v0.4` → `v0.8` report published in `#101`) | [#92](https://github.com/star-boy-95/opengams/issues/92), [#93](https://github.com/star-boy-95/opengams/issues/93), [#101](https://github.com/star-boy-95/opengams/issues/101) |
| M12 | 0.9.0 | OpenGAMS in the browser, without installation and without internet (pure-Rust directed-rounding enclosure backend, offline Web Worker + Service Worker PWA scenario runner, and hardware benchmark in [BROWSER_WASM.md](BROWSER_WASM.md)) | [#102](https://github.com/star-boy-95/opengams/issues/102), [#103](https://github.com/star-boy-95/opengams/issues/103), [#36](https://github.com/star-boy-95/opengams/issues/36) |

On computers without a ready-made Rust package, `pip install opengams` still works, with the Python engine. No milestone may weaken the checks of the results.

### `v0.4` → `v0.8` Speed & Parity Trajectory (MANAGE-WB Ghana, 2015–2050)

End-to-end wall-clock progression for MANAGE-WB Ghana (`gtapSamV6.gms` data, 36-year `run.gms` baseline with 39 solves, and the full `opengams manage run` suite of 114 solves including `none` and `numtest`) on a 16-core Linux server (`OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1` for `v0.8.0` runs; single-run aggregate timings only — no private MANAGE/GTAP data or local paths are included). Commercial GAMS wall-clock times are intentionally not benchmarked because OpenGAMS is clean-room and uses no GAMS licence; commercial-GAMS parity is measured against the published GAMS 55.2 reference values [below](#reference-values-gams-552-ghana-gtap-9) and the 70 public models with published GAMS listings in [CORPUS_SWEEP.md](CORPUS_SWEEP.md).

| Release & Engine | Baseline (`run.gms`, 39 solves) | Full suite `-j 1` (114 solves) | Full suite `-j 2` | Peak RSS (`-j 1` suite) | Accuracy & Parity Summary |
|---|---:|---:|---:|---:|---|
| `v0.4.1` (Python) | 4 min 3 s (243 s) | 10 min 23 s (623 s) | — | — | Meets all M5 reference tolerances (`rgdpmp` `6e-16`, `gdpmp` `6.6e-5`) |
| `v0.5.0` (Python) | 4 min 6 s (246 s) | 10 min 23 s (623 s) | 7 min 19 s (439 s) | — | Identical economic results |
| `v0.5.1` (Python) | 4 min 19 s (259 s) | 10 min 25 s (625 s) | 7 min 18 s (438 s) | — | Identical economic results |
| `v0.6.0` (Python) | 2 min 22 s (142 s) | 6 min 20 s (380 s) | 4 min 22 s (262 s) | — | Economic results agree to ≥ 10 digits; early stop on infeasible `m_ghginv` |
| `v0.7.0` (Python) | 3 min 45 s (225 s) | — | — | — | Exact-slope `CNS` check added; all 114 solves match `0.6.5` |
| `v0.7.0` (Rust, opt-in) | 34–36 s | — | — | — | All 114 solves match `0.6.5` ([`crates/PARITY.md`](../crates/PARITY.md): `manage` 4/4 equal) |
| `v0.7.1` (Python) | 3 min 4 s (184 s) | — | — | — | NumPy `CNS` check; identical results |
| `v0.8.0` (Python fallback) | 2 min 7 s (127 s) | 5 min 58 s (358 s) | — | 1,440 MiB | 36/36 simulation years `SOLVED` (0 primal violations); `m_ghginv` flagged `DO_NOT_USE` |
| **`v0.8.0` (Rust default)** | **1 min 20 s (80 s)** | **3 min 38 s (218 s)** | **2 min 41 s (161 s)** | **918 MiB** | **36/36 simulation years `SOLVED` (0 primal violations); agrees with Python & M5** |

Per-step breakdown of the clean `v0.8.0` (`40aa8a08`) Ghana 2015–2050 runs on the same 16-core Linux server:

- **`v0.8.0` Rust default (`-j 1`):** `data` `3.9 s` (1 solve) + `baseline` `80.7 s` (39 solves) + `scenario:none` `56.8 s` (37 solves) + `scenario:numtest` `75.1 s` (37 solves) = **218.3 s (3 min 38 s)** total including reports/checks, **918 MiB** peak RSS.
- **`v0.8.0` Rust default (`-j 2`):** `data` `3.7 s` + `baseline` `80.0 s` + parallel `scenario:none` (`56.3 s`) / `scenario:numtest` (`75.4 s`) = **160.8 s (2 min 41 s)** total (**3.9× faster** than `v0.4.1` sequential and **2.7× faster** than `v0.5.0` `-j 2`), **934 MiB** peak RSS.
- **`v0.8.0` Python fallback (`-j 1`):** `data` `8.1 s` + `baseline` `126.7 s` + `scenario:none` `105.5 s` + `scenario:numtest` `113.7 s` = **358.5 s (5 min 58 s)** total, **1,440 MiB** peak RSS (**1.64× slower** and **1.57× higher peak RSS** than `v0.8.0` Rust).
- **Why `v0.8.0` Rust baseline (`80 s`) is slower than `v0.7.0` Rust (`34–36 s`):** as documented in [RUST_ENGINE.md](RUST_ENGINE.md#whom-it-helps), `0.8.0` added stricter post-solve checks, unit-independent optimum refinement, and longer infeasible-model retries (affecting the infeasible auxiliary `m_ghginv` sub-model and yearly `CNS` solves). Reaching the `≤ 30 s` baseline target without weakening verification remains tracked in [#92](https://github.com/star-boy-95/opengams/issues/92) and [#93](https://github.com/star-boy-95/opengams/issues/93).

Public benchmarks (47-repo / 304-program corpus sweep, built-in 7-model multi-solver matrix, and the 9,200-equation × 3-year synthetic `CNS` benchmark — **5.5× faster** and **2.2× lower peak RSS** in `v0.8.0` Rust vs Python) and single-command reproduction instructions are documented in [CORPUS_SWEEP.md](CORPUS_SWEEP.md).

### M9: speed of 0.6.0

The target for 0.6.0 was 45 seconds for the baseline of MANAGE-WB. **0.6.0 takes about 45% less time than 0.5.1, but misses this target by far.**

| Ghana, on a Linux server with 16 processor cores | 0.5.1 | 0.6.0 | 0.5.1 with `-j 2` | 0.6.0 with `-j 2` |
|---|---:|---:|---:|---:|
| Baseline 2015–2050 | 4 min 19 s | 2 min 22 s | 4 min 18 s | 2 min 22 s |
| Whole suite | 10 min 25 s | 6 min 20 s | 7 min 18 s | 4 min 22 s |

Each time is one run; the four ran at the same time, beside the test suite. The economic results agree to at least ten digits. The emission figures differ, because the model `m_ghginv` has no solution and IPOPT now gives up earlier.

Most of a year went into the exact check of the solution and into freeing memory, not into building the equations. Reusing the equations of one year for the next ([#92](https://github.com/star-boy-95/opengams/issues/92), [#93](https://github.com/star-boy-95/opengams/issues/93)) moved to a later release: the labels of almost all rows change every year, so a safe version needs more than 1,000 lines for an estimated 0.4 to 0.7 seconds per year.

### M8: speed of 0.5.0

The targets for 0.5.0 were 75 seconds for the baseline of MANAGE-WB, and 4 minutes (Mac) or 8 minutes (Linux) for the whole suite: data, baseline and the scenarios `none` and `numtest`. **The baseline takes more than three times its target. The whole suite reaches the Linux target only with two scenarios at the same time (`-j 2`).** One after the other, 0.5.0 is as fast as 0.4.1.

| Ghana, on a Linux server with 16 processor cores | Target | 0.4.1 | 0.5.0 | 0.5.0 with `-j 2` |
|---|---:|---:|---:|---:|
| Baseline 2015–2050 | 1 min 15 s | 4 min 3 s | 4 min 6 s | 4 min 13 s |
| Whole suite | 8 min | 10 min 23 s | 10 min 23 s | 7 min 19 s |

Each time is one run. All three runs give the same numbers in the result files. The Mac was not measured for this release.

The [profiling page](PROFILING.md#v04x-baseline-after-105) has the times before M8. The faster equation building of [#89](https://github.com/star-boy-95/opengams/issues/89) was tried and is not part of 0.5.0: in the test it saved 0.26% of the total time, and building the equations became slower.

## Results for MANAGE-WB

### Reference values (GAMS 55.2, Ghana, GTAP 9)

| Year | Real GDP (`rgdpmp`) | Nominal GDP (`gdpmp`) |
|---|---:|---:|
| 2014 | `39.543756` | `39.543756` |
| 2015 | `40.405102` | `40.864053` |
| 2020 | `51.362446` | `54.338234` |
| 2030 | `82.207562` | `94.779602` |
| 2050 | `215.655728` | `349.958066` |

### M5 results (December 2026)

`run.gms` runs for Ghana from 2015 to 2050 without GAMS and meets every M5 target, with the tolerances above. `tests/test_m5_baseline.py` checks it; it requires external fixture files (`OPENGAMS_MANAGE_KIT_DIR`) and starts from `reference/BaseBridge_GHA_GTAP_9.xlsx`, the bridge file of the GAMS run.

| Worst relative error | Years | Limit | Result |
|---|---|---:|---:|
| `rgdpmp` | 2014–2050 | 1e-4 | 6e-16 |
| `gdpmp` | 2014–2050 | 1e-4 | 6.6e-5 (2050) |
| `er` | 2014–2050 | 1e-4 | 0 |
| `xp`, 1,887 values above 1e-6 | 2014–2050 | 1e-3 | 4.8e-4 (`a-ele`, 2050) |

| Year | `rgdpmp` | `gdpmp` | Error of `gdpmp` |
|---|---:|---:|---:|
| 2014 | 39.543756 | 39.543756 | 6e-16 |
| 2015 | 40.405102 | 40.864056 | 6e-8 |
| 2020 | 51.362446 | 54.338421 | 3.5e-6 |
| 2030 | 82.207562 | 94.781153 | 1.6e-5 |
| 2050 | 215.655728 | 349.981328 | 6.6e-5 |

- **Solves:** all 36 years solve at the first attempt with 9,452 equations and variables. The largest unscaled residual is 9e-10.
- **`m_ghgInv`:** infeasible, and the model carries on. One row has a single variable, whose upper bound gives only a seventh of what the row needs. OpenGAMS reports an iteration limit (solver status 2, model status 13), because it has no proof of infeasibility.
- **`m_balanceXfmSup`:** ends with model status 13, as IPOPT makes no more progress. Its objective, a sum of squares, is 4e-17 at a feasible point, so the result is right. The program does not test this status.

**Time of `run.gms`** on a laptop with 8 threads (Python 3.12), against the 10 minutes of M6: 149 s in a quiet moment, 178 s beside other work.

| Phase | Seconds (149 s run) |
|---|---:|
| Preprocessing and parsing | 4.0 |
| Data and calibration, up to the first CNS | 22.7 |
| Generating equations | 1.08 per year, 38.9 in all |
| IPOPT, with certification | 1.00 per year, 35.9 in all |
| After the last solve, with reports and GDX | 31.6 |
| The rest: statements between the solves | 16 |

All GDX statements together take 10.6 s and are part of these phases. `gtapSamV6.gms` adds 15 s before.

#### Why M5 starts from the bridge file of the reference

Started from the SAM that OpenGAMS balances itself, `gdpmp` was 3.7e-4 off in 2015 and 1.1e-3 in 2050. The cause is not in `run.gms` but in the QCP `hpd` of `gtapSamV6.gms`, which M4 tests separately:

- `hpd` minimizes squared relative changes under linear constraints, so it is strictly convex in the SAM cells and has one optimum. Its constraints are homogeneous up to terms of 1e-6: scaling the whole SAM by 1+e keeps it feasible and costs only about e² in the objective. In this flat valley, points that differ visibly are equally good for a solver.
- The reference stopped at an objective of 0.0033987966, OpenGAMS at 0.0033987941, and the converged value is 0.0033987930. The iterates of IPOPT pass the point of the reference shortly before they converge. With the objective row substituted and the documented GAMS defaults for IPOPT, it stops next to that point; with a tighter tolerance it goes on to the optimum.
- The difference matters for electronics (`a-ele`). Exports take almost all of the output, and what is left for the domestic market is 11% larger in the reference. That moves the output of `a-ele` in 2015 by 46%.
- Starting `run.gms` from the bridge file of the reference removes the difference: real GDP then agrees to the last digit in every year.

Looser IPOPT tolerances would come closer to the reference in `gdpmp`, but not reach it in `xp`, and would make every other solution less accurate. They stay as they are.

#### Where the remaining 6.6e-5 come from

The reference run read its bridge file with a stand-in for GDXXRW (an external `gdxxrw.py` script), which leaves out labels that are blank in one header level. That drops 72 records, `actPar(a,"depr","")` and `actPar(a,"physProd","")`: the depreciation rates and the physical output of the sectors. GDXXRW is documented to read such a cell as an empty label, and OpenGAMS does so. As an experiment, the same 72 records were left out in OpenGAMS too. Then `gdpmp` agrees within 4e-9 and `xp` within 6e-8 in all years. Everything else read from the workbook agrees with the GDX file of the GAMS run: 46 symbols, with values within 5e-15.

## Rules for work on MANAGE-WB

1. **No GTAP or MANAGE-WB files in this repository.** The tests that need them read the folders `OPENGAMS_MANAGE_KIT_DIR` and `OPENGAMS_MANAGE_WB_DIR` and are skipped without them.
2. **Never change a tolerance or a reference value to make a test pass.** If a target seems wrong, show the evidence and ask the owner.
3. **Keep these behaviors, on which the model relies:** `$` on `EPS` is true; Excel labels are trimmed, and empty or zero cells of parameters are dropped; `m_ghgInv` is infeasible for Ghana and the model continues; `solvestat`, `modelstat` and `walras` control the repeated attempts in `run.gms`.
