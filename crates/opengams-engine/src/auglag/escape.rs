//! Repair invalid starts and probe the augmented objective for saddle
//! escapes. These probes propose starts only, never solution statuses.
use super::{Bounds, Clock, Value};
use crate::arithmetic::compensated as sum;

pub(super) const SEARCH_AXES: usize = 32;

struct Probe<'a, F> {
    bounds: &'a Bounds<'a>,
    x: &'a [f64],
    evaluate: F,
    base: f64,
    scale: f64,
    minimum: f64,
    drop: f64,
    best: Option<Vec<f64>>,
}

impl<F: Fn(&[f64]) -> Option<Value>> Probe<'_, F> {
    fn test(&mut self, candidate: &[f64]) -> Option<Vec<f64>> {
        let at = (self.evaluate)(candidate).filter(Value::finite)?;
        if at.f < self.minimum {
            self.minimum = at.f;
            self.best = Some(candidate.to_vec());
            return None;
        }
        // An offset may hide a strict decrease in the rounded values.
        if at.f <= self.base + 1e-12 * self.scale {
            let descent = -sum(self
                .bounds
                .free
                .iter()
                .map(|&j| at.g[j] * (candidate[j] - self.x[j])));
            let norm = sum(self
                .bounds
                .free
                .iter()
                .map(|&j| (candidate[j] - self.x[j]).powi(2)))
            .sqrt();
            if norm > 0. && descent > 1e-9 * norm && descent > self.drop {
                self.drop = descent;
                if self.best.is_none() || at.f <= self.minimum + 1e-12 * self.scale {
                    self.best = Some(candidate.to_vec());
                }
            }
        }
        Some(at.g)
    }
}
impl Bounds<'_> {
    pub(super) fn initial(&self) -> Vec<f64> {
        self.cols
            .iter()
            .map(|v| {
                if v.lo == v.up {
                    return v.lo;
                }
                if v.lo <= v.initial && v.initial <= v.up {
                    return v.initial;
                }
                match (v.lo.is_finite(), v.up.is_finite()) {
                    (true, true) => 0.5 * (v.lo + v.up),
                    (true, false) => v.lo + 1.,
                    (false, true) => v.up - 1.,
                    _ => v.initial,
                }
            })
            .collect()
    }
    pub(super) fn nudge(&self, x: &[f64], step: f64, boundary_only: bool) -> Vec<f64> {
        let mut y = x.to_vec();
        for &j in &self.free {
            let v = &self.cols[j];
            if boundary_only
                && x[j].abs() > 1e-12
                && (x[j] - v.lo).abs() > 1e-12
                && (x[j] - v.up).abs() > 1e-12
            {
                continue;
            }
            y[j] = match (v.lo.is_finite(), v.up.is_finite()) {
                (true, true) => {
                    let interior = v.lo + step;
                    if step > 0.
                        && step < v.up - v.lo
                        && interior - v.lo > 1e-12
                        && v.up - interior > 1e-12
                    {
                        interior
                    } else {
                        0.5 * (v.lo + v.up)
                    }
                }
                (true, false) => v.lo + step.abs(),
                (false, true) => v.up - step.abs(),
                _ if x[j].abs() <= 1e-12 => step,
                _ => x[j] + step,
            }
        }
        y
    }
    pub(super) fn start(&self, valid: impl Fn(&[f64]) -> bool) -> Option<Vec<f64>> {
        let x = self.initial();
        if valid(&x) {
            return Some(x);
        }
        for boundary_only in [true, false] {
            for step in [1., 0.5, 2., 0.1, 10., -1., -0.5, 0.01] {
                let y = self.nudge(&x, step, boundary_only);
                if valid(&y) {
                    return Some(y);
                }
            }
        }
        None
    }
}

impl Bounds<'_> {
    fn perturb(&self, x: &[f64], j: usize, scale: f64, sign: f64) -> Option<f64> {
        let v = &self.cols[j];
        let value = x[j] + sign * scale.min(0.25 * (v.up - v.lo));
        (value >= v.lo && value <= v.up).then_some(value)
    }

    pub(super) fn escape(
        &self,
        x: &[f64],
        evaluate: impl Fn(&[f64]) -> Option<Value>,
        clock: &Clock,
    ) -> Option<Vec<f64>> {
        let base = evaluate(x)?.f;
        let scale = base.abs().max(1.);
        let mut probe = Probe {
            bounds: self,
            x,
            evaluate,
            base,
            scale,
            best: None,
            minimum: base - 1e-15 * scale,
            drop: 0.,
        };
        let mut trial = x.to_vec();
        let small = self.free.len() <= 16;
        for step in [0.05, 1.] {
            if step == 1. && !small {
                break;
            }
            for &j in self.free.iter().take(SEARCH_AXES) {
                if clock.expired() {
                    return None;
                }
                for sign in [1., -1.] {
                    if let Some(value) = self.perturb(x, j, step, sign) {
                        trial[j] = value;
                        probe.test(&trial);
                        trial[j] = x[j];
                    }
                }
            }
            if probe.best.is_some() {
                return probe.best;
            }
        }
        if small {
            for (i, &a) in self.free.iter().enumerate() {
                for &b in &self.free[i + 1..] {
                    if clock.expired() {
                        return None;
                    }
                    let mut high = [[0.; 2]; 2];
                    for (ia, sa) in [1., -1.].into_iter().enumerate() {
                        let Some(va) = self.perturb(x, a, 0.05, sa) else {
                            continue;
                        };
                        trial[a] = va;
                        for (ib, sb) in [1., -1.].into_iter().enumerate() {
                            let Some(vb) = self.perturb(x, b, 0.05, sb) else {
                                continue;
                            };
                            trial[b] = vb;
                            let Some(g) = probe.test(&trial) else {
                                continue;
                            };
                            // A valley can cross a side between two corners.
                            // Interpolate its zero slope along that side.
                            for (axis, j, side, other) in [(0, a, ia, ib), (1, b, ib, ia)] {
                                if side == 0 {
                                    high[axis][other] = g[j];
                                } else if g[j] < 0. && high[axis][other] > 0. {
                                    let old = trial[j];
                                    trial[j] +=
                                        2. * (x[j] - old) * (-g[j] / (high[axis][other] - g[j]));
                                    let v = &self.cols[j];
                                    if trial[j] >= v.lo && trial[j] <= v.up {
                                        probe.test(&trial);
                                    }
                                    trial[j] = old;
                                }
                            }
                        }
                    }
                    trial[a] = x[a];
                    trial[b] = x[b];
                }
            }
            if probe.best.is_some() {
                return probe.best;
            }
        }
        if self.free.len() >= 2 {
            for pattern in [1., -1., 0.] {
                if clock.expired() {
                    return None;
                }
                for (i, &j) in self.free.iter().enumerate() {
                    let sign = if pattern != 0. {
                        pattern
                    } else if i % 2 == 0 {
                        1.
                    } else {
                        -1.
                    };
                    trial[j] = self.perturb(x, j, 0.05, sign).unwrap_or(x[j]);
                }
                probe.test(&trial);
            }
        }
        probe.best
    }
}
