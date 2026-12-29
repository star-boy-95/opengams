//! A generated row has two representations. The solver gets collected
//! coefficients, while verification keeps the operations in source order.
pub mod activity;
use crate::arithmetic::{self, Op};
use crate::error::{Diagnostic, Result};
use std::collections::BTreeMap;

#[derive(Clone, Copy, Debug)]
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
    fn column(j: usize) -> Self {
        Self {
            constant: 0.0,
            terms: BTreeMap::from([(j, 1.0)]),
            order: vec![j],
        }
    }
    fn scaled(mut self, x: f64) -> Self {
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
    #[cfg(any(test, feature = "native"))]
    pub fn value(&self, x: &[f64]) -> Option<f64> {
        self.ordered()
            .try_fold(self.constant, |v, (j, c)| Some(v + c * x.get(j)?))
    }
    fn add(mut self, other: Self, subtract: bool) -> Self {
        let sign = if subtract { -1.0 } else { 1.0 };
        self.constant += sign * other.constant;
        for (k, v) in other.ordered() {
            use std::collections::btree_map::Entry;
            match self.terms.entry(k) {
                Entry::Vacant(slot) => {
                    slot.insert(sign * v);
                    self.order.push(k);
                }
                Entry::Occupied(mut slot) => {
                    let at = slot.get_mut();
                    *at += sign * v;
                    if *at == 0. {
                        slot.remove();
                        self.order.retain(|&j| j != k);
                    }
                }
            }
        }
        self
    }
    fn append(&self, out: &mut Vec<Step>) {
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
enum Form {
    Linear(Affine),
    Other(Vec<Step>),
}
use Form::{Linear, Other};
impl Form {
    fn number(x: f64) -> Self {
        Linear(Affine::number(x + 0.))
    }
    fn constant(&self) -> Option<f64> {
        match self {
            Linear(a) if a.terms.is_empty() => Some(a.constant),
            _ => None,
        }
    }
    fn append(self, ops: &mut Vec<Step>) {
        match self {
            Linear(a) => a.append(ops),
            Other(v) => ops.extend(v),
        }
    }
    fn ops(self) -> Vec<Step> {
        match self {
            Linear(a) => {
                let mut v = Vec::new();
                a.append(&mut v);
                v
            }
            Other(ops) => ops,
        }
    }
    fn combine(self, op: Op, other: Self, line: usize) -> Result<Self> {
        let step = Step::Binary(op);
        Ok(match (self, other) {
            (Linear(a), Linear(b)) if matches!(op, Op::Add | Op::Sub) => {
                Linear(a.add(b, op == Op::Sub))
            }
            (Linear(a), Linear(b)) if op == Op::Mul && a.terms.is_empty() => {
                Linear(b.scaled(a.constant))
            }
            (Linear(a), Linear(b)) if op == Op::Mul && b.terms.is_empty() => {
                Linear(a.scaled(b.constant))
            }
            (Linear(a), Linear(b)) if op == Op::Div && b.terms.is_empty() => {
                if b.constant.abs() <= 1e-300 {
                    return Err(Diagnostic::eval(
                        line,
                        "Division by zero in equation expression",
                    ));
                }
                Linear(a.scaled(1.0 / b.constant))
            }
            (Linear(a), Linear(b)) if a.terms.is_empty() && b.terms.is_empty() => {
                Self::number(arithmetic::binary(op, a.constant, b.constant, line)?)
            }
            (Linear(a), Linear(b))
                if op == Op::Pow && b.terms.is_empty() && matches!(b.constant, 0.0 | 1.0) =>
            {
                if b.constant == 0. {
                    Self::number(1.)
                } else {
                    Linear(a)
                }
            }
            (a, b) => {
                if op == Op::Div && b.constant().is_some_and(|v| v.abs() <= 1e-300) {
                    return Err(Diagnostic::eval(
                        line,
                        "Division by zero in equation expression",
                    ));
                }
                let mut ops = a.ops();
                b.append(&mut ops);
                ops.push(step);
                Other(ops)
            }
        })
    }
}

pub fn collect(ops: &[Step], line: usize) -> Result<Option<Affine>> {
    fold(ops, line).map(|(affine, _)| affine)
}

pub fn fold(ops: &[Step], line: usize) -> Result<(Option<Affine>, Vec<Step>)> {
    let bad = || Diagnostic::gap(line, "invalid equation instruction sequence");
    let mut stack: Vec<Form> = Vec::new();
    for &op in ops {
        let top = match op {
            Step::Number(x) if !x.is_finite() => {
                let what = if x.is_nan() {
                    "nan"
                } else if x > 0. {
                    "inf"
                } else {
                    "-inf"
                };
                return Err(Diagnostic::eval(
                    line,
                    format!("Non-finite numeric value ({what}) in equation expression"),
                ));
            }
            Step::Number(x) => Form::number(x),
            Step::Column(j) => Linear(Affine::column(j)),
            Step::Absent(_) => return Err(bad()),
            Step::Neg => match stack.pop().ok_or_else(bad)? {
                Linear(a) => Linear(a.scaled(-1.)),
                Other(mut v) => {
                    v.push(op);
                    Other(v)
                }
            },
            Step::Binary(operator) => {
                let b = stack.pop().ok_or_else(bad)?;
                stack.pop().ok_or_else(bad)?.combine(operator, b, line)?
            }
            Step::Function(name) => {
                let a = stack.pop().ok_or_else(bad)?;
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
                    let Some(mu) = stack.pop().ok_or_else(bad)?.constant() else {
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
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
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
        stack.push(top);
    }
    if stack.len() != 1 {
        return Err(bad());
    }
    Ok(match stack.pop().ok_or_else(bad)? {
        Linear(a) => (Some(a), Vec::new()),
        Other(v) => (None, v),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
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
}
