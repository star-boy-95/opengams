//! The tolerances of a solver are absolute. A quantity that is tiny, or
//! that weighs little in the objective, can stay far from its optimum
//! although the objective is right to the last digit. Newton's method for
//! the slopes, prices and active bounds together has no such limit: it
//! ends where only rounding is left, in any units. The point it finds
//! takes the place of the accepted one only after the same check.
use super::local::{self, inertia};
use super::{Candidate, Problem, Solution, Solve, System, newton};
use crate::arithmetic::compensated as sum;

/// Newton steps, and changes of what is active, at most.
const ROUNDS: usize = 200;
/// A relative move below this one changes no digit that a user reads.
const SAME: f64 = 1e-6;
/// Digits of a large objective that its definition may miss.
const LAST: f64 = 8.;
/// Keeps dependent rows and flat directions from stopping the search.
const DAMPING: f64 = 1e-11;

/// A step that changes a level or price by less than this is no step.
const SETTLED: f64 = 1e-10;

/// The conditions of an optimum at one point.
struct Point {
    x: Vec<f64>,
    /// Prices of the rows, as IPOPT counts them.
    prices: Vec<f64>,
    values: Vec<f64>,
    /// Slope of the Lagrangian for every column.
    slopes: Vec<f64>,
    jacobian: Vec<f64>,
}

struct Search<'a> {
    system: &'a mut System,
    /// The bound at which a column is held: the lower one, or the upper.
    held: Vec<Option<bool>>,
    /// Rows that hold as equations.
    tight: Vec<bool>,
}

/// The matrix of one step, in units in which its largest entries are 1.
struct Matrix {
    entries: Vec<(usize, usize, f64)>,
    scale: Vec<f64>,
    /// Places of the free columns and of the tight rows.
    columns: Vec<usize>,
    rows: Vec<usize>,
}

/// Units for every level and price. What a level times a slope times a
/// price adds to the objective is the weight of the row and the column.
/// The late years of a growth model weigh almost nothing, and one factor
/// for all of them would hide their curvature.
fn sizes(known: &[f64], entries: &[(usize, usize, f64)]) -> Vec<f64> {
    let mut weight = vec![0f64; known.len()];
    for &(i, j, v) in entries {
        let w = (v * known[i] * known[j]).abs();
        weight[i] = weight[i].max(w);
        weight[j] = weight[j].max(w);
    }
    let each = known.iter().zip(&weight);
    let mut scale: Vec<_> = each
        .map(|(v, w)| if w.is_normal() { v.abs() / w.sqrt() } else { 0. })
        .collect();
    // A level or price of 0 takes its unit from its neighbours.
    for _ in 0..3 {
        let mut most = vec![0f64; scale.len()];
        for &(i, j, v) in entries {
            most[i] = most[i].max((v * scale[j]).abs());
            most[j] = most[j].max((v * scale[i]).abs());
        }
        for (s, m) in scale.iter_mut().zip(most) {
            if *s == 0. && m > 0. {
                *s = 1. / m;
            }
        }
    }
    for s in &mut scale {
        if !s.is_normal() {
            *s = 1.;
        }
    }
    scale
}

fn balance(mut scale: Vec<f64>, entries: &[(usize, usize, f64)]) -> Vec<f64> {
    let size = scale.len();
    for _ in 0..12 {
        let mut largest = vec![0f64; size];
        for &(i, j, v) in entries {
            let v = v.abs() * scale[i] * scale[j];
            largest[i] = largest[i].max(v);
            largest[j] = largest[j].max(v);
        }
        for (s, v) in scale.iter_mut().zip(largest).filter(|(_, v)| *v > 0.) {
            *s /= v.sqrt();
        }
    }
    scale
}

