//! Emit an ordered, indented OGDX document directly from the sparse stores.
//! The binary representation loses the distinction between an omitted
//! equation bound and an explicit default, which JSON files preserve.
use super::{ACRONYM, FileResult, NA, quoted, repr, special};
use crate::ast::{Label, LoadItem};
use crate::fields::{LOWER, NAMES, SCALE};
use crate::runtime::Runtime;
use std::collections::HashSet;
use std::fmt::Write;

#[derive(Default)]
struct Writer {
    out: String,
    indent: usize,
    first: bool,
}
impl Writer {
    fn begin(&mut self, open: char) {
        self.out.push(open);
        self.indent += 2;
        self.first = true;
    }
    fn line(&mut self) {
        self.out.push('\n');
        self.out.extend(std::iter::repeat_n(' ', self.indent));
    }
    fn element(&mut self) {
        if !self.first {
            self.out.push(',');
        }
        self.line();
        self.first = false;
    }
    fn key(&mut self, name: &str) {
        self.element();
        self.string(name);
        self.out.push_str(": ");
    }
    fn close(&mut self, end: char) {
        self.indent -= 2;
        if !self.first {
            self.line();
        }
        self.out.push(end);
        self.first = false;
    }
    fn string(&mut self, s: &str) {
        self.out.push('"');
        for c in s.chars() {
            match c {
                '\n' => self.out.push_str("\\n"),
                '\r' => self.out.push_str("\\r"),
                '\t' => self.out.push_str("\\t"),
                '\x08' => self.out.push_str("\\b"),
                '\x0c' => self.out.push_str("\\f"),
                '"' | '\\' => {
                    self.out.push('\\');
                    self.out.push(c);
                }
                ' '..='~' => self.out.push(c),
                other => {
                    for unit in other.encode_utf16(&mut [0; 2]) {
                        let _ = write!(self.out, "\\u{unit:04x}");
                    }
                }
            }
        }
        self.out.push('"');
    }
    fn strings<'a>(&mut self, values: impl IntoIterator<Item = &'a str>) {
        self.begin('[');
        for s in values {
            self.element();
            self.string(s);
        }
        self.close(']');
    }
    fn text(&mut self, name: &str, text: &str) {
        self.key(name);
        self.string(text);
    }
    fn numeric(&mut self, x: f64, acronyms: &[String], eps_zero: bool) -> FileResult<()> {
        if x.is_nan() {
            self.string(if x.to_bits() == NA.to_bits() {
                "NA"
            } else {
                "UNDF"
            });
        } else if x.is_infinite() {
            self.string(if x > 0. { "+INF" } else { "-INF" });
        } else if x >= ACRONYM {
            let n = (x / ACRONYM).round_ties_even() as usize;
            let name = acronyms
                .get(n.saturating_sub(1))
                .filter(|_| x == ACRONYM * n as f64)
                .ok_or_else(|| format!("{} is in the range OGDX reserves for acronyms", repr(x)))?;
            if special(name).is_some() {
                return Err(format!(
                    "OGDX files cannot hold the acronym {}, which has the name of a special value",
                    quoted(name)
                ));
            }
            self.string(name);
        } else if x == 0. {
            if x.is_sign_negative() && !eps_zero {
                self.string("EPS");
            } else {
                self.out.push_str("0.0");
            }
        } else {
            self.out.push_str(&repr(x));
        }
        Ok(())
    }
}

