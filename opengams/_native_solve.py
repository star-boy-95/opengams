"""Solve a finished ``OptimizationProblem`` in the Rust engine, as a program with one scalar equation for each row."""

from __future__ import annotations

import math
import re

from opengams import _native_results as results
from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.ir import ProblemType, VarType
from opengams.lang.ad import NLAbsent, NLBinOp, NLConst, NLFunction, NLSmoothMin, NLSmoothUnary, NLUnaryOp, NLVar
from opengams.lang.session import Runtime
from opengams.lang.storage import VarSymbol

# What solvers read from the options of a problem, as attributes of the model
_ATTRIBUTES = ("reslim", "iterlim", "nodlim", "optcr", "optca", "holdfixed", "requestmarginals")
_LONGEST = 50_000_000  # characters of one equation, where a shared expression is written many times


def _constant(x):
    x = float(x)
    if not abs(x) < 1e300:
        raise NotSupportedError(f"The number {x!r} in an equation is too large")
    return repr(x) if x > 0 else f"({x!r})" if x else "0.0"


def _text(root, names):
    """An expression with few parentheses, as the parser limits their depth. Chains of sums and products need none."""
    done = {}  # text, and its precedence: 1 sum, 2 product, 3 anything that stands alone
    for node in root._post_order():
        if isinstance(node, NLConst):
            made = _constant(node.value), 3
        elif isinstance(node, NLVar):
            made = names[node.col], 3
        else:
            args = [done[id(child)] for child in node.children()]
            if isinstance(node, NLBinOp) and node.op in ("+", "-", "*", "/"):
                rank = 1 if node.op in "+-" else 2
                (left, a), (right, b) = args
                left = left if a >= rank else f"({left})"
                right = right if b > rank or b == rank and node.op in "+*" else f"({right})"
                made = f"{left} {node.op} {right}", rank
            elif isinstance(node, NLBinOp) and node.op == "**":
                left, right = (text if rank == 3 else f"({text})" for text, rank in args)
                made = f"({left}**{right})", 3
            elif isinstance(node, NLUnaryOp) and node.op in ("+", "-"):
                made = f"({node.op}{args[0][0] if args[0][1] > 1 else f'({args[0][0]})'})", 3
            else:
                inner = [text for text, _ in args]
                if isinstance(node, NLSmoothUnary):
                    inner.append(_constant(node.s))
                elif isinstance(node, NLSmoothMin):
                    inner.append(_constant(node.mu))
                made = f"{node.name if isinstance(node, NLFunction) else node.op}({', '.join(inner)})", 3
        if len(made[0]) > _LONGEST:
            raise NotSupportedError("An equation is too long to be written as text")
        done[id(node)] = made
    return done[id(root)]


def _equation(eq, root, names):
    if root is None:
        if eq.nl_eval is not None:
            raise NotSupportedError(f"Equation {eq.full_name} is only known as a Python function")
        terms = [f"{'-' if a < 0 else '+'} {_constant(abs(a))}*{names[j]}" for j, a in eq.linear_coeffs.items()]
        return " ".join(terms) or "0", _constant(eq.rhs)
    if isinstance(root, NLBinOp) and root.op == "-":
        return _text(root.left, names)[0], _text(root.right, names)[0]
    return _text(root, names)[0], "0"


def _unchanged(eq, root, start):
    """Whether the finished row still stems from the equation as written. A caller may have changed one of the two."""
    for shift in (0.0, 0.7):
        x = {col: value + shift for col, value in start.items()}
        x.update((node.col, min(max(shift, node.lower), node.upper)) for node in root._post_order() if isinstance(node, NLAbsent))
        try:
            nodes, values = root._sweep(x)
            found, _ = eq.eval_residual(x)
        except LookupError:  # another variable
            return False
        except (ArithmeticError, ValueError, OpenGAMSError):  # outside the domain of a function
            continue
        size = max(map(abs, values.values()))
        if math.isfinite(size) and abs(values[id(root)] - found) > 1e-11 * size:  # more than rounding
            return False
    return True


