//! Prices without a numeraire. If the equations leave a level open, every
//! multiple of a solution is one too. Near level 0 every point passes the
//! absolute check, so what stands there says nothing. Such a point moves to
//! the level of the start, where the check counts.
use super::{System, complementarity, newton, square};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::generate::{Column, Problem, Row};
use crate::mcp::{self, certificate};
use crate::proof::constant_objective;
use crate::results::Solution;
use std::borrow::Cow;
use std::collections::BTreeMap;

/// How far a level may fall below the start before the absolute check is
/// too weak for it.
const FALL: f64 = 100.;
/// Rounded exponents, such as shares that add up to 1, are equal this near.
const SAME: f64 = 1e-9;
/// A constant this small beside the other terms is what rounding left of
/// the data. It holds no level.
const NOISE: f64 = 1e-12;
/// A factor back from below this would not be a number.
const NOTHING: f64 = 1e-200;
/// Work and open levels beyond these are not worth it.
const WORK: usize = 20_000_000;
const LEVELS: usize = 100;
/// At most this many groups are tried at 0 one by one.
const GROUPS: usize = 8;

/// The least size of a column in the second search, beside its start.
const LEAST: [f64; 2] = [1e-2, 1e-4];

const SMALL: &str = "The equations also hold, within their tolerance, where all these values are nearly 0, \
     and the search ended there. That says nothing about the solution. Give the variables lower bounds \
     above 0, or a start nearer to the solution.";
const OPEN: &str = "The equations determine only relative values, such as relative prices, and no level: \
     every multiple of a solution is one too. The search ended near level 0, where any point passes the \
     check. Fix one of these values, for example one price (the numeraire).";

const FLOOR: &str = "No solution was found. The search ended with values at or near their lower bounds, far \
     below the start, where any point passes the check, but the equations do not hold there for the size of \
     their own terms. Perhaps they do not hold together: check that the accounts balance, for example that \
     income equals spending in the data. If they do, fix one value, for example one price (the \
     numeraire).";

/// How a quantity changes with the logarithms of the open levels.
type Degree = BTreeMap<usize, f64>;

/// The degree of every column so far: free, or a combination of others.
struct Degrees {
    of: Vec<Option<Degree>>,
    work: usize,
}

fn add(to: &mut Degree, from: &Degree, times: f64) {
    for (&j, v) in from {
        *to.entry(j).or_default() += times * v;
    }
}

impl Degrees {
    /// The same degree in terms of columns that are still free.
    fn plain(&mut self, mut d: Degree) -> Option<Degree> {
        loop {
            self.work = self.work.checked_sub(1 + d.len())?;
            d.retain(|_, v| v.abs() > SAME);
            let Some((j, v)) = d
                .iter()
                .find(|(j, _)| self.of[**j].is_some())
                .map(|(&j, &v)| (j, v))
            else {
                return Some(d);
            };
            d.remove(&j);
            let other = self.of[j].clone()?;
            self.work = self.work.checked_sub(other.len())?;
            add(&mut d, &other, v);
        }
    }

    /// Terms of one sum have the same degree.
    fn equal(&mut self, a: &Degree, b: &Degree) -> Option<()> {
        let mut d = a.clone();
        add(&mut d, b, -1.);
        let mut d = self.plain(d)?;
        let Some((&j, &v)) = d.iter().max_by(|a, b| a.1.abs().total_cmp(&b.1.abs())) else {
            return Some(());
        };
        d.remove(&j);
        d.values_mut().for_each(|c| *c /= -v);
        self.of[j] = Some(d);
        Some(())
    }
}

/// A part of an equation: its value at the start, and its degree. A part
/// that is always 0 has any degree.
struct Part {
    value: f64,
    degree: Option<Degree>,
    constant: bool,
}
impl Part {
    fn number(value: f64) -> Self {
        Self {
            value,
            degree: (value != 0.).then(Degree::new),
            constant: true,
        }
    }
}

fn sum(known: &mut Degrees, a: Part, b: Part, sign: f64) -> Option<Part> {
    let value = a.value + sign * b.value;
    let constant = a.constant && b.constant;
    if constant {
        return Some(Part::number(value));
    }
    let slight = |a: &Part, b: &Part| a.constant && a.value.abs() <= NOISE * b.value.abs();
    let degree = match (a.degree.clone(), b.degree.clone()) {
        (Some(_), Some(d)) if slight(&a, &b) => Some(d),
        (Some(d), Some(_)) if slight(&b, &a) => Some(d),
        (Some(d), Some(e)) => {
            known.equal(&d, &e)?;
            Some(d)
        }
        (d, e) => d.or(e),
    };
    Some(Part {
        value,
        degree,
        constant,
    })
}

/// The degree of a postfix expression.
fn degree(known: &mut Degrees, ops: &[Step], columns: &[Part]) -> Option<Part> {
    let mut stack: Vec<Part> = Vec::new();
    for &op in ops {
        known.work = known.work.checked_sub(1)?;
        let part = match op {
            Step::Number(v) => Part::number(v),
            Step::Column(j) => {
                let c = &columns[j];
                Part {
                    value: c.value,
                    degree: c.degree.clone(),
                    constant: c.constant,
                }
            }
            Step::Absent(_) => Part::number(0.),
            Step::Neg => {
                let a = stack.pop()?;
                Part {
                    value: -a.value,
                    ..a
                }
            }
            Step::Binary(Op::Add | Op::Sub) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                let sign = if op == Step::Binary(Op::Add) { 1. } else { -1. };
                sum(known, a, b, sign)?
            }
            Step::Binary(Op::Mul | Op::Div) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                let times = op == Step::Binary(Op::Mul);
                Part {
                    value: if times {
                        a.value * b.value
                    } else {
                        a.value / b.value
                    },
                    constant: a.constant && b.constant,
                    degree: match (a.degree, b.degree) {
                        (Some(mut d), Some(e)) => {
                            add(&mut d, &e, if times { 1. } else { -1. });
                            Some(known.plain(d)?)
                        }
                        _ => None,
                    },
                }
            }
            Step::Binary(Op::Pow | Op::SignPow) if stack.last()?.constant => {
                let (b, mut a) = (stack.pop()?, stack.pop()?);
                a.value = a.value.abs().powf(b.value);
                if b.value == 0. {
                    Part::number(1.)
                } else {
                    if let Some(d) = &mut a.degree {
                        d.values_mut().for_each(|c| *c *= b.value);
                    }
                    a
                }
            }
            Step::Function("sqr") => {
                let mut a = stack.pop()?;
                a.value *= a.value;
                if let Some(d) = &mut a.degree {
                    d.values_mut().for_each(|c| *c *= 2.);
                }
                a
            }
            Step::Function("sqrt") => {
                let mut a = stack.pop()?;
                a.value = a.value.abs().sqrt();
                if let Some(d) = &mut a.degree {
                    d.values_mut().for_each(|c| *c /= 2.);
                }
                a
            }
            Step::Function("abs") => stack.pop()?,
            Step::Extremum(_) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                // A bound of 0 holds at every level.
                let part = sum(known, a, b, 1.)?;
                Part {
                    constant: false,
                    ..part
                }
            }
            // Anything else has a level of its own.
            _ => {
                let from = stack.len().checked_sub(op.arity())?;
                let mut constant = true;
                for a in stack.drain(from..) {
                    constant &= a.constant;
                    if let Some(d) = a.degree {
                        known.equal(&d, &Degree::new())?;
                    }
                }
                Part {
                    value: 1.,
                    degree: Some(Degree::new()),
                    constant,
                }
            }
        };
        stack.push(part);
    }
    stack.pop().filter(|_| stack.is_empty())
}

/// How every column changes with the levels that the equations leave open.
/// None if none is open.
struct Open {
    /// For each column its part in every level.
    parts: Vec<Vec<(usize, f64)>>,
    count: usize,
}

fn free(p: &Problem, j: usize) -> bool {
    p.cols[j].lo != p.cols[j].up
}

/// The model with the columns fixed at 0 that a single equation holds
/// there, as the income from a tax whose rate is 0. They say nothing
/// about the levels, wherever they start.
fn without_zeros(p: &Problem, start: &[f64]) -> Problem {
    let mut q = p.clone();
    // A slope that is 0 at one point only is no slope of 0.
    let other = start.iter().enumerate().map(|(j, x)| {
        let part = 0.1 + 0.8 * (0.618 * (j + 1) as f64).fract();
        if free(p, j) {
            x + part * x.abs().max(0.1)
        } else {
            *x
        }
    });
    let mut points = [start.to_vec(), other.collect()];
    let mut more = true;
    while more {
        more = false;
        for r in p.rows.iter().filter(|r| r.sense == "e") {
            if r.pair.is_some_and(|j| !free(p, j)) {
                continue;
            }
            // A row without a value at a point says nothing there, linear or not.
            let only = |x: &[f64]| {
                let at = r.evaluate(x)?;
                let mut moves = at
                    .gradient
                    .iter()
                    .filter(|(j, g)| free(&q, **j) && **g != 0.);
                let (&j, _) = moves.next()?;
                moves.next().is_none().then_some(j)
            };
            let Some(j) = only(&points[0]).filter(|&j| only(&points[1]) == Some(j)) else {
                continue;
            };
            let none = |x: &mut Vec<f64>| {
                let old = std::mem::replace(&mut x[j], 0.);
                let holds = r.evaluate(x).is_some_and(|at| at.value == 0.);
                if !holds {
                    x[j] = old;
                }
                holds
            };
            let v = &mut q.cols[j];
            if v.lo <= 0. && v.up >= 0. && points.iter_mut().all(none) {
                (v.lo, v.up) = (0., 0.);
                more = true;
            }
        }
    }
    q
}

