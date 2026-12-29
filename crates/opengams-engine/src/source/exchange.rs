//! Compile-time data are stored once at the position of each directive.
//! Parser passes, including those for $eval, replay these loads without
//! consulting the filesystem or executing any ordinary assignments.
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
    fn open(&self, filename: &str) -> Result<Input> {
        let name = if self.name == "gdxload" {
            "gdxLoad"
        } else {
            "gdxin"
        };
        let path =
            files::find_with_extension(filename, self.parent, None, self.opts, false, ".gdx")
                .ok_or_else(|| self.fail(format!("${name} file not found: {filename}")))?;
        let filename = path.to_string_lossy().to_string();
        let mut f =
            File::open(&path).map_err(|why| self.fail(format!("Cannot read {filename}: {why}")))?;
        use std::io::{Read, Seek};
        let mut head = [0; 64];
        let n = f
            .read(&mut head)
            .map_err(|why| self.fail(why.to_string()))?;
        if head[..n].first() != Some(&2) {
            if String::from_utf8_lossy(&head[..n])
                .trim_start_matches('\u{feff}')
                .trim_start()
                .starts_with('{')
            {
                return Err(Diagnostic::gap(self.line, "OGDX JSON input"));
            }
            return Err(self.fail(format!("{filename} is neither a GDX nor an OGDX JSON file")));
        }
        f.rewind().map_err(|why| self.fail(why.to_string()))?;
        let file = Reader::new(f).map_err(|why| self.fail(naming(why, &filename)))?;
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
            let bytes = gdx::encode(&dataset, compress)
                .map_err(|why| Diagnostic::lex(line, 1, naming(why, &filename)))?;
            files::output(&filename, opts)
                .and_then(|path| files::atomic_write(&path, &bytes))
                .map_err(|why| {
                    Diagnostic::lex(line, 1, format!("cannot write GDX file {filename}: {why}"))
                })?;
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
                if name == "gdxload" { "gdxLoad" } else { name }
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
                    self.output = Some((extension(file), Dataset::default()));
                }
            }
            return Ok(tail);
        }
        let (body, tail) = if matches!(name, "gdxload" | "clear") {
            rest.split_at(rest.find('$').unwrap_or(rest.len()))
        } else {
            (rest, "")
        };
        let mut temporary;
        let (input, body) = if name == "gdxload" {
            let (file, items) = word(body);
            if file.is_empty() {
                return Err(ctx.fail("$gdxLoad needs a file name"));
            }
            temporary = ctx.open(file)?;
            ctx.name = "load";
            (Some(&mut temporary), items)
        } else {
            (self.input.as_mut(), body)
        };
        if name == "unload" && self.output.is_none() {
            return Err(ctx.fail("$unload without an open GDX file (use $gdxout first)"));
        }
        if name != "unload" && name != "clear" && input.is_none() {
            return Err(ctx.fail(format!(
                "${name} without an open GDX file (use $gdxin first)"
            )));
        }
        let items = parser::load_items(source, body, ctx.name, ctx.line)?;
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
                for stmt in &p.statements {
                    if let Statement::Define(e) = stmt
                        && let Some(f) = runtime.eqs.get_mut(&e.head.name)
                    {
                        f.set_type(e.relation);
                    }
                }
                let mut data = runtime
                    .export(&items, ctx.modes.enabled("epstozero"), true)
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
            protect_dependents: ctx.name.ends_with('r') && !ctx.modes.enabled("multir"),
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
                let mut symbol = Symbol::new(&name, kind, domain.to_vec());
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
        source.log.extend(messages);
        source.batches.push(batch);
        Ok(tail)
    }
}

