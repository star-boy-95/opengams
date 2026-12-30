import math
import random
import sys
import unittest
from decimal import localcontext
from unittest.mock import patch

from opengams import ir
from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.precise import PRECISIONS, _outward, _post_order, _Rules
from opengams.lang.runtime import GAMSRuntime

try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, "NumPy is optional")
class BulkCNSTests(unittest.TestCase):
    def test_batch_proves_one_partial_or_retries_the_written_row(self):
        rt = GAMSRuntime()
        rt.run_source("""
            Set i /1*1000/; Positive Variable p(i); Equation e(i);
            e(i).. exp(log(p(i))) + p(i)**0.3 =e= 2;
            Model m /all/;
        """)
        problem = rt.instantiate_model("m", "cns")
        with patch.object(ir, "written_gradient", wraps=ir.written_gradient) as slow:
            self.assertEqual(ir.complementarity_failures(problem, [1.0] * 1000), [])
            slow.assert_not_called()

        for term in ("(1e16+1-1e16-1)*p(i)", "1e16*p(i)+p(i)-1e16*p(i)-p(i)",
                     "log(p(i))-log(p(i))", "exp(p(i))-exp(p(i))", "p(i)**0.3-p(i)**0.3"):
            with self.subTest(term=term):
                rt = GAMSRuntime()
                rt.run_source(f"""
                    Set i /1*1000/; Positive Variable p(i); Equation e(i);
                    e(i).. 1e-8*(p(i)-1)+{term} =e= 0;
                    Model m /all/;
                """)
                problem = rt.instantiate_model("m", "cns")
                point = [0.5] + [1.0] * 999
                expected = list(ir._square_failures(problem, point))
                self.assertEqual(len(expected), 1)
                self.assertEqual(ir.complementarity_failures(problem, point), expected)

    def test_partial_bounds_include_the_analytic_slope(self):
        from opengams.lang.enclosure import _Batch

        p = NLVar(0)
        for v in (0.25, 0.9, 1.0, 1.75, 4.0):
            batch = _Batch([v])
            for node, target in (
                (NLUnaryOp("exp", p), math.exp(v)), (NLUnaryOp("log", p), 1 / v),
                (NLUnaryOp("sqr", p), 2 * v), (NLBinOp("/", NLConst(2), p), -2 / v**2),
                (NLBinOp("**", p, p), v**v * (1 + math.log(v))),
                (NLBinOp("-", NLBinOp("*", p, p), p), 2 * v - 1),
            ):
                batch.remaining = 512
                _, slope = batch.row(node)
                low, high = next(batch.evaluate([slope]))
                self.assertLessEqual(low, target)
                self.assertGreaterEqual(high, target)

    def test_node_that_changes_the_point_leaves_all_rows_to_the_scalar_check(self):
        class Change(NLVar):
            def _forward(self, x, values):
                x[999] = 2.0
                return super()._forward(x, values)

        rt = GAMSRuntime()
        rt.run_source("Set i /i1*i1000/; Variable x(i); Equation e(i); e(i).. x(i) =e= 1; Model m /all/;")
        problem = rt.instantiate_model("m", "cns")
        first = problem.equations[0]
        first.nl_node = Change(0)
        first.nl_eval, first.is_linear = first.nl_node.eval_and_grad, False
        self.assertEqual(ir.complementarity_failures(problem, [1.0] * 1000),
                         [(1.0, "Equation e(i1000) is violated by 1.000e+00")])

    def test_batch_uses_this_years_rows_and_values(self):
        from opengams.lang import enclosure

        rt = GAMSRuntime()
        rt.run_source("""
            Set t /a,b/, ts(t) /a/, i /i1*i1001/, s(t) /a/;
            Alias (s,j);
            Scalar p /2/, flag /0/;
            Variables x(i,t), f, y;
            f.fx=3; y.up=4;
            Equation e(i,t);
            e(i,ts(t)).. x(i,t) =e= p*f + y.up + sum(j,5) + (11$flag) + ord(t);
            Model m /all/;
            m.holdfixed=1;
        """)
        for expected, change in (
            (16, ""), (17, "ts(t)=not ts(t);"), (20, "p=3;"), (14, "f.fx=1;"),
            (16, "y.up=6;"), (21, "s('b')=yes;"), (32, "flag=1;"), (29, "p=0;"), (31, "p=2;"),
        ):
            with self.subTest(change=change):
                if change:
                    rt.run_source(change)
                problem = rt.instantiate_model("m", "cns")
                x = [float(expected)] * problem.num_vars
                with patch.object(enclosure, "unresolved", wraps=enclosure.unresolved) as fast:
                    self.assertEqual(ir.complementarity_failures(problem, x), [])
                    fast.assert_called_once()
                x[0] += 1.01e-6
                x[-1] -= 2e-6
                failures = ir.complementarity_failures(problem, x)
                self.assertEqual(len(failures), 2)
                with patch.dict(sys.modules, {"opengams.lang.enclosure": None}):
                    self.assertEqual(ir.complementarity_failures(problem, x), failures)
                with localcontext() as ctx, patch.object(enclosure, "unresolved") as fast:
                    ctx.Emax = 99
                    self.assertEqual(ir.complementarity_failures(problem, x), failures)
                    fast.assert_not_called()

    def test_wide_unsafe_and_unsupported_nodes_need_the_scalar_check(self):
        from opengams.lang.enclosure import _Batch

        batch = _Batch([1.0])
        x = NLVar(0)
        huge = NLConst(1e16)
        cancelled = NLBinOp("-", NLBinOp("+", huge, x), huge)
        nodes = [cancelled, NLBinOp("/", x, cancelled), NLBinOp("**", NLConst(-1), x),
                 NLBinOp("max", NLConst(1e200), x), NLBinOp("**", x, NLConst(21))]
        batch.remaining = 512
        with np.errstate(all="ignore"):
            first, *others = batch.evaluate([batch.emit(node) for node in nodes])
        self.assertLess(first[0], 0)
        self.assertGreater(first[1], 1)
        self.assertTrue(all(math.isnan(lo) and math.isnan(hi) for lo, hi in others))
        shared = x
        for _ in range(40):
            shared = NLBinOp("+", shared, shared)
        for node in (NLAbsent(-1, -1, 1), NLUnaryOp("tan", x), shared):
            batch.remaining = 512
            with self.assertRaises(ValueError):
                batch.emit(node)

    def test_power_and_arithmetic_enclose_both_decimal_passes(self):
        from opengams.lang.enclosure import _Batch

        rng = random.Random(9293)
        batch = _Batch([1.0])
        nodes, roots = [], []
        for _ in range(600):
            base = rng.choice([1.0, 1 / 1024, 1024.0, 2 ** rng.uniform(-10, 10)])
            exponent = rng.choice([-20, 0, 1, 20, rng.uniform(-20, 20), rng.uniform(-1, 1)])
            a = NLBinOp("*", NLVar(0), NLConst(base))
            b = NLBinOp("/", NLConst(exponent), NLConst(1))
            power = NLBinOp("**", a, b)
            node = NLBinOp("-", NLBinOp("max", NLUnaryOp("abs", power), NLConst(0)), NLConst(1))
            nodes.append(node)
            batch.remaining = 512
            roots.append(batch.emit(node))
        checked = 0
        with np.errstate(all="ignore"):
            bounds = batch.evaluate(roots)
        for node, (low, high) in zip(nodes, bounds):
            if math.isnan(low):
                continue
            checked += 1
            for digits in PRECISIONS:
                lo, hi = _Rules(digits).run(_post_order(node), [1.0])
                self.assertLessEqual(low, _outward(lo, -math.inf))
                self.assertGreaterEqual(high, _outward(hi, math.inf))
        self.assertGreater(checked, 150)
