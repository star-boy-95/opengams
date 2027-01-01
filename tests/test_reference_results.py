import unittest

from opengams import _backend, run_gams
from opengams.gdx.model import is_na


class DiscreteMarginals(unittest.TestCase):
    model = """
        binary variable b; positive variable x; variable z;
        equations cost, cover;
        cost.. z =e= 3*b + 8*x;
        cover.. x + b =g= 4;
        model p /all/;
    """

    def test_fixed_prices(self):
        for kind in ("mip", "minlp", "miqcp"):
            with self.subTest(kind=kind):
                c = run_gams(self.model + f"solve p using {kind} minimizing z;")
                self.assertEqual(c.models["p"].results["marginals"], 1)
                self.assertAlmostEqual(c.eqs["cover"].marginal[()], 8)
                self.assertAlmostEqual(c.vars["b"].marginal[()], -5)

    def test_disabled(self):
        c = run_gams(self.model + "p.requestmarginals=0; solve p using mip minimizing z;")
        self.assertEqual(c.models["p"].results["marginals"], 0)
        self.assertTrue(is_na(c.vars["b"].marginal[()]))
        self.assertTrue(is_na(c.eqs["cover"].marginal[()]))
        self.assertEqual(c.vars["z"].level[()], 27)

    def test_nonlinear_fixed_column(self):
        from opengams.solvers.ipopt import IPOPTSolver
        if not IPOPTSolver().is_available():
            self.skipTest("requires IPOPT")
        model = self.model.replace("8*x", "8*sqr(x)")
        c = run_gams(model + "solve p using minlp minimizing z;", solver="minlp")
        self.assertAlmostEqual(c.vars["b"].marginal[()], -45, places=5)
        self.assertAlmostEqual(c.eqs["cover"].marginal[()], 48, places=5)

    def test_exhausted_budget(self):
        from unittest.mock import patch

        from opengams.solvers.registry import SolverRegistry
        job = run_gams(self.model + "solve p using mip minimizing z;").solves[0]
        job.problem.options["reslim"] = 0
        with patch.object(SolverRegistry, "_solve_model", return_value=job.result) as solve:
            result = SolverRegistry().solve(job.problem)
            solve.assert_called_once()
        self.assertTrue(is_na(result.duals[0]))
        self.assertTrue(result.is_optimal)
        self.assertEqual(result.objective_value, 27)

    def test_rounding_can_make_fixed_problem_infeasible(self):
        from unittest.mock import patch

        from opengams.solvers.registry import SolverRegistry
        job = run_gams(self.model + "solve p using mip minimizing z;").solves[0]
        registry = SolverRegistry()
        self.assertEqual(job.problem.variables[1].symbol, "b")
        job.result.primal[1] = 0.9999999
        job.problem.variables[1].upper = 0.9999999
        with patch.object(registry, "_solve_model", return_value=job.result):
            result = registry.solve(job.problem)
        self.assertTrue(is_na(result.reduced_costs[1]))
        self.assertEqual(result.primal[1], 0.9999999)


class NonlinearConstants(unittest.TestCase):
    def test_scaled_additive_constants(self):
        for expr, value in (("3*(sqr(x)+2)", 6), ("(sqr(x)+2)*3", 6), ("(sqr(x)+2)/4", .5),
                            ("sqr(x+2)", 0), ("2/(sqr(x)+1)", 0), ("x*(sqr(x)+2)", 0)):
            with self.subTest(expr=expr):
                c = run_gams(f"""
                    variable x,z; equation f;
                    x.fx=2; f.. z =e= {expr};
                    model p /all/; solve p using nlp minimizing z;
                """)
                e = c.eqs["f"]
                self.assertEqual((e.lower[()], e.upper[()]), (value, value))
                self.assertAlmostEqual(e.level[()], value)


class ComplementarityPrices(unittest.TestCase):
    def test_declaration_and_label_order_after_matches(self):
        c = run_gams("""
            set i /west,east/;
            variable flow(i),fee; positive variable supply;
            equations balance(i), price, capacity;
            balance(i).. fee+flow(i) =e= 2*ord(i);
            price.. flow('east')+fee*2 =e= 5;
            capacity.. supply =g= 7;
            model p /balance,price,capacity.supply/; solve p using mcp;
        """)
        self.assertAlmostEqual(c.eqs["balance"].marginal[("west",)], 1)
        self.assertAlmostEqual(c.eqs["balance"].marginal[("east",)], 3)
        self.assertAlmostEqual(c.eqs["price"].marginal[()], 1)
        self.assertAlmostEqual(c.eqs["capacity"].marginal[()], 7)


