//! A large iterate or an open bound can suggest a ray, never certify
//! one. Check the homogeneous part of every affine constraint and prove
//! objective divergence independently on the written and collected rows.
use super::{
    Clock, Model, Row, TOL, Value, box_search::Stop, maximum, objective::linear_term, sum, verify,
};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::{proof, tape::enclosure::Range};
use num_rational::BigRational as Q;
use num_traits::{One, Signed, Zero};
use opengams_native::precise::{Binary as B, Unary as U};

/// Leading term c t^d. A zero coefficient denotes the identically zero
/// expression, never the cancellation of two asymptotic terms.
struct Lead {
    low: Q,
    high: Q,
    coefficient: Range,
}

fn padded(c: Range) -> Option<Range> {
    let [a, b] = c.ends()?;
    if a == 0. && b == 0. {
        return Some(c);
    }
    if a <= 0. && b >= 0. {
        return None;
    }
    // Work in log-magnitude so repeated powers widen the uncertainty
    // of a coefficient rather than rounding it to one.
    let log = c.abs()?.increasing(U::Log)?;
    let [l, h] = log.ends()?;
    let pad = 1e-14_f64.max(1e-13 * l.abs().max(h.abs())).next_up();
    let interval = Range::number(-pad)?.hull(Range::number(pad)?);
    let value = log.binary(B::Add, &interval)?.increasing(U::Exp)?;
    if b < 0. { value.neg() } else { Some(value) }
}

impl Lead {
    fn number(value: f64, moving: bool) -> Option<Self> {
        let degree = if moving { Q::one() } else { Q::zero() };
        Some(Self {
            low: degree.clone(),
            high: degree,
            coefficient: padded(Range::number(value)?)?,
        })
    }
    fn zero(&self) -> Option<bool> {
        Some(self.coefficient.ends()? == [0., 0.])
    }
    fn neg(mut self) -> Option<Self> {
        self.coefficient = self.coefficient.neg()?;
        Some(self)
    }
    fn add(mut self, b: Self) -> Option<Self> {
        if self.zero()? {
            return Some(b);
        }
        if b.zero()? || self.low > b.high {
            return Some(self);
        }
        if b.low > self.high {
            return Some(b);
        }
        // An overlapping degree band cannot decide which term dominates.
        if self.low != self.high || b.low != b.high || self.low != b.low {
            return None;
        }
        let sum = self.coefficient.binary(B::Add, &b.coefficient)?;
        let [l, h] = sum.ends()?;
        if l <= 0. && h >= 0. {
            return None;
        }
        let peak = maximum(
            self.coefficient
                .ends()?
                .into_iter()
                .chain(b.coefficient.ends()?),
        );
        if l.abs().min(h.abs()) <= 1e-11 * peak {
            return None;
        }
        self.coefficient = padded(sum)?;
        Some(self)
    }
    fn product(self, b: Self, divide: bool) -> Option<Self> {
        if divide && b.zero()? {
            return None;
        }
        if self.zero()? || b.zero()? {
            return Self::number(0., false);
        }
        let (low, high, op) = if divide {
            (self.low - b.high, self.high - b.low, B::Div)
        } else {
            (self.low + b.low, self.high + b.high, B::Mul)
        };
        Some(Self {
            low,
            high,
            coefficient: padded(self.coefficient.binary(op, &b.coefficient)?)?,
        })
    }
    fn power(self, p: f64) -> Option<Self> {
        if p == 0. {
            return Self::number(1., false);
        }
        if self.zero()? {
            return (p > 0.).then_some(self);
        }
        let exact = Q::from_float(p)?;
        let (low, high, exponent) = if *exact.denom() <= 16.into() {
            (exact.clone(), exact, Range::number(p)?)
        } else {
            // Widen non-dyadic exponents even when the folded literal
            // looks exact. A near tie is not asymptotic evidence.
            let delta = exact.abs().max(Q::one()) / Q::from_integer(100_000_000_000_000_i64.into());
            let radius = (p.abs().max(1.) * 1e-14).next_up();
            let e = Range::number((p - radius).next_down())?
                .hull(Range::number((p + radius).next_up())?);
            (&exact - &delta, exact + delta, e)
        };
        let products = [
            &self.low * &low,
            &self.low * &high,
            &self.high * &low,
            &self.high * &high,
        ];
        let coefficient = padded(self.coefficient.binary(B::Pow, &exponent)?)?;
        Some(Self {
            low: products.iter().min()?.clone(),
            high: products.iter().max()?.clone(),
            coefficient,
        })
    }
}

