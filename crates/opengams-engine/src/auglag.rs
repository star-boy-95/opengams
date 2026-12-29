//! Built-in Powell–Hestenes–Rockafellar solver for continuous nonlinear
//! models. The inner solver works only with box constraints.
mod box_search;
mod escape;
mod objective;
use crate::arithmetic::compensated as sum;
use crate::generate::Column;
use crate::generate::{Problem, Row};
use box_search::Stop;
use objective::Objective;
use std::time::Instant;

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

    fn estimate_scale(&self, x: &[f64], probe: Option<&[f64]>) -> Option<f64> {
        let at = self.row.evaluate(x)?;
        let mut norm = maximum(at.gradient.values().copied());
        if norm < 1e-12
            && self.row.affine.is_none()
            && let Some(other) = probe.and_then(|y| self.row.evaluate(y))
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
            sign: if maximize { -1. } else { 1. },
            obj,
            bounds,
            constraints,
            scale: 1.,
            penalty: 10.,
        }
    }

    fn valid(&self, x: &[f64]) -> bool {
        x.iter().all(|v| v.is_finite())
            && self.obj.evaluate(self.p, self.sign, x).is_some()
            && self.constraints.iter().all(|c| c.row.evaluate(x).is_some())
    }

    fn augmented(&self, x: &[f64]) -> Option<Value> {
        let mut value = self.obj.evaluate(self.p, self.sign, x)?;
        let inverse = 1. / self.scale;
        value.f *= inverse;
        for g in &mut value.g {
            *g *= inverse;
        }
        for c in &self.constraints {
            let at = c.row.evaluate(x)?;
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
        for c in &self.constraints {
            let eval = c.row.evaluate(x)?;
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
        if !unconstrained {
            self.scale = objective_scale(&self.obj.evaluate(self.p, self.sign, &x)?.g);
            let probe = self.bounds.nudge(&x, 1., false);
            let probe = self.valid(&probe).then_some(probe.as_slice());
            for c in &mut self.constraints {
                c.scale = c.estimate_scale(&x, probe)?;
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
                let smaller = objective_scale(&self.obj.evaluate(self.p, self.sign, &x)?.g);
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
            let objective = self.obj.evaluate(self.p, self.sign, &x)?;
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
            for c in &mut self.constraints {
                let value = c.sign * c.row.evaluate(&x)?.value / c.scale;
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
        })
    }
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
}
