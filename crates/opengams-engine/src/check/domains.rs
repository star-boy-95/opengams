//! Check the index positions known from the text. A set without a domain
//! or records may still acquire its dimension from a load, so an unknown
//! width defers the whole reference to the declarations or execution pass.
use super::Checker;
use crate::arithmetic::Op;
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::runtime::Runtime;
use crate::source::Mode;
use std::collections::{BTreeSet, HashMap, HashSet};

struct Literal {
    name: String,
    domain: String,
    label: Label,
    line: usize,
}

/// The enclosing top-level statement fixes the point at which the set's
/// declaration data must contain the label, even inside a loop or branch.
#[derive(Default)]
pub(crate) struct LabelChecks(HashMap<usize, Vec<Literal>>, BTreeSet<String>);

impl LabelChecks {
    pub(super) fn with_given(mut self, given: HashSet<String>) -> Self {
        self.1 = given.into_iter().collect();
        self
    }
    /// The names that have data or a value after the last statement.
    pub(crate) fn given(&self) -> BTreeSet<String> {
        self.1.clone()
    }

    pub(crate) fn validate(&self, position: usize, rt: &Runtime<'_>) -> Result<()> {
        for item in self.0.get(&position).into_iter().flatten() {
            if let Some(set) = rt.sets.get(&item.domain)
                && !set.elements.contains_key(&[item.label][..])
            {
                let label = quoted(&rt.labels.folded[item.label as usize]);
                return Err(Diagnostic::eval(
                    item.line,
                    format!(
                        "Domain violation for '{}': {label} is not a member of set '{}' (GAMS error 170)",
                        item.name, item.domain
                    ),
                ));
            }
        }
        Ok(())
    }

    pub(super) fn discard_head(&mut self, position: usize) {
        self.0.remove(&position);
    }
}

struct Index<'a> {
    // In p(sub(i)), both i and sub restrict this position.
    sets: Vec<&'a str>,
    written: &'a str,
    literal: Option<Label>,
}

