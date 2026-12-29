//! Built-in Powell–Hestenes–Rockafellar solver for continuous nonlinear
//! models. The inner solver works only with box constraints.
mod box_search;
mod confirm;
mod curvature;
mod descent;
mod escape;
mod identity;
mod joint;
mod objective;
mod offsets;
mod prices;
mod ray;
mod refine;
mod rounding;
mod stationarity;
mod uncertainty;
mod units;
mod verify;

use crate::arithmetic::compensated as sum;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Column;
use crate::generate::{Problem, Row};
use crate::results::Solution;
use box_search::Stop;
use objective::Objective;
use stationarity::Movement;
use std::time::Instant;
use units::{Coordinates, Point};

struct Clock {
    started: Instant,
    seconds: f64,
}

impl Clock {
    fn expired(&self) -> bool {
        self.started.elapsed().as_secs_f64() >= self.seconds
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
                && self.blowup(&x, &objective, initial.f, inner)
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
    fn finish(&self, out: Outcome, clock: &Clock, line: usize) -> Result<Solution> {
        let failed = || empty(13, 5, out.iterations);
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
        let evidence = verify::primal(self.p, x, &rows)?;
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
        let (mut model_status, mut solve_status) = if out.interrupt == Some(Stop::Time)
            || clock.expired()
        {
            stopped(3)
        } else if out.interrupt == Some(Stop::Limit) {
            stopped(2)
        } else if movement == Some(Movement::Unbounded) {
            (3, 1)
        } else if movement == Some(Movement::Descent) {
            (7, 1)
        } else if movement.is_none() {
            return Err(Diagnostic::gap(line, "cannot evaluate auglag descent"));
        } else if !evidence.feasible {
            (5, 1)
        } else if out.inner != Stop::Converged && !(out.inner == Stop::Stalled && out.norm <= 1e-5)
        {
            (7, 1)
        } else {
            match self.stationary(x, &rows, &duals, &reduced, clock) {
                Some(true) => (2, 1),
                Some(false) => (7, 1),
                None if clock.expired() => stopped(3),
                None => return Err(Diagnostic::gap(line, "cannot evaluate auglag stationarity")),
            }
        };
        if matches!(model_status, 2 | 3 | 5)
            && (!evidence.agrees || !verify::unchanged(self.p, x, model_status == 2, line)?)
        {
            (model_status, solve_status) = (7, 4);
        }
        for r in &mut reduced {
            if r.abs() < 1e-8 {
                *r = 0.;
            }
        }
        Ok(Solution {
            objective: Some(x[0]),
            primal: out.x,
            levels,
            duals,
            reduced,
            ..empty(model_status, solve_status, out.iterations)
        })
    }
}

/// Explicit solver selection only. Solver selection and any budget
/// sharing between backends belong to the caller.
pub(crate) fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    if !matches!(
        s.kind.as_str(),
        "nlp" | "qcp" | "dnlp" | "rminlp" | "rmiqcp"
    ) {
        return Err(Diagnostic::gap(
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
        return Err(Diagnostic::gap(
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
    let shifted = offsets::Offsets::new(p)?;
    let search = shifted.as_ref().map_or(p, |v| &v.p);
    let mut model = Model::new(search, s.maximize);
    let Some(out) = model.run(&clock, limit) else {
        return Ok(empty(13, 5, 0));
    };
    let first = model.finish(out, &clock, s.line)?;
    let mut solution = model.refine(first, &clock, limit, s)?;
    if let Some(shift) = shifted {
        shift.restore(p, &mut solution)?;
        if matches!(solution.model_status, 2 | 3 | 5)
            && (verify::restored(p, &solution.primal, solution.model_status == 5) != Some(true)
                || !verify::unchanged(p, &solution.primal, solution.model_status == 2, s.line)?)
        {
            solution.model_status = 7;
            solution.solve_status = 4;
        }
    }
    Ok(solution)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::{Step::*, fold};
    use crate::arithmetic::Op;

    fn problem(expression: Vec<crate::algebra::Step>) -> Problem {
        let (affine, folded) = fold(&expression, 1).unwrap();
        let cols = ["z", "x", "y"]
            .into_iter()
            .map(|name| crate::generate::Column {
                name: name.into(),
                key: vec![],
                lo: f64::NEG_INFINITY,
                up: f64::INFINITY,
                initial: 0.,
                integer: false,
            })
            .collect();
        Problem {
            cols,
            rows: vec![Row {
                name: "f".into(),
                key: vec![],
                sense: "e",
                expression,
                folded,
                affine,
                rhs: 0.,
                level_shift: 0.,
                line: 1,
                pair: None,
            }],
            ..Default::default()
        }
    }

    fn clock() -> Clock {
        Clock {
            started: Instant::now(),
            seconds: 60.,
        }
    }

    #[test]
    fn objective_elimination_and_active_price() {
        let mut p = problem(vec![Column(0), Column(1), Function("sqr"), Binary(Op::Sub)]);
        let expression = vec![Column(1), Number(2.), Binary(Op::Sub)];
        let (affine, folded) = fold(&expression, 1).unwrap();
        p.rows.push(Row {
            name: "demand".into(),
            sense: "g",
            rhs: 2.,
            expression,
            affine,
            folded,
            ..p.rows[0].clone()
        });
        let mut model = Model::new(&p, false);
        let point = model.run(&clock(), 1000).unwrap();
        assert_eq!(point.interrupt, None);
        assert!(point.iterations > 0);
        assert_eq!(point.inner, Stop::Converged);
        assert!(point.norm < TOL);
        assert!((point.x[1] - 2.).abs() < TOL);
        assert!((point.x[0] - 4.).abs() < 5. * TOL);
        assert_eq!(model.duals()[0], 1.);
        assert!((model.duals()[1] - 4.).abs() < 1e-4);
    }

    #[test]
    fn follows_descent_between_diagonals() {
        let mut p = problem(vec![
            Column(0),
            Column(2),
            Number(2.),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Sub),
            Function("sqr"),
            Number(0.1),
            Column(1),
            Function("sqr"),
            Binary(Op::Mul),
            Binary(Op::Sub),
            Binary(Op::Sub),
        ]);
        for c in &mut p.cols[1..] {
            c.lo = -1.;
            c.up = 1.;
        }
        let mut model = Model::new(&p, false);
        let point = model.run(&clock(), 1000).unwrap();
        assert!(point.x[0] < -1e-6);
    }

    #[test]
    fn singular_starts_are_repaired_before_the_first_iteration() {
        let mut p = problem(vec![Column(0), Column(1), Function("log"), Binary(Op::Sub)]);
        p.cols[1].lo = 0.;
        let mut model = Model::new(&p, true);
        let point = model.run(&clock(), 0).unwrap();
        assert_eq!(point.interrupt, Some(Stop::Limit));
        assert_eq!(point.iterations, 0);
        assert_eq!(point.x[1], 1.);
    }

    fn solve_source(source: &str) -> serde_json::Value {
        let out = crate::run(&crate::Job {
            source: source.into(),
            options: crate::Options {
                solver: Some("auglag".into()),
                ..Default::default()
            },
        });
        assert!(out["solves"][0].is_object(), "{out}");
        assert_eq!(out["solves"][0]["solver"], "auglag", "{out}");
        out
    }

    #[test]
    fn explicit_request_checks_levels_marginals_and_bounds() {
        if !opengams_native::precise::available() {
            return;
        }
        for (kind, sense, sign) in [("nlp", "min", 1.), ("qcp", "max", -1.), ("dnlp", "min", 1.)] {
            let out = solve_source(&format!(
                "variables x,z; x.up=2; equation f; f.. 2*z=e={sign}*sqr(x-3); model m/all/; solve m using {kind} {sense} z;"
            ));
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], 2, "{out}");
            assert_eq!(r["solve_status"], 1);
            assert_eq!(r["primal"][1], 2.);
            assert_eq!(r["objective"], 0.5 * sign);
            assert_eq!(r["duals"][0], 0.5);
            assert_eq!(r["reduced_costs"][1], -sign);
            assert_eq!(r["equation_levels"][0], 0.);
        }
    }

    #[test]
    fn interrupted_search_returns_its_iterate_and_no_optimum() {
        if !opengams_native::precise::available() {
            return;
        }
        for (option, status) in [("iterlim", 2), ("reslim", 3)] {
            let out = solve_source(&format!(
                "variables x,z; x.l=1; equation f; f.. z=e=sqr(x-3); model m/all/; m.{option}=0; solve m using nlp min z;"
            ));
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], 7, "{out}");
            assert_eq!(r["solve_status"], status);
            assert_eq!(r["primal"][1], 1.);
            assert_eq!(r["objective"], 4.);
            assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 0.);
        }
    }

    #[test]
    fn a_lost_linear_coefficient_blocks_both_verdicts() {
        if !opengams_native::precise::available() {
            return;
        }
        for rhs in ["((1e16+1)-1e16)*(1-x)", "3+3*((1e16+1)-1e16)*(1-x)"] {
            let out = solve_source(&format!(
                "variable x; x.up=1; equation e; e..x=g={rhs}; model m/all/; solve m using nlp min x;"
            ));
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], 7, "{out}");
            assert_eq!(r["solve_status"], 4);
        }
    }

    #[test]
    fn undefined_free_rows_are_evaluation_failures() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "Variable x; x.l=-1; Equations e,f; e..x=e=1; f..log(-x)=n=0; Model m/all/; Solve m using nlp min x;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 13, "{out}");
        assert_eq!(r["solve_status"], 5);
        assert!(r["primal"].as_array().unwrap().is_empty());
    }

    #[test]
    fn large_fixed_terms_leave_small_balances_intact() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "positive variable x; variables y,z; y.fx=1e16; equations b,o; b..y-x=e=1e16-1; o..z=e=x; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert_eq!(r["primal"][1], 1e16);
        assert_eq!(r["primal"][2], 1.);
        assert_eq!(r["objective"], 1.);
        assert_eq!(r["equation_levels"][0], 1e16);
        assert!((r["duals"][0].as_f64().unwrap() + 1.).abs() < 1e-6);
    }

    #[test]
    fn correct_an_expensive_balance_before_pricing_it() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "variables x,y,z; equations o,b,c; o..z=e=100*(10001*x+y+sqr(x)); b..x+y=e=1; c..x=g=0; y.l=1; y.lo=0; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert_eq!(r["objective"], 100.);
        assert!((r["duals"][2].as_f64().unwrap() - 1e6).abs() < 1e-6);
    }

    #[test]
    fn small_demand_is_not_a_free_relaxation() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "positive variables x,y,d; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..d=l=x+y; d.fx=1e-6; x.lo=1e-10; y.lo=1e-10; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() - 5000. / 3.).abs() < 1e-8);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 71.);
    }

    #[test]
    fn rescale_nonlinear_balances_then_recheck_in_original_units() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "positive variables x,y,d; variable z; equations o,b,p; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..x+sqr(x)+y-d=g=0; p..d=e=1e-6; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() - 1666.665611409696).abs() < 1e-6);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 74.);
    }

    #[test]
    fn joint_moves_restore_a_linked_balance() {
        if !opengams_native::precise::available() {
            return;
        }
        let mut p = problem(vec![
            Column(0),
            Column(1),
            Function("sqr"),
            Column(2),
            Function("sqr"),
            Binary(Op::Add),
            Binary(Op::Sub),
        ]);
        let expression = vec![
            Column(1),
            Column(2),
            Binary(Op::Add),
            Number(1.),
            Binary(Op::Sub),
        ];
        let (affine, folded) = fold(&expression, 1).unwrap();
        p.rows.push(Row {
            name: "balance".into(),
            rhs: 1.,
            expression,
            affine,
            folded,
            ..p.rows[0].clone()
        });
        let m = Model::new(&p, false);
        for (x, expected) in [([1., 0., 1.], false), ([0.5, 0.5, 0.5], true)] {
            let d = vec![(1, 1.), (2, -1.)];
            assert_eq!(m.joint(&x, &[(1, 1.)], d, &clock()), Some(expected));
        }
    }

    #[test]
    fn curvature_rules_out_saddles_and_unpriced_flat_axes() {
        if !opengams_native::precise::available()
            || opengams_native::dense::symmetric(vec![1.], 1).is_err()
        {
            return;
        }
        for (factor, pass) in [(1., true), (-1., false), (0., false)] {
            let p = problem(vec![
                Column(0),
                Column(1),
                Function("sqr"),
                Number(factor),
                Column(2),
                Function("sqr"),
                Binary(Op::Mul),
                Binary(Op::Add),
                Binary(Op::Sub),
            ]);
            let m = Model::new(&p, false);
            assert_eq!(m.curvature(&[0., 0., 0.], &clock(), 1), Some(pass));
        }
    }

    #[test]
    fn corroboration_must_fit_the_remaining_budget() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for limit in [3, 200] {
            let out = solve_source(&format!(
                "positive variable x; variable z; equations o,b; o..z=e=log(x); b..x=l=1e6; x.l=1e6; model m/all/; m.iterlim={limit}; solve m using nlp max z;"
            ));
            let r = &out["solves"][0];
            let used = out["state"]["models"]["m"]["results"]["iterusd"]
                .as_f64()
                .unwrap();
            assert!(used <= f64::from(limit));
            if limit == 3 {
                assert_eq!(r["model_status"], 7, "{out}");
            } else {
                assert_eq!(r["model_status"], 2, "{out}");
                assert!(used > 3.);
                assert_eq!(r["primal"][1], 1e6);
                assert_eq!(r["duals"][1], 1e-6);
            }
        }
    }

    #[test]
    fn divergence_needs_a_ray_in_the_model_as_written() {
        if !opengams_native::precise::available() {
            return;
        }
        for expr in ["x", "sqrt(x)", "sqr(x)", "abs(x)"] {
            let out = solve_source(&format!(
                "positive variable x; x.l=1; variable z; equation e; e.. z=e={expr}; model m/all/; solve m using nlp max z;"
            ));
            assert_eq!(out["solves"][0]["model_status"], 3, "{expr} {out}");
        }
        for expr in ["x/(1+x)", "sqrt(x)-1e-6*x", "x-exp(x/1e18)"] {
            let out = solve_source(&format!(
                "positive variable x; x.l=1; variable z; equation e; e.. z=e={expr}; model m/all/; solve m using nlp max z;"
            ));
            assert_ne!(out["solves"][0]["model_status"], 3, "{expr} {out}");
        }
    }

    #[test]
    fn inconclusive_near_bound_confirmation_keeps_the_refusal() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let out = solve_source(
            "positive variables x,y; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..sqr(0.4*sqrt(x)+0.6*sqrt(y))-1e-6=g=0; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
        );
        assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 1.);
    }

    #[test]
    fn repeated_columns_accumulate_their_slope_before_unit_conversion() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "positive variables x,y; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..x+sqr(x)+y-1e-6=g=0; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["reduced_costs"][1].as_f64().unwrap() + 111.46256923675537).abs() < 1e-4);
        assert!((r["reduced_costs"][2].as_f64().unwrap() - 111.46271657943726).abs() < 1e-4);
    }

    #[test]
    fn cancellation_cannot_hide_a_small_nonlinear_term_at_the_probe() {
        if !opengams_native::precise::available() {
            return;
        }
        for expr in [
            "sqr(1e-5*x)+1e16-1e16",
            "cos(sqr(1e-5*x)+1e16-1e16)",
            "sqr(sqr(1e-5*x)+1e16-1e16)",
        ] {
            let out = solve_source(&format!(
                "variables x,z; equation f; f..z=e={expr}; model m/all/; solve m using nlp min z;"
            ));
            assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
            assert_eq!(out["solves"][0]["solve_status"], 4);
        }
        let out = solve_source(
            "variables x,z; equation f; f..z=e=sqr(x)+(1e16-1e16); model m/all/; solve m using nlp min z;",
        );
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
    }

    #[test]
    fn lost_smooth_coefficient_at_a_zero_multiplier_refutes_either_claim() {
        if !opengams_native::precise::available() {
            return;
        }
        for sine in [true, false] {
            let mut p = problem(vec![
                Column(0),
                Column(1),
                Number(1.),
                Binary(Op::Sub),
                Number(-0.5),
                Number(1e16),
                Number(0.5),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Sub),
                Binary(Op::Add),
                Number(1.),
                Number(if sine { 0.2 } else { 0. }),
                SmoothMin(sine),
                Binary(Op::Mul),
                Column(1),
                Number(1.),
                Binary(Op::Sub),
                Function("sqr"),
                Binary(Op::Add),
                Binary(Op::Sub),
            ]);
            p.cols[1].lo = 1.;
            p.cols[1].up = 2.;
            p.cols[1].initial = 1.;
            let x = [0., 1., 0.];
            assert!(verify::supports(&p, &x));
            for local in [true, false] {
                assert!(!verify::unchanged(&p, &x, local, 1).unwrap());
            }
        }
    }

    #[test]
    fn independent_confirmation_preserves_a_small_near_bound_allocation() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let out = solve_source(
            "positive variables x,y,d; variable z; equations o,b,p; o..z=e=1e6*(x+y+(sqr(x)+2*sqr(y))/0.0001); b..x+y=e=d; p..d=e=0.0001; x.lo=1e-8; y.lo=1e-8; x.l=4e-5; y.l=6e-5; option iterlim=250; model m/all/; solve m using nlp min z;",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() - 500. / 3.).abs() < 1e-8);
        assert!((r["primal"][1].as_f64().unwrap() - 2e-4 / 3.).abs() < 1e-11);
        assert_eq!(r["primal"][3], 0.0001);
        assert!((r["duals"][1].as_f64().unwrap() - 7e6 / 3.).abs() < 0.1);
    }

    #[test]
    fn solver_centering_ignores_scaled_constants_in_reported_levels() {
        let mut p = problem(vec![
            Column(0),
            Number(2.),
            Column(1),
            Function("sqr"),
            Number(3.),
            Binary(Op::Add),
            Binary(Op::Mul),
            Binary(Op::Sub),
        ]);
        let r = &mut p.rows[0];
        r.level_shift = -6.;
        assert_eq!(units::solver_shift(r), Some(0.));
        assert_eq!(r.level_shift, -6.);
    }

    #[test]
    fn a_tiny_objective_needs_room_for_independent_scaled_confirmation() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for (limit, status) in [(20, 7), (40, 2)] {
            let out = solve_source(&format!(
                "positive variable x; variable z; equations o,b; o..z=e=1e-4*log(x); b..x=l=10; x.l=10; option iterlim={limit}; model m/all/; solve m using nlp max z;"
            ));
            assert_eq!(out["solves"][0]["model_status"], status, "{out}");
            assert!(
                out["state"]["models"]["m"]["results"]["iterusd"]
                    .as_f64()
                    .unwrap()
                    <= f64::from(limit)
            );
        }
    }

    #[test]
    fn repeated_nonlinear_coefficients_must_survive_collection() {
        if !opengams_native::precise::available() {
            return;
        }
        for expr in [
            "1e16*sqr(x)+sqr(x)-1e16*sqr(x)",
            "1e16*sqr(x)+x*x-1e16*sqr(x)",
            "1e16*sqr(x)+sqr(2*x)/4-1e16*sqr(x)",
            "1e16*(x*x)+power(x,2)-1e16*(x*x)",
            "sqr(1e16*sin(x)+sin(x)-1e16*sin(x))",
            "sqr(1e-5*x)*(1e16+1-1e16)",
        ] {
            let out = solve_source(&format!(
                "variables x,z; equation f; f..z=e={expr}; x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;"
            ));
            assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
            assert_eq!(out["solves"][0]["solve_status"], 4);
        }
        let out = solve_source(
            "variables x,z; equation f; f.. z=e=1e16*sqr(x)-1e16*sqr(x)+sqr(x); x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;",
        );
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
    }

    #[test]
    fn large_intermediate_products_retain_math_library_uncertainty() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = solve_source(
            "variables x,z; equation f; f..z=e=1e16*sin(x)-1e16*sin(x)+sin(x); x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;",
        );
        // The wider interval cannot establish feasibility, while MPFR
        // does not show a violation. Neither verdict is justified.
        assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
        assert_eq!(out["solves"][0]["solve_status"], 4);
    }
}