fn open(p: &Problem, start: &[f64]) -> Option<Open> {
    let n = p.cols.len();
    let mut known = Degrees {
        of: vec![None; n],
        work: WORK,
    };
    let columns: Vec<_> = (0..n)
        .map(|j| {
            if !free(p, j) {
                return Part::number(p.cols[j].lo);
            }
            Part {
                value: if start[j] == 0. { 1. } else { start[j] },
                degree: Some(Degree::from([(j, 1.)])),
                constant: false,
            }
        })
        .collect();
    // The row of a fixed column says nothing.
    let rows = |r: &&Row| r.pair.map_or(r.sense != "n", |j| free(p, j));
    for r in p.rows.iter().filter(rows) {
        if let Some(a) = &r.affine {
            let mut total = Part::number(0.);
            for (&j, &g) in a.terms.iter().filter(|(_, g)| **g != 0.) {
                let c = &columns[j];
                let term = Part {
                    value: g * c.value,
                    degree: c.degree.clone(),
                    constant: c.constant,
                };
                total = sum(&mut known, total, term, 1.)?;
            }
            sum(&mut known, total, Part::number(a.constant), 1.)?;
        } else {
            degree(&mut known, &r.folded, &columns)?;
        }
    }
    let mut number = BTreeMap::new();
    let mut parts = vec![Vec::new(); n];
    for j in (0..n).filter(|&j| free(p, j)) {
        for (k, v) in known.plain(Degree::from([(j, 1.)]))? {
            let next = number.len();
            parts[j].push((*number.entry(k).or_insert(next), v));
        }
    }
    let count = number.len();
    (1..=LEVELS)
        .contains(&count)
        .then_some(Open { parts, count })
}

/// Solve a small symmetric system with a positive diagonal.
fn small(mut a: Vec<Vec<f64>>, mut b: Vec<f64>) -> Vec<f64> {
    let n = b.len();
    for i in 0..n {
        let (above, below) = a.split_at_mut(i + 1);
        let pivot = &above[i];
        for (k, row) in below.iter_mut().enumerate() {
            let f = row[i] / pivot[i];
            if f != 0. {
                for (x, y) in row[i..].iter_mut().zip(&pivot[i..]) {
                    *x -= f * y;
                }
                b[i + 1 + k] -= f * b[i];
            }
        }
    }
    for i in (0..n).rev() {
        let rest: f64 = (i + 1..n).map(|k| a[i][k] * b[k]).sum();
        b[i] = (b[i] - rest) / a[i][i];
    }
    b
}

/// Where a point stands against the start.
struct Shift {
    /// The factor that brings each column to the level of the start.
    factors: Vec<f64>,
    /// Whether the level is too far below the start, or below 0.
    fallen: bool,
    below: bool,
}

impl Open {
    /// The model with one column of every group fixed, as a numeraire.
    fn pinned(&self, p: &Problem, at: &[f64]) -> Problem {
        let mut q = p.clone();
        for k in 0..self.count {
            let part = |j: &usize| self.parts[*j].iter().any(|&(l, _)| l == k);
            let fits = |j: &usize| part(j) && at[*j] != 0. && q.cols[*j].lo != q.cols[*j].up;
            // A column of this group alone, if there is one.
            let best = (0..at.len())
                .filter(fits)
                .min_by_key(|&j| self.parts[j].len());
            if let Some(j) = best {
                (q.cols[j].lo, q.cols[j].up) = (at[j], at[j]);
            }
        }
        q
    }

    fn moved(&self, logs: &[f64], j: usize) -> f64 {
        self.parts[j].iter().map(|&(k, v)| v * logs[k]).sum()
    }

    /// The least move of every level that brings the columns inside their
    /// bounds. Only columns of one level alone say how far it has to go.
    fn within(&self, p: &Problem, y: &[f64]) -> Vec<f64> {
        let mut logs = vec![0f64; self.count];
        for (j, v) in p.cols.iter().enumerate().filter(|(_, v)| v.lo != v.up) {
            let &[(k, part)] = &self.parts[j][..] else {
                continue;
            };
            let bound = if y[j] > v.up { v.up } else { v.lo };
            if (y[j] > v.up || y[j] < v.lo) && bound * y[j] > 0. {
                let way = (bound / y[j]).ln() / part;
                if way.is_finite() && way.abs() > logs[k].abs() {
                    logs[k] = way;
                }
            }
        }
        logs
    }

    /// Whether a point has the level of the start, or the highest one that a
    /// cap on a price allows.
    fn kept(&self, p: &Problem, start: &[f64], x: &[f64]) -> bool {
        let shift = self.shift(p, start, x);
        let level = |j: &usize| !self.parts[*j].is_empty() && start[*j] != 0.;
        let capped = || {
            let raised: Vec<_> = x.iter().zip(&shift.factors).map(|(x, f)| x * f).collect();
            let back = self.within(p, &raised);
            (0..x.len()).filter(level).all(|j| {
                let least = shift.factors[j] * self.moved(&back, j).exp();
                x[j].abs() > NOTHING && least <= FALL
            })
        };
        !shift.fallen || !shift.below && capped()
    }

    fn shift(&self, p: &Problem, start: &[f64], x: &[f64]) -> Shift {
        let taken = |&j: &usize| !self.parts[j].is_empty() && start[j] != 0.;
        let seen: Vec<_> = (0..x.len()).filter(taken).collect();
        let gaps: Vec<_> = seen
            .iter()
            .filter(|&&j| x[j].abs() > NOTHING)
            .map(|&j| (j, (start[j] / x[j]).abs().ln()))
            .collect();
        // Most columns agree on the level. A few prices may truly go to 0,
        // so the distances count, not their squares.
        let mut logs = vec![0.; self.count];
        for _ in 0..30 {
            let mut a = vec![vec![0.; self.count]; self.count];
            let mut b = vec![0.; self.count];
            for (i, row) in a.iter_mut().enumerate() {
                row[i] = 1e-9;
            }
            for &(j, gap) in &gaps {
                let weight = 1. / (gap - self.moved(&logs, j)).abs().max(1e-3);
                for &(k, v) in &self.parts[j] {
                    b[k] += weight * v * gap;
                    for &(l, w) in &self.parts[j] {
                        a[k][l] += weight * v * w;
                    }
                }
            }
            logs = small(a, b);
        }
        let factors: Vec<_> = (0..x.len()).map(|j| self.moved(&logs, j).exp()).collect();
        // Below 0 if most of the columns of one level are. A trace of 0 far
        // below that level has no sign.
        let signed = |j: usize| x[j].abs() * factors[j] > SAME * start[j].abs();
        let below = (0..self.count).any(|k| {
            let group = |j: usize| self.parts[j].iter().any(|&(l, _)| l == k);
            let group: Vec<_> = seen.iter().filter(|&&j| group(j) && signed(j)).collect();
            let flipped = group.iter().filter(|&&&j| x[j] * start[j] < 0.);
            2 * flipped.count() > group.len()
        });
        let far = |&j: &usize| {
            x[j].abs() <= NOTHING || factors[j] > FALL && x[j].abs() * FALL < start[j].abs()
        };
        let far = seen.iter().any(far);
        Shift {
            fallen: factors.iter().all(|f| f.is_finite())
                && (far || below)
                && seen.iter().any(|&j| p.cols[j].lo < p.cols[j].up),
            below,
            factors,
        }
    }
}

/// The model with one value of every group held at the start, if the
/// equations leave a level open.
pub(super) fn pinned(p: &Problem, start: &[f64]) -> Option<Problem> {
    open(&without_zeros(p, start), start).map(|open| open.pinned(p, start))
}

/// Whether an accepted point is far below the level of the start.
pub(super) fn low(p: &Problem, s: &Solve, start: &[f64], x: &[f64]) -> bool {
    let open = || open(&without_zeros(p, start), start);
    empty(p, s, start, x) || open().is_some_and(|open| open.shift(p, start, x).fallen)
}

/// A finite bound other than 0 where a column stands. It holds the level.
fn held(p: &Problem, x: &[f64], j: usize) -> bool {
    let v = &p.cols[j];
    [v.lo, v.up]
        .iter()
        .any(|&b| b != 0. && b.is_finite() && (x[j] - b).abs() <= 1e-9 * b.abs())
}

fn equations(p: &Problem) -> impl Iterator<Item = &Row> + Clone {
    p.rows.iter().filter(|r| r.sense == "e")
}

fn accepted(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    if s.kind == "mcp" {
        certificate::solved(p, x) && !complementarity::rough(p, x)
    } else {
        square::solved_and_smooth(p, x).unwrap_or(false)
    }
}

/// The one deadline of all searches here. They come after the solver, in the
/// time that is left of its limit.
#[derive(Clone, Copy)]
pub(crate) struct Deadline {
    started: crate::clock::Instant,
    seconds: f64,
}

impl Deadline {
    pub(crate) fn new(p: &Problem, started: crate::clock::Instant) -> Self {
        let seconds = p.options.get("reslim").copied().unwrap_or(60.);
        Self { started, seconds }
    }

    /// The model for the next search, which takes a share of its limit.
    /// None if the time is over.
    fn limited<'a>(&self, p: &'a Problem) -> Option<Cow<'a, Problem>> {
        let left = self.seconds - self.started.elapsed().as_secs_f64();
        let most = left * f64::from(newton::SHARE);
        if left <= 0. {
            None
        } else if most >= self.seconds {
            Some(Cow::Borrowed(p))
        } else {
            let mut q = p.clone();
            q.options.insert("reslim".into(), most);
            Some(Cow::Owned(q))
        }
    }
}

fn root(p: &Problem, s: &Solve, until: Deadline, from: Vec<f64>) -> Option<(Vec<f64>, i32)> {
    let p = &*until.limited(p)?;
    if s.kind == "mcp" {
        complementarity::next(p, from, s.line)
    } else {
        newton::exact_root(p, equations(p), s.line, from)
    }
}

