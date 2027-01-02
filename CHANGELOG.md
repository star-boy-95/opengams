# Changelog

All notable changes to **OpenGAMS** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **No wrong optimum with tiny costs (Rust engine).** With costs below 1e-4, and mostly below 1e-8, HiGHS, Clarabel and the built-in simplex method could report `1 Optimal` for a point that is not the minimum. The allowed gap of the check now follows the size of the costs. Where no proof is found, the result is `7 Intermediate Nonoptimal`; with Clarabel this also takes the status from some results that were right. Such small prices and reduced costs are no longer reported as 0 ([#232](https://github.com/star-boy-95/opengams/issues/232)).
- **A small price next to a very large coefficient** is no longer reported as 0 by Clarabel.
- **A very large exponent** in an internal exact number now gives no value instead of stopping or wrapping around.

## [0.8.1] - 2027-01-02

**Please update if you solve `NLP`, `DNLP` or `QCP` models, or relaxed `RMINLP` or `RMIQCP` models, with an objective in the Rust engine.** Version 0.8.0 could report `2 Locally Optimal` for a model that has no minimum. All changes are for the Rust engine unless the entry says otherwise.

### Fixed

- **No wrong optimum where the objective only flattens out.** `min z` with `z =e= exp(-x)` has no minimum, because `z` falls forever. 0.8.0 reported `2 Locally Optimal` from most starts. After a solve of an `NLP`, `DNLP`, `QCP`, `RMINLP` or `RMIQCP`, a second and independent check now looks only at the model as written and at the levels, not at what the solver says. Solves by Clarabel keep their own proof instead. It can withdraw `2 Locally Optimal`, never grant it. The result is then `7 Intermediate Nonoptimal`, or `6 Intermediate Infeasible` if the levels violate the model. A solve that ended with 7 in 0.8.0 can now end with 6 for the same reason. **If a model that ended with 2 now ends with 7, see [what the model status means](docs/GETTING_STARTED.md#what-the-model-status-means).** A result that stops just short of the optimum loses the 2 as well; among the published programs we test, this happens in 8 solves of one climate model. In rare cases the check withdraws a 2 that was right, because it cannot prove it; the levels stay the same. If the check cannot be finished, for example for lack of time, the 2 stays and the solver message says so. Some rare models still get a wrong 2, as they did in 0.8.0: where an equation with very large numbers only reports a value ([#224](https://github.com/star-boy-95/opengams/issues/224)), one form with the built-in solver ([#222](https://github.com/star-boy-95/opengams/issues/222)), and some nonconvex quadratic models ([#226](https://github.com/star-boy-95/opengams/issues/226)).
- **Tiny objectives in `QCP` models with Clarabel.** With an objective of about 1e-10, a point could be confirmed although its objective was about 50% too high. `LP` models with `option lp = clarabel;` still have this fault ([#223](https://github.com/star-boy-95/opengams/issues/223)). The automatic choice does not use Clarabel for them.
- **`$declareAndLoad` (both engines)** loads a set that is its own domain, as `i(i)`, and a set over an alias of `*`, also if the set is declared before.

### Changed

- **Models that are solved again and again take less time**, such as recursive-dynamic CGE models. The engine keeps the structure of the equations between the solves of a loop and updates only the numbers. A loop in which other numbers are zero at every solve gains nothing from this and can take about 10% longer than with 0.8.0. The Ghana baseline of MANAGE (36 years, 39 solves) took 83 seconds with 0.8.0 and takes 53 seconds now, on the same computer.
- **Large `QCP` models** with more than 500 equations try Clarabel first with the automatic solver choice. Its solution counts only if it is proven; otherwise IPOPT solves the model as before. To skip this step, name the solver: `option qcp = ipopt;`.

### Added

- **OpenGAMS in the browser, for testing.** The folder `web` of the source code has a page that runs models in Chrome without installation and, after the first visit, without internet. It is not part of the packages on PyPI. See [OpenGAMS in the browser](docs/BROWSER_WASM.md).

## [0.8.0] - 2027-01-01

**OpenGAMS now runs programs in the Rust engine by default.** `pip install --upgrade opengams` installs it on Windows, macOS and most Linux systems ([which computers](docs/GETTING_STARTED.md#which-computers-get-which-engine)). The commands are the same, and most models run without a change. If Rust lacks something, OpenGAMS switches to the Python engine where it is safe to start again, and says so. To go back, set `OPENGAMS_BACKEND=python`. The [Rust engine guide](docs/RUST_ENGINE.md) lists the differences and the [known limits](docs/RUST_ENGINE.md#known-limits).

**Check these points before you compare results with older versions:**

- **Model status 6 and 7 (both engines).** A 7 now means that the levels satisfy the model within its tolerances, but the result is not confirmed. Where a search would otherwise end with 7, the status is now 6 if the point violates the model or if there is no point. Before, it was 7, and a program that tests `m.modelStat = 7` could go on with wrong levels. See [what the model status means](docs/GETTING_STARTED.md#what-the-model-status-means).
- **Fixed variables end at their fixed value (both engines).** With `m.holdfixed = 1`, `x.fx = 42; x.l = 10;` and a solve, `x.l` stayed at 10. Models that copy levels from year to year went on with a wrong value. After a solve without a solution, the other levels are no solution either: see [levels after a solve](docs/FEATURE_SUPPORT.md#levels-after-a-solve).
- **Options of the GAMS call take effect (both engines).** `--gams-arg optcr=0.1` and others were ignored without a message. They can now change a result.
- **Optima in small units and in late years (Rust engine).** Levels that count little in the objective could be wrong with status `2 Locally Optimal`, such as consumption in late years of a growth model. **Solve a model with an objective again if its quantities are below about 1e-3, if its objective is very small, or if its late periods are heavily discounted.** If you are still in doubt, solve it in other units too and compare. See the entry under Fixed.
- **Dates from Excel for Mac (both engines).** A date in a workbook with the 1904 date system now gives its own serial: 44196 for 1 January 2025, before 45658.

### Added

- **Newton's method for equation systems (Rust engine).** Where the equations of a model determine every variable, as in most CGE models (`CNS`, `MCP`, and `NLP` with a dummy objective), and the usual solvers find no solution, the Rust engine now uses the one that Newton's method finds. This solves models that were left open until now. An `NLP` with a dummy objective can now also keep the redundant equation of Walras' law in more cases; it ended with `14 No Solution Returned`. A `CNS` still needs as many equations as free variables. A model that the usual solvers solve keeps exactly that solution, also if it has several. Every solution goes through the same checks as before. To skip this step, name the solver: `option nlp = ipopt;`. Then OpenGAMS only corrects a point that has shrunk to nearly 0 or is too rough.
- **Optimization models with redundant equations (Rust engine)**, such as growth models with accounting identities, ended with `14 No Solution Returned` if they had more equations than free variables. The engine now leaves out the equations that follow from the others and checks the solution against all of them. The equations left out get the marginal 0, and the solve message gives their number. If equations contradict each other, there is still no solution.
- **Equations of an `MCP` that do not hold are shown (both engines).** An equation need not hold if its variable is at a bound; GAMS calls it redefined. The listing marks every such row with `REDEF`. The log and the solve message name up to three, without those whose variable is fixed. In Python, `SolveResult.redefined` lists the row numbers. See the [MCP rules](docs/FEATURE_SUPPORT.md#mcp-rules).
- **`ifthen` with variables in its condition (Rust engine)**, as in `t =e= ifthen(y > 100, 0.5*(y - 100), 0);`, in `DNLP` models. The result can depend on the starting levels: see the [feature list](docs/FEATURE_SUPPORT.md#3-built-in-functions--semantics).
- **Older Excel files (both engines).** With `pip install "opengams[excel]"`, `gdxxrw` and the Excel readers in Connect read saved values from `.xls` workbooks. Use `.xlsx` for output.
- **GDXXRW (both engines).** `acronyms=1` carries acronym names between Excel and GDX. Missing output folders are created, and `trace 2` works like `trace=2`. More than one input or output file is an error.
- **Clarabel (Rust engine)** needs no other package: `option lp = clarabel;` and `option qcp = clarabel;`, for `LP`, `RMIP` and convex `QCP`.
- **Names of other solvers (Rust engine).** A solver that GAMS offers for several model types may be named for each of them, as in `option lp = conopt, nlp = baron;`. OpenGAMS uses its own solver and prints a notice.
- **Macs with an Intel processor** (macOS 11 or newer) also get the Rust engine and a ready-made IPOPT.
- **The inverse of a matrix (Rust engine)**, for example for the Leontief inverse: `executeTool 'linalg.invert i a inva'` ([example](docs/FEATURE_SUPPORT.md#programs-that-opengams-replaces)).
- **`MINLP` and `MIQCP` without IPOPT (Rust engine).** The built-in solver now solves them alone, as in the Python engine. The Rust engine of 0.7.3 stopped with an error.
- **Functions (Rust engine):** `beta`, `logBeta` and `logit`, also with decision variables. The calendar functions `gyear`, `gmonth`, `gday`, `ghour`, `gminute`, `gsecond`, `gmillisec`, `gleap`, `jdate`, `jtime` and `jstart`, for known dates and times only.
- **Language (Rust engine):** `$gdxLoadAll file` loads every declared symbol that the GDX file has. `e(a(i,t+1))..` and `p(a(i,t+1)) = ..` accept a lag or lead in a set filter. `%gams.jt%`, `%gams.ide%`, `%gams.ps%` and `%gams.pw%` have their documented defaults.

### Changed

- **Command-line options (both engines).** The program can change an option that the call sets. If an option is given twice, also by its short and its long name, the last value counts. An unknown option stops the run unless the program reads it with `%gams.name%`. Options without an effect give a notice, and `save` and `restart` are errors. See [change data for one run](docs/GETTING_STARTED.md#change-data-for-one-run).
- **Folders (both engines).** `curDir`, `cDir`, `workDir` and `wDir` select the folder from which a run reads its files; `workDir` counts before `curDir`. Before, only `curDir` did, and otherwise the files beside the program were read without a message. In Python, `base_dir` selects the folder. A warning says so if you pass one of the others there.
- **Scenario inputs (both engines).** `--param` names are checked before the first statement runs, so a typing error stops the run before a solve.
- **Excel (both engines).** If you give both corners of the range, a formula that a value of the table needs stops the import if it has no saved result and cannot be computed. Notices name skipped amounts, empty tables, rows after a gap, and occupied cells in the output range that are cleared because the new table does not fill them. A notice does not stop the write.
- **Listings and JSON (both engines).** Lines from an included file show their origin in brackets, as in `[m.gms:5]`. JSON has `source_file` and `source_line` as well. Programs that read listings may need a change.
- **Mistakes are found earlier (Rust engine).** Many wrong names, indices and models stop the run before its first statement, as in GAMS, also in branches that never run. See the [feature list](docs/FEATURE_SUPPORT.md#3-built-in-functions--semantics).
- **`.scale` of a binary or integer variable is an error (Rust engine)**, as in GAMS. It changed the branching priority. Use `.prior`.
- **`not` of a missing value is an error (Rust engine)** where the result depends on it, because the documentation and published results of GAMS contradict each other. Test with `mapVal(x) = 5` for `NA` and `mapVal(x) = 4` for `UNDF` first.
- **`power(x,0.5)` in an equation is an error (both engines)**, as in GAMS: the exponent has to be a whole number. Write `x**0.5`.
- **Equations without variables (Rust engine).** One in which every variable cancels, as `x(i,i) =e= x(i,i)`, no longer counts in `m.numEqu`, as in GAMS. If its two sides differ by more than `tolInfeas`, a warning names it, since GAMS stops there. It stays in the model, unless `holdFixed` removes it.
- **Singleton sets and `$onMultiR` (Rust engine).** If the element of a singleton set is replaced, the symbols over this set lose their records of it, as in GAMS.
- **Notices where GAMS stops (Rust engine):** for `$loadR` of a set that is the domain of another symbol, without `$onMultiR`, and for labels that embedded code adds while the program runs.
- **Smaller differences (Rust engine).** A comment line inside a continued `$macro` is an error; it became part of the macro. A symbol that `execute_unload` lists twice is written once.
- **Clearer messages (Rust engine).** They name the equation if rounding prevents a confirmation, if redundant equations contradict each other, or if a linear equation cannot hold within the bounds. They say what to write instead of `$sysinclude`, MPEC, EMP, `sos` and `semicont` variables, `.stage` and `solveOpt = replace`.
- **Less time and memory for listings (Rust engine)**, since the engine writes them itself. See [whom it helps](docs/RUST_ENGINE.md#whom-it-helps).
- **Running times.** Most programs finish sooner than with the Python engine, the default in 0.7.3. If you used the Rust engine of 0.7.3, some models take longer, because the engine checks more and tries to improve the optimum: DICE 2016 and PyDICE take more than twice as long. See the [table](docs/RUST_ENGINE.md#whom-it-helps).
- **Large nonlinear models (Rust engine)** may use half of the free memory. Before, a fixed limit refused them on every computer.
- **Messages while the program runs (Rust engine).** Text from `$log`, `put_utility 'log'` and external commands appears at once. What embedded Python prints appears when its block ends.
- **For Python programmers (Rust engine).** Supported `ipopt_options` reach IPOPT. A `solve_callback` works together with solves in the background. Results have the fields `degenerate` and `rejected`. A solver added with `DEFAULT_REGISTRY.register` makes the program run in Python if the program names it.
- Both engines refuse the IPOPT option `dependency_detector`, since IPOPT 3.14 can crash with it.

### Deprecated

- `GAMSRuntime.run_program` works only with the Python engine and will be removed together with it. Use `run_source` with the text of the program.

### Fixed

**Results**

- **Optima that depend on the units of the model (Rust engine).** Solvers stop when the objective hardly changes. If everything is small, or a quantity counts little in the objective, levels could be wrong with status 2: consumption in late years of a growth model by more than 1 %, exports of a CGE model in very small units by 0.3 %. In large units, such as single dollars, the same models often had no answer. The engine now tries to improve such a point and checks it in the units of the model. Status 2 is still a numerical test and no bound on the error. It withdraws status 2 if an equation is off by more than a thousandth of its own terms. A model with several optima can end at another one than before. See [what an optimum promises](docs/FEATURE_SUPPORT.md#lp-and-mip-results) and the [known limits](docs/RUST_ENGINE.md#known-limits).
- **Markets that do not clear (Rust engine).** With a small lower bound on every price, an `MCP` could end with a price at its bound and its market far from clearing. That solves the `MCP`, but is not the economy that is meant. The engine now searches once more for a solution in which every `=e=` equation holds, and returns it if it finds one. A price floor or a quota that is meant keeps its solution.
- **Equation systems in large units (Rust engine)**: `CNS`, `MCP` and `NLP` with a dummy objective. With values of about 1e8 or more, for example a budget in dollars, rounding alone can miss the tolerance of 1e-6. The engine found the solution, did not confirm it, and often searched on until the time limit. It now computes the solution to more digits and checks the equations there, with the same tolerance.
- **More equation systems are solved (Rust engine):** gravity models started at 1, `MCP` models with several hundred periods in which a bound binds for a while (such as an interest rate at zero), spatial price equilibria in single units, and CGE models in large units with a check variable for Walras' law.
- **Levels at a bound (Rust engine).** After a nonlinear solve, a level at the bound 0 could be `4e-9` or `-5e-11`, so that a condition such as `$x.l(i)` saw a value. It is now exactly the bound.
- **Convex models with several optima (Rust engine)**, such as the dual of an entropy model, could end with status 7 although the solution was right. More of them are confirmed.
- **Equation systems in very small units (Rust engine)**: `MCP`, `CNS` and `NLP` with a dummy objective. The check of a solution allows an absolute error of 1e-6. If quantities are about 1e-8, a start that was 10 % off, or the default start 0, could pass and was returned unchanged. The Rust engine now moves such a point to the solution next to it. If it finds none and an equation is off by more than a thousandth of its own terms, it gives no verdict. This also works without a fixed price level, where one equation repeats the others; the level then usually stays where it is. The Python engine still returns the start as solved.
- **Economies that shrink to nothing (Rust engine)**: `MCP`, `CNS` and `NLP` with a dummy or a fixed objective. If no price is fixed, or if the equations also hold where all quantities are 0, a search could end where every value is nearly 0. There any point passes the check, and wrong relative prices or quantities were returned as solved. The engine now looks for the solution at the level of the start, also if only one region or sector has collapsed, and also if you name the solver. If it finds none, the model ends with status 7, and the message says what to do: fix one price, or give lower bounds or a better start. A solution that is really 0 stays.
- **Economies whose accounts do not balance (Rust engine)**: `MCP`, `CNS` and `NLP` with a dummy objective. If income and spending differ a little in the data and no price is fixed, the engine could report a point as solved in which the prices had fallen to their lower bounds. If equations are missed there, the status is now 7, and the message asks you to check the accounts first. A very small difference can still pass: see the [known limits](docs/RUST_ENGINE.md#known-limits).
- **Equations with very large numbers (Rust engine)**: a `CNS`, or an `NLP` with a dummy objective, could be reported as solved although an equation was missed, because a large value or coefficient in it, or in another equation, hid the error.
- **Variables of which only the sum or the difference counts (Rust engine)**, such as employment in two regions, or assets and debt. Two or more of them could end at huge values, and an equation was then missed although the status was 2. Such levels are now brought back closer to their starting levels. If that is not possible, the point is not confirmed. Where levels or coefficients are so large that terms of an equation reach about 1e16, no digits are left for the rest, and the equation can still be missed. Choose larger units, so that the numbers become smaller. This applies to `NLP`, `CNS` and `MCP`.
- **`power(x,n)` with `holdfixed = 1` (Rust engine)** stopped the program if `x` was fixed at a negative value. It now works.
- **Policy and debt models in decimals (Rust engine).** If a model minimizes squared gaps and its rates are written as decimals, the objective is tiny and the solvers can stop early. Interest rates with a lower bound, late years of a debt plan, or a fit to two moments could then be visibly wrong with status 2. They now come out as in percent, also if the model contains a stock that costs nothing and only has to be large enough.
- **Nonlinear models without IPOPT (Rust engine).** With the built-in solver, a fit in decimals could be reported as optimal with visibly wrong parameters, for example a fit to moments or impulse responses, or a Taylor rule. The search now goes on from there. If the engine cannot confirm the point, the model ends with status 7. Tables that have to balance are also solved if one balance follows from the others. [Install IPOPT](docs/GETTING_STARTED.md#1-installation) for estimation.
- **Points that are no local optimum (Rust engine)** are reported as one far less often. This concerned points where several solutions meet, as at zero with `x*y =e= 0`, `x*w =e= 0` and `y*w =e= 0`, and saddle points, mostly with `option nlp = auglag`. The check for a better point nearby now also works if quantities are in millions or in very small units. In models with more than 50 variables, a saddle point could also pass if a variable enters the model only in products with others. Some of these models now find the better point, others end with status 7.
- **Balancing an accounting matrix (Rust engine).** The balances of such a table depend on each other, and rounding decided whether IPOPT noticed. The Rust engine can now search again without the dependent equations. In our tests this removed a difference between processors. The new point goes through the same checks.
- **Regression and least squares (Rust engine)** with about 70 or more observations in one equation could end with status 7 although the point was right.
- **Linear models with very large variables or irrational coefficients (Rust engine).** In rare cases a wrong solution was reported as optimal, an unbounded model as solved, or a solvable model as infeasible. We found this only with models made up for tests. Such models now get the right status, or end with status 6 or 7. The Python engine can still call such an infeasible model unbounded: see [LP and MIP results](docs/FEATURE_SUPPORT.md#lp-and-mip-results).
- **Linear models with values of 1e8 or more (Rust engine)**, such as large balanced tables, could end with status 12. They are solved again.
- **Unbounded linear models with more than 250 variables (Rust engine)** often ended with status 7. They now get status 3 if the engine can prove it. A forgotten limit is a common cause.
- **Integer models with numbers of very different size (Rust engine).** Two faults of HiGHS 1.16.1 are corrected, which could crash the engine, give a wrong value or never end. With `option mip = highs`, a wrong optimum could also be reported as optimal. The Python engine uses `highspy`, which still has both faults.
- **`MIQCP` and `MINLP` models in large units (Rust engine).** With an objective of about 1e10 or more, rounding alone kept the engine from accepting any point. Such a model ended with status 6, or even with `5 Locally Infeasible`, although it has a solution, or with status 8 at a worse point. Such models are now solved: in our tests the right optimum had status 1. A search that finds no point no longer claims that there is none: status 10 needs a proof. If the objective seems to have no limit, the status is 7 and the message asks for bounds.
- **`NLP` models in large units (Rust engine without IPOPT)** are called `5 Locally Infeasible` only where the equations contradict each other at the last point. Before, a model with a solution could get this status.
- **`option cns = mcp;` (Rust engine)** did not confirm some right solutions if a fixed variable removed all variables from a nonlinear equation.

**Runs that stopped, or did not stop**

- **`resLim` now also holds if a solver does not look at the clock (Rust engine).** Such a solve is given up 10 to 60 seconds after `resLim`, with model status 14 and solver status 3. Waiting for a solver library that another solve uses is extra.
- **Several solves at once (Rust engine).** With `solveLink = 3` or 6, the time that a solve waits for IPOPT, which serves one solve at a time, no longer counts for its `resLim` or `m.resUsd`.
- **`iterLim` (Rust engine)** now counts the iterations of all searches of a nonlinear solve with an objective together.
- **Time limit of large equation systems (Rust engine).** A model without a fixed price could run for twice its `resLim` and then return no levels. It now ends near `resLim` and returns the levels that it has reached. They are not a solution.
- **A crash in a solver library no longer takes your finished work with it (Rust engine).** The message names the solve, and the listing, GDX and put files written so far stay. The exit code is 2.
- **Programs with many solves need far less memory (Rust engine)**: see [memory](docs/RUST_ENGINE.md#memory).
- **Growth models with a stock that only has to be large enough (Rust engine)**, such as `s(t) =g= 0.1*c(t)`, took 9 seconds for 100 years in 0.7.3, and longer plans reached the time limit. With IPOPT, 100 years now take 0.1 seconds and 500 years 1.5.
- A nonlinear model whose objective falls without end, but hardly, could take a minute. It now ends within seconds, without a claim (Rust engine).
- On Ctrl+C, OpenGAMS waits up to five seconds for the file it is writing. Later imports are no longer blocked if Ctrl+C comes during a `solve_callback` (Rust engine).
- MANAGE with the Rust engine gives a year that has failed twice one more attempt with stricter IPOPT settings, as with the Python engine.

**Reading programs and data**

- **A statement after a table without a semicolon is no longer lost (both engines).** `loop`, `if`, `scalars`, `alias` and others could be read as a row or as column labels. A keyword at the start of a line now ends the table, as in GAMS.
- **Imported values after `alias` statements without a semicolon (Python engine).** `alias(j,jj)` and `alias(k,kk)` on two lines made `k` an alias of `j`, and `$load x` then dropped all records of `x(k)`.
- **The solver that counts (Rust engine).** `option solver =` in the program counts more than `lp=` on the call, and the last statement counts. A notice names the solver used.
- **GDXXRW keeps the rest of your workbook (both engines).** A table that would change a part of an array formula, or a hidden cell of merged cells, is refused, and the file stays as it was. A table that does not fit into a range with two corners is refused too. With `merge` or `clear`, a range with labels but without room for the values is refused; such a write could change cells beside it. Records without a matching label in the range are left out with a warning. And a range that ends before the numbers is an error; the numbers beside it were read without a message.
- **Numbers in cells with a date or time format (both engines)** are read exactly. Before, 60 could become 59, and a very small number 0.
- **Labels that are in an Excel table twice (both engines)**: with `merge` or `clear`, only one of the two rows or columns gets the new number. A warning now names the label.
- A file `ipopt.opt` in the current folder no longer changes a solve in the Python engine. Use `ipopt_options` in Python instead.
- On Windows, `%sysenv.NAME%`, `$setenv` and `$dropenv` no longer depend on capital letters in the name (both engines).
- `$declareAndLoad` accepts a set that is its own domain in the file, and domains that are aliases of the universal set (Rust engine).
- If a `Model` statement fails, none of its models stay declared. Equations written to GDX from Python no longer have extra empty records (Rust engine).
- Warnings of the Rust engine go through Python's `logging` as warnings. Those for very small numbers after `$onDigit` and for a second `$else` were missing.

## [0.7.3] - 2026-12-30

This version corrects a check of linear and mixed-integer linear programs, and how the Rust engine reads environment variables. We found the first fault with solutions that we made up for tests, not in the run of a model. **You need not run any model again, except programs in the Rust engine that read a variable of the computer with `%sysenv.NAME%` or `$if setenv NAME`:** the engine did not see such variables, so `$if setenv` could take the wrong branch. The solver library `opengams-ipopt` stays at 0.6.5.

### Fixed

- When either engine corrects a solution to a linear or mixed-integer linear program, it now checks the allowed gap using the corrected objective value. A large starting value could make a worse solution look optimal.
- In the Rust engine, `%sysenv.NAME%` and `$if setenv NAME` now read environment variables inherited by the process. Restricted runs still block access to the process environment.

## [0.7.2] - 2026-12-30

This version corrects faults that we found by running models that other people have published. The most important one: IFPRI's standard CGE model now runs in the Rust engine. **You need not run any model again, except linear programs (`lp`) in the Python engine that ended with model status 6 or solve status 4:** some of them now find their solution. The solver library `opengams-ipopt` stays at 0.6.5.

### Fixed

- Rust engine: a term with the coefficient 0 is left out before it is evaluated, as in Python. With `holdfixed = 1`, a model such as IFPRI's standard CGE model stopped with "Division by zero in 0 ** -0.25".
- Rust engine: if a model asks for CONOPT, KNITRO or another solver that is not there, a small model that IPOPT cannot solve gets a second attempt with the solver of OpenGAMS, and the message names the replacement, both as in Python.
- Rust engine: optimal solutions of DICE and similar models are confirmed. They were rejected if a denominator held a constant without an exact binary value, such as `0.0133/9`, or if a power such as `x**1.8` had no second derivative at a bound of 0.
- When `<`, `<=`, `>` or `>=` encounters `NA` or `UNDF`, the error now explains how to check for missing or undefined data first. Equality and inequality still work as before.
- A `$macro` definition can continue on the next line with a backslash immediately after the closing parenthesis.
- `execute_unload` accepts fields such as `z.l` and `e.m` and writes the whole variable or equation, including its other fields. Repeated field selections write the symbol once.
- If a program aborts or encounters a runtime error, the screen and `--lst` file now show completed solves and displays before the error.
- When Python automatically selects simplex for a poorly scaled linear program and the solution fails its feasibility check, it now tries HiGHS if available. Both attempts share the time and iteration limits.

## [0.7.1] - 2026-12-30

This version makes the Python engine faster for large square systems (`cns`), such as the baseline of a CGE model. Results do not change. The solver library `opengams-ipopt` stays at 0.6.5.

### Changed

- The Python engine needs about a fifth less time than in 0.7.0 for the baseline of MANAGE for Ghana: 184 seconds instead of 227. That is still about 9 % more than the 169 seconds of 0.6.5, because solutions are checked more exactly since 0.7.0. The gain comes from checking large square systems with NumPy.
- `opengams-fast` is built with pyo3 0.30.1, the library that connects Rust and Python. GitHub lists two security notices for its older versions. They concern functions that OpenGAMS does not use, so 0.7.0 is not affected.

## [0.7.0] - 2026-12-30

This version adds an optional engine written in Rust that runs large models faster. Python stays the default. With `opengams run`, generated large models and a loop of 500 solves were 1.6 to 4 times faster than in Python 0.6.5, with about as much memory. Small models, one long solve and large tables without a solve gain little or take longer. It also corrects two faults in both engines. **Please run models again that balance a social accounting matrix with one balance equation for every account, or that returned an unexpected "infeasible" for such a table, and equilibrium models in which terms cancel almost completely.** In a complete MANAGE test for Ghana, all 114 solves in the Rust engine have the same status and values as in 0.6.5. The solver library `opengams-ipopt` stays at 0.6.5.

### Added

- **Optional Rust engine (`opengams-fast`).** A new engine written in Rust can run large models faster, while Python remains the default. Install it with `pip install --upgrade "opengams[fast]"`, turn it on with `OPENGAMS_BACKEND=auto` (or `rust`), and check which engine is active with `opengams doctor`. With `auto`, programs that use a feature Rust does not yet support switch back to Python with a message, unless an external command has already run or file changes cannot be undone safely. Ready-made packages cover 64-bit Windows, macOS 14+ on Apple processors, and Linux (x86-64 and ARM64, glibc 2.28+). See the [Rust engine guide](docs/RUST_ENGINE.md).

### Changed

- Square systems (`cns`) take longer to check in the Python engine, because the slopes of each equation are now computed exactly: about 30 % more time for the baseline of MANAGE for Ghana. The Rust engine needs 36 seconds for it, Python 225, and 169 in 0.6.5.
- `opengams solvers` shows the solvers of the engine that is switched on, and marks installed ones that work only with Python.

### Fixed

- **Equilibrium models (`mcp`) and square systems (`cns`)** could be reported as solved at a wrong point if terms cancel almost completely, as in `(1e16 + 1 - 1e16)*x`. The check allowed too large a remainder, because it used the rounded coefficient. It now uses the slope of the equation as written. In badly scaled models, where another variable has to move by only about 1e-8 to hide the error, this can still happen.
- **Balancing a social accounting matrix** could end with a wrong result in every version so far, above all if each account has its own balance equation: "locally optimal" far from the optimum, or "infeasible" for a table that can be balanced. One of these balances follows from the others, so their prices are fixed only up to a constant. IPOPT could return prices of 1e11 and more, in which the slope of the objective is lost to rounding. For models with linear equations and a separable convex objective, such as least squares, relative squares or cross entropy, OpenGAMS now looks for the optimum itself where that of IPOPT is not proven, and gives it if a duality gap proves it. This also solves many tables with large or very different cells that ended without a solution. In other models such a point gets model status 7 if smaller prices do not confirm it.
- A model with only linear equations beside its objective is called infeasible only if a linear program finds no solution either.

## [0.6.5] - 2026-12-30

This version corrects wrong results in rare models: a solution could be called optimal, or a model infeasible or unbounded, because rounding had changed a coefficient or a condition. **Models are concerned only if numbers in an equation or its condition cancel almost completely, if they use `minlp` with a very large objective, or if `auglag` or `bnb` is chosen or no other solver is installed.** The results of the 304 public models tested are unchanged, and in a MANAGE run for Ghana to 2050 all 114 solves are the same as in 0.6.4. The solver library `opengams-ipopt` is the same as in 0.6.1.

### Changed

- Checking the linear equations of large models takes less time where coefficients are plain numbers times 1 or -1.
- The error for `ifthen` with variables in its condition says what can be used instead.

### Fixed

- The shadow prices of a model with integer variables were `NA` if the search had used up `iterLim`, 100,000 iterations by default. The solve for the prices now has its own count.
- A line that becomes a comment when a `%variable%` is replaced, as `%off%$include x.gms` with `off` set to `*`, stopped with "Unexpected '*'". It is left out now, as in GAMS.
- `display a b, c;`, with a comma missing between two names, stopped with an error.
- Some models got a wrong result where numbers cancel almost completely, as in `(sqrt(2)*sqrt(2) - 2 - 1e-16)*x`. Rounding can change the sign of such a coefficient, and the solution was then checked with the rounded one: a wrong optimum, "infeasible" for a model that has a solution, or "unbounded" for one that is not. The check now computes such numbers with 60 digits. If that does not settle it, the solve ends with model status 7 and solve status 4, and a message says why. The same holds for nonlinear models if a tiny difference matters because of a large shadow price.
- If terms cancel in the condition of an equation, so that rounding decides whether it holds, as in `c$(sqrt(2)*sqrt(2) - 2 - 1e-16 > 0)..`, a solve still reported "infeasible" or "unbounded", or an optimum. It ends with model status 7 now. Compare with a small tolerance instead, as in `$(a - b > 1e-9)`. Ordinary conditions such as `$(0.01 + 0.02 > 0.03)` or `$(sum(i, share(i)) = 1)` are decided as before.
- The built-in solver `auglag` called a saddle point a local optimum in some models with more than 16 variables. It now looks for a direction that mixes several variables, and goes on from there. It also called a model without a solution "unbounded" if a point was feasible only within the tolerance.
- The built-in solver `minlp` reported model status 1 with a gap larger than `optCr` and `optCa` allow, if the objective is large, for example because of a constant. That is model status 8 now. In return, more models are proven optimal with `optCr = 0`.
- With `option mip = bnb`, a switch such as `y =l= 1e8*b` could stay off although `y` was a tiny positive number. Solutions of `bnb` now get the same additional check as with the automatic choice.

## [0.6.4] - 2026-12-29

This version corrects differences found by comparing OpenGAMS with published results of real GAMS for 70 public models. **Please rerun programs that use the shadow prices or reduced costs (`.m`) of models with integer or binary variables**: they were 0 in most cases, without a message. In a MANAGE run for Ghana to 2050, all results are the same as in 0.6.2; only the reported level of one emission equation has its constant on the other side. The solver library `opengams-ipopt` is the same as in 0.6.1.

### Added

- `$declareAndLoad file.gdx` declares the symbols of a GDX file and loads their data.

### Changed

- The model status "Error Unknown" has the number 12, as in GAMS, not 13. Check programs that test for `modelStat = 13`.
- After an `MCP`, `objVal` is the largest remaining error of its conditions, as PATH reports it, or `NA` if that is unknown. It was always 0.
- After a solve without a solution, `objVal` is `NA`, not 0 or an old value.
- A MIP solution that violates the model has the model status 6 (Intermediate Infeasible), not "Error Unknown".
- Checking solutions takes less time for linear equations and for equations with scaled terms.

### Fixed

- **Models with integer or binary variables returned 0 for shadow prices and reduced costs (`.m`), without a message**: every `MIP`, and `MIQCP` and `MINLP` with most solvers. OpenGAMS now fixes the integers at the solution and solves the rest once more to get them, as GAMS does. Where that is not possible, or with `requestMarginals = 0`, they are `NA`.
- The level and bounds of a nonlinear equation left out constants inside a product or quotient, as in `y =e= (x**(-1) - 1)/(-1)`. They are now on the right-hand side, as in GAMS. The solution itself was right.
- In an `MCP`, the marginals of equations without a matched variable could belong to another variable. They now follow the order of the declarations.
- `option nlp = conopt;` and similar names switched off the second attempts that OpenGAMS makes without this option. They now follow a failure of IPOPT.
- Small square models (`CNS`, or an `NLP` with a dummy objective) are tried from other starting points when all other attempts fail. This helps small CGE models with a poor starting point.
- `Parameter Table p(i,j)` was read as a parameter named `Table`. If `p` already had data, the values of the table were lost without a message.
- `Table p(i) / a 5 /;` lost its data without a message. It is an error now: a table has rows and columns.
- `option cns = path;` stopped with "Unknown solver". The default solver for `CNS` now stands in for PATH, with a notice.
- `put x x.l x.m /;`, as Pyomo writes it, stopped with an error. The name of a variable or equation without indices now prints as text.
- `executeTool 'win32.ShellExecute ...'`, which opens a file for the user, stopped the program before it began. OpenGAMS leaves it out with a notice and sets `errorLevel` to 1; other GAMS tools are refused by name.

## [0.6.3] - 2026-12-29

This version corrects wrong results of equilibrium models (`MCP`). MANAGE is not affected: it solves its yearly model as a `CNS`, where the results are the same as in 0.6.2. The solver library `opengams-ipopt` is the same as in 0.6.1.

### Fixed

- **Please rerun equilibrium models (`MCP`) that returned an almost zero price with status Optimal.** Both solvers could accept that price even when a price index or logarithm diverged at zero. When a solution depends on a nearby bound, OpenGAMS now checks the equations there and keeps searching if the check fails. Very small residuals can still hide a wrong price. See the [MCP rules](docs/FEATURE_SUPPORT.md#mcp-rules) for scaling advice.
- With automatic MCP solver selection, the built-in solver used to be able to spend the entire time limit. When both solvers are available for the model, it now gets half the time and IPOPT can use the remaining time if needed.
- `put j.tl:0:30` stopped with "Invalid put number of decimals". The limit of 20 decimals now counts only for numbers; for labels and texts the decimals have no effect.

## [0.6.2] - 2026-12-29

This version closes most of the remaining known differences from GAMS. **Some programs that ran before can now stop with an error or give another result**, where GAMS does the same; see "Changed". The solver library `opengams-ipopt` is the same as in 0.6.1.

### Changed

- **Order of labels.** Sets are visited, displayed and written in the order in which their labels first appear anywhere in the program, as in GAMS. Before, labels in an earlier `p('b') = 1`, in blank rows or columns of a table and in groups such as `(a,b).(c,d)` did not count in this order.
- `ord`, `.ord` and lags stop with an error on a set whose labels appeared in another order earlier in the program, as in GAMS. Before, they gave numbers that differ from GAMS. Declare the set before you use its labels, or write `$offOrder`.
- `execute_load` no longer adds labels that the program does not mention: these records are left out with a message, and `execute_loaddc` stops, as in GAMS. List the labels in a set, or use `$load`.
- `alias(*,u)` contains all labels of the program, also those that only occur as in `p('total')`. Reports that sum over all labels can have more rows.
- `$unload` and embedded Python before the run see sets in the same order as the running program, also when `#i:#j` matches two sets.
- Files of `execute_unload` list only the labels that their symbols need.
- `$loadR` and `$loadDCR` of a set without `$onMultiR` are an error if another symbol has data over elements that the set would lose, as in GAMS. Before, these data stayed outside the set.
- `x.scale = inf` on a binary or integer variable is an error. It had no effect before.
- For `Set s;` without any other hint in the program, `gams.set('s', [('a', 'b')])` stores one element with the two labels `a` and `b`, as in GAMS. Before, `b` became the explanatory text. To store a text, declare `Set s(*);` or write `(('a',), 'b')`.

### Added

- Embedded Python sections share their names: a function, class or variable of one section can be used in all later ones, at compile time and at execution time.
- `gams.set` works for symbols declared without a domain. The first record gives the number of labels, unless the program already shows it or you give it with `dimension=`.
- The set attribute `.uel`, the place of a label in the list of all labels.
- The attribute `.prior` of binary and integer variables, also in GDX files. `.prior = inf` relaxes the variable, as in GAMS. Finite priorities are stored and shown, but do not steer the solvers.

## [0.6.1] - 2026-12-28

This version corrects differences from GAMS and a crash on Linux. **Some programs that ran before can now give another result or stop with an error**, where GAMS does the same; see "Changed". The economic results of MANAGE for Ghana stay the same on Linux. On a Mac, GDP agrees to seven digits and values of single sectors to about five, because the new solver library stops at a neighbouring, almost equally good point of the household demand calibration (`ehcal`). The emission figures differ; the report tells you not to use them.

### Changed

- **All data count before the first calculation**, also data that stand further down in the program, such as tables and additions under `$onMulti`. A later data statement no longer overwrites an assignment.
- `execute_load` and `execute_loaddc` refuse an alias, protected external input, and a set that is the domain of a symbol with data. They no longer add elements to implicit sets such as `i` in `p(i<)`; use `$load` for that. Without a list of symbols they load nothing and say so.
- Before the first solve, the bounds of an equation follow its type: an `=l=` equation starts with the lower bound `-INF`. Bounds that you set yourself stay.
- `i('x')` for a set declared as `Set i(i)` is an error if `x` is not an element.
- Under `$onMultiR`, a new list or table for a variable or equation replaces the old one completely. Attributes that the new one does not mention get their default.
- Parameter values given from outside (`param_overrides`) are applied once, after all data and loads. Values of other elements stay as loaded.

### Added

- `$onMultiR` can make a set smaller. The records of symbols over the removed elements go, too.
- Values and texts inside grouped labels, as in `/ 1.(a 1, b 2, c 3).l /`, and `$onEmbedded`.
- A row label of a table can continue on the next line after a dot.
- `$clear`, `$gdxLoad` and `$setDDList`; quoted numbers in `$eval`; `Set i(*); Set i(i) / a /;`.

### Fixed

- On Linux, IPOPT could end the whole program without a result where all slopes of a constraint vanish, as for `sqr(x)*(1-y) =e= 0` at `x = 0`. The new `opengams-ipopt` contains MUMPS 5.8, which does not crash on any of 600 test models of this kind.
- `$eval` gives infinity if a product of valid numbers is too large, instead of an error.

## [0.6.0] - 2026-12-28

This version is about speed: the baseline of MANAGE for Ghana takes about 45% less time than with 0.5.1, and the whole suite about 40% less. Programs need no changes.

### Changed

- The check of large CNS solutions is much faster. With NumPy, all equations are checked together, and only those that this does not settle are checked one by one as before. The solutions stay the same.
- The `opengams` command frees unused memory less often. This saves up to a third of the time of large models; small models in long loops can need some megabytes more.
- A nonlinear model (NLP or DNLP) with a linear equation that cannot hold within the bounds of its variables has no solution. IPOPT now stops there after at most 3,000 iterations, and the message names the equation. In MANAGE for Ghana this is the emissions model `m_ghginv`, which took about 50 seconds. Its emission figures, which the report tells you not to use, change. All other results agree with 0.5.1 to at least ten digits.

## [0.5.1] - 2026-12-28

This version corrects wrong optima, mostly of small nonlinear models with very small or very large numbers, and of two kinds of integer models. **If you use such models, run them again.** Programs need no changes.

### Fixed

- A small demand could be met at too low a cost because a facility with a large capacity supplied goods even when it was closed.
- Very wide bounds on integer decisions could cause the reported total cost or profit to differ from the value of those decisions.
- An IPOPT or `auglag` result of a small nonlinear model (nonconstant objective, at most 16 variables and 500 equations) gets a local check in the model's own units. An accepted point can be replaced or refused when the check finds a better feasible point or a balance error that matters. Wrong points can still be accepted, for example where the possible gain is below 1e-9.
- Some of these models that were refused are now solved, after further solves have confirmed the point. If the objective is flat along a direction that no constraint with a marginal excludes, the refusal stays.
- When `iterlim` or `reslim` stops IPOPT's check for descent or one of its own retries (in other units, or with a scaled objective), the solve status says which limit it was. A retry made by the local check above only reports its extra iterations.

## [0.5.0] - 2026-12-28

In short:

- **OpenGAMS refuses more programs that GAMS refuses**, instead of calculating with wrong or missing data. Run your programs again after the update.
- **MANAGE-WB** runs from the data step through 2016 for 110 of the 140 countries and regions of its GTAP 9 data. It uses the SAM and the settings that you chose, or stops with a message. Two scenarios can run at the same time (`-j 2`).
- **Displays, listings and GDX files** look as in GAMS. Programs that read this output may have to be adapted.
- **Damaged data files** stop with a clear message, and **Ctrl-C** ends a solve at once.

### Programs that are refused now

OpenGAMS ran some programs that GAMS refuses, and could report `1 Optimal` with a wrong number. It now follows the GAMS documentation. **If you used 0.4.2 or earlier, run your programs again**: one that stops with a message below may have given wrong results, one that still runs gives the same results as before, except for the changes at the end of this section. Each message has the line and the symbol, and most say what to write instead.

- **Indices of another set or in another order** (`Domain violation for 'f': it is declared over 'i', but 'j' is used here`, GAMS errors 171 and 148): labels that did not fit counted as 0. This is checked in the whole text, also in parts that are never executed. A subset, an alias, `*` and `$onUni` work as before.
- **Data that were never given** (`Parameter 'a' is declared, but has no values at this point`, errors 141 and 66) counted as 0. Often the declaration lost its data to a comma in the text without quotes: `Scalar price of steel, in dollars / 5 /`. As in GAMS, an assignment counts from its place in the text on, even if it is not executed, and `$onImplicitAssign` turns the check off. `Table t(i,j);` only declares `t`; with a header line it has data, all 0.
- **An equation of the model without definition** (error 71) was left out with a line in the log, also with `/ all /`. Define it or write `all - name`.
- **The definition of an equation that was not declared** (error 140), mostly a misspelled name: the equation that was meant had no definition and was left out.
- **A table value that stands under no column label** went to the nearest column. A row with one value for every column is still read, because published models that ran with GAMS have such rows.
- **A label twice in one data list, set or table (also a column that comes back after `+`), and a second data statement without `$onMulti`**: the last value won.
- **`eps`, `inf`, `na`, `no`, `undf` and `yes` as names**: `Scalar eps / 0.5 /` was accepted, but `eps` in a formula stayed the special value.
- **Invalid numbers and empty lists.** GAMS refuses `1_000`, digits of other scripts, explicit `undf` in data without `$onUNDF`, and empty lists after `$offEmpty`. With `$onDigit`, a magnitude of at least 1e300 or a nonzero magnitude up to 1e-285 is an error. A magnitude above 1e-285 and at most 1e-275 triggers warning 595. The number keeps its value.
- **Text after the quoted text of a set element** (`/ a "first, b "second" /`): the element `b` was lost.
- **Lags of several terms** (`i+1+1`; write `i+(1+1)`), `ord` and lags on a set that the program assigns (error 198; `$offOrder` allows it), a loop that changes its own set, declarations and equation definitions inside `if`, `loop`, `for`, `while` and `repeat`, a `for` over a name that was never declared, arithmetic with acronyms, `solve` without `using`, `abort.noError(condition)` without `$`, names that do not start with a letter, names and labels of more than 63 characters, more than 20 dimensions, declarations without a name, and unquoted labels with characters other than letters, digits, `+`, `-` and `_` (`R&D` needs quotes).

The following changes can affect results without a diagnostic.

- `or`, `xor`, `imp` and `eqv` now have the same precedence and are evaluated from left to right, as in GAMS (`1 or 1 xor 1` is 0, not 1). Look for conditions that mix them without parentheses.
- In `loop(p(pp), ... )` an assignment to `p` now changes the element that the loop is at. It changed all elements of `p`, so that after `loop(p(pp), ... solve ...; res(p) = z.l)` every element had the result of the last solve. Look for loops over a set in parentheses after another set.
- With the default [`digit=off`](https://www.gams.com/latest/docs/UG_GamsCall.html#GAMSAOdigit), numbers of magnitude 1e300 or larger become `UNDF`. Nonzero magnitudes up to 1e-285 become `EPS`.
- In `$eval`, `$set.eval` and `$ifE`, exponentiation now takes precedence over a minus sign after multiplication or division. For example, `$eval x 3*-3**2` gave 27 in 0.4.1 and now gives -27. A leading minus sign already worked correctly (`$eval x -3**2` gives -9).
- `$onEps`, `$onUNDF` and `$onMulti` inside a data list, or in a file included there, count from their line on. The state at the start of the list counted for `$onUNDF` and `$onMulti`, and that at the label for `$onEps`.
- Embedded Python code loads every symbol that it sets, as GAMS does (`$onECImplicitLoad`). Symbols that were not listed after `$offEmbeddedCode` or `endEmbeddedCode` were lost.
- `Variable b / up 1000 /` after `Integer Variable b` keeps the type. It made `b` free, with the lower bound -INF.
- In `$eval`, UNDF stays UNDF in `max`, `min`, `sign`, `ifthen` and conditions (`max(0,undf)` gave 0), `ceil`, `floor` and `trunc` keep INF, and `power(x,n)` is UNDF if `n` is not a whole number. A condition of `$ifE` without a defined value is an error.

### Added

- `Set Table s(i,j)`, and a `Table` for a set declared before; under `$onMulti`, a cell with `no` or 0 removes the element. Its labels still populate implicit domains such as `i<` and `j<`.
- Initial values of equations (`Equation e(i) / a.l 3 /`), which were taken for text; `Variable Table`, `Equation Table`, a `Table` for a variable or equation declared before, and `.scale` in all of them. Sets can be used in these data (`#i.up 5`), and with `x(i<)` they also count for `$eval card(i)`.
- `$offEmbeddedCode i<p.dim1`, which fills a set with the labels of a symbol that the code sets; `$offECImplicitLoad` and `option ECImplicitLoad`.
- `uniform` and `sameas` in `$eval`; ranges of letters (`a*e`); a declaration or `display` that ends a table without `;`.
- Constants in data: `Scalar a / [pi/2] /`, also in tables and for variables. They have the operators and precedence of formulas, now with `->` and `<=>`, which `$eval` and `$ifE` also know, and the functions of `$eval`, now with `logit`, but without random numbers. Brackets may be nested, numbers follow the same rules as outside brackets, and after `$onUNDF` an operation without a finite result gives what GAMS gives.
- CNS solution checks now skip Decimal arithmetic when interval bounds prove feasibility at the existing tolerances. Refs #90.
- [Phase profiling](docs/PROFILING.md) for GAMS files, library models and MANAGE, plus a public three-year CNS benchmark with a paired CI timing check. Refs #88.
- `opengams manage run --jobs 2` (or `-j 2`) runs independent scenarios and sensitivity draws at the same time, each in its own process with its own copy of the baseline scratch files. The default stays one after the other. See the [guide](docs/MANAGE_GUIDE.md#run-scenarios-at-the-same-time--j). Refs #91.
- Put files: `k.tn(i,j)` (name with labels), `m.tModStat`, `m.tSolStat`, `system.page` and further `system` texts, `.tf` 4 to 6, `.nr` 4, `.pdir`, `putclear` and `putfmcl`.
- `option all > a;` computes all permutations of a set or parameter, as in the GAMS User's Guide. It used to replace `a` by a projection of `all`, so that `a` was empty. It is an error if `all` does not have an index for the count and then the indices of `a` (twice for a set); projections are written with `<`, `<=` or `>=`.
- The JSON output has a list `labels` (entry order) and the `text` of every display as in the listing.
- Python API [function definitions](docs/GETTING_STARTED.md#changing-prices-and-sets-between-solves) read current data at every solve. OpenGAMS-created dictionaries for bounds, levels, marginals and parameter records now use one lowercase tuple per key (#115).

### Changed

**Programs that read the output of 0.4.2 or earlier may have to be adapted.** Values, solver results and the numbers in GDX files are the same, except for `option a(i,j:k)`, `option a > b`, the last pass of some `for` loops (see Added and Fixed) and the changes in the section above.

- **`display` follows the layout of the GAMS User's Guide**:
  - `option decimals`, `option a:d` and `option a:d:r:c` count from their place in the program on. The last `option decimals` used to apply to all displays, and `a:d:r:c` had no effect.
  - A number that would show as zero or needs more than 11 characters is shown with an exponent: `1.300000E-4`, not `0.000`. Only an exact zero shows as `0.000`.
  - Rows and columns are in the entry order of the labels (`t1, t2, t10`, not `t1, t10, t2`), and labels and symbols are spelled as where they first occur (`Seattle`, not `seattle`). A label that first occurs in a reference such as `p('t2') = 1;` counts from there; loops and `ord` still follow the data of the sets.
  - One-dimensional data is a list (`a 1.000,    b 2.000`); data with three or more dimensions is shown as tables, with `INDEX 1 = a` above from four dimensions on.
  - Headings are cut to `dispWidth` (10 to 31) with a `~`. `--gams-arg pageWidth=80` limits the lines; without it they can be 32767 characters long, as in GAMS.
  - Elements with the default value are left out; data without any other value shows `( EMPTY )` or `( ALL       0.000 )`.
- **Listing of a solve**: single equations and variables in entry order with the spelling of the program, and always three decimals. The part with the displays is headed `E x e c u t i o n`.
- **JSON output, Studio, OGDX JSON and CSV** use the same order and spelling: `"Need"` instead of `"need"` for a parameter declared as `Need`. OGDX files load as before. Labels in the keys of the JSON output are still joined by dots; only where two keys would be the same, they have quotes: `'a'.'b.c'` and `'a.b'.'c'`, of which one used to be lost. The same holds for names such as `X('a','b,c')`.
- **`execute_unload`** writes the names of symbols as declared, and `.tl` and GDX files keep the spelling of labels that only occur in references (`p('Zed') = 1;`). Reading ignores case; order and values are the same.
- **LP and MPS files have the names of the model**, such as `x(seattle,topeka)` instead of `v3`. Blanks and other characters that the format does not allow become `_`, and names that could be read as a keyword or a number (`bounds`, `free`, `rhs`, `e3`, `nan(a)`) are still written as `v3` or `r3`; a table in the comments at the top gives the real ones. `Model.to_gams()` writes `x('seattle','topeka')`; equations, which GAMS cannot define for a single label, are called `supply_seattle`, with a table as well.
- **Loops have no limit of 100,000 passes any more**, as in GAMS: an endless loop runs until Ctrl-C, or up to `option forLim` or the new `--gams-arg forLim=n`. In Studio all loops of a program together, `loop` included, may make 1,000,000 passes, whatever `option forLim` says; the limit used to be 100,000 for each `while`, `repeat` and `for`.
- `opengams manage sam-template` with a path in a MANAGE-WB project now makes a complete workbook that MANAGE-WB can read, filled with the GTAP data of the country, for you to change. The small form that it wrote before cannot be read by MANAGE-WB; you still get it outside a project, for other models.
- `opengams manage run` checks all choices before it starts and stops with a message if one of them would not be used: a wrong scenario name (it lists the available ones), a country without GTAP data, a SAM workbook of another country, a `start_year` other than the one the model uses, a misspelled setting or solver in `manage.toml`, `--sam-sensitivity` together with your own SAM, or a name in `[globals]` that occurs nowhere in the model. `--resume` stops if `manage.toml` or the SAM has changed since the run started, also for runs from 0.4.1. If the workspace of such a run is gone, start a new one. `opengams manage setup` with choices for an existing project says that `manage.toml` decides.
- `opengams manage run` refuses a scenario name that the disk or the system cannot use, such as one that is too long, before it creates a run folder. Before, it failed later with a system error.
- `opengams manage run --resume` stops with a message while another call still works on the same run. Before, both wrote into the same files.

### Fixed

- When a MANAGE run stops, the original model error comes first. For a failed solve, the message gives the country, step, model, SAM, final solver outcome and largest measured equation gap in model units. The [guide](docs/MANAGE_GUIDE.md#which-countries-run) lists the regions tested.
- Failed SAM sensitivity draws now raise a warning in the run summary, even when every draw fails.
- Files that macOS and Windows leave in folders (`.DS_Store`, `Thumbs.db`, `desktop.ini`, and `._*` if macOS wrote it) no longer revoke the consent to run a model or make `--resume` refuse. They are not copied into runs, and a resumed run removes them from its workspace. Your own files with a name like `._draft.inc` count as before. Consent and runs from 0.4.1 stay valid.
- While a finished run is resumed for new sensitivity draws or reports, its `state.json` no longer says `completed`. A run that completes after an earlier failure no longer keeps the old error message there.
- `opengams manage run --resume` also finishes the `--sam-sensitivity` and `--reference-dir` parts of an interrupted run. Before, the run became `completed` without them, and without a message.
- A run that is interrupted or fails during sensitivity draws or reports no longer stays `running` in its `state.json`.
- `opengams` reports a lack of memory in one line instead of a traceback, and an interrupted run no longer leaves a `.state.json-*.tmp` file.
- **The `manage ui` page could run with other data than those on the screen.** An uploaded SAM was called "ready to run", but the run used the GTAP data unless "Custom Country" was selected. The page now shows the SAM fields only where they count, says which SAM the run will use, and checks the workbook before the run. To see whether an earlier run used your SAM, open its `provenance.json`: with `"sam_path": null` it used the GTAP data.
- The end of a run, its summaries and `provenance.json` say which SAM was read, with its checksum.
- `opengams manage sam-check` and the page said PASS for any workbook with a sheet `Layout`, and for the small form that MANAGE-WB cannot read. They now check the balance, the numbers, the account names and the needed sheets of a MANAGE-WB workbook, name each number that the model would not read (an error if it belongs to a table, a warning for notes and totals beside it), and say what they do not check. They accept the same small differences between row and column totals as the model with your `autoScaleBase`, in relation to GDP; `--balance-tol` can only make this stricter. In the small form for other models they accept a difference of up to 0.0001 of the total of an account, with a note, or what you give with `--balance-tol`. In a small account they also accept what rounding to the last decimal of the table can cause, up to 0.0001 of the largest account.
- A value in `[globals]` of `manage.toml` that the model replaced or never read was lost in silence. The run, its summary and `provenance.json` now say so, for example: `[globals] baseYear = 2009 was replaced by the model: 2014`.
- A finished workbook that `bridge_file` in `manage.toml` names is used like one from `--sam`: the run no longer prepares GTAP data first, so it also works for a country without GTAP data.
- A run uses its settings and its SAM as they were at the start, also in the draws of `--sam-sensitivity`, whatever changes in the project meanwhile.
- A run that failed before its first step, for example while it copied the model, stayed `running` in `state.json` and in the page for ever. Both now show that it failed, and why. `--resume` of a run whose folder `workspace` is gone starts again with the first step if one is missing.
- `qcp_solver` in `manage.toml` was not used. It now chooses the solver of the data step.
- The `manage ui` page listed a running run twice and showed "Custom Country Code" for every country. It now also says why a run failed.
- Ctrl-C during `opengams manage run` ended with a Python traceback. It now prints the command that goes on with the run, and the exit code is 130.
- `opengams manage setup --source-dir` recognizes the pinned MANAGE-WB files and records their commit instead of `local-source`.
- `opengams studio` and `opengams manage ui` print their address at once when the output goes to a file.
- New MANAGE-WB projects no longer show `Command returned 127: copy ...` on Linux and macOS. Nothing was missing in earlier results: the model tries the command of both systems, and the other one had copied the files. `Command returned 1: mkdir ./htlm` is harmless too: the model looks for a folder `html`, but makes `htlm`.
- **`for` loops** count exactly with the start, the end and the step: numbers of up to 16 digits as the decimal numbers that were written, longer ones as they are stored: `for(k = 0 to 100 by 0.01, ...)` reaches exactly 100, `1 to 1+1/131072 by 1/131072` its end, steps smaller than 1e-12 count, and there is no pass beyond the end. The counter is start + n * step, without the rounding errors of repeated additions. Bounds that are themselves computed, such as `0.1 + 0.7`, count with their rounding error (0.7999999999999999).
- `Model.to_gams()` left out the terms after the 10,000th of an equation, wrote right-hand sides below 1e-15 as 0, made one variable of the labels `'a'` and `'a '`, and wrote names of models and sets that GAMS cannot read, such as `my model`. Names stay within 63 characters even with a suffix such as `_2`. Names that OpenGAMS itself reads as a keyword or function (`nonpositive`, `log`) get a `_` as well, and variables with labels that the preprocessor would change (`%system.date%`) become scalar ones; sets with such labels are written without elements.
- `$offOrder` had no effect: `ord`, lags and leads on unordered sets were refused.
- **`option a(i,j:k)`** matched `k` anew for every `i`. It now matches the pairs `i.j`, from left to right, as documented: `i2.j1.k4` instead of `i2.j1.k1`.
- **Damaged data files** give one error that names the file, and where possible the symbol and record, instead of a traceback, exhausted memory or wrong data: GDX, OGDX JSON, Excel workbooks and CSV. All other messages about a data file name it, too. Fixes #121.
- **OGDX files keep everything**: `NA`, `UNDF` (both came back as nothing), `EPS` in variables and equations, acronyms by name, set texts, `.scale`, the bounds of equations, singleton sets, and an alias named in `execute_unload`. Older files still load, with the assumptions in the [feature list](docs/FEATURE_SUPPORT.md#gdx-and-ogdx-files); only numbers of 1e301 and more in them are refused unless they fit an acronym of the program, because old files do not tell the two apart.
- **OGDX files keep the order of the labels**, as GDX files do, in a new entry `labels` that older versions ignore: parameters and variables came back in the order of their data or of the alphabet. Files of older versions are read in the order that they have.
- **OGDX files are checked strictly.** Now refused, where data used to be cut, dropped or guessed: set elements of the wrong length, duplicate names, elements and keys, misspelled, unknown or missing entries, labels that are not text or whole numbers, numbers too large for a float, and versions other than 1.x. Abbreviated files of other programs, such as variable records with only `key` and `level`, need the missing entries, too.
- **Labels such as `Ä` and `ä` are different**, as in GAMS. They were taken for the same label, so that one of two records was lost, and MANAGE could confirm a wrong reference. A program that spells such a label in both ways now gets a domain error.
- **Singleton sets** loaded from a file take one element: more are an error, or with `$offStrictSingleton` (`$load`) and `option strictSingleton = 0` (`execute_load`) only the first is taken. `execute_load` without a list declares them as singleton. As in GAMS, the first is the first in the order of the labels, also in data statements: `Set i /1,2/; Singleton Set s(i) /2,1/;` keeps `1` (it was `2`). GDX files of older versions may hold a singleton set with several elements, of which the first is read, or a set without dimension (`gams.transfer`, empty domain), which is refused.
- **Several symbols that fill one set**, such as `p(s<), q(s<)` in one `execute_load` or `$loadr`: the set takes the labels of all of them. It kept those of the last one, and the others then had records outside of it. `$load` asks for `$onMulti`, as GAMS does.
- **`load_ogdx` follows the rules of `execute_loaddc`**: a symbol of another dimension is refused even when it is empty (it cleared the data), and so are subsets with labels outside of their set and names that an acronym or model has.
- `gams.set` with both `NA` and `UNDF` for one record is an error, as for any two values; the last one used to win.
- `CSVReader` warns when it leaves out records because of a text such as `NA`. `CSVWriter` and the Excel writers refuse acronyms, which they wrote as the number 1e301.
- Very long lines and many text blocks in Connect instructions are read in linear time.
- Errors in data lists and tables name the line of the entry, not that of the statement, and errors of a solve have a line at all.
- Expressions may be nested several hundred levels deep; what is deeper is an error with its line.
- `(1*100).(1*100).(1*100).(1*100)` in data is an error and no longer fills the memory.
- Data statements load faster: 100,000 records of a parameter take 2.3 instead of 11 seconds, because the preprocessor copied the text before every word.
- IPOPT now tries a stricter line search for constant-objective models when the usual attempt fails and `iterlim` is at least 1,000. For annual DNLP retries with limits of 200–999, MANAGE keeps the full iteration budget and can try up to 50 additional iterations within the original time limit. Fixes #119.
- **Windows:** output that is closed early (`opengams library list | more`, then `q`) ends quietly instead of with `[Errno 22]`, and a port that another program holds is reported as such. Fixes #136.
- **Ctrl-C during a solve** ends the program at once, also with HiGHS, SciPy, SCIP and asynchronous solves. With IPOPT it could crash Python or be ignored, and the other solvers went on until their time limit.

## [0.4.2] - 2026-12-27

This release corrects wrong results. Please update, above all if your models have integer variables.

### Fixed

- **Wrong integer decisions reported as optimal in 0.4.1.** With very wide bounds, a solver could skip the cheapest choice. With a large capacity and small demand, it could meet demand while paying almost none of the fixed cost of opening a facility. This also affected linear models solved as MINLP or MIQCP.
  OpenGAMS now checks the solution with integer decisions rounded. Where large numbers could affect those decisions, it also tries a second solve if HiGHS is available. OpenGAMS accepts a better solution only if it can verify it against the original model. If the checks disprove the first answer, you may get a corrected optimum, a feasible choice without proof of optimality (model status 8), or no solution found (model status 14).
  A wrong answer can still pass if both solves agree, the second solution cannot be verified, or the time or node limit leaves no room for a second solve. Use tight bounds and realistic capacities and rerun affected models.
- A fresh `opengams[solvers]`, `[manage]` or `[all]` on Python 3.10 could not solve LP and MIP models: HiGHS needs `typing_extensions` there without declaring it.

## [0.4.1] - 2026-12-27

### Added

- Equation and variable attributes `.slacklo`, `.slackup`, `.slack`, `.infeas` (and `.range` for both), the model attributes `domUsd`, `etAlg`, `numDepnd`, `numNLIns`, `numNLNZ`, `numVarProj`, `rObj`, `rng*`, `res*`, `sysIdent`, `sysVer`, and `i.local` in sums and loops.

### Changed

- **A missing `;` is a compile error** where a declaration, table or `abort` runs into an assignment or equation definition (`Scalar demand` / `demand = 500;`): the statement was silently lost. Explanatory text cannot start with `=` or `..`, as in GAMS.
- Parser errors name tokens in words: `expected ')' but found ';'`.
- `opengams manage sam-template` no longer overwrites an existing workbook, and `opengams manage setup` no longer replaces a `model/` folder with edited files; both take `--force`. `create_sam_template` takes `overwrite=True`.
- **Default nonlinear solver**: IPOPT, when installed, now solves `NLP`, `QCP`, `DNLP`, `RMINLP` and `RMIQCP` models of every size; `auglag` used to take those of up to 500 variables and equations, and was slower. On such a model IPOPT first gets at most 3000 iterations; if it confirms no solution, `auglag` gets what is left of `iterlim` and `reslim`, and an optimum of `auglag` counts only if IPOPT's descent check finds no better point next to it. Where IPOPT stops at a flat point, or the model has a kink (`abs`, `min`, `max`, `signpower`), `auglag` looks for a better one.
- `opengams run --ogdx file.gdx` writes binary GDX (it wrote JSON into the file); `export --format json` rejects a `.gdx` name.

### Fixed

- `display` of `c.lo`, `c.up`, `x.range` or an unknown attribute showed the level. The default bounds of a scalar variable showed as 0.
- Nonlinear equations with constant terms: `.l`, `.lo` and `.up` now put all constants of the sum on the right, as GAMS does (`e.. sqr(x) + 1 =l= 20 + y;` showed `.l = x**2 - y - 19`, `.up = 0`; now `x**2 - y` and `19`).
- Python API: building a large `Sum` takes linear instead of quadratic time.
- **`manage setup` run again** no longer deletes a `.git` in `model/`, moves away a file named `model`, or loses `model/` on Ctrl-C; a full disk is reported as such, without retries.
- `opengams run big.gms | head` ends quietly with exit code 1. `manage sam-template` does not write through a dangling link.
- **`manage setup` on a slow or broken connection**: shows progress, tries three times and ends in a one-line error with the offline options instead of a traceback.
- A busy `studio` or `manage ui` port, `run` on a directory and other file system errors are one-line errors.
- `run` and `export` refuse to write their output over the model file.
- Documentation: commands that work after `pip install`, `manage run --trust-model`, exit codes, links on PyPI.
- **Local optima of models with rounded constants**: with `1 - 0.3` or `1/3` in a nonlinear equation and variables without upper bounds, as in most CES and Cobb-Douglas models, a correct local optimum was reported as `7 Intermediate Nonoptimal` ("constants cancel or are rounded away"). A local verdict now asks whether the rounding matters near the solution. Constants that are lost completely still count everywhere, and global verdicts are checked as before.
- **Wrong optima with tiny marginal utilities** (income in currency units, CRRA utility): `auglag` accepted any point, and IPOPT stopped far from the optimum, both as `2 Locally Optimal`. `auglag` now measures stationarity per relative change of each variable, against the terms of the variables that constraints connect to it, and IPOPT solves a tiny objective again scaled up. Without IPOPT, more such models are reported `7 Intermediate Nonoptimal`.
- **Models in units of a million**: after "Search direction becomes too small", IPOPT solves again with the variables counted in units of their size (a minimum found so must also pass the descent check in the model's own units, by a convexity bound or two restarts that converge), and a CNS that IPOPT cannot solve goes to the built-in `mcp`.
- **MANAGE-WB prepares the data of many more countries.** Until now the solver found the right numbers for Kenya, Vietnam, Ethiopia and many others when it balanced their tables, but could not confirm them, and the run stopped in the data step. If the usual checks of a model with linear equations and a sum of squares as the objective end without a verdict, OpenGAMS now tries to prove that the point is optimal, and accepts it only with that proof. All other results are the same as before. The demand calibration (`ehcal`) of the baseline gets such a proof too, that its solution is a local optimum. [How it works](docs/FEATURE_SUPPORT.md#ipopt-local-minima).
- **Table balances whose rows follow from each other only but for rounding**, as in a MANAGE-WB balance of factor supply with rounded ratios as coefficients, were reported `7 Intermediate Nonoptimal` although their targets keep every equation to rounding. OpenGAMS can now return the targets. With this and the proofs above, 110 of the 140 regions of MANAGE-WB complete the baseline through 2016.
- **MANAGE on slow or busy computers**: a run could abort with "Infeasible solution" after the 5 seconds for the first attempt of a year ran out. The time IPOPT's equations take to compile no longer counts for `reslim`, and the second attempt, an NLP with the objective `dummy =e= 0`, is no longer refused because of rounding away from the solution.
- **Limits**: all attempts of a solve together stay within `iterlim` and `reslim`, and the iterations and time reported are their sum.
- **IPOPT on objectives that grow forever**, such as `max log(x)`: the point at x = 1e15 where the slope vanishes is no longer reported as a local optimum.

## [0.4.0] - 2026-12-26

Public open-source launch release expanding the optional solver ecosystem (`SCIP`, `Clarabel`), GAMS language and smooth/special-function AD coverage, in-process Excel formula evaluation, CLI ergonomics, Web Studio accessibility, worked zero-dependency tutorials, automated multi-solver benchmarking, and PyPI packaging readiness.

### Added

- **Optional SCIP and Clarabel solver adapters** ([#50](https://github.com/star-boy-95/opengams/issues/50), `opengams/solvers/scip.py`, `opengams/solvers/clarabel.py`, extras `opengams[scip]`, `opengams[clarabel]`, `opengams[all]`):
  - **SCIP** (`pyscipopt>=5.0`) supports `LP`, `RMIP`, `MIP`, `QCP`, `RMIQCP`, `MIQCP`, `NLP`, `RMINLP`, and `MINLP` with iterative expression DAG translation, `duality.py` verification on linear/MIP problems, and primal/integrality/`misjudged_rows` certification on nonlinear/MINLP models (reporting at most `2 Locally Optimal` for continuous nonlinear models and `8 Integer Solution` for `MINLP`/`MIQCP`).
  - **Clarabel** (`clarabel>=0.9`, `scipy>=1.11`) supports `LP`, `RMIP`, and convex `QCP` with exact power-of-2 congruence-scaled PSD convexity proofs, second-order cone (SOC) quadratic constraint lifting, `duality.py` verification for `LP`/`RMIP`, and a two-stage QCP verification gate (equality-reduced LP recession check—proven exactly via `SimplexLPSolver` up to 150 rows/vars and checked via HiGHS above—plus an exact `Fraction` Lagrangian dual lower bound with a `1e9`-radius penalty on free-variable numerical residuals and exact objective reconstruction, capping verified QCPs at `2 Locally Optimal`).
- **Official GAMS smooth math functions and special-function AD** ([#44](https://github.com/star-boy-95/opengams/issues/44), [#45](https://github.com/star-boy-95/opengams/issues/45)):
  - Added `sllog10`, `sqlog10`, `slrec`, and `sqrec` with optional constant smoothing parameter `s > 0` (matching GAMS defaults `1e-150` and `1e-10`), exact 1st/2nd derivatives in `ad.py`/`nlsystem.py`, and outward-rounded interval verification in `precise.py`.
  - Added pure-Python `digamma`/`trigamma` and exact 1st/2nd automatic differentiation plus interval certification for `arctan2`, `gamma`, `loggamma`, and `binomial` inside equations, with explicit domain/pole error checks.
- **Preprocessor & language completeness** ([#48](https://github.com/star-boy-95/opengams/issues/48), [#49](https://github.com/star-boy-95/opengams/issues/49)):
  - Added `$onPut`/`$onPutS`/`$onPutV`/`$offPut` (with `.tag`, enforcing working/scratch directory sandboxing and `allow_file_io=False` in Studio), `$onEnd`/`$offEnd` block syntax (`then`/`do`/`endIf`/`endLoop`/`endWhile`/`endFor`), `abort.noError` and `$abort.noError`, `$onUni`/`$offUni`, `$onDotScale`/`$offDotScale`, and `$onEpsToZero`/`$offEpsToZero` (writing `EPS` as explicit `0.0` records during GDX/OGDX unloads without altering in-memory `EPS`).
  - Added implicit set definitions (`i<` in declarations, tables, `$load`, and `execute_load`), the matching operator `:` (`(a,b):(1,2)`, `i1*i3:j1*j3`, `#i:#j`), and `option` projection/aggregation/permutation/matching statements (`a < b`, `a <= b`, `a > b`, `a >= b`, `a(i:j)`).
- **Expanded in-process Excel formula evaluator** ([#51](https://github.com/star-boy-95/opengams/issues/51), `opengams/gdx/excel.py`):
  - Added 13 Excel functions (`SUM`, `AVERAGE`, `MIN`, `SUMIF`, `SUMIFS`, `INDEX`, `MATCH`, `VLOOKUP`, `ABS`, `ROUND`, `AND`, `OR`, `NOT`) with 1D/2D and cross-sheet ranges, exact/comparison/wildcard `SUMIF`/`SUMIFS` criteria (including text-stored numeric cells), half-away-from-zero `ROUND`, active-stack cycle detection, and fail-safe non-finite/error handling without requiring Excel or LibreOffice.
- **CLI ergonomics** ([#47](https://github.com/star-boy-95/opengams/issues/47)):
  - Added top-level `-V` / `--version` flag and `-q` / `--quiet` for `opengams run` (suppressing stdout `.lst` output while still honoring `--lst`, `--ogdx`, `--json`, and stderr errors).
- **Web Studio accessibility (WAI-ARIA)** ([#54](https://github.com/star-boy-95/opengams/issues/54), `tests/test_studio_a11y.py`):
  - Added WAI-ARIA `tablist`/`tab`/`tabpanel` semantics with roving `tabindex` and arrow/Home/End keyboard navigation, `:focus-visible` outlines, status/error live regions, explicit labels for all controls and dynamic MIRO inputs, and escaped HTML rendering.
- **Worked zero-dependency tutorials** ([#46](https://github.com/star-boy-95/opengams/issues/46), `docs/tutorials/`, `tests/test_tutorials.py`):
  - Added four end-to-end tutorials covering multi-period `.gms` scenarios (LP/MIP/NLP), `OpenGAMSPy`, binary GDX v7/OGDX/GAMS Connect ETL, and MCP economic equilibrium models, with every Python and GAMS snippet executed automatically in CI.
- **Automated CGE benchmark suite & multi-solver comparison** ([#55](https://github.com/star-boy-95/opengams/issues/55), `scripts/corpus_sweep.py`, `.github/workflows/benchmark.yml`):
  - Added `--compare-solvers` (built-in 7-model library and 47-repo public corpus) with automatic backend discovery, cross-solver objective agreement checks, exact primal violation reporting, `--compare-baseline` regression gating, isolated per-solver working directories, and process-group timeout cleanup.
- **Direct `ctypes` IPOPT C-API loader & cross-OS `opengams-ipopt` wheel builder** (`opengams/solvers/_ipopt_capi.py`, `opengams/solvers/ipopt.py`, `packages/opengams-ipopt/`, `.github/workflows/build-ipopt-wheels.yml`):
  - Added pure-Python `ctypes` bindings for IPOPT's standard C API (`IpStdCInterface`) with automatic discovery across `OPENGAMS_IPOPT_LIB`, bundled `opengams-ipopt` wheels, system `libipopt`, and `cyipopt` fallback, plus per-problem `ipopt_options` overrides and single-thread OpenMP/OpenBLAS enforcement across macOS, Linux, and Windows.
  - Added self-contained `packages/opengams-ipopt/` wheel bundler and multi-OS workflow targeting `macosx_14_0_arm64`, `manylinux_2_28_x86_64`, `manylinux_2_28_aarch64`, and `win_amd64` with RPATH/PE-forwarder relocation, ad-hoc macOS codesigning, GLIBC 2.28 ceiling verification, and verbatim PEP 639 third-party license bundling.
  - The `ipopt`, `manage`, and `all` extras install `opengams-ipopt` on platforms with a wheel and `cyipopt` elsewhere; `.github/workflows/publish-ipopt.yml` publishes the wheels of a verified build run to the matching `v*` release tag.
- **Environment diagnostics & fail-fast preflight (`opengams doctor`)** (`opengams/doctor.py`, `opengams/cli.py`, `opengams/gdx/excel.py`):
  - Added `opengams doctor [--manage] [--dir <path>] [--no-smoke] [--json]` checking Python, OpenGAMS, IPOPT backend, `openpyxl`, optional linear solvers, disk space, write permissions, and sub-second LP/IPOPT smoke solves with OS-specific remediation commands.
  - Added zero-file-mutation `preflight_check()` and upfront `require_openpyxl()` guards across all `gdxxrw`/Excel entrypoints so missing dependencies fail fast before modifying any workbook.
- **Turnkey MANAGE-WB runner, automated checks, custom country SAM tools, and safe local runner UI** (`opengams/manage/`, `docs/MANAGE_GUIDE.md`):
  - Added `opengams manage setup` (pinned `worldbank/MANAGE-WB` download with archive SHA-256 verification, safe tar extraction, minimal idempotent POSIX/`.inc` patches, flat `<GGIG><control><tasks>` `gui/manage.xml` parser, strict `manage.toml`, and safe `fromGuiToRun.gms` generation).
  - Added `opengams manage run` (pinned-hash execution consent, immutable `runs/` folders, `--resume` with workspace tamper detection & settings lock, deterministic tight-tolerance SAM balancing, informational flat-valley `--sam-sensitivity`, and full `provenance.json`).
  - Added automated result checks (`year_solves`, `none_vs_baseline`, `numtest_homogeneity`, optional `--reference-dir`, and prominent `[DO NOT USE]` caveats for infeasible auxiliary sub-models such as `m_ghgInv`), 5-sheet `results_summary.xlsx` + `summary.md` + XSS-safe `summary.html`, plus `opengams manage sam-template` and plain-English `opengams manage sam-check`.
  - Added separate loopback-only `opengams manage ui` (CSRF, Host/Origin/CSP, pinned-hash consent modal, single-active-run lock, zero arbitrary code/shell endpoints) while keeping `opengams studio` strictly sandboxed (`allow_exec=False`, `allow_file_io=False`).
- **Public documentation, community health & packaging readiness** ([#52](https://github.com/star-boy-95/opengams/issues/52), [#53](https://github.com/star-boy-95/opengams/issues/53)):
  - Added `docs/GETTING_STARTED.md`, `docs/ARCHITECTURE.md`, `docs/MANAGE_GUIDE.md`, `.env.example`, `.editorconfig`, `.github/CODEOWNERS`, `.github/dependabot.yml`, `.github/workflows/publish.yml` (PyPI Trusted Publishing dry-run & release workflow), SHA-pinned GitHub Actions across all workflows (`persist-credentials: false`, explicit job timeouts), PEP 639 license metadata in `pyproject.toml` (`setuptools>=77`, `license = "MIT"`, `license-files`), CI `Package Check` job (`build` + `twine check --strict` + clean venv installs), and automatic `ubuntu-latest` runner selection for public repositories.

### Fixed

- **IPOPT local-minimum confirmation** now checks a convex quadratic improvement bound with all multipliers or probes weak and negative curvature for feasible descent. The dense check distinguishes completed probes from failed paths, requires corroborating returns for incomplete searches, and refuses clear negative curvature on a settled tangent space. Deterministic restarts and continuation share the solve limits. Above 2,000 rows or variables, incomplete probes need IPOPT inertia or two returning restarts. See [IPOPT local minima](docs/FEATURE_SUPPORT.md#ipopt-local-minima) for the numerical limits.
- The built-in NLP solver probes between diagonal directions for descent at narrow saddles.
- More accurate small derivatives, including saturated hyperbolic tangents and large logarithm arguments.
- MANAGE now checks status and residuals together, verifies tilted SAM solutions against the original equations and detects small net flows beside large account totals.
- **Unfolded constant & zero-factor cancellation checks (`opengams/lang/precise.py`, `opengams/lang/evaluator.py`)**:
  - Fixed `loses_constants()` float evaluation for unfolded smooth `NLFunction` nodes and prevented exact-zero constant-product folding from dropping `loses_constants()` precision loss on cancelled terms.
- **Excel lookup error handling & `SUMIF` text-stored numbers (`opengams/gdx/excel.py`)**:
  - Restored skipping non-matching error cells in `HLOOKUP`/`VLOOKUP`/`MATCH` while still propagating errors in matched/returned cells, and aligned `SUMIF`/`SUMIFS` numeric equality/inequality with Excel text-stored number coercion.
- **Compile-time `$abort.noError` handling (`opengams/lang/preprocessor.py`, `opengams/lang/runtime.py`)**:
  - Ensured `$abort.noError` skips execution with normal exit status while still checking syntax on preceding lines, and rejected malformed `$onPut`/`$offPut` tags cleanly.
- **`opengams manage run` with retried solves** (`opengams/manage/runner.py`, `opengams/manage/checks.py`): MANAGE-WB solves `ehcal` again when the first attempt fails. A failed attempt no longer fails the step or raises a "Do NOT use" caveat when the immediately following solves of the same model, year and size in that step end in a clean solve. It stays in `provenance.json` and is reported as an informational caveat, shown as a note rather than a warning, which does not change the overall verification status.

## [0.3.0] - 2026-12-25

Runs the wider World Bank workflows (SAM estimation, sensitivity analysis, Excel shock files) and most of what public GAMS models use: `MCP`, `MINLP` and `MIQCP` models, asynchronous solves and GAMS Connect (P1–P3 of the [roadmap](docs/ROADMAP.md)).

### Added

- **Asynchronous solves** ([#21](https://github.com/star-boy-95/opengams/issues/21)): with `solveLink` 3 or 6 a solve statement submits the generated model to a thread and goes on; `handleCollect`, `readyCollect`, `handleStatus`, `handleDelete`, `handleSubmit` and `execute_loadhandle` work with the return codes of the GAMS documentation. A model keeps the data it was generated with, and nothing in the program changes before the solution is collected. `solveLink` 4 and 7 do the same and wait. `option threadsAsync` limits how many run at once. HiGHS and GLPK compute in parallel, the solvers in pure Python and IPOPT do not. See [Asynchronous solves](docs/FEATURE_SUPPORT.md#asynchronous-solves).
- **GAMS Connect agents** ([#21](https://github.com/star-boy-95/opengams/issues/21), `opengams/gdx/etl.py`): `CSVReader`, `CSVWriter`, `GDXReader`, `GDXWriter`, `Projection`, `Filter`, `LabelManipulator`, `PythonCode` and `RawExcelReader`, without pandas, in embedded code and through `ConnectDatabase`. `GAMSReader` reads all symbols by default, and instructions may contain literal blocks (`|`). Extensions that GAMS does not have: `RawExcelWriter`, `asParameter` of `Projection`, `prefix` and `suffix` of `LabelManipulator`.
- **`savePoint`** writes the solution of a model to `m_p.gdx`, or that of every solve to `m_p1.gdx`, `m_p2.gdx` and so on. It was only announced in the log.
- **More options and model attributes** ([#21](https://github.com/star-boy-95/opengams/issues/21)), all [listed](docs/FEATURE_SUPPORT.md#options-and-model-attributes): `threadsAsync`, `holdFixedAsync`, `checkErrorLevel`, `integer1`–`5`, `real1`–`5` and others; `m.objEst`, `absGap`, `relGap`, `numDVar`, `numNOpt`, `etSolve`, `linkUsed`, `procUsed`, `number`, `handle` and others. `threads` reaches HiGHS, `nodLim` HiGHS and SciPy, and `forLim` sets the limit of loops.
- `repeat … until …;` without parentheses, `%handleStatus.ready%`, `%solveOpt.merge%`, `%solPrint.silent%` and related constants.
- **`MINLP` and `MIQCP` models** ([#21](https://github.com/star-boy-95/opengams/issues/21)) in GAMS programs and the Python API, with a built-in branch and bound (`minlp`, `opengams/solvers/minlp.py`) that needs no dependencies and uses IPOPT for the relaxations if it is installed. The local solver only finds points. "Optimal" and "infeasible" need a proof by linear bounds of the equations as written (`opengams/solvers/relaxation.py`), combined in rational arithmetic. Nonconvex models without one return an integer solution (model status 8) and its gap; see [MINLP results](docs/FEATURE_SUPPORT.md#minlp-results). Linear models are solved as `MIP`.
- `RMINLP` and `RMIQCP` are model types of their own, also in the Python API: `Model(c, "m", problem="RMINLP", ...)`.
- `option minlp`, `miqcp`, `rminlp` and `rmiqcp`. `dicopt`, `sbb`, `baron`, `scip`, `knitro` and other solvers that are not available are replaced by the default, with a logged notice. An optional adapter runs a `bonmin` executable on the `PATH` and verifies its solutions; it was only tested with a stand-in for the executable.
- **Corpus sweep** (`scripts/corpus_sweep.py`, [results](docs/CORPUS_SWEEP.md)): runs OpenGAMS over 304 programs from 47 public, permissively licensed repositories at pinned commits and ranks what stops them. The models are downloaded outside this repository. The features below close the most frequent gaps.
- **Data**: `$onDelim` for tables and lists, `$onEps`, ranges with blanks, in the middle of a label or descending (`h01 * h24`, `a1b*a9b`, `2010*2000`), row labels such as `1 .2`, and data for a parameter whose domain was declared earlier or not at all. Descriptive text may contain apostrophes and characters such as `&`.
- **Equations**: lags and leads in the head (`kk(t+1)..`), as in DICE. Rows such as `x =l= inf` always hold and are not binding; they were an error.
- **Functions in equations**: `signpower`, `entropy`, `sinh`, `cosh`, `tanh`, `errorf`, `poly` and `div0`, with exact first and second derivatives. `arctan2`, `gamma`, `loggamma` and `binomial` of constants.
- **`CNS` models without IPOPT**: the built-in solver `mcp` solves those with up to 500 equations.
- **Preprocessor**: `$setArgs`, `$shift`, `$comment`, `$echo`, `$echoN`, `$stop`, `$error`, the conditions `dimension` and `gamsVersion`, conditions such as `set` in `$ifE`, `%modelStat.optimal%` and related constants, `%system.nullFile%`. Files that are not UTF-8 are read as Windows-1252. Directives that only change the listing are accepted.
- **Statements**: `break n`, `File log / '' /` for output to the log, `display` items on lines of their own, `maximize` and similar spellings, `option solver`. `option lp = cplex`, `gurobi` and other solvers that OpenGAMS does not have use the default solver, with a logged warning.
- **`MCP` models (mixed complementarity problems)**: `Solve m using MCP;` with matches in the model list: `eq.var`, `-eq.var` (the flipped equation), `eq:(var1|var2)` and `(eq1|eq2):var`. Models built from models keep their matches; `- eq` removes an equation with its match, and `- eq + eq.var` changes the match. `-eq.var` always means the flipped equation, and is an error if the list already contains `eq`. Rows, columns, bounds and senses follow the GAMS rules: `F = lhs - rhs` for every sense, the bounds of the variable decide which sign `F` may have, and an `=l=` row matched with a variable that has only a lower bound (or `=g=` and only an upper one) is an error. So are two rows for one column, a matched row without column, unmatched inequalities or bounded variables, and systems that are not square. `m.numredef` counts redefined rows.
- **Built-in solver `mcp`** (`opengams/solvers/mcp.py`): a semismooth Newton method in pure Python with sparse elimination, for small and medium MCPs. With `cyipopt`, IPOPT solves MCPs with more than 500 rows and those the built-in solver cannot. A solution is reported as optimal only if the original, unscaled equations and bounds confirm it. Tiny or huge coefficients, large constants and narrow intervals do not loosen the tolerance of 1e-6: the equations as written, before any constants are combined, are evaluated in interval arithmetic with up to 128 digits (`opengams/lang/precise.py`), and a variable whose coefficients cancel may have any value within its bounds. If that does not settle whether an equation holds, the status is `7 Intermediate Nonoptimal`, neither optimal nor infeasible, and the message asks to scale the model.
- `option mcp = path`, `miles` or `nlpec` uses these solvers instead, with a logged warning.
- **Macro SAM estimation**: MANAGE-WB's `SAMest.gms` runs from the workbook to the balanced, split SAM. On synthetic workbooks its models have the same rows and columns as in GAMS 55.2. New for it: `display $ condition`, and the two fixes on macros and `EPS` below.
- **Sensitivity analysis and random draws** (`run_sens.gms`) without Windows programs. All of it needs `--allow-exec`:
  - `lhs.exe` in `$call` or `execute` is replaced by a Latin hypercube sampler in pure Python (`opengams/lang/lhs.py`): 13 distributions, restricted pairing and `CORRELATE`, reproducible by seed.
  - `gams.transfer` in embedded Python (`opengams/gdx/transfer.py`) reads and writes GDX files with sets, parameters and aliases, from lists, dicts or DataFrames. pandas is optional.
  - `gams model.gms --x=1 o=run.lst`, also as `%GAMSEXE%`, runs OpenGAMS. With `put_utility 'exec.async'` or `execute.async` it runs in the background; `jobHandle`, `jobStatus`, `jobKill`, `jobTerminate` and `sleep` control it.
  - `put_utility` `gdxin` and `gdxout`, `execute_loadpoint`, `$funcLibIn` with the normal distribution of `stodclib`, and `type a > b` on macOS and Linux.
- **Excel shock files through GAMS Connect** (`opengams/gdx/connect.py`): `$onEmbeddedCode Connect:`, `embeddedCode Connect:` and `ConnectDatabase` with the agents `PandasExcelReader`, `GAMSWriter`, `GAMSReader`, `ExcelWriter` and `PandasExcelWriter`. A block stores all of its symbols or none. Other agents and options raise `NotSupportedError`, and cells that are not what the reader expects are errors that name the cell.
- `opengams run --lst` writes the error message into the listing file if the run fails, and `--gams-arg curdir=…` sets the working directory.
- MCP models in the Python API: `Model(c, "m", problem="MCP", matches={eq: x})`.

### Changed

- **Data are merged at run time** ([#37](https://github.com/star-boy-95/opengams/issues/37)): `gams.set` and a `GAMSWriter` in Python without `mergeType` replaced the records of a symbol; now they are merged, as GAMS documents it. `mergeType='replace'` gives the old result. At compile time `$onMulti[R]` still decides.
- Option values outside the documented range are errors, such as `iterLim = 1.5`, which was rounded, `solveLink = 8` or `decimals = 9`.

### Fixed

- **Unbounded linear models called optimal** ([#40](https://github.com/star-boy-95/opengams/issues/40)): `1000*x - 1000.0000000001*y` with `x =e= y` falls without end, by 1e-10 for each unit, but all `LP` and `MIP` solvers took that for 0 and reported an optimum. They also called models infeasible whose solutions are far out, such as `x = y = 1e10`, and `simplex` called some bounded models unbounded. See [LP and MIP results](docs/FEATURE_SUPPORT.md#lp-and-mip-results).
  - **`LP`**, with every solver: "optimal", "infeasible" and "unbounded" are only reported if rational arithmetic confirms them (`opengams/solvers/duality.py`). Otherwise the model status is 7 (`INTERMEDIATE_NONOPTIMAL`). `bnb` solves its nodes that way, too.
  - **`MIP` with `highs`, `scipy` or `glpk`**: the search of these solvers leaves no proof. Their results are checked against bounds, LP relaxations and, for small models, a short search by `bnb`, and trusted in the cases that the documentation lists.
  - Disputed models with up to 250 rows and columns are settled by a simplex method without rounding in `simplex`, `bnb` and the automatic choice.
  - Numbers count as written: `0.1*x + 0.2*x - 0.3*y` with `x =e= y` is 0, although floats leave 5.6e-17.
- **`optCa` and `optCr` below 1e-6 are respected** by the check of LP solutions; with both at 0, no solution that is worse by 1e-7 is optimal. If one of them is below its default (1e-9 and 1e-6), an external solver calls a `MIP` optimal and nothing confirms it, the model status is 8 (`INTEGER_SOLUTION`).
- HiGHS and SciPy results of unknown status or with a solver error are model status 7, and the automatic choice then uses a built-in solver. GLPK reports models as infeasible or unbounded that its presolver finds to be so; they had model status 14.
- If the presolver of GLPK aborts, which version 5.0 does for some bounds that are nearly equal, the model is solved without it. A crash is solver status 10 instead of an exception.
- `Projection` in GAMS Connect refuses a `text` such as `'{j}'` that names no index, also if there is no record that would get it.
- `m.objEst` was always 0. It is the bound on the objective, or `NA` if the solver gives none.
- `m.numNZ` and the listing count the entries of nonlinear equations, too.
- `m.nodLim = 0` stopped the search at once. It means that no limit is set.
- Changes made in the `records` of a `gams.transfer` symbol were lost.
- The unreachable copies of the JSON export in the command line and in Studio are gone ([#37](https://github.com/star-boy-95/opengams/issues/37)).
- **Violations hidden by huge constants** ([#34](https://github.com/star-boy-95/opengams/issues/34)): with `y.fx = 1e16; x >= 0`, a solver could call `x = 0` a solution of `y - x =e= 1e16 + 8`. The tolerance of 1e-9 of the largest term now only counts as far as variables can still move within their bounds to make up for the violation, and rows with terms above 1e7 are evaluated exactly, as written. This holds for all model types with an objective, with built-in and external solvers. NLP solvers now get large fixed variables of linear rows as part of an exact constant, so they find `x = 1` for `y - x =e= 1e16 - 1`.
- A point at which a function has a value but no derivative, such as `sqrt(0)`, can be a solution.
- The built-in NLP solver is about twice as fast, as it no longer sorts the expression graph for each evaluation.
- **Overflow is an error**: `1e308*2`, a sum or function of finite numbers that overflows, and literals such as `1e400` stop the run, also in `$eval` and `$ifE`. The result was `INF`, which could turn a bound or an inequality off.
- **Constants that floats lose** (`(1e16 + 1) - 1e16` is 0 in floats): every row a solver sees is compared with the equation as written, a linear one by its constant and each coefficient, times the actual bounds of the variable, and a nonlinear one by the largest effect that lost constants and coefficients inside can have within the bounds of the variables; without a bound for it, the row counts as different. Coefficients that are only rounded, such as `1/3`, count where terms of the other sign can cancel theirs, so a nonlinear row with prices times quantities on both sides may need bounds on them. That does not concern solutions of `CNS` and `MCP`, which are checked themselves. If they differ, the model status is `INTERMEDIATE_NONOPTIMAL`, with the names of the equations, instead of `OPTIMAL` or `INFEASIBLE`. The built-in solver for `MCP` and `CNS` solves such models.
- **`CNS` solutions** satisfy bounds, equations and inequalities to 1e-6, however large the numbers are; the tolerance grew with them. As for `MCP`, the equations are checked as written.
- A solution at which some equation is undefined, such as `log(-x) =l= inf` or an `=n=` equation, is no solution.
- **`Model m /all/;` contains only the equations declared before it** ([#32](https://github.com/star-boy-95/opengams/issues/32)). It included later ones, too. Repeat the statement under `$onMultiR` to read `all` again.
- An impossible range such as `a1*b9` is an error. It became one label, and `h01 *h24` became the element `h01` with a text.
- Blanks at the end of a quoted label do not count: `'a '` and `'a'` are the same element.
- A comma between two words with an apostrophe (`a farmer's field, b baker's shop`) separates two elements. The second one was lost.
- A parameter may be called `pi`. The name stood for the number even then.
- **Merged variable and equation records** (`opengams/gdx/context.py`): a record merged from embedded Python or a compile-time load replaces the old one as a whole. A level of 0 or an infinite bound used to leave the old number in place.
- **Equation data in OGDX JSON and CSV files** (`opengams/gdx/ogdx.py`): levels and marginals that were assigned as one constant to 100,000 records or more are written. They were left out.
- A number times `EPS`, and `EPS` divided by a number, is `EPS`, as GAMS 55.2 computes it; it was 0. So are `abs`, `sqr`, `sqrt`, `sign`, `trunc`, `floor`, `ceil`, `mod`, `max` and `min` of `EPS`. In `SAMest.gms`, SAM cells with a split share of zero got a share of one instead.
- Macros replace their parameters in quoted text and drop every `&` there. `"&total&"` became `"total-i&"`, a label that does not exist elsewhere.
- Put files have no blanks at the end of a line, unless `.pc` is 7.
- The symbols listed after `$offEmbeddedCode` are stored all or not at all.
- An equation that contains only fixed variables may be off by 1e-6, whatever the size of its terms, and is evaluated exactly. The tolerance was relative: with `x.fx = 1e16`, `x =e= 1e16 + 8` was dropped by `holdfixed`, or solved without it, and the model reported as optimal. With `holdfixed` this is an error, otherwise the model is infeasible. If it cannot be settled whether the equation holds, as for `1e10*sin(x) =e= 1e10*sin(1)`, the model is at best `7 Intermediate Nonoptimal`. This applies to all model types.
- The character `|` in a model list no longer stops the lexer. MANAGE-WB uses it for endogenous technical change (`e_einn:(einn | frontBGP)`).
- Exporting a linear `CNS` model to `.lp` or `.mps` is an error. The last variable was written as its objective.

## [0.2.0] - 2026-12-24

Runs the World Bank's MANAGE-WB model without GAMS (milestones M1–M6 of the [roadmap](docs/ROADMAP.md)).

### Added

- **Full GAMS preprocessor (`opengams/lang/preprocessor.py`)**: `$ifthen`/`$if` families with tags, scoped variables, `$eval`, `$macro`, `$batinclude`/`$libinclude`, `$onecho`, `$goto`, `$abort`/`$exit`, `$on`/`$off` switches and compile-time variables. MANAGE-WB's `gtapSamV6.gms` and `run.gms` preprocess completely.
- **Exact error locations**: lexer, parser and runtime errors name the original file, line and include chain.
- **`--allow-exec`** (run, check, export; off by default, never in Studio) permits `$call`, `execute` and embedded Python. **`--gams-arg`** sets GAMS options (`optdir=opt`) and double-dash parameters (`--gams-arg=--n=5`).
- **Binary GDX (`opengams/gdx/binary.py`)**: reads and writes GDX version 7 in pure Python, with set texts, variables, equations, domains, aliases, `EPS`, infinities, `NA` and `UNDF`. `$gdxin`, `$gdxout`, the `$load` family, `$unload`, `execute_load`, `execute_loaddc` and `execute_unload` use it, with renaming and projection (`a<b.dim1`). OGDX JSON files still work everywhere, and now store equation types. Each load statement checks domains against the sets it leaves behind, in whatever order the symbols are listed, and a failed `execute_load` changes nothing.
- **Built-in `gdxxrw` (`opengams/gdx/excel.py`)**: `$call gdxxrw ...` and `execute 'gdxxrw ...'` run inside OpenGAMS on `openpyxl` (`pip install opengams[excel]`), for reading and writing `.xlsx`.
- **Excel formulas without a stored result**: `gdxxrw` computes them when it reads a workbook that `openpyxl` or GAMS Connect saved, so LibreOffice or Excel is no longer needed in between. It covers arithmetic, `&`, comparisons, references across sheets, `IF`, `HLOOKUP`, `MAX`, `SUBSTITUTE`, `ADDRESS` and `COLUMN`; anything else still reads as blank with a warning.
- **MANAGE-WB baseline test (`tests/test_m5_baseline.py`)**: `run.gms` for Ghana, 2015–2050, started from the bridge file of the GAMS reference run, matches that run in all years: GDP within 1e-4, sector output within 1e-3. It needs private files and is skipped without them.
- **Embedded Python (`opengams/lang/embedded.py`)** at compile and execution time with `--allow-exec`: `gams.get`, `gams.set`, `gams.db`, `gams.ws` and `gams.printLog`. Environment variables it sets reach `%sysenv.x%`. GAMS Connect raises `NotSupportedError`.
- **Sparse execution engine (`opengams/lang/evaluator.py`, `storage.py`)**: statements and equations are compiled once into closures, and `$` conditions, set filters and zero factors are joined through hash indexes instead of walking the Cartesian product. MANAGE-WB's `gtapSamV6.gms` runs from start to finish for Ghana without GAMS, and its balancing problem has the same rows, coefficients, bounds and levels as the one GAMS generates. A loop sees changes its body makes to its `$` condition, and `0 * INF`, `0 * NA` and `0 * UNDF` are never skipped.
- **Exact extended range arithmetic (`opengams/lang/arith.py`)** for `EPS`, `NA`, `UNDF` and infinities, following the GAMS tables, with `mapVal` and `$onUndf`.
- **Statements**: `singleton set`, `acronym`, `alias(x,*)`, `file`/`put`/`put_utility`, `repeat`, `break`, `continue`, `abort` with symbols, `option kill=x.lo`, `option seed`, set filters as indices, equation heads such as `e(ts(t))..`, symbols without declared domain, models built from models, `[]` and `{}`.
- **Functions** `uniform`, `uniformInt`, `normal`, `timeElapsed`, `execError`, `heapSize`, `centropy`, `edist`, `errorf`, `frac`, `fact` and more; **attributes** `.scale`, `.range`, `.tl`, `.te`, `.ts`, `.off`, `.len`, and `numinfes`, `suminfes`, `resgen`, `optfile`, `solvelink`, `savepoint`.
- **`execute 'command'`** and `errorLevel`, with `--allow-exec`; the literal `na` in expressions.
- **`$onmulti`, `$onmultir` and `$ondotl`** semantics at run time.
- **`CNS` models**: `Solve m using CNS;` (no objective), a squareness check (equality rows vs. unfixed variables), model status `16 Solved`, `option cns = ...`, and CNS models in the Python API.
- **Functions `ncpvupow`, `ncpvusin`, `sigmoid`** in expressions and equations, with exact first and second derivatives.
- **Optional IPOPT solver (`ipopt`)** for NLP, QCP, DNLP and CNS, driven by a compiled tape with exact sparse Jacobian and Lagrangian Hessian (`opengams/solvers/nlsystem.py`). Stationary points are certified as locally optimal only after ruling out saddles and maxima, and CNS models as solved only when IPOPT converged and the unscaled residuals vanish. It is the default for CNS and for nonlinear models above 500 rows or columns when installed. Requests for `conopt*`, `knitro`, `minos` or `snopt` use IPOPT instead, with a logged warning and a note in the solver message.
- Optional extras `ipopt`, `excel` and `manage`; model attributes `domlim`, `resusd` and `iterusd`.
- MANAGE-WB simulations run from the baseline's GDX file. For Ghana, 2015–2030, `none` reproduces the baseline, and `numtest` (exchange rate +10%) raises nominal GDP by 10% and leaves real GDP and sector output unchanged, all within 1e-6 (`tests/test_m6_scenarios.py`).

### Changed

- IPOPT runs on one OpenMP thread unless `OMP_NUM_THREADS` is set. Threads made these sparse solves several times slower, and different from run to run.
- Comparisons and conditions are exact: `1e-20` is true, and values within `1e-12` are no longer equal.
- `a ** b` with a negative `a`, and `power(a,n)` with a fractional `n`, are errors in numeric expressions, as in GAMS.
- Sets are visited in the order of the program's labels; `ord` and lags are refused on a set whose data come in another order.
- `holdfixed` removes fixed variables from the generated model, and variables without any coefficient are left out, so `numvar` and `numequ` agree with GAMS.
- After an unsuccessful solve, `.l` and `.m` keep the last point of the solver instead of being cleared, if it returned one.
- `%name%` follows GAMS scoping: `$set` is visible in included files but no longer in the including file, and quotes around a value are removed.
- `execute_load` leaves out records outside the declared domain, as GAMS does, and logs how many; use `execute_loaddc` to make them an error. `execute_unload` writes binary GDX unless the file name ends in `.json`.
- `%sysenv.x%` and the names of included, GDX and Excel files match without case when there is no exact match.
- Defining an equation or the list of a model twice is an error unless `$onMultiR` is active. The second definition replaced the first one silently.
- A name can only be declared as one kind of symbol. `Alias (i,a); Set a / w /;` ignored the new set, and a parameter and a variable could share a name. `execute_load` without a list checks all names before it loads anything.
- `$include` looks in the working directory before the including file's directory, and tries the `.gms` extension.

### Fixed

- Redeclaring an equation (`Equation e(i);` after `e(i)..`) keeps its definition, attributes and type. It dropped the definition, so later solves left the equation out without an error. A redeclaration with another dimension or other domain sets is an error and changes nothing, and so is a definition whose labels or sets do not fit the domain, position by position in multi-dimensional sets ([#30](https://github.com/star-boy-95/opengams/issues/30)).
- A declaration that fails changes none of its symbols. `Positive Variable x / m 9, u.l 3 /;` for a scalar `x` was an error, but left the new type and marginal behind.
- `Model m;` after `Model m / e /;` keeps the equations and the options of the model. It silently became a model of all equations.
- The names in a model list count in their order, so `/ m - e + e /` and `/ m - e + all /` contain `e`. It was left out, which MANAGE-WB's shock files `BalGrowth`, `redGhg` and `fixSectSpecFac` depend on.
- `Alias` refuses to change an alias of another set. An acronym repeated in one statement no longer shifts the numbers of those after it.
- An index list such as `p(m,mm)` over the domain `(i,m,i)` is tested. The halves of two tuples of `m` passed as one.
- A variable or equation declared without domain cannot be used both with and without index. After `e.m = 7; e.l('u') = 2;` it held records of both kinds, and `execute_unload` failed.
- Comparisons between two equal infinities, and `$` conditions on `NA`, gave the wrong result.
- Redeclaring a scalar or parameter without data keeps its values instead of resetting them.
- An unclosed `$ontext` raises an error instead of silently dropping the rest of the file.
- `RecursionError` on equations, assignments and conditions with thousands of terms; long linear sums now build in linear time.
- `$load` and `execute_load` read acronym values, matched by name. They raised an error, which stopped every MANAGE-WB simulation at the file its baseline had written.
- A scalar that is 0 in a GDX file replaces the scalar's data under `$onMulti`. It was skipped, so a flag declared as 1 stayed on.
- A symbol declared without domain gets its dimension from the equations that use it even if a load comes before the first solve. The load refused it as a scalar.
- A domain declared after the symbol was used or loaded replaces the inferred one and is enforced, also on the records already there. Redeclaring a variable, parameter, table or scalar with another dimension is an error, with or without data; multi-dimensional sets count with all their positions.
- A failed `$load` line changes nothing, as `execute_load` already did, and `$unload` writes acronym values.

## [0.1.2] - 2026-12-24

### Fixed

- **External Ruiz scaling & dropped-coefficient protection (`opengams/solvers/external.py`, `opengams/solvers/registry.py`)**:
  - Pre-normalized single-variable constraint rows before the column sweep so row multipliers (e.g., `1e6*x <= 1e6`) never crush coefficients in the objective row (`z = x - 1e6*y`).
  - Added a post-scaling minimum-coefficient guard, checked HiGHS `addRow` `kWarning` statuses with automatic unscaled retry, and refused to certify `OPTIMAL` if HiGHS/SciPy drops coefficients below `small_matrix_value`.
  - Applied Ruiz scaling to SciPy MIPs only when coefficients or bounds are extreme (fixing rare wrong `OPTIMAL` on ordinary `1e±3` explicit `--solver scipy` MIPs).
  - Intersected valid `BINARY` bounds with `[0, 1]` during CPLEX `.lp` and `.mps` export so `set_upper((), 2)` matches native solves.
  - Extended high-precision auto-routing and `auto`-mode fallback (`ERROR_UNKNOWN`, SciPy `INFEASIBLE`/`UNBOUNDED` confirmation) to handle padded low-variable models up to 1,000 rows and HiGHS `kUnboundedOrInfeasible` MIPs cleanly.
- **Simplex dual feasibility & scaling (`opengams/solvers/simplex.py`)**:
  - Extended `_check_dual_feasibility` to verify inequality equation dual signs, complementary slackness, and per-column scale-aware variable reduced costs (`1e-10*y`), retrying with `enter_tol=1e-16` and refusing to certify `OPTIMAL` if dual feasibility still fails.
  - Guarded unconstrained bounded column scaling against blowing up `|c_j| / col_scale[j]` past `1e10` (fixing `max x - 1e7*y` with `y.up = 1e8`).
- **NLP feasibility alignment, objective elimination & offset tolerance (`opengams/solvers/nlp.py`)**:
  - Aligned `compute_violations` with `verify_primal_feasibility`'s row-norm check (`row_norm < 1.0`), eliminating false `LOCALLY_INFEASIBLE` on feasible convex QPs such as `0.6*x <= 2.5`.
  - Replaced `abs(coef) > 1e-15` with `coef != 0.0` in `_find_eliminable_obj_eq` so tiny caps on `z` (`1e-15*z <= 1e-11`, `1e-16*z <= 1`) are never ignored.
  - Switched flat-tail monotone descent thresholds to `math.ulp(max(1, |obj|))` (catching `max 1e11 + log(x)` with `x.up = 1e12`).
- **Language, AD, Python API & OGDX (`opengams/lang/runtime.py`, `opengams/lang/parser.py`, `opengams/lang/ad.py`, `opengams/api.py`, `opengams/gdx/ogdx.py`)**:
  - Preserved exact nonzero RHS values (`<= 1e-15`) during equation generation in both `.gms` and `OpenGAMSPy` (`1e-16*x <= 1e-16`).
  - Fixed reverse-mode AD derivative of `power(x, b)` for `0 < |b| < 1e-15` (`1e16*(power(x, 1e-16) - 1)`).
  - Made `load_ogdx` strictly schema-validated and fully transactional so malformed OGDX files raise `OpenGAMSError` without mutating existing symbol bounds.
  - Rejected bare variable references (`r = x;`) without attribute suffixes in numeric expressions and added the standard GAMS `trunc()` built-in function.

## [0.1.1] - 2026-12-23

### Fixed

- **Simplex equilibration & ratio test (`opengams/solvers/simplex.py`)**: Replaced geometric-mean column scaling with non-compounding infinity-norm Ruiz equilibration preferring multi-variable rows, and added a fallback ratio test down to `1e-13 * row_norm` when no pivot exceeds `1e-11` so mixed-scale LPs (e.g., `1e4*x + 1e-4*y <= 1e4` and `x + 1e-11*y <= 1` alongside `1e-11*x + y >= 1`) never return false `OPTIMAL` or `UNBOUNDED`.
- **NLP certification & symbolic unboundedness proof (`opengams/solvers/nlp.py`)**: Scaled KKT stationarity tolerance by objective gradient norm (rather than `|obj_val|`), added inequality complementary slackness checks in both the outer AL loop and final KKT gate, added an offset-invariant monotone multiplicative-step check to catch flat-tail premature stops (`max 1e6 + log(x)` s.t. `x <= 1e12`, `max sqrt(x) - 1e-6*x`) without demoting nonconvex local minima, and replaced numerical ray probing with an iterative symbolic asymptotic leading-term prover (`_asymptotic_leading_term`) so `UNBOUNDED` is certified only when a feasible infinite ray is mathematically proven (preventing false `UNBOUNDED` on bounded objectives like `x - exp(x/1e18)` or `power(log(2+x),5)/(1+power(log(2+x)/1000,5))`).
- **MIP zero-gap certification (`opengams/solvers/mip.py`)**: Removed hardcoded `OPT_PROOF_TOL` in both incumbent pruning and rounding-verification branching when `optca = optcr = 0` so tiny-objective improving branches (`1e10 + 1e-5*y` and `1e-10*y` s.t. `y <= 1e7*x`) are never pruned prematurely.
- **External solvers & Ruiz scaling (`opengams/solvers/external.py`, `opengams/solvers/registry.py`)**: Added 4-sweep continuous-column-first Ruiz equilibration and exact free-objective constant-offset shifting (`_compute_obj_shift`) to `HiGHSSolver` and `SciPySolver`, applied `_clean_zero` in scaled space before unscaling (preserving tiny valid primal values like `x = 1e-13`), aligned HiGHS `small_matrix_value` with its `1e-12` lower bound, and restored balanced auto-routing thresholds.
- **Feasibility verification, API domains, OGDX & CI (`opengams/ir.py`, `opengams/api.py`, `opengams/gdx/ogdx.py`)**: Restricted `verify_primal_feasibility` row tolerances strictly to variables appearing in each row, enforced declared-domain key validation in `OpenGAMSPy` `Equation.__setitem__`, wrapped non-numeric OGDX values in `OpenGAMSError`, and added live `glpsol` (GLPK) coverage alongside `highspy` and `scipy` in CI.

## [0.1.0] - 2026-12-23

### Added

- **GAMS Algebraic Modeling Language (`opengams.lang`)**:
  - Preprocessor supporting `$title`, `$stitle`, `$ontext`/`$offtext`, `$set`/`$setglobal`/`$setlocal`, `%macro%` expansion, `$eolcom`, `$include` (with call-stack cycle detection and optional sandboxing), and strict allowlist rejection of unsupported directives.
  - Recursive-descent parser for `.gms` models supporting `Sets`, `Alias`, `Scalars`, `Parameters`, column-aligned tab-aware `Table` blocks, `Free`/`Positive`/`NonNegative`/`Negative`/`Binary`/`Integer` variables (including inline `/ lo, up, fx, l, m /` blocks), `Equations` (`=e=`, `=l=`, `=g=`, `=n=`), `Model` declarations (including `/ all - eq /` exclusions and multi-model lists), `Solve`, `Display`, `Option` (including `clear`/`kill` and display formatting), `Loop`, `If`/`ElseIf`/`Else`, `While`, `For`, `Abort`, and `execute_load`/`execute_unload`.
  - Algebraic instantiator with strict arity, domain, and controlled-index validation, parallel RHS-first indexed assignments, multi-dimensional set binding, lead/lag indexing (`t-1`, `t++1`, dynamic lags), dollar conditionals, `eps` truthiness, and GAMS half-away-from-zero `round()`.
  - Iterative reverse-mode Automatic Differentiation (`opengams.lang.ad`) with exact domain validation, structural objective separability analysis, and iterative `.to_gams_str()` serialization.
- **Built-in Zero-Dependency Solvers & External Adapters (`opengams.solvers`)**:
  - Pure-Python Two-Phase Simplex LP solver (`simplex`) with 4-sweep Ruiz row/column equilibration, Bland anti-cycling, shadow-matrix dual extraction, `reslim` enforcement, and primal/dual verification.
  - Pure-Python Branch-and-Bound MIP solver (`bnb`) with upfront discrete bound tightening, fixed-LP subproblem verification against Big-M leakage, interrupted-node preservation, feasibility-MIP check on unbounded relaxations, and true optimality-gap/incumbent status reporting.
  - Pure-Python PHR Augmented Lagrangian + Projected L-BFGS NLP/QCP/DNLP solver (`auglag`) with symbolic objective elimination, exact equality/inequality dual signs, singular-start recovery, diagonal saddle escape, unboundedness detection, and unscaled KKT stationarity certification.
  - External solver adapters (`highs`, `scipy`, `glpk`) with pre-solve discrete tightening, row equilibration, gap/timeout status mapping, and standard CPLEX `.lp` and `.mps` (with `OBJSENSE` and fixed binaries) exporters.
  - Centralized pre-solve validation (`validate_problem`) and post-solve feasibility verification gate (`verify_primal_feasibility`) in the solver registry.
- **Python Modeling API (`opengams.api`)**:
  - GAMSPy-inspired `Container`, `Set`, `Parameter`, `Variable`, `Equation`, `Model`, and `Sum` with full operator overloading, model-scoped variable projection, domain validation, chained-comparison rejection, and full-precision `.to_gams()` export.
- **Reporting, OGDX Data Exchange & Built-in Model Library**:
  - Classic GAMS `.lst` listing generator (`opengams.reporting.listing`) and JSON serializer.
  - Open GAMS Data Exchange (`opengams.gdx.ogdx`) JSON/CSV reader & writer preserving `eps`, variable bounds, and equations with domain checks.
  - Seven built-in models (`trnsport`, `diet`, `production`, `knapsack`, `facility`, `portfolio`, `cobb_douglas`).
- **CLI & OpenGAMS Studio + MIRO Web IDE (`opengams.cli`, `opengams.studio`)**:
  - CLI subcommands: `run`, `check`, `export`, `solvers`, `library`, and `studio`.
  - Zero-dependency local Studio & MIRO web IDE with per-session CSRF token (`X-OpenGAMS-Token`), `Host`/`Origin`/`Content-Type` validation, loopback-only default (`--allow-remote` + `--allowed-host`), disabled file I/O sandboxing, HTML attribute escaping, and interactive scenario comparison.

[Unreleased]: https://github.com/star-boy-95/opengams/compare/v0.4.2...HEAD
[0.4.2]: https://github.com/star-boy-95/opengams/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/star-boy-95/opengams/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/star-boy-95/opengams/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/star-boy-95/opengams/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/star-boy-95/opengams/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/star-boy-95/opengams/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/star-boy-95/opengams/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/star-boy-95/opengams/releases/tag/v0.1.0
