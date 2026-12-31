# Getting Started with OpenGAMS

This page explains how to install OpenGAMS, run `.gms` models, exchange data and choose a solver. If you only want to try it, follow the [README](../README.md) first.

What OpenGAMS supports, and where it differs from GAMS, is listed in the [feature list](FEATURE_SUPPORT.md).

---

## 1. Installation

Install OpenGAMS in a virtual environment, as shown in the [README](../README.md#install).

Use Python 3.10 or newer. For CGE with Excel, run `pip install "opengams[ipopt,excel]"` and then `opengams doctor`. Check the engine, IPOPT and openpyxl lines. READY means the core works.

`pip install opengams` includes the matching `opengams-fast` package. The following *extras* are optional.

| Command | Adds | For |
| --- | --- | --- |
| `pip install "opengams[ipopt]"` | IPOPT, `numpy` | Nonlinear models: `NLP`, `QCP`, `CNS`, `MCP`, CGE models |
| `pip install "opengams[solvers]"` | HiGHS, SciPy | Large linear models: `LP`, `MIP` |
| `pip install "opengams[excel]"` | `openpyxl`, `xlrd` | Excel files: `gdxxrw` and GAMS Connect |
| `pip install "opengams[manage]"` | The three above | [MANAGE-WB](MANAGE_GUIDE.md) |
| `pip install "opengams[scip]"` | SCIP | Another solver for linear, integer and nonlinear models |
| `pip install "opengams[clarabel]"` | Clarabel, SciPy | Another solver for `LP` and convex `QCP` |
| `pip install "opengams[all]"` | All of the above | |

Two more solvers are used if their programs are installed on your computer and found on the `PATH`: GLPK (`glpsol`) for linear and integer models, and Bonmin (`bonmin`) for `MINLP` and `MIQCP`.

### Which computers get which engine

`pip install opengams` chooses the engine for your computer. Both engines run the same models; the Rust engine is faster for large ones. `opengams doctor` shows which one you have. You need Python 3.10 or newer.

| Computer | Engine | IPOPT with `opengams[ipopt]` |
| --- | --- | --- |
| Windows, 64-bit Intel or AMD | Rust | ready-made |
| Mac with an Apple processor, macOS 14 or newer | Rust | ready-made |
| Mac with an Intel processor, macOS 11 or newer | Rust | ready-made |
| Linux with glibc 2.28 or newer, 64-bit Intel, AMD or ARM (such as Ubuntu 20.04, Debian 10, RHEL 8) | Rust | ready-made |
| All others, such as Alpine Linux, older systems, Windows on ARM and 32-bit systems | Python | install it yourself, see below |

- **IPOPT yourself:** where there is no ready-made one, the extra cannot be installed. Install the IPOPT library (3.12 or newer), then `pip install opengams "cyipopt>=1.4" numpy`.
- **Python engine although the table says Rust?** Then `pip` is probably too old. Run `pip install --upgrade pip`, then `pip install --force-reinstall --no-deps opengams-fast`.
- The [Rust engine guide](RUST_ENGINE.md) explains the differences and the way back to Python.

**From source:** you need [git](https://git-scm.com/). In a virtual environment:

```bash
git clone https://github.com/star-boy-95/opengams
cd opengams
pip install -e ".[ipopt]"
```

**Python 3.10:** use OpenGAMS 0.4.2 or newer. With older versions, HiGHS cannot solve anything there until you also run `pip install typing_extensions`.

Check the result:

```bash
opengams --version
opengams solvers
opengams doctor
```

`opengams doctor` tests the installation. `[WARN]` marks optional parts that are missing, and `Fix:` says how to install them.

---

## 2. Run a model

The examples use `trnsport`, one of the seven models in OpenGAMS. The others are `diet`, `production`, `knapsack`, `facility`, `portfolio` and `cobb_douglas`. Use the name of your own file in the same way.

```bash
opengams library list
opengams library show trnsport > trnsport.gms

# Print the listing on the screen
opengams run trnsport.gms

# Write the listing and the results to files, and print nothing
opengams run trnsport.gms --quiet --lst trnsport.lst --ogdx trnsport.gdx

# Check the model without solving it
opengams check trnsport.gms

# Choose a solver
opengams run trnsport.gms --solver simplex

# Export a linear or integer model for another program
opengams export trnsport.gms --format lp --output trnsport.lp
```

An LP or MPS file uses the names of your model, such as `x(seattle,topeka)`. Characters that the format does not allow are replaced, and a table at the top of the file gives the original names.

To stop a run, press Ctrl+C.

### Read the output of `display`

Save this as `prices.gms`:

```gams
Sets r / Seattle, Topeka /, t / t1, t2, t10 /;
Parameters
   demand(r)   'demand in cases'  / Seattle 325, Topeka 275 /
   price(r,t)  'price in dollars'
   rate        'daily interest'   / 0.00013 /;
price(r,t) = ord(r) + ord(t)/7;
price('Topeka','t2') = 0;
display demand, price, rate;
option decimals = 1;
display price;
```

```bash
opengams run prices.gms
```

```text
----      8 PARAMETER demand  demand in cases

Seattle 325.000,    Topeka  275.000

----      8 PARAMETER price  price in dollars

                 t1          t2         t10

Seattle       1.143       1.286       1.429
Topeka        2.143                   2.429

----      8 PARAMETER rate                 =  1.300000E-4  daily interest

----     10 PARAMETER price  price in dollars

                 t1          t2         t10

Seattle         1.1         1.3         1.4
Topeka          2.1                     2.4
```

The layout is that of the GAMS User's Guide:

- `8` is the line of the `display` statement after includes are expanded. Where this differs, look for the original file and line in brackets. In JSON, `line` is the expanded number and `source_file` and `source_line` give the original location.
- Labels are in the order in which they first occur in the program (`t1`, `t2`, `t10`) and are spelled as there. Sets follow this same order: if a set's labels appeared in another order earlier in the program, `ord`, `.ord` and lags (such as `t-1`) stop with an error unless you declare the set first or write `$offOrder`. The set attribute `.uel` gives a label's place in this list.
- An empty place is a zero. If all values are zero, you see `( ALL       0.000 )`.
- A number that is too small or too large for the table has an exponent: `1.300000E-4` is 0.00013. Only an exact zero is shown as `0.000`.
- `option decimals` and `option price:2` apply to the `display` statements after them.
- Data with three or more dimensions is shown as several tables.

Lines can be very long. `--gams-arg pageWidth=80` breaks wide tables into parts that fit on the screen.

In the versions up to 0.4.2, labels were in alphabetical order and small numbers were shown as `0.000`. If a program of yours reads this output or the JSON output, check it: the [changelog](../CHANGELOG.md) lists the changes.

### Change data for one run

`--param` replaces the value of a scalar, or of one element of a parameter (join labels with dots, as in `a.seattle=400` or `d.seattle.chicago=5`). It can be repeated:

```bash
opengams run trnsport.gms --param f=120 --param a.seattle=400
```

Use a decimal point, for example `--param growth=0.04`. A later assignment in the program replaces this initial value. Keep the input in a separate scalar if you need it for several solves.

OpenGAMS checks the names after reading the program. An unknown name stops the run before a solve or `execute_unload`. Compile-time commands such as `$call` may already have written files.

`--gams-arg` passes an option of the GAMS command line. For `gams model.gms --scenario=base`, where the model uses `%scenario%`, write (keeping the `=` before `--` so the option is not misread):

```bash
opengams run trnsport.gms --gams-arg=--scenario=base
```

`--gams-arg curdir=data` makes the existing folder `data` the working folder. For an include, OpenGAMS looks there first and then beside the file that asks for it. Check the path printed in the log before using scenario results. `workdir=data` does the same; if commands may run (`--allow-exec`), they run there too, where GAMS would stay in `curdir`.

`--gams-arg iterlim=100` sets the initial iteration limit. You can also set `reslim`, `optcr`, `optca`, `nodlim`, `threads`, `holdfixed`, `savepoint`, `decimals`, `dispwidth`, a solver for one model type (`lp=simplex`, `nlp=ipopt`, `mcp=mcp`) or a general `solver`. The Rust engine also takes the other options that GAMS has as an option statement, such as `seed=5`; the Python engine says that they have no effect. Options in the program can change those settings.

Use `--gams-arg foo=2` for a program that reads `%gams.foo%`. Omit it if this scenario skips the branch that reads it. Options such as `lo`, `limrow`, `limcol` and `optfile` give a notice because they have no effect. Check the spelling if an unrecognised option stops the run.

OpenGAMS does not save or restart an entire job. To reuse solution levels and marginals, put `option savepoint=1;` before solving model `m`. In the next program declare the model again and use `execute_loadpoint 'm_p.gdx';` before solving. Save other data separately with `execute_unload` and read it back with `execute_load`.

`--gams-arg forLim=1000` stops the program if a `for`, `while` or `repeat` loop makes more than 1,000 passes. Without it there is no limit, as in GAMS: stop an endless loop with Ctrl+C.

---

## 3. Commands and options

`opengams <command> --help` lists all options of a command. `python -m opengams` does the same as `opengams`.

| Command | What it does | Main options |
| --- | --- | --- |
| `run <file>` | Solves a model | `--solver`, `--lst`, `--ogdx`, `--json`, `-q`/`--quiet`, `--param`, `--gams-arg`, `--allow-exec` |
| `check <file>` | Reads a model and builds its equations without solving | `--param`, `--gams-arg`, `--allow-exec` |
| `export <file>` | Writes the last `Solve` as an LP or MPS file, or all data as JSON | `--format lp`, `mps` or `json`, `-o`/`--output`, `--solver`, `--param`, `--gams-arg`, `--allow-exec` |
| `library list`, `show <name>`, `run <name>` | Example models | `--solver` |
| `solvers` | Lists the solvers | `--json` |
| `doctor` | Tests the installation | `--manage`, `--dir`, `--no-smoke`, `--json` |
| `studio` | Opens Studio in the browser | `--port`, `--no-open`, `--host`, `--allow-remote`, `--allowed-host` |
| `manage ...` | Runs MANAGE-WB | See the [MANAGE guide](MANAGE_GUIDE.md) |

- `--ogdx results.gdx` writes a GDX file. With any other file name it writes OGDX, a text format (JSON) of OpenGAMS.
- `--json` prints the results as JSON instead of the listing, also together with `--quiet`.
- `--solver` stops with an error if the solver is not installed. Names of other GAMS solvers, such as `cplex`, are replaced: see [below](#models-that-name-another-solver).
- Even `check` can run compile-time commands such as `$call` with `--allow-exec`. They can write files. Work on a copy.
- `--allow-exec` lets the model start programs and run embedded Python and GAMS Connect. Use it only for models you trust. Studio never allows it. See the [security policy](../SECURITY.md).

### Exit codes

For scripts:

| Code | Meaning |
| --- | --- |
| `0` | The command finished. As in GAMS, this is also the case for an infeasible or unbounded model: read the model status. |
| `1` | The model file was not found; there is nothing to export; the name of a library model is missing; `doctor` found a problem; `manage sam-check` rejected the workbook; `manage run` or its checks failed; or the program that reads the output stopped early, as in `opengams run big.gms \| head` (sometimes `2`). |
| `2` | Any other error: in the model, a missing solver, a port in use, or wrong options. |
| `130` | You stopped the command with Ctrl+C. |

---

## 4. Python

### Run a `.gms` model from Python

```python
from opengams import run_gams
from opengams.models import get_library_model_source

source = get_library_model_source("trnsport")
# For your own file: source = open("model.gms", encoding="utf-8").read()

ctx = run_gams(source, param_overrides={"f": 120.0})
print(round(ctx.solves[-1].result.objective_value, 4))
print(ctx.vars["x"].level[("seattle", "chicago")])
```

```text
204.9
300.0
```

**Programs with thousands of solves:** `ctx.solves` keeps the model and the results of every solve, so memory grows with their number. If you do not need them all, let a function take each solve as it ends. Then `ctx.solves` stays empty, and memory does not grow:

```python
from opengams import GAMSRuntime
from opengams.models import get_library_model_source

source = get_library_model_source("trnsport")
values = []
rt = GAMSRuntime(record_solve=lambda solve: values.append(solve.result.objective_value))
ctx = rt.run_source(source)
```

Other arguments: `solver="ipopt"`, `base_dir="folder"` (where the model finds its files), `gams_args={"--scenario": "base"}` and `allow_exec=True`.

### Write a model in Python

The [README](../README.md#write-a-model-in-python) has a short example and [Tutorial 2](tutorials/02_opengamspy.md) a complete one. `print(model.to_gams())` shows the model as GAMS code.

### Changing prices and sets between solves

Often you solve a model, change a price, and solve it again. Then write `lambda:` before the equation. OpenGAMS calculates such an equation again at every solve, with the current data:

```python
from opengams import Container, Set, Parameter, Variable, Equation, Model, Sum

m = Container()
i = Set(m, "i", records=["wheat", "maize"])
price = Parameter(m, "price", [i], records={"wheat": 3, "maize": 5})
limit = Parameter(m, "limit", [i], records={"wheat": 8, "maize": 6})
x = Variable(m, "x", type="positive", domain=[i])
z = Variable(m, "z", type="free")

income = Equation(m, "income")
income.define(lambda: z == Sum(max(price[k], 4) * x[k] for k in i))
market = Equation(m, "market", [i])
market.define(lambda k: x[k] <= limit[k])
land = Equation(m, "land")
land.define(Sum(x[k] for k in i) <= 10)

farm = Model(m, "farm", problem="LP", sense="MAX", objective=z)
print(round(farm.solve().objective_value, 4))
price["maize"] = 2
print(round(farm.solve().objective_value, 4))
limit["maize"] = 1
print(round(farm.solve().objective_value, 4))
```

```text
46.0
40.0
36.0
```

The farmer gets at least the guaranteed price of 4. The second solve uses it for maize, whose market price has fallen to 2. `market` has one equation for each crop: `lambda k:` stands for "for each `k`".

- **Without `lambda`, an equation keeps its first numbers, and there is no warning.** This also applies to a number that you calculate before the equation, and to a level, marginal or bound (`x.l["wheat"]`) that you read in it.
- **Bounds and starting values** (`x.lo`, `x.up`, `x.l`) are read at each solve in any case.
- **Sets** can change, too. An empty set gives no equations. `x.l` can still hold old levels of labels that have left the set, so add up only the current ones: `sum(x.l[(k,)] for k in i)`.
- To return to setting single equations (`market["wheat"] = ...`), create a new `Equation`.

For programmers:

- The function runs at each `solve()`, `build_ir()` and `to_gams()`. It must not change model data.
- OpenGAMS stores bounds, levels, marginals and parameter records under tuples of lowercase labels, such as `("wheat",)`; you can also write `x.l["Wheat"]`. For JSON, use `x.records`.
- A dictionary that you assign stays yours: after `x.up = capacity`, later changes of `capacity` count, and after `x.l = results` OpenGAMS writes the levels into `results`. Spell each label in one way only in it.
- Models with such functions cannot be copied with `deepcopy` or saved with `pickle`. Build the model in a function of your own and call it again.

### Complementarity models

A complementarity model (`MCP`) has no objective. Give the pairs of equations and variables instead:

```python
from opengams import Container, Variable, Equation, Model

c = Container()
x = Variable(c, "x", type="positive")
eq = Equation(c, "eq")
eq.define(x - 2 >= 0)

market = Model(c, "market", problem="MCP", matches={eq: x})
print(market.solve().model_status.name, round(x.l[()], 6))
```

```text
OPTIMAL 2.0
```

For integer and nonlinear models, set `problem=` to the GAMS model type and the `type=` of a variable to `"integer"` or `"binary"`.

---

## 5. Studio

```bash
opengams studio
opengams studio --port 9000 --no-open
```

The first command opens `http://127.0.0.1:8765` in your browser. The second uses another port and does not open the browser.

- **Editor:** choose a library model on the left, or paste your own. Studio cannot open or save files.
- **Solve** runs the model. *Solution* shows variables and equations, *Listing* the GAMS listing and *Display* the output of `display`.
- **MIRO Scenarios** solves the model again with other parameter values and compares the objective values. A CNS has no objective. Add `display x.l;` after the solve and open Display after each scenario.
- The heading shows the selected engine. Check Listing for the solver used. Run models with includes or workbooks from the terminal.

Studio stops a program when its loops have made 1,000,000 passes in all.

For safety, only your own computer can reach Studio, and models in it cannot read files or start programs. The [security policy](../SECURITY.md#opengams-studio-security-model) has the details, also about access from other computers.

---

## 6. GDX, Excel and GAMS Connect

- **GDX:** `$gdxin`, `$load`, `execute_load`, `execute_unload` and their variants read and write GDX files of version 7. You need no GAMS library. Like GAMS, `execute_load` adds no labels that the program does not already mention (records with unknown labels are left out, and `execute_loaddc` stops); use `$gdxin` and `$load` when loading new labels from a file. See [Tutorial 3](tutorials/03_gdx_ogdx_connect.md).
- **OGDX:** a file name that ends in `.json` gives OGDX, a text format of OpenGAMS with the same content. Files from version 0.4.2 and older can still be read, but [hold less](FEATURE_SUPPORT.md#gdx-and-ogdx-files).
- **Special values** such as `NA` and `EPS` are kept in GDX, OGDX and `gdxxrw`. With CSV files, GAMS Connect and Python, see the [table](FEATURE_SUPPORT.md#gdx-and-ogdx-files).
- **A damaged data file** stops the program with an error that names the file.
- **Excel:** `$call gdxxrw ...` and `execute 'gdxxrw ...'` read `.xls`, `.xlsx` and `.xlsm` files. Run `pip install "opengams[excel]"` and use `--allow-exec`. Write new workbooks as `.xlsx`. For a MANAGE-WB bridge, use Save As in Excel to convert an old file to `.xlsx` before running `sam-check`.
- **Old Excel files** can stay in `.xls` format for input. Keep the original sheet names and ranges. OpenGAMS reads the saved results of formulas and never runs Excel macros. Recalculate and save first. Password-protected workbooks cannot be read.
- **Formulas in .xlsx and .xlsm files.** If a workbook was saved without the results of its formulas, OpenGAMS computes common formulas itself. Recalculate and save in Excel first. An uncomputed formula needed for a value or label inside an explicit rectangle stops the import. With only a start cell it produces a warning and a blank. Excel errors give UNDF.
- **GAMS Connect:** `embeddedCode Connect:` works with `--allow-exec`.
- **Embedded Python:** `$onEmbeddedCode Python:` and `embeddedCode Python:` work with `--allow-exec`. Functions, classes and variables defined in one section stay available in later sections of the same run.

### A small Excel round trip

Create `Trade data.xlsx`. Name the sheet `Trade` and enter this table in A1:C3. Leave A1 empty. Use numeric cells, with the decimal separator Excel expects.

|   | sigma | eta |
|---|---|---|
| grain | 1.4 | 0.6 |
| dairy | 1.6 | 0.7 |

Close the workbook. Save this as `trade.gms` in the same folder.

```gams
$call gdxxrw "Trade data.xlsx" output=trade.gdx par=el rng=Trade!A1:C3 rdim=1 cdim=1
sets i /grain,dairy/, k /sigma,eta/;
parameter el(i,k);
$gdxin trade.gdx
$load el
$gdxin
abort$(smin((i,k),el(i,k))<=0) 'Missing or invalid elasticity',el;
execute_unload 'checked.gdx',el;
execute 'gdxxrw checked.gdx output=checked.xlsx par=el rng=Trade!A1:C3';
```

Run `opengams run trade.gms --allow-exec`. Compare the four numbers in `checked.xlsx` with the input. Here `rdim=1 cdim=1` means one column of row labels and one row of column labels.

Label every populated row and column. Missing labels can leave amounts out. Two empty rows can end a table when you give only the start cell. Check the warnings in the listing and compare totals before calibrating. A blank can become zero. Use `NA` for a missing value. Date labels are ISO text. A date used as a number follows the workbook's date system.

Put filenames with spaces in double quotes, as in `$include "tax rates.inc"` and `execute_unload "tax results.gdx", tax;`. GDXXRW creates missing output folders. Use `trace=2` or `trace 2` to list symbols and ranges. You can also put this option in an `@file`.

If the data cells contain GAMS acronyms, use `acronyms=1` when reading and writing. Declare the names in your model before loading the GDX file. A name such as `Deferred` then stays a name. Use a set for free text.

Close the output workbook before running. Use a new sheet or give both corners of the range. This protects cells outside the range. GDXXRW can clear other values and formulas inside it. With just a start cell, such as `Trade!A1`, the range extends down and to the right. OpenGAMS warns about occupied cells outside the table. A warning does not cancel the write.

The exact limits are in the [feature list](FEATURE_SUPPORT.md#6-data-exchange-excel-embedded-python--interfaces).

---

## 7. Choosing a solver

Usually you need not choose. OpenGAMS takes the first solver in this table that is installed and fits the model:

| Model type | Automatic choice | Also possible |
| --- | --- | --- |
| `LP`, `RMIP` | `highs`, `scipy`, `scip`, `clarabel`, `simplex` | `glpk` |
| `MIP` | `highs`, `scipy`, `scip`, `bnb` | `glpk` |
| `NLP`, `DNLP`, `QCP`, `RMINLP`, `RMIQCP` | `ipopt`. Without it: `auglag` up to 500 variables and equations; above that `scip` (not for `DNLP`), then `clarabel` (only `QCP`), then `auglag` | |
| `CNS` | `ipopt`, then `mcp`. Without IPOPT: `mcp`, up to 500 equations | |
| `MCP` | `mcp`, then `ipopt`. Above 500 equations: `ipopt` | |
| `MINLP`, `MIQCP` | `minlp`; linear models are solved as `MIP` | `scip`, `bonmin` |

`simplex`, `bnb`, `auglag`, `mcp` and `minlp` are built in. For very small linear models with extreme numbers, OpenGAMS uses `simplex` or `bnb` directly. Install IPOPT for CGE models.

### If a nonlinear model does not solve

- **Give starting values** (`x.l = ...`) near the solution, and bounds that keep `log(x)` or `1/x` away from zero.
- **Use suitable units.** If values differ by many orders of magnitude, state the large ones in thousands or millions. `.scale` has no effect. The built-in `auglag` often stops with `7 Intermediate Nonoptimal` or `6 Intermediate Infeasible` on models in large units; IPOPT handles more of them, because OpenGAMS rescales the model when IPOPT fails.
- **Fix one price in an equilibrium model** (`w.fx = 1;`), if only relative prices matter. Without this numeraire every price level is a solution, and OpenGAMS sometimes reports `7 Intermediate Nonoptimal` for a right one. In an `MCP`, the equation paired with the fixed price is then not used. In a `CNS`, or an `NLP` with a dummy objective, set `m.holdfixed = 1;` (`m` is the model) and leave out the equation of one market: by Walras' law it holds by itself. [Tutorial 4](tutorials/04_mcp_equilibrium.md#2-general-equilibrium-with-a-tax) shows an example.
- **Raise the limits** (`option iterlim`, `option reslim`) if the solver status is 2 or 3.

How IPOPT and `auglag` work together, and how OpenGAMS checks an optimum, is described in the [feature list](FEATURE_SUPPORT.md#how-the-automatic-choice-solves-nonlinear-models).

### What the model status means

A zero exit code alone does not certify a solution. For a CNS, check for model status 16 and inspect the residuals before saving results. OpenGAMS checks a solution before it reports a status. Some statuses are therefore more careful than those of GAMS:

| Status | Meaning |
| --- | --- |
| `1 Optimal` | Proven for `LP`, and for `MIP` solved with `bnb`. With another `MIP` solver it is checked, but [not always proven](FEATURE_SUPPORT.md#lp-and-mip-results). For `MCP`: the conditions hold. |
| `2 Locally Optimal` | No better point was found nearby. |
| `16 Solved` | The solution of a `CNS` model: the equations hold. |
| `7 Intermediate Nonoptimal` | A point was found that satisfies the equations and bounds, but its optimality could not be confirmed. |
| `6 Intermediate Infeasible` | The search ended without a solution, and the point it returned does not satisfy the model. The message names the equation that is violated most. Do not use these levels. |
| `4 Infeasible` | The constraints cannot hold together. Check the data and bounds. |
| `12 Error Unknown` | No usable solution was returned. If the solver hit an iteration limit, check the starting values and the limit. |
| `8 Integer Solution` | An integer solution, perhaps not the best one. The message gives the remaining gap. |

### Models that name another solver

Existing models often contain a line such as `option nlp = conopt4;`. OpenGAMS then uses one of its own solvers and prints a notice:

| In the model | OpenGAMS uses |
| --- | --- |
| `cplex`, `gurobi`, `xpress`, `mosek`, `cbc` and similar | The automatic choice for `LP` and `MIP` |
| `conopt`, `knitro`, `minos`, `snopt` | `ipopt`; an error if it is not installed |
| `path`, `miles`, `nlpec` | The automatic choice for `MCP` |
| `dicopt`, `sbb`, `baron`, `shot` and similar | `minlp` |

With the Rust engine, a solver that GAMS offers for several model types may be named for each of them, as in `option lp = conopt, nlp = baron;`. OpenGAMS then also uses its own solver for that type.

---

## 8. Next steps

The [tutorials](tutorials/README.md) develop five complete examples: scenarios in GAMS, models in Python, data exchange, equilibrium models, and a small open-economy CGE model.
