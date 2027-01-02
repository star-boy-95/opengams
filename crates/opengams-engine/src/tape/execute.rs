//! Evaluate a scheduled graph. First derivatives propagate forward.
//! An adjoint sweep weights the second partials of each operation by
//! their contribution to the requested linear combination of rows.
use super::{Degree, Schedule, compile::Action, kernel::Kernel};
use std::sync::Arc;

/// Match the reference's float64 add.reduceat. The first product seeds
/// the accumulator. The remaining products are reduced pairwise in
/// blocks of at most 128, with eight independent sums in each block.
/// A different grouping can change IPOPT's search even for affine rows.
fn reduce<T>(terms: &[T], product: impl Fn(&T) -> f64) -> f64 {
    fn pairwise<T>(terms: &[T], product: &impl Fn(&T) -> f64) -> f64 {
        let n = terms.len();
        if n > 128 {
            let (left, right) = terms.split_at(n / 2 / 8 * 8);
            return pairwise(left, product) + pairwise(right, product);
        }
        let (blocks, remainder) = terms.as_chunks::<8>();
        let start = if let Some((first, rest)) = blocks.split_first() {
            let mut lanes: [f64; 8] = std::array::from_fn(|i| product(&first[i]));
            for block in rest {
                for (sum, term) in lanes.iter_mut().zip(block) {
                    *sum += product(term);
                }
            }
            let [a, b, c, d, e, f, g, h] = lanes;
            ((a + b) + (c + d)) + ((e + f) + (g + h))
        } else {
            -0.0
        };
        remainder.iter().map(product).fold(start, |a, b| a + b)
    }
    match terms {
        [] => 0.,
        [only] => product(only),
        [first, rest @ ..] => product(first) + pairwise(rest, &product),
    }
}

fn weighted_sum(values: &[f64], terms: &[(usize, f64)]) -> f64 {
    reduce(terms, |&(i, a)| a * values[i])
}

/// A node owns a distinct slot for each variable it depends on. All
/// contributions to that slot appear together in stable edge order.
/// Use the same grouping as for node values, including the first seed.
fn propagate(grad: &mut [f64], partials: &[f64], edges: &[[usize; 3]]) {
    for group in edges.chunk_by(|x, y| x[0] == y[0]) {
        grad[group[0][0]] = reduce(group, |&[_, factor, source]| {
            partials[factor] * grad[source]
        });
    }
}

/// Immutable structural shape of one tape action (independent of numeric values).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) enum ActionShape {
    Input,
    Constant,
    Sum {
        start: usize,
        end: usize,
    },
    Op {
        left: usize,
        right: Option<usize>,
        second: u8,
        degree: Degree,
    },
}

impl ActionShape {
    pub(crate) fn of(action: Action) -> Self {
        match action {
            Action::Input => Self::Input,
            Action::Constant(_) => Self::Constant,
            Action::Sum { start, end, .. } => Self::Sum { start, end },
            Action::Apply(k, left, right) => {
                let (second, degree) = k.structure();
                Self::Op {
                    left,
                    right,
                    second,
                    degree,
                }
            }
        }
    }
}

fn action_numeric_valid(action: Action) -> bool {
    match action {
        Action::Input => true,
        Action::Constant(c) | Action::Sum { constant: c, .. } => c.is_finite(),
        Action::Apply(k, _, _) => match k {
            Kernel::FixedPow(p) => p.is_finite(),
            Kernel::SignPow(p) => p.is_finite() && p > 0.,
            Kernel::Smooth(_, s) => s.is_finite() && s > 0.,
            Kernel::SmoothMin(_, mu) => mu.is_finite() && mu >= 0.,
            _ => true,
        },
    }
}

fn hash_u64(state: &mut u64, value: u64) {
    *state ^= value;
    *state = state.wrapping_mul(0x1000_0000_01b3);
}

