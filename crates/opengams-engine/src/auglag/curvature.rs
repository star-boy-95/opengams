//! Strict second-order check for overturning an earlier refusal. An
//! inequality may remove a tangent direction only if the stationarity
//! fit needs it and its price is distinguishable from numerical noise.
use super::{
    Clock, Model, Problem, Row, TOL, maximum, prices::Prices, stationarity::all_slopes, sum,
};
use crate::generate::{Column, residual::ulp};
use opengams_native::dense;

pub(super) fn active(r: &Row, x: &[f64]) -> Option<bool> {
    match r.sense {
        "e" => Some(true),
        "n" => Some(false),
        _ => {
            let grad = all_slopes(r, x)?;
            let scale = maximum(grad.iter().map(|(&j, &g)| g * x[j]))
                .max((r.rhs - super::units::solver_shift(r)?).abs());
            let residual = r.accurate(x, &r.evaluate(x)?);
            Some(residual.abs() <= TOL * scale)
        }
    }
}

/// The search can stop a rounding error beside a bound. A slope that
/// pushes the column there still keeps it from moving either way.
pub(super) fn pinned(v: &Column, x: f64, slope: f64) -> bool {
    let at = |bound: f64| (x - bound).abs() <= (1e-9 * bound.abs()).max(1e-12);
    slope > 1e-9 && at(v.lo) || slope < -1e-9 && at(v.up)
}

pub(super) fn dot(x: &[f64], y: &[f64]) -> f64 {
    sum(x.iter().zip(y).map(|(a, b)| a * b))
}
fn norm(x: &[f64]) -> f64 {
    x.iter().copied().fold(0., f64::hypot)
}

fn across(x: &mut [f64], basis: &[Vec<f64>]) {
    // Re-orthogonalize to reduce cancellation along a nearly parallel row.
    for _ in 0..2 {
        for unit in basis {
            let projection = dot(x, unit);
            for (v, u) in x.iter_mut().zip(unit) {
                *v -= projection * u;
            }
        }
    }
}

/// Estimate the part of a coordinate that is free to move after fixing
/// the equalities. A huge fixed term cannot excuse an idle inequality.
fn movements(m: &Model<'_>, x: &[f64]) -> Option<Vec<f64>> {
    let free = m
        .bounds
        .free
        .iter()
        .copied()
        .filter(|&j| {
            let v = &m.p.cols[j];
            v.lo < x[j] && x[j] < v.up
        })
        .collect::<Vec<_>>();
    let mut basis = Vec::new();
    for c in m.constraints.iter().filter(|c| c.equality()) {
        let grad = all_slopes(c.row, x)?;
        if grad.contains_key(&0) {
            continue;
        }
        let mut v = free
            .iter()
            .map(|&j| {
                let size = if x[j] == 0. { 1. } else { x[j].abs() };
                size * grad.get(&j).copied().unwrap_or(0.)
            })
            .collect::<Vec<_>>();
        let length = norm(&v);
        if length == 0. {
            continue;
        }
        if !length.is_finite() {
            return None;
        }
        for a in &mut v {
            *a /= length;
        }
        across(&mut v, &basis);
        let length = norm(&v);
        if length > 1e-10 {
            for a in &mut v {
                *a /= length;
            }
            basis.push(v);
        }
    }
    let mut moves = vec![0.; x.len()];
    for (i, &j) in free.iter().enumerate() {
        let mut unit = vec![0.; free.len()];
        unit[i] = 1.;
        across(&mut unit, &basis);
        moves[j] = norm(&unit) * x[j].abs();
    }
    Some(moves)
}

