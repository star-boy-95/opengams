//! Convex quadratic models with Clarabel. The model is read exactly, proven
//! convex and written with second-order cones. A verdict rests on a bound
//! computed from the prices in rational arithmetic, not on the solver.
mod convex;
mod cuts;
mod proof;
mod quadratic;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::Problem;
use crate::rational::Q;
use crate::results::Solution;
use num_traits::{ToPrimitive, Zero};
use opengams_native::Limits;
use opengams_native::conic::{Cone, Conic, End, Point};
use quadratic::{Poly, Reading};
use std::time::Duration;

fn refused(message: String) -> Diagnostic {
    // As for every solver, this error has no place in the source.
    Diagnostic::new("SolverError", 0, 0, message)
}

/// g(x) = 0 or g(x) <= 0, without the row that defines the objective.
struct Constraint {
    row: usize,
    /// -1 for a >= row, which is stored with the opposite sign.
    side: f64,
    equality: bool,
    poly: Poly,
}

/// Minimize the objective subject to the constraints and the bounds. Fixed
/// columns are numbers here, and so is a column that only names the cost.
struct Model<'a> {
    p: &'a Problem,
    sign: f64,
    bounds: Vec<(f64, f64)>,
    /// The row that defines the objective, and its coefficient there.
    defined: Option<(usize, Q)>,
    objective: Poly,
    constraints: Vec<Constraint>,
    /// The value of a linear objective whose large constant the solver
    /// does not see.
    value: Option<Poly>,
    /// The worst of its rows.
    reading: Reading,
}

/// The place of a constraint in the rows of the conic model.
struct Place {
    first: usize,
    /// None for a linear row, else the scale of the cone.
    cone: Option<f64>,
}

struct Clock {
    started: Instant,
    seconds: f64,
}
impl Clock {
    fn left(&self) -> f64 {
        (self.seconds - self.started.elapsed().as_secs_f64()).max(0.)
    }
    fn until(&self, seconds: f64) -> Instant {
        Instant::now() + Duration::from_secs_f64(self.left().clamp(0., seconds))
    }
}

fn number(q: &Q) -> Result<f64> {
    q.to_f64()
        .filter(|v| v.is_finite())
        .ok_or_else(|| refused("Clarabel cannot represent a coefficient of the model".into()))
}

impl<'a> Model<'a> {
    fn new(p: &'a Problem, s: &Solve, bounds: Vec<(f64, f64)>) -> Result<Self> {
        let mut polys = Vec::with_capacity(p.rows.len());
        let mut reading = Reading::Exact;
        for r in &p.rows {
            polys.push(if r.sense == "n" {
                None
            } else {
                let (poly, found) = Poly::read(p, r, &bounds)?;
                reading = reading.max(found);
                Some(poly)
            });
        }
        let sign = if s.maximize { -1. } else { 1. };
        let mut uses = polys
            .iter()
            .enumerate()
            .filter_map(|(i, q)| q.as_ref().filter(|q| q.uses(0)).map(|q| (i, q)));
        let free = bounds[0] == (f64::NEG_INFINITY, f64::INFINITY);
        let defined = match (uses.next(), uses.next()) {
            (Some((i, q)), None) if free && p.rows[i].sense == "e" && !q.curved_in(0) => {
                q.linear.get(&0).map(|a| (i, a.clone()))
            }
            _ => None,
        };
        let mut value = None;
        let defined = if matches!(s.kind.as_str(), "lp" | "rmip") {
            // The reference keeps the row of a linear objective. Without
            // its constant the solver does not lose the other terms.
            if let Some((i, a)) = &defined
                && let Some(row) = polys[*i].as_mut()
                && number(&(&row.constant / a))?.abs() > 1e4
            {
                let mut rest = row.clone();
                rest.linear.remove(&0);
                value = Some(rest.scaled(&-a.recip()));
                row.constant = Q::zero();
            }
            None
        } else {
            defined
        };
        let mut bounds = bounds;
        if defined.is_some() {
            // The value follows from the row. Here it is out of the way.
            bounds[0] = (0., 0.);
        }
        let objective = if let Some((i, a)) = &defined {
            let mut rest = polys[*i].take().unwrap_or_default();
            rest.linear.remove(&0);
            let factor = Q::from_integer((-(sign as i32)).into()) / a.clone();
            rest.scaled(&factor)
        } else if bounds[0].0 == bounds[0].1 {
            Poly::default()
        } else {
            Poly::column(0, sign)
        };
        let constraints = polys
            .into_iter()
            .enumerate()
            .filter_map(|(row, q)| Some((row, q?)))
            .map(|(row, poly)| {
                let sense = p.rows[row].sense;
                let side = if sense == "g" { -1. } else { 1. };
                Constraint {
                    row,
                    side,
                    equality: sense == "e",
                    poly: if side < 0. {
                        poly.scaled(&Q::from_integer((-1).into()))
                    } else {
                        poly
                    },
                }
            })
            .collect();
        Ok(Self {
            p,
            sign,
            bounds,
            defined,
            objective,
            constraints,
            value,
            reading,
        })
    }

