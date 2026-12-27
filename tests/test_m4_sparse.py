"""The sparse engine must give exactly the result of the naive definition.

The oracle runs random programs by dense loops over ``itertools.product`` with the special-value
operations of ``opengams.lang.arith``. A program is a tree of tuples that is printed as GAMS for
the engine and interpreted directly here. Programs leave out statements on which the oracle raises;
for single statements the engine has to raise as well.
``python tests/test_m4_sparse.py 0 20000`` runs that many random programs of each kind.
"""

import itertools
import json
import math
import os
import random
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

from opengams import run_gams
from opengams.errors import EvaluationError, OpenGAMSError
from opengams.gdx.model import EPS, NA, is_eps
from opengams.lang import evaluator
from opengams.lang.arith import ARITHMETIC, COMPARISONS, add, function, is_true, mul, neg

INF = math.inf
LABELS = {"i": ["i1", "i2", "i3", "i4"], "j": ["j1", "j2", "j3"], "k": ["k1", "k2"]}
RANK = {label: n for n, label in enumerate(itertools.chain(*LABELS.values()))}
# controlled index -> the set whose labels it runs over
ROOT = {"i": "i", "ii": "i", "s": "i", "d": "i", "e": "i", "sg": "i", "j": "j", "k": "k"}
MAPS = ("m", "md")  # subsets of (i,j)
PARAMS = {"a": "i", "b": "i", "r": "i", "t": "j", "u": "k", "c": "ij", "f": "ij", "g": "ijk", "h": "ii", "z": ""}
SPECIAL = "r"  # the only parameter whose data may be NA or infinite
ORDERED = ("i", "ii", "s", "j", "k")  # static sets: lags and ord are allowed
ERRORS = (EvaluationError, OverflowError)


def rank(key):
    return [RANK[label] for label in key]


def show_number(v):
    if v != v:
        return "na"
    if v == 0.0 and is_eps(v):
        return "eps"
    if v in (INF, -INF):
        return "inf" if v > 0 else "(-inf)"
    text = f"{v:g}"
    return f"({text})" if v < 0 else text


def canon(records):
    """Records with EPS and NA made comparable."""
    return {k: "na" if v != v else "eps" if v == 0 and is_eps(v) else v for k, v in records.items()}


# -- the program tree: how it prints ---------------------------------------


def show_index(spec):
    if spec[0] == "idx":
        return spec[1]
    if spec[0] == "lit":
        return f"'{spec[1]}'"
    if spec[0] == "vlag":
        return f"{spec[1]}+({show(spec[2])})"
    _, name, lag, circular = spec  # ("lag", ...)
    sign = "-" if lag < 0 else "+"
    return f"{name}{sign * (2 if circular else 1)}{abs(lag)}"


def show_ref(name, specs):
    return name + (f"({','.join(map(show_index, specs))})" if specs else "")


def show_item(item):
    """A domain item: an index name or a filter such as m(i,j)."""
    return item if isinstance(item, str) else f"{item[1]}({','.join(item[2])})"


def show_domain(items):
    text = ",".join(map(show_item, items))
    return text if len(items) == 1 else f"({text})"


def show(x):
    kind = x[0]
    if kind == "num":
        return show_number(x[1])
    if kind in ("ref", "mem"):
        return show_ref(x[1], x[2])
    if kind == "var":
        return show_ref(x[1], x[2])
    if kind == "attr":
        return show_ref(f"{x[1]}.{x[2]}", x[3])
    if kind in ("bin", "cmp"):
        return f"({show(x[2])} {x[1]} {show(x[3])})"
    if kind == "neg":
        return f"(-{show(x[1])})"
    if kind == "not":
        return f"(not {show(x[1])})"
    if kind in ("and", "or"):
        return f"({show(x[1])} {kind} {show(x[2])})"
    if kind == "sameas":
        return f"sameas({show_index(x[1])},{show_index(x[2])})"
    if kind == "dollar":
        return f"({show(x[1])})$({show(x[2])})"
    if kind == "ord":
        return f"ord({x[1]})"
    if kind == "val":
        return f"{x[1]}.val"
    if kind == "card":
        return f"card({x[1]})"
    assert kind == "agg", x
    _, func, items, cond, body = x
    domain = show_domain(items) + (f"$({show(cond)})" if cond else "")
    return f"{func}({domain}, {show(body)})"


def show_statement(s):
    kind = s[0]
    if kind == "assign":
        _, name, target, cond, expr = s
        if target and target[0][0] == "map":
            _, mapname, names, rest = target[0]
            head = f"{name}({mapname}({','.join(names)}){''.join(',' + show_index(r) for r in rest)})"
        else:
            head = show_ref(name, target)
        return head + (f"$({show(cond)})" if cond else "") + f" = {show(expr)};"
    if kind in ("clear", "kill"):
        return f"option {kind} = {s[1]};"
    if kind == "load":
        return f"execute_load 'snap.gdx', {s[1]};"
    _, items, cond, body = s  # loop
    head = show_domain(items) + (f"$({show(cond)})" if cond else "")
    return f"loop({head},\n  " + "\n  ".join(map(show_statement, body)) + "\n);"


# -- the oracle ------------------------------------------------------------


