# Engine parity against OpenGAMS 0.6.4

| Source | Programs | Equal (exact) | Different | Unsupported or unmeasured | Equal for users | Other optimum | Wrong claims / audited | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| tests | 14870 | 14274 | 596 | 0 | 14714 | 1 | 2/14870 | 6520/6520 |
| library | 7 | 7 | 0 | 0 | 7 | 0 | 0/7 | 7/7 |
| tutorials | 7 | 6 | 1 | 0 | 7 | 0 | 0/7 | 7/7 |
| public | 304 | 276 | 16 | 12 | 285 | 0 | 0/292 | 146/146 |
| random | 5000 | 5000 | 0 | 0 | 5000 | 0 | 0/5000 | 5000/5000 |
| random-review | 5000 | 4852 | 148 | 0 | 4852 | 0 | 0/5000 | 1250/1250 |
| models | 7323 | 6978 | 342 | 3 | 6994 | 0 | 1/7320 | 1279/1313 |
| ordinary | 800 | 612 | 188 | 0 | 654 | 0 | 0/800 | 800/800 |
| listings | 256 | 256 | 0 | 0 | 256 | 0 | 0/256 | 64/64 |
| steel | 1 | 1 | 0 | 0 | 1 | 0 | 0/1 | 1/1 |
| manage | 4 | 4 | 0 | 0 | 4 | 0 | 0/4 | 4/4 |

The first three outcome columns preserve the original comparison. This
requires exact pre-solve values and diagnostics, with the original 1e-6
relative tolerance after a solve. The user comparison is independent.
It requires identical pre-solve bits, model and solve status and verification
verdict. After a solve each value must agree within 1e-8 relative or 1e-10
absolute, including displays and generated data. Measured resource use,
iterations, the sign of a post-solve zero and GDX compression are ignored.
Sparse GDX parameter values after a solve use the implicit zero for an
omitted finite nonzero entry. Shared key order, explicit zero records,
special values, UELs, symbol metadata and acronyms remain checked.
Only reviewed equivalent diagnostics can differ in wording. Missing file
evidence cannot turn a difference into a match. A distinct optimum needs
independent verification on the Python problem at the same objective.
It never counts toward either equality total.

The listings group also compares the entire rendered text, including
spaces, page breaks, equation previews, solve summaries and diagnostics.
Both listings receive the same solver clock readings.

For parallel solves the harness also records when each worker's completion
first became visible to the model. Rust still solves every submitted
problem and checks the result itself. The recorded schedule can delay a
poll or make it wait, never mark a job successful. Host process numbers
are recorded separately. Only trusted fixtures can launch processes.

The last column counts identical states immediately before the first
solve, over jobs where both runs supplied that snapshot. It includes
partial runs. Only complete observations can count as equal. A dash means
there is no comparison in that cell.

An equal refusal matches the diagnostic,
including its class, message, original position and include chain. A Rust
feature gap never counts as a matching refusal. Crashes are differences.
An unavailable reference, timeout or job requiring external execution stays
unmeasured. See [STATUS.md](STATUS.md) for reproduction and coverage limits.

Two known diagnostic and language differences remain visible to the
comparator. Rust reports the origin of malformed embedded values where
Python can return line 0. Rust's `sameas('a','a ')` ignores the trailing
blank and returns 1. Python 0.6.4 returns 0.

Tests are distinct source jobs recorded during discovery. Tutorials count
runnable GAMS blocks. The steel row repeats one program from the public
corpus, with 29 scenarios in that job. Random cases use seeds starting at 0.
The models group holds programs of an economist, small programs for single
faults, statements without a semicolon and random variations with typing
mistakes. Most of its programs with an error were written to be refused.
The ordinary group holds generated models with computed data, such as shares
and changes of units. No check may cost one of them its verdict.
The separate random-review series covers changing domains, $onUni,
tuple filters, text, control flow, cancellation, circular shifts and
computed subscripts. For the cancellation cases the exact maximum
is known from the sign of a perturbation. The independent check
found 122 incorrect Python and 0 incorrect Rust verdicts in 625 cases.
Withholding a Python verdict still counts as a comparison difference.
In 139 ordinary programs only Rust states a verdict. Python confirms
each of them once the conditions of the model are computed beforehand
as data, or without a gap. These are not flagged as claims.
Of 175 published steel percentages, 58 are within half a unit of the last
printed digit and 0 are missing. The largest absolute deviation is
2.509196 percentage points. Both engines produced identical results CSV files.
This comparison is independent of the Python parity score.
MANAGE counts the source invocations of a complete workflow. Later steps
consume Rust-generated files. The comparison supplies the same external
clock and memory readings, scratch name and workbook clock to each side.

