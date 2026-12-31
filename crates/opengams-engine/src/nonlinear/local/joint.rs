//! Search for a way down that only several columns have together. No column
//! and no pair of them shows it at a point such as the origin of a sum of
//! fourth powers less `sqr(x)*y*w`.
use super::geometry::{Mode, Modes, add_to};
use super::{Candidate, DENSE, Face, Primal, Problem, Result, SQRT_2, System, ulp};
use std::collections::BTreeSet;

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
/// Rounds to find units in which the columns bend alike.
const ROUNDS: usize = 6;
/// How far such a unit may be from the scale of its column.
const RANGE: f64 = 1e3;
/// Columns to compare for the groups of all pairs, a fraction of a second.
const SHARED: usize = 1 << 22;
/// Most directions that go on to the test with feasible points.
const FOUND: usize = 4;

/// The directions with little or no curvature in these units, and the modes
/// with more. A search ends a little beside a saddle, where a column on its
/// own already bends up weakly. To follow that curve would lead away.
fn soften(modes: &Modes, units: &[f64]) -> (Vec<Vec<f64>>, Vec<Mode>) {
    let bends = |m: &&Mode| m.value > WEAK * product(&m.vector, &m.vector, units);
    let (positive, weak): (Vec<_>, Vec<_>) = modes.positive.iter().partition(bends);
    let weak = weak.into_iter().map(|m| &m.vector);
    let soft = modes.flat.iter().chain(weak).cloned();
    (soft.collect(), positive.into_iter().cloned().collect())
}

fn product(a: &[f64], b: &[f64], units: &[f64]) -> f64 {
    let terms = a.iter().zip(b).zip(units);
    terms.map(|((a, b), u)| a / u * (b / u)).sum()
}

/// How much of each column the flat directions hold, from 0 to 1.
fn parts(flat: &[Vec<f64>], units: &[f64]) -> Vec<f64> {
    let mut parts = vec![0.; units.len()];
    for u in flat {
        for ((part, a), unit) in parts.iter_mut().zip(u).zip(units) {
            *part += (a / unit).powi(2);
        }
    }
    parts
}

/// The same directions, orthogonal and of length 1 in other units.
fn orthogonal(flat: &[Vec<f64>], units: &[f64]) -> Vec<Vec<f64>> {
    let mut out: Vec<Vec<f64>> = Vec::with_capacity(flat.len());
    for v in flat {
        let mut v = v.clone();
        let whole = product(&v, &v, units).sqrt();
        // Once more removes what rounding left of the others.
        for _ in 0..2 {
            for u in &out {
                let part = product(u, &v, units);
                add_to(&mut v, u, -part);
            }
        }
        let rest = product(&v, &v, units).sqrt();
        if rest > 1e-9 * whole {
            v.iter_mut().for_each(|a| *a /= rest);
            out.push(v);
        }
    }
    out
}

impl System {
    /// Units in which each column changes the curvature by the same amount at
    /// the distance of the search, as fourth powers do in the units they are
    /// written in. The scale of a column does not know them, and a column in
    /// small units is much steeper there and would take every turn.
    fn bending(&mut self, c: &Candidate, face: &Face) -> Option<Vec<f64>> {
        let n = face.scale.len();
        let mut units = face.scale.clone();
        let mut bends = vec![false; n];
        for round in 0..ROUNDS {
            let mut y = c.primal.clone();
            for (j, y) in y.iter_mut().enumerate().filter(|(j, _)| !face.pinned[*j]) {
                let phase = (round * n + j + 1) as f64 * SQRT_2;
                *y += AWAY * units[j] * phase.sin().signum();
            }
            self.clip(&mut y);
            let h = self.hessian(&y, &c.multipliers, &face.pinned).ok()?;
            let sums = self.sums(&h, &units);
            for (j, sum) in sums.into_iter().enumerate().filter(|(_, sum)| *sum > 0.) {
                let scale = face.scale[j];
                let unit = units[j] * (12. * AWAY * AWAY / sum).powf(0.25);
                units[j] = unit.clamp(scale / RANGE, scale * RANGE);
                bends[j] = true;
            }
        }
        // The others only follow, as y in `x =e= 2*y`.
        let bent = (0..n).filter(|&j| bends[j]);
        let most = bent.map(|j| units[j] / face.scale[j]).fold(1., f64::max);
        for (j, unit) in units.iter_mut().enumerate().filter(|(j, _)| !bends[*j]) {
            *unit = face.scale[j] * most;
        }
        Some(units)
    }

