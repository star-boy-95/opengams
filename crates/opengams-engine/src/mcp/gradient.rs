//! Differentiate the original graph alongside its directed evaluation.
//! Keep the endpoint nearest zero, so uncertainty cannot buy tolerance.
mod certain;

use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::{Problem, Row};
use crate::tape::enclosure::{self, Range};
use opengams_native::precise::{Binary as B, Unary as U};
use std::collections::{BTreeMap, BTreeSet};

/// A column without a range has a slope that is not known here.
type Gradient = BTreeMap<usize, Option<Range>>;

/// The slopes that may widen a tolerance.
#[derive(Default)]
pub(crate) struct Slopes {
    pub terms: BTreeMap<usize, f64>,
    /// Slopes the solver sees. Where they count, settle them first.
    pub unsure: BTreeSet<usize>,
}
impl Slopes {
    /// Lower a slope that cancellation left behind in binary64.
    pub(crate) fn settle(&mut self, row: &Row, x: &[f64], j: usize) {
        if self.unsure.remove(&j)
            && let Some(g) = self.terms.get_mut(&j)
            && let Some(most) = row.lost_slope(x, j, *g)
        {
            *g = most;
        }
    }
}

fn partial(step: Step, args: &[Range], i: usize) -> Option<Range> {
    let a = &args[0];
    let one = Range::number(1.)?;
    match step {
        Step::Neg => one.neg(),
        Step::Binary(Op::Mul) => args[1 - i].scale(1.),
        Step::Binary(Op::Div) if i == 0 => one.binary(B::Div, &args[1]),
        Step::Binary(Op::Div) => a.neg()?.binary(B::Div, &args[1])?.binary(B::Div, &args[1]),
        Step::Binary(Op::Pow) if i == 0 => {
            let b = &args[1];
            b.binary(B::Mul, &a.binary(B::Pow, &b.binary(B::Sub, &one)?)?)
        }
        Step::Binary(Op::Pow) => a
            .binary(B::Pow, &args[1])?
            .binary(B::Mul, &a.increasing(U::Log)?),
        Step::Binary(Op::Atan2) => {
            let b = &args[1];
            let norm = a.binary(B::Mul, a)?.binary(B::Add, &b.binary(B::Mul, b)?)?;
            if i == 0 {
                b.binary(B::Div, &norm)
            } else {
                a.neg()?.binary(B::Div, &norm)
            }
        }
        Step::Binary(Op::Smooth(f)) if i == 0 && a.ends()?[0] >= args[1].ends()?[1] => {
            let inverse = one.binary(B::Div, a)?;
            if f.logarithmic() {
                inverse.binary(B::Div, &Range::number(10.)?.increasing(U::Log)?)
            } else {
                inverse.neg()?.binary(B::Div, a)
            }
        }
        Step::Function("tanh") => one.binary(
            B::Div,
            &a.abs()?
                .increasing(U::Cosh)?
                .binary(B::Pow, &Range::number(2.)?)?,
        ),
        Step::Function("loggamma") if a.ends()?[0] > 0. => a.increasing(U::Digamma),
        Step::Function("sqr") => a.scale(2.),
        Step::Function("sqrt") => one.binary(B::Div, &a.increasing(U::Sqrt)?.scale(2.)?),
        Step::Function("exp") => a.increasing(U::Exp),
        Step::Function("log") => one.binary(B::Div, a),
        Step::Function("sin") => a.trig(U::Cos),
        Step::Function("cos") => a.trig(U::Sin)?.neg(),
        Step::Function("abs") => a.sign(),
        _ => None,
    }
}

/// The written slopes, or None in the place of one that is not known.
fn enclosed(row: &Row, x: &[f64]) -> Option<BTreeMap<usize, Option<f64>>> {
    if row.affine.is_some()
        && (!opengams_native::precise::available()
            || row
                .expression
                .iter()
                .any(|op| matches!(op, Step::Absent(_))))
    {
        return Some(
            crate::proof::slopes(&row.expression)?
                .into_iter()
                .filter(|(j, _)| *j < x.len())
                .map(|(j, g)| (j, Some(g)))
                .collect(),
        );
    }
    if let Some(known) = certain::slopes(&row.expression, x) {
        return Some(known.into_iter().map(|(j, g)| (j, Some(g))).collect());
    }
    let mut stack: Vec<Gradient> = Vec::new();
    enclosure::original_with(&row.expression, x, |step, args| {
        let start = stack.len().checked_sub(args.len())?;
        let mut out = Gradient::new();
        if let Step::Column(j) = step {
            out.insert(j, Range::number(1.));
        }
        for (i, mut terms) in stack.drain(start..).enumerate() {
            if terms.is_empty() {
                continue;
            }
            match step {
                Step::Binary(Op::Add) => (),
                Step::Binary(Op::Sub) => {
                    if i == 1 {
                        for g in terms.values_mut() {
                            *g = g.as_ref().and_then(Range::neg);
                        }
                    }
                }
                _ => {
                    let d = partial(step, args, i);
                    for g in terms.values_mut() {
                        *g = g
                            .as_ref()
                            .zip(d.as_ref())
                            .and_then(|(g, d)| g.binary(B::Mul, d));
                    }
                }
            }
            if out.len() < terms.len() {
                std::mem::swap(&mut out, &mut terms);
            }
            for (j, g) in terms {
                if let Some(old) = out.get_mut(&j) {
                    *old = old
                        .as_ref()
                        .zip(g.as_ref())
                        .and_then(|(a, b)| a.binary(B::Add, b));
                } else {
                    out.insert(j, g);
                }
            }
        }
        stack.push(out);
        Some(None)
    })?;
    if stack.len() != 1 {
        return None;
    }
    let slopes = stack.pop()?.into_iter().map(|(j, g)| {
        let slope = g.and_then(|g| g.ends()).and_then(|[lo, hi]| {
            if lo > 0. {
                Some(lo)
            } else if hi < 0. {
                Some(hi)
            } else {
                (lo == hi).then_some(0.)
            }
        });
        (j, slope.filter(|g| g.is_finite()))
    });
    Some(slopes.collect())
}

