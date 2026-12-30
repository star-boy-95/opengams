//! A sparse proof that no feasible point near the candidate is better.
//!
//! Take the Lagrangian L with all multipliers, those of the bounds too.
//! A feasible point y has f(y) >= L(y), since every multiplier has the
//! sign of its side. The rows and bounds that hold y back add more:
//! an equation h allows any weight w in f(y) >= L(y) + w/2 h(y)^2, and an
//! inequality with the price m still allows w = 2 m / d for all points
//! within the distance d of its limit. If M = H + A'WA is positive
//! definite with a margin, f cannot fall near the candidate by more than
//! half of g'M^-1 g, the Newton decrement. No row has to be called active.
//!
//! Columns that enter L only as linear terms have no curvature anywhere.
//! Shares of equal suppliers move along them without any effect. They get
//! a small curvature that costs less than the floor of the others gives.
//! Idle capital has a price near zero, so its curvature can lie below any
//! fixed margin. Its margin is relative, but must then hold on both sides.
//!
//! M is positive definite exactly if [H A'; A -1/W] has one negative
//! eigenvalue for each row of A and no more. That matrix is sparse.
use super::{Candidate, Face, Primal, Problem, System, TOL, inertia};

/// 1/w of an equation, for rows and columns of unit size.
const SOFT: f64 = 1e-9;

/// The distance d within which prices hold, relative to each column.
const NEAR: f64 = 1e-3;

pub(super) enum Order {
    /// A strict local minimum up to TOL.
    Strict,
    /// The Newton step promises a better point, here before any check.
    Falls(Vec<f64>),
}

struct Tangent {
    /// Positions of the free columns, then of the rows with a weight.
    columns: Vec<Option<usize>>,
    rows: Vec<Option<usize>>,
    norms: Vec<f64>,
    /// Free columns without curvature here and at a point nearby.
    linear: Vec<bool>,
    /// Free columns with some curvature, but less than the floor asks.
    weak: Vec<bool>,
    /// The weight of its bounds on each column, and 1/w of each row.
    diagonal: Vec<f64>,
    free: usize,
}

/// Half of the weight that a price allows, since the error of the
/// factors may double what is left of it.
fn weight(price: f64, slack: f64) -> f64 {
    if price > 0. && slack <= NEAR {
        (price / NEAR).min(1. / SOFT)
    } else {
        0.
    }
}

/// The entries of a sparse matrix that are not zero.
fn entries<'a>(
    at: &'a [[i32; 2]],
    values: &'a [f64],
) -> impl Iterator<Item = (&'a [i32; 2], &'a f64)> {
    at.iter().zip(values).filter(|e| *e.1 != 0.)
}

impl System {
    fn tangent_space(&self, c: &Candidate, at: &Primal, face: &Face) -> Tangent {
        let p = &self.problem;
        // The objective column follows from its own equation.
        let own = self.explicit_objective(at);
        let mut columns = vec![None; c.primal.len()];
        let mut diagonal = Vec::new();
        for (j, &x) in c.primal.iter().enumerate() {
            if face.fixed[j] || own.is_some_and(|(_, k, _)| j == k) {
                continue;
            }
            columns[j] = Some(diagonal.len());
            let s = face.scale[j];
            let side = |z: f64, bound: f64| weight(z * s, (x - bound).abs() / s);
            diagonal.push(side(c.lower_dual[j], p.lower[j]).max(side(c.upper_dual[j], p.upper[j])));
        }
        let free = diagonal.len();
        let mut norms = vec![0f64; at.values.len()];
        for (&[i, j], &v) in p.jacobian.iter().zip(&at.jac) {
            if columns[j as usize].is_some() {
                let i = i as usize;
                norms[i] = norms[i].max((v * face.scale[j as usize]).abs());
            }
        }
        let mut rows = vec![None; norms.len()];
        for (i, &norm) in norms.iter().enumerate() {
            if norm == 0. || own.is_some_and(|(r, _, _)| i == r) {
                continue;
            }
            let w = if face.equal[i] {
                1. / SOFT
            } else {
                weight(c.multipliers[i].abs() * norm, at.values[i].abs() / norm)
            };
            // Below this the row holds nothing back.
            if w > TOL {
                rows[i] = Some(diagonal.len());
                diagonal.push(1. / w);
            }
        }
        Tangent {
            columns,
            rows,
            norms,
            linear: vec![true; free],
            weak: vec![false; free],
            diagonal,
            free,
        }
    }

