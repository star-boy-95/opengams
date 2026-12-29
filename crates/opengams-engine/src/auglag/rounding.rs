//! Bound the effect of constant folding through matching nonlinear calls.
//! Only ordinary rounding is eligible here. A missing coefficient, a
//! different operator or an unbounded effect needs a separate proof.
use super::{Problem, Row};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::proof;
use crate::tape::enclosure::{self, Range};
use opengams_native::precise::Binary as B;

struct Effect {
    span: Option<Range>,
    error: f64,
}

fn interval([lo, hi]: [f64; 2]) -> Option<Range> {
    Some(Range::number(lo)?.hull(Range::number(hi)?))
}

fn magnitude(span: &Option<Range>) -> Option<f64> {
    let [a, b] = span.as_ref()?.ends()?;
    Some(a.abs().max(b.abs()))
}

fn plus(a: f64, b: f64) -> f64 {
    if a == 0. || b == 0. {
        a + b
    } else {
        (a + b).next_up()
    }
}

fn times(error: f64, span: &Option<Range>) -> Option<f64> {
    if error == 0. {
        Some(0.)
    } else {
        Some((error * magnitude(span)?).next_up())
    }
}

fn half(ops: &[Step]) -> Option<(&[Step], &[Step])> {
    let mut need = 1_usize;
    for (i, s) in ops.iter().enumerate().rev() {
        need = need - 1 + s.arity();
        if need == 0 {
            return Some(ops.split_at(i));
        }
    }
    None
}

struct Check {
    bounds: Vec<[f64; 2]>,
    zero: Vec<f64>,
    budget: usize,
}

impl Check {
    fn affine(&self, a: &[Step], b: &[Step]) -> Option<Effect> {
        let coeff = proof::slopes(b)?;
        let mut diff = a.to_vec();
        diff.extend_from_slice(b);
        diff.push(Step::Binary(Op::Sub));
        let changes = proof::slopes(&diff)?;
        let [lo, hi] = proof::affine_enclosure(&diff, &self.zero)?;
        let mut error = lo.abs().max(hi.abs());
        if error != 0. {
            let [l, h] = proof::affine_enclosure(b, &self.zero)?;
            if l <= 0. && h >= 0. || error > 1e-12 * l.abs().min(h.abs()) {
                return None;
            }
        }
        for (j, change) in changes {
            let index = coeff.binary_search_by_key(&j, |&(k, _)| k).ok()?;
            let value = coeff[index].1;
            if change == 0. || change.abs().next_up() > 1e-12 * value.abs().next_down() {
                return None;
            }
            let [lo, hi] = *self.bounds.get(j)?;
            error = plus(
                error,
                (change.abs().next_up() * lo.abs().max(hi.abs())).next_up(),
            );
        }
        let span = proof::affine_box(a, &self.bounds)
            .and_then(interval)
            .zip(proof::affine_box(b, &self.bounds).and_then(interval))
            .map(|(x, y)| x.hull(y));
        Some(Effect { span, error })
    }

    fn pair(&mut self, a: &[Step], b: &[Step], depth: usize) -> Option<Effect> {
        if depth > 64 {
            return None;
        }
        self.budget = self.budget.checked_sub(a.len() + b.len())?;
        let scalar = |ops: &[Step]| {
            !ops.iter()
                .any(|s| matches!(s, Step::Column(_) | Step::Absent(_)))
        };
        if scalar(a) && scalar(b) {
            let [l, h] = enclosure::original(a, &[])?;
            let [v, w] = enclosure::original(b, &[])?;
            if v != w {
                return None;
            }
            let mut error = (l - v).abs().max((h - v).abs());
            if error != 0. {
                error = error.next_up();
                if error > 1e-12 * v.abs() {
                    return None;
                }
            }
            return Some(Effect {
                span: interval([l.min(v), h.max(v)]),
                error,
            });
        }
        if let Some(result) = self.affine(a, b) {
            return Some(result);
        }
        let (&op, a) = a.split_last()?;
        let (&other, b) = b.split_last()?;
        if op != other {
            return None;
        }
        if matches!(op, Step::Function(_) | Step::Neg) {
            let arg = self.pair(a, b, depth + 1)?;
            let e = arg.error;
            return match op {
                Step::Neg => Some(Effect {
                    span: arg.span.and_then(|v| v.neg()),
                    error: e,
                }),
                Step::Function("sqr") => {
                    let change = times(e, &arg.span)?;
                    let span = arg.span.and_then(|s| s.binary(B::Pow, &Range::number(2.)?));
                    Some(Effect {
                        span,
                        error: change * 2.,
                    })
                }
                Step::Function("log") => {
                    let [lo, _] = arg.span.as_ref()?.ends()?;
                    if lo <= 0. {
                        // A positive binary64 input, or a positive
                        // difference of two of them, is at least 2^-1074.
                        // A nearby box may also contain invalid inputs.
                        let simple = matches!(
                            a,
                            [Step::Column(_)]
                                | [Step::Number(_), Step::Column(_), Step::Binary(Op::Sub)]
                        );
                        if e != 0. || !simple {
                            return None;
                        }
                        return Some(Effect {
                            span: interval([-746., 746.]),
                            error: 0.,
                        });
                    }
                    let span = arg.span?.increasing(opengams_native::precise::Unary::Log);
                    Some(Effect {
                        span,
                        error: if e == 0. { 0. } else { (e / lo).next_up() },
                    })
                }
                _ if e == 0. => Some(Effect {
                    span: None,
                    error: 0.,
                }),
                _ => None,
            };
        }
        if !matches!(op, Step::Binary(_)) {
            return None;
        }
        let (ax, ay) = half(a)?;
        let (bx, by) = half(b)?;
        let x = self.pair(ax, bx, depth + 1)?;
        let y = self.pair(ay, by, depth + 1)?;
        let (operation, error) = match op {
            Step::Binary(Op::Add) => (B::Add, plus(x.error, y.error)),
            Step::Binary(Op::Sub) => (B::Sub, plus(x.error, y.error)),
            Step::Binary(Op::Mul) => (
                B::Mul,
                plus(times(x.error, &y.span)?, times(y.error, &x.span)?),
            ),
            Step::Binary(Op::Atan2) if x.error == 0. && y.error == 0. => {
                return Some(Effect {
                    span: interval([-4., 4.]),
                    error: 0.,
                });
            }
            _ => return None,
        };
        let span = x
            .span
            .zip(y.span)
            .and_then(|(a, b)| a.binary(operation, &b));
        Some(Effect { span, error })
    }
}

