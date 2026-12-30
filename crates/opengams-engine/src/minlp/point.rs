//! Numerical relaxations provide starting points, branching estimates
//! and marginals. They cannot close a node or establish a global bound.
use super::{Form, Search, TOL, domain::Span};
use crate::algebra::{Step, activity};
use crate::arithmetic::{Op, UNDF};
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::{Problem, Row};
use crate::nonlinear::System;
use crate::rational::Q;
use crate::tape::{Program, enclosure};
use num_traits::ToPrimitive;
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Copy, PartialEq, Default)]
pub(super) enum Local {
    Minimum,
    Infeasible,
    #[default]
    Unknown,
}

#[derive(Default, Clone)]
pub(super) struct Trial {
    pub x: Vec<f64>,
    pub duals: Vec<f64>,
    pub reduced: Vec<f64>,
    pub local: Local,
}

impl Trial {
    pub fn at(x: Vec<f64>) -> Self {
        Self {
            x,
            ..Self::default()
        }
    }
}

pub(super) struct Incumbent {
    pub value: f64,
    pub point: Trial,
    pub levels: Vec<f64>,
}

/// The numerical subproblem can lose all the low digits of an affine
/// residual when a large fixed column cancels its RHS. Count that column
/// from its fixed value. Keep its slope for pricing, including in other
/// nonlinear rows. The proof and all incumbent tests still use the
/// original problem and original coordinates.
pub(super) fn centered(p: &Problem, forms: &[Option<Form>]) -> Option<Problem> {
    let shifts: BTreeSet<_> = p
        .rows
        .iter()
        .filter_map(|r| r.affine.as_ref())
        .flat_map(|a| a.ordered())
        .filter_map(|(j, c)| {
            let v = &p.cols[j];
            (j != 0 && !v.integer && v.lo == v.up && 1e-13 * (v.lo * c).abs() > TOL).then_some(j)
        })
        .collect();
    if shifts.is_empty()
        || p.rows
            .iter()
            .map(|r| r.expression.len() + r.folded.len())
            .sum::<usize>()
            > 1_000_000
    {
        return None;
    }
    let mut shifted = p.clone();
    for &j in &shifts {
        let v = &mut shifted.cols[j];
        v.initial = 0.;
        v.lo = 0.;
        v.up = 0.;
    }
    for (r, form) in shifted.rows.iter_mut().zip(forms) {
        if let Some(a) = &mut r.affine
            && a.terms.keys().any(|j| shifts.contains(j))
        {
            let f = form.as_ref()?;
            if !f.affine() {
                return None;
            }
            // The form already includes every column fixed at generation.
            let mut bias = f.line.b.clone();
            for (j, c) in a.ordered() {
                let v = &shifted.cols[j];
                if v.lo == v.up {
                    bias -= Q::from_float(c)? * Q::from_float(v.lo)?;
                }
            }
            a.constant = bias.to_f64()?;
            if !a.constant.is_finite() {
                return None;
            }
            r.rhs = -a.constant;
        }
        for steps in [&mut r.expression, &mut r.folded] {
            if steps
                .iter()
                .any(|s| matches!(s, Step::Column(j) if shifts.contains(j)))
            {
                for step in std::mem::take(steps) {
                    steps.push(step);
                    if let Step::Column(j) = step
                        && shifts.contains(&j)
                    {
                        steps.extend([Step::Number(p.cols[j].lo), Step::Binary(Op::Add)]);
                    }
                }
            }
        }
    }
    Some(shifted)
}

