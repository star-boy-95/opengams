//! Rational optimality certificates for linear programs. The feasibility
//! check in the parent module uses the actual binary inputs. The separate
//! optimality check interprets each input as its shortest round-trip decimal,
//! as in the reference linear backends. Solver floats only suggest a basis.
mod cost;
mod dual;
mod enclosed;
mod near;
mod projection;
mod source;
mod tight;
mod vertex;
pub(crate) use enclosed::{Program, Row as WrittenRow};
pub(crate) use source::{
    cancel_copies, confirms as confirms_source, irrational, limits, project, relaxation, target,
    written_rows,
};
pub(crate) use tight::agree;

use super::decimal;
use super::{Exact, Q, rational, small, violates};
use crate::clock::Instant;
use crate::generate::Problem;
use crate::results::Solution;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};

type Line = BTreeMap<usize, Q>;

fn late(until: Option<Instant>) -> bool {
    until.is_some_and(|t| Instant::now() >= t)
}

/// Find one exact solution using sparse elimination. Missing unknowns are
/// zero. A fill or precision budget stops proof attempts on pathological
/// matrices. No partial result may be used as a certificate.
pub(crate) fn solve(equations: Vec<(Line, Q)>) -> Option<Line> {
    eliminate(equations, false, None)
}

/// Nothing found after `until`. A single elimination can take long.
fn eliminate(mut equations: Vec<(Line, Q)>, first: bool, until: Option<Instant>) -> Option<Line> {
    let mut users = BTreeMap::<usize, BTreeSet<usize>>::new();
    let mut queue = BinaryHeap::new();
    let mut work = 0usize;
    for (i, (row, _)) in equations.iter().enumerate() {
        for &j in row.keys() {
            users.entry(j).or_default().insert(i);
        }
        queue.push(Reverse((row.len(), i)));
    }
    let mut pivots = Vec::new();
    let mut used = vec![false; equations.len()];
    while let Some(Reverse((count, i))) = queue.pop() {
        if used[i] || count != equations[i].0.len() {
            continue;
        }
        if late(until) {
            return None;
        }
        used[i] = true;
        let (mut row, mut rhs) = std::mem::take(&mut equations[i]);
        if row.is_empty() {
            if !rhs.is_zero() {
                return None;
            }
            continue;
        }
        let pivot = if first {
            *row.first_key_value()?.0
        } else {
            *row.keys()
                .min_by_key(|j| users.get(j).map_or(0, |s| s.len()))?
        };
        for j in row.keys() {
            users.get_mut(j)?.remove(&i);
        }
        let scale = row.remove(&pivot)?;
        if scale.is_zero() {
            return None;
        }
        rhs /= &scale;
        if !small(&rhs) {
            return None;
        }
        for a in row.values_mut() {
            *a /= &scale;
            if !small(a) {
                return None;
            }
        }
        for k in users.remove(&pivot)? {
            work = work.saturating_add(1 + row.len());
            if work > 1_000_000 {
                return None;
            }
            let (target, value) = &mut equations[k];
            let factor = target.remove(&pivot)?;
            *value -= &factor * &rhs;
            if !small(value) {
                return None;
            }
            for (&j, a) in &row {
                let b = target.entry(j).or_default();
                *b -= &factor * a;
                if !small(b) {
                    return None;
                }
                if b.is_zero() {
                    target.remove(&j);
                    users.get_mut(&j)?.remove(&k);
                } else {
                    users.get_mut(&j)?.insert(k);
                }
            }
            queue.push(Reverse((target.len(), k)));
        }
        pivots.push((pivot, row, rhs));
    }
    let mut result = Line::new();
    for (j, row, mut value) in pivots.into_iter().rev() {
        for (k, a) in row {
            if let Some(v) = result.get(&k) {
                value -= a * v;
                if !small(&value) {
                    return None;
                }
            }
        }
        if !value.is_zero() {
            result.insert(j, value);
        }
    }
    Some(result)
}

#[derive(Clone, Debug, Default)]
struct Range {
    lower: Option<Q>,
    upper: Option<Q>,
    integer: bool,
}
impl Range {
    fn end(&self, upper: bool) -> Option<&Q> {
        if upper {
            self.upper.as_ref()
        } else {
            self.lower.as_ref()
        }
    }
    fn fixed(&self) -> bool {
        self.lower.is_some() && self.lower == self.upper
    }
    fn contains(&self, x: &Q) -> bool {
        self.lower.as_ref().is_none_or(|v| v <= x)
            && self.upper.as_ref().is_none_or(|v| v >= x)
            && (!self.integer || x.is_integer())
    }
    fn restrict(&mut self, upper: bool, x: Q) -> bool {
        if !small(&x) {
            return false;
        }
        let x = if !self.integer {
            x
        } else if upper {
            x.floor()
        } else {
            x.ceil()
        };
        let end = if upper {
            &mut self.upper
        } else {
            &mut self.lower
        };
        if end
            .as_ref()
            .is_none_or(|v| if upper { x < *v } else { x > *v })
        {
            *end = Some(x);
            true
        } else {
            false
        }
    }
    fn empty(&self) -> bool {
        self.lower
            .as_ref()
            .zip(self.upper.as_ref())
            .is_some_and(|(lo, up)| lo > up)
    }
}

struct Cut {
    sense: &'static str,
    form: Exact,
}

impl Cut {
    fn value(&self, point: &[Q]) -> Option<Q> {
        self.form.value(|j| point.get(j).cloned())
    }

    /// A price or a small residual relative to a term suggests a tight
    /// row. This is only a basis choice. Every row must hold exactly
    /// after elimination, including those without a price.
    fn binding(&self, x: &[Q], residual: &Q, price: Option<&f64>, guess: bool) -> bool {
        if let Some(d) = price {
            return *d != 0.;
        }
        if !guess {
            return false;
        }
        let scaled = residual.abs() * Q::from_integer(100_000_000.into());
        scaled <= self.form.offset.abs()
            || self
                .form
                .coefficients
                .iter()
                .any(|(&j, a)| x.get(j).is_some_and(|v| scaled <= (v * a).abs()))
    }

