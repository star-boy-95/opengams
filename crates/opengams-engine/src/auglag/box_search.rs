//! Projected L-BFGS. Pairs are kept in full coordinates but the two-loop
//! recursion uses only the variables free at the current iterate.
use super::{Bounds, Clock, Value};
use crate::arithmetic::compensated as sum;
use std::collections::VecDeque;

const MEMORY: usize = 10;

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub(super) enum Stop {
    Converged,
    Stalled,
    Limit,
    Time,
    /// Repeated expansion in an open direction is a hint, never a proof.
    Diverging,
    Undefined,
}

pub(super) struct Search {
    pub x: Vec<f64>,
    pub iterations: i32,
    pub norm: f64,
    pub stop: Stop,
}

struct Pair {
    step: Vec<f64>,
    change: Vec<f64>,
    inverse: f64,
}

fn dot(x: &[f64], y: &[f64]) -> f64 {
    sum(x.iter().zip(y).map(|(a, b)| a * b))
}

impl Bounds<'_> {
    fn norm(&self, x: &[f64], g: &[f64]) -> f64 {
        self.free
            .iter()
            .map(|&j| {
                let v = &self.cols[j];
                (x[j] - (x[j] - g[j]).clamp(v.lo, v.up)).abs()
            })
            .fold(0., f64::max)
    }

    fn direction(&self, x: &[f64], g: &[f64], history: &mut VecDeque<Pair>) -> Vec<f64> {
        let active = self
            .free
            .iter()
            .copied()
            .filter(|&j| {
                let v = &self.cols[j];
                !(x[j] <= v.lo + 1e-12 && g[j] > 0. || x[j] >= v.up - 1e-12 && g[j] < 0.)
            })
            .collect::<Vec<_>>();
        let inner = |a: &[f64], b: &[f64]| sum(active.iter().map(|&j| a[j] * b[j]));
        let mut d = vec![0.; x.len()];
        for &j in &active {
            d[j] = g[j];
        }
        let mut alpha = [0.; MEMORY];
        for (i, pair) in history.iter().enumerate().rev() {
            alpha[i] = pair.inverse * inner(&pair.step, &d);
            for &j in &active {
                d[j] -= alpha[i] * pair.change[j];
            }
        }
        let gamma = if let Some(pair) = history.back() {
            let yy = inner(&pair.change, &pair.change);
            let sy = inner(&pair.step, &pair.change);
            if yy > 1e-18 && sy > 1e-18 {
                sy / yy
            } else {
                1.
            }
        } else {
            1. / inner(&d, &d).sqrt().max(1.)
        };
        for &j in &active {
            d[j] *= gamma;
        }
        for (pair, alpha) in history.iter().zip(alpha) {
            let beta = pair.inverse * inner(&pair.change, &d);
            for &j in &active {
                d[j] += pair.step[j] * (alpha - beta);
            }
        }
        for &j in &active {
            d[j] = -d[j];
        }
        if dot(g, &d) >= -1e-16 {
            history.clear();
            for &j in &active {
                d[j] = -g[j];
            }
        }
        d
    }

    pub(super) fn minimize(
        &self,
        mut x: Vec<f64>,
        evaluate: impl Fn(&[f64]) -> Option<Value>,
        tol: f64,
        limit: i32,
        clock: &Clock,
    ) -> Search {
        for &j in &self.free {
            x[j] = x[j].clamp(self.cols[j].lo, self.cols[j].up);
        }
        let Some(mut at) = evaluate(&x).filter(Value::finite) else {
            return Search {
                x,
                iterations: 0,
                norm: f64::INFINITY,
                stop: Stop::Undefined,
            };
        };
        let initial = at.f;
        let mut norm = self.norm(&x, &at.g);
        // A tiny linear slope can still traverse a very large box.
        let tol = if norm <= tol {
            tol.min(1e-4 * norm)
        } else {
            tol
        };
        let mut iterations = 0;
        let mut history = VecDeque::with_capacity(MEMORY);
        let stop = loop {
            if norm <= tol {
                break Stop::Converged;
            }
            if iterations >= limit {
                break Stop::Limit;
            }
            if clock.expired() {
                break Stop::Time;
            }
            iterations += 1;
            let d = self.direction(&x, &at.g, &mut history);
            let along = Line {
                bounds: self,
                x: &x,
                d: &d,
                at: &at,
                evaluate: &evaluate,
            };
            let Some((next, diverging)) = along.search(iterations, initial) else {
                break Stop::Stalled;
            };
            let s: Vec<_> = next.x.iter().zip(&x).map(|(a, b)| a - b).collect();
            let y: Vec<_> = next.at.g.iter().zip(&at.g).map(|(a, b)| a - b).collect();
            let sy = dot(&s, &y);
            let distance = s.iter().map(|v| v.abs()).fold(0., f64::max);
            if sy > 1e-14 {
                if history.len() == MEMORY {
                    history.pop_front();
                }
                history.push_back(Pair {
                    step: s,
                    change: y,
                    inverse: 1. / sy,
                });
            }
            (x, at) = (next.x, next.at);
            norm = self.norm(&x, &at.g);
            if diverging
                || iterations >= 5
                    && at.f < -1e3
                    && at.f < initial - 1e3
                    && self.free.iter().any(|&j| {
                        let col = &self.cols[j];
                        ((x[j] > 1e12 && !col.up.is_finite() && at.g[j] < 0.)
                            || (x[j] < -1e12 && !col.lo.is_finite() && at.g[j] > 0.))
                            && x[j] * at.g[j] < -1.
                    })
            {
                break Stop::Diverging;
            }
            if norm > tol && distance <= 1e-12 {
                break Stop::Stalled;
            }
        };
        Search {
            x,
            iterations,
            norm,
            stop,
        }
    }
}

