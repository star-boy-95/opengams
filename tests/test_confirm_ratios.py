"""Numerical certificates for local minima after removing a common scale."""

from __future__ import annotations

import importlib.util
import unittest
from dataclasses import replace
from fractions import Fraction
from unittest import mock

from opengams.ir import ModelStatus, SolveResult, SolveStatus
from opengams.solvers import confirm, ratios, registry
from tests.test_confirm import instantiate


def fit(objective="sqr(x-1) + sqr(y-0.25)", extra="", ratio="(u*x-v*x)/(u+v)"):
    return instantiate(f"""Variables x, y, z, u, v, w, b; Equations obj, mix;
        obj.. z =e= {objective}; mix.. y =e= {ratio};
        u.lo = 1; v.lo = 1; u.up = 3; v.up = 3; {extra}
        Model m /all/; Solve m using NLP minimizing z;""")


def point(problem, x=1, y=0.25, u=2.5, v=1.5):
    values = {"x": x, "y": y, "u": u, "v": v, "z": 0, "w": 0}
    return SolveResult(
        "ipopt",
        SolveStatus.TERMINATED_BY_SOLVER,
        ModelStatus.INTERMEDIATE_NONOPTIMAL,
        primal=[values[var.symbol] for var in problem.variables],
        iterations=17,
    )


