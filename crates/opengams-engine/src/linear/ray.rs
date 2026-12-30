//! Prove a model unbounded without solving its face exactly. A direction
//! that increases every row it changes by a clear margin needs no exact
//! arithmetic: the rounding of a coefficient cannot reverse its effect.
use super::{Interface, raw};
use crate::algebra::{Affine, Step};
use crate::ast::Solve;
use crate::generate::Problem;
use crate::proof::certificate::written_rows;

/// Whether the objective certainly improves without limit. False only
/// means that this simple argument does not apply.
pub(super) fn unbounded(p: &Problem, s: &Solve) -> bool {
    improves(p, s).is_some()
}

fn improves(p: &Problem, s: &Solve) -> Option<()> {
    let objective = p.cols.first()?;
    if objective.integer || objective.lo.is_finite() || objective.up.is_finite() {
        return None;
    }
    // One equation defines the objective. It then holds for any point.
    let mut uses = p.rows.iter().enumerate().filter(|(_, r)| {
        r.sense != "n"
            && (r.affine.as_ref().is_none_or(|a| a.terms.contains_key(&0))
                || r.expression.contains(&Step::Column(0)))
    });
    let (defined, cost) = uses.next()?;
    if uses.next().is_some() || cost.sense != "e" {
        return None;
    }
    let slope = *cost.affine.as_ref()?.terms.get(&0)?;
    let upward = s.maximize == (slope < 0.);

    // Only columns without a limit can move. Column 0 is the margin.
    let mut trial = p.clone();
    trial.rows.clear();
    for v in &mut trial.cols {
        v.lo = if v.lo.is_finite() { 0. } else { -1. };
        v.up = if v.up.is_finite() { 0. } else { 1. };
        v.integer = false;
    }
    trial.cols[0].lo = 0.;
    trial.cols[0].up = 1.;
    for (i, row) in p.rows.iter().enumerate() {
        if row.sense == "n" {
            continue;
        }
        let mut effect = Affine::default();
        let mut largest = 0f64;
        for (j, a) in row.affine.as_ref()?.ordered() {
            if j != 0 && trial.cols[j].lo != trial.cols[j].up {
                effect = effect.add(Affine::column(j).scaled(a), false);
                largest = largest.max(a.abs());
            }
        }
        if effect.terms.is_empty() {
            if i == defined {
                return None;
            }
            continue;
        }
        let greater = match row.sense {
            _ if i == defined => upward,
            "g" => true,
            "l" => false,
            _ => return None,
        };
        let margin = if greater { -largest } else { largest };
        let effect = effect.add(Affine::column(0).scaled(margin), false);
        trial
            .rows
            .push(row.replaced(if greater { "g" } else { "l" }, effect));
    }
    let search = Solve {
        kind: "lp".into(),
        maximize: true,
        ..s.clone()
    };
    let found = raw(&trial, &search, Interface::Highs).ok()?;
    if found.model_status != 1 || found.primal.len() != p.cols.len() {
        return None;
    }
    let mut direction = found.primal;
    direction[0] = 0.;
    for (x, v) in direction.iter_mut().zip(&trial.cols).skip(1) {
        *x = x.clamp(v.lo, v.up);
    }

    // Start at the allowed point next to zero. Far enough along the
    // direction every row that it changes holds. The others hold here.
    let mut start = Vec::with_capacity(p.cols.len());
    for v in &p.cols {
        let mut x = 0f64.max(v.lo).min(v.up);
        if v.integer {
            x = if x > 0. { x.ceil() } else { x.floor() };
        }
        if x < v.lo || x > v.up {
            return None;
        }
        start.push(x);
    }
    for (i, (row, written)) in p.rows.iter().zip(written_rows(p)?).enumerate() {
        if row.sense == "n" {
            continue;
        }
        let [low, high] = written.activity(&direction, false)?;
        let holds = if i == defined {
            if upward { low > 0. } else { high < 0. }
        } else if written.moves(&direction) {
            match row.sense {
                "g" => low > 0.,
                "l" => high < 0.,
                _ => false,
            }
        } else {
            let [low, high] = written.activity(&start, true)?;
            match row.sense {
                "g" => low >= 0.,
                "l" => high <= 0.,
                _ => low == 0. && high == 0.,
            }
        };
        if !holds {
            return None;
        }
    }
    Some(())
}