class FailedSolves(unittest.TestCase):
    def test_substitute_has_same_second_chance(self):
        from unittest.mock import patch

        from opengams.ir import ModelStatus, SolveResult, SolveStatus
        from opengams.solvers.registry import DEFAULT_REGISTRY

        ipopt = DEFAULT_REGISTRY._solvers["ipopt"]
        failed = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.ERROR_UNKNOWN)
        with (patch.object(ipopt, "is_available", return_value=True), patch.object(ipopt, "solve", return_value=failed),
              patch("opengams.solvers.registry.recheck_minimum", return_value=(None, False))):
            c = run_gams("""
                variables x,z; equation f; f.. z =e= sqr(x-4);
                model p /all/; option nlp=conopt; solve p using nlp minimizing z;
            """)
        self.assertAlmostEqual(c.vars["x"].level[()], 4)
        self.assertIn("conopt", c.solves[0].result.message)

    def test_no_objective_value_without_point(self):
        c = run_gams("""
            variables x,z; equations cost, bound;
            cost.. z =e= 2*x; bound.. x =g= 4;
            model p /all/; solve p using lp minimizing z;
            x.fx=1; solve p using lp minimizing z;
        """)
        self.assertTrue(is_na(c.models["p"].results["objval"]))
        self.assertEqual(c.vars["z"].level[()], 0)
        self.assertEqual(c.eqs["bound"].marginal[()], 0)

    def test_infeasible_returned_mip_point(self):
        from unittest.mock import patch

        from opengams.ir import ModelStatus, SolveResult, SolveStatus
        from opengams.solvers.registry import DEFAULT_REGISTRY

        highs = DEFAULT_REGISTRY._solvers["highs"]
        bad = SolveResult("highs", SolveStatus.NORMAL_COMPLETION, ModelStatus.OPTIMAL, 0, [0, 0, 0])
        with patch.object(highs, "is_available", return_value=True), patch.object(highs, "solve", return_value=bad):
            c = run_gams(DiscreteMarginals.model + "solve p using mip minimizing z;", solver="highs")
        self.assertEqual(c.solves[0].result.model_status, ModelStatus.INTERMEDIATE_INFEASIBLE)
        self.assertEqual(c.solves[0].result.solve_status, SolveStatus.TERMINATED_BY_SOLVER)

    def test_initial_domain_error_does_not_return_start(self):
        from opengams.solvers.ipopt import IPOPTSolver
        if not IPOPTSolver().is_available():
            self.skipTest("requires IPOPT")
        c = run_gams("""
            variables x,z; equation f;
            x.l=-1; z.l=17; f.. z =e= log(x);
            model p /all/; solve p using nlp minimizing z;
        """, solver="ipopt")
        self.assertTrue(is_na(c.models["p"].results["objval"]))
        self.assertFalse(c.solves[0].result.primal)


class SquareRestart(unittest.TestCase):
    def test_bad_stationary_start(self):
        from opengams.solvers.ipopt import IPOPTSolver
        if not IPOPTSolver().is_available():
            self.skipTest("requires IPOPT")
        for kind, extra in (("cns", ""), ("nlp minimizing z", "variable z; equation cost; cost.. z =g= 0;")):
            with self.subTest(kind=kind):
                c = run_gams(f"""
                    variable x; x.l=-1; equation f;
                    f.. x*sqr(x)-3*x =e= 4;
                    {extra} model p /all/; p.iterlim=500; solve p using {kind};
                """, solver="ipopt")
                result = c.solves[0].result
                self.assertTrue(result.is_optimal, result.message)
                self.assertGreater(c.vars["x"].level[()], 2)
                self.assertLessEqual(result.iterations, 500)
                if extra:
                    self.assertEqual(result.objective_value, 0)
                    self.assertEqual(c.eqs["cost"].marginal[()], 1)


