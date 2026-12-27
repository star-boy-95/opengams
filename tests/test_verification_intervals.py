"""Differential checks against the original two-pass Decimal evaluator."""

import math
import random
import unittest
from unittest.mock import patch

from opengams.ir import (
    STRICT_TOLERANCE, EqSense, EquationIR, ObjSense, OptimizationProblem, ProblemType, VariableIR, _square_failures,
)
from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.arith import EPS, NA, UNDF
from opengams.lang.precise import (
    PRECISIONS, UNKNOWN, _SHARP, _ZERO, _Rules, _Undecided, _outward, _post_order, precise_interval,
)


class _ReferenceRules(_Rules):
    def mul(self, a, b):
        if a[0] == a[1] and b[0] == b[1]:
            return self.down.multiply(a[0], b[0]), self.up.multiply(a[0], b[0])
        pairs = [(p, q) if p and q else (_ZERO, _ZERO) for p in a for q in b]
        return min(self.down.multiply(p, q) for p, q in pairs), max(self.up.multiply(p, q) for p, q in pairs)

    def div(self, a, b):
        if b[0] <= 0 <= b[1]:
            raise _Undecided
        return min(self.down.divide(p, q) for p in a for q in b), max(self.up.divide(p, q) for p in a for q in b)

    def integer_power(self, a, n):
        if n < 0 and a[0] <= 0 <= a[1]:
            raise _Undecided
        ends = [self._point_power(end, n) for end in a]
        low, high = min(end[0] for end in ends), max(end[1] for end in ends)
        return (_ZERO if n % 2 == 0 and a[0] < 0 < a[1] else low), high


def _reference(root, x):
    found = None
    order = _post_order(root)
    for digits in PRECISIONS:
        try:
            found = _ReferenceRules(digits).run(order, x)
        except (_Undecided, ArithmeticError, ValueError):
            continue
        if found[0] == found[1] or found[1] - found[0] <= _SHARP:
            break
    return UNKNOWN if found is None else (_outward(found[0], -math.inf), _outward(found[1], math.inf))


class VerificationIntervalTests(unittest.TestCase):
    def test_special_values_in_interval_shortcuts(self):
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
                    bounds = precise_interval(node, [value])
                    expected = _reference(node, [value])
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
                self.assertEqual(precise_interval(nodes[-1], x), _reference(nodes[-1], x))

    def test_deep_graph_and_precision_retry(self):
        third = NLBinOp("/", NLConst(1), NLConst(3))
        wide = NLBinOp("*", NLConst(1e95), NLBinOp("-", third, third))
        self.assertGreater(_ReferenceRules(40).run(_post_order(wide), ())[1], 1)
        self.assertLess(precise_interval(wide, ())[1], 1e-20)
        self.assertEqual(precise_interval(wide, ()), _reference(wide, ()))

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
            with patch("opengams.ir.precise_interval", _reference), patch("opengams.ir._cns_decimal_context", return_value=False):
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
