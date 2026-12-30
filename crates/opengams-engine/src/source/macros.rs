//! Textual GAMS macros. Arguments are sliced from the original call and
//! substituted simultaneously. Rescan the replacement before continuing.
use super::unquote;
use crate::error::{Diagnostic, Result, quoted};
use std::collections::HashMap;

#[derive(Debug, PartialEq, Eq)]
pub(super) struct Macro {
    params: Option<Vec<String>>,
    body: String,
}

fn name(s: &str) -> bool {
    s.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
        && s.chars().all(|c| c.is_alphanumeric() || c == '_')
}

fn token(text: &str, quote: bool) -> &str {
    let Some(c) = text.chars().next() else {
        return "";
    };
    if quote
        && matches!(c, '\'' | '"')
        && let Some(n) = text[1..].find(c)
    {
        return &text[..n + 2];
    }
    if c.is_ascii_alphanumeric() || c == '_' {
        let number = c.is_ascii_digit();
        return &text[..text
            .find(|x: char| !(x.is_alphanumeric() || x == '_' || number && x == '.'))
            .unwrap_or(text.len())];
    }
    &text[..c.len_utf8()]
}
impl Macro {
    pub fn parse(text: &str, line: usize) -> Result<(&str, Self)> {
        let bad = || {
            Diagnostic::lex(
                line,
                1,
                format!("Invalid $macro definition: {}", quoted(text.trim())),
            )
        };
        let key = token(text, true);
        if !name(key) {
            return Err(bad());
        }
        let mut tail = &text[key.len()..];
        let mut params = None;
        if let Some(after) = tail.strip_prefix('(') {
            let (names, rest) = after.split_once(')').ok_or_else(bad)?;
            if names.contains('(') {
                return Err(bad());
            }
            let args = names
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_lowercase)
                .collect::<Vec<_>>();
            if !args.iter().all(|s| name(s)) {
                return Err(Diagnostic::lex(
                    line,
                    1,
                    format!("Invalid $macro parameter list ({names})"),
                ));
            }
            params = Some(args);
            tail = rest;
        }
        if !tail.is_empty() && !tail.starts_with(char::is_whitespace) {
            return Err(bad());
        }
        Ok((
            key,
            Self {
                params,
                body: tail.trim().into(),
            },
        ))
    }

    fn args<'a>(
        &self,
        label: &str,
        text: &'a str,
        line: usize,
    ) -> Result<Option<(Vec<&'a str>, usize)>> {
        let Some(params) = &self.params else {
            return Ok(Some((vec![], 0)));
        };
        let Some(mut tail) = text.trim_start().strip_prefix('(') else {
            return Ok(None);
        };
        let mut begin = tail;
        let mut depth = 1;
        let mut args = Vec::new();
        loop {
            let part = token(tail, true);
            match part {
                "" => {
                    return Err(Diagnostic::lex(
                        line,
                        1,
                        format!(
                            "Call of macro {} must end on the line it starts",
                            quoted(label)
                        ),
                    ));
                }
                "(" | "[" | "{" => depth += 1,
                ")" | "]" | "}" => depth -= 1,
                _ => {}
            }
            if depth == 0 || depth == 1 && part == "," {
                args.push(begin[..begin.len() - tail.len()].trim());
                begin = &tail[part.len()..];
            }
            tail = &tail[part.len()..];
            if depth == 0 {
                break;
            }
        }
        if params.is_empty() && args == [""] {
            args.clear();
        }
        if args.len() != params.len() {
            return Err(Diagnostic::lex(
                line,
                1,
                format!(
                    "Macro {} expects {} argument(s), got {}",
                    quoted(label),
                    params.len(),
                    args.len()
                ),
            ));
        }
        Ok(Some((args, text.len() - tail.len())))
    }

    fn body(&self, args: &[&str]) -> Option<String> {
        let mut out = String::new();
        let mut rest = self.body.as_str();
        while !rest.is_empty() {
            let no_quotes = rest.starts_with("&&");
            if let Some(t) = rest.strip_prefix("&&").or_else(|| rest.strip_prefix('&')) {
                rest = t;
                if !rest.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_') {
                    continue;
                }
            }
            let t = token(rest, false);
            rest = &rest[t.len()..];
            let j = self
                .params
                .as_ref()
                .and_then(|params| params.iter().position(|p| p.eq_ignore_ascii_case(t)));
            if let Some(i) = j {
                out.push_str(if no_quotes { unquote(args[i]) } else { args[i] });
            } else {
                out.push_str(t);
            }
            if out.len() > 320_000 {
                return None;
            }
        }
        Some(out)
    }
}

