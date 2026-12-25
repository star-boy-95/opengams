"""Tests for optional SCIP (pyscipopt) and Clarabel (clarabel + scipy) solver adapters.

Zero-dependency unit tests always run (verifying expression translation, conic/SOC compilation,
PSD convexity checks, option mapping, dual sign conventions, registry ordering, and soundness gates).
Live solver tests run automatically whenever pyscipopt and/or clarabel+scipy are installed (including CI).
"""

from __future__ import annotations

import math
import unittest
from types import SimpleNamespace
from unittest import mock

from opengams import run_gams
from opengams.api import Container, Equation, Model, Variable
from opengams.errors import SolverError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
    VarType,
)
from opengams.lang.ad import NLBinOp, NLConst, NLSmoothMin, NLUnaryOp, NLVar
from opengams.solvers.clarabel import (
    ClarabelSolver,
    _build_clarabel_cones,
    _configure_clarabel_settings,
    _interpret_clarabel_result,
    build_conic_spec,
    extract_quadratic_poly,
)
from opengams.solvers.registry import DEFAULT_REGISTRY, SolverRegistry
from opengams.solvers.scip import (
    SCIPSolver,
    _configure_scip_model,
    _interpret_scip_result,
    _translate_nl_expr,
)

HAS_SCIP = SCIPSolver().is_available()
HAS_CLARABEL = ClarabelSolver().is_available()

OPTIMAL = ModelStatus.OPTIMAL
INFEASIBLE = ModelStatus.INFEASIBLE
INT_INFEASIBLE = ModelStatus.INTEGER_INFEASIBLE
UNBOUNDED = ModelStatus.UNBOUNDED
UNDECIDED = ModelStatus.INTERMEDIATE_NONOPTIMAL
INTEGER_SOL = ModelStatus.INTEGER_SOLUTION


# ---------------------------------------------------------------------------
# Helpers for zero-dependency mocked expression & solver tests
# ---------------------------------------------------------------------------