    /// The range of the other terms bounds a single column. Compute the
    /// common sum once, retaining at most one missing (infinite) endpoint.
    fn propagate(
        &self,
        limits: &mut [Range],
        ge: bool,
        mut notify: impl FnMut(usize),
    ) -> Option<bool> {
        let mut sum = self.form.offset.clone();
        let mut missing = None;
        for (&j, a) in &self.form.coefficients {
            if let Some(v) = limits.get(j)?.end(a.is_positive() == ge) {
                if v.is_zero() {
                    continue;
                }
                sum += v * a;
                if !small(&sum) {
                    return Some(false);
                }
            } else if missing.replace(j).is_some() {
                return Some(false);
            }
        }
        if missing.is_none()
            && if ge {
                sum.is_negative()
            } else {
                sum.is_positive()
            }
        {
            return None;
        }
        let mut changed = false;
        for (&j, a) in &self.form.coefficients {
            if missing.is_some_and(|k| k != j) {
                continue;
            }
            let col = limits.get_mut(j)?;
            // A finite common extremum already satisfies this side.
            // A fixed term cannot improve it or be tightened by it.
            if col.fixed() {
                continue;
            }
            let upper = a.is_positive() != ge;
            let rest = if let Some(end) = col.end(!upper).filter(|v| !v.is_zero()) {
                a * end - &sum
            } else {
                -&sum
            };
            if col.restrict(upper, rest / a) {
                notify(j);
                changed = true;
            }
            if col.empty() {
                return None;
            }
        }
        Some(changed)
    }
}

pub(crate) fn strict_gap(p: &Problem) -> bool {
    p.options.get("optca").is_some_and(|&a| a < 1e-9)
        || p.options.get("optcr").is_some_and(|&r| r < 1e-6)
}

/// Same cutoff as the reference for an independent built-in search.
pub(crate) fn small_problem(p: &Problem) -> bool {
    p.cols.len() <= 250 && (p.rows.len() <= 250 || p.cols.len() <= 50 && p.rows.len() <= 1000)
}

/// The greatest common divisor of two fractions.
fn divisor(a: &Q, b: &Q) -> Option<Q> {
    let (mut a, mut b) = (a.abs(), b.abs());
    while !b.is_zero() {
        let rest = &a - (&a / &b).floor() * &b;
        a = std::mem::replace(&mut b, rest);
        if !small(&a) {
            return None;
        }
    }
    Some(a)
}

enum IntegerVerdict {
    Optimal,
    Open(Option<Q>),
}

pub struct Certificate {
    rows: Vec<Cut>,
    bounds: Vec<Range>,
    sign: Q,
    strict: bool,
    tolerance: Q,
    /// How far a point within the feasibility tolerance may undercut the
    /// proven bound, relative to the size of the objective.
    excess: Q,
    /// From `cost_unit` or `tiny_cost`. None for the fixed unit of one.
    unit: Option<f64>,
    small_problem: bool,
}

/// The largest coefficient of the objective per unit of its value, if one
/// equation alone defines it, and at most one. An interior point is never
/// exactly optimal, so a proof of it has to measure the gap in this unit.
fn cost_unit(p: &Problem) -> Option<f64> {
    let mut rows = p
        .rows
        .iter()
        .filter(|row| row.sense != "n")
        .filter_map(|r| {
            let terms = &r.affine.as_ref()?.terms;
            Some((r.sense, terms, terms.get(&0)?))
        });
    let (Some(("e", terms, own)), None) = (rows.next(), rows.next()) else {
        return None;
    };
    let others = terms.iter().filter(|&(&j, _)| j != 0);
    let unit = others.fold(0f64, |u, (_, a)| u.max((a / own).abs()));
    (unit > 0.).then_some(unit.min(1.))
}

/// A cost below this is too small for the allowed gap of a proof in the
/// unit of one.
const TINY_COST: f64 = 1e-4;

/// The smallest cost of a linear model, if it is below `TINY_COST`. Costs are
/// per unit of the objective, through the equations that define it: a column
/// passes its cost on if it is free, or if it only links two equations.
pub(crate) fn tiny_cost(p: &Problem) -> Option<f64> {
    if p.cols.iter().any(|v| v.integer) {
        return None;
    }
    let mut rows: Vec<Vec<usize>> = vec![Vec::new(); p.cols.len()];
    for (i, row) in p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n") {
        for &j in row.affine.as_ref()?.terms.keys() {
            rows.get_mut(j)?.push(i);
        }
    }
    let passes = |j: usize| {
        p.cols[j].lo == f64::NEG_INFINITY && p.cols[j].up == f64::INFINITY
            || rows[j].len() == 2 && rows[j].iter().all(|&i| p.rows[i].sense == "e")
    };
    // The cost of every column that passes it on, once it is known.
    let mut costs = vec![0.; p.cols.len()];
    *costs.first_mut()? = 1.;
    let mut reached = vec![0];
    let mut least = f64::INFINITY;
    let mut next = 0;
    while let Some(&from) = reached.get(next) {
        next += 1;
        for &i in &rows[from] {
            let terms = &p.rows[i].affine.as_ref()?.terms;
            let own = *terms.get(&from)?;
            for (&j, a) in terms {
                let cost = costs[from] * (a / own).abs();
                if costs[j] == 0. && cost > 0. {
                    least = f64::min(least, cost);
                    if passes(j) {
                        costs[j] = cost;
                        reached.push(j);
                    }
                }
            }
        }
    }
    (least < TINY_COST).then_some(least)
}

impl Certificate {
    pub fn new(p: &Problem, maximize: bool, objective: f64) -> Option<Self> {
        Self::with_unit(p, maximize, objective, None)
    }

    /// The same with the gap in the unit of the costs.
    pub(crate) fn scaled(p: &Problem, maximize: bool, objective: f64) -> Option<Self> {
        Self::with_unit(p, maximize, objective, cost_unit(p))
    }

    fn with_unit(p: &Problem, maximize: bool, objective: f64, unit: Option<f64>) -> Option<Self> {
        let mut rows = Vec::with_capacity(p.rows.len());
        for row in &p.rows {
            if row.sense == "n" {
                // Retain the dual coordinate, but a free row supplies
                // no constraint and cannot contribute any bound.
                rows.push(Cut {
                    sense: "n",
                    form: Exact::default(),
                });
                continue;
            }
            let form = Exact::written(row)?;
            if form.coefficients.keys().any(|&j| j >= p.cols.len()) {
                return None;
            }
            rows.push(Cut {
                sense: row.sense,
                form,
            });
        }
        let mut bounds = Vec::with_capacity(p.cols.len());
        for v in &p.cols {
            if v.lo.is_nan() || v.up.is_nan() || v.lo == f64::INFINITY || v.up == f64::NEG_INFINITY
            {
                return None;
            }
            let mut r = Range {
                integer: v.integer,
                ..Range::default()
            };
            if v.lo.is_finite() {
                r.restrict(false, decimal(v.lo)?);
            }
            if v.up.is_finite() {
                r.restrict(true, decimal(v.up)?);
            }
            bounds.push(r);
        }
        // A tiny unit from `cost_unit` already follows the costs.
        let unit = match unit {
            Some(u) if u < TINY_COST => Some(u),
            _ => tiny_cost(p).or(unit),
        };
        let (tolerance, excess) = Self::gaps(p, objective, unit)?;
        Some(Self {
            rows,
            bounds,
            sign: if maximize { -Q::one() } else { Q::one() },
            strict: strict_gap(p),
            tolerance,
            excess,
            unit,
            small_problem: small_problem(p),
        })
    }

