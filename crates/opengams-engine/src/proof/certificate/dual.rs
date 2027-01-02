//! Correct candidate prices on the original decimal rows. Rounding
//! thresholds only select a basis for exact elimination. A finite bound
//! always comes from valid signed multipliers over the entire box.
use super::{Certificate, Cut, Exact, Line, Q, Range, eliminate, enclosed, late, rational, small};
use crate::clock::Instant;
use num_traits::{Signed, ToPrimitive, Zero};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};

impl Cut {
    pub(super) fn accepts(&self, weight: &Q) -> bool {
        match self.sense {
            "e" => true,
            "l" => weight.is_positive(),
            "g" => weight.is_negative(),
            _ => false,
        }
    }
}

fn minimum(form: &Exact, bounds: &[Range]) -> Option<Q> {
    form.value(|j| {
        let c = form.coefficients.get(&j)?;
        bounds.get(j)?.end(c.is_negative()).cloned()
    })
}

impl Certificate {
    fn weights(&self, duals: &[f64]) -> Option<Line> {
        if self.rows.len() != duals.len() {
            return None;
        }
        let mut y = Line::new();
        for (i, (row, &d)) in self.rows.iter().zip(duals).enumerate() {
            if d == 0. || row.sense == "n" {
                continue;
            }
            let w = -&self.sign * rational(d)?;
            if row.accepts(&w) {
                y.insert(i, w);
            }
        }
        Some(y)
    }
}

/// A multiplier solves the same sign and zero-slope conditions on
/// either side of an LP. On the transpose a multiplier is the distance
/// of one primal variable from its chosen finite endpoint.
pub(super) struct System<'a> {
    pub(super) rows: &'a [Cut],
    pub(super) bounds: &'a [Range],
    pub(super) sign: &'a Q,
    pub(super) goal: usize,
    /// The homogeneous coordinate cannot move during elimination.
    pub(super) fixed: Option<usize>,
    /// Inequalities without a price need not be tight at the vertex.
    pub(super) loose: BTreeSet<usize>,
}

impl<'a> System<'a> {
    fn new(cert: &'a Certificate) -> Self {
        Self {
            rows: &cert.rows,
            bounds: &cert.bounds,
            sign: &cert.sign,
            goal: 0,
            fixed: None,
            loose: BTreeSet::new(),
        }
    }

    /// sign*z + sum(y_i * row_i) is a lower bound on sign*z at every
    /// feasible point. Minimize this affine function over the column box.
    fn cost(&self, y: &Line) -> Option<Exact> {
        let mut form = Exact::column(self.goal).scale(self.sign)?;
        for (&i, w) in y {
            let row = self.rows.get(i)?;
            if !row.accepts(w) {
                return None;
            }
            form.offset += w * &row.form.offset;
            if !small(&form.offset) {
                return None;
            }
            for (&j, a) in &row.form.coefficients {
                let c = form.coefficients.entry(j).or_default();
                *c += a * w;
                if !small(c) {
                    return None;
                }
                if c.is_zero() {
                    form.coefficients.remove(&j);
                }
            }
        }
        Some(form)
    }

