# OpenGAMS Feature Support Matrix

This table tracks every GAMS language feature, preprocessor directive, data format, and solver capability targeted by the [OpenGAMS Central Roadmap](ROADMAP.md) (Master Issue [#22](https://github.com/star-boy-95/opengams/issues/22)).

**Release status:** `v0.2.0` completes milestones M1–M6. Post-MANAGE-WB P1 ([#19](https://github.com/star-boy-95/opengams/issues/19)) and P2 ([#20](https://github.com/star-boy-95/opengams/issues/20), see the [corpus sweep](CORPUS_SWEEP.md)) are complete and not released yet. Upcoming: P3 ([#21](https://github.com/star-boy-95/opengams/issues/21)).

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
| Compile-time variables: `%system.{fn,fp,fe,ifile,incname,incline,line,dirsep,filesys,gamsrelease,nullfile}%`, `%modelStat.x%`, `%solveStat.x%`, `%solPrint.x%`, `%solveLink.x%`, `%gams.{scrdir,wdir,optdir}%`, `%sysenv.NAME%`, `--gams-arg` options and double-dash parameters | Supported | `tests/test_m2_preprocessor.py` (other `%system.*%`/`%gams.*%` names raise an error) | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$$` and indented `$` directives; original file, line and include chain in lexer, parser and runtime errors | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$if`, `$ifi`, `$ife`, `$ifthen*`, `$elseif*`, `$else`, `$endif` (+ `.tag`) | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| Conditions `not`, `exist`, `dexist`, `set`, `setlocal`, `setglobal`, `setenv`, `defined`, `declared`, `errorfree`, `errorlevel`, `uelexist`, `dimension`, `gamsversion`, `*type`, string and numeric comparison; `$ifE` takes the same conditions | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| `$include`, `$batinclude`, `$libinclude` (`%1`, `%2`, …, `%*`), `$onrecurse` | Supported | `tests/test_m2_preprocessor.py`, `tests/test_audit_regressions.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onecho[S\|V]`/`$offecho` (`>`, `>>`, `.tag`; only below the working or scratch directory) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$abort`, `$exit`, `$goto`/`$label`, `$log`, `$hidden`, `$eolcom`, `$inlinecom` | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| Switches `$onglobal`, `$onmulti`, `$onmultir`, `$ondotl`, `$oninline`, `$oneolcom`, `$onmacro`, `$onrecurse`, `$oncheckerrorlevel` and their `$off` forms | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$setArgs`, `$shift`, `$comment`, `$echo`, `$echoN`, `$stop`, `$error`; listing directives without effect (`$double`, `$eject`, `$lines`, `$remark`, `$show`, `$single`, `$stars`, `$onMargin`, `$maxGoTo`) | Supported | `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `$onDelim`: comma or TAB delimited tables, also with several row and column labels, and lists of sets and parameters; `$onEps`: zeros in data and in `$load` become `EPS`, except for scalars; `$onEmpty` | Supported | `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| Other documented `$on`/`$off` switches | Partly Supported | `tests/test_m2_preprocessor.py`, `tests/test_m4_semantics.py` (all recorded per line; `$onundf` and `$onstrictsingleton` take effect; `$onend`, `$onembedded`, `$onuni`, `$onwarning`, `$ondotscale`, `$onepstozero` are refused when the model is run; the rest, including `$offempty`, have no effect) | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `$call`, `$call.checkerrorlevel` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onembeddedcode[S\|V]`/`$offembeddedcode` for Python (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m3_integration.py`, `tests/test_m3_embedded.py` | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `$onembeddedcode Connect:` (opt-in `--allow-exec`, never in Studio) | Partly Supported | `tests/test_p1_manage_workflows.py`, see [GAMS Connect](#gams-connect) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `$funcLibIn` and `Function` declarations | Partly Supported | `tests/test_p1_manage_workflows.py` (`pdfNormal`, `cdfNormal` and `icdfNormal` of `stodclib`, not in equations; other libraries and functions raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `$gdxin`, `$gdxout`, `$load`, `$loaddc`, `$loadr`, `$loadm`, `$loaddcr`, `$loaddcm`, `$unload`: renaming (`a=b`), projection (`a<b.dim1`, `a<b`, `a<=b`), fields (`p=x.l`), all labels (`a=*`) | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |

**Preprocessor notes.** Where the GAMS documentation leaves room, or OpenGAMS differs on purpose:
- An indented single `$name` is a directive only when `name` is a known directive that is not followed by `(`. Anything else stays code, such as a line starting with `$ flag(i)`.
- `defined` is true for symbols with a data statement, a `$load` or an assignment.
- `%system.fn%`, `fp` and `fe` describe the main input file; `%system.incname%` and `incline` the current one. `%system.gamsrelease%` is `55.2`.
- `%sysenv.NAME%` prefers the exact case. Without an exact match it ignores case, as Windows does; the variable set last wins.
- On case-sensitive file systems, `$include`, `$if exist`, GDX and Excel file names and existing paths in `$call`/`execute` commands also match when only the case differs. An exact match wins, and several inexact matches count as none.
- In a command, `gams model.gms …` and `%GAMSEXE%` run OpenGAMS; see [Programs that OpenGAMS replaces](#programs-that-opengams-replaces). `%gamsexe%` is `gams` with `--allow-exec`, unless the model sets it.
- A macro replaces its parameters in quoted text too, and drops every `&`, as GAMS 55.2 does.
- `$setenv` changes `%sysenv.NAME%` and the environment of `$call` commands, not the calling process.
- The 255-character limit on compile-time variables is not enforced; a line may grow to 80,000 characters.
- Data redefined without `$onmulti` is accepted, although GAMS reports an error. Under `$onmulti` or `$onmultir`, data for a symbol that a statement has already changed is refused, because GAMS would apply them first.
- GDX loads and embedded code run while preprocessing, so later directives see their results. In a dry run they are only listed; conditions that depend on them count as false and are listed in `PreprocessedSource.assumptions`.
- `$load` and embedded code leave out records outside the declared domain and log how many; `$loaddc` and `$offfiltered` make them an error. A symbol that already has data needs `$onmulti[r]`, `$loadm` or `$loadr`.
- Execution statements see loaded data even when they come before the `$load`, as in GAMS.

---

## 2. GAMS Statements & Control Flow

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `Sets`, `Alias`, `Scalars`, `Parameters`, `Table` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| Labels and data: ranges (`1 * 10`, `a1b*a9b`, `2010*2000`), tuples (`(a,b).(c,d)`, `a .b`), text with apostrophes and any other character, data for a symbol whose domain was declared before or not at all | Supported | `tests/test_p2_corpus_coverage.py`. The matching operator `:` and implicit sets `i<` raise an error | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `Variables` (`Free`, `Positive`, `NonNegative`, `Negative`, `Binary`, `Integer`; `NonPositive` as an extension), inline `/ ... /` bounds. `SOS1`, `SOS2`, `SemiCont`, `SemiInt` raise an error | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `Equations` (`=e=`, `=l=`, `=g=`, `=n=`), `Model` (`/ all - eq /`), `Solve` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `all` in a model list stands for the equations declared before the `Model` statement; one that is never defined is left out with a notice. A list set by a later `Model` under `$onMultiR` is read again | Supported | `tests/test_p2_corpus_coverage.py` | [#32](https://github.com/star-boy-95/opengams/issues/32) |
| Lags and leads in the head of an equation (`kk(t+1)..`): a row for every element that exists. Rows such as `x =l= inf`, which always hold, are not binding | Supported | `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| Redeclaring an equation keeps its definition, attributes and type; another dimension or other domain sets are an error, and so is a second definition without `$onMultiR`. The same holds for the list of a model; one name cannot be declared as two kinds of symbols | Supported | `tests/test_equation_redeclaration.py` | [#30](https://github.com/star-boy-95/opengams/issues/30) |
| `Loop`, `If`/`ElseIf`/`Else`, `While`, `For`, `Repeat`/`Until`, `Break [n]`, `Continue`, `Abort[$cond]` with text and symbols, `Display[$cond]` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_m4_statements.py`, `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Set filters as indices in targets, sums, loops and equation heads (`x(sub(i),t)`, `sum((map(i,j),k), ..)`, `e(ts(t)).. `), nested or with literals; `sameas` as a domain; brackets `[]` and `{}` | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py`, `tests/test_m4_sparse.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Parameters, variables and equations declared without domain (the first use supplies it, also one in an equation not solved yet); models built from other models (`/ base - eq + eq2 /`) | Supported | `tests/test_m4_semantics.py`, `tests/test_m6_scenarios.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `Option` (`optcr`, `optca`, `reslim`, `iterlim`, `clear`, `kill` of symbols and of `x.lo` etc., `seed`, `strictSingleton`, solver selection by type or `solver`) | Partly Supported | `tests/test_reaudit_fixes.py`, `tests/test_m1_nonlinear.py`, `tests/test_m4_semantics.py` (`conopt*`, `knitro`, `minos`, `snopt` → `ipopt`, and `cplex`, `gurobi`, `xpress`, `baron`, `dicopt` and the like → the default solver, with a notice), `tests/test_p2_corpus_coverage.py`, `tests/test_minlp.py`; options that only affect the listing, memory or numerical derivatives of GAMS are accepted without effect; others raise an error | [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `Singleton Set` (used without control, cleared by assignment), `Acronyms`, `Alias(x,*)` | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `File`, `put`, `puttl`, `puthd`, `putpage`, `putclose` with cursor control, formats and file attributes; `put_utility` `log`, `msg`, `msglog`, `ren`, `inc`, `gdxin`, `gdxout`, and `exec`, `exec.async`, `shell` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py` (see the notes below) | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `execute 'command'`, `execute.checkErrorLevel`, `execute.async`, `errorLevel` (opt-in `--allow-exec`, never in Studio); `jobHandle`, `jobStatus`, `jobKill`, `jobTerminate`, `sleep` | Supported | `tests/test_m3_integration.py`, `tests/test_p1_manage_workflows.py` | [#13](https://github.com/star-boy-95/opengams/issues/13), [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `execute_load`, `execute_loaddc`, `execute_unload` (renaming, projection, fields, `$` condition) for `.gdx` and `.ogdx.json` | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| `execute_loadpoint` (levels and marginals are merged, bounds stay), and `execute_load`, `execute_loadpoint`, `execute_unload` without a file after `put_utility` `gdxin`/`gdxout` | Supported | `tests/test_p1_manage_workflows.py` | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `embeddedCode Python:` … `endEmbeddedCode`, `pauseEmbeddedCode`, `continueEmbeddedCode` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m3_integration.py` | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| Large scalar `.gms` models (>2,000 terms, ~10k equations) | Supported | `tests/test_m1_nonlinear.py` | [#6](https://github.com/star-boy-95/opengams/issues/6) |
| Sparse execution: `$` conditions, set filters and zero factors drive assignments, sums, loops and equation generation through hash indexes | Supported | `tests/test_m4_sparse.py` (compared with a brute-force oracle) | [#16](https://github.com/star-boy-95/opengams/issues/16) |

**Execution notes.**
- Elements are visited and added in the order of the program's labels, as in GAMS, which decides the last digit of a sum and so comparisons such as `sum(..) ne 1`. Comparisons are exact. `ord` and lags are refused on a set whose data come in another order.
- Undefined operations (`x/0`, `x/EPS`, `0*INF`, a negative base in `**`) and an overflow of finite numbers stop the run with an `EvaluationError`; GAMS would continue with `UNDF` and count an execution error. In equations, `x**n` with a constant integer `n` still accepts a negative `x`.
- With `holdfixed`, fixed variables become constants and rows left without variables are checked and dropped. Variables whose coefficients all vanish are not part of a model.
- A solve that fails does not stop the program: `solvestat`, `modelstat` and `numinfes` tell it what happened, as MANAGE-WB's retry loop and `m_ghgInv` need (`tests/test_m5_baseline.py`).
- After a solve, `.l` and `.m` hold the solver's last point even if it is infeasible. `numinfes` and `suminfes` are `NA` when the solver returns no point.
- `uniform` and `normal` are reproducible (`option seed`), but do not give the numbers GAMS gives.
- Without `--allow-exec`, put files must lie below the working or the scratch directory. Check runs and Studio write none. A put line longer than `.pw` is an error. `.tf` 4–6 and `.nr` 4 raise an error.
- A put line loses the blanks at its end, unless `.pc` is 7.
- An unquoted file name in a `File` statement may contain `\` if blanks set it off, as in `File f / %scrdir%\a.gms /`.
- When the file of `put_utility 'gdxin'` does not exist, a load counts an execution error and the program goes on, so that it can ask `execError` which of its runs failed. If `execError` is not reset, the next solve or the end of the program raises an error.
- Acronym values in GDX files are matched by name, since every program numbers its acronyms itself. Loading one that the program does not declare raises an error.

---

## 3. Built-in Functions & Semantics

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `sum`, `min`, `max`, `abs`, `sign`, `mod`, `round`, `floor`, `ceil`, `trunc`, `sqr`, `sqrt`, `exp`, `log`, `log10`, `log2`, `power`, trig | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `ord`, `card`, `sameas`, `diag`, `ifthen` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| `ncpvupow`, `ncpvusin`, `sigmoid` (numeric + AD 1st/2nd derivatives) | Supported | `tests/test_m1_nonlinear.py` (smoothing parameter must be constant in equations) | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `signpower`, `entropy`, `centropy`, `sinh`, `cosh`, `tanh`, `errorf`, `poly`, `div`, `div0` (numeric + AD 1st/2nd derivatives + interval checks) | Supported | `tests/test_p2_corpus_coverage.py`. The exponent of `signpower` must be a positive constant | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `arctan2`, `gamma`, `loggamma`, `binomial` (numeric + interval checks) | Partly Supported | `tests/test_p2_corpus_coverage.py`. Of constants only; a variable in them raises an error | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `prod`, `smin`, `smax`, `mapval`, `uniform`, `uniformInt`, `normal`, `timeElapsed`, `execError`, `errorLevel`, `heapSize`, `centropy`, `edist`, `errorf`, `frac`, `fact`, `bool_*`, `rel_*`, `imp`, `eqv` | Supported | `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Extended range arithmetic for `EPS`, `NA`, `UNDF`, `+INF`, `-INF` as in the GAMS tables: `$` on `EPS` is true, a sum of only `EPS` stays `EPS`, `/ EPS` errors. A number times `EPS`, and `EPS` divided by a number, is `EPS`: GAMS 55.2 computes this, although its documentation says 0 | Supported | `tests/test_m4_semantics.py`, `tests/test_m4_sparse.py`. Skipping zero factors never hides `0 * INF`, `0 * NA`, `0 * UNDF`, a division by zero, a lag that is no integer or a failing `.val`, in statements and in equations. The conditions of an indexed operation apply in order, nested `$` from the outside in and `and` from left to right: one is not evaluated where an earlier one already excludes the tuple, so an error there goes unnoticed | [#15](https://github.com/star-boy-95/opengams/issues/15) |

---

## 4. Symbol & Model Attributes

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| Variable/equation `.l`, `.lo`, `.up`, `.fx`, `.m` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| Variable/equation `.scale`, variable `.range` | Supported | `tests/test_m3_integration.py`, `tests/test_m4_semantics.py`. `.scale` can be read, assigned, killed and exchanged by GDX (not OGDX JSON). With `scaleOpt` set it is not passed to the solvers, which scale the model themselves; a notice says so | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Set `.tl`, `.te`, `.val`, `.pos`, `.ord`, `.off`, `.len`, `.first`, `.last`, `.rev`; `x.ts` | Supported | `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Load domain projections `.dim1`–`.dim20` | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Model options `optcr`, `optca`, `reslim`, `iterlim`, `nodlim`, `holdfixed`, `solprint`, `limrow`, `limcol` | Supported | `tests/test_reaudit_fixes.py` | — |
| Model attrs `solvestat`, `modelstat`, `numequ`, `numvar`, `domlim`, `resusd`, `resgen`, `iterusd`, `numinfes`, `suminfes` (results can be overwritten) | Supported | `tests/test_m1_nonlinear.py`, `tests/test_m4_semantics.py` | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| Model attrs `optfile`, `solvelink`, `savepoint` | Partly Supported | `tests/test_m4_semantics.py`: stored and readable. Solver option files are not read and savepoint files are not written (both logged), and every solve runs in the same process | [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21) |

---

## 5. Model Types, AD & Solver Backends

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `LP`, `RMIP` (`simplex`, `highs`, `scipy`, `glpk`) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| `MIP` (`bnb`, `highs`, `scipy`, `glpk`) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| `NLP`, `QCP`, `DNLP` via built-in `auglag` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` (small/medium problems) | — |
| `NLP`, `QCP`, `DNLP`, `CNS` via optional `IPOPT` (`cyipopt`) + exact sparse Jacobian & Hessian | Supported | `tests/test_m1_nonlinear.py` | [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| `RMINLP`, `RMIQCP`: solved like `NLP` and `QCP`, with binary and integer variables continuous within their bounds | Supported | `tests/test_minlp.py`, `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `CNS` (Constrained Nonlinear Systems) via `ipopt`, or without it via built-in `mcp` up to 500 equations | Supported | `tests/test_m1_nonlinear.py`, `tests/test_p2_corpus_coverage.py` | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `MCP` (Mixed Complementarity Problems) via built-in `mcp` or optional `IPOPT`; see [MCP rules](#mcp-rules) | Supported | `tests/test_mcp.py` | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `MINLP`, `MIQCP` via built-in branch and bound `minlp` (relaxations by `ipopt` if installed, else `auglag`); linear ones as `MIP`; see [MINLP results](#minlp-results) | Supported | `tests/test_minlp.py` (small/medium problems) | [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `MINLP`, `MIQCP` via an optional `bonmin` executable | Partly Supported | `tests/test_minlp.py`, with a stand-in for the executable: not run against Bonmin itself, for which Debian and Ubuntu have no package | [#21](https://github.com/star-boy-95/opengams/issues/21) |

### MINLP results

| Model status | When |
|---|---|
| 1 Optimal | Proven for all integer values: linear bounds of the equations as written leave no gap above 1e-6 of the objective's size, not counting its constant. Usual for convex models (convex quadratic forms, `exp`, `-log`, `-sqrt`, powers, `max`, and sums of them), products with a binary, and models without continuous variables |
| 8 Integer Solution | Feasible, with a larger gap, which the message gives: nonconvex models, convex ones whose convexity is not recognized (such as `sqrt(sqr(x) + sqr(y))` or `sqr(x)/y`), a larger `optcr`, or a limit (solver status 2 or 3) |
| 2 Locally Optimal | The same for a model without binary or integer variables |
| 10 Integer Infeasible | Proven, as for 1 |
| 5 or 7 | The local solver found no feasible point, but that there is none is not proven |
| 14 No Solution | A limit was reached before a feasible point was found |

A solution has exactly integral values, and all equations as written hold to 1e-6 (for large rows, 1e-9 of the variables that can still move). Finite bounds on the variables make proofs possible and faster. For nonconvex models a start value (`.l`) matters. `bonmin` results are verified the same way, but always have status 8.

`option minlp = ` or `miqcp`, `rminlp`, `rmiqcp` with `bonmin` (if not installed), `dicopt`, `sbb`, `baron`, `scip`, `shot`, `knitro`, `antigone`, `alphaecp`, `couenne`, `lindo`, `xpress`, `cplex`, `gurobi` and the like uses the default solver, with a notice.

### MCP rules

With `F = lhs - rhs`, a row matched with a variable `x` in `[lo, up]` holds if `F = 0`, or `F > 0` and `x = lo`, or `F < 0` and `x = up`. This is the [definition of GAMS](https://www.gams.com/latest/docs/UG_ModelSolve.html): the sense of the equation (`=e=`, `=g=`, `=l=`, `=n=`) does not change `F`. It must only agree with the bounds:

| Bounds of the variable | `=n=` | `=e=` | `=g=` | `=l=` |
|---|---|---|---|---|
| lower only | yes | yes, may be redefined | yes | error |
| upper only | yes | yes, may be redefined | error | yes |
| none | yes | yes | yes | yes |
| both, or fixed | yes | yes, may be redefined | yes, may be redefined | yes, may be redefined |

- A row is *redefined* if the solution satisfies the complementarity but not the equation as written; `m.numredef` counts these rows.
- `supply.. 10 =l= price;` with a nonnegative `price` needs the flipped equation, `Model m / -supply.price /`.
- `- eq` removes an equation, matched or not. `-eq.var` never does: it adds the flipped equation, and is an error if the list already contains `eq`. Write `/ m1 - eq, -eq.var /` to flip an equation of `m1`.
- `e.x` matches `e(k)` with `x(k)`. Several equations may share a variable (`e.x, f.x`) if no column gets two rows. A matched row whose column does not exist is an error, also if the variable appears in no equation of the model.
- Fixing a variable obviates its row. With `m.holdfixed = 1` both leave the model.
- What is not matched must be `=e=` rows and as many free variables. Bounded variables must be matched or fixed.
- After the solve, `x.m` is `F` of the row of `x`, and `e.m` the level of the variable of `e`. The model status is `1 Optimal`; without a solution it is `5 Locally Infeasible` (not a proof) or, after a limit, `6 Intermediate Infeasible`.
- A solution is certified on the unscaled model. Variables are within their bounds exactly. A row counts as zero below 1e-6, and only if a move of 1e-6 (or 1/1000 of the interval, if that is less) in a variable that can move makes up for it. The rows are evaluated as written, in interval arithmetic with up to 128 digits, so rounding excuses nothing.
- If the interval does not settle whether a row holds, the status is `7 Intermediate Nonoptimal`: neither optimal nor infeasible. That happens if
  - values are large: a float of 1e11 has steps of 1.5e-5, more than the tolerance;
  - terms cancel in more than 128 digits, or `sin`, `cos`, `tan` and their inverses, or `errorf`, which are only known as floats, have large factors;
  - `round`, `floor`, `mod`, a comparison or a `$` condition comes out differently with floats and exactly, as `round((1e16 + 1) - 1e16)`.
- If the coefficients of a variable cancel, so that no solver sees it in a row, the check covers every value within its bounds. `((1e16 + 1) - 1e16)*(x - y) =e= 0` with free `x` and `y` is therefore undecided, and infeasible if the bounds keep `x` and `y` apart.
- Conditions on the equation itself choose which rows exist. They are evaluated with floats, as in GAMS.
- Not supported: `(e1,e2):(x1,x2)`; `mcprholdfx` prints no list.

---

## 6. Data Exchange, Excel, Embedded Python & Interfaces

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| OGDX (`.ogdx.json`), CSV, CPLEX `.lp`, `.mps`, `.lst` listing | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py` | — |
| Binary `.gdx` version 7, read (compressed or not) & write, pure Python | Supported | `tests/test_m3_binary_gdx.py` (other GDX versions raise an error), `tests/test_m6_scenarios.py` (acronym values) | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Built-in `gdxxrw` for `.xlsx` in `$call` and `execute` (optional `openpyxl`, `pip install opengams[excel]`) | Supported | `tests/test_m3_excel.py`, `tests/test_m3_integration.py` (see the notes below) | [#13](https://github.com/star-boy-95/opengams/issues/13) |
| Excel formulas saved without a result (as `openpyxl` and GAMS Connect write them): `+ - * / &`, comparisons, references across sheets, `IF`, `HLOOKUP` (exact match), `MAX`, `SUBSTITUTE`, `ADDRESS`, `COLUMN` | Partly Supported | `tests/test_m3_excel.py`. Computed when read. A formula outside this list, and any that depends on it, reads as blank with a warning; stored results are used as they are | [#17](https://github.com/star-boy-95/opengams/issues/17) |
| Embedded Python API (`gams.get`, `gams.set`, `gams.db`, `gams.ws.add_database_from_gdx`, `gams.wdir`, `gams.printLog`, `os.environ`) | Supported | `tests/test_m3_embedded.py` (label numbers, new control-API symbols and `gams*` imports other than the two below raise an error) | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `gams.transfer` in embedded Python: `Container` (`read`, `write`, `addSet`, `addParameter`, `addAlias`), `Set`, `Parameter`, `Alias`, `SpecialValues`. Records are lists, tuples, dicts or DataFrames; pandas is optional | Partly Supported | `tests/test_p1_manage_workflows.py` (variables, equations, domain forwarding and everything else raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| GAMS Connect: `PandasExcelReader`, `GAMSWriter`, `GAMSReader`, `ExcelWriter`, `PandasExcelWriter` | Partly Supported | `tests/test_p1_manage_workflows.py`, see [GAMS Connect](#gams-connect) (other agents and options raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| Latin hypercube samples from input files of Sandia's LHS, in place of `lhs.exe` | Supported | `tests/test_p1_manage_workflows.py`, see [Programs that OpenGAMS replaces](#programs-that-opengams-replaces) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| Python Modeling API (`opengams.api`), CLI, Local Studio & MIRO | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |

### GAMS Connect

Embedded `Connect:` blocks at compile time and at execution time, and `ConnectDatabase` in embedded Python (`gams.connect`, `gams_connect.connectdatabase`). Written from the public documentation; no pandas or PyYAML.

| Agent | Options |
|---|---|
| `PandasExcelReader` | `file`, `symbols`: `name`, `range`, `rowDimension`, `columnDimension`, `type`, `valueSubstitutions`, `multiColumnBlankRow` |
| `GAMSWriter` | `symbols`: `name`, `newName`; `writeAll`, `mergeType`, `domainCheckType` |
| `GAMSReader` | `symbols`: `name`, `newName` |
| `ExcelWriter` | `file`, `symbols`: `name`, `range`, `columnDimension` |
| `PandasExcelWriter` | `file`, `symbols`: `name`, `range`, `rowDimension`, `toExcelArguments: {merge_cells: False}` |

- The YAML subset has block and flow collections, quoted and plain text, numbers and comments. Anchors, tags, `|`, `>` and flow collections over several lines are errors.
- All symbols of a block are stored, or none. `GAMSWriter` takes either `writeAll: True`, which skips symbols that the program does not declare, or a list of `symbols`, where an undeclared one is an error. Without `mergeType`, `$onMulti[R]` decides at compile time; at execution time records are merged.
- With `columnDimension: 0` the range starts with a header row, which is skipped, and with `rowDimension: 0` with an index column. A blank row label repeats the one above. A record without a value is left out; `valueSubstitutions: {.nan: …}` keeps it, also in a column that has only a header.
- Where pandas would guess, reading stops with an error that names the cell: text, truth values, dates, Excel errors and numbers that are not finite in place of a number, data below a blank column label, repeated records, and formulas that OpenGAMS cannot compute.
- The writers change only the cells they fill, and only write parameters with labels in rows and columns.

### Programs that OpenGAMS replaces

With `--allow-exec`, these commands in `$call`, `execute` and `put_utility` do not start the program they name:

- `gdxxrw`: see above.
- `gams model.gms --x=1 o=run.lst`, with any folder and also as `%GAMSEXE%`: runs OpenGAMS as a separate process with `--allow-exec`, in the folder of the caller. The listing goes to `model.lst` unless `output` is given, also when the run fails. `curdir`, `scrdir`, `optdir`, `libincdir` and `user1`–`user5` are passed on, options about the log and the listing have no effect, and any other option is an error.
- `lhs.exe input.txt`: draws the sample in-process, reproducibly for a given `LHSSEED`, but not with the numbers of `lhs.exe`. `LHSOBS`, `LHSREPS`, `LHSPVAL`, `LHSOPTS`, `CORRELATE` and restricted pairing work as in the manual (Sandia report SAND2004-2439), and so do the uniform, loguniform, normal, lognormal, triangular and exponential distributions with their truncated and bounded forms. In `TRUNCATED NORMAL` the limits are quantiles, in `BOUNDED NORMAL` values. `LHSOUT` must name a `.gms` file; reports are not written.
- `type a > b`, on systems where the shell has no such command.