impl Search<'_> {
    fn sign(&self) -> f64 {
        self.system.problem.objective.map_or(1., |(_, s)| s)
    }

    fn at(&mut self, x: Vec<f64>, prices: Vec<f64>) -> Option<Point> {
        let graph = &mut self.system.graph;
        let mut values = vec![0.; graph.rows()];
        let mut jacobian = vec![0.; self.system.problem.jacobian.len()];
        let defined = graph.constraints(&x, &mut values)
            && graph.jacobian(&x, &mut jacobian)
            && values.iter().chain(&jacobian).all(|v| v.is_finite());
        if !defined {
            return None;
        }
        let mut terms = vec![Vec::new(); x.len()];
        terms[0].push(self.sign());
        for (&[i, j], g) in self.system.problem.jacobian.iter().zip(&jacobian) {
            terms[j as usize].push(g * prices[i as usize]);
        }
        let slopes: Vec<_> = terms.into_iter().map(|t| sum(t.into_iter())).collect();
        slopes.iter().all(|v| v.is_finite()).then_some(Point {
            x,
            prices,
            values,
            slopes,
            jacobian,
        })
    }

    fn matrix(&mut self, at: &Point) -> Option<Matrix> {
        let n = at.x.len();
        let mut curvature = vec![0.; self.system.problem.hessian.len()];
        if !self
            .system
            .graph
            .hessian(&at.x, &at.prices, &mut curvature)
            || curvature.iter().any(|v| !v.is_finite())
        {
            return None;
        }
        let columns: Vec<_> = (0..n).filter(|&j| self.held[j].is_none()).collect();
        let rows: Vec<_> = (0..self.tight.len()).filter(|&i| self.tight[i]).collect();
        let mut place = vec![usize::MAX; n];
        for (k, &j) in columns.iter().enumerate() {
            place[j] = k;
        }
        let mut row = vec![usize::MAX; self.tight.len()];
        for (k, &i) in rows.iter().enumerate() {
            row[i] = columns.len() + k;
        }
        let mut entries = Vec::with_capacity(curvature.len() + at.jacobian.len());
        for (&[i, j], &v) in self.system.problem.hessian.iter().zip(&curvature) {
            let (i, j) = (place[i as usize], place[j as usize]);
            if i != usize::MAX && j != usize::MAX && v != 0. {
                entries.push((i, j, v));
            }
        }
        for (&[i, j], &v) in self.system.problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (row[i as usize], place[j as usize]);
            if i != usize::MAX && j != usize::MAX && v != 0. {
                entries.push((i, j, v));
            }
        }
        let known = columns.iter().map(|&j| at.x[j]);
        let known: Vec<_> = known.chain(rows.iter().map(|&i| at.prices[i])).collect();
        let scale = balance(sizes(&known, &entries), &entries);
        if std::env::var("OG_M").is_ok() { eprintln!("scale {:?}\nentries {:?}", scale.iter().map(|v| format!("{v:.1e}")).collect::<Vec<_>>(), entries.iter().map(|(i, j, v)| format!("{i},{j}:{v:.1e}={:.1e}", v * scale[*i] * scale[*j])).collect::<Vec<_>>()); }
        for (i, j, v) in &mut entries {
            *v *= scale[*i] * scale[*j];
        }
        Some(Matrix {
            entries,
            scale,
            columns,
            rows,
        })
    }

    fn misfit(&self, at: &Point, k: &Matrix) -> Vec<f64> {
        let columns = k.columns.iter().map(|&j| -at.slopes[j]);
        let rows = k.rows.iter().map(|&i| -at.values[i]);
        let each = columns.chain(rows).zip(&k.scale);
        each.map(|(v, s)| v * s).collect()
    }
}

impl Search<'_> {
    /// What rounding in the slopes and rows can do to every unknown.
    fn noise(&self, at: &Point, k: &Matrix, factors: &inertia::Factors) -> Option<Vec<f64>> {
        let mut slopes = vec![0f64; at.x.len()];
        let mut rows = vec![0f64; at.values.len()];
        slopes[0] = 1.;
        for (&[i, j], g) in self.system.problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (i as usize, j as usize);
            slopes[j] += (g * at.prices[i]).abs();
            rows[i] += (g * at.x[j]).abs();
        }
        let columns = k.columns.iter().map(|&j| slopes[j]);
        let each = columns.chain(k.rows.iter().map(|&i| rows[i])).zip(&k.scale);
        let size: Vec<_> = each.map(|(v, s)| 4. * f64::EPSILON * v * s).collect();
        let mut noise = vec![0f64; size.len()];
        let mut bits = 0x9e37_79b9_7f4a_7c15u64;
        for _ in 0..3 {
            let rhs: Vec<_> = size.iter().map(|v| {
                bits ^= bits << 13;
                bits ^= bits >> 7;
                bits ^= bits << 17;
                if bits & 1024 == 0 { *v } else { -v }
            }).collect();
            for (n, v) in noise.iter_mut().zip(k.solve(factors, &rhs)?) {
                *n = n.max(v.abs());
            }
        }
        Some(noise)
    }
}

