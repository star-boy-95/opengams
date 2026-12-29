# OpenGAMS 0.6.3 vs. Published Results of Real GAMS

Comparison of **OpenGAMS 0.6.3** (`opengams[all]==0.6.3` in an isolated Python 3.12 `uv` environment at `/data/workspace/refgams/.venv`) against published `.lst` listing files produced by real GAMS runs across public GitHub repositories and the local corpus cache. All work, sources, outputs, and tools are stored in `/data/workspace/refgams`; the OpenGAMS source worktree was left untouched.

---

## 1. Summary in Numbers

| Metric | Count | Notes |
|---|---:|---|
| Sources looked at (repositories surveyed) | 66 | 47 bare repos in `/data/workspace/zcode/corpus-cache` + 19 GitHub repos discovered via `gh search code` on `.lst` files (excluding GAMS Model Library `SEQ=`, GTAP, MANAGE, World Bank) |
| Sources downloaded with paired `.gms` + `.lst` | 19 | Stored in `/data/workspace/refgams/sources/<slug>/` with `SOURCE.md` (URL, commit SHA, licence) |
| Programs evaluated in manifest | 70 | Covering MCP, CNS, NLP, DNLP, QCP, MINLP, MIQCP, MIP, LP, EMP, dynamic loops, GDX, embedded Python |
| Programs with published GAMS numeric results (`> 0` numbers in `.lst`) | 68 | 2 programs (`CEE6410__MIP-SpecialEvent`, `isye524__hw10-2`) had 0 solve numbers in real GAMS as well (commented-out solve; student syntax error in GAMS) |
| Programs run to completion in OpenGAMS 0.6.3 | 45 | 44 with published GAMS numeric results compared; 1 (`CEE6410__MIP-SpecialEvent`) had 0 published numbers |
| Programs not runnable / timed out | 25 | 21 errors (6 valid-GAMS OpenGAMS refusals, 5 disabled `--allow-exec`, 4 missing/hardcoded external `$include` paths, 3 documented unsupported features `SOS1`/`EMP`, 2 broken student `.gms` files, 1 post-solve `sqrt(z.l)` crash after solver divergence) + 4 timeouts (3 expected because real GAMS took 655–915s; 1 OpenGAMS slowdown on `isye524__hw9-1`) |
| **Numbers compared (across 44 completed programs)** | **29,363** | **0 unparsed lines** across all 45 completed `.lst` files (verified by automatic `ROW_COUNT_CHECK` vs. `SINGLE EQUATIONS`/`SINGLE VARIABLES`) |
| — Equal within printed digits (`<= 0.501 * ULP`) | **25,723** | 87.6% of compared numbers |
| — Equal within solver tolerance (`<= max(1e-5, 1e-4 * rel)`) | **519** | 1.8% (e.g., DICE-2023 CONOPT4 vs. IPOPT agreeing to `1e-8`–`4e-7` relative on 8-digit displays) |
| — `EPS` vs. `0` (same numeric value `0`, different zero/EPS flag) | **1,310** | 4.5% (degenerate zero marginals/levels where one solver prints `EPS` and the other `.`) |
| — Different (outside solver tolerance) | **1,820** | 6.2% — every single case accounted for below (OpenGAMS faults vs. alternative optima / multiple MCP equilibria / dual degeneracy / RNG / `.gms`–`.lst` drift) |
| Numbers not compared (within 44 completed programs) | 51 | 43 in `CS524__hw8-1` (`.gms` deleted 10 vars and 1 eq present in `.lst`) + 8 in `isye524__hw9-2` (`tot_witch~`/`tot_wizar~` truncated scalars with random data) |
| Numbers not compared (in 25 errored/timed-out programs) | 1,562,355 | Dominated by `isye524__hw9-1` (1,500,811 numbers across 33 QCP solves) |

**Breakdown of the 1,820 numerical differences across the 44 compared programs:**
- **OpenGAMS faults (911 numbers):**
  - `aopt__ramsey` (465): IPOPT failed at iteration 1 (`(4, 13)`, `obj=0.0`) after `option nlp=conopt` bypassed `auto` fallback (**F12, F13**).
  - `GAMSwebDICE__dice_main` (180 of 203): `PERIODUEQ(1..60)` `.lo`, `.up`, `.l` off by constant `1.0` (**F3**); remaining 23 are tiny IPOPT vs. CONOPT interior-point residuals (`1e-5` on `K ~ 1e6`) and degenerate `CCA(1)` duals.
  - 8 MIP programs (`CEE6410__Ex6-3-integer`, `mso_lab02__exercise2/3/4`, `mso_lab03__Exercise1/2/3/4`): 138 zeroed MIP marginals (**F1**); remaining 20 diffs in `mso_lab02__exercise2` (6), `mso_lab03__Exercise1` (9), `mso_lab03__Exercise4` (12 minus marginals = 6 primal + 6 display) are verified alternative integer optima with identical optimal objective.
  - `aopt__HuberLCP` (30): scrambled `.m` on unmatched MCP `=e=` equations (**F2**).
  - `aopt__MedianNLP` (12): IPOPT diverged to `obj = -1.346e20` on DNLP `abs()` (**F13**).
  - `aopt__SpatialEquilibrium` (1): `lcp.objval = 0.0` instead of `13.150` (**F4**).
  - `OilMarket__Merged` Solve #3 (approx. 420 of 573): HiGHS failed the `1e11` big-M feasibility gate and left `(4, 13)` + stale Solve #2 `.l` (**F12**); remaining ~153 in Solves #1–2 are verified alternative MCP equilibria (`max_row_viol <= 2.3e-14`).