    /// Cancel the selected slopes and every slope pointing to infinity.
    /// A correction may expose another such slope, or take an inequality
    /// through zero. Discard a wrong-sign multiplier and solve again.
    fn corrected(
        &self,
        mut y: Line,
        mut level: BTreeSet<usize>,
        all_rows: bool,
        start: Instant,
        until: Option<Instant>,
    ) -> Option<(Line, Exact)> {
        let mut usable: Vec<_> = self
            .rows
            .iter()
            .enumerate()
            .filter(|(i, r)| {
                Some(*i) != self.fixed
                    && r.sense != "n"
                    && (all_rows || r.sense == "e" || y.contains_key(i))
            })
            .map(|(i, _)| i)
            .collect();
        for _ in 0..20 {
            if start.elapsed().as_secs() >= 20 || late(until) {
                return None;
            }
            let form = self.cost(&y)?;
            for (&j, slope) in &form.coefficients {
                if self.bounds.get(j)?.end(slope.is_negative()).is_none() {
                    level.insert(j);
                }
            }
            if !form.coefficients.keys().any(|j| level.contains(j)) {
                return Some((y, form));
            }
            // Prefer equalities, whose prices may have either sign, then
            // large prices. In the first attempts prefer a sparse pivot
            // over that order, using it only to break ties.
            usable.sort_by_cached_key(|&i| {
                (
                    self.rows[i].sense != "e",
                    Reverse(y.get(&i).map(Signed::abs)),
                    i,
                )
            });
            let mut system: BTreeMap<_, _> = level
                .iter()
                .map(|&j| {
                    (
                        j,
                        (
                            Line::new(),
                            -form.coefficients.get(&j).cloned().unwrap_or_default(),
                        ),
                    )
                })
                .collect();
            for (k, &i) in usable.iter().enumerate() {
                for (&j, a) in &self.rows[i].form.coefficients {
                    if let Some((line, _)) = system.get_mut(&j) {
                        line.insert(k, a.clone());
                    }
                }
            }
            let mut discard = BTreeSet::new();
            for (k, step) in eliminate(system.into_values().collect(), all_rows, until)? {
                let i = *usable.get(k)?;
                let weight = y.remove(&i).unwrap_or_default() + step;
                if !small(&weight) {
                    return None;
                }
                if !weight.is_zero() {
                    if self.rows[i].accepts(&weight) {
                        y.insert(i, weight);
                    } else {
                        discard.insert(i);
                    }
                }
            }
            usable.retain(|i| !discard.contains(i));
        }
        None
    }

    /// The largest term of each reduced cost sets the scale for guessing
    /// which slopes and inequality prices are zero at a degenerate vertex.
    fn sizes(&self, y: &Line) -> Option<Vec<f64>> {
        let mut sizes = vec![0f64; self.bounds.len()];
        *sizes.get_mut(self.goal)? = 1.;
        for (&i, w) in y {
            for (&j, a) in &self.rows.get(i)?.form.coefficients {
                let term = (w * a).to_f64()?.abs();
                if !term.is_finite() {
                    return None;
                }
                sizes[j] = sizes[j].max(term);
            }
        }
        Some(sizes)
    }

    fn vertex(
        &self,
        y: &Line,
        sizes: &[f64],
        rounding: f64,
        start: Instant,
        until: Option<Instant>,
    ) -> Option<(Line, Exact)> {
        let mut kept = y.clone();
        kept.retain(|&i, w| {
            let row = &self.rows[i];
            row.sense == "e"
                || row.form.coefficients.iter().any(|(&j, a)| {
                    (&*w * a)
                        .to_f64()
                        .is_none_or(|v| v.abs() > rounding * sizes[j])
                })
        });
        let slopes = self.cost(&kept)?.coefficients;
        let level = sizes
            .iter()
            .enumerate()
            .filter_map(|(j, &size)| {
                (!self.loose.contains(&j)
                    && slopes
                        .get(&j)
                        .is_none_or(|s| s.to_f64().is_some_and(|v| v.abs() <= rounding * size)))
                .then_some(j)
            })
            .collect();
        self.corrected(kept, level, false, start, until)
    }

    /// Try the two sparse bases before allowing any row to take
    /// part. The caller still has to verify a point or a bound.
    pub(super) fn candidates<'b>(
        &'b self,
        y: &'b Line,
        until: Option<Instant>,
    ) -> impl Iterator<Item = (Line, Exact)> + 'b {
        let start = Instant::now();
        let sizes = self.sizes(y);
        [1e-8, 1e-11]
            .into_iter()
            .filter_map(move |rounding| self.vertex(y, sizes.as_deref()?, rounding, start, until))
            .chain(
                std::iter::once_with(move || {
                    self.corrected(y.clone(), BTreeSet::new(), true, start, until)
                })
                .flatten(),
            )
    }
}

impl Certificate {
    pub(super) fn program(&self, rows: Vec<enclosed::Row>) -> Option<enclosed::Program> {
        let bounds = self
            .bounds
            .iter()
            .map(enclosed::limits)
            .collect::<Option<_>>()?;
        enclosed::Program::new(rows, bounds, self.sign.is_negative())
    }

