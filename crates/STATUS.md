# Rust engine handoff

The Rust engine now targets main at e1f53d87 (OpenGAMS 0.6.4). The Python
package in this worktree remains at 0.6.3 and is unchanged. Set
`OPENGAMS_REFERENCE_ROOT` to an unmodified git archive of e1f53d87 and
`OPENGAMS_REFERENCE_COMMIT` to the full revision before running parity.
The harness checks the pin and refuses to reuse a mismatched cache.
This branch is experimental. All seven library and seven tutorial
programs match the user criterion on the current pin. The engine owns its parser,
interned labels, sparse records, indexed statements and generated rows.
HiGHS runs through a small native boundary. The harness compares all
symbols, diagnostics, solve records and displays. See [PARITY.md](PARITY.md)
for full counts, including gaps and unsuccessful comparisons.

The integrated MANAGE replay at b224c04 matched all four programs,
114 solves, pre-solve states and generated files on 0.6.4. The 39-solve
baseline took 46.32 s in Rust and 159.45 s in Python. All four engine
calls took 107.19 s and 420.49 s respectively. The Rust workflow including
the application, recording and comparisons took 218.94 s. The runs
used the same clock and memory inputs. Earlier baseline times were
51.61 s at ee06317, 60.59 s at 98ad054 and 66.70 s at 17638fc.
Reaching 30 s requires cutting another 35% off the current time.
Repeat on a quiet host before using these figures to predict deployment times.

Single-core diagnostics with live clocks measured the baseline at 68.00 s
before 9c9f4c7, 61.96 s after resolving directives, 50.58 s with compact
membership indexes and single-pass checks, 45.92 s after planning filter
reads (4a518fd) and 44.63 s after planning repeated assignments (b224c04).
Assignments dropped from 33.78 to 19.14 s and equation generation from
9.30 to 6.62 s. Candidate evaluation took 7.94 s, solving 4.62 s, applying
results 1.79 s, source processing 1.72 s and verification 0.79 s.
The next targets are field reads, subscript resolution and candidate evaluation.

The generation change at d7ad92a matched 4,425 of 4,530 focused jobs
for users, with three gains, no losses and no wrong claims. A release
build also matched 184 generated sequences of repeated solves. Two
fixed-variable cancellation cases require distinct orders for the
generated and original expressions. Reusing the generated order in
verification incorrectly accepts one case after a parameter fills up.

Changes at 68fa192 and c9dd96c matched all 19 focused parser jobs,
including the 15 previously unsupported deep inputs. Numeric, logical
and symbolic operator runs preserve left-to-right evaluation without
recursive visits down the left side. Native call depth is still bounded.
Near the reference's host-dependent recursion limit the engine reports
an explicit gap when it cannot decide whether Python would accept a job.

The full 0.6.4 repository replay with the ea8d8ae binary matched 14,152
of 14,870 inputs on the original measure and 14,627 for users. There
were 227 user differences, one independently verified other optimum
and 15 unsupported jobs. All 6,520 paired pre-solve states matched exactly
and there were no wrong solve claims. Compared with b224c04, 20 user
matches were gained and none lost. These changes include GDX declarations
(f5e0241), normal distribution aliases (1214cc7), missing child files
(61e75d2) and asynchronous process handles (ea8d8ae).

The 11,322 successful user matches took 221.04 s Rust and 376.35 s Python.
The 10,851 successes matching the original measure took 214.18 s versus
337.68 s. Across all jobs including different outcomes and refusals,
the totals were 433.15 s and 432.08 s. The Rust sweep took 486.12 s wall
time. These include startup of isolated Python processes on the enabled
host paths. The current priorities are public solver inputs, matching
solver verification decisions and replaying asynchronous job readiness.

The separate listings group at 387f5b2 matched all 256 texts, including
64 solves and 32 deliberate failures. It checks every character as well
as all ordinary observations. The tests vary widths, table dimensions,
page layout, special values, linear previews and stationary points.
Other solver messages and layouts may still differ.

The complete public replay at ad13407 matched 252/304 on the original
measure and 267/304 for users. The 14 new user matches preserved all 253
previous matches. All 143 paired pre-solve states matched exactly. No
wrong claims in the 289 audits. Of the 37 remaining jobs, 12 Python
runs timed out, three Rust jobs hit the 220 s limit, one stopped on
different host clock reads, and 21 had other differences. Four reference
timeouts were still pending when this sweep started. A missing reference
stays unmeasured with `--skip-uncaptured`.

The separate public recheck covers 272 jobs from 45 repositories. Use
`--public-recheck crates/parity/public-recheck.txt` with the public group.
The harness applies that selection before unpacking or reading any sources,
checks each job against the original input key when a full run exists,
and writes `public-recheck.jsonl` without replacing `public.jsonl`. Those
same inputs had 236 original and 249 user matches in the complete run.
The other 32 programs have only the earlier measurement.

The 272-program recheck at b224c04 matched 252 on the original
measure and 261 for users. Three reference timeouts stayed unmeasured,
eight user comparisons differed and 133 paired pre-solve states matched.
There were no wrong claims in 269 audits. Engine times were 531.72 s Rust
and 1,118.39 s Python. The 146 successful user matches alone took 132.02 s
and 399.86 s. Rust wall time was 553.96 s on this shared host. One user
match at 98ad054 changed. For 39920a78 the stored result is 7/4 but a
new two-core Python run produced 8/1, as did Rust, with the same 28,751
iterations. The stored comparison remains different.

One matching energy
model (0118bf01) rose from 6.84 to 89.08 s and took 88.63 s on a repeat
at ee06317. Most time was spent propagating source bounds after every
round. Revisiting only affected rows (1e0a452) and trying the exact dual
bound before the extra rounds (1364b2e) brought this input to 11.89 s
versus 21.32 s in Python. Both comparisons still match and all 1,983
linear matches held across 2,023 focused inputs.

For 6958bcef the Python reference with six workers returned 7/4 on the
second solve, while the two-core Rust run returned 8/1. Repeating Python
with two workers also returned 8/1. On either candidate the two exact
checks agree on whether an incumbent can be certified. Recheck with six
cores available to Rust. The recorded comparison stays different.

