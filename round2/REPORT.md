# OpenGAMS 0.6.4 against published GAMS results · round B

## 1. Numbers

**58 new program files attempted, 55 with paired output, 54 with at least one comparable numeric field.** The 55 include a MIP with no returned incumbent, for which only status could be checked. There were 39 listing cases from ten GitHub repositories, 15 MCP programs from one replication package, one two-solve electricity investment MIP, and three blocked energy models. Files and variants are counted separately. Two old controls are excluded.

|Reference|Compared|Within print precision or tight tolerance|Close only|EPS vs zero|Different or returned NA|Unpaired in selected range|
|---|---:|---:|---:|---:|---:|---:|
|Listings|50,093|42,616|47|77|7,353|1,250|
|Excel, CSV and GDX|7,714|7,485|195|included as zero|34|0|
|Total|57,807|50,101|242|77|7,387|1,250|

**50,420 agree including close and EPS cases.** These are field comparisons, including bounds, infinities, solver failures and unavailable values. They are not independent tests of accuracy. Restricting to listing marginals gives 5,317 comparisons, 1,453 within print precision, 43 close, 77 EPS versus zero and 3,744 different. Of these differences, 3,396 are unavailable prices in two MIPs. Listing status codes are separate, 89/102 agree over 51 solves. SIGASUS includes four status fields in its CSV. The three blocked cases and absent workbook sheets are outside these denominators.