    fn gaps(p: &Problem, objective: f64, unit: Option<f64>) -> Option<(Q, Q)> {
        let mut offset = None;
        let mut obj_rows = 0;
        for row in p.rows.iter().filter(|row| row.sense != "n") {
            if let Some(coef) = row.affine.as_ref()?.terms.get(&0) {
                obj_rows += 1;
                if row.sense == "e" {
                    offset = Some(row.rhs / coef);
                }
            }
        }
        let abs = p.options.get("optca").copied().unwrap_or(1e-9);
        let rel = p.options.get("optcr").copied().unwrap_or(1e-6);
        let adjusted = if obj_rows == 1 {
            objective - offset.unwrap_or(0.0)
        } else {
            objective
        };
        // A constant says nothing about the size of small costs.
        let floor = unit.unwrap_or(1.0);
        let whole = if floor < 1.0 { 0.0 } else { objective.abs() };
        let tol = (abs * floor)
            .max(rel * objective.abs())
            .min(1e-6 * adjusted.abs().max(floor));
        let cost = objective - offset.unwrap_or(0.0);
        let excess = 1e-6 * cost.abs().max(whole).max(floor);
        Some((rational(tol)?, rational(excess)?))
    }

    /// The least signed objective that a proven optimum still allows.
    pub(crate) fn allowed(&self, objective: f64) -> Option<Q> {
        Some(&self.sign * rational(objective)? - &self.tolerance)
    }

    /// The exact lower bound on the signed objective from a solver's prices.
    pub(crate) fn bound(&self, out: &Solution) -> Option<Q> {
        self.bound_until(out, None)
    }

    /// The same, or a weaker bound or none after the time.
    pub(crate) fn bound_until(&self, out: &Solution, until: Option<Instant>) -> Option<Q> {
        let point: Vec<Q> = out
            .primal
            .iter()
            .map(|&v| rational(v))
            .collect::<Option<_>>()?;
        self.lower_bound(&point, &out.duals, until)
    }

    /// The largest signed objective below a value that the model can have,
    /// if the objective is a sum over integer columns with rational steps.
    pub(crate) fn next_below(&self, value: &Q) -> Option<Q> {
        let mut rows = self
            .rows
            .iter()
            .filter(|r| r.sense == "e" && r.form.coefficients.contains_key(&0));
        let form = &rows.next()?.form;
        let factor = -&self.sign / form.coefficients.get(&0)?;
        let mut base = &factor * &form.offset;
        let mut step = Q::zero();
        for (&j, a) in form.coefficients.iter().filter(|(j, _)| **j != 0) {
            let range = self.bounds.get(j)?;
            let a = &factor * a;
            if range.fixed() {
                base += a * range.lower.as_ref()?;
            } else if range.integer {
                step = divisor(&step, &a)?;
            } else {
                return None;
            }
        }
        if step.is_zero() {
            return None;
        }
        Some(base.clone() + ((value - &base) / &step).ceil() * &step - &step)
    }

    fn tighten(&self, bounds: &mut [Range], passes: usize) -> Option<()> {
        if bounds.iter().any(Range::empty) {
            return None;
        }
        // An unchanged row produces exactly the same rational endpoints.
        // Stamp the columns that actually tighten. Retain the written row
        // order and both sides of each equality on every active pass.
        let mut revised = vec![0; bounds.len()];
        for pass in 0..passes {
            let mut changed = false;
            for row in &self.rows {
                if pass > 0
                    && row
                        .form
                        .coefficients
                        .keys()
                        .all(|&j| revised.get(j).is_some_and(|&last| last < pass))
                {
                    continue;
                }
                let mut mark = |j: usize| revised[j] = pass + 1;
                if matches!(row.sense, "l" | "e") {
                    changed |= row.propagate(bounds, false, &mut mark)?;
                }
                if matches!(row.sense, "g" | "e") {
                    changed |= row.propagate(bounds, true, mark)?;
                }
            }
            if !changed {
                break;
            }
        }
        Some(())
    }

    /// Failure of exact bound propagation proves that the feasible
    /// region is empty. A pass limit without contradiction proves nothing.
    pub fn infeasible(&self) -> bool {
        self.bounds.iter().any(Range::empty) || self.tighten(&mut self.bounds.clone(), 16).is_none()
    }

    pub fn exact_point(&self, x: &[f64]) -> Option<Vec<f64>> {
        self.snap(x, &[])?.iter().map(ToPrimitive::to_f64).collect()
    }

    /// Build a challenger in the original units. Retain the objective's
    /// free bounds and include a margin on continuous endpoints. A trial
    /// can only suggest another point, never prove the original optimum.
    pub fn narrowed(&self, p: &Problem) -> Option<Problem> {
        let mut bounds = self.bounds.clone();
        self.tighten(&mut bounds, 5)?;
        let mut trial = p.clone();
        for (v, b) in trial.cols.iter_mut().zip(bounds).skip(1) {
            if let Some(lo) = b.lower {
                let x = lo.to_f64()?;
                v.lo = v.lo.max(if v.integer {
                    x
                } else {
                    x - (1e-12 * x.abs() + 1e-300)
                });
            }
            if let Some(hi) = b.upper {
                let x = hi.to_f64()?;
                v.up = v.up.min(if v.integer {
                    x
                } else {
                    x + (1e-12 * x.abs() + 1e-300)
                });
            }
            if v.lo > v.up {
                return None;
            }
        }
        Some(trial)
    }

    pub fn has_ray_base(&self, p: &Problem, primal: &[f64]) -> bool {
        self.snap(primal, &[])
            .is_some_and(|point| super::quadratic::original_ray(p, &point, None) == Some(true))
    }

    fn feasible(&self, point: &[Q]) -> bool {
        self.bounds.len() == point.len()
            && self.bounds.iter().zip(point).all(|(r, x)| r.contains(x))
            && self.rows.iter().all(|row| {
                row.sense == "n"
                    || row
                        .value(point)
                        .is_some_and(|v| !violates(row.sense, &v, &Q::zero()))
            })
    }

