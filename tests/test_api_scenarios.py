"""Changing data and reusing a Python model."""

import copy
import math
import pickle
import unittest
import warnings

from opengams import Container, Equation, Model, Parameter, Set, Sum, Variable, exp, log, run_gams, sqr, sqrt
from opengams.errors import EvaluationError, ModelError
from opengams.solvers.external import export_cplex_lp, export_mps


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.c = Container()
        self.i = Set(self.c, "i", ["a", "b"])
        self.p = Parameter(self.c, "p", [self.i], {"a": 4})
        self.x = Variable(self.c, "x")
        self.z = Variable(self.c, "z")
        self.e = Equation(self.c, "e")
        self.f = Equation(self.c, "f")
        self.model = Model(self.c, "demo", objective=self.z)

    def test_shared_value_and_exports(self):
        value = self.p["A"]
        self.e.define(self.x == value)
        self.f.define(self.z == value * self.x)
        self.assertEqual(self.model.solve().objective_value, 16)
        old = self.model.last_problem
        self.p["a"] = 9
        self.assertEqual(run_gams(self.model.to_gams()).solves[0].result.objective_value, 81)
        self.assertEqual(self.model.solve().objective_value, 81)
        new = self.model.last_problem
        for export in export_cplex_lp, export_mps:
            self.assertIn("-9.0", export(new).replace(" ", ""))
            self.assertIn("-4.0", export(old).replace(" ", ""))
        self.assertEqual(old.equations[0].exact().value_at([0, 0]), -4)
        self.assertEqual(new.equations[0].exact().value_at([0, 0]), -9)

    def test_zero_coefficients_scalar_and_nonlinear_operations(self):
        scale = Parameter(self.c, "scale", records=2)
        self.e.define(self.x == scale)
        amount = self.p["b"] * self.x
        self.f.define(self.z == -(1 - amount / scale) + sqrt(self.p["a"]) + sqr(scale) + exp(log(scale)))
        self.assertEqual(self.model.solve().objective_value, 7)
        scale[()] = 3
        self.p["b"] = 5
        self.p.records["a",] = 9
        self.assertAlmostEqual(self.model.solve().objective_value, 19)
        self.f.define(self.z == self.x ** self.p["b"])
        self.p["b"] = 1
        self.assertEqual(self.model.solve().objective_value, 3)
        scale[()] = 0
        self.f.define(self.z == amount / self.p["b"])
        self.p["b"] = 0
        with self.assertRaisesRegex(EvaluationError, "Division by zero"):
            self.model.solve()

    def test_python_calculations_and_choices(self):
        p = self.p
        self.e.define(lambda: self.x == math.sqrt(p["a"]))
        self.f.define(lambda: self.z == self.x + max(p["a"], 3) if p["a"] > 0 else self.z == 10)
        for value, expected in [(4, 6), (1, 4), (0, 10), (9, 12)]:
            p["a"] = value
            self.assertEqual(self.model.solve().objective_value, expected)
        # Python has already computed the number and chosen the branch.
        self.e.define(self.x == math.sqrt(p["a"]))
        self.f.define(self.z == self.x + 1 if p["a"] > 3 else self.z == 0)
        p["a"] = 1
        self.assertEqual(self.model.solve().objective_value, 4)

    def test_python_selects_an_operand_once(self):
        p = self.p
        self.e.define(self.x == max(p["a"], 3))  # selects the reference
        self.f.define(self.z == self.x + max(p["b"], 3))  # selects the number 3
        p["a"], p["b"] = 9, 10
        self.assertEqual(self.model.solve().objective_value, 12)

    def test_numeric_reads_reports_and_bounds(self):
        p, x = self.p, self.x
        self.e.define(self.z == -x)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            for n in (4, 9):
                p["a"] = n
                value = p["a"]
                self.assertEqual(float(value), n)
                self.assertEqual(f"{value:.2f}", f"{n:.2f}")
                self.assertEqual(sum(p[k] for k in self.i), n)
                self.assertTrue(value > 3 and value != 1 and value <= n)
                self.assertEqual((value / 2 + 1) * 2 - 2, n)
                self.assertEqual(math.sqrt(value) ** 2, n)
                x.up[()] = value
                self.assertEqual(self.model.solve().objective_value, -n)
                for saved in copy.copy(value), copy.deepcopy(value), pickle.loads(pickle.dumps(value)):
                    self.assertEqual(saved, n)

    def test_numpy(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy is optional")
        np.testing.assert_equal(np.sqrt([self.p[k] for k in self.i]), [2, 0])
        np.testing.assert_equal(self.p["a"] * np.array([1, 2]), [4, 8])

    def test_copy_and_pickle_of_equations(self):
        self.e.define(self.z == Sum(self.p[k] * self.x for k in self.i))
        self.x.fix((), 2)
        for model in copy.deepcopy(self.model), pickle.loads(pickle.dumps(self.model)):
            model.container.parameters["p"]["a"] = 9
            self.assertEqual(model.solve().objective_value, 18)
        self.assertEqual(self.model.solve().objective_value, 8)

    def test_current_set_and_data_match_gams(self):
        i, p = self.i, self.p
        x = Variable(self.c, "amount", domain=[i])
        rows = Equation(self.c, "row", [i])
        rows.define(lambda k: x[k] == p[k])
        self.e.define(lambda: self.z == Sum(p[k] * x[k] for k in i))
        gams = run_gams("""
            Set i /a,b,c/, active(i) /a,b/; Parameter p(i) /a 4/;
            Variables amount(i), z; Equations row(i), e;
            row(active).. amount(active) =e= p(active);
            e.. z =e= sum(active, p(active)*amount(active));
            Model demo /all/; solve demo using lp minimizing z;
            active(i) = no; solve demo using lp minimizing z;
            active('b') = yes; active('c') = yes; p('b') = 9; p('c') = 2;
            solve demo using lp minimizing z;
        """)
        for step, members in enumerate([["a", "b"], [], ["b", "c"]]):
            i.records[:] = members
            if step == 2:
                p["b"], p["c"] = 9, 2
            result = self.model.solve()
            self.assertEqual(result.objective_value, gams.solves[step].result.objective_value)
            self.assertEqual([eq.indices for eq in self.model.last_problem.equations if eq.symbol == "row"],
                             [(k,) for k in members])
        self.assertEqual(run_gams(self.model.to_gams()).solves[0].result.objective_value, 85)

    def test_fixed_python_loop_and_bad_definition(self):
        self.e.define(self.z == Sum(self.p[k] for k in self.i))
        self.i.records.append("c")
        with self.assertRaisesRegex(ModelError, "define"):
            self.model.build_ir()
        self.e.define(lambda: True)
        with self.assertRaisesRegex(ModelError, "comparison"):
            self.model.build_ir()

    def test_empty_sum_and_unrelated_set_reads(self):
        active = Set(self.c, "active", [], [self.i])
        self.e.define(self.z == 1 + Sum(self.p[k] for k in active))
        self.assertEqual(self.model.solve().objective_value, 1)
        active.records.append("a")
        with self.assertRaisesRegex(ModelError, "active"):
            self.model.solve()
        self.e.define(lambda: self.z == 1 + Sum(self.p[k] for k in active))
        self.f.define(self.x == self.p["a"])
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(list(active), ["a"])
            active.records = ["b"]
            self.assertEqual(self.model.solve().objective_value, 1)
            active.records = ["a", "b"]
            self.assertEqual(self.model.solve().objective_value, 5)

    def test_indexed_rows_and_tuple_domains(self):
        links = Set(self.c, "links", [("a", "b")], [self.i, self.i])
        rows = Equation(self.c, "row", [links])
        rows["a", "b"] = self.z == self.p["a"]
        links.records[:] = [("b", "a")]
        with self.assertRaisesRegex(ModelError, "links"):
            self.model.solve()
        rows.define(lambda start, end: self.z == self.p[start] - self.p[end])
        self.assertEqual(self.model.solve().objective_value, -4)
        with self.assertRaisesRegex(ModelError, "individual rows"):
            rows["b", "a"] = self.z == 1

    def test_long_sum(self):
        self.e.define(self.z == Sum(self.p["a"] for _ in range(1500)))
        self.p["a"] = 9
        self.assertEqual(self.model.build_ir().equations[0].rhs, 13500)


class AttributeTest(unittest.TestCase):
    def test_solve_and_reassign(self):
        c = Container()
        i = Set(c, "i", ["NY"])
        x = Variable(c, "x", domain=[i])
        z = Variable(c, "z")
        e = Equation(c, "e", [i])
        e["NY"] = z == x["NY"]
        m = Model(c, "demo", objective=z, sense="max")
        x.set_upper("NY", 2)
        x.up["NY"] = 4
        self.assertEqual(m.solve().objective_value, 4)
        x.l["NY"] = 1
        self.assertEqual(m.build_ir().variables[0].initial, 1)
        for attr in x.up, x.lo, x.l, x.m, e.l, e.m:
            attr["NY",] = 8
            attr["ny"] = 5
            self.assertEqual(attr, {("ny",): 5})
            self.assertEqual(attr.get("NY"), 5)
            self.assertIn("NY", attr)
            self.assertEqual(attr.setdefault("Ny", 9), 5)
            self.assertEqual(attr.pop("NY"), 5)
            self.assertIsNone(attr.pop("NY", None))
            with self.assertRaises(KeyError):
                attr.pop("NY")
            self.assertFalse(attr)
        x.fix("NY", 2)
        x.up = {"NY": 4, ("ny",): 6}
        self.assertEqual(m.solve().objective_value, 6)
        self.assertEqual(len(x.records), 1)

    def test_update_copy_union_and_assignment(self):
        x = Variable(Container(), "x")
        x.up = {"NY": 1}
        x.up.update([("ny", 2), (("NY",), 3), ("ny", 4)])
        self.assertEqual(x.up, {("ny",): 4})
        for d in x.up.copy(), copy.copy(x.up), copy.deepcopy(x.up), pickle.loads(pickle.dumps(x.up)):
            d.update({"NY": 5, ("ny",): 6}, ny=7)
            self.assertEqual(d["NY"], 7)
            del d["ny"]
            self.assertFalse(d)
        self.assertEqual((x.up | {"NY": 5, ("ny",): 6})["NY"], 6)
        self.assertEqual(({("ny",): 3, "NY": 2} | x.up)["NY"], 4)
        x.up |= {"Ny": 8}
        self.assertEqual(x.up, {("ny",): 8})
        x.lo = {None: 2, (): 4, ("NY", "LA"): 3}
        self.assertEqual((x.lo[None], x.lo["ny", "la"]), (4, 3))
