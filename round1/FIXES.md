# OpenGAMS reference comparisons

Starting point 2416a779656c4fcb0a8875a53f72bbcad730ee46. Private editable Python 3.12 environment in /data/tmp/refwork/env. The copied comparison worker logs opengams.__file__ to /data/tmp/refwork/imports. Per-item logs in /data/tmp/refwork. CI uses unittest discovery and has no ruff or mypy step. I also compare ruff check opengams tests and mypy --ignore-missing-imports opengams to the starting tree.

## F1 — fix/ref-1-discrete-marginals bf7734a pushed

The solver registry had no final pricing step. It now fixes integer and binary columns, starts a continuous solve from the incumbent with remaining limits (NLP capped at 3,000 iterations), and copies only prices. Fixed column prices come from the row gradients. No solution of the fixed model, no budget, or requestMarginals=0 gives NA and m.marginals=0. As requested status stays even with requestMarginals=2, with a diagnostic. SOS and semi types remain unsupported. See https://www.gams.com/latest/docs/S_CPLEX.html (solvefinal), UG_Variables and UG_GamsCall (requestMarginals).

Full split zero-dependency suite 2143 tests, 386 skipped, passed. Optional suite 2142 tests, 39 skipped, seven assertions in three tests assumed a single call or empty prices. Updated those tests to turn off pricing and check NA, reran all 19 IntegerSolutionTests successfully. Extra tests include nonlinear pricing, rounding and exhaustion. Manual HiGHS, SCIP, bnb and minlp checks passed. GLPK and Bonmin unavailable. Initial baseline split had three SciPy extension reimport errors avoided by changing groups. Ruff and mypy compared to baseline. Nine listing comparisons (eight MIP and one LP), 1134 numbers, 1111 exact, one EPS, 27 differences in alternative integer optima and displays (lab02 ex2 6, lab03 ex1 9 and ex4 12). No remaining missing prices in these listings.

## F3 — fix/ref-3-constants 2eb87de pushed

The additive walk stopped at all products and divisions. For reporting only it now passes through multiplication by a scalar on either side and division by a nonzero scalar. Products of variables, denominators with variables and functions keep their constants. Scaling, residuals and objective centering retain the old expression and offset. See UG_GAMSOutput section on equation listings. The copied comparison tool reads level_shift directly, so the public field keeps that meaning. DICE: 10577 numbers, differences 203 to 23, all 180 PERIODUEQ values fixed. Remaining CCA prices and small solver differences unchanged. Split zero-dependency suite 2144, 386 skipped, passed. During the run I switched the name of the reporting field back to level_shift for IR clients, then reran all 17 reference and language/API tests. Ruff 1730 and mypy 452, no additions (same for F1).

## F2 — fix/ref-2-mcp-order a90537e pushed

First encounter interleaved unrelated columns. Preserve numerical column and row order, but report unmatched rows against remaining free columns in variable declaration and label order in both front ends. UG_ModelSolve (MCP) permits any bijection. This reporting convention follows the HuberLCP listing. 978 compared, 947 exact, 31 EPS, none different. Split zero-dependency suite 2145 tests passed (386 skipped), ruff 1730 and mypy 452 unchanged.

## F13/F12/F14a — fix/ref-13-failed-solves ea0428c pushed

Explicit ipopt bypassed default retries. Substitutions now enter automatic selection with the notice and IPOPT installation requirement intact. Ramsey recovers all 895 numbers via auglag despite the redundant equality, no numeric differences, status 7 (KKT error 2.74e-7), no risky row removal. Both ellipse areas 56.507, 24 differing marginals on solve 1 (status 7 after 60s), solve 2 status 2. Median 0.216 is the middle of OpenGAMS's random sample, objective 0.7081, status 7, ten numeric differences from the other draws and their solution. No claim of optimality.