    /// Reconstruct the nearest active face, with integer coordinates fixed.
    /// The final exact substitution is authoritative, even for dependent rows.
    fn snap(&self, primal: &[f64], duals: &[f64]) -> Option<Vec<Q>> {
        if primal.len() != self.bounds.len() {
            return None;
        }
        let mut point = Vec::with_capacity(primal.len());
        for (r, &v) in self.bounds.iter().zip(primal) {
            let mut x = decimal(if r.integer { v.round_ties_even() } else { v })?;
            for end in [&r.lower, &r.upper].into_iter().flatten() {
                if (&x - end).abs() <= rational(1e-10)? {
                    x = end.clone();
                }
            }
            if r.integer && !r.contains(&x) {
                return None;
            }
            point.push(x);
        }
        if self.feasible(&point) {
            // A rounded point may be feasible just inside the optimal
            // face. With a strict gap, recover binding rows before
            // comparing with the exact dual bound. An inconsistent hint
            // cannot displace an already feasible point.
            if self.strict
                && self.rows.iter().enumerate().any(|(i, row)| {
                    matches!(row.sense, "l" | "g")
                        && row.value(&point).is_some_and(|v| {
                            !v.is_zero() && row.binding(&point, &v, duals.get(i), true)
                        })
                })
                && let Some(x) = self.face(&point, duals, true, true)
                && &self.sign * (x.first()? - point.first()?) <= Q::zero()
            {
                return Some(x);
            }
            return Some(point);
        }
        // A correction to an equality can move a previously inactive
        // inequality a few ulps past its endpoint. Include it in the next
        // solve. Try again without fixing nearly active continuous bounds
        // when they are inconsistent with the exact equations.
        self.face(&point, duals, true, true)
            .or_else(|| self.face(&point, duals, true, false))
            .or_else(|| self.face(&point, duals, false, false))
    }

    fn face(&self, point: &[Q], duals: &[f64], active: bool, tight: bool) -> Option<Vec<Q>> {
        let mut trial = point.to_vec();
        let mut rows = BTreeSet::new();
        let mut ends = Line::new();
        for (j, (r, x)) in self.bounds.iter().zip(point).enumerate() {
            if r.integer
                || r.fixed()
                || active && (r.lower.as_ref() == Some(x) || r.upper.as_ref() == Some(x))
            {
                ends.insert(j, Q::zero());
            }
        }
        let max_change = rational(1e-6)?;
        for _ in 0..6 {
            for (j, (r, x)) in self.bounds.iter().zip(&trial).enumerate() {
                if !r.contains(x) {
                    let end = r.end(r.upper.as_ref().is_some_and(|up| x > up))?;
                    ends.insert(j, end - &point[j]);
                }
            }
            for (i, row) in self.rows.iter().enumerate() {
                if row.sense == "n" || rows.contains(&i) {
                    continue;
                }
                let residual = row.value(&trial)?;
                if row.sense == "e"
                    || active && row.binding(&trial, &residual, duals.get(i), tight)
                    || violates(row.sense, &residual, &Q::zero())
                {
                    rows.insert(i);
                }
            }
            let mut equations = Vec::with_capacity(rows.len() + ends.len());
            for (&j, delta) in &ends {
                equations.push((Line::from([(j, Q::one())]), delta.clone()));
            }
            for &i in &rows {
                let row = &self.rows[i];
                equations.push((row.form.coefficients.clone(), -row.value(point)?));
            }
            trial.clone_from_slice(point);
            for (j, delta) in solve(equations)? {
                let x = trial.get_mut(j)?;
                if delta.abs() > &max_change * x.abs().max(Q::one()) {
                    return None;
                }
                *x += delta;
            }
            if self.feasible(&trial) {
                return Some(trial);
            }
        }
        None
    }

    fn apply(
        &self,
        p: &Problem,
        out: &mut Solution,
        x: &[Q],
        closed: bool,
        affected: Option<&[bool]>,
    ) -> Option<()> {
        let mut primal: Vec<_> = x
            .iter()
            .map(|q| q.to_f64().filter(|v| v.is_finite()))
            .collect::<Option<_>>()?;
        let mut bound = out.bound;
        if closed && out.bound == out.objective {
            // Keep a solver bound that already rounds outward. The primal
            // independently rounds to the nearest float, unless one ulp
            // alone exceeds the absolute gap allowed by verify_export.
            // A replacement for a lost cost uses one outward value.
            let pair = super::outward_pair(x.first()?)?;
            let z = pair[usize::from(self.sign.is_negative())];
            if !z.is_finite() {
                return None;
            }
            if bound != Some(z) || (primal[0] - z).abs() > 1e-7 {
                primal[0] = z;
            }
            bound = Some(z);
        }
        let mut levels = out.levels.clone();
        for (i, ((r, row), level)) in p.rows.iter().zip(&self.rows).zip(&mut levels).enumerate() {
            if r.sense != "n" && affected.is_none_or(|rows| rows[i]) {
                *level = (row.value(x)? + decimal(r.rhs)?)
                    .to_f64()
                    .filter(|v| v.is_finite())?;
            }
        }
        let z = *primal.first()?;
        if super::changed(p, &primal).ok()? {
            return None;
        }
        out.bound = bound;
        out.objective = Some(z);
        out.primal = primal;
        out.levels = levels;
        Some(())
    }

    /// A small violation times a large price can move the objective far
    /// beyond its true optimum, so the gap counts on both sides.
    fn closes(&self, value: &Q, bound: &Q) -> bool {
        let gap = value - bound;
        gap <= self.tolerance && gap >= -&self.excess
    }

    pub fn lp(&self, p: &Problem, out: &mut Solution) -> Option<Q> {
        let point: Vec<Q> = out
            .primal
            .iter()
            .map(|&v| rational(v))
            .collect::<Option<_>>()?;
        if !self.strict
            && let Some(bound) = self.lower_bound(&point, &out.duals, None)
            && self.closes(&(&self.sign * point.first()?), &bound)
        {
            return Some(bound);
        }
        let x = self.vertex_point(&point, &out.duals)?;
        // Another point has another value. The gap that the first one may
        // have can be far too wide for it.
        let moved = Self::with_unit(p, self.sign.is_negative(), x.first()?.to_f64()?, self.unit)?;
        let bound = moved.lower_bound(&x, &out.duals, None)?;
        if !moved.closes(&(&self.sign * x.first()?), &bound) {
            return None;
        }
        self.apply(p, out, &x, false, None)?;
        Some(bound)
    }

    /// Reconstruct the signed objective of another search at its exact
    /// integer point, if that point can be recovered.
    fn signed_value(&self, x: &[f64]) -> Option<Q> {
        let q = if let Some(point) = self.snap(x, &[]) {
            point.first()?.clone()
        } else {
            rational(*x.first()?)?
        };
        Some(&self.sign * q)
    }

    // A MIP point may move before propagation (strict gaps and recovered
    // costs) or later, just before comparison with the relaxation.
    fn update_gap(&mut self, p: &Problem, out: &Solution, x: &[Q]) -> Option<()> {
        let z = x.first()?.to_f64()?;
        if Some(z) != out.objective {
            (self.tolerance, self.excess) = Self::gaps(p, z, self.unit)?;
        }
        Some(())
    }

