"""Optional IPOPT adapter (ctypes C-API with cyipopt fallback) for NLP, QCP, DNLP, MCP and CNS models."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from typing import Any, Iterator, Optional

from opengams.errors import EvaluationError, OpenGAMSError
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
    solves_mcp,
    verify_primal_feasibility,
    without_large_offsets,
    zero_tolerance,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLVar
from opengams.solvers._ipopt_capi import (
    IpoptCProblem,
    IpoptLibraryError,
    ipopt_backend_info,
    load_ipopt_library,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.mcp import mcp_result, start_point
from opengams.solvers.nlp import AugmentedLagrangianNLPSolver

__all__ = ["IPOPTSolver", "ipopt_backend_info"]

# Ipopt ApplicationReturnStatus values
_MAX_ITERATIONS = -1
_SOLVED = 0
_ACCEPTABLE = 1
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

# shortcut: the dense curvature test takes seconds and 8*n**2 bytes per matrix at this size. Above it only diagonally
# dominant curvature is confirmed; a sparse inertia count would remove the limit.
_DENSE = 2000

# Iteration caps of a perturbed restart, and of its one rerun if it stops there without having got lower
_LOCAL_ITERS = 200
_LONG_ITERS = 1000


_OPENMP = ("libgomp.so.1", "libgomp.1.dylib", "libomp.so", "libiomp5.so", "libomp.dylib")
_OPENMP_WIN = ("libgomp-1.dll", "libomp.dll", "libiomp5md.dll")
_OPENBLAS = ("libopenblas.so.0", "libopenblas.so", "libopenblas.0.dylib", "libopenblas.dylib", "libblas.3.dylib")
_OPENBLAS_WIN = ("libopenblas.dll", "openblas.dll")
_THREAD_ENV_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")


# MUMPS, IPOPT's usual linear solver, is not safe in several threads. Little is lost: callbacks hold Python's lock.
_LOCK = threading.RLock()


def _loaded_dll_handles(posix_names: tuple[str, ...], win_names: tuple[str, ...]) -> list[Any]:
    """Return ctypes handles for already-loaded runtime libraries without loading new ones."""
    loaded: list[Any] = []
    if hasattr(os, "RTLD_NOLOAD"):
        candidates: list[str] = list(posix_names)
        with suppress(Exception):
            import opengams_ipopt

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


class _Session:
    """Repeated IPOPT solves of one compiled problem under a shared time and iteration budget."""

    def __init__(self, problem: OptimizationProblem, deadline: float) -> None:
        import numpy as np

        from opengams.solvers.nlsystem import CompiledNLSystem

        self.problem = problem
        self.deadline = deadline
        self.iterlim = int(problem.options.get("iterlim", 100000))  # type: ignore[call-overload]
        self.iterations = 0
        self.system = CompiledNLSystem(problem)
        senses = [eq.sense for eq in self.system.rows]
        self.lb = np.array([v.lower for v in problem.variables])
        self.ub = np.array([v.upper for v in problem.variables])
        self.cl = np.array([-math.inf if s == EqSense.LE else 0.0 for s in senses])
        self.cu = np.array([math.inf if s == EqSense.GE else 0.0 for s in senses])

    def _run(self, x0: Any, bound_relax: float, local: int) -> _Run:
        system = self.system
        session = self
        last = _Run(x0, {}, 0, 0.0)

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
                return time.perf_counter() < session.deadline

        capi_lib = load_ipopt_library(required=False)
        if capi_lib is not None:
            nlp: Any = IpoptCProblem(
                n=system.n,
                m=system.m,
                problem_obj=Callbacks(),
                lb=self.lb,
                ub=self.ub,
                cl=self.cl,
                cu=self.cu,
                lib=capi_lib,
            )
        else:
            try:
                import cyipopt
            except ImportError as exc:
                raise IpoptLibraryError(
                    "No IPOPT backend is available. Install opengams-ipopt, set OPENGAMS_IPOPT_LIB, "
                    "or install cyipopt."
                ) from exc
            nlp = cyipopt.Problem(
                n=system.n, m=system.m, problem_obj=Callbacks(), lb=self.lb, ub=self.ub, cl=self.cl, cu=self.cu
            )

        options: dict[str, Any] = {
            "print_level": 0,
            "sb": "yes",
            "max_iter": max(0, self.iterlim - self.iterations),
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
            options["max_iter"] = min(options["max_iter"], local)
        extra_opts = self.problem.options.get("ipopt_options")
        if isinstance(extra_opts, Mapping):
            for key, val in extra_opts.items():
                key_str = str(key)
                if key_str.lower() == "bound_relax_factor":
                    if bound_relax == 0.0:
                        continue  # never defeat strict bound-relaxation leak retry
                    options["bound_relax_factor"] = val
                    continue
                options[key_str] = val

        try:
            for key, val in options.items():
                nlp.add_option(key, val)
            with _one_thread():
                last.x, last.info = nlp.solve(x0)
        finally:
            nlp.close()
        self.iterations += last.iterations
        return last

    def solve(self, x0: Any, local: int = 0) -> _Run:
        """Solve with GAMS/IPOPT's bound relaxation (1e-10), or strictly if that visibly moves the objective.

        A nonzero local stays near x0 and is the iteration cap.
        """
        for bound_relax in (1e-10, 0.0):
            run = self._run(x0, bound_relax, local)
            if run.status != _SOLVED:
                break
            run.leak = self._objective_leak(run)
            if not self._leaks(run):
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

    def _perturbed_starts(self, x: Any) -> list[Any]:
        """Two opposite points about 1% away from x, moved closer if the model is undefined there."""
        import numpy as np

        step = np.linspace(0.5, 1.0, len(x)) * np.maximum(1.0, np.abs(x))
        step[1::2] *= -1
        starts = []
        for sign in (1.0, -1.0):
            for scale in (1e-2, 1e-4, 1e-6, 1e-8):
                point = np.clip(x + sign * scale * step, self.lb, self.ub)
                if np.all(np.isfinite(self.system.constraints(point))) and np.all(np.isfinite(self.system.raw_jacobian(point))):
                    starts.append(point)
                    break
        return starts

    def _curvature_rows(self, run: _Run) -> tuple[Any, Any]:
        """Discard barrier multipliers on slack rows before either Hessian test."""
        import numpy as np

        t, x, lam = self.system, run.x, run.info["mult_g"]
        eq = self.cl == self.cu
        if eq.all():
            return lam, eq
        # Check both the original slack and its size in variable units after row scaling.
        scale = np.zeros(t.m)
        np.maximum.at(scale, t.jac_rows, np.abs(t.raw_jacobian(x)))
        g = t.constraints(x)
        near = 1e-7 * np.minimum(1.0, scale)
        binding = ((g - self.cl <= near) & (lam < 0)) | ((self.cu - g <= near) & (lam > 0))
        lam = np.where(eq | binding, lam, 0.0)
        return lam, eq | (np.abs(lam) * scale > 1e-4)

    def _positive_curvature(self, run: _Run, lam: Any, active: Any) -> bool:
        """Numerical second-order sufficiency screen at IPOPT's approximate KKT point.

        Test a superset of the critical cone: weak inequalities remain free. A small singular
        value must enlarge the tangent space, never remove a potential descent direction.
        """
        import numpy as np

        t, x = self.system, run.x
        jac = t.raw_jacobian(x)
        h = t.raw_hessian(x, lam)
        if not (np.isfinite(jac).all() and np.isfinite(h).all()):
            return False
        # Recover signed bound forces from stationarity (also works for eliminated fixed columns).
        force = t.gradient(x) + np.bincount(t.jac_cols, weights=jac * lam[t.jac_rows], minlength=t.n)
        near = np.minimum(1e-6, 1e-4 * (self.ub - self.lb))
        fixed = ((self.lb == self.ub) | ((x - self.lb <= near) & (force > 1e-4))
                 | ((self.ub - x <= near) & (force < -1e-4)))
        free = t.used & ~fixed
        if not np.isfinite(force).all() or np.any(np.abs(force[free]) > 1e-4):
            return False
        if not free.any():
            return True
        if max(t.n, t.m) > _SMALL:
            # Avoid dense work where possible: strict diagonal dominance on all free columns suffices.
            diag = t.hess_rows == t.hess_cols
            margin = np.zeros(t.n)
            margin[t.hess_rows[diag]] = h[diag]
            off = ~diag & free[t.hess_rows] & free[t.hess_cols]
            np.add.at(margin, t.hess_rows[off], -np.abs(h[off]))
            np.add.at(margin, t.hess_cols[off], -np.abs(h[off]))
            # An equality with a nonzero objective coefficient rules out motion in that column alone.
            obj = t.obj_col
            if (margin[obj] == 0 and not np.any(off & ((t.hess_rows == obj) | (t.hess_cols == obj)))
                    and np.any((t.jac_cols == obj) & (self.cl[t.jac_rows] == self.cu[t.jac_rows]) & (jac != 0))):
                margin[obj] = math.inf
            if np.all(margin[free] > 0):
                return True
            if max(t.n, t.m) > _DENSE:
                return False

        a = np.zeros((t.m, t.n))
        a[t.jac_rows, t.jac_cols] = jac
        a = a[active][:, free]
        a /= np.max(np.abs(a), axis=1, keepdims=True, initial=np.finfo(float).tiny)
        H = np.zeros((t.n, t.n))
        H[t.hess_rows, t.hess_cols] = h
        H = H[free][:, free]
        H += np.tril(H, -1).T
        # Allow for matrix-product and SVD roundoff, amplified by the inverse singular gap.
        eps = 16 * np.finfo(float).eps * max(t.n, t.m)
        try:
            _, sigma, vt = np.linalg.svd(a)
            scale = max(sigma, default=0.0)
            rank = int(np.count_nonzero(sigma > math.sqrt(eps) * scale))
            z = vt[rank:]
            if not len(z):
                return True
            condition = scale / sigma[rank - 1] if rank else 1.0
            floor = eps * condition * np.linalg.norm(H, ord=np.inf)
            return bool(np.linalg.eigvalsh(z @ H @ z.T)[0] > floor)
        except np.linalg.LinAlgError:
            return False

    def _attains_bound(self, run: _Run) -> bool:
        """Flat minima can still attain an interval bound on an explicit objective (e.g. x**4)."""
        from opengams.lang.precise import precise_interval
        from opengams.solvers.nlp import _find_eliminable_obj_eq

        _, coef, rest = _find_eliminable_obj_eq(self.problem)
        if rest is None or abs(coef) != 1.0:
            return False
        box = [(max(lo, x - 1), min(up, x + 1)) for lo, up, x in zip(self.lb, self.ub, run.x)]
        lo, hi = precise_interval(rest, box)
        factor = -self.system.obj_sign * coef
        return self.system.objective(run.x) == factor * (lo if factor > 0 else hi)

    def confirm_minimum(self, run: _Run) -> tuple[_Run, bool, str]:
        """Rule out saddles and maxima, which also satisfy IPOPT's first-order stopping test.

        Returns the best run found, whether it is confirmed as a local minimum, and the reason if not.
        """
        import numpy as np

        system = self.system
        # Movement below this is solver noise. It must not scale with |x|: an offset in x says nothing about distance.
        same_point = np.minimum(1e-6, 1e-4 * (self.ub - self.lb))
        for _ in range(5):
            if self._leaks(run):
                return run, False, f"constraint violations within tolerance change the objective by {run.leak:.1e}"
            lam, active = self._curvature_rows(run)
            if system.is_convex_quadratic(run.x, lam):
                return run, True, ""
            if system.n > _SMALL and self._positive_curvature(run, lam, active):
                return run, True, ""
            objective = system.objective(run.x)
            rounding = 64.0 * math.ulp(objective)
            better: Optional[_Run] = None
            returned = 0
            corroborated = False
            unresolved = False
            # Reruns are appended, so that they never use up the shared limits before every start had its first run
            restarts = [(start, _LOCAL_ITERS) for start in self._perturbed_starts(run.x)]
            for start, cap in restarts:
                trial = self.solve(start, local=cap)
                moved = bool(np.any(np.abs(trial.x - run.x) > np.maximum(same_point, 64.0 * np.spacing(np.abs(run.x)))))
                drop = objective - (system.objective(trial.x) + trial.leak)
                if drop > _OBJ_TOL:
                    if verify_primal_feasibility(self.problem, trial.x.tolist(), feas_tol=1e-6)[0]:
                        better = trial
                        break
                elif moved and drop + rounding > _OBJ_TOL:
                    unresolved = True  # rounding of a large objective may hide an improvement
                elif trial.status == _SOLVED:
                    returned += 1
                elif trial.status == _MAX_ITERATIONS and trial.iterations == cap == _LOCAL_ITERS:
                    # Stopping at the cap no lower says nothing: give the same start more room. One that got lower, even
                    # to an infeasible point or within rounding, stays evidence, although it might drift back.
                    restarts.append((start, _LONG_ITERS))
                elif trial.status == _MAX_ITERATIONS and abs(drop) <= _OBJ_TOL:
                    # A feasible point at the same objective corroborates a successful return, never replaces both.
                    corroborated = verify_primal_feasibility(self.problem, trial.x.tolist(), feas_tol=1e-6)[0]
            if better is None and unresolved:
                return run, False, "a different point is equally good within the rounding error of the objective"
            if better is None:
                if (returned == 2 or (returned == 1 and corroborated)) and self._positive_curvature(run, lam, active):
                    return run, True, ""
                if (system.n <= _SMALL and self.iterations < self.iterlim
                        and time.perf_counter() < self.deadline and self._attains_bound(run)):
                    return run, True, ""
                return run, False, "could not confirm that the stationary point is a local minimum"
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
        with _LOCK:
            if problem.problem_type in NO_OBJECTIVE_TYPES:  # verified as written by themselves
                return self._solve(problem)
            return without_large_offsets(problem, self._solve)

    def _solve(self, problem: OptimizationProblem) -> SolveResult:
        import numpy as np

        t0 = time.perf_counter()
        for v in problem.variables:
            if v.lower > v.upper:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.LOCALLY_INFEASIBLE,
                    message=f"Conflicting variable bounds on {v.full_name}: [{v.lower}, {v.upper}]",
                )

        if problem.problem_type == ProblemType.MCP:
            return self._solve_mcp(problem, t0)
        is_cns = problem.problem_type == ProblemType.CNS
        deadline = t0 + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        session = _Session(problem, deadline)
        run = session.solve(np.array([v.initial for v in problem.variables]))
        certified = run.status in ((_SOLVED, _ACCEPTABLE, _SQUARE_FEASIBLE) if is_cns else (_SOLVED,))
        doubt = ""
        if certified and not is_cns:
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
                message += f"; original-equation check failed (max violation={max_viol:.3e}): {why}"

        if certified:
            solve_status = SolveStatus.NORMAL_COMPLETION
            model_status = ModelStatus.SOLVED if is_cns else ModelStatus.LOCALLY_OPTIMAL
        elif not is_cns and (doubt or run.status == _DIVERGING) and self._is_proven_unbounded(problem, deadline):
            solve_status, model_status = SolveStatus.NORMAL_COMPLETION, ModelStatus.UNBOUNDED
            message += "; unboundedness proven by auglag"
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
        )
        if all(map(math.isfinite, x)):
            result.primal = x
            result.equation_levels = [_equation_level(eq, x) for eq in problem.equations]
            if not is_cns:
                result.objective_value = x[problem.objective_col]
                # GAMS marginals are d(objective)/d(rhs) in the model's own sense
                sign = 1.0 if problem.sense == ObjSense.MIN else -1.0
                result.duals = [0.0] * problem.num_eqs
                for eq, lam in zip(session.system.rows, run.info["mult_g"].tolist()):
                    result.duals[eq.row] = -sign * lam
                result.reduced_costs = (sign * (run.info["mult_x_L"] - run.info["mult_x_U"])).tolist()
        result.solve_time = time.perf_counter() - t0
        return result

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
    def _is_proven_unbounded(problem: OptimizationProblem, deadline: float) -> bool:
        """IPOPT itself can only hint at unboundedness; auglag reports UNBOUNDED solely with a symbolic proof."""
        remaining = deadline - time.perf_counter()
        if problem.num_vars > _SMALL or remaining <= 0.0:
            return False
        limited = replace(problem, options={**problem.options, "reslim": min(remaining, 5.0)})
        return AugmentedLagrangianNLPSolver().solve(limited).model_status == ModelStatus.UNBOUNDED