@unittest.skipUnless(importlib.util.find_spec("scipy"), "requires scipy")
class RatioTests(unittest.TestCase):
    def test_scale_is_free_until_opposite_bounds_bind(self):
        for target, u, v, x, y in ((0.25, 2.5, 1.5, 1, 0.25), (1, 3, 1, 1.2, 0.6)):
            problem = fit(f"sqr(x-1) + sqr(y-{target})")
            result = confirm.confirm_result(problem, point(problem, x + 1e-6, y, u, v), 0.1)
            self.assertIsNotNone(result)
            self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL)
            self.assertGreater(result.iterations, 17)
            self.assertAlmostEqual(result.objective_value, (x - 1) ** 2 + (y - target) ** 2)
            costs = {var.symbol: result.reduced_costs[var.col] for var in problem.variables}
            self.assertAlmostEqual(costs["v"], 0 if target == 0.25 else 0.36)
            self.assertAlmostEqual(costs["u"], 0 if target == 0.25 else -0.12)

    def test_a_dependency_must_hold_in_the_polynomial(self):
        problem = fit(extra="Equation twice; twice.. 2*y =e= (2*u*x-2*v*x)/(u+v);")
        self.assertIsNotNone(confirm.confirm_result(problem, point(problem), 0.1))
        # The two rows have identical derivatives but inconsistent constants.
        problem = fit(extra="Equation singular; singular.. y - 0.25*x =e= (u*x-v*x)/(u+v)-0.25*x+1e-4;")
        self.assertIsNone(confirm.confirm_result(problem, point(problem), 0.1))

    def test_a_small_slope_is_not_a_stationary_point(self):
        # A local step cap would miss a large gain on w. The root enclosure
        # instead needs a nonsingular system and a root within its radius.
        for bounds in ("", "w.lo=-1e12; w.up=1e12;"):
            problem = fit("sqr(x-1) + sqr(y-0.25) + 1e-8*w", bounds)
            self.assertIsNone(confirm.confirm_result(problem, point(problem), 0.1))
        for coefficient in ("1e-12", "1e-16"):
            problem = fit(f"sqr(x-1) + sqr(y-0.25) + {coefficient}*sqr(w-1e8)")
            result = confirm.confirm_result(problem, point(problem), 0.1)
            # At machine precision the estimated gap can be too large for
            # the integer check. A refusal is safe, a local step is not.
            if result is None:
                self.assertEqual(coefficient, "1e-16")
                continue
            self.assertEqual(result.primal[next(v.col for v in problem.variables if v.symbol == "w")], 1e8)
            self.assertEqual(result.objective_value, 0)

    def test_a_small_row_can_suggest_an_inactive_inequality(self):
        problem = fit(extra="Equation small; small.. 1e-4*y =g= 2.4e-5;")
        # A first attempt at y = 0.24 has a negative multiplier. The second
        # attempt must certify strict slack and charge both sets of iterations.
        result = confirm.confirm_result(problem, point(problem, x=1.001), 0.1)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result.primal[next(v.col for v in problem.variables if v.symbol == "y")], 0.25)
        self.assertGreater(result.iterations, 18)
        limited = replace(problem, options={"iterlim": 20})
        refused = point(limited, x=1.001)
        self.assertIsNone(confirm.confirm_result(limited, refused, 0.1))
        self.assertEqual(refused.iterations, 18)

    def test_saddles_and_singular_or_undefined_rows(self):
        for objective in ("sqr(x)+sqr(y)", "sqr(x)+sqr(y-1)", "sqr(x)+sqr(y-1e-9)"):
            problem = fit(objective)
            self.assertIsNone(confirm.confirm_result(problem, point(problem, 0, 0, 2, 2), 0.1))
        for extra in (
            "Equation bad; bad.. log(-x) =l= inf;",
            "Equation bad; bad.. abs(x-1) =e= 0;",
            "Equation bad; bad.. min(x,1) =e= 1;",
            "Equation bad; bad.. max(x,1) =e= 1;",
            "Equation bad; bad.. x =e= 2; Equation fixed; fixed.. x =e= 1;",
        ):
            problem = fit(extra=extra)
            self.assertIsNone(confirm.confirm_result(problem, point(problem), 0.1))

    def test_rounding_inside_the_jacobian_and_hessian(self):
        import numpy as np

        # On the two free coordinates x and t=(u-v)/(u+v) the objective is
        # x^2 + (k*x*t-1)^2 + t^2. The origin is a minimum for k < 1 and
        # a saddle for k > 1, even when the small term in k rounds away.
        for sign, minimum in (("-", True), ("+", False)):
            problem = fit(
                "sqr(x)+sqr(y-1)+sqr(w)",
                "Equations link,one; link.. w=e=(u*b-v*b)/(u+v); one.. b=e=1; b.l=1;",
                f"(u*x-v*x {sign} 1e-17*(u*x-v*x))/(u+v)",
            )
            values = {"u": 2, "v": 2, "b": 1, "z": 1}
            refused = SolveResult(
                "ipopt",
                SolveStatus.TERMINATED_BY_SOLVER,
                ModelStatus.INTERMEDIATE_NONOPTIMAL,
                primal=[values.get(v.symbol, 0) for v in problem.variables],
            )
            # Supply the same optimistic gap in both cases. The integer pivots must distinguish them.
            with mock.patch("numpy.linalg.eigvalsh", return_value=np.array([1e-19])) as estimate:
                result = confirm.confirm_result(problem, refused, 0.1)
                estimate.assert_called_once()
            self.assertEqual(result is not None, minimum)
        with self.assertRaises(confirm._Unproven):
            ratios._positive(
                [[Fraction(10**16), Fraction(10**16)], [Fraction(10**16), Fraction(10**16) - Fraction(1, 100)]],
                1,
                Fraction(1, 10**9),
                2,
                float("inf"),
            )

    def test_no_proof_past_a_limit_or_after_an_error(self):
        problem = fit()
        for options in ({"reslim": 0.1}, {"iterlim": 0}, {"ipopt_options": {"max_iter": 0}}):
            self.assertIsNone(confirm.confirm_result(replace(problem, options=options), point(problem), 0.1))
        with mock.patch.object(ratios, "_positive", side_effect=RuntimeError):
            refused = point(problem, x=1.001)
            self.assertIsNone(confirm.confirm_result(problem, refused, 0.1))
            self.assertGreater(refused.iterations, 17)
        with (
            mock.patch.object(ratios, "_positive", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            confirm.confirm_result(problem, point(problem), 0.1)

    def test_registry_rechecks_the_original_equations(self):
        problem = fit()
        solvers = registry.DEFAULT_REGISTRY
        with mock.patch.object(registry.IPOPTSolver, "is_available", return_value=True):
            refused = point(problem, x=1.001)
            answer = solvers._confirm(problem, "ipopt", refused, 0.1)
            self.assertTrue(answer.is_optimal)
            self.assertGreaterEqual(answer.solve_time, 0.1)
            with mock.patch.object(registry, "misjudged_rows", side_effect=ValueError):
                self.assertIs(solvers._confirm(problem, "ipopt", refused, 0.1), refused)
