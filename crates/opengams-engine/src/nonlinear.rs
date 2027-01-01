//! Generate a solver problem and check its candidate in the model's own
//! units. The solver sees a flat constraint graph, never the source tape.
mod automatic;
pub(crate) mod between;
pub(crate) mod certify;
mod closest;
pub(crate) mod complementarity;
mod constant;
mod dependent;
pub(crate) mod drifted;
mod exact;
pub(crate) mod level;
mod local;
pub(crate) mod newton;
pub(crate) mod presolve;
mod primal;
pub(crate) mod redefined;
mod restart;
pub(crate) use primal::levels;
pub(crate) use restart::solve_with_restarts;
pub(crate) mod scaling;
mod separable;
mod shape;
pub(crate) mod square;
mod units;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::{Problem, Row};
use crate::proof::quadratic::{self, Claim};
use crate::results::Solution;
use crate::tape::{Builder, Program};
use opengams_native::nonlinear::{self as ipopt, Candidate, Options};
use std::collections::BTreeMap;
use std::ffi::CString;

const TOL: f64 = 1e-6;
const LOCAL_STEPS: i32 = 200;
const TOO_FEW: &str = "IPOPT: Problem has too few degrees of freedom.";

pub(crate) fn compile<'a>(
    n: usize,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
) -> Result<Program> {
    schedule(n, rows, line, true)
}

/// A program for the rows. Equations are solved without the Hessian.
fn schedule<'a>(
    n: usize,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    second: bool,
) -> Result<Program> {
    let mut b =
        Builder::new(n).ok_or_else(|| Diagnostic::missing(line, "nonlinear column count limit"))?;
    let refused = |b: &mut Builder, line: usize, other: &str| {
        Diagnostic::missing(line, b.refusal().unwrap_or_else(|| other.into()))
    };
    for r in rows {
        let row = if let Some(a) = &r.affine {
            b.affine(a.constant, a.ordered())
        } else {
            b.expression(&r.folded)
        };
        if row.is_none() {
            return Err(refused(&mut b, r.line, "cannot compile nonlinear residual"));
        }
    }
    let program = b.plan(second);
    program.ok_or_else(|| refused(&mut b, line, "nonlinear derivative schedule limit"))
}

/// Keep the first IPOPT attempt within its ordinary iteration budget
/// when there is a second solver or when a linear row is out of reach.
/// This test never establishes a solution status, but the row is named.
pub(crate) fn unreachable(p: &Problem) -> Option<&Row> {
    let widen = |x: f64| 1e-5_f64.max(x.abs() * 1e-8);
    let bounds: Vec<_> = p
        .cols
        .iter()
        .map(|c| {
            if c.lo == c.up {
                [c.lo, c.up]
            } else {
                [c.lo - widen(c.lo), c.up + widen(c.up)]
            }
        })
        .collect();
    for r in &p.rows {
        let Some(a) = r.affine.as_ref().filter(|_| r.sense != "n") else {
            continue;
        };
        let mut size = r.rhs.abs().max(1.);
        let (mut low, mut high) = (0., 0.);
        for (j, c) in a.ordered() {
            let [l, u] = bounds[j];
            let (x, y) = (c * l, c * u);
            low += x.min(y);
            high += x.max(y);
            size = size.max(x.abs().min(y.abs()));
        }
        low -= r.rhs;
        high -= r.rhs;
        let tol = TOL * size;
        let gap = match r.sense {
            "e" => low.max(-high),
            "g" => -high,
            "l" => low,
            _ => continue,
        };
        if gap.is_finite() && gap > tol {
            let same = r.expression.len() <= 1000
                && crate::proof::affine_box(&r.expression, &bounds).is_some_and(|ends| {
                    ends.into_iter()
                        .zip([low, high])
                        .all(|(a, b)| a == b || (a - b).abs() <= 0.1 * tol)
                });
            return same.then_some(r);
        }
    }
    None
}

struct Primal {
    levels: Vec<f64>,
    tolerances: Vec<f64>,
    values: Vec<f64>,
    jac: Vec<f64>,
    norms: Vec<f64>,
}

pub(crate) struct System {
    graph: Program,
    problem: ipopt::Problem,
    /// What IPOPT sees instead if it does without some rows.
    part: Option<dependent::Part>,
    started: Instant,
    /// Seconds that the solve took before, and that searches without a claim
    /// took since.
    before: f64,
    searched: f64,
    /// Seconds after `started` at which the check of the last point began.
    checked: f64,
    /// Seconds that its factorizations took.
    factored: std::cell::Cell<f64>,
    /// Whether the last one had to stop.
    stopped: std::cell::Cell<bool>,
    /// Whether the equations hold the last point in place.
    held: Option<local::Held>,
    limit: Options,
    pub(crate) iterations: i32,
    disputed: bool,
    /// Why the check for a saddle point is not finished at a confirmed point.
    unchecked: Option<&'static str>,
    weak: bool,
    descent: bool,
    /// A restart beside the solver's point reached a better one.
    improved: bool,
    /// The candidate was found in other units. It has no evidence from
    /// its own search here, so every restart has to return to it.
    elsewhere: bool,
    /// Do without the dense search for descent, and note where it is due.
    brief: bool,
    postponed: bool,
    /// The search may end where only rounding is left.
    hand_over: bool,
    /// The place among the equations of an objective in a tiny unit.
    tiny: Option<usize>,
    /// The point is the end of the exact search, so nothing better follows.
    settled: bool,
    /// Only the objective bends, and that is proven to be convex.
    convex: bool,
    line: usize,
}

/// A wrong option is an error of the caller, not a failed solve.
pub(crate) fn check_options(p: &Problem, line: usize) -> Result<()> {
    if p.ipopt.is_empty() || p.rows.iter().all(|r| r.affine.is_some()) || !ipopt::available() {
        return Ok(());
    }
    for option in &p.ipopt {
        let known = match settings(std::slice::from_ref(option)).as_deref() {
            Some([(name, value)]) => ipopt::accepts(name.clone(), value.clone())
                .map_err(|why| Diagnostic::gap(line, why))?,
            _ => false,
        };
        if !known {
            return Err(Diagnostic::missing(
                line,
                format!("IPOPT option {:?} with the value {}", option.0, option.1),
            ));
        }
    }
    Ok(())
}

/// Who limits the iterations of IPOPT itself wants its result as it is,
/// not that of a further search.
fn stops_early(p: &Problem) -> bool {
    let limit = |(name, _): &(String, _)| name.eq_ignore_ascii_case("max_iter");
    p.ipopt.iter().any(limit)
}

/// IPOPT 3.14 writes outside its memory with this option.
fn crashes((name, value): &(String, serde_json::Value)) -> bool {
    let name = name.rsplit('.').next().unwrap_or_default();
    name.eq_ignore_ascii_case("dependency_detector")
        && !value
            .as_str()
            .is_some_and(|v| v.eq_ignore_ascii_case("none"))
}

/// The options in the form of IPOPT. None if it has none for a value.
fn settings(options: &[(String, serde_json::Value)]) -> Option<Vec<(CString, ipopt::Setting)>> {
    use serde_json::Value;
    let convert = |(name, value): &(String, Value)| {
        let value = match value {
            Value::String(v) => ipopt::Setting::Text(CString::new(v.as_str()).ok()?),
            Value::Number(v) => match v.as_i64() {
                Some(v) => ipopt::Setting::Integer(v.try_into().ok()?),
                None => ipopt::Setting::Number(v.as_f64()?),
            },
            _ => return None,
        };
        Some((CString::new(name.as_str()).ok()?, value))
    };
    options.iter().map(convert).collect()
}

impl System {
    pub(crate) fn new(p: &Problem, s: &Solve) -> Result<Self> {
        if p.ipopt.iter().any(crashes) {
            let why =
                "the IPOPT option dependency_detector is not allowed: IPOPT 3.14 can crash with it";
            return Err(Diagnostic::eval(s.line, why));
        }
        let rows = p.rows.iter().filter(|r| r.sense != "n");
        let graph = compile(p.cols.len(), rows.clone(), s.line)?;
        let mut problem = ipopt::Problem {
            lower: p.cols.iter().map(|v| v.lo).collect(),
            upper: p.cols.iter().map(|v| v.up).collect(),
            jacobian: graph.jacobian_pattern().to_vec(),
            hessian: graph.hessian_pattern().to_vec(),
            objective: (!s.objective.is_empty()).then_some((0, if s.maximize { -1. } else { 1. })),
            settings: settings(&p.ipopt)
                .ok_or_else(|| Diagnostic::gap(s.line, "this value of an IPOPT option"))?,
            ..Default::default()
        };
        for r in rows {
            problem.row_lower.push(if r.sense == "l" {
                f64::NEG_INFINITY
            } else {
                0.
            });
            problem
                .row_upper
                .push(if r.sense == "g" { f64::INFINITY } else { 0. });
        }
        let part = (!p.left_out.is_empty()).then(|| dependent::Part::new(p, &problem));
        let mut limit = Options::default();
        if let Some(&v) = p.options.get("iterlim") {
            limit.iterations = v as i32;
        }
        if let Some(&v) = p.options.get("reslim") {
            limit.seconds = v;
        }
        Ok(Self {
            graph,
            problem,
            part,
            started: Instant::now(),
            before: 0.,
            searched: 0.,
            checked: 0.,
            factored: Default::default(),
            stopped: Default::default(),
            held: None,
            limit,
            iterations: 0,
            disputed: false,
            unchecked: None,
            weak: false,
            descent: false,
            improved: false,
            elsewhere: false,
            brief: false,
            postponed: false,
            hand_over: false,
            tiny: None,
            settled: false,
            convex: false,
            line: s.line,
        })
    }
    fn remaining(&self) -> f64 {
        (self.limit.seconds - self.started.elapsed().as_secs_f64()).max(0.)
    }
    pub(crate) fn candidate(
        &mut self,
        p: &Problem,
        initial: &[f64],
        local: bool,
    ) -> Result<Candidate> {
        let mut options = self.limit;
        options.local = local;
        options.hand_over = self.hand_over && !local;
        loop {
            options.iterations = self.limit.iterations.saturating_sub(self.iterations).max(0);
            if local {
                options.iterations = options.iterations.min(LOCAL_STEPS);
            }
            options.seconds = self.remaining();
            let mut c = match &self.part {
                Some(part) => part.solve(initial, &mut self.graph, options),
                None => self.problem.solve(initial, &mut self.graph, options),
            }
            .map_err(|why| Diagnostic::gap(self.line, why))?;
            // With more equations than free columns IPOPT moves the fixed ones
            // by 1e-11 or so, to where a contradiction beside 1e12 is gone.
            // Every check has to see the levels that the program gets.
            for (x, v) in c.primal.iter_mut().zip(&p.cols) {
                if v.lo == v.up {
                    *x = v.lo;
                }
            }
            self.iterations = self.iterations.saturating_add(c.iterations);
            if c.status != 0
                || options.bound_relax == 0.
                || self.remaining() == 0.
                || self.iterations >= self.limit.iterations
            {
                return Ok(c);
            }
            let leak = self.leak(&c)?;
            if leak <= self.allowed_leak(&c)
                && (!local
                    || leak == 0.
                    || self.problem.row_lower == self.problem.row_upper
                    || self.primal(p, &c.primal).is_ok())
            {
                return Ok(c);
            }
            options.bound_relax = 0.;
        }
    }
    /// An acceptable or merely feasible end can still converge from there.
    fn polished(&mut self, p: &Problem, start: &[f64]) -> Result<Candidate> {
        let c = self.candidate(p, start, false)?;
        if matches!(c.status, 1 | 6)
            && self.iterations < self.limit.iterations
            && self.remaining() > 0.
        {
            let polished = self.candidate(p, &c.primal, true)?;
            if polished.status == 0 {
                return Ok(polished);
            }
        }
        Ok(c)
    }
    fn allowed_leak(&self, c: &Candidate) -> f64 {
        let obj = self
            .problem
            .objective
            .map_or(0., |(j, _)| c.primal[j].abs());
        TOL.max(obj.next_up() - obj)
    }
    fn residuals(&mut self, x: &[f64]) -> Result<Vec<f64>> {
        let mut values = vec![0.; self.graph.rows()];
        if !self.graph.constraints(x, &mut values) || values.iter().any(|v| !v.is_finite()) {
            return Err(Diagnostic::gap(self.line, "non-finite nonlinear row value"));
        }
        Ok(values)
    }
    /// Estimate the objective benefit of violating an inequality or bound.
    fn leak(&mut self, c: &Candidate) -> Result<f64> {
        let values = self.residuals(&c.primal)?;
        let mut cost = 0.;
        for (j, &x) in c.primal.iter().enumerate() {
            cost += c.lower_dual[j] * (self.problem.lower[j] - x).max(0.)
                + c.upper_dual[j] * (x - self.problem.upper[j]).max(0.);
        }
        for (i, &v) in values.iter().enumerate() {
            let (lo, up) = (self.problem.row_lower[i], self.problem.row_upper[i]);
            if lo != up {
                cost += c.multipliers[i].abs() * (lo - v).max(v - up).max(0.);
            }
        }
        if !cost.is_finite() {
            return Err(Diagnostic::gap(
                self.line,
                "non-finite nonlinear multiplier",
            ));
        }
        Ok(cost)
    }
    /// A convex Lagrangian bounds the improvement on a box
    /// extending at most 1000 variable scales. Include the price of
    /// complementarity and any nonzero stationarity residual.
    fn dual_bound(
        &mut self,
        p: &Problem,
        c: &Candidate,
        values: &[f64],
        jac: &[f64],
    ) -> Option<f64> {
        let x = &c.primal;
        let problem = &self.problem;
        let (objective, sign) = problem.objective?;
        let curvature = self.graph.convex_curvature(x, &c.multipliers);
        // Without prices every model is convex, also one that is not solved.
        let known = self.convex;
        let flat = || (!blurred(p, x) && (known || shape::convex(p, c))).then(|| vec![0.; x.len()]);
        let curvature = curvature.or_else(flat)?;
        let mut gap = 0.;
        for (i, &m) in c.multipliers.iter().enumerate() {
            if !m.is_finite()
                || problem.row_lower[i].is_infinite() && m < 0.
                || problem.row_upper[i].is_infinite() && m > 0.
            {
                return None;
            }
            gap += (m * values[i]).abs();
        }
        for (j, &v) in x.iter().enumerate() {
            let (lo, up) = (c.lower_dual[j], c.upper_dual[j]);
            if lo < 0. || up < 0. || !lo.is_finite() || !up.is_finite() {
                return None;
            }
            if lo != 0. {
                gap += lo * (v - problem.lower[j]).abs();
            }
            if up != 0. {
                gap += up * (v - problem.upper[j]).abs();
            }
        }
        let residual = separable::slopes(problem, c, jac, objective, sign);
        for (j, &v) in x.iter().enumerate() {
            let reach = (v - problem.lower[j])
                .max(problem.upper[j] - v)
                .max(0.)
                .min(1e3 * v.abs().max(1.));
            let slope = residual[j].abs();
            if !slope.is_finite() || !reach.is_finite() {
                return None;
            }
            let floor = if curvature[j] >= f64::MIN_POSITIVE {
                0.5 * slope * (slope / curvature[j])
            } else {
                f64::INFINITY
            };
            gap += (slope * reach).min(floor);
        }
        gap.is_finite().then_some(gap)
    }

