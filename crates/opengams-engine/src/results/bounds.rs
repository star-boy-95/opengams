//! Fixed variables after a solve. The User's Guide (Variables, "Fixing
//! Variables"): "A solve statement will project the activity level within the
//! active bounds." So a fixed variable ends at its fixed value, also one that
//! holdFixed took out of the model. Every other level is that of the solver,
//! even where it misses a bound by its tolerance: the equations hold at the
//! point that the solver found, and moving many levels by a little can move
//! an equation with large coefficients by a lot.
use super::{LEVEL, Problem, Runtime, Solution};
use crate::ast::Key;
use crate::fields::Fields;

/// The solution with fixed variables at their value; none if they are there.
pub(super) fn fixed(p: &Problem, result: &Solution) -> Option<Solution> {
    let moved = |x: f64, j: usize| p.cols[j].lo == p.cols[j].up && x != p.cols[j].lo;
    let n = result.primal.len().min(p.cols.len());
    let first = (0..n).find(|&j| moved(result.primal[j], j))?;
    let mut out = result.clone();
    for j in first..n {
        if moved(out.primal[j], j) {
            out.primal[j] = p.cols[j].lo;
        }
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column;

    #[test]
    fn only_fixed_variables_are_moved() {
        let column = |lo, up| Column {
            name: "x".into(),
            key: Vec::new(),
            lo,
            up,
            initial: 0.,
            integer: false,
        };
        let p = Problem {
            cols: vec![column(1., 2.), column(3., 3.), column(5e-6, 1.)],
            ..Default::default()
        };
        let mut result = Solution {
            primal: vec![1. - 1e-9, 3. + 1e-9, 5e-6 - 1e-12],
            ..Default::default()
        };
        let got = fixed(&p, &result).unwrap().primal;
        assert_eq!(got, [1. - 1e-9, 3., 5e-6 - 1e-12]);
        result.primal[1] = 3.;
        assert!(fixed(&p, &result).is_none());
    }
}
