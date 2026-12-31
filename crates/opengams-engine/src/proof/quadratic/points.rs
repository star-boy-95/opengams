//! Check the activities in the solver and in both expression trees at
//! the start and at the returned point. This can refute agreement. It
//! cannot replace checking the coefficients away from those points.
use crate::algebra::Step;
use crate::generate::{Problem, Row};
use crate::tape::{Program, enclosure};

const TOL: f64 = 1e-6;

pub(crate) enum Claim<'a> {
    Minimum(&'a [f64]),
    /// The same where the objective is counted in a tiny unit. The rounding
    /// of a constant in the row that defines it, here by its place among the
    /// equations, is large in that unit but moves no optimum.
    Scaled(&'a [f64], usize),
    Infeasible,
}

#[derive(Clone, Copy)]
pub(super) struct Limits {
    pub lost: f64,
    pub rounded: f64,
    pub local: bool,
    /// The rounding of the constant counts.
    pub constant: bool,
}

pub(super) enum Activities {
    Disputed,
    Checked(Vec<Limits>),
}

impl Claim<'_> {
    pub(super) fn limits(&self, p: &Problem, t: &mut Program, x: &[f64]) -> Option<Activities> {
        if p.cols.len() != x.len()
            || p.rows.iter().filter(|r| r.sense != "n").count() != t.rows()
            || matches!(self, Self::Minimum(tols) | Self::Scaled(tols, _) if tols.len() != t.rows())
        {
            return None;
        }
        let start = p
            .cols
            .iter()
            .map(|v| {
                let at = if v.initial == 0. { 1. } else { v.initial };
                at.max(v.lo).min(v.up)
            })
            .collect::<Vec<_>>();
        let mut limits = vec![
            Limits {
                lost: TOL,
                rounded: 0.,
                local: !matches!(self, Self::Infeasible),
                constant: true,
            };
            t.rows()
        ];
        let mut values = vec![0.; t.rows()];
        for point in [&start[..], x] {
            if !t.constraints(point, &mut values) {
                return None;
            }
            let compiled = t.enclosures(point)?;
            for (i, row) in p.rows.iter().filter(|r| r.sense != "n").enumerate() {
                let at = row.evaluate(point)?;
                let written = match row.interval(point) {
                    Some(ends) => ends,
                    // A vanished column has no coordinate in the iterate.
                    // Unless it cancels exactly, evaluating it as zero
                    // would certify a different equation.
                    None if row
                        .expression
                        .iter()
                        .any(|op| matches!(op, Step::Absent(_))) =>
                    {
                        return Some(Activities::Disputed);
                    }
                    None => return None,
                };
                let folded = if row.affine.is_some() {
                    compiled[i]
                } else if row.expression == row.folded {
                    written
                } else {
                    enclosure::original(&row.folded, point)?
                };
                let (mut norm, mut size, mut term) = (0f64, 0f64, row.rhs.abs());
                for (&j, &slope) in at.gradient.iter() {
                    norm = norm.max(slope.abs());
                    size = size.max(point[j].abs());
                    term = term.max((slope * point[j]).abs());
                }
                let mut slack = TOL.max(1e-9 * term);
                if 0. < norm && norm < 1. {
                    slack = slack.min(norm * TOL.max(1e-9 * size));
                }
                // Away from a solution the residual itself may be large.
                // This allowance is for comparing activities only. A sum
                // collects one rounding error for each of its terms.
                let rounding = (at.gradient.len() as f64 * f64::EPSILON).max(1e-15);
                let allowed = slack.max(rounding * at.value.abs());
                if !values[i].is_finite() || !slack.is_finite() {
                    return None;
                }
                for v in [at.value, values[i]] {
                    if [written, folded, compiled[i]]
                        .into_iter()
                        .flatten()
                        .any(|end| (end - v).abs() > allowed)
                    {
                        return Some(Activities::Disputed);
                    }
                }
                let bound = &mut limits[i];
                bound.lost = bound.lost.min(slack);
                bound.rounded = match self {
                    Self::Minimum(tols) | Self::Scaled(tols, _) => tols[i].min(slack),
                    Self::Infeasible => TOL.min(slack.max(bound.rounded)),
                };
            }
        }
        if let Self::Scaled(_, row) = self {
            limits.get_mut(*row)?.constant = false;
        }
        for bound in &mut limits {
            bound.lost = 1e-3 * bound.lost.min(bound.rounded);
        }
        Some(Activities::Checked(limits))
    }
}

impl Limits {
    /// An entire nonlinear branch may have disappeared from the folded
    /// form. A disjoint pair of outward enclosures anywhere in the box
    /// refutes full-box agreement. Overlap never establishes agreement.
    pub(super) fn refuted_at_bound(
        &self,
        p: &Problem,
        row: &Row,
        x: &[f64],
        missing: bool,
    ) -> bool {
        // Even a local verdict needs full-box agreement for a branch
        // which the graph has lost entirely. Ordinary operand rounding
        // outside that neighborhood cannot refute a local verdict.
        if self.local && !missing || row.folded.is_empty() || row.expression == row.folded {
            return false;
        }
        let mut point = x.to_vec();
        for lower in [true, false] {
            for ((v, y), &at) in p.cols.iter().zip(&mut point).zip(x) {
                let bound = if lower { v.lo } else { v.up };
                *y = if bound.is_finite() {
                    bound
                } else {
                    at.max(v.lo).min(v.up)
                };
            }
            if enclosure::disagrees(&row.expression, &row.folded, &point, self.rounded) {
                return true;
            }
        }
        false
    }
}