    /// The sums of the absolute curvature of each free column.
    fn absolute_sums(&self, face: &Face, t: &Tangent, h: &[f64]) -> Vec<f64> {
        let mut sums = vec![0.; t.free];
        for (&[i, j], &v) in entries(&self.problem.hessian, h) {
            let (i, j) = (i as usize, j as usize);
            let v = (v * face.scale[i] * face.scale[j]).abs();
            for k in [Some(i), (i != j).then_some(j)].into_iter().flatten() {
                if let Some(k) = t.columns[k] {
                    sums[k] += v;
                }
            }
        }
        sums
    }

    /// A point some way off, on one side in the columns chosen. From a
    /// bound it goes inward.
    fn aside(&self, x: &[f64], face: &Face, side: f64, chosen: impl Fn(usize) -> bool) -> Vec<f64> {
        let mut y = x.to_vec();
        for (j, d) in super::signs(x.len()).enumerate() {
            if !chosen(j) {
                continue;
            }
            let (lo, up) = (self.problem.lower[j], self.problem.upper[j]);
            let d = side * 10. * NEAR * face.scale[j] * d;
            let inside = lo <= x[j] + d && x[j] + d <= up;
            y[j] += if inside { d } else { -d };
        }
        self.clip(&mut y);
        y
    }

    /// Factor the matrix with its curvature lowered by a floor. The
    /// result is Some only if the lowered M is still positive definite.
    /// A long row collects more rounding than its 1/w allows. Any larger
    /// 1/w or floor is as valid, so a second round takes what it needs.
    fn definite(
        &self,
        at: &Primal,
        face: &Face,
        t: &Tangent,
        h: &[f64],
        floor: f64,
    ) -> Option<inertia::Factors> {
        let size = t.diagonal.len();
        let mut margin = t.diagonal.clone();
        let sums = self.absolute_sums(face, t, h);
        for (k, &sum) in sums.iter().enumerate() {
            margin[k] = match (t.linear[k], t.weak[k]) {
                (true, _) => floor / size as f64,
                (_, true) if sum > 0. => floor.min(0.1 * sum),
                _ => floor,
            };
        }
        for _ in 0..2 {
            let f = self.factor(at, face, t, h, &margin)?;
            if f.negative != size - t.free {
                return None;
            }
            // Half of each margin is left for the proof.
            if f.error.iter().zip(&margin).all(|(e, m)| *e <= 0.5 * m) {
                return Some(f);
            }
            for (m, e) in margin.iter_mut().zip(&f.error) {
                *m = m.max(4. * e);
            }
            let mut linear = margin.iter().zip(&t.linear);
            if linear.any(|(m, linear)| *linear && *m > floor) {
                return None;
            }
        }
        None
    }

    fn factor(
        &self,
        at: &Primal,
        face: &Face,
        t: &Tangent,
        h: &[f64],
        margin: &[f64],
    ) -> Option<inertia::Factors> {
        let position = |j: i32| Some((t.columns[j as usize]?, face.scale[j as usize]));
        let hessian = entries(&self.problem.hessian, h).filter_map(|(&[i, j], &v)| {
            let ((a, s), (b, u)) = (position(i)?, position(j)?);
            Some((a, b, v * s * u))
        });
        let jacobian = self.problem.jacobian.iter().zip(&at.jac);
        let jacobian = jacobian.filter_map(|(&[i, j], &v)| {
            let (r, (b, s)) = (t.rows[i as usize]?, position(j)?);
            (v != 0.).then(|| (r, b, v * s / t.norms[i as usize]))
        });
        let diagonal = t.diagonal.iter().zip(margin).enumerate();
        let diagonal = diagonal.map(|(i, (&v, &m))| match t.linear.get(i) {
            Some(true) => (i, i, v + m),
            Some(false) => (i, i, v - m),
            None => (i, i, -m),
        });
        let entries = hessian.chain(jacobian).chain(diagonal);
        inertia::factor(t.diagonal.len(), entries, || self.remaining() == 0.)
    }

