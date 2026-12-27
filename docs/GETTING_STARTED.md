# Getting Started with OpenGAMS

This guide walks through installing **OpenGAMS (`v0.4.1`)**, running `.gms` models from the CLI and Python API, launching Web Studio, exchanging data via GDX/Excel/Connect, and choosing the right solver.

For exact compatibility notes on every directive, option, and model status code, see [FEATURE_SUPPORT.md](FEATURE_SUPPORT.md).

---

## 1. Installation

OpenGAMS requires **Python 3.10+** and has **zero mandatory dependencies**.

```bash
# Core engine (pure Python: language, runtime, built-in solvers, binary GDX v7, Studio)
# To install from source instead, run `pip install .` in a checkout
pip install opengams
```

Install optional extras when you want faster external solvers, Excel support, or packaging/lint tools:

| Extra | Installs | Best For |
| --- | --- | --- |
| `opengams[solvers]` | `scipy>=1.11`, `highspy>=1.7` | Fast LP, RMIP, and MIP models |
| `opengams[scip]` | `pyscipopt>=5.0` | Global LP, MIP, QCP, NLP, MIQCP, and MINLP models |
| `opengams[clarabel]` | `clarabel>=0.9`, `scipy>=1.11` | Interior-point LP, RMIP, and convex QCP (including SOC quadratic constraints) |
| `opengams[ipopt]` | `opengams-ipopt>=0.4.1` (`cyipopt>=1.4` where no wheel exists), `numpy>=1.24` | Large NLP, QCP, DNLP, CNS, MCP, and MINLP relaxations |
| `opengams[excel]` | `openpyxl>=3.1` | Built-in `gdxxrw` and Excel agents in GAMS Connect |
| `opengams[manage]` | `solvers` + `ipopt` + `excel` | MANAGE-WB workflow stack |
| `opengams[all]` | `solvers` + `scip` + `clarabel` + `ipopt` + `excel` | All optional solver and Excel extras |
| `opengams[dev]` | `build>=1.2`, `twine>=5.0`, `ruff>=0.6` | Packaging checks and linting |

`opengams-ipopt` bundles the IPOPT library and ships wheels for macOS arm64 (14+), Linux x86_64/aarch64 (glibc 2.28+), and Windows x86_64. Other platforms, such as Intel macOS, get `cyipopt` instead, which requires a system IPOPT library (e.g., `coinor-libipopt-dev >= 3.12`). On older macOS arm64, older glibc, or musl Linux, `pip` finds no `opengams-ipopt` wheel: install `cyipopt>=1.4` and `numpy` directly instead of the extra.

```bash
pip install "opengams[solvers]"
pip install "opengams[ipopt]"
pip install "opengams[excel]"
pip install "opengams[manage]"
```

OpenGAMS also auto-detects these optional system executables when present on `PATH`:
- **`glpsol`** (GLPK) — enables `--solver glpk` for LP/RMIP/MIP
- **`bonmin`** (COIN-OR Bonmin) — enables `--solver bonmin` for MINLP/MIQCP

Verify what is available in your environment:

```bash
opengams solvers
```

---

## 2. Running `.gms` Models

### Built-in Model Library

OpenGAMS ships with 7 example models: `trnsport`, `diet`, `production`, `knapsack`, `facility`, `portfolio`, and `cobb_douglas`.

```bash
opengams library list
opengams library show trnsport
opengams library run trnsport
opengams library run knapsack --solver bnb
```

### Running Your Own File

```bash
# Print a classic GAMS-style .lst listing to stdout
opengams run model.gms

# Write the listing and OGDX JSON results to files (--ogdx results.gdx writes binary GDX)
opengams run model.gms --lst model.lst --ogdx model.ogdx.json

# Print structured JSON results instead of the listing
opengams run model.gms --json

# Suppress the .lst listing on stdout for scripting (still writes --lst and --ogdx)
opengams run model.gms --quiet --lst model.lst --ogdx model.ogdx.json

# Check syntax and instantiation without invoking a solver
opengams check model.gms
```

