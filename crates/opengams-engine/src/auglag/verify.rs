//! Check candidates independently of the penalty function. Preserve
//! the distinction between an infeasible iterate, a disagreement between
//! representations, and a residual that could not be enclosed.
use super::{Problem, Row, TOL, maximum, uncertainty};
use crate::error::{Diagnostic, Result};
use crate::generate::residual::Evaluation;
use crate::proof;
use crate::tape::enclosure::{self, Range};
use opengams_native::precise::Binary as B;

struct Limits {
    low: f64,
    high: f64,
    peak: f64,
}

impl Limits {
    fn new(p: &Problem, r: &Row, at: &Evaluation<'_>, x: &[f64]) -> Option<Self> {
        let (down, up, peak) = if r.affine.is_some() {
            let size = proof::RowSlack::new(p, r, x, false)?;
            (size.allowed(TOL, false), size.allowed(TOL, true), size.peak)
        } else {
            // Only a change in the right direction by a variable with
            // room to move can excuse a relative residual in a large row.
            let mut norm = 0f64;
            let mut largest = 1f64;
            let mut peak = r.rhs.abs();
            let mut room = [0.; 2];
            for (&j, &g) in at.gradient.iter() {
                let v = &p.cols[j];
                let a = x[j];
                norm = norm.max(g.abs());
                largest = largest.max(a.abs());
                peak = peak.max((g * a).abs());
                let radius = 1e-9 * a.abs();
                let direction = usize::from(g > 0.);
                room[direction] += g.abs() * (a - v.lo).max(0.).min(radius);
                room[1 - direction] += g.abs() * (v.up - a).max(0.).min(radius);
            }
            let allowed = |room: f64| {
                let cap = TOL.max(room.min(1e-9 * peak));
                if norm > 0. && norm < 1. {
                    cap.min(norm * TOL.max((room / norm).min(1e-9 * largest)))
                } else {
                    cap
                }
            };
            (allowed(room[0]), allowed(room[1]), peak)
        };
        (down.is_finite() && up.is_finite() && peak.is_finite()).then_some(Self {
            low: if r.sense == "l" {
                f64::NEG_INFINITY
            } else {
                -down
            },
            high: if r.sense == "g" { f64::INFINITY } else { up },
            peak,
        })
    }

    fn holds(&self, [lo, hi]: [f64; 2]) -> bool {
        self.low <= lo && hi <= self.high
    }

    fn violated(&self, [lo, hi]: [f64; 2]) -> bool {
        lo > self.high || hi < self.low
    }
}

fn folded(r: &Row, x: &[f64]) -> Option<[f64; 2]> {
    if let Some(a) = &r.affine {
        let mut value = Range::number(a.constant)?;
        for (j, c) in a.ordered() {
            value = value.binary(B::Add, &Range::number(x[j])?.scale(c)?)?;
        }
        value.ends()
    } else {
        enclosure::original(&r.folded, x)
    }
}

/// A point must pass all three views of each row. Local infeasibility
/// needs at least one definite violation seen by both representations.
pub(super) struct Evidence {
    pub feasible: bool,
    pub agrees: bool,
}

