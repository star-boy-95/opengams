//! A lower bound for a linear program whose coefficients are known only
//! within the rounding of a float. Exact elimination on the ends of such
//! intervals is slow, and a free column has no affine minorant at all.
//! Correct the prices in floats instead, and enclose what is left with an
//! approximate inverse. If its residual is below one, every matrix within
//! the intervals is regular and has prices within the computed distance.
//! A badly conditioned basis fails this test and proves nothing.
use super::{Cut, Q, Range};
use crate::proof::outward_pair;
use crate::proof::quadratic::Coefficient;

/// Work grows with the cube of the number of columns to be levelled.
const MAX_BASIS: usize = 800;
/// A pivot this small beside its scaled row suggests a dependent column.
const DEPENDENT: f64 = 1e-9;
/// Passes over all rows. A chain of rows in order needs only one.
const PASSES: usize = 20;

/// All numbers within a distance of a float.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub(super) struct Ball {
    pub mid: f64,
    pub rad: f64,
}

impl Ball {
    pub fn exact(mid: f64) -> Self {
        Self { mid, rad: 0. }
    }

    pub fn new([lo, hi]: [f64; 2]) -> Option<Self> {
        if lo == hi {
            return lo.is_finite().then_some(Self::exact(lo));
        }
        let mid = 0.5 * lo + 0.5 * hi;
        let rad = (mid - lo).max(hi - mid).next_up();
        (mid.is_finite() && rad.is_finite()).then_some(Self { mid, rad })
    }

    fn rational(lo: &Q, hi: &Q) -> Option<Self> {
        Self::new([outward_pair(lo)?[0], outward_pair(hi)?[1]])
    }

    fn lower(self) -> f64 {
        if self.rad == 0. {
            self.mid
        } else {
            (self.mid - self.rad).next_down()
        }
    }

    fn upper(self) -> f64 {
        -Self {
            mid: -self.mid,
            ..self
        }
        .lower()
    }

    pub fn size(self) -> f64 {
        self.lower().abs().max(self.upper().abs())
    }
}

/// A sum of products with a bound on all rounding errors.
#[derive(Clone, Copy, Default)]
struct Sum {
    mid: f64,
    /// What the additions to `mid` have lost so far.
    low: f64,
    rad: f64,
    size: f64,
    count: f64,
}

impl Sum {
    fn add(&mut self, a: Ball, b: Ball) {
        if a == Ball::default() || b == Ball::default() {
            return;
        }
        let term = a.mid * b.mid;
        let next = self.mid + term;
        let part = next - self.mid;
        self.low += (self.mid - (next - part)) + (term - part);
        self.mid = next;
        self.size += term.abs();
        self.rad += a.mid.abs() * b.rad + a.rad * (b.mid.abs() + b.rad);
        self.count += 1.;
    }

    fn ball(self) -> Ball {
        if self.count == 0. {
            return Ball::default();
        }
        // Each product loses at most half an EPSILON of its size, and so
        // does the last addition here. Of the losses in `low`, each at most
        // half an EPSILON of the sum of the sizes, only their own sum is
        // rounded. The factor covers the error of this bound itself. The
        // last term is for products that underflow.
        let small = self.count * f64::EPSILON;
        let lost = self.size * (f64::EPSILON + small * small);
        let rad = (self.rad + lost) * (1. + 1e-6) + self.count * 4. * f64::MIN_POSITIVE;
        let mid = self.mid + self.low;
        Ball { mid, rad }
    }
}

pub(crate) struct Row {
    pub(super) sense: &'static str,
    pub(super) offset: Ball,
    pub(super) terms: Vec<(usize, Ball)>,
}

impl Row {
    pub(super) fn cut(cut: &Cut) -> Option<Self> {
        if cut.sense == "n" {
            return Some(Self {
                sense: "n",
                offset: Ball::default(),
                terms: Vec::new(),
            });
        }
        let ball = |v: &Q| Ball::new(outward_pair(v)?);
        Some(Self {
            sense: cut.sense,
            offset: ball(&cut.form.offset)?,
            terms: cut
                .form
                .coefficients
                .iter()
                .map(|(&j, v)| Some((j, ball(v)?)))
                .collect::<Option<_>>()?,
        })
    }