    /// Whether every price belongs to a limit that is reached. Otherwise it
    /// hides a slope that leads on. The price times the distance counts in the
    /// units of the objective, and a solver leaves a little of it everywhere.
    fn prices_hold(&self, c: &Candidate, at: &Primal) -> bool {
        let problem = &self.problem;
        let size = problem.objective.map_or(0., |(j, _)| c.primal[j].abs());
        let little = |cost: f64| cost == 0. || cost.abs() <= 10. * TOL * size.max(1.);
        let mut rows = c.multipliers.iter().zip(&at.values).enumerate();
        let sides = |j: usize| {
            let x = c.primal[j];
            let cost = |z: f64, side: f64| if z == 0. { 0. } else { z * (x - side) };
            little(cost(c.lower_dual[j], problem.lower[j]))
                && little(cost(c.upper_dual[j], problem.upper[j]))
        };
        rows.all(|(i, (m, v))| problem.row_lower[i] == problem.row_upper[i] || little(m * v))
            && (0..c.primal.len()).all(sides)
    }

    /// A row like z =e= f(x) constrains nothing if z occurs in no other
    /// row and may take the value. Where only such rows are violated,
    /// return the feasible point beside x.
    fn repaired(&mut self, x: &[f64]) -> Result<Option<Vec<f64>>> {
        let values = self.residuals(x)?;
        let mut jac = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(x, &mut jac) {
            return Ok(None);
        }
        let mut linear = vec![true; x.len()];
        for &[i, j] in &self.problem.hessian {
            linear[i as usize] = false;
            linear[j as usize] = false;
        }
        let mut rows = vec![0; x.len()];
        for &[_, j] in &self.problem.jacobian {
            rows[j as usize] += 1;
        }
        let mut wanted = values
            .iter()
            .zip(self.problem.row_lower.iter().zip(&self.problem.row_upper))
            .map(|(&v, (&lo, &up))| {
                let change = (lo - v).max(0.) + (up - v).min(0.);
                (change.abs() > TOL).then_some(change)
            })
            .collect::<Vec<_>>();
        let mut point = x.to_vec();
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&jac) {
            let j = j as usize;
            if let Some(change) = wanted[i as usize]
                && linear[j]
                && rows[j] == 1
            {
                let to = x[j] + change / g;
                if to.is_finite() && self.problem.lower[j] <= to && to <= self.problem.upper[j] {
                    point[j] = to;
                    wanted[i as usize] = None;
                }
            }
        }
        Ok((wanted.iter().all(Option::is_none) && point != x).then_some(point))
    }

    /// A local infeasibility verdict makes no claim to a neighborhood
    /// with a verified solution. Check rounding over the full bounds.
    fn infeasibility(&mut self, p: &Problem, x: &[f64]) -> Result<(u8, u8)> {
        let same = if p.rows.iter().all(|r| r.sense == "n" || r.affine.is_some()) {
            !crate::proof::changed(p, x)?
        } else {
            let left = self.remaining();
            quadratic::unchanged_within(p, &mut self.graph, x, Claim::Infeasible, left)
                == Some(true)
        };
        Ok(if same { (5, 1) } else { (7, 4) })
    }

    /// A diverging iterate or a failed descent check is evidence against
    /// optimality only. The built-in solver can establish an unbounded
    /// ray independently, using what remains of this attempt's budget.
    fn proven_unbounded(&mut self, p: &Problem, s: &Solve) -> Result<bool> {
        let steps = self.limit.iterations.saturating_sub(self.iterations);
        let seconds = self.remaining().min(5.);
        if p.cols.len() > local::SMALL || steps <= 0 || seconds <= 0. {
            return Ok(false);
        }
        let mut next = p.clone();
        next.options.insert("iterlim".into(), f64::from(steps));
        next.options.insert("reslim".into(), seconds);
        let other = crate::auglag::probe(&next, s)?;
        self.iterations = self.iterations.saturating_add(other.iterations);
        Ok(other.model_status == 3)
    }

    fn rejected(
        &mut self,
        p: &Problem,
        solver: Option<&Solve>,
        levels: Vec<f64>,
        why: &str,
    ) -> Result<(u8, u8, Vec<f64>)> {
        // A branch candidate is only being tested for a local minimum.
        // An auxiliary proof must never be attributed to the whole tree.
        let s = solver.ok_or_else(|| Diagnostic::gap(self.line, why))?;
        let (ms, ss) = if self.proven_unbounded(p, s)? {
            (3, 1)
        } else if self.iterations >= self.limit.iterations {
            (7, 2)
        } else if self.remaining() == 0. {
            (7, 3)
        } else {
            (7, 4)
        };
        Ok((ms, ss, levels))
    }

    /// A feasible point can seed branching without certifying a local
    /// optimum. In particular the unscaled search cannot decide this for
    /// a tiny objective, even when the solver returns a success code.
    pub(crate) fn certifies_minimum(&mut self, p: &Problem, c: &mut Candidate) -> bool {
        matches!(self.verify(p, c, None), Ok((2, 1, _)))
            && matches!(
                crate::auglag::ObjectiveScale::detect(p, &c.primal),
                crate::auglag::ObjectiveUnits::Ordinary
            )
    }

    fn verify(
        &mut self,
        p: &Problem,
        c: &mut Candidate,
        solver: Option<&Solve>,
    ) -> Result<(u8, u8, Vec<f64>)> {
        // A better point reached from a nearby start must pass every
        // feasibility and coefficient check again in the original units.
        for _ in 0..5 {
            let Some(primal::Inspection {
                at,
                written,
                collected,
            }) = self.inspect(p, &c.primal)?
            else {
                return Ok((12, 4, primal::levels(p, &c.primal)));
            };
            if self.leak(c)? > self.allowed_leak(c) {
                return self.rejected(
                    p,
                    solver,
                    at.levels,
                    "nonlinear feasibility tolerance changes the objective",
                );
            }
            let mut unchanged = if p.rows.iter().all(|r| r.sense == "n" || r.affine.is_some()) {
                Some(!crate::proof::changed(p, &c.primal)?)
            } else {
                let left = self.remaining();
                quadratic::unchanged_within(
                    p,
                    &mut self.graph,
                    &c.primal,
                    match self.tiny {
                        Some(row) => Claim::Scaled(&at.tolerances, row),
                        None => Claim::Minimum(&at.tolerances),
                    },
                    left,
                )
            };
            // A disagreement on feasibility survives an inconclusive
            // restart. If both representations agree here, an independent
            // search can still try a different point with its own checks.
            self.disputed = unchanged != Some(true) && !collected;
            if c.status != 0 {
                return self.rejected(
                    p,
                    solver,
                    at.levels,
                    "nearby iterate disproves local minimum",
                );
            }
            self.weak = false;
            self.unchecked = None;
            let bounded = any_point_will_do(p, &c.primal)
                || self
                    .dual_bound(p, c, &at.values, &at.jac)
                    .is_some_and(|gap| gap <= TOL);
            // The bound knows the rows as floats compute them.
            if !bounded || separable::rounded_cost(p, c) > TOL {
                let table = separable::Table::new(p, self);
                let verdict = table.as_ref().map(|t| t.verdict(p, self, c, &at));
                match verdict {
                    Some(separable::Verdict::Proven) => unchanged = Some(true),
                    Some(separable::Verdict::Better(better, levels)) => {
                        *c = better;
                        return Ok((2, 1, levels));
                    }
                    Some(separable::Verdict::Refuted) => {
                        return self.rejected(p, solver, at.levels, "a dual bound shows a gap");
                    }
                    _ => {}
                }
                let proven = bounded || matches!(verdict, Some(separable::Verdict::Proven));
                let open =
                    matches!(verdict, Some(separable::Verdict::Open)) && self.graph.quadratic();
                if !proven && (open || !self.sees_slopes(c, &at)) && !self.is_stationary(c, &at) {
                    return self.rejected(
                        p,
                        solver,
                        at.levels,
                        "large prices hide the slopes of the objective",
                    );
                }
                if !proven && !self.prices_hold(c, &at) {
                    return self.rejected(
                        p,
                        solver,
                        at.levels,
                        "a limit has a price, but is not reached",
                    );
                }
                let minimum = if proven {
                    local::Minimum::Confirmed
                } else if let Some(s) = solver {
                    // The dense search takes long. The sparse proof often
                    // only fails in the units of the model.
                    self.postponed = false;
                    let before = std::mem::replace(&mut self.brief, true);
                    let first = self.local_minimum(p, c, &at);
                    self.brief = before;
                    if !self.postponed {
                        first?
                    } else if let Some((better, levels)) = exact::proven(p, s, self, c) {
                        *c = better;
                        return Ok((2, 1, levels));
                    } else {
                        self.local_minimum(p, c, &at)?
                    }
                } else {
                    self.local_minimum(p, c, &at)?
                };
                match minimum {
                    local::Minimum::Confirmed => {}
                    local::Minimum::Rejected(why) => {
                        return self.rejected(p, solver, at.levels, why);
                    }
                    local::Minimum::Better(better) => {
                        *c = better;
                        continue;
                    }
                }
            }
            // Descent can disprove a local minimum even when the
            // coefficient comparison was inconclusive. A positive
            // verdict still needs that proof on the final candidate.
            // A point violating the written equations has failed
            // verification. A point satisfying them but obtained on
            // different coefficients carries no optimality claim. If the
            // comparison is open, another search may still settle it.
            self.disputed = unchanged == Some(false) || self.disputed;
            let (ms, ss) = match written {
                Ok(false) if !collected => (12, 4),
                _ if unchanged != Some(true) => (7, 4),
                Ok(true) if collected => (2, 1),
                Ok(_) => (12, 4),
                Err(why) => return Err(why),
            };
            return Ok((ms, ss, at.levels));
        }
        self.rejected(
            p,
            solver,
            primal::levels(p, &c.primal),
            "continued descent near successive stationary points",
        )
    }
}

