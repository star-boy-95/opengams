# OpenGAMS offline prototype

Build with Rust stable (including the wasm32-wasip1 target), Node 22 and npm.
From this directory run

```sh
rustup target add wasm32-wasip1
npm ci --ignore-scripts
npm run build
npm test
```

The test uses /usr/bin/chromium or the executable in CHROMIUM and a temporary
loopback HTTP listener. It loads the site once, takes the context offline,
shuts down the listener, reloads and exercises the page. No browser
download is needed for Chromium. With matching Playwright browser binaries
installed, use BROWSER=firefox or BROWSER=webkit for the same smoke test.
WebKit on Linux does not establish Safari compatibility.

The static site is in `dist/`. It requires HTTPS or localhost and the
application/wasm MIME type. Opening index.html directly cannot install a
service worker. Use a dedicated origin. Serve worker scripts with the same
CSP as the page, since the document's meta policy does not propagate to
external workers. No isolation headers, backend, accounts or external
assets are required. The build hashes the assets for cache updates. Close
old tabs before switching versions. Clearing site data or browser storage
eviction removes the offline copy.

Wait for “Available offline” and “Ready”. Paste a program or load a UTF-8
file. Supply includes by their base names. For a multi-file project, select
the project folder and choose the main program from its list. Only select
a directory whose contents you intend to make available to the model.
Paths are relative to the main program's directory. Each run gets a new in-memory
directory. Only explicitly selected files and pasted content are visible.
The results JSON includes the engine observation. Newly created working-directory
files have separate downloads. Edits to input files and nested output paths
are not exported. The page stops a run after one minute by default. Choose five
minutes before Run for a larger model. This also sets the default solver
reslim to 300 seconds. A program can set its own solver limit. The page
timer still covers the entire job and Stop remains available. Keep your own copy
of edits and results before refreshing.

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
Displays show up to 500 records. Above 10,000 stored records, the download
omits the full symbol snapshot. The Rust memory ceiling is 512 MiB on demand. HiGHS, JS and the browser have their
own allocations. Large jobs can still exhaust memory.

The service worker caches HiGHS for offline use. The worker only loads it
when the engine calls HiGHS, then restarts the isolated job with the solver.
The worker uses the same HiGHS C ABI as the engine. A bridge copies CSR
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
