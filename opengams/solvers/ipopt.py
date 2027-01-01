"""Optional IPOPT adapter (ctypes C-API with cyipopt fallback) for NLP, QCP, DNLP, MCP and CNS models."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Iterator, Optional

from opengams.errors import EvaluationError, OpenGAMSError, SolverError
from opengams.ir import (
    NO_OBJECTIVE_TYPES,
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
    accurate_residual,
    complementarity_failures,
    constant_objective,
    solves_mcp,
    verify_primal_feasibility,
    without_large_offsets,
    zero_tolerance,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLVar, remap_columns
from opengams.solvers._ipopt_capi import (
    IpoptCProblem,
    IpoptLibraryError,
    ipopt_backend_info,
    load_ipopt_library,
)
from opengams.solvers.base import InterruptibleLock, SolverBackend, check_ipopt_options, import_in_thread, interruptible, remaining
from opengams.solvers.mcp import mcp_result, start_point
from opengams.solvers.nlp import AugmentedLagrangianNLPSolver, _find_eliminable_obj_eq, _nearby_slopes

__all__ = ["IPOPTSolver", "ipopt_backend_info"]

# Ipopt ApplicationReturnStatus values
_MAX_ITERATIONS = -1
_SOLVED = 0
_ACCEPTABLE = 1
_TINY_STEP = 3  # "search direction becomes too small"
_DIVERGING = 4
_SQUARE_FEASIBLE = 6  # "feasible point for square problem found"

# Ipopt status -> (solve status, model status) when no solution is certified
_FAILURES = {
    _ACCEPTABLE: (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL),
    2: (SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE),
    _DIVERGING: (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN),  # proves nothing by itself
    5: (SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),  # stopped by our reslim check
    _MAX_ITERATIONS: (SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
    -4: (SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),  # max CPU time exceeded
    -5: (SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),  # max wallclock time exceeded
    -10: (SolveStatus.CAPABILITY_PROBLEM, ModelStatus.NO_SOLUTION),  # more equality rows than free variables
    -13: (SolveStatus.EVALUATION_ERROR, ModelStatus.ERROR_UNKNOWN),
}

# Below this size, extra local solves and auglag's unboundedness proof cost milliseconds
_SMALL = 500

# Iteration cap of a local solve
_LOCAL_ITERS = 200

# Iterations before the own search has a turn on a model that it can solve
_FIRST_ITERS = 500
_OWN = "solved through its dual instead, where a duality gap proves the optimum"

_DENSE = 2000


_OPENMP = ("libgomp.so.1", "libgomp.1.dylib", "libomp.so", "libiomp5.so", "libomp.dylib")
_OPENMP_WIN = ("libgomp-1.dll", "libomp.dll", "libiomp5md.dll")
_OPENBLAS = ("libopenblas.so.0", "libopenblas.so", "libopenblas.0.dylib", "libopenblas.dylib", "libblas.3.dylib")
_OPENBLAS_WIN = ("libopenblas.dll", "openblas.dll")
_THREAD_ENV_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")


# MUMPS, IPOPT's usual linear solver, is not safe in several threads. Little is lost: callbacks hold Python's lock.
_LOCK = InterruptibleLock()
_SOLVING: ContextVar[bool] = ContextVar("_SOLVING", default=False)  # in the thread of a solve


def _lock() -> Any:
    """A solve in a callback of another one goes on in its turn: that one waits for it."""
    return nullcontext() if _SOLVING.get() else _LOCK


def _loaded_dll_handles(posix_names: tuple[str, ...], win_names: tuple[str, ...]) -> list[Any]:
    """Return ctypes handles for already-loaded runtime libraries without loading new ones."""
    loaded: list[Any] = []
    if hasattr(os, "RTLD_NOLOAD"):
        candidates: list[str] = list(posix_names)
        with suppress(Exception):
            opengams_ipopt = import_in_thread("opengams_ipopt")
            libs_dir = opengams_ipopt.libs_dir()
            for name in posix_names:
                bundled = str(libs_dir / name)
                if bundled not in candidates:
                    candidates.append(bundled)
        seen_handles: set[int] = set()
        for name in candidates:
            with suppress(OSError, AttributeError, TypeError):
                dll = ctypes.CDLL(name, mode=os.RTLD_NOLOAD | os.RTLD_LAZY)
                handle_id = int(getattr(dll, "_handle", id(dll)))
                if handle_id not in seen_handles:
                    seen_handles.add(handle_id)
                    loaded.append(dll)
    elif sys.platform == "win32" and hasattr(ctypes, "windll"):
        with suppress(OSError, AttributeError, TypeError):
            get_mod = ctypes.windll.kernel32.GetModuleHandleW
            get_mod.argtypes = [ctypes.c_wchar_p]
            get_mod.restype = ctypes.c_void_p
            for name in win_names:
                handle = get_mod(name)
                if handle:
                    with suppress(OSError, AttributeError, TypeError):
                        loaded.append(ctypes.CDLL(name, handle=handle))
    return loaded


@contextmanager
def _one_thread() -> Iterator[None]:
    """Run sparse linear algebra on one OpenMP and BLAS thread unless configured otherwise.

    The fronts of these sparse systems are too small for threads: they slow IPOPT down several times,
    and change its iterates from run to run.
    """
    restore_omp: list[tuple[Any, int]] = []
    restore_blas: list[tuple[Any, int]] = []
    unset_thread_vars = [var for var in _THREAD_ENV_VARS if var not in os.environ]
    omp_unset = "OMP_NUM_THREADS" in unset_thread_vars
    openblas_unset = "OPENBLAS_NUM_THREADS" in unset_thread_vars

    for var in unset_thread_vars:
        os.environ[var] = "1"

    if omp_unset:
        for library in _loaded_dll_handles(_OPENMP, _OPENMP_WIN):
            with suppress(OSError, AttributeError, TypeError):
                get_max = library.omp_get_max_threads
                set_num = library.omp_set_num_threads
                get_max.restype = ctypes.c_int
                set_num.argtypes = [ctypes.c_int]
                prev = int(get_max())
                if prev > 0:
                    restore_omp.append((set_num, prev))
                    set_num(1)

    if openblas_unset:
        for library in _loaded_dll_handles(_OPENBLAS, _OPENBLAS_WIN):
            with suppress(OSError, AttributeError, TypeError):
                get_num = library.openblas_get_num_threads
                set_num = library.openblas_set_num_threads
                get_num.restype = ctypes.c_int
                set_num.argtypes = [ctypes.c_int]
                prev = int(get_num())
                if prev > 0:
                    restore_blas.append((set_num, prev))
                    set_num(1)
    try:
        yield
    finally:
        for set_num, count in reversed(restore_blas):
            with suppress(OSError, AttributeError):
                set_num(count)
        for set_num, count in reversed(restore_omp):
            with suppress(OSError, AttributeError):
                set_num(count)
        for var in unset_thread_vars:
            os.environ.pop(var, None)


def _equation_level(eq: EquationIR, x: list[float]) -> float:
    try:
        return eq.eval_residual(x)[0] + eq.rhs
    except EvaluationError:
        return math.nan  # only reachable for =n= rows, which may be undefined at the solution


# Smallest objective change that matters, whatever constant the objective contains
_OBJ_TOL = 1e-6


@dataclass
class _Run:
    """Outcome of one IPOPT call."""

    x: Any
    info: dict[str, Any]
    iterations: int
    regularization: float  # inertia correction IPOPT needed in its last step
    leak: float = 0.0  # objective gained by exceeding bounds or inequality rows within tolerance

    @property
    def status(self) -> int:
        return int(self.info["status"])

    @property
    def has_curvature_evidence(self) -> bool:
        """True if the last KKT system had the inertia of a strict local minimum without correction."""
        return self.iterations > 0 and self.regularization == 0.0


@dataclass
class _Probe:
    """A completed search with no descent is distinct from a broken path."""

    descent: Any = None
    face_start: Any = None
    weak: bool = False
    incomplete: bool = False
    negative: bool = False


@dataclass
class _Attempt:
    """A result, and why another formulation of the model may or may not be tried after it."""

    result: SolveResult
    tiny_steps: bool = False  # the main run itself stopped on them, so no point was judged


# Nested retries and solver fallbacks all exclude equation compilation from reslim.
_compiled = ContextVar("compiled_seconds", default=0.0)


class SolveTimer:
    def __init__(self) -> None:
        self.started = time.perf_counter()
        self.compiled = _compiled.get()
        self.discarded = 0  # iterations of a refinement that led to nothing

    def remaining(self, problem: OptimizationProblem, iterations: int) -> Optional[OptimizationProblem]:
        return remaining(problem, self.started + (_compiled.get() - self.compiled), iterations)

    def deadline(self, problem: OptimizationProblem) -> float:
        return self.started + (_compiled.get() - self.compiled) + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]


class _Session:
    """Repeated IPOPT solves of one compiled problem under a shared time and iteration budget."""

    def __init__(self, problem: OptimizationProblem, deadline: float) -> None:
        import numpy as np

        from opengams.solvers.nlsystem import CompiledNLSystem
        from opengams.solvers.separable import Separable

        self.problem = problem
        self.deadline = deadline
        self.iterlim = int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
        self.iterations = 0
        self.found_descent = False  # from a point that the descent check was asked to confirm
        self.weak = False  # the point judged last has directions of no clear curvature
        started = time.perf_counter()
        try:
            self.system = CompiledNLSystem(problem)
        except MemoryError as exc:
            raise SolverError("Not enough memory to compile IPOPT derivatives. A product over many variables "
                              "can have a dense Hessian. Split it into smaller products with auxiliary equations.") from exc
        elapsed = time.perf_counter() - started
        self.deadline += elapsed
        _compiled.set(_compiled.get() + elapsed)
        senses = [eq.sense for eq in self.system.rows]
        self.lb = np.array([v.lower for v in problem.variables])
        self.ub = np.array([v.upper for v in problem.variables])
        self.cl = np.array([-math.inf if s == EqSense.LE else 0.0 for s in senses])
        self.cu = np.array([math.inf if s == EqSense.GE else 0.0 for s in senses])
        self.separable = Separable.of(self.system, (self.lb, self.ub, self.cl, self.cu))

    def _run(self, x0: Any, bound_relax: float, local: bool) -> _Run:
        system = self.system
        session = self
        last = _Run(x0, {}, 0, 0.0)
        stopped: list[bool] = []

        class Callbacks:
            objective = staticmethod(system.objective)
            gradient = staticmethod(system.gradient)
            constraints = staticmethod(system.constraints)
            jacobian = staticmethod(system.raw_jacobian)  # IPOPT looks for NaN and infinity itself

            def jacobianstructure(self) -> Any:
                return system.jac_rows, system.jac_cols

            def hessianstructure(self) -> Any:
                return system.hess_rows, system.hess_cols

            def hessian(self, x: Any, lam: Any, obj_factor: float) -> Any:
                return system.raw_hessian(x, lam)

            def intermediate(
                self, alg_mod: int, iter_count: int, obj: float, inf_pr: float, inf_du: float, mu: float,
                d_norm: float, regularization_size: float, *_: Any,
            ) -> bool:
                last.iterations = iter_count
                last.regularization = regularization_size
                return not stopped and time.perf_counter() < session.deadline

        capi_lib = load_ipopt_library(required=False)
        if capi_lib is not None:
            create: Any = partial(IpoptCProblem, lib=capi_lib)
        else:
            try:
                import cyipopt
            except ImportError as exc:
                raise IpoptLibraryError(
                    "No IPOPT backend is available. Install opengams-ipopt, set OPENGAMS_IPOPT_LIB, "
                    "or install cyipopt."
                ) from exc
            create = cyipopt.Problem

        options: dict[str, Any] = {
            "print_level": 0,
            "sb": "yes",
            "option_file_name": "",  # do not read an ipopt.opt that lies in the current folder
            "tol": 1e-9,
            # The next three apply to the original, unscaled problem
            "constr_viol_tol": 1e-7,
            "dual_inf_tol": 1e-4,
            "compl_inf_tol": 1e-6,
            "bound_relax_factor": bound_relax,
            "acceptable_iter": 0,  # GAMS/IPOPT default: do not stop at "acceptable level" points
            "check_derivatives_for_naninf": "yes",
        }
        if local:
            # Stay near the given point instead of moving to the center of the feasible region
            options.update(mu_init=1e-6, bound_push=1e-6, bound_frac=1e-6)
        cap = max(0, self.iterlim - self.iterations)
        options["max_iter"] = min(cap, _LOCAL_ITERS) if local else cap
        extra_opts = self.problem.options.get("ipopt_options")
        check_ipopt_options(extra_opts)
        if isinstance(extra_opts, Mapping):
            for key, val in extra_opts.items():
                key_str = str(key)
                if key_str.lower() == "bound_relax_factor":
                    if bound_relax == 0.0:
                        continue  # never defeat strict bound-relaxation leak retry
                    options["bound_relax_factor"] = val
                    continue
                if key_str.lower() == "max_iter" and isinstance(val, int):
                    options["max_iter"] = min(options["max_iter"], val)
                    continue
                options[key_str] = val

        nlps: list[Any] = []

        def solve() -> Any:  # also creates and frees the problem, as no interrupt arrives in this thread
            _SOLVING.set(True)
            nlp = create(n=system.n, m=system.m, problem_obj=Callbacks(), lb=self.lb, ub=self.ub, cl=self.cl, cu=self.cu)
            try:
                nlps.append(nlp)
                for key, val in options.items():
                    nlp.add_option(key, val)
                with _one_thread():
                    return nlp.solve(x0)
            finally:
                nlp.close()

        def stop() -> None:
            stopped.append(True)  # cyipopt cannot be stopped inside an iteration
            if capi_lib is not None:
                for nlp in nlps:
                    nlp.stop()

        last.x, last.info = interruptible(solve, stop)
        self.iterations += last.iterations
        return last

    def solve(self, x0: Any, local: bool = False) -> _Run:
        """Retry strictly if relaxation distorts the objective or leaves a restart infeasible."""
        for bound_relax in (1e-10, 0.0):
            run = self._run(x0, bound_relax, local)
            if run.status != _SOLVED:
                break
            run.leak = self._objective_leak(run)
            if not bound_relax or self.iterations >= self.iterlim or time.perf_counter() >= self.deadline:
                break
            if self._leaks(run):
                continue
            # Even a small objective leak can put a restart far outside a poorly scaled inequality.
            if local and run.leak and (self.cl != self.cu).any():
                if not verify_primal_feasibility(self.problem, run.x.tolist(), feas_tol=1e-6)[0]:
                    continue
            break
        return run

    def _leaks(self, run: _Run) -> bool:
        return run.leak > max(_OBJ_TOL, math.ulp(self.system.objective(run.x)))

    def _objective_leak(self, run: _Run) -> float:
        """First-order estimate of the objective gained by exceeding bounds and inequality rows."""
        import numpy as np

        g = self.system.constraints(run.x)
        return float(
            np.dot(run.info["mult_x_L"], np.maximum(self.lb - run.x, 0.0))
            + np.dot(run.info["mult_x_U"], np.maximum(run.x - self.ub, 0.0))
            + np.dot(
                np.abs(run.info["mult_g"]) * (self.cl != self.cu),
                np.maximum(np.maximum(self.cl - g, g - self.cu), 0.0),
            )
        )

    def _perturbed_starts(self, x: Any) -> Iterator[Any]:
        """Two opposite, deterministic starts. Back off only to stay in the model's domain."""
        import numpy as np

        phase = np.arange(1, len(x) + 1) * math.sqrt(2.0)
        step = np.copysign(0.5 + 0.5 * (phase % 1.0), np.sin(phase)) * np.maximum(1.0, np.abs(x))
        for sign in (1.0, -1.0):
            for scale in (1e-2, 1e-4, 1e-6, 1e-8):
                point = np.clip(x + sign * scale * step, self.lb, self.ub)
                if np.all(np.isfinite(self.system.constraints(point))) and np.all(np.isfinite(self.system.raw_jacobian(point))):
                    yield point
                    break

    def _slopes(self, run: _Run) -> Any:
        """Slopes of the Lagrangian. The largest terms come first, so that they cancel before a small one is rounded away."""
        import numpy as np

        t = self.system
        terms = run.info["mult_g"][t.jac_rows] * t.raw_jacobian(run.x)
        order = np.argsort(-np.abs(terms), kind="stable")
        total = np.zeros(t.n)
        with np.errstate(all="ignore"):
            np.add.at(total, t.jac_cols[order], terms[order])
            return total + (t.gradient(run.x) - run.info["mult_x_L"] + run.info["mult_x_U"])

    def _allowance(self, x: Any) -> float:
        import numpy as np

        size = abs(self.system.objective(x))
        if self.separable is not None:  # a constant in the objective does not count
            size = min(size, float(np.abs(self.separable.slope(x)) @ np.maximum(1.0, np.abs(x))))
        return max(_OBJ_TOL, 1e-9 * size)

    def _is_noise(self, run: _Run) -> bool:
        """Whether the multipliers are so large that rounding hides slopes of the objective that matter."""
        import numpy as np

        t = self.system
        prices = np.abs(run.info["mult_g"])
        prices[t.jac_rows[t.jac_cols == t.obj_col]] = 0.0  # that is the slope of the objective itself
        with np.errstate(all="ignore"):
            size = np.bincount(t.jac_cols, weights=prices[t.jac_rows] * np.abs(t.raw_jacobian(run.x)), minlength=t.n)
            return not np.all(np.finfo(float).eps * size * np.abs(run.x) <= self._allowance(run.x))

    def _with_prices(self, run: _Run, prices: Any, at_lower: Any, at_upper: Any) -> _Run:
        """The same point with these multipliers of the rows. Those of the bounds that it is at follow from the slopes."""
        import numpy as np

        none = np.zeros(self.system.n)
        new = replace(run, info={**run.info, "mult_g": prices, "mult_x_L": none, "mult_x_U": none})
        slopes = self._slopes(new)
        new.info["mult_x_L"] = np.where(at_lower, np.maximum(slopes, 0.0), 0.0)
        new.info["mult_x_U"] = np.where(at_upper, np.maximum(-slopes, 0.0), 0.0)
        return new

    def _with_small_prices(self, run: _Run) -> Optional[_Run]:
        """The same point with the smallest multipliers that fit its slopes, or None if they show that it is no optimum."""
        import numpy as np

        t, x = self.system, run.x
        if max(t.m, t.n) > _DENSE or t.m * t.n > _DENSE**2 // 4:
            return None
        goal = np.flatnonzero(t.jac_cols == t.obj_col)
        if len(goal) != 1:
            return None
        a = np.zeros((t.m, t.n))
        a[t.jac_rows, t.jac_cols] = t.raw_jacobian(x)
        row = t.jac_rows[goal[0]]
        price = -t.obj_sign / a[row, t.obj_col]
        lam, size = run.info["mult_g"], np.maximum(1.0, np.abs(x))
        used = (self.cl == self.cu) | (lam != 0) & (np.abs(lam * t.constraints(x)) <= _OBJ_TOL)
        used[row] = False
        at_lower, at_upper = x - self.lb <= 1e-7 * size, self.ub - x <= 1e-7 * size
        free = ~at_lower & ~at_upper
        free[t.obj_col] = False
        with _one_thread():
            try:
                fit = np.linalg.lstsq((a * size)[np.ix_(used, free)].T, -(price * a[row] * size)[free], rcond=1e-13)[0]
            except np.linalg.LinAlgError:
                return None
        prices = np.zeros(t.m)
        prices[used], prices[row] = fit, price
        if np.any(prices[np.isinf(self.cu)] > 0) or np.any(prices[np.isinf(self.cl)] < 0):
            return None
        small = self._with_prices(run, prices, at_lower, at_upper)
        left = float((np.abs(self._slopes(small)) * size).max())
        flat = left <= 1e-6 * max(1.0, abs(t.objective(x))) or self._dual_bound(small, size) <= self._allowance(x)
        return small if flat and not self._is_noise(small) else None

    def own_optimum(self, x: Any) -> Optional[_Run]:
        """The optimum of a separable convex model with linear rows, if a duality gap proves it. Searched from x, then from the start."""
        import numpy as np

        start = np.array([v.initial for v in self.problem.variables])
        return self._own_optimum(x) or (None if np.array_equal(x, start) else self._own_optimum(start))

    def _own_optimum(self, x: Any) -> Optional[_Run]:
        import numpy as np

        if self.separable is None or not np.all(np.isfinite(x)):
            return None
        with _one_thread(), np.errstate(all="ignore"):
            found = self.separable.search(x, self.deadline)
        if found is None:
            return None
        point, prices = found
        run = _Run(point, {"status": _SOLVED, "status_msg": _OWN}, 0, 0.0)
        run = self._with_prices(run, prices, point <= self.lb, point >= self.ub)
        return run if self._is_proven(run) else None

    def _is_proven(self, run: _Run) -> bool:
        """Whether the duality gap closes at this very point, and the rows hold so exactly that they cannot contradict each other."""
        import numpy as np

        with np.errstate(all="ignore"):
            closed = self._dual_bound(run, np.maximum(1.0, np.abs(run.x))) <= self._allowance(run.x)
        return closed and is_solution(self.problem, run.x.tolist(), 1e-9, 1e-14) and self._remainders_are_small(run.x)

    def _remainders_are_small(self, x: Any) -> bool:
        """Whether no cell can change the objective noticeably by taking up what its rows miss. 1e-3 is nothing in a
        row of 1e11, but everything for a cell of 1e-3 in it."""
        own, values, allowance = self.separable, x.tolist(), self._allowance(x)
        curvature = own.curvature(x) if own is not None else None
        if own is None or curvature is None:
            return False
        slope = abs(own.slope(x))
        for i, eq in enumerate(self.system.rows):
            excess = _excess(eq, values)[0] if i != own.row else 0.0
            if excess > 0:
                for j, a in eq.linear_coeffs.items():
                    step = excess / abs(a) if a and self.lb[j] < self.ub[j] else 0.0
                    if not step * (slope[j] + 0.5 * curvature[j] * step) <= allowance:
                        return False
        return True

    def fill(self, result: SolveResult, run: _Run) -> None:
        problem = self.problem
        result.primal = x = run.x.tolist()
        result.equation_levels = [_equation_level(eq, x) for eq in problem.equations]
        if problem.problem_type != ProblemType.CNS:
            result.objective_value = x[problem.objective_col]
            # GAMS marginals are d(objective)/d(rhs) in the model's own sense
            sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
            result.duals = [0.0] * problem.num_eqs
            for eq, lam in zip(self.system.rows, run.info["mult_g"].tolist()):
                result.duals[eq.row] = -sign * lam
            result.reduced_costs = (sign * (run.info["mult_x_L"] - run.info["mult_x_U"])).tolist()

    def _dual_bound(self, run: _Run, scale: Any) -> float:
        """Bound improvement within 1000 times the scale by convexity and weak duality."""
        import numpy as np

        t, x = self.system, run.x
        lam, lo, up = (run.info[k] for k in ("mult_g", "mult_x_L", "mult_x_U"))
        if (np.any(lam[np.isinf(self.cu)] > 0) or np.any(lam[np.isinf(self.cl)] < 0)
                or np.any(lo < 0) or np.any(up < 0)):
            return math.inf
        curvature = t.convex_curvature(x, lam)
        if curvature is None and self.separable is not None:
            curvature = self.separable.curvature(x)
        if curvature is None:
            return math.inf
        gap = np.abs(lam * t.constraints(x)).sum()
        for mult, bound in ((lo, self.lb), (up, self.ub)):
            used = mult != 0
            gap += np.dot(mult[used], np.abs(x[used] - bound[used]))
        residual = self._slopes(run)
        reach = np.minimum(1e3 * scale, np.maximum(x - self.lb, self.ub - x))
        slope = np.abs(residual)
        # Curvature at a point says nothing about an optimum far away, as of exp(-x), nor does a trace of it at an inflection
        own = self.separable
        if own is not None and not t.is_quadratic and (np.any((slope > 1e-6 * curvature * scale)[t.hess_rows]) or any(
                own.curvature(np.clip(x + step * scale, self.lb, self.ub)) is None for step in (-1.0, -0.01, 0.01, 1.0))):
            return math.inf
        # r*d + c*d**2/2 is never below -r**2/(2*c), however far d goes
        with np.errstate(all="ignore"):
            floor = np.where(curvature >= np.finfo(float).tiny, 0.5 * slope * (slope / curvature), math.inf)
        return float(gap + np.minimum(slope * np.maximum(reach, 0.0), floor).sum())

    def _directions(self, run: _Run, scale: Any, active: Any, fixed: Any, result: _Probe) -> Iterator[Any]:
        """Weak tangent directions and their quadratic corrections into the positive subspace."""
        import numpy as np

        t, x, lam = self.system, run.x, run.info["mult_g"]
        r, c = t.hess_rows, t.hess_cols
        free = ~fixed
        jac = t.raw_jacobian(x)
        if max(t.m, t.n) > _DENSE or (t.n > _SMALL and np.all(active)):
            # A large problem can still have a small coupled part. Hold isolated,
            # positively curved coordinates with zero Jacobian fixed for the probes.
            diagonal = np.zeros(t.n)
            diagonal[r[r == c]] = t.raw_hessian(x, lam)[r == c]
            isolated = diagonal * scale**2 > 2 * _OBJ_TOL
            isolated[r[r != c]] = isolated[c[r != c]] = False
            isolated[t.jac_cols[(jac != 0) | ~active[t.jac_rows]]] = False
            free &= ~isolated
            if max(t.m, free.sum()) > _DENSE or free.sum() * t.n > _DENSE**2:
                diagonal[fixed] = math.inf
                if t.obj_col >= 0:
                    diagonal[t.obj_col] = math.inf
                if np.any(np.isfinite(diagonal)):
                    d = np.zeros(t.n)
                    d[np.argmin(diagonal)] = 1
                    yield d * scale, 0.0
                    yield np.where(np.isfinite(diagonal), np.cos(np.arange(t.n)) * scale, 0), 0.0
                return

        column = free.cumsum() - 1
        keep = free[t.jac_cols]
        a = np.zeros((t.m, free.sum()))
        a[t.jac_rows[keep], column[t.jac_cols[keep]]] = jac[keep]
        a = a[active] * scale[free]
        if not a.shape[1]:
            return
        a /= np.maximum(np.abs(a).max(axis=1, keepdims=True), 1e-300)
        _, s, vt = np.linalg.svd(a)
        eps = np.finfo(float).eps * max(t.m, t.n)
        rank = np.count_nonzero(s > math.sqrt(eps) * max(s, default=0.0))
        tangent = vt[rank:]
        if not len(tangent):
            # Dependent rows can pin a coordinate only through roundoff in a
            # bound variable. If the rows are affine on this face, a feasible
            # endpoint gives a whole flat segment for a restart.
            if rank < len(a) and np.any(fixed) and not np.any(free[r] & free[c]):
                for bound in (self.lb, self.ub):
                    point = np.where(free & np.isfinite(bound), bound, x)
                    if t.obj_col >= 0:
                        point[t.obj_col] = x[t.obj_col]
                    if np.any(point != x) and verify_primal_feasibility(self.problem, point.tolist(), feas_tol=1e-6)[0]:
                        result.face_start = point
                        break
            return
        # Bound each uncertain row contribution from below for any multiplier between zero
        # and IPOPT's. Gershgorin gives a diagonal lower bound without a per-row eigensolve.
        keep = free[r] & free[c]
        r, c = column[r[keep]], column[c[keep]]
        h = np.zeros((free.sum(), free.sum()))
        h[r, c] = h[c, r] = t.raw_hessian(x, np.where(active, lam, 0.0))[keep]
        off = r != c
        for i in np.flatnonzero(~active & (lam != 0)):
            if time.perf_counter() >= self.deadline:
                raise TimeoutError
            if t.rows[i].is_linear:
                continue
            one = np.zeros(t.m)
            one[i] = lam[i]
            values = t.raw_hessian(x, one)[keep]
            np.add.at(h, (r[off], r[off]), -np.abs(values[off]))
            np.add.at(h, (c[off], c[off]), -np.abs(values[off]))
            np.add.at(h, (r[~off], r[~off]), np.minimum(values[~off], 0))
        h *= scale[free, None] * scale[free]
        if not np.all(np.isfinite(h)):
            raise np.linalg.LinAlgError
        if time.perf_counter() >= self.deadline:
            raise TimeoutError
        values, basis = np.linalg.eigh(tangent @ h @ tangent.T)
        floor = max(2 * _OBJ_TOL, eps * np.linalg.norm(h, ord=np.inf))
        # A lower bound can be negative even where the actual curvature is positive.
        # Only rule out a minimum with independent active constraints, and along
        # a direction tangent to all tight faces (including weakly active ones).
        if values[0] < -floor and rank == len(a):
            d = (basis[:, 0] @ tangent) * scale[free]
            products = d[r] * d[c] * np.where(off, 2, 1)
            curvature = products @ t.raw_hessian(x, lam)[keep]
            tight = np.minimum(x - self.lb, self.ub - x) <= 1e-7
            result.negative = bool(curvature < -floor and not np.any(tight & ~fixed))
        weak = values <= floor
        vectors = np.zeros((len(values), t.n))
        vectors[:, free] = (basis.T @ tangent) * scale[free]
        # Just short of an inflection, IPOPT can report a tiny gradient and
        # positive curvature. Check whether that curvature survives a few
        # Newton lengths in the direction of the stationarity error.
        if np.any(~weak):
            gradient = t.gradient(x)
            np.add.at(gradient, t.jac_cols, lam[t.jac_rows] * t.raw_jacobian(x))
            positive = vectors[~weak]
            delta = ((positive @ gradient) / values[~weak]) @ positive
            if np.any(delta):
                test = np.clip(x - 4 * delta, self.lb, self.ub)
                h[:] = 0
                h[r, c] = h[c, r] = t.raw_hessian(test, lam)[keep]
                positive = positive[:, free]
                # A slope that is tiny beside a huge variable, as of log(x) at 1e15, still promises an improvement
                promising = (vectors[~weak] @ gradient) ** 2 / (2 * values[~weak]) > _OBJ_TOL
                if np.all(np.isfinite(h)):
                    promising |= np.sum((positive @ h) * positive, axis=1) <= 0
                weak[~weak] = promising
        flat, positive = vectors[weak], vectors[~weak]

        # The positive coordinates can bend quadratically with the flat ones (Peano saddle).
        def corrected(d: Any) -> Any:
            if not len(positive):
                return d, 0.0
            step = 1e-3
            delta = t.raw_jacobian(x + step * d) + t.raw_jacobian(x - step * d) - 2 * t.raw_jacobian(x)
            grad = np.bincount(t.jac_cols, weights=delta * lam[t.jac_rows], minlength=t.n)
            bend = -((positive @ grad) / (2 * step**2 * values[~weak])) @ positive
            return d, bend if np.all(np.isfinite(bend)) else 0.0

        # At a mixed higher-order saddle even all coordinate pairs can rise.
        # Sample the change in curvature off the diagonal to find interacting
        # directions, without enumerating exponentially many sign patterns.
        if len(flat) >= 2:
            yield corrected(flat.sum(axis=0))
            if len(flat) > 2:
                mix = np.cos(np.arange(len(flat))) @ flat
                yield corrected(mix)
                if len(flat) <= 32:
                    delta = t.raw_hessian(x + 0.01 * mix, lam) - t.raw_hessian(x, lam)
                    if np.all(np.isfinite(delta)):
                        h[:] = 0
                        h[r, c] = h[c, r] = delta[keep]
                        interaction = flat[:, free] @ h @ flat[:, free].T
                        np.fill_diagonal(interaction, 0)
                        if np.any(interaction):
                            _, modes = np.linalg.eigh(interaction)
                            yield corrected(modes[:, 0] @ flat)
                            yield corrected(np.sign(modes[:, 0]) @ flat)
                else:
                    result.incomplete = True
        for d in flat:
            yield corrected(d)
        if len(flat) <= 32:
            for i, d in enumerate(flat):
                for other in flat[:i]:
                    if len(flat) > 2:
                        yield corrected(d + other)
                    yield corrected(d - other)
        # Two flat directions can hide a narrow valley between their diagonals.
        # shortcut: small models only, as each direction costs many restorations; larger ones rely on the pairs above
        if len(flat) <= 3 and t.n <= 50:
            for i, d in enumerate(flat):
                for other in flat[:i]:
                    for degrees in range(5, 180, 5):
                        if degrees % 45:
                            angle = math.radians(degrees)
                            yield corrected(math.cos(angle) * d + math.sin(angle) * other)

    def _restore(
        self, point: Any, scale: Any, active: Any, fixed: Any, objective: Any, lam: Any
    ) -> Any:
        """Damped minimum-norm steps onto binding and violated rows, respecting the box."""
        import numpy as np

        t = self.system
        point = np.clip(point, self.lb, self.ub)
        for _ in range(8):
            if time.perf_counter() >= self.deadline:
                raise TimeoutError
            g = t.constraints(point)
            if not np.all(np.isfinite(g)):
                return None
            rows = active | (g < self.cl) | (g > self.cu)
            if objective is not None:
                row, coef = objective
                rows[row] = False
            if not np.any(rows & (g != 0)):
                break
            count = np.count_nonzero(rows)
            if count > _DENSE or count * t.n > _DENSE**2:
                return None
            a = np.zeros((count, t.n))
            mask = rows[t.jac_rows]
            a[rows.cumsum()[t.jac_rows[mask]] - 1, t.jac_cols[mask]] = t.raw_jacobian(point)[mask]
            a *= scale
            a[:, fixed] = 0
            norm = np.max(np.abs(a), axis=1)
            if not np.all(np.isfinite(norm)) or np.any((norm == 0) & (g[rows] != 0)):
                return None
            norm[norm == 0] = 1  # satisfied rows on fixed variables need no correction
            # If several inequalities are violated, projecting to their
            # intersection can undo the whole step. Correct the worst first.
            loose = ~active[rows]
            if np.count_nonzero(loose) > 1:
                use = ~loose
                use[np.argmax(np.abs(g[rows] / norm) * loose)] = True
                rows[rows] = use
                a, norm = a[use], norm[use]
            error = g[rows] / norm
            # In steep rows even a small variable error can mask the start of
            # descent. Stop at the rounding floor in scaled coordinates.
            distance = np.max(np.abs(error))
            if distance <= 8 * np.finfo(float).eps or (distance < 1e-12 and np.abs(lam[rows] * g[rows]).sum() < 1e-10):
                break
            delta = np.linalg.lstsq(a / norm[:, None], error, rcond=None)[0] * scale
            for damping in (1.0, 0.5, 0.25):
                trial = np.clip(point - damping * delta, self.lb, self.ub)
                if np.linalg.norm(t.constraints(trial)[rows] / norm) < np.linalg.norm(error):
                    point = trial
                    break
            else:
                return None
        else:
            return None
        if objective is not None:
            point[t.obj_col] -= g[row] / coef
        return point

    def _probe(self, run: _Run, scale: Any) -> _Probe:
        """Follow sampled downhill paths until an improvement exceeds solver noise."""
        import numpy as np

        t, x, lam = self.system, run.x, run.info["mult_g"]
        result = _Probe()
        # Use the span of a finite box as a natural step length, including at zero.
        span = (self.ub - self.lb) / 2
        scale = np.where((span > 0) & np.isfinite(span), np.minimum(span, scale * 1e6), scale)
        norm = np.zeros(t.m)
        np.maximum.at(norm, t.jac_rows, np.abs(t.raw_jacobian(x)))
        slack = t.constraints(x) * np.where(np.isfinite(self.cl), 1, -1)
        sign = np.where(np.isfinite(self.cl), lam < 0, lam > 0)
        active = (self.cl == self.cu) | (sign & (slack <= 1e-7 * norm) & (np.abs(lam) * norm > 1e-4))
        fixed = ((self.lb == self.ub) | ((x - self.lb <= 1e-7) & (run.info["mult_x_L"] > 1e-4))
                 | ((self.ub - x <= 1e-7) & (run.info["mult_x_U"] > 1e-4)))
        # Restore an explicit objective last. Minimum-norm projection of z=f(x) alone
        # can undo almost the entire step when f is steep.
        objective = None
        j = t.obj_col
        slots = np.flatnonzero(t.jac_cols == j)
        if (len(slots) == 1 and not np.isfinite(self.lb[j]) and not np.isfinite(self.ub[j])
                and j not in t.hess_rows and j not in t.hess_cols):
            row = t.jac_rows[slots[0]]
            coef = t.raw_jacobian(x)[slots[0]]
            if self.cl[row] == self.cu[row] and coef:
                objective = row, coef
        start = t.objective(x)
        equal = self.cl == self.cu
        allowance = run.leak + np.abs(lam[equal] * slack[equal]).sum()
        noise = max(1e-9, 2 * math.ulp(start))
        near = active | (sign & (slack <= 1e-2 * norm) & (np.abs(lam) * norm > _OBJ_TOL))
        paths = [(active, fixed)]
        if not np.array_equal(active, near):
            paths.append((near, fixed))
        # Coincident constraints can separate at second order. Let a path leave
        # a binding face or bound and restore only equalities and violations.
        if np.any(active & ~equal) or np.any(fixed & (self.lb != self.ub)):
            paths.append((equal, self.lb == self.ub))
        for d, bend in self._directions(run, scale, active, fixed, result):
            result.weak = True
            for side in (1, -1):
                complete = False
                for rows, pinned in paths:
                    previous = start + allowance
                    best = valley = None

                    def at(power: float) -> Any:
                        step = side * 2.0**power
                        return self._restore(x + step * d + step**2 * bend, scale, rows, pinned, objective, lam)

                    # Begin inside narrow basins. If a direction is still flat at
                    # unit scale, continue outward to resolve poorly scaled variables.
                    for power in range(-20, 21):
                        point = at(power)
                        if point is None:
                            break
                        value = t.objective(point)
                        if value > previous + noise:
                            complete |= power > -20
                            if best is None and previous < start:
                                valley = power
                            break
                        if value < previous and start - value > _OBJ_TOL:
                            if verify_primal_feasibility(self.problem, point.tolist(), feas_tol=1e-6)[0]:
                                best = point
                        previous = min(previous, value)
                        if power >= 4 and (best is not None or np.all(np.abs(point - x) < 1e-12)):
                            complete = True
                            break
                    else:
                        complete = True
                    # Down, then up: the bottom may lie between the last three samples
                    for k in range(1, 16) if valley is not None else ():
                        point = at(valley - k / 8)
                        if (point is not None and start - t.objective(point) > _OBJ_TOL
                                and verify_primal_feasibility(self.problem, point.tolist(), feas_tol=1e-6)[0]):
                            best = point
                            break
                    if best is not None:
                        result.descent = best
                        return result
                if not complete:
                    result.incomplete = True
        result.negative &= np.array_equal(near, active)
        return result

    def confirm_minimum(self, run: _Run, found_elsewhere: bool = False) -> tuple[_Run, bool, str]:
        """The point if it is confirmed, or a better one, or an own optimum that is proven and as good."""
        self.spare: Optional[_Run] = None
        best, confirmed, doubt = self._confirm_minimum(run, found_elsewhere)
        own, value = self.spare, self.system.objective
        if not confirmed and own is not None and value(own.x) <= value(best.x) + self._allowance(own.x):
            return own, True, ""
        return best, confirmed, doubt

    def _confirm_minimum(self, run: _Run, found_elsewhere: bool) -> tuple[_Run, bool, str]:
        """No feasible point with an objective lower by more than _OBJ_TOL was found
        along a continuous descent path from here.

        Convex duality bounds local improvement. Otherwise test weak curvature by sampling
        paths, not a proof at degenerate points. Above the dense limit also require IPOPT
        inertia evidence or successful restarts. A point that this session did not find itself
        has no such evidence, so every restart must succeed.
        """
        import numpy as np

        system = self.system
        same_point = np.minimum(1e-6, 1e-4 * (self.ub - self.lb))
        for _ in range(5):
            if self._leaks(run):
                return run, False, f"constraint violations within tolerance change the objective by {run.leak:.1e}"
            scale = np.maximum(1.0, np.abs(run.x))
            self.weak = False
            if self._dual_bound(run, scale) <= _OBJ_TOL:
                return run, True, ""
            own = self.own_optimum(run.x)
            if own is not None:
                lower, allowance = system.objective(own.x) - system.objective(run.x), self._allowance(own.x)
                if lower < -allowance:
                    self.found_descent = True
                    return own, True, ""
                noise = self._is_noise(run)
                same = self._with_prices(run, own.info["mult_g"], run.x - self.lb <= 1e-7 * scale, self.ub - run.x <= 1e-7 * scale)
                if self._is_proven(same):
                    return same if noise else run, True, ""
                # A convex quadratic model has no better optimum elsewhere: what is lower only misses its rows or bounds
                if system.is_quadratic if lower > allowance else noise:
                    return own, True, ""
                self.spare = own
            if self._is_noise(run):
                small = self._with_small_prices(run)
                if small is None:
                    return run, False, "the multipliers are so large that rounding hides the slope of the objective"
                run = small
            if self.iterations >= self.iterlim or time.perf_counter() >= self.deadline:
                return run, False, "limit reached before checking for descent"
            try:
                with _one_thread():
                    probe = self._probe(run, scale)
                    descent, self.weak = probe.descent, probe.weak
            except (np.linalg.LinAlgError, TimeoutError):
                return run, False, "could not complete the local descent check"
            if time.perf_counter() >= self.deadline:
                return run, False, "time limit reached while checking for descent"
            large = max(system.n, system.m) > _DENSE
            need_return = probe.incomplete
            if (system.n > _SMALL and descent is None and not probe.negative
                    and run.has_curvature_evidence and (large or not probe.weak)):
                return run, True, ""
            objective = system.objective(run.x)
            rounding = 64.0 * math.ulp(objective)
            better: Optional[_Run] = None
            unresolved = False
            starts = list(self._perturbed_starts(run.x))
            if starts and probe.face_start is not None:
                starts[-1] = probe.face_start
            if descent is not None:
                starts.insert(0, descent)
            converged = len(starts) == 2
            solved = False
            for start in starts:
                if self.iterations >= self.iterlim or time.perf_counter() >= self.deadline:
                    converged = False
                    break
                trial = self.solve(start, local=True)
                converged &= trial.status == _SOLVED
                solved |= trial.status == _SOLVED
                moved = np.any(np.abs(trial.x - run.x) > np.maximum(same_point, 64.0 * np.spacing(np.abs(run.x))))
                if need_return and moved and not (
                    abs(objective - system.objective(trial.x)) <= _OBJ_TOL
                    and system.same_nonlinear_inputs(run.x, trial.x)
                    and verify_primal_feasibility(self.problem, trial.x.tolist(), feas_tol=1e-6)[0]
                ):
                    converged = False
                drop = objective - (system.objective(trial.x) + trial.leak)
                if drop > _OBJ_TOL:
                    if verify_primal_feasibility(self.problem, trial.x.tolist(), feas_tol=1e-6)[0]:
                        better = trial
                        break
                elif moved and drop + rounding > _OBJ_TOL:
                    unresolved = True
            if descent is not None or better is not None or probe.negative:
                self.found_descent = True
            if better is None:
                if descent is not None:
                    return run, False, "found a feasible descent from the stationary point"
                if unresolved:
                    return run, False, "a different point is equally good within the rounding error of the objective"
                if probe.negative:
                    return run, False, "negative curvature along a tangent direction"
                if found_elsewhere and not converged:
                    return run, False, "a restart failed to back up the point found in other units"
                if need_return and not converged:
                    return run, False, "incomplete descent check without two returning restarts"
                if not solved and (probe.weak or not run.has_curvature_evidence):
                    return run, False, "no restart converged to back up the descent check"
                if large and not run.has_curvature_evidence and not converged:
                    return run, False, "could not confirm that the stationary point is a local minimum"
                return run, True, ""
            run = better
            if run.status != _SOLVED:
                return run, False, "the stationary point found first is not a local minimum"
        return run, False, "kept finding better points near stationary points"


