//! Compile-time data are stored once at the position of each directive.
//! Parser passes, including those for $eval, replay these loads without
//! consulting the filesystem or executing any ordinary assignments.
mod declare;
mod unload;
use super::{Modes, Source, files, word};
use crate::Options;
use crate::ast::{Key, Labels, LoadItem, Statement};
use crate::error::{Diagnostic, Result, quoted};
use crate::gdx::{
    self, Dataset, Kind, Reader, Symbol, Value,
    exchange::{extension, naming},
};
use crate::host::{Block, Reply};
use crate::parser;
use crate::runtime::Runtime;
use crate::source::Mode;
use std::collections::{BTreeSet, HashSet};
use std::fs::File;
use std::path::Path;

#[derive(Debug)]
pub(crate) struct Entry {
    pub name: String,
    pub symbol: Symbol,
    pub replace: bool,
}
#[derive(Debug)]
pub(crate) struct Batch {
    pub line: usize,
    pub base: usize,
    pub protect_dependents: bool,
    pub clear: bool,
    pub labels: Vec<String>,
    pub entries: Vec<Entry>,
}

#[derive(Default)]
pub(super) struct DataFiles {
    input: Option<Input>,
    output: Option<(String, Dataset)>,
}
struct Input {
    filename: String,
    file: Reader<File>,
}
pub(super) struct Directive<'a> {
    pub name: &'a str,
    pub line: usize,
    pub modes: Modes,
    pub parent: &'a Path,
    pub opts: &'a Options,
}

impl Directive<'_> {
    fn fail(&self, msg: impl Into<String>) -> Diagnostic {
        Diagnostic::lex(self.line, 1, msg)
    }
    fn spelling(&self) -> &str {
        match self.name {
            "gdxload" => "gdxLoad",
            "gdxloadall" => "gdxLoadAll",
            "declareandload" => "declareAndLoad",
            name => name,
        }
    }
    fn open(&self, filename: &str) -> Result<Input> {
        let name = self.spelling();
        let path =
            files::find_with_extension(filename, self.parent, None, self.opts, false, ".gdx")
                .ok_or_else(|| self.fail(format!("${name} file not found: {filename}")))?;
        let filename = path.to_string_lossy().to_string();
        let f =
            File::open(&path).map_err(|why| self.fail(format!("Cannot read {filename}: {why}")))?;
        let file = Reader::open(f, &filename).map_err(|why| self.fail(naming(why, &filename)))?;
        Ok(Input { filename, file })
    }
}

impl DataFiles {
    pub fn finish(&mut self, source: &Source, opts: &Options, line: usize) -> Result<()> {
        if let Some((filename, mut dataset)) = self.output.take() {
            let program = parser::prefix(source)?;
            dataset.labels = program.labels.spelling;
            dataset.acronyms = program.acronyms;
            let compress = source
                .compress
                .unwrap_or_else(|| std::env::var("GDXCOMPRESS").is_ok_and(|s| s == "1"));
            let filename = unload::destination(&filename, source, opts, line)?;
            let path = Path::new(&filename);
            let write_error = |why: std::io::Error| {
                let text = why.to_string();
                let reason = text.split(" (os error ").next().unwrap_or(&text);
                Diagnostic::lex(
                    line,
                    1,
                    format!("cannot write GDX file {filename}: {reason}"),
                )
            };
            // Compile-time GDX output requires an existing parent. An
            // unavailable destination takes precedence over encoding.
            if let Some(parent) = path.parent()
                && !parent.metadata().map_err(write_error)?.is_dir()
            {
                return Err(write_error(std::io::ErrorKind::NotADirectory.into()));
            }
            let bytes = gdx::encode(&dataset, compress)
                .map_err(|why| Diagnostic::lex(line, 1, naming(why, &filename)))?;
            opts.undo
                .write(path, &bytes, crate::source::undo::Mode::Replace)
                .map_err(write_error)?;
        }
        Ok(())
    }

