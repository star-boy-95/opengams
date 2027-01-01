//! Built-in Powell–Hestenes–Rockafellar solver for continuous nonlinear
//! models. The inner solver works only with box constraints.
mod box_search;
mod confirm;
mod contradiction;
mod curvature;
mod descent;
mod escape;
mod identity;
mod joint;
pub(crate) mod objective;
mod offsets;
mod prices;
mod ray;
mod refine;
mod rounding;
mod saddle;
mod stationarity;
use crate::proof::{self, uncertainty};
mod units;
mod verify;

use crate::arithmetic::compensated as sum;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::Column;
use crate::generate::{Problem, Row};
use crate::results::Solution;
use box_search::Stop;
pub(crate) use confirm::smooth;
use objective::Objective;
pub(crate) use objective::linear_term;
pub(crate) use offsets::Offsets;
pub(crate) use refine::escape_plateau;
use stationarity::Movement;
pub(crate) use stationarity::least_squares;
use units::{Coordinates, Point};
pub(crate) use units::{ObjectiveScale, ObjectiveUnits, Sizes, change_units};
pub(crate) use verify::{supports as verify_supports, unchanged as verify_unchanged};

pub(crate) struct Clock {
    started: Instant,
    seconds: f64,
}

impl Clock {
    pub(crate) fn new(seconds: f64) -> Self {
        Self {
            started: Instant::now(),
            seconds,
        }
    }

    fn expired(&self) -> bool {
        self.started.elapsed().as_secs_f64() >= self.seconds
    }

    /// Give an auxiliary solve what is left, or None after the deadline.
    fn limit(&self, p: &mut Problem, steps: i32) -> Option<()> {
        let seconds = self.seconds - self.started.elapsed().as_secs_f64();
        p.options.insert("iterlim".into(), f64::from(steps));
        p.options.insert("reslim".into(), seconds);
        (steps > 0 && seconds > 0.).then_some(())
    }
}

struct Bounds<'a> {
    cols: &'a [Column],
    free: Vec<usize>,
}

impl<'a> Bounds<'a> {
    fn new(cols: &'a [Column], eliminated: bool) -> Self {
        let free = cols
            .iter()
            .enumerate()
            .filter_map(|(j, v)| (v.lo < v.up && !(eliminated && j == 0)).then_some(j))
            .collect();
        Self { cols, free }
    }
}

struct Value {
    f: f64,
    g: Vec<f64>,
}

impl Value {
    fn finite(&self) -> bool {
        self.f.is_finite() && self.g.iter().all(|v| v.is_finite())
    }
}

const TOL: f64 = 1e-6;
const MAX_PENALTY: f64 = 1e12;

struct Constraint<'a> {
    index: usize,
    row: &'a Row,
    /// Orient inequalities as g(x) <= 0.
    sign: f64,
    scale: f64,
    lambda: f64,
}

impl Constraint<'_> {
    fn equality(&self) -> bool {
        self.row.sense == "e"
    }

    fn price(&self, objective_scale: f64) -> f64 {
        (objective_scale / self.scale) * self.lambda
    }

    fn update(&mut self, value: f64) {
        let minimum = if self.equality() { -MAX_PENALTY } else { 0. };
        self.lambda = value.clamp(minimum, MAX_PENALTY);
    }

    fn estimate_scale(&self, x: &Point<'_>, probe: Option<&Point<'_>>) -> Option<f64> {
        let at = x.row(self.index, self.row)?;
        let mut norm = maximum(at.gradient.values().copied());
        if norm < 1e-12
            && self.row.affine.is_none()
            && let Some(other) = probe.and_then(|y| y.row(self.index, self.row))
        {
            norm = maximum(other.gradient.values().copied());
        }
        let size = norm.max(self.row.rhs.abs());
        Some(if size > 0. && size < 1. {
            size.max(1e-12)
        } else {
            at.value.abs().sqrt().clamp(1., 1e4).max(norm.min(1e6))
        })
    }
}

fn maximum(values: impl Iterator<Item = f64>) -> f64 {
    values.map(f64::abs).fold(0., f64::max)
}

fn objective_scale(g: &[f64]) -> f64 {
    sum(g.iter().map(|a| a * a)).sqrt().clamp(1., 1e6)
}

struct Model<'a> {
    p: &'a Problem,
    coords: Option<Coordinates<'a>>,
    sign: f64,
    obj: Objective,
    bounds: Bounds<'a>,
    constraints: Vec<Constraint<'a>>,
    scale: f64,
    penalty: f64,
}

