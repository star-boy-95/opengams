# OpenGAMS

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/star-boy-95/opengams/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/downloads/)
[![Zero Core Dependencies](https://img.shields.io/badge/Dependencies-zero%20core-brightgreen.svg)](https://github.com/star-boy-95/opengams/blob/main/pyproject.toml)
[![PyPI](https://img.shields.io/pypi/v/opengams)](https://pypi.org/project/opengams/)

An open-source, MIT-licensed, zero-dependency implementation of the **General Algebraic Modeling System (GAMS)** ecosystem — combining a `.gms` compiler and preprocessor, built-in LP/MIP/NLP/MCP/MINLP solvers with exact automatic differentiation, optional high-performance external solver adapters, rational and interval solution verification, binary GDX v7 & Excel/Connect ETL, a Python modeling API (`OpenGAMSPy`), and an interactive **Studio & MIRO** web IDE.

## Why OpenGAMS?

- **Run existing `.gms` models with zero core dependencies.** Requires only Python 3.10+ for parsing, preprocessing, sparse execution, binary GDX v7, built-in solvers, `.lst` listings, and Studio.
- **Results are checked, not trusted.** Every `LP`, `MIP`, `NLP`, `CNS`, `MCP`, and `MINLP` solution is verified against the model as written — using exact rational arithmetic and outward-rounded interval arithmetic rather than trusting floating-point solver tolerances. For nonlinear models, that a feasible point is also a *local optimum* is a numerical check, not a proof, and [can fail in rare cases](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md#ipopt-local-minima).
- **Opt-in scale when you need it.** Drop in `highspy`, `scipy`, `pyscipopt`, `clarabel`, `glpsol`, `ipopt`, `bonmin`, or `openpyxl` extras whenever models grow into thousands of variables and equations.
- **Safe by default.** External execution (`$call`, `execute`, embedded Python/Connect) requires explicit `--allow-exec`, and **OpenGAMS Studio** runs sandboxed on loopback with CSRF and DNS-rebinding defenses.

## Feature Overview

| Capability | OpenGAMS `v0.4.1` |
| --- | --- |
| **Model Types** | `LP`, `MIP`, `RMIP`, `NLP`, `DNLP`, `QCP`, `CNS`, `MCP`, `MINLP`, `MIQCP`, `RMINLP`, `RMIQCP` |
| **Built-in Solvers (zero deps)** | Two-Phase Simplex (`simplex`), Branch-and-Bound MIP (`bnb`), PHR Augmented Lagrangian + Projected L-BFGS (`auglag`), Branch-and-Bound MINLP/MIQCP (`minlp`), Semismooth Newton MCP/CNS (`mcp`) |
| **Optional External Solvers** | **HiGHS** (`highs`), **SciPy** (`scipy`), **SCIP** (`scip` via `pyscipopt` for LP/MIP/QCP/NLP/MIQCP/MINLP), **Clarabel** (`clarabel` for LP/RMIP/convex QCP), **GLPK** (`glpk`), **IPOPT** (`ipopt` with exact sparse Jacobian & Hessian), **Bonmin** (`bonmin` executable adapter, solutions verified without claiming global optimality) |
| **GAMS Language (`.gms`)** | Full `$` preprocessor (macros, includes, tagged conditionals, `$onDelim`, `$onEps`, Windows-1252 fallback), sparse hash-indexed execution, exact `EPS`/`NA`/`UNDF`/`±INF` arithmetic, `Loop`/`If`/`While`/`For`/`Repeat`, `File`/`Put`, `.lst` reporting, `.lp`/`.mps` export |
| **Data Exchange (GDX & OGDX)** | Pure-Python binary **GDX v7** reader/writer (compressed & uncompressed, acronyms, domains, projections) plus human-readable **OGDX** JSON/CSV |
| **Excel & Connect ETL** | Built-in `gdxxrw` replacement on `openpyxl` (including in-process evaluation of common formulas without cached values) and **GAMS Connect** agents (`CSVReader`/`Writer`, `GDXReader`/`Writer`, `GAMSReader`/`Writer`, `PandasExcelReader`/`Writer`, `ExcelWriter`, `RawExcelReader`/`Writer`*, `Projection`, `Filter`, `LabelManipulator`, `PythonCode`) |
| **Asynchronous Solves** | `solveLink` 3/4/6/7, `handleCollect`, `readyCollect`, `handleStatus`, `handleDelete`, `handleSubmit`, `execute_loadhandle`, and `threadsAsync` |
| **Python API (`OpenGAMSPy`)** | `Container`, `Set`, `Parameter`, `Variable`, `Equation`, `Model`, `Sum` with operator overloading, `MCP` `matches`, domain checks, and `.to_gams()` export |
| **Web Studio & MIRO** | Built-in local IDE (`opengams studio`) with model library, `.lst` viewer, primal/dual tables, charts, and scenario runner |

\* `RawExcelWriter`, `Projection.asParameter`, and `LabelManipulator.prefix`/`suffix` are OpenGAMS extensions.

## Quickstart

Requires **Python 3.10+**.

### Install

```bash
# Core engine (zero external dependencies)
pip install opengams

# Optional extras
pip install "opengams[solvers]"   # HiGHS (highspy) and SciPy
pip install "opengams[scip]"      # SCIP global LP/MIP/QCP/NLP/MINLP solver (pyscipopt)
pip install "opengams[clarabel]"  # Clarabel conic LP/RMIP/convex QCP solver (clarabel + scipy)
pip install "opengams[ipopt]"     # IPOPT (bundled opengams-ipopt wheel + numpy; see docs/GETTING_STARTED.md)
pip install "opengams[excel]"     # Built-in gdxxrw and Excel Connect agents (openpyxl)
pip install "opengams[manage]"    # MANAGE-WB workflow stack (solvers + ipopt + excel)
pip install "opengams[all]"       # All optional solver and Excel extras (solvers + scip + clarabel + ipopt + excel)
```

To install from source:

```bash
pip install -e .                  # or: pip install -e ".[manage]" / ".[dev]"
```

### CLI

```bash
# Browse and run built-in Model Library examples (LP, MIP, NLP)
opengams library list
opengams library run trnsport

# Run a .gms file, save a .lst listing and OGDX JSON output (a .gdx name writes binary GDX)
opengams library show trnsport > trnsport.gms
opengams run trnsport.gms --lst trnsport.lst --ogdx trnsport.ogdx.json

# Suppress stdout listing for scripting (still writes --lst/--ogdx and errors on stderr)
opengams run trnsport.gms -q --ogdx trnsport.ogdx.json

# Override a parameter for sensitivity runs
opengams run trnsport.gms --param f=120

# Export linear/MIP models to CPLEX LP or MPS format
opengams library show knapsack > knapsack.gms
opengams export knapsack.gms --format lp
opengams export knapsack.gms --format mps

# Check syntax and instantiation without solving
opengams library show portfolio > portfolio.gms
opengams check portfolio.gms

# List built-in and detected external solvers
opengams solvers

# Print the installed OpenGAMS version
opengams --version
```

You can also invoke the CLI via `python3 -m opengams ...`.

### Python API (`OpenGAMSPy`)

```python
from opengams import Container, Set, Parameter, Variable, Equation, Model, Sum

m = Container()
i = Set(m, "i", records=["seattle", "san-diego"])
j = Set(m, "j", records=["new-york", "chicago", "topeka"])

a = Parameter(m, "a", [i], records={"seattle": 350, "san-diego": 600})
b = Parameter(m, "b", [j], records={"new-york": 325, "chicago": 300, "topeka": 275})
c = Parameter(m, "c", [i, j], records={
    ("seattle", "new-york"): 0.225, ("seattle", "chicago"): 0.153, ("seattle", "topeka"): 0.162,
    ("san-diego", "new-york"): 0.225, ("san-diego", "chicago"): 0.162, ("san-diego", "topeka"): 0.126,
})

x = Variable(m, "x", type="positive", domain=[i, j])
z = Variable(m, "z", type="free")

cost = Equation(m, "cost")
cost.define(lambda: z == Sum(max(c[ii, jj], 0.12) * x[ii, jj] for ii in i for jj in j))

supply = Equation(m, "supply", [i])
supply.define(lambda ii: Sum(x[ii, jj] for jj in j) <= a[ii])

demand = Equation(m, "demand", [j])
demand.define(lambda jj: Sum(x[ii, jj] for ii in i) >= b[jj])

transport = Model(m, "transport", problem="LP", sense="MIN", objective=z)
res = transport.solve()
print(f"Status: {res.model_status.name}, Objective: {res.objective_value:.4f}")
c["seattle", "chicago"] = 0.10  # The price falls below the floor of 0.12
print(f"New cost: {transport.solve().objective_value:.4f}")
print(transport.to_gams())
```

Each solve repeats the calculation inside the function, so the second solve uses the price floor of 0.12. A fixed equation keeps its original numbers and reports changes to the prices and sets it can track. See [changing prices and sets between solves](docs/GETTING_STARTED.md#changing-prices-and-sets-between-solves).

### Web Studio & Turnkey MANAGE-WB Runner

```bash
# Check environment readiness (Python, IPOPT, Excel, solvers, smoke tests)
opengams doctor --manage

# Launch OpenGAMS Studio & MIRO at http://127.0.0.1:8765 (strictly sandboxed)
opengams studio

# Or set up, run, and inspect a pinned MANAGE-WB project end-to-end
opengams manage setup ./my-project
# The first run asks you to approve the model's shell commands ($call, execute).
# In scripts and CI nobody can answer: review ./my-project/model, then add --trust-model.
opengams manage run ./my-project --country GHA --to 2050 --scenarios none,numtest
opengams manage ui ./my-project
```

*(OpenGAMS is an independent MIT-licensed project and is not affiliated with or endorsed by GAMS Development Corp. or the World Bank.)*

## Security & Correctness Guarantees

### Execution Safety
- **`--allow-exec` is opt-in.** By default, `run`, `check`, and `export` refuse `$call`, `execute`, `put_utility 'exec'/'shell'`, and embedded Python/Connect code.
- **Studio is always sandboxed.** `opengams studio` binds to loopback (`127.0.0.1`) by default, requires per-session `X-OpenGAMS-Token` CSRF headers with strict `Host`/`Origin`/`Content-Type` validation, sets `allow_file_io=False`, and permanently disables `allow_exec`.
- See [SECURITY.md](https://github.com/star-boy-95/opengams/blob/main/SECURITY.md) for the full threat model and guidance on running untrusted models.

### Mathematical Verification
- **Exact rational LP & `bnb` proofs (`opengams/solvers/duality.py`).** For every `LP`/`RMIP` (regardless of backend) and every node of built-in `bnb`, claims of `OPTIMAL`, `INFEASIBLE`, and `UNBOUNDED` must be proven in rational arithmetic — catching near-singular unbounded slopes such as `1000*x - 1000.0000000001*y` that floating-point tolerances treat as zero. Unproven results return `7 Intermediate Nonoptimal` instead of a false status.
- **Checked external MIP (`highs`, `scipy`, `scip`, `glpk`).** Because external MIP solvers do not export search trees, their claims are checked against bounds, LP relaxations, and (for small models) a bounded `bnb` check. Tight `optCa`/`optCr` tolerances below defaults that remain unproven are reported as `8 Integer Solution` rather than `1 Optimal`. See [LP and MIP results](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md#lp-and-mip-results) for exact conditions.
- **MINLP/MIQCP box relaxations (`opengams/solvers/relaxation.py`).** `minlp` reports `1 Optimal` or `10 Integer Infeasible` only when linear bounds of the equations as written (combined in rational arithmetic) prove it; nonconvex models without a proof return `8 Integer Solution` with their gap. `bonmin` results are verified the same way and always reported as `8 Integer Solution`.
- **Outward-rounded interval verification (`opengams/lang/precise.py`).** `MCP` and `CNS` solutions and constant/huge-coefficient rows across all model types are checked on the equations as written in interval arithmetic with up to 128 digits, preventing huge constants or floating-point cancellation from hiding violations.

## Real-World Proof Points

- **World Bank MANAGE-WB (end-to-end without GAMS).** Runs Ghana's GTAP 9 dataset through `gtapSamV6.gms` (SAM balancing QCP: 922 eqs × 2,512 vars), `SAMest.gms` (Macro SAM estimation), `run_sens.gms` (Latin hypercube sensitivity draws without `lhs.exe`), and the 36-year baseline `run.gms` (2015–2050, 9,452 eqs & vars/year) in under 3 minutes — matching the GAMS 55.2 + IPOPT reference within `< 1e-4` on `rgdpmp`/`gdpmp`/`er` and `< 1e-3` on sector output `xp` (see [ROADMAP.md](https://github.com/star-boy-95/opengams/blob/main/docs/ROADMAP.md#m5-results-december-2026)).
- **Public GAMS corpus sweep & multi-solver verification.** Tested across **304 programs from 47 permissively licensed repositories** at pinned commits using [`scripts/corpus_sweep.py`](https://github.com/star-boy-95/opengams/blob/main/scripts/corpus_sweep.py) (raising accepted programs from 100 to about 155 under a 5-second zero-dependency limit and eliminating all `MINLP`/`MIQCP` unsupported-type errors in `v0.4.0`), plus automated **34/34** cross-solver verification on the 7 built-in models across the 9 applicable CI backends (`simplex`, `bnb`, `auglag`, `highs`, `scipy`, `glpk`, `scip`, `clarabel`, `ipopt`; `mcp` and `minlp` also available) agreeing within `Δ ≤ 2.04e-7`. See [docs/CORPUS_SWEEP.md](https://github.com/star-boy-95/opengams/blob/main/docs/CORPUS_SWEEP.md).

## Documentation

- [Getting Started](https://github.com/star-boy-95/opengams/blob/main/docs/GETTING_STARTED.md) — installation modes, CLI flags, Python API, GDX/Excel/Connect, and solver selection
- [Turnkey MANAGE-WB Guide](https://github.com/star-boy-95/opengams/blob/main/docs/MANAGE_GUIDE.md) — one-page guide for `opengams doctor`, `opengams manage {setup,run,sam-template,sam-check,ui}`, automated checks, and custom country SAMs
- [Worked Tutorials](https://github.com/star-boy-95/opengams/blob/main/docs/tutorials/README.md) — zero-dependency end-to-end guides for `.gms` scenarios, `OpenGAMSPy`, binary GDX/OGDX/Connect ETL, and MCP equilibrium models
- [Architecture](https://github.com/star-boy-95/opengams/blob/main/docs/ARCHITECTURE.md) — system pipeline diagram, module layout, verification gates, and security boundaries
- [Feature Support Matrix](https://github.com/star-boy-95/opengams/blob/main/docs/FEATURE_SUPPORT.md) — full directive, statement, function, solver, option, and Connect reference
- [Corpus Sweep](https://github.com/star-boy-95/opengams/blob/main/docs/CORPUS_SWEEP.md) — 304-program public GAMS benchmark, multi-solver comparison, and gap analysis
- [Roadmap](https://github.com/star-boy-95/opengams/blob/main/docs/ROADMAP.md) — completed milestones (`v0.2.0`–`v0.4.0`) and MANAGE-WB verification results
- [Changelog](https://github.com/star-boy-95/opengams/blob/main/CHANGELOG.md) — detailed release history
- [Contributing](https://github.com/star-boy-95/opengams/blob/main/CONTRIBUTING.md) · [Code of Conduct](https://github.com/star-boy-95/opengams/blob/main/CODE_OF_CONDUCT.md) · [Security Policy](https://github.com/star-boy-95/opengams/blob/main/SECURITY.md)

## License

MIT License — see [LICENSE](https://github.com/star-boy-95/opengams/blob/main/LICENSE). Third-party format attribution (GAMS-dev/gdx for `opengams/gdx/binary.py`) is listed in [THIRD_PARTY_LICENSES](https://github.com/star-boy-95/opengams/blob/main/THIRD_PARTY_LICENSES).
