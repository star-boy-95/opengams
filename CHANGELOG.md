# Changelog

All notable changes to **OpenGAMS** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-23

### Fixed

- **Simplex equilibration & ratio test (`opengams/solvers/simplex.py`)**: Replaced geometric-mean column scaling with non-compounding infinity-norm Ruiz equilibration preferring multi-variable rows, and added a fallback ratio test down to `1e-13 * row_norm` when no pivot exceeds `1e-11` so mixed-scale LPs (e.g., `1e4*x + 1e-4*y <= 1e4` and `x + 1e-11*y <= 1` alongside `1e-11*x + y >= 1`) never return false `OPTIMAL` or `UNBOUNDED`.
- **NLP certification & symbolic unboundedness proof (`opengams/solvers/nlp.py`)**: Scaled KKT stationarity tolerance by objective gradient norm (rather than `|obj_val|`), added inequality complementary slackness checks in both the outer AL loop and final KKT gate, added an offset-invariant monotone multiplicative-step check to catch flat-tail premature stops (`max 1e6 + log(x)` s.t. `x <= 1e12`, `max sqrt(x) - 1e-6*x`) without demoting nonconvex local minima, and replaced numerical ray probing with an iterative symbolic asymptotic leading-term prover (`_asymptotic_leading_term`) so `UNBOUNDED` is certified only when a feasible infinite ray is mathematically proven (preventing false `UNBOUNDED` on bounded objectives like `x - exp(x/1e18)` or `power(log(2+x),5)/(1+power(log(2+x)/1000,5))`).
- **MIP zero-gap certification (`opengams/solvers/mip.py`)**: Removed hardcoded `OPT_PROOF_TOL` in both incumbent pruning and rounding-verification branching when `optca = optcr = 0` so tiny-objective improving branches (`1e10 + 1e-5*y` and `1e-10*y` s.t. `y <= 1e7*x`) are never pruned prematurely.
- **External solvers & Ruiz scaling (`opengams/solvers/external.py`, `opengams/solvers/registry.py`)**: Added 4-sweep continuous-column-first Ruiz equilibration and exact free-objective constant-offset shifting (`_compute_obj_shift`) to `HiGHSSolver` and `SciPySolver`, applied `_clean_zero` in scaled space before unscaling (preserving tiny valid primal values like `x = 1e-13`), aligned HiGHS `small_matrix_value` with its `1e-12` lower bound, and restored balanced auto-routing thresholds.
- **Feasibility verification, API domains, OGDX & CI (`opengams/ir.py`, `opengams/api.py`, `opengams/gdx/ogdx.py`)**: Restricted `verify_primal_feasibility` row tolerances strictly to variables appearing in each row, enforced declared-domain key validation in `OpenGAMSPy` `Equation.__setitem__`, wrapped non-numeric OGDX values in `OpenGAMSError`, and added live `glpsol` (GLPK) coverage alongside `highspy` and `scipy` in CI.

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

[Unreleased]: https://github.com/star-boy-95/opengams/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/star-boy-95/opengams/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/star-boy-95/opengams/releases/tag/v0.1.0
