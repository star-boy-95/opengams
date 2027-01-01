//! Tables to be balanced: a separable convex objective in one explicit
//! row, all other rows linear. Balances depend on each other, so their
//! prices are open up to a constant. IPOPT can return prices of 1e12. Added
//! to those, the slopes of the objective are rounded away and any feasible
//! point looks stationary. Find own prices, which stay small, and use them
//! to prove the point of the solver, or a better one, or nothing.
mod dual;
mod twice;

use super::{Candidate, Claim, Problem, Solution, Solve, System, TOL, quadratic, solution};
use crate::clock::Instant;
use dual::{Model, ROWS, Rows};
use std::time::Duration;
use twice::Twice;

/// A share of the objective, as in the tolerance given to IPOPT.
const SHARE: f64 = 1e-9;

pub(super) struct Table {
    objective: usize,
    sign: f64,
    /// The row of the objective among those of the solver.
    home: usize,
    /// Position of each linear row among those of the solver.
    places: Vec<usize>,
    rows: Rows,
    /// Bounds of the columns, then of one slack for each inequality.
    lower: Vec<f64>,
    upper: Vec<f64>,
}

pub(super) enum Verdict {
    /// No point is better by more than the tolerance.
    Proven,
    /// No point nearby is.
    Local,
    Better(Candidate, Vec<f64>),
    /// Another point is better, but does not stand as written.
    Refuted,
    /// The search found no proof.
    Open,
}

/// Slope and curvature of the objective, minimized.
struct Local {
    gradient: Vec<f64>,
    curvature: Vec<f64>,
}

struct Proof {
    x: Vec<f64>,
    y: Vec<Twice>,
    rest: f64,
}

/// How far a point can be from the optimum.
struct Distance {
    /// What it can gain at most.
    gap: f64,
    /// What it gains or loses since its rows hold up to a residual only.
    rest: f64,
    allowed: f64,
}
impl Distance {
    fn holds(&self) -> bool {
        self.gap <= self.allowed && self.rest <= self.allowed
    }
}

impl Table {
    pub fn new(p: &Problem, system: &System) -> Option<Self> {
        let (objective, sign) = system.problem.objective?;
        let n = p.cols.len();
        let mut home = None;
        let mut places = Vec::new();
        let mut columns = vec![Vec::new(); n];
        let mut rhs = Vec::new();
        let mut lower = system.problem.lower.clone();
        let mut upper = system.problem.upper.clone();
        if lower[objective].is_finite() || upper[objective].is_finite() {
            return None;
        }
        for (i, r) in p.rows.iter().filter(|r| r.sense != "n").enumerate() {
            let Some(a) = &r.affine else {
                if home.replace(i).is_some() || r.sense != "e" {
                    return None;
                }
                continue;
            };
            let k = rhs.len();
            if k == ROWS || a.terms.contains_key(&objective) {
                return None;
            }
            for (j, c) in a.ordered() {
                columns[j].push((k, c));
            }
            if r.sense != "e" {
                columns.push(vec![(k, if r.sense == "l" { 1. } else { -1. })]);
                lower.push(0.);
                upper.push(f64::INFINITY);
            }
            places.push(i);
            rhs.push(-a.constant);
        }
        let hessian = &system.problem.hessian;
        (hessian
            .iter()
            .all(|&[i, j]| i == j && i as usize != objective))
        .then_some(())?;
        Some(Self {
            objective,
            sign,
            home: home?,
            places,
            rows: Rows { columns, rhs },
            lower,
            upper,
        })
    }

    /// None where the objective is undefined or not convex.
    fn local(&self, system: &mut System, x: &[f64]) -> Option<Local> {
        let n = system.problem.lower.len();
        let mut jac = vec![0.; system.problem.jacobian.len()];
        if !system.graph.jacobian(&x[..n], &mut jac) {
            return None;
        }
        let own = || {
            let entries = system.problem.jacobian.iter().zip(&jac);
            entries
                .filter(|(e, _)| e[0] as usize == self.home)
                .map(|(e, &g)| (e[1] as usize, g))
        };
        let unit = own().find(|e| e.0 == self.objective)?.1;
        let mut gradient = vec![0.; x.len()];
        for (j, g) in own().filter(|e| e.0 != self.objective) {
            gradient[j] = -self.sign * g / unit;
        }
        let mut weights = vec![0.; system.graph.rows()];
        weights[self.home] = -self.sign / unit;
        let mut h = vec![0.; system.problem.hessian.len()];
        if !system.graph.hessian(&x[..n], &weights, &mut h) {
            return None;
        }
        let mut curvature = vec![0.; x.len()];
        for (&[j, _], h) in system.problem.hessian.iter().zip(h) {
            curvature[j as usize] += h;
        }
        let sound = curvature.iter().all(|h| (0. ..f64::INFINITY).contains(h))
            && gradient.iter().all(|g| g.is_finite());
        sound.then_some(Local {
            gradient,
            curvature,
        })
    }