/// Whether a point of another solver satisfies the equations, both as they
/// are written and with the coefficients that a solver sees.
pub(crate) fn as_written(p: &Problem, s: &Solve, x: &[f64]) -> Result<bool> {
    Ok(System::new(p, s)?.holds(p, x)?.is_some())
}

/// The part of a column by which IPOPT may end beside a bound that holds it.
const BESIDE: f64 = 1e-7;
/// A price this many times the distance to the bound says that it holds.
const HELD: f64 = 1e3;

impl System {
    /// The values at a point that satisfies all rows, as written and with
    /// the coefficients that a solver sees.
    fn holds(&mut self, p: &Problem, x: &[f64]) -> Result<Option<Primal>> {
        let Some(check) = self.inspect(p, x)? else {
            return Ok(None);
        };
        if !check.collected || !check.written? {
            return Ok(None);
        }
        let same = if p.rows.iter().all(|r| r.sense == "n" || r.affine.is_some()) {
            !crate::proof::changed(p, x)?
        } else {
            let claim = Claim::Minimum(&check.at.tolerances);
            quadratic::unchanged(p, &mut self.graph, x, claim) == Some(true)
        };
        Ok(same.then_some(check.at))
    }
}

/// IPOPT ends at 4e-9 or -5e-11 where a bound of zero holds a column. A
/// program that goes on with these levels, as in a share or in $x.l(i),
/// needs the bound itself.
///
/// The tolerance of 1e-6 cannot tell such a level from a quantity of 4e-9
/// that a row determines. So the equations decide by their own terms, and
/// the prices have to fit at the bound as well. Beside zero in x*log(x)
/// they do not.
fn at_bounds(p: &Problem, s: &Solve, mut found: Solution) -> Solution {
    if found.model_status != 2
        || (found.primal.len(), found.reduced.len()) != (p.cols.len(), p.cols.len())
        || found.duals.len() != p.rows.len()
    {
        return found;
    }
    let c = local::reported(p, s, &found);
    // No price tells which bounds hold if the objective is fixed.
    let blind = is_fixed(p) && is_rough(p, &c.primal);
    let mut held = beside_bounds(p, &c.primal);
    held.retain(|&j, &mut bound| {
        let price = if bound == p.cols[j].lo {
            c.lower_dual[j]
        } else {
            c.upper_dual[j]
        };
        blind || price > HELD * (c.primal[j] - bound).abs()
    });
    if held.is_empty() {
        return found;
    }
    let small = p.cols.len().max(p.rows.len()) <= local::SMALL;
    let direct = without_change(p, &c.primal, held.clone(), newton::NOTHING);
    let all = direct.len() == held.len();
    let moved = (!all && small).then(|| with_change(p, s, &c.primal, &held));
    let direct = || (!direct.is_empty()).then(|| placed(&c.primal, &direct));
    if let Some(x) = moved.flatten().or_else(direct)
        && let Ok(mut system) = System::new(p, s)
        && let Some(levels) = system.levels_with(p, &c, &x)
    {
        found.objective = found.objective.map(|_| x[0]);
        (found.primal, found.levels) = (x, levels);
    }
    found
}

fn is_beside(x: f64, bound: f64) -> bool {
    bound.is_finite() && (x - bound).abs() <= BESIDE * bound.abs().max(1.)
}

fn placed(x: &[f64], held: &BTreeMap<usize, f64>) -> Vec<f64> {
    let mut x = x.to_vec();
    for (&j, &bound) in held {
        x[j] = bound;
    }
    x
}

/// Those of the columns that can go to their bounds while all others stay:
/// every row that they are in still holds up to this part of its terms.
fn without_change(
    p: &Problem,
    x: &[f64],
    mut held: BTreeMap<usize, f64>,
    part: f64,
) -> BTreeMap<usize, f64> {
    let columns = |r: &Row| -> Vec<usize> {
        let steps = r.expression.iter().filter_map(|&step| match step {
            crate::algebra::Step::Column(j) => Some(j),
            _ => None,
        });
        steps.filter(|j| held.contains_key(j)).collect()
    };
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    let mut rows: Vec<_> = rows.map(|r| (r, columns(r))).collect();
    rows.retain(|(_, columns)| !columns.is_empty());
    loop {
        let to = placed(x, &held);
        let before = held.len();
        rows.retain(|(r, columns)| {
            let agrees = holds_on_the_way(r, x, &to, |j| held.contains_key(&j), part);
            if !agrees {
                for j in columns {
                    held.remove(j);
                }
            }
            agrees
        });
        if held.len() == before {
            return held;
        }
    }
}

/// Whether a row lets these columns go from x to their bounds. It holds
/// there by its own terms, and it cannot also hold at x with other values
/// of them, which are then a solution of their own. An inequality that does
/// not bind there has to notice nothing: in 1 =g= c*k the level 1/c counts.
fn holds_on_the_way(
    r: &Row,
    x: &[f64],
    to: &[f64],
    moves: impl Fn(usize) -> bool,
    part: f64,
) -> bool {
    r.evaluate(to).is_some_and(|at| {
        let value = r.accurate(to, &at);
        let inside = r.sense == "l" && value <= 0. || r.sense == "g" && value >= 0.;
        let same = || {
            r.evaluate(x)
                .is_some_and(|before| (r.accurate(x, &before) - value).abs() <= 1e-3 * value.abs())
        };
        inside && same()
            || newton::is_zero(r, to, &at, part) && complementarity::straight(r, x, to, moves)
    })
}

/// The solution beside x with these columns at their bounds. The others may
/// only follow in their last digits. If a row determines one of the columns,
/// there is no such solution.
fn with_change(p: &Problem, s: &Solve, x: &[f64], held: &BTreeMap<usize, f64>) -> Option<Vec<f64>> {
    let start = placed(x, held);
    let mut rest = p.clone();
    for (&j, &bound) in held {
        (rest.cols[j].lo, rest.cols[j].up) = (bound, bound);
    }
    let moves = |j: usize| held.contains_key(&j);
    let agrees = |r: &&Row, to: &[f64]| holds_on_the_way(r, x, to, moves, newton::NOTHING);
    let equations = p
        .rows
        .iter()
        .filter(|r| r.sense == "e" || r.sense != "n" && !agrees(r, &start));
    let at = newton::closest(&rest, equations, s.line, start.clone())?;
    let near =
        |(j, (a, b)): (usize, (&f64, &f64))| moves(j) || j == 0 || (a - b).abs() <= TOL * b.abs();
    let mut rows = p.rows.iter().filter(|r| r.sense != "n");
    (at.iter().zip(x).enumerate().all(near) && rows.all(|r| agrees(&r, &at))).then_some(at)
}

impl System {
    /// The levels of the rows if they and the prices of a candidate also
    /// hold at x, a point beside it.
    fn levels_with(&mut self, p: &Problem, c: &Candidate, x: &[f64]) -> Option<Vec<f64>> {
        let mut before = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(&c.primal, &mut before) {
            return None;
        }
        let at = self.holds(p, x).ok()??;
        let mut change = vec![0.; x.len()];
        let mut size = vec![1f64; x.len()];
        for ((&[i, j], new), old) in self.problem.jacobian.iter().zip(&at.jac).zip(before) {
            let (price, j) = (c.multipliers[i as usize], j as usize);
            change[j] += price * (new - old);
            size[j] = size[j].max((price * old).abs());
        }
        let fits = change.iter().zip(size).all(|(d, s)| d.abs() <= TOL * s);
        fits.then_some(at.levels)
    }
}

// A free row contributes no constraint to IPOPT. An undefined value at
// an otherwise successful iterate still precludes a solution. Failure to
// enclose a *defined* value remains an unsupported proof in inspect().
fn undefined_free_row(p: &Problem, x: &[f64]) -> bool {
    p.rows.iter().any(|r| {
        r.sense == "n"
            && r.affine.is_none()
            && crate::algebra::activity::value(&r.folded, x, r.line).is_err()
            && r.interval(x).is_none()
    })
}

/// How often the built-in solver goes on from a better point than its own.
const RESTARTS: usize = 4;

/// Verify a postsolved candidate on the original, unreduced problem `p`. The
/// verdict of the reduced search does not count: the point has to be feasible
/// and a strict optimum here, except along what presolve has proven to have
/// no effect.
fn verify_presolved(
    p: &Problem,
    s: &Solve,
    pr: &presolve::Presolve,
    restored: &mut Solution,
    seconds: f64,
) -> Result<bool> {
    let x = &restored.primal;
    let ok = restored.model_status == 2
        && restored.solve_status == 1
        && x.len() == p.cols.len()
        && x.iter().all(|v| v.is_finite())
        && !undefined_free_row(p, x)
        && crate::auglag::verify_supports(p, x)
        && decided(crate::auglag::verify_unchanged(p, x, true, s.line))? == Some(true)
        && quadratic::supports(p, restored)
        && (!ipopt::available() || decided(as_written(p, s, x))? == Some(true))
        && seconds > 0.
        && exact::unreduced(
            p,
            s,
            restored,
            pr.pins.iter().map(|v| v.pinned_col),
            seconds,
        );
    if ok {
        restored.levels = levels(p, x);
        restored.objective = restored.objective.map(|_| x[0]);
    }
    Ok(ok)
}

/// Candidate-generation fallback: solve the structurally presolved problem with
/// remaining budget, postsolve back, and always verify on the original `p`.
/// The first search keeps its result if that fails, and counts the iterations.
fn try_presolved(
    p: &Problem,
    s: &Solve,
    pr: &presolve::Presolve,
    started: Instant,
    mut first: Solution,
    mut run_solver: impl FnMut(&Problem) -> Result<Solution>,
) -> Result<Solution> {
    let left = || p.options.get("reslim").copied().unwrap_or(60.) - started.elapsed().as_secs_f64();
    let rem_s = left();
    let rem_it =
        p.options.get("iterlim").copied().unwrap_or(100_000.) - f64::from(first.iterations);
    if rem_s <= 0. || rem_it < 1. {
        return Ok(first);
    }
    let mut reduced = pr.reduced.clone();
    reduced.options.insert("reslim".into(), rem_s);
    reduced.options.insert("iterlim".into(), rem_it);
    let Some(red) = decided(run_solver(&reduced))? else {
        return Ok(first);
    };
    first.iterations = first.iterations.saturating_add(red.iterations);
    if let Some(mut restored) = pr.postsolve_solution(p, &red)
        && verify_presolved(p, s, pr, &mut restored, left())?
    {
        restored.iterations = first.iterations;
        return Ok(restored);
    }
    Ok(first)
}