    /// Confirm the claim or lower it to an open bound. False leaves it as
    /// it is, but its value is not what its integers cost. `prove` tells
    /// whether no point is below a value, or None if it cannot find out.
    pub fn mip(
        mut self,
        p: &Problem,
        out: &mut Solution,
        mut relaxation: impl FnMut(Option<&[Q]>) -> Option<Q>,
        prove: impl FnOnce(&Self, &Q) -> Option<bool>,
        search: impl FnOnce(bool, f64) -> Option<Solution>,
    ) -> Option<bool> {
        // With a strict gap, even a contradictory objective cutoff is
        // meaningful only at a value attained by an exact integer point.
        let (mut point, affected) = if self.strict {
            (Some(self.integer_vertex(&out.primal)?), None)
        } else if let Some((x, rows)) = self.defined_cost(&out.primal) {
            (Some(x), Some(rows))
        } else {
            (None, None)
        };
        let recovered = affected.is_some();
        let value = match &point {
            Some(x) => {
                self.update_gap(p, out, x)?;
                &self.sign * x.first()?
            }
            None => &self.sign * rational(out.objective?)?,
        };
        let mut bounds = self.bounds.clone();
        bounds.first_mut()?.restrict(
            self.sign.is_positive(),
            &self.sign * (&value + &self.tolerance),
        );
        let near = Q::from_integer(10_000.into());
        let impossible = !recovered && self.tighten(&mut bounds, 5).is_none();
        if impossible
            && !self.strict
            && let Some(x) = self.attained_bound(&out.primal)
        {
            let pair = super::outward_pair(x.first()?)?;
            let endpoint = pair[usize::from(self.sign.is_negative())];
            if !endpoint.is_finite() {
                return None;
            }
            self.apply(p, out, &x, false, None)?;
            out.bound = Some(endpoint);
            out.gap = Some(0.);
            return Some(true);
        }
        // That no exact point is as good proves the bound, not this point.
        // The caller tests its rows within the ordinary tolerance, but a
        // price can turn what is left into a cost its integers do not have.
        if impossible && !self.strict {
            let x: Vec<Q> = out
                .primal
                .iter()
                .map(|&v| rational(v))
                .collect::<Option<_>>()?;
            if relaxation(Some(&x)).is_some_and(|bound| !self.closes(&value, &bound)) {
                return Some(false);
            }
        }
        // The limits hold for every point at least as good. If each of them
        // is better by more than the gap, no exact point has this cost: an
        // integer that is off by 1e-10 can move it far with a large price.
        let attainable = self.strict
            || impossible
            || bounds
                .first()?
                .end(self.sign.is_positive())
                .is_none_or(|worst| &value - &self.sign * worst <= self.tolerance);
        let settled = !recovered
            && (impossible
                || !self.strict
                    && attainable
                    && bounds.iter().all(|r| {
                        r.lower.as_ref().is_some_and(|v| v >= &-&near)
                            && r.upper.as_ref().is_some_and(|v| v <= &near)
                    }));
        let verdict = if settled {
            IntegerVerdict::Optimal
        } else {
            if point.is_none() {
                if !attainable {
                    point = self.integer_vertex(&out.primal);
                }
                if point.is_none() {
                    point = self.snap(&out.primal, &[]);
                }
                if let Some(x) = &point {
                    self.update_gap(p, out, x)?;
                }
            }
            let raw;
            let x = if let Some(x) = &point {
                x
            } else {
                raw = out
                    .primal
                    .iter()
                    .map(|&v| rational(v))
                    .collect::<Option<Vec<_>>>()?;
                &raw
            };
            self.integer_verdict(p, (x, &bounds), recovered, relaxation, prove, search)?
        };
        // Keep a rejected solver's actual point available for diagnostics.
        // Never publish changes made while testing a disproved claim.
        if let Some(x) = point {
            self.apply(
                p,
                out,
                &x,
                matches!(verdict, IntegerVerdict::Optimal),
                affected.as_deref(),
            )?;
        }
        if let IntegerVerdict::Open(bound) = verdict {
            out.model_status = 8;
            // The bound applies to sign*z. Round down before undoing the
            // sign, so maximization gets an upper enclosure.
            out.bound = bound.and_then(|b| {
                let lower = super::outward_pair(&b)?[0];
                Some(if self.sign.is_positive() {
                    lower
                } else {
                    -lower
                })
            });
            out.gap = out
                .bound
                .zip(out.objective)
                .map(|(b, x)| (b - x).abs() / x.abs().max(1.));
        }
        Some(true)
    }