class Oracle:
    def __init__(self):
        self.sets = {}  # name -> list of keys in label order
        self.params = {name: {} for name in PARAMS}

    def labels(self, name):
        return [key[0] for key in self.sets[ROOT_SET.get(name, name)]]

    def copy(self):
        other = Oracle()
        other.sets = {k: list(v) for k, v in self.sets.items()}
        other.params = {k: dict(v) for k, v in self.params.items()}
        return other

    def label(self, spec, env):
        if spec[0] == "lit":
            return spec[1]
        if spec[0] == "idx":
            if spec[1] in env:
                return env[spec[1]]
            members = self.labels(spec[1])  # a singleton set without control
            return members[0] if members else None
        if spec[0] == "vlag":  # the size of the lag comes from data
            lag = self.eval(spec[2], env)
            if lag != lag or lag in (INF, -INF) or lag != round(lag):
                raise EvaluationError("lag is not an integer", 0)
            spec = ("lag", spec[1], round(lag), False)
        _, name, lag, circular = spec
        members = self.labels(name)
        at = members.index(env[name]) + lag
        if circular:
            return members[at % len(members)]
        return members[at] if 0 <= at < len(members) else None

    def key(self, specs, env):
        return tuple(self.label(spec, env) for spec in specs)

    def tuples(self, items, env):
        """Environments of the domain: the product of the free indices, filtered."""
        names = []
        for item in items:
            for name in [item] if isinstance(item, str) else item[2]:
                if name not in env and name not in names:
                    names.append(name)
        for combo in itertools.product(*(self.labels(name) for name in names)):
            inner = {**env, **dict(zip(names, combo))}
            if all(tuple(inner[n] for n in item[2]) in self.sets[item[1]] for item in items if not isinstance(item, str)):
                yield inner

    def truth(self, x, env):
        kind = x[0]
        if kind == "ref":
            return self.key(x[2], env) in self.params[x[1]]
        if kind == "mem":
            return self.key(x[2], env) in self.sets[x[1]]
        if kind == "not":
            return not self.truth(x[1], env)
        if kind == "dollar":
            return self.truth(x[2], env) and self.truth(x[1], env)
        if kind == "and":
            if self.truth(x[1], env):
                return self.truth(x[2], env)
            try:
                self.truth(x[2], env)
            except ERRORS:  # an error after a false condition may go unnoticed, see FEATURE_SUPPORT.md
                raise EvaluationError("order-dependent", 0) from None
            return False
        if kind == "or":
            a, b = self.truth(x[1], env), self.truth(x[2], env)
            return a or b
        if kind == "sameas":
            return self.label(x[1], env) == self.label(x[2], env)
        if kind == "cmp":
            return COMPARISONS[x[1]](self.eval(x[2], env), self.eval(x[3], env))
        return is_true(self.eval(x, env))

    def eval(self, x, env):
        kind = x[0]
        if kind == "num":
            return x[1]
        if kind == "ref":
            return self.params[x[1]].get(self.key(x[2], env), 0.0)
        if kind in ("mem", "not", "and", "or", "sameas", "cmp"):
            return 1.0 if self.truth(x, env) else 0.0
        if kind == "bin":
            return ARITHMETIC[x[1]](self.eval(x[2], env), self.eval(x[3], env))
        if kind == "neg":
            return neg(self.eval(x[1], env))
        if kind == "dollar":
            return self.eval(x[1], env) if self.truth(x[2], env) else 0.0
        if kind == "val":
            raise EvaluationError("the labels are no numbers", 0)
        if kind == "ord":
            return self.labels(x[1]).index(env[x[1]]) + 1.0
        if kind == "card":
            return float(len(self.params[x[1]] if x[1] in self.params else self.sets[x[1]]))
        _, func, items, cond, body = x
        values = [self.eval(body, e) for e in self.tuples(items, env) if cond is None or self.truth(cond, e)]
        if INF in values and -INF in values:  # INF - INF is 0: the order of the terms decides
            raise EvaluationError("order-dependent", 0)
        if func[0] == "s" and func != "sum" and {"eps", 0.0} <= set(canon(dict(enumerate(values))).values()):
            raise EvaluationError("order-dependent", 0)  # smin/smax of 0 and EPS keeps the first
        if func in ("sum", "prod"):
            acc = 0.0 if func == "sum" else 1.0
            for v in values:
                acc = add(acc, v) if func == "sum" else mul(acc, v)
            return acc
        if not values:
            return INF if func == "smin" else -INF
        return function(func[1:], 1, 0)(*values)

    def assign(self, s, env):
        _, name, target, cond, expr = s
        filters = []
        if target and target[0][0] == "map":
            _, mapname, names, rest = target[0]
            filters = [("map", mapname, names)]
            specs = [("idx", n) for n in names] + list(rest)
        else:
            specs = target
        items = filters + [spec[1] for spec in specs if spec[0] != "lit" and spec[1] not in env]
        records = []
        for inner in self.tuples(items, env):
            if cond is None or self.truth(cond, inner):
                key = self.key(specs, inner)
                if None not in key:
                    records.append((key, self.eval(expr, inner)))
        if name in self.sets:
            members = set(self.sets[name])
            added = [key for key, v in records if is_true(v)]
            if name == "sg":
                if len(added) > 1:
                    raise EvaluationError("multiple assignment to a singleton set", 0)
                members = set()
            members -= {key for key, v in records if not is_true(v)}
            self.sets[name] = sorted(members | set(added), key=rank)
        else:
            values = self.params[name]
            for key, v in records:
                if v != 0.0 or is_eps(v):
                    values[key] = v
                else:
                    values.pop(key, None)

    def run(self, s, env, snapshot):
        kind = s[0]
        if kind == "assign":
            self.assign(s, env)
        elif kind in ("clear", "kill"):
            if s[1] in self.sets:
                self.sets[s[1]] = []
            else:
                self.params[s[1]] = {}
        elif kind == "load":
            if s[1] in self.sets:
                self.sets[s[1]] = list(snapshot.sets[s[1]])
            else:
                self.params[s[1]] = dict(snapshot.params[s[1]])
        else:
            _, items, cond, body = s
            for inner in sorted(self.tuples(items, env), key=lambda e: [RANK[v] for v in e.values()]):
                if cond is None or self.truth(cond, inner):
                    for t in body:
                        self.run(t, inner, snapshot)


ROOT_SET = {"ii": "i"}

# -- random programs -------------------------------------------------------


