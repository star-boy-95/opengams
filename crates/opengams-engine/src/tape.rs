//! Schedule sparse derivatives without evaluating any floating-point expression.
//! Column encounter order fixes both the Jacobian order and the reduction order.
use std::collections::BTreeMap;

pub(crate) mod compile;
#[cfg(feature = "native")]
pub mod enclosure;
mod execute;
pub(crate) mod kernel;
mod room;
#[cfg(feature = "native")]
mod slopes;
pub use crate::algebra::Step;
pub use compile::Builder;
pub use execute::Program;
use room::Part;
pub use room::Room;

pub enum Node {
    Constant,
    Sum(Vec<(usize, f64)>),
    Op {
        left: usize,
        right: Option<usize>,
        // Structurally nonzero second partials, low bit first: aa, ab, bb.
        second: u8,
        degree: Degree,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Degree {
    Product,
    Square,
    Other,
}

#[derive(Default)]
pub struct Schedule {
    pub slots: usize,
    pub quadratic: bool,
    pub coefficients: Vec<f64>,
    pub forward: BTreeMap<usize, Vec<[usize; 3]>>,
    pub reverse: BTreeMap<usize, Vec<[usize; 3]>>,
    pub jacobian: Vec<[usize; 3]>,
    pub pairs: Vec<[usize; 6]>,
}

// A list of this length is accepted on every machine.
const LIMIT: usize = 4_000_000;

/// Without `second` the schedule has no Hessian. A solver of equations
/// does not need it, and it can be the largest part. Nothing is allocated
/// that `room` does not have.
pub fn schedule(
    n: usize,
    nodes: &[Node],
    level: &[usize],
    roots: &[usize],
    second: bool,
    room: &mut Room,
) -> Option<Schedule> {
    let size = nodes.len();
    if size != level.len() || n > size {
        return None;
    }
    room.take(Part::Nodes, size)?;
    let mut result = Schedule {
        slots: n,
        quadratic: true,
        ..Schedule::default()
    };
    let mut slots: Vec<Vec<(usize, usize)>> = (0..n).map(|i| vec![(i, i)]).collect();
    slots.resize_with(size, Vec::new);
    let mut degree = vec![0u8; size];
    degree[..n].fill(1);
    // Slots are assigned monotonically. An older entry belongs to a previous node.
    let mut latest = vec![0; n];
    let mut edges = 0;
    for i in n..size {
        let first = result.slots;
        let (previous, current) = slots.split_at_mut(i);
        let mut edge = |child: usize, factor: usize| {
            if child >= i || level[child] >= level[i] {
                return None;
            }
            let source = &previous[child];
            edges += source.len();
            room.take(Part::Edges, edges)?;
            let forward = result.forward.entry(level[i]).or_default();
            for &(col, slot) in source {
                if latest[col] < first {
                    latest[col] = result.slots;
                    current[0].push((col, result.slots));
                    result.slots += 1;
                }
                forward.push([latest[col], factor, slot]);
            }
            if child >= n && !source.is_empty() {
                result
                    .reverse
                    .entry(level[i])
                    .or_default()
                    .push([i, factor, child]);
            }
            Some(())
        };
        match &nodes[i] {
            Node::Constant => continue,
            Node::Sum(terms) => {
                for &(child, coefficient) in terms {
                    edge(child, 2 * size + result.coefficients.len())?;
                    result.coefficients.push(coefficient);
                    degree[i] = degree[i].max(degree[child]);
                }
            }
            Node::Op {
                left,
                right,
                second: _,
                degree: rule,
            } => {
                let a = *left;
                edge(a, i)?;
                if let Some(b) = right {
                    edge(*b, size + i)?;
                }
                let b = right.unwrap_or(a);
                degree[i] = match rule {
                    Degree::Product => degree[a] + degree[b],
                    Degree::Square => 2 * degree[a],
                    Degree::Other => 3,
                }
                .min(3);
            }
        }
        result.quadratic &= degree[i] <= 2;
    }
    for (row, &root) in roots.iter().enumerate() {
        let entries = slots.get(root)?;
        room.take(Part::Jacobian, result.jacobian.len() + entries.len())?;
        result
            .jacobian
            .extend(entries.iter().map(|&(col, slot)| [row, col, slot]));
    }
    // The reference compiles each row by a right-first postorder
    // traversal. A reversed sum of partials can move the last bits of
    // an indefinite Hessian. Visit the already validated graph in that
    // order, independently of the order used to allocate gradient slots.
    let mut seen = vec![false; size];
    let mut stack = Vec::new();
    for &root in roots.iter().filter(|_| second) {
        stack.push((root, false));
        while let Some((i, expanded)) = stack.pop() {
            if expanded {
                let Node::Op {
                    left: a,
                    right,
                    second: partials,
                    ..
                } = nodes[i]
                else {
                    continue;
                };
                let b = right.unwrap_or(a);
                for (k, (u, v)) in [(a, a), (a, b), (b, b)].into_iter().enumerate() {
                    if partials & (1 << k) == 0 {
                        continue;
                    }
                    for &(ci, si) in &slots[u] {
                        for &(cj, sj) in &slots[v] {
                            if k != 1 && ci < cj {
                                continue;
                            }
                            let count = result.pairs.len() + 1 + usize::from(k == 1 && ci == cj);
                            room.take(Part::Pairs, count)?;
                            let pair = [i, k * size + i, si, sj, ci.max(cj), ci.min(cj)];
                            result.pairs.push(pair);
                            if k == 1 && ci == cj {
                                result.pairs.push(pair);
                            }
                        }
                    }
                }
                continue;
            }
            if i < n || seen[i] {
                continue;
            }
            seen[i] = true;
            match &nodes[i] {
                Node::Constant => {}
                Node::Sum(v) => stack.extend(v.iter().rev().map(|&(j, _)| (j, false))),
                Node::Op { left, right, .. } => {
                    stack.push((i, true));
                    stack.push((*left, false));
                    if let Some(j) = right {
                        stack.push((*j, false));
                    }
                }
            }
        }
    }
    for group in result.forward.values_mut() {
        group.sort_by_key(|edge| edge[0]);
    }
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mixed_diagonal_and_repeated_roots() {
        let nodes = [
            Node::Constant,
            Node::Constant,
            Node::Sum(vec![(1, -2.), (0, 3.)]),
            Node::Op {
                left: 2,
                right: Some(0),
                second: 2,
                degree: Degree::Product,
            },
        ];
        let mut room = Room::default();
        let s = schedule(2, &nodes, &[0, 0, 1, 2], &[3, 3], true, &mut room).unwrap();
        assert_eq!(s.jacobian, [[0, 1, 4], [0, 0, 5], [1, 1, 4], [1, 0, 5]]);
        assert_eq!(s.pairs.len(), 3);
        assert_eq!(s.pairs[1], s.pairs[2]);
        assert!(s.quadratic);
        assert_eq!(s.reverse[&2], [[3, 3, 2]]);
        // The Jacobian is the same without the Hessian.
        let first = schedule(2, &nodes, &[0, 0, 1, 2], &[3, 3], false, &mut room).unwrap();
        assert_eq!(first.jacobian, s.jacobian);
        assert!(first.pairs.is_empty());
        assert!(schedule(2, &nodes, &[0, 0, 1, 1], &[3], true, &mut room).is_none());
        assert!(schedule(2, &nodes, &[0, 0, 1, 2], &[4], true, &mut room).is_none());
    }
}