    /// None only means that this proof does not apply.
    pub(super) fn second_order(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
    ) -> Option<Order> {
        let x = &c.primal;
        let (objective, sign) = self.problem.objective?;
        // A multiplier of the wrong side, or one that costs something at
        // a distance from its bound, belongs to no such lower bound.
        for (i, &m) in c.multipliers.iter().enumerate() {
            let sides = (self.problem.row_lower[i], self.problem.row_upper[i]);
            if !m.is_finite()
                || sides.0.is_infinite() && m < 0.
                || sides.1.is_infinite() && m > 0.
                || !face.equal[i] && (m * at.values[i]).abs() > TOL
            {
                return None;
            }
        }
        let mut t = self.tangent_space(c, at, face);
        if t.free == 0 {
            return None;
        }
        // The bound holds for any price of the right sign. A row that
        // holds nothing back gets none, and brings no curvature.
        let own = self.explicit_objective(at).map(|(i, _, _)| i);
        let mut prices = c.multipliers.clone();
        // Dependent equations can have prices of any size, which hide the
        // slope of the objective. Linear ones get theirs from the matrix.
        let rows = p.rows.iter().filter(|r| r.sense != "n");
        let fresh = rows.zip(&t.rows).zip(&face.equal);
        let fresh = fresh
            .map(|((r, k), &equal)| equal && k.is_some() && r.affine.is_some())
            .collect::<Vec<_>>();
        for (i, m) in prices.iter_mut().enumerate() {
            if t.rows[i].is_none() && !face.equal[i] && own != Some(i) || fresh[i] {
                *m = 0.;
            }
        }
        let mut gradient = vec![0.; x.len()];
        gradient[objective] = sign;
        for (j, &v) in x.iter().enumerate() {
            let (lo, up) = (c.lower_dual[j], c.upper_dual[j]);
            let cost = |z: f64, bound: f64| if z == 0. { 0. } else { z * (v - bound).abs() };
            let gap = cost(lo, self.problem.lower[j]).max(cost(up, self.problem.upper[j]));
            if !(lo >= 0. && up >= 0. && gap <= TOL) {
                return None;
            }
            gradient[j] += up - lo;
        }
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            gradient[j as usize] += prices[i as usize] * v;
        }
        // The price of the objective equation is one, up to rounding.
        if own.is_some() && gradient[objective].abs() > TOL {
            return None;
        }

        let h = self.hessian(x, &prices).ok()?;
        // A function like the fourth power has no curvature at zero, but
        // some at any other point.
        let other = self.hessian(&self.aside(x, face, 1., |_| true), &prices);
        let sums = self.absolute_sums(face, &t, &h);
        let others = self.absolute_sums(face, &t, &other.ok()?);
        // The floor of the dense check, for a matrix of this size.
        let norm = sums.iter().copied().fold(0., f64::max);
        let floor = (2. * TOL).max(f64::EPSILON * t.diagonal.len() as f64 * norm);
        for (k, (a, b)) in sums.iter().zip(&others).enumerate() {
            t.linear[k] = *a == 0. && *b == 0.;
            t.weak[k] = !t.linear[k] && *a <= 4. * floor;
        }
        let factors = self.definite(at, face, &t, &h, floor)?;

