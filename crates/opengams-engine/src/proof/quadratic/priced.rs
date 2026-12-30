//! A coefficient that cancelled in binary64 may differ from the written
//! one by an amount far below the row tolerance, and still decide the
//! solution once a large marginal multiplies it. Bound that effect for
//! the returned point. Ordinary rounding of a coefficient is exempt.
use super::{Atoms, LIMIT, Poly};
use crate::generate::{Problem, Row};
use crate::results::Solution;

const TOL: f64 = 1e-6;

/// The largest violation of a row at the final point.
fn violation(p: &Problem, x: &[f64]) -> Option<f64> {
    let mut worst = 0f64;
    for r in p.rows.iter().filter(|r| r.sense != "n") {
        let v = r.middle(x)?;
        worst = worst.max(match r.sense {
            "l" => v,
            "g" => -v,
            _ => v.abs(),
        });
    }
    Some(worst)
}

/// Whether the written coefficients support a local claim. A minimum may
/// lose no more than the objective tolerance over a neighborhood of the
/// point. A violated row must stay violated over the whole domain.
pub(crate) fn supports(p: &Problem, out: &Solution) -> bool {
    check(p, out).unwrap_or(false)
}

fn check(p: &Problem, out: &Solution) -> Option<bool> {
    let x = &out.primal;
    let local = match out.model_status {
        2 => true,
        5 if !x.is_empty() => false,
        _ => return Some(true),
    };
    if x.len() != p.cols.len() {
        return Some(true);
    }
    let gap = if local {
        TOL * out.objective.unwrap_or(0.).abs().max(1.)
    } else {
        TOL.min(0.5 * violation(p, x)?)
    };
    let mut rows = Vec::<(&Row, f64)>::new();
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense == "n" {
            continue;
        }
        let limit = if local {
            gap / out.duals.get(i).map_or(0., |d| d.abs())
        } else {
            gap
        };
        // The unpriced comparison has already bounded the error of an
        // affine row by its tolerance, and by 1e-9 for any other row.
        let known = if r.affine.is_some() { TOL } else { 1e-3 * TOL };
        if !local || limit < known {
            rows.push((r, limit));
        }
    }
    if rows.is_empty() {
        return Some(true);
    }
    let graph =
        crate::nonlinear::compile(p.cols.len(), rows.iter().map(|&(r, _)| r), rows[0].0.line)
            .ok()?;
    for (&(r, limit), &root) in rows.iter().zip(&graph.roots) {
        let mut budget = LIMIT;
        let mut atoms = Atoms::compiled(&graph, root, &mut budget)?;
        let written = Poly::original(&r.expression, p, &mut budget, &mut atoms)?;
        if atoms.used != atoms.pending.len() {
            return None;
        }
        let compiled = atoms.inputs.get(&root)?;
        if atoms.changes.is_empty() && written.identical(compiled) {
            continue;
        }
        if atoms.repeated.is_none() {
            atoms.repeated = atoms.repeats(&graph, &mut budget)?;
        }
        let compiled = atoms.inputs.get(&root)?;
        let near = local.then_some(x.as_slice());
        if atoms.lost(&written, compiled, p, near, &mut budget)? > limit {
            return Some(false);
        }
    }
    Some(true)
}
