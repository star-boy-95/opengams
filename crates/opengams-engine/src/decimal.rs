//! Directed decimal arithmetic for small residuals and offsets.
//! Even a mathematically zero residual can have a nonzero
//! midpoint after directed decimal rounding. Certification stays on the
//! independent source enclosure and never uses the reported midpoint.
mod number;
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::residual::ulp;
use number::{
    Context, Decimal as D,
    Side::{self, *},
};
use opengams_native::precise::Unary;

#[derive(Clone, Debug)]
struct Range {
    lo: D,
    hi: D,
}

impl Range {
    fn point(d: D) -> Self {
        Self {
            lo: d.clone(),
            hi: d,
        }
    }
    fn number(v: f64) -> Option<Self> {
        Some(Self::point(D::from_double(v)?))
    }
    fn single(&self) -> bool {
        self.lo.cmp(&self.hi).is_eq()
    }
    fn spans_zero(&self) -> bool {
        (self.lo.negative() || self.lo.zero()) && !self.hi.negative()
    }
    fn neg(&self) -> Self {
        Self {
            lo: self.hi.neg(),
            hi: self.lo.neg(),
        }
    }
    fn abs(&self) -> Self {
        if self.hi.negative() {
            return self.neg();
        }
        if !self.lo.negative() {
            return self.clone();
        }
        Self {
            lo: D::integer(0),
            hi: extreme(self.lo.abs(), self.hi.abs(), false),
        }
    }
    fn add(&self, b: &Self, c: Context) -> Option<Self> {
        Some(Self {
            lo: self.lo.add(&b.lo, c, Lower)?,
            hi: self.hi.add(&b.hi, c, Upper)?,
        })
    }
    fn product(&self, b: &Self, divide: bool, c: Context) -> Option<Self> {
        if divide && b.spans_zero() {
            return None;
        }
        let op = if divide { D::div } else { D::mul };
        let mut lo = op(&self.lo, &b.lo, c, Lower)?;
        let mut hi = op(&self.lo, &b.lo, c, Upper)?;
        if !self.single() || !b.single() {
            for (p, q) in [(&self.lo, &b.hi), (&self.hi, &b.lo), (&self.hi, &b.hi)] {
                lo = extreme(lo, op(p, q, c, Lower)?, true);
                hi = extreme(hi, op(p, q, c, Upper)?, false);
            }
        }
        Some(Self { lo, hi })
    }
    // The reference allows 2^-49 absolute libm error, plus the
    // distance from the rounded midpoint (both functions are 1-Lipschitz).
    fn trig(&self, cosine: bool, c: Context) -> Option<Self> {
        if self.single() && self.lo.zero() {
            return Self::number(if cosine { 1. } else { 0. });
        }
        let center = 0.5 * self.lo.nearest()? + 0.5 * self.hi.nearest()?;
        let mid = D::from_double(center)?;
        let d = self.hi.add(&mid.neg(), c, Upper)?;
        let e = mid.add(&self.lo.neg(), c, Upper)?;
        let r = extreme(d, e, false).add(&D::from_double(2f64.powi(-49))?, c, Upper)?;
        let v = D::from_double(if cosine { center.cos() } else { center.sin() })?;
        Some(Self {
            lo: extreme(v.add(&r.neg(), c, Lower)?, D::integer(-1), false),
            hi: extreme(v.add(&r, c, Upper)?, D::integer(1), true),
        })
    }

