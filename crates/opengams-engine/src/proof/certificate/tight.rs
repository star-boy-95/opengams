//! Whether the rows that hold tightly at a point agree with each other.
//! The tolerance of a row grows with its terms. At levels of 1e16 it hides
//! any contradiction between rows that are nearly multiples of each other,
//! so the residuals there prove nothing. Eliminate the columns instead and
//! compare the constants, which do not depend on the levels. Every number
//! carries a bound on its rounding error, so that a slope which should
//! cancel is told from a small one.
use super::Certificate;
use super::enclosed::{Ball, Row};
use super::near::{Demand, exists};
use super::source::{irrational_rows, written_rows};
use crate::generate::Problem;
use crate::mcp::Budget;
use std::collections::{BTreeSet, HashMap};

/// Updates of single coefficients.
const WORK: usize = 4_000_000_000;
/// A slope determines a level if its error is this much smaller, so that
/// the level is right to about six digits.
const DIGITS: f64 = 1e6;

/// A row without its fixed columns.
#[derive(Clone, Default)]
struct Line {
    terms: Vec<(usize, Ball)>,
    value: Ball,
    /// What the row may be off by, judged by its constants alone.
    allowed: f64,
    /// The most that slopes which cancel within their error add at the
    /// point.
    noise: f64,
}

impl Ball {
    fn minus(self, a: Ball, b: Ball) -> Ball {
        let term = a.mid * b.mid;
        Ball {
            mid: self.mid - term,
            rad: self.rad
                + a.mid.abs() * b.rad
                + a.rad * (b.mid.abs() + b.rad)
                + f64::EPSILON * (self.mid.abs() + term.abs()),
        }
    }
}

impl Line {
    fn new(row: &Row, x: &[f64], fixed: &[bool]) -> Self {
        let mut line = Self {
            value: row.offset,
            ..Self::default()
        };
        let mut size = row.offset.size();
        for &(j, a) in &row.terms {
            if !fixed[j] {
                line.terms.push((j, a));
            } else {
                size = size.max((a.mid * x[j]).abs());
                line.value = line.value.minus(a, Ball::exact(-x[j]));
            }
        }
        line.allowed = 1e-6_f64.max(1e-9 * size);
        line
    }

    /// Take over the constants of a row that was subtracted.
    fn subtract(&mut self, factor: Ball, row: &Line) {
        self.value = self.value.minus(factor, row.value);
        self.allowed += factor.size() * row.allowed;
        self.noise += factor.size() * row.noise;
    }
}

/// Rows that each determine one column.
struct Solved {
    rows: Vec<(usize, Ball, Line)>,
    /// The row of each column.
    place: Vec<Option<usize>>,
    /// The slopes of the row at work. All are zero in between.
    slopes: Vec<Ball>,
    work: usize,
}

impl Solved {
    /// Remove every column that has a row. None after too much work.
    fn reduce(&mut self, line: &mut Line, x: &[f64]) -> Option<()> {
        let mut used: Vec<usize> = Vec::with_capacity(line.terms.len());
        let mut present = BTreeSet::new();
        for (j, a) in line.terms.drain(..) {
            self.slopes[j] = a;
            used.push(j);
            present.extend(self.place[j]);
        }
        // A row holds no column of an earlier one.
        while let Some(i) = present.pop_first() {
            let (j, pivot, row) = &self.rows[i];
            let a = std::mem::take(&mut self.slopes[*j]);
            if a == Ball::default() {
                continue;
            }
            self.work += row.terms.len();
            if self.work > WORK {
                return None;
            }
            let mid = a.mid / pivot.mid;
            let factor = Ball {
                mid,
                rad: (a.rad + mid.abs() * pivot.rad) / (pivot.mid.abs() - pivot.rad)
                    + f64::EPSILON * mid.abs(),
            };
            for &(k, b) in &row.terms {
                let old = self.slopes[k];
                if old == Ball::default() {
                    used.push(k);
                    present.extend(self.place[k]);
                }
                let rest = old.minus(factor, b);
                self.slopes[k] = if rest.mid.abs() > rest.rad {
                    rest
                } else {
                    line.noise += (rest.mid.abs() + rest.rad) * x[k].abs();
                    Ball::default()
                };
            }
            line.subtract(factor, row);
        }
        used.sort_unstable();
        for j in used {
            let a = std::mem::take(&mut self.slopes[j]);
            if a != Ball::default() {
                line.terms.push((j, a));
            }
        }
        Some(())
    }
}

/// Whether every row holds without a tolerance that grows with its terms,
/// with room for the rounding of its coefficients.
fn plain(p: &Problem, x: &[f64]) -> bool {
    p.rows.iter().filter(|r| r.sense != "n").all(|row| {
        let Some(affine) = &row.affine else {
            return false;
        };
        let mut value = affine.constant;
        let mut size = value.abs();
        for (&j, a) in &affine.terms {
            value += a * x[j];
            size += a.abs().max(1.) * x[j].abs();
        }
        let miss = match row.sense {
            "l" => value,
            "g" => -value,
            _ => value.abs(),
        };
        miss + 8. * f64::EPSILON * size <= 1e-6
    })
}

