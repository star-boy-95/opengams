//! Check the coefficients away from the candidate as well. A lost
//! quadratic term can leave both the value and the gradient at zero
//! unchanged while turning a maximum into a minimum. A non-polynomial
//! operation can be treated as an independent variable only when both
//! forms apply exactly the same function to exactly the same operands.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Problem;
use crate::tape::enclosure::{Range, apply};
use crate::tape::{Program, compile::Action, kernel::Kernel};
use opengams_native::precise::Binary as B;

use std::collections::BTreeMap;

// Each key is a sorted pair of columns. ONE is the factor 1.
const ONE: usize = usize::MAX;
const CONSTANT: [usize; 2] = [ONE, ONE];
const LIMIT: usize = 2_000_000;

struct Atom {
    result: usize,
    kernel: Kernel,
    left: usize,
    right: Option<usize>,
}

/// Original expressions and compiled actions visit children before their
/// parents. Require the same order. No derivative estimate can safely
/// carry a rounding allowance through a possible pole or singular power.
#[derive(Clone, Default)]
struct Atoms<'a> {
    inputs: &'a [Poly],
    pending: &'a [Atom],
}
impl Atoms<'_> {
    fn take(&mut self, k: Kernel, a: &Poly, b: Option<&Poly>) -> Option<Poly> {
        let (op, rest) = self.pending.split_first()?;
        if op.kernel != k || !a.identical(self.inputs.get(op.left)?) {
            return None;
        }
        match (b, op.right) {
            (None, None) => {}
            (Some(b), Some(j)) if b.identical(self.inputs.get(j)?) => {}
            _ => return None,
        }
        self.pending = rest;
        Poly::column(op.result)
    }
}
// A long sum of independently normalized squares may have a common
// denominator hundreds of thousands of bits long. Round each operation
// outwards instead of imposing a limit on that denominator. Any uncertainty
// in the result counts against the comparison tolerance.
#[derive(Default)]
struct Poly(BTreeMap<[usize; 2], Range>);
impl Poly {
    fn identical(&self, other: &Self) -> bool {
        self.0.len() == other.0.len()
            && self
                .0
                .iter()
                .zip(&other.0)
                .all(|((j, x), (k, y))| j == k && x.same_point(y))
    }
    fn is_constant(&self) -> bool {
        self.0.keys().all(|&key| key == CONSTANT)
    }
    fn linear(&self) -> bool {
        self.0.keys().all(|key| key[1] == ONE)
    }
    fn fits(&self, b: &Self) -> bool {
        self.is_constant() || b.is_constant() || self.linear() && b.linear()
    }
    fn number(x: f64) -> Option<Self> {
        if x == 0. {
            return Some(Self::default());
        }
        Self::scalar(Range::number(x)?)
    }
    fn scalar(x: Range) -> Option<Self> {
        let mut a = Self::default();
        a.add(CONSTANT, x)?;
        Some(a)
    }
    fn column(j: usize) -> Option<Self> {
        Some(Self(BTreeMap::from([([j, ONE], Range::number(1.)?)])))
    }
    fn constant(mut self) -> Option<Range> {
        if self.0.is_empty() {
            Range::number(0.)
        } else if self.0.len() == 1 {
            self.0.remove(&CONSTANT)
        } else {
            None
        }
    }
    fn add(&mut self, key: [usize; 2], value: Range) -> Option<()> {
        use std::collections::btree_map::Entry;
        if value.ends() == Some([0., 0.]) {
            return Some(());
        }
        match self.0.entry(key) {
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
        *budget = budget.checked_sub(other.0.len())?;
        for (&key, v) in &other.0 {
            self.add(key, v.scale(c)?)?;
        }
        Some(())
    }
    fn neg(mut self) -> Option<Self> {
        for v in self.0.values_mut() {
            *v = v.neg()?;
        }
        Some(self)
    }
    fn divide(mut self, c: &Range) -> Option<Self> {
        if self.0.is_empty() {
            Range::number(0.)?.binary(B::Div, c)?;
        }
        for v in self.0.values_mut() {
            *v = v.binary(B::Div, c)?;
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
                out.add(key, x.binary(B::Mul, y)?)?;
            }
        }
        Some(out)
    }
    fn original(ops: &[Step], budget: &mut usize, atoms: &mut Atoms<'_>) -> Option<Self> {
        let mut stack: Vec<Self> = Vec::new();
        for &op in ops {
            let value = match op {
                Step::Number(x) => Self::number(x)?,
                Step::Column(j) => Self::column(j)?,
                Step::Absent(j) => Self::column((ONE - 1).checked_sub(j)?)?,
                Step::Neg => stack.pop()?.neg()?,
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    let mut a = stack.pop()?;
                    match op {
                        Op::Add | Op::Sub => {
                            for (k, v) in b.0 {
                                a.add(k, if op == Op::Add { v } else { v.neg()? })?;
                            }
                            a
                        }
                        Op::Mul if a.fits(&b) => a.times(&b, budget)?,
                        Op::Mul => atoms.take(Kernel::Mul, &a, Some(&b))?,
                        Op::Div if b.is_constant() => a.divide(&b.constant()?)?,
                        Op::Div => atoms.take(Kernel::Div, &a, Some(&b))?,
                        Op::Binomial if a.is_constant() && b.is_constant() => {
                            Self::scalar(a.constant()?.binomial(&b.constant()?)?)?
                        }
                        Op::Binomial => atoms.take(Kernel::Binomial, &a, Some(&b))?,
                        Op::Atan2 if a.is_constant() && b.is_constant() => {
                            Self::scalar(a.constant()?.binary(B::Atan2, &b.constant()?)?)?
                        }
                        Op::Atan2 => atoms.take(Kernel::Atan2, &a, Some(&b))?,
                        Op::Smooth(f) => {
                            let width = b.constant()?;
                            if a.is_constant() {
                                Self::scalar(a.constant()?.smooth(f, &width)?)?
                            } else {
                                let [lo, hi] = width.ends()?;
                                if lo != hi || lo <= 0. {
                                    return None;
                                }
                                atoms.take(Kernel::Smooth(f, lo), &a, None)?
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
                                atoms.take(Kernel::SignPow(lo), &a, None)?
                            }
                        }
                        Op::Pow if !b.is_constant() => atoms.take(Kernel::Pow, &a, Some(&b))?,
                        Op::Pow => {
                            let c = b.constant()?;
                            match c.ends()? {
                                [0., 0.] => Self::number(1.)?,
                                [1., 1.] => a,
                                [2., 2.] if a.linear() => a.times(&a, budget)?,
                                [l, h] if l == h && !a.is_constant() => {
                                    atoms.take(Kernel::FixedPow(l), &a, None)?
                                }
                                _ => Self::scalar(a.constant()?.binary(B::Pow, &c)?)?,
                            }
                        }
                        _ => return None,
                    }
                }
                Step::Function("sqr") => {
                    let a = stack.pop()?;
                    if a.linear() {
                        a.times(&a, budget)?
                    } else {
                        atoms.take(Kernel::Square, &a, None)?
                    }
                }
                Step::Extremum(minimum) => {
                    let b = stack.pop()?.constant()?;
                    Self::scalar(
                        stack
                            .pop()?
                            .constant()?
                            .binary(if minimum { B::Min } else { B::Max }, &b)?,
                    )?
                }
                Step::Function(name) => {
                    let a = stack.pop()?;
                    let k = Kernel::unary(name)?;
                    if a.is_constant() {
                        Self::scalar(apply(k, &a.constant()?, None)?)?
                    } else {
                        atoms.take(k, &a, None)?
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
                        atoms.take(Kernel::SmoothMin(sine, mu), &a, Some(&b))?
                    }
                }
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
            self.add(key, c.neg()?)?;
        }
        let (mut lost, mut local) = (0., 0.);
        for (key, delta) in self.0 {
            let [l, h] = delta.ends()?;
            let error = l.abs().max(h.abs());
            if l <= 0.
                && h >= 0.
                && error <= 1e-60
                && key.iter().all(|&k| k == ONE || k < p.cols.len())
            {
                continue;
            }
            let coefficient = if let Some(c) = rounded.0.get(&key) {
                let [a, b] = c.ends()?;
                if a <= 0. && b >= 0. {
                    0.
                } else {
                    a.abs().min(b.abs())
                }
            } else {
                0.
            };
            let mut extent = 1.;
            let mut nearby = 1.;
            for j in key {
                if j == ONE {
                    continue;
                }
                let v = p.cols.get(j)?;
                let a = x.get(j)?.abs();
                let bound = v.lo.abs().max(v.up.abs());
                extent = (extent * bound).next_up();
                nearby = (nearby * bound.min((a + if a == 0. { 1e-3 } else { 0.5 * a }).next_up()))
                    .next_up();
            }
            if error > 1e-12 * coefficient {
                lost = (lost + (error * extent).next_up()).next_up();
            }
            local = (local + (error * nearby).next_up()).next_up();
        }
        Some(lost <= 1e-3 * tolerance && local <= tolerance)
    }
}