def program(problem, rt, written):
    """The equations as source text. Column j is called vj and row i is called ri: any user name would need care.
    The variables go into ``rt.ctx``, with their exact bounds and levels."""
    start = {v.col: v.initial for v in problem.variables}
    names = {v.col: f"v{v.col}" for v in problem.variables}

    def declare(name, kind, lower, upper, level):
        symbol = rt.ctx.vars[name] = VarSymbol(name, [], kind)
        symbol.lower[()], symbol.upper[()], symbol.level[()] = lower, upper, level

    for v in problem.variables:
        declare(names[v.col], v.var_type, v.lower, v.upper, v.initial)
    lines = [f"Equations {', '.join(f'r{eq.row}' for eq in problem.equations)};"] if problem.equations else []
    for eq in problem.equations:
        root = eq.nl_node
        exact = eq.exact() if eq.exact is not None else None
        if exact is not None and (written or _unchanged(eq, exact, start)):
            root = exact
            for node in root._post_order():
                if isinstance(node, NLAbsent) and node.col not in names:  # it cancels out, but not in the equation as written
                    names[node.col] = f"a{-node.col}"
                    low, high = node.lower, node.upper
                    if problem.problem_type is ProblemType.MCP:  # bounds would need an equation; any value will do
                        low = high = min(max(0.0, low), high)
                    declare(names[node.col], VarType.FREE, low, high, 0.0)
        left, right = _equation(eq, root, names)
        lines.append(f"r{eq.row}.. {left} {eq.sense.value} {right};")
    pairs = ", ".join(f"r{eq.row}" + (f".v{eq.pair_col}" if eq.pair_col >= 0 else "") for eq in problem.equations)
    lines.append(f"Model m / {pairs} /;")
    for name, value in problem.options.items():
        if name.lower() in _ATTRIBUTES and isinstance(value, (int, float)):
            lines.append(f"m.{name} = {'inf' if value == math.inf else _constant(value)};")
    goal = "" if problem.objective_col < 0 else f" {problem.sense.value} v{problem.objective_col}"
    lines.append(f"Solve m using {problem.problem_type.value}{goal};")
    return "\n".join(lines)


def renamed(text, problem):
    """A message of the engine with the names of the problem."""
    items = {"v": problem.variables, "r": problem.equations}
    return re.sub(r"\b([vr])(\d+)\b", lambda m: items[m[1]][int(m[2])].full_name if int(m[2]) < len(items[m[1]]) else m[0], text)


def runtime(solver):
    return Runtime(forced_solver=solver, allow_file_io=False)


def answer(problem, item):
    """The engine's answer in the order of the problem. It may leave out columns and rows that decide nothing."""
    out = results.result(item)
    out.message = renamed(out.message, problem)
    columns = [int(name[1:]) if name[0] == "v" else None for name, _ in item["columns"]]
    rows = [int(name[1:]) for name, _ in item["rows"]]

    def full(values, places, rest):
        for j, x in zip(places, values):
            if j is not None:
                rest[j] = x
        return rest

    if out.primal:
        out.primal = full(out.primal, columns, [min(max(v.initial, v.lower), v.upper) for v in problem.variables])
    if out.reduced_costs:
        out.reduced_costs = full(out.reduced_costs, columns, [0.0] * problem.num_vars)
    if out.duals:
        out.duals = full(out.duals, rows, [0.0] * problem.num_eqs)
    if out.equation_levels:
        levels = full(out.equation_levels, rows, [None] * problem.num_eqs)
        for i, row in zip(rows, item["problem"]["rows"]):  # the engine may have collected other constants on the right
            rhs = results.number(row["rhs"])
            if rhs != problem.equations[i].rhs:
                levels[i] += problem.equations[i].rhs - rhs
        out.equation_levels = [
            eq.eval_residual(out.primal)[0] + eq.rhs if x is None else x for eq, x in zip(problem.equations, levels)]
    return out
