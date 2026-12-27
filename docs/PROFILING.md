# Profiling OpenGAMS

Run from the repository root. The default outputs are `profile.json` and `profile.md`.
Choose two unused report paths in existing directories. The profiler rejects
existing reports, missing output directories and duplicate resolved paths among
the reports, `--lst` and `--ogdx`. Some aliases only become apparent when files
are created. Reports use exclusive creation. If creation fails, the profiler
preserves existing files, prints the JSON report to stdout and exits with status 2.

```bash
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m scripts.profile_run opengams/models/trnsport.gms --solver simplex
python -m scripts.profile_run --builtin --json-out library.json --markdown-out library.md
python -m scripts.profile_run --synthetic --json-out synthetic.json --markdown-out synthetic.md
python -m scripts.profile_run --manage ./project --trust-model --json-out suite.json --markdown-out suite.md
```

The file form runs `opengams run --quiet` with the remaining CLI options, including
`--gams-arg` and `--lst`. Ordinary runs keep their CLI exit semantics, including
models that handle an unsuccessful solve themselves. One difference: the profiler
raises Python's recursion limit by 100 frames to make up for its own, so an
expression nested slightly too deeply for a normal run may still work here. External commands stay disabled
unless you pass `--allow-exec`. Use `--trust-model` only for a
[MANAGE project](MANAGE_GUIDE.md) you trust. Keep private projects and their
outputs outside the repository. The profiling jobs in CI use only the library and synthetic model.

## Reading a profile

The script temporarily wraps phase boundaries in its own process. Normal OpenGAMS
runs have no profiling hooks. Exclusive wall seconds sum to `wall_seconds` before
rounding. JSON also includes hook counts, the solver returned for each synchronous
solve (aggregated by name), and per-model or per-step breakdowns. Counts include
nested calls, so use the times to compare costs. Timings omit interpreter startup,
loading the harness and writing the profile itself. Solver counts refer to
synchronous GAMS solve statements. Extra solver calls made inside SAM
sensitivity draws are not counted separately.

- `preprocess` runs directives. `parse` includes tokenization.
- `data_calibration` covers statements through the first solve, `inter_solve`
  the gaps between solves, and `reporting` the statements after the last solve,
  requested listing/JSON generation and MANAGE checks and reports. These are
  execution boundaries. For instance, calibration **after** an auxiliary solve
  counts as inter-solve work. A program without solves stays in data calibration.
- `instantiate` builds the IR. `compile_tape` builds the sparse nonlinear system.
  `solve` covers the remaining synchronous solver callback and its backend.
  `verify` includes primal, complementarity, constant-row, rounding and LP
  confirmation checks and MANAGE's independent residual summaries.
  CNS verification compiles original equations from the current runtime state
  for each solve and uses directed Decimal checks when outward intervals
  cannot establish feasibility.
  `confirm_minimum` measures IPOPT's local-minimum checks including restarts.
  Checks nested inside another phase accrue to the innermost hook.
- `gdx_io` covers runtime GDX statements and binary open, load and write calls,
  including those nested in preprocessing or reporting. `other` includes CLI,
  project setup and checkpoint work outside these hooks. A MANAGE step includes
  output handling after its own logged timer stops. The original baseline also
  included a second residual summary at this point.
  The suite also includes work outside steps. Asynchronous grid workers overlap the
  caller, so only the calling thread's wall time is attributed.

## Public regression check

The [synthetic model](../scripts/benchmarks/synthetic.gms) has 4,600 linked sectors,
9,200 equations and 9,200 free variables in each of three years. Each year checks
IPOPT's status, dimensions and a known solution. Running it requires the optional
IPOPT backend. It exercises nonlinear generation, level updates and CNS verification.
It does not reproduce the private model's GDX workload or auxiliary solves.

The [benchmark workflow](../.github/workflows/benchmark.yml) compares the same
fixture and profiler on the current tree and the pinned release on one
runner. The gate uses process CPU time (`cpu_seconds`) so waits for a busy
runner do not count. The phase table still shows wall time. After a warm-up
per tree, five pairs alternate starting order, each in
fresh processes. A median candidate/baseline ratio above 1.20 triggers another
five pairs with reversed starting order. Two medians above 1.20 fail the job.
A failed solve, missing report or invalid timing fails the gate immediately.
The monthly corpus sweep still runs after a gate failure. JSON and Markdown
reports are retained as artifacts.

This check detects sustained increases in CPU work on this fixture. It can
miss I/O delays, individual slow phases and changes masked by host variability
or earlier speedups. For example, a release using half the pinned CPU time
could regress by 50% and still pass. Update `BASELINE_SHA` after each release.
Use a quiet machine and compare wall time for end-to-end claims.

