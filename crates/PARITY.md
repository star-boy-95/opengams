# Engine parity against OpenGAMS 0.7.0

| Source | Programs | Equal (exact) | Different | Unsupported or unmeasured | Equal for users | Other optimum | Wrong claims / audited | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| tests | 15443 | 14541 | 902 | 0 | 15053 | 1 | 30/15442 | 7086/7086 |
| library | 7 | 6 | 1 | 0 | 7 | 0 | 0/7 | 7/7 |
| tutorials | 7 | 6 | 1 | 0 | 7 | 0 | 0/7 | 7/7 |
| public | 304 | 275 | 25 | 4 | 281 | 0 | 8/291 | 145/145 |
| random | 5000 | 4987 | 13 | 0 | 4987 | 0 | 0/5000 | 5000/5000 |
| random-review | 5000 | 4769 | 231 | 0 | 4769 | 0 | 0/5000 | 1250/1250 |
| models | 7323 | 6970 | 351 | 2 | 7012 | 0 | 1/7321 | 1282/1315 |
| ordinary | 800 | 704 | 96 | 0 | 784 | 0 | 0/800 | 800/800 |
| cge | 540 | 505 | 35 | 0 | 523 | 0 | 10/540 | 539/539 |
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
blank and returns 1. Python returns 0.

Since 0.8.0 new language features are only in the Rust engine, which
follows the public GAMS documentation where Python 0.7.3 does not. A
comparison with Python 0.7.3 therefore shows these intended differences:

- Equations in which every variable cancels are left out of the model. One
  that its constants do not meet exactly stays if it is off by more than
  1e-6 or `tolInfeas`; a smaller difference gives a warning.
- Equations, assignments, names and solves are checked before the first
  statement runs, so many mistakes are found earlier and also in a branch
  that never runs. Names in `display`, `put` and `execute_unload` are still
  checked only when the statement runs.
- Fixed variables end at their fixed value, now in both engines.
- `.scale` of a discrete variable is an error, and so is `not` of NA or UNDF
  where the result depends on it.
- Error messages that say what to write instead, and more notices.
- Functions, solver names, call options and `ifthen` with variables in its
  condition that Python refuses or ignores.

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
found 0 incorrect Python and 0 incorrect Rust verdicts in 625 cases.
Withholding a Python verdict still counts as a comparison difference.
In 2 ordinary programs only Rust states a verdict. Python confirms
each of them once the conditions of the model are computed beforehand
as data, or without a gap. These are not flagged as claims.
The cge group holds calibrated equilibrium models, mostly with holdfixed = 1.
The base solves the first three of four solves: mobile factors, capital fixed
by sector, and the second again from another start with other bounds on the
exchange rate. The numeraire (CPI) is the same in all of them. Python confirms 2000 solves, 1496 of them at the known base and 7 elsewhere.
Rust confirms 2037 solves, 1524 of them at the known base and 7 elsewhere.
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

- **Missing Python observation** — 6 (models 2, public 4). Measure separately before attributing a Rust gap.

## Solve claims

The audit includes completed solves before a later failure. The table counts
programs claiming an optimum or solved system without corresponding reference
confirmation, over jobs with observations on both sides. A timeout can hide
earlier results. The list also flags stronger claims, new
incumbents and infeasible or unbounded verdicts that only Rust states.

