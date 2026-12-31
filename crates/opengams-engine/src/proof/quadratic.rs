//! Check the coefficients away from the candidate as well. A lost
//! quadratic term can leave both the value and the gradient at zero
//! unchanged while turning a maximum into a minimum. A non-polynomial
//! operation is paired with the same operation in the graph. Changes
//! in its operands must be bounded and carried through every parent.
mod effect;
mod points;
mod priced;
mod repeated;
mod witness;
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::{Problem, Row};
use crate::tape::enclosure::{Range, apply};
use crate::tape::{Program, compile::Action, kernel::Kernel};
use opengams_native::precise::Binary as B;
pub(crate) use points::Claim;
use points::{Activities, Limits};
pub(crate) use priced::supports;
pub(crate) use witness::{Coefficient, affine_terms, original_ray};

use std::collections::{BTreeMap, BTreeSet};

// Each key is a sorted pair of columns. ONE is the factor 1.
const ONE: usize = usize::MAX;
const CONSTANT: [usize; 2] = [ONE, ONE];
const LIMIT: usize = 2_000_000;
/// Work per step of the text, as long as no sums are multiplied.
const LINEAR: usize = 2;
/// Work in a second, on a slow machine.
const SPEED: f64 = 1e6;
/// Memory for each step of the longest row.
const BYTES: u64 = 500;

#[derive(Clone, Copy)]
struct Atom {
    result: usize,
    kernel: Kernel,
    left: usize,
    right: Option<usize>,
}

struct Operands {
    left: Poly,
    right: Option<Poly>,
    exponent: Option<Range>,
}

/// The original and compiled forms visit children before parents. Match
/// each operation in that order. Save any changed arguments for the two
/// independent box checks, keyed by their result in the compiled graph.
#[derive(Default)]
struct Atoms {
    inputs: BTreeMap<usize, Poly>,
    pending: Vec<Atom>,
    changes: BTreeMap<usize, Operands>,
    repeated: Option<repeated::Repeated>,
    used: usize,
    missing: bool,
    elided_power: bool,
    /// Enclose every number as the decimal that was written, like the
    /// exact rows do, and not only as its nearest float.
    decimals: bool,
}
impl Atoms {
    fn next(&mut self) -> Option<&Atom> {
        let next = self.pending.get(self.used);
        self.missing |= next.is_none();
        next
    }

    fn take(&mut self, k: Kernel, a: Poly, b: Option<Poly>) -> Option<Poly> {
        self.pair(k, a, b, None)
    }

    fn power(&mut self, a: Poly, exponent: Range, p: &Problem) -> Option<Poly> {
        // The affine collector can turn x^p into 1 or x when p rounds
        // to zero or one. Factor out that integer power and enclose the
        // remaining x^(p-n) over the whole positive finite box. The
        // resulting interval coefficient must pass the full loss bound.
        if self.pending.is_empty() && a.terms.len() == 1 {
            let (&[j, k], coefficient) = a.terms.first_key_value()?;
            let [lo, hi] = exponent.ends()?;
            let n = lo.round();
            // A zero exponent may have removed the base from the
            // solver altogether. Its declared box still constrains the
            // original power. Never substitute the starting value.
            let [lower, upper] = match p.cols.get(j) {
                Some(col) => [col.lo, col.up],
                None if n == 0. => *p.omitted.get(&(ONE - 1).checked_sub(j)?)?,
                None => return None,
            };
            if k == ONE
                && coefficient.same_point(&Range::number(1.)?)
                && lower > 0.
                && lower <= upper
                && upper.is_finite()
                && n == hi.round()
                && matches!(n, 0. | 1.)
            {
                let base = Range::number(lower)?.hull(Range::number(upper)?);
                let factor = base.binary(B::Pow, &exponent.binary(B::Sub, &Range::number(n)?)?)?;
                self.elided_power = true;
                if n == 0. {
                    return Poly::scalar(factor);
                }
                return Some(Poly {
                    terms: BTreeMap::from([([j, ONE], factor)]),
                    degree: 1,
                });
            }
        }
        let k @ Kernel::FixedPow(c) = self.next()?.kernel else {
            return None;
        };
        let changed = (!exponent.same_point(&Range::number(c)?)).then_some(exponent);
        self.pair(k, a, None, changed)
    }

    fn pair(
        &mut self,
        k: Kernel,
        a: Poly,
        b: Option<Poly>,
        exponent: Option<Range>,
    ) -> Option<Poly> {
        let op = *self.next()?;
        if op.kernel != k {
            return None;
        }
        let same_right = match (&b, op.right) {
            (None, None) => true,
            (Some(b), Some(j)) => b.identical(self.inputs.get(&j)?),
            _ => return None,
        };
        if !same_right || exponent.is_some() || !a.identical(self.inputs.get(&op.left)?) {
            self.changes.insert(
                op.result,
                Operands {
                    left: a,
                    right: b,
                    exponent,
                },
            );
        }
        self.used += 1;
        Poly::column(op.result)
    }

