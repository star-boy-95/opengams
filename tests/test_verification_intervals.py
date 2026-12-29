"""Check Decimal fallback and CNS decisions at verification thresholds."""

import math
import random
import unittest
from unittest.mock import patch

from opengams.ir import (
    STRICT_TOLERANCE, EqSense, EquationIR, ObjSense, OptimizationProblem, ProblemType, VariableIR, _square_failures,
    residual_interval,
)
from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.arith import EPS, NA, UNDF
from opengams.lang.precise import UNKNOWN, _Rules, _post_order, precise_interval


class VerificationIntervalTests(unittest.TestCase):
    def test_special_values_in_decimal_fallback(self):
        x = NLVar(0)
        for name, value in (("NaN", float("nan")), ("NA", NA), ("UNDF", UNDF)):
            with self.subTest(name=name):
                self.assertEqual(precise_interval(NLBinOp("/", x, NLConst(2)), [value]), UNKNOWN)
                self.assertEqual(precise_interval(NLBinOp("*", x, NLConst(0)), [value]), (0.0, 0.0))
                self.assertEqual(precise_interval(NLBinOp("**", x, NLConst(2)), [value]), UNKNOWN)

        for value in (EPS, math.inf, -math.inf, (1.0, math.inf), (-math.inf, -1.0)):
            for op, rhs in (("*", 0), ("*", 2), ("/", 2), ("**", 2)):
                with self.subTest(value=value, op=op, rhs=rhs):
                    node = NLBinOp(op, x, NLConst(rhs))
                    row = EquationIR(0, "row", (), EqSense.EQ, {}, exact=lambda: node)
                    bounds = residual_interval(row, [value], accept=(-STRICT_TOLERANCE, STRICT_TOLERANCE))
                    expected = precise_interval(node, [value])
                    self.assertEqual(bounds, expected)
                    self.assertEqual(tuple(math.copysign(1, b) for b in bounds),
                                     tuple(math.copysign(1, b) for b in expected))

    def test_random_shared_graphs(self):
        rng = random.Random(90)
        for _ in range(300):
            nodes = [NLVar(0), NLVar(1), NLConst(rng.uniform(-2, 2)), NLConst(rng.choice([2, -3, 0.5]))]
            for _ in range(12):
                a, b = rng.choices(nodes, k=2)
                op = rng.choice(("+", "-", "*", "/", "**", "min", "max", "log", "sqr"))
                nodes.append(NLUnaryOp(op, a) if op in ("log", "sqr") else NLBinOp(op, a, b))
            for x in ([rng.uniform(-3, 3), rng.uniform(0.1, 2)], [(1.0, 2.0), (2.0, 4.0)]):
                row = EquationIR(0, "row", (), EqSense.EQ, {}, exact=lambda: nodes[-1])
                low, high = residual_interval(row, x, accept=(-STRICT_TOLERANCE, STRICT_TOLERANCE))
                expected_low, expected_high = precise_interval(nodes[-1], x)
                self.assertLessEqual(low, expected_low)
                self.assertGreaterEqual(high, expected_high)

    def test_deep_graph_and_precision_retry(self):
        third = NLBinOp("/", NLConst(1), NLConst(3))
        wide = NLBinOp("*", NLConst(1e95), NLBinOp("-", third, third))
        self.assertGreater(_Rules(40).run(_post_order(wide), ())[1], 1)
        self.assertLess(precise_interval(wide, ())[1], 1e-20)

        node = NLVar(0)
        for _ in range(1600):
            node = NLBinOp("+", node, NLConst(1))
        self.assertEqual(precise_interval(node, [1.0]), (1601.0, 1601.0))
        absent = NLAbsent(-1, -1.0, 2.0)
        self.assertEqual(precise_interval(NLBinOp("-", absent, absent), ()), (0.0, 0.0))

    def test_cns_failure_lists_at_threshold_and_after_mutation(self):
        x = [0.0]
        var = VariableIR(0, "x", ())
        level = NLVar(0)
        parameter = NLConst(STRICT_TOLERANCE)
        original = parameter
        row = EquationIR(0, "balance", (), EqSense.EQ, {0: 1.0}, exact=lambda: original)
        problem = OptimizationProblem("m", ProblemType.CNS, ObjSense.MIN, "", -1, [var], [row])

        def compare(last_digit=False):
            failures = list(_square_failures(problem, x, last_digit))
            with patch("opengams.ir._cns_decimal_context", return_value=False):
                self.assertEqual(list(_square_failures(problem, x, last_digit)), failures)
            return failures

        self.assertEqual(compare(), [])
        parameter.value = math.nextafter(STRICT_TOLERANCE, math.inf)
        self.assertEqual(len(compare()), 1)
        parameter.value = math.nextafter(STRICT_TOLERANCE, 0.0)
        self.assertEqual(compare(), [])
        original = NLBinOp("+", level, parameter)
        x[0] = -math.ulp(STRICT_TOLERANCE)
        self.assertEqual(compare(), [])
        x[0] *= -2
        self.assertEqual(len(compare()), 1)
        var.upper = -1.0
        self.assertEqual(len(compare()), 2)
        var.upper = math.inf
        x[0] = 0.0
        huge = NLConst(1e150)
        original = NLBinOp("-", NLBinOp("+", huge, NLConst(1)), huge)
        self.assertIn("too uncertain", compare()[0][1])
        huge.value = 1e20
        self.assertEqual(compare(), [(1.0, "Equation balance is violated by 1.000e+00")])
        original = parameter
        parameter.value = math.nextafter(STRICT_TOLERANCE, math.inf)
        x[0] = 1.0
        self.assertEqual(compare(last_digit=True), [])
        var.lower = var.upper = 1.0
        self.assertEqual(len(compare(last_digit=True)), 1)
        original = NLUnaryOp("log", NLConst(-1))
        self.assertIn("too uncertain", compare()[0][1])
        row.nl_node = original
        self.assertIn("undefined", compare()[0][1])


class OriginalFactorTests(unittest.TestCase):
    def test_literal_divided_by_finite_expression_keeps_the_graph(self):
        from opengams.lang.evaluator import _zero_factor

        for value in (0.0, -2.0, 1e308, 5e-324):
            divisor = NLBinOp("max", NLConst(0), NLBinOp("*", NLUnaryOp("abs", NLConst(value)), NLConst(3)))
            for numerator in (1.0, -1.0, 5e-324):
                division = NLBinOp("/", NLConst(numerator), divisor)
                self.assertNotEqual(precise_interval(division, ()), (0.0, 0.0))
                with patch("opengams.lang.evaluator.precise_interval", side_effect=AssertionError):
                    self.assertFalse(_zero_factor(division))

    def test_other_divisions_still_use_decimal(self):
        from opengams.lang.ad import NLFunction
        from opengams.lang.evaluator import _zero_factor
        from opengams.lang.precise import loses_constants

        zero, one, huge = NLConst(0), NLConst(1), NLConst(1e16)
        cancelled = NLBinOp("-", NLBinOp("+", huge, one), huge)
        for a, b in ((zero, one), (cancelled, one), (one, NLFunction("infinite", (), math.inf)),
                     (one, NLBinOp("**", huge, huge)), (zero, zero)):
            node = NLBinOp("/", a, b)
            expected = precise_interval(node, ()) == (0.0, 0.0) and not loses_constants(
                node, lambda _: (0.0, 0.0), 0.0, 0.0)
            self.assertEqual(_zero_factor(node), expected)
