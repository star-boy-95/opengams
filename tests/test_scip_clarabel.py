"""Tests for optional SCIP (pyscipopt) and Clarabel (clarabel + scipy) solver adapters.

Zero-dependency unit tests always run (verifying expression translation, conic/SOC compilation,
PSD convexity checks, option mapping, dual sign conventions, registry ordering, and soundness gates).
Live solver tests run automatically whenever pyscipopt and/or clarabel+scipy are installed (including CI).
"""

from __future__ import annotations

import math
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from opengams import _backend, run_gams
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
from opengams.solvers import clarabel as clarabel_mod
from opengams.solvers import scip as scip_mod
from opengams.solvers.clarabel import (
    ClarabelSolver,
    _build_clarabel_cones,
    _configure_clarabel_settings,
    _interpret_clarabel_result,
    _safe_ldexp,
    _verify_qcp_dual_infeasible,
    _verify_qcp_kkt,
    build_conic_spec,
    check_psd_and_factor_rows,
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
RUST = _backend.select()[1] is not None  # the engine of run_gams here
HAS_CLARABEL = RUST or ClarabelSolver().is_available()  # Clarabel is part of opengams-fast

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

    # Only the Python engine hands over a finished problem
    with mock.patch.object(DEFAULT_REGISTRY, "solve", side_effect=_capture), mock.patch.dict(os.environ, OPENGAMS_BACKEND="python"):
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

    def test_auto_mode_falls_back_from_scip_to_auglag_on_unsupported_op(self):
        reg = SolverRegistry()
        # Small NLP forced to pick scip in select_default, then scip raises SolverError on unsupported op
        prob = _qcp_from_gams("""
            Variables x, z; x.lo = 0.2; x.up = 3.0;
            Equations obj;
            obj.. z =e= sqr(x - 1.5);
            Model m /all/;
            Solve m using NLP minimizing z;
        """)
        with (
            mock.patch.object(reg, "select_default", return_value=reg._solvers["scip"]),
            mock.patch.object(
                reg._solvers["scip"],
                "solve",
                side_effect=SolverError("SCIP adapter does not support nonlinear unary operator 'entropy'"),
            ),
        ):
            res = reg.solve(prob, "auto")
        self.assertEqual(res.solver_name, "auglag")
        self.assertIn(res.model_status, (OPTIMAL, ModelStatus.LOCALLY_OPTIMAL), res.message)
        self.assertAlmostEqual(res.objective_value, 0.0, places=4)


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
        for op in ("log10", "log2", "tan", "sinh", "cosh", "tanh", "sigmoid"):
            res = _translate_nl_expr(NLUnaryOp(op, NLVar(0)), v, _FAKE_SCIP_MOD)
            self.assertIsInstance(res, _FakeExpr)
        # Constant evaluation works without calling pyscipopt functions on floats
        c_val = _translate_nl_expr(NLUnaryOp("exp", NLConst(0.0)), v, _FAKE_SCIP_MOD)
        self.assertAlmostEqual(c_val, 1.0)
        self.assertAlmostEqual(_translate_nl_expr(NLUnaryOp("entropy", NLConst(0.0)), v, _FAKE_SCIP_MOD), 0.0)
        self.assertAlmostEqual(_translate_nl_expr(NLBinOp("**", NLConst(-2.0), NLConst(3.0)), v, _FAKE_SCIP_MOD), -8.0)
        self.assertAlmostEqual(_translate_nl_expr(NLBinOp("**", NLConst(-2.0), NLConst(2.0)), v, _FAKE_SCIP_MOD), 4.0)
        # holdfixed substitution
        fixed_res = _translate_nl_expr(NLBinOp("*", NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD, {0: 3.0})
        self.assertIn("3.0", fixed_res.text)
        self.assertNotIn("x0", fixed_res.text)

    def test_nl_expression_translation_rejects_unsupported_ops(self):
        v = [_FakeExpr("x0"), _FakeExpr("x1")]
        for op in ("arctan", "arcsin", "arccos", "errorf", "entropy"):
            with self.subTest(op=op), self.assertRaisesRegex(SolverError, "does not support"):
                _translate_nl_expr(NLUnaryOp(op, NLVar(0)), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "Domain error"):
            _translate_nl_expr(NLUnaryOp("entropy", NLConst(-1.0)), v, _FAKE_SCIP_MOD)
        for op in ("min", "max", "signpower"):
            with self.subTest(op=op), self.assertRaisesRegex(SolverError, "does not support"):
                _translate_nl_expr(NLBinOp(op, NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "does not support"):
            _translate_nl_expr(NLSmoothMin("ncpvupow", NLVar(0), NLVar(1), 1e-4), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "non-constant exponents"):
            _translate_nl_expr(NLBinOp("**", NLVar(0), NLVar(1)), v, _FAKE_SCIP_MOD)
        with self.assertRaisesRegex(SolverError, "Division by zero"):
            _translate_nl_expr(NLBinOp("/", NLVar(0), NLConst(0.0)), v, _FAKE_SCIP_MOD)
        # Negative constant base with non-integer exponent must raise SolverError, never silently round
        for exp in (0.5, 1.4, -0.5):
            with self.subTest(exp=exp), self.assertRaisesRegex(SolverError, "exact integer exponent"):
                _translate_nl_expr(NLBinOp("**", NLConst(-2.0), NLConst(exp)), v, _FAKE_SCIP_MOD)
        with self.assertRaises(SolverError):
            _translate_nl_expr(NLBinOp("**", NLConst(0.0), NLConst(-1.0)), v, _FAKE_SCIP_MOD)

    def test_option_mapping(self):
        calls: dict[str, tuple[str, object]] = {}

        class _FakeModel:
            def hideOutput(self, flag): calls["hide"] = ("hideOutput", flag)
            def setPresolve(self, val): calls["presolve"] = ("setPresolve", val)
            def setHeuristics(self, val): calls["heuristics"] = ("setHeuristics", val)
            def disablePropagation(self): calls["prop_off"] = ("disablePropagation", True)
            def setParam(self, k, v): calls[k] = ("setParam", v)
            def setRealParam(self, k, v): calls[k] = ("setRealParam", v)
            def setLongintParam(self, k, v): calls[k] = ("setLongintParam", v)
            def setIntParam(self, k, v): calls[k] = ("setIntParam", v)

        prob = _simple_lp()
        prob.options = {"reslim": 12.5, "nodlim": 500, "iterlim": 2500, "optcr": 0.05, "optca": 0.1, "threads": 2}
        # Pure LP disables presolve/heuristics/propagation and tightens gap to 0
        _configure_scip_model(_FakeModel(), _FAKE_SCIP_MOD, prob, is_pure_lp=True)
        self.assertEqual(calls["hide"], ("hideOutput", True))
        self.assertEqual(calls["presolve"], ("setPresolve", "OFF"))
        self.assertEqual(calls["heuristics"], ("setHeuristics", "OFF"))
        self.assertEqual(calls["prop_off"], ("disablePropagation", True))
        self.assertEqual(calls["limits/time"], ("setRealParam", 12.5))
        self.assertEqual(calls["limits/nodes"], ("setLongintParam", 500))
        # setParam is tried FIRST for lp/iterlim (avoids C-level stderr spam across SCIP 8/9 int & SCIP 10 Longint)
        self.assertEqual(calls["lp/iterlim"], ("setParam", 2500))
        self.assertEqual(calls["parallel/maxnthreads"], ("setIntParam", 2))
        self.assertEqual(calls["limits/gap"], ("setRealParam", 0.0))

        # Fallback order when setParam is absent: setLongintParam, then setIntParam
        class _FakeModelNoSetParam:
            def setLongintParam(self, k, v): calls[k] = ("setLongintParam", v)
            def setIntParam(self, k, v): calls[k] = ("setIntParam", v)

        class _FakeModelIntOnly:
            def setIntParam(self, k, v): calls[k] = ("setIntParam", v)

        calls.clear()
        _configure_scip_model(_FakeModelNoSetParam(), _FAKE_SCIP_MOD, prob, is_pure_lp=False)
        self.assertEqual(calls["lp/iterlim"], ("setLongintParam", 2500))
        calls.clear()
        _configure_scip_model(_FakeModelIntOnly(), _FAKE_SCIP_MOD, prob, is_pure_lp=False)
        self.assertEqual(calls["lp/iterlim"], ("setIntParam", 2500))

        # Continuous nonlinear caps optCr/optCa at tight continuous tolerances; huge iterlim clamps to 2**31 - 1
        calls.clear()
        prob.options["iterlim"] = 10**12
        prob.options["nodlim"] = 0
        _configure_scip_model(_FakeModel(), _FAKE_SCIP_MOD, prob, is_pure_lp=False)
        self.assertNotIn("presolve", calls)
        self.assertNotIn("limits/nodes", calls)
        self.assertEqual(calls["lp/iterlim"], ("setParam", 2**31 - 1))
        self.assertEqual(calls["limits/gap"], ("setRealParam", 1e-7))
        self.assertEqual(calls["limits/absgap"], ("setRealParam", 1e-8))

        # Discrete MIP honors user optCr/optCa directly
        calls.clear()
        mip_prob = _simple_lp()
        mip_prob.problem_type = ProblemType.MIP
        mip_prob.variables[1].var_type = VarType.BINARY
        mip_prob.options = {"optcr": 0.05, "optca": 0.1}
        _configure_scip_model(_FakeModel(), _FAKE_SCIP_MOD, mip_prob, is_pure_lp=False)
        self.assertEqual(calls["limits/gap"], ("setRealParam", 0.05))
        self.assertEqual(calls["limits/absgap"], ("setRealParam", 0.1))

    def test_broken_install_is_available_safety(self):
        # Broken shared library (OSError / ImportError after find_spec succeeds) must return False cleanly & cache
        orig_scip = scip_mod._PYSCIPOPT_AVAILABLE
        orig_clar = clarabel_mod._CLARABEL_AVAILABLE

        def _failing_import(name):
            raise OSError(f"broken shared library for {name}")

        try:
            scip_mod._PYSCIPOPT_AVAILABLE = None
            clarabel_mod._CLARABEL_AVAILABLE = None
            with (
                mock.patch("importlib.util.find_spec", return_value=object()),
                mock.patch.dict("sys.modules"),
                mock.patch("opengams.solvers.base.importlib.import_module", side_effect=_failing_import),
            ):
                sys.modules.pop("pyscipopt", None)
                sys.modules.pop("clarabel", None)
                self.assertFalse(SCIPSolver().is_available())
                self.assertFalse(ClarabelSolver().is_available())
                # Second call uses cached False without re-importing
                self.assertFalse(SCIPSolver().is_available())
                self.assertFalse(ClarabelSolver().is_available())
        finally:
            scip_mod._PYSCIPOPT_AVAILABLE = orig_scip
            clarabel_mod._CLARABEL_AVAILABLE = orig_clar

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

        # KKT reduced cost derivation fallback when PySCIPOpt lacks getVarRedcost / getRedcost
        class _MockSCIPNoRedcost(_MockSCIPModel):
            getRedcost = None  # type: ignore[assignment]

        res_kkt = _interpret_scip_result(
            lp_max, _MockSCIPNoRedcost(), ["v0", "v1", "v2"], {0: "c0", 1: "c1"}, 0.01, "scip", is_pure_lp=True
        )
        self.assertEqual(res_kkt.duals, [1.0, 3.0])
        self.assertEqual(res_kkt.reduced_costs, [0.0, -1.0, 0.0])

    def test_mip_gap_normalization_and_strict_optcr_optca(self):
        mip = OptimizationProblem(
            "mip_gap", ProblemType.MIP, ObjSense.MIN, "z", 0,
            [VariableIR(0, "z", ()), VariableIR(1, "b", (), VarType.BINARY, 0.0, 1.0)],
            [EquationIR(0, "o", (), EqSense.EQ, {0: 1.0, 1: -1.0}, 0.0)],
        )

        def _make_mock(status: str, obj: float, dualbound: float):
            return SimpleNamespace(
                getStatus=lambda: status,
                getNSols=lambda: 1,
                getBestSol=lambda: "s",
                getSolVal=lambda sol, v: obj if v == "v0" else 0.0,
                getDualbound=lambda: dualbound,
                getNTotalNodes=lambda: 1,
                getNLPIterations=lambda: 1,
            )

        # 1. obj_val == 0 with best_bound == -1e-11 must normalize by max(1.0, |obj|), NOT 1e-10 (which gave 10%)
        mip.options = {"optca": 1e-9, "optcr": 1e-6}
        res_zero = _interpret_scip_result(
            mip, _make_mock("optimal", 0.0, -1e-11), ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False
        )
        self.assertAlmostEqual(res_zero.mip_gap, 1e-11, places=15)
        self.assertEqual(res_zero.model_status, OPTIMAL)

        # 2. Strict optCr == 0 and optCa == 0 must NOT accept 9e-4 or 9e-7 gaps as optimal on MIP, LP, or QCP
        qcp = OptimizationProblem(
            "qcp_gap", ProblemType.QCP, ObjSense.MIN, "z", 0,
            [VariableIR(0, "z", ()), VariableIR(1, "x", ())],
            [EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1))))],
        )
        lp = _simple_lp()
        for gap in (9e-4, 9e-7):
            with self.subTest(gap=gap):
                mip.options = {"optca": 0.0, "optcr": 0.0}
                r_mip = _interpret_scip_result(
                    mip, _make_mock("optimal", 1.0, 1.0 - gap), ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False
                )
                self.assertEqual(r_mip.model_status, INTEGER_SOL)

                lp.options = {"optca": 0.0, "optcr": 0.0}
                r_lp = _interpret_scip_result(
                    lp,
                    SimpleNamespace(
                        getStatus=lambda: "optimal",
                        getNSols=lambda: 1,
                        getBestSol=lambda: "s",
                        getSolVal=lambda sol, v: {"v0": 8.0, "v1": 4.0, "v2": 0.0}[v],
                        getDualbound=lambda: 8.0 - gap,
                        getNTotalNodes=lambda: 1,
                        getNLPIterations=lambda: 1,
                    ),
                    ["v0", "v1", "v2"], {}, 0.01, "scip", is_pure_lp=True,
                )
                self.assertEqual(r_lp.model_status, UNDECIDED)

                qcp.options = {"optca": 0.0, "optcr": 0.0}
                r_qcp = _interpret_scip_result(
                    qcp, _make_mock("optimal", 1.0, 1.0 - gap), ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False
                )
                self.assertEqual(r_qcp.model_status, UNDECIDED)

    def test_nonlinear_soundness_contract_statuses(self):
        # Continuous nonlinear types (QCP/RMIQCP/NLP/RMINLP) must NEVER claim unproven global OPTIMAL/INFEASIBLE/UNBOUNDED
        for ptype in (ProblemType.QCP, ProblemType.RMIQCP, ProblemType.NLP, ProblemType.RMINLP):
            prob = OptimizationProblem(
                f"nl_{ptype.value}", ptype, ObjSense.MIN, "z", 0,
                [VariableIR(0, "z", ()), VariableIR(1, "x", ())],
                [EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1))))],
            )
            with self.subTest(ptype=ptype):
                m_opt = SimpleNamespace(
                    getStatus=lambda: "optimal", getNSols=lambda: 1, getBestSol=lambda: "s",
                    getSolVal=lambda sol, v: 0.0, getDualbound=lambda: 0.0,
                )
                r_opt = _interpret_scip_result(prob, m_opt, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_opt.model_status, ModelStatus.LOCALLY_OPTIMAL)

                m_inf = SimpleNamespace(getStatus=lambda: "infeasible", getNSols=lambda: 0)
                r_inf = _interpret_scip_result(prob, m_inf, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_inf.model_status, ModelStatus.LOCALLY_INFEASIBLE)

                m_unb = SimpleNamespace(getStatus=lambda: "unbounded", getNSols=lambda: 0)
                r_unb = _interpret_scip_result(prob, m_unb, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_unb.model_status, UNDECIDED)

        # Discrete nonlinear types (MIQCP/MINLP) must map verified solutions to INTEGER_SOLUTION and infeasible to LOCALLY_INFEASIBLE
        for ptype in (ProblemType.MIQCP, ProblemType.MINLP):
            prob = OptimizationProblem(
                f"dnl_{ptype.value}", ptype, ObjSense.MIN, "z", 0,
                [VariableIR(0, "z", ()), VariableIR(1, "b", (), VarType.BINARY, 0.0, 1.0)],
                [EquationIR(0, "o", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(0), NLUnaryOp("sqr", NLVar(1))))],
            )
            with self.subTest(ptype=ptype):
                m_opt = SimpleNamespace(
                    getStatus=lambda: "optimal", getNSols=lambda: 1, getBestSol=lambda: "s",
                    getSolVal=lambda sol, v: 0.0, getDualbound=lambda: 0.0,
                )
                r_opt = _interpret_scip_result(prob, m_opt, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_opt.model_status, INTEGER_SOL)

                m_inf = SimpleNamespace(getStatus=lambda: "infeasible", getNSols=lambda: 0)
                r_inf = _interpret_scip_result(prob, m_inf, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_inf.model_status, ModelStatus.LOCALLY_INFEASIBLE)

                m_unb = SimpleNamespace(getStatus=lambda: "unbounded", getNSols=lambda: 0)
                r_unb = _interpret_scip_result(prob, m_unb, ["v0", "v1"], {}, 0.01, "scip", is_pure_lp=False)
                self.assertEqual(r_unb.model_status, UNDECIDED)

        # LOCALLY_INFEASIBLE must still be demoted to UNDECIDED when misjudged_rows flags 1e16 cancellation
        cancel_src = (
            "Variables x, z; x.lo = 0; x.up = 10; Equations o, c; "
            "o.. z =e= sqr(x); c.. x =g= (1e16 + 1) - 1e16; "
            "Model m /all/; Solve m using QCP min z;"
        )
        backend = DEFAULT_REGISTRY._solvers["scip"]
        fake_inf = SolveResult("scip", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_INFEASIBLE, message="SCIP status: infeasible")
        with (
            mock.patch.object(backend, "is_available", return_value=True),
            mock.patch.object(backend, "_solve_raw", return_value=fake_inf),
        ):
            checked = run_gams(cancel_src, solver="scip").solves[-1].result
        self.assertEqual(checked.model_status, ModelStatus.INTERMEDIATE_INFEASIBLE)  # no point
        self.assertIn("constants cancel", checked.message)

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
            self.assertEqual(checked.model_status, ModelStatus.INTERMEDIATE_INFEASIBLE, name)  # x = 0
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

    def test_psd_congruence_scaling_soc_and_non_dropping(self):
        def _in_soc(spec, x_vec: list[float], start: int, end: int) -> bool:
            A_dense = [[0.0] * spec.n_eff for _ in range(spec.A_rows_count)]
            for r, c, v in spec.A_triplets:
                A_dense[r][c] += v
            s = [spec.b[r] - sum(A_dense[r][c] * x_vec[c] for c in range(spec.n_eff)) for r in range(start, end)]
            return s[0] + 1e-12 >= math.sqrt(sum(val * val for val in s[1:]))

        # 1. Small-scale coupled quadratic 1e-14*(sqr(x) + x*y + sqr(y)) <= 1e-14 keeps rank-2 SOC & stays bounded
        prob_small = _qcp_from_gams("""
            Variables x, y, z;
            Equations obj, c1;
            obj.. z =e= -x - y;
            c1..  1e-14*(sqr(x) + x*y + sqr(y)) =l= 1e-14;
            Model m /all/;
            Solve m using QCP min z;
        """)
        spec_small = build_conic_spec(prob_small)
        self.assertEqual(spec_small.cones, [("soc", 4)])
        self.assertTrue(_in_soc(spec_small, [0.5, 0.5], 0, 4))
        self.assertFalse(_in_soc(spec_small, [1.0, 1.0], 0, 4))

        # 2. Tiny diagonal SOC 1e-17*sqr(x) <= 1e-17; x >= 0.5 scales UP cleanly (does not collapse 0.5 - d_scaled == 0.5)
        prob_tiny = _qcp_from_gams("""
            Variables x, z;
            Equations obj, c1, c2;
            obj.. z =e= x;
            c1..  1e-17*sqr(x) =l= 1e-17;
            c2..  x =g= 0.5;
            Model m /all/;
            Solve m using QCP min z;
        """)
        spec_tiny = build_conic_spec(prob_tiny)
        self.assertEqual(spec_tiny.cones, [("nonneg", 1), ("soc", 3)])
        # SOC rows start at index 1 (after the 1 nonneg row); d_scaled = -1.0 => b_0 = 1.5, b_1 = 0.5
        self.assertAlmostEqual(spec_tiny.b[1], 1.5, places=12)
        self.assertAlmostEqual(spec_tiny.b[2], 0.5, places=12)
        self.assertTrue(_in_soc(spec_tiny, [0.5], 1, 4))
        self.assertTrue(_in_soc(spec_tiny, [1.0], 1, 4))
        self.assertFalse(_in_soc(spec_tiny, [1.5], 1, 4))

        def _eff_vec(prob: OptimizationProblem, spec, values: dict[str, float]) -> list[float]:
            name_to_val = {k.lower(): v for k, v in values.items()}
            return [name_to_val.get(prob.variables[orig].full_name.lower(), 0.0) for orig in spec.eff_to_orig]

        # 3. Ill-conditioned 1e14*sqr(x) + sqr(y) + 0.01*x*y <= 1 keeps rank-2 SOC ('soc', 4), never drops y^2
        prob_ill = _qcp_from_gams("""
            Variables x, y, z;
            Equations obj, c1;
            obj.. z =e= -y;
            c1..  1e14*sqr(x) + sqr(y) + 0.01*x*y =l= 1;
            Model m /all/;
            Solve m using QCP min z;
        """)
        spec_ill = build_conic_spec(prob_ill)
        self.assertEqual(spec_ill.cones, [("soc", 4)])
        self.assertTrue(_in_soc(spec_ill, _eff_vec(prob_ill, spec_ill, {"x": 0.0, "y": 0.5}), 0, 4))
        self.assertFalse(_in_soc(spec_ill, _eff_vec(prob_ill, spec_ill, {"x": 0.0, "y": 2.0}), 0, 4))

        # 4. k = 41 subnormal indefinite (1.7e-162) AND k = 41 ill-conditioned indefinite (1e13) rejected with SolverError
        from fractions import Fraction as _F

        # Build a 3x3 indefinite block whose 2x2 principal minors are all positive (passes Cauchy-Schwarz, fails 3x3):
        # x0^2 + x1^2 + x2^2 - 1.5*(x0*x1 + x1*x2 + x0*x2) has eigenvalues (2.75, 2.75, -1.0) on H
        sub_scale = _F(1.7e-162)
        quad_sub_41: dict[tuple[int, int], _F] = {(i, i): sub_scale for i in range(41)}
        for pair in ((0, 1), (1, 2), (0, 2)):
            quad_sub_41[pair] = _F(-3, 2) * sub_scale
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            check_psd_and_factor_rows(quad_sub_41, 1, "subnormal_41", need_factor=False)

        quad_ill_41: dict[tuple[int, int], _F] = {(i, i): _F(1) for i in range(41)}
        quad_ill_41[(0, 0)] = _F(10**13)
        for pair in ((1, 2), (2, 3), (1, 3)):
            quad_ill_41[pair] = _F(-3, 2)
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            check_psd_and_factor_rows(quad_ill_41, 1, "illcond_41", need_factor=False)

        # 5. Exact 41-variable nonconvex QCP reproducer (min eigenvalue -5e-13) MUST be rejected with SolverError
        nonconvex_41_src = """
            Set i /i1*i41/;
            Alias (i, j);
            Variables x(i), z;
            Equation o;
            o.. z =e= 0.5*sum(i, sqr(x(i))) - 0.0250000000000125*sum((i,j)$(ord(i) < ord(j)), x(i)*x(j));
            Model m /all/;
            Solve m using QCP min z;
        """
        prob_nc41 = _qcp_from_gams(nonconvex_41_src)
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            build_conic_spec(prob_nc41)

        # Exact 41-variable borderline PSD (-0.025, rank 40, min eigenvalue 0) is proven PSD cleanly
        psd_41_src = """
            Set i /i1*i41/;
            Alias (i, j);
            Variables x(i), z;
            Equation o;
            o.. z =e= 0.5*sum(i, sqr(x(i))) - 0.025*sum((i,j)$(ord(i) < ord(j)), x(i)*x(j));
            Model m /all/;
            Solve m using QCP min z;
        """
        spec_psd41 = build_conic_spec(_qcp_from_gams(psd_41_src))
        self.assertIsNone(spec_psd41.infeasible_msg)

        # Coupled block exceeding _EXACT_PSD_LIMIT (81 vars) that cannot be proven strictly PD MUST raise SolverError
        quad_81_nonconvex: dict[tuple[int, int], _F] = {(i, i): _F(1, 2) for i in range(81)}
        off_81 = _F(-1, 80) - _F(1, 10**14)
        for i in range(81):
            for j in range(i + 1, 81):
                quad_81_nonconvex[(i, j)] = off_81
        with self.assertRaisesRegex(SolverError, "exact PSD limit|nonconvex"):
            check_psd_and_factor_rows(quad_81_nonconvex, 1, "nonconvex_81", need_factor=False)

        # Connected-component decomposition proves 100-var block-diagonal rank-deficient PSD (50 disjoint 2x2 blocks)
        quad_blocks_100: dict[tuple[int, int], _F] = {}
        for blk in range(50):
            a, b = 2 * blk, 2 * blk + 1
            quad_blocks_100[(a, a)] = _F(1)
            quad_blocks_100[(b, b)] = _F(1)
            quad_blocks_100[(a, b)] = _F(-2)
        rows_100 = check_psd_and_factor_rows(quad_blocks_100, 1, "blocks_100", need_factor=True)
        self.assertEqual(len(rows_100), 50)

        # math.ldexp overflow guard converts OverflowError into SolverError cleanly
        with self.assertRaisesRegex(SolverError, "extreme quadratic scaling"):
            _safe_ldexp(1.0, 2000, "overflow_test")

        # 6. Non-dropping guarantee: empty factorization for nonzero poly.quad must raise SolverError
        with mock.patch("opengams.solvers.clarabel.check_psd_and_factor_rows", return_value=[]):
            with self.assertRaisesRegex(SolverError, "refusing to drop quadratic terms"):
                build_conic_spec(prob_small)

    def test_qcp_kkt_stationarity_gate_and_fixed_var_reduced_costs(self):
        # 1. Unbounded QCPs with tiny linear slopes or coupled rank-deficient Hessians must fail
        # the exact LP recession check and demote to INTERMEDIATE_NONOPTIMAL.
        unbounded_cases = [
            "Variables x, y, z; Equation o; o.. z =e= 1e4*sqr(y - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e6*sqr(y - 1) - 1e-5*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e4*sqr(y - x - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e6*sqr(y - x - 1) - 1e-5*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e3*sqr(y - x - 1) - 5e-8*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e8*sqr(y - x - 1) - 1e-3*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, w, y, z; Equations o, c; o.. z =e= 1e6*sqr(y - 1) + x - 1.00001*w; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= sqr(y) - 1e-11*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; x.lo = 0; Equation o; o.. z =e= sqr(y) - 1e-11*x; Model m /all/; Solve m using QCP min z;",
            "Variables x1, x2, y, z; Equations o, c; o.. z =e= sqr(y) - 1e-11*x1; c.. x1 =e= x2; Model m /all/; Solve m using QCP min z;",
        ]
        solver = ClarabelSolver()
        for src in unbounded_cases:
            prob = _qcp_from_gams(src)
            spec = build_conic_spec(prob)
            # Simulate Clarabel falsely reporting Solved at y = 1 (or 0), all other vars = 0
            x_eff = [1.0 if prob.variables[orig].full_name == "y" else 0.0 for orig in spec.eff_to_orig]
            z_fake = [0.0] * spec.A_rows_count
            fake_sol = SimpleNamespace(status="SolverStatus.Solved", x=x_eff, z=z_fake, iterations=5)
            raw_res = _interpret_clarabel_result(prob, spec, fake_sol, 0.01, "clarabel")
            self.assertEqual(raw_res.model_status, ModelStatus.LOCALLY_OPTIMAL)
            with (
                mock.patch.object(solver, "is_available", return_value=True),
                mock.patch.object(solver, "_solve_raw", return_value=raw_res),
            ):
                gated = solver.solve(prob)
            self.assertEqual(gated.model_status, UNDECIDED, f"Expected UNDECIDED for {src}, got {gated}")
            self.assertEqual(gated.solve_status, SolveStatus.TERMINATED_BY_SOLVER)
            self.assertIn("recession direction", gated.message)

        # 1b. Bounded huge-box case: 1e4*sqr(y - x - 1) - 1e-6*x with x, y in [-1e9, 1e9]
        # Falsely claiming x=0, y=1, z=0 leaves exact Lagrangian dual gap ~1000.0 -> REJECTED!
        bounded_src = (
            "Variables x, y, z; x.lo = -1e9; x.up = 1e9; y.lo = -1e9; y.up = 1e9; "
            "Equation o; o.. z =e= 1e4*sqr(y - x - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;"
        )
        prob_bnd = _qcp_from_gams(bounded_src)
        spec_bnd = build_conic_spec(prob_bnd)
        x_bad_bnd = [1.0 if prob_bnd.variables[orig].full_name == "y" else 0.0 for orig in spec_bnd.eff_to_orig]
        res_bad_bnd = _interpret_clarabel_result(
            prob_bnd, spec_bnd,
            SimpleNamespace(status="SolverStatus.Solved", x=x_bad_bnd, z=[0.0] * spec_bnd.A_rows_count, iterations=5),
            0.01, "clarabel",
        )
        ok_bad_bnd, msg_bad_bnd = _verify_qcp_kkt(prob_bnd, res_bad_bnd, spec_bnd.orig_polys)
        self.assertFalse(ok_bad_bnd)
        self.assertIn("dual lower-bound", msg_bad_bnd)

        # At the true optimum x = 1e9 - 1, y = 1e9, exact z = -1000 + 1e-6, dual gap is ~5e-7 -> PASSES!
        x_good_bnd = [
            (1e9 if prob_bnd.variables[orig].full_name == "y" else 1e9 - 1.0) for orig in spec_bnd.eff_to_orig
        ]
        res_good_bnd = _interpret_clarabel_result(
            prob_bnd, spec_bnd,
            SimpleNamespace(status="SolverStatus.Solved", x=x_good_bnd, z=[0.0] * spec_bnd.A_rows_count, iterations=5),
            0.01, "clarabel",
        )
        self.assertAlmostEqual(res_good_bnd.objective_value, -1000.0 + 1e-6, places=4)
        ok_good_bnd, msg_good_bnd = _verify_qcp_kkt(prob_bnd, res_good_bnd, spec_bnd.orig_polys)
        self.assertTrue(ok_good_bnd, msg_good_bnd)

        # 1b2. Huge expanded quadratic shifts (2*a*k) must NEVER round away tiny linear slopes (-s) in Fraction dual bound
        for label, src_shift, x_map, duals_shift in (
            (
                "1e8_k1_1e-9_eq_1e9",
                "Variables x, w, y, z; w.lo=-1e9; w.up=1e9; Equations o, c; "
                "o.. z =e= 1e8*sqr(y - x - 1) - 1e-9*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                {"x": 0.0, "w": 0.0, "y": 1.0, "z": 0.0},
                [1.0, 0.0],
            ),
            (
                "1e8_k1000_5e-6_eq_1e9",
                "Variables x, w, y, z; w.lo=-1e9; w.up=1e9; Equations o, c; "
                "o.. z =e= 1e8*sqr(y - x - 1000) - 5e-6*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                {"x": 0.0, "w": 0.0, "y": 1000.0, "z": 0.0},
                [1.0, 0.0],
            ),
            (
                "1e10_k1000_1e-4_box_1e6",
                "Variables x, y, z; x.lo=-1e6; x.up=1e6; Equation o; "
                "o.. z =e= 1e10*sqr(y - x - 1000) - 1e-4*x; Model m /all/; Solve m using QCP min z;",
                {"x": 0.0, "y": 1000.0, "z": 0.0},
                [1.0],
            ),
            (
                "1e10_k1e6_1e-1_box_1e8",
                "Variables x, y, z; x.lo=-1e8; x.up=1e8; Equation o; "
                "o.. z =e= 1e10*sqr(y - x - 1e6) - 1e-1*x; Model m /all/; Solve m using QCP min z;",
                {"x": 0.0, "y": 1e6, "z": 0.0},
                [1.0],
            ),
        ):
            with self.subTest(case=label):
                p_sh = _qcp_from_gams(src_shift)
                pr_sh = [x_map[v.full_name] for v in p_sh.variables]
                res_sh = SolveResult(
                    "clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.0, pr_sh, duals=duals_shift
                )
                ok_sh, msg_sh = _verify_qcp_kkt(p_sh, res_sh)
                self.assertFalse(ok_sh, f"Expected dual-bound rejection for {label}: {msg_sh}")
                self.assertIn("dual lower-bound", msg_sh)

        # 1c. Ill-conditioned SOC 1e14*sqr(x) + sqr(y) + 0.01*x*y <= 1 with rc_x ~ 5e-3 passes via H_L completion
        ill_src = (
            "Variables x, y, z; Equations o, c; o.. z =e= -y; "
            "c.. 1e14*sqr(x) + sqr(y) + 0.01*x*y =l= 1; Model m /all/; Solve m using QCP min z;"
        )
        prob_ill = _qcp_from_gams(ill_src)
        primal_ill = [0.0] * prob_ill.num_vars
        for v in prob_ill.variables:
            if v.full_name == "x":
                primal_ill[v.col] = 2.5e-17  # produces rc_x ~ 5e-3 from 1e14 curvature
            elif v.full_name == "y":
                primal_ill[v.col] = 1.0
            else:
                primal_ill[v.col] = -1.0
        duals_ill = [1.0 if eq.full_name == "o" else -0.5 for eq in prob_ill.equations]
        res_ill = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, -1.0, primal_ill, duals=duals_ill)
        ok_ill, msg_ill = _verify_qcp_kkt(prob_ill, res_ill)
        self.assertTrue(ok_ill, msg_ill)

        # 1d. Coupled equality dual noise & epigraph SOC dual noise absorbed cleanly without false rejection
        eq_noise_prob = _qcp_from_gams(
            "Variables x, w, y, z; Equations o, c; o.. z =e= 1e6*sqr(y - 1) + x - w; c.. x =e= w; Model m /all/; Solve m using QCP min z;"
        )
        primal_eqn = [1.0 if v.full_name == "y" else 0.0 for v in eq_noise_prob.variables]
        duals_eqn = [1.0 if eq.full_name == "o" else (1.0 - 1e-9) for eq in eq_noise_prob.equations]
        ok_eqn, msg_eqn = _verify_qcp_kkt(
            eq_noise_prob,
            SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.0, primal_eqn, duals=duals_eqn),
        )
        self.assertTrue(ok_eqn, msg_eqn)

        epi_prob = _qcp_from_gams(
            "Variables x, t, z; Equations o, c; o.. z =e= t; c.. 0.5*sqr(x) - t =l= 0; Model m /all/; Solve m using QCP min z;"
        )
        primal_epi = [0.0] * epi_prob.num_vars
        duals_epi = [1.0 if eq.full_name == "o" else -(1.0 - 1e-9) for eq in epi_prob.equations]
        ok_epi, msg_epi = _verify_qcp_kkt(
            epi_prob,
            SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.0, primal_epi, duals=duals_epi),
        )
        self.assertTrue(ok_epi, msg_epi)

        # Active variable bound on convex quadratic objective: min (x - 2)^2 s.t. x in [0, 1] -> x* = 1, obj = 1
        act_bnd_prob = _qcp_from_gams(
            "Variables x, z; x.lo = 0; x.up = 1; Equation o; o.. z =e= sqr(x - 2); Model m /all/; Solve m using QCP min z;"
        )
        primal_ab = [1.0 for _ in act_bnd_prob.variables]
        ok_ab, msg_ab = _verify_qcp_kkt(
            act_bnd_prob,
            SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 1.0, primal_ab, duals=[1.0]),
        )
        self.assertTrue(ok_ab, msg_ab)

        # 1e. Seeded randomized well-scaled convex QCPs solved by built-in auglag must ALL pass _verify_qcp_kkt
        import random

        rng = random.Random(20260402)
        for trial in range(16):
            n_vars = rng.randint(2, 3)
            vnames = [f"x{i}" for i in range(n_vars)]
            mode = trial % 4
            q_terms = []
            for _ in range(n_vars if mode in (0, 2) else 1):
                coeffs = [round(rng.uniform(-1.5, 1.5), 2) for _ in range(n_vars)]
                if all(abs(c) < 0.25 for c in coeffs):
                    coeffs[0] = 1.0
                shift = round(rng.uniform(-1.0, 1.0), 2)
                inner = " + ".join(f"({c})*{v}" for c, v in zip(coeffs, vnames))
                q_terms.append(f"sqr({inner} - ({shift}))")
            if mode in (0, 2):
                q_terms.append(" + ".join(f"0.25*sqr({v})" for v in vnames))
            lin_terms = " + ".join(f"({round(rng.uniform(-2.0, 2.0), 2)})*{v}" for v in vnames)
            lines = [f"Variables {', '.join(vnames)}, z;"]
            if mode == 1:
                for v in vnames:
                    lo = round(rng.uniform(-2.0, -0.3), 2)
                    up = round(rng.uniform(0.3, 2.0), 2)
                    lines.append(f"{v}.lo = {lo}; {v}.up = {up};")
            if mode == 2:
                lines.append("Equations o, eq1, soc1;")
                lines.append(f"o.. z =e= 10 - ({' + '.join(q_terms)}) + ({lin_terms});")
                lines.append(f"eq1.. {vnames[0]} + {vnames[1]} =e= {round(rng.uniform(-0.5, 0.5), 2)};")
                lines.append(f"soc1.. {' + '.join(f'sqr({v})' for v in vnames)} =l= {round(rng.uniform(4.0, 8.0), 2)};")
                sense = "maximizing"
            elif mode == 3:
                lines.append("Equations o, soc1, lin1;")
                lines.append(f"o.. z =e= {lin_terms};")
                lines.append(f"soc1.. {round(rng.uniform(4.0, 10.0), 2)} - ({' + '.join(f'sqr({v})' for v in vnames)}) =g= 0;")
                lines.append(f"lin1.. {vnames[0]} - {vnames[1]} =l= {round(rng.uniform(0.5, 2.0), 2)};")
                sense = "minimizing"
            else:
                lines.append("Equations o, soc1, lin1;")
                lines.append(f"o.. z =e= {' + '.join(q_terms)} + ({lin_terms});")
                lines.append(f"soc1.. {' + '.join(f'sqr({v})' for v in vnames)} =l= {round(rng.uniform(4.0, 10.0), 2)};")
                lines.append(f"lin1.. {' + '.join(vnames)} =l= {round(rng.uniform(0.5, 3.0), 2)};")
                sense = "minimizing"
            lines.append("Model m /all/;")
            lines.append(f"Solve m using QCP {sense} z;")
            src = "\n".join(lines)
            prob_r = _qcp_from_gams(src)
            res_r = run_gams(src, solver="auglag").solves[-1].result
            self.assertIn(res_r.model_status, (OPTIMAL, ModelStatus.LOCALLY_OPTIMAL), f"auglag trial={trial}: {res_r.message}")
            ok_r, msg_r = _verify_qcp_kkt(prob_r, res_r)
            self.assertTrue(ok_r, f"trial={trial} mode={mode} failed _verify_qcp_kkt: {msg_r}")

        # 2. Dual sign violation & complementary slackness violation caught by _verify_qcp_kkt
        prob_ball = _qcp_from_gams(
            "Variables x, z; Equations o, c; o.. z =e= -x; c.. sqr(x) =l= 4; Model m /all/; Solve m using QCP min z;"
        )
        primal_ball = [2.0 if v.full_name == "x" else -2.0 for v in prob_ball.variables]
        duals_good = [1.0 if eq.full_name == "o" else -0.25 for eq in prob_ball.equations]
        duals_bad_sign = [1.0 if eq.full_name == "o" else 0.25 for eq in prob_ball.equations]
        # Valid KKT point: x=2, z=-2, y_o=1, y_c=-0.25
        good_ball = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, -2.0, primal_ball, duals=duals_good)
        ok_good, msg_good = _verify_qcp_kkt(prob_ball, good_ball)
        self.assertTrue(ok_good, msg_good)
        # Wrong dual sign (y_c = +0.25 on =l= for MIN)
        bad_sign = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, -2.0, primal_ball, duals=duals_bad_sign)
        self.assertFalse(_verify_qcp_kkt(prob_ball, bad_sign)[0])
        # Complementary slackness failure (x=0 -> slack=-4, yet y_c=-0.25 != 0)
        bad_comp = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.0, [0.0, 0.0], duals=duals_good)
        self.assertFalse(_verify_qcp_kkt(prob_ball, bad_comp)[0])

        # 3. Fixed variables in quadratic objective & constraint receive exact un-substituted reduced costs
        fixed_cases = [
            (
                "Variables x, y, z; x.fx = 3; Equation o; o.. z =e= sqr(x) + sqr(y - 1); Model m /all/; Solve m using QCP min z;",
                {"x": 3.0, "y": 1.0},
                6.0,
            ),
            (
                "Variables x, y, z; x.fx = 3; y.lo = -10; y.up = 10; Equation o; o.. z =e= x*y + sqr(y); Model m /all/; Solve m using QCP min z;",
                {"x": 3.0, "y": -1.5},
                -1.5,
            ),
        ]
        for src, vals, expected_xm in fixed_cases:
            prob = _qcp_from_gams(src)
            spec = build_conic_spec(prob)
            x_eff = [vals[prob.variables[orig].full_name] for orig in spec.eff_to_orig]
            fake_sol = SimpleNamespace(status="SolverStatus.Solved", x=x_eff, z=[0.0] * spec.A_rows_count, iterations=3)
            res = _interpret_clarabel_result(prob, spec, fake_sol, 0.01, "clarabel")
            self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
            x_col = next(v.col for v in prob.variables if v.full_name == "x")
            self.assertAlmostEqual(res.reduced_costs[x_col], expected_xm, places=6)
            ok_kkt, kkt_msg = _verify_qcp_kkt(prob, res, spec.orig_polys)
            self.assertTrue(ok_kkt, kkt_msg)

        # Fixed variable inside a quadratic constraint: x.fx = 2; c.. sqr(x) + sqr(y) =l= 10; o.. z =e= -y
        qcons_src = (
            "Variables x, y, z; x.fx = 2; Equations o, c; "
            "o.. z =e= -y; c.. sqr(x) + sqr(y) =l= 10; Model m /all/; Solve m using QCP min z;"
        )
        prob_qc = _qcp_from_gams(qcons_src)
        spec_qc = build_conic_spec(prob_qc)
        y_opt = math.sqrt(6.0)
        x_eff_qc = [2.0 if prob_qc.variables[orig].full_name == "x" else y_opt for orig in spec_qc.eff_to_orig]
        # Build Clarabel z matching exact dual y_c = -1/(2*sqrt(6)) on the SOC block
        z_qc = [0.0] * spec_qc.A_rows_count
        for eq_row, kind, factor, z_start, _ in spec_qc.eq_dual_map:
            if kind == "soc":
                y_c = -1.0 / (2.0 * y_opt)
                z_qc[z_start] = y_c / factor  # z_0 + z_1 = y_c / factor
        res_qc = _interpret_clarabel_result(
            prob_qc, spec_qc, SimpleNamespace(status="SolverStatus.Solved", x=x_eff_qc, z=z_qc, iterations=4), 0.01, "clarabel"
        )
        x_col_qc = next(v.col for v in prob_qc.variables if v.full_name == "x")
        self.assertAlmostEqual(res_qc.reduced_costs[x_col_qc], 2.0 / y_opt, places=6)
        ok_qc, msg_qc = _verify_qcp_kkt(prob_qc, res_qc, spec_qc.orig_polys)
        self.assertTrue(ok_qc, msg_qc)

    def test_constant_power_domain_and_overflow_guards(self):
        for base, exp in ((-2.0, 0.5), (-2.0, 1.4), (0.0, -1.0), (1e200, 10.0)):
            eq = EquationIR(
                0, "bad_pow", (), EqSense.EQ, is_linear=False,
                nl_node=NLBinOp("-", NLVar(0), NLBinOp("**", NLConst(base), NLConst(exp))),
            )
            with self.subTest(base=base, exp=exp), self.assertRaises(SolverError):
                extract_quadratic_poly(eq)
        # Exact integer exponent on negative constant base succeeds cleanly
        eq_ok = EquationIR(
            0, "ok_pow", (), EqSense.EQ, is_linear=False,
            nl_node=NLBinOp("-", NLVar(0), NLBinOp("**", NLConst(-2.0), NLConst(3.0))),
        )
        poly_ok = extract_quadratic_poly(eq_ok)
        self.assertEqual(float(poly_ok.const), 8.0)

    def test_qcp_almost_solved_and_dual_infeasible_verification_gates(self):
        prob_qcp = _qcp_from_gams(
            "Variables x, z; Equations o, c; o.. z =e= sqr(x); c.. sqr(x) =l= 4; Model m /all/; Solve m using QCP min z;"
        )
        spec_qcp = build_conic_spec(prob_qcp)

        # AlmostSolved with missing obj_val / obj_val_dual -> demoted to UNDECIDED
        s_missing = SimpleNamespace(status="SolverStatus.AlmostSolved", x=[0.0], z=[0.0, 0.0, 0.0], iterations=5)
        r_missing = _interpret_clarabel_result(prob_qcp, spec_qcp, s_missing, 0.01, "clarabel")
        self.assertEqual(r_missing.model_status, UNDECIDED)

        # AlmostSolved with large primal-dual gap -> demoted to UNDECIDED
        s_bad_gap = SimpleNamespace(
            status="SolverStatus.AlmostSolved", x=[0.0], z=[0.0, 0.0, 0.0],
            obj_val=1.0, obj_val_dual=0.99, iterations=5,
        )
        r_bad_gap = _interpret_clarabel_result(prob_qcp, spec_qcp, s_bad_gap, 0.01, "clarabel")
        self.assertEqual(r_bad_gap.model_status, UNDECIDED)

        # AlmostSolved within default tolerances -> LOCALLY_OPTIMAL (never blindly OPTIMAL)
        s_tight_gap = SimpleNamespace(
            status="SolverStatus.AlmostSolved", x=[0.0], z=[0.0, 0.0, 0.0],
            obj_val=0.0, obj_val_dual=-1e-8, iterations=5,
        )
        r_tight = _interpret_clarabel_result(prob_qcp, spec_qcp, s_tight_gap, 0.01, "clarabel")
        self.assertEqual(r_tight.model_status, ModelStatus.LOCALLY_OPTIMAL)

        # AlmostSolved with strict optCa = 0, optCr = 0 and nonzero gap -> demoted to UNDECIDED
        prob_qcp.options = {"optca": 0.0, "optcr": 0.0}
        r_strict = _interpret_clarabel_result(prob_qcp, spec_qcp, s_tight_gap, 0.01, "clarabel")
        self.assertEqual(r_strict.model_status, UNDECIDED)

        def _eff_vec(prob: OptimizationProblem, spec, values: dict[str, float]) -> list[float]:
            name_to_val = {k.lower(): v for k, v in values.items()}
            return [name_to_val.get(prob.variables[orig].full_name.lower(), 0.0) for orig in spec.eff_to_orig]

        # QCP DualInfeasible verification gate: infeasible auxiliary point must NOT certify UNBOUNDED
        prob_unb = _qcp_from_gams(
            "Variables x, y, z; Equations o, c; o.. z =e= -y; c.. sqr(x) =l= 1; Model m /all/; Solve m using QCP min z;"
        )
        spec_unb = build_conic_spec(prob_unb)
        base_unb = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, UNBOUNDED, message="Clarabel status: DualInfeasible")
        bad_feas = SimpleNamespace(status="SolverStatus.Solved", x=_eff_vec(prob_unb, spec_unb, {"x": 5.0, "y": 0.0}))
        r_bad_unb = _verify_qcp_dual_infeasible(prob_unb, spec_unb, base_unb, bad_feas)
        self.assertEqual(r_bad_unb.model_status, UNDECIDED)
        self.assertIn("failed verification", r_bad_unb.message)

        # Verified feasible auxiliary point preserves UNBOUNDED
        base_unb2 = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, UNBOUNDED, message="Clarabel status: DualInfeasible")
        good_feas = SimpleNamespace(status="SolverStatus.Solved", x=_eff_vec(prob_unb, spec_unb, {"x": 0.5, "y": 0.0}))
        r_good_unb = _verify_qcp_dual_infeasible(prob_unb, spec_unb, base_unb2, good_feas)
        self.assertEqual(r_good_unb.model_status, UNBOUNDED)

        # Misjudged cancellation at feasibility point must demote UNBOUNDED to UNDECIDED
        cancel_unb_src = (
            "Variables x, y, z; x.lo = 0; x.up = 10; Equations o, c1, c2; "
            "o.. z =e= -y; c1.. sqr(x) =l= 4; c2.. x =g= (1e16 + 1) - 1e16; "
            "Model m /all/; Solve m using QCP min z;"
        )
        cu_results: list[SolveResult] = []

        def _run_cu(prob_cu: OptimizationProblem, solver_name=None):
            spec_cu = build_conic_spec(prob_cu)
            base_cu = SolveResult("clarabel", SolveStatus.NORMAL_COMPLETION, UNBOUNDED, message="Clarabel status: DualInfeasible")
            res_cu = _verify_qcp_dual_infeasible(
                prob_cu, spec_cu, base_cu,
                SimpleNamespace(status="SolverStatus.Solved", x=_eff_vec(prob_cu, spec_cu, {"x": 0.5, "y": 0.0})),
            )
            cu_results.append(res_cu)
            return res_cu

        # The check needs the running program of the Python engine
        with mock.patch.object(DEFAULT_REGISTRY, "solve", side_effect=_run_cu), mock.patch.dict(os.environ, OPENGAMS_BACKEND="python"):
            run_gams(cancel_unb_src)
        self.assertEqual(len(cu_results), 1)
        self.assertEqual(cu_results[0].model_status, UNDECIDED)
        self.assertIn("constants cancel", cu_results[0].message)


