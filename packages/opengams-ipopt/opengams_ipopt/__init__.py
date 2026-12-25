"""Discovery and loader helpers for prebuilt native IPOPT shared libraries."""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import re
import sys
import sysconfig
import threading
from typing import Any

from opengams_ipopt._version import __version__

__all__ = [
    "__version__",
    "info",
    "library_path",
    "libs_dir",
    "preload_dependencies",
]

_LOCK = threading.RLock()
_DLL_DIR_HANDLES: dict[str, Any] = {}
_PRELOADED_HANDLES: dict[str, ctypes.CDLL] = {}

_SO_PATTERN = re.compile(r"\.so(\.[0-9]+)*$")
_DYLIB_PATTERN = re.compile(r"\.dylib(\.[0-9]+)*$")


def libs_dir() -> pathlib.Path:
    """Return the resolved path to the bundled shared libraries directory."""
    return (pathlib.Path(__file__).resolve().parent / "_libs").resolve()


def _is_safe_filename(name: Any) -> bool:
    """Return True if *name* is a plain filename with no directory traversal."""
    if not isinstance(name, str) or not name or name in {".", ".."}:
        return False
    if "/" in name or "\\" in name:
        return False
    return pathlib.PurePath(name).name == name


def _is_shared_library(path: pathlib.Path) -> bool:
    """Return True if *path* is a regular shared library file."""
    if not path.is_file():
        return False
    name = path.name
    lower = name.lower()
    if lower.endswith(".dll"):
        return True
    if _DYLIB_PATTERN.search(name):
        return True
    if _SO_PATTERN.search(name):
        return True
    return False


def _load_manifest(directory: pathlib.Path) -> dict[str, Any]:
    """Read ``_manifest.json`` from *directory* if present and valid."""
    manifest_path = directory / "_manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _candidate_library_names(platform_name: str) -> tuple[str, ...]:
    if platform_name == "darwin":
        return ("libipopt.3.dylib", "libipopt.dylib")
    if platform_name == "win32":
        return ("ipopt-3.dll", "libipopt-3.dll", "ipopt.dll", "libipopt.dll")
    return ("libipopt.so.3", "libipopt.so")


def _find_ipopt_library(
    directory: pathlib.Path,
    manifest: dict[str, Any],
    *,
    platform_name: str | None = None,
) -> pathlib.Path | None:
    """Locate the primary bundled ``libipopt`` shared library inside *directory*."""
    if not directory.is_dir():
        return None

    manifest_lib = manifest.get("library_filename")
    if _is_safe_filename(manifest_lib):
        candidate = directory / manifest_lib
        if candidate.is_file():
            return candidate.resolve()

    plat = platform_name or sys.platform
    for name in _candidate_library_names(plat):
        candidate = directory / name
        if candidate.is_file():
            return candidate.resolve()

    # Fallback scan for versioned filenames (e.g. libipopt.so.3.14.17, libipopt.3.14.dylib)
    entries = sorted(p for p in directory.iterdir() if _is_shared_library(p))
    if plat == "darwin":
        for p in entries:
            if p.name.startswith("libipopt") and _DYLIB_PATTERN.search(p.name):
                return p.resolve()
    elif plat == "win32":
        for p in entries:
            lower = p.name.lower()
            if "ipopt" in lower and lower.endswith(".dll"):
                return p.resolve()
    else:
        for p in entries:
            if p.name.startswith("libipopt") and _SO_PATTERN.search(p.name):
                return p.resolve()
    return None


def library_path() -> pathlib.Path:
    """Return the resolved path to the bundled IPOPT shared library.

    Raises ``FileNotFoundError`` if no bundled library is present (for example,
    in an un-staged source checkout).
    """
    directory = libs_dir()
    manifest = _load_manifest(directory)
    found = _find_ipopt_library(directory, manifest)
    if found is None:
        raise FileNotFoundError(
            f"Bundled IPOPT shared library not found in {directory}. "
            "Install a platform wheel of opengams-ipopt or stage libraries "
            "with packages/opengams-ipopt/scripts/bundle_ipopt.py."
        )
    return found