fn leading(steps: &[Step], x: &[f64], direction: &[f64]) -> Option<Lead> {
    if steps.len() > 8192 {
        return None;
    }
    let mut stack: Vec<Lead> = Vec::new();
    for (i, &step) in steps.iter().enumerate() {
        let term = match step {
            Step::Number(v) => Lead::number(v, false)?,
            Step::Column(j) => {
                let d = *direction.get(j)?;
                if j == 0 {
                    Lead::number(0., false)?
                } else if d == 0. {
                    Lead::number(x[j], false)?
                } else {
                    Lead::number(d, true)?
                }
            }
            Step::Neg => stack.pop()?.neg()?,
            Step::Function("sqr") => stack.pop()?.power(2.)?,
            Step::Function("sqrt") => stack.pop()?.power(0.5)?,
            Step::Function("abs") => {
                let mut a = stack.pop()?;
                a.coefficient = a.coefficient.abs()?;
                a
            }
            Step::Binary(op) => {
                let b = stack.pop()?;
                let a = stack.pop()?;
                match op {
                    Op::Add => a.add(b)?,
                    Op::Sub => a.add(b.neg()?)?,
                    Op::Mul | Op::Div => a.product(b, op == Op::Div)?,
                    Op::Pow => {
                        let Step::Number(p) = steps[i - 1] else {
                            return None;
                        };
                        a.power(p)?
                    }
                    _ => return None,
                }
            }
            _ => return None,
        };
        for d in [&term.low, &term.high] {
            if d.numer().bits().max(d.denom().bits()) > 8192 {
                return None;
            }
        }
        stack.push(term);
    }
    if stack.len() != 1 {
        return None;
    }
    stack.pop()
}

/// Recover an affine slope without converting any source coefficient to
/// binary64. The difference cancels even a large constant exactly.
fn written_slope(row: &Row, d: &[f64]) -> Option<[f64; 2]> {
    proof::slopes(&row.expression)?;
    let mut diff = row.expression.clone();
    diff.extend(row.expression.iter().map(|&s| {
        if matches!(s, Step::Column(_)) {
            Step::Number(0.)
        } else {
            s
        }
    }));
    diff.push(Step::Binary(Op::Sub));
    proof::affine_enclosure(&diff, d)
}

fn slopes(row: &Row, d: &[f64]) -> Option<[[f64; 2]; 2]> {
    let affine = row.affine.as_ref()?;
    let mut slope = Range::number(0.)?;
    for (j, a) in affine.ordered() {
        slope = slope.binary(B::Add, &Range::number(a)?.scale(d[j])?)?;
    }
    Some([written_slope(row, d)?, slope.ends()?])
}

