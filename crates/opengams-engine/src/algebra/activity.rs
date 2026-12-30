//! Equation activity follows the folded expression tree. The derivative
//! schedule can regroup sums, so its roundoff is not suitable for .l.
use super::{Op, Step};
use crate::arithmetic;
use crate::error::{Diagnostic, Result};
use crate::tape::kernel::Kernel;
use num_rational::BigRational;
use num_traits::ToPrimitive;
use std::collections::BTreeMap;

/// Evaluate the folded tree without regrouping additions or products.
pub fn value(steps: &[Step], x: &[f64], line: usize) -> Result<f64> {
    forward(steps, x, line, |_| {})
}

/// A data expression can contain infinities. Diagnose its completed
/// value, including its sign, before handing it to the finite solver.
/// The separate collection and verification passes still inspect the
/// operands. Never use this rule to evaluate a candidate.
pub(crate) fn constant(steps: &[Step], line: usize) -> Result<f64> {
    let value = evaluate::<true>(steps, &[], line, |_| {})?;
    if !value.is_finite() {
        return Err(nonfinite(value, line));
    }
    Ok(value)
}

pub(crate) fn nonfinite(value: f64, line: usize) -> Diagnostic {
    let what = if value.is_nan() {
        "nan"
    } else if value > 0. {
        "inf"
    } else {
        "-inf"
    };
    Diagnostic::eval(
        line,
        format!("Non-finite numeric value ({what}) in equation expression"),
    )
}

/// Re-evaluate only the data subtree of a discontinuous operation.
/// Bound the total work for nested steps and refuse variable operands.
pub(crate) fn data_value(ops: &[Step], budget: &mut usize) -> Option<f64> {
    let part = super::suffix(ops)?;
    *budget = budget.checked_sub(part.len())?;
    value(part, &[], 0).ok()
}

#[cfg(feature = "native")]
pub(crate) fn largest(steps: &[Step], x: &[f64], line: usize) -> Option<f64> {
    let mut size = 0f64;
    let last = forward(steps, x, line, |args| {
        for a in args {
            size = size.max(a.abs());
        }
    })
    .ok()?;
    Some(size.max(last.abs()))
}

pub(crate) fn forward(
    steps: &[Step],
    x: &[f64],
    line: usize,
    save: impl FnMut(&[f64]),
) -> Result<f64> {
    evaluate::<false>(steps, x, line, save)
}

fn evaluate<const DATA: bool>(
    steps: &[Step],
    x: &[f64],
    line: usize,
    mut save: impl FnMut(&[f64]),
) -> Result<f64> {
    let bad = || Diagnostic::gap(line, "invalid equation level expression");
    let mut stack: Vec<f64> = Vec::new();
    for &step in steps {
        let start = stack.len().checked_sub(step.arity()).ok_or_else(bad)?;
        let args = &stack[start..];
        save(args);
        let v = match step {
            Step::Number(x) => x,
            Step::Column(j) => *x.get(j).ok_or_else(bad)?,
            Step::Neg => -args[0],
            Step::Function(name) => arithmetic::call(name, args, line)?,
            Step::SmoothMin(sine) => arithmetic::smooth_min(sine, args[0], args[1], args[2]).0,
            Step::Extremum(true) => args[0].min(args[1]),
            Step::Extremum(false) => args[0].max(args[1]),
            Step::Binary(op) => {
                let (a, b) = (args[0], args[1]);
                match op {
                    op if DATA && (!a.is_finite() || !b.is_finite() || op == Op::Div) => {
                        arithmetic::binary(op, a, b, line)?
                    }
                    Op::Add => a + b,
                    Op::Sub => a - b,
                    Op::Mul => a * b,
                    Op::Div => a / b,
                    Op::Pow if a < 0. && (b - b.round()).abs() < 1e-12 => a.powf(b.round()),
                    Op::Pow => a.powf(b),
                    Op::SignPow => a.abs().powf(b).copysign(a),
                    Op::Binomial => crate::special::binomial(a, b),
                    Op::Data(_) => arithmetic::binary(op, a, b, line)?,
                    Op::Smooth(f) => f.at(a, b)[0],
                    Op::Atan2 if a != 0. || b != 0. => (a + 0.).atan2(b + 0.),
                    _ => return Err(bad()),
                }
            }
            Step::Absent(_) => return Err(bad()),
        };
        if !DATA && !v.is_finite() {
            return Err(Diagnostic::gap(line, "non-finite equation activity"));
        }
        stack.truncate(start);
        stack.push(v);
    }
    if stack.len() != 1 {
        return Err(bad());
    }
    stack.pop().ok_or_else(bad)
}

