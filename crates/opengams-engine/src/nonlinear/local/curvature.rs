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
use super::{Candidate, Face, Primal, System, TOL, inertia};

/// 1/w of an equation, for rows and columns of unit size.
const SOFT: f64 = 1e-9;

/// The distance d within which prices hold, relative to each column.
const NEAR: f64 = 1e-3;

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
    fn tangent_space(&self, c: &Candidate, prices: &[f64], at: &Primal, face: &Face) -> Tangent {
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
                weight(prices[i].abs() * norm, at.values[i].abs() / norm)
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
            let f = self.factor_tangent(at, face, t, h, &margin)?;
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

    fn factor_tangent(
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
        self.factor(t.diagonal.len(), entries)
    }

    /// An equation that bends in a linear column holds the others back only
    /// here, not along that column: with `t =e= v*w` and `w =e= sqr(v)` the
    /// level of t can follow v at no cost. It has no price, or the column would
    /// have curvature. Without its weight the proof has to hold as well.
    fn release_bent(&mut self, x: &[f64], at: &Primal, face: &Face, t: &mut Tangent) -> Option<()> {
        if !t.linear.contains(&true) {
            return Some(());
        }
        let mut other = vec![0.; at.jac.len()];
        let y = self.aside(x, face, 1., |_| true);
        if !self.graph.jacobian(&y, &mut other) {
            return None;
        }
        let entries = self.problem.jacobian.iter().zip(at.jac.iter().zip(&other));
        for (&[i, j], (a, b)) in entries {
            let free = t.columns[j as usize].is_some_and(|k| t.linear[k]);
            if let Some(row) = t.rows[i as usize]
                && free
                && (a - b).abs() > 1e-12 * a.abs().max(b.abs())
            {
                t.diagonal[row] = 1. / SOFT;
            }
        }
        Some(())
    }

    /// Whether the candidate is a strict local minimum up to TOL. False
    /// only means that this proof does not apply.
    pub(super) fn is_strict(&mut self, c: &Candidate, at: &Primal, face: &Face) -> bool {
        self.strict(c, at, face).unwrap_or(false)
    }

    fn strict(&mut self, c: &Candidate, at: &Primal, face: &Face) -> Option<bool> {
        let x = &c.primal;
        let (objective, sign) = self.problem.objective?;
        // The bound below holds for any prices of the right sign, so also
        // for 0 instead of one of the wrong side. A solver leaves -1e-15 at
        // a row that is far from its limit. What the slopes then miss counts
        // in the decrement. A price that costs something at a distance from
        // its limit belongs to no such bound.
        let mut prices = c.multipliers.clone();
        for (i, m) in prices.iter_mut().enumerate() {
            let sides = (self.problem.row_lower[i], self.problem.row_upper[i]);
            if !m.is_finite() {
                return Some(false);
            }
            if sides.0.is_infinite() && *m < 0. || sides.1.is_infinite() && *m > 0. {
                *m = 0.;
            }
            if !face.equal[i] && (*m * at.values[i]).abs() > TOL {
                return Some(false);
            }
        }
        let mut t = self.tangent_space(c, &prices, at, face);
        if t.free == 0 {
            return None;
        }
        // A row that holds nothing back gets no price, and brings no
        // curvature.
        let own = self.explicit_objective(at).map(|(i, _, _)| i);
        for (i, m) in prices.iter_mut().enumerate() {
            if t.rows[i].is_none() && !face.equal[i] && own != Some(i) {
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
                return Some(false);
            }
            gradient[j] += up - lo;
        }
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            gradient[j as usize] += prices[i as usize] * v;
        }
        // The price of the objective equation is one, up to rounding.
        if own.is_some() && gradient[objective].abs() > TOL {
            return Some(false);
        }

        // Only a fixed column stays where it is. One that a price holds at
        // its bound can move here, so its curvature counts.
        let h = self.hessian(x, &prices, &face.fixed).ok()?;
        // A function like the fourth power has no curvature at zero, but
        // some at any other point.
        let other = self.hessian(&self.aside(x, face, 1., |_| true), &prices, &face.fixed);
        let sums = self.absolute_sums(face, &t, &h);
        let others = self.absolute_sums(face, &t, &other.ok()?);
        // The floor of the dense check, for a matrix of this size.
        let norm = sums.iter().copied().fold(0., f64::max);
        let floor = (2. * TOL).max(f64::EPSILON * t.diagonal.len() as f64 * norm);
        for (k, (a, b)) in sums.iter().zip(&others).enumerate() {
            t.linear[k] = *a == 0. && *b == 0.;
            t.weak[k] = !t.linear[k] && *a <= 4. * floor;
        }
        self.release_bent(x, at, face, &mut t)?;
        let factors = self.definite(at, face, &t, &h, floor)?;

        // One Newton step in the scaled columns.
        let mut slope = vec![0.; t.diagonal.len()];
        for (j, position) in t.columns.iter().enumerate() {
            if let Some(k) = *position {
                slope[k] = gradient[j] * face.scale[j];
            }
        }
        let step = factors.solve(slope.iter().map(|g| -g).collect());
        // The lowered matrix gives the larger decrement of the two.
        let decrement = -0.5 * step.iter().zip(&slope).map(|(d, g)| d * g).sum::<f64>();
        if decrement.is_nan() || decrement > TOL {
            return Some(false);
        }
        // Curvature at a single point can hide a nearby inflection. Four
        // Newton lengths away it must still be positive.
        let mut y = x.clone();
        for (j, position) in t.columns.iter().enumerate() {
            if let Some(k) = *position {
                y[j] += 4. * step[k] * face.scale[j];
            }
        }
        self.clip(&mut y);
        let h = self.hessian(&y, &prices, &face.fixed).ok()?;
        if self.definite(at, face, &t, &h, 2. * SOFT).is_none() {
            return Some(false);
        }
        // So must it on both sides of the columns with little of it.
        if t.weak.contains(&true) {
            let weak = |j: usize| t.columns[j].is_some_and(|k| t.weak[k]);
            for side in [1., -1.] {
                let h = self.hessian(&self.aside(x, face, side, weak), &prices, &face.fixed);
                self.definite(at, face, &t, &h.ok()?, floor)?;
            }
        }
        Some(true)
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
    fn a_stock_above_its_requirement_does_not_need_the_dense_search() {
        if !native() {
            return;
        }
        // IPOPT serves one solve at a time, so beside other tests most of the
        // time here could be waiting. A process of its own has no others.
        const ALONE: &str = "OPENGAMS_TEST_ALONE";
        if std::env::var_os(ALONE).is_none() {
            let name = std::thread::current().name().unwrap().to_owned();
            let mut test = std::process::Command::new(std::env::current_exe().unwrap());
            let run = test.args(["--exact", &name]).env(ALONE, "1").output();
            let run = run.unwrap();
            let said = String::from_utf8_lossy(&run.stdout);
            assert!(run.status.success() && said.contains("1 passed"), "{said}");
            return;
        }
        // No stock has a price. The dense search follows each of them alone
        // and took 20 seconds for 100 years.
        for limit in ["", "s.up(t)=1e6;"] {
            let started = std::time::Instant::now();
            let result = solve(&format!(
                "set t/1*100/; positive variables c(t),k(t),s(t); variable u;
                 equations o,b(t),h(t); c.lo(t)=1e-6; k.lo(t)=1e-6; k.fx('1')=3;
                 c.l(t)=1; k.l(t)=3; s.l(t)=5; {limit}
                 o.. u=e=sum(t,0.98**ord(t)*log(c(t)));
                 b(t).. k(t+1)=l=1.03*k(t)**0.9-c(t)+1; h(t).. s(t)=g=0.1*c(t);
                 model m/all/; option reslim=40; solve m using nlp max u;"
            ));
            assert_eq!(result["model_status"], 2, "{result}");
            assert!(started.elapsed().as_secs() < 10, "{limit}");
        }
    }

    /// Whether the sparse proof accepts x = y = u = 0, where only x has a
    /// price, for the minimum of 0.001*x + y*y/2 + sum(u*u) + the term.
    fn accepts_the_origin(term: &str) -> bool {
        use super::super::super::{Candidate, System};
        let job = Job {
            source: format!(
                "set i/1*60/; variables u(i),x,y,z; equation o; x.lo=0; x.up=1;
                 o.. z=e=0.001*x+sqr(y)/2+sum(i,sqr(u(i)))+{term}; model p/all/;"
            ),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let stmt = crate::ast::Solve {
            name: "p".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        let (p, _) = crate::generate::generate(&rt, &stmt).unwrap();
        let n = p.cols.len();
        let mut system = System::new(&p, &stmt).unwrap();
        system.limit.seconds = 20.;
        let lower_dual = p.cols.iter().map(|v| if v.lo == 0. { 0.001 } else { 0. });
        let c = Candidate {
            status: 0,
            primal: vec![0.; n],
            lower_dual: lower_dual.collect(),
            upper_dual: vec![0.; n],
            multipliers: vec![-1.],
            iterations: 1,
            regularization: 0.,
        };
        let at = system.primal(&p, &c.primal).unwrap();
        let face = system.face(&c, &at);
        assert!(face.pinned.contains(&true) && !face.fixed.contains(&true));
        system.is_strict(&c, &at, &face)
    }

    #[test]
    fn a_column_that_a_price_holds_keeps_its_curvature() {
        if !native() {
            return;
        }
        // The price holds x only as long as y is below 0.001/c. With c = 3
        // the point x = 0.1, y = 0.3 is already better by 0.04.
        assert!(accepts_the_origin("0"));
        assert!(accepts_the_origin("0.01*x*y"));
        assert!(!accepts_the_origin("(-3)*x*y"));
        assert!(!accepts_the_origin("(-3)*sqr(x)"));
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
