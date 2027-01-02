//! Compile declarations once and execute statements against the same store.
use crate::Options;
use crate::arithmetic::{self, Op, flag, truth};
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::fields::Fields;
use crate::index::Domain;
use crate::index::join::{Drivers, erases};
use crate::source::Source;
use crate::store::{Parameter, Set};
pub use crate::symbols::Env;
use crate::symbols::Table;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

mod control;
mod display;
mod exchange;
mod inverse;
pub(crate) mod options;
mod overrides;
mod put;
mod replacement;
mod system;
mod text;
use control::Transfer;
pub(crate) use system::{System, SystemNote};

pub(crate) const MAX_ASSIGNMENT_RECORDS: usize = 50_000_000;

/// Refuse an assignment before its records use up the memory.
pub(crate) fn check_records(count: usize, line: usize) -> Result<()> {
    if count >= MAX_ASSIGNMENT_RECORDS {
        return Err(Diagnostic::gap(
            line,
            format!("the assignment stores more than {MAX_ASSIGNMENT_RECORDS} records"),
        ));
    }
    Ok(())
}

pub struct Runtime<'a> {
    pub program: &'a Program,
    pub labels: std::borrow::Cow<'a, Labels>,
    pub source: &'a Source,
    pub options: &'a Options,
    /// Generate models, but solve none and write no files.
    pub(crate) check_only: bool,
    pub universe: std::cell::OnceCell<Set>,
    pub vars: Table<Fields>,
    pub eqs: Table<Fields>,
    pub models: crate::model::Models<'a>,
    pub(crate) symbolic_orders: crate::generate::Orders,
    pub(crate) model_cache: crate::generate::template::ModelCache,
    pub(crate) defs_version: u64,
    pub settings: BTreeMap<String, f64>,
    pub(crate) formats: BTreeMap<String, Vec<u32>>,
    pub solver_names: BTreeMap<String, String>,
    pub sets: Table<Set>,
    /// Names that have data or a value somewhere in the programs so far.
    pub(crate) given: std::collections::BTreeSet<String>,
    pub implicit: HashMap<String, Vec<usize>>,
    pub aliases: Table<String>,
    pub params: Table<Parameter>,
    pub displays: Vec<Value>,
    pub log: crate::log::Log,
    pub(crate) notices: std::collections::HashSet<String>,
    pub(crate) env: BTreeMap<String, Option<String>>,
    pub(crate) system: System,
    pub(crate) grid: std::cell::RefCell<crate::grid::Grid>,
    pub(crate) has_pending_grid: std::cell::Cell<bool>,
    pub(crate) loads: usize,
    pub(crate) errorlevel: std::cell::Cell<i32>,
    pub(crate) jobs: crate::host::Jobs,
    pub solves: Vec<Value>,
    /// How many have been in `solves`, also if the host has taken them.
    pub(crate) solved: usize,
    /// Lines of the solves whose records the host has taken.
    pub(crate) taken: std::collections::BTreeSet<u64>,
    pub(crate) solve_listings: String,
    /// Text of the last model, or why it has none.
    pub(crate) exported: Option<Result<String>>,
    /// Models whose results the current statement has read, also in the test around an abort.
    pub(crate) results_read: std::cell::RefCell<std::collections::BTreeSet<String>>,
    pub before: Option<Value>,
    pub initial_params: Value,
    /// Levels that stand for the variables of a condition of `ifthen`, when
    /// it is evaluated like the right side of an assignment.
    pub(crate) levels: std::cell::RefCell<Option<crate::generate::branches::Point>>,
    pub(crate) card_expansions: std::cell::RefCell<BTreeMap<String, usize>>,
    pub(crate) inferred_sets: std::cell::RefCell<BTreeMap<String, usize>>,
    /// Which expressions have been checked as a whole.
    pub(crate) checked: std::cell::RefCell<Vec<bool>>,
    pub(crate) put: crate::put::Books,
    pub(crate) told: crate::callback::Told,
    pub(crate) passes: usize,
    transfer: Option<Transfer>,
    pub(crate) journal: Option<crate::journal::Journal>,
}