/// Immutable compiled derivative schedule shared across structurally identical
/// loop solves without re-running symbolic Jacobian/Hessian scheduling.
pub(crate) struct Topology {
    pub(crate) n: usize,
    pub(crate) second: bool,
    pub(crate) hash: u64,
    shapes: Vec<ActionShape>,
    term_nodes: Vec<usize>,
    pub(crate) roots: Vec<usize>,
    schedule: Schedule,
    jac: Vec<[i32; 2]>,
    hess: Vec<[i32; 2]>,
    destinations: Vec<usize>,
}

impl Topology {
    pub(crate) fn hash_of(
        n: usize,
        second: bool,
        actions: &[Action],
        terms: &[(usize, f64)],
        roots: &[usize],
    ) -> u64 {
        let mut h = 0xcbf2_9ce4_8422_2325_u64;
        hash_u64(&mut h, n as u64);
        hash_u64(&mut h, u64::from(second));
        hash_u64(&mut h, actions.len() as u64);
        hash_u64(&mut h, terms.len() as u64);
        hash_u64(&mut h, roots.len() as u64);
        for &action in actions {
            match ActionShape::of(action) {
                ActionShape::Input => hash_u64(&mut h, 1),
                ActionShape::Constant => hash_u64(&mut h, 2),
                ActionShape::Sum { start, end } => {
                    hash_u64(&mut h, 3);
                    hash_u64(&mut h, start as u64);
                    hash_u64(&mut h, end as u64);
                }
                ActionShape::Op {
                    left,
                    right,
                    second,
                    degree,
                } => {
                    hash_u64(&mut h, 4);
                    hash_u64(&mut h, left as u64);
                    hash_u64(&mut h, right.map_or(u64::MAX, |r| r as u64));
                    hash_u64(&mut h, ((second as u64) << 8) | (degree as u64));
                }
            }
        }
        for &(node, _) in terms {
            hash_u64(&mut h, node as u64);
        }
        for &r in roots {
            hash_u64(&mut h, r as u64);
        }
        h
    }

    pub(crate) fn new(
        n: usize,
        second: bool,
        hash: u64,
        actions: &[Action],
        terms: &[(usize, f64)],
        roots: Vec<usize>,
        mut schedule: Schedule,
    ) -> Self {
        let jac = schedule
            .jacobian
            .iter()
            .map(|&[row, col, _]| [row as i32, col as i32])
            .collect();
        let key = |&[_, _, _, _, i, j]: &[usize; 6]| [i as i32, j as i32];
        let mut hess: Vec<_> = schedule.pairs.iter().map(key).collect();
        hess.sort_unstable();
        hess.dedup();
        let destinations = schedule
            .pairs
            .iter()
            .map(|p| hess.partition_point(|&k| k < key(p)))
            .collect();
        // Coefficients live in Program::first[2*size..] so Topology stays
        // independent of numeric parameter values.
        schedule.coefficients.clear();
        let shapes = actions.iter().copied().map(ActionShape::of).collect();
        let term_nodes = terms.iter().map(|&(node, _)| node).collect();
        Self {
            n,
            second,
            hash,
            shapes,
            term_nodes,
            roots,
            schedule,
            jac,
            hess,
            destinations,
        }
    }

    pub(crate) fn matches(
        &self,
        n: usize,
        second: bool,
        hash: u64,
        actions: &[Action],
        terms: &[(usize, f64)],
        roots: &[usize],
    ) -> bool {
        self.hash == hash
            && self.n == n
            && self.second == second
            && self.roots == roots
            && self.shapes.len() == actions.len()
            && self.term_nodes.len() == terms.len()
            && self
                .shapes
                .iter()
                .zip(actions)
                .all(|(&s, &a)| s == ActionShape::of(a))
            && self
                .term_nodes
                .iter()
                .zip(terms)
                .all(|(&u, &(v, _))| u == v)
    }
}

