//! Variables and equations share attribute records, but equation bounds
//! acquire their defaults only when the relation is defined.
use super::{Fields, LEVEL, LOWER, MARGINAL, NAMES, SCALE, UPPER};
use crate::ast::{Declaration, Key, Record, SymbolKind};
use crate::error::{Diagnostic, Result};
use crate::runtime::Runtime;

impl Fields {
    pub(crate) fn drop_keys(&mut self, keys: &std::collections::HashSet<Key>) {
        self.bump_all_structure();
        for field in &mut self.values {
            field.retain(|k, _| !keys.contains(k));
        }
        self.equation_data.retain(|k, _| !keys.contains(k));
        self.loaded.retain(|k| !keys.contains(k));
        self.solved.retain(|k| !keys.contains(k));
        for assigned in &mut self.assigned {
            for key in keys {
                assigned.remove(key);
            }
        }
        self.explicit_bounds.retain(|(_, k)| !keys.contains(k));
    }
    pub fn define_equation(&mut self, relation: &str) {
        self.bump_all_structure();
        for (index, key) in std::mem::take(&mut self.explicit_bounds) {
            self.values[index].entry(key).or_insert(0.);
        }
        let old = self.defaults;
        self.set_type(relation);
        // An earlier program assigned the old default, which left no record.
        for index in [LOWER, UPPER] {
            let assigned = &self.assigned[index];
            let (rest, other) = (assigned.rest(), self.defaults[index]);
            if other.to_bits() == old[index].to_bits() {
                continue;
            }
            for key in assigned.listed() {
                let x = if rest { other } else { old[index] };
                self.values[index].entry(key.clone()).or_insert(x);
            }
            if rest {
                self.defaults[index] = old[index];
            }
        }
    }
    /// Note the result of a solve.
    pub(crate) fn solve(&mut self, key: &Key) {
        if !self.solved.contains(key) {
            self.solved.insert(key.clone());
        }
    }
    /// Note the records that a program reads from a file while it runs.
    pub(crate) fn load(&mut self, symbol: &crate::gdx::Symbol, replace: bool, point: bool) {
        if replace && !point {
            self.loaded.clear();
        }
        for (key, _) in &symbol.records {
            if point {
                self.assigned[LEVEL].add(key);
                self.assigned[MARGINAL].add(key);
            } else {
                self.loaded.insert(key.clone());
            }
        }
    }
    /// Whether a record of an equation comes from a file, a solve or an
    /// assignment, all of which count more than the data of a declaration.
    fn has_result(&self, index: usize, key: &Key) -> bool {
        self.loaded.contains(key)
            || index != SCALE && self.solved.contains(key)
            || self.assigned[index].contains(key)
    }
    /// A scale factor would become a priority, since both share one place.
    pub(super) fn check_scale(&self, name: &str, line: usize) -> Result<()> {
        if self.discrete() {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{name}.scale: a binary or integer variable has no scale factor. Use .prior for its branching priority"
                ),
            ));
        }
        Ok(())
    }
    /// Replacing a compile-time load drops the old file records, but
    /// leaves the equation's own declarations behind the new records.
    fn declaration_load(&mut self, symbol: &crate::gdx::Symbol, replace: bool, clear: bool) {
        self.bump_all_structure();
        if clear {
            self.equation_data.clear();
        }
        if replace {
            self.loaded.clear();
            self.explicit_bounds.clear();
        }
        self.loaded
            .extend(symbol.records.iter().map(|(key, _)| key.clone()));
        if replace {
            for (key, row) in &self.equation_data {
                if self.loaded.contains(key) {
                    continue;
                }
                for (i, &v) in row.iter().enumerate() {
                    if let Some(x) = v {
                        if x.to_bits() != self.base[i].to_bits() {
                            self.nonfinite[i] |= !x.is_finite();
                            self.values[i].insert(key.clone(), x);
                        } else if matches!(i, LOWER | UPPER) {
                            self.explicit_bounds.insert((i, key.clone()));
                        }
                    }
                }
            }
        }
    }
    fn store(&mut self, name: &str, r: &Record) -> Result<()> {
        if let Some(i) = self.which(name, &r.text, r.line)? {
            if self.equation {
                self.equation_data.entry(r.key.clone()).or_default()[i] = Some(r.value);
                if self.has_result(i, &r.key) {
                    return Ok(());
                }
            }
            if self.equation && matches!(i, LOWER | UPPER) {
                let mark = (i, r.key.clone());
                if self.base[i].to_bits() == r.value.to_bits() {
                    self.explicit_bounds.insert(mark);
                } else {
                    self.explicit_bounds.remove(&mark);
                }
            }
            self.write(i, r.key.clone(), r.value);
        } else if r.text == "fx" && !self.equation {
            for i in [LOWER, UPPER, LEVEL] {
                self.write(i, r.key.clone(), r.value);
            }
        } else {
            return Err(Diagnostic::gap(r.line, "field attribute"));
        }
        Ok(())
    }
}

