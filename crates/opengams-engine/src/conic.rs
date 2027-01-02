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
use num_traits::{Signed, ToPrimitive, Zero};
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
    fn expired(&self) -> bool {
        self.left() == 0.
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
        // Build the column bounds slice once (O(N)) rather than per row (O(M*N)).
        let cols: Vec<_> = bounds
            .iter()
            .map(|&(lo, up)| crate::generate::Column {
                lo,
                up,
                ..crate::generate::Column::default()
            })
            .collect();
        let mut polys: Vec<Option<Poly>> = vec![None; p.rows.len()];
        let mut reading = Reading::Exact;
        // Read nonlinear rows first so unsupported operations bail out in O(1)
        // before scanning thousands of linear rows.
        for nonlinear in [true, false] {
            for (i, r) in p.rows.iter().enumerate() {
                if r.sense == "n" || r.affine.is_none() != nonlinear {
                    continue;
                }
                let (poly, found) = Poly::read(p, r, &bounds, &cols)?;
                reading = reading.max(found);
                polys[i] = Some(poly);
            }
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
            reading,
        })
    }

    fn name(&self, row: usize) -> &str {
        &self.p.rows[row].name
    }

    /// The conic model, the place of every constraint in it, and any power-of-two
    /// scaling applied to an objective below `small`. Columns keep their numbers: one
    /// without a use costs nothing and stays at a bound or at zero.
    fn compile(&self, clock: &Clock, small: f64) -> Result<(Conic, Vec<Place>, f64)> {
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
        // Scale a tiny objective by an exact power of two so Clarabel's
        // absolute gap tolerance (1e-10) does not stop far from the optimum.
        // Dual prices are divided back by `obj_scale` before rational verification.
        let obj_max = out
            .quadratic
            .iter()
            .map(|&(_, v)| v.abs())
            .chain(out.cost.iter().map(|v| v.abs()))
            .fold(0f64, f64::max);
        let obj_scale = if obj_max > 0. && obj_max < small {
            let exp = (-obj_max.log2().ceil() as i32).clamp(1, 900);
            let factor = 2f64.powi(exp);
            let fits = out.quadratic.iter().all(|&(_, v)| (v * factor).is_finite())
                && out.cost.iter().all(|&v| (v * factor).is_finite());
            if fits {
                for (_, v) in &mut out.quadratic {
                    *v *= factor;
                }
                for v in &mut out.cost {
                    *v *= factor;
                }
                factor
            } else {
                1.
            }
        } else {
            1.
        };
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
        Ok((out, places, obj_scale))
    }

    /// The multiplier of every constraint, in the units of the model.
    fn prices(&self, places: &[Place], z: &[f64], obj_scale: f64) -> Vec<f64> {
        self.constraints
            .iter()
            .zip(places)
            .map(|(c, at)| {
                let u = match at.cone {
                    None => z[at.first],
                    Some(scale) => (z[at.first] + z[at.first + 1]) / scale,
                } / obj_scale;
                if c.equality { u } else { u.max(0.) }
            })
            .collect()
    }

    /// The point with its fixed columns and the exact objective.
    fn point(&self, found: &[f64], unit: f64) -> Option<Vec<f64>> {
        let mut x: Vec<f64> = found
            .iter()
            .zip(&self.bounds)
            .enumerate()
            .map(|(j, (&x, &(lo, up)))| match x {
                _ if lo == up => lo,
                _ if x.abs() < if j == 0 { 1e-12 * unit } else { 1e-12 } => 0.,
                _ => x,
            })
            .collect();
        if self.defined.is_some() {
            x[0] = self.sign * self.objective.value(&x)?.to_f64()? + 0.;
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }

    /// The marginals of the rows and columns as the language reports them.
    /// `least` is the smallest cost of a linear model, or one.
    fn marginals(
        &self,
        x: &[f64],
        prices: &[f64],
        obj_scale: f64,
        least: Option<f64>,
    ) -> Option<(Vec<f64>, Vec<f64>)> {
        let mut duals = vec![0.; self.p.rows.len()];
        if let Some((i, a)) = &self.defined {
            duals[*i] = a.recip().to_f64()?;
        }
        let clean = |v: f64, tol: f64| if v.abs() < tol { 0. } else { v };
        let unit = least.unwrap_or(1.);
        let dual_tol = (1e-11 / obj_scale).min(1e-11 * unit);
        let red_tol = (1e-10 / obj_scale).min(1e-10 * unit);
        for (c, &u) in self.constraints.iter().zip(prices) {
            let mut price = clean(-self.sign * c.side * u, dual_tol);
            // Against a large coefficient, a small price of a binding row
            // of a linear model still moves a reduced cost.
            if price == 0. && u != 0. && least.is_some() {
                let row = &self.p.rows[c.row];
                let at = row.evaluate(x)?;
                let binding = c.equality || at.value.abs() <= 1e-7 * row.rhs.abs().max(1.);
                if binding && at.gradient.values().any(|g| (u * g).abs() >= red_tol) {
                    price = -self.sign * c.side * u;
                }
            }
            duals[c.row] = price;
        }
        let mut reduced = vec![0.; x.len()];
        let mut size = vec![0f64; x.len()];
        reduced[0] = 1.;
        size[0] = 1.;
        for (r, &y) in self.p.rows.iter().zip(&duals) {
            if y != 0. {
                for (&j, &g) in r.evaluate(x)?.gradient.iter() {
                    let term = y * g;
                    reduced[j] -= term;
                    size[j] = size[j].max(term.abs());
                }
            }
        }
        for (v, s) in reduced.iter_mut().zip(size) {
            *v = clean(*v, red_tol.max(1e-12 * s));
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
    // The proof measures the gap in the unit of any cost below one.
    let (conic, places, obj_scale) = m.compile(&clock, 1.)?;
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
    let unit = crate::proof::certificate::tiny_cost(p).unwrap_or(1.);
    let Some(x) = m.point(&found.primal, unit) else {
        (out.model_status, out.solve_status) = (14, 4);
        return Ok(out);
    };
    if ms == 1 {
        let prices = m.prices(&places, &found.prices, obj_scale);
        let Some((duals, reduced)) = m.marginals(&x, &prices, obj_scale, Some(unit)) else {
            (out.model_status, out.solve_status) = (12, 4);
            return Ok(out);
        };
        (out.duals, out.reduced) = (duals, reduced);
    }
    out.objective = Some(x[0]);
    out.primal = x;
    Ok(out)
}

/// Every column referenced in a row (including cancelled columns in `expression`).
fn row_columns(r: &crate::generate::Row) -> Vec<usize> {
    let mut cols = Vec::new();
    for j in r.columns() {
        cols.push(j);
    }
    for step in &r.expression {
        if let crate::algebra::Step::Column(j) = *step {
            cols.push(j);
        }
    }
    cols.sort_unstable();
    cols.dedup();
    cols
}

/// Remap column indices of a row into a connected subproblem.
fn remap_row(r: &crate::generate::Row, col_map: &[usize]) -> crate::generate::Row {
    let remap_steps = |steps: &[crate::algebra::Step]| -> Vec<crate::algebra::Step> {
        steps
            .iter()
            .map(|&step| match step {
                crate::algebra::Step::Column(j) => crate::algebra::Step::Column(col_map[j]),
                other => other,
            })
            .collect()
    };
    let affine = r.affine.as_ref().map(|a| {
        let mut out = crate::algebra::Affine::default();
        out.constant = a.constant;
        for (j, v) in a.ordered() {
            out = out.add(crate::algebra::Affine::column(col_map[j]).scaled(v), false);
        }
        out
    });
    crate::generate::Row {
        expression: remap_steps(&r.expression),
        folded: remap_steps(&r.folded),
        affine,
        pair: r.pair.map(|j| col_map[j]),
        ..r.clone()
    }
}

/// A QCP can bundle two independent blocks (such as primal and dual SVM
/// formulations in the same `Model / all /`), where only one block contains
/// the objective and the inactive block has a quadratic equality that is
/// already satisfied at its initial values or at zero.
///
/// Separate the connected component of column 0 only when a verified feasible
/// point exists for every inactive column and row.
struct Split {
    sub: Problem,
    active_cols: Vec<usize>,
    active_rows: Vec<usize>,
    inactive_point: Vec<f64>,
    inactive_rows: Vec<usize>,
}

/// Exact check that an inactive row holds at `x` under BOTH binary-input
/// directed intervals (`written_range`) and the decimal-rational `Poly`.
fn exact_inactive_row(
    p: &Problem,
    r: &crate::generate::Row,
    poly: Option<&Poly>,
    x: &[f64],
) -> bool {
    if r.sense == "n" {
        return r.evaluate(x).is_some();
    }
    let Some([lo, hi]) = crate::proof::written_range(p, r, x) else {
        return false;
    };
    let Some(q) = poly.and_then(|poly| poly.value(x)) else {
        return false;
    };
    match r.sense {
        "e" => lo == 0. && hi == 0. && q.is_zero(),
        "l" => hi <= 0. && !q.is_positive(),
        "g" => lo >= 0. && !q.is_negative(),
        _ => false,
    }
}

/// Prove an inactive polynomial equality has an exact real root in `[lo, up]`
/// of its uniquely-occurring column `col` via IVT under both binary-input
/// `written_range` and the decimal-rational `Poly`.
fn exact_ivt_equality(
    p: &Problem,
    r: &crate::generate::Row,
    poly: &Poly,
    x: &mut [f64],
    col: usize,
) -> bool {
    use crate::algebra::Step;
    use crate::arithmetic::Op;
    if exact_inactive_row(p, r, Some(poly), x) {
        return true;
    }
    let continuous = r.expression.iter().enumerate().all(|(k, step)| match step {
        Step::Number(_) | Step::Column(_) | Step::Absent(_) | Step::Neg | Step::Function("sqr")
        | Step::Binary(Op::Add | Op::Sub | Op::Mul) => true,
        Step::Binary(Op::Div) => matches!(r.expression.get(k.saturating_sub(1)), Some(Step::Number(v)) if *v != 0. && v.is_finite()),
        Step::Binary(Op::Pow) => matches!(r.expression.get(k.saturating_sub(1)), Some(Step::Number(v)) if matches!(*v, 0. | 1. | 2.)),
        _ => false,
    });
    let v = &p.cols[col];
    if !continuous || v.lo >= v.up {
        return false;
    }
    let bracket = |x: &mut [f64]| -> bool {
        let base = x[col];
        let eps = (1e-8 * base.abs().max(1.)).max(1e-12);
        let (x_lo, x_hi) = ((base - eps).max(v.lo), (base + eps).min(v.up));
        if x_lo >= x_hi {
            return false;
        }
        x[col] = x_lo;
        let (r1, q1) = (crate::proof::written_range(p, r, x), poly.value(x));
        x[col] = x_hi;
        let (r2, q2) = (crate::proof::written_range(p, r, x), poly.value(x));
        x[col] = base;
        matches!(
            (r1, r2, q1, q2),
            (Some([lo1, hi1]), Some([lo2, hi2]), Some(q1), Some(q2))
                if (hi1 <= 0. && lo2 >= 0. && !q1.is_positive() && !q2.is_negative())
                    || (lo1 >= 0. && hi2 <= 0. && !q1.is_negative() && !q2.is_positive())
        )
    };
    if bracket(x) {
        return true;
    }
    if let Some(at) = r.evaluate(x)
        && let Some(&g) = at.gradient.get(&col).filter(|g| **g != 0. && g.is_finite())
    {
        let next = (x[col] - at.value / g).clamp(v.lo, v.up);
        if next.is_finite() && (next - x[col]).abs() <= 1e-4 * x[col].abs().max(1.) + 1e-6 {
            x[col] = next;
        }
    }
    exact_inactive_row(p, r, Some(poly), x) || bracket(x)
}

fn separate_connected(p: &Problem, bounds: &[(f64, f64)]) -> Option<Split> {
    let (n, m) = (p.cols.len(), p.rows.len());
    if n <= 1 || m <= 1 {
        return None;
    }
    let mut adj = vec![Vec::<usize>::new(); n + m];
    let row_cols: Vec<Vec<usize>> = p
        .rows
        .iter()
        .enumerate()
        .map(|(i, r)| {
            let cols = row_columns(r);
            if r.sense != "n" {
                for &j in &cols {
                    adj[n + i].push(j);
                    adj[j].push(n + i);
                }
            }
            cols
        })
        .collect();
    let (mut seen, mut stack) = (vec![false; n + m], vec![0usize]);
    while let Some(node) = stack.pop() {
        if !std::mem::replace(&mut seen[node], true) {
            stack.extend(&adj[node]);
        }
    }
    let (active_col, active_row) = seen.split_at(n);
    let inactive_rows: Vec<usize> = (0..m)
        .filter(|&i| p.rows[i].sense != "n" && !active_row[i])
        .collect();
    let inactive_nonlinear = inactive_rows.iter().any(|&i| p.rows[i].affine.is_none());
    if inactive_rows.is_empty() || (!inactive_nonlinear && inactive_rows.len() <= 200) {
        return None;
    }
    // Decline separation if any inactive column has reversed raw bounds.
    if p.cols
        .iter()
        .enumerate()
        .any(|(j, v)| !active_col[j] && v.lo > v.up)
    {
        return None;
    }
    // Parse every inactive row as an exact decimal-rational Poly so binary and
    // decimal coefficient semantics must both agree before separating.
    let cols: Vec<_> = bounds
        .iter()
        .map(|&(lo, up)| crate::generate::Column {
            lo,
            up,
            ..crate::generate::Column::default()
        })
        .collect();
    let mut inactive_polys: Vec<Option<Poly>> = vec![None; m];
    for &i in &inactive_rows {
        let (poly, reading) = Poly::read(p, &p.rows[i], bounds, &cols).ok()?;
        if reading == Reading::Rounded {
            return None;
        }
        inactive_polys[i] = Some(poly);
    }
    let clamped_zero = |j: usize| 0f64.clamp(bounds[j].0, bounds[j].1);
    let inactive_bounds_ok = |x: &[f64]| {
        p.cols
            .iter()
            .enumerate()
            .all(|(j, v)| active_col[j] || (v.lo <= x[j] && x[j] <= v.up))
    };
    let all_exact = |x: &[f64]| {
        inactive_bounds_ok(x)
            && p.rows.iter().enumerate().all(|(i, r)| {
                active_row[i]
                    || (r.sense == "n" && row_cols[i].iter().any(|&j| active_col[j]))
                    || exact_inactive_row(p, r, inactive_polys[i].as_ref(), x)
            })
    };
    let try_init = || -> Option<Vec<f64>> {
        let mut init: Vec<f64> = p
            .cols
            .iter()
            .enumerate()
            .map(|(j, c)| {
                if active_col[j] {
                    clamped_zero(j)
                } else {
                    c.initial
                }
            })
            .collect();
        if !inactive_bounds_ok(&init) {
            return None;
        }
        if all_exact(&init) {
            return Some(init);
        }
        let mut use_count = vec![0usize; n];
        for &i in &inactive_rows {
            for &j in &row_cols[i] {
                use_count[j] += 1;
            }
        }
        let mut defining_col = vec![None::<usize>; m];
        for &i in &inactive_rows {
            let r = &p.rows[i];
            if r.sense == "e"
                && let Some(at) = r.evaluate(&init)
                && let Some(&col) = row_cols[i].iter().find(|&&j| {
                    !active_col[j]
                        && use_count[j] == 1
                        && p.cols[j].lo < p.cols[j].up
                        && at
                            .gradient
                            .get(&j)
                            .is_some_and(|g| *g != 0. && g.is_finite())
                })
            {
                defining_col[i] = Some(col);
            }
        }
        let mut non_def_count = vec![0usize; n];
        for &i in &inactive_rows {
            if defining_col[i].is_none() {
                for &j in &row_cols[i] {
                    non_def_count[j] += 1;
                }
            }
        }
        for &i in &inactive_rows {
            let poly = inactive_polys[i].as_ref()?;
            if defining_col[i].is_some() || exact_inactive_row(p, &p.rows[i], Some(poly), &init) {
                continue;
            }
            let r = &p.rows[i];
            if !matches!(r.sense, "l" | "g") {
                return None;
            }
            let [lo, hi] = crate::proof::written_range(p, r, &init)?;
            let qv = poly.value(&init)?.to_f64()?;
            let miss = if r.sense == "l" {
                hi.max(qv)
            } else {
                (-lo).max(-qv)
            };
            if !miss.is_finite() || miss <= 0. || miss > 1e-6 {
                return None;
            }
            let at = r.evaluate(&init)?;
            let sign = if r.sense == "l" { -1. } else { 1. };
            let repaired = row_cols[i].iter().any(|&j| {
                if active_col[j] || non_def_count[j] != 1 {
                    return false;
                }
                let Some(&g) = at.gradient.get(&j).filter(|g| **g != 0. && g.is_finite()) else {
                    return false;
                };
                let step = sign * (miss / g) * 2.;
                let next = init[j] + step;
                if step.abs() <= 1e-6 * init[j].abs().max(1.)
                    && p.cols[j].lo <= next
                    && next <= p.cols[j].up
                {
                    let old = init[j];
                    init[j] = next;
                    if exact_inactive_row(p, r, Some(poly), &init) {
                        return true;
                    }
                    init[j] = old;
                }
                false
            });
            if !repaired {
                return None;
            }
        }
        for (i, r) in p.rows.iter().enumerate() {
            if active_row[i] {
                continue;
            }
            if r.sense == "n" {
                if !row_cols[i].iter().any(|&j| active_col[j]) && r.evaluate(&init).is_none() {
                    return None;
                }
            } else if let Some(col) = defining_col[i] {
                let poly = inactive_polys[i].as_ref()?;
                if !exact_ivt_equality(p, r, poly, &mut init, col) {
                    return None;
                }
            } else if !exact_inactive_row(p, r, inactive_polys[i].as_ref(), &init) {
                return None;
            }
        }
        Some(init)
    };
    // Preserve a proven feasible start on disconnected blocks; otherwise fall back to zero.
    let inactive_point = try_init().or_else(|| {
        let zero: Vec<f64> = (0..n).map(clamped_zero).collect();
        all_exact(&zero).then_some(zero)
    })?;
    // Build the reduced active subproblem with column 0 staying at index 0.
    let mut active_cols = Vec::new();
    let mut col_map = vec![usize::MAX; n];
    for j in 0..n {
        if active_col[j] {
            col_map[j] = active_cols.len();
            active_cols.push(j);
        }
    }
    let mut active_rows = Vec::new();
    let mut sub_rows = Vec::new();
    for (i, r) in p.rows.iter().enumerate() {
        if active_row[i] || (r.sense == "n" && row_cols[i].iter().all(|&j| active_col[j])) {
            active_rows.push(i);
            sub_rows.push(remap_row(r, &col_map));
        }
    }
    let sub = Problem {
        cols: active_cols.iter().map(|&j| p.cols[j].clone()).collect(),
        rows: sub_rows,
        options: p.options.clone(),
        omitted: p.omitted.clone(),
        ..Problem::default()
    };
    Some(Split {
        sub,
        active_cols,
        active_rows,
        inactive_point,
        inactive_rows,
    })
}

pub(crate) fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    if !opengams_native::precise::available() {
        return Err(Diagnostic::missing(
            s.line,
            "the checks of a quadratic solution need system MPFR",
        ));
    }
    let Some(bounds) = limits_of(p, s)? else {
        return Ok(verdict(4, 1, BOUNDS.into()));
    };
    if let Some(split) = separate_connected(p, &bounds) {
        let sub_out = solve_connected(&split.sub, s)?;
        if sub_out.model_status == 4 {
            return Ok(sub_out);
        }
        if sub_out.model_status == 3 {
            // Confirm the inactive feasible point as written before reporting unbounded.
            let inactive_only = Problem {
                cols: p.cols.clone(),
                rows: split
                    .inactive_rows
                    .iter()
                    .map(|&i| p.rows[i].clone())
                    .collect(),
                options: p.options.clone(),
                omitted: p.omitted.clone(),
                ..Problem::default()
            };
            if decided(crate::nonlinear::as_written(
                &inactive_only,
                s,
                &split.inactive_point,
            ))? == Some(true)
            {
                return Ok(sub_out);
            }
            let mut doubted = verdict(7, 4, sub_out.message);
            doubted.iterations = sub_out.iterations;
            doubt(&mut doubted.message, 3);
            return Ok(doubted);
        }
        let mut out = Solution {
            solver: sub_out.solver,
            model_status: sub_out.model_status,
            solve_status: sub_out.solve_status,
            message: sub_out.message,
            objective: sub_out.objective,
            iterations: sub_out.iterations,
            ..Solution::default()
        };
        if !sub_out.primal.is_empty() {
            let mut primal = split.inactive_point;
            for (&orig_j, &val) in split.active_cols.iter().zip(&sub_out.primal) {
                primal[orig_j] = val;
            }
            if !sub_out.duals.is_empty() {
                let mut duals = vec![0.; p.rows.len()];
                for (&orig_i, &val) in split.active_rows.iter().zip(&sub_out.duals) {
                    duals[orig_i] = val;
                }
                out.duals = duals;
            }
            if !sub_out.reduced.is_empty() {
                let mut reduced = vec![0.; p.cols.len()];
                for (&orig_j, &val) in split.active_cols.iter().zip(&sub_out.reduced) {
                    reduced[orig_j] = val;
                }
                out.reduced = reduced;
            }
            out.levels = crate::nonlinear::levels(p, &primal);
            out.primal = primal;
            let agrees = decided(crate::nonlinear::as_written(p, s, &out.primal))?;
            if out.model_status == 2
                && (agrees != Some(true) || !crate::proof::quadratic::supports(p, &out))
            {
                (out.model_status, out.solve_status) = (7, 4);
                out.message += "; the equations as written do not confirm the point";
            }
        }
        return Ok(out);
    }
    solve_with_bounds(p, s, bounds)
}

/// Try Clarabel automatically for a large QCP. Returns `Some(solution)` only
/// when Clarabel proves the model convex and confirms optimality with full
/// exact rational verification; returns `None` otherwise so IPOPT takes over.
pub(crate) fn try_auto(p: &Problem, s: &Solve) -> Option<Solution> {
    let sol = solve(p, s).ok()?;
    (sol.model_status == 2 && sol.solve_status == 1).then_some(sol)
}

fn solve_connected(p: &Problem, s: &Solve) -> Result<Solution> {
    let Some(bounds) = limits_of(p, s)? else {
        return Ok(verdict(4, 1, BOUNDS.into()));
    };
    solve_with_bounds(p, s, bounds)
}

fn solve_with_bounds(p: &Problem, s: &Solve, bounds: Vec<(f64, f64)>) -> Result<Solution> {
    let clock = clock(p);
    let m = Model::new(p, s, bounds)?;
    let (conic, places, obj_scale) = m.compile(&clock, 1e-3)?;
    let gap = |why| Diagnostic::gap(s.line, why);
    let found = conic.solve(&limits(p, &clock)).map_err(gap)?;
    let status = status_of(p, &m, &found);
    let mut out = match found.end {
        End::Solved | End::Iterations | End::Time => {
            let Some(x) = m.point(&found.primal, 1.) else {
                return Ok(verdict(14, 4, status));
            };
            let (ms, ss) = match found.end {
                End::Solved => (2, 1),
                End::Iterations => (7, 2),
                _ => (7, 3),
            };
            let prices = m.prices(&places, &found.prices, obj_scale);
            let mut out = verdict(ms, ss, status);
            if ms == 2 {
                if let Some(why) = m.refuted(&x, &prices, s, &clock) {
                    out.message += "; ";
                    out.message += &why;
                    (out.model_status, out.solve_status) = (7, 4);
                }
                if let Some((duals, reduced)) = m.marginals(&x, &prices, obj_scale, None) {
                    (out.duals, out.reduced) = (duals, reduced);
                }
            }
            out.objective = Some(x[0]);
            out.primal = x;
            out
        }
        End::Infeasible => {
            let proven = m.reading < Reading::Rounded
                && m.empty(&m.prices(&places, &found.prices, obj_scale), s, &clock);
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
                        && m.point(&start.primal, 1.).is_some_and(|x| m.holds(&x, s)) =>
                {
                    (3, 1)
                }
                End::Infeasible
                    if m.empty(&m.prices(&places, &start.prices, obj_scale), s, &clock) =>
                {
                    (4, 1)
                }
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