class _FakeExpr:
    """Symbolic stand-in for PySCIPOpt Expr/Variable to verify AST translation."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return self.text

    def __neg__(self) -> _FakeExpr:
        return _FakeExpr(f"(-{self.text})")

    def __abs__(self) -> _FakeExpr:
        return _FakeExpr(f"abs({self.text})")

    def __add__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({self.text} + {other})")

    def __radd__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({other} + {self.text})")

    def __sub__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({self.text} - {other})")

    def __rsub__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({other} - {self.text})")

    def __mul__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({self.text} * {other})")

    def __rmul__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({other} * {self.text})")

    def __truediv__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({self.text} / {other})")

    def __rtruediv__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({other} / {self.text})")

    def __pow__(self, other: object) -> _FakeExpr:
        return _FakeExpr(f"({self.text} ** {other})")


_FAKE_SCIP_MOD = SimpleNamespace(
    sqrt=lambda x: _FakeExpr(f"sqrt({x})"),
    exp=lambda x: _FakeExpr(f"exp({x})"),
    log=lambda x: _FakeExpr(f"log({x})"),
    sin=lambda x: _FakeExpr(f"sin({x})"),
    cos=lambda x: _FakeExpr(f"cos({x})"),
    SCIP_PARAMSETTING=SimpleNamespace(OFF="OFF"),
)


def _simple_lp(sense: ObjSense = ObjSense.MIN) -> OptimizationProblem:
    """min/max z s.t. z =e= 2*x + 3*y; x + y =g= 4 (or =l= 4); x, y >= 0."""
    eq_sense = EqSense.GE if sense == ObjSense.MIN else EqSense.LE
    return OptimizationProblem(
        model_name="lp",
        problem_type=ProblemType.LP,
        sense=sense,
        objective_var="z",
        objective_col=0,
        variables=[
            VariableIR(0, "z", (), VarType.FREE, -math.inf, math.inf),
            VariableIR(1, "x", (), VarType.POSITIVE, 0.0, math.inf),
            VariableIR(2, "y", (), VarType.POSITIVE, 0.0, math.inf),
        ],
        equations=[
            EquationIR(0, "obj", (), EqSense.EQ, {0: 1.0, 1: -2.0, 2: -3.0}, 0.0),
            EquationIR(1, "c1", (), eq_sense, {1: 1.0, 2: 1.0}, 4.0),
        ],
    )


def _tiny_slope_unbounded_lp() -> OptimizationProblem:
    """1000*x - 1000.0000000001*y with x = y is unbounded below despite tiny slope."""
    return OptimizationProblem(
        model_name="tiny_slope",
        problem_type=ProblemType.LP,
        sense=ObjSense.MIN,
        objective_var="z",
        objective_col=0,
        variables=[
            VariableIR(0, "z", (), VarType.FREE, -math.inf, math.inf),
            VariableIR(1, "x", (), VarType.POSITIVE, 0.0, math.inf),
            VariableIR(2, "y", (), VarType.POSITIVE, 0.0, math.inf),
        ],
        equations=[
            EquationIR(0, "obj", (), EqSense.EQ, {0: 1.0, 1: -1000.0, 2: 1000.0000000001}, 0.0),
            EquationIR(1, "eq", (), EqSense.EQ, {1: 1.0, 2: -1.0}, 0.0),
        ],
    )


def _qcp_from_gams(src: str) -> OptimizationProblem:
    """Build an OptimizationProblem IR from GAMS source without solving."""
    captured: list[OptimizationProblem] = []

    def _capture(prob: OptimizationProblem, solver_name=None):
        captured.append(prob)
        return SolveResult("mock", SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION)

    with mock.patch.object(DEFAULT_REGISTRY, "solve", side_effect=_capture):
        run_gams(src)
    assert len(captured) == 1, f"Expected 1 problem, got {len(captured)}"
    return captured[0]


# ---------------------------------------------------------------------------
# Zero-Dependency Unit Tests: Registry & Ordering
# ---------------------------------------------------------------------------


class TestRegistryAndSelection(unittest.TestCase):
    def test_registry_lists_scip_and_clarabel(self):
        info = {entry["name"]: entry for entry in DEFAULT_REGISTRY.list_solvers()}
        self.assertIn("scip", info)
        self.assertIn("clarabel", info)
        self.assertFalse(info["scip"]["builtin"])
        self.assertFalse(info["clarabel"]["builtin"])
        self.assertEqual(
            set(info["scip"]["supported_types"]),
            {"LP", "RMIP", "MIP", "QCP", "RMIQCP", "MIQCP", "NLP", "RMINLP", "MINLP"},
        )
        self.assertEqual(set(info["clarabel"]["supported_types"]), {"LP", "RMIP", "QCP"})

    def test_default_selection_precedence(self):
        reg = SolverRegistry()
        lp = _simple_lp()
        mip = OptimizationProblem(
            "m", ProblemType.MIP, ObjSense.MIN, "z", 0,
            [VariableIR(0, "z", ()), VariableIR(1, "b", (), VarType.BINARY, 0.0, 1.0)],
            [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0, 1: -1.0}, 0.0)],
        )
        large_qcp = OptimizationProblem(
            "lq", ProblemType.QCP, ObjSense.MIN, "z", 0,
            [VariableIR(j, f"x{j}", ()) for j in range(505)],
            [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0}, 0.0)],
        )
        minlp = OptimizationProblem(
            "mn", ProblemType.MINLP, ObjSense.MIN, "z", 0,
            [VariableIR(0, "z", ()), VariableIR(1, "b", (), VarType.BINARY, 0.0, 1.0)],
            [EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1))))],
        )

        def _with_avail(avail_names: set[str]):
            return [
                mock.patch.object(b, "is_available", return_value=(b.is_builtin or name in avail_names))
                for name, b in reg._solvers.items()
            ]

        # LP: highs > scipy > scip > clarabel > simplex
        for avail, expected in (
            ({"highs", "scipy", "scip", "clarabel"}, "highs"),
            ({"scipy", "scip", "clarabel"}, "scipy"),
            ({"scip", "clarabel"}, "scip"),
            ({"clarabel"}, "clarabel"),
            (set(), "simplex"),
        ):
            patches = _with_avail(avail)
            for p in patches:
                p.start()
            try:
                self.assertEqual(reg.select_default(lp).name, expected)
            finally:
                for p in patches:
                    p.stop()

        # MIP: highs > scipy > scip > bnb
        for avail, expected in (
            ({"highs", "scipy", "scip"}, "highs"),
            ({"scipy", "scip"}, "scipy"),
            ({"scip", "clarabel"}, "scip"),
            ({"clarabel"}, "bnb"),
            (set(), "bnb"),
        ):
            patches = _with_avail(avail)
            for p in patches:
                p.start()
            try:
                self.assertEqual(reg.select_default(mip).name, expected)
            finally:
                for p in patches:
                    p.stop()

        # Large QCP: ipopt > scip > clarabel > auglag
        for avail, expected in (
            ({"ipopt", "scip", "clarabel"}, "ipopt"),
            ({"scip", "clarabel"}, "scip"),
            ({"clarabel"}, "clarabel"),
            (set(), "auglag"),
        ):
            patches = _with_avail(avail)
            for p in patches:
                p.start()
            try:
                self.assertEqual(reg.select_default(large_qcp).name, expected)
            finally:
                for p in patches:
                    p.stop()

        # MINLP preserves built-in rational-proof minlp as default
        patches = _with_avail({"scip", "bonmin"})
        for p in patches:
            p.start()
        try:
            self.assertEqual(reg.select_default(minlp).name, "minlp")
        finally:
            for p in patches:
                p.stop()

    def test_unavailable_solver_errors_and_scip_fallback(self):
        reg = SolverRegistry()
        lp = _simple_lp()
        with (
            mock.patch.object(reg._solvers["scip"], "is_available", return_value=False),
            mock.patch.object(reg._solvers["clarabel"], "is_available", return_value=False),
        ):
            with self.assertRaisesRegex(SolverError, "not installed"):
                reg.get("scip")
            with self.assertRaisesRegex(SolverError, "not installed"):
                reg.get("clarabel")
            with self.assertRaisesRegex(SolverError, "not installed"):
                reg.solve(lp, "clarabel")
            # scip is in OTHER_LP_SOLVERS so GAMS models with `option lp = scip` fall back with a notice
            with self.assertLogs("opengams.solvers.registry", "WARNING"):
                res = reg.solve(lp, "scip")
            self.assertEqual(res.model_status, OPTIMAL)
            self.assertIn("'scip' is not available", res.message)


# ---------------------------------------------------------------------------
# Zero-Dependency Unit Tests: SCIP Adapter
# ---------------------------------------------------------------------------


class TestSCIPUnit(unittest.TestCase):
    def test_nl_expression_translation_supported_ops(self):
        v = [_FakeExpr("x0"), _FakeExpr("x1")]
        expr = NLBinOp(
            "+",
            NLUnaryOp("exp", NLBinOp("*", NLConst(2.0), NLVar(0))),
            NLBinOp(
                "-",
                NLUnaryOp("log", NLUnaryOp("sqrt", NLUnaryOp("sqr", NLVar(1)))),
                NLBinOp(
                    "+",
                    NLUnaryOp("sin", NLVar(0)),
                    NLBinOp("+", NLUnaryOp("cos", NLVar(1)), NLUnaryOp("abs", NLVar(0))),
                ),
            ),
        )
        out = _translate_nl_expr(expr, v, _FAKE_SCIP_MOD)
        self.assertIsInstance(out, _FakeExpr)
        for token in ("exp", "log", "sqrt", "** 2", "sin", "cos", "abs"):
            self.assertIn(token, out.text)

        # Constant folding & derived smooth ops
        for op in ("log10", "log2", "tan", "sinh", "cosh", "tanh", "sigmoid", "entropy"):
            res = _translate_nl_expr(NLUnaryOp(op, NLVar(0)), v, _FAKE_SCIP_MOD)
            self.assertIsInstance(res, _FakeExpr)
        # Constant evaluation works without calling pyscipopt functions on floats
        c_val = _translate_nl_expr(NLUnaryOp("exp", NLConst(0.0)), v, _FAKE_SCIP_MOD)
        self.assertAlmostEqual(c_val, 1.0)
        # holdfixed substitution
        fixed_res = _translate_nl_expr(NLBinOp("*", NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD, {0: 3.0})
        self.assertIn("3.0", fixed_res.text)
        self.assertNotIn("x0", fixed_res.text)

    def test_nl_expression_translation_rejects_unsupported_ops(self):
        v = [_FakeExpr("x0"), _FakeExpr("x1")]
        for op in ("arctan", "arcsin", "arccos", "errorf"):
            with self.subTest(op=op), self.assertRaisesRegex(SolverError, "does not support"):
                _translate_nl_expr(NLUnaryOp(op, NLVar(0)), v, _FAKE_SCIP_MOD)
        for op in ("min", "max", "signpower"):
            with self.subTest(op=op), self.assertRaisesRegex(SolverError, "does not support"):
                _translate_nl_expr(NLBinOp(op, NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "does not support"):
            _translate_nl_expr(NLSmoothMin("ncpvupow", NLVar(0), NLVar(1), 1e-4), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "non-constant exponents"):
            _translate_nl_expr(NLBinOp("**", NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "Division by zero"):
            _translate_nl_expr(NLBinOp("/", NLVar(0), NLConst(0.0)), v, _FAKE_SCIP_MOD)

    def test_option_mapping(self):
        calls: dict[str, object] = {}

        class _FakeModel:
            def hideOutput(self, flag): calls["hide"] = flag
            def setPresolve(self, val): calls["presolve"] = val
            def setHeuristics(self, val): calls["heuristics"] = val
            def disablePropagation(self): calls["prop_off"] = True
            def setRealParam(self, k, v): calls[k] = v
            def setLongintParam(self, k, v): calls[k] = v
            def setIntParam(self, k, v): calls[k] = v

        prob = _simple_lp()
        prob.options = {"reslim": 12.5, "nodlim": 500, "iterlim": 2500, "optcr": 0.05, "optca": 0.1, "threads": 2}
        # Pure LP disables presolve/heuristics/propagation and tightens gap to 0
        _configure_scip_model(_FakeModel(), _FAKE_SCIP_MOD, prob, is_pure_lp=True)
        self.assertEqual(calls["hide"], True)
        self.assertEqual(calls["presolve"], "OFF")
        self.assertEqual(calls["heuristics"], "OFF")
        self.assertTrue(calls["prop_off"])
        self.assertEqual(calls["limits/time"], 12.5)
        self.assertEqual(calls["limits/nodes"], 500)
        self.assertEqual(calls["lp/iterlim"], 2500)
        self.assertEqual(calls["parallel/maxnthreads"], 2)
        self.assertEqual(calls["limits/gap"], 0.0)

        # MIP honors optCr and optCa and omits nodlim when 0
        calls.clear()
        prob.options["nodlim"] = 0
        _configure_scip_model(_FakeModel(), _FAKE_SCIP_MOD, prob, is_pure_lp=False)
        self.assertNotIn("presolve", calls)
        self.assertNotIn("limits/nodes", calls)
        self.assertEqual(calls["limits/gap"], 0.05)
        self.assertEqual(calls["limits/absgap"], 0.1)

    def test_result_interpretation_and_dual_signs(self):
        lp_max = _simple_lp(ObjSense.MAX)

        class _MockSCIPModel:
            def getStatus(self): return "optimal"
            def getNSols(self): return 1
            def getBestSol(self): return "sol"
            def getSolVal(self, sol, v): return {"v0": 12.0, "v1": 0.0, "v2": 4.0}[v]
            def getDualbound(self): return 12.0
            def getNTotalNodes(self): return 1
            def getNLPIterations(self): return 3
            # SCIP internally minimizes -z, so raw duals are negated for MAX
            def getDualsolLinear(self, c): return {"c0": -1.0, "c1": -3.0}[c]
            def getRedcost(self, v): return {"v0": 0.0, "v1": 1.0, "v2": 0.0}[v]

        res = _interpret_scip_result(
            lp_max, _MockSCIPModel(), ["v0", "v1", "v2"], {0: "c0", 1: "c1"}, 0.01, "scip", is_pure_lp=True
        )
        self.assertEqual(res.model_status, OPTIMAL)
        self.assertAlmostEqual(res.objective_value, 12.0)
        self.assertEqual(res.duals, [1.0, 3.0])
        self.assertEqual(res.reduced_costs, [0.0, -1.0, 0.0])

    def test_soundness_gate_rejects_false_optimal_lp(self):
        prob = _tiny_slope_unbounded_lp()
        fake_res = SolveResult(
            solver_name="scip",
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=OPTIMAL,
            objective_value=0.0,
            primal=[0.0, 0.0, 0.0],
            equation_levels=[0.0, 0.0],
            duals=[1.0, 1000.0],
            message="SCIP status: optimal",
        )
        solver = SCIPSolver(prove=True)
        with (
            mock.patch.object(solver, "is_available", return_value=True),
            mock.patch.object(solver, "_solve_raw", return_value=fake_res),
        ):
            checked = solver.solve(prob)
        self.assertEqual(checked.model_status, UNDECIDED)
        self.assertEqual(checked.solve_status, SolveStatus.TERMINATED_BY_SOLVER)
        self.assertIn("rational arithmetic does not confirm", checked.message)

    def test_soundness_gate_rejects_infeasible_minlp_solution(self):
        prob = OptimizationProblem(
            "bad_minlp", ProblemType.MINLP, ObjSense.MIN, "z", 0,
            [
                VariableIR(0, "z", (), VarType.FREE, -math.inf, math.inf),
                VariableIR(1, "n", (), VarType.INTEGER, 0.0, 5.0),
            ],
            [
                EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1)))),
            ],
        )
        # Non-integral n = 1.5 falsely claimed OPTIMAL
        fake_res = SolveResult(
            solver_name="scip",
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=OPTIMAL,
            objective_value=2.25,
            primal=[2.25, 1.5],
            message="SCIP status: optimal",
        )
        solver = SCIPSolver()
        with (
            mock.patch.object(solver, "is_available", return_value=True),
            mock.patch.object(solver, "_solve_raw", return_value=fake_res),
        ):
            checked = solver.solve(prob)
        self.assertEqual(checked.model_status, UNDECIDED)
        self.assertIn("primal feasibility gate failed", checked.message)

    def test_soundness_gate_rejects_misjudged_1e16_cancellation(self):
        src = (
            "Variables x, z; x.lo = 0; x.up = 10; Equations o, c; "
            "o.. z =e= sqr(x); c.. x =g= (1e16 + 1) - 1e16; "
            "Model m /all/; Solve m using QCP min z;"
        )
        for name in ("scip", "clarabel"):
            backend = DEFAULT_REGISTRY._solvers[name]
            fake_res = SolveResult(
                solver_name=name,
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=OPTIMAL,
                objective_value=0.0,
                primal=[0.0, 0.0],
                message=f"{name} status: optimal",
            )
            with (
                mock.patch.object(backend, "is_available", return_value=True),
                mock.patch.object(backend, "_solve_raw", return_value=fake_res),
            ):
                checked = run_gams(src, solver=name).solves[-1].result
            self.assertEqual(checked.model_status, UNDECIDED, name)
            self.assertEqual(checked.solve_status, SolveStatus.TERMINATED_BY_SOLVER, name)
            self.assertIn("constants cancel", checked.message)


# ---------------------------------------------------------------------------
# Zero-Dependency Unit Tests: Clarabel Adapter
# ---------------------------------------------------------------------------


class TestClarabelUnit(unittest.TestCase):
    def test_conic_spec_lp_and_bounds(self):
        prob = OptimizationProblem(
            "lp_bounds", ProblemType.RMIP, ObjSense.MAX, "z", 0,
            [
                VariableIR(0, "z", (), VarType.FREE, -math.inf, math.inf),
                VariableIR(1, "b", (), VarType.BINARY, -5.0, 5.0),  # intersected to [0, 1]
                VariableIR(2, "fx", (), VarType.POSITIVE, 3.0, 3.0),  # fixed -> ZeroCone
                VariableIR(3, "fr", (), VarType.FREE, -math.inf, math.inf),  # free -> no bound row
            ],
            [
                EquationIR(0, "obj", (), EqSense.EQ, {0: 1.0, 1: -2.0, 2: -1.0, 3: -4.0}, 0.0),
                EquationIR(1, "c_le", (), EqSense.LE, {1: 1.0, 3: 1.0}, 5.0),
                EquationIR(2, "c_ge", (), EqSense.GE, {3: 1.0}, -2.0),
            ],
        )
        spec = build_conic_spec(prob)
        self.assertIsNone(spec.infeasible_msg)
        self.assertEqual(spec.q, [-1.0, 0.0, 0.0, 0.0])  # MAX -> -z
        self.assertEqual(spec.P_triplets, [])
        # ZeroCone: obj eq + fx fixed var = 2; NonnegativeCone: c_le + c_ge + b.lo + b.up = 4
        self.assertEqual(spec.cones, [("zero", 2), ("nonneg", 4)])

    def test_conic_spec_convex_qp_and_soc_lifting(self):
        prob = _qcp_from_gams("""
            Variables x, y, z;
            Equations obj, ball, coupled;
            obj..     z =e= 0.5*sqr(x) + sqr(y) + x*y - 2*x - 3*y + 7;
            ball..    sqr(x) + sqr(y) =l= 4;
            coupled.. sqr(x + y) =l= 9;
            Model m /all/;
            Solve m using QCP minimizing z;
        """)
        spec = build_conic_spec(prob)
        self.assertIsNone(spec.infeasible_msg)
        self.assertIsNotNone(spec.obj_eq_row)
        self.assertEqual(spec.n_eff, 2)  # z eliminated
        # Check P_triu for 0.5*x^2 + y^2 + x*y -> H = [[1, 1], [1, 2]]
        P_dict = {(r, c): v for r, c, v in spec.P_triplets}
        self.assertAlmostEqual(P_dict[(0, 0)], 1.0)
        self.assertAlmostEqual(P_dict[(0, 1)], 1.0)
        self.assertAlmostEqual(P_dict[(1, 1)], 2.0)
        self.assertEqual(spec.q, [-2.0, -3.0])

        # Two SOC cones: ball (rank 2 => dim 4) and rank-deficient coupled (rank 1 => dim 3)
        soc_cones = [dim for kind, dim in spec.cones if kind == "soc"]
        self.assertEqual(soc_cones, [4, 3])

        # Verify mathematically that SOC residual s = b - A x satisfies s[0] >= ||s[1:]|| iff quad <= 0
        A_dense = [[0.0] * spec.n_eff for _ in range(spec.A_rows_count)]
        for r, c, v in spec.A_triplets:
            A_dense[r][c] += v

        def _in_soc(x_vec: list[float], start: int, end: int) -> bool:
            s = [spec.b[r] - sum(A_dense[r][c] * x_vec[c] for c in range(spec.n_eff)) for r in range(start, end)]
            return s[0] + 1e-12 >= math.sqrt(sum(val * val for val in s[1:]))

        # Ball constraint is rows 0..4, coupled is rows 4..7
        self.assertTrue(_in_soc([1.0, 1.0], 0, 4))      # 1 + 1 <= 4
        self.assertTrue(_in_soc([2.0, 0.0], 0, 4))      # 4 + 0 == 4 (boundary)
        self.assertFalse(_in_soc([2.0, 0.5], 0, 4))     # 4.25 > 4
        self.assertTrue(_in_soc([1.5, 1.5], 4, 7))      # (3)^2 == 9
        self.assertFalse(_in_soc([2.0, 2.0], 4, 7))     # (4)^2 = 16 > 9

    def test_nonconvex_qcp_rejected_explicitly(self):
        cases = [
            # Indefinite objective (MIN x^2 - y^2)
            "Variables x, y, z; Equation o; o.. z =e= sqr(x) - sqr(y); Model m /all/; Solve m using QCP min z;",
            # Bilinear objective (MIN x*y)
            "Variables x, y, z; Equation o; o.. z =e= x*y; Model m /all/; Solve m using QCP min z;",
            # Maximizing a convex function (nonconvex after sign flip)
            "Variables x, z; Equation o; o.. z =e= sqr(x); Model m /all/; Solve m using QCP max z;",
            # Nearly PSD but strictly indefinite: x^2 + y^2 - 2.0001*x*y
            "Variables x, y, z; Equation o; o.. z =e= sqr(x) + sqr(y) - 2.0001*x*y; Model m /all/; Solve m using QCP min z;",
            # Nonconvex quadratic inequality (>=)
            "Variables x, y, z; Equations o, c; o.. z =e= x + y; c.. sqr(x) + sqr(y) =g= 1; Model m /all/; Solve m using QCP min z;",
            # Nonconvex quadratic equality
            "Variables x, y, z; Equations o, c; o.. z =e= x + y; c.. sqr(x) + sqr(y) =e= 4; Model m /all/; Solve m using QCP min z;",
            # Non-quadratic cubic term
            "Variables x, z; Equation o; o.. z =e= power(x, 3); Model m /all/; Solve m using QCP min z;",
            # Non-quadratic transcendental term
            "Variables x, z; Equation o; o.. z =e= exp(x); Model m /all/; Solve m using QCP min z;",
        ]
        for src in cases:
            prob = _qcp_from_gams(src)
            with self.subTest(src=src), self.assertRaises(SolverError):
                build_conic_spec(prob)

    def test_clarabel_settings_cones_and_dual_extraction(self):
        fake_mod = SimpleNamespace(
            DefaultSettings=lambda: SimpleNamespace(
                verbose=True, tol_gap_abs=1e-8, tol_gap_rel=1e-8, tol_feas=1e-8,
                tol_infeas_abs=1e-8, tol_infeas_rel=1e-8, time_limit=math.inf, max_iter=200,
            ),
            ZeroConeT=lambda d: ("Z", d),
            NonnegativeConeT=lambda d: ("N", d),
            SecondOrderConeT=lambda d: ("S", d),
        )
        prob = _simple_lp(ObjSense.MIN)
        prob.options = {"reslim": 5.0, "iterlim": 150}
        settings = _configure_clarabel_settings(fake_mod, prob)
        self.assertFalse(settings.verbose)
        self.assertEqual(settings.time_limit, 5.0)
        self.assertEqual(settings.max_iter, 150)
        self.assertLessEqual(settings.tol_feas, 1e-10)

        spec = build_conic_spec(prob)
        self.assertEqual(_build_clarabel_cones(fake_mod, spec.cones), [("Z", 1), ("N", 3)])

        # Exact KKT solution for min z s.t. z - 2x - 3y = 0; x + y >= 4; x, y >= 0:
        # x = 4, y = 0, z = 8; eq0 dual = 1 (z_0 = -1), eq1 dual = 2 (z_1 = 2), x rc = 0 (z_2 = 0), y rc = 1 (z_3 = 1)
        fake_sol = SimpleNamespace(status="SolverStatus.Solved", x=[8.0, 4.0, 0.0], z=[-1.0, 2.0, 0.0, 1.0], iterations=7)
        res = _interpret_clarabel_result(prob, spec, fake_sol, 0.01, "clarabel")
        self.assertEqual(res.model_status, OPTIMAL)
        self.assertAlmostEqual(res.objective_value, 8.0)
        self.assertEqual(res.duals, [1.0, 2.0])
        self.assertEqual(res.reduced_costs, [0.0, 0.0, 1.0])
        self.assertEqual(res.iterations, 7)

    def test_soundness_gates_reject_false_optimal_lp_and_infeasible_qcp(self):
        # 1. Rational duality gate rejects false OPTIMAL on tiny-slope unbounded LP
        prob_lp = _tiny_slope_unbounded_lp()
        fake_lp_res = SolveResult(
            solver_name="clarabel",
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=OPTIMAL,
            objective_value=0.0,
            primal=[0.0, 0.0, 0.0],
            equation_levels=[0.0, 0.0],
            duals=[1.0, 1000.0],
            message="Clarabel status: Solved",
        )
        solver = ClarabelSolver(prove=True)
        with (
            mock.patch.object(solver, "is_available", return_value=True),
            mock.patch.object(solver, "_solve_raw", return_value=fake_lp_res),
        ):
            checked_lp = solver.solve(prob_lp)
        self.assertEqual(checked_lp.model_status, UNDECIDED)
        self.assertIn("rational arithmetic does not confirm", checked_lp.message)

        # 2. Primal feasibility gate rejects infeasible QCP point
        prob_qcp = _qcp_from_gams(
            "Variables x, z; Equations o, c; o.. z =e= sqr(x); c.. sqr(x) =l= 1; Model m /all/; Solve m using QCP min z;"
        )
        fake_qcp_res = SolveResult(
            solver_name="clarabel",
            solve_status=SolveStatus.NORMAL_COMPLETION,
            model_status=OPTIMAL,
            objective_value=4.0,
            primal=[2.0, 4.0],  # x = 2 violates x^2 <= 1!
            message="Clarabel status: Solved",
        )
        with (
            mock.patch.object(solver, "is_available", return_value=True),
            mock.patch.object(solver, "_solve_raw", return_value=fake_qcp_res),
        ):
            checked_qcp = solver.solve(prob_qcp)
        self.assertEqual(checked_qcp.model_status, UNDECIDED)
        self.assertIn("primal feasibility gate failed", checked_qcp.message)


# ---------------------------------------------------------------------------
# Live SCIP Tests (executed in CI when pyscipopt is installed)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_SCIP, "pyscipopt not installed")
class TestSCIPLive(unittest.TestCase):
    def test_lp_min_max_and_duals(self):
        for sense, rel, expected_obj, expected_dual in (
            ("minimizing", "=g=", 8.0, 2.0),
            ("maximizing", "=l=", 12.0, 3.0),
        ):
            src = f"""
                Positive Variables x, y; Variable z;
                Equations obj, c1;
                obj.. z =e= 2*x + 3*y;
                c1..  x + y {rel} 4;
                Model m /all/;
                Solve m using LP {sense} z;
            """
            ctx = run_gams(src, solver="scip")
            res = ctx.solves[-1].result
            self.assertEqual((res.solver_name, res.model_status), ("scip", OPTIMAL), res.message)
            self.assertAlmostEqual(res.objective_value, expected_obj, places=6)
            self.assertAlmostEqual(ctx.eqs["c1"].marginal[()], expected_dual, places=5)

    def test_rmip_and_mip(self):
        src = """
            Set i /i1*i5/;
            Binary Variable x(i);
            Variable z;
            Parameter v(i) /i1 10, i2 14, i3 12, i4 8, i5 6/;
            Parameter w(i) /i1 4,  i2 6,  i3 5,  i4 3, i5 2/;
            Equations obj, cap;
            obj.. z =e= sum(i, v(i)*x(i));
            cap.. sum(i, w(i)*x(i)) =l= 10;
            Model m /all/;
            Solve m using {ptype} maximizing z;
        """
        r_mip = run_gams(src.format(ptype="MIP"), solver="scip").solves[-1].result
        r_rmip = run_gams(src.format(ptype="RMIP"), solver="scip").solves[-1].result
        self.assertEqual(r_mip.model_status, OPTIMAL, r_mip.message)
        self.assertEqual(r_rmip.model_status, OPTIMAL, r_rmip.message)
        self.assertAlmostEqual(r_mip.objective_value, 24.0, places=5)
        self.assertGreater(r_rmip.objective_value, r_mip.objective_value)
        self.assertIsNotNone(r_mip.best_bound)

    def test_qcp_rmiqcp_and_miqcp(self):
        src = """
            Integer Variable n; n.lo = 0; n.up = 10;
            Positive Variable x; x.up = 10;
            Variable z;
            Equations obj, ball;
            obj..  z =e= sqr(n - 2.6) + sqr(x - 1.5);
            ball.. sqr(n) + sqr(x) =l= 20;
            Model m /all/;
            Solve m using {ptype} minimizing z;
        """
        r_miqcp = run_gams(src.format(ptype="MIQCP"), solver="scip").solves[-1].result
        r_rmiqcp = run_gams(src.format(ptype="RMIQCP"), solver="scip").solves[-1].result
        self.assertIn(r_miqcp.model_status, (OPTIMAL, INTEGER_SOL), r_miqcp.message)
        self.assertAlmostEqual(r_miqcp.objective_value, 0.16, places=4)
        self.assertEqual(r_rmiqcp.model_status, OPTIMAL, r_rmiqcp.message)
        self.assertAlmostEqual(r_rmiqcp.objective_value, 0.0, places=4)

        # Continuous QCP
        qcp_src = """
            Variables x, y, z;
            Equations obj, ball;
            obj..  z =e= sqr(x - 3) + sqr(y - 4);
            ball.. sqr(x) + sqr(y) =l= 4;
            Model m /all/;
            Solve m using QCP minimizing z;
        """
        r_qcp = run_gams(qcp_src, solver="scip").solves[-1].result
        self.assertEqual(r_qcp.model_status, OPTIMAL, r_qcp.message)
        # Nearest point on disk of radius 2 to (3, 4) (dist 5) is at dist 3 => sqr dist = 9
        self.assertAlmostEqual(r_qcp.objective_value, 9.0, places=4)

    def test_nlp_rminlp_and_minlp(self):
        nlp_src = """
            Variables x, y, z;
            x.lo = 0.2; x.up = 5;
            y.lo = -2;  y.up = 2;
            Equations obj, c1;
            obj.. z =e= exp(x) - 2*log(x) + sqr(y - 0.5);
            c1..  x + y =g= 1.0;
            Model m /all/;
            Solve m using NLP minimizing z;
        """
        r_nlp = run_gams(nlp_src, solver="scip").solves[-1].result
        self.assertEqual(r_nlp.model_status, OPTIMAL, r_nlp.message)
        self.assertTrue(r_nlp.has_feasible_solution)

        minlp_src = """
            Binary Variable b;
            Positive Variable x; x.lo = 0.5; x.up = 5;
            Variable z;
            Equations obj, c1;
            obj.. z =e= exp(x) - 3*x + 2*b;
            c1..  x + 2*b =g= 2.0;
            Model m /all/;
            Solve m using {ptype} minimizing z;
        """
        r_minlp = run_gams(minlp_src.format(ptype="MINLP"), solver="scip").solves[-1].result
        r_rminlp = run_gams(minlp_src.format(ptype="RMINLP"), solver="scip").solves[-1].result
        self.assertIn(r_minlp.model_status, (OPTIMAL, INTEGER_SOL), r_minlp.message)
        self.assertEqual(r_rminlp.model_status, OPTIMAL, r_rminlp.message)
        self.assertLessEqual(r_rminlp.objective_value, r_minlp.objective_value + 1e-4)

    def test_infeasible_unbounded_and_options(self):
        inf_src = "Positive Variables x; Variable z; Equations o, c1, c2; o.. z =e= x; c1.. x =g= 5; c2.. x =l= 2; Model m /all/; Solve m using LP min z;"
        self.assertEqual(run_gams(inf_src, solver="scip").solves[-1].result.model_status, INFEASIBLE)

        unb_src = "Positive Variables x; Variable z; Equation o; o.. z =e= x; Model m /all/; Solve m using LP max z;"
        self.assertEqual(run_gams(unb_src, solver="scip").solves[-1].result.model_status, UNBOUNDED)

        # optCr / nodLim / resLim honored cleanly on MIP
        mip_src = """
            Set i /i1*i12/; Binary Variable x(i); Variable z;
            Parameter v(i), w(i);
            v(i) = 10 + mod(7*ord(i), 11); w(i) = 5 + mod(5*ord(i), 7);
            Equations o, c; o.. z =e= sum(i, v(i)*x(i)); c.. sum(i, w(i)*x(i)) =l= 31.5;
            Model m /all/;
            m.optCr = 0.25; m.resLim = 10; m.nodLim = 1000;
            Solve m using MIP max z;
        """
        res = run_gams(mip_src, solver="scip").solves[-1].result
        self.assertIn(res.model_status, (OPTIMAL, INTEGER_SOL), res.message)
        if res.mip_gap is not None:
            self.assertLessEqual(res.mip_gap, 0.25 + 1e-6)

    def test_soundness_tiny_slope_cancellation_and_zero_gap(self):
        # 1. Tiny unbounded slope must never be certified OPTIMAL
        tiny_src = (
            "Positive Variables x, y; Variable z; Equations o, e; "
            "o.. z =e= 1000*x - 1000.0000000001*y; e.. x =e= y; "
            "Model m /all/; Solve m using LP min z;"
        )
        r_tiny = run_gams(tiny_src, solver="scip").solves[-1].result
        self.assertIn(r_tiny.model_status, (UNBOUNDED, UNDECIDED), r_tiny.message)

        # 2. 1e16 cancellation in nonlinear row must be caught by misjudged_rows
        cancel_src = (
            "Variables x, z; x.lo = 0; x.up = 10; Equations o, c; "
            "o.. z =e= sqr(x); c.. x =g= (1e16 + 1) - 1e16; "
            "Model m /all/; Solve m using QCP min z;"
        )
        r_cancel = run_gams(cancel_src, solver="scip").solves[-1].result
        self.assertNotIn(r_cancel.model_status, (OPTIMAL, ModelStatus.LOCALLY_OPTIMAL), r_cancel.message)

        # 3. Tight gap on tolerance-only infeasible LP must not certify OPTIMAL
        zero_gap_src = (
            "Positive Variables x, y; Variable z; Equations o, e, f; "
            "o.. z =e= x; e.. y =l= 0; f.. y =g= 1e-9; "
            "Model m /all/; m.optCa = 0; m.optCr = 0; Solve m using LP min z;"
        )
        r_zero = run_gams(zero_gap_src, solver="scip").solves[-1].result
        self.assertNotEqual(r_zero.model_status, OPTIMAL, r_zero.message)


# ---------------------------------------------------------------------------
# Live Clarabel Tests (executed in CI when clarabel + scipy are installed)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_CLARABEL, "clarabel/scipy not installed")
class TestClarabelLive(unittest.TestCase):
    def test_lp_min_max_primal_duals_and_reduced_costs(self):
        for sense, rel, expected_obj, expected_dual, expected_rc_x, expected_rc_y in (
            ("minimizing", "=g=", 8.0, 2.0, 0.0, 1.0),
            ("maximizing", "=l=", 12.0, 3.0, -1.0, 0.0),
        ):
            src = f"""
                Positive Variables x, y; Variable z;
                Equations obj, c1;
                obj.. z =e= 2*x + 3*y;
                c1..  x + y {rel} 4;
                Model m /all/;
                Solve m using LP {sense} z;
            """
            ctx = run_gams(src, solver="clarabel")
            res = ctx.solves[-1].result
            self.assertEqual((res.solver_name, res.model_status), ("clarabel", OPTIMAL), res.message)
            self.assertAlmostEqual(res.objective_value, expected_obj, places=6)
            self.assertAlmostEqual(ctx.eqs["c1"].marginal[()], expected_dual, places=5)
            self.assertAlmostEqual(ctx.vars["x"].marginal[()], expected_rc_x, places=5)
            self.assertAlmostEqual(ctx.vars["y"].marginal[()], expected_rc_y, places=5)

    def test_rmip_and_fixed_two_sided_free_bounds(self):
        src = """
            Binary Variable b;
            Variable fx, fr, z;
            fx.fx = 2.0;
            fr.lo = -1.0; fr.up = 3.0;
            Equations obj, c1;
            obj.. z =e= 5*b + 2*fx + 3*fr;
            c1..  b + fr =l= 2.5;
            Model m /all/;
            Solve m using RMIP maximizing z;
        """
        res = run_gams(src, solver="clarabel").solves[-1].result
        self.assertEqual(res.model_status, OPTIMAL, res.message)
        # b = 1, fr = 1.5, fx = 2 => 5 + 4 + 4.5 = 13.5
        self.assertAlmostEqual(res.objective_value, 13.5, places=5)

    def test_convex_qp_objective_min_and_max(self):
        # MIN with constant offset + linear + coupled PSD Hessian
        min_src = """
            Variables x, y, z;
            x.lo = 0; y.lo = 0;
            Equations obj, c1;
            obj.. z =e= 10 + sqr(x - 2) + sqr(y - 3) + 0.5*x*y;
            c1..  x + y =l= 3;
            Model m /all/;
            Solve m using QCP minimizing z;
        """
        r_min = run_gams(min_src, solver="clarabel").solves[-1].result
        r_ref = run_gams(min_src, solver="auglag").solves[-1].result
        self.assertEqual(r_min.model_status, OPTIMAL, r_min.message)
        self.assertAlmostEqual(r_min.objective_value, r_ref.objective_value, places=5)

        # MAX concave quadratic objective
        max_src = """
            Variables x, y, z;
            Equations obj;
            obj.. z =e= 25 - sqr(x - 1) - 2*sqr(y + 2);
            Model m /all/;
            Solve m using QCP maximizing z;
        """
        ctx = run_gams(max_src, solver="clarabel")
        r_max = ctx.solves[-1].result
        self.assertEqual(r_max.model_status, OPTIMAL, r_max.message)
        self.assertAlmostEqual(r_max.objective_value, 25.0, places=5)
        self.assertAlmostEqual(ctx.vars["x"].level[()], 1.0, places=5)
        self.assertAlmostEqual(ctx.vars["y"].level[()], -2.0, places=5)

    def test_convex_soc_quadratic_constraints_and_marginals(self):
        # 1. Minimize -x s.t. x^2 <= 4 => x = 2, obj = -2, marginal(c1) = -0.25
        soc_marginal_src = """
            Variables x, z;
            Equations obj, c1;
            obj.. z =e= -x;
            c1..  sqr(x) =l= 4;
            Model m /all/;
            Solve m using QCP minimizing z;
        """
        ctx1 = run_gams(soc_marginal_src, solver="clarabel")
        r1 = ctx1.solves[-1].result
        self.assertEqual(r1.model_status, OPTIMAL, r1.message)
        self.assertAlmostEqual(r1.objective_value, -2.0, places=5)
        self.assertAlmostEqual(ctx1.eqs["c1"].marginal[()], -0.25, places=4)

        # 2. Combined QP objective + coupled PSD quadratic constraint + =g= concave form + rank-deficient SOC
        qcp_src = """
            Variables x, y, z;
            Equations obj, ball, coupled, rank1;
            obj..     z =e= sqr(x - 3) + sqr(y - 4);
            ball..    4 - sqr(x) - sqr(y) =g= 0;
            coupled.. sqr(x) + x*y + sqr(y) =l= 10;
            rank1..   sqr(x + y) =l= 8;
            Model m /all/;
            Solve m using QCP minimizing z;
        """
        r2 = run_gams(qcp_src, solver="clarabel").solves[-1].result
        self.assertEqual(r2.model_status, OPTIMAL, r2.message)
        # On disk radius 2, closest point to (3,4) is (1.2, 1.6); x+y = 2.8 => (2.8)^2 = 7.84 <= 8, x^2+xy+y^2 = 5.92 <= 10
        self.assertAlmostEqual(r2.objective_value, 9.0, places=4)

    def test_nonconvex_qcp_rejected_live(self):
        nonconvex_src = """
            Variables x, y, z;
            Equations obj, c1;
            obj.. z =e= sqr(x) - sqr(y);
            c1..  x + y =l= 5;
            Model m /all/;
            Solve m using QCP minimizing z;
        """
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            run_gams(nonconvex_src, solver="clarabel")

    def test_infeasible_and_unbounded(self):
        inf_lp = "Positive Variable x; Variable z; Equations o, c1, c2; o.. z =e= x; c1.. x =g= 5; c2.. x =l= 2; Model m /all/; Solve m using LP min z;"
        self.assertEqual(run_gams(inf_lp, solver="clarabel").solves[-1].result.model_status, INFEASIBLE)

        unb_lp = "Positive Variable x; Variable z; Equation o; o.. z =e= x; Model m /all/; Solve m using LP max z;"
        self.assertEqual(run_gams(unb_lp, solver="clarabel").solves[-1].result.model_status, UNBOUNDED)

        inf_qcp = "Variables x, z; Equations o, c1, c2; o.. z =e= sqr(x); c1.. sqr(x) =l= 1; c2.. x =g= 3; Model m /all/; Solve m using QCP min z;"
        self.assertEqual(run_gams(inf_qcp, solver="clarabel").solves[-1].result.model_status, INFEASIBLE)

        # Unbounded QCP
        unb_qcp = "Variables x, y, z; Equations o, c1; o.. z =e= sqr(x) - y; c1.. sqr(x) =l= 4; Model m /all/; Solve m using QCP min z;"
        self.assertEqual(run_gams(unb_qcp, solver="clarabel").solves[-1].result.model_status, UNBOUNDED)

        # Primal infeasible AND dual infeasible QCP must NOT be falsely called UNBOUNDED
        both_qcp = "Variables x, y, z; Equations o, c1, c2; o.. z =e= -y; c1.. sqr(x) =l= 1; c2.. x =g= 5; Model m /all/; Solve m using QCP min z;"
        self.assertEqual(run_gams(both_qcp, solver="clarabel").solves[-1].result.model_status, INFEASIBLE)

    def test_soundness_tiny_slope_cancellation_and_zero_gap(self):
        tiny_src = (
            "Positive Variables x, y; Variable z; Equations o, e; "
            "o.. z =e= 1000*x - 1000.0000000001*y; e.. x =e= y; "
            "Model m /all/; Solve m using LP min z;"
        )
        r_tiny = run_gams(tiny_src, solver="clarabel").solves[-1].result
        self.assertIn(r_tiny.model_status, (UNBOUNDED, UNDECIDED, ModelStatus.ERROR_UNKNOWN), r_tiny.message)

        cancel_src = (
            "Variables x, z; x.lo = 0; x.up = 10; Equations o, c; "
            "o.. z =e= sqr(x); c.. x =g= (1e16 + 1) - 1e16; "
            "Model m /all/; Solve m using QCP min z;"
        )
        r_cancel = run_gams(cancel_src, solver="clarabel").solves[-1].result
        self.assertNotIn(r_cancel.model_status, (OPTIMAL, ModelStatus.LOCALLY_OPTIMAL), r_cancel.message)

        zero_gap_src = (
            "Positive Variables x, y; Variable z; Equations o, e, f; "
            "o.. z =e= x; e.. y =l= 0; f.. y =g= 1e-9; "
            "Model m /all/; m.optCa = 0; m.optCr = 0; Solve m using LP min z;"
        )
        r_zero = run_gams(zero_gap_src, solver="clarabel").solves[-1].result
        self.assertNotEqual(r_zero.model_status, OPTIMAL, r_zero.message)


if __name__ == "__main__":
    unittest.main()