If a run fails and `--lst` is set, the error message is written to the listing file.

---

## 3. CLI Flags Reference

Every subcommand can also be run with `python3 -m opengams ...`.

Top-level flag: `-V` / `--version` prints `opengams <version>` and exits `0`.

| Subcommand | Purpose | Key Flags |
| --- | --- | --- |
| `run <file>` | Compile, execute, and solve a `.gms` file | `--solver <name>`, `--lst <path>`, `--ogdx <path>`, `--json`, `-q`/`--quiet`, `--param k=v`, `--allow-exec`, `--gams-arg name=value` |
| `check <file>` | Parse and instantiate without solving | `--allow-exec`, `--gams-arg name=value` |
| `export <file>` | Export to CPLEX LP, MPS, or OGDX JSON | `--format {lp,mps,json}`, `-o/--output <path>`, `--solver <name>`, `--param k=v`, `--allow-exec`, `--gams-arg name=value` |
| `solvers` | List built-in and detected external solvers | `--json` |
| `doctor` | Check environment readiness, IPOPT/Excel, and run smoke solves | `--manage`, `--dir <path>`, `--no-smoke`, `--json` |
| `manage {setup,run,sam-template,sam-check,ui}` | Turnkey MANAGE-WB project workflow, checks/reports, custom SAM tools, and safe local runner UI (see [MANAGE_GUIDE.md](MANAGE_GUIDE.md)) | `--country`, `--to`, `--scenarios`, `--sam`, `--resume`, `--trust-model`, `--sam-sensitivity`, `--json` |
| `library {list,show,run} [name]` | Browse or run built-in examples | `--solver <name>` (for `run`) |
| `studio` | Launch the local Web IDE & MIRO runner | `--host`, `--port`, `--no-open`, `--allow-remote`, `--allowed-host` |

### Common Flag Details

- **`-q` / `--quiet`** (with `run`): Suppresses the `.lst` listing printed to stdout while still writing `--lst` and `--ogdx` files and reporting errors on stderr. If `--json` is also passed, structured JSON is still emitted on stdout.
- **`--solver <name>`**: Override solver selection with `auto` (default) or any registered backend: `simplex`, `bnb`, `auglag`, `minlp`, `mcp`, `highs`, `scipy`, `scip`, `clarabel`, `glpk`, `ipopt`, `bonmin`.
- **A solver that is not installed**: a solver you name must be installed, so `--solver clarabel` or `glpk` without it is an error. The exception is names that existing `.gms` files use for GAMS solvers, `scip` among them: for LP, MIP and MINLP models OpenGAMS solves with another solver and prints a notice (see section 7).
- **`--allow-exec`**: Explicitly permits `$call`, `execute`, `put_utility 'exec'/'shell'`, and embedded Python/Connect blocks. Off by default and permanently disabled in Studio. Only enable for sources you trust (see [SECURITY.md](../SECURITY.md)).
- **`--gams-arg name=value`**: Pass GAMS compile-time options or double-dash parameters (repeatable):
  ```bash
  opengams run model.gms --gams-arg curdir=data --gams-arg optdir=opt --gams-arg=--scenario=base
  ```
  Note: `--gams-arg curdir=...` sets the working directory used to resolve relative paths.
- **`--param name=value` / `--param name.idx=value`**: Override scalar or 1-D indexed parameter values for sensitivity runs (repeatable):
  ```bash
  opengams library show trnsport > trnsport.gms
  opengams run trnsport.gms --param f=120 --param a.seattle=400
  ```
- **`--format {lp,mps,json}`** (with `export`): Exports the last `Solve` statement to CPLEX `.lp` or `.mps` (linear/MIP models; linear `CNS` export is rejected), or exports the full context as OGDX JSON.

---

### Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | The command completed. As in GAMS, an infeasible or unbounded solve also exits `0`: read the model status in the listing or `--json` output. |
| `1` | The model file was not found (`run`, `check`, `export`); `export` to LP/MPS of a file without `Solve`; `library show`/`run` without a name; `doctor` found the environment not ready; `manage sam-check` rejected the workbook; `manage run` did not complete or its checks failed; the reader of the result closed the pipe (`opengams run big.gms \| head`). On Windows, and for output printed line by line with `PYTHONUNBUFFERED` set, a closed pipe can give `2` instead. |
| `2` | Any other error, such as a compile or execution error, a missing solver, a port in use, or wrong command-line arguments. |

---

## 4. Python API (`OpenGAMSPy`)

### Solving a Model in Python

```python
from opengams import Container, Set, Parameter, Variable, Equation, Model, Sum

c = Container()
i = Set(c, "i", records=["a", "b"])
p = Parameter(c, "p", [i], records={"a": 3.0, "b": 5.0})

x = Variable(c, "x", type="positive", domain=[i])
z = Variable(c, "z", type="free")

obj = Equation(c, "obj")
obj.define(lambda: z == Sum(max(p[k], 4) * x[k] for k in i))

cap = Equation(c, "cap")
cap.define(lambda: Sum(x[k] for k in i) <= 10.0)

m = Model(c, "demo", problem="LP", sense="MAX", objective=z)
res = m.solve(solver="auto")
print(res.model_status.name, res.objective_value)
p["b"] = 2  # The price falls below the guaranteed price of 4
print(m.solve().objective_value)  # 40
x.up["b"] = 2
x.up["a"] = 6
print(m.solve().objective_value)  # 32 from selling eight units
x.up["a"] = 8
print(m.solve().objective_value)  # 40 from selling ten units
print(m.to_gams())
```

### Changing prices and sets between solves

**Read changing data inside the function.** The first solve sells ten units at 5. The second uses the guaranteed price of 4. Each call to `solve()`, `build_ir()` or `to_gams()` repeats the calculation. This includes Python conditions, `max`, math functions and loops over sets.

For one equation per market, use `limit = Equation(c, "limit", [i])` and `limit.define(lambda k: x[k] <= p[k])`. An empty set gives no rows. To switch back to assigning individual rows, create a new equation. When reporting total sales, use `sum(x.l[(k,)] for k in i)` because `x.l` can still contain levels for markets that have left the set.

**A fixed equation keeps the original numbers without warning.** If `p["a"]` is 4 when you write `obj.define(z == p["a"])`, setting `p["a"] = 9` and solving again still gives 4. Write `obj.define(lambda: z == p["a"])` and the next solve gives 9. The same rule applies to a level `x.l["a"]`, marginal `x.m["a"]` or bound `x.up["a"]` read in an equation. A number calculated outside the function stays fixed too.

OpenGAMS reads bounds and starting levels at each solve. In the dictionaries it creates for `.lo`, `.up`, `.l`, `.m` and parameter records, `"A"` and `("a",)` refer to one entry. The last assignment wins. Keys are lowercase tuples. For JSON, export `x.records`.

**A dictionary you assign stays yours.** After `x.up = capacity`, edits to `capacity` affect the next solve. After `x.l = results`, OpenGAMS writes levels into `results`. Use one spelling per label in your dictionary. Lowercase tuple keys such as `("a",)` work for both parameter records and results.

Keep the calculations in a definition free of changes to model data. For an independent copy of a model with functions, put the model construction in a function and call it again. Deep copying and pickling such models raise an error because the functions can still refer to the original model.

### MCP, MINLP, and RMINLP in Python

```python
from opengams import Container, Variable, Equation, Model

c = Container()

# Mixed Complementarity Problem (MCP): no objective, pair equations with variables
x = Variable(c, "x", type="positive")
eq = Equation(c, "eq")
eq.define(x - 2 >= 0)
comp = Model(c, "comp", problem="MCP", matches={eq: x})
print(comp.solve().model_status.name, x.l[()])

# Relaxed MINLP / MIQCP
n = Variable(c, "n", type="integer")
z = Variable(c, "z", type="free")
obj = Equation(c, "obj")
obj.define(z == (n - 1.5) * (n - 1.5))
relaxed = Model(c, "rel", problem="RMINLP", sense="MIN", objective=z)
print(relaxed.solve().objective_value, n.l[()])
```

