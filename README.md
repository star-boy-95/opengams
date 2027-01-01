# OpenGAMS

[![PyPI](https://img.shields.io/pypi/v/opengams)](https://pypi.org/project/opengams/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/star-boy-95/opengams/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/downloads/)

OpenGAMS runs models written in the GAMS language (`.gms` files) without a GAMS installation. It is free and open source (MIT), with Rust and Python engines. It has its own solvers for small models and can use larger free solvers such as IPOPT and HiGHS. It reads and writes GDX files, and Excel files with an optional package.

You need a terminal (command window) for the steps below. You do not need to know Python.

*OpenGAMS is an independent project. It is not affiliated with or endorsed by GAMS Development Corp. or the World Bank.*

## Install

You need [Python 3.10 or newer](https://www.python.org/downloads/). First create a *virtual environment*, a folder that keeps OpenGAMS separate from other Python programs. Many Linux systems refuse `pip install` without one.

On Linux and macOS:

```bash
python3 -m venv opengams-env
source opengams-env/bin/activate
pip install "opengams[ipopt,excel]"
```

On Windows (Command Prompt):

```bat
py -m venv opengams-env
opengams-env\Scripts\activate
pip install "opengams[ipopt,excel]"
```

Repeat the second line, which activates the environment, in every new terminal. If the first line fails on Debian or Ubuntu, run `sudo apt install python3-venv` and try again.

This installs IPOPT for nonlinear models, openpyxl for modern Excel files and xlrd for reading older `.xls` files. Use `.xlsx` for output. Run `opengams doctor` and check the IPOPT and openpyxl lines. For a smaller install, `pip install opengams` includes the matching engine package. See [Installation](https://github.com/star-boy-95/opengams/blob/main/docs/GETTING_STARTED.md#1-installation).

### The Rust engine

Since 0.8.0, OpenGAMS runs programs in an engine written in Rust, which is [faster for most models](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md#whom-it-helps). `pip install opengams` brings it along. On computers without a ready-made package, OpenGAMS uses its Python engine. It also switches to Python for the few features that Rust does not have, where it is safe to start again. Otherwise it stops and says what to do. `opengams doctor` shows which one is active, and `OPENGAMS_BACKEND=python` goes back to Python. See the [Rust engine guide](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md).

### Performance (`v0.8.0`: Python fallback vs Rust `opengams-fast`)

Single-threaded (`OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1`) Linux x86\_64 comparison on OpenGAMS `v0.8.0` with IPOPT and HiGHS:

| Benchmark | Pure-Python (`OPENGAMS_BACKEND=python`) | Rust default (`opengams-fast` `0.8.0`) | Speedup / Gain |
| --- | ---: | ---: | --- |
| Small LP CLI (`trnsport.gms`) | 0.19 s / 48.5 MiB | **0.13 s / 40.9 MiB** | **1.5× faster**, 16% less RAM |
| Built-in 7-model multi-solver suite | 19/19 pass, 1.68 s, 102.6 MiB | **22/22 pass (+Clarabel), 1.17 s, 52.4 MiB** | **1.4× faster** (4.0× on `scipy`), **2.0× less RAM** |
| Synthetic 9,200-eq × 3-yr `CNS` (IPOPT) | 2.66 s / 179.2 MiB | **0.48 s / 80.7 MiB** | **5.5× faster**, **2.2× less RAM** |
| 47-repo / 304-program corpus (5 s cutoff) | 136 pass, 46 timeouts, 83.1 s\*, 58.5 MiB† | **145 pass, 40 timeouts, 40.5 s\*, 43.7 MiB†** | **+9 passing**, **13% fewer timeouts**, **2.05× faster\***, **25% less RAM†** |
| MANAGE-WB Ghana baseline (`run.gms`, 39 solves) | 2 min 7 s (127 s) | **1 min 20 s (80 s)** | **1.6× faster** (**3.0×** vs `v0.4.1`) |
| MANAGE-WB Ghana full suite (114 solves, `-j 1`) | 5 min 58 s (358 s), 1,440 MiB | **3 min 38 s (218 s), 918 MiB** | **1.6× faster** (**2.9×** vs `v0.4.1`), **36% less RAM** |
| MANAGE-WB Ghana full suite (parallel `-j 2`) | — | **2 min 41 s (161 s), 934 MiB** | **2.2× faster** vs Python `-j 1` (**3.9×** vs `v0.4.1` `-j 1`) |

*\*Sum of per-program wall times across the 133 public corpus programs that complete under 5 s in both engines; †median peak RSS (`VmHWM`) across passing corpus programs.* See the [corpus sweep & public benchmark report](https://github.com/star-boy-95/opengams/blob/main/docs/CORPUS_SWEEP.md) (with single-command reproduction instructions), the [`v0.4` → `v0.8` MANAGE trajectory](https://github.com/star-boy-95/opengams/blob/main/docs/ROADMAP.md#v04--v08-speed--parity-trajectory-manage-wb-ghana-20152050), and the [Rust engine guide](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md).

## Run a model

OpenGAMS contains seven small example models. This saves one as a file and solves it:

```bash
opengams library list
opengams library show trnsport > trnsport.gms
opengams run trnsport.gms
```

The result is a listing, as in GAMS. Among other lines it shows:

```text
**** SOLVER STATUS     1 Normal Completion
**** MODEL STATUS      1 Optimal
**** OBJECTIVE VALUE   153.6750
```

Run your own model in the same way. Some useful variations:

```bash
# Write the listing and the results to files; --quiet prints nothing on the screen
opengams run trnsport.gms --quiet --lst trnsport.lst --ogdx trnsport.gdx

# Change the value of a scalar for one run
opengams run trnsport.gms --param f=120

# Check the model without solving it
opengams check trnsport.gms

# Which solvers are installed?
opengams solvers
```

All commands and options are in [Getting Started](https://github.com/star-boy-95/opengams/blob/main/docs/GETTING_STARTED.md).

## Work in the browser

```bash
opengams studio
```

This opens OpenGAMS Studio at `http://127.0.0.1:8765`, on your own computer only. You can edit and solve a model, look at tables and charts, and compare scenarios with other parameter values. Studio cannot open or save files: paste your model into the editor. Press Ctrl+C in the terminal to stop it.

## Run the World Bank's MANAGE-WB model

```bash
pip install "opengams[manage]"
opengams doctor --manage
opengams manage setup ./my-project
opengams manage run ./my-project
opengams manage ui ./my-project
```

These commands install what the model needs, check your computer, download MANAGE-WB (about 110 MB), run it for Ghana to 2050 and show the results in the browser. The [MANAGE guide](https://github.com/star-boy-95/opengams/blob/main/docs/MANAGE_GUIDE.md) explains each step.

## Write a model in Python

```python
from opengams import Container, Set, Parameter, Variable, Equation, Model, Sum

m = Container()
i = Set(m, "i", records=["wheat", "maize"])
profit = Parameter(m, "profit", [i], records={"wheat": 3.0, "maize": 5.0})

x = Variable(m, "x", type="positive", domain=[i])
z = Variable(m, "z", type="free")

obj = Equation(m, "obj")
obj.define(lambda: z == Sum(profit[k] * x[k] for k in i))
land = Equation(m, "land")
land.define(Sum(x[k] for k in i) <= 10.0)

farm = Model(m, "farm", problem="LP", sense="MAX", objective=z)
result = farm.solve()
print(result.model_status.name, result.objective_value)

profit["wheat"] = 8.0
print(farm.solve().objective_value)
```

```text
OPTIMAL 50.0
80.0
```

`lambda:` makes the equation use the current prices at each solve. Without it, the equation keeps the first prices and gives no warning: see [Changing prices and sets](https://github.com/star-boy-95/opengams/blob/main/docs/GETTING_STARTED.md#changing-prices-and-sets-between-solves).

## What it covers

| Area | Supported |
| --- | --- |
| Model types | `LP`, `MIP`, `RMIP`, `NLP`, `DNLP`, `QCP`, `CNS`, `MCP`, `MINLP`, `MIQCP`, `RMINLP`, `RMIQCP` |
| Built-in solvers | `simplex` (LP), `bnb` (MIP), `auglag` (NLP), `mcp` (MCP, CNS), `minlp` (MINLP) |
| Included in the Rust engine | HiGHS, Clarabel (optional with the Python engine) |
| Optional solvers | IPOPT, SciPy, SCIP, GLPK, Bonmin |
| Language | Sets, tables, equations, loops, `$` conditions, `$` directives, macros, `put` files, listings |
| Data | GDX version 7, Excel (`gdxxrw`), GAMS Connect, CSV |

Not supported, among others: `MPEC` and MPSGE models, `SOS1`, `SOS2`, `SemiCont` and `SemiInt` variables, and solver option files. OpenGAMS stops with an error at a statement it does not know. The [feature list](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md) has the details.

## Can I trust the results?

- **Every solution is checked** against the equations of the model before OpenGAMS reports it as solved. For linear models without integer variables (`LP`), "optimal", "infeasible" and "unbounded" are proven. The Python engine proves this for the rounded coefficients: with square roots or other irrational coefficients, an infeasible model can [look unbounded](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md#lp-and-mip-results) there. With integer or binary variables (`MIP`), OpenGAMS can also accept the solver's answer after checks, without a proof. For nonlinear models, "locally optimal" rests on a numerical test, which can fail in rare cases and gives no bound on the error: see the [known limits](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md#known-limits).
- **MANAGE-WB** for Ghana, 2015–2050, agrees with GAMS 55.2: real GDP, nominal GDP and the exchange rate within 0.0001 (relative), sector output within 0.001. The run started from the balanced data of the GAMS run. For 110 of the 140 countries and regions of the model, OpenGAMS solves [all steps through 2016](https://github.com/star-boy-95/opengams/blob/main/docs/MANAGE_GUIDE.md#which-countries-run); these results have not been compared with GAMS. See the [comparison](https://github.com/star-boy-95/opengams/blob/main/docs/ROADMAP.md#m5-results-december-2026).
- **Public models:** OpenGAMS runs 145 of 304 public GAMS programs to the end without changes under a 5-second limit (`v0.8.0` Rust engine with IPOPT; 169 accepted including 24 that need more than 5 seconds). Most of the others lack data files, need external commands or are parts of larger programs. This test does not compare results with GAMS. See the [corpus sweep](https://github.com/star-boy-95/opengams/blob/main/docs/CORPUS_SWEEP.md).

## Models from other people

A GAMS model can start programs on your computer (`$call`, `execute`, embedded Python). OpenGAMS refuses this unless you add `--allow-exec`. Use that option only for models you trust. See the [security policy](https://github.com/star-boy-95/opengams/blob/main/SECURITY.md).

## Documentation

- [Getting Started](https://github.com/star-boy-95/opengams/blob/main/docs/GETTING_STARTED.md): installation, commands, data files, choice of solver
- [Rust engine guide](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md): the default engine, its limits, and how to choose the Python engine
- [MANAGE guide](https://github.com/star-boy-95/opengams/blob/main/docs/MANAGE_GUIDE.md): run MANAGE-WB, step by step
- [Tutorials](https://github.com/star-boy-95/opengams/blob/main/docs/tutorials/README.md): five complete examples
- [Feature list](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md): what is supported, and how it differs from GAMS
- [Roadmap](https://github.com/star-boy-95/opengams/blob/main/docs/ROADMAP.md) and [changelog](https://github.com/star-boy-95/opengams/blob/main/CHANGELOG.md)
- For developers: [contributing](https://github.com/star-boy-95/opengams/blob/main/CONTRIBUTING.md), [architecture](https://github.com/star-boy-95/opengams/blob/main/docs/ARCHITECTURE.md), [native ABI](https://github.com/star-boy-95/opengams/blob/main/docs/NATIVE_ABI.md), [profiling](https://github.com/star-boy-95/opengams/blob/main/docs/PROFILING.md), [code of conduct](https://github.com/star-boy-95/opengams/blob/main/CODE_OF_CONDUCT.md)

## License

[MIT](https://github.com/star-boy-95/opengams/blob/main/LICENSE). Parts of the GDX reader follow GAMS-dev/gdx; see [THIRD_PARTY_LICENSES](https://github.com/star-boy-95/opengams/blob/main/THIRD_PARTY_LICENSES).
