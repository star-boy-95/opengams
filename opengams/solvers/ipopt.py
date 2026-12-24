"""Optional IPOPT adapter (via cyipopt) for NLP, QCP, DNLP and CNS models."""

from __future__ import annotations

import importlib.util
import math
import time
from typing import Any

from opengams.errors import EvaluationError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    verify_primal_feasibility,
)
from opengams.solvers.base import SolverBackend

# Ipopt ApplicationReturnStatus -> (solve status, model status) when no solution is certified
_FAILURES = {
    1: (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL),  # acceptable level only
    2: (SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE),
    4: (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN),  # diverging iterates prove nothing
    5: (SolveStatus.RESOURCE_INTERRUPT, ModelStatus.ERROR_UNKNOWN),  # stopped by our reslim check
    -1: (SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN),
    -10: (SolveStatus.CAPABILITY_PROBLEM, ModelStatus.NO_SOLUTION),  # more equality rows than free variables
    -13: (SolveStatus.EVALUATION_ERROR, ModelStatus.ERROR_UNKNOWN),
}


def _equation_level(eq: EquationIR, x: list[float]) -> float:
    try:
        return eq.eval_residual(x)[0] + eq.rhs
    except EvaluationError:
        return math.nan  # only reachable for =n= rows, which may be undefined at the solution


class IPOPTSolver(SolverBackend):
    name = "ipopt"
    description = "IPOPT interior-point solver with exact sparse derivatives (optional: pip install opengams[ipopt])"
    supported_types = (ProblemType.NLP, ProblemType.QCP, ProblemType.DNLP, ProblemType.CNS)
    is_builtin = False

    def is_available(self) -> bool:
        return all(importlib.util.find_spec(mod) is not None for mod in ("cyipopt", "numpy"))

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        import cyipopt
        import numpy as np

        from opengams.solvers.nlsystem import CompiledNLSystem

        t0 = time.perf_counter()
        for v in problem.variables:
            if v.lower > v.upper:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.LOCALLY_INFEASIBLE,
                    message=f"Conflicting variable bounds on {v.full_name}: [{v.lower}, {v.upper}]",
                )

        deadline = t0 + float(problem.options.get("reslim", 60.0))  # type: ignore[arg-type]
        system = CompiledNLSystem(problem)
        iterations = 0

        class Callbacks:
            objective = staticmethod(system.objective)
            gradient = staticmethod(system.gradient)
            constraints = staticmethod(system.constraints)
            jacobian = staticmethod(system.jacobian)

            def jacobianstructure(self) -> Any:
                return system.jac_rows, system.jac_cols

            def hessianstructure(self) -> Any:
                return system.hess_rows, system.hess_cols

            def hessian(self, x: Any, lam: Any, obj_factor: float) -> Any:
                return system.hessian(x, lam)

            def intermediate(self, alg_mod: int, iter_count: int, *_: Any) -> bool:
                nonlocal iterations
                iterations = iter_count
                return time.perf_counter() < deadline

        senses = [eq.sense for eq in system.rows]
        nlp = cyipopt.Problem(
            n=system.n,
            m=system.m,
            problem_obj=Callbacks(),
            lb=np.array([v.lower for v in problem.variables]),
            ub=np.array([v.upper for v in problem.variables]),
            cl=np.array([-math.inf if s == EqSense.LE else 0.0 for s in senses]),
            cu=np.array([math.inf if s == EqSense.GE else 0.0 for s in senses]),
        )
        for key, val in {
            "print_level": 0,
            "sb": "yes",
            "max_iter": int(problem.options.get("iterlim", 100000)),  # type: ignore[call-overload]
            "tol": 1e-9,
            # The next three apply to the original, unscaled problem
            "constr_viol_tol": 1e-7,
            "dual_inf_tol": 1e-4,
            "compl_inf_tol": 1e-6,
            # GAMS/IPOPT defaults. Plain IPOPT relaxes bounds by 1e-8, which visibly shifts objectives that
            # are sensitive to their bounds, and accepts "acceptable level" points.
            "bound_relax_factor": 1e-10,
            "acceptable_iter": 0,
            "check_derivatives_for_naninf": "yes",
        }.items():
            nlp.add_option(key, val)
        x_opt, info = nlp.solve(np.array([v.initial for v in problem.variables]))
        nlp.close()

        x = x_opt.tolist()
        status = int(info["status"])
        raw_msg = info["status_msg"]
        message = f"IPOPT: {raw_msg.decode() if isinstance(raw_msg, bytes) else raw_msg}"

        is_cns = problem.problem_type == ProblemType.CNS
        # A CNS is solved exactly when its residuals vanish, however IPOPT chose to stop
        certified = is_cns or status == 0
        if certified:
            feasible, max_viol, why = verify_primal_feasibility(problem, x, feas_tol=1e-6)
            if not feasible:
                certified = False
                message += f"; original-equation check failed (max violation={max_viol:.3e}): {why}"
        if certified:
            solve_status = SolveStatus.NORMAL_COMPLETION
            model_status = ModelStatus.SOLVED if is_cns else ModelStatus.LOCALLY_OPTIMAL
        else:
            solve_status, model_status = _FAILURES.get(
                status, (SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN)
            )

        result = SolveResult(
            solver_name=self.name,
            solve_status=solve_status,
            model_status=model_status,
            iterations=iterations,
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
                for eq, lam in zip(system.rows, info["mult_g"].tolist()):
                    result.duals[eq.row] = -sign * lam
                result.reduced_costs = (sign * (info["mult_x_L"] - info["mult_x_U"])).tolist()
        result.solve_time = time.perf_counter() - t0
        return result