For `MINLP`, `MIQCP`, `RMINLP`, `RMIQCP`, and `CNS`, pass the corresponding `problem=` string to `Model(...)`.

### Running `.gms` Source from Python

```python
from opengams import run_gams
from opengams.models import get_library_model_source

ctx = run_gams(
    get_library_model_source("trnsport"),  # or open("model.gms", encoding="utf-8").read()
    solver="auto",
    base_dir=".",
    param_overrides={"f": 120.0},
    allow_exec=False,
    gams_args={"--n": "5"},
)
print(ctx.solves[-1].result.objective_value)
```

---

## 5. OpenGAMS Studio & MIRO Web IDE

```bash
opengams studio                  # opens http://127.0.0.1:8765
opengams studio --port 9000 --no-open
```

Studio provides an editor for `.gms` models, built-in library browser, `.lst` listing viewer, primal/dual solution tables, charts, and a scenario runner.

By default, Studio only accepts loopback connections (`127.0.0.1`, `localhost`, `::1`), enforces per-session CSRF tokens, blocks filesystem I/O (`allow_file_io=False`), and disables `--allow-exec`. Binding to a non-loopback address requires explicit opt-in:

```bash
opengams studio --host 0.0.0.0 --allow-remote --allowed-host myhost.example
```

---

## 6. Working with GDX, Excel, and GAMS Connect

### Binary GDX v7 and OGDX JSON

- **`$gdxin`, `$gdxout`, `$load*`, `$unload`, `execute_load`, `execute_loaddc`, `execute_unload`, `execute_loadpoint`**: Read and write binary **GDX version 7** in pure Python (no external GDX library needed). Files ending in `.json` use human-readable **OGDX JSON**.
- **Domain projection & renaming**: Supports `a=b`, `a<b.dim1`, `a<=b`, fields (`p=x.l`), and universe loads (`a=*`).
- **Implicit sets**: `p(s<)`, in the declaration or in the list, fills `s` with the labels of `p`. If one `execute_load` or `$loadr` has several such symbols, or `s` itself, `s` takes the labels of all of them; `$load` needs `$onMulti` for that. (GAMS fills sets this way only at compile time.)
- **Labels**: As in GAMS, `A` and `a` are the same label, but `Ä` and `ä` are two different ones.
- **Acronyms & special values**: Which values come back when data is written and read again:

| Way | `NA` | `UNDF` | `EPS` | `+INF`, `-INF` | Acronyms |
| --- | --- | --- | --- | --- | --- |
| GDX (`execute_unload`, `$unload`) and OGDX JSON | yes | yes | yes | yes | yes, by name; `$unload` of one is an error |
| Connect: `GDXWriter`, `GDXReader` | yes | yes | yes | yes | error |
| Connect: CSV and Excel, with `valueSubstitutions` | yes | yes | yes | yes | error |
| Connect: `CSVReader` without `valueSubstitutions` | left out, with a warning | error | error | error | error |
| Connect: `PandasExcelReader` without `valueSubstitutions` | error | error | error | error | error |
| `gdxxrw` | yes | yes | yes | yes | error |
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
- **OGDX files of OpenGAMS 0.4.1 and older** hold less: `null` stands for both `NA` and `UNDF` and is read as `NA`. Acronyms are numbers (1e301 for the first, 2e301 for the second) and are assumed to be declared in the same order in the reading program; other numbers of 1e301 and more are an error, because these files do not tell them from acronyms. `EPS` in variables and equations, bounds of equations, `.scale` and set texts are missing. Labels such as `Ä` were stored as `ä`.
- **OGDX files of other programs** need every entry that OpenGAMS writes: `domain` and `elements`, `values` or `records` of each symbol, the `type` of a variable, and in each record `key` with `value`, or with `level` and `marginal`, and for variables `lower` and `upper`.