impl Matrix {
    fn factor(&self, late: impl Fn() -> bool) -> Option<inertia::Factors> {
        let n = self.columns.len();
        let size = n + self.rows.len();
        let more = (0..size).map(|k| (k, k, if k < n { DAMPING } else { -DAMPING }));
        inertia::factor(size, self.entries.iter().copied().chain(more), late)
    }

    /// The step without the damping, by iterative refinement.
    fn solve(&self, factors: &inertia::Factors, rhs: &[f64]) -> Option<Vec<f64>> {
        let mut x = factors.solve(rhs.to_vec());
        for _ in 0..3 {
            let mut rest = rhs.to_vec();
            for &(i, j, v) in &self.entries {
                rest[i] -= v * x[j];
                if i != j {
                    rest[j] -= v * x[i];
                }
            }
            for (x, d) in x.iter_mut().zip(factors.solve(rest)) {
                *x += d;
            }
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }
}

fn norm(x: &[f64]) -> f64 {
    sum(x.iter().map(|v| v * v)).sqrt()
}

/// What the search leaves.
pub(super) struct Found {
    pub candidate: Candidate,
    /// The size of the last step in each column, which is only rounding.
    pub noise: Vec<f64>,
    pub rounds: usize,
}

impl Search<'_> {
    /// Hold what the prices of the accepted point speak for. Curvature
    /// makes a price and a distance comparable in any units.
    fn choose(&mut self, at: &Point, reduced: &[f64]) -> Option<()> {
        let k = self.matrix(at)?;
        let mut unit = vec![0f64; at.x.len()];
        for (&j, s) in k.columns.iter().zip(&k.scale) {
            unit[j] = s * s;
        }
        let problem = &self.system.problem;
        for (j, &z) in reduced.iter().enumerate().skip(1) {
            let (lo, up) = (problem.lower[j], problem.upper[j]);
            if self.held[j].is_some() {
                continue;
            }
            if z > 0. && z * unit[j] > at.x[j] - lo {
                self.held[j] = Some(true);
            } else if z < 0. && -z * unit[j] > up - at.x[j] {
                self.held[j] = Some(false);
            }
        }
        for (&i, s) in k.rows.iter().zip(&k.scale[k.columns.len()..]) {
            if problem.row_lower[i] != problem.row_upper[i] {
                self.tight[i] = at.prices[i].abs() / (s * s) > at.values[i].abs()
                    && (at.prices[i] > 0.) == problem.row_lower[i].is_infinite();
            }
        }
        Some(())
    }

