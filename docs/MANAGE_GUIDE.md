# Running MANAGE-WB with OpenGAMS

> **Independent Project Notice:** OpenGAMS is an independent open-source project. It is **not** affiliated with, sponsored by, or endorsed by GAMS Development Corp. or the World Bank. MANAGE-WB model code and data belong to their respective upstream authors and are downloaded at your request from the upstream repository.

This guide walks through installing OpenGAMS, initializing a pinned MANAGE-WB project, running baseline and scenario simulations, interpreting automated verification checks and caveats, validating custom country SAMs, and using the local browser UI.

---

## 1. Install OpenGAMS for MANAGE

Install OpenGAMS with the `manage` extra (includes IPOPT support and Excel reporting via `openpyxl`):

```bash
pip install "opengams[manage]"
```

If you prefer a clean virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install "opengams[manage]"
```

## 2. Check System Readiness (`opengams doctor`)

Before downloading or solving a model, run the built-in diagnostic check:

```bash
opengams doctor --manage
```

`opengams doctor --manage` verifies your Python version, IPOPT availability (bundled library or `cyipopt`), Excel support (`openpyxl`), write permissions, free disk space, and quick LP + IPOPT NLP smoke solves. Fix any flagged item before proceeding.

## 3. Set Up a Pinned MANAGE-WB Project (`setup`)

Create a self-contained project folder pinned to a verified MANAGE-WB commit:

```bash
opengams manage setup ./my-manage-project \
  --country GHA \
  --to 2050 \
  --scenarios none,numtest
