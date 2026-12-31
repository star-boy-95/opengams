//! The dual of min g'(x-c) + (x-c)'H(x-c)/2 with A x = b and bounds, for
//! a positive diagonal H. For given prices every column has its minimum in
//! closed form. A Newton search with an exact line search finds the prices.
use super::twice::Twice;
use crate::clock::Instant;

/// Rows a dense factor can take in a moment.
pub(super) const ROWS: usize = 400;

/// A residual far below any tolerance, relative to the row.
const CLOSE: f64 = 1e-14;

/// One that costs nothing at any price. A cell of 1e9 joined to another by
/// one of 1e-3 needs more digits than a number has.
const DONE: f64 = 1e-24;

/// The share of its row that holds a price back in one step.
const SOFT: f64 = 1e-28;

fn values(x: &[Twice]) -> Vec<f64> {
    x.iter().map(|x| x.high).collect()
}

pub(super) struct Rows {
    /// For each column its rows and coefficients.
    pub columns: Vec<Vec<(usize, f64)>>,
    pub rhs: Vec<f64>,
}
impl Rows {
    /// g + A'y of one column.
    pub fn slope(&self, j: usize, g: f64, y: &[Twice]) -> Twice {
        let start = Twice::from(g);
        let terms = self.columns[j].iter();
        terms.fold(start, |s, &(i, a)| s + y[i] * a.into())
    }
    pub fn residual(&self, x: &[Twice]) -> Vec<Twice> {
        let mut r = self
            .rhs
            .iter()
            .map(|&b| -Twice::from(b))
            .collect::<Vec<_>>();
        for (terms, &x) in self.columns.iter().zip(x) {
            for &(i, a) in terms {
                r[i] = r[i] + x * a.into();
            }
        }
        r
    }
    /// The largest term of each row.
    fn sizes(&self, x: &[f64]) -> Vec<f64> {
        let mut size = self.rhs.iter().map(|b| b.abs()).collect::<Vec<_>>();
        for (terms, x) in self.columns.iter().zip(x) {
            for &(i, a) in terms {
                size[i] = size[i].max((a * x).abs());
            }
        }
        size
    }
}

/// A point that satisfies the rows, and the size of its prices.
struct Close {
    error: f64,
    size: f64,
    x: Vec<Twice>,
    y: Vec<Twice>,
    r: Vec<Twice>,
    /// The Newton step from here.
    step: Vec<Twice>,
}

