//! Check visibility and data availability in textual order. Declarations are
//! installed before execution, so runtime lookups alone cannot enforce this.
mod domains;
mod models;
use crate::arithmetic::Op;
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::model::Models;
use crate::source::Mode;
use crate::source::Source;
pub(crate) use domains::LabelChecks;
use std::collections::{HashMap, HashSet};

struct Symbol {
    kind: SymbolKind,
    domain: Option<Vec<String>>,
    assigned_dim: Option<usize>,
    comma: bool,
    has_records: bool,
}

pub fn check(
    program: &Program,
    source: &Source,
    provided: impl Iterator<Item = String>,
) -> Result<LabelChecks> {
    let mut c = Checker {
        labels: Default::default(),
        position: 0,
        changed_sets: HashSet::new(),
        dynamic: HashSet::new(),
        program,
        source,
        symbols: HashMap::new(),
        declared: Vec::new(),
        fills: HashMap::new(),
        populated: HashSet::new(),
        controls: Vec::new(),
        aliases: HashMap::new(),
        files: HashSet::new(),
        acronyms: HashSet::new(),
        given: source
            .batches
            .iter()
            .flat_map(|b| b.entries.iter().map(|e| e.name.clone()))
            .collect(),
        models: Default::default(),
        earlier: HashSet::new(),
        implicit_off: false,
    };
    // Attribute data, including later initializers, are installed before
    // execution. Visibility of the names still follows declaration order.
    for stmt in &program.statements {
        if let Statement::Declare(items) = stmt {
            c.given.extend(
                items
                    .iter()
                    .filter(|item| {
                        matches!(item.kind, SymbolKind::Var | SymbolKind::Eq) && item.data.is_some()
                    })
                    .map(|item| item.name.clone()),
            );
        }
    }
    c.given.extend(provided);
    c.populated.clone_from(&c.given);
    c.start(&program.start)?;
    c.body(&program.statements)?;
    Ok(c.labels.with_given(c.given))
}

struct Checker<'a> {
    labels: LabelChecks,
    position: usize,
    changed_sets: HashSet<String>,
    dynamic: HashSet<String>,
    program: &'a Program,
    source: &'a Source,
    symbols: HashMap<String, Symbol>,
    declared: Vec<&'a Declaration>,
    fills: HashMap<String, Vec<String>>,
    populated: HashSet<String>,
    aliases: HashMap<String, String>,
    files: HashSet<String>,
    acronyms: HashSet<String>,
    controls: Vec<Vec<String>>,
    given: HashSet<String>,
    models: Models<'a>,
    /// Models of earlier programs, of which the runtime knows more.
    earlier: HashSet<String>,
    implicit_off: bool,
}

