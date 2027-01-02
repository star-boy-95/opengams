//! The tolerances of a solver are absolute. A quantity that is tiny, or
//! that weighs little in the objective, can stay far from its optimum
//! although the objective is right to the last digit. Newton's method for
//! the slopes, prices and active bounds together has no such limit: it
//! ends where only rounding is left, in any units. The point it finds
//! takes the place of the accepted one only after the same check.
use super::local::{self, inertia};
use super::{Candidate, Problem, Solution, Solve, System, newton};
use crate::algebra::Step;
use crate::arithmetic::{Op, compensated as sum};
use crate::auglag::{ObjectiveScale, ObjectiveUnits, Sizes, change_units};

/// Newton steps, and changes of what is active, at most.
const ROUNDS: usize = 200;
/// A relative move below this one changes no digit that a user reads.
const SAME: f64 = 1e-6;
/// Two sums that differ by less are the same up to rounding.
const EQUAL: f64 = 1e-12;
/// Levels that differ by less belong to the same optimum.
const BESIDE: f64 = 1e-2;
/// Iterations of the second search in balanced units.
const AGAIN: i32 = 300;
/// The part of its own size by which rounding may move a price.
const LOST: f64 = 0.1;
/// The part of a slope by which rounding may move it through one price.
const UNFELT: f64 = 1e-2;
/// Rounding of a sum, as a part of its terms.
const ROUNDING: f64 = 4. * f64::EPSILON;
/// The part of the terms of a slope that is no price of a bound.
const IDLE: f64 = 1e-9;
/// Seconds for more digits of a point that is accepted already.
const LONGER: f64 = 10.;
/// Digits of its levels that any row may miss.
const DIGITS: f64 = 2.;
/// The same in a row with powers, which collect more rounding.
const CURVED: f64 = 64.;
/// What stays below this part of the largest, in the units of the steps,
/// counts as 0. The root of its weight in the objective is as small.
const NOTHING: f64 = 1e-16;
/// Far below the tolerance of every check in the units of the model.
const UNSEEN: f64 = 1e-3 * super::TOL;
/// Quantities of a report that are computed one after the other.
const DEEPEST: usize = 1000;
/// Keeps dependent rows and flat directions from stopping the search.
const DAMPING: f64 = 1e-11;
/// A step that changes a level or price by less than this is no step.
const SETTLED: f64 = 1e-10;
/// The steps are measured in units in which the matrix is balanced. After
/// one this short what is held no longer changes by chance.
const NEAR: f64 = 1e-3;
/// Near a proper optimum the steps soon shrink faster than by any factor. So
/// many that do not mean that slopes and curvature vanish there together.
const ENDLESS: usize = 40;
/// The shortest part of a step.
const SHORTEST: f64 = 1e-6;
/// A price of the wrong sign that is more than rounding, in those units.
const WRONG: f64 = 1e-8;

/// The conditions of an optimum at one point.
#[derive(Clone)]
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
    /// Units of all columns, then of all rows, in which the matrix is
    /// balanced at the start.
    unit: Vec<f64>,
    /// How often a column, then a row, was in the way of a step.
    blocked: Vec<u8>,
    /// The row that only defines the objective, and its price, which is
    /// the same everywhere.
    definition: Option<(usize, f64)>,
    /// Hold only levels that are near their bounds, whatever their prices are.
    near: bool,
    /// What the searches inside the bounds held at first, and where.
    tried: Vec<(bool, Vec<Option<bool>>, Vec<f64>)>,
    /// Take whole steps, also beyond the bounds, and correct all that is held
    /// at the end of each search.
    beyond: bool,
    /// The least that was wrong then, and how often it was no less since.
    fewest: (usize, usize),
    /// Count prices that are only rounding as 0 in the units of the steps.
    bare: bool,
    /// Count what is known or only rounding as such. Beside a tiny objective a
    /// search needs that where all levels go to 0. From a saddle it leads
    /// another way, and no better one, so the usual search comes first.
    fine: bool,
    /// Take the units of the next step from slopes and curvature alone.
    plain: bool,
    /// Whether the search only crept on, as another one would.
    endless: bool,
    /// Whether a price of the wrong sign, and no rounding, was left at the end.
    doubtful: bool,
    /// The parts of every slope where the search began.
    began: Vec<f64>,
    /// The sizes of the levels before the search and before any solver.
    origin: Vec<f64>,
}

/// A bound that was in the way so often is held from then on.
const HELD: u8 = 3;
/// One that was let go. It is held again if in the way, but not let go
/// a second time.
const FREED: u8 = 9;

/// The prices of the rows that only pass the objective on, and these rows in
/// order, each with the column that it defines and its slope.
struct Passed {
    prices: Vec<Option<f64>>,
    order: Vec<(usize, usize, f64)>,
}

/// So often everything that is wrong changes at once, without less of it.
const TOGETHER: usize = 10;

/// An optimum draws a level back from so many distances in a row, each
/// twice as far as the one before.
const DRAWN: i32 = 10;
/// So many doubtful levels at most are looked at one by one.
const ALONE: usize = 32;

/// The matrix of one step, in units in which its largest entries are 1.
struct Matrix {
    entries: Vec<(usize, usize, f64)>,
    scale: Vec<f64>,
    /// Places of the free columns and of the tight rows.
    columns: Vec<usize>,
    rows: Vec<usize>,
    /// Without any entry, such as a row whose columns are all held. Its price
    /// has no unit and says nothing about the size of the others.
    alone: Vec<bool>,
}

/// Units for every level and price. What a level times a slope times a
/// price adds to the objective is the weight of the row and the column.
/// The late years of a growth model weigh almost nothing, and one factor
/// for all of them would hide their curvature.
fn sizes(known: &[f64], entries: &[(usize, usize, f64)], fine: bool) -> Vec<f64> {
    let mut weight = vec![0f64; known.len()];
    for &(i, j, v) in entries {
        let w = (v * known[i] * known[j]).abs();
        weight[i] = weight[i].max(w);
        weight[j] = weight[j].max(w);
    }
    let each = known.iter().zip(&weight);
    let mut scale: Vec<_> = each
        .map(|(v, w)| {
            if w.is_normal() {
                v.abs() / w.sqrt()
            } else {
                0.
            }
        })
        .collect();
    // A level or price of 0 takes its unit from its neighbours.
    for _ in 0..3 {
        let mut most = vec![0f64; scale.len()];
        for &(i, j, v) in entries {
            // Its own curvature gives a unit as well. A slope that is only
            // rounding would give one in which that is infinite.
            if fine && i == j && scale[j] == 0. {
                most[j] = most[j].max(v.abs().sqrt());
            }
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
        let mut at = Point {
            x,
            prices,
            values,
            slopes: Vec::new(),
            jacobian,
        };
        self.price(&mut at).then_some(at)
    }

    /// Compute the slopes from the prices. False if one is no number.
    fn price(&self, at: &mut Point) -> bool {
        let mut terms = vec![Vec::new(); at.x.len()];
        terms[0].push(self.sign());
        for (&[i, j], g) in self.system.problem.jacobian.iter().zip(&at.jacobian) {
            terms[j as usize].push(g * at.prices[i as usize]);
        }
        at.slopes = terms.into_iter().map(|t| sum(t.into_iter())).collect();
        at.slopes.iter().all(|v| v.is_finite())
    }

    fn matrix(&mut self, at: &Point) -> Option<Matrix> {
        let n = at.x.len();
        let mut curvature = vec![0.; self.system.problem.hessian.len()];
        if !self.system.graph.hessian(&at.x, &at.prices, &mut curvature)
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
        let mut known: Vec<_> = known.chain(rows.iter().map(|&i| at.prices[i])).collect();
        // A price that is only rounding says nothing about the unit of its row.
        // With that one the row would hardly count, and stay unsolved.
        let bends = bends(columns.len(), &entries, &known);
        let still = vec![0.; known.len()];
        let vanished = vanished(columns.len(), &entries, &bends, &known, &still);
        for (known, vanished) in known.iter_mut().zip(vanished) {
            if vanished && self.bare || self.plain {
                *known = 0.;
            }
        }
        let scale = balance(sizes(&known, &entries, self.fine), &entries);
        let mut alone = vec![true; known.len()];
        for (i, j, v) in &mut entries {
            *v *= scale[*i] * scale[*j];
            (alone[*i], alone[*j]) = (false, false);
        }
        Some(Matrix {
            entries,
            scale,
            columns,
            rows,
            alone,
        })
    }

    fn misfit(&self, at: &Point, k: &Matrix) -> Vec<f64> {
        let columns = k.columns.iter().map(|&j| -at.slopes[j]);
        let alone = &k.alone[k.columns.len()..];
        let rows = k.rows.iter().zip(alone);
        let rows = rows.map(|(&i, alone)| if *alone { 0. } else { -at.values[i] });
        let each = columns.chain(rows).zip(&k.scale);
        each.map(|(v, s)| v * s).collect()
    }
}

impl Search<'_> {
    /// What rounding in the slopes and rows can do to every unknown, and to
    /// the objective.
    fn noise(&self, at: &Point, k: &Matrix, factors: &inertia::Factors) -> Option<(Vec<f64>, f64)> {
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
        let size: Vec<_> = each.map(|(v, s)| ROUNDING * v * s).collect();
        let known = k.columns.iter().zip(&k.scale).map(|(&j, s)| at.x[j] / s);
        let known: Vec<_> = known.collect();
        let bends = self.fine.then(|| bends(known.len(), &k.entries, &known));
        let mut noise = vec![0f64; size.len()];
        let mut hidden = 0f64;
        let mut bits = 0x9e37_79b9_7f4a_7c15u64;
        let mut either = |v: f64| {
            bits ^= bits << 13;
            bits ^= bits >> 7;
            bits ^= bits << 17;
            if bits & 1024 == 0 { v } else { -v }
        };
        for _ in 0..3 {
            let rhs: Vec<_> = size.iter().map(|v| either(*v)).collect();
            let moved = k.solve(factors, &rhs)?;
            hidden = hidden.max(gain(k.columns.len(), &rhs, &moved));
            for (n, v) in noise.iter_mut().zip(moved) {
                *n = n.max(v.abs());
            }
            // The rounding of the levels moves several slopes together. Along a
            // narrow valley it hides less than this, so it does not count there.
            if let Some(bends) = &bends {
                let rhs = size.iter().enumerate();
                let rhs = rhs.map(|(q, v)| either(v + bends.get(q).unwrap_or(&0.)));
                let moved = k.solve(factors, &rhs.collect::<Vec<_>>())?;
                for (n, v) in noise.iter_mut().zip(moved) {
                    *n = n.max(v.abs());
                }
            }
        }
        Some((noise, hidden))
    }
}

/// The rounding of every slope that comes from the levels. A slope such as
/// x - y has that of x and y, however small it is itself. Curvature says by how
/// much. The levels and prices are in the units of the entries.
fn bends(levels: usize, entries: &[(usize, usize, f64)], known: &[f64]) -> Vec<f64> {
    let mut size = vec![0f64; levels];
    for &(i, j, v) in entries.iter().filter(|e| e.0 < levels && e.1 < levels) {
        size[i] += ROUNDING * (v * known[j]).abs();
        if i != j {
            size[j] += ROUNDING * (v * known[i]).abs();
        }
    }
    size
}

/// Prices that vanish in the rounding of a slope, before a step and after it.
/// Where nothing binds any more they are 0, and Newton's method only finds
/// other rounding.
fn vanished(
    levels: usize,
    entries: &[(usize, usize, f64)],
    bends: &[f64],
    known: &[f64],
    step: &[f64],
) -> Vec<bool> {
    let mut gone = vec![false; known.len()];
    for &(i, j, v) in entries.iter().filter(|e| e.0 >= levels && e.1 < levels) {
        let most = known[i].abs().max((known[i] + step[i]).abs());
        gone[i] |= bends[j] > 0. && v.abs() * most <= bends[j];
    }
    gone
}

impl Matrix {
    fn factor(&self, late: impl Fn() -> bool) -> Option<inertia::Factors> {
        let n = self.columns.len();
        let size = n + self.rows.len();
        let more = (0..size).map(|k| (k, k, if k < n { DAMPING } else { -DAMPING }));
        inertia::factor(size, self.entries.iter().copied().chain(more), |_| late())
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

/// What a step of the levels changes in the objective, in any units. The
/// prices stay out: rounding moves those of dependent rows at will.
fn gain(levels: usize, misfit: &[f64], step: &[f64]) -> f64 {
    let each = misfit.iter().zip(step).take(levels);
    sum(each.map(|(m, d)| m * d)).abs() / 2.
}

fn norm(x: &[f64]) -> f64 {
    sum(x.iter().map(|v| v * v)).sqrt()
}

/// What the search leaves.
pub(super) struct Found {
    pub candidate: Candidate,
    /// The size of the last step in each column, which is only rounding.
    pub noise: Vec<f64>,
    /// What counts as large for a level of 0.
    pub room: Vec<f64>,
    /// Columns without a price at a bound or in any row. Another level may
    /// be as good.
    idle: Vec<bool>,
    /// Columns without curvature that an equation can define.
    linear: Vec<bool>,
    pub iterations: i32,
}

impl Search<'_> {
    /// Hold what the prices of the accepted point speak for. Curvature
    /// makes a price and a distance comparable in any units.
    fn choose(&mut self, at: &Point, reduced: &[f64]) -> Option<()> {
        let k = self.matrix(at)?;
        let n = at.x.len();
        for (&j, s) in k.columns.iter().zip(&k.scale) {
            self.unit[j] = *s;
        }
        for (&i, s) in k.rows.iter().zip(&k.scale[k.columns.len()..]) {
            self.unit[n + i] = *s;
        }
        let problem = &self.system.problem;
        let size = terms(&problem.jacobian, &at.jacobian, &at.x, self.tight.len());
        let room = room(&problem.jacobian, &at.jacobian, &size, n);
        for (j, &z) in reduced.iter().enumerate().skip(1) {
            let (lo, up) = (problem.lower[j], problem.upper[j]);
            if self.held[j].is_some() {
                continue;
            }
            let off = (at.x[j] - lo).min(up - at.x[j]);
            if self.near && off > BESIDE * room[j] {
                continue;
            }
            let push = z.abs() * self.unit[j].powi(2);
            if z > 0. && push > at.x[j] - lo {
                self.held[j] = Some(true);
            } else if z < 0. && push > up - at.x[j] {
                self.held[j] = Some(false);
            }
        }
        for i in 0..self.tight.len() {
            if problem.row_lower[i] != problem.row_upper[i] {
                let push = at.prices[i].abs() / self.unit[n + i].powi(2);
                self.tight[i] = push > at.values[i].abs()
                    && (at.prices[i] > 0.) == problem.row_lower[i].is_infinite();
            }
        }
        Some(())
    }

    /// The point with every held column on its bound.
    fn on_bounds(&mut self, mut x: Vec<f64>, prices: Vec<f64>) -> Option<Point> {
        let problem = &self.system.problem;
        for (j, side) in self.held.iter().enumerate() {
            match side {
                Some(true) => x[j] = problem.lower[j],
                Some(false) => x[j] = problem.upper[j],
                None => {}
            }
        }
        let tight = prices.into_iter().zip(&self.tight);
        let prices = tight
            .map(|(m, tight)| if *tight { m } else { 0. })
            .collect();
        self.priced(x, prices)
    }

    /// Let go what a price of the wrong sign speaks against. None if one
    /// that was let go before is held against its price again.
    fn release(&mut self, at: &Point) -> Option<bool> {
        let n = self.held.len();
        let all = self.parts(at, &vec![false; at.prices.len()]);
        let problem = &self.system.problem;
        let mut changed = false;
        self.doubtful = false;
        for j in (1..n).filter(|&j| problem.lower[j] != problem.upper[j]) {
            let wrong = match self.held[j] {
                Some(true) => -at.slopes[j],
                Some(false) => at.slopes[j],
                None => 0.,
            };
            if wrong > 0. && self.blocked[j] < FREED {
                self.held[j] = None;
                self.blocked[j] = FREED;
                changed = true;
            } else if wrong * self.unit[j] > WRONG {
                return None;
            } else if wrong > IDLE * all[j] {
                self.doubtful = true;
            }
        }
        for i in 0..self.tight.len() {
            if !self.tight[i] || problem.row_lower[i] == problem.row_upper[i] {
                continue;
            }
            let upper = problem.row_lower[i].is_infinite();
            let wrong = if upper { -at.prices[i] } else { at.prices[i] };
            if wrong > 0. && self.blocked[n + i] < FREED {
                self.tight[i] = false;
                self.blocked[n + i] = FREED;
                changed = true;
            } else if wrong / self.unit[n + i] > WRONG {
                return None;
            }
        }
        Some(changed)
    }

    /// Let go everything with a price of the wrong sign. If there is nothing,
    /// hold every column that is beyond a bound. A plan with a ceiling may
    /// touch it in two years only. Where a solver holds it in fifteen, a search
    /// that stays inside meets the ceiling again after every one it lets go.
    /// All at once can go in circles. When it does not get less any more, only
    /// the worst one changes, until less is wrong than ever before.
    fn exchange(&mut self, at: &Point) -> bool {
        let n = self.held.len();
        let problem = &self.system.problem;
        let mut wrong = Vec::new();
        for j in (1..n).filter(|&j| problem.lower[j] != problem.upper[j]) {
            let price = match self.held[j] {
                Some(true) => -at.slopes[j],
                Some(false) => at.slopes[j],
                None => continue,
            };
            wrong.push((j, price * self.unit[j]));
        }
        for i in 0..self.tight.len() {
            if self.tight[i] && problem.row_lower[i] != problem.row_upper[i] {
                let upper = problem.row_lower[i].is_infinite();
                let price = if upper { -at.prices[i] } else { at.prices[i] };
                wrong.push((n + i, price / self.unit[n + i]));
            }
        }
        wrong.retain(|(_, price)| *price > WRONG);
        let free = (1..n).filter(|&j| self.held[j].is_none());
        let beyond = free
            .map(|j| {
                let beyond = (problem.lower[j] - at.x[j]).max(at.x[j] - problem.upper[j]);
                let unit = if self.unit[j] > 0. { self.unit[j] } else { 1. };
                (j, beyond / unit)
            })
            .filter(|(_, beyond)| *beyond > 0.);
        let beyond: Vec<_> = beyond.collect();
        let all = wrong.len() + beyond.len();
        self.fewest = match self.fewest {
            (fewest, _) if all < fewest => (all, 0),
            (fewest, since) => (fewest, since + 1),
        };
        let release = !wrong.is_empty();
        if !release {
            wrong = beyond;
        }
        if self.fewest.1 >= TOGETHER {
            let worst = wrong.into_iter().max_by(|a, b| a.1.total_cmp(&b.1));
            wrong = worst.into_iter().collect();
        }
        for &(k, _) in &wrong {
            if k >= n {
                self.tight[k - n] = false;
            } else if release {
                self.held[k] = None;
            } else {
                self.held[k] = Some(at.x[k] < problem.lower[k]);
            }
        }
        !wrong.is_empty()
    }

    /// Hold the rows that are missed by more than rounding, and let go the
    /// columns that can move the right way. The search can start there: a
    /// solver takes what is below its absolute tolerance for feasible. A row
    /// that is held already can have lost its columns to their bounds.
    fn tighten(&mut self, at: &Point) -> bool {
        let problem = &self.system.problem;
        let size = terms(&problem.jacobian, &at.jacobian, &at.x, self.tight.len());
        // The change of the value that is wanted.
        let wanted: Vec<_> = (0..self.tight.len())
            .map(|i| {
                let (v, lo, up) = (at.values[i], problem.row_lower[i], problem.row_upper[i]);
                let miss = (lo - v).max(0.) - (v - up).max(0.);
                if miss.abs() > SAME * size[i] {
                    miss
                } else {
                    0.
                }
            })
            .collect();
        let mut changed = false;
        for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (i as usize, j as usize);
            let fixed = problem.lower[j] == problem.upper[j];
            let helps = self.held[j].is_some_and(|lower| (wanted[i] * g > 0.) == lower);
            // Not a second time for a row that was held before.
            let again = self.tight[i] && self.blocked[j] >= FREED;
            if wanted[i] * g != 0. && !fixed && helps && !again {
                self.held[j] = None;
                if self.tight[i] {
                    self.blocked[j] = FREED;
                    changed = true;
                }
            }
        }
        for (tight, wanted) in self.tight.iter_mut().zip(&wanted) {
            let new = *wanted != 0. && !*tight;
            *tight |= new;
            changed |= new;
        }
        changed
    }