    /// Give the slacks what the rows leave them.
    fn complete(&self, x: &[f64]) -> Vec<f64> {
        let mut all = x.to_vec();
        for (j, x) in all.iter_mut().enumerate() {
            *x = x.max(self.lower[j]).min(self.upper[j]);
        }
        all[self.objective] = 0.;
        let mut left = self.rows.rhs.clone();
        for (terms, x) in self.rows.columns.iter().zip(&all) {
            for &(i, c) in terms {
                left[i] -= c * x;
            }
        }
        for terms in &self.rows.columns[x.len()..] {
            let (i, c) = terms[0];
            all.push((left[i] * c).max(0.));
        }
        all
    }

    fn search(&self, system: &mut System, start: &[f64], until: Instant) -> Option<Proof> {
        let exact = system.graph.quadratic();
        let mut x = self.complete(start);
        for _ in 0..50 {
            let at = self.local(system, &x)?;
            let least = at.curvature.iter().copied().filter(|&h| h > 0.);
            let soft = 1e-6 * least.fold(f64::INFINITY, f64::min);
            if !soft.is_finite() {
                return None;
            }
            // A column without curvature is held a little where it is.
            let curvature = at.curvature.iter().map(|&h| h.max(soft));
            let curvature = curvature.collect::<Vec<_>>();
            let (mut lower, mut upper) = (self.lower.clone(), self.upper.clone());
            if !exact {
                for (j, &x) in x.iter().enumerate().filter(|&(j, _)| at.curvature[j] > 0.) {
                    let near = x.abs().max(1e-6);
                    lower[j] = lower[j].max(x - 0.9 * near);
                    upper[j] = upper[j].min(x + 9. * near);
                }
            }
            let mut y = vec![Twice::default(); self.rows.rhs.len()];
            let next = Model {
                rows: &self.rows,
                center: &x,
                gradient: &at.gradient,
                curvature: &curvature,
                lower: &lower,
                upper: &upper,
            }
            .solve(&mut y, until)?;
            let done = self.local(system, &next)?;
            let rest = self.rest(&next, &y);
            let proof = Proof { x: next, y, rest };
            let (gap, size) = self.gap(&done, &proof.x, &proof.y);
            if gap <= 1e-12 * size.min(1.) || gap <= 1e-14 * size {
                return Some(proof);
            }
            let moved = |(a, b): (&f64, &f64)| (a - b).abs() > 1e-14 * a.abs().max(b.abs());
            let still = !x.iter().zip(&proof.x).any(moved);
            x.clone_from(&proof.x);
            if still {
                return Some(proof);
            }
        }
        None
    }

    /// The residuals of the rows at their prices. A row can hold to all
    /// digits of its large cells and still move more than a small cell
    /// that joins two blocks, whose prices differ. A residual that only
    /// comes from rounding cancels: each cell counts by its own slope.
    fn rest(&self, x: &[f64], y: &[Twice]) -> f64 {
        let x = x.iter().map(|&x| x.into()).collect::<Vec<_>>();
        let left = self.rows.residual(&x);
        let cost = left.iter().zip(y).map(|(&r, &y)| r * y);
        cost.fold(Twice::default(), |s, v| s + v).high.abs()
    }

    /// What a point can gain at most in the model of second order, with y
    /// as prices, and the size of the objective. See `rest` for the rows.
    fn gap(&self, at: &Local, x: &[f64], y: &[Twice]) -> (f64, f64) {
        let (mut gap, mut size) = (0., 0.);
        for (j, &x) in x.iter().enumerate() {
            let slope = self.rows.slope(j, at.gradient[j], y).high;
            size += (at.gradient[j] * x).abs();
            if slope == 0. {
                continue;
            }
            let bound = if slope > 0. {
                x - self.lower[j]
            } else {
                self.upper[j] - x
            };
            let reach = bound.max(0.).min(1e3 * x.abs().max(1.));
            let slope = slope.abs();
            let h = at.curvature[j];
            gap += if slope < h * reach {
                0.5 * slope * (slope / h)
            } else {
                slope * reach - 0.5 * h * reach * reach
            };
        }
        (gap, size)
    }

