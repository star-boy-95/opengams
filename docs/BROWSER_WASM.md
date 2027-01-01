# OpenGAMS in the Browser (Offline WebAssembly Runner)

OpenGAMS ships a 100% client-side, install-free browser application in [`web/`](../web/) that compiles the Rust engine (`crates/opengams-web`) to WebAssembly (`wasm32-wasip1`) and runs GAMS models and parameter-shock scenarios completely offline inside Chrome, Edge, Firefox, or WebKit.

All parsing, equation generation, solving, verification, GDX/CSV/JSON export, and scenario comparison happen locally inside a dedicated **Web Worker**. Model files and data never leave the user's computer.

## Architecture

- **Dedicated Web Worker (`web/worker.js`):** Executes every run in an isolated in-memory WASI filesystem (`@bjorn3/browser_wasi_shim`) with a 512 MiB linear-memory ceiling, streaming structured progress phases (`init`, `solver-load`, `execute`, `validate`, solve-by-solve `solve` records with model status / objective / max residual, and `export`) so Chrome's UI thread never freezes. Clicking **Cancel** (or pressing `Escape`) terminates the busy worker immediately and respawns a clean worker without leaving stale UI state.
- **Service Worker & PWA Manifest (`web/sw.js`, `web/manifest.webmanifest`):** Precaches all static assets under a content-hashed cache version so the app reloads and solves with zero internet connection (airplane mode / DevTools Offline). Updates install atomically in the background and activate once all tabs reload.
- **Lazy Offline HiGHS Bridge (`web/highs.js`):** Pure-Rust solvers (simplex LP, Clarabel LP/QCP, Auglag NLP/QCP, damped-Newton CNS, MCP, and pure-Rust BnB MIP/MINLP) run directly inside `engine.wasm`. When a model requests HiGHS, the worker loads the Service-Worker-cached `highs.wasm` in a separate Wasm heap and restarts the isolated run cleanly.
- **Accessible Scenario UX (`web/index.html`, `web/app.js`, `web/style.css`):**
  - WAI-ARIA landmarks (`header`, `main`, `footer`), skip-to-editor link, roving-`tabindex` `tablist`/`tab`/`tabpanel` keyboard navigation (`ArrowLeft`/`ArrowRight`/`Home`/`End`), `Ctrl/Cmd+Enter` run shortcut, `Escape` cancel shortcut, live status/alert regions, and `>= 7.0:1` sampled contrast ratio with `320 px` @ `200%` zoom reflow.
  - **Parameter shock inputs (`--param` / overrides):** Auto-discovers scalar and 1D model parameters after a run and supports manual scalar (`labour_limit`), indexed (`a('seattle')`), and compile-time macro (`--tax`) overrides.
  - **Baseline vs Shocked comparison:** Runs unshocked baseline and shocked scenarios sequentially in the Web Worker and renders accessible primal (`.l`) and dual (`.m`) diff tables with one-click local `Blob` downloads (`comparison.csv`, `results.csv`, `results.json`, `results.gdx`, `results.lst`).
- **Strict Content Security Policy (`web/headers.json`):** `default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; style-src 'self'; img-src 'self'; manifest-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'`. Zero inline scripts, zero inline styles, zero third-party CDNs, and zero runtime network calls.

## Measured Bundle Size, Boot Time, Memory & Constrained-Hardware Benchmarks

Measured with `cd web && BROWSER=chromium npm run benchmark` in headless Chromium `154.0.8037.57` on Linux x86\_64 (AMD EPYC, 16 vCPU, 31.6 GiB RAM), with the local loopback origin shut down and Playwright `context.setOffline(true)` enabled before all offline reloads and model solves.

### 1. Compressed Bundle Sizes (`<= 3 MiB` target)

| Asset / Bundle | Raw | Gzip (`-9`) | Brotli (`-11`) | Notes |
| --- | ---: | ---: | ---: | --- |
| `engine.wasm` (Rust engine + pure-Rust solvers) | 5.222 MiB | **1.934 MiB** | **1.440 MiB** | Core Wasm binary |
| Core offline app (without lazy HiGHS) | 5.349 MiB | **1.969 MiB** | **1.470 MiB** | `engine.wasm` + UI + WASI shim + PWA manifest + licenses |
| `highs.wasm` (lazy-loaded LP/MIP solver) | 3.957 MiB | 1.358 MiB | 0.934 MiB | Precached by Service Worker; instantiated only if invoked |
| **Full offline `dist/` bundle (including HiGHS)** | 9.470 MiB | 3.366 MiB | **2.437 MiB** | Under 3 MiB Brotli transfer budget |

### 2. Cold Boot & Offline Reload (`< 0.5 s` target)

| Metric | Measured | Target |
| --- | ---: | ---: |
| First visit (cold online load + Service Worker install + Wasm compile + Worker init) | **177.3 ms** | — |
| Offline cached reload (5-run median, server closed + `setOffline(true)`) | **65.0 ms** (range `63.8–74.1 ms`) | `< 500 ms` |
| Offline cached reload under 4× main-thread CPU throttling (Chromium CDP) | **196.6 ms** | `< 500 ms` |
| Cancel + Web Worker termination & respawn latency (`npm test`) | **68 ms** | Interactive (`< 200 ms`) |
| Network requests during offline reload, solves, shocks, and CSV/GDX exports | **0** | `0` |

### 3. Solve Latency & Peak Memory (`< 150 MiB` target)

All rows below ran completely offline in Chromium with zero network requests. `Total MiB` sums the engine Wasm linear memory (`engine.memory.buffer.byteLength`) and the page JS heap (`Runtime.getHeapUsage().usedSize`).

