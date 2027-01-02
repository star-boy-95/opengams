//! A generated row has two representations. The solver gets collected
//! coefficients, while verification keeps the operations in source order.
pub mod activity;
use crate::arithmetic::{self, Op};
use crate::error::{Diagnostic, Result};
use std::collections::BTreeMap;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Step {
    Number(f64),
    Column(usize),
    Absent(usize),
    Neg,
    Extremum(bool),
    SmoothMin(bool),
    Binary(Op),
    Function(&'static str),
}

impl Step {
    /// At a jump, certification must cover both the rounded data value
    /// used during generation and the operation on the written expression.
    pub(crate) fn discontinuous(self) -> bool {
        matches!(
            self,
            Self::Function("sign" | "trunc" | "frac" | "floor" | "ceil" | "round")
        ) || matches!(self,Self::Binary(Op::Data(f)) if f.discontinuous())
    }

    pub(crate) fn arity(self) -> usize {
        match self {
            Self::Number(_) | Self::Column(_) | Self::Absent(_) => 0,
            Self::Neg | Self::Function(_) => 1,
            Self::Binary(_) | Self::Extremum(_) => 2,
            Self::SmoothMin(_) => 3,
        }
    }
}

/// Last complete expression on a postfix stack, including its root.
pub(crate) fn suffix(ops: &[Step]) -> Option<&[Step]> {
    let mut need = 1_usize;
    for (i, step) in ops.iter().enumerate().rev() {
        need = need - 1 + step.arity();
        if need == 0 {
            return Some(&ops[i..]);
        }
    }
    None
}

#[derive(Clone, Default, Debug)]
pub struct Affine {
    pub constant: f64,
    pub terms: BTreeMap<usize, f64>,
    // Column numbers follow first appearance anywhere in the problem.
    // Residuals are evaluated in first appearance order within each row.
    order: Vec<usize>,
}
impl Affine {
    fn number(x: f64) -> Self {
        Self {
            constant: x,
            terms: BTreeMap::new(),
            order: Vec::new(),
        }
    }
    pub(crate) fn column(j: usize) -> Self {
        Self {
            constant: 0.0,
            terms: BTreeMap::from([(j, 1.0)]),
            order: vec![j],
        }
    }
    pub(crate) fn scaled(mut self, x: f64) -> Self {
        if x == 0.0 {
            return Self::default();
        }
        self.constant = self.constant * x + 0.0;
        self.terms.retain(|_, a| {
            *a *= x;
            *a != 0.0
        });
        if self.order.len() != self.terms.len() {
            self.order.retain(|j| self.terms.contains_key(j));
        }
        self
    }
    pub fn ordered(&self) -> impl Iterator<Item = (usize, f64)> + '_ {
        self.order.iter().map(|&j| (j, self.terms[&j]))
    }
    pub fn remap(&mut self, place: &[Option<usize>]) {
        self.order.retain_mut(|j| {
            if let Some(new) = place[*j] {
                *j = new;
                true
            } else {
                false
            }
        });
        self.terms = std::mem::take(&mut self.terms)
            .into_iter()
            .filter_map(|(j, x)| place[j].map(|p| (p, x)))
            .collect();
    }
    pub fn value(&self, x: &[f64]) -> Option<f64> {
        self.ordered()
            .try_fold(self.constant, |v, (j, c)| Some(v + c * x.get(j)?))
    }
    fn add_term(&mut self, k: usize, delta: f64) {
        use std::collections::btree_map::Entry;
        match self.terms.entry(k) {
            Entry::Vacant(slot) => {
                if delta != 0. {
                    slot.insert(delta);
                    self.order.push(k);
                }
            }
            Entry::Occupied(mut slot) => {
                let at = slot.get_mut();
                *at += delta;
                if *at == 0. {
                    slot.remove();
                    self.order.retain(|&j| j != k);
                }
            }
        }
    }
    pub(crate) fn add(mut self, other: Self, subtract: bool) -> Self {
        let sign = if subtract { -1.0 } else { 1.0 };
        self.constant += sign * other.constant;
        for (k, v) in other.ordered() {
            self.add_term(k, sign * v);
        }
        self
    }
    pub(crate) fn append(&self, out: &mut Vec<Step>) {
        let mut have = self.constant != 0. || self.terms.is_empty();
        if have {
            out.push(Step::Number(self.constant));
        }
        for (j, c) in self.ordered() {
            if c != 1. {
                out.push(Step::Number(c));
            }
            out.push(Step::Column(j));
            if c != 1. {
                out.push(Step::Binary(Op::Mul));
            }
            if have {
                out.push(Step::Binary(Op::Add));
            }
            have = true;
        }
    }
}