class NothingElseChanges(unittest.TestCase):
    """What the solvers already got right before these corrections stays."""

    def setUp(self):
        from opengams.solvers.ipopt import IPOPTSolver
        if not IPOPTSolver().is_available():
            self.skipTest("requires IPOPT")

    def test_prices_of_the_minlp_solver_at_an_iteration_limit(self):
        c = run_gams("""
            binary variable b; positive variable x; variables z,y; y.fx=1; equations cost,cap;
            cost.. z =e= 3*b+5*y+8*sqr(x); cap.. x+b =g= 4;
            model p /all/; p.iterlim=18; solve p using minlp minimizing z;""", solver="minlp")
        self.assertAlmostEqual(c.eqs["cap"].marginal[()], 48, places=4)
        self.assertAlmostEqual(c.vars["b"].marginal[()], -45, places=4)
        self.assertAlmostEqual(c.vars["y"].marginal[()], 5, places=4)

    def test_slack_next_to_a_large_constant(self):
        c = run_gams("""
            variables x,y,z; x.fx=1e8; y.fx=1; equations f,g;
            f.. 2*(sqr(x)-1e16) =l= y; g.. z =e= y;
            model p /all/; solve p using nlp minimizing z; scalar s; s = f.slack;""")
        self.assertEqual(c.params["s"].get(()), 1)

    def test_success_of_a_substitute_stands(self):
        for objective, limit in (("sqr(x)+max(0,x-1)", 2), ("sqr(x-1)+max(0,x-2)", 5), ("sqr(x-1)+abs(x-2)", 5)):
            with self.subTest(objective):
                c = run_gams(f"variables x,z; equation f; f.. z =e= {objective}; model p /all/; option nlp=conopt; "
                             f"p.iterlim={limit}; solve p using nlp minimizing z;")
                named = run_gams(f"variables x,z; equation f; f.. z =e= {objective}; model p /all/; "
                                 f"p.iterlim={limit}; solve p using nlp minimizing z;", solver="ipopt")
                self.assertEqual(c.solves[0].result.model_status, named.solves[0].result.model_status)
                self.assertEqual(c.vars["x"].level[()], named.vars["x"].level[()])

    def test_no_solution_where_a_function_is_undefined(self):
        for row in ("log(x-1) =l= 5", "y =e= log(x-1)", "y =e= (x-1)*log(x-1)", "y*(x-1) =e= 1", "y =e= sqrt(x-1)"):
            for solver in (None, "ipopt"):
                with self.subTest(row, solver=solver):
                    y = "" if row.startswith("log") else ", y"
                    c = run_gams(f"variable x{y}; equations e, f; e.. x =e= 1; f.. {row}; model p /all/; solve p using cns;",
                                 solver=solver or "auto")
                    before = c.solves[0].result
                    self.assertFalse(before.is_optimal and "another start" in before.message, before.message)

    def test_near_misses_are_no_solutions(self):
        """An undefined point between defined ones, and residuals that come near to 0, but do not reach it."""
        square = "variable x; x.l={}; equations {}; {} model p /all/; p.iterlim=500; solve p using cns;"
        for source in (square.format(1, "e,f", "e.. x =e= 1; f.. log(sqr(x-1)) =l= 5;"),
                       square.format(-1, "f", "f.. 1e-10*(sqr(x-1)+1) =e= 0;"), square.format(-1, "f", "f.. sqr(x-1)+1e-10 =e= 0;"),
                       "variables x,y,z; x.l=1; equations e,f,cost; e.. x =e= 1; f.. y =e= (x-1)*log(sqr(x-1)); cost.. z =g= 0; "
                       "model p /all/; p.iterlim=500; solve p using nlp minimizing z;",
                       "variables x,y; x.l=-1; equations e,f; e.. y =e= 1; f.. 1e6*(y-1)+sqr(log(x))+1e-8 =e= 0; "
                       "model p /all/; p.iterlim=500; solve p using cns;",
                       square.format("-1; x.up=1", "e,g", "e.. x =e= 1+1e-7; g.. log(x) =l= 5;"),
                       square.format(-1, "e,f,g", "e.. x =e= 1; f.. sqr(x-1)+1e-7 =l= 0; g.. log(x) =l= 5;"),
                       "variables x,z; x.l=-1; equations f,cost; f.. sqr(x-1)+1e-10 =e= 0; cost.. z =g= 0; "
                       "model p /all/; p.iterlim=500; solve p using nlp minimizing z;"):
            with self.subTest(source):
                result = run_gams(source, solver="ipopt").solves[0].result
                self.assertFalse(result.is_optimal, result.message)

    def test_roots_found_before(self):
        for row, start, root in (("sqr(x-2)-1", 2, 3), ("sqr(x)-9", 0, 3), ("sqr(x)-sqr(sqr(x))-0.1", 0, 0.335711)):
            with self.subTest(row):
                c = run_gams(f"variable x; x.l={start}; equation f; f.. {row} =e= 0; model p /all/; p.iterlim=500; solve p using cns;")
                self.assertAlmostEqual(c.vars["x"].level[()], root, places=5)