impl Model<'_> {
    fn grows(&self, x: &[f64], d: &[f64]) -> Option<bool> {
        let Some(i) = self.obj.row else {
            return Some(self.sign * d[0] < 0.);
        };
        let row = &self.p.rows[i];
        let factor = -self.sign / self.obj.coefficient;
        if let Some(a) = &row.affine {
            let mut objective = vec![0.; x.len()];
            objective[0] = 1.;
            let [l, h] = written_slope(row, &objective)?;
            if l <= 0. && h >= 0. || (l > 0.) != (self.obj.coefficient > 0.) {
                return Some(false);
            }
            let peak = maximum(a.ordered().map(|(j, c)| c * d[j]));
            if factor * sum(a.ordered().map(|(j, c)| c * d[j])) >= -1e-12 * factor.abs() * peak {
                return Some(false);
            }
            return Some(
                slopes(row, d)?
                    .iter()
                    .all(|&[lo, hi]| if factor > 0. { hi < 0. } else { lo > 0. }),
            );
        }
        // A single linear occurrence in the written row allows its
        // objective to be recovered on the entire tail of the ray.
        if row
            .expression
            .iter()
            .filter(|&&s| s == Step::Column(0))
            .count()
            != 1
        {
            return None;
        }
        let coefficient = linear_term(&row.expression, 0)?;
        if coefficient == 0.
            || !coefficient.is_finite()
            || (coefficient > 0.) != (self.obj.coefficient > 0.)
        {
            return None;
        }
        for ops in [&row.expression, &self.obj.rest] {
            let term = leading(ops, x, d)?;
            let [lo, hi] = term.coefficient.ends()?;
            if !term.low.is_positive() || if factor > 0. { hi >= 0. } else { lo <= 0. } {
                return Some(false);
            }
        }
        Some(true)
    }

    pub(super) fn ray(&self, x: &[f64], d: &[f64], clock: &Clock) -> Option<bool> {
        if !d.iter().any(|&a| a != 0.) {
            return Some(false);
        }
        for (j, (&a, v)) in d.iter().zip(&self.p.cols).enumerate() {
            if a != 0.
                && (!self.bounds.free.contains(&j)
                    || if a > 0. {
                        v.up.is_finite()
                    } else {
                        v.lo.is_finite()
                    })
            {
                return Some(false);
            }
        }
        let v = self.violations(x)?;
        if v.raw > TOL || v.scaled > TOL {
            return Some(false);
        }
        for (i, r) in self.p.rows.iter().enumerate() {
            if Some(i) == self.obj.row {
                continue;
            }
            if self.obj.row.is_some() && r.expression.contains(&Step::Column(0)) {
                return Some(false);
            }
            if let Some(a) = &r.affine {
                if r.sense == "n" {
                    continue;
                }
                let normal = |[lo, hi]: [f64; 2]| match r.sense {
                    "e" => lo == 0. && hi == 0.,
                    "l" => hi <= 0.,
                    "g" => lo >= 0.,
                    _ => false,
                };
                let slope = sum(a.ordered().map(|(j, c)| c * d[j]));
                if !normal([slope; 2]) || !slopes(r, d)?.into_iter().all(normal) {
                    return Some(false);
                }
            } else if r
                .expression
                .iter()
                .chain(&r.folded)
                .any(|s| matches!(s,Step::Column(j) if d[*j]!=0.))
            {
                return Some(false);
            }
        }
        let Some(base) = self.anchor(x, d, clock) else {
            return Some(false);
        };
        Some(verify::supports(self.p, &base) && self.grows(&base, d)?)
    }

    /// A point of the feasible set at the start of a ray. A model that
    /// only just misses feasibility has no such point, and its objective
    /// is not unbounded. The search stops within the tolerance, so solve
    /// the violated rows again before giving up.
    fn anchor(&self, x: &[f64], d: &[f64], clock: &Clock) -> Option<Vec<f64>> {
        let mut base = x.to_vec();
        for (a, v) in base.iter_mut().zip(&self.p.cols) {
            *a = a.max(v.lo).min(v.up);
        }
        self.obj.recover(self.p, &mut base)?;
        if verify::strictly(self.p, &base)? {
            return Some(base);
        }
        let mut violated = Vec::new();
        for c in &self.constraints {
            if c.equality() || c.sign * c.row.middle(&base)? > 0. {
                violated.push((c.index, c.sign));
            }
        }
        let free = |j: usize| {
            let v = &self.p.cols[j];
            d[j] == 0. && v.lo < base[j] && base[j] < v.up
        };
        let direction = self
            .bounds
            .free
            .iter()
            .filter(|&&j| free(j))
            .map(|&j| (j, 0.))
            .collect::<Vec<_>>();
        self.project(&mut base, &violated, &direction, clock)?;
        self.obj.recover(self.p, &mut base)?;
        verify::strictly(self.p, &base)?.then_some(base)
    }

    pub(super) fn blowup(
        &self,
        x: &[f64],
        obj: &Value,
        initial: f64,
        stop: Stop,
        clock: &Clock,
    ) -> bool {
        let mut d = vec![0.; x.len()];
        for &j in &self.bounds.free {
            let c = &self.p.cols[j];
            if (x[j] > 1e9 && !c.up.is_finite() && obj.g[j] < 0.
                || x[j] < -1e9 && !c.lo.is_finite() && obj.g[j] > 0.)
                && (stop == Stop::Diverging
                    || obj.f < -1e10
                    || obj.f < initial - 1e3 && x[j] * obj.g[j] < -1.)
            {
                d[j] = -obj.g[j].signum();
            }
        }
        if stop == Stop::Diverging && !d.iter().any(|&a| a != 0.) {
            for &j in &self.bounds.free {
                let c = &self.p.cols[j];
                if obj.g[j] < 0. && !c.up.is_finite() || obj.g[j] > 0. && !c.lo.is_finite() {
                    d[j] = -obj.g[j].signum();
                }
            }
        }
        self.ray(x, &d, clock) == Some(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn reject_cancelling_terms_and_uncertain_degrees() {
        for exponent in [1., 1. + f64::EPSILON] {
            let ops = [
                Column(1),
                Column(1),
                Number(exponent),
                Binary(Op::Pow),
                Binary(Op::Sub),
            ];
            assert!(leading(&ops, &[0., 2.], &[0., 1.]).is_none());
        }
        let ops = [
            Column(1),
            Number(0.5),
            Binary(Op::Pow),
            Column(1),
            Binary(Op::Sub),
        ];
        let term = leading(&ops, &[0., 2.], &[0., 1.]).unwrap();
        assert_eq!(term.low, Q::one());
        assert!(term.coefficient.ends().unwrap()[1] < 0.);
    }
}