    /// How much of a step fits before a bound or a row is in the way, and
    /// whether one of them is held from now on.
    fn room(&mut self, at: &Point, step: &[f64], near: bool) -> (f64, bool) {
        let n = self.held.len();
        let problem = &self.system.problem;
        let mut change = vec![0.; self.tight.len()];
        for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            change[i as usize] += g * step[j as usize];
        }
        let columns = (0..n).map(|j| (j, step[j], at.x[j], problem.lower[j], problem.upper[j]));
        let rows = (0..self.tight.len()).filter(|&i| !self.tight[i]);
        let rows = rows.map(|i| {
            let (lo, up) = (problem.row_lower[i], problem.row_upper[i]);
            (n + i, change[i], at.values[i], lo, up)
        });
        let mut part = 1f64;
        let mut held = Vec::new();
        for (k, d, v, lo, up) in columns.chain(rows).filter(|(_, d, ..)| *d != 0.) {
            let room = if d < 0. { v - lo } else { up - v }.max(0.);
            if d.abs() <= room {
                continue;
            }
            part = part.min(0.9 * room / d.abs());
            self.blocked[k] = self.blocked[k].saturating_add(1);
            if near || self.blocked[k] >= HELD || room < 1e-2 * d.abs() {
                held.push((k, d < 0.));
            }
        }
        for &(k, lower) in &held {
            if k < n {
                self.held[k] = Some(lower);
            } else {
                self.tight[k - n] = true;
            }
        }
        (part, !held.is_empty())
    }

    /// The parts of the slope of every column, without the signs. Those of
    /// some rows can stay out.
    fn parts(&self, at: &Point, without: &[bool]) -> Vec<f64> {
        let mut all = vec![0f64; at.x.len()];
        all[0] = 1.;
        for (&[i, j], g) in self.system.problem.jacobian.iter().zip(&at.jacobian) {
            if !without[i as usize] {
                all[j as usize] += (g * at.prices[i as usize]).abs();
            }
        }
        all
    }

    /// Whether a level that no other row holds back runs off. An asymptote has
    /// no optimum, but far out rounding hides its slope or gives it any sign.
    /// An optimum draws a larger level back, from many distances in a row.
    fn climbs(&mut self, at: &Point, k: &Matrix, gone: &[bool], nothing: &[bool]) -> bool {
        let held = self.determined(at, k, nothing);
        let idle = self.idle();
        let problem = &self.system.problem;
        let mut rows = vec![0; at.x.len()];
        for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            rows[j as usize] += usize::from(g * at.prices[i as usize] != 0.);
        }
        let mut far = Vec::new();
        for (&j, gone) in k.columns.iter().zip(gone) {
            let most = 2. * at.x[j];
            let inside = problem.lower[j] < most && most < problem.upper[j];
            if j == 0 || *gone || rows[j] > 1 || held[j] || idle[j] || !inside {
                continue;
            }
            let from = self.origin[j];
            let grown = at.x[j].abs() > 2. * if from > 0. { from } else { 1. };
            if grown || at.slopes[j] * at.x[j] < 0. {
                far.push((j, grown));
            }
        }
        // All at once first. Levels that only count together, as in x - y,
        // each need a look of their own.
        let doubtful = self.not_drawn_back(at, &far);
        doubtful.len() <= ALONE
            && doubtful
                .iter()
                .any(|one| !self.not_drawn_back(at, &[*one]).is_empty())
    }

    /// Levels that are linear and only part of inequalities with room left, such
    /// as a stock without a cost that only has to be large enough. A solver can
    /// leave one anywhere. No slope and no equation changes with it, so the
    /// others are at their optimum wherever it is.
    fn idle(&self) -> Vec<bool> {
        let problem = &self.system.problem;
        let mut idle = vec![true; problem.lower.len()];
        for &j in problem.hessian.iter().flatten() {
            idle[j as usize] = false;
        }
        for &[i, j] in &problem.jacobian {
            idle[j as usize] &= !self.tight[i as usize];
        }
        idle
    }

    /// Levels that only equations without a price determine. They count nowhere
    /// else and gain nothing. Of those that share such rows there are at most
    /// as many as rows: behind an asymptote one row would have to hold two.
    fn determined(&self, at: &Point, k: &Matrix, nothing: &[bool]) -> Vec<bool> {
        let problem = &self.system.problem;
        let mut alone = vec![false; at.x.len()];
        for &j in &k.columns {
            alone[j] = j != 0;
        }
        // Curvature draws a level back even where its slope is exactly 0.
        let levels = k.columns.len();
        for &(i, j, _) in k.entries.iter().filter(|e| e.0 < levels && e.1 < levels) {
            (alone[k.columns[i]], alone[k.columns[j]]) = (false, false);
        }
        let mut free = vec![Vec::new(); at.prices.len()];
        for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (i as usize, j as usize);
            if !nothing[i] && g * at.prices[i] != 0. {
                alone[j] = false;
            } else if self.tight[i] && *g != 0. {
                free[i].push(j);
            }
        }
        fn root(of: &mut [usize], mut j: usize) -> usize {
            while of[j] != j {
                of[j] = of[of[j]];
                j = of[j];
            }
            j
        }
        let mut of: Vec<_> = (0..at.x.len()).collect();
        for row in &mut free {
            row.retain(|j| alone[*j]);
            for pair in row.windows(2) {
                let (a, b) = (root(&mut of, pair[0]), root(&mut of, pair[1]));
                of[a] = b;
            }
        }
        let mut spare = vec![0i64; at.x.len()];
        for row in &free {
            if let Some(j) = row.first() {
                spare[root(&mut of, *j)] += 1;
            }
        }
        for j in (0..at.x.len()).filter(|j| alone[*j]) {
            spare[root(&mut of, j)] -= 1;
        }
        let held = |j: usize| alone[j] && spare[root(&mut of, j)] >= 0;
        (0..at.x.len()).map(held).collect()
    }

    /// Those of the levels that nothing draws back where they are larger. One
    /// that has not grown only counts if it is never drawn back.
    fn not_drawn_back(&mut self, at: &Point, far: &[(usize, bool)]) -> Vec<(usize, bool)> {
        let mut row = vec![0; far.len()];
        let mut most = row.clone();
        for step in (0..19).take_while(|_| !far.is_empty()) {
            let mut x = at.x.clone();
            for (j, _) in far {
                x[*j] *= 1. + 1e-6 * f64::from(1 << step);
            }
            let Some(there) = self.at(x, at.prices.clone()) else {
                break;
            };
            for (((j, _), row), most) in far.iter().zip(&mut row).zip(&mut most) {
                let back = there.slopes[*j] * at.x[*j] > 0.;
                *row = if back { *row + 1 } else { 0 };
                *most = (*most).max(*row);
            }
        }
        let each = far.iter().zip(most);
        each.filter(|((_, grown), most)| *most < if *grown { DRAWN } else { 1 })
            .map(|(one, _)| *one)
            .collect()
    }

    /// Rows whose price has no digits that count, as where all levels go to
    /// 0. A price that balances a slope of others, though, is no such price,
    /// unless that slope has vanished as well since the search began.
    fn worthless(&self, at: &Point, k: &Matrix, gone: &[bool]) -> Vec<bool> {
        let mut nothing = vec![false; at.prices.len()];
        let all = self.parts(at, &nothing);
        for (&i, gone) in k.rows.iter().zip(&gone[k.columns.len()..]) {
            nothing[i] = *gone;
        }
        let rest = self.parts(at, &nothing);
        let mut needed = vec![false; nothing.len()];
        for (&[i, j], g) in self.system.problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (i as usize, j as usize);
            let least = SAME * all[j];
            let real = rest[j] > least.max(EQUAL * self.began[j]);
            needed[i] |= real && (g * at.prices[i]).abs() > least;
        }
        let each = nothing.iter().zip(needed);
        each.map(|(nothing, needed)| *nothing && !needed).collect()
    }

    /// The rows that only pass the price of the objective on, such as
    /// `loss =e= a + b` and `a =e= sum(t, sqr(x(t)))`. Every column that does so
    /// is free and linear, and all its other prices are known. These prices are
    /// numbers like 0.5, however small the levels are: never rounding.
    fn passed_on(&self, jacobian: &[f64]) -> Passed {
        let problem = &self.system.problem;
        let mut fixed: Vec<_> = self.held.iter().map(Option::is_some).collect();
        for &j in problem.hessian.iter().flatten() {
            fixed[j as usize] = true;
        }
        let mut rows = vec![Vec::new(); fixed.len()];
        let mut columns = vec![Vec::new(); self.tight.len()];
        for (&[i, j], &g) in problem.jacobian.iter().zip(jacobian) {
            let (i, j) = (i as usize, j as usize);
            if self.tight[i] && g != 0. {
                rows[j].push((i, g));
                columns[i].push(j);
            }
        }
        let mut left: Vec<_> = rows.iter().map(Vec::len).collect();
        let mut passed: Vec<Option<f64>> = vec![None; columns.len()];
        let mut order = Vec::new();
        let mut open = vec![0];
        while let Some(j) = open.pop() {
            if left[j] != 1 || fixed[j] {
                continue;
            }
            if let Some(&(i, slope)) = rows[j].iter().find(|(i, _)| passed[*i].is_none()) {
                let others = rows[j].iter().filter_map(|(i, g)| Some(g * passed[*i]?));
                let own = if j == 0 { self.sign() } else { 0. };
                passed[i] = Some(-sum(others.chain([own])) / slope);
                order.push((i, j, slope));
                columns[i].iter().for_each(|&j| left[j] -= 1);
                open.extend(&columns[i]);
            }
        }
        Passed {
            prices: passed,
            order,
        }
    }

    /// The point with the prices that are known. A step would also find them, but
    /// only up to rounding. Where all levels go to 0, so do their units, and in
    /// those 1e8 instead of 0.04 is no error at all. The levels that these rows
    /// define are computed as well. After a whole step a loss of squares is off
    /// by the square of the step, and measured by a loss of 1e-9 a step that is
    /// right would look like a wrong one.
    fn priced(&mut self, x: Vec<f64>, prices: Vec<f64>) -> Option<Point> {
        let mut at = self.at(x, prices)?;
        if !self.fine {
            return Some(at);
        }
        let passed = self.passed_on(&at.jacobian);
        for (price, known) in at.prices.iter_mut().zip(passed.prices) {
            *price = known.unwrap_or(*price);
        }
        let problem = &self.system.problem;
        let mut entries = vec![Vec::new(); at.x.len()];
        for (&[i, j], &g) in problem.jacobian.iter().zip(&at.jacobian) {
            entries[j as usize].push((i as usize, g));
        }
        // The last ones are made of no other.
        let (mut x, mut rest) = (at.x.clone(), at.values.clone());
        for &(i, j, slope) in passed.order.iter().rev() {
            let new = x[j] - rest[i] / slope;
            if problem.lower[j] <= new && new <= problem.upper[j] {
                let moved = new - x[j];
                x[j] = new;
                entries[j].iter().for_each(|(i, g)| rest[*i] += g * moved);
            }
        }
        if x != at.x && self.system.graph.constraints(&x, &mut rest) {
            (at.x, at.values) = (x, rest);
        }
        self.price(&mut at).then_some(at)
    }

    /// Where the slopes of the rows vanish together no finite prices exist.
    /// They grow until rounding hides it, but they still balance a part of
    /// the slope of some column that is no rounding.
    fn runs_off(
        &self,
        at: &Point,
        k: &Matrix,
        step: &[f64],
        noise: &[f64],
        nothing: &[bool],
    ) -> bool {
        let n = k.columns.len();
        let passed = self.passed_on(&at.jacobian).prices;
        // By how much rounding may move a price that has no digit left. One
        // whose columns are all held has none to lose.
        let mut lost = vec![0f64; at.prices.len()];
        for (q, &i) in k.rows.iter().enumerate() {
            let moves = step[n + q].abs().max(8. * noise[n + q]) * k.scale[n + q];
            let known = self.fine && (passed[i].is_some() || k.alone[n + q]);
            if !nothing[i] && !known && moves > LOST * at.prices[i].abs() {
                lost[i] = moves;
            }
        }
        let all = self.parts(at, &vec![false; lost.len()]);
        // Rounding spreads through all rows, and is as small as the largest
        // slopes make it. In the units of the start they can be compared. When
        // the gaps of a policy are closed, its last prices are nothing else. One
        // that runs off is among the largest.
        let sized = self.began.iter().zip(&self.unit).skip(1);
        let most = sized.fold(0f64, |a, (v, u)| a.max(v * u));
        let mut slopes = self.system.problem.jacobian.iter().zip(&at.jacobian);
        slopes.any(|(&[i, j], g)| {
            let (i, j) = (i as usize, j as usize);
            let part = (g * at.prices[i]).abs();
            let real = part * self.unit[j] > IDLE * most || self.unit[j] == 0.;
            // A price can also be small by chance, where its sign changes.
            // Rounding that no slope feels is no loss.
            let felt = (g * lost[i]).abs() > UNFELT * all[j];
            let counts = !self.fine || self.held[j].is_none() && real && felt;
            lost[i] > 0. && counts && part > SAME * all[j]
        })
    }

    /// Newton's method from the point, with a change of what is held when
    /// a bound is in the way or a price has the wrong sign.
    fn follow(&mut self, x: Vec<f64>, prices: Vec<f64>) -> Option<(Point, Vec<f64>)> {
        let mut at = self.on_bounds(x, prices)?;
        self.began = self.parts(&at, &vec![false; at.prices.len()]);
        let mut last = f64::INFINITY;
        let mut stuck = false;
        let mut slow = 0;
        let mut plain = 0;
        // Where the search could have ended, and by how much that may move.
        let mut first: Option<(Point, Vec<f64>)> = None;
        // One year of a plan that is let go may only show that the next one has
        // to go as well, and every one takes a few rounds.
        let rounds = if self.beyond {
            ROUNDS.max(4 * at.x.len()).min(10 * ROUNDS)
        } else {
            ROUNDS
        };
        for _ in 0..rounds {
            if self.system.remaining() == 0. || !self.system.steps_left() {
                return None;
            }
            self.system.iterations += 1;
            let k = self.matrix(&at)?;
            let factors = k.factor(|| self.system.remaining() == 0.)?;
            let misfit = self.misfit(&at, &k);
            let step = k.solve(&factors, &misfit)?;
            let length = norm(&step);
            let known = k.columns.iter().map(|&j| at.x[j]);
            let known = known.chain(k.rows.iter().map(|&i| at.prices[i]));
            let known: Vec<_> = known.zip(&k.scale).map(|(v, s)| v / s).collect();
            let sized = known.iter().zip(&k.alone).filter(|(_, alone)| !**alone);
            let least = NOTHING * sized.fold(0f64, |a, (v, _)| a.max(v.abs()));
            if self.fine && !least.is_finite() {
                return None;
            }
            // A level or price that goes to 0 has no size to compare with.
            let gone = |(d, v): (&f64, &f64)| v.abs().max((v + d).abs()) <= least;
            let mut gone: Vec<_> = step.iter().zip(&known).map(gone).collect();
            if self.fine {
                let levels = k.columns.len();
                let bends = bends(levels, &k.entries, &known);
                let vanished = vanished(levels, &k.entries, &bends, &known, &step);
                for (gone, vanished) in gone.iter_mut().zip(vanished) {
                    *gone |= vanished;
                }
                let passed = self.passed_on(&at.jacobian).prices;
                for (gone, &i) in gone[levels..].iter_mut().zip(&k.rows) {
                    *gone &= passed[i].is_none();
                }
            }
            let mut noise = vec![0.; step.len()];
            let mut hidden = 0f64;
            let settled = |part: f64, noise: &[f64]| {
                let mut each = step.iter().zip(&known).zip(noise.iter().zip(&gone));
                each.all(|((d, v), (n, gone))| {
                    *gone || d.abs() <= (8. * n).max(part * v.abs().max(d.abs()))
                })
            };
            let mut done = settled(SETTLED, &noise);
            // Where rows depend on each other their prices can shift
            // together, and there even rounding makes a long step.
            let stalled = length > last / 2.;
            if done || stalled || length <= NEAR {
                (noise, hidden) = self.noise(&at, &k, &factors)?;
                let most = noise.iter().fold(0f64, |a, v| a.max(*v));
                done |= settled(SETTLED, &noise)
                    || stalled && (length <= 8. * most || settled(SAME / 10., &noise));
            }
            // In a curved valley a step that is short enough to be rounding can
            // still lead on. Levels that move are left only if no step helps.
            let mut levels = step.iter().zip(&known).zip(&gone).take(k.columns.len());
            let moves = levels.any(|((d, v), gone)| !gone && d.abs() > SAME * v.abs().max(NEAR));
            let mut left = vec![0.; at.x.len()];
            for (q, &j) in k.columns.iter().enumerate() {
                left[j] = step[q].abs().max(noise[q]) * k.scale[q];
                if self.fine && gone[q] {
                    left[j] = left[j].max(at.x[j].abs());
                }
            }
            if done && (stuck || !moves) {
                let changed = if self.beyond {
                    self.exchange(&at) || self.tighten(&at)
                } else {
                    self.tighten(&at) || self.release(&at)?
                };
                if changed {
                    (last, stuck, first) = (f64::INFINITY, false, None);
                    at = self.on_bounds(at.x, at.prices)?;
                    continue;
                }
                // In a long valley rounding can hide a slope that still leads
                // somewhere.
                let digit = f64::EPSILON * at.x[0].abs();
                if hidden.max(gain(k.columns.len(), &misfit, &step)) > super::TOL.max(digit) {
                    return None;
                }
                let nothing = self.worthless(&at, &k, &gone);
                if factors.negative != k.rows.len()
                    || self.runs_off(&at, &k, &step, &noise, &nothing)
                    || self.climbs(&at, &k, &gone, &nothing)
                {
                    return None;
                }
                if self.fine
                    && first.is_none()
                    && let Some(last) = self.last_step(&at, &k, &factors, &step)
                {
                    at = last;
                }
                for (price, _) in at.prices.iter_mut().zip(&nothing).filter(|p| *p.1) {
                    *price = 0.;
                }
                // The prices of dependent rows drift with every step. If the
                // levels stayed, the first ones are the best.
                return first
                    .filter(|(old, left)| {
                        let each = old.x.iter().zip(&at.x).zip(left);
                        each.into_iter()
                            .all(|((old, new), left)| (old - new).abs() <= 10. * left)
                    })
                    .or(Some((at, left)));
            }
            if done && first.is_none() {
                first = Some((at.clone(), left));
            }
            let mut dx = vec![0.; at.x.len()];
            let mut dm = vec![0.; at.prices.len()];
            for (q, d) in step.iter().zip(&k.scale).map(|(d, s)| d * s).enumerate() {
                match k.columns.get(q) {
                    Some(&j) => dx[j] = d,
                    None => dm[k.rows[q - k.columns.len()]] = d,
                }
            }
            let (mut part, held) = if self.beyond {
                (1., false)
            } else {
                self.room(&at, &dx, length <= NEAR)
            };
            if held {
                (last, first) = (f64::INFINITY, None);
                at = self.on_bounds(at.x, at.prices)?;
                continue;
            }
            // The length of the next step in the same units has to fall.
            let next = loop {
                if part < SHORTEST {
                    break None;
                }
                let along = |v: &[f64], d: &[f64]| -> Vec<f64> {
                    v.iter().zip(d).map(|(v, d)| v + part * d).collect()
                };
                if let Some(trial) = self.priced(along(&at.x, &dx), along(&at.prices, &dm))
                    && let Some(rest) = k.solve(&factors, &self.misfit(&trial, &k))
                    && norm(&rest) <= (1. - part / 10.) * length
                {
                    break Some(trial);
                }
                part /= 2.;
            };
            let creeps = part == 1. && (length <= NEAR || self.beyond) && length > 0.3 * last;
            slow = if creeps { slow + 1 } else { 0 };
            if slow > ENDLESS {
                self.endless = true;
                return None;
            }
            last = length;
            match next {
                Some(next) if self.plain => {
                    (at, last) = (next, f64::INFINITY);
                    self.plain = false;
                }
                Some(next) => at = next,
                // Nothing better in double precision: the next round says
                // whether this is near enough.
                None if settled(SAME / 10., &noise) => (last, stuck) = (0., true),
                // What is held has changed, and a price can be a rest of what it
                // was before. Its rows then hardly count in such a unit.
                None if self.beyond && !self.plain && plain < TOGETHER => {
                    (self.plain, last) = (true, f64::INFINITY);
                    plain += 1;
                }
                None => return None,
            }
        }
        None
    }
}

/// The equations and derivatives in other units.
///
/// IPOPT estimates the first price of the row `z =e= f(x)` by least squares.
/// In a log-likelihood it comes out several times too small, and with it
/// the curvature, so the first steps are as much too long and end where
/// the function is flat. The true price is known, and used for that row.
struct Scaled<'a> {
    definition: Option<(usize, f64)>,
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
        out.iter_mut()
            .zip(&self.jacobian)
            .for_each(|(v, s)| *v *= s);
        defined
    }
    fn hessian(&mut self, y: &[f64], prices: &[f64], out: &mut [f64]) -> bool {
        let x = self.plain(y);
        let mut prices: Vec<_> = prices.iter().zip(self.row).map(|(m, r)| m * r).collect();
        if let Some((row, price)) = self.definition {
            prices[row] = price;
        }
        let defined = self.graph.hessian(&x, &prices, out);
        out.iter_mut().zip(&self.hessian).for_each(|(v, s)| *v *= s);
        defined
    }
}

/// Search again from an accepted point in units in which slopes,
/// curvature and most quantities are near 1. In these the tolerances of
/// the solver are relative ones.
fn again(
    system: &mut System,
    from: &[f64],
    units: &[f64],
    definition: Option<(usize, f64)>,
) -> Option<Candidate> {
    let own = &system.problem;
    let n = from.len();
    let sizes = from.iter().zip(units).skip(1);
    let sizes = sizes.filter(|(x, u)| **x != 0. && **u > 0.);
    let mut sizes: Vec<_> = sizes.map(|(x, u)| u / x.abs()).collect();
    sizes.sort_by(f64::total_cmp);
    let usual = *sizes.get(sizes.len() / 2)?;
    // The objective counts in its own unit, and so do all prices.
    let price = usual * usual;
    let scaled = |v: &f64, by: f64| if *v > 0. { v * by } else { 1. };
    let mut unit: Vec<_> = units[..n].iter().map(|u| scaled(u, 1. / usual)).collect();
    unit[0] = 1. / price;
    let row: Vec<_> = units[n..].iter().map(|u| scaled(u, usual)).collect();
    let divided = |v: &[f64]| -> Vec<f64> { v.iter().zip(&unit).map(|(v, u)| v / u).collect() };
    let problem = opengams_native::nonlinear::Problem {
        lower: divided(&own.lower),
        upper: divided(&own.upper),
        row_lower: own.row_lower.clone(),
        row_upper: own.row_upper.clone(),
        objective: own.objective,
        jacobian: own.jacobian.clone(),
        hessian: own.hessian.clone(),
        settings: own.settings.clone(),
    };
    let mut start = divided(from);
    for (x, (lo, up)) in start
        .iter_mut()
        .zip(problem.lower.iter().zip(&problem.upper))
    {
        *x = x.max(*lo).min(*up);
    }
    if unit
        .iter()
        .chain(&row)
        .chain(&start)
        .any(|v| !v.is_finite())
    {
        return None;
    }
    let mut options = system.limit;
    options.iterations = AGAIN.min(options.iterations.saturating_sub(system.iterations));
    options.seconds = system.remaining();
    options.bound_relax = 0.;
    let slopes = own.jacobian.iter();
    let bends = own.hessian.iter();
    let mut scaled = Scaled {
        jacobian: slopes
            .map(|&[i, j]| row[i as usize] * unit[j as usize])
            .collect(),
        hessian: bends
            .map(|&[i, j]| unit[i as usize] * unit[j as usize])
            .collect(),
        definition: definition.map(|(i, m)| (i, m * price)),
        graph: &mut system.graph,
        unit: &unit,
        row: &row,
    };
    let mut c = problem.solve(&start, &mut scaled, options).ok()?;
    system.iterations = system.iterations.saturating_add(c.iterations);
    if !matches!(c.status, 0 | 1) {
        return None;
    }
    for (j, u) in unit.iter().enumerate() {
        c.primal[j] *= u;
        c.lower_dual[j] /= u * price;
        c.upper_dual[j] /= u * price;
    }
    system.clip(&mut c.primal);
    for (m, r) in c.multipliers.iter_mut().zip(&row) {
        *m *= r / price;
    }
    Some(c)
}

impl Search<'_> {
    /// The optimum that Newton's method finds from the candidate.
    fn from(&mut self, c: &Candidate) -> Option<(Point, Vec<f64>)> {
        let problem = &self.system.problem;
        let fixed = |(lo, up): (&f64, &f64)| (lo == up).then_some(true);
        self.held = problem
            .lower
            .iter()
            .zip(&problem.upper)
            .map(fixed)
            .collect();
        self.tight = vec![true; problem.row_lower.len()];
        self.unit = vec![0.; self.held.len() + self.tight.len()];
        self.blocked = vec![0; self.unit.len()];
        self.fewest = (usize::MAX, 0);
        self.plain = false;
        let mut prices = c.multipliers.clone();
        if let Some((row, price)) = self.definition {
            prices[row] = price;
        }
        let at = self.at(c.primal.clone(), prices)?;
        let reduced = c.lower_dual.iter().zip(&c.upper_dual);
        let reduced: Vec<_> = reduced.map(|(l, u)| l - u).collect();
        self.choose(&at, &reduced)?;
        if !self.beyond {
            // The same search would fail again.
            let here = (self.fine, self.held.clone(), c.primal.clone());
            if self.tried.contains(&here) {
                return None;
            }
            self.tried.push(here);
        }
        self.follow(at.x, at.prices)
    }
}