class Generator:
    def __init__(self, seed, oracle=None):
        self.rng = random.Random(seed)
        self.oracle = oracle
        self.infinite = False  # look for failures: infinite data often, lags from data and .val

    def chance(self, p):
        return self.rng.random() < p

    def some(self, keys, p):
        return sorted((k for k in keys if self.chance(p)), key=rank)

    def value(self, special=False):
        if special and self.chance(0.25):
            return self.rng.choice([NA, INF, -INF])
        return EPS if self.chance(0.12) else self.rng.choice([-2.0, -1.0, -0.5, 0.5, 1.0, 2.0, 3.0])

    def data(self):
        oracle = self.oracle = Oracle()
        sets = oracle.sets
        for name in "ijk":
            sets[name] = [(label,) for label in LABELS[name]]
        sets["s"] = self.some(sets["i"], self.rng.choice([0.0, 0.5, 0.8]))
        sets["d"] = self.some(sets["i"], 0.5)
        sets["e"] = []
        sets["sg"] = [self.rng.choice(sets["i"])] if self.chance(0.7) else []
        pairs = list(itertools.product(LABELS["i"], LABELS["j"]))
        sets["m"] = self.some(pairs, self.rng.choice([0.1, 0.4, 0.8]))
        sets["md"] = self.some(pairs, self.rng.choice([0.0, 0.3, 0.7]))
        for name, domain in PARAMS.items():
            density = self.rng.choice([0.0, 0.2, 0.5, 0.9])
            keys = itertools.product(*(LABELS[x] for x in domain))
            oracle.params[name] = {k: self.value(name == SPECIAL) for k in keys if self.chance(density)}

    # a position of domain x, given the controlled indices
    def index(self, x, scope):
        names = [n for n in scope if ROOT[n] == x]
        if x == "i" and "sg" not in scope and self.chance(0.05):
            return ("idx", "sg")
        if not names or self.chance(0.08):
            return ("lit", self.rng.choice(LABELS[x]))
        name = self.rng.choice(names)
        if self.infinite and name in ORDERED and self.chance(0.06) and self.oracle.sets[ROOT_SET.get(name, name)]:
            source = ("ref", *self.rng.choice([("z", []), ("a", [("lit", "i1")]), ("t", [("lit", "j1")])]))
            return ("vlag", name, ("bin", "/", ("num", 1.0), source) if self.chance(0.5) else source)
        if name in ORDERED and self.chance(0.1) and self.oracle.sets[ROOT_SET.get(name, name)]:
            return ("lag", name, self.rng.choice([-2, -1, 1, 2]), self.chance(0.3))
        return ("idx", name)

    def ref(self, scope):
        name = SPECIAL if self.infinite and self.chance(0.4) else self.rng.choice(list(PARAMS))
        return ("ref", name, [self.index(x, scope) for x in PARAMS[name]])

    def mem(self, scope):
        name = self.rng.choice(["s", "d", "e", "sg", "m", "md", "i", "j"])
        domain = "ij" if name in MAPS else "j" if name == "j" else "i"
        specs = [self.index(x, scope) for x in domain]
        specs = [("idx", self.rng.choice(LABELS["i"])) if s == ("idx", name) == ("idx", "sg") else s for s in specs]
        return ("mem", name, [("lit", s[1]) if s[0] == "idx" and s[1] in RANK else s for s in specs])

    def leaf(self, scope):
        r = self.rng.random()
        if self.infinite and scope and self.chance(0.03):
            return ("val", self.rng.choice(scope))
        if r < 0.55:
            return self.ref(scope)
        if r < 0.68:
            return self.mem(scope)
        if r < 0.72:
            names = [n for n in scope if n in ORDERED]
            if names:
                return ("ord", self.rng.choice(names))
        if r < 0.75:
            return ("card", self.rng.choice(["a", "c", "d", "md", "sg", "s"]))
        if r < 0.78:
            return ("num", 0.0)
        return ("num", self.value())

    def free(self, scope, count):
        names = [n for n in ROOT if n not in scope]
        picked = []
        for _ in range(count):
            if names:
                name = self.rng.choice(names)
                names.remove(name)
                picked.append(name)
        return picked

    def domain(self, scope):
        """Domain items and the index names they control."""
        if self.chance(0.2):
            left = [n for n in ("i", "ii", "s", "d") if n not in scope]
            if left and "j" not in scope:
                names = [self.rng.choice(left), "j"]
                items = [("map", self.rng.choice(MAPS), names)]
                if "k" not in scope and self.chance(0.3):
                    items.append("k")
                    return items, [*names, "k"]
                return items, names
        names = self.free(scope, self.rng.choice([1, 1, 1, 2, 3]))
        return names, names

    def product(self, scope, depth):
        x = self.ref(scope) if self.chance(0.8) else self.mem(scope)
        for _ in range(self.rng.choice([0, 1, 1, 2])):
            y = self.expr(scope, depth - 1) if self.chance(0.2) else self.ref(scope) if self.chance(0.8) else self.mem(scope)
            x = ("bin", "*", x, y)
        if self.chance(0.15):
            x = ("bin", "/", x, ("num", self.rng.choice([2.0, -0.5])))
        if self.chance(0.25):
            x = ("dollar", x, self.cond(scope, depth - 1))
        return x

    def aggregate(self, scope, depth):
        items, names = self.domain(scope)
        if not names:
            return self.leaf(scope)
        inner = [*scope, *names]
        func = self.rng.choice(["sum", "sum", "sum", "sum", "prod", "smin", "smax"])
        cond = self.cond(inner, depth - 1) if self.chance(0.35) else None
        body = self.product(inner, depth) if self.chance(0.65) else self.expr(inner, depth - 1)
        return ("agg", func, items, cond, body)

    def expr(self, scope, depth):
        if depth <= 0 or self.chance(0.3):
            return self.leaf(scope)
        r = self.rng.random()
        if r < 0.25:
            return ("bin", self.rng.choice("+-*"), self.expr(scope, depth - 1), self.expr(scope, depth - 1))
        if r < 0.45:
            return self.product(scope, depth)
        if r < 0.65:
            return self.aggregate(scope, depth)
        if r < 0.75:
            return ("dollar", self.expr(scope, depth - 1), self.cond(scope, depth - 1))
        if r < 0.8:
            return ("neg", self.ref(scope))
        if r < 0.85:
            return ("bin", "/", self.expr(scope, depth - 1), ("num", self.rng.choice([2.0, -0.5])))
        return self.cond(scope, depth - 1)

    def cond(self, scope, depth):
        r = self.rng.random()
        if r < 0.3:
            return self.ref(scope)
        if r < 0.5:
            return self.mem(scope)
        if r < 0.65:
            limit = ("num", self.rng.choice([0.0, 0.0, 0.0, 1.0, -1.0, EPS]))
            left = self.ref(scope) if self.chance(0.7) else self.expr(scope, depth - 1)
            return ("cmp", self.rng.choice(["=", "<>", "<", "<=", ">", ">="]), left, limit)
        if r < 0.75:
            names = [n for n in scope if ROOT[n] == "i"]
            if names:
                other = ("idx", self.rng.choice(names)) if self.chance(0.7) else ("lit", self.rng.choice(LABELS["i"]))
                return ("sameas", ("idx", self.rng.choice(names)), other)
        if depth > 0 and r < 0.9:
            kind = self.rng.choice(["and", "and", "or", "not"])
            if kind == "not":
                return ("not", self.cond(scope, depth - 1))
            return (kind, self.cond(scope, depth - 1), self.cond(scope, depth - 1))
        if depth > 0:
            return ("dollar", self.cond(scope, depth - 1), self.cond(scope, depth - 1))
        return self.mem(scope)

    def target(self, domain, scope):
        """Positions of an assignment target; returns them and all controlled names."""
        if domain.startswith("ij") and self.chance(0.2) and "j" not in scope:
            left = [n for n in ("i", "ii", "s") if n not in scope]
            if left:
                names = [self.rng.choice(left), "j"]
                rest = ["k"] if domain == "ijk" else []
                if rest and "k" in scope or not rest or "k" not in scope:
                    mapping = ("map", self.rng.choice(MAPS), names, [("idx", r) for r in rest])
                    return [mapping], [*scope, *names, *[r for r in rest if r not in scope]]
        specs, names = [], list(scope)
        for x in domain:
            r = self.rng.random()
            mine = [n for n in ROOT if ROOT[n] == x]
            if r < 0.1:
                specs.append(("lit", self.rng.choice(LABELS[x])))
                continue
            name = self.rng.choice([x, x, x, self.rng.choice(mine)])
            if name not in names:
                names.append(name)
            if name in ORDERED and self.chance(0.07):
                specs.append(("lag", name, self.rng.choice([-1, 1]), self.chance(0.3)))
            else:
                specs.append(("idx", name))
        return specs, names

    def statement(self, scope, level=0):
        r = self.rng.random()
        if r < 0.05:
            return (self.rng.choice(["clear", "kill"]), self.rng.choice([*PARAMS, "d", "e", "md", "sg"]))
        if r < 0.08:
            return ("load", self.rng.choice(["a", "b", "c", "r", "g", "d", "md"]))
        if r < 0.18 and level < 2:
            names = [n for n in ("i", "s", "j", "k") if n not in scope]
            if names:
                name = self.rng.choice(names)
                cond = self.cond([*scope, name], 1) if self.chance(0.6) else None
                body = [self.statement([*scope, name], level + 1) for _ in range(self.rng.randint(1, 3))]
                if name == "i" and self.chance(0.5):  # the body changes the set it depends on
                    choice = self.rng.choice(["d", "e", "sg"])
                    cond = ("mem", choice, [("idx", name)])
                    target = ("lag", name, self.rng.choice([-1, 1, 2]), self.chance(0.3))
                    body.append(("assign", choice, [target], None, ("num", self.rng.choice([1.0, 1.0, 0.0]))))
                return ("loop", [name], cond, body)
        if r < 0.3:
            name = self.rng.choice(["d", "e", "md", "sg"])
            specs, names = self.target("ij" if name == "md" else "i", scope)
            if specs and specs[0][0] == "map":
                specs = [("idx", n) for n in specs[0][2]]
            if name == "sg":
                specs = [s if s[1] != "sg" else ("idx", "i") for s in specs]
                names = [n for n in names if n != "sg"] + [s[1] for s in specs if s[0] == "idx" and s[1] not in scope]
            cond = self.cond(names, 2) if self.chance(0.6) else None
            expr = ("num", self.rng.choice([0.0, 1.0])) if self.chance(0.4) else self.expr(names, 2)
            return ("assign", name, specs, cond, expr)
        name = self.rng.choice(list(PARAMS))
        specs, names = self.target(PARAMS[name], scope)
        cond = self.cond(names, 2) if self.chance(0.4) else None
        r = self.rng.random()
        if r < 0.1:
            expr = ("num", self.rng.choice([0.0, 0.0, 1.0, EPS]))
        elif r < 0.45:
            expr = self.product(names, 3)
        else:
            expr = self.expr(names, 3)
        return ("assign", name, specs, cond, expr)

    def declarations(self):
        def data(keys, values=None):
            if not keys:
                return ""
            entries = (".".join(k) + ("" if values is None else " " + show_number(values[k]).strip("()")) for k in keys)
            return "/ " + ", ".join(entries) + " /"

        sets = self.oracle.sets
        out = [f"Set {x} {data(sets[x])};" for x in "ijk"]
        out += ["Alias (i,ii);"]
        out += [f"Set {x}(i) {data(sets[x])};" for x in ("s", "d", "e")]
        out += [f"Singleton Set sg(i) {data(sets['sg'])};"]
        out += [f"Set {x}(i,j) {data(sets[x])};" for x in MAPS]
        for name, domain in PARAMS.items():
            head = f"Parameter {name}" + (f"({','.join(domain)})" if domain else "")
            values = self.oracle.params[name]
            out.append(f"{head} {data(sorted(values, key=rank), values)};")
        out.append("execute_unload 'snap.gdx', a, b, c, r, g, d, md;")
        return out


def check_program(test, seed, directory):
    """One random program of parameter and set assignments."""
    gen = Generator(seed)
    gen.data()
    oracle = gen.oracle
    snapshot = oracle.copy()
    lines = gen.declarations()
    wanted, tries = gen.rng.randint(3, 9), 0
    while wanted and tries < 40:
        tries += 1
        stmt = gen.statement([])
        trial = oracle.copy()
        try:
            trial.run(stmt, {}, snapshot)
        except ERRORS:
            continue
        oracle.sets, oracle.params = trial.sets, trial.params
        lines.append(show_statement(stmt))
        wanted -= 1
    source = "\n".join(lines)
    try:
        ctx = run_gams(source, base_dir=directory)
    except Exception as exc:
        test.fail(f"seed {seed}: {type(exc).__name__}: {exc}\n{source}")
    for name in PARAMS:
        got = ctx.params[name].values
        if canon(got) != canon(oracle.params[name]):
            test.fail(f"seed {seed}: {name} is {canon(got)}, naive {canon(oracle.params[name])}\n{source}")
    for name in ("d", "e", "sg", "md"):
        got = ctx.sets[name].elements
        if got != oracle.sets[name]:
            test.fail(f"seed {seed}: set {name} is {got}, naive {oracle.sets[name]}\n{source}")


