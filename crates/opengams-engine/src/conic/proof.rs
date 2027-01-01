//! Independent evidence for the verdicts of a convex model. For any prices
//! of the right sign the Lagrangian bounds the objective from below, and
//! every step here keeps that bound valid in rational arithmetic.
use super::quadratic::{Poly, Reading, hessian};
use super::{Clock, Model};
use crate::algebra::Affine;
use crate::ast::Solve;
use crate::generate::{Column, Problem};
use crate::rational::Q;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::{BTreeMap, BTreeSet};

type Rows = BTreeMap<usize, BTreeMap<usize, Q>>;
type SlackBounds = (Vec<Option<Q>>, Vec<Option<Q>>, Vec<bool>, Vec<bool>);

/// The Lagrangian around a point: its value, gradient and curvature.
struct Expansion {
    value: Q,
    slopes: Vec<Q>,
    curvature: Rows,
    /// Fixed at a bound that the slope presses against.
    pressed: Vec<bool>,
}

fn float(q: &Q) -> Option<f64> {
    q.to_f64().filter(|v| v.is_finite())
}

/// Rows of the gradient of a polynomial at a point.
fn gradient(q: &Poly, x: &[Q], mut term: impl FnMut(usize, Q)) {
    for (&j, c) in &q.linear {
        term(j, c.clone());
    }
    for (&[i, j], c) in &q.quadratic {
        term(i, c * &x[j]);
        term(j, c * &x[i]);
    }
}

