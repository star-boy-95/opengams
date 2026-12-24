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
| `$set`, `$setlocal`, `$setglobal`, `$drop`, `$droplocal`, `$dropglobal`, `%name%` (local → scoped → global, single pass) | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$eval`, `$evallocal`, `$evalglobal`, `$setenv`, `$dropenv`, `$macro` (arguments, continuation, `&`/`&&`, nesting) | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| Compile-time variables: `%system.{fn,fp,fe,ifile,incname,incline,line,dirsep,filesys,gamsrelease}%`, `%gams.{scrdir,wdir,optdir}%`, `%sysenv.NAME%`, `--gams-arg` options and double-dash parameters | Supported | `tests/test_m2_preprocessor.py` (other `%system.*%`/`%gams.*%` names raise an error) | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$$` and indented `$` directives; original file, line and include chain in lexer, parser and runtime errors | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$if`, `$ifi`, `$ife`, `$ifthen*`, `$elseif*`, `$else`, `$endif` (+ `.tag`) | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| Conditions `not`, `exist`, `dexist`, `set`, `setlocal`, `setglobal`, `setenv`, `defined`, `declared`, `errorfree`, `errorlevel`, `uelexist`, `*type`, string and numeric comparison | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| `$include`, `$batinclude`, `$libinclude` (`%1`, `%2`, …, `%*`), `$onrecurse` | Supported | `tests/test_m2_preprocessor.py`, `tests/test_audit_regressions.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onecho[S\|V]`/`$offecho` (`>`, `>>`, `.tag`; only below the working or scratch directory) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$abort`, `$exit`, `$goto`/`$label`, `$log`, `$hidden`, `$eolcom`, `$inlinecom` | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| Switches `$onglobal`, `$onmulti`, `$onmultir`, `$ondotl`, `$oninline`, `$oneolcom`, `$onmacro`, `$onrecurse`, `$oncheckerrorlevel` and their `$off` forms | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| Other documented `$on`/`$off` switches | Partly Supported | `tests/test_m2_preprocessor.py` (all recorded per line; `$onundf`, `$oneps`, `$ondelim`, `$onend`, `$onembedded`, `$onuni`, `$onwarning`, `$ondotscale`, `$onepstozero` are refused when the model is run; the rest, including `$offempty`, have no effect) | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `$call`, `$call.checkerrorlevel` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onembeddedcode`/`$offembeddedcode` (opt-in `--allow-exec`) | Partly Supported | `tests/test_m2_preprocessor.py` (preprocessed and recorded; running it raises an error) | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `$gdxin`, `$gdxout`, `$load*`, `$unload` (incl. `a<b.dim1`) | Partly Supported | `tests/test_m2_preprocessor.py` (preprocessed and recorded; running it raises an error) | [#12](https://github.com/star-boy-95/opengams/issues/12) |

**Preprocessor notes.** Where the GAMS documentation leaves room, or OpenGAMS differs on purpose:
- An indented single `$name` is a directive only when `name` is a known directive that is not followed by `(`. Anything else stays code, such as a line starting with `$ flag(i)`.
- `defined` is true for symbols with a data statement, a `$load` or an assignment.
- `%system.fn%`, `fp` and `fe` describe the main input file; `%system.incname%` and `incline` the current one. `%system.gamsrelease%` is `55.2`.
- `%sysenv.NAME%` is case-sensitive outside Windows.
- `$setenv` changes `%sysenv.NAME%` and the environment of `$call` commands, not the calling process.
- The 255-character limit on compile-time variables is not enforced; a line may grow to 80,000 characters.
- Data redefined without `$onmulti` is accepted, although GAMS reports an error. Under `$onmulti` or `$onmultir`, data for a symbol that a statement has already changed is refused, because GAMS would apply them first.
- Conditions that depend on a GDX load or embedded code that has not run count as false and are listed in `PreprocessedSource.assumptions`. Such a source can be preprocessed but not run.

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