/// Reporting uses the folded expression's value *and* gradient. A
/// singular derivative at a failed iterate makes the level undefined,
/// unless its upstream multiplier is zero. Keep the two sweeps in tree
/// order, separate from the collected derivative schedule used by IPOPT.
pub fn gradient(steps: &[Step], x: &[f64], line: usize) -> Result<(f64, BTreeMap<usize, f64>)> {
    gradient_with(steps, x, line, |_| {})
}

/// Report first use in the reverse sweep. The Newton sparse solver
/// accumulates substitution products in this order.
pub(crate) fn gradient_with(
    steps: &[Step],
    x: &[f64],
    line: usize,
    mut visit: impl FnMut(usize),
) -> Result<(f64, BTreeMap<usize, f64>)> {
    let bad = || Diagnostic::gap(line, "undefined derivative in equation activity");
    let mut inputs = Vec::with_capacity(steps.len());
    let result = forward(steps, x, line, |args| {
        let mut saved = [0.; 3];
        saved[..args.len()].copy_from_slice(args);
        inputs.push(saved);
    })?;
    let mut adjoints = vec![1.];
    let mut slopes = BTreeMap::new();
    for (i, (&step, [a, b, mu])) in steps.iter().zip(inputs).enumerate().rev() {
        let adj = adjoints.pop().ok_or_else(bad)?;
        if adj == 0. {
            adjoints.extend(std::iter::repeat_n(0., step.arity()));
            continue;
        }
        let pair = match step {
            Step::Number(_) => continue,
            Step::Column(j) => {
                *slopes.entry(j).or_insert_with(|| {
                    visit(j);
                    0.
                }) += adj;
                continue;
            }
            Step::Absent(_) => return Err(bad()),
            Step::Neg => {
                adjoints.push(-adj);
                continue;
            }
            Step::Function(name) => {
                let k = Kernel::unary(name).ok_or_else(bad)?;
                if k == Kernel::Tan && a.cos().abs() <= 1e-15 {
                    return Err(bad());
                }
                let d = k.at(a, 0.).first[0];
                if !d.is_finite() {
                    return Err(bad());
                }
                adjoints.push(adj * d);
                continue;
            }
            Step::SmoothMin(sine) => {
                let [da, db] = arithmetic::smooth_min(sine, a, b, mu).1;
                adjoints.extend([adj * da, adj * db, 0.]);
                continue;
            }
            Step::Extremum(minimum) => {
                if if minimum { a <= b } else { a >= b } {
                    [adj, 0.]
                } else {
                    [0., adj]
                }
            }
            Step::Binary(op) => match op {
                Op::Add => [adj, adj],
                Op::Sub => [adj, -adj],
                Op::Mul => [adj * b, adj * a],
                // Avoid squaring a tiny denominator or taking a reciprocal
                // before scaling it by an equally small adjoint.
                Op::Div => [adj / b, -(adj * (a / b)) / b],
                Op::Pow if i > 0 && matches!(steps[i - 1], Step::Number(_)) => {
                    let d = if b == 0. {
                        0.
                    } else if a < 0. && (b - b.round()).abs() < 1e-12 {
                        b * a.powf(b.round() - 1.)
                    } else {
                        b * a.powf(b - 1.)
                    };
                    if !d.is_finite() {
                        return Err(bad());
                    }
                    [adj * d, 0.]
                }
                Op::SignPow if a != 0. || b >= 1. => [adj * b * a.abs().powf(b - 1.), 0.],
                Op::Smooth(f) => [adj * f.at(a, b)[1], 0.],
                Op::Binomial => {
                    let [da, db] = Kernel::Binomial.at(a, b).first;
                    [adj * da, adj * db]
                }
                Op::Atan2 => {
                    let scale = a.abs().max(b.abs());
                    if scale == 0. {
                        return Err(bad());
                    }
                    let (u, v) = (b / scale, a / scale);
                    let norm = u * u + v * v;
                    [adj * ((u / norm) / scale), adj * ((-v / norm) / scale)]
                }
                Op::Pow if a > 0. => [adj * b * a.powf(b - 1.), adj * a.powf(b) * a.ln()],
                _ => return Err(bad()),
            },
        };
        adjoints.extend(pair);
    }
    if !adjoints.is_empty() || slopes.values().any(|v| !v.is_finite()) {
        return Err(bad());
    }
    slopes.retain(|_, v| *v != 0.);
    Ok((result, slopes))
}

