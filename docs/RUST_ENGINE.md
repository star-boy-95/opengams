# The Rust Engine

**Since 0.8.0, OpenGAMS runs programs in an engine written in Rust.** It comes with `pip install opengams`, as the package `opengams-fast`. The commands are the same as with the Python engine, and most models run in both.

**The Python engine is still there.** It runs programs that need something Rust does not have, where it is safe to start again ([section 4](#4-when-rust-cannot-run-something)), and every program on computers without a ready-made package. You can also choose it yourself: set `OPENGAMS_BACKEND=python` (see [section 2](#2-choose-the-engine)).

## Whom it helps

The Rust engine helps most on **large models with many assignments, loops and solves**, such as multi-year CGE models. Programs that spend their time in one long solve, in proving the optimum of small integer models, or in Excel files and Python code gain little. A single small model gains little too.

**TIMES** (gap: the table of running times, measured on the released build, goes here)

Times depend on the model, the output, the computer and the solver. Some models take longer in Rust, because it searches or proves more.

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

- **Last digits:** numbers after a solve can differ in the last digits because of rounding order or a different solver path.
- **One of several equally good solutions:** where a model has several optimal points with the same objective value, Rust and Python can return different points.
- **Equation systems:** where the equations determine every variable (most CGE models), Rust also tries Newton's method and uses its solution if the solvers that Python uses find none. So it can solve models that Python leaves open. `option cns = ipopt;` (or `nlp`, `mcp`) skips this step.
- **Equation systems in very small units** (`MCP`, `CNS`, `NLP` with a dummy objective): where quantities are about 1e-4 or smaller, a point can pass the check although it is several percent off. Rust then moves it to the solution next to it, and Python returns it as it is. If a model has such quantities, its other levels can differ from Python as well, by about 1e-9.
- **What is accepted:** some programs run in only one engine. Rust stops at `.scale` of an integer variable and at some uses of `not` with a missing value, where Python goes on. Rust takes `ifthen` with a variable in its condition, which Python refuses. Rust also leaves out more equations without variables, so `m.numEqu` can differ.
- **How much is proven:** one engine may confirm a result that the other leaves open, with status 6 or 7 ([what they mean](GETTING_STARTED.md#what-the-model-status-means)). The solution itself is often the same. These cases are known:
  - An equation that holds almost, but not exactly. With `sqr(x) =e= -1e-7`, `option mcp = mcp;` and `x.l = 2`, Rust reports 7 and Python 5. The two sides come very close, although no number solves the equation. The start and the limits matter.
  - Linear models in which a product of roots differs from another coefficient only beyond the 15th digit, such as `sqrt(2)*sqrt(2)` and `2`: Rust reports 7 or 6.
  - Integer nonlinear models: with `optCr = 0`, Rust can report `8 Integer Solution` where Python reports `1 Optimal`. With numbers of about 1e16, Rust reports 6 without a point.
  - A nonlinear model that reaches `iterLim` after one or two steps: Python can still prove the minimum of a sum of squares, Rust reports where it stopped.
  - Some integer models with `option mip = scipy;`: Rust reports 8, Python 1.
- **Other local points:** from a poor starting value, a nonlinear model can also stop at another local point.
- **Solver messages and iteration counts:** the text below `SOLVER` in the listing and `iterusd` can differ.
- **Messages in the terminal:** what embedded Python prints appears when its block ends, not line by line.
- **Solvers:** Rust includes HiGHS and Clarabel. `--solver scipy` uses the same HiGHS with the settings of SciPy, and results name it `HIGHS`. GLPK, SCIP and Bonmin work only with the Python engine: `auto` switches to Python if you name an installed one. After a `$call` it cannot switch any more if only an included file names the solver. OpenGAMS then stops and tells you to set `OPENGAMS_BACKEND=python`.
- **GDX files byte by byte:** files with the same values can differ in their bytes.
- **Solve times and process numbers:** these vary between runs.

### Known limits

- **Large market models.** In OpenGAMS 0.8.0, linear complementarity models (`MCP`) with more than 2,000 pairs and many variables at bounds may finish without a verified solution. Try setting initial levels from a smaller solved instance or a nearby scenario, and check the solve and model statuses before using the results.
- **Saddle points.** Where the objective is flat, only several variables together may lead to a better point. Rust looks for such a way before it reports `2 Locally Optimal`, but finding none is no proof. A start further away, or `option nlp = ipopt;`, helps. It can miss a better point:
  - in models with more than 50 variables, where the search stops after about the time of the solve itself, at most 1 second, so on a busy computer more often than on an idle one. Above 2,000 variables there is no search;
  - if repeated equations, or chains of equations, tie these variables to others and the start is very close to the saddle point.
- **Models without a unique solution.** If the equations leave variables open, other solutions may exist, and the engines can return different ones. For some of these models the solver message says how many variables are open. Fix them, or add the equation that is missing.
- **`beta` and `logBeta`** with decision variables above about 100,000 lose digits, so that a solution may not be confirmed.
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
