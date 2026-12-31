# Whole-program engine

`opengams` depends on `opengams-fast` of the same version, and the other way
round. `opengams-fast` has a wheel with the engine for each supported system
and one for all others (`without_engine.py`), whose import fails with the
reason. The pure Python package also works alone, without the engine. For
nonlinear models also install `opengams-ipopt` or configure your own IPOPT
library. Without `OPENGAMS_BACKEND`, `auto` holds, but a missing engine is not
mentioned. Use `OPENGAMS_BACKEND=rust` to run in Rust only.

To install from a checkout before `opengams-fast` of its version is published,
write the wheel without an engine and point pip to it:
`python packages/opengams-fast/without_engine.py dist` and
`pip install --find-links dist .`

## How `auto` chooses

A program starts in Rust, in the model's own folder, with the same file and
command permissions as in Python. The engine first parses the whole
program. Until it runs the first command or embedded code, it keeps what
it needs to take back its own file changes: a copy of each file it is
about to replace, and the names of new files and folders.

What happens next depends on where Rust meets something it does not support:

- Before the first command: the engine restores the files, and the program
  starts again in Python. One line on stderr says why, with file and line.
- After a command or embedded code has started: nothing is repeated. The
  run stops with an error that names the gap and `OPENGAMS_BACKEND=python`.
- A real error of the program, or a failed worker, is reported as it is.
  It never causes a second run, and files written before it stay, as in Python.

A gap found while parsing therefore always leads to Python, except where
`$call` or compile-time Python ran before the text was complete. A file
that cannot be put back, such as a link that a GDX file replaces, counts
like a command. A nested `gams child.gms` is a separate run, and chooses
its engine by the same rule.

Commands and embedded code run only with `--allow-exec` or
`allow_exec=True`. The engine refuses them otherwise, whether they stand in
the source, in an included file or appear after a substitution.

Python runs the program from the start if the engine is missing or does not fit,
if the program continues one that ran in Python, or if an input cannot be passed on, such as an infinite
parameter override. Pass and solver limits apply to each attempt.

A `GAMSRuntime` whose program ran in Rust stays with Rust, in every mode.
Python would lack the definitions of the equations and the random stream,
and running the first program again could repeat commands. A gap in a later
program is therefore an error.

With `OPENGAMS_BACKEND=rust` a gap is always an error. Files are restored
in the same way if no command has run.

## Worker lifetime

A separate Python process loads the extension. Calls on the main thread
reuse one idle process. It ends after a run that took more than a second. Each
request creates a new engine job, runtime, clock and random generator. The
process enters the model's folder for the job and leaves it afterwards.

Commands and embedded code run in the calling process, as they do in
Python mode. The engine asks for them during the job and can answer
questions about symbols meanwhile.

The parent takes the child out of circulation until it receives and
decodes one complete newline-delimited JSON response. An interrupt,
broken pipe, incomplete response or decode failure discards the child
and propagates the failure. No request is resent. A changed environment
or package path replaces the cached child. A forked process never uses or
terminates its parent's worker.

The parent creates one private temporary folder for each worker and passes
it on. The engine keeps its copies there. The parent
removes the folder after the worker has ended, also after Ctrl+C. The
worker removes it if the parent is gone. It stays only if both are killed
at the same moment.

## Programs that go on from a context

The engine keeps nothing between two programs. The option `context` holds
the symbols, options and models of `rt.ctx`, so changes made in Python and
copies of a runtime need no special care. Its field `carry` is a block that
the engine returned with the earlier program and that only the engine
reads: definitions of equations, random stream, put file settings, counters
and what a snapshot does not show about a symbol. The new reply describes
the whole state; displays, solves and log lines are those of the new
program, and Python appends them.

The text of a later program is read as if it followed the earlier ones.
Its labels come after theirs, in the order of the text.

## Functions of the caller

With the option `callbacks`, the engine sends each generated model
(`solve`) and each finished solve (`record`) to the host and waits. Each answer has a
number, which returns as `asked` in the record of that solve. For a solve in
the background the request has its number (`background`) and the `limit` of
solves at the same time. The host replies at once and solves in its own
threads. The engine then asks for what has ended (`{"answers":seconds}`, or
`null` at the end of the program), or for the same solve once more (`again`),
or drops one (`forget`). Meanwhile the host cannot ask for the state. These
requests do not need `allow_exec`: the program cannot name or trigger
them. While the host serves one, it can ask for the state with
`{"get":"*"}`. An error of the function ends the program, and Python raises
the original exception. The first call makes the file changes final.

## Finished models

