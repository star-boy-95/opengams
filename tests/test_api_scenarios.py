"""Rebuilding equations and reusing data in Python scenarios."""

import copy
import heapq
import json
import math
import pickle
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from decimal import Decimal
from threading import Event

from opengams import Container, Equation, Model, Parameter, Set, Sum, Variable, run_gams
from opengams.errors import EvaluationError, ModelError


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.c = Container()
        self.i = Set(self.c, "i", ["a", "b"])
        self.p = Parameter(self.c, "p", [self.i], {"a": 4, "b": 2})
        self.x = Variable(self.c, "x", domain=[self.i])
        self.z = Variable(self.c, "z")
        self.e = Equation(self.c, "e")
        self.model = Model(self.c, "demo", objective=self.z)

    def test_fixed_and_callable_formulas(self):
        for formula, expected in (
            (lambda p: p, 70), (lambda p: 2 * p, 140), (lambda p: p * 2, 140),
            (lambda p: p + 1, 80), (lambda p: p / 2, 35), (lambda p: -(-p), 70),
            (lambda p: p * p, 490), (lambda p: p ** 2, 490),
        ):
            self.p["a"] = 3
            self.e.define(self.z == 10 * formula(self.p["a"]))
            self.p["a"] = 7
            self.assertEqual(self.model.solve().objective_value, 10 * formula(3))
            self.e.define(lambda: self.z == 10 * formula(self.p["a"]))
            self.assertEqual(self.model.solve().objective_value, expected)

    def test_python_calculations_and_exports(self):
        p, x, z = self.p, self.x, self.z
        price = p["a"]
        self.assertIs(type(price), float)
        x.up["a"] = price
        f = Equation(self.c, "f")
        f.define(x["a"] == price)
        self.e.define(z == x["a"] * price)
        p["a"] = 9
        self.assertEqual(self.model.solve().objective_value, 16)
        f.define(lambda: x["a"] == math.sqrt(p["a"]) if p["a"] > 3 else x["a"] == 1)
        self.e.define(lambda: z == x["a"] * max(p["a"], 3))
        self.assertEqual(self.model.solve().objective_value, 27)
        p["a"] = 1
        self.assertEqual(run_gams(self.model.to_gams()).solves[0].result.objective_value, 3)
        self.assertEqual(self.model.solve().objective_value, 3)
        self.assertEqual((price, x.up["a"]), (4, 4))

    def test_current_labels_and_membership(self):
        i, p, x = self.i, self.p, self.x
        self.e.define(lambda: self.z == Sum(p[k] for k in i))
        self.assertEqual(self.model.solve().objective_value, 6)
        heapq.heappop(i.records)
        self.assertEqual(self.model.solve().objective_value, 2)
        with self.assertRaises(EvaluationError):
            x["a"]
        heapq.heappush(i.records, "c")
        p["c"] = 5
        self.assertEqual(self.model.solve().objective_value, 7)
        list.pop(i.records)
        self.assertEqual(self.model.solve().objective_value, 2)
        i.records.clear()
        self.assertEqual(self.model.solve().objective_value, 0)

    def test_set_constructor_normalizes_labels_to_lowercase_strings(self):
        markets = Set(self.c, "markets", [1, 2, "NY"])
        prices = {"1": 5, "2": 7, "ny": 3}
        self.assertEqual(list(markets), ["1", "2", "ny"])
        self.e.define(lambda: self.z == Sum(prices[k] for k in markets))
        self.assertEqual(self.model.solve().objective_value, 15)

    def test_assigned_set_records_keep_numeric_labels(self):
        prices = {1: 5, 2: 7, "1": 50, "2": 70}
        self.i.records = [1, 2]
        self.assertEqual(list(self.i), [1, 2])
        for reduce in sum, Sum:
            self.e.define(lambda: self.z == reduce(prices[k] for k in self.i))
            self.assertEqual(self.model.solve().objective_value, 12)
        rows = Equation(self.c, "rows", [self.i])
        rows.define(lambda k: self.x[k] == prices[k])
        self.e.define(lambda: self.z == Sum(self.x[k] for k in self.i))
        self.assertEqual(self.model.solve().objective_value, 12)
        self.assertEqual(self.x.l, {("1",): 5, ("2",): 7})

    def test_numeric_domain_does_not_conflate_python_equal_labels(self):
        self.i.records = [1, 2]
        self.p.records = {("1",): 7}
        self.assertEqual(self.p[1], 7)
        for key in (1.0, True, (True,), (1.0,)):
            with self.assertRaises(EvaluationError):
                self.p[key]

    def test_duplicate_callable_rows(self):
        rows = Equation(self.c, "limit", [self.i])
        rows.define(lambda k: self.z >= 1)
        for labels in (["a", "A"], ["1", 1]):
            self.i.records = labels
            with self.assertRaisesRegex(ModelError, f"limit.*duplicate.*key.*'{labels[0]}'"):
                self.model.build_ir()

    def test_rows_and_sets_match_gams(self):
        i, p, x = self.i, self.p, self.x
        rows = Equation(self.c, "row", [i])
        rows.define(lambda k: x[k] == p[k])
        self.e.define(lambda: self.z == Sum(p[k] * x[k] for k in i))
        gams = run_gams("""
            Set i /a,b,c/, active(i) /a,b/; Parameter p(i) /a 4,b 2/;
            Variables x(i), z; Equations row(i), e;
            row(active).. x(active) =e= p(active);
            e.. z =e= sum(active, p(active)*x(active));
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

    def test_fixed_rows_can_be_extended_and_missing_prices_are_zero(self):
        rows = Equation(self.c, "row", [self.i])
        for k in self.i:
            rows[k] = self.z >= self.p[k]
        self.i.records.append("c")
        self.p["c"] = 10
        rows["c"] = self.z >= self.p["c"]
        self.assertEqual(self.model.solve().objective_value, 10)
        self.p["c"] = 0
        rows["c"] = self.z >= self.p["c"]
        del self.p.records["c"]
        self.assertEqual(self.model.solve().objective_value, 4)

    def test_numpy_labels_and_calculations(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy is optional")
        self.x.up[np.int64(1)] = 2
        self.x.up["1",] = 4
        self.assertEqual(self.x.up[np.int64(1)], 4)
        self.e.define(lambda: self.z == float(np.sqrt(self.p["a"])))
        self.assertEqual(self.model.solve().objective_value, 2)
        self.p["a"] = 9
        self.assertEqual(self.model.solve().objective_value, 3)

    def test_tuple_domains_and_invalid_definitions(self):
        links = Set(self.c, "links", [("a", "b")], [self.i, self.i])
        rows = Equation(self.c, "row", [links])
        rows["a", "b"] = self.z == 0
        rows.define(lambda a, b: self.z == self.p[a] - self.p[b])
        self.assertEqual(self.model.solve().objective_value, 2)
        with self.assertRaisesRegex(ModelError, "individual rows"):
            rows["a", "b"] = self.z == 0
        rows.define(lambda a, b: True)
        with self.assertRaisesRegex(ModelError, "comparison"):
            self.model.build_ir()

    def test_pairs_assigned_as_lists(self):
        c = Container()
        i = Set(c, "i", ["a", "b"])
        arcs = Set(c, "arcs", domain=[i, i])
        arcs.records = [["a", "b"], ["b", "a"]]
        cost = Parameter(c, "cost", [arcs], {("a", "b"): 2, ("b", "a"): 3})
        x, z = Variable(c, "x", domain=[arcs]), Variable(c, "z")
        limit, obj = Equation(c, "limit", [arcs]), Equation(c, "obj")
        limit.define(lambda u, v: x[u, v] >= cost[u, v])
        obj.define(lambda: z == Sum(x[u, v] for u, v in arcs))
        model = Model(c, "m", objective=z)
        self.assertEqual(model.solve(solver="simplex").objective_value, 5)
        self.assertEqual(run_gams(model.to_gams()).solves[-1].result.objective_value, 5)

    def test_copy_and_pickle(self):
        self.e.define(self.z == self.p["a"])
        self.model.solve()
        for model in copy.deepcopy(self.model), pickle.loads(pickle.dumps(self.model)):
            self.assertEqual(model.solve().objective_value, 4)
        self.e.define(lambda: self.z == self.p["a"])
        for save in copy.deepcopy, pickle.dumps:
            with self.assertRaisesRegex(ModelError, "function that builds"):
                save(self.model)

    def test_overlapping_export_does_not_redirect_results(self):
        market = ContextVar("market", default="a")
        ready, done = Event(), Event()

        class Paused(Model):
            def build_ir(self, **kwargs):
                problem = super().build_ir(**kwargs)
                if market.get() == "a":
                    ready.set()
                    if not done.wait(5):
                        raise TimeoutError
                return problem

        m = Paused(self.c, "both", objective=self.z)
        self.e.define(lambda: self.z == self.x[market.get()])
        Equation(self.c, "f").define(lambda: self.x[market.get()] == self.p[market.get()])
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(m.solve)
            self.assertTrue(ready.wait(5))
            market.set("b")
            try:
                m.to_gams()
            finally:
                done.set()
            self.assertEqual(result.result().objective_value, 4)
        self.assertEqual(self.x.l, {("a",): 4})

    def test_scalar_parameter_in_bounds_and_levels(self):
        q = Parameter(self.c, "q", records=4)
        self.x.up["a"] = self.x.l["a"] = q
        self.e.define(self.z == -self.x["a"])
        for value in (4, 9):
            q[()] = value
            self.assertIs(self.x.up["A",], q)
            self.assertEqual(self.model.build_ir().variables[0].initial, value)
            self.assertEqual(self.model.solve().objective_value, -value)
            self.assertEqual(self.x.records[0]["upper"], value)
            self.x.l["a"] = q  # solve wrote back the solution

    def test_values_retain_python_precision(self):
        p = self.p
        for records in (p.records, {}):
            p.records = records
            records["a",] = 2**55 + 4
            self.e.define(self.z == p["a"] - 2**55)
            self.assertEqual(self.model.solve().objective_value, 4)
            records.update({("a",): Decimal("0.1"), ("b",): Decimal("0.3")})
            self.e.define(self.z == (100 if 3 * p["a"] <= p["b"] else 0))
            self.assertEqual(self.model.solve().objective_value, 100)

    def test_assigned_dictionaries_remain_linked(self):
        x, p = self.x, self.p
        x.up = cap = {"a": 4}
        self.e.define(self.z == -x["a"])
        self.assertEqual(self.model.solve().objective_value, -4)
        cap["a"] = 9
        self.assertEqual(self.model.solve().objective_value, -9)
        self.assertEqual(json.loads(json.dumps(x.up)), {"a": 9})
        p.records = prices = {("a",): 4}
        for value in (4, 9):
            prices["a",] = value
            self.e.define(self.z == p["a"])
            self.assertEqual(self.model.solve().objective_value, value)
        x.l = out = {}
        x.lo["a",] = 2
        self.e.define(self.z == x["a"])
        self.model.solve()
        self.assertEqual(out, {("a",): 2})
        for saved, levels in copy.deepcopy((x, out)), pickle.loads(pickle.dumps((x, out))):
            self.assertIs(saved.l, levels)

    def test_mapping_equality_and_iteration(self):
        q = Parameter(self.c, "q", [self.i], {"b": 2, "a": 4})
        self.assertEqual(q.records, self.p.records)
        self.assertFalse(q.records != self.p.records)
        self.assertEqual(list(reversed(q.records.keys())), [("a",), ("b",)])
        self.assertEqual(q.records.keys().mapping, self.p.records)

    def test_aliases_and_bulk_operations(self):
        x, e = self.x, self.e
        x.set_upper("a", 2)
        x.up["A"] = 4
        e.define(self.z == -x["a"])
        self.assertEqual(self.model.solve().objective_value, -4)
        for d in x.lo, x.up, x.l, x.m, e.l, e.m, self.p.records:
            d.clear()
            d.update({"NY": 2, ("ny",): 3})
            self.assertEqual(d, {("ny",): 3})
            d.update([("ny", 2), (("NY",), 3), ("ny", 4)])
            self.assertEqual(d.setdefault("Ny", 9), 4)
            self.assertIn("NY", d)
            self.assertEqual((d | {"NY": 5, ("ny",): 6})["NY"], 6)
            self.assertEqual({"NY": 3} | d, {("ny",): 4})
            d |= {"Ny": 8}
            for other in d.copy(), copy.copy(d), copy.deepcopy(d), pickle.loads(pickle.dumps(d)):
                self.assertEqual(other.pop("NY"), 8)
                self.assertFalse(other)
            self.assertIsNone(d.setdefault(1))
            self.assertIsNone(d["1"])
            d[1] = 7
            self.assertEqual(d.get("1"), 7)
            del d["1",]
            self.assertEqual(d, {("ny",): 8})
