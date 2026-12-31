//! Sparse symmetric factorization P K P' = L D L' with the number of
//! negative eigenvalues of K. Pivots of one or two rows follow the least
//! fill, and rows that meet very many others come last. No pivot has to
//! be stable: a running error analysis bounds the difference between K
//! and the product of the factors, so that the caller can judge it. What is
//! left once most entries are filled goes on as a dense block.
use std::collections::{BTreeMap, BTreeSet};

/// The entries of a row in order. A tree suits a long row that few pivots
/// reach, a list the part of the matrix that fills up.
enum Row {
    Tree(BTreeMap<usize, f64>),
    List(Vec<(usize, f64)>),
}

/// Entries in order that the walk over a row passes per entry changed.
const PASSED: usize = 8;

impl Row {
    fn len(&self) -> usize {
        match self {
            Self::Tree(row) => row.len(),
            Self::List(row) => row.len(),
        }
    }

    fn get(&self, j: usize) -> f64 {
        match self {
            Self::Tree(row) => row.get(&j).copied(),
            Self::List(row) => row.binary_search_by_key(&j, |e| e.0).ok().map(|k| row[k].1),
        }
        .unwrap_or(0.)
    }

    fn remove(&mut self, j: usize) -> f64 {
        match self {
            Self::Tree(row) => row.remove(&j),
            Self::List(row) => {
                let found = row.binary_search_by_key(&j, |e| e.0);
                found.ok().map(|k| row.remove(k).1)
            }
        }
        .unwrap_or(0.)
    }

    fn each(&self, mut visit: impl FnMut(usize, f64)) {
        match self {
            Self::Tree(row) => row.iter().for_each(|(&j, &v)| visit(j, v)),
            Self::List(row) => row.iter().for_each(|&(j, v)| visit(j, v)),
        }
    }

    /// Give the entries at `places`, which are in order, new values.
    fn change(&mut self, places: &[(usize, [f64; 2])], mut new: impl FnMut(usize, f64) -> f64) {
        if let Self::Tree(row) = self {
            if places.len() * PASSED < row.len() {
                for (m, (s, _)) in places.iter().enumerate() {
                    let slot = row.entry(*s).or_insert(0.);
                    *slot = new(m, *slot);
                }
                return;
            }
            *self = Self::List(std::mem::take(row).into_iter().collect());
        }
        let Self::List(row) = self else { return };
        let old = std::mem::take(row);
        row.reserve_exact(old.len() + places.len());
        let mut old = old.into_iter().peekable();
        for (m, &(s, _)) in places.iter().enumerate() {
            while let Some(e) = old.next_if(|e| e.0 < s) {
                row.push(e);
            }
            let v = old.next_if(|e| e.0 == s).map_or(0., |e| e.1);
            row.push((s, new(m, v)));
        }
        row.extend(old);
    }
}

const EPS: f64 = f64::EPSILON;
/// A pivot within this factor of its column keeps the growth small.
const THRESHOLD: f64 = 0.01;
/// An update takes this part of its time in a dense block.
const CHEAP: usize = 8;
/// Rows from which on a dense block pays off, if half of it is filled.
const BLOCK: usize = 256;
/// Rows that may always be looked at for a pivot.
const LOOK: usize = 400;
/// A longer search may take one part in so many of the update.
const SEARCH: usize = 8;

/// Whether the growth is too large, the growth, the fill, the pivot.
type Choice = (bool, f64, usize, (usize, Option<usize>));

/// How much a block of two can enlarge entries, beside others up to u and v.
fn growth([a, b, c]: [f64; 3], u: f64, v: f64) -> f64 {
    let det = (a * c - b * b).abs();
    ((c.abs() * u + b.abs() * v) / det).max((b.abs() * u + a.abs() * v) / det)
}

struct Pivot {
    /// One index, or two for a block.
    at: (usize, Option<usize>),
    inverse: [f64; 3],
    /// The factors of the rows eliminated later.
    below: Vec<(usize, [f64; 2])>,
}

