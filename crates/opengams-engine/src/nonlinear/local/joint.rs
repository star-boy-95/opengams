//! Search for a way down that only several columns have together. No column
//! and no pair of them shows it at a point such as the origin of a sum of
//! fourth powers less `sqr(x)*y*w`.
use super::geometry::{Mode, Modes, add_to};
use super::{Candidate, DENSE, Face, Primal, Problem, Result, SQRT_2, System, ulp};

/// Columns whose curvature is no larger may only seem to bend up, a little
/// beside a point where they are flat.
pub(super) const WEAK: f64 = 1e-3;
/// How far a joint search looks, relative to the scale of each column.
const AWAY: f64 = 0.1;
/// Steps of one search on that distance.
const TURNS: usize = 24;
/// Starts in a group of columns that share terms.
const STARTS: usize = 8;
/// Products of numbers in all searches together, a second or two.
const WORK: usize = 1 << 30;
/// Most directions that go on to the test with feasible points.
const FOUND: usize = 4;

/// The directions with little or no curvature, and the modes with more. A
/// search ends a little beside a saddle, where a column on its own already
/// bends up weakly. To follow that curve would lead away.
pub(super) fn soften(modes: Modes) -> (Vec<Vec<f64>>, Vec<Mode>) {
    let (positive, weak): (Vec<_>, Vec<_>) =
        modes.positive.into_iter().partition(|m| m.value > WEAK);
    let weak = weak.into_iter().map(|m| m.vector);
    (modes.flat.into_iter().chain(weak).collect(), positive)
}

impl System {
    /// Directions in which the Lagrangian is lower at a small distance from
    /// the point. Start in each group of columns that share terms, and turn
    /// downhill at a constant distance. The second result tells whether every
    /// group had its turn, but nothing found is no proof that there is nothing.
    fn joint(&mut self, c: &Candidate, face: &Face, flat: &[Vec<f64>]) -> (Vec<Vec<f64>>, bool) {
        let n = c.primal.len();
        let mut found: Vec<(f64, Vec<f64>)> = Vec::new();
        if flat.len() < 2 {
            return (Vec::new(), true);
        }
        // The flat directions are orthogonal in units of the scale.
        let square = |j: usize| face.scale[j].powi(2);
        let within = |v: &[f64]| {
            let mut d = vec![0.; n];
            for u in flat {
                let part = u.iter().zip(v).enumerate();
                let part = part.map(|(j, (a, b))| a * b / square(j)).sum();
                add_to(&mut d, u, part);
            }
            d
        };
        let length = |v: &[f64]| {
            let squares = v.iter().enumerate().map(|(j, a)| a * a / square(j));
            squares.sum::<f64>().sqrt()
        };
        let groups = self.groups();
        let base = self.lagrangian(&c.primal, c, face);
        let Some((base, _)) = base else {
            return (Vec::new(), false);
        };
        let noise = 64. * ulp(base).max(ulp(1.) * AWAY.powi(4));
        let turn_work = 2 * flat.len() * n + 16 * self.problem.jacobian.len();
        let mut work = 0;
        for start in 0..STARTS {
            for group in &groups {
                if self.remaining() <= 0. || work > WORK {
                    return (found.into_iter().map(|(_, d)| d).collect(), false);
                }
                // Each start has other signs and sizes.
                let mut d = vec![0.; n];
                for (k, &j) in group.iter().enumerate() {
                    let phase = (start * group.len() + k + 1) as f64 * SQRT_2;
                    let sign = if start == 0 { 1. } else { phase.sin().signum() };
                    d[j] = sign * (0.5 + 0.5 * phase.fract()) * face.scale[j];
                }
                d = within(&d);
                let whole = length(&d);
                if whole.is_nan() || whole <= 1e-6 {
                    continue;
                }
                let at = |s: &mut System, d: &[f64]| {
                    let mut y = c.primal.clone();
                    add_to(&mut y, d, 1.);
                    s.clip(&mut y);
                    s.lagrangian(&y, c, face)
                };
                d.iter_mut().for_each(|v| *v *= AWAY / whole);
                let Some((mut value, mut slope)) = at(self, &d) else {
                    continue;
                };
                let mut turn = 1.;
                for _ in 0..TURNS {
                    work += turn_work;
                    let mut down = vec![0.; n];
                    for &j in group {
                        down[j] = -slope[j] * square(j);
                    }
                    let down = within(&down);
                    // Only what turns the direction counts.
                    let along = (0..n).map(|j| down[j] * d[j] / square(j)).sum::<f64>();
                    let mut side = down;
                    add_to(&mut side, &d, -along / (AWAY * AWAY));
                    let size = length(&side);
                    if size.is_nan() || size == 0. {
                        break;
                    }
                    let mut next = d.clone();
                    add_to(&mut next, &side, turn * AWAY / size);
                    let whole = length(&next);
                    next.iter_mut().for_each(|v| *v *= AWAY / whole);
                    match at(self, &next) {
                        Some((v, g)) if v < value => {
                            (d, value, slope) = (next, v, g);
                            turn = (turn * 1.5).min(1.);
                        }
                        _ if turn < 1e-3 => break,
                        _ => turn /= 3.,
                    }
                }
                if value < base - noise {
                    d.iter_mut().for_each(|v| *v /= AWAY);
                    found.push((value, d));
                    found.sort_by(|a, b| a.0.total_cmp(&b.0));
                    found.truncate(FOUND);
                }
            }
        }
        (found.into_iter().map(|(_, d)| d).collect(), true)
    }

