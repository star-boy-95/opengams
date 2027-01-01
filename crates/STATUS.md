# Rust engine handoff

The Rust engine runs a GAMS program from source text to results. It has been
the default since 0.8.0 and was optional in 0.7. The Python engine stays the
reference and takes over where Rust cannot run a program. The reference is
pinned at a0c8d555, the Python engine of OpenGAMS 0.7.3.

Current counts are in [PARITY.md](PARITY.md), written by complete replays
only. The remaining differences and their verdicts are listed there under
Remaining differences. Progress by date stays in the git history.
The test `solution_checks` holds reviewed models with a known answer. A wrong
verdict on one of them fails the build.

To continue, read Build and test, then Harness, then Design notes for the
area you touch. Before a push run `sh crates/check.sh` and a focused
replay of the area. Before a table update run the complete replay.

## Build and test

Use Rust stable with the wasm32-unknown-unknown target and Python 3.12
with the solver extras. Run from the repository root.

```sh
cargo build --locked --release
sh crates/check.sh
python crates/parity/run.py --work "$WORK/current" --cache "$CACHE" library tutorials tests random random-review models ordinary cge listings public steel --public-recheck crates/parity/public-recheck.txt --trust-fixtures --timeout 180 --jobs 4 --report
```

`--jobs` replays several inputs at once and keeps the input order. Use
one job when measuring times. Programs with a time limit or a parallel
MIP search can take another path on a busy host, so repeat a difference
alone before blaming a change.

On the development host use `WORK=/data/workspace/engine`,
`CACHE=/data/workspace/zcode/corpus-cache`, activate `$WORK/venv`,
source the pin of the verified 0.7.3 archive as `$WORK/ref073b/half.sh` does,
and set `TMPDIR=$WORK/tmp`, `PYTHONDONTWRITEBYTECODE=1`,
`PYTHONHASHSEED=0`, `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1`.
For native HiGHS testing export
`OPENGAMS_HIGHS_DIR=$WORK/highs-corrected-2` before building. It holds
HiGHS 1.16.1 built from source with the two corrections that
`packages/opengams-fast/build.py` applies, as in the released packages.
`$WORK/highs` holds the unmodified library from the upstream 1.16.1 x86_64
Linux static MIT archive (SHA256
`c642f5d8115eed942be9a94f625eef05469a36a7bb93aeb7fb428a55bd906f5f`,
unpacked with one leading directory removed); an engine built with it still
has both faults. This is the same ae2dc9e revision as the reference highspy. It uses 32-bit HighsInt, libstdc++
and zlib. Omitting the variable builds a solver-unavailable adapter.
To enable the native IPOPT tests on this host also export
`OPENGAMS_IPOPT_LIB=$WORK/venv/lib/python3.12/site-packages/opengams_ipopt/_libs/libipopt.so.3`.
The native Unix bridge opens this library only on demand. Supply an
absolute path to an ABI-compatible shared object with 32-bit indices and
double numbers. The 3.14.20 wheel passes primal, multiplier and iteration
limit checks. The C boundary returns unverified candidates.
The native adapter can use an optional [vector math library](opengams-native/README.md)
for float64 arrays. On this host set `OPENGAMS_SVML_DIR=$WORK/vector`
before building to enable it. All recorded replays use it. The portable
engine builds with `--no-default-features`.

To start elsewhere, make a private
work directory, run the library, tutorial and random groups without a
cache, and use the pinned cache of scripts/corpus_sweep.py for public and
steel. To record tests, export the absolute path of this checkout as
`ENGINE`, extract `git archive 0e34ef86` into an empty directory outside
the checkout, and set the pin variables above. From the archive run
`python "$ENGINE/crates/parity/capture.py" "$WORK/current/cases"`
with a dedicated empty temporary directory. Replays use the package
from that archive. Do not commit any jobs,
fixtures, observations or MANAGE data.

## Harness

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

## Private MANAGE replay

The project is private. Keep the copy, recordings and logs outside git in
directories with mode 0700, and publish only aggregate counts and times.