pub(super) fn bounded(p: &Problem, r: &Row, x: &[f64], tolerance: f64, local: bool) -> bool {
    if r.expression.len() + r.folded.len() > 4096 || p.cols.len() > 4096 {
        return false;
    }
    let bounds = p
        .cols
        .iter()
        .zip(x)
        .map(|(v, &a)| {
            if !local {
                return [v.lo, v.up];
            }
            let radius = if a == 0. { 1e-3 } else { 0.5 * a.abs() };
            [
                (a - radius).next_down().max(v.lo).min(a),
                (a + radius).next_up().min(v.up).max(a),
            ]
        })
        .collect();
    let mut check = Check {
        bounds,
        zero: vec![0.; x.len()],
        budget: 65_536,
    };
    check
        .pair(&r.expression, &r.folded, 0)
        .is_some_and(|p| p.error.is_finite() && p.error <= tolerance)
}

/// Evaluation order matters even when both trees are identical. In
/// (sqr(x) + 1e16) - 1e16 the constants agree exactly, but the floating
/// sum can lose the entire quadratic. Track the largest *additive* term
/// up to each nonlinear call and through constant multipliers.
#[derive(Clone, Copy, Default)]
struct Sum {
    offset: f64,
    peak: f64,
    variable: bool,
    nonlinear: bool,
}

impl Sum {
    fn scaled(self, k: f64) -> Self {
        Self {
            offset: self.offset * k,
            peak: self.peak * k.abs(),
            ..self
        }
    }

    fn intact(self, tolerance: f64) -> bool {
        self.offset.is_finite()
            && self.peak.is_finite()
            && (!self.nonlinear
                || self.offset.abs() >= 1e-6 * self.peak
                || self.peak * f64::EPSILON <= tolerance.min(1e-9))
    }
}

pub(super) fn retained(ops: &[Step], tolerance: f64) -> Option<bool> {
    let mut stack = Vec::<Sum>::new();
    for &op in ops {
        let term = match op {
            Step::Number(offset) => Sum {
                offset,
                ..Sum::default()
            },
            Step::Column(_) => Sum {
                variable: true,
                ..Sum::default()
            },
            Step::Absent(_) => return None,
            Step::Neg => stack.pop()?.scaled(-1.),
            Step::Binary(Op::Add | Op::Sub) => {
                let b = stack.pop()?;
                let a = stack.pop()?;
                Sum {
                    offset: if op == Step::Binary(Op::Add) {
                        a.offset + b.offset
                    } else {
                        a.offset - b.offset
                    },
                    peak: a.peak.max(b.peak).max(a.offset.abs()).max(b.offset.abs()),
                    variable: a.variable || b.variable,
                    nonlinear: a.nonlinear || b.nonlinear,
                }
            }
            _ => {
                let start = stack.len().checked_sub(op.arity())?;
                let args = &stack[start..];
                let value = match (op, args) {
                    (Step::Binary(Op::Mul), [a, b]) if !a.variable => b.scaled(a.offset),
                    (Step::Binary(Op::Mul), [a, b]) if !b.variable => a.scaled(b.offset),
                    (Step::Binary(Op::Div), [a, b]) if !b.variable => a.scaled(1. / b.offset),
                    _ => {
                        if !args.iter().all(|a| a.intact(tolerance)) {
                            return Some(false);
                        }
                        Sum {
                            variable: true,
                            nonlinear: true,
                            ..Sum::default()
                        }
                    }
                };
                stack.truncate(start);
                value
            }
        };
        stack.push(term);
    }
    let [result] = stack.as_slice() else {
        return None;
    };
    Some(result.intact(tolerance))
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn propagate_rounding_only_through_proved_domains() {
        let mut check = Check {
            bounds: vec![[0.1, 1.]],
            zero: vec![0.],
            budget: 10000,
        };
        let source = [
            Column(0),
            Function("log"),
            Number(0.05),
            Function("log"),
            Binary(Op::Sub),
            Function("sqr"),
        ];
        let mut folded = [
            Column(0),
            Function("log"),
            Number(0.05_f64.ln()),
            Binary(Op::Sub),
            Function("sqr"),
        ];
        let e = check.pair(&source, &folded, 0).unwrap().error;
        assert!(e > 0. && e < 1e-12);
        folded[2] = Number(-3.);
        assert!(check.pair(&source, &folded, 0).is_none());
    }

    #[test]
    fn absent_or_lost_coefficients_cannot_be_roundoff() {
        let mut check = Check {
            bounds: vec![[0., 1.]],
            zero: vec![0.],
            budget: 10000,
        };
        let source = [
            Column(0),
            Number(1e-50),
            Binary(Op::Mul),
            Number(1.),
            Binary(Op::Add),
        ];
        assert!(check.pair(&source, &[Number(1.)], 0).is_none());
    }
}
