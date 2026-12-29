//! Column-aligned tables. Physical character positions, including expanded
//! tabs, determine the destination of cells in incomplete rows.
use super::Parser;
use crate::ast::*;
use crate::data::Data;
use crate::error::{Diagnostic, Result, quoted};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Debug)]
struct Cell {
    text: String,
    start: usize,
    end: usize,
}

fn cells(text: &str, csv: bool) -> Vec<Cell> {
    let mut result = Vec::new();
    let mut word = String::new();
    let mut start = 0;
    let mut pos = 0;
    let mut quote = None;
    let mut depth = 0usize;
    for c in text.chars().chain(std::iter::once('\n')) {
        let next = if c == '\t' {
            (pos / 8 + 1) * 8
        } else {
            pos + 1
        };
        if c == '\n'
            || quote.is_none() && depth == 0 && if csv { c == ',' } else { c.is_whitespace() }
        {
            if csv || !word.is_empty() {
                let text = if csv {
                    word.trim().to_owned()
                } else {
                    std::mem::take(&mut word)
                };
                result.push(Cell {
                    text,
                    start,
                    end: pos,
                });
                word.clear();
            }
            start = next;
        } else {
            if quote == Some(c) {
                quote = None;
            } else if quote.is_none() {
                match c {
                    '\'' | '"' => quote = Some(c),
                    '(' | '[' | '{' => depth += 1,
                    ')' | ']' | '}' => depth = depth.saturating_sub(1),
                    _ => {}
                }
            }
            word.push(c);
        }
        pos = next;
    }
    result
}

fn joined(items: Vec<Cell>) -> Vec<Cell> {
    let mut out: Vec<Cell> = Vec::new();
    for cell in items {
        if let Some(last) = out.last_mut()
            && (last.text.ends_with(['.', '*', ':'])
                || cell.text.starts_with(['*', ':'])
                || cell.text.starts_with('.')
                    && !cell.text.as_bytes().get(1).is_some_and(u8::is_ascii_digit))
        {
            last.text.push_str(&cell.text);
            last.end = cell.end;
        } else {
            out.push(cell);
        }
    }
    out
}

struct Header {
    keys: Vec<Key>,
    start: usize,
    end: usize,
}
impl Header {
    fn overlaps(&self, c: &Cell) -> bool {
        c.start < self.end && self.start < c.end
    }
    fn distance(&self, c: &Cell) -> usize {
        self.start
            .saturating_sub(c.end)
            .max(c.start.saturating_sub(self.end))
    }
}

