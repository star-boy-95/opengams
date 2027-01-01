//! Finite directed endpoints. Each operand is an exact dyadic, including
//! previously rounded endpoints. Never treat an approximation as an interval.
#![forbid(unsafe_code)]
use astro_float_num::{BigFloat as F, Consts, RoundingMode as R, Sign, WORD_BIT_SIZE};
use std::cell::RefCell;
use std::cmp::Ordering;

mod decimal;
pub use decimal::decimal_function;
mod special;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Direction {
    Down,
    Up,
}
use Direction::*;
impl Direction {
    fn mode(self) -> R {
        if self == Up { R::Up } else { R::Down }
    }
    fn opposite(self) -> Self {
        if self == Up { Down } else { Up }
    }
}
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Unary {
    Neg,
    Abs,
    Sqrt,
    Exp,
    Log,
    Log10,
    Log2,
    Sin,
    Cos,
    Tan,
    Asin,
    Acos,
    Atan,
    Sinh,
    Cosh,
    Tanh,
    Floor,
    Ceil,
    Round,
    Trunc,
    Erf,
    Erfc,
    Gamma,
    LogGamma,
    Digamma,
}
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Binary {
    Add,
    Sub,
    Mul,
    Div,
    Atan2,
    Pow,
    Min,
    Max,
}
pub fn available() -> bool {
    true
}

