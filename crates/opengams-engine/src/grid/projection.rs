//! A collection during expression evaluation is visible to the right of
//! the call, even before the next statement boundary. Resolve a read from
//! the last matching submission. Preserve unrelated sparse field values.
use crate::ast::{Key, Reference};
use crate::error::Result;
use crate::fields::{Fields, LEVEL, LOWER, MARGINAL, UPPER};
use crate::model::Model;
use crate::runtime::Runtime;

impl Runtime<'_> {
    pub(crate) fn results_pending(&self) -> bool {
        !self.grid.borrow().pending.is_empty()
    }
    pub(crate) fn pending_model(&self, r: &Reference, m: &Model) -> Result<Option<f64>> {
        let grid = self.grid.borrow();
        for (i, load) in grid.pending.iter().enumerate().rev() {
            let a = &load.answer;
            if a.task.s.name == r.name {
                let t = self.solve_times(self.loads + i, a.clock(), r.line)?;
                let attrs = a
                    .result
                    .as_ref()
                    .map_err(Clone::clone)?
                    .attributes(&a.task.s, &a.task.p, m, t);
                return Ok(Some(attrs.get(&r.attr).copied().unwrap_or_default()));
            }
        }
        Ok(None)
    }
    pub(crate) fn pending_fields(&self, name: &str, f: &Fields, k: &Key) -> Option<[f64; 4]> {
        for load in self.grid.borrow().pending.iter().rev() {
            let a = &load.answer;
            let s = a.result.as_ref().ok()?;
            let mut fields = [0.; 4];
            if f.equation {
                let Some((i, r)) = a
                    .task
                    .p
                    .rows
                    .iter()
                    .enumerate()
                    .find(|(_, r)| r.name == name && r.key == *k)
                else {
                    continue;
                };
                fields[LEVEL] = s
                    .levels
                    .get(i)
                    .map_or(f.base[LEVEL], |&v| v - r.level_shift + 0.);
                fields[MARGINAL] = s.duals.get(i).map_or(f.base[MARGINAL], |&v| v + 0.);
                let (lo, up) = r.bounds();
                fields[LOWER] = lo - r.level_shift;
                fields[UPPER] = up - r.level_shift;
            } else {
                let Some(j) = a
                    .task
                    .p
                    .cols
                    .iter()
                    .position(|v| v.name == name && v.key == *k)
                else {
                    continue;
                };
                fields[LEVEL] = s.primal.get(j).map_or(f.base[LEVEL], |&v| v + 0.);
                fields[MARGINAL] = s.reduced.get(j).map_or(f.base[MARGINAL], |&v| v + 0.);
                (fields[LOWER], fields[UPPER]) = f.bounds(k);
            }
            return Some(fields);
        }
        None
    }
}