    pub(super) fn written(sense: &'static str, terms: &[Coefficient]) -> Option<Self> {
        let mut row = Self {
            sense,
            offset: Ball::default(),
            terms: Vec::with_capacity(terms.len()),
        };
        for c in terms {
            let v = Ball::rational(&c.lo, &c.hi)?;
            match c.column {
                Some(j) => row.terms.push((j, v)),
                None => row.offset = v,
            }
        }
        Some(row)
    }

    /// The range of the row's activity at a point, with or without its
    /// constant term. The point is known within the ends for each column.
    pub(crate) fn activity(&self, x: &[[f64; 2]], constant: bool) -> Option<[f64; 2]> {
        let mut sum = Sum::default();
        if constant {
            sum.add(self.offset, Ball::exact(1.));
        }
        for &(j, a) in &self.terms {
            sum.add(a, Ball::new(*x.get(j)?)?);
        }
        let ball = sum.ball();
        let ends = [ball.lower(), ball.upper()];
        ends.iter().all(|v| v.is_finite()).then_some(ends)
    }

    pub(crate) fn moves(&self, direction: &[[f64; 2]]) -> bool {
        self.terms
            .iter()
            .any(|&(j, _)| direction.get(j).is_none_or(|&d| d != [0.; 2]))
    }

    /// The same row for columns that are numbered from one, with a column
    /// for its violation on each side.
    pub(crate) fn elastic(&self, slacks: &[(usize, f64)]) -> Self {
        let terms = self.terms.iter().map(|&(j, a)| (j + 1, a));
        let extra = slacks.iter().map(|&(j, a)| (j, Ball::exact(a)));
        Self {
            sense: self.sense,
            offset: self.offset,
            terms: terms.chain(extra).collect(),
        }
    }

    /// Column 0 as the sum of the given columns.
    pub(crate) fn total(columns: std::ops::Range<usize>) -> Self {
        Self {
            sense: "e",
            offset: Ball::default(),
            terms: std::iter::once((0, Ball::exact(1.)))
                .chain(columns.map(|j| (j, Ball::exact(-1.))))
                .collect(),
        }
    }

    fn accepts(&self, price: Ball) -> bool {
        match self.sense {
            "e" => true,
            "l" => price.lower() >= 0.,
            "g" => price.upper() <= 0.,
            _ => false,
        }
    }

    /// Tighten the bounds of the columns to what the row allows. None
    /// means that no point within the bounds satisfies the row.
    fn tighten(&self, bounds: &mut [Limits]) -> Option<bool> {
        let mut changed = false;
        for (sign, applies) in [
            (1., self.sense == "e" || self.sense == "l"),
            (-1., self.sense == "e" || self.sense == "g"),
        ] {
            if !applies {
                continue;
            }
            let entry = |a: Ball| Ball {
                mid: sign * a.mid,
                ..a
            };
            // The least activity, and the terms without a least value.
            let mut sum = Sum::default();
            sum.add(entry(self.offset), Ball::exact(1.));
            let mut open = 0;
            for &(j, a) in &self.terms {
                match least(entry(a), bounds[j]) {
                    Some(v) => sum.add(v, Ball::exact(1.)),
                    None => open += 1,
                }
            }
            if open == 0 && sum.ball().lower() > 0. {
                return None;
            }
            if open > 1 {
                continue;
            }
            for &(j, a) in &self.terms {
                let a = entry(a);
                let own = least(a, bounds[j]);
                if open == 1 && own.is_some() {
                    continue;
                }
                // The rest of the row leaves this much to a*x.
                let mut rest = sum;
                rest.add(own.unwrap_or_default(), Ball::exact(-1.));
                let most = -rest.ball().lower();
                let (lo, up) = (a.lower(), a.upper());
                if !most.is_finite() || lo <= 0. && up >= 0. {
                    continue;
                }
                let ends = [most / lo, most / up];
                let [lower, upper] = &mut bounds[j];
                if lo > 0. {
                    let end = ends[0].max(ends[1]).next_up();
                    if end.is_finite() && upper.is_none_or(|v| end < v) {
                        *upper = Some(end);
                        changed = true;
                    }
                } else {
                    let end = ends[0].min(ends[1]).next_down();
                    if end.is_finite() && lower.is_none_or(|v| end > v) {
                        *lower = Some(end);
                        changed = true;
                    }
                }
                if let [Some(lo), Some(up)] = bounds[j]
                    && lo > up
                {
                    return None;
                }
            }
        }
        Some(changed)
    }

