"""Comprehensive end-to-end test suite for OpenGAMS."""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from opengams import (
    Container,
    Equation,
    Model,
    ModelStatus,
    Parameter,
    Set,
    Sum,
    Variable,
    generate_listing,
    log,
    run_gams,
)
from opengams._version import __version__
from opengams.cli import main as cli_main
from opengams.errors import ModelError
from opengams.gdx.ogdx import export_symbol_csv, load_ogdx, save_ogdx
from opengams.lang.ad import NLBinOp, NLConst, NLUnaryOp, NLVar
from opengams.models import get_library_model_source, list_library_models
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.studio.server import handle_export_request, handle_run_request


class TestGamsModelsLP(unittest.TestCase):
    def test_trnsport_exact_primal_and_dual(self) -> None:
        src = get_library_model_source("trnsport")
        ctx = run_gams(src)
        self.assertEqual(len(ctx.solves), 1)
        sr = ctx.solves[0]
        res = sr.result

        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertIsNotNone(res.objective_value)
        # Classic Dantzig trnsport.gms exact optimal cost is 153.675
        self.assertAlmostEqual(res.objective_value, 153.675, places=6)

        # Verify supply and demand constraints
        x = ctx.vars["x"].level
        self.assertLessEqual(sum(x.get(("seattle", j), 0.0) for j in ("new-york", "chicago", "topeka")), 350.0 + 1e-6)
        self.assertLessEqual(sum(x.get(("san-diego", j), 0.0) for j in ("new-york", "chicago", "topeka")), 600.0 + 1e-6)
        for j, dem in [("new-york", 325.0), ("chicago", 300.0), ("topeka", 275.0)]:
            self.assertGreaterEqual(sum(x.get((i, j), 0.0) for i in ("seattle", "san-diego")), dem - 1e-6)

        # Verify strong duality: sum(a_i * supply.m_i) + sum(b_j * demand.m_j) == z*
        sup_m = ctx.eqs["supply"].marginal
        dem_m = ctx.eqs["demand"].marginal
        dual_obj = (
            350.0 * sup_m[("seattle",)]
            + 600.0 * sup_m[("san-diego",)]
            + 325.0 * dem_m[("new-york",)]
            + 300.0 * dem_m[("chicago",)]
            + 275.0 * dem_m[("topeka",)]
        )
        self.assertAlmostEqual(dual_obj, 153.675, places=5)
        # Verify complementary slackness for variables
        xm = ctx.vars["x"].marginal
        for k, lvl in x.items():
            rc = xm.get(k, 0.0)
            self.assertGreaterEqual(rc, -1e-7)
            if lvl > 1e-6:
                self.assertAlmostEqual(rc, 0.0, places=5)

    def test_diet_lp(self) -> None:
        ctx = run_gams(get_library_model_source("diet"))
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertIsNotNone(res.objective_value)
        # Verify every nutrient requirement satisfied
        buy = ctx.vars["buy"].level
        nutr = ctx.params["nutr"].values
        for n, req in [("energy", 2000.0), ("protein", 55.0), ("calcium", 800.0)]:
            got = sum(nutr.get((f, n), 0.0) * buy.get((f,), 0.0) for f in ctx.sets["f"].members_1d())
            self.assertGreaterEqual(got, req - 1e-5)

    def test_production_lead_lag_and_dollar(self) -> None:
        ctx = run_gams(get_library_model_source("production"))
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        inv = ctx.vars["inv"].level
        prod = ctx.vars["prod"].level
        # Verify balance equations manually across q1..q4
        dem = {"q1": 100.0, "q2": 180.0, "q3": 240.0, "q4": 140.0}
        prev = 20.0
        for q in ("q1", "q2", "q3", "q4"):
            self.assertLessEqual(prod[(q,)], 180.0 + 1e-6)
            self.assertAlmostEqual(inv[(q,)], prev + prod[(q,)] - dem[q], places=5)
            prev = inv[(q,)]
        self.assertGreaterEqual(inv[("q4",)], 10.0 - 1e-6)

    def test_infeasible_and_unbounded_lp(self) -> None:
        infeas_src = """
        Positive Variable x;
        Variable z;
        Equations obj, c1, c2;
        obj.. z =e= x;
        c1.. x =g= 10;
        c2.. x =l= 5;
        Model m / all /;
        Solve m using lp minimizing z;
        """
        ctx = run_gams(infeas_src)
        self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.INFEASIBLE)

        unb_src = """
        Positive Variable x;
        Variable z;
        Equations obj;
        obj.. z =e= x;
        Model m / all /;
        Solve m using lp maximizing z;
        """
        ctx2 = run_gams(unb_src)
        self.assertEqual(ctx2.solves[0].result.model_status, ModelStatus.UNBOUNDED)

    def test_macros_loops_and_conditionals(self) -> None:
        src = """
        $title Macro and Loop Test
        $set SCALE 2
        $eolcom //
        Sets i / a, b, c /;
        Parameter p(i) / a 1, b 2, c 3 /; // inline comment
        Parameter total / 0 /;
        Loop(i$(ord(i) >= 2),
           total = total + p(i) * %SCALE%;
        );
        Display total;
        """
        ctx = run_gams(src)
        self.assertEqual(ctx.title, "Macro and Loop Test")
        self.assertAlmostEqual(ctx.params["total"].get(()), 10.0, places=9)


