//! Scenario overrides apply once, after all compile-time loads. Indexed
//! inputs may be JSON objects or ordered pairs with explicit tuple keys.
use super::Runtime;
use crate::ast::{Declaration, Statement, SymbolKind};
use crate::error::{Diagnostic, Result};
use serde_json::Value;
use std::collections::BTreeMap;

fn scalar(v: &Value) -> Option<f64> {
    v.as_f64()
        .or_else(|| v.as_bool().map(|b| if b { 1. } else { 0. }))
}
fn part(s: &str) -> String {
    s.trim().to_ascii_lowercase()
}
fn quoted_parts(s: &str) -> Option<Vec<String>> {
    let mut parts = vec![];
    let mut next = String::new();
    let mut quote = None;
    let mut it = s.chars().peekable();
    while let Some(c) = it.next() {
        if let Some(q) = quote {
            if q == c {
                if it.peek() == Some(&q) {
                    it.next();
                    next.push(c);
                } else {
                    quote = None;
                }
            } else {
                next.push(c);
            }
        } else if matches!(c, '\'' | '"') {
            quote = Some(c);
        } else if c == '.' {
            parts.push(part(&next));
            next.clear();
        } else {
            next.push(c);
        }
    }
    parts.push(part(&next));
    quote.is_none().then_some(parts)
}
impl Runtime<'_> {
    fn override_key(&self, raw: &str, domain: &[String], line: usize) -> Result<Vec<String>> {
        let width = self.dimension(domain);
        if width == 0 && raw.is_empty() {
            return Ok(vec![]);
        }
        if width <= 1 {
            return Ok(vec![part(raw)]);
        }
        if raw.contains(['\'', '"'])
            && let Some(parts) = quoted_parts(raw)
            && parts.len() == width
        {
            return Ok(parts);
        }
        let parts = raw.split('.').map(part).collect::<Vec<_>>();
        if parts.len() <= width {
            return Ok(parts);
        }
        // More periods than dimensions can indicate a dotted label.
        // Count possible splits up to two, retaining the unique match.
        if parts.len() > 256 || raw.len() > 16384 {
            return Err(Diagnostic::gap(line, "long dotted parameter override"));
        }
        let mut domains = Vec::new();
        for d in domain {
            if let Some(set) = self.set(d)
                && set.dim > 1
            {
                if set.domain.len() == set.dim {
                    domains.extend(set.domain.iter().map(String::as_str));
                } else {
                    domains.extend(std::iter::repeat_n("*", set.dim));
                }
            } else {
                domains.push(d.as_str());
            }
        }
        let mut offsets = vec![0];
        offsets.extend(raw.match_indices('.').map(|(i, _)| i + 1));
        offsets.push(raw.len() + 1);
        let mut prev = BTreeMap::from([(0usize, Some(Vec::<String>::new()))]);
        for (i, d) in domains.iter().enumerate() {
            let mut next = BTreeMap::new();
            for (start, prefix) in prev {
                for n in start + 1..=parts.len() - (width - i - 1) {
                    let name = part(&raw[offsets[start]..offsets[n] - 1]);
                    if self.root(d) != "*"
                        && self.set(d).is_some_and(|s| {
                            self.labels
                                .find(&name)
                                .is_none_or(|id| !s.elements.contains_key(&[id][..]))
                        })
                    {
                        continue;
                    }
                    next.entry(n).and_modify(|v| *v = None).or_insert_with(|| {
                        prefix.as_ref().map(|x| {
                            let mut v = x.clone();
                            v.push(name);
                            v
                        })
                    });
                }
            }
            prev = next;
        }
        Ok(prev.remove(&parts.len()).flatten().unwrap_or(parts))
    }
    fn override_parameter(&mut self, item: &Declaration, value: &Value) -> Result<()> {
        let name = &item.name;
        let line = item.line;
        let Some(p) = self.params.get(name) else {
            return Ok(());
        };
        let domain = p.domain.clone();
        let incompatible = || {
            Diagnostic::eval(
                line,
                format!("Incompatible override type for parameter '{name}'"),
            )
        };
        let mut rows = Vec::new();
        if let Some(x) = scalar(value).filter(|_| domain.is_empty()) {
            rows.push((vec![], x));
        } else if item.subtype == "scalar" {
            return Err(incompatible());
        } else {
            let number = |v: &Value| {
                scalar(v)
                    .or_else(|| v.as_str()?.parse().ok())
                    .ok_or_else(incompatible)
            };
            match value {
                Value::Object(records) => {
                    for (k, v) in records {
                        rows.push((self.override_key(k, &domain, line)?, number(v)?));
                    }
                }
                Value::Array(records) => {
                    for row in records {
                        let [key, v] = row.as_array().ok_or_else(incompatible)?.as_slice() else {
                            return Err(incompatible());
                        };
                        // A pair list preserves both kinds of key in a
                        // mixed mapping. Only a text key needs splitting.
                        let key = match key {
                            Value::String(s) => self.override_key(s, &domain, line)?,
                            Value::Array(parts) => parts
                                .iter()
                                .map(|v| v.as_str().map(part).unwrap_or_else(|| v.to_string()))
                                .collect(),
                            _ => return Err(incompatible()),
                        };
                        rows.push((key, number(v)?));
                    }
                }
                _ => return Err(incompatible()),
            }
        }
        let mut values = Vec::with_capacity(rows.len());
        for (labels, number) in rows {
            let key = labels
                .iter()
                .map(|s| self.labels.to_mut().detached(s))
                .collect::<Vec<_>>();
            self.validate_key(name, &domain, &key, line, false)?;
            values.push((key, number));
        }
        if let Some(p) = self.params.get_mut(name) {
            for (key, x) in values {
                p.set(key, x);
            }
            p.given = true;
            p.data = true;
        }
        Ok(())
    }
    pub(super) fn apply_overrides(
        &mut self,
        values: &serde_json::Map<String, Value>,
    ) -> Result<()> {
        if values.is_empty() {
            return Ok(());
        }
        let mut declared = BTreeMap::new();
        for stmt in &self.program.statements {
            if let Statement::Declare(items) = stmt {
                for d in items.iter().filter(|d| d.kind == SymbolKind::Param) {
                    // A bare declaration keeps what an earlier program computed.
                    let loaded = || {
                        self.source
                            .batches
                            .iter()
                            .any(|b| b.entries.iter().any(|e| e.name == d.name))
                    };
                    let done = self.options.context.as_ref();
                    if d.data.is_some()
                        || done.is_none_or(|c| !c.overridden.contains(&d.name))
                        || loaded()
                    {
                        declared.insert(d.name.as_str(), d);
                    }
                }
            }
        }
        if self.options.cli_options.is_some() {
            let unknown = values
                .keys()
                .filter(|k| !declared.contains_key(k.as_str()))
                .map(|k| format!("'{k}'"))
                .collect::<Vec<_>>();
            if !unknown.is_empty() {
                let names = unknown.join(", ");
                let available = if declared.is_empty() {
                    "(none)".to_owned()
                } else {
                    declared.keys().copied().collect::<Vec<_>>().join(", ")
                };
                return Err(Diagnostic::new(
                    "CallOptionError",
                    0,
                    0,
                    format!(
                        "Unknown parameter(s) in --param: {names}. Available parameters: {available}"
                    ),
                ));
            }
        }
        for (name, value) in values {
            if let Some(d) = declared.get(name.to_ascii_lowercase().as_str()) {
                self.override_parameter(d, value)?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::{Value, json};
    fn override_data(source: &str, values: Value) -> Value {
        run(&Job {
            source: source.into(),
            options: Options {
                param_overrides: Some(values),
                ..Default::default()
            },
        })
    }
    #[test]
    fn overrides_follow_all_declarations_and_precede_execution() {
        let a = override_data(
            "set i /a,b/; parameter p(i) /a 1,b 2/; scalar m,r; r=sum(i,p(i))*m;",
            json!({"M":3,"p":[[["B"],5]],"other":1}),
        );
        assert_eq!(
            a["state"]["params"]["r"]["records"],
            json!([[[], 18.]]),
            "{a}"
        );
    }
    #[test]
    fn text_and_tuple_override_keys_keep_distinct_boundaries_and_order() {
        let out = override_data(
            "set i /'a.1',b/,j/x,y/; parameter p(i,j); scalar t; t=sum((i,j),p(i,j));",
            json!({"p":[["a.1.x",100],[["b","y"],200]]}),
        );
        assert_eq!(
            out["state"]["params"]["t"]["records"],
            json!([[[], 300.]]),
            "{out}"
        );
        let out = override_data(
            "set i /'a.1',b/,j/x,y/; parameter p(i,j);",
            json!({"p":[[["a.1","x"],100],["a.1.x",3]]}),
        );
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["a.1", "x"], 3.]]),
            "{out}"
        );
        let out = override_data("set i /a/; parameter p(i);", json!({"p":[[null,1]]}));
        assert_eq!(
            out["error"]["message"],
            "Incompatible override type for parameter 'p'"
        );
    }

    #[test]
    fn dotted_labels_and_unknown_universe_members() {
        let a = override_data(
            "set i /'v1.0'/, j /c/; parameter p(i,j),q(*);",
            json!({"p":{"v1.0.c":1},"q":{"TR":2}}),
        );
        assert_eq!(
            a["state"]["params"]["p"]["records"],
            json!([[["v1.0", "c"], 1.]]),
            "{a}"
        );
        assert_eq!(a["state"]["params"]["q"]["records"], json!([[["tr"], 2.]]));
        assert_eq!(a["state"]["labels"], json!(["v1.0", "c"]));
        let b = override_data("set i /a/; parameter p(i);", json!({"p":{"TR":4}}));
        assert_eq!(
            b["error"]["message"],
            "Domain violation for 'p': 'tr' is not a member of set 'i'"
        );
    }
}