_SINGLE_THREAD_ENV_DEFAULTS = (
    ("OMP_NUM_THREADS", "1"),
    ("OPENBLAS_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
)


def preload_dependencies() -> None:
    """Prepare the dynamic loader for loading the bundled IPOPT library.

    Idempotent and thread-safe:
    - Sets single-threaded BLAS/OpenMP environment defaults (``OMP_NUM_THREADS``,
      ``OPENBLAS_NUM_THREADS``, ``MKL_NUM_THREADS``, ``VECLIB_MAXIMUM_THREADS``)
      via ``os.environ.setdefault`` before loading native libraries so sequential
      MUMPS / BLAS execution remains deterministic unless the caller overrides them.
    - On Windows, registers ``libs_dir()`` with ``os.add_dll_directory`` (retaining
      the handle for process lifetime) and prepends it to ``PATH`` if absent.
    - If ``_manifest.json`` declares ``preload_order``, loads listed dependent
      libraries from ``libs_dir()`` using ``RTLD_LOCAL`` (POSIX) or default DLL
      search flags (Windows) so transitive symbols resolve without polluting
      the global namespace.
    """
    with _LOCK:
        for env_key, env_val in _SINGLE_THREAD_ENV_DEFAULTS:
            os.environ.setdefault(env_key, env_val)

        directory = libs_dir()
        if not directory.is_dir():
            return

        dir_str = str(directory)
        if sys.platform == "win32":
            if dir_str not in _DLL_DIR_HANDLES and hasattr(os, "add_dll_directory"):
                _DLL_DIR_HANDLES[dir_str] = os.add_dll_directory(dir_str)
            current_path = os.environ.get("PATH", "")
            path_entries = current_path.split(os.pathsep) if current_path else []
            norm_dir = os.path.normcase(os.path.normpath(dir_str))
            norm_entries = {os.path.normcase(os.path.normpath(p)) for p in path_entries if p}
            if norm_dir not in norm_entries:
                os.environ["PATH"] = (
                    f"{dir_str}{os.pathsep}{current_path}" if current_path else dir_str
                )

        manifest = _load_manifest(directory)
        preload_order = manifest.get("preload_order")
        if not isinstance(preload_order, list):
            return

        rtld_local = getattr(ctypes, "RTLD_LOCAL", None)
        for dep_name in preload_order:
            if not _is_safe_filename(dep_name):
                continue
            dep_path = (directory / dep_name).resolve()
            if not dep_path.is_file():
                continue
            key = str(dep_path)
            if key in _PRELOADED_HANDLES:
                continue
            if sys.platform != "win32" and rtld_local is not None:
                _PRELOADED_HANDLES[key] = ctypes.CDLL(key, mode=rtld_local)
            else:
                _PRELOADED_HANDLES[key] = ctypes.CDLL(key)


def info() -> dict[str, Any]:
    """Return metadata describing this ``opengams-ipopt`` installation.

    Never raises even when called from an un-staged source checkout.
    """
    directory = libs_dir()
    manifest = _load_manifest(directory)
    found = _find_ipopt_library(directory, manifest)
    bundled_libs = (
        sorted(p.name for p in directory.iterdir() if _is_shared_library(p))
        if directory.is_dir()
        else []
    )
    ipopt_version = manifest.get("ipopt_version")
    if ipopt_version is not None:
        ipopt_version = str(ipopt_version)
    platform_tag = manifest.get("platform")
    if not isinstance(platform_tag, str) or not platform_tag:
        platform_tag = sysconfig.get_platform()

    return {
        "package_version": __version__,
        "ipopt_version": ipopt_version,
        "platform": platform_tag,
        "library_path": str(found) if found is not None else None,
        "bundled_libs": bundled_libs,
    }
