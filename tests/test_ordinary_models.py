"""Ordinary models with known answers must keep their verdict: the checks may only withhold what is really in doubt.

The models are generated, so that each run covers many conditions, coefficients and types. They need no optional solver.
"""

import random
import unittest

from opengams import run_gams
from opengams.ir import ModelStatus

OPTIMAL, LOCAL = ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL


class OrdinaryModelTests(unittest.TestCase):
    def check(self, source: str, expected: float, statuses=(OPTIMAL,)) -> None:
        for solve in run_gams(source).solves:
            self.assertIn(solve.result.model_status, statuses, f"{solve.result.message}\n{source}")
            self.assertLessEqual(abs(solve.result.objective_value - expected), 1e-5 * max(1.0, abs(expected)), source)

    def test_conditions_on_sums_of_decimals(self):
        """Ties such as 0.01 + 0.02 and 0.03, shares that add up to 1, and functions of a parameter that is mostly 0."""
        r = random.Random(1)
        for seed in range(12):
            weights = [r.randint(1, 99) for _ in range(40)]
            values = ", ".join(f"{n + 1} {weight / 100}" for n, weight in enumerate(weights))
            for op in (">", "=", "<", ">="):
                condition = r.choice((f"p(i) + p(i+1) {op} r(i)", f"sum(j$(ord(j) <= ord(i)), s(j)) {op} 1", f"p(i)*7 {op} 0.07*w(i)",
                                      f"p(i) + p(i+1) - r(i) {op} 0.5", f"a(i) > 0 or p(i)*3 {op} 0.03*w(i)"))
                self.check(
                    f"Set i / 1*40 /; Alias (i, j); Parameter p(i) / {values} /, a(i) / 3 0.5 /, w(i), r(i), s(i); "
                    "w(i) = round(100*p(i)); r(i) = (w(i) + w(i+1))/100; s(i) = w(i)/sum(j, w(j)); "
                    "Positive Variable x(i); Variable z; x.up(i) = 1; Equations o, c(i); o.. z =e= sum(i, x(i)); "
                    f"c(i)$({condition}).. x(i) =l= 1; Model m / all /; Solve m using lp max z;", 40.0)
        for function in ("sin(a(i)) > 0", "cos(a(i)) < 1", "tan(a(i)) > 0", "arctan(a(i)) > 0", "errorf(a(i)) > 0.5", "a(i) > 0 or sin(b(i)) > 0"):
            self.check(
                "Set i / 1*4 /; Parameter a(i) / 2 0.5, 3 1 /, b(i) / 2 1, 3 1 /; Positive Variable x(i); Variable z; x.up(i) = 5; "
                f"Equations o, c(i); o.. z =e= sum(i, x(i)); c(i)$({function}).. x(i) =l= 1; Model m / all /; Solve m using lp max z;", 12.0)

    def test_linear_models_with_computed_coefficients(self):
        """The rows are built around the solution x(i) = ord(i), with prices of 1 in all of them."""
        for size in (3, 8, 30):
            for coefficient in ("sqrt(ord(i) + ord(j))/10", "exp(-0.05*ord(i)*ord(j))/5", "log(1 + ord(i)/ord(j))/9", "0.1*ord(i)/ord(j)"):
                source = (
                    f"Set i / 1*{size} /; Alias (i, j); Variables x(i), z; Equations o, e(i); "
                    f"e(i).. 10*x(i) + sum(j, {coefficient}*x(j)) =g= 10*ord(i) + sum(j, {coefficient}*ord(j)); "
                    f"o.. z =e= sum(i, 10*x(i) + sum(j, {coefficient}*x(j))) - sum(i, 10*ord(i) + sum(j, {coefficient}*ord(j))); "
                    "Model m / all /; Solve m using lp min z;")
                with self.subTest(size=size, coefficient=coefficient):
                    self.check(source, 0.0)

    def test_integer_and_nonlinear_models(self):
        """The best choices are found by trying all of them. No gap is allowed, but the accuracy of the solvers."""
        r = random.Random(2)
        for seed in range(15):
            size, scale = 3, r.choice((1, 1, 100, 10000))
            goals = [r.randint(5, 40) / 10 for _ in range(size)]
            weights = [r.randint(5, 30) / 10 * scale for _ in range(size)]
            costs = [r.randint(1, 60) / 10 * scale for _ in range(size)]
            offset = r.choice((0, 0, 1000, 1000000))
            best = offset + sum(min(cost, weight * goal**2) for goal, weight, cost in zip(goals, weights, costs))
            data = "; ".join(f"{name}('{n + 1}') = {value}" for name, values in (("g", goals), ("w", weights), ("k", costs))
                             for n, value in enumerate(values))
            declare = (f"Set i / 1*3 /; Parameters g(i), w(i), k(i); {data}; Positive Variable x(i); Binary Variable b(i); Variable z; x.up(i) = 5; "
                       "Equations o, u(i); u(i).. x(i) =l= 5*b(i); ")
            for kind, objective, statuses in (
                ("miqcp", "w(i)*sqr(x(i) - g(i)) + k(i)*b(i)", (OPTIMAL,)), ("minlp", "w(i)*power(x(i) - g(i), 2) + k(i)*b(i)", (OPTIMAL,)),
                ("mip", "w(i)*g(i)*(g(i) - x(i)) + k(i)*b(i)", (OPTIMAL,)), ("rminlp", "w(i)*sqr(x(i) - g(i))", (OPTIMAL, LOCAL)),
            ):
                limit = "x.up(i) = g(i); " if kind == "mip" else ""
                with self.subTest(seed=seed, kind=kind):
                    self.check(f"{declare} o.. z =e= {offset} + sum(i, {objective}); {limit}Model m / all /; m.optca = 0; m.optcr = 0; "
                               f"Solve m using {kind} min z;", offset if kind == "rminlp" else best, statuses)

    def test_nonlinear_models_with_constraints(self):
        """Spending an income on goods with given shares, and least squares on a plane."""
        r = random.Random(3)
        for size in (2, 5, 20):
            shares = [r.randint(1, 9) for _ in range(size)]
            expected = 100.0
            for share in shares:
                expected *= (share / sum(shares)) ** (share / sum(shares))
            data = ", ".join(f"{n + 1} {share}" for n, share in enumerate(shares))
            declare = f"Set i / 1*{size} /; Alias (i, j); Parameter v(i) / {data} /, s(i); s(i) = v(i)/sum(j, v(j)); Variables x(i), z; Equations o, c; "
            with self.subTest(size=size):
                self.check(f"{declare} x.lo(i) = 0.001; x.l(i) = 1; o.. z =e= prod(i, x(i)**s(i)); c.. sum(i, x(i)) =l= 100; "
                           "Model m / all /; Solve m using nlp max z;", expected, (OPTIMAL, LOCAL))
                self.check(f"{declare} o.. z =e= sum(i, sqr(x(i) - s(i))); c.. sum(i, x(i)) =e= 2; Model m / all /; Solve m using nlp min z;",
                           1.0 / size, (OPTIMAL, LOCAL))


if __name__ == "__main__":
    unittest.main()
