"""Adversarial regression tests and randomized verification gates covering all Opus 5.6 and Astra 6.3 audit findings."""

from __future__ import annotations

import io
import itertools
import json
import math
import random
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
    Sum,
    Variable,
    log,
    run_gams,
    sqr,
    sqrt,
)
from opengams.cli import main as cli_main
from opengams.errors import EvaluationError, LexError, ModelError, OpenGAMSError, ParseError
from opengams.gdx.ogdx import context_to_ogdx_dict, export_symbol_csv, load_ogdx, save_ogdx
from opengams.ir import EqSense, EquationIR, ObjSense, OptimizationProblem, ProblemType, VariableIR, VarType, verify_primal_feasibility
from opengams.lang.ad import NLBinOp, NLConst, NLVar
from opengams.solvers.external import (
    _extract_scipy_lp_duals,
    _interpret_highs_result,
    _interpret_scipy_mip_result,
    _parse_glpk_solution,
    export_cplex_lp,
    export_mps,
)
from opengams.studio.server import (
    StudioRequestHandler,
    create_studio_server,
    handle_export_request,
    handle_run_request,
)


class TestMIPAuditFixes(unittest.TestCase):
    def test_c1_big_m_rounding_leakage_fixed(self) -> None:
        src = """
        Binary Variable x;
        Variable z;
        Equations f, c;
        f.. z =e= x;
        c.. 2000000*x =g= 1;
        Model m /all/;
        Solve m using MIP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx.vars["x"].level[()], 1.0, places=6)
        self.assertAlmostEqual(res.objective_value, 1.0, places=6)
        ok, viol, msg = verify_primal_feasibility(ctx.solves[0].problem, res.primal)
        self.assertTrue(ok, msg)

    def test_c1_big_m_recourse_leakage(self) -> None:
        src = """
        Binary Variable y;
        Positive Variable x;
        Variable z;
        Equations obj, link, req;
        obj..  z =e= 100*y + x;
        link.. x =l= 10000000*y;
        req..  x =g= 1;
        Model m /all/;
        Solve m using MIP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx.vars["y"].level[()], 1.0, places=6)
        self.assertAlmostEqual(res.objective_value, 101.0, places=5)

    def test_c6_interrupted_child_node_not_infeasible(self) -> None:
        src = """
        Option iterlim = 4;
        Integer Variable x;
        Positive Variable y;
        x.up = 4; y.up = 4;
        Variable z;
        Equations f, d;
        f.. z =e= x + y;
        d.. 3*x - 2*y =l= -3;
        Model m /all/;
        Solve m using MIP maximizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertNotEqual(res.model_status, ModelStatus.INTEGER_INFEASIBLE)
        self.assertNotEqual(res.model_status, ModelStatus.INFEASIBLE)

    def test_h1_mip_gap_status_distinguished_from_optimal(self) -> None:
        src = """
        Option optcr = 0.3;
        Binary Variable x;
        Positive Variable y;
        Variable z;
        Equations obj, c1, c2;
        obj.. z =e= 10 + 18*x + 5*y;
        c1..  y =l= 2*x;
        c2..  y =l= 1.2 - x;
        Model m /all/;
        Solve m using MIP maximizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        # Either proven optimal (if root/search solved to 0 gap) or INTEGER_SOLUTION with true gap
        if res.mip_gap is not None and res.mip_gap > 1e-9:
            self.assertEqual(res.model_status, ModelStatus.INTEGER_SOLUTION)
            self.assertFalse(res.is_optimal)
            self.assertTrue(res.has_feasible_solution)

    def test_binary_fx_out_of_domain_is_integer_infeasible(self) -> None:
        src = """
        Binary Variable x;
        x.fx = 2;
        Variable z;
        Equation f;
        f.. z =e= x;
        Model m /all/;
        Solve m using MIP minimizing z;
        """
        ctx = run_gams(src)
        self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.INTEGER_INFEASIBLE)


