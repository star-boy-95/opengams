"""Pure-Python ctypes bindings for IPOPT's standard C API (IpStdCInterface).

Provides direct access to ``libipopt`` without requiring a compiled ``cyipopt``
extension, with automatic library discovery:

1. ``OPENGAMS_IPOPT_LIB`` environment variable (raises a clear error if invalid)
2. Bundled ``opengams_ipopt`` companion wheel package (if importable)
3. System ``libipopt`` shared library
4. Automatic fallback to ``cyipopt`` (handled by :mod:`opengams.solvers.ipopt`
   and reported by :func:`ipopt_backend_info`)
"""

from __future__ import annotations

import ctypes
import ctypes.util
import importlib
import importlib.metadata
import importlib.util
import os
import re
import signal
import sys
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from opengams.errors import SolverError
from opengams.solvers.base import running

# ---------------------------------------------------------------------------
# IpStdCInterface C ABI types
# ---------------------------------------------------------------------------

Index = ctypes.c_int
Int = ctypes.c_int
Number = ctypes.c_double
Bool = ctypes.c_bool
UserDataPtr = ctypes.c_void_p
IpoptProblem = ctypes.c_void_p

TRUE = True
FALSE = False

Eval_F_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    ctypes.POINTER(Number),
    Bool,
    ctypes.POINTER(Number),
    UserDataPtr,
)

Eval_G_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    ctypes.POINTER(Number),
    Bool,
    Index,
    ctypes.POINTER(Number),
    UserDataPtr,
)

Eval_Grad_F_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    ctypes.POINTER(Number),
    Bool,
    ctypes.POINTER(Number),
    UserDataPtr,
)

Eval_Jac_G_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    ctypes.POINTER(Number),
    Bool,
    Index,
    Index,
    ctypes.POINTER(Index),
    ctypes.POINTER(Index),
    ctypes.POINTER(Number),
    UserDataPtr,
)

Eval_H_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    ctypes.POINTER(Number),
    Bool,
    Number,
    Index,
    ctypes.POINTER(Number),
    Bool,
    Index,
    ctypes.POINTER(Index),
    ctypes.POINTER(Index),
    ctypes.POINTER(Number),
    UserDataPtr,
)

Intermediate_CB = ctypes.CFUNCTYPE(
    Bool,
    Index,
    Index,
    Number,
    Number,
    Number,
    Number,
    Number,
    Number,
    Number,
    Number,
    Index,
    UserDataPtr,
)

REQUIRED_SYMBOLS: tuple[str, ...] = (
    "CreateIpoptProblem",
    "FreeIpoptProblem",
    "AddIpoptStrOption",
    "AddIpoptNumOption",
    "AddIpoptIntOption",
    "SetIntermediateCallback",
    "IpoptSolve",
)

SYSTEM_LIB_NAMES: tuple[str, ...] = (
    "libipopt.so.3",
    "libipopt.so",
    "libipopt.3.dylib",
    "libipopt.dylib",
    "ipopt-3.dll",
    "ipopt.dll",
)

# IPOPT ApplicationReturnStatus descriptions (IpReturnCodes_inc.h)
STATUS_MESSAGES: dict[int, str] = {
    0: (
        "Algorithm terminated successfully at a locally optimal point, "
        "satisfying the convergence tolerances (can be specified by options)."
    ),
    1: (
        "Algorithm stopped at a point that was converged, not to 'desired' tolerances, "
        "but to 'acceptable' tolerances (see the acceptable-... options)."
    ),
    2: "Algorithm converged to a point of local infeasibility. Problem may be infeasible.",
    3: "Search direction becomes too small.",
    4: "Iterates diverging; problem might be unbounded.",
    5: "Stopping optimization at current point as requested by user.",
    6: "Feasible point for square problem found.",
    -1: "Maximum number of iterations exceeded (can be specified by an option).",
    -2: "Restoration phase failed, algorithm doesn't know how to proceed.",
    -3: "An unrecoverable error occurred in the step computation.",
    -4: "Maximum CPU time exceeded.",
    -5: "Maximum wallclock time exceeded.",
    -10: "Problem has too few degrees of freedom.",
    -11: "Invalid problem definition.",
    -12: "Invalid option.",
    -13: "Invalid number detected.",
    -100: "Unrecoverable exception.",
    -101: "NonIpopt exception thrown.",
    -102: "Insufficient memory.",
    -199: "Internal error.",
}

_VERSION_RE = re.compile(r"(?:^|[^0-9])(3\.\d+(?:\.\d+)?)(?:[^0-9]|$)")

# Original ctypes.CDLL class captured at import time (safe even if ctypes.CDLL is monkeypatched in tests)
_REAL_CDLL = ctypes.CDLL

