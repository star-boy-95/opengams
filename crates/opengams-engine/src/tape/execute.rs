//! Evaluate a scheduled graph. First derivatives propagate forward.
//! An adjoint sweep weights the second partials of each operation by
//! their contribution to the requested linear combination of rows.
use super::{Schedule, compile::Action};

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

pub struct Program {
    n: usize,
    pub(crate) actions: Vec<Action>,
    pub(crate) terms: Vec<(usize, f64)>,
    pub(crate) roots: Vec<usize>,
    schedule: Schedule,
    jac: Vec<[i32; 2]>,
    hess: Vec<[i32; 2]>,
    destinations: Vec<usize>,
    values: Vec<f64>,
    first: Vec<f64>,
    second: Vec<f64>,
    grad: Vec<f64>,
    adj: Vec<f64>,
    cached: bool,
    gradients: bool,
}
impl Program {
    pub(super) fn new(
        n: usize,
        actions: Vec<Action>,
        terms: Vec<(usize, f64)>,
        roots: Vec<usize>,
        mut schedule: Schedule,
    ) -> Self {
        let size = actions.len();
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
        let mut first = vec![0.; 2 * size];
        first.append(&mut schedule.coefficients);
        let mut grad = vec![0.; schedule.slots];
        grad[..n].fill(1.);
        Self {
            n,
            actions,
            terms,
            roots,
            schedule,
            jac,
            hess,
            destinations,
            first,
            second: vec![0.; 3 * size],
            grad,
            adj: vec![0.; size],
            values: vec![0.; size],
            cached: false,
            gradients: false,
        }
    }
    pub fn quadratic(&self) -> bool {
        self.schedule.quadratic
    }
    pub fn jacobian_pattern(&self) -> &[[i32; 2]] {
        &self.jac
    }
    pub fn hessian_pattern(&self) -> &[[i32; 2]] {
        &self.hess
    }
    pub fn rows(&self) -> usize {
        self.roots.len()
    }

    /// Return a nonnegative diagonal lower bound for the Lagrangian
    /// Hessian. For nonnegative sums of affine squares, zero suffices even
    /// when the matrix is rank deficient and not diagonally dominant.
    pub fn convex_curvature(&mut self, x: &[f64], weights: &[f64]) -> Option<Vec<f64>> {
        use super::kernel::Kernel;
        if !self.quadratic() {
            return None;
        }
        let mut h = vec![0.; self.hess.len()];
        if !self.hessian(x, weights, &mut h) || h.iter().any(|v| !v.is_finite()) {
            return None;
        }
        let mut margin = vec![0.; self.n];
        let mut off = false;
        for (&[i, j], &v) in self.hess.iter().zip(&h) {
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
            for group in self.schedule.forward.values() {
                propagate(&mut self.grad, &self.first, group);
            }
            self.gradients = true;
        }
        true
    }
    pub fn constraints(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.roots.len() || !self.prepare(x) {
            return false;
        }
        for (v, &i) in out.iter_mut().zip(&self.roots) {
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
        if out.len() != self.jac.len() || !self.forward(x) {
            return false;
        }
        for (v, &[_, _, slot]) in out.iter_mut().zip(&self.schedule.jacobian) {
            *v = self.grad[slot];
        }
        true
    }
    pub fn hessian(&mut self, x: &[f64], weights: &[f64], out: &mut [f64]) -> bool {
        if out.len() != self.hess.len() || weights.len() != self.roots.len() || !self.forward(x) {
            return false;
        }
        self.adj.fill(0.);
        for (&root, &w) in self.roots.iter().zip(weights) {
            self.adj[root] += w;
        }
        for group in self.schedule.reverse.values().rev() {
            for &[node, coef, child] in group {
                self.adj[child] += self.adj[node] * self.first[coef];
            }
        }
        out.fill(0.);
        for (&[node, d2, a, b, _, _], &slot) in self.schedule.pairs.iter().zip(&self.destinations) {
            out[slot] += self.adj[node] * self.second[d2] * self.grad[a] * self.grad[b];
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
}
