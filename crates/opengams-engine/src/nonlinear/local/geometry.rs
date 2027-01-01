//! Numerical null space of the active Jacobian and curvature of the
//! Lagrangian along the corresponding tangent directions.
use super::{Candidate, DENSE, Diagnostic, Face, Primal, Problem, Result, System, TOL};
use opengams_native::dense;

#[derive(Clone)]
pub(super) struct Mode {
    pub value: f64,
    pub vector: Vec<f64>,
}

#[derive(Clone, Default)]
pub(super) struct Modes {
    pub positive: Vec<Mode>,
    pub flat: Vec<Vec<f64>>,
    pub endpoint: Option<Vec<f64>>,
    pub negative: bool,
    /// Explicit probes from the sparse fallback are already fully formed.
    pub sampled: bool,
    /// Residuals within the tolerance are worth something in the objective.
    /// A gain of that size alone does not make the point a saddle.
    pub lenient: bool,
    /// The directions lead down at a tenth of their length.
    pub lower: bool,
}

pub(super) fn dot(a: &[f64], b: &[f64]) -> f64 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}

pub(super) fn add_to(dest: &mut [f64], v: &[f64], scale: f64) {
    for (x, y) in dest.iter_mut().zip(v) {
        *x += scale * y;
    }
}

/// Return B H B^T for the k by n row basis B and the symmetric matrix H.
fn project(h: &[f64], n: usize, basis: &[f64]) -> Vec<f64> {
    let k = basis.len() / n;
    let mut out = vec![0.; k * k];
    let mut tmp = vec![0.; n];
    for (i, u) in basis.chunks(n).enumerate() {
        for (x, row) in tmp.iter_mut().zip(h.chunks(n)) {
            *x = dot(row, u);
        }
        for (j, v) in basis.chunks(n).take(i + 1).enumerate() {
            let item = dot(&tmp, v);
            out[i * k + j] = item;
            out[j * k + i] = item;
        }
    }
    out
}

fn finite(v: &[f64]) -> bool {
    v.iter().all(|x| x.is_finite())
}

/// A large problem can have a small coupled subsystem. A coordinate
/// is isolated only if the Lagrangian has no mixed derivatives there
/// and no inactive row depends on it. A zero slope only suffices on
/// active rows, and its own scaled curvature must be strictly positive.
fn reduce(
    model: &opengams_native::nonlinear::Problem,
    h: &[f64],
    jac: &[f64],
    face: &Face,
    free: &mut Vec<usize>,
) -> Option<Modes> {
    let n = face.scale.len();
    let mut diagonal = vec![0.; n];
    let mut coupled = vec![false; n];
    for (&[i, j], &v) in model.hessian.iter().zip(h) {
        if i == j {
            diagonal[i as usize] = v;
        } else {
            coupled[i as usize] = true;
            coupled[j as usize] = true;
        }
    }
    for (&[i, j], &v) in model.jacobian.iter().zip(jac) {
        if v != 0. || !face.active[i as usize] {
            coupled[j as usize] = true;
        }
    }
    free.retain(|&j| coupled[j] || diagonal[j] * face.scale[j].powi(2) <= 2. * TOL);
    if face.active.len().max(free.len()) <= DENSE && n.saturating_mul(free.len()) <= DENSE * DENSE {
        return None;
    }

    // Above the dense limit, probe the smallest diagonal and a spread
    // of coordinates. Neither test alone warrants accepting a minimum.
    let mut modes = Modes {
        sampled: true,
        ..Default::default()
    };
    let movable = |j: usize| !face.pinned[j] && model.objective.is_none_or(|(col, _)| j != col);
    if let Some(j) = (0..n).filter(|&j| movable(j)).min_by(|&i, &j| {
        diagonal[i]
            .partial_cmp(&diagonal[j])
            .unwrap_or(std::cmp::Ordering::Equal)
    }) {
        let mut axis = vec![0.; n];
        axis[j] = face.scale[j];
        modes.flat.push(axis);
        modes.flat.push(
            (0..n)
                .map(|i| {
                    if movable(i) {
                        (i as f64).cos() * face.scale[i]
                    } else {
                        0.
                    }
                })
                .collect(),
        );
    }
    Some(modes)
}