impl Pivot {
    /// The pivot [a, b; b, c] at `at` and its negative eigenvalues. None if
    /// it is singular.
    fn new(at: (usize, Option<usize>), [a, b, c]: [f64; 3]) -> Option<(Self, usize)> {
        let det = a * c - b * b;
        if !det.is_finite() || det.abs() <= 1e-12 * ((a * c).abs() + b * b) {
            return None;
        }
        let negative = match at.1 {
            None => usize::from(a < 0.),
            Some(_) if det < 0. => 1,
            Some(_) => 2 * usize::from(a + c < 0.),
        };
        let pivot = Self {
            at,
            inverse: [c / det, -b / det, a / det],
            below: Vec::new(),
        };
        Some((pivot, negative))
    }

    /// The factors of a row with the entries u and v, and what the products
    /// of the factors miss of them.
    fn row(&self, [a, b, c]: [f64; 3], [u, v]: [f64; 2]) -> ([f64; 2], [f64; 2]) {
        let [d, e, f] = self.inverse;
        let l = [d * u + e * v, e * u + f * v];
        let miss = |x: f64, p: f64, q: f64| {
            let (s, t) = (l[0] * p, l[1] * q);
            (x - (s + t)).abs() + 4. * EPS * (s.abs() + t.abs() + x.abs())
        };
        let pair = self.at.1.is_some();
        (l, [miss(u, a, b), if pair { miss(v, b, c) } else { 0. }])
    }
}

pub(in crate::nonlinear) struct Factors {
    pivots: Vec<Pivot>,
    pub negative: usize,
    /// For the difference E of K and the product, x'Ex is at most the
    /// sum of these errors times the squares of x.
    pub error: Vec<f64>,
}

/// The matrix during elimination, both triangles, and its row lengths.
struct Matrix {
    rows: Vec<Row>,
    lengths: BTreeSet<(usize, usize)>,
    /// A row of a budget meets so many others that an early pivot in it
    /// would fill the matrix.
    long: Vec<bool>,
}

impl Matrix {
    /// Where a row stands in the order of the lengths.
    fn key(&self, i: usize) -> (usize, usize) {
        let late = if self.long[i] { self.rows.len() } else { 0 };
        (self.rows[i].len() + late, i)
    }

    fn diagonal(&self, i: usize) -> f64 {
        self.rows[i].get(i)
    }

    /// The largest entry of a row beside its diagonal and one column. A
    /// long row counts only among its own kind.
    fn largest(&self, i: usize, but: Option<usize>) -> (f64, usize) {
        let mut best = (0., i);
        self.rows[i].each(|j, v| {
            let counts = j != i && Some(j) != but && (self.long[i] || !self.long[j]);
            if counts && v.abs() > best.0 {
                best = (v.abs(), j);
            }
        });
        best
    }

    /// A pivot that starts at row i, its growth, and its fill. `tops` keeps
    /// the largest entries of the partners seen so far.
    fn candidate(
        &self,
        i: usize,
        tops: &mut BTreeMap<usize, [(f64, usize); 2]>,
    ) -> Option<(f64, usize, Option<usize>)> {
        let (d, (peak, j)) = (self.diagonal(i).abs(), self.largest(i, None));
        let length = self.rows[i].len();
        let single = (d > 0.).then_some((peak / d, length * length, None));
        if single.is_some_and(|(growth, ..)| growth * THRESHOLD <= 1.) || peak == 0. {
            return single;
        }
        let (a, b, c) = (self.diagonal(i), self.rows[i].get(j), self.diagonal(j));
        // Many short rows can share one long partner.
        let top = tops.entry(j).or_insert_with(|| {
            let first = self.largest(j, None);
            [first, self.largest(j, Some(first.1))]
        });
        let beside = if top[0].1 == i { top[1].0 } else { top[0].0 };
        let growth = growth([a, b, c], self.largest(i, Some(j)).0, beside);
        let both = length + self.rows[j].len();
        let pair = growth.is_finite().then_some((growth, both * both, Some(j)));
        match (single, pair) {
            (Some(s), Some(p)) if s.0 < p.0 => Some(s),
            (s, p) => p.or(s),
        }
    }