# Non-NULL dummy buffer for zero-length arrays passed to C functions such as memcpy(..., 0)
_EMPTY_DOUBLE = (Number * 1)(0.0)

_SINGLE_THREAD_ENV_VARS: tuple[str, ...] = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


class IpoptLibraryError(SolverError):
    """Raised when IPOPT's C shared library cannot be found, loaded, or invoked."""


class IpoptOptionError(SolverError, ValueError):
    """Raised when IPOPT rejects an option name or value."""


@dataclass(frozen=True)
class BoundIpoptLibrary:
    """A loaded and signature-bound handle to IPOPT's standard C API."""

    raw: Any
    backend: str  # "bundled" or "system_capi"
    library_path: str
    version: Optional[str]
    CreateIpoptProblem: Any
    FreeIpoptProblem: Any
    AddIpoptStrOption: Any
    AddIpoptNumOption: Any
    AddIpoptIntOption: Any
    SetIntermediateCallback: Any
    IpoptSolve: Any


# Cache keyed by (id(ctypes.CDLL), backend, path_key) so production calls avoid
# repeated dlopen/signature setup while monkeypatched ctypes.CDLL in tests is respected.
_LIBRARY_CACHE: dict[tuple[int, str, str], BoundIpoptLibrary] = {}


def clear_library_cache() -> None:
    """Clear the cached bound IPOPT shared-library handles (useful in tests)."""
    _LIBRARY_CACHE.clear()


@contextmanager
def _single_thread_blas_env() -> Iterator[None]:
    """Ensure single-thread OpenMP/BLAS env defaults during library load if unset."""
    unset = [var for var in _SINGLE_THREAD_ENV_VARS if var not in os.environ]
    for var in unset:
        os.environ[var] = "1"
    try:
        yield
    finally:
        for var in unset:
            os.environ.pop(var, None)


def _has_module(name: str) -> bool:
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _extract_version_from_path(path_or_name: Optional[str]) -> Optional[str]:
    if not path_or_name:
        return None
    candidates = [path_or_name]
    try:
        resolved = str(Path(path_or_name).resolve())
        if resolved not in candidates:
            candidates.insert(0, resolved)
    except OSError:
        pass
    for item in candidates:
        match = _VERSION_RE.search(os.path.basename(item))
        if match:
            return match.group(1)
    return None


def _bind_symbols(
    raw_lib: Any,
    *,
    backend: str,
    library_path: str,
    version: Optional[str] = None,
) -> BoundIpoptLibrary:
    missing: list[str] = []
    funcs: dict[str, Any] = {}
    for sym in REQUIRED_SYMBOLS:
        try:
            funcs[sym] = getattr(raw_lib, sym)
        except AttributeError:
            missing.append(sym)
    if missing:
        raise IpoptLibraryError(
            f"Shared library {library_path!r} is missing required IPOPT C-API symbols: {', '.join(missing)}"
        )

    signatures: dict[str, tuple[list[Any], Any]] = {
        "CreateIpoptProblem": (
            [
                Index,
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                Index,
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                Index,
                Index,
                Index,
                Eval_F_CB,
                Eval_G_CB,
                Eval_Grad_F_CB,
                Eval_Jac_G_CB,
                Eval_H_CB,
            ],
            IpoptProblem,
        ),
        "FreeIpoptProblem": ([IpoptProblem], None),
        "AddIpoptStrOption": ([IpoptProblem, ctypes.c_char_p, ctypes.c_char_p], Bool),
        "AddIpoptNumOption": ([IpoptProblem, ctypes.c_char_p, Number], Bool),
        "AddIpoptIntOption": ([IpoptProblem, ctypes.c_char_p, Int], Bool),
        "SetIntermediateCallback": ([IpoptProblem, Intermediate_CB], Bool),
        "IpoptSolve": (
            [
                IpoptProblem,
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                ctypes.POINTER(Number),
                UserDataPtr,
            ],
            ctypes.c_int,
        ),
    }

    is_real_cdll = isinstance(raw_lib, _REAL_CDLL)
    for sym, (argtypes, restype) in signatures.items():
        fn = funcs[sym]
        if is_real_cdll:
            fn.argtypes = argtypes
            fn.restype = restype
        else:
            with suppress(AttributeError, TypeError):
                fn.argtypes = argtypes
                fn.restype = restype

    return BoundIpoptLibrary(
        raw=raw_lib,
        backend=backend,
        library_path=library_path,
        version=version or _extract_version_from_path(library_path),
        CreateIpoptProblem=funcs["CreateIpoptProblem"],
        FreeIpoptProblem=funcs["FreeIpoptProblem"],
        AddIpoptStrOption=funcs["AddIpoptStrOption"],
        AddIpoptNumOption=funcs["AddIpoptNumOption"],
        AddIpoptIntOption=funcs["AddIpoptIntOption"],
        SetIntermediateCallback=funcs["SetIntermediateCallback"],
        IpoptSolve=funcs["IpoptSolve"],
    )


