//! Numbers with twice the digits, as an unevaluated sum of two. Dependent
//! rows and cells of 1e-6 beside 1e7 leave ordinary numbers no digits.
use std::ops::{Add, Mul, Neg, Sub};

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub(super) struct Twice {
    pub high: f64,
    low: f64,
}
impl Twice {
    /// The exact sum, if a is not smaller than b.
    fn joined(a: f64, b: f64) -> Self {
        let high = a + b;
        Self {
            high,
            low: b - (high - a),
        }
    }
    pub fn over(self, d: Self) -> Self {
        let q = self.high / d.high;
        let r = self - d * q.into();
        let more = r.high / d.high;
        let r = r - d * more.into();
        Self::joined(q, more) + (r.high / d.high).into()
    }
}
impl From<f64> for Twice {
    fn from(high: f64) -> Self {
        Self { high, low: 0. }
    }
}
impl Neg for Twice {
    type Output = Self;
    fn neg(self) -> Self {
        Self {
            high: -self.high,
            low: -self.low,
        }
    }
}
impl Add for Twice {
    type Output = Self;
    fn add(self, o: Self) -> Self {
        let sum = |a: f64, b: f64| {
            let s = a + b;
            let v = s - a;
            (s, (a - (s - v)) + (b - v))
        };
        let (s, e) = sum(self.high, o.high);
        let (t, f) = sum(self.low, o.low);
        let first = Self::joined(s, e + t);
        Self::joined(first.high, first.low + f)
    }
}
impl Sub for Twice {
    type Output = Self;
    fn sub(self, o: Self) -> Self {
        self + -o
    }
}
impl Mul for Twice {
    type Output = Self;
    fn mul(self, o: Self) -> Self {
        let p = self.high * o.high;
        let e = self.high.mul_add(o.high, -p);
        Self::joined(p, e + self.high.mul_add(o.low, self.low * o.high))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_small_part_survives_beside_a_large_one() {
        let (big, small) = (Twice::from(1e16), Twice::from(1e-9));
        assert_eq!((big + small - big).high, 1e-9);
        let third = Twice::from(1.).over(3f64.into());
        assert!((third * 3f64.into() - 1f64.into()).high.abs() < 1e-31);
    }
}