/// Whether a search without a verdict leaves something to a presolved one.
fn is_open(p: &Problem, found: &Solution) -> bool {
    !matches!(found.model_status, 1..=5)
        && found.solve_status != 3
        && !is_fixed(p)
        && crate::proof::constant_objective(p).is_none()
}

/// The built-in solver, where a program asks for it by name or there is no
/// other. Its search cannot tell a table it did not balance from one without
/// a solution, and it may end at a saddle of several variables.
pub(crate) fn solve_auglag(p: &Problem, s: &Solve) -> Result<Solution> {
    let started = Instant::now();
    let found = solve_auglag_core(p, s)?;
    if is_open(p, &found) {
        let pr = presolve::Presolve::extract(p, true);
        let orig_n = p.rows.iter().filter(|r| r.sense != "n").count();
        let red_n = pr.reduced.rows.iter().filter(|r| r.sense != "n").count();
        if !pr.is_empty() && (!pr.pins.is_empty() || orig_n <= 1 || red_n > 1) {
            return try_presolved(p, s, &pr, started, found, |q| solve_auglag_core(q, s));
        }
    }
    Ok(found)
}

fn solve_auglag_core(p: &Problem, s: &Solve) -> Result<Solution> {
    let started = Instant::now();
    let limit = p.options.get("reslim").copied().unwrap_or(60.);
    let steps = p.options.get("iterlim").copied().unwrap_or(100_000.);
    let left = || limit - started.elapsed().as_secs_f64();
    let mut found = crate::auglag::solve(p, s)?;
    let beats = |y: &Vec<f64>, found: &Solution| crate::auglag::beats(p, s, y, &found.primal);
    if let Some(found) = exact::at_once(p, s, &found, 0.5 * left()) {
        return Ok(found);
    }
    let mut best = None;
    let mut next = p.clone();
    // The last pass only checks the point of the last restart.
    'passes: for pass in 0..=RESTARTS {
        let small = p.cols.len() <= local::DENSE;
        let better = match (found.model_status, found.solve_status) {
            (2, _) => None,
            (7, 1 | 4) if small => crate::auglag::beside(p, s, &found, left()),
            _ => break,
        };
        let mut unchecked = None;
        let mut ways = if let Some(better) = better {
            vec![better]
        } else {
            let spent = started.elapsed().as_secs_f64();
            let ways = local::descent(p, s, &found, spent, left());
            ways.unwrap_or_else(|why| {
                unchecked = Some(why);
                Vec::new()
            })
        };
        if ways.is_empty() {
            found.unchecked = unchecked;
            break;
        }
        (found.model_status, found.solve_status) = (7, 4);
        if pass == RESTARTS {
            break;
        }
        // The nearest points may bring it on by little each time. The last
        // search begins at the farthest one.
        if pass + 1 == RESTARTS {
            ways.reverse();
        }
        let mut elsewhere = None;
        for better in ways {
            let rest = steps - f64::from(found.iterations);
            if rest < 1. || left() <= 0. {
                break 'passes;
            }
            // Columns that hardly moved only make the next search longer.
            let moves = better.iter().zip(&found.primal);
            let moves = moves.map(|(a, b)| (a - b).abs());
            let most = moves.clone().fold(0., f64::max);
            let kept = moves.map(|d| d <= 1e-2 * most);
            let calm = kept.zip(better.iter().zip(&found.primal));
            let calm = calm.map(|(kept, (&a, &b))| if kept { b } else { a });
            let calm = Some(calm.collect()).filter(|y| beats(y, &found));
            for (v, x) in next.cols.iter_mut().zip(calm.unwrap_or(better)) {
                v.initial = x;
            }
            next.options.insert("iterlim".into(), rest);
            next.options.insert("reslim".into(), left());
            let mut second = crate::auglag::solve(&next, s)?;
            second.iterations += found.iterations;
            // From a point far down the search can end nowhere.
            if second.model_status == 2 || second.model_status == 7 && beats(&second.primal, &found)
            {
                found = second;
                continue 'passes;
            }
            found.iterations = second.iterations;
            if second.model_status == 7 {
                elsewhere.get_or_insert(second);
            }
        }
        // No search came back with a better point. Then the exact one counts,
        // and if that does not help either, the next may come back from there.
        let Some(elsewhere) = elsewhere else {
            break;
        };
        if best.is_none() {
            found = exact::refined(p, s, found, left());
            if found.model_status == 2 {
                break;
            }
            best = Some(std::mem::replace(&mut found, elsewhere));
        } else {
            found = elsewhere;
        }
    }
    separable::refute(p, s, &mut found, left());
    if found.model_status != 2 {
        found = separable::settle(p, s, found, left());
        if matches!(found.model_status, 2 | 5) {
            return Ok(found);
        }
    }
    let mut found = exact::refined(p, s, found, left());
    if let Some(mut best) = best
        && found.model_status != 2
        && !beats(&found.primal, &best)
    {
        best.iterations = found.iterations;
        found = best;
    }
    let found = dependent::built_in(p, s, &found, left()).unwrap_or(found);
    let found = exact::carried_on(p, s, found, left());
    let found = sharp(p, s, found, || newton::attempt(p, s).solution);
    Ok(if is_fixed(p) {
        at_bounds(p, s, found)
    } else {
        found
    })
}

/// Whether a row misses its limit by more than the tolerance, however large
/// its terms are.
fn misses(p: &Problem, x: &[f64]) -> bool {
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    rows.filter_map(|r| Some((r, crate::proof::written_range(p, r, x)?)))
        .any(|(r, [lo, hi])| r.sense != "g" && lo > TOL || r.sense != "l" && hi < -TOL)
}

/// With a fixed objective nothing but the equations confirms a point, and a
/// solver stops where they hold to 1e-6. In tiny units that can be far from
/// every solution. Then Newton's root counts, or there is no answer.
/// In large units the solvers also accept a small part of the terms, which
/// can hide a contradiction. There the solution beside the point counts.
fn sharp(
    p: &Problem,
    s: &Solve,
    mut found: Solution,
    root: impl FnOnce() -> Option<Solution>,
) -> Solution {
    if found.model_status != 2 || !is_fixed(p) {
        return found;
    }
    // The levels are reported within the bounds. A solver can end a small
    // part of the bound outside, which hides a contradiction, too.
    let reported = found.primal.iter().zip(&p.cols);
    let reported: Vec<_> = reported.map(|(x, v)| x.max(v.lo).min(v.up)).collect();
    if !found.refined && misses(p, &reported) {
        if let Some(mut beside) = newton::root_beside(p, s, &reported)
            && (beside.refined || !blurred(p, &beside.primal))
        {
            beside.iterations = found.iterations;
            return beside;
        }
        if let Some(mut root) = root() {
            root.iterations = root.iterations.saturating_add(found.iterations);
            return root;
        }
        (found.model_status, found.solve_status) = (7, 4);
        found.message = "The equations hold only to a small part of their terms, \
                         and no solution was found beside this point"
            .into();
        return found;
    }
    if found.refined || !blurred(p, &found.primal) {
        return found;
    }
    if let Some(mut root) = root() {
        root.iterations = root.iterations.saturating_add(found.iterations);
        return root;
    }
    (found.model_status, found.solve_status) = (7, 4);
    found.message = newton::ROUGH.into();
    found
}

/// Whether the built-in solver may follow IPOPT on a small model.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Second {
    /// IPOPT was requested by name.
    Never,
    /// IPOPT stands in for a local solver that is not there.
    AfterFailure,
    /// Automatic selection also looks for a better point beside a flat one.
    Always,
}

pub fn solve(
    p: &Problem,
    s: &Solve,
    second: Second,
    targets: Option<crate::IpoptTolerances>,
) -> Result<Solution> {
    // IPOPT cannot construct a problem with an empty interval. There
    // is no iterate or objective to write back when this happens.
    if let Some(v) = p.cols.iter().find(|v| v.lo > v.up) {
        return Ok(Solution {
            solver: "ipopt".into(),
            model_status: 5,
            solve_status: 1,
            message: format!(
                "Conflicting variable bounds on {}: [{}, {}]",
                v.name,
                crate::arithmetic::repr(v.lo),
                crate::arithmetic::repr(v.up)
            ),
            ..Solution::default()
        });
    }
    let started = Instant::now();
    let result = solve_core(p, s, second, targets)?;
    if s.kind != "cns" && !stops_early(p) && is_open(p, &result) {
        let pr = presolve::Presolve::extract(p, true);
        if !pr.is_empty() {
            return try_presolved(p, s, &pr, started, result, |q| {
                solve_core(q, s, second, targets)
            });
        }
    }
    Ok(result)
}

fn solve_core(
    p: &Problem,
    s: &Solve,
    second: Second,
    targets: Option<crate::IpoptTolerances>,
) -> Result<Solution> {
    let automatic = second != Second::Never;
    let started = Instant::now();
    let limit = p.options.get("reslim").copied().unwrap_or(60.);
    let scaling::Decision {
        mut result,
        flat,
        disputed,
    } = scaling::decide(p, s, automatic, targets, false)?;
    let left = || limit - started.elapsed().as_secs_f64();
    if disputed {
        return Ok(exact::early(p, s, result, true, left()));
    }
    if s.kind != "cns" && !stops_early(p) {
        // Often only the units of the model are in the way. This is much
        // shorter than the further searches.
        result = exact::early(p, s, result, false, 0.25 * left());
    }
    let apart = s.kind != "cns" && dependent::wanted(p, &result);
    let early = apart && dependent::affordable(p, &result);
    let mut spare = None;
    if early {
        spare = dependent::again(p, s, targets, &mut result, 0.25 * left())?;
        if spare
            .as_ref()
            .is_some_and(|c| dependent::bowl(p, s, &c.primal))
        {
            result = spare.take().unwrap_or(result);
        }
    }
    let mut fit_pending = false;
    if automatic
        && s.kind != "cns"
        && result.solver == "ipopt"
        && p.cols.len() <= local::SMALL
        && p.rows.len() <= local::SMALL
    {
        let search = automatic::Search {
            p,
            s,
            started,
            targets,
        };
        if result.model_status == 2 {
            if second == Second::Always {
                result = search.check_flat(result, flat)?;
            }
        } else if matches!(result.model_status, 5 | 6 | 7 | 12 | 14) && result.solve_status != 3 {
            // A confirmed spare already takes precedence over a new start.
            fit_pending = spare.is_none()
                && s.kind == "nlp"
                && !s.maximize
                && p.ipopt.is_empty()
                && matches!(
                    (result.model_status, result.solve_status),
                    (12, 2 | 4) | (7, 4)
                );
            result = search.retry(result, &mut fit_pending)?;
        }
    }
    let small = s.kind != "cns"
        && p.cols.len() <= 16
        && p.rows.len() <= local::SMALL
        && crate::proof::constant_objective(p).is_none();
    if small {
        result = crate::auglag::refined(p, s, result, left());
    }
    if apart && !matches!(result.model_status, 1..=4) {
        if !early {
            spare = dependent::again(p, s, targets, &mut result, left())?;
        }
        if small {
            spare = spare.map(|c| crate::auglag::refined(p, s, c, left()));
        }
        if let Some(mut found) = spare.filter(|c| c.model_status == 2) {
            found.iterations = found.iterations.max(result.iterations);
            result = found;
        }
    }
    // Let refinement and the saved solution settle feasible points first.
    if fit_pending && !matches!(result.model_status, 1..=4) {
        dependent::fit::retry(p, s, targets, started, &mut result);
        if small && result.model_status == 2 {
            result = crate::auglag::refined(p, s, result, left());
        }
    }
    if !stops_early(p) {
        separable::refute(p, s, &mut result, left());
    }
    if !stops_early(p) {
        result = separable::settle(p, s, result, left());
    }
    if s.kind != "cns" && !quadratic::supports(p, &result) {
        result.model_status = 7;
        result.solve_status = 4;
    }
    if s.kind != "cns" && !stops_early(p) {
        result = exact::refined(p, s, result, left());
    }
    Ok(result)
}