## Fallback causes

Each unsupported or unmeasured job contributes its first stopping condition
once. A missing Python observation does not establish a need for fallback.
A matching refusal is a completed comparison. Ordinary differences and
engine failures remain separate from this list.

- **Missing Python observation** — 15 (models 3, public 12). Measure separately before attributing a Rust gap.

## Solve claims

The audit includes completed solves before a later failure. The table counts
programs claiming an optimum or solved system without corresponding reference
confirmation, over jobs with observations on both sides. A timeout can hide
earlier results. The list also flags stronger claims, new
incumbents and infeasible or unbounded verdicts that only Rust states.

- tests `06ed74a9e5ee` unconfirmed optimal or solved at solve 1
- tests `2d0e68531a48` unconfirmed infeasible or unbounded at solve 1
- tests `30939b48b6db` unconfirmed infeasible or unbounded at solve 1
- tests `32e03d120421` unconfirmed infeasible or unbounded at solve 1
- tests `35326b6ea0a6` unconfirmed infeasible or unbounded at solve 1
- tests `3b089311e6f3` unconfirmed infeasible or unbounded at solve 1
- tests `40fb99caf2fa` unconfirmed infeasible or unbounded at solve 1
- tests `436142921756` unconfirmed infeasible or unbounded at solve 1
- tests `47c9bcd5908e` unconfirmed optimal or solved at solve 1
- tests `4a88087f5dc8` unconfirmed infeasible or unbounded at solve 1
- tests `519c88670770` unconfirmed incumbent at solve 1
- tests `643043f97e88` unconfirmed infeasible or unbounded at solve 1
- tests `718ef2731b98` unconfirmed infeasible or unbounded at solve 1
- tests `83fe218c7368` unconfirmed infeasible or unbounded at solve 1
- tests `85904cf7d0c4` unconfirmed infeasible or unbounded at solve 1
- tests `87fdac1e3e1c` unconfirmed infeasible or unbounded at solve 1
- tests `94e32b6fc89d` unconfirmed infeasible or unbounded at solve 1
- tests `a8f4f0d10466` unconfirmed incumbent at solve 1
- tests `b4057cad0fc0` unconfirmed infeasible or unbounded at solve 1
- tests `bc9333847ff8` unconfirmed infeasible or unbounded at solve 1
- tests `c351ba332125` unconfirmed infeasible or unbounded at solve 1
- tests `df203ba6edc4` unconfirmed infeasible or unbounded at solve 1
- tests `e30c8d1f08d0` unconfirmed infeasible or unbounded at solve 1
- tests `ea1693dc216d` unconfirmed infeasible or unbounded at solve 1
- tests `f0740a4a889f` unconfirmed infeasible or unbounded at solve 1
- tests `f3760b40e919` unconfirmed infeasible or unbounded at solve 1
- tests `f761b53980d0` unconfirmed infeasible or unbounded at solve 1
- tests `fb6194947197` unconfirmed infeasible or unbounded at solve 1
- public `39920a787aa5` unconfirmed incumbent at solve 1
- models `0582eecd3e49` unconfirmed optimal or solved at solve 1

## Installed package at engine c56b1c0

The Linux x86_64 cp310-abi3 wheel of opengams-fast 0.6.4 and the Python
wheel were installed together in a fresh environment (CPython 3.13).
Both runs used the installed dispatcher, once with `python` and once with
`auto`. The reference was e1f53d8. The 7 library programs and 12 generated
seeds matched. The 36 file probes also matched (13 native, 12 Python from
the start, 11 after a native attempt). These probes deliberately exercise
each route and do not estimate how often a real program falls back.

