//! Independent verification paths. The original expression still contains
//! all factors and offsets. The collected graph instead uses exactly the
//! coefficients and exponents that went into the solver callbacks.
mod range;

use super::{Program, Step, compile::Action, kernel::Kernel};
use crate::arithmetic::{DataFunction, Op};
use opengams_native::precise::{Binary as B, Unary as U};
pub(crate) use range::Range;

pub(crate) fn smooth_min(sine: bool, x: &Range, y: &Range, mu: &Range) -> Option<Range> {
    let d = x.binary(B::Sub, y)?;
    let size = d.abs()?;
    let [l, h] = size.ends()?;
    let [a, b] = mu.ends()?;
    if a < 0. {
        return None;
    }
    if l >= b {
        return x.binary(B::Min, y);
    }
    let z = d.binary(B::Div, mu)?;
    let n = Range::number;
    let h_z = if sine {
        // acos(-1) supplies an outward enclosure of pi itself.
        let half_pi = n(-1.)?.decreasing(U::Acos)?.scale(0.5)?;
        let c = half_pi.binary(B::Mul, &z)?.trig(U::Cos)?;
        n(1.)?.binary(B::Sub, &c.binary(B::Div, &half_pi)?)?
    } else {
        let zz = z.binary(B::Pow, &n(2.)?)?;
        let p = zz.binary(B::Mul, &n(6.)?.binary(B::Sub, &zz)?)?;
        n(3.)?.binary(B::Add, &p)?.scale(0.125)?
    };
    let value = x
        .binary(B::Add, y)?
        .binary(B::Sub, &mu.binary(B::Mul, &h_z)?)?
        .scale(0.5)?;
    if h >= a {
        Some(value.hull(x.binary(B::Min, y)?))
    } else {
        Some(value)
    }
}

pub(crate) fn apply(k: Kernel, x: &Range, y: Option<&Range>) -> Option<Range> {
    use Kernel::*;
    match k {
        SmoothMin(sine, mu) => smooth_min(sine, x, y?, &Range::number(mu)?),
        Mul => x.binary(B::Mul, y?),
        Div => x.binary(B::Div, y?),
        Pow => x.binary(B::Pow, y?),
        Atan2 => x.binary(B::Atan2, y?),
        Gamma | LogGamma => x.gamma(k == LogGamma),
        Binomial => x.binomial(y?),
        NormalCdf => x
            .neg()?
            .binary(B::Div, &Range::number(2.)?.increasing(U::Sqrt)?)?
            .decreasing(U::Erfc)?
            .scale(0.5),
        Smooth(f, s) => x.smooth(f, &Range::number(s)?),
        SignPow(p) => x.sign_power(&Range::number(p)?),
        FixedPow(p) => x.binary(B::Pow, &Range::number(p)?),
        Min => x.binary(B::Min, y?),
        Max => x.binary(B::Max, y?),
        Square => x.binary(B::Pow, &Range::number(2.)?),
        Sqrt => x.increasing(U::Sqrt),
        Exp => x.increasing(U::Exp),
        Log => x.increasing(U::Log),
        Log2 => x.increasing(U::Log2),
        Log10 => x.increasing(U::Log10),
        Abs => x.abs(),
        Sin => x.trig(U::Sin),
        Cos => x.trig(U::Cos),
        Tan => x.trig(U::Tan),
        Asin => x.increasing(U::Asin),
        Acos => x.decreasing(U::Acos),
        Atan => x.increasing(U::Atan),
        Sinh => x.increasing(U::Sinh),
        Cosh => x.abs()?.increasing(U::Cosh),
        Tanh => x.increasing(U::Tanh),
        Sigmoid => {
            let one = Range::number(1.)?;
            one.binary(B::Div, &one.binary(B::Add, &x.neg()?.increasing(U::Exp)?)?)
        }
        Entropy if x.ends()? == [0., 0.] => Range::number(0.),
        Entropy => x.binary(B::Mul, &x.increasing(U::Log)?)?.neg(),
    }
}

