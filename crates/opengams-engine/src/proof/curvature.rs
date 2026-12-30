//! Sparse symmetric elimination for a positive semidefinite Hessian.
//! Inputs are entries of one triangle, including the actual diagonal.
//! All pivot decisions and Schur complements use rational arithmetic.
use super::{
    Q, decimal,
    form::{Form, Quadratic},
    small,
};
use crate::generate::{Problem, Row};
use num_traits::{Signed, ToPrimitive, Zero};
use std::collections::BTreeMap;

/// Recover a quadratic Hessian from the saved decimal operations. Drop
/// the same active coordinates as in the derivative schedule. The sign
/// of the eliminated objective must agree with the original equality.
fn written_hessian(
    p: &Problem,
    row: &Row,
    coefficient: f64,
    weight: f64,
    free: &[bool],
) -> Option<Quadratic> {
    let mut form = Form::with_numbers(&row.expression, &p.cols, &mut 1_000_000, decimal)?;
    if !form.atoms.is_empty()
        || form.line.a.get(&0)?.to_f64()? != coefficient
        || form.quad.keys().any(|pair| pair.contains(&0))
    {
        return None;
    }
    form.quad.retain(|&[i, j], value| {
        if i == j {
            *value *= Q::from_integer(2.into());
        }
        if weight < 0. {
            *value = -value.clone();
        }
        free[i] && free[j]
    });
    Some(form.quad)
}

/// An exact zero eigenvalue can become negative even when every Hessian
/// entry is the nearest binary value to the written coefficient. Only
/// in that case can the source proof replace the floating Hessian test.
/// Require both checks if differentiation also changed a coefficient.
/// A column with a side can only move there: up for 1, down for -1.
pub(crate) fn box_nonnegative(
    p: &Problem,
    row: &Row,
    coefficient: f64,
    weight: f64,
    (free, sides): (&[bool], &[f64]),
    entries: Vec<([usize; 2], Q)>,
    expired: impl Fn() -> bool,
) -> bool {
    // Two columns that can only rise together, or only fall, make their
    // product positive. Then its positive weight costs in all directions.
    let matters = |&([i, j], ref value): &([usize; 2], Q)| {
        let turn = sides[i] * sides[j];
        i == j || turn == 0. || value.is_negative() == (turn > 0.)
    };
    if let Some(written) = written_hessian(p, row, coefficient, weight, free) {
        let rounded = entries.len() == written.len()
            && entries.iter().all(|&([i, j], ref value)| {
                written
                    .get(&[i.min(j), i.max(j)])
                    .is_some_and(|q| q.to_f64() == value.to_f64())
            });
        if !nonnegative(written.into_iter().filter(matters), &expired) {
            return false;
        }
        if rounded {
            return true;
        }
    }
    nonnegative(entries.into_iter().filter(matters), expired)
}

/// A zero pivot is admissible only if the rest of that row vanishes.
/// Either a negative direction or an inconclusive check prevents a claim.
pub(crate) fn nonnegative(
    entries: impl IntoIterator<Item = ([usize; 2], Q)>,
    expired: impl Fn() -> bool,
) -> bool {
    let mut rows = BTreeMap::<usize, BTreeMap<usize, Q>>::new();
    let mut budget = 1_000_000usize;
    for ([i, j], value) in entries {
        if value.is_zero() {
            continue;
        }
        if budget == 0 || !small(&value) {
            return false;
        }
        budget -= 1;
        *rows
            .entry(i.min(j))
            .or_default()
            .entry(i.max(j))
            .or_default() += value;
    }
    while let Some((i, mut row)) = rows.pop_first() {
        if expired() {
            return false;
        }
        let pivot = row.remove(&i).unwrap_or_default();
        if pivot.is_negative() {
            return false;
        }
        row.retain(|_, v| !v.is_zero());
        if row.is_empty() {
            continue;
        }
        if pivot.is_zero() {
            return false;
        }
        for (&j, a) in &row {
            let factor = a / &pivot;
            let dst = rows.entry(j).or_default();
            if expired() || !small(&factor) {
                return false;
            }
            for (&k, b) in row.range(j..) {
                if budget == 0 {
                    return false;
                }
                budget -= 1;
                let entry = dst.entry(k).or_default();
                *entry -= &factor * b;
                if !small(entry) {
                    return false;
                }
            }
        }
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn joint_directions_and_zero_pivots() {
        let check = |items: &[([usize; 2], i32)]| {
            nonnegative(
                items.iter().map(|&(ij, v)| (ij, Q::from_integer(v.into()))),
                || false,
            )
        };
        assert!(check(&[([3, 3], 1), ([5, 3], -2), ([5, 5], 4)]));
        assert!(!check(&[([3, 3], 1), ([3, 5], 2), ([5, 5], 3)]));
        assert!(!check(&[([7, 9], 1)]));
        // Every two-dimensional principal submatrix is positive.
        // The vector of ones nevertheless has negative curvature.
        assert!(!check(&[
            ([0, 0], 3),
            ([1, 1], 3),
            ([2, 2], 3),
            ([1, 0], -2),
            ([1, 2], -2),
            ([0, 2], -2)
        ]));
        assert!(!nonnegative([([0, 0], Q::from_integer(1.into()))], || true));
    }
}
