//! Correct small allocations and price errors in the original units. The
//! penalty solver's prediction of an improvement is never a certificate.
use super::units::{Retry, Scale, Sizes, large_units};
use super::{Clock, Model, Solution, TOL, empty, stationarity::all_slopes, sum, verify};
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::residual::ulp;

/// Refine what IPOPT found, with the budget its search has left. A small
/// model keeps its verdict unless a check in the original units
/// contradicts it. A refused point needs a second solver to agree.
pub(crate) fn refine(
    p: &crate::generate::Problem,
    solve: &Solve,
    first: Solution,
    seconds: f64,
) -> Result<Solution> {
    let clock = Clock {
        started: std::time::Instant::now(),
        seconds,
    };
    let limit = p.options.get("iterlim").copied().unwrap_or(100_000.) as i32;
    if first.iterations >= limit || clock.expired() {
        return Ok(first);
    }
    Model::new(p, solve.maximize).refine(first, &clock, limit, solve)
}

struct Refinement<'a> {
    model: &'a Model<'a>,
    clock: &'a Clock,
    limit: i32,
    used: i32,
    solve: &'a Solve,
    /// The point came from IPOPT, which also solves the scaled model.
    ipopt: bool,
}

impl Refinement<'_> {
    fn remaining(&self) -> i32 {
        if self.clock.expired() {
            0
        } else {
            (self.limit - self.used).max(0)
        }
    }

    /// Satisfy bounds and then short affine balances first. Pin each
    /// corrected coordinate so later rows cannot undo the correction.
    fn restore(&self, point: &[f64]) -> Vec<f64> {
        let p = self.model.p;
        let mut x = point
            .iter()
            .zip(&p.cols)
            .map(|(&a, v)| a.max(v.lo).min(v.up))
            .collect::<Vec<_>>();
        let mut pinned = p.cols.iter().map(|v| v.lo == v.up).collect::<Vec<_>>();
        let mut rows = self
            .model
            .constraints
            .iter()
            .filter_map(|c| Some((c, c.row.affine.as_ref()?)))
            .collect::<Vec<_>>();
        rows.sort_by_key(|(c, a)| (a.terms.len(), c.index));
        for (c, a) in rows {
            let error = sum(std::iter::once(-c.row.rhs).chain(a.ordered().map(|(j, g)| g * x[j])));
            if !c.equality() && c.sign * error < 0. {
                continue;
            }
            let mut terms = a.ordered().collect::<Vec<_>>();
            terms.sort_by(|a, b| b.1.abs().total_cmp(&a.1.abs()));
            for (j, g) in terms {
                if pinned[j] || g == 0. {
                    continue;
                }
                let v = &p.cols[j];
                let corrected = x[j] - error / g;
                if corrected.is_finite() && v.lo <= corrected && corrected <= v.up {
                    x[j] = corrected;
                    pinned[j] = true;
                    break;
                }
            }
        }
        x
    }

    /// Search along a scalar interval or a two-variable linear balance.
    /// Bracket the first zero of the directional derivative by doubling
    /// the step, then bisect without crossing an endpoint of the face.
    fn along_line(&mut self, x: &mut [f64]) -> Option<()> {
        let m = self.model;
        let free = &m.bounds.free;
        if !(1..=2).contains(&free.len()) || m.constraints.iter().any(|c| c.row.affine.is_none()) {
            return Some(());
        }
        let i = free[0];
        let mut d = vec![(i, 1.)];
        if let [_, j] = free.as_slice() {
            let Some((c, a)) = m.constraints.iter().find_map(|c| {
                let a = c.row.affine.as_ref()?;
                (a.terms.get(&i).is_some_and(|&v| v != 0.)
                    && a.terms.get(j).is_some_and(|&v| v != 0.))
                .then_some((c, a))
            }) else {
                return Some(());
            };
            d.push((*j, -a.terms[&i] / a.terms[j]));
            x[*j] -= c.row.evaluate(x)?.value / a.terms[j];
        }
        let (mut lo, mut hi) = (f64::NEG_INFINITY, f64::INFINITY);
        for &(j, v) in &d {
            if !v.is_finite() || v == 0. {
                return None;
            }
            let col = &m.p.cols[j];
            let a = (col.lo - x[j]) / v;
            let b = (col.up - x[j]) / v;
            lo = lo.max(a.min(b));
            hi = hi.min(a.max(b));
        }
        for c in &m.constraints {
            let a = c.row.affine.as_ref()?;
            let change = sum(d
                .iter()
                .map(|(j, v)| a.terms.get(j).copied().unwrap_or(0.) * v));
            if change == 0. {
                continue;
            }
            let bound = -c.row.evaluate(x)?.value / change;
            if c.equality() || c.sign * change > 0. {
                hi = hi.min(bound);
            }
            if c.equality() || c.sign * change < 0. {
                lo = lo.max(bound);
            }
        }
        if lo > hi {
            return Some(());
        }
        let start = x.to_vec();
        let objective = &m.p.rows[m.obj.row?];
        let slope = |x: &mut [f64], t: f64| {
            if self.clock.expired() || !t.is_finite() {
                return None;
            }
            for &(j, v) in &d {
                x[j] = start[j] + t * v;
            }
            let grad = all_slopes(objective, x)?;
            let g = -m.sign
                * sum(d
                    .iter()
                    .map(|(j, a)| grad.get(j).copied().unwrap_or(0.) * a))
                / m.obj.coefficient;
            g.is_finite().then_some(g)
        };
        let mut t = 0f64.max(lo).min(hi);
        let g = slope(x, t)?;
        let mut end = if g > 0. { lo } else { hi };
        if g == 0. || t == end {
            return Some(());
        }
        let unit = if x[i] == 0. { 1. } else { x[i].abs() };
        let mut delta = (1e-6 * unit).copysign(end - t);
        let mut bracketed = false;
        while self.used < self.limit {
            let test = if bracketed {
                (t + end) * 0.5
            } else {
                (t + delta).max(lo).min(hi)
            };
            if bracketed && (test == t || test == end || (t - end).abs() <= ulp(x[i])) {
                return Some(());
            }
            let h = slope(x, test)?;
            self.used += 1;
            if h == 0. || test == end && (h > 0.) == (g > 0.) {
                return Some(());
            }
            if (h > 0.) != (g > 0.) {
                end = test;
                bracketed = true;
            } else {
                t = test;
                delta *= 2.;
            }
        }
        if !bracketed {
            x.copy_from_slice(&start);
        }
        Some(())
    }

    /// Use a second solver call solely to propose a point. Every test in
    /// candidate() is repeated in the original coordinates and units.
    fn retry(&mut self, start: &[f64], mut sizes: Sizes) -> Option<Vec<f64>> {
        let left = self.remaining();
        if left == 0 {
            return None;
        }
        let m = self.model;
        let linear = !self.ipopt && m.p.rows.iter().all(|r| r.affine.is_some());
        if !linear && sizes.is_empty() {
            sizes = large_units(m.p, start);
        }
        let mut retry = Retry::new(m, start, sizes, Scale::Start)?;
        let solution = if linear {
            self.clock.limit(&mut retry.p, left)?;
            crate::linear::solve(&retry.p, self.solve, "simplex").ok()?
        } else if self.ipopt {
            self.clock.limit(&mut retry.p, left.min(3000))?;
            crate::nonlinear::search(&retry.p, self.solve, false).ok()?
        } else {
            let mut scaled = retry.solver(m)?;
            let out = scaled.run(self.clock, left)?;
            scaled.finish(out, self.clock, self.solve.line).ok()?
        };
        self.used = self.used.saturating_add(solution.iterations);
        if solution.primal.is_empty()
            || !matches!(solution.model_status, 1 | 2 | 7)
            || !matches!(solution.solve_status, 1 | 4)
            || self.remaining() == 0
        {
            return None;
        }
        retry.restore(solution.primal)
    }

    fn candidate(
        &mut self,
        first: &Solution,
        point: &[f64],
        need_improvement: bool,
    ) -> Option<Solution> {
        if self.remaining() == 0 {
            return None;
        }
        let m = self.model;
        let row = m.obj.row?;
        let mut x = self.restore(point);
        let mut trial = x.clone();
        self.along_line(&mut trial)?;
        if x != trial
            && (!m.improves(&trial, &x, 1e-9)?
                || m.constraints.iter().any(|c| {
                    c.row.evaluate(&x).is_none_or(|a| {
                        if c.equality() {
                            a.value != 0.
                        } else {
                            c.sign * a.value > 0.
                        }
                    })
                }))
        {
            x = trial;
        }
        x[0] = 0.;
        x[0] = -m.p.rows[row].evaluate(&x)?.value / m.obj.coefficient;
        if first.model_status == 2 {
            if !m.admissible(&first.primal, &mut x)? {
                return None;
            }
        } else {
            let mut origin = m.p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
            if m.admissible(&x, &mut origin) == Some(true) && m.improves(&x, &origin, TOL)? {
                return None;
            }
        }
        if !verify::supports(m.p, &x) {
            return None;
        }
        let prices = m.fit_prices(&x, self.clock, first.model_status != 2)?;
        if !verify::unchanged(m.p, &x, true, self.solve.line).ok()?
            || m.balance_error(&x, &prices.duals)? > 0.
            || m.nearby(&x, self.clock).is_some()
            || self.clock.expired()
        {
            return None;
        }
        if need_improvement
            && !m.improves(&first.primal, &x, 1e-9)?
            && m.balance_error(&first.primal, &prices.duals)? == 0.
        {
            return None;
        }
        let levels =
            m.p.rows
                .iter()
                .map(|r| {
                    let level = r.evaluate(&x)?.value + r.rhs;
                    level.is_finite().then_some(level)
                })
                .collect::<Option<Vec<_>>>()?;
        Some(Solution {
            objective: Some(x[0]),
            primal: x,
            duals: prices.duals,
            reduced: prices.reduced,
            levels,
            solver: first.solver.clone(),
            ..empty(2, 1, self.used)
        })
    }
}