pub(crate) fn function(name: &str, a: &Range) -> Option<Range> {
    Some(match name {
        "sign" => a.sign()?,
        "fact" => a.binary(B::Add, &Range::number(1.)?)?.gamma(false)?,
        "floor" => a.increasing(U::Floor)?,
        "ceil" => a.increasing(U::Ceil)?,
        "trunc" => a.increasing(U::Trunc)?,
        "round" => a.increasing(U::Round)?,
        "frac" => a.binary(B::Sub, &a.increasing(U::Trunc)?)?,
        _ => apply(Kernel::unary(name)?, a, None)?,
    })
}

/// The quotient inside a remainder is truncated before rounding to
/// binary64. Only the complete data operation has an observed result.
pub(crate) fn data_function(op: DataFunction, a: &Range, b: &Range) -> Option<Range> {
    match op {
        DataFunction::Remainder => {
            let quotient = a.binary(B::Div, b)?.increasing(U::Trunc)?;
            a.binary(B::Sub, &b.binary(B::Mul, &quotient)?)
        }
        DataFunction::RoundDigits if b.point() && b.ends()?.iter().all(|n| n.abs() <= 400.) => {
            let digits = b.increasing(U::Trunc)?;
            let scale = Range::number(10.)?.binary(B::Pow, &digits.abs()?)?;
            let (shift, restore) = if digits.ends()?[1] < 0. {
                (B::Div, B::Mul)
            } else {
                (B::Mul, B::Div)
            };
            a.binary(shift, &scale)?
                .increasing(U::Round)?
                .binary(restore, &scale)
        }
        DataFunction::RoundDigits => None,
        DataFunction::Div0 if b.ends()? == [0., 0.] => Range::number(1e299),
        DataFunction::Div0 => a.binary(B::Div, b),
        DataFunction::CvPower if a.ends()? == [0., 0.] => Range::number(0.),
        DataFunction::CvPower if a.ends()?[0] > 0. || b.ends()?[0] > 0. => a.binary(B::Pow, b),
        DataFunction::CvPower => None,
        DataFunction::LinearExp | DataFunction::QuadraticExp => {
            a.continued_exp(b, op == DataFunction::QuadraticExp)
        }
    }
}

pub fn original(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    original_with(ops, x, |_, _| Some(None))
}

/// The directed evaluation alone: it may refuse a candidate, but never confirm one.
pub(crate) fn directed(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    evaluate(ops, x, None, false, |_, _| Some(None))
}

/// Include additional uncertainty at individual operations. Always
/// retain the outward MPFR enclosure of the operation itself.
pub(crate) fn original_with(
    ops: &[Step],
    x: &[f64],
    uncertainty: impl FnMut(Step, &[Range]) -> Option<Option<Range>>,
) -> Option<[f64; 2]> {
    evaluate(ops, x, None, true, uncertainty)
}

/// Evaluate the written expression for every possible value of a column
/// removed by the collector. Reject missing, empty and unbounded boxes.
pub(crate) fn original_in_box(
    ops: &[Step],
    x: &[f64],
    omitted: &std::collections::BTreeMap<usize, [f64; 2]>,
) -> Option<[f64; 2]> {
    evaluate(ops, x, Some(omitted), true, |_, _| Some(None))
}

/// Disagreement at one point rules out an unchanged equation. For this
/// negative test compare the directed evaluation alone with the folded
/// form. The hull with the rounded step could mask a lost branch. The
/// narrower interval must never be used to confirm a candidate.
pub(crate) fn disagrees(ops: &[Step], folded: &[Step], x: &[f64], tolerance: f64) -> bool {
    let Some([a, b]) = evaluate(ops, x, None, false, |_, _| Some(None))
        .or_else(|| crate::proof::affine_enclosure(ops, x))
    else {
        return false;
    };
    original(folded, x).is_some_and(|[c, d]| (a - d).max(c - b).next_down() > tolerance)
}

pub(crate) fn include_observed(value: Range, ops: &[Step], budget: &mut usize) -> Option<Range> {
    let rounded = crate::algebra::activity::data_value(ops, budget)?;
    Some(value.hull(Range::number(rounded)?))
}