    fn follow(&mut self, x: Vec<f64>, mut prices: Vec<f64>) -> Option<(Point, Vec<f64>, usize)> {
        let snap = |held: &[Option<bool>], x: &mut [f64], p: &opengams_native::nonlinear::Problem| {
            for (j, side) in held.iter().enumerate() {
                match side {
                    Some(true) => x[j] = p.lower[j],
                    Some(false) => x[j] = p.upper[j],
                    None => {}
                }
            }
        };
        let mut x = x;
        snap(&self.held, &mut x, &self.system.problem);
        for (m, tight) in prices.iter_mut().zip(&self.tight) {
            if !tight {
                *m = 0.;
            }
        }
        let mut at = self.at(x, prices)?;
        let mut last = f64::INFINITY;
        let mut blocked = vec![0u8; self.held.len() + self.tight.len()];
        let n = self.held.len();
        for round in 0..ROUNDS {
            if self.system.remaining() == 0. {
                return None;
            }
            let k = self.matrix(&at)?;
            let factors = k.factor(|| self.system.remaining() == 0.)?;
            let scaled = k.solve(&factors, &self.misfit(&at, &k))?;
            let length = norm(&scaled);
            let mut dx = vec![0.; n];
            let mut dm = vec![0.; self.tight.len()];
            for (v, (&j, s)) in scaled.iter().zip(k.columns.iter().zip(&k.scale)) {
                dx[j] = v * s;
            }
            for (v, (&i, s)) in scaled[k.columns.len()..]
                .iter()
                .zip(k.rows.iter().zip(&k.scale[k.columns.len()..]))
            {
                dm[i] = v * s;
            }
            let known = k.columns.iter().map(|&j| at.x[j]);
            let known = known.chain(k.rows.iter().map(|&i| at.prices[i]));
            let sizes: Vec<_> = known.zip(&k.scale).map(|(v, s)| (v / s).abs()).collect();
            let moves = |least: f64, noise: &[f64]| {
                let each = scaled.iter().zip(&sizes).enumerate();
                each.map(|(q, (d, v))| {
                    if d.abs() <= noise.get(q).map_or(0., |n| 8. * n) { 0. } else { d.abs() / v.max(d.abs()) }
                }).fold(0f64, f64::max) <= least
            };
            let mut noise = Vec::new();
            let mut done = moves(SETTLED, &noise);
            if !done && length <= 1e-3 {
                noise = self.noise(&at, &k, &factors)?;
                let most = noise.iter().fold(0f64, |a, v| a.max(*v));
                done = moves(SETTLED, &noise)
                    || length > last / 2. && (length <= 8. * most || moves(SAME / 10., &noise));
            }
            let trace = std::env::var("OG_X").is_ok();
            if trace {
                eprintln!("  round {round}: length {length:.2e} done {done} noise {:.1e} negative {} rows {} held {}", noise.iter().copied().fold(0., f64::max), factors.negative, k.rows.len(), self.held.iter().flatten().count());
            }
            if done {
                // Prices of the wrong sign speak against what is held.
                let problem = &self.system.problem;
                let mut changed = false;
                for j in 1..n {
                    let wrong = match self.held[j] {
                        Some(true) => at.slopes[j] < 0.,
                        Some(false) => at.slopes[j] > 0.,
                        None => false,
                    };
                    if wrong && problem.lower[j] != problem.upper[j] && blocked[j] < 9 {
                        self.held[j] = None;
                        blocked[j] = 9;
                        changed = true;
                    }
                }
                for i in 0..self.tight.len() {
                    if self.tight[i] && problem.row_lower[i] != problem.row_upper[i] {
                        let upper = problem.row_lower[i].is_infinite();
                        if (at.prices[i] < 0.) == upper && at.prices[i] != 0. && blocked[n + i] < 9 {
                            self.tight[i] = false;
                            at.prices[i] = 0.;
                            blocked[n + i] = 9;
                            changed = true;
                        }
                    }
                }
                if !changed {
                    if factors.negative != k.rows.len() {
                        return None;
                    }
                    if noise.is_empty() {
                        noise = self.noise(&at, &k, &factors)?;
                    }
                    for (v, (&j, s)) in noise.iter().zip(k.columns.iter().zip(&k.scale)) {
                        dx[j] = dx[j].abs().max(v * s);
                    }
                    return Some((at, dx, round));
                }
                last = f64::INFINITY;
                let (x, prices) = (at.x, at.prices);
                at = self.at(x, prices)?;
                continue;
            }
            // How far the step can go before a column or a row is in the way.
            let mut part = 1f64;
            let mut stops = Vec::new();
            {
                let problem = &self.system.problem;
                for (j, &d) in dx.iter().enumerate().filter(|(_, d)| **d != 0.) {
                    let room = if d < 0. { at.x[j] - problem.lower[j] } else { problem.upper[j] - at.x[j] };
                    if d.abs() > room {
                        stops.push(j);
                        if room < 1e-2 * d.abs() { blocked[j] = blocked[j].saturating_add(3); }
                        part = part.min(0.9 * room / d.abs());
                    }
                }
                let mut change = vec![0.; self.tight.len()];
                for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
                    change[i as usize] += g * dx[j as usize];
                }
                for (i, d) in change.iter().enumerate().filter(|(i, _)| !self.tight[*i]) {
                    let room = if *d < 0. { at.values[i] - problem.row_lower[i] } else { problem.row_upper[i] - at.values[i] };
                    if d.abs() > room.max(0.) {
                        stops.push(n + i);
                        if room < 1e-2 * d.abs() { blocked[n + i] = blocked[n + i].saturating_add(3); }
                        part = part.min(0.9 * room.max(0.) / d.abs());
                    }
                }
            }
            let mut change = false;
            for (k, b) in blocked.iter_mut().enumerate() {
                if stops.contains(&k) {
                    *b = b.saturating_add(1);
                    if *b >= 3 || length < 1e-3 {
                        change = true;
                        if k < n {
                            self.held[k] = Some(dx[k] < 0.);
                        } else {
                            self.tight[k - n] = true;
                        }
                    }
                }
            }
            if change {
                last = f64::INFINITY;
                let mut x = at.x.clone();
                snap(&self.held, &mut x, &self.system.problem);
                at = self.at(x, at.prices.clone())?;
                continue;
            }
            let next = loop {
                if part < 1e-6 {
                    break None;
                }
                let x = at.x.iter().zip(&dx).map(|(x, d)| x + part * d);
                let prices = at.prices.iter().zip(&dm).map(|(m, d)| m + part * d);
                let (x, prices): (Vec<f64>, Vec<f64>) = (x.collect(), prices.collect());
                if trace {
                    let t = self.at(x.clone(), prices.clone());
                    let r = t.and_then(|t| k.solve(&factors, &self.misfit(&t, &k)));
                    let worst = r.as_ref().map(|r| r.iter().enumerate().fold((0, 0f64), |a, (i, v)| if v.abs() > a.1.abs() { (i, *v) } else { a }));
                    let first = scaled.iter().enumerate().fold((0, 0f64), |a, (i, v)| if v.abs() > a.1.abs() { (i, *v) } else { a });
                    eprintln!("    part {part:.1e} rest {:?} worst {worst:?} step {first:?} stops {}", r.map(|r| norm(&r)), stops.len());
                }
                if let Some(trial) = self.at(x, prices)
                    && let Some(rest) = k.solve(&factors, &self.misfit(&trial, &k))
                    && norm(&rest) <= (1. - part / 10.) * length
                {
                    break Some(trial);
                }
                part /= 2.;
            };
            last = length;
            match next {
                Some(next) => at = next,
                // Nothing better in double precision: the next round says
                // whether this is near enough.
                None if moves(SAME / 10., &noise) => last = 0.,
                None => return None,
            }
        }
        None
    }
}

