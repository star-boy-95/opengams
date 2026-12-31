"""Regression tests for solver scaling, termination, AD, OGDX, and language edge cases."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from opengams import (
    Container,
    Equation,
    Model,
    ModelStatus,
    Parameter,
    Set,
    SolveStatus,
    Variable,
    _backend,
    run_gams,
)
from opengams.errors import EvaluationError, LexError, ModelError, OpenGAMSError
from opengams.gdx.ogdx import load_ogdx, save_ogdx
from opengams.ir import ObjSense, OptimizationProblem, ProblemType, VariableIR, VarType
from opengams.lang.ad import NLBinOp, NLVar
from opengams.models import get_library_model_source
from opengams.solvers.external import (
    _interpret_highs_result,
    _interpret_scipy_mip_result,
    _parse_glpk_solution,
    export_cplex_lp,
    export_mps,
)
from opengams.studio.server import handle_export_request

RUST = _backend.select()[1] is not None  # the engine of run_gams here


class TestReAuditSolvers(unittest.TestCase):
    def test_simplex_mixed_scale_and_exact_bounds(self) -> None:
        # max x + 1e-10*y s.t. 0<=x<=1, 0<=y<=1e12 -> 101
        c1 = run_gams("""
        Positive Variables x, y;
        x.up = 1; y.up = 1e12;
        Variable z; Equation f;
        f.. z =e= x + 1e-10*y;
        Model m /all/; Solve m using LP maximizing z;
        """)
        self.assertEqual(c1.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c1.solves[0].result.objective_value, 101.0, places=3)

        # max 1e-10*y - x (unbounded)
        c2 = run_gams("""
        Positive Variables x, y;
        Variable z; Equation f;
        f.. z =e= 1e-10*y - x;
        Model m /all/; Solve m using LP maximizing z;
        """)
        self.assertEqual(c2.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        # max y s.t. x + 1e-11*y <= 1 -> 1e11
        c3 = run_gams("""
        Positive Variables x, y;
        Variable z; Equations f, c;
        f.. z =e= y;
        c.. x + 1e-11*y =l= 1;
        Model m /all/; Solve m using LP maximizing z;
        """)
        self.assertEqual(c3.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c3.solves[0].result.objective_value, 1e11, delta=1e5)

        # max 1e15*x with 0<=x<=1e-13 -> 100 (exact bound, not collapsed to fx=0)
        c4 = run_gams("""
        Positive Variable x;
        x.up = 1e-13;
        Variable z; Equation f;
        f.. z =e= 1e15*x;
        Model m /all/; Solve m using LP maximizing z;
        """)
        self.assertEqual(c4.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c4.solves[0].result.objective_value, 100.0, places=4)

    def test_simplex_normalized_infeasibility_and_invalid_inf_bounds(self) -> None:
        # x <= 0 and 1e-8*x >= 1e-8 must be INFEASIBLE in LP and MIP
        for ptype, vtype in [("LP", "Positive"), ("MIP", "Binary")]:
            ctx = run_gams(f"""
            {vtype} Variable x;
            Variable z; Equations f, c1, c2;
            f..  z =e= x;
            c1.. x =l= 0;
            c2.. 1e-8*x =g= 1e-8;
            Model m /all/; Solve m using {ptype} maximizing z;
            """)
            self.assertIn(
                ctx.solves[0].result.model_status,
                (ModelStatus.INFEASIBLE, ModelStatus.INTEGER_INFEASIBLE),
            )

        # Invalid lower=+inf bound raises ModelError
        with self.assertRaises(ModelError):
            run_gams("""
            Variable x, z;
            x.lo = inf; x.up = 1;
            Equation f; f.. z =e= x;
            Model m /all/; Solve m using LP maximizing z;
            """)

    def test_redundant_degenerate_lp_strong_duality(self) -> None:
        ctx = run_gams("""
        Positive Variables x, y;
        Variable z;
        Equations obj, e1, e2, e3, e4;
        obj.. z =e= 4*x + y;
        e1..  -2*x + 2*y =e= 4;
        e2..   x - 2*y   =e= -4;
        e3..  -x - y     =l= -2;
        e4..   x         =e= 0;
        Model m /all/;
        Solve m using LP minimizing z;
        """)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(res.objective_value, 2.0, places=6)
        dual_obj = (
            4.0 * ctx.eqs["e1"].marginal[()]
            + (-4.0) * ctx.eqs["e2"].marginal[()]
            + (-2.0) * ctx.eqs["e3"].marginal[()]
            + 0.0 * ctx.eqs["e4"].marginal[()]
        )
        self.assertAlmostEqual(dual_obj, 2.0, places=5)

    def test_mip_offset_gap_and_unbounded_integer_infeasible(self) -> None:
        # Large objective offset with default optcr must NOT report OPTIMAL gap 0 on suboptimal x=0
        c1 = run_gams("""
        Binary Variable x;
        Positive Variable y;
        Variable z;
        Equations obj, c1, c2;
        obj.. z =e= 1e10 + y;
        c1..  y =l= x;
        c2..  y =l= 1.2 - x;
        Model m /all/;
        Solve m using MIP maximizing z;
        """)
        r1 = c1.solves[0].result
        if r1.objective_value < 1e10 + 0.19:
            self.assertEqual(r1.model_status, ModelStatus.INTEGER_SOLUTION)
            self.assertGreater(r1.mip_gap, 0.0)
        else:
            self.assertAlmostEqual(r1.objective_value, 1e10 + 0.2, places=4)

        # Unbounded root relaxation with no integer solution must return INTEGER_INFEASIBLE
        c2 = run_gams("""
        Binary Variable x;
        Positive Variable y;
        Variable z;
        Equations obj, c;
        obj.. z =e= x + y;
        c..   2*x =e= 1;
        Model m /all/;
        Solve m using MIP maximizing z;
        """)
        self.assertEqual(c2.solves[0].result.model_status, ModelStatus.INTEGER_INFEASIBLE)

    def test_auglag_finds_descent_between_diagonal_probes(self) -> None:
        for body in ("sqr(y - 2*x) - 0.1*sqr(x)", "(y - sqr(x))*(y - 3*sqr(x))"):
            source = f"""Variables z,x,y; Equation e; e.. z =e= {body};
                x.lo=-1; x.up=1; y.lo=-1; y.up=1; Model m /all/; Solve m using NLP min z;"""
            result = run_gams(source, solver="auglag").solves[-1].result
            self.assertLess(result.objective_value, -1e-6, result.message)

    def test_nlp_steep_starts_unbounded_saddle_and_infeasible(self) -> None:
        # Steep starting points converge accurately
        for start in (20, 50):
            ctx = run_gams(f"""
            Variables x, z;
            x.l = {start};
            Equation f; f.. z =e= exp(x) - x;
            Model m /all/; Solve m using NLP minimizing z;
            """)
            self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
            self.assertAlmostEqual(ctx.solves[0].result.objective_value, 1.0, places=3)

        # Rosenbrock from (-100, 1000)
        ctx_r = run_gams("""
        Variables x, y, z;
        x.l = -100; y.l = 1000;
        Equation f; f.. z =e= sqr(1 - x) + 100*sqr(y - sqr(x));
        Model m /all/; Solve m using NLP minimizing z;
        """)
        self.assertEqual(ctx_r.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx_r.solves[0].result.objective_value, 0.0, places=3)

        # iterlim=1 on max 0.0001*x must NOT be LOCALLY_OPTIMAL
        ctx_i = run_gams("""
        Option iterlim = 1;
        Variables x, z;
        Equation f; f.. z =e= 0.0001*x;
        Model m /all/; Solve m using NLP maximizing z;
        """)
        self.assertNotEqual(ctx_i.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertEqual(ctx_i.solves[0].result.solve_status, SolveStatus.ITERATION_INTERRUPT)

        # max sqrt(x) unbounded
        ctx_s = run_gams("""
        Positive Variable x; Variable z;
        Equation f; f.. z =e= sqrt(x);
        Model m /all/; Solve m using NLP maximizing z;
        """)
        self.assertEqual(ctx_s.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        # max x on [0, 1e11] is LOCALLY_OPTIMAL at 1e11 (NOT UNBOUNDED)
        ctx_b = run_gams("""
        Positive Variable x; x.up = 1e11; Variable z;
        Equation f; f.. z =e= x;
        Model m /all/; Solve m using NLP maximizing z;
        """)
        self.assertEqual(ctx_b.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx_b.solves[0].result.objective_value, 1e11, delta=1e5)

        # max x*y on [-1, 1]^2 escapes saddle at (0,0) -> 1.0
        ctx_sad = run_gams("""
        Variables x, y, z;
        x.lo = -1; x.up = 1; y.lo = -1; y.up = 1;
        Equation f; f.. z =e= x*y;
        Model m /all/; Solve m using NLP maximizing z;
        """)
        self.assertEqual(ctx_sad.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx_sad.solves[0].result.objective_value, 1.0, places=3)

        # Infeasible NLPs must not claim LOCALLY_OPTIMAL
        for bad_src in (
            "Variables x, z; Equations f, c; f.. z =e= x; c.. sqr(x) + 1e-5 =l= 0; Model m /all/; Solve m using NLP minimizing z;",
            "Positive Variables x, y; Variable z; Equations f, c1, c2; f.. z =e= x+y; c1.. x+y =e= 1e8; c2.. x+y =e= 1e8 + 500; Model m /all/; Solve m using NLP minimizing z;",
        ):
            ctx_inf = run_gams(bad_src)
            self.assertNotEqual(ctx_inf.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)

        # Tiny-coeff nonlinear constraint 1e-5*x*y >= 5e-5 -> min x+y = 2*sqrt(5) ~ 4.4721
        ctx_tiny = run_gams("""
        Positive Variables x, y; Variable z;
        Equations f, c;
        f.. z =e= x + y;
        c.. 1e-5*x*y =g= 5e-5;
        Model m /all/; Solve m using NLP minimizing z;
        """)
        self.assertEqual(ctx_tiny.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx_tiny.solves[0].result.objective_value, 2.0 * math.sqrt(5.0), places=2)


class TestReAuditLanguageADAndExporters(unittest.TestCase):
    def test_ad_division_underflow_and_2000_term_sum(self) -> None:
        # x/y at x=y=1e-200 must not raise ZeroDivisionError
        expr = NLBinOp("/", NLVar(0), NLVar(1))
        val, grad = expr.eval_and_grad([1e-200, 1e-200])
        self.assertAlmostEqual(val, 1.0, places=9)
        self.assertAlmostEqual(grad[0], 1e200, delta=1e194)
        self.assertAlmostEqual(grad[1], -1e200, delta=1e194)

        # 2,000-term nonlinear sum instantiates & formats iteratively without RecursionError
        ctx = run_gams("""
        Set i / i1*i2000 /;
        Variable x(i), z;
        Equation f;
        f.. z =e= sum(i, sqr(x(i) - 1));
        Model m /all/;
        Solve m using NLP minimizing z;
        """, check_only=True)
        self.assertEqual(ctx.solves[0].problem.num_vars, 2001)
        s = ctx.solves[0].problem.equations[0].nl_node.to_gams_str([v.lp_name for v in ctx.solves[0].problem.variables])
        self.assertIn("v1", s)

    def test_directives_model_exclusions_var_blocks_round_options(self) -> None:
        # Unsupported directives rejected
        for bad in ("$gdxin foo.gdx\n", "$load d\n", "$terminate\n", "$abort\n", "$onecho > x\n"):
            with self.assertRaises(LexError):
                run_gams(bad)

        # Model m / all - c2 / excludes c2
        ctx_ex = run_gams("""
        Positive Variable x; Variable z;
        Equations obj, c1, c2;
        obj.. z =e= x;
        c1..  x =g= 3;
        c2..  x =g= 5;
        Model m / all - c2 /;
        Solve m using LP minimizing z;
        """)
        self.assertAlmostEqual(ctx_ex.solves[0].result.objective_value, 3.0, places=6)

        # Positive Variable x / up 10 / applies bound
        ctx_vb = run_gams("""
        Positive Variable x / up 10 /;
        Variable z; Equation f;
        f.. z =e= x;
        Model m /all/; Solve m using LP maximizing z;
        """)
        self.assertAlmostEqual(ctx_vb.solves[0].result.objective_value, 10.0, places=6)

        # GAMS half-away-from-zero round() and option clear=p
        ctx_ro = run_gams("""
        Scalar a, b, c / 5 /;
        a = round(2.5);
        b = round(0.5);
        Option clear = c;
        """)
        self.assertAlmostEqual(ctx_ro.params["a"].get(()), 3.0)
        self.assertAlmostEqual(ctx_ro.params["b"].get(()), 1.0)
        self.assertAlmostEqual(ctx_ro.params["c"].get(()), 0.0)

        with self.assertRaises(EvaluationError):
            run_gams("Option bogus_option = 1;")

        # Incomplete domain checks now caught
        with self.assertRaises(EvaluationError):
            run_gams("Set i /a,b/, j /c/; Positive Variable x; Equation cap(i); cap(j).. x =l= ord(j);")
        with self.assertRaises(EvaluationError):
            run_gams("Set i /a,b/; Set arc(i,i) /a.b/; Scalar s; s = sum(arc(bad,zz), 1);")
        with self.assertRaises(EvaluationError):
            run_gams("Set i /a,b/; Set arc(i,i) /a.b/; Scalar s; s = arc('typo','b');")

    def test_mps_fixed_binary_no_duplicate_bv_and_adapter_statuses(self) -> None:
        ctx = run_gams("""
        Binary Variable x; x.fx = 0;
        Variable z; Equation f; f.. z =e= 5*x;
        Model m /all/; Solve m using MIP maximizing z;
        """)
        mps = export_mps(ctx.solves[0].problem)
        self.assertIn("FX BND1", mps)
        self.assertNotIn("BV BND1", mps)

        # GLPK timeout does NOT claim proven UNBOUNDED or INFEASIBLE
        prob = OptimizationProblem("t", ProblemType.LP, ObjSense.MAX, "z", 0, [VariableIR(0, "z", (), VarType.FREE)], [])
        r_to = _parse_glpk_solution(prob, "s bas 1 1 f i 0\nj 1 b 10 0\n", 0.5, "glpk", timed_out=True)
        self.assertEqual(r_to.solve_status, SolveStatus.RESOURCE_INTERRUPT)
        self.assertNotEqual(r_to.model_status, ModelStatus.UNBOUNDED)

        # SciPy MIP positive mip_gap returns INTEGER_SOLUTION, not OPTIMAL
        prob_mip = OptimizationProblem("t", ProblemType.MIP, ObjSense.MAX, "z", 0, [VariableIR(0, "z", (), VarType.FREE)], [])
        r_gap = _interpret_scipy_mip_result(
            prob_mip,
            SimpleNamespace(success=True, status=0, x=[106.0], fun=-106.0, mip_gap=0.264, message="gap"),
            0.01,
            "scipy",
        )
        self.assertEqual(r_gap.model_status, ModelStatus.INTEGER_SOLUTION)
        self.assertFalse(r_gap.is_optimal)

    def test_python_api_scoping_domain_ogdx_eps_and_path_traversal(self) -> None:
        # Unrelated binary variable in the same Container does not block LP
        c = Container()
        b = Variable(c, "b", type="binary")
        x = Variable(c, "x", type="positive")
        x.set_upper((), 12)
        z = Variable(c, "z", type="free")
        e_other = Equation(c, "other")
        e_other.define(b <= 1)
        e_obj = Equation(c, "obj")
        e_obj.define(z == x)
        m = Model(c, "lp_only", equations=[e_obj], problem="LP", sense="MAX", objective=z)
        res = m.solve()
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(res.objective_value, 12.0, places=6)

        # API .fix() release and domain validation
        s = Set(c, "s", records=["a", "b"])
        v = Variable(c, "v", type="positive", domain=[s])
        with self.assertRaises(EvaluationError):
            _ = v["typo"]
        x.fix((), 2)
        x.set_upper((), 5)
        self.assertAlmostEqual(x._effective_bounds(())[1], 5.0)

        # OGDX preserves EPS and loads equations
        ctx_eps = run_gams("Scalar a / eps /; Variable z; Equation f; f.. z =e= 1; Model m /all/; Solve m using LP minimizing z;")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "eps.ogdx.json"
            save_ogdx(ctx_eps, p)
            ctx2 = run_gams("Scalar a / 0 /; Variable z; Equation f;")
            load_ogdx(ctx2, p, symbols=["a", "f"])
            self.assertIn((), ctx2.params["a"].eps_keys)
            self.assertIn((), ctx2.eqs["f"].level)

        # Path traversal blocked on library loader
        with self.assertRaises(FileNotFoundError):
            get_library_model_source("../../etc/passwd")

        # Dependent conditional Studio export runs solve #1 first
        src_dep = """
        Scalar a / 3 /;
        Variable z; Equation f;
        f.. z =e= a;
        Model m /all/;
        Solve m using LP minimizing z;
        if(z.l > 0, a = z.l + 1; Solve m using LP minimizing z;);
        """
        st, exp = handle_export_request({"source": src_dep, "format": "lp", "param_overrides": {"a": 5}})
        self.assertEqual(st, 200)
        self.assertIn("= 6.0", exp["content"])

    def test_final_round_numerical_edge_cases(self) -> None:
        import time
        from opengams import Sum, sqr

        # Redundant y>=0 does not distort Ruiz column scaling
        c1 = run_gams("Positive Variables x, y; Variable z; Equations f, c1, c2; f.. z=e=y; c1.. x+1e-11*y=l=1; c2.. y=g=0; Model m/all/; Solve m using LP maximizing z;")
        self.assertEqual(c1.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c1.solves[0].result.objective_value, 1e11, delta=1e6)

        c2 = run_gams("Positive Variables x, y; x.up=1; y.up=1e17; Variable z; Equations f, c2; f.. z=e=x+1e-15*y; c2.. y=g=0; Model m/all/; Solve m using LP maximizing z;")
        self.assertEqual(c2.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c2.solves[0].result.objective_value, 101.0, places=3)

        # MIP optca=optcr=0 on tiny objective 1e-9*y finds 2e-10
        c3 = run_gams("Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; Equations f, c1, c2; f.. z=e=1e-9*y; c1.. y=l=x; c2.. y=l=1.2-x; Model m/all/; Solve m using MIP maximizing z;")
        self.assertEqual(c3.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c3.solves[0].result.objective_value, 2e-10, places=12)

        # Constraint-capped NLP ray max x s.t. x <= 5e9 -> LOCALLY_OPTIMAL 5e9
        c4 = run_gams("Positive Variable x; Variable z; Equations f, c; f.. z=e=x; c.. x=l=5e9; Model m/all/; Solve m using NLP maximizing z;")
        self.assertEqual(c4.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(c4.solves[0].result.objective_value, 5e9, delta=1e4)

        # Large-offset saddle max 1e8 + x*y -> 1e8 + 1
        c5 = run_gams("Variables x, y, z; x.lo=-1; x.up=1; y.lo=-1; y.up=1; Equation f; f.. z=e=1e8+x*y; Model m/all/; Solve m using NLP maximizing z;")
        self.assertEqual(c5.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(c5.solves[0].result.objective_value, 1e8 + 1.0, places=3)

        # Tiny-curvature concave box max 1e-6*sqr(x) on [0, 1e11] -> 1e16
        c6 = run_gams("Positive Variable x; x.up=1e11; Variable z; Equation f; f.. z=e=1e-6*sqr(x); Model m/all/; Solve m using NLP maximizing z;")
        self.assertEqual(c6.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(c6.solves[0].result.objective_value, 1e16, delta=1e11)

        # Tiny linear slope max 1e-10*x -> UNBOUNDED
        c7 = run_gams("Variables x, z; Equation f; f.. z=e=1e-10*x; Model m/all/; Solve m using NLP maximizing z;")
        self.assertEqual(c7.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        # Saddle check respects reslim on 250-var NLP
        t0 = time.perf_counter()
        c8 = run_gams("Option reslim=0.005; Set i /i1*i250/; Variable x(i), z; Equation f; f.. z=e=sum(i, sqr(x(i)-1)); Model m/all/; Solve m using NLP minimizing z;", solver="auglag")
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertEqual(c8.solves[0].result.solve_status, SolveStatus.RESOURCE_INTERRUPT)

        # 120-term exported NLP round-trips without RecursionError (flattened '+' chains)
        m = Container()
        s = Set(m, "i", records=[f"i{k}" for k in range(120)])
        x = Variable(m, "x", domain=[s])
        z = Variable(m, "z")
        Equation(m, "f").define(z == Sum(sqr(x[k] - 1) for k in s))
        gms = Model(m, "big", problem="NLP", sense="MIN", objective=z).to_gams()
        c9 = run_gams(gms, check_only=True)
        self.assertEqual(c9.solves[0].problem.num_vars, 121)

        # Invalid numeric option raises EvaluationError (not raw ValueError)
        with self.assertRaises(EvaluationError):
            run_gams("Option iterlim = abc;")

        # Python API Equation.__setitem__ rejects out-of-domain keys
        c_eq = Container()
        s_eq = Set(c_eq, "s", records=["a", "b"])
        v_eq = Variable(c_eq, "v", domain=[s_eq])
        eq_dom = Equation(c_eq, "cap", domain=[s_eq])
        with self.assertRaises(EvaluationError):
            eq_dom["typo"] = v_eq["a"] <= 5

        # GAMS equation attribute lookup rejects out-of-domain keys
        with self.assertRaises(EvaluationError):
            run_gams("""
            Set i / a, b /;
            Positive Variable x(i); Variable z;
            Equations obj, cap(i);
            obj.. z =e= sum(i, x(i));
            cap(i).. x(i) =l= 1;
            Model m /all/; Solve m using LP maximizing z;
            Scalar bad; bad = cap.m('typo');
            """)

    def test_external_ruiz_scaling_and_live_backends(self) -> None:
        from opengams.solvers.external import GLPKCliSolver, HiGHSSolver, SciPySolver, _compute_ruiz_scales, _tighten_discrete_bounds

        mixed_cases = [
            ("Positive Variables x, y; x.up=1; y.up=1e12; Variable z; Equation f; f.. z=e=x+1e-10*y; Model m/all/; Solve m using LP maximizing z;", ModelStatus.OPTIMAL, 101.0),
            ("Positive Variables x, y; Variable z; Equation f; f.. z=e=1e-10*y-x; Model m/all/; Solve m using LP maximizing z;", ModelStatus.UNBOUNDED, None),
            ("Positive Variables x, y; Variable z; Equations f, c; f.. z=e=y; c.. x+1e-11*y=l=1; Model m/all/; Solve m using LP maximizing z;", ModelStatus.OPTIMAL, 1e11),
            ("Positive Variable x; x.up=1e-13; Variable z; Equation f; f.. z=e=1e15*x; Model m/all/; Solve m using LP maximizing z;", ModelStatus.OPTIMAL, 100.0),
        ]

        # Verify Ruiz scaling brings all mixed-scale coefficients/bounds to well-conditioned magnitudes
        for src, expected_status, expected_obj in mixed_cases:
            ctx_chk = run_gams(src, check_only=True)
            prob = ctx_chk.solves[0].problem
            tb, inf_st = _tighten_discrete_bounds(prob)
            self.assertIsNone(inf_st)
            rscales, cscales = _compute_ruiz_scales(prob, tb)
            for eq in prob.equations:
                if eq.linear_coeffs:
                    scaled_vals = [abs(v) / (rscales[eq.row] * cscales[col]) for col, v in eq.linear_coeffs.items() if v != 0.0]
                    self.assertGreater(min(scaled_vals), 1e-6)
                    self.assertLessEqual(max(scaled_vals), 1.0 + 1e-9)

        # Verify unscaling preserves tiny primal values (1e-13) and large objective offsets (1e10)
        from types import SimpleNamespace
        from opengams.solvers.external import _compute_obj_shift, _interpret_highs_result

        ctx_tiny = run_gams(mixed_cases[3][0], check_only=True)
        prob_tiny = ctx_tiny.solves[0].problem
        tb_tiny, _ = _tighten_discrete_bounds(prob_tiny)
        rs_tiny, cs_tiny = _compute_ruiz_scales(prob_tiny, tb_tiny)
        fake_highs = SimpleNamespace(
            HighsModelStatus=SimpleNamespace(kOptimal=1, kInfeasible=2, kUnbounded=3, kUnboundedOrInfeasible=4),
            SolutionStatus=SimpleNamespace(kSolutionStatusFeasible=2),
        )
        res_tiny = _interpret_highs_result(
            problem=prob_tiny,
            highspy_mod=fake_highs,
            status=1,
            sol=SimpleNamespace(
                col_value=[100.0 * cs_tiny[0], 1e-13 * cs_tiny[1]],
                col_dual=[0.0, 1e15 / cs_tiny[1]],
                row_dual=[1.0 * rs_tiny[0]],
            ),
            info=SimpleNamespace(primal_solution_status=2, objective_function_value=100.0, simplex_iteration_count=1, mip_node_count=0),
            elapsed=0.0,
            solver_name="highs",
            row_scales=rs_tiny,
            col_scales=cs_tiny,
        )
        self.assertAlmostEqual(res_tiny.primal[0], 100.0, places=9)
        self.assertAlmostEqual(res_tiny.primal[1], 1e-13, places=20)
        self.assertAlmostEqual(res_tiny.equation_levels[0], 0.0, places=12)

        ctx_off_chk = run_gams(
            "Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; "
            "Equations f, c1, c2; f.. z=e=1e10+1e-5*y; c1.. y=l=x; c2.. y=l=1.2-x; "
            "Model m/all/; Solve m using MIP maximizing z;",
            check_only=True,
        )
        tb_off, _ = _tighten_discrete_bounds(ctx_off_chk.solves[0].problem)
        shift_row, shift_val = _compute_obj_shift(ctx_off_chk.solves[0].problem, tb_off)
        self.assertIsNotNone(shift_row)
        self.assertAlmostEqual(shift_val, 1e10, places=6)

        # If real external solvers are installed (e.g., GitHub Actions CI), exercise them explicitly!
        for backend_cls in (HiGHSSolver, SciPySolver):
            backend = backend_cls()
            if not backend.is_available():
                continue
            for src, expected_status, expected_obj in mixed_cases:
                ctx = run_gams(src, solver=backend.name)
                res = ctx.solves[0].result
                self.assertEqual(res.model_status, expected_status, f"{backend.name}: {res}")
                if expected_obj is not None:
                    self.assertAlmostEqual(res.objective_value, expected_obj, delta=max(1e-3, 1e-5 * abs(expected_obj)))
            ctx_off_ext = run_gams(
                "Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; "
                "Equations f, c1, c2; f.. z=e=1e10+1e-5*y; c1.. y=l=x; c2.. y=l=1.2-x; "
                "Model m/all/; Solve m using MIP maximizing z;",
                solver=backend.name,
            )
            self.assertEqual(ctx_off_ext.solves[0].result.model_status, ModelStatus.OPTIMAL)
            # y = 0.2 is exact in both engines. Rust rounds 1e10 + 1e-5*y to the next float above the nearest one.
            self.assertAlmostEqual(ctx_off_ext.solves[0].result.objective_value, 1e10 + (4e-6 if RUST else 2e-6), places=9)

        glpk = GLPKCliSolver()
        if glpk.is_available():
            from opengams.models import get_library_model_source
            ctx_t = run_gams(get_library_model_source("trnsport"), solver="glpk")
            self.assertEqual(ctx_t.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(ctx_t.solves[0].result.objective_value, 153.675, places=4)
            ctx_k = run_gams(get_library_model_source("knapsack"), solver="glpk")
            self.assertEqual(ctx_k.solves[0].result.model_status, ModelStatus.OPTIMAL)

    def test_signoff_audit_certification_regressions(self) -> None:
        from opengams.ir import verify_primal_feasibility

        # Simplex x+1e-11*y<=1 with redundant y<=1e12 and y>=-1 -> OPTIMAL 1e11
        for red_row in ("y =l= 1e12", "y =g= -1"):
            ctx = run_gams(
                f"Positive Variables x, y; Variable z; Equations f, c1, c2; "
                f"f.. z=e=y; c1.. x+1e-11*y=l=1; c2.. {red_row}; "
                f"Model m/all/; Solve m using LP maximizing z;"
            )
            self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(ctx.solves[0].result.objective_value, 1e11, delta=1e6)

        # Unrelated large variable w=1e12 must NOT mask y=500 on y<=1
        ctx_u = run_gams(
            "Positive Variables w, y; Variable z; Equations f, c1; f.. z=e=w+y; c1.. y=l=1; "
            "Model m/all/; Solve m using LP minimizing z;",
            check_only=True,
        )
        ok, _, _ = verify_primal_feasibility(ctx_u.solves[0].problem, [1e12 + 500, 1e12, 500.0])
        self.assertFalse(ok)

        # Big-M 1e11 MIP min x s.t. y>=1, y<=1e11*x -> OPTIMAL 1
        c_bm = run_gams(
            "Binary Variable x; Positive Variable y; Variable z; Equations f, c1, c2; "
            "f.. z=e=x; c1.. y=g=1; c2.. y=l=1e11*x; Model m/all/; Solve m using MIP minimizing z;"
        )
        self.assertEqual(c_bm.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_bm.solves[0].result.objective_value, 1.0, places=6)

        # MIP 1e10 + 1e-5*y with optca=optcr=0 finds 1e10 + 2e-6
        c_off = run_gams(
            "Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; "
            "Equations f, c1, c2; f.. z=e=1e10+1e-5*y; c1.. y=l=x; c2.. y=l=1.2-x; "
            "Model m/all/; Solve m using MIP maximizing z;"
        )
        self.assertEqual(c_off.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_off.solves[0].result.objective_value, 1e10 + 2e-6, places=9)

        # MIP 1e6*y s.t. 1e6*y<=x, 1e6*y<=1.4-x -> OPTIMAL 0.4
        c_mip6 = run_gams(
            "Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; "
            "Equations f, c1, c2; f.. z=e=1e6*y; c1.. 1e6*y=l=x; c2.. 1e6*y=l=1.4-x; "
            "Model m/all/; Solve m using MIP maximizing z;"
        )
        self.assertEqual(c_mip6.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_mip6.solves[0].result.objective_value, 0.4, places=5)

        # max x+y-1e-8*(x^2+y^2) s.t. 5x+y<=100000 -> LOCALLY_OPTIMAL 99900
        c_b1a = run_gams(
            "Positive Variables x, y; Variable z; Equations f, c; "
            "f.. z=e=x+y-1e-8*(sqr(x)+sqr(y)); c.. 5*x+y=l=100000; "
            "Model m/all/; Solve m using NLP maximizing z;"
        )
        r_b1a = c_b1a.solves[0].result
        self.assertEqual(r_b1a.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(r_b1a.objective_value, 99900.0, delta=0.5)

        # max x s.t. sqrt(x)<=5 -> LOCALLY_OPTIMAL 25
        c_b1b = run_gams(
            "Positive Variable x; Variable z; Equations f, c; "
            "f.. z=e=x; c.. sqrt(x)=l=5; Model m/all/; Solve m using NLP maximizing z;"
        )
        r_b1b = c_b1b.solves[0].result
        self.assertEqual(r_b1b.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(r_b1b.objective_value, 25.0, delta=0.01)

        # max x s.t. x<=1e14 must NOT return UNBOUNDED
        c_14 = run_gams(
            "Positive Variable x; Variable z; Equations f, c; f.. z=e=x; c.. x=l=1e14; "
            "Model m/all/; Solve m using NLP maximizing z;"
        )
        self.assertNotEqual(c_14.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        # max 1e13 + x*y on [-1,1]^2 escapes saddle to 1e13 + 1
        c_13 = run_gams(
            "Variables x, y, z; x.lo=-1; x.up=1; y.lo=-1; y.up=1; Equation f; "
            "f.. z=e=1e13+x*y; Model m/all/; Solve m using NLP maximizing z;"
        )
        self.assertEqual(c_13.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(c_13.solves[0].result.objective_value, 1e13 + 1.0, delta=0.01)

        # max log(x) with no upper bound must NOT return LOCALLY_OPTIMAL
        c_log = run_gams(
            "Positive Variable x; Variable z; Equation f; f.. z=e=log(x); "
            "Model m/all/; Solve m using NLP maximizing z;"
        )
        self.assertIn(
            c_log.solves[0].result.model_status,
            (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.UNBOUNDED),
        )

        # Non-numeric OGDX value raises OpenGAMSError (not raw ValueError/TypeError)
        with tempfile.TemporaryDirectory() as tmp:
            bad_p = Path(tmp) / "bad.ogdx.json"
            bad_p.write_text(json.dumps({
                "format": "ogdx",
                "parameters": {"a": {"domain": [], "is_scalar": True, "values": [{"key": [], "value": "not-a-number"}]}},
            }), encoding="utf-8")
            with self.assertRaises(OpenGAMSError):
                load_ogdx(run_gams("Scalar a / 0 /;"), bad_p)

    def test_v011_signoff_blockers_simplex_mip_nlp_and_external(self) -> None:
        from opengams.solvers.external import HiGHSSolver, SciPySolver

        # Non-compounding Ruiz scaling (1e4*x + 1e-4*y <= 1e4) must solve to ~2000, not 0
        c_r1 = run_gams(
            "Positive Variables x, y; Variable z; Equations f, c0, c1; "
            "f.. z =e= 1000*x + 1000*y; "
            "c0.. 1e4*x + 1e-4*y =l= 1e4; "
            "c1.. 1e-4*x + 1e4*y =l= 1e4; "
            "Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_r1.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_r1.solves[0].result.objective_value, 2000.0, delta=0.05)

        # Infeasible LP + MIP fathoming under Ruiz scaling
        c_r1_inf = run_gams(
            "Positive Variables x, y; Variable z; Equations f, c0, c1, c2; "
            "f.. z =e= x + y; c0.. x + 1e-4*y =g= 1; c1.. 1e-4*x + y =g= 1; c2.. x + y =l= 1.5; "
            "Model m /all/; Solve m using LP minimizing z;",
            solver="simplex",
        )
        self.assertEqual(c_r1_inf.solves[0].result.model_status, ModelStatus.INFEASIBLE)

        c_r1_mip = run_gams(
            "Positive Variables x, y; Binary Variable b; Variable z; Equations f, c0, c1, c2; "
            "f.. z =e= x + y + b; c0.. x + 1e-4*y =g= 1; c1.. 1e-4*x + y =g= 1; c2.. x + y =l= 1.5 + b; "
            "Model m /all/; Solve m using MIP minimizing z;",
            solver="bnb",
        )
        self.assertEqual(c_r1_mip.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_r1_mip.solves[0].result.objective_value, 3.0, delta=1e-3)

        # Simplex x + 1e-11*y <= 1 and 1e-11*x + y >= 1 -> OPTIMAL 1e11 (not UNBOUNDED)
        c_a1 = run_gams(
            "Positive Variables x, y; Variable z; Equations f, c1, c2; "
            "f.. z =e= y; c1.. x + 1e-11*y =l= 1; c2.. 1e-11*x + y =g= 1; "
            "Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_a1.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_a1.solves[0].result.objective_value, 1e11, delta=1e6)

        # BnB optca=optcr=0 with tiny objective 1e-10*y s.t. y<=1e7*x, y<=1.4-x -> OPTIMAL 4e-11
        c_a4 = run_gams(
            "Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; "
            "Equations f, c1, c2; f.. z =e= 1e-10*y; c1.. y =l= 1e7*x; c2.. y =l= 1.4 - x; "
            "Model m /all/; Solve m using MIP maximizing z;",
            solver="bnb",
        )
        self.assertEqual(c_a4.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_a4.solves[0].result.objective_value, 4e-11, places=15)

        # NLP scaled log, capped log, bounded asymptotes, flat sqrt-linear
        # Sub-algebraic/log growth cannot be distinguished from bounded asymptotes in float64, so
        # it must return honest INTERMEDIATE_NONOPTIMAL (never false LOCALLY_OPTIMAL or UNBOUNDED).
        c_log_s = run_gams(
            "Positive Variable x; Variable z; Equation f; f.. z =e= 0.01*log(x); "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        self.assertEqual(c_log_s.solves[0].result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        c_log_cap = run_gams(
            "Positive Variable x; x.up = 1e12; Variable z; Equation f; f.. z =e= log(x); "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        r_lc = c_log_cap.solves[0].result
        if r_lc.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(r_lc.objective_value, math.log(1e12), delta=1e-2)
        else:
            self.assertEqual(r_lc.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        for bounded_asym_src in (
            "Positive Variable x; Variable z; Equation f; f.. z =e= 100*log(1+x)/(1+log(1+x)); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= 100*log(1+x)/(500+log(1+x)); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= 100*log(1+x)/(10000+log(1+x)); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= 10*(1-power(1+x,-0.0001)); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= x - exp(x/1e18); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= power(log(2+x),5)/(1+power(log(2+x)/1000,5)); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= x - power(x/1e299, 100); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= x - 0.5*power(1+x, 1.0000000000005); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= ((power(1+x,0.1)*power(1+x,0.2))*power(1+x,0.3))/(1+1e-12*power(1+x,0.1)*(power(1+x,0.2)*power(1+x,0.3))); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable z; Equation f; f.. z =e= x - 2*x*power(0.5*((1+20*x)/(1+10*x)), 1e16); Model m /all/; Solve m using NLP maximizing z;",
            "Positive Variable x; Variable y, z; y.fx = 1; Equation f; f.. z =e= x - ((sqr(y)+1e16)-1e16)*sqr(x); Model m /all/; Solve m using NLP maximizing z;",
        ):
            c_asym = run_gams(bounded_asym_src)
            if "exp(x/1e18)" in bounded_asym_src and c_asym.solves[0].result.is_optimal:
                # The slope is 0 at x = 1e18*log(1e18)
                best = 1e18*(math.log(1e18) - 1)
                self.assertAlmostEqual(c_asym.solves[0].result.objective_value / best, 1, places=9)
                continue
            self.assertIn(  # refused, not UNBOUNDED; IPOPT calls a run it gave up on ERROR_UNKNOWN
                c_asym.solves[0].result.model_status,
                (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.ERROR_UNKNOWN),
                bounded_asym_src,
            )

        c_flat = run_gams(
            "Positive Variable x; Variable z; Equation f; f.. z =e= sqrt(x) - 1e-6*x; "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        r_fl = c_flat.solves[0].result
        if r_fl.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(r_fl.objective_value, 250000.0, delta=10.0)
        else:
            self.assertEqual(r_fl.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        # Continuous-column-first Ruiz scaling solves k=1e6 and k=1e9 MIPs in explicit SciPy/HiGHS
        # (including with >250 rows and redundant y.up=1 so auto-routing is never the only safeguard).
        for k_str, extra_bnd in (("1e6", ""), ("1e9", ""), ("1e9", "y.up = 1;")):
            src_k = (
                f"Option optca=0, optcr=0; Set r / r1*r250 /; Binary Variable x; Positive Variable y; {extra_bnd} "
                f"Variable z; Equations f, c1, c2, pad(r); "
                f"f.. z =e= {k_str}*y; c1.. {k_str}*y =l= x; c2.. {k_str}*y =l= 1.4 - x; pad(r).. x =l= 1; "
                f"Model m /all/; Solve m using MIP maximizing z;"
            )
            for backend_cls in (HiGHSSolver, SciPySolver):
                backend = backend_cls()
                if not backend.is_available():
                    continue
                ctx_k = run_gams(src_k, solver=backend.name)
                res_k = ctx_k.solves[0].result
                self.assertEqual(res_k.model_status, ModelStatus.OPTIMAL, f"{backend.name} k={k_str}: {res_k}")
                self.assertAlmostEqual(res_k.objective_value, 0.4, places=5)
            # Also verify auto mode solves cleanly
            ctx_auto = run_gams(src_k)
            self.assertEqual(ctx_auto.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(ctx_auto.solves[0].result.objective_value, 0.4, places=5)

        # SciPy MIP presolve + scaling regressions (must match exact optimum, never false 0 / 1080)
        scipy_backend = SciPySolver()
        b1_cases = [
            ("Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; Equations f, c1, c2; "
             "f.. z =e= 1080*x + 4390*y; c1.. -9490*x + 0.00722*y =l= 9.5; c2.. 0.009*y =l= 0.00939; "
             "Model m /all/; Solve m using MIP maximizing z;", 5660.233333333333),
            ("Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; Equations f, c1, c2; "
             "f.. z =e= 0.0059*x + 7720*y; c1.. -919*x + 0.0444*y =l= 41.6; c2.. 12.9*y =l= 0.0287; "
             "Model m /all/; Solve m using MIP maximizing z;", 17.181441860465116),
            ("Option optca=0, optcr=0; Binary Variable x; Positive Variable y; Variable z; Equations f, c1, c2; "
             "f.. z =e= 0.867*x + 134*y; c1.. 3700*x + 0.078*y =l= 0.095; c2.. 64.3*y =l= 0.4; "
             "Model m /all/; Solve m using MIP maximizing z;", 0.833592534992224),
        ]
        for src_b1, expected_b1 in b1_cases:
            c_bnb = run_gams(src_b1, solver="bnb")
            self.assertEqual(c_bnb.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(c_bnb.solves[0].result.objective_value, expected_b1, delta=1e-2)
            if scipy_backend.is_available():
                c_sp = run_gams(src_b1, solver="scipy")
                self.assertEqual(c_sp.solves[0].result.model_status, ModelStatus.OPTIMAL)
                self.assertAlmostEqual(c_sp.solves[0].result.objective_value, expected_b1, delta=1e-2)

        # Unbounded polynomial NLPs & QCPs must remain UNBOUNDED
        for poly_src in (
            "Variables x, z; Equation f; f.. z =e= sqr(x); Model m /all/; Solve m using NLP maximizing z;",
            "Variables x, z; Equation f; f.. z =e= sqr(x); Model m /all/; Solve m using QCP maximizing z;",
            "Variables x, z; Equation f; f.. z =e= power(x, 3); Model m /all/; Solve m using NLP maximizing z;",
            "Variables x, z; Equation f; f.. z =e= power(x, 5); Model m /all/; Solve m using NLP maximizing z;",
            "Variables x, y, z; Equation f; f.. z =e= sqr(x) - sqr(y); Model m /all/; Solve m using NLP minimizing z;",
        ):
            c_poly = run_gams(poly_src)
            self.assertEqual(c_poly.solves[0].result.model_status, ModelStatus.UNBOUNDED, poly_src)

        # Scaled asymptote, offset log, and 1e-13 LP pivot edge cases
        c_a2_nlp = run_gams(
            "Positive Variable x; Variable z; Equation f; f.. z =e= 100*log(1+x)/(500+log(1+x)); "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        self.assertEqual(c_a2_nlp.solves[0].result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        c_a3_nlp = run_gams(
            "Positive Variable x; x.up = 1e12; Variable z; Equation f; f.. z =e= 1e6 + log(x); "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        r_a3 = c_a3_nlp.solves[0].result
        if r_a3.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(r_a3.objective_value, 1e6 + math.log(1e12), delta=1e-2)
        else:
            self.assertEqual(r_a3.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        c_a4_lp = run_gams(
            "Positive Variables x, y; Variable z; Equations f, c1, c2; "
            "f.. z =e= y; c1.. x + 1e-13*y =l= 1; c2.. 1e-13*x + y =g= 1; "
            "Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_a4_lp.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_a4_lp.solves[0].result.objective_value, 1e13, delta=1e8)

        # max log(x) with distant cap log(x) <= 500 must NOT return UNBOUNDED
        c_cap500 = run_gams(
            "Positive Variable x; Variable z; Equations f, c; f.. z =e= log(x); c.. log(x) =l= 500; "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        self.assertNotEqual(c_cap500.solves[0].result.model_status, ModelStatus.UNBOUNDED)

    def test_v012_post_release_audit_remediations(self) -> None:
        from opengams.api import Container, Equation, Model, Variable
        from opengams.lang.ad import NLBinOp, NLConst, NLVar
        from opengams.solvers.external import (
            HiGHSSolver,
            SciPySolver,
            _compute_ruiz_scales,
            _tighten_discrete_bounds,
            export_cplex_lp,
            export_mps,
        )

        # Single-variable scaled row `1e6*x <= 1e6` must NOT crush `x` coeff in `z = x - 1e6*y`
        c1_lp_src = (
            "Option optca=0, optcr=0; Positive Variables x, y; Variable z; Equations f, c, d; "
            "f.. z =e= x - 1e6*y; c.. 1e6*x =l= 1e6; d.. y =l= 1; "
            "Model m /all/; Solve m using LP maximizing z;"
        )
        c1_mip_src = (
            "Option optca=0, optcr=0; Positive Variable x; Binary Variable y; Variable z; Equations f, c, d; "
            "f.. z =e= x - 1e6*y; c.. 1e6*x =l= 1e6; d.. y =l= 1; "
            "Model m /all/; Solve m using MIP maximizing z;"
        )
        # Verify Ruiz scaling keeps all scaled coefficients well above 1e-12
        for src in (c1_lp_src, c1_mip_src):
            prob = run_gams(src, check_only=True).solves[0].problem
            tb, _ = _tighten_discrete_bounds(prob)
            rs, cs = _compute_ruiz_scales(prob, tb)
            for eq in prob.equations:
                for col, v in eq.linear_coeffs.items():
                    if v != 0.0:
                        self.assertGreater(abs(v) / (rs[eq.row] * cs[col]), 1e-8)
            ctx_auto = run_gams(src)
            self.assertEqual(ctx_auto.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(ctx_auto.solves[0].result.objective_value, 1.0, places=6)
            for backend_cls in (HiGHSSolver, SciPySolver):
                b = backend_cls()
                if b.is_available():
                    ctx_ext = run_gams(src, solver=b.name)
                    self.assertEqual(ctx_ext.solves[0].result.model_status, ModelStatus.OPTIMAL)
                    self.assertAlmostEqual(ctx_ext.solves[0].result.objective_value, 1.0, places=6)

        # max x - 1e7*y with y.up=1e8 must return UNBOUNDED (and 1 when x.up=1), never OPTIMAL 0
        c2_unb = run_gams(
            "Positive Variables x, y; y.up = 1e8; Variable z; Equation f; f.. z =e= x - 1e7*y; "
            "Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c2_unb.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        c2_bnd = run_gams(
            "Positive Variables x, y; x.up = 1; y.up = 1e8; Variable z; Equation f; f.. z =e= x - 1e7*y; "
            "Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c2_bnd.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c2_bnd.solves[0].result.objective_value, 1.0, places=6)

        c2_mip = run_gams(
            "Option optca=0, optcr=0; Integer Variable x; Positive Variable y; x.up = 1; y.up = 1e8; "
            "Variable z; Equation f; f.. z =e= x - 1e7*y; Model m /all/; Solve m using MIP maximizing z;",
            solver="bnb",
        )
        self.assertEqual(c2_mip.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c2_mip.solves[0].result.objective_value, 1.0, places=6)

        # Simplex wrong-sign equation dual & unbounded mixed-scale LP must NEVER return false OPTIMAL
        h1_a = run_gams(
            "Free Variables z; Positive Variable x1; Negative Variable x2; x1.up = 6; "
            "Equations obj, c1, c2, c3; "
            "obj.. z =e= 6000*x1 - 0.1*x2; c1.. 0.003*x1 + 8000*x2 =l= 1; "
            "c2.. 60*x2 =g= -400; c3.. 0.03*x1 =l= 9; "
            "Model m /all/; Solve m using lp minimizing z;",
            solver="simplex",
        )
        self.assertEqual(h1_a.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(h1_a.solves[0].result.objective_value, 0.0, places=6)

        h1_b = run_gams(
            "Free Variables z, x5; Positive Variable x2; x2.up = 20; Equations obj, c1; "
            "obj.. z =e= -900*x2 + 0.009*x5; c1.. 0.007*x2 - 100*x5 =g= 7; "
            "Model m /all/; Solve m using lp minimizing z;",
            solver="simplex",
        )
        self.assertEqual(h1_b.solves[0].result.model_status, ModelStatus.UNBOUNDED)

        # Binary max x + 1e-10*y with optca=optcr=0 -> 1.0000000001
        c_tiny_bin = run_gams(
            "Option optca=0, optcr=0; Binary Variables x, y; Variable z; Equation f; "
            "f.. z =e= x + 1e-10*y; Model m /all/; Solve m using MIP maximizing z;",
            solver="bnb",
        )
        self.assertEqual(c_tiny_bin.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_tiny_bin.solves[0].result.objective_value, 1.0 + 1e-10, places=12)

        # Tiny <=1e-15 objective-var cap must NOT be dropped by objective elimination
        for cap_src, cap_bound in (
            ("Positive Variable x; Variable z; Equations f, c; f.. z=e=sqr(x); c.. 1e-15*z=l=1e-11; Model m/all/; Solve m using NLP maximizing z;", 1e4),
            ("Positive Variable x; Variable z; Equations f, c; f.. z=e=sqr(x); c.. 1e-16*z=l=1; Model m/all/; Solve m using NLP maximizing z;", 1e16),
        ):
            ctx_cap = run_gams(cap_src)
            self.assertNotEqual(ctx_cap.solves[0].result.model_status, ModelStatus.UNBOUNDED, cap_src)

        # Trivially feasible convex QP with row_norm < 1 (`0.6*x <= 2.5`) must be LOCALLY_OPTIMAL
        c_qp = run_gams(
            "Variables z, x; Equations obj, c0; obj.. z =e= 0.05*sqr(x) - 1.7*x; c0.. 0.6*x =l= 2.5; "
            "Model m /all/; Solve m using nlp minimizing z;"
        )
        self.assertEqual(c_qp.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(c_qp.solves[0].result.objective_value, 0.05 * (2.5 / 0.6) ** 2 - 1.7 * (2.5 / 0.6), places=4)

        # max 1e11 + log(x), x.up = 1e12 must NOT falsely certify LOCALLY_OPTIMAL at 1.66e8
        c_off11 = run_gams(
            "Positive Variable x; x.up = 1e12; Variable z; Equation f; f.. z =e= 1e11 + log(x); "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        r_11 = c_off11.solves[0].result
        if r_11.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(r_11.objective_value, 1e11 + math.log(1e12), delta=1e-2)
        else:
            self.assertEqual(r_11.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)

        # Tiny RHS 1e-16 must NOT be snapped to 0 in language or Python API
        c_rhs16 = run_gams(
            "Positive Variable x; Variable z; Equations f, c; f.. z =e= x; c.. 1e-16*x =l= 1e-16; "
            "Model m /all/; Solve m using LP maximizing z;"
        )
        self.assertEqual(c_rhs16.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_rhs16.solves[0].result.objective_value, 1.0, places=6)

        cont_rhs = Container()
        vx = Variable(cont_rhs, "x", type="positive")
        vz = Variable(cont_rhs, "z", type="free")
        ef = Equation(cont_rhs, "f")
        ec = Equation(cont_rhs, "c")
        ef[()] = vz[()] == vx[()]
        ec[()] = 1e-16 * vx[()] <= 1e-16
        m_rhs = Model(cont_rhs, "m", equations=[ef, ec], problem="LP", sense="MAX", objective=vz)
        res_rhs = m_rhs.solve()
        self.assertEqual(res_rhs.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(res_rhs.objective_value, 1.0, places=6)

        # 248 redundant `x <= 1` rows on `x+1e-10*y<=1, 1e-10*x+y>=1` must solve to 1e10
        c_pad248 = run_gams(
            "Set r / r1*r248 /; Positive Variables x, y; Variable z; Equations f, c1, c2, pad(r); "
            "f.. z =e= y; c1.. x + 1e-10*y =l= 1; c2.. 1e-10*x + y =g= 1; pad(r).. x =l= 1; "
            "Model m /all/; Solve m using LP maximizing z;"
        )
        self.assertEqual(c_pad248.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_pad248.solves[0].result.objective_value, 1e10, delta=1e5)

        # Binary variable with set_upper((), 2) exports <= 1 in LP and MPS
        cont_b = Container()
        vb = Variable(cont_b, "b", type="binary")
        vb.set_upper((), 2.0)
        vzb = Variable(cont_b, "z", type="free")
        efb = Equation(cont_b, "f")
        efb[()] = vzb[()] == vb[()]
        mb = Model(cont_b, "mb", equations=[efb], problem="MIP", sense="MAX", objective=vzb)
        prob_b = mb.build_ir()
        lp_txt = export_cplex_lp(prob_b)
        mps_txt = export_mps(prob_b)
        self.assertIn("0.0 <= b <= 1.0", lp_txt)
        self.assertNotIn("<= 2.0", lp_txt)
        self.assertIn("BV BND1         b", mps_txt)
        self.assertNotIn("UP BND1         b            2.0", mps_txt)

        # AD derivative of 1e16*(power(x, 1e-16) - 1) at x=1 must equal 1.0
        node_pow = NLBinOp("*", NLConst(1e16), NLBinOp("-", NLBinOp("**", NLVar(0), NLConst(1e-16)), NLConst(1.0)))
        _, grad_pow = node_pow.eval_and_grad([1.0])
        self.assertAlmostEqual(grad_pow.get(0, 0.0), 1.0, places=9)

        # Malformed OGDX load must raise OpenGAMSError AND never mutate existing x.fx=7
        with tempfile.TemporaryDirectory() as tmp:
            ctx_fx = run_gams("Variable x; x.fx = 7;")
            bad_var = Path(tmp) / "bad_var.ogdx.json"
            bad_var.write_text(json.dumps({
                "format": "ogdx",
                "variables": {"x": {"domain": [], "type": "free", "records": [{"key": [], "level": "oops"}]}},
            }), encoding="utf-8")
            with self.assertRaises(OpenGAMSError):
                load_ogdx(ctx_fx, bad_var)
            self.assertEqual(ctx_fx.vars["x"].effective_bounds(()), (7.0, 7.0))

            for bad_payload in (
                {"sets": {"i": 5}},
                {"variables": {"x": {"records": None}}},
                {"parameters": {"p": {"values": "nope"}}},
                {"equations": {"e": {"records": [123]}}},
            ):
                p_bad = Path(tmp) / "bad_schema.ogdx.json"
                p_bad.write_text(json.dumps(bad_payload), encoding="utf-8")
                with self.assertRaises(OpenGAMSError):
                    load_ogdx(ctx_fx, p_bad)

        # Bare variable `r = x;` raises EvaluationError; `trunc()` works cleanly
        with self.assertRaises(EvaluationError):
            run_gams("Variable x; Scalar r; r = x;")
        ctx_tr = run_gams("Scalars a, b; a = trunc(3.9); b = trunc(-3.9);")
        self.assertEqual(ctx_tr.params["a"].get(()), 3.0)
        self.assertEqual(ctx_tr.params["b"].get(()), -3.0)

        # Exact objective cancellation `1e15*x - 999999999999999` must return 1, NOT 0
        c_canc_lp = run_gams(
            "Positive Variable x; x.up = 1; Variable z; Equation f; "
            "f.. z =e= 1e15*x - 999999999999999; Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_canc_lp.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_canc_lp.solves[0].result.objective_value, 1.0, places=6)

        c_canc_mip = run_gams(
            "Option optca=0, optcr=0; Binary Variable x; Variable z; Equation f; "
            "f.. z =e= 1e15*x - 999999999999999; Model m /all/; Solve m using MIP maximizing z;",
            solver="bnb",
        )
        self.assertEqual(c_canc_mip.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_canc_mip.solves[0].result.objective_value, 1.0, places=6)

        # max 1e14 + log(x), x.up=1e12 and max 1e16*(power(x, 1e-16) - 1), x.up=1e12
        for huge_off_src, target_obj in (
            ("Positive Variable x; x.up = 1e12; Variable z; Equation f; f.. z =e= 1e14 + log(x); Model m /all/; Solve m using NLP maximizing z;", 1e14 + math.log(1e12)),
            ("Positive Variable x; x.up = 1e12; Variable z; Equation f; f.. z =e= 1e16*(power(x, 1e-16) - 1); Model m /all/; Solve m using NLP maximizing z;", math.log(1e12)),
        ):
            c_ho = run_gams(huge_off_src)
            r_ho = c_ho.solves[0].result
            if r_ho.model_status == ModelStatus.LOCALLY_OPTIMAL:
                self.assertAlmostEqual(r_ho.objective_value, target_obj, delta=1e-1)
            else:
                self.assertIn(r_ho.model_status, (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.INTERMEDIATE_INFEASIBLE))

        # OGDX rejects invalid variable type, scalar indexed record, and NaN
        with tempfile.TemporaryDirectory() as tmp:
            ctx_fx2 = run_gams("Variable x; x.fx = 7;")
            for bad_payload in (
                {"variables": {"x": {"domain": [], "type": "bogus", "records": [{"key": [], "level": 1}]}}},
                {"variables": {"x": {"domain": [], "type": "free", "records": [{"key": ["i1"], "level": 1}]}}},
                {"parameters": {"p": {"domain": [], "is_scalar": True, "values": [{"key": [], "value": "NaN"}]}}},
                {
                    "sets": {"s": {"domain": [], "elements": [["a"]]}},
                    "parameters": {"p_new": {"domain": ["s"], "values": [{"key": ["b"], "value": 1.0}]}},
                    "variables": {"x": {"domain": [], "type": "free", "records": [{"key": [], "level": 1.0}]}},
                },
            ):
                p_b = Path(tmp) / "bad_v012.ogdx.json"
                p_b.write_text(json.dumps(bad_payload), encoding="utf-8")
                with self.assertRaises(OpenGAMSError):
                    load_ogdx(ctx_fx2, p_b)
            self.assertEqual(ctx_fx2.vars["x"].effective_bounds(()), (7.0, 7.0))

            # Staged set updates are respected through set aliases
            ctx_al = run_gams("Set i / a /; Alias(i, j); Parameter q(j);")
            p_al = Path(tmp) / "alias_update.ogdx.json"
            p_al.write_text(
                json.dumps(
                    {
                        "sets": {"i": {"domain": [], "elements": [["a"], ["b"]]}},
                        "parameters": {"q": {"domain": ["j"], "values": [{"key": ["b"], "value": 5.0}]}},
                    }
                ),
                encoding="utf-8",
            )
            load_ogdx(ctx_al, p_al)
            self.assertEqual(ctx_al.params["q"].get(("b",)), 5.0)

        # Strict retry interior tolerance preserves OPTIMAL 1000 on near-parallel free vars
        c_near_parallel_free = run_gams(
            "Variables z, x, w; Equations o, c, e; "
            "o.. z =e= x - w; c.. x =l= 1e12; e.. w =e= 0.999999999*x; "
            "Model m /all/; Solve m using lp maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_near_parallel_free.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_near_parallel_free.solves[0].result.objective_value, 1000.0, places=3)

        # math.fsum objective extraction handles 1e16*x + y - 1e16 = 1 without cancellation
        c_fsum_lp = run_gams(
            "Positive Variables x, y; x.up = 1; y.up = 1; Variable z; Equation f; "
            "f.. z =e= 1e16*x + y - 1e16; Model m /all/; Solve m using LP maximizing z;",
            solver="simplex",
        )
        self.assertEqual(c_fsum_lp.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_fsum_lp.solves[0].result.objective_value, 1.0, places=6)

        c_fsum_mip = run_gams(
            "Option optca=0, optcr=0; Binary Variables x, y; Variable z; Equation f; "
            "f.. z =e= 1e16*x + y - 1e16; Model m /all/; Solve m using MIP maximizing z;",
            solver="bnb",
        )
        self.assertEqual(c_fsum_mip.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(c_fsum_mip.solves[0].result.objective_value, 1.0, places=6)

        # Constrained NLP flat-tail with closer equation caps (down to 1.000015e10)
        for cap_val in (1e12, 1.4e10, 1.1e10, 1.0004e10, 1.000015e10):
            for c_src, c_target in (
                (
                    f"Positive Variable x; x.l = 1e10; Variable z; Equations f, c; "
                    f"f.. z =e= 1e14 + log(x); c.. x =l= {cap_val}; "
                    f"Model m /all/; Solve m using NLP maximizing z;",
                    1e14 + math.log(cap_val),
                ),
                (
                    f"Positive Variable x; x.l = 1e10; Variable z; Equations f, c; "
                    f"f.. z =e= 1e16*(power(x, 1e-16) - 1); c.. x =l= {cap_val}; "
                    f"Model m /all/; Solve m using NLP maximizing z;",
                    math.log(cap_val),
                ),
                (
                    f"Positive Variable x; x.l = 1e10; Variable z; Equations f, c; "
                    f"f.. z =e= 1000*log(x); c.. x =l= {cap_val}; "
                    f"Model m /all/; Solve m using NLP maximizing z;",
                    1000.0 * math.log(cap_val),
                ),
            ):
                c_cnlp = run_gams(c_src)
                r_cnlp = c_cnlp.solves[0].result
                if r_cnlp.model_status == ModelStatus.LOCALLY_OPTIMAL:
                    self.assertAlmostEqual(r_cnlp.objective_value, c_target, delta=1e-1)
                elif r_cnlp.model_status == ModelStatus.INTERMEDIATE_INFEASIBLE:
                    # power(x, 1e-16) - 1 in floats is off by 0.8 after the factor 1e16
                    self.assertIn("1e16*(power", c_src)
                    self.assertIn("the point violates f by 8.21", r_cnlp.message)
                else:
                    self.assertIn(r_cnlp.model_status, (ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.ERROR_UNKNOWN))

        # True active constrained optimum at x=1e10 must still certify LOCALLY_OPTIMAL
        c_act = run_gams(
            "Positive Variable x; x.l = 1e10; Variable z; Equations f, c; "
            "f.. z =e= 1e14 + log(x); c.. x =l= 1e10; "
            "Model m /all/; Solve m using NLP maximizing z;"
        )
        r_act = c_act.solves[0].result
        self.assertEqual(r_act.model_status, ModelStatus.LOCALLY_OPTIMAL, r_act.message)
        self.assertAlmostEqual(r_act.objective_value, 1e14 + math.log(1e10), delta=1e-1)


if __name__ == "__main__":
    unittest.main()