fn evaluate(
    ops: &[Step],
    x: &[f64],
    omitted: Option<&std::collections::BTreeMap<usize, [f64; 2]>>,
    include_steps: bool,
    mut uncertainty: impl FnMut(Step, &[Range]) -> Option<Option<Range>>,
) -> Option<[f64; 2]> {
    let mut stack: Vec<Range> = Vec::new();
    let mut budget = ops.len().saturating_mul(8);
    for (i, &step) in ops.iter().enumerate() {
        let start = stack.len().checked_sub(step.arity())?;
        let extra = uncertainty(step, &stack[start..])?;
        let v = match step {
            Step::Number(x) => Range::number(x)?,
            Step::Column(j) => Range::number(*x.get(j)?)?,
            Step::Absent(j) => {
                let Some(boxes) = omitted else {
                    return crate::proof::affine_enclosure(ops, x);
                };
                let &[lo, hi] = boxes.get(&j)?;
                if lo > hi || !lo.is_finite() || !hi.is_finite() {
                    return None;
                }
                Range::number(lo)?.hull(Range::number(hi)?)
            }
            Step::Neg => stack.pop()?.neg()?,
            Step::Binary(Op::Data(f)) => {
                let b = stack.pop()?;
                data_function(f, &stack.pop()?, &b)?
            }
            Step::Binary(Op::Binomial) => {
                let k = stack.pop()?;
                stack.pop()?.binomial(&k)?
            }
            Step::Binary(Op::Smooth(f)) => {
                let s = stack.pop()?;
                stack.pop()?.smooth(f, &s)?
            }
            Step::Binary(Op::SignPow) => {
                let b = stack.pop()?;
                stack.pop()?.sign_power(&b)?
            }
            Step::Binary(op) => {
                let k = match op {
                    Op::Add => B::Add,
                    Op::Sub => B::Sub,
                    Op::Mul => B::Mul,
                    Op::Div => B::Div,
                    Op::Pow => B::Pow,
                    Op::Atan2 => B::Atan2,
                    _ => return None,
                };
                let b = stack.pop()?;
                stack.pop()?.binary(k, &b)?
            }
            Step::SmoothMin(sine) => {
                let mu = stack.pop()?;
                let b = stack.pop()?;
                smooth_min(sine, &stack.pop()?, &b, &mu)?
            }
            Step::Extremum(minimum) => {
                let b = stack.pop()?;
                stack
                    .pop()?
                    .binary(if minimum { B::Min } else { B::Max }, &b)?
            }
            Step::Function(name) => {
                let a = stack.pop()?;
                function(name, &a)?
            }
        };
        if stack.len() >= super::LIMIT {
            return None;
        }
        let v = if include_steps && step.discontinuous() {
            include_observed(v, &ops[..=i], &mut budget)?
        } else {
            v
        };
        stack.push(if let Some(e) = extra { v.hull(e) } else { v });
    }
    if stack.len() != 1 {
        return None;
    }
    stack.pop()?.ends()
}

// The compiler appends one complete row at a time. Only input columns
// are shared between rows. Materialize those on demand, and release a
// row's MPFR temporaries as soon as its root has been rounded outwards.
struct RowValues<'a> {
    point: &'a [f64],
    start: usize,
    saved: Vec<Range>,
}

impl RowValues<'_> {
    fn with<T>(&self, j: usize, f: impl FnOnce(&Range) -> Option<T>) -> Option<T> {
        if let Some(&v) = self.point.get(j) {
            f(&Range::number(v)?)
        } else {
            // A cross-row reference other than an input must not
            // accidentally read a slot in the current row.
            f(self.saved.get(j.checked_sub(self.start)?)?)
        }
    }

    fn evaluate(&self, action: Action, terms: &[(usize, f64)]) -> Option<Range> {
        match action {
            Action::Input => None,
            Action::Constant(c) => Range::number(c),
            Action::Sum {
                constant,
                start,
                end,
            } => {
                let mut sum = Range::number(constant)?;
                for &(j, c) in terms.get(start..end)? {
                    let term = self.with(j, |v| v.scale(c))?;
                    sum = sum.binary(B::Add, &term)?;
                }
                Some(sum)
            }
            Action::Apply(k, a, b) => self.with(a, |x| match b {
                Some(j) => self.with(j, |y| apply(k, x, Some(y))),
                None => apply(k, x, None),
            }),
        }
    }
}