def check_failure(test, seed, directory):
    """One statement that may multiply by infinity, with the infinite data in a parameter and in a variable."""
    gen = Generator(seed)
    gen.data()
    gen.infinite = True
    oracle = gen.oracle
    # not NA, on which a comparison raises: a false first condition hides that, see FEATURE_SUPPORT.md
    oracle.params["r"] = {k: v if v == v else INF for k, v in oracle.params["r"].items()}
    stmt = gen.statement([])
    text = show_statement(stmt)
    if re.search(r"(clear|kill) = r\b|'snap.gdx', \w|\br\([^()]*\)(\$.*)? = [^;]*;", text):
        return
    lines = gen.declarations()[:-1]
    try:
        oracle.run(stmt, {}, None)
        failure = ""
    except ERRORS as exc:
        failure = str(exc)
        if "order-dependent" in failure:
            return
    for form in ("r", "x.l", "x.m"):
        source = "\n".join([*lines, "Variable x(i); x.l(i) = r(i); x.m(i) = r(i);", re.sub(r"\br\(", form + "(", text)])
        try:
            ctx = run_gams(source, base_dir=directory)
        except OpenGAMSError as exc:
            if not failure:
                test.fail(f"seed {seed}: {exc}\n{source}")
            continue
        if failure:
            test.fail(f"seed {seed}: passes, but naive {failure}\n{source}")
        for name in PARAMS:
            test.assertEqual(canon(ctx.params[name].values), canon(oracle.params[name]), f"seed {seed}: {name}\n{source}")
        for name in ("d", "e", "sg", "md"):
            test.assertEqual(ctx.sets[name].elements, oracle.sets[name], f"seed {seed}: {name}\n{source}")


# -- equations -------------------------------------------------------------

VARIABLES = {"x": "i", "y": "ij", "w": "j", "v": "", "obj": ""}
EQUATIONS = {"e0": "i", "e1": "ij", "e2": "", "e3": "j", "e4": "ijk"}


def padd(a, b, sign=1.0):
    out = dict(a)
    for term, c in b.items():
        before = out.get(term, 0.0)
        out[term] = before + sign * c
        if len(term) > 1 and before and c and not out[term]:
            raise EvaluationError("cancelled quadratic term: the engine keeps its variables", 0)
    return out


class Equations(Generator):
    def __init__(self, seed):
        super().__init__(seed)
        self.data()
        for name in PARAMS:  # equations take no special values but EPS
            values = self.oracle.params[name]
            self.oracle.params[name] = {k: 1.0 if v != v or v in (INF, -INF) else v for k, v in values.items()}
        self.kind = {name: self.rng.choice(["Variable", "Positive Variable"]) for name in VARIABLES}
        self.kind["obj"] = "Variable"
        self.bounds = {}  # (name, key) -> [lo, up]
        self.fixes = []
        for name, domain in VARIABLES.items():
            if name != "obj" and self.chance(0.5):
                names = [dict(i="i", j="j")[x] for x in domain]
                cond = self.cond(names, 1) if self.chance(0.6) else None
                value = float(self.rng.choice([0, 0, 1, 2]))
                stmt = f"{show_ref(name + '.fx', [('idx', n) for n in names])}" + (f"$({show(cond)})" if cond else "")
                try:
                    found = [tuple(e[n] for n in names) for e in self.oracle.tuples(names, {})
                             if cond is None or self.oracle.truth(cond, e)]
                except ERRORS:
                    continue
                for key in found:
                    self.bounds[name, key] = (value, value)
                self.fixes.append(f"{stmt} = {value:g};")

    def coefficient(self, scope):
        if self.chance(0.5):
            return self.ref(scope)
        return self.expr(scope, 2)

    def var(self, scope):
        name = self.rng.choice([n for n in VARIABLES if n != "obj"])
        return ("var", name, [self.index(x, scope) for x in VARIABLES[name]])

    def linear(self, scope, depth):
        r = self.rng.random()
        if depth <= 0 or r < 0.2:
            term = self.var(scope)
        elif r < 0.3:
            return self.coefficient(scope)
        elif r < 0.45:
            return ("bin", self.rng.choice("+-"), self.linear(scope, depth - 1), self.linear(scope, depth - 1))
        elif r < 0.75:
            items, names = self.domain(scope)
            if not names:
                return self.var(scope)
            inner = [*scope, *names]
            cond = self.cond(inner, 1) if self.chance(0.3) else None
            return ("agg", "sum", items, cond, self.linear(inner, depth - 1))
        elif r < 0.82:
            return ("dollar", self.linear(scope, depth - 1), self.cond(scope, 1))
        elif r < 0.86:
            return ("neg", self.linear(scope, depth - 1))
        elif r < 0.92:
            term = ("bin", "*", self.var(scope), self.var(scope))
        else:
            term = self.linear(scope, depth - 1)
            if degree(term):
                return ("bin", "/", term, ("num", self.rng.choice([2.0, -0.5])))
            return term
        for _ in range(self.rng.choice([0, 1, 1, 2])):
            factor = self.coefficient(scope)
            term = ("bin", "*", factor, term) if self.chance(0.6) else ("bin", "*", term, factor)
        return term

    def poly(self, x, env, hold):
        kind = x[0]
        if degree(x) == 0:
            v = self.oracle.eval(x, env)
            if v - v != 0.0:
                raise EvaluationError("non-finite", 0)
            return {(): v or 0.0}
        if kind == "var":
            key = self.oracle.key(x[2], env)
            if None in key:
                return {}
            lo, up = self.bounds.get((x[1], key), (0.0 if "Positive" in self.kind[x[1]] else -INF, INF))
            if hold and lo == up:
                return {(): lo}
            return {((x[1], key),): 1.0}
        if kind == "bin" and x[1] in "+-":
            return padd(self.poly(x[2], env, hold), self.poly(x[3], env, hold), 1.0 if x[1] == "+" else -1.0)
        if kind == "bin" and x[1] == "/":
            divisor = self.oracle.eval(x[3], env)
            return {t: c / divisor for t, c in self.poly(x[2], env, hold).items()}
        if kind == "bin":
            out = {}
            left, right = self.poly(x[2], env, hold), self.poly(x[3], env, hold)
            for (s, a), (t, b) in itertools.product(left.items(), right.items()):
                term = tuple(sorted(s + t))
                out[term] = out.get(term, 0.0) + a * b
            return out
        if kind == "neg":
            return padd({}, self.poly(x[1], env, hold), -1.0)
        if kind == "dollar":
            return self.poly(x[1], env, hold) if self.oracle.truth(x[2], env) else {}
        _, _, items, cond, body = x
        out = {}
        for e in self.oracle.tuples(items, env):
            if cond is None or self.oracle.truth(cond, e):
                out = padd(out, self.poly(body, e, hold))
        return out

    def equation(self, name):
        """One definition: its text, and what its rows are made of."""
        domain = EQUATIONS[name]
        if domain.startswith("ij") and self.chance(0.4):
            names = [self.rng.choice(["i", "s", "d"]), "j"]
            items = [("map", self.rng.choice(MAPS), names), *domain[2:]]
            names = names + list(domain[2:])
        else:
            names = [self.rng.choice(["i", "i", "s", "d"]) if x == "i" else x for x in domain]
            items = list(names)
        cond = self.cond(names, 2) if names and self.chance(0.4) else None
        lhs, rhs = self.linear(names, 3), self.linear(names, 1)
        sense = self.rng.choice("elg")
        head = name
        if items:
            head += "(" + ",".join(map(show_item, items)) + ")" + (f"$({show(cond)})" if cond else "")
        return f"{head}.. {show(lhs)} ={sense}= {show(rhs)};", (name, names, items, cond, lhs, rhs, f"={sense}=")

    def rows(self, spec, hold):
        """The rows in the current state: (equation, key, sense, terms, constant of lhs - rhs)."""
        name, names, items, cond, lhs, rhs, sense = spec
        out = []
        for env in self.oracle.tuples(items, {}):
            if cond is None or self.oracle.truth(cond, env):
                always = self.always_holds(spec, env)
                left = {} if always == "lhs" else self.poly(lhs, env, hold)
                diff = padd(left, {} if always == "rhs" else self.poly(rhs, env, hold), -1.0)
                terms = {t: c for t, c in diff.items() if t and c != 0.0}
                const = diff.get((), 0.0)
                if hold and not terms:
                    if not always and infeasible(sense, -const):
                        raise EvaluationError("infeasible row without variables", 0)
                    continue
                out.append((name, tuple(env[n] for n in names), "=n=" if always else sense, terms, const))
        return out

    def always_holds(self, spec, env):
        """The side without variables that is infinite and so makes the row hold, as in x =l= inf."""
        _, _, _, _, lhs, rhs, sense = spec
        if sense == "=e=" or not (degree(lhs) or degree(rhs)):
            return ""
        up = INF if sense == "=l=" else -INF
        return next((side for side, x, limit in (("lhs", lhs, -up), ("rhs", rhs, up))
                     if not degree(x) and self.oracle.eval(x, env) == limit), "")