The repository sample takes the first 1,000 sorted SHA-256 input hashes
from a fresh capture of 14,868 distinct jobs. It excludes unavailable
fixtures, jobs with external execution enabled and inputs containing the
capture workspace path. The public set uses the pinned corpus sweep
with model-library copies excluded. Commands were disabled. Each backend
received a separate copy of the input tree and a 60-second alarm per job. A native
solver can delay delivery of that alarm.
Times sum elapsed calls on a shared host, including worker startup and
fallback, excluding fixture copies and output comparison. They include
time spent on incomplete calls.

The installed comparison uses the user equivalence rules for returned
symbols, solves, displays, diagnostics and changed files. It does not
inspect the engine's internal pre-solve snapshot or independently audit
claims. A matching diagnostic counts as equal. An incomplete pair cannot
establish equality. A native attempt followed by a visible Python restart
counts as late, including a refusal during preprocessing.

| Set | Programs | Native attempts without fallback | Python upfront | Late | Equal | Different | Incomplete | Python s | Auto s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| tests | 1000 | 989 | 6 | 5 | 981 | 19 | 0 | 18.71 | 138.68 |
| public | 304 | 228 | 76 | 0 | 265 | 15 | 24 | 1797.75 | 1619.88 |

Every switch to Python emitted a fallback line. Two public programs that
selected Python upfront timed out. In total both modes timed out on 22
public programs, and Python alone timed out on two more. The strict auto criterion
is **not met** for the native differences below. The table also includes
every incomplete pair. Test IDs end in the first 12 hex digits of the input
hash. Each difference identifies the first unequal observation.

