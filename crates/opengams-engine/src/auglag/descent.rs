//! Independent small-model improvement test. Compare the defining
//! expression before adding its offset. Follow only downhill directions
//! and require an admissible witness before rejecting an incumbent.
use super::{
    Clock, Model, Problem, Row, maximum, stationarity::all_slopes, sum, uncertainty, verify,
};
use crate::algebra::{Step, activity};
use crate::arithmetic::Op;
use crate::generate::residual::ulp;
use std::collections::BTreeMap;

pub(super) fn centered(ops: &[Step]) -> Option<Vec<Step>> {
    let mut path = vec![true];
    let mut result = ops.to_vec();
    for op in result.iter_mut().rev() {
        let additive = path.pop()?;
        match *op {
            Step::Number(_) if additive => *op = Step::Number(0.),
            Step::Number(_) | Step::Column(_) | Step::Absent(_) => {}
            Step::Neg => path.push(additive),
            Step::Binary(Op::Add | Op::Sub) => path.extend([additive; 2]),
            Step::Binary(_) | Step::Extremum(_) => path.extend([false; 2]),
            Step::Function(_) => path.push(false),
            Step::SmoothMin(_) => path.extend([false; 3]),
        }
    }
    path.is_empty().then_some(result)
}

fn written(r: &Row, x: &[f64]) -> Option<f64> {
    let [lo, hi] = uncertainty::interval(r, x)?;
    let v = uncertainty::middle([lo, hi])?;
    if lo <= 0. && hi >= 0. && v.abs() <= 8. * f64::EPSILON && r.residual(x).ok()? == 0. {
        Some(0.)
    } else {
        Some(v)
    }
}

fn violation(r: &Row, value: f64) -> f64 {
    match r.sense {
        "l" => value.max(0.),
        "g" => (-value).max(0.),
        "e" => value.abs(),
        _ => 0.,
    }
}

fn rounding(p: &Problem, x: &[f64], i: usize, objective: usize, residual: f64) -> Option<bool> {
    let row = &p.rows[i];
    let columns = if objective == i {
        vec![0]
    } else {
        all_slopes(row, x)?.keys().copied().collect()
    };
    for j in columns {
        let col = &p.cols[j];
        for value in [x[j].next_down().max(col.lo), x[j].next_up().min(col.up)] {
            if value == x[j] {
                continue;
            }
            let mut y = x.to_vec();
            y[j] = value;
            let other = written(row, &y)?;
            if (other > 0.) == (residual > 0.) || other.abs() < residual.abs() {
                continue;
            }
            if objective == i {
                return Some(true);
            }
            let mut same = true;
            for (k, r) in p.rows.iter().enumerate() {
                if k == i || k == objective || r.sense == "n" {
                    continue;
                }
                let a = written(r, x)?;
                let b = written(r, &y)?;
                if a != b
                    && (violation(r, a) != 0. || violation(r, b) != 0.)
                    && a / residual != b / other
                {
                    same = false;
                    break;
                }
            }
            if same {
                return Some(true);
            }
        }
    }
    Some(false)
}

impl Model<'_> {
    pub(super) fn admissible(&self, x: &[f64], y: &mut [f64]) -> Option<bool> {
        let i = self.obj.row?;
        y[0] -=
            uncertainty::middle(uncertainty::interval(&self.p.rows[i], y)?)? / self.obj.coefficient;
        for ((col, &a), &b) in self.p.cols.iter().zip(x).zip(y.iter()) {
            if !b.is_finite() || b < col.lo.min(a) || b > col.up.max(a) {
                return Some(false);
            }
        }
        for (k, r) in self.p.rows.iter().enumerate() {
            if r.sense == "n" {
                continue;
            }
            let new = written(r, y)?;
            if violation(r, new) > 0.
                && violation(r, new) > violation(r, written(r, x)?)
                && !rounding(self.p, y, k, i, new)?
            {
                return Some(false);
            }
        }
        Some(true)
    }

    pub(super) fn balance_error(&self, x: &[f64], duals: &[f64]) -> Option<f64> {
        let mut cost = 0.;
        let mut scale = 0.;
        for (r, &d) in self.p.rows.iter().zip(duals) {
            if d == 0. || r.sense == "n" {
                continue;
            }
            let slopes = all_slopes(r, x)?;
            if slopes.contains_key(&0) {
                scale += sum(slopes
                    .iter()
                    .filter(|&(&j, _)| j != 0)
                    .map(|(&j, &g)| (d * g * x[j]).abs()));
            } else {
                let at = r.evaluate(x)?;
                cost += d.abs() * violation(r, r.accurate(x, &at));
            }
        }
        (cost.is_finite() && scale.is_finite()).then_some(if cost > 1e-9f64.max(1e-4 * scale) {
            cost
        } else {
            0.
        })
    }
}

struct Landscape<'a> {
    model: &'a Model<'a>,
    clock: &'a Clock,
    objective: &'a Row,
    steps: Vec<Step>,
    free: Vec<usize>,
    pivot: Option<(usize, &'a Row)>,
    equal: bool,
}

