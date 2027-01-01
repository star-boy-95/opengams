//! Compile postfix rows to a flat graph. Collapse linear combinations
//! before scheduling so the gradient storage of a long sum is linear.
use super::{
    LIMIT, Node, Part as Kind, Program, Room, Step, execute::Topology, kernel::Kernel, schedule,
};
use crate::arithmetic::Op;
use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};

const TOPOLOGY_CACHE_MAX: usize = 8;
const TOPOLOGY_CACHE_MAX_NODES: usize = 250_000;

fn topology_cache() -> &'static Mutex<Vec<Arc<Topology>>> {
    static CACHE: OnceLock<Mutex<Vec<Arc<Topology>>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(Vec::new()))
}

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

// Keep linear operations as a small per-row arena until a nonlinear
// operation needs their value. Folding (a*(b*(c*x))) as ((c*b)*a)*x
// can change the Jacobian even when x happens to be zero.
#[derive(Clone, Copy)]
enum Part {
    Number(f64),
    Atom(usize),
    Linear(usize),
}
#[derive(Clone, Copy)]
enum Linear {
    Scale(Part, f64),
    Add(Part, Part, bool),
}

pub struct Builder {
    n: usize,
    nodes: Vec<Node>,
    level: Vec<usize>,
    actions: Vec<Action>,
    terms: Vec<(usize, f64)>,
    roots: Vec<usize>,
    linear: Vec<Linear>,
    room: Room,
}
impl Builder {
    pub fn new(columns: usize) -> Option<Self> {
        let mut room = Room::default();
        room.take(Kind::Nodes, columns)?;
        Some(Self {
            n: columns,
            nodes: (0..columns).map(|_| Node::Constant).collect(),
            level: vec![0; columns],
            actions: vec![Action::Input; columns],
            terms: vec![],
            roots: vec![],
            linear: vec![],
            room,
        })
    }
    fn push(&mut self, level: usize, node: Node, action: Action) -> Option<usize> {
        let id = self.nodes.len();
        self.room.take(Kind::Nodes, id + 1)?;
        self.nodes.push(node);
        self.actions.push(action);
        self.level.push(level);
        Some(id)
    }
    fn linear(&mut self, op: Linear) -> Option<Part> {
        if self.linear.len() >= LIMIT {
            return None;
        }
        self.linear.push(op);
        Some(Part::Linear(self.linear.len() - 1))
    }

    fn scaled(&mut self, part: Part, factor: f64) -> Option<Part> {
        if let Part::Number(x) = part {
            return Some(Part::Number(x * factor));
        }
        self.linear(Linear::Scale(part, factor))
    }

    fn build(&mut self, part: Part) -> Option<usize> {
        if let Part::Atom(j) = part {
            return Some(j);
        }
        let mut pending = vec![(part, 1.)];
        let mut constant = 0.;
        let mut terms = Vec::new();
        // Descend from the root, multiplying outer factors first. The
        // right subtree contributes first, including its constant terms.
        while let Some((child, factor)) = pending.pop() {
            match child {
                Part::Number(x) => constant += factor * x,
                Part::Atom(j) => terms.push((j, factor)),
                Part::Linear(i) => match self.linear[i] {
                    Linear::Scale(a, c) => pending.push((a, factor * c)),
                    Linear::Add(a, b, subtract) => {
                        pending.push((a, factor));
                        pending.push((b, if subtract { -factor } else { factor }));
                    }
                },
            }
        }
        self.sum(constant, terms)
    }

