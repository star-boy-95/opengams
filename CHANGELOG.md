# Changelog

All notable changes to **OpenGAMS** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Scaled NLP KKT stationarity tolerance by objective gradient norm (rather than `|obj_val|`), added inequality complementary slackness verification in both outer AL loop and final KKT certification, added escalating ray probes (up to `1e60`) and gradient-based saddle escape, and detected sublinear unbounded rays (`max log(x)`).
- Restricted `verify_primal_feasibility` row tolerances strictly to variables appearing in each row (preventing unrelated large variables or zeroed Big-M columns from masking violations).
- Upgraded Simplex Ruiz column equilibration to geometric-mean scaling and skipped redundant `y >= -c` rows; removed offset-scaled MIP proof slack when `optca = optcr = 0`; fixed HiGHS `small_matrix_value` lower bound (`1e-12`) and MIP high-precision routing; wrapped non-numeric OGDX values in `OpenGAMSError`.
- Added 4-sweep Ruiz row and continuous-column equilibration to `SciPySolver` and `HiGHSSolver` so explicit `--solver scipy` and `--solver highs` runs solve extreme mixed-scale models accurately.
- Enforced declared-domain key validation in `OpenGAMSPy` `Equation.__setitem__`.
- Added live `glpsol` (GLPK) coverage alongside `highspy` and `scipy` in GitHub Actions CI.

## [0.1.0] - 2026-12-23

### Added

- **GAMS Algebraic Modeling Language (`opengams.lang`)**:
  - Preprocessor supporting `$title`, `$stitle`, `$ontext`/`$offtext`, `$set`/`$setglobal`/`$setlocal`, `%macro%` expansion, `$eolcom`, `$include` (with call-stack cycle detection and optional sandboxing), and strict allowlist rejection of unsupported directives.
  - Recursive-descent parser for `.gms` models supporting `Sets`, `Alias`, `Scalars`, `Parameters`, column-aligned tab-aware `Table` blocks, `Free`/`Positive`/`NonNegative`/`Negative`/`Binary`/`Integer` variables (including inline `/ lo, up, fx, l, m /` blocks), `Equations` (`=e=`, `=l=`, `=g=`, `=n=`), `Model` declarations (including `/ all - eq /` exclusions and multi-model lists), `Solve`, `Display`, `Option` (including `clear`/`kill` and display formatting), `Loop`, `If`/`ElseIf`/`Else`, `While`, `For`, `Abort`, and `execute_load`/`execute_unload`.
  - Algebraic instantiator with strict arity, domain, and controlled-index validation, parallel RHS-first indexed assignments, multi-dimensional set binding, lead/lag indexing (`t-1`, `t++1`, dynamic lags), dollar conditionals, `eps` truthiness, and GAMS half-away-from-zero `round()`.
  - Iterative reverse-mode Automatic Differentiation (`opengams.lang.ad`) with exact domain validation, structural objective separability analysis, and iterative `.to_gams_str()` serialization.
- **Built-in Zero-Dependency Solvers & External Adapters (`opengams.solvers`)**:
  - Pure-Python Two-Phase Simplex LP solver (`simplex`) with 4-sweep Ruiz row/column equilibration, Bland anti-cycling, shadow-matrix dual extraction, `reslim` enforcement, and primal/dual verification.
  - Pure-Python Branch-and-Bound MIP solver (`bnb`) with upfront discrete bound tightening, fixed-LP subproblem verification against Big-M leakage, interrupted-node preservation, feasibility-MIP check on unbounded relaxations, and true optimality-gap/incumbent status reporting.
  - Pure-Python PHR Augmented Lagrangian + Projected L-BFGS NLP/QCP/DNLP solver (`auglag`) with symbolic objective elimination, exact equality/inequality dual signs, singular-start recovery, diagonal saddle escape, unboundedness detection, and unscaled KKT stationarity certification.
  - External solver adapters (`highs`, `scipy`, `glpk`) with pre-solve discrete tightening, row equilibration, gap/timeout status mapping, and standard CPLEX `.lp` and `.mps` (with `OBJSENSE` and fixed binaries) exporters.
  - Centralized pre-solve validation (`validate_problem`) and post-solve feasibility verification gate (`verify_primal_feasibility`) in the solver registry.
- **Python Modeling API (`opengams.api`)**:
  - GAMSPy-inspired `Container`, `Set`, `Parameter`, `Variable`, `Equation`, `Model`, and `Sum` with full operator overloading, model-scoped variable projection, domain validation, chained-comparison rejection, and full-precision `.to_gams()` export.
- **Reporting, OGDX Data Exchange & Built-in Model Library**:
  - Classic GAMS `.lst` listing generator (`opengams.reporting.listing`) and JSON serializer.
  - Open GAMS Data Exchange (`opengams.gdx.ogdx`) JSON/CSV reader & writer preserving `eps`, variable bounds, and equations with domain checks.
  - Seven built-in models (`trnsport`, `diet`, `production`, `knapsack`, `facility`, `portfolio`, `cobb_douglas`).
- **CLI & OpenGAMS Studio + MIRO Web IDE (`opengams.cli`, `opengams.studio`)**:
  - CLI subcommands: `run`, `check`, `export`, `solvers`, `library`, and `studio`.
  - Zero-dependency local Studio & MIRO web IDE with per-session CSRF token (`X-OpenGAMS-Token`), `Host`/`Origin`/`Content-Type` validation, loopback-only default (`--allow-remote` + `--allowed-host`), disabled file I/O sandboxing, HTML attribute escaping, and interactive scenario comparison.

[Unreleased]: https://github.com/star-boy-95/opengams/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/star-boy-95/opengams/releases/tag/v0.1.0
