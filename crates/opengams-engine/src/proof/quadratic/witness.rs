//! Bound coefficients that rational elimination could only approximate.
//! These intervals are independent of the collected solver matrix.
use super::{Atoms, ONE, Poly, time_limit, work_limit};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Problem;
use crate::proof::{Exact, Q, decimal, rational, small, violates};
use num_traits::{One, Signed, Zero};
use std::collections::BTreeMap;

pub(crate) struct Coefficient {
    pub column: Option<usize>,
    pub lo: Q,
    pub hi: Q,
}

/// The coefficients that follow from the written decimals by rational
/// operations alone, keyed like the terms of the enclosure. An irrational
/// one is None. One irrational number in a row then leaves the others exact.
fn rational_terms(expression: &[Step]) -> Option<BTreeMap<usize, Option<Q>>> {
    type Terms = BTreeMap<usize, Option<Q>>;
    let constant = |t: &Terms| t.keys().all(|&j| j == ONE);
    let scale = |t: Terms, by: &Terms| -> Terms {
        let by = by.get(&ONE).cloned().unwrap_or(Some(Q::zero()));
        t.into_iter()
            .map(|(j, c)| (j, c.zip(by.as_ref()).map(|(c, b)| c * b).filter(small)))
            .collect()
    };
    let mut stack: Vec<Terms> = Vec::new();
    for &op in expression {
        let value = match op {
            Step::Number(x) => Terms::from([(ONE, decimal(x))]),
            Step::Column(j) => Terms::from([(j, Some(Q::one()))]),
            Step::Absent(j) => Terms::from([((ONE - 1).checked_sub(j)?, Some(Q::one()))]),
            Step::Neg => scale(stack.pop()?, &Terms::from([(ONE, Some(-Q::one()))])),
            Step::Binary(op @ (Op::Add | Op::Sub)) => {
                let b = stack.pop()?;
                let mut a = stack.pop()?;
                for (j, c) in b {
                    let sum = a.entry(j).or_insert_with(|| Some(Q::zero()));
                    *sum = sum
                        .take()
                        .zip(c)
                        .map(|(x, y)| if op == Op::Add { x + y } else { x - y })
                        .filter(small);
                }
                a
            }
            Step::Binary(op @ (Op::Mul | Op::Div)) => {
                let mut b = stack.pop()?;
                let a = stack.pop()?;
                if op == Op::Div {
                    if !constant(&b) {
                        return None;
                    }
                    let c = b.remove(&ONE)?;
                    b.insert(ONE, c.filter(|c| !c.is_zero()).map(|c| c.recip()));
                }
                if constant(&b) {
                    scale(a, &b)
                } else if constant(&a) {
                    scale(b, &a)
                } else {
                    return None;
                }
            }
            op => {
                let args = stack.split_off(stack.len().checked_sub(op.arity())?);
                if !args.iter().all(constant) {
                    return None;
                }
                Terms::from([(ONE, None)])
            }
        };
        stack.push(value);
    }
    (stack.len() == 1).then(|| stack.pop()).flatten()
}

pub(crate) fn affine_terms(
    p: &Problem,
    expression: &[Step],
    budget: &mut usize,
) -> Option<Vec<Coefficient>> {
    let mut atoms = Atoms {
        decimals: true,
        ..Atoms::default()
    };
    let form = Poly::original(expression, p, budget, &mut atoms)?;
    let exact = rational_terms(expression).unwrap_or_default();
    form.terms
        .into_iter()
        .map(|([j, k], c)| {
            if k != ONE {
                return None;
            }
            let [lo, hi] = if let Some(Some(q)) = exact.get(&j) {
                [q.clone(), q.clone()]
            } else {
                let [a, b] = c.ends()?;
                [rational(a)?, rational(b)?]
            };
            Some(Coefficient {
                column: (j != ONE).then_some(j),
                lo,
                hi,
            })
        })
        .collect()
}

/// The rational solver checks all the rows in its tableau. For a row
/// with an irrational coefficient the tableau uses the collected value.
/// Enclose the source separately at the base and along the proposed ray.
/// An integer search can also supply a different, integral base.
pub(crate) fn original_ray(p: &Problem, base: &[Q], direction: Option<&[Q]>) -> Option<bool> {
    let mut budget = work_limit(&p.rows, time_limit(p));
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