def _load_cdll(path_or_name: str, *, backend: str, version: Optional[str] = None) -> BoundIpoptLibrary:
    cache_key = (id(ctypes.CDLL), backend, path_or_name)
    cached = _LIBRARY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    with _single_thread_blas_env():
        raw_lib = ctypes.CDLL(path_or_name)
    resolved_path = getattr(raw_lib, "_name", None) or path_or_name
    bound = _bind_symbols(raw_lib, backend=backend, library_path=str(resolved_path), version=version)
    _LIBRARY_CACHE[cache_key] = bound
    return bound


def _candidate_system_libraries(platform: Optional[str] = None) -> list[str]:
    """Return ordered system shared-library candidates for the current platform."""
    plat = platform or sys.platform
    candidates: list[str] = []
    if plat == "darwin":
        candidates.extend([
            "libipopt.3.dylib",
            "libipopt.dylib",
            "/opt/homebrew/lib/libipopt.3.dylib",
            "/opt/homebrew/lib/libipopt.dylib",
            "/usr/local/lib/libipopt.3.dylib",
            "/usr/local/lib/libipopt.dylib",
        ])
    elif plat in ("win32", "cygwin", "msys"):
        candidates.extend(["ipopt-3.dll", "ipopt.dll"])
    else:
        candidates.extend(["libipopt.so.3", "libipopt.so"])

    found = None
    with suppress(Exception):
        found = ctypes.util.find_library("ipopt")
    if found and found not in candidates:
        candidates.append(found)
    return candidates


def _try_load_bundled() -> tuple[Optional[BoundIpoptLibrary], Optional[str]]:
    """Attempt to load libipopt from the companion ``opengams_ipopt`` wheel package."""
    if not _has_module("opengams_ipopt"):
        return None, None
    try:
        pkg = importlib.import_module("opengams_ipopt")
    except Exception as exc:
        return None, f"opengams_ipopt import failed: {exc}"

    try:
        lib_path_fn = getattr(pkg, "library_path", None)
        if not callable(lib_path_fn):
            return None, "opengams_ipopt does not expose library_path()"
        lib_path = Path(lib_path_fn())
        preload = getattr(pkg, "preload_dependencies", None)
        if callable(preload):
            preload()
    except FileNotFoundError as exc:
        return None, f"opengams_ipopt has no bundled library: {exc}"
    except Exception as exc:
        return None, f"opengams_ipopt library_path() failed: {exc}"

    version: Optional[str] = None
    info_fn = getattr(pkg, "info", None)
    if callable(info_fn):
        with suppress(Exception):
            pkg_info = info_fn()
            if isinstance(pkg_info, dict):
                raw_ver = pkg_info.get("ipopt_version")
                if isinstance(raw_ver, str) and raw_ver.strip():
                    version = raw_ver.strip()

    try:
        bound = _load_cdll(str(lib_path), backend="bundled", version=version)
        return bound, None
    except (OSError, IpoptLibraryError) as exc:
        return None, f"failed to load bundled libipopt at {str(lib_path)!r}: {exc}"


def _try_load_system() -> tuple[Optional[BoundIpoptLibrary], Optional[str]]:
    """Attempt to load a system-installed libipopt shared library."""
    last_error: Optional[str] = None
    for candidate in _candidate_system_libraries():
        try:
            bound = _load_cdll(candidate, backend="system_capi")
            return bound, None
        except (OSError, IpoptLibraryError) as exc:
            last_error = f"{candidate}: {exc}"
    return None, last_error


def load_ipopt_library(*, required: bool = True) -> Optional[BoundIpoptLibrary]:
    """Discover and load IPOPT's C shared library following OpenGAMS precedence.

    Precedence:
    1. ``OPENGAMS_IPOPT_LIB`` env var if set (always raises :class:`IpoptLibraryError` if invalid)
    2. Bundled ``opengams_ipopt`` wheel package if importable and staged
    3. System ``libipopt`` shared library

    Returns ``None`` if ``required=False`` and no C-API library is found (allowing
    fallback to ``cyipopt``). Note that an invalid ``OPENGAMS_IPOPT_LIB`` ALWAYS
    raises :class:`IpoptLibraryError` even when ``required=False``.
    """
    env_lib = os.environ.get("OPENGAMS_IPOPT_LIB", "").strip()
    if env_lib:
        try:
            return _load_cdll(env_lib, backend="system_capi")
        except (OSError, IpoptLibraryError) as exc:
            raise IpoptLibraryError(
                f"OPENGAMS_IPOPT_LIB={env_lib!r} could not be loaded as a valid IPOPT C-API library: {exc}"
            ) from exc

    bundled, bundled_err = _try_load_bundled()
    if bundled is not None:
        return bundled

    system, system_err = _try_load_system()
    if system is not None:
        return system

    if not required:
        return None

    details = "; ".join(msg for msg in (bundled_err, system_err) if msg)
    suffix = f" ({details})" if details else ""
    raise IpoptLibraryError(
        f"Could not find a usable libipopt shared library{suffix}. "
        "Install opengams-ipopt, set OPENGAMS_IPOPT_LIB, or install cyipopt."
    )