def _gap_problem(problem: OptimizationProblem, x: list[float]) -> tuple[OptimizationProblem, list[float]]:
    """An MCP as the minimum of sum((x - low)*above + (up - x)*below), where F = above - below with above, below >= 0.

    Only a row whose variable has a lower bound has ``above``, and only one with an upper bound ``below``. The
    solutions of the MCP are the points with objective 0. Returns the NLP and its start, with the slacks at F(x).
    """
    variables = [replace(v) for v in problem.variables]
    start = list(x)
    rows: list[EquationIR] = []
    products: list[NLNode] = []

    def slack(value: float) -> int:
        variables.append(VariableIR(len(variables), "slack", (str(len(variables)),), lower=0.0))
        start.append(max(value, 0.0))
        return len(variables) - 1

    for eq in problem.equations:
        var = problem.variables[eq.pair_col] if eq.pair_col >= 0 else None
        if var is not None and var.lower == var.upper:
            continue
        signs: dict[int, float] = {}
        if var is not None and (var.lower > -math.inf or var.upper < math.inf):
            try:
                value = accurate_residual(eq, x)[0]
            except (OpenGAMSError, ArithmeticError, ValueError):
                value = 0.0
            if var.lower > -math.inf:
                above = slack(value)
                signs[above] = -1.0
                products.append(NLBinOp("*", NLBinOp("-", NLVar(var.col), NLConst(var.lower)), NLVar(above)))
            if var.upper < math.inf:
                below = slack(-value)
                signs[below] = 1.0
                products.append(NLBinOp("*", NLBinOp("-", NLConst(var.upper), NLVar(var.col)), NLVar(below)))
        row = replace(eq, row=len(rows), sense=EqSense.EQ, nl_eval=None, pair_col=-1, exact=None)
        if row.nl_node is None:
            row.linear_coeffs = {**eq.linear_coeffs, **signs}
        for col, sign in signs.items() if row.nl_node is not None else ():
            row.nl_node = NLBinOp("+" if sign > 0.0 else "-", row.nl_node, NLVar(col))
        rows.append(row)
    objective = -1
    if products:
        total = products[0]
        for product in products[1:]:
            total = NLBinOp("+", total, product)
        objective = len(variables)
        variables.append(VariableIR(objective, "gap", ()))
        start.append(total.eval_and_grad(start)[0])
        rows.append(EquationIR(
            len(rows), "gap", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(objective), total)))
    return replace(
        problem, problem_type=ProblemType.NLP if products else ProblemType.CNS, sense=ObjSense.MIN,
        objective_col=objective, variables=variables, equations=rows), start