    /// Curvature at a point says nothing about its surroundings: power(x,3)
    /// has none at zero, and no minimum there. A nonlinear column needs some
    /// on both sides as well. Squares have the same everywhere.
    fn is_steady(&self, system: &mut System, x: &[f64], at: &Local) -> bool {
        if system.graph.quadratic() {
            return true;
        }
        let hessian = &system.problem.hessian;
        let nonlinear = hessian.iter().map(|e| e[0] as usize).collect::<Vec<_>>();
        let bends = |at: Local| nonlinear.iter().all(|&j| at.curvature[j] > 0.);
        // Near zero a logarithm permits only a step of its own size.
        let wide: fn(f64) -> f64 = |x| 1e-2 * x.abs().max(1.);
        let narrow: fn(f64) -> f64 = |x| 0.5 * x.abs();
        nonlinear.iter().all(|&j| at.curvature[j] > 0.)
            && [1., -1.].into_iter().all(|side| {
                for step in [wide, narrow] {
                    let mut y = x.to_vec();
                    for &j in &nonlinear {
                        let to = x[j] + side * step(x[j]);
                        y[j] = to.max(self.lower[j]).min(self.upper[j]);
                    }
                    if system.residuals(&y[..system.problem.lower.len()]).is_ok() {
                        return self.local(system, &y).is_some_and(bends);
                    }
                }
                false
            })
    }

    fn tested(&self, system: &mut System, x: &[f64], y: &[Twice]) -> Option<Distance> {
        let at = self.local(system, x)?;
        if !self.is_steady(system, x, &at) {
            return None;
        }
        let (gap, size) = self.gap(&at, x, y);
        let mut origin = x[..system.problem.lower.len()].to_vec();
        origin[self.objective] = 0.;
        let value = system.residuals(&origin).ok()?[self.home].abs();
        Some(Distance {
            gap,
            rest: self.rest(x, y),
            allowed: TOL.max(SHARE * size.min(value)),
        })
    }

    fn proof(&self, system: &mut System, starts: &[&[f64]]) -> Option<Proof> {
        // A claim is checked even at the end of the time.
        let until = Instant::now() + Duration::from_secs_f64(system.remaining().clamp(1., 1e6));
        let n = system.problem.lower.len();
        starts
            .iter()
            .filter(|x| x.len() == n)
            .filter(|x| x.iter().all(|v| v.is_finite()))
            .find_map(|x| self.search(system, x, until))
    }

    fn better(
        &self,
        p: &Problem,
        system: &mut System,
        proof: &Proof,
    ) -> Option<(Candidate, Vec<f64>)> {
        let distance = self.tested(system, &proof.x, &proof.y)?;
        if !distance.holds() {
            return None;
        }
        let allowed = distance.allowed;
        let c = self.candidate(system, proof)?;
        let check = system.inspect(p, &c.primal).ok()??;
        // The value itself must be able to show a difference of this size.
        let sound = crate::generate::residual::ulp(c.primal[self.objective]) <= allowed
            && check.collected
            && check.written.ok()?
            && system.leak(&c).ok()? <= system.allowed_leak(&c)
            && self.is_unchanged(p, system, &c, &check.at, allowed);
        sound.then_some((c, check.at.levels))
    }

    /// Whether the solver saw the model as written, up to what the proof
    /// permits for the objective.
    fn is_unchanged(
        &self,
        p: &Problem,
        system: &mut System,
        c: &Candidate,
        at: &super::Primal,
        allowed: f64,
    ) -> bool {
        let mut tolerances = at.tolerances.clone();
        tolerances[self.home] = tolerances[self.home].max(allowed);
        let (claim, left) = (Claim::Minimum(&tolerances), system.remaining());
        quadratic::unchanged_within(p, &mut system.graph, &c.primal, claim, left) == Some(true)
    }

    /// The optimum, for a search that ended without one.
    pub fn minimum(
        &self,
        p: &Problem,
        system: &mut System,
        starts: &[&[f64]],
    ) -> Option<(Candidate, Vec<f64>)> {
        if system.remaining() == 0. || system.iterations >= system.limit.iterations {
            return None;
        }
        let proof = self.proof(system, starts)?;
        self.better(p, system, &proof)
    }

    pub fn verdict(
        &self,
        p: &Problem,
        system: &mut System,
        c: &Candidate,
        at: &super::Primal,
    ) -> Verdict {
        let given = self.complete(&c.primal);
        // The prices of the solver are as good, if they close the gap.
        let y = self.places.iter().map(|&i| c.multipliers[i].into());
        let y = y.collect::<Vec<_>>();
        if !system.graph.quadratic()
            && let Some(distance) = self.tested(system, &given, &y)
            && distance.holds()
        {
            return Verdict::Local;
        }
        let Some(proof) = self.proof(system, &[&c.primal]) else {
            return Verdict::Open;
        };
        match self.tested(system, &given, &proof.y) {
            Some(d) if d.holds() && proof.rest <= d.allowed => {
                // Only squares are known everywhere. Anything else still
                // has to pass the restarts nearby.
                if !system.graph.quadratic() {
                    return Verdict::Local;
                }
                if self.is_unchanged(p, system, c, at, d.allowed) {
                    return Verdict::Proven;
                }
                Verdict::Open
            }
            tested => match self.better(p, system, &proof) {
                Some((c, levels)) => Verdict::Better(c, levels),
                None if tested.is_some_and(|d| d.gap > d.allowed) => Verdict::Refuted,
                None => Verdict::Open,
            },
        }
    }

