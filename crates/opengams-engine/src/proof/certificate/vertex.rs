//! Recover a primal vertex by correcting the solution in the transposed
//! system. This uses the same sparse elimination as dual certification.
//! Reconstruction is only a proposal. Substitute it in every original
//! rational row and bound, then independently verify optimality.
use super::{Certificate, Cut, Exact, Line, Q, Range, dual::System};
use num_traits::{One, Zero};
use std::collections::BTreeSet;

fn coordinate(sense: &'static str) -> Cut {
    Cut {
        sense,
        form: Exact::default(),
    }
}

/// Requiring a finite minimum over this half-line enforces the sign of
/// a row residual. A free interval requires an exact equality.
fn residual(sense: &str) -> Range {
    Range {
        lower: (sense == "g").then(Q::zero),
        upper: (sense == "l").then(Q::zero),
        integer: false,
    }
}

impl Certificate {
    pub(super) fn vertex_point(&self, primal: &[Q], duals: &[f64]) -> Option<Vec<Q>> {
        if self.bounds.len() != primal.len() || self.rows.len() != duals.len() {
            return None;
        }
        let mut columns = Vec::with_capacity(primal.len() + 1);
        let mut ends = Vec::with_capacity(primal.len());
        for b in &self.bounds {
            ends.push(
                b.lower
                    .as_ref()
                    .or(b.upper.as_ref())
                    .cloned()
                    .unwrap_or_default(),
            );
            columns.push(coordinate(if b.lower.is_some() {
                "l"
            } else if b.upper.is_some() {
                "g"
            } else {
                "e"
            }));
        }
        let mut loose = BTreeSet::new();
        let mut bounds = Vec::with_capacity(self.rows.len() + 1);
        let mut constants = coordinate("l");
        let offsets = &mut constants.form.coefficients;
        for (row, &price) in self.rows.iter().zip(duals) {
            if row.sense == "n" {
                continue;
            }
            let i = bounds.len();
            if row.sense != "e" && price == 0. {
                loose.insert(i);
            }
            offsets.insert(i, row.value(&ends)?);
            for (&j, v) in &row.form.coefficients {
                if !self.bounds.get(j)?.fixed() {
                    columns[j].form.coefficients.insert(i, v.clone());
                }
            }
            bounds.push(residual(row.sense));
        }
        // The lower endpoint already restricts the sign of a step.
        // Add the upper limit on that step as an extra inequality.
        for (j, bound) in self.bounds.iter().enumerate() {
            if let (Some(lo), Some(hi)) = (&bound.lower, &bound.upper)
                && lo != hi
            {
                let i = bounds.len();
                columns[j].form.coefficients.insert(i, Q::one());
                offsets.insert(i, lo - hi);
                bounds.push(residual("l"));
            }
        }
        // Express the affine residuals as homogeneous rows. Coordinate
        // one holds every constant, including the endpoint shifts.
        let one = columns.len();
        columns.push(constants);
        let goal = bounds.len();
        bounds.push(Range {
            lower: Some(Q::zero()),
            upper: Some(Q::zero()),
            integer: false,
        });
        let mut steps = Line::new();
        for (j, (x, base)) in primal.iter().zip(&ends).enumerate() {
            let step = x - base;
            if !step.is_zero() && !columns[j].form.constant() && columns[j].accepts(&step) {
                steps.insert(j, step);
            }
        }
        steps.insert(one, Q::one());
        let system = System {
            rows: &columns,
            bounds: &bounds,
            sign: &Q::one(),
            goal,
            fixed: Some(one),
            loose,
        };
        for (mut found, _) in system.candidates(&steps) {
            if found.get(&one).is_some_and(One::is_one) {
                let mut x = ends.clone();
                for (j, end) in x.iter_mut().enumerate() {
                    if let Some(step) = found.remove(&j) {
                        *end += step;
                    }
                }
                if self.feasible(&x) {
                    return Some(x);
                }
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proof::rational;

    fn q(n: i64) -> Q {
        Q::from_integer(n.into())
    }

    #[test]
    fn reconstructs_offsets_and_respects_unpriced_inequalities() {
        // 3*x + y + f = 5, with y <= 0, f = 1, and two distinct lower
        // limits on x separated by less than typical solver accuracy.
        let row = |sense, offset, coefficients: &[(usize, i64)]| Cut {
            sense,
            form: Exact {
                offset,
                coefficients: coefficients.iter().map(|&(i, n)| (i, q(n))).collect(),
            },
        };
        let third = q(4) / q(3);
        let cert = Certificate {
            rows: vec![
                row("e", q(-5), &[(0, 3), (1, 1), (2, 1)]),
                row("g", -&third, &[(0, 1)]),
                row("g", -&third + q(1) / q(1_000_000_000_000), &[(0, 1)]),
            ],
            bounds: vec![
                Range {
                    lower: Some(q(-2)),
                    upper: Some(q(2)),
                    integer: false,
                },
                Range {
                    upper: Some(q(0)),
                    ..Range::default()
                },
                Range {
                    lower: Some(q(1)),
                    upper: Some(q(1)),
                    integer: false,
                },
            ],
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            small_problem: true,
        };
        let hint = [rational(4. / 3.).unwrap(), q(0), q(1)];
        assert_eq!(
            cert.vertex_point(&hint, &[0., 1., 0.]),
            Some(vec![third, q(0), q(1)])
        );
        assert!(cert.vertex_point(&hint, &[]).is_none());
    }

    #[test]
    fn fixed_values_cannot_move_to_repair_a_strict_model() {
        let cert = Certificate {
            rows: vec![Cut {
                sense: "e",
                form: Exact::column(0),
            }],
            bounds: vec![Range {
                lower: Some(q(1)),
                upper: Some(q(1)),
                integer: false,
            }],
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            small_problem: true,
        };
        assert_eq!(cert.vertex_point(&[q(1)], &[0.]), None);
    }
}
