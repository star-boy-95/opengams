# OpenGAMS in the Browser (Offline WebAssembly Runner)

OpenGAMS ships a 100% client-side, install-free browser application in [`web/`](../web/) that compiles the Rust engine (`crates/opengams-web`) to WebAssembly (`wasm32-wasip1`) and runs GAMS models and parameter-shock scenarios completely offline inside Chrome, Edge, Firefox, or WebKit.

All parsing, equation generation, solving, verification, GDX/CSV/JSON export, and scenario comparison happen locally inside a dedicated **Web Worker**. Model files and data never leave the user's computer.

## Architecture

- **Dedicated Web Worker (`web/worker.js`):** Executes every run in an isolated in-memory WASI filesystem (`@bjorn3/browser_wasi_shim`) with a 512 MiB linear-memory ceiling so Chrome's UI thread never freezes. Lifecycle phases (`init`, `solver-load`, `execute`, `validate`, `export`) and one row for each solve stream from the Web Worker while the program runs. The engine calls the import `env.og_solved` when a solve ends (Cargo feature `progress` of `opengams-web`), and the worker posts the row at once. A row shows model, solver, status codes, the largest violation of a bound or equation, and the size. It says `Pending` until the checks of the page have run on the whole run. The objective appears only with `Accepted`. A declined or stopped run shows `Not accepted` and no objective. Clicking **Cancel** (or pressing `Escape`) terminates the busy worker immediately and respawns a clean worker without leaving stale UI state.
- **Service Worker & PWA Manifest (`web/sw.js`, `web/manifest.webmanifest`):** Precaches all static assets under a content-hashed cache version so the app reloads and solves with zero internet connection (airplane mode / DevTools Offline). Updates install atomically in the background and activate once all tabs close.
- **Lazy Offline HiGHS Bridge (`web/highs.js`):** Pure-Rust solvers (simplex LP, Clarabel LP/QCP, Auglag NLP/QCP, damped-Newton CNS, MCP, and pure-Rust BnB MIP/MINLP) run directly inside `engine.wasm`. When a model requests HiGHS, the worker loads the Service-Worker-cached `highs.wasm` in a separate Wasm heap and restarts the isolated run cleanly. Without an offline copy (storage denied or full), HiGHS is loaded at the start, so that no run makes a network request.
- **Accessible Scenario UX (`web/index.html`, `web/app.js`, `web/style.css`):**
  - WAI-ARIA landmarks (`header`, `main`, `footer`), skip-to-editor link, roving-`tabindex` `tablist`/`tab`/`tabpanel` keyboard navigation (`ArrowLeft`/`ArrowRight`/`Home`/`End`), `Ctrl/Cmd+Enter` run shortcut, `Escape` cancel shortcut, live status/alert regions, and `>= 7.0:1` sampled contrast ratio with `320 px` @ `200%` zoom reflow.
  - **Parameter shock inputs (`--param` / overrides):** Auto-discovers scalar and 1D model parameters after a run and supports manual scalar (`labour_limit`), indexed (`a('seattle')`, including quoted comma/dot labels such as `a('a,b')`), and compile-time macro (`--tax`) overrides. Unknown parameter names are rejected by the engine (`CallOptionError`), and the UI warns if an override is overwritten during model execution.
  - **Level bars:** a `meter` beside each variable level, as in Studio, hidden from screen readers (the number is the text).
  - **Baseline vs Shocked comparison:** Runs unshocked baseline and shocked scenarios sequentially in the Web Worker and renders accessible primal (`.l`) and dual (`.m`) diff tables (previewed to 500 rows in the DOM, with full untruncated `comparison.csv` export) plus one-click local `Blob` downloads (`comparison.csv`, `results.csv`, `results.json`, `results.gdx`, `results.lst`). Missing entries remain blank (`—` / empty CSV cell, never coerced to `0`), non-numeric GAMS special values (`INF`, `EPS`, etc.) leave deltas blank (never `NaN`), and solves without duals (such as CNS) omit the dual table cleanly.