Record the reference once with
`python crates/parity/manage_capture.py --work "$WORK" --trust-model`
from a trusted copy at `$WORK/manage`. Then run the integrated workflow
on a fresh copy at `$FLOW/manage`:

```sh
python crates/parity/manage_replay.py --work "$FLOW" --trust-model --compare "$WORK/private/manage"
```

It runs the original application with native program execution, so later
steps read the files Rust wrote. With `--compare` the recorded clock and
memory readings, scratch name and ZIP times are supplied to Rust, and
every observation, pre-solve state and output hash is compared. Without
it the run uses live clocks and compact reports. `--report` updates the
MANAGE row of the table and requires `$WORK/private/manage`.
The comparison needs several GB of memory for the decoded snapshots.
`run.py manage --trust-model` replays the four programs separately with
recorded inputs. It does not test the handoff of files between steps.

## Interfaces

- Call `opengams_engine::run(&Job { source, options })` once per program.
  The return type is `serde_json::Value`. `ogrun --json` accepts the same
  job on stdin. Stage input files in a per-job working directory, set
  `filename` for diagnostics, and specify a confined `io_root`. Set
  `allow_file_io=false` for restricted jobs. External code is off by
  default. Enabling it requires an explicitly supplied `host::Host`.
- With `undo` a job runs in the model's own directory. If it proves
  unsupported before the first host request, it takes back its file
  changes and sets `restart` in the reply. Later gaps leave the files.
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
  postfix instructions. Its `state.order` lists the names of each table
  in the order of declaration, since the tables themselves are sorted by
  name. `summary` omits symbol tables and returns reports,
  `log` and `values_read`. Files remain in the job directory.
- `host_solvers` names solvers that only the host has installed, such as
  `["scip", "glpk"]`. A solve that asks for one is `unsupported`, so the
  host can run the program. Without it, the engine substitutes or refuses
  them like the reference without these packages.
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

## Design notes

Things that are easy to break and not obvious from one file:

- Verification evaluates the source instructions and the compiled graph
  with 448-bit directed rounding. A discarded variable must cancel
  exactly or pass a bound over its declared domain. An undefined
  interval cannot certify a point.
- Verification compares three forms of a row: the source expression, the
  collected row and the compiled graph. The generator keeps source
  operations apart from collected coefficients. Reusing the generated
  term order for verification accepts a wrong case after a parameter
  fills up, so the order is chosen again from current data.
- An optimal status always needs an independent check. A retry in other
  units or with another solver only proposes a point. Every test runs
  again in the original units. A verdict reached on different
  coefficients cannot be reversed by a retry (`Attempt::Disputed`).
- `nonlinear/newton.rs` runs before IPOPT and the search for an MCP, but
  their solution stands if they find one: with several solutions Newton's
  steps often end at another one (7 % of random systems), and a program
  must not get another equilibrium with a new version. Do not use its
  digits either: 1e-10 in the start of the next solve can lead to another
  solution there (19 of 1,700 solves of the CGE models). It takes systems
  with at least as many equations as free columns and only proposes points. The length of the next simplified step, not the
  residual, judges a trial point. Do not give up on short steps early:
  three steps below 1e-3 in a row are normal far from the root. It gets at
  most a quarter of `reslim` and `iterlim`. The solvers after it get the
  rest of the time and all iterations, so that they take the same way as
  without it. Below 100 iterations only the start is checked. A program that
  names `ipopt` or `mcp` skips all of it.
- `nonlinear/dependent.rs`: with dependent equations (accounting matrices)
  the end of an IPOPT run depends on the BLAS kernel of the processor, not
  on threads or load. Where IPOPT does not notice the dependence, its
  prices grow to 1e14 and it stops at a wrong point, which the check
  refuses, or it uses up its iterations. A second search leaves the
  dependent equations out: `following` finds them, and IPOPT gets the others.
  Never set its own option `dependency_detector`: IPOPT 3.14 then writes
  outside its arrays in some models. The point counts at once if the model is linear but for a sum of convex functions of
  one column each, and otherwise only if no other solver confirmed one. To test
  this on one computer, set `OPENBLAS_CORETYPE` to `Haswell` (AVX2),
  `SkylakeX` (AVX-512), `Sandybridge` and `Nehalem`. Open: a program that
  names `ipopt`, where the first run uses up `iterlim` itself.
