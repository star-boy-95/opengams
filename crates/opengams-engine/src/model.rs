//! Model lists are resolved where they are declared. In particular "all"
//! cannot include equations introduced later.
use crate::arithmetic::number;
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::runtime::Runtime;
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Default, Debug)]
pub struct Model {
    pub description: String,
    pub equations: Vec<String>,
    pub excluded: Vec<String>,
    pub pairs: BTreeMap<String, String>,
    pub options: BTreeMap<String, f64>,
    pub results: BTreeMap<String, f64>,
    pub defined: bool,
}
impl Model {
    pub fn snapshot(&self) -> Value {
        let results: BTreeMap<_, _> = self.results.iter().map(|(k, &v)| (k, number(v))).collect();
        json!({"description":self.description,"equations":self.equations,"excluded":self.excluded,
            "pairs":self.pairs,"options":self.options,"results":results})
    }
    fn include(&mut self, eq: &str, remove: bool) {
        let (yes, no) = if remove {
            self.pairs.remove(eq);
            (&mut self.excluded, &mut self.equations)
        } else {
            (&mut self.equations, &mut self.excluded)
        };
        no.retain(|n| n != eq);
        if !yes.iter().any(|n| n == eq) {
            yes.push(eq.into());
        }
    }
}
#[derive(Default)]
pub struct Models<'a> {
    pub list: BTreeMap<String, Model>,
    pub order: Vec<String>,
    pub definitions: BTreeMap<String, &'a Equation>,
}
impl Models<'_> {
    pub fn declare(&mut self, spec: &ModelSpec, replace: bool) -> Result<()> {
        let line = spec.line;
        let name = &spec.name;
        let mut model = Model {
            description: spec.description.clone(),
            ..Model::default()
        };
        if let Some(old) = self.list.get(name) {
            if spec.data.is_none() {
                return Ok(());
            }
            if old.defined && !replace {
                return Err(Diagnostic::eval(
                    line,
                    format!("Model '{name}' is already defined (use $onMultiR to replace it)"),
                ));
            }
            if !old.description.is_empty() {
                model.description.clone_from(&old.description);
            }
        }
        if let Some(entries) = &spec.data {
            model.defined = true;
            for entry in entries {
                let eq = &entry.symbol;
                if eq == "all" && !self.order.contains(eq) {
                    let earlier = std::mem::replace(&mut model.equations, self.order.clone());
                    for n in earlier {
                        model.include(&n, false);
                    }
                    model.excluded.clear();
                } else if let Some(v) = &entry.pair {
                    let sign = if entry.negative { "-" } else { "" };
                    model.include(eq, false);
                    if model
                        .pairs
                        .insert(eq.clone(), format!("{sign}{eq}.{v}"))
                        .is_some()
                    {
                        return Err(Diagnostic::gap(line, "duplicate model match"));
                    }
                } else if let Some(other) = self.list.get(eq) {
                    for n in &other.equations {
                        model.include(n, entry.negative);
                    }
                    if !entry.negative {
                        model.pairs.extend(other.pairs.clone());
                    }
                } else {
                    model.include(eq, entry.negative);
                }
            }
        } else {
            model.equations.push("all".into());
        }
        self.list.insert(name.clone(), model);
        Ok(())
    }
}