/// Whether the rows that hold only because their terms are large agree.
/// None if the search takes too long, or for an incomplete point.
pub(crate) fn agree(p: &Problem, x: &[f64]) -> Option<bool> {
    if x.len() != p.cols.len() {
        return None;
    }
    if plain(p, x) {
        return Some(true);
    }
    let rows = written_rows(p)?;
    let point: Vec<_> = x.iter().map(|&v| [v; 2]).collect();
    let fixed: Vec<bool> = p.cols.iter().map(|v| v.lo == v.up).collect();
    let movable = |j: usize| {
        let v = &p.cols[j];
        !v.integer && v.lo < x[j] && x[j] < v.up
    };
    let mut lines = Vec::new();
    // The row of each line, and what every row may be off by.
    let mut origin = Vec::new();
    let mut allowed = vec![0.; rows.len()];
    let mut open = Vec::new();
    for (i, row) in rows.iter().enumerate().filter(|(_, r)| r.sense != "n") {
        let [low, high] = row.activity(&point, true)?;
        let line = Line::new(row, x, &fixed);
        allowed[i] = line.allowed;
        let miss = match row.sense {
            "l" => high,
            "g" => -low,
            _ => high.max(-low),
        };
        if miss > line.allowed {
            open.push(lines.len());
        }
        let largest = row.terms.iter().map(|(j, a)| (a.mid * x[*j]).abs());
        if row.sense == "e" || miss > -largest.fold(line.allowed, |m, v| m.max(1e-9 * v)) {
            lines.push((row.sense, line));
            origin.push(i);
        }
    }
    if open.is_empty() {
        return Some(true);
    }
    // Only the rows that share columns with those in doubt matter.
    let mut users: HashMap<usize, Vec<usize>> = HashMap::new();
    for (i, (_, line)) in lines.iter().enumerate() {
        for &j in line.terms.iter().map(|(j, _)| j) {
            users.entry(j).or_default().push(i);
        }
    }
    let mut matter = BTreeSet::new();
    while let Some(i) = open.pop() {
        if matter.insert(i) {
            for j in lines[i].1.terms.iter().map(|(j, _)| j) {
                open.extend(users.get_mut(j).map(std::mem::take).unwrap_or_default());
            }
        }
    }
    let tight: BTreeSet<usize> = matter.iter().map(|&i| origin[i]).collect();
    let mut lines: Vec<_> = matter
        .into_iter()
        .map(|i| std::mem::take(&mut lines[i]))
        .collect();
    // An inequality may have some slack, so the equations come first. But
    // along a chain that grows, a short row can keep the digits which a
    // long one loses. Either order is a complete check.
    lines.sort_by_key(|(sense, line)| (*sense != "e", line.terms.len()));
    let first = consistent(&lines, x, movable);
    if first == Some(true) {
        return first;
    }
    if beside(p, &rows, &tight, &allowed, x, movable).is_some() {
        return Some(true);
    }
    lines.sort_by_key(|(_, line)| line.terms.len());
    consistent(&lines, x, movable)
}

/// Whether a point next to x satisfies all rows.
/// The bounds of the elimination grow along general matrices, so they can
/// leave open what this settles.
fn beside(
    p: &Problem,
    rows: &[Row],
    tight: &BTreeSet<usize>,
    allowed: &[f64],
    x: &[f64],
    movable: impl Fn(usize) -> bool,
) -> Option<()> {
    let cuts = Certificate::new(p, false, 0.)?.rows;
    let irrational: BTreeSet<usize> = irrational_rows(p).into_iter().collect();
    let demands: Vec<_> = (0..rows.len())
        .filter(|&i| rows[i].sense != "n")
        .map(|i| Demand {
            sense: rows[i].sense,
            row: &rows[i],
            cut: (!irrational.contains(&i)).then(|| &cuts[i]),
            allowed: allowed[i],
            tight: tight.contains(&i),
        })
        .collect();
    let room = |j: usize| 0.5 * (x[j] - p.cols[j].lo).min(p.cols[j].up - x[j]);
    let seconds = p.options.get("reslim").copied().unwrap_or(60.).min(60.) / 4.;
    exists(&demands, x, movable, room, &Budget::new(seconds, 0))
}

/// Whether the rows, taken in this order, agree at the point.
fn consistent(
    lines: &[(&'static str, Line)],
    x: &[f64],
    movable: impl Fn(usize) -> bool,
) -> Option<bool> {
    let mut count: HashMap<usize, usize> = HashMap::new();
    for (j, _) in lines.iter().flat_map(|(_, line)| &line.terms) {
        *count.entry(*j).or_default() += 1;
    }
    let mut solved = Solved {
        rows: Vec::new(),
        place: vec![None; x.len()],
        slopes: vec![Ball::default(); x.len()],
        work: 0,
    };
    for (sense, line) in lines {
        let mut line = line.clone();
        solved.reduce(&mut line, x)?;
        let free = || line.terms.iter().filter(|(j, _)| movable(*j));
        let largest = free().fold(0f64, |m, (_, a)| m.max(a.mid.abs()));
        let pivot = free()
            .filter(|(_, a)| a.mid.abs() >= 0.1 * largest && a.mid.abs() > DIGITS * a.rad)
            .min_by_key(|(j, _)| count.get(j));
        if let Some(&(j, a)) = pivot {
            line.terms.retain(|(k, _)| *k != j);
            solved.place[j] = Some(solved.rows.len());
            solved.rows.push((j, a, line));
            continue;
        }
        // No level is left to choose. The row has to hold at the point.
        for &(j, a) in &line.terms {
            line.value = line.value.minus(a, Ball::exact(-x[j]));
            if !movable(j) {
                line.allowed += 1e-9 * (a.mid * x[j]).abs();
            }
        }
        let miss = match *sense {
            "l" => line.value.mid,
            "g" => -line.value.mid,
            _ => line.value.mid.abs(),
        };
        if miss + line.value.rad + line.noise > line.allowed {
            return Some(false);
        }
    }
    Some(true)
}