struct Trial {
    x: Vec<f64>,
    at: Value,
    sufficient: bool,
}

struct Line<'a, F> {
    bounds: &'a Bounds<'a>,
    x: &'a [f64],
    d: &'a [f64],
    at: &'a Value,
    evaluate: &'a F,
}

impl<F: Fn(&[f64]) -> Option<Value>> Line<'_, F> {
    fn trial(&self, step: f64) -> Option<Trial> {
        let mut x = self.x.to_vec();
        for &j in &self.bounds.free {
            let v = &self.bounds.cols[j];
            x[j] = (x[j] + step * self.d[j]).clamp(v.lo, v.up);
            if !x[j].is_finite() {
                return None;
            }
        }
        let at = (self.evaluate)(&x).filter(Value::finite)?;
        let change = sum(self
            .bounds
            .free
            .iter()
            .map(|&j| self.at.g[j] * (x[j] - self.x[j])));
        let sufficient = at.f <= self.at.f + 1e-4 * change;
        Some(Trial { x, at, sufficient })
    }

    fn search(&self, iteration: i32, initial: f64) -> Option<(Trial, bool)> {
        let mut step = 1.;
        for _ in 0..35 {
            let Some(trial) = self.trial(step) else {
                step *= 0.3;
                continue;
            };
            if trial.sufficient || (trial.at.f - self.at.f).abs() <= 1e-14 * self.at.f.abs().max(1.)
            {
                let slope = dot(&self.at.g, self.d);
                if step == 1.
                    && slope < 0.
                    && dot(&trial.at.g, self.d) < 0.9 * slope
                    && !self
                        .bounds
                        .free
                        .iter()
                        .any(|&j| (self.x[j] + self.d[j] - trial.x[j]).abs() > 1e-12)
                {
                    return Some(self.expand(trial, iteration, initial, slope));
                }
                return Some((trial, false));
            }
            step *= 0.5;
        }
        None
    }

    /// Try the farthest box face first for an entirely bounded direction.
    /// On open rays, cap geometric expansion and let the outer solver
    /// decide whether the resulting direction can certify unboundedness.
    fn expand(&self, mut best: Trial, iteration: i32, initial: f64, slope: f64) -> (Trial, bool) {
        let mut open = Vec::new();
        let mut face = 0_f64;
        for &j in &self.bounds.free {
            let v = &self.bounds.cols[j];
            if self.d[j] == 0. {
                continue;
            }
            let end = if self.d[j] > 0. { v.up } else { v.lo };
            if end.is_finite() {
                face = face.max((end - self.x[j]) / self.d[j]);
            } else {
                open.push(j);
            }
        }
        let count = if open.is_empty() {
            if face <= 1. {
                return (best, false);
            }
            if let Some(at) = self.trial(face)
                && at.sufficient
                && at.at.f < best.at.f
            {
                return (at, false);
            }
            18
        } else if iteration < 3 {
            10
        } else {
            24
        };
        let mut step = 4.;
        for i in 1..=count {
            if open.is_empty() && step >= face {
                break;
            }
            let Some(trial) = self.trial(step) else {
                break;
            };
            if !trial.sufficient || trial.at.f >= best.at.f {
                break;
            }
            best = trial;
            if !open.is_empty() && iteration >= 3 {
                let scale = open.iter().map(|&j| best.x[j].abs()).fold(0., f64::max);
                let cost = sum(open.iter().map(|&j| best.x[j] * best.at.g[j]));
                if i == count
                    || scale > 1e8 && best.at.f < -1e11
                    || scale > 1e11 && best.at.f < -1e2 && best.at.f < initial - 1e2 && cost < -1.
                {
                    return (best, true);
                }
            }
            if dot(&best.at.g, self.d) >= 0.9 * slope {
                break;
            }
            step *= 4.;
        }
        (best, false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::Instant;
    use crate::generate::Column;

    fn col(lo: f64, up: f64) -> Column {
        Column {
            name: "x".into(),
            key: vec![],
            lo,
            up,
            initial: 0.,
            integer: false,
        }
    }
    fn clock() -> Clock {
        Clock {
            started: Instant::now(),
            seconds: 60.,
        }
    }

    #[test]
    fn tiny_slopes_can_reach_far_faces() {
        let cols = [col(0., 1e11), col(2., 2.)];
        let result = Bounds::new(&cols, false).minimize(
            vec![0., 2.],
            |x| {
                Some(Value {
                    f: -1e-10 * x[0],
                    g: vec![-1e-10, 1.],
                })
            },
            1e-8,
            20,
            &clock(),
        );
        assert_eq!(result.stop, Stop::Converged);
        assert_eq!(result.iterations, 1);
        assert_eq!(result.norm, 0.);
        assert_eq!(result.x, [1e11, 2.]);
    }

    #[test]
    fn rejects_invalid_trials_and_leaves_eliminated_column_alone() {
        let cols = [col(-f64::INFINITY, f64::INFINITY), col(-10., 10.)];
        let result = Bounds::new(&cols, true).minimize(
            vec![3., 0.5],
            |x| {
                let v = 1. - x[1];
                (v > 0.).then(|| Value {
                    f: (v.ln() - 0.05f64.ln()).powi(2),
                    g: vec![0., -2. * (v.ln() - 0.05f64.ln()) / v],
                })
            },
            1e-8,
            100,
            &clock(),
        );
        assert_eq!(result.stop, Stop::Converged);
        assert_eq!(result.x[0], 3.);
        assert!((result.x[1] - 0.95).abs() < 1e-9);
    }

    #[test]
    fn stops_preserve_the_last_iterate() {
        let cols = [col(0., f64::INFINITY)];
        let b = Bounds::new(&cols, false);
        let f = |x: &[f64]| {
            Some(Value {
                f: -x[0],
                g: vec![-1.],
            })
        };
        assert_eq!(b.minimize(vec![0.], f, 1e-8, 0, &clock()).stop, Stop::Limit);
        let expired = Clock {
            seconds: 0.,
            ..clock()
        };
        assert_eq!(b.minimize(vec![0.], f, 1e-8, 10, &expired).stop, Stop::Time);
        assert_eq!(
            b.minimize(vec![0.], |_| None, 1e-8, 10, &clock()).stop,
            Stop::Undefined
        );
        let r = b.minimize(vec![0.], f, 1e-8, 10, &clock());
        assert_eq!(r.stop, Stop::Diverging);
        assert!(r.x[0] > 1e9);
    }
}
