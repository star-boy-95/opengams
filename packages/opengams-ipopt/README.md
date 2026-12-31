# opengams-ipopt

Prebuilt native [IPOPT](https://github.com/coin-or/Ipopt) shared libraries
(with sequential MUMPS and single-threaded BLAS/LAPACK) packaged for
[OpenGAMS](https://github.com/star-boy-95/opengams).

## Why a companion package?

`opengams-ipopt` ships pure-Python discovery code alongside relocated native
shared libraries in `opengams_ipopt/_libs/`. Wheels are tagged
`py3-none-<platform>` (`macosx_14_0_arm64`, `macosx_11_0_x86_64`,
`manylinux_2_28_x86_64`, `manylinux_2_28_aarch64`, `win_amd64`), so a single platform wheel works across
Python 3.10 through 3.15+ with zero C-API ABI coupling and zero runtime Python
dependencies.

OpenGAMS loads the bundled `libipopt` directly through Python's `ctypes`
standard library module without requiring a C compiler, Conda, or `cyipopt`.

## Python API

```python
import ctypes
import opengams_ipopt

opengams_ipopt.preload_dependencies()
lib = ctypes.CDLL(str(opengams_ipopt.library_path()))
print(opengams_ipopt.info())
```

Functions exported by `opengams_ipopt`:

- `libs_dir() -> pathlib.Path`: directory containing bundled shared libraries.
- `library_path() -> pathlib.Path`: resolved path to the bundled `libipopt`
  shared library (raises `FileNotFoundError` if un-staged).
- `preload_dependencies() -> None`: idempotent platform loader setup
  (`os.add_dll_directory` on Windows, optional manifest dependency preloading).
- `info() -> dict`: metadata dictionary containing `package_version`,
  `ipopt_version`, `platform`, `library_path`, and `bundled_libs`.

## Building a platform wheel

From the repository root, given a build prefix containing IPOPT, sequential
MUMPS, and single-threaded BLAS/LAPACK (for example a `conda-forge` prefix):

```bash
python packages/opengams-ipopt/scripts/bundle_ipopt.py \
  --prefix /path/to/ipopt-prefix \
  --pkgs-dir /path/to/mamba/pkgs \
  --platform-tag manylinux_2_28_x86_64 \
  --output-dir dist
```

## Licensing

The `opengams-ipopt` Python wrapper is MIT-licensed (see `LICENSE`). Compiled
native wheels bundle upstream third-party libraries under their respective
open-source licenses (including EPL-2.0 for Ipopt, CeCILL-C for MUMPS,
BSD-3-Clause for BLAS/LAPACK, and applicable compiler runtime exceptions).
Complete verbatim license texts are included in every wheel's
`dist-info/licenses/` directory (see `THIRD_PARTY_LICENSES`).

OpenGAMS is an independent open-source project and is not affiliated with or
endorsed by GAMS Development Corp., GAMS Software GmbH, or COIN-OR.