    pub fn directive<'a>(
        &mut self,
        mut ctx: Directive<'_>,
        rest: &'a str,
        source: &mut Source,
    ) -> Result<&'a str> {
        let name = ctx.name;
        if name != "clear" && !ctx.opts.allow_file_io {
            return Err(ctx.fail(format!(
                "${} is disabled in restricted/Studio mode",
                ctx.spelling()
            )));
        }
        if name == "gdxin" || name == "gdxout" {
            let (file, tail) = word(rest);
            if name == "gdxin" {
                self.input = if file.is_empty() {
                    None
                } else {
                    Some(ctx.open(file)?)
                };
            } else {
                self.finish(source, ctx.opts, ctx.line)?;
                if !file.is_empty() {
                    let path = unload::destination(&extension(file), source, ctx.opts, ctx.line)?;
                    self.output = Some((path, Dataset::default()));
                }
            }
            return Ok(tail);
        }
        let split_tail = |text: &'a str| text.split_at(text.find('$').unwrap_or(text.len()));
        let mut temporary;
        let mut declared = None;
        let (input, body, tail) = if matches!(name, "gdxload" | "gdxloadall" | "declareandload") {
            let (file, items) = word(rest);
            let (items, tail) = split_tail(items);
            if file.is_empty() {
                return Err(ctx.fail(format!("${} needs a file name", ctx.spelling())));
            }
            let declare = name == "declareandload";
            if name != "gdxload" && !items.trim_matches([' ', ';']).is_empty() {
                return Err(ctx.fail(format!("${} takes only a file name", ctx.spelling())));
            }
            temporary = ctx.open(file)?;
            if declare {
                declared = Some(declare::from_file(source, &ctx, &temporary.file.symbols)?);
            } else if name == "gdxloadall" {
                let items = declare::known(source, &ctx, &temporary.file.symbols)?;
                if items.is_empty() {
                    source.say(format!(
                        "$gdxLoadAll: {file} has no symbol that is declared here"
                    ));
                    return Ok(tail);
                }
                declared = Some(items);
            }
            ctx.name = "load";
            (Some(&mut temporary), items, tail)
        } else {
            let (body, tail) = if name == "clear" {
                split_tail(rest)
            } else {
                (rest, "")
            };
            (self.input.as_mut(), body, tail)
        };
        if name == "unload" && self.output.is_none() {
            return Err(ctx.fail("$unload without an open GDX file (use $gdxout first)"));
        }
        if name != "unload" && name != "clear" && input.is_none() {
            return Err(ctx.fail(format!(
                "${name} without an open GDX file (use $gdxin first)"
            )));
        }
        let items = match declared {
            Some(items) => items,
            None => parser::load_items(source, body, ctx.name, ctx.line)?,
        };
        if items.is_empty() && !matches!(name, "unload" | "clear") {
            if let Some(input) = input {
                let desc = input
                    .file
                    .symbols
                    .iter()
                    .map(|s| {
                        format!(
                            "{} ({}, {})",
                            s.name,
                            match s.kind {
                                Kind::Variable => "var",
                                Kind::Equation => "equ",
                                Kind::Parameter => "par",
                                _ => s.kind.name(),
                            },
                            s.domain.len()
                        )
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                source.log.push(format!("{}: {desc}", ctx.name));
            }
            return Ok(tail);
        }
        let p = parser::prefix(source)?;
        let mut runtime = Runtime::new(&p, source, ctx.opts);
        runtime.install_declarations()?;
        if name == "unload" {
            if let Some((filename, output)) = &mut self.output {
                unload::check(&runtime, &items).map_err(|why| ctx.fail(naming(why, filename)))?;
                for stmt in &p.statements {
                    if let Statement::Define(e) = stmt
                        && let Some(f) = runtime.eqs.get_mut(&e.head.name)
                    {
                        f.set_type(e.relation);
                    }
                }
                let mut data = runtime
                    .export(&items, ctx.modes.has(Mode::EpsToZero), true)
                    .map_err(|why| ctx.fail(naming(why, filename)))?;
                let mapping = data
                    .labels
                    .iter()
                    .map(|label| {
                        p.labels
                            .find(label)
                            .ok_or_else(|| ctx.fail("Unknown file label"))
                    })
                    .collect::<Result<Vec<_>>>()?;
                for (n, symbol) in data.symbols.iter_mut().enumerate() {
                    if let Some(item) = items.get(n) {
                        symbol.name.clone_from(&item.source);
                    }
                    for (key, _) in &mut symbol.records {
                        for k in key {
                            *k = mapping[*k as usize];
                        }
                    }
                }
                output.symbols.extend(data.symbols);
            }
            return Ok(tail);
        }
        let mut batch = Batch {
            line: source.locations.len() + 1,
            base: p.labels.spelling.len(),
            clear: name == "clear",
            protect_dependents: ctx.name.ends_with('r') && !ctx.modes.has(Mode::MultiR),
            labels: Vec::new(),
            entries: Vec::new(),
        };
        let mut messages = Vec::new();
        if name == "clear" {
            for item in items {
                let name = runtime.root(&item.target.to_ascii_lowercase()).to_owned();
                let (kind, domain) = runtime.meta(&name).ok_or_else(|| {
                    ctx.fail(format!(
                        "$clear: {} is not a declared set, parameter, variable or equation",
                        quoted(&item.target)
                    ))
                })?;
                // Clearing a set drops the records but retains a known
                // tuple width even if no explicit domain was declared.
                let shape = if let Some(set) = runtime.sets.get(&name) {
                    runtime.file_domain(domain, set.dim.max(1))
                } else {
                    domain.to_vec()
                };
                let mut symbol = Symbol::new(&name, kind, shape);
                if let Some(f) = runtime.field(&name) {
                    symbol.subtype.clone_from(&f.kind);
                }
                batch.entries.push(Entry {
                    name,
                    symbol,
                    replace: true,
                });
            }
        } else if let Some(input) = input {
            let mut labels = p.labels.clone();
            let mut load = Load {
                ctx: &ctx,
                labels: &mut labels,
                entries: &mut batch.entries,
                messages: &mut messages,
            };
            load.read(&mut runtime, Records::File(input), &items)?;
            batch.labels = labels.spelling.split_off(batch.base);
        }
        messages.into_iter().for_each(|text| source.say(text));
        source.batches.push(batch);
        Ok(tail)
    }
}