impl Search<'_> {
    /// Whether the prices balance the slopes of all free columns, and the
    /// equations hold. Where all levels go to 0 an error in them can look like
    /// nothing in the units of the steps.
    fn is_sound(&self, at: &Point) -> bool {
        let all = self.parts(at, &vec![false; at.prices.len()]);
        let free = (0..all.len()).filter(|&j| self.held[j].is_none());
        let mut slopes = free.map(|j| at.slopes[j].abs() <= SAME * all[j]);
        slopes.all(|balanced| balanced) && self.missed(at) <= EQUAL
    }

    /// Whether the prices balance the slopes of all free columns roughly. At
    /// levels of 1e-308 no slope looks like anything in the units of the steps,
    /// and a price can be left at 0. Curvature by such prices hides a saddle.
    /// Only a slope counts that another price could balance and that is large
    /// beside its curvature as well: in a sum of squares it is a rest of terms
    /// that cancel, and only rounding. These are the columns where it does not,
    /// then the same among those that no price could balance.
    fn unbalanced(&mut self, at: &Point) -> Option<[Vec<usize>; 2]> {
        let n = at.x.len();
        let mut all = self.parts(at, &vec![false; at.prices.len()]);
        let problem = &self.system.problem;
        let mut curvature = vec![0.; problem.hessian.len()];
        let graph = &mut self.system.graph;
        if !graph.hessian(&at.x, &at.prices, &mut curvature) {
            return None;
        }
        for (&[i, j], v) in problem.hessian.iter().zip(&curvature) {
            let (i, j) = (i as usize, j as usize);
            all[i] += (v * at.x[j]).abs();
            all[j] += (v * at.x[i]).abs();
        }
        let mut priced = vec![false; n];
        let mut home = vec![false; at.prices.len()];
        for &[i, j] in &problem.jacobian {
            home[i as usize] |= j == 0;
        }
        for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            priced[j as usize] |= *g != 0. && self.tight[i as usize] && !home[i as usize];
        }
        // The prices of late years fade, and what is missing there is nothing.
        let most = at.prices.iter().fold(0f64, |a, m| a.max(m.abs()));
        let mut size = vec![0f64; n];
        for (&[_, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
            size[j as usize] = size[j as usize].max(g.abs());
        }
        let free = (0..n).filter(|&j| self.held[j].is_none());
        let open = free.filter(|&j| {
            let slope = at.slopes[j].abs();
            slope > newton::ROUGHLY * all[j] && slope > SAME * size[j] * most
        });
        let (open, other) = open.partition(|&j| priced[j]);
        Some([open, other])
    }

    /// The point if its prices balance the slopes, if need be with the prices
    /// that are known. A level of 1e-27 that stands for 0 never does: each step
    /// halves it, and its slope too. At 0 itself the slope has to be gone, and
    /// no row may notice the difference. The point stays, for at 0 a fourth
    /// power would seem flat.
    fn balanced(&mut self, mut at: Point) -> Option<Point> {
        if self.unbalanced(&at)?[0].is_empty() {
            return Some(at);
        }
        let passed = self.passed_on(&at.jacobian);
        for (price, known) in at.prices.iter_mut().zip(passed.prices) {
            *price = known.unwrap_or(*price);
        }
        if !self.price(&mut at) {
            return None;
        }
        // Without the largest of them, the others can lose their balance.
        let (mut x, mut there) = (at.x.clone(), None);
        loop {
            let end = there.as_ref().unwrap_or(&at);
            let [mut open, other] = self.unbalanced(end)?;
            if open.is_empty() {
                break;
            }
            // One that is at 0 can wait for another that pulls at it.
            if open.iter().all(|&j| x[j] == 0.) {
                open.extend(other);
            }
            let problem = &self.system.problem;
            let inside = |j: usize| (problem.lower[j]..=problem.upper[j]).contains(&0.);
            let most = at.x.iter().skip(1).fold(0f64, |a, x| a.max(x.abs()));
            let speck = |x: f64| x.abs() <= f64::EPSILON.powi(2) * most;
            if open.iter().all(|&j| x[j] == 0.) || !open.iter().all(|&j| inside(j)) {
                return None;
            }
            for (j, x) in x.iter_mut().enumerate().skip(1) {
                if open.contains(&j) || speck(*x) && inside(j) {
                    *x = 0.;
                }
            }
            there = Some(self.at(x.clone(), at.prices.clone())?);
        }
        let Some(there) = there else {
            return Some(at);
        };
        // A row between levels that all stand for 0 can only get better.
        let problem = &self.system.problem;
        let size = terms(&problem.jacobian, &at.jacobian, &at.x, at.values.len());
        let holds = |i: usize| {
            let (lo, up) = (problem.row_lower[i], problem.row_upper[i]);
            let miss = |v: f64| (lo - v).max(v - up);
            (there.values[i] - at.values[i]).abs() <= EQUAL * size[i]
                || miss(there.values[i]) <= miss(at.values[i])
        };
        (0..size.len()).all(holds).then_some(at)
    }

    /// Whether all rows with a price are at their limit. Where every column of
    /// a limit stands at 0, no step brings it there, and it keeps a price that
    /// hides a slope.
    fn is_at_limits(&self, at: &Point) -> bool {
        let problem = &self.system.problem;
        let size = terms(&problem.jacobian, &at.jacobian, &at.x, at.values.len());
        (0..size.len()).all(|i| {
            let (v, cost) = (at.values[i].abs(), (at.prices[i] * at.values[i]).abs());
            let one_sided = problem.row_lower[i] != problem.row_upper[i];
            !one_sided || v <= SAME * size[i] || cost <= SAME * at.x[0].abs()
        })
    }

    /// By how much the equations miss at most, as a part of their terms.
    fn missed(&self, at: &Point) -> f64 {
        let pattern = &self.system.problem.jacobian;
        let size = terms(pattern, &at.jacobian, &at.x, at.values.len());
        let rows = at.values.iter().zip(size).zip(&self.tight);
        // Without any terms only a row that asks for 0 holds.
        let rows = rows.filter(|((v, _), tight)| **tight && **v != 0.);
        rows.fold(0., |a, ((v, size), _)| a.max(v.abs() / size))
    }

    /// The point after the step that is small enough to end with, if the next
    /// one is clearly shorter. It brings the last digits. The gaps of a policy
    /// fade to 1e-20, and such a step is no shorter than the one before, but the
    /// equations between them hold only after it.
    fn last_step(
        &mut self,
        at: &Point,
        k: &Matrix,
        factors: &inertia::Factors,
        step: &[f64],
    ) -> Option<Point> {
        let (mut x, mut prices) = (at.x.clone(), at.prices.clone());
        for (q, (d, s)) in step.iter().zip(&k.scale).enumerate() {
            match k.columns.get(q) {
                Some(&j) => x[j] += d * s,
                None => prices[k.rows[q - k.columns.len()]] += d * s,
            }
        }
        let problem = &self.system.problem;
        let mut sides = x.iter().zip(problem.lower.iter().zip(&problem.upper));
        if !sides.all(|(x, (lo, up))| lo <= x && x <= up) {
            return None;
        }
        let there = self.priced(x, prices)?;
        let rest = k.solve(factors, &self.misfit(&there, k))?;
        let shorter = norm(&rest) < norm(step) / 10.;
        let missed = self.missed(at);
        let needed = missed > EQUAL && self.missed(&there) < missed / 10.;
        (shorter || needed).then_some(there)
    }

    /// A row whose price is 0 up to rounding hardly counts in the units of the
    /// steps, and can stay unsolved. With units of its own the same search
    /// goes on from there.
    fn with_all_rows(&mut self, end: (Point, Vec<f64>)) -> (Point, Vec<f64>) {
        let at = &end.0;
        let problem = &self.system.problem;
        let size = terms(&problem.jacobian, &at.jacobian, &at.x, at.values.len());
        let mut rows = at.values.iter().zip(size).zip(&self.tight);
        if self.bare || !rows.any(|((v, size), tight)| *tight && v.abs() > EQUAL * size) {
            return end;
        }
        self.bare = true;
        self.follow(at.x.clone(), at.prices.clone()).unwrap_or(end)
    }

    /// Levels that are only rounding are 0, if all rows hold as well with that.
    /// The change of a rate that stays at its bound comes out as 1e-240, and
    /// beside that no equation holds in its own units. The terms of one row
    /// have to vanish together, so a wider limit can fit where a narrow one
    /// does not. What is no number with all digits once squared goes in any case.
    /// The same holds for what is nothing beside the square of all rounding, as
    /// long as the objective gets no worse without it.
    fn without_specks(&mut self, at: Point, noise: &[f64]) -> Point {
        let size = {
            let pattern = &self.system.problem.jacobian;
            terms(pattern, &at.jacobian, &at.x, at.values.len())
        };
        let gain = |s: &Self, a: &Point| {
            let (row, price) = s.definition?;
            Some(s.sign() * a.x[0] + a.values[row] * price)
        };
        let most = at.x.iter().skip(1).fold(0f64, |a, x| a.max(x.abs()));
        let far = f64::EPSILON.powi(2) * most;
        let limits = [2., 10., 100., 0.];
        let before = gain(self, &at);
        let wide = limits
            .iter()
            .filter(|_| before.is_some())
            .map(|v| (*v, far));
        for (limit, floor) in wide
            .chain(limits.iter().map(|v| (*v, 0.)))
            .collect::<Vec<_>>()
        {
            // A rate that weighs nothing in the objective has no digit there,
            // and is still no speck: its row needs it.
            let mut needed = vec![false; at.x.len()];
            for _ in 0..3 {
                let problem = &self.system.problem;
                let mut x = at.x.clone();
                for (j, x) in x.iter_mut().enumerate() {
                    let inside = (problem.lower[j]..=problem.upper[j]).contains(&0.);
                    let least = (limit * noise[j]).max(f64::MIN_POSITIVE.sqrt()).max(floor);
                    if inside && !needed[j] && x.abs() <= least {
                        *x = 0.;
                    }
                }
                if x == at.x {
                    break;
                }
                let Some(there) = self.at(x, at.prices.clone()) else {
                    break;
                };
                let problem = &self.system.problem;
                let holds = |i: usize| {
                    let (lo, up) = (problem.row_lower[i], problem.row_upper[i]);
                    let miss = |v: f64| (lo - v).max(v - up);
                    miss(there.values[i]) <= miss(at.values[i]).max(ROUNDING * size[i])
                };
                let holds: Vec<_> = (0..size.len()).map(holds).collect();
                let worse = floor > 0. && gain(self, &there) > before;
                if worse {
                    break;
                }
                if holds.iter().all(|holds| *holds) {
                    return there;
                }
                for (&[i, j], g) in problem.jacobian.iter().zip(&at.jacobian) {
                    let (i, j) = (i as usize, j as usize);
                    needed[j] |= !holds[i] && (g * at.x[j]).abs() > SAME * size[i];
                }
            }
        }
        at
    }
}

impl System {
    /// The limit of the user counts all searches together.
    fn steps_left(&self) -> bool {
        self.iterations < self.limit.iterations
    }
}

/// Quantities that only a report asks for, each with the equation that
/// defines it. Nothing else depends on them, so the prices of their rows are
/// 0. Solvers leave some rounding there, which says nothing about units, and
/// the curved ones only shorten the steps of all others.
struct Report {
    /// Row, column and slope, in the order in which they can be computed.
    /// Those of one group do not depend on each other.
    groups: Vec<Vec<(usize, usize, f64)>>,
}

/// The level of a column a little aside. Each one moves by its own factor. A
/// ratio stays the same if all of them grow alike, and is not constant.
fn nudged(j: usize, x: f64, lo: f64, up: f64) -> f64 {
    // The parts of the golden ratio do not repeat.
    const GOLDEN: f64 = 0.618_033_988_749_894_9;
    let part = 1e-3 * (1. + (GOLDEN * j as f64).fract());
    if lo == up {
        x
    } else if x != 0. {
        x + part * x.abs()
    } else if up > 0. {
        part.min(up)
    } else {
        (-part).max(lo)
    }
}

impl Report {
    fn new(system: &mut System, x: &[f64]) -> Option<Self> {
        let problem = &system.problem;
        let count = problem.jacobian.len();
        let (mut here, mut aside) = (vec![0.; count], vec![0.; count]);
        let columns = problem.lower.iter().zip(&problem.upper);
        let each = x.iter().zip(columns).enumerate();
        let other: Vec<_> = each
            .map(|(j, (&x, (&lo, &up)))| nudged(j, x, lo, up))
            .collect();
        if !system.graph.jacobian(x, &mut here) || !system.graph.jacobian(&other, &mut aside) {
            return None;
        }
        // The slope has to be a number. One that vanishes at the optimum
        // says nothing about the price.
        let constant = |k: usize| here[k].is_normal() && here[k] == aside[k];
        let inside = |j: usize| {
            let room = (x[j] - problem.lower[j]).min(problem.upper[j] - x[j]);
            j > 0 && room > SAME * x[j].abs()
        };
        let mut rows = vec![Vec::new(); x.len()];
        let mut columns = vec![Vec::new(); problem.row_lower.len()];
        for (k, &[i, j]) in problem.jacobian.iter().enumerate() {
            rows[j as usize].push((i as usize, k));
            columns[i as usize].push(j as usize);
        }
        let mut left: Vec<_> = rows.iter().map(Vec::len).collect();
        let mut open: Vec<_> = (0..x.len()).collect();
        let mut gone = vec![false; columns.len()];
        let mut found = Vec::new();
        while let Some(j) = open.pop() {
            if left[j] != 1 || !inside(j) {
                continue;
            }
            let Some(&(i, k)) = rows[j].iter().find(|(i, _)| !gone[*i]) else {
                continue;
            };
            if !constant(k) || problem.row_lower[i] != problem.row_upper[i] {
                continue;
            }
            gone[i] = true;
            found.push((i, j, here[k]));
            columns[i].iter().for_each(|&j| left[j] -= 1);
            open.extend(&columns[i]);
        }
        // What leaves last depends on nothing that left before.
        let mut depth = vec![0; x.len()];
        let mut groups = Vec::new();
        for one in found.into_iter().rev() {
            let deepest = columns[one.0].iter().map(|&j| depth[j]).max().unwrap_or(0);
            depth[one.1] = deepest + 1;
            if deepest == groups.len() {
                groups.push(Vec::new());
            }
            groups[deepest].push(one);
        }
        (!groups.is_empty() && groups.len() <= DEEPEST).then_some(Self { groups })
    }

    fn each(&self) -> impl Iterator<Item = (usize, usize, f64)> {
        self.groups.iter().flatten().copied()
    }

    /// The model without these rows, and with their columns fixed.
    fn without(&self, p: &Problem, x: &[f64]) -> Problem {
        let mut q = p.clone();
        let rows = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n");
        let rows: Vec<_> = rows.map(|(i, _)| i).collect();
        for (i, j, _) in self.each() {
            q.rows[rows[i]].sense = "n";
            (q.cols[j].lo, q.cols[j].up) = (x[j], x[j]);
        }
        q
    }

    /// Compute the columns from the others. False if one leaves its bounds.
    fn fill(&self, system: &mut System, x: &mut [f64]) -> bool {
        let mut values = vec![0.; system.problem.row_lower.len()];
        for group in &self.groups {
            // The second pass removes the rounding of a long way.
            for _ in 0..2 {
                if !system.graph.constraints(x, &mut values) {
                    return false;
                }
                for &(i, j, slope) in group {
                    x[j] -= values[i] / slope;
                }
            }
        }
        let problem = &system.problem;
        self.each().all(|(_, j, _)| {
            x[j].is_finite() && (problem.lower[j]..=problem.upper[j]).contains(&x[j])
        })
    }
}