| Benchmark Model | Wall Time | Worker Time | Wasm Heap | JS Heap | Total Wasm+JS |
| --- | ---: | ---: | ---: | ---: | ---: |
| Factory LP (pure-Rust simplex, 1 eq) | 88.4 ms | 27 ms | 1.313 MiB | 5.902 MiB | **7.215 MiB** |
| Transport LP (HiGHS offline bridge, 6 eqs) | 97.4 ms | 60 ms | 1.375 MiB | 6.156 MiB | **7.531 MiB** |
| Integer MIP (HiGHS / BnB, 3 eqs) | 100.5 ms | 45 ms | 1.375 MiB | 6.341 MiB | **7.716 MiB** |
| Nonlinear NLP (pure-Rust Auglag, 2 eqs) | 58.8 ms | 16 ms | 1.375 MiB | 6.482 MiB | **7.857 MiB** |
| Equilibrium MCP (2 eqs) | 56.4 ms | 7 ms | 1.375 MiB | 6.650 MiB | **8.025 MiB** |
| Static Coupled CGE/CNS (`20×4` = 160 eqs) | 232.4 ms | 184 ms | 2.000 MiB | 6.971 MiB | **8.971 MiB** |
| Static Coupled CGE/CNS (`100×5` = 1,000 eqs) | 984.3 ms | 920 ms | 5.125 MiB | 5.900 MiB | **11.025 MiB** |
| Static Coupled CGE/CNS (`201×5` = 2,010 eqs) | 1,918.3 ms | 1,830 ms | 8.875 MiB | 6.787 MiB | **15.662 MiB** |
| Dynamic CNS (`20×4 × 5 yrs` = 800 eq-yrs) | 1,461.4 ms | 1,392 ms | 2.313 MiB | 6.341 MiB | **8.653 MiB** |
| Dynamic CNS (`50×4 × 10 yrs` = 4,000 eq-yrs) | 7,801.2 ms | 7,730 ms | 4.938 MiB | 5.215 MiB | **10.152 MiB** |
| Dynamic CNS (`100×5 × 5 yrs` = 5,000 eq-yrs) | 8,713.7 ms | 8,628 ms | 7.750 MiB | 6.780 MiB | **14.530 MiB** |
| Baseline vs Shocked Comparison (`20×4 × 5 yrs` × 2) | 2,897.4 ms | — | 2.313 MiB | ~6.3 MiB | **~8.7 MiB** |
| 50,000-record sparse assignment (`npm test`) | 135 ms | — | 16.563 MiB | — | **< 30 MiB** |

### 4. Constrained Hardware Profile (Older 4–8 GB Dual/Quad-Core Windows Laptops)

To model an older 4–8 GB RAM, dual/quad-core Windows laptop:

- **Main-thread 4× CPU throttling (`Emulation.setCPUThrottlingRate(4)`):** Offline cached boot stays at **`196.6 ms`** (`< 500 ms`), and UI/table rendering overhead remains responsive (`Transport LP` wall `141.0 ms`, `Static CGE 201×5` wall `2,032.1 ms`, `Dynamic CNS 20×4 × 5 yrs` wall `1,552.5 ms`, `Dynamic CNS 50×4 × 10 yrs` wall `7,906.8 ms`) with peak Wasm+JS memory at **`6.9–14.8 MiB`**.
- **Worker-thread scaling estimate:** Chromium's page-level `setCPUThrottlingRate` throttles the main thread rather than dedicated Web Worker threads. On a 3–4× slower single-core older laptop CPU, single-threaded Wasm worker execution scales proportionally (~`5–8 s` for a 2,010-equation static CGE and ~`23–31 s` for a 10-year 4,000 eq-yr dynamic CNS), while memory remains under `16 MiB` — well within 4 GB RAM Chrome tabs (and far below the 512 MiB Wasm ceiling and 150 MiB target).
- **Windows CI coverage:** `.github/workflows/web.yml` runs the full Chromium/Edge offline test and readiness suite on both `windows-2022` and `ubuntu-24.04` runners.

## Supported Browser Features vs Desktop-Only Features

| Capability | Offline Browser (`web/`) | Desktop OpenGAMS (`pip install opengams`) |
| --- | --- | --- |
| LP / RMIP / MIP | Yes (pure-Rust simplex, Clarabel, BnB, lazy offline HiGHS) | Yes (HiGHS, SCIP, Clarabel, simplex) |
| CNS (square nonlinear CGE systems) | Yes (pure-Rust sparse damped Newton + exact enclosure verification) | Yes (IPOPT + pure-Rust Newton) |
| MCP (complementarity models) | Yes (pure-Rust MCP solver + verification) | Yes |
| NLP / QCP | Yes, when confirmed by built-in Auglag or Clarabel QCP | Yes (adds native IPOPT for general large NLPs) |
| MINLP / MIQCP | Small models with verified optimum (model status 1, solve status 1) | Yes (SCIP + IPOPT + BnB) |
| Binary GDX read/write (`$gdxin`, `execute_unload`, `results.gdx`) | Yes (in-memory virtual filesystem + local Blob export) | Yes (full disk I/O) |
| Parameter shocks (`--param` / overrides) & Baseline vs Shocked diff | Yes (built-in UI + CSV comparison export) | Yes (`--param`, Python API, Studio MIRO) |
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
BROWSER=chromium npm test
BROWSER=chromium npm run benchmark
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
5. Enable Brotli (`br`) or Gzip compression on your static host so first-visit transfer size stays around `1.47–2.44 MiB`.
6. Deploy updates atomically (replace the entire `dist/` directory in one release). Once a user visits the page online and sees **Available offline**, they can disconnect from the internet completely and reload or install the PWA indefinitely.