impl Search<'_> {
    pub(super) fn relaxation(&mut self, bounds: &[Span], start: &[f64]) -> Result<Trial> {
        let mut p = self.centered.as_ref().unwrap_or(self.p).clone();
        let mut initial = Vec::with_capacity(p.cols.len());
        // A tightened continuous bound is useful for the proof, but
        // changes the prices of the original continuous subproblem.
        for ((v, b), &x) in p.cols.iter_mut().zip(bounds).zip(start) {
            if v.integer {
                v.integer = false;
                v.lo = b.lo;
                v.up = b.hi;
            }
            v.initial = x.max(v.lo).min(v.up);
            initial.push(v.initial);
        }
        let shifted = self.centered.is_some();
        let source = self.p;
        let restore = |mut x: Vec<f64>| {
            if shifted {
                for (a, v) in x.iter_mut().zip(&source.cols) {
                    if v.lo == v.up {
                        *a = v.lo;
                    }
                }
            }
            x
        };
        let remaining = 0.5 * self.remaining();
        if remaining == 0. || self.iterations >= self.iterlim {
            return Ok(Trial::at(restore(initial)));
        }
        let iterations = (self.iterlim - self.iterations).min(1000);
        p.options.insert("reslim".into(), remaining);
        p.options.insert("iterlim".into(), iterations.into());
        // On WASI start the existing Auglag fallback directly. It proposes
        // a point only. Closing nodes still requires the original proofs.
        let (mut point, finished) = if cfg!(target_os = "wasi") {
            (Trial::at(initial), false)
        } else {
            self.interior(&p, &initial, iterations)?
        };
        // IPOPT can fail where an augmented Lagrangian does not, as with
        // a Hessian beyond the range of doubles. A point where IPOPT did
        // finish keeps its prices, which are the more accurate ones.
        if !finished && !self.stopped() {
            let left = (self.iterlim - self.iterations).min(1000);
            p.options.insert("reslim".into(), 0.5 * self.remaining());
            p.options.insert("iterlim".into(), left.into());
            let stmt = Solve {
                kind: "nlp".into(),
                ..self.stmt.clone()
            };
            // A refusal of the second solver leaves the first answer.
            if let Ok(second) = crate::auglag::solve(&p, &stmt) {
                self.iterations = self.iterations.saturating_add(second.iterations);
                if second.model_status == 2
                    && second.primal.len() == p.cols.len()
                    && second.primal.iter().all(|v| v.is_finite())
                {
                    point = Trial {
                        x: second.primal,
                        duals: second.duals,
                        reduced: second.reduced,
                        local: Local::Minimum,
                    };
                }
            }
        }
        for (x, v) in point.x.iter_mut().zip(&p.cols) {
            *x = x.max(v.lo).min(v.up);
        }
        point.x = restore(point.x);
        if point.reduced.len() != p.cols.len()
            || point.duals.len() != p.rows.len()
            || !point
                .reduced
                .iter()
                .chain(&point.duals)
                .all(|a| a.is_finite())
        {
            point.reduced.clear();
            point.duals.clear();
        }
        Ok(point)
    }

    /// One IPOPT solve, and whether it finished with a point of its own.
    /// Without a usable result, return the start.
    fn interior(&mut self, p: &Problem, initial: &[f64], iterations: i32) -> Result<(Trial, bool)> {
        let mut system = System::new(p, self.stmt)?;
        let numerical = system.candidate(p, initial, false);
        self.iterations = self.iterations.saturating_add(system.iterations);
        let Ok(mut c) = numerical else {
            return Ok((Trial::at(initial.to_vec()), false));
        };
        let used = system.iterations;
        if matches!(c.status, 1 | 6)
            && used < iterations
            && self.remaining() > 0.
            && let Ok(next) = system.candidate(p, &c.primal, true)
            && next.status == 0
        {
            c = next;
        }
        let status = c.status;
        let local = match status {
            0 if system.certifies_minimum(p, &mut c) => Local::Minimum,
            2 => Local::Infeasible,
            _ => Local::Unknown,
        };
        self.iterations = self.iterations.saturating_add(system.iterations - used);
        if c.primal.len() != p.cols.len() || !c.primal.iter().all(|v| v.is_finite()) {
            return Ok((Trial::at(initial.to_vec()), false));
        }
        let mut multipliers = c.multipliers.into_iter();
        let duals = p
            .rows
            .iter()
            .map(|r| {
                if r.sense == "n" {
                    0.
                } else {
                    -self.sign * multipliers.next().unwrap_or(f64::NAN)
                }
            })
            .collect();
        let reduced = c
            .lower_dual
            .into_iter()
            .zip(c.upper_dual)
            .map(|(l, u)| self.sign * (l - u))
            .collect();
        let point = Trial {
            x: c.primal,
            duals,
            reduced,
            local,
        };
        Ok((point, status == 0))
    }

    pub(super) fn fixed(&mut self, bounds: &[Span], start: &[f64]) -> Result<Trial> {
        let key: Vec<_> = self
            .integers
            .iter()
            .map(|&j| bounds[j].lo.to_bits())
            .collect();
        if let Some(point) = self.solved.get(&key) {
            return Ok(point.clone());
        }
        let mut point = if self.definition.is_some()
            && self
                .p
                .cols
                .iter()
                .skip(1)
                .all(|v| v.integer || v.lo == v.up)
        {
            // No continuous choices remain. Even an undefined derivative
            // (sqrt at zero) does not prevent checking a value.
            Trial::at(
                self.p
                    .cols
                    .iter()
                    .map(|v| v.initial.max(v.lo).min(v.up))
                    .collect(),
            )
        } else {
            let mut first = self.relaxation(bounds, start)?;
            if first.local != Local::Minimum && !self.stopped() {
                let initial: Vec<_> = self.p.cols.iter().map(|v| v.initial).collect();
                let second = self.relaxation(bounds, &initial)?;
                if second.local == Local::Minimum {
                    first = second;
                }
            }
            first
        };
        for &j in &self.integers {
            point.x[j] = bounds[j].lo + 0.;
        }
        if self
            .solved
            .len()
            .saturating_mul(3 * self.p.cols.len() + self.p.rows.len())
            < 1_000_000
        {
            self.solved.insert(key, point.clone());
        }
        Ok(point)
    }

    pub(super) fn accept(&mut self, mut point: Trial, gain: f64) -> bool {
        let x = &mut point.x;
        if x.len() != self.p.cols.len() || !x.iter().all(|v| v.is_finite()) {
            return false;
        }
        if let Some(def) = &self.definition {
            let row = &self.p.rows[def.row];
            for _ in 0..3 {
                let Some(residual) = row.middle(x) else {
                    return false;
                };
                x[0] -= residual / def.factor;
            }
        }
        let value = self.sign * x[0];
        if !value.is_finite()
            || self
                .best
                .as_ref()
                .is_some_and(|best| value >= best.value - gain)
        {
            return false;
        }
        let Some(levels) = verify(self.p, &self.graph, x) else {
            return false;
        };
        self.best = Some(Incumbent {
            value,
            point,
            levels,
        });
        true
    }
}

