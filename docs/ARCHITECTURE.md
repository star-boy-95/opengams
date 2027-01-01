# OpenGAMS Architecture

This page is for developers. It describes how OpenGAMS is built: its Rust default engine, Python wrapper and reference fallback, solver-independent IR, automatic differentiation engine, verification gates, data exchange layers, and security boundaries.

## Rust Engine (Default since 0.8.0)

Since `v0.8.0`, OpenGAMS executes GAMS programs in its Rust engine by default (`packages/opengams-fast`), falling back to the Python engine (`opengams/`) only for unsupported features or platforms without a prebuilt wheel:

```text
crates/
├── opengams-engine/     # Portable Rust GAMS frontend, sparse runtime, AD tape, verification & built-in solvers
│   └── src/
│       ├── proof/       # Exact rational LP/MIP/QCP proofs, directed MPFR feasibility & uncertainty bounds
│       ├── nonlinear/   # Local optimality, sparse inertia/curvature (local/), Newton/CNS, exact.rs, drifted.rs
│       ├── auglag/      # Built-in pure-Rust augmented-Lagrangian NLP solver, units & objective scaling
│       └── mcp/         # Semismooth Newton MCP solver, Markowitz sparse LU & complementarity certificates
├── opengams-native/     # Native C bridges (HiGHS, IPOPT, Clarabel, optional vector math, MPFR)
└── STATUS.md            # Rust engine developer handoff, build flags & design invariants
packages/
└── opengams-fast/       # PyO3 / maturin Python bindings shipping the Rust engine wheel
```

See [RUST_ENGINE.md](RUST_ENGINE.md) for user-facing behavior and limits, [crates/STATUS.md](../crates/STATUS.md) for build/parity commands and internal invariants, and [NLP_CERTIFICATION_PLAN.md](NLP_CERTIFICATION_PLAN.md) for the `0.8.1`+ independent NLP certification and refactoring plan.

## High-Level Pipeline (Python Wrapper & Reference Engine)

```mermaid
flowchart TD
    SRC["GAMS Source (.gms)"] --> PREP["Preprocessor (preprocessor.py / ctexpr.py / symbols.py)"]
    PREP --> LEX["Lexer & Parser (lexer.py / parser.py / ast_nodes.py)"]
    LEX --> RT["Sparse Runtime & Evaluator (runtime.py / evaluator.py / storage.py / arith.py)"]
    API["Python API (api.py)"] --> IR["Solver-Independent IR (ir.py)"]
    RT --> IR
    RT --> AD["AD & Sparse Tape (ad.py / nlsystem.py)"]
    API --> AD
    AD --> IR
    IR --> REG["Solver Registry (registry.py)"]
    REG --> BUILTIN["Built-in Solvers (simplex / mip / nlp / mcp / minlp)"]
    REG --> EXT["External Adapters (external / scip / clarabel / ipopt / bonmin)"]
    BUILTIN --> VER["Exact Verification (precise.py / duality.py / relaxation.py)"]
    EXT --> VER
    VER --> RES["SolveResult & Model Attributes"]
    RES --> RT
    RES --> OUT["Outputs: .lst (listing.py) / .lp & .mps / CLI (cli.py) / Studio (server.py)"]
    GDX["Data Exchange: GDX v7 / OGDX / gdxxrw / Connect (opengams/gdx/*)"] <--> PREP
    GDX <--> RT
    RT <--> GRID["Async Solve Grid (grid.py)"]
    GRID <--> REG
```

## Package Layout

