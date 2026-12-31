//! Check the Lagrangian in the model's units. Neither a large constant
//! objective nor a steep gradient in a disconnected block can relax the
//! stationarity test on other variables.
use super::{Clock, Model, Row, TOL, Value, maximum, sum};
use crate::algebra::activity;
use crate::generate::residual::{Evaluation, ulp};
use std::borrow::Cow;
use std::collections::BTreeMap;

pub(super) fn all_slopes<'a>(row: &'a Row, x: &[f64]) -> Option<Cow<'a, BTreeMap<usize, f64>>> {
    if let Some(a) = &row.affine {
        Some(Cow::Borrowed(&a.terms))
    } else {
        Some(Cow::Owned(
            activity::gradient(&row.folded, x, row.line).ok()?.1,
        ))
    }
}

pub(crate) type Sparse = Vec<(usize, f64)>;

/// Minimize ||r - A' y|| by conjugate gradients without forming A A'.
/// The returned residual is used only after checking multiplier limits.
pub(crate) fn least_squares(
    input: &[f64],
    rows: &[Sparse],
    clock: &Clock,
) -> Option<(Vec<f64>, Vec<f64>)> {
    let mut r = input.to_vec();
    let mut factors = vec![0.; rows.len()];
    let slopes = |r: &[f64]| {
        rows.iter()
            .map(|row| sum(row.iter().map(|&(j, a)| a * r[j])))
            .collect::<Vec<_>>()
    };
    let mut d = slopes(&r);
    let mut square = sum(d.iter().map(|v| v * v));
    let mut change = vec![0.; r.len()];
    for _ in 0..2 * rows.len() {
        if square <= 1e-20 {
            break;
        }
        if clock.expired() {
            return None;
        }
        change.fill(0.);
        for (row, &factor) in rows.iter().zip(&d) {
            for &(j, a) in row {
                change[j] += factor * a;
            }
        }
        let norm = sum(change.iter().map(|v| v * v));
        if norm == 0. || !norm.is_finite() {
            break;
        }
        let step = square / norm;
        for (x, a) in r.iter_mut().zip(&change) {
            *x -= step * a;
        }
        for (y, a) in factors.iter_mut().zip(&d) {
            *y += step * a;
        }
        let s = slopes(&r);
        let last = square;
        square = sum(s.iter().map(|v| v * v));
        for (dir, a) in d.iter_mut().zip(s) {
            *dir = a + square / last * *dir;
        }
    }
    r.iter()
        .chain(&factors)
        .all(|v| v.is_finite())
        .then_some((r, factors))
}

