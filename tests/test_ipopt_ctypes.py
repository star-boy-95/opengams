"""Tests for the ctypes IPOPT C-API loader, IPOPTSolver integration, and doctor wiring."""

from __future__ import annotations

import ctypes
import gc
import importlib
import json
import math
import os
import signal
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from unittest import mock

from opengams.doctor import run_doctor
from opengams.ir import (
    ModelStatus,
    OptimizationProblem,
    SolveStatus,
)
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers import _ipopt_capi as capi
from opengams.solvers._ipopt_capi import (
    Index,
    InterruptibleLock,
    IpoptCProblem,
    IpoptLibraryError,
    IpoptOptionError,
    Number,
    _bind_symbols,
    _candidate_system_libraries,
    clear_library_cache,
    interrupt_thread,
    ipopt_backend_info,
    load_ipopt_library,
)
from opengams.solvers.ipopt import IPOPTSolver, _one_thread

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

_REPO_ROOT = Path(__file__).resolve().parent.parent
_OPENGAMS_IPOPT_PKG_DIR = _REPO_ROOT / "packages" / "opengams-ipopt"


# ---------------------------------------------------------------------------
# Fake IpStdCInterface shared library driving real ctypes CFUNCTYPE callbacks
# ---------------------------------------------------------------------------


class FakeIpoptProblemState:
    def __init__(
        self,
        handle_id: int,
        n: int,
        x_l: list[float],
        x_u: list[float],
        m: int,
        g_l: list[float],
        g_u: list[float],
        nele_jac: int,
        nele_hess: int,
        index_style: int,
        eval_f: Any,
        eval_g: Any,
        eval_grad_f: Any,
        eval_jac_g: Any,
        eval_h: Any,
    ) -> None:
        self.handle_id = handle_id
        self.n = n
        self.x_l = x_l
        self.x_u = x_u
        self.m = m
        self.g_l = g_l
        self.g_u = g_u
        self.nele_jac = nele_jac
        self.nele_hess = nele_hess
        self.index_style = index_style
        self.eval_f = eval_f
        self.eval_g = eval_g
        self.eval_grad_f = eval_grad_f
        self.eval_jac_g = eval_jac_g
        self.eval_h = eval_h
        self.intermediate_cb: Any = None
        self.str_options: dict[str, str] = {}
        self.int_options: dict[str, int] = {}
        self.num_options: dict[str, float] = {}
        self.freed = False


class FakeIpoptCDLL:
    """In-memory fake of libipopt's IpStdCInterface C API.

    Invokes the actual ``ctypes.CFUNCTYPE`` callbacks with real ctypes arrays
    and pointers so ABI marshaling, 0-based indexing, lower-triangle Hessian
    symmetry, NULL structure queries, and callback GC lifetime are exercised.
    """

    def __init__(
        self,
        *,
        name: str = "/fake/lib/libipopt.so.3.14.17",
        solve_hook: Optional[Callable[[FakeIpoptProblemState, list[float]], dict[str, Any]]] = None,
        reject_options: Optional[set[str]] = None,
        return_null_handle: bool = False,
        fail_set_intermediate: bool = False,
    ) -> None:
        self._name = name
        self.solve_hook = solve_hook
        self.reject_options = set(reject_options or ())
        self.return_null_handle = return_null_handle
        self.fail_set_intermediate = fail_set_intermediate
        self._next_handle = 100
        self.problems: dict[int, FakeIpoptProblemState] = {}
        self.created_handles: list[int] = []
        self.freed_handles: list[int] = []
        self.last_trace: dict[str, Any] = {}

    def CreateIpoptProblem(
        self,
        n: int,
        x_l: Any,
        x_u: Any,
        m: int,
        g_l: Any,
        g_u: Any,
        nele_jac: int,
        nele_hess: int,
        index_style: int,
        eval_f: Any,
        eval_g: Any,
        eval_grad_f: Any,
        eval_jac_g: Any,
        eval_h: Any,
    ) -> int:
        if self.return_null_handle:
            return 0
        hid = self._next_handle
        self._next_handle += 1
        state = FakeIpoptProblemState(
            handle_id=hid,
            n=int(n),
            x_l=[float(x_l[i]) for i in range(int(n))],
            x_u=[float(x_u[i]) for i in range(int(n))],
            m=int(m),
            g_l=[float(g_l[i]) for i in range(int(m))],
            g_u=[float(g_u[i]) for i in range(int(m))],
            nele_jac=int(nele_jac),
            nele_hess=int(nele_hess),
            index_style=int(index_style),
            eval_f=eval_f,
            eval_g=eval_g,
            eval_grad_f=eval_grad_f,
            eval_jac_g=eval_jac_g,
            eval_h=eval_h,
        )
        self.problems[hid] = state
        self.created_handles.append(hid)
        return hid

    def FreeIpoptProblem(self, handle: int) -> None:
        state = self.problems[int(handle)]
        if state.freed:
            raise AssertionError(f"Double free detected for handle {handle}")
        state.freed = True
        self.freed_handles.append(int(handle))

    def AddIpoptStrOption(self, handle: int, key: bytes, val: bytes) -> bool:
        k = key.decode("utf-8")
        if k in self.reject_options:
            return False
        self.problems[int(handle)].str_options[k] = val.decode("utf-8")
        return True

    def AddIpoptIntOption(self, handle: int, key: bytes, val: int) -> bool:
        k = key.decode("utf-8")
        if k in self.reject_options:
            return False
        self.problems[int(handle)].int_options[k] = int(val)
        return True

    def AddIpoptNumOption(self, handle: int, key: bytes, val: float) -> bool:
        k = key.decode("utf-8")
        if k in self.reject_options:
            return False
        self.problems[int(handle)].num_options[k] = float(val)
        return True

    def SetIntermediateCallback(self, handle: int, cb: Any) -> bool:
        if self.fail_set_intermediate:
            return False
        self.problems[int(handle)].intermediate_cb = cb
        return True

    def _invoke_all_callbacks(
        self,
        state: FakeIpoptProblemState,
        x_vals: list[float],
        lam_vals: list[float],
        obj_factor: float = 1.0,
    ) -> dict[str, Any]:
        """Exercise every registered CFUNCTYPE callback with real C buffers."""
        gc.collect()  # Verify callbacks are never garbage-collected before/during solve
        n, m = state.n, state.m
        x_buf = (Number * max(n, 1))(*([0.0] if n == 0 else x_vals))
        lam_buf = (Number * max(m, 1))(*([0.0] if m == 0 else lam_vals))

        obj_out = Number(0.0)
        ok_f = state.eval_f(n, x_buf, True, ctypes.byref(obj_out), None)

        grad_buf = (Number * max(n, 1))()
        ok_grad = state.eval_grad_f(n, x_buf, False, grad_buf, None)

        g_buf = (Number * max(m, 1))()
        ok_g = state.eval_g(n, x_buf, False, m, g_buf, None)

        # Jacobian structure query (values=NULL, x=NULL) then values query
        j_rows_buf = (Index * max(state.nele_jac, 1))()
        j_cols_buf = (Index * max(state.nele_jac, 1))()
        null_num = ctypes.POINTER(Number)()
        null_idx = ctypes.POINTER(Index)()
        ok_jac_s = state.eval_jac_g(n, null_num, False, m, state.nele_jac, j_rows_buf, j_cols_buf, null_num, None)
        j_vals_buf = (Number * max(state.nele_jac, 1))()
        ok_jac_v = state.eval_jac_g(n, x_buf, False, m, state.nele_jac, null_idx, null_idx, j_vals_buf, None)

        # Hessian structure query (values=NULL, x=NULL, lam=NULL) then values query
        h_rows_buf = (Index * max(state.nele_hess, 1))()
        h_cols_buf = (Index * max(state.nele_hess, 1))()
        ok_h_s = state.eval_h(
            n, null_num, False, Number(obj_factor), m, null_num, False, state.nele_hess, h_rows_buf, h_cols_buf, null_num, None
        )
        h_vals_buf = (Number * max(state.nele_hess, 1))()
        ok_h_v = state.eval_h(
            n, x_buf, False, Number(obj_factor), m, lam_buf, False, state.nele_hess, null_idx, null_idx, h_vals_buf, None
        )

        return {
            "ok_f": ok_f,
            "obj": float(obj_out.value),
            "ok_grad": ok_grad,
            "grad": [float(grad_buf[i]) for i in range(n)],
            "ok_g": ok_g,
            "g": [float(g_buf[i]) for i in range(m)],
            "ok_jac_s": ok_jac_s,
            "jac_rows": [int(j_rows_buf[i]) for i in range(state.nele_jac)],
            "jac_cols": [int(j_cols_buf[i]) for i in range(state.nele_jac)],
            "ok_jac_v": ok_jac_v,
            "jac_vals": [float(j_vals_buf[i]) for i in range(state.nele_jac)],
            "ok_h_s": ok_h_s,
            "hess_rows": [int(h_rows_buf[i]) for i in range(state.nele_hess)],
            "hess_cols": [int(h_cols_buf[i]) for i in range(state.nele_hess)],
            "ok_h_v": ok_h_v,
            "hess_vals": [float(h_vals_buf[i]) for i in range(state.nele_hess)],
        }

    def IpoptSolve(
        self,
        handle: int,
        x_ptr: Any,
        g_ptr: Any,
        obj_ptr: Any,
        mult_g_ptr: Any,
        mult_x_l_ptr: Any,
        mult_x_u_ptr: Any,
        user_data: Any,
    ) -> int:
        state = self.problems[int(handle)]
        assert not state.freed
        x0 = [float(x_ptr[i]) for i in range(state.n)]

        if self.solve_hook is not None:
            outcome = self.solve_hook(state, x0)
        else:
            outcome = {"x": x0, "status": 0, "iterations": 1, "regularization": 0.0}

        if outcome.get("raise"):
            raise outcome["raise"]

        x_sol = list(outcome.get("x", x0))
        lam_sol = list(outcome.get("mult_g", [0.0] * state.m))
        obj_factor = float(outcome.get("obj_factor", 1.0))

        trace = self._invoke_all_callbacks(state, x_sol, lam_sol, obj_factor=obj_factor)

        # Invoke intermediate callback(s) if registered
        status = int(outcome.get("status", 0))
        if state.intermediate_cb is not None and not outcome.get("skip_intermediate"):
            iters = outcome.get("intermediate_steps")
            if iters is None:
                iters = [(int(outcome.get("iterations", 1)), float(outcome.get("regularization", 0.0)))]
            inter_returns = []
            for it_count, reg in iters:
                cont = int(
                    state.intermediate_cb(
                        0, it_count, trace["obj"], 0.0, 0.0, 1e-8, 0.0, reg, 1.0, 1.0, 1, None
                    )
                )
                inter_returns.append(cont)
                if cont == 0:
                    status = 5  # User_Requested_Stop
                    break
            trace["intermediate_returns"] = inter_returns

        self.last_trace = trace

        for i in range(state.n):
            x_ptr[i] = float(x_sol[i])
        g_out = outcome.get("g", trace["g"])
        for i in range(state.m):
            g_ptr[i] = float(g_out[i])
        obj_ptr._obj.value = float(outcome.get("obj_val", trace["obj"]))
        for i in range(state.m):
            mult_g_ptr[i] = float(lam_sol[i])
        mult_x_l = outcome.get("mult_x_L", [0.0] * state.n)
        mult_x_u = outcome.get("mult_x_U", [0.0] * state.n)
        for i in range(state.n):
            mult_x_l_ptr[i] = float(mult_x_l[i])
            mult_x_u_ptr[i] = float(mult_x_u[i])
        return status