class TestNLPAuditFixes(unittest.TestCase):
    def test_c2_unbounded_nlp_not_locally_optimal(self) -> None:
        for expr in ("x", "-x*x"):
            src = f"""
            Variables x, z;
            Equation f;
            f.. z =e= {expr};
            Model m /all/;
            Solve m using NLP minimizing z;
            """
            ctx = run_gams(src)
            res = ctx.solves[0].result
            self.assertNotEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL, f"expr={expr}: {res}")
            self.assertFalse(res.is_optimal)

    def test_c2_contradictory_bounds_nlp_infeasible(self) -> None:
        src = """
        Variables x, z;
        x.lo = 2;
        x.up = 1;
        Equation f;
        f.. z =e= sqr(x);
        Model m /all/;
        Solve m using NLP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.LOCALLY_INFEASIBLE)
        self.assertFalse(res.is_optimal)

    def test_c3_c6_bilinear_objective_equation_not_eliminated_wrongly(self) -> None:
        src = """
        Variables x, z;
        x.fx = 2;
        Equation f;
        f.. x*z =e= 1;
        Model m /all/;
        Solve m using NLP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx.vars["z"].level[()], 0.5, places=4)

    def test_c3_c6_bilinear_bounded_nlp(self) -> None:
        src = """
        Variables x, z;
        x.lo = 1; x.up = 5;
        Equation f;
        f.. z*x =e= 10;
        Model m /all/;
        Solve m using NLP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx.vars["z"].level[()], 2.0, places=3)
        self.assertAlmostEqual(ctx.vars["x"].level[()], 5.0, places=3)

    def test_h2_nlp_equality_dual_sign(self) -> None:
        src = """
        Variables x, z;
        Equations f, c;
        f.. z =e= sqr(x);
        c.. x =e= 2;
        Model m /all/;
        Solve m using NLP minimizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx.eqs["c"].marginal[()], 4.0, places=3)
        self.assertAlmostEqual(ctx.vars["x"].marginal[()], 0.0, places=3)

    def test_c5_singular_default_starts_and_bad_scaling(self) -> None:
        # max log(x) s.t. x <= 10 from default start x=0
        ctx1 = run_gams("""
        Positive Variable x;
        Variable z;
        Equations f, c;
        f.. z =e= log(x);
        c.. x =l= 10;
        Model m /all/;
        Solve m using NLP maximizing z;
        """)
        self.assertEqual(ctx1.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx1.vars["x"].level[()], 10.0, places=2)
        self.assertAlmostEqual(ctx1.solves[0].result.objective_value, math.log(10.0), places=3)

        # max sqrt(x) + sqrt(y) s.t. x + y <= 10 from default start 0
        ctx2 = run_gams("""
        Positive Variables x, y;
        Variable z;
        Equations f, c;
        f.. z =e= sqrt(x) + sqrt(y);
        c.. x + y =l= 10;
        Model m /all/;
        Solve m using NLP maximizing z;
        """)
        self.assertEqual(ctx2.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx2.vars["x"].level[()], 5.0, places=2)
        self.assertAlmostEqual(ctx2.vars["y"].level[()], 5.0, places=2)

        # min 1000*x + 2000*y s.t. x*y >= 1e6 -> exact opt 2*sqrt(2)*1e6
        ctx3 = run_gams("""
        Positive Variables x, y;
        Variable z;
        Equations f, c;
        f.. z =e= 1000*x + 2000*y;
        c.. x*y =g= 1000000;
        Model m /all/;
        Solve m using NLP minimizing z;
        """)
        self.assertEqual(ctx3.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertAlmostEqual(ctx3.solves[0].result.objective_value, 2000000.0 * math.sqrt(2.0), delta=50.0)

    def test_h4_h5_h14_ad_constant_unary_domain_and_deep_sum(self) -> None:
        # Constant unary function inside equation (previously raised KeyError)
        ctx = run_gams("""
        Scalar p / 4 /;
        Variable z;
        Equation f;
        f.. z =e= sqrt(p);
        Model m /all/;
        Solve m using LP minimizing z;
        """)
        self.assertAlmostEqual(ctx.solves[0].result.objective_value, 2.0, places=6)

        # Domain error on log(-1) raises EvaluationError instead of silent clamp
        with self.assertRaises(EvaluationError):
            from opengams.lang.ad import NLUnaryOp
            NLUnaryOp("log", NLVar(0)).eval_and_grad([-1.0])

        # Iterative AD handles 2,000-term nonlinear sum without RecursionError
        acc = NLConst(0.0)
        for _ in range(2000):
            acc = NLBinOp("+", acc, NLBinOp("*", NLVar(0), NLVar(0)))
        val, grad = acc.eval_and_grad([3.0])
        self.assertAlmostEqual(val, 18000.0, places=6)
        self.assertAlmostEqual(grad[0], 12000.0, places=6)


class TestSimplexAndModelValidationFixes(unittest.TestCase):
    def test_h3_simplex_scaling(self) -> None:
        ctx1 = run_gams("""
        Positive Variable x;
        Variable z;
        Equations f, c;
        f.. z =e= x;
        c.. 1e-11 * x =l= 1;
        Model m /all/;
        Solve m using LP maximizing z;
        """)
        self.assertEqual(ctx1.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx1.solves[0].result.objective_value, 1e11, delta=1e5)

        ctx2 = run_gams("""
        Positive Variable x;
        x.up = 1e12;
        Variable z;
        Equation f;
        f.. z =e= 1e-10 * x;
        Model m /all/;
        Solve m using LP maximizing z;
        """)
        self.assertEqual(ctx2.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx2.solves[0].result.objective_value, 100.0, places=4)

    def test_c4_c7_c9_model_class_and_nan_validation(self) -> None:
        # Discrete variable in NLP rejected
        with self.assertRaises(ModelError):
            run_gams("""
            Binary Variable x; Variable z; Equation f;
            f.. z =e= sqr(x - 0.5);
            Model m /all/; Solve m using NLP minimizing z;
            """)
        # Discrete variable in LP rejected
        with self.assertRaises(ModelError):
            run_gams("""
            Binary Variable x; Variable z; Equation f;
            f.. z =e= x;
            Model m /all/; Solve m using LP minimizing z;
            """)
        # NaN rejected
        with self.assertRaises((ModelError, EvaluationError)):
            run_gams("""
            Scalar a / na /; Variable z; Equation f;
            f.. z =e= a;
            Model m /all/; Solve m using LP minimizing z;
            """)
        # Python API rejects nonlinear constraint in LP
        c = Container()
        x = Variable(c, "x", type="positive")
        z = Variable(c, "z")
        Equation(c, "f").define(z == x)
        Equation(c, "cap").define(sqr(x) >= 4)
        with self.assertRaises(ModelError):
            Model(c, "m", problem="LP", objective=z).solve()

    def test_simplex_trivial_all_fixed_max_reporting(self) -> None:
        ctx = run_gams("""
        Variable x, z;
        x.fx = 3;
        z.fx = 6;
        Equation c;
        c.. 2*x =e= 6;
        Model m /all/;
        Solve m using LP maximizing z;
        """)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx.eqs["c"].level[()], 6.0, places=6)
        self.assertAlmostEqual(ctx.vars["z"].marginal[()], 1.0, places=6)