- **Strict Content Security Policy (`web/headers.json`):** `default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; style-src 'self'; img-src 'self'; manifest-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'`. Zero inline scripts, zero inline styles, zero third-party CDNs, and zero runtime network calls.

## Measurements

Measured on 2 January 2027. **None of these is a measurement on a computer with 4 to 8 GB of memory, on a laptop or in Safari.** That part of `#103` stays open.

### Compressed size (target at most 3 MB)

| Files | Gzip (`-9`) | Brotli (`-11`) |
| --- | ---: | ---: |
| `engine.wasm` | 2.025 MiB | 1.505 MiB |
| `highs.wasm` | 1.358 MiB | 0.934 MiB |
| `dist/` without HiGHS | 2.063 MiB | 1.539 MiB |
| All of `dist/` | **3.460 MiB** | 2.506 MiB |

The target is met with Brotli. With gzip it is met by the engine and the page, not by the whole offline copy with HiGHS.

### Same results as the native engine (target below 1e-8)

`node web/verify-wasm.mjs` (after `cargo build --bin ogrun` and `cargo build --release --target wasm32-wasip1 --features solvers -p opengams-web`) compares nine kinds of models in the WebAssembly engine of Node with `ogrun`: differences at most 5.6e-16. A one-time comparison through the page in Chrome 159 on Linux, with the same nine, a five-period recursive CNS and a CNS of 2,010 equations, gave at most 5.6e-16 in all variable and equation levels.

### The benchmark

`npm run benchmark` writes `bench-results/benchmark.json` and `benchmark.md`. It starts Chrome or Edge itself (`CHROMIUM` overrides), keeps one profile with the offline copy, closes the server, and starts a new browser for each measurement. "Page ready" is the time from the start of the navigation until Run is enabled. Memory is that of the browser and all its processes.

On Windows (needs Python) each browser runs in a job object (`web/job.py`), and a second pass limits the whole process tree to 1024 MiB of committed memory and 50% of one processor (`--memory-mib`, `--cpu-percent`). The script fails unless both limits act. Chrome's own CPU throttling is not used for this: at rate 4 it slows the page 4 to 5 times and a Web Worker, where the solver runs, not at all.

### Windows CI machine, with and without limits