impl Program {
    pub fn enclosures(&self, x: &[f64]) -> Option<Vec<[f64; 2]>> {
        let inputs = self
            .actions
            .iter()
            .take_while(|op| matches!(op, Action::Input))
            .count();
        if inputs != x.len() || x.iter().any(|v| !v.is_finite()) {
            return None;
        }
        let mut row = RowValues {
            point: x,
            start: inputs,
            saved: Vec::new(),
        };
        let mut result = Vec::with_capacity(self.topology.roots.len());
        for &root in &self.topology.roots {
            if root >= inputs {
                for &op in self.actions.get(row.start..=root)? {
                    row.saved.push(row.evaluate(op, &self.terms)?);
                }
            }
            result.push(row.with(root, Range::ends)?);
            row.start += row.saved.len();
            row.saved.clear();
        }
        (row.start == self.actions.len()).then_some(result)
    }
}

#[cfg(test)]
mod tests {
    use super::super::Builder;
    use super::*;
    use Step::*;
    #[test]
    fn a_missing_base_ranges_over_the_declared_box() {
        if !opengams_native::precise::available() {
            return;
        }
        let ops = [
            Column(0),
            Absent(8),
            Number(2.),
            Binary(Op::Pow),
            Binary(Op::Mul),
        ];
        let mut boxes = std::collections::BTreeMap::new();
        let interval = |b: &_| original_in_box(&ops, &[-2.], b);
        assert!(interval(&boxes).is_none());
        for bounds in [[2., 1.], [1., f64::INFINITY]] {
            boxes.insert(8, bounds);
            assert!(interval(&boxes).is_none());
        }
        boxes.insert(8, [2., 4.]);
        assert_eq!(interval(&boxes), Some([-32., -8.]));
    }