impl<'a> Checker<'a> {
    /// What earlier programs of the same caller left.
    fn start(&mut self, start: &'a crate::context::Start) -> Result<()> {
        self.aliases.extend(start.aliases.iter().cloned());
        self.files.extend(start.files.iter().cloned());
        self.acronyms.extend(self.source.acronyms.iter().cloned());
        self.given.extend(start.given.iter().cloned());
        self.populated.extend(start.populated.iter().cloned());
        for item in &start.declarations {
            let scalar = start.scalars.contains(&item.name);
            let domain = if scalar {
                Some(Vec::new())
            } else {
                self.declared_domain(item)?
            };
            self.symbols.insert(
                item.name.clone(),
                Symbol {
                    kind: item.kind,
                    comma: false,
                    domain,
                    assigned_dim: None,
                    has_records: false,
                },
            );
            if !item.implicit.is_empty() {
                let fills = item.implicit.iter().filter_map(|&n| item.domain.get(n));
                let fills = fills.map(|d| self.root(d).to_owned()).collect();
                self.fills.insert(item.name.clone(), fills);
            }
            if item.kind == SymbolKind::Eq {
                self.models.order.push(item.name.clone());
            }
            self.declared.push(item);
        }
        for e in &start.equations {
            self.models.definitions.insert(e.head.name.clone(), e);
        }
        for name in &start.models {
            let model = crate::model::Model::default();
            self.models.list.insert(name.clone(), model);
            self.earlier.insert(name.clone());
        }
        Ok(())
    }
    fn body(&mut self, statements: &'a [Statement]) -> Result<()> {
        let top = std::ptr::eq(statements, self.program.statements.as_slice());
        for (i, stmt) in statements.iter().enumerate() {
            if top {
                self.position = i;
            }
            match stmt {
                Statement::Functions(_) | Statement::Command { .. } | Statement::Tool { .. } => {}
                Statement::Files(_, specs) => {
                    for spec in specs {
                        self.free(&spec.name, "file", spec.line)?;
                        self.files.insert(spec.name.clone());
                    }
                }
                Statement::Acronyms(line, names) => {
                    for name in names {
                        self.free(name, "acronym", *line)?;
                        self.acronyms.insert(name.clone());
                    }
                }
                Statement::Put(stmt) => {
                    for &expr in &stmt.conditions {
                        self.expression(expr)?;
                    }
                    if let Some(id) = stmt.utility {
                        self.inspect(id, true, false)?;
                    }
                    for (name, items) in &stmt.groups {
                        if !name.is_empty() {
                            self.visible(name, stmt.line)?;
                        }
                        for id in items.iter().flat_map(PutItem::expressions).flatten() {
                            self.inspect(id, true, false)?;
                        }
                    }
                }
                Statement::Compile(_, id) => {
                    for entry in &self.source.batches[*id].entries {
                        let key = &entry.name;
                        self.given.insert(key.clone());
                        if self.source.batches[*id].clear
                            && let Some(symbol) = self.symbols.get_mut(key)
                        {
                            symbol.has_records = false;
                        }
                        if entry.replace {
                            self.populated.remove(key);
                        }
                        if !entry.symbol.records.is_empty() {
                            self.populated.insert(key.clone());
                        }
                    }
                }
                Statement::Exchange(e) => {
                    if let Some(id) = e.condition {
                        self.expression(id)?;
                    }
                    for item in &e.items {
                        self.visible(&item.target.to_ascii_lowercase(), e.line)?;
                    }
                    if e.action == "unload" {
                        continue;
                    }
                    if e.action == "loadpoint" && e.items.is_empty() {
                        self.given.extend(
                            self.symbols
                                .iter()
                                .filter(|(_, s)| matches!(s.kind, SymbolKind::Eq | SymbolKind::Var))
                                .map(|(n, _)| n.clone()),
                        );
                    }
                    for item in &e.items {
                        let name = item.target.to_ascii_lowercase();
                        if e.action != "loadpoint" && self.aliases.contains_key(&name) {
                            return Err(Diagnostic::eval(
                                e.line,
                                format!(
                                    "Cannot load alias '{name}'. Load the set '{}' instead",
                                    self.root(&name)
                                ),
                            ));
                        }
                        if e.action != "loadpoint" {
                            if self.source.modes(e.line).has(Mode::IdcProtect)
                                && self.declared.iter().any(|d| {
                                    d.name == name
                                        && (self.source.modes(d.line).has(Mode::ExternalInput)
                                            || self.program.start.external.contains(&name))
                                })
                            {
                                return Err(Diagnostic::eval(
                                    e.line,
                                    format!(
                                        "Cannot load protected external input '{name}' at execution time (see $offIDCProtect)"
                                    ),
                                ));
                            }
                            if self
                                .symbols
                                .get(&name)
                                .is_some_and(|s| s.kind == SymbolKind::Set)
                                && let Some(other) = self.declared.iter().find(|d| {
                                    d.name != name
                                        && self.populated.contains(&d.name)
                                        && d.domain.iter().any(|n| self.root(n) == name)
                                })
                            {
                                return Err(Diagnostic::eval(
                                    e.line,
                                    format!(
                                        "Cannot load set '{name}' at execution time. It is the domain of '{}', which already has data. Use $load at compile time",
                                        other.name
                                    ),
                                ));
                            }
                        }
                    }
                    self.outputs(&e.items, e.line)?;
                }
                Statement::Control(line, control) => self.control(*line, control)?,
                Statement::Models(items) => {
                    for item in items {
                        self.free(&item.name, "model", item.line)?;
                        self.check_matches(item)?;
                        self.check_list(item)?;
                        self.models.declare(item, crate::model::Phase::Check)?;
                        if let Some(entries) = &item.data {
                            if entries.iter().any(|e| self.earlier.contains(&e.symbol)) {
                                self.earlier.insert(item.name.clone());
                            } else {
                                self.earlier.remove(&item.name);
                            }
                        }
                    }
                }
                Statement::Options(line, items) => {
                    for (key, value) in items {
                        let target = match value {
                            Setting::Text(s) | Setting::Number(s) if key == "ecimplicitload" => {
                                self.implicit_off =
                                    std::ptr::eq(statements, self.program.statements.as_slice())
                                        && matches!(s.as_str(), "off" | "0");
                                continue;
                            }
                            Setting::Text(s) if matches!(key.as_str(), "clear" | "kill") => {
                                s.split('.').next().unwrap_or_default().to_ascii_lowercase()
                            }
                            Setting::Format(_) => {
                                self.visible(key, *line)?;
                                continue;
                            }
                            Setting::Project { op, source } => {
                                self.visible(key, *line)?;
                                self.visible(source, *line)?;
                                if op == ">=" { source } else { key }.clone()
                            }
                            Setting::Match(groups) => {
                                self.visible(key, *line)?;
                                for name in groups.iter().flatten() {
                                    if name != "*" {
                                        self.visible(name, *line)?;
                                    }
                                }
                                key.clone()
                            }
                            _ => continue,
                        };
                        self.visible(&target, *line)?;
                        self.assigned(&target, *line, false)?;
                        if matches!(key.as_str(), "clear" | "kill")
                            && matches!(value, Setting::Text(s) if !s.contains('.'))
                        {
                            self.populated
                                .remove(self.aliases.get(&target).unwrap_or(&target));
                        }
                    }
                }
                Statement::Embedded(line) => {
                    let block = &self.source.blocks[line];
                    if !self.implicit_off || block.language.eq_ignore_ascii_case("connect") {
                        self.changed_sets.extend(
                            self.symbols
                                .iter()
                                .filter(|(_, s)| s.kind == SymbolKind::Set)
                                .map(|(name, _)| name.clone()),
                        );
                        let body = block.body.to_ascii_lowercase();
                        for name in
                            body.split(|c: char| c.is_whitespace() || matches!(c, '\'' | '"'))
                        {
                            let root = self.root(name);
                            if self.symbols.contains_key(root) {
                                self.given.insert(root.to_owned());
                            }
                        }
                        if body.contains("gamswriter") {
                            self.given.extend(self.symbols.keys().cloned());
                        }
                    }
                    self.outputs(&block.outputs, *line)?;
                }
                Statement::Define(def) => {
                    let name = &def.head.name;
                    let line = def.head.line;
                    self.free(name, "equation", line)?;
                    if !self.symbols.contains_key(name) {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "Equation '{name}' is defined, but was never declared (GAMS error 140). Add it to an Equation statement, or correct the name{}",
                                self.suggestion(name)
                            ),
                        ));
                    }
                    if self.symbols[name].kind != SymbolKind::Eq {
                        return Err(Diagnostic::gap(line, "equation name conflict"));
                    }
                    self.models.definitions.insert(name.clone(), def);
                    self.reference(&def.head, true)?;
                    for &arg in &def.head.args {
                        self.index_expression(arg, true)?;
                    }
                    // Equation heads check whole tuples against the domain when
                    // the definition is installed, including inferred domains.
                    self.labels.discard_head(self.position);
                    for id in def.condition.into_iter().chain([def.left, def.right]) {
                        self.inspect(id, false, true)?;
                    }
                }
                Statement::Solve(s) => self.solve(s)?,
                Statement::Alias(line, groups) => {
                    for names in groups {
                        for name in names {
                            if !self
                                .symbols
                                .get(name)
                                .is_some_and(|s| s.kind == SymbolKind::Set)
                            {
                                self.free(name, "alias", *line)?;
                            }
                        }
                        if let Some(base) = names.iter().find(|k| {
                            *k == "*"
                                || self.aliases.contains_key(*k)
                                || self
                                    .symbols
                                    .get(*k)
                                    .is_some_and(|s| s.kind == SymbolKind::Set)
                        }) {
                            let root = self.root(base).to_string();
                            for name in names {
                                if name != "*" && !self.symbols.contains_key(name) {
                                    self.aliases
                                        .entry(name.clone())
                                        .or_insert_with(|| root.clone());
                                }
                            }
                        }
                    }
                }
                Statement::Declare(items) => {
                    for (n, item) in items.iter().enumerate() {
                        self.free(&item.name, item.kind.name(), item.line)?;
                        let name = &item.name;
                        let domain = self.declared_domain(item)?;
                        if !item.implicit.is_empty() {
                            if !self.fills.contains_key(name)
                                && let Some(old) = self
                                    .declared
                                    .iter()
                                    .find(|d| d.name == *name && !d.domain.is_empty())
                                && old.domain.iter().any(|d| d != "*")
                            {
                                let suggested = item
                                    .domain
                                    .iter()
                                    .enumerate()
                                    .map(|(i, d)| {
                                        if item.implicit.contains(&i) {
                                            format!("{d}<")
                                        } else {
                                            d.clone()
                                        }
                                    })
                                    .collect::<Vec<_>>()
                                    .join(",");
                                return Err(Diagnostic::eval(
                                    item.line,
                                    format!(
                                        "'{name}' is already declared over ({}); a second declaration cannot add '<'. Write {name}({suggested}) in the first one",
                                        old.domain.join(",")
                                    ),
                                ));
                            }
                            let fills = item
                                .implicit
                                .iter()
                                .filter_map(|&n| item.domain.get(n))
                                .map(|d| self.root(d).to_owned())
                                .collect();
                            self.fills.insert(name.clone(), fills);
                        }
                        self.declared.push(item);
                        if item.data.is_some() || self.given.contains(name) {
                            self.given
                                .extend(self.fills.get(name).into_iter().flatten().cloned());
                        }
                        if item.kind == SymbolKind::Eq && !self.models.order.contains(name) {
                            self.models.order.push(name.clone());
                        }
                        let comma = !item.description.is_empty()
                            && item.data.is_none()
                            && items.get(n + 1).is_some_and(|x| x.data.is_some());
                        let symbol = self.symbols.entry(name.clone()).or_insert(Symbol {
                            kind: item.kind,
                            comma,
                            domain: None,
                            assigned_dim: None,
                            has_records: false,
                        });
                        symbol.domain = domain;
                        if symbol.kind != item.kind {
                            return Err(Diagnostic::gap(
                                item.line,
                                format!("conflicting declarations of '{name}'"),
                            ));
                        }
                        if let Some(data) = &item.data {
                            if !data.is_empty() {
                                if symbol.has_records
                                    && !self.source.modes(item.line).has(Mode::Multi)
                                {
                                    return Err(Diagnostic::eval(
                                        item.line,
                                        format!(
                                            "'{name}' already got its data in an earlier statement, and a second one would replace them. Remove one of them, or write $onMulti before this line to merge both ($onMultiR to replace the first)"
                                        ),
                                    ));
                                }
                                self.populated.insert(name.clone());
                                symbol.has_records = true;
                            }
                            self.given.insert(name.clone());
                            if item.kind == SymbolKind::Var
                                && item.domain.is_empty()
                                && data
                                    .first()
                                    .is_some_and(|r| r.expansion.is_none() && r.key.is_empty())
                            {
                                self.check_scalar_load(name, item.line)?;
                            }
                        }
                    }
                }
                Statement::Assign {
                    target,
                    condition,
                    value,
                } => {
                    self.reference(target, false)?;
                    self.assignment_width(target);
                    for &arg in &target.args {
                        self.index_expression(arg, false)?;
                    }
                    if let Some(id) = condition {
                        self.expression(*id)?;
                    }
                    self.expression(*value)?;
                    self.assigned(&target.name, target.line, false)?;
                }
                Statement::Display {
                    condition, items, ..
                } => {
                    if let Some(id) = condition {
                        self.expression(*id)?;
                    }
                    for &id in items {
                        self.inspect(id, true, false)?;
                    }
                }
            }
        }
        Ok(())
    }
    fn root<'n>(&'n self, name: &'n str) -> &'n str {
        self.aliases.get(name).map_or(name, String::as_str)
    }
    /// Only a compile-time load can implicitly fill a domain. A runtime
    /// output can use an existing set or one listed in the same statement.
    fn outputs(&mut self, items: &[LoadItem], line: usize) -> Result<()> {
        let targets = items
            .iter()
            .map(|item| item.target.to_ascii_lowercase())
            .collect::<HashSet<_>>();
        for item in items {
            let name = item.target.to_ascii_lowercase();
            self.visible(&name, line)?;
            if let Some(domain) = item
                .implicit
                .first()
                .and_then(|&n| item.domain.get(n))
                .or_else(|| {
                    self.fills
                        .get(&name)?
                        .iter()
                        .find(|d| !self.given.contains(*d) && !targets.contains(*d))
                })
            {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Cannot define implicit set '{domain}' from '{name}' at execution time. Use $load at compile time or load the set explicitly"
                    ),
                ));
            }
            self.assigned(&name, line, true)?;
        }
        Ok(())
    }

    fn assigned(&mut self, name: &str, line: usize, loaded: bool) -> Result<()> {
        let root = self.root(name).to_owned();
        self.given.insert(root.clone());
        self.populated.insert(root.clone());
        if self
            .symbols
            .get(&root)
            .is_some_and(|s| s.kind == SymbolKind::Set)
        {
            if self.controls.iter().any(|names| names.contains(&root)) {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Set '{name}' controls the loop around this statement and cannot change inside it. Loop over a copy of the set, or collect the changes in another set"
                    ),
                ));
            }
            self.changed_sets.insert(root.clone());
            if !loaded {
                self.dynamic.insert(root);
            }
        }
        Ok(())
    }
    fn ordered(&self, id: Id, what: &str) -> Result<()> {
        if let Expr::Ref(r) = &self.program.exprs[id].expr
            && r.attr.is_empty()
            && self.dynamic.contains(self.root(&r.name))
            && self.source.modes(r.line).has(Mode::Order)
        {
            let name = &r.name;
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "{what} needs a set with a fixed order, but the elements of '{name}' are assigned by the program (GAMS error 198). Use the set that '{name}' was chosen from, or $offOrder if the order of assignment is meant"
                ),
            ));
        }
        Ok(())
    }
    fn control(&mut self, line: usize, c: &'a Control) -> Result<()> {
        match c {
            Control::If {
                branches,
                otherwise,
            } => {
                for (id, body) in branches {
                    self.expression(*id)?;
                    self.body(body)?;
                }
                self.body(otherwise)
            }
            Control::Iterate(kind, body) => {
                match kind {
                    Loop::Domain(id) => {
                        self.expression(*id)?;
                        let mut todo = vec![*id];
                        let mut names = Vec::new();
                        while let Some(idx) = todo.pop() {
                            match &self.program.exprs[idx].expr {
                                Expr::Ref(r) => {
                                    self.visible(&r.name, r.line)?;
                                    names.push(self.root(&r.name).to_string());
                                    todo.extend(r.args.iter().copied());
                                }
                                Expr::Tuple(ids) => todo.extend(ids.iter().copied()),
                                Expr::Binary(Op::When, a, _) => todo.push(*a),
                                _ => {}
                            }
                        }
                        self.controls.push(names);
                        self.body(body)?;
                        self.controls.pop();
                        return Ok(());
                    }
                    Loop::For {
                        name,
                        start,
                        end,
                        step,
                        ..
                    } => {
                        // Any other symbol is refused when the loop runs.
                        if self.aliases.contains_key(name) || !self.symbols.contains_key(name) {
                            self.free(name, "parameter", line)?;
                            return Err(Diagnostic::eval(
                                line,
                                format!(
                                    "'{name}' counts this for loop, but was never declared (GAMS error 140). Write 'Scalar {name};' before the loop"
                                ),
                            ));
                        }
                        self.expression(*start)?;
                        self.expression(*end)?;
                        if let Some(id) = step {
                            self.expression(*id)?;
                        }
                        self.given.insert(name.clone());
                    }
                    Loop::While(id) => self.expression(*id)?,
                    Loop::Repeat(id) => {
                        self.body(body)?;
                        return self.expression(*id);
                    }
                }
                self.body(body)
            }
            Control::Jump { conditions, .. } | Control::Abort { conditions, .. } => {
                for &id in conditions {
                    self.expression(id)?;
                }
                if let Control::Abort { items, .. } = c {
                    for &id in items {
                        self.inspect(id, true, false)?;
                    }
                }
                Ok(())
            }
        }
    }
    fn references(&self, d: &Equation) -> Result<Vec<&'a Reference>> {
        let mut todo = vec![d.right, d.left];
        todo.extend(d.condition);
        todo.extend(d.head.args.iter().rev());
        let mut out = Vec::new();
        while let Some(id) = todo.pop() {
            match &self.program.exprs[id].expr {
                Expr::Ref(r) => {
                    out.push(r);
                    todo.extend(r.args.iter().rev());
                }
                Expr::Chain(chain) => {
                    self.check_chain(chain)?;
                    todo.extend(chain.operands().rev());
                }
                Expr::Binary(op, a, b) => {
                    if !self.acronyms.is_empty()
                        && matches!(
                            op.text(),
                            "+" | "-" | "*" | "/" | "**" | "<" | "<=" | ">" | ">="
                        )
                    {
                        self.numeric(*a, op.text(), self.program.exprs[id].line)?;
                        self.numeric(*b, op.text(), self.program.exprs[id].line)?;
                    }
                    todo.push(*b);
                    todo.push(*a);
                }
                Expr::Neg(x) => {
                    self.numeric(*x, "-", self.program.exprs[id].line)?;
                    todo.push(*x);
                }
                Expr::Not(x) => todo.push(*x),
                Expr::Tuple(ids) => todo.extend(ids.iter().rev()),
                Expr::Call(name, args) => {
                    for &arg in args.iter().rev() {
                        if matches!(name.as_str(), "ord" | "card" | "sameas" | "diag")
                            && matches!(&self.program.exprs[arg].expr,Expr::Ref(r) if r.args.is_empty())
                        {
                            continue;
                        }
                        todo.push(arg);
                    }
                }
                _ => {}
            }
        }
        Ok(out)
    }
    fn solve(&mut self, s: &Solve) -> Result<()> {
        let name = &s.name;
        self.visible(name, s.line)?;
        self.visible(&s.objective, s.line)?;
        self.check_objective(s)?;
        // The runtime knows more about these models, or refuses them.
        let known = |_: &&_| !self.earlier.contains(name);
        let Some(model) = self.models.list.get(name).filter(known) else {
            let fields = self.symbols.iter();
            let fields = fields.filter(|(_, s)| matches!(s.kind, SymbolKind::Var | SymbolKind::Eq));
            self.given.extend(fields.map(|(n, _)| n.clone()));
            return Ok(());
        };
        self.given.insert(s.objective.clone());
        for eq in &model.equations {
            if !self
                .symbols
                .get(eq)
                .is_some_and(|x| x.kind == SymbolKind::Eq)
            {
                continue;
            }
            let Some(def) = self.models.definitions.get(eq) else {
                return Err(Diagnostic::eval(
                    s.line,
                    format!(
                        "Equation '{eq}' of model '{name}' is declared, but never defined with '..' (GAMS error 71). Define it before the solve, or take it out of the model: Model {name} / all - {eq} /"
                    ),
                ));
            };
            self.given.insert(eq.clone());
            for r in self.references(def)? {
                let used = self.aliases.get(&r.name).unwrap_or(&r.name);
                let Some(symbol) = self.symbols.get(used) else {
                    continue;
                };
                if symbol.kind == SymbolKind::Var {
                    self.given.insert(used.clone());
                } else if matches!(symbol.kind, SymbolKind::Param | SymbolKind::Set)
                    && r.attr.is_empty()
                    && !self.given.contains(used)
                    && !self.source.modes(s.line).has(Mode::ImplicitAssign)
                    && !self.source.modes(r.line).has(Mode::ImplicitAssign)
                {
                    let (kind, what, give) = if symbol.kind == SymbolKind::Set {
                        ("set", "elements", "elements")
                    } else {
                        ("parameter", "values", "a value")
                    };
                    return Err(Diagnostic::eval(
                        s.line,
                        format!(
                            "Equation '{eq}' uses {kind} '{used}', which has no {what} when model '{name}' is solved (GAMS error 66). Give it {give} in its declaration, or assign or load it before this line"
                        ),
                    ));
                }
            }
        }
        Ok(())
    }
    fn free(&self, name: &str, kind: &str, line: usize) -> Result<()> {
        let existing = if self.aliases.contains_key(name) {
            "alias"
        } else if let Some(s) = self.symbols.get(name) {
            s.kind.name()
        } else if self.models.list.contains_key(name) {
            "model"
        } else if self.acronyms.contains(name) {
            "acronym"
        } else if self.files.contains(name) {
            "file"
        } else {
            return Ok(());
        };
        if existing != kind {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "'{name}' is already declared as {existing}, so it cannot be declared as {kind}"
                ),
            ));
        }
        Ok(())
    }

    fn check_chain(&self, chain: &Chain) -> Result<()> {
        if self.acronyms.is_empty() || chain.logical() {
            return Ok(());
        }
        // Check the outer operators first, as for a nested binary tree.
        if let Some((first, rest)) = chain.links.split_first() {
            for link in rest.iter().rev() {
                self.numeric(link.right, link.op.text(), link.line)?;
            }
            self.numeric(chain.first, first.op.text(), first.line)?;
            self.numeric(first.right, first.op.text(), first.line)?;
        }
        Ok(())
    }

    fn numeric(&self, id: Id, operator: &str, line: usize) -> Result<()> {
        if let Expr::Ref(r) = &self.program.exprs[id].expr
            && self.acronyms.contains(&r.name)
        {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Acronym '{}' has no numerical value: only = and <> can be used with it, not '{operator}'",
                    r.name
                ),
            ));
        }
        Ok(())
    }
    fn visible(&self, name: &str, line: usize) -> Result<()> {
        if self.program.names.contains_key(name)
            && !self.aliases.contains_key(name)
            && !self.files.contains(name)
            && !self.acronyms.contains(name)
            && !self.symbols.contains_key(name)
            && !self.models.list.contains_key(name)
        {
            return Err(Diagnostic::eval(
                line,
                format!("Undeclared symbol '{name}' (GAMS error 140). Declare it before this line"),
            ));
        }
        Ok(())
    }
    fn check_scalar_load(&self, name: &str, declaration: usize) -> Result<()> {
        for batch in &self.source.batches {
            // A compile load is associated with the previous source line.
            let line = batch.line.saturating_sub(1);
            if line < declaration {
                continue;
            }
            if let Some(entry) = batch
                .entries
                .iter()
                .find(|e| e.name == name && !e.symbol.domain.is_empty())
            {
                let dim = entry.symbol.domain.len();
                return Err(Diagnostic::eval(
                    line,
                    format!("'{name}' is a scalar, but the loaded symbol has {dim} dimension(s)"),
                ));
            }
        }
        Ok(())
    }

    fn need(&mut self, r: &Reference) -> Result<()> {
        let name = &r.name;
        self.visible(name, r.line)?;
        let root = self.aliases.get(name).unwrap_or(name);
        let Some(sym) = self.symbols.get(root) else {
            return Ok(());
        };
        if self.given.contains(root) {
            return Ok(());
        }
        if matches!(sym.kind, SymbolKind::Var | SymbolKind::Eq)
            && matches!(
                r.attr.as_str(),
                "l" | "m" | "infeas" | "slack" | "slacklo" | "slackup"
            )
            && !self.source.modes(r.line).has(Mode::ImplicitAssign)
        {
            let kind = if sym.kind == SymbolKind::Var {
                "variable"
            } else {
                "equation"
            };
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "{name}.{} is used, but {kind} '{name}' has no values yet (GAMS error 141): no assignment and no solve of a model with it stands before this line",
                    r.attr
                ),
            ));
        }
        if !r.attr.is_empty() {
            return Ok(());
        }
        if self.source.modes(r.line).has(Mode::ImplicitAssign) {
            self.given.insert(root.clone());
            return Ok(());
        }
        let (kind, what, give) = match sym.kind {
            SymbolKind::Param => ("Parameter", "values", "a value"),
            SymbolKind::Set => ("Set", "elements", "elements"),
            _ => return Ok(()),
        };
        let advice = if sym.comma {
            "; a comma in a text without quotes also ends the declaration of a symbol before its data"
        } else {
            ""
        };
        Err(Diagnostic::eval(
            r.line,
            format!(
                "{kind} '{name}' is declared, but has no {what} at this point (GAMS error 141). Give it {give} in its declaration, or assign or load it before this line{advice}"
            ),
        ))
    }
    fn index_expression(&mut self, id: Id, in_equation: bool) -> Result<()> {
        match &self.program.exprs[id].expr {
            Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, amount) => {
                self.ordered(*base, "A lag or lead")?;
                self.inspect(*base, false, in_equation)?;
                self.inspect(*amount, false, true)
            }
            _ => self.inspect(id, false, in_equation),
        }
    }
    fn expression(&mut self, id: Id) -> Result<()> {
        self.inspect(id, false, false)
    }
    fn inspect(&mut self, id: Id, bare: bool, in_equation: bool) -> Result<()> {
        let mut todo = vec![id];
        while let Some(id) = todo.pop() {
            match &self.program.exprs[id].expr {
                Expr::Ref(r) => {
                    self.reference(r, bare)?;
                    if !in_equation {
                        self.need(r)?;
                    }
                    for &arg in &r.args {
                        match &self.program.exprs[arg].expr {
                            Expr::Ref(x) if x.args.is_empty() => self.visible(&x.name, x.line)?,
                            Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, amount) => {
                                self.ordered(*base, "A lag or lead")?;
                                if let Expr::Ref(x) = &self.program.exprs[*base].expr {
                                    self.visible(&x.name, x.line)?;
                                }
                                todo.push(*amount);
                            }
                            _ => todo.push(arg),
                        }
                    }
                }
                Expr::Chain(chain) => {
                    self.check_chain(chain)?;
                    todo.extend(chain.operands().rev());
                }
                Expr::Binary(op, a, b) => {
                    if !self.acronyms.is_empty()
                        && matches!(
                            op.text(),
                            "+" | "-" | "*" | "/" | "**" | "<" | "<=" | ">" | ">="
                        )
                    {
                        self.numeric(*a, op.text(), self.program.exprs[id].line)?;
                        self.numeric(*b, op.text(), self.program.exprs[id].line)?;
                    }
                    todo.push(*b);
                    todo.push(*a);
                }
                Expr::Neg(x) => {
                    self.numeric(*x, "-", self.program.exprs[id].line)?;
                    todo.push(*x);
                }
                Expr::Not(x) => todo.push(*x),
                Expr::Tuple(ids) => todo.extend(ids.iter().rev()),
                Expr::Call(name, args) => {
                    if name == "ord"
                        && let [arg] = args.as_slice()
                    {
                        self.ordered(*arg, "Ord")?;
                    }
                    for &id in args.iter().rev() {
                        if matches!(
                            name.as_str(),
                            "ord" | "card" | "sameas" | "diag" | "readycollect"
                        ) && let Expr::Ref(r) = &self.program.exprs[id].expr
                            && r.args.is_empty()
                        {
                            self.visible(&r.name, r.line)?;
                        } else {
                            todo.push(id);
                        }
                    }
                }
                _ => {}
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn common_namespace_and_acronym_arithmetic() {
        let result = |s: &str| {
            crate::run(&crate::Job {
                source: s.into(),
                ..Default::default()
            })
        };
        let v = result("File f; Equation f;");
        assert_eq!(
            v["error"]["message"],
            "'f' is already declared as file, so it cannot be declared as equation"
        );
        let v = result("Acronyms Mon,tue; Scalar s /tue/, y; y = mapval(s);");
        assert_eq!(v["state"]["params"]["y"]["records"][0][1], 10.0, "{v}");
        let v = result("Acronyms Mon,tue; Scalar s; s=mon+1;");
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("Acronym 'mon'")),
            "{v}"
        );
    }
    #[test]
    fn embedded_outputs_cannot_fill_an_implicit_domain_at_execution() {
        let v = run(&Job {
            source: "set i; parameter p(i<);\nembeddedCode Python:\n\nendEmbeddedCode p\n".into(),
            ..Default::default()
        });
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Cannot define implicit set 'i' from 'p' at execution time. Use $load at compile time or load the set explicitly",
        );
    }

    #[test]
    fn rejects_late_declarations_and_data() {
        for (src, code) in [
            ("scalar r; r=q; scalar q /2/;", "140"),
            ("scalar q,r; r=q; scalar q /2/;", "141"),
        ] {
            let result = run(&Job {
                source: src.into(),
                ..Job::default()
            });
            assert!(result["error"]["message"].as_str().unwrap().contains(code));
        }
        // A solve of an unknown model is an error only when it runs.
        let out = run(&Job {
            source: "variable z; scalar r; solve m using lp min z; r = z.l;".into(),
            ..Job::default()
        });
        let message = out["error"]["message"].as_str().unwrap();
        assert!(!message.contains("141"), "{out}");
    }
}
