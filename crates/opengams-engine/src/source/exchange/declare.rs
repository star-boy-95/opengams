//! $declareAndLoad supplies declarations from file metadata. Validate every
//! token first, then feed ordinary declarations and one ordered load through
//! the parser. File descriptions can never become source instructions.
use super::{
    Directive, Kind, LoadItem, Result, Runtime, Source, Symbol, dimensions, gdx, parser, quoted,
};
use std::collections::HashMap;

fn domain(symbol: &Symbol) -> &[String] {
    if symbol.kind == Kind::Alias {
        symbol.alias_of.as_slice()
    } else {
        &symbol.domain
    }
}

/// Visit domains first while preserving file order for unrelated symbols.
/// A cycle leaves a parent unresolved and is diagnosed at the dependent.
/// The explicit stack also handles arbitrarily long chains in a data file.
fn order(symbols: &[Symbol]) -> Vec<usize> {
    let ids: HashMap<_, _> = symbols
        .iter()
        .enumerate()
        .map(|(i, s)| (s.name.to_ascii_lowercase(), i))
        .collect();
    let mut seen = vec![false; symbols.len()];
    let mut result = Vec::with_capacity(symbols.len());
    let mut pending = Vec::new();
    for start in 0..symbols.len() {
        pending.push((start, false));
        while let Some((i, done)) = pending.pop() {
            if done {
                result.push(i);
            } else if !std::mem::replace(&mut seen[i], true) {
                pending.push((i, true));
                for parent in domain(&symbols[i]).iter().rev() {
                    if let Some(&j) = ids.get(&parent.to_ascii_lowercase()) {
                        pending.push((j, false));
                    }
                }
            }
        }
    }
    result
}

fn own_domain(s: &Symbol, name: &str) -> bool {
    s.kind == Kind::Set && s.domain.len() == 1 && s.domain[0].eq_ignore_ascii_case(name)
}

fn compatible(rt: &Runtime<'_>, name: &str, s: &Symbol, roots: &HashMap<String, String>) -> bool {
    if rt.aliases.contains_key(name) {
        return false;
    }
    let Some((kind, previous)) = rt.meta(name) else {
        return true;
    };
    if kind != s.kind || dimensions(rt, name, previous).is_some_and(|n| n != s.domain.len()) {
        return false;
    }
    let own = own_domain(s, name);
    if !previous.is_empty()
        && (previous.len() != s.domain.len()
            || previous.iter().zip(&s.domain).any(|(a, b)| {
                let b = b.to_ascii_lowercase();
                let expected = if own {
                    "*"
                } else {
                    roots.get(&b).map_or_else(|| rt.root(&b), String::as_str)
                };
                rt.root(a) != expected
            }))
    {
        return false;
    }
    match kind {
        Kind::Set => rt.sets[name].singleton == (s.subtype == "singleton"),
        Kind::Variable => rt.vars[name].kind == "free" || rt.vars[name].kind == s.subtype,
        Kind::Equation => !rt.eqs[name].loaded_type || rt.eqs[name].kind == s.subtype,
        _ => true,
    }
}

