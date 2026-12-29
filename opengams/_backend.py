"""Select the optional extension once, before running any models."""

import os

from opengams._version import __version__


def _select(mode: str):
    if mode == "python":
        return None
    if mode not in ("auto", "rust"):
        raise ValueError("OPENGAMS_BACKEND must be auto, python or rust")
    try:
        import opengams_fast

        if (getattr(opengams_fast, "ABI_VERSION", None) != 1
                or getattr(opengams_fast, "__version__", None) != __version__):
            raise ImportError("incompatible opengams-fast")
        return opengams_fast
    except (ImportError, OSError) as exc:
        if mode == "rust":
            raise ImportError(f"OPENGAMS_BACKEND=rust requires opengams-fast=={__version__}: {exc}") from exc
        return None


native = _select(os.environ.get("OPENGAMS_BACKEND", "auto"))