    fn square(&self, c: Context) -> Option<Self> {
        let a = self.abs();
        Some(Self {
            lo: a.lo.mul(&a.lo, c, Lower)?,
            hi: a.hi.mul(&a.hi, c, Upper)?,
        })
    }
    fn rounded(&self, op: Unary, c: Context) -> Option<Self> {
        if self.single() {
            match op {
                Unary::Exp if self.lo.zero() => return Self::number(1.),
                Unary::Log if self.lo.cmp(&D::integer(1)).is_eq() => return Self::number(0.),
                _ => (),
            }
        }
        let one = |v: &D, side: Side| {
            let input = if op == Unary::Sqrt {
                v.clone()
            } else {
                v.clone().rounded(c, side)?
            };
            if op == Unary::Exp && input.abs().cmp(&D::integer(1422)).is_gt() {
                return None;
            }
            let out = input.function(op, c)?;
            if op == Unary::Sqrt && out.pow(2)?.cmp(v).is_eq() {
                Some(out)
            } else {
                out.adjacent(c, side)
            }
        };
        let lo = one(&self.lo, Lower)?;
        let hi = if op == Unary::Exp && !self.single() {
            // The reference uses exp(l) * (1 + 2 * (h-l)) as a safe
            // upper bound when the input interval is narrow.
            let spread = self.hi.add(&self.lo.neg(), c, Upper)?;
            if spread.cmp(&D::from_double(0.5)?).is_lt() {
                let factor = D::integer(1).add(&spread.mul(&D::integer(2), c, Upper)?, c, Upper)?;
                one(&self.lo, Upper)?.mul(&factor, c, Upper)?
            } else {
                one(&self.hi, Upper)?
            }
        } else {
            one(&self.hi, Upper)?
        };
        Some(Self { lo, hi })
    }
    fn power(&self, b: &Self, c: Context) -> Option<Self> {
        if b.single() {
            if b.lo.zero() {
                return Self::number(1.);
            }
            let n = b.lo.out(Lower)?;
            if n.fract() == 0. && n.abs() <= 4096. && b.lo.cmp(&D::integer(n as i32)).is_eq() {
                let power = |d: &D| {
                    if d.zero() && n < 0. {
                        return None;
                    }
                    let exact = d.pow(n.abs() as u32)?;
                    let (lo, hi) = if n < 0. {
                        let one = D::integer(1);
                        (one.div(&exact, c, Lower)?, one.div(&exact, c, Upper)?)
                    } else {
                        (exact.clone().rounded(c, Lower)?, exact.rounded(c, Upper)?)
                    };
                    if lo.cmp(&hi).is_eq() {
                        Some(Self::point(lo))
                    } else {
                        Some(Self {
                            lo: lo.adjacent(c, Lower)?,
                            hi: lo.adjacent(c, Upper)?,
                        })
                    }
                };
                let (l, r) = (power(&self.lo)?, power(&self.hi)?);
                return Some(Self {
                    lo: if self.spans_zero() && n as i32 % 2 == 0 {
                        D::integer(0)
                    } else {
                        extreme(l.lo, r.lo, true)
                    },
                    hi: extreme(l.hi, r.hi, false),
                });
            }
        }
        if self.single() && self.lo.zero() && !b.lo.negative() && !b.lo.zero() {
            return Self::number(0.);
        }
        self.rounded(Unary::Log, c)?
            .product(b, false, c)?
            .rounded(Unary::Exp, c)
    }
}

fn extreme(l: D, r: D, minimum: bool) -> D {
    if if minimum {
        r.cmp(&l).is_lt()
    } else {
        r.cmp(&l).is_gt()
    } {
        r
    } else {
        l
    }
}

fn evaluate(ops: &[Step], x: &[f64], c: Context) -> Option<Range> {
    let mut stack: Vec<Range> = vec![];
    for &step in ops {
        let v = match step {
            // EPS is zero in numerical expressions. Preserve the sign
            // of actual iterates, which can themselves be minus zero.
            Step::Number(v) => Range::number(v + 0.)?,
            Step::Column(j) => Range::number(*x.get(j)?)?,
            Step::Neg => stack.pop()?.neg(),
            Step::Function(name) => {
                let a = stack.pop()?;
                match name {
                    "abs" => a.abs(),
                    "sqr" => a.square(c)?,
                    "sin" | "cos" => a.trig(name == "cos", c)?,
                    "sqrt" => a.rounded(Unary::Sqrt, c)?,
                    "log" => a.rounded(Unary::Log, c)?,
                    "exp" => a.rounded(Unary::Exp, c)?,
                    _ => return None,
                }
            }
            Step::Binary(op) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                match op {
                    Op::Add => a.add(&b, c)?,
                    Op::Sub => a.add(&b.neg(), c)?,
                    Op::Mul | Op::Div => a.product(&b, op == Op::Div, c)?,
                    Op::Pow => a.power(&b, c)?,
                    _ => return None,
                }
            }
            Step::Extremum(minimum) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                Range {
                    lo: extreme(a.lo, b.lo, minimum),
                    hi: extreme(a.hi, b.hi, minimum),
                }
            }
            _ => return None,
        };
        stack.push(v);
    }
    if stack.len() != 1 {
        return None;
    }
    stack.pop()
}

/// Folding mod into a coefficient requires a single exact value. Follow
/// the reference's directed x - y * trunc(x / y) at both precisions.
pub(crate) fn confirms_remainder(x: f64, y: f64, value: f64) -> bool {
    let (Some(a), Some(b), Some(expected)) =
        (Range::number(x), Range::number(y), D::from_double(value))
    else {
        return false;
    };
    let remainder = |c| {
        let ratio = a.product(&b, true, c)?;
        let quotient = Range {
            lo: ratio.lo.trunc(),
            hi: ratio.hi.trunc(),
        };
        a.add(&b.product(&quotient, false, c)?.neg(), c)
    };
    [Context(40), Context(128)]
        .into_iter()
        .any(|c| remainder(c).is_some_and(|r| r.single() && r.lo.cmp(&expected).is_eq()))
}