    // Retain expanded forms only for the current row. A model can have
    // many thousands of columns, yet only a handful in any one row.
    fn compiled(t: &Program, root: usize, budget: &mut usize) -> Option<Self> {
        let mut order = BTreeSet::new();
        let mut todo = vec![root];
        while let Some(i) = todo.pop() {
            if !order.insert(i) {
                continue;
            }
            *budget = budget.checked_sub(1)?;
            match *t.actions.get(i)? {
                Action::Input | Action::Constant(_) => (),
                Action::Sum { start, end, .. } => {
                    todo.extend(t.terms.get(start..end)?.iter().map(|&(j, _)| j));
                }
                Action::Apply(_, left, right) => {
                    todo.push(left);
                    todo.extend(right);
                }
            }
        }
        let mut out = Self::default();
        for i in order {
            let inputs = &out.inputs;
            let value = match t.actions[i] {
                Action::Input => Poly::column(i)?,
                Action::Constant(c) => Poly::number(c)?,
                Action::Sum {
                    constant,
                    start,
                    end,
                } => {
                    let mut sum = Poly::number(constant)?;
                    for &(j, c) in &t.terms[start..end] {
                        sum.accumulate(inputs.get(&j)?, c, budget)?;
                    }
                    sum
                }
                Action::Apply(Kernel::Mul, a, Some(b)) if inputs.get(&a)?.fits(inputs.get(&b)?) => {
                    inputs[&a].times(&inputs[&b], budget)?
                }
                Action::Apply(Kernel::Square | Kernel::FixedPow(2.), a, None)
                    if inputs.get(&a)?.expand_square() =>
                {
                    inputs[&a].times(&inputs[&a], budget)?
                }
                Action::Apply(kernel, left, right) => {
                    out.pending.push(Atom {
                        result: i,
                        kernel,
                        left,
                        right,
                    });
                    Poly::column(i)?
                }
            };
            out.inputs.insert(i, value);
        }
        Some(out)
    }
}
// A long sum of independently normalized squares may have a common
// denominator hundreds of thousands of bits long. Round each operation
// outwards instead of imposing a limit on that denominator. Any uncertainty
// in the result counts against the comparison tolerance.
#[derive(Default)]
struct Poly {
    terms: BTreeMap<[usize; 2], Range>,
    // Retain degree before cancellation so the two traversals split
    // products at the same place. A rounded-away quadratic factor must
    // not turn a cubic into a constant on just the solver side.
    degree: u8,
}
impl Poly {
    fn identical(&self, other: &Self) -> bool {
        self.terms.len() == other.terms.len()
            && self
                .terms
                .iter()
                .zip(&other.terms)
                .all(|((j, x), (k, y))| j == k && x.same_point(y))
    }
    fn is_constant(&self) -> bool {
        self.terms.keys().all(|&key| key == CONSTANT)
    }
    // Keep an affine shift inside its operation. The coefficient of
    // sqr(y) in the source is independent of the one in sqr(y+1).
    // Expanding the second term before testing the first coefficient
    // could mistake ordinary rounding for the loss of that coefficient.
    fn expand_square(&self) -> bool {
        self.degree <= 1 && (self.terms.len() <= 1 || !self.terms.contains_key(&CONSTANT))
    }
    fn fits(&self, b: &Self) -> bool {
        self.degree == 0 || b.degree == 0 || self.expand_square() && b.expand_square()
    }
    fn number(x: f64) -> Option<Self> {
        if x == 0. {
            return Some(Self::default());
        }
        Self::scalar(Range::number(x)?)
    }
    /// A number as its decimal, which the exact rows use as well. A tie
    /// between two rows must not depend on the rounding of a literal.
    fn written(x: f64) -> Option<Self> {
        let exact = super::decimal(x)?;
        let [n, d] = [exact.numer(), exact.denom()].map(|v| super::Q::from_integer(v.clone()));
        let ([a, b], [c, e]) = (super::outward_pair(&n)?, super::outward_pair(&d)?);
        let ends = |lo, hi| Some(Range::number(lo)?.hull(Range::number(hi)?));
        Self::scalar(ends(a, b)?.binary(B::Div, &ends(c, e)?)?)
    }
    fn scalar(x: Range) -> Option<Self> {
        let mut a = Self::default();
        a.add(CONSTANT, x)?;
        Some(a)
    }
    fn column(j: usize) -> Option<Self> {
        Some(Self {
            terms: BTreeMap::from([([j, ONE], Range::number(1.)?)]),
            degree: 1,
        })
    }
    fn constant(mut self) -> Option<Range> {
        if self.terms.is_empty() {
            Range::number(0.)
        } else if self.terms.len() == 1 {
            self.terms.remove(&CONSTANT)
        } else {
            None
        }
    }
    fn add(&mut self, key: [usize; 2], value: Range) -> Option<()> {
        use std::collections::btree_map::Entry;
        if value.ends() == Some([0., 0.]) {
            return Some(());
        }
        match self.terms.entry(key) {
            Entry::Vacant(slot) => {
                slot.insert(value);
            }
            Entry::Occupied(mut slot) => {
                let total = slot.get().binary(B::Add, &value)?;
                if total.ends() == Some([0., 0.]) {
                    slot.remove();
                } else {
                    slot.insert(total);
                }
            }
        }
        Some(())
    }
    fn accumulate(&mut self, other: &Self, c: f64, budget: &mut usize) -> Option<()> {
        *budget = budget.checked_sub(other.terms.len())?;
        self.degree = self.degree.max(other.degree);
        for (&key, v) in &other.terms {
            self.add(key, v.scale(c)?)?;
        }
        Some(())
    }
    fn neg(mut self) -> Option<Self> {
        for v in self.terms.values_mut() {
            *v = v.neg()?;
        }
        Some(self)
    }
    fn divide(mut self, c: &Range) -> Option<Self> {
        if self.terms.is_empty() {
            Range::number(0.)?.binary(B::Div, c)?;
        }
        for v in self.terms.values_mut() {
            *v = v.binary(B::Div, c)?;
        }
        Some(self)
    }
    fn times(&self, b: &Self, budget: &mut usize) -> Option<Self> {
        *budget = budget.checked_sub(self.terms.len().checked_mul(b.terms.len())?)?;
        let mut out = Self {
            degree: self.degree + b.degree,
            ..Default::default()
        };
        for (&a, x) in &self.terms {
            for (&b, y) in &b.terms {
                let key = if a == CONSTANT {
                    b
                } else if b == CONSTANT {
                    a
                } else if a[1] == ONE && b[1] == ONE {
                    [a[0].min(b[0]), a[0].max(b[0])]
                } else {
                    return None;
                };
                out.add(key, x.binary(B::Mul, y)?)?;
            }
        }
        Some(out)
    }
    fn original(ops: &[Step], p: &Problem, budget: &mut usize, atoms: &mut Atoms) -> Option<Self> {
        let mut stack: Vec<Self> = Vec::new();
        for (i, &op) in ops.iter().enumerate() {
            let value = match op {
                Step::Number(x) if atoms.decimals && x != 0. => Self::written(x)?,
                Step::Number(x) => Self::number(x)?,
                Step::Column(j) => Self::column(j)?,
                Step::Absent(j) => Self::column((ONE - 1).checked_sub(j)?)?,
                Step::Neg => stack.pop()?.neg()?,
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    let mut a = stack.pop()?;
                    match op {
                        Op::Add | Op::Sub => {
                            a.degree = a.degree.max(b.degree);
                            for (k, v) in b.terms {
                                a.add(k, if op == Op::Add { v } else { v.neg()? })?;
                            }
                            a
                        }
                        Op::Mul if a.fits(&b) => a.times(&b, budget)?,
                        Op::Mul => atoms.take(Kernel::Mul, a, Some(b))?,
                        Op::Div if b.is_constant() => a.divide(&b.constant()?)?,
                        Op::Div => atoms.take(Kernel::Div, a, Some(b))?,
                        Op::Data(f) => Self::scalar(crate::tape::enclosure::data_function(
                            f,
                            &a.constant()?,
                            &b.constant()?,
                        )?)?,
                        Op::Binomial if a.is_constant() && b.is_constant() => {
                            Self::scalar(a.constant()?.binomial(&b.constant()?)?)?
                        }
                        Op::Binomial => atoms.take(Kernel::Binomial, a, Some(b))?,
                        Op::Atan2 if a.is_constant() && b.is_constant() => {
                            Self::scalar(a.constant()?.binary(B::Atan2, &b.constant()?)?)?
                        }
                        Op::Atan2 => atoms.take(Kernel::Atan2, a, Some(b))?,
                        Op::Smooth(f) => {
                            let width = b.constant()?;
                            if a.is_constant() {
                                Self::scalar(a.constant()?.smooth(f, &width)?)?
                            } else {
                                let [lo, hi] = width.ends()?;
                                if lo != hi || lo <= 0. {
                                    return None;
                                }
                                atoms.take(Kernel::Smooth(f, lo), a, None)?
                            }
                        }
                        Op::SignPow => {
                            let exponent = b.constant()?;
                            if a.is_constant() {
                                Self::scalar(a.constant()?.sign_power(&exponent)?)?
                            } else {
                                let [lo, hi] = exponent.ends()?;
                                if lo != hi || lo <= 0. {
                                    return None;
                                }
                                atoms.take(Kernel::SignPow(lo), a, None)?
                            }
                        }
                        Op::Pow if !b.is_constant() => atoms.take(Kernel::Pow, a, Some(b))?,
                        Op::Pow => {
                            let c = b.constant()?;
                            match c.ends()? {
                                [0., 0.] => Self::number(1.)?,
                                [1., 1.] => a,
                                [2., 2.] if a.expand_square() => a.times(&a, budget)?,
                                _ if !a.is_constant() => atoms.power(a, c, p)?,
                                _ => Self::scalar(a.constant()?.binary(B::Pow, &c)?)?,
                            }
                        }
                        _ => return None,
                    }
                }
                Step::Function("sqr") => {
                    let a = stack.pop()?;
                    if a.expand_square() {
                        a.times(&a, budget)?
                    } else {
                        atoms.take(Kernel::Square, a, None)?
                    }
                }
                Step::Extremum(minimum) => {
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    let k = if minimum { Kernel::Min } else { Kernel::Max };
                    if a.is_constant() && b.is_constant() {
                        Self::scalar(apply(k, &a.constant()?, Some(&b.constant()?))?)?
                    } else {
                        atoms.take(k, a, Some(b))?
                    }
                }
                Step::Function(name) => {
                    let a = stack.pop()?;
                    if a.is_constant() {
                        Self::scalar(crate::tape::enclosure::function(name, &a.constant()?)?)?
                    } else {
                        atoms.take(Kernel::unary(name)?, a, None)?
                    }
                }
                Step::SmoothMin(sine) => {
                    let width = stack.pop()?.constant()?;
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    if a.is_constant() && b.is_constant() {
                        Self::scalar(crate::tape::enclosure::smooth_min(
                            sine,
                            &a.constant()?,
                            &b.constant()?,
                            &width,
                        )?)?
                    } else {
                        let [mu, upper] = width.ends()?;
                        if mu != upper {
                            return None;
                        }
                        atoms.take(Kernel::SmoothMin(sine, mu), a, Some(b))?
                    }
                }
            };
            let value = if op.discontinuous() {
                Self::scalar(crate::tape::enclosure::include_observed(
                    value.constant()?,
                    &ops[..=i],
                    budget,
                )?)?
            } else {
                value
            };
            stack.push(value);
        }
        if stack.len() != 1 {
            return None;
        }
        stack.pop()
    }
}

