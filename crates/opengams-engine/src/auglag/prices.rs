//! Refit row and bound multipliers independently after moving a candidate.
//! Use all analytic slopes here, including those too small for the line
//! search. Scale the columns only during the fit.
use super::stationarity::{Sparse, all_slopes, least_squares};
use super::units::nearby_slopes;
use super::{Clock, Model, TOL, maximum, sum};

#[derive(Default)]
struct Fit {
    rows: Vec<Sparse>,
    tops: Vec<f64>,
    unrestricted: Vec<bool>,
}

impl Fit {
    fn push(&mut self, mut row: Sparse, equality: bool) {
        let mut top = maximum(row.iter().map(|&(_, a)| a));
        if top == 0. {
            top = 1.;
        }
        for (_, a) in &mut row {
            *a /= top;
        }
        self.rows.push(row);
        self.tops.push(top);
        self.unrestricted.push(equality);
    }

    fn solve(&self, gradient: &[f64], clock: &Clock) -> Option<(Vec<f64>, Vec<f64>)> {
        let (mut residual, mut factors) = least_squares(gradient, &self.rows, clock)?;
        let valid = |factors: &[f64]| {
            factors
                .iter()
                .zip(&self.unrestricted)
                .all(|(&f, &eq)| f.is_finite() && (eq || f <= 0.))
        };
        if !valid(&factors) {
            // At a degenerate corner an unconstrained fit can have the
            // wrong sign even though another exact fit exists. Start with
            // just equalities. Price or release one inequality at a time.
            let mut active = self
                .unrestricted
                .iter()
                .enumerate()
                .filter_map(|(i, &eq)| eq.then_some(i))
                .collect::<Vec<_>>();
            factors.fill(0.);
            let mut fitted = false;
            for _ in 0..3 * self.rows.len() {
                if clock.expired() {
                    return None;
                }
                let rows = active
                    .iter()
                    .map(|&i| self.rows[i].clone())
                    .collect::<Vec<_>>();
                let (r, trial) = least_squares(gradient, &rows, clock)?;
                let blocked = active
                    .iter()
                    .zip(&trial)
                    .filter(|&(&i, &f)| !self.unrestricted[i] && f > 0.)
                    .map(|(&i, &f)| (factors[i] / (factors[i] - f), i))
                    .min_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
                if let Some((step, stop)) = blocked {
                    for (&i, &f) in active.iter().zip(&trial) {
                        factors[i] += step * (f - factors[i]);
                        if !self.unrestricted[i] {
                            factors[i] = factors[i].min(0.);
                        }
                    }
                    factors[stop] = 0.;
                    active.retain(|&i| i != stop);
                    continue;
                }
                for (&i, &f) in active.iter().zip(&trial) {
                    factors[i] = f;
                }
                let enter = self
                    .rows
                    .iter()
                    .enumerate()
                    .filter(|(i, _)| !active.contains(i))
                    .map(|(i, row)| (sum(row.iter().map(|&(j, a)| a * r[j])), i))
                    .min_by(|a, b| a.0.total_cmp(&b.0));
                if let Some((slope, i)) = enter
                    && slope < 0.
                    && slope * slope > 1e-20
                {
                    active.push(i);
                } else {
                    residual = r;
                    fitted = true;
                    break;
                }
            }
            if !fitted || !valid(&factors) {
                return None;
            }
        }
        for (f, top) in factors.iter_mut().zip(&self.tops) {
            *f /= top;
        }
        factors
            .iter()
            .all(|v| v.is_finite())
            .then_some((residual, factors))
    }
}

pub(super) struct Prices {
    pub duals: Vec<f64>,
    pub reduced: Vec<f64>,
}

