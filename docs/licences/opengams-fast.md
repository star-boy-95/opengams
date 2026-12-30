# Bundled libraries in opengams-fast — release draft

The Python-only distribution contains none of these libraries. The fast
wheel copies shared objects from [gmpy2 2.3.2](https://pypi.org/project/gmpy2/2.3.2/)
without modifying them. The four input archives and their SHA-256 digests
are pinned in [build.py](../../packages/opengams-fast/build.py). The gmpy2
extension and MPC are omitted.

## Sources and rebuild inputs

The hashes below cover the downloadable archives, before extraction.
The [gmpy2 build script](https://github.com/gmpy2/gmpy2/blob/v2.3.2/scripts/cibw_before_all.sh)
applies fat_build_fix.diff, dll-importexport.diff and gcc15.diff to GMP,
replaces config.guess, and builds shared GMP and MPFR. Include that script,
the patches and the wheel repair configuration with corresponding source.
Use the build flags for the target in that release.

[sources.py](../../packages/opengams-fast/sources.py) downloads the archives
of GMP, MPFR and gmpy2 below and checks their hashes. They are attached to
each release on GitHub. The build script of gmpy2 takes MPFR as .tar.gz,
which has the same contents as the .tar.xz here.

| Input | SHA-256 |
| --- | --- |
| [GMP 6.3.0](https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz) | `a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898` |
| [MPFR 4.2.2](https://www.mpfr.org/mpfr-4.2.2/mpfr-4.2.2.tar.xz) | `b67ba0383ef7e8a8563734e2e889ef5ec3c3b898a01d00fa0a6869ad81c6ce01` |
| [gmpy2 2.3.2, with the build scripts and patches](https://files.pythonhosted.org/packages/0b/3d/1c648af871024438207d5a017fb3f0ebc6da6b59bb9ff6f5047464a3192d/gmpy2-2.3.2.tar.gz) | `f20b7e2f8fd16f8d6846bb5b73359c3cc5aa41ec5cf266321d362f547c8fd097` |
| [MSYS2 GCC 16.2.0-4 source](https://repo.msys2.org/mingw/sources/mingw-w64-gcc-16.2.0-4.src.tar.zst) | `a1792a44764405bc365746e0e60f0daa122076cec0dddd35a781d141f94273cf` |
| [MSYS2 winpthreads 14.0.0.r426.g4564ee4b5-1 source](https://repo.msys2.org/mingw/sources/mingw-w64-winpthreads-14.0.0.r426.g4564ee4b5-1.src.tar.zst) | `5493832de1b7e24f09edb556ed409091b0844f9677212c4865618d6f93c508be` |

Both Windows DLLs matched the UCRT64 package contents byte for byte.
Each source PKGBUILD digest matched the binary package's .BUILDINFO.

| DLL and upstream package | DLL SHA-256 |
| --- | --- |
| [libgcc_s_seh-1.dll](https://repo.msys2.org/mingw/ucrt64/mingw-w64-ucrt-x86_64-libgcc-16.2.0-4-any.pkg.tar.zst) | `68ca4574b331402879dec403ba4f14491c9b8fc4aa3f4a41432008714b9bc5df` |
| [libwinpthread-1.dll](https://repo.msys2.org/mingw/ucrt64/mingw-w64-ucrt-x86_64-libwinpthread-14.0.0.r426.g4564ee4b5-1-any.pkg.tar.zst) | `76cc52adfcdb8c800813b2ae8da42a908934eb1ee54ce8e9744fc8d703c76ee1` |

## Replacing the libraries

Locate the installed directory with
`python -c "import importlib.util as u, pathlib; print(pathlib.Path(u.find_spec('opengams_fast').origin).parent / '_libs')"`.
Close processes using the wheel, back up this directory and copy compatible
replacements under the same filenames. Keep the platform architecture,
GMP 64-bit limbs, MPFR 4 C long precision and exponent, and the dependency
names embedded in the binaries. On macOS preserve valid library signatures
and relative install names. Restart Python and run
`python -c "import opengams_fast as f; assert f.HAS_MPFR"` to check loading
and directed rounding. Reinstallation may replace local changes.

## Distribution review

Keep the GNU GPL and LGPL texts in _libs and allow replacement and reverse
engineering for debugging modified libraries under [LGPLv3 section 4](https://spdx.org/licenses/LGPL-3.0-or-later.html).
Provide equivalent access to exact corresponding sources and build scripts
with the binaries under [GPLv3 section 6](https://spdx.org/licenses/GPL-3.0-only.html).
Before publishing, verify continued source availability and retain the
[Windows runtime exception](../../packages/opengams-fast/licenses/GCC-EXCEPTION.txt)
and [winpthreads notices](../../packages/opengams-fast/licenses/winpthreads.txt).
