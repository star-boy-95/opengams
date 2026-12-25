# OpenGAMS Worked Tutorials

These four end-to-end tutorials build on [Getting Started](../GETTING_STARTED.md) with complete, self-contained models covering `.gms` scenario workflows, the `OpenGAMSPy` Python API, binary GDX v7 / OGDX / GAMS Connect data exchange, and economic Mixed Complementarity Problem (MCP) equilibria.

Every runnable `.gms` and Python snippet across all four tutorials executes with **zero optional dependencies** (`dependencies = []`) using Python 3.10+ and OpenGAMS's built-in solvers (`simplex`, `bnb`, `auglag`, `mcp`) and pure-Python data engines.

---

## Prerequisites

- **Python 3.10+**
- **OpenGAMS core package** (no external solvers, no `pandas`, no `openpyxl`, and no external GAMS binary required):

```bash
pip install -e .
```

Verify your environment:

```bash
opengams --version
opengams solvers
```

---

## Tutorial Index

| # | Tutorial | What You Build | Expected Outputs |
| --- | --- | --- | --- |
| 1 | [Scenario-Driven Multi-Period `.gms` Workflows](01_gms_scenarios.md) | Multi-period transportation LP with dynamic route subsets, `$eval` / `--param` overrides, scenario `Loop`, and `File`/`Put` CSV export; MIP facility opening with RMIP gap check; NLP convex congestion model | Scenario CSV report, verified `OPTIMAL` / `LOCALLY_OPTIMAL` `.lst` listings, and RMIP vs. MIP integrality gap |
| 2 | [Algebraic Modeling in Python (`OpenGAMSPy`)](02_opengamspy.md) | Programmatic LP dispatch network with domain aliasing, primal/dual inspection, and complementary slackness; MIP & Cobb-Douglas NLP; 5-point Python sensitivity sweep; `.gms`, CPLEX `.lp`, and `.mps` export | Optimal primal levels & shadow prices, analytical vs. numerical NLP match, formatted sensitivity table, and verified `.gms` round-trip |
| 3 | [Binary GDX v7, OGDX JSON/CSV, and GAMS Connect ETL](03_gdx_ogdx_connect.md) | Direct binary GDX v7 (`write_gdx`/`GdxFile`) with compression, special values, and acronyms; GAMS `execute_unload`/`execute_load`/`$gdxin`/`$load` round-trip; OGDX JSON & CSV export/load; in-process Connect ETL (`CSVReader`, `Filter`, `Projection`, `GDXWriter`, `GAMSWriter`, `GAMSReader`, `CSVWriter`, `GDXReader`) | Verified binary `.gdx` v7 files, OGDX JSON & CSV artifacts, and end-to-end zero-dependency ETL pipeline in temporary directories |
| 4 | [Economic MCP Equilibrium Models](04_mcp_equilibrium.md) | Spatial price equilibrium with ad-valorem tariff & quota rent (`=n=`/`=g=` pairs); Scarf/Arrow-Debreu general equilibrium with production tax and Walras' law check; `OpenGAMSPy` MCP + `complementarity_failures` & validator diagnostics | Equilibrium prices, flows, quota rents, Walras' law residual `< 1e-6`, zero interval-verified complementarity failures, and diagnostic examples |

---

## Automated Verification

Every runnable `python` and `gams` code block in this directory is executed automatically by [`tests/test_tutorials.py`](../../tests/test_tutorials.py) inside isolated temporary directories:

```bash
python3 -m unittest tests/test_tutorials.py -v
```

---

## Optional External Solvers

All four tutorials run out of the box with OpenGAMS's built-in solvers. When your own models grow larger or need specialized backends, you can install optional external solvers without changing your model code:

- **HiGHS (`highspy`)** — install via `pip install "opengams[solvers]"` for fast LP, RMIP, and MIP solves.
- **IPOPT (`opengams-ipopt` wheel + `numpy`; `cyipopt` + system IPOPT library where no wheel exists)** — install via `pip install "opengams[ipopt]"` for large-scale NLP, QCP, CNS, and MCP models (required for CNS above 500 equations and strongly recommended for large CGE/MCP models).
- **SCIP (`pyscipopt`) and Clarabel (`clarabel`)** — optional open-source solvers in the OpenGAMS ecosystem for larger MIP/MINLP (`scip`) and conic/QP (`clarabel`) workloads where installed.

Regardless of solver backend, OpenGAMS still applies its exact rational and outward-rounded interval verification gates before reporting `1 Optimal` or `16 Solved` (see [Feature Support Matrix](../FEATURE_SUPPORT.md)).
