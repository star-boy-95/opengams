//! Exact fractions for the certificates. Nearly every number in a model is
//! short, so a fraction of two machine words is kept inline. Anything longer
//! falls back to arbitrary precision. A value has only one representation,
//! the inline one whenever it fits, always in lowest terms.
use num_bigint::BigInt;
use num_rational::BigRational;
use num_traits::{Num, One, Signed, ToPrimitive, Zero};
use std::cmp::Ordering;
use std::fmt;
use std::ops::{Add, AddAssign, Div, DivAssign, Mul, MulAssign, Neg, Rem, Sub, SubAssign};

#[derive(Clone, PartialEq, Eq)]
enum Repr {
    /// Numerator and positive denominator. Neither is i64::MIN, so a sum of
    /// two cross products always fits i128.
    Short(i64, i64),
    Long(Box<BigRational>),
}
use Repr::{Long, Short};

#[derive(Clone, PartialEq, Eq)]
pub(crate) struct Q(Repr);

fn gcd(mut a: u128, mut b: u128) -> u128 {
    while b != 0 {
        if let (Ok(mut x), Ok(mut y)) = (u64::try_from(a), u64::try_from(b)) {
            while y != 0 {
                (x, y) = (y, x % y);
            }
            return x.into();
        }
        (a, b) = (b, a % b);
    }
    a
}

fn word(x: i128) -> Option<i64> {
    i64::try_from(x).ok().filter(|&x| x != i64::MIN)
}

impl Q {
    /// Reduce a quotient with a positive denominator.
    fn ratio(n: i128, d: i128) -> Self {
        if d == 1
            && let Some(n) = word(n)
        {
            return Self(Short(n, 1));
        }
        // The divisor is at most d, which is positive.
        let k = gcd(n.unsigned_abs(), d.unsigned_abs()) as i128;
        let (n, d) = (n / k, d / k);
        match (word(n), word(d)) {
            (Some(n), Some(d)) => Self(Short(n, d)),
            _ => Self(Long(Box::new(BigRational::new_raw(n.into(), d.into())))),
        }
    }

    fn long(x: BigRational) -> Self {
        if let (Some(n), Some(d)) = (x.numer().to_i64(), x.denom().to_i64())
            && n != i64::MIN
        {
            return Self(Short(n, d));
        }
        Self(Long(Box::new(x)))
    }

    fn big(&self) -> BigRational {
        match &self.0 {
            &Short(n, d) => BigRational::new_raw(n.into(), d.into()),
            Long(x) => (**x).clone(),
        }
    }

    pub fn from_integer(n: BigInt) -> Self {
        Self::long(BigRational::from_integer(n))
    }

    pub fn from_float(x: f64) -> Option<Self> {
        if x.trunc() == x && x.abs() < 9_007_199_254_740_992. {
            return Some(Self(Short(x as i64, 1)));
        }
        BigRational::from_float(x).map(Self::long)
    }

    #[cfg(feature = "native")]
    pub fn numer(&self) -> BigInt {
        match &self.0 {
            &Short(n, _) => n.into(),
            Long(x) => x.numer().clone(),
        }
    }

    #[cfg(feature = "native")]
    pub fn denom(&self) -> BigInt {
        match &self.0 {
            &Short(_, d) => d.into(),
            Long(x) => x.denom().clone(),
        }
    }

    /// The length of the longer of numerator and denominator.
    pub fn bits(&self) -> u64 {
        match &self.0 {
            &Short(n, d) => (64 - n.unsigned_abs().max(d.unsigned_abs()).leading_zeros()).into(),
            Long(x) => x.numer().bits().max(x.denom().bits()),
        }
    }

    pub fn is_integer(&self) -> bool {
        match &self.0 {
            &Short(_, d) => d == 1,
            Long(x) => x.is_integer(),
        }
    }

    pub fn to_integer(&self) -> BigInt {
        self.big().to_integer()
    }

    pub fn recip(&self) -> Self {
        match &self.0 {
            &Short(n, d) if n != 0 => Self(Short(d * n.signum(), n.abs())),
            _ => Self::long(self.big().recip()),
        }
    }

    pub fn pow(&self, power: i32) -> Self {
        Self::long(self.big().pow(power))
    }

