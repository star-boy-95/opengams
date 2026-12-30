//! Slash data has its own grammar. In particular a minus sign or spaces can
//! be part of a label and separators inside quotes or groups do not end a row.
pub(crate) mod delimited;
mod embedded;
pub(crate) mod fields;
use crate::arithmetic::{self, EPS};
use crate::ast::{Key, Labels, Record, SymbolKind, too_deep};
use crate::error::{Diagnostic, Result, quoted};
use crate::source::Mode;
use crate::source::Source;
use embedded::{Choices, Inner};
use std::collections::BTreeSet;

pub(crate) fn scalar_data(raw: &str) -> bool {
    let text = raw.trim();
    text.starts_with(['[', '{']) && text.ends_with([']', '}'])
        || (text.split_whitespace().count() == 1
            || matches!(text.split_whitespace().next(), Some("+") | Some("-")))
            && !text.contains(['\'', '"', '=', ','])
}

const MAX_PRODUCT: usize = 10_000_000;
const MAX_RANGE: u64 = 1_000_000;

fn digits(s: &str) -> Option<(&str, &str, &str)> {
    let end = s.rfind(|c: char| c.is_ascii_digit())? + 1;
    let start = s[..end]
        .trim_end_matches(|c: char| c.is_ascii_digit())
        .len();
    Some((&s[..start], &s[start..end], &s[end..]))
}

fn range(left: &str, right: &str, line: usize) -> Result<Vec<String>> {
    let token = quoted(&format!("{left}*{right}").to_ascii_lowercase());
    if left.len() == 1
        && right.len() == 1
        && !left.eq_ignore_ascii_case(right)
        && left.as_bytes()[0].is_ascii_alphabetic()
        && right.as_bytes()[0].is_ascii_alphabetic()
    {
        // Only a pair of upper-case endpoints spells the entire range
        // in upper case. Mixed endpoints use the canonical lower case.
        let (a, b) = (left.as_bytes()[0], right.as_bytes()[0]);
        let (a, b) = if a.is_ascii_uppercase() && b.is_ascii_uppercase() {
            (a, b)
        } else {
            (a.to_ascii_lowercase(), b.to_ascii_lowercase())
        };
        let delta = i32::from(b) - i32::from(a);
        return Ok((0..=delta.abs())
            .map(|i| ((i32::from(a) + i * delta.signum()) as u8 as char).to_string())
            .collect());
    }
    let invalid = || {
        Diagnostic::parse(
            line,
            0,
            format!("Invalid set range {token}: its ends must differ in one number only"),
        )
    };
    let (prefix, d1, suffix) = digits(left).ok_or_else(invalid)?;
    let (other, d2, last) = digits(right).ok_or_else(invalid)?;
    if !prefix.eq_ignore_ascii_case(other) || !suffix.eq_ignore_ascii_case(last) {
        return Err(invalid());
    }
    let a = d1.parse::<u64>().map_err(|_| invalid())?;
    let b = d2.parse::<u64>().map_err(|_| invalid())?;
    let size = a.abs_diff(b);
    if size > MAX_RANGE {
        return Err(Diagnostic::parse(
            line,
            0,
            format!(
                "Set range {token} expands to {} elements, exceeding maximum of {MAX_RANGE}",
                size as u128 + 1
            ),
        ));
    }
    let width = [d1, d2]
        .iter()
        .filter(|s| s.starts_with('0') && s.len() > 1)
        .map(|s| s.len())
        .max()
        .unwrap_or(0);
    if format!("{a:0width$}") != d1 || format!("{b:0width$}") != d2 {
        return Err(Diagnostic::parse(
            line,
            0,
            format!("Invalid set range {token}: its numbers have leading zeros of different width"),
        ));
    }
    Ok((0..=size)
        .map(|i| {
            let x = if a <= b { a + i } else { a - i };
            format!("{prefix}{x:0width$}{suffix}")
        })
        .collect())
}

/// Keep dynamic entry keys until the declaration pass. A set may have
/// been populated by an earlier item in this same statement or a load.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) enum Keys {
    Literal(Vec<Key>),
    Set(String),
    Group(Vec<Keys>),
    Join {
        left: Box<Keys>,
        right: Box<Keys>,
        pair: bool,
    },
}