fn needed(m: &Model<'_>, x: &[f64], clock: &Clock) -> Option<(Problem, Prices)> {
    let moves = movements(m, x)?;
    let mut idle = Vec::new();
    let mut tight = Vec::new();
    for c in m.constraints.iter().filter(|c| !c.equality()) {
        let grad = all_slopes(c.row, x)?;
        let size = maximum(grad.iter().map(|(&j, &g)| g * moves[j]));
        let slack = -c.sign * c.row.middle(x)?;
        if !size.is_finite() || !slack.is_finite() {
            return None;
        }
        if slack > (1e-12 * size.min(1.)).max(4. * ulp(size)) {
            idle.push(c.index);
        } else {
            tight.push((if size == 0. { slack } else { slack / size }, c.index));
        }
    }
    let fit = |p: &Problem| {
        if clock.expired() {
            return None;
        }
        Model::new(p, m.sign < 0.).fit_prices(x, clock, false)
    };
    let mut p = m.p.clone();
    for &i in &idle {
        p.rows[i].sense = "n";
    }
    for &(_, i) in &tight {
        p.rows[i].sense = "n";
    }
    if let Some(prices) = fit(&p) {
        return Some((p, prices));
    }
    if tight.is_empty() {
        return None;
    }
    for &(_, i) in &tight {
        p.rows[i].sense = m.p.rows[i].sense;
    }
    let mut prices = fit(&p)?;
    tight.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.cmp(&a.1)));
    for (_, i) in tight {
        if clock.expired() {
            return None;
        }
        p.rows[i].sense = "n";
        if let Some(next) = fit(&p) {
            prices = next;
        } else {
            p.rows[i].sense = m.p.rows[i].sense;
        }
    }
    Some((p, prices))
}

pub(super) fn null_space(rows: Vec<f64>, n: usize, eps: f64) -> Option<Vec<f64>> {
    if rows.is_empty() {
        let mut identity = vec![0.; n * n];
        for i in 0..n {
            identity[i * n + i] = 1.;
        }
        return Some(identity);
    }
    let m = rows.len() / n;
    let svd = dense::right_singular(rows, m, n).ok()?;
    let rank = svd
        .values
        .iter()
        .filter(|&&s| s > eps * svd.values[0])
        .count();
    Some(svd.vectors[rank * n..].to_vec())
}

fn positive(h: &[f64], n: usize, tangent: &[f64], eps: f64) -> Option<bool> {
    let scale = maximum(h.chunks_exact(n).map(|r| sum(r.iter().map(|v| v.abs()))));
    let k = tangent.len() / n;
    let mut projected = Vec::with_capacity(k * k);
    for a in tangent.chunks_exact(n) {
        let v = h.chunks_exact(n).map(|row| dot(a, row)).collect::<Vec<_>>();
        for b in tangent.chunks_exact(n) {
            projected.push(dot(&v, b));
        }
    }
    let eigen = dense::symmetric(projected, k).ok()?;
    Some(eigen.values[0] > eps * scale)
}

