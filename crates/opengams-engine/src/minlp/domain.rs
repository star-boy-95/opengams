//! Outward enclosures and propagation through the equations as written.
//! Missing endpoints are infinities. In particular a tiny positive
//! coefficient whose enclosure touches zero cannot be divided out.
use super::INF;
use crate::generate::Column;
use crate::proof::form::{Atom, Curve, Form};
use crate::tape::enclosure::Range;
use num_rational::BigRational as Q;
use num_traits::{Signed, ToPrimitive};
use opengams_native::precise::{Binary as B, Unary as U};

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) struct Span {
    pub lo: f64,
    pub hi: f64,
}

pub(super) const ANY: Span = Span { lo: -INF, hi: INF };
pub(super) const ZERO: Span = Span { lo: 0., hi: 0. };

#[derive(Debug)]
pub(super) struct Empty;
type Possible<T> = Result<T, Empty>;

impl Span {
    pub fn point(value: f64) -> Self {
        Self {
            lo: value,
            hi: value,
        }
    }

    pub fn number(value: &Q) -> Self {
        let v = value.to_f64().unwrap_or(f64::NAN);
        if let Some(q) = Q::from_float(v) {
            Self {
                lo: if &q > value { v.next_down() } else { v },
                hi: if &q < value { v.next_up() } else { v },
            }
        } else if v.is_infinite() {
            if value.is_positive() {
                Self {
                    lo: f64::MAX,
                    hi: INF,
                }
            } else {
                Self {
                    lo: -INF,
                    hi: -f64::MAX,
                }
            }
        } else {
            ANY
        }
    }

    pub fn clamp(self, v: f64) -> f64 {
        v.max(self.lo).min(self.hi)
    }

    pub fn neg(self) -> Self {
        Self {
            lo: -self.hi,
            hi: -self.lo,
        }
    }

    pub fn plus(self, b: Self) -> Self {
        fn lower(x: f64, y: f64) -> f64 {
            let z = x + y;
            if z.is_nan() {
                -INF
            } else if x == 0. || y == 0. || z == 0. {
                z
            } else {
                z.next_down()
            }
        }
        Self {
            lo: lower(self.lo, b.lo),
            hi: -lower(-self.hi, -b.hi),
        }
    }

    pub fn times(self, b: Self) -> Self {
        if self == ZERO || b == ZERO {
            return ZERO;
        }
        if b == Self::point(1.) {
            return self;
        }
        if b == Self::point(-1.) {
            return self.neg();
        }
        let mut lo = INF;
        let mut hi = -INF;
        for x in [self.lo, self.hi] {
            for y in [b.lo, b.hi] {
                if x == 0. || y == 0. {
                    lo = lo.min(0.);
                    hi = hi.max(0.);
                } else {
                    lo = lo.min((x * y).next_down());
                    hi = hi.max((x * y).next_up());
                }
            }
        }
        Self { lo, hi }
    }

    pub fn over(self, b: Self) -> Self {
        if b.lo <= 0. && b.hi >= 0. {
            return ANY;
        }
        if b.lo == b.hi && b.lo.abs() == 1. {
            return self.times(b);
        }
        self.times(Self {
            lo: (1. / b.hi).next_down(),
            hi: (1. / b.lo).next_up(),
        })
    }

    fn abs(self) -> Self {
        if self.lo >= 0. {
            self
        } else if self.hi <= 0. {
            self.neg()
        } else {
            Self {
                lo: 0.,
                hi: self.hi.max(-self.lo),
            }
        }
    }

    pub fn square(self) -> Self {
        let a = self.abs();
        let mut out = a.times(a);
        out.lo = out.lo.max(0.);
        out
    }

    fn pair(bounds: &[Span], [i, j]: [usize; 2]) -> Self {
        if i == j {
            bounds[i].square()
        } else {
            bounds[i].times(bounds[j])
        }
    }

    pub fn restrict(&mut self, wanted: Self, integer: bool) -> Possible<bool> {
        // Pad before intersection. Rounding may only enlarge the search.
        let old = *self;
        let (lo, hi) = if integer {
            ((wanted.lo - 1e-6).ceil(), (wanted.hi + 1e-6).floor())
        } else {
            let pad = |v: f64| {
                if v.is_finite() {
                    v.abs() * 1e-12 + 1e-300
                } else {
                    0.
                }
            };
            (wanted.lo - pad(wanted.lo), wanted.hi + pad(wanted.hi))
        };
        self.lo = self.lo.max(lo);
        self.hi = self.hi.min(hi);
        if self.lo > self.hi {
            return Err(Empty);
        }
        let width = old.hi - old.lo;
        Ok(if width.is_infinite() {
            old != *self
        } else {
            self.hi - self.lo < 0.9 * width
        })
    }
}