/// Sound outward value-only enclosure for pure-IEEE-754 algebraic + proved
/// range-reduced `pow`/`exp`/`log` expressions. It stands in for the exact
/// range, and so there has to be one: none without MPFR, and not always with
/// the library of the browser, which refuses extreme exponents.
pub(crate) fn value_enclosure(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    if cfg!(target_family = "wasm") || !opengams_native::precise::available() {
        return None;
    }
    certain::value_only(ops, x)
}

/// What binary64 alone proves about a row of correctly rounded operations:
/// its range and every slope as written. None if a single slope is uncertain.
/// Those of the solver, which `slopes` falls back to, are no proof.
pub(crate) fn algebraic(row: &Row, x: &[f64]) -> Option<([f64; 2], Slopes)> {
    let inexact = |op: &Step| matches!(op, Step::Binary(Op::Pow) | Step::Function("exp" | "log"));
    if row.expression.iter().any(inexact) {
        return None;
    }
    let range = certain::value_only(&row.expression, x)?;
    let terms = certain::slopes(&row.expression, x)?;
    Some((
        range,
        Slopes {
            terms,
            ..Slopes::default()
        },
    ))
}

/// The slopes that `slopes` gives, if binary64 alone settles all of them.
pub(crate) fn settled(row: &Row, x: &[f64]) -> Option<Slopes> {
    let mut terms = certain::slopes(&row.expression, x)?;
    terms.retain(|_, g| *g != 0.);
    Some(Slopes {
        terms,
        ..Slopes::default()
    })
}

/// Every slope of the row as written, for a search that needs them all.
pub(crate) fn written(row: &Row, x: &[f64]) -> Option<BTreeMap<usize, f64>> {
    enclosed(row, x)?
        .into_iter()
        .filter(|(_, g)| *g != Some(0.))
        .map(|(j, g)| Some((j, g?)))
        .collect()
}

/// The written slopes, with those of the solver where a function has no
/// derivative here or its range contains zero.
pub(crate) fn slopes(row: &Row, x: &[f64]) -> Option<Slopes> {
    let mut out = Slopes::default();
    let known = enclosed(row, x);
    if let Some(known) = &known {
        for (&j, g) in known {
            if let Some(g) = g.filter(|g| *g != 0.) {
                out.terms.insert(j, g);
            }
        }
        if known.values().all(Option::is_some) {
            return Some(out);
        }
    }
    let Some(at) = row.evaluate(x) else {
        // As for sqrt(y) at y = 0. That slope earns no tolerance, but the
        // others keep theirs.
        return known.map(|_| out);
    };
    for (&j, &g) in at.gradient.iter() {
        // A column that is not in the written row at all has no slope.
        let ask = known.as_ref().is_none_or(|k| k.get(&j) == Some(&None));
        if ask && g.is_finite() {
            out.terms.insert(j, g);
            out.unsure.insert(j);
        } else if ask && known.is_none() {
            return None;
        }
    }
    Some(out)
}

/// Whether the search saw a slope that the written equations do not have.
/// Such a point is no evidence that they have no solution.
pub(crate) fn misled(p: &Problem, x: &[f64]) -> bool {
    p.rows.iter().any(|r| misled_by(p, r, x))
}

pub(crate) fn misled_by(p: &Problem, r: &Row, x: &[f64]) -> bool {
    let Some(at) = r.evaluate(x) else {
        return false;
    };
    let known = enclosed(r, x);
    let free = |j: usize| p.cols[j].lo != p.cols[j].up;
    let norm = at.gradient.values().fold(0f64, |m, g| m.max(g.abs()));
    let invented = at.gradient.iter().any(|(&j, &g)| {
        free(j)
            && g.abs() > 1e-9 * norm
            && match known.as_ref().map(|k| k.get(&j)) {
                Some(Some(Some(slope))) => slope.abs() < 0.5 * g.abs(),
                _ => r.lost_slope(x, j, g).is_some(),
            }
    });
    // Or it missed one, as in (1e16+1-1e16)*p.
    invented
        || known.is_some_and(|known| {
            let sizes = known
                .iter()
                .filter_map(|(&j, g)| Some((j, g.as_ref()?.abs())));
            let norm = sizes.clone().fold(0f64, |m, (_, g)| m.max(g));
            sizes.into_iter().any(|(j, g)| {
                let seen = at.gradient.get(&j).map_or(0., |g| g.abs());
                free(j) && g > (1e-9 * norm).max(1e-17) && seen < 0.5 * g
            })
        })
}
