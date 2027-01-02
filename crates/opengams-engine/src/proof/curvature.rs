//! Sparse symmetric elimination for a positive semidefinite Hessian.
//! Inputs are entries of one triangle, including the actual diagonal.
//! All pivot decisions and Schur complements use rational arithmetic.
use super::{
    Q, decimal,
    form::{Atom, Curve, Form, Quadratic, accumulate},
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

/// The form with each square or product of linear terms written out, if
/// nothing else bends in it.
fn squares_expanded(mut form: Form, budget: &mut usize) -> Option<Form> {
    for (weight, atom) in std::mem::take(&mut form.atoms) {
        let (a, b) = match &atom {
            Atom::Unary(Curve::Power(2.), a) => (a, a),
            Atom::Product(a, b) => (a, b),
            _ => return None,
        };
        if !a.affine() || !b.affine() {
            return None;
        }
        let item = Form::expanded(&a.line, &b.line, budget)?;
        form.line.add(&item.line, &weight)?;
        for (pair, value) in item.quad {
            accumulate(&mut form.quad, pair, &weight * value)?;
        }
    }
    Some(form)
}

/// Whether only the objective bends, and never down for a minimum or up for a
/// maximum, by the coefficients as written. Then the slopes at one point
/// bound the objective everywhere. The objective is column zero.
pub(crate) fn convex_objective(p: &Problem, maximize: bool, expired: impl Fn() -> bool) -> bool {
    let free = |j: usize| !p.cols[j].lo.is_finite() && !p.cols[j].up.is_finite();
    let mut curved = None;
    for (i, row) in p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n") {
        if row.affine.is_none() && curved.replace(i).is_some() {
            return false;
        }
    }
    let Some(own) = curved.filter(|&i| free(0) && p.rows[i].sense == "e") else {
        return false;
    };
    let (mut budget, zero) = (1_000_000, Q::zero());
    for (i, row) in p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n") {
        let form = Form::with_numbers(&row.expression, &p.cols, &mut budget, decimal);
        let Some(form) = form.and_then(|form| squares_expanded(form, &mut budget)) else {
            return false;
        };
        let slope = form.line.a.get(&0).unwrap_or(&zero);
        if i != own {
            // Another row could hold the objective back.
            if !slope.is_zero() {
                return false;
            }
            continue;
        }
        if slope.is_zero() || form.quad.keys().any(|pair| pair.contains(&0)) {
            return false;
        }
        // In k*z + q(x) = b, z bends the other way than q if k is positive.
        let turn = slope.is_positive() != maximize;
        if !nonnegative(hessian(&form, turn), &expired) {
            return false;
        }
    }
    true
}

fn hessian(form: &Form, negative: bool) -> impl Iterator<Item = ([usize; 2], Q)> + '_ {
    form.quad.iter().map(move |(&[i, j], value)| {
        let value = if i == j { value + value } else { value.clone() };
        ([i, j], if negative { -value } else { value })
    })
}

/// Whether a quadratic row is convex, or concave if not `up`, by the coefficients as
/// written.
pub(crate) fn bends(p: &Problem, row: &Row, up: bool, expired: impl Fn() -> bool) -> bool {
    let mut budget = 1_000_000;
    Form::with_numbers(&row.expression, &p.cols, &mut budget, decimal)
        .and_then(|form| squares_expanded(form, &mut budget))
        .is_some_and(|form| nonnegative(hessian(&form, !up), expired))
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

    /// Only an objective proven to bend one way, as the numbers are written,
    /// may be bounded by its slopes.
    #[test]
    fn a_convex_objective_is_proven_from_the_written_numbers() {
        let cases = [
            (
                "o.. z =e= 1e-9*sqr(x-0.3) + 4e-9*sqr(y) + 4e-9*x*y;",
                true,
                false,
            ),
            // The same with one digit more bends down along x = -2*y.
            (
                "o.. z =e= 1e-9*sqr(x) + 4e-9*sqr(y) + 4.000000001e-9*x*y;",
                false,
                false,
            ),
            ("o.. z =e= x*y;", false, false),
            ("o.. z =e= sqr(x - y - 1) + sqr(x + 2*y - 3);", true, false),
            (
                "o.. z =e= sqr(x - y - 1) - 0.1*sqr(x + 2*y - 3);",
                false,
                false,
            ),
            ("o.. z =e= -sqr(x) - sqr(y);", false, true),
            ("o.. 2*z + sqr(x) + sqr(y) =e= 1;", false, true),
            ("o.. sqr(x) + sqr(y) =e= 2*z;", true, false),
            // Something else than the curvature could hold the objective.
            ("o.. z =g= sqr(x) + sqr(y);", false, false),
            ("z.lo = 0; o.. z =e= sqr(x) + sqr(y);", false, false),
            (
                "Equation b; b.. z + x =g= 1; o.. z =e= sqr(x) + sqr(y);",
                false,
                false,
            ),
            (
                "Equation b; b.. sqr(x) + y =l= 1; o.. z =e= sqr(x) + sqr(y);",
                false,
                false,
            ),
            ("o.. z =e= sqr(x) + exp(y);", false, false),
            ("o.. z =e= sqr(x) + z*y;", false, false),
            (
                "Equation b; b.. x + 3*y =g= 1; o.. z =e= sqr(x) + sqr(y);",
                true,
                false,
            ),
        ];
        for (rows, convex, concave) in cases {
            let source = format!("Variables z,x,y; Equation o; {rows}");
            let (p, _) = crate::nonlinear::tests::generated(&source);
            assert_eq!(convex_objective(&p, false, || false), convex, "min {rows}");
            assert_eq!(convex_objective(&p, true, || false), concave, "max {rows}");
            // Without time nothing is proven.
            assert!(!convex_objective(&p, false, || true), "{rows}");
        }
    }
}