    fn name(&self, row: usize) -> &str {
        &self.p.rows[row].name
    }

    /// The conic model, and the place of every constraint in it. Columns
    /// keep their numbers: one without a use costs nothing and stays at a
    /// bound or at zero.
    fn compile(&self, clock: &Clock) -> Result<(Conic, Vec<Place>)> {
        let n = self.bounds.len();
        let mut out = Conic {
            cost: vec![0.; n],
            ..Conic::default()
        };
        if !self.objective.quadratic.is_empty() {
            let label = match &self.defined {
                Some((i, _)) => format!("objective equation {}", self.name(*i)),
                None => "objective".into(),
            };
            convex::prove(&self.objective.quadratic, &label, clock.until(20.))?;
            for (&[i, j], c) in &self.objective.quadratic {
                let c = number(c)?;
                out.quadratic
                    .push(([i, j], if i == j { 2. * c } else { c }));
            }
        }
        for (&j, c) in &self.objective.linear {
            out.cost[j] = number(c)?;
        }
        let entries = |q: &Poly| -> Result<Vec<(usize, f64)>> {
            q.linear.iter().map(|(&j, c)| Ok((j, number(c)?))).collect()
        };
        let mut factors = Vec::with_capacity(self.constraints.len());
        for c in &self.constraints {
            factors.push(if c.poly.quadratic.is_empty() {
                None
            } else if c.equality {
                return Err(refused(format!(
                    "Clarabel cannot solve nonconvex quadratic equality constraint {}",
                    self.name(c.row)
                )));
            } else {
                let label = format!("constraint {}", self.name(c.row));
                Some(convex::factor(&c.poly.quadratic, &label, clock.until(20.))?)
            });
        }
        let mut places: Vec<Option<Place>> = Vec::new();
        places.resize_with(self.constraints.len(), || None);
        // Equalities come first, then inequalities and at last the cones.
        for equality in [true, false] {
            let first = out.rows.len();
            for (c, place) in self.constraints.iter().zip(&mut places) {
                if c.equality != equality || !c.poly.quadratic.is_empty() {
                    continue;
                }
                *place = Some(Place {
                    first: out.rows.len(),
                    cone: None,
                });
                out.rows.push(entries(&c.poly)?);
                out.rhs.push(-number(&c.poly.constant)?);
            }
            for (j, &(lo, up)) in self.bounds.iter().enumerate() {
                if (lo == up) != equality {
                    continue;
                }
                if equality {
                    // The rows have its value already. A large one here
                    // would loosen the relative tolerances.
                    out.rows.push(vec![(j, 1.)]);
                    out.rhs.push(0.);
                    continue;
                }
                if lo.is_finite() {
                    out.rows.push(vec![(j, -1.)]);
                    out.rhs.push(-lo);
                }
                if up.is_finite() {
                    out.rows.push(vec![(j, 1.)]);
                    out.rhs.push(up);
                }
            }
            let count = out.rows.len() - first;
            if count > 0 {
                out.cones.push(if equality {
                    Cone::Zero(count)
                } else {
                    Cone::Nonnegative(count)
                });
            }
        }
        for ((c, place), factors) in self.constraints.iter().zip(&mut places).zip(factors) {
            let Some(factors) = factors else {
                continue;
            };
            let line = entries(&c.poly)?;
            let constant = number(&c.poly.constant)?;
            let scale = cone_scale(&factors, &line, constant).ok_or_else(|| {
                refused(format!(
                    "Clarabel cannot scale quadratic constraint {} without overflow",
                    self.name(c.row)
                ))
            })?;
            // |Fx|^2/2 + cx + d <= 0 is |(cx+d+1/2, Fx)| <= 1/2 - cx - d.
            let line: Vec<_> = line.iter().map(|&(j, v)| (j, v / scale)).collect();
            let constant = constant / scale;
            *place = Some(Place {
                first: out.rows.len(),
                cone: Some(scale),
            });
            out.cones.push(Cone::SecondOrder(factors.len() + 2));
            out.rows.push(line.clone());
            out.rhs.push(0.5 - constant);
            out.rows.push(line);
            out.rhs.push(-0.5 - constant);
            for f in factors {
                out.rows
                    .push(f.iter().map(|&(j, v)| (j, -v / scale.sqrt())).collect());
                out.rhs.push(0.);
            }
        }
        let places = places
            .into_iter()
            .collect::<Option<_>>()
            .ok_or_else(|| refused("Clarabel lost a constraint".into()))?;
        Ok((out, places))
    }

