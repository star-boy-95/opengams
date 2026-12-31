//! Prove a model unbounded without solving its face exactly. A direction
//! that increases every row it changes by a clear margin needs no exact
//! arithmetic: the rounding of a coefficient cannot reverse its effect.
//! An equality that it changes has to hold exactly, so the direction is
//! moved onto the equalities with rational coefficients.
use super::{Interface, raw};
use crate::algebra::{Affine, Step};
use crate::ast::Solve;
use crate::generate::Problem;
use crate::proof::certificate::{project, written_rows};
use crate::proof::{decimal, outward_pair};
use crate::rational::Q;
use num_traits::Signed;

/// Whether the objective certainly improves without limit. False only
/// means that this simple argument does not apply.
pub(super) fn unbounded(p: &Problem, s: &Solve) -> bool {
    rate(p, s).is_some()
}

/// How much the objective improves for each unit of the column that moves
/// most along a direction without a limit.
pub(super) fn rate(p: &Problem, s: &Solve) -> Option<f64> {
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
            _ => {
                trial.rows.push(row.replaced("e", effect));
                continue;
            }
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

    // Without a movement the objective cannot improve. The exact point below
    // can take long, and would be of no use.
    if direction.iter().all(|&x| x == 0.) {
        return None;
    }

    // Start at the allowed point next to zero. Far enough along the
    // direction every row that it changes holds. The others hold here.
    let mut start = Vec::with_capacity(p.cols.len());
    let mut free = Vec::with_capacity(p.cols.len());
    for v in &p.cols {
        let mut x = 0f64.max(v.lo).min(v.up);
        if v.integer {
            x = if x > 0. { x.ceil() } else { x.floor() };
        }
        if x < v.lo || x > v.up {
            return None;
        }
        free.push(!v.integer && v.lo < x && x < v.up);
        // A bound counts as the decimal it is written as, like the rows.
        start.push(decimal(x)?);
    }
    let (met, start) = project(p, start, &free, false, defined)?;
    // A column at its limit may leave it in one direction only.
    let free: Vec<bool> = trial
        .cols
        .iter()
        .zip(&direction)
        .map(|(v, &d)| (v.lo < 0. || d > 0.) && (v.up > 0. || d < 0.))
        .collect();
    let direction = direction
        .into_iter()
        .map(Q::from_float)
        .collect::<Option<_>>()?;
    let (_, direction) = project(p, direction, &free, true, defined)?;
    for ((v, x), d) in p.cols.iter().zip(&start).zip(&direction) {
        if v.lo.is_finite() && (*x < decimal(v.lo)? || d.is_negative())
            || v.up.is_finite() && (*x > decimal(v.up)? || d.is_positive())
        {
            return None;
        }
    }
    let ends = |x: &[Q]| x.iter().map(outward_pair).collect::<Option<Vec<_>>>();
    let (start, direction) = (ends(&start)?, ends(&direction)?);
    let mut gain = 0.;
    for (i, (row, written)) in p.rows.iter().zip(written_rows(p)?).enumerate() {
        if row.sense == "n" || met[i] {
            continue;
        }
        let [low, high] = written.activity(&direction, false)?;
        let holds = if i == defined {
            gain = low.abs().min(high.abs()) / slope.abs();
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
    let most = direction.iter().flatten().fold(0f64, |m, d| m.max(d.abs()));
    Some(gain / most)
}