`opengams.api` and `solve_problem` pass a finished model on as a program:
column j is the variable `vj`, row i the scalar equation `ri`. Bounds, levels
and types travel in `context`, so no number is rounded in text. Python then
puts the reply back in the order of the model and the user's names into the
messages. Both pass the equations as they were written, so the engine checks
the result on those. `solve_problem` takes the finished row instead if the two
no longer agree, because somebody has changed it.

A finished row that the engine sends has `written`, the steps of left minus
right side before terms were collected, only if collecting them may have
changed something: constants or slopes that cancel, a variable that vanishes,
a function of constants. It becomes `EquationIR.exact`.

## ABI 6

ABI 6 adds `export`, `callbacks` and `context` to the options, and `export`
and `carry` to the reply. With an error, `results_read` lists the models whose
results the failed statement read. MANAGE needs it to explain an `abort`.
`messages` holds what the program says to the user (`$log`, `put_utility`,
records left out). A host that passes `say`, a function for one text and
whether it is a warning, gets each message while the program runs, and then
the reply has no `messages`. Some warnings are only for `say` and not in the
program's log, such as the one about a substitute solver, which also starts
the `message` of the solve. MANAGE sets `annual_retry`: an annual model that
fails twice in a row gets one more attempt with a stricter IPOPT, and the
report has its iterations and model status as `ipopt_retry`.
With the output `summary` and `listing`, the engine writes the listing itself
and sends no symbols; `params` lists the names of the parameters if the job
has `param_overrides`. `opengams run` works like this unless JSON or GDX
output is wanted. `ipopt_options` holds pairs of name and value for IPOPT; a
JSON integer, number or text decides the type. The option `scratch` names
the caller's folder for `%gams.scrdir%`, which later programs can still read.

A host that passes `solved`, a function for one JSON text, gets the record of
each solve with the output `detailed` as soon as it exists, and the reply lacks
them. Python keeps them compressed and builds a problem when somebody reads it.
It works with and without `say`. Without `keep_solves`, the engine makes no such
records and keeps displays only until they are in the listing. If a listing exceeds
1 MB, `listing` is not a text but four parts: solves, more solves, displays,
more displays. The first of each pair is the name and `size` of a file in the
folder `running` of the worker's temporary folder, the other one the text that
follows. The caller reads the files before the next job.

With the option `packed` the records of a symbol are not nested lists but `count`, `keys` (the
label numbers of all keys, u32) and `values` (f64), both little-endian and
base64. EPS is -0.0, and NA is told from UNDF by its bits. A set has `texts`,
pairs of record number and text, in place of `values`. The numbers count in
`labels`, or in `folded` if the program has read labels that `labels` does not
list. Keys of different length, displays and solves remain nested lists.

Jobs pass `undo` to have their file changes taken back. The reply to an
unsupported job has `restart` set if the folder is as before. Older wheels
are refused.

Changes are taken back only before the first host request. A file is
copied to the temporary folder just before it is first overwritten. An
appended file only needs its old length. The changes become final, and
the reply has no `restart`, if

- the copies would exceed 256 MB or the disk is full,
- a GDX file replaces a symbolic link, or a file cannot be read,
- a file to be written has several names (hard links),
- another program has changed or removed one of the files. The engine
  compares size, time and, except on Windows, file number. It then leaves
  every file alone.

Text files are written in place, as in Python, so links, access rights and
write protection count. GDX files are replaced by rename. A failed restore
is reported and also rules out a restart. The worker ends at once when its
caller does, and files then stay as a stopped Python run would leave them.

The PyO3 module exposes its package version, ABI_VERSION and capability
flags. Its run function accepts a JSON Job and an optional synchronous
exchange function. It calls opengams_engine::run once. Detailed responses
include ordered records, special numbers, original locations, generated
columns, linear terms and flat nonlinear instructions per solve. Python
rebuilds ExecutionContext and uses its ordinary listing and export code.
No borrowed pointer crosses the ABI. A trusted host
can request symbols while servicing an embedded block. The worker owns
the current directory, IPOPT environment and stdout redirection. MANAGE
passes SAM convergence settings and delivers progress when the step
returns. LP/MPS export solves only if a later statement can depend on a
result. CLI run, check and every export use the dispatcher.

## Building and verification

Run `python packages/opengams-fast/build.py` with Python 3.12, Rust stable,
CMake, a C++ compiler and maturin 1.x. The script checks the highspy source
digest and builds static MIT HiGHS 1.16.1 with 32-bit indices and no zlib
dependency. The wheel contains license notices and a dependency inventory.
The CI targets are glibc 2.28 on x86-64 and AArch64, macOS 14 on ARM64,
macOS 11 on x86-64 and Windows x64 with MSVC. A single cp310-abi3 wheel serves standard
CPython 3.10 and later on each target.

All five wheels ship GMP 6.3.0 and MPFR 4.2.2 from digest-pinned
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
