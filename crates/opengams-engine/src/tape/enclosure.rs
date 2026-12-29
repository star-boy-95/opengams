//! Independent verification paths. The original expression still contains
//! all factors and offsets. The collected graph instead uses exactly the
//! coefficients and exponents that went into the solver callbacks.
mod range;

use super::{Program, Step, compile::Action, kernel::Kernel};
use crate::arithmetic::Op;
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
        "floor" => a.increasing(U::Floor)?,
        "ceil" => a.increasing(U::Ceil)?,
        "trunc" => a.increasing(U::Trunc)?,
        "round" => a.increasing(U::Round)?,
        "frac" => a.binary(B::Sub, &a.increasing(U::Trunc)?)?,
        _ => apply(Kernel::unary(name)?, a, None)?,
    })
}

pub fn original(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    let mut stack: Vec<Range> = Vec::new();
    for &step in ops {
        let v = match step {
            Step::Number(x) => Range::number(x)?,
            Step::Column(j) => Range::number(*x.get(j)?)?,
            Step::Absent(_) => return crate::proof::affine_enclosure(ops, x),
            Step::Neg => stack.pop()?.neg()?,
            Step::Binary(op) => {
                let k = match op {
                    Op::Add => B::Add,
                    Op::Sub => B::Sub,
                    Op::Mul => B::Mul,
                    Op::Div => B::Div,
                    Op::Pow => B::Pow,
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
        stack.push(v);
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
        let mut result = Vec::with_capacity(self.roots.len());
        for &root in &self.roots {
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
        assert_eq!(original(&ops, &[]), Some([1., 1.]));
    }
}
