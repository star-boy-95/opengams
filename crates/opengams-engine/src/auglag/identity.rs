//! Auglag evaluates postfix rows directly. Test whether collection changed
//! only the order of affine operations between nonlinear functions. Each
//! pair of calls receives the same symbolic column only after proving the
//! operator and all arguments identical. This also handles nonsmooth calls
//! whose derivatives cannot be used to establish identity.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::{proof, tape::enclosure};
use std::collections::BTreeMap;

struct Argument {
    ops: Vec<Step>,
    scalar: bool,
}

impl Argument {
    fn one(step: Step) -> Self {
        Self {
            ops: vec![step],
            scalar: matches!(step, Step::Number(_)),
        }
    }

    /// Split k*x into x and the expression for k. Only a single column
    /// and literal scales qualify. In particular (x+1) is indivisible.
    fn extract_factor(&mut self) -> Option<Vec<Step>> {
        if self.scalar || self.ops.len() == 1 {
            return None;
        }
        let mut column = None;
        for &s in &self.ops {
            match s {
                Step::Column(_) if column.is_none() => column = Some(s),
                Step::Number(_) | Step::Neg | Step::Binary(Op::Mul | Op::Div) => (),
                _ => return None,
            }
        }
        let mut k = std::mem::replace(&mut self.ops, vec![column?]);
        for s in &mut k {
            if matches!(s, Step::Column(_)) {
                *s = Step::Number(1.);
            }
        }
        Some(k)
    }

    /// Repeated nonlinear terms share a symbolic column. The true
    /// coefficient of a + 1 - a can be one even though collection
    /// rounds it away. A zero value and gradient at x do not detect it.
    fn coefficients_intact(&self, cols: usize) -> Option<bool> {
        if self.ops.len() <= 1
            || !self
                .ops
                .iter()
                .any(|s| matches!(s, Step::Column(j) if *j>=cols))
        {
            return Some(true);
        }
        let mut have = crate::algebra::collect(&self.ops, 0).ok()??.terms;
        for (j, want) in proof::slopes(&self.ops)? {
            let got = have.remove(&j).unwrap_or(0.);
            let error = (want - got).abs();
            if !error.is_finite()
                || want == 0.
                || error > 1e-12 * want.abs() && (j >= cols || error > 1e-15)
            {
                return Some(false);
            }
        }
        Some(
            have.into_iter()
                .all(|(j, a)| a == 0. || j < cols && a.abs() <= 1e-15),
        )
    }

    fn same(&self, other: &Self, budget: &mut usize) -> Option<bool> {
        *budget = budget.checked_sub(self.ops.len() + other.ops.len())?;
        if self.ops == other.ops {
            return Some(true);
        }
        let mut diff = self.ops.clone();
        diff.extend_from_slice(&other.ops);
        diff.push(Step::Binary(Op::Sub));
        Some(proof::exactly_zero(&diff))
    }

    /// Equal affine arguments must have the same slopes and the same
    /// constant, rounded from their exact values. The operations alone
    /// would miss cancellations and reordered sums, e.g. (x - x) + y and y.
    fn mark(&self) -> Option<Mark> {
        let slopes = match self.ops.as_slice() {
            [Step::Column(j)] => vec![(*j, 1f64.to_bits())],
            _ if self.scalar => Vec::new(),
            ops => {
                let slopes = proof::slopes(ops)?.into_iter();
                slopes.map(|(j, v)| (j, v.to_bits())).collect()
            }
        };
        let constant = proof::constant(&self.ops).map(f64::to_bits);
        Some((slopes, constant))
    }
}

type Mark = (Vec<(usize, u64)>, Option<u64>);

struct Call {
    column: usize,
    op: Step,
    args: Vec<Argument>,
}

struct Symbols {
    cols: usize,
    calls: BTreeMap<Vec<Mark>, Vec<Call>>,
    next: usize,
    budget: usize,
    collect_products: bool,
}

impl Symbols {
    fn new(cols: usize, collect_products: bool) -> Self {
        Self {
            cols,
            calls: BTreeMap::new(),
            next: cols,
            budget: 400_000,
            collect_products,
        }
    }