    fn candidate(&self, system: &mut System, proof: &Proof) -> Option<Candidate> {
        let n = system.problem.lower.len();
        let at = self.local(system, &proof.x)?;
        let mut primal = proof.x[..n].to_vec();
        primal[self.objective] = 0.;
        let mut jac = vec![0.; system.problem.jacobian.len()];
        system.graph.jacobian(&primal, &mut jac).then_some(())?;
        let own = |(e, _): &(&[i32; 2], &f64)| *e == &[self.home as i32, self.objective as i32];
        let unit = *system.problem.jacobian.iter().zip(&jac).find(own)?.1;
        primal[self.objective] = -system.residuals(&primal).ok()?[self.home] / unit;
        let mut c = Candidate {
            status: 0,
            primal,
            lower_dual: vec![0.; n],
            upper_dual: vec![0.; n],
            multipliers: vec![0.; system.graph.rows()],
            iterations: 0,
            regularization: 0.,
        };
        c.multipliers[self.home] = -self.sign / unit;
        for (&i, y) in self.places.iter().zip(&proof.y) {
            c.multipliers[i] = y.high;
        }
        for j in (0..n).filter(|&j| j != self.objective) {
            let slope = self.rows.slope(j, at.gradient[j], &proof.y).high;
            if c.primal[j] <= self.lower[j] {
                c.lower_dual[j] = slope.max(0.);
            } else if c.primal[j] >= self.upper[j] {
                c.upper_dual[j] = (-slope).max(0.);
            }
        }
        Some(c)
    }
}

/// The slope of the Lagrangian in each column. The prices of dependent
/// rows can be so large that a plain sum would lose the objective.
pub(super) fn slopes(
    problem: &super::ipopt::Problem,
    c: &Candidate,
    jac: &[f64],
    objective: usize,
    sign: f64,
) -> Vec<f64> {
    let mut sum = vec![Twice::default(); c.primal.len()];
    sum[objective] = sign.into();
    for (&[i, j], &v) in problem.jacobian.iter().zip(jac) {
        let term = Twice::from(c.multipliers[i as usize]) * v.into();
        sum[j as usize] = sum[j as usize] + term;
    }
    let duals = c.upper_dual.iter().zip(&c.lower_dual);
    let whole = sum.into_iter().zip(duals);
    whole
        .map(|(s, (&up, &lo))| (s + up.into() - lo.into()).high)
        .collect()
}

impl System {
    /// Whether the solver could see the slopes beside its own prices.
    pub(super) fn sees_slopes(&self, c: &Candidate, at: &super::Primal) -> bool {
        let Some((objective, sign)) = self.problem.objective else {
            return true;
        };
        let mut plain = vec![0.; c.primal.len()];
        let mut size = 0.;
        plain[objective] = sign;
        for (&[i, j], v) in self.problem.jacobian.iter().zip(&at.jac) {
            plain[j as usize] += c.multipliers[i as usize] * v;
        }
        for (s, (up, lo)) in plain.iter_mut().zip(c.upper_dual.iter().zip(&c.lower_dual)) {
            *s = *s - lo + up;
        }
        let whole = slopes(&self.problem, c, &at.jac, objective, sign);
        let mut home = vec![false; at.values.len()];
        for &[i, j] in &self.problem.jacobian {
            home[i as usize] |= j as usize == objective;
        }
        let mut lost = 0.;
        for ((a, b), x) in plain.iter().zip(whole).zip(&c.primal) {
            lost += (a - b).abs() * x.abs();
        }
        for (&[i, j], v) in self.problem.jacobian.iter().zip(&at.jac) {
            let i = i as usize;
            // The objective row alone shows the size of the objective.
            if home[i] {
                size += (c.multipliers[i] * v * c.primal[j as usize]).abs();
            }
        }
        lost <= TOL.max(SHARE * size)
    }

