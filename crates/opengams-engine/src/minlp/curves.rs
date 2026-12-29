//! One-dimensional envelopes. A tangent needs a certified slope as well
//! as a certified value. On a half-line, choose the outward endpoint of
//! the derivative interval and pay for its error on the finite side.
use super::domain::Span;
use crate::proof::form::{Curve, small};
use crate::tape::enclosure::Range;
use num_rational::BigRational as Q;
use num_traits::{One, ToPrimitive, Zero};
use opengams_native::precise::{Binary as B, Unary as U};

fn signed(v: Span, positive: bool) -> Span {
    if positive { v } else { v.neg() }
}

impl Curve {
    /// True for convex, false for concave. None means no known shape
    /// on the entire domain, for instance a reciprocal across zero.
    fn convex(self, u: Span) -> Option<bool> {
        use Curve::*;
        match self {
            Exp | Abs | Cosh => Some(true),
            Log | Log2 | Log10 | Sqrt | Entropy => Some(false),
            Power(p) if p > 0. && p % 2. == 0. => Some(true),
            Power(p) if u.lo >= 0. => Some(p < 0. || p > 1.),
            Power(p) if u.hi <= 0. && p.fract() == 0. => Some(p % 2. == 0.),
            _ => None,
        }
    }

    fn slope(self, at: f64) -> Option<Span> {
        use Curve::*;
        let n = Range::number;
        let x = n(at)?;
        let value = match self {
            Exp => x.increasing(U::Exp)?,
            Cosh => x.increasing(U::Sinh)?,
            Log => n(1.)?.binary(B::Div, &x)?,
            Log2 | Log10 => {
                let base = if self == Log2 { 2. } else { 10. };
                n(1.)?.binary(B::Div, &x.binary(B::Mul, &n(base)?.increasing(U::Log)?)?)?
            }
            Sqrt => n(0.5)?.binary(B::Div, &x.increasing(U::Sqrt)?)?,
            Entropy => n(-1.)?.binary(B::Sub, &x.increasing(U::Log)?)?,
            Power(p) => x
                .binary(B::Pow, &n(p)?.binary(B::Sub, &n(1.)?)?)?
                .scale(p)?,
            _ => return None,
        };
        let [lo, hi] = value.ends()?;
        Some(Span { lo, hi })
    }

    /// Also cover the numerical callback's rounding allowance, in
    /// particular for nearly flat functions and arguments near zero.
    /// This can only lower the independently certified plane.
    fn numerical(self, x: f64, positive: bool) -> Option<(f64, f64)> {
        use Curve::*;
        let value = match self {
            Power(p) => x.powf(p),
            Abs => x.abs(),
            Sqrt => x.sqrt(),
            Exp => x.exp(),
            Log => x.ln(),
            Log2 => x.log2(),
            Log10 => x.log10(),
            Cosh => x.cosh(),
            Entropy if x == 0. => 0.,
            Entropy => -x * x.ln(),
            Sin | Cos => return None,
        };
        let margin = match self {
            Exp | Cosh => 4e-15 * (1. + x.abs()) * value.abs(),
            Power(_) if x != 0. => 4e-15 * (1. + x.abs().ln().abs()) * value.abs(),
            Entropy => 4e-15 * (value.abs() + x.abs()),
            _ => 4e-15 * value.abs(),
        } + 1e-300;
        if !value.is_finite() || !margin.is_finite() {
            return None;
        }
        Some((if positive { value } else { -value }, margin))
    }

    fn endpoint(self, x: f64, positive: bool) -> Option<Q> {
        let lower = signed(self.value(x)?, positive).lo;
        let (value, allowance) = self.numerical(x, positive)?;
        Q::from_float(lower.min(value - allowance))
    }

    fn secant(self, u: Span, positive: bool) -> Option<(Q, Q)> {
        let l = Q::from_float(u.lo)?;
        let h = Q::from_float(u.hi)?;
        let left = self.endpoint(u.lo, positive)?;
        let right = self.endpoint(u.hi, positive)?;
        if l == h {
            return Some((left, Q::zero()));
        }
        let slope = (right - &left) / (h - &l);
        Some((left - &slope * l, slope))
    }