impl<'a> Runtime<'a> {
    pub fn new(program: &'a Program, source: &'a Source, options: &'a Options) -> Self {
        Self {
            program,
            source,
            options,
            check_only: options.check_only,
            universe: std::cell::OnceCell::new(),
            labels: std::borrow::Cow::Borrowed(&program.labels),
            vars: Table::default(),
            eqs: Table::default(),
            models: Default::default(),
            symbolic_orders: Default::default(),
            model_cache: Default::default(),
            defs_version: 0,
            settings: BTreeMap::from([
                ("decimals".into(), 3.),
                ("optcr".into(), 1e-6),
                ("optca".into(), 1e-9),
                ("iterlim".into(), 100_000.),
                (
                    "reslim".into(),
                    f64::from(options.default_reslim.unwrap_or(60)),
                ),
            ]),
            formats: BTreeMap::new(),
            solver_names: BTreeMap::new(),
            sets: Table::default(),
            given: Default::default(),
            implicit: HashMap::new(),
            aliases: Table::default(),
            params: Table::default(),
            displays: Vec::new(),
            log: Default::default(),
            notices: Default::default(),
            env: source.env.clone(),
            system: Default::default(),
            errorlevel: Default::default(),
            jobs: Default::default(),
            grid: crate::grid::Grid::new(options).into(),
            has_pending_grid: std::cell::Cell::new(false),
            loads: 0,
            solves: Vec::new(),
            solved: 0,
            taken: std::collections::BTreeSet::new(),
            solve_listings: String::new(),
            exported: None,
            results_read: Default::default(),
            before: None,
            initial_params: Value::Null,
            levels: Default::default(),
            card_expansions: Default::default(),
            inferred_sets: Default::default(),
            checked: Default::default(),
            put: Default::default(),
            told: Default::default(),
            passes: 0,
            transfer: None,
            journal: None,
        }
    }

    pub fn snapshot(&self) -> Value {
        let p = self.program;
        // Avoid duplicating large stores as a JSON tree on bounded hosts.
        if let Some(limit) = self.options.display_limit {
            let count = self
                .params
                .iter()
                .map(|(_, p)| p.values.len())
                .chain(self.sets.iter().map(|(_, s)| s.elements.len()))
                .chain(
                    self.vars
                        .iter()
                        .chain(self.eqs.iter())
                        .flat_map(|(_, f)| f.values.iter().map(|v| v.len())),
                )
                .fold(0usize, usize::saturating_add);
            if count > limit.saturating_mul(20) {
                return json!({"title":self.source.title,"displays":self.displays,"log":self.log,"symbols_omitted":true});
            }
        }
        let packed = self.options.packed;
        // Move each table into the result. Serializing an already assembled
        // Value through json! would duplicate every record and label.
        let mut out = json!({"title":self.source.title,"labels":self.labels.visible(),"names":p.names,"aliases":self.aliases,"acronyms":p.acronyms,"displays":self.displays,"log":self.log});
        if packed {
            out["folded"] = match self.labels.visible() {
                std::borrow::Cow::Borrowed(_) => Value::Null, // the host can fold the labels
                std::borrow::Cow::Owned(_) => json!(self.labels.folded),
            };
        }
        if self.options.output == crate::Output::Detailed {
            out["options"] = json!(self.settings);
            out["formats"] = json!(self.formats);
            out["solvers"] = json!(self.solver_names);
            // The tables below are objects sorted by name.
            out["order"] = json!({"sets":self.sets.declared(),"aliases":self.aliases.declared(),
                "params":self.params.declared(),"vars":self.vars.declared(),
                "eqs":self.eqs.declared(),"models":self.models.list.declared()});
        }
        out["params"] = self
            .params
            .iter()
            .map(|(n, v)| (n.clone(), v.snapshot(&self.labels, packed)))
            .collect();
        out["sets"] = self
            .sets
            .iter()
            .map(|(n, v)| (n.clone(), v.snapshot(&self.labels, packed)))
            .collect();
        for (key, fields) in [("vars", &self.vars), ("eqs", &self.eqs)] {
            out[key] = fields
                .iter()
                .map(|(n, v)| (n.clone(), v.snapshot(&self.labels, packed)))
                .collect();
        }
        out["models"] = self
            .models
            .list
            .iter()
            .map(|(n, m)| (n.clone(), m.snapshot()))
            .collect();
        out
    }

    pub(crate) fn install_declarations(&mut self) -> Result<()> {
        // A directive can inspect declarations in an earlier input file.
        // Their diagnostics belong to the declaration, not the directive.
        self.install_checked_declarations(None)
            .map_err(|e| self.source.locate(e))
    }