/// Independent coefficient check for linear rows containing constants
/// such as sqrt(2). Expand the unfurled source with directed intervals.
/// A coefficient is harmless only if its discrepancy is ordinary rounding
/// or bounded uniformly over the entire domain, even for an unused column.
pub(crate) fn affine_agreement(
    p: &Problem,
    row: &Row,
    constant: f64,
    tolerance: f64,
) -> Option<bool> {
    let mut budget = work_limit([row], time_limit(p));
    let mut atoms = Atoms::default();
    let mut original = Poly::original(&row.expression, p, &mut budget, &mut atoms)?;
    if original.terms.keys().any(|k| k[1] != ONE) {
        return None;
    }
    let affine = row.affine.as_ref()?;
    let mut bias = original
        .terms
        .remove(&CONSTANT)
        .unwrap_or(Range::number(0.)?);
    for &j in affine.terms.keys() {
        if p.cols.get(j)?.lo != p.cols[j].up {
            original.terms.entry([j, ONE]).or_insert(Range::number(0.)?);
        }
    }
    for ([j, _], c) in original.terms {
        let Some(col) = p.cols.get(j) else {
            return Some(false);
        };
        if col.lo == col.up {
            bias = bias.binary(B::Add, &c.scale(col.lo)?)?;
            continue;
        }
        let have = affine.terms.get(&j).copied().unwrap_or(0.);
        // Even a tiny coefficient can decide which side of a binding
        // inequality is feasible. A bounded column and a small activity
        // error do not justify reversing or losing its sign.
        let [lower, upper] = c.ends()?;
        if have > 0. && lower <= 0.
            || have < 0. && upper >= 0.
            || have == 0. && (lower > 0. || upper < 0.)
        {
            return Some(false);
        }
        let [lo, hi] = c.binary(B::Sub, &Range::number(have)?)?.ends()?;
        let error = lo.abs().max(hi.abs());
        if error == 0.
            || !atoms.elided_power
                && (error <= 1e-12 * have.abs() || lo <= 0. && hi >= 0. && error <= 1e-60)
        {
            continue;
        }
        if error * col.lo.abs().max(col.up.abs()) > tolerance {
            return Some(false);
        }
    }
    let [l, h] = bias.binary(B::Sub, &Range::number(constant)?)?.ends()?;
    Some(l.abs().max(h.abs()) <= tolerance)
}

