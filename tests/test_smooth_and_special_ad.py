"""Tests for smooth math functions (sllog10, sqlog10, slrec, sqrec) and special function AD
(arctan2, gamma, loggamma, binomial): numeric evaluation, exact 1st/2nd derivatives,
end-to-end NLP/CNS/MCP solves, Bonmin rejection, and outward-rounded interval certification.
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import random
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from opengams.errors import EvaluationError, OpenGAMSError, SolverError
from opengams.gdx.model import is_na
from opengams.ir import EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, VariableIR, misjudged_rows
from opengams.lang.ad import (
    NLBinOp,
    NLConst,
    NLFunction,
    NLSmoothUnary,
    NLUnaryOp,
    NLVar,
    SMOOTH_UNARY_DEFAULTS,
    digamma,
    remap_columns,
    smooth_unary_value,
    trigamma,
)
from opengams.lang.arith import FUNCTIONS
from opengams.lang.precise import _amplified, loses_constants, precise_interval
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.bonmin import export_nl
from opengams.solvers.ipopt import IPOPTSolver

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
HAS_IPOPT = IPOPTSolver().is_available()
NLP_SOLVERS = ("auglag", "ipopt") if HAS_IPOPT else ("auglag",)
SQUARE_SOLVERS = ("mcp", "ipopt") if HAS_IPOPT else ("mcp",)
GOOD = (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTEGER_SOLUTION, ModelStatus.SOLVED)
UNDECIDED = (ModelStatus.INTERMEDIATE_NONOPTIMAL,)
LN10 = math.log(10.0)
EULER_GAMMA = 0.5772156649015328606


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def run_source(self, source: str, solver: str | None = None):
        return GAMSRuntime(base_dir=str(self.dir), forced_solver=solver).run_source(source)

    def scalar(self, expr: str, preamble: str = "") -> float:
        ctx = self.run_source(f"{preamble}\nScalar r; r = {expr};")
        return ctx.params["r"].get(())

    def solved(self, source: str, solver: str | None = None):
        ctx = self.run_source(source, solver)
        self.assertTrue(ctx.solves)
        for solve in ctx.solves:
            self.assertIn(solve.result.model_status, GOOD, f"{solve.result.solver_name}: {solve.result.message}")
        return ctx

    def compile_eq(self, expr: str):
        ctx = GAMSRuntime(check_only=True).run_source(
            f"Variables x, y, z; Equation e; e.. {expr} =e= z; Model m /all/; Solve m using nlp min z;"
        )
        problem = ctx.solves[0].problem
        return problem, ctx.vars["x"].columns.get((), -1), ctx.vars["y"].columns.get((), -1)


class ConstantAndExtendedArithTests(BaseCase):
    def test_smooth_unary_exact_gams_values(self):
        s = 0.5
        for x in (2.0, 0.5, 0.25, 0.0, -0.75):
            t = (x - s) / s
            exp_sllog10 = math.log10(x) if x >= s else (math.log(s) + t) / LN10
            exp_sqlog10 = math.log10(x) if x >= s else (math.log(s) + t - 0.5 * t * t) / LN10
            exp_slrec = 1.0 / x if x >= s else 1.0 / s - (x - s) / (s * s)
            exp_sqrec = 1.0 / x if x >= s else 1.0 / s - (x - s) / (s * s) + (x - s) ** 2 / (s ** 3)
            for name, expected in (
                ("sllog10", exp_sllog10),
                ("sqlog10", exp_sqlog10),
                ("slrec", exp_slrec),
                ("sqrec", exp_sqrec),
            ):
                with self.subTest(name=name, x=x):
                    got = self.scalar(f"{name}({x}, {s})")
                    self.assertAlmostEqual(got, expected, delta=1e-13 * max(1.0, abs(expected)))

    def test_smooth_unary_official_defaults(self):
        self.assertEqual(SMOOTH_UNARY_DEFAULTS["sllog10"], 1e-150)
        self.assertEqual(SMOOTH_UNARY_DEFAULTS["sqlog10"], 1e-150)
        self.assertEqual(SMOOTH_UNARY_DEFAULTS["slrec"], 1e-10)
        self.assertEqual(SMOOTH_UNARY_DEFAULTS["sqrec"], 1e-10)

        # Above default threshold: exact log10 / 1/x
        self.assertAlmostEqual(self.scalar("sllog10(1e-12)"), -12.0, places=12)
        self.assertAlmostEqual(self.scalar("sqlog10(1e-12)"), -12.0, places=12)
        self.assertAlmostEqual(self.scalar("slrec(1e-8)"), 1e8, delta=1e-4)
        self.assertAlmostEqual(self.scalar("sqrec(1e-8)"), 1e8, delta=1e-4)

        # At x = 0 with default smoothing parameters
        self.assertAlmostEqual(self.scalar("sllog10(0)"), -150.0 - 1.0 / LN10, places=11)
        self.assertAlmostEqual(self.scalar("sqlog10(0)"), -150.0 - 1.5 / LN10, places=11)
        self.assertAlmostEqual(self.scalar("slrec(0)"), 2e10, delta=1e-2)
        self.assertAlmostEqual(self.scalar("sqrec(0)"), 3e10, delta=1e-2)

        # At x = eps (-0.0)
        self.assertAlmostEqual(self.scalar("slrec(eps)"), 2e10, delta=1e-2)
        self.assertAlmostEqual(self.scalar("sqrec(eps)"), 3e10, delta=1e-2)

    def test_extended_range_arithmetic(self):
        self.assertEqual(self.scalar("sllog10(inf)"), math.inf)
        self.assertEqual(self.scalar("sllog10(-inf)"), -math.inf)
        self.assertEqual(self.scalar("sqlog10(inf)"), math.inf)
        self.assertEqual(self.scalar("sqlog10(-inf)"), -math.inf)
        self.assertEqual(self.scalar("slrec(inf)"), 0.0)
        self.assertEqual(self.scalar("slrec(-inf)"), math.inf)
        self.assertEqual(self.scalar("sqrec(inf)"), 0.0)
        self.assertEqual(self.scalar("sqrec(-inf)"), math.inf)

        for name in ("sllog10", "sqlog10", "slrec", "sqrec"):
            with self.subTest(name=name):
                na_val = self.scalar(f"{name}(na)", "$onUndf")
                undf_val = self.scalar(f"{name}(undf)", "$onUndf")
                self.assertTrue(math.isnan(na_val) and is_na(na_val))
                self.assertTrue(math.isnan(undf_val) and not is_na(undf_val))
                na_s = self.scalar(f"{name}(1, na)", "$onUndf")
                self.assertTrue(math.isnan(na_s) and is_na(na_s))

    def test_invalid_smoothing_parameters_and_domain_errors(self):
        for name in ("sllog10", "sqlog10", "slrec", "sqrec"):
            for bad_s in ("0", "-0.1", "eps", "inf", "-inf"):
                with self.subTest(name=name, s=bad_s):
                    with self.assertRaises(EvaluationError):
                        self.scalar(f"{name}(1, {bad_s})")
            with self.subTest(name=name, kind="non_constant_in_eq"):
                with self.assertRaisesRegex(EvaluationError, "constant"):
                    self.compile_eq(f"{name}(x, y)")
            with self.subTest(name=name, kind="s_le_0_in_eq"):
                with self.assertRaisesRegex(EvaluationError, "s > 0"):
                    self.compile_eq(f"{name}(x, 0)")
                with self.assertRaisesRegex(EvaluationError, "s > 0"):
                    self.compile_eq(f"{name}(x, -1)")
            with self.subTest(name=name, kind="arity"):
                with self.assertRaises(OpenGAMSError):
                    self.scalar(f"{name}(1, 0.1, 0.2)")

        # Special function domain errors / poles
        for bad in (
            "arctan2(0, 0)",
            "arctan2(eps, 0)",
            "loggamma(0)",
            "loggamma(-0.5)",
            "gamma(0)",
            "gamma(-1)",
            "gamma(-3)",
            "gamma(172)",
            "binomial(-1, 0)",
            "binomial(3, -1)",
            "binomial(3, 4)",
            "binomial(2, 3.5)",
        ):
            with self.subTest(expr=bad):
                with self.assertRaises(EvaluationError):
                    self.scalar(bad)


class PolygammaPrecisionTests(unittest.TestCase):
    def test_digamma_known_values_and_identities(self):
        h9 = sum(1.0 / k for k in range(1, 10))
        h49 = sum(1.0 / k for k in range(1, 50))
        cases = [
            (1.0, -EULER_GAMMA),
            (2.0, 1.0 - EULER_GAMMA),
            (0.5, -EULER_GAMMA - 2.0 * math.log(2.0)),
            (1.5, 2.0 - EULER_GAMMA - 2.0 * math.log(2.0)),
            (-0.5, 2.0 - EULER_GAMMA - 2.0 * math.log(2.0)),
            (-1.5, 8.0 / 3.0 - EULER_GAMMA - 2.0 * math.log(2.0)),
            (10.0, h9 - EULER_GAMMA),
            (50.0, h49 - EULER_GAMMA),
        ]
        for x, expected in cases:
            with self.subTest(x=x):
                self.assertAlmostEqual(digamma(x), expected, delta=1e-14 * max(1.0, abs(expected)))

        for x in (0.13, 0.7, 3.4, 11.9, 25.0, -0.37, -3.25):
            with self.subTest(recurrence=x):
                self.assertAlmostEqual(digamma(x + 1.0) - digamma(x), 1.0 / x, delta=1e-13 * max(1.0, abs(1.0 / x)))

        for x in (-0.25, -0.73, -2.15, -10.4):
            with self.subTest(reflection=x):
                r = x - math.floor(x + 0.5)
                expected_diff = -math.pi * math.cos(math.pi * r) / math.sin(math.pi * r)
                self.assertAlmostEqual(digamma(x) - digamma(1.0 - x), expected_diff, delta=1e-13 * max(1.0, abs(expected_diff)))

    def test_trigamma_known_values_and_identities(self):
        pi2 = math.pi * math.pi
        cases = [
            (1.0, pi2 / 6.0),
            (2.0, pi2 / 6.0 - 1.0),
            (0.5, pi2 / 2.0),
            (-0.5, pi2 / 2.0 + 4.0),
        ]
        for x, expected in cases:
            with self.subTest(x=x):
                self.assertAlmostEqual(trigamma(x), expected, delta=1e-14 * max(1.0, abs(expected)))

        for x in (0.17, 0.8, 4.2, 12.5, 30.0, -0.41, -4.3):
            with self.subTest(recurrence=x):
                self.assertAlmostEqual(
                    trigamma(x + 1.0) - trigamma(x),
                    -1.0 / (x * x),
                    delta=1e-13 * max(1.0, abs(1.0 / (x * x))),
                )

        for x in (0.0, -1.0, -2.0, -100.0, math.inf, -math.inf, math.nan):
            with self.subTest(pole=x):
                with self.assertRaises(EvaluationError):
                    digamma(x)
                with self.assertRaises(EvaluationError):
                    trigamma(x)


class DerivativeVerificationTests(BaseCase):
    UNARY_CASES = [
        ("sllog10", "sllog10(x, 0.5)", [-1.2, 0.0, 0.25, 0.5, 0.8, 3.5]),
        ("sqlog10", "sqlog10(x, 0.5)", [-1.2, 0.0, 0.25, 0.5, 0.8, 3.5]),
        ("slrec", "slrec(x, 0.5)", [-1.2, 0.0, 0.25, 0.5, 0.8, 3.5]),
        ("sqrec", "sqrec(x, 0.5)", [-1.2, 0.0, 0.25, 0.5, 0.8, 3.5]),
        ("sllog10_default", "sllog10(x)", [0.2, 2.5]),
        ("sqlog10_default", "sqlog10(x)", [0.2, 2.5]),
        ("slrec_default", "slrec(x)", [0.2, 2.5]),
        ("sqrec_default", "sqrec(x)", [0.2, 2.5]),
        ("loggamma", "loggamma(x)", [0.25, 0.5, 1.0, 1.461632, 2.7, 15.3]),
        ("gamma", "gamma(x)", [-2.3, -1.5, -0.4, 0.35, 1.0, 2.5, 6.2]),
        ("binomial_const_k", "binomial(x, 2)", [1.5, 2.0, 4.5, 8.2]),
        ("binomial_const_n", "binomial(5, x)", [-0.4, 0.0, 1.5, 2.5, 4.2]),
    ]

    BINARY_CASES = [
        (
            "arctan2",
            "arctan2(y, x)",
            [(1.2, 0.8), (1.5, -0.7), (-0.9, -1.3), (-1.1, 0.6), (0.0, 1.5), (1.5, 0.0), (-1.5, 0.0)],
        ),
        (
            "binomial",
            "binomial(x, y)",
            [(5.0, 2.0), (4.5, 1.7), (0.6, -0.2), (7.3, 3.4), (3.0, 0.0), (3.0, 3.0)],
        ),
    ]

    def test_unary_first_and_second_derivatives_finite_difference(self):
        for name, expr, points in self.UNARY_CASES:
            problem, xcol, _ = self.compile_eq(expr)
            node = problem.equations[0].nl_node
            system = None
            if HAS_NUMPY:
                from opengams.solvers.nlsystem import CompiledNLSystem

                system = CompiledNLSystem(problem)

            for at in points:
                with self.subTest(name=name, x=at):
                    def eval_pt(val: float):
                        pt = [0.0] * problem.num_vars
                        pt[xcol] = val
                        return node.eval_and_grad(pt)

                    h = 1e-6
                    v0, g0 = eval_pt(at)
                    fd1 = (eval_pt(at + h)[0] - eval_pt(at - h)[0]) / (2.0 * h)
                    self.assertAlmostEqual(g0.get(xcol, 0.0), fd1, delta=1e-5 * max(1.0, abs(fd1)))

                    if system is not None:
                        pt = [0.0] * problem.num_vars
                        pt[xcol] = at
                        self.assertAlmostEqual(system.constraints(pt)[0], v0, delta=1e-12 * max(1.0, abs(v0)))
                        j_val = sum(v for r, c, v in zip(system.jac_rows, system.jac_cols, system.jacobian(pt)) if c == xcol)
                        self.assertAlmostEqual(j_val, g0.get(xcol, 0.0), delta=1e-12 * max(1.0, abs(j_val)))

                        # sllog10 and slrec are C1 (not C2) at the exact knot x == s; skip FD of f'' right on the kink
                        if name in ("sllog10", "slrec") and at == 0.5:
                            continue
                        h_val = sum(
                            v
                            for r, c, v in zip(system.hess_rows, system.hess_cols, system.hessian(pt, [1.0]))
                            if r == xcol and c == xcol
                        )
                        p_hi, p_lo = list(pt), list(pt)
                        p_hi[xcol], p_lo[xcol] = at + h, at - h
                        j_hi = sum(v for r, c, v in zip(system.jac_rows, system.jac_cols, system.jacobian(p_hi)) if c == xcol)
                        j_lo = sum(v for r, c, v in zip(system.jac_rows, system.jac_cols, system.jacobian(p_lo)) if c == xcol)
                        fd2 = (j_hi - j_lo) / (2.0 * h)
                        self.assertAlmostEqual(h_val, fd2, delta=1e-4 * max(1.0, abs(fd2)))

    def test_binary_first_and_second_derivatives_finite_difference(self):
        for name, expr, points in self.BINARY_CASES:
            problem, xcol, ycol = self.compile_eq(expr)
            node = problem.equations[0].nl_node
            system = None
            if HAS_NUMPY:
                from opengams.solvers.nlsystem import CompiledNLSystem

                system = CompiledNLSystem(problem)

            for a_val, b_val in points:
                # For arctan2(y, x), point is (y, x); for binomial(x, y), point is (x, y)
                xv, yv = (b_val, a_val) if name == "arctan2" else (a_val, b_val)
                with self.subTest(name=name, x=xv, y=yv):
                    def make_pt(x_: float, y_: float) -> list[float]:
                        pt = [0.0] * problem.num_vars
                        pt[xcol] = x_
                        pt[ycol] = y_
                        return pt

                    h = 1e-6
                    v0, g0 = node.eval_and_grad(make_pt(xv, yv))
                    fdx = (node.eval_and_grad(make_pt(xv + h, yv))[0] - node.eval_and_grad(make_pt(xv - h, yv))[0]) / (2.0 * h)
                    fdy = (node.eval_and_grad(make_pt(xv, yv + h))[0] - node.eval_and_grad(make_pt(xv, yv - h))[0]) / (2.0 * h)
                    self.assertAlmostEqual(g0.get(xcol, 0.0), fdx, delta=1e-5 * max(1.0, abs(fdx)))
                    self.assertAlmostEqual(g0.get(ycol, 0.0), fdy, delta=1e-5 * max(1.0, abs(fdy)))

                    if system is not None:
                        pt = make_pt(xv, yv)
                        self.assertAlmostEqual(system.constraints(pt)[0], v0, delta=1e-12 * max(1.0, abs(v0)))

                        def jac_dict(p: list[float]) -> dict[int, float]:
                            out: dict[int, float] = {}
                            for c, v in zip(system.jac_cols, system.jacobian(p)):
                                out[int(c)] = out.get(int(c), 0.0) + float(v)
                            return out

                        jd = jac_dict(pt)
                        self.assertAlmostEqual(jd.get(xcol, 0.0), g0.get(xcol, 0.0), delta=1e-12 * max(1.0, abs(fdx)))
                        self.assertAlmostEqual(jd.get(ycol, 0.0), g0.get(ycol, 0.0), delta=1e-12 * max(1.0, abs(fdy)))

                        hess: dict[tuple[int, int], float] = {}
                        for r, c, v in zip(system.hess_rows, system.hess_cols, system.hessian(pt, [1.0])):
                            key = (max(int(r), int(c)), min(int(r), int(c)))
                            hess[key] = hess.get(key, 0.0) + float(v)

                        j_xh, j_xl = jac_dict(make_pt(xv + h, yv)), jac_dict(make_pt(xv - h, yv))
                        j_yh, j_yl = jac_dict(make_pt(xv, yv + h)), jac_dict(make_pt(xv, yv - h))
                        fd_xx = (j_xh.get(xcol, 0.0) - j_xl.get(xcol, 0.0)) / (2.0 * h)
                        fd_yy = (j_yh.get(ycol, 0.0) - j_yl.get(ycol, 0.0)) / (2.0 * h)
                        fd_xy = (j_yh.get(xcol, 0.0) - j_yl.get(xcol, 0.0)) / (2.0 * h)

                        self.assertAlmostEqual(hess.get((xcol, xcol), 0.0), fd_xx, delta=1e-4 * max(1.0, abs(fd_xx)))
                        self.assertAlmostEqual(hess.get((ycol, ycol), 0.0), fd_yy, delta=1e-4 * max(1.0, abs(fd_yy)))
                        hi_c, lo_c = max(xcol, ycol), min(xcol, ycol)
                        self.assertAlmostEqual(hess.get((hi_c, lo_c), 0.0), fd_xy, delta=1e-4 * max(1.0, abs(fd_xy)))
                        if name == "arctan2":
                            self.assertAlmostEqual(hess.get((xcol, xcol), 0.0) + hess.get((ycol, ycol), 0.0), 0.0, places=12)

    def test_singular_and_extreme_points_in_ad_and_compiled(self):
        # arctan2(0, 0) fails cleanly; extreme scaled coordinates succeed without overflow/underflow
        node = NLBinOp("arctan2", NLVar(0), NLVar(1))
        with self.assertRaises(EvaluationError):
            node.eval_and_grad([0.0, 0.0])
        val, _ = node.eval_and_grad([1e150, 1e150])
        self.assertAlmostEqual(val, math.pi / 4.0, places=12)
        val_tiny, grad_tiny = node.eval_and_grad([1e-200, 1e-200])
        self.assertAlmostEqual(val_tiny, math.pi / 4.0, places=12)
        self.assertAlmostEqual(grad_tiny[0], 0.5e200, delta=1e188)
        self.assertAlmostEqual(grad_tiny[1], -0.5e200, delta=1e188)

        # Poles for gamma, loggamma, binomial
        for bad_node, pt in (
            (NLUnaryOp("gamma", NLVar(0)), [0.0]),
            (NLUnaryOp("gamma", NLVar(0)), [-2.0]),
            (NLUnaryOp("loggamma", NLVar(0)), [0.0]),
            (NLUnaryOp("loggamma", NLVar(0)), [-0.5]),
            (NLBinOp("binomial", NLVar(0), NLVar(1)), [-1.0, 0.0]),
            (NLBinOp("binomial", NLVar(0), NLVar(1)), [2.0, 3.0]),
        ):
            with self.subTest(op=bad_node.op, pt=pt):
                with self.assertRaises(EvaluationError):
                    bad_node.eval_and_grad(pt)

        # Direct _forward with non-finite inputs raises EvaluationError (never OverflowError)
        g_node = NLUnaryOp("gamma", NLVar(0))
        b_node = NLBinOp("binomial", NLVar(0), NLVar(1))
        for bad_v in (math.inf, -math.inf, math.nan):
            with self.subTest(op="gamma_nonfinite", v=bad_v):
                with self.assertRaises(EvaluationError):
                    g_node._forward([], {id(g_node.arg): bad_v})
        for n_v, k_v in (
            (math.inf, 1.0),
            (-math.inf, 1.0),
            (5.0, math.inf),
            (5.0, -math.inf),
            (math.inf, math.inf),
            (math.nan, 1.0),
            (5.0, math.nan),
        ):
            with self.subTest(op="binomial_nonfinite", n=n_v, k=k_v):
                with self.assertRaises(EvaluationError):
                    b_node._forward([], {id(b_node.left): n_v, id(b_node.right): k_v})

        if HAS_NUMPY:
            from opengams.solvers.nlsystem import CompiledNLSystem

            def make_sys(n_node, nvars):
                row = EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=n_node)
                vs = [VariableIR(i, f"x{i}", ()) for i in range(nvars)]
                return CompiledNLSystem(OptimizationProblem("m", ProblemType.CNS, ObjSense.MIN, "", -1, vs, [row]))

            for bad_node, pt in (
                (NLBinOp("arctan2", NLVar(0), NLVar(1)), [0.0, 0.0]),
                (NLUnaryOp("gamma", NLVar(0)), [-1.0]),
                (NLUnaryOp("loggamma", NLVar(0)), [0.0]),
                (NLBinOp("binomial", NLVar(0), NLVar(1)), [2.0, 4.0]),
            ):
                sys = make_sys(bad_node, len(pt))
                self.assertFalse(math.isfinite(float(sys.constraints(pt)[0])))
                with self.assertRaises(EvaluationError):
                    sys.jacobian(pt)
                with self.assertRaises(EvaluationError):
                    sys.hessian(pt, [1.0])

    def test_to_gams_str_remap_and_bonmin_rejection(self):
        x, y = NLVar(0), NLVar(1)
        nodes = [
            NLSmoothUnary("sllog10", x, 0.1),
            NLSmoothUnary("sqlog10", x, 0.1),
            NLSmoothUnary("slrec", x, 0.1),
            NLSmoothUnary("sqrec", x, 0.1),
            NLUnaryOp("gamma", x),
            NLUnaryOp("loggamma", x),
            NLBinOp("arctan2", y, x),
            NLBinOp("binomial", x, y),
        ]
        for node in nodes:
            with self.subTest(op=node.op):
                text = node.to_gams_str(["x", "y"])
                self.assertTrue(text.startswith(f"{node.op}("))
                remapped = remap_columns(node, {0: 1, 1: 0})
                self.assertEqual(remapped.value_at([2.5, 4.5]), node.value_at([4.5, 2.5]))

                # Bonmin .nl export cleanly rejects all 8 unsupported operators
                vs = [
                    VariableIR(0, "x", (), lower=0.5, upper=10.0, initial=2.0),
                    VariableIR(1, "y", (), lower=0.5, upper=10.0, initial=1.0),
                    VariableIR(2, "z", ()),
                ]
                eq = EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("-", NLVar(2), node))
                prob = OptimizationProblem("m", ProblemType.MINLP, ObjSense.MIN, "z", 2, vs, [eq])
                with self.assertRaisesRegex(SolverError, "bonmin adapter has no operator"):
                    export_nl(prob)


class EndToEndSolveTests(BaseCase):
    def test_smooth_unary_nlp_solves_both_branches(self):
        # 1) slrec(x, 0.5) + x: derivative is -1/x^2 + 1 = 0 at x* = 1.0 (x > s branch)
        src_rec_hi = """
            Variable x, z; x.lo = -2; x.up = 5; x.l = 0.2;
            Equation obj; obj.. z =e= slrec(x, 0.5) + x;
            Model m /all/; Solve m using nlp minimizing z;
        """
        # 2) sqrec(x, 1.0) + 2*x: for x < 1, f'(x) = -1 + 2*(x - 1) + 2 = 2*x - 1 = 0 -> x* = 0.5 (x < s branch!)
        src_rec_lo = """
            Variable x, z; x.lo = -2; x.up = 5; x.l = 0.1;
            Equation obj; obj.. z =e= sqrec(x, 1.0) + 2*x;
            Model m /all/; Solve m using nlp minimizing z;
        """
        # 3) sqlog10(x, 1.0) - x / (0.5 * log(10)): for x < 1, f'(x) = (2 - x)/ln(10) - 2/ln(10) = -x/ln(10) = 0 -> x* = 0 (x < s branch!)
        src_log_lo = """
            Variable x, z; x.lo = -2; x.up = 5; x.l = 0.5;
            Equation obj; obj.. z =e= sqlog10(x, 1.0) - (2 / log(10)) * x;
            Model m /all/; Solve m using nlp maximizing z;
        """
        # 4) sllog10(x, 0.2) - 0.5*x: for x > 0.2, f'(x) = 1/(x*ln10) - 0.5 = 0 -> x* = 2/ln(10) ~ 0.86858896
        src_log_hi = """
            Variable x, z; x.lo = -1; x.up = 5; x.l = 0.1;
            Equation obj; obj.. z =e= sllog10(x, 0.2) - 0.5 * x;
            Model m /all/; Solve m using nlp maximizing z;
        """
        for solver in NLP_SOLVERS:
            for label, src, expected in (
                ("slrec_hi", src_rec_hi, 1.0),
                ("sqrec_lo", src_rec_lo, 0.5),
                ("sqlog10_lo", src_log_lo, 0.0),
                ("sllog10_hi", src_log_hi, 2.0 / LN10),
            ):
                with self.subTest(solver=solver, case=label):
                    ctx = self.solved(src, solver)
                    self.assertAlmostEqual(ctx.vars["x"].level[()], expected, places=4)

    def test_special_functions_nlp_solves(self):
        gamma_min_x = 1.4616321449683623

        src_loggamma = """
            Variable x, z; x.lo = 0.2; x.up = 5; x.l = 2.5;
            Equation obj; obj.. z =e= loggamma(x);
            Model m /all/; Solve m using nlp minimizing z;
        """
        src_gamma = """
            Variable x, z; x.lo = 0.2; x.up = 5; x.l = 2.5;
            Equation obj; obj.. z =e= gamma(x);
            Model m /all/; Solve m using nlp minimizing z;
        """
        src_binom_k = """
            Variable k, z; k.lo = 0.1; k.up = 4.9; k.l = 1.2;
            Equation obj; obj.. z =e= binomial(5, k);
            Model m /all/; Solve m using nlp maximizing z;
        """
        # Joint (n, k): maximize binomial(n, k) - sqr(n - 4) -> n* ~ 4+delta, k* = n*/2; simpler exact target:
        # minimize sqr(binomial(n, k) - 10) + sqr(n - 5) with k in [0.5, 2.4] -> n* = 5, k* = 2
        src_binom_nk = """
            Variables n, k, z; n.lo = 3; n.up = 7; k.lo = 0.5; k.up = 2.4;
            n.l = 4.5; k.l = 1.5;
            Equation obj; obj.. z =e= sqr(binomial(n, k) - 10) + sqr(n - 5);
            Model m /all/; Solve m using nlp minimizing z;
        """
        # arctan2 NLP: minimize sqr(arctan2(y, x) - pi/3) subject to sqr(x) + sqr(y) = 1
        src_atan2 = """
            Variables x, y, z; x.lo = 0.05; y.lo = 0.05; x.up = 2; y.up = 2;
            x.l = 0.8; y.l = 0.6;
            Equations obj, circle;
            obj..    z =e= sqr(arctan2(y, x) - pi / 3);
            circle.. sqr(x) + sqr(y) =e= 1;
            Model m /all/; Solve m using nlp minimizing z;
        """
        for solver in NLP_SOLVERS:
            with self.subTest(solver=solver, case="loggamma"):
                ctx = self.solved(src_loggamma, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], gamma_min_x, places=4)
            with self.subTest(solver=solver, case="gamma"):
                ctx = self.solved(src_gamma, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], gamma_min_x, places=4)
            with self.subTest(solver=solver, case="binomial_k"):
                ctx = self.solved(src_binom_k, solver)
                self.assertAlmostEqual(ctx.vars["k"].level[()], 2.5, places=4)
            with self.subTest(solver=solver, case="binomial_nk"):
                ctx = self.solved(src_binom_nk, solver)
                self.assertAlmostEqual(ctx.vars["n"].level[()], 5.0, places=3)
                self.assertAlmostEqual(ctx.vars["k"].level[()], 2.0, places=3)
            with self.subTest(solver=solver, case="arctan2"):
                ctx = self.solved(src_atan2, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], 0.5, places=4)
                self.assertAlmostEqual(ctx.vars["y"].level[()], math.sqrt(3.0) / 2.0, places=4)

    def test_cns_and_mcp_solves(self):
        # CNS & MCP with arctan2 + slrec
        src_cns = """
            Variables x, y; x.lo = 0.1; y.lo = 0.1; x.l = 0.7; y.l = 0.7;
            Equations e1, e2;
            e1.. arctan2(y, x) =e= pi / 4;
            e2.. slrec(x, 0.2) + slrec(y, 0.2) =e= 4;
            Model m /all/; Solve m using cns;
        """
        src_mcp = """
            Variables x, y; x.lo = 0.1; y.lo = 0.1; x.l = 0.7; y.l = 0.7;
            Equations e1, e2;
            e1.. arctan2(y, x) =e= pi / 4;
            e2.. slrec(x, 0.2) + slrec(y, 0.2) =e= 4;
            Model m / e1.x, e2.y /; Solve m using mcp;
        """
        for solver in SQUARE_SOLVERS:
            with self.subTest(solver=solver, kind="cns"):
                ctx = self.solved(src_cns, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], 0.5, places=5)
                self.assertAlmostEqual(ctx.vars["y"].level[()], 0.5, places=5)
            with self.subTest(solver=solver, kind="mcp"):
                ctx = self.solved(src_mcp, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], 0.5, places=5)
                self.assertAlmostEqual(ctx.vars["y"].level[()], 0.5, places=5)

        # CNS with loggamma + sqlog10 + binomial
        src_special_cns = """
            Variables x, y; x.lo = 2.0; x.up = 6.0; y.lo = 0.2; y.up = 2.0;
            x.l = 3.5; y.l = 1.0;
            Equations e1, e2;
            e1.. loggamma(x) =e= log(24);
            e2.. sqlog10(y, 0.5) =e= 0;
            Model m /all/; Solve m using cns;
        """
        for solver in SQUARE_SOLVERS:
            with self.subTest(solver=solver, kind="special_cns"):
                ctx = self.solved(src_special_cns, solver)
                self.assertAlmostEqual(ctx.vars["x"].level[()], 5.0, places=5)
                self.assertAlmostEqual(ctx.vars["y"].level[()], 1.0, places=5)


class IntervalSoundnessTests(BaseCase):
    LOST = "((1e16 + 1) - 1e16)"

    def test_smooth_unary_intervals_sound_and_sharp(self):
        rng = random.Random(42)
        for name in ("sllog10", "sqlog10", "slrec", "sqrec"):
            for _ in range(150):
                s_lo = 10.0 ** rng.uniform(-6, 1)
                s_hi = s_lo * rng.choice((1.0, 1.0 + 1e-9, 1.5, 4.0))
                x_lo = rng.uniform(-3.0, 3.0)
                x_hi = x_lo + rng.choice((0.0, 1e-10, 0.3, 3.0))

                # Both via NLFunction (unfolded smoothing parameter interval) and NLSmoothUnary (point s)
                fn_node = NLFunction(name, (NLVar(0), NLVar(1)), 0.0)
                low, high = precise_interval(fn_node, [(x_lo, x_hi), (s_lo, s_hi)])
                for x in (x_lo, 0.5 * (x_lo + x_hi), x_hi):
                    for s in (s_lo, 0.5 * (s_lo + s_hi), s_hi):
                        val = smooth_unary_value(name, x, s)
                        slack = 1e-12 * max(1.0, abs(val))
                        self.assertLessEqual(low - slack, val, (name, x, s, low, high))
                        self.assertLessEqual(val, high + slack, (name, x, s, low, high))

                unary_node = NLSmoothUnary(name, NLVar(0), s_lo)
                u_lo, u_hi = precise_interval(unary_node, [(x_lo, x_hi)])
                for x in (x_lo, 0.5 * (x_lo + x_hi), x_hi):
                    val = smooth_unary_value(name, x, s_lo)
                    slack = 1e-12 * max(1.0, abs(val))
                    self.assertLessEqual(u_lo - slack, val)
                    self.assertLessEqual(val, u_hi + slack)
                if x_lo == x_hi:
                    self.assertLess(u_hi - u_lo, 1e-11 * max(1.0, abs(u_lo)))

            # Invalid smoothing parameter interval returns UNKNOWN cleanly without crashing
            bad_node = NLFunction(name, (NLVar(0), NLVar(1)), 0.0)
            self.assertEqual(precise_interval(bad_node, [(0.5, 1.0), (-0.1, 0.1)]), (-math.inf, math.inf))
            self.assertEqual(precise_interval(bad_node, [(0.5, 1.0), (0.0, 0.0)]), (-math.inf, math.inf))

    def test_nlbinop_and_nlunaryop_intervals_sound(self):
        # Ensure NLBinOp('arctan2'|'binomial') and NLUnaryOp('gamma'|'loggamma') produce sharp intervals
        self.assertAlmostEqual(precise_interval(NLBinOp("arctan2", NLVar(0), NLVar(1)), [1.0, 1.0])[0], math.pi / 4.0, places=11)
        self.assertEqual(precise_interval(NLBinOp("binomial", NLVar(0), NLVar(1)), [5.0, 2.0]), (10.0, 10.0))
        self.assertEqual(precise_interval(NLUnaryOp("gamma", NLVar(0)), [5.0]), (24.0, 24.0))
        lo, hi = precise_interval(NLUnaryOp("loggamma", NLVar(0)), [5.0])
        self.assertLessEqual(lo, math.log(24.0))
        self.assertLessEqual(math.log(24.0), hi)
        # Undefined regions return UNKNOWN, never crash
        self.assertEqual(precise_interval(NLBinOp("arctan2", NLVar(0), NLVar(1)), [0.0, 0.0]), (-math.inf, math.inf))
        self.assertEqual(precise_interval(NLBinOp("binomial", NLVar(0), NLVar(1)), [2.0, 4.0]), (-math.inf, math.inf))
        self.assertEqual(precise_interval(NLUnaryOp("gamma", NLVar(0)), [-1.0]), (-math.inf, math.inf))
        self.assertEqual(precise_interval(NLUnaryOp("loggamma", NLVar(0)), [-1.0]), (-math.inf, math.inf))

    def test_amplified_error_bounds_sound_for_all_8_functions(self):
        rng = random.Random(17)
        for op in ("sllog10", "sqlog10", "slrec", "sqrec"):
            for _ in range(200):
                low = rng.uniform(-2.0, 3.0)
                high = low + rng.choice((0.0, 0.2, 2.0))
                s_lo = rng.uniform(0.2, 1.5)
                s_hi = s_lo + rng.choice((0.0, 0.2))
                e_x = rng.choice((0.0, 1e-3, 0.05))
                e_s = rng.choice((0.0, 1e-3, 0.05))
                bound = _amplified(op, [(Decimal(low), Decimal(high)), (Decimal(s_lo), Decimal(s_hi))], [e_x, e_s])
                for _ in range(5):
                    x0 = rng.uniform(low, high)
                    s0 = rng.uniform(s_lo, s_hi)
                    x1 = x0 + rng.uniform(-1.0, 1.0) * e_x
                    s1 = s0 + rng.uniform(-1.0, 1.0) * e_s
                    if s1 <= 0.0:
                        continue
                    a, b = smooth_unary_value(op, x0, s0), smooth_unary_value(op, x1, s1)
                    self.assertLessEqual(abs(a - b), bound * (1.0 + 1e-9) + 1e-12 * (1.0 + abs(a)), (op, x0, s0, x1, s1))

        for op, fn in (("arctan2", FUNCTIONS["arctan2"][0]), ("binomial", FUNCTIONS["binomial"][0])):
            for _ in range(200):
                if op == "arctan2":
                    a_lo, b_lo = rng.uniform(-2.0, 2.0), rng.uniform(-2.0, 2.0)
                    a_hi, b_hi = a_lo + rng.uniform(0.0, 1.0), b_lo + rng.uniform(0.0, 1.0)
                else:
                    a_lo, b_lo = rng.uniform(2.0, 8.0), rng.uniform(0.0, 1.5)
                    a_hi, b_hi = a_lo + rng.uniform(0.0, 1.0), b_lo + rng.uniform(0.0, 1.0)
                ea, eb = rng.choice((0.0, 1e-3, 0.05)), rng.choice((0.0, 1e-3, 0.05))
                bound = _amplified(op, [(Decimal(a_lo), Decimal(a_hi)), (Decimal(b_lo), Decimal(b_hi))], [ea, eb])
                for _ in range(5):
                    a0, b0 = rng.uniform(a_lo, a_hi), rng.uniform(b_lo, b_hi)
                    a1, b1 = a0 + rng.uniform(-1.0, 1.0) * ea, b0 + rng.uniform(-1.0, 1.0) * eb
                    try:
                        v0, v1 = fn(a0, b0), fn(a1, b1)
                    except (OpenGAMSError, ValueError):
                        continue
                    self.assertLessEqual(abs(v0 - v1), bound * (1.0 + 1e-9) + 1e-12 * (1.0 + abs(v0)))

        for op, fn in (("gamma", math.gamma), ("loggamma", math.lgamma)):
            for _ in range(200):
                low = rng.uniform(0.2, 6.0)
                high = low + rng.uniform(0.0, 1.0)
                err = rng.choice((0.0, 1e-3, 0.05))
                bound = _amplified(op, [(Decimal(low), Decimal(high))], [err])
                for _ in range(5):
                    x0 = rng.uniform(low, high)
                    x1 = x0 + rng.uniform(-1.0, 1.0) * err
                    if x1 <= 0.0:
                        continue
                    v0, v1 = fn(x0), fn(x1)
                    self.assertLessEqual(abs(v0 - v1), bound * (1.0 + 1e-9) + 1e-12 * (1.0 + abs(v0)))

    def test_distinct_smoothing_parameters_never_cancel_in_loses_constants(self):
        # slrec(x, 0.1) and slrec(x, 0.2) must get distinct term keys in precise.py
        x = NLVar(0)
        lost = NLBinOp("-", NLBinOp("+", NLConst(1e16), NLConst(1.0)), NLConst(1e16))
        diff = NLBinOp("-", NLSmoothUnary("slrec", x, 0.1), NLSmoothUnary("slrec", x, 0.2))
        expr = NLBinOp("*", lost, diff)
        self.assertTrue(loses_constants(expr, lambda _: (0.0, 1.0), 1e-9, 1e-6))

    def test_cancelled_equations_never_certify_optimal(self):
        # 1) Cancellation inside smoothing parameter s:
        #    In floats: s = 0.5 + ((1e16 + 1) - 1e16) = 0.5, so slrec(0, 0.5) = 4.0, making x = 4 feasible.
        #    Exactly:   s = 1.5, so slrec(0, 1.5) = 2/1.5 = 1.3333..., making x >= 4 with x <= 3 infeasible or wrong!
        cases = [
            f"Variable x; x.lo = 0; x.up = 2; Equation e; e.. x =g= slrec(0, 0.5 + {self.LOST}) - 2; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 2; Equation e; e.. x =g= sqrec(0, 0.5 + {self.LOST}) - 4; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 2; Equation e; e.. x =g= sllog10(0.1, 0.5 + {self.LOST}) + 2; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 2; Equation e; e.. x =g= sqlog10(0.1, 0.5 + {self.LOST}) + 2; Model m /all/; Solve m using nlp min x;",
            # Variable x with cancelled smoothing parameter s
            f"Variable x; x.lo = 0; x.up = 0.2; x.l = 0.1; Equation e; e.. slrec(x, 0.5 + {self.LOST}) =g= 3.5; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 0.2; x.l = 0.1; Equation e; e.. sqrec(x, 0.5 + {self.LOST}) =g= 4.5; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 0.2; x.l = 0.1; Equation e; e.. sllog10(x, 0.5 + {self.LOST}) =l= -0.5; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 0; x.up = 0.2; x.l = 0.1; Equation e; e.. sqlog10(x, 0.5 + {self.LOST}) =l= -0.6; Model m /all/; Solve m using nlp min x;",
            # Special functions with 1e16 cancellation in variable arguments
            f"Variables x, y; x.lo = 1; x.up = 2; y.lo = 1; y.up = 2; x.l = 1; y.l = 1; Equation e; e.. arctan2(y + {self.LOST}, x) =l= 0.8; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 1.5; x.up = 2.0; x.l = 1.5; Equation e; e.. loggamma(x + {self.LOST}) =l= 0.1; Model m /all/; Solve m using nlp min x;",
            f"Variable x; x.lo = 1.5; x.up = 2.0; x.l = 1.5; Equation e; e.. gamma(x + {self.LOST}) =l= 1.1; Model m /all/; Solve m using nlp min x;",
            f"Variables n, k; n.lo = 3; n.up = 4; k.lo = 2; k.up = 2; n.l = 3; k.l = 2; Equation e; e.. binomial(n + {self.LOST}, k) =l= 3.5; Model m /all/; Solve m using nlp min n;",
        ]
        for idx, source in enumerate(cases):
            for solver in NLP_SOLVERS:
                with self.subTest(case=idx, solver=solver):
                    ctx = self.run_source(source, solver)
                    status = ctx.solves[-1].result.model_status
                    self.assertNotIn(status, GOOD, f"False OPTIMAL on cancelled equation: {ctx.solves[-1].result.message}")

    def test_cancelled_smooth_constant_zero_exact_soundness(self):
        # Failure Mode A (Soundness): exact value of sllog10/sqlog10(0.5 + ((1e16 + 0.5) - 1e16), 0.5) is 0.0,
        # while float evaluates sllog10(0.5, 0.5) = log10(0.5) != 0. Must return INTERMEDIATE_NONOPTIMAL,
        # never LOCALLY_OPTIMAL (both NLP and QCP).
        lost_half = "((1e16 + 0.5) - 1e16)"
        for fn in ("sllog10", "sqlog10"):
            for mtype in ("nlp", "qcp"):
                source = f"""
                    Variable x, z; x.lo = 1; x.up = 2; x.l = 1;
                    Equation obj;
                    obj.. z =e= -0.1 * (x - 1) - (x - 1) * {fn}(0.5 + {lost_half}, 0.5) + sqr(x - 1);
                    Model m /all/; Solve m using {mtype} minimizing z;
                """
                solvers = NLP_SOLVERS if mtype == "nlp" else (None,)
                for solver in solvers:
                    with self.subTest(fn=fn, mtype=mtype, solver=solver):
                        ctx = self.run_source(source, solver)
                        status = ctx.solves[-1].result.model_status
                        self.assertEqual(
                            status,
                            ModelStatus.INTERMEDIATE_NONOPTIMAL,
                            f"Expected INTERMEDIATE_NONOPTIMAL, got {status}: {ctx.solves[-1].result.message}",
                        )

            # Symmetric false-infeasible case: exact e2 is 0 >= 0 (feasible), float e2 is negative (infeasible).
            infeas_src = f"""
                Variable x, z; x.lo = 0; x.up = 5; x.l = 2;
                Equations obj, e1, e2;
                obj.. z =e= x;
                e1..  x =g= 1.5;
                e2..  sqr(x - 1) * {fn}(0.5 + {lost_half}, 0.5) =g= 0;
                Model m /all/; Solve m using nlp minimizing z;
            """
            with self.subTest(fn=fn, case="false_infeasible_misjudged"):
                check_ctx = GAMSRuntime(check_only=True).run_source(infeas_src)
                prob = check_ctx.solves[0].problem
                e2 = next(eq for eq in prob.equations if eq.full_name == "e2")
                self.assertIsNotNone(e2.exact)
                self.assertTrue(
                    loses_constants(
                        e2.exact(),
                        lambda col: (prob.variables[col].lower, prob.variables[col].upper),
                        1e-9,
                        1e-6,
                    )
                )
                self.assertIn("e2", misjudged_rows(prob, []))
            for solver in NLP_SOLVERS:
                with self.subTest(fn=fn, case="false_infeasible_solve", solver=solver):
                    ctx = self.run_source(infeas_src, solver)
                    self.assertEqual(ctx.solves[-1].result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        # Smoothing parameter cancelling to 0.0 in floats must also be flagged as losing constants
        zero_s = NLFunction(
            "slrec",
            (NLConst(2.0), NLBinOp("-", NLBinOp("+", NLConst(1e16), NLConst(0.5)), NLConst(1e16))),
            0.0,
        )
        self.assertTrue(loses_constants(zero_s, lambda _: (-10.0, 10.0), 1e-9, 1e-6))

        # Exact-zero product factors (ncpvupow/ncpvusin, mu-cancel, slrec/sqrec - 1) must not fold away
        # when float evaluation is nonzero
        zero_factor_cases = [
            ("ncpvupow_3arg", f"- (x - 1) * ncpvupow(-0.5 + {lost_half}, 1, 0.2)"),
            ("ncpvusin_3arg", f"- (x - 1) * ncpvusin(-0.5 + {lost_half}, 1, 0.2)"),
            ("ncpvupow_2arg", f"- (x - 1) * ncpvupow(-0.5 + {lost_half}, 1)"),
            ("ncpvupow_mu_cancel", f"+ 2 * (x - 1) * ncpvupow(0.1875, 0.1875, 0.5 + {lost_half})"),
            ("slrec_minus_1", f"+ (x - 1) * (slrec(0.5 + {lost_half}, 0.5) - 1)"),
            ("sqrec_minus_1", f"+ (x - 1) * (sqrec(0.5 + {lost_half}, 0.5) - 1)"),
        ]
        for label, term in zero_factor_cases:
            for mtype in ("nlp", "qcp"):
                source = f"""
                    Variable x, z; x.lo = 1; x.up = 2; x.l = 1;
                    Equation obj;
                    obj.. z =e= -0.1 * (x - 1) {term} + sqr(x - 1);
                    Model m /all/; Solve m using {mtype} minimizing z;
                """
                solvers = NLP_SOLVERS if mtype == "nlp" else (None,)
                for solver in solvers:
                    with self.subTest(case=label, mtype=mtype, solver=solver):
                        ctx = self.run_source(source, solver)
                        status = ctx.solves[-1].result.model_status
                        self.assertEqual(
                            status,
                            ModelStatus.INTERMEDIATE_NONOPTIMAL,
                            f"{label} ({mtype}/{solver}) got {status}: {ctx.solves[-1].result.message}",
                        )

    def test_clean_constant_smooth_calls_certify_optimal(self):
        # Failure Mode B: clean constant smooth calls must not trigger spurious INTERMEDIATE_NONOPTIMAL
        eq_cases = [
            ("sllog10_2arg", "z =e= x", "sllog10(x, 0.5) =e= sllog10(2, 0.5)", 2.0),
            ("slrec_2arg", "z =e= x", "slrec(x, 0.5) =e= slrec(2, 0.5)", 2.0),
            ("sllog10_1arg", "z =e= x", "sllog10(x) =e= sllog10(10)", 10.0),
            ("sqlog10_1arg", "z =e= x", "sqlog10(x) =e= sqlog10(10)", 10.0),
            ("slrec_1arg", "z =e= x", "slrec(x) =e= slrec(2)", 2.0),
            ("sqrec_1arg", "z =e= x", "sqrec(x) =e= sqrec(2)", 2.0),
            ("slrec_var_cancelled", "z =e= x", "slrec(x, 0.5) =e= slrec(x - x + 2, 0.5)", 2.0),
            ("ncpvupow_const", "z =e= sqr(x - ncpvupow(2, 3, 0.1))", "x =g= 0.5", 2.0),
            ("ncpvusin_const", "z =e= sqr(x - ncpvusin(2, 3, 0.1))", "x =g= 0.5", 2.0),
        ]
        for label, obj_body, eq_body, expected_x in eq_cases:
            source = f"""
                Variable x, z; x.lo = 0.5; x.up = 15; x.l = 1.5;
                Equations obj, e;
                obj.. {obj_body};
                e..   {eq_body};
                Model m /all/; Solve m using nlp minimizing z;
            """
            with self.subTest(case=label, check="misjudged_rows"):
                check_ctx = GAMSRuntime(check_only=True).run_source(source)
                prob = check_ctx.solves[0].problem
                self.assertEqual(misjudged_rows(prob, []), [])
            for solver in NLP_SOLVERS:
                with self.subTest(case=label, solver=solver):
                    ctx = self.run_source(source, solver)
                    res = ctx.solves[-1].result
                    self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL, f"{solver}: {res.message}")
                    self.assertAlmostEqual(ctx.vars["x"].level[()], expected_x, places=4)


if __name__ == "__main__":
    unittest.main()
