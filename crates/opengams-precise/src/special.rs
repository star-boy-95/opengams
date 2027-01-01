//! Functions missing from astro-float. Every intermediate uses intervals.
//! Refuse poles and ranges where a useful enclosure would cost too much.
use super::*;
use Binary::*;
use Unary::*;
#[derive(Clone)]
struct I(Real, Real);
impl I {
    fn point(x: &Real) -> Self {
        Self(x.clone(), x.clone())
    }
    fn num(&self, x: f64) -> Option<Self> {
        Some(Self::point(&Real::new(x, self.0.p as u16)?))
    }
    fn pi(&self) -> Option<Self> {
        let p = self.0.p;
        let bound = |r| Real::checked(constants(|c| c.pi(p, r))?, p);
        Some(Self(bound(R::Down)?, bound(R::Up)?))
    }
    fn add(&self, b: &Self) -> Option<Self> {
        Some(Self(
            self.0.binary(Add, &b.0, Down)?,
            self.1.binary(Add, &b.1, Up)?,
        ))
    }
    fn sub(&self, b: &Self) -> Option<Self> {
        Some(Self(
            self.0.binary(Sub, &b.1, Down)?,
            self.1.binary(Sub, &b.0, Up)?,
        ))
    }
    // All products and quotients below have a nonnegative right operand.
    // The left sign determines which right endpoint is extremal.
    fn scale(&self, b: &Self, op: Binary) -> Option<Self> {
        if b.0.x.is_negative() || op == Div && b.0.x.is_zero() {
            return None;
        }
        let endpoint = |v: &Real, d: Direction| {
            let high = (d == Up) ^ v.x.is_negative() ^ (op == Div);
            v.binary(op, if high { &b.1 } else { &b.0 }, d)
        };
        Some(Self(endpoint(&self.0, Down)?, endpoint(&self.1, Up)?))
    }
    fn mul(&self, b: &Self) -> Option<Self> {
        self.scale(b, Mul)
    }
    fn div(&self, b: &Self) -> Option<Self> {
        self.scale(b, Div)
    }
    fn increasing(&self, op: Unary) -> Option<Self> {
        Some(Self(self.0.unary(op, Down)?, self.1.unary(op, Up)?))
    }
    fn hull(self, b: Self) -> Option<Self> {
        Some(Self(
            self.0.binary(Min, &b.0, Down)?,
            self.1.binary(Max, &b.1, Up)?,
        ))
    }
}

fn erf(v: &Real, complement: bool) -> Option<I> {
    let x = I::point(&v.unary(Abs, Down)?);
    let num = |n| x.num(n);
    let one = num(1.)?;
    let mut y = if x.0.double(Down) >= 6. {
        // For t>=x>=6 replace the integrand exp(-t²) by (t/x)exp(-t²).
        // Thus 0<=erfc(x)<=exp(-x²)/(sqrt(pi)*x). For x<=190 evaluate that
        // tighter bound directly; above 190 cap at exp(-36100) (< 2^-52000).
        let tail = if x.1.double(Up) <= 190. {
            let neg_sq = num(0.)?.sub(&x.mul(&x)?)?;
            let denom = x.mul(&x.pi()?.increasing(Sqrt)?)?;
            neg_sq.increasing(Exp)?.div(&denom)?
        } else {
            num(-36100.)?.increasing(Exp)?
        };
        one.sub(&tail)?.hull(one.clone())?
    } else {
        // erf(x)=2/sqrt(pi) sum (-1)^n x^(2n+1)/(n!(2n+1)).
        // For x<=6 the absolute term ratio is <36/(n+1) after
        // n=36. Consecutive partial sums then bracket the exact result.
        let square = x.mul(&x)?;
        let mut term = x.clone();
        let mut sum = x.clone();
        for n in 1..=192 {
            term = term.mul(&square)?.div(&num(n as f64)?)?;
            let a = term.div(&num((2 * n + 1) as f64)?)?;
            let next = if n % 2 == 0 {
                sum.add(&a)?
            } else {
                sum.sub(&a)?
            };
            if n == 192 {
                sum = sum.hull(next)?;
                break;
            }
            sum = next;
        }
        sum.mul(&num(2.)?)?.div(&x.pi()?.increasing(Sqrt)?)?
    };
    if v.x.is_negative() {
        y = num(0.)?.sub(&y)?
    }
    if complement { one.sub(&y) } else { Some(y) }
}

fn gamma(v: &Real, op: Unary) -> Option<I> {
    if v.x.is_zero() || v.x.is_negative() && (v.is_integer() || op == LogGamma) {
        return None;
    }
    let mut x = I::point(v);
    if v.double(Down) < -32. {
        return None;
    }
    let num = |n| I::point(v).num(n);
    let one = num(1.)?;
    let mut correction = num(0.)?;
    let mut negative = false;
    // Gamma(x+1)=x Gamma(x); psi(x+1)=psi(x)+1/x.
    // Track log absolute magnitude and sign separately across negative x.
    while x.0.double(Down) < 32. {
        if op == Digamma {
            correction = if x.1.x.is_negative() {
                correction.sub(&one.div(&num(0.)?.sub(&x)?)?)?
            } else {
                correction.add(&one.div(&x)?)?
            };
        } else {
            let abs = if x.1.x.is_negative() {
                negative = !negative;
                num(0.)?.sub(&x)?
            } else {
                x.clone()
            };
            correction = correction.add(&abs.increasing(Log)?)?;
        }
        x = x.add(&one)?;
    }
    // Stirling series on x>0. In Binet's integral for log Gamma the
    // remainder comes from atan(t/x); for psi from 1/(1+(t/x)^2).
    // Finite geometric expansion of the latter (integrated for atan)
    // has remainder of the next term's sign and no greater magnitude.
    // The integral weight is positive, so bracket with adjacent sums.
    let log = x.increasing(Log)?;
    let half = num(0.5)?;
    let mut y = if op == Digamma {
        log.sub(&half.div(&x)?)?
    } else {
        x.sub(&half)?
            .mul(&log)?
            .sub(&x)?
            .add(&half.mul(&x.pi()?.mul(&num(2.)?)?.increasing(Log)?)?)?
    };
    let mut power = if op == Digamma { x.mul(&x)? } else { x.clone() };
    let square = x.mul(&x)?;
    // Bernoulli B_2 through B_16, exactly representable integer pairs.
    for (i, (a, b)) in [
        (1, 6),
        (-1, 30),
        (1, 42),
        (-1, 30),
        (5, 66),
        (-691, 2730),
        (7, 6),
        (-3617, 510),
    ]
    .into_iter()
    .enumerate()
    {
        let k = 2 * (i + 1);
        let divisor = if op == Digamma { k } else { k * (k - 1) };
        let term = num(a as f64)?
            .div(&num((b * divisor) as f64)?)?
            .div(&power)?;
        let next = if op == Digamma {
            y.sub(&term)?
        } else {
            y.add(&term)?
        };
        if k == 16 {
            y = y.hull(next)?;
            break;
        }
        y = next;
        power = power.mul(&square)?;
    }
    y = y.sub(&correction)?;
    if op != Gamma {
        return Some(y);
    }
    y = y.increasing(Exp)?;
    if negative { num(0.)?.sub(&y) } else { Some(y) }
}

pub(super) fn evaluate(v: &Real, op: Unary, d: Direction) -> Option<Real> {
    let y = match op {
        Erf | Erfc => erf(v, op == Erfc)?,
        Gamma | LogGamma | Digamma => gamma(v, op)?,
        _ => return None,
    };
    Some(if d == Up { y.1 } else { y.0 })
}
