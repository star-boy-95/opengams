# Brief A

## Final results
- A2 pushed perf/qcp 3579acd. First SVM solve median 6.817 → 5.710 s at low load, 16% faster, identical levels and marginals. This improves signed linear row verification only. The slow dual is unresolved. Keep solver selection unchanged.
- 33-solve runs completed but exceeded low-load conditions. Timeouts changed warm starts, so they do not establish a speedup or full numerical parity. See the per-solve caveats below. Both verification paths agreed in a separate replay on identical generated inputs.
- Public programs 304 attempted. After retry, 153 comparable successes with no numerical or status differences, 124 matching errors and 27 paired timeouts. QCP subset 21 completed, 4 paired timeouts, no material aggregate change.
- A1 deferred under the stop rule. The prototype matches the Huber listing. Freezing the generated equations alone can falsely certify a minimum. The exact-guard design requires broader changes than the requested small patch.

## Work log
Read both instructions. Investigating scope and baseline.
Baseline clean feat/ifthen-dnlp at origin/main e8196a5. Linked #178. Reference files pending. System Python lacks numpy.

## A1 design
Preserve generation-time conditions. For DNLP variable comparisons including and/or/not and nesting, retain condition and both arms in IR. Evaluate only selected paths including constants, values, gradients and Hessians. Keep union sparsity for scaling and compiled tapes. Interval arithmetic must prove the condition locally or cover both branches, including undefined domains and limits. is_defined and bounds need the same semantics. Return 7 at unproved switches even for stationary active arms. Only enable solvers with these checks (including auglag fallback). Reject unsupported types, SCIP, Bonmin, relaxations and LP/MPS/NL/convert by name before translation. Preserve branch structure through Python API and savepoints, show selected values in listings.

A1 stopped as allowed by brief. Confirmed DNLP in https://www.gams.com/latest/docs/UG_Parameters.html (ifThen row) and read issue #178. Reproduced EvaluationError at evaluator.py:573 via :1622 with ifthen(x<=0,sqr(x),-1). At zero active gradient 0 and curvature 2 falsely suggest a minimum, every positive x improves it. IPOPT confirm_minimum (:754) can accept a dual bound before probing and probes continuous descent only. Unconditional postorders in ad.py:69, nlsystem.py:505 (binary tape, static derivative schedule), precise.py:382 (including constant loss), limits.py:275 and is_defined interval fallback ir.py:639 all require coordinated branch semantics. Even hiding branches behind callbacks loses interval and domain checks. Sound general implementation too large for this patch. No partial changes, commit, tests of random functions or corpus for item 1.

## A2
Only workflow YAML differs from v0.6.4. Preparing isolated uv environment in a/ and profiling before edits.
Switched to perf/qcp from e8196a5. Prepared 6000-row synthetic benchmark a/bench.py while inputs copy.
Low load 1.22, synthetic cProfile generation only in a/gen.log: 6001 rows, 0.408 s generating rows under profiler. Solver packages downloading. Reference directories still absent.
Synthetic verification profile a/check.log, low load 1.04: misjudged_rows 3.11 s profiled, of which 1.21 loses_constants and 1.17 linear checks.
Prepared sequential split suite a/suite.sh. Disabled external data environment variables; synthetic fixtures only.
Running baseline without optional packages at low starting load 1.36.
Ran 451 tests in 38.189s
OK (skipped=138)
real	0m38.755s
Baseline minimal group 2: 992 tests, 165 skipped, one failure (see a/base-min.log), 185.35 s wall.
Reference folder not present after 7 min. Read public hw9-1.gms from GitHub, no exec commands. Downloaded only that program and abalone.gdx to a/, checked Git blob ids. Prepared isolated solves.
Baseline minimal group 3 passed, 92 skipped, 137.3s. Group 2 failure is JSON recursion wording test on Python 3.14. Inputs arrived. Will revisit A1 per follow-up with frozen rows. A2 dual cProfile at load 1.22: generation 3.10s, misjudged_rows 8.29s, notably 4.03s for affine_intervals of ten wide linear rows. Investigating exact literal recognition.
Verified GitHub copies byte-identical to supplied reference. Exact graph has a sign literal times a data literal before multiplying a variable in ~24k terms. _literal_row handles a single literal only. Candidate optimization recognizes products by +/-1 while retaining exact equality, normal-range and distinct-variable checks.
Read F11 and F14b in zcode/out/ref-fixes.md. Extended existing literal-term test for sign factors in either position. Red result a/red.log.
Green LinearVerification, dual misjudged_rows isolated profile fell 8.29 to 4.12 s (load 1.19), zero affine_intervals calls. Preparing adapted swc in a/ with archives supplied locally and base tag 0777517.
swc enumerated 304 programs. Separated regression test including wrong sign and nonsign factors. Starting post-change minimal suite.
 15:35:59 up 1 day,  9:12,  2 users,  load average: 1.36, 1.58, 1.61
