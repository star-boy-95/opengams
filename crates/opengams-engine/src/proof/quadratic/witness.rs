//! Check unboundedness against coefficients that rational elimination
//! could only approximate. At a finite distance an activity error might
//! fit within tolerance. Along a ray any outward slope eventually fails.
use super::{Atoms, LIMIT, ONE, Poly};
use crate::generate::Problem;
use crate::proof::{Exact, Q, decimal, rational, small, violates};
use num_traits::{One, Signed, Zero};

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
        let form = Poly::original(&row.expression, p, &mut budget, &mut Atoms::default())?;
        for (x, slope) in std::iter::once((base, false)).chain(direction.map(|d| (d, true))) {
            let mut lo = Q::zero();
            let mut hi = Q::zero();
            for (&[j, k], c) in &form.terms {
                if k != ONE {
                    return None;
                }
                let one = Q::one();
                let v = if j != ONE {
                    x.get(j)?
                } else if slope {
                    continue;
                } else {
                    &one
                };
                if v.is_zero() {
                    continue;
                }
                let [a, b] = c.ends()?;
                let (l, h) = if v.is_negative() { (b, a) } else { (a, b) };
                lo += rational(l)? * v;
                hi += rational(h)? * v;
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