UG_GAMSOutput model status 6 covers the point rejected by the discrete feasibility gate, as distinct from an unverified claim with no known violation. OilMarket MIP returned a point after 24 iterations, not a missing point. It violates a row by 100, now 4/6, objective 9727.7064 and last point retained for inspection. 573 differences including the first two equilibria, still no valid third solution. IPOPT evaluation error before any iteration merely echoed input buffers on hw9-2. Drop these, reset levels and prices by existing no-point handling, report NA for missing optimization objVal. 67 differences, one missing comparison (absent objective). Status number left for coordinator. UG_GamsCall defines objVal but does not detail each failure. The no-point convention follows the published NA.

Full zero-dependency split 2149 tests, 387 skips. One CNS expectation caught a too-broad status change and one new mock needed to isolate NumPy. Restricted status change to discrete solves and fixed mock, both passed on rerun including reference tests. Optional reference and solver mapping tests passed. Ruff 1730, mypy 452 unchanged.

## Item 9 — fix/ref-9-square-restart f8ac9b6 pushed

After local infeasibility, restoration failure or an inconclusive check, try limited-memory IPOPT at three projected magnitudes within the remaining time and iterations. No retry on success or explicit ipopt_options. A single exact scalar objective bound in the improving direction can be tried at equality. Accept only if attained exactly with both systems verified. The dummy inequality in the CGE files had prevented the constant-objective path. Failure of the strengthened problem never establishes infeasibility.

Experiments in /data/tmp/refwork (starts, starts2, grid and residual scripts). 180 cases covering six equation families including impossible ones, sizes 1/3/8, five starts, CNS and NLP. IPOPT accepted 117 before and 138 after, no changed initial successes or iteration counts, no limit overruns, all accepted primals verified. Split 2150 tests passed with 388 skips, 39 optional IPOPT/reference tests passed. Ruff 1730, mypy 452 unchanged. Copied inputs with only option CNS=path changed to default pending #175. All six solves independently rechecked at solve time, worst absolute row residual 7.90e-10. Multiregion 2/16/2/16 as published, 135 differences of 1763 (alternative allocation, for example USA wheat capital 1.350 instead of .010), ~31s mostly descent checks on solve 3. Largemodel 2/16 in 8s vs published 5/5 locally infeasible, 1283 differences of 8226 from those failed points. A different equilibrium is possible after a failed solve.

## F11 — fix/ref-11-ifthen f3f897c pushed, documentation only