def _cyipopt_info() -> tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Inspect cyipopt fallback availability -> (ok, library_path, version, reason)."""
    if not _has_module("cyipopt"):
        return False, None, None, None
    try:
        mod = importlib.import_module("cyipopt")
    except Exception as exc:
        return False, None, None, f"cyipopt import failed: {exc}"
    lib_path = getattr(mod, "__file__", None)
    version = getattr(mod, "__version__", None)
    if not version:
        with suppress(Exception):
            version = importlib.metadata.version("cyipopt")
    return True, str(lib_path) if lib_path else None, str(version) if version else None, None


def ipopt_backend_info() -> dict[str, Any]:
    """Return structured diagnostics for IPOPT backend discovery.

    Never raises, even if ``OPENGAMS_IPOPT_LIB`` points to a missing or invalid
    library. Keys:

    - ``available``: ``bool``
    - ``backend``: ``"bundled" | "system_capi" | "cyipopt" | None``
    - ``library_path``: ``str | None``
    - ``version``: ``str | None``
    - ``reason``: ``str | None``
    """
    has_numpy = _has_module("numpy")

    env_lib = os.environ.get("OPENGAMS_IPOPT_LIB", "").strip()
    if env_lib:
        try:
            bound = _load_cdll(env_lib, backend="system_capi")
        except (OSError, IpoptLibraryError) as exc:
            return {
                "available": False,
                "backend": None,
                "library_path": env_lib,
                "version": None,
                "reason": f"OPENGAMS_IPOPT_LIB={env_lib!r} could not be loaded: {exc}",
            }
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": bound.library_path,
                "version": bound.version,
                "reason": "numpy is not installed (required by OpenGAMS IPOPT backend)",
            }
        return {
            "available": True,
            "backend": bound.backend,
            "library_path": bound.library_path,
            "version": bound.version,
            "reason": None,
        }

    notes: list[str] = []

    bundled, bundled_err = _try_load_bundled()
    if bundled is not None:
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": bundled.library_path,
                "version": bundled.version,
                "reason": "numpy is not installed (required by OpenGAMS IPOPT backend)",
            }
        return {
            "available": True,
            "backend": "bundled",
            "library_path": bundled.library_path,
            "version": bundled.version,
            "reason": None,
        }
    if bundled_err:
        notes.append(bundled_err)

    system, _ = _try_load_system()
    if system is not None:
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": system.library_path,
                "version": system.version,
                "reason": "numpy is not installed (required by OpenGAMS IPOPT backend)",
            }
        return {
            "available": True,
            "backend": "system_capi",
            "library_path": system.library_path,
            "version": system.version,
            "reason": None,
        }

    cy_ok, cy_path, cy_ver, cy_err = _cyipopt_info()
    if cy_ok:
        if not has_numpy:
            return {
                "available": False,
                "backend": None,
                "library_path": cy_path,
                "version": cy_ver,
                "reason": "numpy is not installed (required by OpenGAMS IPOPT backend)",
            }
        return {
            "available": True,
            "backend": "cyipopt",
            "library_path": cy_path,
            "version": cy_ver,
            "reason": None,
        }
    if cy_err:
        notes.append(cy_err)

    if not has_numpy:
        notes.insert(0, "numpy is not installed")
    if not notes or notes == ["numpy is not installed"]:
        notes.append(
            "No IPOPT backend found (checked opengams-ipopt bundled library, system libipopt, and cyipopt)"
        )
    detail = "; ".join(notes)
    return {
        "available": False,
        "backend": None,
        "library_path": None,
        "version": None,
        "reason": detail,
    }


# ---------------------------------------------------------------------------
# IpoptCProblem wrapper around IpStdCInterface
# ---------------------------------------------------------------------------


def _double_ptr(arr: Any) -> Any:
    """Return a non-NULL ctypes double* pointer for a contiguous float64 numpy array."""
    if arr.size == 0:
        return ctypes.cast(_EMPTY_DOUBLE, ctypes.POINTER(Number))
    return arr.ctypes.data_as(ctypes.POINTER(Number))


def _as_readonly_array(ptr: Any, length: int, np: Any) -> Any:
    if length == 0 or not ptr:
        arr = np.empty(0, dtype=np.float64)
        arr.flags.writeable = False
        return arr
    arr = np.ctypeslib.as_array(ptr, shape=(length,))
    arr.flags.writeable = False
    return arr


# What to call with an exception for a thread that runs IPOPT
_recorders: dict[int, Callable[[BaseException], Any]] = {}
_RECORDERS_LOCK = threading.Lock()


def interrupt_thread(ident: int) -> None:
    """Raise KeyboardInterrupt in another thread, or let it stop IPOPT and raise it then."""
    with _RECORDERS_LOCK:
        if ident in _recorders:
            _recorders[ident](KeyboardInterrupt())
        else:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), ctypes.py_object(KeyboardInterrupt))


class InterruptibleLock:
    """A lock for solves. Ctrl-C ends the wait for it, also on Windows, and does not leave it locked."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def __enter__(self) -> None:
        nested = self._lock._is_owned()  # type: ignore[attr-defined]
        try:
            while not self._lock.acquire(timeout=0.2):
                pass
        except BaseException:  # Python 3.14 can raise it when the lock has just been acquired
            if self._lock._is_owned() and not nested:  # type: ignore[attr-defined]
                self._lock.release()
            raise

    def __exit__(self, *_: object) -> None:
        self._lock.release()


