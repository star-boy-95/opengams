# OpenGAMS offline scenario runner

See [docs/BROWSER_WASM.md](../docs/BROWSER_WASM.md) for the full architecture overview, measured bundle sizes, offline boot times, constrained-hardware benchmarks, and self-hosting guide.

Build with Rust stable (including the wasm32-wasip1 target), Node 22 and npm.
From this directory run

```sh
rustup target add wasm32-wasip1
npm ci --ignore-scripts
npm run build
npm test
npm run benchmark
```

The benchmark writes `bench-results/benchmark.md` and `.json`. See
[the measurements](../docs/BROWSER_WASM.md#measurements) for what it
measures and the limits that it sets on Windows.

The test uses /usr/bin/chromium or the executable in CHROMIUM and a temporary
loopback HTTP listener. It loads the site once, takes the context offline,
shuts down the listener, reloads and exercises the page. No browser
download is needed for Chromium. With matching Playwright browser binaries
installed, use BROWSER=firefox or BROWSER=webkit for the same smoke test.
WebKit on Linux does not establish Safari compatibility.
The default Chromium run also exercises interrupted installs, simulated
storage denial and quota errors, two tabs during an update, offline
activation, sampled contrast and narrow viewport reflow. Run this part
alone with `node readiness.mjs`. These checks do not replace testing
screen readers, real zoom or storage policies on Windows.

The static site is in `dist/`. It requires HTTPS or localhost and the
application/wasm MIME type. Opening index.html directly cannot install a
service worker. Use a dedicated origin. Copy every header value from
`headers.json` onto every response, including the service worker, PWA manifest,
and module workers. Serve .js and .mjs as text/javascript, .webmanifest as
application/manifest+json, and .svg as image/svg+xml. The loopback
test server in `server.mjs` applies this configuration, including a
response-only restriction against embedding. No isolation headers,
backend, accounts or external assets are required.

Replace the site as one release. The service worker installs a new cache
only after all assets download. An interrupted update leaves the earlier
version active. Save work and close all tabs for this page to switch.
If the first install fails, reload while connected after checking storage.
The editor is not persisted. Clearing site data or browser storage eviction
removes the offline copy.

Wait for “Available offline” and “Ready”. Paste a program or load a UTF-8
file. Select a group of files together to choose the main file and make
the others available by base name. The editor uses the first .gms file by
default. Switching the selected file replaces the editor contents. For
projects with relative paths, select
the project folder and choose the main program from its list. Only select
a directory whose contents you intend to make available to the model.
Paths are relative to the main program's directory. Each run gets a new in-memory
directory. Only explicitly selected files and pasted content are visible.
The results JSON includes the engine observation. Newly created working-directory
files have separate downloads. Edits to input files and nested output paths
are not exported. The page stops a run after one minute by default. Choose five
minutes before Run for a larger model. This also sets the default solver
reslim to 300 seconds. A program can set its own solver limit. The page
timer still covers the entire job and Cancel (`Escape`) terminates and respawns
the Web Worker cleanly without leaving stale UI state. Use `Ctrl/Cmd + Enter`
to run from the keyboard. Keep your own copy of edits and results before refreshing.

## Scenarios, Parameter Shocks & Progress Streaming

Use **Scenario & parameter shocks** to override scalar parameters (`labour_limit`),
indexed parameters (`a('seattle')`), or compile-time macros (`--tax`) without editing
the model source. After a baseline run, scalar and 1D model parameters are also
auto-discovered with a live filter so you can adjust values directly.

Click **Run baseline vs shocked** to run the unshocked baseline and shocked scenario
sequentially inside the Web Worker, inspect side-by-side primal (`.l`) and dual (`.m`)
delta tables in the **Scenario comparison** tab (first 500 rows shown in the page),
and export the full untruncated `comparison.csv` locally as a `Blob` download with
zero network requests.

The **Worker progress** tab gets a row for each solve as it ends, while the program
runs: model, solver, status codes, the largest violation of a bound or equation, and
size. A row is `Pending` until the page has checked the whole run. Only then does it
show the objective. The table keeps the last 500 rows. If a model needs HiGHS, it
starts again and its rows are listed anew. `progress.mjs` tests this, and that no
run makes a network request, with and without the offline copy. The browser may
still ask the server for a new `sw.js` on its own while it is online.

## Results

The first solve shows variables and equations. Expand later tables as
needed. The CSV download includes objectives, all solve variables and
equations, and the same display records as the page. A row is identified
by its table type, one-based solve or display number, symbol and JSON
array of indices. Set members have value 1. The last column gives the
record count before the display limit. The file uses UTF-8, commas and
CRLF. Text starting with a spreadsheet formula marker is prefixed with
an apostrophe. Numeric values retain their signs. Use JSON for the
original text and GDX for full final symbols.

Select the listing option before running for a text report with model
statistics, solver output and displays. The preview shows the first
32,000 characters. Download results.lst for the rest. A source error
may return a diagnostic listing. No solution downloads are offered when
a solve is declined. Files written by a model with the same name as a
built-in download receive a model- prefix.

## Scope

The page accepts successful LP, MIP, relaxed MIP and MCP solves with both status
codes equal to 1, CNS with model status 16 and solve status 1, and NLP or
QCP when the built-in Auglag solver confirms a local optimum (2, 1).
For MINLP and MIQCP the built-in integer search can use Auglag to propose
points. Only a verified optimum from that search (1, 1) is accepted.
A feasible integer solution without a proof is declined.
One-row nonlinear models are declined when a non-objective reduced
cost exceeds 1e-6 in magnitude. Different search paths can yield conflicting
local-optimum claims in these models.
The page declines all other unconfirmed solve records, even if an intermediate
solve failed and a later one succeeded. No host callbacks, Python, IPOPT or
MPFR are provided. No support for general nonlinear models is implied.
Displays show up to 500 records. Above 10,000 stored records, the JSON
omits the full symbol snapshot. Select the GDX checkbox before running
to download final symbol records, including records beyond the preview.
This is the state at program end, not a history of displays or solves.
JSON retains all solve columns. The worker prepares the downloads and
sends the page a bounded preview per table. GDX needs additional memory
and may cause large jobs to reach the limit. The Rust memory ceiling is 512 MiB on demand. HiGHS, JS and the browser have their
own allocations. Large jobs can still exhaust memory.

The service worker caches HiGHS for offline use. The worker loads it when
the engine calls HiGHS (at the start if there is no offline copy), then restarts the isolated job with the solver.
The worker uses the same HiGHS C ABI as the engine. A bridge copies column bounds and CSR
arrays into a separate Wasm heap and returns primal and dual vectors to
Rust for checking. Keep the pinned HiGHS version and the declarations in
sync. The browser WASI shim supplies clocks and a memory-only directory.
The engine-only build for size comparisons uses the same Cargo profile
without the solvers feature, RUSTFLAGS or extra linker arguments, targeting
wasm32-unknown-unknown.


The offline test also solves a coupled Cobb-Douglas example and checks
market values against the calibrated equilibrium. To generate a larger
case from this directory, adjust the sector and region counts below.
There are two equations per sector per region. The page time limit still
applies.

```sh
node --input-type=module -e "import {cge} from './cge.mjs'; console.log(cge(2000,5))" > trade.gms
```
