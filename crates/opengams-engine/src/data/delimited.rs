//! $onDelim changes the cells of each physical line. A dot splits one
//! cell only when more labels are required by the declaration.
use crate::error::{Diagnostic, Result, quoted};
use crate::source::Mode;
use crate::source::Source;

pub(crate) fn cells(text: &str, line: usize) -> Result<Vec<String>> {
    let sep = if text.contains(',') { ',' } else { '\t' };
    let invalid = |msg: &str| {
        Diagnostic::parse(
            line,
            0,
            format!(
                "Invalid comma delimited data {}: {msg}",
                quoted(text.trim())
            ),
        )
    };
    let mut rest = text;
    let mut cells = Vec::new();
    while !rest.is_empty() {
        rest = rest.trim_start_matches(' ');
        let value = if let Some(after) = rest.strip_prefix('"') {
            rest = after;
            let mut field = String::new();
            loop {
                let Some((before, after)) = rest.split_once('"') else {
                    return Err(invalid("unexpected end of data"));
                };
                field.push_str(before);
                if let Some(more) = after.strip_prefix('"') {
                    field.push('"');
                    rest = more;
                } else {
                    rest = after;
                    break;
                }
            }
            if !rest.is_empty() && !rest.starts_with(sep) {
                return Err(invalid(&format!("'{sep}' expected after '\"'")));
            }
            field.trim().to_owned()
        } else {
            let (field, after) = rest.split_at(rest.find(sep).unwrap_or(rest.len()));
            rest = after;
            field.trim().to_owned()
        };
        cells.push(value);
        rest = rest.strip_prefix(sep).unwrap_or(rest);
    }
    while cells.last().is_some_and(String::is_empty) {
        cells.pop();
    }
    for cell in &mut cells {
        if cell.len() > 1 && cell.starts_with('\'') && cell.ends_with('\'') {
            cell.remove(0);
            cell.pop();
        }
    }
    Ok(cells)
}

pub(crate) fn labels(cells: &[String], count: usize) -> Option<Vec<&str>> {
    let parts: Vec<_> = if cells.len() == count {
        cells.iter().map(String::as_str).collect()
    } else {
        cells
            .iter()
            .flat_map(|cell| cell.split('.').map(str::trim))
            .collect()
    };
    (parts.len() == count && parts.iter().all(|s| !s.is_empty())).then_some(parts)
}

/// Convert just the delimited lines to ordinary slash data, preserving
/// line numbers so that all remaining switches and errors still apply.
pub(crate) fn list(
    source: &Source,
    raw: &str,
    first: usize,
    dim: usize,
    set: bool,
) -> Result<String> {
    let count = dim.max(1);
    let mut out = String::with_capacity(raw.len());
    for (offset, text) in raw.split('\n').enumerate() {
        let line = first + offset;
        if offset != 0 {
            out.push('\n');
        }
        if !source.modes(line).has(Mode::Delim) {
            out.push_str(text);
            continue;
        }
        let fields = cells(text, line)?;
        let Some((value, head)) = fields.split_last() else {
            continue;
        };
        let (key, last) = if set {
            if let Some(all) = labels(&fields, count) {
                (Some(all), String::new())
            } else {
                let (head, rest) = fields.split_at(count.min(fields.len()));
                let desc = rest.join(" ");
                let text = if !desc.contains('"') {
                    format!("\"{desc}\"")
                } else if !desc.contains('\'') {
                    format!("'{desc}'")
                } else {
                    desc
                };
                (labels(head, count), text)
            }
        } else {
            (labels(head, count), value.clone())
        };
        let key = key.ok_or_else(|| {
            let what = if set { "text" } else { "value" };
            Diagnostic::parse(
                line,
                0,
                format!(
                    "Expected {count} label(s) and a {what} in the comma delimited line {}",
                    quoted(text.trim())
                ),
            )
        })?;
        for (i, label) in key.into_iter().enumerate() {
            if i > 0 {
                out.push('.');
            }
            out.push('\'');
            out.push_str(&label.replace('\'', "''"));
            out.push('\'');
        }
        out.push(' ');
        out.push_str(&last);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};
    use serde_json::json;

    #[test]
    fn read_quoted_fields_and_keep_internal_empty_cells() {
        assert_eq!(
            cells(" , \"a, b\",, \"c\"\"d\", 'e f',,", 6).unwrap(),
            ["", "a, b", "", "c\"d", "e f"]
        );
        assert_eq!(
            cells("\t\"a b\"\t1\t\t2", 3).unwrap(),
            ["", "a b", "1", "", "2"]
        );
        let e = cells("a,\"b", 7).unwrap_err();
        assert_eq!(e.line, 7);
        assert!(e.message.contains("unexpected end of data"));
        assert!(cells("\"h\"x,3", 7).is_err());
    }

    #[test]
    fn delimited_lists_use_prior_domains_and_leave_other_lines_intact() {
        let v = run(&Job{source: "set i /a,b/; parameter p(i,i); parameter p /\n$onDelim\na,b,3\nb.b,2\n$offDelim\nb.a 4/; set k /\n$onDelim\n'foo bar',\"some, text\"\n$offDelim\nplain last/;".into(),..Job::default()});
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a", "b"], 3.], [["b", "a"], 4.], [["b", "b"], 2.]]),
            "{v}"
        );
        assert_eq!(
            v["state"]["sets"]["k"]["records"],
            json!([[["foo bar"], "some, text"], [["plain"], "last"]])
        );
    }
}