@contextmanager
def exceptions_recorded(record: Callable[[BaseException], Any]) -> Iterator[None]:
    """Give ``record`` what would be raised in this thread from outside, such as KeyboardInterrupt.

    Python can run a signal handler as soon as it enters a function. If that function is a callback, ctypes drops
    the exception before the callback can catch it, and IPOPT goes on with values that were never set.
    """
    ident = threading.get_ident()
    handlers: dict[signal.Signals, tuple[Any, Any]] = {}

    def stop() -> None:
        record(SystemExit())  # ends a thread silently: a traceback on stderr can abort Python while it ends

    def recording(handler: Any) -> Any:
        def handle(number: int, frame: Any) -> None:
            try:
                handler(number, frame)
            except BaseException as exc:
                record(exc)

        return handle

    try:
        with _RECORDERS_LOCK:
            _recorders[ident] = record
        running.add(stop)
        if threading.current_thread() is threading.main_thread():  # signal handlers run in no other
            # Ctrl-C first, so that it is given back last and cannot leave another handler replaced
            for number in (signal.SIGINT, *(signal.valid_signals() - {signal.SIGINT})):
                handler = signal.getsignal(number)
                if callable(handler):
                    handlers[number] = handler, recording(handler)
                    signal.signal(number, handlers[number][1])
        yield
    finally:
        with _RECORDERS_LOCK:  # nothing is recorded after this, when nobody would raise it
            _recorders.pop(ident, None)
        running.discard(stop)
        for number, (handler, replacement) in reversed(handlers.items()):
            if signal.getsignal(number) is replacement:  # else the handler has set another one
                signal.signal(number, handler)


