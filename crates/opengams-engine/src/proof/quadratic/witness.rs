//! Bound coefficients that rational elimination could only approximate.
//! These intervals are independent of the collected solver matrix.
use super::{Atoms, LIMIT, ONE, Poly};
use crate::generate::Problem;
use crate::proof::{Exact, Q, decimal, rational, small, violates};
use num_traits::{One, Signed, Zero};

pub(crate) struct Coefficient {
    pub column: Option<usize>,
    pub lo: Q,
    pub hi: Q,
}

pub(crate) fn affine_terms(
    p: &Problem,
    expression: &[crate::algebra::Step],
    budget: &mut usize,
) -> Option<Vec<Coefficient>> {
    let form = Poly::original(expression, p, budget, &mut Atoms::default())?;
    form.terms
        .into_iter()
        .map(|([j, k], c)| {
            if k != ONE {
                return None;
            }
            let [a, b] = c.ends()?;
            Some(Coefficient {
                column: (j != ONE).then_some(j),
                lo: rational(a)?,
                hi: rational(b)?,
            })
        })
        .collect()
}

/// The rational solver checks all the rows in its tableau. For a row
/// with an irrational coefficient the tableau uses the collected value.
/// Enclose the source separately at the base and along the proposed ray.
/// An integer search can also supply a different, integral base.
pub(crate) fn original_ray(p: &Problem, base: &[Q], direction: Option<&[Q]>) -> Option<bool> {
    let mut budget = LIMIT;
    for row in &p.rows {
        if row.sense == "n" || Exact::with_numbers(&row.expression, decimal).is_some() {
            continue;
        }
        let terms = affine_terms(p, &row.expression, &mut budget)?;
        let one = Q::one();
        for (x, slope) in std::iter::once((base, false)).chain(direction.map(|d| (d, true))) {
            let mut lo = Q::zero();
            let mut hi = Q::zero();
            for c in &terms {
                let v = if let Some(j) = c.column {
                    x.get(j)?
                } else if slope {
                    continue;
                } else {
                    &one
                };
                if v.is_zero() {
                    continue;
                }
                let (l, h) = if v.is_negative() {
                    (&c.hi, &c.lo)
                } else {
                    (&c.lo, &c.hi)
                };
                lo += l * v;
                hi += h * v;
                if !small(&lo) || !small(&hi) {
                    return None;
                }
            }
            if violates(row.sense, &lo, &Q::zero()) || violates(row.sense, &hi, &Q::zero()) {
                return Some(false);
            }
        }
    }
    Some(true)
}