    /// The first-order conditions with own prices, for the model that is
    /// linear at the point.
    pub(super) fn is_stationary(&self, c: &Candidate, at: &super::Primal) -> bool {
        let Some((objective, sign)) = self.problem.objective else {
            return true;
        };
        let m = at.values.len();
        if m > ROWS {
            return false;
        }
        let mut x = c.primal.clone();
        let mut rows = Rows {
            columns: vec![Vec::new(); x.len()],
            // The rows hold up to their tolerance. Only slopes matter.
            rhs: vec![0.; m],
        };
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            rows.columns[j as usize].push((i as usize, v));
        }
        // Everything is a distance from the point.
        let shift = |bounds: &[f64]| bounds.iter().zip(&x).map(|(b, x)| b - x).collect();
        let (mut lower, mut upper): (Vec<f64>, Vec<f64>) =
            (shift(&self.problem.lower), shift(&self.problem.upper));
        for i in 0..m {
            if self.problem.row_lower[i] == self.problem.row_upper[i] {
                continue;
            }
            let c = if self.problem.row_upper[i] == 0. {
                1.
            } else {
                -1.
            };
            rows.columns.push(vec![(i, c)]);
            let slack = (-c * at.values[i]).max(0.);
            x.push(slack);
            lower.push(-slack);
            upper.push(f64::INFINITY);
        }
        let mut gradient = vec![0.; x.len()];
        gradient[objective] = sign;
        let size = c.primal[objective].abs().max(1.);
        let unit = |x: &f64| size * x.abs().max(1.).powi(-2);
        let curvature = x.iter().map(unit).collect::<Vec<_>>();
        for (lower, upper) in lower.iter_mut().zip(&mut upper) {
            *lower = lower.min(0.);
            *upper = upper.max(0.);
        }
        let mut y = vec![Twice::default(); m];
        let until = Instant::now() + Duration::from_secs_f64(self.remaining().clamp(1., 1e6));
        let center = vec![0.; x.len()];
        let model = Model {
            rows: &rows,
            center: &center,
            gradient: &gradient,
            curvature: &curvature,
            lower: &lower,
            upper: &upper,
        };
        if model.solve(&mut y, until).is_none() {
            return false;
        }
        // Prices hold near the point only, as in the test of curvature.
        let allowed = TOL.max(SHARE * c.primal[objective].abs());
        (0..x.len()).all(|j| {
            let slope = rows.slope(j, gradient[j], &y).high;
            let bound = if slope > 0. { -lower[j] } else { upper[j] };
            slope.abs() * bound.min(1e-3 * x[j].abs().max(1.)) <= allowed
        })
    }
}

/// A linear row at a point, without the rounding of a plain sum, and the
/// size of its largest term.
fn residual(a: &crate::algebra::Affine, x: &[f64]) -> (f64, f64) {
    let (mut sum, mut size) = (Twice::from(a.constant), a.constant.abs());
    for (j, c) in a.ordered() {
        sum = sum + Twice::from(c) * x[j].into();
        size = size.max((c * x[j]).abs());
    }
    (sum.high, size)
}

/// What the residuals of the linear equations cost at their prices. A sum of
/// large numbers can be zero in floats and still miss what a tiny one adds.
pub(super) fn rounded_cost(p: &Problem, c: &Candidate) -> f64 {
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    let costs = rows.zip(&c.multipliers).filter_map(|(r, m)| {
        let a = r.affine.as_ref().filter(|_| r.sense == "e")?;
        Some((m * residual(a, &c.primal).0).abs())
    });
    costs.sum()
}

/// Whether a linear row holds up to rounding. Its ordinary tolerance could
/// hide that the rows contradict each other.
fn holds(r: &super::Row, x: &[f64]) -> bool {
    let Some(a) = &r.affine else {
        return false;
    };
    let (sum, size) = residual(a, x);
    let excess = match r.sense {
        "l" => sum,
        "g" => -sum,
        _ => sum.abs(),
    };
    // IPOPT calls no point infeasible that is off by 1e-7.
    excess <= f64::max(1e-7, 1e-12 * size)
}

pub(super) fn hold(p: &Problem, x: &[f64]) -> bool {
    let mut linear = p
        .rows
        .iter()
        .filter(|r| r.sense != "n" && r.affine.is_some());
    linear.all(|r| holds(r, x))
}

/// Whether a linear program finds a solution of the rows. A free column that
/// occurs in one row only takes any value that this row asks for, so that
/// the row restricts nothing. All others have to be linear.
fn feasible(p: &Problem, s: &Solve, system: &System, seconds: f64) -> bool {
    let n = p.cols.len();
    let mut rows = vec![Vec::new(); n];
    for &[i, j] in &system.problem.jacobian {
        rows[j as usize].push(i as usize);
    }
    let mut free = vec![true; n];
    for &[i, j] in &system.problem.hessian {
        (free[i as usize], free[j as usize]) = (false, false);
    }
    for (free, v) in free.iter_mut().zip(&p.cols) {
        *free &= v.lo.is_infinite() && v.up.is_infinite();
    }
    let mut kept = vec![true; system.graph.rows()];
    loop {
        let only = (0..n).filter(|&j| free[j]).find_map(|j| {
            let mut own = rows[j].iter().copied().filter(|&i| kept[i]);
            own.next().filter(|_| own.next().is_none())
        });
        let Some(i) = only else { break };
        kept[i] = false;
    }
    let mut linear = p.clone();
    linear.rows.retain(|r| r.sense != "n");
    let mut kept = kept.into_iter();
    linear.rows.retain(|_| kept.next() == Some(true));
    if linear.rows.iter().any(|r| r.affine.is_none()) {
        return false;
    }
    if let Some((j, _)) = system.problem.objective {
        // Any value will do. This only keeps the program bounded.
        let v = &mut linear.cols[j];
        if linear.rows.iter().all(|r| {
            let affine = r.affine.as_ref();
            affine.is_none_or(|a| !a.terms.contains_key(&j))
        }) {
            (v.lo, v.up) = (0., 0.);
        }
    }
    linear.options.insert("reslim".into(), seconds);
    let stmt = Solve {
        kind: "lp".into(),
        ..s.clone()
    };
    crate::linear::solve(&linear, &stmt, "highs")
        .is_ok_and(|found| found.model_status == 1 && hold(&linear, &found.primal))
}