impl Parser<'_> {
    fn table_keys(
        &mut self,
        raw: &str,
        line: usize,
        what: &str,
        seen: &mut BTreeSet<Key>,
        original: Option<&mut Labels>,
    ) -> Result<Vec<Key>> {
        let mut reader = Data {
            source: self.source,
            labels: &mut self.program.labels,
            acronyms: &self.program.acronyms,
            line,
            rest: raw,
        };
        let keys = reader.keys(0, 0)?;
        if !reader.rest.trim().is_empty() {
            return Err(Diagnostic::parse(
                line,
                0,
                "Embedded values in table labels are not supported",
            ));
        }
        if let Some(labels) = original {
            // The final position of a column is an attribute, even if a
            // later row also happens to be named "lo" or "l".
            let skip = usize::from(what == "column");
            let indices = keys
                .iter()
                .flat_map(|k| k.iter().take(k.len().saturating_sub(skip)).copied())
                .collect::<BTreeSet<_>>();
            for id in indices {
                labels.intern(&self.program.labels.spelling[id as usize]);
            }
        }
        for key in &keys {
            if !seen.insert(key.clone()) && !self.source.modes(line).enabled("multi") {
                return Err(Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "The {what} label {} appears more than once in the data of one statement. Remove one of them",
                        quoted(&self.program.labels.key(key).join("."))
                    ),
                ));
            }
        }
        Ok(keys)
    }
    pub(super) fn table(&mut self, mut kind: SymbolKind, subtype: &str) -> Result<Statement> {
        let kw = self.next();
        let token = self.peek().clone();
        let name = self.declare_name()?;
        let (domain, implicit) = self.domain()?;
        let inferred = kind == SymbolKind::Param;
        let mut dimension = domain.len();
        if inferred {
            for stmt in &self.program.statements {
                if let Statement::Declare(items) = stmt
                    && let Some(old) = items.iter().find(|d| d.name == name)
                {
                    kind = old.kind;
                    if dimension == 0 {
                        dimension = old.domain.len();
                    }
                }
            }
        }
        let field = matches!(kind, SymbolKind::Eq | SymbolKind::Var);
        let description = self.description()?;
        let mut start = self.prev().end;
        if !self.at(";") && self.peek().line == self.prev().line {
            return Err(Diagnostic::gap(kw.line, "table header"));
        }
        while !self.at(";") && !self.end() {
            if self.peek().line > token.line + 2
                && self.peek().line > self.prev().line
                && self.keyword()
            {
                break;
            }
            self.next();
        }
        if self.end() {
            return Err(token.error(format!(
                "Unterminated Table {} (missing ';')",
                quoted(&token.text)
            )));
        }
        let end = self.peek().start;
        self.take(";");
        start += self.source.text[start..end]
            .find('\n')
            .map_or(end - start, |i| i + 1);
        let raw = &self.source.text[start..end];
        let data = if raw.trim().is_empty() {
            None
        } else {
            let first = token.line + 1;
            if field {
                let mut original = std::mem::take(&mut self.program.labels);
                let dim = dimension + usize::from(dimension > 0);
                let result = self.table_data(raw, first, dim, Some(&mut original));
                let local = std::mem::replace(&mut self.program.labels, original);
                let result = result.and_then(|mut data| {
                    for rec in &mut data {
                        rec.text =
                            crate::data::fields::attribute(kind, &local, &rec.key, rec.line)?;
                        rec.key.pop();
                        for id in &mut rec.key {
                            *id = self.program.labels.intern(&local.spelling[*id as usize]);
                        }
                    }
                    Ok(data)
                });
                Some(result.map_err(|why|{
                    if inferred&&why.kind=="ParseError"{
                        Diagnostic::parse(why.line,0,format!("This is the table of a {}, since '{name}' is declared as one, so its last labels are attributes (l, m, lo, up, ...): {}",kind.name(),why.message))
                    }else{why}
                })?)
            } else {
                Some(self.table_data(raw, first, dimension, None)?)
            }
        };
        Ok(Statement::Declare(vec![Declaration {
            line: kw.line,
            name,
            description,
            kind,
            domain,
            implicit,
            subtype: match kind {
                SymbolKind::Eq => "e",
                SymbolKind::Var => subtype,
                _ => "table",
            }
            .into(),
            data,
        }]))
    }

    fn table_data(
        &mut self,
        body: &str,
        first: usize,
        dim: usize,
        mut original: Option<&mut Labels>,
    ) -> Result<Vec<Record>> {
        let mut columns: Vec<Header> = Vec::new();
        let mut seen_cols = BTreeSet::new();
        let mut seen_rows = BTreeSet::new();
        let mut data = Vec::<Record>::new();
        let mut stored = BTreeMap::new();
        let mut prefix = String::new();
        let mut csv = None;
        let mut skip = 0;
        for (number, raw) in body.lines().enumerate() {
            let line = first + number;
            if raw.trim().is_empty() {
                continue;
            }
            let fail = |msg: String| Diagnostic::parse(line, 0, msg);
            let delimited = self.source.modes(line).enabled("delim");
            if *csv.get_or_insert(delimited) != delimited {
                return Err(fail(
                    "A table must be comma delimited ($onDelim) as a whole".into(),
                ));
            }
            let continued = !delimited && !columns.is_empty() && raw.trim_start().starts_with('+');
            let text = if continued {
                raw.replacen('+', " ", 1)
            } else {
                raw.to_owned()
            };
            let mut pieces = cells(&text, delimited);
            if !delimited {
                pieces = joined(pieces);
            }
            if columns.is_empty() || continued {
                if !prefix.is_empty() {
                    return Err(fail(
                        "Incomplete table row label before continuation header".into(),
                    ));
                }
                columns.clear();
                seen_rows.clear();
                if delimited {
                    skip = pieces
                        .iter()
                        .position(|c| !c.text.is_empty())
                        .unwrap_or(0)
                        .max(1);
                }
                for cell in pieces.into_iter().skip(skip) {
                    let keys = if cell.text.is_empty() {
                        Vec::new()
                    } else {
                        self.table_keys(
                            &cell.text,
                            line,
                            "column",
                            &mut seen_cols,
                            original.as_deref_mut(),
                        )?
                    };
                    columns.push(Header {
                        keys,
                        start: cell.start,
                        end: cell.end,
                    });
                }
                if columns.is_empty() {
                    return Err(Diagnostic::gap(line, "empty table header"));
                }
                continue;
            }
            let count = skip.max(1);
            if pieces.len() < count {
                return Err(Diagnostic::gap(line, "incomplete delimited table row"));
            }
            let label = prefix
                + &pieces[..count]
                    .iter()
                    .map(|p| p.text.as_str())
                    .collect::<Vec<_>>()
                    .join(".");
            prefix = String::new();
            if label.ends_with('.') && pieces.len() == count {
                prefix = label;
                continue;
            }
            let rows =
                self.table_keys(&label, line, "row", &mut seen_rows, original.as_deref_mut())?;
            let values = &pieces[count..];
            let mut used = BTreeSet::new();
            for (pos, cell) in values.iter().enumerate() {
                if cell.text.is_empty() {
                    continue;
                }
                let raw = &cell.text;
                let col = if delimited {
                    pos
                } else {
                    let mut matches = columns.iter().enumerate().filter(|(_, h)| h.overlaps(cell));
                    let found = matches.next();
                    if matches.next().is_some() {
                        return Err(fail(format!(
                            "Ambiguous table value {} on row {} overlaps multiple column headers",
                            quoted(raw),
                            quoted(&label)
                        )));
                    }
                    if let Some((i, _)) = found {
                        i
                    } else if values.len() == columns.len() {
                        pos
                    } else {
                        let near = columns
                            .iter()
                            .min_by_key(|h| h.distance(cell))
                            .and_then(|h| h.keys.first())
                            .ok_or_else(|| Diagnostic::gap(line, "empty header"))?;
                        let key = self.program.labels.key(near).join(".");
                        return Err(fail(format!(
                            "Table value {} on row {} stands under no column label. Move it under its label (the nearest one is {})",
                            quoted(raw),
                            quoted(&label),
                            quoted(&key)
                        )));
                    }
                };
                if !used.insert(col) {
                    return Err(fail(format!(
                        "Multiple table values map to the same column on row {}",
                        quoted(&label)
                    )));
                }
                let head = columns
                    .get(col)
                    .ok_or_else(|| Diagnostic::gap(line, "value after last table column"))?;
                let value = Data {
                    source: self.source,
                    labels: &mut self.program.labels,
                    acronyms: &self.program.acronyms,
                    line,
                    rest: "",
                }
                .numeric(raw, false)?;
                for row in &rows {
                    for suffix in &head.keys {
                        let mut key = row.clone();
                        key.extend(suffix);
                        if key.len() < dim {
                            return Err(fail(format!(
                                "Table entry {} has dimension {}, expected {dim}",
                                quoted(&self.program.labels.key(&key).join(".")),
                                key.len()
                            )));
                        }
                        let rec = Record {
                            expansion: None,
                            line,
                            key: key.clone(),
                            value,
                            text: String::new(),
                        };
                        if let Some(&i) = stored.get(&key) {
                            if !self.source.modes(line).enabled("multi") {
                                return Err(fail(format!(
                                    "The table has two values for {}",
                                    quoted(&self.program.labels.key(&key).join("."))
                                )));
                            }
                            data[i] = rec;
                        } else {
                            if data.len() >= 5_000_000 {
                                return Err(Diagnostic::gap(line, "table record limit"));
                            }
                            stored.insert(key, data.len());
                            data.push(rec);
                        }
                    }
                }
            }
        }
        if !prefix.is_empty() {
            return Err(Diagnostic::parse(
                first + body.lines().count().saturating_sub(1),
                0,
                format!("Incomplete table row label {}", quoted(&prefix)),
            ));
        }
        Ok(data)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn fields_in_columns_do_not_create_labels() {
        for head in [
            "positive variable table X(*)",
            "positive variable X(*); table x(*)",
        ] {
            let out = run(&Job {
                source: format!("{head}\n    l  up\na   1   4\nl   5   9;"),
                ..Default::default()
            });
            assert_eq!(out["state"]["labels"], json!(["a", "l"]), "{out}");
            let f = &out["state"]["vars"]["x"];
            assert_eq!(f["type"], "positive");
            assert_eq!(f["upper"], json!([[["a"], 4.], [["l"], 9.]]));
        }
    }
    #[test]
    fn explicit_free_changes_an_existing_type() {
        let a = run(&Job {
            source: "positive variable x; variable x; free variable x;".into(),
            ..Default::default()
        });
        assert_eq!(a["state"]["vars"]["x"]["type"], "free", "{a}");
    }
    #[test]
    fn sparse_and_continuation_panels() {
        let v=run(&Job{source:"table p(*,*) description\n      one    two\n a            7\n b      4     1\n +    three\n a       8;".into(),..Job::default()});
        assert_eq!(
            v["state"]["labels"],
            json!(["one", "two", "a", "b", "three"]),
            "{v}"
        );
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([
                [["a", "two"], 7.0],
                [["a", "three"], 8.0],
                [["b", "one"], 4.0],
                [["b", "two"], 1.0]
            ])
        );
    }
    #[test]
    fn delimited_set_table() {
        let v = run(&Job {
            source: "$onDelim\nset table m(*,*)\n,a,b\nr,0,1;".into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["sets"]["m"]["records"],
            json!([[["r", "b"], ""]]),
            "{v}"
        );
    }
}
