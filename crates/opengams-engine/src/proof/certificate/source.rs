//! Recheck linear claims on an outer relaxation of the written rows.
//! A small error in a slope or offset need not imply a small objective
//! error. Eliminate and propagate the relaxed rows in exact arithmetic so
//! that large multipliers cannot hide the effect of coefficient rounding.
use super::{Certificate, Cut, Exact, Range, decimal, rational, small};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Problem;
use crate::proof::quadratic::{Coefficient, affine_terms};
use crate::results::Solution;
use num_traits::{Signed, Zero};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};

/// If x=y is a written constraint, f(x)-f(y) is exactly zero. Treating
/// the two copies of a coefficient independently can otherwise lose every
/// bound on a free column. Require matching operations and literal bits,
/// even if two unrelated enclosures happen to have identical endpoints.
pub(crate) fn cancel_copies(
    ops: &[Step],
    equal: &BTreeSet<(usize, usize)>,
    budget: &mut usize,
) -> Option<Vec<Step>> {
    let mut expression = Vec::new();
    let mut starts = Vec::new();
    for &op in ops {
        let at = starts.len().checked_sub(op.arity())?;
        if matches!(op, Step::Binary(Op::Add | Op::Sub)) {
            let (left, right) = expression
                .get(starts[at]..)?
                .split_at(starts[at + 1] - starts[at]);
            // In (b + f(x)) - f(y) compare the last summand only.
            let opposite = if op == Step::Binary(Op::Sub) {
                Op::Add
            } else {
                Op::Sub
            };
            let tail = left
                .strip_suffix(&[Step::Binary(opposite)])
                .filter(|prefix| prefix.len() > right.len())
                .and_then(|prefix| {
                    let start = prefix.len() - right.len();
                    let candidate = &prefix[start..];
                    (crate::algebra::suffix(candidate)? == candidate).then_some((start, candidate))
                });
            let (keep, term) = tail.unwrap_or((0, left));
            *budget = budget.checked_sub(right.len())?;
            if (keep > 0 || op == Step::Binary(Op::Sub))
                && term.len() == right.len()
                && term.iter().zip(right).all(|(&x, &y)| match (x, y) {
                    (Step::Column(a), Step::Column(b)) => {
                        a == b || equal.contains(&(a.min(b), a.max(b)))
                    }
                    (Step::Number(a), Step::Number(b)) => a.to_bits() == b.to_bits(),
                    _ => x == y,
                })
            {
                expression.truncate(starts[at] + keep);
                if keep == 0 {
                    expression.push(Step::Number(0.));
                }
                starts.pop();
                continue;
            }
        }
        if op.arity() == 0 {
            starts.push(expression.len());
        } else {
            starts.truncate(at + 1);
        }
        expression.push(op);
    }
    (expression.len() < ops.len()).then_some(expression)
}

/// Bound the signed row from below, yielding a weaker <= 0 inequality.
/// For a slope in [a,b] and x >= L, ax + min(0,(b-a)L) is a lower
/// bound. The symmetric formula applies at a finite upper endpoint.
/// Without either endpoint there is no global affine minorant.
fn side(terms: &[Coefficient], bounds: &[Range], negate: bool) -> Option<Cut> {
    let mut form = Exact::default();
    for c in terms {
        let (a, b) = if negate {
            (-&c.hi, -&c.lo)
        } else {
            (c.lo.clone(), c.hi.clone())
        };
        let Some(j) = c.column else {
            form.offset += a;
            continue;
        };
        let domain = bounds.get(j)?;
        let slope = if a == b {
            a
        } else {
            let width = &b - &a;
            match (&domain.lower, &domain.upper) {
                (Some(l), Some(h)) if l.abs() > h.abs() => {
                    if h.is_positive() {
                        form.offset -= h * width;
                    }
                    b
                }
                (Some(l), _) => {
                    if l.is_negative() {
                        form.offset += l * width;
                    }
                    a
                }
                (None, Some(h)) => {
                    if h.is_positive() {
                        form.offset -= h * width;
                    }
                    b
                }
                (None, None) => return None,
            }
        };
        if !slope.is_zero() {
            form.coefficients.insert(j, slope);
        }
        if !small(&form.offset) {
            return None;
        }
    }
    Some(Cut { sense: "l", form })
}

