"""Optional SCIP solver adapter (via pyscipopt) for LP, MIP, QCP, NLP, MIQCP, and MINLP models.

Linear models (LP, RMIP, MIP) are verified in rational arithmetic through ``opengams.solvers.duality.confirm``.
Nonlinear and quadratic models (QCP, RMIQCP, MIQCP, NLP, RMINLP, MINLP) are checked against strict primal
feasibility, integrality, user ``optCr``/``optCa`` tolerances, and ``misjudged_rows`` without certifying
unproven global optimality, infeasibility, or unboundedness from floating-point SCIP search.
"""

from __future__ import annotations

import importlib.util
import math
import os
import signal
import time
from typing import Any, Mapping, Optional, Sequence

from opengams.errors import EvaluationError, SolverError
from opengams.ir import (
    DISCRETE_TYPES,
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VarType,
    misjudged_rows,
    verify_primal_feasibility,
    without_large_offsets,
)
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLSmoothMin, NLUnaryOp, NLVar, sigmoid
from opengams.solvers.base import SolverBackend, import_in_thread, interruptible
from opengams.solvers.duality import confirm
from opengams.solvers.external import (
    _clean_zero,
    _compute_obj_shift,
    _eval_eq_level,
)


def _tighten_bounds_for_scip(
    problem: OptimizationProblem,
) -> tuple[list[tuple[float, float]], Optional[ModelStatus]]:
    """Intersect binary domains with [0, 1], tighten discrete bounds for MIP/MIQCP/MINLP, and detect bound infeasibility."""
    is_discrete_type = problem.problem_type in DISCRETE_TYPES
    infeas_status = (
        ModelStatus.INTEGER_INFEASIBLE
        if (is_discrete_type and problem.has_discrete_vars)
        else ModelStatus.INFEASIBLE
    )
    tightened: list[tuple[float, float]] = []
    for v in problem.variables:
        lo = float(v.lower)
        up = float(v.upper)
        if v.var_type == VarType.BINARY:
            lo = max(0.0, lo)
            up = min(1.0, up)
        if is_discrete_type and v.var_type in (VarType.BINARY, VarType.INTEGER):
            if math.isfinite(lo):
                lo = float(math.ceil(lo - 1e-9))
            if math.isfinite(up):
                up = float(math.floor(up + 1e-9))
        if lo > up + 1e-9:
            return tightened, infeas_status
        if lo > up:
            mid = 0.5 * (lo + up)
            lo = mid
            up = mid
        tightened.append((lo, up))
    return tightened, None

_LINEAR_TYPES = (ProblemType.LP, ProblemType.RMIP, ProblemType.MIP)
_SCIP_INF = 1e19
_PYSCIPOPT_AVAILABLE: Optional[bool] = None
_DEFINITE_STATUSES = (
    ModelStatus.OPTIMAL,
    ModelStatus.LOCALLY_OPTIMAL,
    ModelStatus.INTEGER_SOLUTION,
    ModelStatus.INFEASIBLE,
    ModelStatus.LOCALLY_INFEASIBLE,
    ModelStatus.INTEGER_INFEASIBLE,
    ModelStatus.UNBOUNDED,
)


def _check_pyscipopt_available() -> bool:
    global _PYSCIPOPT_AVAILABLE
    if _PYSCIPOPT_AVAILABLE is None:
        if importlib.util.find_spec("pyscipopt") is None:
            _PYSCIPOPT_AVAILABLE = False
        else:
            try:
                import_in_thread("pyscipopt")
                _PYSCIPOPT_AVAILABLE = True
            except (ImportError, OSError):
                _PYSCIPOPT_AVAILABLE = False
    return _PYSCIPOPT_AVAILABLE