    /// The next pivot. `work` grows by what a long search costs.
    fn choose(&self, work: &mut usize) -> Option<(usize, Option<usize>)> {
        let mut best: Option<Choice> = None;
        let (mut tops, mut seen) = (BTreeMap::new(), 0);
        for (tried, &(_, i)) in self.lengths.iter().enumerate() {
            // Several short rows can all need the same long partner.
            // Taking that pair connects its entire neighbourhood. Keep
            // looking if even the best stable pair is much wider than
            // the next two rows. Small fronts cost little either way.
            let width = (2 * self.rows[i].len()).max(32);
            let within = |width| best.is_some_and(|b| b.2 <= width * width);
            let settled = within(width) && best.is_some_and(|b| !b.0);
            // All of them may want it. Then the search goes on as long as it
            // costs little beside the update by the best pivot so far. Two
            // rows of about the same length are no reason to go on.
            let costly = within(2 * width) || best.is_none_or(|b| SEARCH * seen > b.2);
            if tried >= LOOK && costly || tried >= 8 && settled {
                break;
            }
            if tried >= LOOK {
                seen += self.rows[i].len();
            }
            let Some((growth, fill, j)) = self.candidate(i, &mut tops) else {
                continue;
            };
            let wild = growth * THRESHOLD > 1.;
            let better = best.is_none_or(|b| match (wild, b.0) {
                (false, false) => fill < b.2,
                (true, true) => growth < b.1,
                _ => !wild,
            });
            if better {
                best = Some((wild, growth, fill, (i, j)));
            }
        }
        *work += seen;
        best.map(|b| b.3)
    }

    /// Take a row out, together with its mirror entries.
    fn take(&mut self, i: usize) -> Row {
        self.lengths.remove(&self.key(i));
        let row = std::mem::replace(&mut self.rows[i], Row::List(Vec::new()));
        row.each(|j, _| {
            if j != i {
                self.lengths.remove(&self.key(j));
                self.rows[j].remove(i);
                self.lengths.insert(self.key(j));
            }
        });
        row
    }
}

/// The lower triangle of what is left of the matrix, row by row. The last
/// row takes the place of one that is eliminated.
struct Block {
    size: usize,
    values: Vec<f64>,
    /// Where each row stands in the matrix.
    rows: Vec<usize>,
}

impl Block {
    /// None as long as the rest is small or sparse.
    fn new(k: &Matrix) -> Option<Self> {
        let size = k.lengths.len();
        let entries = || {
            k.lengths
                .iter()
                .map(|&(_, i)| k.rows[i].len())
                .sum::<usize>()
        };
        if size < BLOCK || 2 * entries() < size * size {
            return None;
        }
        let mut rows: Vec<_> = k.lengths.iter().map(|&(_, i)| i).collect();
        rows.sort_unstable();
        let mut place = vec![0; k.rows.len()];
        for (n, &i) in rows.iter().enumerate() {
            place[i] = n;
        }
        let mut values = vec![0.; size * size];
        for (n, &i) in rows.iter().enumerate() {
            k.rows[i].each(|j, v| {
                if place[j] <= n {
                    values[n * size + place[j]] = v;
                }
            });
        }
        Some(Self { size, values, rows })
    }

    fn get(&self, i: usize, j: usize) -> f64 {
        self.values[i.max(j) * self.size + i.min(j)]
    }

    /// The largest entry of a row beside its diagonal and one column.
    fn largest(&self, i: usize, but: Option<usize>) -> (f64, usize) {
        let mut best = (0., i);
        for j in (0..self.rows.len()).filter(|&j| j != i && Some(j) != but) {
            let v = self.get(i, j).abs();
            if v > best.0 {
                best = (v, j);
            }
        }
        best
    }

    /// The first pivot with little growth, or the one with the least.
    fn choose(&self) -> Option<(usize, Option<usize>)> {
        let mut best: Option<(f64, usize, Option<usize>)> = None;
        for i in (0..self.rows.len()).rev().take(LOOK) {
            let (d, (peak, j)) = (self.get(i, i), self.largest(i, None));
            let single = if d == 0. {
                f64::INFINITY
            } else {
                peak / d.abs()
            };
            let mut offers = vec![(single, None)];
            if single * THRESHOLD > 1. && peak > 0. {
                let block = [d, self.get(i, j), self.get(j, j)];
                let (u, v) = (self.largest(i, Some(j)).0, self.largest(j, Some(i)).0);
                offers.push((growth(block, u, v), Some(j)));
            }
            for (growth, j) in offers {
                if growth.is_finite() && best.is_none_or(|b| growth < b.0) {
                    best = Some((growth, i, j));
                }
            }
            if best.is_some_and(|b| b.0 * THRESHOLD <= 1.) {
                break;
            }
        }
        best.map(|b| (b.1, b.2))
    }