def _reduced_problem(
    problem: OptimizationProblem, x: list[float]
) -> tuple[Optional[OptimizationProblem], frozenset[tuple[int, float]]]:
    """The rows that must hold as equations if the variables at a bound at x stay there, and which these are."""
    variables = list(problem.variables)
    rows: list[EquationIR] = []
    at_bound: set[tuple[int, float]] = set()
    for eq in problem.equations:
        var = variables[eq.pair_col] if eq.pair_col >= 0 else None
        if var is not None and var.lower == var.upper:
            continue
        try:
            value, grad = accurate_residual(eq, x)
            allowed = zero_tolerance(eq, grad, x, problem.variables)
        except (OpenGAMSError, ArithmeticError, ValueError):
            return None, frozenset()
        if var is not None:
            unfixed = (abs(g) for col, g in grad.items() if problem.variables[col].lower < problem.variables[col].upper)
            goal = x[var.col] - value / (max(unfixed, default=0.0) or 1.0)
            if goal <= var.lower or goal >= var.upper:
                bound = var.lower if goal <= var.lower else var.upper
                at_bound.add((var.col, bound))
                variables[var.col] = replace(var, lower=bound, upper=bound)
                continue
        row = replace(eq, row=len(rows), sense=EqSense.EQ, nl_eval=None, pair_col=-1, exact=None)
        # IPOPT stops at an absolute residual, so give each row the scale at which that is accurate enough
        factor = min(1e-6 / allowed, 1e12) if allowed > 0.0 else 1e12
        if factor > 1.0:
            row.linear_coeffs = {col: g * factor for col, g in row.linear_coeffs.items()}
            row.rhs *= factor
            if row.nl_node is not None:
                row.nl_node = NLBinOp("*", NLConst(factor), row.nl_node)
        rows.append(row)
    reduced = replace(problem, problem_type=ProblemType.CNS, variables=variables, equations=rows)
    return reduced, frozenset(at_bound)