pub(super) fn primal(p: &Problem, x: &[f64], values: &[Evaluation<'_>]) -> Result<Evidence> {
    let mut feasible = true;
    let mut verified = true;
    let mut violation = false;
    for (v, &a) in p.cols.iter().zip(x) {
        if !a.is_finite() || (v.lo - a).max(a - v.up) > TOL {
            feasible = false;
            violation = true;
        }
    }
    for (r, at) in p.rows.iter().zip(values) {
        let unknown = || {
            Diagnostic::gap(
                r.line,
                format!("cannot enclose auglag equation '{}'", r.name),
            )
        };
        // A vanishing coefficient can remove a column before the solver
        // is called. No coordinate exists to use in the written row.
        // Keep the folded iterate for diagnostics, withhold any verdict.
        if r.expression
            .iter()
            .any(|op| matches!(op, crate::algebra::Step::Absent(_)))
            && r.interval(x).is_none()
        {
            return Ok(Evidence {
                feasible: false,
                agrees: false,
            });
        }
        let original = r.interval(x).ok_or_else(unknown)?;
        let collected = folded(r, x).ok_or_else(unknown)?;
        if r.sense == "n" {
            continue;
        }
        let limits = Limits::new(p, r, at, x).ok_or_else(unknown)?;
        let peak = uncertainty::peak(r, x).ok_or_else(unknown)?;
        let tested = if 1e-13 * limits.peak.max(peak) > TOL {
            uncertainty::interval(r, x).ok_or_else(unknown)?
        } else {
            [at.value; 2]
        };
        feasible &= limits.holds(tested);
        verified &= limits.holds(original) && limits.holds(collected);
        violation |= limits.violated(original) && limits.violated(collected);
    }
    Ok(Evidence {
        feasible,
        agrees: if feasible { verified } else { violation },
    })
}

/// The translated rows have already passed both arithmetic checks. After
/// undoing a large fixed offset, also check the source expression in the
/// original coordinates and its own tolerance. The old unshifted affine
/// RHS can itself have lost a digit and was never used in the search.
pub(super) fn restored(p: &Problem, x: &[f64], infeasible: bool) -> Option<bool> {
    if x.len() != p.cols.len() || x.iter().any(|a| !a.is_finite()) {
        return Some(false);
    }
    let mut violation = p
        .cols
        .iter()
        .zip(x)
        .any(|(v, &a)| (v.lo - a).max(a - v.up) > TOL);
    for r in &p.rows {
        let at = r.evaluate(x)?;
        let original = r.interval(x)?;
        if r.sense == "n" {
            continue;
        }
        let limits = Limits::new(p, r, &at, x)?;
        if !infeasible && !limits.holds(original) {
            return Some(false);
        }
        violation |= limits.violated(original);
    }
    Some(infeasible == violation)
}

pub(super) fn supports(p: &Problem, x: &[f64]) -> bool {
    let Some(rows) = p
        .rows
        .iter()
        .map(|r| r.evaluate(x))
        .collect::<Option<Vec<_>>>()
    else {
        return false;
    };
    primal(p, x, &rows).is_ok_and(|at| at.feasible && at.agrees)
}

fn row_slack(r: &Row, at: &Evaluation<'_>, x: &[f64]) -> f64 {
    let peak = maximum(at.gradient.iter().map(|(&j, &g)| g * x[j])).max(r.rhs.abs());
    let bound = TOL.max(1e-9 * peak);
    let norm = maximum(at.gradient.values().copied());
    if norm > 0. && norm < 1. {
        let largest = maximum(at.gradient.keys().map(|&j| x[j]));
        bound.min(norm * TOL.max(1e-9 * largest))
    } else {
        bound
    }
}

/// One witness to coefficient drift suffices to reject a verdict,
/// never to certify it. Local claims only need the surrounding box.
fn disagreement(p: &Problem, r: &Row, x: &[f64], tolerance: f64, local: bool) -> bool {
    use crate::{algebra::Step, arithmetic::Op};
    if r.expression.len() + r.folded.len() > 4096 || p.cols.len() > 4096 {
        return false;
    }
    let mut diff = r.expression.clone();
    diff.extend_from_slice(&r.folded);
    diff.push(Step::Binary(Op::Sub));
    for sign in [1., -1.] {
        let at = p
            .cols
            .iter()
            .zip(x)
            .map(|(v, &a)| {
                let radius = if a == 0. { 1e-3 } else { 0.5 * a.abs() };
                let point = if local {
                    a + sign * radius
                } else {
                    sign / f64::EPSILON
                };
                point.max(v.lo).min(v.up)
            })
            .collect::<Vec<_>>();
        if enclosure::original(&diff, &at).is_some_and(|[lo, hi]| lo > tolerance || hi < -tolerance)
        {
            return true;
        }
    }
    false
}

/// Agreement at a single point cannot spot a lost curvature or derivative.
/// Check affine coefficients using exact arithmetic. For a changed tree,
/// expand the original and the folded expression independently.
pub(super) fn unchanged(p: &Problem, x: &[f64], local: bool, line: usize) -> Result<bool> {
    if p.rows.iter().all(|r| r.affine.is_some()) {
        return proof::changed(p, x).map(|changed| !changed);
    }
    let mut subset = Problem {
        cols: p.cols.clone(),
        ..Problem::default()
    };
    subset.rows.extend(
        p.rows
            .iter()
            .filter(|r| r.affine.is_some() && r.sense != "n")
            .cloned(),
    );
    if proof::changed(&subset, x)? {
        return Ok(false);
    }
    subset.rows.clear();
    let mut tolerances = Vec::new();
    let start = p
        .cols
        .iter()
        .map(|v| {
            (if v.initial == 0. { 1. } else { v.initial })
                .max(v.lo)
                .min(v.up)
        })
        .collect::<Vec<_>>();
    for r in p
        .rows
        .iter()
        .filter(|r| r.sense != "n" && r.affine.is_none())
    {
        let mut tol = TOL;
        for at in [start.as_slice(), x] {
            if let Some(value) = r.evaluate(at) {
                let allowed = row_slack(r, &value, at);
                if let Some(exact) = r.middle(at)
                    && (value.value - exact).abs() > allowed.max(1e-15 * value.value.abs())
                {
                    return Ok(false);
                }
                tol = tol.min(allowed);
            }
        }
        for ops in
            std::iter::once(&r.expression).chain((r.expression != r.folded).then_some(&r.folded))
        {
            if !super::identity::retained(p.cols.len(), ops).ok_or_else(|| {
                Diagnostic::gap(r.line, "cannot confirm repeated auglag coefficients")
            })? {
                return Ok(false);
            }
        }
        if !super::rounding::retained(&r.folded, tol).unwrap_or(false) {
            return Ok(false);
        }
        if r.expression != r.folded
            && !super::identity::identical(p.cols.len(), &r.expression, &r.folded)
        {
            if super::rounding::bounded(p, r, x, tol, local) {
                continue;
            }
            if disagreement(p, r, x, tol, local) {
                return Ok(false);
            }
            subset.rows.push(r.clone());
            tolerances.push(tol);
        }
    }
    if subset.rows.is_empty() {
        return Ok(true);
    }
    let mut graph = crate::nonlinear::compile(p.cols.len(), &subset.rows, line)?;
    // A minimum is local. For other claims the shared verifier must
    // also bound changed coefficients over the full variable domains.
    let claim = if local {
        proof::quadratic::Claim::Minimum(&tolerances)
    } else {
        proof::quadratic::Claim::Infeasible
    };
    proof::quadratic::unchanged(&subset, &mut graph, x, claim)
        .ok_or_else(|| Diagnostic::gap(line, "cannot confirm auglag nonlinear coefficients"))
}