    /// Take a row out and return its other entries.
    fn take(&mut self, i: usize) -> Vec<f64> {
        let last = self.rows.len() - 1;
        let mut row: Vec<_> = (0..=last).map(|j| self.get(i, j)).collect();
        row.swap_remove(i);
        for j in 0..last {
            let v = if j == i {
                self.get(last, last)
            } else {
                self.get(last, j)
            };
            self.values[i.max(j) * self.size + i.min(j)] = v;
        }
        self.rows.swap_remove(i);
        row
    }

    /// Eliminate all rows, and count the negative eigenvalues.
    fn eliminate(
        mut self,
        pivots: &mut Vec<Pivot>,
        error: &mut [f64],
        mut work: usize,
        late: impl Fn(usize) -> bool,
    ) -> Option<usize> {
        let mut negative = 0;
        let mut errors: Vec<_> = self.rows.iter().map(|&i| error[i]).collect();
        while !self.rows.is_empty() {
            if late(work) {
                return None;
            }
            let (mut i, j) = self.choose()?;
            let at = (self.rows[i], j.map(|j| self.rows[j]));
            let a = self.get(i, i);
            let (b, c) = j.map_or((0., 1.), |j| (self.get(i, j), self.get(j, j)));
            let (mut pivot, minus) = Pivot::new(at, [a, b, c])?;
            negative += minus;
            let mut first = self.take(i);
            let mut own = [errors.swap_remove(i), 0.];
            let second = if let Some(mut j) = j {
                // The last row has moved to the place of the first one.
                if j == self.rows.len() {
                    j = i;
                }
                first.swap_remove(j);
                i = j;
                own[1] = errors.swap_remove(i);
                self.take(i)
            } else {
                vec![0.; first.len()]
            };
            let old = [first, second];
            let n = self.rows.len();
            let mut cost = [vec![0.; n], vec![0.; n]];
            let mut factors = Vec::with_capacity(n);
            for r in 0..n {
                let (l, e) = pivot.row([a, b, c], [old[0][r], old[1][r]]);
                errors[r] += e[0] + e[1];
                for s in 0..2 {
                    own[s] += e[s];
                    cost[s][r] = 4. * EPS * old[s][r].abs() + 2. * e[s];
                }
                factors.push(l);
            }
            error[at.0] = own[0];
            if let Some(j) = at.1 {
                error[j] = own[1];
            }
            let mut change = vec![0.; n];
            for (r, &l) in factors.iter().enumerate().filter(|(_, l)| **l != [0.; 2]) {
                let row = &mut self.values[r * self.size..][..=r];
                let change = &mut change[..=r];
                update(row, change, l, &old, &cost);
                for (e, c) in errors.iter_mut().zip(&change[..r]) {
                    *e += c;
                }
                errors[r] += sum(change);
            }
            work += n * n / CHEAP;
            let rows = self.rows.iter().zip(factors);
            pivot.below = rows
                .filter(|(_, l)| *l != [0.; 2])
                .map(|(&r, l)| (r, l))
                .collect();
            pivots.push(pivot);
        }
        Some(negative)
    }
}

/// Subtract the products of the factors l of a row and the entries of the
/// pivot, and note what this adds to the error. `cost` is what each entry
/// adds per unit of its factor.
fn update(
    row: &mut [f64],
    change: &mut [f64],
    l: [f64; 2],
    old: &[Vec<f64>; 2],
    cost: &[Vec<f64>; 2],
) {
    let n = row.len();
    let (u, v) = (&old[0][..n], &old[1][..n]);
    let (e, f) = (&cost[0][..n], &cost[1][..n]);
    let change = &mut change[..n];
    let size = [l[0].abs(), l[1].abs()];
    for s in 0..n {
        let new = row[s] - (l[0] * u[s] + l[1] * v[s]);
        row[s] = new;
        change[s] = size[0] * e[s] + size[1] * f[s] + 4. * EPS * new.abs();
    }
}

