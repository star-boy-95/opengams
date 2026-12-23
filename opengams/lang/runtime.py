"""GAMS runtime interpreter, symbol table, and algebraic model instantiator."""

from __future__ import annotations

import itertools
import math
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from opengams.errors import EvaluationError, ModelError
from opengams.ir import (
    INF,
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
from opengams.lang import ast_nodes as ast
from opengams.lang.ad import (
    AffineExpr,
    NLNode,
    SymExpr,
    format_affine_equation,
    sym_add,
    sym_const,
    sym_div,
    sym_mul,
    sym_neg,
    sym_pow,
    sym_sub,
    sym_unary_func,
    sym_var,
)
from opengams.lang.parser import parse_gams


# ---------------------------------------------------------------------------
# Runtime symbol containers
# ---------------------------------------------------------------------------


@dataclass
class SetSymbol:
    name: str
    domain: list[str]
    description: str = ""
    elements: list[tuple[str, ...]] = field(default_factory=list)
    element_set: set[tuple[str, ...]] = field(default_factory=set)
    element_descs: dict[tuple[str, ...], str] = field(default_factory=dict)

    def add(self, key: tuple[str, ...], desc: str = "") -> None:
        if key not in self.element_set:
            self.elements.append(key)
            self.element_set.add(key)
        if desc:
            self.element_descs[key] = desc

    def remove(self, key: tuple[str, ...]) -> None:
        if key in self.element_set:
            self.element_set.remove(key)
            self.elements = [e for e in self.elements if e != key]

    @property
    def dim(self) -> int:
        if self.domain:
            return len(self.domain)
        if self.elements:
            return len(self.elements[0])
        return 1

    def members_1d(self) -> list[str]:
        return [e[0] for e in self.elements]


@dataclass
class ParamSymbol:
    name: str
    domain: list[str]
    description: str = ""
    values: dict[tuple[str, ...], float] = field(default_factory=dict)
    is_scalar: bool = False

    def get(self, key: tuple[str, ...]) -> float:
        return self.values.get(key, 0.0)

    def set(self, key: tuple[str, ...], val: float) -> None:
        if val == 0.0:
            self.values.pop(key, None)
        else:
            self.values[key] = float(val)


@dataclass
class VarSymbol:
    name: str
    domain: list[str]
    var_type: VarType = VarType.FREE
    description: str = ""
    # Sparse attribute overrides keyed by index tuple
    level: dict[tuple[str, ...], float] = field(default_factory=dict)
    marginal: dict[tuple[str, ...], float] = field(default_factory=dict)
    lower: dict[tuple[str, ...], float] = field(default_factory=dict)
    upper: dict[tuple[str, ...], float] = field(default_factory=dict)
    fixed: dict[tuple[str, ...], float] = field(default_factory=dict)

    def default_bounds(self) -> tuple[float, float]:
        if self.var_type == VarType.POSITIVE:
            return (0.0, INF)
        if self.var_type == VarType.NEGATIVE:
            return (-INF, 0.0)
        if self.var_type == VarType.BINARY:
            return (0.0, 1.0)
        if self.var_type == VarType.INTEGER:
            return (0.0, INF)
        return (-INF, INF)

    def effective_bounds(self, key: tuple[str, ...]) -> tuple[float, float]:
        if key in self.fixed:
            fx = self.fixed[key]
            return (fx, fx)
        dlo, dup = self.default_bounds()
        lo = self.lower.get(key, dlo)
        up = self.upper.get(key, dup)
        if self.var_type == VarType.BINARY:
            lo = max(0.0, lo)
            up = min(1.0, up)
        return (lo, up)


@dataclass
class EqSymbol:
    name: str
    domain: list[str]
    description: str = ""
    definition: Optional[ast.EqDef] = None
    level: dict[tuple[str, ...], float] = field(default_factory=dict)
    marginal: dict[tuple[str, ...], float] = field(default_factory=dict)
    lower: dict[tuple[str, ...], float] = field(default_factory=dict)
    upper: dict[tuple[str, ...], float] = field(default_factory=dict)


@dataclass
class ModelSymbol:
    name: str
    description: str = ""
    equations: list[str] = field(default_factory=list)
    last_problem: Optional[OptimizationProblem] = None
    last_result: Optional[SolveResult] = None


@dataclass
class DisplayRecord:
    line: int
    label: str
    data: Any  # float, str, or dict[tuple[str, ...], float]
    dim: int = 0


@dataclass
class SolveRecord:
    line: int
    model_name: str
    problem: OptimizationProblem
    result: SolveResult


@dataclass
class ExecutionContext:
    """Full state of an executed GAMS program."""

    title: str = ""
    source: str = ""
    base_dir: str = "."
    sets: dict[str, SetSymbol] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)  # alias -> canonical set name
    params: dict[str, ParamSymbol] = field(default_factory=dict)
    vars: dict[str, VarSymbol] = field(default_factory=dict)
    eqs: dict[str, EqSymbol] = field(default_factory=dict)
    models: dict[str, ModelSymbol] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=lambda: {
        "decimals": 3,
        "optcr": 1e-6,
        "optca": 1e-9,
        "iterlim": 100000,
        "reslim": 60.0,
        "nodlim": 10000,
    })
    displays: list[DisplayRecord] = field(default_factory=list)
    solves: list[SolveRecord] = field(default_factory=list)

    def resolve_set(self, name: str) -> Optional[SetSymbol]:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return self.sets.get(low)

    def resolve_set_name(self, name: str) -> str:
        low = name.lower()
        while low in self.aliases:
            low = self.aliases[low]
        return low


# ---------------------------------------------------------------------------
# Runtime Interpreter
# ---------------------------------------------------------------------------