impl System {
    /// Second derivatives where the point can move. A column that is still
    /// has no part in any direction, and x**1.8 has none at a bound of 0.
    pub(super) fn hessian(
        &mut self,
        x: &[f64],
        weights: &[f64],
        still: &[bool],
    ) -> Result<Vec<f64>> {
        let mut h = vec![0.; self.problem.hessian.len()];
        let defined = self.graph.hessian(x, weights, &mut h);
        for (v, &[i, j]) in h.iter_mut().zip(&self.problem.hessian) {
            if still[i as usize] || still[j as usize] {
                *v = 0.;
            }
        }
        if !defined || !finite(&h) {
            return Err(Diagnostic::gap(
                self.line,
                "undefined Hessian during tangent check",
            ));
        }
        Ok(h)
    }

    fn curvature(&self, h: &[f64], d: &[f64]) -> f64 {
        self.problem
            .hessian
            .iter()
            .zip(h)
            .map(|(&[i, j], &v)| v * d[i as usize] * d[j as usize] * if i == j { 1. } else { 2. })
            .sum()
    }

    /// Keep active multipliers. Bound each other row with a diagonal
    /// Gershgorin lower bound throughout the interval from zero to its
    /// current multiplier. This avoids assigning reliable curvature to
    /// an inequality that might stop binding.
    fn lower_hessian(
        &mut self,
        p: &Problem,
        c: &Candidate,
        face: &Face,
        free: &[usize],
    ) -> Result<Vec<f64>> {
        let n = free.len();
        let mut columns = vec![None; c.primal.len()];
        for (i, &j) in free.iter().enumerate() {
            columns[j] = Some(i);
        }
        let mut h = vec![0.; n * n];
        let mut weights = c
            .multipliers
            .iter()
            .zip(&face.active)
            .map(|(&v, &use_row)| if use_row { v } else { 0. })
            .collect::<Vec<_>>();
        let mut insert = |pattern: &[[i32; 2]], values: &[f64], active: bool| {
            for (&[i, j], &y) in pattern.iter().zip(values) {
                if let (Some(a), Some(b)) = (columns[i as usize], columns[j as usize]) {
                    if active {
                        h[a * n + b] = y;
                        h[b * n + a] = y;
                    } else if a == b {
                        h[a * n + a] += y.min(0.);
                    } else {
                        h[a * n + a] -= y.abs();
                        h[b * n + b] -= y.abs();
                    }
                }
            }
        };
        let active = self.hessian(&c.primal, &weights, &face.pinned)?;
        insert(&self.problem.hessian, &active, true);
        weights.fill(0.);
        for (i, r) in p.rows.iter().filter(|r| r.sense != "n").enumerate() {
            if face.active[i] || r.affine.is_some() || c.multipliers[i] == 0. {
                continue;
            }
            self.time_left()?;
            weights[i] = c.multipliers[i];
            let one = self.hessian(&c.primal, &weights, &face.pinned)?;
            insert(&self.problem.hessian, &one, false);
            weights[i] = 0.;
        }
        for (i, row) in h.chunks_mut(n).enumerate() {
            for (j, v) in row.iter_mut().enumerate() {
                *v *= face.scale[free[i]] * face.scale[free[j]];
            }
        }
        if !finite(&h) {
            return Err(Diagnostic::gap(self.line, "non-finite scaled Hessian"));
        }
        Ok(h)
    }