impl Curve {
    pub(super) fn domain(self, mut u: Span) -> Possible<Span> {
        use Curve::*;
        let positive = matches!(self, Log | Log2 | Log10);
        let nonnegative =
            matches!(self, Sqrt | Entropy) || matches!(self, Power(p) if p.fract() != 0.);
        if positive || nonnegative {
            u.lo = u.lo.max(0.);
            if u.hi < 0. || u.hi == 0. && positive {
                return Err(Empty);
            }
        }
        if matches!(self, Power(p) if p < 0.) && u == ZERO {
            return Err(Empty);
        }
        Ok(u)
    }

    /// Enclose one finite point. Transcendentals use the engine's MPFR
    /// path, including the final directed conversion to binary64.
    pub(super) fn value(self, x: f64) -> Option<Span> {
        use Curve::*;
        let a = Range::number(x)?;
        let [lo, hi] = match self {
            Power(p) => a.binary(B::Pow, &Range::number(p)?)?,
            Abs => a.abs()?,
            Sqrt => a.increasing(U::Sqrt)?,
            Log => a.increasing(U::Log)?,
            Log2 => a.increasing(U::Log2)?,
            Log10 => a.increasing(U::Log10)?,
            Exp => a.increasing(U::Exp)?,
            Cosh => a.increasing(U::Cosh)?,
            Sin => a.trig(U::Sin)?,
            Cos => a.trig(U::Cos)?,
            Entropy if x == 0. => return Some(ZERO),
            Entropy => a.binary(B::Mul, &a.increasing(U::Log)?)?.neg()?,
        }
        .ends()?;
        Some(Span { lo, hi })
    }

    pub(super) fn range(self, u: Span) -> Possible<Span> {
        use Curve::*;
        let u = self.domain(u)?;
        if matches!(self, Sin | Cos) {
            // Both functions are 1-Lipschitz. Enclose the midpoint
            // value with MPFR, and also cover the small libm padding
            // used when the expression is evaluated numerically.
            let whole = Span { lo: -1., hi: 1. };
            if u.hi - u.lo >= 7. {
                return Ok(whole);
            }
            let center = 0.5 * u.lo + 0.5 * u.hi;
            let Some(v) = self.value(center) else {
                return Ok(whole);
            };
            let distance = (center - u.lo).max(u.hi - center).next_up();
            let radius = (distance + 8. * f64::EPSILON).next_up();
            return Ok(Span {
                lo: (v.lo - radius).next_down().max(-1.),
                hi: (v.hi + radius).next_up().min(1.),
            });
        }
        if u.lo == u.hi
            && let Some(v) = self.value(u.lo)
        {
            return Ok(v);
        }
        let left = self.value(u.lo);
        let right = self.value(u.hi);
        let inc = || Span {
            lo: left.map_or(-INF, |v| v.lo),
            hi: right.map_or(INF, |v| v.hi),
        };
        let nonnegative = |v: Span| Span {
            lo: v.lo.max(0.),
            hi: v.hi,
        };
        Ok(match self {
            Abs => u.abs(),
            Power(2.) => u.square(),
            Exp | Sqrt => nonnegative(inc()),
            Log | Log2 | Log10 => inc(),
            Cosh | Power(_) if self.even_positive() => {
                let v = u.abs();
                Span {
                    lo: self.value(v.lo).map_or(0., |r| r.lo),
                    hi: self.value(v.hi).map_or(INF, |r| r.hi),
                }
            }
            Power(p) if p > 0. => inc(),
            Power(_) if u.lo > 0. || u.hi < 0. => {
                if let (Some(a), Some(b)) = (left, right) {
                    Span {
                        lo: a.lo.min(b.lo),
                        hi: a.hi.max(b.hi),
                    }
                } else {
                    ANY
                }
            }
            Entropy => {
                let peak = Exp.value(-1.).unwrap_or(Span { lo: 0., hi: 1. });
                let high = if u.hi <= peak.lo {
                    right.map_or(peak.hi, |v| v.hi)
                } else if u.lo >= peak.hi {
                    left.map_or(peak.hi, |v| v.hi)
                } else {
                    peak.hi
                };
                Span {
                    lo: left
                        .map_or(-INF, |a| a.lo)
                        .min(right.map_or(-INF, |b| b.lo)),
                    hi: high,
                }
            }
            _ => ANY,
        })
    }