#[derive(Default)]
struct Violations {
    raw: f64,
    scaled: f64,
    complementarity: f64,
}

struct Outcome {
    x: Vec<f64>,
    iterations: i32,
    norm: f64,
    inner: Stop,
    interrupt: Option<Stop>,
    unbounded: bool,
}

impl<'a> Model<'a> {
    fn new(p: &'a Problem, maximize: bool) -> Self {
        let obj = Objective::new(p);
        let bounds = Bounds::new(&p.cols, obj.row.is_some());
        // Preserve the reference accumulation order, equalities first.
        let mut constraints = Vec::new();
        for equality in [true, false] {
            for (index, row) in p.rows.iter().enumerate() {
                if Some(index) == obj.row || row.sense == "n" || (row.sense == "e") != equality {
                    continue;
                }
                constraints.push(Constraint {
                    index,
                    row,
                    sign: if row.sense == "g" { -1. } else { 1. },
                    scale: 1.,
                    lambda: 0.,
                });
            }
        }
        Self {
            p,
            coords: None,
            sign: if maximize { -1. } else { 1. },
            obj,
            bounds,
            constraints,
            scale: 1.,
            penalty: 10.,
        }
    }

    fn objective(&self, x: &[f64]) -> Option<Value> {
        self.obj
            .evaluate(self.p, self.sign, &Point::new(x, self.coords.as_ref()))
    }

    fn valid(&self, x: &[f64]) -> bool {
        let point = Point::new(x, self.coords.as_ref());
        x.iter().all(|v| v.is_finite())
            && self.obj.evaluate(self.p, self.sign, &point).is_some()
            && self
                .constraints
                .iter()
                .all(|c| point.row(c.index, c.row).is_some())
    }

    fn augmented(&self, x: &[f64]) -> Option<Value> {
        let point = Point::new(x, self.coords.as_ref());
        let mut value = self.obj.evaluate(self.p, self.sign, &point)?;
        let inverse = 1. / self.scale;
        value.f *= inverse;
        for g in &mut value.g {
            *g *= inverse;
        }
        for c in &self.constraints {
            let at = point.row(c.index, c.row)?;
            let inverse = 1. / c.scale;
            let residual = c.sign * at.value * inverse;
            let w = c.lambda + self.penalty * residual;
            if c.equality() {
                value.f += c.lambda * residual + 0.5 * self.penalty * residual * residual;
            } else if w > 0. {
                value.f += (w * w - c.lambda * c.lambda) / (2. * self.penalty);
            } else {
                value.f -= c.lambda * c.lambda / (2. * self.penalty);
                continue;
            }
            let price = w * c.sign * inverse;
            for (&j, &g) in at.gradient.iter() {
                if self.p.cols[j].lo < self.p.cols[j].up {
                    value.g[j] += price * g;
                }
            }
        }
        Some(value)
    }

    fn violations(&self, x: &[f64]) -> Option<Violations> {
        let mut out = Violations::default();
        let point = Point::new(x, self.coords.as_ref());
        for c in &self.constraints {
            let eval = point.row(c.index, c.row)?;
            let residual = c.sign * eval.value;
            let error = if c.equality() {
                residual.abs()
            } else {
                out.complementarity = out
                    .complementarity
                    .max(c.price(self.scale).abs() * (-residual).max(0.));
                residual.max(0.)
            };
            let norm = maximum(eval.gradient.values().copied());
            let raw = if norm > 0. && norm < 1. {
                error / norm
            } else {
                error
            };
            out.raw = out.raw.max(raw);
            out.scaled = out.scaled.max(error / c.scale);
        }
        Some(out)
    }

    fn duals(&self) -> Vec<f64> {
        let mut prices = vec![0.; self.p.rows.len()];
        if let Some(i) = self.obj.row {
            prices[i] = 1. / self.obj.coefficient;
        }
        for c in &self.constraints {
            prices[c.index] = -self.sign * c.sign * c.price(self.scale);
        }
        prices
    }