# An objective whose terms are all below this is too small for IPOPT's absolute tolerances to tell points apart
_TINY_OBJECTIVE = 1e-2


def _scaled_objective(problem: OptimizationProblem, x: list[float]) -> Optional[tuple[OptimizationProblem, int, float]]:
    """The model with a tiny objective counted in smaller units, the row that defines it and the factor. Else None.

    The size is the largest objective gradient per relative change of a variable, at the start, at x and near x. A
    least squares objective is small at x only, a constant or dummy one has no size at all; both stay as they are.
    """
    col = problem.objective_col
    unbounded = [replace(v, lower=-math.inf, upper=math.inf) if v.col == col else v for v in problem.variables]
    row, coef, rest = _find_eliminable_obj_eq(replace(problem, variables=unbounded))
    if row is None:
        return None
    eq = problem.equations[row]
    free = [j for j in range(problem.num_vars) if j != col and problem.variables[j].lower < problem.variables[j].upper]
    size = 0.0
    # A step away shows the size where the gradient vanishes, as at a minimum that the start already is
    nearby = [min(max(value + 0.01 * max(1.0, abs(value)), v.lower), v.upper) for value, v in zip(x, problem.variables)]
    for point in ([v.initial for v in problem.variables], x, nearby):
        try:
            grad = eq.all_slopes(point)
        except (EvaluationError, OverflowError, ValueError):
            if point is not nearby or not 0 < size < _TINY_OBJECTIVE:
                continue
            # At a warm start, the only nonstationary sample can be outside the domain.
            grad = _nearby_slopes(eq, x, problem, 0.01)
        size = max(size, max((abs(grad.get(j, 0.0) / coef) * max(1.0, abs(point[j])) for j in free), default=0.0))
    if not 1e-100 < size < _TINY_OBJECTIVE:
        return None
    factor = 1.0 / size
    if rest is None:
        coeffs = {j: c if j == col else c * factor for j, c in eq.linear_coeffs.items()}
        eq = replace(eq, linear_coeffs=coeffs, rhs=eq.rhs * factor, exact=None)
    else:
        node = NLBinOp("+", NLBinOp("*", NLConst(factor), rest), NLBinOp("*", NLConst(coef), NLVar(col)))
        eq = replace(eq, nl_node=node, nl_eval=node.eval_and_grad, exact=None)
    variables = [
        replace(v, lower=v.lower * factor, upper=v.upper * factor, initial=x[col] * factor) if v.col == col
        else replace(v, initial=x[v.col])
        for v in problem.variables
    ]
    rows = [eq if other.row == row else other for other in problem.equations]
    return replace(problem, variables=variables, equations=rows), row, factor


