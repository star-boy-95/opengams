//! Sparse symmetric factorization P K P' = L D L' with the number of
//! negative eigenvalues of K. Pivots of one or two rows follow the least
//! fill, and rows that meet very many others come last. No pivot has to
//! be stable: a running error analysis bounds the difference between K
//! and the product of the factors, so that the caller can judge it.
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

/// A pivot within this factor of its column keeps the growth small.
const THRESHOLD: f64 = 0.01;
/// Updates of one entry. Beyond it the matrix counts as dense.
const WORK: usize = 60_000_000;

/// Whether the growth is too large, the growth, the fill, the pivot.
type Choice = (bool, f64, usize, (usize, Option<usize>));

struct Pivot {
    /// One index, or two for a block.
    at: (usize, Option<usize>),
    inverse: [f64; 3],
    /// The factors of the rows eliminated later.
    below: Vec<(usize, [f64; 2])>,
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

    /// A pivot that starts at row i, its growth, and its fill.
    fn candidate(&self, i: usize) -> Option<(f64, usize, Option<usize>)> {
        let (d, (peak, j)) = (self.diagonal(i).abs(), self.largest(i, None));
        let length = self.rows[i].len();
        let single = (d > 0.).then_some((peak / d, length * length, None));
        if single.is_some_and(|(growth, ..)| growth * THRESHOLD <= 1.) || peak == 0. {
            return single;
        }
        let (a, b, c) = (self.diagonal(i), self.rows[i].get(j), self.diagonal(j));
        let det = (a * c - b * b).abs();
        let (u, v) = (self.largest(i, Some(j)).0, self.largest(j, Some(i)).0);
        let growth = ((c.abs() * u + b.abs() * v) / det).max((b.abs() * u + a.abs() * v) / det);
        let both = length + self.rows[j].len();
        let pair = growth.is_finite().then_some((growth, both * both, Some(j)));
        match (single, pair) {
            (Some(s), Some(p)) if s.0 < p.0 => Some(s),
            (s, p) => p.or(s),
        }
    }

    fn choose(&self) -> Option<(usize, Option<usize>)> {
        let mut best: Option<Choice> = None;
        for (tried, &(_, i)) in self.lengths.iter().enumerate() {
            // Several short rows can all need the same long partner.
            // Taking that pair connects its entire neighbourhood. Keep
            // looking if even the best stable pair is much wider than
            // the next two rows. Small fronts cost little either way.
            let width = (2 * self.rows[i].len()).max(32);
            let settled = best.is_some_and(|b| !b.0 && b.2 <= width * width);
            if tried >= 400 || tried >= 8 && settled {
                break;
            }
            let Some((growth, fill, j)) = self.candidate(i) else {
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

/// None if the matrix is singular, not finite, or fills up, or if the
/// time is over. Each entry (i, j) stands for (j, i) as well, once.
pub(in crate::nonlinear) fn factor(
    size: usize,
    entries: impl Iterator<Item = (usize, usize, f64)>,
    late: impl Fn() -> bool,
) -> Option<Factors> {
    const EPS: f64 = f64::EPSILON;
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
        if work > WORK || pivots.len() % 64 == 0 && late() {
            return None;
        }
        let (i, j) = k.choose()?;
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
        let det = a * c - b * b;
        if !det.is_finite() || det.abs() <= 1e-12 * ((a * c).abs() + b * b) {
            return None;
        }
        let inverse = [c / det, -b / det, a / det];
        negative += match j {
            None => usize::from(a < 0.),
            Some(_) if det < 0. => 1,
            Some(_) => 2 * usize::from(a + c < 0.),
        };
        let mut old = BTreeMap::<usize, [f64; 2]>::new();
        for (side, row) in [first, second].into_iter().enumerate() {
            row.each(|r, v| old.entry(r).or_default()[side] = v);
        }
        // K = L P L' at [r, i] and [r, j] except for a computed error.
        let mut below = Vec::with_capacity(old.len());
        let mut missed = Vec::with_capacity(old.len());
        for (&r, &[u, v]) in &old {
            let l = [
                inverse[0] * u + inverse[1] * v,
                inverse[1] * u + inverse[2] * v,
            ];
            let miss = |x: f64, p: f64, q: f64| {
                let (s, t) = (l[0] * p, l[1] * q);
                (x - (s + t)).abs() + 4. * EPS * (s.abs() + t.abs() + x.abs())
            };
            let e = [miss(u, a, b), if j.is_some() { miss(v, b, c) } else { 0. }];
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
        pivots.push(Pivot {
            at: (i, j),
            inverse,
            below,
        });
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
        let f = factor(43, entries.into_iter(), || false).unwrap();
        assert_eq!(f.negative, 1);
        assert_eq!(f.pivots[0].at, (40, None));
        assert_eq!(f.pivots[1].at, (41, None));
    }

    #[test]
    fn inertia_counts_blocks_and_zero_diagonals() {
        // A saddle: positive curvature on the tangent space only.
        let k = vec![vec![1., 0., 1.], vec![0., -3., 2.], vec![1., 2., 0.]];
        let f = factor(3, entries(&k), || false).unwrap();
        // On the line x = -2y the curvature is 4 - 3 = 1.
        assert_eq!(f.negative, 1);
        assert!(f.error.iter().all(|&e| e < 1e-13), "{:?}", f.error);
        let x = f.solve(vec![1., 2., 3.]);
        for (row, want) in k.iter().zip([1., 2., 3.]) {
            let got = row.iter().zip(&x).map(|(a, b)| a * b).sum::<f64>();
            assert!((got - want).abs() < 1e-12);
        }
        let k = vec![vec![1., 0., 1.], vec![0., -5., 2.], vec![1., 2., 0.]];
        assert_eq!(factor(3, entries(&k), || false).unwrap().negative, 2);
        let singular = vec![vec![1., 1.], vec![1., 1.]];
        assert!(factor(2, entries(&singular), || false).is_none());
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
        for _ in 0..50 {
            let n = 12;
            let mut k = vec![vec![0.; n]; n];
            for (i, j) in (0..n).flat_map(|i| (0..=i).map(move |j| (i, j))) {
                if next() < 0.4 {
                    let v = (next() - 0.5) * 10f64.powf(8. * next() - 4.);
                    k[i][j] = v;
                    k[j][i] = v;
                }
            }
            let Some(f) = factor(n, entries(&k), || false) else {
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
