import gc
import math
import random
import unittest
from decimal import Decimal, localcontext
from tempfile import TemporaryDirectory
from unittest.mock import patch

from opengams import ir
from opengams.errors import EvaluationError
from opengams.lang.ad import NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.lang.precise import PRECISIONS, _post_order, _Rules, precise_interval
from opengams.lang.runtime import GAMSRuntime


class CNSEnclosureTests(unittest.TestCase):
    def test_collection_restored_after_failed_cns_check(self):
        row = ir.EquationIR(0, "e", (), ir.EqSense.EQ)
        problem = ir.OptimizationProblem("m", ir.ProblemType.CNS, ir.ObjSense.MIN, "", -1, [], [row] * 1000)
        enabled = gc.isenabled()
        try:
            with patch.object(ir.threading, "active_count", return_value=1):
                for before in (True, False):
                    (gc.enable if before else gc.disable)()
                    self.assertIsNone(ir.complementarity_failures(problem, [0.0]))
                    self.assertEqual(gc.isenabled(), before)
        finally:
            (gc.enable if enabled else gc.disable)()

    def test_tree_interval_matches_iterative_evaluation(self):
        a = NLBinOp("/", NLConst(1), NLConst(3))
        shared = a
        for _ in range(30):
            shared = NLBinOp("+", shared, shared)
        for node in (a, shared, NLBinOp("*", a, NLConst(1e40)), NLBinOp("-", NLVar(0), NLVar(0))):
            for point in ([2.0], [(-1.0, 1.0)]):
                with patch.object(_Rules, "tree", side_effect=RecursionError):
                    expected = precise_interval(node, point)
                self.assertEqual(precise_interval(node, point), expected)

    def test_exact_rows_follow_changes_between_solves(self):
        declarations = """
            Set t /first,second/, i /a,b/, s(i) /a/, u(i) /a/;
            Alias (u,j);
            Scalar p /2/, flag /0/;
            Variables x, f, bnd;
            f.fx=3; bnd.up=4;
            Equation e;
            e.. x =e= p*f + bnd.up + sum(s, 5) + sum(j, 7) + (11$flag);
            Model m /all/;
            m.holdfixed=1;
        """
        solve = "solve m using cns;"
        for change, delta in (
            ("p=4;", 6), ("bnd.up=8;", 4), ("f.fx=5;", 4),
            ("s('b')=yes;", 5), ("u('b')=yes;", 7), ("flag=1;", 11),
        ):
            for loop in (False, True):
                with self.subTest(change=change, loop=loop):
                    body = f"loop(t, if(ord(t)=2, {change}); {solve});" if loop else solve + change + solve
                    records = GAMSRuntime().run_source(declarations + body).solves
                    self.assertEqual(len(records), 2)
                    for record, expected in zip(records, (22, 22 + delta)):
                        self.assertEqual(record.result.model_status, ir.ModelStatus.SOLVED)
                        row, = record.problem.equations
                        self.assertEqual(ir.residual_interval(row, [0.0]), (-expected, -expected))
                        self.assertAlmostEqual(record.result.primal[0], expected)

    def test_solve_records_follow_replaced_context_list(self):
        source = "Variable x; equation e; e.. x=e=2; model m /all/; solve m using cns;"
        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                rt = GAMSRuntime(check_only=check_only)
                ctx = rt.run_source(source)
                old = ctx.solves
                ctx.solves = []
                rt.run_source("solve m using cns;")
                self.assertEqual((len(ctx.solves), len(old)), (1, 1))

        records = []
        rt = GAMSRuntime(check_only=True, record_solve=records.append)
        ctx = rt.run_source(source)
        self.assertEqual(len(records), 1)
        self.assertEqual(ctx.solves, [])

    def test_original_join_replans_after_set_sizes_change(self):
        rt = GAMSRuntime()
        rt.run_source("""
            Set i /i1*i3/, k /j1*j3/, j(k) /j3/;
            Variable x(i,k), y;
            x.fx(i,k)=1;
            x.fx('i1','j1')=1e160; x.fx('i2','j1')=-1e160;
            Equation e;
            e.. y + sum((i,j),x(i,j)) =e= 7;
        """)

        def residual():
            row = rt.original_rows("e", {("y", ()): 0}, None)[()]
            return precise_interval(row, [0.0])

        self.assertEqual(residual(), (-4.0, -4.0))
        rt.run_source("j(k)=yes;")
        low, high = residual()
        self.assertLess(low, -1e32)
        self.assertGreater(high, 1e32)

    def test_original_compilation_rechecks_literal_membership(self):
        rt = GAMSRuntime()
        rt.run_source("""
            Set i /i1*i2/, j(i) /i1/; Variable y;
            Parameter p(j); p('i1')=1; Equation e; e.. y=e=p('i1');
        """)
        columns = {("y", ()): 0}
        rt.original_rows("e", columns, None)
        rt.run_source("j('i1')=no;")
        with self.assertRaisesRegex(EvaluationError, "is not a member of set 'j'"):
            rt.original_rows("e", columns, None)

    def test_original_rows_use_current_solve_values(self):
        rt = GAMSRuntime()
        rt.run_source("Scalar p / 2 /; Variables x,y; Equation e; e.. p*x =e= y.l; y.l = 1;")

        def check(expected, column=1):
            row = rt.original_rows("e", {("x", ()): column}, None)[()]
            self.assertEqual(precise_interval(row, [9.0, 5.0]), (expected, expected))

        check(9)
        check(17, column=0)
        rt.run_source("p = 3;")
        check(14)
        rt.run_source("y.l = 4;")
        check(11)
        rt.run_source("x.fx = 6;")
        check(14)
        self.assertEqual(rt.original_rows("e", {}, None, set()), {})
        rt.run_source("x.lo = -inf; x.up = inf;")
        check(11)
        rt.run_source("$onMultiR\ne.. x =e= 7;")
        check(-2)

    def test_original_rows_see_dimension_changed_by_gdx_load(self):
        with TemporaryDirectory() as base_dir:
            rt = GAMSRuntime(base_dir=base_dir)
            rt.run_source("""
                Set pairs(*,*) /a.b/, k;
                execute_unload 'pairs.gdx', pairs;
                Variable y; Equation e;
                e.. y=e=sum(k,card(k.tl));
            """)
            columns = {("y", ()): 0}
            row = rt.original_rows("e", columns, None)[()]
            self.assertEqual(precise_interval(row, [0.0]), (0.0, 0.0))
            rt.run_source("execute_load 'pairs.gdx', k=pairs;")
            row = rt.original_rows("e", columns, None)[()]
            self.assertEqual(precise_interval(row, [1.0]), (-2.0, -2.0))

    def test_original_rows_see_title_from_new_source(self):
        rt = GAMSRuntime()
        rt.run_source("$title abc\nVariable x; Equation e; e.. x=e=card(system.title);")
        columns = {("x", ()): 0}
        row = rt.original_rows("e", columns, None)[()]
        self.assertEqual(precise_interval(row, [3.0]), (0.0, 0.0))
        rt.run_source("$title abcdef\n")
        row = rt.original_rows("e", columns, None)[()]
        self.assertEqual(precise_interval(row, [3.0]), (-3.0, -3.0))

    def test_original_rows_recheck_domain_mode_from_new_source(self):
        rt = GAMSRuntime()
        rt.run_source("""$onUni
            Set i /a/, j /b/; Parameter p(j);
            Variable x; Equation e; e.. x=e=sum(i,p(i)+1);
        """)
        columns = {("x", ()): 0}
        row = rt.original_rows("e", columns, None)[()]
        self.assertEqual(precise_interval(row, [1.0]), (0.0, 0.0))
        rt.run_source("")
        with self.assertRaises(EvaluationError):
            rt.original_rows("e", columns, None)

    def test_product_and_quotient_enclose_all_four_corners(self):
        # Cancellation widens each input enough that a missing corner exceeds the final padding.
        def interval(value):
            large = NLConst(1e15)
            return NLBinOp("-", NLBinOp("+", large, NLConst(value)), large)

        for sign in (1, -1):
            left, right = interval(sign * 2.0), interval(3.0)
            for op in ("*", "/"):
                with self.subTest(sign=sign, op=op):
                    low, high = ir._cns_enclosure(NLBinOp(op, left, right), ())
                    for x in ir._cns_enclosure(left, ()):
                        for y in ir._cns_enclosure(right, ()):
                            corner = x * y if op == "*" else x / y
                            self.assertLessEqual(low, corner)
                            self.assertLessEqual(corner, high)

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
