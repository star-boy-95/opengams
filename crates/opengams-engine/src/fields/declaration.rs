//! Variables and equations share attribute records, but equation bounds
//! acquire their defaults only when the relation is defined.
use super::{Fields, LEVEL, LOWER, NAMES, SCALE, UPPER};
use crate::ast::{Declaration, Label, Record, SymbolKind};
use crate::error::{Diagnostic, Result};
use crate::runtime::Runtime;

impl Fields {
    pub fn define_equation(&mut self, relation: &str) {
        for (index, key) in std::mem::take(&mut self.explicit_bounds) {
            self.values[index].entry(key).or_insert(0.);
        }
        self.set_type(relation);
    }
    pub(super) fn check_scale(&self, name: &str, key: &[Label], x: f64, line: usize) -> Result<()> {
        if self.discrete() && (x == f64::INFINITY || self.get(SCALE, key) == f64::INFINITY) {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{name}.scale: a binary or integer variable has no scale factor, and .prior = inf, which shares its place, relaxes it. Use .prior"
                ),
            ));
        }
        Ok(())
    }
    fn store(&mut self, name: &str, r: &Record) -> Result<()> {
        if r.text == "scale" {
            self.check_scale(name, &r.key, r.value, r.line)?;
        }
        if let Some(i) = self.which(name, &r.text, r.line)? {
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
    fn supplied_domain(&self, item: &Declaration, data: &[Record]) -> Result<Vec<String>> {
        let name = &item.name;
        let new = &item.domain;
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
            for key in f.keys() {
                self.validate_key(name, new, key, item.line, false)?;
            }
        }
        Ok(new.clone())
    }
    pub(crate) fn declare_field(
        &mut self,
        item: &Declaration,
        data: &[Record],
        replace: bool,
    ) -> Result<()> {
        let name = &item.name;
        let domain = self.supplied_domain(item, data)?;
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
        let f = target
            .entry(name.clone())
            .or_insert_with(|| Fields::new(item, domain.clone()));
        f.domain = domain;
        f.declared_domain |= !item.domain.is_empty();
        if f.description.is_empty() {
            f.description.clone_from(&item.description);
        }
        if !f.equation && item.subtype != "free" {
            let was_discrete = f.discrete();
            f.set_type(&item.subtype);
            if f.discrete() && !was_discrete {
                for (key, x) in &f.values[SCALE] {
                    f.check_scale(name, key, *x, item.line)?;
                }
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
            for index in 0..NAMES.len() {
                f.clear(index);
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