def degree(x):
    """Whether a variable occurs in the expression, outside conditions."""
    if x[0] == "var":
        return 1
    if x[0] == "bin":
        return degree(x[2]) or degree(x[3])
    if x[0] in ("neg", "dollar"):
        return degree(x[1])
    if x[0] == "agg":
        return degree(x[4])
    return 0


def infeasible(sense, rhs):
    return {"=e=": abs(rhs), "=l=": -rhs, "=g=": rhs}[sense] > 1e-6


def check_equations(test, seed):
    """One random model, solved before and after random changes to the data it is made of."""
    gen = Equations(seed)
    hold = gen.chance(0.4)
    first, second = gen.oracle, gen.oracle.copy()
    changes, snapshot = [], first.copy()
    for _ in range(gen.rng.randint(1, 4)):
        gen.oracle = second
        stmt = gen.statement([])
        if "execute_load" in show_statement(stmt):  # check_only writes no snapshot
            continue
        trial = second.copy()
        try:
            trial.run(stmt, {}, snapshot)
        except ERRORS:
            continue
        if all(v - v == 0.0 for values in trial.params.values() for v in values.values()):
            second = trial
            changes.append(show_statement(stmt))
    defs, expected = [], ([], [])
    for name in EQUATIONS:
        gen.oracle = first
        try:
            text, spec = gen.equation(name)
            rows = []
            for state in (first, second):
                gen.oracle = state
                rows.append(gen.rows(spec, hold))
        except ERRORS:
            continue
        defs.append((name, text))
        for total, part in zip(expected, rows):
            total += part
    gen.oracle = first
    declarations = gen.declarations()[:-1]
    for name, domain in VARIABLES.items():
        declarations.append(f"{gen.kind[name]} {name}" + (f"({','.join(domain)});" if domain else ";"))
    for name, _ in [*defs, ("eobj", "")]:
        domain = EQUATIONS.get(name, "")
        declarations.append(f"Equation {name}" + (f"({','.join(domain)});" if domain else ";"))
    solve = "solve mm using nlp minimizing obj;"
    source = "\n".join([
        *declarations, *gen.fixes, *(text for _, text in defs), "eobj.. obj =e= 0;",
        "Model mm /all/;", f"mm.holdfixed = {int(hold)};", solve, *changes, solve])
    try:
        ctx = run_gams(source, check_only=True)
    except Exception as exc:
        test.fail(f"seed {seed}: {type(exc).__name__}: {exc}\n{source}")
    for number, (record, rows) in enumerate(zip(ctx.solves, expected)):
        rows.append(("eobj", (), "=e=", {(("obj", ()),): 1.0}, 0.0))
        check_problem(test, gen, record.problem, rows, f"seed {seed}, solve {number + 1}\n{source}")


def check_equation_failure(test, seed):
    """One equation whose data may be infinite or lack a divisor: generating it fails where the naive way does."""
    gen = Equations(seed)
    gen.infinite = True
    values = gen.oracle.params[SPECIAL]
    values.update({k: INF for k in values if gen.chance(0.3)})
    name = gen.rng.choice(list(EQUATIONS))
    failure = ""
    text, spec = gen.equation(name)
    try:
        gen.rows(spec, False)
    except ERRORS as exc:
        failure = str(exc)
        if "order-dependent" in failure or "cancelled" in failure:
            return
    declare = [f"{gen.kind[v]} {v}" + (f"({','.join(d)});" if d else ";") for v, d in VARIABLES.items()]
    source = "\n".join([
        *gen.declarations()[:-1], *declare, f"Equation {name}{'(' + ','.join(EQUATIONS[name]) + ')' if EQUATIONS[name] else ''}, eobj;",
        text, "eobj.. obj =e= 0;", "Model mm /all/;", "solve mm using nlp minimizing obj;"])
    try:
        run_gams(source, check_only=True)
    except OpenGAMSError as exc:
        if not failure:
            test.fail(f"seed {seed}: {exc}\n{source}")
    else:
        if failure:
            test.fail(f"seed {seed}: passes, but naive {failure}\n{source}")


def check_problem(test, gen, problem, expected, message):
    names = {v.col: (v.symbol, v.indices) for v in problem.variables}
    test.assertEqual([(q.symbol, q.indices, q.sense.value) for q in problem.equations],
                     [(n, k, s) for n, k, s, _, _ in expected], message)
    point = [gen.rng.choice([0.5, 1.0, 2.0, 3.0]) for _ in problem.variables]
    used, syntactic = {("obj", ())}, False
    for row, (name, key, sense, terms, const) in zip(problem.equations, expected):
        used.update(var for term in terms for var in term)
        where = f"{name}{key}: {message}"
        if row.is_linear:
            got = {(names[col],): c for col, c in row.linear_coeffs.items()}
            test.assertEqual(got, terms, where)
            test.assertEqual(row.rhs, -const if const else 0.0, where)
        else:
            syntactic = True  # terms that vanish numerically keep their variables
            at = {names[col]: point[col] for col in names}
            naive = const + sum(c * math.prod(at.get(v, 1.0) for v in term) for term, c in terms.items())
            test.assertAlmostEqual(row.nl_eval(point)[0], naive, delta=1e-9 * max(1.0, abs(naive)), msg=where)
    have = set(names.values())
    if syntactic:
        test.assertLessEqual(used, have, message)
    else:
        test.assertEqual(have, used, message)


# -- blanket defaults ------------------------------------------------------

ATTRS = ["l", "m", "lo", "up", "scale", "fx"]