Screened 44 of 47 pinned corpus trees by filename, excluding the three REMES trees after an independent source check. Queried GitHub for MCP/CNS with MODEL STATUS, CONOPT, LOCALLY OPTIMAL, INTEGER SOLUTION with MARGINAL and CPLEX with MARGINAL. Of 19 additional pinned repositories, 131 matched source/listing pairs were staged (one further request hit HTTP 429). Chose a mix of integer, nonlinear, water and teaching cases. Also searched Zenodo, Mendeley Data, OSF, openICPSR and Dataverse. The main new evidence comes from [James Markusen, Exploiting complementarity in applied general-equilibrium models](https://doi.org/10.17632/rdgn68nr76.1), CC BY 4.0. The author identifies the spreadsheets as GAMS simulation outputs. The inner archive matched the publisher's SHA-256.

## 2. Findings and unresolved differences

### 1. Generated model size silently includes identities

SOAIQ (33) reports 201 equations in GAMS and 205 in OpenGAMS. The listing has only ET.WA and WA.ET for each of Res3 and Res4. OpenGAMS also prints ET.ET and WA.WA for both, where the same variable cancels on both sides. In problem5 (5), GAMS has 1,463 rows, OpenGAMS 1,475. The 12 extra girencikan(0,k) rows each read 0 ≥ 0 because the summation conditions exclude the first city. Nonzero counts agree in case 5. Both size differences repeated in the clean installation.

Minimal independent example in b/cancel.gms, identical in both environments. The displayed m.numequ is 5, versus 3 by applying the published SOAIQ row pattern. The latter is an inference, not a real GAMS run of this example.

```gams
Set i /a,b/; alias(i,j);
variables x(i,j),z; equations sym(i,j),cost;
sym(i,j).. x(i,j)=e=x(j,i);
cost.. z=e=0;
model m /all/; solve m using lp minimizing z; display m.numequ;
```

See [GAMS equation listings and model statistics](https://www.gams.com/latest/docs/UG_GAMSOutput.html) and [model attributes](https://www.gams.com/latest/docs/UG_ModelSolve.html). The published listings establish which rows GAMS actually retained. Removing just the four diagonal rows in SOAIQ produced the same size but IPOPT failed restoration. Thus their presence does not by itself explain the solver failure.

### 2. A macro expanding to a comment in column one causes a parse error

GGM 45.7.0 reaches the MGET MIP equation listing. DIETER 25.1.2 reaches its input GDX reads and LP solve line. With execution disabled, OpenGAMS first stops at spreadsheet calls. Taking the supplied GDX instead and omitting external calls exposes Unexpected '*' at load_input_from_Excel_v0_2_0.gms:411 and dataload.gms:403, respectively. Both confirmed with clean/bin/python. GGM sets Verify to an asterisk before a conditional include. DIETER expands skip_Excel on its own line. The published sources and listing prefixes are in b/GGM and b/prosumage.

```gams
$setglobal off '*'
%off%$include missing.gms
scalar a /1/; display a;
```

Both installations reject line 2 column 1. The expected effect is to comment out the include. See [GAMS comments](https://www.gams.com/latest/docs/UG_GAMSPrograms.html) and [compile-time substitution](https://www.gams.com/latest/docs/UG_DollarControlOptions.html). The manuals explain both features separately. The evidence for their combination is the published programs, not a direct GAMS run of b/star.gms.

### 3. Optimal MIP with 602 unavailable prices

In new5 (10), GAMS/CPLEX reports 715.1155, model/solver 8/1, relative gap 0.000093. HiGHS reaches the same objective, 1/1, but explicitly reports fixed-model marginals unavailable. All 317 equation and 285 variable marginals are NA, including obj.m where GAMS prints 1. Both installations report 471,488 iterations. The remaining-budget calculation in the installed solvers/base.py subtracts this from the default 100,000 before the fixed LP in solvers/registry.py. With only iterlim raised to 10,000,000, the clean rerun recovered every price. Across all 2,409 fields there were 2,369 print matches and 40 EPS/zero cases.

Independent b/mip.gms reproduces this on both installs. One iteration, optimum 35, gain.m NA at iterlim 1 and 1 at 100000. The first example in b/budget.gms took zero iterations and correctly retained prices.

```gams
option iterlim=1;
set i /1*9/; binary variable b(i); variable z;
equations cap, gain;
cap.. sum(i,ord(i)*b(i)) =l= 20;
gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
model m /all/; solve m using mip maximizing z; display gain.m;
```

This is a reproducible coverage gap. [GAMS marginal options](https://www.gams.com/latest/docs/UG_GamsCall.html) allow requested marginals to be unavailable. [CPLEX fixed-problem pricing](https://www.gams.com/latest/docs/S_CPLEX.html) explains the reference. The observed warning matters, and these NA values must not be interpreted as zero.

### 4. Table A2-2 remains unresolved

Markusen SHEET3 K5:P12 is explicitly labeled 487.5, as in the program. All eight populated K1/K2 values match. All 25 K3–K7 cells differ after line 241 fixes the incumbent firm counts. K3 I1 is 0.1487796501 published vs 0.1488009358 here. K7 I1 is 0.9067757133 vs 0.5327781749. Both environments agree with each other. After the intentional zero-iteration calibration, every solve reports success. The final start is already a solution. No GAMS statuses, underlying incumbent levels or full residuals accompany the table.

The source sets domestic entry to 0.5 but foreign entry to 0.25 at K5. A diagnostic with both at 0.5 gave K7 I1 of 0.751450. Leaving both incumbent vectors free instead gave 7.167671. Neither reproduces the table, and the first mismatch predates K5. No cause established. This is an unresolved output difference, not a demonstrated solver defect or evidence of multiple optima. The first divergent step is K3 in the supplied table program. No smaller independent model was established. See [GAMS fixed variable attributes](https://www.gams.com/latest/docs/UG_Variables.html) and [MCP matching](https://www.gams.com/latest/docs/UG_ModelSolve.html).

### 5. Solver outcomes, source discrepancies and comparison checks

- SIGASUS publishes 1/1 for both runs. In both installations the bilevel run stopped at the HiGHS time limit with 8/3, profit 1300.0525 vs 1430.8775 and cost 530.7875 vs 399.9625. Centralized cost 333.943 and all other centralized economics match. Status 8/1 reflects an unproven requested zero gap according to the clean solver message. All 22 CSV fields were cross-checked with the workbook. See [status meanings](https://www.gams.com/latest/docs/UG_GAMSOutput.html).
- Cases 5–9, 11 and 12 hit resource limits in both environments. 5–7 have worse minimization objectives, 9 a lower incumbent, 8 and 12 the same rounded objective and 11 no solution. Case 33 gives an invalid final iterate of 264194422.14 vs 0.2449, with model/solver 12/3 and a different failed iterate on repetition. No optimality claim. Cases 35 and 37 return local status 2 rather than CONOPT's 1 at the same objectives, confirmed clean. The linear DNLP in b/local.gms also gives 2 with the IPOPT local convergence message.
- Cases 2, 3 and 16 have different levels but equal objectives. In b/alt.py the reference vectors satisfy the generated linear rows within propagated printing uncertainty and the OpenGAMS vectors satisfy them within 1e-6. Both solves in 16 were checked. Case 114 has the same 313040 objective and levels. Water balance in period 2 equals the reservoir limit row plus storage(2). Its price moves from EPS to 100 as the limit price falls from 100 to zero and the storage reduced cost falls from zero to −100. This preserves stationarity. The clean run repeats all three.
- Case 15 excludes i=j in the current single_tour_covering_constraint. The listing echo at line 58 lacks this filter. Five absent rows explain 20 unpaired fields. Case 11 accounts for 1,229 and case 4 for one NA objective. The 103 extra OpenGAMS fields consist of 64 from the identities above and 39 extra sparse display entries. They are excluded from the published-field totals.
- Fig4 line 245 and Fig6 line 252 omit a comma between RESULTS1ax and RESULTS1b. Both installations reject the following comma. The minimal b/disp.gms is `scalars a /1/, b /2/, c /3/; display a b, c;`. Inserting one comma in each copy gives the workbook results below. [The DISPLAY grammar](https://www.gams.com/latest/docs/UG_DisplayStatement.html) shows commas, so the outputs alone do not establish that the exact unedited sources compiled. No parser fault assigned for this case.

## 3. All attempted programs

### Published spreadsheets, CSV and binary GDX

All Fig and Table rows are Markusen MCPs, [version 1](https://data.mendeley.com/datasets/rdgn68nr76/1), CC BY 4.0. The 15 programs made 433 solve calls including initialization. The outputs specify neither GAMS version nor solver. The 14 figure programs account for 7,659 observations including 90 GDX values from Fig6 RESULTS1h, counted separately from any overlapping Excel values. All are within at least the loose tolerance. The other source is [datejada/SIGASUS](https://github.com/datejada/SIGASUS/tree/4aaf3616bcdb575eb6bea682b0b40d594c987a07), MIT, MIP, GAMS version and actual solver not recorded in the CSV (source writes cplex.opt). Sizes here are OpenGAMS equations × variables. Model and solver status are absent from the Markusen exports. The common first 6/2 status coincides with explicit ITERLIM=0 calibration.

|Program|Solves × size|Compared|Tight|Close|Different|Working copy|
|---|---|---:|---:|---:|---:|---|
|Fig2-A-Bertrand|27 × 32×32|420|411|9|0|export omitted|
|Fig2-A-Cournot|27 × 27×27|420|383|37|0|export omitted|
|Fig2-A-LGMC|27 × 32×32|470|396|74|0|export omitted|
|Fig2-B-Bertrand|25 × 32×32|396|389|7|0|export omitted|
|Fig2-B-Cournot|24 × 27×27|355|337|18|0|export omitted|
|Fig2-B-LGMC|24 × 32×32|396|373|23|0|export omitted|
|Fig3-B|54 × 32×32|868|863|5|0|as supplied|
|Fig4 5a 5b|27 × 123×123|582|582|0|0|repaired DISPLAY|
|Fig6a 6b|27 × 123×123|780|766|14|0|repaired DISPLAY|
|Fig7-A|28 × 173×173|300|297|3|0|as supplied|
|Fig7-B|28 × 173×173|425|423|2|0|as supplied|
|Fig8-A|27 × 129×129|701|700|1|0|as supplied|
|Fig8-B|27 × 129×129|859|859|0|0|as supplied|
|Fig8-C|52 × 123×123|687|685|2|0|export omitted|
|SIGASUS|2 × 7274×4447; 1489×1015|22|13|0|9|export omitted|
|Table A2-2|9 × 123×123|33|8|0|25|as supplied|

### Published listings

Identifiers map to lines of b/collect.log. Links point to the full pinned commit. A dash means no root license found. Size is printed equations × variables for solve one followed by solve count. Status is GAMS model/solver → OpenGAMS model/solver with identical pairs collapsed. Verdict columns count print matches, close, EPS versus zero, and differences. Objective comparisons in notes give OpenGAMS first. Each b/listN.json records every solve summary and category counts, with the largest 50 discrepancies. The corresponding .txt is OpenGAMS output.

|ID|Source · file, commit and license|Type, size and solves|GAMS and solver|Statuses|Paired/available|Print/close/EPS/different|Result|
|---|---|---|---|---|---:|---:|---|
|2|[its-meseba · problemset-1/problem1](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 53×81 ×1|37.1.0 CPLEX|1/1→1/1|546/546|519/0/8/19|same 24, levels differ|
|3|[its-meseba · problemset-1/problem3](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 277×181 ×1|37.1.0 CPLEX|1/1→1/1|1870/1870|1794/0/36/40|same 3184, levels differ|
|4|[its-meseba · problemset-1/problem4](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 317×213 ×1|37.1.0 CPLEX|10/1→10/1|1/2|1/0/0/0|both infeasible, objective NA|
|5|[its-meseba · problemset-1/problem5](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 1463×1331 ×1|37.1.0 CPLEX|8/1→8/3|11205/11205|8220/0/0/2985|5358.2 vs 5189.2, no prices|
|6|[its-meseba · problemset-2/new1](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 1082×995 ×1|37.1.0 CPLEX|8/8→8/3|6232/6232|5492/1/0/739|516.8507 vs 515.1155|
|7|[its-meseba · problemset-2/new2](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 1082×995 ×1|37.1.0 CPLEX|8/8→8/3|6232/6232|6036/0/0/196|515.6123 vs 512.0006|
|8|[its-meseba · problemset-2/new3](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 1082×995 ×1|37.1.0 CPLEX|8/8→8/3|6232/6232|5509/0/0/723|same 515.255, levels differ|
|9|[its-meseba · problemset-2/new4](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 623×569 ×1|37.1.0 CPLEX|8/8→8/3|3577/3577|3108/2/0/467|621.843 vs 621.8763|
|10|[its-meseba · problemset-2/new5](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 317×285 ×1|37.1.0 CPLEX|8/1→1/1|2409/2409|1807/0/0/602|715.1155, no prices|
|11|[its-meseba · problemset-2/new6](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 164×143 ×1|37.1.0 CPLEX|8/1→14/3|0/1229|0/0/0/0|no incumbent vs 2115.1155|
|12|[its-meseba · problemset-2/new7](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 1082×995 ×1|37.1.0 CPLEX|8/8→8/3|6232/6232|5515/0/0/717|same 515.0918 rounded|
|13|[its-meseba · problemset-3/general_resource_allocation_problem](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 10×6 ×1|37.1.0 CPLEX|1/1→1/1|74/74|74/0/0/0|match incl. EPS/close|
|14|[its-meseba · problemset-3/models_of_discrete_location](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 14×49 ×1|37.1.0 CPLEX|1/1→1/1|265/265|263/0/2/0|match incl. EPS/close|
|15|[its-meseba · problemset-3/problem_3](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 36×36 ×1|37.1.0 CPLEX|1/1→1/1|275/295|265/0/10/0|source changed, 5 fewer rows|
|16|[its-meseba · problemset-3/problem_5](https://github.com/its-meseba/Optimization-GAMS/tree/0cb1a1afdbc2fedb6bd4e943c11158e85cd266d7) 0cb1a1afdb · —|MIP 41×43 ×2|37.1.0 CPLEX|1/1→1/1|682/682|592/0/12/78|same 2487 and 2019, levels differ|
|33|[JosePaor · SOAIQ](https://github.com/JosePaor/ChemBIP/tree/e33ade0034330cd77cf19b0cd5dabc7ceb19cb71) e33ade0034 · GPL-3.0|NLP 201×229 ×1|44.4.0 CONOPT|2/1→12/3|1730/1730|911/35/0/784|failed iterate, see below|
|35|[jasminnassarA · intro_gams/exercise16](https://github.com/jasminnassarA/Introduction-Programmes-/tree/c94c0c0416b177532c348b056c01dd928cdd1064) c94c0c0416 · —|DNLP 4×5 ×1|41.4.0 CONOPT|1/1→2/1|37/37|33/0/4/0|4000, local status|
|37|[jasminnassarA · intro_gams/intro](https://github.com/jasminnassarA/Introduction-Programmes-/tree/c94c0c0416b177532c348b056c01dd928cdd1064) c94c0c0416 · —|DNLP 2×2 ×1|41.4.0 CONOPT|1/1→2/1|17/17|15/0/2/0|8, local status|
|64|[Vidianos-Giannitsis · LCA/gams_waste_treatment/waste_model1](https://github.com/Vidianos-Giannitsis/Process-Design/tree/4d147b3c7e497fb33059d2a2b3c0de2fa98695d6) 4d147b3c7e · —|NLP 4×5 ×10|24.8.5 CONOPT|2/1→2/1|422/422|411/9/2/0|match incl. EPS/close|
|83|[AggieNommaste · Dual Formulation/Dual Formulation HW2](https://github.com/AggieNommaste/CEE-6410/tree/8cb259b44b85c7f4451fb8c2b614aea9b6afe0f1) 8cb259b44b · —|LP 5×3 ×2|54.4.0 CPLEX|1/1→1/1|66/66|66/0/0/0|match incl. EPS/close|
|84|[AggieNommaste · HW3/reservoir_operation](https://github.com/AggieNommaste/CEE-6410/tree/8cb259b44b85c7f4451fb8c2b614aea9b6afe0f1) 8cb259b44b · —|LP 10×10 ×1|54.4.0 CPLEX|1/1→1/1|81/81|81/0/0/0|match incl. EPS/close|
|85|[AggieNommaste · HW4/more_complicated_reservoir_operation](https://github.com/AggieNommaste/CEE-6410/tree/8cb259b44b85c7f4451fb8c2b614aea9b6afe0f1) 8cb259b44b · —|LP 32×31 ×1|54.4.0 CPLEX|1/1→1/1|253/253|253/0/0/0|match incl. EPS/close|
|86|[AggieNommaste · Mixed Integer Problem/MIP_1a](https://github.com/AggieNommaste/CEE-6410/tree/8cb259b44b85c7f4451fb8c2b614aea9b6afe0f1) 8cb259b44b · —|MIP 12×13 ×1|54.4.0 CPLEX|1/1→1/1|85/85|85/0/0/0|match incl. EPS/close|
|90|[gabisanju · Ex2-1-labor](https://github.com/gabisanju/CEE6410-GabiSanchoJuarez/tree/078caf414d9a75215c24dcde6ec32a7dc2d31512) 078caf414d · BSD-2|LP 4×3 ×1|47.6.0 CPLEX|1/1→1/1|29/29|29/0/0/0|match incl. EPS/close|
|91|[gabisanju · Ex2-1](https://github.com/gabisanju/CEE6410-GabiSanchoJuarez/tree/078caf414d9a75215c24dcde6ec32a7dc2d31512) 078caf414d · BSD-2|LP 3×3 ×1|47.6.0 CPLEX|1/1→1/1|25/25|25/0/0/0|match incl. EPS/close|
|93|[gabisanju · HW-4](https://github.com/gabisanju/CEE6410-GabiSanchoJuarez/tree/078caf414d9a75215c24dcde6ec32a7dc2d31512) 078caf414d · BSD-2|LP 5×3 ×1|47.6.0 CPLEX|1/1→1/1|33/33|33/0/0/0|match incl. EPS/close|
|94|[gabisanju · HW-5](https://github.com/gabisanju/CEE6410-GabiSanchoJuarez/tree/078caf414d9a75215c24dcde6ec32a7dc2d31512) 078caf414d · BSD-2|LP 32×31 ×1|47.6.0 CPLEX|1/1→1/1|253/253|252/0/1/0|match incl. EPS/close|
|98|[PatrickA0 · HW4-excess_water](https://github.com/PatrickA0/Archibald/tree/afd838b205fa9536eef85ca150e1e31e50bdd7f8) afd838b205 · BSD-2|LP 5×3 ×1|47.6.0 CPLEX|1/1→1/1|33/33|33/0/0/0|match incl. EPS/close|
|99|[PatrickA0 · HW5_ReservoirProblem](https://github.com/PatrickA0/Archibald/tree/afd838b205fa9536eef85ca150e1e31e50bdd7f8) afd838b205 · BSD-2|LP 32×31 ×1|47.6.0 CPLEX|1/1→1/1|253/253|253/0/0/0|match incl. EPS/close|
|100|[PatrickA0 · HW6_dual](https://github.com/PatrickA0/Archibald/tree/afd838b205fa9536eef85ca150e1e31e50bdd7f8) afd838b205 · BSD-2|LP 5×3 ×2|47.6.0 CPLEX|1/1→1/1|66/66|66/0/0/0|match incl. EPS/close|
|101|[adrienne-usu · Ex2-1 Labor](https://github.com/adrienne-usu/CEE-6410-McKell/tree/2678a47b797bc00b2ff542d181c605fc786dc3a8) 2678a47b79 · BSD-2|LP 4×3 ×1|47.6.0 CPLEX|1/1→1/1|29/29|29/0/0/0|match incl. EPS/close|
|102|[adrienne-usu · HW 3 GAMS](https://github.com/adrienne-usu/CEE-6410-McKell/tree/2678a47b797bc00b2ff542d181c605fc786dc3a8) 2678a47b79 · BSD-2|LP 5×3 ×1|47.6.0 CPLEX|1/1→1/1|33/33|33/0/0/0|match incl. EPS/close|
|106|[adrienne-usu · HW5 GAMS](https://github.com/adrienne-usu/CEE-6410-McKell/tree/2678a47b797bc00b2ff542d181c605fc786dc3a8) 2678a47b79 · BSD-2|LP 26×25 ×1|47.6.0 CPLEX|1/1→1/1|205/205|205/0/0/0|match incl. EPS/close|
|113|[fugalmatt · Homework 5 new](https://github.com/fugalmatt/CEE-6410-Fugal/tree/bb86a4b7f33b9d6b743ee8af3897315b79e6d273) bb86a4b7f3 · —|LP 26×25 ×1|47.6.0 CPLEX|1/1→1/1|205/205|205/0/0/0|match incl. EPS/close|
|114|[fugalmatt · Homework 6 MIP](https://github.com/fugalmatt/CEE-6410-Fugal/tree/bb86a4b7f33b9d6b743ee8af3897315b79e6d273) bb86a4b7f3 · —|MIP 12×14 ×1|47.6.0 CPLEX|1/1→1/1|105/105|102/0/0/3|3 alternative prices|
|120|[SebasMG0 · EjDieta/dietaGen](https://github.com/SebasMG0/MOS/tree/3eb1c0f7fc1dfbd311ecf7d30f84385ca549f3a3) 3eb1c0f7fc · —|LP 6×5 ×1|45.7.0 CPLEX|1/1→1/1|50/50|50/0/0/0|match incl. EPS/close|
|121|[SebasMG0 · EmpleadosIT/EmpleadosIT](https://github.com/SebasMG0/MOS/tree/3eb1c0f7fc1dfbd311ecf7d30f84385ca549f3a3) 3eb1c0f7fc · —|MIP 9×17 ×1|45.7.0 CPLEX|1/1→1/1|109/109|109/0/0/0|match incl. EPS/close|
|122|[SebasMG0 · Knapsack/knapsack](https://github.com/SebasMG0/MOS/tree/3eb1c0f7fc1dfbd311ecf7d30f84385ca549f3a3) 3eb1c0f7fc · —|MIP 2×6 ×1|45.7.0 CPLEX|1/1→1/1|37/37|37/0/0/0|match incl. EPS/close|
|123|[SebasMG0 · Lab 2/1.Procesamiento](https://github.com/SebasMG0/MOS/tree/3eb1c0f7fc1dfbd311ecf7d30f84385ca549f3a3) 3eb1c0f7fc · —|LP 11×13 ×1|45.7.0 CPLEX|1/1→1/1|105/105|105/0/0/0|match incl. EPS/close|

### Blocked energy programs

|Source|Published evidence|Result|
|---|---|---|
|[iDesignRES/GGM](https://github.com/iDesignRES/GGM/tree/fa28dfd549011a91c15af2e2d8fe4fbfae24197b), MIT|MGET Spain 2040 4_0 MIP, GAMS 45.7.0. Read 35,761 result and 52,219 variable records. Solver and original matrix size unverified.|0 compared. External GDXXRW disabled, then macro failure above. A further copy bypassing the verification block did not return a solution under the memory cap.|
|[gunthecl/prosumage](https://github.com/gunthecl/prosumage/tree/2d9a4073e7077742714cd7f8de5648cfb2861e96), license unverified|Modified_MCP DIETER, GAMS 25.1.2. 245,363 published records across 12 symbols. Listing prefix numbers the LP solve and leaves the MCP line unnumbered. Solver and matrix size unverified.|0 compared. External call disabled, then macro failure with both supplied input GDX files present.|
|[chauenstein/COALMOD-World_v2.0](https://github.com/chauenstein/COALMOD-World_v2.0/tree/1582018a5c4efdc387c8c764247c552b56afa748), MIT, [Zenodo](https://doi.org/10.5281/zenodo.7077678)|MCP, OpenGAMS sizes 10311×10311 and 9275×9464. GAMS version and solver unknown. No numeric cached values in Report H across the workbook's 263,764 rows.|0 compared. After disabled external call, used the built-in workbook importer for nine symbols. Average price divides by zero at report line 114. Clean run omitting reporting returned 6/3 on both solves with 450 and 9,228 failed complementarity conditions.|

## 4. Scope, checks and remaining gaps

- Used uv CPython 3.12.16 and PyPI opengams[all]==0.6.4 in b/.venv and a second environment b/clean from the cached wheels. No worktree imports. Runs printed the package path, recorded in the job logs. No real GAMS run, shell execution by the models, or vendor solver installation. No benchmark times reported because load varied. Work ran at nice 10 with OMP and OpenBLAS set to one, a 1,900,000 KiB per-process virtual-memory ceiling and a five-minute initial alarm. Resource interruptions may vary with host load.
- The copied first-round comparator checks solve summaries, solution levels, bounds, prices and numeric displays. It accepts 0.501 units of the last printed place, then a looser absolute 1e−5 or relative 1e−4. A three-column header now prevents numeric row labels being mistaken for a fourth value. Case 86 went from 64 missing fields to all 85 matching. No unparsed lines reported for selected cases. The two GPL [r-forge/electricity](https://github.com/r-forge/electricity/tree/71b37cb0f694907801eeef6112401d6cbb3cfb5c) controls ex_monopoly and ex_oligopoly matched 69 fields plus two EPS/zero pairs. Checked profit(Player1) manually in ex_oligopoly, level 97 and marginal 40 in both.
- Excel/GDX/CSV use absolute or relative 1e−8 for the tight category and the same looser threshold as listings. The workbook tool reads populated numeric cells and Eps in declared GDXXRW ranges. It matches scenario and column labels, uses unique TCOST values for rewritten row labels, maps the unlabeled Fig2-B LGMC single profit-share column to PROFSHR, and treats missing sparse results1d records as zero. It excludes the added domestic sales series in Fig6 and chart, formatting and derived areas. Fig8-A has no SHEET4 for the last three declared ranges. No implied blank zeros counted. Fig2-A Bertrand SHEET2 C4 gives 1.9640058042987805 vs 1.9640058042961654. Fig6 binary J1,I1 gives 0.012917734709146122 vs 0.012917734709146155.
- Original programs ran first without external execution. For blocked final exports the rerun stops at the first execute_unload, preserving the calculation. Where the author put $exit before exports, the export statements only identify workbook coordinates. The two comma repairs are separately identified. Workbook agreement does not validate unreported intermediate solves or marginals. No comparison of the separate observational market-share spreadsheet, chart sheets or extra scenarios.
- Skipped REMES-EU when InputParameters.gms line 278 identified GTAP content. The independent staging copy was discarded and no model or results used. No claims about other excluded data. Search leads include [ECHO-Global](https://zenodo.org/records/14391182) and the remaining unrun pairs in b/collect.log. The other archive searches did not yield another verified combination of eligible input and output in this pass. The GitHub sample is selective and includes related teaching exercises.
- For repeat instructions see b/tool/README.md. From b run `nice -n 10 bash repeat.sh`. This serial replay uses fresh working copies and existing environments. Its individual comparison stages were exercised, the assembled wrapper syntax-checked only. See b/cells-*.csv for every workbook comparison, b/listN.json and b/listN.txt for listings, b/cleanN.json and b/diagnosticN.json for follow-ups, and b/probes.py and b/knap.py for small examples. Each staged source directory carries SOURCE.md. The narrative and original tables refer to the first runs.

REPORT_COMPLETE
