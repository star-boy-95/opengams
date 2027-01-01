//! Search for a way down that only several columns have together. No column
//! and no pair of them shows it at a point such as the origin of a sum of
//! fourth powers less `sqr(x)*y*w`.
use super::geometry::{Mode, Modes, add_to};
use super::{
    Candidate, DENSE, Face, Found, LONG, MISSING, Primal, Problem, Result, SQRT_2, System, ulp,
};
use std::collections::{BTreeMap, BTreeSet};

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
/// Seconds for a search that no verdict needs, and its part of what is left.
/// The tests are about what it finds, also on a busy computer.
const LEAST: f64 = if cfg!(test) { 60. } else { 0.2 };
const MOST: f64 = if cfg!(test) { 60. } else { 1. };
const SHARE: f64 = 0.25;
/// Most directions that go on to the test with feasible points.
const FOUND: usize = 4;

/// The entries of a direction that are not zero.
pub(in crate::nonlinear) type Sparse = Vec<(usize, f64)>;

/// The directions with little or no curvature in these units, and the modes
/// with more. A search ends a little beside a saddle, where a column on its
/// own already bends up weakly. To follow that curve would lead away.
fn soften(modes: &Modes, units: &[f64]) -> (Vec<Sparse>, Vec<Mode>) {
    let bends = |m: &&Mode| {
        let squares = m.vector.iter().zip(units).map(|(a, u)| (a / u).powi(2));
        m.value > WEAK * squares.sum::<f64>()
    };
    let (positive, weak): (Vec<_>, Vec<_>) = modes.positive.iter().partition(bends);
    let weak = weak.into_iter().map(|m| &m.vector);
    let soft = modes.flat.iter().chain(weak).map(|v| {
        let entries = v.iter().copied().enumerate();
        entries.filter(|(_, a)| *a != 0.).collect()
    });
    (soft.collect(), positive.into_iter().cloned().collect())
}

/// The product with a direction in these units.
fn product(u: &Sparse, v: &[f64], units: &[f64]) -> f64 {
    let terms = u.iter().map(|&(j, a)| a / units[j] * (v[j] / units[j]));
    terms.sum()
}

fn add(d: &mut [f64], u: &Sparse, factor: f64) {
    for &(j, a) in u {
        d[j] += factor * a;
    }
}

/// How much of each column the flat directions hold, from 0 to 1.
fn parts(flat: &[Sparse], units: &[f64]) -> Vec<f64> {
    let mut parts = vec![0.; units.len()];
    for &(j, a) in flat.iter().flatten() {
        parts[j] += (a / units[j]).powi(2);
    }
    parts
}

/// The same directions, orthogonal and of length 1 in other units.
/// None if the time is over.
fn orthogonal(flat: Vec<Sparse>, units: &[f64], in_time: impl Fn() -> bool) -> Option<Vec<Sparse>> {
    let mut out: Vec<Sparse> = Vec::with_capacity(flat.len());
    let mut v = vec![0.; units.len()];
    for u in flat {
        if !in_time() {
            return None;
        }
        v.fill(0.);
        add(&mut v, &u, 1.);
        let length = |v: &[f64]| {
            let squares = v.iter().zip(units).map(|(a, u)| (a / u).powi(2));
            squares.sum::<f64>().sqrt()
        };
        let whole = length(&v);
        // Once more removes what rounding left of the others.
        for _ in 0..2 {
            for u in &out {
                let part = product(u, &v, units);
                add(&mut v, u, -part);
            }
        }
        let rest = length(&v);
        if rest > 1e-9 * whole {
            let entries = v.iter().enumerate().filter(|(_, a)| **a != 0.);
            out.push(entries.map(|(j, a)| (j, a / rest)).collect());
        }
    }
    Some(out)
}