```

You can also initialize offline from a local archive or checkout:

```bash
opengams manage setup ./my-manage-project --archive /path/to/MANAGE-WB.tar.gz
opengams manage setup ./my-manage-project --source-dir /path/to/MANAGE-WB
```

Running `setup` again on the same folder refreshes `model/` and keeps `manage.toml`, `inputs/` and `runs/`. If you edited files in `model/` or made it a git repository, it stops. With `--force` it deletes everything in `model/`, including `.git`.

This creates:
- `model/` — clean pinned model sources (never mutated during runs)
- `manage.toml` — human-readable project defaults (`country`, `start_year`, `end_year`, `scenarios`, `solver`)
- `project.json` — pinned commit, SHA-256 manifest hash over all model files, and applied compatibility metadata
- `inputs/` and `runs/` — staged user inputs and immutable per-run folders

## 4. Run Baseline & Scenarios (`run`)

Run the project end-to-end into a fresh, immutable folder under `runs/<timestamp>-<country>-<id>/`:

```bash
opengams manage run ./my-manage-project --trust-model
```

Common options:
- `--country GHA` — override default country/region code
- `--to 2050` — override final simulation year
- `--scenarios none,numtest` — comma-separated scenario list (runs after baseline). The names are those of the files in `model/inc/shockFiles`, without `.inc`; a wrong name stops the run before it starts
- `--jobs 2` or `-j 2` — run up to two scenarios at the same time (see [Run Scenarios at the Same Time](#run-scenarios-at-the-same-time--j))
- `--sam ./inputs/my_country_sam.xlsx` — run with a custom country SAM
- `--reference-dir ./ref_csvs` — compare outputs against reference `macro.csv` / `sector_output_xp.csv`
- `--resume ./my-manage-project/runs/<run_id>` — resume an interrupted run from completed step checkpoints (resumes cleanly after interruption during scenarios or failed steps; if a run was hard-killed with `SIGKILL` mid-`data` or mid-`baseline` leaving partial workspace outputs, `--resume` refuses and revokes stored consent, so start a fresh run and re-confirm consent)
- `--sam-sensitivity` — run optional deterministic flat-valley SAM perturbation diagnostics (informational)
- `--json` — emit structured JSON output for automation

### Run Scenarios at the Same Time (`-j`)

Normally, OpenGAMS runs one scenario after the other. With `-j 2` it runs two at the same time, with `-j 3` three, and so on:

```bash
opengams manage run ./my-manage-project --trust-model --scenarios none,numtest,redGhg -j 2
```

Your model gives the same results either way, except in the cases listed under "Time limits" and "When not to use it".

**When it helps.** Only scenarios and the draws of `--sam-sensitivity` run at the same time. Data preparation and the baseline always run one after the other. With a single scenario and no sensitivity draws, `-j` saves nothing. Two scenarios of equal length take about half as long together, if the computer has the cores and memory for both.

**Which number to choose.** Start with `-j 2`.

- *Cores:* do not use more than the number of processor cores in your computer. More makes every scenario slower.
- *Memory and disk:* each scenario running at the same time needs as much memory as a whole run of its own, and its own copy of the scratch files. If one run needs 3 GB, `-j 4` needs about 12 GB. If memory runs out, the system can end one of the scenarios. OpenGAMS then names it and stops. Continue with `--resume` and a smaller number.
- *Time limits:* `reslim`, the time limit of a solve, counts time on the clock, not work done. When scenarios share cores, each solve takes longer and can hit a limit that it meets when it runs alone. Its result is then different. In our measurements on 8 busy cores, a solve took 1.4 to 2.9 times as long with `-j 2` and 2.9 to 4.4 times as long with `-j 4` (IPOPT), or 1.2 to 2.2 times (HiGHS). Choose a number so that the time of your longest solve when it runs alone, times the number of busy programs per core, stays well below `reslim`. Otherwise raise `reslim` or do not use `-j`.

**When not to use it.** Every scenario must depend only on the baseline. Do not use `-j` if a scenario reads what another scenario wrote, or if several scenarios write to the same file outside their own folder.

**If a scenario fails.** Scenarios already running are allowed to finish, and no new ones start. Results are saved in the order of your list, so a later scenario may have run without its results being kept. `--resume` keeps the saved scenarios and runs the others again. Anything they write outside the run folder is then written again. If the run was started with `--sam-sensitivity` or `--reference-dir` and did not get to the end, `--resume` also does that part, with the same settings.

**To stop a run,** press Ctrl-C once: no new scenario starts, and OpenGAMS waits for the running ones, which can take a while. It keeps their results. Press Ctrl-C again to end them at once. Two presses within a fraction of a second can count as one; then press once more. Continue later with `--resume`. While a run still works, with or without `-j`, a second call for the same run stops with a message. Do not rename or move the folder of a run that still works. OpenGAMS notices it only from time to time, and until then writes to the old place, even if another folder is there now. Do not change files in it either: the results could then come from other data than the report says. If your disk has no file locks, as on some network drives, run without `-j`.

**Temporary files.** Each scenario and each draw gets its own copy of the files that data preparation and the baseline left in GAMS's scratch folder (`%gams.scrdir%`). A copy is deleted when its scenario or draw has ended. All these files are gone when OpenGAMS ends, with or without `-j`, so a run that you continue with `--resume` no longer has them. Only if OpenGAMS is killed (`kill -9`, or `kill` outside the time when scenarios run in parallel) do folders named `opengams-...` stay in the temporary folder of your system. You can delete them when no OpenGAMS is running.

**Programs in the background.** A program that a scenario starts with `execute.async` and does not wait for keeps running after the scenario has finished, with or without `-j`. If OpenGAMS itself was killed and a program of that run still works in its folder, `--resume` waits for it for half a minute, then stops and names the scenario and the process.

Details for programmers: each scenario or draw is a separate process with one BLAS/OpenMP thread. Asynchronous solves (`solvelink = 3`) can start further threads in it. Sensitivity draws are reported in seed order, are all repeated on resume, and send a `sensitivity_draw_completed` progress event each. If the main process is killed, its scenarios end too, and `--resume` waits until they have.

### Pinned Execution Consent (`--trust-model`)

MANAGE-WB uses GAMS `$call` / `execute` directives during preprocessing and runs. OpenGAMS requires explicit consent bound to the exact `(pinned_commit, manifest_sha256)` of the files in `model/`. If any file in `model/` changes later, stored consent is automatically revoked and must be re-confirmed.

## 5. Check Results, Reports & Caveats

Every completed run writes a self-contained audit bundle inside `runs/<run_id>/`:

| File | Purpose |
|---|---|
| `results_summary.xlsx` | Formatted multi-sheet Excel workbook (`Overview & Checks`, `Macro Baseline`, `Scenario Comparison`, `Sector Output (xp)`, `Caveats & Provenance`). Falls back to `results_summary_csv/` if `openpyxl` is unavailable. |
| `summary.html` | Standalone, offline-safe HTML executive summary with status badge and caveats box. |
| `summary.md` | One-page Markdown summary suitable for briefs or version control. |
| `verification.json` | Machine-readable automated checks (`year_solves`, `none_vs_baseline`, `numtest_homogeneity`, optional `reference_comparison`). |
| `provenance.json` | Complete reproducibility record: OpenGAMS version, Python/OS/IPOPT details, pinned commit, manifest SHA-256, input file hashes, and per-solve metrics. |

### Always Read "Results Not to Use / Caveats"

Inspect the **Do Not Use / Caveats** section at the top of `summary.html` / `summary.md` and in `results_summary.xlsx` before citing model outputs:
- **Infeasible auxiliary sub-models** (such as `m_ghgInv` emissions inventories when a dataset lacks complete inventory mappings) are allowed to finish without aborting the core CGE run, and are explicitly flagged **DO NOT USE** so affected sub-model outputs are never cited by mistake.
- **High-sensitivity SAM sectors** (when `--sam-sensitivity` is enabled) highlight activities whose baseline output shifts noticeably across near-optimal SAM balances—an informational data-flatness finding, not a solver bug.

## 6. Bring Your Own Country SAM (`sam-template`, `sam-check`, `--sam`)

MANAGE-WB reads the SAM and the other country data from one Excel file, the *bridge workbook*. Make one in your project:

```bash
opengams manage sam-template ./my-manage-project/inputs/my_country_sam.xlsx --country GHA
```

This runs the data step of the model, takes about half a minute, and needs the same consent as a run. The workbook is complete and holds the GTAP data of the country. Change it in Excel: the sheet `SAM` and `gdp` in the sheet `defPar` first, then labor, `GDPComposition`, `Energy` and the other sheets that belong to your country. Keep all sheets and their layout. If GTAP has no data for your country, the workbook starts from those of the project's country. An existing file is not overwritten unless you add `--force`.

Then check it:

```bash
opengams manage sam-check ./my-manage-project/inputs/my_country_sam.xlsx
```

The check finds accounts that do not balance, text instead of numbers, numbers that the model would not read, account names that are misspelled or missing from the lists in the sheets `sets` and `maps`, and missing sheets. Notes and totals beside a table give only a warning; leave two empty rows or columns before them, because the model reads on across one. It does not check the signs in the SAM, whether the other sheets fit your country, or whether the model can be solved with these data; it says so in its answer.

Run with it:

```bash
opengams manage run ./my-manage-project --country GHA --sam ./my-manage-project/inputs/my_country_sam.xlsx
```

`--country` is the ISO code of the country in the workbook; the model takes the population projections by this code. The run leaves out the data step. The end of the run, `summary.html` and `provenance.json` (`sam_read`) say which SAM was read, with its checksum.

Outside a project, `sam-template` writes a small form with the sheets `Accounts`, `SAM` and `Macro Metadata`. MANAGE-WB cannot read it; it is for models that read the file name in `%samFile%`.

## 7. Use the Local Runner Web UI (`ui`)

Prefer a browser workflow without editing CLI commands? Launch the dedicated loopback-only MANAGE UI:

```bash
opengams manage ui ./my-manage-project --port 8766
```

Use `--no-open` if you want to open `http://127.0.0.1:8766` manually. The UI binds strictly to loopback (`127.0.0.1` / `localhost` / `::1`), enforces explicit pinned-hash consent via a confirmation modal, validates uploaded `.xlsx` SAMs, streams live step/year progress, displays check badges and caveats, and lets you download `results_summary.xlsx` and `summary.html` from any run.

For your own SAM, choose *Custom Country / SAM Workbook* under *Country*, enter the country code and select the workbook. The line above the button says which country and which SAM the run will use.
