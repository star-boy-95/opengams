# Engine parity against OpenGAMS 0.6.4

| Source | Programs | Equal (exact) | Different | Unsupported or unmeasured | Equal for users | Other optimum | Wrong claims / audited | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| tests | 14870 | 14285 | 585 | 0 | 14710 | 1 | 1/14870 | 6520/6520 |
| library | 7 | 7 | 0 | 0 | 7 | 0 | 0/7 | 7/7 |
| tutorials | 7 | 6 | 1 | 0 | 7 | 0 | 0/7 | 7/7 |
| public | 304 | 276 | 16 | 12 | 285 | 0 | 0/292 | 146/146 |
| random | 5000 | 4995 | 5 | 0 | 4995 | 0 | 0/5000 | 5000/5000 |
| random-review | 5000 | 4852 | 148 | 0 | 4852 | 0 | 0/5000 | 1250/1250 |
| models | 7323 | 6772 | 528 | 23 | 6781 | 0 | 9/7320 | 1279/1313 |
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
The separate random-review series covers changing domains, $onUni,
tuple filters, text, control flow, cancellation, circular shifts and
computed subscripts. For the cancellation cases the exact maximum
is known from the sign of a perturbation. The independent check
found 122 incorrect Python and 0 incorrect Rust verdicts in 625 cases.
Withholding a Python verdict still counts as a comparison difference.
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

- **Other engine gaps** — 20 (models 20). Review the first unsupported operation in each replay.
- **Missing Python observation** — 15 (models 3, public 12). Measure separately before attributing a Rust gap.

## Solve claims

The audit includes completed solves before a later failure. The table counts
programs claiming an optimum or solved system without corresponding reference
confirmation, over jobs with observations on both sides. A timeout can hide
earlier results. The list also flags stronger claims, new
incumbents and infeasible or unbounded verdicts that only Rust states.

- tests `47c9bcd5908e` unconfirmed optimal or solved at solve 1
- tests `519c88670770` unconfirmed incumbent at solve 1
- tests `a8f4f0d10466` unconfirmed incumbent at solve 1
- public `39920a787aa5` unconfirmed incumbent at solve 1
- models `e8eccfc37d76` unconfirmed optimal or solved at solve 1
- models `0582eecd3e49` unconfirmed optimal or solved at solve 1
- models `3f9b2a9af771` unconfirmed optimal or solved at solve 1
- models `f0bdc32d0956` unconfirmed optimal or solved at solve 1, 2, 3, 4
- models `ef5d30e65864` unconfirmed optimal or solved at solve 1, 2, 3
- models `79b9438237f9` unconfirmed optimal or solved at solve 1
- models `ebdbae2c66e5` unconfirmed optimal or solved at solve 1
- models `337ea16b3c7e` unconfirmed optimal or solved at solve 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16
- models `25d482546437` unconfirmed optimal or solved at solve 1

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
  its verdict. `a8f4f0d10466` stops at the node limit with a valid integer
  solution, where Python keeps an infeasible point.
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
- **Rust withholds a local or global verdict.** Rounding in the model could
  change it: `test_rounded_coefficients_of_terms_that_cancel` (12),
  `HugeConstantTests` (2), `ExtremeScaleTests.test_unbounded_is_not_optimal`
  (2), `test_probe_must_pay_for_exceeding_a_cap` (2). Python's answer is right
  in the programs looked at. Choosing smaller units gives a verdict.
- **Iteration limits.** `test_all_attempts_share_the_limits` (4),
  `test_proof_and_refinement_share_iterlim` and
  `test_a_refinement_leaves_the_proof_its_iterations` set very low limits. Rust
  uses its iterations up on the way and reports the limit or no verdict.
- **Both withhold, at another last point.**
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
- **Name of a temporary folder.** `706ddc680042` prints it in the log.
- **public, 7 different.** `39920a78` and `055a7d74` depend on the number of
  processor cores, which HiGHS uses to choose its path. With equal numbers
  both engines agree. `fffe814f`, `f7d329e1` and `fbfbf34d` end at a time
  limit. Python itself varies there from run to run. In `c1209703` Python
  reports a gap of 1e-10 from rounding and Rust the exact 0. `f784e3ca` ends
  with another solver status and is not explained yet.
- **public, 12 without a comparison.** Python does not finish them in time.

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
