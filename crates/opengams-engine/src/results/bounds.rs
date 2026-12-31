//! Levels after a solve. The User's Guide (Variables, "Fixing Variables"):
//! "A solve statement will project the activity level within the active
//! bounds." So a fixed variable ends at its fixed value, also one that
//! holdFixed took out of the model. A point that is reported as infeasible
//! keeps its other levels, since the listing marks those outside the bounds.
use super::{LEVEL, Problem, Runtime, Solution};
use crate::ast::Key;
use crate::fields::Fields;

/// What the solvers may miss a bound by.
const TOLERANCE: f64 = 1e-6;

fn project(x: f64, lo: f64, up: f64, infeasible: bool) -> f64 {
    let near = |bound: f64| !infeasible && (x - bound).abs() <= TOLERANCE * bound.abs().max(1.);
    if lo == up || x < lo && near(lo) {
        lo
    } else if x > up && near(up) {
        up
    } else {
        x
    }
}

/// The solution with levels inside the bounds; none if they are already.
pub(super) fn inside(p: &Problem, result: &Solution) -> Option<Solution> {
    let infeasible = matches!(result.model_status, 4 | 5 | 6 | 10 | 19);
    let level = |j: usize| project(result.primal[j], p.cols[j].lo, p.cols[j].up, infeasible);
    let n = result.primal.len().min(p.cols.len());
    let first = (0..n).find(|&j| level(j) != result.primal[j])?;
    let mut out = result.clone();
    for j in first..n {
        out.primal[j] = level(j);
    }
    Some(out)
}

impl Fields {
    /// The level without a solution: the default, inside the bounds.
    pub(super) fn reset_level(&mut self, key: &Key, lo: f64, up: f64) {
        self.reset(LEVEL, key);
        let x = self.get(LEVEL, key);
        if !(lo..=up).contains(&x) {
            self.keep(LEVEL, key.clone(), if x < lo { lo } else { up });
        }
    }
}

impl Runtime<'_> {
    /// The variables that holdFixed took out of the model.
    pub(super) fn set_held(&mut self, p: &Problem) {
        for (name, values) in &p.held {
            if let Some(v) = self.vars.get_mut(name) {
                for (key, &x) in values {
                    v.keep(LEVEL, key.clone(), x + 0.0);
                }
            }
        }
    }
}