impl Model<'_> {
    fn expand(&self, objective: &Poly, x: &[f64], prices: &[f64]) -> Option<Expansion> {
        let weights: Vec<Q> = prices
            .iter()
            .map(|&u| Q::from_float(u))
            .collect::<Option<_>>()?;
        self.expand_q(objective, x, &weights)
    }

    fn expand_q(&self, objective: &Poly, x: &[f64], weights: &[Q]) -> Option<Expansion> {
        let point: Vec<_> = x.iter().map(|&v| Q::from_float(v)).collect::<Option<_>>()?;
        let mut value = Q::zero();
        let mut slopes = vec![Q::zero(); x.len()];
        let mut pairs = BTreeMap::new();
        let one = Q::one();
        let parts = std::iter::once((objective, &one))
            .chain(self.constraints.iter().map(|c| &c.poly).zip(weights));
        for (q, u) in parts {
            if u.is_zero() {
                continue;
            }
            value += u * q.value(x)?;
            gradient(q, &point, |j, g| {
                slopes[j] += u * g;
            });
            for (&pair, c) in &q.quadratic {
                crate::proof::form::accumulate(&mut pairs, pair, u * c)?;
            }
        }
        let near = |x: f64, bound: f64| {
            bound.is_finite() && (x - bound).abs() <= 1e-5 * bound.abs().max(1.)
        };
        let pressed = slopes
            .iter()
            .zip(x)
            .zip(&self.bounds)
            .map(|((g, &x), &(lo, up))| {
                lo == up || g.is_positive() && near(x, lo) || g.is_negative() && near(x, up)
            })
            .collect();
        Some(Expansion {
            value,
            slopes,
            curvature: hessian(&pairs),
            pressed,
        })
    }

    /// Exact rational lower bound from an expansion and curvature step `step`.
    /// Every open-sided column must have exact zero adverse slope in `Q`;
    /// otherwise no valid finite lower bound follows from these multipliers.
    fn bound_from_step(&self, e: &Expansion, x: &[f64], step: &BTreeMap<usize, Q>) -> Option<Q> {
        // d'Hd/2 >= d'Hw - w'Hw/2 holds for every w.
        let mut bound = e.value.clone();
        let mut twice = Q::zero();
        for (j, (g, &(lo, up))) in e.slopes.iter().zip(&self.bounds).enumerate() {
            let mut slope = g.clone();
            if let Some(row) = e.curvature.get(&j) {
                let mut change = Q::zero();
                for (k, h) in row {
                    if let Some(w) = step.get(k) {
                        change += h * w;
                    }
                }
                if let Some(w) = step.get(&j) {
                    twice += w * &change;
                }
                slope += change;
            }
            if slope.is_zero() || lo == up {
                continue;
            }
            let limit = if slope.is_positive() { lo } else { up };
            if limit.is_finite() {
                bound += slope * (Q::from_float(limit)? - Q::from_float(x[j])?);
                continue;
            }
            // A nonzero adverse slope on an infinite side gives -infinity.
            return None;
        }
        Some(bound - twice / Q::from_integer(2.into()))
    }

    /// Exact per-constraint rational price intervals `[p_lo, p_hi]` implied by
    /// non-negativity of inequality multipliers and 1-constraint open-sided slacks.
    fn slack_price_bounds(&self, objective: &Poly, e: &Expansion) -> SlackBounds {
        let (n, m) = (self.bounds.len(), self.constraints.len());
        let (mut count, mut single, mut curved) =
            (vec![0u32; n], vec![usize::MAX; n], vec![false; n]);
        for &[i, j] in objective.quadratic.keys() {
            curved[i] = true;
            curved[j] = true;
        }
        for (idx, c) in self.constraints.iter().enumerate() {
            for &j in c.poly.linear.keys() {
                count[j] = count[j].saturating_add(1);
                if count[j] == 1 {
                    single[j] = idx;
                }
            }
            for &[i, j] in c.poly.quadratic.keys() {
                curved[i] = true;
                curved[j] = true;
                count[i] = count[i].saturating_add(2);
                count[j] = count[j].saturating_add(2);
            }
        }
        let mut p_lo: Vec<Option<Q>> = self
            .constraints
            .iter()
            .map(|c| (!c.equality).then(Q::zero))
            .collect();
        let (mut p_hi, mut clamped, zero) = (vec![None; m], vec![false; n], Q::zero());
        for (j, &(lo, up)) in self.bounds.iter().enumerate() {
            if lo == up
                || (lo.is_finite() && up.is_finite())
                || curved[j]
                || e.curvature.contains_key(&j)
                || count[j] != 1
            {
                continue;
            }
            let i = single[j];
            let Some(a) = self.constraints[i]
                .poly
                .linear
                .get(&j)
                .filter(|a| !a.is_zero())
            else {
                continue;
            };
            let ratio = -(objective.linear.get(&j).unwrap_or(&zero) / a);
            if !crate::proof::form::small(&ratio) {
                continue;
            }
            let tighten = |slot: &mut Option<Q>, hi: bool| match slot {
                Some(cur) if (hi && &ratio < cur) || (!hi && &ratio > cur) => *cur = ratio.clone(),
                None => *slot = Some(ratio.clone()),
                _ => {}
            };
            if up.is_infinite() {
                tighten(
                    if a.is_negative() {
                        &mut p_hi[i]
                    } else {
                        &mut p_lo[i]
                    },
                    a.is_negative(),
                );
            }
            if lo.is_infinite() {
                tighten(
                    if a.is_positive() {
                        &mut p_hi[i]
                    } else {
                        &mut p_lo[i]
                    },
                    a.is_positive(),
                );
            }
            clamped[j] = p_lo[i]
                .as_ref()
                .zip(p_hi[i].as_ref())
                .is_none_or(|(l, h)| l <= h);
        }
        (p_lo, p_hi, curved, clamped)
    }

    /// Exact rational lower bound from `prices_q`, cancelling any remaining
    /// open-side slopes in exact `Q` via curvature steps and active linear rows.
    fn exact_bound(&self, objective: &Poly, x: &[f64], prices_q: &[Q], clock: &Clock) -> Option<Q> {
        let e = self.expand_q(objective, x, prices_q)?;
        let step = e.completion(clock)?;
        self.bound_from_step(&e, x, &step)
            .or_else(|| self.cancel_open_sides_q(objective, x, prices_q, &e, &step, clock))
    }

    /// Cancel nonzero adverse slopes on open-sided columns in exact `Q` using a
    /// small basis of curvature steps `dw` and active linear price adjustments `du`.
    fn cancel_open_sides_q(
        &self,
        objective: &Poly,
        x: &[f64],
        prices_q: &[Q],
        e: &Expansion,
        step: &BTreeMap<usize, Q>,
        clock: &Clock,
    ) -> Option<Q> {
        let mut residual = Vec::with_capacity(self.bounds.len());
        let mut open_bad = BTreeSet::new();
        for (j, (g, &(lo, up))) in e.slopes.iter().zip(&self.bounds).enumerate() {
            let mut slope = g.clone();
            if let Some(row) = e.curvature.get(&j) {
                for (k, h) in row {
                    if let Some(w) = step.get(k) {
                        slope += h * w;
                    }
                }
            }
            if lo != up
                && !slope.is_zero()
                && ((slope.is_positive() && lo.is_infinite())
                    || (slope.is_negative() && up.is_infinite()))
            {
                open_bad.insert(j);
            }
            residual.push(slope);
        }
        const MAX_CANCEL: usize = 1024;
        if open_bad.is_empty() || open_bad.len() > MAX_CANCEL {
            return None;
        }
        let (p_lo, p_hi, curved, clamped) = self.slack_price_bounds(objective, e);
        let mut target_set = open_bad.clone();
        let mut stack: Vec<usize> = open_bad
            .iter()
            .copied()
            .filter(|j| e.curvature.contains_key(j))
            .collect();
        while let Some(j) = stack.pop() {
            for &k in e.curvature.get(&j).into_iter().flat_map(|r| r.keys()) {
                if self.bounds[k].0 != self.bounds[k].1 && target_set.insert(k) {
                    if target_set.len() > MAX_CANCEL {
                        return None;
                    }
                    stack.push(k);
                }
            }
        }
        for (j, &(lo, up)) in self.bounds.iter().enumerate() {
            if lo.is_infinite()
                && up.is_infinite()
                && !curved[j]
                && !e.curvature.contains_key(&j)
                && !clamped[j]
            {
                target_set.insert(j);
                if target_set.len() > MAX_CANCEL {
                    return None;
                }
            }
        }
        let target_cols: Vec<usize> = target_set.into_iter().collect();
        let r = target_cols.len();
        let pos: BTreeMap<_, _> = target_cols
            .iter()
            .enumerate()
            .map(|(p, &j)| (j, p))
            .collect();
        let rhs: Vec<Q> = target_cols.iter().map(|&j| -residual[j].clone()).collect();

        #[derive(Clone, Copy)]
        enum BasisVar {
            Step(usize),
            Price(usize),
        }

        let mut candidates: Vec<(BasisVar, Vec<Q>)> = Vec::new();
        for &j in &target_cols {
            if let Some(row) = e.curvature.get(&j).filter(|_| !e.pressed[j]) {
                let mut col = vec![Q::zero(); r];
                for (&k, h) in row {
                    if let Some(&p) = pos.get(&k) {
                        col[p] = h.clone();
                    }
                }
                if col.iter().any(|v| !v.is_zero()) {
                    candidates.push((BasisVar::Step(j), col));
                }
            }
        }
        let is_infeas = objective.linear.is_empty() && objective.quadratic.is_empty();
        let mut price_cands: Vec<(f64, usize, Vec<Q>)> = Vec::new();
        for (i, c) in self.constraints.iter().enumerate() {
            if !c.poly.quadratic.is_empty()
                || (!c.equality
                    && active(&c.poly, x) != Some(true)
                    && !(is_infeas && prices_q[i].is_positive()))
                || p_lo[i]
                    .as_ref()
                    .zip(p_hi[i].as_ref())
                    .is_some_and(|(l, h)| l > h)
            {
                continue;
            }
            let (mut col, mut touches) = (vec![Q::zero(); r], false);
            for (&j, a) in &c.poly.linear {
                if let Some(&p) = pos.get(&j) {
                    col[p] = a.clone();
                    touches = true;
                }
            }
            if !touches {
                continue;
            }
            let u_f = float(&prices_q[i]).unwrap_or(0.);
            let cap = u_f.abs().max(1.);
            let room = if c.equality {
                f64::INFINITY
            } else {
                let dn = p_lo[i]
                    .as_ref()
                    .and_then(float)
                    .map_or(cap, |l| (u_f - l).clamp(0., cap));
                let up = p_hi[i]
                    .as_ref()
                    .and_then(float)
                    .map_or(cap, |h| (h - u_f).clamp(0., cap));
                dn.min(up)
            };
            price_cands.push((room, i, col));
        }
        price_cands.sort_by(|a, b| b.0.total_cmp(&a.0).then(a.1.cmp(&b.1)));
        candidates.extend(
            price_cands
                .into_iter()
                .map(|(_, i, col)| (BasisVar::Price(i), col)),
        );

        let (mut basis_vars, mut basis_cols, mut reduced) = (
            Vec::with_capacity(r),
            Vec::with_capacity(r),
            Vec::<(usize, Vec<Q>)>::with_capacity(r),
        );
        for (var, col) in candidates {
            if clock.expired() {
                return None;
            }
            let mut v = col.clone();
            let mut ok = true;
            for (piv_row, piv_col) in &reduced {
                let factor = v[*piv_row].clone();
                if !factor.is_zero() {
                    for (entry, pval) in v.iter_mut().zip(piv_col) {
                        *entry -= &factor * pval;
                        ok &= crate::proof::form::small(entry);
                    }
                }
                if !ok {
                    break;
                }
            }
            let Some((piv_row, piv_val)) = ok
                .then(|| v.iter().enumerate().find(|(_, q)| !q.is_zero()))
                .flatten()
            else {
                continue;
            };
            let inv = piv_val.recip();
            if !crate::proof::form::small(&inv)
                || !v.iter_mut().all(|e| {
                    *e *= &inv;
                    crate::proof::form::small(e)
                })
            {
                continue;
            }
            reduced.push((piv_row, v));
            basis_vars.push(var);
            basis_cols.push(col);
            if basis_vars.len() == r {
                break;
            }
        }
        if basis_vars.len() < r {
            return None;
        }
        let z = solve_dense_q(&basis_cols, &rhs, clock)?;
        let (mut new_prices, mut new_step, mut price_changed) =
            (prices_q.to_vec(), step.clone(), false);
        for (var, dz) in basis_vars.into_iter().zip(z) {
            if dz.is_zero() {
                continue;
            }
            match var {
                BasisVar::Step(k) => {
                    let entry = new_step.entry(k).or_insert_with(Q::zero);
                    *entry += dz;
                    if !crate::proof::form::small(entry) {
                        return None;
                    }
                }
                BasisVar::Price(i) => {
                    let next = &new_prices[i] + &dz;
                    if !crate::proof::form::small(&next)
                        || p_lo[i].as_ref().is_some_and(|l| &next < l)
                        || p_hi[i].as_ref().is_some_and(|h| &next > h)
                    {
                        return None;
                    }
                    new_prices[i] = next;
                    price_changed = true;
                }
            }
        }
        if !price_changed {
            return self.bound_from_step(e, x, &new_step);
        }
        let e2 = self.expand_q(objective, x, &new_prices)?;
        for (&j, row) in &e2.curvature {
            if !e2.pressed[j]
                && row.len() == 1
                && !pos.contains_key(&j)
                && let Some(d) = row.get(&j).filter(|d| d.is_positive())
            {
                let w = -(&e2.slopes[j] / d);
                if crate::proof::form::small(&w) {
                    new_step.insert(j, w);
                }
            }
        }
        self.bound_from_step(&e2, x, &new_step)
    }

    /// Exact rational price clamping for 1-constraint open-sided slack columns.
    fn repair_open_sides(&self, objective: &Poly, prices_q: &[Q], e: &Expansion) -> Option<Vec<Q>> {
        let (p_lo, p_hi, _, _) = self.slack_price_bounds(objective, e);
        let (mut out_q, mut changed) = (prices_q.to_vec(), false);
        for i in 0..self.constraints.len() {
            if p_lo[i]
                .as_ref()
                .zip(p_hi[i].as_ref())
                .is_some_and(|(l, h)| l > h)
            {
                continue;
            }
            let cur_f = float(&out_q[i])?;
            let tol = 1e-2 * cur_f.abs().max(1.) + 1e-6;
            if let Some(lo) = &p_lo[i]
                && &out_q[i] < lo
                && (float(lo)? - cur_f).abs() <= tol
            {
                out_q[i] = lo.clone();
                changed = true;
            }
            if let Some(hi) = &p_hi[i]
                && &out_q[i] > hi
                && (float(hi)? - cur_f).abs() <= tol
            {
                out_q[i] = hi.clone();
                changed = true;
            }
        }
        changed.then_some(out_q)
    }

    /// Remove what is left of the gradient by small changes of the prices.
    /// The solver ends with some 1e-10 of it, too much for an open side.
    fn refined(
        &self,
        objective: &Poly,
        x: &[f64],
        prices: &[f64],
        clock: &Clock,
    ) -> Option<Vec<f64>> {
        let e = self.expand(objective, x, prices)?;
        let point: Vec<_> = x.iter().map(|&v| Q::from_float(v)).collect::<Option<_>>()?;
        let free: Vec<_> = (0..x.len()).filter(|&j| !e.pressed[j]).collect();
        let place: BTreeMap<_, _> = free.iter().enumerate().map(|(k, &j)| (j, k)).collect();
        let scale = |j: usize| {
            e.curvature
                .get(&j)
                .and_then(|r| r.get(&j)?.to_f64())
                .filter(|&d| d > 0.)
                .map_or(1., f64::sqrt)
        };
        let mut rest = Vec::with_capacity(free.len());
        for &j in &free {
            rest.push(float(&e.slopes[j])? / scale(j));
        }
        let norm = rest.iter().map(|v| v * v).sum::<f64>().sqrt();
        if norm == 0. || !norm.is_finite() {
            return None;
        }
        rest.iter_mut().for_each(|v| *v /= norm);
        // One direction for every curved column and every active row.
        let mut directions = Vec::new();
        let mut owners = Vec::new();
        for (&j, row) in &e.curvature {
            let direction = row
                .iter()
                .filter_map(|(k, h)| Some((*place.get(k)?, h.to_f64()? / (scale(*k) * scale(j)))))
                .collect::<Vec<_>>();
            directions.push(direction);
            owners.push(None);
        }
        for (i, c) in self.constraints.iter().enumerate() {
            let mut slopes = BTreeMap::<usize, f64>::new();
            gradient(&c.poly, &point, |j, g| {
                if let Some(&k) = place.get(&j) {
                    *slopes.entry(k).or_default() += g.to_f64().unwrap_or(0.) / scale(j);
                }
            });
            let size = slopes.values().map(|v| v * v).sum::<f64>().sqrt();
            if size == 0. || !size.is_finite() {
                continue;
            }
            if !c.equality && !active(&c.poly, x)? {
                continue;
            }
            directions.push(slopes.into_iter().map(|(k, v)| (k, v / size)).collect());
            owners.push(Some((i, size)));
        }
        let limit = crate::auglag::Clock::new(clock.left());
        let (_, factors) = crate::auglag::least_squares(&rest, &directions, &limit)?;
        let mut out = prices.to_vec();
        for (owner, f) in owners.into_iter().zip(factors) {
            let Some((i, size)) = owner else { continue };
            let change = f * norm / size;
            if !change.is_finite() || change.abs() > 1e-2 * prices[i].abs().max(1.) {
                return None;
            }
            out[i] -= change;
            if !self.constraints[i].equality {
                out[i] = out[i].max(0.);
            }
        }
        Some(out)
    }

    /// The best bound that the prices give, before and after refinement.
    /// Returns early once `satisfied` accepts a verified exact rational bound.
    fn best_bound(
        &self,
        objective: &Poly,
        x: &[f64],
        prices: &[f64],
        clock: &Clock,
        satisfied: impl Fn(&Q) -> bool,
    ) -> Option<Q> {
        let prices_q: Vec<Q> = prices
            .iter()
            .map(|&u| Q::from_float(u))
            .collect::<Option<_>>()?;
        let initial = self.expand_q(objective, x, &prices_q)?;
        let step = initial.completion(clock)?;
        let mut best = self
            .bound_from_step(&initial, x, &step)
            .or_else(|| self.cancel_open_sides_q(objective, x, &prices_q, &initial, &step, clock));
        if best.as_ref().is_some_and(&satisfied) {
            return best;
        }
        let mut prices = prices.to_vec();
        if let Some(repaired_q) = self.repair_open_sides(objective, &prices_q, &initial) {
            let next_bound = self.exact_bound(objective, x, &repaired_q, clock);
            if next_bound.as_ref().is_some_and(&satisfied) {
                return next_bound;
            }
            if next_bound > best {
                best = next_bound;
                if let Some(next_f) = repaired_q.iter().map(float).collect::<Option<Vec<_>>>() {
                    prices = next_f;
                }
            }
        }
        for _ in 0..2 {
            let Some(next) = self.refined(objective, x, &prices, clock) else {
                break;
            };
            let Some(next_q) = next
                .iter()
                .map(|&u| Q::from_float(u))
                .collect::<Option<Vec<_>>>()
            else {
                break;
            };
            let candidate = self.exact_bound(objective, x, &next_q, clock);
            if candidate > best {
                best = candidate;
            }
            if best.as_ref().is_some_and(&satisfied) {
                return best;
            }
            prices = next;
        }
        best
    }

    /// Exact rational magnitude of the variable part of the objective at `x`,
    /// ignoring any additive constant. Returns `Ok(None)` for a constant
    /// objective and `Err(())` if any term cannot be bounded rationally.
    fn objective_scale_q(&self, x: &[f64]) -> Result<Option<Q>, ()> {
        if self.objective.linear.is_empty() && self.objective.quadratic.is_empty() {
            return Ok(None);
        }
        let mut scale = Q::zero();
        for (&j, c) in &self.objective.linear {
            if c.is_zero() {
                continue;
            }
            let xj = Q::from_float(x[j].abs().max(1.)).ok_or(())?;
            let term = c.abs() * xj;
            if term > scale {
                scale = term;
            }
        }
        for (&[i, j], c) in &self.objective.quadratic {
            if c.is_zero() {
                continue;
            }
            let xi = Q::from_float(x[i].abs().max(1.)).ok_or(())?;
            let xj = Q::from_float(x[j].abs().max(1.)).ok_or(())?;
            let term = c.abs() * xi * xj;
            if term > scale {
                scale = term;
            }
        }
        Ok((!scale.is_zero()).then_some(scale))
    }

    /// Why the point is not a proven optimum. The model is convex, so its
    /// value and a bound close to it settle the matter.
    pub(super) fn refuted(
        &self,
        x: &[f64],
        prices: &[f64],
        s: &Solve,
        clock: &Clock,
    ) -> Option<String> {
        match self.improves(s, clock) {
            Some(false) => {}
            Some(true) => return Some("the objective improves without limit".into()),
            None => return Some("the check for an unlimited objective was inconclusive".into()),
        }
        let value = self.sign * x[0];
        let Some(mut size_q) = Q::from_float(value.abs().max(1.)) else {
            return Some("the objective scale cannot be represented rationally".into());
        };
        let mut tiny_unit_q = Q::one();
        let mut tiny_unit = 1.0_f64;
        let Ok(var_scale_opt) = self.objective_scale_q(x) else {
            return Some("the objective scale cannot be represented rationally".into());
        };
        if let Some(var_scale_q) = var_scale_opt {
            let var_f = var_scale_q.to_f64();
            if !var_f.is_some_and(f64::is_normal) {
                return Some("the objective scale cannot be represented in floating point".into());
            }
            let detected_q = match crate::auglag::ObjectiveScale::detect(self.p, x) {
                crate::auglag::ObjectiveUnits::Plateau => {
                    return Some("the objective is too flat to confirm the point".into());
                }
                crate::auglag::ObjectiveUnits::Small(unit) => {
                    let Some(q) = Q::from_float(1. / unit.factor).filter(|q| q.is_positive())
                    else {
                        return Some("the objective scale cannot be represented rationally".into());
                    };
                    q
                }
                crate::auglag::ObjectiveUnits::Ordinary => Q::one(),
            };
            let small_q = if var_scale_q < detected_q {
                var_scale_q
            } else {
                detected_q
            };
            if small_q < Q::one() {
                tiny_unit = small_q.to_f64().unwrap_or(0.);
                tiny_unit_q = small_q.clone();
                size_q = small_q;
            }
        }
        let q_frac = |num: i64, den: i64| Q::from_integer(num.into()) / Q::from_integer(den.into());
        let given_optca = self.p.options.get("optca").copied();
        let absolute_q = match given_optca {
            None => q_frac(1, 1_000_000_000) * &tiny_unit_q,
            Some(v) if v <= 1e-9 => {
                let Some(vq) = Q::from_float(v.max(0.)) else {
                    return Some("the tolerance cannot be represented rationally".into());
                };
                vq * &tiny_unit_q
            }
            Some(v) => {
                let Some(vq) = Q::from_float(v) else {
                    return Some("the tolerance cannot be represented rationally".into());
                };
                vq
            }
        };
        let relative = self
            .p
            .options
            .get("optcr")
            .copied()
            .map_or(1e-6, |v| v.max(0.));
        let allowed_q = if absolute_q.is_zero() && relative == 0. {
            q_frac(1, 100_000_000) * &size_q
        } else {
            let Some(rq) = Q::from_float(relative.max(1e-5)) else {
                return Some("the tolerance cannot be represented rationally".into());
            };
            let rel_q = rq * &size_q;
            if absolute_q > rel_q {
                absolute_q
            } else {
                rel_q
            }
        };
        let allowed = allowed_q.to_f64().unwrap_or(0.);
        // Strip the additive constant and evaluate the candidate objective
        // rationally so a large constant cannot mask a tiny optimality gap,
        // and compare directly in `Q` to avoid f64 underflow.
        let shifted = Poly {
            constant: Q::zero(),
            linear: self.objective.linear.clone(),
            quadratic: self.objective.quadratic.clone(),
        };
        let Some(value_q) = shifted.value(x) else {
            return Some("the objective value cannot be evaluated rationally".into());
        };
        let ok = |b: &Q| (&value_q - b).abs() <= allowed_q;
        // Without a defining row the objective is a column of the model.
        let bound = self.best_bound(&shifted, x, prices, clock, ok);
        let gap_q = bound.map(|b| &value_q - b);
        let can_cut =
            tiny_unit >= 1e-6 && allowed > 0. && value.abs() * f64::EPSILON <= 1e-3 * allowed;
        if gap_q.as_ref().is_some_and(|g| g.abs() <= allowed_q)
            || (can_cut
                && gap_q.as_ref().is_none_or(Signed::is_positive)
                && self.unbeaten(x, allowed, s, clock) == Some(true))
        {
            return None;
        }
        Some(match gap_q {
            Some(g) => match g.to_f64().filter(|v| *v != 0. && v.is_finite()) {
                Some(gf) => {
                    format!("the gap of {gf:.3e} to the bound exceeds the tolerance {allowed:.3e}")
                }
                None => "the exact rational gap to the bound exceeds the tolerance".into(),
            },
            None => "the prices give no bound of the objective".into(),
        })
    }

    /// Whether the model has no feasible point.
    pub(super) fn empty(&self, prices: &[f64], s: &Solve, clock: &Clock) -> bool {
        self.infeasible(prices, clock) || self.excluded(s, clock) == Some(true)
    }

    /// Prices whose combination of the rows stays positive everywhere
    /// within the bounds leave no feasible point.
    fn infeasible(&self, prices: &[f64], clock: &Clock) -> bool {
        let largest = prices.iter().fold(0f64, |a, b| a.max(b.abs()));
        if largest == 0. || !largest.is_finite() {
            return false;
        }
        let prices: Vec<_> = prices.iter().map(|u| u / largest).collect();
        let nothing = Poly::default();
        let start: Vec<_> = self
            .bounds
            .iter()
            .map(|&(lo, up)| 0f64.max(lo).min(up))
            .collect();
        // The bound is best around the lowest point within the bounds.
        let Some(x) = self
            .expand(&nothing, &start, &prices)
            .and_then(|e| e.lowest(start, &self.bounds, clock))
        else {
            return false;
        };
        // The rows may be violated by the tolerance of a solution.
        let slack: f64 = prices.iter().map(|u| u.abs()).sum::<f64>() * 1e-6;
        self.best_bound(&nothing, &x, &prices, clock, |b| {
            b.to_f64().is_some_and(|v| v > slack)
        })
        .and_then(|b| b.to_f64())
        .is_some_and(|b| b > slack)
    }

    /// Whether the point satisfies the rows exactly as written. Floats
    /// cannot tell for numbers beyond their last digit.
    pub(super) fn satisfied(&self, x: &[f64]) -> bool {
        let row = |c: &super::Constraint| {
            let mut slopes = c.poly.linear.clone();
            for (&[i, j], q) in &c.poly.quadratic {
                *slopes.entry(i).or_default() += q * Q::from_float(x[j])?;
                *slopes.entry(j).or_default() += q * Q::from_float(x[i])?;
            }
            let norm = slopes
                .values()
                .map(|q| q.to_f64().map(f64::abs))
                .try_fold(0., |a, b| Some(b?.max(a)))?;
            let value = c.poly.value(x)?.to_f64()?;
            let value = if c.equality { value.abs() } else { value };
            Some(value <= 1e-6 * norm.min(1.))
        };
        self.reading == Reading::Exact
            && self.p.cols.iter().zip(x).all(|(v, &x)| v.lo <= x && x <= v.up)
            // A free row could be undefined at the point.
            && self.p.rows.iter().all(|r| r.sense != "n")
            && self.constraints.iter().all(|c| row(c) == Some(true))
    }

    pub(super) fn holds(&self, x: &[f64], s: &Solve) -> bool {
        matches!(crate::nonlinear::as_written(self.p, s, x), Ok(true))
    }

    /// Whether the objective of a convex model falls along a direction that
    /// no row and no bound ever stops. These directions form a cone, so a
    /// linear model finds one.
    pub(super) fn improves(&self, s: &Solve, clock: &Clock) -> Option<bool> {
        let n = self.bounds.len();
        let mut can_down: Vec<_> = self.bounds.iter().map(|&(lo, _)| !lo.is_finite()).collect();
        let mut can_up: Vec<_> = self.bounds.iter().map(|&(_, up)| !up.is_finite()).collect();
        let mut equal: Vec<BTreeMap<usize, Q>> = Vec::new();
        let mut below: Vec<BTreeMap<usize, Q>> = Vec::new();
        equal.extend(hessian(&self.objective.quadratic).into_values());
        for c in &self.constraints {
            equal.extend(hessian(&c.poly.quadratic).into_values());
            if c.equality {
                equal.push(c.poly.linear.clone());
            } else {
                below.push(c.poly.linear.clone());
            }
        }
        // Exact sign propagation on the recession cone: a single-column row
        // or a row whose nonzero terms all share one sign forces its columns.
        let one_sign = |row: &BTreeMap<usize, Q>, down: &[bool], up: &[bool], nonneg: bool| {
            !row.is_empty()
                && row.iter().all(|(&j, c)| {
                    if c.is_positive() == nonneg {
                        !down[j]
                    } else {
                        !up[j]
                    }
                })
        };
        loop {
            let mut changed = false;
            equal.retain_mut(|row| {
                row.retain(|&j, c| (can_down[j] || can_up[j]) && !c.is_zero());
                if row.len() == 1
                    || one_sign(row, &can_down, &can_up, true)
                    || one_sign(row, &can_down, &can_up, false)
                {
                    for &j in row.keys() {
                        can_down[j] = false;
                        can_up[j] = false;
                    }
                    changed = true;
                    return false;
                }
                row.len() > 1
            });
            below.retain_mut(|row| {
                row.retain(|&j, c| (can_down[j] || can_up[j]) && !c.is_zero());
                if row.len() == 1 {
                    let (&j, c) = row.iter().next().unwrap();
                    let slot = if c.is_positive() {
                        &mut can_up[j]
                    } else {
                        &mut can_down[j]
                    };
                    changed |= std::mem::replace(slot, false);
                    return false;
                }
                if one_sign(row, &can_down, &can_up, true) {
                    for &j in row.keys() {
                        can_down[j] = false;
                        can_up[j] = false;
                    }
                    changed = true;
                    return false;
                }
                !row.is_empty()
            });
            if !changed {
                break;
            }
        }
        let mut cost = self.objective.linear.clone();
        cost.retain(|&j, c| (can_down[j] || can_up[j]) && !c.is_zero());
        if cost.is_empty() || one_sign(&cost, &can_down, &can_up, true) {
            return Some(false);
        }
        equal.sort();
        equal.dedup();
        // Remove exactly what the equalities say about the slopes. A tiny
        // slope beside large ones would vanish in the linear model.
        let used: BTreeSet<_> = equal.iter().flat_map(|r| r.keys()).collect();
        if used.len() <= 200 && equal.len() <= 200 {
            let mut pivots: Vec<(usize, BTreeMap<usize, Q>)> = Vec::new();
            for row in &equal {
                let mut row = row.clone();
                for (j, pivot) in &pivots {
                    eliminate(&mut row, *j, pivot)?;
                }
                let Some((&j, a)) = row.iter().next() else {
                    continue;
                };
                let factor = a.recip();
                row.values_mut().for_each(|c| *c *= &factor);
                pivots.push((j, row));
            }
            for (j, pivot) in &pivots {
                eliminate(&mut cost, *j, pivot)?;
                for row in &mut below {
                    eliminate(row, *j, pivot)?;
                }
            }
            below.retain(|row| !row.is_empty());
            // Rows that depend on each other would contradict each other
            // once their coefficients are rounded.
            equal = pivots.into_iter().map(|(_, row)| row).collect();
        }
        if cost.is_empty() || one_sign(&cost, &can_down, &can_up, true) {
            return Some(false);
        }
        self.direction(&cost, &equal, &below, &can_down, &can_up, n, s, clock)
    }

    #[allow(clippy::too_many_arguments)]
    fn direction(
        &self,
        cost: &BTreeMap<usize, Q>,
        equal: &[BTreeMap<usize, Q>],
        below: &[BTreeMap<usize, Q>],
        can_down: &[bool],
        can_up: &[bool],
        n: usize,
        s: &Solve,
        clock: &Clock,
    ) -> Option<bool> {
        // Column 0 of the search is its objective, column j+1 the step.
        let column = |lo, up| Column {
            lo,
            up,
            ..Column::default()
        };
        let mut trial = Problem {
            cols: vec![column(f64::NEG_INFINITY, f64::INFINITY)],
            ..Problem::default()
        };
        for (&down, &up) in can_down.iter().zip(can_up) {
            trial.cols.push(column(
                if down { -1. } else { 0. },
                if up { 1. } else { 0. },
            ));
        }
        let template = self.p.rows.first()?;
        let line = |row: &BTreeMap<usize, Q>| {
            let size = largest(row);
            let mut out = Affine::default();
            for (&j, c) in row {
                out = out.add(Affine::column(j + 1).scaled((c / &size).to_f64()?), false);
            }
            Some(out)
        };
        let defining = line(cost)?.add(Affine::column(0).scaled(-1.), false);
        trial.rows.push(template.replaced("e", defining));
        for (rows, sense) in [(equal, "e"), (below, "l")] {
            for row in rows {
                trial.rows.push(template.replaced(sense, line(row)?));
            }
        }
        for (name, value) in [("reslim", clock.left().min(20.)), ("optcr", 0.)] {
            trial.options.insert(name.into(), value);
        }
        let search = Solve {
            kind: "lp".into(),
            maximize: false,
            ..s.clone()
        };
        let found = crate::linear::solve(&trial, &search, "auto").ok()?;
        if found.model_status != 1 || found.primal.len() != n + 1 {
            return None;
        }
        if found.objective? >= 0. {
            return Some(false);
        }
        // Judge the direction by the exact coefficients. What it gains must
        // exceed what the rounding of the search could have made up.
        let step: Vec<_> = found.primal[1..]
            .iter()
            .zip(&trial.cols[1..])
            .map(|(&d, v)| Q::from_float(d.clamp(v.lo, v.up)))
            .collect::<Option<_>>()?;
        let along = |row: &BTreeMap<usize, Q>| {
            let sum = row
                .iter()
                .fold(Q::zero(), |sum, (&j, c)| sum + c * &step[j]);
            (sum / largest(row)).to_f64()
        };
        let mut wrong = 0f64;
        for row in equal {
            wrong = wrong.max(along(row)?.abs());
        }
        for row in below {
            wrong = wrong.max(along(row)?);
        }
        let gain = -along(cost)?;
        Some(gain > 0. && (wrong == 0. || gain > (100. * wrong).max(1e-12)))
    }
}