| Program | Route | Difference or missing evidence |
| --- | --- | --- |
| `test_p2_corpus_coverage.CertificationTests.test_lost_coefficients.00459f8a88f1` | native | `state.vars.x.level.0.1` |
| `test_p2_corpus_coverage.CertificationTests.test_rounded_coefficients_of_terms_that_cancel.011fba625ca2` | native | `state.vars.x.level.0.1` |
| `test_p2_corpus_coverage.CertificationTests.test_constant_calls_certify.012d01b5ce25` | native | `solves.0.reduced_costs.0` |
| `test_mcp.OffsetTests.test_undecided_is_not_solved_and_not_infeasible.05f03cfbc601` | native | `state.vars.x.marginal.0.1` |
| `test_m4_sparse.RandomPrograms.test_failures.061b71e3253e` | native | `error meaning` |
| `test_reference_results.SquareRestart.test_bad_stationary_start.0741a02a7594` | native | `state.vars.x.level.0.1` |
| `test_reaudit_fixes.TestReAuditLanguageADAndExporters.test_v012_post_release_audit_remediations.07b64bfeff9e` | native | `state.models.m.results.solvestat` |
| `test_mcp.OffsetTests.test_undecided_is_not_solved_and_not_infeasible.08c22aa8067d` | native | `state.vars.x.marginal.0.1` |
| `test_m4_sparse.RandomPrograms.test_failures.09d598e7cafe` | native | `error meaning` |
| `test_solver_scaling.IPOPTUnitTests.test_refinement_respects_descent_found_by_the_backend.0bab77c0e6ff` | native | `state.vars.x.level.0.1` |
| `test_minlp.UnboundedColumnTests.test_unbounded_is_not_optimal.0d09f22c2a6a` | native | `state.vars.x.level.0.1` |
| `test_mcp.OffsetTests.test_undecided_is_not_solved_and_not_infeasible.0e1fb0047204` | native | `state.vars.x.marginal.0.1` |
| `test_mcp.OffsetTests.test_undecided_is_not_solved_and_not_infeasible.0efcd40213e2` | native | `state.vars.x.marginal.0.1` |
| `test_p2_corpus_coverage.CertificationTests.test_lost_coefficients.0fd43d9beb7c` | native | `state.vars.x.level.0.1` |
| `test_p2_corpus_coverage.CertificationTests.test_lost_constants.11061e4a951a` | native | `state.models.m.results.solvestat` |
| `test_solver_scaling.IPOPTUnitTests.test_restore_bounds_before_balances.1235ae005a92` | native | `state.vars.x.marginal.0.1` |
| `test_minlp.ExtremeScaleTests.test_unbounded_is_not_optimal.1270cc000ac0` | native | `state.vars.z.level length` |
| `test_p2_corpus_coverage.FunctionTests.test_undefined_derivatives_and_functions_are_errors.12733fab7791` | native | `error meaning` |
| `test_m3_integration.LoadConsistencyTests.test_singleton_sets_take_one_element.13c2873cb7bd` | native | `error meaning` |
| `JustusvLiebig/GAMS_Optimization/HEN_Synthesis/AddUtility2.gms` | native | `python timeout, auto timeout` |
| `bleibowicz/urban_climate_mitigation/urban_climate_mitigation_model.gms` | native | `unreadable or mismatched output` |
| `chrismuris/S-DICE/SICE_0DMH.gms` | native | `state.vars.miu.marginal.25.1` |
| `chrismuris/S-DICE/SICE_mDMH.gms` | native | `state.vars.miu.marginal.18.1` |
| `datejada/generation-expansion-planning-models/ARO-GEP.gms` | native | `solves.10.reduced_costs.0` |
| `datejada/generation-expansion-planning-models/Stochastic-GEP-Benders-Multicut.gms` | native | `unreadable or mismatched output` |
| `datejada/generation-expansion-planning-models/Stochastic-GEP-Benders.gms` | native | `state.models.master_bd.results.absgap` |
| `datejada/generation-expansion-planning-models/Stochastic-GEP-LR.gms` | native | `python timeout` |
| `datejada/generation-expansion-planning-models/Stochastic-GEP.gms` | native | `unreadable or mismatched output` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/10 Energy System Integration/ESIwaterEnergyNexus.gms` | native | `python timeout, auto timeout` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/2 Practice/NLPcircle.gms` | native | `state.params.report.records.0.1` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/3 Economic Load Dispatch/8 DEDhydro24hrs.gms` | native | `state.vars.spill.level.0.1` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/4 Dynamic Economic Load Dispatch/3DEDmultiObj.gms` | native | `python timeout` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/4 Dynamic Economic Load Dispatch/4DEDcostbasedWind.gms` | native | `solves.0.equation_levels.217` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/4 Dynamic Economic Load Dispatch/6DEDprice Energy&ReserveMarket.gms` | native | `solves.0.equation_levels.192` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/5 Unit Commitment/2UCcost&reserveLinearised.gms` | native | `python timeout, auto timeout` |
| `demigod-ares/Microgrid-Basics-GAMS-codes/9 Transmission Operation & Planning/TEPPowerFlowController.gms` | native | `state.vars.of.marginal length` |
| `erezyerushalmi/Patent_Boxes_Tax_Credits/1_BASE_Model.gms` | before | `python timeout, auto timeout` |
| `erezyerushalmi/Patent_Boxes_Tax_Credits/2_SHIFTING_model.gms` | before | `python timeout, auto timeout` |
| `eunseong-park/mm2004-replication/gams/sim.gms` | native | `unreadable or mismatched output` |
| `frkunz/GAMS_PTDF_PSDF_LODF/PTDF_PSDF_LODF_calculation.gms` | native | `displays length` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_10_kFBA/input_files/10_1_k_FBA.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_3_FBA/3.3_Gene_essentiality.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_3_FBA/3.6_Flux_variability_analysis.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_3_FBA/3.6a_FVA_at_max_biomass_aero.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_3_FBA/3.6a_FVA_at_max_biomass_anaero.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_3_FBA/3.7_Find_blocked.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/8.1_OptKnock.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/OptKnock_with.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/OptKnock_with_ATPS.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/OptKnock_with_PGK.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/OptKnock_without.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/OptKnock_without_ATPS.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/input_files/Find_blocked.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/input_files/Find_essential.gms` | native | `python timeout, auto timeout` |
| `maranasgroup/Optimization_Methods_in_Metabolic_Networks/Chapter_8_optknock/single_level_ko.gms` | native | `state.params.matrix.records length` |
| `xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives/MDT_simulation_code.gms` | native | `python timeout, auto timeout` |
| `xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives/MDT_simulation_code_500_samples.gms` | native | `python timeout, auto timeout` |
| `xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives/MDT_two_stage_integrated.gms` | native | `python timeout, auto timeout` |