impl Model<'_> {
    /// A step to the edge of a box can round one representable number
    /// short of the bound. Move the point itself before recovering the
    /// objective, prices and residuals. A nearby point cannot inherit
    /// the smaller tangent space of the active face.
    pub(super) fn finish_box_step(&self, x: &mut [f64]) {
        if self.obj.row.is_none() || !self.constraints.is_empty() || self.coords.is_some() {
            return;
        }
        let edge = |j: usize| {
            let v = &self.p.cols[j];
            if v.lo.is_finite() && x[j].next_down() == v.lo {
                Some(v.lo)
            } else if v.up.is_finite() && x[j].next_up() == v.up {
                Some(v.up)
            } else {
                None
            }
        };
        if !self.bounds.free.iter().any(|&j| edge(j).is_some()) {
            return;
        }
        let Some(old) = self.objective(x) else { return };
        let mut trial = x.to_vec();
        let mut changed = false;
        for &j in &self.bounds.free {
            if let Some(bound) = edge(j)
                && ((bound < x[j] && old.g[j] > 0.) || (bound > x[j] && old.g[j] < 0.))
            {
                trial[j] = bound;
                changed = true;
            }
        }
        if changed && self.objective(&trial).is_some_and(|new| new.f <= old.f) {
            x.copy_from_slice(&trial);
        }
    }

    /// Once the objective definition is eliminated, a box minimum must
    /// have nonnegative curvature on its free face. Check joint directions
    /// even when the search did not have a budget for pairwise probes.
    /// This path uses the sparse derivative schedule and requires no LAPACK.
    pub(super) fn box_curvature(&self, x: &[f64], clock: &Clock, line: usize) -> Option<bool> {
        let Some(i) = self.obj.row else {
            return Some(true);
        };
        let row = &self.p.rows[i];
        if !self.constraints.is_empty() || row.affine.is_some() {
            return Some(true);
        }
        if x.len() != self.p.cols.len() || clock.expired() {
            return None;
        }
        let gradient = self.objective(x)?.g;
        let mut free = vec![false; x.len()];
        let mut sides = vec![0.; x.len()];
        for &j in &self.bounds.free {
            let v = &self.p.cols[j];
            sides[j] = f64::from(x[j] == v.lo) - f64::from(x[j] == v.up);
            // A strict first-order cost for leaving an active bound
            // removes that coordinate from the critical directions.
            free[j] = !(x[j] == v.lo && gradient[j] > 0.
                || x[j] == v.up && gradient[j] < 0.
                || pinned(v, x[j], gradient[j]));
        }
        let mut graph = crate::nonlinear::compile(x.len(), [row], line).ok()?;
        let mut values = vec![0.; graph.hessian_pattern().len()];
        // The magnitude of the objective coefficient is a positive
        // scale. Dividing by it here could underflow a nonzero entry.
        let weight = -self.sign * self.obj.coefficient.signum();
        if !graph.hessian(x, &[weight], &mut values) {
            return None;
        }
        let mut entries = Vec::new();
        for (&[a, b], value) in graph.hessian_pattern().iter().zip(values) {
            let (j, k) = (a as usize, b as usize);
            if value != 0. && *free.get(j)? && *free.get(k)? {
                entries.push(([j, k], crate::rational::Q::from_float(value)?));
            }
        }
        Some(crate::proof::curvature::box_nonnegative(
            self.p,
            row,
            self.obj.coefficient,
            weight,
            (&free, &sides),
            entries,
            || clock.expired(),
        ))
    }

    pub(super) fn curvature(&self, x: &[f64], clock: &Clock, line: usize) -> Option<bool> {
        if self.p.rows.iter().all(|r| r.affine.is_some()) {
            return Some(true);
        }
        let objective = self.obj.row?;
        let (p, prices) = needed(self, x, clock)?;
        let mut noise = vec![1e-9_f64; x.len()];
        let mut entries = Vec::new();
        for (i, r) in p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n") {
            let g = all_slopes(r, x)?;
            for (&j, &a) in g.iter() {
                noise[j] = noise[j].max(1e-4 * (a * prices.duals[i]).abs());
            }
            entries.push((i, r, g));
        }
        let free = self
            .bounds
            .free
            .iter()
            .copied()
            .filter(|&j| {
                let v = &p.cols[j];
                (v.lo < x[j] && x[j] < v.up) || prices.reduced[j].abs() <= noise[j]
            })
            .collect::<Vec<_>>();
        let n = free.len();
        if n == 0 {
            return Some(true);
        }
        let mut rows = Vec::new();
        let mut weighted = [Vec::new(), Vec::new()];
        for (i, r, g) in &entries {
            let binding = active(r, x)?;
            let weight = -self.sign * prices.duals[*i];
            let priced = *i == objective
                || binding
                    && free
                        .iter()
                        .any(|j| (weight * g.get(j).copied().unwrap_or(0.)).abs() > noise[*j]);
            weighted[0].push(if priced { weight } else { 0. });
            weighted[1].push(if binding { weight } else { 0. });
            if binding && *i != objective && (priced || r.sense == "e") {
                let mut top = maximum(free.iter().filter_map(|j| g.get(j).copied()));
                if top == 0. {
                    top = 1.;
                }
                rows.extend(free.iter().map(|j| g.get(j).copied().unwrap_or(0.) / top));
            }
        }
        let eps = f64::EPSILON * (rows.len() / n).max(n) as f64;
        let tangent = null_space(rows, n, eps)?;
        if tangent.is_empty() {
            return Some(true);
        }
        let mut graph =
            crate::nonlinear::compile(x.len(), entries.iter().map(|(_, r, _)| *r), line).ok()?;
        let mut values = vec![0.; graph.hessian_pattern().len()];
        let mut h = vec![0.; n * n];
        for weights in &weighted {
            if clock.expired()
                || !graph.hessian(x, weights, &mut values)
                || !values.iter().all(|x| x.is_finite())
            {
                return None;
            }
            h.fill(0.);
            for (&[i, j], &v) in graph.hessian_pattern().iter().zip(&values) {
                if let (Ok(a), Ok(b)) = (
                    free.binary_search(&(i as usize)),
                    free.binary_search(&(j as usize)),
                ) {
                    h[a * n + b] = v;
                    h[b * n + a] = v;
                }
            }
            if !positive(&h, n, &tangent, eps)? {
                return Some(false);
            }
        }
        Some(true)
    }
}
