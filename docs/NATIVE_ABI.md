# Optional whole-program engine

The pure Python wheel remains independent. Install the matching
`opengams-fast` wheel to enable Rust. Once the wheels are published,
`pip install "opengams[fast]"` will install the pair. For nonlinear models
also install `opengams-ipopt` or configure your own IPOPT library.
Use `OPENGAMS_BACKEND=rust` for explicit native execution. Python remains
the default even if the extension is installed.

## Choosing once and falling back safely

In `auto`, obvious commands, terminal input, embedded code and custom
callbacks go straight to Python. The command scan skips lines starting
with an asterisk and literal put utility commands for logging and GDX
file selection. Other comments and strings may still trigger the check. The engine already parses the whole program
before running statements. Preprocessing itself can write files, so we
start isolation before preprocessing and never run a separate dry pass.
Loops and solves can run natively.

A speculative worker has no command host. Indirect commands introduced
by includes or substitutions cannot escape through a missed keyword.
For file programs it gets a private copy of the model directory as its
working directory and I/O root. Echo, put and GDX writes are immediately
visible to later reads there. Absolute paths under the model directory map to the copy
after expansion, including paths built with `$set` and `%system.fp%`.
The engine checks each resolved destination against the physical root. Links, special files, more than 10,000 entries or more than 512 MiB
select Python before execution in auto. Studio retains its I/O restrictions.

Success or a real program error publishes completed file changes. We
prepare whole files alongside their destinations, check for changed
outputs, and roll back earlier replacements if a later one fails.
Replacement is atomic per file. A crash or concurrent writer during
publication can still interrupt a multi-file update. The CLI writes a
listing only after backend selection has finished. Explicit Rust runs
never retry and normally use the same staging. Trusted explicit runs
with external commands or possible indirect commands use the original
directory because arbitrary external effects cannot be rolled back.

Only an explicit unsupported reply discards speculative files, reports
and displays and restarts in Python. Errors and worker failures propagate.
The stderr line gives the reason and source location when available.
Pass and solver limits apply separately to each attempt. A late refusal
can cost the elapsed time of the native attempt plus the Python run.
Use an explicit backend when a single attempt is required.

## Worker lifetime

The isolated Python interpreter loads the extension directly. Only a
trusted host exchange needs to import the Python interpreter for GAMS.
Main-thread calls can reuse one child when both file and command access
are off. Solves, preprocessor and substitution markers, and reads of peak
process memory always get a fresh child. These conservative checks can
also match comments. The reusable child rejects I/O permissions, has no
host, and never preloads IPOPT. Each request creates a new engine job,
runtime, clock and random generator.

The parent takes the child out of circulation until it receives and
decodes one complete newline-delimited JSON response. An interrupt,
broken pipe, incomplete response or decode failure discards the child
and propagates the failure. No request is resent. A changed environment,
package path or current directory invalidates the cached child. A forked
process never uses or terminates its parent's worker.

## ABI 3

Staged jobs pass the original directory as `original_root` and the
private copy as `io_root`. Older wheels reject this additional field.

The PyO3 module exposes its package version, ABI_VERSION and capability
flags. Its run function accepts a JSON Job and an optional synchronous
exchange function. It calls opengams_engine::run once. Detailed responses
include ordered records, special numbers, original locations, generated
columns, linear terms and flat nonlinear instructions per solve. Python
rebuilds ExecutionContext and uses its ordinary listing and export code.
No solver callback or borrowed pointer crosses the ABI. A trusted host
can request symbols while servicing an embedded block. The worker owns
the current directory, IPOPT environment and stdout redirection. MANAGE
passes SAM convergence settings and delivers progress when the step
returns. Custom solve callbacks and continuing runtimes require Python.
CLI LP/MPS export uses Python's parsed program to determine whether it
must solve first. It executes that same program to avoid repeating any
preprocessor commands. CLI run, check and JSON export use the dispatcher.

## Building and verification

Run `python packages/opengams-fast/build.py` with Python 3.12, Rust stable,
CMake, a C++ compiler and maturin 1.x. The script checks the highspy source
digest and builds static MIT HiGHS 1.16.1 with 32-bit indices and no zlib
dependency. The wheel contains license notices and a dependency inventory.
The CI targets are glibc 2.28 on x86-64 and AArch64, macOS 14 on ARM64,
and Windows x64 with MSVC. A single cp310-abi3 wheel serves standard
CPython 3.10 and later on each target.

All four wheels ship GMP 6.3.0 and MPFR 4.2.2 from digest-pinned
gmpy2 2.3.2 wheels. The libraries stay separate in opengams_fast/_libs.
Replace them with ABI-compatible files of the same names to use a
modified version. The binding requires 64-bit limbs and C long for
precision and exponent (32 bits on Windows). Import checks every unary
and binary operator with both rounding directions and checks decimal
conversion. A failure disables the extension. No system MPFR is required.

Workers prefer an absolute OPENGAMS_IPOPT_LIB
path to an ABI-compatible library with 32-bit indices, then the
opengams-ipopt package. The worker never substitutes a less precise
verification tolerance. Scalar math uses platform math functions without
fast-math or optional SVML. The same parity comparator runs everywhere.
GDX uses system libz.so.1 on Linux when available and miniz_oxide
otherwise. Equivalent compressed streams can differ in bytes.

Windows loads the configured DLL with LoadLibraryExW, allowing its
directory and System32 for dependencies. The adjacent openblas.dll
must provide the same LP64 LAPACKE routines for dense checks.

## Redistribution

Keep the shared libraries replaceable, retain notices and both GNU license
texts, and permit reverse engineering to debug modifications under
[LGPLv3 section 4](https://spdx.org/licenses/LGPL-3.0-or-later.html).
Provide equivalent access to the exact corresponding sources and build
scripts alongside binary downloads under
[GPLv3 section 6](https://spdx.org/licenses/GPL-3.0-only.html).
Before publishing, verify ongoing availability of that source for these
binaries, including Windows runtime components and their license terms.
