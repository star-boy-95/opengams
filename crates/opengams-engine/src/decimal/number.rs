//! Finite base-ten arithmetic for reporting. Store an integer coefficient
//! times a power of ten so the input binary64 values are exact, even
//! when they have more digits than the working precision.
use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::{Float, Signed, Zero};
use opengams_native::precise::{Unary, decimal_function};
use std::borrow::Cow;
use std::cmp::Ordering;
use std::sync::OnceLock;

#[derive(Clone, Debug)]
pub(super) struct Decimal {
    coefficient: BigInt,
    exponent: i32,
    minus_zero: bool,
}

/// A power has no value beyond this, so that later sums and differences of
/// exponents stay far from overflow.
const LARGEST_EXPONENT: u32 = i32::MAX as u32 / 4;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Side {
    Lower,
    Upper,
}
use Side::*;

#[derive(Clone, Copy)]
pub(super) struct Context(pub i32);
impl Context {
    fn minimum(self) -> i32 {
        -999_999 - self.0 + 1
    }
}

/// Aligning two numbers and rounding a result need the same small powers
/// again and again. Larger ones are rare and computed when needed.
fn ten(n: i32) -> Cow<'static, BigInt> {
    static POWERS: OnceLock<Vec<BigInt>> = OnceLock::new();
    let powers = POWERS.get_or_init(|| {
        std::iter::successors(Some(BigInt::from(1u8)), |x| Some(x * 10u8))
            .take(400)
            .collect()
    });
    match powers.get(n as usize) {
        Some(x) => Cow::Borrowed(x),
        None => Cow::Owned(BigInt::from(10u8).pow(n as u32)),
    }
}

fn quotient(a: &BigInt, b: &BigInt, side: Side) -> BigInt {
    if side == Lower {
        a.div_floor(b)
    } else {
        a.div_ceil(b)
    }
}