class IpoptCProblem:
    """Drop-in ctypes wrapper around IPOPT's ``IpStdCInterface`` C API.

    Mirrors ``cyipopt.Problem``'s callback protocol and return structure while
    retaining strong references to all ``CFUNCTYPE`` callbacks until after
    ``FreeIpoptProblem`` completes.
    """

    def __init__(
        self,
        n: int,
        m: int,
        problem_obj: Any,
        lb: Any = None,
        ub: Any = None,
        cl: Any = None,
        cu: Any = None,
        *,
        lib: Optional[BoundIpoptLibrary] = None,
    ) -> None:
        import numpy as np

        if n < 0 or m < 0:
            raise ValueError(f"Problem dimensions must be non-negative (got n={n}, m={m})")

        self._np = np
        self._index_dtype = np.dtype(Index)
        self.n = int(n)
        self.m = int(m)
        self._problem_obj = problem_obj
        self._lib: Optional[BoundIpoptLibrary] = lib if lib is not None else load_ipopt_library(required=True)
        self._handle: Any = None
        self._last_callback_error: Optional[BaseException] = None

        # Retain contiguous bound arrays for the lifetime of the C problem
        self._x_l = self._normalize_bounds(lb, self.n, -1e20, "lb")
        self._x_u = self._normalize_bounds(ub, self.n, 1e20, "ub")
        self._g_l = self._normalize_bounds(cl, self.m, -1e20, "cl")
        self._g_u = self._normalize_bounds(cu, self.m, 1e20, "cu")

        # 0-based sparse Jacobian structure
        if self.m > 0 and hasattr(problem_obj, "jacobianstructure"):
            j_rows, j_cols = problem_obj.jacobianstructure()
            self._jac_rows, self._jac_cols = self._normalize_indices(j_rows, j_cols, self.m, self.n, "Jacobian")
        else:
            self._jac_rows = np.empty(0, dtype=self._index_dtype)
            self._jac_cols = np.empty(0, dtype=self._index_dtype)
        self._nele_jac = int(len(self._jac_rows))

        # 0-based lower-triangle symmetric Hessian structure (iRow >= jCol)
        self._has_hessian = hasattr(problem_obj, "hessian") and hasattr(problem_obj, "hessianstructure")
        if self._has_hessian:
            h_rows, h_cols = problem_obj.hessianstructure()
            raw_r, raw_c = self._normalize_indices(h_rows, h_cols, self.n, self.n, "Hessian")
            # Enforce lower-triangle symmetry (iRow >= jCol) required by IPOPT
            self._hess_rows = np.ascontiguousarray(np.maximum(raw_r, raw_c), dtype=self._index_dtype)
            self._hess_cols = np.ascontiguousarray(np.minimum(raw_r, raw_c), dtype=self._index_dtype)
        else:
            self._hess_rows = np.empty(0, dtype=self._index_dtype)
            self._hess_cols = np.empty(0, dtype=self._index_dtype)
        self._nele_hess = int(len(self._hess_rows))

        # Build and retain strong references to every ctypes callback before C registration
        self._cb_f: Any = Eval_F_CB(self._eval_f)
        self._cb_g: Any = Eval_G_CB(self._eval_g)
        self._cb_grad_f: Any = Eval_Grad_F_CB(self._eval_grad_f)
        self._cb_jac_g: Any = Eval_Jac_G_CB(self._eval_jac_g)
        self._cb_h: Any = Eval_H_CB(self._eval_h)
        self._cb_intermediate: Any = None

        assert self._lib is not None
        handle = self._lib.CreateIpoptProblem(
            self.n,
            _double_ptr(self._x_l),
            _double_ptr(self._x_u),
            self.m,
            _double_ptr(self._g_l),
            _double_ptr(self._g_u),
            self._nele_jac,
            self._nele_hess,
            0,  # C-style 0-based indexing
            self._cb_f,
            self._cb_g,
            self._cb_grad_f,
            self._cb_jac_g,
            self._cb_h,
        )
        if not handle:
            self._release_callbacks()
            raise IpoptLibraryError("CreateIpoptProblem returned NULL")
        self._handle = handle

        intermediate_fn = getattr(problem_obj, "intermediate", None)
        if callable(intermediate_fn):
            self._cb_intermediate = Intermediate_CB(self._intermediate)
            ok = self._lib.SetIntermediateCallback(self._handle, self._cb_intermediate)
            if not bool(ok):
                self.close()
                raise IpoptLibraryError("SetIntermediateCallback returned FALSE")

    def _normalize_bounds(self, values: Any, length: int, default: float, name: str) -> Any:
        np = self._np
        if values is None:
            return np.full(length, default, dtype=np.float64)
        arr = np.ascontiguousarray(values, dtype=np.float64)
        if arr.ndim != 1 or len(arr) != length:
            raise ValueError(f"{name} must be a 1-D array of length {length} (got shape {arr.shape})")
        return arr

    def _normalize_indices(self, rows: Any, cols: Any, n_rows: int, n_cols: int, label: str) -> tuple[Any, Any]:
        np = self._np
        r = np.ascontiguousarray(rows, dtype=self._index_dtype).reshape(-1)
        c = np.ascontiguousarray(cols, dtype=self._index_dtype).reshape(-1)
        if len(r) != len(c):
            raise ValueError(f"{label} row/col index arrays must have equal length ({len(r)} != {len(c)})")
        if len(r) > 0:
            if int(r.min()) < 0 or int(r.max()) >= n_rows or int(c.min()) < 0 or int(c.max()) >= n_cols:
                raise ValueError(
                    f"{label} indices out of 0-based bounds for shape ({n_rows}, {n_cols})"
                )
        return r, c

    # ------------------------------------------------------------------
    # C-API callback trampolines (never allow Python exceptions across FFI)
    # ------------------------------------------------------------------

    # Once an exception is recorded, no callback evaluates anything any more, so that IPOPT stops at once.

    def _record_error(self, exc: BaseException) -> bool:
        if self._last_callback_error is None:
            self._last_callback_error = exc
        return FALSE

    def _eval_f(self, n: int, x_ptr: Any, new_x: bool, obj_ptr: Any, user_data: Any) -> bool:
        try:
            if self._last_callback_error is not None:
                return FALSE
            if not obj_ptr:
                return FALSE
            x = _as_readonly_array(x_ptr, n, self._np)
            obj_ptr[0] = float(self._problem_obj.objective(x))
            return TRUE
        except BaseException as exc:
            return self._record_error(exc)

    def _eval_grad_f(self, n: int, x_ptr: Any, new_x: bool, grad_ptr: Any, user_data: Any) -> bool:
        try:
            if self._last_callback_error is not None:
                return FALSE
            if n == 0:
                return TRUE
            if not grad_ptr:
                return FALSE
            np = self._np
            x = _as_readonly_array(x_ptr, n, np)
            grad = np.asarray(self._problem_obj.gradient(x), dtype=np.float64).reshape(-1)
            if len(grad) != n:
                raise ValueError(f"gradient() returned {len(grad)} entries, expected {n}")
            out = np.ctypeslib.as_array(grad_ptr, shape=(n,))
            out[:] = grad
            return TRUE
        except BaseException as exc:
            return self._record_error(exc)

    def _eval_g(self, n: int, x_ptr: Any, new_x: bool, m: int, g_ptr: Any, user_data: Any) -> bool:
        try:
            if m == 0:
                return TRUE
            if not g_ptr:
                return FALSE
            np = self._np
            out = np.ctypeslib.as_array(g_ptr, shape=(m,))
            # Failure is NaN, not FALSE: with check_derivatives_for_naninf, IPOPT then reads values that it never stored
            out[:] = np.nan
            if self._last_callback_error is not None:
                return TRUE
            x = _as_readonly_array(x_ptr, n, np)
            vals = np.asarray(self._problem_obj.constraints(x), dtype=np.float64).reshape(-1)
            if len(vals) != m:
                raise ValueError(f"constraints() returned {len(vals)} entries, expected {m}")
            out[:] = vals
        except BaseException as exc:
            self._record_error(exc)
        return TRUE

    def _eval_jac_g(
        self,
        n: int,
        x_ptr: Any,
        new_x: bool,
        m: int,
        nele_jac: int,
        irow_ptr: Any,
        jcol_ptr: Any,
        values_ptr: Any,
        user_data: Any,
    ) -> bool:
        try:
            if self._last_callback_error is not None:
                return FALSE
            if nele_jac == 0:
                return TRUE
            np = self._np
            if not values_ptr:
                if not irow_ptr or not jcol_ptr or nele_jac != self._nele_jac:
                    return FALSE
                irow_out = np.ctypeslib.as_array(irow_ptr, shape=(nele_jac,))
                jcol_out = np.ctypeslib.as_array(jcol_ptr, shape=(nele_jac,))
                irow_out[:] = self._jac_rows
                jcol_out[:] = self._jac_cols
                return TRUE
            x = _as_readonly_array(x_ptr, n, np)
            vals = np.asarray(self._problem_obj.jacobian(x), dtype=np.float64).reshape(-1)
            if len(vals) != nele_jac:
                raise ValueError(f"jacobian() returned {len(vals)} entries, expected {nele_jac}")
            out = np.ctypeslib.as_array(values_ptr, shape=(nele_jac,))
            out[:] = vals
            return TRUE
        except BaseException as exc:
            return self._record_error(exc)

    def _eval_h(
        self,
        n: int,
        x_ptr: Any,
        new_x: bool,
        obj_factor: float,
        m: int,
        lam_ptr: Any,
        new_lam: bool,
        nele_hess: int,
        irow_ptr: Any,
        jcol_ptr: Any,
        values_ptr: Any,
        user_data: Any,
    ) -> bool:
        try:
            if self._last_callback_error is not None:
                return FALSE
            if not self._has_hessian:
                return FALSE
            if nele_hess == 0:
                return TRUE
            np = self._np
            if not values_ptr:
                if not irow_ptr or not jcol_ptr or nele_hess != self._nele_hess:
                    return FALSE
                irow_out = np.ctypeslib.as_array(irow_ptr, shape=(nele_hess,))
                jcol_out = np.ctypeslib.as_array(jcol_ptr, shape=(nele_hess,))
                irow_out[:] = self._hess_rows
                jcol_out[:] = self._hess_cols
                return TRUE
            x = _as_readonly_array(x_ptr, n, np)
            lam = _as_readonly_array(lam_ptr, m, np)
            vals = np.asarray(self._problem_obj.hessian(x, lam, float(obj_factor)), dtype=np.float64).reshape(-1)
            if len(vals) != nele_hess:
                raise ValueError(f"hessian() returned {len(vals)} entries, expected {nele_hess}")
            out = np.ctypeslib.as_array(values_ptr, shape=(nele_hess,))
            out[:] = vals
            return TRUE
        except BaseException as exc:
            return self._record_error(exc)

    def _intermediate(
        self,
        alg_mod: int,
        iter_count: int,
        obj_value: float,
        inf_pr: float,
        inf_du: float,
        mu: float,
        d_norm: float,
        regularization_size: float,
        alpha_du: float,
        alpha_pr: float,
        ls_trials: int,
        user_data: Any,
    ) -> bool:
        try:
            if self._last_callback_error is not None:
                return FALSE
            res = self._problem_obj.intermediate(
                int(alg_mod),
                int(iter_count),
                float(obj_value),
                float(inf_pr),
                float(inf_du),
                float(mu),
                float(d_norm),
                float(regularization_size),
                float(alpha_du),
                float(alpha_pr),
                int(ls_trials),
            )
            return TRUE if (res is None or bool(res)) else FALSE
        except BaseException as exc:
            return self._record_error(exc)

    # ------------------------------------------------------------------
    # Public problem lifecycle API (cyipopt-compatible)
    # ------------------------------------------------------------------

    def _ensure_open(self) -> None:
        if self._handle is None or self._lib is None:
            raise IpoptLibraryError("IPOPT problem handle is closed")

    def add_option(self, keyword: str | bytes, val: Any) -> None:
        """Set a typed IPOPT option via AddIpoptStrOption / IntOption / NumOption."""
        self._ensure_open()
        assert self._lib is not None
        np = self._np

        key_bytes = keyword.encode("utf-8") if isinstance(keyword, str) else bytes(keyword)
        if isinstance(val, (str, bytes)):
            val_bytes = val.encode("utf-8") if isinstance(val, str) else bytes(val)
            ok = self._lib.AddIpoptStrOption(self._handle, key_bytes, val_bytes)
        elif isinstance(val, bool):
            raise TypeError(
                f"IPOPT option {keyword!r} does not accept bool; pass 'yes'/'no' or an int"
            )
        elif isinstance(val, (int, np.integer)):
            ok = self._lib.AddIpoptIntOption(self._handle, key_bytes, int(val))
        elif isinstance(val, (float, np.floating)):
            ok = self._lib.AddIpoptNumOption(self._handle, key_bytes, float(val))
        else:
            raise TypeError(
                f"Unsupported IPOPT option value type for {keyword!r}: {type(val).__name__}"
            )
        if not bool(ok):
            raise IpoptOptionError(f"IPOPT rejected option {keyword!r}={val!r}")

    def solve(self, x0: Any) -> tuple[Any, dict[str, Any]]:
        """Run ``IpoptSolve`` from starting point ``x0`` and return ``(x, info)``."""
        self._ensure_open()
        assert self._lib is not None
        np = self._np

        x = np.array(x0, dtype=np.float64, copy=True)
        if x.ndim != 1 or len(x) != self.n:
            raise ValueError(f"x0 must be a 1-D array of length {self.n} (got shape {x.shape})")
        x = np.ascontiguousarray(x, dtype=np.float64)

        g = np.zeros(self.m, dtype=np.float64)
        obj_val = Number(0.0)
        mult_g = np.zeros(self.m, dtype=np.float64)
        mult_x_l = np.zeros(self.n, dtype=np.float64)
        mult_x_u = np.zeros(self.n, dtype=np.float64)

        self._last_callback_error = None
        with exceptions_recorded(self._record_error):
            status = int(
                self._lib.IpoptSolve(
                    self._handle,
                    _double_ptr(x),
                    _double_ptr(g),
                    ctypes.byref(obj_val),
                    _double_ptr(mult_g),
                    _double_ptr(mult_x_l),
                    _double_ptr(mult_x_u),
                    None,
                )
            )
        cb_err = self._last_callback_error
        if cb_err is not None:
            raise cb_err
        status_msg = STATUS_MESSAGES.get(status, f"Unknown IPOPT return status ({status})")
        info: dict[str, Any] = {
            "x": x,
            "g": g,
            "obj_val": float(obj_val.value),
            "mult_g": mult_g,
            "mult_x_L": mult_x_l,
            "mult_x_U": mult_x_u,
            "status": status,
            "status_msg": status_msg,
        }
        return x, info

    def _release_callbacks(self) -> None:
        self._cb_f = None
        self._cb_g = None
        self._cb_grad_f = None
        self._cb_jac_g = None
        self._cb_h = None
        self._cb_intermediate = None

    def close(self) -> None:
        """Free the native IpoptProblem handle (idempotent)."""
        handle = self._handle
        if handle is not None:
            self._handle = None
            lib = self._lib
            if lib is not None:
                lib.FreeIpoptProblem(handle)
        self._release_callbacks()

    def __enter__(self) -> IpoptCProblem:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()