enum Records<'a> {
    File(&'a mut Input),
    Host {
        reply: &'a mut Reply,
        closing: usize,
    },
}

/// The engine supplies the compile-time symbol store. The host can only
/// propose writes, which pass the same domain and merge checks as a load.
pub(super) fn embedded(ctx: &Directive<'_>, source: &mut Source, block: &Block) -> Result<()> {
    let p = parser::prefix(source)?;
    let mut rt = Runtime::new(&p, source, ctx.opts);
    rt.install_declarations()?;
    let mut data = rt.hosted(block, &source.env).map_err(|mut e| {
        e.line = ctx.line.saturating_add(e.line.saturating_sub(block.line));
        e
    })?;
    let closing = source.current.1;
    if block.language.eq_ignore_ascii_case("connect") && !block.outputs.is_empty() {
        let written = data
            .writes
            .iter()
            .map(|w| rt.root(&w.name.to_ascii_lowercase()).to_owned())
            .collect::<HashSet<_>>();
        for item in &block.outputs {
            if !written.contains(rt.root(&item.target.to_ascii_lowercase())) {
                return Err(Diagnostic::lex(
                    closing,
                    1,
                    format!(
                        "{} is listed after the Connect code, but no GAMSWriter wrote it",
                        quoted(&item.target)
                    ),
                ));
            }
        }
    }
    let mut labels = p.labels.clone();
    let mut batch = Batch {
        line: block.line,
        base: labels.spelling.len(),
        clear: false,
        protect_dependents: false,
        labels: Vec::new(),
        entries: Vec::new(),
    };
    let items = data.items();
    let mut messages = std::mem::take(&mut data.log);
    let mut load = Load {
        ctx,
        labels: &mut labels,
        entries: &mut batch.entries,
        messages: &mut messages,
    };
    load.read(
        &mut rt,
        Records::Host {
            reply: &mut data,
            closing,
        },
        &items,
    )?;
    batch.labels = labels.spelling.split_off(batch.base);
    messages.into_iter().for_each(|text| source.say(text));
    source.env.extend(data.env);
    if !batch.entries.is_empty() {
        source.batches.push(batch);
    }
    Ok(())
}