pub struct Program {
    n: usize,
    pub(crate) actions: Vec<Action>,
    pub(crate) terms: Vec<(usize, f64)>,
    pub(crate) roots: Vec<usize>,
    pub(crate) topology: Arc<Topology>,
    values: Vec<f64>,
    first: Vec<f64>,
    second: Vec<f64>,
    grad: Vec<f64>,
    adj: Vec<f64>,
    cached: bool,
    gradients: bool,
}
impl Program {
    pub(super) fn from_topology(
        topology: Arc<Topology>,
        actions: Vec<Action>,
        terms: Vec<(usize, f64)>,
    ) -> Self {
        let n = topology.n;
        let size = actions.len();
        let mut first = Vec::with_capacity(2 * size + terms.len());
        first.resize(2 * size, 0.);
        first.extend(terms.iter().map(|&(_, c)| c));
        let mut grad = vec![0.; topology.schedule.slots];
        grad[..n].fill(1.);
        let roots = topology.roots.clone();
        Self {
            n,
            actions,
            terms,
            roots,
            topology,
            first,
            second: vec![0.; 3 * size],
            grad,
            adj: vec![0.; size],
            values: vec![0.; size],
            cached: false,
            gradients: false,
        }
    }

    /// Update numeric constants, linear coefficients, and kernel parameters
    /// in-place from another compiled program with matching structure, without
    /// re-running derivative scheduling. Returns `false` if the structural
    /// topology differs or any updated value is non-finite.
    pub fn update_from(&mut self, other: &Program) -> bool {
        self.update_numeric(&other.actions, &other.terms, &other.roots)
    }

    pub(crate) fn update_numeric(
        &mut self,
        actions: &[Action],
        terms: &[(usize, f64)],
        roots: &[usize],
    ) -> bool {
        let hash = Topology::hash_of(self.n, self.topology.second, actions, terms, roots);
        if !self
            .topology
            .matches(self.n, self.topology.second, hash, actions, terms, roots)
        {
            return false;
        }
        if !actions.iter().copied().all(action_numeric_valid)
            || !terms.iter().all(|&(_, c)| c.is_finite())
        {
            return false;
        }
        self.actions.copy_from_slice(actions);
        self.terms.copy_from_slice(terms);
        let offset = 2 * self.actions.len();
        for (dst, &(_, c)) in self.first[offset..].iter_mut().zip(terms) {
            *dst = c;
        }
        self.cached = false;
        self.gradients = false;
        true
    }

    /// Update a linear sum coefficient at `term_index` in-place (preserving
    /// exact zero derivatives on `0.0` flips and rejecting non-finite values).
    pub fn update_term_coefficient(&mut self, term_index: usize, value: f64) -> bool {
        if !value.is_finite() || term_index >= self.terms.len() {
            return false;
        }
        self.terms[term_index].1 = value;
        let offset = 2 * self.actions.len();
        self.first[offset + term_index] = value;
        self.cached = false;
        self.gradients = false;
        true
    }

    /// Update a constant offset on a `Constant` or `Sum` action node in-place.
    pub fn update_action_constant(&mut self, action_index: usize, value: f64) -> bool {
        if !value.is_finite() {
            return false;
        }
        match self.actions.get_mut(action_index) {
            Some(Action::Constant(c)) | Some(Action::Sum { constant: c, .. }) => {
                *c = value;
                self.cached = false;
                self.gradients = false;
                true
            }
            _ => false,
        }
    }

    pub fn quadratic(&self) -> bool {
        self.topology.schedule.quadratic
    }
    pub fn jacobian_pattern(&self) -> &[[i32; 2]] {
        &self.topology.jac
    }
    pub fn hessian_pattern(&self) -> &[[i32; 2]] {
        &self.topology.hess
    }
    pub fn rows(&self) -> usize {
        self.topology.roots.len()
    }

    /// Return a nonnegative diagonal lower bound for the Lagrangian
    /// Hessian. For nonnegative sums of affine squares, zero suffices even
    /// when the matrix is rank deficient and not diagonally dominant.
    pub fn convex_curvature(&mut self, x: &[f64], weights: &[f64]) -> Option<Vec<f64>> {
        use super::kernel::Kernel;
        if !self.quadratic() {
            return None;
        }
        let mut h = vec![0.; self.topology.hess.len()];
        if !self.hessian(x, weights, &mut h) || h.iter().any(|v| !v.is_finite()) {
            return None;
        }
        let mut margin = vec![0.; self.n];
        let mut off = false;
        for (&[i, j], &v) in self.topology.hess.iter().zip(&h) {
            if i == j {
                margin[i as usize] += v;
            } else if v != 0. {
                off = true;
                margin[i as usize] -= v.abs();
                margin[j as usize] -= v.abs();
            }
        }
        if margin.iter().all(|&v| v >= 0.) {
            return Some(margin);
        }
        if !off {
            return None;
        }
        for (i, &action) in self.actions.iter().enumerate() {
            if let Action::Apply(k, _, _) = action
                && (!matches!(k, Kernel::Square | Kernel::FixedPow(2.))
                    || !self.adj[i].is_finite()
                    || self.adj[i] < 0.)
            {
                return None;
            }
        }
        Some(vec![0.; self.n])
    }