        // One Newton step in the scaled columns.
        let mut slope = vec![0.; t.diagonal.len()];
        for (j, position) in t.columns.iter().enumerate() {
            if let Some(k) = *position {
                slope[k] = gradient[j] * face.scale[j];
            }
        }
        let first = factors.solve(slope.iter().map(|g| -g).collect());
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            let (i, j) = (i as usize, j as usize);
            if let (true, Some(row), Some(k)) = (fresh[i], t.rows[i], t.columns[j]) {
                slope[k] += first[row] * v * face.scale[j] / t.norms[i];
            }
        }
        let step = factors.solve(slope.iter().map(|g| -g).collect());
        // The lowered matrix gives the larger decrement of the two.
        let decrement = -0.5 * step.iter().zip(&slope).map(|(d, g)| d * g).sum::<f64>();
        let beside = |length: f64| {
            let mut y = x.clone();
            for (j, position) in t.columns.iter().enumerate() {
                if let Some(k) = *position {
                    y[j] += length * step[k] * face.scale[j];
                }
            }
            y
        };
        if decrement.is_nan() {
            return None;
        }
        if decrement > TOL {
            return Some(Order::Falls(beside(1.)));
        }
        // Curvature at a single point can hide a nearby inflection. Four
        // Newton lengths away it must still be positive.
        let mut y = beside(4.);
        self.clip(&mut y);
        let h = self.hessian(&y, &prices).ok()?;
        self.definite(at, face, &t, &h, 2. * SOFT)?;
        // So must it on both sides of the columns with little of it.
        if t.weak.contains(&true) {
            let weak = |j: usize| t.columns[j].is_some_and(|k| t.weak[k]);
            for side in [1., -1.] {
                let h = self.hessian(&self.aside(x, face, side, weak), &prices);
                self.definite(at, face, &t, &h.ok()?, floor)?;
            }
        }
        Some(Order::Strict)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    fn solve(source: &str) -> serde_json::Value {
        let source = format!("option nlp=ipopt; {source}");
        let options = Default::default();
        run(&Job { source, options })["solves"][0].clone()
    }

    fn native() -> bool {
        opengams_native::precise::available() && opengams_native::nonlinear::available()
    }

    #[test]
    fn large_prices_of_dependent_balances_do_not_hide_the_slope() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let cells = "s0.s0 5009.75, s0.s1 2.25881e+06, s0.s2 1.71852e+07,
                s0.s3 6.33489e+06, s0.s4 111.369, s1.s0 2.12641e+07,
                s1.s2 3529.97, s1.s3 91.8933, s1.s4 22243.2,
                s2.s0 3.86005e+06, s2.s2 6.14532e+07, s2.s3 1.20833e+07,
                s2.s4 721863, s3.s1 1.89296e+07, s3.s2 205.39,
                s3.s3 5.97594e+06, s3.s4 4.82058e+06, s4.s0 107780,
                s4.s2 3992.44, s4.s3 5.48406e+06";
        // The value of a linear system. IPOPT stops at 0.0152.
        let (status, z) = crate::nonlinear::tests::balanced(4, cells, "sqr(x(i,j)/t(i,j)-1)", "");
        assert_eq!(status, 2);
        assert!((z - 0.0008169469961).abs() < 1e-8, "{z}");
    }

    #[test]
    fn a_growth_model_with_equal_investments_is_confirmed_at_once() {
        if !native() {
            return;
        }
        // The split of the investment into i and j has no effect, and the
        // budget meets the consumption of all years.
        let result = solve(
            "set t/1*150/; positive variables c(t),k(t),i(t),j(t); variable u;
             equations o,b(t),g(t),s; k.lo(t)=1; k.fx('1')=100; c.lo(t)=0.1;
             c.l(t)=10; k.l(t)=100; i.l(t)=5;
             o.. u=e=sum(t,0.96**ord(t)*log(c(t)));
             b(t).. c(t)+i(t)+j(t)=l=8*k(t)**0.3; g(t+1).. k(t+1)=l=0.95*k(t)+i(t)+j(t);
             s.. sum(t,c(t))=l=3400;
             model m/all/; option reslim=20; solve m using nlp max u;",
        );
        assert_eq!(result["model_status"], 2, "{result}");
        assert_eq!(result["solve_status"], 1);
    }

    #[test]
    fn a_long_row_does_not_hide_a_saddle() {
        if !native() {
            return;
        }
        // At the start every slope is zero. Without the last term this is
        // the minimum. With it, x1 = -x2 leads down.
        for (term, saddle) in [("0", false), ("0.6*x('1')*x('2')*2", true)] {
            let result = solve(&format!(
                "set i/1*300/; variables x(i),z; equations o,b; x.lo(i)=-1; x.up(i)=1;
                 o.. z=e=sum(i,sqr(x(i))/2+power(x(i),4))+{term}; b.. sum(i,x(i))=e=0;
                 model m/all/; option reslim=20; solve m using nlp min z;"
            ));
            let confirmed = result["model_status"] == 2;
            let objective = result["objective"].as_f64().unwrap();
            assert!(confirmed || saddle, "{result}");
            assert!(!confirmed || (objective < -1e-3) == saddle, "{result}");
        }
    }
}