- `nonlinear/local/isolated.rs` can only take a confirmed NLP optimum
  back, never confirm one. It asks whether other solutions meet at the
  point, if there are enough equations for all free columns. Looking at the
  rows one by one is not enough: in `s =e= x*y; s =e= 0` the slope of `s`
  hides that those of `x*y` vanish. So a step that all slopes together
  leave free must change the rows as the slopes tell. If it does not, only
  the proof that the point is isolated keeps the verdict.
- `nonlinear/exact.rs` ends every NLP with an objective: Newton's method on
  slopes, prices and active bounds from the point of the solver, in units
  that balance the matrix. The unit of a column or price is its size over the
  root of its weight in the objective. One factor for all would hide the
  curvature of late periods. If that finds nothing, IPOPT searches in these
  units (`again`). A point of its own passes `verify` in the units of the
  model, or in own units (`own`: powers of two, so it is the same model to
  the last bit) and then `stated`, which checks the rows and coefficients of
  the model as written. Four rules there each stand for tests that failed
  without them:
  - A row counts by its own terms. Otherwise `x*y =e= 0` holds at 1e-9.
  - If no solver has accepted the point, one flat direction is one too many.
  - Prices that still move and yet carry a slope belong to no optimum
    (`runs_off`): solutions meet there.
  - A verdict in the units of the model does not count if the objective is
    tiny there. All its slopes are below the tolerances.
  These keep the search itself honest:
  - It does not end while the levels still move and a step helps, however
    short: in a curved valley every step is as short as rounding.
  - What rounding can hide in the objective must be below 1e-6. Only the
    levels count there. Prices of dependent rows drift without end, so the
    first point at which the search could have ended is the one that stays.
  - What is below 1e-16 of the largest quantity in balanced units is 0.
    Without this, costs that vanish at the optimum are never settled.
  - Of several equally good points the first one stays (`Found::idle`). A
    level is kept only if its slope at the new point is 0 beside the terms
    of the slope. In balanced units a small slope looks like none.
  - Quantities that only a report asks for (`Report`) stay out and are
    computed at the end. The prices of their rows are 0, solvers leave 1e-15
    there, and units made of that stop the search in climate models. The
    slope of the column must be a number: one that vanishes at the optimum
    says nothing about the price. To tell constant slopes, every column moves
    by its own factor. A ratio of prices is constant if both grow alike.
  - A search that shrinks its full steps only by a constant factor ends
    after 40 of them (`ENDLESS`), and no second one starts.
  - A point that no solver has accepted is not confirmed if the start of
    the user is feasible and better (`falls_short`).
  - A search from the start of the user comes last. In a curve fit it can
    lead to a much worse optimum than the other solvers find. It counts
    early only if it ends beside the start (`beside_start`), like an economy
    that starts in its base year.
  - If the exact point fails the check, but only defined quantities without
    curvature differ from the accepted point, and by less than 1e-9, the
    verdict stays with the exact point, provided `stated` holds there. A
    cost that ends at 0 is such a quantity.
  - `own` divides every row by its size, large ones too, so that the verdict
    is the same whatever the unit. Only the row with the objective keeps its
    scale. A level that rounding leaves instead of 0, below 64 units in the
    last place of the other terms of its rows, gets their unit, if the column
    is linear everywhere. Under a root 1e-13 may be wrong for 4e-10.
    Otherwise it would be a quantity of its own with a missed equation.
- `newton::unmet` withdraws status 2 where a row is off by a thousandth of
  its own terms. How far the point leaves its bounds shows the noise of the
  solver. Levels within 10 times that noise of a bound count as on it, and
  a row must be missed there as well. Otherwise empty flows of a pooling
  model at -1e-8 cost a right verdict. At a bound other than 0 the level must
  also agree with it to a thousandth, or the noise of a large flow excuses a
  small quantity.