/// Switch representations at the first non-affine operation. This keeps
/// the collected affine children in their original order when making the
/// nonlinear tree. Postfix storage handles sums of arbitrary length.
/// Scalar constants and single-column terms stay inline without heap maps.
pub(super) enum Form {
    Const(f64),
    Term(usize, f64),
    Linear(Affine),
    Other(Vec<Step>),
}
use Form::{Const, Linear, Other, Term};
/// Remove only a direct constant child of the outer addition or
/// subtraction. A literal at the start of the postfix stream may also
/// belong to a deeper subtree, so check the right operand's extent.
fn cancel_offset(ops: &mut Vec<Step>, c: f64) -> bool {
    use Step::*;
    let Some(&Binary(op @ (Op::Add | Op::Sub))) = ops.last() else {
        return false;
    };
    if matches!(ops.as_slice(),[..,Number(n),_] if *n==if op==Op::Add {-c}else{c}) {
        ops.truncate(ops.len() - 2);
        return true;
    }
    if op != Op::Add || !matches!(ops.first(),Some(Number(n)) if *n == -c) {
        return false;
    }
    if suffix(&ops[..ops.len() - 1]).is_some_and(|rhs| rhs.len() == ops.len() - 2) {
        ops.pop();
        ops.remove(0);
        return true;
    }
    false
}