## Remaining differences

These verdicts are written by hand and kept by the report.

- **random-review, 148.** Intended. In 122 cancellation models Python
  confirms a false optimum and Rust withholds it. In the other 26 neither
  engine confirms an optimum and the unconfirmed point or bound differs.
- **Rust proves infeasibility, Python withholds.** Correct in Rust.
  `OffsetTests` (12 programs) and the CNS half of `test_lost_constants` (12)
  have no solution, for example `x =g= (1e16+1)-1e16` with `x =e= 0`.
- **Rust finds the better answer.** `47c9bcd5908e` (`TestIPOPT`,
  shifted variables) ends in the exact endpoint of the interval, a true
  optimum of `1e14 - sqr(x-1e6)`. The audit flags it because Python withholds
  its verdict. So it does for `06ed74a9e5ee`, `min 1e9*x + sqr(x)` with
  `1e-5*x =g= 0`, where Rust proves the optimum `x = 0`. `a8f4f0d10466`
  stops at the node limit with a valid integer solution, where Python keeps
  an infeasible point.
- **Other solver, both withhold.** `c6bf023c3b8a` and `8eca2a3a8dc4` are
  unbounded. Python names IPOPT and Rust the built-in solver.
- **Error line.** `6329fb59894b` names line 1 and Python line 0.
  `b0f66941d7c6` is refused at line 2 only because the replay confines Rust
  to its work directory.
- **Time limit.** `b833b984cb77` and the two `LimitTests.test_time` stop
  after a fraction of a second. What they have found by then depends on the
  load of the machine.
- **Python calls a solvable system infeasible.** 7 complementarity programs
  with `option mcp = ipopt` (`OffsetTests`, `test_smoothing_parameters`), for
  example `x - y + 1e16 =n= 1` with `y = 1e16`, solved by `x = 1`. IPOPT loses
  the 1. Rust withholds the verdict, and without the option both engines find
  the solution.
- **Rust's integer solution is exact.** `test_all_routes` (10),
  `test_better_only_by_a_magnified_rounding_error` (4) and
  `test_no_better_point_is_no_contradiction`. With `n =g= 1000 + 5e-7` Python
  returns 1000 within the tolerance and Rust 1001. In
  `test_an_open_gap_stays_open` the search stops at another point within the
  permitted gap.
- **Rust withholds a verdict.** In
  `test_rounded_coefficients_of_terms_that_cancel` (12) Python confirms
  `x = 1.414`, although the model as written also permits `x = 0`. In
  `HugeConstantTests` (2) and `ExtremeScaleTests.test_unbounded_is_not_optimal`
  (2) Python's point is right and Rust cannot confirm one, because numbers near
  1e16 or 1e-200 meet in one equation. Choosing smaller units helps.
- **A point within the tolerance is no proof.** In
  `test_problems_without_a_solution` (6), for example `sqr(x) =e= -1e-7`, the
  search ends where every equation holds to 1e-6. Python calls these models
  infeasible, which is right. Rust gives no verdict, because models with very
  small numbers that do have a solution end in the same way.
- **Iteration limits.** `test_all_attempts_share_the_limits` (6) and
  `test_a_refinement_leaves_the_proof_its_iterations` set very low limits. Rust
  uses its iterations up on the way and reports the limit or no verdict. In 2 of
  them it stops at the optimum, where Python stops before.
- **Both withhold, at another last point.**
  `test_tiny_losses_that_a_nonlinear_operation_amplifies` (12),
  `test_lost_coefficients_in_nonlinear_rows` (4), `test_far_bounds_do_not_hide_it`
  and two programs of `TestClarabelUnit`.
- **Same verdict, equivalent values.** An objective of -5e-8 instead of 0
  within the tolerance (`test_probe_must_pay_for_exceeding_a_cap` 2), several optimal points
  (`Options` 3, `UnboundedColumnTests` 10, `test_exact_zero_slope_is_optimal`,
  `test_never_optimal_with_continuous_basins`), last digits within the tolerance
  of complementarity (`test_lost_coefficients` 16), a bound of 0 instead of
  -3e-29 (`test_every_model_type_in_parallel` 4 and
  `test_noise_of_large_terms_is_no_contradiction` 4, and one more), and
  marginals of 0 or a value near 1e-134 (`test_constant_calls_certify` 6,
  `test_convex_is_still_proven` 2).
