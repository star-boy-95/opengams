# OpenGAMS native ABI 1

This is the contract for exchanging buffers. It does not expose Rust struct
layouts, Python objects or machine addresses. The wheel exports ABI_VERSION
and __version__. Python selects the backend once at import. Set
OPENGAMS_BACKEND to python to skip the import, rust to require a matching
wheel, or auto (default) to try it and otherwise use Python. Doctor shows the
selection. Selection permits individual kernels to decline a request. Python
remains responsible for the solver verdict and all undecided checks.

## Buffers

Each named vector is contiguous, little endian, naturally aligned and of
known length. Indices and offsets are zero-based u32 unless specified.
Offsets start at zero, never decrease and end at the payload length.
Values are IEEE binary64. An owner keeps inputs alive and immutable for a
call. Outputs have separate storage. Validate shapes, limits, indices and
checked size arithmetic before use. Reject unknown versions. New incompatible
layouts or changes to existing opcode semantics require a new version.

## Derivative tape

For N nodes, op[N] (u8), start[N+1], child[start[N]], weight[start[N]],
slot[N], level[N]. Each child precedes its parent and has smaller level.
Variables occupy the first n nodes in column order. roots[m] identifies
the residuals lhs minus rhs in constraint order (free rows omitted).
The objective is sign times x[column], with column 0xffffffff for zero.
The mutable numeric data are x[n], lower[n], upper[n] and parameter[P].
slot is an index into parameter for constants, sum intercepts, constant
powers and smoothing parameters. Otherwise slot is 0xffffffff.
Only change a slot in place when structure and derivative sparsity stay
valid. Such changes invalidate cached values and derivatives.

Codes in each range are consecutive, left to right.

| Codes | Operations |
|---|---|
| 0–2 | variable, constant, weighted sum |
| 3–9 | add, subtract, multiply, divide, power, min, max |
| 10–13 | arctan2, binomial, ncpvupow, ncpvusin |
| 14–15 | unary plus, unary minus |
| 16–22 | exp, log, log10, log2, sqrt, sqr, abs |
| 23–28 | sin, cos, tan, arctan, arcsin, arccos |
| 29–35 | sigmoid, sinh, cosh, tanh, errorf, entropy, gamma |
| 36–42 | loggamma, sllog10, sqlog10, slrec, sqrec, signpowc, powc |

Leaves have zero children, sums any number, codes 3–13 two ordered
operands and 14–42 one. Only sums use weights. Preserve term order,
grouping and rounding from CompiledNLSystem. Composite functions such as
centropy and edist lower to these primitives in the evaluator. Do not
substitute a folded tape for an equation as written in verification.

The Jacobian (m by n) and symmetric Hessian of the Lagrangian (n by n,
lower triangle including diagonal) each use row[K], column[K], value[K]
in the schedule's fixed COO order, one slot per structural entry, including
numerical zero. CSR replaces row with offsets of length row count plus one
after stable grouping by row. Multipliers have length m. The objective
has constant gradient and zero Hessian.

Result codes are 0 success, 1 unsupported (use Python), 2 domain or
nonfinite value, 3 undefined first derivative, 4 undefined second
derivative, 5 malformed buffer, 6 limit exceeded, 7 inconclusive (use
Python). Never consume partial outputs on error. Derivative errors apply
to the requested outputs, including singular derivatives at finite values.

## Sparse symbols and GDX v7

A UEL table holds byte offsets and concatenated UTF-8 bytes in registration
order, after decoding source text. ID 1 is the first label, 0 is reserved.
Preserve spelling and use the runtime's label equivalence. For R records of
dimension D (0 through 20), key[R*D] is row-major UEL IDs, with a separate
domain ID per axis (0 for wildcard). A scalar has no key words. An absent
record differs from a stored zero. Sets carry text IDs (0 for no text),
parameters one value, and variables and equations five values per record
in level, marginal, lower, upper, scale order. Aliases reference their
target symbol ID (one-based, 0 for universe). Preserve record order.

| Value | binary64 bits |
|---|---|
| EPS | 8000000000000000 |
| NA | 7ff80000000007a2 |
| UNDF | 7ff8000000000000 |
| +INF | 7ff0000000000000 |
| -INF | fff0000000000000 |

Other NaNs classify as UNDF. Acronym i (one-based) is i times 1e301.
These are memory encodings. On disk use the v7 value tags, byte order,
delta keys and section limits in opengams/gdx/binary.py. A file section
is a bounded byte slice, never a trusted count of records. Keep metadata,
acronym remapping, text decoding and domain checks at the Python boundary
when delegating just the record stream.