impl Form {
    fn number(x: f64) -> Self {
        Const(x + 0.)
    }
    fn constant(&self) -> Option<f64> {
        match self {
            Const(x) => Some(*x),
            Linear(a) if a.terms.is_empty() => Some(a.constant),
            _ => None,
        }
    }
    fn into_affine(self) -> Affine {
        match self {
            Const(x) => Affine::number(x),
            Term(j, c) => Affine {
                constant: 0.0,
                terms: BTreeMap::from([(j, c)]),
                order: vec![j],
            },
            Linear(a) => a,
            Other(_) => unreachable!(),
        }
    }
    fn scaled_affine(self, x: f64) -> Self {
        if x == 0.0 {
            return Const(0.0);
        }
        match self {
            Const(a) => Const(a * x + 0.0),
            Term(j, c) => {
                let c = c * x;
                if c == 0.0 { Const(0.0) } else { Term(j, c) }
            }
            Linear(a) => Linear(a.scaled(x)),
            Other(_) => unreachable!(),
        }
    }
    fn append(self, ops: &mut Vec<Step>) {
        match self {
            Const(x) => ops.push(Step::Number(x)),
            Term(j, c) => {
                if c != 1. {
                    ops.push(Step::Number(c));
                }
                ops.push(Step::Column(j));
                if c != 1. {
                    ops.push(Step::Binary(Op::Mul));
                }
            }
            Linear(a) => a.append(ops),
            Other(v) => ops.extend(v),
        }
    }
    fn ops(self) -> Vec<Step> {
        match self {
            Other(ops) => ops,
            other => {
                let mut v = Vec::new();
                other.append(&mut v);
                v
            }
        }
    }
    /// The left-to-right sum starts with a scalar and removes its
    /// opposite from a parenthesized first nonlinear term. In particular
    /// 1 + (u - 1) preserves a tiny u. Never regroup (u + 1) - 1.
    fn ordered_sum(self, op: Op, mut term: Self, line: usize) -> Result<Self> {
        if matches!(&self, Other(_)) && term.constant() == Some(0.) {
            return Ok(self);
        }
        if let Some(c) = self.constant()
            && let Other(v) = &mut term
        {
            if c == 0. {
                if op == Op::Sub {
                    v.push(Step::Neg);
                }
                return Ok(term);
            }
            if op == Op::Add && cancel_offset(v, c) {
                return Ok(term);
            }
        }
        self.combine(op, term, line)
    }
    fn combine(self, op: Op, other: Self, line: usize) -> Result<Self> {
        let step = Step::Binary(op);
        if let Op::Smooth(f) = op {
            let Some(s) = other.constant() else {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "{}() smoothing parameter must be constant inside an equation",
                        f.name()
                    ),
                ));
            };
            f.check(s, line)?;
        }
        if op == Op::SignPow && !other.constant().is_some_and(|p| p > 0.) {
            return Err(Diagnostic::eval(
                line,
                "signpower() needs a constant exponent above 0 inside an equation",
            ));
        }
        // Finite factors can overflow before they meet a variable.
        if op == Op::Mul
            && self.constant().is_some() != other.constant().is_some()
            && let Some(x) = self.constant().or(other.constant())
            && !x.is_finite()
        {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Non-finite numeric value ({}) in expression",
                    arithmetic::repr(x)
                ),
            ));
        }
        if !matches!(self, Other(_)) && !matches!(other, Other(_)) {
            match op {
                Op::Add | Op::Sub => {
                    let sign = if op == Op::Sub { -1.0 } else { 1.0 };
                    return Ok(match (self, other) {
                        (Const(a), Const(b)) => Const(a + sign * b),
                        (Term(j, c), Term(k, d)) if j == k => {
                            let s = c + sign * d;
                            if s == 0.0 { Const(0.0) } else { Term(j, s) }
                        }
                        (Linear(mut a), Const(b)) => {
                            a.constant += sign * b;
                            Linear(a)
                        }
                        (Linear(mut a), Term(j, c)) => {
                            a.add_term(j, sign * c);
                            Linear(a)
                        }
                        (a, b) => Linear(a.into_affine().add(b.into_affine(), op == Op::Sub)),
                    });
                }
                Op::Mul => {
                    if let Some(c) = self.constant() {
                        return Ok(other.scaled_affine(c));
                    }
                    if let Some(c) = other.constant() {
                        return Ok(self.scaled_affine(c));
                    }
                }
                Op::Div => {
                    if let Some(c) = other.constant() {
                        if c.abs() <= 1e-300 {
                            return Err(Diagnostic::eval(
                                line,
                                "Division by zero in equation expression",
                            ));
                        }
                        return Ok(self.scaled_affine(1.0 / c));
                    }
                }
                _ => {
                    if let (Some(a), Some(b)) = (self.constant(), other.constant()) {
                        // As for a variable: a value fixed at a negative number has whole powers.
                        return Ok(Self::number(
                            if op == Op::Pow && a < 0. && b.fract() == 0. {
                                arithmetic::call("power", &[a, b], line)?
                            } else {
                                arithmetic::binary(op, a, b, line)?
                            },
                        ));
                    }
                    if op == Op::Pow
                        && let Some(b) = other.constant()
                        && matches!(b, 0.0 | 1.0)
                    {
                        return Ok(if b == 0. { Self::number(1.) } else { self });
                    }
                }
            }
        }
        if op == Op::Div && other.constant().is_some_and(|v| v.abs() <= 1e-300) {
            return Err(Diagnostic::eval(
                line,
                "Division by zero in equation expression",
            ));
        }
        let mut ops = self.ops();
        other.append(&mut ops);
        ops.push(step);
        Ok(Other(ops))
    }
}

