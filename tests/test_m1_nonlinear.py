"""Milestone 1: deep expression chains, CNS models, smooth NCP functions, sparse derivatives and IPOPT."""

from __future__ import annotations

import importlib.util
import math
import os
import random
import time
import unittest
from pathlib import Path

from opengams.api import Container, Equation, Model, Variable
from opengams.errors import EvaluationError, ModelError, ParseError, SolverError
from opengams.ir import (
    EqSense,
    EquationIR,
    ModelStatus,
    ObjSense,
    OptimizationProblem,
    ProblemType,
    SolveResult,
    SolveStatus,
    VariableIR,
)
from opengams.lang.ad import NLBinOp, NLConst, NLSmoothMin, NLUnaryOp, NLVar, smooth_min
from opengams.lang.runtime import GAMSRuntime
from opengams.reporting.listing import context_to_dict, generate_listing
from opengams.solvers.base import SolverBackend
from opengams.solvers.registry import SolverRegistry

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
HAS_IPOPT = HAS_NUMPY and importlib.util.find_spec("cyipopt") is not None
KIT_DIR = os.environ.get("OPENGAMS_MANAGE_KIT_DIR")


def run(source: str, solver: str | None = None):
    return GAMSRuntime(forced_solver=solver).run_source(source)


def instantiate(source: str) -> OptimizationProblem:
    return GAMSRuntime(check_only=True).run_source(source).solves[-1].problem


def param(expr: str) -> float:
    return run(f"Scalar p; p = {expr};").params["p"].get(())


class TestDeepExpressions(unittest.TestCase):
    N = 3000  # well above Python's default recursion limit

    def test_long_nonlinear_equation(self):
        names = [f"x{i}" for i in range(self.N)]
        terms = " ".join(f"{'-' if i % 3 else '+'} sqr(0.5*{v} - {i})" for i, v in enumerate(names))
        prob = instantiate(
            f"Variables z, {','.join(names)}; Equation e; e.. z =e= {terms}; "
            "Model m /all/; Solve m using QCP minimizing z;"
        )
        x = [1.0] * prob.num_vars
        value, grad = prob.equations[0].eval_residual(x)
        self.assertAlmostEqual(value, 1.0 - sum((-1 if i % 3 else 1) * (0.5 - i) ** 2 for i in range(self.N)), places=3)
        self.assertEqual(len(grad), self.N + 1)

    def test_long_linear_equation_matches_coefficients(self):
        names = [f"x{i}" for i in range(self.N)]
        terms = " - ".join(f"{i + 1}*{v}" for i, v in enumerate(names))
        prob = instantiate(
            f"Variables z, {','.join(names)}; Equation e; e.. z =e= {terms} - x0 + 7; "
            "Model m /all/; Solve m using LP minimizing z;"
        )
        eq = prob.equations[0]
        by_name = {prob.variables[c].symbol: v for c, v in eq.linear_coeffs.items()}
        self.assertNotIn("x0", by_name)  # 1*x0 - x0 cancels exactly
        self.assertEqual(by_name["x5"], 6.0)
        self.assertEqual(eq.rhs, 7.0)

    def test_long_numeric_and_logical_chains(self):
        self.assertEqual(param(" + ".join(["1"] * self.N)), self.N)
        self.assertEqual(param("100 - " + " - ".join(["1"] * self.N)), 100 - self.N)
        self.assertEqual(param("1" + "*1" * self.N), 1.0)
        self.assertEqual(param("1 $ (" + " and ".join(["1"] * self.N) + ")"), 1.0)
        self.assertEqual(param("1 $ (" + " and ".join(["1"] * self.N) + " and 0 or 1)"), 1.0)

    def test_many_scalar_equations(self):
        n = 4000
        src = [f"Variables {','.join(f'x{i}' for i in range(n))};", f"Equations {','.join(f'e{i}' for i in range(n))};"]
        src += [f"e{i}..  2*x{i} - x{(i + 1) % n}*x{i} / 4 =E= 1;" for i in range(n)]
        src += [f"x{i}.l = {i}.5;" for i in range(n)]
        t0 = time.perf_counter()
        prob = instantiate("\n".join(src) + "\nModel m /all/; Solve m using CNS;")
        self.assertLess(time.perf_counter() - t0, 20.0)
        self.assertEqual((prob.num_vars, prob.num_eqs), (n, n))
        self.assertEqual({v.symbol: v.initial for v in prob.variables}["x7"], 7.5)


