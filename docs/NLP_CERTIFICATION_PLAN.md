# Post-0.8.0 Nonlinear Certification, Scaling & Presolve Plan

This document specifies the post-`0.8.0` engineering plan for decoupling nonlinear **candidate generation** from **optimality certification** in `crates/opengams-engine` (tracking issue: [#211](https://github.com/star-boy-95/opengams/issues/211), roadmap: [#104](https://github.com/star-boy-95/opengams/issues/104)).

## 1. Why This Work Exists

In `v0.8.0`, `crates/opengams-engine/src/nonlinear/exact.rs` (4,575 lines, including 1,547 lines of tests) and `nonlinear/drifted.rs` (805 lines, including 289 lines of tests) entangle candidate search, active-set heuristics, drift repair, and optimality verdicts. Late `0.8.0` fixes demonstrated how fragile that coupling is: tuning one local heuristic (such as `worthless()` or `held-against-price`) fixed one class of models while regressing others.

OpenGAMS's non-negotiable invariant is **zero silent wrong answers**: `1 Optimal`, `2 Locally Optimal`, and `16 Solved` must never be claimed without independent proof. When proof is unavailable, a conservative status (`7 Intermediate Nonoptimal` when feasibility is verified, `6 Intermediate Infeasible` when feasibility is violated or indeterminate) is always preferred.

## 2. Core Design Principles

1. **The solver proposes; one independent verifier decides.**
   The NLP certifier consumes **only** the original, unreduced problem and the final post-processed candidate `x` (after `results/bounds.rs` and any reconstruction). It never reads solver tolerances, internal scaling vectors, or solver-chosen active sets.
2. **Reuse `v0.8.0`'s proven verification machinery.**
   `v0.8.0` already ships stronger verification primitives than off-the-shelf sparse libraries:
   - **Exact directed primal evaluation:** `proof/feasibility.rs`, `nonlinear/primal.rs`, `tape/enclosure.rs`, and `proof/uncertainty.rs` evaluate rows in 448-bit directed rounding (MPFR on desktop).
   - **Sparse symmetric indefinite inertia & curvature:** `nonlinear/local/inertia.rs` (sparse 1×1 and 2×2 pivoting with eigenvalue sign counts and per-row error bounds) and `nonlinear/local/curvature.rs` (factoring `[H A^T; A -1/W]`, which handles Walrasian redundant rows and weakly active inequalities without a fragile rank cutoff).
   - **Homogeneous prices & isolation:** `nonlinear/level.rs`, `nonlinear/dependent.rs`, and `nonlinear/local/isolated.rs`.
   - **Do not add `faer` sparse Bunch–Kaufman:** in `faer 0.24.4`, sparse Bunch–Kaufman pivots only within supernodes and falls back to unpivoted LDLᵀ on the simplicial path, `LbltInfo` exposes only a transposition count, sparse RRQR does not exist, and `crates/opengams-native/Cargo.toml` notes that enabling `faer` triples binary size.
3. **Keep model-class verification contracts distinct.**
   LP/MIP rational certificates (`proof/exact_lp.rs`, `proof/certificate.rs`), quadratic/rational curvature checks (`proof/quadratic.rs`, `proof/curvature.rs`), MCP complementarity (`mcp/certificate.rs`), and CNS root verification (`nonlinear/square.rs`) stay separate from the smooth NLP certifier.
4. **Distinguish rejection gates from existence proofs.**
   Pointwise approximate KKT + positive reduced inertia + small Newton step can be satisfied by smooth functions with no local minimum anywhere (e.g., $\min_{x,y} y - x + a^2 x + a x^2 + x^3$ subject to $y - x = 1$ with $a = 2^{-24}$, where $f'(x) > 0$ everywhere). KKT/inertia/step checks are **rejection** tests; a positive `2/1` verdict requires an existence or neighborhood argument (such as `local/curvature.rs:328`'s multi-step neighborhood check or an interval Newton/Krawczyk enclosure).

## 3. Verification Rules for the NLP Certifier

| Check | Requirement |
|---|---|
| **Primal feasibility (3-way)** | Use 448-bit directed residual enclosures (`proof/feasibility.rs`, `nonlinear/primal.rs`) to return **`VerifiedFeasible`**, **`Violated`**, or **`Indeterminate`**. Only `VerifiedFeasible` may report `7/4`; `Violated` or `Indeterminate` must downgrade to `6/4` (or `5/1` if proven infeasible). Do **not** replace exact residuals with a growth-factor heuristic. |
| **Independent multiplier recovery** | Recompute dual multipliers globally from `x` alone (eliminating harm from search-time `worthless()` zeroing without circular multiplier-dependent weights). Check multiplier signs and **each** lower-bound, upper-bound, and inequality complementarity product separately. |
| **Dual stationarity** | Use $D_j = |f_j| + \sum_i |\lambda_i J_{ij}| + |z_{L,j}| + |z_{U,j}|$. Do **not** add an unguarded $|H|s_x$ term to $D_j$ (which masks wrong-sign bound multipliers on tiny linear terms). |
| **Non-smooth kinks & branches** | Verify that the candidate sits on a stable $C^2$ branch across its verification enclosure. If the enclosure touches a kink of `abs`, `min`, `max`, `smin`, `smax`, or a switching `ifthen`, return `7/4` unless convexity is proven. |
| **Curvature & inertia** | Reuse `local/inertia.rs` and `local/curvature.rs` (`[H A^T; A -1/W]`) with explicit error margins. Negative curvature proves a saddle only when a feasible descent direction is exhibited (e.g., $\min -x^2$ s.t. $x^2 = 0$ is an isolated minimum). |
| **Forward step & asymptotes** | Reject flat valleys and unbounded asymptotes (e.g., $\min \exp(-(x - 10^8))$ at $x = 10^8$, currently a live `v0.8.0` false `2/1`) using relative Newton step and decrement checks with physical/row-derived variable scales — **never** derived from loose bounds or a fixed `1.0` fallback. |

## 4. Phased Delivery Roadmap

### Phase 1 (`v0.8.1`): Shadow → Downgrade-Only Certifier
- **Counterexample regression suite:** Add standalone tests in `tests/solution_checks` for:
  - Asymptote without minimum (`min exp(-(x-1e8))` at `x.l=1e8` — live `v0.8.0` bug).
  - Smooth non-minimizer ($\min y-x+a^2x+ax^2+x^3$ s.t. $y-x=1$, $a=2^{-24}$).
  - Loose-bound and tiny-target scale traps (`min sqr(x-1e-3)` with `0<=x<=1e6`; `min sqr(x-1e-9)`).
  - Non-smooth kink (`min sqr(x)+x-abs(x)` at `0`).
  - Wrong-sign bound multiplier (`min sqr(x)-1e-12*x`, `x>=0`).
  - Cancellation-infeasible pair (`u-v<=x; u-v>=x+7` at `1e11`) and large-stock carry-forward.
  - Isolated singular minimum (`min -sqr(x)` s.t. `sqr(x)=0`).
  - Historical cases (`chain7213-42`, debt/ZLB plans, [#116](https://github.com/star-boy-95/opengams/issues/116)).
- **Internal module:** Add `crates/opengams-engine/src/nonlinear/certify.rs` with a private verdict token, called **after** all candidate-mutating steps (`results/bounds.rs`, retries, drift repair).
- **Shadow → Downgrade rollout:** Run in shadow mode across the full parity corpus + Ghana MANAGE (4 programs, 114 solves) + power-of-2 scaling and permutation metamorphic tests; classify every disagreement; then enable downgrade-only (`2/1` → `7/4` or `6/4`, never promoting).
- **Out of scope for `0.8.1`:** No new workspace crate, no new linear algebra dependencies, no solver replacement, no deletion of `exact.rs` or `drifted.rs`.
- **Release gate:** Zero false claims across the corpus and counterexamples, every lost `2/1` reviewed by hand, and Ghana MANAGE 4/4 clean.

### Phase 2 (postponed): Reversible Scaling & Presolve Extraction

> **State on 1 January 2027:** a first version ([#220](https://github.com/star-boy-95/opengams/pull/220)) was not taken over. Presolve confirmed points that are no minimum, and scaling lost right optima that 0.8.0 finds. Only its tests stay. A new attempt needs a clear measured benefit.

- Extract `auglag/objective.rs` (structural objective chain elimination for GAMS's `z =e= f(x)` form + **bounded** radix-2 objective scale), `auglag/units.rs` (radix-2 variable units), and `exact.rs::balance` (12 symmetric Ruiz passes) into clean, reversible transforms.
- Add structurally proven affine report peeling (free variables only — never bounded report variables, multi-root singletons, or MCP pairs) and exact invariant-subspace pinning (proven across objective, constraints, bounds, and branches).
- Separate search from certification inside `exact.rs` and retire legacy heuristics one at a time. Retain `drifted.rs` and `between.rs` until all of their own regression tests pass without them.
- **Metamorphic invariant:** Representable power-of-2 row, column, and objective rescalings must never produce contradictory claims or turn weaker evidence into a stronger certificate.

### Phase 3 (`v0.8.x`): Measured Fallback Solver Competition
- Retain IPOPT as the native primary NLP/CGE solver.
- Benchmark `v0.8.0`'s existing `auglag` solver (7,149 lines, upgraded with Phase 2 scaling/presolve) on tiny-unit `<1e-4` quadratic plans, no-IPOPT ZLB policy plans in decimals (3/25 deferred from `0.8.0`), CGE equilibrium selection, and [#116](https://github.com/star-boy-95/opengams/issues/116).
- Only if measured coverage gaps remain, prototype **one** filter interior-point method on `local/inertia.rs` and select on measured coverage and cost. Add Clarabel convex restoration or EQP active-set polishing only for demonstrated remaining failures.

### Phase 4 (`v0.9.0` / M12): Browser & `wasm32`
- Build a pure-Rust directed-rounding enclosure backend (replacing the desktop-only MPFR loader in `precise.rs` on `wasm32`).
- Enable existing `auglag`, `mcp`, simplex, and Clarabel on `wasm32-unknown-unknown` and measure real compressed `.wasm` size (`<= 3 MB`), peak browser RAM (`< 150 MB`), and solve time on Chrome before adding any additional solver crate ([#102](https://github.com/star-boy-95/opengams/issues/102), [#103](https://github.com/star-boy-95/opengams/issues/103), [#36](https://github.com/star-boy-95/opengams/issues/36)).
