//! Compile postfix rows to a flat graph. Collapse linear combinations
//! before scheduling so the gradient storage of a long sum is linear.
use super::{LIMIT, Node, Program, Step, kernel::Kernel, schedule};
use crate::arithmetic::Op;
use std::collections::HashMap;

#[derive(Clone, Copy, Debug)]
pub(crate) enum Action {
    Input,
    Constant(f64),
    Sum {
        constant: f64,
        start: usize,
        end: usize,
    },
    Apply(Kernel, usize, Option<usize>),
}

// Terms stay in source order until the node is materialized. Constants
// alone never need a gradient slot.
#[derive(Default)]
struct Part {
    constant: f64,
    terms: Vec<(usize, f64)>,
}
impl Part {
    fn atom(i: usize) -> Self {
        Self {
            constant: 0.,
            terms: vec![(i, 1.)],
        }
    }
    fn number(x: f64) -> Self {
        Self {
            constant: x,
            terms: vec![],
        }
    }
    fn scaled(mut self, c: f64) -> Self {
        self.constant *= c;
        for (_, v) in &mut self.terms {
            *v *= c;
        }
        self
    }
    fn plus(mut self, rhs: Self, subtract: bool) -> Self {
        let rhs = if subtract { rhs.scaled(-1.) } else { rhs };
        self.constant += rhs.constant;
        self.terms.extend(rhs.terms);
        self
    }
}

pub struct Builder {
    n: usize,
    nodes: Vec<Node>,
    level: Vec<usize>,
    actions: Vec<Action>,
    terms: Vec<(usize, f64)>,
    roots: Vec<usize>,
}
impl Builder {
    pub fn new(columns: usize) -> Option<Self> {
        if columns > LIMIT {
            return None;
        }
        Some(Self {
            n: columns,
            nodes: (0..columns).map(|_| Node::Constant).collect(),
            level: vec![0; columns],
            actions: vec![Action::Input; columns],
            terms: vec![],
            roots: vec![],
        })
    }
    fn push(&mut self, level: usize, node: Node, action: Action) -> Option<usize> {
        let id = self.nodes.len();
        if id == LIMIT {
            return None;
        }
        self.nodes.push(node);
        self.actions.push(action);
        self.level.push(level);
        Some(id)
    }
    fn build(&mut self, part: Part) -> Option<usize> {
        let Part {
            constant,
            mut terms,
        } = part;
        if !constant.is_finite() || terms.iter().any(|&(_, v)| !v.is_finite()) {
            return None;
        }
        if terms.is_empty() {
            return self.push(0, Node::Constant, Action::Constant(constant));
        }
        if constant == 0.
            && let [(node, 1.)] = terms.as_slice()
        {
            return Some(*node);
        }
        // The reference expands an additive tree from the right. Repeated
        // terms keep the first slot even if their coefficients cancel.
        terms.reverse();
        if terms.len() > 1 {
            let mut slots = HashMap::<usize, usize>::with_capacity(terms.len());
            let mut used = 0;
            for k in 0..terms.len() {
                let (node, v) = terms[k];
                if let Some(&j) = slots.get(&node) {
                    terms[j].1 += v;
                } else {
                    slots.insert(node, used);
                    terms[used] = (node, v);
                    used += 1;
                }
            }
            terms.truncate(used);
        }
        let start = self.terms.len();
        let end = start.checked_add(terms.len())?;
        if end > LIMIT {
            return None;
        }
        self.terms.extend_from_slice(&terms);
        let level = 1 + terms.iter().map(|(i, _)| self.level[*i]).max().unwrap_or(0);
        self.push(
            level,
            Node::Sum(terms),
            Action::Sum {
                constant,
                start,
                end,
            },
        )
    }

    fn apply(&mut self, k: Kernel, a: Part, b: Option<Part>) -> Option<Part> {
        if a.terms.is_empty() && b.as_ref().is_none_or(|v| v.terms.is_empty()) {
            let x = k.at(a.constant, b.map_or(0., |p| p.constant)).value;
            return x.is_finite().then(|| Part::number(x));
        }
        let left = self.build(a)?;
        let right = if let Some(rhs) = b {
            Some(self.build(rhs)?)
        } else {
            None
        };
        let level = 1 + self.level[left].max(right.map_or(0, |i| self.level[i]));
        let (second, degree) = k.structure();
        let node = Node::Op {
            left,
            right,
            second,
            degree,
        };
        Some(Part::atom(self.push(
            level,
            node,
            Action::Apply(k, left, right),
        )?))
    }