    /// The curvature that each column has a part in.
    fn sums(&self, h: &[f64], units: &[f64]) -> Vec<f64> {
        let mut sums = vec![0.; units.len()];
        for (&[i, j], v) in self.problem.hessian.iter().zip(h) {
            let (i, j) = (i as usize, j as usize);
            let v = (v * units[i] * units[j]).abs();
            sums[i] += v;
            if i != j {
                sums[j] += v;
            }
        }
        sums
    }

    /// Directions in which the Lagrangian is lower at a small distance from
    /// the point. Start in each group of columns, and turn downhill at that
    /// distance. The flat directions are orthogonal in the units. The second
    /// result tells whether every group had its turn, but nothing found is
    /// no proof that there is nothing.
    fn downhill(
        &mut self,
        c: &Candidate,
        face: &Face,
        units: &[f64],
        flat: &[Vec<f64>],
        mut groups: Vec<Vec<usize>>,
        work: &mut usize,
    ) -> (Vec<Vec<f64>>, bool) {
        let n = c.primal.len();
        let mut found: Vec<(f64, Vec<f64>)> = Vec::new();
        let square = |j: usize| units[j].powi(2);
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
        // A group without a part in the flat directions has no start.
        let parts = parts(flat, units);
        groups.retain(|g| g.iter().any(|&j| parts[j] > 1e-12));
        let base = self.lagrangian(&c.primal, c, face);
        let Some((base, _)) = base else {
            return (Vec::new(), false);
        };
        let noise = 64. * ulp(base).max(ulp(1.) * AWAY.powi(4));
        let turn_work = 2 * flat.len() * n + 16 * self.problem.jacobian.len();
        for start in 0..STARTS {
            for group in &groups {
                if self.remaining() <= 0. || *work > WORK {
                    return (found.into_iter().map(|(_, d)| d).collect(), false);
                }
                // Each start has other signs and sizes.
                let mut d = vec![0.; n];
                for (k, &j) in group.iter().enumerate() {
                    let phase = (start * group.len() + k + 1) as f64 * SQRT_2;
                    let sign = if start == 0 { 1. } else { phase.sin().signum() };
                    d[j] = sign * (0.5 + 0.5 * phase.fract()) * units[j];
                }
                *work += turn_work;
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
                    *work += turn_work;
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

    /// Each column with those that share a term with it, or only the columns
    /// that share terms with both of a pair. The columns of a short equation,
    /// as `u =e= sqr(x)`, stand for each other.
    fn groups(&self, pairs: bool) -> Vec<Vec<usize>> {
        let n = self.problem.lower.len();
        let mut beside = vec![BTreeSet::new(); n];
        for &[i, j] in &self.problem.hessian {
            let (i, j) = (i as usize, j as usize);
            if i != j {
                beside[i].extend([i, j]);
                beside[j].extend([i, j]);
            }
        }
        let near = self.definitions(&vec![true; n]);
        let whole = |group: Vec<usize>| {
            let group = group.iter().flat_map(|&k| &near[k]).copied();
            group
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect::<Vec<_>>()
        };
        let mut groups = BTreeSet::new();
        let mut left = SHARED;
        if pairs {
            for (i, group) in beside.iter().enumerate() {
                for &j in group.range(i + 1..) {
                    let size = group.len() + beside[j].len();
                    if size > left {
                        break;
                    }
                    left -= size;
                    let both: Vec<_> = group.intersection(&beside[j]).copied().collect();
                    if both.len() > 2 {
                        groups.insert(whole(both));
                    }
                }
            }
        } else {
            groups.extend(beside.into_iter().map(|g| whole(g.into_iter().collect())));
        }
        groups.into_iter().filter(|g| g.len() > 1).collect()
    }

    /// A better point that only several columns together lead to, among the
    /// directions with little or no curvature, and whether all were tried.
    /// Without modes, the axes of columns take their place.
    pub(super) fn jointly(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        modes: Option<&Modes>,
    ) -> Result<(Option<Vec<f64>>, bool)> {
        // The search in other units can only refute the point.
        let units = self.bending(c, face);
        let small = face.scale.len() <= DENSE;
        // The axes leave the equations, but the modes lie on them.
        let beside = if modes.is_none() && small && self.is_held(c, at, face, units.as_deref()) {
            Some(self.modes(p, c, at, face)?).filter(|modes| !modes.sampled)
        } else {
            None
        };
        let modes = modes.or(beside.as_ref());
        let mut work = 0;
        let (found, all) = self.jointly_in(p, c, at, face, modes, None, &mut work)?;
        if found.is_some() || !small {
            return Ok((found, all));
        }
        let again = units.map(|units| {
            let units = Some(units.as_slice());
            self.jointly_in(p, c, at, face, modes, units, &mut work)
        });
        self.time_left()?;
        Ok((again.and_then(|found| found.ok()?.0), all))
    }

    /// One search, in the scale of the columns or in other units.
    #[allow(clippy::too_many_arguments)]
    fn jointly_in(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        modes: Option<&Modes>,
        other: Option<&[f64]>,
        work: &mut usize,
    ) -> Result<(Option<Vec<f64>>, bool)> {
        let units = other.unwrap_or(&face.scale);
        let (mut soft, positive) = match modes {
            Some(modes) => soften(modes, units),
            None => (self.soft_axes(c, at, face, units), Vec::new()),
        };
        if soft.len() < 2 {
            return Ok((None, true));
        }
        if other.is_some() {
            *work += 2 * soft.len().pow(2) * units.len();
            if *work > WORK {
                return Ok((None, false));
            }
            soft = orthogonal(&soft, units);
        }
        let groups = self.groups(other.is_some());
        let (flat, all) = self.downhill(c, face, units, &soft, groups, work);
        let modes = Modes {
            positive,
            flat,
            sampled: true,
            lenient: true,
            lower: true,
            ..Default::default()
        };
        Ok((self.probe(p, c, at, face, &modes)?.descent, all))
    }

    /// The axes of columns with little curvature that no binding row holds.
    /// Where all curvature is positive, only these can hide a flat point
    /// a little beside the candidate.
    fn soft_axes(
        &mut self,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        units: &[f64],
    ) -> Vec<Vec<f64>> {
        let n = c.primal.len();
        if n > DENSE {
            return Vec::new();
        }
        let (soft, held) = (self.soft(c, at, face, units), self.held(at, face));
        let axis = |j: usize| {
            let mut d = vec![0.; n];
            d[j] = units[j];
            d
        };
        let axes = (0..n).filter(|&j| soft[j] && !held[j]);
        axes.map(axis).collect()
    }

    /// Whether two columns with little curvature share a term, and a binding
    /// row holds one of them.
    fn is_held(&mut self, c: &Candidate, at: &Primal, face: &Face, units: Option<&[f64]>) -> bool {
        let mut soft = self.soft(c, at, face, &face.scale);
        if let Some(units) = units {
            let other = self.soft(c, at, face, units);
            soft.iter_mut().zip(other).for_each(|(a, b)| *a |= b);
        }
        let held = self.held(at, face);
        self.problem.hessian.iter().any(|&[i, j]| {
            let (i, j) = (i as usize, j as usize);
            i != j && soft[i] && soft[j] && (held[i] || held[j])
        })
    }

    /// The columns with little curvature that share terms with others.
    fn soft(&mut self, c: &Candidate, at: &Primal, face: &Face, units: &[f64]) -> Vec<bool> {
        let n = c.primal.len();
        let mut soft = vec![false; n];
        let Ok(h) = self.hessian(&c.primal, &c.multipliers, &face.pinned) else {
            return soft;
        };
        for &[i, j] in self.problem.hessian.iter().filter(|[i, j]| i != j) {
            (soft[i as usize], soft[j as usize]) = (true, true);
        }
        let sums = self.sums(&h, units);
        for (j, soft) in soft.iter_mut().enumerate() {
            *soft &= !face.pinned[j] && sums[j] <= WEAK;
        }
        if let Some((_, k, _)) = self.explicit_objective(at) {
            soft[k] = false;
        }
        soft
    }

    /// The columns of binding rows, without the one that defines the objective.
    fn held(&self, at: &Primal, face: &Face) -> Vec<bool> {
        let own = self.explicit_objective(at).map(|(i, ..)| i);
        let mut held = vec![false; face.scale.len()];
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            let i = i as usize;
            held[j as usize] |= v != 0. && face.near[i] && own != Some(i);
        }
        held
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