To run locally, pass a baseline
source directory, candidate directory and report directory to
`python scripts/check_benchmark.py`.

## v0.4.x baseline after #105

Measured on `a521b808`, Apple M3 Pro, Python 3.13.18, NumPy 2.5.5,
HiGHS 1.16.1 and opengams-ipopt 0.4.0, under `nice` with one BLAS/OpenMP
thread. This was a shared Mac with other work, including local tests, running concurrently.
Use these figures to prioritize work and repeat
paired measurements on a quiet host for speedup claims.

The seven library runs took 0.0565 s total. HiGHS solved trnsport, diet,
production, knapsack and facility. The built-in auglag solved portfolio and
cobb_douglas. The synthetic column is the middle run by wall time of five
measured baseline runs. All three solves used IPOPT. The local Ghana suite
ran once with the default sequential runner and IPOPT from 2015 through 2050,
including `gtapSamV6.gms` (data), `run.gms` (baseline), none, numtest and final checks.

| Wall seconds | Library | Synthetic | Data | Baseline | none | numtest | Suite |
|---|---:|---:|---:|---:|---:|---:|---:|
| preprocess | 0.0009 | 0.0002 | 0.5006 | 0.6197 | 0.2642 | 0.3137 | 1.6981 |
| parse | 0.0042 | 0.0029 | 0.1754 | 0.4159 | 0.2533 | 0.2470 | 1.0916 |
| data_calibration | 0.0044 | 0.0425 | 1.2254 | 5.5019 | 2.0388 | 2.1289 | 10.8950 |
| inter_solve | 0.0000 | 0.0792 | 0.0000 | 6.0540 | 4.3939 | 4.3750 | 14.8229 |
| instantiate | 0.0022 | 0.4412 | 0.0437 | 15.7096 | 18.8821 | 23.5066 | 58.1419 |
| compile_tape | 0.0000 | 0.2981 | 0.0406 | 4.5114 | 4.3187 | 4.2143 | 13.0851 |
| solve | 0.0356 | 0.1971 | 0.3445 | 45.4298 | 2.3525 | 5.2426 | 53.3695 |
| verify | 0.0088 | 1.0310 | 1.4956 | 79.9247 | 82.9596 | 77.4748 | 241.8546 |
| confirm_minimum | 0.0000 | 0.0000 | 0.0003 | 0.6434 | 0.0000 | 0.0000 | 0.6436 |
| gdx_io | 0.0000 | 0.0000 | 2.8656 | 4.4287 | 5.4075 | 5.5406 | 18.2697 |
| reporting | 0.0001 | 0.0058 | 0.5864 | 8.6308 | 7.7637 | 6.8166 | 23.8601 |
| other | 0.0002 | 0.0001 | 0.0135 | 0.9831 | 0.9294 | 0.9545 | 5.3593 |
| Total | 0.0565 | 2.0981 | 7.2916 | 172.8529 | 129.5637 | 130.8145 | 443.0915 |

### Where the baseline spends time

The five largest exclusive costs in Ghana's baseline step were verification
(79.92 s), solver work (45.43 s), equation generation (15.71 s), reporting
(8.63 s) and statements between solves (6.05 s). The runner logged 168.47 s
before its final step bookkeeping. The full step took 172.85 s.
The suite took 443.09 s including final reports, compared with 427.66 s
on the runner's internal clock. Verification accounted for 241.85 s (55%).

A separate local stack sampler during that run requested a sample every 20 ms.
The counts below overlap and depend on scheduling and the GIL.

- `residual_interval` appeared in 1,814 of 1,992 verification samples.
  `_square_failures` checks every non-free CNS row against the original equation.
  A fast path must still enclose rounding and cancellation error and retain
  the exact fallback whenever it cannot establish the same verdict.
  Of the same 1,992 samples, 244 included `compute_max_residual`, which
  MANAGE calls both inside the solve hook and when building step summaries.
- IPOPT spent 37.15 s on the expected auxiliary inventory failure alone
  (100,000 iterations). Preserve that failure and the continuation behavior.
  The two local-minimum checks together cost just 0.64 s. The 36 yearly
  CNS solves do not request local-minimum certificates.
- The two row-text formatters appeared in 34 of 444 generation samples.
  Lazy text alone is unlikely to deliver the proposed 35% generation gain.
  Measure domain filters and expression building separately. In addition,
  682 verification samples included `generate` while reconstructing equations
  as written. Generation improvements may benefit both phases.
- GDX accounted for 4.43 s across the baseline and 2.87 s in the data step.
  Earlier reporting figures included GDX. This profile separates it.

Even removing the entire verification phase would leave about 93 s of baseline
work. The 75 s goal needs improvements across several phases. Parallel scenarios
can reduce suite time only after data and baseline work finish.
