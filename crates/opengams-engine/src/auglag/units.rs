//! Choose units for balances where the ordinary absolute feasibility
//! tolerance can be as large as the entire quantity being allocated.
use super::{
    Model, Problem, Row, TOL, maximum, objective::linear_term, stationarity::all_slopes, sum,
};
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
