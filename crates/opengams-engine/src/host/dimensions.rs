//! An empty symbol without a domain may still have a known arity. Embedded
//! Python uses it to distinguish a tuple key from a label with its text.
//! Inspect symbol uses, including those after the section. These hints do
//! not declare new domains or mutate the live program.
use super::Reply;
use crate::ast::{Control, Expr, Loop, PutItem, Reference, Statement};
use crate::error::quoted;
use crate::runtime::Runtime;
use std::cell::Cell;
use std::collections::{HashMap, HashSet};

#[derive(Default)]
pub(super) struct Dimensions {
    stated: HashMap<String, usize>,
    too_wide: Cell<bool>,
}

impl Runtime<'_> {
    pub(crate) fn open_dimension(&self, name: &str) -> bool {
        if let Some(s) = self.sets.get(name) {
            s.domain.is_empty() && s.elements.is_empty()
        } else if let Some(p) = self.params.get(name) {
            p.domain.is_empty() && !p.data && !p.scalar && p.values.is_empty()
        } else {
            self.field(name).is_some_and(|f| {
                f.domain.is_empty() && !f.scalar && f.values.iter().all(|v| v.is_empty())
            })
        }
    }
}

impl Dimensions {
    pub(super) fn get(&self, name: &str) -> Option<usize> {
        self.stated.get(name).copied()
    }

    pub(super) fn for_host(&self, name: &str) -> Option<usize> {
        let dim = self.get(name)?;
        if dim > 20 {
            self.too_wide.set(true);
            return None;
        }
        Some(dim)
    }

    pub(super) fn too_wide(&self) -> bool {
        self.too_wide.get()
    }

    pub(super) fn inspect(rt: &Runtime<'_>) -> Self {
        let mut stated = HashMap::new();
        let mut ordered = HashSet::new();
        let mut whole = HashSet::new();
        let mut refs: Vec<&Reference> = Vec::new();
        for (name, s) in rt.sets.iter() {
            if let Some(dim) = s.stated_dim {
                stated.insert(name.clone(), dim);
            }
        }
        let mut pending = rt.program.statements.iter().rev().collect::<Vec<_>>();
        while let Some(stmt) = pending.pop() {
            match stmt {
                Statement::Declare(items) => {
                    for d in items {
                        for parent in &d.domain {
                            ordered.insert(rt.root(parent));
                        }
                    }
                }
                Statement::Assign { target, .. } => refs.push(target),
                Statement::Define(e) => refs.push(&e.head),
                Statement::Solve(s) if !s.objective.is_empty() => {
                    stated.entry(s.objective.clone()).or_insert(0);
                }
                Statement::Control(
                    _,
                    Control::If {
                        branches,
                        otherwise,
                    },
                ) => {
                    pending.extend(otherwise.iter().rev());
                    for (_, body) in branches.iter().rev() {
                        pending.extend(body.iter().rev());
                    }
                }
                Statement::Control(_, Control::Iterate(kind, body)) => {
                    if let Loop::For { name, .. } = kind {
                        stated.entry(name.clone()).or_insert(0);
                    }
                    pending.extend(body.iter().rev());
                }
                Statement::Display { items, .. }
                | Statement::Control(_, Control::Abort { items, .. }) => {
                    whole.extend(items.iter().copied());
                }
                Statement::Put(p) => {
                    for (_, items) in &p.groups {
                        for item in items {
                            if let PutItem::Value { expr, .. } = item {
                                whole.insert(*expr);
                            }
                        }
                    }
                }
                _ => {}
            }
        }
        let arena = &rt.program.exprs;
        for (_, expr) in arena.nodes() {
            if let Expr::Call(name, args) = expr
                && matches!(
                    name.as_str(),
                    "card" | "ord" | "sameas" | "diag" | "readycollect"
                )
            {
                whole.extend(args.iter().copied());
                if name != "card" {
                    for &id in args {
                        if let Expr::Ref(r) = &arena[id].expr {
                            ordered.insert(rt.root(&r.name));
                        }
                    }
                }
            }
        }
        for (id, expr) in arena.nodes() {
            if let Expr::Ref(r) = expr
                && (!r.args.is_empty() || !whole.contains(&id))
            {
                refs.push(r);
            }
        }
        refs.sort_by_key(|r| r.line);
        let mut indexed = Vec::new();
        for r in refs {
            let name = rt.root(&r.name);
            if matches!(r.attr.as_str(), "tn" | "te") {
                continue;
            }
            if !r.args.is_empty() {
                indexed.push((name, &r.args));
            } else if rt.sets.contains_key(name) {
                if !r.attr.is_empty() {
                    ordered.insert(name);
                }
            } else if rt.params.contains_key(name) || rt.field(name).is_some() {
                stated.entry(name.to_owned()).or_insert(0);
            }
        }
        for &(name, args) in &indexed {
            if rt.open_dimension(name) {
                stated
                    .entry(name.to_owned())
                    .or_insert_with(|| rt.arity(args));
            }
        }
        for name in ordered {
            if rt.sets.contains_key(name) {
                stated.entry(name.to_owned()).or_insert(1);
            }
        }
        // In p(s), the positions left by the other indices tell the width
        // of s when neither a declaration nor a direct reference did.
        for (host, args) in indexed {
            let size = rt.meta(host).map_or(0, |(_, d)| rt.dimension(d));
            let arity = rt.arity(args);
            let mut occurrences = HashMap::<_, usize>::new();
            for &id in args {
                if let Expr::Ref(r) = &arena[id].expr
                    && r.args.is_empty()
                {
                    let name = rt.root(&r.name);
                    if rt.sets.contains_key(name) && !stated.contains_key(name) {
                        *occurrences.entry(name).or_default() += 1;
                    }
                }
            }
            for (name, count) in occurrences {
                let other = arity.saturating_sub(count);
                let left = size.saturating_sub(other);
                stated.insert(name.to_owned(), (left / count).max(1));
            }
        }
        Self {
            stated,
            too_wide: Cell::new(false),
        }
    }