- tests `03cf5c7976c8` unconfirmed optimal or solved at solve 1
- tests `06ed74a9e5ee` unconfirmed optimal or solved at solve 1
- tests `11061e4a951a` unconfirmed optimal or solved at solve 1
- tests `153898f2d15c` unconfirmed optimal or solved at solve 1
- tests `19a2075ff261` unconfirmed optimal or solved at solve 1
- tests `215c02b64f57` unconfirmed optimal or solved at solve 1
- tests `256e3bdd1d46` unconfirmed optimal or solved at solve 1
- tests `299ec7192a22` unconfirmed infeasible or unbounded at solve 1
- tests `2d0e68531a48` unconfirmed infeasible or unbounded at solve 1
- tests `2f1ff4b333d9` unconfirmed optimal or solved at solve 1
- tests `30939b48b6db` unconfirmed infeasible or unbounded at solve 1
- tests `31f1fd280b83` unconfirmed optimal or solved at solve 1
- tests `3237a3b0c0b2` unconfirmed optimal or solved at solve 1
- tests `328df70977df` unconfirmed optimal or solved at solve 1
- tests `32e03d120421` unconfirmed infeasible or unbounded at solve 1
- tests `35326b6ea0a6` unconfirmed infeasible or unbounded at solve 1
- tests `358301651967` unconfirmed optimal or solved at solve 1
- tests `3b089311e6f3` unconfirmed infeasible or unbounded at solve 1
- tests `40fb99caf2fa` unconfirmed infeasible or unbounded at solve 1
- tests `436142921756` unconfirmed infeasible or unbounded at solve 1
- tests `43c3a46b2a66` unconfirmed optimal or solved at solve 1
- tests `44e3727c7528` unconfirmed optimal or solved at solve 1
- tests `47c9bcd5908e` unconfirmed optimal or solved at solve 1
- tests `4a88087f5dc8` unconfirmed infeasible or unbounded at solve 1
- tests `519c88670770` unconfirmed incumbent at solve 1
- tests `5881acda1aef` unconfirmed optimal or solved at solve 1
- tests `5ca66dd7172b` unconfirmed optimal or solved at solve 1
- tests `5d56cbb48d0e` unconfirmed optimal or solved at solve 1
- tests `6226b53f0494` unconfirmed infeasible or unbounded at solve 1
- tests `63ddbc6ac846` unconfirmed optimal or solved at solve 1
- tests `643043f97e88` unconfirmed infeasible or unbounded at solve 1
- tests `666e1a47f4aa` unconfirmed optimal or solved at solve 1
- tests `718ef2731b98` unconfirmed infeasible or unbounded at solve 1
- tests `730bec74741a` unconfirmed optimal or solved at solve 1
- tests `83bce8b655dc` unconfirmed optimal or solved at solve 1
- tests `83fe218c7368` unconfirmed infeasible or unbounded at solve 1
- tests `85904cf7d0c4` unconfirmed infeasible or unbounded at solve 1
- tests `87fdac1e3e1c` unconfirmed infeasible or unbounded at solve 1
- tests `94e32b6fc89d` unconfirmed infeasible or unbounded at solve 1
- tests `9a81b01685b4` unconfirmed optimal or solved at solve 1
- tests `a78bb8f68d91` unconfirmed optimal or solved at solve 1
- tests `a8f4f0d10466` unconfirmed incumbent at solve 1
- tests `a94b45031910` unconfirmed optimal or solved at solve 1
- tests `b4057cad0fc0` unconfirmed infeasible or unbounded at solve 1
- tests `b6df0940c4aa` unconfirmed optimal or solved at solve 1
- tests `bc9333847ff8` unconfirmed infeasible or unbounded at solve 1
- tests `c25fffd713d4` unconfirmed optimal or solved at solve 1
- tests `c351ba332125` unconfirmed infeasible or unbounded at solve 1
- tests `ce83354397d6` unconfirmed optimal or solved at solve 1
- tests `d3bb66479ac3` unconfirmed incumbent at solve 1
- tests `ddc88d87fb61` unconfirmed infeasible or unbounded at solve 1
- tests `df203ba6edc4` unconfirmed infeasible or unbounded at solve 1
- tests `e1375692900d` unconfirmed optimal or solved at solve 1
- tests `e30c8d1f08d0` unconfirmed infeasible or unbounded at solve 1
- tests `ea1693dc216d` unconfirmed infeasible or unbounded at solve 1
- tests `eb0c25ff1ae8` unconfirmed optimal or solved at solve 1
- tests `f0740a4a889f` unconfirmed infeasible or unbounded at solve 1
- tests `f3760b40e919` unconfirmed infeasible or unbounded at solve 1
- tests `f761b53980d0` unconfirmed infeasible or unbounded at solve 1
- tests `fb6194947197` unconfirmed infeasible or unbounded at solve 1
- public `dce8169d2a09` unconfirmed optimal or solved at solve 1
- public `b87a4c2b76b2` unconfirmed optimal or solved at solve 5, 7, 9, 11, 13
- public `d27aa5e6f20c` unconfirmed optimal or solved at solve 1
- public `d60f05c53cee` unconfirmed optimal or solved at solve 29
- public `c12097030db7` unconfirmed optimal or solved at solve 51
- public `9dc98e1b40cb` unconfirmed optimal or solved at solve 1, 5, 7, 11, 13, 19, 21, 23, 25, 27, 29, 31, 33, 35, 37, 39, 41, 43, 45, 47, 49, 51, 53, 55, 57, 59, 61, 63, 65, 67, 69, 71, 73, 75, 77, 79, 81, 83, 85, 87, 89, 91, 93, 95, 97, 99, 101, 103, 105, 107, 109, 111, 113, 115, 117, 119, 121, 123, 125, 126
- public `2ba738fac1ae` unconfirmed optimal or solved at solve 1
- public `8121d875d54d` unconfirmed optimal or solved at solve 1
- models `0582eecd3e49` unconfirmed optimal or solved at solve 1
- cge `1889b5ffc5fb` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `ab13a3911e05` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `4f587d93eee0` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `14c6deb8326d` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `6100934ef00f` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `b94e163e8762` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `593386456a8d` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `3d3a815956be` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `cb3a782121a1` unconfirmed optimal or solved at solve 1, 2, 3, 4
- cge `ad8072729e46` unconfirmed optimal or solved at solve 3