    /// Each column with those that share a term with it. The columns of a
    /// short equation, as `u =e= sqr(x)`, stand for each other.
    fn groups(&self) -> Vec<Vec<usize>> {
        let n = self.problem.lower.len();
        let mut groups = vec![Vec::new(); n];
        for &[i, j] in &self.problem.hessian {
            let (i, j) = (i as usize, j as usize);
            if i != j {
                groups[i].push(j);
                groups[j].push(i);
            }
        }
        let near = self.definitions(&vec![true; n]);
        for (j, group) in groups.iter_mut().enumerate() {
            if !group.is_empty() {
                group.push(j);
                *group = group.iter().flat_map(|&k| &near[k]).copied().collect();
                group.sort_unstable();
                group.dedup();
            }
        }
        groups.retain(|g| g.len() > 1);
        groups.sort_unstable();
        groups.dedup();
        groups
    }

    /// A better point that only several columns together lead to, among the
    /// directions with little or no curvature, and whether all were tried.
    pub(super) fn jointly(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        positive: Vec<Mode>,
        soft: &[Vec<f64>],
    ) -> Result<(Option<Vec<f64>>, bool)> {
        let (flat, all) = self.joint(c, face, soft);
        let modes = Modes {
            positive,
            flat,
            sampled: true,
            lenient: true,
            ..Default::default()
        };
        Ok((self.probe(p, c, at, face, &modes)?.descent, all))
    }

    /// The axes of columns with little curvature that no binding row holds.
    /// Where all curvature is positive, only these can hide a flat point
    /// a little beside the candidate.
    pub(super) fn soft_axes(&mut self, c: &Candidate, at: &Primal, face: &Face) -> Vec<Vec<f64>> {
        let n = c.primal.len();
        let own = self.explicit_objective(at);
        let mut soft = vec![n <= DENSE; n];
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            let (i, j) = (i as usize, j as usize);
            soft[j] &= v == 0. || !face.near[i] || own.is_some_and(|(r, ..)| r == i);
        }
        let mut sums = vec![0.; n];
        let mut shared = vec![false; n];
        let Ok(h) = self.hessian(&c.primal, &c.multipliers, &face.pinned) else {
            return Vec::new();
        };
        for (&[i, j], v) in self.problem.hessian.iter().zip(&h) {
            let (i, j) = (i as usize, j as usize);
            let v = (v * face.scale[i] * face.scale[j]).abs();
            sums[i] += v;
            if i != j {
                sums[j] += v;
                (shared[i], shared[j]) = (true, true);
            }
        }
        let axes = (0..n).filter(|&j| {
            soft[j]
                && shared[j]
                && !face.pinned[j]
                && sums[j] <= WEAK
                && own.is_none_or(|(_, k, _)| j != k)
        });
        let axis = |j: usize| {
            let mut d = vec![0.; n];
            d[j] = face.scale[j];
            d
        };
        axes.map(axis).collect()
    }

    /// The objective with the rows at their prices, and its slopes. An
    /// inequality with room costs nothing, whatever small price it has.
    fn lagrangian(&mut self, x: &[f64], c: &Candidate, face: &Face) -> Option<(f64, Vec<f64>)> {
        let (j, sign) = self.problem.objective?;
        let values = self.residuals(x).ok()?;
        let mut jac = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(x, &mut jac) {
            return None;
        }
        let price = |i: usize| if face.near[i] { c.multipliers[i] } else { 0. };
        let mut slopes = vec![0.; x.len()];
        slopes[j] = sign;
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&jac) {
            slopes[j as usize] += price(i as usize) * v;
        }
        let rows = values.iter().enumerate().map(|(i, v)| price(i) * v);
        let value = crate::arithmetic::compensated(rows.chain([sign * x[j]]));
        (value.is_finite() && slopes.iter().all(|v| v.is_finite())).then_some((value, slopes))
    }
}
