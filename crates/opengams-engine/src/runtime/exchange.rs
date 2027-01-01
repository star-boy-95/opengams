//! Translate between the program's interned keys and each file's own
//! label order. Select and validate a whole statement before committing.
mod order;
mod widths;
use super::Runtime;
use crate::ast::{Exchange, LoadItem, Statement};
use crate::error::{Diagnostic, Result, quoted};
use crate::gdx::{
    self, Dataset, Kind, Reader, Symbol, Value,
    exchange::{extension, naming},
};
use crate::source::Mode;
use crate::source::files;
use std::collections::{BTreeSet, HashSet};
use std::fs::File;

enum Input<'a> {
    File(&'a mut Reader<File>),
    Host(&'a mut crate::host::Reply),
}

impl Runtime<'_> {
    pub(super) fn embedded(&mut self, line: usize) -> Result<()> {
        let block = &self.source.blocks[&line];
        if !self.options.allow_exec || !self.options.allow_file_io {
            return Err(Diagnostic::eval(
                line,
                crate::host::external_disabled("embeddedCode"),
            ));
        }
        if self.check_only {
            return Ok(());
        }
        let mut reply = self.hosted(block, &self.env)?;
        let items = reply.items();
        self.log.extend(reply.log.drain(..));
        self.apply(Input::Host(&mut reply), &items, line, block.what(), "")?;
        self.env.extend(reply.env);
        Ok(())
    }

    pub(super) fn exchange(&mut self, e: &Exchange) -> Result<()> {
        let action = &e.action;
        if !self.options.allow_file_io {
            return Err(Diagnostic::eval(
                e.line,
                format!("execute_{action} is disabled in restricted/Studio mode"),
            ));
        }
        let unload = action == "unload";
        if self.check_only && (unload || e.filename.is_empty()) {
            return Ok(());
        }
        let mut items = Vec::new();
        if unload {
            if e.items.is_empty() {
                let names: Vec<_> = self.vars.keys().chain(self.eqs.keys()).cloned().collect();
                for name in names {
                    self.expand_fields(&name, e.line)?;
                }
            } else {
                let mut seen = HashSet::new();
                for item in &e.items {
                    let key = item.target.to_ascii_lowercase();
                    // A field on execute_unload still writes the entire symbol.
                    if !item.suffix.is_empty() {
                        let field = match self.field(&key) {
                            Some(f) => f.which(&key, &item.suffix, e.line)?,
                            None => None,
                        };
                        if field.is_none() {
                            return Err(Diagnostic::eval(
                                e.line,
                                format!(
                                    "{}.{} is not a field of a variable or equation",
                                    item.target, item.suffix
                                ),
                            ));
                        }
                    }
                    // The same symbol under the same name is one symbol in
                    // the file. Two symbols with one name remain an error.
                    if !seen.insert((key.clone(), item.source.to_ascii_lowercase())) {
                        if item.suffix.is_empty() {
                            self.notice(format!(
                                "Line {}: execute_{action} lists {} twice; the file contains it once",
                                e.line, item.source
                            ));
                        }
                        continue;
                    }
                    items.push(item.clone());
                    self.expand_fields(&key, e.line)?;
                }
            }
        }
        let fallback = if unload {
            &self.put.gdxout
        } else {
            &self.put.gdxin
        };
        let filename = if e.filename.is_empty() {
            fallback
        } else {
            &e.filename
        };
        if filename.is_empty() {
            let directive = if unload { "gdxout" } else { "gdxin" };
            return Err(Diagnostic::eval(
                e.line,
                format!(
                    "execute_{action} without a file name needs put_utility '{directive}' first. Put filenames in quotes."
                ),
            ));
        }
        let file = extension(filename);
        let err = |why| Diagnostic::eval(e.line, naming(why, filename));
        if unload {
            let eps_to_zero = self.source.modes(e.line).has(Mode::EpsToZero);
            let bytes = if file.to_ascii_lowercase().ends_with(".json") {
                self.ogdx(&items, eps_to_zero).map_err(err)?
            } else {
                let dataset = self.export(&items, eps_to_zero, false).map_err(err)?;
                self.encode_gdx(&dataset).map_err(err)?
            };
            files::output(&file, self.options)
                .and_then(|path| {
                    self.options
                        .undo
                        .write(&path, &bytes, crate::source::undo::Mode::Replace)
                })
                .map_err(|why| err(format!("cannot write GDX file {file}: {why}")))
        } else {
            let Some(path) = files::input(&file, self.options) else {
                if e.filename.is_empty() {
                    // Batch programs use execError to inspect a missing
                    // result selected with put_utility 'gdxin'.
                    self.log
                        .push(format!("*** execute_{action}: file not found: {filename}"));
                    self.system
                        .set("execerror", self.system.errors() + 1., e.line)?;
                    return Ok(());
                }
                return Err(err(format!("File not found: {filename}")));
            };
            let input =
                File::open(&path).map_err(|why| err(format!("Cannot read {file}: {why}")))?;
            let mut reader = Reader::open(input, &file).map_err(err)?;
            reader.record_path = std::path::Path::new(".")
                .join(path)
                .to_string_lossy()
                .into_owned();
            self.load(&mut reader, e)
        }
    }

    pub(crate) fn encode_gdx(&self, dataset: &Dataset) -> gdx::FileResult<Vec<u8>> {
        let compress = self
            .source
            .compress
            .unwrap_or_else(|| std::env::var("GDXCOMPRESS").is_ok_and(|s| s == "1"));
        gdx::encode(dataset, compress)
    }
    pub(crate) fn spelling(&self, name: &str) -> String {
        self.program
            .names
            .get(name)
            .cloned()
            .unwrap_or_else(|| name.into())
    }
    /// The compile-time symbol scanner has one declaration order. It
    /// does not register a wildcard as a declared set for an alias.
    /// The execution context enumerates its five stores in turn.
    pub(crate) fn symbols_in_order(&self, compile: bool) -> Vec<LoadItem> {
        let mut groups: [Vec<LoadItem>; 5] = Default::default();
        let mut seen = HashSet::<&str>::new();
        let mut add = |name: &str| {
            let (n, key) = if let Some((k, _)) = self.sets.get_key_value(name) {
                (0, k)
            } else if let Some((k, root)) = self.aliases.get_key_value(name) {
                if compile && root == "*" {
                    return;
                }
                (1, k)
            } else if let Some((k, _)) = self.params.get_key_value(name) {
                (2, k)
            } else if let Some((k, _)) = self.vars.get_key_value(name) {
                (3, k)
            } else if let Some((k, _)) = self.eqs.get_key_value(name) {
                (4, k)
            } else {
                return;
            };
            if seen.insert(key) {
                groups[if compile { 0 } else { n }].push(LoadItem::same(key));
            }
        };
        for s in &self.program.statements {
            match s {
                Statement::Declare(items) => {
                    for d in items {
                        if compile {
                            add(&d.name);
                        }
                        for &n in &d.implicit {
                            add(&d.domain[n]);
                        }
                        if !compile {
                            add(&d.name);
                        }
                    }
                }
                Statement::Alias(_, sets) => {
                    for name in sets.iter().flatten() {
                        add(name);
                    }
                }
                _ => {}
            }
        }
        for name in self.program.names.keys() {
            add(name);
        }
        groups.into_iter().flatten().collect()
    }
    pub(crate) fn export(
        &self,
        items: &[LoadItem],
        eps_to_zero: bool,
        compile: bool,
    ) -> gdx::FileResult<Dataset> {
        let mut dataset = Dataset {
            acronyms: self.program.acronyms.clone(),
            ..Dataset::default()
        };
        let all = items.is_empty();
        let names;
        let items = if all {
            names = self.symbols_in_order(compile);
            names.as_slice()
        } else {
            items
        };
        let convert = |x: f64| if eps_to_zero && x == 0. { 0. } else { x };
        let mut used = BTreeSet::new();
        for item in items {
            let key = item.target.to_ascii_lowercase();
            let root = self.root(&key);
            let name = if item.source.eq_ignore_ascii_case(&key) {
                self.spelling(&key)
            } else {
                item.source.clone()
            };
            let mut s;
            if self.aliases.contains_key(&key) && (all || root == "*") {
                s = Symbol::new(name, Kind::Alias, vec![]);
                s.alias_of = Some(self.spelling(root));
                if root == "*" {
                    used.extend(self.labels.universe());
                }
            } else if let Some(set) = self.sets.get(root) {
                let dim = set.dim.max(1);
                s = Symbol::new(name, Kind::Set, self.file_domain(&set.domain, dim));
                s.description = set.description.clone();
                if set.singleton {
                    s.subtype = "singleton".into();
                }
                s.records = set
                    .elements
                    .iter()
                    .map(|(k, text)| (k.clone(), Value::Text(text.clone())))
                    .collect();
            } else if let Some(p) = self.params.get(root) {
                let dim = p
                    .values
                    .keys()
                    .next()
                    .map_or_else(|| self.dimension(&p.domain), Vec::len);
                s = Symbol::new(name, Kind::Parameter, self.file_domain(&p.domain, dim));
                s.description = p.description.clone();
                s.records = p
                    .values
                    .iter()
                    .map(|(k, &x)| (k.clone(), Value::Number(convert(x))))
                    .collect();
            } else if let Some(f) = self.field(root) {
                s = Symbol::new(
                    name,
                    if f.equation {
                        Kind::Equation
                    } else {
                        Kind::Variable
                    },
                    self.file_domain(&f.domain, self.dimension(&f.domain)),
                );
                s.description = f.description.clone();
                s.subtype = f.kind.clone();
                s.records = f
                    .keys()
                    .into_iter()
                    .map(|k| {
                        (
                            k.clone(),
                            Value::Fields(std::array::from_fn(|i| convert(f.get(i, k)))),
                        )
                    })
                    .collect();
            } else {
                return Err(format!(
                    "Cannot unload undeclared symbol {}",
                    quoted(&item.target)
                ));
            }
            for (key, _) in &s.records {
                used.extend(key);
            }
            dataset.symbols.push(s);
        }
        let mut numbers = vec![0; self.labels.spelling.len()];
        for k in used {
            numbers[k as usize] = dataset.labels.len() as u32;
            dataset
                .labels
                .push(self.labels.spelling[k as usize].clone());
        }
        for s in &mut dataset.symbols {
            for (k, _) in &mut s.records {
                for label in k {
                    *label = numbers[*label as usize];
                }
            }
        }
        Ok(dataset)
    }
    pub(crate) fn file_domain(&self, domain: &[String], dim: usize) -> Vec<String> {
        if domain.len() == dim {
            domain.iter().map(|n| self.spelling(n)).collect()
        } else {
            vec!["*".into(); dim]
        }
    }
    pub(crate) fn meta(&self, name: &str) -> Option<(Kind, &[String])> {
        if let Some(s) = self.sets.get(name) {
            Some((Kind::Set, &s.domain))
        } else if let Some(s) = self.params.get(name) {
            Some((Kind::Parameter, &s.domain))
        } else {
            self.field(name).map(|s| {
                (
                    if s.equation {
                        Kind::Equation
                    } else {
                        Kind::Variable
                    },
                    s.domain.as_slice(),
                )
            })
        }
    }
    fn load(&mut self, file: &mut Reader<File>, e: &Exchange) -> Result<()> {
        let point = e.action == "loadpoint";
        let defaults;
        let items = if e.items.is_empty() && point {
            defaults = file
                .symbols
                .iter()
                .filter(|s| {
                    matches!(s.kind, Kind::Variable | Kind::Equation)
                        && self
                            .meta(&s.name.to_ascii_lowercase())
                            .is_some_and(|(k, _)| k == s.kind)
                })
                .map(|s| LoadItem::same(&s.name))
                .collect::<Vec<_>>();
            defaults.as_slice()
        } else if e.items.is_empty() {
            self.log.push(format!(
                "execute_{}: nothing loaded. List the symbols to load.",
                e.action
            ));
            return Ok(());
        } else {
            e.items.as_slice()
        };
        let filename = if e.filename.is_empty() {
            self.put.gdxin.clone()
        } else {
            e.filename.clone()
        };
        self.apply(Input::File(file), items, e.line, &e.action, &filename)
    }

    fn apply(
        &mut self,
        mut input: Input<'_>,
        items: &[LoadItem],
        line: usize,
        action: &str,
        filename: &str,
    ) -> Result<()> {
        use crate::ast::Key;
        let hosted = matches!(input, Input::Host(_));
        let err = |why| Diagnostic::eval(line, if hosted { why } else { naming(why, filename) });
        let point = action == "loadpoint";
        let uni = self.source.modes(line).has(Mode::Uni);
        let labels = match &input {
            Input::File(f) => &f.labels,
            Input::Host(r) => &r.labels,
        };
        let mut map = labels
            .iter()
            .map(|s| self.labels.find(s))
            .collect::<Vec<_>>();
        let mut next_labels = self.labels.clone();
        let mut sets = std::collections::HashMap::<String, HashSet<Key>>::new();
        let mut widths = widths::Widths::default();
        let mut staged = Vec::new();
        let mut messages = Vec::new();
        for step in self.load_order(items, false).map_err(err)? {
            let item = &items[step.item];
            let name = self.root(&item.target.to_ascii_lowercase()).to_owned();
            let Some((kind, domain)) = self.meta(&name) else {
                return Err(err(format!(
                    "{} is not a declared set, parameter, variable or equation",
                    quoted(&item.target)
                )));
            };
            let size = |n: &str| widths.get(self, n);
            let dim = if domain.is_empty() && kind == Kind::Set {
                self.sets[&name].elements.keys().next().map(Vec::len)
            } else {
                Some(domain.iter().map(|d| size(d)).sum())
            };
            let (mut symbol, labels, strict, mut replace) = match &mut input {
                Input::File(file) => (
                    file.select(item, kind, dim, &self.program.acronyms)
                        .map_err(err)?,
                    &file.labels,
                    action == "loaddc",
                    !point,
                ),
                Input::Host(reply) => {
                    let dim = if (action == "embeddedCode" || kind == Kind::Parameter)
                        && self.open_dimension(&name)
                    {
                        None
                    } else {
                        dim
                    };
                    let w = reply.take(item, kind, dim).map_err(err)?;
                    (
                        w.symbol,
                        &reply.labels,
                        w.strict.unwrap_or(false),
                        w.replace.unwrap_or(false),
                    )
                }
            };
            let arity = symbol.domain.len();
            let mut checks = Vec::new();
            if !uni && !domain.is_empty() {
                for d in domain {
                    let root = self.root(d);
                    checks.push((size(d), root));
                }
            } else {
                checks.resize(arity, (1, "*"));
            }
            let mut dropped = 0;
            let mut kept = Vec::new();
            let singleton = hosted && self.sets.get(&name).is_some_and(|s| s.singleton);
            let mut candidates = Vec::new();
            for (key, value) in symbol.records {
                let mut k = Vec::with_capacity(key.len());
                let mut start = 0;
                for &(width, root) in &checks {
                    let end = start + width;
                    let part = key
                        .get(start..end)
                        .ok_or_else(|| err(format!("Invalid key for {name}")))?;
                    for &id in part {
                        if let Some(id) = map.get(id as usize).copied().flatten() {
                            k.push(id);
                        } else if hosted && root == "*" {
                            // Intern only after all domain checks have passed.
                            k.push(u32::MAX);
                        }
                    }
                    if k.len() != end
                        || root != "*"
                            && !sets.get(root).map_or_else(
                                || {
                                    self.sets
                                        .get(root)
                                        .is_none_or(|s| s.elements.contains_key(&k[start..end]))
                                },
                                |s| s.contains(&k[start..end]),
                            )
                    {
                        if strict {
                            let spell = |k: &[u32]| {
                                quoted(
                                    &k.iter()
                                        .map(|&i| labels[i as usize].as_str())
                                        .collect::<Vec<_>>()
                                        .join("."),
                                )
                            };
                            return Err(err(format!(
                                "Domain violation loading '{name}': {} (element {} in position {} is not in the domain)",
                                spell(&key),
                                spell(part),
                                start + 1
                            )));
                        }
                        dropped += 1;
                        break;
                    }
                    start = end;
                }
                if start == arity {
                    if hosted {
                        for (id, &foreign) in k.iter_mut().zip(&key) {
                            if *id == u32::MAX {
                                // Rank new labels provisionally for singleton
                                // selection. A losing key must not introduce
                                // labels into the program or subsequent loads.
                                let slot = &mut map[foreign as usize];
                                *id = if let Some(known) = *slot {
                                    known
                                } else if singleton {
                                    let rank = next_labels.spelling.len() + candidates.len();
                                    candidates.push(foreign);
                                    u32::try_from(rank)
                                        .map_err(|_| err("Too many labels".into()))?
                                } else {
                                    next_labels.to_mut().intern(&labels[foreign as usize])
                                };
                                *slot = Some(*id);
                            }
                        }
                    }
                    kept.push((k, value));
                }
            }
            if dropped > 0 {
                let hint = if !hosted && (domain.is_empty() || domain.iter().any(|d| d == "*")) {
                    " (execute_load adds no labels to the program)"
                } else {
                    ""
                };
                let what = if hosted {
                    action.to_owned()
                } else {
                    format!("execute_{action}")
                };
                messages.push(format!(
                    "{what} {}: {dropped} record(s) outside the domain left out{hint}",
                    item.target
                ));
            }
            if kind == Kind::Set {
                let original = &self.sets[&name];
                let mut members = if replace {
                    HashSet::new()
                } else {
                    sets.get(&name)
                        .map_or_else(|| original.elements.keys().cloned().collect(), Clone::clone)
                };
                members.extend(kept.iter().map(|(k, _)| k.clone()));
                if original.singleton && members.len() > 1 {
                    if self.settings.get("strictsingleton").copied() != Some(0.) {
                        return Err(err(format!(
                            "singleton set '{name}' cannot take more than one element (see option strictSingleton)"
                        )));
                    }
                    if let Some(first) = members.iter().min().cloned() {
                        kept.retain(|(k, _)| k == &first);
                        members.retain(|k| k == &first);
                        replace |= !kept.is_empty();
                    }
                }
                if !candidates.is_empty() {
                    for &foreign in &candidates {
                        map[foreign as usize] = None;
                    }
                    let base = next_labels.spelling.len();
                    for (key, _) in &mut kept {
                        members.remove(key);
                        for id in &mut *key {
                            if let Some(index) = (*id as usize).checked_sub(base) {
                                let foreign = candidates[index] as usize;
                                *id = next_labels.to_mut().intern(&labels[foreign]);
                                map[foreign] = Some(*id);
                            }
                        }
                        members.insert(key.clone());
                    }
                }
                widths.stage(self, &name, arity).map_err(err)?;
                sets.insert(name.clone(), members);
            }
            symbol.records = kept;
            staged.push((name, symbol, replace));
        }
        let known = self.labels.spelling.len();
        if next_labels.spelling.len() != known {
            let new = &next_labels.spelling[known..];
            let mut names = new.iter().take(3).map(|s| quoted(s)).collect::<Vec<_>>();
            if new.len() > names.len() {
                names.push(format!("and {} more", new.len() - names.len()));
            }
            messages.push(format!(
                "{action}: added labels that the program did not have: {}. GAMS adds none at execution time and stops here. For GAMS, list them in a set or use $onEmbeddedCode",
                names.join(", ")
            ));
            self.labels = next_labels;
            self.universe.take();
        }
        for (name, symbol, replace) in staged {
            self.import(&name, &symbol, replace, point);
        }
        widths.apply(self);
        self.log.extend(messages);
        Ok(())
    }

    /// The caller has validated the target kind and remapped all keys.
    pub(crate) fn import(&mut self, name: &str, symbol: &Symbol, replace: bool, point: bool) {
        let dim = symbol.domain.len();
        if let Some(s) = self.sets.get_mut(name) {
            if replace {
                s.elements.clear();
            }
            s.infer_dimension(dim);
            s.invalidate();
            for (key, v) in &symbol.records {
                if let Value::Text(t) = v {
                    s.elements.insert(key.clone(), t.clone());
                }
            }
        } else if let Some(p) = self.params.get_mut(name) {
            if replace {
                p.clear();
            }
            if p.domain.is_empty() && dim != 0 {
                p.domain = vec!["*".into(); dim];
                p.inferred = true;
            }
            p.scalar = p.domain.is_empty();
            p.given = true;
            for (key, v) in &symbol.records {
                if let Value::Number(x) = v {
                    p.set(key.clone(), *x);
                }
            }
        } else if let Some(f) = self.vars.get_mut(name).or_else(|| self.eqs.get_mut(name)) {
            if replace {
                for n in 0..5 {
                    f.clear(n);
                }
            }
            if f.domain.is_empty() && dim != 0 {
                f.domain = vec!["*".into(); dim];
            }
            if f.equation {
                f.load(symbol, replace, point);
            }
            if f.equation
                && (replace || !f.loaded_type)
                && !self.models.definitions.contains_key(name)
            {
                // The equation type is loaded separately from the declared field defaults.
                f.kind.clone_from(&symbol.subtype);
                f.loaded_type = true;
            }
            for (key, v) in &symbol.records {
                if let Value::Fields(data) = v {
                    for (n, &x) in data.iter().take(if point { 2 } else { 5 }).enumerate() {
                        if point || f.equation && matches!(n, 2 | 3) {
                            f.values[n].insert(key.clone(), x);
                        } else {
                            f.write(n, key.clone(), x);
                        }
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;
    #[test]
    fn singleton_selection_only_interns_the_retained_labels() {
        use super::{Input, Kind, Runtime, Symbol, Value};
        use crate::host::{Reply, Write};

        let job = Job {
            source: "singleton set s(*,*); parameter p(s); option strictSingleton=0;".into(),
            ..Default::default()
        };
        let src = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let mut s = Symbol::new("s", Kind::Set, vec!["*".into(); 2]);
        s.records.push((vec![1, 1], Value::Text("keep".into())));
        s.records.push((vec![0, 1], Value::Text("drop".into())));
        let mut p = Symbol::new("p", Kind::Parameter, vec!["*".into(); 2]);
        p.records.push((vec![0, 1], Value::Number(1.)));
        p.records.push((vec![1, 1], Value::Number(2.)));
        let write = |name: &str, symbol| Write {
            name: name.into(),
            source: name.into(),
            symbol,
            replace: None,
            strict: None,
        };
        let mut reply = Reply {
            labels: vec!["b".into(), "a".into()],
            writes: vec![write("p", p), write("s", s)],
            env: Default::default(),
            log: Vec::new(),
        };
        let items = reply.items();
        rt.apply(Input::Host(&mut reply), &items, 1, "embeddedCode", "")
            .unwrap();
        assert_eq!(rt.labels.spelling, ["a"]);
        assert_eq!(rt.sets["s"].elements[&vec![0, 0]], "keep");
        assert_eq!(rt.params["p"].get(&[0, 0]), 2.);
        assert_eq!(rt.params["p"].values.len(), 1);
    }

    #[test]
    fn parent_output_is_permitted_only_without_a_conflicting_root() {
        let tmp = crate::source::files::Scratch::default();
        let base = tmp.directory(None, 1).unwrap();
        let root = base.join("work");
        std::fs::create_dir(&root).unwrap();
        let file = root.join(r"..\results\summary.gdx");
        let write = |io_root| {
            run(&Job {
                source: format!("scalar a/1/; execute_unload '{}', a;", file.display()),
                options: Options {
                    io_root,
                    ..Default::default()
                },
            })
        };
        let denied = write(Some(root.clone()));
        assert!(denied.get("error").is_some(), "{denied}");
        assert!(!base.join("results").exists());
        let ok = write(None);
        assert!(ok.get("state").is_some(), "{ok}");
        assert!(base.join("results/summary.gdx").is_file());
    }

    #[cfg(unix)]
    #[test]
    fn confined_unloads_leave_external_links_intact() {
        let tmp = crate::source::files::Scratch::default();
        let base = tmp.directory(None, 1).unwrap();
        let root = base.join("work");
        std::fs::create_dir(&root).unwrap();
        let path = root.join("result.gdx");
        let target = base.join("external.gdx");
        std::os::unix::fs::symlink(&target, &path).unwrap();
        for existing in [false, true] {
            if existing {
                std::fs::write(&target, b"keep").unwrap();
            }
            let out = run(&Job {
                source: format!("scalar a /1/;\nexecute_unload '{}', a;", path.display()),
                options: Options {
                    io_root: Some(root.clone()),
                    ..Default::default()
                },
            });
            assert_eq!(out["error"]["line"], 2, "{out}");
            assert!(path.is_symlink());
            assert_eq!(target.exists(), existing);
            if existing {
                assert_eq!(std::fs::read(&target).unwrap(), b"keep");
            }
        }
    }

    #[test]
    fn a_missing_indirect_load_counts_until_execerror_is_reset() {
        let tmp = crate::source::files::Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let path = root.join("missing.gdx");
        let src = format!(
            "scalar n; parameter p; put_utility 'gdxin' / '{}'; execute_load p;",
            path.display()
        );
        let execute = |text: String| {
            run(&Job {
                source: text,
                options: Options {
                    io_root: Some(root.clone()),
                    ..Default::default()
                },
            })
        };
        let v = execute(src.clone());
        assert_eq!(
            v["error"]["message"], "1 execution error(s) (see the log)",
            "{v}"
        );
        let v = execute(format!(
            "{src} execute_loadpoint p; n = execError; execError = 0; display n;"
        ));
        assert_eq!(v["state"]["displays"][0]["data"], 2., "{v}");
        assert_eq!(
            v["state"]["log"][0],
            format!("*** execute_load: file not found: {}", path.display())
        );
        let v = execute(format!(
            "parameter p; execute_load '{}',p; execError=0;",
            path.display()
        ));
        assert_eq!(
            v["error"]["message"],
            format!("File not found: {}", path.display())
        );
    }

    #[test]
    fn both_storage_formats_locate_an_undeclared_acronym() {
        let tmp = crate::source::files::Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        for ext in ["gdx", "json"] {
            let path = root.join(format!("p.{ext}"));
            let execute = |text: &str| {
                run(&Job {
                    source: text.replace("FILE", &path.to_string_lossy()),
                    options: Options {
                        io_root: Some(root.clone()),
                        ..Default::default()
                    },
                })
            };
            let v = execute("acronym blue; parameter p /blue/; execute_unload 'FILE',p;");
            assert!(v["state"].is_object(), "{v}");
            let v = execute("parameter p; execute_load 'FILE',p;");
            assert_eq!(
                v["error"]["message"],
                format!(
                    "{}, symbol p: acronym blue is not declared by the reading program",
                    path.display()
                ),
                "{v}"
            );
        }
    }
    #[test]
    fn unload_suffix_writes_all_fields() {
        let tmp = crate::source::files::Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let file = root.join("fields.gdx");
        let execute = |src: &str| {
            run(&Job {
                source: src.replace("FILE", &file.to_string_lossy()),
                options: Options {
                    io_root: Some(root.clone()),
                    ..Default::default()
                },
            })
        };
        let v = execute(
            "variable z; equation e; z.l=3; z.up=8; e.l=4; e.m=7; execute_unload 'FILE',z.L,e.m,Z.l,z.up;",
        );
        assert!(v["state"].is_object(), "{v}");
        let v = execute(
            "scalar a,b,c,d; execute_load 'FILE',a=z.l,b=z.up,c=e.l,d=e.m; abort$(a<>3 or b<>8 or c<>4 or d<>7) 'missing fields';",
        );
        assert!(v["state"].is_object(), "{v}");
        for bad in ["z.bad", "p.l"] {
            let v = execute(&format!(
                "variable z; scalar p /1/; execute_unload 'FILE',{bad};"
            ));
            assert!(
                v["error"]["message"]
                    .as_str()
                    .is_some_and(|m| m.contains("not a field")),
                "{v}"
            );
        }
    }

    #[test]
    fn subsets_and_point_preserve_program_labels_and_bounds() {
        let folder = std::env::temp_dir().join(format!("og-io-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let file = folder.join("sub/temp");
        let execute = |src: &str| {
            run(&Job {
                source: src.replace("FILE", &file.to_string_lossy()),
                options: Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            })
        };
        let out = execute(
            "set I /A,B,C/; parameter p(i) /a 2,b 3,c 5/; positive variable X(i); X.l(i)=p(i); execute_unload 'FILE',i,p,x;",
        );
        assert!(out.get("state").is_some(), "{out}");
        let out = execute(
            "set i /b,a/; parameter q(i); positive variable x(i); x.up(i)=6; execute_load 'FILE', q=p; execute_loadpoint 'FILE';",
        );
        assert_eq!(out["state"]["labels"], json!(["b", "a"]), "{out}");
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["b"], 3.], [["a"], 2.]])
        );
        assert_eq!(out["state"]["vars"]["x"]["upper"][0][1], 6.);
        assert_eq!(out["state"]["vars"]["x"]["level"][0][1], 3.);
        let out = execute(
            "set i /b,a/; parameter q(*); scalar t; t=sum(sameas(i,'c'),1); execute_load 'FILE', q=p;",
        );
        assert_eq!(out["state"]["labels"], json!(["b", "a"]), "{out}");
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["b"], 3.], [["a"], 2.]])
        );
        let out = execute("set i /a/; parameter q(i); execute_loaddc 'FILE',q=p;");
        assert!(
            out["error"]["message"]
                .as_str()
                .is_some_and(|x| x.contains("Domain violation")),
            "{out}"
        );
        std::fs::remove_dir_all(&folder).unwrap();
    }
    #[test]
    fn no_file_access_in_restricted_mode() {
        let out = run(&Job {
            source: "execute_unload 'never';".into(),
            options: Options {
                allow_file_io: false,
                ..Default::default()
            },
        });
        assert_eq!(
            out["error"]["message"],
            "execute_unload is disabled in restricted/Studio mode"
        );
    }
}
