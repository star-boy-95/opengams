//! Choose units for balances where the ordinary absolute feasibility
//! tolerance can be as large as the entire quantity being allocated.
use super::descent::centered;
use super::{
    Model, Problem, Row, TOL, maximum, objective::linear_term, stationarity::all_slopes, sum,
};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::residual::ulp;
use std::collections::BTreeMap;

pub(super) type Sizes = BTreeMap<usize, f64>;

pub(super) fn nearby_slopes(
    p: &Problem,
    r: &Row,
    x: &[f64],
    mut step: f64,
) -> BTreeMap<usize, f64> {
    while step > f64::EPSILON {
        for d in [step, -step] {
            let y = x
                .iter()
                .zip(&p.cols)
                .enumerate()
                .map(|(j, (&a, v))| {
                    let b = a + d * (1. + (0.618 * j as f64).fract()) * a.abs().max(1.);
                    b.max(v.lo).min(v.up)
                })
                .collect::<Vec<_>>();
            if y != x
                && let Some(g) = all_slopes(r, &y)
            {
                return g.into_owned();
            }
        }
        step *= 0.1;
    }
    BTreeMap::new()
}

impl Model<'_> {
    fn demand(&self, r: &Row) -> f64 {
        let terms = self
            .p
            .cols
            .iter()
            .enumerate()
            .filter(|(_, v)| v.lo == v.up)
            .filter_map(|(j, v)| {
                let a = match &r.affine {
                    Some(a) => *a.terms.get(&j)?,
                    None => linear_term(&r.folded, j)?,
                };
                Some(-a * v.lo)
            });
        sum(std::iter::once(r.rhs - r.level_shift).chain(terms)).abs()
    }

    pub(super) fn balance_units(&self, x: &[f64], duals: &[f64]) -> Option<Sizes> {
        let mut sizes = Sizes::new();
        let mut pending = self
            .constraints
            .iter()
            .map(|c| (c, self.demand(c.row)))
            .collect::<Vec<_>>();
        let small = TOL.sqrt();
        while !pending.is_empty() {
            let before = sizes.len();
            let mut linked = Vec::new();
            for (c, mut demand) in pending {
                let row = c.row;
                if demand >= small {
                    continue;
                }
                if demand == 0. {
                    if !sizes.is_empty() {
                        let grad = all_slopes(row, x)?;
                        if grad.contains_key(&0) {
                            continue;
                        }
                        demand =
                            maximum(grad.iter().filter_map(|(j, a)| sizes.get(j).map(|v| v * a)));
                    }
                    if demand == 0. {
                        linked.push((c, demand));
                        continue;
                    }
                }
                let at = row.evaluate(x)?;
                if at.gradient.contains_key(&0)
                    || !c.equality() && -c.sign * at.value > 1e-4 * demand && duals[c.index] == 0.
                {
                    continue;
                }
                let mut slopes = at.gradient;
                if row.affine.is_none()
                    && !slopes.keys().any(|&j| {
                        let v = &self.p.cols[j];
                        v.lo < v.up && !sizes.contains_key(&j)
                    })
                {
                    slopes = std::borrow::Cow::Owned(nearby_slopes(self.p, row, x, demand));
                }
                for (&j, &g) in slopes.iter() {
                    let size = demand / g.abs();
                    if g != 0. && size > 0. && x[j].abs() < small {
                        if !size.is_finite() {
                            return None;
                        }
                        let entry = sizes.entry(j).or_default();
                        *entry = entry.max(size);
                    }
                }
            }
            if sizes.len() == before {
                break;
            }
            pending = linked;
        }
        Some(sizes)
    }
}

/// A retry has its own search coordinates. Discard its prices and fit
/// fresh ones after restoring the original variables.
pub(super) struct Retry {
    pub p: Problem,
    units: Sizes,
    factor: f64,
    shift: f64,
}

fn scale_columns(ops: &[Step], units: &Sizes) -> Vec<Step> {
    let mut result = Vec::with_capacity(ops.len());
    for &op in ops {
        if let Step::Column(j) = op
            && let Some(&size) = units.get(&j)
        {
            result.extend([Step::Number(size), op, Step::Binary(Op::Mul)]);
        } else {
            result.push(op);
        }
    }
    result
}