struct Load<'a, 'b> {
    ctx: &'a Directive<'b>,
    labels: &'a mut Labels,
    entries: &'a mut Vec<Entry>,
    messages: &'a mut Vec<String>,
}

fn has_records(runtime: &Runtime<'_>, name: &str) -> bool {
    runtime
        .sets
        .get(name)
        .is_some_and(|s| !s.elements.is_empty())
        || runtime
            .params
            .get(name)
            .is_some_and(|s| !s.values.is_empty())
        || runtime
            .field(name)
            .is_some_and(|s| s.values.iter().any(|f| !f.is_empty()))
}
fn dimensions(runtime: &Runtime<'_>, name: &str, domain: &[String]) -> Option<usize> {
    if !domain.is_empty() {
        Some(runtime.dimension(domain))
    } else if let Some(set) = runtime.sets.get(name) {
        set.elements.keys().next().map(Vec::len)
    } else if let Some(p) = runtime.params.get(name) {
        (p.scalar || p.data || !p.values.is_empty()).then_some(0)
    } else if runtime.vars.get(name).is_some_and(|f| f.scalar) {
        // Only declaration attributes fix this width. The compile checker
        // diagnoses a conflict with them at the position of the load.
        None
    } else {
        runtime
            .field(name)
            .and_then(|f| (f.scalar || has_records(runtime, name)).then_some(0))
    }
}
struct Filter<'a, 'p> {
    rt: &'a Runtime<'p>,
    labels: &'a [String],
    file_labels: &'a Labels,
    strict: bool,
    uni: bool,
    action: &'a str,
}
type Check<'a> = (usize, usize, &'a crate::store::Set);
impl<'a> Filter<'a, '_> {
    fn checks(&self, name: &str, skip: &HashSet<&str>) -> gdx::FileResult<Vec<Check<'a>>> {
        let mut checks = vec![];
        if self.uni {
            return Ok(checks);
        }
        let mut start = 0;
        if let Some((_, domain)) = self.rt.meta(name) {
            for d in domain {
                let root = self.rt.root(d);
                let end = start + self.rt.sets.get(root).map_or(1, |s| s.dim.max(1));
                if root != "*" && !skip.contains(root) {
                    let set = self.rt.sets.get(root).ok_or_else(|| {
                        format!(
                            "{}: the elements of '{d}', the domain of '{name}', are not known",
                            self.action
                        )
                    })?;
                    checks.push((start, end, set));
                }
                start = end;
            }
        }
        Ok(checks)
    }
    fn accepts(&self, name: &str, key: &[u32], checks: &[Check<'_>]) -> gdx::FileResult<bool> {
        for &(start, end, set) in checks {
            let part = key
                .get(start..end)
                .ok_or_else(|| format!("Invalid index for '{name}'"))?;
            let ids: Option<Key> = part
                .iter()
                .map(|&n| self.file_labels.find(&self.labels[n as usize]))
                .collect();
            if !ids.is_some_and(|ids| set.elements.contains_key(&ids)) {
                if self.strict {
                    let spell = |k: &[u32]| {
                        quoted(
                            &k.iter()
                                .map(|&n| self.labels[n as usize].as_str())
                                .collect::<Vec<_>>()
                                .join("."),
                        )
                    };
                    return Err(format!(
                        "Domain violation loading '{name}': {} (element {} in position {} is not in the domain)",
                        spell(key),
                        spell(part),
                        start + 1
                    ));
                }
                return Ok(false);
            }
        }
        Ok(true)
    }
}