/// The sum in four parts, which a processor adds at the same time.
fn sum(v: &[f64]) -> f64 {
    let mut parts = [0.; 4];
    for four in v.chunks(4) {
        for (p, x) in parts.iter_mut().zip(four) {
            *p += x;
        }
    }
    parts.iter().sum()
}

/// None if the matrix is singular or not finite, or if `late` ends it after
/// so many updates of one entry. Each entry (i, j) stands for (j, i) as well, once.
pub(in crate::nonlinear) fn factor(
    size: usize,
    entries: impl Iterator<Item = (usize, usize, f64)>,
    late: impl Fn(usize) -> bool,
) -> Option<Factors> {
    let mut rows = vec![BTreeMap::new(); size];
    // The sums of the absolute errors in each row.
    let mut error = vec![0.; size];
    for (i, j, v) in entries {
        if !v.is_finite() {
            return None;
        }
        for (a, b) in [(i, j), (j, i)].into_iter().take(1 + usize::from(i != j)) {
            let slot = rows[a].entry(b).or_insert(0.);
            *slot += v;
            error[a] += 8. * EPS * (v.abs() + slot.abs());
        }
    }
    let limit = 16 + 10 * size.isqrt();
    let long = rows.iter().map(|r| r.len() > limit).collect();
    let mut k = Matrix {
        rows: rows.into_iter().map(Row::Tree).collect(),
        lengths: BTreeSet::new(),
        long,
    };
    k.lengths = (0..size).map(|i| k.key(i)).collect();
    let (mut pivots, mut negative, mut work) = (Vec::with_capacity(size), 0, 0);
    while !k.lengths.is_empty() {
        if pivots.len() % 16 == 0 {
            if late(work) {
                return None;
            }
            if let Some(block) = Block::new(&k) {
                negative += block.eliminate(&mut pivots, &mut error, work, &late)?;
                break;
            }
        }
        let (i, j) = k.choose(&mut work)?;
        let mut first = k.take(i);
        let a = first.remove(i);
        let (second, b, c) = if let Some(j) = j {
            let mut second = k.take(j);
            let c = second.remove(j);
            (second, first.remove(j), c)
        } else {
            // A unit row takes the place of the missing one.
            (Row::List(Vec::new()), 0., 1.)
        };
        let (mut pivot, minus) = Pivot::new((i, j), [a, b, c])?;
        negative += minus;
        let mut old = BTreeMap::<usize, [f64; 2]>::new();
        for (side, row) in [first, second].into_iter().enumerate() {
            row.each(|r, v| old.entry(r).or_default()[side] = v);
        }
        // K = L P L' at [r, i] and [r, j] except for a computed error.
        let mut below = Vec::with_capacity(old.len());
        let mut missed = Vec::with_capacity(old.len());
        for (&r, &[u, v]) in &old {
            let (l, e) = pivot.row([a, b, c], [u, v]);
            error[r] += e[0] + e[1];
            error[i] += e[0];
            if let Some(j) = j {
                error[j] += e[1];
            }
            k.lengths.remove(&k.key(r));
            below.push((r, l));
            missed.push(e);
        }
        work += old.len() * old.len();
        let old = old.into_values().collect::<Vec<_>>();
        for (n, &(r, l)) in below.iter().enumerate() {
            let mut sum = error[r];
            k.rows[r].change(&below, |m, before| {
                // The entries at (r, s) and (s, r) come from the same
                // numbers, so that the matrix stays symmetric.
                let (l, old, missed) = if m <= n {
                    (l, old[m], missed[m])
                } else {
                    (below[m].1, old[n], missed[n])
                };
                let (p, q) = (l[0] * old[0], l[1] * old[1]);
                let new = before - (p + q);
                sum += 4. * EPS * (p.abs() + q.abs() + new.abs())
                    + 2. * (l[0].abs() * missed[0] + l[1].abs() * missed[1]);
                new
            });
            error[r] = sum;
        }
        for &(r, _) in &below {
            k.lengths.insert(k.key(r));
        }
        pivot.below = below;
        pivots.push(pivot);
    }
    error.iter_mut().for_each(|e| *e *= 2.);
    error.iter().all(|e| e.is_finite()).then_some(Factors {
        pivots,
        negative,
        error,
    })
}