/// The optimum next to a point that a solver reports.
fn beside(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> Option<Found> {
    let started = crate::clock::Instant::now();
    if claim.primal.len() != p.cols.len() || claim.primal.iter().any(|x| !x.is_finite()) {
        return None;
    }
    let mut system = System::new(p, s).ok()?;
    let mut x = claim.primal.clone();
    defined(p, &mut x);
    if let Some(report) = Report::new(&mut system, &x) {
        let mut claim = claim.clone();
        claim.primal = x;
        let q = report.without(p, &claim.primal);
        let found = search(&q, s, &claim, seconds);
        // Without its bounds, a report can hide what decides.
        let limited = |j: usize| p.cols[j].lo.is_finite() || p.cols[j].up.is_finite();
        if found.is_none() && !report.each().any(|(_, j, _)| limited(j)) {
            return None;
        }
        if let Some(mut found) = found
            && report.fill(&mut system, &mut found.candidate.primal)
        {
            let mut gone = vec![false; system.problem.row_lower.len()];
            for (i, j, _) in report.each() {
                gone[i] = true;
                found.idle[j] = false;
            }
            let zero = if s.maximize { 0. } else { -0. };
            let mut rest = std::mem::take(&mut found.candidate.multipliers).into_iter();
            let each = gone
                .iter()
                .map(|gone| if *gone { Some(zero) } else { rest.next() });
            found.candidate.multipliers = each.collect::<Option<_>>()?;
            return Some(found);
        }
    }
    let left = seconds - started.elapsed().as_secs_f64();
    (left > 0.).then(|| search(p, s, claim, left))?
}

fn search(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> Option<Found> {
    let n = p.cols.len();
    let mut system = System::new(p, s).ok()?;
    system.limit.seconds = seconds;
    system.iterations = claim.iterations;
    let mut from = local::reported(p, s, claim);
    let given = (claim.reduced.len(), claim.duals.len()) == (n, p.rows.len());
    let mut prices = claim.reduced.iter().chain(&claim.duals);
    if !given || prices.any(|v| !v.is_finite()) {
        from.lower_dual = vec![0.; n];
        from.upper_dual = vec![0.; n];
        from.multipliers = vec![0.; system.problem.row_lower.len()];
    }
    defined(p, &mut from.primal);
    let definition = ObjectiveScale::divided(p, 1.).map(|scale| {
        let before = p.rows[..scale.row].iter().filter(|r| r.sense != "n");
        let sign = system.problem.objective.map_or(1., |(_, s)| s);
        (before.count(), -sign / scale.coef())
    });
    let mut search = Search {
        system: &mut system,
        held: Vec::new(),
        tight: Vec::new(),
        unit: Vec::new(),
        blocked: Vec::new(),
        definition,
        near: false,
        tried: Vec::new(),
        beyond: false,
        fewest: (usize::MAX, 0),
        bare: false,
        endless: false,
        doubtful: false,
        fine: false,
        plain: false,
        began: Vec::new(),
        origin: (p.cols.iter().zip(&from.primal))
            .map(|(v, x)| x.abs().min(v.initial.abs()))
            .collect(),
    };
    // A solver leaves a price at every bound. Beside a tiny objective those
    // can hold far too much, such as all rates of a policy at 0, and from
    // there no step may lead back. Only there the 1e-6 of a solver is a
    // part of the objective that matters.
    let tiny = super::TOL > SAME * from.primal[0].abs();
    let mut end = search.from(&from);
    let mut c = None;
    if end.is_none() && !search.unit.is_empty() && !search.endless {
        let units = search.unit.clone();
        c = again(search.system, &from.primal, &units, search.definition);
        end = c.as_ref().and_then(|c| search.from(c));
    }
    let sound = |search: &Search, end: &Option<(Point, Vec<f64>)>| {
        let end = end.as_ref();
        end.is_some_and(|(at, _)| search.is_sound(at))
    };
    if tiny && !sound(&search, &end) {
        let before = (
            search.held.clone(),
            search.tight.clone(),
            search.unit.clone(),
        );
        (search.fine, search.endless) = (true, false);
        let mut other = search.from(&from);
        if other.is_none() && !search.endless {
            if c.is_none() && !search.unit.is_empty() {
                let units = search.unit.clone();
                c = again(search.system, &from.primal, &units, search.definition);
            }
            other = c.as_ref().and_then(|c| search.from(c));
            for beyond in [false, true] {
                if other.is_none() && !search.endless {
                    (search.near, search.beyond, search.bare) = (true, beyond, beyond);
                    let there = c.as_ref().and_then(|c| search.from(c));
                    other = there.or_else(|| search.from(&from));
                }
            }
        }
        if other.is_some() {
            end = other;
        } else {
            (search.held, search.tight, search.unit) = before;
            search.fine = false;
        }
    }
    // A level that was let go once is held again, and not let go a second time.
    // So it can stay at its bound against its price. Where that matters, all
    // that is held is looked at once more.
    if tiny && search.doubtful && end.is_some() {
        let before = (
            search.held.clone(),
            search.tight.clone(),
            search.unit.clone(),
        );
        (search.near, search.beyond, search.bare) = (true, true, true);
        let fine = std::mem::replace(&mut search.fine, true);
        match search.from(&from) {
            Some(other) => end = Some(other),
            None => {
                (search.held, search.tight, search.unit) = before;
                search.fine = fine;
            }
        }
    }
    let mut end = end?;
    if tiny {
        end = search.with_all_rows(end);
        end.0 = search.without_specks(end.0, &end.1);
    }
    let (at, noise) = end;
    let at = search.balanced(at).filter(|at| search.is_at_limits(at))?;
    // A price of exactly 0 must not come out as -0.
    let sign = if s.maximize { -1. } else { 1. };
    let price = |side: f64| -> Vec<f64> {
        let problem = &search.system.problem;
        let fixed = |j: usize| problem.lower[j] == problem.upper[j];
        let each = search.held.iter().zip(&at.slopes).enumerate();
        // A little of the wrong sign is no price of the other bound, which can
        // be infinite.
        each.map(|(j, (held, z))| match held {
            Some(lower) if side * z > 0. && (fixed(j) || *lower == (side > 0.)) => side * z,
            _ if side > 0. => sign * 0.,
            _ => 0.,
        })
        .collect()
    };
    let zero = |v: &f64, zero: f64| if *v == 0. { zero } else { *v };
    let pattern = &search.system.problem.jacobian;
    let size = terms(pattern, &at.jacobian, &at.x, at.values.len());
    let room = room(pattern, &at.jacobian, &size, n);
    let mut priced = vec![0f64; n];
    for (&[i, j], g) in pattern.iter().zip(&at.jacobian) {
        priced[j as usize] += (g * at.prices[i as usize]).abs();
    }
    let idle = (0..n)
        .map(|j| match search.held[j] {
            Some(_) => at.slopes[j].abs() <= IDLE * priced[j],
            None => priced[j] * search.unit[j] <= IDLE,
        })
        .collect();
    let problem = &search.system.problem;
    let mut linear = vec![false; n];
    for &[i, j] in pattern {
        linear[j as usize] |= problem.row_lower[i as usize] == problem.row_upper[i as usize];
    }
    for &j in problem.hessian.iter().flatten() {
        linear[j as usize] = false;
    }
    let multipliers = at.prices.iter().map(|m| zero(m, -sign * 0.)).collect();
    Some(Found {
        candidate: Candidate {
            status: 0,
            lower_dual: price(1.),
            upper_dual: price(-1.),
            primal: at.x.iter().map(|x| zero(x, 0.)).collect(),
            multipliers,
            iterations: 1,
            regularization: 0.,
        },
        noise,
        room,
        idle,
        linear,
        iterations: system.iterations,
    })
}

/// The model and a point of it with every quantity counted by its size.
fn by_size(p: &Problem, s: &Solve, c: &Candidate) -> Option<(Problem, Candidate, System)> {
    let (mut q, factors, sizes) = own(p, s, &c.primal, true)?;
    let unit = |j: usize| sizes.get(&j).copied().unwrap_or(1.);
    let mut own = Candidate {
        primal: c
            .primal
            .iter()
            .enumerate()
            .map(|(j, x)| x / unit(j))
            .collect(),
        lower_dual: c
            .lower_dual
            .iter()
            .enumerate()
            .map(|(j, z)| z * unit(j))
            .collect(),
        upper_dual: c
            .upper_dual
            .iter()
            .enumerate()
            .map(|(j, z)| z * unit(j))
            .collect(),
        multipliers: c
            .multipliers
            .iter()
            .zip(&factors)
            .map(|(m, f)| m / f)
            .collect(),
        ..*c
    };
    let size = own.primal[0].abs();
    let scale = match ObjectiveScale::detect(&q, &own.primal) {
        ObjectiveUnits::Small(scale) => Some(scale),
        _ if size > 100. => ObjectiveScale::divided(&q, size),
        _ => None,
    };
    let mut tiny = None;
    if let Some(scale) = scale {
        let before = q.rows[..scale.row].iter().filter(|r| r.sense != "n");
        tiny = (scale.factor > 1.).then(|| before.count());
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
    let mut system = System::new(&q, s).ok()?;
    system.tiny = tiny;
    Some((q, own, system))
}

/// The usual check takes steps of about 1, which can leave the domain of
/// a function where all quantities are tiny. Repeat it with every
/// quantity counted by its size. The equations count as written.
fn in_own_units(p: &Problem, s: &Solve, c: &Candidate, asked: Asked, seconds: f64) -> bool {
    let Some((q, mut own, mut system)) = by_size(p, s, c) else {
        return false;
    };
    system.limit.seconds = seconds;
    system.brief = asked.brief;
    // A small level hides the curvature of its column, and then the check
    // below stays open. The numbers as written can prove it for all at once.
    let until = crate::clock::Instant::now();
    let late = || until.elapsed().as_secs_f64() > 0.25 * seconds;
    system.convex = !super::shape::convex(&q, &own)
        && crate::proof::curvature::convex_objective(p, s.maximize, late);
    system.settled = true;
    let before = own.primal.clone();
    let verdict = system.verify(&q, &mut own, None);
    // The check may end at a neighbour that is better in the last digits.
    let moves = own.primal.iter().zip(&before).skip(1);
    let far = moves.map(|(a, b)| (a - b).abs()).fold(0f64, f64::max);
    // A level of 0 does not show its unit. Where the objective is another one,
    // so is the point, however little its columns moved.
    let (new, old) = (own.primal[0], before[0]);
    let other = (new - old).abs() > super::TOL * old.abs().max(1.);
    let flat = asked.strict && system.weak;
    matches!(verdict, Ok((2, 1, _))) && !flat && !other && far <= SAME && stated(p, s, &c.primal)
}

/// The size of every row: its slopes times the levels.
fn terms(pattern: &[[i32; 2]], slopes: &[f64], x: &[f64], rows: usize) -> Vec<f64> {
    let mut size = vec![0f64; rows];
    for (&[i, j], v) in pattern.iter().zip(slopes) {
        size[i as usize] += (v * x[j as usize]).abs();
    }
    size
}

/// A level of 0 has no size. A change of it counts where it is as large as
/// the other terms of its rows.
fn room(pattern: &[[i32; 2]], slopes: &[f64], size: &[f64], columns: usize) -> Vec<f64> {
    let mut room = vec![f64::INFINITY; columns];
    for (&[i, j], v) in pattern.iter().zip(slopes) {
        let (size, j) = (size[i as usize], j as usize);
        if *v != 0. && size > 0. {
            room[j] = room[j].min(size / v.abs());
        }
    }
    room
}

/// What each linear row can miss without a trace: one of its columns makes up
/// for it by a move that is rounding in all other rows. The gaps of a policy
/// fade to 1e-40, and the equation between them has no digits left. The moves
/// of the columns are there as well.
fn unseen(p: &Problem, system: &System, slopes: &[f64], x: &[f64], size: &[f64]) -> [Vec<f64>; 2] {
    let problem = &system.problem;
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    let linear: Vec<_> = rows.map(|r| r.affine.is_some()).collect();
    // The smallest room of a column, in which row, and the next one.
    let mut rooms = vec![(f64::INFINITY, usize::MAX, f64::INFINITY); x.len()];
    let each = || {
        problem
            .jacobian
            .iter()
            .zip(slopes)
            .filter(|(_, v)| **v != 0.)
    };
    for (&[i, j], v) in each() {
        let (i, room) = (i as usize, &mut rooms[j as usize]);
        let here = size[i] / v.abs();
        if here < room.0 {
            *room = (here, i, room.0);
        } else {
            room.2 = room.2.min(here);
        }
    }
    let mut miss = vec![0f64; size.len()];
    let mut most = vec![0f64; x.len()];
    for (&[i, j], v) in each() {
        let (i, j) = (i as usize, j as usize);
        let (first, row, second) = rooms[j];
        let moves = f64::EPSILON * if row == i { second } else { first };
        let free = problem.lower[j] < x[j] - moves && x[j] + moves < problem.upper[j];
        if j > 0 && linear[i] && moves.is_finite() && free {
            miss[i] = miss[i].max(moves * v.abs());
            most[j] = most[j].max(moves);
        }
    }
    [miss, most]
}

/// The model with every column counted in its own unit and every row by the
/// size of its terms. The factor of every equation or inequality is there
/// as well. With powers of two it is the same model, not only nearly.
///
/// A tolerance of 1e-6 is nothing for levels of 1e11, which have no such
/// digits, and everything for x*y =e= 0 at x = y = 1e-9. Measured by its
/// terms, x*y never meets that row unless one of them is 0. The full slopes
/// count: a large term that cancels in the row excuses nothing.
fn own(p: &Problem, s: &Solve, x: &[f64], small: bool) -> Option<(Problem, Vec<f64>, Sizes)> {
    let power = |v: f64| v.log2().round().exp2();
    let mut system = System::new(p, s).ok()?;
    let mut slopes = vec![0.; system.problem.jacobian.len()];
    if !system.graph.jacobian(x, &mut slopes) {
        return None;
    }
    let size = terms(
        &system.problem.jacobian,
        &slopes,
        x,
        system.problem.row_lower.len(),
    );
    let [least, moves] = unseen(p, &system, &slopes, x, &size);
    let mut unit: Vec<_> = x.iter().map(|x| x.abs()).collect();
    if small {
        let room = room(&system.problem.jacobian, &slopes, &size, x.len());
        let mut bent = vec![false; x.len()];
        for j in system.problem.hessian.iter().flatten() {
            bent[*j as usize] = true;
        }
        for (((u, room), bent), moves) in unit.iter_mut().zip(room).zip(bent).zip(moves) {
            // What rounding leaves of 0 has no size either. Under a root or
            // a logarithm even the smallest quantity has its own.
            let speck = CURVED * f64::EPSILON * room;
            if *u == 0. || !bent && room.is_finite() && *u <= speck {
                *u = room;
            }
            *u = u.max(moves);
        }
    }
    let units = unit.into_iter().enumerate().skip(1);
    let units = units.map(|(j, u)| (j, power(u)));
    let sizes: Sizes = units
        .filter(|(_, u)| u.is_normal() && (small || *u > 1.))
        .collect();
    let mut q = p.clone();
    change_units(&mut q, x, &sizes)?;
    let own = ObjectiveScale::divided(p, 1.).map(|scale| scale.row);
    let mut factors = vec![1.; size.len()];
    let rows = q
        .rows
        .iter_mut()
        .enumerate()
        .filter(|(_, r)| r.sense != "n");
    let each = size.iter().zip(least).zip(&mut factors);
    for ((i, row), ((&size, least), factor)) in rows.zip(each) {
        let digits = if row.affine.is_some() { DIGITS } else { CURVED };
        let miss = digits * f64::EPSILON * size;
        let wanted = if own == Some(i) || size == 0. {
            1.
        } else if small {
            1. / size.max(least)
        } else if miss > super::TOL {
            super::TOL / miss
        } else {
            1.
        };
        if wanted == 1. {
            continue;
        }
        *factor = power(wanted);
        if !factor.is_normal() {
            return None;
        }
        let times = |steps: &[Step]| -> Vec<Step> {
            let mut out = vec![Step::Number(*factor)];
            out.extend(steps);
            out.push(Step::Binary(Op::Mul));
            out
        };
        row.expression = times(&row.expression);
        row.rhs *= *factor;
        row.level_shift *= *factor;
        if let Some(a) = &mut row.affine {
            a.terms.values_mut().for_each(|g| *g *= *factor);
            a.constant *= *factor;
        } else {
            row.folded = times(&row.folded);
        }
    }
    Some((q, factors, sizes))
}

/// Do the rows hold in the units of the model, by the usual check, and are
/// they the rows that the solver sees? Only levels above 1 are divided for
/// the second question. Their rounding alone would exceed its limits.
fn stated(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    let inspect = || System::new(p, s)?.inspect(p, x);
    let Ok(Some(check)) = inspect() else {
        return false;
    };
    if !check.collected || !matches!(check.written, Ok(true)) {
        return false;
    }
    let Some((mut q, _, sizes)) = own(p, s, x, false) else {
        return false;
    };
    let unit = |j: usize| sizes.get(&j).copied().unwrap_or(1.);
    let mut y: Vec<_> = x.iter().enumerate().map(|(j, x)| x / unit(j)).collect();
    if x[0].abs() > 1.
        && let Some(scale) = ObjectiveScale::divided(&q, x[0].abs())
    {
        y[0] *= scale.factor;
        scale.apply(&mut q);
    }
    super::as_written(&q, s, &y).unwrap_or(false)
}

/// The row that defines the objective.
pub(super) fn definition(p: &Problem) -> Option<usize> {
    ObjectiveScale::divided(p, 1.).map(|scale| scale.row)
}

/// The objective that its definition gives, to the last digit.
pub(super) fn defined(p: &Problem, x: &mut [f64]) -> bool {
    let Some(scale) = ObjectiveScale::divided(p, 1.) else {
        return true;
    };
    let mut known = false;
    for _ in 0..2 {
        let row = &p.rows[scale.row];
        if let Some([lo, up]) = crate::proof::written_range(p, row, x)
            && let y = x[0] - (lo / 2. + up / 2.) / scale.coef()
            && y.is_finite()
        {
            x[0] = y.max(p.cols[0].lo).min(p.cols[0].up);
            known = true;
        }
    }
    known
}

/// Move an accepted optimum to the exact one, if they differ.
pub(super) fn refined(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    if seconds <= 0. {
        return first;
    }
    let started = crate::clock::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    let fixed = crate::proof::constant_objective(p);
    if fixed.is_none() && open(&first) {
        return withheld(p, s, first, true, seconds);
    }
    if first.model_status != 2 {
        return first;
    }
    let mut found = match fixed {
        Some(fixed) => super::closest::refined(p, s, first, fixed, seconds),
        None => nearest(p, s, first, seconds),
    };
    // With a fixed objective `sharp` decides, which also has Newton's root.
    if !super::is_fixed(p) && off(p, &found.primal) {
        (found.model_status, found.solve_status) = (7, 4);
        found.message = newton::ROUGH.into();
        if fixed.is_none() {
            found = withheld(p, s, found, true, left());
        }
    } else if fixed.is_none()
        && let Some(better) = from_start(p, s, &found, left())
    {
        return better;
    }
    found
}

/// Units so far from 1 hide slopes and curvature from absolute checks.
const FOREIGN: f64 = 1e3;
/// A gain by more than this part of the objective is no matter of digits.
const CLEAR: f64 = 1e-4;

/// A model with every quantity counted by its size at a point.
struct BySize {
    problem: Problem,
    sizes: Sizes,
    /// The point, as the model counts and by size.
    at: Vec<f64>,
    start: Vec<f64>,
    scale: Option<ObjectiveScale>,
    /// Whether a quantity or the objective is far from 1 as written.
    foreign: bool,
}

impl BySize {
    fn new(p: &Problem, s: &Solve, x: &[f64]) -> Option<Self> {
        let (q, _, sizes) = own(p, s, x, true)?;
        let unit = |j: usize| sizes.get(&j).copied().unwrap_or(1.);
        let mut at = x.to_vec();
        defined(p, &mut at);
        let start: Vec<_> = at.iter().enumerate().map(|(j, x)| x / unit(j)).collect();
        let size = start[0].abs();
        let scale = match ObjectiveScale::detect(&q, &start) {
            ObjectiveUnits::Small(scale) => Some(scale),
            _ if size > 100. => ObjectiveScale::divided(&q, size),
            _ => None,
        };
        let far = |u: f64| !(1. / FOREIGN..=FOREIGN).contains(&u);
        // A loss is also near 0 where a fit is good. The start shows its size.
        let ordinary = || {
            let mut x: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            defined(p, &mut x) && x[0].is_finite() && !far(x[0])
        };
        let foreign = (1..start.len()).any(|j| at[j] != 0. && far(unit(j)))
            || scale.as_ref().is_some_and(|scale| far(scale.factor)) && !ordinary();
        Some(Self {
            problem: q,
            sizes,
            at,
            start,
            scale,
            foreign,
        })
    }
}

/// Whether some level is another one, and not only in its digits.
fn elsewhere(x: &[f64], from: &[f64]) -> bool {
    let mut each = x.iter().zip(from).skip(1);
    each.any(|(a, b)| (a - b).abs() > BESIDE * a.abs().max(b.abs()))
}

/// A price that is rounding beside the largest one, and that the first search
/// has found to be 0, is 0.
fn settle(better: &mut Solution, first: &Solution) {
    let largest = |prices: &[f64]| prices.iter().fold(0f64, |a, m| a.max(m.abs()));
    // All come from the same equations, and share their rounding.
    let all = largest(&better.reduced).max(largest(&better.duals));
    for (prices, first) in [
        (&mut better.reduced, &first.reduced),
        (&mut better.duals, &first.duals),
    ] {
        let rounding = (EQUAL * largest(prices)).max(f64::EPSILON * all);
        if prices.len() == first.len() {
            for (price, first) in prices.iter_mut().zip(first) {
                if *first == 0. && price.abs() <= rounding {
                    *price = *first;
                }
            }
        }
    }
}

/// Whether a claim stands by itself with every quantity counted by its size.
/// A minimum stays one, although there is a better point far away.
fn stands(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> bool {
    let asked = Asked {
        brief: false,
        strict: false,
        moved: false,
    };
    is_sharp(p, s, claim, seconds)
        || is_priced(p, claim)
            && !off(p, &claim.primal)
            && in_own_units(p, s, &local::reported(p, s, claim), asked, seconds.max(0.))
}

fn is_priced(p: &Problem, claim: &Solution) -> bool {
    claim.model_status == 2
        && (claim.reduced.len(), claim.duals.len()) == (p.cols.len(), p.rows.len())
}

/// The same by its slopes and its curvature alone. Steps of a part of a level
/// of 10,000 can already lead over a hump, to another optimum.
fn is_sharp(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> bool {
    if !is_priced(p, claim) || off(p, &claim.primal) || !crate::auglag::smooth(p) {
        return false;
    }
    let c = local::reported(p, s, claim);
    let Some((q, own, mut system)) = by_size(p, s, &c) else {
        return false;
    };
    system.limit.seconds = seconds.max(0.);
    // The coefficients have to survive in the numbers that the solver sees.
    let at = system.holds(&q, &own.primal).ok().flatten();
    at.is_some_and(|at| system.is_sharp(&own, &at))
        && super::as_written(p, s, &c.primal).unwrap_or(false)
        && stated(p, s, &c.primal)
}

/// The same right after the first search, for quantities far from 1 as
/// written. Every direction seems flat there, and the usual search for a
/// saddle tries them all until the time is over. A point only counts if it is
/// confirmed in every direction.
pub(super) fn at_once(p: &Problem, s: &Solve, first: &Solution, seconds: f64) -> Option<Solution> {
    let started = crate::clock::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    if !matches!(
        (first.model_status, first.solve_status),
        (2, 1) | (7, 1 | 4)
    ) || first.primal.len() != p.cols.len()
        || crate::proof::constant_objective(p).is_some()
        || seconds <= 0.
        || !crate::auglag::smooth(p)
        || !BySize::new(p, s, &first.primal)?.foreign
    {
        return None;
    }
    if let Some(found) = beside(p, s, first, left())
        && !falls_short(p, s, &found.candidate)
        && (off(p, &first.primal) || as_good(p, s, &found.candidate, &first.primal))
        && let Some(mut better) = confirmed(p, s, found, true, left().max(0.))
    {
        if first.model_status == 2 {
            settle(&mut better, first);
        }
        if !elsewhere(&better.primal, &first.primal) || !is_sharp(p, s, first, 0.5 * left()) {
            better.solver = first.solver.clone();
            return Some(better);
        }
        return None;
    }
    let copy = Solution {
        primal: first.primal.clone(),
        reduced: first.reduced.clone(),
        duals: first.duals.clone(),
        model_status: first.model_status,
        solve_status: first.solve_status,
        solver: first.solver.clone(),
        iterations: first.iterations,
        ..Default::default()
    };
    let other = carried_on(p, s, copy, left());
    (other.model_status == 2 && other.primal != first.primal).then_some(other)
}

/// The end of the built-in solver, searched on from there with every
/// quantity counted by its size. In decimals its absolute checks can accept
/// a fit that has hardly begun. If the search still leads down, the first
/// point is no optimum: the better one counts if it is confirmed as written,
/// and otherwise there is no claim.
pub(super) fn carried_on(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let started = crate::clock::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    let steps = p.options.get("iterlim").copied().unwrap_or(100_000.) - f64::from(first.iterations);
    if !matches!(
        (first.model_status, first.solve_status),
        (2, 1) | (7, 1 | 4)
    ) || first.primal.len() != p.cols.len()
        || crate::proof::constant_objective(p).is_some()
        || steps < 1.
    {
        return first;
    }
    let Some(BySize {
        problem: mut q,
        sizes,
        at,
        mut start,
        scale,
        foreign,
    }) = BySize::new(p, s, &first.primal)
    else {
        return first;
    };
    let unit = |j: usize| sizes.get(&j).copied().unwrap_or(1.);
    let open = first.model_status == 7;
    if !open && !foreign {
        return first;
    }
    // Without this check the claim of such a point means little.
    let late = |mut first: Solution| {
        if left() <= 0. && !open {
            (first.model_status, first.solve_status) = (7, 3);
        }
        first
    };
    if left() <= 0. {
        return late(first);
    }
    if let Some(scale) = scale {
        start[0] *= scale.factor;
        scale.apply(&mut q);
    }
    for (v, x) in q.cols.iter_mut().zip(&start) {
        v.initial = *x;
    }
    q.options.insert("iterlim".into(), steps);
    q.options.insert("reslim".into(), left());
    let Ok(second) = crate::auglag::solve(&q, s) else {
        return first;
    };
    let iterations = first.iterations.saturating_add(second.iterations);
    if !matches!(second.model_status, 2 | 7) || second.primal.len() != p.cols.len() {
        return late(first);
    }
    let mut x: Vec<_> = second
        .primal
        .iter()
        .enumerate()
        .map(|(j, x)| (x * unit(j)).max(p.cols[j].lo).min(p.cols[j].up))
        .collect();
    if !defined(p, &mut x) {
        return first;
    }
    let sign = if s.maximize { -1. } else { 1. };
    let gain = |x: &[f64]| sign * (at[0] - x[0]);
    // Where a level is another one, less is enough.
    let clear = |x: &[f64]| {
        let part = if elsewhere(x, &at) { SAME } else { CLEAR };
        gain(x) > part * at[0].abs().max(x[0].abs())
    };
    // A loss of 1e-15 instead of 0 is right. So a level has to move by more
    // than digits as well, beside its start and its bounds.
    let visible = |x: &[f64]| {
        x.iter().zip(&at).zip(&p.cols).skip(1).any(|((a, b), v)| {
            let known = [v.initial, v.lo, v.up].into_iter();
            let known = known.filter(|v| v.is_finite()).map(f64::abs);
            let size = known.fold(a.abs().max(b.abs()), f64::max);
            (a - b).abs() > CLEAR * size
        })
    };
    let some = gain(&x) > IDLE * at[0].abs().max(x[0].abs()) && visible(&x);
    if !open && !some {
        return late(first);
    }
    let better = |x: &[f64]| clear(x) && visible(x) && !is_bought(p, &at, x);
    let mut refuted = better(&x);
    let claim = Solution {
        primal: x,
        iterations,
        ..Default::default()
    };
    if let Some(found) = beside(p, s, &claim, left())
        && (gain(&found.candidate.primal) > 0.
            || open && (off(p, &first.primal) || as_good(p, s, &found.candidate, &first.primal)))
        && !falls_short(p, s, &found.candidate)
    {
        refuted |= better(&found.candidate.primal);
        // At a kink the slopes of one side say nothing about the other one.
        if crate::auglag::smooth(p)
            && !(elsewhere(&found.candidate.primal, &first.primal)
                && is_sharp(p, s, &first, 0.5 * left()))
            && let Some(mut better) = {
                // Far away only the full check counts.
                let c = copy(&found.candidate);
                let near = open || !elsewhere(&c.primal, &first.primal);
                let iterations = found.iterations;
                confirmed(p, s, found, true, left().max(0.))
                    .or_else(|| near.then(|| sharp(p, s, c, iterations, left()))?)
            }
        {
            better.solver = first.solver.clone();
            return better;
        }
    }
    if !refuted {
        return late(first);
    }
    // The usual check, counted by size, sees what the first one overlooked.
    if stands(p, s, &first, left()) {
        return first;
    }
    Solution {
        model_status: 7,
        solve_status: 4,
        iterations,
        ..first
    }
}

/// Whether the point misses a row by more than a thousandth of its terms. A
/// row that only defines the objective may miss a value near 0.
fn off(p: &Problem, x: &[f64]) -> bool {
    let defines = |r: &crate::generate::Row| r.folded.contains(&Step::Column(0));
    let others = p.rows.iter().filter(|r| r.sense != "n" && !defines(r));
    newton::unmet(p, x, others)
}

/// A search that ended without a verdict, but not by the limit on time.
fn open(first: &Solution) -> bool {
    matches!(first.model_status, 7 | 12) && first.solve_status != 3
}

/// The same right after the first search, if that has no verdict. A search
/// from the start of the user can lead anywhere, for example to a worse
/// fit. Unless it ends beside the start, as from the base year of an
/// economy, it waits until all others have failed. `last`: there are none.
pub(super) fn early(p: &Problem, s: &Solve, first: Solution, last: bool, seconds: f64) -> Solution {
    if !open(&first) || seconds <= 0. || crate::proof::constant_objective(p).is_some() {
        return first;
    }
    withheld(p, s, first, last, seconds)
}

/// A point without a claim, often because the units of the model do not
/// fit the absolute checks. In balanced units it can still be confirmed.
fn withheld(p: &Problem, s: &Solve, first: Solution, last: bool, seconds: f64) -> Solution {
    let started = crate::clock::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    let initial = Solution {
        primal: p.cols.iter().map(|v| v.initial).collect(),
        iterations: first.iterations,
        ..Default::default()
    };
    for claim in [&first, &initial] {
        if left() <= 0. {
            break;
        }
        let Some(found) = beside(p, s, claim, left()) else {
            continue;
        };
        let point = &found.candidate.primal;
        let far = std::ptr::eq(claim, &initial) && !last && !beside_start(point, &initial.primal);
        if !far
            && !falls_short(p, s, &found.candidate)
            && let Some(mut better) = confirmed(p, s, found, true, left())
        {
            better.solver = first.solver.clone();
            return better;
        }
    }
    first
}

/// The optimum beside a point at which some levels are only one split of
/// their sum. Every other split is as good, so no check finds them strictly
/// best. That only the others have to be, with these held where they are.
pub(super) fn from_split(
    p: &Problem,
    s: &Solve,
    first: &Solution,
    x: Vec<f64>,
    held: &[usize],
    seconds: f64,
) -> Option<Solution> {
    let started = crate::clock::Instant::now();
    let left = || (seconds - started.elapsed().as_secs_f64()).max(0.);
    let priced = (first.reduced.len(), first.duals.len()) == (p.cols.len(), p.rows.len());
    if !priced || crate::proof::constant_objective(p).is_some() || seconds <= 0. {
        return None;
    }
    // Only the split changes. The prices of the search can be right, although
    // its point is none.
    let mut there = local::reported(p, s, first);
    there.primal = x;
    // A tiny slope can hold a level far away, and no check of slopes sees it.
    // The objective does.
    if falls_short(p, s, &there) || !as_good(p, s, &there, &first.primal) {
        return None;
    }
    let mut q = p.clone();
    for &j in held {
        (q.cols[j].lo, q.cols[j].up) = (there.primal[j], there.primal[j]);
    }
    let asked = |strict: bool| Asked {
        brief: false,
        strict,
        moved: false,
    };
    checked(&q, s, copy(&there), asked(true), left())?;
    for &j in held {
        (there.lower_dual[j], there.upper_dual[j]) = (0., 0.);
    }
    let (there, levels) = checked(p, s, there, asked(false), left())?;
    let better = super::solution(p, s, there, (2, 1), levels, first.iterations).ok()?;
    holds(p, &better).then_some(better)
}

/// The solution at a point whose slopes and curvature alone prove it. The usual
/// check tries weak directions with IPOPT, which can be missing.
fn sharp(p: &Problem, s: &Solve, c: Candidate, steps: i32, seconds: f64) -> Option<Solution> {
    let levels = super::levels(p, &c.primal);
    let better = super::solution(p, s, c, (2, 1), levels, steps).ok()?;
    (is_sharp(p, s, &better, seconds) && holds(p, &better)).then_some(better)
}

/// The solution at a point of the search, if every check agrees.
fn confirmed(p: &Problem, s: &Solve, found: Found, strict: bool, seconds: f64) -> Option<Solution> {
    let iterations = found.iterations;
    let started = crate::clock::Instant::now();
    let quick = checked(
        p,
        s,
        copy(&found.candidate),
        Asked {
            brief: true,
            strict,
            moved: false,
        },
        seconds,
    );
    let (c, levels) = quick.or_else(|| {
        let left = (seconds - started.elapsed().as_secs_f64()).max(0.);
        checked(
            p,
            s,
            found.candidate,
            Asked {
                brief: false,
                strict,
                moved: false,
            },
            left,
        )
    })?;
    let better = super::solution(p, s, c, (2, 1), levels, iterations).ok()?;
    holds(p, &better).then_some(better)
}

/// What every point has to show before it takes the place of another one.
fn holds(p: &Problem, better: &Solution) -> bool {
    !off(p, &better.primal) && super::quadratic::supports(p, better)
}

/// How much a check has to show.
#[derive(Clone, Copy)]
struct Asked {
    /// Without the dense search for descent, which takes long.
    brief: bool,
    /// Not even a flat direction. A solver has not accepted the point.
    strict: bool,
    /// The point is already one to which an earlier check has led.
    moved: bool,
}

fn checked(
    p: &Problem,
    s: &Solve,
    mut c: Candidate,
    asked: Asked,
    seconds: f64,
) -> Option<(Candidate, Vec<f64>)> {
    let mut system = System::new(p, s).ok()?;
    system.limit.seconds = seconds;
    system.brief = asked.brief;
    defined(p, &mut c.primal);
    let exact = copy(&c);
    // An objective without slopes of an ordinary size needs the check in
    // other units, as after every search.
    let ordinary = matches!(
        ObjectiveScale::detect(p, &c.primal),
        ObjectiveUnits::Ordinary
    );
    if ordinary
        && let Ok((2, 1, levels)) = system.verify(p, &mut c, None)
        && !(asked.strict && system.weak)
    {
        let mut each = c.primal.iter().zip(&exact.primal).skip(1);
        if each.all(|(a, b)| near(*a, *b)) {
            return Some((c, levels));
        }
        // The check ended somewhere else. That is a better optimum if the
        // search ends there too. Otherwise the point is only better by what
        // it misses, which absolute tolerances allow.
        if !asked.moved
            && let Ok(claim) = super::solution(p, s, c, (7, 4), levels, system.iterations)
            && let Some(other) = beside(p, s, &claim, system.remaining())
            && !as_good(p, s, &exact, &other.candidate.primal)
            && let Some(better) = {
                let asked = Asked {
                    moved: true,
                    ..asked
                };
                checked(p, s, other.candidate, asked, system.remaining())
            }
        {
            return Some(better);
        }
    }
    let own = in_own_units(p, s, &exact, asked, system.remaining());
    own.then(|| {
        let levels = super::levels(p, &exact.primal);
        (exact, levels)
    })
}

fn copy(c: &Candidate) -> Candidate {
    Candidate {
        primal: c.primal.clone(),
        lower_dual: c.lower_dual.clone(),
        upper_dual: c.upper_dual.clone(),
        multipliers: c.multipliers.clone(),
        ..*c
    }
}

/// The optimum beside the end of a search, if the sparse proof covers it
/// in the units of the model or in its own.
pub(super) fn proven(
    p: &Problem,
    s: &Solve,
    system: &mut System,
    c: &Candidate,
) -> Option<(Candidate, Vec<f64>)> {
    if crate::proof::constant_objective(p).is_some() {
        return None;
    }
    let levels = super::levels(p, &c.primal);
    let claim = super::solution(p, s, copy(c), (7, 4), levels, system.iterations).ok()?;
    let found = beside(p, s, &claim, system.remaining())?;
    if !as_good(p, s, &found.candidate, &c.primal) && !off(p, &c.primal)
        || falls_short(p, s, &found.candidate)
    {
        return None;
    }
    let iterations = found.iterations;
    let (c, levels) = checked(
        p,
        s,
        found.candidate,
        Asked {
            brief: true,
            strict: true,
            moved: false,
        },
        system.remaining(),
    )?;
    let better = super::solution(p, s, copy(&c), (2, 1), levels.clone(), iterations).ok()?;
    system.iterations = iterations;
    holds(p, &better).then_some((c, levels))
}

/// The same number, measured by its own size.
fn near(a: f64, b: f64) -> bool {
    (a - b).abs() <= SAME * a.abs().max(b.abs())
}

/// The search may not end at another optimum that is worse. In a tiny unit,
/// or beside a constant of 1e10, no usual limit shows that. So it may only
/// be behind by what the other point owes to what it misses.
pub(super) fn as_good(p: &Problem, s: &Solve, new: &Candidate, old: &[f64]) -> bool {
    // What a level gains beyond its bounds is no gain, for example behind the
    // pole of 1/x. Where the bound is the pole there is nothing to defend.
    let cols = p.cols.iter().zip(old);
    let mut old: Vec<_> = cols.map(|(v, x)| x.max(v.lo).min(v.up)).collect();
    if !defined(p, &mut old) && defined(p, &mut new.primal.clone()) {
        return true;
    }
    let sign = if s.maximize { -1. } else { 1. };
    let gain = sign * (new.primal[0] - old[0]);
    let size = new.primal[0].abs().max(old[0].abs());
    let digits = EQUAL * size.max(parts(p, &old));
    if gain <= digits {
        return true;
    }
    // The prices of rows that repeat each other can be of any size. They
    // count without a limit only beside the same optimum, or if a row is
    // really missed.
    let mut pairs = new.primal.iter().zip(&old).skip(1);
    let beside = pairs.all(|(a, b)| (a - b).abs() <= BESIDE * a.abs().max(b.abs()));
    let limit = if !beside && meets(p, &old, newton::ROUGHLY) {
        super::TOL.max(SAME * size)
    } else {
        f64::INFINITY
    };
    gain <= limit && gain <= 2. * owed(p, new, &old) + digits
}

/// The size of the terms whose sum is the objective. A profit of 1e-13 can be
/// the difference of two flows of 1e-4, and has only their digits.
fn parts(p: &Problem, x: &[f64]) -> f64 {
    let Some(scale) = ObjectiveScale::divided(p, 1.) else {
        return 0.;
    };
    let at = p.rows[scale.row].with_all_slopes(x, |_| {});
    let terms = at.map_or(0., |at| {
        let each = at.gradient.iter().filter(|(j, _)| **j != 0);
        each.map(|(&j, g)| (g * x[j]).abs()).sum()
    });
    terms / scale.coef().abs()
}

/// What a point gains by what it misses, at the prices of the optimum.
fn owed(p: &Problem, c: &Candidate, x: &[f64]) -> f64 {
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    let rows = rows.zip(&c.multipliers).filter(|(_, m)| **m != 0.);
    let rows = rows.map(|(r, m)| m.abs() * missed(p, r, x).unwrap_or(0.));
    let duals = c.lower_dual.iter().zip(&c.upper_dual);
    let sides = p.cols.iter().zip(x).zip(duals).skip(1);
    let sides = sides
        .map(|((v, x), (lo, up))| lo.abs() * (v.lo - x).max(0.) + up.abs() * (x - v.up).max(0.));
    rows.chain(sides).sum()
}

/// How far a point is on the wrong side of a row.
fn missed(p: &Problem, r: &crate::generate::Row, x: &[f64]) -> Option<f64> {
    let [lo, up] = crate::proof::written_range(p, r, x)?;
    let miss = match r.sense {
        "l" => up,
        "g" => -lo,
        _ => up.max(-lo),
    };
    Some(miss.max(0.))
}

/// Whether the levels are a tenth off the start or less, on average. A few
/// may be new, like a balance that is 0 in the base year or an investment
/// that doubles. This is only an estimate: among many data that start as they
/// are, a few parameters far off do not count. It decides about the order of
/// the searches, and never about a verdict.
fn beside_start(x: &[f64], start: &[f64]) -> bool {
    let each = x.iter().zip(start).skip(1).filter(|(a, b)| a != b);
    let change = |(a, b): (&f64, &f64)| (a - b).abs() / a.abs().max(b.abs());
    each.map(change).sum::<f64>() <= 0.1 * x.len() as f64
}

/// Whether a row is missed by a visible part of what its levels moved from the
/// other point. Beside a fixed term of 1e16, a miss of 1 is only rounding, but
/// all of a level of 1 that was given up for it.
fn is_bought(p: &Problem, from: &[f64], x: &[f64]) -> bool {
    p.rows.iter().filter(|r| r.sense != "n").any(|r| {
        let moved = r.with_all_slopes(x, |_| {}).map(|at| {
            let each = at
                .gradient
                .iter()
                .map(|(&j, g)| (g * (x[j] - from[j])).abs());
            each.fold(0., f64::max)
        });
        let miss = missed(p, r, x).zip(missed(p, r, from));
        !miss
            .zip(moved)
            .is_some_and(|((new, old), all)| new <= old.max(CLEAR * all))
    })
}

/// Whether every row holds up to this part of its own terms.
fn meets(p: &Problem, x: &[f64], part: f64) -> bool {
    p.rows.iter().filter(|r| r.sense != "n").all(|r| {
        let terms = r.with_all_slopes(x, |_| {}).map(|at| {
            let each = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
            each.sum::<f64>()
        });
        let miss = missed(p, r, x);
        miss.zip(terms).is_some_and(|(m, all)| m <= part * all)
    })
}

/// The start of the user, if it is a plan that meets everything.
fn plan(p: &Problem) -> Option<Vec<f64>> {
    let mut start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
    defined(p, &mut start);
    let inside = |(v, x): (&crate::generate::Column, &f64)| (v.lo..=v.up).contains(x);
    (p.cols.iter().zip(&start).all(inside) && meets(p, &start, SAME)).then_some(start)
}

/// Whether the user already had a better plan in the start. Another optimum
/// far from it may be a true one, but nobody asked for it.
fn falls_short(p: &Problem, s: &Solve, new: &Candidate) -> bool {
    plan(p).is_some_and(|start| !as_good(p, s, new, &start))
}

/// The optimum beside the start, if the start was better than the end of the
/// search. In a tiny unit a solver can stop anywhere, also behind it.
fn from_start(p: &Problem, s: &Solve, found: &Solution, seconds: f64) -> Option<Solution> {
    let started = crate::clock::Instant::now();
    let start = plan(p)?;
    let mut end = found.primal.clone();
    defined(p, &mut end);
    let sign = if s.maximize { -1. } else { 1. };
    let size = end[0].abs().max(start[0].abs());
    if sign * (end[0] - start[0]) <= IDLE * size || seconds <= 0. {
        return None;
    }
    let claim = Solution {
        primal: start,
        iterations: found.iterations,
        ..Default::default()
    };
    let other = beside(p, s, &claim, seconds)?;
    if falls_short(p, s, &other.candidate) {
        return None;
    }
    let left = seconds - started.elapsed().as_secs_f64();
    let mut better = confirmed(p, s, other, true, left.max(0.))?;
    better.solver = found.solver.clone();
    Some(better)
}

/// The exact optimum beside an accepted one, if the check covers it.
fn nearest(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let started = crate::clock::Instant::now();
    let left = || seconds - started.elapsed().as_secs_f64();
    // Without an exact optimum beside it, the point stands by itself. In a
    // valley as flat as its slopes are small, both of them rounding as written,
    // it can still be far from the optimum.
    let alone = |first: Solution| {
        let small = p.cols.len() <= 16 && p.rows.len() <= local::SMALL;
        let better = (small && left() > 0.).then(|| carried_on(p, s, first.clone(), left()));
        better
            .filter(|better| better.model_status == 2)
            .unwrap_or(first)
    };
    let Some(mut found) = beside(p, s, &first, seconds) else {
        return alone(first);
    };
    // Of several equally good solutions the first one stays: these columns
    // keep their levels, and the others are searched again. That point is
    // as good if no slope speaks against a level that was kept. An equation
    // can also determine a level that weighs nothing.
    let same = |j: usize| {
        let (new, old) = (found.candidate.primal[j], first.primal[j]);
        near(new, old) || (new - old).abs() <= f64::EPSILON * found.room[j]
    };
    let kept = (1..p.cols.len()).filter(|&j| found.idle[j] && !same(j));
    let kept: Vec<_> = kept.collect();
    if !kept.is_empty() && left() > 0. {
        let mut q = p.clone();
        for &j in &kept {
            (q.cols[j].lo, q.cols[j].up) = (first.primal[j], first.primal[j]);
        }
        if let Some(other) = beside(&q, s, &first, left())
            && kept.iter().all(|&j| other.idle[j])
            && (meets(p, &other.candidate.primal, SAME) || !meets(p, &found.candidate.primal, SAME))
        {
            found = other;
        }
    }
    let size = first
        .primal
        .iter()
        .skip(1)
        .fold(0f64, |a, x| a.max(x.abs()));
    let each = found.candidate.primal.iter().zip(&first.primal);
    let zeros = found.noise.iter().zip(&found.room);
    let same = each.zip(zeros).map(|((new, old), (noise, room))| {
        // A quantity that is 0 up to rounding has no size of its own.
        let zero = new.abs() <= 10. * noise;
        let unit = if zero {
            size.min(*room)
        } else {
            new.abs().max(old.abs())
        };
        (new - old).abs() <= SAME * unit
    });
    let same: Vec<_> = same.collect();
    if same.iter().skip(1).all(|same| *same) && !off(p, &first.primal) {
        return first;
    }
    // A first point that misses an equation has no objective to defend.
    if !as_good(p, s, &found.candidate, &first.primal) && !off(p, &first.primal) {
        return alone(first);
    }
    // A cost of 0 is a sum of rounding at the first point. If only such
    // defined quantities change, by less than the check can see, its verdict
    // holds for the exact point as well.
    let each = found.candidate.primal.iter().zip(&first.primal);
    let kinds = found.linear.iter().zip(&same);
    let defined = each.zip(kinds).all(|((new, old), (linear, same))| {
        let near = (new - old).abs() <= UNSEEN;
        *same || *linear && near
    });
    let point = defined.then(|| (copy(&found.candidate), found.iterations));
    let better = confirmed(p, s, found, false, left().clamp(0., LONGER));
    let Some(mut better) = better.or_else(|| {
        let (c, iterations) = point.filter(|(c, _)| stated(p, s, &c.primal))?;
        let levels = super::levels(p, &c.primal);
        let better = super::solution(p, s, c, (2, 1), levels, iterations).ok()?;
        holds(p, &better).then_some(better)
    }) else {
        return first;
    };
    better.solver = first.solver.clone();
    better.message = first.message.clone();
    better.degenerate = first.degenerate;
    better
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(source: &str) -> Option<Value> {
        let ready = opengams_native::nonlinear::available();
        if !ready || !opengams_native::precise::available() {
            return None;
        }
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert!(out["solves"][0].is_object(), "{out}");
        Some(out["solves"][0].clone())
    }

    fn levels(solve: &Value) -> Vec<f64> {
        let each = solve["primal"].as_array().unwrap().iter();
        each.map(|v| v.as_f64().unwrap_or(0.)).collect()
    }

    /// The equation has two branches. The start is on the cheap one.
    #[test]
    fn a_far_optimum_that_is_worse_than_the_start_is_not_confirmed() {
        let source = "Positive Variables x,y; Variable z; Equations o,b;
             o.. z =e= 1000*(0.5*x+0.5*y); b.. x+y-0.001*sqr(x-y) =e= 0.002;
             x.lo=1e-7; y.lo=1e-7; x.up=0.001; x.l=0.00080000008; y.l=0.0012000000799999998;
             option nlp=auglag, iterlim=250; Model m/all/; Solve m using nlp min z;";
        let Some(s) = solve(source) else { return };
        let cost = s["objective"].as_f64().unwrap();
        assert!(s["model_status"] != 2 || cost < 1.1, "{s}");
    }

    /// Both the slopes and the curvature along the valley between the two rates
    /// are rounding as written. The level was 28 % off with one of the builds.
    #[test]
    fn the_end_of_a_flat_valley_is_no_optimum() {
        let source = "set h/h0*h20/; parameter irf(h)/h0 1.8e-05, h1 -0.000399, h2 -0.000239,
             h3 -0.000338, h4 -0.000513, h5 -0.000517, h6 -0.000373, h7 -0.000269, h8 -0.000164,
             h9 -0.000113, h10 -0.00012, h11 -0.000257, h12 -6.5e-05, h13 1.4e-05, h14 -0.000293,
             h15 0.000136, h16 -0.000157, h17 -0.000139, h18 -0.000134, h19 0.00014, h20 5.2e-05/;
             variables a,r1,r2,loss; equation o;
             o.. loss =e= sum(h, sqr(a*(r1**(ord(h)-1) - r2**(ord(h)-1)) - irf(h)));
             r1.lo=0.7; r1.up=0.99; r2.lo=0.01; r2.up=0.7; r1.l=0.8; r2.l=0.3; a.l=-0.01;
             option nlp=ipopt; model m/all/; solve m using nlp min loss;";
        let Some(s) = solve(source) else { return };
        let loss = s["objective"].as_f64().unwrap();
        assert!(s["model_status"] != 2 || loss < 2.73094e-7, "{s}");
    }

    /// Without p, r and q the right plan is found in a moment. They define
    /// quantities for a report from it, and may not stand in the way.
    #[test]
    fn a_report_does_not_stop_the_search() {
        let source = "set t/1*120/; positive variables c(t),k(t); variables u,p(t),r(t),q(t);
             equations o,b(t),e(t),f(t),g(t);
             c.lo(t)=1e-30; c.l(t)=1; k.l(t)=10; k.fx('1')=100; p.l(t)=1; r.l(t)=1; q.l(t)=1;
             o.. u =e= sum(t,0.8**ord(t)*log(c(t))); b(t).. k(t+1) =l= k(t)-c(t);
             e(t).. p(t) =e= 1000*c(t)/7;
             f(t+1).. r(t+1) =e= (p(t+1)/p('1'))**(-2)*0.8**ord(t);
             g(t+1).. q(t+1) =e= -log(r(t+1))/ord(t);
             model m/all/; option nlp=ipopt; solve m using nlp max u;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let x = levels(&s);
        let columns = s["columns"].as_array().unwrap();
        let mut seen = 0;
        for (column, x) in columns.iter().zip(x) {
            let Some(t) = column[1][0].as_str().and_then(|t| t.parse::<i32>().ok()) else {
                continue;
            };
            let share = 0.8f64.powi(t - 1);
            let want = match column[0].as_str().unwrap() {
                "c" => 100. * share * 0.2 / (1. - 0.8f64.powi(120)),
                "r" => 1. / share,
                "q" => 0.8f64.ln(),
                _ => continue,
            };
            seen += 1;
            assert!((x / want - 1.).abs() < 1e-6, "{column}: {x} {want}");
        }
        assert_eq!(seen, 120 + 119 + 119);
    }

    /// An economy with a welfare to maximize, whose equations determine
    /// everything. The slack of the last balance is 0 up to rounding.
    #[test]
    fn an_economy_is_confirmed_in_any_unit() {
        let mut first = None;
        for unit in ["1", "1e-6", "1e3", "1e6", "1e8"] {
            let source = format!(
                "scalar u /{unit}/; positive variables x,y,a,b,l,k,p,w,r; variables slack,z;
                 equations fx,fy,sa,sl,wx,wy,rx,ry,mix,wal,ob;
                 x.l=100*u; y.l=100*u; a.l=50*u; b.l=50*u; l.l=50*u; k.l=50*u; p.l=1; w.l=1; r.l=1;
                 x.lo=1e-3*u; y.lo=1e-3*u; a.lo=1e-3*u; b.lo=1e-3*u; l.lo=1e-3*u; k.lo=1e-3*u;
                 p.lo=1e-3; w.lo=1e-3; r.lo=1e-3;
                 fx.. x =e= 2*(0.5*a**(-0.5)+0.5*l**(-0.5))**(-2);
                 fy.. y =e= 2*(0.4*b**(-0.5)+0.6*k**(-0.5))**(-2);
                 sa.. a+b =e= 100*u; sl.. l+k =e= 130*u;
                 wx.. w =e= a**(-1.5)*(0.5*a**(-0.5)+0.5*l**(-0.5))**(-3);
                 wy.. w =e= p*0.8*b**(-1.5)*(0.4*b**(-0.5)+0.6*k**(-0.5))**(-3);
                 rx.. r =e= l**(-1.5)*(0.5*a**(-0.5)+0.5*l**(-0.5))**(-3);
                 ry.. r =e= p*1.2*k**(-1.5)*(0.4*b**(-0.5)+0.6*k**(-0.5))**(-3);
                 mix.. x =e= 1.1*y; wal.. x+p*y =e= w*(a+b)+r*(l+k)+slack;
                 ob.. z =e= (x/(100*u))**0.4*(y/(100*u))**0.6;
                 model e/all/; option nlp=ipopt; solve e using nlp max z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit}: {s}");
            let z = s["objective"].as_f64().unwrap();
            let same = *first.get_or_insert(z);
            assert!((z / same - 1.).abs() < 1e-7, "{unit}: {z} {same}");
        }
    }

    /// Two flows end a little below 0. That is the noise of the solver and
    /// no equation that asks for a tiny amount.
    #[test]
    fn flows_a_little_below_zero_keep_the_verdict_of_a_blend() {
        let source = "Set i/s1*s6/, j/d1*d6/;
             Parameter q(i)/s1 1.6,s2 0.7,s3 3.1,s4 2.8,s5 2.1,s6 2.0/, c(i)/s1 13,s2 10,s3 16,s4 12,s5 16,s6 13/,
             p(j)/d1 9,d2 10,d3 19,d4 20,d5 11,d6 20/, qm(j)/d1 1.8,d2 2.1,d3 2.7,d4 2.0,d5 1.9,d6 2.0/,
             d(j)/d1 125,d2 158,d3 134,d4 129,d5 72,d6 51/;
             Positive Variables x(i),y(j),w(j); Variables ql,z; Equations b,m,h(j),de(j),o;
             ql.lo=0.7; ql.up=3.1; ql.l=2; x.up(i)=300; y.l(j)=10; x.l(i)=10;
             b.. sum(i,x(i)) =e= sum(j,y(j)); m.. sum(i,q(i)*x(i)) =e= ql*sum(j,y(j));
             h(j).. (ql-qm(j))*y(j)+(1-qm(j))*w(j) =l= 0; de(j).. y(j)+w(j) =l= d(j);
             o.. z =e= sum(j,p(j)*(y(j)+w(j))-13*w(j))-sum(i,c(i)*x(i));
             Model m1/all/; option nlp=ipopt; Solve m1 using nlp maximizing z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert!(
            (s["objective"].as_f64().unwrap() - 2978.).abs() < 1e-5,
            "{s}"
        );
    }

    /// Costs that end at 0, and with them all slopes of their rows.
    #[test]
    fn costs_that_vanish_at_the_optimum_do_not_stop_the_search() {
        for unit in ["1", "1e-3", "1e-6", "1e-9"] {
            let source = format!(
                "Variables x,y,c1,c2,z; Equations o,a,b; x.l=5; y.l=5;
                 a.. c1 =e= {unit}*sqr(sqr(x/6-2.5)-1); b.. c2 =e= {unit}*sqr(y/3-0.7);
                 o.. z =e= c1+c2; Model m/all/; option nlp=ipopt; Solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit}: {s}");
            let x = levels(&s);
            // The columns are z, c1, c2, x, y. Two optima: x = 9 and x = 21.
            assert!(((x[3] - 15.).abs() - 6.).abs() < 1e-5, "{unit}: {x:?}");
            assert!((x[4] - 2.1).abs() < 1e-6, "{unit}: {x:?}");
        }
    }

    /// Every step along a curved valley is short beside what rounding could
    /// do, and yet there is a long way to go.
    #[test]
    fn a_long_curved_valley_is_not_taken_for_its_end() {
        for unit in ["4e-5", "1e-3"] {
            let source = format!(
                "Variables x,y,z; Equation o; x.l = 7; y.l = 9.5*{unit};
                 o.. z =e= 670*(8000*sqr(y/{unit}-sqr(x)) + 8.3e-9*sqr(x-1.4)) + 28000;
                 Model m/all/; option nlp=ipopt; Solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            // The columns are z, y, x.
            let left = 670. * 8.3e-9 * (levels(&s)[2] - 1.4).powi(2);
            let right = s["model_status"] != 2 || left < 1e-6;
            assert!(right, "{unit}: {left:e} {s}");
        }
    }
    /// IPOPT fails on two equations that say the same. A search from the
    /// start ends at a loss of 1.85 and is right only as a last resort. The
    /// other solvers find 0.0078. With IPOPT by name there are none.
    #[test]
    fn a_worse_fit_waits_for_the_other_searches() {
        // From the first start IPOPT fails so with every processor, from the
        // second one only with some.
        let starts = [
            (
                "a.l=0.13; w.l=6.42; v.l=-4.68; c.l=1.4;",
                "power(v,3)=e=power(w,3)",
            ),
            (
                "a.l=0.1054449723847426; w.l=0.8197151430106591; v.l=0.47862941006975435;
                 c.l=0.48456828140036534; w.lo=0; w.up=20; a.lo=-10; a.up=10;",
                "v=e=w",
            ),
        ];
        for (case, (start, f)) in starts.into_iter().enumerate() {
            for solver in ["", "option nlp=ipopt;"] {
                let source = format!(
                    "set t/1*12/; parameter q(t),d(t)/1 0.275144, 2 0.741459, 3 1.436993,
                     4 1.56676, 5 1.247543, 6 0.656497, 7 0.22651, 8 0.052886, 9 0.008236,
                     10 0.000855, 11 4.8e-5, 12 3e-6/; q(t)=0.3+0.45*(ord(t)-1);
                     variables z,a,w,v,c,y(t); equations o,e,f,g(t); y.l(t)=d(t); {start}
                     o.. z=e=sum(t,sqr(y(t)-d(t))); e.. w=e=v; f.. {f};
                     g(t).. y(t)=e=a*exp(-sqr(q(t)-v))+c; model m/all/; {solver}
                     solve m using nlp min z;"
                );
                let Some(out) = solve(&source) else {
                    return;
                };
                let loss = out["objective"].as_f64().unwrap();
                let fit = [0.0077815, 1.8546378]
                    .iter()
                    .any(|z| (loss - z).abs() < 1e-6);
                if case == 0 {
                    assert!(out["model_status"] == 2 && fit, "{out}");
                    assert!(!solver.is_empty() || loss < 0.01, "{out}");
                } else {
                    assert!(out["model_status"] != 2 || fit, "{out}");
                }
            }
        }
    }

    /// The first quantities should be 3.6e-10 and 2.7e-9 beside a budget of
    /// 520. The constant hides from the solver that 1e-13 is too little.
    #[test]
    fn a_tiny_quantity_under_a_root_is_no_rounded_zero() {
        let source = "variables x0,x1,x2,x3,z; equations o,c; x0.lo=3.6e-14; x1.lo=2.7e-13;
             x2.lo=0.052; x3.lo=1.3e-15; x0.l=130; x1.l=130; x2.l=130; x3.l=130;
             o.. z =e= -1.3682424582443534e-10*(3.7271e-7*x0**0.5+1.02354e-6*x1**0.5
                 +0.4474*x2**0.5+7.1167e-8*x3**0.5)/0.5+13129259.463800041;
             c.. x0+x1+x2+x3 =l= 519.7823599449758; model m/all/; solve m using nlp min z;";
        let Some(out) = solve(source) else {
            return;
        };
        let x = levels(&out);
        let first = 519.78 * (3.7271e-7f64 / 0.4474).powi(2);
        let right = (x[1] / first - 1.).abs() < 1e-3;
        assert!(right || out["model_status"] != 2, "{out}");
    }

    #[test]
    fn a_ratio_of_prices_is_no_constant_slope() {
        if !opengams_native::precise::available() {
            return;
        }
        // q is defined by a relative price, r by a number.
        let (p, s) = crate::nonlinear::newton::tests::with_objective(
            "variables z,a,b,q,r; equations o,e,f; a.l=2; b.l=3; q.l=1; r.l=1; a.lo=1; b.lo=1;
             o.. z =e= sqr(a-2)+sqr(b-3); e.. q*a/b =e= a; f.. 3*r =e= a*b; model test/all/;",
            "nlp",
            "z",
        );
        let x: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
        let mut system = super::System::new(&p, &s).unwrap();
        let report = super::Report::new(&mut system, &x).unwrap();
        let names: Vec<_> = report.each().map(|(_, j, _)| &*p.cols[j].name).collect();
        assert_eq!(names, ["r"]);
    }

    /// Stocks above what is needed cost nothing, so the start may stay.
    #[test]
    fn every_column_moves_by_its_own_factor() {
        let any = |j| super::nudged(j, 1., 0., f64::INFINITY);
        for near in 1..2000 {
            assert!(
                (0..2000).all(|j| (any(j) - any(j + near)).abs() > 1e-9),
                "{near}"
            );
        }
        assert!(super::nudged(3, 0., -1., 0.) < 0.);
        assert!(super::nudged(3, 0., 0., 1.) > 0.);
        assert_eq!(super::nudged(3, 2., 2., 2.), 2.);
    }

    #[test]
    fn of_equally_good_solutions_the_first_one_stays() {
        let source = "Set i/1*2/; Parameter a(i)/1 3e6,2 9e6/;
             Positive Variables q(i), s(i); Variable z; Equations o,c,h(i);
             o.. z =e= sum(i, q(i)*log(q(i)/a(i))); c.. sum(i, q(i)) =e= 1.8e7;
             h(i).. s(i) =g= 0.1*q(i); q.lo(i) = 1; q.l(i) = a(i); s.l(i) = a(i);
             s.up(i) = 1e3*a(i); Model m/all/; option nlp=ipopt;";
        let once = format!("{source} Solve m using nlp minimizing z;");
        // Without a search IPOPT's own levels are not known here, but no
        // level may end on the row without a price.
        let Some(s) = solve(&once) else { return };
        let x = levels(&s);
        assert_eq!(s["model_status"], 2, "{s}");
        assert!((x[1] / 4.5e6 - 1.).abs() < 1e-6, "{x:?}");
        assert!((x[2] / 13.5e6 - 1.).abs() < 1e-6, "{x:?}");
        assert!(x[3] > 1.001 * 0.45e6 && x[4] > 1.001 * 1.35e6, "{x:?}");
    }

    /// The objective is right far earlier than the quantities.
    #[test]
    fn a_choice_of_inputs_does_not_depend_on_the_unit() {
        for unit in [1e-8, 1e-4, 1., 1e4, 1e8] {
            for solver in ["ipopt", "auglag"] {
                let source = format!(
                    "Set i/1*3/; Parameters a(i)/1 0.2,2 0.3,3 0.5/, p(i)/1 1,2 2,3 4/;
                     Positive Variable x(i); Variable z; Equations o,b;
                     o.. z =e= sum(i, p(i)*x(i));
                     b.. prod(i, x(i)**a(i)) =e= {unit:e};
                     x.lo(i) = {unit:e}*1e-3; x.l(i) = {unit:e};
                     Model m/all/; option nlp={solver}; Solve m using nlp minimizing z;"
                );
                let Some(s) = solve(&source) else { return };
                assert_eq!(s["model_status"], 2, "{unit:e} {solver}: {s}");
                // Every input costs its share a(i) of the total.
                let x = levels(&s);
                for (j, (a, p)) in [(0.2, 1.), (0.3, 2.), (0.5, 4.)].into_iter().enumerate() {
                    let share = p * x[j + 1] / x[0];
                    assert!((share / a - 1.).abs() < 1e-6, "{unit:e} {solver}: {x:?}");
                }
            }
        }
    }

    /// The last periods weigh 1e-4 of the first and less, but a chart
    /// shows them all.
    #[test]
    fn late_periods_of_a_consumption_plan_are_as_right_as_early_ones() {
        for (wealth, scale) in [(100., 1.), (1e6, 1.), (1e-3, 1.), (100., 1e-8), (100., 1e8)] {
            let source = format!(
                "Set t/1*80/; Positive Variable c(t); Variable w; Equations o,b;
                 o.. w =e= {scale:e}*sum(t, 0.9**(ord(t)-1)*c(t)**(-1))/(-1);
                 b.. sum(t, c(t)*1.02**(1-ord(t))) =e= {wealth:e};
                 c.lo(t) = {wealth:e}*1e-9; c.l(t) = {wealth:e}/80;
                 Model m/all/; Solve m using nlp maximizing w;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{wealth:e} {scale:e}: {s}");
            // c(t+1)/c(t) = sqrt(0.9*1.02) everywhere.
            let c = levels(&s);
            let growth = (0.9f64 * 1.02).sqrt();
            for pair in c[1..].windows(2) {
                let error = pair[1] / pair[0] / growth - 1.;
                assert!(error.abs() < 1e-7, "{wealth:e} {scale:e}: {pair:?}");
            }
        }
    }

    #[test]
    fn least_squares_with_incomes_in_single_units_has_a_verdict() {
        let source = "Set i/1*6/; Parameter y(i)/1 112,2 118,3 131,4 139,5 152,6 158/;
            Variables a,b,s; Equation o;
            o.. s =e= sum(i, sqr(y(i)*1e6 - a - b*ord(i)*10));
            Model m/all/; Solve m using nlp minimizing s;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let x = levels(&s);
        let slope = 34e6 / 35.;
        assert!((x[2] / slope - 1.).abs() < 1e-9, "{x:?}");
        assert!((x[1] / 1.01e8 - 1.).abs() < 1e-9, "{x:?}");
    }

    /// A row other than that of the objective keeps its tolerance.
    #[test]
    fn a_large_constraint_may_not_miss_by_its_last_digits() {
        let source = "Variables x,y,z; Equations o,c;
            o.. z =e= sqr(x-1) + sqr(y-1);
            c.. 1e13*sqr(x) + y =e= 1e13*sqr(x) + 2 + 1e-5;
            Model m/all/; option reslim=2; Solve m using nlp minimizing z;";
        let Some(s) = solve(source) else { return };
        if s["model_status"] == 2 {
            assert!((levels(&s)[2] - 2.00001).abs() < 1e-6, "{s}");
        }
    }

    #[test]
    fn a_log_likelihood_is_solved_from_an_ordinary_start() {
        // The four groups are fitted exactly by the two parameters.
        let source = "Set i/1*60/; Parameters x(i),y(i);
            x(i) = 1$(ord(i) > 30); y(i) = 1$(mod(ord(i),10) < 3 + 4*x(i));
            Variables a,b,q(i),z; Equations e(i),o;
            e(i).. q(i) =e= a + b*x(i);
            o.. z =e= sum(i, y(i)*q(i) - log(1 + exp(q(i))));
            Model m/all/; Solve m using nlp maximizing z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let columns = s["columns"].as_array().unwrap();
        let at = |name: &str| columns.iter().position(|c| c[0] == name).unwrap();
        let x = levels(&s);
        let odds = (3f64 / 7.).ln();
        assert!((x[at("a")] - odds).abs() < 1e-8, "{s}");
        assert!((x[at("b")] + 2. * odds).abs() < 1e-8, "{s}");
    }

    /// At x = -1e-9 the objective is -0.15. That is no neighbour of 0.
    #[test]
    fn a_better_point_in_tiny_units_is_another_point() {
        let source = "Variables z,a,b,x,y; Equations o,e;
            o.. z =e= 0.5*sqr(a/1e-9) + sqr(b/1e-9) - 0.04*(a/1e-9)*(b/1e-9) + 3*(y/1e-9);
            e.. y =e= 1e-9*(0.05*power(x/1e-9,3) - 0.09*sqr(b/1e-9));
            a.lo=-1e-9; a.up=2e-9; x.lo=-1e-9; y.up=2e-9; a.l=0; b.l=0; x.l=0;
            Model m/all/; Solve m using nlp minimizing z;";
        let Some(s) = solve(source) else { return };
        if s["model_status"] == 2 {
            assert!((levels(&s)[0] + 0.15).abs() < 1e-6, "{s}");
        }
    }

    /// From these saddles a way leads down. A search that counts rounding as
    /// such ends on them, so the usual one has to come first.
    #[test]
    fn a_search_that_counts_rounding_does_not_replace_the_usual_one() {
        let models = [
            (
                "variables z,x0,x1,y0,y1,y2; equations o,ey0,ey1,ey2; o..z=e=0+
                 1.0*((9.0)*power(y2/1000000000.0,2)+(4.0)*(y1/1000000000.0)*(x1/1000000000.0)+
                 (2.6666666666666665)*(y0/1000000000.0)*(x1/1000000000.0));
                 ey0..y0=e=1000000000.0*((-0.08)*power(x0/1000000000.0,2)+
                 (7.0)*(x0/1000000000.0)*(x1/1000000000.0)+
                 (-0.06)*(x1/1000000000.0)*(x0/1000000000.0));
                 ey1..y1=e=1000000000.0*((0.3333333333333333)*(x1/1000000000.0)*(y0/1000000000.0)+
                 (-0.3333333333333333)*power(y0/1000000000.0,3)+
                 (0.9)*(x0/1000000000.0)*(y0/1000000000.0));
                 ey2..y2=e=1000000000.0*((-0.2)*power(y0/1000000000.0,2)); x0.lo=-1000000000.0;
                 x0.up=1000000000.0; x1.lo=-1000000000.0; y0.up=500000000.0; y1.lo=-1000000000000.0;
                 y1.up=1000000000000.0; y2.lo=-1000000000000.0; y2.up=1000000000000.0; x0.l=0.0;
                 x1.l=0.0; option reslim=20; model m/all/; solve m using nlp min z;",
                -0.364753306,
            ),
            (
                "variables z,x0,x1,x2,y0,y1,y2; equations o,ey0,ey1,ey2; o..z=e=1000.0+
                 0.001*((-0.2)*power(y2/1000000.0,2)+(2.0)*power(y0/1e-06,2)+
                 (0.8)*power(y2/1000000.0,3)+(0.9)*power(x2/1.0,3)+(1.6666666666666667)*(x0/1.0));
                 ey0..1000.0*(y0/1e-06-((9.0)*power(x0/1.0,2)+
                 (2.3333333333333335)*(x1/1.0)*(x2/1.0)))=e=0;
                 ey1..1000.0*(y1/1.0-((0.5)*(x2/1.0)*(x0/1.0)))=e=0;
                 ey2..1000.0*(y2/1000000.0-((-0.07)*(x1/1.0)*(y1/1.0)+(-0.9)*(x2/1.0)*(y1/1.0)+
                 (8.0)*(x1/1.0)*(y0/1e-06)))=e=0; x0.lo=-1000.0; x0.up=1000.0; x1.lo=-1.0; x1.up=2.0;
                 x2.lo=-1.0; x2.up=2.0; y0.lo=-0.001; y0.up=0.001; y2.up=2000000.0; x0.l=1.0;
                 x1.l=0.5; x2.l=0.0; option reslim=20; model m/all/; solve m using nlp min z;",
                999.997899,
            ),
        ];
        for (k, (source, right)) in models.iter().enumerate() {
            let Some(s) = solve(source) else { return };
            // Where IPOPT ends on the first one depends on the processor, and
            // not from every such end a way down is found.
            if s["model_status"] == 2 {
                assert!((levels(&s)[0] - right).abs() < 1e-5, "{s}");
            } else {
                assert_eq!(k, 0, "{s}");
            }
        }
        // From the start of the second one the usual search finds the way.
        // The one that counts rounding does not.
        let (source, right) = models[1];
        let source = source.replace("m/all/; solve m using nlp min z;", "test/all/;");
        let (p, s) = crate::nonlinear::newton::tests::with_objective(&source, "nlp", "z");
        let start = crate::results::Solution {
            primal: p.cols.iter().map(|v| v.initial).collect(),
            ..Default::default()
        };
        let found = super::search(&p, &s, &start, 30.).unwrap();
        assert!((found.candidate.primal[0] - right).abs() < 1e-5);
    }

    #[test]
    fn a_saddle_in_large_units_is_no_optimum() {
        let source = "Variables x,y,z; Equation o;
            o.. z =e= 1e6*sqr(x/1e6) - 1e6*sqr(y/1e6) + 1e9;
            x.lo=-1e9; x.up=1e9; y.lo=-1e9; y.up=1e9; x.l=5e5; y.l=0;
            Model m/all/; option nlp=ipopt; Solve m using nlp minimizing z;";
        let Some(s) = solve(source) else { return };
        if s["model_status"] == 2 {
            assert!(levels(&s)[2].abs() > 9e8, "{s}");
        }
    }

    #[test]
    fn a_constant_objective_does_not_excuse_a_rough_point() {
        for solver in ["ipopt", "auglag"] {
            let source = format!(
                "Variables v,y,o,z; Equations a,b,c,d;
                 v.lo=1e-12; v.l=5e-9; y.lo=1e-9; y.l=1.2; o.l=3;
                 a.. v =e= 4e-9*y**0.6; b.. v*y =e= 4e-9;
                 c.. sqr(o-2)*sqr(o-2) =e= 0; d.. z =e= 1;
                 Model m/all/; option nlp={solver}; Solve m using nlp minimizing z;"
            );
            let Some(s) = solve(&source) else { return };
            // The other solver ends at o = 2.004, which is no answer.
            if s["model_status"] != 2 {
                assert_eq!((solver, &s["model_status"]), ("ipopt", &7.into()), "{s}");
                continue;
            }
            let columns = s["columns"].as_array().unwrap();
            let at = |name: &str| columns.iter().position(|c| c[0] == name).unwrap();
            let x = levels(&s);
            assert!((x[at("v")] / 4e-9 - 1.).abs() < 1e-7, "{solver}: {s}");
            assert!((x[at("y")] - 1.).abs() < 1e-7, "{solver}: {s}");
            assert!((x[at("o")] - 2.).abs() < 1e-3, "{solver}: {s}");
        }
    }

    #[test]
    fn a_refined_tiny_quantity_does_not_hide_a_contradiction_in_large_units() {
        // The search in own units corrects v, which starts a fifth off. Twice
        // the equation of x misses the last one by 10 of 1e15.
        for solver in ["ipopt", "auglag"] {
            for (right, fits) in [("1220148669186048", true), ("1220148669186058", false)] {
                let source = format!(
                    "Variables z,v,y,x,p,g; Equations o,a,b,c,d;
                     v.lo=1e-12; v.l=5e-9; y.lo=1e-9; y.l=1.2; p.fx=1;
                     g.fx=29686813949952; x.l=32109175504896; o.. z =e= 1;
                     a.. v =e= 4e-9*y**0.6; b.. v*y =e= 4e-9;
                     c.. 19*x+g =e= 639761148542976; d.. -38*x*p =e= -{right};
                     Model m/all/; m.holdfixed=1; option nlp={solver};
                     Solve m using nlp minimizing z;"
                );
                let Some(s) = solve(&source) else { return };
                assert_eq!(s["model_status"] == 2, fits, "{solver} {right}: {s}");
                if fits {
                    let columns = s["columns"].as_array().unwrap();
                    let v = columns.iter().position(|c| c[0] == "v").unwrap();
                    assert!((levels(&s)[v] / 4e-9 - 1.).abs() < 1e-7, "{solver}: {s}");
                }
            }
        }
    }

    #[test]
    fn the_limit_on_iterations_counts_every_search() {
        let source = "Positive Variables c1,c2; Variable u; Equations o,b;
            o.. u =e= c1**(-2)/(-2) + c2**(-2)/(-2); b.. c1 + c2 =e= 1e5;
            c1.lo=10; c2.lo=10; c1.l=20; c2.l=99980; option iterlim=5;
            Model m/all/; Solve m using nlp maximizing u;";
        let Some(s) = solve(source) else { return };
        assert_ne!(s["model_status"], 2, "{s}");
        assert_eq!(s["solve_status"], 2, "{s}");
    }

    /// An asset that is not held has no size of its own, and its price is
    /// tiny beside a variance of 1e10.
    #[test]
    fn a_portfolio_with_empty_positions_does_not_depend_on_the_unit() {
        for unit in [1e-3, 1., 1e3, 1e6, 1e9] {
            let source = format!(
                "Set i/1*4/; Alias(i,j); Parameters r(i)/1 0.02,2 0.05,3 0.09,4 0.12/, v(i)/1 0.1,2 0.2,3 0.3,4 0.5/;
                 Positive Variable x(i); Variable z; Equations o,b,m;
                 o.. z =e= sum((i,j), v(i)*v(j)*(0.3 + 0.7$sameas(i,j))*x(i)*x(j));
                 b.. sum(i, x(i)) =e= {unit:e}; m.. sum(i, r(i)*x(i)) =g= 0.105*{unit:e};
                 x.l(i) = {unit:e}/4; Model q/all/; Solve q using nlp minimizing z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            // Two assets have to reach the return: x3 + x4 = 1 and
            // 0.09*x3 + 0.12*x4 = 0.105.
            let x = levels(&s);
            for (x, right) in x[1..].iter().zip([0., 0., 0.5, 0.5]) {
                assert!((x / unit - right).abs() < 1e-6, "{unit:e}: {s}");
            }
        }
    }

    /// Consumption in thousands makes the utility c**(-3) as small as 1e-9,
    /// and the constant beside it is all that is left of the objective.
    #[test]
    fn utility_with_a_constant_does_not_depend_on_the_unit() {
        for unit in [1., 1e3, 1e6] {
            let source = format!(
                "Set t/1*30/; Positive Variable c(t); Variable w; Equations o,b;
                 o.. w =e= sum(t, 0.95**(ord(t)-1)*(c(t)**(-3) - 1)/(-3));
                 b.. sum(t, c(t)*1.03**(1-ord(t))) =e= 40*{unit:e};
                 c.lo(t) = 1e-3*{unit:e}; c.l(t) = {unit:e};
                 Model m/all/; Solve m using nlp maximizing w;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            let growth = (0.95f64 * 1.03).powf(0.25);
            for pair in levels(&s)[1..].windows(2) {
                let error = pair[1] / pair[0] / growth - 1.;
                assert!(error.abs() < 1e-7, "{unit:e}: {pair:?}");
            }
        }
    }

    /// Deviations of a few basis points make a loss near 1e-9, which is
    /// below every tolerance of a solver.
    #[test]
    fn a_tiny_quadratic_loss_is_minimized() {
        let source = "Set t/1*12/; Variables x(t),i(t),loss; Equations o,e(t);
            o.. loss =e= sum(t, 0.99**ord(t)*(sqr(x(t)) + 0.5*sqr(i(t))));
            e(t).. x(t) =e= 0.8*x(t-1) - 0.5*i(t) + 1e-4$(ord(t)=1);
            i.lo(t) = -1; i.up(t) = 3e-5; Model m/all/; Solve m using nlp minimizing loss;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let columns = s["columns"].as_array().unwrap();
        let x = levels(&s);
        let at = |name: &str, t: &str| {
            let place = |c: &Value| c[0] == name && c[1][0] == t;
            x[columns.iter().position(place).unwrap()]
        };
        // The rate is at its limit first. In the last period its slope is
        // 0.5*i = 0.5*x.
        assert_eq!(at("i", "1"), 3e-5, "{s}");
        assert!((at("x", "1") - 8.5e-5).abs() < 1e-14, "{s}");
        assert!(at("x", "12") > 0., "{s}");
        assert!((at("i", "12") / at("x", "12") - 1.).abs() < 1e-6, "{s}");
    }

    /// Here IPOPT alone uses all of its time. The proof for a plan this
    /// long must not need the dense search either.
    #[test]
    fn a_long_plan_in_a_tiny_unit_is_solved_within_the_limits() {
        for unit in [1., 1e-8] {
            let source = format!(
                "Set t/1*300/; Positive Variable c(t); Variables k(t),w; Equations o,b(t),e;
                 o.. w =e= {unit:e}*sum(t, 0.95**(ord(t)-1)*c(t)**(-1))/(-1);
                 b(t)$(ord(t)<card(t)).. k(t+1) =e= 1.03*k(t) + 3*{unit:e} - c(t);
                 e.. sum(t$(ord(t)=card(t)), 1.03*k(t) + 3*{unit:e} - c(t)) =g= 0;
                 k.fx('1') = 24*{unit:e}; c.lo(t) = 1e-4*{unit:e}; c.l(t) = 3*{unit:e}; k.l(t) = 24*{unit:e};
                 Model m/all/; Solve m using nlp maximizing w;"
            );
            let started = crate::clock::Instant::now();
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {}", s["message"]);
            assert!(started.elapsed().as_secs() < 50, "{unit:e}");
            let growth = (0.95f64 * 1.03).sqrt();
            let columns = s["columns"].as_array().unwrap();
            let c = columns.iter().zip(levels(&s));
            let c: Vec<_> = c.filter(|(c, _)| c[0] == "c").map(|(_, x)| x).collect();
            for pair in c.windows(2) {
                let error = pair[1] / pair[0] / growth - 1.;
                assert!(error.abs() < 1e-6, "{unit:e}: {pair:?}");
            }
        }
    }

    /// A balanced table in single units: one of its totals follows from the
    /// others, and no level of 1e11 has a digit at 1e-6.
    #[test]
    fn a_table_with_a_dependent_total_is_balanced_in_every_unit() {
        for unit in [1., 1e6, 1e11] {
            let source = format!(
                "Set i/1*3/; Alias(i,j); Table a(i,j)
                       1   2   3
                   1   4   1   3
                   2   2   5   1
                   3   1   2   6;
                 Parameters r(i)/1 9,2 8,3 10/, k(j)/1 8,2 9,3 10/;
                 Positive Variable x(i,j); Variable z; Equations o,row(i),col(j);
                 o.. z =e= sum((i,j), x(i,j)*log(x(i,j)/({unit:e}*a(i,j))) - x(i,j));
                 row(i).. sum(j, x(i,j)) =e= {unit:e}*r(i); col(j).. sum(i, x(i,j)) =e= {unit:e}*k(j);
                 x.lo(i,j) = 1e-6*{unit:e}; x.l(i,j) = {unit:e}*a(i,j);
                 Model m/all/; Solve m using nlp minimizing z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            // x(i,j) = a(i,j)*u(i)*v(j)
            let x = levels(&s);
            let a = [4., 1., 3., 2., 5., 1., 1., 2., 6.];
            let share: Vec<_> = x[1..].iter().zip(a).map(|(x, a)| x / a / unit).collect();
            for (i, j) in [(1, 1), (1, 2), (2, 1), (2, 2)] {
                let ratio = share[0] * share[3 * i + j] / (share[3 * i] * share[j]);
                assert!((ratio - 1.).abs() < 1e-6, "{unit:e}: {share:?}");
            }
        }
    }

    fn compare(models: &[(&str, &[f64])]) {
        for solver in ["", "option nlp=ipopt;", "option nlp=auglag;"] {
            for (source, right) in models {
                let source = source.replace("solve", &format!("{solver} solve"));
                let Some(s) = solve(&source) else { return };
                // A named solver may leave them open.
                if s["model_status"] != 2 && !solver.is_empty() {
                    continue;
                }
                let x = levels(&s);
                let each = x.iter().zip(*right);
                let near = each.into_iter().all(|(x, r)| super::near(x / r, 1.));
                assert!(near, "{source}: {right:?} {s}");
            }
        }
    }

    /// In a tiny unit every difference of the objective is below the
    /// absolute tolerance, and beside a constant of 1e10 below any relative
    /// one. A better optimum stays all the same.
    #[test]
    fn a_worse_optimum_does_not_replace_a_better_one_in_any_unit() {
        for unit in ["1", "1e-6", "1e-9", "1e10+1e3"] {
            for solver in ["auglag", "ipopt"] {
                let source = format!(
                    "variables z,q,x; equations o,h; h.. q=e=sqr(sqr(x)-1)+0.25*x; o.. z=e={unit}*q;
                     x.l=-0.75; q.l=0.0039; x.lo=-20; x.up=20; model m/all/; option nlp={solver};
                     solve m using nlp min z;"
                );
                let Some(s) = solve(&source) else { return };
                assert_eq!(s["model_status"], 2, "{unit}: {s}");
                let x = levels(&s);
                assert!((x[1] + 0.253791).abs() < 1e-5, "{unit} {solver}: {s}");
            }
        }
    }

    /// These levels follow from the equations alone. The usual check forgives
    /// more than all of them, and with a large price another level seems
    /// better: a neighbour, a bound, or the other root of a square.
    #[test]
    fn tiny_levels_that_equations_determine_are_right_or_open() {
        compare(&[
            (
                "variables z,x,y; equations o,a,b; x.lo=6e-8; x.l=2e-7; y.lo=2.5e4; y.l=7.5e4;
                 o.. z=e=7e10*x-1e4*y; a.. sqr(x)=e=1.69e-14; b.. sqr(y)=e=2.5e9; model m/all/;
                 solve m using nlp max z;",
                &[-499990900., 1.3e-7, 5e4],
            ),
            (
                "variables z,x,y; equations o,a,b; x.lo=2e-16; x.l=2e-7; y.lo=1e-10; y.l=2e-7;
                 o.. z=e=5e9*x+y; a.. sqr(x)=e=4e-20; b.. power(y,3)+y*4e-20=e=1.6e-29;
                 model m/all/; solve m using nlp min z;",
                &[1.0000000002, 2e-10, 2e-10],
            ),
            (
                "variables z,x,y; equations o,a,b; x.lo=7e-10; x.l=7e-5; y.lo=1.5e-11; y.l=3e-11;
                 o.. z=e=-1e6*x-2e13*y; a.. 1e7*x=e=1; b.. sqr(y)=e=9e-22; model m/all/;
                 solve m using nlp max z;",
                &[-600.1, 1e-7, 3e-11],
            ),
        ]);
    }

    /// The end of a search can owe its better objective to a budget that it
    /// exceeds in the last digits. The exact plan counts, also where the
    /// objective is near 0 and shows no size of its own.
    #[test]
    fn a_budget_that_is_exceeded_does_not_defend_a_rough_plan() {
        for solver in ["ipopt", "auglag"] {
            let source = format!(
                "variables z,x,y; equations o,c; x.lo=4e-11; x.l=0.08; y.lo=8e-9; y.l=16;
                 o.. z=e=1000*(log(x/0.04)+1e-4*log(y/8)); c.. 100*x+5e-5*y=l=4.0004;
                 model m/all/; option nlp={solver}; solve m using nlp max z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{s}");
            let x = levels(&s);
            assert!(super::near(x[1], 0.04) && super::near(x[2], 8.), "{s}");
        }
    }

    /// The start is a plan that spends less, and still better than where the
    /// solver stops in this unit. The search from the start counts then.
    #[test]
    fn a_plan_that_is_worse_than_the_start_is_searched_again() {
        for unit in ["1", "1e-9"] {
            let source = format!(
                "variables z,x,y,v; equations o,c; x.lo=3e-16; x.l=3e-7; y.lo=1.7e-17; y.l=8e-9;
                 v.lo=2e-18; v.l=1.2e-9; o.. z=e={unit}*(3e-7/x+9.6e-22/y+3.6e-15/v);
                 c.. 1e5*x+1.25e-7*y+30*v=l=0.030000108; model m/all/; solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit}: {s}");
            let (x, unit) = (levels(&s), unit.parse::<f64>().unwrap());
            assert!((x[0] / unit - 1.).abs() < 1e-6, "{unit}: {s}");
        }
    }

    /// All slopes of a cube vanish beside 1e-10. Its terms still show that
    /// the equation holds to the last digit.
    #[test]
    fn a_row_of_tiny_slopes_is_measured_by_its_terms() {
        let source = "variables z,x,y; equations o,a,b; x.lo=4e-16; x.l=4e-10; y.l=2e-12;
             o.. z=e=1e15*x+1e17*y; a.. power(x,3)+x*1.6e-19=e=1.28e-28;
             b.. power(y,3)+y*4e-24=e=1.6e-35; model m/all/; solve m using nlp min z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let x = levels(&s);
        assert!(super::near(x[1], 4e-10) && super::near(x[2], 2e-12), "{s}");
    }

    /// At x = y = 0 the rows have no slope left, but the objective has one.
    /// Next to that point a unit of 1e-100 would hide it.
    #[test]
    fn a_slope_that_no_price_balances_is_no_optimum() {
        for solver in ["ipopt", "auglag"] {
            let source = format!(
                "variables z,x,y,v,w,p,q; equations o,a,b,c,d,e,f,g; positive variable p;
                 q.lo=-1e-4; x.l=1.5; y.l=7800; v.l=0.016; w.l=-1.3; p.l=8e-7; q.l=1e-6;
                 o.. z=e=0.8*sqr(v/0.01-1.1)+0.9*sqr(w-2)+1.6*sqr(x-0.9)+1.8*y/1e4
                     +1.8*sqr(p/1e-4-1.3)+2.8*sqr(q/1e-4-1.6);
                 a.. sqr(x-y/1e4)=e=0; b.. x*(x-y/1e4)=e=0; c.. sqr(x)-sqr(y/1e4)=e=0;
                 d.. v*w/0.01=e=0; e.. sqr(p/1e-4)*q/1e-4=e=0;
                 f.. p*q/1e-8*(p+q)/1e-4=e=0; g.. p/1e-4*sqr(q/1e-4)=e=0;
                 model m/all/; option nlp={solver}; solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            assert_ne!(s["model_status"], 2, "{s}");
        }
    }

    /// Rates of 1e-5 where the interest rate meets its bound of 0. Without
    /// the rows that define it, every level would seem to go to 0.
    #[test]
    fn a_rate_at_its_lower_bound_decides_a_tiny_policy() {
        let mut least = Vec::new();
        for unit in [1., 1e-5] {
            let source = format!(
                "Set t/1*3/; Parameter rn(t); rn(t)={unit:e}*(1-5*0.75**(ord(t)-1));
                 Variables x(t),p(t),i(t),loss; Equations is(t),pc(t),obj; i.lo(t)=0;
                 i.l(t)={unit:e}; is(t).. x(t)=e=x(t+1)-(i(t)-p(t+1)-rn(t));
                 pc(t).. p(t)=e=0.99*p(t+1)+0.1*x(t);
                 obj.. loss=e=sum(t,0.99**(ord(t)-1)*(sqr(p(t))+0.25*sqr(x(t))));
                 Model m/all/; Solve m using qcp minimizing loss;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            least.push(s["objective"].as_f64().unwrap() / unit / unit);
        }
        assert!((least[1] / least[0] - 1.).abs() < 1e-6, "{least:?}");
    }

    /// The rates of a policy with a lower bound, in units of the unit.
    /// `rn`: the natural rate. `q`: its slope in the demand, the discount and
    /// the slope of the supply. `loss`: the equation of the loss, `with` its own
    /// equations and variables.
    fn rates(unit: f64, terms: [&str; 9]) -> Option<Vec<f64>> {
        let [years, low, rn, s, b, k, names, more, loss] = terms;
        let (declared, rows) = names.split_once('|').unwrap();
        let s = solve(&format!(
            "scalar u/{unit:e}/; set t/1*{years}/; parameter rn(t); rn(t)=u*{rn};
             variables i(t),x(t),p(t),loss{declared}; equations is,pc,obj{rows};
             i.lo(t)={low}*u; is(t).. x(t)=e=x(t+1)-{s}*(i(t)-p(t+1)-rn(t));
             pc(t).. p(t)=e={b}*p(t+1)+{k}*x(t); {more} obj.. loss=e={loss};
             model m/all/; option reslim=30; solve m using nlp min loss;"
        ))?;
        assert_eq!(s["model_status"], 2, "{unit:e} {rn}: {s}");
        let columns = s["columns"].as_array().unwrap().iter();
        let rates = columns.zip(levels(&s)).filter(|(c, _)| c[0] == "i");
        Some(rates.map(|(_, v)| v / unit).collect())
    }

    /// In decimals the whole loss is below the tolerance of a solver, which
    /// can stop far from the optimum. All rates have to be those in percent.
    #[test]
    fn a_policy_with_a_bound_is_the_same_in_decimals() {
        let change = ",d(t)|,dd";
        let policies = [
            // A solver leaves a price at every bound, and with those nearly
            // all rates start at 0.
            [
                "100",
                "0",
                "0.5*(1-1.9415*0.51518**(ord(t)-1))",
                "0.5",
                "0.99",
                "0.05",
                ",lp,lx|,dp,dx",
                "dp.. lp=e=sum(t,0.99**(ord(t)-1)*sqr(p(t)));
              dx.. lx=e=sum(t,0.99**(ord(t)-1)*(0.05*sqr(x(t))));",
                "1/100*(lp+lx)",
            ],
            // The last prices are rounding, and do not run off.
            [
                "25",
                "0",
                "(1-4.27118*0.81829**(ord(t)-1))",
                "1",
                "0.995",
                "0.05",
                "|",
                "",
                "sum(t,0.995**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))))",
            ],
            // One price is small by chance.
            [
                "100",
                "0",
                "0.5*(1-4.71037*0.903**(ord(t)-1))",
                "0.5",
                "0.96",
                "0.3",
                change,
                "dd(t).. d(t)=e=i(t)-i(t-1)-0.5*u$(ord(t)=1);",
                "sum(t,0.96**(ord(t)-1)*(sqr(p(t))+0.25*sqr(x(t))+0.1*sqr(d(t))))",
            ],
            // A rate that stays at 0 changes by 1e-178, whose square is 0.
            [
                "25",
                "0",
                "0.5*(1-1.9573972822312073*0.7017652859136012**(ord(t)-1))",
                "0.5",
                "0.96",
                "0.3",
                change,
                "dd(t).. d(t)=e=i(t)-i(t-1)-0.5*u$(ord(t)=1);",
                "0.5*sum(t,0.96**(ord(t)-1)*(sqr(p(t))+sqr(x(t))+0.1*sqr(d(t))))",
            ],
            // Beside a change of 1e-240 no equation holds in its own units.
            [
                "25",
                "0",
                "0.5*(1-4.007670054173986*0.5996379827257764**(ord(t)-1))",
                "0.5",
                "0.99",
                "0.3",
                change,
                "i.l(t)=max(0,rn(t)); dd(t).. d(t)=e=i(t)-i(t-1)-0.5*u$(ord(t)=1);",
                "0.5*sum(t,0.99**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))+0.1*sqr(d(t))))",
            ],
            // The gaps fade to 1e-40, and the equation between them too.
            [
                "100",
                "-0.5",
                "0.5*(1-4.52912*0.61586**(ord(t)-1))",
                "0.5",
                "0.99",
                "0.3",
                change,
                "i.l(t)=0.5*u; dd(t).. d(t)=e=i(t)-i(t-1)-0.5*u$(ord(t)=1);",
                "0.5*sum(t,0.99**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))))",
            ],
        ];
        for policy in policies {
            let Some(percent) = rates(1., policy) else {
                return;
            };
            for unit in [1e-2, 1e-3, 1e-4] {
                let rates = rates(unit, policy).unwrap();
                for (a, b) in percent.iter().zip(&rates) {
                    assert!((a - b).abs() < 1e-3, "{unit:e} {}: {a} {b}", policy[2]);
                }
            }
        }
    }

    fn policy(years: usize, source: &str, unit: f64) -> String {
        format!(
            "scalar u/{unit:e}/; set t/1*{years}/; parameter rn(t),cp(t); cp(t)=0;
             variables x(t),p(t),i(t),loss; equations is(t),pc(t); i.lo(t)=0;
             {source}
             model test/all/; option reslim=30;"
        )
    }

    /// Rates, output gaps and inflation of a policy that closes all gaps where
    /// the bound allows it, in the given unit.
    fn closed(years: usize, source: &str, unit: f64) -> Option<(f64, Vec<f64>)> {
        let model = policy(years, source, unit);
        let s = solve(&format!("{model} solve test using nlp min loss;"))?;
        assert_eq!(s["model_status"], 2, "{s}");
        let names = s["columns"].as_array().unwrap().iter();
        let rates = names.zip(levels(&s)).filter(|(name, _)| name[0] == "i");
        let loss = levels(&s)[0] / unit / unit;
        Some((loss, rates.map(|(_, x)| x / unit).collect()))
    }

    #[test]
    fn a_policy_that_closes_all_gaps_has_no_loss_in_decimals() {
        // In the first one two sums with prices of 0.5 pass the loss on. All
        // levels vanish, and these prices do not. In the second one the rates
        // weigh nothing, and are still no rounding of 0.
        let sums = "variables lp,lx; equations obj,dp,dx;
            is(t).. x(t)=e=x(t+1)-1*(i(t)-p(t+1)-rn(t));
            pc(t).. p(t)=e=0.96*p(t+1)+0.1*x(t)+cp(t);
            dp.. lp=e=sum(t,0.96**(ord(t)-1)*sqr(p(t)));
            dx.. lx=e=sum(t,0.96**(ord(t)-1)*(0.25*sqr(x(t))));
            obj.. loss=e=0.5*(lp+lx);";
        let mean = "equation obj; i.l(t)=u;
            is(t).. x(t)=e=x(t+1)-2*(i(t)-p(t+1)-rn(t));
            pc(t).. p(t)=e=0.96*p(t+1)+0.1*x(t)+cp(t);
            obj.. loss=e=1/40*sum(t,0.96**(ord(t)-1)*((p(t))**2+0.05*(x(t))**2));";
        for (years, most, gap, less, source) in [
            (10, 2., 0.5853800347140637, 0.6942969192445155, sums),
            (40, 1., 0.3965097968961815, 0.6893317480435455f64, mean),
        ] {
            let source = format!("rn(t)={most}*u*(1-{gap}*{less}**(ord(t)-1)); {source}");
            for unit in [1e-2, 1e-3, 1e-4] {
                let Some((loss, rates)) = closed(years, &source, unit) else {
                    return;
                };
                assert!(loss.abs() < 1e-12, "{unit}: {loss}");
                for (t, rate) in rates.iter().enumerate() {
                    let natural = most * (1. - gap * less.powi(t as i32));
                    assert!((rate - natural).abs() < 1e-5, "{unit}: {rate} {natural}");
                }
            }
        }
    }

    #[test]
    fn late_prices_of_a_long_policy_fade_and_do_not_run_off() {
        // In the second one two rates stay at the bound, and the change
        // between them is a rest of 1e-248.
        // In the third one the gaps fade to 1e-20, and the last step brings no
        // more than the last digits of the equations between them.
        let policies = [
            "rn(t)=2*u*(1-0.15167096941128771*0.7736414218787562**(ord(t)-1));
             i.l(t)=max(0,rn(t)); equation obj;
             is(t).. x(t)=e=x(t+1)-2*(i(t)-p(t+1)-rn(t));
             pc(t).. p(t)=e=0.995*p(t+1)+0.3*x(t)+cp(t);
             obj.. loss=e=1/100*sum(t,1**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))
                 +0.5*sqr(i(t)-i(t-1)-2*u$(ord(t)=1))));",
            "rn(t)=2*u*(1-3.694226847284118*0.5113447127324867**(ord(t)-1));
             cp(t)=-0.3*u*0.431867098282107**(ord(t)-1); i.l(t)=2*u;
             variable di(t); equations obj,dd(t);
             is(t).. x(t)=e=x(t+1)-2*(i(t)-p(t+1)-rn(t));
             pc(t).. p(t)=e=0.96*p(t+1)+0.1*x(t)+cp(t);
             dd(t).. di(t)=e=i(t)-i(t-1)-2*u$(ord(t)=1);
             obj.. loss=e=0.5*sum(t,0.96**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))
                 +0.1*sqr(di(t))));",
            "rn(t)=0.5*u*(1-0.10439627568021531*0.5288094907735592**(ord(t)-1));
             i.l(t)=0.5*u; equation obj;
             is(t).. x(t)=e=x(t+1)-2*(i(t)-p(t+1)-rn(t));
             pc(t).. p(t)=e=0.99*p(t+1)+0.3*x(t)+cp(t);
             obj.. loss=e=1/100*sum(t,0.99**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))
                 +0.5*sqr(i(t)-i(t-1)-0.5*u$(ord(t)=1))));",
        ];
        for source in policies {
            let Some((loss, rates)) = closed(100, source, 1.) else {
                return;
            };
            for unit in [1e-2, 1e-3, 1e-4] {
                let (other, others) = closed(100, source, unit).unwrap();
                assert!((loss - other).abs() < 1e-6 * loss, "{unit}: {other} {loss}");
                for (a, b) in rates.iter().zip(&others) {
                    assert!((a - b).abs() < 1e-5, "{unit}: {b} {a}");
                }
            }
        }
    }

    #[test]
    fn a_known_price_and_a_rest_do_not_hide_that_all_gaps_are_closed() {
        // In the first one two sums pass a price of 1/25 on. Where all levels
        // go to 0 a step could make 1e7 of it. In the second one the gaps are
        // rests of 1e-55, and no equation holds between those.
        let sums = "variables lp,lx; equations obj,dp,dx;
            is(t).. x(t)=e=x(t+1)-1*(i(t)-p(t+1)-rn(t));
            pc(t).. p(t)=e=0.99*p(t+1)+0.02*x(t)+cp(t);
            dp.. lp=e=sum(t,0.99**(ord(t)-1)*sqr(p(t)));
            dx.. lx=e=sum(t,0.99**(ord(t)-1)*(0.25*sqr(x(t))));
            obj.. loss=e=1/25*(lp+lx);";
        let change = "variable di(t); equations obj,dd(t); i.lo(t)=-0.5*u; i.l(t)=2*u;
            is(t).. x(t)=e=x(t+1)-0.5*(i(t)-p(t+1)-rn(t));
            pc(t).. p(t)=e=0.96*p(t+1)+0.1*x(t)+cp(t);
            dd(t).. di(t)=e=i(t)-i(t-1)-2*u$(ord(t)=1);
            obj.. loss=e=1/100*sum(t,0.96**(ord(t)-1)*(sqr(p(t))+0.05*sqr(x(t))));";
        for (years, most, gap, less, source) in [
            (25, 0.5, 0.883067899867643, 0.8238062007300371, sums),
            (100, 2., 0.7205499567340591, 0.6044264058544726f64, change),
        ] {
            let source = format!("rn(t)={most}*u*(1-{gap}*{less}**(ord(t)-1)); {source}");
            for unit in [1e-2, 1e-3, 1e-4] {
                let Some((loss, rates)) = closed(years, &source, unit) else {
                    return;
                };
                assert!(loss.abs() < 1e-12, "{unit}: {loss}");
                for (t, rate) in rates.iter().enumerate() {
                    let natural = most * (1. - gap * less.powi(t as i32));
                    assert!((rate - natural).abs() < 1e-6, "{unit}: {rate} {natural}");
                }
            }
        }
    }

    #[test]
    fn a_rate_that_is_held_again_is_looked_at_once_more() {
        // The bound holds in the first 14 periods, and not in the 15th. One
        // that was let go too early was held again, against its price.
        let source = "rn(t)=2*u*(1-3.376929348277401*0.9146453035307736**(ord(t)-1));
            cp(t)=-0.3*u*0.37646739629255327**(ord(t)-1);
            variable di(t); equations obj,dd(t);
            is(t).. x(t)=e=x(t+1)-2*(i(t)-p(t+1)-rn(t));
            pc(t).. p(t)=e=0.96*p(t+1)+0.3*x(t)+cp(t);
            dd(t).. di(t)=e=i(t)-i(t-1)-2*u$(ord(t)=1);
            obj.. loss=e=1/100*sum(t,0.96**(ord(t)-1)*(sqr(p(t))+0.25*sqr(x(t))
                +0.1*sqr(di(t))));";
        let right = |unit: f64, loss: f64, rates: &[f64]| {
            assert!((loss - 0.6395889889401369).abs() < 1e-7, "{unit}: {loss}");
            assert!(rates[..14].iter().all(|rate| rate.abs() < 1e-6), "{unit}");
            for (rate, right) in rates[14..].iter().zip([0.0007388287, 0.2120591713]) {
                assert!((rate - right).abs() < 1e-6, "{unit}: {rate} {right}");
            }
        };
        for unit in [1., 1e-2, 1e-3] {
            let Some((loss, rates)) = closed(100, source, unit) else {
                return;
            };
            right(unit, loss, &rates);
        }
        // In the smallest unit not every processor gets a verdict.
        let unit = 1e-4;
        let model = policy(100, source, unit);
        let Some(s) = solve(&format!("{model} solve test using nlp min loss;")) else {
            return;
        };
        if s["model_status"] == 2 {
            let names = s["columns"].as_array().unwrap().iter();
            let rates = names.zip(levels(&s)).filter(|(name, _)| name[0] == "i");
            let rates: Vec<_> = rates.map(|(_, x)| x / unit).collect();
            right(unit, levels(&s)[0] / unit / unit, &rates);
        }
        // The point of the built-in solver is the same with every processor,
        // and from there the search has to look twice.
        let (p, s) = crate::nonlinear::newton::tests::with_objective(&model, "nlp", "loss");
        let start = crate::auglag::solve(&p, &s).unwrap();
        let x = super::search(&p, &s, &start, 30.).unwrap().candidate.primal;
        let rates = p.cols.iter().zip(&x).filter(|(col, _)| col.name == "i");
        let rates: Vec<_> = rates.map(|(_, x)| x / unit).collect();
        right(unit, x[0] / unit / unit, &rates);
    }

    #[test]
    fn a_small_price_holds_a_decay_at_its_bound() {
        // Responses of output to an interest rate. In own units the price of
        // the bound of r2 is small, and restarts end a little off it.
        let source = "set h/h0*h14/; parameter irf(h)/h0 0.000346, h1 -0.001908,
            h2 -0.00184, h3 -0.001271, h4 -0.001315, h5 -0.001166, h6 -0.000908,
            h7 -0.001255, h8 -0.000989, h9 -0.000954, h10 -0.000779,
            h11 -0.000503, h12 -0.000404, h13 -0.000302, h14 -0.00028/;
            variables a,r1,r2,m(h),loss; equations em(h),obj;
            em(h).. m(h)=e=a*(r1**(ord(h)-1)-r2**(ord(h)-1));
            obj.. loss=e=sum(h,sqr(m(h)-irf(h)))/card(h);
            r1.lo=0.7; r1.up=0.99; r2.lo=0.01; r2.up=0.7;
            r1.l=0.9; r2.l=0.3; a.l=-0.001;
            m.l(h)=a.l*(r1.l**(ord(h)-1)-r2.l**(ord(h)-1));
            model fit/all/; option reslim=20; solve fit using nlp min loss;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let names = s["columns"].as_array().unwrap().iter();
        let decay = names.zip(levels(&s)).find(|(name, _)| name[0] == "r2");
        assert!((decay.unwrap().1 - 0.01).abs() < 1e-9, "{s}");
    }

    /// Debt touches its ceiling in two years only. A solver holds it there in
    /// fifteen, and prices of 0 come out as rounding.
    #[test]
    fn debt_as_a_share_leaves_its_ceiling_as_in_percent() {
        // The second one goes in circles if everything changes at once, and
        // in the third one the years become free one after the other.
        for (years, growth, debt, weight, room, more, less) in [
            (110, 1.02, 0.6, 0.9709, 0.03, 0.01, 0.75),
            (120, 1.02, 0.6, 0.9709, 0.03, 0.01, 0.75),
            (
                150,
                1.01,
                0.4,
                0.99,
                0.1,
                0.024365869081691048,
                0.6468037862873939,
            ),
        ] {
            let mut ends: Vec<Vec<f64>> = Vec::new();
            for times in [1, 10_000] {
                let source = format!(
                    "set t/1*{years}/; parameter g(t); g(t)=0.2+{more}*{less}**(ord(t)-1);
                     variables tau(t),b(t),loss; equations bud(t),obj,fin;
                     bud(t).. b(t)=e=1.03/{growth}*(b(t-1)+{debt}$(ord(t)=1))+g(t)-tau(t);
                     fin.. b('{years}')=l={debt}; b.up(t)={debt}+{room}; tau.l(t)=0.2; b.l(t)={debt};
                     obj.. loss=e={times}*sum(t,{weight}**(ord(t)-1)
                         *sqr(tau(t)-tau(t-1)-0.2$(ord(t)=1)));
                     model m/all/; option reslim=20; solve m using nlp min loss;"
                );
                let Some(s) = solve(&source) else { return };
                assert_eq!(s["model_status"], 2, "{s}");
                ends.push(levels(&s));
            }
            let loss = ends[1][0] / 1e4;
            assert!(
                (ends[0][0] - loss).abs() < 1e-9 * loss,
                "{} {loss}",
                ends[0][0]
            );
            for (a, b) in ends[0].iter().zip(&ends[1]).skip(1) {
                assert!((a - b).abs() < 1e-6, "{years}: {a} {b}");
            }
        }
    }

    #[test]
    fn a_price_from_before_sets_no_unit() {
        // The debt leaves its ceiling in the last year, and the limit of that
        // year takes over. The loss is almost 0, as no tax has to change.
        let source = "set t/1*60/; parameter g(t);
            g(t)=0.2+0.0038330678799331497*0.5197885415764079**(ord(t)-1);
            variables tau(t),b(t),loss; equations bud(t),obj,fin;
            bud(t).. b(t)=e=b(t-1)+0.4$(ord(t)=1)+g(t)-tau(t); fin.. b('60')=l=0.42;
            b.up(t)=0.41; tau.l(t)=0.2; b.l(t)=0.4;
            obj.. loss=e=sum(t,0.98**(ord(t)-1)*sqr(tau(t)-tau(t-1)-0.2$(ord(t)=1)));
            model m/all/; option reslim=20; solve m using nlp min loss;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        // A tax of 0.2 in all years keeps the debt below 0.408.
        assert!(levels(&s)[0].abs() < 1e-15, "{s}");
        let names = s["columns"].as_array().unwrap().iter();
        for (name, tax) in names.zip(levels(&s)).filter(|(name, _)| name[0] == "tau") {
            assert!((tax - 0.2).abs() < 1e-7, "{name}: {tax}");
        }
    }

    /// Two moments and two parameters: the loss is 0, and so are all prices.
    #[test]
    fn moments_in_decimals_are_met_exactly() {
        let source = "set h/h0,h1/; parameter m(h)/h0 3.87764e-05,h1 1.37387e-05/;
             variables rho,sig,mom(h),loss; equations em(h),obj;
             em(h).. mom(h)=e=sqr(sig)/(1-sqr(rho))*rho**(ord(h)-1);
             obj.. loss=e=sum(h,sqr(mom(h)-m(h))); rho.lo=0.001; rho.up=0.999;
             sig.lo=0.0001; sig.up=1; rho.l=0.86; sig.l=0.05;
             mom.l(h)=sqr(sig.l)/(1-sqr(rho.l))*rho.l**(ord(h)-1);
             model cal/all/; option reslim=20; solve cal using nlp min loss;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let columns = s["columns"].as_array().unwrap().iter();
        let rho = columns.zip(levels(&s)).find(|(c, _)| c[0] == "rho");
        assert!((rho.unwrap().1 - 1.37387 / 3.87764).abs() < 1e-6, "{s}");
    }

    /// The last rate stands in one equation only, and that has no price.
    #[test]
    fn a_rate_that_only_an_equation_determines_is_no_asymptote() {
        for unit in [1., 1e-4] {
            let source = format!(
                "Set t/1*3/; Parameter rn(t);
                 rn(t)={unit:e}*(1-1.673739216141195*0.6602665071266978**(ord(t)-1));
                 Variables x(t),p(t),i(t),loss; Equations is(t),pc(t),obj;
                 i.lo(t)=-0.2*{unit:e}; i.l(t)=5*{unit:e};
                 is(t).. x(t)=e=x(t+1)-(i(t)-p(t+1)-rn(t)); pc(t).. p(t)=e=0.9*p(t+1)+0.02*x(t);
                 obj.. loss=e=sum(t,0.9**(ord(t)-1)*(sqr(p(t))+sqr(x(t))));
                 Model m/all/; Solve m using qcp minimizing loss;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            let loss = s["objective"].as_f64().unwrap() / unit / unit;
            assert!((loss - 0.116_306_7).abs() < 1e-6, "{unit:e}: {s}");
        }
    }

    /// A level a little below its bound is behind the pole of 1/x, where the
    /// objective looks better than it can be.
    #[test]
    fn a_level_behind_a_pole_gains_nothing() {
        for (least, unit, solver) in [
            (4.7e-22, 1e-4, "conopt"),
            (4.7e-22, 1e-4, "ipopt"),
            (0., 1e-4, "conopt"),
            (0., 1., "ipopt"),
        ] {
            let source = format!(
                "variables z,x,y,v; equations o,c; x.lo={least:e}; y.lo={least:e}; v.lo={least:e};
                 x.l=2.3e-13; y.l=5.8e-14; v.l=4.2e-11;
                 o.. z=e={unit:e}*(1.8852751878972167e-13/x+7.350068499037073e-17/y
                     +2.5269621951757016e-11/v)+1;
                 c.. 1697499.0017096398*x+10518.597352685547*y+27417.568030298873*v
                     =l=1.957066952567523e-06; model m/all/; option nlp={solver};
                 solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            if s["model_status"] == 2 {
                let x = levels(&s);
                let near = |a: f64, b: f64| (a / b - 1.).abs() < 1e-4;
                assert!(x[1] > 0. && x[2] > 0. && x[3] > 0., "{solver}: {s}");
                assert!(near(x[0] - 1., unit), "{solver}: {s}");
            } else {
                assert_eq!(least, 0., "{solver}: {s}");
            }
        }
    }

    /// Far out rounding hides the slope of an asymptote.
    #[test]
    fn an_asymptote_is_no_optimum() {
        for solver in ["conopt", "ipopt", "auglag"] {
            for (rise, unit) in [
                ("(1+x)**0.6", 1e-12),
                ("(1+x)**0.6", 1e-6),
                ("(1e-6+x)**2", 1e-12),
                ("((1+x)**0.1*(1+x)**0.2)*(1+x)**0.3", 1e-12),
            ] {
                let source = format!(
                    "Positive Variable x; Variable z; Equation f;
                     f.. z=e={rise}/(1+{unit:e}*{rise}); Model m/all/;
                     option nlp={solver}; Solve m using nlp maximizing z;"
                );
                let Some(s) = solve(&source) else { return };
                assert_ne!(s["model_status"], 2, "{solver}: {s}");
            }
        }
        // Out there neither row has a slope left, and one cannot hold both.
        let source = "Positive Variable x; Variables z,w; Equations f,g; w.l=1; x.l=100;
            g.. w=e=(1+x)**0.3; f.. z=e=1e6*w/(1+1e-9*w); Model m/all/;
            Solve m using nlp maximizing z;";
        let Some(s) = solve(source) else { return };
        assert_ne!(s["model_status"], 2, "{s}");
    }

    /// IPOPT leaves the stock at 1e5, as it costs nothing. That says nothing
    /// about the rates, which have to be exactly at their bound.
    #[test]
    fn an_idle_stock_does_not_decide_about_the_others() {
        let source = "Set t/1*20/; Variables z,x(t),y(t),r(t),s; Equations o,e(t),f(t),g;
             o.. z =e= sum(t, 0.99**(ord(t)-1)*(sqr(x(t)) + 0.25*sqr(y(t)) + 0.1*sqr(r(t))));
             e(t).. x(t) =e= 0.2*y(t) + 0.99*x(t+1);
             f(t).. y(t) =e= y(t+1) - r(t) + x(t+1) - 0.04*0.7**(ord(t)-1);
             g.. s =g= 0.1*x('3'); r.lo(t) = -0.01; s.l = 0.02;
             Model m/all/; Solve m using nlp minimizing z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        // The same model without the stock.
        let z = s["objective"].as_f64().unwrap();
        assert!((z / 0.000482763593490057 - 1.).abs() < 1e-9, "{s}");
        let names = s["columns"].as_array().unwrap().iter();
        let each = names.zip(levels(&s)).filter(|(c, _)| c[0] == "r");
        let rates: Vec<_> = each.map(|(_, r)| r).take(5).collect();
        assert_eq!(rates, [-0.01; 5], "{s}");
    }

    /// A level that runs off is no optimum, with an idle one beside it and
    /// also where a linear level carries it.
    #[test]
    fn an_idle_level_does_not_hide_one_that_runs_off() {
        for solver in ["ipopt", "auglag"] {
            for rows in ["f.. z=e=x/(1+x);", "f.. z=e=c/(1+c); h.. c=l=x;"] {
                let source = format!(
                    "Positive Variables x,c; Variables z,s; Equations f,g,h; {rows}
                     g.. s=g=0.1*x; x.l=100; c.l=100; s.l=1; Model m/f,g{}/; option nlp={solver};
                     Solve m using nlp maximizing z;",
                    if rows.contains("h..") { ",h" } else { "" }
                );
                let Some(s) = solve(&source) else { return };
                let z = s["objective"].as_f64().unwrap();
                assert!(s["model_status"] != 2 || z > 1. - 1e-6, "{solver}: {s}");
            }
        }
    }

    /// Prices that grow without limit belong to no optimum. The rows
    /// x*y = 0 and x = y meet in one point, where both have no slope left.
    #[test]
    fn prices_that_run_off_confirm_nothing() {
        for unit in [1., 1e-8] {
            let source = format!(
                "Variables x,y,z; Equations o,a,b; o.. z =e= x + 2*y;
                 a.. x*y =e= 0; b.. x =e= y; x.lo=-{unit:e}; x.l=0.3*{unit:e}; y.l=0.2*{unit:e};
                 Model m/all/; Solve m using nlp minimizing z;"
            );
            let Some(s) = solve(&source) else { return };
            if s["model_status"] == 2 {
                let x = levels(&s);
                assert!(
                    x[1..].iter().all(|v| v.abs() < 1e-6 * unit),
                    "{unit:e}: {s}"
                );
            }
        }
    }

    /// Nothing is left to choose here. That other solutions are not near
    /// can only be shown in units in which the quantities are not all 0.
    #[test]
    fn a_tiny_economy_without_a_choice_is_confirmed() {
        for unit in [1., 1e-4, 1e-8] {
            let source = format!(
                "Positive Variables x,l,p,c; Variable u; Equations make,work,pay,use,o;
                 make.. x =e= l**0.6*(2*{unit:e})**0.4; work.. l =e= 0.6*p*x; pay.. p*x =e= 3*{unit:e};
                 use.. c =e= 0.9*x; o.. u =e= c/{unit:e};
                 x.lo=1e-6*{unit:e}; l.lo=1e-6*{unit:e}; p.lo=1e-6;
                 x.l=2*{unit:e}; l.l=2*{unit:e}; p.l=1; c.l=2*{unit:e};
                 Model m/all/; Solve m using nlp maximizing u;"
            );
            let Some(s) = solve(&source) else { return };
            assert_eq!(s["model_status"], 2, "{unit:e}: {s}");
            let made = 1.8f64.powf(0.6) * 2f64.powf(0.4);
            let u = s["objective"].as_f64().unwrap();
            assert!((u / (0.9 * made) - 1.).abs() < 1e-8, "{unit:e}: {s}");
        }
    }

    /// At the lower bounds the constraint misses all of its 1e-9, which an
    /// absolute tolerance does not see.
    #[test]
    fn a_tiny_requirement_is_not_met_by_nothing() {
        for solver in ["ipopt", "auglag"] {
            for unit in [1., 1e-5, 1e-9] {
                let source = format!(
                    "Set i/1*3/; Parameters p(i)/1 1,2 2,3 4/, a(i)/1 0.5,2 0.3,3 0.2/;
                     Positive Variable x(i); Variable z; Equations o,b;
                     o.. z =e= 0.001*sum(i, p(i)*x(i));
                     b.. sum(i, a(i)*x(i)**(-0.25))**(-4) =g= {unit:e};
                     x.lo(i) = 0.01*{unit:e}; x.l(i) = 5*{unit:e};
                     Model m/all/; option nlp={solver}; Solve m using nlp minimizing z;"
                );
                let Some(s) = solve(&source) else { return };
                assert_eq!(s["model_status"], 2, "{unit:e} {solver}: {s}");
                let x = levels(&s);
                let each = x[1..].iter().zip([0.5, 0.3, 0.2]);
                let made: f64 = each.map(|(x, a)| a * (x / unit).powf(-0.25)).sum();
                assert!((made - 1.).abs() < 1e-6, "{unit:e} {solver}: {x:?}");
                // Equal slopes: a*x**(-1.25)/p.
                let share = |j: usize, a: f64, p: f64| (a / p).powf(0.8) / x[j];
                let ratio = share(1, 0.5, 1.) / share(3, 0.2, 4.);
                assert!((ratio - 1.).abs() < 1e-6, "{unit:e} {solver}: {x:?}");
            }
        }
    }

    #[test]
    fn a_better_point_far_away_does_not_refute_a_minimum() {
        // The bound of y2 holds this minimum. Counted by size, a search from
        // there ends at a better point far away.
        let found = solve(
            "variables z,x0,x1,y0,y1,y2; equations o,ey0,ey1,ey2;
             o.. z=e=1000.0+0.001*((2.3333333333333335)*(y1/1e9)*(y0/0.001)
                 +(2.3333333333333335)*power(y1/1e9,2)+(0.2)*(y1/1e9)
                 +(0.05)*(y0/0.001)*(y1/1e9)+(2)*power(x1/1e9,2)+(0.5)*power(x0,2));
             ey0.. y0/0.001=e=(6.0)*power(x0,2)+(1.3333333333333333)*(x1/1e9)*(x0);
             ey1.. y1/1e9=e=(-6.0)*power(x0,2);
             ey2.. y2/1.0=e=(0.3)*power(y1/1e9,2)+(8.0)*(x1/1e9)*(y0/0.001)
                 +(0.08)*(y1/1e9)*(x1/1e9)*(x0);
             x1.lo=-1e9; x1.up=2e9; y0.lo=-1e3; y0.up=1e3; y1.up=5e8; y2.up=0.5;
             option nlp=auglag; model m/all/; solve m using nlp min z;",
        );
        let Some(found) = found else { return };
        assert_eq!(found["model_status"], 2, "{found}");
        let z = found["objective"].as_f64().unwrap();
        assert!((z - 999.9997340302).abs() < 1e-8, "{found}");
    }

    #[test]
    fn a_fit_in_decimals_does_not_depend_on_the_unit() {
        if !opengams_native::precise::available() {
            return;
        }
        let run = |source: &str| {
            let out = crate::run(&crate::Job {
                source: source.into(),
                ..Default::default()
            });
            out["solves"][0].clone()
        };
        // `auglag` also works without IPOPT, where nothing else is there.
        // Moments of an AR(1): the exact answer has rho = 0.5.
        for unit in ["1", "1e-2", "1e-3"] {
            let out = run(&format!(
                "variables rho,sig,loss; equation obj; scalar u /{unit}/;
                 obj.. loss=e=sqr(sqr(sig)/(1-sqr(rho))-sqr(u))
                     +sqr(sqr(sig)/(1-sqr(rho))*rho-0.5*sqr(u));
                 rho.lo=0.001; rho.up=0.999; sig.lo=0.01*u; sig.up=100*u; rho.l=0.8; sig.l=5*u;
                 option nlp=auglag; model m/all/; solve m using nlp min loss;"
            ));
            assert_eq!(out["model_status"], 2, "{unit}: {out}");
            let names = out["columns"].as_array().unwrap();
            let j = names.iter().position(|c| c[0] == "rho").unwrap();
            let rho = out["primal"][j].as_f64().unwrap();
            assert!((rho - 0.5).abs() < 1e-5, "{unit}: {out}");
        }
        // An impulse response. Its first quarter is 0 for all parameters.
        for unit in ["1", "1e-3"] {
            let out = run(&format!(
                "set h/h0*h7/; scalar u /{unit}/; parameter irf(h)/h0 0.062,h1 -1.102,h2 -1.161,
                 h3 -1.153,h4 -1.018,h5 -0.954,h6 -0.875,h7 -0.775/; irf(h)=irf(h)*u;
                 variables a,r1,r2,m(h),loss; equations em(h),obj;
                 em(h).. m(h)=e=a*(r1**(ord(h)-1)-r2**(ord(h)-1));
                 obj.. loss=e=sum(h,sqr(m(h)-irf(h)))/card(h);
                 r1.lo=0.7; r1.up=0.99; r2.lo=0.01; r2.up=0.7; r1.l=0.8; r2.l=0.5; a.l=-u;
                 m.l(h)=a.l*(r1.l**(ord(h)-1)-r2.l**(ord(h)-1));
                 option nlp=auglag; model k/all/; solve k using nlp min loss;"
            ));
            assert_eq!(out["model_status"], 2, "{unit}: {out}");
            let names = out["columns"].as_array().unwrap();
            let j = names.iter().position(|c| c[0] == "r1").unwrap();
            let r1 = out["primal"][j].as_f64().unwrap();
            assert!((r1 - 0.914740).abs() < 1e-4, "{unit}: {out}");
        }
    }

    /// The slopes of one side of a kink do not show the way down on the other.
    #[test]
    fn the_exact_search_confirms_no_point_at_a_kink() {
        let source = "Positive Variables x,y; Variables z,w,v,t; Equations o,b,h;
             o.. z =e= 0.0003*(x+y) + sqr(v) + sqr(w) - max(0,4*w*v) + 0.1*sqr(t);
             b.. x + y - 2.5e-8*sqr(x-y) =g= 2000; h.. t =e= v + w;
             x.up=1800.032; y.lo=200.032; x.l=1800.032; y.l=200.032;
             w.lo=-1; w.up=1; v.lo=-1; v.up=1; option dnlp=auglag, iterlim=250;
             Model m/all/; Solve m using dnlp min z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert!((s["objective"].as_f64().unwrap() + 1.).abs() < 1e-6, "{s}");
    }

    /// The better point lies behind a hump, 5e-4 of the level away.
    #[test]
    fn a_minimum_beside_a_better_point_is_not_left() {
        let source = "Variables x,y,z; Equations o,g;
             o.. z =e= sqr(x-10000)*(1-2*(x-10000)); g.. x + 2*y =e= 10000;
             x.l=10000; x.lo=10000; x.up=10005; option nlp=auglag, iterlim=100;
             Model m/all/; Solve m using nlp min z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert!((levels(&s)[1] - 10000.).abs() < 1e-3, "{s}");
    }

    /// The objective is only tiny because the fit is good.
    #[test]
    fn a_good_fit_in_ordinary_units_is_not_refuted_by_a_better_one() {
        let source = "Variables x,z; Equation o; o.. z =e= power(x-0.37,4);
             x.l=1; x.lo=0; x.up=10; option nlp=auglag, iterlim=25;
             Model m/all/; Solve m using nlp min z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert!(s["objective"].as_f64().unwrap() < 1e-9, "{s}");
    }

    /// At levels of 1e-308 a price of 10 is left at 0. With the right one the
    /// product a*b outweighs both squares.
    #[test]
    fn curvature_by_a_missing_price_confirms_no_saddle() {
        for solver in ["ipopt", "auglag"] {
            let source = format!(
                "Variables z,a,b,y; Equations o,e;
                 o.. z =e= 0.05*y*a + 0.2*power(a,3) + 10*y + sqr(b) + 0.5*sqr(a);
                 e.. y =e= -7.6*a*b; b.lo = -1; option nlp={solver};
                 Model m/all/; Solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            let z = s["objective"].as_f64();
            let saddle = z.is_none_or(|z| z.abs() < 1.);
            assert!(s["model_status"] != 2 || !saddle, "{solver}: {s}");
        }
    }

    /// The level of x1 is 0, and every step only halves it, or takes a third
    /// away under a fourth power.
    #[test]
    fn a_level_that_fades_to_zero_does_not_open_a_minimum() {
        let square = "Variables z,x0,x1,y0,y1; Equations o,a,b;
             o.. z =e= 1e6*(3*power(y1/1000,3) + 4/3*power(x0/1e-9,3) + 4/3*power(y1/1000,4)
                 + 6*power(x0/1e-9,4) + 3*power(y1/1000,2));
             a.. y0/1e9 =e= 0.2*x0/1e-9 - 4*power(x0/1e-9,2);
             b.. y1/1000 =e= 4*power(y0/1e9,2) + 2*power(x1,2);
             x0.lo=-1e-9; x0.up=2e-9; x0.l=5e-10; x1.lo=-1; x1.up=2; y0.up=1e9; y1.up=1000;
             Model m/all/; Solve m using nlp min z;";
        let fourth = "Variables z,x0,x1,y0,y1; Equations o,a,b;
             o.. z =e= 1e6 + 1000*(5/3*power(y1/1e6,2) + 0.55*power(x1,4) + 2*(x0/1e-6)*(y0/1e-9));
             a.. y0/1e-9 =e= 0.4*x1*(x0/1e-6) + 3*x0/1e-6 + 0.01*power(x0/1e-6,2);
             b.. y1/1e6 =e= -0.06*power(x0/1e-6,3) + 0.6*power(y0/1e-9,3);
             x0.lo=-1e-6; x0.up=2e-6; x0.l=5e-7; x1.lo=-1; x1.up=2; x1.l=1; y1.up=1e6;
             option nlp=auglag; Model m/all/; Solve m using nlp min z;";
        // The start is the minimum, and several levels fade together.
        let start = "Variables z,x0,x1,y0,y1,y2; Equations o,a,b,c;
             o.. z =e= 1000 + 4.08*y2/0.001*x1 + 1/3*x1*x0 + 2*sqr(x1) + 0.5*sqr(x0) - y2/0.001;
             a.. y0/1000 =e= 0.04*x0*x1 + 2*power(x0,3);
             b.. y1 =e= -power(x1,3) + 0.8*x0*y0/1000*x1;
             c.. y2/0.001 =e= -0.09*power(y0/1000,4) - 2/3*power(y1,4); y2.up=0.0005;
             Model m/all/; Solve m using nlp min z;";
        // Here x0 is in no other equation once x1 is 0. There are two minima,
        // and the search from the start finds the better one.
        let pair = "Variables z,x0,x1,y0,y1; Equations o,a,b;
             o.. z =e= 1e6 - x1*x0 + 0.1*y1/0.001 + 8/3*x1*x0*y1/0.001 + sqr(x0) + sqr(x1);
             a.. 0.001*(y0/0.001 - (5*power(x1,3) + 0.07*x1*x0)) =e= 0;
             b.. 0.001*(y1/0.001 - 1/3*x1*y0/0.001) =e= 0;
             x0.lo=-1000; x0.up=1000; x1.lo=-1; x1.up=1; y0.lo=-0.002; x0.l=0.5; x1.l=0.5;
             option nlp=auglag; Model m/all/; Solve m using nlp min z;";
        for (source, right) in [(square, -293.967211), (fourth, 1e6), (pair, 999998.370576)] {
            let Some(s) = solve(source) else { return };
            assert_eq!(s["model_status"], 2, "{s}");
            let z = s["objective"].as_f64().unwrap();
            assert!((z - right).abs() < 1e-3, "{z}");
        }
        // The third model is unbounded far from its start. With some
        // processors IPOPT runs off there when the engine restarts it beside
        // the minimum, which then gets no verdict. The search has to find it.
        let source = start.replace("Model m/all/; Solve m using nlp min z;", "model test/all/;");
        let (p, s) = crate::nonlinear::newton::tests::with_objective(&source, "nlp", "z");
        let claim = crate::results::Solution {
            primal: p.cols.iter().map(|v| v.initial).collect(),
            ..Default::default()
        };
        let found = super::search(&p, &s, &claim, 30.).unwrap();
        assert!((found.candidate.primal[0] - 1e3).abs() < 1e-3);
    }

    /// At v=s, w=s**2, t=s**3 and y=t/2 the objective falls by 0.25*s**6. The
    /// equations of t and w hold nothing back along v.
    #[test]
    fn a_column_that_only_bends_equations_without_a_price_hides_no_saddle() {
        for n in [0, 60] {
            let source = format!(
                "Set i/0*{n}/; Positive Variable x; Variables z,y,t,v,w,u(i); Equations o,b,h,g;
                     o.. z =e= 0.0003*x + sqr(y) - y*t + sum(i, sqr(u(i)-1)); b.. x =g= 1 + sqr(t);
                     h.. t =e= v*w; g.. w =e= sqr(v); x.l=1; u.l(i)=1; v.lo=-1; v.up=1;
                     option nlp=auglag; Model m/all/; Solve m using nlp min z;"
            );
            let Some(s) = solve(&source) else { return };
            let z = s["objective"].as_f64();
            let saddle = z.is_none_or(|z| z > -0.2);
            assert!(s["model_status"] != 2 || !saddle, "{n}: {s}");
        }
    }

    /// The first search finds a price of exactly 0, the exact one 9e-11.
    #[test]
    fn a_price_of_zero_stays_zero() {
        let source = "Positive Variables x,y; Variable z; Equations o,g; o.. z =e= 1e9*log(x);
             g.. x + 2*y =e= 1; x.up=1e-4; x.lo=1e-10; x.l=1e-4; y.l=(1-1e-4)/2;
             option nlp=auglag; Model m/all/; Solve m using nlp max z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert_eq!(s["duals"][1].as_f64(), Some(0.), "{s}");
    }

    /// At x0 = 0 nothing holds x0 back. The limit on sulphur has all its room
    /// left there, and no column that could bring it to its limit.
    #[test]
    fn a_limit_that_is_not_reached_hides_no_way_up() {
        let source = "Variable z; Positive Variables x0,x1,q0,q1; Equations o,a,b,c;
             o.. z =e= 0.635147*x0/1e5*q0/1e5 - 0.42437*x0/1e5 - 0.3*q0/1e5
                 - 0.6865*x1/1e5*q1/1e5 + 0.165216*x1/1e5 - 0.3*q1/1e5;
             a.. x0/1e5 + x1/1e5 =l= 1.6; b.. x0/1e5*q0/1e5 + x1/1e5*q1/1e5 =l= 0.6;
             c.. q0/1e5 + q1/1e5 =g= 1; x0.up=169436; x1.up=137455; q0.up=1e5; q1.up=1e5;
             x0.l=5e4; x1.l=5e4; q0.l=5e4; q1.l=5e4;
             option nlp=auglag; Model m/all/; Solve m using nlp max z;";
        let Some(s) = solve(source) else { return };
        let z = s["objective"].as_f64().unwrap();
        assert!(s["model_status"] != 2 || z > -0.00832, "{s}");
    }
}
