# Optional native libraries

See [the handoff](../STATUS.md) for HiGHS, IPOPT and MPFR. None of the
native libraries are used by the portable engine.

## Float64 array power on Linux x86-64

For comparisons with a NumPy wheel that uses the x86-64-v4 dispatch of
`power`, the solver tape can use the same high-accuracy SVML operation.
Supply the assembly file separately. The build never downloads code,
imports NumPy or links a Python extension. The compiler only needs the
single double precision power kernel. This is a math library, independent
of both solvers. Its distribution license is in
[THIRD_PARTY_LICENSES](../../THIRD_PARTY_LICENSES).

For the observations in this worktree the input was
`numpy/_core/src/umath/svml/linux/avx512/svml_z0_pow_d_ha.s` from the
NumPy 2.6.0 source distribution on PyPI. The archive SHA256 was
`6fcc9ec1756182441386a98badcdda90f3f4146b80732bbb8dd0f46e2e5ac42f`.
Given that file as `$POWER_SOURCE`, from the repository root run

```sh
export OPENGAMS_SVML_DIR="$WORK/vector"
mkdir -p "$OPENGAMS_SVML_DIR"
cc -O3 -mavx512f -fPIC -c crates/opengams-native/power.c -o "$OPENGAMS_SVML_DIR/wrapper.o"
cc -fPIC -c "$POWER_SOURCE" -o "$OPENGAMS_SVML_DIR/power.o"
ar rcs "$OPENGAMS_SVML_DIR/libopengams_power.a" "$OPENGAMS_SVML_DIR/wrapper.o" "$OPENGAMS_SVML_DIR/power.o"
cargo test --locked -p opengams-native power
```

The wrapper uses the platform C ABI and evaluates the three powers needed
by a value and its first two derivatives in one operation. Rebuild the
archive if the wrapper changes. Use a trusted library with that ABI.
The Rust adapter checks CPU features before the call. With the variable
unset or without the required features, the tape uses scalar powers.
These can round differently and change a nonlinear solver's trajectory.
Source expression evaluation and directed verification are independent
of this option.
