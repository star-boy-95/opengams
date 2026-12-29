//! The reference includes the precision of the math library in its
//! interval checks. A small uncertainty in sin(x) can become material
//! inside 1e16*sin(x). Retain the MPFR interval independently.
use super::Row;
use crate::algebra::{Step, activity};
use crate::arithmetic::{self, Op};
use crate::generate::residual::ulp;
use crate::tape::enclosure::{self, Range};
use opengams_native::precise::{Binary as B, Unary as U};

const LIBM: f64 = 8. * f64::EPSILON;
const COARSE: f64 = 256. * f64::EPSILON;

fn band(value: f64, radius: f64) -> Option<Range> {
    let error = Range::number(-radius)?.hull(Range::number(radius)?);
    Range::number(value)?.binary(B::Add, &error)
}

fn trig(x: &Range, cosine: bool) -> Option<Range> {
    let [a, b] = x.ends()?;
    if b - a >= 7. {
        return Some(Range::number(-1.)?.hull(Range::number(1.)?));
    }
    let center = a * 0.5 + b * 0.5;
    let radius = ((b - center).max(center - a) + LIBM).next_up();
    let value = if cosine { center.cos() } else { center.sin() };
    band(value, radius)?
        .binary(B::Max, &Range::number(-1.)?)?
        .binary(B::Min, &Range::number(1.)?)
}

fn around(v: f64, relative: f64) -> Option<Range> {
    band(v, relative * v.abs().max(1.))
}

fn gamma(x: &Range, log: bool) -> Option<Range> {
    let [a, b] = x.ends()?;
    if a <= 1e-300 || b >= 1e300 {
        return None;
    }
    if !log && a == b && a.fract() == 0. && a <= 171. {
        return x.gamma(false);
    }
    let f = if log {
        crate::special::log_gamma
    } else {
        crate::special::gamma
    };
    let mut ends = around(f(a), COARSE)?.hull(around(f(b), COARSE)?);
    let minimum = 1.4616321449683623;
    if a <= minimum + 1e-6 && b >= minimum - 1e-6 {
        ends = ends.hull(around(f(minimum), COARSE)?);
    }
    Some(ends)
}

fn binomial(n: &Range, k: &Range) -> Option<Range> {
    let one = Range::number(1.)?;
    let a = gamma(&n.binary(B::Add, &one)?, true)?;
    let b = gamma(&k.binary(B::Add, &one)?, true)?;
    let c = gamma(&n.binary(B::Sub, k)?.binary(B::Add, &one)?, true)?;
    a.binary(B::Sub, &b.binary(B::Add, &c)?)?.increasing(U::Exp)
}

fn supplement(step: Step, args: &[Range]) -> Option<Option<Range>> {
    Some(Some(match (step, args) {
        (Step::Function(name @ ("sin" | "cos")), [x]) => trig(x, name == "cos")?,
        (Step::Function("tan"), [x]) => trig(x, false)?.binary(B::Div, &trig(x, true)?)?,
        (Step::Function(name @ ("arctan" | "arcsin" | "arccos" | "errorf")), [x]) => {
            let [a, b] = x.ends()?;
            let f = |v| around(arithmetic::call(name, &[v], 0).ok()?, LIBM);
            f(a)?.hull(f(b)?)
        }
        (Step::Function(name @ ("loggamma" | "gamma")), [x]) => gamma(x, name == "loggamma")?,
        (Step::Binary(Op::Binomial), [n, k]) => {
            let [a, b] = n.ends()?;
            let [c, d] = k.ends()?;
            if a == b && c == d && a.fract() == 0. && c.fract() == 0. && a <= 1000. {
                return Some(None);
            }
            binomial(n, k)?
        }
        (Step::Binary(Op::Atan2), [y, x]) => {
            let [a, b] = y.binary(B::Atan2, x)?.ends()?;
            around(a, COARSE)?.hull(around(b, COARSE)?)
        }
        _ => return Some(None),
    }))
}

pub(super) fn interval(r: &Row, x: &[f64]) -> Option<[f64; 2]> {
    enclosure::original_with(&r.expression, x, supplement)
}

pub(super) fn middle([lo, hi]: [f64; 2]) -> Option<f64> {
    (hi - lo <= 1e-9f64.max(4. * ulp(lo))).then_some(if lo == hi {
        lo
    } else {
        lo * 0.5 + hi * 0.5
    })
}

/// Include the values of interior nodes, even if the final value and
/// derivatives vanish. This size only triggers an extra check. It never
/// increases the residual that a solution may have.
pub(super) fn peak(r: &Row, x: &[f64]) -> Option<f64> {
    if r.affine.is_some() {
        return Some(0.);
    }
    let mut peak = 0f64;
    let value = activity::forward(&r.folded, x, r.line, |args| {
        for &a in args {
            peak = peak.max(a.abs());
        }
    })
    .ok()?;
    Some(peak.max(value.abs()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn library_error_never_narrows_the_mpfr_interval() {
        if !opengams_native::precise::available() {
            return;
        }
        for ops in [
            vec![Number(-0.2), Function("sin")],
            vec![Number(0.7), Function("cos")],
            vec![Number(0.5), Function("tan")],
            vec![Number(0.8), Function("arccos")],
            vec![Number(2.1), Function("loggamma")],
            vec![Number(2.1), Function("gamma")],
            vec![Number(4.5), Number(1.5), Binary(Op::Binomial)],
            vec![Number(-0.25), Number(2.), Binary(Op::Atan2)],
        ] {
            let [l, h] = enclosure::original(&ops, &[]).unwrap();
            let [a, b] = enclosure::original_with(&ops, &[], supplement).unwrap();
            assert!(
                a <= l && h <= b && b - a > 0.,
                "{ops:?}: [{l},{h}] vs [{a},{b}]"
            );
        }
    }
}