    fn run(&mut self, clock: &Clock, limit: i32) -> Option<Outcome> {
        let mut x = self.bounds.start(|x| self.valid(x))?;
        let unconstrained = self.constraints.is_empty();
        let initial = self.objective(&x)?;
        let mut unbounded = false;
        if !unconstrained {
            self.scale = objective_scale(&initial.g);
            let probe = self.bounds.nudge(&x, 1., false);
            let probe = self
                .valid(&probe)
                .then(|| Point::new(&probe, self.coords.as_ref()));
            let point = Point::new(&x, self.coords.as_ref());
            for c in &mut self.constraints {
                c.scale = c.estimate_scale(&point, probe.as_ref())?;
            }
        }
        let mut previous = f64::INFINITY;
        let mut iterations = 0;
        let mut inner = Stop::Limit;
        let mut norm = f64::INFINITY;
        let mut interrupt = None;
        let (mut saddles, mut nudges) = (0, 0);
        let outer_limit = if unconstrained { 10 } else { 60 };
        for outer in 0..outer_limit {
            if clock.expired() {
                interrupt = Some(Stop::Time);
                break;
            }
            let left = limit - iterations;
            if left <= 0 {
                interrupt = Some(Stop::Limit);
                break;
            }
            if !unconstrained && outer > 0 {
                let smaller = objective_scale(&self.objective(&x)?.g);
                if smaller < 0.5 * self.scale {
                    let ratio = self.scale / smaller;
                    for c in &mut self.constraints {
                        c.update(c.lambda * ratio);
                    }
                    self.scale = smaller;
                }
            }
            let (tol, budget) = if unconstrained {
                (1e-8, left.min(2000))
            } else {
                ((1e-4 / 3f64.powi(outer.min(20))).max(1e-10), left.min(300))
            };
            let search = self
                .bounds
                .minimize(x, |x| self.augmented(x), tol, budget, clock);
            iterations += search.iterations;
            x = search.x;
            inner = search.stop;
            norm = search.norm;
            if matches!(inner, Stop::Time | Stop::Undefined) {
                interrupt = Some(inner);
                break;
            }
            let objective = self.objective(&x)?;
            let v = self.violations(&x)?;
            let feasible = v.raw < TOL && v.scaled < TOL;
            if norm <= tol.max(TOL) && feasible && saddles < 2 {
                let trial = self.bounds.escape(&x, |y| self.augmented(y), clock);
                if clock.expired() {
                    interrupt = Some(Stop::Time);
                    break;
                }
                if let Some(y) = trial {
                    x = y;
                    saddles += 1;
                    continue;
                }
            }
            if v.raw < 1e-3
                && v.scaled < 1e-3
                && (inner == Stop::Diverging || x.iter().any(|a| a.abs() > 1e9))
                && self.blowup(&x, &objective, initial.f, inner, clock)
            {
                unbounded = true;
                break;
            }
            if v.raw.max(v.scaled) > 1e-4 && search.iterations <= 1 && norm < 1e-4 && nudges < 4 {
                let candidate = self.bounds.nudge(&x, 10f64.powi(nudges), false);
                nudges += 1;
                if self.valid(&candidate) {
                    x = candidate;
                    self.penalty = (self.penalty * 2.).min(MAX_PENALTY);
                    previous = f64::INFINITY;
                    continue;
                }
            }
            if feasible
                && v.complementarity <= 1e-5 * maximum(objective.g.into_iter()).max(1.)
                && norm < 1e-7
                && inner == Stop::Converged
            {
                break;
            }
            if iterations >= limit {
                interrupt = Some(Stop::Limit);
                break;
            }
            if unconstrained {
                if inner == Stop::Stalled {
                    break;
                }
                continue;
            }
            let point = Point::new(&x, self.coords.as_ref());
            for c in &mut self.constraints {
                let value = c.sign * point.row(c.index, c.row)?.value / c.scale;
                c.update(c.lambda + self.penalty * value);
            }
            if (v.raw > TOL || v.scaled > TOL) && v.scaled > 0.25 * previous {
                self.penalty = (self.penalty * 5.).min(MAX_PENALTY);
            }
            previous = v.scaled;
        }
        if interrupt.is_none() && !unbounded && !clock.expired() {
            self.finish_box_step(&mut x);
        }
        self.obj.recover(self.p, &mut x)?;
        Some(Outcome {
            x,
            iterations,
            norm,
            inner,
            interrupt,
            unbounded,
        })
    }
}

fn empty(model_status: u8, solve_status: u8, iterations: i32) -> Solution {
    Solution {
        solver: "auglag".into(),
        model_status,
        solve_status,
        iterations,
        ..Default::default()
    }
}

