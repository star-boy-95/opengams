# Optional whole-program engine

The pure Python wheel remains independent. Install the matching
`opengams-fast` wheel to enable Rust. Once the wheels are published,
`pip install "opengams[fast]"` will install the pair. For nonlinear models
also install `opengams-ipopt` and the system MPFR library described below.
Use `OPENGAMS_BACKEND=rust` for explicit native execution. Python remains
the default even if the extension is installed.

## Choosing once and falling back safely

In `auto`, the dispatcher first checks the extension version and ABI.
It sends programs with directives, substitutions, files, commands,
callbacks, loops, time readings or solves straight to Python. The check
is deliberately conservative. A keyword in a comment can select Python.
This keeps one solver time budget and avoids trying to undo a command or
reconstructing files that a later statement already read.

For the remaining jobs the worker gets no file or execution permission
and no host. The permission boundary is enforced by the engine even if
the initial text check misses a spelling. A native attempt can compute
private values, but cannot publish displays, files or callbacks. Only
an explicit `unsupported` reply discards those values and runs Python
with the original arguments. This can spend extra CPU on pure expressions.

Program diagnostics (including language-level NotSupportedError), worker
failures and invalid replies propagate. Explicit Rust runs never retry.
These have ordinary source-order I/O semantics, so a command or a file
written before a later failure can remain visible. There is no transaction
around arbitrary external commands. Studio disables both permissions
regardless of the requested backend.

## ABI 2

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

Linux loads system libmpfr.so.6. Apple Silicon can use an existing
/opt/homebrew/opt/mpfr/lib/libmpfr.6.dylib. The wheel does not install
Homebrew. Without that library, use Python for nonlinear solves.
Both have the LP64 layout expected by the native adapter. Windows has
a different long width and no compatible adapter here. It can use the
rational linear verifier, but must decline nonlinear solves requiring
MPFR or IPOPT. Unix workers prefer an absolute OPENGAMS_IPOPT_LIB
path to an ABI-compatible library with 32-bit indices, then the
opengams-ipopt package. The worker never substitutes a less precise
verification tolerance. Scalar math uses platform math functions without
fast-math or optional SVML. The same parity comparator runs everywhere.
GDX uses system libz.so.1 on Linux when available and miniz_oxide
otherwise. Equivalent compressed streams can differ in bytes.

No MPFR or GMP binaries ship in these wheels. Bundling either calls for
a licensing review of the exact builds. Under [LGPLv3 section 4 and section 6
of the incorporated GPL](https://spdx.org/licenses/LGPL-3.0-or-later.html),
distributors must preserve notices, provide license texts and make
corresponding library source available under the applicable distribution
terms. Users must be able to replace or relink the library and debug
modifications. Static linking can require supplying relinkable application
code. Check GMP's license separately before redistributing it.
