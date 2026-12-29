# OpenGAMS Rust engine

Redacted backup copy: sentences and table rows about the private project runs were removed.

## 1. Workspace and parity runner, 2026-12-29 09:14 UTC

Pushed 615c4f7 to rust/engine. No changes to the reference. The GDX stream and sparse derivative schedulers build and pass tests on this host. The portable engine builds for wasm32. New source front end in progress.

| Source | Programs | Equal | Different | Unsupported |
| --- | ---: | ---: | ---: | ---: |
| Library | 7 | 0 | 0 | 7 |
| Tutorials | 7 | 0 | 0 | 7 |

First Python reference times were 0.162 s and 0.251 s respectively. Rust declines these jobs. No comparable engine timing yet. Test capture and the 304 public references are running, followed by 5,000 generated jobs. Steel is also in the public cache. Next comes parsing and executing assignments. [private-run details removed]

## 2–3. First scalar path, 09:22 UTC

The reference suite passed with 58 skips and 14,772 source jobs. The first scalar sweep matched 981 (781 successes and 200 refusals), differed on 14 and declined or could not measure 13,777. The 5,000 seeded solver jobs are all unsupported. The Python reference accumulated 223.77 s of completed test jobs and 31.13 s for those seeds. No comparable end-to-end Rust solver timing yet. Next fix declaration order, then indexed data.

## 3. Indexed expressions and sparse execution, 09:33 UTC

| Source | Programs | Equal | Different | Unsupported or unmeasured |
| --- | ---: | ---: | ---: | ---: |
| Tests | 14772 | 2132 | 90 | 12550 |
| Library | 7 | 0 | 0 | 7 |
| Tutorials | 7 | 0 | 0 | 7 |
| Random | 5000 | 0 | 0 | 5000 |

Two sparse cases compared equal. In this sweep the three-dimensional sum took 0.0048 s in Rust and 0.0366 s in Python. The 16-million-tuple assignment case was 0.0161 s and 0.1393 s respectively. The Rust sum used to take 23.19 s and the assignment exceeded a record guard. No other comparison changed after switching to ordered prefix scans. These are individual samples, not controlled benchmarks. Next add variables and equations through an exactly checked LP. [private-run details removed]

## 4. Model declarations and first pre-solve comparisons, 09:41 UTC

3,404 out of 14,772 test jobs matched, 471 differed and 10,897 remain unsupported or unmeasured. Of 5,846 paired snapshots immediately before solve, 5,837 matched exactly. All 5,000 generated snapshots and 3 of 7 library snapshots are identical. These do not count as complete runs. Next build linear rows and independent verification. One public reference exceeded its in-process alarm, so the remaining jobs need a worker timeout. [private-run details removed]

## 4–5. Public references and native boundary, 09:44 UTC

35 of 304 public programs matched, including three successes and 32 refusals. 269 remain unsupported or unmeasured, including 22 reference timeouts. Python measured 469.22 s on completed public jobs. Steel took 47.47 s there and needs includes in Rust. Comparing total times while Rust declines most programs would be misleading. The separate HiGHS 1.16.1 C bridge passes a continuous relaxation and an integer solve. Next connect it to generated rows and verify before reporting solutions.

## 4. Row generation and validation, 09:49 UTC

4,226 test matches, 776 differences and 9,770 unsupported or unmeasured. 1,475 of the 5,000 random jobs now match at model generation (refusals), no differences and 3,525 solves pending. Library, tutorial, public and steel totals unchanged. Rows retain original instructions separately from collected coefficients. Next verify a continuous and an integer solution.

## 5–6. First verified linear path, 09:56 UTC

| Source | Programs | Equal | Different | Unsupported or unmeasured |
| --- | ---: | ---: | ---: | ---: |
| Tests | 14772 | 4889 | 898 | 8985 |
| Library | 7 | 2 | 0 | 5 |
| Tutorials | 7 | 0 | 0 | 7 |
| Public | 304 | 47 | 6 | 251 |
| Generated | 5000 | 2859 | 0 | 2141 |
| Steel | 1 | 0 | 0 | 1 |