impl Model<'_> {
    pub(super) fn fit_prices(&self, x: &[f64], clock: &Clock, strict: bool) -> Option<Prices> {
        let row = self.obj.row?;
        let coef = self.obj.coefficient;
        let free = &self.bounds.free;
        let mut scales = vec![0_f64; x.len()];
        let mut constrained = vec![false; x.len()];
        let mut active = Vec::new();
        let mut grads = Vec::with_capacity(self.p.rows.len());
        for (i, r) in self.p.rows.iter().enumerate() {
            let grad = all_slopes(r, x)?;
            if r.sense != "n" {
                let residual = r.accurate(x, &r.evaluate(x)?);
                let terms = maximum(grad.iter().map(|(&j, &a)| a * x[j]))
                    .max((r.rhs - super::units::solver_shift(r)?).abs());
                let sign = if r.sense == "g" { -1. } else { 1. };
                let error = if r.sense == "e" {
                    residual.abs()
                } else {
                    sign * residual
                };
                if !terms.is_finite() || !error.is_finite() || error > TOL * terms {
                    return None;
                }
                if i != row && residual.abs() <= TOL * terms {
                    for &j in grad.keys() {
                        constrained[j] = true;
                    }
                    active.push((i, sign));
                }
            }
            grads.push(grad);
        }
        let step = f64::EPSILON.powf(1. / 3.);
        let near = nearby_slopes(self.p, &self.p.rows[row], x, step);
        let obj = &grads[row];
        for (&j, &a) in obj.iter() {
            scales[j] = a.abs().max(near.get(&j).copied().unwrap_or(a).abs()) / coef.abs();
        }
        for &j in free {
            if constrained[j] {
                continue;
            }
            let col = &self.p.cols[j];
            if x[j] != 0. && !(if x[j] > 0. { col.up } else { col.lo }).is_finite() {
                // Check a possible horizontal asymptote at twice the
                // distance. A domain ending before then is harmless.
                let mut beyond = x.to_vec();
                beyond[j] += x[j].abs().max(1.).copysign(x[j]);
                if self.improves(&beyond, x, 1e-9) == Some(false) {
                    return None;
                }
            }
            if let Some(&v) = near.get(&j) {
                let change = (v - obj.get(&j).copied().unwrap_or(0.)).abs() / coef.abs();
                let size = if strict { x[j].abs().min(1.) } else { 1. };
                scales[j] = scales[j].max(change * size * TOL / (step * 1e-4));
            }
        }
        // Variables absent from the objective inherit the price scale of
        // their active balance.
        for &(i, _) in &active {
            let price = maximum(
                grads[i]
                    .iter()
                    .filter(|&(_, &v)| v != 0.)
                    .map(|(&j, &a)| scales[j] / a),
            );
            for (&j, &a) in grads[i].iter() {
                if obj.get(&j).copied().unwrap_or(0.) == 0. {
                    scales[j] = scales[j].max(price * a.abs());
                }
            }
        }
        let mut gradient = vec![0.; x.len()];
        for (&j, &a) in obj.iter() {
            gradient[j] = -self.sign * a / coef;
        }
        let norm = maximum(gradient.iter().copied()).max(1.);
        let mut weights = vec![0.; x.len()];
        for &j in free {
            weights[j] = if scales[j] == 0. {
                10. / norm
            } else {
                (1. / scales[j]).max(10. / norm)
            };
        }
        for (g, w) in gradient.iter_mut().zip(&weights) {
            *g *= w;
        }
        let mut fit = Fit::default();
        for &(i, sign) in &active {
            let terms = grads[i]
                .iter()
                .filter(|&(&j, _)| weights[j] != 0.)
                .map(|(&j, &a)| (j, sign * a * weights[j]))
                .collect();
            fit.push(terms, self.p.rows[i].sense == "e");
        }
        let mut bounds = Vec::new();
        for &j in free {
            let col = &self.p.cols[j];
            if x[j] <= col.lo {
                fit.push(vec![(j, -1.)], false);
                bounds.push(j);
            } else if x[j] >= col.up {
                fit.push(vec![(j, 1.)], false);
                bounds.push(j);
            }
        }
        let (residual, factors) = fit.solve(&gradient, clock)?;
        if !residual.iter().all(|r| r.abs() <= 1e-4) {
            return None;
        }
        if strict && !active.is_empty() && free.len() > 1 {
            let mut direction = free
                .iter()
                .map(|&j| (j, -weights[j] * residual[j]))
                .collect::<Sparse>();
            for (&j, &price) in bounds.iter().zip(&factors[active.len()..]) {
                if price != 0. {
                    direction.retain(|&(k, _)| j != k);
                }
            }
            let binding = active
                .iter()
                .zip(&factors)
                .filter_map(|(&(i, sign), &price)| {
                    (price != 0. || self.p.rows[i].sense == "e").then_some((i, sign))
                })
                .collect::<Vec<_>>();
            if !self.joint(x, &binding, direction, clock)? {
                return None;
            }
        }
        let mut duals = vec![0.; grads.len()];
        duals[row] = 1. / coef;
        for (&(i, sign), &f) in active.iter().zip(&factors) {
            duals[i] = self.sign * sign * f;
        }
        let reduced = (0..x.len())
            .map(|j| {
                sum(std::iter::once(f64::from(j == 0)).chain(
                    grads
                        .iter()
                        .zip(&duals)
                        .filter_map(|(g, d)| g.get(&j).map(|a| -d * a)),
                ))
            })
            .collect::<Vec<_>>();
        reduced
            .iter()
            .chain(&duals)
            .all(|v| v.is_finite())
            .then_some(Prices { duals, reduced })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn release_wrong_sign_price_at_a_corner() {
        let clock = Clock {
            started: crate::clock::Instant::now(),
            seconds: 10.,
        };
        let mut fit = Fit::default();
        fit.push(vec![(0, 1.)], false);
        fit.push(vec![(0, -2.)], false);
        let (r, f) = fit.solve(&[3.], &clock).unwrap();
        assert_eq!(r, [0.]);
        assert_eq!(f, [0., -1.5]);
    }
}