class TestSmoothFunctions(unittest.TestCase):
    def test_values_match_gams_definition(self):
        self.assertEqual(param("ncpvupow(3, 5, 0.1)"), 3.0)
        self.assertEqual(param("ncpvusin(5, 3)"), 3.0)  # mu defaults to 0: plain min
        self.assertAlmostEqual(param("ncpvupow(2, 2, 0.8)"), 2 - 3 * 0.8 / 16, places=14)
        t = 0.3
        h = 1 / 8 * (-(t**4) + 6 * t**2 + 3)
        self.assertAlmostEqual(param("ncpvupow(1.3, 1, 1)"), 0.5 * (2.3 - h), places=14)
        h = 2 / math.pi * math.sin(math.pi / 2 * t + 3 * math.pi / 2) + 1
        self.assertAlmostEqual(param("ncpvusin(1.3, 1, 1)"), 0.5 * (2.3 - h), places=14)
        self.assertAlmostEqual(param("ncpvupow(eps, -0.5, 0.1)"), -0.5, places=14)

    def test_sigmoid_is_overflow_safe(self):
        self.assertEqual(param("sigmoid(0)"), 0.5)
        self.assertEqual(param("sigmoid(5000)"), 1.0)
        self.assertEqual(param("sigmoid(-5000)"), 0.0)
        self.assertAlmostEqual(param("sigmoid(-40)") / math.exp(-40), 1.0, places=12)

    def test_first_derivatives_match_finite_differences(self):
        h = 1e-6
        for name in ("ncpvupow", "ncpvusin"):
            for r, s, mu in ((0.2, 0.5, 1.0), (0.5, 0.2, 1.0), (0.4, 0.4, 0.3), (2.0, 0.1, 0.5), (-1.0, 0.0, 0.0)):
                value, dr = smooth_min(name, r, s, mu)
                fd_r = (smooth_min(name, r + h, s, mu)[0] - smooth_min(name, r - h, s, mu)[0]) / (2 * h)
                fd_s = (smooth_min(name, r, s + h, mu)[0] - smooth_min(name, r, s - h, mu)[0]) / (2 * h)
                node = NLSmoothMin(name, NLVar(0), NLVar(1), mu)
                node_value, grad = node.eval_and_grad([r, s])
                self.assertEqual(node_value, value)
                self.assertAlmostEqual(grad.get(0, 0.0), fd_r, places=8)
                self.assertAlmostEqual(grad.get(1, 0.0), fd_s, places=8)
        for v in (-3.0, 0.0, 0.7, 30.0):
            f = lambda t: NLUnaryOp("sigmoid", NLVar(0)).eval_and_grad([t])  # noqa: E731
            self.assertAlmostEqual(f(v)[1].get(0, 0.0), (f(v + h)[0] - f(v - h)[0]) / (2 * h), places=8)

    def test_invalid_arguments_rejected(self):
        for expr in ("ncpvupow(1)", "ncpvupow(1, 2, 3, 4)", "ncpvusin(1, 2, -0.1)", "sigmoid(1, 2)"):
            with self.assertRaises(EvaluationError, msg=expr):
                param(expr)
        with self.assertRaisesRegex(EvaluationError, "must be constant"):
            instantiate("Variables z, x; Equation e; e.. z =e= ncpvupow(x, 1, x); Model m /all/; Solve m using NLP min z;")

    def test_export_round_trip(self):
        node = NLSmoothMin("ncpvusin", NLUnaryOp("sigmoid", NLVar(0)), NLVar(1), 0.25)
        text = node.to_gams_str(["x", "y"])
        prob = instantiate(f"Variables x, y; Equations e, f; e.. {text} =e= 0; f.. x =e= 1; Model m /all/; Solve m using CNS;")
        cols = {v.symbol: v.col for v in prob.variables}
        x = [0.0, 0.0]
        x[cols["x"]], x[cols["y"]] = 0.3, 0.6
        self.assertAlmostEqual(prob.equations[0].eval_residual(x)[0], node.eval_and_grad([0.3, 0.6])[0], places=14)


SQUARE = """
Variables x, y; Equations e1, e2;
e1.. sqr(x) + y =e= 3;  e2.. x - y =e= -1;
x.l = 2; Model m /all/; m.domlim = 1000;
"""


