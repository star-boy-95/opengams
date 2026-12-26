"""Ordinary economic models in ordinary units: currency amounts, tiny marginal utilities, millions."""

from __future__ import annotations

import unittest

from opengams import run_gams
from opengams.ir import ModelStatus
from opengams.solvers.ipopt import IPOPTSolver

HAS_IPOPT = IPOPTSolver().is_available()

# Two periods of consumption out of lifetime income; c1 = budget / (1 + beta) with log utility
SAVING = """Positive Variables c1, c2; Variable u; Equations util, bud;
util.. u =e= log(c1) + 0.96*log(c2); bud.. c1 + c2/1.04 =e= 5e7;
c1.lo = 1; c2.lo = 1; c1.l = 2.5e7; c2.l = 2.5e7; Model m /all/; Solve m using nlp maximizing u;"""

# The same budget split over two goods with marginal utility c**-3, which is 1e-15 at these amounts
CURVED = """Positive Variables c1, c2; Variable u; Equations util, bud;
util.. u =e= c1**(-2)/(-2) + c2**(-2)/(-2); bud.. c1 + c2 =e= %(budget)s;
c1.lo = 100; c2.lo = 100; c1.l = %(budget)s*0.2; c2.l = %(budget)s*0.8; Model m /all/; Solve m using nlp maximizing u;"""

# A two-sector CGE with factor incomes in units of a million
CGE = """Set i / agr, man /, h / lab, cap /;
Table f0(h,i)
       agr  man
lab     40   20
cap     20   40 ;
Parameter x0(i), ff(h), alpha(i), beta(h,i), a(i), y0;
f0(h,i) = f0(h,i)*1e6; x0(i) = sum(h, f0(h,i)); ff(h) = sum(i, f0(h,i)); y0 = sum(h, ff(h));
alpha(i) = x0(i)/y0; beta(h,i) = f0(h,i)/x0(i); a(i) = x0(i)/prod(h, f0(h,i)**beta(h,i));
Positive Variables x(i), fd(h,i), px(i), pf(h), y; Variable dum;
Equations eqx(i), eqf(h,i), eqd(i), eqm(h), eqy, obj;
eqx(i).. x(i) =e= a(i)*prod(h, fd(h,i)**beta(h,i));
eqf(h,i).. pf(h)*fd(h,i) =e= beta(h,i)*px(i)*x(i);
eqd(i).. px(i)*x(i) =e= alpha(i)*y;
eqm(h)$(ord(h) > 1).. sum(i, fd(h,i)) =e= ff(h);
eqy.. y =e= sum(h, pf(h)*ff(h));
obj.. dum =e= 0;
x.l(i) = x0(i); fd.l(h,i) = f0(h,i); px.l(i) = 1; pf.l(h) = 1; y.l = y0;
x.lo(i) = 0.001; fd.lo(h,i) = 0.001; px.lo(i) = 0.001; pf.lo(h) = 0.001; pf.fx('lab') = 1;
ff('cap') = 1.1*ff('cap');
Model cge / eqx, eqf, eqd, eqm, eqy %(obj)s /;
Solve cge using %(how)s;"""


def solve(source, solver=None):
    context = run_gams(source, solver=solver)
    return context, context.solves[-1].result


def level(context, result, name):
    return next(result.primal[v.col] for v in context.solves[-1].problem.variables if v.full_name == name)


class BuiltinStoppingTests(unittest.TestCase):
    def test_tiny_marginal_utilities_do_not_pass_as_stationary(self):
        context, result = solve(SAVING, "auglag")
        if result.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(level(context, result, "c1"), 5e7 / 1.96, delta=1e3)
        else:
            self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)

    def test_slopes_below_the_flat_threshold_do_not_pass_as_stationary(self):
        _, result = solve(CURVED % {"budget": "1e6"}, "auglag")
        self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)


@unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
class IPOPTUnitTests(unittest.TestCase):
    def test_ipopt_is_the_default_for_small_models(self):
        context, result = solve(SAVING)
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.LOCALLY_OPTIMAL), result.message)
        self.assertAlmostEqual(level(context, result, "c1"), 5e7 / 1.96, delta=1.0)

    def test_tiny_objective(self):
        for budget in (1e5, 1e6):
            with self.subTest(budget=budget):
                context, result = solve(CURVED % {"budget": budget}, "ipopt")
                self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                for name in ("c1", "c2"):
                    self.assertAlmostEqual(level(context, result, name) / budget, 0.5, places=6)
                half = budget / 2
                self.assertAlmostEqual(result.objective_value / -(half**-2), 1.0, places=6)
                # GAMS marginals, in the model's own units: d(u)/d(budget) = c**-3
                self.assertAlmostEqual(result.duals[1] / half**-3, 1.0, places=5)

    def test_values_in_millions(self):
        for how, obj in (("cns", ""), ("nlp minimizing dum", ", obj")):
            with self.subTest(how=how):
                context, result = solve(CGE % {"how": how, "obj": obj}, "ipopt")
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(level(context, result, "x(agr)") / 61936810.0, 1.0, places=6)
                self.assertAlmostEqual(level(context, result, "pf(cap)"), 0.9090909, places=6)

    def test_counting_in_units_does_not_pass_an_inflection(self):
        # Unbounded below, with inflections at x = 2*pi*k, one of which the second solve runs into
        _, result = solve("Set i / 1*600 /; Variables x, w, z, y(i); Equation e; "
                          "e.. z =e= -0.1*sqr(x - sin(x)) + sqr(sin(w/0.0001)) + sum(i, sqr(y(i) - 0.5)); "
                          "y.l(i) = 0.5; Model m /all/; Solve m using nlp minimizing z;", "ipopt")
        self.assertFalse(result.is_optimal, result.message)


if __name__ == "__main__":
    unittest.main()
