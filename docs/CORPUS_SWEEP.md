# Corpus Sweep

`scripts/corpus_sweep.py` runs OpenGAMS over public GAMS models of economics, energy, climate and operations research and ranks what stops them ([#20](https://github.com/star-boy-95/opengams/issues/20)). The ranking decided which features were added.

```bash
python3 -I scripts/corpus_sweep.py --cache ~/corpus --json after.json --markdown after.md
python3 -I scripts/corpus_sweep.py --cache ~/corpus --only DICE     # one repository
```

A sweep takes one to two minutes. The first run also downloads about 25 MB.

## Rules

- **Licences.** The corpus has 47 repositories, each with an MIT, BSD, Apache-2.0 or CC0 licence file, at pinned commits ([list](#corpus)). The script downloads them to a folder that must lie outside this repository. No model is copied into OpenGAMS, and this page only holds counts and error messages. A copy of a GAMS Model Library file is not covered by the licence of the repository it was copied to; such files are recognised by the `SEQ=` in their title and left out. MANAGE-WB and GTAP files are not part of the corpus.
- **Clean room.** No GAMS system is involved. New features follow the public GAMS documentation.
- **Programs.** Every `.gms` file that no other file includes counts as a program. This heuristic also catches files that only work as a part of another program; they show up as undeclared symbols or undefined `%variables%`.
- **Limits.** Each program gets 5 seconds, no external commands (`--allow-exec` is off), and the files in its repository up to 500 KB. The numbers below are from Python 3.15 without optional packages. A linear model that `simplex` cannot solve in time may take HiGHS a moment.
- **What it does not show.** A program that runs to the end has been accepted and executed. The sweep does not compare its results with GAMS. The results of new features are checked in `tests/test_p2_corpus_coverage.py` against closed-form solutions or a second formulation of the same problem.

## Results

304 programs; "before" is `main` at `c1f88d1` and "after" is the P2 commit (`c9bd303`), prior to P3 adding `MINLP`/`MIQCP` support in `v0.3.0`.

| Outcome | Before | After |
|---|---:|---:|
| runs to the end | 77 | 98 |
| is accepted; a solve or a later statement needs more time | 23 | 60 |
| stops in run | 76 | 54 |
| stops in parse | 39 | 13 |
| stops in preprocess | 89 | 79 |

OpenGAMS accepted the whole program in 100 cases before and in 158 after.

### Before

The 25 categories in most repositories. One program can be in several.

| Rank | Category | Programs | Repositories |
|---:|---|---:|---:|
| 1 | input file missing from the repository | 44 | 18 |
| 2 | needs --allow-exec ($call, execute, embedded code) | 35 | 13 |
| 3 | undeclared symbol: a part of another program | 17 | 7 |
| 4 | time limit of the sweep | 25 | 5 |
| 5 | undefined %variable%: a part of another program | 6 | 4 |
| 6 | Unexpected token … at start of statement | 5 | 4 |
| 7 | Unterminated string literal | 5 | 3 |
| 8 | Domain violation for …: … is not a member of set … | 9 | 2 |
| 9 | Invalid compile-time expression …: unknown name … | 7 | 2 |
| 10 | Solve statement missing objective variable (minimizing/maximizing <var>) | 7 | 2 |
| 11 | A lag or lead cannot be part of an equation domain | 5 | 2 |
| 12 | Unknown solver …. Registered solvers: auglag, bnb, glpk, highs, ipopt, mcp, scipy, simplex | 4 | 2 |
| 13 | model type minlp | 3 | 2 |
| 14 | Expected OP(=), got IDENT(…) | 2 | 2 |
| 15 | Invalid compile-time expression …: expected a number, function or … at … | 2 | 2 |
| 16 | Unexpected character … | 2 | 2 |
| 17 | option work | 21 | 1 |
| 18 | option solver | 6 | 1 |
| 19 | Cannot read Define_sets_and_parameters.gms: … codec can't decode byte …x… in position …: invalid start byte | 4 | 1 |
| 20 | Non-finite numeric value (inf) in equation expression | 3 | 1 |
| 21 | Table entry … has dimension …, expected … | 3 | 1 |
| 22 | A put file that writes to the log (/…/) is not supported | 1 | 1 |
| 23 | Cannot read assert_that_set_is_empty.gms: … codec can't decode byte …xf… in position …: invalid start byte | 1 | 1 |
| 24 | Cannot read osemosys_dec.gms: … codec can't decode byte …xf… in position …: invalid start byte | 1 | 1 |
| 25 | Expected IDENT, got PUNCT(…) | 1 | 1 |

### After

| Rank | Category | Programs | Repositories |
|---:|---|---:|---:|
| 1 | input file missing from the repository | 50 | 18 |
| 2 | time limit of the sweep | 76 | 14 |
| 3 | needs --allow-exec ($call, execute, embedded code) | 36 | 13 |
| 4 | undeclared symbol: a part of another program | 19 | 7 |
| 5 | Unexpected token … at start of statement | 5 | 4 |
| 6 | undefined %variable%: a part of another program | 5 | 3 |
| 7 | model type minlp | 4 | 2 |
| 8 | Unexpected character … | 2 | 2 |
| 9 | needs the optional IPOPT | 2 | 2 |
| 10 | $abort: ####### CAN NOT FIND DATA FILE ####### | 1 | 1 |
| 11 | Domain violation for …: … is not a member of set … | 1 | 1 |
| 12 | Expected IDENT, got PUNCT(…) | 1 | 1 |
| 13 | Expected OP(=), got IDENT(…) | 1 | 1 |
| 14 | Expected PUNCT()), got OP(…) | 1 | 1 |
| 15 | Invalid compile-time expression …: expected a number, function or … at … | 1 | 1 |
| 16 | Malformed parameter data entry: missing value after (…,) | 1 | 1 |
| 17 | Undeclared symbol … | 1 | 1 |
| 18 | Unterminated string literal | 1 | 1 |
| 19 | directive $sysinclude | 1 | 1 |
| 20 | model type miqcp | 1 | 1 |
| 21 | model type mpec | 1 | 1 |
| 22 | … is already declared as alias, so it cannot be declared as set | 1 | 1 |

Most of what is left is not about the language: data that the repository does not contain, external commands, and parts of other programs. The rest is `MINLP`, `MIQCP` and `MPEC` ([#21](https://github.com/star-boy-95/opengams/issues/21)), MPSGE (`$sysInclude mpsgeset`), and programs with syntax errors of their own, such as unclosed quotes.

## What was added

| Gap | Seen in | Now |
|---|---|---|
| Ranges with blanks (`h01 *h24`), read as an element with a text | 20 files | Ranges with blanks, inside labels and descending; an impossible range is an error |
| Lags in the head of an equation (`kk(t+1)..`) | 10 files, among them DICE | A row for every element that exists |
| `%modelStat.optimal%`, `%solveLink.x%`, `%system.nullFile%` | 10 files | Supported |
| `$onDelim` data | 100 uses | Tables and lists |
| Options `solver`, `work`; solvers such as `cplex` | 31 programs | Options without effect here are accepted; the default solver stands in, with a warning |
| Files in the Windows code page | 6 programs | Read as Windows-1252 if they are not UTF-8 |
| Apostrophes, `&` and the like in descriptive text | 5 repositories | Accepted |
| Data for a parameter declared earlier with its domain | OSeMOSYS | Uses the declared domain, or that of the data |
| `x =l= inf` | 2 repositories | A row that always holds is not binding |
| Row labels such as `1 .2` or `coal .CH4` | 2 repositories | Read as tuples where the dimension asks for it |
| `maximize`, `minimum`, `us`; `display` without commas; `File log / '' /`; `$ifE set x`; a parameter called `pi`; `RMINLP` | 1 or 2 repositories each | Supported |

Requested in [#20](https://github.com/star-boy-95/opengams/issues/20) and subsequently implemented: implicit sets `i<`, the matching operator `:`, `$onEnd`, `$onPut`, and `abort.noError` ([#48](https://github.com/star-boy-95/opengams/issues/48), [#49](https://github.com/star-boy-95/opengams/issues/49)), and `sllog10`, `slrec`, `sqlog10`, `sqrec` ([#44](https://github.com/star-boy-95/opengams/issues/44)).

## Corpus

| Repository | Commit | Licence | Programs |
|---|---|---|---:|
| [BTU-EnerEcon/EM.POWER-INVEST](https://github.com/BTU-EnerEcon/EM.POWER-INVEST/tree/1db1b8c647a5f8fd61e84e8d337184375371fa47) | `1db1b8c647` | MIT | 5 |
| [GEG-ETHZ/ReEDS](https://github.com/GEG-ETHZ/ReEDS/tree/6bd3128796b51aa7453f59edbf981366f7f7a65f) | `6bd3128796` | MIT | 4 |
| [H2020-newTRENDs/GEM-E3-Code](https://github.com/H2020-newTRENDs/GEM-E3-Code/tree/a4d3ab66bdbe370e0aa42bafd399b051eaae7e63) | `a4d3ab66bd` | MIT | 1 |
| [JustusvLiebig/GAMS_Optimization](https://github.com/JustusvLiebig/GAMS_Optimization/tree/67cc677830ad6044b0672fac50ddacfa804738d1) | `67cc677830` | Apache-2.0 | 1 |
| [KUAtmos/AIMTechnology_core](https://github.com/KUAtmos/AIMTechnology_core/tree/8b2b5204ae372875f16779e6e5fc5ad095ae970c) | `8b2b5204ae` | Apache-2.0 | 8 |
| [NicholasHRoy/Haikuv3_CarbonScore](https://github.com/NicholasHRoy/Haikuv3_CarbonScore/tree/4a93804d5379b3c061d9c979210638c5e901d2a8) | `4a93804d53` | MIT | 23 |
| [OSeMOSYS/OSeMOSYS_GAMS](https://github.com/OSeMOSYS/OSeMOSYS_GAMS/tree/8f2f3207190bea4fca683ca97573b75c682039d9) | `8f2f320719` | Apache-2.0 | 1 |
| [SLUTorbjornJansson/batmodel](https://github.com/SLUTorbjornJansson/batmodel/tree/4cb1ad9457b6bcfbf4de983a168d47f34342c5f0) | `4cb1ad9457` | CC0-1.0 | 1 |
| [SuCCESsIAM/CLASH](https://github.com/SuCCESsIAM/CLASH/tree/7af390c54b5d5f997715992a1c69d04b587e2d54) | `7af390c54b` | MIT | 5 |
| [SuCCESsIAM/SuCCESsIAM](https://github.com/SuCCESsIAM/SuCCESsIAM/tree/22a1c69432826c2b7e7e1e9fef31b481afbb1c2c) | `22a1c69432` | MIT | 8 |
| [V1aGK/GAMS_Profit](https://github.com/V1aGK/GAMS_Profit/tree/478b1c6083096cec2c8475b8173d71554a4abf5b) | `478b1c6083` | MIT | 1 |
| [bleibowicz/urban_climate_mitigation](https://github.com/bleibowicz/urban_climate_mitigation/tree/9a45903f479cad7fd5b16decf7557489b4837762) | `9a45903f47` | Apache-2.0 | 1 |
| [cga203/BiBiCo_land](https://github.com/cga203/BiBiCo_land/tree/41999e31910320a13bbc79d1045f511be394cb59) | `41999e3191` | Apache-2.0 | 1 |
| [chauenstein/COALMOD-World_v2.0](https://github.com/chauenstein/COALMOD-World_v2.0/tree/1582018a5c4efdc387c8c764247c552b56afa748) | `1582018a5c` | MIT | 2 |
| [chrismuris/S-DICE](https://github.com/chrismuris/S-DICE/tree/2fd91db3f91d99e2cedcd971e6398aba0b2cc392) | `2fd91db3f9` | MIT | 4 |
| [d2p-finance/cfmm-numopt](https://github.com/d2p-finance/cfmm-numopt/tree/b42e8629115e6570ea4c978686c3bb19173d5071) | `b42e862911` | MIT | 11 |
| [datejada/SCUC-using-LODF](https://github.com/datejada/SCUC-using-LODF/tree/882eb1abbf88cdd7e2f9dc32395939a3e383e124) | `882eb1abbf` | MIT | 1 |
| [datejada/SIGASUS](https://github.com/datejada/SIGASUS/tree/4aaf3616bcdb575eb6bea682b0b40d594c987a07) | `4aaf3616bc` | MIT | 1 |
| [datejada/generation-expansion-planning-models](https://github.com/datejada/generation-expansion-planning-models/tree/5c3e6f65799b975f137108ce8806e5f9138528e6) | `5c3e6f6579` | MIT | 9 |
| [demigod-ares/Microgrid-Basics-GAMS-codes](https://github.com/demigod-ares/Microgrid-Basics-GAMS-codes/tree/346830d755504dc7cde0996c13aabfbad1d31083) | `346830d755` | MIT | 71 |
| [diw-berlin/dieter_old](https://github.com/diw-berlin/dieter_old/tree/9cb0aabf0c17fb0c9eea2f8b1d57cf10637c651a) | `9cb0aabf0c` | MIT | 2 |
| [ds2010/Covid-19](https://github.com/ds2010/Covid-19/tree/4f38f3c98502a9b25102a27419af52e189dbc8de) | `4f38f3c985` | MIT | 4 |
| [dzeke/CEE-6410-Rosenberg](https://github.com/dzeke/CEE-6410-Rosenberg/tree/fd4b6348834ee3ea3eea5803ea0ac90cacc52cff) | `fd4b634883` | BSD-3-Clause | 17 |
| [epri-dev/US-REGEN](https://github.com/epri-dev/US-REGEN/tree/5f0d2cca8d2eb2a9a20f3bf7c9b19394d75c9284) | `5f0d2cca8d` | BSD-3-Clause | 3 |
| [erezyerushalmi/Patent_Boxes_Tax_Credits](https://github.com/erezyerushalmi/Patent_Boxes_Tax_Credits/tree/cf0145d22fc1d8f2e5ccd95ef46727f8f07f898e) | `cf0145d22f` | MIT | 2 |
| [eunseong-park/mm2004-replication](https://github.com/eunseong-park/mm2004-replication/tree/100bb59fc883a44695be630096801fb73402d18f) | `100bb59fc8` | MIT | 1 |
| [frkunz/GAMS_PTDF_PSDF_LODF](https://github.com/frkunz/GAMS_PTDF_PSDF_LODF/tree/dbb761e0cab415d1215dacb6fd274a87824c5595) | `dbb761e0ca` | MIT | 1 |
| [frkunz/stELMOD](https://github.com/frkunz/stELMOD/tree/31c8a59f2d78bd751eebd7f260df74ca65a7a9a4) | `31c8a59f2d` | MIT | 1 |
| [highRES-model/highRES-GB](https://github.com/highRES-model/highRES-GB/tree/edad1399cb533f6da7c9b1cec9a886e5dab358e1) | `edad1399cb` | MIT | 1 |
| [iDesignRES/GGM](https://github.com/iDesignRES/GGM/tree/fa28dfd549011a91c15af2e2d8fe4fbfae24197b) | `fa28dfd549` | MIT | 7 |
| [iiasa/gams_stub](https://github.com/iiasa/gams_stub/tree/463a440ae3483ab241d7f1746ce38c086749f7fc) | `463a440ae3` | BSD-3-Clause | 1 |
| [jhultman/opti](https://github.com/jhultman/opti/tree/10d25d0bb7023d685709f1283f90198f32a8e67e) | `10d25d0bb7` | MIT | 7 |
| [kellinpelrine/VotingSim](https://github.com/kellinpelrine/VotingSim/tree/44b0b5e5f04f3897ef631a79efd4f0ddfe44c08b) | `44b0b5e5f0` | MIT | 1 |
| [lkarpavicius/Practice--vs-results-based-subsidies](https://github.com/lkarpavicius/Practice--vs-results-based-subsidies/tree/167fb2e38f772272cfd08d7778076a9c6da397c9) | `167fb2e38f` | MIT | 2 |
| [maranasgroup/Optimization_Methods_in_Metabolic_Networks](https://github.com/maranasgroup/Optimization_Methods_in_Metabolic_Networks/tree/f7577795b20ad9ea135108a7c4472da1785a446d) | `f7577795b2` | MIT | 28 |
| [merrickj/jmee2016](https://github.com/merrickj/jmee2016/tree/dcf767657302deae02b65a81e5d606d51d8667c8) | `dcf7676573` | MIT | 1 |
| [niclasmattsson/PhDenergymodels](https://github.com/niclasmattsson/PhDenergymodels/tree/58f0c08c20add806798f1c14cc33724fabdf6f81) | `58f0c08c20` | MIT | 5 |
| [paopis/REMES-EU](https://github.com/paopis/REMES-EU/tree/51799c64c01bc971875d1dd838a32b1bddd17d2e) | `51799c64c0` | Apache-2.0 | 1 |
| [paopis/REMES-EU-MultiFutures](https://github.com/paopis/REMES-EU-MultiFutures/tree/13d46a1bdb93ef54980e51ce56e8881773ee79f5) | `13d46a1bdb` | Apache-2.0 | 2 |
| [paopis/REMES-PATTERN](https://github.com/paopis/REMES-PATTERN/tree/43d9d743eb351a0ddb6581a47ed74a6fd2cc5a23) | `43d9d743eb` | Apache-2.0 | 4 |
| [ravulapreethi/Uncertainty_Optimization](https://github.com/ravulapreethi/Uncertainty_Optimization/tree/bf3223faff4cf6d83c220ab6b8aaa0e35d847eac) | `bf3223faff` | MIT | 4 |
| [shreeyashn20/Japan-Environmentally-Extended-Input-Output-Model](https://github.com/shreeyashn20/Japan-Environmentally-Extended-Input-Output-Model/tree/8bceb46b911fd3b23e6e92972bb98c9f60b858e6) | `8bceb46b91` | Apache-2.0 | 9 |
| [sina-04/GAMS-Optimization-Portfolio](https://github.com/sina-04/GAMS-Optimization-Portfolio/tree/8ebe1cade22a35fa40e0001cf7f5b1a70175dd13) | `8ebe1cade2` | MIT | 21 |
| [tommytommytommy/electricity-models](https://github.com/tommytommytommy/electricity-models/tree/6d9d79257e9352e0bac407f54cd87da5d3e723e7) | `6d9d79257e` | MIT | 2 |
| [witch-team/witch-cdr](https://github.com/witch-team/witch-cdr/tree/be34a2ee8c9da070eabfc90e074630ed2e75b173) | `be34a2ee8c` | Apache-2.0 | 5 |
| [witch-team/witchmodel](https://github.com/witch-team/witchmodel/tree/ae0804599f40c0f0bafbc4326e26a57a15008b09) | `ae0804599f` | Apache-2.0 | 9 |
| [xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives](https://github.com/xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives/tree/cbfe6fc60aaf963f50668ad491ca7b2fa00256ba) | `cbfe6fc60a` | Apache-2.0 | 4 |