The entire stack was rebased onto d7594fd (#175) and pushed with leases. Hashes above updated. The previous tests used 2416a77 as the starting point.

Deferred per the large or doubtful item rule. UG_Parameters classifies endogenous ifThen as DNLP and permits it in equations. HuberNLP fails at line 34 before solve (0 of 339). _sym_call uses _truth at model generation. Both NLNode._sweep and the compiled Jacobian/Hessian tape traverse children first. The exact evaluator's NLFunction is for checking, not for solver evaluation. Multiplying branches by masks would evaluate undefined inactive expressions, and a derivative for one branch does not certify anything at a jump. Correct support needs control flow shared by evaluation, differentiation, interval uncertainty, checks of descent across boundaries and every export path. A narrow pattern rewrite of the published example would evade those checks. Kept the explicit rejection and corrected the support table.

F11 split 2150 tests passed, 388 skips. Ruff 1730, mypy 452, unchanged. No functional change.

## F4 — fix/ref-4-mcp-objval 5f14c20 pushed

https://www.gams.com/latest/docs/S_PATH.html (Merit Functions) defines the generalized minimum map. Its infinity norm gives 13.149999999996275 before rounding, exactly the printed 13.150. Normal and minimum norms agree here, so this is a documented measure consistent with the listing, not proof of PATH's choice in all cases. No other manifest MCP source reads objVal. GAMS attribute only, no objective introduced into the mathematical problem. Empty/nonfinite data or unverified zero give NA. Nine programs, 2496 numbers, all 721 SpatialEquilibrium values match, 78 remaining differences in the same two electricity equilibria. Full split 2158 passed (388 skips). Mypy 452, ruff 1730 after combining nested conditions and rerunning projected residual test.

## F9 — fix/ref-9-declare-and-load c6e5580 pushed

https://www.gams.com/latest/docs/UG_DollarControlOptions.html#DOLLARdeclareandload describes declaration followed by a whole-file load. Reused the temporary file scope and compile-time load checks. New declarations follow dependencies including aliases. Tested name, type, domain, dimension and data conflicts, both multi modes, quoted descriptions, ordering and the surrounding file. Split 2162 tests, 388 skips, targeted 99 with 2 skips. Ruff 1730, mypy 452 unchanged. Generated missing steel_data.gdx with OpenGAMS in a copy. Four optimal statuses agree, 972 compared with 475 differences. The data generator uses uniform draws for costs and capacities and computes demand from random outputs, so this is not the same input as the published run (LP objective 25283.667 vs 22176.3001).

The tree at f8ac9b6 matches 21c94c8 exactly. No separate changes to salvage in the first five items. Replacing these with the reviewed versions per coordinator. The numbers in earlier sections describe the original runs.
F11, F4 and F9 hashes updated again below after initial rebase onto ed5a7b5. All 23 optional reference tests passed after rebase.

## Additional checks after #175 and reviewed solver changes

OilMarket__selfMadeOilMarket has distinct equilibria. At solve time I checked all 42 pairs (including bounds) against the same compiled system using complementarity_failures. OpenGAMS has zero failures and maximum projected residual 2.64e-10. PATH's printed point has one 3.704e-5 discrepancy from mixing four-place fixed formatting with scientific notation at mu_transCap_low(r2,r1). Rounding that point to three decimals gives exactly zero residual and no failures. For example supplier r2 delivers 75 to r1 and 25 to r3 here, versus 0 and 100 there, changing prices and the associated multipliers. No pairing fix is indicated.

MPC_Scheduling__model sets reslim=10 and requests SBB with MS-NLP options. Both hit the resource limit. Published SBB had incumbent 4.0619. The built-in substitute searched six nodes using IPOPT relaxations and had no integer point, so no objective was available. In a separate copy changing only minlp=sbb to minlp=scip produced a verified integer incumbent 3.06201449 within that same limit, status 8/resource interrupt, no time for pricing. This is solver search behaviour. No routing change.

## F14b — fix/ref-14-qcp 3592e51 pushed

On hw9-1 the first solve spent 4.35 profiled seconds in misjudged_rows (7.96 total), chiefly constructing decimal intervals for 6011 linear rows. A direct match handles sums with one occurrence per column, literal coefficients, signs and at most one modest constant. Fixed variables, cancellation, tiny coefficients and uncertain expressions keep the old check. No solver settings changed. Regression test instruments the expensive path and checks a lost unit. Profile after 3.05 s in misjudged_rows, 6.57 total. Median of three unprofiled runs 3.696 to 3.371 s with identical objective 1534.003101335825 and locally optimal status. This only addresses part of the cost. The dual solve alone took 46 s in a separate timing run and stopped at status 7 with objective 1534.0031013. 17 solves finished within 105 s. Full 33-solve comparison still timed out after 360 s. More ambitious solver changes deferred per brief.

Split 2169 tests passed including 394 skips, 24 optional reference tests passed. Mypy 452 unchanged. Ruff 1734, the four additional warnings are on the reviewed base (registry type union and three adjacent string literals in tests). No additions in this item.

## Final 70 against published listings

/data/tmp/refwork/all/summary.json has per-solve comparisons and all counts. Copied tool with original data except the generated steel input, timeout 120 s. 51 of 70 ran, 15 errors, 4 timeouts, 0 crashes, 41,322 reference values compared. 35,135 exact, 1,357 close, 1,529 EPS vs zero and 3,301 differing plus 9 extra entries counted as differences by the tool. 45 missing, 131 unparsed lines. No previously completed program stopped running.

All changed comparison counts against the first survey by cause
- F1 removes 145 differences across eight discrete programs (4/25/13/50/8/7/17/21 respectively in Ex6-3-integer, lab02 exercises 2 through 4 and lab03 exercises 1 through 4). The remaining 27 reflect different optima and displays.
- F2 removes 30 HuberLCP marginal discrepancies, F3 removes 180 DICE entries and F4 removes the remaining SpatialEquilibrium difference. Merged's failed MIP changes status only. Ramsey drops 465 differences. MedianNLP drops two, still different random samples. hw9-2 has one more difference and a missing objective after the second solve failed.
- New completions are steel (475 differences), selfMadeOilMarket (58), SmallestEllipseNLP (24), MPC (no incumbent), multiregion (135, statuses 2/16/2/16) and largemodel (1620). See the individual items for explanations.
- Important change from the original CGE version. The reviewed solver's _retry_square returns at registry.py line 1139 because largemodel's NLP has 597 variables and 546 rows, above SMALL_NLP=500. Traced the first result at 2914 iterations, status 7 after local infeasibility and cancellation diagnostics. The following CNS succeeds at 222 iterations (16). Published failed points are 5/5. I preserved the coordinator's reviewed limit, so only five of six CGE solves now succeed. No change to fix/ref-results.

## 304 public programs against v0.6.3 (719404a)

Used a private copy of kit/swc.py, original comparison tolerance, 45 seconds per invocation, two workers. Kept all differences instead of three examples and skipped library examples before writing files. /data/tmp/refwork/swc-imports records 304 imports of each tree. Full per-key deltas in /data/tmp/refwork/swc-final/r.json, per-file counts in /data/tmp/refwork/swc-summary. The script's 061/062 labels mean v0.6.3 and the finished stack respectively.

Each version completed 154, produced the same errors in 124 and timed out in the same 26. No crashes. The 26 timeouts give no evidence about numerical equivalence. No changed solve counts, statuses or objectives among completed runs. 121 files flagged, of which 81 are solely hash iteration order of element_set (the ordered lists of labels did not change). All numeric differences in the other 40 files are accounted for as follows.

- F1 populates 42,681 variable and 50,473 equation marginal entries in 36 programs where the previous dictionaries were empty. 57,604 zeros, 34,691 finite nonzero prices and 859 NA. All NA entries belong to TEPPowerFlowController. I traced its fixed LP to HiGHS kOptimal followed by a failed rational optimality check, hence status 7 for pricing and the integer solution retained.
- In six of those 36, datejada generation-expansion models additionally store 812 parameter values that had been sparse zeros. Checked source assignments. 596 pScPrices and 24 pPrices come from the balance equation's marginal scaled by 1000 and divided by weights and, where applicable, probabilities. 192 pEVPrices are the probability-weighted scenario prices.
- F3 shifts 400 PERIODUEQ levels and both sets of 400 bounds in the four S-DICE variants. Verified every delta is +20/9 to within 1e-12. Slacks unchanged. No other numerical differences reported by swc.

## Final stack and checks

PR #176 merged as 54a2607. The reviewed implementation in main supersedes the first five original branches above. It preserves built-in MINLP prices, limits rounding of scaled constants, avoids extra searches after a successful substitute solve, and retries square systems last subject to root checks. Only the four later branches were rebased onto main and pushed with leases. Their final hashes are in their headings, top 3592e51. Verified remote heads and clean working tree. No PRs opened. Both sweeps ran on the identical application code, confirmed by git diff after rebase (only a GLPK test expectation changed). Optional targeted run 240 tests with 3 skips. Post-rebase split 2169 tests with 394 skips, no failures. Ruff 1734 and mypy 452 as on merged base. Deferred ifThen, large NLP restart limit, missing MPC incumbent and hw9-1 timeout remain as described above.

REPORT_COMPLETE