impl Runtime<'_> {
    pub(crate) fn import_declaration(
        &mut self,
        name: &str,
        symbol: &crate::gdx::Symbol,
        replace: bool,
        clear: bool,
    ) -> crate::gdx::FileResult<()> {
        if self.sets.contains_key(name) {
            self.resize_set(name, symbol.domain.len())?;
        }
        self.import(name, symbol, replace, false);
        if let Some(eq) = self.eqs.get_mut(name) {
            eq.declaration_load(symbol, replace, clear);
        }
        Ok(())
    }
    fn supplied_domain(
        &self,
        item: &Declaration,
        new: &[String],
        data: &[Record],
    ) -> Result<Vec<String>> {
        let name = &item.name;
        let old = self.field(name);
        if new.is_empty() {
            if let Some(f) = old
                && (!f.domain.is_empty() || f.scalar)
            {
                return Ok(f.domain.clone());
            }
            return Ok(vec!["*".into(); data.first().map_or(0, |r| r.key.len())]);
        }
        if let Some(f) = old {
            if (!f.domain.is_empty() || f.scalar)
                && self.dimension(new) != self.dimension(&f.domain)
            {
                return Err(Diagnostic::eval(
                    item.line,
                    format!("Redeclaration of '{name}' changes its dimension"),
                ));
            }
            if f.declared_domain && !f.domain.is_empty() {
                if f.equation
                    && !new
                        .iter()
                        .map(|d| self.root(d))
                        .eq(f.domain.iter().map(|d| self.root(d)))
                {
                    return Err(Diagnostic::eval(
                        item.line,
                        format!(
                            "Redeclaration of '{name}' changes its domain from ({}) to ({})",
                            f.domain.join(","),
                            new.join(",")
                        ),
                    ));
                }
                return Ok(f.domain.clone());
            }
            if f.equation
                && let Some(def) = self.models.definitions.get(name)
            {
                self.check_equation_head(def, new, item.line)?;
            }
            for key in f.keys() {
                self.validate_key(name, new, key, item.line, false)?;
            }
        }
        Ok(new.to_vec())
    }
    pub(crate) fn declare_field(
        &mut self,
        item: &Declaration,
        domain: &[String],
        data: &[Record],
        replace: bool,
    ) -> Result<()> {
        let name = &item.name;
        let domain = self.supplied_domain(item, domain, data)?;
        for r in data {
            self.validate_key(name, &domain, &r.key, r.line, false)?;
            if r.value.is_nan() {
                return Err(Diagnostic::eval(
                    r.line,
                    format!(
                        "The value of {name}.{} in the data of the {} is not a number",
                        r.text,
                        item.kind.name()
                    ),
                ));
            }
            if r.text == "fx" && !r.value.is_finite() {
                return Err(Diagnostic::eval(
                    r.line,
                    format!("Variable bound {name}.fx must be finite, got {}", r.value),
                ));
            }
        }
        let target = if item.kind == SymbolKind::Var {
            &mut self.vars
        } else {
            &mut self.eqs
        };
        let f = target.slot(name, || Fields::new(item, domain.clone()));
        f.domain = domain;
        f.declared_domain |= !item.domain.is_empty();
        if f.description.is_empty() {
            f.description.clone_from(&item.description);
        }
        if !f.equation && !item.subtype.is_empty() {
            let was_discrete = f.discrete();
            f.set_type(&item.subtype);
            if !was_discrete && !f.values[SCALE].is_empty() {
                f.check_scale(name, item.line)?;
            }
        }
        if !data.is_empty() {
            f.scalar = f.domain.is_empty();
        }
        if f.discrete()
            && data.iter().any(|r| r.text == "prior")
            && data.iter().any(|r| r.text == "scale")
        {
            return Err(Diagnostic::eval(
                item.line,
                format!(
                    "'{name}' is binary or integer, so it has a priority (.prior) and no scale factor (.scale)"
                ),
            ));
        }
        if item.data.is_some() && replace {
            f.explicit_bounds.clear();
            f.equation_data.clear();
            for index in 0..NAMES.len() {
                if f.equation {
                    let gone = f.values[index].keys();
                    let gone: Vec<_> = gone.filter(|k| !f.has_result(index, k)).cloned().collect();
                    for key in &gone {
                        f.reset(index, key);
                    }
                } else {
                    f.clear(index);
                }
            }
        }
        for r in data {
            f.store(name, r)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    fn read(source: &str) -> serde_json::Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }
    #[test]
    fn later_initializers_supply_data_before_execution() {
        for kind in ["variable", "equation"] {
            let v = read(&format!(
                "set i/a/; {kind} x; scalar r; r=x.l('a'); {kind} x(i) /a.l 3/;"
            ));
            assert_eq!(
                v["state"]["params"]["r"]["records"],
                json!([[[], 3.]]),
                "{v}"
            );
            let v = read(&format!(
                "set i/a/; scalar r; r=x.l('a'); {kind} x(i) /a.l 3/;"
            ));
            assert!(
                v["error"]["message"]
                    .as_str()
                    .unwrap()
                    .contains("Undeclared symbol 'x'"),
                "{v}"
            );
        }
    }

    #[test]
    fn attribute_suffixes_never_intern_as_indices() {
        let a = read("variable x(*) / (b,l).up 3, a.l 1, UP.fx -7 /; equation e(*) / m.m 2 /;");
        let state = &a["state"];
        assert_eq!(state["labels"], json!(["b", "l", "a", "UP", "m"]), "{a}");
        assert_eq!(state["vars"]["x"]["lower"], json!([[["up"], -7.]]));
        assert_eq!(state["eqs"]["e"]["marginal"], json!([[["m"], 2.]]));
    }
    #[test]
    fn infer_domain_before_validating_redeclaration() {
        let a = read("set i /a,b/; variable x /#i.l 3/; positive variable x(i);");
        assert_eq!(
            a["state"]["vars"]["x"]["level"],
            json!([[["a"], 3.], [["b"], 3.]]),
            "{a}"
        );
        assert_eq!(a["state"]["vars"]["x"]["domain"], json!(["i"]));
        let bad = read("variable x /l 0, a.l 1/;");
        assert_eq!(
            bad["error"]["message"],
            "Index arity mismatch for scalar 'x': expected 0, got 1"
        );
    }
    #[test]
    fn zero_equation_bounds_survive_definition() {
        let a = read("equation e /lo 0, up 0/;variable x; e..x=g=1;");
        for attr in ["lower", "upper"] {
            assert_eq!(a["state"]["eqs"]["e"][attr], json!([[[], 0.]]), "{a}");
        }
    }
    #[test]
    fn loaded_equation_records_shadow_later_defaults() {
        let folder = std::env::temp_dir().join(format!("og-eq-defaults-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let file = folder.join("input.gdx");
        let run_file = |source: &str| {
            run(&Job {
                source: source.replace("FILE", &file.to_string_lossy()),
                options: crate::Options {
                    io_root: Some(folder.canonicalize().unwrap()),
                    ..Default::default()
                },
            })
        };
        let a = run_file("set i /a,b/; equation e(i); e.l('a')=8; execute_unload 'FILE',e;");
        assert!(a.get("error").is_none(), "{a}");
        let mut observed = vec![];
        for first in [false, true] {
            let load = "$gdxin FILE\n$loadR e\n$gdxin\n";
            let data = "equation e(i) /a.l 3,b.l 5/;\n";
            let text = if first {
                format!("{load}{data}")
            } else {
                format!("{data}{load}")
            };
            let b = run_file(&format!("set i /a,b/; equation e(i);\n$onMulti\n{text}"));
            assert_eq!(
                b["state"]["eqs"]["e"]["level"],
                json!([[["a"], 8.], [["b"], 5.]]),
                "{b}"
            );
            observed.push(b["state"]["eqs"].clone());
        }
        assert_eq!(observed[0], observed[1]);
        std::fs::remove_dir_all(folder).unwrap();
    }
    #[test]
    fn priorities_and_replacement() {
        let a = read("binary variable v/ prior inf/;\n$onMultiR\nvariable v /fx 1/;");
        assert_eq!(a["state"]["vars"]["v"]["scale"], json!([]), "{a}");
        assert_eq!(a["state"]["vars"]["v"]["level"], json!([[[], 1.]]));
        let b = read("binary variable x / prior 2,scale 5/;");
        assert_eq!(b["error"]["kind"], "EvaluationError", "{b}");
        let c = read("equation e /fx 2/;");
        assert_eq!(c["error"]["kind"], "ParseError", "{c}");
    }
}