class TestGamsModelsMIP(unittest.TestCase):
    def test_knapsack_exact_against_bruteforce(self) -> None:
        ctx = run_gams(get_library_model_source("knapsack"))
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)

        # Brute-force check over all 2^6 combinations
        npv = [16, 22, 12, 8, 11, 19]
        cap = [5, 7, 4, 3, 4, 6]
        stf = [3, 5, 2, 2, 3, 4]
        best = 0
        for bits in itertools.product([0, 1], repeat=6):
            if sum(c * b for c, b in zip(cap, bits)) <= 14 and sum(s * b for s, b in zip(stf, bits)) <= 10:
                best = max(best, sum(v * b for v, b in zip(npv, bits)))

        self.assertAlmostEqual(res.objective_value, float(best), places=5)
        # Ensure all pick variables are integer 0 or 1
        for k, val in ctx.vars["pick"].level.items():
            self.assertAlmostEqual(val, round(val), places=6)

    def test_facility_location_exact(self) -> None:
        ctx = run_gams(get_library_model_source("facility"))
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)

        # Verify integrality and demand satisfaction
        open_v = ctx.vars["open"].level
        ship_v = ctx.vars["ship"].level
        for w, val in open_v.items():
            self.assertIn(round(val), (0, 1))
            self.assertAlmostEqual(val, round(val), places=5)
        for c, dem in [("c1", 40), ("c2", 55), ("c3", 35), ("c4", 50)]:
            tot = sum(ship_v.get((w, c), 0.0) for w in ("north", "south", "east", "west"))
            self.assertGreaterEqual(tot, dem - 1e-5)

        # Verify against brute-forcing the 16 subsets of open warehouses via LP!
        best_bf = float("inf")
        base_src = get_library_model_source("facility")
        for bits in itertools.product([0, 1], repeat=4):
            caps = [100, 120, 80, 90]
            if sum(c * b for c, b in zip(caps, bits)) < 180:
                continue
            fixes = "\n".join(
                f"open.fx('{w}') = {b};"
                for w, b in zip(["north", "south", "east", "west"], bits)
            )
            mod_src = base_src.replace(
                "Solve facility using mip minimizing z ;",
                fixes + "\nSolve facility using rmip minimizing z ;",
            )
            c2 = run_gams(mod_src)
            r2 = c2.solves[0].result
            if r2.is_optimal and r2.objective_value is not None:
                best_bf = min(best_bf, r2.objective_value)

        self.assertAlmostEqual(res.objective_value, best_bf, places=4)

    def test_general_integer_mip(self) -> None:
        src = """
        Integer Variables x, y;
        Variable z;
        Equations obj, c1, c2;
        obj.. z =e= 5*x + 8*y;
        c1..  x + y =l= 6;
        c2..  5*x + 9*y =l= 45;
        Model m / all /;
        Solve m using mip maximizing z;
        """
        ctx = run_gams(src)
        res = ctx.solves[0].result
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        # Check against brute force for 0 <= x,y <= 6
        best = max(
            5 * x + 8 * y
            for x in range(7)
            for y in range(7)
            if x + y <= 6 and 5 * x + 9 * y <= 45
        )
        self.assertAlmostEqual(res.objective_value, float(best), places=5)


