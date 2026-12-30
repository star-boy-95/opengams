//! Differentiate the original graph alongside its directed evaluation.
//! Keep the endpoint nearest zero, so uncertainty cannot buy tolerance.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Row;
use crate::tape::enclosure::{self, Range};
use opengams_native::precise::{Binary as B, Unary as U};
use std::collections::BTreeMap;

type Gradient = BTreeMap<usize, Range>;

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

pub(crate) fn written(row: &Row, x: &[f64]) -> Option<BTreeMap<usize, f64>> {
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
                .collect(),
        );
    }
    let mut stack: Vec<Gradient> = Vec::new();
    enclosure::original_with(&row.expression, x, |step, args| {
        let start = stack.len().checked_sub(args.len())?;
        let mut out = Gradient::new();
        if let Step::Column(j) = step {
            out.insert(j, Range::number(1.)?);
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
                            *g = g.neg()?;
                        }
                    }
                }
                _ => {
                    let d = partial(step, args, i)?;
                    for g in terms.values_mut() {
                        *g = g.binary(B::Mul, &d)?;
                    }
                }
            }
            if out.len() < terms.len() {
                std::mem::swap(&mut out, &mut terms);
            }
            for (j, g) in terms {
                if let Some(old) = out.get_mut(&j) {
                    *old = old.binary(B::Add, &g)?;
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
    let mut grad = BTreeMap::new();
    for (j, g) in stack.pop()? {
        let [lo, hi] = g.ends()?;
        if lo > 0. || hi < 0. {
            grad.insert(j, if lo > 0. { lo } else { hi });
        } else if lo != hi {
            return None;
        }
    }
    Some(grad)
}
