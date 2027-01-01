//! Evaluate small intervals, retaining all significant digits until the
//! final conversion to two doubles. Undefined or unbounded results are
//! inconclusive and cannot serve as a certificate.
use opengams_native::precise::{
    Binary as B,
    Direction::{Down, Up},
    Real, Unary as U,
};
use std::cmp::Ordering;

// Just over 128 decimal digits. A binary64 input needs at most 53 bits.
const BITS: u16 = 448;
pub(crate) struct Range {
    lo: Real,
    /// None when the interval is an exact point (`hi == lo`).
    hi: Option<Real>,
}

impl Range {
    fn hi(&self) -> &Real {
        self.hi.as_ref().unwrap_or(&self.lo)
    }
    fn from_pair(lo: Real, hi: Real) -> Self {
        if lo.compare(&hi) == Ordering::Equal {
            Self { lo, hi: None }
        } else {
            Self { lo, hi: Some(hi) }
        }
    }
    pub fn number(x: f64) -> Option<Self> {
        Some(Self {
            lo: Real::new(x, BITS)?,
            hi: None,
        })
    }
    pub fn ends(&self) -> Option<[f64; 2]> {
        let (a, b) = (self.lo.double(Down), self.hi().double(Up));
        (a.is_finite() && b.is_finite() && a <= b).then_some([a, b])
    }
    pub fn point(&self) -> bool {
        self.hi.is_none() || self.lo.compare(self.hi()) == Ordering::Equal
    }
    pub(crate) fn same_point(&self, rhs: &Self) -> bool {
        self.point() && rhs.point() && self.lo.compare(&rhs.lo) == Ordering::Equal
    }
    fn crosses_zero(&self) -> bool {
        // Including a value that would underflow in binary64 here only
        // widens the enclosure, or declines to certify a quotient.
        self.lo.double(Down) <= 0. && self.hi().double(Up) >= 0.
    }
    pub fn increasing(&self, op: U) -> Option<Self> {
        if self.point() {
            let (lo, hi) = self.lo.unary_exact(op)?;
            return Some(Self { lo, hi });
        }
        Some(Self::from_pair(
            self.lo.unary(op, Down)?,
            self.hi().unary(op, Up)?,
        ))
    }
    pub fn decreasing(&self, op: U) -> Option<Self> {
        if self.point() {
            let (lo, hi) = self.lo.unary_exact(op)?;
            return Some(Self { lo, hi });
        }
        Some(Self::from_pair(
            self.hi().unary(op, Down)?,
            self.lo.unary(op, Up)?,
        ))
    }
    pub fn neg(&self) -> Option<Self> {
        self.decreasing(U::Neg)
    }
    pub fn abs(&self) -> Option<Self> {
        if self.hi().double(Up) <= 0. {
            return self.neg();
        }
        if self.lo.double(Down) >= 0. {
            return self.increasing(U::Abs);
        }
        Some(Self::from_pair(
            Real::new(0., BITS)?,
            self.lo.unary(U::Neg, Up)?.binary(B::Max, self.hi(), Up)?,
        ))
    }
    pub fn sign(&self) -> Option<Self> {
        let zero = Real::new(0., BITS)?;
        let lo = Real::new(self.lo.compare(&zero) as i8 as f64, BITS)?;
        if self.point() {
            return Some(Self { lo, hi: None });
        }
        let hi = Real::new(self.hi().compare(&zero) as i8 as f64, BITS)?;
        Some(Self::from_pair(lo, hi))
    }
    // Products, quotients away from zero and powers on the positive half
    // line attain their extrema at corners. Integer powers also need the
    // interior extremum at zero, handled separately below.
    fn corners(&self, op: B, rhs: &Self) -> Option<Self> {
        let (a, b) = (!self.point(), !rhs.point());
        if !a && !b {
            let (lo, hi) = self.lo.binary_exact(op, &rhs.lo)?;
            return Some(Self { lo, hi });
        }
        let [mut lo, mut hi] = self.lo.binary_bounds(op, &rhs.lo)?;
        let mut include = |x: &Real, y: &Real| -> Option<()> {
            let [l, h] = x.binary_bounds(op, y)?;
            if lo.compare(&l).is_gt() {
                lo = l;
            }
            if hi.compare(&h).is_lt() {
                hi = h;
            }
            Some(())
        };
        if a {
            include(self.hi(), &rhs.lo)?;
        }
        if b {
            include(&self.lo, rhs.hi())?;
        }
        if a && b {
            include(self.hi(), rhs.hi())?;
        }
        Some(Self::from_pair(lo, hi))
    }
    pub fn binary(&self, op: B, rhs: &Self) -> Option<Self> {
        match op {
            B::Add | B::Min | B::Max => {
                if self.point() && rhs.point() {
                    let (lo, hi) = self.lo.binary_exact(op, &rhs.lo)?;
                    return Some(Self { lo, hi });
                }
                Some(Self::from_pair(
                    self.lo.binary(op, &rhs.lo, Down)?,
                    self.hi().binary(op, rhs.hi(), Up)?,
                ))
            }
            B::Sub => {
                if self.point() && rhs.point() {
                    let (lo, hi) = self.lo.binary_exact(op, &rhs.lo)?;
                    return Some(Self { lo, hi });
                }
                Some(Self::from_pair(
                    self.lo.binary(op, rhs.hi(), Down)?,
                    self.hi().binary(op, &rhs.lo, Up)?,
                ))
            }
            // The angle is monotone on each edge away from the origin
            // and its negative-axis cut. Exact zero has the +pi convention.
            B::Atan2 if self.crosses_zero() && rhs.lo.double(Down) <= 0. => {
                if rhs.crosses_zero() || !self.point() {
                    return None;
                }
                Self::number(0.)?.corners(op, rhs)
            }
            B::Atan2 => self.corners(op, rhs),
            B::Div if rhs.crosses_zero() => None,
            B::Pow => {
                if self.lo.double(Down) < 0. && (!rhs.point() || !rhs.lo.is_integer()) {
                    return None;
                }
                let zero = self.crosses_zero();
                if zero && rhs.lo.double(Down) < 0. {
                    return None;
                }
                let mut out = self.corners(op, rhs)?;
                if zero && rhs.hi().double(Up) > 0. {
                    let z = Real::new(0., BITS)?;
                    if out.lo.compare(&z).is_gt() {
                        if out.hi.is_none() {
                            out.hi = Some(out.lo);
                        }
                        out.lo = z;
                    }
                }
                Some(out)
            }
            B::Mul | B::Div => self.corners(op, rhs),
        }
    }
    /// On the positive axis the digamma function is increasing.
    /// Its endpoint signs certify monotonicity on either side of the
    /// minimum. A non-point interval straddling a pole is inconclusive.
    pub fn gamma(&self, log: bool) -> Option<Self> {
        let op = if log { U::LogGamma } else { U::Gamma };
        if self.lo.double(Down) <= 0. && (log || !self.point()) {
            return None;
        }
        if self.point() || self.lo.unary(U::Digamma, Down)?.double(Down) >= 0. {
            self.increasing(op)
        } else if self.hi().unary(U::Digamma, Up)?.double(Up) <= 0. {
            self.decreasing(op)
        } else {
            None
        }
    }