/// Collect only constants reached through +, - and unary negation. The
/// raw solve record retains these terms, .lo, .up and .l subtract them.
/// With three or more addends, sum the binary inputs before rounding.
pub fn shift(steps: &[Step], rhs: f64, line: usize) -> Result<f64> {
    let bad = || Diagnostic::gap(line, "invalid equation level adjustment");
    let mut pending = vec![1i8];
    let mut terms = Vec::new();
    if rhs != 0. {
        terms.push(rhs);
    }
    for &step in steps.iter().rev() {
        let sign = pending.pop().ok_or_else(bad)?;
        match step {
            Step::Number(v) if sign != 0 && v != 0. => terms.push(f64::from(sign) * v),
            Step::Column(_) | Step::Absent(_) | Step::Number(_) => {}
            Step::Neg => pending.push(-sign),
            Step::Binary(Op::Add) => pending.extend([sign, sign]),
            Step::Binary(Op::Sub) => pending.extend([sign, -sign]),
            Step::Binary(_) | Step::Extremum(_) => pending.extend([0, 0]),
            Step::SmoothMin(_) => pending.extend([0, 0, 0]),
            Step::Function(_) => pending.push(0),
        }
    }
    if !pending.is_empty() {
        return Err(bad());
    }
    sum_shift(&terms).ok_or_else(bad)
}