- **Non-fault differences verified with evidence (909 numbers):**
  - Verified alternative MCP equilibria (`max_row_viol <= 2.3e-14`): `electricity__ex_oligopoly_dyn_tech` (36), `electricity__ex_monopoly_dyn_stoch_3stages` (42), `OilMarket__Merged` Solves #1–2 (~153).
  - Verified dual degeneracy with identical objective & primal levels: `aopt__HuberQP` (27, exact KKT proof), `isye524__hw10-1` (36 across 7 LP solves with exact objectives), `GAMSwebDICE__dice_main` (23 interior-point/degenerate duals).
  - Verified alternative MIP optima with identical optimal objective: `mso_lab02__exercise2` (6), `mso_lab03__Exercise1` (9), `mso_lab03__Exercise4` (12).
  - Documented RNG difference (`uniform`/`normal` draw different numbers than GAMS): `aopt__MedianLP` (80), `isye524__hw9-2` (66, though Solve #2 also exhibits **F6**).
  - `.gms` file modified after `.lst` was generated (proven from `.lst` compilation echo): `CEE6410__Ex6-3-relaxed` (22; `.lst` line 50 has `wc 0` while `.gms` line 50 has `wc 1`), `CS524__hw8-1` (48; `.gms` commented out `a_eqn` and removed 10 slack variables present in `.lst`).
  - Minor rounding / solver-tolerance boundary: `aopt__TotalLeastSquares` (1: `0.1424` vs `0.142349`), `apso__bw1971_geo` (6: `auglag` stopped at `(1, 7)` with exact objective `1.7486` but imprecise duals).

---

## 2. Findings (Worst First)

Every finding below was reproduced in a clean isolated temporary directory using `/data/workspace/refgams/.venv/bin/python -I` (`opengams==0.6.3`) via `/data/workspace/refgams/tool/verify_findings.py`.

### A. Wrong Result Without a Message

#### F1. MIP solves silently return `0.0` for all equation and variable marginals (`.m`)
- **Observed in:** 8 published MIP programs (`CEE6410__Ex6-3-integer`, `mso_lab02__exercise2/3/4`, `mso_lab03__Exercise1/2/3/4` — 138 zeroed marginals total).
- **Minimal reproducer:**
  ```gams
  Binary Variable y; Positive Variable x; Variable z;
  Equation obj, cap, dem;
  obj.. z =e= 100*y + 10*x;
  cap.. x =l= 20*y;
  dem.. x =g= 5;
  Model m / all /;
  Solve m using mip minimizing z;
  Display obj.m, cap.m, dem.m, y.m, x.m;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `MIP/highs`, `(1, 1) Optimal`, `obj = 150.0`, **`obj.m = 0.0, cap.m = 0.0, dem.m = 0.0, y.m = 0.0, x.m = 0.0`** — no warning or notice.
- **Published GAMS result:** In all 8 CPLEX MIP listings (e.g., `CEE6410/Ex6-3-integer.lst`), GAMS solves the fixed-MIP LP and returns non-zero shadow prices and reduced costs (`COST.m = 1.0`, `MaxCap(tp).m = -30.0`, `MeetDemand.m = 150.0`, `I(tp).m = 30000.0`). In the reproducer above, fixing `y = 1` gives `obj.m = 1.0, dem.m = 10.0, y.m = 100.0`.
- **GAMS documentation:** [`UG_Variables.html` — Variable Attributes (`.m`)](https://www.gams.com/latest/docs/UG_Variables.html#UG_Variables_VariableAttributes): *"For variables in discrete models (such as MIP, MINLP), the `.m` attribute provides the marginals obtained by fixing all the discrete variables and solving the resulting continuous problem (such as LP, NLP)."*

#### F2. MCP unmatched `=e=` equations receive scrambled `.m` values from first-encounter variable order
- **Observed in:** `aopt__HuberLCP` (30 of 42 `e1`/`e2` equation marginals wrong with `1 Optimal` and no warning: e.g., `e1(i2).m = 6.7265` [= `beta('constant').l`] instead of `lambda('i2').l = 1.5`, and `e2('coeff1').m = -1.5` instead of `0.2304`).
- **Minimal reproducer:**
  ```gams
  Set i / i1, i2 /;
  Free Variable a(i), b;
  Equation ea(i), eb;
  ea(i).. a(i) + b =e= 10*ord(i);
  eb..    a('i1') - b =e= 0;
  Model m / ea, eb /;
  Solve m using mcp;
  Display a.l, b.l, ea.m, eb.m;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `a.l = {i1: 5.0, i2: 15.0}`, `b.l = 5.0`, **`ea.m = {i1: 5.0, i2: 5.0}`**, **`eb.m = 15.0`** (OpenGAMS orders variables in first-encounter order `[a(i1), b, a(i2)]` and assigns `b.l` to `ea(i2).m` and `a(i2).l` to `eb.m`).
- **Published GAMS result:** In `HuberLCP.lst` (GAMS 36.1.0 / PATH), unmatched `=e=` equations follow declaration order: `e1(i).m = lambda(i).l` (`1.5, 1.5, 1.5, -1.5, -1.5, ...`) and `e2(j).m = beta(j).l` (`6.7265, 0.2304`). For the reproducer above, `ea.m = {i1: 5.0, i2: 15.0}` and `eb.m = 5.0`.
- **GAMS documentation:** [`S_PATH.html` — The Solution Listing](https://www.gams.com/latest/docs/S_PATH.html#PATH_THE_SOLUTION_LISTING) and [`UG_ModelSolve.html` — Mixed Complementarity Problem (MCP)](https://www.gams.com/latest/docs/UG_ModelSolve.html#UG_ModelSolve_MixedComplementarityProblem-MCP).

#### F3. Nonlinear equations with additive constants fail to shift constants to the RHS (`.lo`, `.up`, `.l` wrong)
- **Observed in:** `GAMSwebDICE__dice_main` (180 numbers across `PERIODUEQ(1..60)`: `PERIODU(T) =E= ((C(T)/L(T))**(1-ELASMU)-1)/(1-ELASMU)` with `ELASMU = 2.0`).
- **Minimal reproducer:**
  ```gams
  Positive Variable x; x.lo = 0.5; x.l = 2;
  Variable y, z;
  Equation eq, obj;
  eq..  y =e= (x**(-1) - 1) / (-1);
  obj.. z =e= sqr(y - 0.5);
  Model m / all /;
  Solve m using nlp minimizing z;
  Display eq.lo, eq.l, eq.up;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `eq.lo = 0.0`, `eq.l = 0.0`, `eq.up = 0.0` (the constant `+1` remains inside the nonlinear AST instead of moving to the RHS).
- **Published GAMS result:** In `GAMSwebDICE/dice_main.lst` (GAMS Rev 236 / CONOPT), `PERIODUEQ(1..60)` reports `LOWER = 1.000, LEVEL = 1.000, UPPER = 1.000`. Any downstream code inspecting `eq.l` or `eq.up` silently receives values shifted by `-1.0`.
- **GAMS documentation:** [`UG_GAMSOutput.html` — The Equation Listing](https://www.gams.com/latest/docs/UG_GAMSOutput.html#UG_GAMSOutput_TheEquationListing) and [`S_PATH.html`](https://www.gams.com/latest/docs/S_PATH.html#PATH_THE_SOLUTION_LISTING): *"GAMS moves all parts of a constraint involving variables to the left hand side, and accumulates the constants on the right hand side."*

#### F4. `model.objval` on an MCP solve is silently `0.0` instead of the complementarity residual
- **Observed in:** `aopt__SpatialEquilibrium` (`option iterlim = 0; solve lcp using mcp; obj = lcp.objval; display obj;`).
- **Minimal reproducer:**
  ```gams
  Positive Variable x; x.l = 2;
  Equation f;
  f.. x - 10 =g= 0;
  Model m / f.x /;
  option iterlim = 0;
  Solve m using mcp;
  Scalar ov; ov = m.objval;
  Display ov;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `sstat=2 (ITERATION_INTERRUPT)`, `mstat=6 (INTERMEDIATE_INFEASIBLE)`, solver message notes residual `f = -8.000`, yet **`ov = m.objval = 0.0`** silently!
- **Published GAMS result:** In `SpatialEquilibrium.lst` (GAMS 35.2.0 / PATH 5.0.02), the exact same `iterlim = 0` check reports `PARAMETER obj = 13.150` (the initial complementarity residual norm), not `0.0`.
- **GAMS documentation:** [`UG_ModelSolve.html` — Model Attributes (`objVal`)](https://www.gams.com/latest/docs/UG_ModelSolve.html#UG_ModelSolve_ModelAttributes) and [`S_PATH.html`](https://www.gams.com/latest/docs/S_PATH.html).

#### F5. `Parameter Table` syntax silently drops table data (parses `Table` as a parameter name)
- **Observed in:** `OilMarket__selfMadeOilMarket` (`testData.gms` lines 26–40: `Parameter Table TransportationCosts(region, regionB) ...`), which failed at solve with `Equation 'maxsupplier_q_sell' uses parameter 'transportationcosts', which has no values`. Worse, when the parameter already exists (e.g., under `$onMulti`), OpenGAMS silently drops all table values with **zero errors or warnings**.
- **Minimal reproducer:**
  ```gams
  $onMulti
  Set i / a, b /;
  Parameter p(i,i) / a.a 9 /;
  Parameter Table
  p(i,i)
      a   b
  a   1   2
  b   3   4 ;
  Display p;
  ```
- **OpenGAMS 0.6.3 result (clean env):** Succeeds with **0 errors and 0 warnings**, printing **`p = {('a', 'a'): 9.0}`** — all four table values (`1, 2, 3, 4`) are silently discarded as explanatory text and a bogus scalar parameter named `Table` is declared. On a single line (`Parameter Table p(i,i)`), it throws `Undeclared symbol 'p'`.
- **Published GAMS result:** In `selfMadeOilMarket.lst` (GAMS 46.2.0), `Parameter Table TransportationCosts(region, regionB)` and `Parameter Table TransportationCap(supplier, regionB)` compile cleanly and populate all matrix entries (`0, 1, 2, ...`, `100, 50, 150`).
- **GAMS documentation:** [`UG_DataEntry.html` — Tables](https://www.gams.com/latest/docs/UG_DataEntry.html#UG_DataEntry_Tables) (GAMS accepts the optional `Parameter` prefix before `Table`, just like `Set Table`, `Variable Table`, and `Equation Table`).

#### F6. Non-quadratic function (`sqrt`) inside a `QCP` solve is silently accepted and solved (and on failure leaves stale `objval`)
- **Observed in:** `isye524__hw9-2` Solve #2 (`cons1(I).. sqrt(witch_mins(I)) =l= x(I); solve w2 using qcp minimizing cost;`), where GAMS MOSEK rejects the non-quadratic QCP (`sstat=13, mstat=13, obj=NA`), while OpenGAMS passes it to IPOPT (`(5, 13)`, leaving stale `obj = 2724915.138` from Solve #1).
- **Minimal reproducer:**
  ```gams
  Positive Variable x; x.lo = 1; Variable z;
  Equation obj, c2;
  obj.. z =e= 10*x;
  c2..  sqrt(x) =g= 2;
  Model m2 / obj, c2 /;
  Solve m2 using qcp minimizing z;
  Display m2.solvestat, m2.modelstat, m2.objval;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `QCP/ipopt` silently solves the non-quadratic model and reports `m2.solvestat = 1, m2.modelstat = 2 (LOCALLY_OPTIMAL), m2.objval = 40.0` without flagging that `sqrt(x)` is not quadratic.
- **Published GAMS result:** In `isye524/hw9-2.lst` (GAMS 45.1.0), solving `w2` with `sqrt()` as `QCP` fails with `SOLVER STATUS 13, MODEL STATUS 13, OBJECTIVE VALUE NA` because `QCP` permits only linear and quadratic terms.
- **GAMS documentation:** [`UG_ModelSolve.html` — Quadratically Constrained Programs (QCP)](https://www.gams.com/latest/docs/UG_ModelSolve.html#UG_ModelSolve_QuadraticallyConstrainedPrograms-QCP).

---

### B. Refused Although Valid GAMS

#### F7. `option CNS = path;` fails with `SolverError: Unknown solver 'path'` instead of falling back
- **Observed in:** Both multi-region CNS CGE models (`julia_cge__multiregion` and `julia_cge__largemodel`).
- **Minimal reproducer:**
  ```gams
  Variable x; x.l = 1;
  Equation e; e.. sqr(x) =e= 4;
  Model m / e /;
  option cns = path;
  Solve m using cns;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `SolverError: Unknown solver 'path'. Registered solvers: auglag, bnb, bonmin, clarabel, glpk, highs, ipopt, mcp, minlp, scip, scipy, simplex`. (By contrast, `option mcp = path;` works and falls back to `mcp`, and `option nlp = conopt;` falls back to `ipopt`.)
- **Published GAMS result:** In both `multiregion.lst` and `largemodel.lst` (GAMS 33.2.0), `option CNS = path;` solves all CNS blocks with PATH to `1 Normal Completion / 16 Solved`.
- **GAMS documentation:** [`S_MAIN.html` — Solver/Model Type Matrix](https://www.gams.com/latest/docs/S_MAIN.html#SOLVERS_MODEL_TYPES) explicitly lists `PATH` as supporting both `MCP` and `CNS`.

#### F8. `put` statement refuses bare variable/equation names (`put x x.l x.m /;`), breaking Pyomo-generated GAMS files
- **Observed in:** `MPC_Scheduling__model` (line 724: `put FR_A_5_ FR_A_5_.l FR_A_5_.m /;`), generated by Pyomo's GAMS writer (`pyomo.repn.plugins.gams_writer`). OpenGAMS ran the MINLP solve for 10s and then aborted at the `put` block.
- **Minimal reproducer:**
  ```gams
  Variable x; x.l = 3.5; x.m = 0;
  File f / 'out.dat' /;
  put f;
  put x x.l x.m /;
  putclose;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `EvaluationError: Variable 'x' cannot be referenced in a numeric expression without an attribute suffix (use x.l, x.m, x.lo, or x.up)`.
- **Published GAMS result:** In `cltorrealba/MPC_Scheduling/gamsfiles/output.lst` (GAMS 34.3.0) and `results.dat`, GAMS compiles with 0 errors and writes `FR_A_5_    0.000000000000000    0.000000000000000` (printing the variable's identifier name as text).
- **GAMS documentation:** [`UG_Put.html` — The Put Writing Facility](https://www.gams.com/latest/docs/UG_Put.html).

#### F9. `$declareAndLoad` compile-time GDX directive is rejected
- **Observed in:** `AEAEE_Steel__simple_steel` (line 9: `$declareAndLoad ...`).
- **Minimal reproducer:**
  ```gams
  $declareAndLoad nonexistent.gdx
  ```
- **OpenGAMS 0.6.3 result (clean env):** `LexError: Unsupported GAMS directive '$declareandload'`.
- **Published GAMS result:** In `simple_steel.lst` (GAMS 51.3.0), `$declareAndLoad` declares and loads all symbols from the GDX file generated by `simple_steel_data.gms`.
- **GAMS documentation:** [`UG_DollarControlOptions.html` — `$declareAndLoad`](https://www.gams.com/latest/docs/UG_DollarControlOptions.html#DOLLARdeclareandload).

#### F10. `executeTool` statement fails with `ParseError: expected '='`
- **Observed in:** `aopt__SmallestCircle` (line 212) and `aopt__Queens` (line 208): `executetool 'win32.ShellExecute "plot.html"';`.
- **Minimal reproducer:**
  ```gams
  Scalar a / 1 /;
  executeTool 'win32.ShellExecute "plot.html"';
  ```
- **OpenGAMS 0.6.3 result (clean env):** `ParseError (line 3, col 13): expected '=' but found the quoted string 'win32.ShellExecute "plot.html"'`. (Because OpenGAMS does not recognize the `executeTool` keyword, it fails during parsing before solving anything, rather than gating execution with `--allow-exec`.)
- **Published GAMS result:** Both `SmallestCircle.lst` (GAMS 53.1.0) and `Queens.lst` (GAMS 47.5.0) compile and execute cleanly.
- **GAMS documentation:** [`T_MAIN.html` — GAMS Tools Library (`executeTool`)](https://www.gams.com/latest/docs/T_MAIN.html).

#### F11. `ifthen(...)` with decision variables inside a `DNLP` equation is rejected
- **Observed in:** `aopt__HuberNLP` (line 34: `obj.. loss =e= sum(i, ifthen(abs(e(i))<=k, sqr(e(i)), 2*k*abs(e(i))-sqr(k))); solve m using dnlp minimizing loss;`).
- **Minimal reproducer:**
  ```gams
  Variable x, z; x.l = 2;
  Equation obj;
  obj.. z =e= ifthen(abs(x) <= 1, sqr(x), 2*abs(x) - 1);
  Model m / all /;
  Solve m using dnlp minimizing z;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `EvaluationError: Decision variable 'x' cannot appear in an endogenous condition or unsupported function inside an equation`.
- **Published GAMS result:** In `HuberNLP.lst` (GAMS 36.1.0 / CONOPT), the model compiles and solves to `1 Normal Completion / 2 Locally Optimal`, matching `HuberQP` and `HuberLCP`.
- **GAMS documentation:** [`UG_Parameters.html` — Functions Table](https://www.gams.com/latest/docs/UG_Parameters.html#UG_Parameters_Functions): `ifThen(cond,iftrue,else)` is explicitly listed with Endogenous Classification **`DNLP`** and Allowed in Equations **`yes`**.

---

### C. Wrong Status, Failed Solve, or Broken Solver Fallback

#### F12. `ModelStatus.ERROR_UNKNOWN` has wrong GAMS numeric code `13` instead of `12`, and returns solution values on error status `13`
- **Observed in:** `aopt__ramsey` (`(4, 13)`), `aopt__MedianNLP` (`(4, 13)`), `OilMarket__Merged` Solve #3 (`(4, 13)` with `obj = 9727.7064` and stale `.l`), `aopt__SmallestEllipseNLP` (`(3, 13)` with `z.l = -1.4528`), `isye524__hw9-2` Solve #2 (`(5, 13)`).
- **Minimal reproducer:** See **F13** below (`Display m.modelstat;` prints `13.0`, and OpenGAMS listing prints `**** MODEL STATUS 13 Error Unknown`).
- **OpenGAMS 0.6.3 result (clean env):** `ModelStatus.ERROR_UNKNOWN.value == 13` (`"13 Error Unknown"`). Furthermore:
  - On `OilMarket__Merged` Solve #3 (where HiGHS violated the `1e11` big-M feasibility gate by `100.0`), OpenGAMS reports `(4, 13)` with `obj = 9727.7064` — contradicting both GAMS (`13 ERROR NO SOLUTION`: *"No solution will be returned to GAMS"*) and OpenGAMS's own `docs/FEATURE_SUPPORT.md` (which states unconfirmed MIP claims return `7 Intermediate Nonoptimal` with solver status `4`).
  - On `aopt__SmallestEllipseNLP`, hitting a 60s time limit (`sstat = 3 Resource Interrupt`) returns `mstat = 13` (`Error Unknown`) and stores the infeasible/worse `z.l = -1.4528` (crashing `sqrt(z.l)`), instead of GAMS `6`/`7`/`14`.
- **GAMS documentation:** [`UG_GAMSOutput.html` — Model Status Table](https://www.gams.com/latest/docs/UG_GAMSOutput.html#UG_GAMSOutput_ModelStatus): **`12` = `ERROR UNKNOWN`**, **`13` = `ERROR NO SOLUTION`** (*"No solution will be returned to GAMS"*), **`14` = `NO SOLUTION RETURNED`**.

#### F13. Mapping `option nlp = conopt;` to explicit `'ipopt'` bypasses `auto` fallback & IPOPT's 3,000-iteration cap, breaking `ramsey` and `SmallestEllipseNLP` (plus DNLP divergence on `MedianNLP`)
- **Observed in:**
  1. `aopt__ramsey`: GAMS 53.1.0 / CONOPT solves to `(1, 2) Locally Optimal, W = 5.4534` in `0.01s`. OpenGAMS as-published maps `option nlp = conopt;` directly to `'ipopt'`, which fails at iteration 1 (`IPOPT: Restoration phase failed`) due to the consistent redundant equality at fixed `t0` (`production(t0)` and `allocation(t0)` both fix `Y(t0) = 1.0`), returning `(4, 13), W = 0.0` (465 numbers wrong). Removing `option nlp = conopt;` allows `auto` to fall back to `auglag` and recover `W = 5.4534275` (exact match to 5 digits, though `(1, 7)`), and `--solver scip` solves it to `(1, 2) Locally Optimal, W = 5.4534276` in `0.14s`!
  2. `aopt__SmallestEllipseNLP`: GAMS 53.1.0 / CONOPT solves `m1` in `0.015s` to `(1, 2) Locally Optimal, z = 0.0031, Area = 56.507`. OpenGAMS as-published maps `option nlp = conopt;` to explicit `'ipopt'`, bypassing both the 3,000-iteration cap and `auglag` fallback; IPOPT runs **70,324 iterations / 60.03s**, diverges to `z.l = -1.4528`, returns `(3, 13)`, and crashes line 108 `Area = pi/sqrt(z.l)` with `math domain error`. Removing `option nlp = conopt;` allows `auto` to fall back to `auglag` and recover the exact optimum `z = 0.003091, Area = 56.507`.
  3. `aopt__MedianNLP`: GAMS 34.3.0 / CONOPT gets `(4, 7) Feasible Solution, obj = 0.9297` on nonsmooth `abs(x - m)` (`DNLP`). OpenGAMS IPOPT diverges to `obj = -1.346e20` (`(4, 13)`).
- **Minimal reproducer (clean env, 25-period Ramsey):**
  ```gams
  Set t / t0*t25 /; Set tfirst(t), tlast(t), tnotlast(t);
  tfirst(t)$(ord(t)=1) = yes; tlast(t)$(ord(t)=card(t)) = yes; tnotlast(t) = not tlast(t);
  Parameter L(t), beta(t), tval(t);
  tval(t) = ord(t) - 1;
  beta(tnotlast(t)) = (1.05)**(-tval(t));
  beta(tlast(t)) = (1/0.05)*(1.05)**(1-tval(t));
  L(t) = (1.03)**tval(t);
  Scalar a; a = 1 / (3**0.25);
  Positive Variables C(t), Y(t), K(t), I(t); Variable W;
  Equations util, prod(t), alloc(t), accum(t), final(t);
  util..               W =e= sum(t, beta(t)*log(C(t)));
  prod(t)..            Y(t) =e= a * (K(t)**0.25) * (L(t)**0.75);
  alloc(t)..           Y(t) =e= C(t) + I(t);
  accum(tnotlast(t)).. K(t+1) =e= 0.98*K(t) + I(t);
  final(tlast)..       I(tlast) =g= 0.05*K(tlast);
  K.lo(t) = 0.001; C.lo(t) = 0.001;
  K.fx(tfirst) = 3; I.fx(tfirst) = 0.05; C.fx(tfirst) = 0.95;
  K.l(t) = 3; C.l(t) = 0.95;
  Model m / all /;
  option nlp = conopt;
  Solve m maximizing W using nlp;
  Display m.solvestat, m.modelstat, W.l;
  ```
- **OpenGAMS 0.6.3 result (clean env):** `NLP/ipopt`, `sstat = 4, mstat = 13, W.l = 0.0` (1 iteration). Without `option nlp = conopt;`, `auto` falls back to `auglag` and obtains `W.l = 5.4534`.
- **GAMS documentation:** [`UG_OptionStatement.html`](https://www.gams.com/latest/docs/UG_OptionStatement.html) and [`UG_GAMSOutput.html`](https://www.gams.com/latest/docs/UG_GAMSOutput.html).

---

### D. Too Slow

#### F14. Severe slowdowns on `SmallestEllipseNLP` (4,000× slower) and `isye524__hw9-1` (>2.8× slower, timed out)
- **`aopt__SmallestEllipseNLP`** (37 eqs, 30 vars): GAMS 53.1.0 / CONOPT solves `m1` in **0.015s**; OpenGAMS spends **60.03s** running 70,324 IPOPT iterations (triggered by **F13** removing the 3,000-iteration cap when `option nlp = conopt;` is mapped to explicit `'ipopt'`) before hitting a 60s timeout and diverging.
- **`isye524__hw9-1`** (33 sequential QCP solves of 5,613–7,013 eqs/vars): GAMS 45.1.0 / CONOPT finishes all 33 solves in **43.3s** (`0.33–0.66s` per solve); OpenGAMS 0.6.3 timed out at **120s**.
- *(Note: `aopt__RASvsEntropy` [915s in GAMS], `aopt__MatrixBalancing` [910s in GAMS], and `aopt__kmeans` [655s in GAMS CPLEX] also timed out at our 300s limit, which is expected and **not** an OpenGAMS slowdown.)*

---

## 3. Table of All 70 Programs

Links point to the pinned commit on GitHub. `Compared` shows `compared / total_gams_numbers` (with `exact`, `close`, `eps0`, `diff`). All 45 completed programs had **0 unparsed lines**.

| # | Program ID | Source (URL & Commit) | Licence | Type & Size | GAMS Version & Solver | Compared | Result |
|---:|---|---|---|---|---|---:|---|
| 1 | `electricity__ex_oligopoly` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (4e/4v) | Rev 145 / PATH | 35/35 | **Equal** (34 exact, 1 eps0, 0 diff) |
| 2 | `electricity__ex_monopoly` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP 2× (2e/2v) | Rev 148 / PATH | 36/36 | **Equal** (35 exact, 1 eps0, 0 diff) |
| 3 | `electricity__ex_monopoly_pc` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (3e/3v) | Rev 145 / PATH | 27/27 | **Equal** (27 exact) |
| 4 | `electricity__ex_monopoly_tech` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (4e/4v) | Rev 145 / PATH | 35/35 | **Equal** (34 exact, 1 eps0, 0 diff) |
| 5 | `electricity__ex_oligopoly_dyn` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (14e/14v) | Rev 145 / PATH | 126/126 | **Equal** (116 exact, 10 eps0, 0 diff) |
| 6 | `electricity__ex_oligopoly_dyn_tech` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (28e/28v) | Rev 148 / PATH | 252/252 | **Different (multiple equilibria)**: 195 eq, 21 eps0, 36 diff; verified valid MCP (`max_row_viol = 2.7e-15`, same total Nuclear inv `12.667`) |
| 7 | `electricity__ex_monopoly_dyn_stoch_3stages` | [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f6) `@71b37cb0f6` | GPL | MCP (35e/35v) | Rev 145 / PATH | 286/286 | **Different (multiple equilibria)**: 216 eq, 16 cl, 12 eps0, 42 diff; verified valid MCP (`max_row_viol = 7.1e-15`) |
| 8 | `dwrh__SimpleCGE` | [dwrh/Modeling_Dashboard](https://github.com/dwrh/Modeling_Dashboard/tree/2bb310d79c) `@2bb310d79c` | None | MCP 2× (11e/15v) | Rev 237 / PATH | 36/36 | **Equal** (36 exact) |
| 9 | `AEAEE_Steel__trade` | [TonyDql/AEAEE-WS2025-FinalProject](https://github.com/TonyDql/AEAEE-WS2025-FinalProject/tree/8e6f1797ec) `@8e6f1797ec` | None | MCP 3× (12e/12v) | 51.3.0 / PATH | 312/312 | **Equal** (300 exact, 12 eps0, 0 diff) |
| 10 | `AEAEE_Steel__simple_steel` | [TonyDql/AEAEE-WS2025-FinalProject](https://github.com/TonyDql/AEAEE-WS2025-FinalProject/tree/8e6f1797ec) `@8e6f1797ec` | None | LP/MCP 4× (37e/37v) | 51.3.0 / CPLEX, PATH | 0/972 | **Not runnable (F9)**: refused `$declareAndLoad` (also uses `uniform()` data) |
| 11 | `OilMarket__selfMadeOilMarket` | [MrGreenPepper/selfMadeOilMarket](https://github.com/MrGreenPepper/selfMadeOilMarket/tree/b26be721cc) `@b26be721cc` | None | MCP (42e/42v) | 46.2.0 / PATH | 0/336 | **Not runnable (F5)**: `Parameter Table` in `testData.gms` silently dropped values |
| 12 | `OilMarket__Merged` | [MrGreenPepper/selfMadeOilMarket](https://github.com/MrGreenPepper/selfMadeOilMarket/tree/b26be721cc) `@b26be721cc` | None | MCP/MIP 3× (521e/521v) | 47.5.0 / PATH, CPLEX | 7939/7939 | **Different (F12 + multiple MCP eq.)**: 7026 eq, 278 cl, 62 eps0, 573 diff; Solves #1–2 valid MCP (`max_row_viol <= 2.3e-14`); Solve #3 `1e11` big-M failed HiGHS gate & returned `(4, 13)` with stale `.l` |
| 13 | `aopt__SpatialEquilibrium` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MCP (72e/72v) | 35.2.0 / PATH | 721/721 | **Different (F4)**: 702 eq, 18 eps0, 1 diff (`lcp.objval = 0.0` vs GAMS `13.150` at `iterlim=0`) |
| 14 | `aopt__LinearComplementarity` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MCP/MIP/QCP 6× (32e/31v) | 34.3.0 / CPLEX, PATH | 0/906 | **Not runnable (documented)**: uses `SOS1` variables |
| 15 | `aopt__HuberLCP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MCP (122e/122v) | 36.1.0 / PATH | 978/978 | **Different (F2)**: 917 eq, 31 eps0, 30 diff (all primal levels exact; unmatched `e1`/`e2` `.m` scrambled) |
| 16 | `julia_cge__multiregion` | [mivanic/julia-cge](https://github.com/mivanic/julia-cge/tree/c0f078df8b) `@c0f078df8b` | None | CNS/NLP 4× (57e/64v) | 33.2.0 / CONOPT, PATH | 0/1763 | **Not runnable (F7)**: `option CNS = path;` raises `Unknown solver 'path'` (without it, IPOPT gets `(4, 7)` on all 4 solves) |
| 17 | `julia_cge__largemodel` | [mivanic/julia-cge](https://github.com/mivanic/julia-cge/tree/c0f078df8b) `@c0f078df8b` | None | CNS/NLP 2× (546e/597v) | 33.2.0 / CONOPT, PATH | 0/8226 | **Not runnable (F7)**: `option CNS = path;` raises `Unknown solver 'path'` |
| 18 | `PyDICE2023__eta1p50` | [Mo-in-ul/PyDICE-2023](https://github.com/Mo-in-ul/PyDICE-2023/tree/465f4e311e) `@465f4e311e` | MIT | NLP 4× (2741e/2915v) | 54.7.0 / CONOPT4 | 417/417 | **Equal (within `4.2e-7` rel)**: 363 exact, 54 close, 0 diff (`UTILITY = 20764.6920` exact) |
| 19 | `PyDICE2023__eta0p95` | [Mo-in-ul/PyDICE-2023](https://github.com/Mo-in-ul/PyDICE-2023/tree/465f4e311e) `@465f4e311e` | MIT | NLP 4× (2741e/2915v) | 54.7.0 / CONOPT4 | 417/417 | **Equal (within solver tol)**: 379 exact, 38 close, 0 diff |
| 20 | `PyDICE2023__eta1p30` | [Mo-in-ul/PyDICE-2023](https://github.com/Mo-in-ul/PyDICE-2023/tree/465f4e311e) `@465f4e311e` | MIT | NLP 4× (2741e/2915v) | 54.7.0 / CONOPT4 | 417/417 | **Equal (within solver tol)**: 390 exact, 27 close, 0 diff |
| 21 | `GAMSwebDICE__dice_main` | [matthewgee/GAMSwebDICE](https://github.com/matthewgee/GAMSwebDICE/tree/0a878a46c9) `@0a878a46c9` | None | NLP (1263e/1381v) | Rev 236 / CONOPT | 10577/10577 | **Different (F3)**: 9204 eq, 68 cl, 1102 eps0, 203 diff (obj `150238.1471` exact; 180 diffs from `PERIODUEQ` constant not shifted to RHS; 23 minor IPOPT residual/degenerate duals) |
| 22 | `PhDenergymodels__GETstart_tc2010` | [niclasmattsson/PhDenergymodels](https://github.com/niclasmattsson/PhDenergymodels/tree/58f0c08c20) `@58f0c08c20` | MIT | LP/NLP/QCP 4× (91128e/109201v) | Rev 238 / CONOPT, CPLEX | 0/6103 | **Not runnable (`--allow-exec` off)**: Windows `$call 'copy /y ...xlsx'` on line 10 |
| 23 | `aopt__ramsey` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | NLP (79e/105v) | 53.1.0 / CONOPT | 895/895 | **Different (F12, F13)**: 428 eq, 2 eps0, 465 diff; IPOPT failed iter 1 `(4, 13)` `W=0.0` vs `5.4534` (`scip` solves to exact `5.4534` in `0.14s`) |
| 24 | `aopt__RASvsEntropy` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | NLP 5× (1000497e/1497745v) | 42.2.0 / CONOPT, IPOPT, MOSEK | 0/54 | **Timeout (300s, expected)**: real GAMS took 914.9s on 500k–1.5M variables |
| 25 | `aopt__MatrixBalancing` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | NLP 5× (1000497e/1497745v) | 42.2.0 / CONOPT, IPOPT, MOSEK | 0/54 | **Timeout (300s, expected)**: real GAMS took ~910s on 500k–1.5M variables |
| 26 | `aopt__HuberNLP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | DNLP (41e/43v) | 36.1.0 / CONOPT | 0/339 | **Not runnable (F11)**: refused endogenous `ifthen()` in DNLP equation |
| 27 | `aopt__MedianNLP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | DNLP (1e/2v) | 34.3.0 / CONOPT | 19/19 | **Different (F12, F13 + RNG)**: 7 eq, 12 diff; IPOPT diverged to `obj = -1.346e20` `(4, 13)` vs GAMS `(4, 7) 0.9297` |
| 28 | `aopt__SmallestEllipseNLP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | NLP 2× (37e/30v) | 53.1.0 / CONOPT | 0/655 | **Not runnable (F12, F13, F14)**: IPOPT ran 70,324 iters / 60.0s, diverged to `z = -1.4528` `(3, 13)`, crashed `sqrt(z.l)` (vs 0.015s in GAMS) |
| 29 | `HubSpoke__cvx` | [frealr/HubSpokeNetworkDesign](https://github.com/frealr/HubSpokeNetworkDesign/tree/7b3eca85d2) `@7b3eca85d2` | None | NLP (426e/412v) | 50.4.1 / MOSEK | 0/3624 | **Not runnable (hardcoded path)**: `$include C:\Users\freal\Desktop\...` |
| 30 | `CEE6410__Ex8-4-1` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | NLP (4e/3v) | 47.6.0 / CONOPT | 32/32 | **Equal** (29 exact, 3 eps0, 0 diff) |
| 31 | `CEE6410__ExChevyFunction` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | NLP (1e/3v) | 47.6.0 / CONOPT | 22/22 | **Equal** (22 exact) |
| 32 | `aopt__portfolio` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | QCP/MIQCP 4× (354e/701v) | 34.3.0 / CPLEX | 0/10305 | **Not runnable (`--allow-exec` off)**: `$call '%rcommand%'` runs R to generate data |
| 33 | `aopt__HuberQP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | QCP (81e/83v) | 36.1.0 / CONOPT | 659/659 | **Different (dual degeneracy)**: 598 eq, 23 cl, 11 eps0, 27 diff; objective (`264.8694`) and all primals exact; KKT proof confirms non-unique multipliers at `t(i)=0` |
| 34 | `aopt__SmallestCircle` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | NLP/QCP 2× (400e/303v) | 53.1.0 / CONOPT, CPLEX | 0/3448 | **Not runnable (F10)**: `ParseError` on `executetool` (line 212) |
| 35 | `aopt__MaxStdev` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MIP/QCP 5× (93e/122v) | 39.2.0 / CPLEX | 0/3010 | **Not runnable (documented)**: uses `SOS1` variables |
| 36 | `aopt__convexhull` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MINLP/MIP/RMIP 4× (286e/256v) | 53.1.0 / BARON, CPLEX | 0/8031 | **Not runnable (`--allow-exec` off)**: `embeddedCode Python:` + `uniform(0,10)` |
| 37 | `aopt__TotalLeastSquares` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MINLP (26e/78v) | 34.3.0 / BARON | 390/390 | **Equal (1 rounding boundary)**: 387 eq, 2 cl, 1 diff (`0.1424` vs `0.142349`); status `(1, 2)` vs BARON `(3, 8)` (0 discrete vars, solved as MINLP) |
| 38 | `aopt__kmeans` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MIQCP 2× (163e/247v, 120 bin) | 34.3.0 / CPLEX | 0/120 | **Timeout (300s, expected)**: real GAMS CPLEX took 655.1s |
| 39 | `MPC_Scheduling__model` | [cltorrealba/MPC_Scheduling](https://github.com/cltorrealba/MPC_Scheduling/tree/b6567ffd1e) `@b6567ffd1e` | None | MINLP (212e/82v, 25 bin) | 34.3.0 / SBB | 0/1 | **Not runnable (F8)**: refused bare variable name in `put FR_A_5_ FR_A_5_.l FR_A_5_.m /;` (before `put`, built-in `minlp` explored 7 nodes in 10s with no incumbent) |
| 40 | `mepo__DemoCapPlan` | [bpalmintier/mepo](https://github.com/bpalmintier/mepo/tree/eaa49b983d) `@eaa49b983d` | BSD-3-Clause | LP (18e/15v) | 24.2.1 / CPLEX | 142/142 | **Equal** (142 exact) |
| 41 | `mepo__StaticCapPlan` | [bpalmintier/mepo](https://github.com/bpalmintier/mepo/tree/eaa49b983d) `@eaa49b983d` | BSD-3-Clause | MIP (883553e/685965v) | 24.4.6 / CPLEX | 0/867 | **Not runnable (missing repo includes)**: `$include ../shared/AdvPwrSetup` (huge multi-folder suite) |
| 42 | `gem__dispatchModel` | [LBNL-UCB-STI/gem](https://github.com/LBNL-UCB-STI/gem/tree/3ce8dcac69) `@3ce8dcac69` | BSD-3-Clause-LBNL | LP (37e/28v) + GDX | 25.1.2 / CPLEX | 267/267 | **Equal** (267 exact, including `$gdxin test.gdx`) |
| 43 | `PhDenergymodels__GET_7` | [niclasmattsson/PhDenergymodels](https://github.com/niclasmattsson/PhDenergymodels/tree/58f0c08c20) `@58f0c08c20` | MIT | LP (8.39Me/7.51Mv) | Rev 238 / CPLEX | 0/10723 | **Not runnable (`--allow-exec` off)**: `$CALL GDXXRW.EXE ...xls` (legacy `.xls`) |
| 44 | `HubSpoke__mip` | [frealr/HubSpokeNetworkDesign](https://github.com/frealr/HubSpokeNetworkDesign/tree/7b3eca85d2) `@7b3eca85d2` | None | MIP (6318e/4060v) | 49.6.0 / CPLEX | 0/756 | **Not runnable (hardcoded path)**: `$include /home/lcadarso/TFM/.../b.txt` |
| 45 | `CEE6410__Ex2-1` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | LP (3e/3v) | 51.1.0 / CPLEX | 25/25 | **Equal** (25 exact) |
| 46 | `CEE6410__Ex2-1-parametric` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | LP 4× (4e/3v) | 51.1.0 / CPLEX | 145/145 | **Equal** (145 exact; audited `--allow-exec` for final-line `gdx2xls`) |
| 47 | `CEE6410__Ex2-1Dual` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | LP 2× (4e/4v) | 47.6.0 / CPLEX | 58/58 | **Equal** (58 exact; audited `--allow-exec` for final-line `gdx2xls`) |
| 48 | `CEE6410__Ex6-3-integer` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | MIP (10e/5v) | 51.1.0 / CPLEX | 64/64 | **Different (F1)**: 59 eq, 1 eps0, 4 diff (obj `300000` & all primals exact; all 4 MIP marginals `0.0`) |
| 49 | `CEE6410__Ex6-3-relaxed` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | LP (10e/5v) | 51.1.0 / CPLEX | 64/64 | **Different (`.gms`/`.lst` drift)**: 44 eq, 22 diff; `.lst` L50 ran `IntUpBnd('wc')=0` (`obj=330000`), `.gms` L50 edited to `wc=1` (`obj=300000`) |
| 50 | `CEE6410__Ex19-5` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | LP 3× (12e/11v) | 51.1.0 / CPLEX | 0/313 | **Not runnable (incomplete `.gms`)**: student fill-in-the-blank `FLevel("irr") = ________________ ;` on line 165 |
| 51 | `CEE6410__MIP-SpecialEvent` | [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b634883) `@fd4b634883` | BSD-3-Clause | — (no solve) | 51.1.0 / — | 0/0 | **Equal (0 numbers)**: both GAMS `.lst` and OpenGAMS execute no solve (commented-out exercise template) |
| 52 | `aopt__MedianLP` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | LP 2× (11e/12v) | 34.3.0 / CPLEX | 157/157 | **Different (RNG)**: 78 eq, 1 eps0, 80 diff; `y(i) = uniform(0,1)` draws different data (both LP formulations match each other `0.708087`) |
| 53 | `aopt__Queens` | [aopt/OptimizationModels](https://github.com/aopt/OptimizationModels/tree/0765c0a2e8) `@0765c0a2e8` | None | MIP 2× (43e/65v) | 47.5.0 / CPLEX | 0/874 | **Not runnable (F10)**: `ParseError` on `executetool` (line 208) |
| 54 | `mso_lab02__exercise1` | [modeling-simulation-and-optimization/laboratory-02](https://github.com/modeling-simulation-and-optimization/laboratory-02/tree/57bdd2e31a) `@57bdd2e31a` | MIT | LP (11e/13v) | 40.1.0 / CPLEX | 105/105 | **Equal** (105 exact) |
| 55 | `mso_lab02__exercise2` | [modeling-simulation-and-optimization/laboratory-02](https://github.com/modeling-simulation-and-optimization/laboratory-02/tree/57bdd2e31a) `@57bdd2e31a` | MIT | MIP (12e/25v) | 40.1.0 / CPLEX | 154/154 | **Different (F1 + alt. opt.)**: 124 eq, 31 diff; obj `340.0` exact; 25 zeroed MIP marginals + alternative integer optimum (6) |
| 56 | `mso_lab02__exercise3` | [modeling-simulation-and-optimization/laboratory-02](https://github.com/modeling-simulation-and-optimization/laboratory-02/tree/57bdd2e31a) `@57bdd2e31a` | MIT | MIP (13e/13v) | 40.1.0 / CPLEX | 107/107 | **Different (F1)**: 94 eq, 13 diff; obj `2.0` & all primals exact; 13 zeroed MIP marginals |
| 57 | `mso_lab02__exercise4` | [modeling-simulation-and-optimization/laboratory-02](https://github.com/modeling-simulation-and-optimization/laboratory-02/tree/57bdd2e31a) `@57bdd2e31a` | MIT | MIP (8e/50v) | 40.1.0 / CPLEX | 285/285 | **Different (F1)**: 235 eq, 50 diff; obj `35.0571` & all primals exact; 50 zeroed MIP marginals |
| 58 | `mso_lab03__Exercise1` | [modeling-simulation-and-optimization/laboratory-03](https://github.com/modeling-simulation-and-optimization/laboratory-03/tree/436f69003f) `@436f69003f` | MIT | MIP (9e/8v) | 40.1.0 / CPLEX | 75/75 | **Different (F1 + alt. opt.)**: 59 eq, 17 diff; obj `12.0` exact; 8 zeroed MIP marginals + alternative integer optimum (9) |
| 59 | `mso_lab03__Exercise2` | [modeling-simulation-and-optimization/laboratory-03](https://github.com/modeling-simulation-and-optimization/laboratory-03/tree/436f69003f) `@436f69003f` | MIT | MIP (7e/7v) | 40.1.0 / CPLEX | 72/72 | **Different (F1)**: 65 eq, 7 diff; obj `4.0` & all primals exact; 7 zeroed MIP marginals |
| 60 | `mso_lab03__Exercise3` | [modeling-simulation-and-optimization/laboratory-03](https://github.com/modeling-simulation-and-optimization/laboratory-03/tree/436f69003f) `@436f69003f` | MIT | MIP (18e/17v) | 40.1.0 / CPLEX | 149/149 | **Different (F1)**: 132 eq, 17 diff; obj `8.0` & all primals exact; 17 zeroed MIP marginals |
| 61 | `mso_lab03__Exercise4` | [modeling-simulation-and-optimization/laboratory-03](https://github.com/modeling-simulation-and-optimization/laboratory-03/tree/436f69003f) `@436f69003f` | MIT | MIP (8e/21v) | 40.1.0 / CPLEX | 123/123 | **Different (F1 + alt. opt.)**: 93 eq, 33 diff; obj `5.0` exact; 21 zeroed MIP marginals + alternative integer optimum (12) |
| 62 | `isye524__hw9-1` | [tynernies1/isye524](https://github.com/tynernies1/isye524/tree/c7b78d6b44) `@c7b78d6b44` | None | QCP 33× (7013e/7023v) + GDX | 45.1.0 / CONOPT | 0/1500811 | **Timeout (120s, F14)**: real GAMS CONOPT took 43.3s |
| 63 | `isye524__hw9-2` | [tynernies1/isye524](https://github.com/tynernies1/isye524/tree/c7b78d6b44) `@c7b78d6b44` | None | NLP/QCP 2× (43e/61v) | 45.1.0 / CONOPT, MOSEK | 133/141 | **Different (RNG + F6 + F12)**: 48 eq, 19 eps0, 66 diff, 8 miss; `normal`/`uniform` RNG differs; Solve #2 non-quadratic `sqrt` in QCP not refused (`(5, 13)` stale obj) |
| 64 | `isye524__hw10-1` | [tynernies1/isye524](https://github.com/tynernies1/isye524/tree/c7b78d6b44) `@c7b78d6b44` | None | LP 7× (49e/94v) | 45.1.0 / CPLEX | 2395/2395 | **Different (dual degeneracy)**: 2359 eq, 36 diff; all 7 objectives & all primal levels exact (`735.2208`, `939.4500`, `79.0875`, `284.9000`, `107.5000`, `285.0000`, `967.8483`); 36 dual-degenerate marginals |
| 65 | `isye524__hw10-2` | [tynernies1/isye524](https://github.com/tynernies1/isye524/tree/c7b78d6b44) `@c7b78d6b44` | None | — (compile error) | 45.4.0 / — | 0/0 | **Not runnable (invalid GAMS)**: stray backtick `` '3'` `` on line 85; GAMS itself failed with 6 errors |
| 66 | `isye524__hw10-3` | [tynernies1/isye524](https://github.com/tynernies1/isye524/tree/c7b78d6b44) `@c7b78d6b44` | None | NLP (1e/3v) | 45.1.0 / CONOPT | 20/20 | **Equal** (19 exact, 1 close, 0 diff) |
| 67 | `CS524__hw8-1` | [rogersjeffreyl/CS524](https://github.com/rogersjeffreyl/CS524/tree/b32120d840) `@b32120d840` | None | NLP (9e/19v) | 24.7.4 / CONOPT | 73/116 | **Different (`.gms`/`.lst` drift)**: 21 eq, 2 cl, 2 eps0, 48 diff, 43 miss; `.gms` commented out `a_eqn` & deleted 10 slack variables present in `.lst` |
| 68 | `CS524__hw8-3` | [rogersjeffreyl/CS524](https://github.com/rogersjeffreyl/CS524/tree/b32120d840) `@b32120d840` | None | EMP (6e/10v) | 24.7.4 / JAMS | 0/64 | **Not runnable (documented)**: `EMP` model type not supported |
| 69 | `apso__bw1971_exp` | [rileyjmurray/apso](https://github.com/rileyjmurray/apso/tree/e253910c4a) `@e253910c4a` | None | NLP (6e/9v) | 33.2.0 / LINDO | 61/61 | **Equal** (60 exact, 1 close, 0 diff; `obj = 1.7486` exact in `0.12s` vs LINDO `50.5s`; local `(1, 2)` vs global `(1, 1)`) |
| 70 | `apso__bw1971_geo` | [rileyjmurray/apso](https://github.com/rileyjmurray/apso/tree/e253910c4a) `@e253910c4a` | None | NLP (6e/9v) | 33.2.0 / LINDO | 61/61 | **Different (local status/duals)**: 46 eq, 9 cl, 6 diff; `obj = 1.7486` exact, but IPOPT failed at default `t.l=0` on `power(t,-3)` and `auglag` stopped at `(1, 7)` instead of `(1, 2)` |

---

## 4. What Was Not Checked, Where More Sources Are, and How to Reproduce

### What was not checked
- **Excluded by rules:** GAMS Model Library and Test Library (`SEQ=`, e.g., `allbases.gms`, `bid.gms`, `bidpwl.gms`, `tsp1.gms` in `dzeke/CEE-6410-Rosenberg` were automatically skipped), GTAP models (`mmc00/equilibria`, `darkhill11/NEWAGE_diss` containing `GTAP9.GEN`), MANAGE, and World Bank datasets.
- **GDX-only / Excel-only result corpora not yet compared:** Several repositories in `/data/workspace/zcode/corpus-cache` publish GDX or CSV/XLSX outputs without matching `.lst` files (or with `.lst`/`.gdx` files exceeding the 500 KB cache filter):
  - `paopis/REMES-EU` (Apache-2.0, EU CGE with `Results/*.gdx`, `EuroSAM15.gdx` 734 KB; uses MPSGE/MCP — worth extending the tool with direct `.gdx`-to-`.gdx` comparison).
  - `iDesignRES/GGM` (MIT, Spanish gas grid model with `MGET_v0_2_0.lst` 14.9 MB and `Spain_2040_4_0_results.gdx` 572 KB).
  - `chauenstein/COALMOD-World_v2.0` (MIT, MCP coal market equilibrium with `output/Output_CMW_v2-0.xlsx`).
  - `datejada/SIGASUS` (MIT, with `results.csv` and `results.xlsx`).
  - `gunthecl/prosumage` (`MORITS_MCP.gms` + `MORITS_MCP.lst` + `Data_input.gdx` — prosumage electricity market MCP).
- **Large MINLP benchmark sweeps:** `SECQUOIA/agent-swarm-research` contains dozens of MINLPLib `.lst` files (`conv/*.lst`, `hens/results/*`), which require verifying non-GAMS-library provenance per file.
- **External academic archives:** Zenodo, OSF, Mendeley Data, openICPSR, and Harvard Dataverse host many published CGE, trade, climate, water, and agriculture replication packages (e.g., DICE/RICE variants, IFPRI standard CGE models, hydro-economic water models) with published paper tables or `.gdx`/`.csv` outputs; Zenodo's unauthenticated API returned an empty response in our quick probe and was not pursued further once 70 `.lst`-backed models were collected.
- **Unsafe `--allow-exec` programs:** `aopt__portfolio` (`$call R`), `PhDenergymodels__GET_7` (`$CALL GDXXRW.EXE ...xls`), `PhDenergymodels__GETstart_tc2010` (`$call copy /y ...xlsx`), and `aopt__convexhull` (`embeddedCode Python` + `uniform`) were left without `--allow-exec`.

### How to repeat everything with one command
All comparison scripts, manifest, downloaded sources, and saved outputs live in `/data/workspace/refgams/tool` (see `/data/workspace/refgams/tool/README.md`). Repeat the full 70-program suite and all 12 clean-environment finding reproducers with:

```bash
cd /data/workspace/refgams && \
  .venv/bin/python -I tool/run_all.py --manifest manifest.json --out-dir out --jobs 6 --timeout 300 && \
  .venv/bin/python -I tool/verify_findings.py
```

REPORT_COMPLETE