```text
opengams/
├── __init__.py          # Public API exports and run_gams() helper
├── __main__.py          # Module entrypoint for python3 -m opengams
├── _version.py          # Single source of truth for __version__
├── api.py               # OpenGAMSPy: Container, Set, Parameter, Variable, Equation, Model, Sum
├── cli.py               # CLI entrypoint (run, check, export, solvers, doctor, manage, library, studio)
├── doctor.py            # Environment readiness diagnostics & zero-mutation preflight_check()
├── errors.py            # OpenGAMSError hierarchy
├── ir.py                # OptimizationProblem, SolveResult, status enums, validation & checks
├── lang/
│   ├── preprocessor.py  # $ directives, macros, includes, conditionals, source map
│   ├── ctexpr.py        # Compile-time numeric expressions ($eval*, $ife, $ifthene)
│   ├── symbols.py       # Compile-time symbol scanner (defined/declared/$load)
│   ├── lexer.py         # Tokenizer with exact source positions
│   ├── parser.py        # Recursive-descent parser (incl. column-aligned Table & /data/)
│   ├── ast_nodes.py     # Typed AST definitions
│   ├── arith.py         # Exact extended-range arithmetic (EPS, NA, UNDF, +/-INF)
│   ├── storage.py       # Sparse symbol storage with hash indexes on key positions
│   ├── evaluator.py     # Compiled statement/equation closures and sparse joins
│   ├── context.py       # ExecutionContext and solve records, filled by both engines
│   ├── session.py       # Runtime: settings and context; loads the selected engine for a program
│   ├── loading.py       # Taking symbols into a context, also without the engine
│   ├── runtime.py       # GAMSRuntime: the Python engine, statement execution
│   ├── ad.py            # Affine expressions and iterative reverse-mode AD DAG
│   ├── precise.py       # Outward-rounded interval arithmetic (up to 128 digits)
│   ├── external.py      # $call/execute dispatch (gdxxrw, lhs.exe, nested gams, shell)
│   ├── dimensions.py    # Index positions of symbols declared without a domain
│   ├── embedded.py      # Opt-in embedded Python bridge (gams.get/set/db/ws)
│   ├── lhs.py           # Pure-Python Latin hypercube sampler (replaces lhs.exe)
│   ├── grid.py          # solveLink 3/4/6/7 thread pool and handle functions
│   └── put.py           # File/Put formatting and cursor control
├── solvers/
│   ├── base.py          # SolverBackend interface
│   ├── registry.py      # Auto-selection, fallback routing, verification gates
│   ├── simplex.py       # Pure-Python Two-Phase Simplex (LP, RMIP)
│   ├── mip.py           # Pure-Python Branch-and-Bound (MIP)
│   ├── nlp.py           # Pure-Python PHR Augmented Lagrangian + Projected L-BFGS
│   ├── minlp.py         # Branch-and-Bound MINLP/MIQCP with relaxation proofs
│   ├── mcp.py           # Pure-Python semismooth Newton solver (MCP, CNS)
│   ├── nlsystem.py      # Compiled sparse Jacobian & Lagrangian Hessian tape (numpy)
│   ├── _ipopt_capi.py   # Pure-Python ctypes IpStdCInterface loader (bundled/system libipopt)
│   ├── ipopt.py         # Optional IPOPT adapter (ctypes C-API + cyipopt fallback)
│   ├── scip.py          # Optional PySCIPOpt adapter (LP, MIP, QCP, NLP, MIQCP, MINLP)
│   ├── clarabel.py      # Optional Clarabel conic adapter (LP, RMIP, convex QCP + exact dual gate)
│   ├── bonmin.py        # Optional Bonmin executable adapter (.nl / .sol)
│   ├── external.py      # HiGHS, SciPy, GLPK adapters + CPLEX .lp / .mps exporters
│   ├── duality.py       # Exact rational arithmetic verification for LP & MIP claims
│   └── relaxation.py    # Linear box relaxations in rational arithmetic for MINLP proofs
├── gdx/
│   ├── model.py         # Shared symbol/record representation across I/O modules
│   ├── context.py       # Runtime ExecutionContext <-> GDX/OGDX marshaling
│   ├── binary.py        # Pure-Python binary GDX v7 reader & writer
│   ├── ogdx.py          # Human-readable OGDX JSON & CSV reader/writer
│   ├── exchange.py      # $load/$unload/execute_load* semantics and domain checks
│   ├── excel.py         # Built-in gdxxrw (openpyxl + basic formula evaluator)
│   ├── connect.py       # GAMS Connect YAML subset & Excel/GAMS agents
│   ├── etl.py           # GAMS Connect CSV, GDX, RawExcel & transform agents
│   └── transfer.py      # gams.transfer subset for embedded Python
├── manage/              # Turnkey MANAGE-WB runner (setup, xml_settings, runner, workers, trust, provenance, checks, reports, custom_sam, web UI)
├── reporting/
│   └── listing.py       # Authentic GAMS-style .lst listing & JSON serializer
├── studio/
│   ├── server.py        # Local HTTP server, CSRF/Host/Origin guards, REST API
│   └── static/          # Single-page Studio & MIRO web IDE
└── models/              # Built-in Model Library (7 .gms files)
```

## Core Subsystems

### 1. Preprocessing & Parsing (`opengams/lang/`)
- **`preprocessor.py`** resolves `$include`/`$batinclude`/`$libinclude`, `$macro` expansion, scoped `%vars%`, tagged `$ifthen.*`/`$endif.*` conditionals, `$onDelim`/`$onEps`, and compile-time `$gdxin`/`$load`/`$unload` actions while recording a `SourceMap` so later lexer, parser, and runtime errors report the original filename, line, and include chain.
- **`ctexpr.py`** evaluates `$eval*`, `$ife`, and `$ifthene` expressions without Python `eval`, raising errors on overflow or invalid names.
- **`symbols.py`** tracks declarations and data statements emitted so far so compile-time predicates (`defined`, `declared`, `card`) match GAMS semantics.
- **`lexer.py` & `parser.py`** produce typed AST nodes (`ast_nodes.py`) including flattened long additive chains to prevent `RecursionError` on models with thousands of terms per equation.