/// The directions along which the rows, sparse and in units, do not change.
/// None if the time is over.
pub(in crate::nonlinear) fn null_space(
    mut rows: Vec<Sparse>,
    columns: &[usize],
    in_time: impl Fn() -> bool,
) -> Option<Vec<Sparse>> {
    let place = |j: usize| columns.binary_search(&j).ok();
    let n = columns.len();
    let mut a = vec![0.; rows.len() * n];
    for (row, dense) in rows.iter_mut().zip(a.chunks_mut(n)) {
        let most = row.iter().map(|(_, v)| v.abs()).fold(0., f64::max);
        for (j, v) in row.drain(..) {
            if let Some(k) = place(j) {
                dense[k] = v / most;
            }
        }
    }
    let m = rows.len();
    let mut pivots: Vec<(usize, usize)> = Vec::new();
    let mut left = vec![true; m];
    let mut free = vec![true; n];
    loop {
        if !in_time() {
            return None;
        }
        // The largest entry that is left keeps the factors small.
        let mut most = (1e-9, 0, 0);
        for i in (0..m).filter(|&i| left[i]) {
            for (k, v) in a[i * n..][..n].iter().enumerate() {
                if free[k] && v.abs() > most.0 {
                    most = (v.abs(), i, k);
                }
            }
        }
        let (size, i, k) = most;
        if size <= 1e-9 {
            break;
        }
        (left[i], free[k]) = (false, false);
        pivots.push((i, k));
        let pivot = a[i * n + k];
        a[i * n..][..n].iter_mut().for_each(|v| *v /= pivot);
        let row = a[i * n..][..n].to_vec();
        for (other, dense) in a.chunks_mut(n).enumerate() {
            let factor = dense[k];
            if other != i && factor != 0. {
                for (v, b) in dense.iter_mut().zip(&row) {
                    *v -= factor * b;
                }
                dense[k] = 0.;
            }
        }
    }
    let direction = |f: usize| {
        let follow = pivots.iter().map(|&(i, k)| (columns[k], -a[i * n + f]));
        let entries = follow.filter(|(_, v)| *v != 0.);
        entries.chain([(columns[f], 1.)]).collect()
    };
    Some((0..n).filter(|&f| free[f]).map(direction).collect())
}

