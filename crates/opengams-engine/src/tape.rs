//! Schedule sparse derivatives without evaluating any floating-point expression.
//! Column encounter order fixes both the Jacobian order and the reduction order.
use std::collections::BTreeMap;

pub(crate) mod compile;
#[cfg(feature = "native")]
pub mod enclosure;
mod execute;
pub(crate) mod kernel;
pub use crate::algebra::Step;
pub use compile::Builder;
pub use execute::Program;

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

// Decline large schedules before allocating unbounded outer products.
const LIMIT: usize = 4_000_000;

pub fn schedule(n: usize, nodes: &[Node], level: &[usize], roots: &[usize]) -> Option<Schedule> {
    let size = nodes.len();
    if size != level.len() || n > size || size > LIMIT {
        return None;
    }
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
            if edges > LIMIT {
                return None;
            }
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
                second,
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
                for (k, (u, v)) in [(a, a), (a, b), (b, b)].into_iter().enumerate() {
                    if second & (1 << k) == 0 {
                        continue;
                    }
                    for &(ci, si) in &previous[u] {
                        for &(cj, sj) in &previous[v] {
                            if k != 1 && ci < cj {
                                continue;
                            }
                            if result.pairs.len() >= LIMIT {
                                return None;
                            }
                            let pair = [i, k * size + i, si, sj, ci.max(cj), ci.min(cj)];
                            result.pairs.push(pair);
                            if k == 1 && ci == cj {
                                result.pairs.push(pair);
                            }
                        }
                    }
                }
            }
        }
        result.quadratic &= degree[i] <= 2;
    }
    for (row, &root) in roots.iter().enumerate() {
        let entries = slots.get(root)?;
        if result.jacobian.len() + entries.len() > LIMIT {
            return None;
        }
        result
            .jacobian
            .extend(entries.iter().map(|&(col, slot)| [row, col, slot]));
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
        let s = schedule(2, &nodes, &[0, 0, 1, 2], &[3, 3]).unwrap();
        assert_eq!(s.jacobian, [[0, 1, 4], [0, 0, 5], [1, 1, 4], [1, 0, 5]]);
        assert_eq!(s.pairs.len(), 3);
        assert_eq!(s.pairs[1], s.pairs[2]);
        assert!(s.quadratic);
        assert_eq!(s.reverse[&2], [[3, 3, 2]]);
        assert!(schedule(2, &nodes, &[0, 0, 1, 1], &[3]).is_none());
        assert!(schedule(2, &nodes, &[0, 0, 1, 2], &[4]).is_none());
    }
}
