//! Evaluate a preprocessor condition without walking an unselected branch.
use super::{Source, Variables, directive, listed, word};
use crate::Options;
use crate::ast::{Control, Setting, Statement, SymbolKind};
use crate::error::{Diagnostic, Result, quoted};
use std::path::Path;

pub(super) const BRANCHES: &str = "ifthen ifthene iftheni elseif elseifi elseife else endif";

#[derive(Debug)]
pub(super) struct Branch {
    pub tag: String,
    pub line: usize,
    pub active: bool,
    pub taken: bool,
    pub has_else: bool,
}

fn relation(s: &str) -> Option<(&str, &str)> {
    ["==", "<>", "!=", "="]
        .into_iter()
        .find_map(|op| s.strip_prefix(op).map(|t| (op, t.trim_start())))
}
fn operand(s: &str, line: usize) -> Result<(&str, &str)> {
    if s.starts_with(['\'', '"']) {
        let Some(n) = s[1..].find(s.as_bytes()[0] as char) else {
            return Err(Diagnostic::lex(
                line,
                1,
                format!("Unterminated string in condition: {}", quoted(s)),
            ));
        };
        return Ok((&s[1..n + 1], s[n + 2..].trim_start()));
    }
    let at = s
        .char_indices()
        .find(|&(n, c)| c.is_whitespace() || relation(&s[n..]).is_some())
        .map_or(s.len(), |(n, _)| n);
    Ok((&s[..at], s[at..].trim_start()))
}
fn compare(text: &str, line: usize, fold: bool) -> Result<(bool, &str)> {
    let (a, t) = operand(text, line)?;
    if let Some((op, t)) = relation(t) {
        let (b, rest) = if directive(t).is_some() {
            ("", t)
        } else {
            operand(t, line)?
        };
        let same = if fold {
            a.to_lowercase() == b.to_lowercase()
        } else {
            a == b
        };
        return Ok((same == op.starts_with('='), rest));
    }
    if !text.starts_with(['\'', '"']) {
        return Err(Diagnostic::lex(
            line,
            1,
            format!("Invalid condition: {}", quoted(text.trim())),
        ));
    }
    Ok((a.is_empty(), t))
}

/// The scanner marks a syntactic write even if the statement never
/// runs. Execute_load and option lists have this effect only as top-level
/// statements. Entering a loop does not change the outer keyword.
fn writes(stmt: &Statement, name: &str, top: bool) -> bool {
    let nested = |body: &[Statement]| body.iter().any(|s| writes(s, name, false));
    match stmt {
        Statement::Assign{target,..}=>target.name==name,
        Statement::Control(_,Control::If{branches,otherwise})=>{
            branches.iter().any(|(_,b)|nested(b)) || nested(otherwise)
        }
        Statement::Control(_,Control::Iterate(_,body))=>nested(body),
        Statement::Exchange(e) if top && matches!(e.action.as_str(),"load"|"loaddc")=>
            e.items.iter().any(|item|item.target.eq_ignore_ascii_case(name)||item.source.eq_ignore_ascii_case(name)),
        Statement::Options(_,items) if top=>items.iter().any(|(key,value)| {
            key==name || matches!(value,Setting::Text(s) if s.split('.').next().is_some_and(|s|s.eq_ignore_ascii_case(name)))
        }),
        _=>false,
    }
}

