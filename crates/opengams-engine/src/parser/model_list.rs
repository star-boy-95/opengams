//! Model lists use their own slash-block grammar. In particular `-e`
//! removes an equation, while `-e.x` adds a flipped match.
use crate::ast::ModelEntry;
use crate::error::{Diagnostic, Result, quoted};

fn name(input: &str) -> Option<(&str, &str)> {
    let s = input.trim_start();
    if !s.starts_with(|c: char| c.is_alphabetic() || c == '_') {
        return None;
    }
    let end = s
        .find(|c: char| !c.is_alphanumeric() && c != '_')
        .unwrap_or(s.len());
    Some(s.split_at(end))
}

fn group(input: &str) -> Option<(&str, &str)> {
    let (body, rest) = input.trim_start().strip_prefix('(')?.split_once(')')?;
    (!body.contains('(')).then_some((body, rest))
}

fn pair(input: &str) -> Option<(&str, &str)> {
    let s = input.trim_start();
    if let Some(tail) = s.strip_prefix(':') {
        name(tail).or_else(|| group(tail))
    } else {
        name(s.strip_prefix('.')?)
    }
}

fn flipped(input: &str) -> Option<(&str, &str, &str)> {
    let s = input.strip_prefix('+').unwrap_or(input).trim_start();
    let outer = s.strip_prefix('(');
    let s = outer.unwrap_or(s).trim_start().strip_prefix('-')?;
    let (equation, s) = name(s)?;
    let (variables, mut rest) = pair(s)?;
    if outer.is_some() {
        rest = rest.trim_start().strip_prefix(')')?;
    }
    Some((equation, variables, rest))
}

fn alternatives(text: &str, line: usize) -> Result<Vec<String>> {
    text.split('|').map(|word| {
        let word = word.trim();
        if !word.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
            || !word.chars().all(|c| c.is_alphanumeric() || c == '_')
        {
            return Err(Diagnostic::parse(line, 0, format!(
                "Expected names separated by '|' in the match of a Model declaration, got {}", quoted(text)
            )));
        }
        Ok(word.to_ascii_lowercase())
    }).collect()
}

pub(super) fn parse(mut raw: &str, line: usize) -> Result<Vec<ModelEntry>> {
    let mut entries = Vec::new();
    loop {
        raw = raw.trim_start_matches(|c: char| c.is_whitespace() || c == ',');
        if raw.is_empty() {
            break;
        }
        if let Some((eq, vars, rest)) = flipped(raw) {
            entries.push(ModelEntry {
                symbol: eq.to_ascii_lowercase(),
                negative: true,
                variables: alternatives(vars, line)?,
            });
            raw = rest;
            continue;
        }
        let negative = raw.starts_with('-');
        if negative || raw.starts_with('+') {
            let (sign, tail) = raw.split_at(1);
            raw = tail.trim_start();
            if raw.is_empty() {
                return Err(Diagnostic::parse(
                    line,
                    0,
                    format!("Expected equation name after '{sign}' in Model declaration"),
                ));
            }
        }
        if let Some((equations, tail)) = group(raw)
            && let Some((var, rest)) = tail.trim_start().strip_prefix(':').and_then(name)
        {
            for symbol in alternatives(equations, line)? {
                entries.push(ModelEntry {
                    symbol,
                    negative,
                    variables: vec![var.to_ascii_lowercase()],
                });
            }
            raw = rest;
            continue;
        }
        if group(raw).is_some_and(|(_, tail)| tail.trim_start().starts_with(':')) {
            return Err(Diagnostic::parse(
                line,
                0,
                "A list of equations matched with a list of variables, as in (e1,e2):(x1,x2), is not supported in a Model statement. Write e.x for every pair, or the names of the equations alone: equality rows without a match are matched with the free variables that are left",
            ));
        }
        let Some((eq, tail)) = name(raw) else {
            let first = &raw[..raw.chars().next().unwrap().len_utf8()];
            return Err(Diagnostic::parse(
                line,
                0,
                format!("Unexpected token {} in Model equation list", quoted(first)),
            ));
        };
        let symbol = eq.to_ascii_lowercase();
        raw = tail;
        let mut variables = Vec::new();
        if let Some((vars, rest)) = pair(tail) {
            if symbol == "all" {
                return Err(Diagnostic::parse(
                    line,
                    0,
                    "Cannot match 'all' with a variable in Model declaration",
                ));
            }
            variables = alternatives(vars, line)?;
            raw = rest;
        }
        if negative && symbol == "all" {
            return Err(Diagnostic::parse(
                line,
                0,
                "Cannot exclude 'all' in Model declaration",
            ));
        }
        entries.push(ModelEntry {
            symbol,
            negative,
            variables,
        });
    }
    if entries.is_empty() {
        entries.push(ModelEntry {
            symbol: "all".into(),
            negative: false,
            variables: vec![],
        });
    } else if entries
        .iter()
        .all(|entry| entry.negative && entry.variables.is_empty())
    {
        return Err(Diagnostic::parse(
            line,
            0,
            "Model declaration excludes equations without specifying base equations (e.g. 'all - eq')",
        ));
    }
    Ok(entries)
}
