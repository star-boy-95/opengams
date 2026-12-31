//! In aligned tables, physical character positions (including expanded
//! tabs) determine the destination of cells in incomplete rows. Delimited
//! tables have different label rules, but store the same records.
mod delimited;
use super::{Parser, listed, reserved};
use crate::ast::*;
use crate::data::Data;
use crate::error::{Diagnostic, Result, quoted};
use crate::lexer::{Kind, Token};
use crate::source::Mode;
use std::collections::{BTreeMap, BTreeSet};

const EMBEDDED: &str = "Embedded values in table labels are not supported";

#[derive(Debug)]
struct Cell {
    text: String,
    start: usize,
    end: usize,
}

fn cells(text: &str) -> Vec<Cell> {
    let mut result = Vec::new();
    let mut word = String::new();
    let mut start = 0;
    let mut pos = 0;
    let mut quote = None;
    let mut depth = 0usize;
    for (at, c) in text.char_indices().chain([(text.len(), '\n')]) {
        let next = if c == '\t' {
            (pos / 8 + 1) * 8
        } else {
            pos + 1
        };
        if c == '\n' || quote.is_none() && depth == 0 && c.is_whitespace() {
            if !word.is_empty() {
                result.push(Cell {
                    text: std::mem::take(&mut word),
                    start,
                    end: pos,
                });
            }
            start = next;
        } else {
            if quote == Some(c) {
                quote = None;
            } else if quote.is_none() {
                match c {
                    // A quote without an end separates like a blank.
                    '\'' | '"' if !text[at + 1..].contains(c) => {
                        if !word.is_empty() {
                            result.push(Cell {
                                text: std::mem::take(&mut word),
                                start,
                                end: pos,
                            });
                        }
                        start = next;
                        pos = next;
                        continue;
                    }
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

fn joins(left: &str, right: &str) -> bool {
    left.ends_with(['.', '*', ':'])
        || right.starts_with(['*', ':'])
        || right.starts_with('.') && !right.as_bytes().get(1).is_some_and(u8::is_ascii_digit)
}

fn joined(items: Vec<Cell>) -> Vec<Cell> {
    let mut out: Vec<Cell> = Vec::new();
    for cell in items {
        if let Some(last) = out.last_mut()
            && joins(&last.text, &cell.text)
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

#[derive(Default)]
struct TableData {
    records: Vec<Record>,
    stored: BTreeMap<Key, usize>,
}
impl TableData {
    fn store(&mut self, reader: &Data<'_>, key: Key, value: f64) -> Result<()> {
        let line = reader.line;
        if let Some(&i) = self.stored.get(&key) {
            if !reader.source.modes(line).has(Mode::Multi) {
                return Err(Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "The table has two values for {}",
                        quoted(&reader.labels.key(&key).join("."))
                    ),
                ));
            }
            self.records[i].value = value;
        } else {
            if self.records.len() >= 5_000_000 {
                return Err(Diagnostic::gap(line, "table record limit"));
            }
            self.stored.insert(key.clone(), self.records.len());
            self.records.push(Record {
                expansion: None,
                line,
                key,
                value,
                text: String::new(),
            });
        }
        Ok(())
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
            return Err(Diagnostic::parse(line, 0, EMBEDDED));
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
            if !seen.insert(key.clone()) && !self.source.modes(line).has(Mode::Multi) {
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
    /// Whether a statement can begin here. Elsewhere a program may use the
    /// last of these words as names of its own.
    fn begins_statement(&self) -> bool {
        self.keyword()
            || self.peek().kind == Kind::Name
                && listed(
                    "executetool execute_unloaddi execute_unloadidx function functions",
                    &self.peek().text,
                )
    }

    /// Whether a row can begin with this token after its label.
    fn cell(&self, tok: &Token) -> bool {
        match tok.kind {
            Kind::Number => true,
            Kind::Name => {
                reserved(&tok.text.to_ascii_lowercase())
                    || self
                        .program
                        .acronyms
                        .iter()
                        .any(|a| a.eq_ignore_ascii_case(&tok.text))
            }
            _ => [".", "+", "-", "*", ":", "=", ".."]
                .iter()
                .any(|s| tok.is(s)),
        }
    }

    /// Whether a word after a dot belongs to a statement and is no label.
    fn statement_suffix(&self, word: &Token, suffix: &Token) -> bool {
        match word.text.to_ascii_lowercase().as_str() {
            "abort" => suffix.is("noerror"),
            "execute" | "executetool" => suffix.is("checkerrorlevel") || suffix.is("async"),
            _ => false,
        }
    }

    /// Whether a line of a table begins the next statement: "The semicolon at
    /// the end of a statement can be omitted if a new GAMS keyword follows",
    /// and "GAMS keywords may be used as labels if they are quoted". A keyword
    /// with a value after it is still read as a label.
    fn ends_table(&self) -> Result<bool> {
        let word = self.peek();
        if !self.begins_statement() || self.source.modes(word.line).has(Mode::Delim) {
            return Ok(false);
        }
        let next = &self.tokens[self.pos + 1];
        if next.kind == Kind::End {
            return Ok(true);
        }
        if next.line == word.line {
            return Ok(!self.cell(next)
                || next.is(".") && self.statement_suffix(word, &self.tokens[self.pos + 2]));
        }
        // The keyword stands alone in its line, as a row without values does.
        let after = &self.tokens[self.pos + 2];
        if matches!(next.kind, Kind::Name | Kind::Number)
            && after.line == next.line
            && self.cell(after)
            && !after.is("=")
            && !after.is(".")
        {
            return Err(word.error(format!(
                "{0} is a GAMS keyword. Quote it if it is a row label of the table, or write ';' before it if it begins a statement",
                quoted(&word.text)
            )));
        }
        Ok(true)
    }

    /// Whether the first line after the heading is a statement, and the table
    /// has no rows. Keywords are also seen as column labels, as in "free  used",
    /// and then there are values in the lines below.
    fn no_table(&self) -> bool {
        let word = self.peek();
        if !self.begins_statement() || self.source.modes(word.line).has(Mode::Delim) {
            return false;
        }
        let next = &self.tokens[self.pos + 1];
        if ["(", "[", "{"].iter().any(|s| next.is(s)) {
            return listed(
                "loop if while for repeat abort display alias put",
                &word.text,
            );
        }
        next.is("$")
            || !self.tokens[self.pos..]
                .iter()
                .take_while(|t| !t.is(";") && t.kind != Kind::End)
                .any(|t| {
                    t.line > word.line
                        && matches!(t.kind, Kind::Name | Kind::Number)
                        && self.cell(t)
                })
    }

    fn row_width(&self, label: &str, line: usize) -> Result<usize> {
        // Use the label grammar to distinguish tuple components from
        // dots in quoted labels. Only needed for ambiguous continuations.
        let mut labels = Labels::default();
        let keys = Data {
            source: self.source,
            labels: &mut labels,
            acronyms: &self.program.acronyms,
            line,
            rest: label.strip_suffix('.').unwrap_or(label),
        }
        .keys(0, 0)?;
        Ok(keys.first().map_or(0, Vec::len))
    }

    /// Python's line scanner reads a leading "table" as a keyword even
    /// when the parser correctly treats it as a parameter name. Keep
    /// that distinction for the visible names and label order only.
    pub(super) fn scan_table_spelling(&mut self, start: usize, items: &[Declaration]) {
        let tokens = &self.tokens[start + 2..self.pos];
        self.program.names.remove("table");
        let Some(header) = tokens.iter().find(|t| t.kind == Kind::Name) else {
            return;
        };
        self.program
            .names
            .entry(header.text.to_ascii_lowercase())
            .or_insert_with(|| header.text.clone());
        if tokens.iter().any(|t| t.line == header.line && t.is(",")) {
            return;
        }
        let Some(body) = tokens.iter().find(|t| t.line > header.line && !t.is(";")) else {
            return;
        };
        for item in items.iter().filter(|d| d.line > header.line) {
            self.program.names.remove(&item.name);
        }
        let end = if self.prev().is(";") {
            self.prev().start
        } else {
            self.prev().end
        };
        let raw = &self.source.text[body.start..end];
        // The metadata pass records the labels it encounters even if
        // the text cannot be interpreted as a complete table.
        let _ = self.table_data(raw, body.line, 0, None);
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
        let desc_start = self.pos;
        let description = self.description_text(false)?;
        let text = &self.tokens[desc_start..self.pos];
        let closing_slash = text
            .last()
            .filter(|t| t.is("/"))
            .filter(|_| text.iter().filter(|t| t.is("/")).count() > 1)
            .cloned();
        let mut start = self.prev().end;
        if !self.at(";") && self.peek().line == self.prev().line {
            let next = self.peek();
            return Err(next.error(format!(
                "Unexpected {} in the heading of table '{name}'",
                quoted(&next.text)
            )));
        }
        let first = self.prev().line + 1;
        let mut row = None;
        while !self.at(";") && !self.end() {
            if self.peek().line > self.prev().line {
                let ends = if self.prev().line >= first {
                    self.ends_table()?
                } else {
                    self.no_table()
                };
                if ends {
                    break;
                }
                row = Some(self.pos);
            }
            if let Some(row) = row
                && (self.at("=") || self.at(".."))
            {
                // The row "s=5" would pass for blank cells.
                self.refuse_statement(row, false)?;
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
            if let Some(close) = closing_slash {
                return Err(
                    close.error("A table takes its data in rows and columns, not between slashes")
                );
            }
            None
        } else {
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
        if data.is_some()
            && !raw.trim().contains('\n')
            && !self.source.modes(first - 1).has(Mode::Empty)
        {
            return Err(Diagnostic::parse(
                first - 1,
                0,
                "The table has no rows: not allowed after $offEmpty (GAMS error 462)",
            ));
        }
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
        let mut csv = None;
        for (n, _) in body
            .lines()
            .enumerate()
            .filter(|(_, text)| !text.trim().is_empty())
        {
            let delimited = self.source.modes(first + n).has(Mode::Delim);
            if *csv.get_or_insert(delimited) != delimited {
                return Err(Diagnostic::parse(
                    first - 1,
                    0,
                    "A table must be comma delimited ($onDelim) as a whole",
                ));
            }
        }
        if csv == Some(true) {
            return self.delimited_table(body, first, dim, original);
        }
        let mut columns: Vec<Header> = Vec::new();
        let mut seen_cols = BTreeSet::new();
        let mut seen_rows = BTreeSet::new();
        let mut table = TableData::default();
        let mut prefix = String::new();
        for (number, raw) in body.lines().enumerate() {
            let line = first + number;
            if raw.trim().is_empty() {
                continue;
            }
            let fail = |msg: String| Diagnostic::parse(line, 0, msg);
            let continued = !columns.is_empty() && raw.trim_start().starts_with('+');
            let text = if continued {
                raw.replacen('+', " ", 1)
            } else {
                raw.to_owned()
            };
            let pieces = cells(&text);
            if columns.is_empty() || continued {
                if !prefix.is_empty() {
                    return Err(fail(
                        "Incomplete table row label before continuation header".into(),
                    ));
                }
                columns.clear();
                seen_rows.clear();
                for cell in joined(pieces) {
                    let keys = self.table_keys(
                        &cell.text,
                        line,
                        "column",
                        &mut seen_cols,
                        original.as_deref_mut(),
                    )?;
                    columns.push(Header {
                        keys,
                        start: cell.start,
                        end: cell.end,
                    });
                }
                continue;
            }
            let mut count = 1;
            // A parenthesis without an end takes in the rest of the row.
            if pieces[0].text.starts_with('(') && !pieces[0].text.contains(')') {
                return Err(fail(EMBEDDED.into()));
            }
            let mut label = std::mem::take(&mut prefix);
            label.push_str(&pieces[0].text);
            let width = dim.saturating_sub(columns[0].keys.first().map_or(0, Vec::len));
            while let Some(next) = pieces.get(count) {
                if !joins(&label, &next.text)
                    && !(width > 0
                        && next.text.starts_with('.')
                        && self.row_width(&label, line)? < width)
                {
                    break;
                }
                if count + 1 == pieces.len()
                    && width > 0
                    && label.ends_with('.')
                    && self.row_width(&label, line)? >= width
                {
                    return Err(fail("Incomplete table row label before a value".into()));
                }
                label.push_str(&next.text);
                count += 1;
            }
            if pieces.len() == count {
                if label.ends_with('.') {
                    prefix = label;
                } else if let Some((name, _)) = label
                    .split_once('(')
                    .filter(|(name, _)| name.ends_with(|c: char| c.is_alphanumeric()))
                {
                    // Not a label, but a statement such as loop(...).
                    return Err(fail(format!(
                        "missing ';' before {}: the table above has no end",
                        quoted(name)
                    )));
                } else {
                    // A row with no values contributes labels only.
                    let _ = self.table_keys(
                        &label,
                        line,
                        "row",
                        &mut BTreeSet::new(),
                        original.as_deref_mut(),
                    );
                }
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
                let col = {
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
                let reader = Data {
                    source: self.source,
                    labels: &mut self.program.labels,
                    acronyms: &self.program.acronyms,
                    line,
                    rest: "",
                };
                let value = reader.numeric(raw, false)?;
                for row in &rows {
                    for suffix in &head.keys {
                        let mut key = row.clone();
                        key.extend(suffix);
                        if key.len() < dim {
                            return Err(fail(format!(
                                "Table entry {} has dimension {}, expected {dim}",
                                quoted(&reader.labels.key(&key).join(".")),
                                key.len()
                            )));
                        }
                        table.store(&reader, key, value)?;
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
        Ok(table.records)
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
    fn an_apostrophe_does_not_hide_a_row() {
        let out = run(&Job {
            source: "table t(*,*)\n    a b\na's 1 2\nb   3 4;".into(),
            ..Default::default()
        });
        let why = out["error"]["message"].as_str().unwrap_or_default();
        assert!(
            why.starts_with("Table value 's' on row 'a' stands under no column label"),
            "{out}"
        );
        let out = run(&Job {
            source: "table t(*,*)\n       a b\n\"a's\" 1 2\nb     3 4;".into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["labels"], json!(["a", "b", "a's"]), "{out}");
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

    #[test]
    fn statement_names_can_be_table_rows() {
        let v = run(&Job {
            source: "set i /a,b,set,display/; table p(i,i)\n    a   b\nset inf 5\ndisplay\n;"
                .into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["set", "a"], "INF"], [["set", "b"], 5.]]),
            "{v}"
        );
        let v = run(&Job {
            source: "table p(*,*)\n     t\na    3\nscalar q /4/;".into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["params"]["q"]["records"],
            json!([[[], 4.]]),
            "{v}"
        );
    }

    #[test]
    fn width_distinguishes_dot_indices_from_table_values() {
        let v = run(&Job {
            source: "table p(*,*,*)\n        x\na.\nb.      2;".into(),
            ..Job::default()
        });
        assert_eq!(v["error"]["line"], 4, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Incomplete table row label before a value"
        );
        let v = run(&Job {
            source: "table p(*,*,*)\n            x\n'a.b' .2   .5;".into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a.b", "2", "x"], 0.5]]),
            "{v}"
        );
        let v = run(&Job {
            source: "$offEmpty\ntable p(*,*)\n    x\n;".into(),
            ..Job::default()
        });
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert!(v["error"]["message"].as_str().unwrap().contains("462"));
    }

    #[test]
    fn deleting_a_larger_key_does_not_make_a_set_unordered() {
        let v = run(&Job {source: "set i /a,b/, j /x,y/; set table m(i,j)\n   x y\na  1 1\nb  0 1;\n$onMulti\ntable m\n   x y\na  0\nb  1 0;".into(), ..Job::default()});
        assert_eq!(
            v["state"]["sets"]["m"]["records"],
            json!([[["a", "y"], ""], [["b", "x"], ""]]),
            "{v}"
        );
        assert_eq!(v["state"]["sets"]["m"]["unordered"], false);
    }

    #[test]
    fn table_can_be_a_parameter_name() {
        for source in [
            "set i/a/; parameter table(i) /a 5/;",
            "parameter table price /5/;",
            "parameters\n table\n p\n q /5/;",
            "parameter table",
        ] {
            let out = run(&Job {
                source: source.into(),
                ..Job::default()
            });
            assert!(
                out["state"]["params"]["table"].is_object(),
                "{source}: {out}"
            );
            assert!(out["state"]["names"].get("table").is_none());
            if source.starts_with("parameters\n") {
                assert_eq!(out["state"]["names"], json!({"p":"p"}));
                assert_eq!(out["state"]["labels"], json!(["q"]));
            }
        }
    }

    #[test]
    fn table_data_cannot_be_a_slash_list() {
        for keyword in ["table", "parameter table"] {
            let source = format!("set i/a/; {keyword} p(i) /a 5/;");
            let end = source.len() - 1;
            let out = run(&Job {
                source,
                ..Job::default()
            });
            assert_eq!(out["error"]["kind"], "ParseError", "{out}");
            assert_eq!(out["error"]["col"], end);
        }
    }

    #[test]
    fn slash_can_be_part_of_the_table_description() {
        let v = run(&Job {
            source: "table t(*,*) cost / unit\n   x\na  4;".into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["params"]["t"]["description"], "cost / unit",
            "{v}"
        );
    }
}