    fn even_positive(self) -> bool {
        matches!(self, Self::Cosh | Self::Abs)
            || matches!(self, Self::Power(p) if p > 0. && p % 2. == 0.)
    }

    /// Enclose the real root of a nonnegative argument. Rounding
    /// 1/p to a double first could discard a feasible endpoint when
    /// the argument is very small or large.
    fn root(x: f64, power: f64) -> Span {
        if x == 0. || x == INF {
            return if (x == 0.) == (power > 0.) {
                ZERO
            } else {
                Span::point(INF)
            };
        }
        let enclose = || {
            let exponent = Range::number(1.)?.binary(B::Div, &Range::number(power)?)?;
            let [lo, hi] = Range::number(x)?.binary(B::Pow, &exponent)?.ends()?;
            Some(Span { lo, hi })
        };
        enclose().unwrap_or(Span { lo: 0., hi: INF })
    }

    fn inverse_power(p: f64, mut need: Span, u: Span) -> Possible<Span> {
        let even = p % 2. == 0.;
        if u.lo < 0. && u.hi > 0. && !even {
            // Odd positive powers are increasing across zero. A
            // reciprocal with two possible signs has a split domain.
            if p < 0. {
                return Ok(u);
            }
            let root = |x: f64| {
                if x < 0. {
                    Self::root(-x, p).neg()
                } else {
                    Self::root(x, p)
                }
            };
            return Ok(Span {
                lo: root(need.lo).lo,
                hi: root(need.hi).hi,
            });
        }
        if !even && u.hi <= 0. && u.lo < 0. {
            need = need.neg();
        }
        if need.hi < 0. || need.hi == 0. && p < 0. {
            return Err(Empty);
        }
        let low = Self::root(need.lo.max(0.), p);
        let high = Self::root(need.hi, p);
        let (near, far) = if p > 0. {
            (low.lo, high.hi)
        } else {
            (high.lo, low.hi)
        };
        Ok(Span {
            lo: if u.lo >= 0. { near } else { -far },
            hi: if u.hi <= 0. { -near } else { far },
        })
    }

    fn inverse(self, need: Span, u: Span) -> Possible<Span> {
        use Curve::*;
        let u = self.domain(u)?;
        Ok(match self {
            Exp => {
                if need.hi <= 0. {
                    return Err(Empty);
                }
                Span {
                    lo: Log.value(need.lo).map_or(-INF, |v| v.lo),
                    hi: Log.value(need.hi).map_or(INF, |v| v.hi),
                }
            }
            Log => Exp.range(need)?,
            Log2 | Log10 => {
                let base = if self == Log2 { 2. } else { 10. };
                Exp.range(need.times(Log.value(base).unwrap_or(ANY)))?
            }
            Sqrt if need.hi < 0. => return Err(Empty),
            Sqrt => Span {
                lo: need.lo.max(0.),
                hi: need.hi,
            }
            .square(),
            Abs | Power(2.) => {
                if need.hi < 0. {
                    return Err(Empty);
                }
                let mut v = Span {
                    lo: need.lo.max(0.),
                    hi: need.hi,
                };
                if self == Power(2.) {
                    v = Sqrt.range(v)?;
                }
                Span {
                    lo: if u.lo >= 0. { v.lo } else { -v.hi },
                    hi: if u.hi <= 0. { -v.lo } else { v.hi },
                }
            }
            Power(p) if p != 0. => Self::inverse_power(p, need, u)?,
            _ => u,
        })
    }
}

impl Atom {
    pub(super) fn range(&self, bounds: &[Span]) -> Possible<Span> {
        match self {
            Self::Unary(op, a) => op.range(a.range(bounds)?),
            Self::Product(a, b) => Ok(a.range(bounds)?.times(b.range(bounds)?)),
            Self::Extremum(min, a, b) => {
                let choose = if *min { f64::min } else { f64::max };
                let (u, v) = (a.range(bounds)?, b.range(bounds)?);
                Ok(Span {
                    lo: choose(u.lo, v.lo),
                    hi: choose(u.hi, v.hi),
                })
            }
        }
    }