/// Rational expressions are already part of the exact certificate.
/// Only inspect the fallback for operations outside ordinary affine
/// arithmetic, such as a logarithm or a square root in the source.
pub(crate) fn confirms(p: &Problem, maximize: bool, out: &Solution) -> Option<()> {
    let mut changed = Vec::new();
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense == "n"
            || r.expression.iter().all(|s| {
                matches!(
                    s,
                    Step::Number(_)
                        | Step::Column(_)
                        | Step::Absent(_)
                        | Step::Neg
                        | Step::Binary(Op::Add | Op::Sub | Op::Mul | Op::Div)
                )
            })
            || Exact::with_numbers(&r.expression, decimal).is_some()
        {
            continue;
        }
        changed.push(i);
    }
    if changed.is_empty() {
        return Some(());
    }
    let mut cert = Certificate::new(p, maximize, out.objective.unwrap_or(0.))?;
    let mut prices = out.duals.clone();
    if prices.len() != p.rows.len() {
        prices = vec![0.; p.rows.len()];
    }
    for &i in &changed {
        cert.rows[i].sense = "n";
    }
    // Only the exact rows may supply bounds for making the relaxation.
    let mut bounds = cert.bounds.clone();
    let infeasible = matches!(out.model_status, 4 | 10);
    if cert.tighten(&mut bounds, 8).is_none() {
        return infeasible.then_some(());
    }
    // For a bound claim, any counterexample has to lie on the improving
    // side of this cutoff. This supplies a finite endpoint even when the
    // objective itself appears with an uncertain slope and no other bound.
    let target = match out.model_status {
        4 | 10 => None,
        8 => Some(&cert.sign * rational(out.bound?)?),
        _ => Some(&cert.sign * rational(out.objective?)? - &cert.tolerance),
    };
    if let Some(value) = &target {
        bounds.first_mut()?.restrict(!maximize, &cert.sign * value);
        if cert.tighten(&mut bounds, 8).is_none() {
            return Some(());
        }
    }
    let mut budget = 2_000_000;
    let mut equalities = None;
    for i in changed {
        let row = &p.rows[i];
        let mut terms = affine_terms(p, &row.expression, &mut budget)?;
        if terms.iter().any(|c| {
            c.lo != c.hi
                && c.column
                    .and_then(|j| bounds.get(j))
                    .is_some_and(|r| r.lower.is_none() && r.upper.is_none())
        }) {
            let equal = equalities.get_or_insert_with(|| {
                p.rows
                    .iter()
                    .filter_map(|r| match &r.expression[..] {
                        &[Step::Column(a), Step::Column(b), Step::Binary(Op::Sub)]
                            if r.sense == "e" =>
                        {
                            Some((a.min(b), a.max(b)))
                        }
                        _ => None,
                    })
                    .collect()
            });
            if let Some(reduced) = cancel_copies(&row.expression, equal, &mut budget) {
                terms = affine_terms(p, &reduced, &mut budget)?;
            }
        }
        let price = std::mem::take(&mut prices[i]);
        for negate in [false, true] {
            if row.sense == (if negate { "l" } else { "g" }) {
                continue;
            }
            if let Some(cut) = side(&terms, &bounds, negate) {
                cert.rows.push(cut);
                prices.push(if negate { -price } else { price });
            }
        }
    }
    cert.bounds = bounds;
    if let Some(target) = &target {
        // The signed combination uses exactly the box on which the
        // minorants were constructed. Try that certificate before doing
        // more propagation, which can create very large denominators.
        if cert
            .bounds
            .first()?
            .end(maximize)
            .is_some_and(|x| &cert.sign * x >= *target)
        {
            return Some(());
        }
        if let Some(point) = out
            .primal
            .iter()
            .map(|&x| rational(x))
            .collect::<Option<Vec<_>>>()
            && cert
                .lower_bound(&point, &prices)
                .is_some_and(|lower| lower >= *target)
        {
            return Some(());
        }
    }
    let mut limits = cert.bounds.clone();
    if cert.tighten(&mut limits, 16).is_none() || limits.iter().any(Range::empty) {
        return Some(());
    }
    if let Some(target) = &target
        && limits
            .first()?
            .end(maximize)
            .is_some_and(|x| &cert.sign * x >= *target)
    {
        return Some(());
    }
    cert.excludes_below(
        target.as_ref(),
        &limits,
        Instant::now() + Duration::from_millis(250),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proof::Q;

    fn q(x: i32) -> Q {
        Q::from_integer(x.into())
    }

    #[test]
    fn signed_minorants_bound_each_endpoint_even_across_zero() {
        let terms = [
            Coefficient {
                column: None,
                lo: q(-7),
                hi: q(4),
            },
            Coefficient {
                column: Some(0),
                lo: q(-2),
                hi: q(3),
            },
        ];
        for (lower, upper) in [
            (Some(-10), Some(-2)),
            (Some(-7), Some(1)),
            (Some(-1), Some(7)),
            (Some(3), Some(7)),
            (None, Some(4)),
            (Some(-4), None),
            (None, None),
        ] {
            let range = Range {
                lower: lower.map(q),
                upper: upper.map(q),
                integer: false,
            };
            for negate in [false, true] {
                let cut = side(&terms, std::slice::from_ref(&range), negate);
                if lower.is_none() && upper.is_none() {
                    assert!(cut.is_none());
                    continue;
                }
                let row = cut.unwrap();
                for x in -12..=12 {
                    if range.contains(&q(x)) {
                        let bound = row.value(&[q(x)]).unwrap();
                        for a in -2..=3 {
                            for b in [-7, 4] {
                                assert!(bound <= q(if negate { -a * x - b } else { a * x + b }));
                            }
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn equalities_preserve_correlations_only_for_identical_expressions() {
        use Step::{Binary, Column, Function, Number};
        let square = |n| {
            [
                Number(2.),
                Function("sqrt"),
                Column(0),
                Binary(Op::Mul),
                Number(n),
                Function("sqrt"),
                Column(1),
                Binary(Op::Mul),
                Binary(Op::Sub),
            ]
        };
        let equal = BTreeSet::from([(0, 1)]);
        let mut budget = 100;
        assert_eq!(
            cancel_copies(&square(2.), &equal, &mut budget),
            Some(vec![Number(0.)])
        );
        assert!(cancel_copies(&square(2.), &BTreeSet::new(), &mut budget).is_none());
        assert!(cancel_copies(&square(2.0_f64.next_up()), &equal, &mut budget).is_none());
        assert!(
            cancel_copies(
                &[Number(0.), Number(-0.), Binary(Op::Sub)],
                &equal,
                &mut budget
            )
            .is_none()
        );
    }
}
