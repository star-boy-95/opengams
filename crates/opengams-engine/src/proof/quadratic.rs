//! Check the coefficients away from the candidate as well. A lost
//! quadratic term can leave both the value and the gradient at zero
//! unchanged while turning a maximum into a minimum.
use super::{Q, rational, small};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Problem;
use crate::tape::{Program, compile::Action, kernel::Kernel};
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::BTreeMap;

// Each key is a sorted pair of columns. ONE is the factor 1.
const ONE: usize = usize::MAX;
const CONSTANT: [usize; 2] = [ONE, ONE];
const LIMIT: usize = 2_000_000;
#[derive(Clone, Default)]
struct Poly(BTreeMap<[usize; 2], Q>);
impl Poly {
    fn number(x: f64) -> Option<Self> {
        if x == 0. {
            return Some(Self::default());
        }
        Some(Self(BTreeMap::from([(CONSTANT, rational(x)?)])))
    }
    fn column(j: usize) -> Self {
        Self(BTreeMap::from([([j, ONE], Q::one())]))
    }
    fn constant(&self) -> Option<Q> {
        if self.0.is_empty() {
            Some(Q::zero())
        } else if self.0.len() == 1 {
            self.0.get(&CONSTANT).cloned()
        } else {
            None
        }
    }
    fn add(&mut self, key: [usize; 2], value: Q) -> Option<()> {
        if value.is_zero() {
            return Some(());
        }
        let total = self.0.entry(key).or_default();
        *total += value;
        if !small(total) {
            return None;
        }
        if total.is_zero() {
            self.0.remove(&key);
        }
        Some(())
    }
    fn accumulate(&mut self, other: &Self, c: &Q, budget: &mut usize) -> Option<()> {
        *budget = budget.checked_sub(other.0.len())?;
        for (&key, v) in &other.0 {
            self.add(key, v * c)?;
        }
        Some(())
    }
    fn scale(mut self, c: &Q) -> Option<Self> {
        if c.is_zero() {
            return Some(Self::default());
        }
        for v in self.0.values_mut() {
            *v *= c;
            if !small(v) {
                return None;
            }
        }
        Some(self)
    }
    fn times(&self, b: &Self, budget: &mut usize) -> Option<Self> {
        *budget = budget.checked_sub(self.0.len().checked_mul(b.0.len())?)?;
        let mut out = Self::default();
        for (&a, x) in &self.0 {
            for (&b, y) in &b.0 {
                let key = if a == CONSTANT {
                    b
                } else if b == CONSTANT {
                    a
                } else if a[1] == ONE && b[1] == ONE {
                    [a[0].min(b[0]), a[0].max(b[0])]
                } else {
                    return None;
                };
                out.add(key, x * y)?;
            }
        }
        Some(out)
    }
    fn original(ops: &[Step], budget: &mut usize) -> Option<Self> {
        let mut stack: Vec<Self> = Vec::new();
        for &op in ops {
            let value = match op {
                Step::Number(x) => Self::number(x)?,
                Step::Column(j) => Self::column(j),
                Step::Absent(j) => Self::column((ONE - 1).checked_sub(j)?),
                Step::Neg => stack.pop()?.scale(&-Q::one())?,
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    let mut a = stack.pop()?;
                    match op {
                        Op::Add | Op::Sub => {
                            for (k, v) in b.0 {
                                a.add(k, if op == Op::Add { v } else { -v })?;
                            }
                            a
                        }
                        Op::Mul => a.times(&b, budget)?,
                        Op::Div => {
                            let c = b.constant()?;
                            if c.is_zero() {
                                return None;
                            }
                            a.scale(&c.recip())?
                        }
                        Op::Pow => {
                            let c = b.constant()?;
                            if c.is_zero() {
                                Self::number(1.)?
                            } else if c.is_one() {
                                a
                            } else if c == Q::from_integer(2.into()) {
                                a.times(&a, budget)?
                            } else {
                                return None;
                            }
                        }
                        _ => return None,
                    }
                }
                Step::Function("sqr") => {
                    let a = stack.pop()?;
                    a.times(&a, budget)?
                }
                _ => return None,
            };
            stack.push(value);
        }
        if stack.len() != 1 {
            return None;
        }
        stack.pop()
    }

    /// Rounding within the neighborhood of the point may cost at most
    /// the row tolerance. A lost coefficient must be harmless throughout
    /// the full variable bounds, even if its value here is zero.
    fn agrees(mut self, rounded: &Self, p: &Problem, x: &[f64], tolerance: f64) -> Option<bool> {
        for (&key, c) in &rounded.0 {
            self.add(key, -c)?;
        }
        let (mut lost, mut local) = (0., 0.);
        for (key, delta) in self.0 {
            let error = delta.abs().to_f64()?;
            if !error.is_finite() || error == 0. {
                return None;
            }
            let coefficient = rounded
                .0
                .get(&key)
                .map_or(Some(0.), ToPrimitive::to_f64)?
                .abs();
            let mut extent = 1.;
            let mut nearby = 1.;
            for j in key {
                if j == ONE {
                    continue;
                }
                let v = p.cols.get(j)?;
                let a = x.get(j)?.abs();
                let bound = v.lo.abs().max(v.up.abs());
                extent *= bound;
                nearby *= bound.min(a + if a == 0. { 1e-3 } else { 0.5 * a });
            }
            if error > 1e-12 * coefficient {
                lost += error * extent;
            }
            local += error * nearby;
        }
        Some(lost <= 1e-3 * tolerance && local <= tolerance)
    }
}

