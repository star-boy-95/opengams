"""Decode the engine's Detailed observation without executing any statements."""

from __future__ import annotations

import json
import math
import sys
import zlib
from array import array
from base64 import b64decode
from functools import partial

from opengams import errors
from opengams.gdx.model import EPS, FIELDS, NA, UNDF, equation_bounds, fold_label, is_eps, is_na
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
    VarType,
)
from opengams.lang.ad import (
    NLAbsent,
    SMOOTH_UNARY_FUNCS,
    NLBinOp,
    NLConst,
    NLSmoothMin,
    NLSmoothUnary,
    NLUnaryOp,
    NLVar,
    format_affine_equation,
)
from opengams.lang.context import (
    DisplayRecord,
    ExecutionContext,
    Match,
    ModelSymbol,
    SolveRecord,
)
from opengams.lang.storage import EqSymbol, ParamSymbol, SetSymbol, VarSymbol

_SPECIAL = {"EPS": EPS, "NA": NA, "UNDF": UNDF, "INF": float("inf"), "-INF": float("-inf")}


def diagnostic(d, unsupported=False):
    kind = errors.NotSupportedError if unsupported else getattr(errors, d["kind"], errors.OpenGAMSError)
    message = ("Not supported by the Rust engine: " if unsupported else "") + d["message"]
    if not issubclass(kind, errors.SourceError):
        return kind(message)
    exc = kind(message, d["line"])
    exc.col = d["col"]
    return exc.locate(errors.SourceOrigin(d["file"], d["line"], tuple(map(tuple, d["chain"]))))


def number(value):
    return _SPECIAL[value] if isinstance(value, str) else value


def pack(x):
    if math.isnan(x):
        return "NA" if is_na(x) else "UNDF"
    if math.isinf(x):
        return "INF" if x > 0 else "-INF"
    return "EPS" if is_eps(x) else float(x)


def records(rows):
    return {tuple(key): number(x) for key, x in rows}