    fn prepare(&mut self, x: &[f64]) -> bool {
        if x.len() != self.n {
            return false;
        }
        if self.cached && self.values[..self.n] == *x {
            return true;
        }
        self.cached = true;
        self.gradients = false;
        self.values[..self.n].copy_from_slice(x);
        let size = self.values.len();
        for (i, &action) in self.actions.iter().enumerate().skip(self.n) {
            self.values[i] = match action {
                Action::Input => return false,
                Action::Constant(c) => c,
                Action::Sum {
                    constant,
                    start,
                    end,
                } => constant + weighted_sum(&self.values, &self.terms[start..end]),
                Action::Apply(k, a, b) => {
                    let f = k.at(self.values[a], b.map_or(0., |j| self.values[j]));
                    self.first[i] = f.first[0];
                    self.first[size + i] = f.first[1];
                    for j in 0..3 {
                        self.second[j * size + i] = f.second[j];
                    }
                    f.value
                }
            };
        }
        true
    }
    fn forward(&mut self, x: &[f64]) -> bool {
        if !self.prepare(x) {
            return false;
        }
        if !self.gradients {
            for group in self.topology.schedule.forward.values() {
                propagate(&mut self.grad, &self.first, group);
            }
            self.gradients = true;
        }
        true
    }
    pub fn constraints(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.topology.roots.len() || !self.prepare(x) {
            return false;
        }
        for (v, &i) in out.iter_mut().zip(&self.topology.roots) {
            *v = self.values[i];
        }
        true
    }
    /// Two returning restarts may differ in coordinates that enter only
    /// linearly. Check every nonlinear operand before treating them alike.
    #[cfg(feature = "native")]
    pub(crate) fn same_nonlinear_inputs(&mut self, x: &[f64], y: &[f64]) -> bool {
        if !self.prepare(x) {
            return false;
        }
        let old = self.values.clone();
        if !self.prepare(y) {
            return false;
        }
        let same = |j: usize| (self.values[j] - old[j]).abs() <= 1e-10;
        self.actions.iter().all(|op| match *op {
            Action::Apply(_, a, b) => same(a) && b.is_none_or(same),
            _ => true,
        })
    }
    pub fn jacobian(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.topology.jac.len() || !self.forward(x) {
            return false;
        }
        for (v, &[_, _, slot]) in out.iter_mut().zip(&self.topology.schedule.jacobian) {
            *v = self.grad[slot];
        }
        true
    }
    #[cfg(feature = "native")]
    fn abs_forward(&self) -> Vec<f64> {
        let mut abs_grad = vec![0.; self.topology.schedule.slots];
        abs_grad[..self.n].fill(1.);
        for edges in self.topology.schedule.forward.values() {
            for group in edges.chunk_by(|x, y| x[0] == y[0]) {
                abs_grad[group[0][0]] = group
                    .iter()
                    .map(|&[_, factor, source]| self.first[factor].abs() * abs_grad[source])
                    .sum();
            }
        }
        abs_grad
    }
    #[cfg(feature = "native")]
    pub(crate) fn jacobian_abs(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.topology.jac.len() || !self.forward(x) {
            return false;
        }
        let abs_grad = self.abs_forward();
        for (v, &[_, _, slot]) in out.iter_mut().zip(&self.topology.schedule.jacobian) {
            *v = abs_grad[slot];
        }
        true
    }
    pub fn hessian(&mut self, x: &[f64], weights: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.topology.hess.len()
            || weights.len() != self.topology.roots.len()
            || !self.forward(x)
        {
            return false;
        }
        self.adj.fill(0.);
        for (&root, &w) in self.topology.roots.iter().zip(weights) {
            self.adj[root] += w;
        }
        for group in self.topology.schedule.reverse.values().rev() {
            for &[node, coef, child] in group {
                self.adj[child] += self.adj[node] * self.first[coef];
            }
        }
        out.fill(0.);
        for (&[node, d2, a, b, _, _], &slot) in self
            .topology
            .schedule
            .pairs
            .iter()
            .zip(&self.topology.destinations)
        {
            out[slot] += self.adj[node] * self.second[d2] * self.grad[a] * self.grad[b];
        }
        true
    }
    #[cfg(feature = "native")]
    pub(crate) fn hessian_abs(&mut self, x: &[f64], weights: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.topology.hess.len()
            || weights.len() != self.topology.roots.len()
            || !self.forward(x)
        {
            return false;
        }
        let abs_grad = self.abs_forward();
        let mut abs_adj = vec![0.; self.adj.len()];
        for (&root, &w) in self.topology.roots.iter().zip(weights) {
            abs_adj[root] += w.abs();
        }
        for group in self.topology.schedule.reverse.values().rev() {
            for &[node, coef, child] in group {
                abs_adj[child] += abs_adj[node] * self.first[coef].abs();
            }
        }
        out.fill(0.);
        for (&[node, d2, a, b, _, _], &slot) in self
            .topology
            .schedule
            .pairs
            .iter()
            .zip(&self.topology.destinations)
        {
            out[slot] += (abs_adj[node] * self.second[d2]).abs() * abs_grad[a] * abs_grad[b];
        }
        true
    }
}

