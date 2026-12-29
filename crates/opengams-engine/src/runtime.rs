//! Compile declarations once and execute statements against the same store.
use crate::Options;
use crate::arithmetic::{self, Op, flag, number, truth};
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::fields::Fields;
use crate::index::Domain;
use crate::source::Source;
use crate::store::{Parameter, Set, records};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

mod control;
mod exchange;
pub(crate) mod options;
mod overrides;
mod put;
mod replacement;
mod system;
use control::Transfer;
pub(crate) use system::System;

pub(crate) const MAX_ASSIGNMENT_RECORDS: usize = 5_000_000;

/// A relation filter R(i,j) also binds R to the pair (i,j). A nested
/// reduction may control R afresh. A loop-body assignment inherits it.
#[derive(Clone, Default)]
pub struct Env {
    values: HashMap<String, Key>,
    implied: Vec<String>,
}
impl Env {
    pub fn new() -> Self {
        Self::default()
    }
    pub fn controls(&self, name: &str) -> bool {
        self.values.contains_key(name) && !self.implied.iter().any(|a| a == name)
    }
    pub fn bind(&mut self, name: &str, key: Key, implied: bool) {
        if implied {
            if !self.implied.iter().any(|a| a == name) {
                self.implied.push(name.into());
            }
        } else {
            self.implied.retain(|a| a != name);
        }
        if let Some(slot) = self.values.get_mut(name) {
            *slot = key;
        } else {
            self.values.insert(name.into(), key);
        }
    }
    pub fn get(&self, name: &str) -> Option<&Key> {
        self.values.get(name)
    }
    pub fn get_mut(&mut self, name: &str) -> Option<&mut Key> {
        self.values.get_mut(name)
    }
    pub fn contains_key(&self, name: &str) -> bool {
        self.values.contains_key(name)
    }
}

pub struct Runtime<'a> {
    pub program: &'a Program,
    pub labels: std::borrow::Cow<'a, Labels>,
    pub source: &'a Source,
    pub options: &'a Options,
    pub universe: std::cell::OnceCell<Set>,
    pub vars: BTreeMap<String, Fields>,
    pub eqs: BTreeMap<String, Fields>,
    pub models: crate::model::Models<'a>,
    pub settings: BTreeMap<String, f64>,
    formats: BTreeMap<String, Vec<u32>>,
    pub solver_names: BTreeMap<String, String>,
    pub sets: BTreeMap<String, Set>,
    pub implicit: HashMap<String, Vec<usize>>,
    pub aliases: BTreeMap<String, String>,
    pub params: BTreeMap<String, Parameter>,
    pub displays: Vec<Value>,
    pub log: Vec<String>,
    notices: std::collections::HashSet<String>,
    pub(crate) env: BTreeMap<String, Option<String>>,
    pub(crate) system: System,
    pub(crate) errorlevel: i32,
    pub solves: Vec<Value>,
    pub before: Option<Value>,
    pub(crate) card_expansions: std::cell::RefCell<BTreeMap<String, usize>>,
    pub(crate) put: crate::put::Books,
    passes: usize,
    transfer: Option<Transfer>,
}

impl<'a> Runtime<'a> {
    pub fn new(program: &'a Program, source: &'a Source, options: &'a Options) -> Self {
        Self {
            program,
            source,
            options,
            universe: std::cell::OnceCell::new(),
            labels: std::borrow::Cow::Borrowed(&program.labels),
            vars: BTreeMap::new(),
            eqs: BTreeMap::new(),
            models: Default::default(),
            settings: BTreeMap::from([
                ("decimals".into(), 3.),
                ("optcr".into(), 1e-6),
                ("optca".into(), 1e-9),
                ("iterlim".into(), 100_000.),
                ("reslim".into(), 60.),
            ]),
            formats: BTreeMap::new(),
            solver_names: BTreeMap::new(),
            sets: BTreeMap::new(),
            implicit: HashMap::new(),
            aliases: BTreeMap::new(),
            params: BTreeMap::new(),
            displays: Vec::new(),
            log: Vec::new(),
            notices: Default::default(),
            env: source.env.clone(),
            system: Default::default(),
            errorlevel: 0,
            solves: Vec::new(),
            before: None,
            card_expansions: Default::default(),
            put: Default::default(),
            passes: 0,
            transfer: None,
        }
    }

