"""Pure-Python Branch-and-Bound Mixed-Integer Linear Programming (MIP) solver."""

from __future__ import annotations

import copy
import heapq
import math
import time
from dataclasses import dataclass, field
from typing import Optional

from opengams.ir import (
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VarType,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.simplex import SimplexLPSolver


INT_TOL = 1e-6


@dataclass(order=True)
class _BBNode:
    priority: float  # best-bound priority (minimization sense)
    node_id: int
    bounds: dict[int, tuple[float, float]] = field(compare=False)


class BranchAndBoundMIPSolver(SolverBackend):
    name = "bnb"
    description = "Built-in pure-Python Branch-and-Bound MIP solver (LP-relaxation via Simplex)"
    supported_types = (ProblemType.MIP,)
    is_builtin = True

    def __init__(self, lp_solver: Optional[SolverBackend] = None) -> None:
        self.lp_solver = lp_solver or SimplexLPSolver()

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        t0 = time.perf_counter()
        optcr = float(problem.options.get("optcr", 1e-6))
        optca = float(problem.options.get("optca", 1e-9))
        nodlim = int(problem.options.get("nodlim", 10000))
        reslim = float(problem.options.get("reslim", 60.0))

        is_min = problem.sense == ObjSense.MIN
        sense_sign = 1.0 if is_min else -1.0

        discrete_cols = [
            v.col for v in problem.variables
            if v.var_type in (VarType.BINARY, VarType.INTEGER)
        ]

        # If no discrete variables, solve directly as LP
        if not discrete_cols:
            res = self.lp_solver.solve(problem)
            res.solver_name = self.name
            return res

        # Base bounds for discrete variables
        base_bounds = {
            v.col: (v.lower, v.upper)
            for v in problem.variables
        }

        def solve_node(bounds_override: dict[int, tuple[float, float]]) -> SolveResult:
            # Shallow clone problem with updated variable bounds
            vars_copy = []
            for v in problem.variables:
                lo, up = bounds_override.get(v.col, (v.lower, v.upper))
                vc = copy.copy(v)
                vc.lower = lo
                vc.upper = up
                vars_copy.append(vc)
            sub_prob = OptimizationProblem(
                model_name=problem.model_name,
                problem_type=ProblemType.LP,
                sense=problem.sense,
                objective_var=problem.objective_var,
                objective_col=problem.objective_col,
                variables=vars_copy,
                equations=problem.equations,
                options=problem.options,
            )
            return self.lp_solver.solve(sub_prob)

        # Solve root LP relaxation
        root_res = solve_node(base_bounds)
        total_iters = root_res.iterations
        nodes_explored = 1

        if root_res.model_status == ModelStatus.INFEASIBLE:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.INTEGER_INFEASIBLE,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=time.perf_counter() - t0,
                message="Root LP relaxation is infeasible",
            )
        if root_res.model_status == ModelStatus.UNBOUNDED:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.UNBOUNDED,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=time.perf_counter() - t0,
                message="Root LP relaxation is unbounded",
            )
        if not root_res.is_optimal or root_res.objective_value is None:
            return SolveResult(
                solver_name=self.name,
                solve_status=root_res.solve_status,
                model_status=root_res.model_status,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=time.perf_counter() - t0,
                message=root_res.message,
            )

        best_incumbent_obj = float("inf")  # in minimization space
        best_result: Optional[SolveResult] = None

        def _most_fractional(primal: list[float]) -> Optional[tuple[int, float]]:
            best_col = None
            best_dist = 0.0
            for c in discrete_cols:
                val = primal[c]
                frac = abs(val - round(val))
                if frac > INT_TOL:
                    # Prefer closest to 0.5 (most fractional)
                    dist_from_half = 0.5 - abs(frac - 0.5)
                    if best_col is None or dist_from_half > best_dist:
                        best_dist = dist_from_half
                        best_col = c
            if best_col is None:
                return None
            return best_col, primal[best_col]

        frac_root = _most_fractional(root_res.primal)
        if frac_root is None:
            # Root LP is already integer feasible!
            primal = list(root_res.primal)
            for c in discrete_cols:
                primal[c] = float(round(primal[c]))
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.OPTIMAL,
                objective_value=root_res.objective_value,
                primal=primal,
                reduced_costs=root_res.reduced_costs,
                equation_levels=root_res.equation_levels,
                duals=root_res.duals,
                iterations=total_iters,
                nodes=1,
                solve_time=time.perf_counter() - t0,
                mip_gap=0.0,
                message="Optimal integer solution found at root",
            )

        # Priority queue of open nodes ordered by best relaxation bound
        heap: list[_BBNode] = []
        next_node_id = 1
        root_bound = sense_sign * root_res.objective_value

        def _enqueue_children(
            parent_bounds: dict[int, tuple[float, float]],
            branch_col: int,
            branch_val: float,
            parent_bound: float,
        ) -> None:
            nonlocal next_node_id
            lo, up = parent_bounds[branch_col]
            fl = math.floor(branch_val)
            cl = math.ceil(branch_val)
            if fl >= lo - 1e-12:
                b_left = dict(parent_bounds)
                b_left[branch_col] = (lo, min(up, float(fl)))
                heapq.heappush(heap, _BBNode(parent_bound, next_node_id, b_left))
                next_node_id += 1
            if cl <= up + 1e-12:
                b_right = dict(parent_bounds)
                b_right[branch_col] = (max(lo, float(cl)), up)
                heapq.heappush(heap, _BBNode(parent_bound, next_node_id, b_right))
                next_node_id += 1

        _enqueue_children(base_bounds, frac_root[0], frac_root[1], root_bound)

        hit_limit = False
        best_global_bound = root_bound

        while heap:
            if nodes_explored >= nodlim or (time.perf_counter() - t0) >= reslim:
                hit_limit = True
                break

            node = heapq.heappop(heap)
            best_global_bound = node.priority

            # Bound pruning with optcr / optca
            if best_result is not None:
                gap_abs = best_incumbent_obj - node.priority
                gap_rel = gap_abs / max(1.0, abs(best_incumbent_obj))
                if gap_abs <= optca or gap_rel <= optcr:
                    # All remaining nodes in min-heap have priority >= node.priority -> done!
                    break

            res = solve_node(node.bounds)
            nodes_explored += 1
            total_iters += res.iterations

            if not res.is_optimal or res.objective_value is None:
                continue

            node_obj = sense_sign * res.objective_value
            if best_result is not None:
                gap_abs = best_incumbent_obj - node_obj
                gap_rel = gap_abs / max(1.0, abs(best_incumbent_obj))
                if gap_abs <= optca or gap_rel <= optcr:
                    continue

            frac = _most_fractional(res.primal)
            if frac is None:
                if node_obj < best_incumbent_obj - 1e-12:
                    best_incumbent_obj = node_obj
                    primal = list(res.primal)
                    for c in discrete_cols:
                        primal[c] = float(round(primal[c]))
                    res.primal = primal
                    best_result = res
            else:
                _enqueue_children(node.bounds, frac[0], frac[1], node_obj)

        elapsed = time.perf_counter() - t0
        if best_result is None:
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.RESOURCE_INTERRUPT if hit_limit else SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.NO_SOLUTION if hit_limit else ModelStatus.INTEGER_INFEASIBLE,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=elapsed,
                message="Node/time limit reached before finding integer solution" if hit_limit else "No feasible integer solution exists",
            )

        if not heap or not hit_limit:
            mip_gap = 0.0
            mstat = ModelStatus.OPTIMAL
            sstat = SolveStatus.NORMAL_COMPLETION
            msg = f"Optimal MIP solution found ({nodes_explored} nodes)"
        else:
            gap_abs = max(0.0, best_incumbent_obj - best_global_bound)
            mip_gap = gap_abs / max(1.0, abs(best_incumbent_obj))
            mstat = ModelStatus.INTEGER_SOLUTION
            sstat = SolveStatus.RESOURCE_INTERRUPT
            msg = f"Feasible integer solution found (gap={mip_gap:.4%}, {nodes_explored} nodes)"

        return SolveResult(
            solver_name=self.name,
            solve_status=sstat,
            model_status=mstat,
            objective_value=best_result.objective_value,
            primal=best_result.primal,
            reduced_costs=best_result.reduced_costs,
            equation_levels=best_result.equation_levels,
            duals=best_result.duals,
            iterations=total_iters,
            nodes=nodes_explored,
            solve_time=elapsed,
            mip_gap=mip_gap,
            message=msg,
        )