    fn sum(&mut self, constant: f64, mut terms: Vec<(usize, f64)>) -> Option<usize> {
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
        // Repeated terms keep the first slot even if their coefficients cancel.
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
        self.room.take(Kind::Terms, end)?;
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
        if let Part::Number(x) = a {
            let y = match b {
                None => Some(0.),
                Some(Part::Number(n)) => Some(n),
                _ => None,
            };
            if let Some(y) = y {
                let v = k.at(x, y).value;
                return v.is_finite().then_some(Part::Number(v));
            }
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
        Some(Part::Atom(self.push(
            level,
            node,
            Action::Apply(k, left, right),
        )?))
    }

    fn binary(&mut self, op: Op, a: Part, b: Part) -> Option<Part> {
        use Part::Number;
        match (op, a, b) {
            (Op::Add, Number(x), Number(y)) => Some(Number(x + y)),
            (Op::Sub, Number(x), Number(y)) => Some(Number(x - y)),
            (Op::Add | Op::Sub, _, _) => self.linear(Linear::Add(a, b, op == Op::Sub)),
            (Op::Mul, Number(c), p) | (Op::Mul, p, Number(c)) => self.scaled(p, c),
            (Op::Div, _, Number(c)) if c.abs() > 1e-300 => self.scaled(a, 1. / c),
            (Op::SignPow, _, Number(p)) if p > 0. => self.apply(Kernel::SignPow(p), a, None),
            (Op::Smooth(f), _, Number(s)) if s > 0. => self.apply(Kernel::Smooth(f, s), a, None),
            (Op::Binomial, _, _) => self.apply(Kernel::Binomial, a, Some(b)),
            (Op::Atan2, _, _) => self.apply(Kernel::Atan2, a, Some(b)),
            (Op::Pow, _, Number(c)) => self.apply(Kernel::FixedPow(c), a, None),
            (Op::Mul, _, _) => self.apply(Kernel::Mul, a, Some(b)),
            (Op::Div, _, _) => self.apply(Kernel::Div, a, Some(b)),
            (Op::Pow, _, _) => self.apply(Kernel::Pow, a, Some(b)),
            _ => None,
        }
    }

    /// Append one nonlinear residual. An absent column can occur only in
    /// the original representation of a fully collected affine row.
    pub fn expression(&mut self, ops: &[Step]) -> Option<()> {
        self.linear.clear();
        let mut stack: Vec<Part> = Vec::new();
        for &step in ops {
            let part = match step {
                Step::Column(j) if j < self.n => Part::Atom(j),
                Step::Number(x) if x.is_finite() => Part::Number(x),
                Step::Neg => self.scaled(stack.pop()?, -1.)?,
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    self.binary(op, stack.pop()?, b)?
                }
                Step::Function(name) => {
                    let child = stack.pop()?;
                    if let Some(op) = Kernel::unary(name) {
                        self.apply(op, child, None)?
                    } else if let Part::Number(x) = child {
                        Part::Number(crate::arithmetic::call(name, &[x], 0).ok()?)
                    } else {
                        return None;
                    }
                }
                Step::SmoothMin(sine) => {
                    let Part::Number(mu) = stack.pop()? else {
                        return None;
                    };
                    if mu < 0. || !mu.is_finite() {
                        return None;
                    }
                    let b = stack.pop()?;
                    self.apply(Kernel::SmoothMin(sine, mu), stack.pop()?, Some(b))?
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
            if stack.len() >= LIMIT {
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
        let terms = terms.into_iter().collect::<Vec<_>>();
        if terms.iter().any(|(i, _)| *i >= self.n) {
            return None;
        }
        let root = self.sum(constant, terms)?;
        self.roots.push(root);
        Some(())
    }
    /// Why the last call failed, if the size of the model is the reason.
    pub(crate) fn refusal(&mut self) -> Option<String> {
        self.room.refusal()
    }
    pub fn finish(mut self) -> Option<Program> {
        self.plan(true)
    }
    /// The program, without a Hessian unless `second` asks for it.
    pub(crate) fn plan(&mut self, second: bool) -> Option<Program> {
        let hash = Topology::hash_of(self.n, second, &self.actions, &self.terms, &self.roots);
        if let Ok(mut cache) = topology_cache().lock()
            && let Some(pos) = cache.iter().position(|t| {
                t.matches(
                    self.n,
                    second,
                    hash,
                    &self.actions,
                    &self.terms,
                    &self.roots,
                )
            })
        {
            let topology = cache.remove(pos);
            let shared = Arc::clone(&topology);
            cache.push(topology);
            drop(cache);
            self.nodes.clear();
            self.level.clear();
            self.roots.clear();
            return Some(Program::from_topology(
                shared,
                std::mem::take(&mut self.actions),
                std::mem::take(&mut self.terms),
            ));
        }
        let plan = schedule(
            self.n,
            &self.nodes,
            &self.level,
            &self.roots,
            second,
            &mut self.room,
        )?;
        self.nodes.clear();
        self.level.clear();
        let actions = std::mem::take(&mut self.actions);
        let terms = std::mem::take(&mut self.terms);
        let roots = std::mem::take(&mut self.roots);
        let topology = Arc::new(Topology::new(
            self.n, second, hash, &actions, &terms, roots, plan,
        ));
        if actions.len() <= TOPOLOGY_CACHE_MAX_NODES
            && let Ok(mut cache) = topology_cache().lock()
        {
            if cache.len() >= TOPOLOGY_CACHE_MAX {
                cache.remove(0);
            }
            cache.push(Arc::clone(&topology));
        }
        Some(Program::from_topology(topology, actions, terms))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn factors_and_constants_follow_root_order() {
        use Step::*;
        let mut builder = Builder::new(1).unwrap();
        builder
            .expression(&[
                Number(0.1),
                Number(0.2),
                Number(0.3),
                Column(0),
                Binary(Op::Mul),
                Binary(Op::Mul),
                Binary(Op::Mul),
                Number(-1e16),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Add),
                Number(1.),
                Binary(Op::Add),
            ])
            .unwrap();
        assert_eq!(builder.terms, vec![(0, 0.006000000000000001)]);
        assert!(matches!(
            builder.actions.last(),
            Some(Action::Sum { constant: 0., .. })
        ));
    }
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