`windows-2022` virtual machine of GitHub (4 virtual processors, 16 GiB), Chrome 159 headless, [run 53291967007](https://github.com/star-boy-95/opengams/actions/runs/53291967007). The limit checks: 1,280 MiB could be filled without the limit and 768 MiB with it; the job object made a worker 3.5 times slower.

| Time in ms, median | Without limits | Limited CI machine |
| --- | ---: | ---: |
| Cold start from cache, offline: page ready (target below 500) | 186 | **1,179** |
| The same, from the start of the browser | 667 | 3,281 |
| Offline reload | 100 | 572 (largest 1,619) |
| Factory LP, 1 equation | 75 | 67 |
| Transport LP, 6 equations (HiGHS) | 72 | 65 |
| Recursive CNS, 36 periods of 160 equations | 21,174 | 44,388 |
| Static CNS, 2,010 equations | 3,422 | 7,084 |
| Static CNS, 20,000 equations | 26,879 | 58,034 |

Peak memory in MiB from the start of the browser through the first solve, without limits. In the limited pass, committed memory is within 35 MiB of these and the largest renderer within 5 MiB:

| Model | Tree, committed | Tree, working sets added up | Largest renderer, working set |
| --- | ---: | ---: | ---: |
| No solve | 209 | 448 | 107 |
| Factory LP | 247 | 481 | 135 |
| Transport LP (HiGHS) | 250 | 492 | 145 |
| Recursive CNS, 36 periods | 254 | 564 | 154 |
| Static CNS, 2,010 equations | 277 | 553 | 175 |
| Static CNS, 20,000 equations | 371 | 639 | 263 |

"Committed" is the peak that Windows counts for the job. Adding up working sets counts shared pages once in each process. **The target of 150 MB for the browser is not met for the process tree, not even before a solve.**

### Linux server

Chrome 159 headless, 4 virtual processors, 16 GiB, without limits: page ready 169 ms from cache, offline reload 121 ms, tree (proportional set sizes) 381 MiB before a solve and 542 MiB for 20,000 equations, largest renderer 160 and 320 MiB.

### What the limits do not show

A hard cap on processor time lets the browser run in bursts. It is not the same as a slower processor, and 50% of one processor for the whole browser is less than a laptop with two or more cores gives. The memory limit covers committed memory only, not paging on a full computer.

## Supported Browser Features vs Desktop-Only Features

| Capability | Offline Browser (`web/`) | Desktop OpenGAMS (`pip install opengams`) |
| --- | --- | --- |
| LP / RMIP / MIP | Yes (pure-Rust simplex, Clarabel, BnB, lazy offline HiGHS) | Yes (HiGHS, SCIP, Clarabel, simplex) |
| CNS (square nonlinear CGE systems) | Yes (pure-Rust sparse damped Newton + exact enclosure verification) | Yes (IPOPT + pure-Rust Newton) |
| MCP (complementarity models) | Yes (pure-Rust MCP solver + verification) | Yes |
| NLP / QCP | Yes, when confirmed by built-in Auglag or Clarabel QCP | Yes (adds native IPOPT for general large NLPs) |
| MINLP / MIQCP | Small models with verified optimum (model status 1, solve status 1) | Yes (SCIP + IPOPT + BnB) |
| Binary GDX read/write (`$gdxin`, `execute_unload`, `results.gdx`) | Yes (in-memory virtual filesystem + local Blob export) | Yes (full disk I/O) |
| Parameter shocks (`--param` / overrides) & Baseline vs Shocked diff | Yes (built-in UI + full CSV comparison export) | Yes (`--param`, Python API, Studio MIRO) |
| Project folders & relative `$include` paths | Yes (explicit user-selected folder or files) | Yes |
| Excel I/O (`gdxxrw`, `.xlsx`/`.xls`) | Not supported (convert to GDX/include files first) | Yes (`opengams[excel]`) |
| Embedded Python (`$onEmbeddedCode`) | Not supported | Yes |
| External shell commands (`$call`, `execute`) | Disabled by sandbox | Optional (`--allow-exec`) |
| Memory ceiling | 512 MiB Wasm linear memory | System RAM |

## Building, Testing & Self-Hosting Offline

### Local Build & Verification

Requires Rust stable (with `wasm32-wasip1`), Node 22+, and Chromium (or Chrome/Edge):

```sh
rustup target add wasm32-wasip1
cd web
npm ci --ignore-scripts
npm run build
npm test
npm run benchmark
```

Run the static accessibility, CSP, and offline-privacy regression test from the repository root:

```sh
python3 -m unittest tests/test_web_a11y.py -v
```

### Self-Hosting `web/dist/`

1. Build `web/dist/` with `cd web && npm run build`.
2. Serve `web/dist/` from any static HTTPS host (or `http://localhost` / `http://127.0.0.1` for local use — Service Workers require a secure context, so opening `index.html` over `file://` will not register the offline cache).
3. Apply **every response header** from [`web/headers.json`](../web/headers.json) to all files in `dist/`, including `sw.js`, `worker.js`, and `manifest.webmanifest`.
4. Ensure MIME types are set correctly:
   - `.wasm` → `application/wasm`
   - `.js`, `.mjs` → `text/javascript`
   - `.webmanifest` → `application/manifest+json`
   - `.svg` → `image/svg+xml`
   - `.css` → `text/css`
   - `.html` → `text/html; charset=utf-8`
5. Enable Brotli (`br`) or Gzip compression on your static host so first-visit transfer size stays around `1.54–2.51 MiB`.
6. Deploy updates atomically (replace the entire `dist/` directory in one release). Once a user visits the page online and sees **Available offline**, they can disconnect from the internet completely and reload or install the PWA indefinitely.