    #[test]
    fn a_rounded_step_encloses_both_sides_before_outer_arithmetic() {
        if !opengams_native::precise::available() {
            return;
        }
        for name in ["sign", "floor", "ceil", "trunc", "round"] {
            let ops = [
                Number(1e16),
                Number(1.),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Sub),
                Function(name),
                Number(-3.),
                Binary(Op::Mul),
                Number(4.),
                Binary(Op::Add),
            ];
            assert_eq!(original(&ops, &[]), Some([1., 4.]));
            assert!(crate::proof::affine_enclosure(&ops, &[]).is_none());
        }
        let ops = [Number(2.5), Function("round"), Number(3.), Binary(Op::Sub)];
        assert_eq!(original(&ops, &[]), Some([0., 0.]));
        assert_eq!(crate::proof::affine_enclosure(&ops, &[]), Some([0., 0.]));
    }

    #[test]
    fn continuations_use_the_threshold_as_written() {
        if !opengams_native::precise::available() {
            return;
        }
        use crate::arithmetic::Smoothing::*;
        let ops = [
            Number(0.),
            Number(1e16),
            Number(2.),
            Binary(Op::Add),
            Number(1.),
            Binary(Op::Sub),
            Number(1e16),
            Binary(Op::Sub),
            Binary(Op::Smooth(QuadraticReciprocal)),
        ];
        assert_eq!(original(&ops, &[]), Some([3., 3.]));
        let op = Binary(Op::Smooth(LinearLog));
        assert_eq!(
            original(&[Number(10.), Number(1.), op], &[]),
            Some([1., 1.])
        );
        assert!(original(&[Number(10.), Number(0.), op], &[]).is_none());
    }
    #[test]
    fn gamma_and_probability_bounds_are_independent_of_scalar_roundoff() {
        if !opengams_native::precise::available() {
            return;
        }
        let eval = |f| original(&[Column(0), Function(f)], &[0.5]).unwrap();
        let [lo, hi] = eval("gamma");
        assert!(lo <= std::f64::consts::PI.sqrt() && hi >= std::f64::consts::PI.sqrt());
        let [lo, hi] = eval("loggamma");
        assert!(lo <= 0.5723649429247001 && hi >= 0.5723649429247001);
        let [lo, hi] = eval("errorf");
        assert!(lo <= 0.6914624612740131 && hi >= 0.6914624612740131);
        let [lo, hi] = original(&[Number(10.), Number(3.), Binary(Op::Binomial)], &[]).unwrap();
        assert!(lo <= 120. && 120. <= hi && hi - lo < 1e-12);
        assert!(original(&[Number(-1.), Function("gamma")], &[]).is_none());
        assert!(original(&[Number(-0.25), Function("loggamma")], &[]).is_none());
    }
    #[test]
    fn signed_power_and_angle_cover_negative_arguments_and_the_axis() {
        if !opengams_native::precise::available() {
            return;
        }
        assert_eq!(
            original(&[Number(-3.), Number(2.), Binary(Op::SignPow)], &[]),
            Some([-9., -9.])
        );
        let angle = [Column(0), Column(1), Binary(Op::Atan2)];
        for y in [0., -0., -1., 1.] {
            let [lo, hi] = original(&angle, &[y, -1.]).unwrap();
            let a = (y + 0.).atan2(-1.);
            assert!(lo <= a && a <= hi && hi - lo <= a.abs() * 1e-15);
        }
        assert!(original(&angle, &[0., 0.]).is_none());
    }
    #[test]
    fn row_temporaries_are_independent_even_with_repeated_input_roots() {
        if !opengams_native::precise::available() {
            return;
        }
        let mut b = Builder::new(3).unwrap();
        let mut expected = Vec::new();
        let x = [2., 3., 5.];
        for i in 0..128 {
            for ops in [
                vec![Column(1)],
                vec![Column(0), Function("sqr"), Column(2), Binary(Op::Add)],
                vec![Column(1)],
                vec![
                    Column(1),
                    Number(i as f64),
                    Binary(Op::Add),
                    Function("log"),
                ],
                vec![
                    Column(0),
                    Function("sqr"),
                    Column(2),
                    Function("sqrt"),
                    Binary(Op::Mul),
                ],
            ] {
                b.expression(&ops).unwrap();
                expected.push(original(&ops, &x).unwrap());
            }
        }
        let graph = b.finish().unwrap();
        assert_eq!(graph.enclosures(&x).unwrap(), expected);
        assert!(graph.enclosures(&x[..2]).is_none());
        assert!(graph.enclosures(&[2., 3., 5., 7.]).is_none());
        assert!(graph.enclosures(&[2., 3., -1.]).is_none());
    }

    #[test]
    fn smoothing_retains_the_original_width() {
        if !opengams_native::precise::available() {
            return;
        }
        let ops = [
            Number(0.),
            Number(0.),
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            SmoothMin(false),
        ];
        assert_eq!(original(&ops, &[]), Some([-0.1875, -0.1875]));
        let mut b = Builder::new(0).unwrap();
        b.expression(&ops).unwrap();
        assert_eq!(b.finish().unwrap().enclosures(&[]).unwrap(), [[0., 0.]]);
    }
    #[test]
    fn folded_and_unfolded_residuals_can_disagree() {
        if !opengams_native::precise::available() {
            return;
        }
        let ops = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Column(0),
            Function("sqr"),
            Binary(Op::Add),
        ];
        let mut b = Builder::new(1).unwrap();
        b.expression(&ops).unwrap();
        let p = b.finish().unwrap();
        assert_eq!(p.enclosures(&[0.]).unwrap(), [[0., 0.]]);
        assert_eq!(original(&ops, &[0.]), Some([1., 1.]));
        assert_eq!(p.enclosures(&[]), None);
        assert_eq!(original(&[Column(2)], &[1.]), None);
        assert_eq!(
            original(&[Absent(0), Absent(1), Binary(Op::Sub)], &[]),
            None
        );
        assert_eq!(
            original(&[Absent(0), Absent(0), Binary(Op::Sub)], &[]),
            Some([0., 0.])
        );
    }
    #[test]
    fn precise_nonlinear_identities() {
        if !opengams_native::precise::available() {
            return;
        }
        let ops = [
            Column(0),
            Function("sin"),
            Function("sqr"),
            Column(0),
            Function("cos"),
            Function("sqr"),
            Binary(Op::Add),
            Number(1.),
            Binary(Op::Sub),
        ];
        for x in [0.71, 1e16, -1e20] {
            let [l, h] = original(&ops, &[x]).unwrap();
            assert!(l <= 0. && h >= 0. && h - l < 1e-100);
        }
        let ops = [Column(0), Function("log"), Function("exp")];
        let [l, h] = original(&ops, &[2.]).unwrap();
        assert!(l <= 2. && h >= 2.);
        assert_eq!(original(&ops, &[0.]), None);
        let ops = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Function("sign"),
        ];
        assert_eq!(original(&ops, &[]), Some([0., 1.]));
    }
}