/// The '+' between iterations of sum() collects even affine terms
/// that occur after nonlinear ones. Ordinary written additions keep
/// their order. A nested sum finishes before entering its parent's total.
pub(super) enum Item {
    Term(Form),
    Sum(Affine, Vec<Step>),
}
impl Item {
    fn accumulate(self, term: Form) -> Self {
        let (mut linear, mut nonlinear) = match self {
            Self::Term(Other(v)) => (Affine::default(), v),
            Self::Term(f) => (f.into_affine(), Vec::new()),
            Self::Sum(a, v) => (a, v),
        };
        match term {
            Const(c) => linear.constant += c,
            Term(j, c) => {
                *linear.terms.entry(j).or_insert_with(|| {
                    linear.order.push(j);
                    0.
                }) += c;
            }
            Linear(b) => {
                linear.constant += b.constant;
                for (j, c) in b.ordered() {
                    *linear.terms.entry(j).or_insert_with(|| {
                        linear.order.push(j);
                        0.
                    }) += c;
                }
            }
            Other(v) if nonlinear.is_empty() => nonlinear = v,
            Other(v) => {
                nonlinear.extend(v);
                nonlinear.push(Step::Binary(Op::Add));
            }
        }
        Self::Sum(linear, nonlinear)
    }

    fn finish(self) -> Form {
        let (mut a, mut v) = match self {
            Self::Term(f) => return f,
            Self::Sum(a, v) => (a, v),
        };
        a.terms.retain(|_, c| *c != 0.);
        a.order.retain(|j| a.terms.contains_key(j));
        if v.is_empty() {
            return Linear(a);
        }
        if a.terms.is_empty() {
            if a.constant != 0. {
                v.extend([Step::Number(a.constant), Step::Binary(Op::Add)]);
            }
            return Other(v);
        }
        let mut out = Linear(a).ops();
        out.extend(v);
        out.push(Step::Binary(Op::Add));
        Other(out)
    }
}

#[cfg(any(feature = "native", test))]
pub fn collect(ops: &[Step], line: usize) -> Result<Option<Affine>> {
    fold(ops, line).map(|(affine, _)| affine)
}

#[cfg(any(feature = "native", test))]
pub fn fold(ops: &[Step], line: usize) -> Result<(Option<Affine>, Vec<Step>)> {
    fold_marked(ops, line, &[], 0)
}

/// Instructions whose solver interpretation depends on the source
/// expression. The independent verifier keeps the unmodified operations.
#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Reduction {
    /// An addition between iterations. A true flag starts a new total.
    Sum(bool),
    /// Divide two data values directly. An affine expression divided by
    /// a scalar instead scales its coefficients by the reciprocal.
    Quotient,
}

/// Fold the suffix starting at `start`, including nested reductions.
pub(super) fn fold_marked(
    ops: &[Step],
    line: usize,
    reductions: &[(usize, Reduction)],
    start: usize,
) -> Result<(Option<Affine>, Vec<Step>)> {
    let mut stack = reduce(ops, line, reductions, start)?;
    match (stack.pop(), stack.is_empty()) {
        (Some(top), true) => Ok(match top.finish() {
            Other(v) => (None, v),
            affine => (Some(affine.into_affine()), Vec::new()),
        }),
        _ => Err(Diagnostic::gap(
            line,
            "invalid equation instruction sequence",
        )),
    }
}