/// Negative and positive allowances, respectively. A large term earns
/// extra room only in directions in which a continuous variable can move.
fn allowances(
    p: &Problem,
    row: &Row,
    x: &[f64],
    gradient: &BTreeMap<usize, f64>,
) -> Option<[f64; 2]> {
    if row.affine.is_some() {
        let size = crate::proof::RowSlack::new(p, row, x, true)?;
        return Some([size.allowed(TOL, false), size.allowed(TOL, true)]);
    }
    let mut norm = 0f64;
    let mut peak = row.rhs.abs();
    let mut largest = 1f64;
    let mut room = [0.; 2];
    for (&j, &g) in gradient {
        let v = p.cols.get(j)?;
        let a = *x.get(j)?;
        if !(g * a).is_finite() {
            return None;
        }
        norm = norm.max(g.abs());
        peak = peak.max((g * a).abs());
        largest = largest.max(a.abs());
        if !v.integer && v.lo != v.up {
            let positive = usize::from(g > 0.);
            let radius = 1e-9 * a.abs();
            room[positive] += g.abs() * (a - v.lo).min(radius);
            room[1 - positive] += g.abs() * (v.up - a).min(radius);
        }
    }
    Some(room.map(|r| {
        let absolute = TOL.max(r.min(1e-9 * peak));
        if 0. < norm && norm < 1. {
            absolute.min(norm * TOL.max((r / norm).min(1e-9 * largest)))
        } else {
            absolute
        }
    }))
}

/// A lost term may disappear both symbolically and at a solution, yet
/// matter at the reference start. Check the numerical residual as well.
pub(super) fn agrees(row: &Row, x: &[f64]) -> bool {
    let Some(at) = row.evaluate(x) else {
        return true;
    };
    let Some(written) = row.middle(x) else {
        return true;
    };
    let mut largest = row.rhs.abs();
    let mut norm = 0f64;
    let mut extent = 0f64;
    for (&j, &g) in at.gradient.iter() {
        largest = largest.max((g * x[j]).abs());
        norm = norm.max(g.abs());
        extent = extent.max(x[j].abs());
    }
    let mut slack = TOL.max(1e-9 * largest);
    if norm > 0. && norm < 1. {
        slack = slack.min(norm * TOL.max(1e-9 * extent));
    }
    (at.value - written).abs() <= slack.max(1e-15 * at.value.abs())
}