#[cfg(feature = "native")]
impl opengams_native::nonlinear::Evaluate for Program {
    fn constraints(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        self.constraints(x, out)
    }
    fn jacobian(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        self.jacobian(x, out)
    }
    fn hessian(&mut self, x: &[f64], weights: &[f64], out: &mut [f64]) -> bool {
        self.hessian(x, weights, out)
    }
}

#[cfg(test)]
mod tests {
    use crate::arithmetic::Op;
    use crate::tape::{Builder, Step::*};
    #[test]
    fn hessian_accumulates_right_children_first_within_a_row() {
        let mut builder = Builder::new(1).unwrap();
        builder
            .expression(&[
                Column(0),
                Function("sqr"),
                Number(1e16),
                Binary(Op::Mul),
                Column(0),
                Function("sqr"),
                Number(-1e16),
                Binary(Op::Mul),
                Binary(Op::Add),
                Column(0),
                Function("sqr"),
                Binary(Op::Add),
            ])
            .unwrap();
        builder.expression(&[Column(0), Function("sqr")]).unwrap();
        let mut graph = builder.finish().unwrap();
        let mut h = [0.];
        assert!(graph.hessian(&[1.], &[1., 2.], &mut h));
        assert_eq!(h, [4.]);
    }
    #[test]
    fn cancellation_across_reduction_blocks() {
        let terms = (0..4097).map(|i| (i % 7, 0.5)).collect::<Vec<_>>();
        let values = [2e16, -2e16, 2., 2., 2., 2., 2.];
        for (n, expected) in [
            (3, 0.),
            (9, 4.),
            (13, 4.),
            (35, 16.),
            (129, 60.),
            (130, 68.),
            (320, 180.),
            (4097, 2226.),
        ] {
            assert_eq!(super::weighted_sum(&values, &terms[..n]), expected);
            let mut edges = terms[..n]
                .iter()
                .map(|&(i, _)| [7, 0, i])
                .collect::<Vec<_>>();
            edges.push([8, 1, 3]);
            let mut grad = [0.; 9];
            grad[..7].copy_from_slice(&values);
            grad[7..].fill(f64::NAN);
            super::propagate(&mut grad, &[0.5, -1.], &edges);
            assert_eq!(grad[7..], [expected, -2.]);
        }
    }
    #[test]
    fn weighted_mixed_repeated_and_linear_rows() {
        let mut b = Builder::new(2).unwrap();
        // x*(x+3*y) and (y-x)^2, plus an affine row.
        b.expression(&[
            Column(0),
            Column(0),
            Column(1),
            Number(3.),
            Binary(Op::Mul),
            Binary(Op::Add),
            Binary(Op::Mul),
        ])
        .unwrap();
        b.expression(&[Column(1), Column(0), Binary(Op::Sub), Function("sqr")])
            .unwrap();
        b.affine(-3., [(0, 1.)]).unwrap();
        let mut t = b.finish().unwrap();
        assert!(t.quadratic());
        let x = [2., 4.];
        let mut rows = [0.; 3];
        let mut h = [0.; 3];
        let mut j = [0.; 5];
        assert!(t.constraints(&x, &mut rows));
        assert_eq!(rows, [28., 4., -1.]);
        assert!(t.jacobian(&x, &mut j));
        assert_eq!(j, [16., 6., -4., 4., 1.]);
        assert_eq!(t.hessian_pattern(), [[0, 0], [1, 0], [1, 1]]);
        assert!(t.hessian(&x, &[2., 3., 1.], &mut h));
        assert_eq!(h, [10., 0., 6.]);
        assert!(t.hessian(&x, &[1., 0., 0.], &mut h));
        assert_eq!(h, [2., 3., 0.]);
        assert!(t.jacobian(&[0., 3.], &mut j));
        assert_eq!(j, [9., 0., -6., 6., 1.]);
        assert!(!t.jacobian(&[0.], &mut j));
        assert!(!t.hessian(&x, &[2.], &mut h));
    }
    #[test]
    fn chained_transcendental_and_varying_power() {
        let mut b = Builder::new(2).unwrap();
        b.expression(&[Column(0), Column(1), Binary(Op::Pow), Function("log")])
            .unwrap();
        let mut t = b.finish().unwrap();
        assert!(!t.quadratic());
        let mut h = [0.; 3];
        let mut j = [0.; 2];
        assert!(t.hessian(&[2., 3.], &[1.], &mut h));
        assert!(t.jacobian(&[2., 3.], &mut j));
        assert!((j[0] - 1.5).abs() < 1e-14);
        assert!((j[1] - 2f64.ln()).abs() < 1e-14);
        for (v, expected) in h.into_iter().zip([-0.75, 0.5, 0.]) {
            assert!((v - expected).abs() < 1e-14);
        }
    }