### Built-in `gdxxrw` (requires `opengams[excel]` + `--allow-exec`)

`$call gdxxrw ...` and `execute 'gdxxrw ...'` run in-process on `openpyxl`:
- Handles label trimming, blank/zero dropping for parameters, `rdim`/`cdim` defaults, and downward/rightward cell clearing on write.
- Evaluates common Excel formulas that lack cached values (`+ - * / &`, comparisons, 1D/2D cross-sheet references, `IF`, `AND`, `OR`, `NOT`, `SUM`, `AVERAGE`, `MIN`, `MAX`, `SUMIF`, `SUMIFS`, `INDEX`, `MATCH`, `VLOOKUP`, `HLOOKUP`, `ABS`, `ROUND`, `SUBSTITUTE`, `ADDRESS`, `COLUMN`). Unsupported formulas, circular references, and approximate lookups fail safe with a warning rather than guessing.

### GAMS Connect (requires `--allow-exec`)

Supports `$onEmbeddedCode Connect:`, `embeddedCode Connect:`, and `ConnectDatabase` in embedded Python with agents for:
- **I/O**: `CSVReader`, `CSVWriter`, `GDXReader`, `GDXWriter`, `GAMSReader`, `GAMSWriter`, `PandasExcelReader`, `PandasExcelWriter`, `ExcelWriter`, `RawExcelReader`, `RawExcelWriter` (extension)
- **Transforms**: `Projection` (with extension `asParameter`), `Filter`, `LabelManipulator` (with extensions `prefix`, `suffix`), `PythonCode`