/// Whether the linear rows contradict each other within the bounds. Then
/// it does not matter what the others and the objective say.
pub(super) fn contradictory(p: &Problem, s: &Solve, seconds: f64) -> bool {
    let mut linear = p.clone();
    linear.rows.retain(|r| r.sense != "n" && r.affine.is_some());
    if linear.rows.is_empty() || seconds <= 0. {
        return false;
    }
    let mut affine = linear.rows.iter().filter_map(|r| r.affine.as_ref());
    if !s.objective.is_empty() && !affine.any(|a| a.terms.contains_key(&0)) {
        // Only the other rows limit the objective, so any value will do.
        (linear.cols[0].lo, linear.cols[0].up) = (0., 0.);
    }
    for v in &mut linear.cols {
        v.integer = false;
    }
    linear.options.insert("reslim".into(), seconds);
    let stmt = Solve {
        kind: "lp".into(),
        ..s.clone()
    };
    crate::linear::solve(&linear, &stmt, "highs").is_ok_and(|found| found.model_status == 4)
}

/// Call a model infeasible whose search ended open at a point off the
/// linear rows, if these have no solution.
pub(super) fn refute(p: &Problem, s: &Solve, found: &mut Solution, seconds: f64) {
    if matches!((found.model_status, found.solve_status), (7, 1 | 4))
        && found.primal.len() == p.cols.len()
        && !hold(p, &found.primal)
        && contradictory(p, s, seconds.min(5.))
    {
        (found.model_status, found.solve_status) = (5, 1);
    }
}

