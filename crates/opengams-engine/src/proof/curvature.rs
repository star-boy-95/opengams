//! Sparse symmetric elimination for a positive semidefinite Hessian.
//! Inputs are entries of one triangle, including the actual diagonal.
//! All pivot decisions and Schur complements use rational arithmetic.
use super::{Q, small};
use num_traits::{Signed, Zero};
use std::collections::BTreeMap;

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