def _restore_objective(problem: OptimizationProblem, result: SolveResult, row: int, factor: float) -> None:
    col = problem.objective_col
    result.primal[col] /= factor
    result.objective_value = result.primal[col]
    result.equation_levels = [_equation_level(eq, result.primal) for eq in problem.equations]
    result.duals = [lam if i == row else lam / factor for i, lam in enumerate(result.duals)]
    # The objective variable and its bounds are scaled like the objective, so its own marginal is not
    result.reduced_costs = [rc if j == col else rc / factor for j, rc in enumerate(result.reduced_costs)]


def _variable_sizes(problem: OptimizationProblem, x: list[float]) -> dict[int, float]:
    """The size of each variable that is large enough for another unit to help. The objective keeps its own."""
    sizes = {v.col: max(abs(x[v.col]), abs(v.initial)) for v in problem.variables if v.col != problem.objective_col}
    if any(eq.nl_node is None and eq.nl_eval is not None for eq in problem.equations):
        return {}  # a row without its expression cannot be rewritten
    return {col: size for col, size in sizes.items() if 100.0 < size < math.inf}


def _in_units(problem: OptimizationProblem, x: list[float], sizes: dict[int, float]) -> OptimizationProblem:
    """The same model with x[col] = sizes[col] * u[col], starting at x. Rows, and so their marginals, are unchanged."""
    written = {col: NLBinOp("*", NLConst(size), NLVar(col)) for col, size in sizes.items()}
    rows: list[EquationIR] = []
    for eq in problem.equations:
        if eq.nl_node is not None:
            used = eq.nl_node.referenced_vars()
            if used & sizes.keys():
                node = remap_columns(eq.nl_node, {col: col for col in used}, written)
                eq = replace(eq, nl_node=node, nl_eval=node.eval_and_grad, exact=None)
        elif eq.linear_coeffs.keys() & sizes.keys():
            eq = replace(eq, linear_coeffs={col: c * sizes.get(col, 1.0) for col, c in eq.linear_coeffs.items()}, exact=None)
        rows.append(eq)
    variables = [
        replace(v, lower=v.lower / sizes.get(v.col, 1.0), upper=v.upper / sizes.get(v.col, 1.0),
                initial=x[v.col] / sizes.get(v.col, 1.0))
        for v in problem.variables
    ]
    return replace(problem, variables=variables, equations=rows)