def blanket_program(seed):
    """Constant assignments to whole variables, mixed with everything that reads them."""
    gen = Generator(seed)
    gen.data()
    rng = gen.rng
    lines = gen.declarations()
    positive = rng.choice(["", "Positive "])
    lines += [f"{positive}Variable y(i,j);", "Variable x(i), obj;", "Equation e(i,j), eo;", "Set nomap(i,j);",
              "Parameter q(i,j), qi(i);", "e(i,j)$m(i,j).. y(i,j) + x(i) =l= y.up(i,j)$(y.up(i,j) < inf) + 1;",
              "eo.. obj =e= sum((i,j), y(i,j)) + sum(i, x(i));", "Model mm /all/;", "$onImplicitAssign"]
    reads = []
    for n in range(rng.randint(4, 12)):
        name, domain = rng.choice([("y", "ij"), ("y", "ij"), ("x", "i")])
        head = name + ".{}" + f"({','.join(domain)})"
        r = rng.random()
        if r < 0.5:
            attr = rng.choice(ATTRS)
            value = rng.choice([0, 0, 1, 2, -1] + {"lo": ["-inf"], "up": ["inf"]}.get(attr, []))
            cond = ""
            if rng.random() < 0.4:
                source = rng.choice(["m(i,j)", "md(i,j)", "c(i,j)"] if domain == "ij" else ["s(i)", "a(i)", "d(i)"])
                cond = f"$(not {source})"
            lines.append(f"{head.format(attr)}{cond} = {value};")
        elif r < 0.6:
            key = ",".join(f"'{rng.choice(LABELS[x])}'" for x in domain)
            attr = rng.choice(ATTRS)
            lines.append(f"{name}.{attr}({key}) = {rng.choice([0, 1, 2, -1])};")
        elif r < 0.65:
            lines.append(f"option kill = {name}{rng.choice(['', '.lo', '.up', '.l'])};")
        elif r < 0.85:
            attr = rng.choice([a for a in ATTRS if a != "fx"] + ["range"])
            target = f"q{n}" + f"({','.join(domain)})"
            lines.append(f"Parameter {target};")
            if attr in ("lo", "up", "range"):
                body = f"{head.format(attr)}$({head.format('up')} < inf and {head.format('lo')} > -inf)"
            else:
                body = head.format(attr)
            lines.append(f"{target} = {body};")
            reads.append(f"q{n}")
            if rng.random() < 0.5:
                lines.append(f"Scalar w{n}; w{n} = sum(({','.join(domain)})$({head.format('l')} > 0), 1);")
                reads.append(f"w{n}")
        elif r < 0.9:
            lines.append(f"mm.holdfixed = {rng.randint(0, 1)};\nsolve mm using lp minimizing obj;")
        elif r < 0.95:
            lines.append(f"display {name}.{rng.choice(['up', 'lo'])};")
        else:
            lines.append(f"execute_unload 'b.gdx', {name};\nexecute_load 'b.gdx', {name};")
    lines.append("mm.holdfixed = 1;\nsolve mm using lp minimizing obj;\nexecute_unload 'v.json', x, y;")
    return "\n".join(lines), reads


def outcome(source, reads, directory, size):
    with mock.patch.object(evaluator, "BLANKET_SIZE", size):
        try:
            ctx = run_stubbed(source, directory)
        except OpenGAMSError as exc:
            return f"error: {exc}"
    out = {name: canon(ctx.params[name].values) for name in reads}
    out["solves"] = [
        (sorted((v.full_name, v.lower, v.upper, v.initial, v.scale) for v in s.problem.variables),
         [(q.full_name, q.rhs, sorted((s.problem.variables[c].full_name, a) for c, a in q.linear_coeffs.items()))
          for q in s.problem.equations])
        for s in ctx.solves]
    # a blanket is written out before output, so it may show records that hold the field's base value
    base = {"-inf", "+inf", 0.0, 1.0, -INF, INF}
    out["displays"] = [{k: v for k, v in d.data.items() if v not in base} for d in ctx.displays if d.dim]
    with open(os.path.join(directory, "v.json")) as handle:
        for name, symbol in json.load(handle)["variables"].items():
            low = 0.0 if symbol["type"] == "positive" else "-INF"
            default = {"level": 0.0, "marginal": 0.0, "lower": low, "upper": "+INF"}
            out[f"unload {name}"] = sorted(
                (r["key"], {a: r[a] for a in default}) for r in symbol["records"]
                if any(r[a] != v for a, v in default.items()))
    return out


def run_stubbed(source, directory):
    """Run with a solver that returns the start point, so that solves cost nothing."""
    from opengams.ir import ModelStatus, SolveResult, SolveStatus
    from opengams.lang.runtime import GAMSRuntime

    def solve(problem, name):
        return SolveResult(
            solver_name="stub", solve_status=SolveStatus.NORMAL_COMPLETION, model_status=ModelStatus.OPTIMAL,
            primal=[v.initial for v in problem.variables], reduced_costs=[0.0] * len(problem.variables),
            equation_levels=[0.0] * len(problem.equations), duals=[0.0] * len(problem.equations))

    return GAMSRuntime(solve_callback=solve, base_dir=directory).run_source(source)


def check_blanket(test, seed, directory):
    source, reads = blanket_program(seed)
    on = outcome(source, reads, directory, 1)
    off = outcome(source, reads, directory, 10**12)
    if isinstance(on, str) or isinstance(off, str):
        test.assertEqual(type(on), type(off), f"seed {seed}: {on if isinstance(on, str) else off}\n{source}")
        return
    for what in off:
        test.assertEqual(on[what], off[what], f"seed {seed}: {what}\n{source}")


# -- tests -----------------------------------------------------------------


class RandomPrograms(unittest.TestCase):
    def test_assignments(self):
        with tempfile.TemporaryDirectory() as directory:
            for seed in range(350):
                check_program(self, seed, directory)

    def test_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            for seed in range(400):
                check_failure(self, seed, directory)
        for seed in range(400):
            check_equation_failure(self, seed)

    def test_equations(self):
        for seed in range(200):
            check_equations(self, seed)

    def test_blanket_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            for seed in range(100):
                check_blanket(self, seed, directory)


class Regressions(unittest.TestCase):
    """Cases the random programs leave out."""

    def run_source(self, source, blanket=100_000):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(evaluator, "BLANKET_SIZE", blanket):
            return run_stubbed(source, directory)

    def both(self, source, name="r"):
        """The result with blanket defaults, which must equal the one without."""
        on, off = (canon(self.run_source(source, size).params[name].values) for size in (1, 10**12))
        self.assertEqual(on, off, source)
        return on

    def test_signed_eps_is_stored_for_every_tuple(self):
        for value in ("-eps", "+eps", "eps"):
            ctx = self.run_source(f"Set i /a,b/; Parameter r(i) /a 3/; r(i) = {value};")
            self.assertEqual(canon(ctx.params["r"].values), {("a",): "eps", ("b",): "eps"}, value)

    def test_blanket_keeps_eps(self):
        for value in ("eps", "-0"):
            self.both(f"Set i /a,b/; Variable x(i); Parameter r(i); x.l(i) = {value}; x.l('a') = 0; r(i)$x.l(i) = 1;")

    def test_blanket_card(self):
        self.both("Set i /a,b/; Variable x(i); Parameter r; x.fx(i) = 5; r = card(x);")

    def test_blanket_card_leaves_out_the_exceptions(self):
        self.both("Set i /a,b/; Parameter p(i) /a 1/, r; Variable x(i); x.fx(i)$(not p(i)) = 0; r = card(x);")

    def test_base_values_stored_under_a_blanket_are_no_records(self):
        source = "Set i /a,b/; Variable x(i); x.up(i) = 5; x.up(i) = inf; display x.up;"
        on, off = (self.run_source(source, size).displays[0].data for size in (1, 10**12))
        self.assertEqual(on, off)

    def test_blanket_display(self):
        source = "Set i /a,b/; Variable x(i); x.l(i) = 0; display x.l;"
        on, off = (self.run_source(source, size).displays[0].data for size in (1, 10**12))
        self.assertEqual(on, off)

    def test_blanket_is_cleared_by_a_solve_without_solution(self):
        from opengams.ir import ModelStatus, SolveResult, SolveStatus
        from opengams.lang.runtime import GAMSRuntime

        nothing = SolveResult(
            solver_name="stub", solve_status=SolveStatus.NORMAL_COMPLETION, model_status=ModelStatus.NO_SOLUTION)
        source = ("Set i /a,b/; Variable x(i), z; Equation e; Parameter r(i); x.l(i) = 3; e.. z =e= sum(i, x(i)); "
                  "Model m /e/; solve m using lp minimizing z; r(i) = x.l(i);")
        results = []
        for size in (1, 10**12):
            with mock.patch.object(evaluator, "BLANKET_SIZE", size):
                ctx = GAMSRuntime(solve_callback=lambda problem, name: nothing).run_source(source)
                results.append(ctx.params["r"].values)
        self.assertEqual(results[0], results[1])

    def test_sum_adds_in_the_order_of_its_indices(self):
        # the smaller set k must not become the outer loop: (1e16 + 1) - 1e16 is 0, another order gives 1
        ctx = self.run_source(
            "Set i /i1*i3/, k /k1,k2/; Parameter p(i,k) /i1.k1 1e16, i1.k2 1, i2.k1 -1e16/; Scalar r; "
            "r = sum((i,k), p(i,k));")
        self.assertEqual(ctx.params["r"].values, {})