/// The work allowed for a comparison of these rows in so many seconds. A
/// table of coefficients is no product of sums, so its size alone does not
/// end the comparison. A single row of that size needs memory for its terms.
fn work_limit<'a>(rows: impl IntoIterator<Item = &'a Row>, seconds: f64) -> usize {
    let (mut all, mut longest) = (0, 0);
    for r in rows {
        let steps = r.expression.len() + r.folded.len();
        all += steps;
        longest = longest.max(steps);
    }
    let fits = |free: u64| longest as u64 * BYTES <= free / 2;
    if longest > LIMIT && !opengams_native::memory::available().is_some_and(fits) {
        return LIMIT;
    }
    // Without time left this conversion gives zero.
    LIMIT + (LINEAR * all).min((seconds * SPEED) as usize)
}

/// The time limit of a solve.
fn time_limit(p: &Problem) -> f64 {
    p.options.get("reslim").copied().unwrap_or(60.)
}

/// Expand the folded actions independently, with checked work limits on
/// outer products. An inconclusive comparison leaves the verdict open.
pub(crate) fn unchanged(p: &Problem, t: &mut Program, x: &[f64], claim: Claim<'_>) -> Option<bool> {
    unchanged_within(p, t, x, claim, time_limit(p))
}

/// The same if only so many seconds are left.
pub(crate) fn unchanged_within(
    p: &Problem,
    t: &mut Program,
    x: &[f64],
    claim: Claim<'_>,
    seconds: f64,
) -> Option<bool> {
    let budget = work_limit(&p.rows, seconds);
    compare(p, t, x, claim, budget)
}