/// How much must follow from the equations where some values are 0.
#[derive(Clone, Copy, PartialEq)]
enum Determined {
    /// The values at 0 as well: no other solution is near.
    All,
    /// The values beside them.
    Others,
}

/// Whether some values are 0 in a solution. In `x = 2*y, y = 3*x` they
/// are, and in `x*x = y, y = 0`. At prices of 0 any quantity fits, so
/// the other values must follow from the equations there, up to the
/// levels that they leave open themselves. In a linear model, as one in
/// changes from a base year, 0 is as good as any level.
fn zero(p: &Problem, s: &Solve, open: &Open, x: &[f64], gone: &[bool], what: Determined) -> bool {
    let mut at = x.to_vec();
    let mut q = p.clone();
    let mut held = vec![false; open.count];
    for (j, v) in q.cols.iter_mut().enumerate() {
        let level = open.parts[j].iter().find(|(k, _)| !held[*k]);
        if gone[j] {
            at[j] = 0f64.max(v.lo).min(v.up);
            if what == Determined::Others {
                (v.lo, v.up) = (at[j], at[j]);
            }
        } else if let Some(&(k, _)) = level
            && x[j].abs() > NOTHING
        {
            held[k] = true;
            (v.lo, v.up) = (x[j], x[j]);
        }
    }
    // At a least price other than 0 the terms are small but not 0, so that
    // the check alone says nothing.
    let least = (0..x.len()).any(|j| gone[j] && at[j] != 0. && free(p, j));
    if least && !holds(p, s, &at) && !holds(p, s, x) {
        return false;
    }
    let linear = || {
        let gone = |op: &Step| matches!(op, Step::Column(j) if gone[*j]);
        let mut rows = p.rows.iter();
        rows.all(|r| r.affine.is_some() || !r.folded.iter().any(gone))
    };
    if s.kind == "mcp" {
        certificate::solved(p, &at)
            && (complementarity::regular(&q, &at, s.line) || what == Determined::Others && linear())
    } else {
        square::solved(p, &at).unwrap_or(false)
            && (newton::regular(&q, equations(p), &at, s.line)
                || what == Determined::Others && linear())
    }
}

/// The solution at a point. No way to it spares the check that its values
/// are more than nothing.
fn answer(
    p: &Problem,
    s: &Solve,
    start: &[f64],
    x: Vec<f64>,
    first: &Solution,
    steps: i32,
) -> Option<Solution> {
    if !accepted(p, s, &x) || empty(p, s, start, &x) {
        return None;
    }
    answer_checked(p, s, x, first, steps)
}

/// Build the solution after the caller has already verified `accepted` and `!empty`.
fn answer_checked(
    p: &Problem,
    s: &Solve,
    x: Vec<f64>,
    first: &Solution,
    steps: i32,
) -> Option<Solution> {
    let steps = first.iterations.saturating_add(steps);
    let mut found = if s.kind == "mcp" {
        mcp::finish(p, s, x, 1, steps).ok()?
    } else {
        newton::root_of_system(p, super::between::Between::plain(x), steps)
    };
    if !matches!(s.kind.as_str(), "mcp" | "cns") {
        let (row, price) = constant_objective(p)?;
        found.objective = found.primal.first().copied();
        let mut system = System::new(p, s).ok()?;
        system.fixed_objective(p, s, &mut found, row, price).ok()?;
    }
    found.solver.clone_from(&first.solver);
    found.message = if first.solve_status == 1 {
        first.message.clone()
    } else {
        newton::message(steps)
    };
    matches!(found.model_status, 1 | 2 | 16).then_some(found)
}

/// The equations that a point must meet: those of the columns between
/// their bounds.
fn binding<'a>(p: &'a Problem, s: &Solve, x: &'a [f64]) -> Vec<&'a Row> {
    if s.kind == "mcp" {
        complementarity::binding(p, x).collect()
    } else {
        equations(p).collect()
    }
}

/// The size of the terms of a row that can change, and its misfit.
fn size(p: &Problem, r: &Row, x: &[f64]) -> Option<(f64, f64)> {
    let at = r.evaluate(x)?;
    let terms = at.gradient.iter().filter(|(j, _)| free(p, **j));
    let size: f64 = terms.map(|(&j, g)| (g * x[j]).abs()).sum();
    Some((size, r.accurate(x, &at).abs()))
}

/// Only the size of the terms of a row that can change (avoids `accurate` when
/// the misfit is unused, e.g. at `start`).
fn term_size(p: &Problem, r: &Row, x: &[f64]) -> Option<f64> {
    let at = r.evaluate(x)?;
    let terms = at.gradient.iter().filter(|(j, _)| free(p, **j));
    Some(terms.map(|(&j, g)| (g * x[j]).abs()).sum())
}

/// Whether every equation holds well for the size of its own terms.
fn holds(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    let mut rows = binding(p, s, x).into_iter();
    rows.all(|r| size(p, r, x).is_some_and(|(now, misfit)| misfit <= 1e-6 * now))
}

/// Whether every equation holds well for the size of its own terms, and no
/// group of values is 0 as a whole, unless it has to be. Such a point is
/// right at any level, as below a cap on a price. An unused tax may be 0,
/// or a trace of it. The price of a good that nobody makes stands only in
/// rows that are 0 = 0, and says nothing about the level of the others.
fn firm(p: &Problem, s: &Solve, open: &Open, x: &[f64], factors: &[f64]) -> bool {
    let trace = |v: f64| v.abs() < 1e-13;
    let mut counts = vec![false; x.len()];
    for at in binding(p, s, x).into_iter().filter_map(|r| r.evaluate(x)) {
        for (&j, g) in at.gradient.iter() {
            counts[j] |= !trace(x[j]) && !trace(g * x[j]);
        }
    }
    let level = |k: usize| {
        let group = |j: usize| open.parts[j].iter().any(|&(l, _)| l == k);
        let group: Vec<_> = (0..x.len()).map(group).collect();
        (0..x.len()).any(|j| group[j] && counts[j]) || zero(p, s, open, x, &group, Determined::All)
    };
    // Prices far below their least value are no solution at a level that may
    // be chosen: with the level they would come back to it.
    let short = |j: usize| {
        let v = &p.cols[j];
        let bound = if v.lo > 0. { v.lo } else { v.up.min(0.) };
        bound != 0. && x[j] / bound < 0.5 && x[j] * factors[j] / bound >= 0.5
    };
    let zero = |(&v, c): (&f64, &Column)| {
        let none = trace(v) && c.lo <= 0. && c.up >= 0.;
        if none { 0. } else { v }
    };
    let rounded: Vec<_> = x.iter().zip(&p.cols).map(zero).collect();
    !(0..x.len()).any(short)
        && (0..open.count).all(level)
        && (holds(p, s, x) || accepted(p, s, &rounded) && holds(p, s, &rounded))
}

/// Whether an equation misses by about the size of its own terms, and only
/// passes the check because these are far smaller than at the start. The
/// savings of a collapsed economy can miss in a linear row alone. A power
/// of 0 can have no slope to size its terms with. With `zeros` these rows
/// say nothing if they hold, and neither does a linear row whose terms are
/// all 0: what is left of it is rounded data. An `=e=` row counts also
/// where its column is at a bound, if it seems to hold.
fn shrunk(p: &Problem, s: &Solve, start: &[f64], x: &[f64], zeros: bool) -> bool {
    let seems = |r: &&Row| {
        s.kind == "mcp"
            && r.pair.is_some_and(|j| free(p, j))
            && r.residual(x).is_ok_and(|f| f != 0. && f.abs() <= 1e-6)
    };
    let mut rows = binding(p, s, x)
        .into_iter()
        .chain(equations(p).filter(seems));
    rows.any(|r| {
        let Some((now, misfit)) = size(p, r, x) else {
            return !zeros || r.residual(x).is_ok_and(|f| f != 0.);
        };
        misfit > 1e-3 * now
            && !(zeros && now == 0. && r.affine.is_some())
            && term_size(p, r, start).is_some_and(|then| now.max(misfit) * FALL < then)
    })
}

/// Whether the smallest values stand for 0, and the equations hold there.
/// Beside the other values they may also have to be the only ones.
fn nothing(p: &Problem, s: &Solve, start: &[f64], x: &[f64], only: bool) -> bool {
    let small = |least: f64| {
        let each = x.iter().zip(&p.cols);
        let zero = |(y, v): (&f64, &Column)| y.abs() < least && v.lo <= 0. && v.up >= 0.;
        each.filter(|&pair| zero(pair)).count()
    };
    let mcp = s.kind == "mcp";
    // Far above the level of the start, rounding is more than the check
    // allows. There no row may get worse. An accepted solution can be such a
    // point too, if only the exact one beside it meets the equations.
    let meets_x = meets(p, s, x);
    let far = !meets_x;
    let no_worse = |at: &[f64]| {
        p.rows.iter().all(|r| {
            let miss = |x: &[f64]| r.residual(x).map_or(f64::INFINITY, f64::abs);
            miss(at) <= miss(x).max(1e-6)
        })
    };
    let holds = |at: &[f64]| {
        let ok = if meets_x && !mcp && at.len() == p.cols.len() {
            square::solved_from(p, x, at).unwrap_or(false)
        } else {
            meets(p, s, at)
        };
        ok || far && no_worse(at)
    };
    let mut sizes = vec![1e-4, 1e-6, 1e-8, 1e-10, 1e-13];
    sizes.dedup_by_key(|least| small(*least));
    sizes.iter().any(|&least| {
        let mut at = x.to_vec();
        let mut rest = p.clone();
        for (y, v) in at.iter_mut().zip(&mut rest.cols) {
            if y.abs() < least && v.lo <= 0. && v.up >= 0. {
                *y = 0.;
            } else {
                (v.lo, v.up) = (*y, *y);
            }
        }
        if shrunk(p, s, start, &at, true) {
            false
        } else {
            holds(&at)
                && (!only
                    || if mcp {
                        complementarity::regular(&rest, &at, s.line)
                    } else {
                        newton::regular(&rest, equations(p), &at, s.line)
                    })
        }
    })
}

