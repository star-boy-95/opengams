//! The solution of the equations next to an accepted point, for a model
//! whose objective is constant. There may be more columns than equations,
//! or a row whose slopes vanish at the solution, so this is not a square
//! system. Every step is the smallest one, relative to the levels, that
//! solves the equations as their slopes tell.
use super::local::inertia;
use super::{Problem, Solution, Solve, System, newton};

const ROUNDS: usize = 200;
/// A step shorter than this part of the levels is only rounding.
const SETTLED: f64 = 1e-12;
/// After so many steps in which the misfit did not halve, no solution is near.
/// A tiny level can take a dozen to grow to its size.
const LOST: usize = 40;
/// Keeps dependent equations apart.
const DAMPING: f64 = 1e-10;

/// What the rows miss, each relative to what a whole step moves it by.
struct Misfit {
    rows: Vec<f64>,
    weights: Vec<f64>,
    jacobian: Vec<f64>,
}

impl System {
    /// None if a row has no value at the point.
    fn misfit(&mut self, x: &[f64], held: &[bool], weights: Option<&[f64]>) -> Option<Misfit> {
        let mut rows = self.residuals(x).ok()?;
        let mut jacobian = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(x, &mut jacobian) || jacobian.iter().any(|v| !v.is_finite()) {
            return None;
        }
        let unit = units(x);
        let mut terms = vec![0f64; rows.len()];
        let mut most = vec![0f64; rows.len()];
        for (&[i, j], g) in self.problem.jacobian.iter().zip(&jacobian) {
            let (i, j) = (i as usize, j as usize);
            terms[i] += (g * x[j]).abs();
            if !held[j] {
                most[i] = most[i].max((g * unit[j]).abs());
            }
        }
        let own: Vec<_> = most
            .iter()
            .map(|v| if *v > 0. { 1. / v } else { 0. })
            .collect();
        let weights = weights.map_or(own, <[f64]>::to_vec);
        for (i, v) in rows.iter_mut().enumerate() {
            let below = (*v - self.problem.row_lower[i]).min(0.);
            let above = (*v - self.problem.row_upper[i]).max(0.);
            let miss = below + above;
            *v = if miss.abs() <= 4. * f64::EPSILON * terms[i] {
                0.
            } else {
                miss * weights[i]
            };
        }
        let finite = rows.iter().chain(&weights).all(|v| v.is_finite());
        finite.then_some(Misfit {
            rows,
            weights,
            jacobian,
        })
    }

    /// The smallest step that takes the misfit away, relative to the levels.
    fn smallest(&self, x: &[f64], held: &[bool], at: &Misfit) -> Option<Vec<f64>> {
        let unit = units(x);
        let n = x.len();
        let mut entries = Vec::with_capacity(at.jacobian.len());
        for (&[i, j], g) in self.problem.jacobian.iter().zip(&at.jacobian) {
            let (i, j) = (i as usize, j as usize);
            // An inequality that holds stays out.
            let equal = self.problem.row_lower[i] == self.problem.row_upper[i];
            let value = g * unit[j] * at.weights[i];
            if !held[j] && value != 0. && (equal || at.rows[i] != 0.) {
                entries.push((n + i, j, value));
            }
        }
        let size = n + at.rows.len();
        let diagonal = |i: usize| if i < n { 1. } else { -DAMPING };
        let all = entries
            .iter()
            .copied()
            .chain((0..size).map(|i| (i, i, diagonal(i))));
        let factors = inertia::factor(size, all, |_| self.remaining() == 0.)?;
        let mut rhs = vec![0.; n];
        rhs.extend(at.rows.iter().map(|v| -v));
        let mut step = factors.solve(rhs.clone());
        for _ in 0..2 {
            let mut rest = rhs.clone();
            for (r, d) in rest.iter_mut().zip(&step).take(n) {
                *r -= d;
            }
            for &(i, j, v) in &entries {
                rest[i] -= v * step[j];
                rest[j] -= v * step[i];
            }
            for (x, d) in step.iter_mut().zip(factors.solve(rest)) {
                *x += d;
            }
        }
        step.truncate(n);
        step.iter().all(|v| v.is_finite()).then_some(step)
    }