## Remaining differences

These verdicts are written by hand and kept by the report.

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
- **Error line.** `6329fb59894b` names line 1 and Python line 0.
  `89daabce2fe6` is refused at line 2 only because the replay confines Rust
  to its work directory.
- **Time limit.** `b833b984cb77` and the two `LimitTests.test_time` stop
  after a fraction of a second. What they have found by then depends on the
  load of the machine.
- **Rust solves what Python calls infeasible or leaves open (27).**
  `test_an_offset_in_a_fixed_variable`, `test_smoothing_parameters`,
  `test_cancellation_does_not_certify_the_start` and the complementarity half of
  `test_lost_constants` (12), for example `x - y + 1e16 =n= 1` with `y = 1e16`,
  solved by `x = 1`. IPOPT loses the 1, and the built-in search follows the
  equation as written. The audit flags them. All 27 points were checked by hand.
- **No solution, and Rust does not say so (4).** Variants of
  `test_an_offset_in_a_fixed_variable` that miss by 1e-3 beside terms of 1e16.
  Python says 5/1, which is right, and Rust 7/4.
- **Rust's integer solution is exact.** `test_all_routes` (10),
  `test_better_only_by_a_magnified_rounding_error` (4) and
  `test_no_better_point_is_no_contradiction`. With `n =g= 1000 + 5e-7` Python
  returns 1000 within the tolerance and Rust 1001.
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
- **Iteration limits.** `test_all_attempts_share_the_limits` (4) and
  `test_a_refinement_leaves_the_proof_its_iterations` set very low limits. Rust
  uses its iterations up on the way and reports the limit or no verdict. In 2 of
  them it stops at the optimum, where Python stops before.
- **Both withhold, at another last point.** `test_lost_constants` (72 of 84) and
  `test_lost_coefficients` (22 of 42): since 0.6.5 Python searches with the exact
  constant. Also
  `test_tiny_losses_that_a_nonlinear_operation_amplifies` (12),
  `test_lost_coefficients_in_nonlinear_rows` (4), `test_far_bounds_do_not_hide_it`
  and two programs of `TestClarabelUnit`.