    #[test]
    fn parametric_update_and_topology_reuse_match_fresh_compilation() {
        let build = |a: f64, b: f64, c: f64, d: f64, e: f64, f: f64, g: f64, p: f64| {
            let mut builder = Builder::new(2).unwrap();
            // Row 0: a * x^p + b * y * exp(c * x) + d
            builder
                .expression(&[
                    Number(a),
                    Column(0),
                    Number(p),
                    Binary(Op::Pow),
                    Binary(Op::Mul),
                    Number(b),
                    Column(1),
                    Binary(Op::Mul),
                    Number(c),
                    Column(0),
                    Binary(Op::Mul),
                    Function("exp"),
                    Binary(Op::Mul),
                    Binary(Op::Add),
                    Number(d),
                    Binary(Op::Add),
                ])
                .unwrap();
            // Row 1: affine e*x + f*y + g
            builder.affine(g, [(0, e), (1, f)]).unwrap();
            builder.finish().unwrap()
        };

        let mut reused = build(1.5, 2.0, 0.3, -1.0, 4.0, -2.5, 0.7, 2.5);
        // Sweep pseudo-random parameters including exact 0.0 flips on coefficients/constants.
        let mut seed = 0x9e37_79b9_7f4a_7c15_u64;
        let mut next = || {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
            ((seed >> 11) as f64) / ((1u64 << 53) as f64) * 4.0 - 2.0
        };
        let mut cases = vec![
            (0.0, 1.2, 0.4, 0.0, 0.0, 3.0, 0.0, 2.5),
            (2.3, 0.0, 0.0, 1.7, 5.1, 0.0, -4.2, 3.25),
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.75),
        ];
        for _ in 0..16 {
            let p = 2.1 + next().abs(); // General non-integer exponent (same ActionShape)
            cases.push((
                next(),
                next(),
                next() * 0.2,
                next(),
                next(),
                next(),
                next(),
                p,
            ));
        }