fn declarations<'a>(
    src: &Source,
    ctx: &Directive<'_>,
    symbols: &'a [Symbol],
) -> Result<Vec<&'a Symbol>> {
    let program = parser::prefix(src)?;
    let mut rt = Runtime::new(&program, src, ctx.opts);
    rt.install_declarations()?;
    for s in symbols {
        if s.kind == Kind::Variable
            && !matches!(
                s.subtype.as_str(),
                "binary" | "integer" | "free" | "positive" | "negative"
            )
        {
            return Err(ctx.fail(format!(
                "Variable type {} of {} is not supported",
                quoted(&s.subtype),
                quoted(&s.name)
            )));
        }
        if !gdx::identifier(&s.name)
            || domain(s).iter().any(|d| d != "*" && !gdx::identifier(d))
            || s.kind == Kind::Alias && s.alias_of.is_none()
        {
            return Err(ctx.fail(format!(
                "$declareAndLoad: invalid name or domain of {}",
                quoted(&s.name)
            )));
        }
    }
    let mut roots = HashMap::<String, String>::new();
    let mut emit = Vec::new();
    for i in order(symbols) {
        let s = &symbols[i];
        let name = s.name.to_ascii_lowercase();
        let own = own_domain(s, &name);
        for d in domain(s) {
            let key = d.to_ascii_lowercase();
            let self_ref = key == name || (s.kind == Kind::Set && rt.root(&key) == name);
            if self_ref && !own {
                return Err(ctx.fail(format!(
                    "$declareAndLoad: unknown or circular domain {} of {}",
                    quoted(d),
                    quoted(&s.name)
                )));
            }
            let universe = rt.root(&key) == "*";
            let known = own || universe || roots.contains_key(&key) || rt.set(&key).is_some();
            if !known {
                return Err(ctx.fail(format!(
                    "$declareAndLoad: unknown or circular domain {} of {}",
                    quoted(d),
                    quoted(&s.name)
                )));
            }
        }
        if let Some(parent) = s.alias_of.as_ref().filter(|_| s.kind == Kind::Alias) {
            let key = parent.to_ascii_lowercase();
            let root = roots
                .get(&key)
                .cloned()
                .unwrap_or_else(|| rt.root(&key).to_owned());
            let known = rt.meta(&name).is_some() || rt.aliases.contains_key(&name);
            if known && rt.root(&name) != root {
                return Err(ctx.fail(format!(
                    "$declareAndLoad: incompatible alias {}",
                    quoted(&s.name)
                )));
            }
            roots.insert(name, root);
            if !known {
                emit.push(s);
            }
            continue;
        }
        if !compatible(&rt, &name, s, &roots) {
            return Err(ctx.fail(format!(
                "$declareAndLoad: incompatible declaration of {}",
                quoted(&s.name)
            )));
        }
        if s.kind == Kind::Set {
            roots.insert(name.clone(), name);
        }
        emit.push(s);
    }
    Ok(emit)
}

/// The declared symbols that a file has too, for $gdxLoadAll: "it compares
/// the list of previous declared symbols with the symbols in the specified
/// GDX file and loads all symbols that match". A set of the file may have the
/// name of an alias here, as for $load. Sets are loaded before the symbols
/// over them.
pub(super) fn known(
    src: &mut Source,
    ctx: &Directive<'_>,
    file: &mut gdx::Reader<std::fs::File>,
) -> Result<Vec<LoadItem>> {
    let program = parser::prefix(src)?;
    let mut rt = Runtime::new(&program, src, ctx.opts);
    rt.install_declarations()?;
    let root = |item: &LoadItem| rt.root(&item.target.to_ascii_lowercase()).to_owned();
    let alias = |item: &LoadItem| rt.aliases.contains_key(&item.target.to_ascii_lowercase());
    let find = |name: &str| {
        file.symbols
            .iter()
            .find(|s| s.name.eq_ignore_ascii_case(name))
    };
    let mut items = rt.symbols_in_order(true);
    // Another name of the set of all labels cannot be loaded; $load says so.
    let mut all: Vec<_> = rt.aliases.iter().filter(|(_, root)| *root == "*").collect();
    all.sort();
    items.extend(all.into_iter().map(|(name, _)| LoadItem::same(name)));
    let places: HashMap<_, _> = items
        .iter()
        .enumerate()
        .map(|(i, item)| (item.target.to_ascii_lowercase(), i))
        .collect();
    items.retain(|item| {
        // An alias in the file has no records of its own.
        find(&item.target).is_some_and(|s| !alias(item) || s.kind != Kind::Alias)
    });
    // The set under its own name counts more than one under an alias.
    items.sort_by_key(alias);
    let mut filled = HashMap::new();
    let mut twice = Vec::new();
    items.retain(|item| {
        let first = filled
            .entry(root(item))
            .or_insert_with(|| item.target.clone());
        // Something else than a set stays: loading it ends with the reason,
        // since after a type conflict GAMS gives an error too.
        if *first == item.target || find(&item.target).is_some_and(|s| s.kind != Kind::Set) {
            return true;
        }
        twice.push((first.clone(), item.target.clone(), root(item)));
        false
    });
    items.sort_by_key(|item| places.get(&root(item)).copied());
    for (first, name, root) in twice {
        let mut labels = |name: &str| {
            let set = file.load(name, &[]).map_err(|why| ctx.fail(why))?;
            Result::Ok(
                set.records
                    .into_iter()
                    .map(|(key, _)| key)
                    .collect::<Vec<_>>(),
            )
        };
        if labels(&first)? != labels(&name)? {
            src.tell(format!(
                "$gdxLoadAll: the set {name} of the file is left out, since it is an alias of {root} here, which is loaded from {first}"
            ));
        }
    }
    Ok(items)
}