/// A slope can still have a direction when a rounded objective value
/// has stopped changing. Use only a bounded one-dimensional line search
/// here. A new point must improve the objective in the original units
/// and pass the price, curvature and feasibility tests at that point.
pub(crate) fn escape_plateau(
    p: &crate::generate::Problem,
    solve: &Solve,
    first: &Solution,
    seconds: f64,
    limit: i32,
) -> Option<Solution> {
    let clock = Clock {
        started: std::time::Instant::now(),
        seconds,
    };
    let model = Model::new(p, solve.maximize);
    if first.model_status != 2 || model.bounds.free.len() != 1 || !model.constraints.is_empty() {
        return None;
    }
    let mut search = Refinement {
        model: &model,
        clock: &clock,
        limit,
        used: first.iterations,
        solve,
        ipopt: first.solver == "ipopt",
    };
    let mut candidate = search.candidate(first, &first.primal, true)?;
    if !model.improves(&first.primal, &candidate.primal, 1e-9)?
        || !model.box_curvature(&candidate.primal, &clock, solve.line)?
        || clock.expired()
    {
        return None;
    }
    candidate.message = "Locally optimal after refinement in original units".into();
    Some(candidate)
}

impl Model<'_> {
    pub(super) fn refine(
        &self,
        mut first: Solution,
        clock: &Clock,
        limit: i32,
        solve: &Solve,
    ) -> Result<Solution> {
        let accepted = first.model_status == 2;
        if !matches!(first.model_status, 2 | 5 | 6 | 7 | 12)
            || first.duals.len() != self.p.rows.len()
            || !matches!(first.solve_status, 1 | 4)
            || first.primal.is_empty()
            || !accepted && !super::smooth(self.p)
            || self.obj.row.is_none_or(|i| {
                self.p.rows[i].affine.as_ref().is_some_and(|a| {
                    a.terms
                        .keys()
                        .all(|&j| j == 0 || self.p.cols[j].lo == self.p.cols[j].up)
                })
            })
            || first.primal.len() > 16
            || self.p.rows.len() > 500
        {
            return Ok(first);
        }
        let mut search = Refinement {
            model: self,
            clock,
            limit,
            used: first.iterations,
            solve,
            ipopt: first.solver == "ipopt",
        };
        let x = &first.primal;
        let unknown = || Diagnostic::gap(solve.line, "cannot check auglag balance errors");
        let cost = if accepted {
            self.balance_error(x, &first.duals).ok_or_else(unknown)?
        } else {
            0.
        };
        let restart = if cost == 0. {
            self.nearby(x, clock)
        } else {
            None
        };
        let sizes = self.balance_units(x, &first.duals).ok_or_else(unknown)?;
        if accepted && cost == 0. && restart.is_none() && sizes.is_empty() {
            return Ok(first);
        }
        let material = accepted
            && if let Some(y) = &restart {
                self.improves(x, y, TOL).ok_or_else(unknown)?
            } else {
                cost > TOL * self.centered_value(x).ok_or_else(unknown)?.abs().max(1.)
            };
        let checked = |done| {
            if accepted {
                Some(done)
            } else {
                self.confirm(done, clock, limit, solve)
            }
        };
        let point = restart.as_deref().unwrap_or(x);
        if matches!(first.model_status, 2 | 7)
            && let Some(done) = search.candidate(&first, point, accepted && cost == 0.)
        {
            return Ok(checked(done).unwrap_or(first));
        }
        let origin = self.p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        if accepted && let (Some(row), Some(y)) = (self.obj.row, &restart) {
            // A flat start can yield a reflected descent with different
            // signs at a corner. Price both before attempting a retry.
            let mut opposite = origin
                .iter()
                .zip(y)
                .map(|(a, b)| 2. * a - b)
                .collect::<Vec<_>>();
            if all_slopes(&self.p.rows[row], &origin)
                .is_some_and(|g| g.iter().all(|(&j, &a)| j == 0 || a == 0.))
                && self.admissible(x, &mut opposite) == Some(true)
                && self.improves(x, &opposite, 1e-9) == Some(true)
                && let Some(done) = search.candidate(&first, &opposite, true)
            {
                return Ok(done);
            }
        }
        let start = restart
            .as_deref()
            .unwrap_or(if sizes.is_empty() { x } else { &origin });
        if let Some(y) = search.retry(start, sizes)
            && let Some(done) = search.candidate(&first, &y, accepted && cost == 0.)
        {
            return Ok(checked(done).unwrap_or(first));
        }
        // A failed correction is not grounds to discard a verified
        // incumbent unless there was a material priced error or gain.
        if material {
            first.model_status = 7;
            first.solve_status = if clock.expired() { 3 } else { 4 };
        }
        Ok(first)
    }
}