    fn integer_verdict(
        &self,
        p: &Problem,
        // A point, and the limits of every point that is as good.
        (x, bounds): (&[Q], &[Range]),
        recovered: bool,
        mut relaxation: impl FnMut(Option<&[Q]>) -> Option<Q>,
        prove: impl FnOnce(&Self, &Q) -> Option<bool>,
        search: impl FnOnce(bool, f64) -> Option<Solution>,
    ) -> Option<IntegerVerdict> {
        let value = &self.sign * x.first()?;
        let bound = relaxation(None);
        // An equality recovers a cost but cannot prove it optimal. A
        // recovered cost needs independent closure at that exact value.
        let target = if recovered {
            value.clone()
        } else {
            &value - &self.tolerance
        };
        if bound.as_ref().is_some_and(|b| b >= &target) {
            return Some(IntegerVerdict::Optimal);
        }
        let exact = self.strict || recovered;
        // Without a strict gap the word of the solver can be enough, but not
        // if the search runs into a better point or into prices that prove
        // nothing: then the solver may have lost the same digits, and so may
        // the second one below.
        let mut doubtful = false;
        if (exact || self.small_problem) && !p.options.contains_key("nodlim") {
            match prove(self, &target) {
                Some(true) => return Some(IntegerVerdict::Optimal),
                // The searches below stop after a time, so their success
                // would depend on the computer.
                Some(false) if exact => return Some(IntegerVerdict::Open(bound)),
                Some(false) => (),
                None => doubtful = true,
            }
        }
        let start = crate::clock::Instant::now();
        let budget = p.options.get("reslim").copied().unwrap_or(60.).min(1.);
        if self.small_problem
            && self.strict
            && !p.options.contains_key("nodlim")
            && budget > 0.
            && self
                .excludes_improvement(
                    x,
                    bounds,
                    start + std::time::Duration::from_secs_f64(budget.min(0.25)),
                )
                .is_some()
        {
            return Some(IntegerVerdict::Optimal);
        }
        if self.small_problem
            && let Some(other) = search(recovered, budget - start.elapsed().as_secs_f64())
        {
            if other.model_status == 3 {
                return None;
            }
            if matches!(other.model_status, 1 | 8) {
                let found = self.signed_value(&other.primal)?;
                if found < target {
                    return None;
                }
                if other.model_status == 1
                    && (exact || !doubtful)
                    && (found == value || !recovered && found <= value + &self.tolerance)
                {
                    return Some(IntegerVerdict::Optimal);
                }
            }
        }
        if exact || doubtful {
            return Some(IntegerVerdict::Open(bound));
        }
        if bound.is_none()
            && !bounds
                .iter()
                .all(|r| !r.integer || r.lower.is_some() && r.upper.is_some())
        {
            return None;
        }
        let fixed = relaxation(Some(x))?;
        (fixed >= target - &self.tolerance).then_some(IntegerVerdict::Optimal)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn q(n: i64) -> Q {
        Q::from_integer(n.into())
    }
    fn large_offset() -> Problem {
        use crate::algebra::{Step::*, fold};
        use crate::arithmetic::Op;
        // Maximize z = 1e16*x + y - 1e16. Moving x onto its upper
        // bound changes the objective by ten million.
        let expression = vec![
            Column(0),
            Number(1e16),
            Column(1),
            Binary(Op::Mul),
            Column(2),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Binary(Op::Sub),
        ];
        let (affine, folded) = fold(&expression, 1).unwrap();
        Problem {
            cols: ["z", "x", "y"]
                .into_iter()
                .map(|name| crate::generate::Column {
                    name: name.into(),
                    key: vec![],
                    integer: false,
                    initial: 0.,
                    lo: if name == "z" { f64::NEG_INFINITY } else { 0. },
                    up: if name == "z" { f64::INFINITY } else { 1. },
                })
                .collect(),
            rows: vec![crate::generate::Row {
                name: "f".into(),
                key: vec![],
                sense: "e",
                expression,
                folded,
                affine,
                rhs: -1e16,
                level_shift: 0.,
                line: 1,
                pair: None,
            }],
            ..Default::default()
        }
    }

    #[test]
    fn a_reconstructed_lp_point_needs_its_own_gap() {
        let p = large_offset();
        for y in [0.5, 1.] {
            let z = -1e7 + y;
            let mut out = Solution {
                objective: Some(z),
                primal: vec![z, 1. - 1e-9, y],
                duals: vec![1.],
                ..Default::default()
            };
            let cert = Certificate::new(&p, true, z).unwrap();
            assert_eq!(cert.lp(&p, &mut out).is_some(), y == 1., "{:?}", out.primal);
            assert_eq!(out.objective, Some(if y == 1. { 1. } else { z }));
        }
    }

    #[test]
    fn a_tiny_objective_cannot_hide_a_large_relative_gap() {
        use crate::algebra::{Step::*, fold};
        use crate::arithmetic::Op;
        let col = |name: &str, lo| crate::generate::Column {
            name: name.into(),
            key: vec![],
            integer: false,
            initial: 0.,
            lo,
            up: f64::INFINITY,
        };
        let row = |name: &str, sense: &'static str, expression: Vec<crate::algebra::Step>, rhs| {
            let (affine, folded) = fold(&expression, 1).unwrap();
            crate::generate::Row {
                name: name.into(),
                key: vec![],
                sense,
                expression,
                folded,
                affine,
                rhs,
                level_shift: 0.,
                line: 1,
                pair: None,
            }
        };
        let model = |c1: f64, c2: f64, constant: f64, sense: &'static str, rhs: f64| {
            // z - c1*x - c2*y - constant = 0, x + y <=/>= rhs
            let obj = vec![
                Column(0),
                Number(c1),
                Column(1),
                Binary(Op::Mul),
                Number(c2),
                Column(2),
                Binary(Op::Mul),
                Binary(Op::Add),
                Number(constant),
                Binary(Op::Add),
                Binary(Op::Sub),
            ];
            let con = vec![
                Column(1),
                Column(2),
                Binary(Op::Add),
                Number(rhs),
                Binary(Op::Sub),
            ];
            Problem {
                cols: vec![col("z", f64::NEG_INFINITY), col("x", 0.), col("y", 0.)],
                rows: vec![row("o", "e", obj, constant), row("c", sense, con, rhs)],
                ..Default::default()
            }
        };
        // Issue #223: min 1e-10*x + 2e-10*y, x + y >= 1 at suboptimal point z = 1.4957e-10.
        let p = model(1e-10, 2e-10, 0., "g", 1.);
        let bad = [
            1.4957300211739463e-10,
            0.5138351498327625,
            0.49094743567058496,
        ];
        let cert = Certificate::scaled(&p, false, bad[0]).unwrap();
        let bound = decimal(1e-10).unwrap();
        assert!(!cert.closes(&rational(bad[0]).unwrap(), &bound));
        let mut out = Solution {
            objective: Some(bad[0]),
            primal: bad.to_vec(),
            duals: vec![1., 1e-10],
            levels: vec![0., bad[1] + bad[2]],
            ..Default::default()
        };
        if cert.lp(&p, &mut out).is_some() {
            assert!((out.objective.unwrap() - 1e-10).abs() <= 1e-16);
        }

        // Maximize: max 1e-10*x + 2e-10*y, x + y <= 1 at suboptimal point z = 1.5e-10.
        let p_max = model(1e-10, 2e-10, 0., "l", 1.);
        let bad_max = [1.5e-10, 0.5, 0.5];
        let cert_max = Certificate::scaled(&p_max, true, bad_max[0]).unwrap();
        assert!(!cert_max.closes(
            &(-rational(bad_max[0]).unwrap()),
            &(-decimal(2e-10).unwrap())
        ));

        // Constant offset: min 1000 + 1e-10*x + 2e-10*y, x + y >= 1 at suboptimal point.
        let p_const = model(1e-10, 2e-10, 1000., "g", 1.);
        let bad_const = [1000. + 1.5e-10, 0.5, 0.5];
        let cert_const = Certificate::scaled(&p_const, false, bad_const[0]).unwrap();
        assert!(!cert_const.closes(
            &rational(bad_const[0]).unwrap(),
            &(q(1000) + decimal(1e-10).unwrap()),
        ));

