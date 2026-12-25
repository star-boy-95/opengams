# OpenGAMS Central Roadmap — Running MANAGE-WB & Expanding GAMS Coverage

> **Master Tracking Issue:** [#22](https://github.com/star-boy-95/opengams/issues/22)
> **Live Feature Coverage Matrix:** [`docs/FEATURE_SUPPORT.md`](FEATURE_SUPPORT.md)
> **Status:** M1–M6 are complete (`v0.2.0`), Post-MANAGE-WB P1–P3 ([#19](https://github.com/star-boy-95/opengams/issues/19)–[#21](https://github.com/star-boy-95/opengams/issues/21)) are complete (`v0.3.0`), and the public-release ecosystem & completeness wave ([#44](https://github.com/star-boy-95/opengams/issues/44)–[#55](https://github.com/star-boy-95/opengams/issues/55)) ships in `v0.4.0`.
> **Starting point:** `v0.1.1` (`51610a9`)

## 1. Goal & Non-Goals

**Primary Goal:** Run the World Bank's [MANAGE-WB](https://github.com/worldbank/MANAGE-WB) computable general equilibrium (CGE) model (commit `4de012a`, Ghana GTAP 9 test case + portability patch) from start to finish with **no GAMS installation**, matching the GAMS 55.2 + IPOPT reference outputs within the target tolerances below. Afterward, widen GAMS language and solver coverage in the prioritized Post-MANAGE-WB order.

**Non-Goals:**
- Reimplementing all decades of legacy GAMS syntax or commercial solvers.
- Adding mandatory third-party dependencies to the core `opengams` package (`dependencies = []` stays empty).
- Silently approximating, dropping, or bypassing unsupported directives, model types, or solver tolerances. Every unsupported construct must fail explicitly with a clear error, and no solve may be certified optimal/solved unless the original unscaled equations pass.

---

## 2. Starting Point (`v0.1.1`) & Diagnostic Root Causes

All of these are resolved in `v0.2.0`.

| Check | OpenGAMS `v0.1.1` | Root Cause in Current Codebase | Tracking Issue |
|---|---|---|---|
| `run.gms` | `ParseError (line 18, col 3): Unexpected token '$' at start of statement` | Preprocessor in `opengams/lang/lexer.py` handles only 15 directives and rejects indented/tagged `$` & `$$` directives. | [#9](https://github.com/star-boy-95/opengams/issues/9), [#10](https://github.com/star-boy-95/opengams/issues/10), [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `gtapSamV6.gms` | `LexError (line 398): Unsupported GAMS directive '$iftheni.gdld'` | No tagged conditional stack (`$iftheni.tag`/`$endif.tag`) or macro/file directives. | [#10](https://github.com/star-boy-95/opengams/issues/10), [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `fixtures/qcp.gms` (922 eqs, 2,512 vars, 8,313 nnz) | `RecursionError`; with higher limit hits 60s on `auglag` with KKT error 21 | `_parse_additive` builds deep left-leaning `ast.BinaryOp` spines; `_eval_algebraic` recurses on AST; pure-Python `auglag` lacks sparse Hessian & IPOPT interior-point convergence. | [#6](https://github.com/star-boy-95/opengams/issues/6), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| `fixtures/cns.gms` (9,452 eqs & vars, 31,818 nnz) | `ParseError (line 9564, col 19): Invalid index argument '-'` on `ncpvupow(-1e-06, ...)` | `ncpvupow` missing from `BUILTIN_FUNCTIONS` (`parser.py:1367`); `CNS` rejected by `SUPPORTED_PROBLEM_TYPES`; `m.domlim` missing from `MODEL_OPTION_ATTRS`. | [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| Binary `.gdx` & `gdxxrw` | JSON-only OGDX; no `.xlsx` reader/writer | No `GAMS-dev/gdx` binary bindings, no built-in `openpyxl` `gdxxrw`, no embedded Python bridge. | [#12](https://github.com/star-boy-95/opengams/issues/12), [#13](https://github.com/star-boy-95/opengams/issues/13), [#14](https://github.com/star-boy-95/opengams/issues/14) |

---

## 3. Core Architecture Design

### 3.1 Preprocessor (`opengams/lang/preprocessor.py`)
Replace the single-pass 130-line `preprocess_gams()` in `opengams/lang/lexer.py` with a dedicated preprocessor module:
- **`SourceMap`**: Every emitted output line stores `SourceOrigin(file_path, original_line, include_chain)` so `LexError`, `ParseError`, and runtime exceptions report exact original filenames and line numbers through nested `$include` / `$batinclude` / `$libinclude` / `$macro` expansions.
- **Scoped Compile-Time State**:
  - Separate `global_vars` (`$setglobal`, `$evalglobal`, `$dropglobal`) and per-file `local_vars` (`$setlocal`, `$set`, `$eval`) stacks, plus positional argument frames (`%1`..`%9`, `%*`) for `$batinclude`.
  - Virtual compile-time variable resolver for `%system.fn%`, `%system.incline%`, `%system.dirsep%`, `%system.filesys%`, `%system.gamsrelease%`, `%gams.scrdir%`, `%gams.wdir%`, and `%sysenv.NAME%`.
  - Parametric `$macro name(p1, p2) body` expansion with lexical hygiene.
- **Nested & Tagged Conditional Stack**:
  - Handles indented `$` and `$$` forms for `$if`, `$ifi`, `$ife`, `$ifthen`, `$iftheni`, `$ifthene`, `$elseif`, `$elseifi`, `$else`, `$endif` with optional `.tag` matching (e.g., `$iftheni.gdld` ... `$endif.gdld`).
  - Predicates: `not`, `exist`, `dexist`, `set`, `setglobal`, `defined`, `errorfree`, case-sensitive/insensitive string tests, and numeric `$ife`/`$ifthene` expressions.
- **File, Data, Mode & Execution Directives**:
  - `$include`, `$batinclude`, `$libinclude`, `$onecho`/`$offecho`, `$abort`, `$exit`.
  - Mode toggles plumbed to parser/runtime: `$onmulti`/`$offmulti`, `$onglobal`/`$offglobal`, `$onempty`/`$offempty`, `$ondotl`/`$offdotl`.
  - Compile-time data directives (`$gdxin`, `$gdxout`, `$load`, `$loaddc`, `$unload`, including `a<b.dim1`) emitted as ordered compile-time actions so subsequent `$if defined` checks reflect loaded symbols.
  - `$call` and `$onembeddedcode`/`$offembeddedcode` strictly gated behind `allow_exec=True` (`--allow-exec`), default `False` everywhere and permanently `False` in Studio.

### 3.2 Symbol Storage & Exact `EPS` Semantics (`opengams/lang/runtime.py`)
- **Sparse Indexed Symbol Tables**:
  - Retain sparse dictionaries for scalar/1-D lookups while adding secondary hash-index maps on multi-dimensional `SetSymbol` and `ParamSymbol` instances (indexed by leading/bound key positions).
  - `$`-conditioned `sum`, `prod`, `smin`, `smax`, `loop`, indexed assignments, and equation generation iterate over active sparse tuples intersected with controlling set indices rather than full Cartesian products.
- **Exact `EPS` Propagation**:
  - Introduce an explicit `GAMS_EPS` numeric sentinel (distinct from plain `0.0`) throughout numeric evaluation and aggregation:
    - `$` condition on `EPS` evaluates to `True`.
    - `EPS + x == x` for nonzero `x`; summing only `EPS` values yields `EPS` (remaining truthy in `$`).
    - Dividing by `EPS` raises an explicit `EvaluationError`.
- **Extended Symbols & Attributes**:
  - `singleton set`, `acronyms`, `put` / `put_utility`, `execute`, `option kill`.
  - Set attributes: `.tl`, `.te`, `.val`, `.pos`; variable/equation `.scale`; full model attributes (`solvestat`, `modelstat`, `numinfes`, `suminfes`, `numequ`, `numvar`, `optfile`, `iterlim`, `reslim`, `holdfixed`, `solvelink`, `solprint`, `savepoint`, `limrow`, `limcol`, `resusd`, `resgen`, `iterusd`, `domlim`).
- **Performance Escalation Gate**:
  - Benchmark M1 (`qcp.gms`, `cns.gms`) and M4 (`gtapSamV6.gms` full data load + instantiation) before building M5/M6.
  - Target budget: full 36-year baseline (2015–2050, 9,452 eqs/year) in **< 10 minutes** wall-clock time (GAMS reference: ~30s). If pure-Python dictionary/hash-join generation projects > 6 minutes across 36 years, introduce a NumPy/compiled sparse-kernel core before M5.

- **M4 benchmark (December 2026, 8-thread laptop, Python 3.12; median of three runs):**

  | `gtapSamV6.gms`, Ghana | Seconds |
  |---|---:|
  | Preprocessing, with compile-time GDX, Excel and embedded Python | 1.3 |
  | Parsing | 0.3 |
  | `execute_load`/`execute_unload` (4 million records) | 7.3 |
  | Data calculations | 3.3 |
  | Generating the balancing QCP (922 × 2,512) | 0.1 |
  | IPOPT, with certification | 1.6 |
  | Writing both workbooks | 0.7 |
  | **Total** | **14.8** |

  A first look at `run.gms` (M5) generates the 2015 CNS with 9,452 equations and variables, as GAMS does, in 1.5–2 s, after 0.3–0.6 s of statements per year. IPOPT takes 2.5–5 s for a system of this size (`cns.gms`), and reading data and calibration about 25 s once. That projects to **3–5 minutes for 36 years** if each year solves at the first attempt, so no compiled core is planned. The hot spots left are the Python certification of each solve, the text of every generated row, and conditions on `x.l`, which are tested tuple by tuple.

### 3.3 Equation Generator, Iterative AD & Sparse Hessian (`parser.py`, `ad.py`, `solvers/ipopt.py`)
- **Recursion-Free Parsing & Instantiation**:
  - Replace recursive AST walks in `_eval_algebraic` and `_eval_numeric` with an explicit iterative evaluator and flatten long `+`/`-` chains so 10,000+ term equations parse and instantiate safely within Python's default recursion limit.
- **Compiled Sparse AD Tape (`CompiledNLSystem`)**:
  - Compile instantiated `NLNode` graphs once per solve into compact flat opcode arrays (`op`, `lhs`, `rhs`, `const`, `var_col`) instead of re-traversing Python object graphs on every solver iteration.
  - Precompute exact sparse Jacobian sparsity pattern `(jac_rows, jac_cols)` and exact sparse **Hessian of the Lagrangian** `(hess_rows, hess_cols)` lower-triangle pattern using symbolic/reverse-over-forward second-order tape evaluation (verified against finite differences on every supported operator including `ncpvupow`, `ncpvusin`, `sigmoid`, `power`, `log`, `exp`, `sqrt`, `sqr`).
- **`IPOPTSolver` (IPOPT C API, `cyipopt` fallback) & `CNS` Certification**:
  - Optional adapter in `opengams/solvers/ipopt.py` supporting `NLP`, `QCP`, `DNLP`, and `CNS`.
  - `CNS` is validated as square (`num_eqs == num_free_vars`), passed to IPOPT with a constant `0.0` objective, and certified solved **only** after `verify_primal_feasibility` confirms all original unscaled equation residuals pass.
  - Hard-coded unavailable solvers such as `option nlp=conopt4` automatically fall back to `ipopt` with a clear logged notice (never silently).

### 3.4 Binary GDX, Built-in `gdxxrw` & Embedded Python (`opengams/gdx/`, `opengams/lang/embedded.py`)
- **Binary GDX (`opengams/gdx/binary.py`)**: Built on open-source [GAMS-dev/gdx](https://github.com/GAMS-dev/gdx) (keeping its copyright notice in `THIRD_PARTY_LICENSES`), supporting sets (with `.te` text), parameters, variables, equations, `EPS`, `±INF`, and `.dim1`–`.dim7` domain projection. OGDX (`.ogdx.json`) remains supported.
- **Built-in `gdxxrw` (`opengams/gdx/excel.py`)**: Pure-Python `openpyxl` engine intercepting `gdxxrw`/`gdxxrw.exe` calls directly inside OpenGAMS, enforcing label whitespace trimming (`" TOFP"` -> `"TOFP"`), blank/zero dropping for parameters, textless set element retention, `rdim`/`cdim` defaults (`1,1` when neither given; `0` for the omitted dimension when one is given), downward/rightward cell clearing on write, and cached formula value handling.
- **Embedded Python (`opengams/lang/embedded.py`)**: Opt-in `--allow-exec` bridge exposing `gams.get`, `gams.set`, `gams.db`, `gams.ws.add_database_from_gdx`, `gams.wdir`, `gams.printLog`, and `os.environ` synchronization.

### 3.5 Optional Extras & Licensing (`pyproject.toml`)
- Core `dependencies = []` (zero mandatory dependencies).
- Optional extras:
  - `opengams[solvers]`: `scipy>=1.11`, `highspy>=1.7`
  - `opengams[ipopt]`: `opengams-ipopt>=0.4.0` (`cyipopt>=1.4` where no wheel exists), `numpy>=1.24` (EPL-2.0 external dependency; zero code copied)
  - `opengams[excel]`: `openpyxl>=3.1`
  - `opengams[manage]`: combines `solvers`, `ipopt`, `excel`, and binary GDX support.

### 3.6 Review of Pre-Made Architectural Decisions
All 6 decisions in the specification are adopted as-is with **no proposed reversals**:
1. IPOPT (`opengams-ipopt` wheel or system `libipopt` C API, `cyipopt` fallback) with exact sparse Jacobians & Hessians as optional dependency.
2. CNS solved as a square system with constant objective and unscaled residual certification.
3. Open-source `GAMS-dev/gdx` for real binary GDX while retaining OGDX.
4. Built-in `openpyxl`-based `gdxxrw` inside OpenGAMS. *(Implementation note: because `openpyxl` does not evaluate Excel formulas itself, we will preserve cached values on read via `data_only=True` and audit whether any MANAGE-WB output workbook written during `gtapSamV6.gms` has dependent formulas read back before recalculation; if so, we will evaluate simple workbook formulas in-process or document the exact gap before M4 sign-off.)*
5. Zero mandatory core dependencies (`opengams[manage]` extra).
6. Opt-in `--allow-exec` for `$call`, `execute`, `put_utility 'shell'`, and embedded Python (off by default, always off in Studio).

---

## 4. Milestones, Quantitative Targets & GitHub Issues

| Milestone | Status | GitHub Milestone | Tracking Issues | Quantitative Acceptance Gate |
|---|---|---|---|---|
| **M1. Solve Fixtures** | Complete (`v0.2.0`) | Milestone 1 | [#6](https://github.com/star-boy-95/opengams/issues/6), [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) | `qcp.gms` obj = `0.0033987966` (rel err `< 1e-5`); `cns.gms` solved with every scaled residual `< 1e-6`; each `< 60s` total. |
| **M2. Preprocessor** | Complete (`v0.2.0`) | Milestone 2 | [#9](https://github.com/star-boy-95/opengams/issues/9), [#10](https://github.com/star-boy-95/opengams/issues/10), [#11](https://github.com/star-boy-95/opengams/issues/11) | `gtapSamV6.gms` & `run.gms` preprocess cleanly with accurate file/line errors; unit tests for nesting, `.tag`, `batinclude`, macro scope. |
| **M3. Data & Embedded Python** | Complete (`v0.2.0`) | Milestone 3 | [#12](https://github.com/star-boy-95/opengams/issues/12), [#13](https://github.com/star-boy-95/opengams/issues/13), [#14](https://github.com/star-boy-95/opengams/issues/14) | Every bundled `dat/*.gdx` loads; write -> re-read preserves values, `EPS`, `±INF`, set text; `gdxxrw` Excel traps & `gams.*` bridge tested. |
| **M4. Language & Data Step** | Complete (`v0.2.0`) | Milestone 4 | [#15](https://github.com/star-boy-95/opengams/issues/15), [#16](https://github.com/star-boy-95/opengams/issues/16) | `gtapSamV6.gms` runs for Ghana; balancing obj matches M1 (`0.0033987966`, `< 1e-5`); both Excel files written; speed benchmark completed. |
| **M5. Baseline (2015–2050)** | Complete (`v0.2.0`) | Milestone 5 | [#17](https://github.com/star-boy-95/opengams/issues/17) | 2015 single-year then all 36 years solve (9,452 eqs each); `m_ghgInv` infeasibility reproduced; `rgdpmp`/`gdpmp`/`er` `< 1e-4` vs `macro.csv`; `xp` `< 1e-3` (> `1e-6`) vs `sector_output_xp.csv`. |
| **M6. Scenarios & Speed** | Complete (`v0.2.0`) | Milestone 6 | [#18](https://github.com/star-boy-95/opengams/issues/18) | 2015–2030 `none` reproduces baseline; `numtest` (+10% ER) gives +10% `gdpmp` & unchanged `rgdpmp` (`< 1e-6`); 2050 baseline `< 10 min`. |
| **Post-MANAGE-WB P1** | Complete (`v0.3.0`) | Milestone 7 | [#19](https://github.com/star-boy-95/opengams/issues/19) | `SAMest.gms`, sensitivity/random draws, Excel shock files, and `MCP` model type. |
| **Post-MANAGE-WB P2** | Complete (`v0.3.0`) | Milestone 7 | [#20](https://github.com/star-boy-95/opengams/issues/20) | Public GAMS CGE/economic model corpus sweep and ranked top-failure language features; see the [results](CORPUS_SWEEP.md). |
| **Post-MANAGE-WB P3** | Complete (`v0.3.0`) | Milestone 7 | [#21](https://github.com/star-boy-95/opengams/issues/21) | `MINLP` and `MIQCP`, asynchronous solves with `solveLink` and handles, GAMS Connect agents for CSV, GDX, raw Excel cells and transformations, and checked options and model attributes. |
| **Public Launch Wave** | Complete (`v0.4.0`) | — | [#44](https://github.com/star-boy-95/opengams/issues/44)–[#55](https://github.com/star-boy-95/opengams/issues/55) | Smooth math & special-function AD, `$onPut`/`$onEnd`/`i<`/`:`/`option a < b`, SCIP & Clarabel adapters with exact QCP dual-bound verification, expanded Excel formula evaluator, CLI `-V`/`-q`, Studio WAI-ARIA a11y, worked zero-dep tutorials, automated CGE multi-solver benchmarks, and PyPI Trusted Publishing readiness (`#52` pending public flip). |

Also in `v0.2.0`: redeclaring an equation no longer drops its definition ([#30](https://github.com/star-boy-95/opengams/issues/30)), found while reviewing M6.

Also in `v0.3.0`: violations hidden by huge constants ([#34](https://github.com/star-boy-95/opengams/issues/34)), data merged at run time ([#37](https://github.com/star-boy-95/opengams/issues/37)), and checks in rational arithmetic of what `LP` and `MIP` solvers claim ([#40](https://github.com/star-boy-95/opengams/issues/40)), found while reviewing P3.

### Reference Macro Targets (Ghana, GTAP 9 Baseline)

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

**Time of `run.gms`** on the M4 laptop, against the 10 minutes of M6: 149 s in a quiet moment, 178 s beside other work.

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

---

## 5. Known Traps, Security & Data-Handling Rules

1. **No GTAP / proprietary fixture data in git**: `fixtures/qcp.gms`, `fixtures/cns.gms`, `reference/*` (CSV, XLSX and GDX files), and MANAGE-WB `dat/*.gdx` are **never committed** to this repository. Integration tests read `OPENGAMS_MANAGE_KIT_DIR` and `OPENGAMS_MANAGE_WB_DIR` and skip cleanly when unset; CI tests use synthetic models.
2. **Independent clean-room implementation**: Use public GAMS documentation and open-source `GAMS-dev/gdx` only. Never copy or decompile proprietary GAMS files.
3. **Never tune tolerances or reference values to force a pass**: If a target appears inconsistent, stop, report evidence, and consult the owner.
4. **Known MANAGE-WB behavioral invariants**:
   - `$` on `EPS` is `True`; sum of `EPS`-only terms stays `EPS`; division by `EPS` errors.
   - Excel labels trimmed; blank/zero parameter cells dropped; textless set elements kept; `rdim`/`cdim` defaults respected; old cells cleared downward & rightward on write; formula cached values preserved.
   - `m_ghgInv` is infeasible for Ghana in the reference run and the model continues — preserve exact behavior.
   - `solvestat`, `modelstat`, and `walras` control retry loops in `run.gms` — exact GAMS status codes are mandatory.
   - Hard-coded `conopt4` maps to `ipopt` with an explicit log notice.
5. **PR & Audit Discipline**: Branch from `main`, use Conventional Commits, keep all existing tests green, update [`docs/FEATURE_SUPPORT.md`](FEATURE_SUPPORT.md) with every PR, and open focused PRs for maintainer review (never self-merge).