impl Model<'_> {
    /// An unproven miss stays open. `goes_on` marks it as a point from which
    /// this solver searches on. IPOPT would take that for a feasible one.
    fn finish(&self, out: Outcome, clock: &Clock, line: usize, goes_on: bool) -> Result<Solution> {
        let failed = || empty(12, 5, out.iterations);
        if out.interrupt == Some(Stop::Undefined) {
            return Ok(failed());
        }
        let x = &out.x;
        if out.unbounded && !clock.expired() {
            let (ms, ss) = if verify::unchanged(self.p, x, false, line)? {
                (3, 1)
            } else {
                (7, 4)
            };
            return Ok(Solution {
                objective: Some(x[0]),
                primal: out.x,
                ..empty(ms, ss, out.iterations)
            });
        }
        let Some(rows) = self
            .p
            .rows
            .iter()
            .map(|r| r.evaluate(x))
            .collect::<Option<Vec<_>>>()
        else {
            return Ok(failed());
        };
        let levels: Vec<_> = self
            .p
            .rows
            .iter()
            .zip(&rows)
            .map(|(r, a)| a.value + r.rhs)
            .collect();
        let duals = self.duals();
        let mut reduced = vec![0.; x.len()];
        reduced[0] = 1.;
        for (row, &d) in rows.iter().zip(&duals) {
            for (&j, &g) in row.gradient.iter() {
                reduced[j] -= d * g;
            }
        }
        if !duals
            .iter()
            .chain(&reduced)
            .chain(&levels)
            .all(|a| a.is_finite())
        {
            return Ok(failed());
        }
        // Where rows cannot be enclosed, no verdict stands.
        let evidence = decided(verify::primal(self.p, x, &rows))?;
        let enclosed = evidence.is_some();
        let evidence = evidence.unwrap_or(verify::Evidence {
            feasible: false,
            agrees: false,
        });
        let movement = if evidence.feasible
            && evidence.agrees
            && out.interrupt.is_none()
            && !clock.expired()
        {
            self.movement(x, &reduced, clock)
        } else {
            Some(Movement::Still)
        };
        let stopped = |ss| (if evidence.feasible { 7 } else { 6 }, ss);
        let mut local_check = None;
        let (mut model_status, mut solve_status) = if out.interrupt == Some(Stop::Time)
            || clock.expired()
        {
            stopped(3)
        } else if out.interrupt == Some(Stop::Limit) {
            stopped(2)
        } else if !enclosed {
            stopped(4)
        } else if movement == Some(Movement::Unbounded) {
            (3, 1)
        } else if movement == Some(Movement::Descent) {
            (7, 1)
        } else if movement.is_none() {
            stopped(4)
        } else if !evidence.feasible {
            if !evidence.agrees || self.contradict(x, &rows, clock) == Some(true) {
                (5, 1)
            } else {
                (if goes_on { 7 } else { 6 }, 4)
            }
        } else if out.inner != Stop::Converged && !(out.inner == Stop::Stalled && out.norm <= 1e-5)
        {
            (7, 1)
        } else {
            match self.stationary(x, &rows, &duals, &reduced, &mut local_check, clock) {
                Some(true) => (2, 1),
                Some(false) => (7, 1),
                None if clock.expired() => stopped(3),
                None => stopped(4),
            }
        };
        if model_status == 2 && self.axis_descent(x, clock) {
            (model_status, solve_status) = (7, 4);
        }
        if matches!(model_status, 2 | 3 | 5)
            && (!evidence.agrees || !verify::unchanged(self.p, x, model_status == 2, line)?)
        {
            (model_status, solve_status) = (7, 4);
        }
        // The last derivative or interval check can exhaust the clock.
        if solve_status == 1 && clock.expired() {
            (model_status, solve_status) = stopped(3);
        }
        for r in &mut reduced {
            if r.abs() < 1e-8 {
                *r = 0.;
            }
        }
        Ok(Solution {
            objective: Some(x[0]),
            primal: out.x,
            local_check,
            levels,
            duals,
            reduced,
            ..empty(model_status, solve_status, out.iterations)
        })
    }
}

/// Refine what another solver found in the original units, with the
/// budget its search has left. An inconclusive check leaves its verdict,
/// unless a feasible point refutes it: a small residual in the optimality
/// equations can hide a real gain along a nearly flat direction. A point
/// that replaces the first one has passed all checks of this solver.
pub(crate) fn refined(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let limit = p.options.get("iterlim").copied().unwrap_or(100000.) as i32;
    if first.primal.len() != p.cols.len() || first.iterations >= limit || seconds <= 0. {
        return first;
    }
    let clock = Clock {
        started: Instant::now(),
        seconds,
    };
    let m = Model::new(p, s.maximize);
    if m.obj.row.is_none() {
        return first;
    }
    let unchecked = first.unchecked.filter(|_| first.model_status == 2);
    let mut out = m.refine(first.clone(), &clock, limit, s).unwrap_or(first);
    out.unchecked = unchecked;
    if out.model_status == 2 && m.improving_direction(&out, &clock) {
        out.model_status = 7;
        out.solve_status = 4;
    }
    out
}

