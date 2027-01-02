# The Rust Engine

**Since 0.8.0, OpenGAMS runs programs in an engine written in Rust.** It comes with `pip install opengams`, as the package `opengams-fast`. The commands are the same as with the Python engine, and most models run in both.

**The Python engine is still there.** It runs programs that need something Rust does not have, where it is safe to start again ([section 4](#4-when-rust-cannot-run-something)), and every program on computers without a ready-made package. You can also choose it yourself: set `OPENGAMS_BACKEND=python` (see [section 2](#2-choose-the-engine)).

## Whom it helps

Most models finish sooner than with the Python engine, which was the default until 0.7.3. Large models with many assignments, loops and solves gain most. Programs that spend their time in one long solve, in proving the optimum of small integer models, or in Excel files and Python code can gain little or nothing.

Seconds for the whole command `opengams run`, on one Linux server:

| Model | Solves | 0.7.3, Python (default then) | 0.7.3, Rust | 0.8.0, Rust (default now) |
| --- | ---: | ---: | ---: | ---: |
| CGE model, 14 sectors (`MCP`) | 4 | 2.3 | 0.8 | 0.8 |
| CGE model over 10 years (`MCP`) | 20 | 1.8 | 0.7 | 0.7 |
| CGE model over 30 years (`CNS`) | 60 | 2.4 | 0.7 | 1.2 |
| Input-output model, 60 sectors (`LP`) | 64 | 2.9 | 0.8 | 0.7 |
| Trade between 20 regions, gravity (`MCP`) | 2 | 3.1 | 0.4 | 0.3 |
| Balancing an accounting matrix, cross entropy (`NLP`) | 3 | 0.5 | 0.3 | 0.3 |
| Growth model, 300 periods (`NLP`) | 1 | 0.7 | 0.7 | 0.3 |
| DICE 2013 (`NLP`) | 3 | 3.4 | 2.9 | 2.1 |
| DICE 2016 (`NLP`) | 4 | 3.4 | 1.6 | 4.4 |
| PyDICE 2023 (`NLP`) | 4 | 6.4 | 2.8 | 6.9 |

**If you used the Rust engine of 0.7.3 before, some models now take longer**, because 0.8.0 checks more and tries to improve the optimum. Most small programs of our tests took a little less time than before. DICE 2016 and PyDICE take more than twice as long. Models that stay without a confirmed answer can also take longer. Times depend on the model, the output, the computer and the solver.

### Memory

With `opengams run`, also with `--lst` and `--ogdx`, solving the same model many times needs little more memory than solving it once. A long listing waits in the temporary folder. A model or data that grow in the program still need more.

Python (`ctx.solves`), Studio and `--json` keep every solve, because their result contains them. If memory runs out in Python, the error says after how many solves. With `record_solve`, `ctx.solves` stays empty ([example](GETTING_STARTED.md#run-a-gms-model-from-python)). The results of `display`, the current data and what your function stores still stay in memory.

## 1. Install

Activate the virtual environment where OpenGAMS is installed (see [Installation](GETTING_STARTED.md#1-installation)), then run:

```bash
pip install --upgrade opengams
```

This installs or updates both packages, `opengams` and `opengams-fast`. They must have the same version. You do not need Rust.

HiGHS and Clarabel are included. For nonlinear models such as CGE models, also run `pip install "opengams[ipopt]"`. Without IPOPT, OpenGAMS uses its built-in solvers, which suit small models, and a model that asks for `conopt` or a similar solver stops with a message.

**Supported computers:** see [which computers get which engine](GETTING_STARTED.md#which-computers-get-which-engine).

On other systems, such as Alpine Linux and 32-bit systems, the Python engine runs every program. If that happens although your system is in the list, [update `pip` and install again](GETTING_STARTED.md#which-computers-get-which-engine).

## 2. Choose the engine

You need not set anything. To choose, use the environment variable `OPENGAMS_BACKEND`:

| Setting | What OpenGAMS does |
| --- | --- |
| `auto` | Tries Rust first. If Rust cannot run something, switches to Python and says why (the default). |
| `rust` | Runs in Rust only; stops with an error if Rust cannot run something. Useful for testing. |
| `python` | Uses the Python engine only. |

Set it in your terminal before starting `opengams` (or Python). It stays active until you close that terminal.

On macOS and Linux:

```bash
export OPENGAMS_BACKEND=python
opengams run trnsport.gms
```

On Windows (Command Prompt):

```bat
set OPENGAMS_BACKEND=python
opengams run trnsport.gms
```

On Windows (PowerShell):

```powershell
$env:OPENGAMS_BACKEND = "python"
opengams run trnsport.gms
```

This applies to `opengams run`, `check`, `export`, `studio`, `manage` and `run_gams` in Python. On macOS and Linux you can also set it for one command: `OPENGAMS_BACKEND=python opengams run trnsport.gms`.

## 3. See which engine ran

Run `opengams doctor` in the same terminal:

```bash
opengams doctor
```

Look at the `engine` line: `Engine: Rust ...` means that programs start in Rust; `Engine: Python ...` means that they run in Python, and the `Detail:` line says why. `doctor` shows the engine that is set and installed, not the one that ran an earlier program. `opengams solvers` lists the solvers that this engine offers.

OpenGAMS prints nothing extra when Rust runs the whole program. If it switches to Python, it prints one line on stderr:

```text
OpenGAMS: using Python for model.gms line 12 (...)
```

## 4. When Rust cannot run something

Without a setting, or with `OPENGAMS_BACKEND=auto`:

- **Before any external command** (`$call`, `execute`, embedded Python or GAMS Connect): OpenGAMS undoes Rust's file changes, runs the program from the start in Python, and prints one line saying why.
- **After an external command has started**, or if file changes cannot be undone safely: OpenGAMS stops with an error so external commands never run twice. Set `OPENGAMS_BACKEND=python` to run the program in Python.
- **Model errors** (syntax errors, division by zero, `abort`, missing files): reported directly; OpenGAMS never restarts a broken program in Python. Files that the program has already written stay, as with the Python engine. Rust's file changes are undone only for the change to Python.
- **Python functions called during solves** (`solve_callback`, `record_solve`): they work in Rust. They can read `rt.ctx`, but a change to it stops the run with an error; change symbols between two programs instead. During a solve in the background (`solveLink` 3, 4, 6 or 7) they cannot read `rt.ctx`. Once such a function has been called, OpenGAMS no longer starts again in Python. A solver of your own that you add with `DEFAULT_REGISTRY.register` works only with the Python engine: OpenGAMS switches to Python if a program names it, for example with `option lp = mysolver;`. To use one for every solve in Rust, use `solve_callback`.
- **Models built in Python** (`opengams.api`, `solve_problem`): Rust solves them. `ipopt_options` reach IPOPT as in Python. If IPOPT refuses one, Python runs the solve and gives the error. `dependency_detector` is refused in both engines, because IPOPT 3.14 can crash with it. An equation that is only given as a Python function (`nl_eval`) needs Python.
- **Several programs on one `GAMSRuntime`** (Python code only): the next program starts from `rt.ctx`, with the changes you made to it. All programs of a runtime run in the engine of the first one. If a later one needs something that Rust lacks, OpenGAMS stops with an error; set `OPENGAMS_BACKEND=python` before the first program. A program that is refused before it starts, for example because of a typing error, leaves `rt.ctx` as it was, and so does one that you stop with Ctrl+C.

With `OPENGAMS_BACKEND=rust`, any unsupported feature stops with an error (and undoes its file changes if no external command has run yet, within the limits of [section 6](#6-how-files-are-treated)).

## 5. What stays the same and what may differ

**Stays the same:** the commands, `--allow-exec` and the safety rules of Studio, the layout of listings and the format of GDX files. Both engines check every solution against the equations of the model before they report it as solved.

**Check when you move a project:** the notices of the engine, the model status and your key totals. The values in a listing or GDX file depend on the result of the run.

**May differ:**

- **Last digits:** numbers after a solve can differ in the last digits because of rounding order or a different solver path. With IPOPT they can also depend on the processor.
- **One of several equally good solutions:** where a model has several optimal points with the same objective value, Rust and Python can return different points.
- **Equation systems:** where the equations determine every variable (most CGE models), Rust also tries Newton's method and uses its solution if the solvers that Python uses find none. So it can solve models that Python leaves open. `option cns = ipopt;` (or `nlp`, `mcp`) skips this step.
- **Equation systems in very small units** (`MCP`, `CNS`, `NLP` with a dummy objective): where quantities are about 1e-4 or smaller, a point can pass the check although it is several percent off. Rust then moves it to the solution next to it, and Python returns it as it is. If a model has such quantities, its other levels can differ from Python as well, by about 1e-9.
- **Optima in small or large units** (`NLP`, `DNLP`, `QCP` with an objective): Rust also tries to improve the point that a solver returns, in the units of the model. Python does not. There, late periods of a growth model or quantities near 1e-6 can still be several percent off, and models with values above 1e6 often end with status 7. See [what an optimum promises](FEATURE_SUPPORT.md#lp-and-mip-results).
- **Equation systems in large units** (`MCP`, `CNS`, `NLP` with a dummy objective): with levels of 1e10 or more, rounding alone can miss the tolerance of 1e-6, even at the right solution. Rust then computes the solution to more digits and checks it there. Python leaves such a model open.
- **What is accepted:** some programs run in only one engine. Rust stops at `.scale` of an integer variable and at some uses of `not` with a missing value, where Python goes on. Rust takes `ifthen` with a variable in its condition, which Python refuses. Rust also leaves out more equations without variables, so `m.numEqu` can differ.
- **How much is proven:** one engine may confirm a result that the other leaves open, with status 6 or 7 ([what they mean](GETTING_STARTED.md#what-the-model-status-means)). The solution itself is often the same. These cases are known:
  - An equation that holds almost, but not exactly. With `sqr(x) =e= -1e-7`, `option mcp = mcp;` and `x.l = 2`, Rust reports 7 and Python 5. The two sides come very close, although no number solves the equation. The start and the limits matter.
  - Linear models in which a product of roots differs from another coefficient only beyond the 15th digit, such as `sqrt(2)*sqrt(2)` and `2`: Rust reports 7 or 6.
  - Integer nonlinear models: with `optCr = 0`, Rust can report `8 Integer Solution` where Python reports `1 Optimal`.
  - A nonlinear model that reaches `iterLim` after one or two steps: Python can still prove the minimum of a sum of squares, Rust reports where it stopped.
  - Some integer models with `option mip = scipy;`: Rust reports 8, Python 1.
- **Other local points:** from a poor starting value, a nonlinear model can also stop at another local point.
- **Solver messages and iteration counts:** the text below `SOLVER` in the listing and `iterusd` can differ.
- **Messages in the terminal:** what embedded Python prints appears when its block ends, not line by line.
- **Solvers:** Rust includes HiGHS and Clarabel. `--solver scipy` uses the same HiGHS with the settings of SciPy, and results name it `HIGHS`. GLPK, SCIP and Bonmin work only with the Python engine: `auto` switches to Python if you name an installed one. After a `$call` it cannot switch any more if only an included file names the solver. OpenGAMS then stops and tells you to set `OPENGAMS_BACKEND=python`.
- **GDX files byte by byte:** files with the same values can differ in their bytes.
- **Solve times and process numbers:** these vary between runs.

### Known limits

**Results that can be wrong although the status is good**

- **Very small units.** The engine now searches on for the exact optimum where the objective is tiny, and in our tests policy models gave the same rates in decimals as in percent. This is no proof for every model. Choose units in which typical values are near 1. To test a result, solve the model in two different units and compare. This also holds for `option qcp = clarabel;`, which can stop early if the objective is below about 1e-6.
- **Policy and dynamic plans in tiny units or without IPOPT.** In quadratic plans with levels below about 1e-4, a variable can stay held at a bound against its price with status 2 (same as in 0.7.3). In multi-period policy plans with a lower bound on the rate written in decimals, 3 of 25 test models were confirmed with a wrong plan without IPOPT (same as in 0.7.3; all right with IPOPT). Install `opengams[ipopt]`, write rates in percent rather than decimals, or multiply a tiny loss function by a large constant such as `1e6` (which also helps flat impulse-response fits).
- **Flat objectives and large quantities.** If the objective hardly changes near the optimum, some levels can be several percent off with status 2. Without IPOPT, one level of a blending model in units of 1e6 was 3 % off, and one parameter of a fit to impulse responses 0.9 %. With IPOPT both were right. If the optimum lies at levels of 1e10 or more and the start is 0, the search can even stop near zero, far short of those levels, with status 2, because the slopes there are too small to notice. Give a start of the right size, or use larger units. Solve the model in other units too and compare the levels, and install IPOPT for estimation.
- **Limits that are very low.** If `iterLim` or `resLim` ends the search for a better point, the point found before can keep status 2, and no message says so. Some levels can still be several percent off. Raise the limit and compare the levels.
- **A model without an optimum.** If the objective only comes closer and closer to a limit as a variable grows, no optimum exists: for example if you minimize `exp(-x)` or maximize `1 - 1/sqrt(1+x)`. Since 0.8.1 a second check withdraws status 2 for such models, and they end with status 7. In rare forms the wrong 2 remains, with and without IPOPT, for example if another equation only reports a value with very large numbers ([#224](https://github.com/star-boy-95/opengams/issues/224)). Give such a variable an upper bound.
- **Saddle points.** Where the objective is flat, only several variables together may lead to a better point. Rust looks for such a way before it reports `2 Locally Optimal`, but finding none is no proof. If it could not finish, the message in the log and the listing can end with "It may be a saddle point: that check was not finished" and the reason, for example more than 2,000 variables. The status is still 2. A GAMS program cannot read this sentence; in Python it is in `result.message`. Start from other values and compare the objectives, or try `option nlp = ipopt;`. If the sentence is missing, that is no assurance. Rust can miss a better point without it, for example:
  - if the search starts exactly on a very flat saddle point, where all slopes and curvatures are 0;
  - in models with more than 50 variables, where the search stops after about the time of the solve itself, at most 1 second;
  - if repeated equations, or chains of equations, tie these variables to others and the start is very close to the saddle point.
- **Several solutions.** A model with several optima, such as a curve fit, ends at one of them, and 0.8.0 can choose another one than 0.7.3. Try several starts and compare the objectives. If a model has a dummy or a fixed objective and fewer equations than free variables, any solution of the equations can come out, also one far from the start. For some of these models the solver message says how many variables are open. Fix them, or add the equation that is missing. This happens, for example, if a condition drops the equation of a good whose share is 0, but not its variable.

**Models that can end without an answer (status 6, 7 or 14)**

- **Very large market models.** Linear complementarity models (`MCP`) with more than 2,000 pairs and many variables at bounds may not be solved. The public coal market model COALMOD-World, with 10,311 pairs, ended with status 6 after a minute. Set initial levels from a smaller version of the model or a nearby scenario, and check the solve and model statuses before you use the results.
- **Very large units.** Levels above about 1e9 are often solved, but not always, and can take until the time limit: for example growth models over 300 periods, large accounting tables with every cell filled, or blending models in units of 10,000 or more. An `MCP` in units of 1e6 or more can end with `5 Locally Infeasible` although it has a solution. Climate models in single dollars often end with status 7. Count money in millions.
- **No fixed price in a large model.** An economy with 250 sectors, a welfare objective and no fixed price ended with status 7 after a minute. Fix one price, the [numeraire](GETTING_STARTED.md#if-a-nonlinear-model-does-not-solve).
- **A last period without a limit.** In a model over time, an equation such as `r(t+1) =e= r(t) - q(t)` does not limit `q` in the last period. If the objective rewards `q`, it can grow without end there. Two resource models over 250 periods then ended with status 7 and a last `q` above 1e20, after 2 to 3 seconds instead of the 1.1 of the Rust engine of 0.7.3. With an upper bound on `q`, or with `q` fixed in the last period, both were solved at once. If you see such a level, look for the missing limit.
- **Scenarios that are impossible.** If a scenario has no solution, the engine searches longer than the Rust engine of 0.7.3 before it gives up. A small CGE model with a spending target that cannot be reached took 10 seconds instead of 2 for three solves. [Start every scenario from the base solution](GETTING_STARTED.md#if-a-nonlinear-model-does-not-solve), so that the next one is not lost too.
- **Switches with a "big M".** Debt or tax rules written with binary variables and a very large constant can end without a confirmed solution. Count in millions and leave `optCr` at its default. A debt rule over 40 years stayed open in single dollars and with `option optcr = 0;`, and was solved at once in millions with the default. Keep the constant as small as the model allows, but not smaller: a constant that is too small forbids right solutions, and the model can become infeasible.
- **Accounting tables whose totals do not agree.** If row and column totals differ by a small amount, the search can run until the time limit. Compare the sums of the totals before you balance the table.
- **One very long equation.** The variance of 1,200 assets with a complete covariance matrix, written as one double sum, needs 17 GB of free memory; 1,000 assets need 12 GB. With less, the solve ends with status 7. Use one variable and one equation per asset instead, `d(i).. v(i) =e= sum(j, q(i,j)*x(j));` with `sum(i, x(i)*v(i))` in the objective.
- **Accounts that do not balance.** If income and spending differ in the data, also only by rounding, no exact solution exists. Without a fixed price the model can stay open. With a fixed price it can end with status 1 although the market whose equation is not used does not clear. First balance the data, then fix one price, the [numeraire](GETTING_STARTED.md#if-a-nonlinear-model-does-not-solve), and check that market after the solve. A very small difference can pass unnoticed.
- **Variables of which only the sum or the difference counts**, such as assets and debt. In our tests about 1 % of the models with such a pair ended with status 7. If you need each of them, add the rule from your model that decides it. Do not simply fix one: that can change the optimum.
- **Data that do not balance.** An economy that keeps all its markets (as an `NLP` with a dummy objective; a `CNS` must be square) has an equation that repeats the others, but only up to the rounding of its data. Rust allows for this rounding. If the data miss the balance by more, the model stays open: correct the data, leave this equation out, or add a variable that takes up the difference.
- **Products and third powers of variables.** If the first point found is a saddle point, the engine goes on from a better point nearby. In rare cases it then ends with status 7. Another start often helps, or the default solver if the program names one.
- **Nonlinear models without IPOPT.** The built-in solver suits small models. In our tests about 3 of 10 gravity models stayed open with it. Volatility models (GARCH), fits to impulse responses, and growth models over many years can also stay open or take long. Install IPOPT.
- **`CNS` models without IPOPT.** The search can end with `5 Locally Infeasible` if the solution nearest to the start lies outside the bounds, although another one lies inside. An example is `sqr(x) =e= 4` with `x.lo = -1` and the start `-0.5`: the solution -2 is not allowed, 2 is. Another start helps, here `x.l = 1`, or IPOPT.
- **Large linear models with very small or very large coefficients.** They solve best with coefficients between about 1e-3 and 1e4. With rows in units of 1e-5 or 1e8, most input-output models with 1,000 columns ended with status 6 or 14. [Change the units of these rows](GETTING_STARTED.md#large-linear-models).
- **`abs`, `min` and `max` of variables.** An optimum at a kink mostly ends with status 7, also if it is right, and the search can take up to 30 seconds. If a cost with `abs(a(i) - m)` and a positive weight is minimized, use a variable `d(i)` in the cost instead, with two equations: `above(i).. d(i) =g= a(i) - m;` and `below(i).. d(i) =g= m - a(i);`.
- **Coefficients calculated by division.** A large linear model with such coefficients and several optima can end with status 7 although the point is right.
- **`beta` and `logBeta`** with decision variables above about 100,000 lose digits, so that a solution may not be confirmed.
- **The time limit of 60 seconds.** Large models can need more, for example an economy with 10,000 equations. [Raise `resLim`](GETTING_STARTED.md#time-limit).
- **A short `resLim` on a very large model** can end with status 14, because the checks after a solve need time too. Raise it.

**Other limits**

- **Data near 1e-6 or smaller.** In nonlinear and integer models, an equation can count as satisfied if it is off by up to about 1e-6. So two limits that contradict each other by 2e-7 can both count as satisfied. Choose smaller units, so that the numbers become larger.
- **Very small prices and reduced costs** can be reported as 0. How small depends on the solver and on the units of the rows: in an energy model with rows in units of 1e8, a reduced cost of 0.01 was lost. The levels are not affected. If such a price matters, solve the model in other units and compare.
- **Levels that play no role.** A variable that changes neither the objective nor another result can end at any value that the model allows, also a very large one.
- **Very large objectives in integer models.** The reported bound is not exact: a feasible point can be better than it, within the relative gap. In one test with an objective of 7e8, the difference was 1.5. If you use the objective of one solve as a limit in the next, leave some room, or the model can become infeasible. Better choose larger units, so that the numbers become smaller.
- **`optCr = 0` can take much longer** for the same answer, since the engine then tries to prove the last digits. Two models for the use of power plants took 9 and 13 seconds instead of 0.2.
- **Clarabel can exceed `resLim`** on large linear models, in our tests by 5 to 10 seconds.
- **Formulas in Excel.** If GDXXRW writes a number that a formula uses, the saved result of the formula stays the old one. Open the workbook in Excel, let it calculate and save it before you read the results again.
- **`power(x,n)` with a variable as exponent** is accepted also if `n` is fixed at a fraction, such as 0.5. GAMS allows only whole exponents.

- **Intel version of Python on a Mac with an Apple processor.** In our tests the engine crashed once in this combination, which runs through Apple's translator Rosetta. It did not happen again in 172 repeated test runs, and we do not know the cause. Use the Apple version of Python: `python -c "import platform; print(platform.machine())"` should print `arm64`.
- **Random numbers.** `uniform` and `normal` give the same numbers in every run, but not those of GAMS.
- **The Python engine** does not have the corrections that the [changelog](../CHANGELOG.md) marks with "Rust engine".

## 6. How files are treated

Rust runs directly in your model's folder, just like Python:

- Before the first external command, it saves copies of files it is about to overwrite (up to 256 MB total) and tracks new files and folders so `auto` can put everything back if needed.
- If another program changes or deletes one of those files, if the disk fills up, if the copies exceed 256 MB, if a file is first appended to and then overwritten, if a file to be written has several names (hard links), if `execute_unload` replaces a symbolic link, or if one of the files cannot be written any more, OpenGAMS undoes nothing: files stay as the program wrote them. If Rust then cannot run something, OpenGAMS stops with an error instead of restarting in Python.
- If you press Ctrl+C, OpenGAMS waits up to five seconds for the file that Rust is writing, and stops. Files stay as far as the program came. A forced kill (such as `timeout -s KILL`) or a power cut can leave a partial file, and the saved copies in the temporary folder, in a folder whose name starts with `opengams-`. You can delete it when OpenGAMS is not running.
- If a solver does not stop at `resLim`, Rust gives the solve up 10 to 60 seconds later, with model status 14 and solver status 3. Waiting for a solver library that another solve uses is extra.
- If a solver library (HiGHS, IPOPT) crashes, the message names the solve, its model and line. The listing up to there and all finished files stay, and put files that were still open are written as far as the program came.
- Text files (`put`, `$echo`) keep links and access rights, and read-only text files are refused; GDX files replace the target file, as in Python.

## 7. Report a difference

If a model gives a different result in Rust than in Python, or stops with an unexpected error:

1. Run it with `OPENGAMS_BACKEND=python` and with `OPENGAMS_BACKEND=rust` (or `auto`) to confirm the difference.
2. Open an issue on [GitHub](https://github.com/star-boy-95/opengams/issues) with the output of `opengams doctor`, the smallest `.gms` example that shows the problem (without private data), and what Python and Rust each produced.

## 8. Go back to Python

Set `OPENGAMS_BACKEND=python`, as shown in [section 2](#2-choose-the-engine). Please also [report](#7-report-a-difference) why you need it. Leave the package `opengams-fast` installed: `opengams` requires it.