The LP production and MIP knapsack examples match including all symbols, statuses and primal and dual data. Across just these two examples, Python recorded 0.0221 s and Rust 0.0066 s. The 15 successful matched public jobs totaled 0.217 s and 0.027 s respectively. These are first samples on different runs, not controlled speed tests. All 5,000 pre-solve snapshots match. 1,475 of their full matches are refusals. Rust checks supported linear equations as written using exact rationals. MIP still needs full independent confirmation and nonlinear verification is pending. Next broaden library and public coverage with tables.

## 3–6. Tables and more linear models, 10:00 UTC

| Source | Programs | Equal | Different | Unsupported or unmeasured |
| --- | ---: | ---: | ---: | ---: |
| Tests | 14772 | 4970 | 919 | 8883 |
| Library | 7 | 5 | 0 | 2 |
| Tutorials | 7 | 1 | 0 | 6 |
| Public | 304 | 60 | 20 | 224 |
| Generated | 5000 | 2859 | 0 | 2141 |
| Steel | 1 | 0 | 0 | 1 |

The five complete library cases took 0.067 s in Python and 0.015 s in Rust in separate runs. For the 26 complete successful public matches the totals were 0.466 s and 0.075 s. These exclude refusals and are preliminary. Seven public MIP claims of optimality disagree with Python. [private-run details removed]



The first stricter check gave 4,986 test matches, 903 differences and 8,883 unsupported or unmeasured. Public counts were 60, 19 and 225. Library, tutorial, random and steel counts were unchanged. All four are unsupported in Rust. These are replay checks, not a full Rust run. The seven incorrect public optimal verdicts are gone. Several became too conservative. Column order still differs. Next check the remaining programs, then improve preprocessing and source positions. [private-run details removed]

## 2–3. Compile-time expressions, 10:56 UTC

The evaluator uses declarations visible before the directive. Test results are 5,785 equal, 980 different and 8,007 unsupported or unmeasured. Public results are 61, 18 and 225 with 27 successful matches totalling 0.498 s Python vs 0.133 s Rust in separate samples. Other totals unchanged. Next check first-use column order for zero coefficients and implement conditional compilation and includes.

## 4–6. Column order and corrected faces, 10:59 UTC

5,876 equal, 889 different, 8,007 unsupported or unmeasured test cases. Public totals 63, 16 and 225. The 29 complete public matches took 0.516 s in Python and 0.124 s in Rust (separate samples). Zero coefficients now leave column positions unallocated. A more precise choice of active inequalities matched two more public runs in a focused check. Recheck the full group before counting them. Next handle conditional includes. [private-run details removed]

## 2. Conditions and include frames, 11:05 UTC

| Source | Programs | Equal | Different | Unsupported or unmeasured |
| --- | ---: | ---: | ---: | ---: |
| Tests | 14772 | 5912 | 908 | 7952 |
| Library | 7 | 5 | 0 | 2 |
| Tutorials | 7 | 1 | 0 | 6 |
| Public | 304 | 127 | 13 | 164 |
| Generated | 5000 | 2859 | 0 | 2141 |
| Steel | 1 | 0 | 0 | 1 |

Public successes rose to 48. Their Python times totalled 24.73 s and their Rust times 13.31 s. These separate samples now include four large MIP cases. Repetitions on an idle core are still needed. The remaining 79 matches were identical refusals. Macro expansion now gets steel to its loop. Next check arity for inferred dimensions, support executable control flow and connect the GDX reader. [private-run details removed]

## 2–3. Inferred dimensions and macros, 11:07 UTC

6,155 test matches, 680 differences, 7,937 unsupported or unmeasured. Public 129, 13 and 162. All 291 measured mixed-dimension checks now agree, with 25 still awaiting GDX or declaration data. Other totals unchanged. Next support loops, conditional statements and abort.

## 3. Executable control flow, 11:12 UTC