/// The ordinary verdict of IPOPT on a model in other units, without any
/// refinement. The caller repeats every check in the original units.
pub(crate) fn search(p: &Problem, s: &Solve, near_bound: bool) -> Result<Solution> {
    Ok(scaling::decide(p, s, false, None, near_bound)?.result)
}

/// A candidate in tiny objective units can seed a second search. It is
/// not a solution until that separately scaled attempt also succeeds.
pub(crate) enum Attempt {
    Final(Solution),
    /// A solver reached a conclusion on different coefficients. This
    /// verdict belongs after solver selection and cannot trigger a retry.
    Disputed(Solution),
    Flat(Solution),
    Rescale {
        first: Solution,
        scale: crate::auglag::ObjectiveScale,
        held: Option<local::Held>,
        limit: i32,
        /// The limit is lower than the one of the user.
        brief: bool,
    },
}

/// The iterations in other units after a restart has left the first point.
/// The objective may fall without end, but so slowly that only the limits of
/// the user would end the search.
const AGAIN: i32 = 1000;

/// An independent confirmation must start at the actual candidate, even
/// when IPOPT's usual interior push would move it away from a bound.
/// `held` is a proof about the same equations in other units.
pub(crate) fn solve_from(
    p: &Problem,
    s: &Solve,
    automatic: bool,
    targets: Option<crate::IpoptTolerances>,
    near_bound: bool,
    held: Option<local::Held>,
) -> Result<Attempt> {
    ipopt::ready().map_err(|why| Diagnostic::missing(s.line, why))?;
    if !opengams_native::precise::available() {
        return Err(Diagnostic::missing(
            s.line,
            "nonlinear verification needs system MPFR",
        ));
    }
    let mut system = System::new(p, s)?;
    system.held = held;
    if near_bound {
        system.limit.near_bound = true;
        system.limit.bound_relax = 0.;
    }
    if let Some(targets) = targets {
        system.limit.tol = targets.tol;
        system.limit.constr_viol_tol = targets.constr_viol_tol;
    }
    let second = automatic
        && s.kind != "cns"
        && p.cols.len() <= local::SMALL
        && p.rows.len() <= local::SMALL;
    if system.limit.iterations > 3000
        && (second
            || matches!(s.kind.as_str(), "nlp" | "dnlp")
                && p.ipopt.is_empty()
                && unreachable(p).is_some())
    {
        system.limit.iterations = 3000;
    }
    let start = p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
    if s.kind == "cns" {
        let c = system.root(p, s, &start)?;
        return square::finish(p, s, &mut system, c, automatic).map(Attempt::Final);
    }
    if let Some((row, price)) = crate::proof::constant_objective(p) {
        return system
            .equations(p, s, &start, row, price)
            .map(Attempt::Final);
    }
    let warm = automatic && s.kind == "dnlp" && p.ipopt.is_empty() && penalty_start(p, s);
    let result = optimize(&mut system, p, s, &start, warm)?;
    if system.disputed {
        return Ok(Attempt::Disputed(result));
    }
    if !matches!(result.model_status, 3 | 5)
        && (result.model_status == 2 || !system.descent)
        && !result.primal.is_empty()
    {
        use crate::auglag::ObjectiveUnits;
        match crate::auglag::ObjectiveScale::detect(p, &result.primal) {
            ObjectiveUnits::Small(scale) => {
                let again = system.iterations.saturating_add(AGAIN);
                let brief = system.improved && again < system.limit.iterations;
                return Ok(Attempt::Rescale {
                    first: result,
                    scale,
                    held: system.held.and_then(local::Held::in_other_units),
                    limit: if brief {
                        again
                    } else {
                        system.limit.iterations
                    },
                    brief,
                });
            }
            ObjectiveUnits::Plateau => {
                // A rounded objective needs a descent check in its own
                // units. Without one the point stands, but no claim.
                let better = crate::auglag::escape_plateau(
                    p,
                    s,
                    &result,
                    system.remaining(),
                    system.limit.iterations,
                );
                if let Some(mut better) = better
                    && let Some(at) = decided(system.primal(p, &better.primal))?
                    && quadratic::unchanged(
                        p,
                        &mut system.graph,
                        &better.primal,
                        Claim::Minimum(&at.tolerances),
                    ) == Some(true)
                {
                    better.levels = at.levels;
                    return Ok(Attempt::Final(better));
                }
                return Ok(Attempt::Final(Solution {
                    model_status: 7,
                    solve_status: 4,
                    ..result
                }));
            }
            ObjectiveUnits::Ordinary => {}
        }
    }
    Ok(if system.weak && result.model_status == 2 {
        Attempt::Flat(result)
    } else {
        Attempt::Final(result)
    })
}

// An equality defines the loss as a sum of nonnegative deviations.
// A large initial barrier pushes them off their bounds and can take
// the search across a kink into a different branch of the equations.
fn penalty_start(p: &Problem, s: &Solve) -> bool {
    !s.maximize
        && p.rows.iter().all(|r| r.sense == "e")
        && p.rows.iter().any(|r| {
            let Some(a) = &r.affine else {
                return false;
            };
            let Some(&cost) = a.terms.get(&0) else {
                return false;
            };
            let mut active = false;
            for (&j, &g) in &a.terms {
                if j == 0 {
                    continue;
                }
                let col = &p.cols[j];
                if col.lo != 0. || g.signum() == cost.signum() {
                    return false;
                }
                active |= col.initial <= 1e-6;
            }
            active
        })
}

/// Iterations of the first search before another one has its turn.
const PAUSE: i32 = 3000;

fn optimize(
    system: &mut System,
    p: &Problem,
    s: &Solve,
    start: &[f64],
    warm: bool,
) -> Result<Solution> {
    if let Some((c, levels)) = dependent::separate(p, s, system, start) {
        let mut result = solution(p, s, c, (2, 1), levels, system.iterations)?;
        result.degenerate = system.weak;
        result.unchecked = system.unchecked;
        return Ok(result);
    }
    let table = (!stops_early(p))
        .then(|| separable::Table::new(p, system))
        .flatten();
    let whole = system.limit;
    let paused = !stops_early(p);
    if paused {
        // Leave time for the search that suits a table, or for one in the
        // units of the quantities.
        if whole.iterations > 10 * PAUSE {
            system.limit.iterations = PAUSE;
        }
        system.limit.seconds *= 0.8;
    }
    system.hand_over = !stops_early(p);
    let mut c = if warm && system.limit.iterations > LOCAL_STEPS {
        let trial = system.candidate(p, start, true)?;
        if trial.status == 0 || system.remaining() == 0. {
            trial
        } else {
            system.polished(p, start)?
        }
    } else {
        system.polished(p, start)?
    };
    system.hand_over = false;
    let mut found = None;
    if c.status == ipopt::AT_ROUNDING {
        if let Some((better, levels)) = exact::proven(p, s, system, &c) {
            (c, found) = (better, Some(levels));
        } else {
            c = system.polished(p, start)?;
        }
    }
    let part = system.limit;
    let longer = Options {
        iterations: whole.iterations,
        ..part
    };
    // Every search has its turn before IPOPT uses the rest of the limits.
    for (next, again) in [(longer, !system.graph.quadratic()), (whole, false)] {
        if !paused || !matches!(c.status, 5 | -1 | -4 | -5) {
            break;
        }
        system.limit = whole;
        if let Some((better, levels)) = exact::proven(p, s, system, &c) {
            (c, found) = (better, Some(levels));
            break;
        }
        if let Some(table) = &table
            && let Some((better, levels)) = table.minimum(p, system, &[&c.primal, start])
        {
            (c, found) = (better, Some(levels));
            break;
        }
        system.limit = next;
        if system.remaining() > 0. && system.iterations < next.iterations {
            // Whether IPOPT finds an answer in the end depends on its whole
            // path, so the second turn repeats the first and goes on. On a
            // quadratic model it is quicker from here.
            let from = if again {
                // What is done twice counts once, so the path ends where it
                // would have ended without a pause.
                system.iterations = 0;
                start.to_vec()
            } else {
                c.primal
            };
            c = system.polished(p, &from)?;
        }
    }
    // IPOPT can stop at an infeasible point only because a large offset
    // of the objective row was not yet matched.
    if c.status == 2
        && let Some(point) = system.repaired(&c.primal)?
        && system.iterations < system.limit.iterations
        && system.remaining() > 0.
    {
        c = system.polished(p, &point)?;
    }
    system.limit = whole;
    if c.status != 0
        && let Some(table) = &table
    {
        // What IPOPT calls infeasible has to hold up to rounding.
        let strict = c.status == 2;
        if let Some((better, levels)) = table.minimum(p, system, &[&c.primal, start])
            && (!strict || separable::hold(p, &better.primal))
        {
            c = better;
            found = Some(levels);
        }
    }
    if found.is_none() {
        found = system.minimum_in_units(p, s, &mut c)?;
    }
    if c.status == 1
        && any_point_will_do(p, &c.primal)
        && decided(as_written(p, s, &c.primal))? == Some(true)
    {
        forget_prices(&mut c, s);
    }
    let undefined = c.status == 0 && undefined_free_row(p, &c.primal);
    let (model_status, solve_status, levels) = if let Some(levels) = found {
        (2, 1, levels)
    } else if c.status == 0 && !undefined {
        let verdict = match decided(system.verify(p, &mut c, Some(s)))? {
            Some(verdict) => verdict,
            // The equations cannot even be evaluated safely at the point.
            None => {
                let why = if system.iterations >= system.limit.iterations {
                    2
                } else if system.remaining() == 0. {
                    3
                } else {
                    4
                };
                (12, why, primal::levels(p, &c.primal))
            }
        };
        // The point of the solver can fail for other reasons as well.
        let other = table
            .filter(|_| verdict.0 != 2 && !system.descent && !system.disputed)
            .and_then(|table| table.minimum(p, system, &[&c.primal, start]));
        if let Some((better, levels)) = other {
            c = better;
            system.unchecked = None;
            (2, 1, levels)
        } else {
            verdict
        }
    } else {
        // Iteration, resource and evaluation failures still carry the
        // final iterate. It can seed another solve but is never optimal.
        let (ms, ss) = match c.status {
            0 if undefined => (12, 4),
            -1 => (12, 2),
            5 | -4 | -5 => (12, 3),
            -10 => (14, 6),
            -13 => (12, 5),
            1 => (7, 4),
            4 if system.proven_unbounded(p, s)? => (3, 1),
            2 if system.repaired(&c.primal)?.is_some() => (7, 4),
            2 => match system.infeasibility(p, &c.primal)? {
                (7, 4) if separable::contradictory(p, s, system.remaining().min(5.)) => (5, 1),
                verdict => verdict,
            },
            // A tiny search step (3) or a failed one (-3) is a numerical
            // stop. Keep the final iterate without treating it as a
            // stationary point. Another solver may still go on.
            _ => (12, 4),
        };
        // IPOPT echoes the input buffers if the first evaluation failed.
        if (ss == 5 && system.iterations == 0) || !c.primal.iter().all(|x| x.is_finite()) {
            return Ok(Solution {
                solver: "ipopt".into(),
                model_status: ms,
                solve_status: ss,
                iterations: system.iterations,
                ..Default::default()
            });
        }
        let levels = primal::levels(p, &c.primal);
        (ms, ss, levels)
    };
    let verdict = (model_status, solve_status);
    let mut result = solution(p, s, c, verdict, levels, system.iterations)?;
    result.degenerate = system.weak && model_status == 2;
    result.unchecked = system.unchecked;
    result.rejected = system.descent && model_status != 2;
    Ok(result)
}

/// Whether a point with tiny values misses an equation by a part of its own
/// terms. It can be far from every solution.
fn is_rough(p: &Problem, x: &[f64]) -> bool {
    newton::rough(p, x, p.rows.iter().filter(|r| r.sense == "e"))
}

