# opengams-fast

An optional engine for [OpenGAMS](https://github.com/star-boy-95/opengams), written in Rust. It runs `.gms` programs in place of the Python engine and keeps the same commands, listings, GDX files and Python API.

```bash
pip install --upgrade "opengams[fast]"
```

Both packages must have the same version. Python remains the default: set `OPENGAMS_BACKEND=auto` to use Rust, and run `opengams doctor` to see which engine is active.

Ready-made packages exist for Python 3.10 or newer on Windows (64-bit Intel/AMD), macOS 14 or newer on Apple processors, and Linux with glibc 2.28 or newer (64-bit Intel/AMD and ARM).

See the [Rust engine guide](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md) for limits, file handling and how to switch back.

The packages contain HiGHS, GNU MPFR and GNU GMP. Their licences and the addresses of their source code are in `THIRD_PARTY_LICENSES`.