fn root(parent: &mut [usize], mut j: usize) -> usize {
    while parent[j] != j {
        parent[j] = parent[parent[j]];
        j = parent[j];
    }
    j
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Movement {
    Still,
    Descent,
    Unbounded,
}

impl Model<'_> {
    pub(super) fn stationary(
        &self,
        x: &[f64],
        rows: &[Evaluation<'_>],
        duals: &[f64],
        reduced: &[f64],
        diagnostics: &mut Option<crate::results::LocalCheck>,
        clock: &Clock,
    ) -> Option<bool> {
        let obj = self.objective(x)?;
        let gradient_scale = maximum(obj.g.iter().copied()).max(1.);
        let violates = |j: usize, mut slope: f64| {
            let v = &self.p.cols[j];
            let tol = 1e-5f64.min(0.25 * (v.up - v.lo));
            if x[j] <= v.lo + tol {
                slope = slope.min(0.);
            }
            if x[j] >= v.up - tol {
                slope = slope.max(0.);
            }
            slope
        };
        let norm = maximum(
            reduced
                .iter()
                .enumerate()
                .map(|(j, &rc)| violates(j, self.sign * rc)),
        );
        let v = self.violations(x)?;
        *diagnostics = Some(crate::results::LocalCheck {
            violation: v.raw,
            kkt: norm,
            complementarity: v.complementarity,
        });
        if norm > 1e-5 * gradient_scale || v.complementarity > 1e-4 * gradient_scale {
            return Some(false);
        }
        // Keep slopes smaller than the search's 1e-18 threshold. Estimate
        // their local scale at the first valid neighboring point.
        let size: Vec<_> = x.iter().map(|v| v.abs().max(1.)).collect();
        let mut largest = vec![0_f64; x.len()];
        largest[0] = 1.;
        let mut balance = largest.clone();
        let mut parent = (0..x.len()).collect::<Vec<_>>();
        let mut y = x.to_vec();
        let free = |j: usize| self.p.cols[j].lo < self.p.cols[j].up;
        for (i, row) in self.p.rows.iter().enumerate() {
            if clock.expired() {
                return None;
            }
            for step in [0., 0.1, -0.1, 0.01, -0.01, 1e-3, -1e-3] {
                for (j, v) in self.p.cols.iter().enumerate() {
                    y[j] = (x[j] + step * size[j]).max(v.lo).min(v.up);
                }
                let Some(slopes) = all_slopes(row, &y) else {
                    continue;
                };
                for (&j, &g) in slopes.iter() {
                    let term = duals[i] * g;
                    largest[j] = largest[j].max(term.abs() * size[j]);
                    if step == 0. {
                        balance[j] -= term;
                    }
                }
                if step != 0. || row.affine.is_some() {
                    break;
                }
            }
            if row.sense != "e" && duals[i] == 0. || free(0) && rows[i].gradient.contains_key(&0) {
                continue;
            }
            let mut columns = rows[i].gradient.keys().copied().filter(|&j| free(j));
            if let Some(first) = columns.next() {
                let r = root(&mut parent, first);
                for j in columns {
                    let other = root(&mut parent, j);
                    parent[other] = r;
                }
            }
        }
        for j in 0..x.len() {
            let r = root(&mut parent, j);
            largest[r] = largest[r].max(largest[j]);
        }
        for j in 0..x.len() {
            largest[j] = largest[root(&mut parent, j)];
            if !largest[j].is_finite() || !balance[j].is_finite() {
                return None;
            }
            balance[j] = if free(j) && largest[j] > 0. {
                violates(j, self.sign * balance[j]) * size[j] / largest[j]
            } else {
                0.
            };
        }
        let mut scaled = Vec::new();
        let mut limits = Vec::new();
        for (i, eq) in self.p.rows.iter().enumerate() {
            if Some(i) == self.obj.row || eq.sense != "e" && duals[i] == 0. {
                continue;
            }
            let mut terms: Sparse = rows[i]
                .gradient
                .iter()
                .filter(|&(&j, _)| free(j) && largest[j] > 0.)
                .map(|(&j, &g)| (j, g * size[j] / largest[j]))
                .collect();
            let top = maximum(terms.iter().map(|&(_, v)| v));
            if top == 0. {
                continue;
            }
            for (_, v) in &mut terms {
                *v /= top;
            }
            limits.push(if eq.sense == "e" {
                f64::INFINITY
            } else {
                duals[i].abs() * top
            });
            scaled.push(terms);
        }
        let (residual, factors) = least_squares(&balance, &scaled, clock)?;
        if factors
            .iter()
            .zip(&limits)
            .all(|(f, limit)| f.abs() <= *limit)
        {
            balance = residual;
        }
        if !balance.iter().all(|v| v.abs() <= 1e-4) {
            return Some(false);
        }
        for c in self.constraints.iter().filter(|c| !c.equality()) {
            let at = &rows[c.index];
            let top = maximum(
                at.gradient
                    .keys()
                    .filter(|&&j| free(j))
                    .map(|&j| largest[j]),
            );
            if (duals[c.index] * at.value).abs() > 1e-4 * top {
                return Some(false);
            }
        }
        Some(true)
    }

    /// The search samples a prefix of coordinate directions, plus three
    /// diagonals. Positive curvature in a different coordinate can hide
    /// a saddle in all three diagonals. For a box with a free objective
    /// definition, each omitted axis is itself a feasible direction.
    /// A pair of downhill steps is evidence against a minimum, never a
    /// certificate of one. Include these evaluations in the solve budget.
    pub(super) fn axis_descent(&self, x: &[f64], clock: &Clock) -> bool {
        if self.bounds.free.len() <= super::escape::SEARCH_AXES
            || !self.constraints.is_empty()
            || self.obj.row.is_none_or(|i| self.p.rows[i].affine.is_some())
        {
            return false;
        }
        let Some(base) = self.objective(x) else {
            return false;
        };
        let mut y = x.to_vec();
        let noise = 32. * ulp(base.f.abs().max(1.));
        for &j in self.bounds.free.iter().skip(super::escape::SEARCH_AXES) {
            let v = &self.p.cols[j];
            for sign in [-1., 1.] {
                if clock.expired() {
                    return false;
                }
                let room = if sign < 0. { x[j] - v.lo } else { v.up - x[j] };
                let step = sign * (1e-4 * x[j].abs().max(1.)).min(room / 2.);
                if step == 0. || !step.is_finite() {
                    continue;
                }
                let mut previous = base.f;
                let down = [step, 2. * step].into_iter().all(|d| {
                    y[j] = x[j] + d;
                    let Some(at) = self.objective(&y) else {
                        return false;
                    };
                    let falling = at.f < previous - noise && d * at.g[j] < -noise;
                    previous = at.f;
                    falling
                });
                if down
                    && self.obj.recover(self.p, &mut y).is_some()
                    && super::verify::supports(self.p, &y)
                {
                    return true;
                }
                y[0] = x[0];
                y[j] = x[j];
            }
        }
        false
    }

    pub(super) fn movement(&self, x: &[f64], reduced: &[f64], clock: &Clock) -> Option<Movement> {
        let obj = self.objective(x)?;
        let mut probes = 0;
        let mut rays = 0;
        let mut descent = false;
        for (j, &rc) in reduced.iter().enumerate() {
            let col = &self.p.cols[j];
            if col.lo == col.up || rc == 0. {
                continue;
            }
            if clock.expired() {
                return None;
            }
            let direction = -(self.sign * rc).signum();
            let room = if direction > 0. {
                col.up - x[j]
            } else {
                x[j] - col.lo
            };
            if probes < 32 && room > 1e-3 && (x[j].abs() > 10. || rc.abs() < 1e-3) {
                probes += 1;
                descent |= self.large_descent(x, &obj, j, direction, room, clock) == Some(true);
            }
            if rays < 16 && !room.is_finite() && (descent || x[j].abs() > 1e4) {
                rays += 1;
                let mut d = vec![0.; x.len()];
                d[j] = direction;
                if self.ray(x, &d, clock) == Some(true) {
                    return Some(Movement::Unbounded);
                }
            }
        }
        Some(if descent {
            Movement::Descent
        } else {
            Movement::Still
        })
    }

    /// Check a small and a large multiplicative step. Backtrack against
    /// active constraints and use slopes as well as objective differences
    /// when a large additive offset hides the descent.
    fn large_descent(
        &self,
        x: &[f64],
        obj: &Value,
        j: usize,
        direction: f64,
        room: f64,
        clock: &Clock,
    ) -> Option<bool> {
        let base = self.violations(x)?;
        let holds = |y: &[f64]| {
            let v = self.violations(y)?;
            Some(v.raw <= base.raw + 1e-9 && v.scaled <= base.scaled + 1e-9)
        };
        let unit = x[j].abs().max(1.);
        let g = obj.g[j];
        let floor = (1e-12 * unit).max(if g != 0. {
            TOL / g.abs().max(1e-18)
        } else {
            0.
        });
        let mut step = 0.5 * room.min(unit);
        let mut blocked = None;
        let mut y = x.to_vec();
        let f = self.sign * x[0];
        let spacing = ulp(f.abs().max(1.));
        for _ in 0..48 {
            if step < floor || clock.expired() {
                break;
            }
            y[j] = x[j] + direction * step;
            if !holds(&y)? {
                blocked = Some(step);
                step *= 0.5;
                continue;
            }
            if let Some(mut high) = blocked {
                for _ in 0..12 {
                    if clock.expired() {
                        return None;
                    }
                    let mid = 0.5 * (step + high);
                    y[j] = x[j] + direction * mid;
                    if holds(&y)? {
                        step = mid;
                    } else {
                        high = mid;
                    }
                }
            }
            y[j] = x[j] + direction * 0.1 * step;
            if !holds(&y)? {
                blocked = Some(step);
                step *= 0.5;
                continue;
            }
            let small = self.objective(&y)?;
            y[j] = x[j] + direction * step;
            let large = self.objective(&y)?;
            let improving = small.f < f - 1e-9f64.max(16. * spacing)
                && large.f < small.f.min(f - TOL.max(64. * spacing));
            let falling = g * direction < 0.
                && small.g[j] * direction < 0.
                && large.g[j] * direction < 0.
                && (0.5 * (g + large.g[j]) * step).abs() > 1e-5;
            return Some(improving || falling);
        }
        Some(false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn least_squares_leaves_only_the_tangent() {
        let clock = Clock {
            started: crate::clock::Instant::now(),
            seconds: 10.,
        };
        let (r, f) = least_squares(
            &[3., 1., -4.],
            &[vec![(0, 1.), (1, 1.)], vec![(2, 1.)]],
            &clock,
        )
        .unwrap();
        assert_eq!(f, [2., -4.]);
        assert_eq!(r, [1., -1., 0.]);
    }
}