    fn scale(&self) -> f64 {
        self.terms.iter().fold(0., |m, (_, a)| a.mid.abs().max(m))
    }
}

/// The least value of slope*x within the bounds, or None if some slope in
/// the ball leads to minus infinity.
fn least(slope: Ball, [lower, upper]: Limits) -> Option<Ball> {
    if slope == Ball::default() {
        return Some(slope);
    }
    let (a, b) = (slope.lower(), slope.upper());
    let mut least = f64::INFINITY;
    // A lower slope is worst at the upper end, and the other way round.
    for (needed, end) in [(b > 0., lower), (a < 0., upper)] {
        if needed {
            let x = end?;
            for s in [a, b] {
                least = least.min((s * x).next_down());
            }
        }
    }
    least.is_finite().then_some(Ball::exact(least))
}

/// The ends of a column, rounded outward. None is an open side.
pub(crate) type Limits = [Option<f64>; 2];

pub(super) fn limits(r: &Range) -> Option<Limits> {
    let end = |v: &Option<Q>, side: usize| match v {
        Some(v) => outward_pair(v).map(|p| Some(p[side]).filter(|v| v.is_finite())),
        None => Some(None),
    };
    Some([end(&r.lower, 0)?, end(&r.upper, 1)?])
}

pub(crate) struct Program {
    rows: Vec<Row>,
    /// The entries of each column.
    columns: Vec<Vec<(usize, Ball)>>,
    /// The box of the columns, rounded outward.
    bounds: Vec<Limits>,
    sign: f64,
}

/// The sensible part of the multiplier equations: the columns whose
/// reduced cost must take a given value, and as many regular rows.
struct Basis {
    rows: Vec<usize>,
    columns: Vec<usize>,
}

impl Program {
    pub(crate) fn new(rows: Vec<Row>, bounds: Vec<Limits>, maximize: bool) -> Option<Self> {
        let mut columns = vec![Vec::new(); bounds.len()];
        for (i, row) in rows.iter().enumerate() {
            for &(j, a) in &row.terms {
                columns.get_mut(j)?.push((i, a));
            }
        }
        Some(Self {
            rows,
            columns,
            bounds,
            sign: if maximize { -1. } else { 1. },
        })
    }

    pub(crate) fn limit(&mut self, bounds: Vec<Limits>) {
        debug_assert_eq!(bounds.len(), self.bounds.len());
        self.bounds = bounds;
    }

    /// sign*z plus the rows times their prices has this slope in column j.
    fn slope(&self, prices: &[Ball], j: usize) -> Ball {
        let mut sum = Sum::default();
        if j == 0 {
            sum.add(Ball::exact(self.sign), Ball::exact(1.));
        }
        for &(i, a) in &self.columns[j] {
            sum.add(prices[i], a);
        }
        sum.ball()
    }

    /// A proven lower bound of sign*z, but at most the given cutoff, from
    /// the prices as they are. Only points up to the cutoff can refute it,
    /// and the rows confine these to a smaller box. There a rounded price
    /// costs little even in a column that is otherwise unlimited.
    pub(crate) fn bound_below(&self, duals: &[f64], cutoff: f64) -> Option<f64> {
        let prices = self.prices(duals)?;
        let mut bounds = self.bounds.clone();
        let side = usize::from(self.sign > 0.);
        let end = self.sign * cutoff;
        let own = &mut bounds.first_mut()?[side];
        if own.is_none_or(|v| self.sign * v > cutoff) {
            *own = Some(end);
        }
        let mut last = usize::MAX;
        for _ in 0..PASSES {
            let mut changed = false;
            for row in &self.rows {
                let Some(moved) = row.tighten(&mut bounds) else {
                    return Some(cutoff);
                };
                changed |= moved;
            }
            let open = bounds.iter().flatten().filter(|v| v.is_none()).count();
            if !changed || open == last {
                break;
            }
            last = open;
        }
        let mut total = Sum::default();
        for (j, &limits) in bounds.iter().enumerate() {
            total.add(least(self.slope(&prices, j), limits)?, Ball::exact(1.));
        }
        for (row, &w) in self.rows.iter().zip(&prices) {
            total.add(row.offset, w);
        }
        let bound = total.ball().lower();
        bound.is_finite().then_some(bound.min(cutoff))
    }