/// Independent coefficient check for linear rows containing constants
/// such as sqrt(2). Expand the unfurled source with directed intervals.
/// A coefficient is harmless only if its discrepancy is ordinary rounding
/// or bounded uniformly over the entire domain, even for an unused column.
pub(crate) fn affine_agreement(
    p: &Problem,
    row: &crate::generate::Row,
    constant: f64,
    tolerance: f64,
) -> Option<bool> {
    let mut budget = LIMIT;
    let mut original = Poly::original(&row.expression, &mut budget, &mut Atoms::default())?;
    if !original.linear() {
        return None;
    }
    let affine = row.affine.as_ref()?;
    let mut bias = original.0.remove(&CONSTANT).unwrap_or(Range::number(0.)?);
    for &j in affine.terms.keys() {
        if p.cols.get(j)?.lo != p.cols[j].up {
            original.0.entry([j, ONE]).or_insert(Range::number(0.)?);
        }
    }
    for ([j, _], c) in original.0 {
        let Some(col) = p.cols.get(j) else {
            return Some(false);
        };
        if col.lo == col.up {
            bias = bias.binary(B::Add, &c.scale(col.lo)?)?;
            continue;
        }
        let have = affine.terms.get(&j).copied().unwrap_or(0.);
        let [lo, hi] = c.binary(B::Sub, &Range::number(have)?)?.ends()?;
        let error = lo.abs().max(hi.abs());
        if error <= 1e-12 * have.abs() || lo <= 0. && hi >= 0. && error <= 1e-60 {
            continue;
        }
        if error * col.lo.abs().max(col.up.abs()) > tolerance {
            return Some(false);
        }
    }
    let [l, h] = bias.binary(B::Sub, &Range::number(constant)?)?.ends()?;
    Some(l.abs().max(h.abs()) <= tolerance)
}

