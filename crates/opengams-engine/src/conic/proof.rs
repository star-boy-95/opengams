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

/// The Lagrangian around a point: its value, gradient and curvature.
struct Expansion {
    value: Q,
    slopes: Vec<Q>,
    /// The sizes of the terms that the slopes were summed from.
    sizes: Vec<f64>,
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
        let point: Vec<_> = x.iter().map(|&v| Q::from_float(v)).collect::<Option<_>>()?;
        let mut value = Q::zero();
        let mut slopes = vec![Q::zero(); x.len()];
        let mut sizes = vec![0f64; x.len()];
        let mut pairs = BTreeMap::new();
        let one = Q::one();
        let weights = prices.iter().map(|&u| Q::from_float(u));
        let weights = weights.collect::<Option<Vec<_>>>()?;
        let parts = std::iter::once((objective, &one))
            .chain(self.constraints.iter().map(|c| &c.poly).zip(&weights));
        for (q, u) in parts {
            if u.is_zero() {
                continue;
            }
            value += u * q.value(x)?;
            gradient(q, &point, |j, g| {
                let g = u * g;
                sizes[j] += g.to_f64().map_or(f64::INFINITY, f64::abs);
                slopes[j] += g;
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
            sizes,
            curvature: hessian(&pairs),
            pressed,
        })
    }

    /// A lower bound of the objective over all feasible points.
    fn bound(&self, objective: &Poly, x: &[f64], prices: &[f64], clock: &Clock) -> Option<Q> {
        let e = self.expand(objective, x, prices)?;
        self.bound_from(&e, x, clock)
    }