def recheck_minimum(
    problem: OptimizationProblem, first: SolveResult, result: SolveResult, timer: SolveTimer
) -> tuple[bool, bool]:
    """Whether the descent check, in the model's own variables, confirms an optimum found in another way, and whether
    it turned it down for a descent. It takes from what is left of the limits, and its iterations are added to first."""
    import numpy as np

    left = timer.remaining(problem, first.iterations)
    if left is None:
        return False, False
    sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
    x, duals, cost = np.array(result.primal), np.array(result.duals), sign * np.array(result.reduced_costs)
    scaled = _scaled_objective(left, result.primal)
    if scaled is not None:  # a descent of a tiny objective is below the tolerances
        left, row, factor = scaled
        col = problem.objective_col
        x[col], duals[row], cost[col] = x[col] * factor, duals[row] / factor, cost[col] / factor
        duals, cost = duals * factor, cost * factor
    with _lock():
        session = _Session(left, time.perf_counter() + float(left.options["reslim"]))  # type: ignore[arg-type]
        info = {"status": _SOLVED, "mult_g": np.array([-sign * duals[eq.row] for eq in session.system.rows]),
                "mult_x_L": np.maximum(cost, 0.0), "mult_x_U": np.maximum(-cost, 0.0)}
        run = _Run(x, info, 0, 0.0)  # 0 iterations: no inertia evidence
        run.leak = session._objective_leak(run)
        best, confirmed, _ = session.confirm_minimum(run, found_elsewhere=True)
    first.iterations += session.iterations
    # A better point within 1e-4 is the same one more exactly
    moved = best is run or bool(np.any(np.abs(best.x - run.x) > 1e-4 * np.maximum(1.0, np.abs(run.x))))
    return confirmed and best is run, session.found_descent and moved


