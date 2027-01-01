"""Ordinary economic models in ordinary units: currency amounts, tiny marginal utilities, millions."""

from __future__ import annotations

import math
import time
import unittest

from dataclasses import replace
from importlib.util import find_spec
from unittest.mock import patch

from opengams import _backend, run_gams
from opengams.errors import SolverError
from opengams.ir import ModelStatus, SolveResult, SolveStatus, _solves_square, misjudged_rows
from opengams.solvers import ipopt, registry
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.mcp import SemismoothMCPSolver
from opengams.solvers.nlp import AugmentedLagrangianNLPSolver

HAS_IPOPT = IPOPTSolver().is_available()
RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here

# Two periods of consumption out of lifetime income; c1 = budget / (1 + beta) with log utility
SAVING = """Positive Variables c1, c2; Variable u; Equations util, bud;
util.. u =e= log(c1) + 0.96*log(c2); bud.. c1 + c2/1.04 =e= 5e7;
c1.lo = 1; c2.lo = 1; c1.l = 2.5e7; c2.l = 2.5e7; Model m /all/; Solve m using nlp maximizing u;"""

# The same budget split over two goods with marginal utility c**-3, which is 1e-15 at these amounts
CURVED = """Positive Variables c1, c2; Variable u; Equations util, bud;
util.. u =e= c1**(-2)/(-2) + c2**(-2)/(-2); bud.. c1 + c2 =e= %(budget)s;
c1.lo = 100; c2.lo = 100; c1.l = %(budget)s*0.2; c2.l = %(budget)s*0.8; Model m /all/; Solve m using nlp maximizing u;"""

# The same with a term that is fixed, and larger than all others
FIXED_TERM = """Positive Variables c1, c2; Variables u, k; Equations util, bud; k.fx = 1;
util.. u =e= k + c1**(-2)/(-2) + c2**(-2)/(-2); bud.. c1 + c2 =e= 1e6;
c1.lo = 100; c2.lo = 100; c1.l = 2e5; c2.l = 8e5; Model m /all/; Solve m using nlp maximizing u;"""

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

# A social accounting matrix balanced by least squares
SAM = """Set i / a, b, c /; Alias (i, j);
Table s0(i,j)
     a    b    c
a  226  370  839
b  846  528  850
c  872  679  600;
Positive Variable s(i,j); Variable z; Equations obj, bal(i), tot;
obj.. z =e= %(sign)s*sum((i,j), sqr(s(i,j) - s0(i,j)));
bal(i)$(ord(i) < 3).. sum(j, s(i,j)) =e= sum(j, s(j,i));
tot.. sum((i,j), s(i,j)) =e= 1.1*sum((i,j), s0(i,j));
s.l(i,j) = s0(i,j); s.up('a','a') = %(cap)s;
Model m /all/; Solve m using nlp %(sense)s z;"""


def solve(source, solver=None):
    context = run_gams(source, solver=solver)
    return context, context.solves[-1].result


def level(context, result, name):
    return next(result.primal[v.col] for v in context.solves[-1].problem.variables if v.full_name == name)


