//! An implicit domain (i<) collects one coordinate of each data record.
//! Positions refer to domains, not individual labels. A tuple set to the
//! left therefore advances the coordinate by its full width.
use crate::ast::{Declaration, Record, SymbolKind};
use crate::error::{Diagnostic, Result};
use crate::runtime::Runtime;
use crate::source::Mode;
use std::collections::HashSet;

impl Runtime<'_> {
    pub(super) fn implicit_data(
        &mut self,
        item: &Declaration,
        domain: &[String],
        data: &[Record],
    ) -> Result<()> {
        if !item.implicit.is_empty() {
            self.implicit
                .insert(item.name.clone(), item.implicit.clone());
        }
        let Some(positions) = self.implicit.get(&item.name) else {
            return Ok(());
        };
        let line = item.line;
        let mut targets = Vec::<(String, Vec<usize>)>::new();
        let domain = if domain.is_empty() && item.kind != SymbolKind::Param {
            self.meta(&item.name).map_or(domain, |(_, d)| d)
        } else {
            domain
        };
        for &n in positions {
            let Some(name) = domain.get(n) else {
                continue;
            };
            if self.aliases.contains_key(name) {
                return Err(Diagnostic::eval(
                    line,
                    format!("Implicit domain '{name}' cannot be an alias"),
                ));
            }
            let Some(s) = self.sets.get(name) else {
                let kind = self
                    .meta(name)
                    .map(|(k, _)| k.name())
                    .or_else(|| self.program.acronyms.contains(name).then_some("acronym"));
                return Err(Diagnostic::eval(
                    line,
                    if let Some(kind) = kind {
                        format!("Implicit domain '{name}' is declared as {kind}, not a set")
                    } else {
                        format!("Implicit domain set '{name}' is not declared")
                    },
                ));
            };
            if s.dim > 1 {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Implicit domain set '{name}' must be 1-dimensional, not {}-dimensional",
                        s.dim
                    ),
                ));
            }
            let coord = self.dimension(&domain[..n]);
            if let Some((_, places)) = targets.iter_mut().find(|(k, _)| k == name) {
                places.push(coord);
            } else {
                targets.push((name.clone(), vec![coord]));
            }
        }
        let modes = self.source.modes(line);
        for (name, coords) in targets {
            let mut seen = HashSet::new();
            let keys = coords
                .iter()
                .flat_map(|&n| data.iter().filter_map(move |r| r.key.get(n).copied()))
                .filter(|&id| seen.insert(id))
                .map(|id| vec![id])
                .collect::<Vec<_>>();
            if keys.is_empty() {
                continue;
            }
            if !modes.has(Mode::Multi) && !self.sets[&name].elements.is_empty() {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Implicit set '{name}' already has data (use $onMulti to merge or $onMultiR to replace)"
                    ),
                ));
            }
            if modes.has(Mode::MultiR) {
                self.retain_domain(&name, keys.iter().collect(), None, line)?;
            }
            let over = &self.sets[&name].domain;
            if !over.is_empty() {
                for k in &keys {
                    self.validate_key(&name, over, k, line, false)?;
                }
            }
            let Some(set) = self.sets.get_mut(&name) else {
                return Err(Diagnostic::gap(line, "implicit domain disappeared"));
            };
            set.invalidate();
            if modes.has(Mode::MultiR) {
                set.elements.clear();
                set.unordered = false;
            }
            let mut unordered = set.unordered;
            for k in keys {
                if !set.elements.contains_key(&k) {
                    unordered |= set
                        .elements
                        .last_key_value()
                        .is_some_and(|(last, _)| last > &k);
                    set.elements.insert(k, String::new());
                }
            }
            set.unordered = unordered;
            set.limit_singleton(&name, modes.has(Mode::StrictSingleton), line)?;
        }
        Ok(())
    }
}

impl crate::store::Set {
    pub(super) fn limit_singleton(&mut self, name: &str, strict: bool, line: usize) -> Result<()> {
        if self.singleton && self.elements.len() > 1 {
            if strict {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Singleton set '{name}' with more than one element (see $onStrictSingleton)"
                    ),
                ));
            }
            self.invalidate();
            while self.elements.len() > 1 {
                self.elements.pop_last();
            }
            self.unordered = false;
        }
        Ok(())
    }
}
#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn implicit_positions_survive_another_declaration() {
        let src = "set i; variable x(i<) /a.l 1/; scalar r; r=card(i); x.l('a')=5;\n$onMulti\nvariable x(i) /a.l 2,b.l 3/; r=100*r+10*card(i)+sum(i,x.l(i));";
        let a = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            a["state"]["params"]["r"]["records"],
            json!([[[], 228.]]),
            "{a}"
        );
    }
    #[test]
    fn repeated_columns_and_tuple_domains() {
        let a = run(&Job {
            source: "set ij(*,*) /r.s/, t; parameter p(ij,t<,t<) /r.s.a.b 5/;".into(),
            ..Default::default()
        });
        assert_eq!(
            a["state"]["sets"]["t"]["records"],
            json!([[["a"], ""], [["b"], ""]]),
            "{a}"
        );
        let a = run(&Job {
            source: "parameter x(i<) /a 5/;".into(),
            ..Default::default()
        });
        assert_eq!(
            a["error"]["message"],
            "Implicit domain set 'i' is not declared"
        );
    }
}
