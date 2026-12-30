//! Complementarity is a property of the original rows. A small merit
//! on a scaled or folded system is never a certificate.
use crate::generate::{Column, Problem, Row, residual::ulp};
use crate::proof::uncertainty;
use std::collections::BTreeMap;

const TOL: f64 = 1e-6;

#[derive(Default, Debug)]
pub(crate) struct Failures {
    pub count: usize,
    pub total: f64,
    pub worst: f64,
    unsettled: bool,
}
impl Failures {
    fn record(&mut self, amount: f64) {
        if amount <= 0. {
            self.unsettled = true;
            return;
        }
        self.count += 1;
        self.total += amount;
        self.worst = self.worst.max(amount);
    }
    pub fn clean(&self) -> bool {
        self.count == 0 && !self.unsettled
    }
}

fn step(v: &Column) -> f64 {
    TOL.min(1e-3 * (v.up - v.lo))
}

/// A tiny slope narrows the allowed absolute residual. A large slope on
/// a different variable pinned at its bound cannot mask a violation. One
/// on a different variable between its bounds excuses a residual that is
/// small against the terms of the equation at this point, not another.
pub(crate) fn zero_tolerance(p: &Problem, r: &Row, grad: &BTreeMap<usize, f64>, x: &[f64]) -> f64 {
    let own = r.pair;
    if own.is_none()
        && r.affine
            .as_ref()
            .is_some_and(|a| a.terms.keys().all(|&j| p.cols[j].lo == p.cols[j].up))
    {
        return TOL;
    }
    let limit = own.map_or(TOL, |j| step(&p.cols[j]));
    let (mut inside, mut any) = (0f64, 0f64);
    let mut change_own = 0f64;
    for (&j, &g) in grad {
        let v = &p.cols[j];
        if v.lo == v.up {
            continue;
        }
        let change = g.abs() * step(v).min(limit);
        any = any.max(change);
        if own == Some(j) {
            change_own = change;
        }
        if own == Some(j) || v.lo < x[j] && x[j] < v.up {
            inside = inside.max(change);
        }
    }
    let allowed = TOL.min(if inside == 0. { any } else { inside });
    if own.is_none() || allowed <= change_own {
        return allowed;
    }
    let terms = grad
        .iter()
        .map(|(&j, &g)| (g * x[j]).abs())
        .fold(r.rhs.abs(), f64::max)
        .max(uncertainty::peak(r, x).unwrap_or(f64::INFINITY));
    allowed.min(change_own.max(TOL * terms).max(1e-3 * TOL))
}

fn allowance(dist: f64, near: f64, tol: f64) -> f64 {
    if dist > near {
        tol
    } else if dist > 0. {
        tol.max(TOL / dist)
    } else {
        f64::INFINITY
    }
}

fn check(p: &Problem, x: &[f64], last_digit: bool, first: bool) -> Option<Failures> {
    if x.len() != p.cols.len() || !x.iter().all(|v| v.is_finite()) {
        return None;
    }
    let mut failures = Failures::default();
    for (col, &v) in p.cols.iter().zip(x) {
        let outside = (col.lo - v).max(v - col.up);
        if outside > 0. {
            failures.record(outside);
            if first {
                return Some(failures);
            }
        }
    }
    let mut held = None;
    for r in &p.rows {
        if r.pair.is_some_and(|j| p.cols[j].lo == p.cols[j].up) {
            continue;
        }
        let [lo, hi] = r.interval(x)?;
        if lo == 0. && hi == 0. {
            continue;
        }
        let eval = r.evaluate(x)?;
        let grad = &eval.gradient;
        if !grad.values().all(|v| v.is_finite()) {
            return None;
        }
        let mut tol = zero_tolerance(p, r, grad, x);
        if last_digit {
            tol += grad
                .iter()
                .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up)
                .map(|(&j, &g)| g.abs() * ulp(x[j]))
                .sum::<f64>();
        }
        let (low, high) = if let Some(j) = r.pair {
            let v = &p.cols[j];
            let near = step(v);
            (
                -allowance(v.up - x[j], near, tol),
                allowance(x[j] - v.lo, near, tol),
            )
        } else {
            (-tol, tol)
        };
        if low <= lo && hi <= high {
            if let Some(j) = r.pair
                && (hi > tol || lo < -tol)
            {
                let v = &p.cols[j];
                let bound = if hi > tol { v.lo } else { v.up };
                if x[j] != bound {
                    held.get_or_insert_with(|| x.to_vec())[j] = bound;
                }
            }
        } else {
            let gap = if hi >= low && lo <= high {
                0.
            } else if let Some(j) = r.pair {
                let v = &p.cols[j];
                lo.max(-hi)
                    .min(if lo > 0. { x[j] - v.lo } else { v.up - x[j] })
            } else {
                lo.max(-hi)
            };
            failures.record(gap);
            if first {
                return Some(failures);
            }
        }
    }
    // A row like p**(-0.5) near zero must not certify p at zero.
    // Until a finite limiting value can be proved, decline these points.
    if let Some(at_bounds) = held {
        for r in &p.rows {
            if !r.pair.is_some_and(|j| p.cols[j].lo == p.cols[j].up) {
                r.interval(&at_bounds)?;
            }
        }
    }
    Some(failures)
}

pub(crate) fn failures(p: &Problem, x: &[f64]) -> Option<Failures> {
    check(p, x, false, false)
}
pub fn solved(p: &Problem, x: &[f64]) -> bool {
    check(p, x, false, true).is_some_and(|f| f.clean())
}
pub fn undecided(p: &Problem, x: &[f64]) -> bool {
    failures(p, x).is_some_and(|v| {
        !v.clean() && (v.worst == 0. || check(p, x, true, true).is_some_and(|f| f.clean()))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::Step::{Binary, Column as Variable, Number};
    use crate::arithmetic::Op;
    #[test]
    fn exact_bound_signs_and_small_slopes() {
        if !opengams_native::precise::available() {
            return;
        }
        let expr = vec![Variable(0), Number(1e-12), Binary(Op::Mul)];
        let mut p = Problem {
            cols: vec![Column {
                name: "x".into(),
                key: vec![],
                lo: 0.,
                up: 1.,
                initial: 0.,
                integer: false,
            }],
            rows: vec![Row {
                name: "e".into(),
                key: vec![],
                sense: "e",
                expression: expr.clone(),
                folded: expr,
                level_shift: 0.,
                affine: None,
                rhs: 0.,
                line: 1,
                pair: Some(0),
            }],
            ..Default::default()
        };
        assert!(solved(&p, &[0.]));
        assert!(!solved(&p, &[0.1]));
        assert!(!solved(&p, &[-1e-15]));
        p.rows[0].expression = vec![
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
        ];
        assert!(!solved(&p, &[1.]));
        assert!(solved(&p, &[0.]));
        p.rows[0].expression = vec![Variable(0), Number(-0.5), Binary(Op::Pow)];
        assert!(!solved(&p, &[1e-14]));
    }

    #[test]
    fn a_large_slope_on_another_variable_excuses_only_small_residuals() {
        if !opengams_native::precise::available() {
            return;
        }
        // With y=0 the second row is negative for every x in [0,1].
        for (shift, at_zero) in [("5e-7", false), ("0", true)] {
            let out = crate::run(&crate::Job {
                source: format!(
                    "variable y; positive variable x; x.up=1; equations a,b;
                     a.. y=e=0; b.. 1e6*y+1e-8*x-{shift}=e=0;
                     model m/a.y,b.x/; solve m using mcp;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], 1, "{out}");
            assert_eq!(result["primal"][1] == 0., at_zero, "{out}");
        }
    }
}