class IndexedLevels(unittest.TestCase):
    def test_transposed_level_guard_preserves_symbolic_cancellation(self):
        ctx = run_gams("""
            Set i /i1*i6/; Alias(i,j);
            Variable g(i,j), x;
            g.l('i1','i1') = 1e16;
            g.l('i2','i1') = -1e16;
            g.l('i1','i2') = 1;
            Equation e;
            e.. sum((i,j)$g.l(j,i), g.l(j,i)*x) =e= 1;
            Model m /e/;
            solve m using cns;
        """)
        self.assertEqual(ctx.solves[0].problem.equations[0].linear_coeffs, {0: 1.0})
        self.assertEqual(ctx.vars["x"].level[()], 1.0)

    def test_level_guard_keeps_seeded_assignment_and_record_order(self):
        for fn in ("uniform", "normal"):
            for extra in ("", " and p(j,i)"):
                with self.subTest(fn=fn, extra=extra):
                    source = """
                        Set i /i1*i6/, t /first,second/; Alias(i,j);
                        Variable g(i,j);
                        Parameters p(i,j), a(t,i,j);
                        g.l('i2','i1') = 1;
                        g.l('i1','i2') = 1;
                        p('i2','i1') = 1;
                        p('i1','i2') = 1;
                        option seed=957;
                        loop(t,
                            a(t,i,j)$({guard}{extra}) = {fn}(0,1);
                            g.l(i,j) = 1;
                            p(i,j) = 1;
                        );
                    """
                    sparse = run_gams(source.format(guard="g.l(j,i)", extra=extra, fn=fn))
                    scan = run_gams(source.format(guard="g.l(j,i) <> 0", extra=extra, fn=fn))
                    self.assertEqual(list(sparse.params["a"].values.items()),
                                     list(scan.params["a"].values.items()))

    def test_level_guard_keeps_smaller_set_first_in_unordered_walk(self):
        ctx = run_gams("""
            Sets i /i1*i6/, j /j1*j3/;
            Variable g(i,j); Parameter a(i,j);
            g.l('i1','j2') = 1;
            g.l('i2','j1') = 1;
            a(i,j)$g.l(i,j) = 1;
        """)
        self.assertEqual(list(ctx.params["a"].values), [("i2", "j1"), ("i1", "j2")])

    def test_copy_and_pickle_after_building_level_index(self):
        from copy import copy
        from pickle import dumps, loads

        from opengams.lang.runtime import GAMSRuntime

        rt = GAMSRuntime()
        source = "s = sum(j$g.l('i1',j), 1);"
        ctx = rt.run_source("Set i /i1*i6/; Alias(i,j); Variable g(i,j);"
                            "Scalar s; g.l('i1','i2') = 1;" + source)
        level = ctx.vars["g"].level
        self.assertIn((0,), level.active.keys.maps)
        copied = copy(level)
        copied["i1", "i2"] = 0.0
        rt.run_source(source)
        self.assertEqual(ctx.params["s"].get(()), 1.0)
        restored = loads(dumps(level))
        self.assertIsNone(restored._active)
        self.assertEqual(restored, level)
        self.assertEqual(restored.active.values, {("i1", "i2")})

    def test_eps_aliases_and_solve_writeback(self):
        from opengams.ir import ModelStatus, SolveResult, SolveStatus
        from opengams.lang.runtime import GAMSRuntime

        results = iter([
            SolveResult("stub", SolveStatus.NORMAL_COMPLETION, ModelStatus.SOLVED, primal=[0.0, 3.0]),
            SolveResult("stub", SolveStatus.NORMAL_COMPLETION, ModelStatus.NO_SOLUTION),
        ])
        rt = GAMSRuntime(solve_callback=lambda problem, name: next(results))
        ctx = rt.run_source("""
            Set i /a,b/; Alias(i,j);
            Variable x(i); Equation e(i);
            Parameters before(i), after(i), cleared(i);
            x.l('a') = eps;
            before(j)$x.l(j) = 1;
            e(i).. x(i) =e= 0;
            Model m /e/;
            solve m using cns;
            after(j)$x.l(j) = 1;
            solve m using cns;
            cleared(j)$x.l(j) = 1;
        """)
        self.assertEqual(ctx.params["before"].values, {("a",): 1})
        self.assertEqual(ctx.params["after"].values, {("b",): 1})
        self.assertEqual(ctx.params["cleared"].values, {})

    def test_bulk_updates_refresh_an_existing_level_guard(self):
        ctx = run_gams("""
            Set i /a,b/; Variable x(i); Parameters before(i), after(i);
            before(i)$x.l(i) = 1;
            x.l(i) = ord(i);
            after(i)$x.l(i) = 1;
        """)
        self.assertEqual(ctx.params["before"].values, {})
        self.assertEqual(ctx.params["after"].values, {("a",): 1, ("b",): 1})
        field = ctx.vars["x"].level
        field.update({("a",): 0.0, ("b",): -0.0})
        self.assertEqual(field.active.values, {("b",)})

    def test_cached_guard_through_blankets_and_fixes(self):
        with mock.patch.object(evaluator, "BLANKET_SIZE", 1):
            ctx = run_gams("""
                Set i /a,b/, t /one,two,three/;
                Variable x(i);
                Parameter found(t,i);
                x.l('a') = eps;
                loop(t,
                    found(t,i)$x.l(i) = 1;
                    if(ord(t) = 1, x.l(i) = eps; x.fx('a') = 0;);
                    if(ord(t) = 2, x.l(i) = 0; x.l('a') = 2;);
                );
            """)
        self.assertEqual(ctx.params["found"].values, {
            ("one", "a"): 1, ("two", "b"): 1, ("three", "a"): 1,
        })

    def test_partial_index_tracks_insertions_and_deletions(self):
        ctx = run_gams("""
            Sets i /a,b,i1*i10/, t /one,two/; Alias(i,j);
            Variable x(i,j); Parameter found(t,i);
            x.l('b','a') = eps;
            loop(t,
                found(t,i) = sum(j$x.l(i,j), 1);
                x.l('b','a') = 0; x.l('a','b') = -2;
            );
        """)
        self.assertIn((0,), ctx.vars["x"].level.active.keys.maps)
        self.assertEqual(ctx.params["found"].values, {("one", "b"): 1, ("two", "a"): 1})

    def test_bulk_special_values_with_and_without_level_index(self):
        from opengams.lang.storage import Field

        for indexed in (False, True):
            for value in (math.inf, -math.inf, math.nan, -0.0):
                field = Field(0.0)
                if indexed:
                    _ = field.active
                field.update({("a",): value})
                self.assertEqual(field.special, not math.isfinite(value))

    def test_dynamic_domain_violation_is_still_checked(self):
        with self.assertRaisesRegex(EvaluationError, "Domain violation for 'x'"):
            run_gams("""
                Sets i /a,b/, j /a,c/; Variable x(i); Parameter p(j);
                p(j)$x.l(j) = 1;
            """)

    def test_lazy_generated_text_in_listing_studio_and_dataclass_copies(self):
        import pickle
        from copy import deepcopy
        from dataclasses import replace

        from opengams import context_to_dict, generate_listing
        from opengams import ir
        from opengams.lang.ad import NLNode
        from opengams.lang.runtime import GAMSRuntime

        result = ir.SolveResult("stub", ir.SolveStatus.NORMAL_COMPLETION, ir.ModelStatus.SOLVED)
        source = """
            Set i /a,b,c/; Alias(i,j); Variable x(i,j), y(i,j), z, w;
            Equation e(i,j) 'guarded', n;
            x.l('c','a') = 1; x.l('a','b') = eps;
            e.scale('a','c') = 2;
            e(i,j)$x.l(j,i).. w + y(i,j) - w =e= 2;
            n.. sqr(z) + 1 =e= 4;
            Model m /all/; Option limrow=0;
            solve m using cns;
        """
        format_nl = NLNode.to_gams_str
        with mock.patch.object(ir.ad, "format_affine_equation", wraps=ir.ad.format_affine_equation) as affine, \
                mock.patch.object(NLNode, "to_gams_str", autospec=True, side_effect=format_nl) as nonlinear:
            ctx = GAMSRuntime(solve_callback=lambda problem, name: result).run_source(source)
            rows = ctx.solves[0].problem.equations
            self.assertEqual([row.indices for row in rows], [("a", "c"), ("b", "a"), ()])
            self.assertEqual((rows[0].description, rows[0].scale), ("guarded", 2))
            copied = deepcopy(rows[0])
            restored = pickle.loads(pickle.dumps((rows[0], rows[-1])))
            self.assertNotIn("e(a,c)..", generate_listing(ctx))
            self.assertNotIn("e(a,c)..", generate_listing(ctx, max_eq_preview=0))
            affine.assert_not_called()
            nonlinear.assert_not_called()
            rows[0].linear_coeffs.clear()
            self.assertIn("e(a,c)..  y(a,c) =e= 2", generate_listing(ctx, max_eq_preview=50))
            self.assertEqual((affine.call_count, nonlinear.call_count), (2, 1))
            self.assertEqual(replace(rows[-1], row=11).level_shift, 1.0)
            copied = replace(copied, row=10)
            self.assertEqual(copied.row, 10)
            self.assertEqual(copied.expr_text, "y(a,c) =e= 2")
            self.assertEqual(replace(copied, expr_text="override").expr_text, "override")
            inspected = context_to_dict(ctx)["solves"][0]["equations"]
            self.assertEqual(inspected[0]["expr"], copied.expr_text)
            self.assertIn("z", inspected[-1]["expr"])
            self.assertEqual(nonlinear.call_count, 1)
            self.assertEqual([eq.expr_text for eq in restored], [rows[0].expr_text, rows[-1].expr_text])

    def test_lazy_equation_text_public_dataclass_field(self):
        import pickle
        from copy import copy, deepcopy
        from dataclasses import asdict, replace

        from opengams.ir import EqSense, EquationIR

        coeffs = {col: 1.0 for col in range(15)}
        names = [f"x{col}" for col in range(100)]
        row = EquationIR(0, "e", (), EqSense.EQ, coeffs, 2.0)
        row.defer_expr_text(names)
        names[0] = "renamed"
        clones = copy(row), deepcopy(row), pickle.loads(pickle.dumps(row))
        coeffs[0] = 999.0
        expected = " + ".join(f"x{col}" for col in range(12)) + " + ... (3 more terms) =e= 2"
        for clone in (row, *clones):
            self.assertEqual(clone.expr_text, expected)
            self.assertEqual(asdict(clone)["expr_text"], expected)
            self.assertIn(f"expr_text={expected!r}", repr(clone))
            self.assertNotEqual(clone, replace(clone, expr_text="other"))
            self.assertEqual(clone, replace(clone, expr_text=expected))


