//! A generated row has two representations. The solver gets collected
//! coefficients, while verification keeps the operations in source order.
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
    fn combine(self, op: Op, other: Self, line: usize) -> Result<Option<Self>> {
        let a = self.constant;
        let b = other.constant;
        let fixed = self.terms.is_empty();
        let scalar = other.terms.is_empty();
        Ok(Some(match op {
            Op::Add | Op::Sub => self.add(other, op == Op::Sub),
            Op::Mul if fixed => other.scaled(a),
            Op::Mul if scalar => self.scaled(b),
            Op::Div if scalar => {
                if b.abs() <= 1e-300 {
                    return Err(Diagnostic::eval(
                        line,
                        "Division by zero in equation expression",
                    ));
                }
                self.scaled(1.0 / b)
            }
            Op::Pow if scalar && b == 0.0 => Self::number(1.0),
            Op::Pow if scalar && b == 1.0 => self,
            _ if fixed && scalar => Self::number(arithmetic::binary(op, a, b, line)?),
            _ => return Ok(None),
        }))
    }
}

/// A stack machine keeps long sums from overflowing the call stack. A
/// nonlinear operator yields None, but we still check subsequent constants.
pub fn collect(ops: &[Step], line: usize) -> Result<Option<Affine>> {
    let bad = || Diagnostic::gap(line, "invalid equation instruction sequence");
    let mut stack: Vec<Option<Affine>> = Vec::new();
    for &op in ops {
        let top = match op {
            Step::Number(x) if !x.is_finite() => {
                let what = if x.is_nan() {
                    "nan"
                } else if x > 0.0 {
                    "inf"
                } else {
                    "-inf"
                };
                return Err(Diagnostic::eval(
                    line,
                    format!("Non-finite numeric value ({what}) in equation expression"),
                ));
            }
            Step::Number(x) => Some(Affine::number(x)),
            Step::SmoothMin(sine) => {
                let name = if sine { "ncpvusin" } else { "ncpvupow" };
                let Some(mu) = stack.pop().ok_or_else(bad)?.filter(|m| m.terms.is_empty()) else {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}() smoothing parameter must be constant inside an equation"),
                    ));
                };
                let mu = mu.constant;
                if mu < 0. {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}() requires a smoothing parameter mu >= 0, got {mu:?}"),
                    ));
                }
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
                match (a, b) {
                    (Some(a), Some(b)) if a.terms.is_empty() && b.terms.is_empty() => Some(
                        Affine::number(arithmetic::smooth_min(sine, a.constant, b.constant, mu).0),
                    ),
                    _ => None,
                }
            }
            Step::Extremum(minimum) => {
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
                match (a, b) {
                    (Some(a), Some(b)) if a.terms.is_empty() && b.terms.is_empty() => {
                        Some(Affine::number(if minimum {
                            a.constant.min(b.constant)
                        } else {
                            a.constant.max(b.constant)
                        }))
                    }
                    _ => None,
                }
            }
            Step::Column(j) => Some(Affine::column(j)),
            Step::Absent(_) => return Err(bad()),
            Step::Neg => stack.pop().ok_or_else(bad)?.map(|x| x.scaled(-1.0)),
            Step::Function(name) => match stack.pop().ok_or_else(bad)? {
                Some(expr) if expr.terms.is_empty() => {
                    let x = expr.constant + 0.0;
                    if name == "log" && x <= 0.0 {
                        return Err(Diagnostic::eval(
                            line,
                            format!("Domain error in log({x:?}): argument must be > 0"),
                        ));
                    }
                    Some(Affine::number(arithmetic::call(name, &[x], line)?))
                }
                _ => None,
            },
            Step::Binary(op) => {
                let b = stack.pop().ok_or_else(bad)?;
                let a = stack.pop().ok_or_else(bad)?;
                match (a, b) {
                    (Some(a), Some(b)) => a.combine(op, b, line)?,
                    (None, Some(b))
                        if op == Op::Div && b.terms.is_empty() && b.constant.abs() <= 1e-300 =>
                    {
                        return Err(Diagnostic::eval(
                            line,
                            "Division by zero in equation expression",
                        ));
                    }
                    _ => None,
                }
            }
        };
        stack.push(top);
    }
    if stack.len() != 1 {
        return Err(bad());
    }
    stack.pop().ok_or_else(bad)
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
