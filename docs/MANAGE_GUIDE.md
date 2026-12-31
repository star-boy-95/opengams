# Running MANAGE-WB with OpenGAMS

MANAGE-WB is a dynamic CGE model of the World Bank, written in GAMS. This guide shows how to run it with OpenGAMS, without a GAMS installation. You type the commands in a terminal; no programming is needed.

OpenGAMS is an independent project. It is not affiliated with GAMS Development Corp. or the World Bank. The model and its data belong to their authors. OpenGAMS downloads them from [worldbank/MANAGE-WB](https://github.com/worldbank/MANAGE-WB) when you ask for it.

**Tested with:** Ghana (`GHA`), GTAP 9, 2015 to 2050, and the scenarios `none` and `numtest`. Results for other countries and scenarios have not been compared with GAMS. Many other countries do not run yet: see [Which countries run](#which-countries-run).

---

## 1. Install

Create and activate a virtual environment as shown in the [README](../README.md#install). Then:

```bash
pip install "opengams[manage]"
opengams doctor --manage
```

`doctor` checks your computer. The line `Status` should say `MANAGE workflows: READY`. If a line starts with `[FAIL]`, do what it says after `Fix:`.

You need about 1 GB of free disk space (110 MB for the model, and 300 MB or more for each run) and about 1.5 GB of free memory for a run.

## 2. Create a project

```bash
opengams manage setup ./my-manage-project
```

This downloads the model (about 110 MB) and creates the folder `my-manage-project`:

- `model/`: the model. A run works on a copy and does not change it.
- `manage.toml`: your settings, such as country, years and scenarios. You can edit it with a text editor.
- `inputs/`: a place for your own data files.
- `runs/`: the results, one folder for each run.

To set other values from the start, add for example `--to 2030 --scenarios none`. Later, change them in `manage.toml`.

**Without internet:** give the path of a downloaded archive or folder of MANAGE-WB:

```bash
opengams manage setup ./my-manage-project --archive /path/to/MANAGE-WB.tar.gz
opengams manage setup ./my-manage-project --source-dir /path/to/MANAGE-WB
```

You can run `setup` again to restore `model/`. It keeps your settings, inputs and runs. If you have edited files in `model/`, it stops; with `--force` it deletes your changes.

## 3. Run

```bash
opengams manage run ./my-manage-project
```

**Permission.** MANAGE-WB starts programs on your computer, for example to copy files. OpenGAMS therefore shows what it found and asks once: `Approve running this pinned model ...? [y/N]`. Type `y`. If a file in `model/` changes, it asks again. In a script nobody can answer: look at `model/` first, then add `--trust-model`.

**Steps.** A run prepares the data, solves the baseline year by year, and then solves the scenarios. A full run takes between 5 and 25 minutes, depending on your computer. Try a short one first:

```bash
opengams manage run ./my-manage-project --to 2016
```

**What you see.** Lines such as `[ 27.1%] [baseline] Solved cge_test (2016): SOLVED` show the progress. Messages about records `outside the domain left out` come from the data of other regions.

Common options:

| Option | Meaning |
|---|---|
| `--to 2030` | Last year |
| `--scenarios none,numtest` | Scenarios to run after the baseline. Their names are those of the files in `model/inc/shockFiles`, without `.inc`. After a wrong name, OpenGAMS lists them |
| `--country GHA` | Country or region (GTAP code) |
| `--jobs 2` or `-j 2` | [Two scenarios at the same time](#run-scenarios-at-the-same-time--j) |
| `--sam FILE.xlsx` | [Your own SAM](#5-use-your-own-sam) |
| `--reference-dir FOLDER` | Compare with the files `macro.csv` and `sector_output_xp.csv` in this folder |
| `--sam-sensitivity` | Also test which sectors react strongly to small changes in the balanced SAM. Not possible with your own SAM |
| `--resume RUN_FOLDER` | Continue an interrupted run |
| `--json` | Print the result as JSON, for scripts |

OpenGAMS checks your choices before the run starts. If one cannot be used, such as a wrong scenario name or a misspelled setting, it stops with a message.

### Which countries run

This table shows how far version 0.5.0 gets with the GTAP 9 data of the model: the data step and the baseline of 2015 and 2016, for all 140 countries and regions. "Runs" only means that every year was solved. The results were compared with GAMS for Ghana alone, and later years can still fail.

| Result | Number | Countries and regions (GTAP codes) |
|---|---:|---|
| Runs | 110 | ALB ARE ARG ARM AZE BEL BEN BFA BGD BGR BHR BLR BOL BRA BRN BWA CAN CHL CHN CIV CMR COL CRI CYP CZE DEU DNK DOM ECU ESP EST ETH FIN FRA GBR GEO GHA GIN GRC GTM HKG HND HRV HUN IDN IND IRL IRN ISR ITA JAM JOR JPN KAZ KHM KOR KWT LAO LKA LTU LUX LVA MAR MDG MEX MLT MNG MOZ MUS MWI MYS NAM NGA NIC NLD NOR NPL NZL OMN PAK PER PHL POL PRI PRT PRY QAT ROU RUS RWA SAU SEN SGP SLV SVK SVN SWE TGO THA TTO TUN TWN TZA UGA UKR URY VNM ZAF ZMB ZWE |
| Stops in the baseline: in the first year, one of the solves has more free variables than equations | 5 | AUS AUT CHE TUR USA |
| Stops in the baseline: no solution confirmed for a year | 5 | EGY (2015), KEN KGZ PAN VEN (2016) |
| No population projections in the data of the model, which only has them for single countries | 19 | XAC XCA XCB XEA XEC XEE XEF XER XNA XNF XOC XSA XSC XSE XSM XSU XTW XWF XWS |
| No income elasticities in the data of the model: the data step divides by zero | 1 | XCF |

In the five countries with more variables than equations, the balanced data have a few tiny land cells with a subsidy of 100%, such as `f-aez13` in `a-pfb` for Turkey. Their price after tax is 0, so the model leaves out the equation for the land demand but keeps the variable. In Kenya and Kyrgyzstan, the government deficit of 2016 is larger than the savings in the country (Kenya: 14,974 against 3,187), and the model does not let the government borrow abroad after the first year. In Panama, a solve ends at its time limit, so the result can depend on the computer.

If a solve stops the run, the message gives the solver's final report and the largest equation gap, if one was measured. The gap is in the units of that equation. A local search can miss a solution because of the starting values. Check the inputs and starting values before drawing conclusions about the data.

### Settings in `manage.toml`

`manage.toml` holds the settings that apply to every run of the project. An option on the command line replaces the setting for one run.

Options of the model itself go below a line `[globals]` at the end of the file, one per line, as in `NAME = "value"`. The model sets some of its options itself. If it replaces your value or never reads it, the end of the run and the summary say so, for example: `[globals] baseYear = 2009 was replaced by the model: 2014`.

### Stop and continue a run

Press Ctrl+C. OpenGAMS prints the command that continues the run:

```bash
opengams manage run ./my-manage-project --resume ./my-manage-project/runs/RUN_ID
```

`RUN_ID` is the name of the run's folder. Finished steps are kept. `--resume` refuses in these cases; start a new run then:

- `manage.toml`, the files in `model/` or your SAM have changed since the run started.
- OpenGAMS was ended by force (`kill -9`, power failure) during the data step or the baseline.

While a run works, do not start it a second time, do not change files in its folder, and do not move or rename the folder. A second call for the same run stops with a message.

### Run Scenarios at the Same Time (`-j`)

Normally, scenarios run one after the other. With `-j 2` two run at the same time, with `-j 3` three, and so on:

```bash
opengams manage run ./my-manage-project --scenarios none,numtest -j 2
```

The results are the same, except in the cases under "Time limits" and "When not to use it".

**When it helps.** Only scenarios and the draws of `--sam-sensitivity` run at the same time, not the data step and the baseline. Two scenarios of equal length take about half as long together, if the computer has the processor cores and the memory for both.

**Which number to choose.** Start with `-j 2`.

- *Processor:* do not use more than the number of processor cores.
- *Memory and disk:* each scenario needs as much memory as a run of its own, and its own copy of the temporary files. If memory runs out, OpenGAMS names the scenario that failed and stops. Continue with `--resume` and a smaller number.
- *Time limits:* `reslim`, the time limit of a solve, counts the time on the clock. When scenarios share the computer, a solve takes longer and can reach a limit that it does not reach alone. Its result is then different. On a computer with 8 busy cores, a solve with IPOPT took 1.4 to 2.9 times as long with `-j 2`, and 2.9 to 4.4 times with `-j 4`. If your longest solve could reach `reslim` that way, raise `reslim` or do not use `-j`.

**When not to use it.** Every scenario must depend only on the baseline. Do not use `-j` if a scenario reads what another one wrote, or if several scenarios write to the same file outside their own folder. Do not use it on a disk without file locks, as some network drives are.

**To stop a run with `-j`:**

- *Ctrl+C once:* no new scenario starts. OpenGAMS waits for the scenarios that are running and keeps their results. This can take a while.
- *Ctrl+C a second time:* the running scenarios end at once, and their results are lost. Wait a second between the two, or they can count as one.

Continue with `--resume` in both cases.

**If a scenario fails,** the others that are already running finish, and no new ones start. Results are kept in the order of your list, so a later scenario may have to run again. `--resume` does what is missing, also the parts for `--sam-sensitivity` and `--reference-dir`. What such a scenario writes outside the run folder is then written again.

**Temporary files.** Each scenario and each draw gets its own copy of GAMS's scratch folder (`%gams.scrdir%`), which is deleted when it ends. A resumed run no longer has these files. If OpenGAMS is ended by force, folders named `opengams-...` can stay in the temporary folder of your computer. Delete them when no OpenGAMS is running.

**Programs in the background.** A program that a scenario starts with `execute.async` can continue after the scenario. If OpenGAMS was ended by force, `--resume` waits half a minute for such programs, then stops and names the scenario and the process.

For programmers: each scenario or draw is a separate process with one BLAS/OpenMP thread; asynchronous solves (`solvelink = 3`) can add threads. Draws are reported in the order of their seeds, are all repeated on resume, and send a progress event `sensitivity_draw_completed` each. If the main process is killed, its scenarios end too.

## 4. Read the results

The last lines of a run name the SAM that was used and the folder with the results, `runs/RUN_ID/`:

| File | Content |
|---|---|
| `summary.html` | Overview for the browser: checks, warnings, GDP, largest sectors, scenarios |
| `results_summary.xlsx` | The same as tables in Excel, with all years and sectors |
| `outputs/*.gdx` | All results of the baseline and of each scenario, as GDX files |
| `summary.md`, `verification.json` | The overview as text, and the checks |
| `provenance.json` | What you need to repeat the run: versions, settings, the SAM and the other input files with their checksums |

**Always read the part "Do Not Use / Caveats" first.** For Ghana the status is `WARN`, not `PASS`, because the auxiliary model `m_ghginv` (greenhouse gas inventory) has no solution. It has none in GAMS either. Do not use its emission figures: they come from the point where the solver gave up. The other results can be used if the checks below say `PASS`:

| Check | What it tests |
|---|---|
| Simulation year solves | Every year was solved |
| No-shock (`none`) reproducibility | The scenario without a shock gives the baseline |
| Exchange-rate homogeneity (`numtest`) | With an exchange rate 10% higher, nominal values rise by 10% and real ones do not change |

**Agreement with GAMS.** A run balances the SAM itself. Many balanced SAMs are almost equally good, and GAMS stopped at a slightly different one. For Ghana, nominal GDP is therefore about 0.1% different from the GAMS run in 2050, and the output of the electronics sector (`a-ele`) in 2015 by 46%. With the balanced SAM of the GAMS run, the results agree. The [roadmap](ROADMAP.md#why-m5-starts-from-the-bridge-file-of-the-reference) has the comparison.

## 5. Use your own SAM

MANAGE-WB reads the SAM and the other country data from one Excel file, the *bridge workbook*. OpenGAMS makes one for you to change. The MANAGE-WB bridge expects `.xlsx`. For an older `.xls` bridge, use Save As in Excel before a run. The SAM checker and models that read a custom `%samFile%` can use `.xls` input directly.

**1. Make the workbook.** Give a path in the folder `inputs` of your project:

```bash
opengams manage sam-template ./my-manage-project/inputs/my_country_sam.xlsx --country GHA
```

This prepares the GTAP data of the country, takes about half a minute and asks for the same permission as a run. The workbook is complete: the model could run with it as it is. If the data of your country cannot be prepared, leave out `--country`. The workbook then holds the data of the project's country, and you replace them all.

**2. Put in your data** with Excel. Keep all sheets and their layout.

- Change the sheet `SAM`, and `gdp` in the sheet `defPar`, first.
- Then change `Labor`, `GDPComposition`, `Energy` and the other sheets that belong to your country. What you leave stays as in the GTAP data.
- Leave two empty rows or columns between a table and your own notes. The model reads on across one.

**3. Check it:**

```bash
opengams manage sam-check ./my-manage-project/inputs/my_country_sam.xlsx
```

The check says `PASS`, or lists each error with its place and how to correct it. It looks for accounts whose row and column totals differ, text instead of numbers, numbers that the model would not read, wrong account names and missing sheets. `--balance-tol` makes the check of the totals stricter.

`PASS` does not mean that the data make sense or that the model can be solved with them. The check does not test the signs in the SAM or whether the other sheets fit your country. A run that ends without an error does not show it either: in a test, the data of Ghana with the wrong code `--country KEN` passed the check, and the year 2015 was solved. The model also balances the data once more itself, and this can fail. Change your data in small steps, and try each with `--to 2015 --scenarios none`.

**4. Run it:**

```bash
opengams manage run ./my-manage-project --country GHA --sam ./my-manage-project/inputs/my_country_sam.xlsx
```

`--country` is the ISO code of the country in the workbook. The model uses it to find the population projections. The run leaves out the data step and starts with the baseline.

**5. See which SAM was used.** The end of the run and `summary.html` name it, for example `your own file my_country_sam.xlsx`. `provenance.json` has its checksum too (under `sam_read`), so you can show later that a result belongs to a file. A copy of the workbook stays in the run's folder.

To use the workbook in every run, set `sam_file = "inputs/my_country_sam.xlsx"` in `manage.toml`. `bridge_file` names a workbook in the folder `model/reg/GHA` instead; do not set both.

**For other models:** outside a project, `sam-template` writes a small form with the sheets `Accounts`, `SAM` and `Macro Metadata`, for models that read the file name in `%samFile%`. MANAGE-WB cannot read it, and `sam-check` rejects it for that reason.

## 6. Use the browser instead

```bash
opengams manage ui ./my-manage-project
```

This opens `http://127.0.0.1:8766` in your browser. The page can be reached only from your own computer. You can start a run, follow its progress, read checks and warnings, and download the Excel and HTML files of earlier runs. The page offers the scenarios listed in `manage.toml`. It runs them one after the other; for `-j`, use the terminal.

To use your own SAM:

1. Under *Country*, choose *Custom Country / SAM Workbook*. The fields for the SAM appear.
2. Enter the country code and select your workbook from [step 2 above](#5-use-your-own-sam). The page checks it and lists errors.
3. Read the line above the start button: it says which country and which SAM the run will use.

Press Ctrl+C in the terminal to stop the page. `--port 9000` uses another port, and `--no-open` does not open the browser.