class Tables:
    """Reads the packed records of a state: label numbers and values as arrays, which take little memory."""

    def __init__(self, labels):
        self.labels = labels
        self.seen = {}  # symbols over the same domains often have the same keys

    @staticmethod
    def _array(kind, text):
        out = array(kind, b64decode(text))
        if sys.byteorder == "big":
            out.byteswap()
        return out

    def keys(self, data):
        text, count = data["keys"], data["count"]
        if not text:
            return [()] * count
        found = self.seen.get((count, text))
        if found is None:
            numbers = self._array("I", text)
            names = map(self.labels.__getitem__, numbers)
            found = self.seen[count, text] = list(zip(*[names] * (len(numbers) // count)))
        return found

    def read(self, data):
        """Keys and values in the order of the engine."""
        if isinstance(data, list):  # keys of different length
            return [tuple(key) for key, _ in data], [number(x) for _, x in data]
        return self.keys(data), self._array("d", data["values"]).tolist()

    def elements(self, data):
        """Keys and explanatory texts of a set."""
        if isinstance(data, list):
            keys = [tuple(key) for key, _ in data]
            return keys, {key: text for key, (_, text) in zip(keys, data) if text}
        keys = self.keys(data)
        return keys, {keys[n]: text for n, text in data["texts"]}


def expression(steps):
    stack = []
    for kind, arg in steps:
        if kind == "number":
            stack.append(NLConst(number(arg)))
        elif kind == "column":
            stack.append(NLVar(arg))
        elif kind == "absent":
            stack.append(NLAbsent(-1 - arg[0], number(arg[1]), number(arg[2])))
        elif kind == "unary":
            stack.append(NLUnaryOp(arg, stack.pop()))
        elif kind == "smooth":
            mu, right, left = stack.pop(), stack.pop(), stack.pop()
            stack.append(NLSmoothMin(arg, left, right, mu.value))
        elif kind == "binary":
            right, left = stack.pop(), stack.pop()
            if arg in SMOOTH_UNARY_FUNCS:
                stack.append(NLSmoothUnary(arg, left, right.value))
            else:
                stack.append(NLBinOp(arg, left, right))
        else:
            raise errors.NotSupportedError(f"Not supported by the Rust engine: expression step {kind}")
    node, = stack
    return node


def problem(ctx, item):
    data = item["problem"]
    objective = data["objective"]
    out = OptimizationProblem(
        item["model"], ProblemType(item["type"]), ObjSense.MAX if data["maximize"] else ObjSense.MIN,
        objective, 0 if objective else -1, options=data["options"], one_branch=data.get("one_branch", False),
        undecided=data.get("undecided", []), doubtful=data.get("doubtful", []),
        missed=[(number(off), name) for off, name in data.get("missed", ())],
    )
    for j, ((name, key), col) in enumerate(zip(item["columns"], data["columns"], strict=True)):
        kind = VarType(col["type"])
        if item["type"] in ("rmip", "rminlp", "rmiqcp") and kind in (VarType.BINARY, VarType.INTEGER):
            kind = VarType.POSITIVE
        out.variables.append(VariableIR(
            j, name, tuple(key), kind, number(col["lower"]), number(col["upper"]),
            number(col["initial"]), col["description"], number(col["scale"]),
        ))
    names = ctx.full_names(out.variables)
    for i, ((name, key), row) in enumerate(zip(item["rows"], data["rows"], strict=True)):
        eq = EquationIR(
            i, name, tuple(key), EqSense(f"={row['sense']}="), rhs=number(row["rhs"]),
            description=row["description"], scale=number(row["scale"]), level_shift=number(row["shift"]),
            pair_col=-1 if row["pair"] is None else row["pair"],
        )
        if "terms" in row:
            eq.linear_coeffs = {j: number(x) for j, x in row["terms"]}
            eq.expr_text = format_affine_equation(eq.linear_coeffs, eq.rhs, eq.sense.value, names)
        else:
            eq.is_linear = False
            eq.nl_node = expression(row["steps"])
            eq.nl_eval = eq.nl_node.eval_and_grad
            eq.expr_text = "<nonlinear expression>"
        if "written" in row:  # only where the finished row has lost digits or a variable
            eq.exact = partial(expression, row["written"])
            eq.finish(partial(expression, row["steps"]) if "steps" in row else None)
        out.equations.append(eq)
    return out


def result(item):
    report = item["report"]
    return SolveResult(
        report["solver_name"], SolveStatus(item["solve_status"]), ModelStatus(item["model_status"]),
        objective_value=number(item["objective"]), best_bound=number(item["best_bound"]),
        mip_gap=number(item["mip_gap"]), nodes=item["nodes"], iterations=report["iterations"],
        solve_time=report["solve_time"], message=report["message"],
        degenerate=item.get("degenerate", False), rejected=item.get("rejected", False),
        redefined=item.get("redefined", []),
        **{k: list(map(number, item[k])) for k in ("primal", "reduced_costs", "equation_levels", "duals")},
    )


def store(line):
    """The record of a solve as it stays in memory until somebody needs it."""
    return zlib.compress(line, 1)


def read(item):
    return json.loads(zlib.decompress(item)) if isinstance(item, bytes) else item


def _stored_problem(known, item):
    return problem(known, read(item))


def solves(ctx, items):
    known = ExecutionContext(names=ctx.names, labels=ctx.labels)  # all that the names of variables need
    latest = {}
    out = []
    for item in items:
        data = read(item)
        if isinstance(item, bytes):
            record = SolveRecord.later(data["line"], data["model"], partial(_stored_problem, known, item), result(data))
        else:
            record = SolveRecord(data["line"], data["model"], problem(known, data), result(data))
        latest[data["model"]] = record
        out.append(record)
    for name, record in latest.items():
        ctx.models[name].last_problem, ctx.models[name].last_result = record.problem, record.result
    return out


def encode(ctx):
    """The symbols, options and models of a context, from which another program can start."""

    def rows(values):
        labels.update(dict.fromkeys(label for key in values for label in key if label not in labels))
        return [(key, pack(x)) for key, x in values.items()]

    def fields(table):
        return [(name, {
            "domain": sym.domain, "description": sym.description,
            "type": sym.var_type.value if table is ctx.vars else sym.type_letter,
            "defaults": [pack(field.default) for field in sym.fields()],
            **{attr: rows(field) for attr, field in zip(FIELDS, sym.fields(), strict=True)},
        }) for name, sym in table.items()]

    labels = dict(ctx.labels)
    sets = []
    for name, sym in ctx.sets.items():
        labels.update(dict.fromkeys(label for key in sym.elements for label in key if label not in labels))
        sets.append((name, {
            "description": sym.description, "domain": sym.domain, "singleton": sym.singleton, "unordered": sym.unordered,
            "records": [(key, sym.element_descs.get(key, "")) for key in sym.elements],
        }))
    out = {
        "sets": sets,
        "params": [(name, {"description": sym.description, "domain": sym.domain, "records": rows(sym.values)})
                   for name, sym in ctx.params.items()],
        "vars": fields(ctx.vars), "eqs": fields(ctx.eqs),
        "models": [(name, {
            "description": model.description, "equations": model.equations, "excluded": model.excluded_equations,
            "pairs": {eq: (match.flipped, match.variables) for eq, match in model.pairs.items()},
            "options": {k: pack(x) for k, x in model.options.items()},
            "results": {k: pack(x) for k, x in model.results.items()},
        }) for name, model in ctx.models.items()],
        "aliases": list(ctx.aliases.items()), "acronyms": ctx.acronyms, "formats": ctx.display_formats,
        "options": {k: pack(x) for k, x in ctx.options.items() if not isinstance(x, str)},
        "solvers": {k: x for k, x in ctx.options.items() if isinstance(x, str)},
        "overridden": sorted(ctx.applied_overrides),
    }
    return {"labels": [text or label for label, text in labels.items()], **out}


def follow(before, ctx):
    """Put what earlier programs reported in front."""
    for name in ("displays", "solves", "log"):
        setattr(ctx, name, getattr(before, name) + getattr(ctx, name))
    ctx.initial_params = before.initial_params | ctx.initial_params
    for name, model in ctx.models.items():
        old = before.models.get(name)
        if old and model.last_result is None:
            model.last_problem, model.last_result = old.last_problem, old.last_result
    return ctx


def context(out, rt):
    s = out["state"]

    def declared(table):
        """The engine sends its tables sorted by name."""
        return ((name, s[table][name]) for name in s["order"][table])

    folded = list(map(fold_label, s["labels"]))
    tables = Tables(s["folded"] or folded)
    ctx = ExecutionContext(
        page_width=int(rt._call_option(32767, 72, 32767, "pagewidth", "pw")),
        base_dir=rt.base_dir, source=out["source"], title=s["title"], names=s["names"],
        aliases=dict(declared("aliases")), acronyms=s["acronyms"], log=s["log"], values_read=out["values_read"],
        labels=dict(zip(folded, s["labels"])), options=s["options"] | s["solvers"],
        display_formats={k: tuple(v) for k, v in s["formats"].items()},
    )
    for name, data in declared("sets"):
        sym = SetSymbol(name, data["domain"], data["description"],
                        singleton=data["singleton"], unordered=data["unordered"])
        keys, sym.element_descs = tables.elements(data["records"])
        sym.elements = list(keys)
        sym.element_set = set(keys)
        ctx.sets[name] = sym
    initial = out["initial_params"] or {}
    for table, target in ((initial, ctx.initial_params), (s["params"], ctx.params)):
        for name in s["order"]["params"]:
            if name not in table:
                continue
            data = table[name]
            target[name] = ParamSymbol(name, data["domain"], data["description"], dict(zip(*tables.read(data["records"]))),
                                       is_scalar=not data["domain"], has_initial_data=name in initial)
    ctx.applied_overrides = rt.param_overrides.keys() & ctx.params.keys()
    ctx.unknown_param_overrides = sorted(rt.param_overrides.keys() - ctx.applied_overrides)
    for table, target in (("vars", ctx.vars), ("eqs", ctx.eqs)):
        for name, data in declared(table):
            if table == "vars":
                symbol = VarSymbol(name, data["domain"], VarType(data["type"]), data["description"])
            else:
                symbol = EqSymbol(name, data["domain"], data["description"], loaded_type=data["type"])
                for field, base in zip((symbol.lower, symbol.upper), equation_bounds(symbol.type_letter), strict=True):
                    field.rebase(base)
            for attr, field, default in zip(FIELDS, symbol.fields(), data["defaults"], strict=True):
                field.cover(number(default), ())
                field.load(*tables.read(data[attr]))
            target[name] = symbol
    for name, data in declared("models"):
        pairs = {}
        for eq, text in data["pairs"].items():
            suffix = text.lstrip("-")[len(eq):]
            names = (suffix[1:],) if suffix.startswith(".") else tuple(suffix[2:-1].split("|"))
            pairs[eq] = Match(names, text.startswith("-"))
        ctx.models[name] = ModelSymbol(
            name, data["description"], data["equations"], data["excluded"], pairs, data["options"],
            {k: number(v) for k, v in data["results"].items()}, defined=True,
        )
    for item in s["displays"]:
        display = DisplayRecord(**item)
        display.layout = tuple(display.layout)
        display.default = number(display.default)
        if display.kind == "SET":
            display.data = list(map(tuple, display.data))
        elif display.dim:
            display.data = records(display.data)
        elif display.label:
            display.data = number(display.data)
        ctx.displays.append(display)
    ctx.solves = solves(ctx, out["solves"])
    origins = {int(line): tuple(origin) for line, origin in out.get("origins", {}).items()}
    for record in ctx.solves + ctx.displays:
        record.origin = origins.get(record.line)
    return follow(rt.ctx, ctx)