    /// The reference collects a square and a product of two equal
    /// factors under one name. Keep the two scales separate until the
    /// surrounding sum can compare their exact and rounded totals.
    fn product(&mut self, op: Step, mut args: Vec<Argument>) -> Option<Argument> {
        let square = op == Step::Function("sqr") || op == Step::Binary(Op::Pow);
        if square {
            args.truncate(1);
            let a = args.first()?;
            self.budget = self.budget.checked_sub(a.ops.len())?;
            args.push(Argument {
                ops: a.ops.clone(),
                scalar: a.scalar,
            });
        }
        let [a, b] = args.as_mut_slice() else {
            return None;
        };
        let left = a.extract_factor();
        let right = b.extract_factor();
        let divide = op == Step::Binary(Op::Div);
        let operation = if divide { Op::Div } else { Op::Mul };
        let mut term = self.call(Step::Binary(operation), args)?;
        for (k, operation) in [(left, Op::Mul), (right, operation)] {
            if let Some(scale) = k {
                term.ops.extend(scale);
                term.ops.push(Step::Binary(operation));
            }
        }
        Some(term)
    }

    fn call(&mut self, op: Step, args: Vec<Argument>) -> Option<Argument> {
        // Avoid pairwise comparisons across the summands of an indexed
        // sum, such as the squares of a regression. A matching key only
        // selects candidates, never establishes equality.
        let mut key = args
            .iter()
            .map(Argument::mark)
            .collect::<Option<Vec<_>>>()?;
        let commutative = self.collect_products && op == Step::Binary(Op::Mul);
        if commutative {
            key.sort_unstable();
        }
        let calls = self.calls.entry(key).or_default();
        for call in &*calls {
            self.budget = self.budget.checked_sub(1)?;
            if call.op != op || call.args.len() != args.len() {
                continue;
            }
            let mut same = true;
            for (a, b) in call.args.iter().zip(&args) {
                if !a.same(b, &mut self.budget)? {
                    same = false;
                    break;
                }
            }
            if same
                || commutative
                    && call.args[0].same(&args[1], &mut self.budget)?
                    && call.args[1].same(&args[0], &mut self.budget)?
            {
                return Some(Argument::one(Step::Column(call.column)));
            }
        }
        let column = self.next;
        self.next = column.checked_add(1)?;
        calls.push(Call { column, op, args });
        Some(Argument::one(Step::Column(column)))
    }

    fn parse(
        &mut self,
        ops: &[Step],
        mut visit: impl FnMut(&Argument) -> Option<()>,
    ) -> Option<Argument> {
        let mut stack: Vec<Argument> = Vec::new();
        for &op in ops {
            if matches!(op, Step::Absent(_))
                || matches!(op,Step::Number(x) if !x.is_finite())
                || matches!(op,Step::Column(j) if j>=self.cols)
            {
                return None;
            }
            let n = op.arity();
            if n == 0 {
                stack.push(Argument::one(op));
                continue;
            }
            let mut args = stack.split_off(stack.len().checked_sub(n)?);
            let affine = match op {
                Step::Neg | Step::Binary(Op::Add | Op::Sub) => true,
                Step::Binary(Op::Mul) => args[0].scalar || args[1].scalar,
                Step::Binary(Op::Div) => args[1].scalar,
                Step::Binary(Op::Pow | Op::SignPow) => {
                    matches!(args[1].ops.as_slice(), [Step::Number(1.)])
                }
                _ => false,
            };
            if affine {
                let mut value = args.remove(0);
                if let Some(b) = args.pop() {
                    value.scalar &= b.scalar;
                    value.ops.extend(b.ops);
                }
                value.ops.push(op);
                stack.push(value);
                continue;
            }
            if args.iter().all(|a| a.scalar) {
                let mut constant = Vec::new();
                for a in &args {
                    constant.extend_from_slice(&a.ops);
                }
                constant.push(op);
                self.budget = self.budget.checked_sub(constant.len())?;
                if let Some([a, b]) = enclosure::original(&constant, &[])
                    && a == b
                {
                    stack.push(Argument::one(Step::Number(a)));
                    continue;
                }
            }
            for a in &args {
                visit(a)?;
            }
            let product = matches!(op, Step::Function("sqr") | Step::Binary(Op::Mul | Op::Div))
                || op == Step::Binary(Op::Pow)
                    && matches!(args[1].ops.as_slice(), [Step::Number(2.)]);
            stack.push(if self.collect_products && product {
                self.product(op, args)?
            } else {
                self.call(op, args)?
            });
        }
        if stack.len() != 1 {
            return None;
        }
        let result = stack.pop()?;
        visit(&result)?;
        Some(result)
    }
}