Ran 451 tests in 38.178s
OK (skipped=138)
real	0m38.683s
 15:36:38 up 1 day,  9:12,  2 users,  load average: 1.58, 1.62, 1.62
FAIL: test_one_error_names_file_and_place (test_m3_binary_gdx.DamagedOgdxTest.test_one_error_names_file_and_place) (message='recursion')
Ran 992 tests in 182.873s
FAILED (failures=1, skipped=165)
real	3m3.371s
 15:39:41 up 1 day,  9:15,  3 users,  load average: 1.53, 1.55, 1.59
Ran 727 tests in 142.047s
OK (skipped=92)
real	2m22.718s
Full minimal suite total 361.4s before, 364.8s after, same one failure in both runs. a/full.py records individual attempts, statuses and hashes of all levels and prices.
Baseline single solves (load 2.46–2.59 of 8): primal 6.48 s including 3.36 IPOPT, 2.18 verification, 0.51 generation, status 2. Dual 61.07 s including 30.60 first acceptable and 29.48 polishing, 0.006 verification, status 7. Changes to verification cannot speed this dual up. Starting all 33 with record_solve callback to bound memory.
Added CHANGELOG and FEATURE_SUPPORT description. No solver routing change: all/ coupled model has a second quadratic equality, so a convex objective + linear rows solver would not in general see the same feasible region.
Full 33-solve comparison in progress. Load rose from 1.79 to 8.12 by solve 18, so full wall time will not be used as a benchmark. Compare identically solved subsets at low load separately.
All 33 baseline solves completed. Load fluctuated above 8, several reslim stops mean later warm starts can differ. Disregard high-load times in raw log. Checking candidate.

33-vs-33 observations (logs base-full.log and after-full.log). Both runs subject to 60s wall limits and varying load. Do not infer speed from totals. Solve 1 all four vectors identical. Solve 2 timeout at 102 vs 122 iterations before changed verifier runs, changing subsequent warm starts. Of 21 common local optima, objectives agree within 1e-9 relative. #18 2→12 (time limit, same objective), #23 12→7 (incomplete both), #27 both 7. Other timeout pairs #2,24,25,28–33 have unconfirmed iterates. No claim of identical solution vectors after the divergent timeout. Running old and new linear checks side by side on all 33 generated problems with identical inputs, independent of solver limits.
Side-by-side replay a/replay.log passed all 33 (linear rows 5611–7011, same inputs, no solver, every call returned False). Load rose to 15 so discarding aggregate times. Testing removal of an isolated free variable definition on dual as requested.
Starting 304 comparisons, one subprocess at a time, 60s cap per program, suppressing times at load >=4.