class TestGamsModelsNLPAndAD(unittest.TestCase):
    def test_reverse_mode_ad_matches_finite_differences(self) -> None:
        # f(x0, x1) = exp(x0 * x1) + log(x0 + 2) + x1**3 / (x0 + 1)
        x0 = NLVar(0)
        x1 = NLVar(1)
        expr = NLBinOp(
            "+",
            NLUnaryOp("exp", NLBinOp("*", x0, x1)),
            NLBinOp(
                "+",
                NLUnaryOp("log", NLBinOp("+", x0, NLConst(2.0))),
                NLBinOp("/", NLBinOp("**", x1, NLConst(3.0)), NLBinOp("+", x0, NLConst(1.0))),
            ),
        )
        pt = [1.3, 0.7]
        val, grad = expr.eval_and_grad(pt)
        eps = 1e-6
        for idx in (0, 1):
            p_hi = list(pt)
            p_lo = list(pt)
            p_hi[idx] += eps
            p_lo[idx] -= eps
            fd = (expr.eval_and_grad(p_hi)[0] - expr.eval_and_grad(p_lo)[0]) / (2 * eps)
            self.assertAlmostEqual(grad[idx], fd, places=6)

    def test_cobb_douglas_matches_analytical_optimum(self) -> None:
        ctx = run_gams(get_library_model_source("cobb_douglas"))
        res = ctx.solves[0].result
        self.assertTrue(res.is_optimal)
        q = ctx.vars["q"].level
        # Exact analytical solution: q*(g) = alpha(g) * 1000 / price(g)
        self.assertAlmostEqual(q[("food",)], 60.0, places=2)
        self.assertAlmostEqual(q[("housing",)], 25.0, places=2)
        self.assertAlmostEqual(q[("leisure",)], 20.0, places=2)
        expected_u = 0.30 * math.log(60.0) + 0.50 * math.log(25.0) + 0.20 * math.log(20.0)
        self.assertAlmostEqual(res.objective_value, expected_u, places=4)

    def test_portfolio_markowitz_nlp(self) -> None:
        ctx = run_gams(get_library_model_source("portfolio"))
        res = ctx.solves[0].result
        self.assertTrue(res.is_optimal)
        w = ctx.vars["w"].level
        self.assertAlmostEqual(sum(w.values()), 1.0, places=4)
        exp_ret = (
            0.14 * w[("tech",)]
            + 0.11 * w[("energy",)]
            + 0.09 * w[("healthcare",)]
            + 0.04 * w[("bonds",)]
        )
        self.assertGreaterEqual(exp_ret, 0.10 - 1e-4)
        for val in w.values():
            self.assertGreaterEqual(val, -1e-5)

    def test_nonlinear_in_lp_raises_model_error(self) -> None:
        src = """
        Positive Variable x;
        Variable z;
        Equation obj;
        obj.. z =e= x*x;
        Model m / all /;
        Solve m using lp minimizing z;
        """
        with self.assertRaises(ModelError):
            run_gams(src)