    pub fn snapshot(&self) -> Value {
        let p = self.program;
        // Move each table into the result. Serializing an already assembled
        // Value through json! would duplicate every record and label.
        let mut out = json!({"title":self.source.title,"labels":self.labels.visible(),"names":p.names,"aliases":self.aliases,"acronyms":p.acronyms,"displays":self.displays,"log":self.log});
        out["params"] = self
            .params
            .iter()
            .map(|(n, v)| (n.clone(), v.snapshot(&self.labels)))
            .collect();
        out["sets"] = self
            .sets
            .iter()
            .map(|(n, v)| (n.clone(), v.snapshot(&self.labels)))
            .collect();
        for (key, fields) in [("vars", &self.vars), ("eqs", &self.eqs)] {
            out[key] = fields
                .iter()
                .map(|(n, v)| (n.clone(), v.snapshot(&self.labels)))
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
        self.install_checked_declarations(None)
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
                    self.import_declaration(&entry.name, &entry.symbol, entry.replace, batch.clear);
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
        // $abort.noError ends compilation after parsing. Names and
        // labels are visible, but no declarations or writes take effect.
        if self.source.aborted_no_error {
            self.log.clone_from(&self.source.log);
            return Ok(());
        }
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
        // First definitions take effect at compile time. Replacements
        // and model lists must wait for their own position in the run.
        self.install_checked_declarations(Some(&checks))?;
        if let Some(values) = overrides {
            self.apply_overrides(values)?;
        }
        let mut env = Env::new();
        for stmt in &self.program.statements {
            match stmt {
                Statement::Declare(items) => {
                    for item in items {
                        if item.kind == SymbolKind::Eq && !self.models.order.contains(&item.name) {
                            self.models.order.push(item.name.clone());
                        }
                    }
                }
                Statement::Models(items) => {
                    for item in items {
                        self.declare_model(item)?;
                    }
                }
                Statement::Define(e) => {
                    if let Some(&old) = self.models.definitions.get(&e.head.name)
                        && !std::ptr::eq(old, e)
                    {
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
        self.close_outputs()?;
        self.finish_system()
    }

    pub(crate) fn notice(&mut self, message: String) {
        if self.notices.insert(message.clone()) {
            self.log.push(message);
        }
    }

    fn execute(&mut self, stmt: &Statement, env: &mut Env) -> Result<()> {
        self.flush_expansions(stmt.line())?;
        match stmt {
            Statement::Files(_, _) | Statement::Acronyms(_, _) => {}
            Statement::Command {
                line,
                command,
                check,
                wait,
            } => self.execute_command(*line, "execute", command, *check, *wait)?,
            Statement::Embedded(line) => self.embedded(*line)?,
            Statement::Put(p) => self.put_statement(p, env)?,
            Statement::Exchange(e) => {
                if self.test(e.condition, env)? {
                    self.exchange(e)?;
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
                    for (n, &id) in items.iter().enumerate() {
                        if let Expr::Ref(r) = &self.program.exprs[id].expr
                            && r.args.is_empty()
                        {
                            self.expand_fields(&r.name, *line)?;
                        }
                        self.displays.push(self.display(*line, id, env, n > 0)?);
                    }
                }
            }
        }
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
                self.system.set(name, self.eval(value, env)?, line)?;
            }
            return Ok(());
        }
        if self.put.is_file(name) && !target.attr.is_empty() {
            if self.test(cond, env)? {
                self.put
                    .set(name, &target.attr, self.eval(value, env)?, line)?;
            }
            return Ok(());
        }
        if self.models.list.contains_key(name) {
            if self.test(cond, env)? {
                self.set_model_attr(target, self.eval(value, env)?)?;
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
        let mut plan = Domain::build(self, &target.args, env, false)?;
        let mut guard = if is_set {
            cond.and_then(|id| plan.prepare_guard(self, target, id, env))
        } else {
            None
        };
        if guard.is_none() {
            plan.filters.extend(cond);
        }
        let replacement = plan.replacement(self, target, value, env);
        if let Some(update) = &replacement {
            plan.filters.push(update.filter);
        }
        let mut staged = Vec::new();
        let mut reduction = None;
        plan.walk(self, env, &mut |scope| {
            let Some(key) = self.key(&target.args, scope)? else {
                return Ok(());
            };
            if let Some(guard) = &mut guard
                && !guard.accepts(&key)?
            {
                return Ok(());
            }
            if is_set {
                self.set_key(target, &key)?;
            } else {
                let p = self.parameter(target)?;
                self.validate_key(name, &p.domain, &key, line, !p.inferred)?;
            }
            if staged.len() >= MAX_ASSIGNMENT_RECORDS {
                return Err(Diagnostic::gap(line, "assignment record limit"));
            }
            let sum = reduction.get_or_insert_with(|| plan.prepare_sum(self, target, value, scope));
            let x = match sum {
                Some(sum) => sum.evaluate(&key)?,
                None => self.eval(value, scope)?,
            };
            staged.push((key, x));
            Ok(())
        })?;
        if is_set {
            let root = self.root(name).to_owned();
            let set = self
                .sets
                .get_mut(&root)
                .ok_or_else(|| Diagnostic::gap(line, "assignment to universe"))?;
            set.invalidate();
            if set.singleton {
                set.elements.clear();
                if staged.iter().filter(|(_, x)| truth(*x)).take(2).count() > 1 {
                    return Err(Diagnostic::eval(
                        line,
                        format!(
                            "Multiple assignment to singleton set '{root}' not allowed (see option strictSingleton)"
                        ),
                    ));
                }
            }
            for (key, x) in staged {
                if truth(x) {
                    set.elements.entry(key).or_default();
                } else {
                    set.elements.remove(&key);
                }
            }
        } else if let Some(p) = self.params.get_mut(name) {
            if replacement.is_some_and(|update| update.clear) {
                p.clear();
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
        let Some(p) = self.params.get(name) else {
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
        if !r.attr.is_empty() {
            return Err(Diagnostic::gap(r.line, "symbol attribute"));
        }
        let p = self.parameter(r)?;
        let Some(k) = self.key(&r.args, env)? else {
            return Ok(0.0);
        };
        self.validate_key(&r.name, &p.domain, &k, r.line, !p.inferred)?;
        Ok(p.get(&k))
    }
    fn test(&self, id: Option<Id>, env: &Env) -> Result<bool> {
        id.map_or(Ok(true), |x| self.condition(x, env))
    }
    pub fn eval(&self, id: Id, env: &Env) -> Result<f64> {
        let node = &self.program.exprs[id];
        let line = node.line;
        match &node.expr {
            Expr::Number(x) => Ok(*x),
            Expr::Neg(x) => Ok(arithmetic::neg(self.eval(*x, env)?)),
            Expr::Not(x) => Ok(flag(!truth(self.eval(*x, env)?))),
            Expr::Binary(Op::When, x, cond) => {
                if truth(self.eval(*cond, env)?) {
                    self.eval(*x, env)
                } else {
                    Ok(0.0)
                }
            }
            Expr::Binary(op, a, b) => {
                arithmetic::binary(*op, self.eval(*a, env)?, self.eval(*b, env)?, line)
            }
            Expr::Call(name, args) => self.function(name, args, env, line),
            Expr::Ref(r) => self.read(r, env),
            Expr::Tuple(_) | Expr::Text(_) => Err(Diagnostic::gap(line, "non-numeric expression")),
        }
    }
    fn function(&self, name: &str, args: &[Id], env: &Env, line: usize) -> Result<f64> {
        match (name, args) {
            ("$undf", _) => return Err(Diagnostic::eval(line, "UNDF needs $onUndf")),
            ("ifthen", [c, t, f]) => {
                return self.eval(if truth(self.eval(*c, env)?) { *t } else { *f }, env);
            }
            ("timecomp" | "timestart" | "timeclose" | "jobhandle", []) => {
                return Ok(0.0);
            }
            ("errorlevel", []) => return Ok(self.errorlevel as f64),
            ("execseed", []) => return Ok(self.system.seed as f64),
            ("execerror", []) => return Ok(self.system.errors()),
            ("timeelapsed" | "timeexec" | "heapsize" | "jnow", []) => {
                return self.system_read(name, line);
            }
            ("gamsrelease", []) => return Ok(55.2),
            ("gamsversion", []) => return Ok(552.0),
            ("sum" | "prod" | "smin" | "smax", [d, body]) => {
                return self.aggregate(name, *d, *body, env, line);
            }
            ("ord" | "card", _) => return self.order_or_card(name, args, env, line),
            ("sameas" | "diag", [a, b]) => {
                // Quoted arguments here are raw text. Only fold ASCII case,
                // keeping trailing blanks distinct from a stored label.
                let text = |id| match &self.program.exprs[id].expr {
                    Expr::Text(s) => Ok(s.to_ascii_lowercase()),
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
    fn display(&self, line: usize, id: Id, env: &Env, follows: bool) -> Result<Value> {
        let mut kind = "";
        let mut label = "expr".to_owned();
        let mut text = "";
        let mut dim = 0;
        let mut default = number(0.0);
        let data = match &self.program.exprs[id].expr {
            Expr::Text(s) => {
                label.clear();
                json!(s)
            }
            Expr::Ref(r) if self.models.list.contains_key(&r.name) => {
                kind = "MODEL";
                label = format!("{}.{}", r.name, r.attr);
                number(self.model_value(r)?)
            }
            Expr::Ref(r) if r.args.is_empty() && self.field(&r.name).is_some() => {
                let f = self
                    .field(&r.name)
                    .ok_or_else(|| Diagnostic::gap(line, "field display"))?;
                let attr = if r.attr.is_empty() {
                    "l"
                } else {
                    r.attr.as_str()
                };
                let n = f
                    .which(&r.name, attr, line)?
                    .ok_or_else(|| Diagnostic::gap(line, "display of derived field"))?;
                kind = if f.equation { "EQUATION" } else { "VARIABLE" };
                text = &f.description;
                label = format!("{}.{attr}", r.name);
                dim = self.dimension(&f.domain);
                if dim == 0 {
                    number(f.get(n, &[]))
                } else {
                    default = number(f.defaults[n]);
                    Value::Array(records(&self.labels, &f.values[n]))
                }
            }
            Expr::Ref(r) if r.args.is_empty() && self.set(&r.name).is_some() => {
                let s = self
                    .set(&r.name)
                    .ok_or_else(|| Diagnostic::gap(line, "set display"))?;
                kind = "SET";
                text = &s.description;
                label.clone_from(&r.name);
                dim = s.dim;
                json!(
                    s.elements
                        .keys()
                        .map(|k| self.labels.key(k))
                        .collect::<Vec<_>>()
                )
            }
            Expr::Ref(r) if r.args.is_empty() => {
                let p = self.parameter(r)?;
                label.clone_from(&r.name);
                if !r.attr.is_empty() {
                    label.push('.');
                    label.push_str(&r.attr);
                }
                kind = "PARAMETER";
                text = &p.description;
                dim = self.dimension(&p.domain);
                if dim == 0 {
                    number(p.get(&[]))
                } else {
                    Value::Array(records(&self.labels, &p.values))
                }
            }
            _ => number(self.eval(id, env)?),
        };
        let format = self
            .formats
            .get(self.root(label.split('.').next().unwrap_or_default()))
            .map(Vec::as_slice)
            .unwrap_or_default();
        let decimals = format
            .first()
            .copied()
            .unwrap_or_else(|| self.settings.get("decimals").copied().unwrap_or(3.) as u32);
        let width = self.settings.get("dispwidth").copied().unwrap_or(10.) as u32;
        Ok(
            json!({"line":line,"label":label,"kind":kind,"dim":dim,"text":text,"data":data,
            "default":default,"decimals":decimals,"layout":format.get(1..).unwrap_or_default(),"width":width,"follows":follows}),
        )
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
    fn sameas_and_diag_keep_trailing_blanks_in_text() {
        let out = sample(
            "scalar same, different;
             same=sameas('A  ','a  ')+diag('A','a')+sameas('New ','NEW ');
             different=diag('A ','a')+sameas('a','A ')+diag('New ','new  ');",
        );
        let p = &out["state"]["params"];
        assert_eq!(p["same"]["records"], json!([[[], 3.]]), "{out}");
        assert_eq!(p["different"]["records"], json!([]), "{out}");
        assert_eq!(out["state"]["labels"], json!([]), "{out}");
    }

    #[test]
    fn comparison_guards_distinguish_raw_text_from_an_alias_label() {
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
        assert_eq!(p["copies"]["records"], json!([[[], 1.]]), "{out}");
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
