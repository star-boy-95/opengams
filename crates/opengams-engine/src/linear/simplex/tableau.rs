//! Dense two-phase pivots for the small built-in LP backend. Each row
//! stores its right hand side and shadow coefficients after its ordinary
//! columns. Applying the same pivot to both recovers the original duals.
use super::Form;
use crate::clock::Instant;

const PIVOT: f64 = 1e-11;

pub(super) struct Budget {
    pub used: i32,
    pub limit: i32,
    pub seconds: f64,
    pub started: Instant,
}

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Stop {
    Unbounded,
    Infeasible,
    Iterations,
    Time,
    Unstable,
}

pub(super) struct Tableau {
    pub rows: Vec<Vec<f64>>,
    pub basis: Vec<usize>,
    pub costs: Vec<f64>,
    pub width: usize,
}

fn eliminate(row: &mut [f64], source: &[f64], factor: f64) {
    if factor != 0. {
        for (v, &a) in row.iter_mut().zip(source) {
            *v -= factor * a;
        }
    }
}

impl Tableau {
    pub fn start(form: &Form) -> Option<Self> {
        let m = form.rows.len();
        let n = form.cost.len();
        let width = n + form.rows.iter().filter(|r| r.slack.is_none()).count();
        let size = width + 1 + m;
        // Limit the complete tableau, including the row-operation matrix.
        if (m + 1).checked_mul(size)? > 32_000_000 {
            return None;
        }
        let mut rows = Vec::with_capacity(m);
        let mut basis = Vec::with_capacity(m);
        let mut costs = vec![0.; size];
        costs[n..width].fill(1.);
        let mut artificial = n;
        for (i, r) in form.rows.iter().enumerate() {
            let mut row = vec![0.; size];
            for &(j, v) in &r.coefficients {
                row[j] = v;
            }
            row[width] = r.rhs;
            row[width + 1 + i] = 1.;
            let basic = if let Some(j) = r.slack {
                j
            } else {
                let j = artificial;
                artificial += 1;
                row[j] = 1.;
                eliminate(&mut costs, &row, 1.);
                j
            };
            basis.push(basic);
            rows.push(row);
        }
        Some(Self {
            rows,
            basis,
            costs,
            width,
        })
    }

    fn pivot(&mut self, leave: usize, enter: usize) -> Result<(), Stop> {
        let (before, tail) = self.rows.split_at_mut(leave);
        let (row, after) = tail.split_first_mut().ok_or(Stop::Unstable)?;
        let inverse = 1. / row[enter];
        if !inverse.is_finite() {
            return Err(Stop::Unstable);
        }
        for v in row.iter_mut() {
            *v *= inverse;
        }
        row[enter] = 1.;
        for other in before.iter_mut().chain(after).chain([&mut self.costs]) {
            let factor = other[enter];
            eliminate(other, row, factor);
            other[enter] = 0.;
        }
        self.basis[leave] = enter;
        Ok(())
    }

    fn leaving(&self, col: usize) -> Option<(usize, f64)> {
        for threshold in [PIVOT, 1e-14] {
            let mut least = f64::INFINITY;
            let mut leave = None;
            for (i, row) in self.rows.iter().enumerate() {
                let a = row[col];
                if a <= threshold {
                    continue;
                }
                if threshold < PIVOT
                    && a <= threshold * row[..self.width].iter().map(|v| v.abs()).fold(1., f64::max)
                {
                    continue;
                }
                let rhs = row[self.width];
                let ratio = if rhs < 0. && rhs > -PIVOT {
                    0.
                } else {
                    rhs / a
                };
                let tie = 1e-12 * ratio.min(least).max(1e-15);
                if ratio < least - tie {
                    least = ratio;
                    leave = Some(i);
                } else if (ratio - least).abs() <= tie
                    && leave.is_none_or(|k| self.basis[i] < self.basis[k])
                {
                    leave = Some(i);
                }
            }
            if let Some(i) = leave {
                return Some((i, least));
            }
        }
        None
    }

    pub fn minimize(&mut self, budget: &mut Budget, tol: f64) -> Result<(), Stop> {
        let mut stalled = 0;
        let start = budget.used;
        if budget.started.elapsed().as_secs_f64() >= budget.seconds {
            return Err(Stop::Time);
        }
        while budget.used < budget.limit {
            if (budget.used - start) % 64 == 0
                && budget.started.elapsed().as_secs_f64() >= budget.seconds
            {
                return Err(Stop::Time);
            }
            let mut best = -tol;
            let mut enter = None;
            for (j, &v) in self.costs[..self.width].iter().enumerate() {
                if !v.is_finite() {
                    return Err(Stop::Unstable);
                }
                if v < best {
                    best = v;
                    enter = Some(j);
                    // Use Bland's rule after eight degenerate pivots.
                    if stalled >= 8 {
                        break;
                    }
                }
            }
            let Some(j) = enter else {
                return Ok(());
            };
            let (i, step) = self.leaving(j).ok_or(Stop::Unbounded)?;
            stalled = if step <= 1e-14 { stalled + 1 } else { 0 };
            self.pivot(i, j)?;
            budget.used += 1;
        }
        Err(Stop::Iterations)
    }

    pub fn phase_one(&mut self, form: &Form, budget: &mut Budget) -> Result<(), Stop> {
        let n = form.cost.len();
        if self.width != n {
            self.minimize(budget, 1e-9)?;
            let norm = form.rows.iter().map(|r| r.rhs.abs()).fold(0., f64::max);
            if -self.costs[self.width] > 1e-7f64.max(norm * 1e-13) {
                return Err(Stop::Infeasible);
            }
            // Pivot zero-valued artificial columns out. A row without
            // an ordinary pivot left is a redundant equality.
            for i in 0..self.rows.len() {
                if self.basis[i] < n {
                    continue;
                }
                let mut max = PIVOT;
                let mut col = None;
                for (j, &a) in self.rows[i][..n].iter().enumerate() {
                    if a.abs() > max {
                        max = a.abs();
                        col = Some(j);
                    }
                }
                if let Some(j) = col {
                    self.pivot(i, j)?;
                }
            }
        }
        if budget.started.elapsed().as_secs_f64() >= budget.seconds {
            return Err(Stop::Time);
        }
        let mut costs = vec![0.; n + 1 + form.rows.len()];
        let norm = form.norm();
        if norm > 0. {
            let scale = 1. / norm;
            for (c, &a) in costs.iter_mut().zip(&form.cost) {
                *c = a * scale;
            }
        }
        let target = costs[..n].to_vec();
        let old_width = self.width;
        let mut basis = self.basis.iter();
        self.rows.retain_mut(|row| {
            let Some(&j) = basis.next() else {
                return false;
            };
            if j >= n {
                return false;
            }
            row.drain(n..old_width);
            eliminate(&mut costs, row, target[j]);
            true
        });
        self.basis.retain(|&j| j < n);
        self.costs = costs;
        self.width = n;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ratio_ties_and_small_pivots() {
        let mut t = Tableau {
            rows: vec![vec![2., 4.], vec![1., 2.]],
            basis: vec![2, 1],
            costs: vec![-1., 0.],
            width: 1,
        };
        assert_eq!(t.leaving(0), Some((1, 2.)));
        t.rows[0][0] = 1e-12;
        t.rows[1][0] = -1.;
        assert_eq!(t.leaving(0), Some((0, 4e12)));
        t.rows[0][0] = 1e-15;
        assert_eq!(t.leaving(0), None);
    }
}
