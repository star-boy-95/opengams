//! Test a fitted Lagrangian along the projected gradient before
//! reconsidering a refusal. Restore all binding equations together.
use super::{
    Clock, Model, maximum,
    stationarity::{Sparse, all_slopes, least_squares},
};
use crate::generate::residual::ulp;

impl Model<'_> {
    pub(super) fn project(
        &self,
        x: &mut [f64],
        active: &[(usize, f64)],
        direction: &Sparse,
        clock: &Clock,
    ) -> Option<()> {
        for _ in 0..4 {
            let mut columns = vec![Sparse::new(); direction.len()];
            let mut errors = Vec::with_capacity(active.len());
            for (i, &(row, sign)) in active.iter().enumerate() {
                let r = &self.p.rows[row];
                let mut error = r.middle(x)?;
                let grad = all_slopes(r, x)?;
                let slope = |j: &usize| grad.get(j).copied().unwrap_or(0.);
                let mut top = maximum(direction.iter().map(|(j, _)| slope(j)));
                if top == 0. {
                    top = 1.;
                }
                if r.sense != "e" {
                    let peak = maximum(direction.iter().map(|(j, _)| slope(j) * x[*j]));
                    error += sign * 4. * ulp(peak);
                }
                errors.push(-error / top);
                for (col, (j, _)) in columns.iter_mut().zip(direction) {
                    col.push((i, slope(j) / top));
                }
            }
            let size = maximum(errors.iter().copied());
            if size == 0. {
                break;
            }
            for e in &mut errors {
                *e /= size;
            }
            let (_, step) = least_squares(&errors, &columns, clock)?;
            let mut changed = false;
            for (&(j, _), v) in direction.iter().zip(step) {
                let before = x[j];
                x[j] += size * v;
                changed |= x[j] != before;
            }
            if !changed {
                break;
            }
        }
        Some(())
    }

    pub(super) fn joint(
        &self,
        x: &[f64],
        active: &[(usize, f64)],
        mut direction: Sparse,
        clock: &Clock,
    ) -> Option<bool> {
        if direction.iter().all(|&(_, v)| v == 0.) {
            return Some(true);
        }
        for (j, d) in &mut direction {
            let col = &self.p.cols[*j];
            if x[*j] <= col.lo && *d < 0. || x[*j] >= col.up && *d > 0. {
                *d = 0.;
            }
        }
        let norm = maximum(direction.iter().map(|&(_, d)| d));
        if !norm.is_finite() || norm == 0. {
            return Some(false);
        }
        let mut radius = maximum(
            direction
                .iter()
                .filter(|&&(_, d)| d != 0.)
                .map(|&(j, _)| x[j]),
        );
        if radius == 0. {
            radius = 1.;
        }
        for (j, d) in &mut direction {
            *d /= norm;
            if *d != 0. {
                let col = &self.p.cols[*j];
                let bound = if *d > 0. { col.up } else { col.lo };
                radius = radius.min((bound - x[*j]) / *d);
            }
        }
        if radius <= 0.
            || direction
                .iter()
                .all(|&(j, d)| x[j] + 0.5 * radius * d == x[j])
        {
            return Some(false);
        }
        let mut base = 0.;
        for length in [0., 1e-6, 1e-5, 1e-4, 1e-3, 0.01, 0.1, 0.5] {
            if clock.expired() {
                return None;
            }
            let mut y = x.to_vec();
            for &(j, d) in &direction {
                y[j] += length * radius * d;
            }
            self.project(&mut y, active, &direction, clock)?;
            let value = self.centered_value(&y)?;
            if length == 0. {
                base = value;
            } else if self.sign * (base - value) > 64. * ulp(base) && self.admissible(x, &mut y)? {
                return Some(false);
            }
        }
        Some(true)
    }
}