/// The last word on a claim of another solver, or on a search without a
/// feasible point: the result, a proven better one, or the result without
/// its claim.
pub(super) fn settle(p: &Problem, s: &Solve, mut first: Solution, seconds: f64) -> Solution {
    let missed = first.model_status == 5
        || first.model_status == 7 && first.primal.len() == p.cols.len() && !hold(p, &first.primal);
    if s.kind == "cns" || !missed && !matches!(first.model_status, 1 | 2) {
        return first;
    }
    // A claim of IPOPT has been through all of this.
    if first.solver == "ipopt" && !missed {
        return first;
    }
    let Ok(mut system) = System::new(p, s) else {
        return first;
    };
    system.limit.seconds = seconds;
    if missed {
        // IPOPT has made this search before it said so.
        if first.solver != "ipopt"
            && let Some(table) = Table::new(p, &system)
            && let Some((c, levels)) = table.minimum(p, &mut system, &[&first.primal])
            && hold(p, &c.primal)
            && let Ok(mut better) = solution(p, s, c, (2, 1), levels, first.iterations)
        {
            better.solver = first.solver;
            return better;
        }
        if first.model_status == 5 && feasible(p, s, &system, seconds) {
            (first.model_status, first.solve_status) = (6, 4);
        }
        return first;
    }
    let Some(table) = Table::new(p, &system) else {
        return first;
    };
    let Some(proof) = table.proof(&mut system, &[&first.primal]) else {
        return first;
    };
    let given = table.complete(&first.primal);
    let Some(distance) = table.tested(&mut system, &given, &proof.y) else {
        return first;
    };
    if distance.holds() {
        return first;
    }
    if let Some((c, levels)) = table.better(p, &mut system, &proof)
        && let Ok(mut better) = solution(p, s, c, (2, 1), levels, first.iterations)
    {
        better.solver = first.solver;
        return better;
    }
    if distance.gap <= distance.allowed {
        return first;
    }
    (first.model_status, first.solve_status) = (7, 4);
    first
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    const WIDE: &str = "s0.s0 5009.75, s0.s1 2.25881e+06, s0.s2 1.71852e+07,
            s0.s3 6.33489e+06, s0.s4 111.369, s1.s0 2.12641e+07,
            s1.s2 3529.97, s1.s3 91.8933, s1.s4 22243.2,
            s2.s0 3.86005e+06, s2.s2 6.14532e+07, s2.s3 1.20833e+07,
            s2.s4 721863, s3.s1 1.89296e+07, s3.s2 205.39,
            s3.s3 5.97594e+06, s3.s4 4.82058e+06, s4.s0 107780,
            s4.s2 3992.44, s4.s3 5.48406e+06";
    const SHORT: &str = "s0.s1 2.91981e+06, s0.s3 6.60607e+06, s1.s1 2.87209e+07,
            s1.s2 5.07725e+06, s1.s3 3.42812e+06, s2.s1 5.11051e+06,
            s2.s2 4.06429e+08, s2.s3 236.077, s3.s0 9.4703e+06,
            s3.s1 547117";

    /// Two blocks of 1e8 that two cells of 1e-3 join.
    const BRIDGE: &str = "s0.s1 4852190, s0.s2 193555000, s0.s3 70752600, s0.s4 14374700,
            s0.s5 1504960, s0.s6 0.006, s1.s0 1772990, s1.s4 75231200,
            s1.s5 6714300, s2.s0 253653000, s2.s3 89967800, s2.s4 11523600,
            s2.s5 4854380, s3.s0 11272700, s3.s1 70904500, s3.s2 73253100,
            s3.s5 14913500, s4.s2 89735200, s4.s4 195078000, s4.s5 11213600,
            s5.s0 18993700, s5.s1 6950330, s5.s2 213075, s5.s3 11237100,
            s5.s4 1492830, s7.s1 0.001, s7.s7 105354000, s7.s6 218923000,
            s7.s8 189306000, s7.s9 1516890, s7.s11 235992000, s6.s7 423277000,
            s6.s8 200230000, s6.s11 20694200, s10.s7 200647000,
            s10.s6 190631000, s10.s9 25801400, s10.s11 1493660, s8.s7 1529630,
            s8.s10 203802000, s8.s9 2184860, s8.s11 187534000, s9.s7 19251200,
            s9.s10 194901000, s9.s8 6422800, s9.s11 474382, s11.s6 237294000,
            s11.s10 20075800, s11.s8 2790480, s11.s9 190077000, s11.s11 557863";

    /// The table closest to `cells` whose row and column sums agree: the
    /// model status and the objective. None without the libraries.
    fn balanced(n: usize, cells: &str, term: &str, more: &str) -> Option<(u64, f64)> {
        balanced_by("ipopt", n, cells, term, more)
    }

    fn balanced_by(
        solver: &str,
        n: usize,
        cells: &str,
        term: &str,
        more: &str,
    ) -> Option<(u64, f64)> {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return None;
        }
        let out = run(&Job {
            source: format!(
                "set i /s0*s{n}/; alias(i,j); parameter t(i,j) /{cells}/;
                positive variable x(i,j); variable z; equations o,b(i);
                o.. z=e=sum((i,j)$t(i,j),{term});
                b(i).. sum(j$t(i,j),x(i,j))=e=sum(j$t(j,i),x(j,i));
                {more} x.l(i,j)=t(i,j); model m/all/; option nlp={solver};
                solve m using nlp min z;"
            ),
            ..Default::default()
        });
        let solved = &out["solves"][0];
        let status = solved["model_status"].as_u64();
        let status = status.unwrap_or_else(|| panic!("{out}"));
        Some((status, solved["objective"].as_f64().unwrap_or(f64::NAN)))
    }

    #[test]
    fn large_prices_of_dependent_balances_do_not_hide_the_slopes() {
        let Some((status, z)) = balanced(4, WIDE, "sqr(x(i,j)/t(i,j)-1)", "") else {
            return;
        };
        // The value of a linear system. IPOPT stops at 0.0152.
        assert_eq!(status, 2);
        assert!((z - 0.0008169469961).abs() < 1e-12, "{z}");
    }

    #[test]
    fn a_table_with_a_solution_is_not_called_infeasible() {
        let square = "sqr(x(i,j)-t(i,j))";
        let Some((status, z)) = balanced(3, SHORT, square, "") else {
            return;
        };
        // The value of a linear system once cell s2.s3 is zero.
        assert_eq!(status, 2);
        assert!((z / 1737116135.724932 - 1.).abs() < 1e-12, "{z}");
        // A total above 5e8 and below 4e8 does not exist.
        let more = "equations u,v; u.. sum((i,j)$t(i,j),x(i,j))=g=5e8;
            v.. sum((i,j)$t(i,j),x(i,j))=l=4e8;";
        assert_eq!(balanced(3, SHORT, square, more).unwrap().0, 5);
    }

    #[test]
    fn rows_that_contradict_each_other_settle_any_objective() {
        // s1 pays at least 12 to the others. Of these s0 returns at most 9
        // and s2 at most 1. With 3 instead of 1 there is a balance.
        let cells = "s0.s1 2, s1.s0 6, s1.s2 4, s2.s1 3, s2.s0 1";
        for term in ["sqr(x(i,j)/t(i,j)-1)", "x(i,j)*log(x(i,j)/t(i,j))"] {
            for (most, expected) in [(1, 5), (3, 2)] {
                let more = format!(
                    "x.lo(i,j)=1e-9*t(i,j); x.up('s0','s1')=9;
                    x.lo('s1',j)=6; x.up('s2','s1')={most};"
                );
                for solver in ["auto", "ipopt", "auglag"] {
                    let Some((status, _)) = balanced_by(solver, 2, cells, term, &more) else {
                        return;
                    };
                    assert_eq!(status, expected, "{solver} {term} {most}");
                }
            }
        }
    }

    #[test]
    fn a_tiny_cell_between_large_blocks_carries_its_price() {
        // The minima are known to 60 digits. The rows of a large block hold
        // to all digits while it loses as much as the cell carries.
        let small = "s0.s1 1e9, s1.s2 1e9, s2.s0 1e9, s3.s4 1e9, s4.s5 1e9,
            s5.s3 1e9, s0.s3 0.005, s4.s1 0.001";
        for (n, cells, value) in [(11, BRIDGE, 0.67635346), (5, small, 0.61538461)] {
            let Some((status, z)) = balanced(n, cells, "sqr(x(i,j)/t(i,j)-1)", "") else {
                return;
            };
            assert_eq!(status, 2);
            assert!((z - value).abs() < 2e-6, "{z}");
        }
    }

    #[test]
    fn the_built_in_solver_does_not_call_a_table_infeasible() {
        let cells = "s0.s1 853993200, s0.s3 0.003652099, s1.s0 1057883000,
            s1.s1 609034700, s1.s3 0.0006406471, s2.s2 5452079000,
            s2.s3 1296281000, s3.s2 1819633000, s3.s3 2941898000,
            s3.s4 0.0001339637, s4.s4 6034920000, s4.s5 1184880000,
            s5.s0 0.0007922833, s5.s4 1807550000, s5.s5 3741978000";
        let found = balanced_by("auglag", 5, cells, "sqr(x(i,j)-t(i,j))", "");
        let Some((status, z)) = found else { return };
        assert_eq!(status, 2);
        assert!((z / 3.5159314767402003e17 - 1.).abs() < 1e-12, "{z}");
    }

    #[test]
    fn a_row_that_is_zero_in_floats_only_does_not_hide_a_better_table() {
        let cells = "s0.s1 154982200, s0.s2 0.004862984, s1.s0 155046800,
            s1.s1 85686120, s1.s2 0.000966504, s2.s1 0.0004590736,
            s2.s3 61640720, s3.s2 61551960, s3.s3 840864700";
        let Some((status, z)) = balanced(3, cells, "sqr(x(i,j)/t(i,j)-1)", "") else {
            return;
        };
        assert_eq!(status, 2);
        assert!((z - 1.2249032427119957).abs() < 1e-6, "{z}");
    }

    #[test]
    fn totals_that_differ_in_the_last_digit_keep_the_verdict() {
        // Sums of the rows and of the columns: 0.1 + 0.2 is not 0.3.
        let more = "equations r(i),c(j); r(i).. sum(j$t(i,j),x(i,j))=e=1e7*(0.1+0.2);
            c(j).. sum(i$t(i,j),x(i,j))=e=1e7*0.3;";
        let cells = "s0.s0 1e6, s0.s1 2.1e6, s1.s0 1.9e6, s1.s1 1.2e6";
        let term = "sqr(x(i,j)-t(i,j))/t(i,j)";
        if let Some((status, _)) = balanced(1, cells, term, more) {
            assert_eq!(status, 2);
        }
    }

    #[test]
    fn a_table_of_cross_entropies_is_balanced() {
        let term = "x(i,j)*log(x(i,j)/t(i,j))";
        let more = "x.lo(i,j)=1e-6*t(i,j); equation s;
            s.. sum((i,j)$t(i,j),x(i,j))=e=sum((i,j),t(i,j));";
        if let Some((status, _)) = balanced(4, WIDE, term, more) {
            assert_eq!(status, 2);
        }
    }

    #[test]
    fn an_inflection_is_no_minimum() {
        // Neither slope nor curvature at x = 0, but a better point at -5.
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; y.lo=-5; y.up=5; equations o,b;
                o.. z=e=power(y,3)+sqr(x-1); b.. x=l=3;
                model m/all/; option nlp=ipopt; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let solved = &out["solves"][0];
        let z = solved["objective"].as_f64().unwrap();
        assert!(solved["model_status"] != 2 || z < -124., "{out}");
    }
}