    /// The multiplier of every constraint, in the units of the model.
    fn prices(&self, places: &[Place], z: &[f64]) -> Vec<f64> {
        self.constraints
            .iter()
            .zip(places)
            .map(|(c, at)| {
                let u = match at.cone {
                    None => z[at.first],
                    Some(scale) => (z[at.first] + z[at.first + 1]) / scale,
                };
                if c.equality { u } else { u.max(0.) }
            })
            .collect()
    }

    /// The point with its fixed columns and the exact objective.
    fn point(&self, found: &[f64]) -> Option<Vec<f64>> {
        let mut x: Vec<f64> = found
            .iter()
            .zip(&self.bounds)
            .map(|(&x, &(lo, up))| match x {
                _ if lo == up => lo,
                _ if x.abs() < 1e-12 => 0.,
                _ => x,
            })
            .collect();
        if self.defined.is_some() {
            x[0] = self.sign * self.objective.value(&x)?.to_f64()?;
        } else if let Some(value) = &self.value {
            x[0] = value.value(&x)?.to_f64()?;
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }

    /// The marginals of the rows and columns as the language reports them.
    fn marginals(&self, x: &[f64], prices: &[f64]) -> Option<(Vec<f64>, Vec<f64>)> {
        let mut duals = vec![0.; self.p.rows.len()];
        if let Some((i, a)) = &self.defined {
            duals[*i] = a.recip().to_f64()?;
        }
        let clean = |v: f64, tol: f64| if v.abs() < tol { 0. } else { v };
        for (c, &u) in self.constraints.iter().zip(prices) {
            duals[c.row] = clean(-self.sign * c.side * u, 1e-11);
        }
        let mut reduced = vec![0.; x.len()];
        reduced[0] = 1.;
        for (r, &y) in self.p.rows.iter().zip(&duals) {
            if y != 0. {
                for (&j, &g) in r.evaluate(x)?.gradient.iter() {
                    reduced[j] -= y * g;
                }
            }
        }
        for v in &mut reduced {
            *v = clean(*v, 1e-10);
        }
        let mut all = duals.iter().chain(&reduced);
        all.all(|v| v.is_finite()).then_some((duals, reduced))
    }
}

/// Bring the line and the constant of a cone near one. Its two constants
/// of one half would otherwise swallow them.
fn cone_scale(factors: &[Vec<(usize, f64)>], line: &[(usize, f64)], constant: f64) -> Option<f64> {
    let largest = |v: &mut dyn Iterator<Item = f64>| v.fold(0f64, |a, b| a.max(b.abs()));
    let curve = largest(&mut factors.iter().flatten().map(|e| e.1));
    let rest = largest(&mut line.iter().map(|e| e.1).chain([constant]));
    let scale = if rest > 0. && curve / rest.sqrt() <= 1e100 {
        rest
    } else {
        rest.max(curve * curve)
    };
    let fits = line
        .iter()
        .map(|e| e.1)
        .chain([constant])
        .all(|v| (v / scale).is_finite());
    (scale > 0. && scale.is_finite() && fits).then_some(scale)
}

/// Say why a claim of the solver does not stand.
pub(crate) fn doubt(message: &mut String, claim: u8) {
    let claim = match claim {
        1 | 2 => "optimal",
        3 => "unbounded",
        4 => "infeasible",
        _ => return,
    };
    *message += &format!(
        "; the solver calls this {claim}, but only within its tolerances, and rational arithmetic does not confirm it. Give the variables bounds"
    );
}

fn verdict(model_status: u8, solve_status: u8, message: String) -> Solution {
    Solution {
        solver: "clarabel".into(),
        model_status,
        solve_status,
        message,
        ..Solution::default()
    }
}

/// The limits of the columns, or None if one has no value.
fn limits_of(p: &Problem, s: &Solve) -> Result<Option<Vec<(f64, f64)>>> {
    let mut bounds = Vec::with_capacity(p.cols.len());
    for v in &p.cols {
        if v.lo > v.up + 1e-9 {
            return Ok(None);
        }
        bounds.push(if v.lo > v.up {
            let middle = v.lo * 0.5 + v.up * 0.5;
            (middle, middle)
        } else {
            (v.lo, v.up)
        });
    }
    if bounds.is_empty() {
        return Err(Diagnostic::gap(s.line, "no objective column"));
    }
    Ok(Some(bounds))
}

fn clock(p: &Problem) -> Clock {
    Clock {
        started: Instant::now(),
        seconds: p.options.get("reslim").copied().unwrap_or(60.),
    }
}

fn limits(p: &Problem, clock: &Clock) -> Limits {
    Limits {
        time: Some(clock.left()),
        iterations: Some(p.options.get("iterlim").copied().unwrap_or(100000.) as i32),
        ..Limits::default()
    }
}

fn status_of(p: &Problem, m: &Model, found: &Point) -> String {
    let mut status = format!("Clarabel status: {}", found.status);
    if p.cols.len() == 1 && m.defined.is_some() && found.end == End::Solved {
        status += " (constant objective)";
    }
    status
}

const BOUNDS: &str = "Infeasible variable bounds";

/// The solver's answer to a linear model. The caller proves it.
pub(crate) fn linear(p: &Problem, s: &Solve) -> Result<Solution> {
    let clock = clock(p);
    let Some(bounds) = limits_of(p, s)? else {
        return Ok(verdict(4, 1, BOUNDS.into()));
    };
    let m = Model::new(p, s, bounds)?;
    let (conic, places) = m.compile(&clock)?;
    let found = conic
        .solve(&limits(p, &clock))
        .map_err(|why| Diagnostic::gap(s.line, why))?;
    let (ms, ss) = match found.end {
        End::Solved => (1, 1),
        End::Infeasible => (4, 1),
        End::Unbounded => (3, 1),
        End::Iterations => (7, 2),
        End::Time => (7, 3),
        End::Failed => (12, 4),
    };
    let mut out = verdict(ms, ss, status_of(p, &m, &found));
    out.iterations = found.iterations;
    if !matches!(found.end, End::Solved | End::Iterations | End::Time) {
        return Ok(out);
    }
    let Some(x) = m.point(&found.primal) else {
        (out.model_status, out.solve_status) = (14, 4);
        return Ok(out);
    };
    if ms == 1 {
        let prices = m.prices(&places, &found.prices);
        let Some((duals, reduced)) = m.marginals(&x, &prices) else {
            (out.model_status, out.solve_status) = (12, 4);
            return Ok(out);
        };
        (out.duals, out.reduced) = (duals, reduced);
    }
    out.objective = Some(x[0]);
    out.primal = x;
    Ok(out)
}

pub(crate) fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    if !opengams_native::precise::available() {
        return Err(Diagnostic::missing(
            s.line,
            "the checks of a quadratic solution need system MPFR",
        ));
    }
    let clock = clock(p);
    let Some(bounds) = limits_of(p, s)? else {
        return Ok(verdict(4, 1, BOUNDS.into()));
    };
    let m = Model::new(p, s, bounds)?;
    let (conic, places) = m.compile(&clock)?;
    let gap = |why| Diagnostic::gap(s.line, why);
    let found = conic.solve(&limits(p, &clock)).map_err(gap)?;
    let status = status_of(p, &m, &found);
    let mut out = match found.end {
        End::Solved | End::Iterations | End::Time => {
            let Some(x) = m.point(&found.primal) else {
                return Ok(verdict(14, 4, status));
            };
            let (ms, ss) = match found.end {
                End::Solved => (2, 1),
                End::Iterations => (7, 2),
                _ => (7, 3),
            };
            let prices = m.prices(&places, &found.prices);
            let mut out = verdict(ms, ss, status);
            if ms == 2 {
                if let Some(why) = m.refuted(&x, &prices, s, &clock) {
                    out.message += "; ";
                    out.message += &why;
                    (out.model_status, out.solve_status) = (7, 4);
                }
                if let Some((duals, reduced)) = m.marginals(&x, &prices) {
                    (out.duals, out.reduced) = (duals, reduced);
                }
            }
            out.objective = Some(x[0]);
            out.primal = x;
            out
        }
        End::Infeasible => {
            let proven = m.reading < Reading::Rounded
                && m.empty(&m.prices(&places, &found.prices), s, &clock);
            let (ms, ss) = if proven { (4, 1) } else { (7, 4) };
            let mut out = verdict(ms, ss, status);
            if !proven {
                doubt(&mut out.message, 4);
            }
            out
        }
        End::Unbounded => {
            // A direction says nothing without a point to start from.
            let search = Conic {
                quadratic: Vec::new(),
                cost: vec![0.; conic.cost.len()],
                ..conic
            };
            let start = search.solve(&limits(p, &clock)).map_err(gap)?;
            let (ms, ss) = match start.end {
                _ if m.reading == Reading::Rounded => (7, 4),
                End::Solved
                    if m.improves(s, &clock) == Some(true)
                        && m.point(&start.primal).is_some_and(|x| m.holds(&x, s)) =>
                {
                    (3, 1)
                }
                End::Infeasible if m.empty(&m.prices(&places, &start.prices), s, &clock) => (4, 1),
                _ => (7, 4),
            };
            let mut out = verdict(ms, ss, status);
            if ms == 7 {
                doubt(&mut out.message, 3);
            }
            out
        }
        End::Failed => verdict(12, 4, status),
    };
    out.iterations = found.iterations;
    if !out.primal.is_empty() {
        out.levels = crate::nonlinear::levels(p, &out.primal);
        let agrees = decided(crate::nonlinear::as_written(p, s, &out.primal))?;
        if out.model_status == 2
            && (agrees != Some(true) || !crate::proof::quadratic::supports(p, &out))
            && !m.satisfied(&out.primal)
        {
            (out.model_status, out.solve_status) = (7, 4);
            out.message += "; the equations as written do not confirm the point";
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests;
