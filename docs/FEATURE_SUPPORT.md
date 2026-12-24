# OpenGAMS Feature Support Matrix

This table tracks every GAMS language feature, preprocessor directive, data format, and solver capability targeted by the [OpenGAMS Central Roadmap](ROADMAP.md) (Master Issue [#22](https://github.com/star-boy-95/opengams/issues/22)).

**Status Legend:**
- **Supported**: Implemented and verified by automated tests.
- **Partly Supported**: Subset implemented; unsupported forms raise explicit errors.
- **Not Supported**: Raises explicit error (never silently ignored); scheduled in linked issue.

---

## 1. Preprocessor Directives & Compile-Time Variables

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `$title`, `$stitle`, `$ontext`/`$offtext`, `$eolcom` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `$set`, `$setglobal`, `$setlocal`, `%macro%` | Partly Supported | `tests/test_opengams.py` (flat scope; needs scoped frames + `$dropglobal`) | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$eval`, `$evalglobal`, `$setenv`, `$macro` | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| Compile-time vars (`%system.*%`, `%gams.*%`, `%sysenv.*%`) | Not Supported | Planned in M2 | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| Indented `$` / `$$` directives & `SourceMap` file/line errors | Partly Supported | Indented `$` supported; `$$` & include `SourceMap` planned | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$if`, `$ifi`, `$ife`, `$ifthen*`, `$elseif*`, `$else`, `$endif` (+ `.tag`) | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| Condition predicates (`not`, `exist`, `dexist`, `set`, `setglobal`, `defined`, `errorfree`) | Not Supported | Planned in M2 | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| `$include` | Supported | `tests/test_audit_regressions.py` (cycle & sandbox checks) | — |
| `$batinclude` (`%1`, `%2`, ...) & `$libinclude` | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onecho` / `$offecho` | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| Mode toggles (`$onempty`/`$offempty`, `$onlisting`, `$onsymlist`) | Partly Supported | Accepted as no-ops; `$onmulti`, `$onglobal`, `$ondotl` planned | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$abort`, `$exit` | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$call`, `$onembeddedcode`/`$offembeddedcode` (opt-in `--allow-exec`) | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#11](https://github.com/star-boy-95/opengams/issues/11), [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `$gdxin`, `$gdxout`, `$load`, `$loaddc`, `$unload` (incl. `a<b.dim1`) | Not Supported | Explicit `LexError` (`tests/test_reaudit_fixes.py`) | [#12](https://github.com/star-boy-95/opengams/issues/12) |

---

## 2. GAMS Statements & Control Flow

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `Sets`, `Alias`, `Scalars`, `Parameters`, `Table` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| `Variables` (`Free`, `Positive`, `Negative`, `Binary`, `Integer`), inline `/ ... /` bounds | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `Equations` (`=e=`, `=l=`, `=g=`, `=n=`), `Model` (`/ all - eq /`), `Solve` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `Loop`, `If`/`ElseIf`/`Else`, `While`, `For`, `Abort`, `Display` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| `Option` (`optcr`, `optca`, `reslim`, `iterlim`, `clear`, `kill`, solver selection) | Partly Supported | `tests/test_reaudit_fixes.py`, `tests/test_m1_nonlinear.py` (`conopt4` → `ipopt` notice); wider options planned | [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `Singleton Set`, `Acronyms` | Not Supported | Planned in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `Put` files & `put_utility` (`shell` opt-in `--allow-exec`) | Not Supported | Planned in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `Execute` (opt-in `--allow-exec`, built-in `gdxxrw` hook) | Not Supported | Planned in M3/M4 | [#13](https://github.com/star-boy-95/opengams/issues/13), [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `execute_load`, `execute_unload` | Partly Supported | OGDX JSON supported (`tests/test_opengams.py`); binary `.gdx` & `execute_loaddc` in M3 | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Large scalar `.gms` models (>2,000 terms, ~10k equations) | Supported | `tests/test_m1_nonlinear.py` | [#6](https://github.com/star-boy-95/opengams/issues/6) |

---

## 3. Built-in Functions & Semantics

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `sum`, `min`, `max`, `abs`, `sign`, `mod`, `round`, `floor`, `ceil`, `trunc`, `sqr`, `sqrt`, `exp`, `log`, `log10`, `log2`, `power`, trig | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `ord`, `card`, `sameas`, `diag`, `ifthen` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| `ncpvupow`, `ncpvusin`, `sigmoid` (numeric + AD 1st/2nd derivatives) | Supported | `tests/test_m1_nonlinear.py` (smoothing parameter must be constant in equations) | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `prod`, `smin`, `smax`, `mapval`, `uniform`, `timeElapsed`, `execError` | Not Supported | Planned in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Exact `EPS` semantics (`$` truthiness, `EPS`-only sum stays `EPS`, `/ EPS` errors) | Partly Supported | Basic `eps_keys` tracking (`tests/test_reaudit_fixes.py`); full propagation in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |

---

## 4. Symbol & Model Attributes

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| Variable/equation `.l`, `.lo`, `.up`, `.fx`, `.m` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| Variable/equation `.scale` | Not Supported | Planned in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Set `.tl`, `.te`, `.val`, `.pos` | Not Supported | Planned in M4 | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Load domain projections `.dim1`–`.dim7` | Not Supported | Planned in M3 | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Model options `optcr`, `optca`, `reslim`, `iterlim`, `nodlim`, `holdfixed`, `solprint`, `limrow`, `limcol` | Supported | `tests/test_reaudit_fixes.py` | — |
| Model attrs `solvestat`, `modelstat`, `numequ`, `numvar`, `domlim`, `resusd`, `iterusd` | Supported | `tests/test_m1_nonlinear.py` | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| Model attrs `numinfes`, `suminfes`, `optfile`, `solvelink`, `savepoint`, `resgen` | Not Supported | Planned in M4 (`solvelink` modes in Post-P3) | [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21) |

---

## 5. Model Types, AD & Solver Backends

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `LP`, `RMIP` (`simplex`, `highs`, `scipy`, `glpk`) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| `MIP` (`bnb`, `highs`, `scipy`, `glpk`) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| `NLP`, `QCP`, `DNLP` via built-in `auglag` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` (small/medium problems) | — |
| `NLP`, `QCP`, `DNLP`, `CNS` via optional `IPOPT` (`cyipopt`) + exact sparse Jacobian & Hessian | Supported | `tests/test_m1_nonlinear.py` | [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| `CNS` (Constrained Nonlinear Systems) | Supported | `tests/test_m1_nonlinear.py` (solving requires `ipopt`) | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `MCP` (Mixed Complementarity Problems) | Not Supported | Post-MANAGE-WB Phase 1 | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `MINLP` (Mixed-Integer Nonlinear Programs) | Not Supported | Post-MANAGE-WB Phase 3 | [#21](https://github.com/star-boy-95/opengams/issues/21) |

---

## 6. Data Exchange, Excel, Embedded Python & Interfaces

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| OGDX (`.ogdx.json`), CSV, CPLEX `.lp`, `.mps`, `.lst` listing | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| Binary `.gdx` (`GAMS-dev/gdx`) read & write | Not Supported | Planned in M3 | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Built-in `gdxxrw` Excel (`.xlsx` via `openpyxl`) | Not Supported | Planned in M3 | [#13](https://github.com/star-boy-95/opengams/issues/13) |
| Embedded Python (`gams.get`, `gams.set`, `gams.db`, `gams.ws`, `gams.wdir`, `gams.printLog`) | Not Supported | Planned in M3 (opt-in `--allow-exec`) | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| GAMS Connect ETL pipeline | Not Supported | Post-MANAGE-WB Phase 3 | [#21](https://github.com/star-boy-95/opengams/issues/21) |
| Python Modeling API (`opengams.api`), CLI, Local Studio & MIRO | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