/// Verify the original expression, its collected version, and the actual
/// solver graph at the same point. No integer tolerance or bound projection
/// is permitted here. Free rows still have to be defined.
fn verify(p: &Problem, graph: &Program, x: &[f64]) -> Option<Vec<f64>> {
    if p.cols.len() != x.len()
        || p.cols
            .iter()
            .zip(x)
            .any(|(v, &a)| !a.is_finite() || a < v.lo || a > v.up || v.integer && a.fract() != 0.)
    {
        return None;
    }
    let mut compiled = graph.enclosures(x)?.into_iter();
    let mut levels = Vec::with_capacity(p.rows.len());
    for r in &p.rows {
        let original = r.interval(x)?;
        let folded = if r.affine.is_none() {
            Some(enclosure::original(&r.folded, x)?)
        } else {
            None
        };
        let evaluation = r.evaluate(x);
        let residual = match &evaluation {
            Some(at) => at.value,
            None => activity::value(&r.folded, x, r.line).ok()?,
        };
        if !residual.is_finite() {
            return None;
        }
        if r.sense != "n" {
            let [neg, pos] = match &evaluation {
                Some(at) => allowances(p, r, x, &at.gradient)?,
                None => [TOL; 2],
            };
            // The interval proof only allows an absolute row tolerance.
            // Match it here. Opposite free columns can be arbitrarily
            // large and still sum to zero, so a relative test alone can
            // turn an infeasible point into a spurious optimum.
            let (neg, pos) = (neg.min(TOL), pos.min(TOL));
            let holds = |[lo, hi]: [f64; 2]| {
                lo.is_finite()
                    && hi.is_finite()
                    && (r.sense == "l" || lo >= -neg)
                    && (r.sense == "g" || hi <= pos)
            };
            if !agrees(r, x)
                || !holds(original)
                || !holds(compiled.next()?)
                || !holds([residual; 2])
                || folded.is_some_and(|v| !holds(v))
            {
                return None;
            }
        }
        if !(residual + r.rhs).is_finite() {
            return None;
        }
        levels.push(if evaluation.is_some() {
            residual + r.rhs
        } else {
            UNDF
        });
    }
    Some(levels)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::Step::*;
    use crate::arithmetic::Op;
    use crate::generate::Column as Variable;

    #[test]
    fn original_folded_and_compiled_constraints_must_all_hold() {
        if !opengams_native::precise::available() {
            return;
        }
        let expression = vec![Column(0), Column(1), Function("sqr"), Binary(Op::Sub)];
        let mut p = Problem::default();
        for integer in [false, true] {
            p.cols.push(Variable {
                name: String::new(),
                key: vec![],
                lo: 0.,
                up: if integer { 3. } else { 100. },
                initial: 0.,
                integer,
            });
        }
        p.rows.push(Row {
            name: String::new(),
            key: vec![],
            sense: "e",
            expression: expression.clone(),
            folded: expression.clone(),
            affine: None,
            rhs: 0.,
            level_shift: 0.,
            line: 1,
            pair: None,
        });
        let compile = |p: &Problem| crate::nonlinear::compile(2, &p.rows, 1).unwrap();
        let correct = compile(&p);
        assert!(verify(&p, &correct, &[4., 2.]).is_some());
        // A near integer, a wrong objective, and a bound violation are
        // separate failures even when the polynomial is evaluated exactly.
        for point in [[4., 2f64.next_up()], [4.1, 2.], [16., 4.], [f64::NAN, 0.]] {
            assert!(verify(&p, &correct, &point).is_none());
        }
        let extra = [Number(1.), Binary(Op::Add)];
        p.rows[0].expression.extend(extra);
        assert!(verify(&p, &correct, &[4., 2.]).is_none());
        p.rows[0].expression = expression.clone();
        p.rows[0].folded.extend(extra);
        assert!(verify(&p, &correct, &[4., 2.]).is_none());
        let stale = compile(&p);
        p.rows[0].folded = expression;
        assert!(verify(&p, &stale, &[4., 2.]).is_none());
    }
}