- With a fixed objective `exact::refined` withdraws nothing. `sharp` has the
  last word after every route that calls it: `searched` in `restart.rs`,
  `solve_auglag`, and the attempts of `dependent.rs` with a check of their own.
- A model with several optima can end at another one than in 0.7.3, better or
  worse. An exact point beside the first one of IPOPT is confirmed at once,
  where the check used to refuse it and a further search went elsewhere.
- The order of the searches in `optimize`: IPOPT stops after 3000 iterations
  or 80 % of the time for `exact::proven` and the table search, and then
  repeats its path from the start. Going on from the interrupted point loses
  its proof that a table is infeasible. The iterations of the first path
  do not count twice. Only quadratic models go on from
  there: a repeated path uses up their iterations. IPOPT also stops with
  `AT_ROUNDING` where levels of 1e10 have no more digits to meet a tolerance
  of 1e-9.
- The sparse proof in own units comes before the dense search for descent,
  which takes 20 s for 300 periods. Above 2000 rows or columns no dense
  search follows a regular end of the solver, so there is nothing to put off.
- The check of a CNS lets a row with zero slopes pass by its absolute
  value. Before a start or a Newton point goes there, its residuals must be
  small relative to the slopes. Otherwise `sqr(x) =e= -1e-8` is solved at 0.
- `mcp/sparse.rs` must keep its pivot order and every rounding, because
  the reference has the same elimination.
- Small objective units: `ObjectiveScale` rescales objective bounds, the
  start and the multipliers too. A plateau below 1e-100 per relative step
  is left only by a line search in one variable. Otherwise the engine
  reports a gap.
- LP optima, infeasibility and rays are certified on exact rationals with
  outward source intervals. Integer claims need a feasible exact point
  and a closed or independently proved bound.
- Steel and MANAGE need the operation order of the reference: array
  powers, logarithms and exponentials from the vector library, order of
  row index sets in pivoting, and interval midpoints at 40 and 128
  digits. One difference in a sigmoid changes thousands of later entries.
- Literals inside `sameas` in a loop or aggregate domain are comparisons.
  Interning them adds labels to the universe and lets a later
  `execute_load` accept foreign records.
- Sparse walks and the sorted fast paths must return to the ordinary
  domain walker, discarding partial results, when a binding, a domain or
  an expression is not covered. That walker owns the diagnostics.
- Set guards may stop at the first qualifying tuple only when every term
  is a checked membership test. Numeric sums keep the ordered addition.
- Asynchronous jobs snapshot the problem on submission, project the
  collected result into the active expressions and join at exit.
- HiGHS takes its worker count from the process affinity. A MIP can end
  on another incumbent with another number of cores.
- Integer programs price the fixed incumbent with the remaining time.
- Parser, numeric, logical and symbolic operator runs work without
  recursion down the left side. Near the recursion limit of Python the
  engine reports a gap when it cannot tell whether Python accepts a job.

## Economic models

The `models` group comes from an independent review with the programs of
an economist: 41 written models (`parity/models/programs`), 32 small ones
for single faults, 1,922 pairs of statements without the semicolon between
them, and random programs with fixed seeds in twelve shapes
(`parity/economic_models.py`). These cover arithmetic with sparse data,
display layouts, tables, GDX, directives, CGE models, models in large
units, scenario loops, small integer models and typing mistakes in the
written models. The observations of Python are cached, so a later replay
takes about a minute. The group compares the state, the solves and the
files, but not the listing.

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

- **Descent on one axis among many.** Auglag sampled 32 axes and the
  diagonals. For a sum of 40 squares less twice the last square, Python
  accepts zero. Rust finds the downhill axis and withholds the minimum.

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

## Verdicts added in 0.8.0

Each of these can only take a verdict back or send the search on. The Python
engine does not have them.

