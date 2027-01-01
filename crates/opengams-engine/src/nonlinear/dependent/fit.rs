//! If a fit starts exactly at the observations, the derivative of the
//! squared error is zero. Farther away, its defining row can dwarf every
//! other equation. Search once without the free objective column and row.
//! Verification still uses the entire original graph.
use super::super::{LOCAL_STEPS, optimize};
use super::{Candidate, Evaluate, Part, Problem, Solution, Solve, System, following, ipopt};
use crate::IpoptTolerances;
use crate::algebra::{Step, suffix};
use crate::arithmetic::Op;
use crate::auglag::{ObjectiveScale, ObjectiveUnits};
use crate::clock::Instant;

/// z - f(x) = 0. With z held at zero, minus this row is the cost.
pub(super) struct Loss {
    pub(super) row: usize,
    rows: usize,
    slots: usize,
    gradient: Vec<(usize, usize)>,
}

impl Loss {
    pub(super) fn value(&self, x: &[f64], eval: &mut dyn Evaluate) -> Option<f64> {
        let mut rows = vec![0.; self.rows];
        eval.constraints(x, &mut rows).then(|| -rows[self.row])
    }

    pub(super) fn gradient(&self, x: &[f64], out: &mut [f64], eval: &mut dyn Evaluate) -> bool {
        let mut slopes = vec![0.; self.slots];
        if !eval.jacobian(x, &mut slopes) {
            return false;
        }
        for &(k, j) in &self.gradient {
            out[j] -= slopes[k];
        }
        true
    }

    pub(super) fn restore(&self, c: &mut Candidate, eval: &mut dyn Evaluate) {
        c.primal[0] = 0.;
        let Some(cost) = self.value(&c.primal, eval) else {
            // Keep the iteration count even on an undefined last iterate.
            c.status = -13;
            return;
        };
        c.primal[0] = cost;
        c.lower_dual[0] = 0.;
        c.upper_dual[0] = 0.;
        // Stationarity in the original free z requires 1 + lambda = 0.
        c.multipliers[self.row] = -1.;
    }
}

fn prepare(p: &Problem, system: &System, start: &[f64]) -> Option<(usize, Vec<f64>)> {
    let model = &system.problem;
    if model.objective != Some((0, 1.)) || model.lower[0].is_finite() || model.upper[0].is_finite()
    {
        return None;
    }
    let mut homes = model.jacobian.iter().filter(|pos| pos[1] == 0);
    let home = homes.next()?[0] as usize;
    let r = &p.rows[home];
    if homes.next().is_some() || r.affine.is_some() {
        return None;
    }
    let [Step::Column(0), rhs @ .., Step::Binary(Op::Sub)] = r.folded.as_slice() else {
        return None;
    };
    if suffix(rhs)?.len() != rhs.len() || rhs.iter().any(|t| matches!(t, Step::Column(0))) {
        return None;
    }
    // A nonlinear loss over linear balances already has a separate
    // search for dependent equations. Keep its solution and prices.
    if p.rows
        .iter()
        .enumerate()
        .all(|(i, row)| i == home || row.affine.is_some())
    {
        return None;
    }
    let at = r.evaluate(start)?;
    if at.gradient.iter().any(|(&j, &v)| j != 0 && v != 0.) {
        return None;
    }
    // Keep the observations and the sole unknown of each row that
    // otherwise contains only observations.
    // Start the other parameters at zero and positive factors at one.
    let mut data = vec![false; start.len()];
    let mut rows = vec![Vec::new(); p.rows.len()];
    for &[i, j] in &model.jacobian {
        rows[i as usize].push(j as usize);
        data[j as usize] |= i as usize == home;
    }
    let mut keep = data.clone();
    for row in rows {
        let mut unknown = row.into_iter().filter(|&j| !data[j]);
        if let Some(j) = unknown.next()
            && unknown.next().is_none()
        {
            keep[j] = true;
        }
    }
    let mut x = start.to_vec();
    for (j, v) in x.iter_mut().enumerate() {
        let (lo, up) = (model.lower[j], model.upper[j]);
        if !keep[j] && lo <= up {
            *v = if lo.is_finite() && up.is_finite() {
                lo.midpoint(up)
            } else if lo >= 0. {
                lo.max(1.)
            } else {
                0f64.min(up)
            };
        }
    }
    x[0] = 0.;
    Some((home, x))
}

/// Replace only an unconfirmed result. Charge every step even if the
/// trial fails. The ordinary solver has already used its original start.
pub(in super::super) fn retry(
    p: &Problem,
    s: &Solve,
    targets: Option<IpoptTolerances>,
    started: Instant,
    result: &mut Solution,
) {
    if !p.left_out.is_empty() || p.rows.iter().any(|r| r.sense != "e") {
        return;
    }
    let Ok(mut trial) = System::new(p, s) else {
        return;
    };
    trial.started = started;
    if trial.limit.iterations.saturating_sub(result.iterations) < 3 * LOCAL_STEPS
        || trial.remaining() == 0.
    {
        return;
    }
    let start = p.cols.iter().map(|c| c.initial).collect::<Vec<_>>();
    let Some((home, x)) = prepare(p, &trial, &start) else {
        return;
    };
    let Ok(skip) = following(p, s, trial.remaining(), true, true) else {
        return;
    };
    if skip.is_empty() || trial.remaining() == 0. {
        return;
    }
    // Omit the suspected dependencies only in IPOPT. Even a row
    // whose derivative vanishes here can exclude the returned point.
    let model = &trial.problem;
    let rows: Vec<_> = (0..p.rows.len())
        .filter(|&i| i != home && !skip.contains(&i))
        .collect();
    let mut part = Part::keeping(model, rows);
    part.loss = Some(Loss {
        row: home,
        rows: p.rows.len(),
        slots: model.jacobian.len(),
        gradient: model
            .jacobian
            .iter()
            .enumerate()
            .filter_map(|(k, &[i, j])| (i as usize == home && j != 0).then_some((k, j as usize)))
            .collect(),
    });
    let inner = &mut part.problem;
    if inner.jacobian.is_empty() {
        return;
    }
    inner.lower[0] = 0.;
    inner.upper[0] = 0.;
    inner.objective = None;
    // Keep the cost in the same units on every start, including when
    // the initial errors and hence their derivatives are large.
    inner.settings.push((
        c"nlp_scaling_method".into(),
        ipopt::Setting::Text(c"none".into()),
    ));
    trial.part = Some(part);
    if let Some(targets) = targets {
        trial.limit.tol = targets.tol;
        trial.limit.constr_viol_tol = targets.constr_viol_tol;
    }
    // One search and two nearby starts share the remaining user budget.
    trial.limit.iterations = 3 * LOCAL_STEPS;
    let found = optimize(&mut trial, p, s, &x, false);
    result.iterations = result.iterations.saturating_add(trial.iterations);
    // A scaled objective would need a further independent solve in other
    // units. Do not promote the direct trial in that case.
    if let Ok(mut found) = found
        && found.model_status == 2
        && !trial.disputed
        && matches!(
            ObjectiveScale::detect(p, &found.primal),
            ObjectiveUnits::Ordinary
        )
    {
        found.iterations = result.iterations;
        *result = found;
    }
}
