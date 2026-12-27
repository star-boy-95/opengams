"""Changing data and reusing a Python model."""

import copy
import enum
import gc
import json
import math
import pickle
import statistics
import unittest
import warnings
import weakref
from collections import OrderedDict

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

    def test_scenario_formulas(self):
        for formula, expected in (
            (lambda p: p, 70), (lambda p: 2 * p, 140), (lambda p: p * 2, 140),
            (lambda p: p + 1, 80), (lambda p: p / 2, 35), (lambda p: -(-p), 70),
            (lambda p: p * p, 490), (lambda p: p ** 2, 490),
        ):
            self.p["a"] = 3
            price = formula(self.p["a"])
            self.e.define(self.x == price)
            self.f.define(self.z == self.x * 10)
            self.assertAlmostEqual(self.model.solve().objective_value, formula(3) * 10)
            self.p["a"] = 7
            self.assertEqual(price, formula(3))
            for build in self.model.build_ir, self.model.solve, self.model.to_gams:
                with self.assertRaisesRegex(ModelError, "Equation 'e'.*parameter 'p'.*define.*lambda"):
                    build()
            self.e.define(lambda: self.x == formula(self.p["a"]))
            self.assertAlmostEqual(self.model.solve().objective_value, expected)

    def test_shared_formula_and_export_snapshots(self):
        cost = (1 + self.p["b"]) * self.p["a"]
        self.e.define(self.x == cost)
        self.f.define(self.z == cost * self.x)
        self.assertEqual(self.model.solve().objective_value, 16)
        old = self.model.last_problem
        self.p["a"] = 9
        self.e.define(lambda: self.x == self.p["a"])
        with self.assertRaisesRegex(ModelError, "Equation 'f'"):
            self.model.solve()
        self.f.define(lambda: self.z == self.x * self.p["a"])
        self.assertEqual(run_gams(self.model.to_gams()).solves[0].result.objective_value, 81)
        self.assertEqual(self.model.solve().objective_value, 81)
        new = self.model.last_problem
        for export in export_cplex_lp, export_mps:
            self.assertIn("-9.0", export(new).replace(" ", ""))
            self.assertIn("-4.0", export(old).replace(" ", ""))
        self.assertEqual(old.equations[0].exact().value_at([0, 0]), -4)
        self.assertEqual(new.equations[0].exact().value_at([0, 0]), -9)

    def test_all_numeric_operators_and_unchanged_data(self):
        p = self.p
        for formula in (
            lambda v: 1 + v, lambda v: 2 / v, lambda v: 2 ** v, lambda v: 1 - v,
            lambda v: v % 3, lambda v: 10 % v, lambda v: v // 2, lambda v: 30 // v,
            lambda v: abs(-v), lambda v: sum([1.0, v]),
            lambda v: exp(log(v)), lambda v: sqrt(sqr(v)),
        ):
            p["a"] = 4
            self.e.define(self.z == formula(p["a"]))
            p["A"] = 4
            self.model.build_ir()
            p["b"] += 1
            self.model.build_ir()
            p["a"] = 9
            with self.assertRaisesRegex(ModelError, "parameter 'p'.*'a'.*4.0 to 9.0"):
                self.model.build_ir()
        scale = Parameter(self.c, "scale", records=2)
        self.e.define(self.z == scale)
        scale[()] = 3
        with self.assertRaisesRegex(ModelError, "scale"):
            self.model.solve()

    def test_history_and_explicit_snapshot(self):
        p = self.p
        history = [p["a"]]
        p["a"] = 9
        history.append(p["a"])
        self.assertEqual(history, [4, 9])
        for total in sum(history), Sum(history):
            self.e.define(self.z == total)
            with self.assertRaisesRegex(ModelError, "float"):
                self.model.solve()
        self.e.define(self.z == sum(map(float, history)))
        self.assertEqual(self.model.solve().objective_value, 13)

    def test_reports_keep_no_container(self):
        c = Container()
        p = Parameter(c, "p", records=4)
        ref = weakref.ref(c)
        total = 0
        for _ in range(10000):
            total += p[()]
        self.assertEqual(total, 40000)
        del p, c
        gc.collect()
        self.assertIsNone(ref())

    def test_deleted_record_and_removed_or_replaced_parameter(self):
        self.e.define(self.z == 2 * self.p["a"] + 1)
        del self.p.records["a",]
        with self.assertRaises(ModelError):
            self.model.solve()
        self.e.define(self.z == self.p["a"])
        del self.c.parameters["p"]
        with self.assertRaises(ModelError):
            self.model.solve()
        Parameter(self.c, "p", [self.i], {"a": 8})
        with self.assertRaises(ModelError):
            self.model.to_gams()

    def test_choices_and_conditions(self):
        p = self.p
        self.e.define(self.x == max(p["a"], 3))
        self.f.define(self.z == self.x + Sum(p[k] for k in self.i if p[k] > 3))
        p["a"], p["b"] = 1, 8
        with self.assertRaisesRegex(ModelError, "Equation 'e'"):
            self.model.solve()
        self.e.define(lambda: self.x == max(p["a"], 3))
        with self.assertRaisesRegex(ModelError, "Equation 'f'"):
            self.model.solve()
        self.f.define(lambda: self.z == self.x + Sum(p[k] for k in self.i if p[k] > 3))
        self.assertEqual(self.model.solve().objective_value, 11)
        self.e.define(lambda: self.x == math.sqrt(p["a"]))
        self.f.define(lambda: self.z == self.x if p["a"] > 3 else self.z == 0)
        self.assertEqual(self.model.solve().objective_value, 0)
        p["a"] = 9
        self.assertEqual(self.model.solve().objective_value, 3)

    def test_foreign_columns_and_function_copies(self):
        x = Variable(self.c, "amount", domain=[self.i])
        x.fix("a", 2)
        x.fix("b", 9)
        self.e.define(lambda: self.z == x["a"])
        for save in copy.deepcopy, pickle.dumps:
            with self.assertRaisesRegex(ModelError, "function that builds"):
                save(self.model)
        self.assertEqual(self.model.solve().objective_value, 2)
        other = Container()
        foreign = Variable(other, "amount")
        self.e.define(lambda: self.z == foreign)
        with self.assertRaisesRegex(ModelError, "another container"):
            self.model.solve()

    def test_fixed_set_loops(self):
        i, p = self.i, self.p
        it = iter(i)
        next(it)
        self.e.define(self.z == Sum(p[k] for k in it))
        i.records.append("c")
        with self.assertRaisesRegex(ModelError, "set 'i'"):
            self.model.solve()
        i.records = ["a", "b"]
        self.e.define(self.z == Sum(p[k] for k in i))
        i.records[:] = ["A", "B"]
        self.assertEqual(self.model.solve().objective_value, 4)
        self.e.define(self.z == p["a"])
        it = iter(i)
        i.records = []
        self.assertEqual(list(it), ["A", "B"])
        with self.assertRaisesRegex(ModelError, "'i'"):
            self.model.solve()

    def test_partial_row_edit_and_intentional_single_row(self):
        rows = Equation(self.c, "row", [self.i])
        rows["a"] = self.z >= 4
        self.i.records.append("c")
        self.assertEqual(self.model.solve().objective_value, 4)
        for k in self.i:
            rows[k] = self.z >= self.p[k]
        self.i.records.append("d")
        self.p["d"] = 10
        rows["b"] = self.z >= self.p["b"]
        with self.assertRaisesRegex(ModelError, "row.*lambda k1:"):
            self.model.solve()
        rows.define(lambda k: self.z >= self.p[k])
        self.assertEqual(self.model.solve().objective_value, 10)

    def test_check_arity_before_membership(self):
        with self.assertRaisesRegex(EvaluationError, "expects 1 index"):
            self.p["z", "a"]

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
        self.x.up[np.int64(1)] = 4
        self.assertEqual(self.x.up[np.int64(1)], 4)
        np.testing.assert_equal(np.sqrt([self.p[k] for k in self.i]), [2, 0])
        np.testing.assert_equal(self.p["a"] * np.array([1, 2]), [4, 8])

    def test_copy_and_pickle_of_equations(self):
        self.e.define(self.z == Sum(self.p[k] * self.x for k in self.i))
        self.x.fix((), 2)
        for model in copy.deepcopy(self.model), pickle.loads(pickle.dumps(self.model)):
            self.assertEqual(model.solve().objective_value, 8)
            model.container.parameters["p"]["a"] = 9
            with self.assertRaises(ModelError):
                model.solve()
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

    def test_cell_changes_and_partial_rebuild(self):
        p, i, z = self.p, self.i, self.z
        rows = Equation(self.c, "r", [i])
        for k in i:
            p[k] = 5
            rows[k] = z >= p[k]
        self.assertEqual(self.model.solve().objective_value, 5)
        p["b"] = 8
        rows["b"] = z >= p["b"]
        self.assertEqual(self.model.solve().objective_value, 8)
        p["a"] = 9
        p["a"] = 5
        p.records = {("b",): 8, ("a",): 5}
        self.assertEqual(self.model.solve().objective_value, 8)
        rows["a"] = z >= p["a"]
        del rows.instances["b",]
        i.records.remove("b")
        self.assertEqual(self.model.solve().objective_value, 5)

    def test_assigned_records_and_other_model(self):
        data, markets = {("a",): 4, ("b",): 2}, ["a"]
        self.p.records, self.i.records = data, markets
        data["a",] = 9
        markets.append("b")
        self.e.define(self.z == Sum(self.p[k] for k in self.i))
        self.assertEqual(self.model.solve().objective_value, 11)
        data["a",] = 4
        with self.assertRaisesRegex(ModelError, "9.0 to 4.0"):
            self.model.solve()
        self.e.define(lambda: self.z == Sum(self.p[k] for k in self.i))
        self.assertEqual(self.model.solve().objective_value, 6)
        data["a",] = 9
        markets.pop()
        self.assertEqual(self.model.solve().objective_value, 9)
        self.f.define(self.x == self.p["a"])
        self.x.up = cap = {(): 1}
        cap[None] = 2
        data["a",] = 7
        other = Model(self.c, "other", equations=[self.e], objective=self.z)
        self.assertEqual(other.solve().objective_value, 7)
        data["A"] = 42
        with self.assertRaisesRegex(ModelError, "Conflicting"):
            other.solve()

    def test_callback_changes_earlier_row(self):
        rows = Equation(self.c, "r", [self.i])

        def rule(k):
            if k == "b":
                self.p["a"] = 9
            return self.z >= self.p[k]

        rows.define(rule)
        for build in self.model.build_ir, self.model.solve, self.model.to_gams:
            self.p["a"] = 4
            with self.assertRaisesRegex(ModelError, "Equation 'r'.*'a'.*4.0 to 9.0.*lambda k1"):
                build()

        def grow(k):
            self.i.records.append("c")
            return self.z >= self.p[k]

        rows.define(grow)
        with self.assertRaisesRegex(ModelError, "set 'i' changed during the build"):
            self.model.solve()

    def test_python_numeric_results(self):
        class Count(enum.IntEnum):
            TWO = 2

        self.p["b"] = 2
        a = self.p["a"]
        self.assertEqual(a * Count.TWO, 8)
        self.assertIs(type(round(a)), int)
        self.assertEqual(json.dumps(round(a)), "4")
        self.assertEqual(round(a) & 1, 0)
        self.assertEqual(round(a) + 2**55 - 2**55, 4)
        self.assertEqual(statistics.mean(self.p[k] for k in self.i) + 1, 4)
        self.e.define(lambda: self.z == statistics.variance(self.p[k] for k in self.i))
        self.assertEqual(self.model.solve().objective_value, 2)
        for v in copy.copy(a), copy.deepcopy(a), pickle.loads(pickle.dumps(a)), *divmod(a, 2):
            self.assertIs(type(v), float)
            self.e.define(self.z == v)
            self.assertEqual(self.model.solve().objective_value, v)

    def test_python_choices_and_direct_records(self):
        p, i = self.p, self.i
        q = Parameter(self.c, "q", records=2)
        active = Set(self.c, "active", [], [i])
        for formula, expected in (
            (lambda: max(p["a"], q[()]), 9), (lambda: min(p["a"], q[()]), 4),
            (lambda: sum(p[k] for k in active), 4), (lambda: Sum(p[k] for k in active.records), 4),
            (lambda: Sum(p.records.values()), 6), (lambda: divmod(q[()], 2)[1], 1),
        ):
            q[()], p["b"], active.records = 2, 0, []
            self.e.define(lambda: self.z == formula())
            self.model.solve()
            q[()], p["b"] = 9, 2
            active.records.append("a")
            self.assertEqual(self.model.solve().objective_value, expected)

    def test_long_sum(self):
        self.e.define(self.z == Sum(self.p["a"] for _ in range(1500)))
        self.assertEqual(self.model.build_ir().equations[0].rhs, 6000)
        self.e.define(self.z == sum(self.p["a"] * self.x for _ in range(5000)))
        row = self.model.build_ir().equations[0]
        self.assertEqual(sorted(row.linear_coeffs.values()), [-20000, 1])
        self.p["a"] = 9
        with self.assertRaises(ModelError):
            self.model.solve()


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
        with self.assertRaisesRegex(ModelError, "Conflicting.*ny"):
            m.solve()
        x.up["NY"] = 6
        self.assertEqual(m.solve().objective_value, 6)
        self.assertEqual(len(x.records), 1)

    def test_external_dict_and_setdefault(self):
        c = Container()
        i = Set(c, "i", ["a"])
        x = Variable(c, "x", domain=[i])
        z = Variable(c, "z")
        e = Equation(c, "e")
        m = Model(c, "demo", objective=z)
        cap = {"a": 4}
        x.up = cap
        e.define(z == -x["a"])
        self.assertEqual(m.solve().objective_value, -4)
        cap["a"] = 8
        self.assertIs(x.up, cap)
        self.assertEqual(m.solve().objective_value, -8)
        x.set_upper("A", 9)
        self.assertEqual(cap, {"a": 9})
        cap["a"] = 8
        self.assertEqual(m.solve().objective_value, -8)
        x.l = {"a": "2"}
        self.assertEqual(x.records[0]["level"], 2.0)
        self.assertEqual(json.loads(json.dumps(x.records))[0]["upper"], 8)
        p = Parameter(c, "p", [i], {"a": 4})
        x = Variable(c, "other", domain=[i])
        e.define(z == x.up.setdefault("a", p["a"]))
        p["a"] = 9
        self.assertEqual(m.solve().objective_value, 4)

    def test_update_copy_union_and_assignment(self):
        x = Variable(Container(), "x")
        x.up["NY"] = 1
        x.up.update([("ny", 2), (("NY",), 3), ("ny", 4)])
        self.assertEqual(x.up, {("ny",): 4})
        for d in x.up.copy(), copy.copy(x.up), copy.deepcopy(x.up), pickle.loads(pickle.dumps(x.up)):
            d.update({"NY": 5, ("ny",): 6}, ny=7)
            self.assertEqual(d["NY"], 7)
            del d["ny"]
            self.assertFalse(d)
        self.assertEqual((x.up | {"NY": 5, ("ny",): 6})["NY"], 6)
        self.assertEqual(({("ny",): 3, "NY": 2} | x.up)["NY"], 4)
        self.assertEqual(OrderedDict(NY=3) | x.up, {("ny",): 4})
        self.assertIn("NY", x.up.keys())
        x.up |= {"Ny": 8}
        self.assertEqual(x.up, {("ny",): 8})
        x.lo.update({None: 2, (): 4, ("NY", "LA"): 3})
        self.assertEqual((x.lo[None], x.lo["ny", "la"]), (4, 3))