        // The unit follows the costs, not the value. Costs of one or more
        // keep the fixed gap of the other solvers, at a tiny value too.
        for (c1, c2, rhs) in [(1., 2., 1e-10), (3., 0., 0.), (0.5, 2., 7.)] {
            let p = model(c1, c2, 0., "g", rhs);
            let (fixed, own) = (Certificate::new, Certificate::scaled);
            let [fixed, own] = [fixed(&p, false, rhs), own(&p, false, rhs)].map(Option::unwrap);
            assert_eq!(
                (&own.tolerance, &own.excess),
                (&fixed.tolerance, &fixed.excess)
            );
        }
        // A factor on the whole objective changes nothing.
        let gap = |f: f64, z: f64| {
            let p = model(0.5 * f, 0.25 * f, 8. * f, "g", 1.);
            let cert = Certificate::scaled(&p, false, z * f).unwrap();
            [cert.tolerance, cert.excess].map(|v| v.to_f64().unwrap() / f)
        };
        for z in [8., 8.5, 100.] {
            let (one, tiny) = (gap(1., z), gap(2f64.powi(-40), z));
            for (a, b) in one.iter().zip(tiny) {
                assert!((a - b).abs() <= 1e-12 * a, "{z} {one:?} {tiny:?}");
            }
        }
        // A constant alone, or a second row with the objective, has no unit.
        let mut two = model(1e-10, 2e-10, 0., "g", 1.);
        assert!(cost_unit(&two).is_some());
        two.rows.push(two.rows[0].clone());
        assert!(cost_unit(&two).is_none());
        assert!(cost_unit(&model(0., 0., 5., "g", 1.)).is_none());