    /// The multipliers of the rows. A price of the wrong sign counts zero.
    fn prices(&self, duals: &[f64]) -> Option<Vec<Ball>> {
        if duals.len() != self.rows.len() || duals.iter().any(|d| !d.is_finite()) {
            return None;
        }
        let price = |(row, d): (&Row, &f64)| {
            let price = Ball::exact(-self.sign * d);
            if row.accepts(price) {
                price
            } else {
                Ball::default()
            }
        };
        Some(self.rows.iter().zip(duals).map(price).collect())
    }

    /// A proven lower bound of sign*z on the box, for all coefficients
    /// within their intervals.
    pub(crate) fn lower_bound(&self, duals: &[f64]) -> Option<f64> {
        // A slope that may have one sign only can also stay a little on
        // that side. Columns that depend on each other then tolerate the
        // rounding of their coefficients, but the bound is a bit weaker.
        [0., 1e-12]
            .into_iter()
            .find_map(|shift| self.shifted_bound(duals, shift))
    }

    fn shifted_bound(&self, duals: &[f64], shift: f64) -> Option<f64> {
        let mut prices = self.prices(duals)?;
        let mut base: Vec<f64> = prices.iter().map(|w| w.mid).collect();
        let mut usable: Vec<bool> = base
            .iter()
            .zip(&self.rows)
            .map(|(w, row)| row.sense == "e" || *w != 0.)
            .collect();
        // The largest price in the units of its row.
        let largest = self.largest(&base);
        let mut wanted = Vec::<usize>::new();
        let mut level = vec![false; self.columns.len()];
        let mut target = vec![0.; self.columns.len()];
        for _ in 0..12 {
            let mut total = Sum::default();
            let mut open = Vec::new();
            for j in 0..self.columns.len() {
                let slope = if level[j] {
                    Ball::exact(target[j])
                } else {
                    self.slope(&prices, j)
                };
                if let Some(least) = least(slope, self.bounds[j]) {
                    total.add(least, Ball::exact(1.));
                } else {
                    open.push(j);
                }
            }
            if open.is_empty() {
                for (row, &w) in self.rows.iter().zip(&prices) {
                    total.add(row.offset, w);
                }
                let bound = total.ball().lower();
                return bound.is_finite().then_some(bound);
            }
            if open.len() > MAX_BASIS {
                return None;
            }
            let before = wanted.len();
            for &j in &open {
                if !wanted.contains(&j) {
                    wanted.push(j);
                    let size = self.columns[j]
                        .iter()
                        .fold(f64::from(j == 0), |m, &(i, a)| {
                            m.max(a.mid.abs() / self.rows[i].scale() * largest)
                        });
                    target[j] = match self.bounds[j] {
                        [Some(_), None] => shift * size,
                        [None, Some(_)] => -shift * size,
                        _ => 0.,
                    };
                }
            }
            if wanted.len() == before {
                return None;
            }
            loop {
                // A free column cannot do without its own row.
                wanted.sort_by_key(|&j| self.bounds[j] != [None; 2]);
                let basis = self.basis(&wanted, &usable, &base)?;
                level.fill(false);
                for &j in &basis.columns {
                    level[j] = true;
                }
                prices = self.corrected(&basis, &base, &target)?;
                let wrong = refused(&self.rows, &prices, &usable);
                if wrong.is_empty() {
                    break;
                }
                for i in wrong {
                    usable[i] = false;
                    base[i] = 0.;
                }
            }
        }
        None
    }

    fn largest(&self, prices: &[f64]) -> f64 {
        let scaled = self
            .rows
            .iter()
            .zip(prices)
            .map(|(r, w)| w.abs() * r.scale());
        scaled.fold(0f64, f64::max)
    }

