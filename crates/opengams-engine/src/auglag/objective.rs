//! Eliminate a free objective variable only when a single equality
//! determines it with a nonzero constant coefficient.
use super::{Problem, Value, units::Point};
use crate::algebra::{Step, activity};
use crate::arithmetic::{Op, compensated as sum};

pub(super) struct Objective {
    pub row: Option<usize>,
    pub coefficient: f64,
    pub rest: Vec<Step>,
}

enum Term {
    Independent,
    Number(f64),
    Linear(f64),
}

/// Prove linearity structurally, even when the start happens to have
/// derivative zero. The expression with column zero removed can then be
/// evaluated independently of its initial or reported level.
pub(super) fn linear_term(steps: &[Step], target: usize) -> Option<f64> {
    use Term::*;
    let mut stack = Vec::new();
    for &step in steps {
        let term = match step {
            Step::Number(x) => Number(x),
            Step::Column(j) if j == target => Linear(1.),
            Step::Column(_) => Independent,
            Step::Absent(_) => return None,
            Step::Neg | Step::Function(_) => match stack.pop()? {
                Linear(c) if step == Step::Neg => Linear(-c),
                Linear(_) => return None,
                _ => Independent,
            },
            Step::SmoothMin(_) => {
                for _ in 0..3 {
                    if matches!(stack.pop()?, Linear(_)) {
                        return None;
                    }
                }
                Independent
            }
            Step::Binary(_) | Step::Extremum(_) => {
                let b = stack.pop()?;
                let a = stack.pop()?;
                match (step, a, b) {
                    (Step::Binary(Op::Add), Linear(a), Linear(b)) => Linear(a + b),
                    (Step::Binary(Op::Sub), Linear(a), Linear(b)) => Linear(a - b),
                    (Step::Binary(Op::Add | Op::Sub), Linear(c), _)
                    | (Step::Binary(Op::Add), _, Linear(c)) => Linear(c),
                    (Step::Binary(Op::Sub), _, Linear(c)) => Linear(-c),
                    (Step::Binary(Op::Mul), Linear(c), Number(a))
                    | (Step::Binary(Op::Mul), Number(a), Linear(c)) => Linear(c * a),
                    (Step::Binary(Op::Div), Linear(c), Number(a)) if a != 0. => Linear(c / a),
                    (_, Linear(_), _) | (_, _, Linear(_)) => return None,
                    _ => Independent,
                }
            }
        };
        stack.push(term);
    }
    match stack.as_slice() {
        [Linear(c)] => Some(*c),
        _ => None,
    }
}

impl Objective {
    pub(super) fn new(p: &Problem) -> Self {
        Self::eliminate(p, true).unwrap_or(Self {
            row: None,
            coefficient: 1.,
            rest: Vec::new(),
        })
    }
    pub(super) fn eliminate(p: &Problem, require_free: bool) -> Option<Self> {
        let v = p.cols.first()?;
        if require_free && (v.lo.is_finite() || v.up.is_finite()) {
            return None;
        }
        let mut rows = p.rows.iter().enumerate().filter(|(_, r)| match &r.affine {
            Some(a) => a.terms.contains_key(&0),
            None => r.folded.contains(&Step::Column(0)),
        });
        let (i, r) = rows.next()?;
        if r.sense != "e" || rows.next().is_some() {
            return None;
        }
        let (coefficient, rest) = match &r.affine {
            Some(a) => (*a.terms.get(&0)?, Vec::new()),
            None => (
                linear_term(&r.folded, 0)?,
                r.folded
                    .iter()
                    .map(|&s| {
                        if s == Step::Column(0) {
                            Step::Number(0.)
                        } else {
                            s
                        }
                    })
                    .collect(),
            ),
        };
        (coefficient.is_finite() && coefficient.abs() > 1e-12).then_some(Self {
            row: Some(i),
            coefficient,
            rest,
        })
    }

    pub(super) fn evaluate(&self, p: &Problem, sign: f64, at: &Point<'_>) -> Option<Value> {
        let x = at.x;
        let mut g = vec![0.; x.len()];
        let free = |j: usize| p.cols[j].lo < p.cols[j].up;
        let f = if let Some(i) = self.row {
            let r = &p.rows[i];
            let factor = -sign / self.coefficient;
            if let Some(a) = &r.affine {
                let mut value = -r.rhs;
                for (j, c) in a.ordered().filter(|&(j, _)| j != 0) {
                    value += c * x[j];
                    if free(j) {
                        g[j] = factor * c;
                    }
                }
                factor * value
            } else {
                let eval = at.objective(&self.rest, r.line)?;
                for (&j, &c) in eval.gradient.iter() {
                    if free(j) {
                        g[j] = factor * c;
                    }
                }
                factor * eval.value
            }
        } else {
            if free(0) {
                g[0] = sign;
            }
            sign * x[0]
        };
        let eval = Value { f, g };
        eval.finite().then_some(eval)
    }

    pub(super) fn recover(&self, p: &Problem, x: &mut [f64]) -> Option<()> {
        if let Some(i) = self.row {
            let row = &p.rows[i];
            let rest = if let Some(a) = &row.affine {
                -row.rhs + sum(a.ordered().filter(|&(j, _)| j != 0).map(|(j, c)| c * x[j]))
            } else {
                activity::gradient(&self.rest, x, row.line).ok()?.0
            };
            x[0] = -rest / self.coefficient;
        }
        x.iter().all(|v| v.is_finite()).then_some(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn elimination_is_structural() {
        let coefficient = |ops: &[Step]| linear_term(ops, 0);
        assert_eq!(
            coefficient(&[
                Number(3.),
                Column(0),
                Binary(Op::Mul),
                Column(1),
                Function("sqr"),
                Binary(Op::Sub)
            ]),
            Some(3.)
        );
        assert_eq!(coefficient(&[Column(0), Column(1), Binary(Op::Mul)]), None);
        assert_eq!(coefficient(&[Column(0), Function("sqr")]), None);
        assert_eq!(coefficient(&[Column(1), Column(0), Binary(Op::Div)]), None);
        assert_eq!(
            coefficient(&[Column(0), Number(2.), Binary(Op::Div), Neg]),
            Some(-0.5)
        );
    }
}