/// The operands that a possibly unfinished sequence leaves.
pub(super) fn reduce(
    ops: &[Step],
    line: usize,
    reductions: &[(usize, Reduction)],
    start: usize,
) -> Result<Vec<Item>> {
    let bad = || Diagnostic::gap(line, "invalid equation instruction sequence");
    let mut stack: Vec<Item> = Vec::new();
    let first = reductions.partition_point(|&(i, _)| i < start);
    let mut markers = reductions[first..].iter().copied().peekable();
    for (i, &op) in ops.iter().enumerate().skip(start) {
        let top = match op {
            Step::Number(x) if !x.is_finite() => return Err(activity::nonfinite(x, line)),
            Step::Number(x) => Form::number(x),
            Step::Column(j) => Term(j, 1.0),
            Step::Absent(_) => return Err(bad()),
            Step::Neg => match stack.pop().ok_or_else(bad)?.finish() {
                Other(mut v) => {
                    v.push(op);
                    Other(v)
                }
                affine => affine.scaled_affine(-1.),
            },
            Step::Binary(operator) => {
                let b = stack.pop().ok_or_else(bad)?.finish();
                let left = stack.pop().ok_or_else(bad)?;
                if let Some((_, reduction)) = markers.next_if(|&(at, _)| at == i) {
                    let result = match (operator, reduction) {
                        (Op::Add, Reduction::Sum(first)) => {
                            let total = if first {
                                Item::Term(left.finish())
                            } else {
                                left
                            };
                            total.accumulate(b)
                        }
                        (Op::Div, Reduction::Quotient) => {
                            let x = left.finish().constant().ok_or_else(bad)?;
                            let y = b.constant().ok_or_else(bad)?;
                            Item::Term(Form::number(arithmetic::binary(Op::Div, x, y, line)?))
                        }
                        _ => return Err(bad()),
                    };
                    stack.push(result);
                    continue;
                }
                let a = left.finish();
                // The final subtraction constructs lhs - rhs. It is not
                // part of either side's additive expression.
                if operator == Op::Add || (operator == Op::Sub && i + 1 < ops.len()) {
                    a.ordered_sum(operator, b, line)?
                } else {
                    a.combine(operator, b, line)?
                }
            }
            Step::Function(name) => {
                let a = stack.pop().ok_or_else(bad)?.finish();
                if let Some(x) = a.constant() {
                    if name == "log" && x <= 0. {
                        return Err(Diagnostic::eval(
                            line,
                            format!("Domain error in log({x:?}): argument must be > 0"),
                        ));
                    }
                    Form::number(arithmetic::call(name, &[x], line)?)
                } else {
                    let mut v = a.ops();
                    v.push(op);
                    Other(v)
                }
            }
            Step::SmoothMin(_) | Step::Extremum(_) => {
                let mu = if let Step::SmoothMin(sine) = op {
                    let name = if sine { "ncpvusin" } else { "ncpvupow" };
                    let Some(mu) = stack.pop().ok_or_else(bad)?.finish().constant() else {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "{name}() smoothing parameter must be constant inside an equation"
                            ),
                        ));
                    };
                    if mu < 0. {
                        return Err(Diagnostic::eval(
                            line,
                            format!("{name}() requires a smoothing parameter mu >= 0, got {mu:?}"),
                        ));
                    }
                    Some(mu)
                } else {
                    None
                };
                let b = stack.pop().ok_or_else(bad)?.finish();
                let a = stack.pop().ok_or_else(bad)?.finish();
                if let (Some(x), Some(y)) = (a.constant(), b.constant()) {
                    Form::number(match op {
                        Step::SmoothMin(sine) => {
                            arithmetic::smooth_min(sine, x, y, mu.ok_or_else(bad)?).0
                        }
                        Step::Extremum(true) => x.min(y),
                        _ => x.max(y),
                    })
                } else {
                    let mut v = a.ops();
                    b.append(&mut v);
                    if let Some(mu) = mu {
                        v.push(Step::Number(mu));
                    }
                    v.push(op);
                    Other(v)
                }
            }
        };
        stack.push(Item::Term(top));
    }
    if markers.next().is_some() {
        return Err(bad());
    }
    Ok(stack)
}

#[cfg(test)]
mod tests {
    #[test]
    fn aggregate_collects_its_affine_part_across_nonlinear_terms() {
        use super::{Reduction::Sum, Step::*, fold, fold_marked};
        use crate::arithmetic::Op;
        let add = Binary(Op::Add);
        let q = Function("sqr");
        let source = [
            Column(0),
            q,
            Column(1),
            add,
            Column(2),
            q,
            add,
            Number(1.),
            add,
        ];
        let (linear, solver) = fold_marked(
            &source,
            1,
            &[(3, Sum(true)), (6, Sum(false)), (8, Sum(false))],
            0,
        )
        .unwrap();
        assert!(linear.is_none());
        assert_eq!(
            solver,
            [
                Number(1.),
                Column(1),
                add,
                Column(0),
                q,
                Column(2),
                q,
                add,
                add
            ]
        );
        assert_eq!(fold(&source, 1).unwrap().1, source);
        let nested = fold_marked(
            &source,
            1,
            &[(3, Sum(true)), (6, Sum(true)), (8, Sum(false))],
            0,
        )
        .unwrap()
        .1;
        assert_eq!(
            nested,
            [
                Column(1),
                Column(0),
                q,
                add,
                Column(2),
                q,
                add,
                Number(1.),
                add
            ]
        );
    }