/// Whether a point only passes the check because its values are too small
/// for it, and 0 is not what they stand for.
fn empty(p: &Problem, s: &Solve, start: &[f64], x: &[f64]) -> bool {
    shrunk(p, s, start, x, false) && !nothing(p, s, start, x, true)
}

/// A linear row as the difference of two sums that are positive at the start.
fn split(a: &Affine, start: &[f64]) -> Vec<Step> {
    let size = |j: usize| if start[j] < 0. { -1. } else { 1. };
    let terms = a.terms.iter().filter(|(_, g)| **g != 0.);
    let mut parts: Vec<_> = terms
        .map(|(&j, &g)| (g * size(j) > 0., g, Some(j)))
        .collect();
    if a.constant != 0. {
        parts.push((a.constant > 0., a.constant, None));
    }
    let mut all = Vec::new();
    for side in [true, false] {
        let from = all.len();
        for &(_, g, j) in parts.iter().filter(|(left, ..)| *left == side) {
            let first = all.len() == from;
            all.push(Step::Number(if side { g } else { -g }));
            if let Some(j) = j {
                all.extend([Step::Column(j), Step::Binary(Op::Mul)]);
            }
            if !first {
                all.push(Step::Binary(Op::Add));
            }
        }
        if all.len() == from {
            all.push(Step::Number(0.));
        }
    }
    all.push(Step::Binary(Op::Sub));
    all
}

/// The logarithm of both sides of an equation in place of the sides.
fn sides(ops: &[Step]) -> Option<Vec<Step>> {
    let (Step::Binary(Op::Sub), all) = ops.split_last()? else {
        return None;
    };
    // The right side is the shortest end that leaves one value.
    let mut open = 1;
    let from = (0..all.len()).rev().find(|&i| {
        open = open + all[i].arity() - 1;
        open == 0
    })?;
    let (left, right) = all.split_at(from);
    let log = [Step::Function("log")];
    Some([left, &log, right, &log, &[Step::Binary(Op::Sub)]].concat())
}

/// The root from the start in logarithms, of the free columns and, where
/// both are positive, of the sides of the equations. No step can reach 0
/// there, and products are linear. All rows count as equations.
pub(super) fn logarithmic(p: &Problem, s: &Solve, start: &[f64]) -> Option<(Vec<f64>, i32)> {
    let mut q = p.clone();
    let mut from = start.to_vec();
    let inside = |j: usize| free(p, j) && start[j] != 0.;
    for (j, v) in q.cols.iter_mut().enumerate().filter(|(j, _)| inside(*j)) {
        from[j] = start[j].abs().ln();
        (v.lo, v.up) = (f64::NEG_INFINITY, f64::INFINITY);
        v.initial = from[j];
    }
    let sizes = |ops: &[Step]| {
        let each = ops.iter().flat_map(|&op| match op {
            Step::Column(j) if inside(j) => {
                let sign = (start[j] < 0.).then_some(Step::Neg);
                [Some(op), Some(Step::Function("exp")), sign]
            }
            _ => [Some(op), None, None],
        });
        each.flatten().collect::<Vec<_>>()
    };
    q.rows
        .retain(|r| r.pair.is_none_or(|j| free(p, j)) && matches!(r.sense, "e" | "n"));
    for r in &mut q.rows {
        let ops = r.affine.as_ref().map(|a| split(a, start));
        r.folded = sizes(ops.as_ref().unwrap_or(&r.folded));
        r.expression.clone_from(&r.folded);
        r.affine = None;
        if let Some(ops) = sides(&r.folded) {
            let other = Row {
                expression: ops.clone(),
                folded: ops,
                ..r.clone()
            };
            if other.evaluate(&from).is_some() {
                *r = other;
            }
        }
    }
    let (mut y, steps) = newton::exact_root(&q, &q.rows, s.line, from)?;
    for (j, v) in y.iter_mut().enumerate().filter(|(j, _)| inside(*j)) {
        *v = v
            .exp()
            .copysign(start[j])
            .max(p.cols[j].lo)
            .min(p.cols[j].up);
    }
    Some((y, steps))
}

/// Whether a point with small values is only rounded: the exact solution
/// beside it has values of the same size. From a collapsed economy the
/// steps lead to 0 or far away. So this decides without a count, for one
/// region of many as for a whole model, and spares a solution the search.
fn beside(p: &Problem, s: &Solve, until: Deadline, start: &[f64], x: &[f64]) -> bool {
    root(p, s, until, x.to_vec()).is_some_and(|(y, _)| {
        let near = |(x, y): (&f64, &f64)| {
            let ratio = y / x;
            x == y || (0.5..=2.).contains(&ratio)
        };
        let fell = |j: usize| x[j].abs() * 10. < start[j].abs();
        let mut pairs = x.iter().zip(&y).enumerate();
        pairs.all(|(j, pair)| !fell(j) || near(pair))
            && accepted(p, s, &y)
            && !shrunk(p, s, start, &y, false)
    })
}

/// A solution away from 0, where the search ended at values that are too
/// small for the check. Without one, no verdict, unless 0 is a solution.
///
/// Another solution must also have kept its `level`, if one is open.
fn away(
    p: &Problem,
    s: &Solve,
    first: Solution,
    start: &[f64],
    level: &dyn Fn(&[f64]) -> bool,
    (search, until): (Search, Deadline),
) -> Solution {
    let x = &first.primal;
    let is_shrunk = shrunk(p, s, start, x, false);
    if solved(&first) && !is_shrunk {
        return first;
    }
    if solved(&first) && beside(p, s, until, start, x) {
        return first;
    }
    let shrunk = is_shrunk && !nothing(p, s, start, x, true);
    if solved(&first) && !shrunk {
        return first;
    }
    let good = |y: &[f64]| {
        accepted(p, s, y)
            && !empty(p, s, start, y)
            && level(y)
            && (shrunk || !bent(p, s, &first, y))
    };
    let better = |y: Vec<f64>, steps| {
        let (y, more) = if good(&y) {
            (y, 0)
        } else {
            root(p, s, until, y).filter(|(y, _)| good(y))?
        };
        answer_checked(p, s, y, &first, steps + more)
    };
    let logs = || {
        let (y, steps) = logarithmic(&*until.limited(p)?, s, start)?;
        better(y, steps)
    };
    let second = |least: &f64| {
        let mut q = p.clone();
        for (j, v) in q.cols.iter_mut().enumerate() {
            let bound = start[j] * least;
            if !free(p, j) || x[j].abs() * FALL >= start[j].abs() {
                continue;
            }
            if bound > 0. {
                v.lo = v.lo.max(bound);
            } else {
                v.up = v.up.min(bound);
            }
        }
        let found = search(&q)?;
        (found.primal.len() == x.len()).then(|| better(found.primal, found.iterations))?
    };
    if let Some(found) = better(start.to_vec(), 0).or_else(logs) {
        return found;
    }
    // The point is at a level like that of the start, but no solution.
    if !shrunk {
        return first;
    }
    // The exact solution near the point, if its small values were only wrong.
    let sign = |y: &[f64]| (0..y.len()).all(|j| y[j] * start[j] >= 0. || x[j] * start[j] < 0.);
    let near = || {
        let (y, steps) = root(p, s, until, x.clone())?;
        (sign(&y) && good(&y)).then(|| answer(p, s, start, y, &first, steps))?
    };
    if let Some(found) = near().or_else(|| LEAST.iter().find_map(second)) {
        return found;
    }
    if solved(&first) && nothing(p, s, start, x, false) {
        return first;
    }
    withheld(first, SMALL)
}

/// Whether an `=e=` row does not hold because its column is at a bound,
/// other than in the first solution. Such a point can be meant, but
/// nothing here says so.
fn bent(p: &Problem, s: &Solve, first: &Solution, x: &[f64]) -> bool {
    s.kind == "mcp"
        && equations(p).any(|r| {
            let open = |x: &[f64]| r.residual(x).is_ok_and(|f| f.abs() > 1e-6);
            let known = || solved(first) && open(&first.primal);
            r.pair.is_some_and(|j| free(p, j)) && open(x) && !known()
        })
}

/// No verdict, or the one that was none before, and what to do.
fn withheld(first: Solution, message: &str) -> Solution {
    let (model_status, solve_status) = if solved(&first) {
        (7, 4)
    } else {
        (first.model_status, first.solve_status)
    };
    Solution {
        model_status,
        solve_status,
        message: message.into(),
        ..first
    }
}

fn solved(first: &Solution) -> bool {
    matches!((first.model_status, first.solve_status), (1 | 2 | 16, 1))
}

/// Whether a point passes the absolute check, however rough it is.
fn meets(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    x.len() == p.cols.len()
        && if s.kind == "mcp" {
            certificate::solved(p, x)
        } else {
            square::solved(p, x).unwrap_or(false)
        }
}

type Search<'a> = &'a dyn Fn(&Problem) -> Option<Solution>;

/// The same answer at the level of the start, if the equations leave the
/// level open and the search ended near 0. Without a solution there, no
/// verdict.
///
/// If the user has named the solver, `search` is that solver again. Where it
/// found none, the exact solution beside its point or the start counts, but
/// `auglag` is no solver for equations: its point has to meet them, or to
/// have fallen far below the start. Otherwise it stays undecided.
pub(crate) fn settled(
    p: &Problem,
    s: &Solve,
    first: Solution,
    named: bool,
    (search, until): (Search, Deadline),
) -> Solution {
    let refusable = named && solved(&first);
    let fell = |(x, v): (&f64, &Column)| {
        let start = v.initial.max(v.lo).min(v.up);
        v.lo < v.up && start != 0. && (x.abs() * FALL < start.abs() || x * start < 0.)
    };
    if named && !solved(&first) && first.solver == "auglag" {
        let x = &first.primal;
        if !meets(p, s, x) && !x.iter().zip(&p.cols).any(fell) {
            return first;
        }
    }
    let mut found = checked(p, s, first, search, until);
    if refusable && !solved(&found) {
        found.message += " The default solver would search further.";
    }
    found
}

