import unittest

from opengams import run_gams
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