/// Whether nothing says that a rough point stands for a solution, so that
/// the usual search has to go on.
///
/// A product that has to be zero always misses by all of its terms, as in
/// mu*(1 - leisure) with 4e-11 for a mu that its bound holds at 0. There
/// the point with such columns at their bounds has to meet the equations.
fn blurred(p: &Problem, x: &[f64]) -> bool {
    if !is_rough(p, x) {
        return false;
    }
    let held = without_change(p, x, beside_bounds(p, x), newton::ROUGHLY);
    held.is_empty() || is_rough(p, &placed(x, &held))
}

/// The columns beside a bound, with this bound.
fn beside_bounds(p: &Problem, x: &[f64]) -> BTreeMap<usize, f64> {
    let each = p.cols.iter().zip(x).enumerate().skip(1);
    let bound = |(j, (v, &x)): (usize, (&crate::generate::Column, &f64))| {
        let near = |b: &f64| x != *b && is_beside(x, *b);
        Some((j, [v.lo, v.up].into_iter().find(near)?))
    };
    each.filter_map(bound).collect()
}

/// Whether the objective is the same at every feasible point.
fn is_fixed(p: &Problem) -> bool {
    p.cols[0].lo == p.cols[0].up || crate::proof::constant_objective(p).is_some()
}

fn any_point_will_do(p: &Problem, x: &[f64]) -> bool {
    p.cols[0].lo == p.cols[0].up && !blurred(p, x)
}

/// Every feasible point of a fixed objective is as good, which prices of
/// zero show. So it does not matter that the solver ended with rough ones.
fn forget_prices(c: &mut Candidate, s: &Solve) {
    c.multipliers.fill(0.);
    c.lower_dual.fill(0.);
    c.upper_dual.fill(0.);
    let objective = if s.maximize {
        &mut c.upper_dual
    } else {
        &mut c.lower_dual
    };
    objective[0] = 1.;
    c.status = 0;
}