class ScaledLPTests(unittest.TestCase):
    # Capacity planning with a large penalty for unmet demand.
    source = """Set s / 1*5 /;  Set t / 1*2 /;  Set p / b, m, o /;
Parameters pw(s) / 1 0.1, 2 0.2, 3 0.4, 4 0.2, 5 0.1 /, d(s) / 1 700, 2 850, 3 1000, 4 1150, 5 1400 /,
  ic(p) / b 150000, m 98000, o 54000 /, vc(p) / b 39, m 46, o 68 /, h(t), l(t);
h(t) = 8760/card(t);  l(t) = 1.1 - ord(t)/card(t)*0.6;
Positive Variables cap(p), g(p,s,t), sh(s,t), u(s);  Variables cost(s), v, z;
Equations o, c(s), b(s,t), k(p,s,t), e(s);
o.. z =e= 0.5*sum(s, pw(s)*cost(s)) + (1.0001 - 0.5)*(v + 10*sum(s, pw(s)*u(s)));
c(s).. cost(s) =e= sum(p, ic(p)*cap(p)) + sum((p,t), vc(p)*h(t)*g(p,s,t)) + sum(t, 12240*h(t)*sh(s,t));
b(s,t).. sum(p, g(p,s,t)) + sh(s,t) =e= d(s)*l(t);
k(p,s,t).. g(p,s,t) =l= cap(p);
e(s).. u(s) =g= cost(s) - v;
Model m / all /;
solve m using lp minimizing z;"""

    def test_retry_after_failed_simplex_check(self):
        record = run_gams(self.source, solver="simplex").solves[0]
        if RUST:  # its simplex solves this model at once
            self.assertEqual(record.result.model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(record.result.objective_value, 421225499.36, places=2)
            return
        self.assertEqual(record.result.model_status, ModelStatus.INTERMEDIATE_INFEASIBLE)
        solvers = registry.SolverRegistry()
        highs = solvers._solvers["highs"]
        if not highs.is_available():
            self.assertEqual(solvers.solve(record.problem).solver_name, "simplex")
            return
        with patch.object(highs, "solve", wraps=highs.solve) as retry:
            result = solvers.solve(record.problem)
        self.assertEqual(result.model_status, ModelStatus.OPTIMAL)
        self.assertAlmostEqual(result.objective_value, 421225499.36, places=2)
        left = retry.call_args.args[0].options
        self.assertLess(left["reslim"], record.problem.options.get("reslim", 60))
        self.assertEqual(left["iterlim"], record.problem.options.get("iterlim", 100000) - record.result.iterations)

    def test_retry_needs_remaining_budget(self):
        record = run_gams(self.source, solver="simplex").solves[0]
        solvers = registry.SolverRegistry()
        with patch.object(registry.HiGHSSolver, "is_available", return_value=True), \
                patch.object(registry.HiGHSSolver, "solve", side_effect=AssertionError), \
                patch.object(ipopt.SolveTimer, "remaining", return_value=None):
            self.assertEqual(solvers.solve(record.problem).solver_name, "simplex")


class BuiltinStoppingTests(unittest.TestCase):
    def test_rounding_to_an_asymptote_is_not_a_finite_optimum(self):
        for sense, sign in (("min", "-"), ("max", "")):
            _, result = solve(f"Positive Variable x; Variable z; Equation o; o..z=e={sign}(x/(1+x)); "
                              f"option iterlim=200; Model m/all/; Solve m using nlp {sense} z;", "auglag")
            self.assertFalse(result.is_optimal)

    def test_descent_at_a_kink_is_independent_of_the_offset(self):
        for offset in (0, 1, 1e14):
            for factor in (1, 4):
                _, r = solve(f"Variables x,y,w,z; Equations o,g; o.. z=e={offset}+sqr(w)+sqr(y)-max(0,{factor}*w*y); "
                             "g.. x+y=e=0; w.lo=-1; w.up=1; y.lo=-1; y.up=1; option iterlim=200; "
                             "Model m /all/; Solve m using dnlp min z;", "auglag")
                self.assertTrue(r.is_optimal if factor == 1 else not r.is_optimal or abs(r.objective_value - offset + 2) < 1e-6, r.message)

    def test_fallback_checks_the_backend_that_returned_the_point(self):
        for kind, backend in (("nlp", registry.SCIPSolver), ("qcp", registry.ClarabelSolver)):
            with (patch.object(IPOPTSolver, "is_available", return_value=False),
                  patch.object(registry.SCIPSolver, "is_available", return_value=kind == "nlp"),
                  patch.object(registry.ClarabelSolver, "is_available", return_value=True),
                  patch.object(backend, "solve", side_effect=SolverError("not supported"))):
                for factor in (1, 4):
                    _, r = solve(f"Set i /1*499/; Variables x,y,w,z; Equations o,g(i); "
                                 f"o.. z=e=sqr(w)+sqr(y)-max(0,{factor}*w*y); g(i).. x+y=e=0; "
                                 "w.lo=-1; w.up=1; y.lo=-1; y.up=1; option iterlim=200; "
                                 f"Model m /all/; Solve m using {kind} min z;")
                    self.assertEqual(r.solver_name, "auglag")
                    self.assertTrue(r.is_optimal if factor == 1 else not r.is_optimal or abs(r.objective_value + 2) < 1e-6, r.message)

    def test_saddle_that_mixes_variables(self):
        """The objective falls along x1 = x2 only, or x1 = x2 = x3. Also in the last case, but not with less weight."""
        for n, term, row, is_saddle in (
            (17, "3*x('i1')*x('i2')", "", True), (40, "3*x('i33')*x('i34')", "", True), (17, "2*x('i1')*x('i2')", "", False),
            (17, "1.5*(x('i1')*x('i2') + x('i2')*x('i3') + x('i1')*x('i3'))", "", True), (64, "x('i1')*x('i2')", "", False),
            (20, "3*x('i1')*x('i2')", "g.. sum(i, x(i)) =e= 0;", True), (20, "x('i1')*x('i2')", "g.. sum(i, x(i)) =e= 0;", False),
            # The row keeps x1 + x2 at 0, so that it does not fall. At their bound 0, both can still rise together
            (17, "1e6*sqr(x('i1') + x('i2'))", "g.. x('i1') + x('i2') =e= 0;", False),
            (17, "3*x('i1')*x('i2')", "x.lo(i) = 0;", True), (17, "x('i1')*x('i2')", "x.lo(i) = 0;", False), (17, "-3*x('i1')*x('i2')", "x.lo(i) = 0;", False),
        ):
            with self.subTest(n=n, term=term, row=row):
                _, r = solve(f"Set i /i1*i{n}/; Variables x(i), z; Equations f{', g' if 'g..' in row else ''}; x.lo(i) = -1; x.up(i) = 1; f.. z =e= sum(i, sqr(x(i))) - {term}; "
                             f"{row} Model m /all/; Solve m using nlp min z;", "auglag")
                if is_saddle:
                    self.assertFalse(r.is_optimal and r.objective_value > -0.1, r.message)
                else:
                    self.assertTrue(r.is_optimal and abs(r.objective_value) < 1e-9, r.message)

    def test_saddle_that_is_flat(self):
        """All second derivatives are 0. Along x1 = x2 the objective still falls, unless the last factor is small."""
        for factor, is_saddle, rest in ((3, True, ""), (1, False, ""), (3, True, "sum(i$(ord(i) > 2), sqr(x(i))) + "),
                                        (1, False, "sum(i$(ord(i) > 2), sqr(x(i))) + ")):  # beside others that are not flat
            _, r = solve(f"Set i /i1*i17/; Variables x(i), z; Equations f; f.. z =e= {rest}sum(i, power(x(i), 4)) - "
                         f"{factor}*sqr(x('i1'))*sqr(x('i2')); x.lo(i) = -1; x.up(i) = 1; Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertAlmostEqual(r.objective_value, -1.0 if is_saddle else 0.0, places=6, msg=r.message)
            self.assertTrue(r.is_optimal, r.message)

    def test_coefficient_that_almost_cancels(self):
        """1e6*(sqrt(2)*sqrt(2) - 2 + 1e-16) is 1e-10, not 5.4e-10 as in floats. So x = 1 is feasible and best."""
        for kind, objective in (("qcp", "x + 0.01*sqr(x)"), ("nlp", "x + 0.01*exp(-x)")):
            for rest, scale, right in (("1e-16", "1e6", "1e-10"), ("1e-16", "1e9", "1e-7"), ("1e-6", "1", "1e-6")):
                for low in (0, 0.5):
                    for solver in ("auglag", "ipopt") if HAS_IPOPT else ("auglag",):
                        with self.subTest(objective=objective, rest=rest, scale=scale, low=low, solver=solver):
                            context, r = solve(f"Positive Variables x, y; Variable z; x.lo = {low}; x.up = 1; Equations f, g; f.. z =e= {objective}; "
                                         f"g.. {scale}*(sqrt(2)*sqrt(2) - 2 + {rest})*x + y =l= {right}; Model m /all/; "
                                         f"Solve m using {kind} max z;", solver)
                            self.assertTrue(r.is_optimal or rest == "1e-16", r.message)
                            self.assertNotEqual(r.model_status, ModelStatus.LOCALLY_INFEASIBLE, r.message)
                            if r.is_optimal:
                                self.assertAlmostEqual(level(context, r, "x"), 1.0, places=5, msg=r.message)

    def test_constant_that_almost_cancels(self):
        """The right side is 1e-10, not 4.4e-10 as in floats, which lets x be 4.4 instead of 1. A constant in z is no size."""
        for row, offset, upper in (("1e-10*x + y =l= 1e6*(sqrt(2)*sqrt(2) - 2 + 1e-16)", "", 10), ("x + y =l= 1", "1e10 + ", 10),
                                   ("1e6*(sqrt(2)*sqrt(2) - 2 + 1e-16)*x + y =l= 1e-10", "1e10 + ", 1)):
            _, r = solve(f"Positive Variables x, y; Variable z; x.up = {upper}; Equations f, g; f.. z =e= {offset}x + 0.01*sqr(x); g.. {row}; "
                         "Model m /all/; Solve m using qcp max z;", "ipopt" if HAS_IPOPT else "auglag")
            if row == "x + y =l= 1":
                self.assertTrue(r.is_optimal, r.message)
            # x = 10 is within the tolerance of the first row, as in any solver, and 4.4 only within that of floats
            self.assertFalse(r.is_optimal and min(abs(r.objective_value - float(offset[:-3] or 0) - z) for z in (1.01, 11)) > 1e-3, r.message)

    def test_unbounded_needs_a_feasible_point(self):
        """x**2 <= -5e-7 has no solution, although x = 0 is within the tolerance."""
        for constant, status in (("+ 5e-7", None), ("- 1", ModelStatus.UNBOUNDED), ("- 0", ModelStatus.UNBOUNDED), ("+ 9999*sqr(x) + 5e-7", None)):
            for solver in ("auglag", None):
                _, r = solve(f"Variables x, y, z; Equations o, c; o.. z =e= y; c.. sqr(x) {constant} =l= 0; Model m /all/; "
                             "Solve m using nlp min z;", solver)
                if status:
                    self.assertEqual(r.model_status, status, r.message)
                else:
                    self.assertNotEqual(r.model_status, ModelStatus.UNBOUNDED, r.message)

    def test_local_minimum_before_a_barrier(self):
        for sign in (1, -1):
            _, r = solve(f"Variables x,y,z; Equations o,g; o.. z=e={sign}*sqr(x-10000)*(1-2*(x-10000)); "
                         "g.. x+2*y=e=10000; x.l=10000; x.lo=10000; x.up=10005; option iterlim=100; "
                         "Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertEqual(r.is_optimal and r.objective_value == 0, sign == 1, r.message)

    def test_descent_persists_in_flat_valleys(self):
        for expression in ("sqr(x)*(sqr(0.3*y-x)-0.05*sqr(x))+power(x,10)+power(y,10)",
                           "sqr(x)*(sqr(0.3*y-x)-0.05*sqr(x))+power(x,6)+0.1*power(y,6)",
                           "0.01*(sqr(y-power(x,4))-0.01*power(x,6)+0.01*power(x,12)+0.01*power(y,12))",
                           "0.001*(cos(x)-1+0.5*sqr(0.5*x))+power(x,4)",
                           "-(cos(x)-1+0.5*sqr(x))+power(x,6)+power(y,6)+0.1*power(w,6)"):
            _, r = solve(f"Variables x,y,w,z; Equation o; o.. z=e={expression}; "
                         "Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertFalse(r.is_optimal and r.objective_value == 0, r.message)

    def test_flat_direction_with_negligible_gain(self):
        for expression in ("-0.001*(cos(x)-1+0.5*sqr(x))+power(x,6)+power(y,6)+0.1*power(w,6)",
                           "sqr(x-1)+power(y,12)"):
            _, r = solve(f"Variables x,y,w,z; Equation o; o..z=e={expression}; "
                         "Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)

    def test_almost_equal_costs_on_a_linear_balance(self):
        for rel in ("=e=", "=g="):
            ctx, r = solve(f"Variables x,y,z; Equations o,c; o..z=e=1e-8*(x+y+1e-6*sqr(x)); c..x+y{rel}100; "
                           "x.l=0;y.l=100;x.lo=0;y.lo=0;option iterlim=500; Model m/all/; Solve m using nlp min z;", "auglag")
            if r.is_optimal:
                self.assertAlmostEqual(level(ctx, r, "x"), 0)
                self.assertAlmostEqual(level(ctx, r, "y"), 100)

    def test_flat_objective_on_a_curved_constraint(self):
        ctx, r = solve("Variables x,y,z; Equations o,g; o.. z=e=1e-5*(power(x+2,4)+sqr(y+2)); "
                       "g..sqr(x+2)+y=e=-2; Model m/all/; Solve m using nlp min z;", "auglag")
        p = ctx.solves[-1].problem
        for dx in (0.001, -0.001):
            candidate = replace(r, primal=[2e-5*dx**4, dx-2, -2-dx**2])
            self.assertFalse(registry._stationary(p, candidate))

    def test_joint_descent_on_a_curved_balance(self):
        for sense, sign in (("min", ""), ("max", "-")):
            ctx, r = solve(f"Positive Variables x,y; Variable z; Equations o,b; o..z=e={sign}0.0003*(x+y); "
                           "b..x+y-2.5e-8*sqr(x-y)=g=2000; x.l=1800.032; y.l=200.032; "
                           f"option iterlim=250; Model m/all/; Solve m using nlp {sense} z;", "auglag")
            p = ctx.solves[-1].problem
            cost = 0.0003 if sense == "min" else -0.0003
            for x, y in ((1800.032, 200.032), (200.032, 1800.032), (1000, 1000)):
                point = replace(r, primal=[cost*(x+y), x, y])
                self.assertEqual(registry._stationary(p, point, math.inf), x == y)
            if r.is_optimal:
                self.assertAlmostEqual(level(ctx, r, "x"), 1000, delta=0.1)
                self.assertAlmostEqual(level(ctx, r, "y"), 1000, delta=0.1)

    def test_joint_descent_restores_linked_balances(self):
        ctx, r = solve("Positive Variables x,y; Variables z,d; Equations o,b,h; o..z=e=0.00015*(x+y); "
                       "b..x+y-1e-8*sqr(d)=g=200; h..d=e=x-y; x.up=100; x.l=100; y.l=100; "
                       "Model m/all/; Solve m using nlp min z;", "auglag")
        p = ctx.solves[-1].problem
        # A slightly infeasible allocation can match the cost of the true optimum.
        x, y = 74, 126
        point = replace(r, primal=[0.00015*(x+y), x, y, x-y])
        self.assertTrue(registry._stationary(p, point))
        self.assertFalse(registry._stationary(p, point, math.inf))

    def test_slack_caps_and_priced_bounds_cannot_mask_joint_descent(self):
        for q, cost, supply, cap in (
            (1000, "0.0003*(x+y)", "", "h..x+y=l=2000.064;"),
            (1000000, "0.0003*(x+y+w)", "", ""),
            (1000, "0.0003*(x+y)+1e5*w", "+w", ""),
        ):
            p = run_gams(f"Positive Variables x,y,w; Variable z; Equations o,b{',h' if cap else ''}; o..z=e={cost}; "
                         f"b..x+y-{2.5e-5/q}*sqr(x-y){supply}=g={2*q}; {cap} "
                         f"x.l={1.800032*q};y.l={0.200032*q}; option iterlim=250; "
                         "Model m/all/;Solve m using nlp min z;", check_only=True).solves[-1].problem
            x = [v.initial for v in p.variables]
            x[0] = registry._objective(p, x)
            first = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.INTERMEDIATE_NONOPTIMAL, x[0], x)
            self.assertTrue(registry._stationary(p, replace(first)))
            self.assertFalse(registry._stationary(p, replace(first), math.inf))
            # Even if the probe misses the direction, confirmation must catch it.
            solvers = registry.SolverRegistry()
            with (patch.object(registry, "_passes_joint_check", return_value=True),
                  patch.object(solvers, "_confirm_refinement", wraps=solvers._confirm_refinement) as confirm):
                r = solvers._refine(p, first, ipopt.SolveTimer())
            confirm.assert_called_once()
            if r.is_optimal:
                self.assertAlmostEqual(r.objective_value, 0.0006*q, delta=1e-6*max(1, 0.0006*q))

    def test_confirmation_cannot_move_back_to_a_saddle_at_the_same_cost(self):
        context, r = solve("Positive Variables x,y; Variables z,w,v,t; Equations o,b,h; "
                           "o..z=e=0.0003*x+sqr(v)+sqr(w)-4*w*v+0.1*sqr(t)+10*y*sqr(t); "
                           "b..x=g=1; h..t=e=v+w; x.l=1; w.lo=-1;w.up=1;v.lo=-1;v.up=1;y.up=1; "
                           "option nlp=auglag,iterlim=250; Model m/all/; Solve m using nlp min z;")
        if r.is_optimal and abs(level(context, r, "v")) < 1e-6:
            # Along v=w=s, t=2s the quadratic coefficient is 40*y - 1.6.
            self.assertGreater(level(context, r, "y"), 0.04)
        p = context.solves[-1].problem
        x = [v.initial for v in p.variables]
        x[p.objective_col] = 0.0003
        point = replace(r, primal=x, duals=[1, 0.0003, 0])
        self.assertFalse(registry._passes_curvature(p, point))
        other = replace(point, solver_name="auglag", primal=x[:], model_status=ModelStatus.LOCALLY_OPTIMAL,
                        solve_status=SolveStatus.NORMAL_COMPLETION, iterations=1)
        other.primal[next(v.col for v in p.variables if v.symbol == "y")] = 0.5
        # The quadratic in v,w is now positive, but y is still flat.
        self.assertFalse(registry._passes_curvature(p, other))
        with patch.object(AugmentedLagrangianNLPSolver, "solve", return_value=other):
            confirmed = registry.SolverRegistry()._confirm_refinement(p, IPOPTSolver(), point, ipopt.SolveTimer())
        self.assertIs(confirmed, other)

    def assert_refused_or_exact(self, r, optimum=None):
        """No claim, except for the true optimum where there is one"""
        if optimum is not None and r.is_optimal:
            self.assertAlmostEqual(r.objective_value, optimum, places=9, msg=r.message)
        else:
            self.assertEqual(r.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, r.message)

    def test_confirmation_preserves_refusal_on_flat_directions(self):
        # At v=s, w=s², t=s³, x=1+s⁶ and y=t/2 the first objective falls by 0.2497*s⁶.
        # With sqr(t) nothing is below 0.0003, at x=1 and y=t=0.
        for cost, links in (("sqr(y)-y*t", "h..t=e=v*w; g..w=e=sqr(v);"),
                            ("sqr(y)+sqr(t)", "h..t=e=v*w; g..w=e=sqr(v);"),
                            ("sqr(y)+sqr(t)", "h..t=e=0; g..w=e=v;")):
            with self.subTest(cost=cost, links=links):
                _, r = solve("Positive Variable x; Variables z,y,t,v,w; Equations o,b,h,g; "
                             f"o..z=e=0.0003*x+{cost}; b..x=g=1+sqr(t); {links} "
                             "x.l=1; v.lo=-1; v.up=1; option nlp=auglag,iterlim=180; "
                             "Model m/all/; Solve m using nlp min z;")
                self.assert_refused_or_exact(r, 0.0003 if "sqr(t)" in cost else None)

    def test_rows_with_slack_do_not_hide_a_flat_direction(self):
        # As above: both rows leave v a slack of 10, which is little next to q but not for v.
        # The curved rows leave x a slack of 0.1 or 0.001. Their small marginals must not count as curvature in v.
        for slack in ("d..q-v=g=99999990; c..q+v=g=99999990;", "d..-v=g=-10; c..v=g=-10;",
                      "c..q/100+x=g=1000000.9+0.01*sqr(v); d..q=g=0;", "c..x=g=0.9+0.01*sqr(v); d..q=g=0;",
                      "c..1e-5*(q/100+x)=g=10.00000999+1e-10*sqr(v); d..q=g=0;",
                      "c..q/100+x=g=1000000.999+1e-5*sqr(v); d..q=g=0;", "c..x=g=0.9999995+1e-6*sqr(v); d..q=g=0;",
                      "c..1e-5*(q/100+x)=g=10.000009999995+1e-11*sqr(v); d..q=g=0;"):
            for cost in ("-y*t", "+sqr(t)"):
                with self.subTest(slack=slack, cost=cost):
                    _, r = solve("Positive Variable x; Variables z,y,t,v,w,q; Equations o,b,h,g,c,d; "
                                 f"o..z=e=0.0003*x+sqr(y){cost}; b..x=g=1+sqr(t); h..t=e=v*w; g..w=e=sqr(v); {slack} "
                                 "q.fx=100000000; x.l=1; v.lo=-1; v.up=1; option nlp=auglag,iterlim=180; "
                                 "Model m/all/; Solve m using nlp min z;")
                    self.assert_refused_or_exact(r, 0.0003 if "sqr(t)" in cost else None)

    def test_a_nearly_tight_row_does_not_hide_a_descent(self):
        # Within the slack of 5e-7, v can move by 0.007, and the objective falls
        _, r = solve("Positive Variable x; Variables z,y,v; Equations o,b,c; o..z=e=0.0003*x+sqr(y)-1e-6*sqr(v); b..x=g=1; "
                     "c..x=g=0.9999995+0.01*sqr(v); x.l=1; v.lo=-1; v.up=1; option nlp=auglag,iterlim=180; "
                     "Model m/all/; Solve m using nlp min z;")
        self.assertFalse(r.is_optimal and r.objective_value > 0.00029, r.message)

    def test_an_idle_row_next_to_a_binding_one_gives_no_curvature(self):
        # With v=s, w=s², t=s³, x=1+s⁶ and y=t/2 the objective falls by 0.2497*s⁶, within the slack of 9e-13 and 7e-6
        for idle in ("c..x=g=0.9999999999991+1e-8*sqr(v); e..q=e=0;",
                     "c..x=g=0.9999999999991+1e-8*sqr(v); e..x=g=0.9999999999992+1e-8*sqr(v)+0*q;",
                     "c..1e-5*(q+x)=g=200000.00000999993+1e-10*sqr(v); e..q=e=2e10; q.l=2e10;",
                     "c..q+x=g=200000000000.99994+1e-5*sqr(v); e..q=e=2e11; q.l=2e11;",
                     "c..q+x=g=200000000000.99994+1e-5*sqr(v); e..q+y=e=2e11+y; q.l=2e11;",
                     "c..q+x=g=q+0.999999999999+1e-8*sqr(v); e..x=g=0; q.fx=1000000;",
                     "c..q+x=g=q+0.999999999999+1e-8*sqr(v); e..x=g=0; q.fx=100000;",
                     "c..1e-5*(q+x)=g=1e-5*(q+0.9999999999997)+1e-10*sqr(v); e..x=g=0; q.fx=100000;"):
            with self.subTest(idle=idle):
                _, r = solve("Positive Variable x; Variables z,y,t,v,w,q; Equations o,b,h,g,c,e; "
                             f"o..z=e=0.0003*x+sqr(y)-y*t; b..x=g=1+sqr(t); h..t=e=v*w; g..w=e=sqr(v); {idle} "
                             "x.l=1; v.lo=-1; v.up=1; option nlp=auglag,iterlim=180; Model m/all/; Solve m using nlp min z;")
                self.assertNotIn("after refinement", r.message)  # auglag itself takes the point with two such rows

    @unittest.skipUnless(HAS_IPOPT, "requires IPOPT")
    def test_an_idle_row_next_to_a_binding_equation_gives_no_curvature(self):
        # With v=s, w=s², t=s³, y=t/2 and x=u=1+s⁶/2 the objective falls by 0.2497*s⁶
        for idle in ("c..x+u=g=1.9999999999995+1e-8*sqr(v); e..x=g=0;",
                     "c..x+u=g=1.9999999999995+1e-8*sqr(v); e..x+u=g=1.9999999999995+1e-8*sqr(v);",
                     "c..x+u=g=1.9999999999997+1e-8*sqr(v); e..x+u=g=1.9999999999992+1e-8*sqr(v);"):
            with self.subTest(idle=idle):
                _, r = solve("Positive Variables x,u; Variables z,y,t,v,w; Equations o,b,h,g,c,e; "
                             "o..z=e=1e16+0.0003*(x+u)+sqr(x-u)+sqr(y)-y*t; b..x+u=e=2+sqr(t); h..t=e=v*w; g..w=e=sqr(v); "
                             f"{idle} x.l=1; u.l=1; v.lo=-1; v.up=1; option nlp=ipopt; Model m/all/; Solve m using nlp min z;")
                self.assertFalse(r.is_optimal, r.message)

    def test_a_variable_at_its_bound_does_not_set_the_scale(self):
        p = run_gams("Variables x,q,v,t,w,y,z; Equations o,b,h,g,c; q.lo=10; o..z=e=0.0003*x+0.01*q+sqr(y)-y*t; b..x=g=1+sqr(t); "
                     "h..t=e=v*w; g..w=e=sqr(v); c..x+100*q=g=1000.9999999999995+1e-8*sqr(v); Model m/all/; "
                     "Solve m using nlp min z;", check_only=True).solves[-1].problem
        at = {"x": 1 + 1e-13, "q": 10.0}
        point = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 0.1003,
                            [at.get(v.symbol, 0.0) for v in p.variables], duals=[1.0, 0.00015, 0.0, 0.0, 0.00015])
        self.assertFalse(registry._passes_curvature(p, point))

    def test_the_curvature_check_ends_with_the_time_limit(self):
        p = run_gams("Set i /1*250/; Variables x,v,z; Equations o,b,c(i); o..z=e=x+sqr(v); b..x=g=1; c(i)..x=g=1-1e-13*ord(i)/250; "
                     "Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
        at = {"x": 1.0, "v": 0.0, "z": 1.0}
        point = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 1,
                            [at[v.symbol] for v in p.variables], duals=[1.0, 1.0] + [0.0] * 250)
        self.assertTrue(registry._passes_curvature(p, point))
        with self.assertRaises(TimeoutError):
            registry._passes_curvature(p, point, time.perf_counter())

    def test_a_price_too_small_to_tell_gives_no_curvature(self):
        for relation in ("=g=", "=e="):
            p = run_gams(f"Variables x,v,z; Equations o,b; o..z=e=sqr(x-1); b..x{relation}1+sqr(v); "
                         "Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
            at = {"x": 1.0, "v": 0.0, "z": 0.0}
            for price in (1e-10, -1e-10):
                point = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                                    0, [at[v.symbol] for v in p.variables], duals=[1, price])
                self.assertFalse(registry._passes_curvature(p, point))
                with patch.dict("sys.modules", {"numpy": None}):
                    self.assertFalse(registry._passes_curvature(p, point))

    @unittest.skipUnless(HAS_IPOPT, "requires IPOPT")
    def test_proof_and_refinement_share_iterlim(self):
        run = ipopt._Session._run
        fit = ("Variables z,x,y; Equation o; o..z=e=1e-6*sqr(x-1e6)+1e6*sqr(y-1e-6); x.lo=-1e9; x.up=1e9; x.l=0; "
               "y.lo=-1e9; y.up=1e9; y.l=5e8; option nlp=ipopt,iterlim=40; Model m/all/; Solve m using nlp min z;")
        # Under another name, a model must not be refined twice
        valley = ("Variables x1,x2,x3,x4,z; Equations o,c1,c2; x1.lo=-100; x1.up=100; x2.lo=-100; x2.up=100; x3.lo=-100; "
                  "x3.up=100; x4.lo=-100; x4.up=100; x1.l=50; x2.l=-50; x3.l=50; x4.l=-50; "
                  "o..z=e=1e6*(sqr(x1-1)+1e6*sqr(x2-2*x1)+1e6*sqr(x3-sqr(x2)/10)+sqr(x4-x3)+1e9); c1..x1+x2+x3+x4=g=2; "
                  "c2..x1*x4=l=50; option nlp=conopt,iterlim=1000; Model m/all/; Solve m using nlp min z;")
        for source, limit in ((fit, 40), (valley, 1000)):
            spent = []

            def counted(self, *args, **kwargs):
                result = run(self, *args, **kwargs)
                spent.append(result.iterations)
                return result

            with patch.object(ipopt._Session, "_run", counted):
                solve(source)
            self.assertLessEqual(sum(spent), limit)

    @unittest.skipUnless(HAS_IPOPT and find_spec("highspy"), "requires IPOPT and highspy")
    def test_a_refinement_leaves_the_proof_its_iterations(self):
        _, r = solve("""Set a /1*4/, h /1*3/; Alias(a,aa);
            Parameters f(a) /1 1e-12, 2 0.004, 3 3, 4 2500/, c(h) /1 0.25, 2 0.25, 3 0.5/, y(h), t(h,a);
            y(h) = c(h)*sum(a, f(a)); t(h,a) = f(a)*c(h)*(1 + 0.3*sin(ord(h)*ord(a)));
            Variable z; Positive Variable x(h,a); Equations obj, cost(a), income(h);
            obj.. z*sum((h,a), 0.1) =e= sum((h,a), sqr((x(h,a) - t(h,a))/t(h,a)));
            cost(a).. 1 =e= sum(h, x(h,a))/f(a); income(h).. 1 =e= sum(a, x(h,a))/y(h);
            x.l(h,a) = t(h,a)*y(h)/sum(aa, t(h,aa)); option nlp=ipopt, iterlim=1000; Model m /all/; Solve m using nlp min z;""")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, 0.194577175, places=8)

    def test_a_tight_row_or_bound_without_a_price_does_not_hide_a_descent(self):
        # With y = x/2 the objective falls by x²/4. The row or the bound only says x >= 0, at a price of 0.
        for limit, row in (("x.lo=0;", "b..x+y=g=-9;"), ("x.lo=-1;", "b..x=g=0;")):
            with self.subTest(limit=limit):
                p = run_gams("Variables x,y,z; Equations o,b; o..z=e=sqr(y)-x*y; "
                             f"{row} {limit} x.up=1; Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
                point = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                                    0, [0.0] * 3, duals=[1, 0])
                self.assertFalse(registry._passes_curvature(p, point))
                with patch.dict("sys.modules", {"numpy": None}):
                    self.assertFalse(registry._passes_curvature(p, point))

    def test_builtin_curvature_distinguishes_quadratic_and_flat_minima(self):
        for power in (2, 4):
            p = run_gams("Variables x,y,z; Equations o,b; o..z=e=0.0003*(1e-6*x+y); "
                         f"b..1e-6*x+y-1e-8*power(1e-6*x-y,{power})=g=2000; "
                         "Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
            point = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                                0.6, [0.6, 1e9, 1000], duals=[1, 0.0003])
            with patch.dict("sys.modules", {"numpy": None}):
                self.assertEqual(registry._passes_curvature(p, point), power == 2)

    def test_confirmation_must_resolve_small_quantities(self):
        for q in (1e-5, 2e-5):
            context, r = solve(f"Positive Variables x,y; Variable z; Equations o,a; "
                               f"o..z=e=1e-6*(sqr(x-{q})+sqr(y-{q})); a..sqr(x-{q})=l=y-{q}; "
                               f"x.l={q/2}; y.l={q/2}; option iterlim=250; Model m/all/; Solve m using nlp min z;", "auglag")
            p = context.solves[-1].problem
            wrong = [0, q * 1.016, q * 1.008]
            wrong[0] = registry._objective(p, wrong)
            self.assertFalse(registry._stationary(p, replace(r, primal=wrong), math.inf))
            if r.is_optimal:
                for name in ("x", "y"):
                    self.assertAlmostEqual(level(context, r, name) / q, 1, delta=1e-4)

    def test_refused_kink_cannot_be_promoted_by_agreement(self):
        with patch.object(registry.SolverRegistry, "_confirm_refinement", side_effect=AssertionError):
            _, r = solve("Positive Variables x,y; Variables z,w,v,t; Equations o,b,h; "
                         "o..z=e=0.0003*(x+y)+sqr(v)+sqr(w)-max(0,4*w*v)+0.1*sqr(t); "
                         "b..x+y-2.5e-8*sqr(x-y)=g=2000; h..t=e=v+w; x.up=1800.032; y.lo=200.032; "
                         "x.l=1800.032; y.l=200.032; w.lo=-1; w.up=1; v.lo=-1; v.up=1; "
                         "option dnlp=auglag,iterlim=250; Model m/all/; Solve m using dnlp min z;")
        # The minimum is at x=y=1000 and v=w=1 or v=w=-1: 0.6+2-4+0.4
        self.assert_refused_or_exact(r, -1)

    def test_curvature_includes_active_row_prices_and_objective_sense(self):
        for sense, sign in (("min", 1), ("max", -1)):
            for k in (-1, 1):
                p = run_gams(f"Variables x,y,z; Equations o,b; o..z=e={sign}*y; "
                             f"b..y=g={k}*sqr(x); Model m/all/; Solve m using nlp {sense} z;",
                             check_only=True).solves[-1].problem
                point = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                                    0, [0, 0, 0], duals=[1, sign])
                self.assertEqual(registry._passes_curvature(p, point), k > 0)

    def test_confirmation_needs_convergence_within_the_remaining_budget(self):
        p = run_gams("Variables x,z; Equation o; o..z=e=1e14+sqr(x); x.l=3; option iterlim=10; "
                     "Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
        solvers = registry.SolverRegistry()
        candidate = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                1e14+1, [1e14+1, 1], iterations=6)
        other = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                            0, [0, 0], iterations=2)
        for status in (SolveStatus.NORMAL_COMPLETION, SolveStatus.ITERATION_INTERRUPT, SolveStatus.RESOURCE_INTERRUPT):
            trial = replace(candidate)
            with patch.object(AugmentedLagrangianNLPSolver, "solve",
                              return_value=replace(other, primal=[0, 0], solve_status=status)) as check:
                r = solvers._confirm_refinement(p, IPOPTSolver(), trial, ipopt.SolveTimer())
            model = check.call_args.args[0]
            self.assertEqual((model.variables[1].initial, model.options["iterlim"], trial.iterations), (1, 4, 8))
            if status == SolveStatus.NORMAL_COMPLETION:
                self.assertEqual((r.primal, r.iterations), ([1e14, 0], 8))
            else:
                self.assertIsNone(r)
        with (patch.object(IPOPTSolver, "is_available", return_value=False),
              patch.object(AugmentedLagrangianNLPSolver, "solve",
                           side_effect=[replace(other, primal=[0, 0]) for _ in range(2)]) as check):
            r = solvers._confirm_refinement(p, AugmentedLagrangianNLPSolver(), candidate, ipopt.SolveTimer())
        models = [call.args[0] for call in check.call_args_list]
        self.assertEqual([m.options["iterlim"] for m in models], [4, 2])
        self.assertNotEqual(models[0].variables[1].initial, models[1].variables[1].initial)
        self.assertEqual(r.iterations, 10)

    def test_confirmation_cannot_save_money_by_missing_a_balance(self):
        p = run_gams("Variables x,y,z; Equations o,b,c; o.. z=e=1e9*x+1e-2*sqr(y-1); "
                     "b.. x+y=e=1; c.. y=l=1; Model m /all/; Solve m using nlp min z;",
                     check_only=True).solves[-1].problem
        point = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.INTERMEDIATE_NONOPTIMAL, 0, [0, 0, 1])
        cheaper = SolveResult("auglag", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                              -100, [-100, -1e-7, 1])
        solvers = registry.SolverRegistry()
        with patch.object(AugmentedLagrangianNLPSolver, "solve", return_value=cheaper):
            self.assertIsNone(solvers._confirm_refinement(p, IPOPTSolver(), point, ipopt.SolveTimer()))

    def test_retry_on_a_worse_component_keeps_the_refusal(self):
        _, r = solve("Positive Variables x,y; Variable z; Equations o,b; o..z=e=1000*(0.5*x+0.5*y); "
                     "b..x+y-0.001*sqr(x-y)=e=0.002; x.lo=1e-7; y.lo=1e-7; x.up=0.001; "
                     "x.l=0.00080000008; y.l=0.0012000000799999998; option iterlim=250; "
                     "Model m/all/; Solve m using nlp min z;", "auglag")
        if r.is_optimal:
            self.assertAlmostEqual(r.objective_value, 1, places=6)

    def test_correct_a_balance_before_the_retry_can_exhaust_the_budget(self):
        ctx, r = solve("Positive Variables x,y; Variable z; Equations o,b; o..z=e=1e9*(x**0.25*y**0.75); "
                       "b..x+y=e=1; x.lo=0.0001; y.lo=0.0001; x.l=0.4; y.l=0.6; option iterlim=250; "
                       "Model m/all/; Solve m using nlp max z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(ctx, r, "x"), 0.25)
        self.assertAlmostEqual(level(ctx, r, "y"), 0.75)
        self.assertLessEqual(r.iterations, 250)

    def test_gradient_probe_near_another_stationary_point(self):
        for sense, sign in (("min", ""), ("max", "-")):
            context, r = solve(f"Variables x,y,z; Equations o,g; o..z=e={sign}100*(-0.001*(cos(x)-1+0.5*sqr(x))"
                               "+power(x,10)+0.1*power(y,10)); g..x+y=l=0; "
                               f"Model m/all/; Solve m using nlp {sense} z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(level(context, r, "x"), -0.15979, places=5)
            self.assertAlmostEqual(level(context, r, "y"), 0)
            origin = replace(r, primal=[0, 0, 0], objective_value=0)
            self.assertIn("descent", registry._optimality_failure(context.solves[-1].problem, origin))

    def test_slack_demand_does_not_set_the_units(self):
        for objective, row in (("x+y-2*log(x)-2*log(y)", "x+y=g=1e-6"),
                               ("sqr(x-2)+sqr(y-2)", "x=g=0.0001")):
            context, r = solve(f"Positive Variables x,y; Variable z; Equations o,g; o.. z=e={objective}; "
                               f"g.. {row}; x.l=3; y.l=3; x.lo=1e-9; y.lo=1e-9; "
                               "Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            for name in ("x", "y"):
                self.assertAlmostEqual(level(context, r, name), 2)

    def test_exact_bound_marginal_needs_no_correction(self):
        for cap in (1e-6, 1e-4):
            _, r = solve("Positive Variables x,y; Variable z; Equations o,g; o.. z=e=1e9*log(x); "
                         f"g.. x+2*y=e=1; x.up={cap}; x.lo=1e-10; x.l={cap}; y.l=(1-{cap})/2; "
                         "option iterlim=250; Model m /all/; Solve m using nlp max z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertEqual((r.duals[1], r.reduced_costs[2]), (0, 0))
            self.assertAlmostEqual(r.reduced_costs[1]*cap/1e9, 1)

    def test_small_supply_refinement(self):
        context, r = solve("Positive Variable x; Variable z; Equation o; o..z=e=1e-6*(2*sqrt(3.2e-5*x)-x); "
                           "x.lo=3.2e-9; x.l=1.28e-5; option iterlim=250; Model m /all/; Solve m using nlp max z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(context, r, "x") / 3.2e-5, 1, places=6)

    def test_bounded_share_and_converged_scalar_with_little_budget(self):
        for solver in (["auglag", "ipopt", None] if HAS_IPOPT else ["auglag"]):
            for upper, limit in ((0.05, 250), (1, 10 if solver == "auglag" else 250)):
                context, r = solve("Positive Variable x; Variable z; Equation o; o.. z=e=log(x)-30*x; "
                                   f"x.lo=0.001; x.up={upper}; x.l=0.01; option iterlim={limit}; "
                                   "Model m /all/; Solve m using nlp max z;", solver)
                self.assertTrue(r.is_optimal, r.message)
                self.assertAlmostEqual(level(context, r, "x"), 1/30)
                p = context.solves[-1].problem
                x = 0.999 / 30
                self.assertTrue(registry._optimality_failure(p, replace(r, primal=[math.log(x)-30*x, x])))

    def test_demand_fixed_by_other_equations(self):
        for q, cost, chain in ((1e-6, 1e9, False), (1e-4, 1e6, False), (1e-7, 1e9, True)):
            pin = f"p.. d=e=2*h; c.. h=e={q/2};" if chain else f"p.. d=e={q};"
            context, r = solve(f"Positive Variables x,y,d,h; Variable z; Equations o,b,p{',c' if chain else ''}; "
                               f"o.. z=e={cost}*(x+y+(sqr(x)+2*sqr(y))/{q}); b.. x+y=e=d; {pin} "
                               f"x.lo={1e-4*q}; y.lo={1e-4*q}; x.l={0.4*q}; y.l={0.6*q}; "
                               "option iterlim=250; Model m /all/; Solve m using nlp min z;", "auglag")
            if chain and r.solve_status == SolveStatus.ITERATION_INTERRUPT:
                self.assertEqual(r.iterations, 250)
                self.assertFalse(r.is_optimal)
                continue
            if not HAS_IPOPT and q == 1e-4 and not r.is_optimal:
                self.assertEqual(r.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)
                self.assertIn("discarded refinement", r.message)
                continue
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value / (cost*q), 5/3, places=5)
            self.assertAlmostEqual(level(context, r, "x") / q, 2/3, places=5)
            wrong = replace(r, primal=[cost*q*0.00020003, q*1e-4, q*1e-4, 0] + ([q/2] if chain else []))
            self.assertIn("balance", registry._optimality_failure(context.solves[-1].problem, wrong))

    def test_cheaper_infeasible_point_does_not_block_a_balance_correction(self):
        context, r = solve("Variables x,y,z; Equations o,a,b; o..z=e=1000*(x+sqr(x)); "
                           "a..x+y=e=1e-5; b..x-y=g=-1e-5; x.l=1e-5; "
                           "Model m/all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(context, r, "x"), 0, places=12)
        self.assertAlmostEqual(level(context, r, "y"), 1e-5, places=12)

    def test_expensive_bound_written_as_a_row(self):
        context, r = solve("Variables x,y,z; Equations o,b,c; o..z=e=100*(10001*x+y+sqr(x)); "
                           "b..x+y=e=1; c..x=g=0; y.l=1; y.lo=0; Model m /all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertEqual(level(context, r, "x"), 0)
        self.assertAlmostEqual(r.objective_value, 100, places=4)

    def test_rounding_to_a_bound_preserves_unit_conversions(self):
        for scale, cost, weight in ((100, 10, 1), (1000, 10, 1), (10000, 10, 1),
                                    (1e5, 10, 0.01), (1e6, 1, 1e-5)):
            for row, sense, sign in ((f"{scale}*x-y=e=0", "min", ""), (f"y-{scale}*x=g=0", "max", "-")):
                with self.subTest(row=row):
                    context, r = solve(f"Variables x,y,z; Equations o,b,c; o..z=e={sign}({cost}*x+{weight}*sqr(y+1)); "
                                       f"b..{row}; c..x=g=0; Model m/all/; Solve m using nlp {sense} z;", "auglag")
                    self.assertTrue(r.is_optimal, r.message)
                    gap = scale * level(context, r, "x") - level(context, r, "y")
                    self.assertLessEqual(abs(gap) if "=e=" in row else gap, 1e-6)
                    self.assertAlmostEqual(abs(r.objective_value) / weight, 1, places=4)

    def test_signed_rates_at_zero_need_evidence_of_descent(self):
        context, r = solve("Variables r,c,z; Equations o,b; o..z=e=sqr(r)+2*sqr(c-1); b..r+c=e=1; "
                           "r.lo=-0.01; r.up=0.01; r.l=0.01; c.l=0.99; Model m/all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, 0)
        p = context.solves[-1].problem
        for rate in (0, 0.001, -0.001):
            candidate = replace(r, primal=[3*rate**2, rate, 1-rate], duals=[1, 0.1])
            self.assertEqual(bool(registry._optimality_failure(p, candidate)), bool(rate))
        _, r = solve("Variables r,z; Equation o; o..z=e=10000*(log(1+r)-r); r.lo=-0.04; r.up=0.02; "
                     "r.l=0.02; Model m/all/; Solve m using nlp max z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, 0)

    def test_kinks_next_to_active_rows(self):
        for objective, row, start, sense, optimum in (
            ("max(-2*x,-0.5*y)+sqr(x)+power(y,4)", "0.5*y+1=l=1", "x.up=2; y.up=2; y.l=-5;", "min", 0),
            ("-(max(0,1-4*w)+sqr(x)+0.1*sqr(y-1)+sqr(w))", "-4*w-1=g=-1", "x.l=-1;", "max", -1),
        ):
            _, r = solve(f"Variables x,y,w,z; Equations o,b; o..z=e={objective}; b..{row}; "
                         f"x.lo=-5; y.lo=-5; w.lo=-5; x.up=1; y.up=1; w.up=1; {start} "
                         f"Model m/all/; Solve m using nlp {sense} z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value, optimum, places=8)

        # Rounding y to zero changes the active branch of the second min.
        _, r = solve("Variables x,y,w,z; Equations o,g; o..z=e=2*min(y+x,0.3*w-1)-4*min(3*y+0.5*x,y)"
                     "+3*sqr(max(0,w-4*y-x))+sqr(x)+power(y,4)+0.1*sqr(w-1); g..-4*y=g=0; "
                     "x.lo=-1;x.up=1;x.l=0.37;y.lo=-1;y.up=1;y.l=0.37;w.lo=-1;w.up=1;w.l=-1; "
                     "Model m/all/; Solve m using dnlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, -2.2, places=5)

    def test_projected_gradient_at_a_nearly_active_bound(self):
        _, r = solve("Variables x,y,w,z; Equation o; o..z=e=-(0.5*max(0,-y+3*w-2*x)+2*sqr(max(0,-4*x+2*y-4*w))"
                     "+sqr(max(0,0.5-0.5*y))+0.1*sqr(x-1)+sqr(y)+power(w,4)); x.lo=-1;x.up=1; "
                     "y.lo=-1;y.up=1;y.l=1;w.lo=-1;w.up=1;w.l=0.37;option iterlim=100; "
                     "Model m/all/; Solve m using dnlp max z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, -0.2)

    def test_fixed_demand_in_nonlinear_balances(self):
        for production in ("x+sqr(x)+y", "sqr(0.4*sqrt(x)+0.6*sqrt(y))"):
            answers = []
            for demand, pin in (("1e-6", ""), ("d", "d.fx=1e-6;"), ("d", "Equation p; p..d=e=1e-6;")):
                context, r = solve("Positive Variables x,y,d; Variable z; Equations o,b; "
                                   "o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); "
                                   f"b..{production}-{demand}=g=0; {pin} x.l=4e-7; y.l=6e-7; "
                                   "option iterlim=250; Model m/all/; Solve m using nlp min z;", "auglag")
                if "sqrt" in production and not r.is_optimal:  # IPOPT, if installed, cannot confirm it on every platform
                    self.assertEqual(r.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL)
                    # Each engine has its own words for a point without a proof
                    self.assertIn("No solution confirmed" if RUST else "discarded refinement", r.message)
                    continue
                self.assertTrue(r.is_optimal, r.message)
                p = context.solves[-1].problem
                self.assertLess(abs(p.equations[1].eval_residual(r.primal)[0]), 1e-10)
                answers.append(r.objective_value)
            self.assertTrue(answers)
            self.assertTrue(all(math.isclose(answers[0], cost, rel_tol=1e-5) for cost in answers))

    def test_fixed_demand_and_small_cost_marginal(self):
        for solver, cost in [("auglag", 1e9)] + ([("ipopt", 1e9)] if HAS_IPOPT else []):
            for row in (("x+y=e=d", "x+y=g=d", "d=l=x+y") if solver == "auglag" else ("x+y=e=1e-6",)):
                source = (f"Positive Variables x,y,d; Variable z; Equations o,b; o..z=e={cost}*(x+y+(sqr(x)+2*sqr(y))/1e-6); "
                          f"b.. {row}; d.fx=1e-6; x.lo=1e-10; y.lo=1e-10; x.l=4e-7; y.l=6e-7; "
                          "option iterlim=250; Model m /all/; Solve m using nlp min z;")
                context, r = solve(source, solver)
                self.assertTrue(r.is_optimal, r.message)
                self.assertLessEqual(r.iterations, 250)
                self.assertAlmostEqual(level(context, r, "x") / 1e-6, 2/3, places=6)
                self.assertAlmostEqual(r.duals[1] / cost, -7/3 if row.startswith("d") else 7/3, places=6)
                _, limited = solve(source.replace("iterlim=250", "iterlim=2"), solver)
                self.assertLessEqual(limited.iterations, 2)
                with patch.object(registry.SolverRegistry, "_refine", lambda _, p, first, timer: first):
                    _, first = solve(source.replace("iterlim=250", "iterlim=2"), solver)
                message = limited.message.partition("; discarded refinement")[0]
                self.assertEqual(replace(limited, solve_time=0, message=message), replace(first, solve_time=0))

    def test_cost_of_relaxing_a_binding_production_constraint(self):
        for production, cost, optimum in (("sqrt(x*y)", "4*x+y", 40000),
                                          ("sqr(0.4*sqrt(x)+0.6*sqrt(y))", "x+y", 1e4*325/169)):
            context, r = solve(f"Positive Variables x,y; Variable z; Equations o,b; o.. z=e=1e6*({cost}); "
                               f"b.. {production}=g=0.01; x.lo=1e-6; y.lo=1e-6; x.l=0.01; y.l=0.01; "
                               "option iterlim=250; Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value / optimum, 1, places=5)
            slack = replace(r, primal=[r.objective_value * 2, 0.02, 0.04])
            self.assertIn("slack", registry._optimality_failure(context.solves[-1].problem, slack))

    def test_large_marginal_on_a_binding_linear_constraint(self):
        context, r = solve("Variables x,y,z; Equations e,g; e.. z=e=-100*(-power(x,1)*power(x,2)"
                           "+2*power(x,2)*power(y,1)-0.5*power(x,3)+power(x,2)*power(y,1)"
                           "+0.1*power(x,4)+0.01*power(y,4)); g.. x+y=g=0; "
                           "Model m /all/; Solve m using nlp max z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(context, r, "x"), 13.5 / 0.44)
        self.assertAlmostEqual(level(context, r, "y"), -13.5 / 0.44)

    def test_tiny_demand_must_be_met(self):
        for q in (1e-6, 1e-5):
            context, r = solve(f"Positive Variables x,y; Variable z; Equations o,b; o.. z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/{q}); "
                               f"b.. x+y=e={q}; x.lo=1e-10; y.lo=1e-10; x.l={0.4*q}; y.l={0.6*q}; "
                               "option iterlim=250; Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(level(context, r, "x") / q, 2/3, places=6)
            self.assertAlmostEqual(r.objective_value / (1e9*q), 5/3, places=6)
            wrong = replace(r, primal=[0.20003, 1e-10, 1e-10])
            self.assertIn("balance", registry._optimality_failure(context.solves[-1].problem, wrong))

        context, r = solve("Positive Variables x,y; Variable z; Equations o,b; o.. z=e=4*x+y; "
                           "b.. sqrt(x*y)=g=1e-6; x.lo=1e-10; y.lo=1e-10; x.l=1e-6; y.l=1e-6; "
                           "option iterlim=250; Model m /all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(context, r, "x") / 1e-6, 0.5, places=5)
        self.assertAlmostEqual(r.objective_value / 1e-6, 4, places=4)

    def test_refit_cancelling_duals_in_the_original_units(self):
        context, r = solve("Variables x,y,z; Equations o,a,b; o.. z=e=1e-6*(sqr(x)+sqr(y)); "
                           "a.. x+y=e=5; b.. 2*x+2*y=e=10; x.l=2.5; y.l=2.5; "
                           "Model m /all/; Solve m using nlp min z;", "auglag")
        problem = context.solves[-1].problem
        for x in (0, 2.5):
            point = [1e-6*(x*x+(5-x)**2), x, 5-x]
            candidate = replace(r, primal=point, duals=[1, 2e26, -1e26], reduced_costs=[0]*3)
            self.assertEqual(bool(registry._optimality_failure(problem, candidate)), x != 2.5)
            if x == 2.5:
                self.assertEqual(candidate.duals, [1, 2e26, -1e26])
                self.assertTrue(registry._stationary(problem, candidate))
                self.assertAlmostEqual(candidate.duals[1] + 2*candidate.duals[2], 5e-6, places=12)

    def test_a_flat_direction_on_a_linear_face(self):
        for sign, sense in ((1, "min"), (-1, "max")):
            _, r = solve(
                f"Variables x,y,w,z; Equations o,g; o.. z=e={sign}*(sqr(w)*(sqr(3*y-w)-0.05*sqr(w))"
                "+power(x,6)+power(y,6)+power(w,6)); g.. x+y=e=0; "
                f"Model m /all/; Solve m using nlp {sense} z;", "auglag")
            self.assertFalse(r.is_optimal and sign * r.objective_value >= 0, r.message)

    def test_finish_a_cap_with_another_variable_at_its_bound(self):
        context, r = solve(
            "Variables x,y,z; Equations e,g; e.. z=e=4*cos(2*x)+4*sqr(max(0,-2*y-x))-sqr(x)-sqr(y); "
            "g.. 0.3*y-x=l=0; x.lo=-1; x.up=1; y.lo=-1; y.up=1; y.l=1; Model m /all/; Solve m using nlp max z;",
            "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(level(context, r, "x"), -0.3)
        self.assertAlmostEqual(level(context, r, "y"), -1)

    def test_zero_slope_at_the_wrong_end_of_a_feasible_interval(self):
        for sense, obj, cap, bounds, y in (
            ("max", "2*sqr(y)-x", "3*y-x=g=-1", "y.lo=-3; y.up=0;", -1/3),
            ("min", "x-2*sqr(y)", "3*y+x=l=0.1", "y.lo=0; y.up=3;", 0.1/3),
        ):
            context, r = solve(f"Variables x,y,z; Equations o,e; o.. z=e={obj}; e.. {cap}; "
                               f"x.lo=0; x.up=3; x.l=1; {bounds} Model m /all/; Solve m using qcp {sense} z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(level(context, r, "x"), 0)
            self.assertAlmostEqual(level(context, r, "y"), y)
            self.assertAlmostEqual(abs(r.objective_value), 2*y*y)

    def test_flat_valley_and_bound_next_to_an_inequality(self):
        for objective, rows, bounds, kind, best in (
            ("-(sqr(x)*(sqr(0.3*y-x)-0.25*sqr(x))+power(x,8)+0.1*power(y,8))", "", "", "nlp", 8.25795379e-5),
            ("0.5*x*y+4*cos(2*y)-2*signpower(3*w-2*y,2)-sqr(x)-sqr(y)-sqr(w)",
             "g.. -0.5*w-2*x-1=g=-1;", "x.lo=-1;x.up=2;y.lo=-1;y.up=2;y.l=2;w.lo=-1;w.up=2;", "dnlp", 90.5729255),
        ):
            _, r = solve(f"Variables x,y,w,z; Equations o{',g' if rows else ''}; o.. z=e={objective}; {rows} {bounds} "
                         f"Model m /all/; Solve m using {kind} max z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value / best, 1, places=6)

    def test_unequal_units_at_a_corner(self):
        for relation in ("=e=", "=g="):
            context, result = solve(
                f"Positive Variables x, y; Variable z; Equations obj, bal; obj.. z =e= 1e-8*(x + 2*y); "
                f"bal.. x + y {relation} 1e6; y.l = 1e6; Model m /all/; Solve m using nlp minimizing z;", "auglag")
            self.assertTrue(result.is_optimal, result.message)
            self.assertEqual(level(context, result, "x"), 1e6)
            self.assertEqual(level(context, result, "y"), 0)

        # A binding row cannot balance x without also balancing y.
        for relation in ("=e=", "=l="):
            context, result = solve(
                f"Positive Variables x, y; Variable z; Equations obj, bal; obj.. z =e= 1e-5*log(x); "
                f"bal.. x + y {relation} 1e6; x.l=5e5; y.l=5e5; Model m /all/; Solve m using nlp maximizing z;", "auglag")
            if result.is_optimal:
                self.assertAlmostEqual(level(context, result, "x"), 1e6)
                self.assertAlmostEqual(level(context, result, "y"), 0)
                self.assertAlmostEqual(result.duals[1] / 1e-11, 1)
            elif relation == "=e=" and find_spec("numpy"):  # without NumPy, a price of 1e-11 is too small to tell
                self.fail(result.message)

    def test_stationarity_after_fitting_and_centering(self):
        _, r = solve("Variables x,y,z; Equations o,a; o.. z=e=1e14+100*(sqr(x-1)+4*sqr(y-1000000)); "
                     "a.. x+y=e=1000001; y.l=1000000; Model m /all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertLess(max(map(abs, r.reduced_costs)), 1e-5)
        for sense, sign in (("max", 1), ("min", -1)):
            for equation in (f"z=e=1e14+{sign}*log(x)", f"z-({sign}*log(x))=e=1e14"):
                context, r = solve(f"Positive Variable x; Variable z; Equation o; o.. {equation}; x.l=1; "
                                   f"x.up=1e10; Model m /all/; Solve m using nlp {sense} z;", "auglag")
                self.assertTrue(r.is_optimal, r.message)
                self.assertEqual(level(context, r, "x"), 1e10)
                self.assertAlmostEqual(r.reduced_costs[1] / 1e-10, sign)

    def test_refinement_stays_local_and_respects_iterlim(self):
        for sense, sign in (("max", -1), ("min", 1)):
            context, r = solve(
                f"Variables x,z; Equation o; o.. z=e={sign}*sqr(x)*(sqr(x-10)+3-0.2*x-0.02*power(x-10,4)); "
                f"x.lo=0; x.up=12; x.l=8.03; Model m /all/; Solve m using nlp {sense} z;", "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(level(context, r, "x"), 10)
        _, r = solve("Variables x,z; Equation o; o.. z=e=power(x-0.37,4); x.l=1; x.lo=0; x.up=10; "
                     "option iterlim=25; Model m /all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(r.is_optimal, r.message)
        self.assertLessEqual(r.iterations, 25)
        self.assertLess(r.objective_value, 1e-9)

    def test_incumbent_survives_rounding_and_small_balances(self):
        cases = [
            ("Variables x,y,c,z; Equations o,b; o..z=e=sqr(x-y)+sqr(c-1); b..x+y+c=e=1; "
             "x.lo=-0.01;x.up=0.01;y.lo=-0.01;y.up=0.01;x.l=0.01;y.l=0.005;c.l=0.985;", "auglag"),
            ("Variables x,y,z; Equations o,a,b; o..z=e=x+sqr(x)+sqr(y-0.0001); "
             "a..x=e=0; b..y=e=0.0001; x.l=0.000025; y.l=0.000075;", "ipopt" if HAS_IPOPT else "auglag"),
        ]
        if HAS_IPOPT:
            cases.append(("Positive Variables x,y; Variables t,z; Equations o,b; o..z=e=1e-9*sqr(x/0.0001-0.5)+sqr(t-1); "
                          "b..x+y=e=0.0001; x.l=1e-5; y.l=9e-5; t.l=1;", "ipopt"))
        for solver in (("auglag", "ipopt") if HAS_IPOPT else ("auglag",)):
            for offset in (0, 100):
                cases.append((f"Variables x,y,w,z; Equations o,a,b; o..z=e={offset}+x+y+sqr(x-y); "
                              "a..x+y=e=0; b..w+x=e=1e-6;", solver))
        for src, solver in cases:
            with self.subTest(src=src, solver=solver):
                source = src + " option iterlim=250; Model m/all/; Solve m using nlp min z;"
                with patch.object(registry.SolverRegistry, "_refine", lambda _, p, first, timer: first):
                    _, first = solve(source, solver)
                self.assertTrue(first.is_optimal, first.message)
                _, result = solve(source, solver)
                message = result.message.partition("; discarded refinement")[0]
                if message != first.message:
                    self.assertTrue(result.is_optimal, result.message)
                    self.assertGreater(abs(first.primal[1] + first.primal[2] if "w+x" in src else first.primal[1]), 1e-9)
                    self.assertAlmostEqual(result.primal[1], 0)
                else:
                    self.assertEqual(replace(result, solve_time=0, message=message), replace(first, solve_time=0))

    def test_signed_multipliers_at_a_degenerate_corner(self):
        for balance, expr, value in (("x+2*y=e=0", "sqr(x-1.35)+sqr(y)", 1.35**2),
                                     ("x+y=g=0", "1e4*x+2e4*y+sqr(x)", 0)):
            src = (f"Positive Variables x,y; Variable z; Equations o,b; o.. z=e={expr}; "
                   f"b.. {balance}; x.l=0.5; y.l=0.5; Model m/all/; Solve m using nlp min z;")
            context, r = solve(src, "auglag")
            p = context.solves[-1].problem
            exact = replace(r, primal=[value, 0, 0])
            self.assertTrue(registry._stationary(p, exact))
            self.assertGreaterEqual(min(exact.reduced_costs[1:]), -1e-9)
            if "=g=" in balance:
                self.assertGreaterEqual(exact.duals[1], 0)
            else:
                self.assertTrue(r.is_optimal, r.message)
                self.assertAlmostEqual(r.objective_value, value)

    def test_small_feasible_gain_keeps_an_accurate_incumbent(self):
        for shift, x, y, limit in ((0, 1.18, 1.82, 0.00742209), (100, 1.18, 1.82, 0.00742209), (0, 1.1, 1.9, 0.01)):
            src = (f"Variables x,y,z; Equations o,b; o..z=e={shift}+0.0001*(sqr(x-{x})+sqr(y-{y})); "
                   f"b..sqr(x)+sqr(y)=l={limit}; Model m/all/; Solve m using nlp min z;")
            context, r = solve(src, "auglag")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value - shift, 1e-4 * (math.hypot(x, y) - math.sqrt(limit))**2, delta=1e-8)
            # On the limit itself, up to rounding
            self.assertLessEqual(context.solves[-1].problem.equations[1].eval_residual(r.primal)[0], 4*math.ulp(limit))

    def test_descent_cannot_spend_rounding_on_two_linked_rows(self):
        for pin in ("y=e=1e10", "y=g=1e10"):
            src = (f"Variables x,y,z; Equations o,a,b; o.. z=e=sqr(x-1); a.. y+0.001*x=e=1e10; "
                   f"b..{pin}; y.l=1e10; Model m/all/; Solve m using nlp min z;")
            p = run_gams(src, check_only=True).solves[-1].problem
            point = [1, 0, 1e10]
            first = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, 1, point)
            self.assertFalse(registry._optimality_failure(p, first))
            for y in (1e10, math.nextafter(1e10, 0.0)):
                self.assertFalse(registry.no_less_feasible(p, point, [0.998001, 0.001, y], 0))
            if HAS_IPOPT:
                _, result = solve(src, "ipopt")
                self.assertTrue(result.is_optimal, result.message)
                self.assertEqual(result.primal, point)

    def test_optional_checks_cannot_interrupt_an_optimum(self):
        p = run_gams("Positive Variables x,y; Variable z; Equations o,b; o..z=e=sqr(x-y); b..x+y=e=1e-4; "
                     "option iterlim=12, reslim=1; Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
        first = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL,
                            0, [0, 5e-5, 5e-5], duals=[1, 0], iterations=10)
        for timed_out in (True, False):
            now = 0.0

            def finish(_, left):
                nonlocal now
                self.assertEqual(left.options["iterlim"], 2)
                now += 2 if timed_out else 0
                return SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                                   iterations=2)

            with patch.object(time, "perf_counter", lambda: now), patch.object(IPOPTSolver, "solve", finish):
                result = registry.SolverRegistry()._refine(p, first, ipopt.SolveTimer())
            self.assertIs(result, first)
            self.assertTrue(result.is_optimal)
            self.assertEqual((result.solve_status, result.iterations), (SolveStatus.NORMAL_COMPLETION, 10))
            self.assertIn("discarded refinement used 2 additional iterations", result.message)
        with patch.object(registry, "_nearby_descent", side_effect=TimeoutError):
            self.assertIs(registry.SolverRegistry()._refine(p, first, ipopt.SolveTimer()), first)

    def test_refinement_solves_have_their_own_iteration_limit(self):
        p = run_gams("Variables x,z; Equation o; o..z=e=sqr(x-1000); x.l=1000; Model m/all/; Solve m using nlp min z;",
                     check_only=True).solves[-1].problem
        refused = SolveResult("ipopt", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                              1, [1, 999], iterations=10)
        limits = []

        def endless(_, model):
            limits.append(model.options["iterlim"])
            return SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                               iterations=model.options["iterlim"])

        with patch.object(IPOPTSolver, "solve", endless), patch.object(IPOPTSolver, "is_available", return_value=True), \
                patch.object(registry, "_nearby_descent", return_value=None):
            with patch.object(registry, "_stationary", return_value=False):  # no correction settles it, so it solves again
                registry.SolverRegistry()._refine(p, replace(refused), ipopt.SolveTimer())
            # IPOPT confirming the built-in solver's point has the same limit
            self.assertIsNone(registry.SolverRegistry()._confirm_refinement(
                p, AugmentedLagrangianNLPSolver(), replace(refused, solver_name="auglag"), ipopt.SolveTimer()))
        self.assertEqual(limits, [registry.IPOPT_FIRST_ITERS] * 2)

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_refinement_solves_again_from_where_ipopt_gave_up(self):
        # A fresh start from the point that IPOPT reached settles what the first solve could not
        for source, x in (
            ("Variables x,z; x.lo=1e-6; x.up=1000; x.l=0.1; Equation o; o.. z =e= 1000*(x - 2*log(x)) + 1e12;", 2),
            ("Variables x,z; x.lo=1e-6; x.up=1000; x.l=0.1; Equation o; o.. z =e= 1000*(x - 2*log(x) + 1e9);", 2),
            ("Positive Variables x,y; Variable z; Equations o,c; o.. z =e= 10000*(3.38*x + 1.26*y + 0.1*sqr(x-y)); "
             "c.. x*y =g= 1; x.lo=1e-4; y.lo=1e-4; x.l=0.1; y.l=5;", 0.666383),
        ):
            with self.subTest(source=source):
                source += " Model m /all/; Solve m using nlp min z;"
                if not RUST:  # without the second start, which only the Python engine lets a test switch off
                    with patch.object(registry.SolverRegistry, "_refine", lambda _, p, first, timer: first):
                        self.assertFalse(solve(source, "ipopt")[1].is_optimal)
                context, result = solve(source, "ipopt")
                self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL)
                self.assertAlmostEqual(level(context, result, "x"), x, delta=1e-5)

    def test_interrupted_line_search_counts_completed_trials(self):
        p = run_gams("Variables x,z; Equation o; o..z=e=sqr(x-1); option reslim=1; "
                     "Model m/all/; Solve m using nlp min z;", check_only=True).solves[-1].problem
        first = SolveResult("auglag", SolveStatus.TERMINATED_BY_SOLVER, ModelStatus.INTERMEDIATE_NONOPTIMAL,
                            1, [1, 0], iterations=10)
        line = registry._on_line

        def interrupt(problem, x, row, coef, deadline, count_trial):
            ticks = iter([0.0] * 6 + [deadline])  # initial slope and five trials
            with patch.object(time, "perf_counter", lambda: next(ticks)):
                line(problem, x, row, coef, deadline, count_trial)

        with (patch.object(time, "perf_counter", return_value=0.0), patch.object(registry, "_on_line", interrupt),
              patch.object(registry, "_nearby_descent", return_value=None)):
            result = registry.SolverRegistry()._refine(p, first, ipopt.SolveTimer())
        self.assertIs(result, first)
        self.assertEqual(result.iterations, 10)
        self.assertIn("discarded refinement used 5 additional iterations", result.message)

    def test_new_optimum_must_meet_small_nonlinear_demand(self):
        context, r = solve("Positive Variables x,y; Variable z; Equations o,b; o..z=e=1.5e-6*(x+y); "
                           "b..sqr(0.4*sqrt(x)+0.6*sqrt(y))=g=0.0006; x.lo=6e-8; y.lo=6e-8; "
                           "x.l=0.0006;y.l=0.0006; option iterlim=250; Model m/all/; Solve m using nlp min z;", "auglag")
        p = context.solves[-1].problem
        self.assertFalse(registry._stationary(p, replace(r, primal=[1.73047e-9, 0.000355053548, 0.000798592903])))
        if r.is_optimal:
            self.assertGreaterEqual(p.equations[1].eval_residual(r.primal)[0], -6e-10)

    def test_a_boundary_derivative_does_not_prevent_scaling(self):
        context, _ = solve("Positive Variable x; Variable z; Equation e; e.. z=e=1e-8*log(x); "
                           "x.l=1; x.up=10; Model m /all/; Solve m using nlp max z;", "auglag")
        self.assertIsNotNone(ipopt._scaled_objective(context.solves[-1].problem, [0.0, 0.0]))

    def test_binding_cap_with_a_missing_multiplier(self):
        for objective, cap, marginal in (("1e-4*log(x)", 10, 1e-5), ("log(x)", 1e6, 1e-6), ("1e14 + log(x)", 1e10, 1e-10)):
            for relation, sign, sense in ((f"x =l= {cap}", "", "max"), (f"{cap} =g= x", "-", "min")):
                for solver in ("auglag", None):
                    with self.subTest(objective=objective, sense=sense, solver=solver):
                        context, result = solve(
                            f"Positive Variable x; Variable z; Equations o, b; o.. z =e= {sign}({objective}); b.. {relation}; "
                            f"x.l={cap}; Model m /all/; Solve m using nlp {sense} z;", solver)
                        self.assertTrue(result.is_optimal, result.message)
                        self.assertAlmostEqual(level(context, result, "x") / cap, 1, delta=1e-6)
                        self.assertAlmostEqual(result.duals[1] / marginal, 1, delta=1e-4)

    def test_flat_scalar_and_large_cap_from_other_starts(self):
        for obj, x in (("-(1e14 + log(x))", 1e10), ("-log(x)", 1e10)):
            context, result = solve(
                f"Positive Variable x; Variable z; Equations o, b; o.. z =e= {obj}; b.. x =l= 1e10; x.l=1; "
                "Model m /all/; Solve m using nlp min z;", "auglag")
            self.assertTrue(result.is_optimal, result.message)
            self.assertAlmostEqual(level(context, result, "x") / x, 1, delta=1e-6)

    def test_opposite_domain_edges(self):
        context, result = solve(
            "Variables x,y,z; Equation e; e.. z =e= sqr(log(1-x)-log(5e-4)) + sqr(log(y)-log(5e-4)); "
            "x.l=0.5; y.l=0.5; Model m /all/; Solve m using nlp min z;", "auglag")
        self.assertTrue(result.is_optimal, result.message)
        self.assertAlmostEqual(level(context, result, "x"), 0.9995)
        self.assertAlmostEqual(level(context, result, "y"), 0.0005)

    def test_callback_outside_its_domain_near_a_square_solution(self):
        context, _ = solve("Variables x,z; Equations e,o; x.up=0.02; x.l=0.01; e.. log(x)=e=log(0.01); o.. z=e=0; "
                           "Model m /all/; Solve m using nlp max z;", "auglag")
        problem = context.solves[-1].problem
        col = next(v.col for v in problem.variables if v.symbol == "x")
        row = replace(problem.equations[0], nl_node=None, exact=None,
                      nl_eval=lambda x: (math.log(x[col] / 0.01), {col: 1 / x[col]}))
        problem = replace(problem, equations=[row, problem.equations[1]])
        x = [v.initial for v in problem.variables]
        self.assertFalse(_solves_square(problem, x))
        self.assertEqual(misjudged_rows(problem, x, local=True), [])

    def test_square_rows_with_several_rounded_terms(self):
        for names, term, extra in (("", "power(3*y,6)=e=1", ""),
                                   (",w", "3*y+3*w=e=2", "Equation c; c..3*w=e=1; w.l=1/3;")):
            src = (f"Variables x,y{names}; Equations a,b; a.. (1e16+1-1e16)*x-x+1e-12*x+{term}; "
                   f"b..3*y=e=1; y.l=1/3; {extra} Model m/all/; Solve m using cns;")
            _, result = solve(src, "mcp")
            self.assertEqual(result.model_status, ModelStatus.SOLVED, result.message)

    def test_tiny_marginal_utilities_do_not_pass_as_stationary(self):
        context, result = solve(SAVING, "auglag")
        if result.model_status == ModelStatus.LOCALLY_OPTIMAL:
            self.assertAlmostEqual(level(context, result, "c1"), 5e7 / 1.96, delta=1e3)
        else:
            self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)

    def test_slopes_below_the_flat_threshold_do_not_pass_as_stationary(self):
        for source in (CURVED % {"budget": "1e6"}, FIXED_TERM):
            context, result = solve(source, "auglag")
            self.assertTrue(result.is_optimal, result.message)
            self.assertAlmostEqual(level(context, result, "c1") / 5e5, 1)
            self.assertAlmostEqual(result.duals[1] / 8e-18, 1)

    def test_other_variables_do_not_hide_the_size_of_the_terms(self):
        for source in (
            "Variables c1, c2, u, y; Equations util, bud; util.. u =e= 1e-8*c1 - 1e6*sqr(y); bud.. c1 + c2 =e= 1e6; "
            "c1.lo = 100; c2.lo = 100; c1.l = 2e5; c2.l = 8e5; y.l = 1; option iterlim = 500; "
            "Model m /all/; Solve m using nlp maximizing u;",
            # A row that is far from binding does not connect the two
            "Variables c1, c2, u, y; Equations util, bud, slack; util.. u =e= 1e-8*c1 - 1e6*sqr(y); bud.. c1 + c2 =e= 1e6; "
            "slack.. c1 + y =l= 1e8; c1.lo = 100; c2.lo = 100; c1.l = 2e5; c2.l = 8e5; y.l = 1; option iterlim = 500; "
            "Model m /all/; Solve m using nlp maximizing u;",
        ):
            with self.subTest(source=source):
                context, result = solve(source, "auglag")
                self.assertTrue(result.is_optimal, result.message)
                self.assertAlmostEqual(level(context, result, "c1"), 999900)
                self.assertAlmostEqual(level(context, result, "c2"), 100)

    def test_exact_optima_are_confirmed(self):
        # The multiplier found is off by 2e-4 here
        _, result = solve("Variables x, y, u; Equations util, bud; util.. u =e= 0.4*log(x) + 0.6*log(y); bud.. 10*x + 20*y =l= 1000; "
                          "x.lo = 0.1; y.lo = 0.1; x.l = 0.1; y.l = 0.1; Model m /all/; Solve m using nlp maximizing u;", "auglag")
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
        for objective, best in (("sqr(log(1-x) - log(0.05))", 0.95), ("sqr(sqrt(1-x) - 0.2)", 0.96)):
            for other in ("", " + sqr(log(y) - log(0.05))"):  # leaves its domain on the other side
                with self.subTest(objective=objective + other):
                    context, result = solve(
                        f"Variables x, y, z; Equation e; e.. z =e= {objective}{other}; x.l = 0.5; y.l = 0.5; "
                        "Model m /all/; Solve m using nlp minimizing z;", "auglag")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    self.assertAlmostEqual(level(context, result, "x"), best, places=6)
        _, result = solve("Positive Variable x; Equation e; e.. sqr(x) =g= 4; x.l = 5; "
                          "Model m /all/; Solve m using nlp minimizing x;", "auglag")  # x is the objective itself
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)


@unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
class IPOPTUnitTests(unittest.TestCase):
    def test_restore_bounds_before_balances(self):
        for demand in (1, 1e-6):
            _, result = solve("Positive Variables x,y,w; Variable z; Equations o,b,c; "
                              f"o..z=e=1e4*x+1e4*y+sqr(x); b..x+y=g=0; c..w=e={demand}; "
                              "x.l=0.5; y.l=0.5; w.l=0.5; Model m/all/; Solve m using nlp min z;")
            self.assertTrue(result.is_optimal, result.message)
            self.assertEqual(result.primal, [0, 0, 0, demand])

    def test_large_sparse_models_keep_the_ordinary_checks(self):
        src = ("Set i /1*5000/; Variables x(i),z; Equations e(i),o; x.l(i)=1; "
               "e(i).. sqr(x(i))=e=1; o.. z=e=sqr(x('1')-1); ")
        with patch.object(registry.SolverRegistry, "_refine", side_effect=AssertionError("extra NLP solve")):
            for model in ("Model m/e/; Solve m using cns;", "Model m/all/; Solve m using nlp min z;"):
                _, result = solve(src + model, "ipopt")
                self.assertTrue(result.is_optimal, result.message)
                self.assertEqual(len(result.primal), 5000 if "cns" in model else 5001)

    def test_probe_must_pay_for_exceeding_a_cap(self):
        for solver in (None, "ipopt"):
            context, r = solve("Variables x,y,z; Equations o,b,c; o.. z=e=1e9*x+1e-2*sqr(y-1); "
                               "b.. x+y=e=1; c.. y=l=1; Model m /all/; Solve m using nlp min z;", solver)
            # The confirming solver can appear to save hundreds by missing the balance by less than 1e-6.
            self.assertIn(r.model_status, (ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTERMEDIATE_NONOPTIMAL))
            self.assertAlmostEqual(level(context, r, "y"), 1)
            self.assertAlmostEqual(r.objective_value, 0, places=5)

    def test_price_of_remaining_room_at_a_narrow_bound(self):
        context, r = solve("Positive Variables x,y; Variable z; Equation o; o..z=e=1e-3*x+sqr(y-2); "
                           "x.up=1e-4; y.up=10; Model m /all/; Solve m using nlp min z;", "ipopt")
        self.assertTrue(r.is_optimal, r.message)
        self.assertLess(abs(r.objective_value), 1e-9)
        for x in (0, 1e-7, 1e-5):
            point = replace(r, primal=[1e-3*x, x, 2])
            self.assertEqual(bool(registry._optimality_failure(context.solves[-1].problem, point)), x == 1e-5)
        _, r = solve("Positive Variables q,t; Variable z; Equations o,b; o..z=e=q*(1+t)+1e-3*t; "
                     "b..q*(1+t)=g=10; t.up=1e-4; q.l=10; Model m /all/; Solve m using nlp min z;", "ipopt")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value, 10, places=8)

    def test_returning_to_a_flat_start_does_not_confirm_a_saddle(self):
        _, r = solve("Variables x,y,z; Equations o,g; o.. z=e=-100*(sqr(y)*(sqr(1.5*x-y)-0.25*sqr(y))"
                     "+0.1*power(x,6)+0.1*power(y,6)); g.. x+y=l=0; Model m /all/; Solve m using nlp max z;")
        if r.is_optimal:
            self.assertAlmostEqual(r.objective_value, 19.8895936159, places=5)

    def test_refinement_respects_descent_found_by_the_backend(self):
        # Along x = -y the negative fourth-order term beats the sixth powers.
        _, r = solve("Variables x,y,z; Equations o,g; o..z=e=-0.1*(cos(y)-1+0.5*sqr(y))"
                     "+0.1*power(x,6)+power(y,6)+sqr(x+y); g..x+y=g=0; "
                     "Model m/all/; Solve m using nlp min z;")
        if r.is_optimal:
            self.assertLess(r.objective_value, -1e-9)

    def test_restart_from_a_downhill_sample(self):
        for expr, best in (
            ("0.01*(sqr(x)*(sqr(0.3*y-x)-0.05*sqr(x))+power(x,8)+0.01*power(y,8))", -6.03948986e-8),
            ("100*(-0.5*power(x,6)+0.01*power(x,8))", -659179.6875),
            ("0.01*(sqr(x)*(sqr(2*y-x)-0.05*sqr(x))+power(x,6)+power(y,6))", -1.79556316e-7),
        ):
            _, r = solve(f"Variables x,y,z; Equation o; o.. z=e={expr}; Model m /all/; Solve m using nlp min z;")
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value / best, 1, places=6)

    def test_restart_after_scaling_returns_to_a_flat_valley(self):
        _, r = solve("Variables x,y,z; Equations o,g; o..z=e=0.01*(sqr(y)*power(x,4)-0.1*sqr(x)*power(y,4)"
                     "+0.01*power(x,10)+0.1*power(y,10)); g..x+y=g=0; Model m/all/; Solve m using nlp min z;")
        self.assertTrue(r.is_optimal, r.message)
        self.assertAlmostEqual(r.objective_value / -1.837117221e-8, 1, places=5)

    def test_convex_bound_at_the_iteration_limit_and_with_dependent_rows(self):
        for solver in (None, "ipopt"):
            _, r = solve("Variables x,z; Equation o; o.. z=e=0.01*sqr(x-3); x.l=1000; option iterlim=4; "
                         "Model m /all/; Solve m using nlp min z;", solver)
            self.assertTrue(r.is_optimal, r.message)
            self.assertAlmostEqual(r.objective_value, 0)
            context, r = solve("Variables x,y,z; Equations o,a,b; o.. z=e=-1e-8*(sqr(x-10000)+sqr(y-10000)); "
                               "a.. x+y=e=20000; b.. 2*x+2*y=e=40000; y.l=20000; "
                               "Model m /all/; Solve m using nlp max z;", solver)
            if r.is_optimal or solver is None:
                self.assertTrue(r.is_optimal, r.message)
                self.assertAlmostEqual(level(context, r, "x"), 1e4, places=4)

    def test_saturated_exponential_still_has_a_descent_direction(self):
        context, r = solve("Variables x,z; Equation o; o.. z=e=1e-6*(1-exp(-sqr((x-10)/5))); "
                           "x.l=100; x.lo=1e-5; x.up=200; option iterlim=80; Model m /all/; "
                           "Solve m using nlp min z;", "ipopt")
        if r.is_optimal:
            self.assertAlmostEqual(level(context, r, "x"), 10, places=3)

    def test_derivative_allocation_failure(self):
        with patch("opengams.solvers.nlsystem.CompiledNLSystem", side_effect=MemoryError):
            with self.assertRaisesRegex(SolverError, "dense Hessian"):
                solve(SAVING, "ipopt")

    def test_ipopt_is_the_default_for_small_models(self):
        context, result = solve(SAVING)
        self.assertEqual((result.solver_name, result.model_status), ("ipopt", ModelStatus.LOCALLY_OPTIMAL), result.message)
        self.assertAlmostEqual(level(context, result, "c1"), 5e7 / 1.96, delta=1.0)

    def test_a_steep_start_does_not_set_the_final_scale(self):
        for power, budget, start, weight in ((2, 1e5, 10, 0.5), (2, 1e5, 10, 1), (3, 1e6, 1, 1)):
            source = (f"Positive Variables a,b; Variable z; Equations u,c; u.. z=e=-{weight}*(a**(-{power})+b**(-{power})); "
                      f"c.. a+b=e={budget}; a.lo={start}; b.lo={start}; a.l={start}; b.l={budget-start}; "
                      "Model m /all/; Solve m using nlp max z;")
            context, result = solve(source, "ipopt")
            self.assertTrue(result.is_optimal, result.message)
            self.assertAlmostEqual(level(context, result, "a") / budget, 0.5, places=6)
            self.assertAlmostEqual(result.duals[1] / (weight * power * (budget / 2)**(-power - 1)), 1, places=4)

    def test_scaled_retry_preserves_interrupt_status(self):
        for status in (SolveStatus.ITERATION_INTERRUPT, SolveStatus.RESOURCE_INTERRUPT):
            first = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.LOCALLY_OPTIMAL, -4e-10, [-4e-10, 5e4, 5e4])
            second = SolveResult("ipopt", status, ModelStatus.ERROR_UNKNOWN, iterations=2)
            with patch.object(IPOPTSolver, "_solve_in_units", side_effect=[ipopt._Attempt(first), ipopt._Attempt(second)]):
                _, result = solve(CURVED % {"budget": "1e5"}, "ipopt")
            self.assertFalse(result.is_optimal)
            self.assertEqual(result.solve_status, status)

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

    def test_a_fixed_term_does_not_hide_a_tiny_objective(self):
        for solver in (None, "ipopt"):
            context, result = solve(FIXED_TERM, solver)
            self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
            self.assertAlmostEqual(level(context, result, "c1"), 5e5, delta=1.0)

    def test_values_in_millions(self):
        context, result = solve(CGE % {"how": "cns", "obj": ""}, "ipopt")
        self.assertEqual(result.model_status, ModelStatus.SOLVED, result.message)
        self.assertAlmostEqual(level(context, result, "x(agr)") / 61936810.0, 1.0, places=6)
        self.assertAlmostEqual(level(context, result, "pf(cap)"), 0.9090909, places=6)

    def test_another_formulation_gives_rejected_points_no_second_chance(self):
        # Unbounded below, with inflections at x = 2*pi*k, one of which a solve in other units runs into
        for fill in (0, 497, 498, 600):
            for steep, y in (("sqr(1e4*w)", "y.fx(i) = 0;"), ("sqr(sin(w/0.0001))", "y.l(i) = 0.5;")):
                for solver in (None, "ipopt"):
                    with self.subTest(fill=fill, steep=steep, solver=solver):
                        _, result = solve(
                            f"Set i / 1*{max(fill, 1)} /; Variables x, w, z, y(i); Equation e; e.. z =e= -0.1*sqr(x - sin(x)) "
                            f"+ {steep}" + " + sum(i, sqr(y(i) - 0.5))" * (fill > 0) + f"; {y} "
                            "Model m /all/; Solve m using nlp minimizing z;", solver)
                        self.assertFalse(result.is_optimal, result.message)

    def test_a_valley_between_two_samples_of_the_descent_check(self):
        for objective, best in (("power(8*x, 24)*(sqr(8*x) - 1) + sqr(y)", -0.0294382082), ("5e-5*power(x, 6)*(sqr(x) - 1) + sqr(y)", -5.2734375e-6)):
            for sign, sense in (("", "min"), ("-", "max")):
                with self.subTest(objective=objective, sense=sense):
                    _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= {sign}({objective}); Model m /all/; Solve m using nlp {sense} z;")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    self.assertAlmostEqual(abs(result.objective_value), -best, places=8)

    def test_a_better_point_beyond_the_directions_of_the_descent_check(self):
        # x = y = 0 is stationary, and the objective falls only along y = x/2, y = x**3 and y = 0.3*x
        for objective, best in (
            ("sqr(x)*(sqr(2*y - x) - 0.25*sqr(x) + power(x, 4))", -1 / 432),
            ("sqr(y - power(x, 3)) + power(x, 6)*(sqr(x) - 0.5)", -27 / 4096),
            ("sqr(y)*(sqr(0.3*x - y) - 0.25*sqr(y)) + power(x, 8) + 0.01*power(y, 8)", -8.46117e-6),
            ("100*(sqr(x)*(sqr(0.3*y - x) - 0.05*sqr(x)) + 0.1*power(x, 12) + 0.1*power(y, 12))", -1.3402948e-3),
        ):
            for sign, sense in (("", "min"), ("-", "max")):
                with self.subTest(objective=objective, sense=sense):
                    _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= {sign}({objective}); Model m /all/; Solve m using nlp {sense} z;")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    self.assertAlmostEqual(abs(result.objective_value), -best, delta=1e-7)

    def test_a_start_at_a_kink(self):
        # The curvature at x = y = 0 is that of one side
        for kind in ("nlp", "dnlp"):
            for sign, sense in (("", "min"), ("-", "max")):
                with self.subTest(kind=kind, sense=sense):
                    _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= {sign}(sqr(x) + sqr(y) - max(0, 4*x*y)); x.lo = -1; y.lo = -1; "
                                      f"x.up = 1; y.up = 1; Model m /all/; Solve m using {kind} {sense} z;")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    self.assertAlmostEqual(abs(result.objective_value), 2, places=6)
        for objective, sense, limits, best in (  # IPOPT ends at the kink from another start
            ("min(sqr(x - 1) + 2*sqr(y - 1), sqr(x - 1 - 4*(y - 1)) - sqr(y - 1))", "min", "x.lo = 0; x.up = 2; y.lo = 0; y.up = 2;", -1 / 15),
            ("max(0, 6*x*y - 6*sqr(y)) - sqr(x) - 2*sqr(y)", "max", "x.lo = -1; x.up = 1; y.lo = -1; y.up = 1; x.l = 1; y.l = 0.1;", 1 / 8),
            ("sqr(x) + sqr(y) - 2*signpower(x + y, 2) + power(x, 4) + power(y, 4)", "min", "", -4.5),  # only the curvature jumps
            ("2*sqr(x - y) + sqr(arctan2(-x*y, -1))", "min", "x.lo = -1; x.up = 1; y.lo = -1; y.up = 1;", 9*math.pi**2/16),
        ):
            with self.subTest(objective=objective):
                _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= {objective}; {limits} Model m /all/; Solve m using dnlp {sense} z;")
                self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                self.assertAlmostEqual(result.objective_value, best, places=6)
        for objective, low, up, best in (
            ("sqr(x) + sqr(y) - max(0, 4*x*y)", -1, 1, -2),
            ("min(sqr(x - 1) + 2*sqr(y - 1), sqr(x - 1 - 4*(y - 1)) - sqr(y - 1))", 0, 2, -1 / 15),
        ):
            for limit in range(3, 40):  # with too few iterations left for auglag the point is not confirmed
                with self.subTest(objective=objective, iterlim=limit):
                    _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= {objective}; x.lo = {low}; y.lo = {low}; "
                                      f"x.up = {up}; y.up = {up}; option iterlim = {limit}; Model m /all/; Solve m using dnlp min z;")
                    self.assertFalse(result.is_optimal and result.objective_value > best + 1e-6, result.message)
        # No solver confirms this one, but a feasible point is reported
        _, result = solve("Variables x, y, z; Equation e; e.. z =e= abs(x) + sqr(y); option iterlim = 3200; Model m /all/; Solve m using dnlp min z;")
        self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)
        self.assertAlmostEqual(result.objective_value, 0)

    def test_a_better_point_found_as_the_limit_runs_out(self):
        for limit in (15, 25, 26, 40):
            with self.subTest(iterlim=limit):
                _, result = solve(f"Variables x, y, z; Equation e; e.. z =e= sqr(y - power(x, 3)) + power(x, 6)*(sqr(x) - 0.5); option iterlim = {limit}; "
                                  "Model m /all/; Solve m using nlp min z;")
                self.assertLessEqual(result.iterations, limit)
                self.assertLess(result.objective_value, -1e-4)
                if limit < 20:
                    self.assertEqual(result.solve_status, SolveStatus.ITERATION_INTERRUPT)
                    self.assertFalse(result.is_optimal)

    def test_verdicts_after_a_better_point(self):
        """The first point is a flat one at 0, auglag finds -5, and IPOPT continues from there."""
        def result(solver, status, value, **more):
            return SolveResult(solver, SolveStatus.NORMAL_COMPLETION, status, value, [value, value], [0.0, 0.0], [value, value], [1.0, 1.0], **more)

        optimal, open_, unbounded = ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTERMEDIATE_NONOPTIMAL, ModelStatus.UNBOUNDED
        for second, third, descent, status, value in (
            (open_, (unbounded, -9.0), False, unbounded, -9.0),
            (open_, (optimal, 0.0), False, optimal, 0.0),  # back at the first point
            (open_, (optimal, 3.0), False, open_, -5.0),
            (open_, (ModelStatus.ERROR_UNKNOWN, 3.0), False, open_, -5.0),
            (optimal, (ModelStatus.ERROR_UNKNOWN, 3.0), False, optimal, -5.0),
            (optimal, (optimal, 3.0), True, open_, -5.0),  # auglag stopped at a saddle
        ):
            answers = iter([result("ipopt", optimal, 0.0, degenerate=True), result("auglag", second, -5.0), result("ipopt", *third)])
            with self.subTest(second=second, third=third, descent=descent), \
                    patch.object(registry.SolverRegistry, "_refine", lambda _, p, result, timer: result), \
                    patch.object(registry.SolverRegistry, "_solve", lambda *_: next(answers)), \
                    patch.object(registry, "recheck_minimum", lambda *_: (False, descent)):
                # The slack of the row, whose multiplier is not zero, is no violation
                _, got = solve("Variables x, z; Equations e, f; e.. z =e= x; f.. x =l= 10; x.lo = -10; Model m /all/; Solve m using nlp min z;")
                self.assertEqual((got.model_status, got.objective_value), (status, value))

    def test_tiny_objectives_without_a_minimum(self):
        for objective, start in (("power(x - 3, 3)", 3), ("-sqr(x - 2)", 2), ("sqr(w) - sqr(x)", 0), ("x - sin(x)", 0)):
            for solver in (None, "ipopt"):
                with self.subTest(objective=objective, solver=solver):
                    _, result = solve(f"Variables x, w, z; Equation e; e.. z =e= 1e-8*({objective} + sqr(1e4*(w - 1))); "
                                      f"x.l = {start}; w.l = 1; Model m /all/; Solve m using nlp minimizing z;", solver)
                    self.assertFalse(result.is_optimal, result.message)

    def test_the_worst_point_of_a_tiny_objective_is_no_optimum(self):
        context, result = solve(
            "Positive Variables a, b; Variable z; Equations e, g; e.. z =e= 1e-9*(log(a) + log(b)); g.. a + b =e= 2e6; "
            "a.lo = 1e3; b.lo = 1e3; a.l = 1e6; b.l = 1e6; Model m /all/; Solve m using nlp min z;")
        if result.is_optimal:
            self.assertAlmostEqual(min(level(context, result, name) for name in "ab"), 1e3, delta=1.0)

    def check_marginals(self, context, result):
        """c - A'y - rc = 0 in the model's own units, relative to the largest term of each variable."""
        problem = context.solves[-1].problem
        terms = [[1.0 if v.col == problem.objective_col else 0.0, -rc] for v, rc in zip(problem.variables, result.reduced_costs)]
        for eq in problem.equations:
            for col, slope in eq.all_slopes(result.primal).items():
                terms[col].append(-result.duals[eq.row] * slope)
        for v, parts in zip(problem.variables, terms):
            self.assertLessEqual(abs(sum(parts)), 1e-5 * max(map(abs, parts)), (v.full_name, parts))

    def test_marginals_of_a_tiny_objective(self):
        for sense in ("max", "min"):
            for coef in (2, -2):
                for bounds, marginal in (("z.up = 1e-5; z.lo = -1e-5;", 1.0), ("", 0.0), ("k.fx = 3;", 0.0)):
                    with self.subTest(sense=sense, coef=coef, bounds=bounds):
                        context, result = solve(
                            f"Variables x, k, z; Equation e; e.. {coef}*z =e= 1e-5*x + 1e-6*k; x.lo = -10; x.up = 10; "
                            f"k.lo = -1; k.up = 1; {bounds} Model m /all/; Solve m using nlp {sense} z;", "ipopt")
                        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                        if not RUST:  # the Python engine names the way that it took
                            self.assertIn("objective scaled", result.message)
                        z = context.solves[-1].problem.objective_col
                        self.assertAlmostEqual(result.reduced_costs[z], marginal, places=5)
                        self.check_marginals(context, result)

    def test_marginals_with_variables_in_other_units(self):
        real, attempts = IPOPTSolver._solve, []

        def tiny_steps_first(solver, problem):
            attempt = real(solver, problem)
            attempts.append(attempt)
            if len(attempts) == 1:  # which IPOPT does here on its own, but not in every version
                attempt.tiny_steps, attempt.result.model_status = True, ModelStatus.ERROR_UNKNOWN
            return attempt

        for sense, sign in (("min", "1"), ("max", "(-1)")):
            for cap in (245, 250, 260):
                with self.subTest(sense=sense, cap=cap):
                    attempts.clear()
                    with patch.object(IPOPTSolver, "_solve", tiny_steps_first):
                        context, result = solve(SAM % {"sense": sense, "sign": sign, "cap": cap}, "ipopt")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    if not RUST:  # the first attempt above is one of the Python engine
                        self.assertIn("variables counted", result.message)
                    self.check_marginals(context, result)

    def test_equation_levels_after_a_change_of_units(self):
        # .l, .lo and .up are those of the row as written, with its constants on the right
        for source, old, new, note, expected in (
            (CURVED % {"budget": "1e6"}, "Model m /all/;",
             "Equation row; row.. sqr(c1/1e5) + 5 =l= 3*c1/1e5 + 30; Model m /all/;", "objective scaled", (10.0, -math.inf, 25.0)),
            (CGE % {"how": "cns", "obj": ""}, "eqx(i).. x(i) =e= ", "eqx(i).. x(i) + 5 =e= 6 + ", "variables counted", (1.0, 1.0, 1.0)),
        ):
            with self.subTest(note=note):
                self.assertIn(old, source)
                row = "row" if "Equation row" in new else "eqx.%s('agr')"
                read = "".join(f" Scalar {key}; {key} = {row % key if '%' in row else f'{row}.{key}'};" for key in ("l", "lo", "up"))
                context, result = solve(source.replace(old, new) + read, "ipopt")
                self.assertTrue(result.is_optimal, result.message)
                if not RUST:  # the Python engine names the way that it took
                    self.assertIn(note, result.message)
                for key, value in zip(("l", "lo", "up"), expected):
                    self.assertAlmostEqual(context.params[key].get(()), value, places=4, msg=key)

    def test_definite_verdicts_are_kept(self):
        for source, solver, status in (
            ("Variables x, z; Equation e; e.. z =e= 1e-8*x; Model m /all/; Solve m using nlp max z;",
             None, ModelStatus.UNBOUNDED),
            ("Variables x, y, z; Equations o, e1, e2, e3; x.lo = 1; y.l = 1; o.. z =e= -sqr(x); e1.. y =e= 1; "
             "e2.. 2*y =e= 2; e3.. 3*y =e= 3; Model m /all/; Solve m using nlp min z;", None, ModelStatus.UNBOUNDED),
            ("Variables x, z; Equations a, b, e; a.. x =g= 2; b.. x =l= 1; e.. z =e= 1e-8*x; option iterlim = 13; "
             "Model m /all/; Solve m using nlp min z;", "ipopt", ModelStatus.LOCALLY_INFEASIBLE),
        ):
            with self.subTest(source=source):
                _, result = solve(source, solver)
                self.assertEqual(result.model_status, status, result.message)

    def test_square_models_with_a_dummy_objective(self):
        # As MANAGE solves its model again after CNS failed. Every feasible point is optimal, so rounding elsewhere is irrelevant
        model = ("Variables x, y, dummy; Equations e1, e2, o; e1.. x*x/3 - 2*x*(1/3) =e= 1e5; e2.. y =e= (0.1 + 0.2)*x*y - 0.3*x*y + 5; "
                 "o.. dummy =e= %s; x.l = 500; y.l = 5; Model m /all/; Solve m using dnlp maximizing dummy;")
        _, result = solve(model % "0")
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
        context, result = solve("Variables x, p, dummy; Equations e, o; e.. sqr(x) =e= 4; o.. 2*dummy =e= 6*p; p.fx = 3; x.l = 1; "
                                "Model m /all/; Solve m using nlp minimizing dummy;")
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
        self.assertAlmostEqual(result.objective_value, 9)
        self.assertAlmostEqual(level(context, result, "x"), 2)
        self.check_marginals(context, result)
        # IPOPT does not see the objective, and what it reports when a limit ends the solve is complete
        for rows, limit, status, value in (
            ("e.. sqr(x) + sqr(y) =l= 4; o.. 1e-6*dummy =e= 0; x.l = 1;", 10, ModelStatus.LOCALLY_OPTIMAL, 0),
            ("e.. sqr(x) =e= 4; o.. dummy =e= 7; x.l = 1; dummy.l = 7;", 1, None, 7),
            ("e.. sqr(x) =e= -1; o.. dummy =e= 7; x.l = 1;", 10, ModelStatus.LOCALLY_INFEASIBLE, 7),
        ):
            with self.subTest(rows=rows):
                _, result = solve(f"Variables x, y, dummy; Equations e, o; {rows} option iterlim = {limit}; "
                                  "Model m /all/; Solve m using dnlp maximizing dummy;")
                if status:
                    self.assertEqual(result.model_status, status, result.message)
                self.assertAlmostEqual(result.objective_value, value, places=5)
                self.assertLessEqual(result.iterations, limit)
        _, result = solve(model % "-sqr(y - 5)")
        self.assertEqual(result.model_status, ModelStatus.INTERMEDIATE_NONOPTIMAL, result.message)
        # Floats lose the 1, and with it a variable, the objective or a violation that a bound does not let x repair
        for rows in (
            "e.. x + (1e16 + 1 - 1e16)*y =e= 2; o.. dummy =e= 0; y.lo = 1; y.up = 3;",
            "e.. sqr(x) =l= 1; o.. dummy =e= (1e16 + 1 - 1e16)*x;",
            "e.. x =e= (1e16 + 1 - 1e16)*x + 1e-8*(1 - x); o.. dummy =e= 0;",
            "e.. x =e= (1e16 + 1 - 1e16)*x + 1e-8*(1 - sqr(x)); o.. dummy =e= 0;",
            "e.. y =e= 1; o.. dummy =e= (1e16 + 1 - 1e16)*dummy + 1e-8*(1 - dummy); dummy.up = 0.5;",
            # Another variable is so large, or so steep, that it hides the difference from a tolerance
            "e.. y + x =e= (1e16 + 1 - 1e16)*x + 1e-8*(1 - x) + 1e9; o.. dummy =e= 0; y.fx = 1e9;",
            "e.. y + 1e-6*x =e= (1e16 + 1 - 1e16)*1e-6*x + 1e-10*(1 - x); o.. dummy =e= 0; y.fx = 0; x.up = 0.5;",
            "e.. x + (1e16 + 1 - 1e16)*5e-10*x =e= 1e6; o.. dummy =e= 0; x.lo = 1e6;",
            "e.. x + (1e16 + 1 - 1e16)*5e-10*x =l= 1e6; o.. dummy =e= 0; x.lo = 1e6;",
        ):
            with self.subTest(rows=rows):
                _, result = solve(f"Variables x, y, dummy; Equations e, o; {rows} Model m /all/; Solve m using nlp maximizing dummy;")
                self.assertFalse(result.is_optimal, result.message)

    def test_bounds_far_from_the_start_do_not_mislead_a_square_model(self):
        model = ("Variables x, y, dummy; Equations a, b, o; a.. x + power(x, 3) =e= 18; b.. exp(0.3*y) + 0.9*x =e= 2.4; "
                 "o.. dummy =e= 0; x.l = 0.1; y.l = -1; %s Model m /all/; Solve m using dnlp maximizing dummy;")
        for bounds in ("", "x.lo = 1e-16;", "x.lo = 1e-10; y.lo = -1e10;"):
            with self.subTest(bounds=bounds):  # IPOPT used to call this infeasible, but not without the bounds
                context, result = solve(model % bounds, "ipopt")
                self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                self.assertAlmostEqual(level(context, result, "x"), 2.493656, places=5)
        for bounds in ("x.lo = 2.6; x.l = 2.6;", "x.up = 2.4;", "y.lo = -6;"):  # the only solution is outside
            with self.subTest(bounds=bounds):
                self.assertFalse(solve(model % bounds)[1].is_optimal)

    def test_the_attempts_at_a_constant_objective_share_the_limit(self):
        tried = []

        def fail(solver, problem, used):
            limit, options = problem.options["iterlim"], problem.options.get("ipopt_options", {})
            tried.append((limit, "strict" if "gamma_phi" in options else problem.problem_type.value))
            return ipopt._Attempt(SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN, iterations=used(limit)))

        model = "Variables x, d; Equations e, o; e.. sqr(x) =e= 4; o.. d =e= 0; option iterlim = %d; Model m /all/; Solve m using nlp min d;"
        for limit, used, expected in (
            (200, lambda limit: limit, [(200, "cns")]),
            (999, lambda limit: 40, [(999, "cns"), (959, "nlp")]),
            (1000, lambda limit: limit, [(50, "cns"), (50, "strict"), (900, "cns")]),
            (1000, lambda limit: min(limit, 60), [(50, "cns"), (50, "strict"), (900, "cns"), (840, "nlp")]),
            (1000, lambda limit: 40, [(50, "cns"), (50, "strict"), (920, "nlp")]),
        ):
            with self.subTest(limit=limit, expected=expected), patch.object(IPOPTSolver, "_solve", lambda *args, used=used: fail(*args, used)):
                tried.clear()
                _, result = solve(model % limit, "ipopt")
                self.assertEqual(tried, expected)
                self.assertEqual(result.iterations, sum(used(cap) for cap, _ in expected))

    def test_the_usual_way_still_comes_first(self):
        # With the strict line search, IPOPT loses its way here
        for rows, iterations in (
            ("f.. log(x) + log(y) =e= 2*log(5); o.. z =e= 1; x.lo = 0; y.lo = 0; x.up = 30; y.up = 30; x.l = 0.1; y.l = 30;", (100, 1000)),
            ("f.. log(x) =e= 0; g.. exp(y) + 50*x =e= 50 + exp(3); o.. z =e= 0; x.lo = 1e-16; y.lo = 1e-16; x.l = 30; y.l = 1;", (20, 100)),
        ):
            for limit in iterations:
                with self.subTest(rows=rows, limit=limit):
                    names = "f, g, o" if "g.." in rows else "f, o"
                    _, result = solve(f"Variables x, y, z; Equations {names}; {rows} option iterlim = {limit}; "
                                      "Model m /all/; Solve m using nlp minimizing z;", "ipopt")
                    self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL, result.message)
                    self.assertLess(result.iterations, 50)

    def test_the_time_limit_starts_after_the_equations_are_compiled(self):
        from opengams.solvers import nlsystem  # needs numpy

        compile_ = nlsystem.CompiledNLSystem.__init__

        now = 0.0

        def slow(self, problem):
            nonlocal now
            now += 100
            compile_(self, problem)

        with patch.object(time, "perf_counter", lambda: now), patch.object(nlsystem.CompiledNLSystem, "__init__", slow):
            for source in ("Variable x; Equation e; e.. sqr(x) =e= 4; x.l = 1; Model m /all/; Solve m using cns;",
                           "Variable x; Equation e; e.. x =n= 4; Model m /e.x/; Solve m using mcp;",
                           CURVED % {"budget": "1e5"}):
                _, result = solve("option reslim=1; " + source, "ipopt")
                self.assertTrue(result.is_optimal, result.message)
            self.assertIn("objective scaled", result.message)

            timer = ipopt.SolveTimer()
            context, result = solve("option reslim=1; " + SAVING, "ipopt")
            first = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.ERROR_UNKNOWN)
            def check(session, run, found_elsewhere):
                self.assertTrue(found_elsewhere)
                self.assertEqual(session.deadline - now, 1)
                return run, True, ""
            with patch.object(ipopt._Session, "confirm_minimum", check):
                self.assertEqual(ipopt.recheck_minimum(context.solves[-1].problem, first, result, timer), (True, False))

    def test_results_without_a_point(self):
        empty = SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.ERROR_UNKNOWN)
        with patch.object(IPOPTSolver, "_solve", lambda self, problem: ipopt._Attempt(empty, tiny_steps=True)):
            self.assertIs(solve(SAVING, "ipopt")[1], empty)

        def solve_scaled(solver, problem, real=IPOPTSolver._solve):
            if problem.equations[0].nl_node.referenced_vars() and problem.equations[0].exact is None:
                return ipopt._Attempt(SolveResult("ipopt", SolveStatus.NORMAL_COMPLETION, ModelStatus.UNBOUNDED))
            return real(solver, problem)

        with patch.object(IPOPTSolver, "_solve", solve_scaled):
            self.assertEqual(solve(CURVED % {"budget": "1e6"}, "ipopt")[1].model_status, ModelStatus.UNBOUNDED)

    def test_all_attempts_share_the_limits(self):
        used = []

        def counted(method):
            def run(*args, **kwargs):
                outcome = method(*args, **kwargs)
                used.append(outcome.iterations)
                return outcome
            return run

        square = "Variables x, y; Equations a, b; a.. x*y =e= 2; b.. sqr(x) + y =e= 30; Model m /all/; Solve m using cns;"
        sources = {
            "abs": "Variables x, z; Equation e; e.. z =e= abs(x) + 1e-6*sqr(x); x.lo = -10; x.up = 10; x.l = 5; "
                   "Model m /all/; Solve m using dnlp min z;",
            "plain": "Variables x, z; Equation e; e.. z =e= sqr(x - 2); Model m /all/; Solve m using nlp min z;",
            "curved": CURVED % {"budget": "1e6"}, "cge": CGE % {"how": "nlp minimizing dum", "obj": ", obj"}, "cns": square,
        }
        with patch.object(ipopt._Session, "_run", counted(ipopt._Session._run)), \
                patch.object(AugmentedLagrangianNLPSolver, "solve", counted(AugmentedLagrangianNLPSolver.solve)), \
                patch.object(SemismoothMCPSolver, "solve", counted(SemismoothMCPSolver.solve)):
            for name, source in sources.items():
                for limit in (1, 2, 20, 60, 3500):
                    for solver in (None, "ipopt"):
                        with self.subTest(model=name, limit=limit, solver=solver):
                            used.clear()
                            _, result = solve(f"option iterlim = {limit}; {source}", solver)
                            if not RUST:  # the calls of the solvers in Python
                                self.assertEqual(result.iterations, sum(used), used)
                            self.assertLessEqual(result.iterations, limit, used)
                used.clear()
                solve(f"option reslim = 0; {source}")
                if not RUST:
                    self.assertEqual(len(used), 1, name)


if __name__ == "__main__":
    unittest.main()