def _bound_fake(fake: FakeIpoptCDLL, *, backend: str = "system_capi") -> Any:
    return _bind_symbols(fake, backend=backend, library_path=fake._name)


def _instantiate(source: str) -> OptimizationProblem:
    return GAMSRuntime(check_only=True).run_source(source).solves[-1].problem


def _make_fake_bundled_module(
    lib_path: Path,
    *,
    ipopt_version: str = "3.14.17",
    raise_not_found: bool = False,
    preload_log: Optional[list[str]] = None,
) -> types.ModuleType:
    mod = types.ModuleType("opengams_ipopt")
    mod.__version__ = "0.4.0"  # type: ignore[attr-defined]

    def library_path() -> Path:
        if raise_not_found:
            raise FileNotFoundError("not staged")
        return lib_path

    def preload_dependencies() -> None:
        if preload_log is not None:
            preload_log.append("preloaded")

    def info() -> dict[str, Any]:
        return {
            "package_version": "0.4.0",
            "ipopt_version": ipopt_version,
            "platform": "test",
            "library_path": None if raise_not_found else str(lib_path),
            "bundled_libs": [] if raise_not_found else [lib_path.name],
        }

    mod.library_path = library_path  # type: ignore[attr-defined]
    mod.preload_dependencies = preload_dependencies  # type: ignore[attr-defined]
    mod.info = info  # type: ignore[attr-defined]
    return mod


def _make_fake_cyipopt_module(solve_calls: Optional[list[Any]] = None) -> types.ModuleType:
    mod = types.ModuleType("cyipopt")
    mod.__file__ = "/fake/site-packages/cyipopt/__init__.py"
    mod.__version__ = "1.5.0"  # type: ignore[attr-defined]

    class FakeCyProblem:
        def __init__(self, n: int, m: int, problem_obj: Any, lb: Any, ub: Any, cl: Any, cu: Any) -> None:
            self.n = n
            self.m = m
            self.options: dict[str, Any] = {}
            self.closed = False

        def add_option(self, k: str, v: Any) -> None:
            self.options[k] = v

        def solve(self, x0: Any) -> tuple[Any, dict[str, Any]]:
            if solve_calls is not None:
                solve_calls.append(self.options.copy())
            x = np.array([0.0] * self.n, dtype=float)
            info = {
                "status": 0,
                "status_msg": b"Optimal Solution Found",
                "mult_g": np.zeros(self.m, dtype=float),
                "mult_x_L": np.zeros(self.n, dtype=float),
                "mult_x_U": np.zeros(self.n, dtype=float),
            }
            return x, info

        def close(self) -> None:
            self.closed = True

    mod.Problem = FakeCyProblem  # type: ignore[attr-defined]
    return mod


