//! Equation activity follows the folded expression tree. The derivative
//! schedule can regroup sums, so its roundoff is not suitable for .l.
use super::{Op, Step};
use crate::arithmetic;
use crate::error::{Diagnostic, Result};
use num_rational::BigRational;
use num_traits::ToPrimitive;

/// Evaluate the folded tree without regrouping additions or products.
pub fn value(steps: &[Step], x: &[f64], line: usize) -> Result<f64> {
    let bad = || Diagnostic::gap(line, "invalid equation level expression");
    let mut stack: Vec<f64> = Vec::new();
    for &step in steps {
        let v = match step {
            Step::Number(x) => x,
            Step::Column(j) => *x.get(j).ok_or_else(bad)?,
            Step::Neg => -stack.pop().ok_or_else(bad)?,
            Step::Function(name) => arithmetic::call(name, &[stack.pop().ok_or_else(bad)?], line)?,
            Step::SmoothMin(sine) => {
                let mu = stack.pop().ok_or_else(bad)?;
                let b = stack.pop().ok_or_else(bad)?;
                arithmetic::smooth_min(sine, stack.pop().ok_or_else(bad)?, b, mu).0
            }
            Step::Extremum(minimum) => {
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
                if minimum { a.min(b) } else { a.max(b) }
            }
            Step::Binary(op) => {
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
                match op {
                    Op::Add => a + b,
                    Op::Sub => a - b,
                    Op::Mul => a * b,
                    Op::Div => a / b,
                    Op::Pow => {
                        if a < 0. && (b - b.round()).abs() < 1e-12 {
                            a.powf(b.round())
                        } else {
                            a.powf(b)
                        }
                    }
                    _ => return Err(bad()),
                }
            }
            Step::Absent(_) => return Err(bad()),
        };
        if !v.is_finite() {
            return Err(Diagnostic::gap(line, "non-finite equation activity"));
        }
        stack.push(v);
    }
    if stack.len() != 1 {
        return Err(bad());
    }
    stack.pop().ok_or_else(bad)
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
    if terms.len() < 3 {
        return Ok(terms.iter().sum());
    }
    let mut exact = BigRational::default();
    for v in terms {
        exact += BigRational::from_float(v).ok_or_else(bad)?;
    }
    exact.to_f64().filter(|x| x.is_finite()).ok_or_else(bad)
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
    #[test]
    fn constants_below_a_product_do_not_move_to_the_bound() {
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