fn product<T, U>(
    left: &[T],
    right: &[T],
    pair: bool,
    line: usize,
    mut join: impl FnMut(&T, &T) -> Result<U>,
) -> Result<Vec<U>> {
    let count = if pair {
        left.len().min(right.len())
    } else {
        left.len().saturating_mul(right.len())
    };
    if count > MAX_PRODUCT {
        return Err(Diagnostic::parse(
            line,
            0,
            format!(
                "{} times {} elements in one data entry, exceeding maximum of {MAX_PRODUCT}",
                left.len(),
                right.len()
            ),
        ));
    }
    let mut result = Vec::with_capacity(count);
    if pair {
        for (a, b) in left.iter().zip(right) {
            result.push(join(a, b)?);
        }
    } else if !right.is_empty() {
        for a in left {
            for b in right {
                result.push(join(a, b)?);
            }
        }
    }
    Ok(result)
}

fn combine(left: Vec<Key>, right: Vec<Key>, pair: bool, line: usize) -> Result<Vec<Key>> {
    product(&left, &right, pair, line, |a, b| {
        if a.len() + b.len() > 20 {
            return Err(Diagnostic::gap(line, "more than 20 labels in a data tuple"));
        }
        Ok(a.iter().chain(b).copied().collect())
    })
}

impl Keys {
    fn shown(&self, labels: &Labels) -> String {
        match self {
            Self::Set(name) => format!("#{name}"),
            Self::Literal(keys) => {
                let parts: Vec<_> = keys.iter().map(|k| labels.key(k).join(".")).collect();
                match parts.as_slice() {
                    [one] => one.clone(),
                    _ => format!("({})", parts.join(",")),
                }
            }
            Self::Group(group) => format!(
                "({})",
                group
                    .iter()
                    .map(|g| g.shown(labels))
                    .collect::<Vec<_>>()
                    .join(",")
            ),
            Self::Join { left, right, pair } => {
                let op = if *pair { ":" } else { "." };
                format!("{}{op}{}", left.shown(labels), right.shown(labels))
            }
        }
    }

    fn grouped(mut parts: Vec<Keys>, line: usize) -> Result<Self> {
        if parts.len() == 1 {
            return Ok(parts.remove(0));
        }
        if parts.iter().all(|p| matches!(p, Self::Literal(_))) {
            let mut out = Vec::new();
            for p in parts {
                if let Self::Literal(v) = p {
                    if v.len() + out.len() > MAX_PRODUCT {
                        return Err(Diagnostic::gap(line, "too many labels in tuple group"));
                    }
                    out.extend(v);
                }
            }
            return Ok(Self::Literal(out));
        }
        Ok(Self::Group(parts))
    }
    fn join(self, other: Self, pair: bool, line: usize) -> Result<Self> {
        Ok(match (self, other) {
            (Self::Literal(left), Self::Literal(right)) => {
                Self::Literal(combine(left, right, pair, line)?)
            }
            (left, right) => Self::Join {
                left: Box::new(left),
                right: Box::new(right),
                pair,
            },
        })
    }
    fn expand(&self, rt: &crate::runtime::Runtime<'_>, line: usize) -> Result<Vec<Key>> {
        match self {
            Self::Set(name) => {
                let set = rt.set(name).ok_or_else(|| {
                    Diagnostic::eval(line, format!("Unknown set '{name}' in data"))
                })?;
                Ok(set.elements.keys().cloned().collect())
            }
            Self::Group(group) => {
                let mut out = Vec::new();
                for part in group {
                    let more = part.expand(rt, line)?;
                    if more.len() + out.len() > MAX_PRODUCT {
                        return Err(Diagnostic::gap(line, "too many labels in tuple group"));
                    }
                    out.extend(more);
                }
                Ok(out)
            }
            Self::Join { left, right, pair } => {
                combine(left.expand(rt, line)?, right.expand(rt, line)?, *pair, line)
            }
            Self::Literal(v) => Ok(v.clone()),
        }
    }
}

pub(crate) fn expand(
    rt: &crate::runtime::Runtime<'_>,
    records: &[Record],
) -> Result<Option<Vec<Record>>> {
    if records.iter().all(|r| r.expansion.is_none()) {
        return Ok(None);
    }
    let mut out = Vec::new();
    for r in records {
        let keys = if let Some(part) = &r.expansion {
            part.expand(rt, r.line)?
        } else {
            vec![r.key.clone()]
        };
        if keys.len() + out.len() > MAX_PRODUCT {
            return Err(Diagnostic::gap(r.line, "too many data records"));
        }
        out.extend(keys.into_iter().map(|key| Record {
            line: r.line,
            key,
            text: r.text.clone(),
            value: r.value,
            expansion: None,
        }));
    }
    Ok(Some(out))
}