class _BaseIpoptTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_library_cache()
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        os.environ.pop("OPENGAMS_IPOPT_LIB", None)
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(clear_library_cache)

    def assertSeqAlmostEqual(
        self,
        actual: Sequence[float],
        expected: Sequence[float],
        *,
        abs_tol: float = 1e-6,
        rel_tol: float = 1e-6,
    ) -> None:
        self.assertEqual(len(actual), len(expected), f"Length mismatch: {actual!r} vs {expected!r}")
        for idx, (a, e) in enumerate(zip(actual, expected)):
            self.assertTrue(
                math.isclose(float(a), float(e), rel_tol=rel_tol, abs_tol=abs_tol),
                f"Index {idx}: {a!r} != {e!r} (rel_tol={rel_tol}, abs_tol={abs_tol})",
            )


# ---------------------------------------------------------------------------
# 1. Core C-API callback, indexing, symmetry, options, and memory-safety tests
# ---------------------------------------------------------------------------


@unittest.skipIf(np is None, "numpy not installed")
class TestIpoptCapiCore(_BaseIpoptTestCase):
    def test_all_callbacks_sparse_0based_and_lower_triangle_hessian(self) -> None:
        """Verify all 6 callbacks, 0-based indexing, obj_factor forwarding, and lower-triangle Hessian."""
        seen_intermediate: list[tuple[Any, ...]] = []
        seen_obj_factors: list[float] = []

        class QuadNLP:
            # f(x) = x0^2 + x0*x1 + 2*x1^2
            # g(x) = [x0 + x1]
            def objective(self, x: Any) -> float:
                return float(x[0] ** 2 + x[0] * x[1] + 2.0 * x[1] ** 2)

            def gradient(self, x: Any) -> Any:
                return np.array([2.0 * x[0] + x[1], x[0] + 4.0 * x[1]])

            def constraints(self, x: Any) -> Any:
                return np.array([x[0] + x[1]])

            def jacobianstructure(self) -> tuple[Any, Any]:
                return np.array([0, 0]), np.array([0, 1])

            def jacobian(self, x: Any) -> Any:
                return np.array([1.0, 1.0])

            def hessianstructure(self) -> tuple[Any, Any]:
                # Deliberately supply an upper-triangle entry (0, 1) to verify lower-triangle canonicalization
                return np.array([0, 0, 1]), np.array([0, 1, 1])

            def hessian(self, x: Any, lam: Any, obj_factor: float) -> Any:
                seen_obj_factors.append(obj_factor)
                return obj_factor * np.array([2.0, 1.0, 4.0]) + lam[0] * np.array([0.0, 0.0, 0.0])

            def intermediate(self, *args: Any) -> bool:
                seen_intermediate.append(args)
                return True

        fake = FakeIpoptCDLL(
            solve_hook=lambda st, x0: {
                "x": [1.0, 2.0],
                "mult_g": [0.5],
                "mult_x_L": [0.1, 0.0],
                "mult_x_U": [0.0, 0.2],
                "obj_factor": 2.5,
                "status": 0,
                "iterations": 7,
                "regularization": 0.0,
            }
        )
        bound = _bound_fake(fake)

        x0_orig = np.array([0.5, 0.5])
        with IpoptCProblem(
            n=2,
            m=1,
            problem_obj=QuadNLP(),
            lb=np.array([0.0, 0.0]),
            ub=np.array([10.0, 10.0]),
            cl=np.array([3.0]),
            cu=np.array([3.0]),
            lib=bound,
        ) as nlp:
            nlp.add_option("print_level", 0)
            nlp.add_option("tol", 1e-9)
            nlp.add_option("sb", "yes")
            x, info = nlp.solve(x0_orig)

        # x0 passed by caller must never be mutated in-place
        self.assertEqual(x0_orig.tolist(), [0.5, 0.5])

        self.assertEqual(len(fake.created_handles), 1)
        self.assertEqual(fake.freed_handles, fake.created_handles)  # FreeIpoptProblem called on exit
        state = fake.problems[fake.created_handles[0]]
        self.assertEqual(state.index_style, 0)  # C-style 0-based indexing
        self.assertEqual(state.int_options, {"print_level": 0})
        self.assertEqual(state.num_options, {"tol": 1e-9})
        self.assertEqual(state.str_options, {"sb": "yes"})

        trace = fake.last_trace
        self.assertIs(capi.Bool, ctypes.c_bool)
        self.assertIs(capi.Eval_F_CB._restype_, ctypes.c_bool)
        self.assertIs(trace["ok_f"], True)
        self.assertTrue(math.isclose(trace["obj"], 1.0 + 2.0 + 8.0))
        self.assertIs(trace["ok_grad"], True)
        self.assertSeqAlmostEqual(trace["grad"], [4.0, 9.0])
        self.assertIs(trace["ok_g"], True)
        self.assertSeqAlmostEqual(trace["g"], [3.0])
        self.assertIs(trace["ok_jac_s"], True)
        self.assertEqual(trace["jac_rows"], [0, 0])
        self.assertEqual(trace["jac_cols"], [0, 1])
        self.assertIs(trace["ok_jac_v"], True)
        self.assertSeqAlmostEqual(trace["jac_vals"], [1.0, 1.0])
        self.assertIs(trace["ok_h_s"], True)
        # Upper-triangle (0, 1) was canonicalized to lower-triangle (1, 0) so iRow >= jCol everywhere
        self.assertEqual(trace["hess_rows"], [0, 1, 1])
        self.assertEqual(trace["hess_cols"], [0, 0, 1])
        self.assertTrue(all(r >= c for r, c in zip(trace["hess_rows"], trace["hess_cols"])))
        self.assertIs(trace["ok_h_v"], True)
        self.assertEqual(seen_obj_factors, [2.5])
        self.assertSeqAlmostEqual(trace["hess_vals"], [5.0, 2.5, 10.0])

        self.assertEqual(len(seen_intermediate), 1)
        self.assertEqual(seen_intermediate[0][1], 7)  # iter_count
        self.assertEqual(info["status"], 0)
        self.assertIn("locally optimal", info["status_msg"].lower())
        self.assertSeqAlmostEqual(x.tolist(), [1.0, 2.0])
        self.assertSeqAlmostEqual(info["mult_g"].tolist(), [0.5])
        self.assertSeqAlmostEqual(info["mult_x_L"].tolist(), [0.1, 0.0])
        self.assertSeqAlmostEqual(info["mult_x_U"].tolist(), [0.0, 0.2])

    def test_options_typing_and_rejection(self) -> None:
        class MinimalNLP:
            def objective(self, x: Any) -> float:
                return float(x[0])

            def gradient(self, x: Any) -> Any:
                return np.array([1.0])

            def constraints(self, x: Any) -> Any:
                return np.empty(0)

        fake = FakeIpoptCDLL(reject_options={"bad_opt"})
        with IpoptCProblem(
            n=1, m=0, problem_obj=MinimalNLP(), lb=[0.0], ub=[1.0], cl=[], cu=[], lib=_bound_fake(fake)
        ) as nlp:
            nlp.add_option("max_iter", np.int64(250))
            nlp.add_option("tol", np.float64(1e-11))
            nlp.add_option("mu_strategy", "adaptive")
            nlp.add_option(b"sb", b"yes")

            with self.assertRaisesRegex(TypeError, "bool"):
                nlp.add_option("print_level", True)
            with self.assertRaisesRegex(TypeError, "Unsupported"):
                nlp.add_option("print_level", [1, 2])
            with self.assertRaises(IpoptOptionError):
                nlp.add_option("bad_opt", 1)

        state = fake.problems[fake.created_handles[0]]
        self.assertEqual(state.int_options, {"max_iter": 250})
        self.assertEqual(state.num_options, {"tol": 1e-11})
        self.assertEqual(state.str_options, {"mu_strategy": "adaptive", "sb": "yes"})

    def test_bound_only_problem_and_unconstrained_hessian(self) -> None:
        """m=0 must not dereference NULL pointers for constraints, Jacobian, or multipliers."""

        class UnconstrainedNLP:
            def objective(self, x: Any) -> float:
                return float((x[0] - 2.0) ** 2)

            def gradient(self, x: Any) -> Any:
                return np.array([2.0 * (x[0] - 2.0)])

            def constraints(self, x: Any) -> Any:
                return np.empty(0)

            def hessianstructure(self) -> tuple[Any, Any]:
                return np.array([0]), np.array([0])

            def hessian(self, x: Any, lam: Any, obj_factor: float) -> Any:
                assert len(lam) == 0
                return np.array([2.0 * obj_factor])

        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: {"x": [2.0], "status": 0})
        with IpoptCProblem(
            n=1, m=0, problem_obj=UnconstrainedNLP(), lb=[0.0], ub=[10.0], cl=[], cu=[], lib=_bound_fake(fake)
        ) as nlp:
            x, info = nlp.solve([0.0])

        self.assertEqual(fake.last_trace["ok_g"], 1)
        self.assertEqual(fake.last_trace["ok_jac_s"], 1)
        self.assertEqual(fake.last_trace["ok_jac_v"], 1)
        self.assertEqual(fake.last_trace["ok_h_s"], 1)
        self.assertEqual(fake.last_trace["ok_h_v"], 1)
        self.assertSeqAlmostEqual(fake.last_trace["hess_vals"], [2.0])
        self.assertSeqAlmostEqual(x.tolist(), [2.0])
        self.assertEqual(len(info["g"]), 0)
        self.assertEqual(len(info["mult_g"]), 0)

    def test_callback_exception_returns_false_and_reraises_on_failure(self) -> None:
        class ExplodingNLP:
            def objective(self, x: Any) -> float:
                raise ZeroDivisionError("boom")

            def gradient(self, x: Any) -> Any:
                return np.array([1.0, 2.0, 3.0])  # wrong length!

            def constraints(self, x: Any) -> Any:
                return np.array([0.0])

            def jacobianstructure(self) -> tuple[Any, Any]:
                return np.array([0]), np.array([0])

            def jacobian(self, x: Any) -> Any:
                raise RuntimeError("jac boom")

            def hessianstructure(self) -> tuple[Any, Any]:
                return np.array([0]), np.array([0])

            def hessian(self, x: Any, lam: Any, obj_factor: float) -> Any:
                return np.array([1.0, 2.0])  # wrong length!

        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: {"x": [1.0], "status": -13})
        with IpoptCProblem(
            n=1, m=1, problem_obj=ExplodingNLP(), lb=[0.0], ub=[1.0], cl=[0.0], cu=[0.0], lib=_bound_fake(fake)
        ) as nlp:
            with self.assertRaisesRegex(ZeroDivisionError, "boom"):
                nlp.solve([0.5])

        self.assertIs(fake.last_trace["ok_f"], False)
        self.assertIs(fake.last_trace["ok_grad"], False)
        self.assertIs(fake.last_trace["ok_jac_v"], False)
        self.assertIs(fake.last_trace["ok_h_v"], False)
        self.assertEqual(fake.freed_handles, fake.created_handles)

    def test_callback_exception_reraises_even_if_ipopt_converges(self) -> None:
        for success_status in (0, 6):
            with self.subTest(success_status=success_status):
                fake = FakeIpoptCDLL(solve_hook=lambda st, x0, status=success_status: {"x": [1.0], "status": status})
                with self.problem(fake, objective=mock.Mock(side_effect=ValueError("no value"))) as nlp:
                    with self.assertRaisesRegex(ValueError, "no value"):
                        nlp.solve([0.5])

    @staticmethod
    def problem(fake: FakeIpoptCDLL, **callbacks: Any) -> IpoptCProblem:
        functions = {
            "objective": lambda x: 0.0, "gradient": lambda x: np.array([1.0]), "constraints": lambda x: np.array([0.0]),
            "jacobianstructure": lambda: (np.array([0]), np.array([0])), "jacobian": lambda x: np.array([1.0]), **callbacks,
        }
        return IpoptCProblem(
            n=1, m=1, problem_obj=types.SimpleNamespace(**functions), lb=[0.0], ub=[2.0], cl=[0.0], cu=[0.0],
            lib=_bound_fake(fake),
        )

    def signals(self, handler: Any) -> tuple[Any, FakeIpoptCDLL]:
        """Solve with this handler of the caller and a signal between two callbacks. The handler has to be back afterwards."""
        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: signal.raise_signal(signal.SIGINT) or {"x": [1.0], "status": 0})
        before = signal.signal(signal.SIGINT, handler)
        try:
            with self.problem(fake) as nlp:
                return nlp.solve([0.5]), fake
        except BaseException as exc:
            return exc, fake
        finally:
            self.assertIs(signal.signal(signal.SIGINT, before), handler)

    def test_interrupt_outside_the_callbacks_stops_ipopt_first(self) -> None:
        class Mine(Exception):
            pass

        for handler, error in ((signal.default_int_handler, KeyboardInterrupt), (mock.Mock(side_effect=Mine), Mine)):
            result, fake = self.signals(handler)
            self.assertIsInstance(result, error)
            self.assertEqual([fake.last_trace[ok] for ok in ("ok_f", "ok_grad", "ok_jac_v")], [False] * 3)
            self.assertTrue(fake.last_trace["ok_g"])  # IPOPT crashes after FALSE
            self.assertTrue(math.isnan(fake.last_trace["g"][0]))

    def test_signal_handler_of_the_caller_that_goes_on(self) -> None:
        handler = mock.Mock()
        (x, info), _ = self.signals(handler)
        self.assertEqual((x.tolist(), info["status"], handler.call_count), ([1.0], 0, 1))

    def test_signal_handler_of_the_caller_that_sets_another(self) -> None:
        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: signal.raise_signal(signal.SIGINT) or {"x": [1.0], "status": 0})
        before = signal.signal(signal.SIGINT, lambda *_: signal.signal(signal.SIGINT, signal.SIG_IGN))
        self.addCleanup(signal.signal, signal.SIGINT, before)
        with self.problem(fake) as nlp:
            nlp.solve([0.5])
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    def test_interrupt_of_a_solve_in_another_thread(self) -> None:
        before = signal.getsignal(signal.SIGINT)
        found: list[Any] = []

        def hook(state: Any, x0: Any) -> dict[str, Any]:
            found.append(signal.getsignal(signal.SIGINT))
            interrupt_thread(threading.get_ident())
            return {"x": [1.0], "status": 0}

        def solve() -> None:
            try:
                with self.problem(FakeIpoptCDLL(solve_hook=hook)) as nlp:
                    nlp.solve([0.5])
            except KeyboardInterrupt as exc:
                found.append(exc)

        thread = threading.Thread(target=solve)
        thread.start()
        thread.join()
        self.assertIs(found[0], before)
        self.assertIsInstance(found[1], KeyboardInterrupt)

    def test_callback_keyboard_interrupt_always_reraises(self) -> None:
        class InterruptedNLP:
            def objective(self, x: Any) -> float:
                raise KeyboardInterrupt("user cancelled")

            def gradient(self, x: Any) -> Any:
                return np.array([1.0])

            def constraints(self, x: Any) -> Any:
                return np.empty(0)

        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: {"x": [1.0], "status": 0})
        with IpoptCProblem(
            n=1, m=0, problem_obj=InterruptedNLP(), lb=[0.0], ub=[2.0], cl=[], cu=[], lib=_bound_fake(fake)
        ) as nlp:
            with self.assertRaisesRegex(KeyboardInterrupt, "user cancelled"):
                nlp.solve([0.5])
        self.assertEqual(fake.freed_handles, fake.created_handles)

    def test_interrupt_while_waiting_for_the_lock(self) -> None:
        lock, raised = InterruptibleLock(), []

        def wait() -> None:
            try:
                with lock:
                    pass
            except KeyboardInterrupt:
                raised.append(True)

        for _ in range(10):
            thread = threading.Thread(target=wait)
            with lock:
                thread.start()
                time.sleep(0.01)
                interrupt_thread(thread.ident)
            thread.join()
            self.assertTrue(lock._lock.acquire(timeout=5), "the lock was never released")
            lock._lock.release()
        self.assertEqual(len(raised), 10)

    def test_compiled_nlsystem_int64_indices_marshal_to_c_int_0based_lower_triangle(self) -> None:
        """Real CompiledNLSystem (int64 sparse indices) marshals cleanly into 32-bit c_int buffers."""
        fake = FakeIpoptCDLL(
            solve_hook=lambda st, x0: {
                "x": [2.0, 2.0, 1.0],
                "mult_g": [-1.0, 2.0],
                "mult_x_L": [0.0, 0.0, 0.0],
                "mult_x_U": [0.0, 0.0, 0.0],
                "status": 0,
                "iterations": 6,
                "regularization": 0.0,
            }
        )
        with mock.patch("opengams.solvers.ipopt.load_ipopt_library", lambda required=True: _bound_fake(fake)):
            prob = _instantiate(
                """
                Variables z, x, y;
                Equations obj, c1;
                obj.. z =e= sqr(x - 3) + sqr(y - 2) + x*y;
                c1.. x + y =l= 3;
                Model m /all/;
                Solve m using NLP min z;
                """
            )
            IPOPTSolver().solve(prob)
        trace = fake.last_trace
        self.assertEqual(trace["ok_jac_s"], 1)
        self.assertEqual(trace["ok_h_s"], 1)
        self.assertGreater(len(trace["jac_rows"]), 0)
        self.assertGreater(len(trace["hess_rows"]), 0)
        # Strictly 0-based and lower-triangle (iRow >= jCol)
        self.assertGreaterEqual(min(trace["jac_rows"]), 0)
        self.assertLess(max(trace["jac_rows"]), 2)
        self.assertGreaterEqual(min(trace["jac_cols"]), 0)
        self.assertLess(max(trace["jac_cols"]), 3)
        self.assertTrue(all(r >= c for r, c in zip(trace["hess_rows"], trace["hess_cols"])))
        self.assertEqual(fake.freed_handles, fake.created_handles)

    def test_free_ipopt_problem_called_on_error_and_idempotent_close(self) -> None:
        class SimpleNLP:
            def objective(self, x: Any) -> float:
                return 0.0

            def gradient(self, x: Any) -> Any:
                return np.array([0.0])

            def constraints(self, x: Any) -> Any:
                return np.empty(0)

        fake = FakeIpoptCDLL(solve_hook=lambda st, x0: {"raise": RuntimeError("native failure")})
        nlp = IpoptCProblem(n=1, m=0, problem_obj=SimpleNLP(), lb=[0.0], ub=[1.0], cl=[], cu=[], lib=_bound_fake(fake))
        with self.assertRaisesRegex(RuntimeError, "native failure"):
            try:
                nlp.solve([0.0])
            finally:
                nlp.close()
                nlp.close()  # idempotent: must not double-free

        self.assertEqual(fake.freed_handles, fake.created_handles)
        with self.assertRaisesRegex(IpoptLibraryError, "closed"):
            nlp.solve([0.0])

    def test_create_null_and_set_intermediate_failure_cleanup(self) -> None:
        class WithIntermediate:
            def objective(self, x: Any) -> float:
                return 0.0

            def gradient(self, x: Any) -> Any:
                return np.array([0.0])

            def constraints(self, x: Any) -> Any:
                return np.empty(0)

            def intermediate(self, *args: Any) -> bool:
                return True

        null_fake = FakeIpoptCDLL(return_null_handle=True)
        with self.assertRaisesRegex(IpoptLibraryError, "NULL"):
            IpoptCProblem(
                n=1, m=0, problem_obj=WithIntermediate(), lb=[0.0], ub=[1.0], cl=[], cu=[], lib=_bound_fake(null_fake)
            )
        self.assertEqual(null_fake.freed_handles, [])

        inter_fake = FakeIpoptCDLL(fail_set_intermediate=True)
        with self.assertRaisesRegex(IpoptLibraryError, "SetIntermediateCallback"):
            IpoptCProblem(
                n=1, m=0, problem_obj=WithIntermediate(), lb=[0.0], ub=[1.0], cl=[], cu=[], lib=_bound_fake(inter_fake)
            )
        # Handle was freed on SetIntermediateCallback failure
        self.assertEqual(inter_fake.freed_handles, inter_fake.created_handles)