/// Expand the folded actions independently, with checked work limits on
/// outer products. An inconclusive comparison leaves the verdict open.
pub fn unchanged(p: &Problem, t: &Program, x: &[f64], tolerances: &[f64]) -> Option<bool> {
    if !t.quadratic() || tolerances.len() != t.rows() {
        return None;
    }
    let mut budget = LIMIT;
    let mut polys: Vec<Poly> = Vec::with_capacity(t.actions.len());
    for (i, &action) in t.actions.iter().enumerate() {
        let value = match action {
            Action::Input => Poly::column(i),
            Action::Constant(c) => Poly::number(c)?,
            Action::Sum {
                constant,
                start,
                end,
            } => {
                let mut out = Poly::number(constant)?;
                for &(j, c) in &t.terms[start..end] {
                    out.accumulate(&polys[j], &rational(c)?, &mut budget)?;
                }
                out
            }
            Action::Apply(Kernel::Mul, a, Some(b)) => polys[a].times(&polys[b], &mut budget)?,
            Action::Apply(Kernel::Square | Kernel::FixedPow(2.), a, None) => {
                polys[a].times(&polys[a], &mut budget)?
            }
            _ => return None,
        };
        polys.push(value);
    }
    for ((r, &root), &tol) in p
        .rows
        .iter()
        .filter(|r| r.sense != "n")
        .zip(&t.roots)
        .zip(tolerances)
    {
        let original = Poly::original(&r.expression, &mut budget)?;
        if !original.agrees(&polys[root], p, x, tol)? {
            return Some(false);
        }
    }
    Some(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column as Variable;
    #[test]
    fn lost_curvature_cannot_hide_at_zero() {
        use Step::*;
        let ops = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Column(0),
            Function("sqr"),
            Binary(Op::Mul),
        ];
        let mut budget = 10;
        let q = Poly::original(&ops, &mut budget).unwrap();
        assert_eq!(q.0[&[0, 0]], Q::one());
        let p = Problem {
            cols: vec![Variable {
                name: "x".into(),
                key: vec![],
                lo: -1.,
                up: 1.,
                initial: 0.,
                integer: false,
            }],
            ..Default::default()
        };
        assert_eq!(
            q.clone().agrees(&Poly::default(), &p, &[0.], 1e-6),
            Some(false)
        );
        assert_eq!(q.clone().agrees(&q, &p, &[0.], 1e-6), Some(true));
        assert!(q.times(&q, &mut budget).is_none());
    }
}
