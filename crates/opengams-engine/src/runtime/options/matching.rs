//! A comma forms a product and a colon pairs the result so far with
//! another set. Work backwards from the final row count: even a huge
//! product can be followed by a match with just a handful of elements.
use crate::error::{Diagnostic, Result};
use crate::runtime::{MAX_ASSIGNMENT_RECORDS, Runtime};
use std::collections::BTreeMap;

impl Runtime<'_> {
    pub(super) fn match_indices(
        &mut self,
        name: &str,
        groups: &[Vec<String>],
        line: usize,
    ) -> Result<()> {
        let root = self.root(name).to_owned();
        let Some(target) = self.sets.get(&root) else {
            return Err(Diagnostic::eval(
                line,
                format!("Option index matching {name}(...) requires a declared set"),
            ));
        };
        let mut sources = Vec::new();
        let mut rows = 1_usize;
        let mut dim = 0;
        for group in groups {
            for (n, index) in group.iter().enumerate() {
                let (set, identity) = if let Some(set) = self.set(index) {
                    (set, false)
                } else if index == "sameas"
                    && let Some(set) = self.set("*")
                {
                    (set, true)
                } else {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Unknown set '{index}' in option {name}(...)"),
                    ));
                };
                dim += if identity { 2 } else { set.dim.max(1) };
                rows = if n == 0 {
                    rows.saturating_mul(set.elements.len())
                } else {
                    rows.min(set.elements.len())
                };
                sources.push((set, n == 0, identity));
            }
        }
        let expected = if target.domain.is_empty() {
            target.elements.keys().next().map(Vec::len)
        } else {
            Some(self.dimension(&target.domain))
        };
        if let Some(expected) = expected
            && expected != dim
        {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Option {name}(...): index arity mismatch (expected {expected}, got {dim})"
                ),
            ));
        }
        if dim > 20 {
            return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
        }
        if rows > MAX_ASSIGNMENT_RECORDS {
            return Err(Diagnostic::gap(line, "assignment record limit"));
        }
        let mut members = BTreeMap::new();
        if rows != 0 {
            // A product repeats each earlier row once for every member
            // of the new set. A match preserves the earlier row number.
            let mut stride = 1_usize;
            let mut axes = Vec::new();
            for (set, product, identity) in sources.into_iter().rev() {
                let keys = set
                    .elements
                    .keys()
                    .take(rows.div_ceil(stride))
                    .collect::<Vec<_>>();
                axes.push((keys, stride, identity));
                if product {
                    stride = stride.saturating_mul(set.elements.len());
                }
            }
            for row in 0..rows {
                let mut key = Vec::with_capacity(dim);
                for (keys, stride, identity) in axes.iter().rev() {
                    // rows > 0 implies that every factor is nonempty.
                    let part = keys[(row / stride) % keys.len()];
                    key.extend_from_slice(part);
                    if *identity {
                        key.extend_from_slice(part);
                    }
                }
                if !target.domain.is_empty() {
                    self.validate_key(&root, &target.domain, &key, line, false)?;
                }
                members.insert(key, String::new());
            }
        }
        self.replace_members(&root, members, Some(dim), line)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }

    #[test]
    fn match_uses_prefix_of_product_and_accepts_tuple_sets() {
        let result = sample(
            "set i /a,b/, j /c,d/, k /x,y,z/, l /u,v/, s, t(*,*,*,*); option s(i,j:k), t(s:l);",
        );
        let sets = &result["state"]["sets"];
        assert_eq!(sets["s"]["domain"], json!(["*", "*", "*"]), "{result}");
        assert_eq!(
            sets["s"]["records"],
            json!([
                [["a", "c", "x"], ""],
                [["a", "d", "y"], ""],
                [["b", "c", "z"], ""]
            ])
        );
        assert_eq!(
            sets["t"]["records"],
            json!([[["a", "c", "x", "u"], ""], [["a", "d", "y", "v"], ""]])
        );
    }

    #[test]
    fn match_limits_intermediate_products_even_on_overflow() {
        let result = sample("set i /a1*a100/, j /b1*b2/, s; option s(i,i,i,i,i,i,i,i,i,i:j);");
        let records = &result["state"]["sets"]["s"]["records"];
        assert_eq!(records.as_array().map(Vec::len), Some(2), "{result}");
        assert_eq!(records[1][0][9], "a2");
        assert_eq!(records[1][0][10], "b2");
        let empty = sample("set i /a/, j, s; option s(i:j);");
        assert_eq!(empty["state"]["sets"]["s"]["domain"], json!(["*", "*"]));
    }

    #[test]
    fn match_checks_target_and_domains_before_replacement() {
        for (src, message) in [
            (
                "set i /a/, s(i);\noption s(i:i);",
                "Option s(...): index arity mismatch (expected 1, got 2)",
            ),
            (
                "set i /a/, j /b/, s(i);\noption s(j);",
                "Domain violation for 's': 'b' is not a member of set 'i'",
            ),
            (
                "set i /a/;\noption s(j); set s,j;",
                "Undeclared symbol 's' (GAMS error 140). Declare it before this line",
            ),
        ] {
            let out = sample(src);
            assert_eq!(out["error"]["line"], 2, "{out}");
            assert_eq!(out["error"]["message"], message);
        }
    }

    #[test]
    fn singleton_assignments_and_matching_use_entry_order() {
        for statement in ["s(i)=yes;", "option s(i);"] {
            let declarations = "set i /z,a/; singleton set s(i) /a/;";
            let strict = sample(&format!("{declarations} {statement}"));
            assert_eq!(
                strict["error"]["message"],
                "Multiple assignment to singleton set 's' not allowed (see option strictSingleton)"
            );
            let relaxed = sample(&format!(
                "{declarations} option strictSingleton=0; {statement}"
            ));
            assert_eq!(
                relaxed["state"]["sets"]["s"]["records"],
                json!([[["z"], ""]]),
                "{relaxed}"
            );
        }
    }
}