/// The equations and derivatives in other units.
struct Scaled<'a> {
    graph: &'a mut crate::tape::Program,
    jacobian: Vec<f64>,
    hessian: Vec<f64>,
    unit: &'a [f64],
    row: &'a [f64],
}

impl Scaled<'_> {
    fn plain(&self, y: &[f64]) -> Vec<f64> {
        y.iter().zip(self.unit).map(|(y, u)| y * u).collect()
    }
}

impl opengams_native::nonlinear::Evaluate for Scaled<'_> {
    fn constraints(&mut self, y: &[f64], out: &mut [f64]) -> bool {
        let x = self.plain(y);
        let defined = self.graph.constraints(&x, out);
        out.iter_mut().zip(self.row).for_each(|(v, r)| *v *= r);
        defined
    }
    fn jacobian(&mut self, y: &[f64], out: &mut [f64]) -> bool {
        let x = self.plain(y);
        let defined = self.graph.jacobian(&x, out);
        out.iter_mut().zip(&self.jacobian).for_each(|(v, s)| *v *= s);
        defined
    }
    fn hessian(&mut self, y: &[f64], prices: &[f64], out: &mut [f64]) -> bool {
        let x = self.plain(y);
        let prices: Vec<_> = prices.iter().zip(self.row).map(|(m, r)| m * r).collect();
        let defined = self.graph.hessian(&x, &prices, out);
        out.iter_mut().zip(&self.hessian).for_each(|(v, s)| *v *= s);
        defined
    }
}