class TestAPIExportersAndStudio(unittest.TestCase):
    def test_opengamspy_api_and_to_gams_roundtrip(self) -> None:
        m = Container()
        i = Set(m, "i", records=["seattle", "san-diego"])
        j = Set(m, "j", records=["new-york", "chicago", "topeka"])
        a = Parameter(m, "a", [i], records={"seattle": 350, "san-diego": 600})
        b = Parameter(m, "b", [j], records={"new-york": 325, "chicago": 300, "topeka": 275})
        c = Parameter(
            m,
            "c",
            [i, j],
            records={
                ("seattle", "new-york"): 0.225,
                ("seattle", "chicago"): 0.153,
                ("seattle", "topeka"): 0.162,
                ("san-diego", "new-york"): 0.225,
                ("san-diego", "chicago"): 0.162,
                ("san-diego", "topeka"): 0.126,
            },
        )
        x = Variable(m, "x", type="positive", domain=[i, j])
        z = Variable(m, "z", type="free")

        cost = Equation(m, "cost")
        cost.define(z == Sum(c[ii, jj] * x[ii, jj] for ii in i for jj in j))

        supply = Equation(m, "supply", [i])
        for ii in i:
            supply[ii] = Sum(x[ii, jj] for jj in j) <= a[ii]

        demand = Equation(m, "demand", [j])
        for jj in j:
            demand[jj] = Sum(x[ii, jj] for ii in i) >= b[jj]

        model = Model(m, "transport", problem="LP", sense="MIN", objective=z)
        res = model.solve()
        self.assertEqual(res.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(res.objective_value, 153.675, places=6)

        # Round-trip export to .gms and re-solve via GAMS compiler!
        gms_code = model.to_gams()
        ctx2 = run_gams(gms_code)
        self.assertAlmostEqual(ctx2.solves[0].result.objective_value, 153.675, places=6)

    def test_opengamspy_nlp(self) -> None:
        m = Container()
        g = Set(m, "g", records=["food", "housing"])
        q = Variable(m, "q", type="positive", domain=[g])
        q.set_lower("food", 0.1)
        q.set_lower("housing", 0.1)
        u = Variable(m, "u", type="free")
        e_u = Equation(m, "util")
        e_u.define(u == 0.4 * log(q["food"]) + 0.6 * log(q["housing"]))
        e_b = Equation(m, "budget")
        e_b.define(10 * q["food"] + 20 * q["housing"] <= 1000)
        mod = Model(m, "cons", problem="NLP", sense="MAX", objective=u)
        res = mod.solve()
        self.assertTrue(res.is_optimal)
        self.assertAlmostEqual(q.l[("food",)], 40.0, places=2)
        self.assertAlmostEqual(q.l[("housing",)], 30.0, places=2)

    def test_listing_ogdx_csv_lp_mps_exports(self) -> None:
        ctx = run_gams(get_library_model_source("trnsport"))
        lst = generate_listing(ctx)
        self.assertIn("S O L V E      S U M M A R Y", lst)
        self.assertIn("153.675", lst)

        prob = ctx.solves[0].problem
        lp_txt = export_cplex_lp(prob)
        self.assertIn("Minimize", lp_txt)
        self.assertIn("Subject To", lp_txt)
        self.assertIn("End", lp_txt)

        mps_txt = export_mps(prob)
        self.assertIn("ROWS", mps_txt)
        self.assertIn("COLUMNS", mps_txt)
        self.assertIn("ENDATA", mps_txt)

        with tempfile.TemporaryDirectory() as tmp:
            ogdx_path = Path(tmp) / "out.ogdx.json"
            save_ogdx(ctx, ogdx_path)
            data = json.loads(ogdx_path.read_text(encoding="utf-8"))
            self.assertEqual(data["format"], "ogdx")
            self.assertIn("x", data["variables"])

            ctx_loaded = run_gams("Sets i / a /;")
            load_ogdx(ctx_loaded, ogdx_path, symbols=["a", "b"])
            self.assertAlmostEqual(ctx_loaded.params["a"].get(("seattle",)), 350.0)

        csv_txt = export_symbol_csv(ctx, "x")
        self.assertIn("lower,level,upper,marginal", csv_txt)

    def test_studio_api_and_miro_overrides(self) -> None:
        src = get_library_model_source("trnsport")
        status, data = handle_run_request({"source": src, "solver": "auto"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertAlmostEqual(data["solves"][0]["objective_value"], 153.675, places=5)

        # MIRO scenario: double freight rate f from 90 -> 180 => cost doubles!
        status2, data2 = handle_run_request({"source": src, "param_overrides": {"f": 180}})
        self.assertEqual(status2, 200)
        self.assertAlmostEqual(data2["solves"][0]["objective_value"], 307.35, places=5)

        st_exp, exp_data = handle_export_request({"source": src, "format": "lp"})
        self.assertEqual(st_exp, 200)
        self.assertIn("Minimize", exp_data["content"])

    def test_all_library_models_solve_optimally(self) -> None:
        models = list_library_models()
        self.assertGreaterEqual(len(models), 7)
        for m in models:
            ctx = run_gams(get_library_model_source(m["name"]))
            self.assertTrue(ctx.solves, f"{m['name']} had no solve records")
            self.assertTrue(
                ctx.solves[0].result.is_optimal,
                f"Library model {m['name']} did not reach optimality: {ctx.solves[0].result}",
            )

    def test_cli_commands(self) -> None:
        self.assertEqual(cli_main(["solvers"]), 0)
        self.assertEqual(cli_main(["library", "list"]), 0)
        self.assertEqual(cli_main(["library", "run", "trnsport"]), 0)

    def test_cli_version_flag(self) -> None:
        expected = f"opengams {__version__}"
        for flag in ("--version", "-V"):
            with self.subTest(flag=flag):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as cm:
                        cli_main([flag])
                self.assertEqual(cm.exception.code, 0)
                self.assertEqual(out.getvalue().strip(), expected)
                self.assertEqual(err.getvalue(), "")

                proc = subprocess.run(
                    [sys.executable, "-m", "opengams", flag],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout.strip(), expected)
                self.assertEqual(proc.stderr, "")

    def test_cli_run_quiet_flag(self) -> None:
        trnsport_path = Path(__file__).resolve().parent.parent / "opengams" / "models" / "trnsport.gms"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for flag in ("-q", "--quiet"):
                with self.subTest(flag=flag):
                    lst_path = tmp_path / f"out_{flag.lstrip('-')}.lst"
                    ogdx_path = tmp_path / f"out_{flag.lstrip('-')}.ogdx.json"
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = cli_main(["run", flag, str(trnsport_path), "--lst", str(lst_path), "--ogdx", str(ogdx_path)])
                    self.assertEqual(rc, 0)
                    self.assertEqual(out.getvalue(), "")
                    self.assertTrue(lst_path.exists())
                    self.assertIn("1 Optimal", lst_path.read_text(encoding="utf-8"))
                    self.assertTrue(ogdx_path.exists())
                    ogdx = json.loads(ogdx_path.read_text(encoding="utf-8"))
                    self.assertEqual(ogdx["format"], "ogdx")
                    self.assertIn("x", ogdx["variables"])

            # Quiet without --lst or --ogdx still succeeds with empty stdout.
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli_main(["run", "-q", str(trnsport_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

            # Subprocess check for quiet run with --lst and --ogdx.
            lst_sub = tmp_path / "sub.lst"
            ogdx_sub = tmp_path / "sub.ogdx.json"
            proc = subprocess.run(
                [sys.executable, "-m", "opengams", "run", "-q", str(trnsport_path), "--lst", str(lst_sub), "--ogdx", str(ogdx_sub)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("1 Optimal", lst_sub.read_text(encoding="utf-8"))
            self.assertTrue(ogdx_sub.exists())

    def test_cli_run_quiet_errors_and_json(self) -> None:
        trnsport_path = Path(__file__).resolve().parent.parent / "opengams" / "models" / "trnsport.gms"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            missing_path = tmp_path / "does_not_exist.gms"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli_main(["run", "-q", str(missing_path)])
            self.assertEqual(rc, 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("file not found", err.getvalue().lower())

            bad_path = tmp_path / "bad.gms"
            bad_path.write_text("Variable x;\nEquation e;\ne.. x =e= ;\n", encoding="utf-8")
            bad_lst = tmp_path / "bad.lst"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli_main(["run", "--quiet", str(bad_path), "--lst", str(bad_lst)])
            self.assertEqual(rc, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("OpenGAMS Error:", err.getvalue())
            self.assertTrue(bad_lst.exists())
            self.assertTrue(bad_lst.read_text(encoding="utf-8").startswith("**** "))

            proc_err = subprocess.run(
                [sys.executable, "-m", "opengams", "run", "--quiet", str(bad_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_err.returncode, 2)
            self.assertEqual(proc_err.stdout, "")
            self.assertIn("OpenGAMS Error:", proc_err.stderr)

            # --json still emits structured JSON when combined with -q / --quiet.
            proc_json = subprocess.run(
                [sys.executable, "-m", "opengams", "run", "--quiet", "--json", str(trnsport_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_json.returncode, 0)
            payload = json.loads(proc_json.stdout)
            self.assertAlmostEqual(payload["solves"][0]["objective_value"], 153.675, places=5)


if __name__ == "__main__":
    unittest.main()