    fn require(&self, need: Span, cols: &[Column], bounds: &mut [Span]) -> Possible<bool> {
        match self {
            Self::Unary(op, a) => {
                let inner = op.inverse(need, a.range(bounds)?)?;
                a.require(inner, cols, bounds)
            }
            Self::Product(a, b) => {
                let first = a.require(need.over(b.range(bounds)?), cols, bounds)?;
                Ok(b.require(need.over(a.range(bounds)?), cols, bounds)? || first)
            }
            Self::Extremum(min, a, b) => {
                let inner = if *min {
                    Span {
                        lo: need.lo,
                        hi: INF,
                    }
                } else {
                    Span {
                        lo: -INF,
                        hi: need.hi,
                    }
                };
                let first = a.require(inner, cols, bounds)?;
                Ok(b.require(inner, cols, bounds)? || first)
            }
        }
    }
}

enum Part<'a> {
    Column(usize),
    Pair([usize; 2]),
    Other(&'a Atom),
}

impl Form {
    pub(super) fn range(&self, bounds: &[Span]) -> Possible<Span> {
        let mut sum = Span::number(&self.line.b);
        for (&j, c) in &self.line.a {
            sum = sum.plus(bounds[j].times(Span::number(c)));
        }
        for (&pair, c) in &self.quad {
            sum = sum.plus(Span::pair(bounds, pair).times(Span::number(c)));
        }
        for (c, atom) in &self.atoms {
            sum = sum.plus(atom.range(bounds)?.times(Span::number(c)));
        }
        Ok(sum)
    }

