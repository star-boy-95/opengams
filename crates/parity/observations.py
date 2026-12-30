"""Lossless program observations and comparison, independent of reference selection."""

import math
import struct

from opengams.gdx.model import FIELDS, is_eps, is_na


def number(x):
    if x is None:
        return None
    if math.isnan(x):
        return "NA" if is_na(x) else "UNDF"
    if math.isinf(x):
        return "INF" if x > 0 else "-INF"
    return "EPS" if is_eps(x) else float(x)


def state(c):
    def records(values):
        return [[list(key), number(values[key])] for key in c.in_order(values)]

    def symbol(s):
        return {"domain": list(s.domain), "description": s.description}

    def fields(s, kind):
        return dict(
            **symbol(s),
            type=kind,
            defaults=[number(f.default) for f in s.fields()],
            **{name: records(getattr(s, name)) for name in FIELDS},
        )

    def display(d):
        data = d.data
        if isinstance(data, dict):
            data = records(data)
        elif isinstance(data, (int, float)):
            data = number(data)
        return dict(vars(d), default=number(d.default), data=data)

    def model(s):
        timers = {"resusd", "resgen", "etsolver", "etsolve", "etalg"}
        return {
            "description": s.description,
            "equations": list(s.equations),
            "excluded": list(s.excluded_equations),
            "options": dict(s.options),
            "pairs": {k: v.text(k) for k, v in s.pairs.items()},
            "results": {k: number(v) for k, v in s.results.items() if k not in timers},
        }

    return {
        "title": c.title,
        "labels": list(c.labels.values()),
        "names": dict(c.names),
        "aliases": dict(c.aliases),
        "acronyms": list(c.acronyms),
        "sets": {
            k: dict(
                **symbol(s),
                singleton=s.singleton,
                unordered=s.unordered,
                records=[[list(i), s.element_descs.get(i, "")] for i in s.elements],
            )
            for k, s in c.sets.items()
        },
        "params": {
            k: dict(**symbol(s), records=records(s.values)) for k, s in c.params.items()
        },
        "vars": {k: fields(s, s.var_type.value) for k, s in c.vars.items()},
        "eqs": {k: fields(s, s.type_letter) for k, s in c.eqs.items()},
        "models": {k: model(s) for k, s in c.models.items()},
        "displays": [display(d) for d in c.displays],
        "log": list(c.log),
    }


def solve(s):
    r = s.result
    return dict(
        model=s.model_name,
        line=s.line,
        type=s.problem.problem_type.value,
        solver=r.solver_name,
        solve_status=int(r.solve_status),
        model_status=int(r.model_status),
        objective=number(r.objective_value),
        best_bound=number(r.best_bound),
        mip_gap=number(r.mip_gap),
        columns=[[v.symbol, v.indices] for v in s.problem.variables],
        rows=[[e.symbol, e.indices] for e in s.problem.equations],
        **{
            k: list(map(number, getattr(r, k)))
            for k in ("primal", "reduced_costs", "equation_levels", "duals")
        },
    )


def without_notes(out):
    """Drop what tells the Python package how a solution was found. The recordings do not have it."""
    out.pop("results_read", None)
    for s in out.get("solves", ()):
        for name in ("degenerate", "rejected"):
            s.pop(name, None)


def diff(a, b, relaxed=False, path=""):
    """First differing observation. Never compare JSON numbers with Python's == alone."""
    if a is b:
        return
    if (
        isinstance(a, (int, float))
        and not isinstance(a, bool)
        and type(b) in (int, float)
    ):
        if struct.pack("!d", a) == struct.pack("!d", b):
            return
        if relaxed and math.isclose(a, b, rel_tol=1e-6):
            return
    elif isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return f"{path} keys: missing {sorted(a.keys() - b.keys())}, extra {sorted(b.keys() - a.keys())}"
        for k in a:
            why = diff(
                a[k],
                b[k],
                relaxed
                and k not in ("before", "line", "col", "model_status", "solve_status"),
                f"{path}.{k}",
            )
            if why:
                return why
        return
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path} length {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            why = diff(x, y, relaxed, f"{path}[{i}]")
            if why:
                return why
        return
    elif type(a) is type(b) and a == b:
        return
    return f"{path}: {str(a)[:180]!r} != {str(b)[:180]!r}"
