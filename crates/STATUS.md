# Rust engine handoff

The default interpreter and all Python packages are still OpenGAMS 0.6.3.
This branch is experimental. Programs now reach sets, aliases, range and tuple expansion, sparse parameter storage, extended arithmetic,
lazy dollar conditions, assignments and display records. The expression
parser keeps nodes in one arena. The reference capture ran all 2,136 tests
(58 skipped) and produced 14,772 unique jobs including inputs and options.
The checker tracks visibility and data in source order. The generation sweep matches 4,226 jobs including refusals, with 776
differences. Equation definition and mixed-domain checks dominate them.
The harness separately records the first pre-solve difference. Of 5,846
paired snapshots from tests, 5,837 matched bit for bit. All 5,000 random
pre-solve snapshots match. 1,475 generated jobs now match at model generation (all refusals), with
3,525 solves still unsupported. Aggregates, filters, subscript shifts and simultaneous writes
now share a domain walk. Ordered prefix scans reduced the two slowest
walks to 0.021 s in one run. Full replacements have a separate proof
that skipped entries are zero. Nonfinite factors still visit every tuple. Reference execution for 1,430 jobs needs external code and
nine timed out. Of 304 public programs, 3 succeeded identically, 32 had
matching refusals and 269 are unsupported or unmeasured, including 22
reference timeouts. Steel needs includes.
The portable record and derivative scheduling kernels are from 3605439.
They have unit tests but are not yet wired to statements or solvers.

## Build and test

Use Rust stable with the wasm32-unknown-unknown target and Python 3.12
with the 0.6.3 solver extras. Run from the repository root.

```sh
cargo build --locked --release
sh crates/check.sh
python crates/parity/run.py --work "$WORK" --cache "$CACHE" library tutorials tests random public steel --report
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
Jobs requiring a host for external code stay unmeasured. Python-only tests,
programs parsed without run_source and child interpreters are outside this
recorder. The public group excludes model library copies as in corpus_sweep.
Do not interpret the elapsed time of refusals as a speedup.

## Next

Fields, equation definitions, model lists and solve clauses reach the point
of generation. The row builder retains the source operations separately
from the collected coefficients. Check-only runs emit model attributes
and ordered columns and rows. Next verify a small LP. The private Python
Ghana baseline and none scenario completed in 241.67 seconds (one run).
Public references now run in a worker with a hard timeout. The C bridge in opengams-native has LP and
MIP tests. It returns an unverified candidate. Keep exact verification independent of folded rows.
The PyO3 sparse prototype is only a design reference. The engine needs
resident labels and records with no conversion at a statement boundary.
