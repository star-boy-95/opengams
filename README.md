# OpenGAMS

**OpenGAMS** is an MIT-licensed, zero-dependency, open-source implementation of the **General Algebraic Modeling System (GAMS)** ecosystem — combining a `.gms` algebraic modeling language compiler, built-in LP/MIP/NLP solvers with exact automatic differentiation, external open-source solver adapters, a GAMSPy-style Python API (`opengams.api`), an open data interchange format (`OGDX`), a classic Model Library, and an interactive **Studio & MIRO** web IDE.

## Ecosystem Comparison with GAMS

| GAMS Commercial Product | OpenGAMS Open-Source Equivalent |
| --- | --- |
| **GAMS Language (`.gms`)** | Full recursive-descent parser & algebraic instantiator (`opengams.lang`) supporting Sets, Aliases, Scalars, Parameters, Tables, Variables, Equations, `$` conditionals, `sum`/`prod`/`smin`/`smax`, lead/lag (`t-1`, `t++1`), `ord`/`card`/`sameas`, `Loop`, `If`, `Display`, and a full `$` preprocessor (includes, macros, scoped variables, tagged conditionals). |
| **GAMS Solvers** | Solver-independent IR with **built-in zero-dependency solvers**: Two-Phase Simplex (`simplex`, exact primals & duals), Branch-and-Bound (`bnb`), PHR Augmented Lagrangian + Projected L-BFGS (`auglag`, exact reverse-mode AD), a branch and bound for MINLP and MIQCP that only calls proven results optimal (`minlp`), and a semismooth Newton method for complementarity problems (`mcp`) — plus auto-detected external adapters for **HiGHS**, **SciPy**, **GLPK**, and **IPOPT** (NLP/QCP/DNLP/MCP/CNS with exact sparse Jacobian and Hessian), and standard `.lp` / `.mps` export. |
| **GAMSPy** | Native Python modeling API (`Container`, `Set`, `Parameter`, `Variable`, `Equation`, `Model`, `Sum`) with operator overloading and `.to_gams()` export. |
| **GAMS Studio + MIRO** | Built-in zero-dependency local web IDE (`opengams studio`) with model library, live `.lst` viewer, primal/dual solution tables, charts, and auto-generated MIRO scenario runner. |
| **GDX (Binary)** | Pure-Python reader and writer for binary **GDX** version 7, and **OGDX**, open, human-readable JSON & CSV (`$load`, `execute_load`, `execute_unload`, `save_ogdx`, `load_ogdx`). |
| **GDXXRW** | Built-in replacement for `$call gdxxrw` and `execute 'gdxxrw ...'` (`pip install opengams[excel]`, needs `--allow-exec`). |
| **Embedded Code** | `$onEmbeddedCode Python:` and `embeddedCode Python:` with `gams.get`, `gams.set` and `gams.db`, parts of `gams.transfer`, and GAMS Connect for CSV, GDX, Excel and transformations (needs `--allow-exec`). |
| **GAMS Listing (`.lst`)** | Authentic `.lst` report generator with equation listing, model statistics, solve summary, equation/variable levels & marginals, and formatted `Display` tables. |

## Quickstart (Zero External Dependencies)

Requires only **Python 3.10+**.

```bash
# Run the classic Dantzig Transportation Problem from the built-in Model Library
python3 -m opengams library run trnsport

# List all built-in models (LP, MIP, NLP)
python3 -m opengams library list

# Run any .gms file, write a .lst listing and OGDX JSON output
python3 -m opengams run opengams/models/trnsport.gms --lst trnsport.lst --ogdx trnsport.ogdx.json

# Override a parameter from the CLI (MIRO-style sensitivity run)
python3 -m opengams run opengams/models/trnsport.gms --param f=120

# Export any linear/MIP model to CPLEX LP or MPS format
python3 -m opengams export opengams/models/knapsack.gms --format lp
python3 -m opengams export opengams/models/knapsack.gms --format mps

# List built-in and detected external solvers
python3 -m opengams solvers

# Launch OpenGAMS Studio & MIRO Web IDE at http://127.0.0.1:8765
python3 -m opengams studio
```