- **Name of a temporary folder.** `706ddc680042` prints it in the log.
- **models, 224: spelling of a name.** A symbol declared after another
  statement on the same line keeps its capital letters in Rust, in listing and
  GDX. Python writes it in small letters. No value differs.
- **models, 43: another error message.** Both engines refuse the program. The
  text, the line or the kind of the error differs, mostly after a typing
  mistake with several consequences.
- **models, 25: files after an error.** Both refuse the program, but a file
  that was written before the error is missing or differs.
- **models, 12: `-NA`.** Rust keeps `NA`. Python turns it into `UNDF`.
- **models, 8: Rust runs what Python refuses.** 7 with `4*not(x)`, which Rust
  accepts. `fault.24` is a Python fault: it reports a singular derivative at 0
  for a model that has a solution. It is the wrong claim of this group.
- **models, 2: a statement after a table without a semicolon.** Python drops
  `alias(i,j);` or `loop(...);` without a word. Rust refuses the program.
- **models and ordinary, 6: balancing.** The search for tables gives sharper
  values. In `units.22`, `units.25`, `units.30`, `units.37` and `qcp.71` levels or
  marginals that are 0 differ by rounding, in `units.35` the solver's name.
- **models, `mutate.132`: Python stops too early.** Its prices of the first solve
  are off by 1.4e-3, and the program aborts because two models disagree. Rust has
  the right prices and goes on. The replay has no clock readings for the later
  solves and counts the program as unsupported.
- **models, 7 single programs.**
  `mutate.47` differs in the sign of a rounding error of 7e-15. `reduced.nlp_units` and `cge.14`
  differ in a level or marginal near 0, `mutate.33` in the sign of a zero and
  `mutate.93` in the order of labels after an error. Another early error is
  reported in `mutate.245` and `mutate.847`.
- **models, 3 without a comparison.** Python stops with an internal error or at
  the time limit.
- **ordinary, 139: Rust states a verdict, Python withholds.** Python 0.6.4
  doubts conditions such as `sum(j, s(j)) >= 1` on shares, `$(sin(a(i)) > 0)`
  even where the sine of 0 is exact, and an `or` whose certain side settles it.
  The code of 0.6.5 gives the same statuses as Rust in 137 of them. In the other
  2 it leaves the gap of an integer transport model open and Rust proves the
  optimum. The other 5 programs name another solver (2) or differ in last
  digits within the tolerance (3).
- **public, 7 different.** `39920a78` and `055a7d74` depend on the number of
  processor cores, which HiGHS uses to choose its path. With equal numbers
  both engines agree. `fffe814f`, `f7d329e1` and `fbfbf34d` end at a time
  limit. Python itself varies there from run to run. In `c1209703` Python
  reports a gap of 1e-10 from rounding and Rust the exact 0. `f784e3ca` has
  several equally good points and a 60 s limit. This is the likely cause, not
  a proven one.
- **public, 12 without a comparison.** Python does not finish them in
  time. Rust has no result either, so nothing is known about them.

## Tolerances

A verdict means that the point satisfies rows, bounds and integrality within
the feasibility tolerance and that the bound agrees within the gap tolerance.
It is not a proof in exact arithmetic. Both engines work this way, like the
solvers they call. Models whose data are smaller than the tolerance can
therefore get a verdict that exact arithmetic would refuse:

```gams
positive variables x, y; variable z; equations o, a, b; x.up = 500;
o.. z =e= x;
a.. y =l= x;
b.. y =g= 1.000000000001*x;
model m /all/; solve m using lp maximizing z;
```

In exact arithmetic `x = 0` is the only solution. Both engines report 500,
because that point violates `b` by only 5e-10. Write such a model in units in
which its data are near 1. The same holds for bounds that contradict each other
by less than the tolerance, and for integer variables with bounds that close to
an integer.