    pub fn binomial(&self, k: &Self) -> Option<Self> {
        let one = Self::number(1.)?;
        let n = self.binary(B::Add, &one)?.gamma(true)?;
        let a = k.binary(B::Add, &one)?.gamma(true)?;
        let b = self.binary(B::Sub, k)?.binary(B::Add, &one)?.gamma(true)?;
        n.binary(B::Sub, &a)?.binary(B::Sub, &b)?.increasing(U::Exp)
    }

    /// Continue exp at the supplied threshold. If the two intervals
    /// straddle the join we cannot certify the choice of branch.
    pub fn continued_exp(&self, s: &Self, quadratic: bool) -> Option<Self> {
        if self.hi().compare(&s.lo) != Ordering::Greater {
            return self.increasing(U::Exp);
        }
        if self.lo.compare(s.hi()) == Ordering::Less {
            return None;
        }
        let delta = self.binary(B::Sub, s)?;
        let mut factor = Self::number(1.)?.binary(B::Add, &delta)?;
        if quadratic {
            factor = factor.binary(B::Add, &delta.binary(B::Mul, &delta)?.scale(0.5)?)?;
        }
        s.increasing(U::Exp)?.binary(B::Mul, &factor)
    }

    /// The continuations of log10 increase in both arguments and
    /// those of 1/x decrease in both. Evaluate the matching corners
    /// without rounding the location of the join to a double.
    pub fn smooth(&self, f: crate::arithmetic::Smoothing, s: &Self) -> Option<Self> {
        use crate::arithmetic::Smoothing::*;
        if s.lo.compare(&Real::new(0., BITS)?) != Ordering::Greater {
            return None;
        }
        let one = Self::number(1.)?;
        let exact = |v: &Real| {
            Some(Self {
                lo: v.duplicate(),
                hi: None,
            })
        };
        let at = |x: &Real, w: &Real| {
            if x.compare(w) != Ordering::Less {
                return if f.logarithmic() {
                    exact(x)?.increasing(U::Log10)
                } else {
                    one.binary(B::Div, &exact(x)?)
                };
            }
            let w = exact(w)?;
            let t = exact(x)?.binary(B::Sub, &w)?.binary(B::Div, &w)?;
            let square = || t.binary(B::Pow, &Self::number(2.)?);
            if f.logarithmic() {
                let v = if f == QuadraticLog {
                    t.binary(B::Sub, &square()?.scale(0.5)?)?
                } else {
                    t
                };
                w.increasing(U::Log)?
                    .binary(B::Add, &v)?
                    .binary(B::Div, &Self::number(10.)?.increasing(U::Log)?)
            } else {
                let mut v = one.binary(B::Sub, &t)?;
                if f == QuadraticReciprocal {
                    v = v.binary(B::Add, &square()?)?;
                }
                v.binary(B::Div, &w)
            }
        };
        let a = at(&self.lo, &s.lo)?;
        if self.point() && s.point() {
            return Some(a);
        }
        let b = at(self.hi(), s.hi())?;
        let (low, high) = if f.logarithmic() { (a, b) } else { (b, a) };
        Some(Self::from_pair(low.lo, high.hi.unwrap_or(high.lo)))
    }