/// The columns that rows connect, each part with its rows.
fn connected(soft: &[bool], rows: Vec<Sparse>) -> Vec<(Vec<usize>, Vec<Sparse>)> {
    fn root(parent: &mut [usize], mut j: usize) -> usize {
        while parent[j] != j {
            parent[j] = parent[parent[j]];
            j = parent[j];
        }
        j
    }
    let mut parent: Vec<usize> = (0..soft.len()).collect();
    for row in &rows {
        for pair in row.windows(2) {
            let (a, b) = (root(&mut parent, pair[0].0), root(&mut parent, pair[1].0));
            parent[a] = b;
        }
    }
    let mut parts: BTreeMap<usize, (Vec<usize>, Vec<Sparse>)> = BTreeMap::new();
    for j in (0..soft.len()).filter(|&j| soft[j]) {
        parts.entry(root(&mut parent, j)).or_default().0.push(j);
    }
    for row in rows {
        let part = root(&mut parent, row[0].0);
        parts.entry(part).or_default().1.push(row);
    }
    parts.into_values().collect()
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
        flat: &[Sparse],
        mut groups: Vec<Vec<usize>>,
        work: &mut usize,
    ) -> (Vec<Vec<f64>>, bool) {
        let n = c.primal.len();
        let mut found: Vec<(f64, Vec<f64>)> = Vec::new();
        let square = |j: usize| units[j].powi(2);
        let within = |v: &[f64]| {
            let mut d = vec![0.; n];
            for u in flat {
                add(&mut d, u, product(u, v, units));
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
        let entries = flat.iter().map(Vec::len).sum::<usize>();
        let turn_work = 4 * entries + 48 * self.problem.jacobian.len();
        // What it finds needs a test, and other units a search as well.
        let rest = 0.5 * self.remaining();
        for start in 0..STARTS {
            for group in &groups {
                if self.remaining() <= rest || *work > WORK {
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
                    // No turn changes more than rounding does.
                    if size.is_nan() || size * AWAY <= noise {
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

    /// A better point from a search that no verdict needs: only what it finds
    /// counts, or why it did not end. It may take about as long as the solve.
    pub(super) fn briefly(
        &mut self,
        search: impl FnOnce(&mut Self) -> Result<(Option<Vec<f64>>, bool)>,
    ) -> Found {
        let (limit, left) = (self.limit.seconds, self.remaining());
        let start = self.started.elapsed().as_secs_f64();
        let own = self.before + start - self.searched;
        let most = own.clamp(LEAST, MOST) - self.searched;
        self.limit.seconds = start + most.min(SHARE * left);
        let found = search(self);
        let late = self.remaining() <= 0.;
        self.limit.seconds = limit;
        self.searched += self.started.elapsed().as_secs_f64() - start;
        match found {
            Ok((None, false)) => Err(LONG),
            Ok((better, _)) => Ok(better),
            Err(_) if late => Err(LONG),
            Err(_) => Err(MISSING),
        }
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
        let mut work = 0;
        let (found, all) = self.jointly_in(p, c, at, face, modes, None, &mut work)?;
        if found.is_some() || face.scale.len() > DENSE {
            return Ok((found, all));
        }
        // The search in other units can only refute the point.
        let again = self.bending(c, face).map(|units| {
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
            None => (self.soft_axes(c, at, face, units, work), Vec::new()),
        };
        if soft.len() < 2 {
            return Ok((None, true));
        }
        if modes.is_none() || other.is_some() {
            let entries = soft.iter().map(Vec::len).sum::<usize>();
            *work += 2 * soft.len() * (entries + units.len());
            if *work > WORK {
                return Ok((None, false));
            }
            match orthogonal(soft, units, || self.remaining() > 0.) {
                Some(flat) => soft = flat,
                None => return Ok((None, false)),
            }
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

    /// The directions of columns with little curvature along the binding rows.
    /// Where all curvature is positive, only these can hide a flat point
    /// a little beside the candidate.
    fn soft_axes(
        &mut self,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        units: &[f64],
        work: &mut usize,
    ) -> Vec<Sparse> {
        let n = c.primal.len();
        let Ok(h) = self.hessian(&c.primal, &c.multipliers, &face.pinned) else {
            return Vec::new();
        };
        if n > DENSE {
            return Vec::new();
        }
        let sums = self.sums(&h, units);
        let own = self.explicit_objective(at);
        let mut soft: Vec<bool> = (0..n)
            .map(|j| !face.pinned[j] && sums[j] <= WEAK && own.is_none_or(|(_, k, _)| j != k))
            .collect();
        // The other columns stay where they are.
        let mut rows = vec![Sparse::new(); face.near.len()];
        let mut others = vec![0_f64; face.near.len()];
        for (&[i, j], &v) in self.problem.jacobian.iter().zip(&at.jac) {
            let (i, j) = (i as usize, j as usize);
            let v = v * units[j];
            if v == 0. || !face.near[i] || own.is_some_and(|(r, ..)| r == i) || face.pinned[j] {
            } else if soft[j] {
                rows[i].push((j, v));
            } else {
                others[i] = others[i].max(v.abs());
            }
        }
        // Of `u =e= sqr(x)`, u hardly moves with x near 0.
        for (row, other) in rows.iter_mut().zip(others) {
            row.retain(|(_, v)| v.abs() > WEAK * other);
        }
        // A row with one column holds it, which may leave one in another.
        let mut again = true;
        while again {
            again = false;
            for row in &mut rows {
                row.retain(|&(j, _)| soft[j]);
                if let [(j, _)] = row[..] {
                    soft[j] = false;
                    row.clear();
                    again = true;
                }
            }
        }
        rows.retain(|row| !row.is_empty());
        let mut shared = vec![false; n];
        for &[i, j] in self.problem.hessian.iter().filter(|[i, j]| i != j) {
            (shared[i as usize], shared[j as usize]) = (true, true);
        }
        // Each connected part on its own is small in most models.
        let mut directions = Vec::new();
        for (columns, rows) in connected(&soft, rows) {
            if !columns.iter().any(|&j| shared[j]) {
                continue;
            }
            *work += rows.len().pow(2) * columns.len();
            if *work > WORK {
                return Vec::new();
            }
            match null_space(rows, &columns, || self.remaining() > 0.) {
                Some(flat) => directions.extend(flat),
                None => return Vec::new(),
            }
        }
        for (j, a) in directions.iter_mut().flatten() {
            *a *= units[*j];
        }
        directions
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_null_space_follows_the_rows() {
        // x = 2y twice, and u + v + w = 0, whose columns are not adjacent.
        let rows = vec![
            vec![(1, 1.), (3, -2.)],
            vec![(1, 3.), (3, -6.)],
            vec![(0, 1.), (2, 1.), (5, 1e6)],
        ];
        let parts = connected(&[true, true, true, true, false, true, true], rows.clone());
        assert_eq!(parts.len(), 3);
        let mut units = vec![1.; 7];
        units[3] = 10.;
        for (columns, own) in parts {
            // One of three columns follows, one of two, and none of one.
            let free = [1, 1, 2][columns.len() - 1];
            let flat = null_space(own, &columns, || true).unwrap();
            let flat = orthogonal(flat, &units, || true).unwrap();
            assert_eq!(flat.len(), free);
            for (k, u) in flat.iter().enumerate() {
                let mut d = vec![0.; 7];
                add(&mut d, u, 1.);
                for row in &rows {
                    let off: f64 = row.iter().map(|&(j, v)| v * d[j]).sum();
                    assert!(off.abs() < 1e-8, "{columns:?} {d:?}");
                }
                for (l, v) in flat.iter().enumerate() {
                    let expected = f64::from(u8::from(k == l));
                    assert!((product(v, &d, &units) - expected).abs() < 1e-12);
                }
            }
        }
    }
}