    /// The host sees a completed dimension. Retain the execution-time
    /// label restriction for an open symbol sized from its uses.
    pub(super) fn validate(
        &self,
        rt: &Runtime<'_>,
        reply: &Reply,
        compile: bool,
    ) -> Result<(), String> {
        for write in &reply.writes {
            let key = write.name.to_ascii_lowercase();
            let name = rt.root(&key);
            if !rt.open_dimension(name) {
                continue;
            }
            let actual = write.symbol.domain.len();
            let dim = self.get(name).unwrap_or(actual);
            if actual != dim {
                return Err(format!(
                    "'{name}' has {dim} dimension(s), but the loaded '{}' has {actual}",
                    write.name
                ));
            }
            let set = rt.sets.contains_key(name);
            if !compile && dim != usize::from(set) {
                for (key, _) in &write.symbol.records {
                    for &id in key {
                        let label = &reply.labels[id as usize];
                        if rt.labels.find(label).is_none() {
                            let hint = if set && dim > 1 {
                                format!("; for one label and its text, declare {name}(*)")
                            } else {
                                String::new()
                            };
                            return Err(format!(
                                "gams.set('{name}'): the program has no label {}, and embedded code cannot add one at execution time. '{name}' takes {dim} label(s) per record{hint}",
                                quoted(label)
                            ));
                        }
                    }
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Job;
    use serde_json::json;
    use std::cell::OnceCell;

    #[test]
    fn python_can_ask_for_dimensions_before_the_first_assignment() {
        let job = Job {
            source: "set i/a,b/; alias(i,j); set s,t,w; parameter p(i,j), q(w), n, x;
                     n=sum((i,j)$t(i,j),1); q(w)=n; p(s)=1; display x;"
                .into(),
            ..Default::default()
        };
        let src = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.install_declarations().unwrap();
        let hints = OnceCell::new();
        let info = |name| rt.host_symbol(name, false, false, Some(&hints));
        for (name, width) in [("s", 2), ("t", 2), ("w", 1), ("n", 0)] {
            let symbol = info(name);
            assert_eq!(symbol["dim"], width, "{name}");
            assert_eq!(symbol["open_dim"], false, "{name}");
        }
        assert_eq!(info("x")["open_dim"], true);
        assert!(rt.sets["s"].domain.is_empty());
        assert_eq!(rt.host_symbol("s", false, false, None)["dim"], 1);
    }

    #[test]
    fn open_dimension_writes_verify_record_width_and_execution_labels() {
        let job = Job {
            source: "set i/a,b/; alias(i,j); set s,t; s(i,j)=yes;".into(),
            ..Default::default()
        };
        let src = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.install_declarations().unwrap();
        let hints = Dimensions::inspect(&rt);
        let write = |name: &str, key: &[&str]| {
            super::super::decode(json!({
                "env": {}, "log": [], "writes": [{
                    "target": name, "kind": "set", "dim": key.len(), "subtype": "",
                    "records": [[key, ""]]
                }]
            }))
            .unwrap()
        };
        assert!(
            hints
                .validate(&rt, &write("s", &["a"]), false)
                .unwrap_err()
                .contains("has 2 dimension(s)")
        );
        hints
            .validate(&rt, &write("s", &["A", "b"]), false)
            .unwrap();
        for name in ["s", "t"] {
            let unknown = write(name, &["a", "new"]);
            assert!(
                hints
                    .validate(&rt, &unknown, false)
                    .unwrap_err()
                    .contains("has no label 'new'")
            );
            hints.validate(&rt, &unknown, true).unwrap();
        }
    }
}