def _is_const(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _eval_const_unary(op: str, val: float) -> float:
    try:
        if op == "+":
            out = float(val)
        elif op == "-":
            out = -float(val)
        elif op == "sqr":
            out = float(val) * float(val)
        elif op == "sqrt":
            if val < 0.0:
                raise SolverError(f"Domain error in sqrt({val}) for SCIP")
            out = math.sqrt(val)
        elif op == "exp":
            out = math.exp(val)
        elif op == "log":
            if val <= 0.0:
                raise SolverError(f"Domain error in log({val}) for SCIP")
            out = math.log(val)
        elif op == "log10":
            if val <= 0.0:
                raise SolverError(f"Domain error in log10({val}) for SCIP")
            out = math.log10(val)
        elif op == "log2":
            if val <= 0.0:
                raise SolverError(f"Domain error in log2({val}) for SCIP")
            out = math.log2(val)
        elif op == "sin":
            out = math.sin(val)
        elif op == "cos":
            out = math.cos(val)
        elif op == "tan":
            out = math.tan(val)
        elif op == "sinh":
            out = math.sinh(val)
        elif op == "cosh":
            out = math.cosh(val)
        elif op == "tanh":
            out = math.tanh(val)
        elif op == "sigmoid":
            out = sigmoid(val)
        elif op == "abs":
            out = abs(val)
        elif op == "entropy":
            if val < 0.0:
                raise SolverError(f"Domain error in entropy({val}) for SCIP")
            out = -val * math.log(val) if val > 0.0 else 0.0
        else:
            raise SolverError(f"SCIP adapter does not support nonlinear unary operator {op!r}")
    except (OverflowError, ValueError) as exc:
        raise SolverError(f"Numeric evaluation error in {op}({val}) for SCIP: {exc}") from exc
    if not math.isfinite(out):
        raise SolverError(f"Non-finite constant result in {op}({val}) for SCIP")
    return out


def _translate_nl_expr(
    root: NLNode,
    scip_vars: Sequence[Any],
    scip_mod: Any,
    fixed_values: Mapping[int, float] = {},
) -> Any:
    """Iteratively translate an OpenGAMS NLNode expression DAG into a PySCIPOpt expression.

    Raises SolverError for any nonlinear operator SCIP cannot faithfully represent.
    """
    order: list[NLNode] = []
    visited: set[int] = set()
    stack: list[tuple[NLNode, bool]] = [(root, False)]
    while stack:
        node, expanded = stack.pop()
        nid = id(node)
        if expanded:
            order.append(node)
            continue
        if nid in visited:
            continue
        visited.add(nid)
        stack.append((node, True))
        for child in reversed(node.children()):
            if id(child) not in visited:
                stack.append((child, False))

    built: dict[int, Any] = {}
    for node in order:
        nid = id(node)
        if isinstance(node, NLConst):
            built[nid] = float(node.value)
        elif isinstance(node, NLVar):
            if node.col < 0:
                raise SolverError(f"SCIP adapter does not support absent variable node {type(node).__name__!r}")
            built[nid] = fixed_values[node.col] if node.col in fixed_values else scip_vars[node.col]
        elif isinstance(node, NLUnaryOp):
            arg = built[id(node.arg)]
            op = node.op
            if _is_const(arg):
                built[nid] = _eval_const_unary(op, float(arg))
            elif op == "+":
                built[nid] = arg
            elif op == "-":
                built[nid] = -arg
            elif op == "sqr":
                built[nid] = arg ** 2
            elif op == "sqrt":
                built[nid] = scip_mod.sqrt(arg)
            elif op == "exp":
                built[nid] = scip_mod.exp(arg)
            elif op == "log":
                built[nid] = scip_mod.log(arg)
            elif op == "log10":
                built[nid] = scip_mod.log(arg) / math.log(10.0)
            elif op == "log2":
                built[nid] = scip_mod.log(arg) / math.log(2.0)
            elif op == "sin":
                built[nid] = scip_mod.sin(arg)
            elif op == "cos":
                built[nid] = scip_mod.cos(arg)
            elif op == "tan":
                built[nid] = scip_mod.sin(arg) / scip_mod.cos(arg)
            elif op == "sinh":
                built[nid] = 0.5 * (scip_mod.exp(arg) - scip_mod.exp(-arg))
            elif op == "cosh":
                built[nid] = 0.5 * (scip_mod.exp(arg) + scip_mod.exp(-arg))
            elif op == "tanh":
                e_pos = scip_mod.exp(arg)
                e_neg = scip_mod.exp(-arg)
                built[nid] = (e_pos - e_neg) / (e_pos + e_neg)
            elif op == "sigmoid":
                built[nid] = 1.0 / (1.0 + scip_mod.exp(-arg))
            elif op == "abs":
                built[nid] = abs(arg)
            elif op == "entropy":
                raise SolverError(
                    "SCIP adapter does not support nonlinear unary operator 'entropy' "
                    "(0*log(0) boundary); use 'auglag' or 'ipopt'"
                )
            else:
                raise SolverError(f"SCIP adapter does not support nonlinear unary operator {op!r}")
        elif isinstance(node, NLSmoothMin):
            raise SolverError(f"SCIP adapter does not support nonlinear operator {node.op!r}")
        elif isinstance(node, NLBinOp):
            left = built[id(node.left)]
            right = built[id(node.right)]
            op = node.op
            if op == "+":
                built[nid] = left + right
            elif op == "-":
                built[nid] = left - right
            elif op == "*":
                built[nid] = left * right
            elif op == "/":
                if _is_const(right):
                    rval = float(right)
                    if rval == 0.0:
                        raise SolverError("Division by zero in SCIP expression")
                    built[nid] = (float(left) / rval) if _is_const(left) else (left * (1.0 / rval))
                else:
                    built[nid] = left / right
            elif op == "**":
                if not _is_const(right):
                    raise SolverError(
                        "SCIP adapter does not support non-constant exponents (**); "
                        "use exp(b * log(a)) when the base is strictly positive"
                    )
                exp_val = float(right)
                if _is_const(left):
                    base_val = float(left)
                    if not math.isfinite(base_val) or not math.isfinite(exp_val):
                        raise SolverError(f"Non-finite power ({base_val} ** {exp_val}) for SCIP")
                    if base_val < 0.0 and exp_val != math.trunc(exp_val):
                        raise SolverError(
                            f"Domain error in power ({base_val} ** {exp_val}) for SCIP: "
                            "negative base requires an exact integer exponent"
                        )
                    try:
                        val = math.pow(base_val, exp_val)
                    except (OverflowError, ValueError, TypeError) as exc:
                        raise SolverError(f"Power evaluation error ({base_val} ** {exp_val}) for SCIP: {exc}") from exc
                    if not math.isfinite(val):
                        raise SolverError(f"Non-finite power ({base_val} ** {exp_val}) for SCIP")
                    built[nid] = val
                elif exp_val == 0.0:
                    built[nid] = 1.0
                elif exp_val == 1.0:
                    built[nid] = left
                else:
                    built[nid] = left ** exp_val
            else:
                raise SolverError(f"SCIP adapter does not support nonlinear binary operator {op!r}")
        else:
            raise SolverError(f"SCIP adapter does not support expression node {type(node).__name__!r}")
    return built[id(root)]


def _set_param_safe(model: Any, setter: str, name: str, value: Any) -> bool:
    fn = getattr(model, setter, None)
    if fn is None:
        return False
    try:
        fn(name, value)
        return True
    except Exception:
        return False


def _configure_scip_model(model: Any, pyscipopt_mod: Any, problem: OptimizationProblem, is_pure_lp: bool) -> None:
    """Apply OpenGAMS solver options to a PySCIPOpt Model instance."""
    if hasattr(model, "hideOutput"):
        model.hideOutput(True)
    opts = problem.options or {}

    if is_pure_lp:
        # Disable presolve, heuristics, and propagation so SCIP preserves original constraints for LP dual extraction
        param_setting = getattr(pyscipopt_mod, "SCIP_PARAMSETTING", None)
        if param_setting is not None:
            if hasattr(model, "setPresolve"):
                model.setPresolve(param_setting.OFF)
            if hasattr(model, "setHeuristics"):
                model.setHeuristics(param_setting.OFF)
        if hasattr(model, "disablePropagation"):
            model.disablePropagation()
        _set_param_safe(model, "setRealParam", "numerics/feastol", 1e-9)
        _set_param_safe(model, "setRealParam", "numerics/dualfeastol", 1e-9)
        _set_param_safe(model, "setRealParam", "limits/gap", 0.0)
        _set_param_safe(model, "setRealParam", "limits/absgap", 0.0)
    else:
        is_discrete = problem.problem_type in DISCRETE_TYPES and problem.has_discrete_vars
        _set_param_safe(model, "setRealParam", "numerics/feastol", 1e-8)
        _set_param_safe(model, "setRealParam", "numerics/dualfeastol", 1e-8)
        if is_discrete:
            if "optcr" in opts and opts["optcr"] is not None:
                _set_param_safe(model, "setRealParam", "limits/gap", max(0.0, float(opts["optcr"])))  # type: ignore[arg-type]
            if "optca" in opts and opts["optca"] is not None:
                _set_param_safe(model, "setRealParam", "limits/absgap", max(0.0, float(opts["optca"])))  # type: ignore[arg-type]
        else:
            # Continuous QCP/NLP/RMIQCP/RMINLP: never stop at the MIP default optCr (e.g. 0.1),
            # while honoring tighter user tolerances when requested.
            gap_lim = 1e-7
            if "optcr" in opts and opts["optcr"] is not None:
                gap_lim = min(gap_lim, max(0.0, float(opts["optcr"])))  # type: ignore[arg-type]
            absgap_lim = 1e-8
            if "optca" in opts and opts["optca"] is not None:
                absgap_lim = min(absgap_lim, max(0.0, float(opts["optca"])))  # type: ignore[arg-type]
            _set_param_safe(model, "setRealParam", "limits/gap", gap_lim)
            _set_param_safe(model, "setRealParam", "limits/absgap", absgap_lim)

    if "reslim" in opts and opts["reslim"] is not None:
        _set_param_safe(model, "setRealParam", "limits/time", max(0.0, float(opts["reslim"])))  # type: ignore[arg-type]
    if opts.get("nodlim"):
        _set_param_safe(model, "setLongintParam", "limits/nodes", int(opts["nodlim"]))  # type: ignore[arg-type]
    if "iterlim" in opts and opts["iterlim"] is not None:
        iterlim = int(opts["iterlim"])  # type: ignore[arg-type]
        if iterlim > 0:
            clamped = min(iterlim, 2**31 - 1)
            if not _set_param_safe(model, "setParam", "lp/iterlim", clamped):
                if not _set_param_safe(model, "setLongintParam", "lp/iterlim", clamped):
                    _set_param_safe(model, "setIntParam", "lp/iterlim", clamped)
    if threads := int(opts.get("threads") or 0):  # type: ignore[arg-type]
        cpus = os.cpu_count() or 1
        n_threads = min(threads, cpus) if threads > 0 else max(1, cpus + threads)
        _set_param_safe(model, "setIntParam", "parallel/maxnthreads", max(1, n_threads))


def _check_constant_constraint(val: float, rhs: float, sense: EqSense, tol: float = 1e-9) -> bool:
    """Return True if constant constraint `val (sense) rhs` is satisfied."""
    if sense == EqSense.EQ:
        return abs(val - rhs) <= tol
    if sense == EqSense.LE:
        return val <= rhs + tol
    if sense == EqSense.GE:
        return val >= rhs - tol
    return True


def _eval_equation_level(eq: EquationIR, primal: list[float]) -> float:
    if eq.is_linear and eq.nl_node is None and eq.nl_eval is None:
        return _eval_eq_level(eq, primal)
    try:
        return float(eq.eval_residual(primal)[0]) + float(eq.rhs)
    except (EvaluationError, ArithmeticError, ValueError):
        return math.nan


def _gap_exceeds_tolerances(
    obj_val: Optional[float],
    best_bound: Optional[float],
    mip_gap: Optional[float],
    options: Mapping[str, Any],
    cap: float,
) -> bool:
    """Return True if the reported primal-dual gap exceeds user optCa/optCr or the default cap."""
    optca = max(0.0, float(options["optca"])) if options.get("optca") is not None else 1e-9
    optcr = max(0.0, float(options["optcr"])) if options.get("optcr") is not None else 1e-6
    if obj_val is not None and best_bound is not None:
        abs_gap = abs(obj_val - best_bound)
        scale = max(1.0, abs(obj_val))
        allowed = min(cap * scale, max(optca, optcr * abs(obj_val)))
        ulp_floor = 4.0 * math.ulp(scale)
        return abs_gap > max(allowed, ulp_floor)
    if mip_gap is not None:
        if optca == 0.0 and optcr == 0.0:
            return mip_gap > 1e-12
        return mip_gap > max(min(cap, optcr), 1e-12)
    return False


def _interpret_scip_result(
    problem: OptimizationProblem,
    model: Any,
    scip_vars: Sequence[Any],
    scip_cons: Mapping[int, Any],
    elapsed: float,
    solver_name: str,
    is_pure_lp: bool,
    obj_shift: float = 0.0,
) -> SolveResult:
    """Translate PySCIPOpt model state, primal values, bounds, and LP duals into SolveResult."""
    status = str(model.getStatus()).lower()
    is_discrete = problem.problem_type in DISCRETE_TYPES and problem.has_discrete_vars
    is_linear_type = problem.problem_type in _LINEAR_TYPES
    opts = problem.options or {}
    sign = 1.0 if problem.sense == ObjSense.MIN else -1.0

    n_sols = int(model.getNSols()) if hasattr(model, "getNSols") else 0
    primal: list[float] = []
    if n_sols > 0:
        try:
            best_sol = model.getBestSol() if hasattr(model, "getBestSol") else None
            if best_sol is not None and hasattr(model, "getSolVal"):
                primal = [_clean_zero(float(model.getSolVal(best_sol, v))) for v in scip_vars]
            else:
                primal = [_clean_zero(float(model.getVal(v))) for v in scip_vars]
            if not all(math.isfinite(x) for x in primal):
                primal = []
        except Exception:
            primal = []

    if primal and obj_shift != 0.0:
        primal[problem.objective_col] += obj_shift

    obj_val: Optional[float] = None
    if primal:
        obj_val = primal[problem.objective_col]
    elif n_sols > 0 and hasattr(model, "getObjVal"):
        try:
            raw_obj = float(model.getObjVal())
            if math.isfinite(raw_obj) and abs(raw_obj) < _SCIP_INF:
                obj_val = raw_obj + obj_shift
        except Exception:
            pass

    best_bound: Optional[float] = None
    if hasattr(model, "getDualbound"):
        try:
            raw_db = float(model.getDualbound())
            if math.isfinite(raw_db) and abs(raw_db) < _SCIP_INF:
                best_bound = raw_db + obj_shift
        except Exception:
            pass

    mip_gap: Optional[float] = None
    if obj_val is not None and best_bound is not None:
        diff = abs(obj_val - best_bound)
        mip_gap = 0.0 if diff == 0.0 else diff / max(1.0, abs(obj_val))
    elif hasattr(model, "getGap"):
        try:
            raw_gap = float(model.getGap())
            if math.isfinite(raw_gap) and raw_gap < _SCIP_INF:
                mip_gap = max(0.0, raw_gap)
        except Exception:
            pass

    nodes = 0
    for attr in ("getNTotalNodes", "getNNodes"):
        if hasattr(model, attr):
            try:
                nodes = int(getattr(model, attr)())
                break
            except Exception:
                pass
    iterations = 0
    if hasattr(model, "getNLPIterations"):
        try:
            iterations = int(model.getNLPIterations())
        except Exception:
            pass

    solve_status = SolveStatus.NORMAL_COMPLETION
    if status == "optimal":
        if not primal:
            solve_status = SolveStatus.TERMINATED_BY_SOLVER
            mstat = ModelStatus.NO_SOLUTION
        elif is_linear_type:
            if is_discrete:
                gap_bad = _gap_exceeds_tolerances(obj_val, best_bound, mip_gap, opts, cap=1e-9)
                mstat = ModelStatus.INTEGER_SOLUTION if gap_bad else ModelStatus.OPTIMAL
            else:
                gap_bad = _gap_exceeds_tolerances(obj_val, best_bound, mip_gap, opts, cap=1e-6)
                if gap_bad:
                    solve_status = SolveStatus.TERMINATED_BY_SOLVER
                    mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
                else:
                    mstat = ModelStatus.OPTIMAL
        elif is_discrete:
            # MIQCP/MINLP: never certify unproven global OPTIMAL from float SCIP search (matches BonminSolver)
            mstat = ModelStatus.INTEGER_SOLUTION
        else:
            # QCP/RMIQCP/NLP/RMINLP: never certify unproven global OPTIMAL from float SCIP search
            gap_bad = _gap_exceeds_tolerances(obj_val, best_bound, mip_gap, opts, cap=1e-6)
            if gap_bad:
                solve_status = SolveStatus.TERMINATED_BY_SOLVER
                mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
            else:
                mstat = ModelStatus.LOCALLY_OPTIMAL
    elif status == "gaplimit":
        if is_discrete and primal:
            mstat = ModelStatus.INTEGER_SOLUTION
        elif not is_linear_type and primal:
            gap_bad = _gap_exceeds_tolerances(obj_val, best_bound, mip_gap, opts, cap=1e-6)
            if gap_bad:
                solve_status = SolveStatus.TERMINATED_BY_SOLVER
                mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
            else:
                mstat = ModelStatus.LOCALLY_OPTIMAL
        elif primal:
            solve_status = SolveStatus.TERMINATED_BY_SOLVER
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    elif status == "infeasible":
        if is_linear_type:
            mstat = ModelStatus.INTEGER_INFEASIBLE if is_discrete else ModelStatus.INFEASIBLE
        else:
            # Float SCIP search on nonlinear models does not prove global/integer infeasibility
            mstat = ModelStatus.LOCALLY_INFEASIBLE
    elif status == "unbounded":
        if is_linear_type:
            mstat = ModelStatus.UNBOUNDED
        else:
            # Float SCIP search on nonlinear models does not prove unboundedness
            solve_status = SolveStatus.TERMINATED_BY_SOLVER
            mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL
    elif status == "inforunbd":
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.ERROR_UNKNOWN
    elif status == "timelimit":
        solve_status = SolveStatus.RESOURCE_INTERRUPT
        if primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_discrete else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    elif status in ("nodelimit", "totalnodelimit", "stallnodelimit"):
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        if primal:
            mstat = ModelStatus.INTEGER_SOLUTION if is_discrete else ModelStatus.INTERMEDIATE_NONOPTIMAL
        else:
            mstat = ModelStatus.NO_SOLUTION
    else:
        solve_status = SolveStatus.TERMINATED_BY_SOLVER
        mstat = ModelStatus.INTERMEDIATE_NONOPTIMAL if primal else ModelStatus.NO_SOLUTION

    keep_primal = bool(primal) and mstat in (
        ModelStatus.OPTIMAL,
        ModelStatus.LOCALLY_OPTIMAL,
        ModelStatus.INTEGER_SOLUTION,
        ModelStatus.INTERMEDIATE_NONOPTIMAL,
    )
    if not keep_primal:
        primal = []
        obj_val = None
    eq_levels = [_eval_equation_level(eq, primal) for eq in problem.equations] if primal else []

    duals: list[float] = []
    reduced_costs: list[float] = []
    if is_pure_lp and mstat == ModelStatus.OPTIMAL:
        if hasattr(model, "getDualsolLinear"):
            extracted_duals: list[float] = []
            duals_ok = True
            for eq in problem.equations:
                if eq.sense == EqSense.FREE or eq.row not in scip_cons:
                    extracted_duals.append(0.0)
                    continue
                try:
                    raw_d = float(model.getDualsolLinear(scip_cons[eq.row]))
                    if not math.isfinite(raw_d) or abs(raw_d) >= _SCIP_INF:
                        duals_ok = False
                        break
                    # SCIP internally minimizes -obj for MAX, so multiply by sign (+1 MIN, -1 MAX)
                    extracted_duals.append(_clean_zero(sign * raw_d, 1e-11))
                except Exception:
                    duals_ok = False
                    break
            if duals_ok:
                duals = extracted_duals
        if duals:
            # Derive exact LP reduced costs from verified duals via KKT stationarity (c - A^T y),
            # which is guaranteed sign-consistent with GAMS equation marginals for both MIN and MAX.
            derived_rc = [0.0] * problem.num_vars
            derived_rc[problem.objective_col] = 1.0
            for eq in problem.equations:
                if eq.sense == EqSense.FREE:
                    continue
                y_i = duals[eq.row]
                if y_i == 0.0:
                    continue
                for col, coef in eq.linear_coeffs.items():
                    derived_rc[col] -= y_i * float(coef)
            if all(math.isfinite(val) for val in derived_rc):
                reduced_costs = [_clean_zero(val, 1e-10) for val in derived_rc]
        if not reduced_costs:
            redcost_fn = getattr(model, "getVarRedcost", None) or getattr(model, "getRedcost", None)
            if redcost_fn is not None:
                extracted_rc: list[float] = []
                rc_ok = True
                for v in scip_vars:
                    try:
                        raw_rc = float(redcost_fn(v))
                        if not math.isfinite(raw_rc) or abs(raw_rc) >= _SCIP_INF:
                            rc_ok = False
                            break
                        extracted_rc.append(_clean_zero(raw_rc, 1e-10))
                    except Exception:
                        rc_ok = False
                        break
                if rc_ok:
                    reduced_costs = extracted_rc

    return SolveResult(
        solver_name=solver_name,
        solve_status=solve_status,
        model_status=mstat,
        objective_value=obj_val,
        primal=primal,
        reduced_costs=reduced_costs,
        equation_levels=eq_levels,
        duals=duals,
        iterations=iterations,
        nodes=nodes,
        solve_time=elapsed,
        mip_gap=mip_gap if is_discrete else None,
        best_bound=best_bound if is_discrete else None,
        message=f"SCIP status: {status}",
    )


class SCIPSolver(SolverBackend):
    name = "scip"
    description = "SCIP global LP/MIP/QCP/NLP/MINLP solver (optional: pip install opengams[scip])"
    supported_types = (
        ProblemType.LP,
        ProblemType.RMIP,
        ProblemType.MIP,
        ProblemType.QCP,
        ProblemType.RMIQCP,
        ProblemType.MIQCP,
        ProblemType.NLP,
        ProblemType.RMINLP,
        ProblemType.MINLP,
    )
    is_builtin = False

    def __init__(self, prove: bool = True) -> None:
        self.prove = prove

    def is_available(self) -> bool:
        return _check_pyscipopt_available()

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("pyscipopt is not installed (pip install 'opengams[scip]')")
        if problem.problem_type in _LINEAR_TYPES:
            result = self._solve_raw(problem)
            if self.prove:
                result = confirm(problem, result, self._solve_raw)
            return self._apply_misjudged_gate(problem, result)
        return without_large_offsets(problem, self._solve_nonlinear_gated)

    def _solve_nonlinear_gated(self, problem: OptimizationProblem) -> SolveResult:
        result = self._solve_raw(problem)
        if result.model_status in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTEGER_SOLUTION):
            is_feas, max_viol, feas_msg = verify_primal_feasibility(
                problem,
                result.primal,
                feas_tol=1e-6,
                int_tol=1e-6,
                check_integrality=problem.problem_type in DISCRETE_TYPES,
            )
            if not is_feas:
                result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
                result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
                result.mip_gap = None
                result.best_bound = None
                result.message += f"; primal feasibility gate failed (max violation={max_viol:.3e}): {feas_msg}"
        return self._apply_misjudged_gate(problem, result)

    @staticmethod
    def _apply_misjudged_gate(problem: OptimizationProblem, result: SolveResult) -> SolveResult:
        if result.model_status in _DEFINITE_STATUSES and (
            rows := misjudged_rows(problem, result.primal, local=result.model_status == ModelStatus.LOCALLY_OPTIMAL, result=result)
        ):
            result.solve_status = SolveStatus.TERMINATED_BY_SOLVER
            result.model_status = ModelStatus.INTERMEDIATE_NONOPTIMAL
            result.mip_gap = None
            result.best_bound = None
            result.message += (
                f"; {', '.join(rows[:5])}: constants cancel or are rounded away, so SCIP did not see the "
                "equation as written: scale the model, or give its variables bounds"
            )
        return result

    def _solve_raw(self, problem: OptimizationProblem) -> SolveResult:
        if not self.is_available():
            raise SolverError("pyscipopt is not installed (pip install 'opengams[scip]')")
        import pyscipopt  # type: ignore

        t0 = time.perf_counter()
        is_discrete_type = problem.problem_type in DISCRETE_TYPES
        is_discrete = is_discrete_type and problem.has_discrete_vars
        is_pure_lp = problem.problem_type in (ProblemType.LP, ProblemType.RMIP) and problem.is_linear

        tight_bounds, infeas_status = _tighten_bounds_for_scip(problem)
        if infeas_status is not None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.INTEGER_INFEASIBLE if is_discrete else ModelStatus.INFEASIBLE,
                solve_time=time.perf_counter() - t0,
                message="Infeasible variable bounds or discrete domain",
            )

        obj_shift_row, obj_shift = (
            _compute_obj_shift(problem, tight_bounds)
            if problem.problem_type in _LINEAR_TYPES
            else (None, 0.0)
        )

        hold_fixed = bool((problem.options or {}).get("holdfixed", False))
        fixed_values: dict[int, float] = {}
        if hold_fixed:
            for v, (lo, up) in zip(problem.variables, tight_bounds):
                if v.col != problem.objective_col and math.isfinite(lo) and lo == up:
                    fixed_values[v.col] = lo

        model = pyscipopt.Model(problem.model_name or "opengams")
        _configure_scip_model(model, pyscipopt, problem, is_pure_lp)

        scip_vars: list[Any] = []
        for v, (lo, up) in zip(problem.variables, tight_bounds):
            if is_discrete_type and v.var_type == VarType.BINARY:
                vtype = "B"
            elif is_discrete_type and v.var_type == VarType.INTEGER:
                vtype = "I"
            else:
                vtype = "C"
            lb = float(lo) if math.isfinite(lo) else None
            ub = float(up) if math.isfinite(up) else None
            scip_vars.append(model.addVar(name=v.lp_name, vtype=vtype, lb=lb, ub=ub))

        sense_str = "minimize" if problem.sense == ObjSense.MIN else "maximize"
        model.setObjective(scip_vars[problem.objective_col], sense=sense_str)

        quicksum = getattr(pyscipopt, "quicksum", None)
        scip_cons: dict[int, Any] = {}
        for eq in problem.equations:
            if eq.sense == EqSense.FREE:
                continue
            if eq.is_linear and eq.nl_node is None:
                if eq.nl_eval is not None:
                    raise SolverError(
                        f"SCIP adapter requires symbolic expression trees (nl_node) for equation {eq.full_name}"
                    )
                eff_rhs = 0.0 if (obj_shift_row is not None and eq.row == obj_shift_row) else float(eq.rhs)
                const_acc = 0.0
                terms = []
                for col, coef in eq.linear_coeffs.items():
                    c = float(coef)
                    if c == 0.0:
                        continue
                    if col in fixed_values:
                        const_acc += c * fixed_values[col]
                    else:
                        terms.append(c * scip_vars[col])
                if not terms:
                    if not _check_constant_constraint(const_acc, eff_rhs, eq.sense):
                        infeas_mstat = (
                            (ModelStatus.INTEGER_INFEASIBLE if is_discrete else ModelStatus.INFEASIBLE)
                            if problem.problem_type in _LINEAR_TYPES
                            else ModelStatus.LOCALLY_INFEASIBLE
                        )
                        return SolveResult(
                            solver_name=self.name,
                            solve_status=SolveStatus.NORMAL_COMPLETION,
                            model_status=infeas_mstat,
                            solve_time=time.perf_counter() - t0,
                            message=f"Constant equation {eq.full_name} is infeasible",
                        )
                    continue
                lhs_expr = quicksum(terms) if quicksum is not None else sum(terms[1:], terms[0])
                rhs_val = eff_rhs - const_acc
            else:
                if eq.nl_node is None:
                    raise SolverError(
                        f"SCIP adapter requires symbolic expression trees (nl_node) for nonlinear equation {eq.full_name}"
                    )
                lhs_expr = _translate_nl_expr(eq.nl_node, scip_vars, pyscipopt, fixed_values)
                rhs_val = 0.0
                if _is_const(lhs_expr):
                    if not _check_constant_constraint(float(lhs_expr), 0.0, eq.sense):
                        infeas_mstat = (
                            (ModelStatus.INTEGER_INFEASIBLE if is_discrete else ModelStatus.INFEASIBLE)
                            if problem.problem_type in _LINEAR_TYPES
                            else ModelStatus.LOCALLY_INFEASIBLE
                        )
                        return SolveResult(
                            solver_name=self.name,
                            solve_status=SolveStatus.NORMAL_COMPLETION,
                            model_status=infeas_mstat,
                            solve_time=time.perf_counter() - t0,
                            message=f"Constant equation {eq.full_name} is infeasible",
                        )
                    continue

            if eq.sense == EqSense.EQ:
                cons = model.addCons(lhs_expr == rhs_val, name=eq.lp_name)
            elif eq.sense == EqSense.LE:
                cons = model.addCons(lhs_expr <= rhs_val, name=eq.lp_name)
            else:
                cons = model.addCons(lhs_expr >= rhs_val, name=eq.lp_name)
            scip_cons[eq.row] = cons

        taken = False
        try:
            if hasattr(model, "optimizeNogil"):
                # SCIP's own handler of Ctrl-C prints, which can crash if it interrupts malloc
                _set_param_safe(model, "setBoolParam", "misc/catchctrlc", False)
                # In stage 8, SCIP_STAGE_INITSOLVE, it refuses to stop, and prints that
                interruptible(model.optimizeNogil, stop=lambda: model.getStage() == 8 or model.interruptSolve())
            else:  # PySCIPOpt before 5.5 lets nothing else run
                model.optimize()
                taken = model.getStatus() == "userinterrupt"  # SCIP took Ctrl-C for itself
        except Exception as exc:
            raise SolverError(f"SCIP optimization failed: {exc}") from exc
        if taken:
            signal.raise_signal(signal.SIGINT)
            raise KeyboardInterrupt  # in another thread, or if the handler of the caller goes on: there is no result

        return _interpret_scip_result(
            problem=problem,
            model=model,
            scip_vars=scip_vars,
            scip_cons=scip_cons,
            elapsed=time.perf_counter() - t0,
            solver_name=self.name,
            is_pure_lp=is_pure_lp,
            obj_shift=obj_shift,
        )
