# OpenGAMS Feature List

Every row names the tests that check it. The sections below the tables describe details and differences from GAMS.

- **Supported**: implemented and tested.
- **Partly Supported**: some forms are missing; they stop the model with an error.

Unsupported model statements normally stop the run. Some settings are accepted without effect, and some forms give a warning; the tables say so. For the supported command-line options see [Getting Started](GETTING_STARTED.md#change-data-for-one-run).

---

## 1. Preprocessor Directives & Compile-Time Variables

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `$title`, `$stitle`, `$ontext`/`$offtext`, `$eolcom` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `$set`, `$setlocal`, `$setglobal`, `$drop`, `$droplocal`, `$dropglobal`, `%name%` (local → scoped → global, single pass) | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$eval`, `$evallocal`, `$evalglobal`, `$setenv`, `$dropenv`, `$macro` (arguments, continuation, `&`/`&&`, nesting) | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| Compile-time variables: `%system.{fn,fp,fe,ifile,incname,incline,line,dirsep,filesys,gamsrelease,nullfile}%`, `%modelStat.x%`, `%solveStat.x%`, `%solPrint.x%`, `%solveLink.x%`, `%solveOpt.x%`, `%handleStatus.x%`, `%gams.{scrdir,wdir,optdir}%`, `%sysenv.NAME%`, `--gams-arg` options and double-dash parameters | Supported | `tests/test_m2_preprocessor.py` (other `%system.*%`/`%gams.*%` names raise an error) | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$$` and indented `$` directives; original file, line and include chain in lexer, parser and runtime errors | Supported | `tests/test_m2_preprocessor.py` | [#9](https://github.com/star-boy-95/opengams/issues/9) |
| `$if`, `$ifi`, `$ife`, `$ifthen*`, `$elseif*`, `$else`, `$endif` (+ `.tag`) | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| Conditions `not`, `exist`, `dexist`, `set`, `setlocal`, `setglobal`, `setenv`, `defined`, `declared`, `errorfree`, `errorlevel`, `uelexist`, `dimension`, `gamsversion`, `*type`, string and numeric comparison; `$ifE` takes the same conditions | Supported | `tests/test_m2_preprocessor.py` | [#10](https://github.com/star-boy-95/opengams/issues/10) |
| `$include`, `$batinclude`, `$libinclude` (`%1`, `%2`, …, `%*`), `$onrecurse` | Supported | `tests/test_m2_preprocessor.py`, `tests/test_audit_regressions.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onecho[S\|V]`/`$offecho` (`>`, `>>`, `.tag`; only below the working or scratch directory) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onPut[S\|V]`/`$offPut` (`.tag`; writes to the active `put` file under the same working/scratch sandbox, disabled in Studio) | Supported | `tests/test_lang_completeness.py` | [#48](https://github.com/star-boy-95/opengams/issues/48) |
| `$abort[.noError]`, `$exit`, `$goto`/`$label`, `$log`, `$hidden`, `$eolcom`, `$inlinecom` | Supported | `tests/test_m2_preprocessor.py`, `tests/test_lang_completeness.py` | [#11](https://github.com/star-boy-95/opengams/issues/11), [#48](https://github.com/star-boy-95/opengams/issues/48) |
| Switches `$onglobal`, `$onmulti`, `$onmultir`, `$ondotl`, `$ondotscale`, `$onend`, `$onepstozero`, `$onuni`, `$oninline`, `$oneolcom`, `$onmacro`, `$onrecurse`, `$oncheckerrorlevel` and their `$off` forms | Supported | `tests/test_m2_preprocessor.py`, `tests/test_lang_completeness.py` | [#11](https://github.com/star-boy-95/opengams/issues/11), [#48](https://github.com/star-boy-95/opengams/issues/48) |
| `$setArgs`, `$shift`, `$comment`, `$echo`, `$echoN`, `$stop`, `$error`; listing directives without effect (`$double`, `$eject`, `$lines`, `$remark`, `$show`, `$single`, `$stars`, `$onMargin`, `$maxGoTo`) | Supported | `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `$onDelim`: comma or TAB delimited tables, also with several row and column labels, and lists of sets and parameters; `$onEps`: zeros in data and in `$load` become `EPS`, except for scalars; `$onEpsToZero`: writes `EPS` values as explicit `0.0` records during GDX/OGDX unloads without altering in-memory `EPS` values; `$offEmpty` refuses empty data lists (460) and tables without rows (462) | Supported | `tests/test_p2_corpus_coverage.py`, `tests/test_lang_completeness.py` | [#20](https://github.com/star-boy-95/opengams/issues/20), [#48](https://github.com/star-boy-95/opengams/issues/48) |
| Other documented `$on`/`$off` switches | Partly Supported | `tests/test_m2_preprocessor.py`, `tests/test_m4_semantics.py`, `tests/test_lang_completeness.py` (all recorded per line; `$onundf`, `$onstrictsingleton`, `$onend`, `$onepstozero`, `$onuni`, and `$ondotscale` take effect; `$onembedded` joins set texts and multiplies tuple values; `$onwarning` is explicitly refused when the model is run; a switch inside a data list counts from its line on; `$offdigit` accepts numbers out of range; the rest have no effect) | [#15](https://github.com/star-boy-95/opengams/issues/15), [#48](https://github.com/star-boy-95/opengams/issues/48) |
| `$call`, `$call.checkerrorlevel` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m2_preprocessor.py` | [#11](https://github.com/star-boy-95/opengams/issues/11) |
| `$onembeddedcode[S\|V]`/`$offembeddedcode` for Python, with implicit loading and `i<p.dim1` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m3_integration.py`, `tests/test_m3_embedded.py` | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `$onembeddedcode Connect:` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_p1_manage_workflows.py`, `tests/test_p3_solvelink_connect_options.py`, see [GAMS Connect](#gams-connect) | [#19](https://github.com/star-boy-95/opengams/issues/19), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `$funcLibIn` and `Function` declarations | Partly Supported | `tests/test_p1_manage_workflows.py` (`pdfNormal`, `cdfNormal` and `icdfNormal` of `stodclib`, not in equations; other libraries and functions raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `$declareAndLoad file.gdx` | Supported | Declares sets, aliases, parameters, supported variable types and equations in domain order. Uses the same record checks and `$onMulti[R]` modes as `$load`. A named domain must exist in the file or program. | `tests/test_reference_results.py` |
| `$gdxin`, `$gdxout`, `$gdxload`, `$gdxloadall` (Rust engine only), `$load`, `$loaddc`, `$loadr`, `$loadm`, `$loaddcr`, `$loaddcm`, `$unload`: renaming (`a=b`), projection (`a<b.dim1`, `a<b`, `a<=b`), fields (`p=x.l`), all labels (`a=*`) | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |

**Preprocessor notes.** Where the GAMS documentation leaves room, or OpenGAMS differs on purpose:
- An indented single `$name` is a directive only when `name` is a known directive that is not followed by `(`. Anything else stays code, such as a line starting with `$ flag(i)`.
- `defined` is true for symbols with a data statement, a `$load` or an assignment.
- `%system.fn%`, `fp` and `fe` describe the main input file; `%system.incname%` and `incline` the current one. `%system.gamsrelease%` is `55.2`.
- `%sysenv.NAME%` prefers the exact case. Without an exact match it ignores case; the variable set last wins. On Windows, names that differ only in case are one variable.
- On case-sensitive file systems, `$include`, `$if exist`, GDX and Excel file names and existing paths in `$call`/`execute` commands also match when only the case differs. An exact match wins, and several inexact matches count as none.
- In a command, `gams model.gms …` and `%GAMSEXE%` run OpenGAMS; see [Programs that OpenGAMS replaces](#programs-that-opengams-replaces). `%gamsexe%` is `gams` with `--allow-exec`, unless the model sets it.
- A macro replaces its parameters in quoted text too, and drops every `&`, as GAMS 55.2 does.
- `$setenv` changes `%sysenv.NAME%` and the environment of `$call` commands, not the calling process.
- The 255-character limit on compile-time variables is not enforced; a line may grow to 80,000 characters.
- Data statements, including tables and `$onMulti[R]` additions, take effect before execution. Compile-time directives see the data up to that point. Equation declaration data fill only attributes that a load has left unset.
- GDX loads and embedded code run while preprocessing, so later directives see their results. In a dry run they are only listed; conditions that depend on them count as false and are listed in `PreprocessedSource.assumptions`.
- `$load` and embedded code leave out records outside the declared domain and log how many; `$loaddc` and `$offfiltered` make them an error. A symbol that already has data needs `$onmulti[r]`, `$loadm` or `$loadr`.
- All embedded Python sections of a job, at compile time and at execution time, share one global namespace. Every new section sets `gams` and the classes of the API (`KeyFormat`, `MergeType`, ...) anew; a continued one keeps its `gams` object. The `gams` object of a section that has ended, kept under another name, is an error. A parsed program that is run several times passes the names of its compile phase only to its first run; a later run that needs one of them stops and asks to parse the source again.
- For a symbol declared without a domain (`Set s;`), `gams.set` takes the dimension from the first record, as the User's Guide describes, or from its argument `dimension`: `('a', 'b')` is then one element with two labels. A dimension that data, earlier writes or any use in the program show stays, also when the symbol is empty again, and `('a', 'b')` is a label with its text if it is 1. At compile time only the text before the section counts. To give label and text in any case, declare `s(*)` or write `(('a',), 'b')`. At execution time, a symbol that gets its dimension this way takes no labels that are new to the program.
- Compile-time loads of sets and parameters follow the order of the data statements. Execution sees the resulting data even above the `$load` line. Scenario overrides apply once after those loads and before execution.

---

## 2. GAMS Statements & Control Flow

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `Sets`, `Alias`, `Scalars`, `Parameters`, `Table` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| Labels and data: ranges (`1 * 10`, `a1b*a9b`, `2010*2000`, `a*e`), tuples (`(a,b).(c,d)`, `a .b`), matching operator `:` (`(a,b):(1,2)`, `i1*i3:j1*j3`, `#i:#j`), implicit sets (`i<` in declarations, tables and `$load`; a zero or default value adds an element too, as in GAMS), text with apostrophes and any other character, data for a symbol whose domain was declared before or not at all | Supported | `tests/test_p2_corpus_coverage.py`, `tests/test_lang_completeness.py` | [#20](https://github.com/star-boy-95/opengams/issues/20), [#49](https://github.com/star-boy-95/opengams/issues/49) |
| `Variables` (`Free`, `Positive`, `NonNegative`, `Negative`, `Binary`, `Integer`; `NonPositive` as an extension), initial attributes in lists and tables (`/ a.up 5 /`, `Variable Table`), also of `Equations`. `SOS1`, `SOS2`, `SemiCont`, `SemiInt` raise an error | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| Checks before the program runs, as in GAMS ([others](#3-built-in-functions--semantics) wait until later): number and sets of the indices (errors 148 and 171), symbols without data (141, and 66 in equations), equations that are not declared or not defined (140 and 71), repeated data statements, changes to the set of a loop, `ord` and lags on assigned sets (198), arithmetic with acronyms. `$onUni`, `$onImplicitAssign`, `$onMulti[R]` and `$offOrder` turn them off as in GAMS. Quoted labels are checked against the domain before later declaration data can extend it. Dynamic membership is checked at execution | Supported | `tests/test_refused_like_gams.py` | — |
| Data statements: inner factors in a data list multiply without a switch. Combining them with an outer value requires `$onEmbedded`. An acronym must stand alone. Embedded values in table labels are refused. A table value stands under its column label (or its row has one value for every column), unquoted labels consist of letters, digits, `+`, `-` and `_`, no label appears twice, constants in brackets (`[pi/2]`; random draws in constants are refused because the draw order relative to assignments is undocumented), `Set Table`; names and labels up to 63 characters, [`digit=off`](https://www.gams.com/latest/docs/UG_GamsCall.html#GAMSAOdigit) by default, `$onDigit` and `$offDigit` | Supported | `tests/test_refused_like_gams.py` | — |
| `Equations` (`=e=`, `=l=`, `=g=`, `=n=`), `Model` (`/ all - eq /`), `Solve` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` | — |
| `all` in a model list stands for the equations declared before the `Model` statement; one that is never defined is an error at the solve (GAMS error 71). A list set by a later `Model` under `$onMultiR` is read again | Supported | `tests/test_p2_corpus_coverage.py` | [#32](https://github.com/star-boy-95/opengams/issues/32) |
| Lags and leads in the head of an equation (`kk(t+1)..`): a row for every element that exists. Rows such as `x =l= inf`, which always hold, are not binding | Supported | `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| Redeclaring an equation keeps its definition, attributes and type; another dimension or other domain sets are an error, and so is a second definition without `$onMultiR`. The same holds for the list of a model; one name cannot be declared as two kinds of symbols | Supported | `tests/test_equation_redeclaration.py` | [#30](https://github.com/star-boy-95/opengams/issues/30) |
| `Loop`, `If`/`ElseIf`/`Else`, `While`, `For`, `Repeat`/`Until` (also without parentheses, and `$onEnd` block syntax with `then`/`do`/`endIf`/`endLoop`/`endWhile`/`endFor`), `Break [n]`, `Continue`, `Abort[.noError][$cond]` with text and symbols, `Display[$cond]` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_m4_statements.py`, `tests/test_m4_semantics.py`, `tests/test_lang_completeness.py` | [#15](https://github.com/star-boy-95/opengams/issues/15), [#48](https://github.com/star-boy-95/opengams/issues/48) |
| Set filters as indices in targets, sums, loops and equation heads (`x(sub(i),t)`, `sum((map(i,j),k), ..)`, `e(ts(t)).. `), nested or with literals; `sameas` as a domain; brackets `[]` and `{}` | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py`, `tests/test_m4_sparse.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Parameters, variables and equations declared without domain (the first use supplies it, also one in an equation not solved yet); models built from other models (`/ base - eq + eq2 /`) | Supported | `tests/test_m4_semantics.py`, `tests/test_m6_scenarios.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `Option`: limits and tolerances, solvers by model type or `solver`, `solveLink`, `threadsAsync`, `savePoint`, `seed`, `strictSingleton`, `forLim`, `clear`, `kill`, projection/aggregation/permutation (`a < b`, `a <= b`, `a > b`, `a >= b`), index matching (`a(i:j)`), and more; values outside the documented range and unknown names are errors | Partly Supported | `tests/test_p3_solvelink_connect_options.py`, `tests/test_m4_semantics.py`, `tests/test_p2_corpus_coverage.py`, `tests/test_lang_completeness.py`; every option is listed in [Options and model attributes](#options-and-model-attributes) | [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21), [#49](https://github.com/star-boy-95/opengams/issues/49) |
| `Singleton Set` (used without control, cleared by assignment), `Acronyms`, `Alias(x,*)` | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `File`, `put`, `puttl`, `puthd`, `putpage`, `putclear`, `putfmcl`, `putclose` with cursor control, formats and file attributes; `put_utility` `log`, `msg`, `msglog`, `ren`, `inc`, `gdxin`, `gdxout`, and `exec`, `exec.async`, `shell` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m4_statements.py`, `tests/test_m4_semantics.py` (see the notes below) | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `execute 'command'`, `execute.checkErrorLevel`, `execute.async`, `errorLevel` (opt-in `--allow-exec`, never in Studio); `jobHandle`, `jobStatus`, `jobKill`, `jobTerminate`, `sleep` | Supported | `tests/test_m3_integration.py`, `tests/test_p1_manage_workflows.py` | [#13](https://github.com/star-boy-95/opengams/issues/13), [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `execute_load`, `execute_loaddc`, `execute_unload` (renaming, projection, fields, `$` condition) for `.gdx` and `.ogdx.json` | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Asynchronous solves: `solveLink` 3, 4, 6 and 7, `handleCollect`, `handleStatus`, `handleDelete`, `handleSubmit`, `readyCollect`, `execute_loadhandle`, `m.handle`, `threadsAsync` | Supported | `tests/test_p3_solvelink_connect_options.py`, see [Asynchronous solves](#asynchronous-solves) | [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `execute_loadpoint` (levels and marginals are merged, bounds stay), and `execute_load`, `execute_loadpoint`, `execute_unload` without a file after `put_utility` `gdxin`/`gdxout` | Supported | `tests/test_p1_manage_workflows.py` | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `embeddedCode Python:` … `endEmbeddedCode`, `pauseEmbeddedCode`, `continueEmbeddedCode` (opt-in `--allow-exec`, never in Studio) | Supported | `tests/test_m3_integration.py` | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| Large scalar `.gms` models (>2,000 terms, ~10k equations) | Supported | `tests/test_m1_nonlinear.py` | [#6](https://github.com/star-boy-95/opengams/issues/6) |
| Sparse execution: `$` conditions, set filters and zero factors drive assignments, sums, loops and equation generation through hash indexes | Supported | `tests/test_m4_sparse.py` (compared with a brute-force oracle) | [#16](https://github.com/star-boy-95/opengams/issues/16) |

**Execution notes.**
- Elements are visited and added in the order of the program's labels, as in GAMS, which decides the last digit of a sum and so comparisons such as `sum(..) ne 1`. Comparisons are exact. `ord`, `.ord` and lags are refused on a set whose data come in another order.
- There is one list of labels for the whole program, in the order in which they first appear in its text: in data (also the headers of a table whose cells are blank), and as quoted index in a reference (`p('a')`), at the place of an `$include` or `$load`. Explanatory texts, texts in `display`, `put`, `sameas` or `$if` and names of attributes are no labels. `.uel` gives the place in this list. `alias(*,u)` has all of them, and `execute_unload` writes those that its symbols need. `execute_load` adds no labels: records with others are left out with a message, and `execute_loaddc` refuses them. Labels that only embedded code or Connect brings while the program runs join at the end; GAMS refuses them. A set filled by `$load` or `gams.set` takes the order of the list and counts as ordered.
- Undefined operations (`x/0`, `x/EPS`, `0*INF`, a negative base in `**`) and an overflow of finite numbers stop the run with an `EvaluationError`; GAMS would continue with `UNDF` and count an execution error. In equations, `x**n` with a constant integer `n` still accepts a negative `x`.
- With `holdfixed`, fixed variables become constants and rows left without variables are checked and dropped. Their marginals do not change. The Rust engine also leaves out an equation in which every variable cancels, as `x(i,i) =e= x(i,i)`, without `holdfixed`: it counts neither in `m.numEqu` nor in the listing. Its two sides may differ by `tolInfeas` (`m.tolInfeas = 1e-6;` at most; without a value, only rounding is allowed). If they differ by more, a warning names the equation and it stays in the model. One that cannot hold, as `0*x =e= 1`, ends the solve with status 4; GAMS stops the program there. The Python engine keeps all these equations. Variables whose coefficients all vanish are not part of a model.
- A solve that fails does not stop the program: `solvestat`, `modelstat` and `numinfes` tell it what happened, as MANAGE-WB's retry loop and `m_ghgInv` need (`tests/test_m5_baseline.py`).
- `uniform` and `normal` are reproducible (`option seed`), but do not give the numbers GAMS gives.
- Without `--allow-exec`, put files must lie below the working or the scratch directory. Check runs and Studio write none. A put line longer than `.pw` is an error.
- A put line loses the blanks at its end, unless `.pc` is 7.
- An unquoted file name in a `File` statement may contain `\` if blanks set it off, as in `File f / %scrdir%\a.gms /`.
- When the file of `put_utility 'gdxin'` does not exist, a load counts an execution error and the program goes on, so that it can ask `execError` which of its runs failed. If `execError` is not reset, the next solve or the end of the program raises an error.
- Acronym values in GDX files are matched by name, since every program numbers its acronyms itself. Loading one that the program does not declare raises an error.

### Levels after a solve

- **With a point:** `.l` and `.m` hold the last point of the solver, even if it violates the model. A level may miss a bound by the tolerance of the solver.
- **Without a point:** every variable of the model gets 0, or the nearest bound if 0 is outside its bounds. Marginals are reset, `numInfes` and `sumInfes` are `NA`, and an optimization model has `objVal = NA`.
- **Fixed variables** always end at their fixed value, also with `holdfixed`.

These values can look plausible after a failed solve. Here `display` shows 2, although the model has no solution and `x.l` was 6 before:

```gams
variable x; equations a, b;
a.. x =g= 12;
b.. x =l= 4;
x.lo = 2; x.l = 6;
scalar nextYear / 6 /;
model m / all /;
solve m using lp minimizing x;
if(m.modelStat = 1, nextYear = x.l;);
display x.l, nextYear;
```

So copy a level to the next year or scenario only after a successful solve, as the `if` does here: `nextYear` stays 6. The status to test depends on the model type: 1 for an `LP`, 16 for a `CNS` ([all statuses](GETTING_STARTED.md#what-the-model-status-means)). Collect the result of a [background solve](#asynchronous-solves) before you test the status or read levels. Until then, both are those from before the solve.

---

## 3. Built-in Functions & Semantics

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `sum`, `min`, `max`, `abs`, `sign`, `mod`, `round`, `floor`, `ceil`, `trunc`, `sqr`, `sqrt`, `exp`, `log`, `log10`, `log2`, `power`, trig | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py`, `tests/test_native_backend.py`. Unlike GAMS, an equation accepts a negative base in `x**2` and `rPower(x,2)`, and calculates them as `power(x,2)`; in an assignment this is an error | — |
| `ord`, `card`, `sameas`, `diag`, `ifthen` with a condition known at model generation | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| `ifthen` with decision variables in the condition | Supported (Rust engine) | `tests/test_m1_nonlinear.py`. Only in `DNLP` models, [as in GAMS](https://www.gams.com/latest/docs/UG_Parameters.html#UG_Parameters_Functions). OpenGAMS solves the model with the branches that hold at the starting levels, and again from each result until its conditions choose the same branches. So the result can depend on the starting levels, and it is a local optimum. If it lies where a condition switches, it is reported as `7 Intermediate Nonoptimal`. If the branches do not settle, the solve ends with `14 No Solution Returned`. Not with an export, a `solve_callback` or `solveLink` 3, 4, 6 and 7. The Python engine refuses such a condition, and `$` conditions with variables are an error in both engines, as in GAMS | — |
| `ncpvupow`, `ncpvusin`, `sigmoid` (numeric + AD 1st/2nd derivatives) | Supported | `tests/test_m1_nonlinear.py` (smoothing parameter must be constant in equations) | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `sllog10`, `sqlog10`, `slrec`, `sqrec` (numeric + AD 1st/2nd derivatives + interval checks) | Supported | `tests/test_smooth_and_special_ad.py` (optional smoothing parameter `s > 0`, defaults `1e-150` for `sllog10`/`sqlog10` and `1e-10` for `slrec`/`sqrec`; must be constant in equations) | [#44](https://github.com/star-boy-95/opengams/issues/44) |
| `signpower`, `entropy`, `centropy`, `sinh`, `cosh`, `tanh`, `errorf`, `poly`, `div`, `div0` (numeric + AD 1st/2nd derivatives + interval checks) | Supported | `tests/test_p2_corpus_coverage.py`. The exponent of `signpower` must be a positive constant | [#20](https://github.com/star-boy-95/opengams/issues/20) |
| `arctan2`, `gamma`, `loggamma`, `binomial` (numeric + pure-Python AD 1st/2nd derivatives + interval checks) | Supported | `tests/test_p2_corpus_coverage.py`, `tests/test_smooth_and_special_ad.py`. Explicit errors at `(0, 0)`, poles, and outside domain (`n > -1`, `-1 < k < n + 1`) | [#20](https://github.com/star-boy-95/opengams/issues/20), [#45](https://github.com/star-boy-95/opengams/issues/45) |
| `gyear`, `gmonth`, `gday`, `ghour`, `gminute`, `gsecond`, `gmillisec`, `gleap`, `jdate`, `jtime`, `jnow`, `jstart` | Supported (Rust engine; `jnow` in both) | `tests/test_m4_semantics.py`. For known dates and times, not for decision variables. [Serial day](https://www.gams.com/latest/docs/UG_Parameters.html) 1 is 1 January 1900. Also in `$eval`, except `jnow` and `jstart`. `jdate` gives an error for a day that does not exist. `gdow` gives an error, as the guide does not say which number a day of the week has: `mod(floor(d),7)` is 1 on a Monday | — |
| `beta`, `logBeta`, `logit` | Supported (Rust engine) | `tests/test_m4_semantics.py`. Also with decision variables; for the limit above about 100,000 see [known limits](RUST_ENGINE.md#known-limits). The arguments of `beta` and `logBeta` must be above 0. `betaReg` and `gammaReg` give an error | — |
| `prod`, `smin`, `smax`, `mapval`, `uniform`, `uniformInt`, `normal`, `timeElapsed`, `execError`, `errorLevel`, `heapSize`, `centropy`, `edist`, `errorf`, `frac`, `fact`, `bool_*`, `rel_*`, `imp`, `eqv` | Supported | `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| [Runtime conditions](https://www.gams.com/latest/docs/UG_CondExpr.html) and [special values](https://www.gams.com/latest/docs/UG_Parameters.html) | Partial | A bare `NA`, `UNDF`, `EPS`, `INF` or `-INF` is true. In comparisons `EPS` equals zero and infinities have their usual order. `NA = NA`, `UNDF = UNDF` and `17 <> NA` are true. Ordering a missing or undefined value raises an error. See the evidence below. | — |
| Checks before the first statement runs, among them: an index that nothing controls (GAMS error 149) or that is controlled twice, unknown names and functions, a wrong number of arguments, an objective that is no scalar variable, and names in a `Model` list that are no equations | Supported (Rust engine) | `tests/test_m4_semantics.py`. As GAMS does when it compiles: also in equations that belong to no model, in branches that never run and in empty loops, with `opengams check` and `opengams run`. Some checks wait until the statement runs or the model is built: names in `display`, `put` and `execute_unload`, and an equation without a definition. So `if(0, display absent;);` gives no error. The Python engine finds these mistakes when a statement runs or a model is solved | — |
| Extended range arithmetic for `EPS`, `NA`, `UNDF`, `+INF`, `-INF` as in the GAMS tables: `$` on `EPS` is true, a sum of only `EPS` stays `EPS`, `/ EPS` errors. A number times `EPS`, and `EPS` divided by a number, is `EPS`: GAMS 55.2 computes this, although its documentation says 0 | Supported | `tests/test_m4_semantics.py`, `tests/test_m4_sparse.py`. Skipping zero factors never hides `0 * INF`, `0 * NA`, `0 * UNDF`, a division by zero, a lag that is no integer or a failing `.val`, in statements and in equations. The conditions of an indexed operation apply in order, nested `$` from the outside in and `and` from left to right: one is not evaluated where an earlier one already excludes the tuple, so an error there goes unnoticed | [#15](https://github.com/star-boy-95/opengams/issues/15) |

The GAMS 34.3 Portfolio listing shows node counts selected by `<> NA`, despite the manual's general statement about comparisons. OpenGAMS keeps this behavior for equality and inequality, including `rel_eq` and `rel_ne`. Published EUmod results from GAMS 32.2 suggest that both `not NA` and `NA > number` were true, assuming the published inputs match that run. OpenGAMS follows the conditional expressions guide for a bare value. As the evidence for `not NA` is contradictory, `not` of a missing or undefined value is an error in the Rust engine wherever the result depends on it; in the Python engine it is false.

**Missing values in conditions.** `mapVal(x) = 5` tests for `NA`, and `mapVal(x) = 4` for `UNDF`. For "missing, undefined or zero", write `(mapVal(x) = 5) or (mapVal(x) = 4) or (x = 0)`. This gives the same in both engines, and does not need `not x`.

Before `<`, `<=`, `>` or `>=`, test for missing values in a step of its own. In an assignment or an `if`, OpenGAMS can evaluate both sides of `and`, and the comparison then stops the run:

```gams
scalar price / NA /, high;
high = 0;
if((mapVal(price) <> 5) and (mapVal(price) <> 4), high = (price > 5););
display high;
```

---

## 4. Symbol & Model Attributes

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| Variable/equation `.l`, `.lo`, `.up`, `.fx`, `.m` | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |
| Variable/equation `.range`, `.slacklo`, `.slackup`, `.slack`, `.infeas` | Supported | `tests/test_language_and_api.py`. Read only, as the GAMS User's Guide defines them, from `.l` and the bounds; `display` shows them. Equation bounds are known after a solve. Nonlinear rows move additive constants to the right, including through multiplication and division by constants. As with every number, `.slack` then loses what is smaller than the rounding of the level: up to 1e-7 for scaled constants, which stay inside the level when they are larger. `.stage` is not supported | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `i.local` in the domain of `sum`, `prod`, `smin`, `smax` and `loop` | Supported | `tests/test_language_and_api.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| `.prior` of binary and integer variables | Supported | `tests/test_m4_semantics.py`. Declaration data, assignment, reading, `display`, `option clear`, GDX and OGDX JSON (in the field of `.scale`, as in GAMS; `p = x.prior` loads it into a parameter, not by Connect or Excel). `.prior = inf` relaxes the variable. Finite priorities are stored and shown, but the solvers ignore them, also with `m.priorOpt = 1`. `.prior` of a continuous variable is an error. `.scale` of a discrete variable is an error too. In the Python engine it still reads and writes the priority, but may not set or remove `inf` | [#134](https://github.com/star-boy-95/opengams/issues/134) |
| Variable/equation `.scale` | Supported | `tests/test_m3_integration.py`, `tests/test_m4_semantics.py`. For continuous variables and equations, `.scale` can be read, assigned, killed and exchanged by GDX and OGDX JSON. It is not passed to the solvers, which scale the model themselves; with `scaleOpt` a notice says so | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Set `.tl`, `.te`, `.val`, `.pos`, `.ord`, `.uel`, `.off`, `.len`, `.first`, `.last`, `.rev`; `x.ts` | Supported | `tests/test_m4_semantics.py` | [#15](https://github.com/star-boy-95/opengams/issues/15) |
| Load domain projections `.dim1`–`.dim20` | Supported | `tests/test_m3_integration.py` | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Model attributes, before and after a solve | Partly Supported | `tests/test_p3_solvelink_connect_options.py`, `tests/test_m4_semantics.py`, `tests/test_m1_nonlinear.py`; listed below, any other raises an error | [#7](https://github.com/star-boy-95/opengams/issues/7), [#15](https://github.com/star-boy-95/opengams/issues/15), [#21](https://github.com/star-boy-95/opengams/issues/21) |

### Options and model attributes

An attribute `m.x` counts before the option `x`; assigning `NA` returns to the option. Numbers have to be finite and in the range that GAMS documents: `resLim = -1`, `iterLim = 1.5`, `solveLink = 8` and `decimals = 9` are errors. `threads` and `threadsAsync` may be negative: `-n` leaves `n` processors free.

| Name | As | Effect |
|---|---|---|
| `optCr`, `optCa`, `resLim`, `iterLim` | both | Passed to the solvers. `resLim` is [60 seconds](GETTING_STARTED.md#time-limit) for each solve unless you set it. SciPy has no iteration limit for `MIP`, GLPK none at all and no `optCa`; SciPy has no `optCa` either. For `scip`, `lp/iterlim` is a per-LP limit (not cumulative across nodes) |
| `nodLim` | both | Limit of nodes for `bnb`, `minlp`, `highs`, `scipy`, `scip`, and `bonmin`; 0 means none was set (10,000 for the built-in solvers). `glpk` and `clarabel` ignore it |
| `threads` | both | Threads of `highs` and `scip` (`parallel/maxnthreads` applies to SCIP's concurrent mode). The other solvers use one, or choose themselves |
| `solveLink`, `holdFixed` | both | See [Asynchronous solves](#asynchronous-solves). `holdFixed` as an option is an extension |
| `threadsAsync`, `holdFixedAsync` | option | The same |
| `savePoint` | both | 1: `m_p.gdx` with the last solution, 2: `m_p1.gdx`, `m_p2.gdx`, … with that of every solve, 3 and 4: the same in the scratch directory. Levels and marginals, for `execute_loadpoint`. Not in Studio |
| `domLim` | both | Accepted. It is never reached, since no solver moves to a point at which an equation is undefined |
| `lp`, `mip`, `rmip`, `nlp`, `dnlp`, `qcp`, `cns`, `mcp`, `minlp`, `miqcp`, `rminlp`, `rmiqcp`, `solver` | option | Choose the solver; `default` returns to the automatic choice. `emp`, `mpec` and `rmpec` are accepted, but those model types are not supported |
| `seed`, `execSeed` | option | Start the random numbers. `execSeed` can be assigned and read, too |
| `strictSingleton`, `ECImplicitLoad`, `clear`, `kill`, `a < b`, `a <= b`, `a > b`, `a >= b`, `a(i:j)` | option | As in GAMS (projection, aggregation, permutation, and set index matching) |
| `forLim` | option | Limit of `while`, `for` and `repeat`, also as `--gams-arg forLim=n`; none unless set. In Studio all loops of a program together may make 1,000,000 passes. A loop that exceeds it ends the program (GAMS counts an error and goes on). As in GAMS, `resLim` does not stop loops; Ctrl-C does |
| `decimals`, `dispWidth`, `name:d`, `name:d:r:c` | option | Layout of the `display` statements that follow. `--gams-arg pageWidth=n` (72 to 32767) limits the lines |
| `checkErrorLevel` | option | `execute` with a return code other than 0 is an error |
| `integer1`–`integer5`, `real1`–`real5` | both | Stored |
| `solveOpt` | both | Only `merge` (1) |
| `intVarUp` | option | Only 0 |
| `requestMarginals` | both | For MIP, MIQCP and MINLP with discrete variables, 0 skips the continuous solve with integers fixed. Otherwise OpenGAMS tries it in the remaining time, with `iterLim` counted anew (at most 3,000 iterations for NLP). Skipped or unsuccessful, it leaves `.m` at `NA` and `marginals` at 0. Even with 2, the message reports missing prices without changing the original solve status. |
| `limRow`, `limCol`, `solPrint`, `sysOut`, `mcpRHoldFx`, `bRatio`, `reform`, `fdDelta`, `fdOpt`, `workSpace`, `workFactor` | both | Checked and stored, without effect: they concern the listing, memory, or how other solvers start and compute derivatives |
| `asyncSolLst`, `profile`, `profileTol`, `dualCheck`, `solSlack`, `maxGenericFiles`, `sparseRun`, `work`, `sys11`, `sys15`–`sys17`, `sys19`, `eject`, `measure`, `memoryStat`, `dmpOpt`, `dmpSym`, `dmpUserSym`, `subSystems` | option | The same |
| `optFile`, `scaleOpt`, `cheat`, `cutOff`, `defPoint`, `priorOpt`, `tolProj`, `tryInt` | attribute | Stored; the log says that they have no effect |
| `tolInfeas` | attribute | Rust engine: how much the two sides of an equation without variables may differ (see the execution notes in [section 2](#2-gams-statements--control-flow)). Python engine: no effect |
| `tolInfRep`, `tolOpt`, `tryLinear`, `dictFile` | attribute | Stored, without effect |

After a solve (all can be overwritten): `modelStat`, `solveStat`, `objVal`, `objEst`, `absGap`, `relGap`, `resUsd`, `resGen`, `etSolve`, `etSolver`, `iterUsd`, `nodUsd`, `numEqu`, `numVar`, `numDVar`, `numNZ`, `numInfes`, `sumInfes`, `maxInfes`, `meanInfes`, `numNOpt`, `numRedef`, `marginals`, `line`, `linkUsed`, `procUsed`, `number`, `handle`, `domUsd`, `etAlg`, `numDepnd`, `numVarProj`, `numNLIns`, `numNLNZ`, `resCalc`, `resDeriv`, `resIn`, `resOut`, `rObj`, `rngBnd*`, `rngMat*`, `rngRhs*`, `sysIdent` and `sysVer`. No domain violations are counted and no bounds projected, so `domUsd` and `numVarProj` are 0. `numDepnd` is 0 too, even if the solver tries again without redundant equations; `etAlg` is the solver's time and the four deprecated `res*` are 0. `numNLIns` and `numNLNZ` are 0 for a linear model and `NA` otherwise; `rObj`, `rng*`, `sysIdent` and `sysVer` are `NA`. `objEst`, `absGap` and `relGap` are `NA` if the solver gives no bound, as for every model without discrete variables, and `numNOpt` is `NA` unless the solution is optimal.

Not supported, with an error: `zeroToEps`, `epsToZero`, `gdxUels`, `sys10`, `sys12`, `sys18`, `shuffle`.

### Asynchronous solves

Written from [The Grid and Multi-Threading Solve Facility](https://www.gams.com/latest/docs/UG_GridComputing.html).

| `solveLink` | Constant | The solve statement |
|---|---|---|
| 0, 1, 2 (default), 5 | `chainScript`, `callScript`, `callModule`, `loadLibrary` | solves in this process; `m.handle` is 0 |
| 3, 6 | `asyncGrid`, `asyncThreads` (also `threads`) | generates the model, submits it to a thread and goes on; `m.handle` identifies it |
| 4, 7 | `asyncSimulate`, `threadsSimulate` | does the same, but waits and stores the solution |

| Function | Returns |
|---|---|
| `handleStatus(h)` | 0 unknown, 1 running, 2 ready, 3 failed |
| `handleCollect(h)` | 1 if the solution was stored, 0 if there is none yet. It does not wait. GAMS returns the number of the thread for `solveLink = 6` |
| `readyCollect(h[, seconds])` | **0 if a solve is ready**, 1 if none of the handles is known, 2 if there are no handles, 3 if one is no handle, 4 (`solveLink = 6`) or 5 when the time is up. `h` is a parameter, a scalar or `m.handle` |
| `handleDelete(h)` | 0 deleted, 1 no handle (also an execution error), 2 unknown |
| `handleSubmit(h)` | 0 started again, 1 no handle, 2 unknown, 3 still running (all but 0 are also execution errors) |

- A submitted model keeps the data it was generated with. Until it is collected, no level, marginal or attribute changes, except `m.handle` and `m.number`. Collecting stores the levels and marginals of that model and its attributes, and leaves parameters, bounds and other symbols alone.
- `m.handle = h; execute_loadhandle m;` does the same as `handleCollect(h)`, but a solve that is unknown, not ready or failed is an error.
- If a solver raises an error, `handleCollect` logs it, counts one execution error and returns 0. Unless the program resets `execError`, it does not end well.
- At most `threadsAsync` solves run at once; the default is one less than the number of processors, 0 means all of them.
- The end of the program ends the threads. Solves that have not started are dropped, running ones are waited for, at most until their `resLim`. The log names solves that were never collected. For a solver that does not stop, see [how files are treated](RUST_ENGINE.md#6-how-files-are-treated).
- `holdFixed` is ignored for these solves, as in GAMS, unless `option holdFixedAsync = 1`.
- After `solveLink` 4 and 7 the handle stays valid; GAMS forgets it.
- **Speed**: threads share one Python interpreter. HiGHS, GLPK and Bonmin compute in parallel; whether SciPy does depends on its version. The built-in solvers and IPOPT (one at a time, since its linear solver MUMPS is not safe in several threads) gain nothing, and `resLim` counts the time they wait for each other. With the Rust engine, the time a solve waits for IPOPT does not count for `resLim` or `resUsd`.

---

## 5. Model Types, AD & Solver Backends

| Feature | Status | Test Coverage | Tracking Issue |
|---|---|---|---|
| `LP`, `RMIP` (`simplex`, `highs`, `scipy`, `scip`, `clarabel`, `glpk`); see [LP and MIP results](#lp-and-mip-results) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py`, `tests/test_linear_proofs.py`, `tests/test_scip_clarabel.py` | [#40](https://github.com/star-boy-95/opengams/issues/40), [#50](https://github.com/star-boy-95/opengams/issues/50) |
| `MIP` (`bnb`, `highs`, `scipy`, `scip`, `glpk`); see [LP and MIP results](#lp-and-mip-results) | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py`, `tests/test_reaudit_fixes.py`, `tests/test_linear_proofs.py`, `tests/test_scip_clarabel.py` | [#40](https://github.com/star-boy-95/opengams/issues/40), [#50](https://github.com/star-boy-95/opengams/issues/50) |
| `NLP`, `QCP`, `DNLP` via built-in `auglag` | Supported | `tests/test_opengams.py`, `tests/test_reaudit_fixes.py` (small/medium problems) | — |
| `NLP`, `QCP`, `DNLP`, `CNS` via optional `IPOPT` (`opengams-ipopt` wheel or system `libipopt` C API, else `cyipopt`) + exact sparse Jacobian & Hessian | Supported | `tests/test_m1_nonlinear.py` | [#7](https://github.com/star-boy-95/opengams/issues/7), [#8](https://github.com/star-boy-95/opengams/issues/8) |
| `LP`, `RMIP`, convex `QCP` via `Clarabel` (included in the Rust engine; the Python engine needs `clarabel` + `scipy`) with conic SOC lifting & exact PSD convexity checks | Supported | `tests/test_scip_clarabel.py` (LP/RMIP verified via `duality.py`; QCP verified via exact PSD convexity proof, equality-reduced LP recession check, and convex Lagrangian dual lower-bound check with a `1e9`-radius penalty on free-variable numerical residuals, reporting at most `2 Locally Optimal` and rejecting nonconvex or unproven forms) | [#50](https://github.com/star-boy-95/opengams/issues/50) |
| `LP`, `RMIP`, `MIP`, `QCP`, `RMIQCP`, `MIQCP`, `NLP`, `RMINLP`, `MINLP` via optional `SCIP` (`pyscipopt`) | Supported | `tests/test_scip_clarabel.py` (LP/MIP verified via `duality.py`; nonlinear continuous models report `2 Locally Optimal`/`5 Locally Infeasible`, MIQCP/MINLP report `8 Integer Solution`/`5 Locally Infeasible` after feasibility & `misjudged_rows` checks) | [#50](https://github.com/star-boy-95/opengams/issues/50) |
| `RMINLP`, `RMIQCP`: solved like `NLP` and `QCP`, with binary and integer variables continuous within their bounds | Supported | `tests/test_minlp.py`, `tests/test_p2_corpus_coverage.py` | [#20](https://github.com/star-boy-95/opengams/issues/20), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `CNS` (Constrained Nonlinear Systems) via `ipopt`, or without it via built-in `mcp` up to 500 equations. Above that the Python engine requires IPOPT; Rust can still solve some systems without it | Supported | `tests/test_m1_nonlinear.py`, `tests/test_p2_corpus_coverage.py` | [#7](https://github.com/star-boy-95/opengams/issues/7) |
| `MCP` (Mixed Complementarity Problems) via built-in `mcp` or optional `IPOPT`; see [MCP rules](#mcp-rules) | Supported | `tests/test_mcp.py` | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| `MINLP`, `MIQCP` via built-in branch and bound `minlp` (relaxations by `ipopt` if installed, else `auglag`); linear ones as `MIP`; see [MINLP results](#minlp-results) | Supported | `tests/test_minlp.py` (small/medium problems) | [#21](https://github.com/star-boy-95/opengams/issues/21) |
| `MINLP`, `MIQCP` via an optional `bonmin` executable | Partly Supported | `tests/test_minlp.py`, with a stand-in for the executable: not run against Bonmin itself, for which Debian and Ubuntu have no package | [#21](https://github.com/star-boy-95/opengams/issues/21) |

### IPOPT local minima

In short: `2 Locally Optimal` means that OpenGAMS looked for a better point close to the solution and found none. This is a numerical test, not a proof, and can fail in rare cases. The rest of this section describes the test for readers who know solvers.

For continuous optimization, status `2 Locally Optimal` means that IPOPT converged, the original equations and bounds passed the feasibility check, and **no feasible point with an objective lower by more than 1e-6 was found along a continuous descent path from here**. For maximization the signs reverse. The tolerance is absolute, so an objective whose gradient per relative change of a variable is below 0.01 is scaled up before it is judged. An IPOPT stop at the “acceptable” level gets one more local solve within the remaining budget and still needs full convergence.

When every other attempt has failed, OpenGAMS tries a square `CNS` with up to 500 rows and columns from other starting points. The same goes for an `NLP` whose only inequality bounds the objective variable alone, as with a dummy objective: solved with this row as an equation it is square, and a solution that attains the bound is optimal. All variables start at 1, then 4, then 16, moved into their bounds, with at most 250 iterations each within the remaining limits. A solution counts only if a few more steps meet the equations, inequalities and bounds up to rounding, and all functions are defined all around it. Options given to IPOPT itself switch this off.

For a nonconstant objective with at most 16 variables and 500 equations, OpenGAMS can refine an IPOPT or `auglag` result within the remaining solve limits. Each IPOPT solve made for this also stops after 3,000 iterations. It checks for a feasible improvement in the original units or a balance error large enough to affect the objective at the reported marginal. These local checks can miss narrow valleys and improvements below 1e-9.

Before reversing a refusal, OpenGAMS requires confirmation by the other solver or, if unavailable, two distinct starts. If the confirming point moves materially or changes the active constraints, only that point can be returned. The Lagrangian Hessian must show positive curvature along every direction tangent to the equalities and to the tight inequalities and bounds that have a price. An inequality or bound whose marginal is 0, or too small to tell, does not exclude a direction. An inequality with any slack beyond rounding counts as not binding. The others are left out one by one, the least tight first, as long as the point stays stationary without them. Without NumPy, OpenGAMS estimates curvature from differences of gradients at two step sizes. If the curvature along one of these directions is not clearly positive, the original refusal stays, even at a genuine flat minimum. This extra check applies only to previously refused points.

For models that use `abs`, `min` or `max` on decision variables, use `DNLP` for compatibility with [GAMS](https://www.gams.com/latest/docs/UG_Equations.html). OpenGAMS also accepts these functions in an `NLP`. At a kink a derivative can be misleading, so refinement preserves the original refusal for models with nonsmooth functions.

- When the compiled equations are all at most quadratic, OpenGAMS checks every multiplier sign and tests the Lagrangian Hessian for positive semidefiniteness by diagonal dominance. It also recognizes nonnegative sums of squared affine expressions. Within the bounds and a distance of `1000*max(1, abs(x))` per variable, convexity bounds possible improvement by the sum of absolute multiplier times slack over rows and bounds, plus the sum of absolute stationarity errors times those distances, or, where diagonal dominance leaves curvature `c` for a variable with error `r`, `r^2/(2c)` if that is smaller. A bound of at most `1e-6` suffices.
- Otherwise, up to 2,000 variables and 2,000 rows, the solver measures slack in variable units and projects the scaled Lagrangian Hessian onto directions tangent to equalities and strongly binding inequalities and bounds. Positive curvature on this space is sufficient at an exact smooth KKT point. The numerical test allows doubtful row multipliers to range between zero and their reported values. It also checks for a change of curvature near a possible inflection, and for a slope that still promises an improvement of more than 1e-6 at the scale of the variables. Clear negative curvature with the reported multipliers, independent active rows and a settled active set prevents confirmation even if a search stalls.
- The solver samples weak, uncertain and negative directions in both signs at geometric distances. It tries curved paths, pairs and mixtures suggested by changes in curvature, and on models of up to 50 variables with two or three weak directions also the angles between them in steps of 5 degrees. Damped Newton corrections restore feasibility and can allow inequalities to separate. The solver follows a sampled descent to a feasible improvement and tries to solve from there. It accounts for equality residuals and objective rounding when checking the path.
- Small models (up to 500 variables) and weak directions within the dense limit get two deterministic restart attempts within the remaining solve budget. If dependent active rows leave no numerical tangent, one restart can use a feasible endpoint of a constant-objective segment where the rows are affine. If a direction cannot be followed in either required sign, the first step rises, or the solver skips pair combinations above 32 weak directions, confirmation requires both solves to converge back. A feasible point equivalent up to tolerance along a line that leaves the objective and every nonlinear operand unchanged also counts as a return. After a completed search, one restart that fails or stops at its cap is inconclusive, but if neither converges the point is not confirmed, unless IPOPT’s last step showed the inertia of a strict minimum and no direction was weak. A time limit before the probes finish prevents confirmation.
- After an unconfirmed IPOPT solve that does not report infeasibility, OpenGAMS can bound the gap to a global optimum for linear constraints and a convex, separable quadratic objective. Sparse elimination with rational coefficients gives a feasible point. If the variable coefficients of one redundant equation cancel exactly, its constant may differ by up to 1e-13 both absolutely and relative to its right hand side. A small HiGHS linear program estimates the marginals. Exact elimination then enforces zero reduced costs on free linear variables. The proof bounds the possible gain over the full variable bounds, including unbounded intervals. The gain and the error in the rounded objective together must fit within 1e-7 of the objective without its constant, capped at 1e-7. The returned point is the rounded feasible point. Its equations are checked again, to 1e-6 or, where the terms are large, relative to them. Where this proof fails, the targets of the squares can be the solution, with marginals of 0 for the constraints and bounds. This needs a square for every variable with a linear term in the objective, targets within the bounds, and equations that hold there to 1e-13 and to 8.9e-16 of the sum of their terms. Equations that repeat others up to rounding are then left out: each coefficient of the difference must be at most 4.4e-16 of the smallest number that it is a sum of, and the constant at most 4.4e-16 of the sum of its parts. The remaining equations must have an exact solution within 1e-6 (relative) of every target and of the values of all other variables. So coefficients that differ only in the last digits a computer stores, such as 1.75 and 1.7500000000000002, count as equal, as they do for the solvers. Here, too, what rounding costs in the objective must fit within 1e-7.
- The check can retry IPOPT from the candidate and the model start with tighter tolerances and rescaled variables. Each retry takes at most 5% of `iterlim` or 100 iterations, whichever is smaller, and only what is left of `iterlim`. An explicit IPOPT `max_iter` disables the extra check. Proof time counts toward `solve_time`. The time allowance is the greater of 30 seconds and 5% of the time used so far, within `reslim`.
- A separate local proof covers some NLPs with the same kind of objective and equations containing bilinear terms divided by a common positive linear expression. When scaling the denominator variables together leaves the model unchanged within their bounds, the proof normalizes them and accounts for the bounds in the new variables. It checks for a nearby stationary point, the signs of the multipliers and positive curvature along the active constraints using rational arithmetic and bounds on rounding. One numerically redundant equality can be omitted from this calculation only after checking its coefficients and bounding its residual by 1e-13. The returned point must also pass feasibility and stationarity checks in the original units. This requires SciPy and covers at most 150 variables, 150 rows, 10,000 terms and 24 denominator variables. It uses the same time allowance. Up to six Newton steps refine the point for the proof. They do not count as iterations. A wrong multiplier sign permits one new attempt without that inequality.
- An optimum that `auglag` or a solve in other units found is checked in the model's own variables at any size, without inertia evidence. One in other units needs the convexity bound or two converged restarts; one of `auglag` is dropped if the check finds a better point next to it. In the Rust engine this check covers `auglag` on models of up to 2,000 variables. Above that, or if the time limit ends the check, the message of the solve can say: "It may be a saddle point: that check was not finished". The point can then be a saddle point, which is no optimum. Start the model from another point, or install IPOPT. The same sentence can follow a solve with IPOPT. If it is missing, that does not show that the point is an optimum: see the [known limits](RUST_ENGINE.md#known-limits).
- Where two families of solutions meet, as at `x = y = 0` in `x*y =e= 0`, the slopes cannot show that a better point lies next to it. The Rust engine then needs a proof that the equations leave no other point nearby and otherwise reports status 7. The Python engine can report such a point as optimal. An optimum can also lose its status this way if the same product is written in two equations in units near 0.001. The same holds if a further equation leaves only one point, as `y*v =e= 0` together with `y =e= v`: all slopes of the product are zero there. Fix the variable instead, here with `y.fx = 0;`.
- With the automatic solver choice, a confirmed point with weak directions, or of a model with a function whose slope or curvature jumps (`abs`, `min`, `max`, `arctan2`, `signpower`, `sllog10`, `slrec`, `ncpvupow`, `ncpvusin`), is compared with what `auglag` finds from the model's start, on models of up to 500 variables and equations. Without such a function and above 50 variables this happens only if the point is where the model started. If that is feasible and better, IPOPT continues from there, and the first point is not reported as optimal unless that ends in one as good, nor if `iterlim` or `reslim` leave `auglag` fewer iterations than IPOPT used. With `ipopt` chosen explicitly this does not happen.
- Above the dense limit the check is weaker. It probes the coupled part when it fits after holding isolated positive coordinates fixed. Otherwise it samples a coordinate and a mixture. It retains IPOPT’s last-step inertia or two converged solves as evidence. Without inertia evidence, an incomplete search requires both restarts to return even at this size. On any model, sampling can miss a descent direction or a hill between samples. A restart can reach another basin. Numerical tests cannot prove optimality at a degenerate point, and the conservative checks can decline genuine minima.

### How the automatic choice solves nonlinear models

If a linear equation of an NLP or DNLP cannot hold within the bounds of its variables, the model has no solution. Then IPOPT gets at most 3000 iterations, even if `iterlim` is higher, and the message of the solve names the equation.

On a nonlinear model of up to 500 variables and equations, IPOPT first gets at most 3000 iterations (its own default). If it confirms no solution, `auglag` gets what is left of `iterlim` and `reslim`. Its result is used only if it proves the model unbounded, or is optimal and IPOPT's descent check finds no better point next to it. If IPOPT stops at a flat point, where the curvature does not show whether it is a minimum (a model that starts at `x = y = 0` often does), in a model of at most 50 variables or without having moved from the start, or if the model uses a function whose slope or curvature jumps (`abs`, `min`, `max`, `signpower`), `auglag` gets up to 5 seconds to find a better one, and IPOPT continues from there.

IPOPT's tolerances are absolute, so OpenGAMS changes units where that matters and reports results in yours: an objective whose gradient per relative change of a variable is below 0.01 is solved again scaled up (marginal utilities of 1e-8 are normal with income in currency units), and after "Search direction becomes too small", variables above 100 are solved again counted in units of their size. A model whose values differ by many orders of magnitude can still be refused: state it in other units (`.scale` has no effect). A square model with a dummy objective may still solve as `CNS`. The built-in `auglag` also judges stationarity per relative change of a variable. It does not converge on many models in large units; install IPOPT for those.

### LP and MIP results

Solvers work with tolerances. `1000*x - 1000.0000000001*y` with `x =e= y` falls without end, but only by 1e-10 for each unit, which a solver takes for 0. So their claims are checked in rational arithmetic. For an `LP` that is a proof, and with it for every node of `bnb`. With the Python engine this proof is for the rounded coefficients (see "Irrational coefficients" below). For a `MIP` solved by `highs`, `scipy`, `scip` or `glpk` it is not, since their search leaves nothing to check:

| Model status | `LP` with any solver, `MIP` with `bnb` | `MIP` with `highs`, `scipy`, `scip` or `glpk` |
|---|---|---|
| 1 Optimal | The marginals, corrected for rounding, prove that nothing is better by more than `optCa` or `optCr` allow, at most 1e-6 of the objective's size without its constant | Proven if the LP relaxation or a search by `bnb` (small models, 1 second) gives the same value. Otherwise trusted if neither `optCa` nor `optCr` is below its default (1e-9 and 1e-6) and either all variables stay within 1e4, or no better solution has the same integers and no direction leads to infinity |
| 8 Integer Solution | `bnb`: a gap remains | Also if `optCa` or `optCr` is below its default and the optimum is neither proven nor refuted |
| 3 Unbounded | A point that satisfies all rows and bounds exactly, except rows whose variables are all fixed, which may be off by 1e-6, and a direction from it that improves the objective and violates none of them | The same |
| 4 Infeasible, 10 Integer Infeasible | Multipliers of the rows, or the bounds, prove it | The same for the LP relaxation, or proven by `bnb` (small models). If all variables stay within 1e4, trusted unless `bnb` finds a solution within 1 second |
| 7 Intermediate Nonoptimal or 6 Intermediate Infeasible, with solver status 4 | The claim is not confirmed. With 6 the point fails a check, or there is none. Bounds on the variables help | The same, or `bnb` contradicts it |

**Feasibility tolerance.** A solution satisfies rows, bounds and integrality within the usual tolerances, 1e-6 or less, and is still called optimal. The equation `e.. 0 =e= 5e-7;` therefore counts as satisfied, and `x.lo = 5e-10; x.up = 0.5;` still admits 0 for an integer variable `x`. This holds for a row whose variables are all fixed, too. If such differences matter, state the model in other units (here, `e.. 0 =e= 5;` with everything in millionths is infeasible).

**Irrational coefficients with the Python engine.** The Python engine reads `sqrt(2)` as the 16 digits that the computer stores. An infeasible linear model can then look unbounded: with `y =e= sqrt(2)*x`, `w =e= sqrt(3)*y` and `w - sqrt(6)*x =g= 1`, a maximum of `x` is reported as `3 Unbounded`, although `w - sqrt(6)*x` is always 0. The Rust engine reports 6 or 7. If you use the Python engine and such a model is called unbounded, check whether its equations contradict each other before you change bounds.

**Goals one after the other.** A limit taken from an earlier solution, such as `y.lo = y.l;`, leaves no room for rounding. The level is rounded to 16 digits, so the limit can be one rounding error beyond what the model can reach. For the numbers as written the model is then infeasible, and both engines may say so. Leave a small margin: `y.lo = y.l - 1e-6*abs(y.l);`.

**Points that are not confirmed.** With model status 7, the returned point satisfies every equation as written and every bound within these tolerances, and is integral where it has to be. If the search is inconclusive and the point violates the model, has an equation without a value, or if there is no point at all, the status is 6. The message gives the largest violation if there is one to measure. Other failures can still end with 5, 12 or 14. The solver status says why the search stopped. This holds for all model types. For an `MCP`, a violation is a condition that fails.

**Very large quantities.** An equation may be off by 1e-6 or, if that is more, by about 1e-9 of its largest term. In linear models the terms can be large while the constants are small. The Rust engine then checks whether the equations agree with each other when the variables are eliminated, and reports status 7 if they contradict each other by more than 1e-6 or about 1e-9 of their constants and bounds, or if it cannot decide. Where elimination cannot decide, it looks for a point whose levels agree with the solution to about six digits, and checks every equation there with exact products. The Python engine does not have this check: with terms of 1e6, equations can contradict each other by 0.001 without notice, mostly in `MIP` models that have an integer variable with a bound of 1e9 or more. For nonlinear models, count money in millions, so that the largest levels stay below about 1e9. Larger units often work too: in our tests with small economies (2 to 8 sectors) and a welfare objective, the Rust engine confirmed all 183 solves with levels below 1e12, and 64 of 69 between 1e12 and 1e14.

**Very small quantities.** The tolerances are absolute, so quantities near 1e-4 or smaller can be several percent off although the status is right. The solvers stop when the objective hardly changes, and single quantities can then still be wrong: with the Python engine `min sqr(x - 9e-8)` can end at `x = 6e-8`, where the objective differs by 1e-15. The Rust engine searches on for a model with an objective, see below. For `MCP`, `CNS` and `NLP` with a dummy objective, the Rust engine moves an accepted point to the solution next to it. If it finds none, and an equation is off by more than a thousandth of its own terms, it reports status 7. A large term in the same equation can still hide a small error, as `0.001` hides `1e-8*p` in `y - 0.001 + 1e-8*(p-1) =e= 0`. A lower bound that only keeps a quantity positive should be 0 or at least 1e-12: below that, this check does not work.

**What an optimum promises.** Status 2 means that the search found no better point nearby. The test uses tolerances, often 1e-6. It gives no bound on the error in the objective or in single quantities, and the result can depend on the units. If a result matters, solve the model in other units and from other starting values, and compare the objective and the quantities that you use.

**What the Rust engine adds.** After a solver has stopped, the Rust engine tries to improve the point with Newton's method, in the units of the model or in units in which its quantities are near 1. A better point takes the place of the first one if it passes all checks. An example is a savings plan over 200 years with a discount factor of 0.9, where late consumption hardly counts in welfare: in 0.7.3 it was off by up to 49 % with status 2, and now it is right. If the search finds nothing, the first point stays. If an equation or a limit is off by more than a thousandth of its own terms, the status is 7 and not 2, and the message asks for units in which the values are near 1. What to expect:

- **If the objective is very small, below about 1e-6 in absolute value, the solvers can stop early.** An example is a policy model over 25 periods with a lower bound of 0 on the interest rate, which minimizes squared gaps. The engine then searches on, and in our tests the rates were the same in percent and in decimals down to 1e-6. With the Python engine such rates can still be wrong with status 2. Write rates in percent there, or multiply the objective by a sufficiently large positive constant. How large depends on the model: with rates in units of 1e-6, a factor of 10000 was not enough in our test. So compare the result with one in percent.

- A level that should be 0 can be off by 1e-6 of the other terms in its equations.
- Where the objective is flat, no digit is certain. An example is abatement in the last period of a climate model, whose cost `mu**2.6` has neither slope nor curvature at 0. It can end at 1e-3 or at 1e-12. With money in single dollars, such a model often ends with status 7.
- A model over 300 periods can reach the time limit if its quantities are above about 1e9. Count them in millions.
- A model with several optima, such as many curve fits, still ends at only one of them, and 0.8.0 can choose another one than 0.7.3. Try several starts and compare the objective.

**Economies without a fixed price level.** If only relative prices matter and no price is fixed, a model has a whole line of solutions, one for each price level. The Rust engine can then report status 7 for a right solution, for example if a trade balance or an unused tax ends at 1e-13 to 1e-9 instead of 0, or if the data of a model at rest do not balance exactly. If the search ends where all prices are nearly 0, any point passes the check. The engine then gives the solution at the price level of the start. If it finds none, the model ends with status 7. Fix one price, the numeraire: see [Getting Started](GETTING_STARTED.md#if-a-nonlinear-model-does-not-solve).

**Equations that also hold at 0.** `y =e= sqrt(k*n)` and similar equations hold, within the tolerance, where all quantities are nearly 0. If a search ends there, the Rust engine looks for a solution of the size of the start. If it finds none, the model ends with status 7. Give the variables lower bounds above 0, or a start nearer to the solution. A solution that is exactly 0 is reported as such, if no other one is found.

**Zero times an undefined value.** A literal 0, or a parameter that is 0, removes its term, even where the rest is not defined: `x + 0*log(x-9) =e= 2` has the solution 2. If the domain of a function matters, add it as a bound or an equation (`x.lo = 9.001;`).

If `optCa` or `optCr` is below its default, optimality is judged at the exact point next to it, which is then returned. Small models have up to 250 rows and columns, or 1000 rows and 50 columns.

`simplex`, `bnb` and the automatic choice settle a disputed `LP` with up to 250 rows and columns by a simplex method in rational arithmetic, for at most 10 seconds. With a named external solver the status is then 7 or 6. A proof takes at most 20 seconds, which is enough for sparse models of any usual kind; models with thousands of free variables that all depend on each other may need more, and are then not confirmed.

Numbers count as they are written: `0.1*x + 0.2*x - 0.3*y` with `x =e= y` is 0, although floats leave 5.6e-17 for each unit. Parameters that the program computes are floats, and count with all their digits; if `p = 0.1 + 0.2`, then `p*x - 0.3*y` is unbounded without bounds. The message gives the slope.

### MINLP results

| Model status | When |
|---|---|
| 1 Optimal | Proven for all integer values: linear bounds of the equations as written leave no gap above 1e-6 of the objective's size, not counting its constant. Usual for convex models (convex quadratic forms, `exp`, `-log`, `-sqrt`, powers, `max`, and sums of them), products with a binary, and models without continuous variables |
| 8 Integer Solution | Feasible, with a larger gap, which the message gives: nonconvex models, convex ones whose convexity is not recognized (such as `sqrt(sqr(x) + sqr(y))` or `sqr(x)/y`), a larger `optcr`, or a limit (solver status 2 or 3) |
| 2 Locally Optimal | The same for a model without binary or integer variables |
| 10 Integer Infeasible | Proven, as for 1 |
| 5 Locally Infeasible | The local search failed to find a feasible point. A different start may help |
| 6 Intermediate Infeasible, 7 Intermediate Nonoptimal | The search was inconclusive: see [points that are not confirmed](#lp-and-mip-results) |
| 14 No Solution | A limit was reached before a feasible point was found |

A solution has exactly integral values, and all equations as written hold to 1e-6 (for large rows, 1e-9 of the variables that can still move). Finite bounds on the variables make proofs possible and faster. For nonconvex models a start value (`.l`) matters. `bonmin` results are verified the same way, but always have status 8.

`option minlp = ` or `miqcp`, `rminlp`, `rmiqcp` with `bonmin` or `scip` (if not installed), `dicopt`, `sbb`, `baron`, `shot`, `knitro`, `antigone`, `alphaecp`, `couenne`, `lindo`, `xpress`, `cplex`, `gurobi` and the like uses the default solver, with a notice.

### MCP rules

With `F = lhs - rhs`, a row matched with a variable `x` in `[lo, up]` holds if `F = 0`, or `F > 0` and `x = lo`, or `F < 0` and `x = up`. This is the [definition of GAMS](https://www.gams.com/latest/docs/UG_ModelSolve.html): the sense of the equation (`=e=`, `=g=`, `=l=`, `=n=`) does not change `F`. It must only agree with the bounds:

| Bounds of the variable | `=n=` | `=e=` | `=g=` | `=l=` |
|---|---|---|---|---|
| lower only | yes | yes, may be redefined | yes | error |
| upper only | yes | yes, may be redefined | error | yes |
| none | yes | yes | yes | yes |
| both, or fixed | yes | yes, may be redefined | yes, may be redefined | yes, may be redefined |

- A row is *redefined* if the solution satisfies the complementarity but not the equation as written; `m.numredef` counts these rows.
  The listing marks them with `REDEF` and counts them in its report summary, the Python result lists their row numbers in `redefined`, and the log and the message of the solve name up to three of them, without those whose variable is fixed. **To find every affected market, look for `REDEF` in the listing.** Such a solution is right, but often not the one that is meant: with a small lower bound on every price, for example, a market need not clear if its price is at the bound. To find it, change the start or the bound. If the row is meant, write `=n=`.
- The Rust engine searches once more from the start if an `=e=` row whose variable is not fixed is redefined. If it finds a solution in which all `=e=` rows hold, it returns that one. Otherwise the first one stays, and a solve that starts from its result with the same open rows searches only briefly. If one row is meant to be redefined, as with a wage floor that binds, the engine does not correct a second row that is open by mistake: there is no solution in which all `=e=` rows hold. Look at every row marked `REDEF`.
- `supply.. 10 =l= price;` with a nonnegative `price` needs the flipped equation, `Model m / -supply.price /`.
- `- eq` removes an equation, matched or not. `-eq.var` never does: it adds the flipped equation, and is an error if the list already contains `eq`. Write `/ m1 - eq, -eq.var /` to flip an equation of `m1`.
- `e.x` matches `e(k)` with `x(k)`. Several equations may share a variable (`e.x, f.x`) if no column gets two rows. A matched row whose column does not exist is an error, also if the variable appears in no equation of the model.
- Fixing a variable obviates its row. With `m.holdfixed = 1` both leave the model.
- What is not matched must be `=e=` rows and as many free variables. Bounded variables must be matched or fixed. For marginals, OpenGAMS pairs these rows in model order with free columns in variable declaration and label entry order.
- After the solve, `x.m` is `F` of the row of `x`, and `e.m` the level of the variable of `e`. The model status is `1 Optimal`; without a solution it is `5 Locally Infeasible` (not a proof) or, after a limit or if nothing can be concluded from a point that violates the model, `6 Intermediate Infeasible`.
- `model.objVal` reports the infinity norm of [PATH’s generalized minimum map](https://www.gams.com/latest/docs/S_PATH.html), the difference between the variable levels and the projection of `x - F(x)` onto the bounds. Missing or nonfinite data and an unverified zero give `NA`. An MCP still has no objective function.
- OpenGAMS checks the unscaled model. Variables must be within their bounds exactly. A row counts as zero if its residual is within 1e-6 and a local slope predicts that a step of at most 1e-6 (or 1/1000 of the variable's range, if smaller) could offset the residual. Residuals use interval arithmetic with up to 128 digits on the equations as written. Slopes use floating-point arithmetic.
- When a nonzero row passes only because its variable is close to a bound, OpenGAMS checks every active equation with all such variables at their bounds. Each equation must have a value or a finite limit there. For example, `p*log(p)` tends to zero and `p**(-0.5)` diverges. The limit check approaches the bounds together at equal distances. It cannot establish every limit, and it can reject a candidate when the expansion is inconclusive.
- **Known scaling limit.** As in 0.6.2, a row that already counts as zero does not by itself trigger the bound check. For example, `1e-13*(1/p-1) =e= 0` can pass at `p = 5e-7` even though its only solution is 1. A small residual and a steep slope also occur at genuine small positive solutions. If a price looks suspicious, rescale the equation so a meaningful discrepancy exceeds the tolerance (here, use `1/p =e= 1`) and solve again.
- If the interval does not settle whether a row holds, the status is `7 Intermediate Nonoptimal`, or 6 if the computed values are off by more than the tolerance. That happens if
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
| `display`, listing and JSON output: entry order of the labels, spelling of the first occurrence, layout of the GAMS User's Guide | Supported | `tests/test_output_like_gams.py`. Long explanatory texts are not wrapped; displays come after all solve reports in the listing | — |
| Binary `.gdx` version 7, read (compressed or not) & write, pure Python | Supported | `tests/test_m3_binary_gdx.py` (other GDX versions raise an error), `tests/test_m6_scenarios.py` (acronym values) | [#12](https://github.com/star-boy-95/opengams/issues/12) |
| Built-in `gdxxrw` in `$call` and `execute` for `.xlsx`, `.xlsm` and read-only `.xls` (`pip install "opengams[excel]"`) | Supported | `tests/test_m3_excel.py`, `tests/test_m3_integration.py` (see the notes below) | [#13](https://github.com/star-boy-95/opengams/issues/13) |
| `invert`: `executeTool 'linalg.invert i a inva'`, with `gdxIn=` and `gdxOut=` or without, and `execute 'invert in.gdx i a out.gdx inva'` | Supported (Rust engine) | `tests/test_m3_integration.py`. The inverse of a square matrix, as for the Leontief inverse of an input-output table. It is part of the engine and needs no `--allow-exec`. See the [example](#programs-that-opengams-replaces). A matrix without an inverse stops the run, before a later test of `errorLevel`. Not at compile time (`$call`, `$callTool`). For other matrix tools use embedded Python code with `numpy.linalg` | — |
| Excel formulas saved without a result (as `openpyxl` and GAMS Connect write them): `+ - * / &`, comparisons, 1D/2D references across sheets, `IF`, `AND`, `OR`, `NOT`, `SUM`, `AVERAGE`, `MIN`, `MAX`, `SUMIF`, `SUMIFS` (exact, comparison operators, wildcards), `INDEX`, `MATCH` (exact match, `match_type=0`), `VLOOKUP` (exact match), `HLOOKUP` (exact match), `ABS`, `ROUND` (half-away-from-zero, positive/zero/negative digits), `SUBSTITUTE`, `ADDRESS`, `COLUMN` | Partly Supported | `tests/test_m3_excel.py`. Computed when read. Approximate lookups, circular references, non-finite results, mismatched `SUMIF` shapes, unsupported functions, and any formula depending on them give a diagnostic. With both corners of the range given, an unresolved formula that a value of the table needs stops the import. In an open-ended range it reads as blank with a warning. Excel errors propagate; stored results are used as they are. This is `gdxxrw`; the readers of [GAMS Connect](#gams-connect) have their own rules | [#17](https://github.com/star-boy-95/opengams/issues/17), [#51](https://github.com/star-boy-95/opengams/issues/51) |
| Embedded Python API (`gams.get`, `gams.set`, `gams.db`, `gams.ws.add_database_from_gdx`, `gams.wdir`, `gams.printLog`, `os.environ`) | Supported | `tests/test_m3_embedded.py`, `tests/test_m3_integration.py` (label numbers, new control-API symbols and `gams*` imports other than the two below raise an error) | [#14](https://github.com/star-boy-95/opengams/issues/14) |
| `gams.transfer` in embedded Python: `Container` (`read`, `write`, `addSet`, `addParameter`, `addAlias`), `Set`, `Parameter`, `Alias`, `SpecialValues`. Records are lists, tuples, dicts or DataFrames; pandas is optional. Changes made in `records` change the symbol | Partly Supported | `tests/test_p1_manage_workflows.py` (variables, equations, domain forwarding and everything else raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| GAMS Connect: agents for CSV, GDX, Excel and GAMS, `Projection`, `Filter`, `LabelManipulator`, `PythonCode` | Supported | `tests/test_p3_solvelink_connect_options.py`, `tests/test_p1_manage_workflows.py`, see [GAMS Connect](#gams-connect) (other agents and options raise an error) | [#19](https://github.com/star-boy-95/opengams/issues/19), [#21](https://github.com/star-boy-95/opengams/issues/21) |
| Latin hypercube samples from input files of Sandia's LHS, in place of `lhs.exe` | Supported | `tests/test_p1_manage_workflows.py`, see [Programs that OpenGAMS replaces](#programs-that-opengams-replaces) | [#19](https://github.com/star-boy-95/opengams/issues/19) |
| Python Modeling API (`opengams.api`), CLI, Local Studio & MIRO | Supported | `tests/test_opengams.py`, `tests/test_audit_regressions.py` | — |

### GDX and OGDX files

- **`$gdxin`, `$gdxout`, `$load*`, `$unload`, `execute_load`, `execute_loaddc`, `execute_unload`, `execute_loadpoint`**: As in the [GDX guide](https://www.gams.com/latest/docs/UG_GDX.html), `execute_unload` writes all fields of a variable or equation even if a suffix such as `.l` is given. Read and write binary **GDX version 7** in pure Python (no external GDX library needed). Files ending in `.json` use human-readable **OGDX JSON**.
- Without a symbol list, `execute_load` and `execute_loaddc` load nothing and log a reminder. `execute_loadpoint` still loads matching variables and equations.
- **Domain projection & renaming**: Supports `a=b`, `a<b.dim1`, `a<=b`, fields (`p=x.l`), and universe loads (`a=*`).
- **`$loadR` and `$loadDCR` of a domain set** are an error without `$onMultiR` if another symbol would keep records over removed elements. GAMS refuses every such load, also if no records are lost; a notice of the Rust engine says so then. With `$onMultiR` these records are removed, also if the domain set is a singleton set (Rust engine; the Python engine refuses the data statement and keeps the records after a load or `$clear`).
- **Implicit sets**: `p(s<)` fills `s` only at compile time. At execution time, load the set explicitly or use its existing elements. An explicit `execute_load` or `execute_loaddc` target cannot be an alias, a protected external input or the domain of a symbol with data.
- **Labels**: As in GAMS, `A` and `a` are the same label, but `Ä` and `ä` are two different ones.

Which values come back when data is written and read again:

| Way | `NA` | `UNDF` | `EPS` | `+INF`, `-INF` | Acronyms |
| --- | --- | --- | --- | --- | --- |
| GDX (`execute_unload`, `$unload`) and OGDX JSON | yes | yes | yes | yes | yes, by name; `$unload` of one is an error |
| Connect: `GDXWriter`, `GDXReader` | yes | yes | yes | yes | error |
| Connect: CSV and Excel, with `valueSubstitutions` | yes | yes | yes | yes | error |
| Connect: `CSVReader` without `valueSubstitutions` | left out, with a warning | error | error | error | error |
| Connect: `PandasExcelReader` without `valueSubstitutions` | error | error | error | error | error |
| `gdxxrw` | yes | yes | yes | yes | names with `acronyms=1` |
| Embedded Python: `gams.get`, `gams.set` | yes | yes | 0, unless `gams.epsAsZero = False` | yes | yes |
| `gams.transfer` | yes | yes | 0, unless `eps_to_zero=False` | yes | error |
| Python API: `param_overrides`, `save_ogdx`, `load_ogdx` | yes | yes | yes | yes | yes |

The two zeros for `EPS` are the defaults of GAMS. `gams.get` shows `UNDF` as 1e300 and `EPS` as 5e-324, as GAMS does, so `gams.set` reads these two numbers as `UNDF` and `EPS`.

`CSVReader` counts `NA` as a blank cell. `NA: NA` therefore has no effect; `.nan`, which stands for blank cells, keeps such records (and turns cells that are really blank into `NA`, too):

```yaml
- CSVReader:
    file: p.csv
    name: p
    indexColumns: 1
    valueColumns: 2
    valueSubstitutions: {.nan: NA, UNDEF: UNDEF, EPS: EPS, INF: INF, -INF: -INF}
```

- **OGDX files of OpenGAMS 0.4.2 and older** hold less: `null` stands for both `NA` and `UNDF` and is read as `NA`. Acronyms are numbers (1e301 for the first, 2e301 for the second) and are assumed to be declared in the same order in the reading program; other numbers of 1e301 and more are an error, because these files do not tell them from acronyms. `EPS` in variables and equations, bounds of equations, `.scale` and set texts are missing. Labels such as `Ä` were stored as `ä`.
- **OGDX files of other programs** need every entry that OpenGAMS writes: `domain` and `elements`, `values` or `records` of each symbol, the `type` of a variable, and in each record `key` with `value`, or with `level` and `marginal`, and for variables `lower` and `upper`.

### GAMS Connect

`PandasExcelReader`, `RawExcelReader` and `gdxxrw` read old `.xls` files with [xlrd](https://xlrd.readthedocs.io/en/latest/). For these files, dates in a table are ISO labels or numeric serials in the workbook’s 1900 or 1904 date system. `RawExcelReader` uses Julian dates. Only saved formula results are available. Use `.xlsx` for new output.

Embedded `Connect:` blocks at compile time and at execution time, and `ConnectDatabase` in embedded Python (`gams.connect`, `gams_connect.connectdatabase`). Written from the public documentation; no pandas or PyYAML.

| Agent | Options |
|---|---|
| `PandasExcelReader` | `file`, `symbols`: `name`, `range`, `rowDimension`, `columnDimension`, `type`, `valueSubstitutions`, `multiColumnBlankRow` |
| `GAMSWriter` | `symbols`: `name`, `newName`; `writeAll`, `mergeType`, `domainCheckType`, `duplicateRecords` |
| `GAMSReader` | `symbols` (all by default): `name`, `newName` |
| `GDXReader`, `GDXWriter` | `file`, `symbols` (all by default): `name`, `newName`; `readAll`, `writeAll`, `duplicateRecords` |
| `CSVReader` | `file`, `name`, `type`, `indexColumns`, `valueColumns`, `header` (also several rows), `names`, `autoRow`, `autoColumn`, `stack`, `skipRows`, `indexSubstitutions`, `valueSubstitutions`, `fieldSeparator`, `decimalSeparator`, `thousandsSeparator`, `quoting` (0, 1, 3) |
| `CSVWriter` | `file`, `name`, `header`, `setHeader`, `unstack` (one dimension), `skipText`, `valueSubstitutions`, `fieldSeparator`, `decimalSeparator`, `quoting` |
| `Projection` | `name`, `newName`, `aggregationMethod`, `asSet`, `text`; *`asParameter`* |
| `Filter` | `name`, `newName`, `labelFilters`: `dimension`, `keep`, `reject`, `regex`; `valueFilters`: `attribute`, `rule`, `ruleIdentifier`, `rejectSpecialValues` |
| `LabelManipulator` | `case`, `code`, `map` or `regex`, each with its options; *`prefix`*, *`suffix`*; `dimension`, `symbols` (all by default): `name`, `newName`, `dimension` |
| `PythonCode` | `code`, with `connect.container`, `instructions` and `gams` |
| `RawExcelReader` | `file`, `mergedCells`, the names (`sName`, …, `vfName`) and `sheetLabel`, `rowLabel`, `columnLabel` |
| *`RawExcelWriter`* | the same without `mergedCells` |
| `ExcelWriter` | `file`, `symbols`: `name`, `range`, `columnDimension` |
| `PandasExcelWriter` | `file`, `symbols`: `name`, `range`, `rowDimension`, `toExcelArguments: {merge_cells: False}` |

- The names in italics are extensions: GAMS has no such agent or option.
- The YAML subset has block and flow collections, quoted and plain text, literal blocks (`|`), numbers and comments. Anchors, tags, `>` and flow collections over several lines are errors.
- All symbols of a block are stored, or none, and an agent that fails leaves the Connect database as it was. A file is written completely or not at all, but files that earlier agents wrote stay. `GAMSWriter` takes either `writeAll: True`, which skips symbols that the program does not declare, or a list of `symbols`, where an undeclared one is an error. Without `mergeType`, `$onMulti[R]` decides at compile time; at execution time records are merged, as with `gams.set`.
- With `columnDimension: 0` the range starts with a header row, which is skipped, and with `rowDimension: 0` with an index column. A blank row label repeats the one above. A record without a value is left out; `valueSubstitutions: {.nan: …}` keeps it, also in a column that has only a header.
- Where pandas would guess, reading stops with an error that names the cell: text, truth values, dates, Excel errors and numbers that are not finite in place of a number, data below a blank column label, repeated records, and formulas that OpenGAMS cannot compute.
- The Excel writers change only the cells they fill. `ExcelWriter` and `PandasExcelWriter` only write parameters with labels in rows and columns.
- Labels that differ only in case are the same record. An agent that would produce a record twice stops: GAMS keeps both until they are written. With `asSet`, a `Projection` of a list of scalars leaves out parameters that are 0. A `Projection` that drops an index of a parameter needs an `aggregationMethod`, and `duplicateRecords` has nothing to do. `NA` and `UNDEF` make a sum or mean `NA` or `UNDEF`; pandas leaves them out.
- `CSVReader` treats the same texts as missing as pandas (`NA`, `null`, an empty field, …) and stops at any other text, and at numbers that are not finite, unless `valueSubstitutions` replaces it, as in `{EPS: EPS, INF: INF}`. The three separators must differ. With a `thousandsSeparator`, groups must have three digits: `1.25` is an error if `.` separates thousands, not 125.
- The `rule` of a `Filter` may only compare and compute with numbers; it is not run as Python. That of `LabelManipulator: code` is.
- `connect.container` holds the sets and parameters; variables and equations have to be projected first. `gams.set` and changes of the environment are errors in the `PythonCode` of a Connect block.
- `RawExcelReader` stores dates as Julian dates, and stops at Excel errors, times without a date and formulas without a result. `RawExcelWriter` writes the texts of `vs` and the numbers of `vf` to the sheets that `ws` names, and does not use `vu`. Nothing is written if a sheet has two names or two records are the same cell, as `R1` and `R01` are.

### Programs that OpenGAMS replaces

With `--allow-exec`, these commands in `$call`, `execute` and `put_utility` do not start the program they name:

- `gdxxrw`: see above.
- `gams model.gms --x=1 o=run.lst`, with any folder and also as `%GAMSEXE%`: runs OpenGAMS as a separate process with `--allow-exec`, in the folder of the caller. The listing goes to `model.lst` unless `output` is given, also when the run fails. `curdir`, `scrdir`, `optdir`, `libincdir` and `user1`–`user5` are passed on, options about the log and the listing have no effect, and any other option is an error.
- `lhs.exe input.txt`: draws the sample in-process, reproducibly for a given `LHSSEED`, but not with the numbers of `lhs.exe`. `LHSOBS`, `LHSREPS`, `LHSPVAL`, `LHSOPTS`, `CORRELATE` and restricted pairing work as in the manual (Sandia report SAND2004-2439), and so do the uniform, loguniform, normal, lognormal, triangular and exponential distributions with their truncated and bounded forms. In `TRUNCATED NORMAL` the limits are quantiles, in `BOUNDED NORMAL` values. `LHSOUT` must name a `.gms` file; reports are not written.
- `type a > b`, on systems where the shell has no such command.

Without `--allow-exec`, the Rust engine computes the inverse of a matrix, as for the Leontief inverse. Give the output parameter a value before the tool, since the check before the run does not see that the tool fills it:

```gams
set i / food /;
parameter a(i,i) / food.food 2 /, inva(i,i);
inva(i,i) = 0;
executeTool 'linalg.invert i a inva';
display inva;
```

It shows 0.500.