impl Runtime<'_> {
    pub fn settings(&mut self, line: usize, items: &[(String, String)]) -> Result<()> {
        for (k, v) in items {
            match k.as_str() {
                "lp" | "mip" | "rmip" | "nlp" | "dnlp" | "minlp" | "qcp" | "cns" | "mcp"
                | "miqcp" | "rminlp" | "rmiqcp" | "solver" => {
                    self.solver_names.insert(k.clone(), v.clone());
                }
                "forlim" | "limrow" | "limcol" | "optcr" | "optca" | "reslim" | "iterlim"
                | "nodlim" | "threads" | "decimals" | "strictsingleton" | "sysout" | "solprint"
                | "solvelink" | "holdfixed" | "profile" | "domlim" | "bratio"
                | "checkerrorlevel" | "ecimplicitload" => {
                    let value = match v.as_str() {
                        "on" => 1.0,
                        "off" => 0.0,
                        _ => v.parse::<f64>().map_err(|_| {
                            Diagnostic::gap(line, format!("non-numeric option {k}"))
                        })?,
                    };
                    if !value.is_finite() || value < 0.0 {
                        return Err(Diagnostic::gap(
                            line,
                            format!("option {k} outside supported range"),
                        ));
                    }
                    self.settings.insert(k.clone(), value);
                }
                _ => return Err(Diagnostic::gap(line, format!("option {k}"))),
            }
        }
        Ok(())
    }
    pub fn set_model_attr(&mut self, r: &Reference, value: f64) -> Result<()> {
        let line = r.line;
        let model = self
            .models
            .list
            .get_mut(&r.name)
            .ok_or_else(|| Diagnostic::gap(line, "unknown model"))?;
        if !r.args.is_empty() {
            return Err(Diagnostic::gap(line, "indexed model option"));
        }
        if !matches!(
            r.attr.as_str(),
            "holdfixed"
                | "optcr"
                | "optca"
                | "optfile"
                | "scaleopt"
                | "solvelink"
                | "reslim"
                | "iterlim"
                | "nodlim"
                | "threads"
                | "limcol"
                | "limrow"
                | "solprint"
                | "bratio"
                | "domlim"
                | "tolinf"
                | "prioropt"
                | "dictfile"
                | "trylinear"
                | "sysout"
        ) || !value.is_finite()
            || value < 0.0
        {
            return Err(Diagnostic::gap(line, format!("model option .{}", r.attr)));
        }
        model.options.insert(r.attr.clone(), value);
        Ok(())
    }
    pub fn model_value(&self, r: &Reference) -> Result<f64> {
        let name = &r.name;
        let model = self
            .models
            .list
            .get(name)
            .ok_or_else(|| Diagnostic::gap(r.line, "undeclared model"))?;
        let attr = &r.attr;
        if !r.args.is_empty() {
            return Err(Diagnostic::eval(
                r.line,
                format!("Model attribute {name}.{attr} cannot be indexed"),
            ));
        }
        if let Some(&v) = model
            .results
            .get(attr)
            .or_else(|| model.options.get(attr))
            .or_else(|| self.settings.get(attr))
        {
            return Ok(v);
        }
        Err(Diagnostic::gap(
            r.line,
            format!("model attribute .{attr} before solve"),
        ))
    }
    pub fn solve(&mut self, stmt: &Solve) -> Result<()> {
        if self.before.is_none() {
            self.before = Some(self.snapshot());
        }
        let p = crate::generate::generate(self, stmt)?;
        if self.options.check_only {
            return self.accept(stmt, &p, crate::results::Solution::checked_model());
        }
        let requested = self
            .options
            .solver
            .as_deref()
            .or_else(|| {
                self.solver_names
                    .get(&stmt.kind)
                    .or_else(|| self.solver_names.get("solver"))
                    .map(String::as_str)
            })
            .unwrap_or("auto");
        if !matches!(requested, "highs" | "auto") {
            return Err(Diagnostic::gap(
                stmt.line,
                format!("requested solver '{requested}'"),
            ));
        }
        if crate::proof::infeasible_constant(&p)? {
            let result = crate::results::Solution {
                model_status: 4,
                solve_status: 1,
                solver: if requested == "highs" {
                    "highs"
                } else {
                    "auto"
                },
                ..Default::default()
            };
            return self.accept(stmt, &p, result);
        }
        #[cfg(feature = "native")]
        if matches!(stmt.kind.as_str(), "lp" | "mip" | "rmip") {
            let result = crate::linear::solve(&p, stmt, requested == "auto")?;
            return self.accept(stmt, &p, result);
        }
        Err(Diagnostic::gap(stmt.line, format!("{} solver", stmt.kind)))
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn all_at_declaration_and_pair() {
        let v=run(&Job{source:"Variable x; equations a,b;a..x=l=1; b..x=g=0; model m/all-b/, n/b.x/; equation c; m.holdfixed=1;".into(),..Job::default()});
        let st = &v["state"];
        assert_eq!(st["models"]["m"]["equations"], json!(["a"]), "{v}");
        assert_eq!(st["models"]["n"]["pairs"]["b"], "b.x");
        assert_eq!(st["eqs"]["a"]["type"], "l");
    }
}