class GAMSRuntime:
    """Executes a GAMS Program AST and invokes solver backends on Solve statements."""

    def __init__(
        self,
        solve_callback: Optional[Callable[[OptimizationProblem, Optional[str]], SolveResult]] = None,
        forced_solver: Optional[str] = None,
        base_dir: str = ".",
        param_overrides: Optional[dict[str, Any]] = None,
        check_only: bool = False,
    ) -> None:
        self.solve_callback = solve_callback
        self.forced_solver = forced_solver
        self.base_dir = base_dir
        self.param_overrides = {k.lower(): v for k, v in (param_overrides or {}).items()}
        self.check_only = check_only
        self.ctx = ExecutionContext(base_dir=base_dir)

    def run_source(self, source: str) -> ExecutionContext:
        program = parse_gams(source, base_dir=self.base_dir)
        return self.run_program(program)

    def run_program(self, program: ast.Program) -> ExecutionContext:
        self.ctx.title = program.title
        self.ctx.source = program.source
        for stmt in program.statements:
            self._exec_stmt(stmt, env={})
        return self.ctx

    # ------------------------------------------------------------------
    # Statement execution
    # ------------------------------------------------------------------

    def _exec_stmt(self, stmt: ast.Statement, env: dict[str, tuple[str, str]]) -> None:
        """Execute a statement.

        env maps active index variable name (e.g. 'i' or alias 'ip') -> (canonical_set_name, element_label).
        """
        if isinstance(stmt, ast.SetDecl):
            self._exec_set_decl(stmt)
        elif isinstance(stmt, ast.AliasDecl):
            self._exec_alias_decl(stmt)
        elif isinstance(stmt, ast.ScalarDecl):
            self._exec_scalar_decl(stmt)
        elif isinstance(stmt, ast.ParamDecl):
            self._exec_param_decl(stmt)
        elif isinstance(stmt, ast.TableDecl):
            self._exec_table_decl(stmt)
        elif isinstance(stmt, ast.VarDecl):
            self._exec_var_decl(stmt)
        elif isinstance(stmt, ast.EqDecl):
            self._exec_eq_decl(stmt)
        elif isinstance(stmt, ast.EqDef):
            self._exec_eq_def(stmt)
        elif isinstance(stmt, ast.ModelDecl):
            self._exec_model_decl(stmt)
        elif isinstance(stmt, ast.OptionStmt):
            self.ctx.options.update(stmt.options)
        elif isinstance(stmt, ast.AssignStmt):
            self._exec_assign(stmt, env)
        elif isinstance(stmt, ast.SolveStmt):
            self._exec_solve(stmt)
        elif isinstance(stmt, ast.DisplayStmt):
            self._exec_display(stmt, env)
        elif isinstance(stmt, ast.LoopStmt):
            self._exec_loop(stmt, env)
        elif isinstance(stmt, ast.IfStmt):
            val = self._eval_numeric(stmt.cond, env)
            branch = stmt.then_body if abs(val) > 1e-12 else stmt.else_body
            for s in branch:
                self._exec_stmt(s, env)
        elif isinstance(stmt, ast.AbortStmt):
            should_abort = True
            if stmt.cond is not None:
                should_abort = abs(self._eval_numeric(stmt.cond, env)) > 1e-12
            if should_abort:
                raise EvaluationError(f"Aborted: {stmt.message or 'condition triggered'}", stmt.line)
        elif isinstance(stmt, ast.GdxStmt):
            self._exec_gdx(stmt)
        else:
            raise EvaluationError(f"Unsupported statement type: {type(stmt).__name__}", stmt.line)

    def _exec_set_decl(self, stmt: ast.SetDecl) -> None:
        for item in stmt.items:
            sym = self.ctx.sets.get(item.name)
            if sym is None:
                sym = SetSymbol(
                    name=item.name,
                    domain=item.domain,
                    description=item.description,
                )
                self.ctx.sets[item.name] = sym
            elif item.description:
                sym.description = item.description
            if item.has_data:
                for entry in item.elements:
                    sym.add(entry.key, entry.description)

    def _exec_alias_decl(self, stmt: ast.AliasDecl) -> None:
        if len(stmt.names) < 2:
            raise EvaluationError("Alias requires at least 2 set names", stmt.line)
        root = self.ctx.resolve_set_name(stmt.names[0])
        if root not in self.ctx.sets:
            raise EvaluationError(f"Unknown set {stmt.names[0]!r} in Alias", stmt.line)
        for alias_name in stmt.names[1:]:
            self.ctx.aliases[alias_name] = root

    def _exec_scalar_decl(self, stmt: ast.ScalarDecl) -> None:
        for item in stmt.items:
            sym = ParamSymbol(
                name=item.name,
                domain=[],
                description=item.description,
                is_scalar=True,
            )
            val = item.value if item.value is not None else 0.0
            if item.name in self.param_overrides:
                ov = self.param_overrides[item.name]
                if isinstance(ov, (int, float)):
                    val = float(ov)
            sym.set((), val)
            self.ctx.params[item.name] = sym

    def _exec_param_decl(self, stmt: ast.ParamDecl) -> None:
        for item in stmt.items:
            sym = ParamSymbol(
                name=item.name,
                domain=item.domain,
                description=item.description,
                is_scalar=(len(item.domain) == 0),
            )
            if item.has_data:
                for k, v in item.data.items():
                    sym.set(k, v)
            # Apply MIRO/CLI parameter overrides if provided
            if item.name in self.param_overrides:
                ov = self.param_overrides[item.name]
                if isinstance(ov, dict):
                    for raw_k, v in ov.items():
                        kt = tuple(p.strip().lower() for p in str(raw_k).split(".")) if raw_k else ()
                        sym.set(kt, float(v))
                elif isinstance(ov, (int, float)) and not item.domain:
                    sym.set((), float(ov))
            self.ctx.params[item.name] = sym

    def _exec_table_decl(self, stmt: ast.TableDecl) -> None:
        sym = ParamSymbol(
            name=stmt.name,
            domain=stmt.domain,
            description=stmt.description,
        )
        for k, v in stmt.data.items():
            sym.set(k, v)
        if stmt.name in self.param_overrides and isinstance(self.param_overrides[stmt.name], dict):
            for raw_k, v in self.param_overrides[stmt.name].items():
                kt = tuple(p.strip().lower() for p in str(raw_k).split("."))
                sym.set(kt, float(v))
        self.ctx.params[stmt.name] = sym

    def _exec_var_decl(self, stmt: ast.VarDecl) -> None:
        vtype = VarType(stmt.var_type)
        for item in stmt.items:
            existing = self.ctx.vars.get(item.name)
            if existing is not None:
                # Re-declaring variable type (e.g. `Positive Variable x;` after `Variables x(i,j);`)
                existing.var_type = vtype
                if item.domain and not existing.domain:
                    existing.domain = item.domain
                if item.description and not existing.description:
                    existing.description = item.description
            else:
                self.ctx.vars[item.name] = VarSymbol(
                    name=item.name,
                    domain=item.domain,
                    var_type=vtype,
                    description=item.description,
                )

    def _exec_eq_decl(self, stmt: ast.EqDecl) -> None:
        for item in stmt.items:
            self.ctx.eqs[item.name] = EqSymbol(
                name=item.name,
                domain=item.domain,
                description=item.description,
            )

    def _exec_eq_def(self, stmt: ast.EqDef) -> None:
        eq = self.ctx.eqs.get(stmt.name)
        if eq is None:
            # Auto-declare if omitted (convenient extension)
            eq = EqSymbol(name=stmt.name, domain=stmt.indices)
            self.ctx.eqs[stmt.name] = eq
        eq.definition = stmt

    def _exec_model_decl(self, stmt: ast.ModelDecl) -> None:
        self.ctx.models[stmt.name] = ModelSymbol(
            name=stmt.name,
            description=stmt.description,
            equations=stmt.equations,
        )

    def _exec_gdx(self, stmt: ast.GdxStmt) -> None:
        from opengams.gdx.ogdx import load_ogdx, save_ogdx

        path = stmt.filename
        if not os.path.isabs(path):
            path = os.path.join(self.base_dir, path)
        if stmt.action == "unload":
            save_ogdx(self.ctx, path, symbols=stmt.symbols or None)
        else:
            load_ogdx(self.ctx, path, symbols=stmt.symbols or None)

    # ------------------------------------------------------------------
    # Assignments, Loops, Displays
    # ------------------------------------------------------------------

    def _exec_assign(self, stmt: ast.AssignStmt, env: dict[str, tuple[str, str]]) -> None:
        ref = stmt.target
        name = ref.name
        attr = ref.attr

        # Determine free index variables in target indices
        free_indices: list[tuple[str, str]] = []  # (idx_var_name, set_name)
        target_domain = self._get_symbol_domain(name)

        for pos, idx_arg in enumerate(ref.indices):
            if idx_arg.is_literal:
                continue
            if isinstance(idx_arg.expr, ast.SymbolRef):
                iname = idx_arg.expr.name
                if iname not in env:
                    # Resolve which set this index iterates over
                    sname = self._infer_set_for_index(iname, target_domain, pos)
                    if not any(fi[0] == iname for fi in free_indices):
                        free_indices.append((iname, sname))

        # Iterate over all combinations of free indices
        for combo_env in self._iterate_bindings(free_indices, env):
            if stmt.cond is not None:
                if abs(self._eval_numeric(stmt.cond, combo_env)) <= 1e-12:
                    continue
            key = self._resolve_index_tuple(ref.indices, combo_env)
            if key is None:
                continue  # Out-of-bounds lag/lead -> skipped in GAMS
            val = self._eval_numeric(stmt.expr, combo_env)

            # Assign to variable attribute, parameter, or dynamic set
            if name in self.ctx.vars and attr is not None:
                vsym = self.ctx.vars[name]
                if attr == "l":
                    vsym.level[key] = val
                elif attr == "lo":
                    vsym.lower[key] = val
                elif attr == "up":
                    vsym.upper[key] = val
                elif attr == "fx":
                    vsym.fixed[key] = val
                    vsym.level[key] = val
                elif attr == "m":
                    vsym.marginal[key] = val
                else:
                    raise EvaluationError(f"Unknown variable attribute '.{attr}' on {name}", stmt.line)
            elif name in self.ctx.params:
                self.ctx.params[name].set(key, val)
            elif name in self.ctx.sets:
                ssym = self.ctx.sets[name]
                if abs(val) > 1e-12:
                    ssym.add(key)
                else:
                    ssym.remove(key)
            else:
                raise EvaluationError(f"Cannot assign to undeclared symbol {name!r}", stmt.line)

    def _exec_loop(self, stmt: ast.LoopStmt, env: dict[str, tuple[str, str]]) -> None:
        for loop_env in self._iterate_domain_spec(stmt.domain, env):
            for body_stmt in stmt.body:
                self._exec_stmt(body_stmt, loop_env)

    def _exec_display(self, stmt: ast.DisplayStmt, env: dict[str, tuple[str, str]]) -> None:
        for item in stmt.items:
            if isinstance(item, ast.StringLit):
                self.ctx.displays.append(DisplayRecord(stmt.line, "", item.value, dim=0))
            elif isinstance(item, ast.SymbolRef) and not item.indices:
                rec = self._format_symbol_for_display(item, stmt.line)
                self.ctx.displays.append(rec)
            else:
                val = self._eval_numeric(item, env)
                self.ctx.displays.append(DisplayRecord(stmt.line, "expr", val, dim=0))

    def _format_symbol_for_display(self, ref: ast.SymbolRef, line: int) -> DisplayRecord:
        name = ref.name
        attr = ref.attr
        label = f"{name}.{attr}" if attr else name

        if name in self.ctx.vars:
            v = self.ctx.vars[name]
            table = {
                "l": v.level,
                "m": v.marginal,
                "lo": v.lower,
                "up": v.upper,
                "fx": v.fixed,
                None: v.level,
            }.get(attr, v.level)
            if not v.domain:
                return DisplayRecord(line, label, table.get((), 0.0), dim=0)
            return DisplayRecord(line, label, dict(table), dim=len(v.domain))

        if name in self.ctx.eqs:
            eq = self.ctx.eqs[name]
            table = {"l": eq.level, "m": eq.marginal, None: eq.level}.get(attr, eq.level)
            if not eq.domain:
                return DisplayRecord(line, label, table.get((), 0.0), dim=0)
            return DisplayRecord(line, label, dict(table), dim=len(eq.domain))

        if name in self.ctx.params:
            p = self.ctx.params[name]
            if not p.domain:
                return DisplayRecord(line, label, p.get(()), dim=0)
            return DisplayRecord(line, label, dict(p.values), dim=len(p.domain))

        if name in self.ctx.models and attr:
            m = self.ctx.models[name]
            val = self._get_model_attr(m, attr, line)
            return DisplayRecord(line, label, val, dim=0)

        if name in self.ctx.sets:
            s = self.ctx.sets[name]
            return DisplayRecord(line, label, [e for e in s.elements], dim=s.dim)

        raise EvaluationError(f"Unknown symbol {name!r} in display statement", line)

    # ------------------------------------------------------------------
    # Model Instantiation & Solve Execution
    # ------------------------------------------------------------------

    def instantiate_model(
        self,
        model_name: str,
        problem_type_str: str = "lp",
        sense_str: str = "minimizing",
        objective_var: str = "",
    ) -> OptimizationProblem:
        """Algebraically expand a declared Model into a solver-independent OptimizationProblem."""
        m = self.ctx.models.get(model_name.lower())
        if m is None:
            raise ModelError(f"Undeclared model {model_name!r}")

        obj_name = objective_var.lower()
        if obj_name not in self.ctx.vars:
            raise ModelError(f"Objective variable {objective_var!r} is not declared")
        obj_sym = self.ctx.vars[obj_name]
        if obj_sym.domain:
            raise ModelError(f"Objective variable {objective_var!r} must be a scalar variable")

        # Determine which equations are included in this model
        if "all" in m.equations:
            eq_names = [en for en, es in self.ctx.eqs.items() if es.definition is not None]
        else:
            eq_names = []
            for en in m.equations:
                if en not in self.ctx.eqs:
                    raise ModelError(f"Model {model_name!r} references unknown equation {en!r}")
                if self.ctx.eqs[en].definition is None:
                    raise ModelError(f"Equation {en!r} declared but never defined with '..'")
                eq_names.append(en)

        # Variable registry (allocated lazily as referenced by equations, plus objective var first)
        var_list: list[VariableIR] = []
        var_map: dict[tuple[str, tuple[str, ...]], int] = {}

        def get_or_add_var(vname: str, key: tuple[str, ...]) -> int:
            vk = (vname, key)
            if vk in var_map:
                return var_map[vk]
            vsym = self.ctx.vars[vname]
            lo, up = vsym.effective_bounds(key)
            init_val = vsym.level.get(key, 0.0)
            if math.isfinite(lo) and init_val < lo:
                init_val = lo
            if math.isfinite(up) and init_val > up:
                init_val = up
            col = len(var_list)
            var_list.append(
                VariableIR(
                    col=col,
                    symbol=vname,
                    indices=key,
                    var_type=vsym.var_type,
                    lower=lo,
                    upper=up,
                    initial=init_val,
                    description=vsym.description,
                )
            )
            var_map[vk] = col
            return col

        # Ensure objective variable exists at column 0
        obj_col = get_or_add_var(obj_name, ())

        # Expand every equation over its index domain
        equations_ir: list[EquationIR] = []
        for en in eq_names:
            esym = self.ctx.eqs[en]
            edef = esym.definition
            assert edef is not None

            # Determine domain bindings for this equation
            bindings: list[tuple[str, str]] = []
            for pos, idx_name in enumerate(edef.indices):
                sname = self._infer_set_for_index(idx_name, esym.domain, pos)
                bindings.append((idx_name, sname))

            for eq_env in self._iterate_bindings(bindings, {}):
                if edef.cond is not None:
                    if abs(self._eval_numeric(edef.cond, eq_env)) <= 1e-12:
                        continue

                eq_key = tuple(eq_env[idx][1] for idx in edef.indices)
                lhs_expr = self._eval_symbolic(edef.lhs, eq_env, get_or_add_var)
                rhs_expr = self._eval_symbolic(edef.rhs, eq_env, get_or_add_var)
                diff = sym_sub(lhs_expr, rhs_expr)

                row = len(equations_ir)
                sense = EqSense(edef.sense)

                if isinstance(diff, AffineExpr):
                    diff.prune()
                    rhs_val = 0.0 if abs(diff.const) < 1e-15 else -diff.const
                    equations_ir.append(
                        EquationIR(
                            row=row,
                            symbol=en,
                            indices=eq_key,
                            sense=sense,
                            linear_coeffs=dict(diff.coeffs),
                            rhs=rhs_val,
                            is_linear=True,
                            description=esym.description,
                        )
                    )
                else:
                    assert isinstance(diff, NLNode)
                    nl_node = diff

                    def _make_eval(node: NLNode) -> Callable[[list[float]], tuple[float, dict[int, float]]]:
                        return lambda x_vec: node.eval_and_grad(x_vec)

                    equations_ir.append(
                        EquationIR(
                            row=row,
                            symbol=en,
                            indices=eq_key,
                            sense=sense,
                            linear_coeffs={},
                            rhs=0.0,
                            is_linear=False,
                            nl_eval=_make_eval(nl_node),
                            description=esym.description,
                            expr_text="<nonlinear expression>",
                        )
                    )

        # Populate human-readable linear equation text
        var_names = [v.full_name for v in var_list]
        for eq in equations_ir:
            if eq.is_linear:
                eq.expr_text = format_affine_equation(eq.linear_coeffs, eq.rhs, eq.sense.value, var_names)

        # Map problem type
        ptype_map = {
            "lp": ProblemType.LP,
            "mip": ProblemType.MIP,
            "rmip": ProblemType.RMIP,
            "nlp": ProblemType.NLP,
            "qcp": ProblemType.QCP,
            "dnlp": ProblemType.DNLP,
            "minlp": ProblemType.NLP,
        }
        ptype = ptype_map.get(problem_type_str.lower(), ProblemType.LP)

        # Validate linearity for LP / MIP / RMIP
        if ptype in (ProblemType.LP, ProblemType.MIP, ProblemType.RMIP):
            nl_eqs = [eq.full_name for eq in equations_ir if not eq.is_linear]
            if nl_eqs:
                raise ModelError(
                    f"Model {model_name!r} solved as {ptype.value.upper()} contains nonlinear equation(s): "
                    + ", ".join(nl_eqs[:5])
                    + ". Use 'using NLP' instead."
                )

        # RMIP relaxes discrete variables to continuous
        if ptype == ProblemType.RMIP:
            for v in var_list:
                if v.var_type in (VarType.BINARY, VarType.INTEGER):
                    v.var_type = VarType.POSITIVE

        sense_enum = ObjSense.MIN if sense_str.lower().startswith("min") else ObjSense.MAX

        return OptimizationProblem(
            model_name=model_name.lower(),
            problem_type=ptype,
            sense=sense_enum,
            objective_var=obj_name,
            objective_col=obj_col,
            variables=var_list,
            equations=equations_ir,
            options=dict(self.ctx.options),
        )

    def _exec_solve(self, stmt: ast.SolveStmt) -> None:
        problem = self.instantiate_model(
            model_name=stmt.model_name,
            problem_type_str=stmt.problem_type,
            sense_str=stmt.sense,
            objective_var=stmt.objective,
        )
        msym = self.ctx.models[stmt.model_name]
        msym.last_problem = problem

        if self.check_only:
            result = SolveResult(
                solver_name="check-only",
                solve_status=SolveStatus.NORMAL_COMPLETION,
                model_status=ModelStatus.NO_SOLUTION,
                message="Model checked (solve skipped)",
            )
            msym.last_result = result
            self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))
            return

        # Pick solver override: CLI forced_solver > GAMS option <problem_type> > default registry
        solver_pref = self.forced_solver or self.ctx.options.get(problem.problem_type.value)
        if self.solve_callback is not None:
            result = self.solve_callback(problem, str(solver_pref) if solver_pref else None)
        else:
            from opengams.solvers.registry import solve_problem

            result = solve_problem(problem, solver_name=str(solver_pref) if solver_pref else None)

        msym.last_result = result
        self.ctx.solves.append(SolveRecord(stmt.line, stmt.model_name, problem, result))

        # Write solution back into symbol tables (.l, .m)
        if result.primal:
            for v in problem.variables:
                vsym = self.ctx.vars[v.symbol]
                vsym.level[v.indices] = result.primal[v.col]
                if result.reduced_costs and v.col < len(result.reduced_costs):
                    vsym.marginal[v.indices] = result.reduced_costs[v.col]

        for eq in problem.equations:
            esym = self.ctx.eqs[eq.symbol]
            if result.equation_levels and eq.row < len(result.equation_levels):
                esym.level[eq.indices] = result.equation_levels[eq.row]
            if result.duals and eq.row < len(result.duals):
                esym.marginal[eq.indices] = result.duals[eq.row]
            # Record equation bounds for reporting
            if eq.sense == EqSense.EQ:
                esym.lower[eq.indices] = eq.rhs
                esym.upper[eq.indices] = eq.rhs
            elif eq.sense == EqSense.LE:
                esym.lower[eq.indices] = -INF
                esym.upper[eq.indices] = eq.rhs
            elif eq.sense == EqSense.GE:
                esym.lower[eq.indices] = eq.rhs
                esym.upper[eq.indices] = INF

    # ------------------------------------------------------------------
    # Domain & Indexing helpers
    # ------------------------------------------------------------------

    def _get_symbol_domain(self, name: str) -> list[str]:
        if name in self.ctx.params:
            return self.ctx.params[name].domain
        if name in self.ctx.vars:
            return self.ctx.vars[name].domain
        if name in self.ctx.eqs:
            return self.ctx.eqs[name].domain
        if name in self.ctx.sets:
            return self.ctx.sets[name].domain
        return []

    def _infer_set_for_index(self, idx_name: str, declared_domain: list[str], pos: int) -> str:
        # 1. If idx_name itself is a declared set or alias, use it!
        resolved = self.ctx.resolve_set(idx_name)
        if resolved is not None:
            return resolved.name
        # 2. Fall back to declared domain at position pos
        if pos < len(declared_domain):
            d = declared_domain[pos]
            if d != "*":
                resolved_d = self.ctx.resolve_set(d)
                if resolved_d is not None:
                    return resolved_d.name
        raise EvaluationError(f"Cannot resolve index set for {idx_name!r}")

    def _iterate_bindings(
        self,
        bindings: list[tuple[str, str]],
        base_env: dict[str, tuple[str, str]],
    ) -> list[dict[str, tuple[str, str]]]:
        if not bindings:
            return [dict(base_env)]
        member_lists: list[list[str]] = []
        for idx_name, sname in bindings:
            ssym = self.ctx.resolve_set(sname)
            if ssym is None:
                raise EvaluationError(f"Unknown set {sname!r} for index {idx_name!r}")
            member_lists.append(ssym.members_1d())

        results: list[dict[str, tuple[str, str]]] = []
        for prod_tuple in itertools.product(*member_lists):
            new_env = dict(base_env)
            for (idx_name, sname), elem in zip(bindings, prod_tuple):
                new_env[idx_name] = (sname, elem)
            results.append(new_env)
        return results

    def _iterate_domain_spec(
        self,
        dom: ast.DomainSpec,
        base_env: dict[str, tuple[str, str]],
    ) -> list[dict[str, tuple[str, str]]]:
        # Special case: explicit multi-dim set relation e.g. sum(arc(i,j), ...)
        if dom.set_ref is not None:
            rel_set = self.ctx.resolve_set(dom.set_ref)
            if rel_set is None:
                raise EvaluationError(f"Unknown relation set {dom.set_ref!r}")
            out: list[dict[str, tuple[str, str]]] = []
            for tup in rel_set.elements:
                if len(tup) != len(dom.indices):
                    continue
                new_env = dict(base_env)
                conflict = False
                for idx_name, elem in zip(dom.indices, tup):
                    if idx_name in base_env and base_env[idx_name][1] != elem:
                        conflict = True
                        break
                    sname = self.ctx.resolve_set_name(idx_name) if self.ctx.resolve_set(idx_name) else dom.set_ref
                    new_env[idx_name] = (sname, elem)
                if conflict:
                    continue
                if dom.cond is not None and abs(self._eval_numeric(dom.cond, new_env)) <= 1e-12:
                    continue
                out.append(new_env)
            return out

        # Standard case: indices i or (i, j)
        bindings: list[tuple[str, str]] = []
        for idx_name in dom.indices:
            resolved = self.ctx.resolve_set(idx_name)
            if resolved is None:
                raise EvaluationError(f"Unknown set {idx_name!r} in domain")
            bindings.append((idx_name, resolved.name))

        candidates = self._iterate_bindings(bindings, base_env)
        if dom.cond is None:
            return candidates
        return [e for e in candidates if abs(self._eval_numeric(dom.cond, e)) > 1e-12]

    def _resolve_index_tuple(
        self,
        index_args: list[ast.IndexArg],
        env: dict[str, tuple[str, str]],
    ) -> Optional[tuple[str, ...]]:
        """Resolve IndexArg list into concrete element tuple, returning None if lead/lag goes out of bounds."""
        out: list[str] = []
        for arg in index_args:
            if arg.is_literal:
                assert isinstance(arg.expr, ast.StringLit)
                out.append(arg.expr.value.lower())
                continue

            if isinstance(arg.expr, ast.SymbolRef):
                iname = arg.expr.name
                if iname in env:
                    sname, elem = env[iname]
                    if arg.lag == 0:
                        out.append(elem)
                    else:
                        ssym = self.ctx.resolve_set(sname)
                        if ssym is None:
                            raise EvaluationError(f"Unknown set {sname!r} for lag/lead on {iname!r}")
                        members = ssym.members_1d()
                        pos = members.index(elem)
                        target_pos = pos + arg.lag
                        if arg.circular:
                            target_pos %= len(members)
                            out.append(members[target_pos])
                        else:
                            if target_pos < 0 or target_pos >= len(members):
                                return None
                            out.append(members[target_pos])
                else:
                    # Unbound identifier treated as literal element label (rare GAMS shorthand)
                    out.append(iname)
                continue

            raise EvaluationError(f"Unsupported index argument: {arg}")
        return tuple(out)

    # ------------------------------------------------------------------
    # Numeric expression evaluator (parameters, conditions, assignments)
    # ------------------------------------------------------------------

    def _eval_numeric(self, expr: ast.Expr, env: dict[str, tuple[str, str]]) -> float:
        if isinstance(expr, ast.NumberLit):
            return expr.value

        if isinstance(expr, ast.UnaryOp):
            v = self._eval_numeric(expr.operand, env)
            if expr.op == "+":
                return v
            if expr.op == "-":
                return -v
            if expr.op == "not":
                return 0.0 if abs(v) > 1e-12 else 1.0
            raise EvaluationError(f"Unknown unary op {expr.op!r}", expr.line)

        if isinstance(expr, ast.BinaryOp):
            a = self._eval_numeric(expr.left, env)
            b = self._eval_numeric(expr.right, env)
            return self._apply_numeric_binop(expr.op, a, b, expr.line)

        if isinstance(expr, ast.DollarCond):
            c = self._eval_numeric(expr.cond, env)
            if abs(c) > 1e-12:
                return self._eval_numeric(expr.expr, env)
            return 0.0

        if isinstance(expr, ast.AggregateExpr):
            envs = self._iterate_domain_spec(expr.domain, env)
            if expr.func == "sum":
                return sum(self._eval_numeric(expr.body, e) for e in envs)
            if expr.func == "prod":
                acc = 1.0
                for e in envs:
                    acc *= self._eval_numeric(expr.body, e)
                return acc
            if expr.func == "smin":
                vals = [self._eval_numeric(expr.body, e) for e in envs]
                return min(vals) if vals else INF
            if expr.func == "smax":
                vals = [self._eval_numeric(expr.body, e) for e in envs]
                return max(vals) if vals else -INF
            raise EvaluationError(f"Unknown aggregate {expr.func!r}", expr.line)

        if isinstance(expr, ast.FuncCall):
            return self._eval_numeric_func(expr, env)

        if isinstance(expr, ast.SymbolRef):
            return self._eval_numeric_symbol(expr, env)

        raise EvaluationError(f"Cannot evaluate {type(expr).__name__} numerically", expr.line)

    def _apply_numeric_binop(self, op: str, a: float, b: float, line: int) -> float:
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if abs(b) <= 1e-300:
                raise EvaluationError("Division by zero", line)
            return a / b
        if op == "**":
            return a ** b
        if op == "=":
            return 1.0 if abs(a - b) <= 1e-12 else 0.0
        if op == "<>":
            return 1.0 if abs(a - b) > 1e-12 else 0.0
        if op == "<":
            return 1.0 if a < b - 1e-12 else 0.0
        if op == "<=":
            return 1.0 if a <= b + 1e-12 else 0.0
        if op == ">":
            return 1.0 if a > b + 1e-12 else 0.0
        if op == ">=":
            return 1.0 if a >= b - 1e-12 else 0.0
        if op == "and":
            return 1.0 if (abs(a) > 1e-12 and abs(b) > 1e-12) else 0.0
        if op == "or":
            return 1.0 if (abs(a) > 1e-12 or abs(b) > 1e-12) else 0.0
        if op == "xor":
            return 1.0 if ((abs(a) > 1e-12) != (abs(b) > 1e-12)) else 0.0
        raise EvaluationError(f"Unknown operator {op!r}", line)

    def _eval_numeric_func(self, expr: ast.FuncCall, env: dict[str, tuple[str, str]]) -> float:
        fn = expr.name
        # Set-introspection functions
        if fn == "ord":
            if len(expr.args) != 1 or not isinstance(expr.args[0], ast.SymbolRef):
                raise EvaluationError("ord() expects a single set index identifier", expr.line)
            iname = expr.args[0].name
            if iname not in env:
                raise EvaluationError(f"ord({iname}): index is not currently controlled", expr.line)
            sname, elem = env[iname]
            ssym = self.ctx.resolve_set(sname)
            assert ssym is not None
            return float(ssym.members_1d().index(elem) + 1)

        if fn == "card":
            if len(expr.args) != 1 or not isinstance(expr.args[0], ast.SymbolRef):
                raise EvaluationError("card() expects a single set name", expr.line)
            ssym = self.ctx.resolve_set(expr.args[0].name)
            if ssym is None:
                raise EvaluationError(f"card(): unknown set {expr.args[0].name!r}", expr.line)
            return float(len(ssym.elements))

        if fn in ("sameas", "diag"):
            if len(expr.args) != 2:
                raise EvaluationError(f"{fn}() expects 2 arguments", expr.line)
            s1 = self._resolve_label_arg(expr.args[0], env)
            s2 = self._resolve_label_arg(expr.args[1], env)
            return 1.0 if s1 == s2 else 0.0

        if fn == "ifthen":
            if len(expr.args) != 3:
                raise EvaluationError("ifthen(cond, a, b) expects 3 arguments", expr.line)
            c = self._eval_numeric(expr.args[0], env)
            return self._eval_numeric(expr.args[1] if abs(c) > 1e-12 else expr.args[2], env)

        args = [self._eval_numeric(a, env) for a in expr.args]
        if fn == "exp":
            return math.exp(args[0])
        if fn == "log":
            return math.log(args[0])
        if fn == "log10":
            return math.log10(args[0])
        if fn == "log2":
            return math.log2(args[0])
        if fn == "sqrt":
            return math.sqrt(args[0])
        if fn == "abs":
            return abs(args[0])
        if fn == "sqr":
            return args[0] * args[0]
        if fn == "power":
            return args[0] ** args[1]
        if fn == "sin":
            return math.sin(args[0])
        if fn == "cos":
            return math.cos(args[0])
        if fn == "tan":
            return math.tan(args[0])
        if fn == "arcsin":
            return math.asin(args[0])
        if fn == "arccos":
            return math.acos(args[0])
        if fn == "arctan":
            return math.atan(args[0])
        if fn == "min":
            return min(args)
        if fn == "max":
            return max(args)
        if fn == "round":
            return round(args[0], int(args[1])) if len(args) > 1 else float(round(args[0]))
        if fn == "floor":
            return float(math.floor(args[0]))
        if fn == "ceil":
            return float(math.ceil(args[0]))
        if fn == "mod":
            return math.fmod(args[0], args[1])
        if fn == "sign":
            return 1.0 if args[0] > 0 else (-1.0 if args[0] < 0 else 0.0)
        raise EvaluationError(f"Unknown built-in function {fn!r}", expr.line)

    def _resolve_label_arg(self, arg: ast.Expr, env: dict[str, tuple[str, str]]) -> str:
        if isinstance(arg, ast.StringLit):
            return arg.value.lower()
        if isinstance(arg, ast.SymbolRef):
            if arg.name in env:
                return env[arg.name][1]
            return arg.name.lower()
        return str(self._eval_numeric(arg, env))

    def _eval_numeric_symbol(self, ref: ast.SymbolRef, env: dict[str, tuple[str, str]]) -> float:
        name = ref.name
        attr = ref.attr
        key = self._resolve_index_tuple(ref.indices, env)
        if key is None:
            return 0.0

        # Parameter / Scalar
        if name in self.ctx.params and attr is None:
            return self.ctx.params[name].get(key)

        # Set membership test (e.g. used in dollar condition `$(arc(i,j))`)
        if name in self.ctx.sets and attr is None:
            ssym = self.ctx.sets[name]
            return 1.0 if key in ssym.element_set else 0.0

        # Variable attribute (x.l, x.m, x.lo, x.up)
        if name in self.ctx.vars:
            vsym = self.ctx.vars[name]
            if attr == "l" or attr is None:
                return vsym.level.get(key, 0.0)
            if attr == "m":
                return vsym.marginal.get(key, 0.0)
            if attr == "lo":
                return vsym.effective_bounds(key)[0]
            if attr == "up":
                return vsym.effective_bounds(key)[1]
            raise EvaluationError(f"Unknown attribute '.{attr}' on variable {name!r}", ref.line)

        # Equation attribute (eq.l, eq.m)
        if name in self.ctx.eqs:
            esym = self.ctx.eqs[name]
            if attr == "l":
                return esym.level.get(key, 0.0)
            if attr == "m":
                return esym.marginal.get(key, 0.0)
            raise EvaluationError(f"Unknown attribute '.{attr}' on equation {name!r}", ref.line)

        # Model attribute (m.modelstat, m.solvestat, m.objval)
        if name in self.ctx.models and attr:
            return self._get_model_attr(self.ctx.models[name], attr, ref.line)

        raise EvaluationError(f"Undeclared symbol {name!r}", ref.line)

    def _get_model_attr(self, m: ModelSymbol, attr: str, line: int) -> float:
        res = m.last_result
        prob = m.last_problem
        if attr == "modelstat":
            return float(res.model_status.value) if res else 0.0
        if attr == "solvestat":
            return float(res.solve_status.value) if res else 0.0
        if attr == "objval":
            return float(res.objective_value) if (res and res.objective_value is not None) else 0.0
        if attr == "numvar":
            return float(prob.num_vars) if prob else 0.0
        if attr == "numequ":
            return float(prob.num_eqs) if prob else 0.0
        if attr == "numnz":
            return float(prob.num_nonzeros) if prob else 0.0
        raise EvaluationError(f"Unknown model attribute '.{attr}' on model {m.name!r}", line)

    # ------------------------------------------------------------------
    # Symbolic expression evaluator (equations -> AffineExpr / NLNode)
    # ------------------------------------------------------------------

    def _eval_symbolic(
        self,
        expr: ast.Expr,
        env: dict[str, tuple[str, str]],
        get_var: Callable[[str, tuple[str, ...]], int],
    ) -> SymExpr:
        if isinstance(expr, ast.NumberLit):
            return sym_const(expr.value)

        if isinstance(expr, ast.UnaryOp):
            val = self._eval_symbolic(expr.operand, env, get_var)
            if expr.op == "+":
                return val
            if expr.op == "-":
                return sym_neg(val)
            raise EvaluationError(f"Unsupported unary op {expr.op!r} in equation", expr.line)

        if isinstance(expr, ast.BinaryOp):
            left = self._eval_symbolic(expr.left, env, get_var)
            right = self._eval_symbolic(expr.right, env, get_var)
            if expr.op == "+":
                return sym_add(left, right)
            if expr.op == "-":
                return sym_sub(left, right)
            if expr.op == "*":
                return sym_mul(left, right)
            if expr.op == "/":
                return sym_div(left, right)
            if expr.op == "**":
                return sym_pow(left, right)
            raise EvaluationError(f"Unsupported binary op {expr.op!r} in equation", expr.line)

        if isinstance(expr, ast.DollarCond):
            c = self._eval_numeric(expr.cond, env)
            if abs(c) > 1e-12:
                return self._eval_symbolic(expr.expr, env, get_var)
            return sym_const(0.0)

        if isinstance(expr, ast.AggregateExpr):
            envs = self._iterate_domain_spec(expr.domain, env)
            if expr.func == "sum":
                acc: SymExpr = sym_const(0.0)
                for e in envs:
                    acc = sym_add(acc, self._eval_symbolic(expr.body, e, get_var))
                return acc
            if expr.func == "prod":
                acc = sym_const(1.0)
                for e in envs:
                    acc = sym_mul(acc, self._eval_symbolic(expr.body, e, get_var))
                return acc
            raise EvaluationError(f"Aggregate {expr.func!r} not supported inside equations", expr.line)

        if isinstance(expr, ast.FuncCall):
            fn = expr.name
            if fn in ("ord", "card", "sameas", "diag"):
                return sym_const(self._eval_numeric_func(expr, env))
            if fn == "ifthen":
                c = self._eval_numeric(expr.args[0], env)
                return self._eval_symbolic(expr.args[1] if abs(c) > 1e-12 else expr.args[2], env, get_var)
            if fn == "power":
                a = self._eval_symbolic(expr.args[0], env, get_var)
                b = self._eval_symbolic(expr.args[1], env, get_var)
                return sym_pow(a, b)
            if fn in ("exp", "log", "log10", "log2", "sqrt", "abs", "sqr", "sin", "cos", "tan", "arcsin", "arccos", "arctan"):
                a = self._eval_symbolic(expr.args[0], env, get_var)
                return sym_unary_func(fn, a)
            # Fall back to numeric evaluation if all args are constant
            return sym_const(self._eval_numeric_func(expr, env))

        if isinstance(expr, ast.SymbolRef):
            name = expr.name
            attr = expr.attr
            key = self._resolve_index_tuple(expr.indices, env)
            if key is None:
                return sym_const(0.0)

            # Decision variable (without attribute) -> symbolic variable!
            if name in self.ctx.vars and attr is None:
                col = get_var(name, key)
                return sym_var(col)

            # Otherwise parameter, set, or variable attribute (.l, .lo, .up) -> numeric constant
            return sym_const(self._eval_numeric_symbol(expr, env))

        raise EvaluationError(f"Unsupported expression {type(expr).__name__} in equation", expr.line)