class TestCNSModels(unittest.TestCase):
    def test_instantiation_has_no_objective(self):
        prob = instantiate(SQUARE + "Solve m using CNS;")
        self.assertEqual(prob.problem_type, ProblemType.CNS)
        self.assertEqual((prob.objective_var, prob.objective_col), ("", -1))
        self.assertEqual((prob.num_vars, prob.num_eqs), (2, 2))
        self.assertEqual(prob.options["domlim"], 1000)

    def test_objective_is_rejected_and_required_elsewhere(self):
        with self.assertRaises(ParseError):
            instantiate(SQUARE + "Solve m using CNS minimizing x;")
        with self.assertRaises(ParseError):
            instantiate(SQUARE + "Solve m using NLP;")

    def test_squareness(self):
        with self.assertRaisesRegex(ModelError, "not square: 1 equality equation.* 2 unfixed"):
            instantiate("Variables x, y; Equation e; e.. x*y =e= 1; Model m /all/; Solve m using CNS;")
        with self.assertRaisesRegex(ModelError, "not square: 2 equality equation.* 1 unfixed"):
            instantiate(SQUARE + "y.fx = 1; Solve m using CNS;")
        # Fixed variables, =n= rows and domain-restricting inequalities do not count
        instantiate(
            "Variables x, y; Equations e, f, g; e.. x*y =e= 1; f.. x + y =n= 9; g.. x =g= 0; "
            "y.fx = 2; Model m /all/; Solve m using CNS;"
        )

    def test_registry_rejects_false_solved_claim(self):
        class Liar(SolverBackend):
            name = "liar"
            supported_types = (ProblemType.CNS,)

            def solve(self, problem):
                return SolveResult("liar", SolveStatus.NORMAL_COMPLETION, ModelStatus.SOLVED, primal=[0.0, 0.0])

        registry = SolverRegistry()
        registry.register(Liar())
        result = registry.solve(instantiate(SQUARE + "Solve m using CNS;"), "liar")
        self.assertEqual(result.model_status, ModelStatus.ERROR_UNKNOWN)
        self.assertFalse(result.has_feasible_solution)

    @unittest.skipIf(HAS_IPOPT, "IPOPT installed")
    def test_missing_ipopt_is_explained(self):
        with self.assertRaisesRegex(SolverError, r"opengams\[ipopt\]"):
            run(SQUARE + "Solve m using CNS;")