Optional high-performance external solvers (auto-detected automatically when installed):

```bash
pip install highspy scipy
pip install "opengams[ipopt]"   # large NLP/QCP/DNLP/MCP/CNS models; needs the system IPOPT library (e.g. coinor-libipopt-dev >= 3.12)
```

## Python Modeling API (`OpenGAMSPy`)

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
cost.define(z == Sum(c[ii, jj] * x[ii, jj] for ii in i for jj in j))

supply = Equation(m, "supply", [i])
for ii in i:
    supply[ii] = Sum(x[ii, jj] for jj in j) <= a[ii]

demand = Equation(m, "demand", [j])
for jj in j:
    demand[jj] = Sum(x[ii, jj] for ii in i) >= b[jj]

transport = Model(m, "transport", problem="LP", sense="MIN", objective=z)
res = transport.solve()
print(f"Status: {res.model_status.name}, Objective: {res.objective_value:.4f}")
print(transport.to_gams())  # Export directly to .gms syntax!
```

## Architecture

```
opengams/
├── lang/
│   ├── preprocessor.py  # Dollar directives, macros, includes, conditionals, source map
│   ├── lexer.py         # Tokenizer
│   ├── parser.py        # Recursive-descent GAMS parser (incl. column-aligned Table & /data/)
│   ├── ast_nodes.py     # Typed AST definitions
│   ├── lhs.py           # Latin hypercube sampling (replaces lhs.exe)
│   ├── external.py      # $call and execute: gdxxrw, lhs.exe, nested gams runs, shell
│   ├── grid.py          # Asynchronous solves and handle functions
│   ├── ad.py            # Exact Affine expressions + Reverse-mode Automatic Differentiation DAG
│   └── runtime.py       # Symbol table, domain iterator, symbolic instantiator, executor
├── solvers/
│   ├── simplex.py       # Pure-Python Two-Phase Simplex LP solver (exact primals & duals)
│   ├── duality.py       # Proofs in rational arithmetic for what LP & MIP solvers claim
│   ├── mip.py           # Pure-Python Branch-and-Bound MIP solver
│   ├── nlp.py           # Pure-Python PHR Augmented Lagrangian + Projected L-BFGS NLP solver
│   ├── minlp.py         # Branch and bound for MINLP & MIQCP, over IPOPT or the NLP solver above
│   ├── relaxation.py    # Linear bounds of nonlinear equations that prove its results
│   ├── bonmin.py        # Optional adapter for the Bonmin executable
│   ├── mcp.py           # Pure-Python semismooth Newton solver for complementarity problems
│   ├── nlsystem.py      # Compiled sparse Jacobian/Hessian evaluator (numpy)
│   ├── ipopt.py         # Optional IPOPT adapter for NLP, QCP, DNLP, MCP & CNS
│   ├── external.py      # HiGHS, SciPy, GLPK adapters + CPLEX LP & MPS exporters
│   └── registry.py      # Pluggable solver registry & auto-selection
├── reporting/
│   └── listing.py       # GAMS-style .lst report generator & JSON serializer
├── gdx/
│   ├── binary.py        # Binary GDX reader & writer
│   ├── excel.py         # Built-in gdxxrw (Excel, optional openpyxl)
│   ├── connect.py       # GAMS Connect: Excel tables and GAMS, YAML subset
│   ├── etl.py           # GAMS Connect: CSV, GDX, raw Excel, transformations
│   ├── transfer.py      # gams.transfer for embedded Python
│   ├── exchange.py      # Loading and unloading rules ($load, execute_load, ...)
│   └── ogdx.py          # Open GAMS Data Exchange (JSON & CSV)
├── studio/
│   ├── server.py        # Local HTTP server & REST API for Studio + MIRO
│   └── static/index.html# Single-page OpenGAMS Studio & MIRO web IDE
├── models/              # Built-in Model Library (trnsport, diet, production, knapsack, facility, portfolio, cobb_douglas)
├── api.py               # OpenGAMSPy Python modeling API
└── cli.py               # CLI entrypoint (`opengams` / `python3 -m opengams`)
```

## License

MIT License — see [LICENSE](LICENSE).