    /// Choose rows with partial pivoting. Skip a column that depends on
    /// the previous ones. The caller checks its slope again.
    fn basis(&self, wanted: &[usize], usable: &[bool], base: &[f64]) -> Option<Basis> {
        if wanted.len() > MAX_BASIS {
            return None;
        }
        let mut place = vec![usize::MAX; self.columns.len()];
        for (k, &j) in wanted.iter().enumerate() {
            place[j] = k;
        }
        let largest = self.largest(base);
        // The entries of the wanted columns, scaled by row. A row without a
        // price comes last: its price is often exactly zero, and that of an
        // inequality may change its sign.
        let mut left: Vec<(usize, f64, Vec<f64>)> = Vec::new();
        for (i, row) in self.rows.iter().enumerate() {
            if !usable[i] {
                continue;
            }
            let mut line = vec![0.; wanted.len()];
            let mut size = 0f64;
            for &(j, a) in &row.terms {
                if place[j] != usize::MAX {
                    line[place[j]] = a.mid;
                    size = size.max(a.mid.abs());
                }
            }
            if size == 0. {
                continue;
            }
            for v in &mut line {
                *v /= size;
            }
            let firm = base[i].abs() * row.scale() > 1e-9 * largest;
            left.push((i, if firm { 1. } else { 1e-6 }, line));
        }
        let mut basis = Basis {
            rows: Vec::new(),
            columns: Vec::new(),
        };
        for (k, &j) in wanted.iter().enumerate() {
            let Some(best) = (0..left.len())
                .filter(|&r| left[r].2[k].abs() > DEPENDENT)
                .max_by(|&a, &b| {
                    let size = |r: usize| left[r].1 * left[r].2[k].abs();
                    size(a).total_cmp(&size(b)).then(b.cmp(&a))
                })
            else {
                continue;
            };
            let (i, _, pivot) = left.swap_remove(best);
            for (_, _, line) in &mut left {
                let factor = line[k] / pivot[k];
                if factor != 0. {
                    for (v, p) in line[k..].iter_mut().zip(&pivot[k..]) {
                        *v -= factor * p;
                    }
                }
            }
            basis.rows.push(i);
            basis.columns.push(j);
        }
        Some(basis)
    }

    /// The prices for which the basic columns have their target slopes,
    /// for every matrix within the intervals.
    fn corrected(&self, basis: &Basis, base: &[f64], target: &[f64]) -> Option<Vec<Ball>> {
        let n = basis.rows.len();
        let mut prices: Vec<Ball> = base.iter().map(|&w| Ball::exact(w)).collect();
        if n == 0 {
            return Some(prices);
        }
        let mut place = vec![usize::MAX; self.rows.len()];
        for (k, &i) in basis.rows.iter().enumerate() {
            place[i] = k;
        }
        // One equation for each basic column, in the prices of its rows.
        let equations: Vec<Vec<(usize, Ball)>> = basis
            .columns
            .iter()
            .map(|&j| {
                self.columns[j]
                    .iter()
                    .filter(|(i, _)| place[*i] != usize::MAX)
                    .map(|&(i, a)| (place[i], a))
                    .collect()
            })
            .collect();
        let inverse = inverse(&equations)?;
        let residual = |prices: &[Ball]| -> Vec<Ball> {
            basis
                .columns
                .iter()
                .map(|&j| {
                    let mut sum = Sum::default();
                    sum.add(self.slope(prices, j), Ball::exact(-1.));
                    sum.add(Ball::exact(target[j]), Ball::exact(1.));
                    sum.ball()
                })
                .collect()
        };
        let step = |row: &[f64], rest: &[Ball]| {
            let mut sum = Sum::default();
            for (&r, &b) in row.iter().zip(rest) {
                sum.add(Ball::exact(r), b);
            }
            sum.ball()
        };
        for _ in 0..3 {
            let rest = residual(&prices);
            for (row, &i) in inverse.iter().zip(&basis.rows) {
                prices[i].mid += step(row, &rest).mid;
            }
        }
        // With d the missing correction and R the approximate inverse of
        // the equations B, d = R*(B*d) + (I - R*B)*d. Measure prices in
        // the units of their rows.
        let unit: Vec<f64> = basis
            .rows
            .iter()
            .map(|&i| 1. / self.rows[i].scale())
            .collect();
        let rest = residual(&prices);
        let mut first = Vec::with_capacity(n);
        let mut share = Vec::with_capacity(n);
        for (k, row) in inverse.iter().enumerate() {
            let mut line = vec![Sum::default(); n];
            line[k].add(Ball::exact(1.), Ball::exact(1.));
            for (&r, equation) in row.iter().zip(&equations) {
                if r != 0. {
                    for &(c, a) in equation {
                        line[c].add(Ball::exact(-r), a);
                    }
                }
            }
            let mut sum = Sum::default();
            for (v, &u) in line.iter().zip(&unit) {
                sum.add(Ball::exact(v.ball().size()), Ball::exact(u));
            }
            share.push(sum.ball().upper());
            first.push(step(row, &rest).size());
        }
        let ratio = |v: &[f64]| {
            v.iter()
                .zip(&unit)
                .fold(0f64, |m, (v, u)| m.max((v / u).next_up()))
        };
        let contraction = ratio(&share);
        // Reject a NaN as well.
        if contraction.is_nan() || contraction > 0.5 {
            return None;
        }
        let largest = ratio(&first) / (1. - contraction) * (1. + 1e-12);
        for (k, &i) in basis.rows.iter().enumerate() {
            let rad = (first[k] + share[k] * largest) * (1. + 1e-12);
            if !rad.is_finite() || !prices[i].mid.is_finite() {
                return None;
            }
            prices[i].rad = rad;
        }
        Some(prices)
    }
}