pub(super) fn retained(cols: usize, ops: &[Step]) -> Option<bool> {
    if ops.len() > 65_536 {
        return None;
    }
    let mut symbols = Symbols::new(cols, true);
    let mut kept = true;
    symbols.parse(ops, |a| {
        if kept {
            kept = a.coefficients_intact(cols)?;
        }
        Some(())
    })?;
    Some(kept)
}

pub(super) fn identical(cols: usize, original: &[Step], folded: &[Step]) -> bool {
    if original.len() + folded.len() > 8192 {
        return false;
    }
    let mut symbols = Symbols::new(cols, false);
    let (Some(a), Some(b)) = (
        symbols.parse(original, |_| Some(())),
        symbols.parse(folded, |_| Some(())),
    ) else {
        return false;
    };
    a.same(&b, &mut symbols.budget) == Some(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn many_squares_of_the_same_columns_are_told_apart() {
        // sum(i, sqr(y(i) - (a*exp(-b*t(i)) + c)))
        let square = |i: usize| {
            let (t, y) = (0.05 * (i + 4) as f64, 8. / (i + 1) as f64);
            let (mul, sub) = (Binary(Op::Mul), Binary(Op::Sub));
            let mut ops = vec![Number(y), Column(0), Column(1), Neg, Number(t), mul];
            ops.extend([Function("exp"), mul, Column(2), Binary(Op::Add), sub]);
            ops.push(Function("sqr"));
            ops
        };
        let mut sum = square(0);
        for i in 1..1000 {
            sum.extend(square(i));
            sum.push(Binary(Op::Add));
        }
        assert_eq!(retained(3, &sum), Some(true));
        // The same square twice, in another order: 1e17*q + q - 1e17*q
        // keeps the coefficient 1, which collection rounds away.
        let mut other = square(500);
        other.pop();
        other.extend([Column(2), Binary(Op::Add), Column(2), Binary(Op::Sub)]);
        other.push(Function("sqr"));
        let scale = |mut ops: Vec<Step>| {
            ops.extend([Number(1e17), Binary(Op::Mul)]);
            ops
        };
        for (term, op) in [
            (scale(other.clone()), Op::Add),
            (scale(square(500)), Op::Sub),
        ] {
            sum.extend(term);
            sum.push(Binary(op));
        }
        assert_eq!(retained(3, &sum), Some(false));
    }

    #[test]
    fn kink_arguments_must_agree_exactly() {
        let source = [
            Number(0.),
            Column(0),
            Column(1),
            Binary(Op::Sub),
            Extremum(false),
        ];
        let mut folded = [
            Number(0.),
            Column(0),
            Number(-1.),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Add),
            Extremum(false),
        ];
        assert!(identical(2, &source, &folded));
        folded[2] = Number(-1. + f64::EPSILON);
        assert!(!identical(2, &source, &folded));
        folded[2] = Number(-1.);
        folded[6] = Extremum(true);
        assert!(!identical(2, &source, &folded));
    }

    #[test]
    fn keep_the_original_constant_inside_each_call() {
        let source = [
            Column(0),
            Number(2.),
            Number(3.),
            Number(0.1),
            SmoothMin(true),
            Binary(Op::Sub),
            Function("sqr"),
        ];
        let mut folded = [Column(0), Number(2.), Binary(Op::Sub), Function("sqr")];
        assert!(identical(1, &source, &folded));
        folded[1] = Number(3.);
        assert!(!identical(1, &source, &folded));
    }

    #[test]
    fn index_by_surviving_columns_before_comparing_arguments() {
        let mut ops = Vec::new();
        for j in 0..310 {
            ops.extend([Column(j), Number(1.), Binary(Op::Sub), Function("sqr")]);
            if j != 0 {
                ops.push(Binary(Op::Add));
            }
        }
        assert_eq!(retained(310, &ops), Some(true));
        let source = [
            Column(0),
            Column(0),
            Binary(Op::Sub),
            Column(2),
            Binary(Op::Add),
            Function("sin"),
        ];
        assert!(identical(3, &source, &[Column(2), Function("sin")]));
        assert!(!identical(3, &source, &[Column(1), Function("sin")]));
        let product = [
            Number(1e16),
            Column(0),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Mul),
            Column(1),
            Column(0),
            Binary(Op::Mul),
            Binary(Op::Add),
            Number(1e16),
            Column(0),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Mul),
            Binary(Op::Sub),
        ];
        assert_eq!(retained(2, &product), Some(false));
    }
}