def _excess(eq: EquationIR, x: list[float]) -> tuple[float, list[float]]:
    """By how much a linear row is missed, and its terms."""
    terms = [-eq.rhs, *(a * x[j] for j, a in eq.linear_coeffs.items())]
    excess = math.fsum(terms)
    return abs(excess) if eq.sense == EqSense.EQ else excess if eq.sense == EqSense.LE else -excess, terms


def is_solution(problem: OptimizationProblem, x: list[float], floor: float = 1e-7, share: float = 1e-12) -> bool:
    """Whether the linear rows hold up to rounding. Their ordinary tolerance could hide that they contradict each other."""
    for eq in problem.equations:
        if eq.is_linear and eq.sense != EqSense.FREE:
            excess, terms = _excess(eq, x)
            # A cell that shrank to 0 still carries the rounding of what it was
            size = max([*map(abs, terms), *(abs(a * problem.variables[j].initial) for j, a in eq.linear_coeffs.items())])
            if excess > max(floor, share * size):
                return False
    return verify_primal_feasibility(problem, x, feas_tol=1e-6)[0]


def own_optimum(problem: OptimizationProblem, first: SolveResult, x: list[float]) -> Optional[SolveResult]:
    """The proven optimum of a separable convex model with linear rows, for what another solver did not settle."""
    try:
        import numpy as np
    except ImportError:
        return None
    started = time.perf_counter()
    session = _Session(problem, started + float(problem.options.get("reslim", 60.0)))  # type: ignore[arg-type]
    run = session.own_optimum(np.array(x))
    if run is None:
        return None
    result = replace(first, solve_status=SolveStatus.NORMAL_COMPLETION, model_status=ModelStatus.LOCALLY_OPTIMAL, rejected=False,
                     message=f"{first.message}; {_OWN}")
    session.fill(result, run)
    return result


def strict_retry_options(problem: OptimizationProblem) -> dict[str, object]:
    # Discourage steps away from bounds that worsen the equations, except during restoration.
    own = problem.options.get("ipopt_options")
    strict = {"gamma_phi": 0.9, "resto.gamma_phi": 1e-8, **(own if isinstance(own, Mapping) else {})}
    return {"iterlim": 50, "ipopt_options": strict}