/// Expand the folded actions independently, with checked work limits on
/// outer products. An inconclusive comparison leaves the verdict open.
pub fn unchanged(p: &Problem, t: &Program, x: &[f64], tolerances: &[f64]) -> Option<bool> {
    if tolerances.len() != t.rows() {
        return None;
    }
    let mut budget = LIMIT;
    let mut polys: Vec<Poly> = Vec::with_capacity(t.actions.len());
    let mut pending = Vec::new();
    for (i, &action) in t.actions.iter().enumerate() {
        let value = match action {
            Action::Input => Poly::column(i)?,
            Action::Constant(c) => Poly::number(c)?,
            Action::Sum {
                constant,
                start,
                end,
            } => {
                let mut out = Poly::number(constant)?;
                for &(j, c) in &t.terms[start..end] {
                    out.accumulate(&polys[j], c, &mut budget)?;
                }
                out
            }
            Action::Apply(Kernel::Mul, a, Some(b)) if polys[a].fits(&polys[b]) => {
                polys[a].times(&polys[b], &mut budget)?
            }
            Action::Apply(Kernel::Square | Kernel::FixedPow(2.), a, None) if polys[a].linear() => {
                polys[a].times(&polys[a], &mut budget)?
            }
            Action::Apply(kernel, left, right) => {
                pending.push(Atom {
                    result: i,
                    kernel,
                    left,
                    right,
                });
                Poly::column(i)?
            }
        };
        polys.push(value);
    }
    let mut atoms = Atoms {
        inputs: &polys,
        pending: &pending,
    };
    for ((r, &root), &tol) in p
        .rows
        .iter()
        .filter(|r| r.sense != "n")
        .zip(&t.roots)
        .zip(tolerances)
    {
        let mut folded = atoms.clone();
        let original = Poly::original(&r.expression, &mut budget, &mut atoms)?;
        if !original.agrees(&polys[root], p, x, tol)? {
            return Some(false);
        }
        if !r.folded.is_empty() && r.expression != r.folded {
            let collected = Poly::original(&r.folded, &mut budget, &mut folded)?;
            if folded.pending.len() != atoms.pending.len()
                || !collected.agrees(&polys[root], p, x, tol)?
            {
                return Some(false);
            }
        }
    }
    Some(atoms.pending.is_empty())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column as Variable;
    #[test]
    fn nonlinear_operands_require_exact_agreement_even_at_a_flat_point() {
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
        let graph = builder.finish().unwrap();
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
        let check = |p: &Problem| unchanged(p, &graph, &[0., 1.], &[1e-6]);
        assert_eq!(check(&p), Some(true));
        // All three expressions have the same residual and gradient here.
        // Even a single ulp in the denominator cannot be propagated safely.
        p.rows[0].expression[3] = Number(1f64.next_up());
        assert_ne!(check(&p), Some(true));
        p.rows[0].expression[3] = Number(1.);
        p.rows[0].folded[3] = Number(0.);
        assert_ne!(check(&p), Some(true));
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
        let a = Poly::original(&ops, &mut 5000, &mut Atoms::default()).unwrap();
        let [lo, hi] = a.0[&[0, 0]].ends().unwrap();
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
        let q = Poly::original(&ops, &mut budget, &mut Atoms::default()).unwrap();
        assert_eq!(q.0[&[0, 0]].ends(), Some([1., 1.]));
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
            Poly::original(&ops, &mut 10, &mut Atoms::default())
                .unwrap()
                .agrees(&Poly::default(), &p, &[0.], 1e-6),
            Some(false)
        );
        assert_eq!(
            Poly::original(&ops, &mut 10, &mut Atoms::default())
                .unwrap()
                .agrees(&q, &p, &[0.], 1e-6),
            Some(true)
        );
        assert!(q.times(&q, &mut budget).is_none());
    }
}
