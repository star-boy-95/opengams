# Rust engine handoff

The default interpreter and all Python packages are still OpenGAMS 0.6.3.
This branch is experimental. The first complete source-to-results path
matches all five LP and MIP library programs. The engine owns its parser,
interned labels, sparse records, indexed statements and generated rows.
HiGHS runs through a small native boundary. The harness compares all
symbols, diagnostics, solve records and displays. See [PARITY.md](PARITY.md)
for full counts, including gaps and unsuccessful comparisons.

The reference capture ran 2,136 tests with 58 skips and yielded 14,773 unique
jobs. 9,077 currently match, of which 6,564 completed without a refusal.
1,431 opt-in fixtures now have reference observations. Five others timed out. The 5,000 generated programs
have identical pre-solve snapshots. 3,847 match through termination,
including 1,464 matching refusals. The group has 167 differences. The
latest test replay reached 6,210 matching pre-solve states in 6,210
comparable programs. The 6,564 matching test successes took 54.43 s
Python and 50.94 s Rust with local nonlinear optimality checks enabled.
63 public programs ran through successfully, another 114 refusals matched,
and 22 reference jobs timed out. No elapsed time for declined programs
can support a speed claim. The 63 matching public successes took 31.49 s
in Python and 19.04 s in Rust. Replaying all public jobs took 1,962 s
including timed out jobs. This sweep used eff721c and matched 125 of
130 available pre-solve snapshots.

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
with the 0.6.3 solver extras. Run from the repository root.

```sh
cargo build --locked --release
sh crates/check.sh
python crates/parity/run.py --work "$WORK" --cache "$CACHE" library tutorials tests random public steel --trust-fixtures --report
```

On the development host use `WORK=/data/workspace/engine`,
`CACHE=/data/workspace/zcode/corpus-cache`, activate `$WORK/venv`,
and set `TMPDIR=$WORK/tmp`, `PYTHONDONTWRITEBYTECODE=1`,
`PYTHONHASHSEED=0`, `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1`.
Limit Cargo parallelism to three jobs. For native HiGHS testing export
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
before building to enable it. The public and test sweeps in this table still used scalar power.
The verification paths now evaluate both source instructions and the
collected graph with 448-bit directed rounding. A discarded variable must
first cancel exactly, and an undefined interval cannot certify a point.
The portable engine builds with `--no-default-features`.
To start elsewhere, make a private
work directory, run the library, tutorial and random groups without a
cache, and use the pinned cache of scripts/corpus_sweep.py for public and
steel. To record tests, export the absolute path of this checkout as
`ENGINE`, extract `git archive 719404a` into an empty directory outside
the checkout and run `python "$ENGINE/crates/parity/capture.py" "$WORK/cases"`
from there with a dedicated empty temporary directory. Replays use the
unmodified Python package in the engine checkout. Do not commit any jobs,
fixtures, observations or MANAGE data.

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
and append new labels at runtime. Of 1,431 opt-in fixtures, 971 now match,
124 differ and 336 remain unavailable. Dedicated host startup is visible
in replay times and should be excluded from a core-only benchmark. Synchronous commands and return codes use the opt-in host.
Asynchronous commands and nested model execution remain unavailable.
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

Steel reaches MCP and its pre-solve snapshot matches bit for bit. The engine executes if, while, repeat, for, loop, break,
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

The current reference includes observed solve clock readings. The four
independent replays now match the complete state before the first solve.
All 113 solves in invocations 2–4 now run. The first and third invocations match in full.

| Invocation | Python s | Rust s | Outstanding comparisons |
| --- | ---: | ---: | --- |
| 1 | 8.67 | 16.73 | All solve vectors, all symbols, the log and all 16 files match, including two workbooks. |
| 2 | 150.45 | 162.00 | All 39 solves finish. The three NLP iteration counts match, including two restarts in the third. The first four solve records match. A sigmoid differs on the next solve. One GDX differs. |
| 3 | 127.85 | 91.36 | Bitwise equal, including the 37 complete solve records, all symbols, displays, log and hashes of both compressed GDX files. |
| 4 | 135.17 | 91.25 | All 37 solves run. The first 17 solve records match. A sigmoid differs on the next solve. |

These are separate replays of captured inputs. Invocation 1 still takes
longer than Python. With native vector power, root-first factors and
grouped Jacobian sums, the first divergent solves in steps 2 and 4 had
just one different residual and two different derivatives at the initial
point. Using the reference's float64 exponential operation removed these
differences in every sampled IPOPT trial for both solves.

## Integrated workflow

Use a fresh private project copy at `$FLOW/manage` outside the repository.
The following command runs the original application with a local adapter
for native program execution, the application's existing checks and actual
GDX files from preceding invocations. It needs the complete trusted project.

```sh
python crates/parity/manage_replay.py --work "$FLOW" --trust-model --compare "$WORK/private/manage"
```

With `--compare`, only system and solve clock readings are replayed from
the recording, along with identical scratch and ZIP clock settings.
The runner checks source and host options and compares every full
observation, including file hashes. Without that flag it uses live clocks
and compact solve reports. The first live run (prior to the vector
exponential change) completed all four steps and 114 solves in 370.01 s.
It is a throughput observation only. A complete controlled comparison is
in progress. The adapter runs serially, requires the native libraries and
uses a shorter failure explanation. Application progress callbacks, custom
solve wrappers and general project support have yet to be tested.
Built-in solvers, especially the steel MCP, are next.