/// Solve a small exact rational linear system `B * z = rhs` where `cols[c]` is
/// column `c` of `B` (`r x r`). Returns `None` if singular, bit sizes grow, or
/// the clock expires.
fn solve_dense_q(cols: &[Vec<Q>], rhs: &[Q], clock: &Clock) -> Option<Vec<Q>> {
    let r = rhs.len();
    let mut a: Vec<Vec<Q>> = (0..r)
        .map(|row| cols.iter().map(|c| c[row].clone()).collect())
        .collect();
    let mut b = rhs.to_vec();
    let keep = |q: &Q| crate::proof::form::small(q).then_some(());
    for k in 0..r {
        if clock.expired() {
            return None;
        }
        let piv = (k..r).find(|&i| !a[i][k].is_zero())?;
        a.swap(k, piv);
        b.swap(k, piv);
        let (head, tail) = a.split_at_mut(k + 1);
        let pivot_row = &head[k];
        let pivot = &pivot_row[k];
        let bk = b[k].clone();
        for (row, bi) in tail.iter_mut().zip(&mut b[(k + 1)..]) {
            if row[k].is_zero() {
                continue;
            }
            let f = &row[k] / pivot;
            keep(&f)?;
            for (cell, pv) in row[(k + 1)..].iter_mut().zip(&pivot_row[(k + 1)..]) {
                *cell -= &f * pv;
                keep(cell)?;
            }
            *bi -= &f * &bk;
            keep(bi)?;
        }
    }
    let mut z = vec![Q::zero(); r];
    for i in (0..r).rev() {
        if clock.expired() {
            return None;
        }
        let mut sum = b[i].clone();
        for j in (i + 1)..r {
            if !a[i][j].is_zero() && !z[j].is_zero() {
                sum -= &a[i][j] * &z[j];
                keep(&sum)?;
            }
        }
        z[i] = &sum / &a[i][i];
        keep(&z[i])?;
    }
    Some(z)
}