        for &(a, b, c, d, e, f, g, p) in &cases {
            let mut fresh = build(a, b, c, d, e, f, g, p);
            // Non-zero constant-folded shape changes (e.g. a==0 or e==0) are handled cleanly:
            // when the compiled graph shape matches, Topology is shared and update_from succeeds.
            let same_shape = reused.update_from(&fresh);
            if a != 0. && b != 0. && c != 0. && d != 0. && e != 0. && f != 0. {
                assert!(same_shape, "expected matching topology for nonzero sweep");
                assert!(std::sync::Arc::ptr_eq(&reused.topology, &fresh.topology));
            }
            if !same_shape {
                reused = build(a, b, c, d, e, f, g, p);
            }
            for x in [[1.3, -0.7], [2.4, 3.1], [0.6, 0.0]] {
                let mut c1 = [0.; 2];
                let mut c2 = [0.; 2];
                assert!(reused.constraints(&x, &mut c1));
                assert!(fresh.constraints(&x, &mut c2));
                for (u, v) in c1.iter().zip(&c2) {
                    assert!((u - v).abs() < 1e-14, "constraint mismatch: {u} vs {v}");
                }
                let mut j1 = vec![0.; reused.jacobian_pattern().len()];
                let mut j2 = vec![0.; fresh.jacobian_pattern().len()];
                assert_eq!(reused.jacobian_pattern(), fresh.jacobian_pattern());
                assert!(reused.jacobian(&x, &mut j1));
                assert!(fresh.jacobian(&x, &mut j2));
                for (u, v) in j1.iter().zip(&j2) {
                    assert!((u - v).abs() < 1e-14, "jacobian mismatch: {u} vs {v}");
                }
                let mut h1 = vec![0.; reused.hessian_pattern().len()];
                let mut h2 = vec![0.; fresh.hessian_pattern().len()];
                assert_eq!(reused.hessian_pattern(), fresh.hessian_pattern());
                assert!(reused.hessian(&x, &[1.7, -0.4], &mut h1));
                assert!(fresh.hessian(&x, &[1.7, -0.4], &mut h2));
                for (u, v) in h1.iter().zip(&h2) {
                    assert!((u - v).abs() < 1e-14, "hessian mismatch: {u} vs {v}");
                }
            }
        }

        // Structural mismatch: quadratic exponent 2.0 vs general 2.5 must NOT match.
        let quad = build(1.5, 2.0, 0.3, -1.0, 4.0, -2.5, 0.7, 2.0);
        let general = build(1.5, 2.0, 0.3, -1.0, 4.0, -2.5, 0.7, 2.5);
        assert!(!std::sync::Arc::ptr_eq(&quad.topology, &general.topology));
        let mut target = quad;
        assert!(!target.update_from(&general));

        // Direct in-place coefficient & constant updates (including exact 0.0 flips & non-finite rejection).
        let mut lin = Builder::new(2).unwrap();
        lin.affine(3.0, [(0, 2.0), (1, -5.0)]).unwrap();
        let mut prog = lin.finish().unwrap();
        assert!(!prog.update_term_coefficient(0, f64::INFINITY));
        assert!(!prog.update_term_coefficient(0, f64::NAN));
        assert!(!prog.update_action_constant(2, f64::NEG_INFINITY));
        assert!(prog.update_term_coefficient(0, 0.0));
        assert!(prog.update_term_coefficient(1, 7.25));
        assert!(prog.update_action_constant(2, -1.5));
        let mut out = [0.; 1];
        let mut jac = [0.; 2];
        assert!(prog.constraints(&[10.0, 4.0], &mut out));
        assert!((out[0] - (7.25 * 4.0 - 1.5)).abs() < 1e-14);
        assert!(prog.jacobian(&[10.0, 4.0], &mut jac));
        assert_eq!(jac, [0.0, 7.25]);
    }
}
