import math
import random
import unittest
from decimal import Decimal, localcontext
from unittest.mock import patch

from opengams import ir
from opengams.lang.ad import NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.precise import PRECISIONS, _post_order, _Rules, precise_interval
from opengams.lang.runtime import GAMSRuntime


class CNSEnclosureTests(unittest.TestCase):
    def test_original_compilation_reuses_code_only(self):
        rt = GAMSRuntime()
        rt.run_source("Scalar p / 2 /; Variables x,y; Equation e; e.. p*x =e= y.l; y.l = 1;")

        def check(expected, column=1):
            row = rt.original_rows("e", {("x", ()): column}, None)[()]
            self.assertEqual(precise_interval(row, [9.0, 5.0]), (expected, expected))

        check(9)
        with patch.object(rt.ev, "sym", wraps=rt.ev.sym) as compile_part:
            check(17, column=0)
            rt.run_source("p = 3;")
            check(14)
            rt.run_source("y.l = 4;")
            check(11)
            rt.run_source("x.fx = 6;")
            check(14)
            compile_part.assert_not_called()
            self.assertEqual(rt.original_rows("e", {}, None, set()), {})
            rt.run_source("x.lo = -inf; x.up = inf;")
            check(11)
        rt.run_source("$onMultiR\ne.. x =e= 7;")
        check(-2)

    def test_only_proven_nonzero_factors_skip_decimal(self):
        factor = NLBinOp("/", NLConst(1), NLConst(3))
        with patch.object(ir, "precise_interval", wraps=precise_interval) as decimal:
            self.assertFalse(ir.vanishing_factor(factor))
            decimal.assert_not_called()

        for node in (NLBinOp("-", NLConst(1), NLConst(1)),
                     NLBinOp("-", NLBinOp("+", NLConst(1e16), NLConst(1)), NLConst(1e16)),
                     NLBinOp("/", NLConst(1), NLConst(0))):
            with patch.object(ir, "precise_interval", wraps=precise_interval) as decimal:
                self.assertEqual(ir.vanishing_factor(node), precise_interval(node, ()) == (0.0, 0.0))
                decimal.assert_called_once_with(node, ())

    def test_random_graphs_enclose_decimal_endpoints(self):
        rng = random.Random(935)

        def graph(depth):
            if not depth or rng.random() < 0.25:
                return NLVar(rng.randrange(4))
            op = rng.choice(("+", "-", "*", "/", "sqr", "neg"))
            left = graph(depth - 1)
            if op == "neg":
                return NLUnaryOp("-", left)
            return NLUnaryOp(op, left) if op == "sqr" else NLBinOp(op, left, graph(depth - 1))

        covered = 0
        for _ in range(1500):
            root = graph(4)
            x = [math.ldexp(rng.uniform(-1, 1), rng.randrange(-110, 111)) for _ in range(4)]
            try:
                low, high = ir._cns_enclosure(root, x)
            except ir._NeedsDecimal:
                continue
            order = _post_order(root)
            for digits in PRECISIONS:
                exact_low, exact_high = _Rules(digits).run(order, x)
                self.assertLessEqual(Decimal(low), exact_low)
                self.assertLessEqual(exact_high, Decimal(high))
            eq = ir.EquationIR(0, "row", (), rng.choice([ir.EqSense.EQ, ir.EqSense.LE, ir.EqSense.GE]),
                               {0: 1.0}, exact=lambda: root)
            problem = ir.OptimizationProblem("m", ir.ProblemType.CNS, ir.ObjSense.MIN, "", -1,
                                             [ir.VariableIR(i, "x", (str(i),)) for i in range(4)], [eq])
            with patch.object(ir, "_cns_enclosure", side_effect=ir._NeedsDecimal):
                expected = list(ir._square_failures(problem, x))
            self.assertEqual(list(ir._square_failures(problem, x)), expected)
            covered += 1
        self.assertGreater(covered, 1000)

    def test_square_uses_original_row_and_keeps_fallback_messages(self):
        folded = NLVar(0)
        original = NLBinOp("+", folded, NLConst(0))
        eq = ir.EquationIR(0, "balance", (), ir.EqSense.EQ,
                           linear_coeffs={0: 1.0}, exact=lambda: original)
        problem = ir.OptimizationProblem("test", ir.ProblemType.CNS, ir.ObjSense.MIN, "", -1,
                                         [ir.VariableIR(0, "x", ())], [eq])
        x = [0.0]
        with patch.object(ir, "precise_interval", wraps=precise_interval) as decimal:
            self.assertEqual(list(ir._square_failures(problem, x)), [])
            decimal.assert_not_called()

        with localcontext() as ctx, patch.object(ir, "precise_interval", wraps=precise_interval) as decimal:
            ctx.Emax = 99
            self.assertEqual(list(ir._square_failures(problem, x)), [])
            decimal.assert_called_once_with(original, x)

        limit = ir.STRICT_TOLERANCE
        original.right = NLConst(math.nextafter(limit, 0.0))
        for root, point in (
            (original, x),
            (original, [math.ulp(limit) * 2]),
            (NLBinOp("-", NLBinOp("+", NLConst(1e100), NLConst(1)), NLConst(1e100)), x),
            (NLBinOp("/", NLConst(1), folded), x),
            (NLBinOp("+", folded, NLConst(0)), [math.ulp(0.0)]),
        ):
            with self.subTest(root=root, point=point):
                eq.exact = lambda: root
                with patch.object(ir, "_cns_enclosure", side_effect=ir._NeedsDecimal):
                    expected = list(ir._square_failures(problem, point))
                with patch.object(ir, "precise_interval", wraps=precise_interval) as decimal:
                    self.assertEqual(list(ir._square_failures(problem, point)), expected)
                    decimal.assert_called_once_with(root, point)