    fn install_checked_declarations(
        &mut self,
        checks: Option<&crate::check::LabelChecks>,
    ) -> Result<()> {
        for (position, stmt) in self.program.statements.iter().enumerate() {
            if let Some(checks) = checks {
                checks.validate(position, self)?;
            }
            if let Statement::Files(_, specs) = stmt {
                for f in specs {
                    self.put.declare(f);
                }
            }
            if let Statement::Compile(_, id) = stmt {
                let batch = &self.source.batches[*id];
                for entry in &batch.entries {
                    if entry.replace && entry.symbol.kind == crate::gdx::Kind::Set {
                        let keep = batch
                            .protect_dependents
                            .then(|| batch.entries.iter().map(|e| e.name.as_str()).collect());
                        self.replace_domain(
                            &entry.name,
                            &entry.symbol,
                            keep,
                            batch.line.saturating_sub(1),
                        )?;
                    }
                    self.import_declaration(&entry.name, &entry.symbol, entry.replace, batch.clear)
                        .map_err(|why| Diagnostic::eval(batch.line, why))?;
                }
            }
            if let Statement::Define(e) = stmt {
                if checks.is_none() {
                    // A preprocessing prefix supplies dimensions for loads.
                    self.infer_equation(e)?;
                } else if !self.models.definitions.contains_key(&e.head.name) {
                    self.install_equation(e)?;
                }
            }
            if let Statement::Alias(line, groups) = stmt {
                for names in groups {
                    self.alias(*line, names)?;
                }
            }
            if let Statement::Declare(items) = stmt {
                for item in items {
                    self.declare(item)?;
                }
            }
        }
        Ok(())
    }

    pub fn run(&mut self) -> Result<()> {
        for name in self.options.cli_options.iter().flatten() {
            if !crate::source::call::was_read(&self.source.values_read, name) {
                return Err(Diagnostic::new(
                    "CallOptionError",
                    0,
                    0,
                    format!(
                        "Unsupported --gams-arg '{name}'. This run did not read %gams.{name}%. Check the spelling or omit this option for this scenario."
                    ),
                ));
            }
        }
        // $abort.noError ends compilation after parsing. Names and
        // labels are visible, but no declarations or writes take effect.
        if self.source.aborted_no_error {
            self.log.lines.clone_from(&self.source.log);
            return Ok(());
        }
        self.log.lines.extend(
            self.source
                .log
                .iter()
                .flat_map(|msg| msg.lines())
                .filter(|line| line.starts_with("gdxxrw: warning:"))
                .map(str::to_owned),
        );
        let overrides = self
            .options
            .param_overrides
            .as_ref()
            .map(|v| {
                v.as_object()
                    .ok_or_else(|| Diagnostic::eval(1, "Parameter overrides must be an object"))
            })
            .transpose()?;
        let checks = crate::check::check(
            self.program,
            self.source,
            overrides
                .into_iter()
                .flat_map(|m| m.keys())
                .map(|n| n.to_ascii_lowercase()),
        )?;
        self.given = checks.given();
        if let Some(context) = &self.options.context {
            self.resume(context)?;
            self.call_options(true)?;
        }
        // First definitions take effect at compile time. Replacements
        // and model lists must wait for their own position in the run.
        self.install_checked_declarations(Some(&checks))?;
        if let Some(values) = overrides {
            self.apply_overrides(values)?;
        }
        if self.options.output == crate::Output::Detailed {
            self.initial_params = self
                .params
                .iter()
                .filter(|(k, v)| v.data || overrides.is_some_and(|o| o.contains_key(*k)))
                .map(|(k, v)| (k.clone(), v.snapshot(&self.labels, self.options.packed)))
                .collect();
        }
        self.check_program()?;
        let execution = self.execute_statements();
        // Keep output explaining a runtime error, without replacing the
        // original error if a deferred write itself fails. An engine gap
        // is not a completed run of the program.
        if matches!(&execution, Err(e) if e.kind == "Unsupported") {
            return execution;
        }
        execution.and(self.close_outputs())?;
        self.finish_system()
    }