/// Resolve symbol predicates from the same declaration parser as ordinary
/// statements. Executable assignments count as definitions, never as data.
fn symbol(source: &Source, key: &str, name: &str) -> Result<Option<usize>> {
    let p = crate::parser::prefix(source)?;
    if matches!(key, "acrtype" | "declared") && p.acronyms.iter().any(|a| a == name) {
        return Ok(Some(0));
    }
    if matches!(key, "filtype" | "declared") && p.files.contains(name) {
        return Ok(Some(0));
    }
    if key == "uelexist" {
        return Ok(p.labels.find(name).map(|_| 0));
    }
    let mut resolved = name;
    for stmt in p.statements.iter().rev() {
        if let Statement::Alias(_, groups) = stmt {
            for group in groups {
                if group.iter().any(|a| a == resolved)
                    && let Some(base) = group.first()
                {
                    resolved = base;
                }
            }
        }
    }
    let mut declared = None;
    for stmt in &p.statements {
        match stmt {
            Statement::Compile(_, id) if key == "defined" => {
                if let Some(entry) = source.batches[*id]
                    .entries
                    .iter()
                    .find(|e| e.name == resolved)
                {
                    return Ok(Some(entry.symbol.domain.len()));
                }
            }
            Statement::Declare(items) => {
                for item in items.iter().filter(|d| d.name == resolved) {
                    declared = Some(item.domain.len());
                    let found = match key {
                        "declared" | "dimension" => true,
                        "defined" => item.data.is_some(),
                        "settype" => item.kind == SymbolKind::Set,
                        "partype" => item.kind == SymbolKind::Param,
                        "vartype" => item.kind == SymbolKind::Var,
                        "equtype" => item.kind == SymbolKind::Eq,
                        _ => false,
                    };
                    if found {
                        return Ok(Some(item.domain.len()));
                    }
                }
            }
            Statement::Models(items)
                if matches!(key, "declared" | "modtype" | "defined")
                    && items
                        .iter()
                        .any(|m| m.name == resolved && (key != "defined" || m.data.is_some())) =>
            {
                return Ok(Some(0));
            }
            Statement::Define(e) if key == "defined" && e.head.name == resolved => {
                return Ok(Some(e.head.args.len()));
            }
            _ if key == "defined" && declared.is_some() && writes(stmt, resolved, true) => {
                return Ok(declared);
            }
            _ => {}
        }
    }
    Ok(None)
}

pub(super) struct Context<'a> {
    pub vars: &'a Variables,
    pub source: &'a Source,
    pub opts: &'a Options,
    pub path: &'a Path,
    pub line: usize,
}