def random_problem(rng: random.Random, n: int = 6, m: int = 25) -> OptimizationProblem:
    """Rows of random expression DAGs over every opcode, with shared subexpressions, on a safe domain."""
    pool = [NLVar(j) for j in range(n)]

    def positive(node):  # maps any value into (1, 2)
        return NLBinOp("+", NLConst(1.0), NLUnaryOp("sigmoid", node))

    def unit(node):  # maps any value into (-0.9, 0.9)
        return NLBinOp("*", NLConst(0.9), NLUnaryOp("sin", node))

    eqs = []
    for row in range(m):
        for _ in range(4):
            a, b = rng.choice(pool), rng.choice(pool)
            kind = rng.randrange(8)
            if kind == 0:
                node = NLUnaryOp(rng.choice(["log", "log10", "log2", "sqrt"]), positive(a))
            elif kind == 1:
                node = NLUnaryOp(rng.choice(["arcsin", "arccos", "arctan", "tan", "exp", "abs"]), unit(a))
            elif kind == 2:
                node = NLUnaryOp(rng.choice(["sin", "cos", "sigmoid", "-", "+"]), a)
            elif kind == 3:
                node = NLSmoothMin(rng.choice(["ncpvupow", "ncpvusin"]), unit(a), unit(b), rng.choice([0.0, 0.5, 4.0]))
            elif kind == 4:
                node = NLBinOp("**", positive(a), rng.choice([NLConst(p) for p in (0.0, 1.0, 2.0, 2.5, -1.5)] + [unit(b)]))
            elif kind == 5:
                node = NLBinOp(rng.choice(["min", "max"]), unit(a), positive(b))
            elif kind == 6:
                node = NLBinOp("/", unit(a), rng.choice([NLConst(3.0), positive(b)]))
            else:
                op = rng.choice(["+", "-", "*"])
                node = NLBinOp(op, unit(a), rng.choice([unit(b), NLConst(-2.0), unit(a)]))
            pool.append(node)
        eqs.append(EquationIR(row, f"e{row}", (), rng.choice([EqSense.EQ, EqSense.LE]), rhs=0.0, is_linear=False, nl_node=pool[-1]))
    eqs.append(EquationIR(m, "lin", (), EqSense.GE, linear_coeffs={0: 2.0, 3: -1.5}, rhs=4.0))
    eqs.append(EquationIR(m + 1, "const", (), EqSense.EQ, linear_coeffs={}, rhs=2.0))
    eqs.append(EquationIR(m + 2, "free", (), EqSense.FREE, linear_coeffs={0: 1.0}))
    variables = [VariableIR(j, f"x{j}", ()) for j in range(n)]
    return OptimizationProblem("rand", ProblemType.NLP, ObjSense.MAX, "x0", 0, variables, eqs)


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class TestCompiledDerivatives(unittest.TestCase):
    def dense(self, system, rows, cols, vals, shape):
        import numpy as np

        out = np.zeros(shape)
        np.add.at(out, (rows, cols), vals)
        return out

    def check(self, problem, x, lam_rng):
        import numpy as np

        from opengams.solvers.nlsystem import CompiledNLSystem

        system = CompiledNLSystem(problem)
        x = np.array(x, dtype=float)
        self.assertTrue(np.all(system.hess_rows >= system.hess_cols))
        jac = self.dense(system, system.jac_rows, system.jac_cols, system.jacobian(x), (system.m, system.n))
        for i, eq in enumerate(system.rows):
            value, grad = eq.eval_residual(list(x))
            self.assertAlmostEqual(system.constraints(x)[i], value, places=11)
            np.testing.assert_allclose(jac[i], [grad.get(j, 0.0) for j in range(system.n)], atol=1e-10, rtol=1e-10)

        lam = np.array([lam_rng.uniform(-2, 2) for _ in range(system.m)])
        hess = self.dense(system, system.hess_rows, system.hess_cols, system.hessian(x, lam), (system.n, system.n))
        hess = hess + np.tril(hess, -1).T
        h = 1e-5

        def grad_lagrangian(point):
            j = self.dense(system, system.jac_rows, system.jac_cols, system.jacobian(point), (system.m, system.n))
            return lam @ j

        fd = np.array([(grad_lagrangian(x + h * e) - grad_lagrangian(x - h * e)) / (2 * h) for e in np.eye(system.n)])
        np.testing.assert_allclose(hess, fd, atol=2e-6, rtol=2e-6)
        return system

    def test_random_graphs(self):
        for seed in range(12):
            rng = random.Random(seed)
            with self.subTest(seed=seed):
                prob = random_problem(rng)
                self.check(prob, [rng.uniform(-1.5, 1.5) for _ in range(6)], rng)

    def test_smooth_function_second_derivatives(self):
        variables = [VariableIR(j, f"x{j}", ()) for j in range(2)]
        for name in ("ncpvupow", "ncpvusin"):
            node = NLSmoothMin(name, NLVar(0), NLVar(1), 1.0)
            eq = EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=node)
            prob = OptimizationProblem("m", ProblemType.CNS, ObjSense.MIN, "", -1, variables, [eq])
            for x in ((0.1, 0.4), (0.9, 0.2), (0.5, 0.5), (3.0, 0.0), (0.0, 3.0)):
                with self.subTest(name=name, x=x):
                    self.check(prob, x, random.Random(1))
        # In the smoothing region ncpvupow has d2f/dr2 = -3/(4 mu) (1 - z^2)
        from opengams.solvers.nlsystem import CompiledNLSystem

        node = NLSmoothMin("ncpvupow", NLVar(0), NLVar(1), 2.0)
        prob.equations = [EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=node)]
        system = CompiledNLSystem(prob)
        vals = dict(zip(zip(system.hess_rows.tolist(), system.hess_cols.tolist()), system.hessian([1.0, 0.0], [1.0])))
        self.assertAlmostEqual(vals[0, 0], -3 / 8 * 0.75, places=14)
        self.assertAlmostEqual(vals[1, 0], 3 / 8 * 0.75, places=14)

    def test_powers_at_zero_and_negative_base(self):
        eqs = [
            EquationIR(i, f"e{i}", (), EqSense.EQ, is_linear=False, nl_node=NLBinOp("**", NLVar(0), NLConst(p)))
            for i, p in enumerate((1.0, 2.0, 3.0))
        ]
        prob = OptimizationProblem("m", ProblemType.NLP, ObjSense.MIN, "x0", 0, [VariableIR(0, "x0", ())], eqs)
        for x in (0.0, -2.0):
            self.check(prob, [x], random.Random(3))

    def test_long_sum_is_sparse_and_separable(self):
        n = 3000
        root = NLUnaryOp("sqr", NLVar(0))
        for j in range(1, n):
            root = NLBinOp("-", root, NLUnaryOp("sqr", NLBinOp("-", NLVar(j), NLConst(1.0))))
        prob = OptimizationProblem(
            "m", ProblemType.QCP, ObjSense.MIN, "x0", 0, [VariableIR(j, f"x{j}", ()) for j in range(n)],
            [EquationIR(0, "e", (), EqSense.EQ, is_linear=False, nl_node=root)],
        )
        from opengams.solvers.nlsystem import CompiledNLSystem

        system = CompiledNLSystem(prob)
        self.assertEqual(len(system.jac_rows), n)
        self.assertEqual(len(system.hess_rows), n)  # diagonal only
        self.assertEqual(system.hessian([1.0] * n, [3.0]).tolist(), [6.0] + [-6.0] * (n - 1))

    def test_domain_error_yields_nonfinite_value(self):
        import numpy as np

        from opengams.solvers.nlsystem import CompiledNLSystem

        prob = instantiate("Variables z, x; Equation e; e.. z =e= log(x); Model m /all/; Solve m using NLP min z;")
        self.assertFalse(np.isfinite(CompiledNLSystem(prob).constraints([0.0, -1.0])[0]))


