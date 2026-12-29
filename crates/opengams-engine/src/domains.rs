//! Domain sets, alias resolution and the declarations pass.
mod equation;
mod implicit;
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::runtime::Runtime;
use crate::source::Mode;
use crate::store::Set;

impl Runtime<'_> {
    pub fn root<'a>(&'a self, name: &'a str) -> &'a str {
        self.aliases.get(name).map_or(name, String::as_str)
    }
    pub fn set(&self, name: &str) -> Option<&Set> {
        let root = self.root(name);
        if root == "*" {
            return Some(self.universe.get_or_init(|| {
                Set {
                    dim: 1,
                    elements: self
                        .labels
                        .universe()
                        .map(|id| (vec![id], String::new()))
                        .collect(),
                    ..Set::default()
                }
            }));
        }
        self.sets.get(root)
    }
    /// A declaration without a domain can acquire one from its first
    /// indexed use. Count the components of a tuple set even when it is
    /// empty and an assignment never visits a record.
    pub(crate) fn arity(&self, args: &[Id]) -> usize {
        args.iter()
            .map(|&id| match &self.program.exprs[id].expr {
                Expr::Ref(r) if r.args.is_empty() => self.set(&r.name).map_or(1, |s| s.dim.max(1)),
                Expr::Ref(r) => self.arity(&r.args),
                Expr::Tuple(ids) => self.arity(ids),
                _ => 1,
            })
            .sum()
    }
    pub(crate) fn infer_ref(&mut self, r: &Reference) -> Result<()> {
        if r.args.is_empty() {
            return Ok(());
        }
        let assignable = if let Some(p) = self.params.get(&r.name) {
            p.domain.is_empty() && !p.scalar && !p.data && p.values.is_empty()
        } else {
            self.field(&r.name).is_some_and(|v| {
                v.domain.is_empty() && !v.scalar && v.values.iter().all(|v| v.is_empty())
            })
        };
        if !assignable {
            return Ok(());
        }
        let arity = self.arity(&r.args);
        if arity > 20 {
            return Err(Diagnostic::gap(r.line, "expanded dimension exceeds 20"));
        }
        let domain = vec!["*".into(); arity];
        if let Some(p) = self.params.get_mut(&r.name) {
            p.domain = domain;
            p.inferred = true;
        } else if let Some(v) = self
            .vars
            .get_mut(&r.name)
            .or_else(|| self.eqs.get_mut(&r.name))
        {
            v.domain = domain;
        }
        Ok(())
    }

    /// Equation definitions are compiled before the first executable
    /// statement, including execute_load. Visit the right hand side first
    /// to preserve the reference's first-use order on inconsistent input.
    pub(crate) fn infer_equation(&mut self, e: &Equation) -> Result<()> {
        let mut todo = e.head.args.clone();
        todo.extend(e.condition);
        todo.extend([e.left, e.right]);
        while let Some(id) = todo.pop() {
            match &self.program.exprs[id].expr {
                Expr::Ref(r) => {
                    if !self.eqs.contains_key(&r.name) {
                        self.infer_ref(r)?;
                    }
                    todo.extend_from_slice(&r.args);
                }
                Expr::Call(_, args) | Expr::Tuple(args) => todo.extend_from_slice(args),
                Expr::Binary(_, a, b) => todo.extend([a, b]),
                Expr::Chain(chain) => todo.extend(chain.operands()),
                Expr::Neg(a) | Expr::Not(a) => todo.push(*a),
                _ => (),
            }
        }
        Ok(())
    }
    pub fn dimension(&self, domain: &[String]) -> usize {
        domain
            .iter()
            .map(|name| self.set(name).map_or(1, |s| s.dim.max(1)))
            .sum()
    }
    pub fn alias(&mut self, line: usize, names: &[String]) -> Result<()> {
        if names.len() < 2 {
            return Err(Diagnostic::eval(
                line,
                "Alias requires at least 2 set names",
            ));
        }
        let what = format!("Alias({})", names.join(", "));
        let mut known = Vec::new();
        for name in names {
            let root = self.root(name);
            if (root == "*" || self.sets.contains_key(root)) && !known.iter().any(|k| k == root) {
                known.push(root.to_owned());
            }
        }
        let Some(root) = known.first() else {
            return Err(Diagnostic::eval(line, format!("Unknown set in {what}")));
        };
        if known.len() > 1 {
            if let Some(name) = names.iter().find(|n| self.sets.contains_key(self.root(n)))
                && names.iter().any(|n| n == "*")
            {
                return Err(Diagnostic::eval(
                    line,
                    format!("{what}: '{name}' is already a set"),
                ));
            }
            return Err(Diagnostic::eval(
                line,
                format!("{what} references multiple distinct sets"),
            ));
        }
        for name in names {
            if self.params.contains_key(name) {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "'{name}' is already declared as parameter, so it cannot be declared as alias"
                    ),
                ));
            }
            if name != root {
                self.aliases.insert(name.clone(), root.clone());
            }
        }
        Ok(())
    }

    /// Resolve a target domain once for all rows of an assignment or
    /// equation. Its sets cannot change before the staged writes commit.
    /// Resolve errors only on a visited key, in the ordinary check order.
    pub(crate) fn key_check<'a>(
        &'a self,
        name: &'a str,
        domain: &'a [String],
        line: usize,
        declared: bool,
    ) -> impl Fn(&[Label]) -> Result<()> + 'a {
        let mut width = 0;
        let mut checks = Vec::new();
        let uni = self.source.modes(line).has(Mode::Uni);
        let resolved = domain.iter().all(|d| {
            let root = self.root(d);
            if root == "*" {
                width += 1;
                return true;
            }
            let Some(set) = self.sets.get(root) else {
                return false;
            };
            let end = width + set.dim.max(1);
            if !uni {
                checks.push((width..end, set));
            }
            width = end;
            true
        });
        move |key| {
            if resolved
                && key.len() == width
                && checks
                    .iter()
                    .all(|(range, set)| set.contains(&key[range.clone()]))
            {
                Ok(())
            } else {
                self.validate_key(name, domain, key, line, declared)
            }
        }
    }

    pub fn validate_key(
        &self,
        name: &str,
        domain: &[String],
        key: &[Label],
        line: usize,
        declared: bool,
    ) -> Result<()> {
        let expected = self.dimension(domain);
        if key.len() != expected {
            let found = key.len();
            let message = if declared {
                let hint = if expected == 0 {
                    ", since it is a scalar".into()
                } else {
                    format!(". It is declared as {name}({})", domain.join(","))
                };
                format!(
                    "Index arity mismatch for '{name}': expected {expected}, got {found} (GAMS error 148){hint}"
                )
            } else if domain.is_empty() {
                format!("Index arity mismatch for scalar '{name}': expected 0, got {found}")
            } else {
                format!("Index arity mismatch for '{name}': expected {expected}, got {found}")
            };
            return Err(Diagnostic::eval(line, message));
        }
        if let Some((d, part)) = self.domain_miss(name, domain, key, line)? {
            let label = quoted(&self.labels.key(part).join("."));
            // Only a literal checked during compilation gets error 170.
            // This one depends on the records present at execution.
            return Err(Diagnostic::eval(
                line,
                format!("Domain violation for '{name}': {label} is not a member of set '{d}'"),
            ));
        }
        Ok(())
    }

    /// A projection drops a key outside its domain. An assignment or
    /// index match reports the same missing member as an error.
    pub(crate) fn domain_miss<'a>(
        &self,
        name: &str,
        domain: &'a [String],
        key: &'a [Label],
        line: usize,
    ) -> Result<Option<(&'a str, &'a [Label])>> {
        if self.source.modes(line).has(Mode::Uni) {
            return Ok(None);
        }
        let mut start = 0;
        for d in domain {
            if self.root(d) == "*" {
                start += 1;
                continue;
            }
            let set = self.set(d).ok_or_else(|| {
                Diagnostic::eval(line, format!("Unknown domain set '{d}' for '{name}'"))
            })?;
            let end = start + set.dim.max(1);
            let part = key.get(start..end).ok_or_else(|| {
                Diagnostic::gap(line, format!("inconsistent dimension of '{name}'"))
            })?;
            if !set.contains(part) {
                return Ok(Some((d, part)));
            }
            start = end;
        }
        Ok(None)
    }
    pub fn declare(&mut self, item: &Declaration) -> Result<()> {
        let line = item.line;
        let name = &item.name;
        if self.aliases.contains_key(name) {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "'{name}' is already declared as alias, so it cannot be declared as {}",
                    item.kind.name()
                ),
            ));
        }
        let replace = self.source.modes(line).has(Mode::MultiR);
        let mut domain = item.domain.clone();
        let raw = item.data.as_deref().unwrap_or_default();
        let resolved = crate::data::expand(self, raw)?;
        let data = resolved.as_deref().unwrap_or(raw);
        if item.kind == SymbolKind::Set && (!self.sets.contains_key(name) || domain.len() == 1) {
            for d in &mut domain {
                if d == name {
                    *d = "*".to_owned();
                }
            }
        }
        if domain.is_empty()
            && item.kind == SymbolKind::Param
            && data.first().is_some_and(|r| !r.key.is_empty())
        {
            domain = self
                .params
                .get(name)
                .map(|p| p.domain.clone())
                .filter(|v| !v.is_empty())
                .unwrap_or_else(|| {
                    vec!["*".into(); data.iter().map(|r| r.key.len()).max().unwrap_or(0)]
                });
        }
        self.implicit_data(item, &domain, data)?;
        for d in &mut domain {
            if self.root(d) == "*" {
                *d = "*".into();
                continue;
            }
            if self.set(d).is_none() {
                return Err(Diagnostic::eval(line, format!("Unknown domain set '{d}'")));
            }
        }
        if item.kind == SymbolKind::Set
            && let Some(old) = self.sets.get(name)
        {
            // A late domain narrows a previously open set. Check the existing
            // members too, and retain an already specified domain.
            if !domain.is_empty()
                && (old.domain.is_empty()
                    || old.domain.len() == domain.len() && old.domain.iter().all(|d| d == "*"))
            {
                for key in old.elements.keys() {
                    self.validate_key(name, &domain, key, line, false)?;
                }
            } else {
                domain.clone_from(&old.domain);
            }
        }
        if item.kind == SymbolKind::Param
            && let Some(old) = self.params.get(name)
        {
            if (!domain.is_empty() || item.data.is_some() || item.subtype == "scalar")
                && (!old.domain.is_empty() || !old.values.is_empty() || old.data || old.scalar)
                && self.dimension(&old.domain) != self.dimension(&domain)
            {
                return Err(Diagnostic::eval(
                    line,
                    format!("Redeclaration of '{name}' changes its dimension"),
                ));
            }
            if !domain.is_empty() && old.inferred {
                for key in old.values.keys() {
                    self.validate_key(name, &domain, key, line, false)?;
                }
            }
        }
        if item.kind == SymbolKind::Set && !domain.is_empty() || item.kind == SymbolKind::Param {
            let expanded = resolved.is_some() && item.kind == SymbolKind::Param;
            let mut seen = std::collections::BTreeSet::new();
            for rec in data {
                if expanded
                    && !seen.insert(&rec.key)
                    && !self.source.modes(rec.line).has(Mode::Multi)
                {
                    return Err(Diagnostic::eval(
                        rec.line,
                        format!(
                            "Label {} appears more than once in the data of '{name}'",
                            quoted(&self.labels.key(&rec.key).join("."))
                        ),
                    ));
                }
                self.validate_key(name, &domain, &rec.key, rec.line, false)?;
            }
        }
        let dim = self.dimension(&domain);
        if dim > 20 {
            return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
        }
        match item.kind {
            SymbolKind::Param => {
                let p = self.params.entry(name.clone()).or_default();
                // A fresh data declaration creates a fresh symbol. Scalar
                // values are replacements even under $onMulti. A bare
                // redeclaration keeps the existing explanatory text.
                let fresh = item.data.is_some()
                    && (replace
                        || !self.source.modes(line).has(Mode::Multi)
                        || item.subtype == "scalar" && !data.is_empty())
                    || !domain.is_empty() && p.domain.is_empty();
                if fresh || p.description.is_empty() {
                    p.description.clone_from(&item.description);
                }
                if !domain.is_empty() && (fresh || p.inferred || p.domain.is_empty()) {
                    p.domain = domain;
                    p.inferred = false;
                }
                p.scalar = item.subtype == "scalar" || !fresh && p.scalar;
                if item.data.is_some() {
                    p.data = true;
                    p.given = true;
                    if fresh {
                        p.clear();
                    }
                    for rec in data {
                        p.set(rec.key.clone(), rec.value);
                    }
                }
            }
            SymbolKind::Set => {
                if item.data.is_some() && replace {
                    let keys = data
                        .iter()
                        .filter(|r| item.subtype != "table" || crate::arithmetic::truth(r.value))
                        .map(|r| &r.key)
                        .collect();
                    self.retain_domain(name, keys, None, line)?;
                }
                let s = self.sets.entry(name.clone()).or_default();
                if !domain.is_empty() {
                    s.domain = domain;
                }
                if !item.description.is_empty() {
                    s.description.clone_from(&item.description);
                }
                if item.data.is_some() {
                    s.invalidate();
                }
                if item.data.is_some() && replace {
                    s.elements.clear();
                    s.unordered = false;
                }
                s.singleton |= item.subtype == "singleton";
                s.dim = if dim > 0 {
                    dim
                } else {
                    data.first().map_or(s.dim.max(1), |r| r.key.len())
                };
                if item.data.is_some() {
                    s.stated_dim = Some(s.dim);
                }
                // A table's final keys determine set order. An element
                // deleted later in this table must not affect that check.
                let table = item.subtype == "table";
                if table {
                    for rec in data.iter().filter(|r| !crate::arithmetic::truth(r.value)) {
                        s.elements.remove(&rec.key);
                    }
                }
                for rec in data {
                    if table && !crate::arithmetic::truth(rec.value) {
                        continue;
                    }
                    if rec.key.len() != s.dim {
                        return Err(Diagnostic::gap(rec.line, "mixed dimensions in set data"));
                    }
                    if let Some((last, _)) = s.elements.last_key_value()
                        && &rec.key < last
                        && !s.elements.contains_key(&rec.key)
                    {
                        s.unordered = true;
                    }
                    let value = s.elements.entry(rec.key.clone()).or_default();
                    if !rec.text.is_empty() {
                        value.clone_from(&rec.text);
                    }
                }
                s.limit_singleton(
                    name,
                    self.source.modes(line).has(Mode::StrictSingleton),
                    line,
                )?;
            }
            SymbolKind::Var | SymbolKind::Eq => {
                return self.declare_field(item, &domain, data, replace);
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
    fn universe_aliases_and_late_domains_are_resolved_at_declaration() {
        let v = run(&Job {
            source: "set i /a,b/; alias(u,*); parameter p(u) /a 1/; variable x(u); equation e(u);"
                .into(),
            ..Default::default()
        });
        for (kind, name) in [("params", "p"), ("vars", "x"), ("eqs", "e")] {
            assert_eq!(v["state"][kind][name]["domain"], json!(["*"]), "{v}");
        }
        for source in ["set i/a/, s/b/; set s(i);", "set i/a/, s(i); set s /b/;"] {
            let v = run(&Job {
                source: source.into(),
                ..Default::default()
            });
            assert_eq!(
                v["error"]["message"], "Domain violation for 's': 'b' is not a member of set 'i'",
                "{v}"
            );
        }
    }

    #[test]
    fn execution_checks_use_the_records_at_the_assignment() {
        for (source, message) in [
            (
                "set i /a/; parameter p(i); option clear=i; p('a')=2;",
                "Domain violation for 'p': 'a' is not a member of set 'i'",
            ),
            (
                "parameter p; p('a','b')=1; p('a')=2;",
                "Index arity mismatch for 'p': expected 2, got 1",
            ),
        ] {
            let v = run(&Job {
                source: source.into(),
                ..Default::default()
            });
            assert_eq!(v["error"]["message"], message, "{v}");
        }
    }
    #[test]
    fn empty_blocks_reset_only_without_merge() {
        for kind in ["parameter", "scalar"] {
            for (mode, expected) in [("$offMulti", 0), ("$onMulti", 1), ("$onMultiR", 0)] {
                let source =
                    format!("{kind} a /1/;\n{mode}\n{kind} a / /;\n$eval n a\nscalar b /%n%/;");
                let out = run(&Job {
                    source,
                    ..Default::default()
                });
                for key in ["a", "b"] {
                    assert_eq!(
                        out["state"]["params"][key]["records"]
                            .as_array()
                            .map(Vec::len),
                        Some(expected),
                        "{out}"
                    );
                }
            }
        }
    }
    #[test]
    fn explicit_domains_must_agree_in_width() {
        let a = run(&Job {
            source: "set i /a/,j /b/;parameter p(i);parameter p(j);".into(),
            ..Default::default()
        });
        assert_eq!(a["state"]["params"]["p"]["domain"], json!(["i"]), "{a}");
        let b = run(&Job {
            source: "set i /a/;scalar p;parameter p(i);".into(),
            ..Default::default()
        });
        assert_eq!(
            b["error"]["message"], "Redeclaration of 'p' changes its dimension",
            "{b}"
        );
    }
    #[test]
    fn prepared_membership_preserves_tuple_width_aliases_and_first_errors() {
        let job = Job {
            source: "set i /a,b/,j /c,d/, arc(i,j) /a.c/;\nalias(i,k);\n$onUni\nscalar n;".into(),
            ..Default::default()
        };
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let last = source.text.lines().count();
        assert!(source.modes(last).has(crate::source::Mode::Uni));
        for line in [1, last] {
            for names in [
                vec!["arc", "*", "k"],
                vec!["k", "j", "*", "k"],
                vec!["i", "unknown"],
            ] {
                let domain: Vec<String> = names.into_iter().map(String::from).collect();
                let check = rt.key_check("p", &domain, line, true);
                for key in [
                    vec![],
                    vec![0, 2],
                    vec![3, 0],
                    vec![0, 2, 1, 1],
                    vec![1, 2, 3, 0],
                    vec![0, 2, 1, 3],
                    vec![0, 2, 1, 3, 2],
                ] {
                    let original = rt.validate_key("p", &domain, &key, line, true);
                    assert_eq!(
                        check(&key).map_err(|e| e.message),
                        original.map_err(|e| e.message),
                        "{domain:?} {line} {key:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn new_scalar_data_replace_explanatory_text() {
        for (switch, kind, expected) in [
            ("", "scalar", ""),
            ("", "parameter", ""),
            ("$onmulti", "scalar", ""),
            ("$onmulti", "parameter", "first"),
        ] {
            let out = run(&Job {
                source: format!("parameter a 'first';\n{switch}\n{kind} a /2/;"),
                ..Default::default()
            });
            assert_eq!(
                out["state"]["params"]["a"]["description"], expected,
                "{out}"
            );
        }
    }
    #[test]
    fn equation_uses_supply_domains_before_execution() {
        let src = "set i /a,b/,j /c,d/, arc(i,j) /a.c/; variable x,y; equation e(i,j); e(arc(i,j))..x(arc(i,j))=e=y(i);";
        let result = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["vars"]["x"]["domain"],
            serde_json::json!(["*", "*"]),
            "{result}"
        );
        assert_eq!(
            result["state"]["vars"]["y"]["domain"],
            serde_json::json!(["*"])
        );
    }
    #[test]
    fn inference_precedes_filtered_assignment() {
        let src = "set i /a,b/; variable x; parameter p; x.l(i)$0=1; p(i)$0=2;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        for (kind, name) in [("vars", "x"), ("params", "p")] {
            assert_eq!(out["state"][kind][name]["domain"][0], "*", "{out}");
        }
    }
    #[test]
    fn labels_aliases_and_domains() {
        let v = run(&Job {
            source:
                "set i /Y1*Y3/; alias(i,j); set s(j) /y3,y1/; parameter p(i) /Y2 3/; display s;"
                    .into(),
            ..Job::default()
        });
        assert_eq!(v["state"]["labels"], json!(["Y1", "Y2", "Y3"]));
        assert_eq!(v["state"]["sets"]["s"]["unordered"], true);
        assert_eq!(v["state"]["displays"][0]["data"], json!([["y1"], ["y3"]]));
        assert_eq!(v["state"]["params"]["p"]["records"], json!([[["y2"], 3.0]]));
    }
}
