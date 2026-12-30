"""Use only the replaceable shared libraries beside this extension."""

from pathlib import Path

from ._native import ABI_VERSION, HAS_HIGHS, __version__, _configure, run, set_temporary_folder

_libs = Path(__file__).resolve().parent / "_libs"
_mpfr = list(_libs.glob("libmpfr*"))
HAS_MPFR = _configure(str(_mpfr[0] if len(_mpfr) == 1 else _libs / "missing"))
__all__ = ["ABI_VERSION", "HAS_HIGHS", "HAS_MPFR", "__version__", "run", "set_temporary_folder"]
if not HAS_MPFR:
    raise ImportError("Bundled MPFR/GMP missing or failed directed rounding checks. Reinstall opengams-fast.")