    fn execute_statements(&mut self) -> Result<()> {
        let mut env = Env::new();
        for stmt in &self.program.statements {
            match stmt {
                Statement::Declare(items) => {
                    self.symbolic_orders.invalidate();
                    self.model_cache.invalidate();
                    self.defs_version = self.defs_version.wrapping_add(1);
                    for item in items {
                        if item.kind == SymbolKind::Eq && !self.models.order.contains(&item.name) {
                            self.models.order.push(item.name.clone());
                        }
                    }
                }
                Statement::Models(items) => {
                    self.model_cache.invalidate();
                    self.defs_version = self.defs_version.wrapping_add(1);
                    // A caller sees the models after an error: all of them or none.
                    let before = self.models.list.clone();
                    for item in items {
                        if let Err(error) = self.declare_model(item) {
                            self.models.list = before;
                            return Err(error);
                        }
                    }
                }
                Statement::Define(e) => {
                    if let Some(&old) = self.models.definitions.get(&e.head.name)
                        && !std::ptr::eq(old, e)
                    {
                        self.model_cache.invalidate();
                        self.defs_version = self.defs_version.wrapping_add(1);
                        self.install_equation(e)?;
                    }
                }
                _ => self.execute(stmt, &mut env)?,
            }
            match self.transfer {
                Some(Transfer::Stop) => break,
                Some(Transfer::Jump(_, line)) => {
                    return Err(Diagnostic::eval(
                        line,
                        "break or continue outside a loop, or break out of more loops than there are",
                    ));
                }
                None => {}
            }
        }
        self.flush_grid()?;
        self.finish_grid()
    }

    pub(crate) fn notice(&mut self, message: String) {
        if self.notices.insert(message.clone()) {
            self.log.keep(message, true);
        }
    }