pub struct Data<'a> {
    pub source: &'a Source,
    pub labels: &'a mut Labels,
    pub acronyms: &'a [String],
    pub rest: &'a str,
    pub line: usize,
}
impl<'a> Data<'a> {
    fn fail(&self, msg: impl Into<String>) -> Diagnostic {
        Diagnostic::parse(self.line, 0, msg)
    }
    fn advance(&mut self, len: usize) -> &'a str {
        let (head, rest) = self.rest.split_at(len);
        self.line += head.as_bytes().iter().filter(|&&b| b == b'\n').count();
        self.rest = rest;
        head
    }
    fn skip(&mut self, pattern: impl Fn(char) -> bool) {
        self.advance(self.rest.len() - self.rest.trim_start_matches(pattern).len());
    }
    fn take(&mut self, c: char) -> bool {
        if self.rest.starts_with(c) {
            self.advance(c.len_utf8());
            true
        } else {
            false
        }
    }
    fn label(&mut self) -> Result<String> {
        let Some(ch) = self.rest.chars().next() else {
            return Err(self.fail("Expected label in data block"));
        };
        let label = if matches!(ch, '\'' | '"') {
            self.advance(1);
            let mut s = String::new();
            loop {
                let Some(i) = self.rest.find(ch) else {
                    return Err(self.fail("Unterminated quoted label in data block"));
                };
                s.push_str(self.advance(i));
                self.advance(1);
                if !self.take(ch) {
                    break;
                }
                s.push(ch);
            }
            s.trim_end().to_owned()
        } else {
            let n = self
                .rest
                .find(|c: char| c.is_whitespace() || ".:,()='\"*".contains(c))
                .unwrap_or(self.rest.len());
            if n == 0 {
                return Err(self.fail(format!(
                    "Unexpected character {} in data label",
                    quoted(&ch.to_string())
                )));
            }
            let atom = self.advance(n);
            if !ch.is_alphanumeric()
                || atom
                    .chars()
                    .any(|c| !(c.is_alphanumeric() || "_+-".contains(c)))
            {
                return Err(self.fail(format!("Label {} needs quotes: without them, a label has only letters, digits, '_', '+' and '-', and starts with a letter or digit",quoted(&atom.to_ascii_lowercase()))));
            }
            atom.to_owned()
        };
        let n = label.chars().count();
        if n > 63 {
            return Err(self.fail(format!(
                "Label {} has {n} characters; GAMS allows 63",
                quoted(&label)
            )));
        }
        Ok(label)
    }
    fn factor(&mut self, depth: usize, inner: Inner) -> Result<Choices<'a>> {
        if depth > 40 {
            return Err(too_deep(self.line));
        }
        if self.take('(') {
            return self.group(depth, inner);
        }
        self.atom().map(Choices::Plain)
    }

    fn atom(&mut self) -> Result<Keys> {
        let rest = self.rest;
        let name = rest.strip_prefix('#').or_else(|| {
            if !rest.get(..3)?.eq_ignore_ascii_case("set") {
                return None;
            }
            rest[3..].trim_start().strip_prefix('.')
        });
        if let Some(tail) = name {
            let tail = tail.trim_start();
            if tail.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_') {
                let n = tail
                    .find(|c: char| !c.is_alphanumeric() && c != '_')
                    .unwrap_or(tail.len());
                self.advance(rest.len() - tail.len() + n);
                return Ok(Keys::Set(tail[..n].to_ascii_lowercase()));
            }
        }
        let atom = rest
            .split(|c: char| c.is_whitespace() || ".:,()='\"".contains(c))
            .next()
            .unwrap_or_default();
        if atom.starts_with('*')
            || atom
                .split_once('*')
                .is_some_and(|(_, right)| right.contains('*'))
        {
            return Err(self.fail(format!(
                "Unexpected '*' in data label {}",
                quoted(&atom.to_ascii_lowercase())
            )));
        }
        let left = self.label()?;
        let tail = self.rest.trim_start_matches([' ', '\t']);
        if let Some(after) = tail.strip_prefix('*') {
            self.rest = after.trim_start_matches([' ', '\t']);
            if self.rest.is_empty() {
                return Err(self.fail(format!(
                    "Expected a label after '*' in the set range {}*",
                    quoted(&left)
                )));
            }
            let right = self.label()?;
            return Ok(Keys::Literal(
                range(&left, &right, self.line)?
                    .iter()
                    .map(|s| vec![self.labels.intern(s)])
                    .collect(),
            ));
        }
        Ok(Keys::Literal(vec![vec![self.labels.intern(&left)]]))
    }
    pub fn keys(&mut self, dim: usize, depth: usize) -> Result<Vec<Key>> {
        match self.expression(dim, depth, Inner::Table)? {
            Choices::Plain(Keys::Literal(keys)) => Ok(keys),
            _ => Err(self.fail("Set references (set.x, #x) are not supported in table data")),
        }
    }
    fn expression(&mut self, dim: usize, depth: usize, inner: Inner) -> Result<Choices<'a>> {
        let mut keys = self.factor(depth, inner)?;
        let mut joins = 0;
        loop {
            let tail = self.rest.trim_start_matches([' ', '\t']);
            let pair = tail.starts_with(':');
            if !pair && !tail.starts_with('.') {
                break;
            }
            if !pair
                && tail.len() != self.rest.len()
                && tail.as_bytes().get(1).is_some_and(u8::is_ascii_digit)
                && keys.first().is_none_or(|k| k.len() >= dim)
            {
                break;
            }
            self.rest = &tail[1..];
            self.skip(char::is_whitespace);
            let right = self.factor(depth, inner)?;
            joins += 1;
            if joins > 20 {
                return Err(too_deep(self.line));
            }
            keys = keys.join(right, pair, self.line)?;
        }
        Ok(keys)
    }
    fn text(&mut self, entry: &Choices<'_>) -> Result<String> {
        self.skip(|c| c == ' ' || c == '\t');
        let mut quote = None;
        let mut stop = self.rest.len();
        for (i, c) in self.rest.char_indices() {
            if c == '\n' || (quote.is_none() && c == ',') {
                stop = i;
                break;
            }
            if quote == Some(c) {
                quote = None;
            } else if quote.is_none()
                && matches!(c, '\'' | '"')
                && !(c == '\'' && crate::lexer::apostrophe(self.rest, i))
            {
                quote = Some(c);
            }
        }
        let s = self.advance(stop).trim();
        if let Some(q @ ('\'' | '"')) = s.chars().next() {
            let mut cursor = &s[1..];
            while let Some((_, rest)) = cursor.split_once(q) {
                if let Some(after) = rest.strip_prefix(q) {
                    cursor = after;
                } else {
                    if !rest.trim().is_empty() {
                        return Err(self.fail(format!(
                            "Unexpected {} after the text of element {}. Is a comma or a closing quote missing?",
                            quoted(rest.trim()), quoted(&entry.shown(self.labels)),
                        )));
                    }
                    break;
                }
            }
        }
        Ok(s.trim_matches(['\'', '"']).into())
    }
    pub fn numeric(&self, raw: &str, scalar: bool) -> Result<f64> {
        let modes = self.source.modes(self.line);
        let s = raw.trim();
        let x = if s.starts_with(['[', '{']) {
            crate::parser::constant(s, self.line, self.source)?
        } else if let Some(pos) = self
            .acronyms
            .iter()
            .position(|name| name.eq_ignore_ascii_case(s))
        {
            (pos + 1) as f64 * 1e301
        } else {
            arithmetic::constant(raw, self.line, self.source, true)?
        };
        if !scalar && x == 0.0 && modes.has(Mode::Eps) {
            Ok(EPS)
        } else {
            Ok(x)
        }
    }
    pub fn parse(&mut self, kind: SymbolKind, dim: usize, scalar: bool) -> Result<Vec<Record>> {
        let mut records = Vec::new();
        let mut seen = BTreeSet::new();
        let mut references = BTreeSet::new();
        let text = self.rest.trim();
        if text.is_empty() {
            if !self.source.modes(self.line).has(Mode::Empty) {
                return Err(
                    self.fail("Empty data statement: not allowed after $offEmpty (GAMS error 460)")
                );
            }
            return Ok(records);
        }
        if matches!(kind, SymbolKind::Eq | SymbolKind::Var) {
            return self.fields(kind, dim);
        }
        if scalar {
            let raw = self.rest;
            self.skip(char::is_whitespace);
            let value = self.numeric(raw, true)?;
            return Ok(vec![Record {
                expansion: None,
                line: self.line,
                key: vec![],
                value,
                text: String::new(),
            }]);
        }
        loop {
            self.skip(|c| c.is_whitespace() || c == ',');
            if self.rest.is_empty() {
                return Ok(records);
            }
            let line = self.line;
            let modes = self.source.modes(line);
            let inner = if kind == SymbolKind::Param {
                Inner::Number
            } else if modes.has(Mode::Embedded) {
                Inner::Text
            } else {
                Inner::None
            };
            let entry = self.expression(dim, 0, inner)?;
            let (outer, description, what) = if kind == SymbolKind::Set {
                (None, self.text(&entry)?, "Element")
            } else {
                (self.outer(&entry, line)?, String::new(), "Label")
            };
            for row in entry.rows() {
                let (value, text) = if kind == SymbolKind::Set {
                    (1.0, row.description(&description))
                } else {
                    (self.value(&row, outer, kind)?, String::new())
                };
                let Keys::Literal(keys) = row.keys else {
                    // A repeated set expression can be refused before its
                    // labels are known. Overlapping expansions are checked later.
                    if !references.insert(row.keys.clone()) && !modes.has(Mode::Multi) {
                        return Err(Diagnostic::parse(
                            line,
                            0,
                            format!(
                                "{what} {} appears more than once in the data of one statement. Remove one of them",
                                quoted(&row.keys.shown(self.labels))
                            ),
                        ));
                    }
                    if records.len() >= MAX_PRODUCT {
                        return Err(Diagnostic::gap(line, "too many data records"));
                    }
                    records.push(Record {
                        line,
                        key: vec![],
                        value,
                        text,
                        expansion: Some(Box::new(row.keys)),
                    });
                    continue;
                };
                for key in keys {
                    if kind == SymbolKind::Param && key.len() < dim {
                        return Err(self.fail(format!(
                            "Parameter data entry {} has dimension {}, expected {dim}",
                            quoted(&self.labels.key(&key).join(".")),
                            key.len()
                        )));
                    }
                    if !seen.insert(key.clone()) && !modes.has(Mode::Multi) {
                        return Err(Diagnostic::parse(
                            line,
                            0,
                            format!(
                                "{what} {} appears more than once in the data of one statement. Remove one of them",
                                quoted(&self.labels.key(&key).join("."))
                            ),
                        ));
                    }
                    if records.len() >= MAX_PRODUCT {
                        return Err(Diagnostic::gap(line, "too many data records"));
                    }
                    records.push(Record {
                        expansion: None,
                        line,
                        key,
                        value,
                        text: text.clone(),
                    });
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn deferred_sets_and_matching() {
        let src = "Set i /a,b/, j /x,y,z/, k(i,j) / #i:set.j /; parameter p(i,j) / #i.#j 2 /; scalar s; s=sum(k,p(k));";
        let result = crate::run(&crate::Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["s"]["records"][0][1], 4.,
            "{result}"
        );
        assert_eq!(
            result["state"]["labels"],
            serde_json::json!(["a", "b", "x", "y", "z"])
        );
    }
    #[test]
    fn letter_ranges_fold_mixed_endpoints_before_expansion() {
        assert_eq!(range("A", "c", 1).unwrap(), ["a", "b", "c"]);
        assert_eq!(range("a", "C", 1).unwrap(), ["a", "b", "c"]);
        assert_eq!(range("C", "a", 1).unwrap(), ["c", "b", "a"]);
        assert_eq!(range("C", "A", 1).unwrap(), ["C", "B", "A"]);
        assert_eq!(range("X1", "x3", 1).unwrap(), ["X1", "X2", "X3"]);
        for (left, right) in [("A", "a"), ("a", "A")] {
            let err = range(left, right, 8).unwrap_err();
            assert_eq!(err.line, 8);
            assert_eq!(
                err.message,
                "Invalid set range 'a*a': its ends must differ in one number only"
            );
        }
    }

    #[test]
    fn padded_ranges_and_limits() {
        assert_eq!(range("y03", "y01", 1).unwrap(), ["y03", "y02", "y01"]);
        assert!(range("1", "1000000000", 3).is_err());
        assert!(range("y01", "y2", 1).is_err());
    }
    #[test]
    fn cross_and_match() {
        let mut labels = Labels::default();
        let src = Source::default();
        let mut reader = Data {
            source: &src,
            labels: &mut labels,
            acronyms: &[],
            line: 1,
            rest: "(a,b).(c,d), (a,b):(e,f)",
        };
        let data = reader.parse(SymbolKind::Set, 2, false).unwrap();
        assert_eq!(data.len(), 6);
        assert_eq!(labels.key(&data[4].key), ["a", "e"]);
        assert_eq!(labels.key(&data[5].key), ["b", "f"]);
    }

    #[test]
    fn invalid_ranges_point_to_the_entire_atom() {
        for name in ["*3", "1**3", "a1*b2*c3"] {
            let v = crate::run(&crate::Job {
                source: format!("set s / {name} /;"),
                ..Default::default()
            });
            assert_eq!(
                v["error"]["message"],
                format!("Unexpected '*' in data label '{name}'"),
                "{v}"
            );
        }
    }
}