        // Exact zero optimum must still be confirmed.
        let p_zero = model(1e-10, 2e-10, 0., "g", 0.);
        let zero = [0., 0., 0.];
        let cert_zero = Certificate::scaled(&p_zero, false, 0.).unwrap();
        assert!(cert_zero.closes(&Q::zero(), &Q::zero()));
        let mut out_zero = Solution {
            objective: Some(0.),
            primal: zero.to_vec(),
            duals: vec![1., 0.],
            levels: vec![0., 0.],
            ..Default::default()
        };
        assert_eq!(cert_zero.lp(&p_zero, &mut out_zero), Some(Q::zero()));
    }

    #[test]
    fn a_reconstructed_integer_point_needs_its_own_gap() {
        let mut p = large_offset();
        p.cols[2].integer = true;
        for rel in [5e-7, 0.] {
            p.options.insert("optcr".into(), rel);
            for y in [0., 1.] {
                let z = -1e7 + y;
                let mut out = Solution {
                    objective: Some(z),
                    primal: vec![z, 1. - 1e-9, y],
                    model_status: 1,
                    ..Solution::default()
                };
                let cert = Certificate::new(&p, true, z).unwrap();
                let verdict = cert.mip(&p, &mut out, |_| Some(q(-1)), |_, _| None, |_, _| None);
                assert_eq!(verdict == Some(true) && out.model_status == 1, y == 1.);
                if y == 1. {
                    assert_eq!(out.objective, Some(1.));
                }
            }
        }
    }

    #[test]
    fn a_price_cannot_hide_a_tolerated_violation() {
        // x=0 violates x >= 5e-10 within the tolerance of the solver.
        // Its price is 1e12, so the true optimum is 500 and not 0.
        let cert = |price: f64| Certificate {
            rows: vec![
                Cut {
                    sense: "e",
                    form: Exact {
                        offset: q(0),
                        coefficients: Line::from([(0, q(1)), (1, -rational(price).unwrap())]),
                    },
                },
                Cut {
                    sense: "g",
                    form: Exact {
                        offset: -decimal(5e-10).unwrap(),
                        coefficients: Line::from([(1, q(1))]),
                    },
                },
            ],
            bounds: vec![Range::default(); 2],
            sign: q(1),
            strict: false,
            tolerance: decimal(1e-9).unwrap(),
            excess: decimal(1e-6).unwrap(),
            unit: None,
            small_problem: true,
        };
        for (price, valid) in [(1e12, false), (1., true)] {
            let cert = cert(price);
            let bound = cert.lower_bound(&[q(0), q(0)], &[1., price], None).unwrap();
            assert_eq!(cert.closes(&q(0), &bound), valid, "{bound}");
        }
    }

    #[test]
    fn decimals_follow_the_printed_value() {
        assert_eq!(
            decimal(0.1).unwrap() + decimal(0.2).unwrap(),
            decimal(0.3).unwrap()
        );
        assert_ne!(decimal(0.1), rational(0.1));
        for x in [
            0.1,
            1e-60,
            1.34e299,
            -1e-300,
            3.456789012345679e-5,
            f64::MAX,
            f64::from_bits(1),
        ] {
            assert_eq!(decimal(x).unwrap().to_f64(), Some(x));
        }
    }
    #[test]
    fn dependent_rows_and_inconsistent_rows() {
        let a = Line::from([(0, q(1)), (2, q(3))]);
        let b = Line::from([(0, q(2)), (2, q(6))]);
        assert!(solve(vec![(a.clone(), q(1)), (b.clone(), q(1))]).is_none());
        let x = solve(vec![(a, q(1)), (b, q(2))]).unwrap();
        assert_eq!(x[&0], q(1));
    }
    #[test]
    fn odd_halfspaces_round_inward_for_integer_columns() {
        let mut bounds = vec![
            Range {
                integer: true,
                ..Range::default()
            },
            Range {
                lower: Some(q(1)),
                ..Range::default()
            },
        ];
        let row = Cut {
            sense: "l",
            form: Exact {
                offset: q(-4),
                coefficients: Line::from([(0, q(2)), (1, q(1))]),
            },
        };
        assert_eq!(row.propagate(&mut bounds, false, |_| {}), Some(true));
        assert_eq!(bounds[0].upper, Some(q(1)));
        bounds[0].lower = Some(q(2));
        assert_eq!(row.propagate(&mut bounds, false, |_| {}), None);
    }
    #[test]
    fn active_rows_match_full_passes_in_both_directions() {
        let link = |j: usize, sense, sign: i64| Cut {
            sense,
            form: Exact {
                offset: q(-sign),
                coefficients: Line::from([(j, q(sign)), (j + 1, q(-sign))]),
            },
        };
        // The middle four rows are inactive in several passes before
        // the two fronts reach them from opposite ends of the chain.
        let mut rows: Vec<_> = (0..12).step_by(2).map(|j| link(j, "e", 1)).collect();
        for j in (1..12).step_by(2) {
            rows.extend([link(j, "l", -1), link(j, "l", 1)]);
        }
        let mut bounds = vec![Range::default(); 13];
        bounds[0].lower = Some(q(12));
        bounds[12].upper = Some(q(0));
        bounds[3].integer = true;
        let cert = Certificate {
            rows,
            bounds,
            sign: q(1),
            strict: true,
            tolerance: q(0),
            excess: q(0),
            unit: None,
            small_problem: true,
        };
        let mut dense = cert.bounds.clone();
        for passes in 1..=9 {
            for row in &cert.rows {
                row.propagate(&mut dense, false, |_| {}).unwrap();
                if row.sense == "e" {
                    row.propagate(&mut dense, true, |_| {}).unwrap();
                }
            }
            let mut active = cert.bounds.clone();
            cert.tighten(&mut active, passes).unwrap();
            for (a, b) in active.iter().zip(&dense) {
                assert_eq!(a.lower, b.lower);
                assert_eq!(a.upper, b.upper);
            }
        }
        assert!(dense.iter().all(Range::fixed));
        let mut impossible = cert.bounds.clone();
        impossible[12].upper = Some(q(-1));
        assert!(cert.tighten(&mut impossible, 9).is_none());
    }

    #[test]
    fn a_closed_integer_cost_rounds_outward_without_opening_a_gap() {
        let cost = q(10_000_000_000) + q(1) / q(7);
        for sign in [q(1), q(-1)] {
            let cert = Certificate {
                rows: Vec::new(),
                bounds: vec![Range::default()],
                sign,
                strict: true,
                tolerance: Q::zero(),
                excess: q(0),
                unit: None,
                small_problem: true,
            };
            let prior =
                super::super::outward_pair(&cost).unwrap()[usize::from(cert.sign.is_negative())];
            let mut out = Solution {
                objective: Some(prior),
                bound: Some(prior),
                ..Solution::default()
            };
            cert.apply(
                &Problem::default(),
                &mut out,
                std::slice::from_ref(&cost),
                true,
                None,
            )
            .unwrap();
            assert_eq!(out.objective, out.bound);
            assert_eq!(out.objective, Some(out.primal[0]));
            assert!(cert.sign * (rational(out.primal[0]).unwrap() - &cost) <= q(0));
        }
    }

    #[test]
    fn an_existing_outward_bound_can_coexist_with_the_nearest_primal() {
        let cert = Certificate {
            rows: Vec::new(),
            bounds: vec![Range::default()],
            sign: Q::one(),
            strict: false,
            tolerance: q(1),
            excess: q(0),
            unit: None,
            small_problem: true,
        };
        let cost = q(1_000_000) + q(3) / q(10);
        let nearest = cost.to_f64().unwrap();
        let lower = nearest.next_down();
        assert!(rational(lower).unwrap() < cost && cost < rational(nearest).unwrap());
        let mut out = Solution {
            objective: Some(lower),
            bound: Some(lower),
            ..Solution::default()
        };
        cert.apply(&Problem::default(), &mut out, &[cost], true, None)
            .unwrap();
        assert_eq!(out.objective, Some(nearest));
        assert_eq!(out.primal, [nearest]);
        assert_eq!(out.bound, Some(lower));
    }

    #[test]
    fn a_rounded_integer_cannot_settle_a_cost_that_no_point_has() {
        // z = 8e14 x - 1.6e15 for an integer x up to 2, in both directions.
        for (maximize, x, exact) in [(true, 1.9999999998, 2.), (false, 1e-9, 0.)] {
            let factor = 800_000_000_000_000;
            let offset = if maximize { 2 * factor } else { 0 };
            let sign = if maximize { -Q::one() } else { Q::one() };
            let z = factor as f64 * x - offset as f64;
            let cert = || Certificate {
                rows: vec![Cut {
                    sense: "e",
                    form: Exact {
                        offset: q(offset),
                        coefficients: Line::from([(0, q(1)), (1, q(-factor))]),
                    },
                }],
                bounds: vec![
                    Range::default(),
                    Range {
                        lower: Some(q(0)),
                        upper: Some(q(2)),
                        integer: true,
                    },
                ],
                sign: sign.clone(),
                strict: false,
                tolerance: rational(1e-6 * z.abs()).unwrap(),
                excess: q(1),
                unit: None,
                small_problem: false,
            };
            let claim = |z: f64, x: f64| Solution {
                objective: Some(z),
                primal: vec![z, x],
                model_status: 1,
                ..Solution::default()
            };
            let run = |out: &mut Solution, bound: Option<Q>| {
                let asked = std::cell::Cell::new(false);
                let verdict = cert().mip(
                    &Problem::default(),
                    out,
                    |_| {
                        asked.set(true);
                        bound.clone()
                    },
                    |_, _| None,
                    |_, _| None,
                );
                (verdict, asked.get())
            };
            // Without a proof the claim falls; it is not taken on trust.
            assert_eq!(run(&mut claim(z, x), None), (None, true));
            // With one, the exact point replaces it.
            let mut out = claim(z, x);
            assert_eq!(run(&mut out, Some(q(0))), (Some(true), true));
            assert_eq!(out.objective, Some(0.));
            assert_eq!(out.primal, [0., exact]);
            // The exact point itself still needs no further work.
            assert_eq!(run(&mut claim(0., exact), None), (Some(true), false));
        }
    }

    #[test]
    fn strict_slack_near_a_face_requires_exact_reconstruction() {
        let mut cert = Certificate {
            rows: vec![
                Cut {
                    sense: "e",
                    form: Exact {
                        offset: q(0),
                        coefficients: Line::from([(0, q(1)), (1, q(-1_000_000_000))]),
                    },
                },
                Cut {
                    sense: "l",
                    form: Exact {
                        offset: -decimal(0.4).unwrap(),
                        coefficients: Line::from([(1, q(1_000_000_000))]),
                    },
                },
            ],
            bounds: vec![Range::default(); 2],
            sign: -Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: q(0),
            unit: None,
            small_problem: true,
        };
        let v = [0.3999999999999999, 3.999999999999999e-10];
        for prices in [&[][..], &[1., 1.]] {
            let x = cert.snap(&v, prices).unwrap();
            assert_eq!(x[0], decimal(0.4).unwrap());
            assert_eq!(x[1], decimal(4e-10).unwrap());
        }
        // A nonbinding inequality or a worse cost cannot replace an
        // already feasible solution.
        assert_eq!(cert.snap(&v, &[1., 0.]).unwrap()[0], decimal(v[0]).unwrap());
        cert.sign = Q::one();
        assert_eq!(cert.snap(&v, &[]).unwrap()[0], decimal(v[0]).unwrap());
    }

    #[test]
    fn snapping_an_equality_can_make_another_row_active() {
        let cert = Certificate {
            rows: vec![
                Cut {
                    sense: "e",
                    form: Exact {
                        offset: q(-1),
                        coefficients: Line::from([(0, q(1)), (1, q(1))]),
                    },
                },
                Cut {
                    sense: "l",
                    form: Exact {
                        offset: -decimal(0.49999999999999994).unwrap(),
                        coefficients: Line::from([(0, q(1))]),
                    },
                },
            ],
            bounds: vec![Range::default(); 2],
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: q(0),
            unit: None,
            small_problem: true,
        };
        let point = cert.snap(&[0.4999999999999999, 0.5], &[]).unwrap();
        assert_eq!(point[0], decimal(0.49999999999999994).unwrap());
        assert_eq!(&point[0] + &point[1], Q::one());
    }
}