pub fn interval(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    // Loss of precision can put an intermediate value outside a
    // function's domain. Retry that case as well as a wide result.
    let first = evaluate(ops, x, Context(40));
    let sharp = first.as_ref().is_some_and(|v| {
        v.single()
            || v.hi
                .add(&v.lo.neg(), Context(40), Upper)
                .and_then(|d| d.out(Upper))
                .is_some_and(|w| w <= 1e-20)
    });
    let value = if sharp {
        first?
    } else {
        evaluate(ops, x, Context(128)).or(first)?
    };
    Some([value.lo.out(Lower)?, value.hi.out(Upper)?])
}

/// Re-evaluate a narrow interval when rounding its endpoints out to
/// binary floats could still mask a tiny coefficient. Keep both directed
/// endpoints even when the higher precision does not settle the question.
pub(crate) fn refined_interval(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    let value = evaluate(ops, x, Context(128))?;
    Some([value.lo.out(Lower)?, value.hi.out(Upper)?])
}

pub fn middle(ops: &[Step], x: &[f64]) -> Option<f64> {
    let [a, b] = interval(ops, x)?;
    if !a.is_finite() || !b.is_finite() || a > b || b - a > 1e-9f64.max(4. * ulp(a)) {
        return None;
    }
    Some(if a == b { a } else { 0.5 * a + 0.5 * b })
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
    #[test]
    fn directed_remainder_must_be_a_singleton_equal_to_the_binary_result() {
        for (x, y) in [
            (7., 3.),
            (-7., 3.),
            (7., -3.),
            (-7., -3.),
            (1., 0.1),
            (-0.5, 1.),
        ] {
            assert!(confirms_remainder(x, y, x % y));
            assert!(!confirms_remainder(x, y, 0.));
        }
        assert!(confirms_remainder(1e50, 1., 0.));
        // Even when the binary result lies in the interval, the quotient
        // or the product may have lost digits at both precisions.
        assert!(!confirms_remainder(1e200, 1., 0.));
        assert!(!confirms_remainder(1e200, 1e200, 0.));
        assert!(!confirms_remainder(1., 0., 0.));
    }
    #[test]
    fn retry_after_low_precision_leaves_the_log_domain() {
        if !opengams_native::precise::available() {
            return;
        }
        let log = [
            Number(1e100),
            Column(0),
            Binary(Op::Add),
            Number(1e100),
            Binary(Op::Sub),
            Function("log"),
            Number(0.),
            Binary(Op::Sub),
        ];
        assert!(evaluate(&log, &[1.], Context(40)).is_none());
        assert_eq!(middle(&log, &[1.]).unwrap().to_bits(), 0);
    }
    #[test]
    fn refined_offsets_still_enclose_nonrepresentable_results() {
        let rhs = 0.7265537416203931;
        let row = [
            Number(1e-16),
            Column(0),
            Binary(Op::Mul),
            Number(rhs),
            Binary(Op::Sub),
        ];
        let [lo, hi] = interval(&row, &[0.]).unwrap();
        assert!(lo < -rhs && -rhs < hi);
        assert_eq!(refined_interval(&row, &[0.]), Some([-rhs; 2]));
        let third = [Number(1.), Number(3.), Binary(Op::Div)];
        let q = 1.0_f64 / 3.;
        assert_eq!(refined_interval(&third, &[]), Some([q, q.next_up()]));
    }

    #[test]
    fn bounded_integer_row_with_tiny_slope_has_a_proven_verdict() {
        for (rhs, status, solve) in [
            ("0.7265537416203931", 10, 1),
            ("0.7", 10, 1),
            ("1e-16", 1, 1),
            ("-0.7", 7, 4),
            ("0.1+0.6", 7, 4),
            ("1/3", 7, 4),
        ] {
            let source = format!(
                "Integer Variable x; x.lo=-2; x.up=2; Variable z;
                 Equations e,obj; e.. 1e-16*x =e= {rhs}; obj.. z =e= x;
                 option iterlim=10; Model m /all/; Solve m using mip min z;"
            );
            let out = crate::run(&crate::Job {
                source,
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], status, "{out}");
            assert_eq!(result["solve_status"], solve, "{out}");
        }
    }

    #[test]
    fn cancellation_and_last_decimal_place() {
        let a = 0.2478885888207567;
        let x = 0.6837805491812312;
        let expression = [
            Number(a),
            Column(0),
            Binary(Op::Add),
            Number(a),
            Binary(Op::Sub),
            Number(x),
            Binary(Op::Sub),
        ];
        assert_eq!(middle(&expression, &[x]), Some(6.787109374999995e-42));
        let eps = [Column(0), Number(-0.), Binary(Op::Sub)];
        assert_eq!(middle(&eps, &[0.]).unwrap().to_bits(), (-0f64).to_bits());
        let log = [Column(0), Function("log"), Number(0.), Binary(Op::Sub)];
        assert_eq!(middle(&log, &[1.]).unwrap().to_bits(), 0);
    }
}
