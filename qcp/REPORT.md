# Brief A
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
solve 33 3 12 -108676552326487.16 438 9af6194481edba37995711a752190be24a32f71fe1381fa15297392fa801909c IPOPT: Stopping optimization at current point as requested by user.
cum 1076.725 367724 (8.33447265625, 7.32763671875, 5.4130859375)
{"name": "svm", "wall_seconds": 1076.7825719669927, "cpu_seconds": 1032.909203014, "solvers": {"ipopt": 33}, "seconds": {"preprocess": 0.04092605100595392, "parse": 0.005584031998296268, "data_calibration": 0.09005995299958158, "inter_solve": 5.886991891966318, "instantiate": 35.64235310001823, "compile_tape": 8.137151097049355, "solve": 917.949428816908, "verify": 92.38626757106977, "confirm_minimum": 16.59398343398061, "gdx_io": 0.031887260993244126, "reporting": 0.017845023001427762, "other": 9.373600187245756e-05}, "calls": {"preprocess": 1, "parse": 1, "data_calibration": 0, "inter_solve": 0, "instantiate": 33, "compile_tape": 33, "solve": 33, "verify": 99, "confirm_minimum": 22, "gdx_io": 4, "reporting": 0, "other": 0}, "steps": []}
All 33 baseline solves completed. Load fluctuated above 8, several reslim stops mean later warm starts can differ. Disregard high-load times in raw log. Checking candidate.
solve 33 3 12 17089899.49455708 90 b0e8bce829dff9387860f770da4f9c0b032a8c367183bf12e7db53be2b331f0e IPOPT: Stopping optimization at current point as requested by user.
cum 955.975 455632 (2.86572265625, 2.8251953125, 3.6171875)
{"name": "svm", "wall_seconds": 955.9473479050066, "cpu_seconds": 948.4011541909999, "solvers": {"ipopt": 33}, "seconds": {"preprocess": 0.08837201300775632, "parse": 0.013050424997345544, "data_calibration": 0.14644663699436933, "inter_solve": 3.409052417060593, "instantiate": 24.67229783492803, "compile_tape": 6.239983862018562, "solve": 874.9564062749705, "verify": 35.68468740105163, "confirm_minimum": 10.650449693974224, "gdx_io": 0.0694924639974488, "reporting": 0.016993854005704634, "other": 0.00011502800043672323}, "calls": {"preprocess": 1, "parse": 1, "data_calibration": 0, "inter_solve": 0, "instantiate": 33, "compile_tape": 33, "solve": 33, "verify": 96, "confirm_minimum": 21, "gdx_io": 4, "reporting": 0, "other": 0}, "steps": []}

33-vs-33 observations (logs base-full.log and after-full.log). Both runs subject to 60s wall limits and varying load. Do not infer speed from totals. Solve 1 all four vectors identical. Solve 2 timeout at 102 vs 122 iterations before changed verifier runs, changing subsequent warm starts. Of 21 common local optima, objectives agree within 1e-9 relative. #18 2→12 (time limit, same objective), #23 12→7 (incomplete both), #27 both 7. Other timeout pairs #2,24,25,28–33 have unconfirmed iterates. No claim of identical solution vectors after the divergent timeout. Running old and new linear checks side by side on all 33 generated problems with identical inputs, independent of solver limits.