@unittest.skipUnless(HAS_IPOPT, "cyipopt not installed")
class TestIPOPT(unittest.TestCase):
    def test_cns(self):
        ctx = run(SQUARE + "Solve m using CNS; Scalars s, ss, ne, nv, it, sec; ss = m.solvestat; ne = m.numequ; nv = m.numvar; s = m.modelstat; it = m.iterusd; sec = m.resusd;")
        result = ctx.solves[0].result
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.SOLVED))
        self.assertAlmostEqual(ctx.vars["x"].level[()], 1.0, places=8)
        self.assertAlmostEqual(ctx.vars["y"].level[()], 2.0, places=8)
        self.assertEqual(ctx.params["s"].get(()), 16.0)
        self.assertEqual([ctx.params[k].get(()) for k in ("ss", "ne", "nv")], [1.0, 2.0, 2.0])
        self.assertEqual(ctx.params["it"].get(()), result.iterations)
        self.assertGreater(ctx.params["sec"].get(()), 0.0)
        self.assertIn("16 Solved", generate_listing(ctx))
        self.assertEqual(context_to_dict(ctx)["solves"][0]["objective_var"], "")

    def test_cns_with_fixed_variable_and_ncp_function(self):
        ctx = run("""
            Variables x, y; Equations e, f; y.fx = 4;
            e.. ncpvupow(x - 3, sigmoid(x) + y, 1e-6) =e= 0;
            Model m /e/; x.l = 1; Solve m using CNS;""")
        self.assertAlmostEqual(ctx.vars["x"].level[()], 3.0, places=5)

    def test_infeasible_cns_is_not_solved(self):
        ctx = run("Variable x; Equation e; e.. sqr(x) =e= -1; x.l = 2; Model m /all/; Solve m using CNS;")
        result = ctx.solves[0].result
        self.assertNotEqual(result.model_status, ModelStatus.SOLVED)
        self.assertFalse(result.has_feasible_solution)

    def test_matches_auglag_including_marginals(self):
        src = """
            Variables z, x, y; Equations obj, c1, c2;
            obj.. z =e= {sign}*(sqr(x - 3) + sqr(y - 2) + x*y/4);
            c1.. x + y =l= 3;  c2.. x - 2*y =g= -1;  y.up = 1.2;
            x.l = 1; y.l = 1; Model m /all/; Solve m using {ptype} {sense} z;"""
        for sign, sense, ptype in ((1, "minimizing", "NLP"), (-1, "maximizing", "QCP"), (1, "minimizing", "DNLP")):
            text = src.format(sign=sign, sense=sense, ptype=ptype)
            a, b = run(text, "ipopt"), run(text, "auglag")
            ra, rb = a.solves[0].result, b.solves[0].result
            self.assertEqual(ra.model_status, ModelStatus.LOCALLY_OPTIMAL, ra.message)
            self.assertAlmostEqual(ra.objective_value, rb.objective_value, places=5)
            for lhs, rhs in ((ra.primal, rb.primal), (ra.duals, rb.duals), (ra.reduced_costs, rb.reduced_costs),
                             (ra.equation_levels, rb.equation_levels)):
                self.assertEqual(len(lhs), len(rhs))
                for u, v in zip(lhs, rhs):
                    self.assertAlmostEqual(u, v, places=3)

    def test_limits_and_failures_are_not_certified(self):
        rosenbrock = """Variables z, x, y; Equation o; o.. z =e= 100*sqr(y - sqr(x)) + sqr(1 - x);
            x.l = -1.2; y.l = 1; Model m /all/; {opt} Solve m using NLP minimizing z;"""
        for opt, status in (("m.iterlim = 2;", SolveStatus.ITERATION_INTERRUPT), ("m.reslim = 0;", SolveStatus.RESOURCE_INTERRUPT)):
            result = run(rosenbrock.format(opt=opt), "ipopt").solves[0].result
            self.assertEqual(result.solve_status, status)
            self.assertFalse(result.has_feasible_solution)
        bad_start = "Variables z, x; Equation o; o.. z =e= x - log(x); x.l = -1; Model m /all/; Solve m using NLP min z;"
        self.assertFalse(run(bad_start, "ipopt").solves[0].result.has_feasible_solution)
        unbounded = "Variables z, x; Equation o; o.. z =e= -x; Model m /all/; Solve m using NLP min z;"
        self.assertFalse(run(unbounded, "ipopt").solves[0].result.has_feasible_solution)

    def test_bound_only_problem(self):
        prob = OptimizationProblem("m", ProblemType.NLP, ObjSense.MIN, "x", 0, [VariableIR(0, "x", (), lower=2.0)], [])
        self.assertAlmostEqual(SolverRegistry().solve(prob, "ipopt").objective_value, 2.0, places=6)

    def test_substitution_for_unavailable_solver_is_announced(self):
        with self.assertLogs("opengams.solvers.registry", "WARNING") as log:
            ctx = run("option cns = conopt4;" + SQUARE + "Solve m using CNS;")
        self.assertIn("conopt4", log.output[0])
        result = ctx.solves[0].result
        self.assertEqual(result.solver_name, "ipopt")
        self.assertIn("conopt4", result.message)
        with self.assertRaises(SolverError):
            run(SQUARE + "Solve m using CNS;", "conoptt")

    def test_large_models_select_ipopt(self):
        n = 600
        src = f"Set i /1*{n}/; Variables z, x(i); Equation o; o.. z =e= sum(i, sqr(x(i) - ord(i))); Model m /all/; "
        result = run(src + "Solve m using NLP minimizing z;").solves[0].result
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.LOCALLY_OPTIMAL))

    def test_python_api_cns(self):
        c = Container()
        x, y = Variable(c, "x"), Variable(c, "y")
        e1, e2 = Equation(c, "e1"), Equation(c, "e2")
        e1.define(x * x + y == 3)
        e2.define(x - y == -1)
        x.l[()] = 2.0
        model = Model(c, "m", problem="CNS")
        self.assertEqual(model.solve().model_status, ModelStatus.SOLVED)
        self.assertAlmostEqual(x.l[()], 1.0, places=8)
        self.assertEqual(run(model.to_gams()).solves[0].result.model_status, ModelStatus.SOLVED)
        with self.assertRaises(ModelError):
            Model(c, "bad", problem="CNS", objective=x).build_ir()


@unittest.skipUnless(KIT_DIR and HAS_IPOPT, "needs OPENGAMS_MANAGE_KIT_DIR and cyipopt")
class TestManageFixtures(unittest.TestCase):
    """MANAGE-WB scalar models. The data is not redistributable, so it is read from an external directory."""

    def solve_fixture(self, name):
        t0 = time.perf_counter()
        ctx = run(Path(KIT_DIR, "fixtures", name).read_text(encoding="utf-8"))
        self.assertLess(time.perf_counter() - t0, 60.0)
        return ctx.solves[-1]

    def test_qcp(self):
        record = self.solve_fixture("qcp.gms")
        self.assertEqual(record.result.model_status, ModelStatus.LOCALLY_OPTIMAL, record.result.message)
        self.assertLess(abs(record.result.objective_value / 0.0033987966 - 1.0), 1e-5)

    def test_cns(self):
        record = self.solve_fixture("cns.gms")
        self.assertEqual(record.result.model_status, ModelStatus.SOLVED, record.result.message)
        worst = max(abs(eq.eval_residual(record.result.primal)[0]) for eq in record.problem.equations)
        self.assertLess(worst, 1e-6)


if __name__ == "__main__":
    unittest.main()