/// A parameterless name between the slashes of a declaration is a label.
fn in_data(prefix: &str) -> bool {
    let mut at = prefix;
    let mut in_list = false;
    let mut declaration = false;
    let mut first = true;
    let mut depth = 0usize;
    while !at.is_empty() {
        let t = token(at, true);
        at = &at[t.len()..];
        if t.trim().is_empty() {
            continue;
        }
        if first {
            declaration = super::listed(
                "set sets parameter parameters scalar scalars table variables variable equations equation",
                &t.to_ascii_lowercase(),
            );
        }
        first = false;
        match t {
            ";" => {
                first = true;
                in_list = false;
                declaration = false;
                depth = 0;
            }
            "(" | "[" | "{" => depth += 1,
            ")" | "]" | "}" => depth = depth.saturating_sub(1),
            "/" if declaration && depth == 0 => in_list = !in_list,
            _ => {}
        }
    }
    in_list
}

pub(super) fn expand(
    macros: &HashMap<String, Macro>,
    mut text: String,
    prefix: &str,
    line: usize,
) -> Result<String> {
    if macros.is_empty() {
        return Ok(text);
    }
    let mut pos = 0;
    let mut edits = 0;
    let mut dot = false;
    while pos < text.len() {
        let label = token(&text[pos..], true);
        let end = pos + label.len();
        if !dot
            && name(label)
            && let Some(m) = macros.get(&label.to_lowercase())
            && (m.params.is_some()
                || !in_data(&format!(
                    "{} {}",
                    prefix.rsplit_once(';').map_or(prefix, |(_, s)| s),
                    &text[..pos]
                )))
            && let Some((args, used)) = m.args(label, &text[end..], line)?
        {
            edits += 1;
            let fail = || {
                Diagnostic::lex(
                    line,
                    1,
                    format!(
                        "Too many macro expansions in one line; is macro {} recursive?",
                        quoted(label)
                    ),
                )
            };
            let replacement = m.body(&args).ok_or_else(fail)?;
            if edits > 1000
                || text.chars().count() + replacement.chars().count()
                    - text[pos..end + used].chars().count()
                    > 80_000
            {
                return Err(fail());
            }
            text.replace_range(pos..end + used, &replacement);
        } else {
            dot = label == ".";
            pos = end;
        }
    }
    Ok(text)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn nested_and_quoted() {
        let mut table = HashMap::new();
        for d in ["swap(a,b) b,a", "g(i) z_&&i", "x 23"] {
            let (k, m) = Macro::parse(d, 1).unwrap();
            table.insert(k.into(), m);
        }
        let text = expand(&table, "swap(f(1,2),g('z')) + x + w.x + 'x'".into(), "", 1).unwrap();
        assert_eq!(text, "z_z,f(1,2) + 23 + w.x + 'x'");
        assert_eq!(
            expand(&table, "set i /x/; n=x;".into(), "", 1).unwrap(),
            "set i /x/; n=23;"
        );
    }
    #[test]
    fn recursive_definitions_are_bounded() {
        let (_, m) = Macro::parse("a a", 1).unwrap();
        let err = expand(&HashMap::from([("a".into(), m)]), "a".into(), "", 3).unwrap_err();
        assert_eq!(err.line, 3);
        assert!(err.message.contains("recursive"));
    }
}