class Speed(unittest.TestCase):
    """Each program takes about 0.1 s; walking the Cartesian products would take minutes to hours."""

    def timed(self, source, limit=5.0, **kwargs):
        started = time.perf_counter()
        ctx = run_gams(source, **kwargs)
        self.assertLess(time.perf_counter() - started, limit, source[-300:])
        return ctx

    def records(self, sizes, count, value=""):
        rng = random.Random(1)
        keys = set()
        while len(keys) < count:
            keys.add(tuple(rng.randrange(n) + 1 for n in sizes))
        return ", ".join(".".join(f"{x}{n}" for x, n in zip("ijk", key)) + value for key in sorted(keys))

    def test_sum_over_a_three_dimensional_map(self):  # 0.04 s
        ctx = self.timed(
            "Set i /i1*i300/, j /j1*j300/, k /k1*k300/;\n"
            f"Set m(i,j,k) / {self.records((300, 300, 300), 1000)} /;\n"
            "Scalar a, b, c; Parameter q(i);\n"
            "a = sum(m(i,j,k), 1); b = sum((i,j,k)$m(i,j,k), 2); q(i) = sum((j,k)$m(i,j,k), 1); c = sum(i, q(i));")
        self.assertEqual([ctx.params[n].values[()] for n in "abc"], [1000.0, 2000.0, 1000.0])

    def sparse(self):
        return ("Set i /i1*i400/, j /j1*j400/, k /k1*k100/;\n"
                f"Parameter p(i,j,k) / {self.records((400, 400, 100), 2000, ' 2')} /;\n")

    def test_assignments_over_sixteen_million_tuples(self):  # 0.1 s
        ctx = self.timed(
            self.sparse() + "Parameter q(i), x(i,j,k); q(i) = 1;\n"
            "x(i,j,k)$p(i,j,k) = 3; x(i,j,k) = p(i,j,k)*q(i); x(i,j,k)$p(i,j,k) = 0; x(i,j,k) = p(i,j,k)$q(i);\n"
            "x(i,j,k)$(p(i,j,k) > 0) = 1;")
        self.assertEqual(len(ctx.params["x"].values), 2000)

    def test_equations_and_fixes_over_sixteen_million_tuples(self):  # 0.1 s
        ctx = self.timed(
            self.sparse() + "Variable y(i,j,k), obj; y.fx(i,j,k)$(not p(i,j,k)) = 0;\n"
            "Equation e(i,j,k), f(i), o;\n"
            "e(i,j,k)$p(i,j,k).. y(i,j,k) =l= p(i,j,k);\n"
            "f(i).. sum((j,k), p(i,j,k)*y(i,j,k)) =g= 0;\n"
            "o.. obj =e= sum((i,j,k)$p(i,j,k), y(i,j,k));\n"
            "Model mm /all/; mm.holdfixed = 1; solve mm using lp minimizing obj;", check_only=True)
        self.assertEqual(len(ctx.solves[0].problem.variables), 2001)

    def test_loop_over_a_map_that_the_body_shrinks(self):  # 0.1 s
        ctx = self.timed(
            "Set i /i1*i400/, j /j1*j400/, k /k1*k100/; Singleton Set s(k) /k1/;\n"
            f"Set m(i,j,k) / {self.records((400, 400, 100), 2000)} /, n(i,j,k); n(i,j,s) = yes$(ord(i) = ord(j)); Scalar c, e;\n"
            "loop((i,j,k)$m(i,j,k), c = c + 1; m(i,j,k) = no;); loop((i,j)$n(i,j,s), e = e + 1;);", limit=10.0)
        self.assertEqual([ctx.params[n].values[()] for n in "ce"], [2000.0, 400.0])

    def growth(self, program, n=1500):
        """Time for four times as many loop iterations, over the time for n: 4 when linear, 16 when quadratic."""
        times = []
        for size in (n, 4 * n):
            best = INF
            for _ in range(3):
                started = time.perf_counter()
                run_gams(program.format(n=size))
                best = min(best, time.perf_counter() - started)
            times.append(best)
        return times[1] / times[0]

    def test_record_updates_keep_indexes(self):  # 0.02 s and 0.1 s
        self.assertLess(self.growth(
            "Set t /t1*t{n}/; Alias (t,tt); Parameter x(t,t), y(t);\n"
            "loop(t, x(t,t) = 1; y(t) = sum(tt$x(tt,t), 1); x(t,t)$y(t) = 2;);"), 10.0)

    def test_growing_a_set_one_element_at_a_time(self):
        self.assertLess(self.growth("Set t /t1*t{n}/, d(t); loop(t, d(t) = yes;);"), 10.0)
        self.assertLess(self.growth("Set t /t1*t{n}/, d(t) /t1/; loop(t$d(t), d(t+1) = yes;);"), 10.0)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1].isdigit():
        case, failures = unittest.TestCase(), {}
        with tempfile.TemporaryDirectory() as scratch:
            for n in range(int(sys.argv[1]), int(sys.argv[2])):
                for kind in (sys.argv[3].split(",") if len(sys.argv) > 3 else ["assign", "failures", "bad", "equations", "blanket"]):
                    try:
                        if kind == "assign":
                            check_program(case, n, scratch)
                        elif kind == "failures":
                            check_failure(case, n, scratch)
                        elif kind == "bad":
                            check_equation_failure(case, n)
                        elif kind == "equations":
                            check_equations(case, n)
                        else:
                            check_blanket(case, n, scratch)
                    except Exception as error:  # noqa: BLE001
                        failures.setdefault(kind, []).append((n, str(error)))
        for kind, found in failures.items():
            print(f"== {kind}: {len(found)} failures, seeds {[n for n, _ in found][:30]}")
            print(min((e for _, e in found), key=len)[:4000])
        print("done", {k: len(v) for k, v in failures.items()})
    else:
        unittest.main()