Blocks are transactional: all symbols are stored or none. Full agent option lists live in [GAMS Connect](FEATURE_SUPPORT.md#gams-connect).

---

## 7. Choosing Solvers

| Problem Type | Default Auto Selection | Built-in | Optional External |
| --- | --- | --- | --- |
| `LP`, `RMIP` | `highs` → `scipy` → `scip` → `clarabel` → `simplex` (uses `simplex` directly for small extreme-scale models) | `simplex` | `highs`, `scipy`, `scip`, `clarabel`, `glpk` |
| `MIP` | `highs` → `scipy` → `scip` → `bnb` (uses `bnb` directly for small extreme-scale models) | `bnb` | `highs`, `scipy`, `scip`, `glpk` |
| `QCP` | `ipopt`; if not installed, `auglag` for ≤ 500 vars & eqs, else `scip` → `clarabel` → `auglag` | `auglag` | `ipopt`, `scip`, `clarabel` (convex QCP) |
| `NLP`, `DNLP`, `RMINLP`, `RMIQCP` | `ipopt`; if not installed, `auglag` for ≤ 500 vars & eqs, else `scip` → `auglag` (`scip` excludes `DNLP`) | `auglag` | `ipopt`, `scip` |
| `CNS` | `ipopt` if installed, then `mcp` if that fails on ≤ 500 eqs; else `mcp` (errors above 500 without IPOPT) | `mcp` | `ipopt` |
| `MCP` | `ipopt` alone for > 500 eqs; else `mcp` falling back to `ipopt` | `mcp` | `ipopt` |
| `MINLP`, `MIQCP` | Linear models solve as `MIP`; otherwise `minlp` (relaxations use `ipopt` if installed, else `auglag`) | `minlp` | `scip`, `bonmin` (executable on `PATH`) |

For models that use `abs`, `min` or `max` on decision variables, use `DNLP` for compatibility with [GAMS](https://www.gams.com/latest/docs/UG_Equations.html). OpenGAMS also accepts these functions in an `NLP`. At a kink a derivative can be misleading. For a single objective equation, OpenGAMS can sometimes prove the initial point optimal from an interval bound, as for minimizing `abs(x)` at zero.

On a nonlinear model of up to 500 variables and equations, IPOPT first gets at most 3000 iterations (its own default). If it confirms no solution, `auglag` gets what is left of `iterlim` and `reslim`. Its result is used only if it proves the model unbounded, or is optimal and IPOPT's descent check finds no better point next to it. If IPOPT stops at a flat point, where the curvature does not show whether it is a minimum (a model that starts at `x = y = 0` often does), in a model of at most 50 variables or without having moved from the start, or if the model uses a function whose slope or curvature jumps (`abs`, `min`, `max`, `signpower`), `auglag` gets up to 5 seconds to find a better one, and IPOPT continues from there.

**Units.** IPOPT's tolerances are absolute, so OpenGAMS changes units where that matters and reports results in yours: an objective whose gradient per relative change of a variable is below 0.01 is solved again scaled up (marginal utilities of 1e-8 are normal with income in currency units), and after "Search direction becomes too small", variables above 100 are solved again counted in units of their size. A minimum found that way must pass the descent check in your units, by a convexity bound or two restarts that converge. A model whose values differ by many orders of magnitude can still be refused: state it in other units (`.scale` has no effect). A square model with a dummy objective may still solve as `CNS`. The built-in `auglag` also judges stationarity per relative change of a variable. It does not converge on many models in large units and then reports `7 Intermediate Nonoptimal`; install IPOPT for those.

### Verification Semantics to Know

- **`LP`/`RMIP` (all solvers) and `bnb` (`MIP`)**: `OPTIMAL`, `INFEASIBLE`, and `UNBOUNDED` are certified in exact rational arithmetic. Unproven results become `7 Intermediate Nonoptimal`.
- **External `MIP` (`highs`, `scipy`, `scip`, `glpk`)**: External MIP solvers do not export proof trees, so results are checked against bounds, LP relaxations, and (for small models) a bounded `bnb` check. See [LP and MIP results](FEATURE_SUPPORT.md#lp-and-mip-results) for the exact trust rules.
- **`MINLP`/`MIQCP`**: `minlp` only reports `1 Optimal` or `10 Integer Infeasible` with a rational box-relaxation proof; otherwise feasible solutions report `8 Integer Solution` with their gap. `bonmin` and `scip` nonlinear/MINLP solutions are verified for feasibility without claiming unproven global optimality (`8 Integer Solution` for `MINLP`/`MIQCP`, `2 Locally Optimal` for continuous `QCP`/`NLP`/`RMINLP`/`RMIQCP`, and `5 Locally Infeasible` for unverified infeasibility).
- **`MCP`/`CNS`**: Solutions are checked on the unscaled equations as written using outward-rounded interval arithmetic (up to 128 digits).

For commercial solver names in existing `.gms` files:
- `cplex`, `gurobi`, `xpress`, `mosek`, `cbc`, etc. fall back to the default linear solver with a logged notice.
- `conopt*`, `knitro`, `minos`, `snopt` fall back to `ipopt` with a logged notice (and error if `ipopt` is not installed).
- `path`, `miles`, `nlpec` fall back to the MCP solver chain with a logged notice.
- `dicopt`, `sbb`, `baron`, `scip` (when `pyscipopt` is not installed), `shot`, etc. fall back to `minlp` with a logged notice.

---

## 8. Next Steps: Worked Tutorials

Ready to build complete, multi-step models? See the [Worked Tutorials Index](tutorials/README.md) for four zero-dependency end-to-end guides:

1. [Scenario-Driven Multi-Period `.gms` Workflows (LP, MIP, NLP)](tutorials/01_gms_scenarios.md)
2. [Algebraic Modeling in Python (`OpenGAMSPy`)](tutorials/02_opengamspy.md)
3. [Binary GDX v7, OGDX JSON/CSV, and GAMS Connect ETL](tutorials/03_gdx_ogdx_connect.md)
4. [Economic MCP Equilibrium Models](tutorials/04_mcp_equilibrium.md)