### 2. Sparse Runtime & Exact Extended-Range Arithmetic
- **`storage.py`** stores multi-dimensional symbols sparsely with secondary hash indexes on key positions.
- **`evaluator.py`** compiles statements and equations into closures so `$` conditions, set filters, and zero factors drive hash joins instead of Cartesian products.
- **`arith.py`** implements GAMS extended-range arithmetic for `EPS`, `NA`, `UNDF`, `+INF`, and `-INF` (for instance, `$EPS` is true, sums of only `EPS` remain `EPS`, and division by `EPS` raises an error).
- **`grid.py`** snapshots generated models for `solveLink` 3/4/6/7 so background solves never mutate program state until `handleCollect` or `execute_loadhandle` is called.

### 3. Intermediate Representation & Automatic Differentiation
- **`ir.py`** defines `OptimizationProblem` (variables, bounds, linear coefficients, nonlinear expression graphs, MCP matches, options) along with `SolveResult`, `SolveStatus`, and `ModelStatus`.
- **`ad.py`** represents affine and nonlinear DAG expressions with iterative reverse-mode automatic differentiation for exact first and second derivatives.
- **`nlsystem.py`** flattens nonlinear expression graphs once per solve into a compact opcode tape grouped by depth and opcode, evaluating values, exact sparse Jacobians, and exact sparse Lagrangian Hessians via NumPy arrays for `ipopt`.

### 4. Solvers & Registry (`opengams/solvers/`)
- **`registry.py`** validates problems (`validate_problem`), evaluates constant-only rows (`check_constant_rows`), routes commercial solver aliases with logged notices, selects the default backend based on problem type and size, handles auto-mode fallback on ambiguous external results, and enforces post-solve verification gates before returning status codes.
- **Built-in backends** require zero external packages: `simplex`, `bnb` (`mip.py`), `auglag` (`nlp.py`), `minlp`, and `mcp`.
- **Optional external backends**: `highs`, `scipy`, `glpk` (`external.py`), `scip`, `clarabel`, `ipopt`, and `bonmin`.

### 5. Exact Verification Pipeline
OpenGAMS avoids trusting floating-point solver status codes blindly:
- **`duality.py`** checks every `LP`/`RMIP` result (from any backend) and every `bnb` node in exact rational arithmetic: `OPTIMAL` requires verified dual multipliers with no improving slope toward infinite bounds; `INFEASIBLE` requires proving multipliers; `UNBOUNDED` requires an exact feasible point and improving ray. Small disputed LPs (≤ 250 rows & columns) can be settled by a rational simplex method. For external MIP solvers (`highs`, `scipy`, `scip`, `glpk`) that emit no search tree, results are cross-checked against bounds, LP relaxations, and bounded `bnb` checks as documented in [FEATURE_SUPPORT.md](FEATURE_SUPPORT.md#lp-and-mip-results).
- **`relaxation.py`** derives linear bounds over variable boxes from equations as written with exact rational constants so `minlp` only claims `OPTIMAL` or `INTEGER_INFEASIBLE` when proven globally over the integer variables. `bonmin` results are verified the same way and always reported as `8 Integer Solution`.
- **`precise.py`** performs outward-rounded interval arithmetic (up to 128 digits) to detect lost constants, huge-coefficient violations, and cancellation in `MCP`/`CNS` residual verification and `misjudged_rows()` checks across all model types.

### 6. Data Exchange (`opengams/gdx/`)
- **`binary.py`** implements binary GDX v7 directly in Python (derived from the MIT-licensed GAMS-dev/gdx format specification; see [THIRD_PARTY_LICENSES](../THIRD_PARTY_LICENSES)).
- **`exchange.py`**, **`context.py`**, and **`model.py`** provide transactional loading/unloading and domain validation shared by `$load*`, `execute_load*`, `ogdx.py`, `excel.py`, `connect.py`, `etl.py`, and `transfer.py`.

## Security Boundaries

| Boundary | Default | Enforcement |
| --- | --- | --- |
| External commands & embedded code (`allow_exec`) | `False` | `$call`, `execute`, `put_utility 'exec'/'shell'`, and embedded Python/Connect raise errors unless `--allow-exec` is passed. Always `False` in Studio. |
| Filesystem access (`allow_file_io`) | `True` in CLI, `False` in Studio | Studio blocks `$include`, `$onecho`, `$if exist`, GDX I/O, and `%sysenv.*%`. |
| Studio HTTP server | Loopback only | Binds `127.0.0.1` by default; enforces `Host`, `Origin`, `Content-Type`, and per-session `X-OpenGAMS-Token` CSRF checks. |
| External `Connect` filter rules | Expression-only | `Filter` rules are parsed safely as numeric/comparison expressions, never executed via `eval`. |