The 289 audited jobs took 950.27 s in Rust and 1,416.44 s in Python.
Among the 143 successful user matches, the times were 326.63 s and
486.68 s respectively. The Rust sweep took 1,635.61 s including timeouts
and comparison. This shared-host observation does not establish a speed
ratio for the whole corpus. A separate experiment on three mismatching
integer models made both engines use one HiGHS thread. All three then
agreed on primal values and prices, independently of coefficient order.
The official replay still uses the original Python solver settings.

Separate two-core repeats left the recorded observations intact. In
`9dc98e1b` (126 solves) and `f7d329e1` (60 s limit), a second Python
run differed from its recorded result but matched Rust for users.
In `f784e3ca`, the repeated Python primal also changed. For `c1209703`
the Python absolute gap changed from two to four units in the last
place. Rust reported zero. The difference exceeds the absolute tolerance.
For `fbfbf34d`, both Python runs chose IPOPT on the fourth solve after
the built-in MCP search used its budget. Rust completed the search in
time. Both engines finished all 82 solves and refused external execution.
These are diagnostics only. Solver identity, time limits and the original
gap comparison remain in force in the public table.

For comparison, 0.6.3 had 12,892 matches on 14,773 jobs, including
9,720 successful runs at cf37c7e. Those successes took 97.98 s for
Python and 72.71 s for Rust. On the old public run at 2ad317c, 98
successes matched (106.86 s Python, 62.19 s Rust), another 114 matched
refusals and 125 of 130 paired pre-solve states matched. The entire
public replay took 2,070 s including 13 engine timeouts. All of these
times were measured during concurrent work.

The portable record and derivative scheduling kernels are from 3605439.
The portable GDX v7 reader and writer now wrap the record kernel.
Both compression modes read the Python fixture. On Linux, system zlib
provides byte-identical compressed output. Other targets use the portable
miniz encoder, whose compressed bytes may differ. Generated equation schedules now evaluate values,
Jacobians and weighted sparse Hessians. Finite differences check smooth
operators and tests cover repeated variables, mixed partials and long sums.
The native verification layer can load the system libmpfr.so.6 on LP64
Linux for finite, directed arithmetic. It checks the binary endpoint
rounding, cancellation, undefined functions and subnormal input.

## Build and test

Use Rust stable with the wasm32-unknown-unknown target and Python 3.12
with the solver extras. The native IPOPT library is unchanged between the two releases. Run from the repository root.

```sh
cargo build --locked --release
sh crates/check.sh
python crates/parity/run.py --work "$WORK/current" --cache "$CACHE" library tutorials tests random random-review listings public steel --public-recheck crates/parity/public-recheck.txt --trust-fixtures --timeout 180 --jobs 4 --report
```

On the development host use `WORK=/data/workspace/engine`,
`CACHE=/data/workspace/zcode/corpus-cache`, activate `$WORK/venv`,
source `$WORK/team/reference/pin.env` for the verified 0.6.4 archive,
and set `TMPDIR=$WORK/tmp`, `PYTHONDONTWRITEBYTECODE=1`,
`PYTHONHASHSEED=0`, `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1`.
When sharing the host, use one Cargo job per build and at most two concurrent builds. For native HiGHS testing export
`OPENGAMS_HIGHS_DIR=$WORK/highs` before building. It holds the unmodified
library from the upstream 1.16.1 x86_64 Linux static MIT archive (SHA256
`c642f5d8115eed942be9a94f625eef05469a36a7bb93aeb7fb428a55bd906f5f`,
unpacked with one leading directory removed). This is the same ae2dc9e
revision as the reference highspy. It uses 32-bit HighsInt, libstdc++
and zlib. Omitting the variable builds a solver-unavailable adapter.
To enable the native IPOPT tests on this host also export
`OPENGAMS_IPOPT_LIB=$WORK/venv/lib/python3.12/site-packages/opengams_ipopt/_libs/libipopt.so.3`.
The native Unix bridge opens this library only on demand. Supply an
absolute path to an ABI-compatible shared object with 32-bit indices and
double numbers. The 3.14.20 wheel passes primal, multiplier and iteration
limit checks. The C boundary returns unverified candidates. Square systems
now run through IPOPT. Bounds, source and collected residuals, row norms
and finite values are checked before returning solved status. Convex quadratic
minima require a dual bound on objective improvement and a separate
directed comparison of source and folded polynomials. Local checks use bounded feasible directions, weak curvature probes
and two nearby starts. Scaled starts and failure statuses need more work.
The native adapter can use an optional [vector math library](opengams-native/README.md)
for float64 arrays. On this host set `OPENGAMS_SVML_DIR=$WORK/vector`
before building to enable it. The 0.6.4 replays on this host use the optional vector library.
The verification paths now evaluate both source instructions and the
collected graph with 448-bit directed rounding. A discarded variable must
cancel exactly or pass a bound over its full declared domain. This
includes a power whose exponent rounds to zero. An undefined interval
cannot certify a point.
The portable engine builds with `--no-default-features`.
To start elsewhere, make a private
work directory, run the library, tutorial and random groups without a
cache, and use the pinned cache of scripts/corpus_sweep.py for public and
steel. To record tests, export the absolute path of this checkout as
`ENGINE`, extract `git archive e1f53d87` into an empty directory outside
the checkout, and set the pin variables above. From the archive run
`python "$ENGINE/crates/parity/capture.py" "$WORK/current/cases"`
with a dedicated empty temporary directory. Replays use the package
from that archive. Do not commit any jobs,
fixtures, observations or MANAGE data.

## Interfaces

- Call `opengams_engine::run(&Job { source, options })` once per program.
  The return type is `serde_json::Value`. `ogrun --json` accepts the same
  job on stdin. Stage input files in a per-job working directory, set
  `filename` for diagnostics, and specify a confined `io_root`. Set
  `allow_file_io=false` for restricted jobs. External code is off by
  default. Enabling it requires an explicitly supplied `host::Host`.
- `Options` supports `gams_args`, `param_overrides`, `solver`,
  `ipopt_tolerances`, `check_only` and a shared loop budget `max_passes`.
  Enforce a separate wall timeout in the host. `system_inputs` and
  `solve_times` are ordered measurements for deterministic replay.
  In `system_inputs`, an optional `grid.poll.ID` event (0 or 1) records
  whether work had finished when first polled. A `grid.wait` event
  contains the handle that woke a wait, or zero on a timed wait that
  expired. Once visible a handle stays visible until resubmission.
  A recording cannot provide the solver result. Rust waits for its own
  worker or holds an early answer until the event. Without those events,
  solver jobs become visible immediately on completion.
