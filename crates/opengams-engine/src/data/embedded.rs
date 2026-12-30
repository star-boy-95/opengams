//! A tuple-group value is attached to a whole alternative, never interned
//! as a label. Keep the original factor tokens until the outer value is
//! read, since it is that line's data switches that govern the numbers.
use super::{Data, Keys, MAX_PRODUCT, product};
use crate::arithmetic::{self, EPS, Op};
use crate::ast::{Key, Labels, SymbolKind};
use crate::error::{Diagnostic, Result, quoted};
use crate::source::Mode;

#[derive(Clone, Copy)]
pub(super) enum Inner {
    None,
    Number,
    Text,
    Table,
}

pub(super) struct Row<'a> {
    pub keys: Keys,
    factors: Vec<&'a str>,
}

impl Row<'_> {
    pub(super) fn description(&self, outer: &str) -> String {
        if self.factors.is_empty() {
            return outer.into();
        }
        self.factors
            .iter()
            .copied()
            .chain([outer])
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" ")
    }
}

// Keep the ordinary, unannotated range and product representation compact.
pub(super) enum Choices<'a> {
    Plain(Keys),
    Annotated(Vec<Row<'a>>),
}

impl<'a> Choices<'a> {
    pub(super) fn rows(self) -> impl Iterator<Item = Row<'a>> {
        let (one, many) = match self {
            Self::Plain(keys) => (
                Some(Row {
                    keys,
                    factors: vec![],
                }),
                vec![],
            ),
            Self::Annotated(rows) => (None, rows),
        };
        one.into_iter().chain(many)
    }
    pub(super) fn first(&self) -> Option<&Key> {
        let keys = match self {
            Self::Plain(keys) => keys,
            Self::Annotated(rows) => &rows.first()?.keys,
        };
        if let Keys::Literal(keys) = keys {
            keys.first()
        } else {
            None
        }
    }
    pub(super) fn shown(&self, labels: &Labels) -> String {
        self.first()
            .map(|k| labels.key(k).join("."))
            .unwrap_or_default()
    }

    fn complete(&self, embedded: bool) -> bool {
        match self {
            Self::Plain(_) => false,
            Self::Annotated(rows) if embedded => rows.iter().all(|r| !r.factors.is_empty()),
            Self::Annotated(rows) => rows.iter().any(|r| !r.factors.is_empty()),
        }
    }

    fn with_factor(self, token: &'a str) -> Self {
        Self::Annotated(
            self.rows()
                .map(|mut row| {
                    row.factors.push(token);
                    row
                })
                .collect(),
        )
    }

    fn group(items: Vec<Self>, line: usize) -> Result<Self> {
        if items.iter().all(|c| matches!(c, Self::Plain(_))) {
            let keys = items
                .into_iter()
                .flat_map(Self::rows)
                .map(|row| row.keys)
                .collect();
            return Ok(Self::Plain(Keys::grouped(keys, line)?));
        }
        let mut rows = vec![];
        for item in items {
            for row in item.rows() {
                if rows.len() >= MAX_PRODUCT {
                    return Err(Diagnostic::gap(line, "too many labels in tuple group"));
                }
                rows.push(row);
            }
        }
        Ok(Self::Annotated(rows))
    }

    /// A range counts position by position when zipped with another group.
    fn positions(self, pair: bool, line: usize) -> Result<Vec<Row<'a>>> {
        let mut rows = vec![];
        for row in self.rows() {
            match row.keys {
                Keys::Literal(keys) if keys.len() != 1 => {
                    if rows.len() + keys.len() > MAX_PRODUCT {
                        return Err(Diagnostic::gap(line, "too many labels in tuple group"));
                    }
                    rows.extend(keys.into_iter().map(|key| Row {
                        keys: Keys::Literal(vec![key]),
                        factors: row.factors.clone(),
                    }));
                }
                Keys::Literal(_) => rows.push(row),
                _ if pair || row.keys.has_match() => {
                    return Err(Diagnostic::parse(
                        line,
                        0,
                        "Embedded values with dynamic matching are not supported",
                    ));
                }
                _ => rows.push(row),
            }
        }
        Ok(rows)
    }

    pub(super) fn join(self, other: Self, pair: bool, line: usize) -> Result<Self> {
        match (self, other) {
            (Self::Plain(left), Self::Plain(right)) => {
                Ok(Self::Plain(left.join(right, pair, line)?))
            }
            (left, right) => {
                let left = left.positions(pair, line)?;
                let right = right.positions(pair, line)?;
                let rows = product(&left, &right, pair, line, |a, b| {
                    let keys = a.keys.clone().join(b.keys.clone(), false, line)?;
                    let factors = a.factors.iter().chain(&b.factors).copied().collect();
                    Ok(Row { keys, factors })
                })?;
                Ok(Self::Annotated(rows))
            }
        }
    }
}