/// A reported equation level also subtracts additive terms under
/// multiplication or division by a constant. Keep the unscaled shift
/// for solver centering and for offsets that hide meaningful digits.
pub fn level_shift(steps: &[Step], rhs: f64, line: usize) -> Result<f64> {
    let bad = || Diagnostic::gap(line, "invalid scaled equation level adjustment");
    if !steps
        .iter()
        .any(|op| matches!(op, Step::Binary(Op::Mul | Op::Div)))
    {
        return shift(steps, rhs, line);
    }
    // A postfix subtree is contiguous. One forward pass locates the
    // left operand of each operator without recursion or rescanning.
    let mut starts: Vec<usize> = Vec::with_capacity(steps.len());
    for (i, &op) in steps.iter().enumerate() {
        let mut start = i;
        for _ in 0..op.arity() {
            start = starts[start.checked_sub(1).ok_or_else(bad)?];
        }
        starts.push(start);
    }
    if starts.last() != Some(&0) {
        return Err(bad());
    }
    let mut terms = vec![rhs];
    let mut pending = vec![(steps.len() - 1, 1.)];
    while let Some((i, weight)) = pending.pop() {
        if !f64::is_finite(weight) {
            return shift(steps, rhs, line);
        }
        match steps[i] {
            Step::Number(x) => terms.push(weight * x),
            Step::Neg => pending.push((i - 1, -weight)),
            Step::Binary(op @ (Op::Add | Op::Sub | Op::Mul | Op::Div)) => {
                let right = i - 1;
                let left = starts[right] - 1;
                match op {
                    Op::Add | Op::Sub => {
                        pending.push((left, weight));
                        pending.push((right, if op == Op::Add { weight } else { -weight }));
                    }
                    Op::Mul | Op::Div
                        if let Step::Number(x) = steps[right]
                            && (op == Op::Mul || x != 0.) =>
                    {
                        pending.push((
                            left,
                            if op == Op::Mul {
                                weight * x
                            } else {
                                weight / x
                            },
                        ));
                    }
                    Op::Mul if let Step::Number(x) = steps[left] => {
                        pending.push((right, weight * x))
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }
    let Some(value) = sum_shift(&terms) else {
        return shift(steps, rhs, line);
    };
    if crate::generate::residual::ulp(value) <= 1e-7 {
        Ok(value)
    } else {
        shift(steps, rhs, line)
    }
}

fn sum_shift(terms: &[f64]) -> Option<f64> {
    if terms.len() < 3 {
        return Some(terms.iter().sum());
    }
    let mut exact = BigRational::default();
    for &v in terms {
        exact += BigRational::from_float(v)?;
    }
    exact.to_f64().filter(|x| x.is_finite())
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
    #[test]
    fn diagnose_nonfinite_data_after_arithmetic() {
        let inf = Number(f64::INFINITY);
        let err = constant(&[Number(3.), inf, Binary(Op::Sub)], 7).unwrap_err();
        assert_eq!(err.line, 7);
        assert_eq!(err.kind, "EvaluationError");
        assert!(err.message.contains("(-inf)"));
        let err = constant(&[Number(0.), inf, Binary(Op::Mul)], 7).unwrap_err();
        assert_eq!(err.message, "Undefined multiplication of zero and infinity");
        assert!(value(&[Number(2.), inf, Binary(Op::Div)], &[], 7).is_err());
    }
    #[test]
    fn signed_power_and_scaled_angle_slopes() {
        let (y, g) = gradient(&[Column(0), Number(2.), Binary(Op::SignPow)], &[-2.], 1).unwrap();
        assert_eq!((y, g[&0]), (-4., 4.));
        let (_, g) = gradient(
            &[Column(0), Column(1), Binary(Op::Atan2)],
            &[1e200, 1e200],
            1,
        )
        .unwrap();
        assert_eq!((g[&0], g[&1]), (5e-201, -5e-201));
    }
    #[test]
    fn reverse_sweep_records_each_column_once() {
        let steps = [
            Column(0),
            Column(3),
            Binary(Op::Sub),
            Column(2),
            Binary(Op::Add),
            Column(3),
            Binary(Op::Add),
        ];
        let mut order = vec![];
        let (_, g) = gradient_with(&steps, &[1.; 4], 1, |j| order.push(j)).unwrap();
        assert_eq!(order, [3, 2, 0]);
        assert!(!g.contains_key(&3));
    }
    #[test]
    fn reverse_sweep_visits_only_active_derivatives() {
        let sqrt = [Column(0), Function("sqrt")];
        assert_eq!(value(&sqrt, &[0.], 1).unwrap(), 0.);
        assert!(gradient(&sqrt, &[0.], 1).is_err());
        let square = [sqrt[0], sqrt[1], Function("sqr")];
        assert_eq!(gradient(&square, &[0.], 1).unwrap(), (0., BTreeMap::new()));
        for name in ["arcsin", "arccos"] {
            assert!(gradient(&[Column(0), Function(name)], &[1.], 1).is_err());
        }
        let power = [Column(0), Column(1), Binary(Op::Pow)];
        assert!(gradient(&power, &[-2., 2.], 1).is_err());
        let fixed = [Column(0), Number(2.), Binary(Op::Pow)];
        assert_eq!(gradient(&fixed, &[-2.], 1).unwrap().1[&0], -4.);
    }
    #[test]
    fn repeated_columns_and_small_denominators() {
        let div = [
            Column(0),
            Column(1),
            Binary(Op::Div),
            Column(0),
            Binary(Op::Add),
        ];
        let (_, s) = gradient(&div, &[1., 2.], 1).unwrap();
        assert_eq!(s, BTreeMap::from([(0, 1.5), (1, -0.25)]));
        let tiny = [
            Column(0),
            Number(1e-310),
            Binary(Op::Div),
            Number(1e-310),
            Binary(Op::Mul),
        ];
        assert_eq!(gradient(&tiny, &[0.], 1).unwrap().1[&0], 1.);
    }

    #[test]
    fn scaled_additive_terms_affect_levels_but_not_solver_centering() {
        let expr = [
            Column(0),
            Number(5.),
            Binary(Op::Add),
            Number(2.),
            Binary(Op::Mul),
            Number(8.),
            Binary(Op::Sub),
            Neg,
            Number(3.),
            Binary(Op::Sub),
        ];
        assert_eq!(value(&expr, &[1.], 1).unwrap(), -7.);
        assert_eq!(shift(&expr, 3., 1).unwrap(), 8.);
        assert_eq!(level_shift(&expr, 3., 1).unwrap(), -2.);
        let scaled = [
            Number(2.),
            Column(0),
            Number(5.),
            Binary(Op::Sub),
            Binary(Op::Mul),
            Number(4.),
            Binary(Op::Div),
        ];
        assert_eq!(level_shift(&scaled, 0., 1).unwrap(), -2.5);
        let huge = [
            Column(0),
            Number(5e19),
            Binary(Op::Add),
            Number(2.),
            Binary(Op::Mul),
        ];
        assert_eq!(level_shift(&huge, 0., 1).unwrap(), 0.);
    }
    #[test]
    fn ill_conditioned_activity_is_distinct_from_the_constant_shift() {
        let expr = [
            Number(1e20),
            Number(1.),
            Binary(Op::Add),
            Number(1e20),
            Binary(Op::Sub),
        ];
        assert_eq!(value(&expr, &[], 1).unwrap(), 0.);
        assert_eq!(shift(&expr, 0., 1).unwrap(), 1.);
        assert!(value(&[Column(2)], &[1.], 1).is_err());
    }
}