    fn tangent(
        &self,
        at: &Primal,
        face: &Face,
        free: &[usize],
        eps: f64,
    ) -> Result<(usize, Vec<f64>)> {
        let n = free.len();
        let mut columns = vec![None; face.scale.len()];
        for (k, &j) in free.iter().enumerate() {
            columns[j] = Some(k);
        }
        let mut rows = vec![None; face.active.len()];
        let mut m = 0;
        for (i, &active) in face.active.iter().enumerate() {
            if active {
                rows[i] = Some(m);
                m += 1;
            }
        }
        if m == 0 {
            let mut identity = vec![0.; n * n];
            for i in 0..n {
                identity[i * n + i] = 1.;
            }
            return Ok((0, identity));
        }
        let mut a = vec![0.; m * n];
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            if let (Some(r), Some(k)) = (rows[i as usize], columns[j as usize]) {
                a[r * n + k] = v * face.scale[j as usize];
            }
        }
        for row in a.chunks_mut(n) {
            let norm = row.iter().map(|x| x.abs()).fold(1e-300, f64::max);
            for v in row {
                *v /= norm;
            }
        }
        let basis = dense::right_singular(a, m, n).map_err(|why| self.dense(why))?;
        let cutoff = eps.sqrt() * basis.values[0];
        let rank = basis.values.iter().filter(|&&s| s > cutoff).count();
        Ok((rank, basis.vectors[rank * n..].to_vec()))
    }

    pub(super) fn modes(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
    ) -> Result<Modes> {
        let x = &c.primal;
        let size = x.len().max(at.values.len());
        let mut free = (0..x.len())
            .filter(|&j| !face.pinned[j])
            .collect::<Vec<_>>();
        if size > DENSE || x.len() > super::SMALL && face.active.iter().all(|&active| active) {
            let h = self.hessian(x, &c.multipliers, &face.pinned)?;
            if let Some(modes) = reduce(&self.problem, &h, &at.jac, face, &mut free) {
                return Ok(modes);
            }
        }
        let n = free.len();
        let mut modes = Modes::default();
        if n == 0 {
            return Ok(modes);
        }
        let eps = f64::EPSILON * size as f64;
        let (rank, tangent) = self.tangent(at, face, &free, eps)?;
        if tangent.is_empty() {
            if rank < face.active.iter().filter(|&&v| v).count()
                && face.pinned.iter().any(|&v| v)
                && !self.problem.hessian.iter().any(|&[r, j]| {
                    free.binary_search(&(r as usize)).is_ok()
                        && free.binary_search(&(j as usize)).is_ok()
                })
            {
                for upper in [false, true] {
                    let mut y = x.clone();
                    for &j in &free {
                        let bound = if upper {
                            self.problem.upper[j]
                        } else {
                            self.problem.lower[j]
                        };
                        if bound.is_finite() && !self.problem.objective.is_some_and(|(k, _)| j == k)
                        {
                            y[j] = bound;
                        }
                    }
                    if &y != x && self.primal(p, &y).is_ok() {
                        modes.endpoint = Some(y);
                        break;
                    }
                }
            }
            return Ok(modes);
        }
        self.time_left()?;
        let h = self.lower_hessian(p, c, face, &free)?;
        let norm = h
            .chunks(n)
            .map(|row| row.iter().map(|v| v.abs()).sum::<f64>())
            .fold(0., f64::max);
        let floor = (2. * TOL).max(eps * norm);
        let dim = tangent.len() / n;
        let reduced = project(&h, n, &tangent);
        self.time_left()?;
        let eig = dense::symmetric(reduced, dim).map_err(|why| self.dense(why))?;
        let mut gradient = vec![0.; x.len()];
        if let Some((j, s)) = self.problem.objective {
            gradient[j] = s;
        }
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&at.jac) {
            gradient[j as usize] += c.multipliers[i as usize] * g;
        }
        let mut delta = vec![0.; x.len()];
        let mut directions = Vec::with_capacity(dim);
        for (&value, weights) in eig.values.iter().zip(eig.vectors.chunks(dim)) {
            let mut v = vec![0.; n];
            for (&w, row) in weights.iter().zip(tangent.chunks(n)) {
                add_to(&mut v, row, w);
            }
            let mut vector = vec![0.; x.len()];
            for (&j, &a) in free.iter().zip(&v) {
                vector[j] = a * face.scale[j];
            }
            if value > floor {
                add_to(&mut delta, &vector, dot(&vector, &gradient) / value);
            }
            directions.push(Mode { value, vector });
        }
        // A pessimistic Gershgorin bound is not sufficient to reject
        // a point. Require independent active rows and check the actual
        // curvature along a direction tangent to all tight faces.
        if directions[0].value < -floor
            && rank == face.active.iter().filter(|&&v| v).count()
            && face.near == face.active
            && !x.iter().enumerate().any(|(i, &a)| {
                !face.pinned[i]
                    && (a - self.problem.lower[i]).min(self.problem.upper[i] - a) <= 1e-7
            })
        {
            let h = self.hessian(x, &c.multipliers, &face.pinned)?;
            modes.negative = self.curvature(&h, &directions[0].vector) < -floor;
        }
        // Positive curvature at a single point can hide a nearby
        // inflection. Test four Newton lengths along the residual.
        let farther = if delta.iter().any(|v| *v != 0.) {
            let mut y = x.clone();
            add_to(&mut y, &delta, -4.);
            self.clip(&mut y);
            // At a bound the curvature can be infinite, as of x**1.8 at 0.
            // Go back towards the point, where it is known to be finite.
            let mut h = self.hessian(&y, &c.multipliers, &face.pinned);
            for _ in 0..4 {
                if h.is_ok() {
                    break;
                }
                for (y, x) in y.iter_mut().zip(x) {
                    *y = (*y + x) / 2.;
                }
                h = self.hessian(&y, &c.multipliers, &face.pinned);
            }
            Some(h?)
        } else {
            None
        };
        for mode in directions {
            if mode.value <= floor
                || dot(&mode.vector, &gradient).powi(2) / (2. * mode.value) > TOL
                || farther
                    .as_ref()
                    .is_some_and(|h| self.curvature(h, &mode.vector) <= 0.)
            {
                modes.flat.push(mode.vector);
            } else {
                modes.positive.push(mode);
            }
        }
        Ok(modes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn isolation_requires_a_positive_diagonal_and_no_cross_terms() {
        let model = opengams_native::nonlinear::Problem {
            jacobian: vec![[0, 0], [0, 1], [1, 2], [0, 3]],
            hessian: vec![[1, 1], [2, 2], [3, 3], [4, 4], [5, 4], [5, 5], [6, 6]],
            objective: Some((0, 1.)),
            ..Default::default()
        };
        let mut face = Face {
            scale: vec![1.; 7],
            pinned: vec![false; 7],
            active: vec![true, false],
            near: vec![],
            equal: vec![],
            fixed: vec![],
        };
        let h = [2., 2., 2., 2., 0., 2., -3.];
        let jac = [1., 0., 0., 1.];
        let mut free = (0..7).collect();
        assert!(reduce(&model, &h, &jac, &face, &mut free).is_none());
        assert_eq!(free, [0, 2, 3, 4, 5, 6]);
        face.active.resize(DENSE + 1, true);
        let sampled = reduce(&model, &h, &jac, &face, &mut free).unwrap();
        assert!(sampled.sampled);
        assert_eq!(sampled.flat.len(), 2);
        assert_eq!(sampled.flat[0], [0., 0., 0., 0., 0., 0., 1.]);
        assert_eq!(sampled.flat[1][0], 0.);
        // Isolation narrows the SVD only. The sparse probe at full
        // width must still sample an isolated coordinate.
        assert_eq!(sampled.flat[1][1], 1f64.cos());
        face.pinned.fill(true);
        assert!(
            reduce(&model, &h, &jac, &face, &mut free)
                .unwrap()
                .flat
                .is_empty()
        );
    }

    #[test]
    fn projection_keeps_cross_terms_and_negative_curvature() {
        let h = [2., 0., 1., 0., -3., 0., 1., 0., 1.];
        assert_eq!(project(&h, 3, &[1., 0., 1., 0., 1., 1.]), [5., 2., 2., -2.]);
    }
}
