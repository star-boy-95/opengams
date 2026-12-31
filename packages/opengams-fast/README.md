# opengams-fast

The engine of [OpenGAMS](https://github.com/star-boy-95/opengams), written in Rust. It runs `.gms` programs in place of the older Python engine and keeps the same commands, listings, GDX files and Python API.

```bash
pip install --upgrade opengams
```

This installs both packages. They must have the same version. Run `opengams doctor` to see which engine is active, and set `OPENGAMS_BACKEND=python` to use the Python engine.

Ready-made packages exist for Python 3.10 or newer on Windows (64-bit Intel/AMD), macOS 14 or newer on Apple processors, macOS 11 or newer on Intel processors, and Linux with glibc 2.28 or newer (64-bit Intel/AMD and ARM). On other computers this package has no engine, and OpenGAMS uses its Python engine.

See the [Rust engine guide](https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md) for limits, file handling and how to switch back.

The packages contain HiGHS, GNU MPFR and GNU GMP. Their licences and the addresses of their source code are in `THIRD_PARTY_LICENSES`.