type Gradient = BTreeMap<usize, f64>;

impl<'a> Landscape<'a> {
    fn new(model: &'a Model<'a>, clock: &'a Clock) -> Option<Self> {
        let objective = &model.p.rows[model.obj.row?];
        let steps = if objective.affine.is_some() {
            vec![]
        } else {
            centered(&model.obj.rest)?
        };
        let equal = model
            .constraints
            .iter()
            .find(|c| c.equality())
            .map(|c| c.row);
        let mut free = model.bounds.free.clone();
        let pivot = equal.and_then(|r| {
            let a = r.affine.as_ref()?;
            let j = free
                .iter()
                .rev()
                .copied()
                .filter(|j| a.terms.contains_key(j))
                .max_by(|j, k| a.terms[j].abs().total_cmp(&a.terms[k].abs()))?;
            free.retain(|&k| k != j);
            Some((j, r))
        });
        Some(Self {
            model,
            clock,
            objective,
            steps,
            free,
            pivot,
            equal: equal.is_some(),
        })
    }
    fn eval(&self, x: &[f64]) -> Option<(f64, Gradient)> {
        if let Some(a) = &self.objective.affine {
            let value = sum(a.ordered().filter(|&(j, _)| j != 0).map(|(j, c)| c * x[j]));
            value.is_finite().then(|| (value, a.terms.clone()))
        } else {
            activity::gradient(&self.steps, x, self.objective.line).ok()
        }
    }
    fn inside(&self, j: usize, value: f64) -> bool {
        let c = &self.model.p.cols[j];
        value.is_finite() && c.lo <= value && value <= c.up
    }
}

struct At<'a> {
    land: &'a Landscape<'a>,
    x: &'a [f64],
    base: f64,
    gradient: Gradient,
}