impl Model<'_> {
    /// A feasible witness refutes the proposed optimum even if the
    /// second search itself will not finish.
    fn improving_direction(&self, solution: &Solution, clock: &Clock) -> bool {
        let x = &solution.primal;
        if let Some(error) = self.balance_error(x, &solution.duals)
            && error > 0.
        {
            return self
                .centered_value(x)
                .is_some_and(|value| error > TOL * value.abs().max(1.));
        }
        self.nearby(x, clock).is_some_and(|trial| {
            self.improves(x, &trial, TOL) == Some(true) && verify::supports(self.p, &trial)
        })
    }
}

pub(crate) fn supported(p: &Problem, x: &[f64]) -> bool {
    x.len() == p.cols.len() && verify::supports(p, x)
}

/// A better point than a feasible one that is not confirmed, if a short
/// search beside it finds one. Such a point is a start and no solution.
pub(crate) fn beside(p: &Problem, s: &Solve, at: &Solution, seconds: f64) -> Option<Vec<f64>> {
    let clock = Clock {
        started: Instant::now(),
        seconds,
    };
    (at.primal.len() == p.cols.len()
        && at.duals.len() == p.rows.len()
        && proof::quadratic::supports(p, at))
    .then(|| Model::new(p, s.maximize).escape(at, &clock))
    .flatten()
}

/// Whether a point is feasible and better than another one.
pub(crate) fn beats(p: &Problem, s: &Solve, new: &[f64], old: &[f64]) -> bool {
    supported(p, new) && Model::new(p, s.maximize).improves(old, new, TOL) == Some(true)
}

pub(crate) fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    solve_inner(p, s, true)
}

/// A second opinion shares the original solve budget. The caller
/// decides which point to refine after comparing both candidates.
pub(crate) fn probe(p: &Problem, s: &Solve) -> Result<Solution> {
    solve_inner(p, s, false)
}

fn solve_inner(p: &Problem, s: &Solve, refine: bool) -> Result<Solution> {
    if !matches!(
        s.kind.as_str(),
        "nlp" | "qcp" | "dnlp" | "rminlp" | "rmiqcp"
    ) {
        return Err(Diagnostic::missing(
            s.line,
            "unsupported problem type for auglag",
        ));
    }
    if p.cols.is_empty() || s.objective.is_empty() {
        return Err(Diagnostic::gap(
            s.line,
            "auglag requires an objective variable",
        ));
    }
    if !opengams_native::precise::available() {
        return Err(Diagnostic::missing(
            s.line,
            "auglag verification needs system MPFR",
        ));
    }
    if p.cols.iter().any(|v| v.lo > v.up + 1e-9) {
        return Ok(empty(5, 1, 0));
    }
    if p.cols.iter().any(|v| v.lo > v.up) {
        return Err(Diagnostic::gap(s.line, "auglag nearly conflicting bounds"));
    }
    let clock = Clock {
        started: Instant::now(),
        seconds: p.options.get("reslim").copied().unwrap_or(60.),
    };
    let limit = p.options.get("iterlim").copied().unwrap_or(100000.) as i32;
    let shifted = Offsets::new(p)?;
    let search = shifted.as_ref().map_or(p, |v| &v.p);
    let mut model = Model::new(search, s.maximize);
    let Some(out) = model.run(&clock, limit) else {
        return Ok(empty(12, 5, 0));
    };
    let first = model.finish(out, &clock, s.line, refine)?;
    let mut solution = if refine {
        match decided(model.refine(first.clone(), &clock, limit, s))? {
            Some(refined) => refined,
            None => Solution {
                model_status: if first.model_status == 2 {
                    7
                } else {
                    first.model_status
                },
                solve_status: if first.model_status == 2 {
                    4
                } else {
                    first.solve_status
                },
                ..first
            },
        }
    } else {
        first
    };
    if let Some(shift) = shifted
        && decided(shift.restore(p, &mut solution, s.line))?.is_none()
    {
        (solution.model_status, solution.solve_status) = (12, 4);
    }
    // Refined and rescaled candidates need the same final check in
    // original units. First-order stationarity alone also holds at saddles.
    if !proof::quadratic::supports(p, &solution)
        || solution.model_status == 2
            && Model::new(p, s.maximize).minimum(&solution, &clock, s.line) != Some(true)
    {
        solution.model_status = 7;
        solution.solve_status = if clock.expired() { 3 } else { 4 };
    }
    Ok(solution)
}

#[cfg(test)]
mod tests;