impl Checker<'_> {
    fn positions<'s>(&'s self, name: &'s str) -> Option<Vec<&'s str>> {
        let root = self.root(name);
        if root == "*" {
            return Some(vec![root]);
        }
        let symbol = self.symbols.get(root)?;
        if symbol.kind != SymbolKind::Set {
            return None;
        }
        let domain = symbol.domain.as_ref()?;
        Some(if domain.len() == 1 {
            vec![root]
        } else {
            domain.iter().map(String::as_str).collect()
        })
    }

    pub(super) fn declared_domain(&self, item: &Declaration) -> Result<Option<Vec<String>>> {
        let old = self.symbols.get(&item.name);
        if item.domain.is_empty() {
            if let Some(previous) = old.and_then(|s| s.domain.as_ref()) {
                return Ok(Some(previous.clone()));
            }
            if item.subtype == "scalar" && old.is_none() {
                return Ok(Some(Vec::new()));
            }
            if matches!(item.kind, SymbolKind::Set | SymbolKind::Param)
                && let Some(row) = item.data.as_ref().and_then(|d| d.first())
                && row.expansion.is_none()
            {
                return Ok(Some(vec!["*".to_owned(); row.key.len()]));
            }
            return Ok(None);
        }
        let mut domain = Vec::new();
        for d in &item.domain {
            if item.kind == SymbolKind::Set
                && d == &item.name
                && (old.is_none() || item.domain.len() == 1)
            {
                domain.push(if item.domain.len() == 1 {
                    d.clone()
                } else {
                    "*".into()
                });
                continue;
            }
            let Some(sets) = self.positions(d) else {
                return Ok(None);
            };
            if domain.len() + sets.len() > 20 {
                return Ok(None); // the declarations pass reports the dimension limit
            }
            domain.extend(sets.into_iter().map(str::to_owned));
        }
        if let Some(symbol) = old
            && symbol.domain.is_none()
            && symbol.assigned_dim.is_some_and(|n| n != domain.len())
        {
            return Err(Diagnostic::eval(
                item.line,
                format!(
                    "Redeclaration of '{}' changes its dimension (index arity mismatch)",
                    item.name
                ),
            ));
        }
        Ok(Some(domain))
    }

    fn fits<'s>(&'s self, mut name: &'s str, declared: &str) -> bool {
        // A self-domain (s(s)) or a cycle of redeclarations must terminate.
        for _ in 0..=self.symbols.len() {
            if name == declared || declared == "*" {
                return true;
            }
            let Some([parent]) = self.symbols.get(name).and_then(|s| s.domain.as_deref()) else {
                return false;
            };
            if parent == name {
                return false;
            }
            name = parent;
        }
        false
    }

    fn compatible(&self, arg: &Index<'_>, declared: &str) -> bool {
        arg.sets.is_empty() || arg.sets.iter().any(|name| self.fits(name, declared))
    }

    fn permuted(&self, found: &[Index<'_>], declared: &[String]) -> bool {
        let mut left: Vec<_> = declared.iter().collect();
        for arg in found {
            let Some(n) = left.iter().position(|d| self.compatible(arg, d)) else {
                return false;
            };
            left.remove(n);
        }
        true
    }

    fn restricted<'s>(&'s self, args: &[Id], out: &mut Vec<Index<'s>>) -> Option<()> {
        for &id in args {
            let expr = match &self.program.exprs[id].expr {
                Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, _) => {
                    &self.program.exprs[*base].expr
                }
                other => other,
            };
            let Expr::Ref(r) = expr else {
                let literal = match expr {
                    Expr::Text(s) => self.program.labels.find(s),
                    _ => None,
                };
                out.push(Index {
                    sets: vec![],
                    written: "",
                    literal,
                });
                continue;
            };
            let sets = self.positions(&r.name);
            if r.args.is_empty() {
                out.extend(sets?.into_iter().map(|name| Index {
                    sets: vec![name],
                    written: &r.name,
                    literal: None,
                }));
            } else {
                let start = out.len();
                self.restricted(&r.args, out)?;
                let inner = &mut out[start..];
                // The filter itself checks its literals against its own domain.
                for arg in inner.iter_mut() {
                    arg.literal = None;
                }
                if let Some(sets) = sets
                    && sets.len() == inner.len()
                {
                    for (arg, name) in inner.iter_mut().zip(sets) {
                        if !arg.sets.is_empty() {
                            arg.sets.push(name);
                        }
                    }
                }
            }
        }
        Some(())
    }

    pub(super) fn assignment_width(&mut self, target: &Reference) {
        if self.symbols.get(&target.name).is_some_and(|s| {
            s.kind != SymbolKind::Set && s.domain.is_none() && s.assigned_dim.is_none()
        }) {
            let mut found = vec![];
            let width = self
                .restricted(&target.args, &mut found)
                .map(|_| found.len());
            if let Some(s) = self.symbols.get_mut(&target.name) {
                s.assigned_dim = width;
            }
        }
    }

    pub(super) fn reference(&mut self, r: &Reference, bare: bool) -> Result<()> {
        let name = &r.name;
        self.visible(name, r.line)?;
        let Some(symbol) = self.symbols.get(self.root(name)) else {
            return Ok(());
        };
        let Some(declared) = &symbol.domain else {
            return Ok(());
        };
        if r.args.is_empty() && (bare || declared.is_empty() || symbol.kind == SymbolKind::Set) {
            return Ok(());
        }
        let mut found = Vec::with_capacity(r.args.len());
        if self.restricted(&r.args, &mut found).is_none() {
            return Ok(());
        }
        if found.len() != declared.len() {
            let hint = if declared.is_empty() {
                ", since it is a scalar".into()
            } else {
                format!(". It is declared as {name}({})", declared.join(","))
            };
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "Index arity mismatch for '{name}': expected {}, got {} (GAMS error 148){hint}",
                    declared.len(),
                    found.len()
                ),
            ));
        }
        if self.source.modes(r.line).has(Mode::Uni) {
            return Ok(());
        }
        let mut labels = Vec::new();
        for (index, wanted) in found.iter().zip(declared) {
            if !self.compatible(index, wanted) {
                let advice = if found.len() > 1 && self.permuted(&found, declared) {
                    "The indices seem to be in the wrong order".into()
                } else {
                    format!("Use '{wanted}', an alias or a subset of it")
                };
                return Err(Diagnostic::eval(
                    r.line,
                    format!(
                        "Domain violation for '{name}': it is declared over '{wanted}', but '{}' is used here (GAMS error 171). {advice}: the declaration is {name}({})",
                        index.written,
                        declared.join(",")
                    ),
                ));
            }
            if let Some(label) = index.literal
                && wanted != "*"
                && !self.changed_sets.contains(wanted)
            {
                labels.push(Literal {
                    name: name.clone(),
                    domain: wanted.clone(),
                    label,
                    line: r.line,
                });
            }
        }
        if !labels.is_empty() {
            self.labels
                .0
                .entry(self.position)
                .or_default()
                .extend(labels);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn evaluate(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }

    #[test]
    fn checks_domains_in_dead_code_and_unsolved_equations() {
        let start = "set i /a,b/, j /c/, sub(i) /b/; alias(i,k); parameter p(i,j) /a.c 1/, q(sub); scalar r;";
        let good = evaluate(&format!("{start} q(sub(k)) = p(k,'c'); display q;"));
        assert!(good.get("error").is_none(), "{good}");
        for (text, expected) in [
            (
                "if(0, r = sum((i,j), p(j,i)););",
                "The indices seem to be in the wrong order",
            ),
            ("q(i) = 2;", "Use 'sub', an alias or a subset of it"),
            (
                "equation e; e.. r =e= p(i);",
                "expected 2, got 1 (GAMS error 148)",
            ),
            (
                "equation e(j); e(i).. r =e= 1;",
                "declared over 'j', but 'i' is used here",
            ),
        ] {
            let v = evaluate(&format!("{start}\n{text}"));
            assert_eq!(v["error"]["line"], 2, "{v}");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(expected),
                "{v}"
            );
        }
    }

    #[test]
    fn literal_uses_set_at_the_enclosing_statement() {
        let start = "set i/a/,j/b/,k/c/,ij(i,j)/a.b/; parameter p(i,j,k) /a.b.c 1/; scalar r;";
        let v = evaluate(&format!(
            "{start}\nloop(ij, r=p(ij,'D'););\n$onMulti\nset k/d/;"
        ));
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Domain violation for 'p': 'd' is not a member of set 'k' (GAMS error 170)"
        );
        let v = evaluate("set i/a/, s(i); parameter p(s); s(i)=yes; p('a')=2;");
        assert_eq!(v["state"]["params"]["p"]["records"][0][1], 2., "{v}");
    }

    #[test]
    fn order_requires_static_membership_unless_turned_off() {
        let start = "set i/a,b/, s(i); alias(s,k); s(i)=yes; parameter p(i); p(i)=1; scalar n;";
        for expr in ["ord(k)", "p(k-1)"] {
            let v = evaluate(&format!("{start}\nn=sum(k, {expr});"));
            assert!(
                v["error"]["message"]
                    .as_str()
                    .unwrap()
                    .contains("GAMS error 198"),
                "{v}"
            );
            let v = evaluate(&format!("{start}\n$offOrder\nn=sum(k, {expr});"));
            assert!(v.get("error").is_none(), "{v}");
        }
    }

    #[test]
    fn first_assignment_limits_late_declarations() {
        let v = evaluate("variable x; x.l=1;\nset i/a/; variable x(i);");
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Redeclaration of 'x' changes its dimension (index arity mismatch)"
        );
        let v = evaluate("set i/a/; alias(*,i);");
        assert_eq!(
            v["error"]["message"], "Alias(*, i): 'i' is already a set",
            "{v}"
        );
    }
}