class TestLanguageSemanticsFixes(unittest.TestCase):
    def test_c4_c5_decision_var_in_unsupported_func_rejected(self) -> None:
        with self.assertRaises(EvaluationError):
            run_gams("""
            Positive Variable x; Variable z; Equations e;
            e.. z =e= floor(x);
            Model m /all/; Solve m using LP minimizing z;
            """)
        # max(x, y) in LP raises ModelError (nonlinear), while in DNLP it builds symbolic NLNode!
        with self.assertRaises(ModelError):
            run_gams("""
            Positive Variables x, y; Variable z; Equations e, c;
            e.. z =g= max(x, y);
            c.. x + y =g= 10;
            Model m /all/; Solve m using LP minimizing z;
            """)

    def test_c7_multidim_set_by_name(self) -> None:
        ctx = run_gams("""
        Set n / a, b, c /;
        Set arc(n, n) / a.b, a.c /;
        Parameter cap(n, n) / a.b 3, a.c 4 /;
        Positive Variable f(n, n);
        f.up(arc) = cap(arc);
        Variable z;
        Equation obj;
        obj.. z =e= sum(arc, f(arc));
        Model m /all/;
        Solve m using LP maximizing z;
        """)
        self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(ctx.solves[0].result.objective_value, 7.0, places=6)

    def test_c10_h1_h2_h6_h7_h8_h9_language_rules(self) -> None:
        # C10/H7: Uncontrolled index and domain typo raise EvaluationError
        with self.assertRaises(EvaluationError):
            run_gams("Set i / a, b /; Parameter p(i) / a 1 /; Scalar s; s = p(i);")
        with self.assertRaises(EvaluationError):
            run_gams("Set i / a, b /; Parameter p(i) / a 1 /; Scalar s; s = p('typo');")
        with self.assertRaises(EvaluationError):
            run_gams("Set i / a, b /; Parameter p(i) / a 1 /; p(i) = sum(i, p(i));")

        # H1/H10: .fx can be released by .up / .lo
        ctx_fx = run_gams("""
        Variable x, z;
        x.fx = 2;
        x.up = 5;
        Equation f;
        f.. z =e= x;
        Model m /all/;
        Solve m using LP maximizing z;
        """)
        self.assertAlmostEqual(ctx_fx.solves[0].result.objective_value, 5.0, places=6)

        # H2/H6: Parallel RHS-first indexed assignment
        ctx_par = run_gams("""
        Set i / a, b, c /;
        Parameter p(i) / a 1, b 2, c 3 /;
        p(i) = p(i-1);
        """)
        self.assertAlmostEqual(ctx_par.params["p"].get(("a",)), 0.0)
        self.assertAlmostEqual(ctx_par.params["p"].get(("b",)), 1.0)
        self.assertAlmostEqual(ctx_par.params["p"].get(("c",)), 2.0)

        # H9/H4: a false $ifthen block is skipped (supported since M2); indented $(0) is preserved
        self.assertNotIn("a", run_gams("$ifthen 1==2\nScalar a / 1 /;\n$endif\n").params)
        ctx_ind = run_gams("""
        Scalar a / 5 /;
        a
          $(0) = 99;
        """)
        self.assertAlmostEqual(ctx_ind.params["a"].get(()), 5.0)

        # H5/H8: Quoted tuples, grouping, and power left-associativity + if/else inside parens
        ctx_misc = run_gams("""
        Set s / 'v1.0', 'v2.0' /;
        Set a / x, y /;
        Set b / u, v /;
        Set rel(a, b) / 'x'.'u', y.(u,v) /;
        Scalar p1, p2, p3;
        p1 = 2**3**2;
        if(0, p2 = 1; else p2 = 2;);
        p3 = card(rel);
        """)
        self.assertIn(("v1.0",), ctx_misc.sets["s"].element_set)
        self.assertAlmostEqual(ctx_misc.params["p1"].get(()), 64.0)
        self.assertAlmostEqual(ctx_misc.params["p2"].get(()), 2.0)
        self.assertAlmostEqual(ctx_misc.params["p3"].get(()), 3.0)

        # Range limit raises ParseError
        with self.assertRaises(ParseError):
            run_gams("Set big / i1*i2000000 /;")