    fn whole(&self, round: impl FnOnce(&BigRational) -> BigRational) -> Self {
        if self.is_integer() {
            return self.clone();
        }
        Self::long(round(&self.big()))
    }
    pub fn floor(&self) -> Self {
        self.whole(BigRational::floor)
    }
    pub fn ceil(&self) -> Self {
        self.whole(BigRational::ceil)
    }
    pub fn trunc(&self) -> Self {
        self.whole(BigRational::trunc)
    }
    pub fn round(&self) -> Self {
        self.whole(BigRational::round)
    }
    pub fn fract(&self) -> Self {
        self - self.trunc()
    }
}

impl Default for Q {
    fn default() -> Self {
        Self(Short(0, 1))
    }
}

impl fmt::Display for Q {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.big().fmt(f)
    }
}
impl fmt::Debug for Q {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Display::fmt(self, f)
    }
}

impl Ord for Q {
    fn cmp(&self, other: &Self) -> Ordering {
        match (&self.0, &other.0) {
            (&Short(a, b), &Short(c, d)) => {
                (i128::from(a) * i128::from(d)).cmp(&(i128::from(c) * i128::from(b)))
            }
            (Long(a), Long(b)) => a.cmp(b),
            _ => self.big().cmp(&other.big()),
        }
    }
}
impl PartialOrd for Q {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

fn quotient(a: i128, b: i128, c: i128, d: i128) -> Option<(i128, i128)> {
    (c != 0).then(|| (a * d * c.signum(), b * c.abs()))
}

/// Define an operation for owned and borrowed operands from its inline case.
macro_rules! operation {
    ($Op:ident $op:ident $Assign:ident $assign:ident, $a:ident $b:ident $c:ident $d:ident => $short:expr) => {
        impl $Op<&Q> for &Q {
            type Output = Q;
            fn $op(self, other: &Q) -> Q {
                if let (&Short($a, $b), &Short($c, $d)) = (&self.0, &other.0) {
                    let [$a, $b, $c, $d] = [$a, $b, $c, $d].map(i128::from);
                    if let Some((n, d)) = $short {
                        return Q::ratio(n, d);
                    }
                }
                let (x, y);
                let left = match &self.0 {
                    Long(v) => &**v,
                    _ => {
                        x = self.big();
                        &x
                    }
                };
                let right = match &other.0 {
                    Long(v) => &**v,
                    _ => {
                        y = other.big();
                        &y
                    }
                };
                Q::long(left.$op(right))
            }
        }
        impl $Op<Q> for &Q {
            type Output = Q;
            fn $op(self, other: Q) -> Q {
                self.$op(&other)
            }
        }
        impl $Op<&Q> for Q {
            type Output = Q;
            fn $op(self, other: &Q) -> Q {
                (&self).$op(other)
            }
        }
        impl $Op for Q {
            type Output = Q;
            fn $op(self, other: Q) -> Q {
                (&self).$op(&other)
            }
        }
        impl $Assign<&Q> for Q {
            fn $assign(&mut self, other: &Q) {
                *self = (&*self).$op(other);
            }
        }
        impl $Assign for Q {
            fn $assign(&mut self, other: Q) {
                *self = (&*self).$op(&other);
            }
        }
    };
}
operation!(Add add AddAssign add_assign, a b c d =>
    Some(if b == d { (a + c, b) } else { (a * d + c * b, b * d) }));
operation!(Sub sub SubAssign sub_assign, a b c d =>
    Some(if b == d { (a - c, b) } else { (a * d - c * b, b * d) }));
operation!(Mul mul MulAssign mul_assign, a b c d => Some((a * c, b * d)));
// Division by zero takes the general path, which panics like any other.
operation!(Div div DivAssign div_assign, a b c d =>
    quotient(a, b, c, d));

impl Rem for Q {
    type Output = Q;
    fn rem(self, other: Q) -> Q {
        Q::long(self.big() % other.big())
    }
}

impl Neg for &Q {
    type Output = Q;
    fn neg(self) -> Q {
        match &self.0 {
            &Short(n, d) => Q(Short(-n, d)),
            Long(x) => Q::long(-&**x),
        }
    }
}
impl Neg for Q {
    type Output = Q;
    fn neg(self) -> Q {
        -&self
    }
}

impl Zero for Q {
    fn zero() -> Self {
        Self::default()
    }
    fn is_zero(&self) -> bool {
        matches!(self.0, Short(0, _))
    }
}
impl One for Q {
    fn one() -> Self {
        Self(Short(1, 1))
    }
}
impl Num for Q {
    type FromStrRadixErr = <BigRational as Num>::FromStrRadixErr;
    fn from_str_radix(text: &str, radix: u32) -> Result<Self, Self::FromStrRadixErr> {
        BigRational::from_str_radix(text, radix).map(Self::long)
    }
}
impl Signed for Q {
    fn abs(&self) -> Self {
        if self.is_negative() {
            -self
        } else {
            self.clone()
        }
    }
    fn abs_sub(&self, other: &Self) -> Self {
        (self - other).max(Self::zero())
    }
    fn signum(&self) -> Self {
        Self(Short(
            i64::from(self.is_positive()) - i64::from(self.is_negative()),
            1,
        ))
    }
    fn is_positive(&self) -> bool {
        match &self.0 {
            &Short(n, _) => n > 0,
            Long(x) => x.is_positive(),
        }
    }
    fn is_negative(&self) -> bool {
        match &self.0 {
            &Short(n, _) => n < 0,
            Long(x) => x.is_negative(),
        }
    }
}
impl ToPrimitive for Q {
    fn to_i64(&self) -> Option<i64> {
        self.to_integer().to_i64()
    }
    fn to_u64(&self) -> Option<u64> {
        self.to_integer().to_u64()
    }
    fn to_f64(&self) -> Option<f64> {
        const EXACT: u64 = 1 << 53;
        match &self.0 {
            // Both conversions are exact, so the quotient rounds once.
            &Short(n, d) if n.unsigned_abs() <= EXACT && d.unsigned_abs() <= EXACT => {
                Some(n as f64 / d as f64)
            }
            Long(x) => x.to_f64(),
            _ => self.big().to_f64(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Both sides of every limit of the inline form.
    fn samples() -> Vec<BigRational> {
        let mut out = vec![];
        let parts = [
            1,
            2,
            3,
            10,
            99_991,
            (1 << 53) - 1,
            1 << 53,
            (1 << 53) + 1,
            1 << 62,
            i64::MAX - 1,
            i64::MAX,
        ];
        for n in parts {
            for d in parts {
                let x = BigRational::new(n.into(), d.into());
                out.extend([-&x, x]);
            }
        }
        out.push(BigRational::zero());
        for x in [i64::MIN as f64, 0.1, -1e-60, 1e300, 5e-324] {
            out.push(BigRational::from_float(x).unwrap());
        }
        out
    }

    #[test]
    fn agrees_with_arbitrary_precision_and_stays_canonical() {
        let same = |q: Q, x: BigRational| {
            assert_eq!(q.big(), x);
            assert_eq!(q, Q::long(x));
        };
        let all = samples();
        for x in &all {
            let a = Q::long(x.clone());
            same(-&a, -x);
            same(a.abs(), x.abs());
            same(a.signum(), x.signum());
            same(a.floor(), x.floor());
            same(a.ceil(), x.ceil());
            same(a.round(), x.round());
            same(a.trunc(), x.trunc());
            same(a.fract(), x.fract());
            same(a.pow(3), x.pow(3));
            assert_eq!(a.bits(), x.numer().bits().max(x.denom().bits()));
            assert_eq!(a.to_f64(), x.to_f64(), "{x}");
            assert_eq!(a.is_integer(), x.is_integer());
            if let Some(v) = x.to_f64().filter(|v| v.is_finite()) {
                same(
                    Q::from_float(v).unwrap(),
                    BigRational::from_float(v).unwrap(),
                );
            }
            if !x.is_zero() {
                same(a.recip(), x.recip());
            }
            for y in &all {
                let b = Q::long(y.clone());
                same(&a + &b, x + y);
                same(&a - &b, x - y);
                same(&a * &b, x * y);
                assert_eq!(a.cmp(&b), x.cmp(y));
                if !y.is_zero() {
                    same(&a / &b, x / y);
                }
            }
        }
    }

    #[test]
    fn floats_without_a_value_have_no_fraction() {
        for x in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert!(Q::from_float(x).is_none());
        }
        assert_eq!(Q::from_float(-0.), Some(Q::zero()));
    }
}
