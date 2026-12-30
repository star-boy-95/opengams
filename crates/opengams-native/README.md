# Optional native libraries

See [the handoff](../STATUS.md) for HiGHS, IPOPT and MPFR. None of the
native libraries are used by the portable engine.

## Float64 array math on Linux x86-64

For comparisons with a NumPy wheel that uses the x86-64-v4 dispatch of
`power`, `exp` and `log`, the solver tape can use the same high-accuracy SVML operations.
Supply the assembly files separately. The build never downloads code,
imports NumPy or links a Python extension. The compiler only needs the
three double precision kernels. This is a math library, independent
of both solvers. Its distribution license is in
[THIRD_PARTY_LICENSES](../../THIRD_PARTY_LICENSES).

For the observations in this worktree the source was
`numpy/_core/src/umath/svml/linux/avx512` from the
NumPy 2.6.0 source distribution on PyPI. The archive SHA256 was
`6fcc9ec1756182441386a98badcdda90f3f4146b80732bbb8dd0f46e2e5ac42f`.
Given that directory as `$SVML_SOURCE`, from the repository root run

```sh
export OPENGAMS_SVML_DIR="$WORK/vector"
sh crates/opengams-native/prepare-vector.sh "$SVML_SOURCE"
cargo test --locked -p opengams-native vector_math
```

The wrapper uses the platform C ABI and evaluates the three powers needed
by a value and its first two derivatives in one operation. Rebuild the
archive if the wrapper changes. Use a trusted library with that ABI.
The Rust adapter checks CPU features before the call. With the variable
unset or without the required features, the tape uses scalar functions.
These can round differently and change a nonlinear solver's trajectory.
Source expression evaluation and directed verification are independent
of this option.