fn largest(row: &BTreeMap<usize, Q>) -> Q {
    row.values().map(|c| c.abs()).max().unwrap_or_else(Q::one)
}

/// Subtract the multiple of a normed row that removes its first column.
fn eliminate(row: &mut BTreeMap<usize, Q>, j: usize, pivot: &BTreeMap<usize, Q>) -> Option<()> {
    if let Some(factor) = row.get(&j).cloned() {
        for (&k, c) in pivot {
            crate::proof::form::accumulate(row, k, -(&factor * c))?;
        }
    }
    Some(())
}

fn active(q: &Poly, x: &[f64]) -> Option<bool> {
    let at = |j: usize| x.get(j).copied();
    let mut size = q.constant.to_f64()?.abs().max(1.);
    let mut linear = 0.;
    for (&j, c) in &q.linear {
        linear += (c.to_f64()? * at(j)?).abs();
    }
    let mut curved = 0.;
    for (&[i, j], c) in &q.quadratic {
        curved += (c.to_f64()? * at(i)? * at(j)?).abs();
    }
    size = size.max(linear).max(curved);
    Some(q.value(x)?.to_f64()?.abs() <= 1e-6 * size)
}

impl Expansion {
    /// Move one curved column after another to its best value.
    fn lowest(&self, mut x: Vec<f64>, bounds: &[(f64, f64)], clock: &Clock) -> Option<Vec<f64>> {
        let mut slopes = self.slopes.iter().map(float).collect::<Option<Vec<_>>>()?;
        let mut rows = Vec::new();
        for (&j, row) in &self.curvature {
            let row = row
                .iter()
                .map(|(&k, h)| Some((k, float(h)?)))
                .collect::<Option<Vec<_>>>()?;
            let own = row.iter().find(|e| e.0 == j).map_or(0., |e| e.1);
            if own > 0. {
                rows.push((j, own, row));
            }
        }
        for _ in 0..200 {
            let mut largest = 0f64;
            for (j, own, row) in &rows {
                let (lo, up) = bounds[*j];
                let to = (x[*j] - slopes[*j] / own).max(lo).min(up);
                let step = to - x[*j];
                if step == 0. || !step.is_finite() {
                    continue;
                }
                x[*j] = to;
                largest = largest.max(step.abs() / to.abs().max(1.));
                for &(k, h) in row {
                    slopes[k] += h * step;
                }
            }
            if largest <= 1e-14 || clock.left() == 0. {
                break;
            }
        }
        Some(x)
    }