    fn binary(&mut self, op: Op, a: Part, b: Part) -> Option<Part> {
        match op {
            Op::Add | Op::Sub => Some(a.plus(b, op == Op::Sub)),
            Op::Mul if a.terms.is_empty() => Some(b.scaled(a.constant)),
            Op::Mul if b.terms.is_empty() => Some(a.scaled(b.constant)),
            Op::Div if b.terms.is_empty() && b.constant.abs() > 1e-300 => {
                Some(a.scaled(1. / b.constant))
            }
            Op::Pow if b.terms.is_empty() => self.apply(Kernel::FixedPow(b.constant), a, None),
            Op::Mul => self.apply(Kernel::Mul, a, Some(b)),
            Op::Div => self.apply(Kernel::Div, a, Some(b)),
            Op::Pow => self.apply(Kernel::Pow, a, Some(b)),
            _ => None,
        }
    }

    /// Append one nonlinear residual. An absent column can occur only in
    /// the original representation of a fully collected affine row.
    pub fn expression(&mut self, ops: &[Step]) -> Option<()> {
        let mut stack: Vec<Part> = Vec::new();
        for &step in ops {
            let part = match step {
                Step::Column(j) if j < self.n => Part::atom(j),
                Step::Number(x) if x.is_finite() => Part::number(x),
                Step::Neg => stack.pop()?.scaled(-1.),
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    self.binary(op, stack.pop()?, b)?
                }
                Step::Function(name) => {
                    let child = stack.pop()?;
                    if let Some(op) = Kernel::unary(name) {
                        self.apply(op, child, None)?
                    } else if child.terms.is_empty() {
                        Part::number(crate::arithmetic::call(name, &[child.constant], 0).ok()?)
                    } else {
                        return None;
                    }
                }
                Step::SmoothMin(sine) => {
                    let mu = stack.pop()?;
                    if !mu.terms.is_empty() || mu.constant < 0. || !mu.constant.is_finite() {
                        return None;
                    }
                    let b = stack.pop()?;
                    self.apply(Kernel::SmoothMin(sine, mu.constant), stack.pop()?, Some(b))?
                }
                Step::Extremum(minimum) => {
                    let b = stack.pop()?;
                    self.apply(
                        if minimum { Kernel::Min } else { Kernel::Max },
                        stack.pop()?,
                        Some(b),
                    )?
                }
                _ => return None,
            };
            if stack.len() >= LIMIT || part.terms.len() > LIMIT {
                return None;
            }
            stack.push(part);
        }
        if stack.len() != 1 {
            return None;
        }
        let root = self.build(stack.pop()?)?;
        self.roots.push(root);
        Some(())
    }

    pub fn affine(
        &mut self,
        constant: f64,
        terms: impl IntoIterator<Item = (usize, f64)>,
    ) -> Option<()> {
        let mut terms = terms.into_iter().take(LIMIT + 1).collect::<Vec<_>>();
        if terms.len() > LIMIT || terms.iter().any(|(i, _)| *i >= self.n) {
            return None;
        }
        terms.reverse();
        let root = self.build(Part { constant, terms })?;
        self.roots.push(root);
        Some(())
    }
    pub fn finish(self) -> Option<Program> {
        let plan = schedule(self.n, &self.nodes, &self.level, &self.roots)?;
        Some(Program::new(
            self.n,
            self.actions,
            self.terms,
            self.roots,
            plan,
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn flat_sum_and_invalid_sequences() {
        let mut builder = Builder::new(10000).unwrap();
        let mut ops = vec![Step::Number(1.)];
        for i in 0..10000 {
            ops.extend([Step::Column(i), Step::Binary(Op::Add)]);
        }
        builder.expression(&ops).unwrap();
        assert_eq!(builder.nodes.len(), 10001);
        assert!(builder.expression(&[Step::Neg]).is_none());
        assert!(builder.expression(&[Step::Column(10000)]).is_none());
        assert!(builder.affine(0., [(10000, 1.)]).is_none());
    }
}