    fn execute(&mut self, stmt: &Statement, env: &mut Env) -> Result<()> {
        self.flush_grid()?;
        self.finish_set_reads(stmt.line())?;
        self.flush_expansions(stmt.line())?;
        if !matches!(stmt, Statement::Control(_, Control::Abort { conditions, .. }) if conditions.is_empty())
        {
            self.results_read.get_mut().clear();
        }
        match stmt {
            Statement::Files(_, _) | Statement::Acronyms(_, _) | Statement::Functions(_) => {}
            Statement::Command {
                line,
                command,
                check,
                wait,
            } => {
                if let Some(call) = inverse::Invert::program(command).filter(|_| *wait) {
                    self.invert(&call, *line)?;
                    self.errorlevel.set(0);
                } else {
                    self.execute_command(*line, "execute", command, *check, *wait)?
                }
            }
            Statement::Tool {
                line,
                command,
                check,
            } => {
                if let Some(call) = inverse::Invert::tool(command) {
                    let call = call.map_err(|why| {
                        Diagnostic::eval(*line, format!("executeTool invert: {why}"))
                    })?;
                    self.invert(&call, *line)?;
                    self.errorlevel.set(0);
                } else {
                    self.tool(*line, command, *check)?
                }
            }
            Statement::Embedded(line) => self.embedded(*line)?,
            Statement::Put(p) => self.put_statement(p, env)?,
            Statement::Exchange(e) => {
                if self.test(e.condition, env)? {
                    if e.action == "loadhandle" {
                        self.load_handle(e)?;
                    } else {
                        self.exchange(e)?;
                    }
                }
            }
            Statement::Control(line, c) => self.control(*line, c, env)?,
            Statement::Compile(_, _)
            | Statement::Declare(_)
            | Statement::Alias(_, _)
            | Statement::Models(_)
            | Statement::Define(_) => {}
            Statement::Options(line, items) => self.settings(*line, items)?,
            Statement::Solve(s) => self.solve(s)?,
            Statement::Assign {
                target,
                condition,
                value,
            } => self.assign(target, *condition, *value, env)?,
            Statement::Display {
                line,
                condition,
                items,
            } => {
                if self.test(*condition, env)? {
                    self.display_items(*line, items, env)?;
                }
            }
        }
        self.results_read.get_mut().clear();
        self.flush_grid()?;
        self.finish_set_reads(stmt.line())?;
        self.flush_expansions(stmt.line())
    }
    fn assign(
        &mut self,
        target: &Reference,
        cond: Option<Id>,
        value: Id,
        env: &mut Env,
    ) -> Result<()> {
        let name = &target.name;
        let line = target.line;
        if matches!(name.as_str(), "execerror" | "execseed")
            && target.args.is_empty()
            && !self.params.contains_key(name)
        {
            if self.test(cond, env)? {
                self.system.set(name, self.number(value, env)?, line)?;
            }
            return Ok(());
        }
        if self.put.is_file(name) && !target.attr.is_empty() {
            if self.test(cond, env)? {
                self.put
                    .set(name, &target.attr, self.number(value, env)?, line)?;
            }
            return Ok(());
        }
        if self.models.list.contains_key(name) {
            if self.test(cond, env)? {
                let v = self.number(value, env)?;
                self.flush_grid()?;
                self.set_model_attr(target, v)?;
            }
            return Ok(());
        }
        self.infer_ref(target)?;
        if self.field(name).is_some() {
            return self.assign_field(target, cond, value, env);
        }
        let is_set = self.set(name).is_some();
        if !is_set && !self.params.contains_key(name) {
            return Err(Diagnostic::eval(
                line,
                format!("Cannot assign to undeclared symbol {}", quoted(name)),
            ));
        }
        if !target.attr.is_empty() {
            let kind = if is_set { "Set" } else { "Parameter" };
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{kind} '{name}' does not support attribute '.{}'",
                    target.attr
                ),
            ));
        }
        if self
            .sets
            .get(self.root(name))
            .is_some_and(|s| s.domain.is_empty() && s.elements.is_empty())
        {
            let dim = self.arity(&target.args);
            if dim > 20 {
                return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
            }
            if dim > 1 {
                let root = self.root(name).to_owned();
                self.size_for_keys(&root, Some(dim), line)?;
                if let Some(s) = self.sets.get_mut(&root) {
                    s.infer_dimension(dim);
                }
            }
        }
        self.check_assignment(target, cond, value, env)?;
        let mut plan = Domain::build(self, &target.args, env, false, target.line)?;
        let mut guard = if is_set {
            cond.and_then(|id| plan.prepare_guard(self, target, id, env))
        } else {
            None
        };
        if guard.is_none() {
            plan.filters.extend(cond);
        }
        plan.unordered = !is_set;
        let erase = erases(self, value);
        // The assignment to a singleton set removes its element in any case.
        let single = is_set && self.set(name).is_some_and(|s| s.singleton);
        let drivers = if target.args.is_empty() || single || guard.is_some() {
            Drivers::None
        } else if erase {
            Drivers::Erase(target)
        } else if is_set {
            Drivers::Members(value, target)
        } else {
            Drivers::Value(value, target)
        };
        let one_to_one = plan.one_to_one(self, &target.args);
        let present = |key: &Key| match self.params.get(name) {
            Some(p) => p.contains_key(key),
            None => self.set(name).is_some_and(|s| s.contains(key)),
        };
        let mut walk = crate::index::Walk::default();
        let mut staged = Vec::new();
        let mut reduction = None;
        let validate = if is_set {
            None
        } else {
            let p = self.parameter(target)?;
            Some(self.key_check(name, &p.domain, line, !p.inferred))
        };
        let relation = (!is_set && !plan.axes.is_empty())
            .then(|| self.tuple_factor(value))
            .flatten();
        let mut rhs = crate::index::AssignmentValue::prepare(self, &plan, value);
        plan.walk_assignment(self, env, drivers, &mut walk, &mut |scope| {
            let Some(key) = self.key(&target.args, scope)? else {
                return Ok(());
            };
            if let Some(guard) = &mut guard
                && !guard.accepts(&key)?
            {
                return Ok(());
            }
            if let Some(check) = &validate {
                check(&key)?;
            } else {
                self.set_key(target, &key)?;
            }
            let x = if let Some(filter) = relation
                && !self.domain_guard(filter, scope)?
            {
                0.
            } else {
                let sum =
                    reduction.get_or_insert_with(|| plan.prepare_sum(self, target, value, scope));
                match sum {
                    Some(sum) => sum.evaluate(&key)?,
                    None => rhs.evaluate(self, scope)?,
                }
            };
            // Nothing to store for a zero without a record.
            if one_to_one && !truth(x) && !present(&key) {
                return Ok(());
            }
            check_records(staged.len(), line)?;
            staged.push((key, x));
            Ok(())
        })?;
        // A tuple that the value's factors left out becomes zero or false.
        let mut gone = Vec::new();
        let stored = match self.params.get(name) {
            Some(p) => p.values.len(),
            None => self.set(name).map_or(0, |s| s.elements.len()),
        };
        if walk.driven() && !erase && stored > 0 {
            let mut known: Vec<&Key> = staged.iter().map(|(key, _)| key).collect();
            if !known.is_sorted() {
                known.sort_unstable();
            }
            if let Some(mut old) = plan.join(self, env, Drivers::Records(target), false) {
                old.walk(self, env, &mut |scope| {
                    if let Some(key) = self.key(&target.args, scope)?
                        && known.binary_search(&&key).is_err()
                    {
                        gone.push(key);
                    }
                    Ok(())
                })?;
            }
        }
        drop(validate);
        if is_set {
            let root = self.root(name).to_owned();
            if self.sets.get(&root).is_some_and(|s| s.singleton) {
                let members = staged
                    .into_iter()
                    .filter(|(_, x)| truth(*x))
                    .map(|(key, _)| (key, String::new()))
                    .collect();
                return self.replace_members(&root, members, None, line);
            }
            let set = self
                .sets
                .get_mut(&root)
                .ok_or_else(|| Diagnostic::gap(line, "assignment to universe"))?;
            for key in gone {
                set.put(key, false);
            }
            for (key, x) in staged {
                set.put(key, truth(x));
            }
            if set.elements.is_empty() {
                self.size_for_keys(&root, None, line)?;
            }
        } else if let Some(p) = self.params.get_mut(name) {
            for key in gone {
                p.set(key, 0.);
            }
            for (key, x) in staged {
                p.set(key, x);
            }
            p.given = true;
        }
        Ok(())
    }

    fn parameter(&self, r: &Reference) -> Result<&Parameter> {
        let name = &r.name;
        // Only sets, variables, equations, models and files have attributes.
        let Some(p) = self.params.get(name).filter(|_| r.attr.is_empty()) else {
            return Err(Diagnostic::eval(
                r.line,
                format!("Undeclared symbol {}", quoted(name)),
            ));
        };
        Ok(p)
    }

    fn read(&self, r: &Reference, env: &Env) -> Result<f64> {
        if r.attr.is_empty()
            && r.args.is_empty()
            && let Some(i) = self
                .program
                .acronyms
                .iter()
                .position(|name| name == &r.name)
        {
            return Ok((i + 1) as f64 * 1e301);
        }
        if self.put.is_file(&r.name) && !r.attr.is_empty() {
            return self.put.get(&r.name, r.line)?.get(&r.attr, r.line);
        }
        if self.models.list.contains_key(&r.name) {
            return self.model_value(r);
        }
        if let Some(f) = self.field(&r.name) {
            return self.field_value(r, f, env);
        }
        if self.set(&r.name).is_some() {
            return self.set_value(r, env);
        }
        let p = self.parameter(r)?;
        let Some(k) = self.key(&r.args, env)? else {
            return Ok(0.0);
        };
        self.validate_key(&r.name, &p.domain, &k, r.line, !p.inferred)?;
        Ok(p.get(&k))
    }
    fn test(&self, id: Option<Id>, env: &Env) -> Result<bool> {
        id.map_or(Ok(true), |x| self.holds(x, env))
    }
    pub fn eval(&self, id: Id, env: &Env) -> Result<f64> {
        let node = &self.program.exprs[id];
        let line = node.line;
        match &node.expr {
            Expr::Number(x) => Ok(*x),
            Expr::Neg(x) => Ok(arithmetic::neg(self.eval(*x, env)?)),
            Expr::Not(x) => crate::arithmetic::not(self.eval(*x, env)?, node.line),
            Expr::Binary(Op::When, x, cond) => match self.eval(*cond, env) {
                Ok(guard) if truth(guard) => self.eval(*x, env),
                Ok(_) => Ok(0.),
                Err(why) => self.behind(*x, why, env),
            },
            Expr::Binary(op, a, b) => self.operator(*op, self.eval(*a, env), *b, env, line),
            Expr::Chain(chain) => chain
                .links
                .iter()
                .fold(self.eval(chain.first, env), |a, link| {
                    self.operator(link.op, a, link.right, env, link.line)
                }),
            Expr::Call(name, args) => self
                .function(name, args, env, line)
                .map_err(|why| self.skips(id, why)),
            Expr::Ref(r) => self.read(r, env),
            Expr::Text(s) => Err(Diagnostic::eval(
                line,
                format!("Text {} cannot be used as a number", quoted(s)),
            )),
            Expr::Tuple(_) => Err(Diagnostic::gap(line, "non-numeric expression")),
        }
    }
    fn operator(&self, op: Op, a: Result<f64>, right: Id, env: &Env, line: usize) -> Result<f64> {
        if a.as_ref().is_err_and(|why| !why.undecided) {
            return a;
        }
        arithmetic::join(op, a, self.eval(right, env), line)
    }
    /// A value behind a condition that could not be evaluated. If the
    /// condition is undecided and the value 0, the result is 0 either way.
    pub(crate) fn behind(&self, value: Id, why: Diagnostic, env: &Env) -> Result<f64> {
        let why = self.skips(value, why);
        if why.undecided && self.eval(value, env).is_ok_and(|x| !truth(x)) {
            return Ok(0.);
        }
        Err(why)
    }
    /// The number of random draws so far.
    pub(crate) fn draws(&self) -> u64 {
        self.system.random.borrow().draws
    }
    /// An undecided part ends the evaluation of this expression. If that
    /// leaves out a random draw, the error stays, whatever is around it:
    /// the draws after it would not be those of the program.
    pub(crate) fn skips(&self, id: Id, mut why: Diagnostic) -> Diagnostic {
        let mut todo = vec![id];
        while why.undecided
            && let Some(id) = todo.pop()
        {
            match &self.program.exprs[id].expr {
                Expr::Number(_) | Expr::Text(_) => {}
                Expr::Neg(a) | Expr::Not(a) => todo.push(*a),
                Expr::Binary(_, a, b) => todo.extend([*a, *b]),
                Expr::Chain(chain) => todo.extend(chain.operands()),
                Expr::Ref(Reference { args, .. }) | Expr::Tuple(args) => todo.extend(args),
                Expr::Call(name, args) => {
                    why.undecided = !crate::random::distribution(name);
                    todo.extend(args);
                }
            }
        }
        why
    }
    fn function(&self, name: &str, args: &[Id], env: &Env, line: usize) -> Result<f64> {
        if crate::grid::function(name) {
            return self.grid_call(name, args, line, env);
        }
        match (name, args) {
            ("$undf", _) => return Err(Diagnostic::eval(line, "UNDF needs $onUndf")),
            ("bool_not", [a]) => return crate::arithmetic::not(self.eval(*a, env)?, line),
            (s, [a, b])
                if (s.starts_with("bool_") || s.starts_with("rel_"))
                    && let Some((op, _)) =
                        s.split_once('_').and_then(|(_, name)| Op::parse(name)) =>
            {
                return self.operator(op, self.eval(*a, env), *b, env, line);
            }
            ("ifthen", [c, t, f]) => {
                return self.eval(if truth(self.eval(*c, env)?) { *t } else { *f }, env);
            }
            ("timecomp" | "timestart" | "timeclose", []) => {
                return Ok(0.0);
            }
            ("jobhandle", []) => return Ok(f64::from(self.jobs.last())),
            ("errorlevel", []) => return Ok(f64::from(self.errorlevel.get())),
            ("execseed", []) => return Ok(self.system.seed as f64),
            ("execerror", []) => return Ok(self.system.errors()),
            ("timeelapsed" | "timeexec" | "heapsize" | "jnow" | "jstart", []) => {
                return self.system_read(name, line);
            }
            ("heapfree" | "heaplimit", []) => {
                return arithmetic::check_arguments(name, 0, line).map(|()| 0.);
            }
            ("gamsrelease", []) => return Ok(55.2),
            ("gamsversion", []) => return Ok(552.0),
            ("sum" | "prod" | "smin" | "smax", [d, body]) => {
                return self.aggregate(name, *d, *body, env, line);
            }
            ("ord" | "card", _) => return self.order_or_card(name, args, env, line),
            ("sameas" | "diag", [a, b]) => {
                // sameas compares labels, including their trailing-blank
                // rule. diag retains raw blanks on literal operands.
                let text = |id| match &self.program.exprs[id].expr {
                    Expr::Text(s) if name == "diag" => Ok(s.to_ascii_lowercase()),
                    _ => self.label_text(id, env),
                };
                return Ok(flag(text(*a)? == text(*b)?));
            }
            ("sum" | "prod" | "smin" | "smax" | "sameas" | "diag", _) => {
                return Err(Diagnostic::gap(line, format!("{name}()")));
            }
            _ => {}
        }
        let values = args
            .iter()
            .map(|&id| self.eval(id, env))
            .collect::<Result<Vec<_>>>()?;
        if crate::random::distribution(name) {
            return self.system.random.borrow_mut().draw(name, &values, line);
        }
        arithmetic::call(name, &values, line)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }
    #[test]
    fn through_display() {
        let v = sample("Scalar X price /3/,b; b=-2**2+X; display 'result',b; b=0;");
        assert_eq!(v["state"]["params"]["b"]["records"], json!([]));
        assert_eq!(v["state"]["displays"][1]["data"], -1.0);
        assert_eq!(v["state"]["names"]["x"], "X");
    }
    #[test]
    fn a_detailed_reply_gives_the_order_of_declaration() {
        let source = "set z/1/; alias(z,y); scalar q/1/, b; set a/2/; parameter p(z); b=q; p(z)=b;
            variables v,o; equations f,e; e..o=e=1; f..v=e=o; model n/e/, m/all/;";
        let run = |output| {
            run(&Job {
                source: source.into(),
                options: crate::Options {
                    output,
                    ..Default::default()
                },
            })
        };
        let out = run(crate::Output::Detailed);
        let expected = json!({"sets":["z","a"],"aliases":["y"],"params":["q","b","p"],
            "vars":["v","o"],"eqs":["f","e"],"models":["n","m"]});
        assert_eq!(out["state"]["order"], expected, "{out}");
        assert!(run(crate::Output::Full)["state"].get("order").is_none());
    }
    #[test]
    fn sameas_ignores_only_trailing_blanks_and_diag_retains_raw_text() {
        let out = sample(
            "scalar same, different;
             same=sameas('A  ','a  ')+diag('A','a')+sameas('New ','NEW ')+sameas('a','A ');
             different=diag('A ','a')+sameas(' a','A ')+diag('New ','new  ');",
        );
        let p = &out["state"]["params"];
        assert_eq!(p["same"]["records"], json!([[[], 4.]]), "{out}");
        assert_eq!(p["different"]["records"], json!([]), "{out}");
        assert_eq!(out["state"]["labels"], json!([]), "{out}");
    }

    #[test]
    fn padded_sameas_guards_match_an_alias_label() {
        let out = sample(
            "set i /n1*n20/; alias(i,j);
             parameter known(i) /n2 7/, matched(i), padded(i); scalar copies;
             matched(j)$sameas('N2',j)=known('N2   ');
             padded(j)$diag(j,'n2 ')=1/0;
             copies=sum(i$sameas(i,'N2 '),1)+sum(j$diag('N2',j),1);",
        );
        let p = &out["state"]["params"];
        assert_eq!(p["matched"]["records"], json!([[["n2"], 7.]]), "{out}");
        assert_eq!(p["padded"]["records"], json!([]), "{out}");
        assert_eq!(p["copies"]["records"], json!([[[], 2.]]), "{out}");
    }

    #[test]
    fn misused_symbols_report_the_error_and_not_a_gap() {
        for (statement, message) in [
            ("s = nope.val;", "Undeclared symbol 'nope'"),
            ("s = s.val;", "Undeclared symbol 's'"),
            ("s = p.l('a');", "Undeclared symbol 'p'"),
            ("s = 'a';", "Text 'a' cannot be used as a number"),
            ("s = i.te;", "Set 'i' has no numeric attribute '.te'"),
            ("p(i) = i.tl;", "Set 'i' has no numeric attribute '.tl'"),
            (
                "m.modelstat('a') = 1;",
                "Model attribute m.modelstat cannot be indexed",
            ),
            (
                "for(i = 1 to 2, p(i) = 1);",
                "for-loop control variable 'i' must be a scalar parameter",
            ),
            (
                "for(m = 1 to 2, p(i) = 1);",
                "'m' is already declared as model, so it cannot be declared as parameter",
            ),
        ] {
            let out = run(&Job {
                source: format!(
                    "set i/a/; parameter p(i); scalar s; variable y;\n\
                     equation e; e..y=e=1; model m/e/;\n{statement}"
                ),
                ..Job::default()
            });
            assert_eq!(out["error"]["message"], message, "{statement}: {out}");
            assert_eq!(out["error"]["line"], 3, "{statement}: {out}");
        }
    }

    #[test]
    fn lazy_dollar_and_ifthen() {
        let v = sample("scalar a; a=ifthen(0,1/0,3)+(1/0)$0; display a;");
        assert_eq!(v["state"]["displays"][0]["data"], 3.0);
        let v = sample("scalar a /2/; display a;\na=1/eps;");
        assert_eq!(v["error"]["line"], 2);
        assert_eq!(v["displays"][0]["data"], 2.0);
    }
}