    /// Solve Hw = -g for the curved columns that are not pressed against a
    /// bound: diagonal entries exactly in rational arithmetic, coupled blocks
    /// by preconditioned conjugate gradients.
    fn completion(&self, clock: &Clock) -> Option<BTreeMap<usize, Q>> {
        let mut out = BTreeMap::new();
        let mut coupled = Vec::new();
        for (&j, row) in &self.curvature {
            if self.pressed[j] {
                continue;
            }
            let Some(d) = row.get(&j).filter(|d| d.is_positive()) else {
                continue;
            };
            if row.len() == 1 {
                if !self.slopes[j].is_zero() {
                    let w = -(&self.slopes[j] / d);
                    if crate::proof::form::small(&w) {
                        out.insert(j, w);
                        continue;
                    }
                } else {
                    continue;
                }
            }
            coupled.push((j, d.to_f64()?.sqrt()));
        }
        if coupled.is_empty() {
            return Some(out);
        }
        let place: BTreeMap<_, _> = coupled.iter().enumerate().map(|(k, e)| (e.0, k)).collect();
        let mut rhs = Vec::with_capacity(coupled.len());
        let mut rows = Vec::with_capacity(coupled.len());
        for &(j, scale) in &coupled {
            rhs.push(-float(&self.slopes[j])? / scale);
            let mut row = Vec::new();
            for (k, h) in &self.curvature[&j] {
                if let Some(&at) = place.get(k) {
                    row.push((at, h.to_f64()? / scale / coupled[at].1));
                }
            }
            rows.push(row);
        }
        let w = conjugate(&rows, &rhs, clock)?;
        for (&(j, scale), w) in coupled.iter().zip(w) {
            if w != 0. {
                out.insert(j, Q::from_float(w / scale)?);
            }
        }
        Some(out)
    }
}