impl Context<'_> {
    pub fn test<'a>(&self, text: &'a str, variant: &str) -> Result<(bool, &'a str)> {
        let text = text.trim_start();
        let negate = text.get(..3).is_some_and(|s| s.eq_ignore_ascii_case("not"))
            && text[3..]
                .starts_with(|c: char| c.is_whitespace() || matches!(c, '(' | '"' | '\'' | '%'));
        let body = if negate { text[3..].trim_start() } else { text };
        let (w, t) = word(body);
        let pred = w.to_ascii_lowercase();
        let is_word = !w.is_empty()
            && w.bytes().all(|c| c.is_ascii_alphabetic())
            && !body.starts_with(['\'', '"'])
            && relation(t).is_none();
        let (value, rest) = if is_word
            && (variant != "e"
                || listed(
                    "set setlocal setglobal setenv errorfree errorlevel defined declared dimension modtype partype equtype vartype settype mactype filtype acrtype gamsversion uelexist exist dexist",
                    &pred,
                )) {
            self.predicate(&pred, t)?
        } else if variant == "e" {
            let quoted_expr = body.starts_with(['\'', '"']) && !t.starts_with(['<', '>', '=', '!']);
            let expr = if quoted_expr {
                w
            } else {
                body.split_once('$').map_or(body, |(v, _)| v)
            };
            let (v, pos) = crate::parser::compile_value(expr, self.line, self.source, true)?;
            if v.is_nan() {
                return Err(Diagnostic::lex(
                    self.line,
                    1,
                    format!(
                        "The value of the condition {} is undefined",
                        quoted(body.trim())
                    ),
                ));
            }
            if quoted_expr && !expr[pos..].trim().is_empty() {
                return Err(Diagnostic::lex(
                    self.line,
                    1,
                    format!(
                        "Invalid compile-time expression {}",
                        body[..body.len() - t.len()].trim()
                    ),
                ));
            }
            (
                v != 0.,
                if quoted_expr {
                    t
                } else {
                    body[pos..].trim_start()
                },
            )
        } else {
            compare(body, self.line, variant == "i")?
        };
        Ok((negate != value, rest))
    }

    fn predicate<'a>(&self, name: &str, text: &'a str) -> Result<(bool, &'a str)> {
        if name == "errorfree" {
            return Ok((true, text));
        }
        let (arg, mut rest) = word(text);
        let fail = |msg: String| Diagnostic::lex(self.line, 1, msg);
        if arg.is_empty() {
            return Err(fail(format!(
                "Condition {} needs an argument",
                quoted(name)
            )));
        }
        let key = arg.to_lowercase();
        let value = match name {
            "set" => {
                let value = self.vars.get(&key);
                if let Some(value) = value.filter(|_| !self.vars.local.contains_key(&key)) {
                    self.vars.note(&key, value);
                }
                value.is_some()
            }
            "setlocal" => self.vars.local.contains_key(&key),
            // Also where another $set hides it.
            "setglobal" => {
                let value = self.vars.global.get(&key);
                if let Some(value) = value {
                    self.vars.note(&key, value);
                }
                value.is_some()
            }
            "setenv" => self.vars.environment(arg, self.line)?.is_some(),
            "declared" if self.vars.macros.contains_key(&key) => true,
            "defined" | "declared" | "settype" | "partype" | "vartype" | "equtype" | "modtype"
            | "filtype" | "acrtype" | "uelexist" => symbol(self.source, name, &key)?.is_some(),
            "mactype" => self.vars.macros.contains_key(&key),
            "dimension" => {
                let (s, r) = word(rest);
                rest = r;
                let dim = symbol(self.source, name, &s.to_lowercase())?;
                if dim.is_none() || arg.len() > 2 || !arg.bytes().all(|c| c.is_ascii_digit()) {
                    return Err(fail(
                        "Condition 'dimension' needs a number and a declared symbol".into(),
                    ));
                }
                dim == arg.parse().ok()
            }
            "gamsversion" | "errorlevel" => {
                if arg.len() > 9 || !arg.bytes().all(|c| c.is_ascii_digit()) {
                    return Err(fail(format!("{name} needs a number, got {}", quoted(arg))));
                }
                let n = arg.parse::<u32>().unwrap_or_default();
                if name == "gamsversion" {
                    n <= 552
                } else {
                    self.source.errorlevel >= n as i32
                }
            }
            "exist" | "dexist" => {
                if !self.opts.allow_file_io {
                    return Err(fail(format!(
                        "$if {name} is disabled in restricted/Studio mode"
                    )));
                }
                super::files::find(arg, self.path, None, self.opts, name == "dexist").is_some()
            }
            _ => return Err(fail(format!("Unsupported condition {}", quoted(name)))),
        };
        Ok((value, rest))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn definitions_track_unexecuted_writes_and_load_targets() {
        for (stmt, defined) in [
            ("execute_load$0 'missing', p;", true),
            ("execute_loaddc$0 'missing', p;", true),
            ("execute_loadpoint$0 'missing', p;", false),
            ("if(0,p=4);", true),
            ("if(0,execute_load 'missing',p;);", false),
            ("option kill=p;", true),
        ] {
            let v = crate::run(&crate::Job {
                source: format!("scalar p;\n{stmt}\n$if defined p scalar y/1/;"),
                ..Default::default()
            });
            assert!(v["state"].is_object(), "{v}");
            assert_eq!(
                v["state"]["params"].get("y").is_some(),
                defined,
                "{stmt}: {v}"
            );
        }
    }
    #[test]
    fn compares_quoted_and_empty_strings() {
        assert_eq!(
            compare("'A b' == 'a B' yes", 1, true).unwrap(),
            (true, "yes")
        );
        assert_eq!(compare("a<>b foo", 1, false).unwrap(), (true, "foo"));
        assert_eq!(
            compare("'' $abort missing", 1, false).unwrap(),
            (true, "$abort missing")
        );
        assert_eq!(
            compare("a== $log empty", 1, false).unwrap(),
            (false, "$log empty")
        );
    }
}