thread_local! { static CACHE:RefCell<Option<Consts>>=RefCell::new(Consts::new().ok()); }
fn constants(f: impl FnOnce(&mut Consts) -> F) -> Option<F> {
    CACHE.with_borrow_mut(|c| Some(f(c.as_mut()?)))
}
#[derive(Clone)]
pub struct Real {
    x: F,
    p: usize,
}
impl Real {
    pub fn new(input: f64, bits: u16) -> Option<Self> {
        if !(53..=4096).contains(&bits) || !input.is_finite() {
            return None;
        }
        let p = (bits as usize).next_multiple_of(64);
        // Binary64 has at most 53 bits. No radix change or rounding.
        // Normalize subnormals first. The backend treats exponent field zero
        // as one binade below the actual IEEE subnormal exponent.
        let mut x = if input.is_subnormal() {
            let mut v = F::from_f64(input * 2f64.powi(54), p);
            v.set_exponent(v.exponent()? - 54);
            v
        } else {
            F::from_f64(input, p)
        };
        if input.is_sign_negative() {
            x.set_sign(Sign::Neg)
        }
        Self::checked(x, p)
    }
    fn checked(mut x: F, p: usize) -> Option<Self> {
        // Stay far from the backend's exponent limits even on 32-bit hosts,
        // and guarantee enough words to cover a full 64-bit significand read.
        if !x.is_zero() {
            if x.exponent()?.unsigned_abs() > 65536 || x.is_subnormal() {
                return None;
            }
            if x.as_raw_parts()?.0.len() < 64 / WORD_BIT_SIZE {
                return None;
            }
        }
        x.set_inexact(false);
        Some(Self { x, p })
    }
    pub fn compare(&self, rhs: &Self) -> Ordering {
        self.x.cmp(&rhs.x).unwrap().cmp(&0)
    }
    pub fn is_integer(&self) -> bool {
        self.x.is_int()
    }
    pub fn double(&self, d: Direction) -> f64 {
        let (words, _, s, e, _) = self.x.as_raw_parts().unwrap();
        let neg = s == Sign::Neg;
        let sign = (neg as u64) << 63;
        if self.x.is_zero() {
            return f64::from_bits(sign);
        }
        let away = (d == Up) != neg;
        // Exact significand truncation with sticky bit. For subnormals keep
        // only bits at or above 2^-1074. Incrementing the magnitude by one
        // rounds outward, including a carry to the next binade or infinity.
        let mag = if e > 1024 {
            f64::MAX.to_bits() + away as u64
        } else if e < -1073 {
            away as u64
        } else {
            let count = 64 / WORD_BIT_SIZE;
            let (low, top) = words.split_at(words.len() - count);
            #[allow(clippy::unnecessary_cast, reason = "Wasm uses 32-bit words")]
            let m = top.iter().rev().fold(0u64, |a, &w| {
                a.wrapping_shl(WORD_BIT_SIZE as u32) | w as u64
            });
            let shift = 11.max(-1010 - e);
            let sticky = m & ((1u64 << shift) - 1) != 0 || low.iter().any(|&v| v != 0);
            (((e + 1021).max(0) as u64) << 52) + (m >> shift) + (sticky && away) as u64
        };
        f64::from_bits(sign | mag)
    }
    pub fn duplicate(&self) -> Self {
        self.clone()
    }
    pub fn unary_bounds(&self, op: Unary) -> Option<[Self; 2]> {
        let lo = self.unary(op, Down)?;
        let hi = self.unary(op, Up)?;
        (lo.compare(&hi) != Ordering::Greater).then_some([lo, hi])
    }
    pub fn unary_exact(&self, op: Unary) -> Option<(Self, Option<Self>)> {
        let [lo, hi] = self.unary_bounds(op)?;
        let exact = lo.compare(&hi) == Ordering::Equal;
        Some((lo, (!exact).then_some(hi)))
    }
    pub fn binary_bounds(&self, op: Binary, rhs: &Self) -> Option<[Self; 2]> {
        let lo = self.binary(op, rhs, Down)?;
        let mut hi = self.binary(op, rhs, Up)?;
        // Match MPFR's paired endpoint convention for exact cancellation.
        if lo.x.is_zero() && hi.x.is_zero() {
            hi = lo.clone();
        }
        (lo.compare(&hi) != Ordering::Greater).then_some([lo, hi])
    }
    pub fn binary_exact(&self, op: Binary, rhs: &Self) -> Option<(Self, Option<Self>)> {
        let [lo, hi] = self.binary_bounds(op, rhs)?;
        let exact = lo.compare(&hi) == Ordering::Equal;
        Some((lo, (!exact).then_some(hi)))
    }
    // astro-float 0.9.6 documents correct rounding of individual operations
    // (not compound expressions). Up/Down in astro-float-num 0.3.7 round
    // every nonzero discarded tail toward +/- infinity. Thus each direct
    // call below is exact or errs outward by <1 ulp at the working precision.
    pub fn unary(&self, op: Unary, d: Direction) -> Option<Self> {
        use Unary::*;
        let (x, p, r) = (&self.x, self.p, d.mode());
        let y = match op {
            Neg => x.neg(),
            Abs => x.abs(),
            Floor => x.floor(),
            Ceil => x.ceil(),
            Trunc => x.int(),
            // Fraction and integral parts are exact. Ties go away from zero.
            Round => {
                let t = x.int();
                if x.sub(&t, p, r).abs().cmp(&F::from_f64(0.5, p))? < 0 {
                    t
                } else if x.is_negative() {
                    x.floor()
                } else {
                    x.ceil()
                }
            }
            Sqrt => x.sqrt(p, r),
            Exp | Sinh | Cosh if self.double(Up).abs().max(self.double(Down).abs()) > 40000. => {
                return None;
            }
            Exp => constants(|c| x.exp(p, r, c))?,
            Log => constants(|c| x.ln(p, r, c))?,
            Log10 => constants(|c| x.log10(p, r, c))?,
            Log2 => constants(|c| x.log2(p, r, c))?,
            // All finite f64 inputs have exponent <= 1024; refuse extreme
            // intermediate exponents whose trig range reduction would blow up pi.
            Sin | Cos | Tan if !x.is_zero() && x.exponent()? > 2048 => return None,
            Sin => constants(|c| x.sin(p, r, c))?,
            Cos => constants(|c| x.cos(p, r, c))?,
            Tan => constants(|c| x.tan(p, r, c))?,
            Asin => constants(|c| x.asin(p, r, c))?,
            Acos => constants(|c| x.acos(p, r, c))?,
            Atan => constants(|c| x.atan(p, r, c))?,
            Sinh => constants(|c| x.sinh(p, r, c))?,
            Cosh => constants(|c| x.cosh(p, r, c))?,
            Tanh => constants(|c| x.tanh(p, r, c))?,
            _ => return special::evaluate(self, op, d),
        };
        Self::checked(y, p)
    }
    pub fn binary(&self, op: Binary, rhs: &Self, d: Direction) -> Option<Self> {
        use Binary::*;
        let (x, y, p, r) = (&self.x, &rhs.x, self.p, d.mode());
        if p != rhs.p {
            return None;
        }
        let v = match op {
            Add => x.add(y, p, r),
            Sub => x.sub(y, p, r),
            Mul => x.mul(y, p, r),
            Div => x.div(y, p, r),
            Min => x.min(y),
            Max => x.max(y),
            Pow => {
                if y.is_zero() {
                    return Self::new(1., p as u16);
                }
                if x.is_zero() {
                    return (!y.is_negative()).then(|| self.clone());
                }
                if y.exponent()? > 16 {
                    return None;
                }
                if y.is_int() {
                    // Integer powers via products of nonnegative intervals.
                    // Negation and reciprocal each reverse endpoint order.
                    let mut n = rhs.double(Up).abs() as u32;
                    let neg = x.is_negative() && n % 2 == 1;
                    let side = if neg != y.is_negative() {
                        d.opposite()
                    } else {
                        d
                    };
                    let mut base = x.abs();
                    let mut acc = F::from_u8(1, p);
                    while n != 0 {
                        if n & 1 != 0 {
                            acc = Self::checked(acc.mul(&base, p, side.mode()), p)?.x
                        }
                        n >>= 1;
                        if n != 0 {
                            base = Self::checked(base.mul(&base, p, side.mode()), p)?.x
                        }
                    }
                    if y.is_negative() {
                        acc = acc.reciprocal(p, if neg { d.opposite() } else { d }.mode())
                    }
                    if neg { acc.neg() } else { acc }
                } else {
                    // exp(y log x) increases with log x iff y > 0.
                    let side = if y.is_negative() { d.opposite() } else { d };
                    return self
                        .unary(Unary::Log, side)?
                        .binary(Mul, rhs, d)?
                        .unary(Unary::Exp, d);
                }
            }
            Atan2 => {
                // atan is increasing. For negative denominator add pi for
                // positive numerator and subtract it for negative numerator.
                if x.is_zero() && y.is_zero() {
                    return None;
                }
                if y.is_zero() {
                    let side = if x.is_negative() { d.opposite() } else { d };
                    let pi = constants(|c| c.pi(p, side.mode()))?;
                    let half = pi.div(&F::from_u8(2, p), p, side.mode());
                    if x.is_negative() { half.neg() } else { half }
                } else {
                    let q = Self::checked(x.div(y, p, r), p)?.x;
                    let a = constants(|c| q.atan(p, r, c))?;
                    if !y.is_negative() {
                        a
                    } else if x.is_negative() {
                        a.sub(&constants(|c| c.pi(p, d.opposite().mode()))?, p, r)
                    } else {
                        a.add(&constants(|c| c.pi(p, r))?, p, r)
                    }
                }
            }
        };
        Self::checked(v, p)
    }
}
#[cfg(all(test, target_os = "linux", target_pointer_width = "64"))]
mod oracle;