# ---------------------------------------------------------------------------
# 2. IPOPTSolver integration: deadline stop, status mapping, leak retry, threading
# ---------------------------------------------------------------------------


class TestIpoptSolverIntegration(_BaseIpoptTestCase):
    @unittest.skipIf(np is None, "numpy not installed")
    def test_intermediate_deadline_stop_returns_resource_interrupt(self) -> None:
        """When reslim=0, intermediate callback returns 0 -> IPOPT status 5 -> RESOURCE_INTERRUPT."""
        fake = FakeIpoptCDLL(
            solve_hook=lambda st, x0: {
                "x": x0,
                "mult_g": [0.0] * st.m,
                "status": 0,
                "intermediate_steps": [(1, 0.0), (2, 0.0)],
            }
        )
        with (
            mock.patch.object(capi, "load_ipopt_library", lambda required=True: _bound_fake(fake)),
            mock.patch("opengams.solvers.ipopt.load_ipopt_library", lambda required=True: _bound_fake(fake)),
        ):
            prob = _instantiate(
                "Variables z, x; Equation e; e.. z =e= sqr(x - 1); Model m /all/; m.reslim = 0; Solve m using NLP min z;"
            )
            res = IPOPTSolver().solve(prob)
        self.assertEqual(fake.last_trace["intermediate_returns"], [0])
        self.assertEqual(res.solve_status, SolveStatus.RESOURCE_INTERRUPT)
        self.assertEqual(res.model_status, ModelStatus.ERROR_UNKNOWN)
        self.assertEqual(fake.freed_handles, fake.created_handles)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_error_status_mapping(self) -> None:
        cases = [
            (1, SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL),
            (2, SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE),
            (5, SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
            (-1, SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
            (-4, SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
            (-5, SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
            (-10, SolveStatus.CAPABILITY_PROBLEM, ModelStatus.NO_SOLUTION),
            (-13, SolveStatus.EVALUATION_ERROR, ModelStatus.ERROR_UNKNOWN),
            (-199, SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN),
        ]
        prob = _instantiate("Variables z, x; Equation e; e.. z =e= sqr(x); Model m /all/; Solve m using NLP min z;")
        for ipopt_status, expected_solve, expected_model in cases:
            with self.subTest(ipopt_status=ipopt_status):
                fake = FakeIpoptCDLL(
                    solve_hook=lambda st, x0, status=ipopt_status: {
                        "x": [0.0, 0.0],
                        "mult_g": [0.0],
                        "status": status,
                        "skip_intermediate": True,
                    }
                )
                with mock.patch("opengams.solvers.ipopt.load_ipopt_library", lambda required=True: _bound_fake(fake)):
                    res = IPOPTSolver().solve(prob)
                self.assertEqual(res.solve_status, expected_solve)
                self.assertEqual(res.model_status, expected_model)
                self.assertEqual(fake.freed_handles, fake.created_handles)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_cns_square_feasible_status_certified(self) -> None:
        fake = FakeIpoptCDLL(
            solve_hook=lambda st, x0: {
                "x": [1.0, 2.0],
                "mult_g": [0.0, 0.0],
                "status": 6,  # Feasible_Point_Found
                "iterations": 3,
                "regularization": 0.0,
            }
        )
        with mock.patch("opengams.solvers.ipopt.load_ipopt_library", lambda required=True: _bound_fake(fake)):
            prob = _instantiate(
                "Variables x, y; Equations e1, e2; e1.. sqr(x) + y =e= 3; e2.. x - y =e= -1; "
                "Model m /all/; Solve m using CNS;"
            )
            res = IPOPTSolver().solve(prob)
        self.assertEqual(res.solve_status, SolveStatus.NORMAL_COMPLETION)
        self.assertEqual(res.model_status, ModelStatus.SOLVED)
        self.assertSeqAlmostEqual(res.primal, [1.0, 2.0])

    @unittest.skipIf(np is None, "numpy not installed")
    def test_leak_retry_and_ipopt_options_override(self) -> None:
        """First solve leaks via bound_relax_factor=1e-10; strict retry enforces bound_relax_factor=0.0."""
        seen_relax: list[float] = []
        seen_tol: list[float] = []

        def hook(st: FakeIpoptProblemState, x0: list[float]) -> dict[str, Any]:
            relax = st.num_options["bound_relax_factor"]
            seen_relax.append(relax)
            seen_tol.append(st.num_options["tol"])
            if relax > 0.0:
                # Slightly violates x >= 0 by 1e-10, leaking 1e9 * 1e-10 = 0.1 into objective
                x = -1e-10
                return {
                    "x": [1e9 * x + x * x, x],
                    "mult_g": [-1.0],
                    "mult_x_L": [0.0, 1e9],
                    "mult_x_U": [0.0, 0.0],
                    "status": 0,
                    "iterations": 4,
                    "regularization": 0.0,
                }
            return {
                "x": [0.0, 0.0],
                "mult_g": [-1.0],
                "mult_x_L": [0.0, 1e9],
                "mult_x_U": [0.0, 0.0],
                "status": 0,
                "iterations": 5,
                "regularization": 0.0,
            }

        fake = FakeIpoptCDLL(solve_hook=hook)
        with mock.patch("opengams.solvers.ipopt.load_ipopt_library", lambda required=True: _bound_fake(fake)):
            prob = _instantiate(
                "Variables z, x; Equation e; e.. z =e= 1e9*x + sqr(x); x.lo = 0; Model m /all/; Solve m using NLP min z;"
            )
            # Also pass custom ipopt_options (including mixed-case BOUND_RELAX_FACTOR that must NOT defeat strict retry)
            prob.options["ipopt_options"] = {"tol": 1e-11, "BOUND_RELAX_FACTOR": 1e-10}
            res = IPOPTSolver().solve(prob)

        self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertIsNotNone(res.objective_value)
        self.assertAlmostEqual(float(res.objective_value), 0.0, delta=1e-9)
        self.assertSeqAlmostEqual(res.primal, [0.0, 0.0])
        self.assertEqual(seen_relax, [1e-10, 0.0])
        self.assertEqual(seen_tol, [1e-11, 1e-11])
        self.assertEqual(res.iterations, 9)
        self.assertEqual(fake.freed_handles, fake.created_handles)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_cyipopt_fallback_solve_when_capi_absent(self) -> None:
        solve_calls: list[Any] = []
        with (
            mock.patch.object(ctypes, "CDLL", mock.Mock(side_effect=OSError("no libipopt"))),
            mock.patch.dict(
                sys.modules,
                {"opengams_ipopt": None, "cyipopt": _make_fake_cyipopt_module(solve_calls=solve_calls)},
            ),
        ):
            self.assertEqual(ipopt_backend_info()["backend"], "cyipopt")
            prob = _instantiate("Variables z, x; Equation e; e.. z =e= sqr(x); Model m /all/; Solve m using NLP min z;")
            res = IPOPTSolver().solve(prob)
        self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertGreaterEqual(len(solve_calls), 1)

    def test_one_thread_sets_and_restores_openblas_env(self) -> None:
        all_vars = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")
        for var in all_vars:
            os.environ.pop(var, None)
        with _one_thread():
            for var in all_vars:
                self.assertEqual(os.environ.get(var), "1")
        for var in all_vars:
            self.assertNotIn(var, os.environ)

        # Explicit user settings are preserved
        os.environ["OMP_NUM_THREADS"] = "2"
        os.environ["OPENBLAS_NUM_THREADS"] = "4"
        with _one_thread():
            self.assertEqual(os.environ.get("OMP_NUM_THREADS"), "2")
            self.assertEqual(os.environ.get("OPENBLAS_NUM_THREADS"), "4")
        self.assertEqual(os.environ.get("OMP_NUM_THREADS"), "2")
        self.assertEqual(os.environ.get("OPENBLAS_NUM_THREADS"), "4")

    def test_one_thread_checks_bundled_opengams_ipopt_libs_dir(self) -> None:
        """On POSIX with RTLD_NOLOAD, _loaded_dll_handles also checks opengams_ipopt.libs_dir()."""
        if not hasattr(os, "RTLD_NOLOAD"):
            self.skipTest("RTLD_NOLOAD unavailable on this platform")
        from opengams.solvers import ipopt as ipopt_mod

        with tempfile.TemporaryDirectory() as td:
            libs_dir = Path(td)
            bundled_gomp = str(libs_dir / "libgomp.1.dylib")
            fake_mod = types.ModuleType("opengams_ipopt")
            fake_mod.libs_dir = lambda: libs_dir  # type: ignore[attr-defined]

            tried: list[str] = []
            fake_handle = mock.MagicMock(_handle=4242)

            def spy_cdll(name: str, mode: int = 0) -> Any:
                tried.append(name)
                if name == bundled_gomp:
                    return fake_handle
                raise OSError("not loaded")

            with (
                mock.patch.dict(sys.modules, {"opengams_ipopt": fake_mod}),
                mock.patch.object(ctypes, "CDLL", side_effect=spy_cdll),
            ):
                handles = ipopt_mod._loaded_dll_handles(("libgomp.1.dylib",), ())
            self.assertIn(bundled_gomp, tried)
            self.assertEqual(handles, [fake_handle])

    def test_cdll_load_sets_single_thread_env_during_dlopen(self) -> None:
        observed: dict[str, Optional[str]] = {}
        fake = FakeIpoptCDLL(name="/fake/libipopt.so.3")

        def spy_cdll(path: str, *args: Any, **kwargs: Any) -> Any:
            for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
                observed[var] = os.environ.get(var)
            return fake

        for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
            os.environ.pop(var, None)
        os.environ["OPENGAMS_IPOPT_LIB"] = "/fake/libipopt.so.3"
        with mock.patch.object(ctypes, "CDLL", spy_cdll):
            load_ipopt_library(required=True)

        self.assertEqual(
            observed,
            {
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "VECLIB_MAXIMUM_THREADS": "1",
            },
        )
        for var in observed:
            self.assertNotIn(var, os.environ)


# ---------------------------------------------------------------------------
# 3. Library discovery precedence, ipopt_backend_info(), and doctor integration
# ---------------------------------------------------------------------------


class TestIpoptDiscoveryAndDoctorIntegration(_BaseIpoptTestCase):
    def test_discovery_precedence_env_over_bundled_over_system_over_cyipopt(self) -> None:
        real_has_module = capi._has_module
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            env_path = tmp_path / "libipopt.so.3.14.16"
            bundled_path = tmp_path / "bundled" / "libipopt.3.dylib"
            preload_log: list[str] = []

            env_fake = FakeIpoptCDLL(name=str(env_path))
            bundled_fake = FakeIpoptCDLL(name=str(bundled_path))
            system_fake = FakeIpoptCDLL(name="libipopt.so.3")

            available_libs: dict[str, FakeIpoptCDLL] = {
                str(env_path): env_fake,
                str(bundled_path): bundled_fake,
                "libipopt.so.3": system_fake,
                "libipopt.3.dylib": system_fake,
                "ipopt-3.dll": system_fake,
            }

            def fake_cdll(path: str, *args: Any, **kwargs: Any) -> Any:
                if path in available_libs:
                    return available_libs[path]
                raise OSError(f"cannot open {path}")

            with (
                mock.patch.object(ctypes, "CDLL", fake_cdll),
                mock.patch.object(
                    capi,
                    "_has_module",
                    side_effect=lambda name: True if name == "numpy" else real_has_module(name),
                ),
                mock.patch.dict(
                    sys.modules,
                    {
                        "opengams_ipopt": _make_fake_bundled_module(
                            bundled_path, ipopt_version="3.14.17", preload_log=preload_log
                        ),
                        "cyipopt": _make_fake_cyipopt_module(),
                    },
                ),
            ):
                # (a) OPENGAMS_IPOPT_LIB wins over everything
                os.environ["OPENGAMS_IPOPT_LIB"] = str(env_path)
                info = ipopt_backend_info()
                self.assertEqual(
                    info,
                    {
                        "available": True,
                        "backend": "system_capi",
                        "library_path": str(env_path),
                        "version": "3.14.16",
                        "reason": None,
                    },
                )
                self.assertTrue(IPOPTSolver().is_available())

                # (b) Unset env -> bundled opengams_ipopt wins over system and cyipopt
                os.environ.pop("OPENGAMS_IPOPT_LIB", None)
                info = ipopt_backend_info()
                self.assertTrue(info["available"])
                self.assertEqual(info["backend"], "bundled")
                self.assertEqual(info["library_path"], str(bundled_path))
                self.assertEqual(info["version"], "3.14.17")
                self.assertIsNone(info["reason"])
                self.assertEqual(preload_log, ["preloaded"])

                # (c) Un-staged opengams_ipopt -> falls through to system libipopt
                sys.modules["opengams_ipopt"] = _make_fake_bundled_module(bundled_path, raise_not_found=True)
                info = ipopt_backend_info()
                self.assertTrue(info["available"])
                self.assertEqual(info["backend"], "system_capi")
                self.assertIsNone(info["reason"])

                # (d) No system libipopt -> automatic fallback to cyipopt
                available_libs.clear()
                clear_library_cache()
                info = ipopt_backend_info()
                self.assertTrue(info["available"])
                self.assertEqual(info["backend"], "cyipopt")
                self.assertEqual(info["version"], "1.5.0")
                self.assertIsNone(info["reason"])

    def test_invalid_env_var_raises_and_does_not_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            bundled_path = tmp_path / "libipopt.so.3"
            missing_path = str(tmp_path / "does_not_exist.so")
            os.environ["OPENGAMS_IPOPT_LIB"] = missing_path
            with mock.patch.dict(
                sys.modules,
                {
                    "opengams_ipopt": _make_fake_bundled_module(bundled_path),
                    "cyipopt": _make_fake_cyipopt_module(),
                },
            ):
                with self.assertRaisesRegex(IpoptLibraryError, "OPENGAMS_IPOPT_LIB"):
                    load_ipopt_library(required=False)

                info = ipopt_backend_info()
                self.assertFalse(info["available"])
                self.assertIsNone(info["backend"])
                self.assertEqual(info["library_path"], missing_path)
                self.assertIn("OPENGAMS_IPOPT_LIB", info["reason"] or "")
                self.assertFalse(IPOPTSolver().is_available())

    def test_missing_symbols_in_env_library_raises_clear_error(self) -> None:
        class IncompleteLib:
            _name = "/fake/incomplete.so"

            def CreateIpoptProblem(self, *args: Any) -> int:
                return 1

        os.environ["OPENGAMS_IPOPT_LIB"] = "/fake/incomplete.so"
        with mock.patch.object(ctypes, "CDLL", lambda path, *a, **kw: IncompleteLib()):
            with self.assertRaisesRegex(IpoptLibraryError, "missing required IPOPT C-API symbols"):
                load_ipopt_library(required=True)

            info = ipopt_backend_info()
            self.assertFalse(info["available"])
            self.assertIsNone(info["backend"])
            self.assertIn("missing required IPOPT C-API symbols", info["reason"] or "")

    def test_missing_numpy_makes_ipopt_unavailable(self) -> None:
        fake = FakeIpoptCDLL(name="/fake/libipopt.so.3")
        os.environ["OPENGAMS_IPOPT_LIB"] = "/fake/libipopt.so.3"
        with (
            mock.patch.object(ctypes, "CDLL", lambda path, *a, **kw: fake),
            mock.patch.object(capi, "_has_module", lambda name: False if name == "numpy" else True),
        ):
            info = ipopt_backend_info()
            self.assertFalse(info["available"])
            self.assertIsNone(info["backend"])
            self.assertIn("numpy", (info["reason"] or "").lower())
            self.assertFalse(IPOPTSolver().is_available())

    def test_nothing_installed_reports_unavailable(self) -> None:
        with (
            mock.patch.object(ctypes, "CDLL", mock.Mock(side_effect=OSError("missing"))),
            mock.patch.object(capi, "_has_module", lambda name: name == "numpy"),
        ):
            info = ipopt_backend_info()
            self.assertEqual(
                info,
                {
                    "available": False,
                    "backend": None,
                    "library_path": None,
                    "version": None,
                    "reason": (
                        "No IPOPT backend found (checked opengams-ipopt bundled library, system libipopt, and cyipopt)"
                    ),
                },
            )
            self.assertFalse(IPOPTSolver().is_available())

    def test_candidate_system_library_names_per_platform(self) -> None:
        self.assertEqual(_candidate_system_libraries("linux")[:2], ["libipopt.so.3", "libipopt.so"])
        self.assertEqual(_candidate_system_libraries("darwin")[:2], ["libipopt.3.dylib", "libipopt.dylib"])
        self.assertEqual(_candidate_system_libraries("win32")[:2], ["ipopt-3.dll", "ipopt.dll"])

    def test_doctor_integrates_with_ipopt_backend_info_and_real_opengams_ipopt(self) -> None:
        """Combined check: doctor -> ipopt_backend_info() -> real opengams_ipopt package."""
        real_has_module = capi._has_module
        pkg_str = str(_OPENGAMS_IPOPT_PKG_DIR)
        added_to_path = False
        if pkg_str not in sys.path:
            sys.path.insert(0, pkg_str)
            added_to_path = True
        try:
            sys.modules.pop("opengams_ipopt", None)
            sys.modules.pop("opengams_ipopt._version", None)
            opengams_ipopt = importlib.import_module("opengams_ipopt")

            with tempfile.TemporaryDirectory() as td:
                libs_dir = Path(td) / "_libs"
                libs_dir.mkdir()
                staged_lib = libs_dir / "libipopt.so.3"
                staged_lib.write_bytes(b"fake-ipopt-binary")
                (libs_dir / "_manifest.json").write_text(
                    json.dumps(
                        {
                            "library_filename": "libipopt.so.3",
                            "ipopt_version": "3.14.17",
                            "platform": "test_platform",
                            "preload_order": [],
                        }
                    ),
                    encoding="utf-8",
                )
                fake_cdll = FakeIpoptCDLL(name=str(staged_lib.resolve()))
                fake_openpyxl = types.ModuleType("openpyxl")
                fake_openpyxl.__version__ = "3.1.5"  # type: ignore[attr-defined]

                with (
                    mock.patch.object(opengams_ipopt, "libs_dir", return_value=libs_dir),
                    mock.patch.object(ctypes, "CDLL", return_value=fake_cdll),
                    mock.patch.object(
                        capi,
                        "_has_module",
                        side_effect=lambda name: True if name == "numpy" else real_has_module(name),
                    ),
                    mock.patch.dict(sys.modules, {"opengams_ipopt": opengams_ipopt, "openpyxl": fake_openpyxl}),
                ):
                    report = run_doctor(manage=True, target_dir=td, run_smoke=False, min_free_mb=0)
                    checks_by_name = {c.name: c for c in report.checks}
                    ipopt_chk = checks_by_name["ipopt"]
                    self.assertEqual(ipopt_chk.status, "ok")
                    self.assertIn("bundled", ipopt_chk.summary)
                    self.assertIn("3.14.17", ipopt_chk.summary)
                    self.assertIn(str(staged_lib.resolve()), ipopt_chk.detail)
                    self.assertTrue(report.ok)
                    self.assertTrue(report.ready_for_manage)

                    # Invalid OPENGAMS_IPOPT_LIB must override bundled and fail doctor --manage
                    os.environ["OPENGAMS_IPOPT_LIB"] = str(Path(td) / "missing_libipopt.so")
                    clear_library_cache()
                    with mock.patch.object(ctypes, "CDLL", side_effect=OSError("missing")):
                        bad_report = run_doctor(manage=True, target_dir=td, run_smoke=False, min_free_mb=0)
                    bad_ipopt = {c.name: c for c in bad_report.checks}["ipopt"]
                    self.assertEqual(bad_ipopt.status, "fail")
                    self.assertIn("OPENGAMS_IPOPT_LIB", bad_ipopt.detail)
                    self.assertFalse(bad_report.ok)
                    self.assertFalse(bad_report.ready_for_manage)
        finally:
            sys.modules.pop("opengams_ipopt", None)
            sys.modules.pop("opengams_ipopt._version", None)
            if added_to_path and pkg_str in sys.path:
                sys.path.remove(pkg_str)


# ---------------------------------------------------------------------------
# 4. Live integration test (skipped only if no real IPOPT is installed)
# ---------------------------------------------------------------------------


@unittest.skipIf(np is None or not ipopt_backend_info()["available"], "No real IPOPT backend installed")
class TestLiveIpopt(unittest.TestCase):
    def test_cns_original_join_replans_after_parameter_density_changes(self) -> None:
        for reverse, expected in (
            (False, [ModelStatus.SOLVED, ModelStatus.ERROR_UNKNOWN]),
            (True, [ModelStatus.ERROR_UNKNOWN, ModelStatus.SOLVED]),
        ):
            with self.subTest(reverse=reverse):
                initial = ("p(i,j)=1; x.fx(i,j)=0; x.fx('i1','i2')=1e-8;" if reverse else
                           "p('i3','i3')=1; x.fx(i,j)=1;")
                changed = ("p(i,j)=0; p('i1','i1')=1; p('i1','i2')=1; p('i2','i1')=1;" if reverse else
                           "p(i,j)=1;")
                ctx = GAMSRuntime(forced_solver="ipopt").run_source(f"""
                    Set i /i1*i{6 if reverse else 3}/; Alias(i,j);
                    Parameter p(i,i); Variable x(i,i),y;
                    {initial}
                    x.fx('i1','i1')=1e160; x.fx('i2','i1')=-1e160;
                    Equation e;
                    e.. y + sum((i,j)$p(j,i),x(i,j)) =e= {0 if reverse else 7};
                    Model m /e/; m.holdfixed=1;
                    solve m using cns;
                    {changed}
                    solve m using cns;
                """)
                self.assertEqual([record.result.model_status for record in ctx.solves], expected)
                self.assertEqual(ctx.solves[1].result.primal, [0.0])

    def test_live_ipopt_nlp_and_cns(self) -> None:
        ctx_nlp = GAMSRuntime(forced_solver="ipopt").run_source(
            """
            Variables z, x, y;
            Equations obj, c1;
            obj.. z =e= sqr(x - 3) + sqr(y - 2);
            c1.. x + y =l= 3;
            x.l = 0; y.l = 0;
            Model m /all/;
            Solve m using NLP minimizing z;
            """
        )
        res_nlp = ctx_nlp.solves[0].result
        self.assertEqual(res_nlp.model_status, ModelStatus.LOCALLY_OPTIMAL, res_nlp.message)
        self.assertAlmostEqual(ctx_nlp.vars["x"].level[()], 2.0, delta=1e-6)
        self.assertAlmostEqual(ctx_nlp.vars["y"].level[()], 1.0, delta=1e-6)
        self.assertIsNotNone(res_nlp.objective_value)
        self.assertAlmostEqual(float(res_nlp.objective_value), 2.0, delta=1e-6)

        ctx_cns = GAMSRuntime(forced_solver="ipopt").run_source(
            """
            Variables x, y;
            Equations e1, e2;
            e1.. sqr(x) + y =e= 3;
            e2.. x - y =e= -1;
            x.l = 2; y.l = 2;
            Model m /all/;
            Solve m using CNS;
            """
        )
        res_cns = ctx_cns.solves[0].result
        self.assertEqual(res_cns.model_status, ModelStatus.SOLVED, res_cns.message)
        self.assertAlmostEqual(ctx_cns.vars["x"].level[()], 1.0, delta=1e-6)
        self.assertAlmostEqual(ctx_cns.vars["y"].level[()], 2.0, delta=1e-6)


if __name__ == "__main__":
    unittest.main()