fn checked(p: &Problem, s: &Solve, first: Solution, search: Search, until: Deadline) -> Solution {
    let kind = s.kind.as_str();
    let square = matches!(kind, "mcp" | "cns") || constant_objective(p).is_some();
    // A search that ends there without a verdict has missed the solution.
    let missed = matches!(
        (first.model_status, first.solve_status),
        (6 | 7 | 12, 1 | 4)
    );
    if !(solved(&first) || missed)
        || !square
        || first.primal.len() != p.cols.len()
        || !opengams_native::precise::available()
    {
        return first;
    }
    let x = &first.primal;
    let begin = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
    let start: Vec<_> = begin.collect();
    // Nearly every solution stays near its start, and needs no more.
    let left = |j: usize| {
        free(p, j) && start[j] != 0. && (x[j].abs() * FALL < start[j].abs() || x[j] * start[j] < 0.)
    };
    if solved(&first) && !(0..x.len()).any(left) {
        return first;
    }
    // The same with fewer columns, for what the equations say of the levels.
    let plain = without_zeros(p, &start);
    let Some(open) = open(&plain, &start) else {
        return away(p, s, first, &start, &|_| true, (search, until));
    };
    let shift = open.shift(p, &start, x);
    let kept_level = |y: &[f64]| open.kept(p, &start, y);
    if !shift.fallen && solved(&first) {
        return away(p, s, first, &start, &kept_level, (search, until));
    }
    let gone: Vec<_> = (0..x.len())
        .map(|j| shift.factors[j] > FALL || x[j].abs() <= NOTHING && !open.parts[j].is_empty())
        .collect();
    // The others must have kept their level where some values are 0.
    let level = |y: &[f64], without: &[bool]| {
        let (mut from, mut at) = (start.clone(), y.to_vec());
        for j in (0..y.len()).filter(|&j| without.get(j) == Some(&true)) {
            (from[j], at[j]) = (0., 0.);
        }
        open.kept(p, &from, &at)
    };
    let kept = solved(&first) && gone.contains(&true) && level(x, &gone);
    if kept && zero(&plain, s, &open, x, &gone, Determined::All) {
        return first;
    }
    let scaled = |logs: &[f64]| -> Vec<f64> {
        let each = (0..x.len()).map(|j| {
            if open.parts[j].is_empty() || kind == "mcp" && held(p, x, j) {
                return x[j];
            }
            let size = x[j].abs() * shift.factors[j] * open.moved(logs, j).exp();
            if start[j] == 0. {
                size.copysign(x[j])
            } else {
                size.copysign(start[j])
            }
        });
        each.collect()
    };
    let within = |y: Vec<f64>| -> Vec<f64> {
        let each = y.iter().zip(&p.cols);
        each.map(|(y, v)| y.max(v.lo).min(v.up)).collect()
    };
    // A cap on one price holds the level of the others as well.
    let level_of = open.within(p, &scaled(&vec![0.; open.count]));
    let scaled = within(scaled(&level_of));
    // A price at its floor holds the level, and the checks count there.
    // Then no other column may go to a bound.
    let floor = (0..x.len()).any(|j| !open.parts[j].is_empty() && held(p, x, j));
    let edge = |y: &[f64], j: usize| {
        let v = &p.cols[j];
        let near = |b: f64| b.is_finite() && (y[j] - b).abs() <= 1e-9 * b.abs().max(1.);
        near(v.lo) || near(v.up)
    };
    let corner = |y: &[f64]| (0..x.len()).any(|j| free(p, j) && edge(y, j) && !edge(x, j));
    let any = |strict: bool| {
        let passes = |y: &[f64]| {
            accepted(p, s, y)
                && !empty(p, s, &start, y)
                && !(floor && corner(y))
                && !(strict && bent(p, s, &first, y))
        };
        let good = |y: &[f64]| passes(y) && level(y, &[]);
        // With one value of every group held, no step can lead along the level.
        let attempt = |from: &[f64]| {
            let (y, steps) = root(&open.pinned(p, from), s, until, from.to_vec())?;
            good(&y).then_some((y, steps))
        };

        good(&scaled)
            .then(|| (scaled.clone(), 0))
            .or_else(|| {
                // One group may be 0 in every solution, and another only fallen.
                (0..open.count.min(GROUPS)).find_map(|k| {
                    let group = |j: usize| open.parts[j].iter().any(|&(l, _)| l == k);
                    let group: Vec<_> = (0..x.len()).map(group).collect();
                    let mut y = scaled.clone();
                    for j in (0..x.len()).filter(|&j| group[j]) {
                        y[j] = 0f64.max(p.cols[j].lo).min(p.cols[j].up);
                    }
                    let fits = |y: &[f64]| {
                        passes(y)
                            && level(y, &group)
                            && zero(&plain, s, &open, y, &group, Determined::All)
                    };
                    if fits(&y) {
                        return Some((y, 0));
                    }
                    root(p, s, until, y).filter(|(y, _)| fits(y))
                })
            })
            .or_else(|| attempt(&scaled))
            .or_else(|| attempt(&start))
            .or_else(|| {
                let (y, steps) = logarithmic(&*until.limited(&open.pinned(p, &start))?, s, &start)?;
                if good(&y) {
                    return Some((y, steps));
                }
                root(p, s, until, y).filter(|(y, _)| good(y))
            })
            .or_else(|| root(p, s, until, scaled.clone()).filter(|(y, _)| good(y)))
            .or_else(|| root(p, s, until, start.clone()).filter(|(y, _)| good(y)))
    };
    let found = any(true).or_else(|| solved(&first).then(|| any(false))?);
    if let Some((y, steps)) = found
        && let Some(better) = answer(p, s, &start, y, &first, steps)
    {
        return better;
    }
    // Far below the start any point passes the check at a floor of 1e-6, so
    // the equations have to hold for the size of their own terms.
    let hollow = solved(&first) && shift.fallen && !holds(p, s, x);
    if floor && !hollow {
        return first;
    }
    // The solution may be right beside, and the search only rough.
    if floor
        && let Some((y, steps)) = root(p, s, until, x.clone()).filter(|(y, _)| holds(p, s, y))
        && let Some(better) = answer(p, s, &start, y, &first, steps)
    {
        return better;
    }
    if kept && zero(&plain, s, &open, x, &gone, Determined::Others) {
        return first;
    }
    if !shift.fallen {
        return away(p, s, first, &start, &kept_level, (search, until));
    }
    if solved(&first) && !shift.below && firm(&plain, s, &open, x, &shift.factors) {
        return first;
    }
    let least = |j: usize| gone[j] && free(p, j) && (p.cols[j].lo > 0. || p.cols[j].up < 0.);
    let message = if hollow && (0..x.len()).any(least) {
        FLOOR
    } else {
        OPEN
    };
    withheld(first, message)
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};
    use serde_json::Value;

    fn solves(source: &str) -> Vec<Value> {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return Vec::new();
        }
        let options = Options {
            output: Output::Summary,
            ..Default::default()
        };
        let source = source.into();
        let out = run(&Job { source, options });
        out["solves"].as_array().cloned().unwrap_or_default()
    }

    fn values(source: &str) -> Vec<(i64, Vec<f64>)> {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return Vec::new();
        }
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let one = |s: &Value| {
            let x = s["primal"].as_array().unwrap().iter();
            let x = x.map(|v| v.as_f64().unwrap_or(0.)).collect();
            (s["model_status"].as_i64().unwrap(), x)
        };
        out["solves"].as_array().unwrap().iter().map(one).collect()
    }

    /// Two goods, bought with the income from endowments of 10 and 20 in
    /// shares of 0.3 and 0.7. The right price ratio is 6/7.
    const MARKETS: &str = "p1.l=1; p2.l=1; y.l=30;
        a.. 0.3*y =e= 10*p1; b.. 0.7*y =e= 20*p2; c.. y =e= 10*p1+20*p2;";

    #[test]
    fn all_searches_share_one_deadline() {
        let mut p = crate::generate::Problem::default();
        p.options.insert("reslim".into(), 40.);
        let until = |seconds| super::Deadline {
            started: crate::clock::Instant::now(),
            seconds,
        };
        let limit = |seconds: f64| Some(until(seconds).limited(&p)?.options["reslim"]);
        // One search takes a quarter of its limit, here at most what is left.
        assert_eq!(limit(40.), Some(40.));
        assert_eq!(limit(0.), None);
        let started = crate::clock::Instant::now();
        std::thread::sleep(std::time::Duration::from_millis(80));
        p.options.insert("reslim".into(), 0.1);
        let late = super::Deadline::new(&p, started);
        let left = late.limited(&p).map_or(0., |q| q.options["reslim"]);
        assert!(left < 0.0801, "{left}");
    }

    #[test]
    fn prices_without_a_numeraire_keep_the_level_of_the_start() {
        // From a start near 0 any point passes the check.
        for (declare, solve) in [
            ("variables p1,p2,y;", "model m/all/; solve m using cns;"),
            (
                "positive variables p1,p2,y;",
                "model m/a.p1,b.p2,c.y/; solve m using mcp;",
            ),
        ] {
            for (status, x) in values(&format!("{declare} equations a,b,c; {MARKETS} {solve}")) {
                assert!(matches!(status, 1 | 16), "{status} {x:?}");
                assert!(x.iter().all(|&v| v > 0.1), "{x:?}");
            }
        }
    }

    #[test]
    fn prices_at_their_floors_do_not_hide_an_economy_without_a_solution() {
        // Income is a little too low or too high. Only 0 fits, and the floors
        // exclude it. IPOPT stops a little above a floor of 1e-7.
        for (share, right) in [
            ("0.9998", false),
            ("0.997", false),
            ("1.0002", false),
            ("1", true),
        ] {
            for floor in ["1e-7", "1e-6", "1e-4"] {
                let source = format!(
                    "variables p1,p2,y,z; equations a,b,c,o; p1.lo={floor}; p2.lo={floor};
                     a.. 0.3*y =e= 10*p1; b.. 0.7*y =e= 20*p2;
                     c.. y =e= {share}*(10*p1+20*p2); o.. z =e= 1;
                     p1.l=1; p2.l=1; y.l=30; model m/a,b,c/; solve m using cns;
                     p1.l=1; p2.l=1; y.l=30; model n/a,b,c,o/; solve n using nlp min z;
                     p1.l=1; p2.l=1; y.l=30; model q/a.p1,b.p2,c.y/; solve q using mcp;"
                );
                for solve in solves(&source) {
                    // With too much income an MCP can have excess supply at
                    // a price on its floor.
                    if share == "1.0002" && solve["problem_type"] == "MCP" {
                        continue;
                    }
                    let solved = matches!(solve["model_status_code"].as_i64(), Some(1 | 2 | 16));
                    assert_eq!(solved, right, "{share} {floor}: {solve}");
                }
            }
        }
    }

    #[test]
    fn a_leak_in_the_accounts_is_named() {
        // Demand for one good is all of the income but 0.1 %.
        let source = "variables P0,X0,L0,K0,P1,X1,L1,K1,W,R,Y,z;
            equations qx0,ql0,qk0,qp0,qx1,ql1,qk1,qp1,qw,qr,qy,o;
            P0.lo=1e-7; P1.lo=1e-7; W.lo=1e-7; R.lo=1e-7; X0.lo=0; X1.lo=0; L0.lo=0; L1.lo=0; K0.lo=0;
            K1.lo=0; Y.lo=0; P0.l=1; P1.l=1; W.l=1; R.l=1; X0.l=10; X1.l=10; L0.l=5; L1.l=5; K0.l=5; K1.l=5;
            Y.l=20;
            qx0.. X0 =e= 2*L0**0.3*K0**0.7; ql0.. W*L0 =e= 0.3*P0*X0; qk0.. R*K0 =e= 0.7*P0*X0;
            qx1.. X1 =e= 2*L1**0.6*K1**0.4; ql1.. W*L1 =e= 0.6*P1*X1; qk1.. R*K1 =e= 0.4*P1*X1;
            qp0.. P0*X0 =e= 0.5*Y; qp1.. P1*X1 =e= 0.5*Y;
            qw.. L0+L1 =e= 10; qr.. K0+K1 =e= 10; qy.. Y*1.001 =e= 10*W+10*R; o.. z =e= 1;
            model m/all/; solve m using nlp min z;";
        for solve in solves(source) {
            assert_eq!(solve["model_status_code"], 7, "{solve}");
            let message = solve["message"].as_str().unwrap();
            assert!(message.contains("accounts balance"), "{message}");
        }
    }

    #[test]
    fn a_price_at_its_floor_is_no_reason_for_a_quantity_at_its_floor() {
        // The search ends with p3 at its floor. Another solution of the
        // model has x2 at its floor, where an equation does not hold.
        let source = "variables p0,p1,p2,p3,x0,x1,x2,x3,oo; equations q_x0,q_x1,q_x2,q_x3,q_p0,q_p1,q_p2,q_p3;
            q_x0.. x0 =e= 0.39798821740215007; q_x1.. p1 =e=
            0.6731632677114952*p0**0.28799223946337704*p1**0.14995995206176327*p2**0.4462334239891027*p3**0.11581438448575691;
            q_x2.. p2 =e=
            0.8557461723529542*p0**0.45666583352014717*p1**0.15216343403705646*p2**0.20087504070200138*p3**0.19029569174079503;
            q_x3.. p3 =e=
            0.5668142591155494*p0**0.24431568146366242*p1**0.1363613333912604*p2**0.20073254838099058*p3**0.4185904367640866;
            q_p0.. p0*x0 =e=
            0.09784389451253006*p0*x0+0.28799223946337704*p1*x1+0.45666583352014717*p2*x2+0.24431568146366242*p3*x3;
            q_p1.. p1*x1 =e=
            0.3071116786807727*p0*x0+0.14995995206176327*p1*x1+0.15216343403705646*p2*x2+0.1363613333912604*p3*x3;
            q_p2.. p2*x2 =e=
            0.18442828817244056*p0*x0+0.4462334239891027*p1*x1+0.20087504070200138*p2*x2+0.20073254838099058*p3*x3;
            q_p3.. p3*x3 =e=
            0.4106161386342567*p0*x0+0.11581438448575691*p1*x1+0.19029569174079503*p2*x2+0.4185904367640866*p3*x3;
            p0.lo=1e-6; p1.lo=1e-6; p2.lo=1e-6; p3.lo=1e-6; x0.lo=1e-6; x1.lo=1e-6; x2.lo=1e-6;
            x3.lo=1e-6;p0.l=0.22445497048331722; p1.l=0.021236417164090127; p2.l=0.3577859394308454;
            p3.l=0.2942541810500098; x0.l=0.14880502696375172; x1.l=0.061929067148314455;
            x2.l=0.013426392328941873; x3.l=1.8783873171087875; model
            m/q_x0.x0,q_x1.x1,q_x2.x2,q_x3.x3,q_p0.p0,q_p1.p1,q_p2.p2,q_p3.p3/; option reslim=8;
            solve m using mcp;";
        for (status, x) in values(source) {
            assert_eq!(status, 1, "{x:?}");
            assert!((x[6] - 0.7712992734559).abs() < 1e-6, "{x:?}");
        }
    }

    #[test]
    fn a_fixed_price_index_is_solved_from_a_far_start() {
        // No level is open, and Newton's method needs the logarithms.
        let rows = "a0.. x0 =e= l0**0.57*k0**0.43; a1.. x1 =e= l1**0.65*k1**0.35;
            b0.. w*l0 =e= 0.57*p0*x0; b1.. w*l1 =e= 0.65*p1*x1;
            c0.. r*k0 =e= 0.43*p0*x0; c1.. r*k1 =e= 0.35*p1*x1;
            d0.. p0*x0 =e= 0.68*y; d1.. p1*x1 =e= 0.32*y;
            e.. k0+k1 =e= 40; f.. y =e= w*10+r*40; g.. p0+p1 =e= 2;
            w.l=0.062; r.l=0.0087; y.l=3.4; p0.l=0.095; p1.l=0.053; x0.l=1.2;
            x1.l=1; l0.l=1.3; l1.l=0.35; k0.l=0.87; k1.l=0.55;";
        let names = "variables w,r,y,p0,p1,x0,x1,l0,l1,k0,k1";
        let model = "equations a0,a1,b0,b1,c0,c1,d0,d1,e,f,g";
        let dummy = format!(
            "{names},dummy; {model},obj; obj.. dummy =e= 0; {rows}
             model m/all/; solve m using nlp min dummy;"
        );
        let plain = format!("{names}; {model}; {rows} model m/all/; solve m using cns;");
        // An unused tax is no level that could be held.
        let taxed = format!(
            "{names},t,z; {model},h; h.. t =e= 0.1*y*z; z.fx=0; t.l=1; {rows}
             model m/all/; solve m using cns;"
        );
        for (source, right) in [(dummy, 2), (plain, 16), (taxed, 16)] {
            for (status, x) in values(&source) {
                assert_eq!(status, right, "{x:?}");
            }
        }
    }

    #[test]
    fn a_price_of_a_good_that_nobody_makes_confirms_no_collapse() {
        // Wages, incomes and the other prices were 0, this one 1.6e10.
        let source = "
            set s/s1,s2,s3,s4,s5/;
            parameter a(s)/s1 0.7194453711499529, s2 0.7141178038308498, s3 0.6687308332278583, s4 0.47109939235973924, s5 0.7130273815425552/,b(s)/s1 1.7459198941886336e-09, s2 0.218427367205554, s3 0.30651876322701743, s4 0.24241337906530872, s5 0.23264048875619994/,g(s)/s1 0.9747550782684298, s2 2.5097507818026212, s3 1.6894080905221907, s4 2.03489708514841, s5 0.9654342139907824/;
            variables P(s),X(s),LD(s),KD(s),W,R,Y,dummy;
            equations prod(s),dl(s),dk(s),dem(s),ml,mk,inc,obj,cpi;
            prod(s).. X(s)=e=g(s)*LD(s)**a(s)*KD(s)**(1-a(s));
            dl(s).. W*LD(s)=e=a(s)*P(s)*X(s);
            dk(s).. R*KD(s)=e=(1-a(s))*P(s)*X(s);
            dem(s).. P(s)*X(s)=e=b(s)*Y;
            ml.. sum(s,LD(s))=e=148088.38003007605;
            mk.. sum(s,KD(s))=e=203890.67614464267;
            inc.. Y=e=W*148088.38003007605+R*203890.67614464267;
            obj.. dummy=e=0;
            cpi.. sum(s,b(s)*P(s))=e=863347600.8720975;
            P.lo(s)=0;P.l('s1')=257203304.7787117;
            P.l('s2')=974343896.4415884;
            P.l('s3')=20600337515.83408;
            P.l('s4')=1783480073.206438;
            P.l('s5')=1293709516.9576707;
            X.lo(s)=0;X.l('s1')=7.622912577145222e-05;
            X.l('s2')=7663.06209406105;
            X.l('s3')=2540085.6564775775;
            X.l('s4')=518122.761281405;
            X.l('s5')=6739.447696473664;
            LD.lo(s)=0;LD.l('s1')=0.0005514814203934413;
            LD.l('s2')=149098.83984025082;
            LD.l('s3')=753471.5325308576;
            LD.l('s4')=5921.064713704928;
            LD.l('s5')=10773.173609946125;
            KD.lo(s)=0;KD.l('s1')=3.3156045095568175e-05;
            KD.l('s2')=65320.345772418696;
            KD.l('s3')=1017719.8974272796;
            KD.l('s4')=359033.78964277526;
            KD.l('s5')=3266.751600096294;
            W.lo=0;W.l=418912859.72769994;
            R.lo=0;R.l=22813370.54620635;
            Y.lo=0;Y.l=23009736579199.586;
            model m/prod.X,dem.P,dl.LD,dk.KD,mk.R,inc.Y,ml.W/;
            solve m using mcp;";
        for (status, x) in values(source) {
            assert!(
                status != 1 || x.iter().filter(|&&v| v > 0.).count() > 20,
                "{x:?}"
            );
        }
    }

    #[test]
    fn a_minimum_wage_keeps_its_unemployment() {
        // The labour market stays open, as the wage is at its floor.
        let source = "variables w,l,y; equations foc,pr,mk; foc.. w*l =e= 0.5*y;
            pr.. y =e= 0.6324555320336758*l**0.5; mk.. 0.06 =e= l;
            w.lo=2; w.l=2; l.l=0.0025; y.l=0.01;
            model m/foc.l,pr.y,mk.w/; solve m using mcp;";
        for (status, x) in values(source) {
            assert_eq!(status, 1, "{x:?}");
            assert!(x.iter().any(|l| (l - 0.025).abs() < 1e-6), "{x:?}");
        }
    }

    #[test]
    fn one_collapsed_region_of_many_is_found() {
        // Regions with a steady state each, tied by the output of the world.
        // The first one starts far too small, and 0 is a steady state too.
        // With a bound of 0 only its linear row shows that it is not there.
        for (kind, pairs, bounds) in [
            ("mcp", "m/world.w,make.y,save.k/", ""),
            ("mcp", "m/world.w,make.y,save.k/", "y.lo(r)=0; k.lo(r)=0;"),
            ("cns", "m/world,make,save/", ""),
            ("cns", "m/world,make,save/", "y.lo(r)=1e-12; k.lo(r)=1e-12;"),
        ] {
            let source = format!(
                "set r/1*40/; variables w,y(r),k(r); equations world,make(r),save(r);
                 world.. w =e= sum(r, y(r)); make(r).. y(r) =e= k(r)**0.4*100**0.6*(w/7368.063)**0.1;
                 save(r).. 0.2*y(r) =e= 0.08*k(r); k.l(r)=460.504; y.l(r)=184.2016; w.l=7368.063;
                 {bounds} k.l('1')=0.46; y.l('1')=0.184; model {pairs}; solve m using {kind};
                 abort$(smin(r, k.l(r)) < 460 or m.solvestat<>1) 'collapsed', k.l;"
            );
            if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
                return;
            }
            let out = run(&Job {
                source,
                ..Default::default()
            });
            assert!(out["error"].is_null(), "{kind} {bounds}: {}", out["error"]);
        }
    }

    #[test]
    fn paths_that_are_given_do_not_hide_a_collapse() {
        let source = "set t/1*40/; variables k,y,a(t),b(t); equations e,g,p(t),q(t);
            e.. y =e= k**0.4*100**0.6*a('1'); g.. 0.2*y =e= 0.08*k; p(t).. a(t) =e= 1; q(t).. b(t)*b(t) =e= 4;
            k.l=0.46; y.l=0.184; a.l(t)=1; b.l(t)=2; model m/e.y,g.k,p.a,q.b/; solve m using mcp;
            abort$(abs(k.l-460.504)>0.001) 'collapsed', k.l;";
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert!(out["error"].is_null(), "{}", out["error"]);
    }

    #[test]
    fn traces_of_0_have_no_sign_that_could_change() {
        // Changes from a base year: no quantity changes, all prices alike.
        let source = "variables p0,q0,p1,q1; equations a,b,c,d;
            a.. q1+0.8*(p1-(0.44*p0+0.56*p1)) =n= 0; b.. q1-6e-15 =n= 0;
            c.. q0+0.8*(p0-(0.84*p0+0.16*p1)) =n= 0; d.. q0+6e-15 =n= 0;
            p0.l=0.012; q0.l=0.08; p1.l=-0.52; q1.l=-0.18;
            model m/a.q1,b.p1,c.q0,d.p0/; solve m using mcp;";
        for (status, x) in values(source) {
            assert_eq!(status, 1, "{x:?}");
        }
    }

    #[test]
    fn a_cap_on_a_price_keeps_the_level_that_it_allows() {
        // The start is 300 times above the cap, but every level below the
        // cap is right.
        let source = "positive variables p1,p2,y1,y2; equations a,b,c,d;
            a.. 100 =g= 0.6*y1/p1 + 0.3*y2/p1; b.. 50 =g= 0.4*y1/p2 + 0.7*y2/p2;
            c.. y1 =e= 100*p1; d.. y2 =e= 50*p2; p1.lo=1e-5; p2.lo=1e-5; p1.up=1;
            p1.l=300; p2.l=300; y1.l=30000; y2.l=15000;
            model m/a.p1,b.p2,c.y1,d.y2/; solve m using mcp;";
        // An unused tax is 0 = 0 at every level.
        let taxed = source
            .replace(
                "equations a,b,c,d;",
                "variables t,z; equations a,b,c,d,e; z.fx=0;",
            )
            .replace("model m/", "e.. t =e= 0.1*y1*z; model m/e.t,");
        // One that starts at 1 ties the prices to a number until it is 0.
        let started = taxed
            .replace(
                "variables t,z;",
                "variables t,g,z; equation f; t.l=1; g.l=7;",
            )
            .replace("model m/", "f.. g =e= t+0.3*t*p1; model m/f.g,");
        let all = [source, &taxed, &started].map(values);
        for (status, x) in all.into_iter().flatten() {
            assert_eq!(status, 1, "{x:?}");
            // The two prices are the smallest values above 0.
            let mut x: Vec<_> = x.into_iter().filter(|&v| v > 0.).collect();
            x.sort_by(f64::total_cmp);
            assert!((x[1] / x[0] - 8. / 3.).abs() < 1e-6, "{x:?}");
        }
    }

    #[test]
    fn a_cap_lowers_the_level_of_all_prices() {
        // At the level of the start p would be above its cap.
        let s = "variables d,p,w,x,l,y; equations o,a,b,c,e,f; o.. d =e= 0; a.. x =e= 2*l; b.. p*x =e= y;
                 c.. w*l =e= p*x; e.. y =e= w*50; f.. l =e= 50*w/w; p.up=3; p.l=2.9; w.l=30; x.l=90; l.l=55; y.l=1500;
                 model m/all/; solve m using nlp min d;
                 abort$(m.modelstat>2 or m.solvestat<>1 or abs(w.l/p.l-2)>1e-6 or p.l<0.1 or p.l>3) 'level', p.l, w.l;";
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: s.into(),
            ..Default::default()
        });
        assert!(out["error"].is_null(), "{}", out["error"]);
    }

    #[test]
    fn a_fixed_objective_variable_is_a_dummy_as_well() {
        // An exchange economy of two, without a numeraire. The objective
        // variable is fixed, defined by a row that is 0 = 0, or by none.
        for (dummy, rows) in [
            ("", "o.. z =e= 0*m0;"),
            ("z.fx=0;", "o.. z =e= 0*m0;"),
            ("z.fx=0;", "o.. m0 =e= m0;"),
        ] {
            let source = format!(
                "variables z,p0,p1,p2,m0,m1,a0,a1,a2,b0,b1,b2; equations o,i,j,c0,c1,c2,d0,d1,d2,k0,k1,k2;
                 {rows} i.. m0 =e= 1.89*p0+1.12*p1+1.32*p2; j.. m1 =e= 0.68*p0+0.78*p1+1.16*p2;
                 c0.. a0*p0 =e= 0.4*m0; c1.. a1*p1 =e= 0.35*m0; c2.. a2*p2 =e= 0.25*m0;
                 d0.. b0*p0 =e= 0.2*m1; d1.. b1*p1 =e= 0.3*m1; d2.. b2*p2 =e= 0.5*m1;
                 k0.. a0+b0 =e= 2.57; k1.. a1+b1 =e= 1.9; k2.. a2+b2 =e= 2.48;
                 p0.lo=0;p1.lo=0;p2.lo=0;m0.lo=0;m1.lo=0;a0.lo=0;a1.lo=0;a2.lo=0;b0.lo=0;b1.lo=0;b2.lo=0;
                 p0.l=1;p1.l=1;p2.l=1;m0.l=1;m1.l=1;a0.l=1;a1.l=1;a2.l=1;b0.l=1;b1.l=1;b2.l=1; {dummy}
                 model m/all/; solve m using nlp min z;
                 abort$(m.modelstat>2 or m.solvestat<>1 or p0.l<0.01 or abs(a0.l*p0.l/m0.l-0.4)>1e-4) 'collapsed', p0.l;"
            );
            if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
                return;
            }
            let out = run(&Job {
                source,
                ..Default::default()
            });
            assert!(out["error"].is_null(), "{dummy} {rows}: {}", out["error"]);
        }
    }

    #[test]
    fn a_rough_point_of_a_named_solver_is_corrected() {
        // A chain of tiny levels. The equations hold to 1e-6 far from it.
        for (kind, pairs, how) in [
            ("nlp", "/all/", "nlp min obj"),
            ("cns", "/all/", "cns"),
            ("mcp", "/o.obj,a.f,r.h/", "mcp"),
        ] {
            for solver in ["ipopt", "mcp"] {
                // IPOPT itself ends too early in the MCP, off by 7e-5.
                if matches!((kind, solver), ("nlp", "mcp") | ("mcp", "ipopt")) {
                    continue;
                }
                let source = format!(
                    "set i /1*15/; parameter g(i),b(i); g(i)=0.5+mod(ord(i)*7,11)/10;
                     b('1')=9e-9; loop(i, b(i+1)=b(i)*g(i)); variables f,h(i),obj; equations o,a,r(i);
                     o.. obj =e= 1; a.. f =e= b('1');
                     r(i).. h(i) =e= f$(ord(i)=1) + (g(i-1)*h(i-1)*(h(i-1)/b(i-1))**0.5)$(ord(i)>1);
                     h.lo(i)=1e-15; h.l(i)=b(i)*(1+0.3*power(-1,ord(i))); f.l=9e-9; model m {pairs};
                     option {kind}={solver}; solve m using {how};
                     abort$(m.solvestat<>1 or abs(h.l('15')/7.0614415872e-9-1)>1e-6) 'rough', h.l;"
                );
                if !opengams_native::nonlinear::available()
                    || !opengams_native::precise::available()
                {
                    return;
                }
                let out = run(&Job {
                    source,
                    ..Default::default()
                });
                assert!(out["error"].is_null(), "{kind} {solver}: {}", out["error"]);
            }
        }
    }

    #[test]
    fn a_cap_that_the_start_ignores_is_the_level() {
        // Capital is 16, or 0. The prices start 10,000 times above the cap.
        let source = "variables k,q,p1,p2,y1,y2; equations a,b,c,d,s1,s2;
            p1.lo=1e-5; p2.lo=1e-5; p1.up=1;
            a.. q*100 =g= 0.6*y1/p1+0.3*y2/p1; b.. q*50 =g= 0.4*y1/p2+0.7*y2/p2;
            c.. y1 =e= q*100*p1; d.. y2 =e= q*50*p2;
            s1.. 0.2*k**0.5 =e= 0.05*k; s2.. q =e= k**0.5;
            k.l=0.7*16; q.l=0.7*4; p1.l=10000; p2.l=10000; y1.l=4e6; y2.l=2e6;
            model m/a.p1,b.p2,c.y1,d.y2,s1.k,s2.q/; solve m using mcp;";
        for (status, x) in values(source) {
            assert_eq!(status, 1);
            assert!(x.iter().any(|v| (v - 16.).abs() < 1e-5), "{x:?}");
        }
    }

    #[test]
    fn prices_far_below_their_least_value_are_no_solution() {
        // Income leaks. In units this large the equations hold only near 0.
        let source = "positive variables p,q,w,r,x,z,y; equations m1,m2,f1,f2,z1,z2,i;
            p.lo=1e-6; q.lo=1e-6; w.lo=1e-6; r.lo=1e-6; p.l=2; q.l=2; w.l=2; r.l=2; x.l=1.7e9; z.l=5.4e9; y.l=2*(1.7e9+5.4e9);
            m1.. x*p =e= 1.7e9/(1.7e9+5.4e9)*y; m2.. z*q =e= 5.4e9/(1.7e9+5.4e9)*y;
            f1.. 0.3*1.7e9+0.6*5.4e9 =e= (0.3*x*w**0.3*r**0.7+0.6*z*w**0.6*r**0.4)/w;
            f2.. 1.25*(0.7*1.7e9+0.4*5.4e9) =e= (0.7*x*w**0.3*r**0.7+0.4*z*w**0.6*r**0.4)/r;
            z1.. p =e= w**0.3*r**0.7; z2.. q =e= w**0.6*r**0.4;
            i.. y*(1-1e-9) =e= w*(0.3*1.7e9+0.6*5.4e9)+r*1.25*(0.7*1.7e9+0.4*5.4e9);
            model test/all/;";
        let (p, solve) = crate::nonlinear::newton::tests::with_objective(source, "cns", "");
        let names: Vec<_> = p.cols.iter().map(|c| c.name.as_str()).collect();
        assert_eq!(names, ["x", "p", "y", "z", "q", "w", "r"]);
        // The guard on short prices in `firm`: a "solved" at this point is
        // taken back. Where a solver ends depends on the processor.
        let drifted = crate::results::Solution {
            model_status: 16,
            solve_status: 1,
            primal: vec![
                1987399231.4443865,
                4.045360472040786e-17,
                3.357779025332394e-7,
                5904158678.584736,
                4.3254336663045224e-17,
                4.729268222762966e-17,
                3.78341239317256e-17,
            ],
            ..Default::default()
        };
        let until = super::Deadline::new(&p, crate::clock::Instant::now());
        let found = super::settled(&p, &solve, drifted, false, (&|_| None, until));
        assert_ne!(found.model_status, 16, "{found:?}");
    }

    #[test]
    fn a_steady_state_in_small_units_is_not_confirmed_at_size_0() {
        // Capital is 0.027248 in the closed form. A point near 0 passes the
        // absolute check, and its misfit is below every measure of rounding.
        let source = "variables k,n,y,c,w,r,dummy;
            equations prod,wage,rent,euler,labour,market,obj;
            prod.. y =e= 0.03162277660168379*k**0.5*n**0.5; wage.. w =e= 0.5*y/n;
            rent.. r =e= 0.5*y/k; euler.. 1 =e= 0.995*(r + 1 - 0.05);
            labour.. 25.497898868347402*n**2 =e= w/c; market.. y =e= c + 0.05*k;
            obj.. dummy =e= 0;
            k.l=0.00199209493273691; y.l=0.0003026920125469969;
            c.l=0.0002116811036940617; w.l=0.0005610899975887783;
            r.l=0.013852719275620819; n.l=0.06535075743278698;
            model m/all/; solve m using nlp min dummy;";
        for (status, x) in values(source) {
            let solved = matches!(status, 1 | 2);
            assert!(solved && (x[2] - 0.027248).abs() < 1e-5, "{status} {x:?}");
        }
    }

    #[test]
    fn an_economy_of_size_0_is_no_steady_state() {
        // Capital 36, labour 1 and output 6: r = 1/12, wage 3.
        for kind in ["cns", "mcp"] {
            for start in [
                "k.l=5; n.l=.3; y.l=1; c.l=4; w.l=1;",
                "k.l=300; n.l=9; y.l=.7; c.l=1; w.l=20;",
            ] {
                let source = format!(
                    "variables k,n,y,c,w; equations a,b,d,e,g; {start}
                    a.. y =e= sqrt(k*n); b.. w =e= 0.5*y/n; d.. k/12 =e= 0.5*y;
                    e.. 3*n**4 =e= w*(c/4.2)**(-0.5); g.. y =e= c+0.05*k;
                    model m/all/; solve m using {kind};"
                );
                for (status, x) in values(&source) {
                    let solved = matches!(status, 1 | 16);
                    assert!(
                        solved && x.iter().any(|v| (v / 36. - 1.).abs() < 1e-6),
                        "{status} {x:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn a_solution_of_0_stays() {
        for source in [
            "x.l=5; y.l=1; a.. x =e= 2*y; b.. y =e= 3*x;",
            "x.l=5; y.l=1; a.. x*x =e= y; b.. 2*y =e= 0;",
            "x.l=5; y.l=1; a.. x =e= y*(1+y); b.. y =e= 3*x;",
        ] {
            let source =
                format!("variables x,y; equations a,b; {source} model m/all/; solve m using cns;");
            for (status, x) in values(&source) {
                assert_eq!(status, 16, "{source}");
                assert!(x.iter().all(|v| v.abs() < 1e-3), "{x:?}");
            }
        }
    }

    /// No number is as near to 1e12/3 as the check asks. The solution is
    /// known to lie between two, and the reported level alone fails.
    #[test]
    fn a_solution_between_two_numbers_stays_beside_a_0() {
        for (status, x) in values(
            "variables x,y; equations a,b; x.l=1e11; y.l=1;
            a.. x =e= 1e12/3+10*y; b.. sqr(y) =e= 0;
            model m/all/; option cns=mcp; solve m using cns;",
        ) {
            assert_eq!(status, 16, "{x:?}");
            assert!((x[0] * 3e-12 - 1.).abs() < 1e-12 && x[1].abs() < 1e-3);
        }
    }

    /// In large units an accepted point can miss the absolute check by
    /// rounding alone. Its status does not say that it passes.
    #[test]
    fn a_solution_in_large_units_stays_beside_a_0() {
        for (status, x) in values(
            "variables q,z,w; equations a,b,c; q.l=1.1e7; z.l=1000; w.l=1;
            a.. q*q*q =e= 1.3e21; b.. sqr(z)+z*w =e= 0; c.. w*w*w =e= 7;
            model m/a.q,b.z,c.w/; solve m using mcp;",
        ) {
            assert_eq!(status, 1, "{x:?}");
            assert!((x[0] / 10913928.8306 - 1.).abs() < 1e-9 && x[1].abs() < 1e-6);
        }
    }

    /// At the start the first row is no number, so it holds no column at 0.
    #[test]
    fn a_linear_row_that_overflows_at_the_start_fixes_nothing() {
        for (status, x) in values(
            "variables x,y; equations a,b; x.l=1; y.l=1e200;
            a.. 1e200*y =e= 0; b.. x =e= 1;
            model m/all/; option cns=mcp; solve m using cns;",
        ) {
            assert_eq!(status, 16, "{x:?}");
            assert!(x.contains(&0.) && x.contains(&1.), "{x:?}");
        }
    }

    #[test]
    fn prices_that_only_fit_at_0_get_no_verdict() {
        // Without the prices the equations leave q open.
        for out in solves(
            "variables p,r,q; equations a,b,c; p.l=100; r.l=40; q.l=2;
            a.. p*q =e= 2*r; b.. r*q =e= 3*p; c.. p*q*q =e= 7*p;
            model m/all/; solve m using cns;",
        ) {
            assert_eq!(out["model_status_code"], 7, "{out}");
            assert!(
                out["message"].as_str().unwrap().contains("numeraire"),
                "{out}"
            );
        }
    }
}