impl Load<'_, '_> {
    fn read(
        &mut self,
        rt: &mut Runtime<'_>,
        mut input: Records<'_>,
        items: &[LoadItem],
    ) -> Result<()> {
        let ctx = self.ctx;
        let action = ctx.name;
        let replace =
            action.ends_with('r') || !action.ends_with('m') && ctx.modes.has(Mode::MultiR);
        let merge = replace || action.ends_with('m') || ctx.modes.has(Mode::Multi);
        let strict = action.starts_with("loaddc") || !ctx.modes.has(Mode::Filtered);
        let (filename, target_line) = match &input {
            Records::File(f) => (Some(f.filename.clone()), ctx.line),
            Records::Host { closing, .. } => (None, *closing),
        };
        let error = |msg: String| {
            ctx.fail(match &filename {
                Some(path) => naming(msg, path),
                None => msg,
            })
        };
        // Declaration and merge conflicts are errors in the output
        // list. Record conversion failures still refer to the block.
        let target_error = |msg| {
            let mut err = error(msg);
            err.line = target_line;
            err
        };
        let action = if filename.is_some() {
            format!("${action}")
        } else {
            action.to_owned()
        };
        let mut inserted = HashSet::new();
        let mut fetched = std::collections::HashMap::new();
        for step in rt.load_order(items, true).map_err(error)? {
            let item = &items[step.item];
            let mut name = rt.root(&item.target.to_ascii_lowercase()).to_owned();
            let (kind, domain) = rt.meta(&name).ok_or_else(|| {
                target_error(format!(
                    "{} is not a declared set, parameter, variable or equation",
                    quoted(&item.target)
                ))
            })?;
            let dim = dimensions(rt, &name, domain);
            let (mut symbol, strict, merge, mut replace) =
                if let Some(row) = fetched.remove(&step.item) {
                    row
                } else {
                    match &mut input {
                        Records::File(f) => (
                            f.file
                                .select(item, kind, dim, &rt.program.acronyms)
                                .map_err(error)?,
                            strict,
                            merge,
                            replace,
                        ),
                        Records::Host { reply, .. } => {
                            let w = reply.take(item, kind, dim).map_err(error)?;
                            (
                                w.symbol,
                                w.strict.unwrap_or(strict),
                                w.replace.is_some() || merge,
                                w.replace.unwrap_or(replace),
                            )
                        }
                    }
                };
            let labels = match &input {
                Records::File(f) => &f.file.labels,
                Records::Host { reply, .. } => &reply.labels,
            };
            let filter = Filter {
                rt,
                labels,
                file_labels: self.labels,
                strict,
                uni: ctx.modes.has(Mode::Uni),
                action: &action,
            };
            if let Some(target) = step.fill {
                let (entries, implicit) = rt.load_domains(item, &name);
                let mut skip = HashSet::new();
                let mut positions = vec![];
                let mut at = 0;
                for (n, d) in entries.iter().enumerate() {
                    if implicit.contains(&n) {
                        if rt.aliases.contains_key(d) {
                            return Err(error(format!(
                                "{action}: implicit domain '{d}' cannot be an alias"
                            )));
                        }
                        let Some(set) = rt.sets.get(d) else {
                            let why = if let Some((kind, _)) = rt.meta(d) {
                                format!(
                                    "implicit domain '{d}' is declared as {}, not a set",
                                    kind.name()
                                )
                            } else {
                                format!("implicit domain set '{d}' is not declared")
                            };
                            return Err(error(format!("{action}: {why}")));
                        };
                        if set.dim > 1 {
                            return Err(error(format!(
                                "{action}: implicit domain set '{d}' must be 1-dimensional, not {}-dimensional",
                                set.dim
                            )));
                        }
                        skip.insert(d.as_str());
                        if *d == target {
                            positions.push(at);
                        }
                        at += 1;
                    } else {
                        at += rt.set(d).map_or(1, |s| s.dim.max(1));
                    }
                }
                if symbol.domain.len() != at {
                    return Err(error(format!(
                        "{}: expected {} domain position(s), got {at}",
                        symbol.name,
                        symbol.domain.len()
                    )));
                }
                // The original rows are also needed by the actual symbol
                // store and by other columns that populate different sets.
                let mut set = Symbol::new(&target, Kind::Set, vec!["*".into()]);
                let mut seen = HashSet::new();
                let checks = filter.checks(&name, &skip).map_err(error)?;
                for pos in positions {
                    for (key, _) in &symbol.records {
                        if filter.accepts(&name, key, &checks).map_err(error)? {
                            let &id = key
                                .get(pos)
                                .ok_or_else(|| error(format!("Invalid index for '{name}'")))?;
                            if seen.insert(id) {
                                set.records.push((vec![id], Value::Text(String::new())));
                            }
                        }
                    }
                }
                fetched.insert(step.item, (symbol, strict, merge, replace));
                symbol = set;
                name = target;
                replace &= !inserted.contains(&name);
                if !merge && has_records(rt, &name) {
                    return Err(target_error(format!(
                        "{action}: implicit set '{name}' already has data (use $onMulti to merge or $onMultiR to replace)"
                    )));
                }
            }
            if !merge && has_records(rt, &name) {
                return Err(target_error(format!(
                    "{action}: '{name}' already has data (use $onMulti to merge or $onMultiR to replace)"
                )));
            }
            let checks = filter.checks(&name, &HashSet::new()).map_err(error)?;
            if !checks.is_empty() {
                let total = symbol.records.len();
                let mut kept = Vec::new();
                for (key, value) in symbol.records {
                    if filter.accepts(&name, &key, &checks).map_err(error)? {
                        kept.push((key, value));
                    }
                }
                let dropped = total - kept.len();
                if dropped > 0 {
                    self.messages.push(format!(
                        "{action} {name}: {dropped} record(s) outside the domain left out"
                    ));
                }
                symbol.records = kept;
            }
            if ctx.name.ends_with('r')
                && !ctx.modes.has(Mode::MultiR)
                && rt.sets.contains_key(&name)
                && has_records(rt, &name)
                && let Some(other) = rt.dependent(&name)
            {
                self.messages.push(format!(
                    "{action} {name}: this set is the domain of '{other}' and already has data. GAMS replaces it only after $onMultiR"
                ));
            }
            let mut clear = replace;
            self.singleton(rt, &name, &mut symbol, labels, &mut clear)
                .map_err(error)?;
            let eps = ctx.modes.has(Mode::Eps) && !symbol.domain.is_empty();
            for (key, value) in &mut symbol.records {
                for k in key {
                    *k = self.labels.intern(&labels[*k as usize]);
                }
                if eps {
                    match value {
                        Value::Number(x) if *x == 0. => *x = -0.,
                        Value::Fields(data) => {
                            for v in data.iter_mut().filter(|v| **v == 0.) {
                                *v = -0.;
                            }
                        }
                        _ => {}
                    }
                }
            }
            inserted.insert(name.clone());
            self.store(rt, name, symbol, clear).map_err(error)?;
        }
        Ok(())
    }
    // Decide the winner in a temporary label order. Discarded elements
    // must not enter the program's universal set.
    fn singleton(
        &self,
        rt: &Runtime<'_>,
        name: &str,
        symbol: &mut Symbol,
        file: &[String],
        replace: &mut bool,
    ) -> gdx::FileResult<()> {
        let Some(set) = rt.sets.get(name).filter(|s| s.singleton) else {
            return Ok(());
        };
        let mut order = self.labels.clone();
        let rank: Vec<Key> = symbol
            .records
            .iter()
            .map(|(key, _)| {
                key.iter()
                    .map(|&id| order.intern(&file[id as usize]))
                    .collect()
            })
            .collect();
        let mut keys: BTreeSet<_> = rank.iter().collect();
        if !*replace {
            keys.extend(set.elements.keys());
        }
        if keys.len() < 2 {
            return Ok(());
        }
        if self.ctx.modes.has(Mode::StrictSingleton) {
            return Err(format!(
                "singleton set '{name}' cannot take more than one element (see $onStrictSingleton)"
            ));
        }
        if let Some(first) = keys.first() {
            let first = rank.iter().position(|k| k == *first);
            let record = first.map(|i| symbol.records.swap_remove(i));
            symbol.records = record.into_iter().collect();
            *replace |= !symbol.records.is_empty();
        }
        Ok(())
    }
    fn store(
        &mut self,
        rt: &mut Runtime<'_>,
        name: String,
        symbol: Symbol,
        replace: bool,
    ) -> gdx::FileResult<()> {
        rt.import_declaration(&name, &symbol, replace, false)?;
        self.entries.push(Entry {
            name,
            symbol,
            replace,
        });
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn compile_order_uses_only_declared_data() {
        let folder = std::env::temp_dir().join(format!("og-compile-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let file = folder.join("transfer");
        let execute = |src: &str| {
            run(&Job {
                source: src.replace("FILE", &file.to_string_lossy()),
                options: Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            })
        };
        let v = execute(
            "set I /B,a,C/; parameter p(i) /B 2, a 4, C 6/; p(i)=99;\n$gdxout FILE\n$unload I p\n$gdxout",
        );
        assert!(v.get("state").is_some(), "{v}");
        let v = execute("set k /First/, i\n$gdxin FILE\n$load i\n sub(i) /c/, last /Last/;");
        assert_eq!(
            v["state"]["labels"],
            json!(["First", "B", "a", "C", "Last"]),
            "{v}"
        );
        assert_eq!(v["state"]["sets"]["sub"]["records"][0][0], json!(["c"]));
        let v = execute("set i\n$gdxin FILE\n$load i\n sub(i) /unknown/;");
        assert_eq!(v["error"]["line"], 4, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("Domain violation")),
            "{v}"
        );
        let v = execute(
            "set known /a/; set i; parameter p(i);\n$gdxin FILE\n$load p i\n$gdxin\n$eval total sum(i,p(i))\nscalar t /%total%/;",
        );
        assert_eq!(v["state"]["labels"], json!(["a", "B", "C"]), "{v}");
        assert_eq!(v["state"]["params"]["t"]["records"][0][1], 12.);
        for (head, notice) in [
            ("set i /b/; parameter p(i) /b 5/;", true),
            ("set i /b/; parameter p(i) /b 5/;\n$onMultiR", false),
            ("set i; parameter p(i);", false),
            ("set i /b/;", false),
        ] {
            let source = crate::source::preprocess(&Job {
                source: format!("{head}\n$gdxin {}\n$loadR i", file.to_string_lossy()),
                ..Default::default()
            })
            .unwrap();
            let text = source.log.concat();
            assert_eq!(
                text.contains("only after $onMultiR"),
                notice,
                "{head}: {text}"
            );
        }
        let v = execute("set i /b,a/;parameter p(i);\n$gdxLoad FILE p\n");
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["b"], 2.], [["a"], 4.]]),
            "{v}"
        );
        let v = execute("set i /a/;parameter p(i);\n$gdxin FILE\n$loaddc p");
        assert_eq!(v["error"]["line"], 3, "{v}");
        assert_eq!(v["error"]["kind"], "LexError");
        let v = execute("set i /a/; variable w(i) /a.l 1/;\n$gdxout FILE\n$unload w\n$gdxout");
        assert_eq!(v["error"]["line"], 3, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap()
                .contains("The content of 'w' is not known at compile time")
        );
        let v = execute("set i /a/; variable w(i) /a.l 1/; execute_unload 'FILE',w;");
        assert!(v.get("state").is_some(), "{v}");
        for mode in ["$onMulti", "$onMultiR"] {
            let v = execute(&format!(
                "variable w /m 5/;\n{mode}\n$gdxin FILE\n$load w\n$gdxin"
            ));
            assert_eq!(v["error"]["line"], 3, "{v}");
            assert_eq!(v["error"]["kind"], "EvaluationError");
            assert_eq!(
                v["error"]["message"],
                "'w' is a scalar, but the loaded symbol has 1 dimension(s)"
            );
        }
        std::fs::remove_dir_all(&folder).unwrap();
    }
}