class TestExportersAPIOGDXAndStudioSecurity(unittest.TestCase):
    def test_c3_h10_h12_lp_mps_precision_collision_and_fixed_binary(self) -> None:
        ctx = run_gams("""
        Set i / 'a-b', 'a_b' /;
        Binary Variable y(i);
        y.fx('a-b') = 1;
        Variable z;
        Equation obj;
        obj.. z =e= 1.23456789*y('a-b') + 2.5*y('a_b');
        Model m /all/;
        Solve m using MIP maximizing z;
        """)
        prob = ctx.solves[0].problem
        lp_txt = export_cplex_lp(prob)
        self.assertIn("1.23456789", lp_txt)
        # Distinct columns v0, v1, v2 (no collision between a-b and a_b)
        self.assertIn("v1", lp_txt)
        self.assertIn("v2", lp_txt)

        mps_txt = export_mps(prob)
        self.assertIn("OBJSENSE", mps_txt)
        self.assertIn("MAX", mps_txt)
        self.assertIn("1.23456789", mps_txt)
        self.assertIn("FX BND1", mps_txt)

    def test_h8_h9_h13_external_adapter_parsers(self) -> None:
        # Verify GLPK parser handles unbounded LP and feasible-not-optimal MIP
        prob_lp = OptimizationProblem(
            model_name="t",
            problem_type=ProblemType.LP,
            sense=ObjSense.MAX,
            objective_var="z",
            objective_col=0,
            variables=[VariableIR(0, "z", (), VarType.FREE)],
            equations=[],
        )
        res_unb = _parse_glpk_solution(prob_lp, "s bas 0 1 f i 0\nj 1 b 10 0\n", 0.01, "glpk")
        self.assertEqual(res_unb.model_status, ModelStatus.UNBOUNDED)

        prob_mip = OptimizationProblem(
            model_name="t",
            problem_type=ProblemType.MIP,
            sense=ObjSense.MAX,
            objective_var="z",
            objective_col=0,
            variables=[VariableIR(0, "z", (), VarType.FREE), VariableIR(1, "x", (), VarType.BINARY, 0.0, 1.0)],
            equations=[],
        )
        res_feas = _parse_glpk_solution(prob_mip, "s mip 0 2 f 1\nj 1 1\nj 2 1\n", 0.01, "glpk")
        self.assertEqual(res_feas.model_status, ModelStatus.INTEGER_SOLUTION)
        self.assertFalse(res_feas.is_optimal)
        res_undef = _parse_glpk_solution(prob_mip, "s mip 0 2 u 0\n", 0.01, "glpk")
        self.assertEqual(res_undef.model_status, ModelStatus.NO_SOLUTION)

        # SciPy MIP status mapping: status 3 = UNBOUNDED, status 1 with x = INTEGER_SOLUTION
        r_unb = _interpret_scipy_mip_result(prob_mip, SimpleNamespace(success=False, status=3, x=None, message="unb"), 0.01, "scipy")
        self.assertEqual(r_unb.model_status, ModelStatus.UNBOUNDED)
        r_lim = _interpret_scipy_mip_result(prob_mip, SimpleNamespace(success=False, status=1, x=[1.0, 1.0], message="lim"), 0.01, "scipy")
        self.assertEqual(r_lim.model_status, ModelStatus.INTEGER_SOLUTION)
        self.assertEqual(r_lim.solve_status, SolveStatus.RESOURCE_INTERRUPT)

    def test_h11_h14_opengamspy_chained_cmp_operators_and_to_gams(self) -> None:
        c = Container()
        x = Variable(c, "x", type="integer")
        x.set_upper((), 3)
        z = Variable(c, "z", type="free")
        with self.assertRaises(TypeError):
            _ = bool(x <= 5)

        Equation(c, "obj").define(z == 2 * x)
        m = Model(c, "m", problem="MIP", sense="MAX", objective=z)
        res = m.solve()
        self.assertAlmostEqual(res.objective_value, 6.0, places=6)

        # Round-trip .to_gams() preserves integer upper bound!
        gms = m.to_gams()
        ctx2 = run_gams(gms)
        self.assertAlmostEqual(ctx2.solves[0].result.objective_value, 6.0, places=6)

        # Indexed NLP .to_gams() round-trips cleanly!
        c2 = Container()
        g = Set(c2, "g", records=["a", "b"])
        q = Variable(c2, "q", type="positive", domain=[g])
        q.set_lower("a", 0.1)
        q.set_lower("b", 0.1)
        u = Variable(c2, "u", type="free")
        Equation(c2, "util").define(u == 0.4 * log(q["a"]) + 0.6 * log(q["b"]))
        Equation(c2, "bud").define(10 * q["a"] + 20 * q["b"] <= 1000)
        m2 = Model(c2, "cons", problem="NLP", sense="MAX", objective=u)
        gms_nlp = m2.to_gams()
        ctx_nlp = run_gams(gms_nlp)
        self.assertEqual(ctx_nlp.solves[0].result.model_status, ModelStatus.LOCALLY_OPTIMAL)

    def test_ogdx_studio_export_compatible_with_load_ogdx_and_bound_only_records(self) -> None:
        # Studio JSON export loads cleanly via load_ogdx
        st, exp = handle_export_request({"source": "Scalar f / 90 /;", "format": "json"})
        self.assertEqual(st, 200)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "studio.ogdx.json"
            p.write_text(exp["content"], encoding="utf-8")
            ctx = run_gams("Scalar f / 0 /;")
            load_ogdx(ctx, p, symbols=["f"])
            self.assertAlmostEqual(ctx.params["f"].get(()), 90.0)

        # Bound-only variable included in OGDX and CSV
        ctx_b = run_gams("Variable x; x.up = 3;")
        ogdx_d = context_to_ogdx_dict(ctx_b)
        self.assertEqual(len(ogdx_d["variables"]["x"]["records"]), 1)
        csv_txt = export_symbol_csv(ctx_b, "x")
        self.assertIn("3.0", csv_txt)

    def test_c1_h12_studio_security_and_file_io_isolation(self) -> None:
        # File I/O ($include and execute_unload) blocked in Studio
        st1, d1 = handle_run_request({"source": "Set s / \n$include /etc/hosts\n /;"})
        self.assertEqual(st1, 400)
        self.assertFalse(d1["ok"])
        self.assertIn("disabled", d1["error"].lower())

        st2, d2 = handle_run_request({"source": "Scalar a / 1 /; execute_unload '/tmp/should_not_exist.json';"})
        self.assertEqual(st2, 400)
        self.assertFalse(d2["ok"])
        self.assertFalse(Path("/tmp/should_not_exist.json").exists())

        # Non-loopback host rejected unless allow_remote=True
        with self.assertRaises(OpenGAMSError):
            create_studio_server(host="0.0.0.0", port=0, allow_remote=False)

        # HTML escaping protects against attribute XSS
        html_src = (Path(__file__).resolve().parent.parent / "opengams" / "studio" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("&quot;", html_src)
        self.assertIn("&#39;", html_src)
        self.assertIn("X-OpenGAMS-Token", html_src)

        # CLI invalid --param returns exit code 2 without raw traceback
        self.assertEqual(cli_main(["run", "opengams/models/trnsport.gms", "--param", "f=oops"]), 2)


class TestRandomizedVerificationGates(unittest.TestCase):
    def test_randomized_2d_lps_against_vertex_enumeration(self) -> None:
        rng = random.Random(42)
        for trial in range(40):
            c1, c2 = rng.uniform(-5, 5), rng.uniform(-5, 5)
            u1, u2 = rng.uniform(1, 6), rng.uniform(1, 6)
            a11, a12, b1 = rng.uniform(0.5, 3), rng.uniform(0.5, 3), rng.uniform(3, 12)
            a21, a22, b2 = rng.uniform(0.5, 3), rng.uniform(0.5, 3), rng.uniform(3, 12)
            src = f"""
            Positive Variables x, y;
            x.up = {u1!r}; y.up = {u2!r};
            Variable z;
            Equations obj, e1, e2;
            obj.. z =e= {c1!r}*x + {c2!r}*y;
            e1..  {a11!r}*x + {a12!r}*y =l= {b1!r};
            e2..  {a21!r}*x + {a22!r}*y =l= {b2!r};
            Model m /all/;
            Solve m using LP minimizing z;
            """
            ctx = run_gams(src)
            res = ctx.solves[0].result
            self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
            ok, viol, msg = verify_primal_feasibility(ctx.solves[0].problem, res.primal)
            self.assertTrue(ok, f"trial {trial}: {msg}")

            # Independent 2D vertex enumeration
            lines = [
                (1.0, 0.0, 0.0), (0.0, 1.0, 0.0),
                (1.0, 0.0, u1), (0.0, 1.0, u2),
                (a11, a12, b1), (a21, a22, b2),
            ]
            best = float("inf")
            for (p1, q1, r1), (p2, q2, r2) in itertools.combinations(lines, 2):
                det = p1 * q2 - p2 * q1
                if abs(det) < 1e-12:
                    continue
                xv = (r1 * q2 - r2 * q1) / det
                yv = (p1 * r2 - p2 * r1) / det
                if -1e-7 <= xv <= u1 + 1e-7 and -1e-7 <= yv <= u2 + 1e-7:
                    if a11 * xv + a12 * yv <= b1 + 1e-7 and a21 * xv + a22 * yv <= b2 + 1e-7:
                        best = min(best, c1 * xv + c2 * yv)
            self.assertAlmostEqual(res.objective_value, best, places=4)

    def test_randomized_small_mips_against_bruteforce(self) -> None:
        rng = random.Random(123)
        for trial in range(25):
            c = [rng.randint(-5, 10) for _ in range(4)]
            w = [rng.randint(1, 7) for _ in range(4)]
            cap = rng.randint(5, 14)
            src = f"""
            Option optcr = 0;
            Binary Variables x1, x2, x3, x4;
            Variable z;
            Equations obj, lim;
            obj.. z =e= {c[0]}*x1 + {c[1]}*x2 + {c[2]}*x3 + {c[3]}*x4;
            lim.. {w[0]}*x1 + {w[1]}*x2 + {w[2]}*x3 + {w[3]}*x4 =l= {cap};
            Model m /all/;
            Solve m using MIP maximizing z;
            """
            ctx = run_gams(src)
            res = ctx.solves[0].result
            self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
            best = max(
                sum(ci * bi for ci, bi in zip(c, bits))
                for bits in itertools.product([0, 1], repeat=4)
                if sum(wi * bi for wi, bi in zip(w, bits)) <= cap
            )
            self.assertAlmostEqual(res.objective_value, float(best), places=5)


if __name__ == "__main__":
    unittest.main()