swc all 304, see a/corpus/r.json and summary.txt. 152 both ok, 124 matching errors, 27 both timeout, one NLP timeout only on candidate (DEDhydro24hrs); one HiGHS MIP proof status difference ARO-GEP on same objective. No changed numerical values. 345 set iteration order differences (set converted to dict under independent Python hash seeds). All 21 completed QCP programs 35.0292 vs 35.1840 seconds at load <4; 4 paired QCP timeouts. Retrying two anomalies with longer cap.
Hand elimination dual at load 1.01: Clarabel objective 1534.0031013531816 within 2e-8 of reference, raw 3.30s including reduced problem generation, restored unused obj 3517.2647456, full feasibility and misjudged_rows pass. Existing QCP verification gives 7 in 6.10s due to unbounded Lagrangian residual on w(m) -4.289e-10. It cannot replace a successful solve. No automatic switch on size, or after timeout (no budget left). Different point and marginals in the feasible unused part.
At load <1 both swc anomalies vanished on 180s retry, including solver status. Only set order differs. ARO-GEP 13.90/14.39s, DEDhydro24hrs 51.42/51.83s.
Low load 0.83–1.31, three alternating primal runs median 6.817s before vs 5.710s after, all status 1/2, 37 iterations and identical SHA256 over levels/marginals (e271063f...). Python 3.13 with optional solvers 147 focused tests passed including OGDX test. perf/qcp commit 3579acd2ae13343e3d0ed4c869c5b73b5f41259f.
Pushed origin/perf/qcp 3579acd. Returned to feat/ifthen-dnlp e8196a5. A1 follow-up: prototype frozen ordinary models in a/; require exact original checks and stable branches for local status.
Huber prototype a/huber.py: QP 264.8693546971 with beta 6.726458463, 0.2303748953; original DNLP fails line 34. Frozen via exogenous selectors converged in 3 rounds (1,5598,5450 iterations); 529.7387093956, same beta, margin 0.08712586. Matches listing 529.7387. No code copied into repo.
Critical issue for freezing: the float-folded guard ((1e16+1)-1e16)+x-1 < 0 looks stable near 0 but the as-written interval crosses zero. A separate exact guard is essential, even if both arms give 0 at 0. a/guard.py.

A1 randomized freezing experiment, a/random_freeze.py and a/random.log. Seed 26993, 400 one-variable functions with ordinary DNLP solves using exogenous selectors, starting side random, switch to the returned side, stop on repeated mask. Verified objective against original, local grid of 201 points and global grid of 8001. Grid-best / only locally best / cycles: smooth 100/0/0, kink 68/8/24, jump 49/31/20, inactive invalid log 48/52/0. Zero false local claims among 356 stable points in this test. 44 cycles must not be certified. This is a work-folder prototype, not a shipped parser feature.

### A1 decision after the follow-up
Stop under the requested size/soundness rule. The mathematical implication for a truly constant guard on a neighborhood is correct. Freezing only the generated row, even with interval verification and a check of original feasibility, gives a wrong 2 in a/guard.py. Minimize ifthen(((1e16+1)-1e16)+x-1 <= 0, sqr(x), -x). At x=0 the frozen solver returns 2, z=0; both arms give z=0. The compiled guard on [-1e-6,1e-6] lies in [-1.000001,-0.999999]. As written the guard is x and every positive step improves z. The separate exact graph correctly gives [-1e-6,1e-6] and must veto 2. This does not disprove freezing both graphs.

Why I do not judge the full design a few-hundred-line patch: two distinct representations must retain nested comparisons and logical tests and resolve them in sync, including before folding. The folded graph can omit entire branches and columns (sym_mul, sym_pow, _drop_unused), while exact originals regenerate from a mutable context, with NLAbsent for omitted variables (Originals.get/close, runtime.py:212,2982). There need not be a one-to-one map of tests. Even forming both arms can already fail before solve for ifthen(x>0,log(x),1/0) at positive x (evaluator.sym constant, sym_div and _constants); a solver-only freeze is too late. Lazy generation must also retain column identities, scales and source data for asynchronous jobs. Rendering/validation precedes the registry, callbacks and check-only bypass it, and API, listings and exports still consume the original graph after solve. A complete change therefore requires original and solver generation, lazy evaluation and exact interval decisions, re-freezing, iteration/resource accounting and refusal paths, result reconstruction, and guarding every non-solver entry point. A frozen-only API record would silently export a different model. No partial implementation pushed for A1. No suite or swc repeated on unchanged A1 branch.
Running additional full split with Python 3.13 and optional solvers on pushed perf branch.

Python 3.13.18 optional solver suite a/optional.log on 3579acd passed all three groups. 2170 tests run, 41 skipped, 2129 passed, 793.175 s wall. Starting loads 0.18, 2.54, 1.11. Only the minimal suite was timed on both revisions. No external MANAGE data tests. Checked diff whitespace, clean worktree and remote branch. No PRs or merges.
REPORT_COMPLETE
