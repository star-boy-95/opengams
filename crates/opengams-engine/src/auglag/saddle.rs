//! Tell a local minimum from a saddle. The multipliers balance the first
//! derivatives at both. Look at the curvature that the active rows leave
//! free and, if that cannot decide, search again from nearby points.
use super::{
    Clock, Model, Solution, TOL,
    curvature::{active, dot, null_space, pinned},
    maximum,
    stationarity::{Sparse, all_slopes},
};
use opengams_native::dense;

/// Larger dense decompositions would cost more than the solve.
const DENSE: usize = 500;
/// Relative to the largest second derivative, which carries the error of
/// the multipliers.
const FLAT: f64 = 1e-6;

/// The least curvature along the given tangent directions.
fn least(h: &[f64], n: usize, tangent: &[f64]) -> Option<f64> {
    let images = tangent
        .chunks_exact(n)
        .map(|a| h.chunks_exact(n).map(|row| dot(a, row)).collect::<Vec<_>>())
        .collect::<Vec<_>>();
    let mut reduced = Vec::with_capacity(images.len() * images.len());
    for v in &images {
        reduced.extend(tangent.chunks_exact(n).map(|b| dot(v, b)));
    }
    dense::symmetric(reduced, images.len())
        .ok()?
        .values
        .first()
        .copied()
}

impl Model<'_> {
    pub(super) fn minimum(&self, out: &Solution, clock: &Clock, line: usize) -> Option<bool> {
        let x = &out.primal;
        if !self.box_curvature(x, clock, line)? {
            return Some(false);
        }
        if self
            .p
            .rows
            .iter()
            .all(|r| r.sense == "n" || r.affine.is_some())
        {
            return Some(true);
        }
        match self.tangent_curvature(out, line) {
            Some(decided) => Some(decided),
            None => Some(!self.escapes(out, clock)),
        }
    }

    /// Some(true) for positive curvature on every critical direction,
    /// Some(false) for a direction of negative curvature within all the
    /// active rows. Flat directions leave the question open.
    fn tangent_curvature(&self, out: &Solution, line: usize) -> Option<bool> {
        let x = &out.primal;
        let rows = || {
            self.p
                .rows
                .iter()
                .enumerate()
                .filter(|(_, r)| r.sense != "n")
        };
        let mut graph = crate::nonlinear::compile(x.len(), rows().map(|(_, r)| r), line).ok()?;
        let weights = rows()
            .map(|(i, _)| -self.sign * out.duals[i])
            .collect::<Vec<_>>();
        let mut values = vec![0.; graph.hessian_pattern().len()];
        if !graph.hessian(x, &weights, &mut values) || !values.iter().all(|v| v.is_finite()) {
            return None;
        }
        let mut binding = Vec::new();
        for (i, r) in rows().filter(|&(i, _)| Some(i) != self.obj.row) {
            if active(r, x)? {
                binding.push((all_slopes(r, x)?, r.sense == "e", out.duals[i]));
            }
        }
        // An open side of a bound, or of a row without a price, lets only
        // one of two opposite directions pass. Leave these out to find a
        // descent, and add them all to exclude one.
        let least = |broad: bool| {
            let free = self
                .bounds
                .free
                .iter()
                .copied()
                .filter(|&j| {
                    let v = &self.p.cols[j];
                    v.lo < x[j] && x[j] < v.up && !pinned(v, x[j], self.sign * out.reduced[j])
                        || broad && out.reduced[j].abs() <= 1e-9
                })
                .collect::<Vec<_>>();
            let n = free.len();
            if n == 0 {
                return Some(f64::INFINITY);
            }
            if n > DENSE || binding.len() > 2 * DENSE {
                return None;
            }
            let mut h = vec![0.; n * n];
            for (&[i, j], &v) in graph.hessian_pattern().iter().zip(&values) {
                if let (Ok(a), Ok(b)) = (
                    free.binary_search(&(i as usize)),
                    free.binary_search(&(j as usize)),
                ) {
                    h[a * n + b] = v;
                    h[b * n + a] = v;
                }
            }
            let mut fixed = Vec::new();
            for (grad, equality, price) in &binding {
                let slopes = free.iter().map(|j| grad.get(j).copied().unwrap_or(0.));
                let top = maximum(slopes.clone());
                if top > 0. && (*equality || !broad || (price * top).abs() > 1e-9) {
                    fixed.extend(slopes.map(|g| g / top));
                }
            }
            let eps = f64::EPSILON * (fixed.len() / n).max(n) as f64;
            let tangent = null_space(fixed, n, eps)?;
            if tangent.is_empty() {
                return Some(f64::INFINITY);
            }
            let scale = maximum(h.iter().copied());
            if scale == 0. {
                return Some(0.);
            }
            Some(least(&h, n, &tangent)? / scale)
        };
        if least(false)? < -FLAT {
            return Some(false);
        }
        (least(true)? > FLAT).then_some(true)
    }

    /// Whether the search leaves the point for a better one when it
    /// starts a little beside it. This also finds a descent of higher
    /// order, where the second derivatives vanish.
    fn escapes(&self, out: &Solution, clock: &Clock) -> bool {
        let x = &out.primal;
        if self.obj.row.is_none() {
            return false;
        }
        let mut model = Model::new(self.p, self.sign < 0.);
        let mut rows = Vec::new();
        for c in &mut model.constraints {
            let Some(grad) = all_slopes(c.row, x) else {
                return false;
            };
            let norm = maximum(grad.values().copied());
            c.scale = if norm > 0. { norm } else { 1. };
            c.lambda = -self.sign * c.sign * out.duals[c.index] * c.scale;
        }
        let price = maximum(model.constraints.iter().map(|c| c.lambda));
        model.penalty = 100. * price.max(1.);
        for start in 0..3 {
            let mut y = x.clone();
            for (k, &j) in self.bounds.free.iter().enumerate() {
                // Deterministic, and unrelated between the columns.
                let phase = ((k + 1) as f64 * (start as f64 + 2.).sqrt()).fract();
                let v = &self.p.cols[j];
                y[j] = (x[j] + 0.02 * (phase - 0.5) * x[j].abs().max(1.))
                    .max(v.lo)
                    .min(v.up);
            }
            if clock.expired() {
                return false;
            }
            let mut y = self
                .bounds
                .minimize(y, |y| model.augmented(y), 1e-10, 300, clock)
                .x;
            rows.clear();
            for c in &model.constraints {
                match c.row.middle(&y) {
                    Some(v) if c.equality() || c.sign * v > 0. => rows.push((c.index, c.sign)),
                    Some(_) => {}
                    None => return false,
                }
            }
            let direction: Sparse = self
                .bounds
                .free
                .iter()
                .filter(|&&j| self.p.cols[j].lo < y[j] && y[j] < self.p.cols[j].up)
                .map(|&j| (j, 0.))
                .collect();
            if (rows.is_empty() || self.project(&mut y, &rows, &direction, clock).is_some())
                && self.improves(x, &y, TOL) == Some(true)
                && self.admissible(x, &mut y) == Some(true)
            {
                return true;
            }
        }
        false
    }
}