The first sweep with loops matched 6,488 of 14,772 tests, with 711 differences and 7,573 unsupported or unmeasured. Random and library totals stayed the same. Steel now needs file statements. The old capture omitted the host limit on loop passes. Re-recording from the same reference to account for Studio cases is in progress. This sweep's 95.90 s Rust time for tests includes loops stopped by a fallback limit. Next implement bounded GDX v7 sections and verify the writer bytewise.

## 3. File format, 11:18 UTC

The v7 codec reads compressed and uncompressed 0.6.3 fixtures. Its uncompressed output matches all 612 bytes of a mixed-symbol example. A full sweep with loops matched 131 public runs, including 52 successful ones (25.14 s reference, 13.72 s Rust, separate runs). 17 differed, 156 were unavailable. All other counts unchanged. Next connect execution and compile-time file operations and compare the files they change.

## 3. Execution-time exchange, 11:26 UTC

A second capture preserving finite loop budgets passed 2,136 tests with 58 skips in 587.17 s. It yielded 14,773 jobs. GDX execution and compile checks now give 6,956 matches, 718 differences and 7,099 unavailable. The 5,353 matching successes took 24.91 s Python and 16.40 s Rust in separate sweeps. Five reference timeouts and 1,431 jobs requiring external execution remain. Public has 132 equal, 23 different and 149 unsupported (53 matching successes in 25.18 s Python and 13.58 s Rust). Next implement $gdxin, $load and compile-time export. [private-run details removed]

## 3. Compile-time exchange, 11:30 UTC

7,047 test matches, 755 differences and 6,971 unavailable. The 5,435 matching successes took 25.01 s Python and 18.06 s Rust in separate runs. Two sparse loop cases account for most of the Rust time. Public refresh in progress. Other groups unchanged. Next correct dependent records on domain replacement and add file declarations and put. [private-run details removed]

## 3. Replacement and singleton semantics, 11:33 UTC

7,078 tests agree, 724 differ and 6,971 are unavailable. Resolving compile-time dependencies eliminated 31 of 37 differences among jobs with compile-time exchange. The public sweep matched 151/304, including 53 successes (25.18 s reference, 13.83 s Rust). 25 differ, 128 remain unavailable. The remaining groups are unchanged. Next add put files.

## 3. File and put, 11:41 UTC

7,119 test matches, 760 differences, 6,894 unavailable. Steel reaches MCP and the snapshot before the first solve agrees exactly. Three tutorials and five library cases match, random unchanged, public full replay running. The 5,479 matching successful tests took 25.12 s Python and 17.33 s Rust. Next correct symbol name conflicts and add trusted host callbacks. [private-run details removed]

## 3. Shared names and acronyms, 11:45 UTC

7,387 test matches, 706 differences and 6,680 unavailable. 5,962 of the 5,968 comparable first-solve snapshots agree. Public now has 152 equal, 32 different, 120 unavailable, 98/110 snapshots identical. 53 successful public matches (25.18 s Python and 13.66 s Rust). Random snapshots 5,000/5,000, steel 1/1, library 7/7. The report now shows these partial comparisons separately from complete matches. Next build trusted embedded host calls without coupling the engine to Python.

## 3. Explicit embedded host, 11:54 UTC

7,401 test matches in the default sweep, 706 different and 6,666 gaps including 1,431 still to be replayed with opt-in. The public sweep has 152 equal, 32 different, 120 gaps and 99/111 comparable snapshots equal. Its 53 successful matches took 25.18 s Python and 13.60 s Rust. Next handle dynamic entry keys, commands and runtime blocks. [private-run details removed]

## 3. Set references in data, 11:56 UTC

7,410 matches, 711 differences and 6,652 unmeasured/unsupported test cases. Trusted fixture oracles are being recorded separately. [private-run details removed]

## 3. Trusted fixture replay and commands, 12:00 UTC

7,896 test matches (5,777 successes), 800 differences and 6,077 gaps. Of 1,431 trusted fixtures, 455 matched including 246 successes. In total, 6,100 of 6,114 comparable test snapshots agree. The successful test matches took 30.35 s Python and 31.93 s Rust, including launching an isolated Python host from the Rust worker where required. Need profile data operations. Runtime embedded code is next. [private-run details removed]

