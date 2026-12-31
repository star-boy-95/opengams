# The Rust Engine

**Since 0.8.0, OpenGAMS runs programs in an engine written in Rust.** It comes with `pip install opengams`, as the package `opengams-fast`. The commands, options and Python API are the same as with the Python engine.

**The Python engine is still there.** It runs programs that need something Rust does not have, and every program on computers without a ready-made package. You can also choose it yourself: set `OPENGAMS_BACKEND=python` (see [section 2](#2-choose-the-engine)).

## Whom it helps

The Rust engine helps most on **large models with many assignments, loops and solves**, such as multi-year CGE models. On one server, a multi-year CGE project with 39 solves took 36 seconds in Rust and 169 seconds in Python 0.6.5, so Rust was more than four times as fast. The Python engine took 227 seconds in 0.7.0, because it checks each equation more exactly, and takes 184 seconds since 0.7.1. With `opengams run`, generated CGE, energy and growth models and a loop of 500 solves were 1.6 to 4 times faster than Python 0.6.5 on a busy server. They needed about as much memory as in Python, because all results are handed over to Python at the end.

Programs that spend their time in one long solve, in proving the optimum of small integer models, or in Excel files and Python code gain little.

A single small model gains little too, because starting the Rust engine takes a fraction of a second.

**Rust is not faster everywhere.** Two dense tables of 500 x 400 numbers took 3.0 seconds and 353 MiB of memory in Rust, and 2.1 seconds and 118 MiB in Python.

## 1. Install

Activate the virtual environment where OpenGAMS is installed (see [Installation](GETTING_STARTED.md#1-installation)), then run:

```bash
pip install --upgrade opengams
```

This installs or updates both packages, `opengams` and `opengams-fast`. They must have the same version. You do not need Rust. For nonlinear models such as CGE models, also run `pip install "opengams[ipopt]"`: **without IPOPT, Rust does not solve nonlinear models with an objective** (`nlp`, `dnlp`, `qcp`, `minlp` and the like). `auto` then runs the program in Python and says that IPOPT is not installed; `rust` stops with that message. This concerns the default choice of the solver: with `--solver auglag`, the built-in solver works in Rust too.

**Supported computers:** see [which computers get which engine](GETTING_STARTED.md#which-computers-get-which-engine).

On other systems, such as Alpine Linux and 32-bit systems, `pip` installs an `opengams-fast` without an engine, and the Python engine runs every program. The same happens if `pip` is too old to know the packages for your system: run `pip install --upgrade pip`, then `pip install --force-reinstall --no-deps opengams-fast`.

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
- **Models built in Python** (`opengams.api`, `solve_problem`): Rust solves them. `ipopt_options` reach IPOPT as in Python. If IPOPT refuses one, Python runs the solve and gives the error. `dependency_detector` is refused in both engines, because IPOPT 3.14 can crash with it. The engine leaves out dependent equations by itself where that helps. An equation that is only given as a Python function (`nl_eval`) needs Python.
- **Programs with very many solves**: `opengams run` needs no more memory for 1,000 solves than for ten, also with `--lst` or `--ogdx`; a long listing waits in the temporary folder. Two ways keep every solve, because their result contains them: `ctx.solves` in Python (in a compact form, and a model is only built when you read `ctx.solves[i].problem`), and the JSON of `--json` and Studio. If memory runs out in Python, the error says after how many solves. `record_solve` keeps none ([example](GETTING_STARTED.md#run-a-gms-model-from-python)).
- **Several programs on one `GAMSRuntime`** (Python code only): the next program starts from `rt.ctx`, with the changes you made to it. All programs of a runtime run in the engine of the first one. If a later one needs something that Rust lacks, OpenGAMS stops with an error; set `OPENGAMS_BACKEND=python` before the first program. A program that is refused before it starts, for example because of a typing error, leaves `rt.ctx` as it was, and so does one that you stop with Ctrl+C.

With `OPENGAMS_BACKEND=rust`, any unsupported feature stops with an error (and undoes its file changes if no external command has run yet, within the limits of [section 6](#6-how-files-are-treated)).

## 5. What stays the same and what may differ

**Stays the same:** your `.gms` files, options, `--allow-exec` and Studio safety rules, the layout of listings, the symbols in GDX files, Python results and JSON with their order of declaration, and the solution checks — every solution is checked against the model's equations before OpenGAMS reports it as solved.

**May differ:**

- **Last digits:** numbers after a solve can differ in the last digits because of rounding order or a different solver path.
- **One of several equally good solutions:** where a model has several optimal points with the same objective value, Rust and Python can return different points.
- **Equation systems:** where the equations determine every variable (most CGE models), Rust also tries Newton's method and uses its solution if the solvers that Python uses find none. So it can solve models that Python leaves open. `option cns = ipopt;` (or `nlp`, `mcp`) skips this step.
- **Equation systems in very small units** (`MCP`, `CNS`, `NLP` with a dummy objective): where quantities are about 1e-4 or smaller, a point can pass the check although it is several percent off. Rust then moves it to the solution next to it, and Python returns it as it is. If a model has such quantities, its other levels can differ from Python as well, by about 1e-9.
- **Optima in small or large units** (`NLP`, `DNLP`, `QCP` with an objective): Rust also solves the conditions of the optimum exactly. Python stops where the objective no longer changes by 1e-6. There, late periods of a growth model or quantities near 1e-6 can still be several percent off, and models with values above 1e6 often end with status `7`. See [what an optimum promises](FEATURE_SUPPORT.md#lp-and-mip-results), under "An optimum in the units of your model".
- **Equation systems in large units** (`MCP`, `CNS`, `NLP` with a dummy objective): an equation has to hold to 1e-6. Where a level is 1e10 or more, its last digit is larger than that, so even the right solution can miss an equation. Rust then computes the solution to more digits, checks the equations there with the same tolerance, and reports the solution rounded to 16 digits. Python leaves such a model open. A system whose equations contradict each other has no solution at any number of digits and stays open. An economy without a fixed price level, or with one fixed price and every market still in the model, has an equation that repeats the others, by Walras' law, but only up to the rounding of its data. Rust shares this rest out among the equations, at most a few last digits of the terms of each one and never more than 1e-6. If the data miss the balance by more than that, the model stays open: correct the data, leave this equation out, or add a variable that takes up the difference. If the equations leave a variable open, so that there is a whole line of solutions, the one that you get can lie far from the start, for example at 6e22 in a model with values near 1e12: fix one variable or give it bounds.
- **How much is proven:** one engine may confirm a result that the other leaves open. For example, Rust can report `7 Intermediate Nonoptimal` where Python reports `1 Optimal` or `2 Locally Optimal`, if rounding could decide a condition or a coefficient. With `optCr = 0`, Rust can report `8 Integer Solution` where Python reports `1 Optimal` for an integer nonlinear model. The solution itself is often the same. Status `7` always comes with a point that satisfies the model, in both engines; otherwise it is `6 Intermediate Infeasible`. These cases are known:
  - An `MCP` or `CNS` whose equation holds almost, but not within the tolerance, such as `sqr(x) =e= -1e-7`: Python reports `5 Locally Infeasible`, Rust `7`.
  - Linear models in which a product of roots differs from another coefficient only beyond the 15th digit, such as `sqrt(2)*sqrt(2)` and `2`: Rust reports `7`, or `6` if its point violates the equation as written.
  - An integer nonlinear model with numbers of about 1e16, which need more digits than a computer number has: Rust reports `6` without a point.
  - A nonlinear model that reaches `iterLim` after one or two steps: Python can still prove the minimum of a sum of squares, Rust reports where it stopped.
  - Some integer models with `option mip = scipy;`: Rust reports `8`, Python `1`.
- **Other local points:** from a poor starting value, a nonlinear model can also stop at another local point.
- **Local optima that are none:** at a point where the objective is flat, such as the origin of `sum(i, power(x(i), 4)) - 8*sqr(x("1"))*x("2")*x("3")`, only several variables together may lead to a better point. Rust looks for such a way before it reports `2 Locally Optimal`, but not in models with more than 2,000 variables, and in models with more than 50 it stops after about the time of the solve itself (at most 1 second). If Rust could not finish its checks at such a point, the status stays `2` and the message in the log and the listing ends with "It may be a saddle point: that check was not finished" and the reason in brackets: too many variables or equations, no time left, equations that are too many and too dense to check in twice the time of the solve itself (an input-output table with all entries is checked up to about 420 sectors), or equations whose slopes vanish at the point. A saddle point is no optimum, so start the model from other values and compare the objectives. A program cannot read this: GAMS has no model attribute for it, and `modelStat` and `solveStat` are the same as without the sentence. A search that finds nothing is no proof. Known to be missed: some models in which repeated equations, or chains of equations, tie these variables to others and the starting values are very close to such a point. Starting values further away, or `option nlp = ipopt;`, help.
- **Very long equations:** Rust compares the coefficients of every equation with those that the solver has used before it confirms a nonlinear solution. For a single equation with millions of terms this needs much memory, and Rust uses at most half of what is free. The variance of 1,200 assets with a complete covariance matrix, written as one double sum, needs 17 GB of free memory; 1,000 assets need 12 GB. With less, the solve ends with `7 Intermediate Nonoptimal`. Define one variable and one equation per asset instead, `d(i).. v(i) =e= sum(j, q(i,j)*x(j));` with `sum(i, x(i)*v(i))` in the objective: the same model then has no such limit.
- **Solver messages and iteration counts:** the text below `SOLVER` in the listing and `iterusd` can differ.
- **Messages in the terminal:** what embedded Python prints appears when its block ends, not line by line.
- **Solvers:** HiGHS is part of `opengams-fast`. `--solver scipy` calls the same HiGHS with the settings of SciPy, and results name it `HIGHS`. Clarabel is part of `opengams-fast` too: `option lp = clarabel;` and `option qcp = clarabel;` need no other package. GLPK, SCIP and Bonmin work only with the Python engine: `auto` switches to Python if you name an installed one, with `--solver` or in the program (`option lp = glpk;`). If the program also runs commands, `auto` switches before the first one. Only after a `$call` it cannot, if just an included file names the solver: OpenGAMS then stops and tells you to set `OPENGAMS_BACKEND=python`.
- **GDX files byte by byte:** the contents are the same, the bytes need not be.
- **Solve times and process numbers:** these vary between runs.

## 6. How files are treated

Rust runs directly in your model's folder, just like Python:

- Before the first external command, it saves copies of files it is about to overwrite (up to 256 MB total) and tracks new files and folders so `auto` can put everything back if needed.
- If another program changes or deletes one of those files, if the disk fills up, if the copies exceed 256 MB, if a file is first appended to and then overwritten, if a file to be written has several names (hard links), if `execute_unload` replaces a symbolic link, or if one of the files cannot be written any more, OpenGAMS undoes nothing: files stay as the program wrote them. If Rust then cannot run something, OpenGAMS stops with an error instead of restarting in Python.
- If you stop a run (Ctrl+C or killing the process), Rust finishes the file that it is writing and stops; files stay as far as the program came. OpenGAMS then normally removes the saved copies from the temporary folder. They can stay there after a hard kill (such as `timeout -s KILL`), a crash or a power cut, in a folder whose name starts with `opengams-`. You can delete it when OpenGAMS is not running.
- If a solver library (HiGHS, IPOPT) crashes, the message names the solve, its model and line. The listing up to there and all finished files stay, and put files that were still open are written as far as the program came.
- Text files (`put`, `$echo`) keep links and access rights, and read-only text files are refused; GDX files replace the target file, as in Python.

## 7. Report a difference

If a model gives a different result in Rust than in Python, or stops with an unexpected error:

1. Run it with `OPENGAMS_BACKEND=python` and with `OPENGAMS_BACKEND=rust` (or `auto`) to confirm the difference.
2. Open an issue on [GitHub](https://github.com/star-boy-95/opengams/issues) with the output of `opengams doctor`, the smallest `.gms` example that shows the problem (without private data), and what Python and Rust each produced.

## 8. Go back to Python

Set `OPENGAMS_BACKEND=python` in your terminal (`export OPENGAMS_BACKEND=python` on macOS/Linux; `set OPENGAMS_BACKEND=python` in Command Prompt; `$env:OPENGAMS_BACKEND = "python"` in PowerShell). It holds until you close the terminal. Please also [report](#7-report-a-difference) why you need it.

You can also remove the Rust engine. The Python engine then runs every program, until you update OpenGAMS:

```bash
pip uninstall opengams-fast
```