impl At<'_> {
    fn gain(
        &self,
        mut delta: Vec<(usize, f64)>,
        follow: bool,
        witness: &mut Option<Vec<f64>>,
    ) -> Option<f64> {
        let land = self.land;
        let model = land.model;
        let sign = model.sign;
        let coef = model.obj.coefficient;
        if land.clock.expired() {
            return None;
        }
        let mut y = self.x.to_vec();
        for &(j, d) in &delta {
            y[j] += d;
            if !land.inside(j, y[j]) {
                return None;
            }
        }
        if let Some((j, row)) = land.pivot {
            let a = row.affine.as_ref()?;
            let rest = sum(std::iter::once(row.rhs)
                .chain(a.ordered().filter(|&(k, _)| k != j).map(|(k, c)| -c * y[k])));
            y[j] = rest / a.terms[&j];
            if !land.inside(j, y[j]) {
                return None;
            }
            delta.push((j, y[j] - self.x[j]));
        }
        let (value, slope) = land.eval(&y)?;
        let gain = sign * (value - self.base) / coef;
        if follow && !land.equal {
            // A secant step in the steepest remaining coordinate lets a
            // promising direction follow a curved valley.
            let transverse = land
                .free
                .iter()
                .rev()
                .copied()
                .filter(|&j| !delta.iter().any(|&(k, _)| j == k) && slope.contains_key(&j))
                .max_by(|j, k| slope[j].abs().total_cmp(&slope[k].abs()));
            if let Some(j) = transverse {
                let radius = maximum(delta.iter().map(|&(_, d)| d));
                let mut neighbor = y.clone();
                neighbor[j] += radius.copysign(sign * slope[&j] / coef);
                if land.inside(j, neighbor[j]) {
                    let (_, g) = land.eval(&neighbor)?;
                    let change = slope[&j] - g.get(&j).copied().unwrap_or(0.);
                    let fraction = slope[&j] / change;
                    if fraction > 0. && fraction <= 1. {
                        let mut bent = delta.clone();
                        bent.push((j, (neighbor[j] - y[j]) * slope[&j] / change));
                        if let Some(better) = self.gain(bent, false, witness)
                            && better > gain
                        {
                            return Some(better);
                        }
                    }
                }
            }
        }
        let rate = |g: &Gradient| {
            sign * sum(delta
                .iter()
                .map(|(j, d)| g.get(j).copied().unwrap_or(0.) * d))
                / coef
        };
        let downhill = rate(&slope);
        if downhill <= 0. {
            return None;
        }
        if gain <= 0. {
            let rounding = 64. * ulp((value - self.base).abs().max(1.)) / coef.abs();
            let start = rate(&self.gradient);
            if gain < -rounding || start < 0. || start >= downhill {
                return None;
            }
        }
        y[0] = self.x[0] - sign * gain;
        for c in &model.constraints {
            if land.pivot.is_some() && c.equality() && c.row.affine.is_some() {
                continue;
            }
            if violation(c.row, c.row.evaluate(&y)?.value) != 0. {
                return None;
            }
        }
        if gain > 1e-9 * (self.base / coef).abs().max(1.) {
            y[0] -= land.objective.evaluate(&y)?.value / coef;
            if !verify::supports(model.p, &y) {
                return None;
            }
            *witness = Some(y);
        }
        Some(gain)
    }

    fn follow(&self, direction: &[(usize, f64)]) -> Option<Vec<f64>> {
        let scale = |t: f64| direction.iter().map(|&(j, d)| (j, t * d)).collect();
        let mut witness = None;
        let mut gain = 0.;
        for t in [0.01, 0.1, 1.] {
            gain = self.gain(scale(t), false, &mut witness)?;
        }
        let (mut length, mut end) = (1., 1. / f64::EPSILON);
        while end - length > 1e-4 * length {
            if self.land.clock.expired() {
                return None;
            }
            let step = (2f64 * length).min((length + end) / 2.);
            if let Some(larger) = self.gain(scale(step), true, &mut witness)
                && larger >= gain
            {
                gain = larger;
                length = step;
            } else {
                end = step;
            }
        }
        let mut trial = witness?;
        self.land
            .model
            .admissible(self.x, &mut trial)?
            .then_some(trial)
    }

    fn search(&self, check_start: bool) -> Option<Vec<f64>> {
        let land = self.land;
        let model = land.model;
        for &j in &land.free {
            let v = &model.p.cols[j];
            let step = if self.x[j] != 0. && self.gradient.contains_key(&j) {
                f64::EPSILON.max(1e-4 * self.x[j].abs())
            } else {
                1e-4
            };
            let step = step.min((v.up - v.lo) / 2.);
            for mut d in [step, -step] {
                for c in model.constraints.iter().filter(|c| !c.equality()) {
                    if let Some(a) = &c.row.affine
                        && let Some(coef) = a.terms.get(&j)
                    {
                        let change = coef * d;
                        let limit = -a.value(self.x)? / change;
                        if limit > 0. && limit < 1. {
                            d *= limit / 2.;
                        }
                    }
                }
                if let Some(point) = self.follow(&[(j, d)]) {
                    return Some(point);
                }
            }
        }
        if !(2..=3).contains(&land.free.len()) {
            return None;
        }
        if self.gradient.is_empty() {
            for (i, &j) in land.free.iter().enumerate() {
                for &k in &land.free[..i] {
                    for angle in 1..144 {
                        if land.clock.expired() {
                            return None;
                        }
                        let theta = (2.5 * angle as f64).to_radians();
                        if let Some(point) =
                            self.follow(&[(j, 1e-4 * theta.cos()), (k, 1e-4 * theta.sin())])
                        {
                            return Some(point);
                        }
                    }
                }
            }
        } else if check_start {
            // A solver may stop just before the saddle where it started.
            let start: Vec<_> = model.p.cols.iter().map(|v| v.initial).collect();
            if land.free.iter().any(|&j| self.x[j] != start[j]) {
                for t in [0.001, 0.01, 0.1, 0.5, 0.99] {
                    let delta = land
                        .free
                        .iter()
                        .map(|&j| (j, t * (start[j] - self.x[j])))
                        .collect();
                    self.gain(delta, false, &mut None)?;
                }
                let (base, gradient) = land.eval(&start)?;
                if gradient.is_empty()
                    && model.sign * (base - self.base) / model.obj.coefficient >= 0.
                {
                    let mut y = At {
                        land,
                        x: &start,
                        base,
                        gradient,
                    }
                    .search(false)?;
                    if model.admissible(self.x, &mut y)? {
                        return Some(y);
                    }
                }
            }
        }
        None
    }
}

impl Model<'_> {
    pub(super) fn centered_value(&self, x: &[f64]) -> Option<f64> {
        let Some(i) = self.obj.row else {
            return Some(x[0]);
        };
        let row = &self.p.rows[i];
        let value = if let Some(a) = &row.affine {
            sum(a.ordered().filter(|&(j, _)| j != 0).map(|(j, c)| c * x[j]))
        } else {
            activity::gradient(&centered(&self.obj.rest)?, x, row.line)
                .ok()?
                .0
        };
        let f = -value / self.obj.coefficient;
        f.is_finite().then_some(f)
    }

    pub(super) fn improves(&self, x: &[f64], y: &[f64], tol: f64) -> Option<bool> {
        let base = self.centered_value(x)?;
        Some(self.sign * (base - self.centered_value(y)?) > tol * base.abs().max(1.))
    }

    pub(super) fn nearby(&self, x: &[f64], clock: &Clock) -> Option<Vec<f64>> {
        let land = Landscape::new(self, clock)?;
        let (base, gradient) = land.eval(x)?;
        At {
            land: &land,
            x,
            base,
            gradient,
        }
        .search(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
    #[test]
    fn remove_additive_offsets_only() {
        let terms = [
            Number(1e14),
            Column(1),
            Number(2.),
            Binary(Op::Add),
            Function("log"),
            Binary(Op::Add),
        ];
        let reduced = centered(&terms).unwrap();
        assert_eq!(reduced[0], Number(0.));
        assert_eq!(reduced[1..], terms[1..]);
    }
}