/// Search again from an accepted point in units in which slopes,
/// curvature and most quantities are near 1. In these the tolerances of
/// the solver are relative ones.
fn again(system: &mut System, from: &Candidate, scale: &[f64], tight: usize) -> Option<Candidate> {
    let n = from.primal.len();
    let mut size: Vec<_> = (1..n)
        .filter(|&j| from.primal[j] != 0. && scale[j] > 0.)
        .map(|j| scale[j] / from.primal[j].abs())
        .collect();
    size.sort_by(f64::total_cmp);
    let root = *size.get(size.len() / 2)?;
    let _ = tight;
    let mut unit: Vec<_> = scale[..n].iter().map(|s| if *s > 0. { s / root } else { 1. }).collect();
    unit[0] = 1. / (root * root);
    let row: Vec<_> = scale[n..].iter().map(|s| if *s > 0. { s * root } else { 1. }).collect();
    let problem = opengams_native::nonlinear::Problem {
        lower: system.problem.lower.iter().zip(&unit).map(|(b, u)| b / u).collect(),
        upper: system.problem.upper.iter().zip(&unit).map(|(b, u)| b / u).collect(),
        row_lower: system.problem.row_lower.clone(),
        row_upper: system.problem.row_upper.clone(),
        objective: system.problem.objective,
        jacobian: system.problem.jacobian.clone(),
        hessian: system.problem.hessian.clone(),
        settings: system.problem.settings.clone(),
    };
    let start: Vec<_> = from.primal.iter().zip(&unit).zip(problem.lower.iter().zip(&problem.upper))
        .map(|((x, u), (lo, up))| (x / u).max(*lo).min(*up)).collect();
    if unit.iter().chain(&row).chain(&start).any(|v| !v.is_finite() || *v == 0. && false) {
        return None;
    }
    let mut options = system.limit;
    options.iterations = 300;
    options.seconds = system.remaining();
    options.bound_relax = 0.;
    let mut scaled = Scaled {
        jacobian: problem.jacobian.iter().map(|&[i, j]| row[i as usize] * unit[j as usize]).collect(),
        hessian: problem.hessian.iter().map(|&[i, j]| unit[i as usize] * unit[j as usize]).collect(),
        graph: &mut system.graph,
        unit: &unit,
        row: &row,
    };
    let mut c = problem.solve(&start, &mut scaled, options).ok()?;
    if std::env::var("OG_X").is_ok() { eprintln!("  again: status {} in {}", c.status, c.iterations); }
    if !matches!(c.status, 0 | 1) { return None; }
    let sigma = root * root;
    for j in 0..n {
        c.primal[j] = (c.primal[j] * unit[j]).max(system.problem.lower[j]).min(system.problem.upper[j]);
        c.lower_dual[j] /= unit[j] * sigma;
        c.upper_dual[j] /= unit[j] * sigma;
    }
    for (m, r) in c.multipliers.iter_mut().zip(&row) {
        *m *= r / sigma;
    }
    Some(c)
}