    use super::*;
    use Step::*;
    #[test]
    fn only_a_leading_scalar_cancels_the_matching_offset() {
        use Step::*;
        let u = [Column(0), Function("sqr")];
        let add = Binary(Op::Add);
        let sub = Binary(Op::Sub);
        let one = Number(1.);
        for steps in [
            [one, u[0], u[1], one, sub, add],
            [one, Number(-1.), u[0], u[1], add, add],
            [one, u[0], u[1], Number(-1.), add, add],
        ] {
            assert_eq!(fold(&steps, 1).unwrap().1, u);
        }
        let keep = [u[0], u[1], one, add, one, sub];
        assert_eq!(fold(&keep, 1).unwrap().1, keep);
        let nested = [one, Number(-1.), u[0], u[1], Binary(Op::Mul), one, add, add];
        assert_eq!(fold(&nested, 1).unwrap().1, nested);
        let row = [u[0], u[1], Number(0.), add, Number(0.), sub];
        assert_eq!(fold(&row, 1).unwrap().1, [u[0], u[1], Number(0.), sub]);
    }
    #[test]
    fn cancellation_and_reinsertion_change_the_evaluation_order() {
        let terms = [
            Column(2),
            Column(0),
            Binary(Op::Add),
            Column(2),
            Binary(Op::Sub),
            Column(1),
            Binary(Op::Add),
            Column(2),
            Binary(Op::Add),
        ];
        let mut a = collect(&terms, 1).unwrap().unwrap();
        assert_eq!(a.order, [0, 1, 2]);
        a.remap(&[Some(2), Some(0), Some(1)]);
        assert_eq!(a.order, [2, 0, 1]);
        assert_eq!(a.value(&[-1e16, 1., 1e16]), Some(1.));
    }
    #[test]
    fn cancelled_terms_leave_the_original_intact() {
        let ops = [
            Number(1e16),
            Column(0),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Column(1),
            Column(1),
            Binary(Op::Sub),
            Binary(Op::Add),
        ];
        let f = collect(&ops, 9).unwrap().unwrap();
        assert_eq!(f.constant, 0.0);
        assert_eq!(f.terms, BTreeMap::from([(0, 1.0)]));
        assert_eq!(ops.len(), 9);
        assert!(
            collect(&[Column(0), Column(1), Binary(Op::Mul)], 1)
                .unwrap()
                .is_none()
        );
    }
    #[test]
    fn checks_bad_division_and_bad_stack() {
        assert_eq!(
            collect(&[Column(0), Number(0.0), Binary(Op::Div)], 4)
                .unwrap_err()
                .line,
            4
        );
        assert!(collect(&[Neg], 2).is_err());
    }
    #[test]
    fn inline_const_and_term_preserve_exact_folding_and_zero_scaling() {
        // 3*x0 - 3*x0 cancels to exact Const(0.0); 0*x0 cancels; (2*x0)/4 = 0.5*x0; x0**0 = 1.
        let cancel = [
            Number(3.),
            Column(0),
            Binary(Op::Mul),
            Number(3.),
            Column(0),
            Binary(Op::Mul),
            Binary(Op::Sub),
        ];
        let a = collect(&cancel, 1).unwrap().unwrap();
        assert_eq!(a.constant.to_bits(), 0.0_f64.to_bits());
        assert!(a.terms.is_empty());
        let scaled = [
            Number(2.),
            Column(0),
            Binary(Op::Mul),
            Number(4.),
            Binary(Op::Div),
            Number(-0.0),
            Binary(Op::Add),
        ];
        let a = collect(&scaled, 1).unwrap().unwrap();
        assert_eq!(a.constant.to_bits(), 0.0_f64.to_bits());
        assert_eq!(a.terms, BTreeMap::from([(0, 0.5)]));
        let pow0 = [Column(0), Number(0.), Binary(Op::Pow)];
        let a = collect(&pow0, 1).unwrap().unwrap();
        assert_eq!(a.constant, 1.0);
        assert!(a.terms.is_empty());
    }
}