enum Records<'a> {
    File(&'a mut Input),
    Host(&'a mut Reply),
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
    let mut labels = p.labels.clone();
    let mut batch = Batch {
        line: block.line,
        base: labels.spelling.len(),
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
    load.read(&mut rt, Records::Host(&mut data), &items)?;
    batch.labels = labels.spelling.split_off(batch.base);
    source.log.extend(messages);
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
    } else {
        runtime
            .field(name)
            .and_then(|f| (f.scalar || has_records(runtime, name)).then_some(0))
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
            action.ends_with('r') || !action.ends_with('m') && ctx.modes.enabled("multir");
        let merge = replace || action.ends_with('m') || ctx.modes.enabled("multi");
        let strict = action.starts_with("loaddc") || !ctx.modes.enabled("filtered");
        let filename = match &input {
            Records::File(f) => Some(f.filename.clone()),
            Records::Host(_) => None,
        };
        let error = |msg: String| {
            ctx.fail(match &filename {
                Some(path) => naming(msg, path),
                None => msg,
            })
        };
        let action = if filename.is_some() {
            format!("${action}")
        } else {
            action.to_owned()
        };
        let mut inserted = HashSet::new();
        for item in rt.ordered_items(items) {
            let name = rt.root(&item.target.to_ascii_lowercase()).to_owned();
            let (kind, domain) = rt.meta(&name).ok_or_else(|| {
                error(format!(
                    "{} is not a declared set, parameter, variable or equation",
                    quoted(&item.target)
                ))
            })?;
            let dim = dimensions(rt, &name, domain);
            let (mut symbol, labels, strict, merge, replace) = match &mut input {
                Records::File(f) => (
                    f.file
                        .select(item, kind, dim, &rt.program.acronyms)
                        .map_err(error)?,
                    &f.file.labels,
                    strict,
                    merge,
                    replace,
                ),
                Records::Host(reply) => {
                    let w = reply.take(item, kind, dim).map_err(error)?;
                    (
                        w.symbol,
                        &reply.labels,
                        w.strict.unwrap_or(strict),
                        w.replace.is_some() || merge,
                        w.replace.unwrap_or(replace),
                    )
                }
            };
            if !merge && has_records(rt, &name) {
                return Err(ctx.fail(format!("{action}: '{name}' already has data (use $onMulti to merge or $onMultiR to replace)")));
            }
            let implicit = if item.domain.is_empty() {
                rt.program
                    .statements
                    .iter()
                    .filter_map(|s| {
                        if let Statement::Declare(v) = s {
                            v.iter().find(|d| d.name == name)
                        } else {
                            None
                        }
                    })
                    .next_back()
                    .map_or(&[][..], |d| d.implicit.as_slice())
            } else {
                item.implicit.as_slice()
            };
            let entries = if item.domain.is_empty() {
                domain
            } else {
                &item.domain
            };
            let mut fill = Vec::<(String, Vec<usize>)>::new();
            if !implicit.is_empty() {
                let mut at = 0;
                for (n, d) in entries.iter().enumerate() {
                    if implicit.contains(&n) {
                        if rt.aliases.contains_key(d) {
                            return Err(ctx.fail(format!(
                                "{action}: implicit domain '{d}' cannot be an alias"
                            )));
                        }
                        let Some(set) = rt.sets.get(d) else {
                            return Err(ctx.fail(format!(
                                "{action}: implicit domain set '{d}' is not declared"
                            )));
                        };
                        if set.dim > 1 {
                            return Err(ctx.fail(format!("{action}: implicit domain set '{d}' must be 1-dimensional, not {}-dimensional",set.dim)));
                        }
                        if let Some((_, positions)) = fill.iter_mut().find(|(k, _)| k == d) {
                            positions.push(at);
                        } else {
                            fill.push((d.clone(), vec![at]));
                        }
                        at += 1;
                    } else {
                        at += rt.set(d).map_or(1, |s| s.dim.max(1));
                    }
                }
                if at != symbol.domain.len() {
                    return Err(error(format!(
                        "{}: expected {} domain position(s), got {at}",
                        symbol.name,
                        symbol.domain.len()
                    )));
                }
            }

            // Reject or skip bad tuples before interning any new labels.
            let mut checks = Vec::new();
            let mut start = 0;
            if !ctx.modes.enabled("uni") {
                for d in domain {
                    let root = rt.root(d);
                    let end = start + rt.sets.get(root).map_or(1, |s| s.dim.max(1));
                    if root != "*" && !fill.iter().any(|(k, _)| k == root) {
                        let set=rt.sets.get(root).ok_or_else(||ctx.fail(format!("{action}: the elements of '{d}', the domain of '{name}', are not known")))?;
                        checks.push((start, end, set));
                    }
                    start = end;
                }
            }
            if !checks.is_empty() {
                let mut kept = Vec::new();
                let mut dropped = 0;
                'record: for (k, v) in symbol.records {
                    for &(start, end, set) in &checks {
                        let part = k
                            .get(start..end)
                            .ok_or_else(|| error(format!("Invalid index for '{name}'")))?;
                        let ids: Option<Key> = part
                            .iter()
                            .map(|&n| self.labels.find(&labels[n as usize]))
                            .collect();
                        if !ids.is_some_and(|ids| set.elements.contains_key(&ids)) {
                            if strict {
                                let spell = |k: &[u32]| {
                                    quoted(
                                        &k.iter()
                                            .map(|&i| labels[i as usize].as_str())
                                            .collect::<Vec<_>>()
                                            .join("."),
                                    )
                                };
                                return Err(error(format!(
                                    "Domain violation loading '{name}': {} (element {} in position {} is not in the domain)",
                                    spell(&k),
                                    spell(part),
                                    start + 1
                                )));
                            }
                            dropped += 1;
                            continue 'record;
                        }
                    }
                    kept.push((k, v));
                }
                if dropped > 0 {
                    self.messages.push(format!(
                        "{action} {name}: {dropped} record(s) outside the domain left out"
                    ));
                }
                symbol.records = kept;
            }
            for (target, positions) in fill {
                if !merge && has_records(rt, &target) {
                    return Err(ctx.fail(format!("{action}: implicit set '{target}' already has data (use $onMulti to merge or $onMultiR to replace)")));
                }
                let mut set = Symbol::new(&target, Kind::Set, vec!["*".into()]);
                let mut seen = HashSet::new();
                for (k, _) in &symbol.records {
                    for &n in &positions {
                        if seen.insert(k[n]) {
                            set.records.push((vec![k[n]], Value::Text(String::new())));
                        }
                    }
                }
                let mut clear = replace && inserted.insert(target.clone());
                self.singleton(rt, &target, &mut set, labels, &mut clear)
                    .map_err(error)?;
                for (k, _) in &mut set.records {
                    k[0] = self.labels.intern(&labels[k[0] as usize]);
                }
                self.store(rt, target.clone(), set, clear);
                if rt.sets.get(&target).is_some_and(|s| s.singleton) && !ctx.modes.enabled("uni") {
                    let set = &rt.sets[&target];
                    let mut kept = Vec::new();
                    'record: for (k, v) in symbol.records {
                        for &at in &positions {
                            let label = &labels[k[at] as usize];
                            if self
                                .labels
                                .find(label)
                                .is_none_or(|id| !set.elements.contains_key(&[id][..]))
                            {
                                if strict {
                                    let key = k
                                        .iter()
                                        .map(|&i| labels[i as usize].as_str())
                                        .collect::<Vec<_>>()
                                        .join(".");
                                    return Err(error(format!(
                                        "Domain violation loading '{name}': {} (element {} in position {} is not in the domain)",
                                        quoted(&key),
                                        quoted(label),
                                        at + 1
                                    )));
                                }
                                continue 'record;
                            }
                        }
                        kept.push((k, v));
                    }
                    symbol.records = kept;
                }
            }
            let mut clear = replace;
            self.singleton(rt, &name, &mut symbol, labels, &mut clear)
                .map_err(error)?;
            let eps = ctx.modes.enabled("eps") && !symbol.domain.is_empty();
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
            self.store(rt, name, symbol, clear);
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
        if self.ctx.modes.enabled("strictsingleton") {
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
    fn store(&mut self, rt: &mut Runtime<'_>, name: String, symbol: Symbol, replace: bool) {
        rt.import(&name, &symbol, replace, false);
        self.entries.push(Entry {
            name,
            symbol,
            replace,
        });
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
        let v = execute(
            "set known /a/; set i; parameter p(i);\n$gdxin FILE\n$load p i\n$gdxin\n$eval total sum(i,p(i))\nscalar t /%total%/;",
        );
        assert_eq!(v["state"]["labels"], json!(["a", "B", "C"]), "{v}");
        assert_eq!(v["state"]["params"]["t"]["records"][0][1], 12.);
        let v = execute("set i /b,a/;parameter p(i);\n$gdxLoad FILE p\n");
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["b"], 2.], [["a"], 4.]]),
            "{v}"
        );
        let v = execute("set i /a/;parameter p(i);\n$gdxin FILE\n$loaddc p");
        assert_eq!(v["error"]["line"], 3, "{v}");
        assert_eq!(v["error"]["kind"], "LexError");
        std::fs::remove_dir_all(&folder).unwrap();
    }
}