- **Same verdict, equivalent values.** Several optimal points
  (`Options` 3, `UnboundedColumnTests` 10, `test_exact_zero_slope_is_optimal`,
  `test_never_optimal_with_continuous_basins`), last digits within the tolerance
  of complementarity (`test_lost_coefficients` 16), a bound of 0 instead of
  -3e-29 (`test_every_model_type_in_parallel` 4 and
  `test_noise_of_large_terms_is_no_contradiction` 4, and one more), and
  marginals of 0 or a value near 1e-134 (`test_constant_calls_certify` 6,
  `test_convex_is_still_proven` 2).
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
- **models, 2: a statement after a table without a semicolon.** Python 0.7.3
  drops `alias(i,j);` or `loop(...);` without a word. Now both engines run it.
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
- **random-review, 231.** Cancellation models. Where the exact answer is known,
  neither engine confirms a wrong one. Rust withholds 122 that Python 0.7.0
  confirms with exact coefficients. The others differ in the levels or the
  objective of a point, most in the last digits of a row such as `1e16 + 1 - 1e16`.
- **random, 13.** No verdict in either engine. Rust reports an equation that is
  undefined at every starting point as an evaluation error (6/5), Python as 7/4.
- **ordinary, 16.** Last digits within the tolerance (12), the solver's name (2),
  and two transport models in which Rust proves the optimum and Python leaves
  the permitted gap open.
- **cge, 17.** No confirmed solution is lost. In 9 models with the built-in
  solver and values near 1e-8 Rust confirms all 4 solves and Python none. Solves
  1, 2 and 4 end at the known base. Solve 3 starts within the tolerance of 1e-6
  and is accepted there, although one variable is 1.1 instead of 1. Both engines
  accept such starts. `large.ipopt.8` is at the edge of the tolerance and is
  confirmed in some runs only. The other 7 differ in the last digits or in a
  point without a verdict.
- **Rust proves less: terms that almost cancel, LP and MIP (42).**
  `test_sign_of_a_coefficient_that_almost_cancels`,
  `test_unbounded_between_rows_that_are_nearly_parallel`,
  `test_numbers_that_are_not_rational` and
  `test_linear_models_with_computed_coefficients`. Since 0.6.5 Python proves an
  optimum or an unbounded model there. Rust gives no verdict. In 2 of them Rust
  proves that there is no solution, and Python does not.
- **Rust proves less: saddle points and scaling with `auglag` (about 20).**
  `BuiltinStoppingTests`. Python leaves the saddle, Rust stops and says 7/4.
- **Balancing.** `BalancingTests`. For tables that cannot be balanced Python says
  5/1 and Rust 7/4 (about 8). In `test_a_remainder_in_the_rows_counts_with_its_price`
  Rust proves the optimum and Python does not. The audit flags it. Its point
  agrees in every cell with the optimum computed in exact fractions. The others
  differ in last digits.
- **Integer nonlinear models.** `NonconvexTests`, `OrdinaryModelTests` and
  `ExactnessTests`: bounds and gaps within the permitted gap, and 4 programs of
  `test_random_models_against_enumeration` that Rust leaves at status 8.
- **public, 7 programs with 70 integer solves.** Python stops within the permitted
  gap (8), Rust proves the optimum (1). 67 objectives equal the optimum of two
  separate HiGHS runs without a gap. The other 3 were confirmed by a branch and
  bound with bounds in exact fractions.
- **public, `8121d875` (DEDhydro24hrs).** The same point, which only Rust confirms.
  Rows, first and second order conditions were checked separately.
- **public, 3 others.** Another bound at a time limit, a marginal of `NA` instead
  of 0 and one of 1e-41 in the last digits.
- **public, 12 without a comparison.** One or both engines do not finish in time.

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
