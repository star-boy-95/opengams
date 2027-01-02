//! Recheck linear claims on an outer relaxation of the written rows.
//! A small error in a slope or offset need not imply a small objective
//! error. Eliminate and propagate the relaxed rows in exact arithmetic so
//! that large multipliers cannot hide the effect of coefficient rounding.
use super::{Certificate, Cut, Exact, Q, Range, decimal, enclosed, rational, small};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::clock::Instant;
use crate::generate::{Column, Problem};
use crate::proof::quadratic::{Coefficient, affine_terms};
use crate::results::Solution;
use num_traits::{Signed, ToPrimitive, Zero};
use std::collections::BTreeSet;
use std::time::Duration;

const BUDGET: usize = 2_000_000;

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

impl Certificate {
    /// What a proof has to reach for the claimed optimum or bound. With
    /// irrational data the exact value is not a float, so even a gap of
    /// zero leaves room for its rounding.
    fn target(&self, claim: &Solution) -> Option<Q> {
        let value = match claim.model_status {
            8 => claim.bound?,
            _ => claim.objective?,
        };
        let rounding = rational(1e-12 * value.abs().max(1.))?;
        let mut least = &self.sign * rational(value)? - rounding;
        if claim.model_status != 8 {
            least -= &self.tolerance;
        }
        Some(least)
    }
}

/// The signed value that a proof has to reach for a claimed optimum or
/// bound of a model with irrational coefficients.
pub(crate) fn target(p: &Problem, maximize: bool, claim: &Solution) -> Option<Q> {
    Certificate::at(p, maximize, claim.objective?, &claim.primal)?.target(claim)
}

/// The rows with operations outside ordinary affine arithmetic, such as a
/// logarithm or a square root of the data.
pub(super) fn irrational_rows(p: &Problem) -> Vec<usize> {
    let rational = |s: &Step| {
        matches!(
            s,
            Step::Number(_)
                | Step::Column(_)
                | Step::Absent(_)
                | Step::Neg
                | Step::Binary(Op::Add | Op::Sub | Op::Mul | Op::Div)
        )
    };
    (0..p.rows.len())
        .filter(|&i| {
            let r = &p.rows[i];
            r.sense != "n"
                && !r.expression.iter().all(rational)
                && Exact::with_numbers(&r.expression, decimal).is_none()
        })
        .collect()
}

pub(crate) fn irrational(p: &Problem) -> bool {
    !irrational_rows(p).is_empty()
}

/// The bounds of the columns as written, rounded outward.
pub(crate) fn limits(cols: &[Column]) -> Option<Vec<enclosed::Limits>> {
    let end = |x: f64| x.is_finite().then(|| decimal(x));
    cols.iter()
        .map(|v| {
            enclosed::limits(&Range {
                lower: end(v.lo).map_or(Some(None), |q| q.map(Some))?,
                upper: end(v.up).map_or(Some(None), |q| q.map(Some))?,
                integer: v.integer,
            })
        })
        .collect()
}

/// Every row as written, with its coefficients enclosed.
pub(crate) fn written_rows(p: &Problem) -> Option<Vec<enclosed::Row>> {
    let mut rows = Certificate::new(p, false, 0.)?
        .rows
        .iter()
        .map(enclosed::Row::cut)
        .collect::<Option<Vec<_>>>()?;
    let mut budget = BUDGET;
    for i in irrational_rows(p) {
        let row = &p.rows[i];
        rows[i] =
            enclosed::Row::written(row.sense, &affine_terms(p, &row.expression, &mut budget)?)?;
    }
    Some(rows)
}

/// An exact solution next to the point of the equalities with rational
/// coefficients, and of the inequalities in `tight`, which then hold as
/// equations. It changes only the given columns. With `slope` the constants
/// count as zero. The first result tells which rows it satisfies. Nothing
/// is found after `until`.
pub(crate) fn project(
    p: &Problem,
    mut point: Vec<Q>,
    movable: &[bool],
    slope: bool,
    skip: usize,
    tight: &[bool],
    until: Option<Instant>,
) -> Option<(Vec<bool>, Vec<Q>)> {
    let mut rows = Vec::new();
    let mut met = vec![false; p.rows.len()];
    for (i, row) in p.rows.iter().enumerate() {
        if (row.sense == "e" || tight[i])
            && i != skip
            && let Some(mut form) = Exact::with_numbers(&row.expression, decimal)
        {
            if slope {
                form.offset = Q::zero();
            }
            met[i] = true;
            rows.push(form);
        }
    }
    let value = |form: &Exact, point: &[Q]| form.value(|j| point.get(j).cloned());
    let equations = rows
        .iter()
        .map(|form| {
            let mut line = form.coefficients.clone();
            line.retain(|&j, _| movable.get(j) == Some(&true));
            Some((line, -value(form, &point)?))
        })
        .collect::<Option<_>>()?;
    for (j, step) in super::eliminate(equations, false, until)? {
        *point.get_mut(j)? += step;
    }
    rows.iter()
        .all(|form| value(form, &point).is_some_and(|v| v.is_zero()))
        .then_some((met, point))
}

