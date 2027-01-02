//! Preserve subexpressions that differ between generation and verification.
//! A product can vanish only in binary64, and the original terms of an
//! indexed operation can be visited in a different order on a later solve.
use super::{Builder, Column, Diagnostic, Result, Step};

#[derive(Default)]
pub(super) struct Vanished {
    replacements: Vec<(usize, usize, Vec<Step>)>,
    columns: Vec<Column>,
}

impl Vanished {
    pub fn replace(&mut self, start: usize, end: usize, written: Vec<Step>) {
        self.replacements.push((start, end, written));
    }

    pub fn insert_negation(&mut self, split: usize) {
        for (start, end, _) in &mut self.replacements {
            if *start >= split {
                *start += 1;
                *end += 1;
            }
        }
    }

    pub fn from(&self, n: usize) -> bool {
        self.replacements.last().is_some_and(|(i, _, _)| *i >= n)
    }

    pub fn truncate(&mut self, n: usize) {
        self.replacements
            .truncate(self.replacements.partition_point(|(i, _, _)| *i < n));
    }

    // Undo just the changes inside this subtree. A product can itself
    // be a factor of a subsequent product with a rounded-away constant.
    pub fn restore(&mut self, ops: Vec<Step>, start: usize) -> Vec<Step> {
        if !self.from(start) {
            return ops;
        }
        let first = self.replacements.partition_point(|(i, _, _)| *i < start);
        let mut out = Vec::new();
        let mut next = 0;
        for (i, end, subtree) in self.replacements.drain(first..) {
            out.extend_from_slice(&ops[next..i - start]);
            out.extend(subtree);
            next = end - start;
        }
        out.extend_from_slice(&ops[next..]);
        out
    }
}

impl Builder<'_> {
    pub(super) fn omit_product(
        &mut self,
        ops: &mut Vec<Step>,
        start: usize,
        columns: usize,
        line: usize,
    ) -> Result<()> {
        let written = ops.split_off(start);
        let mut written = self.vanished.restore(written, start);
        self.truncate(ops, start);
        // Keep any first uses here out of the solver's column order.
        let base = self.vanished.columns.len();
        if self.p.cols.len() - columns > 2_000_000 - base {
            return Err(Diagnostic::gap(line, "original column count limit"));
        }
        for var in self.p.cols.drain(columns..) {
            if let Some(&vid) = self.var_ids.get(&var.name) {
                self.var_lookup[vid].remove(var.key.as_slice());
            }
            self.vanished.columns.push(var);
        }
        for step in &mut written {
            if let Step::Column(j) = *step
                && j >= columns
            {
                *step = Step::Absent(base + j - columns);
            }
        }
        self.vanished.replace(start, start + 1, written);
        ops.push(Step::Number(0.));
        Ok(())
    }

    /// Under holdFixed a constant row disappears immediately, before
    /// restore_columns can reconnect omitted terms. Use temporary local
    /// coordinates for the proof, preserving each distinct column's
    /// original bounds without reserving any solver columns.
    pub(super) fn eliminated(
        &mut self,
        mut ops: Vec<Step>,
        sense: &str,
        line: usize,
        name: &str,
    ) -> Result<f64> {
        if !ops.iter().any(|op| matches!(op, Step::Absent(_))) {
            return self
                .constants
                .eliminated(&ops, &self.p.cols, sense, line, name);
        }
        let mut cols = Vec::new();
        let mut index = std::collections::HashMap::new();
        for step in &mut ops {
            let var = match *step {
                Step::Column(j) => self.p.cols.get(j),
                Step::Absent(j) => self.vanished.columns.get(j),
                _ => continue,
            }
            .ok_or_else(|| Diagnostic::gap(line, "missing column in eliminated row"))?;
            let j = index.entry((&var.name, &var.key)).or_insert_with(|| {
                cols.push(var.clone());
                cols.len() - 1
            });
            *step = Step::Column(*j);
        }
        self.constants.eliminated(&ops, &cols, sense, line, name)
    }

    // By now a later term may have brought a missing variable back
    // into the model. Otherwise drop_unused will mark it absent.
    pub(super) fn restore_columns(&mut self, line: usize) -> Result<()> {
        if self.vanished.columns.is_empty() {
            return Ok(());
        }
        let columns = std::mem::take(&mut self.vanished.columns);
        let mut indices = Vec::with_capacity(columns.len());
        for var in columns {
            let vid = self.var_id(&var.name);
            let keys = &mut self.var_lookup[vid];
            let index = if let Some(&j) = keys.get(var.key.as_slice()) {
                j
            } else {
                let j = self.p.cols.len();
                if j >= 2_000_000 {
                    return Err(Diagnostic::gap(line, "original column count limit"));
                }
                keys.insert(crate::store::InlineKey::from_slice(&var.key), j);
                self.p.cols.push(var);
                j
            };
            indices.push(index);
        }
        for row in &mut self.p.rows {
            for op in &mut row.expression {
                if let Step::Absent(i) = *op {
                    *op = Step::Column(indices[i]);
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;

    #[test]
    fn eliminated_rows_keep_the_bounds_of_columns_lost_in_floating_point() {
        for other in ["", "equation k; k..x+y=l=100;"] {
            let v = run(&Job {
                source: format!(
                    "variables x,y,z;x.lo=2;y.up=-2;equations e,g; e..(1e16+1-1e16)*(x-y)=l=3;g..z=e=1;{other}model m/all/;m.holdfixed=1;solve m using lp min z;"
                ),
                ..Job::default()
            });
            assert!(
                v["error"]["message"]
                    .as_str()
                    .is_some_and(|s| s.contains("is infeasible by 1")),
                "{v}"
            );
        }
    }

    #[test]
    fn only_a_surviving_term_can_reserve_a_column() {
        let lost = "(1e16+1-1e16)";
        for term in [
            format!("{lost}*sqr(x)"),
            format!("{lost}*(sqr(x)+{lost}*sqr(y))"),
            format!("sum(i,{lost}*sqr(x)+{lost}*exp(y))"),
        ] {
            let out = run(&Job {
                source: format!(
                    "set i/1*3/; variables z,x,y,w; equations e,f; e.. z=e={term}+sqr(w); f.. x=e=2; model m/all/; solve m using nlp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(
                out["solves"][0]["columns"],
                json!([["z", []], ["w", []], ["x", []]]),
                "{out}"
            );
        }
    }

    #[cfg(feature = "native")]
    #[test]
    fn a_dropped_product_is_preserved_in_the_written_equation() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // With the full bound on y, x = 0 could be feasible. The solver
        // never sees y. Keep its point and the pure right-hand side 2.
        let out = run(&Job {
            source: "positive variables x,y; x.up=4; y.up=1e9; equation e; e.. sqr(x)=g=2-(10+1e-16-10)*sqr(y); model m/all/; option nlp=ipopt; solve m using nlp min x;".into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{out}");
        assert_eq!(r["solve_status"], 4);
        assert_eq!(r["columns"], json!([["x", []]]));
        assert!((r["equation_levels"][0].as_f64().unwrap() - 2.).abs() < 1e-6);
    }
}
