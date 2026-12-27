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
    VariableIR,
    VarType,
    verify_primal_feasibility,
)
from opengams.solvers.base import SolverBackend
from opengams.solvers.duality import _Claim, is_unproven
from opengams.solvers.simplex import SimplexLPSolver


INT_TOL = 1e-6
STRICT_INT_TOL = 1e-12
BRANCH_EPS = 1e-14
OPT_PROOF_TOL = 1e-9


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
        # For a gap below the defaults, nothing is integral or within its bounds only because of rounding
        is_strict = optca < 1e-9 or optcr < 1e-6

        is_min = problem.sense == ObjSense.MIN
        sense_sign = 1.0 if is_min else -1.0

        discrete_cols = [
            v.col for v in problem.variables
            if v.var_type in (VarType.BINARY, VarType.INTEGER)
        ]

        # Validate & tighten variable bounds upfront (especially discrete integer/binary domains)
        base_bounds: dict[int, tuple[float, float]] = {}
        cut_off = False  # whether strict bounds exclude integers that are only off by rounding
        for v in problem.variables:
            lo, up = v.lower, v.upper
            if v.var_type in (VarType.BINARY, VarType.INTEGER):
                if v.var_type == VarType.BINARY:
                    lo = max(lo, 0.0)
                    up = min(up, 1.0)
                int_lo = float(math.ceil(lo - 1e-9)) if math.isfinite(lo) else lo
                int_up = float(math.floor(up + 1e-9)) if math.isfinite(up) else up
                if is_strict and (int_lo < lo or int_up > up):
                    cut_off = True
                    int_lo, int_up = float(math.ceil(lo)) if math.isfinite(lo) else lo, float(math.floor(up)) if math.isfinite(up) else up
                if math.isfinite(int_lo) and math.isfinite(int_up) and int_lo > int_up:
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.TERMINATED_BY_SOLVER if cut_off else SolveStatus.NORMAL_COMPLETION,
                        model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL if cut_off else ModelStatus.INTEGER_INFEASIBLE,
                        iterations=0,
                        nodes=0,
                        solve_time=time.perf_counter() - t0,
                        message=f"Conflicting discrete bounds on {v.full_name}: [{v.lower}, {v.upper}]",
                    )
                base_bounds[v.col] = (int_lo, int_up)
            else:
                if math.isfinite(lo) and math.isfinite(up) and lo > up + 1e-7:
                    return SolveResult(
                        solver_name=self.name,
                        solve_status=SolveStatus.NORMAL_COMPLETION,
                        model_status=ModelStatus.INTEGER_INFEASIBLE,
                        iterations=0,
                        nodes=0,
                        solve_time=time.perf_counter() - t0,
                        message=f"Conflicting bounds on {v.full_name}: [{lo}, {up}]",
                    )
                base_bounds[v.col] = (lo, up)

        # If no discrete variables, solve directly as LP
        if not discrete_cols:
            res = self.lp_solver.solve(problem)
            res.solver_name = self.name
            return res

        def solve_node(bounds_override: dict[int, tuple[float, float]]) -> SolveResult:
            vars_copy = []
            for v in problem.variables:
                lo, up = bounds_override.get(v.col, (v.lower, v.upper))
                vc = copy.copy(v)
                vc.lower = lo
                vc.upper = up
                vars_copy.append(vc)
            rem_time = max(0.0, reslim - (time.perf_counter() - t0))
            sub_opts = dict(problem.options)
            sub_opts["reslim"] = rem_time
            sub_prob = OptimizationProblem(
                model_name=problem.model_name,
                problem_type=ProblemType.LP,
                sense=problem.sense,
                objective_var=problem.objective_var,
                objective_col=problem.objective_col,
                variables=vars_copy,
                equations=problem.equations,
                options=sub_opts,
            )
            return self.lp_solver.solve(sub_prob)

        claim = _Claim(problem, SolveResult(self.name, SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION), self.lp_solver.solve)

        def _keeps_rows(primal: list[float]) -> bool:
            """Within the usual tolerance, but n = 1000 does not keep n =g= 1000.0000005."""
            return verify_primal_feasibility(problem, primal, feas_tol=1e-6, int_tol=1e-7, check_integrality=True)[0] and claim.fits(primal, 1e-6)

        def _proof_tol(value: float) -> float:
            """The gap that still counts as none."""
            return min(OPT_PROOF_TOL, max(optca, optcr * abs(value)))

        def _most_fractional(
            primal: list[float],
            bounds: dict[int, tuple[float, float]],
            tol: float = INT_TOL,
        ) -> Optional[tuple[int, float]]:
            best_col = None
            best_score = -1.0
            for c in discrete_cols:
                val = primal[c]
                frac = abs(val - round(val))
                if frac > tol:
                    lo, up = bounds[c]
                    fl = float(math.floor(val))
                    cl = float(math.ceil(val))
                    # Only branch if at least one child strictly tightens the current node bounds
                    can_left = fl >= lo - 1e-12 and fl < up - 1e-12
                    can_right = cl <= up + 1e-12 and cl > lo + 1e-12
                    if not (can_left or can_right):
                        continue
                    # For normal fractionality (> INT_TOL), prefer closest to 0.5;
                    # for tiny Big-M leakage (<= INT_TOL), prefer largest fractionality.
                    score = (0.5 - abs(frac - 0.5)) if tol >= INT_TOL else frac
                    if best_col is None or score > best_score:
                        best_score = score
                        best_col = c
            if best_col is None:
                return None
            return best_col, primal[best_col]

        total_iters = 0
        nodes_explored = 0
        best_incumbent_obj = float("inf")  # in minimization space
        best_result: Optional[SolveResult] = None
        # Integers that are only off by rounding are not in the search. They violate a bound, so its bound holds, but
        # the result does not count as proven
        had_interrupted_node = cut_off
        interrupted_solve_status: Optional[SolveStatus] = SolveStatus.TERMINATED_BY_SOLVER if cut_off else None
        min_unresolved_bound = float("inf")
        min_pruned_by_tol_bound = float("inf")
        pruned_by_tol = False

        def _record_interrupted(sstat: SolveStatus, bound_val: float) -> None:
            nonlocal had_interrupted_node, interrupted_solve_status, min_unresolved_bound
            had_interrupted_node = True
            if interrupted_solve_status is None or sstat == SolveStatus.RESOURCE_INTERRUPT:
                interrupted_solve_status = sstat
            if bound_val < min_unresolved_bound:
                min_unresolved_bound = bound_val

        def _branch_anyway(primal: list[float], bounds: dict[int, tuple[float, float]]) -> Optional[tuple[int, float]]:
            """The most fractional variable, or if all values only look integral, one that can still take others."""
            branch = _most_fractional(primal, bounds, tol=BRANCH_EPS)
            if branch is None and is_strict:
                branch = next(((c, float(round(primal[c]))) for c in discrete_cols if bounds[c][0] < bounds[c][1]), None)
            return branch

        def _fix_and_verify(
            node_bounds: dict[int, tuple[float, float]],
            lp_res: SolveResult,
            node_obj: float,
        ) -> tuple[Optional[SolveResult], Optional[tuple[int, float]]]:
            """Verify an integer-candidate LP relaxation by fixing discrete variables and re-solving.

            Returns (verified_result_or_None, branch_var_or_None).
            Prevents Big-M feasibility leakage (e.g., 2e6*x >= 1 with relaxation x = 5e-7).
            """
            nonlocal total_iters

            max_frac = 0.0
            for c in discrete_cols:
                frac = abs(lp_res.primal[c] - round(lp_res.primal[c]))
                if frac > max_frac:
                    max_frac = frac

            # Build fixed-integer bounds
            fixed_bounds = dict(node_bounds)
            snapped = list(lp_res.primal)
            for c in discrete_cols:
                lo, up = node_bounds[c]
                rv = float(round(lp_res.primal[c]))
                if math.isfinite(lo) and rv < lo:
                    rv = lo
                if math.isfinite(up) and rv > up:
                    rv = up
                fixed_bounds[c] = (rv, rv)
                snapped[c] = rv

            # If already exact integer within STRICT_INT_TOL, check feasibility directly first. Not for a small gap:
            # 1 - 1e-17 is 1 in floats, but the binary x of x + y <= 1 with y >= 1e-17 can only be 0
            if max_frac <= STRICT_INT_TOL and not is_strict:
                if _keeps_rows(snapped):
                    cand = copy.copy(lp_res)
                    cand.primal = snapped
                    return cand, None

            # Re-solve continuous LP with discrete variables fixed to rounded integers
            fixed_res = solve_node(fixed_bounds)
            total_iters += fixed_res.iterations

            if fixed_res.solve_status in (
                SolveStatus.ITERATION_INTERRUPT,
                SolveStatus.RESOURCE_INTERRUPT,
            ):
                _record_interrupted(fixed_res.solve_status, node_obj)
                branch = _branch_anyway(lp_res.primal, node_bounds)
                return None, branch

            if fixed_res.is_optimal and fixed_res.objective_value is not None:
                fixed_primal = list(fixed_res.primal)
                for c in discrete_cols:
                    fixed_primal[c] = float(round(fixed_primal[c]))
                if _keeps_rows(fixed_primal):
                    fixed_res.primal = fixed_primal
                    fixed_obj = sense_sign * fixed_res.objective_value
                    # If rounding worsened the objective relative to node relaxation AND
                    # some discrete variable had tiny fractionality, we MUST still branch
                    # so we don't miss a strictly better integer solution (e.g. x=1 vs x=0)!
                    round_proof_tol = _proof_tol(fixed_obj)
                    branch = None
                    if fixed_obj > node_obj + round_proof_tol:
                        branch = _branch_anyway(lp_res.primal, node_bounds)
                    return fixed_res, branch

            # Fixing failed (infeasible or violated original constraints -> Big-M leakage!):
            # Branch on the discrete variable with the largest nonzero fractionality > BRANCH_EPS.
            branch = _branch_anyway(lp_res.primal, node_bounds)
            if branch is None:
                # Could not fix AND could not branch -> conservatively mark unresolved
                _record_interrupted(SolveStatus.TERMINATED_BY_SOLVER, node_obj)
            return None, branch

        # Solve root LP relaxation
        root_res = solve_node(base_bounds)
        total_iters += root_res.iterations
        nodes_explored = 1

        if root_res.solve_status in (
            SolveStatus.ITERATION_INTERRUPT,
            SolveStatus.RESOURCE_INTERRUPT,
        ):
            return SolveResult(
                solver_name=self.name,
                solve_status=root_res.solve_status,
                model_status=ModelStatus.NO_SOLUTION,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=time.perf_counter() - t0,
                message=f"Root LP relaxation interrupted: {root_res.message}",
            )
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
            # An unbounded LP relaxation does NOT prove the MIP is unbounded if no integer
            # feasible solution exists (e.g. max x + y, x binary, y >= 0, 2*x = 1).
            # Run a zero-objective feasibility MIP to distinguish INTEGER_INFEASIBLE vs UNBOUNDED.
            rem_time = max(0.0, reslim - (time.perf_counter() - t0))
            dummy_col = len(problem.variables)
            feas_vars = [copy.copy(v) for v in problem.variables]
            feas_vars.append(
                VariableIR(
                    col=dummy_col,
                    symbol="__feas_obj__",
                    indices=(),
                    var_type=VarType.FREE,
                    lower=0.0,
                    upper=0.0,
                    initial=0.0,
                )
            )
            feas_opts = dict(problem.options)
            feas_opts["optcr"] = 0.0
            feas_opts["optca"] = 0.0
            feas_opts["nodlim"] = min(nodlim, 5000)
            feas_opts["reslim"] = rem_time
            feas_prob = OptimizationProblem(
                model_name=f"{problem.model_name}__feas",
                problem_type=ProblemType.MIP,
                sense=ObjSense.MIN,
                objective_var="__feas_obj__",
                objective_col=dummy_col,
                variables=feas_vars,
                equations=problem.equations,
                options=feas_opts,
            )
            feas_res = self.solve(feas_prob)
            total_iters += feas_res.iterations
            nodes_explored += feas_res.nodes
            elapsed = time.perf_counter() - t0

            if feas_res.model_status == ModelStatus.INTEGER_INFEASIBLE:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.INTEGER_INFEASIBLE,
                    iterations=total_iters,
                    nodes=nodes_explored,
                    solve_time=elapsed,
                    message="Root LP relaxation is unbounded, but no feasible integer solution exists",
                )
            if feas_res.has_feasible_solution and _Claim(problem, feas_res, self.lp_solver.solve).snapped(feas_res.primal[:-1]) is None:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.TERMINATED_BY_SOLVER,
                    model_status=ModelStatus.INTERMEDIATE_NONOPTIMAL,
                    iterations=total_iters,
                    nodes=nodes_explored,
                    solve_time=elapsed,
                    message="The LP relaxation is unbounded, but integer points are only feasible within tolerances",
                )
            if feas_res.has_feasible_solution:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.NORMAL_COMPLETION,
                    model_status=ModelStatus.UNBOUNDED,
                    iterations=total_iters,
                    nodes=nodes_explored,
                    solve_time=elapsed,
                    message=f"MIP is unbounded (unbounded LP relaxation with verified feasible integer point): {root_res.message}",
                )
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.RESOURCE_INTERRUPT,
                model_status=ModelStatus.NO_SOLUTION,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=elapsed,
                message=f"Root LP relaxation is unbounded and integer feasibility could not be determined: {feas_res.message}",
            )
        if not root_res.is_optimal or root_res.objective_value is None:
            return SolveResult(
                solver_name=self.name,
                solve_status=root_res.solve_status,
                model_status=root_res.model_status if is_unproven(root_res) else ModelStatus.NO_SOLUTION,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=time.perf_counter() - t0,
                message=root_res.message,
            )

        root_bound = sense_sign * root_res.objective_value

        # Priority queue of open nodes ordered by best relaxation bound
        heap: list[_BBNode] = []
        next_node_id = 1

        def _enqueue_children(
            parent_bounds: dict[int, tuple[float, float]],
            branch_col: int,
            branch_val: float,
            parent_bound: float,
        ) -> None:
            nonlocal next_node_id
            lo, up = parent_bounds[branch_col]
            fl = float(math.floor(branch_val))
            cl = float(math.ceil(branch_val))
            if fl == cl:  # it only looks integral: the value itself, and what is on both sides
                for low, high in ((lo, fl - 1.0), (fl, fl), (fl + 1.0, up)):
                    if low <= high and (low, high) != (lo, up):
                        heapq.heappush(heap, _BBNode(parent_bound, next_node_id, {**parent_bounds, branch_col: (low, high)}))
                        next_node_id += 1
                return
            if fl >= lo - 1e-12 and fl < up - 1e-12:
                b_left = dict(parent_bounds)
                b_left[branch_col] = (lo, min(up, fl))
                heapq.heappush(heap, _BBNode(parent_bound, next_node_id, b_left))
                next_node_id += 1
            if cl <= up + 1e-12 and cl > lo + 1e-12:
                b_right = dict(parent_bounds)
                b_right[branch_col] = (max(lo, cl), up)
                heapq.heappush(heap, _BBNode(parent_bound, next_node_id, b_right))
                next_node_id += 1

        frac_root = _most_fractional(root_res.primal, base_bounds, tol=INT_TOL)
        if frac_root is None:
            verified_root, root_branch = _fix_and_verify(base_bounds, root_res, root_bound)
            if verified_root is not None and verified_root.objective_value is not None:
                best_incumbent_obj = sense_sign * verified_root.objective_value
                best_result = verified_root
            if root_branch is not None:
                _enqueue_children(base_bounds, root_branch[0], root_branch[1], root_bound)
        else:
            _enqueue_children(base_bounds, frac_root[0], frac_root[1], root_bound)


        hit_limit = False

        while heap:
            if nodes_explored >= nodlim or (time.perf_counter() - t0) >= reslim:
                hit_limit = True
                break

            node = heapq.heappop(heap)

            # Bound pruning with optcr / optca
            if best_result is not None:
                eff_proof = _proof_tol(best_incumbent_obj)
                if node.priority >= best_incumbent_obj - eff_proof:
                    # Strictly fathomed: all remaining nodes in min-heap have priority >= node.priority
                    heap.clear()
                    break
                gap_abs = best_incumbent_obj - node.priority
                gap_rel = gap_abs / max(1.0, abs(best_incumbent_obj))
                if (optca > 0.0 and gap_abs <= optca) or (optcr > 0.0 and gap_rel <= optcr):
                    # Pruned due to positive optimality gap tolerance: track true global lower bound
                    min_pruned_by_tol_bound = min(min_pruned_by_tol_bound, node.priority)
                    pruned_by_tol = True
                    heap.clear()
                    break

            res = solve_node(node.bounds)
            nodes_explored += 1
            total_iters += res.iterations

            if res.solve_status in (
                SolveStatus.ITERATION_INTERRUPT,
                SolveStatus.RESOURCE_INTERRUPT,
            ):
                _record_interrupted(res.solve_status, node.priority)
                continue

            if res.model_status == ModelStatus.INFEASIBLE:
                continue

            if not res.is_optimal or res.objective_value is None:
                _record_interrupted(res.solve_status, node.priority)
                continue

            node_obj = sense_sign * res.objective_value
            if best_result is not None:
                eff_proof = _proof_tol(best_incumbent_obj)
                if node_obj >= best_incumbent_obj - eff_proof:
                    continue
                gap_abs = best_incumbent_obj - node_obj
                gap_rel = gap_abs / max(1.0, abs(best_incumbent_obj))
                if (optca > 0.0 and gap_abs <= optca) or (optcr > 0.0 and gap_rel <= optcr):
                    min_pruned_by_tol_bound = min(min_pruned_by_tol_bound, node_obj)
                    pruned_by_tol = True
                    continue

            frac = _most_fractional(res.primal, node.bounds, tol=INT_TOL)
            if frac is None:
                verified_res, branch = _fix_and_verify(node.bounds, res, node_obj)
                if verified_res is not None and verified_res.objective_value is not None:
                    fixed_obj = sense_sign * verified_res.objective_value
                    if best_result is None:
                        best_incumbent_obj = fixed_obj
                        best_result = verified_res
                    else:
                        imp_tol = min(1e-12, _proof_tol(best_incumbent_obj))
                        if fixed_obj < best_incumbent_obj - imp_tol:
                            best_incumbent_obj = fixed_obj
                            best_result = verified_res
                if branch is not None:
                    _enqueue_children(node.bounds, branch[0], branch[1], node_obj)
            else:
                _enqueue_children(node.bounds, frac[0], frac[1], node_obj)

        elapsed = time.perf_counter() - t0
        if best_result is None:
            if hit_limit:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=SolveStatus.RESOURCE_INTERRUPT,
                    model_status=ModelStatus.NO_SOLUTION,
                    iterations=total_iters,
                    nodes=nodes_explored,
                    solve_time=elapsed,
                    message="Node/time limit reached before finding integer solution",
                )
            if had_interrupted_node:
                return SolveResult(
                    solver_name=self.name,
                    solve_status=interrupted_solve_status or SolveStatus.ITERATION_INTERRUPT,
                    model_status=ModelStatus.NO_SOLUTION,
                    iterations=total_iters,
                    nodes=nodes_explored,
                    solve_time=elapsed,
                    message="Search incomplete due to interrupted node LP relaxation(s); no integer solution found",
                )
            return SolveResult(
                solver_name=self.name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.INTEGER_INFEASIBLE,
                iterations=total_iters,
                nodes=nodes_explored,
                solve_time=elapsed,
                message="No feasible integer solution exists",
            )

        # Compute true global lower bound across ALL remaining, tol-pruned, and interrupted nodes
        open_bound = heap[0].priority if heap else float("inf")
        true_bound = min(best_incumbent_obj, open_bound, min_pruned_by_tol_bound, min_unresolved_bound)

        gap_abs = max(0.0, best_incumbent_obj - true_bound)
        mip_gap = gap_abs / max(1.0, abs(best_incumbent_obj))

        # Return OPTIMAL ONLY when absolute gap is proven within OPT_PROOF_TOL (1e-9)
        # (never overwrite a positive absolute gap like 0.6 on a 1e10 offset to OPTIMAL / gap=0!).
        proven_optimal = (
            not hit_limit
            and not had_interrupted_node
            and not heap
            and gap_abs <= _proof_tol(best_incumbent_obj)
        )

        if proven_optimal:
            mip_gap = 0.0
            mstat = ModelStatus.OPTIMAL
            sstat = SolveStatus.NORMAL_COMPLETION
            msg = f"Optimal MIP solution found ({nodes_explored} nodes)"
        else:
            mstat = ModelStatus.INTEGER_SOLUTION
            if hit_limit:
                sstat = SolveStatus.RESOURCE_INTERRUPT
                msg = f"Feasible integer solution found at node/time limit (gap={mip_gap:.4%}, abs_gap={gap_abs:.3e}, {nodes_explored} nodes)"
            elif had_interrupted_node:
                sstat = interrupted_solve_status or SolveStatus.ITERATION_INTERRUPT
                msg = f"Feasible integer solution found with interrupted node(s) (gap={mip_gap:.4%}, abs_gap={gap_abs:.3e}, {nodes_explored} nodes)"
            elif pruned_by_tol or gap_abs > _proof_tol(best_incumbent_obj):
                sstat = SolveStatus.NORMAL_COMPLETION
                msg = f"Feasible integer solution within optcr/optca tolerance (gap={mip_gap:.4%}, abs_gap={gap_abs:.3e}, {nodes_explored} nodes)"
            else:
                sstat = SolveStatus.NORMAL_COMPLETION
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
            best_bound=sense_sign * true_bound,
            message=msg,
        )