pub(super) fn from_file(
    src: &mut Source,
    ctx: &Directive<'_>,
    symbols: &[Symbol],
) -> Result<Vec<LoadItem>> {
    let mut targets = Vec::new();
    for s in declarations(src, ctx, symbols)? {
        let name = &s.name;
        let text = if let Some(parent) = s.alias_of.as_ref().filter(|_| s.kind == Kind::Alias) {
            format!("Alias ({parent},{name});")
        } else {
            let kind = match s.kind {
                Kind::Set if s.subtype == "singleton" => "singleton Set".to_owned(),
                Kind::Set => "Set".to_owned(),
                Kind::Parameter if s.domain.is_empty() => "Scalar".to_owned(),
                Kind::Parameter => "Parameter".to_owned(),
                Kind::Variable => format!("{} Variable", s.subtype),
                Kind::Equation => "Equation".to_owned(),
                Kind::Alias => return Err(ctx.fail("$declareAndLoad: alias without a parent")),
            };
            let indices = if s.domain.is_empty() {
                String::new()
            } else {
                // Preserve self-domain (Set i(i)) so compile-time domain checks (domain01)
                // still validate references against i, while runtime normalizes i's own load.
                format!("({})", s.domain.join(","))
            };
            let description = s
                .description
                .replace("\r\n", "\n")
                .replace(['\r', '\n'], " ")
                .replace('"', "\"\"");
            targets.push(LoadItem::same(name));
            format!("{kind} {name}{indices} \"{description}\";")
        };
        src.check_space(ctx.line, text.len() + 1)?;
        src.emit(&text, ctx.modes);
    }
    Ok(targets)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::gdx::{Dataset, Value};
    use crate::{Job, Options, run};
    use serde_json::json;
    use std::{fs, path::Path};

    #[test]
    fn temporary_input_orders_domains_quotes_text_and_restores_the_outer_file() {
        let folder = std::env::temp_dir().join(format!("og-declare-{}", std::process::id()));
        fs::create_dir_all(&folder).unwrap();
        let write = |name: &str, symbols| {
            let dataset = Dataset {
                labels: vec!["B".into(), "a".into()],
                symbols,
                acronyms: vec![],
            };
            fs::write(folder.join(name), gdx::encode(&dataset, false).unwrap()).unwrap();
        };
        let mut i = Symbol::new("I", Kind::Set, vec!["*".into()]);
        i.records = vec![
            (vec![0], Value::Text("".into())),
            (vec![1], Value::Text("".into())),
        ];
        let mut j = Symbol::new("J", Kind::Alias, vec![]);
        j.alias_of = Some("I".into());
        let mut p = Symbol::new("P", Kind::Parameter, vec!["I".into()]);
        p.records = vec![(vec![0], Value::Number(2.)), (vec![1], Value::Number(4.))];
        p.description = "Price \"quoted\"; scalar surprise;".into();
        let mut v = Symbol::new("V", Kind::Variable, vec!["I".into()]);
        v.subtype = "positive".into();
        write("test$data.gdx", vec![p, i, j, v]);
        let mut q = Symbol::new("q", Kind::Parameter, vec![]);
        q.records = vec![(vec![], Value::Number(7.))];
        write("outer.gdx", vec![q]);
        let execute = |src: &str| {
            run(&Job {
                source: src.replace("FOLDER", &folder.to_string_lossy()),
                options: Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            })
        };
        let result = execute(
            "variable v;\n$gdxin 'FOLDER/outer'\n$declareAndLoad 'FOLDER/test$data' $if not declared p $abort missing\nscalar s;\n$load s=q\n$gdxin\ns=s+sum(j,ord(j)*p(j));",
        );
        let state = &result["state"];
        assert_eq!(
            state["params"]["s"]["records"][0][1],
            json!(17.),
            "{result}"
        );
        assert_eq!(
            state["params"]["p"]["description"],
            "Price \"quoted\"; scalar surprise;"
        );
        assert!(state["params"].get("surprise").is_none());
        assert_eq!(state["vars"]["v"]["type"], "positive");
        for (mode, count) in [("onMulti", 3), ("onMultiR", 2)] {
            let result = execute(&format!(
                "set i /c/;\n${mode}\n$declareAndLoad 'FOLDER/test$data'"
            ));
            assert_eq!(
                result["state"]["sets"]["i"]["records"]
                    .as_array()
                    .map(Vec::len),
                Some(count),
                "{result}"
            );
        }
        let result = execute("scalar p;\n$declareAndLoad 'FOLDER/test$data'");
        assert_eq!(result["error"]["line"], 2, "{result}");
        fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_set_over_itself_and_aliases_of_the_universe() {
        let folder = std::env::temp_dir().join(format!("og-declare-own-{}", std::process::id()));
        fs::create_dir_all(&folder).unwrap();
        let mut i = Symbol::new("i", Kind::Set, vec!["i".into()]);
        i.records = vec![(vec![0], Value::Text(String::new()))];
        let mut u = Symbol::new("u", Kind::Alias, vec![]);
        u.alias_of = Some("*".into());
        let mut p = Symbol::new("p", Kind::Parameter, vec!["i".into(), "u".into()]);
        p.records = vec![(vec![0, 1], Value::Number(2.))];
        let execute = |symbols, head: &str| {
            let dataset = Dataset {
                labels: vec!["a".into(), "b".into()],
                symbols,
                acronyms: vec![],
            };
            fs::write(
                folder.join("own.gdx"),
                gdx::encode(&dataset, false).unwrap(),
            )
            .unwrap();
            run(&Job {
                source: format!(
                    "{head}\n$declareAndLoad '{}'\nscalar r; r=sum((i,u),p(i,u));",
                    folder.join("own.gdx").to_string_lossy()
                ),
                options: Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            })
        };
        for (symbols, head) in [
            (vec![p.clone(), i.clone(), u.clone()], ""),
            (vec![p.clone(), i.clone()], "alias (*,u);"),
            (vec![p.clone(), i.clone(), u.clone()], "set i; alias (*,u);"),
            (
                vec![p.clone(), i.clone(), u.clone()],
                "set i(*); alias (*,u);",
            ),
            (
                vec![p.clone(), i.clone(), u.clone()],
                "set i(i); alias (*,u);",
            ),
            (vec![p.clone(), i.clone()], "alias (*,u); set i(u);"),
        ] {
            let out = execute(symbols, head);
            assert_eq!(
                out["state"]["params"]["r"]["records"][0][1],
                json!(2.),
                "{head}: {out}"
            );
        }
        // Multi-hop alias of the universe (Alias(*, u), Alias(u, v)) and singleton self-domain.
        let mut v = Symbol::new("v", Kind::Alias, vec![]);
        v.alias_of = Some("u".into());
        let mut s = Symbol::new("s", Kind::Set, vec!["s".into()]);
        s.subtype = "singleton".into();
        s.records = vec![(vec![0], Value::Text(String::new()))];
        let mut q = Symbol::new("q", Kind::Parameter, vec!["s".into(), "v".into()]);
        q.records = vec![(vec![0, 1], Value::Number(5.))];
        let dataset = Dataset {
            labels: vec!["a".into(), "b".into()],
            symbols: vec![u.clone(), v, q, s],
            acronyms: vec![],
        };
        fs::write(
            folder.join("hop.gdx"),
            gdx::encode(&dataset, false).unwrap(),
        )
        .unwrap();
        let out = run(&Job {
            source: format!(
                "$declareAndLoad '{}'\nscalar r; r=sum((s,v),q(s,v));",
                folder.join("hop.gdx").to_string_lossy()
            ),
            options: Options {
                io_root: Some(folder.canonicalize().unwrap()),
                ..Default::default()
            },
        });
        assert_eq!(
            out["state"]["params"]["r"]["records"][0][1],
            json!(5.),
            "{out}"
        );

        // Preserving self-domain `Set i(i)` keeps domain-violation checks (170/171) intact.
        let own_only = Dataset {
            labels: vec!["a".into()],
            symbols: vec![i.clone()],
            acronyms: vec![],
        };
        fs::write(
            folder.join("self_only.gdx"),
            gdx::encode(&own_only, false).unwrap(),
        )
        .unwrap();
        for head in ["", "set i;"] {
            for body in [
                "set j /j1/; parameter q(j); q('j1')$i('j1') = 1;",
                "set j /j1/; parameter q(j); q(j)$i(j) = 1;",
            ] {
                let err = run(&Job {
                    source: format!(
                        "{head}\n$declareAndLoad '{}'\n{body}",
                        folder.join("self_only.gdx").to_string_lossy()
                    ),
                    options: Options {
                        io_root: Some(folder.canonicalize().unwrap()),
                        ..Default::default()
                    },
                });
                assert!(
                    err["error"]["message"]
                        .as_str()
                        .is_some_and(|m| m.contains("Domain violation") || m.contains("not in")),
                    "{head} | {body}: {err}"
                );
            }
        }

        // Previously declared incompatible domain and circular self-domains must still fail.
        let incompatible = execute(
            vec![p.clone(), i.clone(), u.clone()],
            "set k /a/; set i(k);",
        );
        assert!(
            incompatible["error"]["message"]
                .as_str()
                .is_some_and(|m| m.contains("incompatible declaration")),
            "{incompatible}"
        );
        for (bad_symbols, head) in [
            (
                vec![
                    Symbol::new("j", Kind::Set, vec!["*".into()]),
                    Symbol::new("i", Kind::Set, vec!["i".into(), "j".into()]),
                ],
                "set i;",
            ),
            (
                vec![Symbol::new("i", Kind::Set, vec!["a".into()])],
                "set i; alias(i, a);",
            ),
        ] {
            let dataset = Dataset {
                labels: vec!["a".into()],
                symbols: bad_symbols,
                acronyms: vec![],
            };
            fs::write(
                folder.join("bad.gdx"),
                gdx::encode(&dataset, false).unwrap(),
            )
            .unwrap();
            let err = run(&Job {
                source: format!(
                    "{head}\n$declareAndLoad '{}'",
                    folder.join("bad.gdx").to_string_lossy()
                ),
                options: Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            });
            assert!(
                err["error"]["message"]
                    .as_str()
                    .is_some_and(|m| m.contains("circular domain")),
                "{head}: {err}"
            );
        }
        fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn reject_invalid_metadata_before_emitting_any_source() {
        let opts = Options::default();
        let ctx = Directive {
            name: "declareandload",
            line: 4,
            modes: Default::default(),
            parent: Path::new("."),
            opts: &opts,
        };
        let set = |name: &str, domain: &str| Symbol::new(name, Kind::Set, vec![domain.into()]);
        let mut var = Symbol::new("v", Kind::Variable, vec![]);
        var.subtype = "positive; set wrong;".into();
        let mut self_alias = Symbol::new("i", Kind::Alias, vec![]);
        self_alias.alias_of = Some("i".into());
        for (symbols, message) in [
            (vec![set("i", "*"), set("x;execute", "i")], "invalid name"),
            (vec![set("i", "*"), set("x", "i);")], "invalid name"),
            (vec![set("i", "j"), set("j", "i")], "circular domain"),
            (vec![self_alias], "circular domain"),
            (vec![var], "not supported"),
        ] {
            let mut source = Source::default();
            let err = from_file(&mut source, &ctx, &symbols).unwrap_err();
            assert!(err.message.contains(message), "{err:?}");
            assert_eq!(err.line, 4);
            assert!(source.text.is_empty());
        }
    }
}