    fn tangent(self, u: Span, at: f64, positive: bool) -> Option<(Q, Q)> {
        use Curve::*;
        if self == Abs {
            let slope = if at == 0. {
                Q::zero()
            } else {
                Q::from_float(at.signum())?
            };
            return Some((Q::zero(), slope));
        }
        if let Power(p) = self
            && (2. ..=32.).contains(&p)
            && p.fract() == 0.
        {
            let x = Q::from_float(at)?;
            let mut m = Q::from_float(p)? * x.pow(p as i32 - 1);
            let mut b = (Q::one() - Q::from_float(p)?) * x.pow(p as i32);
            if !positive {
                b = -b;
                m = -m;
            }
            return (small(&b) && small(&m)).then_some((b, m));
        }
        // A rounded positive multiplier m gives an exact global
        // underestimate exp(t) >= m*t + m*(1 - log(m)) on the real line.
        if self == Exp && !u.lo.is_finite() && !u.hi.is_finite() {
            let m = at.exp();
            let b = Q::one() - Q::from_float(Log.value(m)?.hi)?;
            let slope = Q::from_float(m)?;
            return Some((b * &slope, slope));
        }
        let value = Q::from_float(signed(self.value(at)?, positive).lo)?;
        let derivative = signed(self.slope(at)?, positive);
        let x = Q::from_float(at)?;
        let lower = Q::from_float(derivative.lo)?;
        let upper = Q::from_float(derivative.hi)?;
        if lower == upper {
            return Some((value - &lower * x, lower));
        }
        // For t >= at the lower slope is valid directly. On the other
        // side the worst overestimate is (upper-lower)*(at-u.lo).
        let width = &upper - &lower;
        if let Some(left) = Q::from_float(u.lo) {
            Some((value - &lower * &x - width * (x - left), lower))
        } else {
            let right = Q::from_float(u.hi)?;
            Some((value - &upper * &x - width * (right - x), upper))
        }
    }

    /// Intercept and slope of a lower bound for either sign of the curve.
    pub(super) fn plane(self, u: Span, at: f64, positive: bool) -> Option<(Q, Q)> {
        let u = self.domain(u).ok()?;
        if self.convex(u)? != positive {
            return self.secant(u, positive);
        }
        let mut x = u.clamp(at);
        if matches!(
            self,
            Self::Log | Self::Log2 | Self::Log10 | Self::Sqrt | Self::Entropy
        ) || matches!(self, Self::Power(p) if p < 1.)
        {
            x = u.clamp(if u.lo >= 0. {
                x.max(1e-9)
            } else {
                x.min(-1e-9)
            });
        }
        let (certified, m) = self.tangent(u, x, positive)?;
        if self == Self::Power(2.) {
            return Some((certified, m));
        }
        let (value, error) = self.numerical(x, positive)?;
        let reach = (u.hi - x).max(x - u.lo).min(1e6 * (1. + x.abs()));
        let margin = error + 4e-15 * m.to_f64()?.abs() * (reach + x.abs());
        let padded = Q::from_float(value)? - &m * Q::from_float(x)? - Q::from_float(margin)?;
        Some((certified.min(padded), m))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Curve::*;

    #[test]
    fn both_sides_of_each_envelope_enclose_the_curve() {
        if !opengams_native::precise::available() {
            return;
        }
        for curve in [
            Power(2.),
            Power(3.),
            Power(4.),
            Power(-1.),
            Power(-2.),
            Power(1.5),
            Sqrt,
            Log,
            Log2,
            Log10,
            Exp,
            Abs,
            Cosh,
            Entropy,
        ] {
            for span in [
                Span { lo: 0.25, hi: 4. },
                Span { lo: -3., hi: -0.5 },
                Span { lo: -2., hi: 2. },
                Span {
                    lo: 0.,
                    hi: f64::INFINITY,
                },
            ] {
                for positive in [false, true] {
                    let Some((b, m)) = curve.plane(span, 1.3, positive) else {
                        continue;
                    };
                    for i in -12..=16 {
                        let x = f64::from(i) / 4.;
                        if x < span.lo || x > span.hi {
                            continue;
                        }
                        let Some(value) = curve.value(x) else {
                            continue;
                        };
                        let line = &b + &m * Q::from_float(x).unwrap();
                        let limit = Q::from_float(signed(value, positive).hi).unwrap();
                        assert!(line <= limit, "{curve:?} {span:?} {x} {positive}");
                    }
                }
            }
        }
        assert!(
            Power(-1.)
                .plane(Span { lo: -1., hi: 1. }, 1., true)
                .is_none()
        );
    }
}