impl Factors {
    pub(in crate::nonlinear) fn solve(&self, mut x: Vec<f64>) -> Vec<f64> {
        for p in &self.pivots {
            let (u, v) = (x[p.at.0], p.at.1.map_or(0., |j| x[j]));
            for &(r, l) in &p.below {
                x[r] -= l[0] * u + l[1] * v;
            }
        }
        for p in self.pivots.iter().rev() {
            let (u, v) = (x[p.at.0], p.at.1.map_or(0., |j| x[j]));
            let [a, b, c] = p.inverse;
            let (mut y, mut z) = (a * u + b * v, b * u + c * v);
            for &(r, l) in &p.below {
                y -= l[0] * x[r];
                z -= l[1] * x[r];
            }
            x[p.at.0] = y;
            if let Some(j) = p.at.1 {
                x[j] = z;
            }
        }
        x
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entries(k: &[Vec<f64>]) -> impl Iterator<Item = (usize, usize, f64)> {
        k.iter()
            .enumerate()
            .flat_map(|(i, r)| (0..=i).map(move |j| (i, j, r[j])))
            .filter(|e| e.2 != 0.)
    }

    #[test]
    fn short_rows_need_not_force_a_long_partner() {
        // The first forty rows want to pivot with the central row.
        // The next two can pivot on their own and create no fill.
        let mut entries = vec![(42, 42, 1.)];
        for i in 0..42 {
            entries.push((i, i, if i < 40 { 1e-5 } else { 1. }));
            entries.push((i, 42, 1.));
        }
        let f = factor(43, entries.into_iter(), |_| false).unwrap();
        assert_eq!(f.negative, 1);
        assert_eq!(f.pivots[0].at, (40, None));
        assert_eq!(f.pivots[1].at, (41, None));
    }

    #[test]
    fn the_search_for_a_pivot_goes_past_many_rows_with_one_partner() {
        // Four such rows in the middle, each with fewer neighbours than a
        // long row, but with more of them together than are always tried.
        let (n, few) = (1200, 1200 / 4);
        assert!(n > LOOK);
        let mut entries: Vec<_> = (n..n + 6).map(|i| (i, i, 1.)).collect();
        entries.extend((0..n).map(|i| (i, i, 1e-5)));
        entries.extend((0..n).map(|i| (i, n + 2 + i / few, 1.)));
        entries.extend((n..n + 2).map(|i| (i, n + 2, 1.)));
        let f = factor(n + 6, entries.into_iter(), |_| false).unwrap();
        assert_eq!(f.pivots[0].at, (n, None));
        assert_eq!(f.pivots[1].at, (n + 1, None));
        assert_eq!(f.negative, 4);
    }

    #[test]
    fn inertia_counts_blocks_and_zero_diagonals() {
        // A saddle: positive curvature on the tangent space only.
        let k = vec![vec![1., 0., 1.], vec![0., -3., 2.], vec![1., 2., 0.]];
        let f = factor(3, entries(&k), |_| false).unwrap();
        // On the line x = -2y the curvature is 4 - 3 = 1.
        assert_eq!(f.negative, 1);
        assert!(f.error.iter().all(|&e| e < 1e-13), "{:?}", f.error);
        let x = f.solve(vec![1., 2., 3.]);
        for (row, want) in k.iter().zip([1., 2., 3.]) {
            let got = row.iter().zip(&x).map(|(a, b)| a * b).sum::<f64>();
            assert!((got - want).abs() < 1e-12);
        }
        let k = vec![vec![1., 0., 1.], vec![0., -5., 2.], vec![1., 2., 0.]];
        assert_eq!(factor(3, entries(&k), |_| false).unwrap().negative, 2);
        let singular = vec![vec![1., 1.], vec![1., 1.]];
        assert!(factor(2, entries(&singular), |_| false).is_none());
    }

    #[test]
    fn a_dense_block_counts_as_the_sparse_rows_do() {
        // As many equations as columns, each with a small curvature.
        let n = 200;
        for d in [1e-6, -1e-6] {
            let slope = |i: usize, j: usize| {
                (((i * j + i) % 17) as f64) / 17. + if i == j { 9. } else { 0. }
            };
            let across = (0..n).flat_map(|i| (0..n).map(move |j| (n + i, j, slope(i, j))));
            let own = (0..2 * n).map(|i| (i, i, if i < n { d } else { 0. }));
            let f = factor(2 * n, across.chain(own), |_| false).unwrap();
            assert_eq!(f.negative, n, "{d}");
            let x = f.solve((0..2 * n).map(|i| (i % 5) as f64).collect());
            for i in 0..n {
                let got: f64 = (0..n).map(|j| slope(i, j) * x[j]).sum();
                assert!((got - ((n + i) % 5) as f64).abs() < 1e-9, "{i} {got}");
            }
        }
        // The work of the block counts as well.
        let full =
            || (0..300).flat_map(|i| (0..=i).map(move |j| (i, j, if i == j { 9. } else { 0.01 })));
        assert!(factor(300, full(), |_| false).is_some());
        assert!(factor(300, full(), |work| work > 1_000_000 / CHEAP).is_none());
    }

    #[test]
    fn the_error_bound_covers_the_difference_of_the_factors() {
        // A fixed sequence of numbers of very different sizes.
        let mut seed = 1u64;
        let mut next = || {
            seed = seed
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1_442_695_040_888_963_407);
            (seed >> 33) as f64 / (1u64 << 31) as f64
        };
        // The second kind goes on as a dense block.
        let kinds = std::iter::repeat_n((12, 0.4), 50).chain([(270, 0.8); 2]);
        for (n, filled) in kinds {
            let mut k = vec![vec![0.; n]; n];
            for (i, j) in (0..n).flat_map(|i| (0..=i).map(move |j| (i, j))) {
                if next() < filled {
                    let v = (next() - 0.5) * 10f64.powf(8. * next() - 4.);
                    k[i][j] = v;
                    k[j][i] = v;
                }
            }
            let Some(f) = factor(n, entries(&k), |_| false) else {
                assert!(n < BLOCK);
                continue;
            };
            let mut low = vec![vec![0.; n]; n];
            let mut mid = vec![vec![0.; n]; n];
            for p in &f.pivots {
                let cols = [Some(p.at.0), p.at.1];
                let [a, b, c] = p.inverse;
                let det = if p.at.1.is_some() { a * c - b * b } else { a };
                let block = if p.at.1.is_some() {
                    [[c / det, -b / det], [-b / det, a / det]]
                } else {
                    [[1. / a, 0.], [0., 0.]]
                };
                for (s, i) in cols.iter().enumerate() {
                    let Some(i) = *i else { continue };
                    low[i][i] = 1.;
                    for &(r, l) in &p.below {
                        low[r][i] = l[s];
                    }
                    for (t, j) in cols.iter().enumerate() {
                        if let Some(j) = *j {
                            mid[i][j] = block[s][t];
                        }
                    }
                }
            }
            let mul = |a: &[Vec<f64>], b: &[Vec<f64>]| {
                let mut c = vec![vec![0.; n]; n];
                for i in 0..n {
                    for l in 0..n {
                        for j in 0..n {
                            c[i][j] += a[i][l] * b[l][j];
                        }
                    }
                }
                c
            };
            let up = (0..n)
                .map(|i| (0..n).map(|j| low[j][i]).collect())
                .collect::<Vec<_>>();
            let got = mul(&mul(&low, &mid), &up);
            for i in 0..n {
                let miss = (0..n).map(|j| (got[i][j] - k[i][j]).abs()).sum::<f64>();
                // The product and the block here have rounding of their own.
                assert!(miss <= 3. * f.error[i] + 1e-300, "{miss} {}", f.error[i]);
            }
            let error = f.error.iter().copied().fold(0., f64::max);
            if let Ok(e) = opengams_native::dense::symmetric(k.concat(), n)
                && e.values.iter().all(|v| v.abs() > error)
            {
                assert_eq!(f.negative, e.values.iter().filter(|v| **v < 0.).count());
            }
        }
    }
}