    pub fn sign_power(&self, exponent: &Self) -> Option<Self> {
        if exponent.lo.double(Down) <= 0. {
            return None;
        }
        self.sign()?
            .binary(B::Mul, &self.abs()?.binary(B::Pow, exponent)?)
    }
    pub fn scale(&self, c: f64) -> Option<Self> {
        let factor = Real::new(c, BITS)?;
        if self.point() {
            let (lo, hi) = self.lo.binary_exact(B::Mul, &factor)?;
            return Some(Self { lo, hi });
        }
        let (l, h) = if c < 0. {
            (self.hi(), &self.lo)
        } else {
            (&self.lo, self.hi())
        };
        Some(Self::from_pair(
            l.binary(B::Mul, &factor, Down)?,
            h.binary(B::Mul, &factor, Up)?,
        ))
    }
    pub fn hull(self, other: Self) -> Self {
        let self_hi = self.hi.unwrap_or_else(|| self.lo.duplicate());
        let other_hi = other.hi.unwrap_or_else(|| other.lo.duplicate());
        let lo = if self.lo.compare(&other.lo).is_lt() {
            self.lo
        } else {
            other.lo
        };
        let hi = if self_hi.compare(&other_hi).is_gt() {
            self_hi
        } else {
            other_hi
        };
        Self::from_pair(lo, hi)
    }
    pub fn trig(&self, op: U) -> Option<Self> {
        if self.point() {
            return self.increasing(op);
        }
        if op == U::Tan {
            return self.trig(U::Sin)?.binary(B::Div, &self.trig(U::Cos)?);
        }
        // Both sine and cosine are 1-Lipschitz. This also covers a
        // turning point between endpoints, including for large arguments.
        let width = self.hi().binary(B::Sub, &self.lo, Up)?;
        Some(Self::from_pair(
            self.lo.unary(op, Down)?.binary(B::Sub, &width, Down)?,
            self.lo.unary(op, Up)?.binary(B::Add, &width, Up)?,
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn interior_extrema_and_undefined_quotients() {
        if !opengams_native::precise::available() {
            return;
        }
        let n = |x| Range::number(x).unwrap();
        let both = Range {
            lo: n(-3.).lo,
            hi: Some(n(2.).lo),
        };
        assert_eq!(both.abs().unwrap().ends(), Some([0., 3.]));
        assert_eq!(both.binary(B::Pow, &n(2.)).unwrap().ends(), Some([0., 9.]));
        assert_eq!(
            both.binary(B::Pow, &n(3.)).unwrap().ends(),
            Some([-27., 8.])
        );
        assert!(both.binary(B::Pow, &n(-2.)).is_none());
        assert!(n(1.).binary(B::Div, &both).is_none());
        assert!(both.trig(U::Tan).is_none());
        let [a, b] = both.trig(U::Cos).unwrap().ends().unwrap();
        assert!(a <= (-3f64).cos() && b >= 1.);
    }
}