pub(super) fn large_units(p: &Problem, x: &[f64]) -> Sizes {
    p.cols
        .iter()
        .enumerate()
        .skip(1)
        .filter_map(|(j, v)| {
            let size = x[j].abs().max(v.initial.abs());
            (size > 100. && size.is_finite()).then_some((j, size))
        })
        .collect()
}

fn objective_factor(p: &Problem, row: usize, coef: f64) -> f64 {
    let r = &p.rows[row];
    let x = p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
    let near = p
        .cols
        .iter()
        .zip(&x)
        .map(|(v, &a)| (a + 0.01 * a.abs().max(1.)).max(v.lo).min(v.up))
        .collect::<Vec<_>>();
    let mut size = 0_f64;
    for (i, point) in [&x, &near].into_iter().enumerate() {
        let grad = match all_slopes(r, point) {
            Some(g) => g,
            None if i == 1 && size > 0. && size < 1e-2 => {
                std::borrow::Cow::Owned(nearby_slopes(p, r, &x, 0.01))
            }
            None => continue,
        };
        for (&j, &a) in grad.iter() {
            let col = &p.cols[j];
            if j != 0 && col.lo < col.up {
                size = size.max((a / coef).abs() * point[j].abs().max(1.));
            }
        }
    }
    if size > 1e-100 && size < 1e-2 {
        1. / size
    } else {
        1.
    }
}

impl Retry {
    pub(super) fn new(
        model: &Model<'_>,
        start: &[f64],
        units: Sizes,
        scale_objective: bool,
    ) -> Option<Self> {
        let mut p = model.p.clone();
        let row = model.obj.row?;
        let coef = model.obj.coefficient;
        for (j, v) in p.cols.iter_mut().enumerate() {
            let unit = units.get(&j).copied().unwrap_or(1.);
            v.initial = start[j] / unit;
            v.lo /= unit;
            v.up /= unit;
            if !v.initial.is_finite() || !(unit > 0. && unit.is_finite()) {
                return None;
            }
        }
        if !units.is_empty() {
            for r in &mut p.rows {
                r.expression = scale_columns(&r.expression, &units);
                if let Some(a) = &mut r.affine {
                    for (j, g) in &mut a.terms {
                        if let Some(v) = units.get(j) {
                            *g *= v;
                        }
                    }
                } else {
                    r.folded = scale_columns(&r.folded, &units);
                }
            }
        }
        let factor = if scale_objective {
            objective_factor(&p, row, coef)
        } else {
            1.
        };
        let r = &mut p.rows[row];
        if factor != 1. {
            // The new coordinate is factor * z. Transform both the
            // original tree and the actual objective used in the search.
            p.cols[0].initial *= factor;
            let mut written = vec![Step::Number(factor)];
            for &step in &r.expression {
                written.push(step);
                if step == Step::Column(0) {
                    written.extend([Step::Number(factor), Step::Binary(Op::Div)]);
                }
            }
            written.push(Step::Binary(Op::Mul));
            r.expression = written;
            if let Some(a) = &mut r.affine {
                for (&j, g) in &mut a.terms {
                    if j != 0 {
                        *g *= factor;
                    }
                }
                r.rhs *= factor;
                a.constant = -r.rhs;
            } else {
                let mut folded = vec![Step::Number(factor)];
                folded.extend(r.folded.iter().map(|&s| {
                    if s == Step::Column(0) {
                        Step::Number(0.)
                    } else {
                        s
                    }
                }));
                folded.extend([
                    Step::Binary(Op::Mul),
                    Step::Number(coef),
                    Step::Column(0),
                    Step::Binary(Op::Mul),
                    Step::Binary(Op::Add),
                ]);
                r.folded = folded;
            }
        }
        let mut shift = 0.;
        let offset = r.level_shift - r.rhs;
        if r.affine.is_none() && ulp(offset) > TOL {
            shift = offset / coef;
            r.folded = centered(&r.folded)?;
            r.expression = centered(&r.expression)?;
            r.rhs = 0.;
            r.level_shift = 0.;
        }
        Some(Self {
            p,
            units,
            factor,
            shift,
        })
    }

    pub(super) fn restore(&self, mut x: Vec<f64>) -> Option<Vec<f64>> {
        x[0] = (x[0] - self.shift) / self.factor;
        for (&j, &unit) in &self.units {
            x[j] *= unit;
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }
}
