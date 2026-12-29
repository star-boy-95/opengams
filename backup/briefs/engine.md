# OpenGAMS engine in Rust: complete rewrite of the core. Brief for the owner

The user wants the whole core of OpenGAMS rewritten in Rust, by you, on a branch of its own. OpenGAMS (this repository) is an open-source implementation of the GAMS language; today everything is Python. Two experiments (`feat/070-gdx`, `exp/070-rows`, reports `/data/workspace/zcode/out/070-*.md`) showed that single parts in Rust gain almost nothing: the data live in Python, crossing the border costs more than it saves, and two evaluators would have to be kept equal. A complete engine avoids both: one run goes into Rust once, and results come out once.

## Aim
A Rust engine that runs a GAMS program from its source text to its results: preprocessor, lexer, parser, compile-time checks, data and assignments, loops, model generation, solver calls, exact verification of solutions, GDX, put files, display and listing. Python stays as a thin shell around it: `run_gams` and the API, the command line, `opengams manage`, Studio, Excel, Connect, embedded Python.

In the end the engine shall replace the Python core. Until it is proven equal, nothing changes for users: the present Python code stays untouched as the reference and the default.

## Order
Build a thin path through everything early, then widen it. Suggested:
1. Workspace: `crates/opengams-engine` (no Python inside), a small command line program `ogrun` that writes all symbols, solve records, displays and errors as JSON, and the parity harness (below). Take over what is useful from the two experiment branches: GDX records, tape schedules, sparse store, workflows.
2. Preprocessor, lexer, parser: the same programs accepted, the same errors with the same line. Compare the parsed programs, or, if easier, the behaviour.
3. Sets, parameters, assignments, conditions, lags, order of labels, special values (EPS, NA, UNDF, infinities), loops, display, put, GDX.
4. Model generation: linear rows, nonlinear rows with derivatives, holdfixed, scaling, MCP matching.
5. Solvers: IPOPT through its C interface (library of the package opengams-ipopt), HiGHS (through its C library, as highspy ships it, or another clean way), then the built-in simplex, branch and bound, MCP and the rest. A solver that is missing at first is reported as missing.
6. Exact verification of solutions with outward rounding, as in opengams/ir.py, lang/precise.py, lang/limits.py. No solution may be called optimal without the same checks as today.
7. MANAGE-WB for Ghana 2015-2050 from start to finish, then its scenarios.
You may change the order if you see a better one; write down why.

## Equal means
- Everything before the first solve, and everything in programs without a solve: identical values bit for bit, the same order of labels, the same displays, the same error or refusal at the same line. Error texts should be the same; note where they are not.
- After a solve: the same model and solver status; objective and unique solutions within 1e-6 relative, and every solution verified exactly. The last digits of powers and logarithms may differ from numpy; earlier work avoided that, here it is allowed. Where a flat optimum moves further (the calibration `ehcal` of MANAGE), list it with evidence.
- What the engine does not support stops with a clear error. Never a different result without a message.
- If the reference itself looks wrong by the GAMS documentation, note it and do the same as the reference.

## Parity harness: build it first, use it all the time
For every program: run the reference (Python, 0.6.3) and the engine, compare all symbols, solves, displays and errors. Sources:
- the GAMS programs inside tests/ (2,136 tests; many call run_gams with a source text, which can be recorded), the library models, the tutorials;
- the 304 public programs (scripts/corpus_sweep.py, cache /data/workspace/zcode/corpus-cache, tool /data/workspace/zcode/kit/swc.py);
- the random generators: scripts/backend_parity.py on feat/070-gdx;
- MANAGE Ghana (/data/workspace/ehcal-kit/proj, private data: make your own copy, never into the repository or a report);
- the steel model https://github.com/eunseong-park/mm2004-replication (MCP, 29 scenarios, with published GAMS results).
Keep one table in the repository, `crates/PARITY.md`: per source the number of programs, equal, different, not supported yet. It is the honest measure of progress; update it with every larger step.

## So that nothing is lost
The usage for today may end at any moment.
- Commit small, working steps. Push to the branch `rust/engine` (this one branch only) after every step that builds and passes its tests.
- Keep `crates/STATUS.md` up to date: what works, what is next, open decisions, how to build and test in three commands. Somebody else must be able to go on from it without your memory.
- Write `/data/workspace/zcode/out/engine-status.md` after each of the steps 1 to 7: numbers of the parity table, times, what is next.

## Quality
- Safe Rust; `unsafe` only at the borders to the C libraries, with a reason. No panics on user input: every wrong program gives an error with a line. Limits against damaged files as in the reference.
- Idiomatic and small. Do not translate Python line by line where a simpler structure does the same: interned labels, dense arrays, typed plans. But the rules are those of the reference; read docs/FEATURE_SUPPORT.md and the tests before each area.
- cargo fmt, clippy with -D warnings, unit tests for each module, the wasm32 check for the engine without solvers.
- Few, well known crates with licences that fit MIT; Cargo.lock committed; THIRD_PARTY_LICENSES updated. No solver source code in the repository.
- Measure from step 3 on: time of the public programs and of MANAGE against the reference. Speed is the reason for this work; if a design cannot become clearly faster, say so early.

## Limits
- Do not change anything in `opengams/`, `packages/`, `tests/` or the version. Do not touch other branches, issues, pull requests or releases; publish nothing.
- Do not download, install or run real GAMS (also not gamspy). Do not use the source code of GAMS or programs of its model library.
- Another agent works on this host (/data/workspace/refgams, up to 8 processes). Use at most 8 processes; repeat time measurements that were disturbed. Temporary files in your own folder under /data/tmp or /data/workspace/engine. Leave ~/og-env and other worktrees alone. Stop only your own processes.
- You may use up to 3 subagents of your own model for independent modules, each in its own worktree, if that really helps. You stay responsible: read and test what they deliver. No `git stash`.
- Commits end with `Co-Authored-By: Astra (gpt-6.3-astra) <noreply@openai.com>`.

## End
Work on until the aim is reached or the usage ends. If you finish a turn earlier, your last message gives the parity table, times against the reference, what is missing, and what you would do next. An honest intermediate state is worth more than a claim of completeness.