pub(super) struct Model<'a> {
    pub rows: &'a Rows,
    pub center: &'a [f64],
    pub gradient: &'a [f64],
    pub curvature: &'a [f64],
    pub lower: &'a [f64],
    pub upper: &'a [f64],
}
impl Model<'_> {
    fn point(&self, y: &[Twice]) -> Vec<Twice> {
        (0..self.center.len())
            .map(|j| {
                let slope = self.rows.slope(j, self.gradient[j], y);
                let x = Twice::from(self.center[j]) - slope.over(self.curvature[j].into());
                if x.high <= self.lower[j] {
                    self.lower[j].into()
                } else if x.high >= self.upper[j] {
                    self.upper[j].into()
                } else {
                    x
                }
            })
            .collect()
    }

    /// The largest residual relative to the size of its row.
    fn error(&self, r: &[Twice], sizes: &[f64]) -> f64 {
        let share = |(r, s): (&Twice, &f64)| match r.high.abs() {
            0. => 0.,
            r => r / s,
        };
        r.iter().zip(sizes).map(share).fold(0., f64::max)
    }

    /// Rows that contradict each other in the last digit push the prices
    /// along a line that changes no slope: the last step. Take off as much
    /// as the residuals cost there.
    fn without_drift(&self, last: &Close, y: &mut [Twice]) {
        let sum = |a: &[Twice], b: &[Twice]| {
            let terms = a.iter().zip(b);
            terms.fold(Twice::default(), |s, (&a, &b)| s + a * b)
        };
        y.copy_from_slice(&last.y);
        let step = &last.step;
        let size = step.iter().fold(0f64, |s, d| s.max(d.high.abs()));
        let slopes = (0..self.center.len()).map(|j| self.rows.slope(j, 0., step).high.abs());
        let whole = sum(step, &last.r);
        if whole.high > 0. && slopes.fold(0., f64::max) <= 1e-9 * size {
            let share = sum(y, &last.r).over(whole);
            for (y, &d) in y.iter_mut().zip(step) {
                *y = *y - d * share;
            }
        }
    }

    /// The minimum, and prices y that prove it. None if the rows have no
    /// solution within the bounds, or none was found in time.
    pub fn solve(&self, y: &mut [Twice], until: Instant) -> Option<Vec<f64>> {
        let m = y.len();
        // Dependent rows leave the prices open along a line, and drive them
        // to infinity if they contradict each other in the last digit. This
        // holds each step back, but not where the search ends: a price must
        // never count as a residual of its row.
        let mut soft = vec![0f64; m];
        for (terms, h) in self.rows.columns.iter().zip(self.curvature) {
            for &(i, c) in terms {
                soft[i] += SOFT * c * c / h;
            }
        }
        let start = self.rows.sizes(self.center);
        let mut x = self.point(y);
        let mut r = self.rows.residual(&x);
        let mut last: Option<Close> = None;
        for _ in 0..100 {
            if r.iter().any(|v| !v.high.is_finite()) || Instant::now() >= until {
                return None;
            }
            let now = self.rows.sizes(&values(&x));
            let sizes = start.iter().zip(now).map(|(a, b)| a.max(b));
            let error = self.error(&r, &sizes.collect::<Vec<_>>());
            let size = y.iter().fold(0f64, |s, y| s.max(y.high.abs()));
            if let Some(last) = &last
                && (error > 0.1 * last.error || last.size > 0. && size > 1e3 * last.size)
            {
                self.without_drift(last, y);
                return Some(values(&last.x));
            }
            if error <= DONE {
                return Some(values(&x));
            }
            // Dependent rows can contradict each other in the last digit of
            // their constants. More steps only let the prices grow.
            if error <= CLOSE {
                last = Some(Close {
                    error,
                    size,
                    x: x.clone(),
                    y: y.to_vec(),
                    r: r.clone(),
                    step: Vec::new(),
                });
            }
            let mut a = vec![Twice::default(); m * m];
            for (j, terms) in self.rows.columns.iter().enumerate() {
                let h = Twice::from(1.).over(self.curvature[j].into());
                let free = self.lower[j] < x[j].high && x[j].high < self.upper[j];
                for (k, &(i, c)) in terms.iter().enumerate() {
                    if free {
                        for &(l, d) in &terms[..=k] {
                            let (i, l) = (i.max(l), i.min(l));
                            a[i * m + l] = a[i * m + l] + h * c.into() * d.into();
                        }
                    }
                }
            }
            for (i, s) in soft.iter().enumerate() {
                a[i * m + i] = a[i * m + i] + s.max(f64::MIN_POSITIVE).into();
            }
            let step = factored(a, m, &r, until)?;
            if error <= CLOSE
                && let Some(last) = &mut last
            {
                last.step.clone_from(&step);
            }
            let along = |t: f64| {
                let to = y.iter().zip(&step).map(|(&y, &d)| y + d * t.into());
                let to = to.collect::<Vec<_>>();
                let x = self.point(&to);
                let r = self.rows.residual(&x);
                let zero = Twice::default();
                let held = step.iter().zip(&soft).map(|(&d, &s)| d * (t * s).into());
                let left = r.iter().zip(held).map(|(&r, held)| r - held);
                let slope = step
                    .iter()
                    .zip(left)
                    .fold(zero, |s, (&d, r)| s + d * r)
                    .high;
                (to, x, r, slope)
            };
            let zero = Twice::default();
            let rise = step.iter().zip(&r).fold(zero, |s, (&d, &r)| s + d * r);
            // The slope falls along the step. Stop where little is left.
            let (mut near, mut far, mut t) = (0., f64::INFINITY, 1.);
            let mut next = along(t);
            for _ in 0..100 {
                if next.3 > 0.5 * rise.high {
                    near = t;
                } else if next.3 < -1e-3 * rise.high {
                    far = t;
                } else {
                    break;
                }
                t = if far.is_finite() {
                    0.5 * (near + far)
                } else {
                    4. * t
                };
                next = along(t);
            }
            y.copy_from_slice(&next.0);
            (x, r) = (next.1, next.2);
        }
        None
    }
}

/// Solve a positive definite system by the factor L D L'.
fn factored(mut a: Vec<Twice>, m: usize, b: &[Twice], until: Instant) -> Option<Vec<Twice>> {
    let zero = Twice::default();
    let mut pivots = Vec::with_capacity(m);
    let mut row = Vec::with_capacity(m);
    for i in 0..m {
        if Instant::now() >= until {
            return None;
        }
        // row holds L D of this row.
        row.clear();
        for j in 0..=i {
            let mut v = a[i * m + j];
            for k in 0..j {
                let (l, u) = (a[j * m + k], row[k]);
                if l != zero && u != zero {
                    v = v - l * u;
                }
            }
            row.push(v);
            if j < i {
                a[i * m + j] = if v == zero { v } else { v.over(pivots[j]) };
            } else if v.high > 0. && v.high.is_finite() {
                pivots.push(v);
            } else {
                return None;
            }
        }
    }
    let mut x = b.to_vec();
    for i in 0..m {
        for k in 0..i {
            x[i] = x[i] - a[i * m + k] * x[k];
        }
    }
    for (x, &d) in x.iter_mut().zip(&pivots) {
        *x = x.over(d);
    }
    for i in (0..m).rev() {
        for k in 0..i {
            x[k] = x[k] - a[i * m + k] * x[i];
        }
    }
    Some(x)
}