    fn bound_from(&self, e: &Expansion, x: &[f64], clock: &Clock) -> Option<Q> {
        // d'Hd/2 >= d'Hw - w'Hw/2 holds for every w. The best one cancels
        // the slopes that no bound can hold.
        let step = e.completion(clock)?;
        let mut bound = e.value.clone();
        let mut twice = Q::zero();
        for (j, (g, &(lo, up))) in e.slopes.iter().zip(&self.bounds).enumerate() {
            let mut slope = g.clone();
            let mut size = 0.;
            if let Some(row) = e.curvature.get(&j) {
                let mut change = Q::zero();
                for (k, h) in row {
                    if let Some(w) = step.get(k) {
                        let part = h * w;
                        size += part.to_f64()?.abs();
                        change += part;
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
            // On an open side only the rounding of the prices may be left,
            // and even that is charged over a wide range.
            let left = slope.to_f64()?.abs();
            if left > (1e-12 * (size + g.to_f64()?.abs())).max(1e-14 * e.sizes[j]) {
                return None;
            }
            bound -= slope.abs() * Q::from_integer(1_000_000_000.into());
        }
        Some(bound - twice / Q::from_integer(2.into()))
    }

    /// Fast dual-feasible price repair for open-sided linear columns.
    /// First clamps prices for 1-constraint slack columns (e.g. delta(i) >= 0)
    /// so their slope points to the finite bound in exact rational arithmetic,
    /// then projects any remaining open-side uncurved columns via a small dense
    /// normal system over constraints with interior price room.
    fn repair_open_sides(
        &self,
        objective: &Poly,
        x: &[f64],
        prices: &[f64],
        e: &Expansion,
    ) -> Option<Vec<f64>> {
        let n = self.bounds.len();
        let m = self.constraints.len();
        // Count how many constraints reference each column (linearly or quadratically).
        // Track the unique constraint index when count == 1 and the occurrence is linear.
        let mut count = vec![0u32; n];
        let mut single = vec![usize::MAX; n];
        let mut curved_col = vec![false; n];
        for &[i, j] in objective.quadratic.keys() {
            curved_col[i] = true;
            curved_col[j] = true;
        }
        for (idx, c) in self.constraints.iter().enumerate() {
            for &j in c.poly.linear.keys() {
                count[j] = count[j].saturating_add(1);
                if count[j] == 1 {
                    single[j] = idx;
                }
            }
            for &[i, j] in c.poly.quadratic.keys() {
                curved_col[i] = true;
                curved_col[j] = true;
                count[i] = count[i].saturating_add(2);
                count[j] = count[j].saturating_add(2);
            }
        }
        let mut p_lo: Vec<f64> = self
            .constraints
            .iter()
            .map(|c| if c.equality { f64::NEG_INFINITY } else { 0. })
            .collect();
        let mut p_hi = vec![f64::INFINITY; m];
        let mut clamped_col = vec![false; n];
        let zero = Q::zero();
        for (j, &(lo, up)) in self.bounds.iter().enumerate() {
            if lo == up
                || (lo.is_finite() && up.is_finite())
                || curved_col[j]
                || e.curvature.contains_key(&j)
                || count[j] != 1
            {
                continue;
            }
            let i = single[j];
            let Some(a) = self.constraints[i].poly.linear.get(&j) else {
                continue;
            };
            if a.is_zero() {
                continue;
            }
            let c_j = objective.linear.get(&j).unwrap_or(&zero);
            let ratio = -(c_j / a);
            let Some(r_f64) = float(&ratio) else {
                continue;
            };
            let rounded_down = |v: f64| {
                if Q::from_float(v).is_some_and(|q| q > ratio) {
                    v.next_down()
                } else {
                    v
                }
            };
            let rounded_up = |v: f64| {
                if Q::from_float(v).is_some_and(|q| q < ratio) {
                    v.next_up()
                } else {
                    v
                }
            };
            let mut bounded = false;
            if up.is_infinite() {
                if a.is_negative() {
                    p_hi[i] = p_hi[i].min(rounded_down(r_f64));
                    bounded = true;
                } else {
                    p_lo[i] = p_lo[i].max(rounded_up(r_f64));
                    bounded = true;
                }
            }
            if lo.is_infinite() {
                if a.is_positive() {
                    p_hi[i] = p_hi[i].min(rounded_down(r_f64));
                    bounded = true;
                } else {
                    p_lo[i] = p_lo[i].max(rounded_up(r_f64));
                    bounded = true;
                }
            }
            if bounded && p_lo[i] <= p_hi[i] {
                clamped_col[j] = true;
            }
        }
        let mut out = prices.to_vec();
        let mut changed = false;
        for i in 0..m {
            if p_lo[i] <= p_hi[i] {
                let target = out[i].clamp(p_lo[i], p_hi[i]);
                if target != out[i] && (target - out[i]).abs() <= 1e-2 * out[i].abs().max(1.) + 1e-6
                {
                    out[i] = target;
                    changed = true;
                }
            }
        }
        // Collect remaining uncurved columns with at least one infinite bound.
        let open_cols: Vec<usize> = (0..n)
            .filter(|&j| {
                let (lo, up) = self.bounds[j];
                lo != up
                    && (lo.is_infinite() || up.is_infinite())
                    && !curved_col[j]
                    && !e.curvature.contains_key(&j)
                    && !clamped_col[j]
            })
            .collect();
        if !open_cols.is_empty() && open_cols.len() <= 64 {
            let k = open_cols.len();
            let pos: BTreeMap<usize, usize> =
                open_cols.iter().enumerate().map(|(p, &j)| (j, p)).collect();
            // Gather constraints that touch any column in open_cols.
            type TouchingRow = (usize, Vec<(usize, Q, f64)>);
            let mut touching: Vec<TouchingRow> = Vec::new();
            for (i, c) in self.constraints.iter().enumerate() {
                if !c.poly.quadratic.is_empty() {
                    continue;
                }
                let mut entries = Vec::new();
                for (&j, a) in &c.poly.linear {
                    if let Some(&p) = pos.get(&j)
                        && let Some(af) = float(a)
                    {
                        entries.push((p, a.clone(), af));
                    }
                }
                if !entries.is_empty() {
                    touching.push((i, entries));
                }
            }
            for _ in 0..4 {
                let mut slopes = vec![Q::zero(); k];
                let mut sizes = vec![0f64; k];
                for (p, &j) in open_cols.iter().enumerate() {
                    if let Some(c) = objective.linear.get(&j) {
                        sizes[p] += c.to_f64().map_or(f64::INFINITY, f64::abs);
                        slopes[p] += c;
                    }
                }
                for (i, entries) in &touching {
                    let u = Q::from_float(out[*i])?;
                    if u.is_zero() {
                        continue;
                    }
                    for (p, a, _) in entries {
                        let term = &u * a;
                        sizes[*p] += term.to_f64().map_or(f64::INFINITY, f64::abs);
                        slopes[*p] += term;
                    }
                }
                // Identify which open_cols currently violate an open side.
                let mut active_u = Vec::new();
                let mut rhs = Vec::new();
                for (p, &j) in open_cols.iter().enumerate() {
                    let (lo, up) = self.bounds[j];
                    let g = float(&slopes[p])?;
                    let bad = (g > 0. && lo.is_infinite()) || (g < 0. && up.is_infinite());
                    let both_open = lo.is_infinite() && up.is_infinite();
                    if (bad || both_open) && g.abs() > 1e-15 * sizes[p].max(1.) {
                        active_u.push(p);
                        rhs.push(g);
                    }
                }
                if active_u.is_empty() {
                    break;
                }
                let r = active_u.len();
                let mut u_map = vec![usize::MAX; k];
                for (idx, &p) in active_u.iter().enumerate() {
                    u_map[p] = idx;
                }
                let mut gram = vec![0.; r * r];
                type Mover = (usize, f64, Vec<(usize, f64)>);
                let mut movers: Vec<Mover> = Vec::new();
                for (i, entries) in &touching {
                    let c = &self.constraints[*i];
                    if !c.equality && active(&c.poly, x) != Some(true) {
                        continue;
                    }
                    if p_lo[*i] > p_hi[*i] {
                        continue;
                    }
                    let cap = out[*i].abs().max(1.);
                    let down = (out[*i] - p_lo[*i]).max(0.).min(cap);
                    let up_room = (p_hi[*i] - out[*i]).max(0.).min(cap);
                    let w = down.min(up_room);
                    if w <= 1e-12 * cap {
                        continue;
                    }
                    let row: Vec<(usize, f64)> = entries
                        .iter()
                        .filter_map(|&(p, _, af)| {
                            let idx = u_map[p];
                            (idx != usize::MAX).then_some((idx, af))
                        })
                        .collect();
                    if row.is_empty() {
                        continue;
                    }
                    for &(a_idx, av) in &row {
                        for &(b_idx, bv) in &row {
                            gram[a_idx * r + b_idx] += w * av * bv;
                        }
                    }
                    movers.push((*i, w, row));
                }
                let Some(mu) = solve_dense(gram, rhs, r) else {
                    break;
                };
                let mut step_changed = false;
                for (i, w, row) in movers {
                    let delta: f64 = w * row.iter().map(|&(idx, av)| av * mu[idx]).sum::<f64>();
                    if !delta.is_finite() || delta.abs() > 1e-2 * out[i].abs().max(1.) + 1e-6 {
                        return None;
                    }
                    let next = (out[i] - delta).clamp(p_lo[i], p_hi[i]);
                    if next != out[i] {
                        out[i] = next;
                        step_changed = true;
                        changed = true;
                    }
                }
                if !step_changed {
                    break;
                }
            }
        }
        changed.then_some(out)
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
    /// Returns early once `satisfied` accepts a verified rational bound.
    fn best_bound(
        &self,
        objective: &Poly,
        x: &[f64],
        prices: &[f64],
        clock: &Clock,
        satisfied: impl Fn(&Q) -> bool,
    ) -> Option<Q> {
        let initial = self.expand(objective, x, prices)?;
        let mut best = self.bound_from(&initial, x, clock);
        if best.as_ref().is_some_and(&satisfied) {
            return best;
        }
        let mut prices = prices.to_vec();
        if let Some(repaired) = self.repair_open_sides(objective, x, &prices, &initial) {
            let next_bound = self.bound(objective, x, &repaired, clock);
            if next_bound.as_ref().is_some_and(&satisfied) {
                return next_bound;
            }
            if next_bound > best {
                best = next_bound;
                prices = repaired;
            }
        }
        for _ in 0..2 {
            let Some(next) = self.refined(objective, x, &prices, clock) else {
                break;
            };
            let candidate = self.bound(objective, x, &next, clock);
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

    /// Magnitude of the variable part of the objective at `x`, ignoring any
    /// additive constant. Returns None for a constant objective.
    fn objective_scale(&self, x: &[f64]) -> Option<f64> {
        if self.objective.linear.is_empty() && self.objective.quadratic.is_empty() {
            return None;
        }
        let mut scale = 0f64;
        for (&j, c) in &self.objective.linear {
            if let Some(v) = float(c) {
                scale = scale.max(v.abs() * x[j].abs().max(1.));
            }
        }
        for (&[i, j], c) in &self.objective.quadratic {
            if let Some(v) = float(c) {
                scale = scale.max(v.abs() * x[i].abs().max(1.) * x[j].abs().max(1.));
            }
        }
        Some(scale)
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
        let mut size = value.abs().max(1.);
        let mut tiny_unit = 1.0_f64;
        if let Some(var_scale) = self.objective_scale(x) {
            let detected = match crate::auglag::ObjectiveScale::detect(self.p, x) {
                crate::auglag::ObjectiveUnits::Plateau => {
                    return Some("the objective is too flat to confirm the point".into());
                }
                crate::auglag::ObjectiveUnits::Small(unit) => 1. / unit.factor,
                crate::auglag::ObjectiveUnits::Ordinary => 1.,
            };
            let small = var_scale.min(detected);
            if small < 1. {
                tiny_unit = small;
                size = small;
            }
        }
        let given_optca = self.p.options.get("optca").copied();
        let absolute = given_optca.map_or(1e-9 * tiny_unit, |v| v.max(0.));
        let relative = self
            .p
            .options
            .get("optcr")
            .copied()
            .map_or(1e-6, |v| v.max(0.));
        let allowed = if absolute == 0. && relative == 0. {
            1e-8 * size
        } else {
            absolute.max(relative.max(1e-5) * size)
        };
        let value_q = Q::from_float(value);
        let ok = |b: &Q| {
            value_q
                .as_ref()
                .and_then(|v| (v - b).to_f64())
                .is_some_and(|g| g.abs() <= allowed)
        };
        // Without a defining row the objective is a column of the model.
        let bound = self.best_bound(&self.objective, x, prices, clock, ok);
        let gap = bound.and_then(|b| (Q::from_float(value)? - b).to_f64());
        if gap.is_some_and(|gap| gap.abs() <= allowed)
            || gap.is_none_or(|gap| gap > 0.) && self.unbeaten(x, allowed, s, clock) == Some(true)
        {
            return None;
        }
        Some(match gap {
            Some(gap) => {
                format!("the gap of {gap:.3e} to the bound exceeds the tolerance {allowed:.3e}")
            }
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
        loop {
            let mut changed = false;
            equal.retain_mut(|row| {
                row.retain(|&j, c| (can_down[j] || can_up[j]) && !c.is_zero());
                if row.len() == 1 {
                    let j = *row.keys().next().unwrap_or(&0);
                    can_down[j] = false;
                    can_up[j] = false;
                    changed = true;
                    return false;
                }
                if !row.is_empty() {
                    let all_nonneg = row.iter().all(|(&j, c)| {
                        if c.is_positive() {
                            !can_down[j]
                        } else {
                            !can_up[j]
                        }
                    });
                    let all_nonpos = row.iter().all(|(&j, c)| {
                        if c.is_positive() {
                            !can_up[j]
                        } else {
                            !can_down[j]
                        }
                    });
                    if all_nonneg || all_nonpos {
                        for &j in row.keys() {
                            can_down[j] = false;
                            can_up[j] = false;
                        }
                        changed = true;
                        return false;
                    }
                }
                row.len() > 1
            });
            below.retain_mut(|row| {
                row.retain(|&j, c| (can_down[j] || can_up[j]) && !c.is_zero());
                if row.len() == 1 {
                    let (&j, c) = row.iter().next().unwrap();
                    if c.is_positive() && can_up[j] {
                        can_up[j] = false;
                        changed = true;
                    } else if c.is_negative() && can_down[j] {
                        can_down[j] = false;
                        changed = true;
                    }
                    return false;
                }
                if !row.is_empty()
                    && row.iter().all(|(&j, c)| {
                        if c.is_positive() {
                            !can_down[j]
                        } else {
                            !can_up[j]
                        }
                    })
                {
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
        // If every cost term is non-negative over the recession cone bounds,
        // no improving direction exists.
        if cost.iter().all(|(&j, c)| {
            if c.is_positive() {
                !can_down[j]
            } else {
                !can_up[j]
            }
        }) {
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
        if cost.is_empty()
            || cost.iter().all(|(&j, c)| {
                if c.is_positive() {
                    !can_down[j]
                } else {
                    !can_up[j]
                }
            })
        {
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

/// Solve a small symmetric positive-semidefinite dense linear system A x = b
/// by Gaussian elimination with partial pivoting.
fn solve_dense(mut a: Vec<f64>, mut b: Vec<f64>, n: usize) -> Option<Vec<f64>> {
    if n == 0 {
        return Some(Vec::new());
    }
    let scale = (0..n).map(|i| a[i * n + i].abs()).fold(0f64, f64::max);
    if !scale.is_finite() || scale == 0. {
        return None;
    }
    let cutoff = 1e-14 * scale;
    for k in 0..n {
        let mut pivot_row = k;
        let mut best = a[k * n + k].abs();
        for i in (k + 1)..n {
            let v = a[i * n + k].abs();
            if v > best {
                best = v;
                pivot_row = i;
            }
        }
        if !best.is_finite() || best <= cutoff {
            return None;
        }
        if pivot_row != k {
            for j in k..n {
                a.swap(k * n + j, pivot_row * n + j);
            }
            b.swap(k, pivot_row);
        }
        let pivot = a[k * n + k];
        for i in (k + 1)..n {
            let factor = a[i * n + k] / pivot;
            if factor != 0. {
                for j in (k + 1)..n {
                    a[i * n + j] -= factor * a[k * n + j];
                }
                b[i] -= factor * b[k];
            }
        }
    }
    let mut x = vec![0.; n];
    for i in (0..n).rev() {
        let mut sum = b[i];
        for j in (i + 1)..n {
            sum -= a[i * n + j] * x[j];
        }
        let v = sum / a[i * n + i];
        if !v.is_finite() {
            return None;
        }
        x[i] = v;
    }
    Some(x)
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

    /// Solve Hw = -g approximately for the curved columns that are not
    /// pressed against a bound, one coupled block at a time.
    fn completion(&self, clock: &Clock) -> Option<BTreeMap<usize, Q>> {
        let curved: Vec<_> = self
            .curvature
            .iter()
            .filter(|(j, row)| !self.pressed[**j] && row.get(j).is_some_and(|d| d.is_positive()))
            .map(|(&j, row)| Some((j, row.get(&j)?.to_f64()?.sqrt())))
            .collect::<Option<_>>()?;
        let place: BTreeMap<_, _> = curved.iter().enumerate().map(|(k, e)| (e.0, k)).collect();
        let mut rhs = Vec::with_capacity(curved.len());
        let mut rows = Vec::with_capacity(curved.len());
        for &(j, scale) in &curved {
            rhs.push(-float(&self.slopes[j])? / scale);
            let mut row = Vec::new();
            for (k, h) in &self.curvature[&j] {
                if let Some(&at) = place.get(k) {
                    row.push((at, h.to_f64()? / scale / curved[at].1));
                }
            }
            rows.push(row);
        }
        let w = conjugate(&rows, &rhs, clock)?;
        curved
            .iter()
            .zip(w)
            .filter(|(_, w)| *w != 0.)
            .map(|(&(j, scale), w)| Some((j, Q::from_float(w / scale)?)))
            .collect()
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
