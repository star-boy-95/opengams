//! Replacing a domain can remove records of dependent subsets and, in
//! turn, of symbols over those subsets. Propagate only the deleted keys.
use super::Runtime;
use crate::ast::Key;
use crate::error::{Diagnostic, Result};
use crate::gdx::Symbol;
use std::collections::HashSet;

impl Runtime<'_> {
    pub(super) fn replace_domain(
        &mut self,
        name: &str,
        symbol: &Symbol,
        keep: Option<HashSet<&str>>,
        line: usize,
    ) -> Result<()> {
        let new = symbol.records.iter().map(|(k, _)| k).collect();
        self.retain_domain(name, new, keep, line)
    }
    /// The first symbol in the order of names that has this set as a domain.
    pub(crate) fn dependent(&self, set: &str) -> Option<&str> {
        self.sets
            .keys()
            .chain(self.params.keys())
            .chain(self.vars.keys())
            .chain(self.eqs.keys())
            .filter(|&name| {
                self.meta(name)
                    .is_some_and(|(_, domain)| domain.iter().any(|d| self.root(d) == set))
            })
            .min()
            .map(String::as_str)
    }
    pub(crate) fn retain_domain(
        &mut self,
        name: &str,
        mut new: HashSet<&Key>,
        keep: Option<HashSet<&str>>,
        line: usize,
    ) -> Result<()> {
        let Some(set) = self.sets.get(name) else {
            return Ok(());
        };
        // Of several candidates a singleton set keeps the first one.
        if set.singleton {
            new = new.into_iter().min().into_iter().collect();
        }
        let removed: HashSet<Key> = set
            .elements
            .keys()
            .filter(|k| !new.contains(k))
            .cloned()
            .collect();
        if removed.is_empty() {
            return Ok(());
        }
        let mut names: Vec<_> = self
            .sets
            .keys()
            .chain(self.params.keys())
            .chain(self.vars.keys())
            .chain(self.eqs.keys())
            .cloned()
            .collect();
        // Keep the diagnostic order of the declaration groups even when
        // the program's maps are sorted by name.
        let mut rank = std::collections::HashMap::new();
        for stmt in &self.program.statements {
            if let crate::ast::Statement::Declare(items) = stmt {
                for item in items {
                    let n = rank.len();
                    rank.entry(&item.name).or_insert(n);
                }
            }
        }
        names.sort_by_key(|key| (self.meta(key).map(|(k, _)| k as u8), rank.get(key).copied()));
        let mut queue = vec![(name.to_owned(), removed)];
        while let Some((parent, removed)) = queue.pop() {
            for other in &names {
                if other == &parent
                    || keep
                        .as_ref()
                        .is_some_and(|skip| skip.contains(other.as_str()))
                {
                    continue;
                }
                let Some((_, domain)) = self.meta(other) else {
                    continue;
                };
                if !domain.iter().any(|d| self.root(d) == parent) {
                    continue;
                }
                let mut slices = Vec::new();
                let mut start = 0;
                for d in domain {
                    let end = start + self.set(d).map_or(1, |s| s.dim.max(1));
                    if self.root(d) == parent {
                        slices.push(start..end);
                    }
                    start = end;
                }
                let affected = |key: &Key| {
                    slices
                        .iter()
                        .any(|r| key.get(r.clone()).is_some_and(|s| removed.contains(s)))
                };
                let mut gone = HashSet::new();
                if let Some(s) = self.sets.get(other) {
                    gone.extend(s.elements.keys().filter(|k| affected(k)).cloned());
                } else if let Some(p) = self.params.get(other) {
                    gone.extend(p.values.keys().filter(|k| affected(k)).cloned());
                } else if let Some(f) = self.field(other) {
                    gone.extend(
                        f.values
                            .iter()
                            .flat_map(|v| v.keys())
                            .filter(|k| affected(k))
                            .cloned(),
                    );
                }
                if gone.is_empty() {
                    continue;
                }
                if keep.is_some() {
                    return Err(Diagnostic::eval(
                        line,
                        format!(
                            "$loadR removes elements of set '{parent}', the domain of '{other}', which has records over them. Write $onMultiR to remove these records too, or $loadM to keep the elements"
                        ),
                    ));
                }
                if let Some(set) = self.sets.get_mut(other) {
                    set.elements.retain(|k, _| !gone.contains(k));
                    set.invalidate();
                    queue.push((other.clone(), gone));
                } else if let Some(p) = self.params.get_mut(other) {
                    p.reverse.invalidate();
                    p.invalidate_fast();
                    p.values.retain(|k, _| !gone.contains(k));
                    p.value_version = p.value_version.wrapping_add(1);
                    p.structure_version = p.structure_version.wrapping_add(1);
                } else if let Some(f) = self.vars.get_mut(other).or_else(|| self.eqs.get_mut(other))
                {
                    f.drop_keys(&gone);
                    f.bump_all_structure();
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn replacing_a_singleton_set_removes_dependent_records() {
        let left = |initial, replace: &str| {
            let v = run(&Job {
                source: format!(
                    "set i/a,b/; singleton set s(i) /{initial}/; alias(s,t); parameter p(t) /{initial} 3/;\n$offStrictSingleton\n$onMultiR\n{replace}"
                ),
                ..Default::default()
            });
            v["state"]["params"]["p"]["records"]
                .as_array()
                .unwrap_or_else(|| panic!("{replace}: {v}"))
                .len()
        };
        for decl in [
            "singleton set s(i) /a/;",
            "singleton set s(i) /b,a/;",
            "set k(s<) /a/;",
        ] {
            assert_eq!(left("b", decl), 0, "{decl}");
            assert_eq!(left("a", decl), 1, "{decl}");
        }
        assert_eq!(left("b", "$clear s"), 0);
    }
    #[test]
    fn a_set_that_becomes_a_singleton_keeps_one_element() {
        let v = run(&Job {
            source: "set i/a,b/, s(i)/a,b/; parameter p(s) /a 3,b 4/;\n$offStrictSingleton\n$onMultiR\nsingleton set s(i) /b,a/;".into(),
            ..Default::default()
        });
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a"], 3.]]),
            "{v}"
        );
    }
    #[test]
    fn reduction_is_transitive() {
        let src = "set i /a,b/, s(i) /a,b/; parameter p(s) /a 3,b 4/;\n$onMultiR\n$clear i";
        let result = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["p"]["records"],
            json!([]),
            "{result}"
        );
    }
}