/// The optimum next to an accepted one.
fn beside(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> Option<Found> {
    let n = p.cols.len();
    if claim.primal.len() != n || claim.primal.iter().any(|x| !x.is_finite()) {
        return None;
    }
    let mut system = System::new(p, s).ok()?;
    system.limit.seconds = seconds;
    let mut from = local::reported(p, s, claim);
    let priced = claim.reduced.len() == n && claim.duals.len() == p.rows.len();
    let prices = from.lower_dual.iter().chain(&from.upper_dual).chain(&from.multipliers);
    if !priced || prices.into_iter().any(|v| !v.is_finite()) {
        from.lower_dual = vec![0.; n];
        from.upper_dual = vec![0.; n];
        from.multipliers = vec![0.; system.problem.row_lower.len()];
    }
    let fixed = |(lo, up): (&f64, &f64)| (lo == up).then_some(true);
    let bounds = system.problem.lower.iter().zip(&system.problem.upper);
    let held = bounds.map(fixed).collect();
    let tight = vec![true; system.problem.row_lower.len()];
    let mut search = Search {
        system: &mut system,
        held,
        tight,
    };
    let start = (search.held.clone(), search.tight.clone());
    let at = search.at(from.primal.clone(), from.multipliers.clone())?;
    let whole = search.matrix(&at)?;
    let slopes = |c: &Candidate| -> Vec<f64> { c.lower_dual.iter().zip(&c.upper_dual).map(|(l, u)| l - u).collect() };
    search.choose(&at, &slopes(&from))?;
    let mut end = search.follow(at.x, at.prices);
    if end.is_none() {
        let mut scale = vec![0.; n + search.tight.len()];
        for (k, &j) in whole.columns.iter().enumerate() { scale[j] = whole.scale[k]; }
        for (k, &i) in whole.rows.iter().enumerate() { scale[n + i] = whole.scale[whole.columns.len() + k]; }
        let c = again(search.system, &from, &scale, 0)?;
        (search.held, search.tight) = start;
        let at = search.at(c.primal.clone(), c.multipliers.clone())?;
        search.choose(&at, &slopes(&c))?;
        end = search.follow(at.x, at.prices);
    }
    let (at, noise, rounds) = end?;
    let bound = |side| {
        let each = search.held.iter().zip(&at.slopes);
        let price = move |(held, z): (&Option<bool>, &f64)| {
            let z = if side { *z } else { -z };
            if held.is_some() { z.max(0.) } else { 0. }
        };
        each.map(price).collect()
    };
    Some(Found {
        candidate: Candidate {
            status: 0,
            lower_dual: bound(true),
            upper_dual: bound(false),
            primal: at.x,
            multipliers: at.prices,
            iterations: 1,
            regularization: 0.,
        },
        noise,
        rounds,
    })
}

/// The usual check takes steps of about 1, which can leave the domain of
/// a function where all quantities are tiny. Repeat it with every
/// quantity counted by its size. The equations count as written.
fn in_own_units(p: &Problem, s: &Solve, c: &Candidate, seconds: f64) -> bool {
    use crate::auglag::{ObjectiveScale, ObjectiveUnits, Sizes, change_units};
    let mut q = p.clone();
    let each = c.primal.iter().map(|x| x.abs()).enumerate().skip(1);
    let sizes: Sizes = each.filter(|(_, x)| *x > 0.).collect();
    if change_units(&mut q, &c.primal, &sizes).is_none() {
        return false;
    }
    let unit = |j: usize| sizes.get(&j).copied().unwrap_or(1.);
    let mut own = Candidate {
        primal: c.primal.iter().enumerate().map(|(j, x)| x / unit(j)).collect(),
        lower_dual: c.lower_dual.iter().enumerate().map(|(j, z)| z * unit(j)).collect(),
        upper_dual: c.upper_dual.iter().enumerate().map(|(j, z)| z * unit(j)).collect(),
        multipliers: c.multipliers.clone(),
        ..*c
    };
    let size = own.primal[0].abs();
    let scale = match ObjectiveScale::detect(&q, &own.primal) {
        ObjectiveUnits::Small(scale) => Some(scale),
        _ if size > 100. => ObjectiveScale::divided(&q, size),
        _ => None,
    };
    if let Some(scale) = scale {
        scale.apply(&mut q);
        own.primal[0] *= scale.factor;
        let mut row = 0;
        for (i, r) in q.rows.iter().enumerate() {
            if r.sense != "n" {
                if i != scale.row {
                    own.multipliers[row] *= scale.factor;
                }
                row += 1;
            }
        }
        for z in own.lower_dual.iter_mut().chain(&mut own.upper_dual) {
            *z *= scale.factor;
        }
    }
    let Ok(mut system) = System::new(&q, s) else {
        return false;
    };
    system.limit.seconds = seconds;
    let before = own.primal.clone();
    let verdict = system.verify(&q, &mut own, None);
    if std::env::var("OG_X").is_ok() { eprintln!("own: {:?}", verdict.as_ref().map(|v| (v.0, v.1)).map_err(|e| e.message.clone())); }
    // The check may end at a neighbour that is better in the last digits.
    let moves = own.primal.iter().zip(&before).skip(1);
    let far = moves.map(|(a, b)| (a - b).abs()).fold(0f64, f64::max);
    if std::env::var("OG_X").is_ok() { eprintln!("own far {far:.2e}"); }
    matches!(verdict, Ok((2, 1, _)))
        && far <= SAME
        && stated(p, s, &c.primal)
}

/// Do the rows hold as written? An objective of 1e13 cannot meet its
/// definition within 1e-6, because its last digit is larger. No other row
/// depends on it, so there it may miss by a few units of that digit.
fn stated(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    use crate::auglag::ObjectiveScale;
    let digits = LAST * crate::generate::residual::ulp(x[0]);
    if digits <= super::TOL {
        return super::as_written(p, s, x).unwrap_or(false);
    }
    let Some(scale) = ObjectiveScale::divided(p, digits / super::TOL) else {
        return false;
    };
    let mut q = p.clone();
    scale.apply(&mut q);
    let mut y = x.to_vec();
    y[0] *= scale.factor;
    super::as_written(&q, s, &y).unwrap_or(false)
}

/// The objective that its definition gives, to the last digit.
fn defined(p: &Problem, x: &mut [f64]) {
    use crate::auglag::ObjectiveScale;
    let Some(scale) = ObjectiveScale::divided(p, 1.) else {
        return;
    };
    for _ in 0..2 {
        let row = &p.rows[scale.row];
        if let Some([lo, up]) = crate::proof::written_range(p, row, x)
            && let y = x[0] - (lo / 2. + up / 2.) / scale.coef()
            && y.is_finite()
        {
            x[0] = y.max(p.cols[0].lo).min(p.cols[0].up);
        }
    }
}

/// Move an accepted optimum to the exact one, if they differ.
pub(super) fn refined(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    if seconds <= 0. {
        return first;
    }
    let fixed = crate::proof::constant_objective(p);
    if first.model_status == 7 && fixed.is_none() && first.solve_status != 3 {
        return withheld(p, s, first, seconds);
    }
    if first.model_status != 2 {
        return first;
    }
    let (mut found, confirmed) = match fixed {
        Some(fixed) => (super::closest::refined(p, s, first, fixed, seconds), false),
        None => nearest(p, s, first, seconds),
    };
    // A row that only defines the objective may miss a value near 0.
    let defines = |r: &crate::generate::Row| {
        fixed.is_none() && r.folded.contains(&crate::algebra::Step::Column(0))
    };
    let mut equations = p.rows.iter().filter(|r| r.sense == "e" && !defines(r));
    if !confirmed && newton::rough(p, &found.primal, &mut equations) {
        (found.model_status, found.solve_status) = (7, 4);
        found.message = newton::ROUGH.into();
    }
    found
}

/// A point without a claim, often because the units of the model do not
/// fit the absolute checks. In balanced units it can still be confirmed.
fn withheld(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let started = std::time::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    let initial = Solution {
        primal: p.cols.iter().map(|v| v.initial).collect(),
        ..Default::default()
    };
    for claim in [&first, &initial] {
        if left() <= 0. {
            break;
        }
        let Some(found) = beside(p, s, claim, left()) else { continue };
        if let Some(mut better) = confirmed(p, s, found, first.iterations, left()) {
            better.solver = first.solver.clone();
            return better;
        }
    }
    first
}

/// The solution at a point of the search, if every check agrees.
fn confirmed(p: &Problem, s: &Solve, found: Found, before: i32, seconds: f64) -> Option<Solution> {
    let trace = std::env::var("OG_X").is_ok();
    let mut system = System::new(p, s).ok()?;
    system.limit.seconds = seconds;
    let mut c = found.candidate;
    defined(p, &mut c.primal);
    let restore = Candidate { primal: c.primal.clone(), lower_dual: c.lower_dual.clone(), upper_dual: c.upper_dual.clone(), multipliers: c.multipliers.clone(), ..c };
    let verdict = system.verify(p, &mut c, None);
    if trace { eprintln!("exact: verdict {:?}", verdict.as_ref().map(|v| (v.0, v.1)).map_err(|e| e.message.clone())); }
    let levels = match verdict {
        Ok((2, 1, levels)) => levels,
        _ => {
            c = restore;
            let own = in_own_units(p, s, &c, system.remaining());
            if trace { eprintln!("exact: in own units {own}"); }
            if !own { return None; }
            super::levels(p, &c.primal)
        }
    };
    let steps = before.saturating_add(found.rounds as i32);
    let better = super::solution(p, s, c, (2, 1), levels, steps).ok()?;
    super::quadratic::supports(p, &better).then_some(better)
}

/// The second value says whether the search confirms the point.
fn nearest(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> (Solution, bool) {
    let trace = std::env::var("OG_X").is_ok();
    let Some(found) = beside(p, s, &first, seconds) else {
        if trace { eprintln!("exact: none"); }
        return (first, false);
    };
    let size = first.primal.iter().skip(1).fold(0f64, |a, x| a.max(x.abs()));
    let mut most = (0f64, 0);
    for (j, (new, old)) in found.candidate.primal.iter().zip(&first.primal).enumerate().skip(1) {
        let change = (new - old).abs();
        let zero = new.abs() <= 10. * found.noise[j];
        let unit = if zero { size } else { new.abs().max(old.abs()) };
        if change > 0. { most = if change / unit > most.0 { (change / unit, j) } else { most }; }
    }
    if trace { eprintln!("exact: moved {:.2e} at {} in {}", most.0, most.1, found.rounds); }
    if most.0 <= SAME {
        return (first, true);
    }
    let Some(mut better) = confirmed(p, s, found, first.iterations, seconds) else {
        return (first, false);
    };
    better.solver = first.solver.clone();
    better.message = first.message.clone();
    better.degenerate = first.degenerate;
    (better, true)
}