## 3. Execution-time Python and Connect, 12:04 UTC

8,394 test matches including 5,978 successes, 841 differences, 5,538 unavailable and 6,103/6,117 exact first-solve states. The isolated host brings 936/1,431 trusted fixtures into parity. Successful matches took 36.44 s Python and 51.13 s Rust. The Rust worker times include the cold start of the separate Python host. The next steps cover options and time spent in large indexed assignments. [private-run details removed]

## 3. Option and display settings, 12:08 UTC

8,655 test matches, 838 differences and 5,280 unavailable. 6,177/6,195 comparable pre-solve states match, including all seven tutorials. Of the matching tests, 6,169 succeeded (37.55 s Python and 57.68 s Rust including process isolation). Profiling identifies large indexed operations as the next bottleneck. [private-run details removed]

## 3. Sparse domains and large field assignments, 12:20 UTC

8,661 test matches, 833 differences and 5,279 gaps. 6,178/6,196 exact pre-solve snapshots. The 6,175 successful matches took 37.63 s in Python and 46.17 s including cold host startup in Rust. Reverse index replay fell from 9.67 s to 0.022 s. Generated cases remain 5,000/5,000 before solve with 2,859 complete matches. Library 5/7, tutorials 3/7, steel exact before solve. The full pre-solve state matched. No end-to-end Rust time yet. [private-run details removed]

## 3–4. Domain inference and generation, 12:28 UTC

A dimension inferred from an equation fixed the two later execution-time GDX failures. Next are time observations and nonlinear compilation. The ten sparse speed fixtures match in 0.20 s Rust against 1.44 s Python. Full tests and public sweep pending. [private-run details removed]

## 4–5. Native IPOPT callbacks, 12:34 UTC

8,662 test matches, 827 differences, 5,284 gaps, 6,179/6,197 exact before solve. The 6,178 matching successes took 37.73 s in Python and 43.06 s including Python host startup in Rust. Random 2,859 equal and 5,000/5,000 before solve. Library 5/7, tutorials 3/7, steel exact before solve. Public rerun still active. The IPOPT 3.14.20 C interface returned the expected minimum, multipliers and iteration limit in isolation. Next are derivative execution and verification in generated nonlinear models.

## 4–6. Sparse derivatives and directed arithmetic, 12:45 UTC

The full public sweep now matches 170/304 with 47 differences, 87 open and 120/130 comparable pre-solve snapshots exact. The 56 matching successes took 25.56 s in Python and 13.88 s in Rust. The whole Rust sweep needed 1,413 s wall time including deadlines. Other groups are being replayed. Sparse Jacobian and weighted Hessian execution passes finite difference checks. The LP64 Linux native adapter now supports MPFR directed rounding. Next check the candidate against the source and collected graphs and finish the IPOPT path. [private-run details removed]

## 6. Independent nonlinear enclosures, 12:48 UTC

Tests 8,689 equal, 837 different, 5,247 gaps. Before solve 6,190/6,210. The 6,184 matching successes took 37.80 s in Python and 37.45 s in Rust including hosts. Library 5/7, tutorials 3/7, random 2,859/5,000, steel one exact before. Public unchanged. The two evaluation paths detect a residual lost in a folded constant. Next require both in the IPOPT path.

## 5–7. First square-system path, 12:51 UTC

The new CNS route checks original and folded residuals before returning status 16. Of 508 test jobs selected by CNS, 72 match, 92 differ and 344 are open. The public and full-test counts remain from the previous sweep. [private-run details removed]

## 4–7. First quadratic certificates and filtered keys, 13:02 UTC

Latest complete tests 8,761 equal, 885 different, 5,127 unsupported, 6,190/6,210 before solve. The 6,249 matching successes took 38.66 s Python and 42.78 s Rust including host startup. The next solver sweep has 3,288 random matches and 60 differences with 5,000/5,000 exact before solving. Next diagnose the coefficient check and continue through the square systems. [private-run details removed]