    fn closest(&mut self, mut x: Vec<f64>) -> Option<(Vec<f64>, i32)> {
        self.clip(&mut x);
        let fixed = |(lo, up): (&f64, &f64)| lo == up;
        let fixed: Vec<_> = self
            .problem
            .lower
            .iter()
            .zip(&self.problem.upper)
            .map(fixed)
            .collect();
        let norm = |v: &[f64]| v.iter().map(|v| v * v).sum::<f64>().sqrt();
        let mut steps = 0;
        let (mut least, mut lost) = (f64::INFINITY, 0);
        for _ in 0..ROUNDS {
            let mut held = fixed.clone();
            // What would leave the box from its bound stays there.
            let (at, step) = loop {
                let at = self.misfit(&x, &held, None)?;
                let step = self.smallest(&x, &held, &at)?;
                let mut more = false;
                for (j, d) in step.iter().enumerate().filter(|(_, d)| d.abs() > SETTLED) {
                    let bound = if *d < 0. {
                        self.problem.lower[j]
                    } else {
                        self.problem.upper[j]
                    };
                    if !held[j] && x[j] == bound {
                        held[j] = true;
                        more = true;
                    }
                }
                if !more {
                    break (at, step);
                }
            };
            if step.iter().all(|d| d.abs() <= SETTLED) {
                break;
            }
            let unit = units(&x);
            let before = norm(&at.rows);
            lost += 1;
            if before < least / 2. {
                (least, lost) = (before, 0);
            } else if lost >= LOST {
                return None;
            }
            let mut part = 1f64;
            let next = loop {
                let mut y: Vec<_> = (0..x.len())
                    .map(|j| x[j] + part * step[j] * unit[j])
                    .collect();
                self.clip(&mut y);
                let after = self.misfit(&y, &held, Some(&at.weights));
                if after.is_some_and(|m| norm(&m.rows) < (1. - part / 4.) * before) {
                    break Some(y);
                }
                part /= 2.;
                if part < 1e-6 {
                    break None;
                }
            };
            let Some(next) = next else { break };
            x = next;
            steps += 1;
        }
        Some((x, steps))
    }
}

fn units(x: &[f64]) -> Vec<f64> {
    let mut sizes: Vec<_> = x.iter().map(|x| x.abs()).filter(|x| *x > 0.).collect();
    sizes.sort_by(f64::total_cmp);
    let usual = sizes.get(sizes.len() / 2).copied().unwrap_or(1.);
    let own = |x: &f64| {
        if x.abs() > f64::MIN_POSITIVE {
            x.abs()
        } else {
            usual
        }
    };
    x.iter().map(own).collect()
}

/// Move an accepted point to the solution beside it, if they differ.
pub(super) fn refined(
    p: &Problem,
    s: &Solve,
    first: Solution,
    (row, price): (Option<usize>, f64),
    seconds: f64,
) -> Solution {
    let Ok(mut system) = System::new(p, s) else {
        return first;
    };
    // It may take as long as the solve before it. That is enough where it
    // finds something, and on a large model a failure costs much more.
    let limit = p.options.get("reslim").copied().unwrap_or(60.);
    system.limit.seconds = seconds.min((limit - seconds).max(1.));
    let Some((x, steps)) = system.closest(first.primal.clone()) else {
        return first;
    };
    if !newton::moved(&x, &first.primal) {
        return first;
    }
    let mut better = first.clone();
    better.primal = x;
    better.refined = false;
    better.objective = better.primal.first().copied();
    let checked = system.fixed_objective(p, s, &mut better, row, price);
    if checked.is_err() || better.model_status != 2 {
        return first;
    }
    better.iterations = better.iterations.saturating_add(steps);
    better
}