- An opt-in host receives `{"start": command, "env": ..., "compile": false}`
  for a background job and returns a positive `pid`. The requests
  `{"job": "jobstatus", "pid": ...}`, `jobkill` and `jobterminate` take
  only jobs owned by this session. Return `{"running": true}` for a live
  job or `{"code": exit_code}` after exit. The latter sets `errorlevel`.
  Close the session after the job. A recorded `jobpid` is a model-visible
  process number only, never a request to operate on an external process.
- To execute nested models, pass `Session(ask, launcher=...)` the
  `Launcher` from `crates/nested.py` and an isolated process command
  chosen by the caller. The parity host uses `--trusted --engine` with
  the absolute path of the parent binary. The child serves the same
  `--batch-host` protocol and renders its own listing. An unavailable
  engine operation stays unsupported even if the child is asynchronous.
  The launcher confines child paths to its root. External commands and
  embedded Python still require trusted inputs.
- Set `listing: true` to request an additional UTF-8 `listing` string.
  Write it unchanged for a .lst file. This includes the diagnostic on
  a language error. Engine gaps stay explicit and have no listing.
  The default is off, so other callers avoid the formatting cost.
- The default `full` output contains `state` and `solves`, plus `before`
  when the program reached a solve. `replay` adds per-solve reports
  and `values_read`. `detailed` also includes preprocessed `source`,
  `initial_params`, the effective options, formats and solver names, and
  each solve's generated `problem` and `nodes`. Row expressions use flat
  postfix instructions. `summary` omits symbol tables and returns reports,
  `log` and `values_read`. Files remain in the job directory.
- Reports may include a nonempty `message`. When requested discrete
  prices are unavailable, the discrete incumbent and status stand.
  Dual and reduced cost vectors contain `NA` and the report explains
  the missing prices. Setting `requestmarginals=0` skips pricing.
- `error` is a language or solver diagnostic. `unsupported` denotes a
  gap. Each diagnostic carries `kind`, `message`, `line`, `col`, `file`
  and an include `chain`. Completed solves and displays can precede
  a failure. A retry needs fresh input files to avoid repeating writes.
- Native builds use `OPENGAMS_HIGHS_DIR` at build time and the absolute
  `OPENGAMS_IPOPT_LIB` path at runtime. Directed verification uses system
  MPFR. The optional `OPENGAMS_SVML_DIR` archive is a build-time input.
  The portable engine checks with `--no-default-features`.
- HiGHS 1.16 and later use the calling thread’s scheduler. A native MIP
  requests automatic workers by default, an LP requests one, and an
  explicit GAMS `threads` value selects a count or reserves cores when
  negative. Use process affinity to limit a shared host. The SciPy
  compatibility route keeps one worker. On earlier 1.x libraries the
  bridge uses one worker and refuses explicit parallel requests.
- Explicit `solver="auglag"` is in the native build since a2b182b.
  Direct box searches and primal checks run without IPOPT or LAPACK.
  Secondary confirmation of a disputed minimum can require both.
  Without MPFR the solver returns `unsupported`. The no-default-features
  WebAssembly build does not yet include this solver.

## Independent language checks

The separate `random-review` series uses 5,000 distinct inputs starting
at seed 0. The original 5,000 seeds are unchanged. Each of seven language
groups matches Python 0.6.4 in all 625 cases at b79f22c. These cover
changes in dynamic sets and $onUni records (254a26f), tuple subsets
(f483314), text functions (a04629c), random draws in scalar conditions
(edfaf61), circular shifts (b79f22c) and computed subscripts skipped by
zero coefficients (9a5d3e1). Commit 2b0a907 adds regression tests for
the two findings which had already been corrected before review.

The override reader and recorder preserve mixed text and tuple keys
(b6ebf28). All 26 focused observations matched. Dense-domain limits and
embedded data errors carry the source position of the owning expression
or statement through includes (09efc28). The included malformed entry
`parameter p(*) / (a 2,b 3) = /;` reports line 4 of the included file
in the regression case. Python reports line 0 without a file. The
comparison continues to count this as a difference.

Runtime GDX output permits parent paths such as `..\results` without
`io_root`. With a root, both the parent and any existing link destination
must resolve inside it (9178900). A dangling link is refused as well.
The 105 selected file and data transfer observations matched.

## Intentional verification differences

The independent review found three classes of false confirmations shared
with Python 0.6.4. Their individual examples are separate from the repository tests.
All three now stop with model/solve status 7/4. The retained point is
unconfirmed. The parity comparison itself still requires identical statuses.

- **LP and MIP coefficient cancellation** (36b27fc). With nonnegative
  `x,y`, `x.up=1` and `(sqrt(2)*sqrt(2)-2-1e-16)*x+y=l=0`, maximizing
  `x` gives 1 mathematically. Python confirms 0, including for binary
  `x`. Multiplying the coefficient by 1e9 and setting `x.lo=0.8` also
  produces a false infeasibility claim. Rust checks the sign separately
  from the activity tolerance. Commit 696fba6 also checks the bound or
  exclusion of feasible points on an outward relaxation of the source
  rows, including the effect of small offsets on other columns.
- **Unbounded direction** (cd62c08). The inequalities
  `2.0000000000000004*x <= y <= sqrt(2)*sqrt(2)*x` force nonnegative
  `x` to zero. Python reports an unbounded maximum. The Rust check
  requires both the base and slope to satisfy outward source intervals.
- **Mixed curvature** (4b7857f). Minimize `sum(i,sqr(x(i)))-3*x('i1')*x('i2')`
  on 17 coordinates in [-1,1] with auglag. Python accepts the origin,
  but setting the first two coordinates to the same small value `t`
  gives `-t²`. A sparse rational check of the computed box Hessian
  now covers simultaneous changes, including without IPOPT or LAPACK.
  This is a necessary test for a local minimum. It cannot certify
  arbitrary higher-order terms or constrained directions on its own.

The linear checks retained all previous user matches across 2,023
focused jobs. The curvature check gained one match across 709 jobs
without losing any. Neither comparison flagged a wrong solve claim.