/// Conjugate gradients for a semidefinite matrix with a unit diagonal. The
/// residual is computed again a few times to reach full precision.
fn conjugate(rows: &[Vec<(usize, f64)>], rhs: &[f64], clock: &Clock) -> Option<Vec<f64>> {
    let times = |x: &[f64]| -> Vec<f64> {
        rows.iter()
            .map(|row| row.iter().map(|&(j, a)| a * x[j]).sum())
            .collect()
    };
    let dot = |a: &[f64], b: &[f64]| a.iter().zip(b).map(|(a, b)| a * b).sum::<f64>();
    let mut x = vec![0.; rhs.len()];
    for _ in 0..3 {
        let mut r: Vec<_> = rhs.iter().zip(times(&x)).map(|(b, a)| b - a).collect();
        let first = dot(&r, &r);
        let mut size = first;
        let mut d = r.clone();
        for _ in 0..2 * rhs.len() + 10 {
            if size <= 1e-30 * first || size == 0. {
                break;
            }
            if clock.left() == 0. {
                return None;
            }
            let image = times(&d);
            let curve = dot(&d, &image);
            if curve <= 0. || !curve.is_finite() {
                break;
            }
            let step = size / curve;
            for ((x, r), (d, a)) in x.iter_mut().zip(&mut r).zip(d.iter().zip(&image)) {
                *x += step * d;
                *r -= step * a;
            }
            let last = size;
            size = dot(&r, &r);
            for (d, r) in d.iter_mut().zip(&r) {
                *d = r + size / last * *d;
            }
        }
    }
    x.iter().all(|v| v.is_finite()).then_some(x)
}