impl Keys {
    fn has_match(&self) -> bool {
        match self {
            Keys::Group(parts) => parts.iter().any(Self::has_match),
            Keys::Join { left, right, pair } => *pair || left.has_match() || right.has_match(),
            _ => false,
        }
    }
}

impl<'a> Data<'a> {
    pub(super) fn group(&mut self, depth: usize, inner: Inner) -> Result<Choices<'a>> {
        let mut items = Vec::new();
        loop {
            self.skip(char::is_whitespace);
            if self.take(')') {
                break;
            }
            if self.rest.is_empty() {
                return Err(self.fail("Unterminated '(' in tuple group"));
            }
            let mut item = self.expression(0, depth + 1, inner)?;
            self.skip(char::is_whitespace);
            if !self.rest.is_empty() && !self.rest.starts_with([',', ')']) {
                match inner {
                    Inner::Table => {
                        return Err(self.fail("Embedded values in table labels are not supported"));
                    }
                    Inner::None => (),
                    Inner::Number => {
                        if self.take('=') {
                            self.skip(char::is_whitespace);
                        }
                        let token = self.value_token(true);
                        if token.is_empty() {
                            return Err(self.fail("Expected embedded value in tuple"));
                        }
                        item = item.with_factor(token);
                    }
                    Inner::Text => item = item.with_factor(self.inner_text()?),
                }
                self.skip(char::is_whitespace);
            }
            items.push(item);
            if self.take(')') {
                break;
            }
            if !self.take(',') {
                let after: String = self.rest.chars().take(10).collect();
                return Err(self.fail(format!(
                    "Expected ',' or ')' in tuple group at {}",
                    quoted(&after)
                )));
            }
        }
        if items.is_empty() {
            return Err(self.fail("Empty tuple group '()' in data block"));
        }
        Choices::group(items, self.line)
    }

    fn inner_text(&mut self) -> Result<&'a str> {
        if let Some(q @ ('\'' | '"')) = self.rest.chars().next() {
            self.advance(1);
            let start = self.rest;
            while let Some(i) = self.rest.find(q) {
                self.advance(i + 1);
                if !self.take(q) {
                    return Ok(&start[..start.len() - self.rest.len() - 1]);
                }
            }
            return Err(self.fail("Expected embedded value in tuple"));
        }
        let len = self
            .rest
            .find([',', '(', ')', '\'', '"'])
            .unwrap_or(self.rest.len());
        if len == 0 {
            return Err(self.fail("Expected embedded value in tuple"));
        }
        Ok(self.advance(len).trim())
    }

    fn value_token(&mut self, grouped: bool) -> &'a str {
        if self.rest.starts_with(['[', '{']) {
            let mut depth = 0;
            for (i, c) in self.rest.char_indices() {
                match c {
                    '[' | '{' => depth += 1,
                    ']' | '}' => {
                        depth -= 1;
                        if depth == 0 {
                            return self.advance(i + 1);
                        }
                    }
                    _ => {}
                }
            }
        }
        let len = self
            .rest
            .find(|c: char| c.is_whitespace() || c == ',' || grouped && "()=".contains(c))
            .unwrap_or(self.rest.len());
        self.advance(len)
    }

    pub(super) fn outer(
        &mut self,
        entry: &Choices<'_>,
        line: usize,
    ) -> Result<Option<(&'a str, f64)>> {
        let complete = entry.complete(self.source.modes(line).has(Mode::Embedded));
        self.skip(|c| c.is_whitespace() && (!complete || c != '\n'));
        if self.take('=') {
            self.skip(char::is_whitespace);
            if self.rest.is_empty() || self.rest.starts_with(',') {
                return Err(Diagnostic::parse(
                    line,
                    0,
                    "Missing number after '=' in data entry",
                ));
            }
        }
        let token = self.value_token(false);
        if token.is_empty() {
            return Ok(None);
        }
        Ok(Some((token, self.numeric(token, true)?)))
    }

    pub(super) fn value(
        &self,
        row: &Row<'_>,
        outer: Option<(&str, f64)>,
        kind: SymbolKind,
    ) -> Result<f64> {
        let modes = self.source.modes(self.line);
        let mut value = outer.map(|(_, x)| x);
        if !row.factors.is_empty() {
            if outer.is_some() && !modes.has(Mode::Embedded) {
                return Err(self.fail(format!(
                    "Use $onEmbedded to combine inner and outer {} values",
                    kind.name()
                )));
            }
            let several = row.factors.len() + usize::from(outer.is_some()) > 1;
            if several
                && !self.acronyms.is_empty()
                && row
                    .factors
                    .iter()
                    .copied()
                    .chain(outer.map(|(s, _)| s))
                    .any(|token| self.acronyms.iter().any(|a| a.eq_ignore_ascii_case(token)))
            {
                return Err(self.fail("Cannot multiply an acronym by another data value"));
            }
            let mut product = 1.;
            for factor in row
                .factors
                .iter()
                .map(|s| self.numeric(s, true))
                .chain(value.map(Ok))
            {
                product = arithmetic::binary(Op::Mul, product, factor?, self.line)?;
            }
            value = Some(product);
        }
        let Some(value) = value else {
            let label = match &row.keys {
                Keys::Literal(keys) if !keys.is_empty() => self.labels.key(&keys[0]).join("."),
                _ => row.keys.shown(self.labels),
            };
            return Err(self.fail(format!(
                "Malformed {} data entry: missing value after {}",
                kind.name(),
                quoted(&label)
            )));
        };
        Ok(if value == 0. && modes.has(Mode::Eps) {
            EPS
        } else {
            value
        })
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn evaluate(text: &str) -> Value {
        run(&Job {
            source: text.to_string(),
            ..Default::default()
        })
    }

    #[test]
    fn labels_and_attributes_keep_their_own_positions() {
        let v = evaluate(
            "variable x(*,*) /(a 2,b 3).(c 4,d 5).l/; equation e(*,*) /(a 2,b 3):(c 4,d 5).m/;",
        );
        let state = &v["state"];
        assert_eq!(state["labels"], json!(["a", "b", "c", "d"]), "{v}");
        assert_eq!(
            state["vars"]["x"]["level"],
            json!([
                [["a", "c"], 8.],
                [["a", "d"], 10.],
                [["b", "c"], 12.],
                [["b", "d"], 15.]
            ]),
            "{v}"
        );
        assert_eq!(
            state["eqs"]["e"]["marginal"],
            json!([[["a", "c"], 8.], [["b", "d"], 15.]]),
            "{v}"
        );
        let v = evaluate("$onEmbedded\nparameter p(*,*) / (a = [1 + 2], b = 4) .3 4 /;");
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a", "3"], 12.], [["b", "3"], 16.]]),
            "{v}"
        );
    }

    #[test]
    fn newlines_terminate_complete_groups_but_allow_missing_factors() {
        let v = evaluate("$onEmbedded\nparameter p(*) / (a 2,b)\n 10, (c 3,d 4)\n e 5 /;");
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([
                [["a"], 20.],
                [["b"], 10.],
                [["c"], 3.],
                [["d"], 4.],
                [["e"], 5.]
            ]),
            "{v}"
        );
        for (text, expected) in [
            ("parameter p(*) /(a 2,b)\n c 5/;", "missing value after 'b'"),
            ("parameter p(*) /(a 2,b 3) = /;", "Missing number after '='"),
            (
                "variable x(*) /(a 1,b 2).l 3/;",
                "Use $onEmbedded to combine inner and outer variable values",
            ),
            (
                "acronym foo;\n$onEmbedded\nparameter p(*) /(a 2) foo/;",
                "Cannot multiply an acronym",
            ),
            (
                "$onEmbedded\ntable t(*,*)\n              x\n(a 2,b 3)     4;",
                "Embedded values in table labels",
            ),
        ] {
            let v = evaluate(text);
            assert!(
                v["error"]["message"].as_str().unwrap().contains(expected),
                "{v}"
            );
        }
    }

    #[test]
    fn duplicate_references_use_the_written_label_and_current_switch() {
        for expr in ["#i", "#i:#i"] {
            let v = evaluate(&format!("set i/a,b/; parameter p /{expr} 1,\n{expr} 2/;"));
            assert_eq!(v["error"]["line"], 2, "{v}");
            assert_eq!(v["error"]["kind"], "ParseError");
            assert!(v["error"]["message"].as_str().unwrap().contains(expr));
        }
        let v = evaluate("$onMulti\nparameter p(*) / a 1\n$offMulti\na 2 /;");
        assert_eq!(v["error"]["line"], 4, "{v}");
    }

    #[test]
    fn text_and_range_factors_survive_products() {
        let v = evaluate(
            "$onEmbedded\nset s(*,*) /(a 'one two',b three).(c four) five/; parameter p(*,*) /(a*b 2):(c 3,d 4)/;",
        );
        assert_eq!(
            v["state"]["sets"]["s"]["records"],
            json!([
                [["a", "c"], "one two four five"],
                [["b", "c"], "three four five"]
            ]),
            "{v}"
        );
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a", "c"], 6.], [["b", "d"], 8.]]),
            "{v}"
        );
        let v = evaluate("set i /a,b/; parameter p(i,*) /(#i 2).(c 5)/;");
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a", "c"], 10.], [["b", "c"], 10.]]),
            "{v}"
        );
    }
}