    /// Prefix and suffix sums enclose every sum of all but one term in
    /// linear time, even with infinite bounds or large cancellations.
    pub(super) fn require(
        &self,
        target: Span,
        cols: &[Column],
        bounds: &mut [Span],
    ) -> Possible<bool> {
        if target == ANY {
            return Ok(false);
        }
        let mut parts = Vec::new();
        let mut sum = Span::number(&self.line.b);
        let mut terms = self
            .line
            .a
            .iter()
            .map(|(&j, c)| (Part::Column(j), c, Ok(bounds[j])))
            .chain(
                self.quad
                    .iter()
                    .map(|(&pair, c)| (Part::Pair(pair), c, Ok(Span::pair(bounds, pair)))),
            )
            .chain(
                self.atoms
                    .iter()
                    .map(|(c, atom)| (Part::Other(atom), c, atom.range(bounds))),
            );
        for (part, c, span) in &mut terms {
            let factor = Span::number(c);
            let scaled = span?.times(factor);
            parts.push((part, factor, scaled, sum));
            sum = sum.plus(scaled);
        }
        if sum.lo > target.hi || sum.hi < target.lo {
            return Err(Empty);
        }
        if sum.lo >= target.lo && sum.hi <= target.hi {
            return Ok(false);
        }
        let mut suffix = ZERO;
        let mut changed = false;
        for (part, factor, value, prefix) in parts.into_iter().rev() {
            let need = target.plus(prefix.plus(suffix).neg()).over(factor);
            suffix = suffix.plus(value);
            if need == ANY {
                continue;
            }
            changed |= match part {
                Part::Column(j) => bounds[j].restrict(need, cols[j].integer)?,
                Part::Pair([i, j]) if i == j => {
                    let inner = Curve::Power(2.).inverse(need, bounds[i])?;
                    bounds[i].restrict(inner, cols[i].integer)?
                }
                Part::Pair([i, j]) => {
                    let a = need.over(bounds[j]);
                    let first = bounds[i].restrict(a, cols[i].integer)?;
                    let b = need.over(bounds[i]);
                    bounds[j].restrict(b, cols[j].integer)? || first
                }
                Part::Other(atom) => atom.require(need, cols, bounds)?,
            };
        }
        Ok(changed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn products_keep_underflow_and_infinite_endpoints() {
        let tiny = Span::point(1e-200).square();
        assert_eq!(tiny.lo, 0.);
        assert!(tiny.hi > 0.);
        assert_eq!(tiny.times(ANY), ANY);
        assert_eq!(ZERO.times(ANY), ZERO);
        assert_eq!(ANY.square(), Span { lo: 0., hi: INF });
        assert!(Span::point(1e250).square().lo.is_finite());
        assert_eq!(Span::point(1e250).square().hi, INF);
    }

    #[test]
    fn restrictions_are_outward_and_keep_integer_domains() {
        let mut x = ANY;
        assert!(x.restrict(Span { lo: 1.2, hi: 3.8 }, true).unwrap());
        assert_eq!(x, Span { lo: 2., hi: 3. });
        assert!(x.restrict(Span::point(2.5), true).is_err());
        assert!(Curve::Log.range(Span { lo: -INF, hi: 0. }).is_err());
        assert!(Curve::Sqrt.range(Span::point(-1.)).is_err());
    }

    #[test]
    fn trigonometric_ranges_include_hidden_extrema() {
        if !opengams_native::precise::available() {
            return;
        }
        for f in [Curve::Sin, Curve::Cos] {
            for span in [
                Span { lo: 0., hi: 2. },
                Span { lo: 1.5, hi: 1.7 },
                Span { lo: -3.2, hi: -2.9 },
                Span { lo: 0., hi: 1000. },
            ] {
                let allowed = f.range(span).unwrap();
                for i in 0..=50 {
                    let x = span.lo + (span.hi - span.lo) * f64::from(i) / 50.;
                    let actual = f.value(x).unwrap();
                    assert!(allowed.lo <= actual.lo && actual.hi <= allowed.hi);
                }
            }
        }
        let tight = Curve::Sin.range(Span { lo: 0., hi: 1. }).unwrap();
        assert!(tight.lo > -0.1);
        assert_eq!(Curve::Cos.range(ANY).unwrap(), Span { lo: -1., hi: 1. });
    }

    #[test]
    fn a_tiny_square_must_not_erase_a_feasible_negative_input() {
        if !opengams_native::precise::available() {
            return;
        }
        use crate::algebra::Step::{Binary as B, Column as X, Function as F, Number as N};
        use crate::arithmetic::Op;
        let cols = [Column {
            name: String::new(),
            key: vec![],
            lo: -INF,
            up: 0.,
            initial: 0.,
            integer: false,
        }];
        let ops = [
            N(1e200),
            N(3.4e-162),
            N(-1e200),
            X(0),
            B(Op::Mul),
            B(Op::Div),
            F("sqrt"),
            B(Op::Mul),
            N(3.4f64.sqrt() * 1e18),
            B(Op::Sub),
        ];
        let f = Form::parse(&ops, &cols, &mut 100).unwrap();
        let mut bounds = [Span { lo: -INF, hi: 0. }];
        for _ in 0..3 {
            f.require(
                Span {
                    lo: -1e-6,
                    hi: 1e-6,
                },
                &cols,
                &mut bounds,
            )
            .unwrap();
            assert!(bounds[0].lo <= -100. && bounds[0].hi >= -100., "{bounds:?}");
        }
    }

    #[test]
    fn inverse_ranges_keep_points_on_both_sides_of_zero() {
        if !opengams_native::precise::available() {
            return;
        }
        for f in [
            Curve::Power(4.),
            Curve::Power(3.),
            Curve::Power(-3.),
            Curve::Power(-2.),
            Curve::Power(0.3),
            Curve::Power(-0.2),
            Curve::Log2,
            Curve::Log10,
        ] {
            for x in [-1e60, -4., -1., -0.1, 0., 0.1, 1., 4., 1e60] {
                let Some(value) = f.value(x) else { continue };
                for u in [ANY, Span { lo: 0., hi: INF }, Span { lo: -INF, hi: 0. }] {
                    if x < u.lo || x > u.hi {
                        continue;
                    }
                    let Ok(u) = f.domain(u) else { continue };
                    if x < u.lo || x > u.hi {
                        continue;
                    }
                    let inverse = f.inverse(value, u).unwrap();
                    assert!(
                        inverse.lo <= x && x <= inverse.hi,
                        "{f:?} {x} {value:?} {u:?} {inverse:?}"
                    );
                }
            }
        }
        let quartic = Curve::Power(4.)
            .inverse(Span { lo: -INF, hi: 16. }, ANY)
            .unwrap();
        assert_eq!(quartic, Span { lo: -2., hi: 2. });
    }
}