impl Decimal {
    fn new(coefficient: BigInt, exponent: i32, negative: bool) -> Self {
        if coefficient.is_zero() {
            Self {
                coefficient,
                exponent: 0,
                minus_zero: negative,
            }
        } else {
            Self {
                coefficient,
                exponent,
                minus_zero: false,
            }
        }
    }
    pub fn integer(n: i32) -> Self {
        Self::new(n.into(), 0, false)
    }
    pub fn from_double(v: f64) -> Option<Self> {
        if !v.is_finite() {
            return None;
        }
        if v == 0. {
            return Some(Self::new(BigInt::ZERO, 0, v.is_sign_negative()));
        }
        let (mantissa, exponent, sign) = v.integer_decode();
        let k = mantissa.trailing_zeros();
        let n = BigInt::from(mantissa >> k) * sign;
        let e = i32::from(exponent) + k as i32;
        Some(if e >= 0 {
            Self::new(n << e, 0, false)
        } else {
            Self::new(n * BigInt::from(5u8).pow(e.unsigned_abs()), e, false)
        })
    }
    fn digits(&self) -> i32 {
        // A number of b bits is at least 2^(b-1), which fixes the count
        // up to one. No power of two but 1 is also a power of ten.
        let bits = self.coefficient.bits().max(1) - 1;
        let least = (bits as f64 * std::f64::consts::LOG10_2) as i32 + 1;
        least + i32::from(self.coefficient.magnitude() >= ten(least).magnitude())
    }
    fn order(&self) -> i32 {
        self.exponent + self.digits() - 1
    }
    pub fn zero(&self) -> bool {
        self.coefficient.is_zero()
    }
    pub fn negative(&self) -> bool {
        self.coefficient.is_negative()
    }
    fn sign(&self) -> bool {
        self.minus_zero || self.negative()
    }
    pub fn neg(&self) -> Self {
        Self::new(-&self.coefficient, self.exponent, !self.sign())
    }
    pub fn abs(&self) -> Self {
        Self::new(self.coefficient.abs(), self.exponent, false)
    }
    pub fn trunc(&self) -> Self {
        if self.exponent >= 0 {
            self.clone()
        } else if self.order() < 0 {
            Self::new(BigInt::ZERO, 0, self.sign())
        } else {
            // BigInt division truncates toward zero for both signs.
            Self::new(&self.coefficient / &*ten(-self.exponent), 0, self.sign())
        }
    }
    pub fn cmp(&self, b: &Self) -> Ordering {
        let signs = self.coefficient.sign().cmp(&b.coefficient.sign());
        if signs != Ordering::Equal || self.zero() {
            return signs;
        }
        if self.exponent == b.exponent {
            return self.coefficient.cmp(&b.coefficient);
        }
        let orders = self.order().cmp(&b.order());
        if orders != Ordering::Equal {
            return if self.negative() {
                orders.reverse()
            } else {
                orders
            };
        }
        let e = self.exponent.min(b.exponent);
        (&self.coefficient * &*ten(self.exponent - e))
            .cmp(&(&b.coefficient * &*ten(b.exponent - e)))
    }
    fn text(&self) -> String {
        format!("{}e{}", self.coefficient, self.exponent)
    }
    pub fn nearest(&self) -> Option<f64> {
        if self.zero() {
            return Some(if self.minus_zero { -0. } else { 0. });
        }
        let v = self.text().parse::<f64>().ok()?;
        v.is_finite().then_some(v)
    }
    pub fn out(&self, side: Side) -> Option<f64> {
        let nearest = self.nearest()?;
        let actual = Self::from_double(nearest)?;
        Some(match (side, actual.cmp(self)) {
            (Lower, Ordering::Greater) => nearest.next_down(),
            (Upper, Ordering::Less) => nearest.next_up(),
            _ => nearest,
        })
    }
    pub fn rounded(self, c: Context, side: Side) -> Option<Self> {
        if self.zero() {
            return Some(self);
        }
        let order = self.order();
        // Keep the size of intermediate coefficients bounded regardless
        // of a power or product in the input expression.
        if order > 4096 {
            return None;
        }
        let shift = (order - c.0 + 1).max(c.minimum()) - self.exponent;
        if shift <= 0 {
            return Some(self);
        }
        let neg = self.negative();
        let n = if shift > self.digits() {
            BigInt::from(match (side, neg) {
                (Lower, true) => -1,
                (Upper, false) => 1,
                _ => 0,
            })
        } else {
            quotient(&self.coefficient, &ten(shift), side)
        };
        Some(Self::new(n, self.exponent + shift, neg))
    }
    pub fn add(&self, b: &Self, c: Context, side: Side) -> Option<Self> {
        if self.zero() && b.zero() {
            let neg = if self.sign() == b.sign() {
                self.sign()
            } else {
                side == Lower
            };
            return Some(Self::new(BigInt::ZERO, 0, neg));
        }
        if self.zero() {
            return b.clone().rounded(c, side);
        }
        if b.zero() {
            return self.clone().rounded(c, side);
        }
        let (big, small) = if self.exponent >= b.exponent {
            (self, b)
        } else {
            (b, self)
        };
        // A distant nonzero tail can affect directed rounding by one
        // unit. Its sign suffices once it lies beyond all kept digits.
        let (low, e) = if small.order() < big.exponent - c.0 - 2 {
            (small.coefficient.signum(), big.exponent - c.0 - 2)
        } else {
            (small.coefficient.clone(), small.exponent)
        };
        let n = &big.coefficient * &*ten(big.exponent - e) + low;
        Self::new(n, e, side == Lower).rounded(c, side)
    }
    pub fn mul(&self, b: &Self, c: Context, side: Side) -> Option<Self> {
        Self::new(
            &self.coefficient * &b.coefficient,
            self.exponent.checked_add(b.exponent)?,
            self.sign() != b.sign(),
        )
        .rounded(c, side)
    }
    pub fn div(&self, b: &Self, c: Context, side: Side) -> Option<Self> {
        if b.zero() {
            return None;
        }
        let neg = self.sign() != b.sign();
        if self.zero() {
            return Some(Self::new(BigInt::ZERO, 0, neg));
        }
        let k = c.0 + b.digits() - self.digits();
        let (a, mut d) = if k >= 0 {
            (&self.coefficient * &*ten(k), b.coefficient.clone())
        } else {
            (self.coefficient.clone(), &b.coefficient * &*ten(-k))
        };
        let mut exponent = self.exponent.checked_sub(b.exponent)?.checked_sub(k)?;
        if a.abs() >= d.abs() * &*ten(c.0) {
            d *= 10;
            exponent = exponent.checked_add(1)?;
        }
        Self::new(quotient(&a, &d, side), exponent, neg).rounded(c, side)
    }
    /// Exact integer power until the coefficient budget is reached.
    pub fn pow(&self, n: u32) -> Option<Self> {
        if n > 4096 || self.coefficient.bits().saturating_mul(n as u64) > 16_384 {
            return None;
        }
        let exponent = self
            .exponent
            .checked_mul(n as i32)
            .filter(|e| e.unsigned_abs() <= LARGEST_EXPONENT)?;
        Some(Self::new(self.coefficient.pow(n), exponent, false))
    }
    pub fn function(&self, op: Unary, c: Context) -> Option<Self> {
        let (digits, e) = decimal_function(&self.text(), op, c.0 as usize)?;
        if !(c.minimum()..=4096).contains(&e) {
            return None;
        }
        Some(Self::new(digits.parse().ok()?, e, digits.starts_with('-')))
    }
    pub fn adjacent(&self, c: Context, side: Side) -> Option<Self> {
        let step = if side == Lower { -1 } else { 1 };
        if self.zero() {
            return Some(Self::new(step.into(), c.minimum(), false));
        }
        let digits = self.digits();
        let toward_zero = (side == Upper) == self.negative();
        let extra = i32::from(toward_zero && self.coefficient.abs() == *ten(digits - 1));
        let exp = (self.exponent + digits - c.0 - extra).max(c.minimum());
        self.add(&Self::new(step.into(), exp, false), c, side)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn digits_change_at_every_power_of_ten() {
        for n in [0, 1, 2, 18, 19, 127, 399, 400, 1300] {
            let power = ten(n).into_owned();
            for (value, digits) in [
                (&power - 1, n.max(1)),
                (power.clone(), n + 1),
                (-&power, n + 1),
            ] {
                assert_eq!(Decimal::new(value, 0, false).digits(), digits);
            }
        }
        for n in 0..1300 {
            let value: BigInt = BigInt::from(1u8) << n;
            let digits = value.to_string().len() as i32;
            assert_eq!(Decimal::new(value, 0, false).digits(), digits);
        }
    }
    #[test]
    fn an_exponent_that_overflows_gives_no_value() {
        let c = Context(40);
        let one = Decimal::integer(1);
        // ((a**4096)**4)**(-4096) with a = 1e-32 has the exponent -2^31.
        let a = Decimal::new(1.into(), -32, false);
        let power = a.pow(4096).unwrap().pow(4).unwrap();
        assert!(power.pow(4096).is_none());
        let lowest = Decimal::new(1.into(), i32::MIN, false);
        let highest = Decimal::new(1.into(), i32::MAX, false);
        assert!(one.div(&lowest, c, Lower).is_none());
        assert!(lowest.div(&highest, c, Lower).is_none());
        assert!(lowest.mul(&lowest, c, Lower).is_none());
        assert!(highest.mul(&highest, c, Upper).is_none());
    }
    #[test]
    fn exact_conversion_and_signed_directed_rounding() {
        for value in [
            0.,
            -0.,
            f64::from_bits(1),
            -f64::MIN_POSITIVE,
            0.1,
            1e100,
            f64::MAX,
        ] {
            let d = Decimal::from_double(value).unwrap();
            for side in [Lower, Upper] {
                assert_eq!(d.out(side).unwrap().to_bits(), value.to_bits());
            }
        }
        let c = Context(3);
        let one = Decimal::integer(1);
        assert_eq!(one.adjacent(c, Lower).unwrap().text(), "999e-3");
        assert_eq!(one.adjacent(c, Upper).unwrap().text(), "101e-2");
        assert_eq!(
            one.neg()
                .div(&Decimal::integer(3), c, Lower)
                .unwrap()
                .text(),
            "-334e-3"
        );
        assert_eq!(
            one.neg()
                .div(&Decimal::integer(3), c, Upper)
                .unwrap()
                .text(),
            "-333e-3"
        );
        let tiny = Decimal::integer(0).adjacent(c, Upper).unwrap();
        assert_eq!(tiny.add(&one, c, Upper).unwrap().text(), "101e-2");
        assert_eq!(tiny.neg().add(&one, c, Lower).unwrap().text(), "999e-3");
    }
}