# ---------------------------------------------------------------------------
# Live SCIP Tests (executed in CI when pyscipopt is installed)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_SCIP, "pyscipopt not installed")
class TestSCIPLive(unittest.TestCase):
    def test_lp_min_max_and_duals(self):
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
            ctx = run_gams(src, solver="scip")
            res = ctx.solves[-1].result
            self.assertEqual((res.solver_name, res.model_status), ("scip", OPTIMAL), res.message)
            self.assertAlmostEqual(res.objective_value, expected_obj, places=6)
            self.assertAlmostEqual(ctx.eqs["c1"].marginal[()], expected_dual, places=5)
            self.assertAlmostEqual(ctx.vars["x"].marginal[()], expected_rc_x, places=5)
            self.assertAlmostEqual(ctx.vars["y"].marginal[()], expected_rc_y, places=5)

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
        self.assertAlmostEqual(r_mip.objective_value, 26.0, places=5)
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
        self.assertEqual(r_miqcp.model_status, INTEGER_SOL, r_miqcp.message)
        self.assertAlmostEqual(r_miqcp.objective_value, 0.16, places=4)
        self.assertEqual(r_rmiqcp.model_status, ModelStatus.LOCALLY_OPTIMAL, r_rmiqcp.message)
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
        self.assertEqual(r_qcp.model_status, ModelStatus.LOCALLY_OPTIMAL, r_qcp.message)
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
        self.assertEqual(r_nlp.model_status, ModelStatus.LOCALLY_OPTIMAL, r_nlp.message)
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
        self.assertEqual(r_minlp.model_status, INTEGER_SOL, r_minlp.message)
        self.assertEqual(r_rminlp.model_status, ModelStatus.LOCALLY_OPTIMAL, r_rminlp.message)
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

        # 4. Subnormal nonconvex MIQCP must NEVER be certified global OPTIMAL
        sub_miqcp_src = (
            "Binary Variables x, y; Variable z; Equation o; "
            "o.. z =e= 1.7e-162*(sqr(x) - sqr(y)); "
            "Model m /all/; Solve m using MIQCP min z;"
        )
        r_sub = run_gams(sub_miqcp_src, solver="scip").solves[-1].result
        self.assertNotEqual(r_sub.model_status, OPTIMAL, r_sub.message)

        # 5. Nonlinear infeasible model reports LOCALLY_INFEASIBLE (never proven INFEASIBLE / INTEGER_INFEASIBLE)
        inf_qcp = (
            "Variables x, z; Equations o, c1, c2; "
            "o.. z =e= sqr(x); c1.. sqr(x) =l= 1; c2.. x =g= 5; "
            "Model m /all/; Solve m using QCP min z;"
        )
        r_inf_qcp = run_gams(inf_qcp, solver="scip").solves[-1].result
        self.assertEqual(r_inf_qcp.model_status, ModelStatus.LOCALLY_INFEASIBLE, r_inf_qcp.message)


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
        self.assertEqual(r_min.model_status, ModelStatus.LOCALLY_OPTIMAL, r_min.message)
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
        self.assertEqual(r_max.model_status, ModelStatus.LOCALLY_OPTIMAL, r_max.message)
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
        self.assertEqual(r1.model_status, ModelStatus.LOCALLY_OPTIMAL, r1.message)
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
        self.assertEqual(r2.model_status, ModelStatus.LOCALLY_OPTIMAL, r2.message)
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
        if r_cancel.model_status == ModelStatus.LOCALLY_OPTIMAL:  # Rust gives Clarabel the exact constant, 1
            self.assertAlmostEqual(r_cancel.objective_value, 1.0, places=6)
        else:
            self.assertNotEqual(r_cancel.model_status, OPTIMAL, r_cancel.message)

        zero_gap_src = (
            "Positive Variables x, y; Variable z; Equations o, e, f; "
            "o.. z =e= x; e.. y =l= 0; f.. y =g= 1e-9; "
            "Model m /all/; m.optCa = 0; m.optCr = 0; Solve m using LP min z;"
        )
        r_zero = run_gams(zero_gap_src, solver="clarabel").solves[-1].result
        self.assertNotEqual(r_zero.model_status, OPTIMAL, r_zero.message)

    def test_scaling_reproducers_live(self):
        # 1. Small-scale coupled QCP stays bounded (NOT UNBOUNDED)
        small_src = """
            Variables x, y, z;
            Equations o, c;
            o.. z =e= -x - y;
            c.. 1e-14*(sqr(x) + x*y + sqr(y)) =l= 1e-14;
            Model m /all/;
            Solve m using QCP min z;
        """
        r_small = run_gams(small_src, solver="clarabel").solves[-1].result
        self.assertEqual(r_small.model_status, ModelStatus.LOCALLY_OPTIMAL, r_small.message)
        self.assertAlmostEqual(r_small.objective_value, -2.0 / math.sqrt(3.0), places=4)

        # 2. Tiny diagonal SOC 1e-17*sqr(x) <= 1e-17; x >= 0.5 -> feasible optimal x = 0.5 (NOT INFEASIBLE)
        tiny_src = """
            Variables x, z;
            Equations o, c1, c2;
            o..  z =e= x;
            c1.. 1e-17*sqr(x) =l= 1e-17;
            c2.. x =g= 0.5;
            Model m /all/;
            Solve m using QCP min z;
        """
        r_tiny = run_gams(tiny_src, solver="clarabel").solves[-1].result
        self.assertEqual(r_tiny.model_status, ModelStatus.LOCALLY_OPTIMAL, r_tiny.message)
        self.assertAlmostEqual(r_tiny.objective_value, 0.5, places=5)

        # 3. Ill-conditioned 1e14*sqr(x) + sqr(y) + 0.01*x*y <= 1 stays bounded in y (never drops y^2)
        ill_src = """
            Variables x, y, z;
            Equations o, c;
            o.. z =e= -y;
            c.. 1e14*sqr(x) + sqr(y) + 0.01*x*y =l= 1;
            Model m /all/;
            Solve m using QCP min z;
        """
        r_ill = run_gams(ill_src, solver="clarabel").solves[-1].result
        self.assertEqual(r_ill.model_status, ModelStatus.LOCALLY_OPTIMAL, r_ill.message)
        self.assertAlmostEqual(r_ill.objective_value, -1.0, places=3)

        # 4. k = 41 subnormal indefinite, ill-conditioned indefinite, and exact -5e-13 indefinite rejected live
        from fractions import Fraction as _F

        sub_scale = _F(1.7e-162)
        quad_sub_41 = {(i, i): sub_scale for i in range(41)}
        for pair in ((0, 1), (1, 2), (0, 2)):
            quad_sub_41[pair] = _F(-3, 2) * sub_scale
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            check_psd_and_factor_rows(quad_sub_41, 1, "subnormal_41_live", need_factor=False)

        quad_ill_41 = {(i, i): _F(1) for i in range(41)}
        quad_ill_41[(0, 0)] = _F(10**13)
        for pair in ((1, 2), (2, 3), (1, 3)):
            quad_ill_41[pair] = _F(-3, 2)
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            check_psd_and_factor_rows(quad_ill_41, 1, "illcond_41_live", need_factor=False)

        nonconvex_41_live = """
            Set i /i1*i41/;
            Alias (i, j);
            Variables x(i), z;
            Equation o;
            o.. z =e= 0.5*sum(i, sqr(x(i))) - 0.0250000000000125*sum((i,j)$(ord(i) < ord(j)), x(i)*x(j));
            Model m /all/;
            Solve m using QCP min z;
        """
        with self.assertRaisesRegex(SolverError, "nonconvex"):
            run_gams(nonconvex_41_live, solver="clarabel")

    def test_unbounded_small_slope_qcp_and_fixed_var_reduced_costs_live(self):
        # Unbounded QCPs with tiny linear slopes or coupled rank-deficient Hessians must NEVER be certified OPTIMAL/LOCALLY_OPTIMAL
        for src in (
            "Variables x, y, z; Equation o; o.. z =e= 1e4*sqr(y - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e6*sqr(y - 1) - 1e-5*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e4*sqr(y - x - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e6*sqr(y - x - 1) - 1e-5*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e3*sqr(y - x - 1) - 5e-8*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e8*sqr(y - x - 1) - 1e-3*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e8*sqr(y - x - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= 1e4*sqr(y - x - 1000) - 1e-7*x; Model m /all/; Solve m using QCP min z;",
            "Variables x, w, y, z; Equations o, c; o.. z =e= 1e6*sqr(y - 1) + x - 1.00001*w; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
            "Variables x, y, z; Equation o; o.. z =e= sqr(y) - 1e-11*x; Model m /all/; Solve m using QCP min z;",
        ):
            with self.subTest(src=src):
                r = run_gams(src, solver="clarabel").solves[-1].result
                self.assertNotIn(r.model_status, (OPTIMAL, ModelStatus.LOCALLY_OPTIMAL), r.message)
                self.assertIn(r.model_status, (UNBOUNDED, UNDECIDED), r.message)

        # Bounded large-box rank-deficient QCPs (including via linear equality coupling x =e= w)
        # must NEVER falsely certify z ~ 0 as LOCALLY_OPTIMAL
        for bounded_src, target_upper in (
            (
                "Variables x, y, z; x.lo = -1e9; x.up = 1e9; y.lo = -1e9; y.up = 1e9; "
                "Equation o; o.. z =e= 1e4*sqr(y - x - 1) - 1e-6*x; Model m /all/; Solve m using QCP min z;",
                -999.0,
            ),
            (
                "Variables x, w, y, z; w.lo = -1e9; w.up = 1e9; "
                "Equations o, c; o.. z =e= 1e6*sqr(y - x - 1) - 2e-8*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                -19.9,
            ),
            (
                "Variables x, w, y, z; w.lo = -1e5; w.up = 1e5; "
                "Equations o, c; o.. z =e= 1e8*sqr(y - x - 1) - 1e-6*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                -0.099,
            ),
            (
                "Variables x, w, y, z; w.lo = -1e9; w.up = 1e9; "
                "Equations o, c; o.. z =e= 1e8*sqr(y - x - 1) - 1e-9*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                -0.99,
            ),
            (
                "Variables x, w, y, z; w.lo = -1e9; w.up = 1e9; "
                "Equations o, c; o.. z =e= 1e8*sqr(y - x - 1000) - 5e-6*x; c.. x =e= w; Model m /all/; Solve m using QCP min z;",
                -4999.0,
            ),
            (
                "Variables x, y, z; x.lo = -1e6; x.up = 1e6; "
                "Equation o; o.. z =e= 1e10*sqr(y - x - 1000) - 1e-4*x; Model m /all/; Solve m using QCP min z;",
                -99.9,
            ),
            (
                "Variables x, y, z; x.lo = -1e8; x.up = 1e8; "
                "Equation o; o.. z =e= 1e10*sqr(y - x - 1e6) - 1e-1*x; Model m /all/; Solve m using QCP min z;",
                -9.99e6,
            ),
        ):
            with self.subTest(bounded_src=bounded_src):
                r_bh = run_gams(bounded_src, solver="clarabel").solves[-1].result
                self.assertNotEqual(r_bh.model_status, OPTIMAL, r_bh.message)
                if r_bh.model_status == ModelStatus.LOCALLY_OPTIMAL:
                    self.assertIsNotNone(r_bh.objective_value)
                    self.assertLess(r_bh.objective_value, target_upper, r_bh.message)
                else:
                    self.assertEqual(r_bh.model_status, UNDECIDED, r_bh.message)

        # Fixed variables in quadratic objective & quadratic constraint match auglag reduced costs exactly
        for src, expected_xm in (
            (
                "Variables x, y, z; x.fx = 3; Equation o; o.. z =e= sqr(x) + sqr(y - 1); Model m /all/; Solve m using QCP min z;",
                6.0,
            ),
            (
                "Variables x, y, z; x.fx = 3; y.lo = -10; y.up = 10; Equation o; o.. z =e= x*y + sqr(y); Model m /all/; Solve m using QCP min z;",
                -1.5,
            ),
            (
                "Variables x, y, z; x.fx = 2; Equations o, c; o.. z =e= -y; c.. sqr(x) + sqr(y) =l= 10; Model m /all/; Solve m using QCP min z;",
                2.0 / math.sqrt(6.0),
            ),
        ):
            with self.subTest(src=src):
                ctx_c = run_gams(src, solver="clarabel")
                ctx_a = run_gams(src, solver="auglag")
                r_c = ctx_c.solves[-1].result
                self.assertEqual(r_c.model_status, ModelStatus.LOCALLY_OPTIMAL, r_c.message)
                self.assertAlmostEqual(ctx_c.vars["x"].marginal[()], expected_xm, places=4)
                self.assertAlmostEqual(ctx_c.vars["x"].marginal[()], ctx_a.vars["x"].marginal[()], places=4)

    def test_randomized_well_scaled_convex_qcp_not_demoted_live(self):
        import random

        rng = random.Random(20260401)
        for trial in range(24):
            n_vars = rng.randint(2, 4)
            vnames = [f"x{i}" for i in range(n_vars)]
            mode = trial % 4

            # Build guaranteed PSD quadratic form sum_r sqr(sum_j a_rj * x_j - shift_r)
            n_factors = n_vars if mode in (0, 2) else max(1, n_vars - 1)
            q_terms = []
            for _ in range(n_factors):
                coeffs = [round(rng.uniform(-2.0, 2.0), 2) for _ in range(n_vars)]
                if all(abs(c) < 0.2 for c in coeffs):
                    coeffs[0] = 1.0
                shift = round(rng.uniform(-2.0, 2.0), 2)
                inner = " + ".join(f"({c})*{v}" for c, v in zip(coeffs, vnames))
                q_terms.append(f"sqr({inner} - ({shift}))")
            # Add small ridge on mode 0/2 so strictly convex; leave rank-deficient on mode 1/3 with bounds or SOC
            if mode in (0, 2):
                q_terms.append(" + ".join(f"0.2*sqr({v})" for v in vnames))
            lin_terms = " + ".join(f"({round(rng.uniform(-3.0, 3.0), 2)})*{v}" for v in vnames)

            lines = [f"Variables {', '.join(vnames)}, z;"]
            if mode == 1:
                # Box-bounded variables containing 0 so all constraints are strictly feasible
                for v in vnames:
                    lo = round(rng.uniform(-2.0, -0.3), 2)
                    up = round(rng.uniform(0.3, 2.0), 2)
                    lines.append(f"{v}.lo = {lo}; {v}.up = {up};")

            if mode == 2:
                # MAX concave quadratic objective + linear equality + SOC ball
                lines.append("Equations o, eq1, soc1;")
                lines.append(f"o.. z =e= 10 - ({' + '.join(q_terms)}) + ({lin_terms});")
                lines.append(f"eq1.. {vnames[0]} + {vnames[1]} =e= {round(rng.uniform(-0.5, 0.5), 2)};")
                rad = round(rng.uniform(4.0, 9.0), 2)
                lines.append(f"soc1.. {' + '.join(f'sqr({v})' for v in vnames)} =l= {rad};")
                sense = "maximizing"
            elif mode == 3:
                # Linear objective + strictly convex SOC constraint (=g= concave form) + linear inequality
                lines.append("Equations o, soc1, lin1;")
                lines.append(f"o.. z =e= {lin_terms};")
                rad = round(rng.uniform(4.0, 12.0), 2)
                lines.append(f"soc1.. {rad} - ({' + '.join(f'sqr({v})' for v in vnames)}) =g= 0;")
                lines.append(f"lin1.. {vnames[0]} - {vnames[1]} =l= {round(rng.uniform(0.5, 2.0), 2)};")
                sense = "minimizing"
            else:
                # Convex QP objective + SOC constraint + linear inequality
                lines.append("Equations o, soc1, lin1;")
                lines.append(f"o.. z =e= {' + '.join(q_terms)} + ({lin_terms});")
                rad = round(rng.uniform(5.0, 15.0), 2)
                lines.append(f"soc1.. {' + '.join(f'sqr({v})' for v in vnames)} =l= {rad};")
                lines.append(f"lin1.. {' + '.join(vnames)} =l= {round(rng.uniform(1.0, 4.0), 2)};")
                sense = "minimizing"

            lines.append("Model m /all/;")
            lines.append(f"Solve m using QCP {sense} z;")
            src = "\n".join(lines)
            with self.subTest(trial=trial, mode=mode):
                res = run_gams(src, solver="clarabel").solves[-1].result
                self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL, f"trial={trial} failed: {res.message}")
                self.assertTrue(res.has_feasible_solution)


if __name__ == "__main__":
    unittest.main()
