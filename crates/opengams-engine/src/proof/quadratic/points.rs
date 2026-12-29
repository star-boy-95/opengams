//! Check the activities in the solver and in both expression trees at
//! the start and at the returned point. This can refute agreement. It
//! cannot replace checking the coefficients away from those points.
use crate::generate::Problem;
use crate::tape::{Program, enclosure};

const TOL: f64 = 1e-6;

pub(crate) enum Claim<'a> {
    Minimum(&'a [f64]),
    Infeasible,
}

#[derive(Clone, Copy)]
pub(super) struct Limits {
    pub lost: f64,
    pub rounded: f64,
    pub local: bool,
}

pub(super) enum Activities {
    Changed,
    Checked(Vec<Limits>),
}

impl Claim<'_> {
    pub(super) fn limits(&self, p: &Problem, t: &mut Program, x: &[f64]) -> Option<Activities> {
        if p.cols.len() != x.len()
            || p.rows.iter().filter(|r| r.sense != "n").count() != t.rows()
            || matches!(self, Self::Minimum(tols) if tols.len() != t.rows())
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
                local: matches!(self, Self::Minimum(_))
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
                let written = row.interval(point)?;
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
                // This allowance is for comparing activities only.
                let allowed = slack.max(1e-15 * at.value.abs());
                if !values[i].is_finite() || !slack.is_finite() {
                    return None;
                }
                for v in [at.value, values[i]] {
                    if [written, folded, compiled[i]]
                        .into_iter()
                        .flatten()
                        .any(|end| (end - v).abs() > allowed)
                    {
                        return Some(Activities::Changed);
                    }
                }
                let bound = &mut limits[i];
                bound.lost = bound.lost.min(slack);
                bound.rounded = match self {
                    Self::Minimum(tols) => tols[i].min(slack),
                    Self::Infeasible => TOL.min(slack.max(bound.rounded)),
                };
            }
        }
        for bound in &mut limits {
            bound.lost = 1e-3 * bound.lost.min(bound.rounded);
        }
        Some(Activities::Checked(limits))
    }
}