class IPOPTSolver(SolverBackend):
    name = "ipopt"
    description = "IPOPT interior-point solver with exact sparse derivatives (optional: pip install opengams[ipopt])"
    supported_types = (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.RMINLP, ProblemType.RMIQCP,
                       ProblemType.MCP, ProblemType.CNS)
    certifies = (ProblemType.MCP, ProblemType.CNS)
    is_builtin = False

    def is_available(self) -> bool:
        return bool(ipopt_backend_info()["available"])

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        import_in_thread("opengams.solvers.nlsystem")
        with _lock():
            if problem.problem_type in NO_OBJECTIVE_TYPES:  # verified as written by themselves
                return self._solve_in_units(problem).result
            row = constant_objective(problem)
            if row is None:
                return without_large_offsets(problem, self._solve_in_scale)
            return self._solve_equations(problem, row)

    def _solve_equations(self, problem: OptimizationProblem, row: EquationIR) -> SolveResult:
        """With a constant objective only the equations matter, and without the objective IPOPT converges more reliably."""
        timer = SolveTimer()
        equations = replace(problem, problem_type=ProblemType.CNS, objective_col=-1, objective_var="")
        limit = int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
        retry = limit >= 1000  # Leave room to restart the usual search.
        first = replace(equations, options={**equations.options, "iterlim": 50}) if retry else equations
        result = self._solve_in_units(first).result
        if retry and not result.is_optimal:
            attempts = [strict_retry_options(problem)]
            if result.iterations >= 50:
                attempts.append({})  # The first attempt was cut short. Give it the rest if needed.
            for changes in attempts:
                left = timer.remaining(equations, result.iterations)
                if left is None:
                    break
                other = self._solve_in_units(replace(left, options={**left.options, **changes})).result
                other.iterations += result.iterations
                result = other
                if result.is_optimal:
                    break
            result.solve_time = time.perf_counter() - timer.started
        if result.primal:
            result.objective_value = result.primal[problem.objective_col]
        if result.is_optimal:
            result.model_status = ModelStatus.LOCALLY_OPTIMAL
            result.duals = [0.0] * problem.num_eqs
            result.duals[row.row] = dual = 1.0 / row.linear_coeffs[problem.objective_col]
            result.reduced_costs = [0.0 if v.col == problem.objective_col else -dual * row.linear_coeffs.get(v.col, 0.0)
                                    for v in problem.variables]
            return result
        left = timer.remaining(problem, result.iterations)
        if left is None:
            return result
        second = without_large_offsets(left, self._solve_in_scale)
        second.iterations = result.iterations = result.iterations + second.iterations
        second.solve_time = result.solve_time = time.perf_counter() - timer.started
        return result if result.model_status == ModelStatus.LOCALLY_INFEASIBLE and not second.is_optimal else second

    def _solve_in_scale(self, problem: OptimizationProblem) -> SolveResult:
        """Solve again with a tiny objective scaled up: what IPOPT reported for it as it was proves nothing.

        Not after an infeasible or unbounded verdict, nor after the descent check rejected a point.
        """
        timer = SolveTimer()
        attempt = self._solve_in_units(problem)
        first = attempt.result
        definite = first.model_status in (ModelStatus.UNBOUNDED, ModelStatus.LOCALLY_INFEASIBLE)
        if definite or first.rejected or not first.primal:
            return first
        scaled = _scaled_objective(problem, first.primal)
        if scaled is None:
            return first
        model, row, factor = scaled
        left = timer.remaining(model, first.iterations)
        why = "nothing is left of iterlim or reslim"
        if left is None:
            first.solve_status = (SolveStatus.ITERATION_INTERRUPT
                                  if first.iterations >= int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
                                  else SolveStatus.RESOURCE_INTERRUPT)
        else:
            result = self._solve_in_units(left).result
            result.iterations = first.iterations = first.iterations + result.iterations
            result.solve_time = first.solve_time = time.perf_counter() - timer.started
            why = result.message
            if result.solve_status in (SolveStatus.ITERATION_INTERRUPT, SolveStatus.RESOURCE_INTERRUPT):
                first.solve_status = result.solve_status
            if result.is_optimal or result.model_status == ModelStatus.UNBOUNDED:
                result.message += f"; objective scaled by {factor:.0e}"
                if result.primal:
                    _restore_objective(problem, result, row, factor)
                return result
        if first.is_optimal:
            if first.solve_status == SolveStatus.NORMAL_COMPLETION:
                first.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            first.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        first.message += f"; the objective is too small for the solver tolerances, and it was not solved scaled by {factor:.0e}: {why}"
        return first

    def _solve_in_units(self, problem: OptimizationProblem) -> _Attempt:
        """After IPOPT's steps became too small, as with values in units of 1e6, solve once more counted by their size."""
        timer = SolveTimer()
        attempt = self._solve(problem)
        first = attempt.result
        sizes = _variable_sizes(problem, first.primal) if attempt.tiny_steps and first.primal else {}
        left = timer.remaining(_in_units(problem, first.primal, sizes), first.iterations) if sizes else None
        if left is None:
            return attempt
        second = self._solve(left)
        result = second.result
        first.iterations += result.iterations
        first.rejected = result.rejected
        if result.solve_status in (SolveStatus.ITERATION_INTERRUPT, SolveStatus.RESOURCE_INTERRUPT):
            first.solve_status = result.solve_status
            first.message += f"; retry in other units: {result.message}"
        if result.is_optimal and result.primal:
            # Judged as written, not as rewritten
            result.primal = x = [min(max(value * sizes.get(v.col, 1.0), v.lower), v.upper)
                                 for value, v in zip(result.primal, problem.variables)]
            result.reduced_costs = [rc / sizes.get(col, 1.0) for col, rc in enumerate(result.reduced_costs)]
            confirmed = verify_primal_feasibility(problem, x, feas_tol=1e-6)[0]
            if confirmed and problem.problem_type != ProblemType.CNS:
                result.objective_value = x[problem.objective_col]
                confirmed = recheck_minimum(problem, first, result, timer)[0]
            if confirmed:
                result.equation_levels = [_equation_level(eq, x) for eq in problem.equations]
                result.iterations = first.iterations
                result.solve_time = time.perf_counter() - timer.started
                result.message += "; variables counted in units of their size"
                return _Attempt(result)
            first.rejected = True
        first.solve_time = time.perf_counter() - timer.started
        return attempt

    def _solve(self, problem: OptimizationProblem) -> _Attempt:
        import numpy as np

        t0 = time.perf_counter()
        for v in problem.variables:
            if v.lower > v.upper:
                return _Attempt(SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.LOCALLY_INFEASIBLE,
                    message=f"Conflicting variable bounds on {v.full_name}: [{v.lower}, {v.upper}]",
                ))

        if problem.problem_type == ProblemType.MCP:
            return _Attempt(self._solve_mcp(problem, t0))
        is_cns = problem.problem_type == ProblemType.CNS
        session = _Session(problem, math.inf)
        # Compiling the equations is model generation, which reslim does not limit in GAMS either
        deadline = session.deadline = time.perf_counter() + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        start, limit = np.array([v.initial for v in problem.variables]), session.iterlim
        if session.separable is not None:
            session.iterlim = min(limit, _FIRST_ITERS)
        run = session.solve(start)
        capped = run.status == _MAX_ITERATIONS and limit > session.iterlim == session.iterations
        own = session.own_optimum(run.x) if capped or run.status not in (_SOLVED, _MAX_ITERATIONS) else None
        session.iterlim = limit
        if own is None and capped:
            run = session.solve(start)
        # "Acceptable", or only feasible in a square model, can still be polished to full convergence. Never certify those.
        if own is None and not is_cns and run.status in (_ACCEPTABLE, _SQUARE_FEASIBLE) and session.iterations < session.iterlim and time.perf_counter() < deadline:
            polished = session.solve(run.x.copy(), local=True)
            if polished.status == _SOLVED:
                run = polished
        tiny_steps = run.status == _TINY_STEP
        certified = run.status in ((_SOLVED, _ACCEPTABLE, _SQUARE_FEASIBLE) if is_cns else (_SOLVED,))
        doubt = ""
        if own is not None:
            run, tiny_steps, certified = own, False, True
        elif certified and not is_cns:
            run, certified, doubt = session.confirm_minimum(run)

        x = run.x.tolist()
        raw_msg = run.info["status_msg"]
        message = f"IPOPT: {raw_msg.decode() if isinstance(raw_msg, bytes) else raw_msg}"
        if doubt:
            message += f"; {doubt}"
        if certified:
            feasible, max_viol, why = verify_primal_feasibility(problem, x, feas_tol=1e-6)
            if not feasible:
                certified = False
                if is_cns and 0.0 < max_viol <= 1e-6:
                    doubt = why
                message += f"; original-equation check failed (max violation={max_viol:.3e}): {why}"

        if certified:
            solve_status = SolveStatus.NORMAL_COMPLETION
            model_status = ModelStatus.SOLVED if is_cns else ModelStatus.LOCALLY_OPTIMAL
        elif not is_cns and (doubt or run.status == _DIVERGING) and self._is_proven_unbounded(session):
            solve_status, model_status = SolveStatus.NORMAL_COMPLETION, ModelStatus.UNBOUNDED
            message += "; unboundedness proven by auglag"
        elif doubt and (session.iterations >= session.iterlim or time.perf_counter() >= deadline):
            solve_status = SolveStatus.ITERATION_INTERRUPT if session.iterations >= session.iterlim else SolveStatus.RESOURCE_INTERRUPT
            model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
        elif doubt:
            solve_status, model_status = SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            solve_status, model_status = _FAILURES.get(
                run.status, (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN)
            )

        result = SolveResult(
            solver_name=self.name,
            solve_status=solve_status,
            model_status=model_status,
            iterations=session.iterations,
            message=message,
            degenerate=certified and session.weak,
        )
        # On an initial evaluation error IPOPT echoes the input buffers, including any previous objective.
        if all(map(math.isfinite, x)) and not (solve_status == SolveStatus.EVALUATION_ERROR and not session.iterations):
            session.fill(result, run)
        result.solve_time = time.perf_counter() - t0
        if tiny_steps:
            result.message += "; the values differ by many orders of magnitude: state the model in other units"
        result.rejected = session.found_descent and not certified
        return _Attempt(result, tiny_steps)

    def _solve_mcp(self, problem: OptimizationProblem, t0: float) -> SolveResult:
        """Minimize the complementarity gap, then solve the equations that remain with the variables at a bound fixed.

        The interior point method ends close to the bounds, not on them. The second step removes that error; if
        its solution moves a variable to a bound or away from it, it is repeated with the new choice.
        """
        import numpy as np

        x = start_point(problem)
        if solves_mcp(problem, x):
            return mcp_result(problem, self.name, x, SolveStatus.NORMAL_COMPLETION, 0, "The start is a solution", t0)
        deadline = t0 + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        iterations, points, tried = 0, [x], set()
        first: Optional[_Run] = None
        subproblem: Optional[OptimizationProblem] = None
        while True:
            model, start = (subproblem, points[-1]) if subproblem else _gap_problem(problem, x)
            session = _Session(model, deadline)
            deadline = session.deadline
            session.iterations = iterations
            if not len(session.system.jac_rows):
                break  # constants only, which IPOPT refuses
            run = session.solve(np.array(start))
            iterations = session.iterations
            first = first or run
            point = run.x.tolist()[:problem.num_vars]
            if not all(map(math.isfinite, point)):
                break
            points.append([min(max(value, v.lower), v.upper) for value, v in zip(point, problem.variables)])
            subproblem, at_bound = _reduced_problem(problem, points[-1])
            if subproblem is None:
                break
            points.append([v.lower if v.lower == v.upper else value
                           for value, v in zip(points[-1], subproblem.variables)])
            if (solves_mcp(problem, points[-1]) or not subproblem.equations or at_bound in tried or len(tried) == 5
                    or iterations >= session.iterlim or time.perf_counter() > deadline):
                break
            tried.add(at_bound)

        def gap(point: list[float]) -> float:
            failures = complementarity_failures(problem, point)
            return math.inf if failures is None else sum(amount for amount, _ in failures)

        raw_msg = first.info["status_msg"] if first else "no equation contains a variable"
        failure = SolveStatus.NORMAL_COMPLETION
        if first and first.status not in (_SOLVED, _ACCEPTABLE, 2):
            failure = _FAILURES.get(first.status, (SolveStatus.TERMINATED_BY_SOLVER, None))[0]
        return mcp_result(
            problem, self.name, min(reversed(points), key=gap), failure, iterations,
            f"IPOPT: {raw_msg.decode() if isinstance(raw_msg, bytes) else raw_msg}", t0)

    @staticmethod
    def _is_proven_unbounded(session: _Session) -> bool:
        """IPOPT itself can only hint at unboundedness; auglag reports UNBOUNDED solely with a symbolic proof."""
        seconds, iterations = session.deadline - time.perf_counter(), session.iterlim - session.iterations
        if session.problem.num_vars > _SMALL or seconds <= 0.0 or iterations <= 0:
            return False
        options = {**session.problem.options, "reslim": min(seconds, 5.0), "iterlim": iterations}
        result = AugmentedLagrangianNLPSolver().solve(replace(session.problem, options=options))
        session.iterations += result.iterations
        return result.model_status == ModelStatus.UNBOUNDED