/// A model with rational coefficients that contains every point of the
/// written one. Each irrational row becomes a slightly weaker inequality,
/// an equality becomes two. None if there is no such row, or if a column
/// without any limit has a rounded coefficient.
pub(crate) fn relaxation(p: &Problem) -> Option<Problem> {
    let changed = irrational_rows(p);
    if changed.is_empty() {
        return None;
    }
    let cert = Certificate::new(p, false, 0.)?;
    let mut bounds = cert.bounds.clone();
    if bounds
        .iter()
        .any(|r| r.lower.is_none() && r.upper.is_none())
    {
        // The other rows may limit a column that is defined by them.
        let mut exact = cert;
        for &i in &changed {
            exact.rows[i].sense = "n";
        }
        exact.tighten(&mut bounds, 3)?;
    }
    let mut budget = BUDGET;
    let mut out = p.clone();
    let mut added = Vec::new();
    for i in changed {
        let row = &p.rows[i];
        let mut terms = affine_terms(p, &row.expression, &mut budget)?;
        for c in terms.iter_mut().filter(|c| c.column.is_some()) {
            // The new rows are read as decimals, like any other model.
            if c.lo != c.hi || decimal(c.lo.to_f64()?)? != c.lo {
                c.lo = decimal(c.lo.to_f64()?.next_down())?;
                c.hi = decimal(c.hi.to_f64()?.next_up())?;
            }
        }
        out.rows[i].sense = "n";
        for negate in [false, true] {
            if row.sense == (if negate { "l" } else { "g" }) {
                continue;
            }
            let cut = side(&terms, &bounds, negate)?;
            let constant = crate::proof::outward_pair(&cut.form.offset)?[0].next_down();
            let mut affine = Affine::default();
            affine.constant = constant;
            for (&j, a) in &cut.form.coefficients {
                affine = affine.add(Affine::column(j).scaled(a.to_f64()?), false);
            }
            added.push(row.replaced("l", affine));
        }
    }
    out.rows.extend(added);
    Some(out)
}

/// Rational expressions are already part of the exact certificate.
/// Only inspect the fallback for operations outside ordinary affine
/// arithmetic, such as a logarithm or a square root in the source.
pub(crate) fn confirms(p: &Problem, maximize: bool, out: &Solution) -> Option<()> {
    let changed = irrational_rows(p);
    if changed.is_empty() {
        return Some(());
    }
    let mut cert = Certificate::at(p, maximize, out.objective.unwrap_or(0.), &out.primal)?;
    let mut prices = out.duals.clone();
    if prices.len() != p.rows.len() {
        prices = vec![0.; p.rows.len()];
    }
    let infeasible = matches!(out.model_status, 4 | 10);
    // For a bound claim, any counterexample has to lie on the improving
    // side of this cutoff. This supplies a finite endpoint even when the
    // objective itself appears with an uncertain slope and no other bound.
    let target = if infeasible {
        None
    } else {
        Some(cert.target(out)?)
    };
    let mut budget = BUDGET;
    let written = changed
        .iter()
        .map(|&i| affine_terms(p, &p.rows[i].expression, &mut budget))
        .collect::<Option<Vec<_>>>()?;
    if let Some(target) = &target {
        let mut rows = cert
            .rows
            .iter()
            .map(enclosed::Row::cut)
            .collect::<Option<Vec<_>>>()?;
        for (&i, terms) in changed.iter().zip(&written) {
            rows[i] = enclosed::Row::written(p.rows[i].sense, terms)?;
        }
        if cert
            .program(rows)
            .and_then(|program| program.lower_bound(&prices))
            .and_then(rational)
            .is_some_and(|bound| bound >= *target)
        {
            return Some(());
        }
    }
    for &i in &changed {
        cert.rows[i].sense = "n";
    }
    // Only the exact rows may supply bounds for making the relaxation.
    let mut bounds = cert.bounds.clone();
    if cert.tighten(&mut bounds, 8).is_none() {
        return infeasible.then_some(());
    }
    if let Some(value) = &target {
        bounds.first_mut()?.restrict(!maximize, &cert.sign * value);
        if cert.tighten(&mut bounds, 8).is_none() {
            return Some(());
        }
    }
    let mut equalities = None;
    for (i, mut terms) in changed.into_iter().zip(written) {
        let row = &p.rows[i];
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
                .lower_bound(&point, &prices, None)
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