/// Marginals are derivatives of the objective in the model's own sense.
fn solution(
    p: &Problem,
    s: &Solve,
    c: Candidate,
    (model_status, solve_status): (u8, u8),
    levels: Vec<f64>,
    iterations: i32,
) -> Result<Solution> {
    let mut solution = Solution {
        solver: "ipopt".into(),
        model_status,
        solve_status,
        levels,
        iterations,
        ..Default::default()
    };
    if c.status == -10 {
        solution.message = TOO_FEW.into();
    }
    let sign = if s.maximize { -1. } else { 1. };
    solution.objective = Some(c.primal[0]);
    solution.reduced = c
        .lower_dual
        .iter()
        .zip(&c.upper_dual)
        .map(|(l, u)| sign * (l - u))
        .collect();
    let mut lam = c.multipliers.into_iter();
    for r in &p.rows {
        solution.duals.push(if r.sense == "n" {
            0.
        } else {
            -sign
                * lam
                    .next()
                    .ok_or_else(|| Diagnostic::gap(s.line, "missing IPOPT row multiplier"))?
        });
    }
    solution.primal = c.primal;
    Ok(solution)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::{Job, run};
    #[test]
    fn small_deviations_start_on_the_supplied_side_of_a_kink() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // There is a second local minimum at x=-1 with loss 0.0008.
        // On the supplied branch both deviations can vanish at x=5/49.
        let out = run(&Job {
            source: "variables x,z; positive variables a,b; equations e,f;
                x.lo=-1; x.l=0.1;
                e.. max(0,x)-0.02*x=e=0.1+a-b;
                f.. z=e=a+0.01*b;
                option dnlp=conopt; model m /all/; solve m using dnlp min z;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{s}");
        assert_eq!(s["solve_status"], 1, "{s}");
        assert!(
            (s["primal"][1].as_f64().unwrap() - 5. / 49.).abs() < 1e-7,
            "{s}"
        );
    }

    #[test]
    fn too_many_equations_are_the_reason_of_a_refusal() {
        if !ipopt::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; equations a,b,c,o; o..z=e=sqr(x)+sqr(y); a..x+y=e=60;
                b..x=e=41; c..y=e=5; model m/all/; option nlp=ipopt; solve m using nlp min z;"
                .into(),
            options: crate::Options {
                output: crate::Output::Summary,
                ..Default::default()
            },
        });
        assert_eq!(out["solves"][0]["solve_status_code"], 6, "{out}");
        assert_eq!(out["solves"][0]["message"], TOO_FEW);
    }
    /// A model from its source, to be minimized over z.
    pub(crate) fn generated(source: &str) -> (Problem, Solve) {
        let job = Job {
            source: format!("{source} model m/all/;"),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let s = Solve {
            name: "m".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        (crate::generate::generate(&rt, &s).unwrap().0, s)
    }

    #[test]
    fn the_search_in_own_units_leaves_the_last_word_to_the_equations() {
        if !opengams_native::precise::available() {
            return;
        }
        // It corrects v, a fifth off, in both models. Twice the equation of x
        // misses the last one by 0 or by 10 of 1e15.
        for (right, status) in [("1220148669186048", 2), ("1220148669186058", 7)] {
            let (p, s) = generated(&format!(
                "Variables z,v,y,x; Equations o,a,b,c,d; v.lo=1e-12; y.lo=1e-9; o.. z =e= 1;
                 a.. v =e= 4e-9*y**0.6; b.. v*y =e= 4e-9;
                 c.. 19*x =e= 610074334593024; d.. -38*x =e= -{right};"
            ));
            let level = |name: &str| match name {
                "z" => 1.,
                "v" => 5e-9,
                "y" => 1.2,
                _ => 32109175504896.,
            };
            let first = Solution {
                model_status: 2,
                solve_status: 1,
                primal: p.cols.iter().map(|v| level(&v.name)).collect(),
                duals: vec![0.; p.rows.len()],
                reduced: vec![0.; p.cols.len()],
                objective: Some(1.),
                ..Default::default()
            };
            let v = p.cols.iter().position(|v| v.name == "v").unwrap();
            let found = exact::refined(&p, &s, first, 10.);
            assert!((found.primal[v] / 4e-9 - 1.).abs() < 1e-9, "{found:?}");
            let found = sharp(&p, &s, found, || None);
            assert_eq!(found.model_status, status, "{right}: {found:?}");
        }
    }

    #[test]
    fn a_fixed_objective_does_not_excuse_a_point_that_is_rough_in_tiny_units() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "set i /1*15/; parameter g(i),b(i); g(i)=0.5+mod(ord(i)*7,11)/10;
                b('1')=9e-9; loop(i, b(i+1)=b(i)*g(i)); variables h(i),obj; equations o,a,r(i);
                o.. obj=e=1; a.. h('1')=e=b('1');
                r(i)$(ord(i)>1).. h(i)=e=g(i-1)*h(i-1)*(h(i-1)/b(i-1))**0.5;
                h.lo(i)=1e-15; h.l(i)=b(i)*(1+0.3*power(-1,ord(i))); model m/all/;
                option nlp=ipopt; solve m using nlp min obj;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{s}");
        // Passing the absolute check alone, the last level was 265,000.
        let last = s["primal"][15].as_f64().unwrap();
        assert!((last / 7.0614415872e-9 - 1.).abs() < 1e-6, "{last}");
    }

    #[test]
    fn a_product_that_has_to_be_zero_is_not_rough() {
        let (p, _) = generated(
            "variables x,mu,z; equations a,b,o; a.. mu*(1-x)=e=0; b.. x+mu=e=0.4; o.. z=e=0*x;
             mu.lo=0;",
        );
        let at = |x: f64, mu: f64| {
            let values = p.cols.iter().map(|v| match v.name.as_ref() {
                "x" => x,
                "mu" => mu,
                _ => 0.,
            });
            blurred(&p, &values.collect::<Vec<_>>())
        };
        assert!(!at(0.4, 4e-11));
        assert!(!at(0.4, -4e-11));
        // No bound explains this one.
        assert!(at(0.4, 1e-5));
        // Tiny levels that a constant determines do not vanish.
        let (p, _) = generated(
            "variables x,y,z; equations a,b,o; a.. x=e=9e-9; b.. y*x=e=2e-16; o.. z=e=0*x;
             x.lo=0; y.lo=0;",
        );
        let values = p.cols.iter().map(|v| if v.name == "x" { 1e-8 } else { 0. });
        assert!(blurred(&p, &values.collect::<Vec<_>>()));
    }

    #[test]
    fn a_column_that_a_bound_holds_ends_at_the_bound() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source:
                "set i /1*5/; parameter a(i) /1 -1, 2 0.4, 3 0.5, 4 -0.2, 5 9/; variables x(i),z;
                x.lo(i)=0; x.up('5')=0.3; x.l(i)=0.2; equations s,o; s.. sum(i,x(i))=e=1;
                o.. z=e=sum(i,sqr(x(i)-a(i)))+exp(x('2'))/10; model m/all/; option nlp=ipopt;
                solve m using nlp min z;"
                    .into(),
            ..Default::default()
        });
        let x = &out["solves"][0]["primal"];
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
        assert_eq!([&x[1], &x[4], &x[5]], [0., 0., 0.3], "{x}");
    }

    #[test]
    fn a_tiny_quantity_beside_its_bound_stays_if_a_row_asks_for_it() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // The last ones also hold at 0, which is another solution.
        for (rows, c) in [
            ("a.. c=e=2.6e-9*p; b.. d=e=1.3;", 2.6e-9),
            ("a.. c*p=e=2.6e-9; b.. d=e=1.3;", 2.6e-9),
            ("a.. c=g=2.6e-9*p; b.. d=e=1.3;", 2.6e-9),
            ("a.. p=e=1+c-2.6e-9; b.. p=e=1;", 2.6e-9),
            ("a.. c=e=1e9**0.5*c**1.5; b.. d=e=1.3;", 1e-9),
            ("a.. c=e=1e12**0.5*c**1.5; b.. d=e=1.3;", 1e-12),
            ("a.. c=e=0.5*d; b.. d=e=2*1e9**0.5*c**1.5;", 1e-9),
            ("a.. c=e=0.5*d; b.. d=e=2*1e12**0.5*c**1.5;", 1e-12),
        ] {
            let out = run(&Job {
                source: format!(
                    "variables z,c,d,p; equations a,b,o; c.lo=0; d.lo=0; c.l={c:e}; d.l=2*{c:e};
                     p.l=1; {rows} o.. z=e=sqr(p-1)+c; model m/all/; option nlp=ipopt;
                     solve m using nlp min z;"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 2, "{rows} {s}");
            let columns = s["columns"].as_array().unwrap();
            let at = columns.iter().position(|name| name[0] == "c").unwrap();
            let level = s["primal"][at].as_f64().unwrap();
            // IPOPT need not reach an inequality itself in these units.
            assert!((level / c - 1.).abs() < 0.1, "{rows} {level}");
        }
    }

    #[test]
    fn a_column_goes_to_its_bound_if_the_others_only_follow_in_their_last_digits() {
        let (p, s) =
            generated("variables z,a,b,c; equations r,o; c.lo=0; r.. a+b+c=e=0.75; o.. z=e=0*a;");
        let at = |c: f64| {
            let values = p.cols.iter().map(|v| match v.name.as_ref() {
                "a" => 0.5,
                "b" => 0.25 - c,
                "c" => c,
                _ => 0.,
            });
            values.collect::<Vec<_>>()
        };
        let c = p.cols.iter().position(|v| v.name == "c").unwrap();
        let held = BTreeMap::from([(c, 0.)]);
        let moved = |x: &[f64]| with_change(&p, &s, x, &held);
        assert!(without_change(&p, &at(2e-9), held.clone(), newton::NOTHING).is_empty());
        let x = moved(&at(2e-9)).unwrap();
        assert!(
            x[c] == 0. && (x.iter().sum::<f64>() - 0.75).abs() < 1e-15,
            "{x:?}"
        );
        // The others would have to change by more than their last digits.
        assert!(moved(&at(1e-3)).is_none());
    }

    #[test]
    fn auglag_does_not_confirm_a_rough_point_because_the_objective_is_fixed() {
        if !opengams_native::precise::available() {
            return;
        }
        let chain = |share: f64| {
            format!(
                "set i /1*15/; parameter g(i),b(i); g(i)=0.5+mod(ord(i)*7,11)/10; b('1')=9e-9;
                 loop(i, b(i+1)=b(i)*g(i)); variables obj,h(i); equations o,a,r(i); o.. obj=e=1;
                 a.. h('1')=e=b('1'); h.lo(i)=1e-15;
                 r(i)$(ord(i)>1).. h(i)=e=g(i-1)*h(i-1)*(h(i-1)/b(i-1))**0.5;
                 h.l(i)=b(i)*(1+{share}*power(-1,ord(i)));"
            )
        };
        let power = "variables obj,k,b,d; k.lo=0; k.l=2.4e-12; b.lo=1; b.l=1100; d.l=1000;
            equations o,ek,eb,ed; o.. obj=e=1; ek.. k=e=912870.929175*k**1.5;
            eb.. b*sqrt(b)=e=1000**1.5; ed.. d=e=2*b;"
            .to_string();
        for (model, last) in [
            (chain(0.001), 7.0614415872e-9),
            (chain(0.3), 7.0614415872e-9),
        ] {
            for solver in ["auglag", "auto"] {
                let out = run(&Job {
                    source: format!(
                        "{model} model m/all/; option nlp={solver}; solve m using nlp min obj;"
                    ),
                    ..Default::default()
                });
                let s = &out["solves"][0];
                assert_eq!(s["model_status"], 2, "{solver} {s}");
                let level = s["primal"][15].as_f64().unwrap();
                assert!((level / last - 1.).abs() < 1e-3, "{solver} {level}");
            }
        }
        for solver in ["auglag", "auto"] {
            let out = run(&Job {
                source: format!(
                    "{power} model m/all/; option nlp={solver}; solve m using nlp min obj;"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            let k = s["primal"][1].as_f64().unwrap();
            // Zero is a solution, too.
            let right = k.abs() < 1e-20 || (k / 1.2e-12 - 1.).abs() < 1e-3;
            assert!(s["model_status"] != 2 || right, "{solver} {k}");
        }
    }

    #[test]
    fn a_feasible_point_of_a_fixed_objective_needs_no_prices() {
        if !opengams_native::precise::available() {
            return;
        }
        for (level, want) in [(3., true), (3.01, false)] {
            let (p, mut s) = generated(&format!(
                "variables z,x,y; equations o,a,b; z.fx=0; x.l=2; y.l={level};
                 o.. z=e=0*x; a.. x*y=e=6; b.. sqr(x)*y=e=6*x;"
            ));
            for maximize in [false, true] {
                s.maximize = maximize;
                let mut system = System::new(&p, &s).unwrap();
                let mut c = Candidate {
                    status: 1,
                    primal: p.cols.iter().map(|v| v.initial).collect(),
                    lower_dual: vec![7.; p.cols.len()],
                    upper_dual: vec![0.; p.cols.len()],
                    multipliers: vec![5.; p.rows.len()],
                    iterations: 1,
                    regularization: 0.,
                };
                forget_prices(&mut c, &s);
                let verdict = system.verify(&p, &mut c, None);
                assert_eq!(matches!(verdict, Ok((2, 1, _))), want, "{level}");
            }
        }
    }

    #[test]
    fn dependent_balances_do_not_leave_the_optimum_to_rounding() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // Which of these tables IPOPT leaves at a wrong point, with prices
        // near 1e14, depends on the processor. Each processor had some.
        let solve = |data: &str| {
            let source = format!(
                "set i /agr,ind,food,good,va,hh/, act(i) /agr,ind/; alias(i,j);
                table t(i,i)
                       agr  ind  food  good  va   hh
                agr              60
                ind                    92
                food   8    10                    45
                good   12   30                    48
                va     41   49
                hh                           93;
                {data} parameters total(i),share(i,j); set c(i,j); c(i,j)$t(i,j)=yes;
                total(j)=sum(i,t(i,j)); share(i,j)$(act(j) and t(i,j))=t(i,j)/total(j);
                variables x(i,j),a(i,j),y(i),e(i,j),z; equations shr(i,j),flow(i,j),col(j),row(i),gdp,cons,obj;
                shr(c(i,j))$act(j).. a(i,j)=e=share(i,j)+e(i,j);
                flow(c(i,j)).. x(i,j)=e=a(i,j)*y(j)$act(j)+(t(i,j)+e(i,j))$(not act(j));
                col(j).. y(j)=e=sum(c(i,j),x(i,j)); row(i).. y(i)=e=sum(c(i,j),x(i,j));
                gdp.. x('va','agr')+x('va','ind')=e=90; cons.. x('food','hh')+x('good','hh')=e=90;
                obj.. z=e=sum(c(i,j),sqr(e(i,j)/(share(i,j)$act(j)+t(i,j)$(not act(j)))));
                x.l(c)=t(c); a.l(i,j)=share(i,j); y.l(i)=total(i); y.lo(i)=1;
                model m/all/; m.holdfixed=1; option nlp=ipopt; solve m using nlp min z;"
            );
            run(&Job {
                source,
                ..Default::default()
            })
        };
        for data in [0, 4, 5, 8, 10, 26, 31, 57].map(|seed| match seed {
            0 => String::new(),
            _ => format!("option seed={seed}; t(i,j)$t(i,j)=round(t(i,j)*uniform(0.8,1.25),1);"),
        }) {
            let out = solve(&data);
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], 2, "{data} {out}");
            assert_eq!(result["solve_status"], 1);
            let prices = result["duals"].as_array().unwrap();
            assert!(
                prices
                    .iter()
                    .all(|v| v.as_f64().is_none_or(|v| v.abs() < 1e4)),
                "{prices:?}"
            );
            if data.is_empty() {
                let z = result["objective"].as_f64().unwrap();
                assert!((z - 0.004609261388874).abs() < 1e-10, "{z}");
            }
        }
    }

    #[test]
    fn vanishing_step_in_an_ill_scaled_valley_keeps_the_iterate_without_approval() {
        if !ipopt::available() {
            return;
        }
        let out = run(&Job {
            source: "set i /1*4/;variables y(i),z; y.lo(i)=-100; y.up(i)=100;
                y.l(i)=50*power(-1,ord(i)+1);equations f,a,b;
                f..z=e=1e6*(sqr(y('1')-1)+1e6*sqr(y('2')-2*y('1'))+
                    1e6*sqr(y('3')-sqr(y('2'))/10)+sqr(y('4')-y('3'))+1e9);
                a..sum(i,y(i))=g=2;b..y('1')*y('4')=l=50;
                model m/all/;option nlp=ipopt,iterlim=1000;solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 12, "{out}");
        assert_eq!(result["solve_status"], 4);
        assert_eq!(result["primal"].as_array().map(Vec::len), Some(5));
    }

    #[test]
    fn descent_refutes_an_inconclusive_high_degree_stationary_point() {
        if !ipopt::available() {
            return;
        }
        let out = run(&Job {
            source: "positive variable x; variable z; equation e;
                    e.. z=e=power(log(2+x),5)/(1+power(log(2+x)/1000,5));
                    model m/all/;option nlp=ipopt;solve m using nlp max z;"
                .into(),
            ..Default::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 7, "{out}");
        assert_eq!(result["solve_status"], 4);
        assert!(result["objective"].as_f64().is_some_and(|v| v.is_finite()));
    }

    #[test]
    fn a_free_objective_variable_leaves_no_violation() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // With z bounded the offset does decide.
        for (bound, status) in [("", 2), ("z.up=1e11;", 5)] {
            let out = run(&Job {
                source: format!(
                    "variables x,z; x.lo=1e-6; x.up=1000; x.l=0.1; {bound}
                     equation o; o.. z =e= 1000*(x-2*log(x))+1e12;
                     model m/all/; option nlp=ipopt; solve m using nlp min z;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{out}");
        }
    }

    #[test]
    fn a_refinement_settles_what_the_restarts_left_open() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (model, optimum) in [
            ("x.up=1e12; e.. z=e=log(x);", 1e12f64.ln()),
            ("x.up=1e12; e.. z=e=1e6+log(x);", 1e6 + 1e12f64.ln()),
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variable x; variable z; equation e; {model}
                     model m/all/; solve m using nlp max z;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], 2, "{out}");
            assert_eq!(result["primal"][1], 1e12);
            assert!((result["objective"].as_f64().unwrap() - optimum).abs() < 1e-9);
        }
    }

    #[test]
    fn a_rounded_constant_near_a_pole_keeps_the_verdict() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; x.l=0.5; equation e;
                    e.. z=e=sqr(log(1-x)-log(5e-4))+sqr(y);
                    model m/all/; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 2, "{out}");
        assert!((result["primal"][1].as_f64().unwrap() - 0.9995).abs() < 1e-9);
    }

    #[test]
    fn a_cancelled_coefficient_with_a_large_marginal_decides_nothing() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // The first slope is 1e-10 as written and 5e-10 in binary64.
        for (slope, lo, status) in [
            ("1e6*(sqrt(2)*sqrt(2)-2+1e-16)", 0., 7),
            ("1e9*(sqrt(2)*sqrt(2)-2+1e-16)", 0.5, 7),
            ("1e-3*sqrt(2)*sqrt(2)", 0., 2),
        ] {
            let bound = if lo == 0. { "1e-10" } else { "1e-7" };
            let out = run(&Job {
                source: format!(
                    "positive variables x,y; variable z; x.lo={lo}; x.up=1; equations f,g;
                     f.. z=e=x+0.01*sqr(x); g.. {slope}*x+y=l={bound};
                     model m/all/; option qcp=ipopt; solve m using qcp max z;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{slope}: {out}");
        }
    }

    #[test]
    fn a_constant_in_the_objective_does_not_excuse_a_lost_coefficient() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // As written the coefficient is 1e-10 and x = 1 is feasible. In
        // binary64 it is 5.4e-10, which stops x at 0.18.
        let lost = "1e6*(sqrt(2)*sqrt(2)-2+1e-16)*x+y=l=1e-10";
        let solve = |objective: &str, row: &str| {
            let out = run(&Job {
                source: format!(
                    "positive variables x,y; variables z,w; x.up=1; equations f,g,h;
                     g..{row}; {objective}; model m/all/; solve m using qcp max z;"
                ),
                ..Default::default()
            });
            assert!(out["solves"][0].is_object(), "{out}");
            out["solves"][0]["model_status"].clone()
        };
        let direct = "f..z=e=1e10+x+0.01*sqr(x); h..w=e=0";
        let chained = "f..z=e=w; h..w=e=1e10+x+0.01*sqr(x)";
        for objective in [direct, chained] {
            assert_eq!(solve(objective, lost), 7, "{objective}");
            assert_eq!(solve(objective, "0.3*x+y=l=0.1"), 2, "{objective}");
        }
    }

    #[test]
    fn a_time_limit_in_a_check_ends_only_the_solve() {
        if !ipopt::available() {
            return;
        }
        // Some of these limits run out while the end point is checked.
        for limit in 1..40 {
            let out = run(&Job {
                source: format!(
                    "set i/1*40/; variables x(i),z; equation f; scalar after;
                     f..z=e=sum(i,sqr(sqr(x(i))-ord(i)/9))+sum(i,x(i)*x(i++1))/50;
                     x.l(i)=0.1; model m/all/; m.reslim={limit}/2000;
                     solve m using nlp min z; after=1;"
                ),
                ..Default::default()
            });
            assert!(
                out["error"].is_null() && out["unsupported"].is_null(),
                "{out}"
            );
            assert!(out["solves"][0].is_object(), "{limit}: {out}");
        }
    }

    #[test]
    fn conflicting_bounds_have_no_candidate() {
        if !ipopt::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,z; x.lo=2; x.up=1; equation f; f.. z=e=sqr(x);
                model m/all/; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["solver"], "ipopt", "{out}");
        assert_eq!(s["model_status"], 5);
        assert_eq!(s["solve_status"], 1);
        assert_eq!(s["primal"], serde_json::json!([]));
        assert!(s["objective"].is_null());
    }
    #[test]
    fn tiny_slope_along_a_free_ray_disproves_a_bounded_neighborhood_check() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (extra, row) in [("", ""), ("x.lo=0;", ""), ("", "equation c; c..x=e=w;")] {
            let out = run(&Job {
                source: format!(
                    "variables x,w,y,z; {extra} equation f; f..z=e=sqr(y)-1e-11*x; {row} model m/all/; solve m using qcp minimizing z;"
                ),
                ..Default::default()
            });
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], 7, "{out}");
            assert_eq!(r["solve_status"], 4);
        }
    }

    #[test]
    fn a_free_row_keeps_its_domain_and_activity() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (row, value) in [
            ("x =l= inf", Some(1.)),
            ("inf =g= sqr(x)", Some(-1.)),
            ("-inf =l= 1/(x-1)", None),
            ("log(-x) =g= -inf", None),
        ] {
            let out = run(&Job {
                source: format!(
                    "variable x; x.l=-1; equations e,f; e..x=e=1; f..{row}; model m/all/; option nlp=ipopt; solve m using nlp min x;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["primal"][0], 1., "{out}");
            assert_eq!(result["duals"][1], 0.);
            if let Some(value) = value {
                assert_eq!(result["model_status"], 2);
                assert_eq!(result["equation_levels"][1], value);
            } else {
                assert_eq!(result["model_status"], 12);
                assert_eq!(result["solve_status"], 4);
                assert_eq!(result["equation_levels"][1], "UNDF");
            }
        }
    }

    #[test]
    fn constant_objective_tries_the_equations_and_keeps_a_local_failure() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        // At x=0 both formulations can fail locally. That result says
        // nothing about existence of a root elsewhere, e.g. near x=1.
        for (start, status) in [(0, 5), (1, 2)] {
            let out = run(&Job {
                source: format!(
                    "variables x,d; x.l={start}; equations f,o; f.. sqr(x)=e=4; o..d=e=0; model m/all/; option nlp=ipopt; solve m using nlp min d;"
                ),
                ..Default::default()
            });
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], status, "{out}");
            assert_eq!(r["solve_status"], 1);
            if status == 5 {
                assert_eq!(r["duals"], serde_json::json!([]));
                assert_eq!(r["primal"][1], 0.);
            } else {
                assert!((r["primal"][1].as_f64().unwrap() - 2.).abs() < 1e-8);
                assert_eq!(r["duals"][1], 1.);
            }
        }
    }

    #[test]
    fn singular_derivative_at_an_interrupted_point_has_no_level() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "variable x; x.l=1; equation e;e..sqrt(x)=e=0; option cns=ipopt; model m/all/; solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let first = &out["solves"][0];
        assert_eq!(first["model_status"], 12, "{out}");
        assert_eq!(first["solve_status"], 5);
        assert_eq!(first["primal"], serde_json::json!([]));
        assert_eq!(first["equation_levels"], serde_json::json!([]));
        assert_eq!(out["state"]["models"]["m"]["results"]["numinfes"], "NA");
    }

    #[test]
    fn impossible_linear_row_must_agree_with_the_source() {
        use crate::algebra::{Step::*, fold};
        use crate::arithmetic::Op;
        let mut p = Problem::default();
        p.cols.push(crate::generate::Column {
            name: "x".into(),
            key: vec![],
            lo: 0.,
            up: f64::INFINITY,
            initial: 0.,
            integer: false,
        });
        let expression = vec![Column(0), Number(2.), Binary(Op::Add)];
        let (affine, folded) = fold(&expression, 1).unwrap();
        p.rows.push(Row {
            name: "e".into(),
            key: vec![],
            sense: "l",
            expression,
            folded,
            affine,
            rhs: -2.,
            level_shift: 0.,
            line: 1,
            pair: None,
        });
        assert!(unreachable(&p).is_some());
        p.rows[0].sense = "g";
        assert!(unreachable(&p).is_none());
        p.rows[0].sense = "e";
        p.rows[0].expression.extend([Number(1.), Binary(Op::Sub)]);
        assert!(unreachable(&p).is_none());
        p.cols[0].lo = -3.;
        assert!(unreachable(&p).is_none());
    }
    #[test]
    fn rounded_square_activity_does_not_replace_the_interval_verdict() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "variables x,y; x.l=1;y.l=1; equations a,b; a..x=e=1;b..sqr(x)+1e16-1e16-y=e=0; model m/all/; option cns=ipopt;solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 16, "{out}");
        assert_eq!(out["solves"][0]["equation_levels"][1], -1.);
    }

    #[test]
    fn cancelled_columns_inside_a_square_can_be_dropped_exactly() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "variable x,y;y.fx=1; x.l=1;equation e;e..sqr(x+y-y)=e=1;model m/all/; option cns=ipopt; solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 16, "{out}");
        assert_eq!(out["solves"][0]["columns"].as_array().unwrap().len(), 1);
    }
    #[test]
    fn interrupted_points_feed_reporting_and_the_next_solve() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "variable x; x.l=1; equation e; e..sqr(x)=e=4; model m/all/; m.iterlim=0; solve m using cns; scalar failure,n,v; failure=m.solvestat; n=m.numinfes; v=m.suminfes; m.iterlim=100; solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let first = &out["solves"][0];
        assert_eq!(first["model_status"], 12, "{out}");
        assert_eq!(first["solve_status"], 2);
        assert_eq!(first["primal"][0], 1.);
        assert_eq!(first["equation_levels"][0], 1.);
        assert_eq!(out["state"]["params"]["n"]["records"][0][1], 1.);
        assert_eq!(out["state"]["params"]["v"]["records"][0][1], 3.);
        assert_eq!(out["solves"][1]["model_status"], 16);
    }
    #[test]
    fn solve_activity_and_equation_fields_have_distinct_constant_offsets() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out=run(&Job{source:"variable x; x.l=1.5; equation e; e.. sqr(x)+3=e=2*5+2; model m/all/; solve m using cns;".into(),..Default::default()});
        let row = &out["state"]["eqs"]["e"];
        let level = out["solves"][0]["equation_levels"][0].as_f64().unwrap();
        assert!((level - 12.).abs() < 1e-8, "{out}");
        assert_eq!(row["level"][0][1], level - 3.);
        assert_eq!(row["lower"][0][1], 9.);
        assert_eq!(row["upper"][0][1], 9.);
    }
    #[test]
    fn exact_zero_and_nonzero_solver_coefficient_preclude_optimality() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for factor in [
            "2*ncpvupow(0.1875,0.1875,0.5+((1e16+0.5)-1e16))",
            "-sqlog10(0.5+((1e16+0.5)-1e16),0.5)",
        ] {
            let out = run(&Job {
                source: format!(
                    "variables x,z; x.lo=1;x.up=2;x.l=1;equation obj;
                    obj..z=e=-0.1*(x-1)+(x-1)*({factor})+sqr(x-1);
                    model m/all/;solve m using qcp min z;"
                ),
                ..Default::default()
            });
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], 7, "{out}");
            assert_eq!(r["solve_status"], 4, "{out}");
            assert!((r["primal"][1].as_f64().unwrap() - 1.).abs() < 1e-6);
        }
    }

    #[test]
    fn quadratic_optima_require_convexity_and_unchanged_coefficients() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (expr, direction, accepted) in [
            ("sqr(x-2)", "min", true),
            ("-sqr(x-2)", "max", true),
            ("-sqr(x)", "min", false),
            ("sqr(x)-2*((1e16+1)-1e16)*sqr(x)", "min", false),
        ] {
            let out = run(&Job {
                source: format!(
                    "variables z,x; equation e; e.. z=e={expr}; model m/all/; solve m using qcp {direction} z;"
                ),
                ..Default::default()
            });
            if accepted {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 2, "{out}");
                assert!((r["primal"][1].as_f64().unwrap() - 2.).abs() < 1e-8);
                assert!((r["duals"][0].as_f64().unwrap() - 1.).abs() < 1e-8);
            } else if expr == "-sqr(x)" {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 3, "{out}");
                assert_eq!(r["solve_status"], 1);
                assert_eq!(r["solver"], "ipopt");
            } else {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 7, "{out}");
                assert_eq!(r["solve_status"], 4);
                assert_eq!(r["primal"][1], 0.);
            }
        }
    }
    #[test]
    fn a_single_active_branch_cannot_confirm_a_kink_in_automatic_mode() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; equation e; e.. z=e=sqr(x)+sqr(y)-max(0,4*x*y); x.lo=-1; x.up=1; y.lo=-1; y.up=1; model m/all/; solve m using dnlp min z;".into(),
            ..Default::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["solver"], "ipopt", "{out}");
        assert_eq!(result["model_status"], 2);
        assert_eq!(result["solve_status"], 1);
        let x = &result["primal"];
        for (i, expected) in [-2., -1., -1.].into_iter().enumerate() {
            assert!((x[i].as_f64().unwrap() - expected).abs() < 1e-8, "{out}");
        }
    }

    #[test]
    fn a_descent_check_stopped_at_the_model_limit_is_not_a_minimum() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; equation e; e.. z=e=sqr(x)+sqr(y)-max(0,4*x*y); x.lo=-1; x.up=1; y.lo=-1; y.up=1; option iterlim=5; model m/all/; solve m using dnlp min z;".into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{out}");
        assert_eq!(r["solve_status"], 2);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 5.);
    }

    #[test]
    fn a_rejected_bounded_point_keeps_the_last_iterate_without_claiming_optimality() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "positive variables x,y; x.up=4; y.up=1e9; equation e; e.. sqr(x)=g=2-((1+1e-16)*sqr(y)-sqr(y)); model m/all/; option nlp=ipopt; solve m using nlp min x;".into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{out}");
        assert_eq!(r["solve_status"], 4);
        assert!(r["primal"][0].is_number());
    }

    #[test]
    fn infeasibility_is_withheld_if_a_lost_square_can_restore_feasibility() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (rhs, ms, ss) in [
            ("2", 5, 1),
            ("2 - (10 + 1e-16 - 10)*sqr(y)", 6, 4),
            ("2 - (1e16 + 1 - 1e16)*10*sqr(max(0, 0.5 - x))", 6, 4),
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variables x,y; x.up=1; y.up=1e9; equation e; e.. sqr(x)=g={rhs}; model m/all/; option nlp=ipopt; solve m using nlp min x;"
                ),
                ..Default::default()
            });
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], ms, "{out}");
            assert_eq!(r["solve_status"], ss);
            assert!(r["primal"][0].is_number());
        }
    }

    #[test]
    fn square_solution_requires_the_written_equation() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (rhs, ok) in [("4", true), ("4+((1e16+1)-1e16)", false)] {
            let job = Job {
                source: format!(
                    "variable x; x.l=1; equation e; e.. sqr(x)=e={rhs}; model m/all/; solve m using cns;"
                ),
                ..Default::default()
            };
            let out = run(&job);
            if ok {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 16, "{out}");
                assert!((r["primal"][0].as_f64().unwrap() - 2.).abs() < 1e-9);
                assert!((r["equation_levels"][0].as_f64().unwrap() - 4.).abs() < 1e-9);
                assert!(r["duals"].as_array().unwrap().is_empty());
                assert_eq!(out["state"]["models"]["m"]["results"]["numnopt"], 0.);
            } else {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 16, "{out}");
                assert_eq!(r["solver"], "mcp");
                assert!((r["primal"][0].as_f64().unwrap() - 5f64.sqrt()).abs() < 1e-9);
                let explicit = run(&Job {
                    source: job.source.replace("solve m", "option cns=ipopt; solve m"),
                    ..Default::default()
                });
                assert_eq!(explicit["solves"][0]["model_status"], 12, "{explicit}");
                assert_eq!(explicit["solves"][0]["solve_status"], 4);
            }
        }
    }
}