- **Solutions that meet** (`nonlinear/local/isolated.rs`). At the origin of
  `x*y =e= 0` two branches of solutions meet, and a better point can lie on
  either. The slopes cannot see that. An optimum there needs a proof that the
  equations leave no other point in a small box, or a step along the slopes that
  a correction can take back to the equations. The step grows from 1e-2 to 1e6
  times a column until the rows leave their slopes: over a short step a cubic
  term, or `x*y/1e6` in a model in thousands, is too small to see, and a wrong
  point would pass. A step of 1e-4 alone therefore proves nothing. Some right
  optima where a product is written twice still end as 7/4.
- **Tiny values** (`newton::rough`). An MCP, CNS or NLP without an objective
  is refined after the solver stops. If an equation is still wrong by more than
  1e-3 of its own terms, there is no verdict. A larger term in the same row can
  hide the error. An NLP with an objective is covered as well, including its
  inequalities (`newton::unmet`), unless `exact.rs` confirms the point.
  Users are told in `docs/FEATURE_SUPPORT.md`.
- **Integer models** (`integer_verdict` in `certificate.rs`). If the own proof
  of a small model fails with the default gap, the result is an integer
  solution (8) and no longer the word of HiGHS. Above 250 rows or columns, or
  if a limit stops the proof, HiGHS counts, as in Python.
- **Saddle points with `auglag`.** A search over the free directions replaces the
  sample. It also tries each pair of columns that share a term, in units of
  their ranges. Above 2,000 columns, or if the time runs out, the old check
  decides and the message says so.

## Path to a single engine

The [transition plan](https://github.com/star-boy-95/opengams/issues/184)
made Rust the default in 0.8.0. Python still runs a program that names SCIP,
GLPK, Bonmin or a solver added in Python, and any program on a computer
without a Rust package. Before Python can go, account for every public
difference and keep zero wrong solve claims.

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

## Left for a later release

New features and speed are frozen for 0.8.0. Not in it:

- The rounding check of a local optimum (`proof/quadratic/effect.rs`) also
  accepts very small boxes. Shrink the limit with the box or bound the error
  of the slope. No wrong verdict is known, see the attacks in the git history.
- A withheld unbounded model of the built-in solver can report solver status 1
  instead of 4 (`a0068b3f0b31`).
- Confirm more models with rounded coefficients, and leave IPOPT more
  iterations under a low `iterlim`. See Remaining differences in PARITY.md.
- `m.iterlim = 0` on a linear model stops with an unsupported termination
  status of HiGHS.
- `solve ... using lp` on a model made with `/all - f/` can name another solver
  than Python.
- Speed: compile `sameas` and `ord`, a cheaper first bound for the interval
  check of square systems, a before and after time on a quiet machine. Very
  small programs take 1 % more instructions than before the speed work.
- Listing: state the reason of a nonlinear solve (SOLVER MESSAGE), then compare
  the listing of the `models` group too.
- Refuse `4*not(x)`. Do not record the arguments of an unknown function in code
  that never runs as labels. Both are finished on a local branch of the helper.
- Which of two errors comes first, and files written before an error.
- Find out why `f784e3ca` (public) ends at another point with one thread too.
- In a linear model with data near 1e200 or 1e-200, Rust can withhold an
  optimum that Python confirms (about 12 of 15,000 random programs, all with such
  data).
- A symbol that never gets a value: Rust reports it at the first statement that
  reads it, Python sometimes at a later one or not at all.
- `-x(i)` with `x = NA` gives `NA` instead of `UNDF`. When a sum ends in INF, NA
  or UNDF, Python walks it a second time and draws its random numbers twice.
- A build without HiGHS can end at a worse point for an objective near 1e-9.
  It then reports 8 with a true bound.
- Two functions evaluate expressions with infinite parts in nearly the same way
  (`proof/constants.rs`, `generate/infinite.rs`). Keep one.
- The OptKnock programs (public) take about twice Python's recorded time.
- The 12 public programs without a Python result: compare with the output that
  their authors published.