The eighth random-review group includes 625 linear and mixed-integer
models with a known maximum. In real arithmetic the square of a square
root cancels the integer exactly. The sign of the remaining term sets
the largest feasible x to either zero or one. Python incorrectly confirmed
122 optima, 77 from simplex and 45 from branch and bound. Rust at 17638fc
shared 119 of these. At b79f22c Rust withholds all 122 and confirms all
454 correct reference optima. In 49 cases neither engine confirms an
optimum. Of these, 26 differ in the unconfirmed objective or bound.
The table therefore shows 4,852 matches and 148 differences, including
122 intentional refusals. The mathematical audit runs even when Python
and Rust agree. Reproduce one case with `--only '(?m)^cancellation[.]69$'`
and the `random-review` group.

## Path to a single engine

The [transition plan](https://github.com/star-boy-95/opengams/issues/184)
keeps Rust optional in 0.7.0. Before switching the default, account for
every public difference, maintain zero wrong solve claims and keep all
four integrated MANAGE invocations equal. An independent review and
feedback from users running the optional engine are separate release
conditions. No default changes here. New features wait until after 0.7.0.

[Fallback causes](PARITY.md#fallback-causes) counts the first obstacle in
each replay and gives a recommendation. Prioritize a correct solver
verdict and complete equation evaluation. Keep external execution behind
the opt-in host boundary. Missing observations require evidence from
Python. A timeout alone says nothing about Rust support. Before removing
Python, retain redistributable public reference results and a Rust test
suite. Private workflows must remain outside source control.

### Python compatibility to revisit

Keep these until their observable effects can be reviewed independently.
The list excludes solution tolerances, directed rounding and checks of
the original equations, which remain necessary for correctness.

- In `special/normal.rs` the scalar CDF uses the reference's erf
  formula and quantiles use AS 241 with the same evaluation order. Keep
  this distinction from the existing erfc path until a change in tail
  rounding has been measured across all affected models.
- The optional vector kernels in `opengams-native/src/vector_math.rs`
  reproduce the last bits of array powers, logarithms and exponentials on
  the reference host. Scalar arithmetic is separate. Reassess the extra
  build dependency only with a full replay including sparse derivatives,
  solver claims and the annual workflow.
- The integer seed expansion, float construction and rejection sampling
  in `opengams-engine/src/random.rs` preserve the seeded Python stream.
  In `index.rs`, unrestricted numeric assignments visit the shortest axis
  first, keeping the written order for ties. This affects the key that
  receives each draw and which diagnostic appears first. Set writes,
  loops and sums still use the written order.
- `parser.rs` keeps a separate spelling map when an alias or file
  declaration omits its semicolon. In expanded unquoted file paths,
  the scanner also reads some directory components as names. This preserves extra names seen by
  the reference's line scanner without letting them shadow built-ins.
  The scanner also reads a leading parameter called `table` as a
  table keyword. The parser keeps its runtime declaration separate
  from the spelling and label effects of that scan.
  Its diagnostic for extreme grouping follows the main interpreter's
  recursion budget. Replace that estimate with a documented language
  limit once the two engines no longer have to agree.
- In `generate/order.rs`, the solver walks symbolic sums in the order
  chosen when the equation was first compiled. This can affect column
  order even when no rows existed then. Verification chooses the order
  again from the current data. Any simplification must preserve independent
  checks of both forms, including after an empty table fills up.
- `source/echo.rs` renders OS errors in the reference format.
  `parser/constant.rs` copies a 20-character operand excerpt. Both are
  needed for exact diagnostics. The error class, location, include chain
  and explanation must survive any wording change.
- The literal-row check in `proof::changed` identifies where the
  reference retries decimal bounds at 128 digits for a direct, positive
  right-hand literal and distinct columns. Revisit this restriction on
  when to retry precision, keeping the outward check in all cases.
- `algebra::Reduction::Quotient` preserves direct division in numeric
  subexpressions, while symbolic division scales by a reciprocal. For
  example, `x*(3/10)` and `x*3/10` get coefficients one binary64 step
  apart. Review the latter rule only with a full solver replay. In a
  public LP, 256 changed bounds moved thousands of prices despite an
  unchanged matrix. Separate rounding fixed all seven affected power
  examples on both measures.

### Documented GAMS differences

These are comparisons with documentation. No proprietary runtime was
used. The first difference is intentional. The remaining cases follow
Python 0.6.4 pending review after 0.7.0.

- **Trailing blanks in labels.** The [label rules for GAMS programs](https://www.gams.com/latest/docs/UG_GAMSPrograms.html)
  ignore trailing blanks and retain leading ones. In
  `scalar s; s=sameas('a','a ');`, Rust returns 1 and Python returns 0.
  Keep this difference visible in parity. Literal `diag` operands retain
  their blanks. A range like `A*c` follows Python and spells `a,b,c`.

- **Compile-time text length.** The [dollar control options for
  `$setGlobal`](https://www.gams.com/latest/docs/UG_DollarControlOptions.html)
  limit the text to 255 characters. Generate the example with
  `"$setglobal a " + "x" * 256 + "\nscalar ok /1/; display ok;"`.
  Both engines accept it and display 1.
- **Stored zero in arithmetic.** The [extended arithmetic multiplication
  and division tables](https://www.gams.com/latest/docs/UG_Parameters.html)
  give ordinary zero for a finite nonzero number multiplied by EPS and
  for EPS divided by that number. With `scalar a,b; a=3*eps; b=eps/3;
  display a,b;` both engines retain EPS for both results. A dollar
  condition can observe the distinction. The project's feature notes
  report the same behavior for 55.2. Check that evidence before changing it.

## Observations

`target/release/ogrun [file.gms]` accepts source from a file or stdin.
`--json` reads a JSON object with `source` and optional `options`.
The parity driver uses a persistent `--batch` process with a fresh working
directory per job and a timeout. A feature gap has a separate `unsupported` key. A matching Python refusal
requires the actual diagnostic. The oracle saves all labels in entry order,
spelling, sparse fields in label order, model attributes except clocks,
displays, logs, solve statuses, primal and dual vectors, and output file
hashes. It snapshots the state before the first solve. Timing and solver
messages are not equality criteria. The comparator checks binary64 bits
until a solve and uses a relative tolerance of 1e-6 after that. No solution
will be called optimal without verifying the equations as written.

Reference artifacts are cached under `$WORK/oracle`. Use `--refresh` after
changing the reference schema, solver environment or fixtures. Each group
produces a JSON lines file outside git. Use `--only REGEX -vv` for one job.
Use `--trust-fixtures` only with trusted recorded test and tutorial jobs.
It enables arbitrary code in dedicated subprocesses, with separate oracle
caches. It never authorizes public programs. The default leaves those
jobs unmeasured. To opt in for the private group use `--trust-model`. Python-only tests,
programs parsed without run_source and child interpreters are outside this
recorder. The public group excludes model library copies as in corpus_sweep.
Do not interpret the elapsed time of refusals as a speedup.

## Verification and next steps

The model generator preserves source operations separately from collected
coefficients. The linear verifier rebuilds supported expressions over exact
rationals, checks the original and generated equations, bounds, integrality,
and LP stationarity, complementarity and gap. Optimality is also checked
over the shortest decimal inputs using rational elimination, bound
propagation and a checked LP relaxation. Strict MIP requests require a
feasible exact point. An unclosed strict gap yields integer-solution status
with only the independently proved bound. Like 0.6.3, the default tolerance
allows reliance on the solver's closed MIP bound in a sufficiently small
box. A change to a coefficient that matters within a
variable's bounds downgrades even an infeasibility claim, as in 0.6.3.
This is a first path. Full MIP confirmation, additional nonlinear functions,
minimum checks, built-in backends, scaling edge cases and the remaining
diagnostic differences still need work.

The first run with stricter certificates removed the seven overconfident
public MIP verdicts. Some were too conservative. The follow-up handles
additional constraints that become active during exact reconstruction.
Check the new sweep for remaining status and column-order differences.
Compile-time evaluation now reads declarations without running assignments.
Conditional directives, scoped and positional include arguments and nested
file origins are in place. All four Ghana runs pass the first compile-time embedded block.
Trusted callbacks read only the symbols they request. The host returns
writes for Rust to validate and install at the source position. The
entry grammar now defers set references in data, including products and
pairwise matches, until the declarations have been installed in order.
Compile-time echo writes feed includes. Runtime put blocks preserve raw
lines. Runtime embedded sections, pause and continue share the job's
compile-time Python namespace. Host writes stage a read-only domain view
and append new labels at runtime. Dedicated host startup is visible
in replay times and should be excluded from a core-only benchmark.
The explicit opt-in host runs external commands, tracks background jobs
and starts child models on the same Rust engine in separate directories
or namespaces. Without a trusted launcher, nested execution is refused.
Options now support symbol and field clearing, checked numeric values,
per-symbol display layouts and default solver resets. A reverse index for binary sets and parameters now constrains column
walks and conjunctions without reordering reductions. Large constant
field writes use a default plus exceptions at the reference threshold
of 100,000 tuples. Output and card restore the explicit records.
The preprocessor indexes jump targets per include and can inspect
prior declarations while an execution block is still open. Equation uses
establish variable domains before GDX reads. Model lists, including
replacement declarations between solves, now follow execution order.
Relation names bind their current key. Consecutive filtered axes can walk
the records of a relation directly, including nested subsets and more
than one independent relation. This brought a private postsolve reduction
below its 420 s timeout. All ten focused sparse speed cases match,
including the 16 million tuple model.

Model activity uses the folded symbolic tree before flattening sums for
derivatives. Linear terms retain their insertion order. Nonlinear
activities keep additive constants in the solve record and shift them
out of the equation fields. Recorded host inputs include wall time, CPU,
memory, date and now the generation and solver durations used by model
attributes. A replay must consume its entire sequence. Clock-dependent
outputs use the same comparison as other symbols. Live jobs sample their
own process clocks and memory on Linux and macOS.

The initial steel state matches bit for bit. The engine executes if, while, repeat, for, loop, break,
continue and abort. The second capture now includes host-wide loop budgets.
Execution-time GDX load, loadpoint, loaddc and unload support aliases,
projections, renames, field selection, domain filtering and atomic writes.
Changed files are hashed by both replays. Compressed byte identity is
open because the portable deflater can choose different encodings.
Compile-time GDX files, selection, explicit domains, merge, clear and
load order are wired through preprocessing. Replacement removes dependent
records transitively under $onMultiR. File declarations and put support
cursor movement, pages, numeric fields, headers, log destinations and
selected utilities. The compile checker enforces the common symbol namespace. Acronyms
work in data, expressions, put, mapval and binary exchange. Remaining
work includes host error positions, table defaults, OGDX and nonlinear
generation. The private
Python Ghana 2015–2050 baseline with scenario none completed in 241.67 s.
Use the private project copy and keep fixtures and observations outside git.

## Private parity

For the commands in this and the following section, `$WORK` refers
to the selected pin's data directory (`/data/workspace/engine/current`
for 0.6.4). The older workflow timings refer to the 0.6.3 checkout.

Run `python crates/parity/manage_capture.py --work "$WORK" --trust-model`
only with the trusted, separate project copy at `$WORK/manage`. The two
default scenarios are none and numtest for Ghana through 2050. Capture
uses the unchanged reference, recording the inputs to each invocation,
its first pre-solve snapshot, all solve records, final symbols and hashes
of changed files. Reuse these observations with
`python crates/parity/run.py --work "$WORK" manage --trust-model --timeout 420 --report`.
The runner redacts diagnostics in verbose mode. Its Python times exclude
writing the snapshots. The integrated comparison below also tests the
handoff of generated files between steps.

New private captures provide the same scratch name and implicit ZIP
member clock to the Python reference and the trusted Rust host. Explicit
member timestamps, XML, compression and all other file bytes are compared.
The runner also records the application’s tighter IPOPT settings. These
inputs do not affect the independent verifier's tolerances.

The complete controlled workflow at e7512ae matches all four invocations
and 114 solves under the harness rules, including all four exact pre-solve
snapshots and every changed file hash. Timings exclude comparison overhead.

| Invocation | Solves | Python s | Rust s |
| --- | ---: | ---: | ---: |
| 1 | 1 | 8.67 | 15.62 |
| 2 | 39 | 150.45 | 154.04 |
| 3 | 37 | 127.85 | 83.36 |
| 4 | 37 | 135.17 | 87.17 |
| Total | 114 | 422.15 | 340.19 |

The first two steps still cost more in Rust. Matching the annual solves
required reproducing the array operations in the Python derivative tape.
One difference in a sigmoid changed thousands of later entries. The
optional vector math library is needed for these results on this host.
The raw output files are compared by SHA256, even for near-zero values.

## Integrated workflow

Use a fresh private project copy at `$FLOW/manage` outside the repository.
The following command runs the original application with a local adapter
for native program execution, the application's existing checks and actual
GDX files from preceding invocations. It needs the complete trusted project.

```sh
python crates/parity/manage_replay.py --work "$FLOW" --trust-model --compare "$WORK/private/manage" --report
```

With `--compare`, only system and solve clock readings are replayed from
the recording, along with identical scratch and ZIP clock settings.
The runner checks source and host options and compares every full
observation, including file hashes. Without that flag it uses live clocks
and compact solve reports. The first live Rust run took 370.01 s and
the first Python run took 498.50 s with other work on the host. A second
pair of serial runs pinned to the same CPU took 533.59 s in Python and
328.93 s in Rust. Each completed all 114 solves. These numbers include
the application, use real clocks and depend on host load. They are
separate from the comparison above. The Rust run includes the sparse
assignment and prefix restrictions through 89a930f.

The adapter runs serially, requires the native libraries and uses a shorter
failure explanation. It uses the original application checks. Progress
callbacks, custom solve wrappers and general project support need more
work. The MCP solver now uses a scaled semismooth Newton iteration
and sparse elimination. It can minimize the complementarity gap with
IPOPT and refine the active bounds. Both paths check complementarity in
the original equations before returning optimal status.

Steel passes the full comparison for all 29 scenarios. It took 34.30 s
against 47.47 s Python. An additional strict replay matched every
binary64 value, the 28 built-in solves, one IPOPT solve, all CSV hashes
and the GDX hash. Sparse pivot selection depends on the order in which
the reference visits sets of row indices. Reported marginals can be
smaller than 1e-36, so decimal interval midpoints matter too. The engine
evaluates those at 40 and 128 decimal digits on supported expressions.
The original-row certificate is independent of the reported midpoint.

The steel replay separately matches results.csv against the 175 published
percentages supplied with the pinned project. Both engines have the same
deviations from those targets. See the note under [PARITY.md](PARITY.md).
CNS can now solve the equality rows in free variables and check the
original equations, inequalities and bounds. Automatic selection spends
the remaining iteration and time budgets on this fallback after IPOPT.
The built-in simplex uses a two-phase tableau with scaling and rational
fallback for small models. Exact primal, dual and improving-ray checks
protect verdicts on badly scaled LPs. For MIPs a best-bound queue splits
fractional variables. An improving relaxation ray still requires a
separate integer feasibility solve and an exact base point. All 110
generated programs that needed branch and bound now match through the
end of execution. Remaining differences include solver status, iteration
counts and nonlinear verification. Field declaration data include attribute groups, deferred set references
and inferred domains. The first sweep exposed 45 pre-solve differences
where equation declaration defaults interact with file loads. The pinned replay with the
load fix matched every case in that group. The OGDX reader validates
the whole document and maps selected acronyms on demand. The writer
preserves the distinction between absent fields and explicit defaults.
All nine recorded scenario override jobs now match. Keep a separate
copy of the release binary for each ongoing replay. Variable and equation tables share attribute validation with slash
data. Implicit set declarations now retain the columns that fill them
across later data and work with tuple domains. The replay includes dependency order for implicit domain loads and
model-specific solver substitutions. Native HiGHS can also follow
the SciPy linprog and milp conventions. It does not import SciPy, so
differences with the HiGHS version in SciPy remain possible. Negative
LP claims now require an independent certificate. Integer solves check
rounded switches and retry large bounds using remaining budgets.
The full replay at 7718aee recovered the zero node limit and changed
coefficient cases. It lost no earlier matches. Gamma, loggamma, errorf,
binomial, signed powers and two-argument arctangents now use separate
scalar, derivative and outward verification paths. Linear certificates
also compare irrational coefficients independently of the solution.
The sparse sum merge at 64bea5f preserves all 1,207 focused outcomes.
Its separate calibration replay matched the complete observation in
6.87 s vs 8.67 s for Python with concurrent workloads. End-to-end
comparisons above are still from the earlier builds. At 68ddd48 the
full replay gained 337 matches with no regressions. Cancelled and
fixed rows are checked before their bounds are discarded. Constant
objectives use an equation solve and recover the original marginals,
sharing iteration limits with a possible retry. Infinite bounds,
indexed extrema and undefined free-row levels have dedicated tests.
At c5ae3ba the recorded jobs gained 446 matches without losing any.
The front end now checks declared domains and literal membership in
source order, equation definitions, model lists and embedded tuple data.
It accepts delimited tables and uses separate compile-time arithmetic.
Decimal retries and outward slope midpoints resolved the remaining
generated MCP differences. All 1,014 generated MCPs match. Smooth
logarithms and reciprocals have derivative and interval implementations.
A zero multiplier is removable only when both the exact and collected
forms vanish. The subsequent nonlinear merge compares the
original and collected operations to the compiled graph. It checks losses
over the full bounds, limits ordinary rounding to the neighborhood only
for a local solution, and tracks separate copies of the same term.
A focused replay gained 457 matches out of 2,364 cases without losses.
The complete replay at cf37c7e gained 489 matches and lost 29.
b8f6b71 recovered those 29 eliminated constant rows under holdFixed.
The asynchronous engine snapshots each generated problem on submission,
executes bounded jobs, projects collections into active expressions and
joins outstanding workers at exit. Completion order and clock reads can
differ for independent solves. A focused 922-job replay gained 91
matches with no losses. The integrated cf37c7e Ghana rerun matched
all four invocations and 114 solves including output hashes, with
321.58 s of engine time and 422.15 s of Python time on the shared host.

At 808492a a directed sign check precedes removal of a numeric condition
and preserves arithmetic in variable ranges. All 60 MCP overclaims in
the previous audit disappeared. The 921-job replay gained 30 exact
matches with no losses. Remaining known test overclaims concern
unbounded descent and interrupted local searches. The new archive at
e1f53d87 changes a public RMINLP refusal to a confirmed optimum.
The third solve there is still unsupported.

Use separate work directories for each Python pin. Set
`OPENGAMS_REFERENCE_ROOT` to a clean git archive of the reference and
`OPENGAMS_REFERENCE_COMMIT` to its full commit ID. The harness verifies a
fingerprint of the package, tests, tutorials and public runner and refuses
a mismatched cache even with `--refresh`. Old unmarked captures belong to
719404a. The new discovery ran 2,174 tests with 58 skips and yielded
14,870 distinct jobs. The new private recording completed in 420.49 s of measured Python time.
Keep this recording separate from the previous 0.6.3 workflow. The GDX writer now emits the
0.6.4 producer string. Scaled additive constants affect reported equation
levels while the solver uses its original shift. MCP prices of unmatched
columns follow declaration and label order. An undefined initial evaluation
leaves no spurious iterate, and unknown errors now use status 12. Keep diagnostic and numerical proof gaps visible in both
comparisons. Timing claims need an uncontended repeat.

## Reference switch and nonlinear search

The 0.6.4 capture ran 2,174 tests with 58 skips. It yielded 14,870
distinct jobs. Replaying all 14,773 older inputs with the original
cf37c7e binary isolates the reference change. Exact matches went from
12,892 on 0.6.3 to 9,985 on 0.6.4. The new comparison counted 11,177
user matches and one other verified optimum on this frozen binary.
81 runs had a wrong claim. Most of these are old MCP and asynchronous
failures corrected since cf37c7e. All 6,450 paired pre-solve states
matched. Changes include unavailable objectives, GDX producer strings,
unknown error status and fixed-integer pricing. Keep the two caches apart.

Explicit auglag runs natively and verifies both expression trees.
IPOPT confirmations preserve tiny bound distances. A tiny objective
can supply a starting point for a separately scaled confirmation but
cannot produce an optimum on its own. Of 299 captured explicit jobs,
293 matched the original metric on 0.6.4 with no flagged solve claims.
Automatic second attempts, independent nonlinear refinement, MINLP and
the automatic pricing of fixed integer solutions still need integration.
The first new tables are from the release built at 2acc0b6 and will
be refreshed after those changes. The new random differences include
393 jobs with changed prices or price availability.

## Automatic nonlinear solver

A small problem with weak local curvature or a kink now gets a second
search within the original time and iteration limits. A better feasible
point refutes a proposed optimum even if the second search runs out of
iterations. The 15- and 25-iteration cases return the same interrupted
points as Python. For a nearly flat slope, an independently verified
descent can also refute the optimum outside the local dual bound.

The 561-job targeted run matched 439 cases and cleared all six wrong
claims listed in the 2acc0b6 report. This is a focused result pending
the next full sweep. One tiny linear objective still requires a scaled
proof of unboundedness. The current result withholds optimality there.
The recording harness now frees the solver process before decoding
large MANAGE observations to reduce simultaneous memory use.

## Public replay on 0.6.4

The d84e88d replay matched 218/304 programs on the original metric
and 224/304 for users. 95 of the original matches ran successfully.
All 141 paired pre-solve states matched. The 286 audited jobs showed
no unsupported success claims. 17 were still awaiting an observation,
one Rust run timed out during host memory pressure, and 19 had a Rust
feature gap. Among 44 user-visible differences, 28 concerned reduced
costs and six concerned MIP bounds. Repeat the affected jobs and the
timings before comparing speeds. Never use execution flags for public
programs.

Both synchronous and queued discrete solves price the fixed incumbent
with the remaining time. An independent comparison on the pricing branch
recovered the 393 random price differences. The first combined 889-job
MIP and linear proof check had 790 original matches, 94 differences and
five gaps with no flagged solve claims. See the interface note above
for missing prices and the next full report for the integrated counts.

## Mixed-integer nonlinear solver

Native MINLP and MIQCP support includes propagation, relaxations,
branching and independent incumbent checks. A numerical local candidate
can guide the search without certifying a minimum or a bound. The current
combined targeted run had 372 exact matches in 497 jobs, 92 differences
and 33 feature gaps. No flagged claims occurred in that slice.
The workspace check passed 441 engine tests, 12 native tests and 40
harness tests including pricing of a binary incumbent with a free row.

The first complete Ghana comparison against 0.6.4 used d84e88d with
the 0cf3990 subset update now in 9bbff83. Two of four invocations
matched fully. Both scenarios diverged before their first solves and
in their file hashes. All 114 solves finished with zero flagged claims.
The scenario label regression and its fix are described below.


## Options and data exchange

The runtime can project and match sets, clear records, declare and load,
and stage compile-time GDX exports. Assignments validate scales before
mutating any record. Embedded dimension hints and put file controls go
through the existing host and I/O restrictions. After merging this work,
1,273 of 1,278 targeted inputs matched exactly, four differed in Connect
diagnostics and one reached the parser depth limit. The broader workspace
check passed 477 engine tests, 12 native tests and 40 harness tests.


## Independent saddle check

The augmented Lagrangian search samples 32 axes plus diagonals. In
a separate 40-variable example minimizing the sum of squares less
twice the last square, the diagonals curve up but the last axis
curves down. Python 0.6.4 and the earlier Rust build both accepted
zero. Rust now withholds the minimum after finding two downhill steps
on an unsampled axis and verifying feasibility. The positive control
still passes. This deliberate safety difference is outside the corpus.

The additional checks share the time limit. A release replay of
c76fe038d9ed now returns the same resource interruption and iterate
as the reference. The full replay at 101fc49 matched 13,574 exactly and
14,178 for users in 14,870 tests. All 6,513 paired pre-solve states
matched exactly and no incorrect solve claims were found. One more
interrupted incumbent was feasible. The library now matches
7/7 exactly, the tutorials 6/7 exactly and 7/7 for users, and the
random stream 4,931/5,000 exactly and 4,996/5,000 for users.
The workspace check passed 478 engine, 12 native and 40 harness tests.


## Exact price correction

The bound search corrects candidate duals on the original decimal rows.
A candidate basis is only a hint. Every reported bound uses valid
multipliers over the entire box, rounded outward. An optimal HiGHS status
without a primal can trigger a single LP retry without presolve under the
remaining limits. The combined check passed 483 engine, 12 native and 40
harness tests. A targeted replay matched 804 of 881 jobs exactly with 73
differences, four gaps and no flagged claims. The full public and test
rows still precede these changes.

## Scenario label regression

Literals in a built-in `sameas` used as a loop or aggregate domain are
comparisons. Interning them during parsing let a subsequent `execute_load`
accept wildcard records outside the program universe. The parser now
distinguishes those calls from declared symbols. The integrated replay
of d87906c against 0.6.4 restored 4/4 exact and user matches. All 114
solves, every pre-solve state and all generated files matched. The
workflow ran in a clean private copy with its own earlier outputs.
The four engine calls took 243.21 s in Rust and 420.49 s in Python.
The 39-solve baseline took 100.85 s and 159.45 s respectively. These
are shared-host measurements with controlled clock and heap inputs.
The wall time of 381.51 s for the Rust replay includes the application,
recording and comparison. Time the uninstrumented workflow separately.

The targeted replay passed 3,394 of 3,418 exactly with 22 differences,
two feature gaps and no flagged claims. The workspace passed 489 engine,
12 native and 40 harness tests.

## Sparse local descent checks

Remove isolated positively curved coordinates before factoring the tangent
system. When the remaining matrix would exceed the reference cap, probe the
least diagonal curvature and a spread of free coordinates. Large problems
still need inertia evidence or successful returning restarts. The dense
restoration limit is checked before allocation.

All eight previously blocked public programs now finish, four match the
user criterion and four have differences in levels or reduced costs.
None matches the stricter column and none has a wrong claim. A focused
994-test replay recorded 726 exact matches and 785 user matches, with zero
wrong claims. The full public row awaits a complete replay.

## Integer costs and nonlinear refusals

The integer cost change in 1e56da4 retries a strict MIP only after an
infeasible returned point. Equality chains can recover a rounded integer
cost but still require an independent bound. Integrated checks passed 1,052
of 1,127 for users with one separate alternate optimum and no wrong claims.
The 13 affected public jobs matched four for users with zero wrong claims.

Nonlinear rejection now retains the iterate, accounts for a separate
symbolic unboundedness proof and lets the automatic solver try a second
search within the original limits. The final coefficient verdict cannot
be reversed by a retry. The alternate point passes the original and
collected equations plus a separate audit of the compiled coefficients.
This caught four instances of a rounded factor inside a square in the
development build. A tiny objective still needs a scaled check before
any alternate optimality claim. The 215-job targeted replay gained
94 user matches without a loss and recorded zero wrong claims. Workspace
checks include 500 engine, 12 native and 40 harness tests. Rerun the
complete corpus after the objective scaling pass.

## Small objective units

Objective scaling now uses the largest slope per relative step at the
start, the candidate and a nearby point. Changing units also rescales
objective bounds, the starting point and the other rows’ multipliers.
After the retry, restore the original units and repeat the original and
collected equation checks. The independent solver still uses binary
powers for its separate confirmation. An extremely flat nonzero slope
below the supported range remains an explicit gap.

At ad13407's retry stage, a focused public release run matched five of
the six blocked nonlinear programs for users and four exactly. Including
the objective changes, the 3,138-job test slice matched 2,551 exactly
and 2,841 for users. This gained 159 user matches over the previous
full replay with no losses or incorrect solve claims. Full rows are
updated only by complete replays.

## Nonlinear primal verification

The shared row check uses only this row's gradient. Relative tolerance
requires room to move in the direction that repairs the residual. Beyond
the absolute bound tolerance a point must pass a second check on the
bound itself. Cancellation at large terms triggers the outward math
library check in addition to the written and collected expression checks.
Both solvers translate large fixed offsets before search, recheck after
restoring coordinates and retain the original marginals.

An initial attempt to retain failed iterates allowed an independent
retry to claim a solution on a different set of coefficients. Regression
tests cover a rounded square with and without a further free direction.
A failed restart no longer erases a disagreement about feasibility.
The final 3,249-program replay gained 98 user matches over f6665e3
(3,049 total), with no lost user matches or wrong claims. Three of the
last four random disagreements matched. The table still records complete
sweeps only.

## Integer bounds and random replay

All 5,000 random seeds now match the 0.6.4 reference exactly, including
all 5,000 pre-solve states. Rust took 3.39 s and Python 16.16 s.
For a small integer problem whose first relaxation bound is inconclusive,
`proof/certificate/projection.rs` projects out continuous variables with
exact arithmetic and excludes strictly better integer slices. Budget
exhaustion leaves the claim unproven. Independent variable bounds can
also give an exact witness at an attained endpoint. Feasibility still
requires both the original and the generated problem.

A separate set of 922 repository cases gained seven user matches over
f6665e3 with none lost. It had 847 exact, 893 user matches, one other
optimum and no wrong claims. The full tests row still uses f6665e3.

## Typed sparse assignments

Independent indexed sums bind their key slots once per statement and
preserve the ordered sparse walk. A singleton binding is read again for
each execution. The ordinary evaluator handles rebinding, unproven domains
and unsupported expressions. Of 2,826 selected repository cases, 2,809
matched both measures, none lost a user match and none had a wrong claim.

## Equation generation

Generation now resolves ordinary parameter and field keys once per
generation and streams independent relations through ordered, bound
frames. Sums preserve operand order. A field lookup sees pending grid
updates. Mixed sparse restrictions and unproven bindings retain the
general walk, including its diagnostics. All 911 selected equation and
domain cases matched both measures, with no wrong claims.

## Native solver workers

With the same HiGHS library, forcing a single worker on the Python
side reproduced three different MIP solutions returned by the original
bridge. Allowing two cores on the Rust side reproduced the recorded
Python values on all three. One other public search still took another
path at solve 117. The controlled two-core replay matched all 5,000
random programs on both measures. All 893 previous user matches on
the 922 integer and proof cases remained, with zero wrong claims.
The 304-program row above still describes ad13407.

## Sparse guard recheck

Set guards can stop at the first qualifying tuple when every term is
a validated membership test. Numeric sums retain ordered addition.
A parameter range larger than the current axis now returns to the
ordinary domain walker. Both paths discard partial local results before
fallback. All 1,089 focused jobs matched on both measures. The 20.97 s
Rust total versus 2.74 s Python includes isolated Python host startup in
the data-route tests. Earlier Rust runs already showed that cost.