impl Runtime<'_> {
    pub(crate) fn ogdx(&self, items: &[LoadItem], eps_zero: bool) -> FileResult<Vec<u8>> {
        if items
            .iter()
            .any(|i| !i.source.eq_ignore_ascii_case(&i.target))
        {
            return Err("Symbols can only be renamed in GDX files, not in OGDX JSON".into());
        }
        let mut want = HashSet::new();
        for item in items {
            let key = item.target.to_ascii_lowercase();
            if self.meta(&key).is_none() && !self.aliases.contains_key(&key) {
                return Err(format!("Cannot unload undeclared symbol {}", quoted(&key)));
            }
            want.insert(key);
        }
        let all = want.is_empty();
        let ordered = self.symbols_in_order(false);
        let mut out = Writer::default();
        let mut used = vec![false; self.labels.spelling.len()];
        if all && self.aliases.keys().any(|s| self.root(s) == "*") {
            used.fill(true);
        }
        let mut put_key = |out: &mut Writer, key: &[Label]| {
            out.strings(key.iter().map(|&id| {
                used[id as usize] = true;
                self.labels.spelling[id as usize].as_str()
            }));
        };
        let names = &self.program.acronyms;
        out.begin('{');
        out.text("format", "ogdx");
        out.text("version", "1.0");
        out.text("title", &self.source.title);
        for group in ["sets", "parameters", "variables", "equations"] {
            out.key(group);
            out.begin('{');
            for item in &ordered {
                let name = &item.target;
                if !all && !want.contains(name) || all && self.aliases.contains_key(name) {
                    continue;
                }
                let root = self.root(name);
                if root == "*" {
                    return Err(format!(
                        "{} is an alias of the universe, which only GDX files can hold",
                        quoted(name)
                    ));
                }
                let Some((kind, domain)) = self.meta(root) else {
                    continue;
                };
                if group
                    != match kind {
                        crate::gdx::Kind::Set => "sets",
                        crate::gdx::Kind::Parameter => "parameters",
                        crate::gdx::Kind::Variable => "variables",
                        crate::gdx::Kind::Equation => "equations",
                        crate::gdx::Kind::Alias => continue,
                    }
                {
                    continue;
                }
                out.key(&self.spelling(name));
                out.begin('{');
                out.key("domain");
                let flat = self.file_domain(domain, self.dimension(domain));
                out.strings(flat.iter().map(String::as_str));
                if let Some(set) = self.sets.get(root) {
                    out.text("description", &set.description);
                    out.key("elements");
                    out.begin('[');
                    for key in set.elements.keys() {
                        out.element();
                        put_key(&mut out, key);
                    }
                    out.close(']');
                    if set.elements.values().any(|text| !text.is_empty()) {
                        out.key("texts");
                        out.strings(set.elements.values().map(String::as_str));
                    }
                    if set.singleton {
                        out.key("singleton");
                        out.out.push_str("true");
                    }
                } else if let Some(p) = self.params.get(root) {
                    out.text("description", &p.description);
                    out.key("is_scalar");
                    out.out
                        .push_str(if p.domain.is_empty() { "true" } else { "false" });
                    out.key("values");
                    out.begin('[');
                    for (key, &x) in &p.values {
                        out.element();
                        out.begin('{');
                        out.key("key");
                        put_key(&mut out, key);
                        out.key("value");
                        out.numeric(x, names, eps_zero)?;
                        out.close('}');
                    }
                    out.close(']');
                } else if let Some(f) = self.field(root) {
                    out.text("type", &f.kind);
                    out.text("description", &f.description);
                    out.key("records");
                    out.begin('[');
                    for key in f.keys() {
                        out.element();
                        out.begin('{');
                        out.key("key");
                        put_key(&mut out, key);
                        for (i, field) in NAMES.iter().enumerate() {
                            if i < LOWER
                                || !f.equation && i < SCALE
                                || f.values[i].contains_key(key)
                            {
                                out.key(field);
                                out.numeric(f.get(i, key), names, eps_zero)?;
                            }
                        }
                        out.close('}');
                    }
                    out.close(']');
                }
                out.close('}');
            }
            out.close('}');
        }
        if !names.is_empty() {
            out.key("acronyms");
            out.strings(
                names
                    .iter()
                    .filter(|s| special(s).is_none())
                    .map(String::as_str),
            );
        }
        if used.iter().any(|&v| v) {
            out.key("labels");
            out.strings(
                self.labels
                    .spelling
                    .iter()
                    .zip(used)
                    .filter_map(|(s, yes)| yes.then_some(s.as_str())),
            );
        }
        out.close('}');
        Ok(out.out.into_bytes())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_json_spelling() {
        let mut out = Writer::default();
        out.begin('{');
        out.key("test");
        out.strings(["ä", "🌱", "\n"]);
        out.key("zero");
        out.numeric(-0., &[], false).unwrap();
        out.key("empty");
        out.begin('[');
        out.close(']');
        out.close('}');
        assert_eq!(
            out.out,
            r#"{
  "test": [
    "\u00e4",
    "\ud83c\udf31",
    "\n"
  ],
  "zero": "EPS",
  "empty": []
}"#
        );
    }
    #[test]
    fn reserved_values() {
        let mut out = Writer::default();
        assert!(out.numeric(1e301, &["Na".into()], false).is_err());
        assert!(out.numeric(2e301, &["red".into()], false).is_err());
        out.numeric(1e301, &["red".into()], false).unwrap();
        assert_eq!(out.out, "\"red\"");
    }
}