fn compare(
    p: &Problem,
    t: &mut Program,
    x: &[f64],
    claim: Claim<'_>,
    mut budget: usize,
) -> Option<bool> {
    let Activities::Checked(limits) = claim.limits(p, t, x)? else {
        return Some(false);
    };
    for ((r, &root), tol) in p
        .rows
        .iter()
        .filter(|r| r.sense != "n")
        .zip(&t.roots)
        .zip(limits)
    {
        let mut atoms = Atoms::compiled(t, root, &mut budget)?;
        for ops in std::iter::once(&r.expression)
            .chain((!r.folded.is_empty() && r.expression != r.folded).then_some(&r.folded))
        {
            let mut same = |ops: &[Step], budget: &mut usize| {
                atoms.used = 0;
                atoms.elided_power = false;
                atoms.changes.clear();
                let Some(original) = Poly::original(ops, p, budget, &mut atoms) else {
                    return tol
                        .refuted_at_bound(p, r, x, atoms.missing)
                        .then_some(false);
                };
                if atoms.used != atoms.pending.len() {
                    return None;
                }
                let graph = atoms.inputs.get(&root)?;
                if atoms.repeated.is_none()
                    && (!atoms.changes.is_empty() || !original.identical(graph))
                {
                    atoms.repeated = atoms.repeats(t, budget)?;
                }
                let graph = atoms.inputs.get(&root)?;
                atoms.agrees(&original, graph, p, x, tol, budget)
            };
            let first = same(ops, &mut budget);
            if first == Some(true) {
                continue;
            }
            // In a + y/3 - y/3 the two enclosures of 1/3 do not cancel,
            // but equal expressions do.
            let equal = BTreeSet::new();
            let reduced = crate::proof::certificate::cancel_copies(ops, &equal, &mut budget);
            if reduced.is_none_or(|ops| same(&ops, &mut budget) != Some(true)) {
                return first;
            }
        }
    }
    Some(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column as Variable;
    fn single_row(expression: Vec<Step>, upper: f64) -> (Problem, Program) {
        let (affine, folded) = crate::algebra::fold(&expression, 1).unwrap();
        let problem = Problem {
            cols: vec![Variable {
                name: "x".into(),
                key: vec![],
                lo: 0.,
                up: upper,
                initial: 0.,
                integer: false,
            }],
            rows: vec![crate::generate::Row {
                name: "e".into(),
                key: vec![],
                sense: "e",
                expression,
                folded,
                affine,
                rhs: 0.,
                level_shift: 0.,
                line: 1,
                pair: None,
            }],
            ..Default::default()
        };
        let graph = crate::nonlinear::compile(1, &problem.rows, 1).unwrap();
        (problem, graph)
    }

    #[test]
    fn only_a_local_minimum_limits_the_reach_of_ordinary_rounding() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let rounded = vec![Column(0), Function("sqr"), Number(3.), Binary(Op::Div)];
        let (p, mut t) = single_row(rounded, 1e9);
        let local = || Claim::Minimum(&[1e-6]);
        assert_eq!(unchanged(&p, &mut t, &[0.], local()), Some(true));
        assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
        assert_eq!(unchanged(&p, &mut t, &[1e9], local()), Some(false));
        // A factor that rounded to zero needs the full box in both cases.
        let lost = vec![
            Number(10.),
            Number(1e-16),
            Binary(Op::Add),
            Number(10.),
            Binary(Op::Sub),
            Column(0),
            Function("sqr"),
            Binary(Op::Mul),
        ];
        let (p, mut t) = single_row(lost, 1e9);
        assert_eq!(unchanged(&p, &mut t, &[0.], local()), Some(false));
        assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
    }

    #[test]
    fn same_source_and_folded_tree_do_not_certify_the_compiled_sum() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        // The start exposes a lost square invisible at the returned point.
        let (p, mut t) = single_row(
            vec![
                Column(0),
                Function("sqr"),
                Number(1e16),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Sub),
            ],
            2.,
        );
        assert_eq!(p.rows[0].expression, p.rows[0].folded);
        assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
    }

    #[test]
    fn a_rounded_step_can_remove_an_entire_branch_at_a_bound() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (p, mut t) = single_row(
            vec![
                Column(0),
                Function("sqr"),
                Number(1e16),
                Number(1.),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Sub),
                Function("round"),
                Number(0.),
                Number(0.5),
                Column(0),
                Binary(Op::Sub),
                Extremum(false),
                Function("sqr"),
                Binary(Op::Mul),
                Binary(Op::Add),
            ],
            1.,
        );
        assert_eq!(p.rows[0].interval(&[0.]), Some([0., 0.25]));
        assert_eq!(unchanged(&p, &mut t, &[1.], Claim::Infeasible), Some(false));
    }

    #[test]
    fn a_missing_branch_needs_full_bounds_even_for_a_local_claim() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (mut p, mut t) = single_row(vec![Column(0), Function("sqr")], 4.);
        // The entire additional term vanishes at the start and throughout
        // the local neighborhood, but is 25 at the lower variable bound.
        p.rows[0].expression.extend([
            Number(10.),
            Number(1e-16),
            Binary(Op::Add),
            Number(10.),
            Binary(Op::Sub),
            Number(1e9),
            Number(0.),
            Number(0.5),
            Column(0),
            Binary(Op::Sub),
            Extremum(false),
            Binary(Op::Mul),
            Function("sqr"),
            Binary(Op::Mul),
            Binary(Op::Add),
        ]);
        assert_eq!(
            unchanged(&p, &mut t, &[1.], Claim::Minimum(&[1e-6])),
            Some(false)
        );
    }

    #[test]
    fn both_branches_of_an_extremum_are_checked_away_from_a_tie() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        for min in [false, true] {
            let sign = if min { -1. } else { 1. };
            let (mut p, mut t) = single_row(
                vec![
                    Number(sign),
                    Number(0.5 * sign),
                    Column(0),
                    Binary(Op::Mul),
                    Extremum(min),
                ],
                4.,
            );
            assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(true));
            p.rows[0].expression[1] = Number(0.25 * sign);
            assert_ne!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(true));
        }
    }

    #[test]
    fn nonlinear_operands_require_agreement_even_at_a_flat_point() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let expression = vec![
            Column(0),
            Function("sqr"),
            Column(1),
            Number(1.),
            Binary(Op::Add),
            Binary(Op::Div),
            Function("exp"),
        ];
        let mut builder = crate::tape::Builder::new(2).unwrap();
        builder.expression(&expression).unwrap();
        let mut graph = builder.finish().unwrap();
        let mut p = Problem::default();
        for name in ["x", "y"] {
            p.cols.push(Variable {
                name: name.into(),
                key: vec![],
                lo: 0.,
                up: 2.,
                initial: 0.,
                integer: false,
            });
        }
        p.rows.push(crate::generate::Row {
            name: "e".into(),
            key: vec![],
            sense: "e",
            expression: expression.clone(),
            folded: expression,
            affine: None,
            rhs: 0.,
            level_shift: 0.,
            line: 1,
            pair: None,
        });
        let mut claim = |p: &Problem, claim| unchanged(p, &mut graph, &[0., 1.], claim);
        let mut check = |p: &Problem| claim(p, Claim::Minimum(&[1e-6]));
        assert_eq!(check(&p), Some(true));
        // All three expressions have the same residual and gradient here.
        p.rows[0].folded[3] = Number(0.);
        assert_ne!(check(&p), Some(true));
        p.rows[0].folded[3] = Number(1.);
        // An ulp in the denominator is harmless, except beside its pole.
        p.rows[0].expression[3] = Number(1f64.next_up());
        assert_eq!(check(&p), Some(true));
        assert_eq!(claim(&p, Claim::Infeasible), Some(true));
        for lower in [-1., f64::NEG_INFINITY] {
            p.cols[1].lo = lower;
            assert_ne!(claim(&p, Claim::Infeasible), Some(true));
        }
    }

    #[test]
    fn a_base_removed_by_rounding_keeps_its_original_bounds() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (mut p, _) = single_row(vec![Column(0)], 9.);
        p.rows[0].expression.extend([
            Absent(3),
            Number(1.),
            Number(1e-16),
            Binary(Op::Add),
            Number(1.),
            Binary(Op::Sub),
            Binary(Op::Pow),
            Binary(Op::Mul),
        ]);
        let agrees = |p: &Problem| affine_agreement(p, &p.rows[0], 0., 1e-6);
        assert_ne!(agrees(&p), Some(true));
        for bounds in [[0., 1.], [1., f64::INFINITY], [-1., 0.5]] {
            p.omitted.insert(3, bounds);
            assert_ne!(agrees(&p), Some(true));
        }
        p.omitted.insert(3, [0.1, 100.]);
        assert_eq!(agrees(&p), Some(true));
        p.cols[0].up = 1e12;
        assert_eq!(agrees(&p), Some(false));
    }

    #[test]
    fn a_power_folded_to_one_must_be_harmless_on_the_whole_positive_box() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (mut p, mut t) = single_row(
            vec![
                Column(0),
                Number(1.),
                Number(1e-16),
                Binary(Op::Add),
                Number(1.),
                Binary(Op::Sub),
                Binary(Op::Pow),
                Column(0),
                Binary(Op::Mul),
            ],
            9.,
        );
        let claim = || Claim::Minimum(&[1e-6]);
        assert_ne!(unchanged(&p, &mut t, &[1.], claim()), Some(true));
        p.cols[0].lo = 0.1;
        assert_eq!(unchanged(&p, &mut t, &[1.], claim()), Some(true));
        p.cols[0].up = 1e12;
        assert_eq!(unchanged(&p, &mut t, &[1.], claim()), Some(false));
    }

    #[test]
    fn a_rounded_power_is_bounded_on_the_claims_domain() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let exponent = vec![
            Column(0),
            Number(1.),
            Number(0.3),
            Binary(Op::Sub),
            Binary(Op::Pow),
        ];
        let (mut p, mut t) = single_row(exponent, f64::INFINITY);
        p.cols[0].lo = 0.01;
        assert_eq!(
            unchanged(&p, &mut t, &[1.25], Claim::Minimum(&[1e-6])),
            Some(true)
        );
        assert_ne!(
            unchanged(&p, &mut t, &[1.25], Claim::Infeasible),
            Some(true)
        );

        // The shifted cube agrees at zero, yet the error in the shift
        // grows quadratically with x.
        let cube = vec![
            Column(0),
            Number(1.),
            Number(1e-16),
            Binary(Op::Add),
            Binary(Op::Add),
            Number(3.),
            Binary(Op::Pow),
        ];
        let (p, mut t) = single_row(cube, 1e9);
        assert_eq!(
            unchanged(&p, &mut t, &[0.], Claim::Minimum(&[1e-6])),
            Some(true)
        );
        assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
    }

    #[test]
    fn nested_error_reaches_the_root_even_at_a_flat_start() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        for (scale, ok) in [(1., true), (1e22, false)] {
            // Both the starting and returned point are x=1. The value
            // and gradient vanish there regardless of the scale.
            let (p, mut t) = single_row(
                vec![
                    Number(1.),
                    Number(1e-16),
                    Binary(Op::Add),
                    Column(0),
                    Number(1.),
                    Binary(Op::Sub),
                    Binary(Op::Mul),
                    Function("abs"),
                    Number(3.),
                    Binary(Op::Pow),
                    Number(scale),
                    Binary(Op::Mul),
                ],
                2.,
            );
            assert_eq!(
                unchanged(&p, &mut t, &[1.], Claim::Minimum(&[1e-6])),
                Some(ok)
            );
        }
    }

    #[test]
    fn numeric_cancellation_does_not_hide_a_lost_factor_of_a_product() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (p, mut t) = single_row(
            vec![
                Number(1.),
                Number(1e-16),
                Binary(Op::Add),
                Column(0),
                Function("sqr"),
                Binary(Op::Mul),
                Column(0),
                Function("sqr"),
                Binary(Op::Sub),
                Number(0.),
                Column(0),
                Number(2.),
                Binary(Op::Sub),
                Extremum(false),
                Binary(Op::Mul),
            ],
            1e9,
        );
        for claim in [Claim::Minimum(&[1e-6]), Claim::Infeasible] {
            assert_eq!(unchanged(&p, &mut t, &[0.], claim), Some(false));
        }
    }

    #[test]
    fn a_shifted_square_and_an_unshifted_square_are_distinct_terms() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (p, mut t) = single_row(
            vec![
                Number(1.),
                Number(1e-16),
                Binary(Op::Add),
                Column(0),
                Function("sqr"),
                Binary(Op::Mul),
                Column(0),
                Number(1.),
                Binary(Op::Add),
                Function("sqr"),
                Number(2.),
                Column(0),
                Binary(Op::Mul),
                Binary(Op::Sub),
                Number(1.),
                Binary(Op::Sub),
                Binary(Op::Sub),
            ],
            1e9,
        );
        let local = || Claim::Minimum(&[1e-6]);
        assert_eq!(unchanged(&p, &mut t, &[0.], local()), Some(true));
        assert_eq!(unchanged(&p, &mut t, &[5e8], local()), Some(false));
        assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
    }

    #[test]
    fn only_the_rounding_of_a_constant_may_be_left_out() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        // sqr(x) + 1e10/3, and the same with a factor of 1/3 that has lost
        // 1e-16 of it.
        let row = |tail: &[Step]| {
            let mut ops = vec![Column(0), Function("sqr")];
            ops.extend(tail);
            single_row(ops, 10.)
        };
        let third = [Number(1e10), Number(3.), Binary(Op::Div), Binary(Op::Add)];
        let (p, mut t) = row(&third);
        let tols = [1e-7];
        let plain = unchanged(&p, &mut t, &[1.], Claim::Minimum(&tols));
        assert_eq!(plain, Some(false));
        let scaled = |p: &Problem, t: &mut Program| unchanged(p, t, &[1.], Claim::Scaled(&tols, 0));
        assert_eq!(scaled(&p, &mut t), Some(true));
        // Here the slope of x is lost, not a constant.
        let slope = [
            Number(1e10),
            Binary(Op::Add),
            Column(0),
            Number(1.),
            Number(1e-17),
            Binary(Op::Add),
            Number(1.),
            Binary(Op::Sub),
            Number(1e17),
            Binary(Op::Mul),
            Binary(Op::Mul),
            Binary(Op::Add),
        ];
        let (p, mut t) = row(&slope);
        assert_ne!(scaled(&p, &mut t), Some(true));
    }

    #[test]
    fn a_rounded_base_of_a_variable_power_is_bounded() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let rounded = vec![
            Column(0),
            Number(3.),
            Binary(Op::Div),
            Column(0),
            Binary(Op::Pow),
        ];
        let (p, mut t) = single_row(rounded, 1e9);
        let local = || Claim::Minimum(&[1e-6]);
        assert_eq!(unchanged(&p, &mut t, &[2.], local()), Some(true));
        // At 0 the base has no logarithm.
        assert_ne!(unchanged(&p, &mut t, &[0.], local()), Some(true));
    }

    #[test]
    fn equivalent_spellings_of_a_shifted_square_still_cancel() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let base = [Column(0), Number(1.), Binary(Op::Add)];
        for tail in [
            vec![Function("sqr")],
            vec![Number(2.), Binary(Op::Pow)],
            vec![Column(0), Number(1.), Binary(Op::Add), Binary(Op::Mul)],
        ] {
            let mut expression = vec![Number(1.), Number(1e-16), Binary(Op::Add)];
            expression.extend(base);
            expression.extend([Function("sqr"), Binary(Op::Mul)]);
            expression.extend(base);
            expression.extend(tail);
            expression.push(Binary(Op::Sub));
            let (p, mut t) = single_row(expression, 1e9);
            assert_eq!(
                unchanged(&p, &mut t, &[0.], Claim::Minimum(&[1e-6])),
                Some(false)
            );
        }
    }

    #[test]
    fn cancellation_of_separate_copies_of_an_atom_is_a_loss() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        for (op, accepted) in [(Op::Sub, false), (Op::Add, true)] {
            // The identical shifted cubes occupy distinct graph slots.
            // Losing the last coefficient of their difference can hide
            // 100 at x = 1e6. A sum has only ordinary local rounding.
            let mut expression = vec![Number(1.), Number(1e-16), Binary(Op::Add)];
            let cube = [
                Column(0),
                Number(1.),
                Binary(Op::Add),
                Number(3.),
                Binary(Op::Pow),
            ];
            expression.extend(cube);
            expression.push(Binary(Op::Mul));
            expression.extend(cube);
            expression.push(Binary(op));
            let (p, mut t) = single_row(expression, 1e6);
            assert_eq!(
                unchanged(&p, &mut t, &[0.], Claim::Minimum(&[1e-6])),
                Some(accepted)
            );
            assert_eq!(unchanged(&p, &mut t, &[0.], Claim::Infeasible), Some(false));
        }
    }

    #[test]
    fn proportional_rounding_preserves_the_log_domain_but_a_shift_can_move_its_pole() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        let (p, mut t) = single_row(
            vec![Column(0), Number(3.), Binary(Op::Div), Function("log")],
            2.,
        );
        assert_eq!(unchanged(&p, &mut t, &[1.], Claim::Infeasible), Some(true));
        let (p, mut t) = single_row(
            vec![
                Column(0),
                Number(1.),
                Number(1e-16),
                Binary(Op::Add),
                Number(1.),
                Binary(Op::Sub),
                Binary(Op::Sub),
                Function("log"),
            ],
            2.,
        );
        assert_ne!(unchanged(&p, &mut t, &[1.], Claim::Infeasible), Some(true));
    }

    #[test]
    fn a_table_of_coefficients_takes_no_more_work_than_its_text() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
        // A row of an input-output table, and one with a lost coefficient.
        for (lost, same) in [(false, Some(true)), (true, Some(false))] {
            let mut ops = vec![Column(0)];
            for i in 1..300 {
                ops.extend([Number(1. / f64::from(i)), Column(i as usize)]);
                ops.extend([Binary(Op::Mul), Binary(Op::Sub)]);
            }
            if lost {
                // (1e16 + 1 - 1e16)*x(1) with the 1 rounded away.
                ops.extend([Number(1e16), Number(1.), Binary(Op::Add)]);
                ops.extend([Number(1e16), Binary(Op::Sub), Column(1)]);
                ops.extend([Binary(Op::Mul), Binary(Op::Sub)]);
            }
            let (mut p, _) = single_row(vec![Column(0)], 1.);
            let (affine, folded) = crate::algebra::fold(&ops, 1).unwrap();
            let row = &mut p.rows[0];
            (row.expression, row.affine, row.folded) = (ops, affine, folded);
            let column = |i| Variable {
                name: format!("x{i}"),
                key: vec![],
                lo: 0.,
                up: 1.,
                initial: 0.,
                integer: false,
            };
            p.cols = (0..300).map(column).collect();
            let mut graph = crate::nonlinear::compile(300, &p.rows, 1).unwrap();
            let tolerances = [1e-6];
            let claim = Claim::Minimum(&tolerances);
            // Without what is allowed for products.
            let work = work_limit(&p.rows, 60.) - LIMIT;
            assert_eq!(compare(&p, &mut graph, &[0.5; 300], claim, work), same);
        }
    }

    #[test]
    fn the_work_grows_with_the_text_but_not_beyond_the_time() {
        // As many steps as in a complete table of 500 sectors.
        let (mut p, _) = single_row(vec![Step::Column(0)], 1.);
        p.rows[0].expression = vec![Step::Column(0); LIMIT / 2];
        p.rows[0].folded = Vec::new();
        let row = p.rows[0].clone();
        p.rows.extend([row.clone(), row]);
        assert_eq!(work_limit(&p.rows, 60.), LIMIT + LINEAR * 3 * (LIMIT / 2));
        assert_eq!(work_limit(&p.rows, 1.), LIMIT + SPEED as usize);
        for seconds in [0., -1., f64::NAN] {
            assert_eq!(work_limit(&p.rows, seconds), LIMIT);
        }
    }

    #[test]
    fn sums_with_many_unrelated_denominators_stay_bounded() {
        if !opengams_native::precise::available() {
            return;
        }
        use Step::*;
        let mut ops = vec![Number(0.)];
        for i in 1..1600 {
            ops.extend([
                Column(0),
                Number(1. + i as f64 / 1600.),
                Binary(Op::Div),
                Function("sqr"),
                Binary(Op::Add),
            ]);
        }
        let a =
            Poly::original(&ops, &Problem::default(), &mut 5000, &mut Atoms::default()).unwrap();
        let [lo, hi] = a.terms[&[0, 0]].ends().unwrap();
        assert!(lo > 798. && hi < 801. && hi - lo < 1e-10);
    }
    #[test]
    fn lost_curvature_cannot_hide_at_zero() {
        use Step::*;
        if !opengams_native::precise::available() {
            return;
        }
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
        let q = Poly::original(
            &ops,
            &Problem::default(),
            &mut budget,
            &mut Atoms::default(),
        )
        .unwrap();
        assert_eq!(q.terms[&[0, 0]].ends(), Some([1., 1.]));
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
        let limits = Limits {
            lost: 1e-9,
            rounded: 1e-6,
            local: true,
            constant: true,
        };
        assert_eq!(
            Atoms::default().agrees(&q, &Poly::default(), &p, &[0.], limits, &mut 10),
            Some(false)
        );
        assert_eq!(
            Atoms::default().agrees(&q, &q, &p, &[0.], limits, &mut 10),
            Some(true)
        );
        assert!(q.times(&q, &mut budget).is_none());
    }
}