/// The rows in use whose corrected price may have the wrong sign.
fn refused(rows: &[Row], prices: &[Ball], usable: &[bool]) -> Vec<usize> {
    (0..rows.len())
        .filter(|&i| usable[i] && !rows[i].accepts(prices[i]))
        .collect()
}

/// An approximate inverse. Its quality is checked by the caller.
fn inverse(equations: &[Vec<(usize, Ball)>]) -> Option<Vec<Vec<f64>>> {
    let n = equations.len();
    let mut a: Vec<Vec<f64>> = equations
        .iter()
        .enumerate()
        .map(|(k, equation)| {
            let mut line = vec![0.; 2 * n];
            for &(c, v) in equation {
                line[c] = v.mid;
            }
            line[n + k] = 1.;
            line
        })
        .collect();
    for k in 0..n {
        let best = (k..n).max_by(|&x, &y| a[x][k].abs().total_cmp(&a[y][k].abs()))?;
        a.swap(k, best);
        let scale = a[k][k];
        if scale == 0. || !scale.is_finite() {
            return None;
        }
        for v in &mut a[k][k..] {
            *v /= scale;
        }
        let pivot = std::mem::take(&mut a[k]);
        for line in &mut a {
            if let Some(&factor) = line.get(k)
                && factor != 0.
            {
                for (v, p) in line[k..].iter_mut().zip(&pivot[k..]) {
                    *v -= factor * p;
                }
            }
        }
        a[k] = pivot;
    }
    for line in &mut a {
        line.drain(..n);
    }
    Some(a)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(sense: &'static str, offset: f64, terms: &[(usize, f64)], rad: f64) -> Row {
        let ball = |mid: f64| Ball {
            mid,
            rad: rad * mid.abs(),
        };
        Row {
            sense,
            offset: Ball::exact(offset),
            terms: terms.iter().map(|&(j, a)| (j, ball(a))).collect(),
        }
    }

    #[test]
    fn sums_enclose_rounding_and_an_empty_sum_is_exact() {
        let mut sum = Sum::default();
        sum.add(Ball::default(), Ball::exact(5.));
        assert_eq!(sum.ball(), Ball::default());
        for v in [1e16, 1., -1e16] {
            sum.add(Ball::exact(v), Ball::exact(1.));
        }
        let ball = sum.ball();
        assert!(ball.lower() <= 1. && ball.upper() >= 1.);
        let third = Ball::new([0.3, 0.4]).unwrap();
        assert!(third.lower() <= 0.3 && third.upper() >= 0.4);
    }

    #[test]
    fn free_columns_need_a_regular_basis() {
        // min z = x with x + y = 3 and x - y = 1, all columns free.
        let program = |last: f64, rad| {
            let rows = vec![
                row("e", 0., &[(0, 1.), (1, -1.)], 0.),
                row("e", -3., &[(1, 1.), (2, 1.)], rad),
                row("e", -1., &[(1, 1.), (2, last)], rad),
            ];
            Program::new(rows, vec![[None; 2]; 3], false).unwrap()
        };
        // Even without prices the correction finds them.
        for duals in [[1., 0.5, 0.5], [0.; 3]] {
            let bound = program(-1., 1e-15).lower_bound(&duals).unwrap();
            assert!(bound <= 2. && bound > 2. - 1e-12);
        }
        // The two rows may be parallel for some coefficients.
        assert!(
            program(1. + 1e-12, 1e-11)
                .lower_bound(&[1., 0.5, 0.5])
                .is_none()
        );
    }

    #[test]
    fn a_wrong_sign_of_a_price_is_not_used() {
        // max z = x with x >= 1 has no upper bound, x <= 4 has one.
        for (sense, bound) in [("g", None), ("l", Some(-4.))] {
            let rows = vec![
                row("e", 0., &[(0, 1.), (1, -1.)], 0.),
                row(sense, -4., &[(1, 1.)], 1e-16),
            ];
            let program = Program::new(rows, vec![[None; 2]; 2], true).unwrap();
            let found = program.lower_bound(&[1., 1.]);
            assert_eq!(found.map(f64::round), bound);
        }
    }

    #[test]
    fn a_cutoff_bounds_columns_without_a_limit() {
        // min z = x + y with 3*x + y >= 3 and x + 3*y >= 3.
        let rows = || {
            vec![
                row("e", 0., &[(0, 1.), (1, -1.), (2, -1.)], 0.),
                row("g", -3., &[(1, 3.), (2, 1.)], 0.),
                row("g", -3., &[(1, 1.), (2, 3.)], 0.),
            ]
        };
        let open = [Some(0.), None];
        let program = Program::new(rows(), vec![[None; 2], open, open], false).unwrap();
        // Prices a little too large leave both slopes below zero.
        let duals = [1., 0.25 + 1e-9, 0.25 + 1e-9];
        let bound = program.bound_below(&duals, 2.).unwrap();
        assert!(bound <= 1.5 && bound > 1.5 - 1e-7);
        // No point is as good as this.
        assert_eq!(program.bound_below(&duals, 1.), Some(1.));
        assert_eq!(program.bound_below(&duals[1..], 2.), None);
        // Nothing keeps x - y from growing without the second row.
        let mut rows = rows();
        rows.pop();
        rows[0].terms[2].1.mid = 1.;
        let program = Program::new(rows, vec![[None; 2], open, open], false).unwrap();
        assert_eq!(program.bound_below(&[1., 0.5], 2.), None);
    }

    #[test]
    fn no_prices_give_a_bound_above_a_feasible_point() {
        let mut seed = 1u64;
        let mut next = |n: u64| {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            (seed >> 33) % n
        };
        let mut proven = 0;
        for _ in 0..2000 {
            let n = 4;
            let x: Vec<f64> = (0..n).map(|_| next(9) as f64 - 4.).collect();
            let rows: Vec<Row> = (0..4)
                .map(|i| {
                    let mut terms: Vec<(usize, f64)> = (0..n)
                        .map(|j| (j, (next(7) as f64 - 3.) / 4.))
                        .filter(|t| t.1 != 0.)
                        .collect();
                    if i == 0 {
                        terms.retain(|t| t.0 != 0);
                        terms.push((0, 1.));
                    }
                    let level: f64 = terms.iter().map(|&(j, a)| a * x[j]).sum();
                    let slack = next(3) as f64;
                    match next(3) {
                        _ if i == 0 => row("e", -level, &terms, 0.),
                        0 => row("e", -level, &terms, 1e-16),
                        1 => row("l", -level - slack, &terms, 1e-16),
                        _ => row("g", -level + slack, &terms, 0.),
                    }
                })
                .collect();
            let bounds: Vec<Limits> = x
                .iter()
                .map(|v| [-1., 1.].map(|side| (next(3) > 0).then(|| v + side * next(3) as f64)))
                .collect();
            let maximize = next(2) == 0;
            let z = if maximize { -x[0] } else { x[0] };
            let duals: Vec<f64> = (0..4).map(|_| (next(9) as f64 - 4.) / 3.).collect();
            let program = Program::new(rows, bounds, maximize).unwrap();
            for above in [0., 0.5, 100.] {
                if let Some(bound) = program.bound_below(&duals, z + above) {
                    assert!(bound <= z, "{bound} {z}");
                    proven += 1;
                }
            }
        }
        assert!(proven > 1000, "{proven}");
    }
}