    /// The first bound in floats that reaches the target, if any.
    fn enclosed(&self, duals: &[f64], value: &Q, target: &Q) -> Option<Q> {
        let rows = self
            .rows
            .iter()
            .map(enclosed::Row::cut)
            .collect::<Option<_>>()?;
        let program = self.program(rows)?;
        // Far enough above the value to show when a point costs too little.
        let cutoff = value + (&self.tolerance + &self.excess) * Q::from_integer(2.into());
        let cutoff = super::super::outward_pair(&cutoff)?[0];
        let reached = |bound| rational(bound).filter(|bound| bound >= target);
        (program.bound_below(duals, cutoff).and_then(reached))
            .or_else(|| program.lower_bound(duals).and_then(reached))
    }

    pub(super) fn lower_bound(
        &self,
        point: &[Q],
        duals: &[f64],
        until: Option<Instant>,
    ) -> Option<Q> {
        let system = System::new(self);
        let y = self.weights(duals)?;
        let form = system.cost(&y)?;
        let value = &self.sign * point.first()?;
        let target = &value - &self.tolerance;
        let mut best = minimum(&form, &self.bounds);
        if best.as_ref().is_some_and(|b| *b >= target) {
            return best;
        }
        // The same correction in floats is much faster and does not suffer
        // from the growth of exact fractions. It leaves a rounding error,
        // so a gap of zero still needs the exact prices.
        if let Some(bound) = self.enclosed(duals, &value, &target) {
            return Some(bound);
        }
        for (_, corrected) in system.candidates(&y, until) {
            best = best.max(minimum(&corrected, &self.bounds));
            if best.as_ref().is_some_and(|b| *b >= target) {
                break;
            }
        }
        best
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use num_traits::One;

    fn q(n: i64) -> Q {
        Q::from_integer(n.into())
    }

    fn row(sense: &'static str, offset: i64, entries: &[(usize, i64)]) -> Cut {
        Cut {
            sense,
            form: Exact {
                offset: q(offset),
                coefficients: entries.iter().map(|&(j, a)| (j, q(a))).collect(),
            },
        }
    }

    fn problem(rows: Vec<Cut>, bounds: Vec<Range>) -> Certificate {
        Certificate {
            rows,
            bounds,
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: Q::zero(),
            unit: None,
            small_problem: true,
        }
    }

    #[test]
    fn zero_slope_at_a_finite_bound_can_still_require_correction() {
        // min z = x, 3*x >= 3, 0 <= x <= 1. The rounded price
        // leaves a positive slope even though x is at its upper bound.
        let cert = problem(
            vec![row("e", 0, &[(0, 1), (1, -1)]), row("g", -3, &[(1, 3)])],
            vec![
                Range::default(),
                Range {
                    lower: Some(q(0)),
                    upper: Some(q(1)),
                    integer: false,
                },
            ],
        );
        let y = [1., 1. / 3.];
        let raw = System::new(&cert).cost(&cert.weights(&y).unwrap()).unwrap();
        assert!(minimum(&raw, &cert.bounds).unwrap() < q(1));
        assert_eq!(cert.lower_bound(&[q(1), q(1)], &y, None), Some(q(1)));
    }

    #[test]
    fn correcting_a_price_can_expose_another_unbounded_slope() {
        // The first equality introduces a free x. The upper limit on x
        // would need a wrong-sign price. Retry with the lower limit.
        let mut cert = problem(
            vec![
                row("e", 0, &[(0, 1), (1, -1)]),
                row("l", -4, &[(1, 1)]),
                row("g", -3, &[(1, 1)]),
            ],
            vec![Range::default(); 2],
        );
        assert_eq!(cert.lower_bound(&[q(3), q(3)], &[0.; 3], None), Some(q(3)));
        cert.rows.pop();
        assert_eq!(cert.lower_bound(&[q(3), q(3)], &[0., 1.], None), None);
    }
}