class ComplementarityResidual(unittest.TestCase):
    def test_projected_residual(self):
        for bounds, start, rhs, expected in (("", 3, 10, 7), ("x.up=4;", 3, 10, 1), ("", 3, -9, 3)):
            c = run_gams(f"""
                positive variable x; x.l={start}; {bounds}
                equation f; f.. x =g= {rhs}; model p /f.x/;
                p.iterlim=0; solve p using mcp;
            """, solver="mcp")
            self.assertEqual(c.models["p"].results["objval"], expected)
            self.assertIsNone(c.solves[0].result.objective_value)


class DeclareAndLoad(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        from opengams.gdx.binary import write_gdx
        from opengams.gdx.model import GdxSymbol

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        write_gdx(Path(self.root, "input.gdx"), [
            GdxSymbol("i", "set", 1, records={("z",): "", ("a",): ""}),
            GdxSymbol("j", "alias", 1, alias_of="i"),
            GdxSymbol("p", "par", 1, "prices", ["i"], records={("z",): 2.0, ("a",): 4.0}),
            GdxSymbol("v", "var", 1, domain=["i"], subtype="positive"),
        ])

    def test_domains_alias_and_order(self):
        c = run_gams("""
            variable v;
            $declareAndLoad 'input.gdx'
            $if not declared p $abort missing
            scalar s; s=sum(j,ord(j)*p(j));
        """, base_dir=self.root)
        self.assertEqual(c.params["s"].values[()], 10)
        self.assertEqual(c.params["p"].domain, ["i"])
        self.assertEqual(c.params["p"].description, "prices")
        self.assertEqual(c.vars["v"].var_type.value, "positive")

    def test_multi_and_errors(self):
        from opengams.errors import OpenGAMSError

        for mode, count in (("onMulti", 3), ("onMultiR", 2)):
            c = run_gams(f"set i /b/;\n${mode}\n$declareAndLoad input\n", base_dir=self.root)
            self.assertEqual(len(c.sets["i"].elements), count)
        for before in ("set i /b/;", "set k; parameter p(k);", "scalar p;", "binary variable v;", "set p;"):
            with self.subTest(before=before), self.assertRaises(OpenGAMSError):
                run_gams(before+"\n$declareAndLoad input\n", base_dir=self.root)

    def test_outer_file_and_quoted_description(self):
        from pathlib import Path

        from opengams.gdx.binary import write_gdx
        from opengams.gdx.model import GdxSymbol

        description = 'A "quoted" price; "two"'
        write_gdx(Path(self.root, "more.gdx"), [GdxSymbol("q", "par", text=description, records={(): 7.0})])
        c = run_gams("""
            $gdxin more
            $declareAndLoad input.gdx
            scalar s;
            $load s=q
            $gdxin
            $declareAndLoad more
        """, base_dir=self.root)
        self.assertEqual(c.params["s"].values[()], 7)
        self.assertEqual(c.params["q"].description, description)

    def test_bad_arguments(self):
        from opengams.errors import OpenGAMSError

        for args in ("", "missing", "input p"):
            with self.subTest(args=args), self.assertRaises(OpenGAMSError):
                run_gams(f"$declareAndLoad {args}\n", base_dir=self.root)

    def test_self_domain_and_universe_alias(self):
        import os
        from pathlib import Path
        from unittest.mock import patch

        from opengams.errors import OpenGAMSError
        from opengams.gdx.binary import write_gdx
        from opengams.gdx.model import GdxSymbol

        write_gdx(Path(self.root, "own.gdx"), [
            GdxSymbol("u", "alias", 1, alias_of="*"),
            GdxSymbol("v", "alias", 1, alias_of="u"),
            GdxSymbol("p", "par", 2, domain=["i", "v"], records={("a", "b"): 3.0}),
            GdxSymbol("i", "set", 1, domain=["i"], records={("a",): ""}),
        ])
        with patch.dict(os.environ, {"OPENGAMS_BACKEND": "python"}):
            for head in ("", "set i;", "set i(*);", "set i(i);", "alias (*,u); set i(u);"):
                with self.subTest(head=head):
                    c = run_gams(
                        f"{head}\n$declareAndLoad own.gdx\nscalar r; r = sum((i,v), p(i,v));\n",
                        base_dir=self.root,
                    )
                    self.assertEqual(c.params["r"].values[()], 3.0)
            # Preserving self-domain `Set i(i)` keeps domain checks 170/171 intact.
            for head in ("", "set i;"):
                for body in (
                    "set j /j1/; parameter q(j); q('j1')$i('j1') = 1;",
                    "set j /j1/; parameter q(j); q(j)$i(j) = 1;",
                ):
                    with self.subTest(head=head, body=body), self.assertRaises(OpenGAMSError):
                        run_gams(f"{head}\n$declareAndLoad own.gdx\n{body}\n", base_dir=self.root)

        write_gdx(Path(self.root, "cycle.gdx"), [
            GdxSymbol("a", "set", 1, domain=["b"], records={("x",): ""}),
            GdxSymbol("b", "set", 1, domain=["a"], records={("x",): ""}),
        ])
        write_gdx(Path(self.root, "self2d.gdx"), [
            GdxSymbol("j", "set", 1, domain=["*"], records={("x",): ""}),
            GdxSymbol("i", "set", 2, domain=["i", "j"], records={("x", "x"): ""}),
        ])
        with patch.dict(os.environ, {"OPENGAMS_BACKEND": "python"}):
            for src in ("$declareAndLoad cycle.gdx\n", "set i;\n$declareAndLoad self2d.gdx\n"):
                with self.subTest(src=src), self.assertRaises(OpenGAMSError):
                    run_gams(src, base_dir=self.root)


class LinearVerification(unittest.TestCase):
    def test_literal_terms_and_cancellation(self):
        from unittest.mock import patch

        from opengams.ir import EqSense, EquationIR, _linear_row_differs
        from opengams.lang.ad import NLBinOp, NLConst, NLVar

        x, y = NLVar(0), NLVar(1)
        total = NLBinOp("+", NLBinOp("*", NLConst(.45), x), y)
        row = EquationIR(0, "e", (), EqSense.EQ, {0: .45, 1: 1}, 1,
                         exact=lambda: NLBinOp("-", total, NLConst(1)))
        with patch("opengams.ir.affine_intervals", side_effect=AssertionError):
            self.assertFalse(_linear_row_differs(row, [], {}, [0, 0]))
        large = NLConst(1e16)
        lost = NLBinOp("-", NLBinOp("+", large, NLConst(1)), large)
        row.exact = lambda: NLBinOp("-", total, lost)
        row.rhs = 0
        self.assertTrue(_linear_row_differs(row, [], {}, [0, 0]))

    def test_literal_products_only_change_sign(self):
        from opengams.ir import EqSense, EquationIR, _literal_row
        from opengams.lang.ad import NLBinOp, NLConst, NLVar

        row = EquationIR(0, "e", (), EqSense.EQ, {0: .45})
        for a, b, literal in ((-1, -.45, True), (.45, 1, True), (.9, .5, False), (-1, .45, False)):
            term = NLBinOp("*", NLBinOp("*", NLConst(a), NLConst(b)), NLVar(0))
            self.assertEqual(_literal_row(term, row), literal)


class SecondRound(unittest.TestCase):
    """Published programs of GAMS that 0.6.4 refused, and prices that it lost."""

    def test_variable_that_makes_a_line_a_comment(self):
        c = run_gams("$setglobal off '*'\n%off%$include missing.gms\n%off%\nscalar a /1/;\n%off% a = 2;\n a = a %off% 3;\n"
                     "$setglobal on\n%on%a = a + 1;")
        self.assertEqual(c.params["a"].get(()), 4)
        c = run_gams("$setglobal off '*'\n$oninline\nscalar a /1/;\n%off% /*\na=7;\n%off% */")
        self.assertEqual(c.params["a"].get(()), 7)

    def test_display_without_commas(self):
        c = run_gams("scalars a /1/, b /2/, c /3/; display a b, c\na; display a b\n=1; a = 5;")
        self.assertEqual([d.label for d in c.displays], ["a", "b", "c", "a", "a"])
        self.assertEqual((c.params["a"].get(()), c.params["b"].get(())), (5, 1))
        self.assertEqual(len(run_gams("scalar a /1/; file f / '' /; put f; display a putclear; if(a, display a else display a);").displays), 2)

    def test_prices_after_a_search_that_used_up_iterlim(self):
        from opengams.solvers.external import HiGHSSolver
        if not HiGHSSolver().is_available():
            self.skipTest("requires HiGHS")
        c = run_gams("""option iterlim=1; set i /1*9/; binary variable b(i); variable z; equations cap, gain;
            cap.. sum(i,ord(i)*b(i)) =l= 20; gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
            model m /all/; solve m using mip maximizing z;""", solver="highs")
        self.assertAlmostEqual(c.eqs["gain"].marginal[()], 1)

    def test_ifthen_with_a_variable_names_the_way_out(self):
        with self.assertRaisesRegex(Exception, "min, max or abs"):  # the Rust engine solves it as a DNLP
            run_gams("variables x,z; equation f; f.. z =e= ifthen(x > 0, x, -x); model p /all/; "
                     f"solve p using {'nlp' if _backend.select()[1] else 'dnlp'} minimizing z;")
