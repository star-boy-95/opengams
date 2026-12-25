"""Optional adapter for the COIN-OR Bonmin executable, by the .nl and .sol files of the AMPL solver library.

Bonmin only proposes the integers and a point. The model is then solved with these integers and the point verified as
for the built-in solver, so that a solution is reported as an integer solution, without a claim of global optimality.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from opengams.errors import SolverError
from opengams.ir import EqSense, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveResult, SolveStatus, VarType
from opengams.lang.ad import NLBinOp, NLConst, NLNode, NLSmoothMin, NLSmoothUnary, NLUnaryOp, NLVar
from opengams.solvers.base import SolverBackend
from opengams.solvers.minlp import _Search

_BINARY = {"+": "o0", "-": "o1", "*": "o2", "/": "o3", "**": "o5", "min": "o11\n2", "max": "o12\n2"}
_UNARY = {"-": "o16", "abs": "o15", "tanh": "o37", "tan": "o38", "sqrt": "o39", "sinh": "o40", "sin": "o41", "log10": "o42",
          "log": "o43", "exp": "o44", "cosh": "o45", "cos": "o46", "arctan": "o49", "arcsin": "o51", "arccos": "o53"}


def _expression(root: NLNode, position: dict[int, int]) -> str:
    """The expression in prefix notation. Common subexpressions are repeated."""
    lines: list[str] = []
    stack = [root]
    while stack:
        node = stack.pop()
        op = getattr(node, "op", "")
        if isinstance(node, NLConst):
            lines.append(f"n{node.value!r}")
        elif isinstance(node, NLVar):
            lines.append(f"v{position[node.col]}")
        elif isinstance(node, NLUnaryOp) and op == "+":
            stack.append(node.arg)
        elif isinstance(node, NLUnaryOp) and not isinstance(node, NLSmoothUnary) and op in _UNARY:
            lines.append(_UNARY[op])
            stack.append(node.arg)
        elif isinstance(node, NLUnaryOp) and op == "sqr":
            lines.append("o5")
            stack += [NLConst(2.0), node.arg]
        elif isinstance(node, NLUnaryOp) and op == "log2":
            lines += ["o3", "o43"]
            stack += [NLConst(math.log(2.0)), node.arg]
        elif isinstance(node, NLUnaryOp) and op == "entropy":
            lines += ["o16", "o2"]
            stack += [NLUnaryOp("log", node.arg), node.arg]
        elif isinstance(node, NLBinOp) and op in _BINARY and not isinstance(node, NLSmoothMin):
            lines.append(_BINARY[op])
            stack += [node.right, node.left]
        else:
            raise SolverError(f"The bonmin adapter has no operator for {op or type(node).__name__!r}; use option minlp = minlp")
    return "\n".join(lines)


def export_nl(problem: OptimizationProblem) -> tuple[str, list[int]]:
    """The model as text .nl file, and the columns in the order of its variables."""
    rows = sorted((eq for eq in problem.equations if eq.sense != EqSense.FREE), key=lambda eq: eq.is_linear)
    nonlinear = {col for eq in rows if not eq.is_linear for col in eq.nl_node.referenced_vars()}
    kinds = {VarType.BINARY: 1, VarType.INTEGER: 2}

    def place(col: int) -> tuple[int, int, int]:
        kind = kinds.get(problem.variables[col].var_type, 0)
        return (0, min(kind, 1), col) if col in nonlinear else (1, kind, col)

    order = sorted(range(problem.num_vars), key=place)
    position = {col: n for n, col in enumerate(order)}
    entries = [dict.fromkeys(eq.nl_node.referenced_vars(), 0.0) if not eq.is_linear else eq.linear_coeffs for eq in rows]
    discrete = [col for col in order if problem.variables[col].var_type in kinds]
    linear = [problem.variables[col].var_type for col in discrete if col not in nonlinear]
    out = [
        "g3 1 1 0",
        f" {len(order)} {len(rows)} 1 0 {sum(eq.sense == EqSense.EQ for eq in rows)}",
        f" {sum(not eq.is_linear for eq in rows)} 0",
        " 0 0",
        f" {len(nonlinear)} 0 0",
        " 0 0 0 1",
        f" {linear.count(VarType.BINARY)} {linear.count(VarType.INTEGER)} 0 {len(discrete) - len(linear)} 0",
        f" {sum(map(len, entries))} 1",
        " 0 0",
        " 0 0 0 0 0",
    ]
    for n, eq in enumerate(rows):
        out += [f"C{n}", "n0" if eq.is_linear else _expression(eq.nl_node, position)]
    out += [f"O0 {0 if problem.sense == ObjSense.MIN else 1}", "n0", f"x{len(order)}"]
    out += (f"{n} {problem.variables[col].initial!r}" for n, col in enumerate(order))
    out.append("r")
    codes = {EqSense.LE: 1, EqSense.GE: 2, EqSense.EQ: 4}
    out += (f"{codes[eq.sense]} {eq.rhs if eq.is_linear else 0.0!r}" for eq in rows)
    out.append("b")
    for col in order:
        v = problem.variables[col]
        low, high = v.lower, v.upper
        if v.var_type == VarType.BINARY:
            low, high = max(low, 0.0), min(high, 1.0)
        out.append(
            f"4 {low!r}" if low == high else f"0 {low!r} {high!r}" if math.isfinite(low) and math.isfinite(high)
            else f"2 {low!r}" if math.isfinite(low) else f"1 {high!r}" if math.isfinite(high) else "3")
    counts = [0] * len(order)
    for entry in entries:
        for col in entry:
            counts[position[col]] += 1
    out.append(f"k{len(order) - 1}")
    out += (str(sum(counts[:n + 1])) for n in range(len(order) - 1))
    for n, entry in enumerate(entries):
        if entry:
            out.append(f"J{n} {len(entry)}")
            out += (f"{place} {value!r}" for place, value in sorted((position[col], value) for col, value in entry.items()))
    out += ["G0 1", f"{position[problem.objective_col]} 1"]
    return "\n".join(out) + "\n", order


def read_sol(text: str, num_vars: int) -> tuple[Optional[list[float]], int]:
    """The primal values, if there are any, and the AMPL result code (-1 if there is none)."""
    lines = [line.strip() for line in text.splitlines()]
    code = next((int(line.split()[2]) for line in lines if line.startswith("objno") and len(line.split()) > 2), -1)
    if "Options" not in lines:
        return None, code
    at = lines.index("Options") + 1
    at += int(lines[at]) + 1
    _, duals, _, primals = (int(line) for line in lines[at:at + 4])
    at += 4 + duals
    values = [float(line) for line in lines[at:at + primals]]
    return (values if len(values) == num_vars and all(map(math.isfinite, values)) else None), code


class BonminSolver(SolverBackend):
    name = "bonmin"
    description = "COIN-OR Bonmin (via the bonmin executable, optional); its solutions are verified, not its bounds"
    supported_types = (ProblemType.MINLP, ProblemType.MIQCP)
    is_builtin = False

    def is_available(self) -> bool:
        return shutil.which("bonmin") is not None

    def solve(self, problem: OptimizationProblem) -> SolveResult:
        search = _Search(problem)
        result = search.prepare() or self._solve(problem, search)
        result.solver_name = self.name
        return result

    def _solve(self, problem: OptimizationProblem, search: _Search) -> SolveResult:
        text, order = export_nl(problem)
        left = max(1.0, search.deadline - time.perf_counter())
        options = {"time_limit": 0.9 * left, "node_limit": search.nodlim, "allowable_gap": search.optca,
                   "allowable_fraction_gap": search.optcr}
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "model.nl"
            model.write_text(text, encoding="ascii")
            (Path(folder) / "bonmin.opt").write_text(
                "".join(f"bonmin.{name} {value}\n" for name, value in options.items()), encoding="ascii")
            try:
                done = subprocess.run([str(shutil.which("bonmin")), str(model), "-AMPL"], cwd=folder, capture_output=True,
                                      text=True, check=False, timeout=left)
            except subprocess.TimeoutExpired:
                return search.finish(ModelStatus.NO_SOLUTION, "Bonmin exceeded the time limit", SolveStatus.RESOURCE_INTERRUPT)
            solution = model.with_suffix(".sol")
            if not solution.exists():
                raise SolverError(f"bonmin failed: {(done.stderr or done.stdout).strip()[-500:]}")
            try:
                values, code = read_sol(solution.read_text(encoding="utf-8", errors="replace"), len(order))
            except (ValueError, IndexError) as exc:
                raise SolverError(f"The solution file of bonmin cannot be read: {exc}") from exc
        if values is not None:
            point = [0.0] * len(order)
            for col, value in zip(order, values):
                point[col] = value
            search.try_rounded(search.root, point)
        interrupt = SolveStatus.RESOURCE_INTERRUPT if 400 <= code < 500 else SolveStatus.NORMAL_COMPLETION
        if search.best is None:
            if 200 <= code < 300:
                return search.finish(ModelStatus.LOCALLY_INFEASIBLE, "Bonmin found no feasible point, which is not verified")
            return search.finish(ModelStatus.NO_SOLUTION, f"Bonmin returned no point that satisfies the model (code {code})", interrupt)
        search.floor = -math.inf
        result = search.conclude()
        if result.solve_status == SolveStatus.NORMAL_COMPLETION:
            result.solve_status = interrupt
        return result
