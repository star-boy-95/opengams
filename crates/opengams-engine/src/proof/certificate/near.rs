//! A point beside the claimed one that satisfies the rows as closely as
//! the constants of the rows demand. Eliminating columns with a bound on
//! every rounding error settles only systems whose errors do not grow. In
//! others correct the point instead: a second float for each level holds
//! what the first one has no digits for. The solver of the corrections is
//! only a proposal. The residuals of the corrected point decide, and they
//! are enclosed with exact products.
use super::enclosed::{Ball, Row};
use super::{Cut, Q};
use crate::mcp::sparse;
use crate::mcp::{Budget, Stop};
use crate::proof::outward_pair;
use num_traits::ToPrimitive;
use std::collections::BTreeMap;

/// Each correction leaves only the rounding of the last one.
const CORRECTIONS: usize = 8;
/// What the square of a scaled correction costs beside the squares of the
/// residuals, if the rows leave a direction open or repeat each other.
const DAMPING: f64 = 1e-10;

/// A row whose coefficients and constant are sums of floats. A column may
/// have more than one term.
struct Fine {
    constant: Vec<Ball>,
    terms: Vec<(usize, Ball)>,
}

impl Fine {
    fn enclosed(row: &Row) -> Self {
        Self {
            constant: vec![row.offset],
            terms: row.terms.clone(),
        }
    }

    /// Every number as a float and the enclosed rest.
    fn exact(cut: &Cut) -> Option<Self> {
        let parts = |v: &Q| {
            let first = v.to_f64().filter(|v| v.is_finite())?;
            let rest = v - Q::from_float(first)?;
            Some([Ball::exact(first), Ball::new(outward_pair(&rest)?)?])
        };
        let mut terms = Vec::with_capacity(2 * cut.form.coefficients.len());
        for (&j, v) in &cut.form.coefficients {
            terms.extend(parts(v)?.map(|a| (j, a)));
        }
        terms.retain(|(_, a)| *a != Ball::default());
        Some(Self {
            constant: parts(&cut.form.offset)?.to_vec(),
            terms,
        })
    }

    /// The value at the point x + d.
    fn value(&self, x: &[f64], d: &[f64]) -> Ball {
        let mut sum = Exact::default();
        for &a in &self.constant {
            sum.add(a, 1.);
        }
        for &(j, a) in &self.terms {
            sum.add(a, x[j]);
            sum.add(a, d[j]);
        }
        sum.ball()
    }
}

/// A sum of products that keeps what each product and each addition loses.
#[derive(Default)]
struct Exact {
    sum: f64,
    lost: f64,
    /// The sizes of the parts of `lost`, and their number.
    size: f64,
    count: f64,
    rad: f64,
}

impl Exact {
    fn add(&mut self, a: Ball, b: f64) {
        if b == 0. {
            return;
        }
        let term = a.mid * b;
        let product = a.mid.mul_add(b, -term);
        let next = self.sum + term;
        let part = next - self.sum;
        let addition = (self.sum - (next - part)) + (term - part);
        self.sum = next;
        self.lost += product;
        self.lost += addition;
        self.size += product.abs() + addition.abs();
        self.count += 2.;
        self.rad += a.rad * b.abs();
    }

    fn ball(self) -> Ball {
        // Only the sum of the losses and the last addition are rounded,
        // and products that underflow. The factor covers this bound itself.
        let mid = self.sum + self.lost;
        let rounded = f64::EPSILON * (mid.abs() + self.count * self.size);
        let rad = (self.rad + rounded) * (1. + 1e-6) + self.count * f64::MIN_POSITIVE;
        Ball { mid, rad }
    }
}

/// A row that has to hold, and by how much it may be off.
pub(super) struct Demand<'a> {
    pub sense: &'static str,
    pub row: &'a Row,
    /// The row with rational coefficients.
    pub cut: Option<&'a Cut>,
    pub allowed: f64,
    /// Whether the row takes part in the correction.
    pub tight: bool,
}

/// Whether some point satisfies the demands whose levels agree with x to
/// about six digits. Columns that are not movable keep their levels.
pub(super) fn exists(
    demands: &[Demand],
    x: &[f64],
    movable: impl Fn(usize) -> bool,
    room: impl Fn(usize) -> f64,
    budget: &Budget,
) -> Option<()> {
    let rows: Vec<Fine> = demands
        .iter()
        .map(|r| match r.cut.filter(|_| r.tight) {
            Some(cut) => Fine::exact(cut),
            None => Some(Fine::enclosed(r.row)),
        })
        .collect::<Option<_>>()?;
    let mut d = vec![0.; x.len()];
    let mut solver = None;
    let mut last = f64::INFINITY;
    for _ in 0..CORRECTIONS {
        budget.time().ok()?;
        // What is left of each row on the side where it is violated.
        let mut wrong = Vec::new();
        let mut holds = true;
        let mut worst = 0f64;
        for (demand, row) in demands.iter().zip(&rows) {
            let v = row.value(x, &d);
            let miss = match demand.sense {
                "l" => v.mid.max(0.),
                "g" => v.mid.min(0.),
                _ => v.mid,
            };
            // Not a number is not a proof either.
            holds &= miss.abs() + v.rad <= demand.allowed;
            worst = worst.max((miss.abs() + v.rad) / demand.allowed);
            if demand.tight {
                wrong.push(miss);
            }
        }
        if holds {
            return Some(());
        }
        if !worst.is_finite() || worst > last / 2. {
            return None;
        }
        last = worst;
        if solver.is_none() {
            let tight: Vec<_> = demands.iter().filter(|r| r.tight).map(|r| r.row).collect();
            solver = Some(Solver::new(&tight, &movable, budget).ok()??);
        }
        for (j, step) in solver.as_ref()?.step(&wrong)? {
            d[j] += step;
            // The bounds hold exactly, and the claimed levels are right to
            // about six digits.
            let limit = room(j).min(1e-6 * x[j].abs().max(1.));
            if d[j].is_nan() || d[j].abs() > limit {
                return None;
            }
        }
    }
    None
}

/// The factored slopes of the tight rows, with entries near one. If they
/// do not determine every column the shortest correction counts, through
/// the augmented system [I B; B' -DAMPING].
struct Solver {
    factors: sparse::Factors,
    row_scale: Vec<f64>,
    /// The columns with their scales.
    columns: Vec<(usize, f64)>,
    square: bool,
}

impl Solver {
    fn new(
        rows: &[&Row],
        movable: impl Fn(usize) -> bool,
        budget: &Budget,
    ) -> Result<Option<Self>, Stop> {
        let mut row_scale = Vec::with_capacity(rows.len());
        let mut largest = BTreeMap::<usize, f64>::new();
        for row in rows {
            let free = || row.terms.iter().filter(|(j, a)| movable(*j) && a.mid != 0.);
            let size = free().fold(0f64, |m, (_, a)| m.max(a.mid.abs()));
            let scale = if size > 0. { 1. / size } else { 1. };
            for (j, a) in free() {
                let c = largest.entry(*j).or_default();
                *c = c.max(a.mid.abs() * scale);
            }
            row_scale.push(scale);
        }
        let columns: Vec<_> = largest.into_iter().map(|(j, c)| (j, 1. / c)).collect();
        let (m, n) = (rows.len(), columns.len());
        let place: BTreeMap<_, _> = columns
            .iter()
            .enumerate()
            .map(|(k, &(j, c))| (j, (k, c)))
            .collect();
        let matrix: Vec<sparse::Row> = rows
            .iter()
            .zip(&row_scale)
            .map(|(row, w)| {
                let entry = |(j, a): &(usize, Ball)| {
                    let &(k, c) = place.get(j)?;
                    (a.mid != 0.).then_some((k, a.mid * w * c))
                };
                row.terms.iter().filter_map(entry).collect()
            })
            .collect();
        if m == n
            && let Some(factors) = sparse::factor(matrix.clone(), budget)?
        {
            return Ok(Some(Self {
                factors,
                row_scale,
                columns,
                square: true,
            }));
        }
        let mut all = vec![Vec::new(); m + n];
        for (i, row) in matrix.into_iter().enumerate() {
            all[i].push((i, 1.));
            for (k, a) in row {
                all[i].push((m + k, a));
                all[m + k].push((i, a));
            }
        }
        for (k, row) in all.iter_mut().enumerate().skip(m) {
            row.push((k, -DAMPING));
        }
        Ok(sparse::factor(all, budget)?.map(|factors| Self {
            factors,
            row_scale,
            columns,
            square: false,
        }))
    }

    /// The change of each column that takes these values from the rows.
    fn step(&self, values: &[f64]) -> Option<Vec<(usize, f64)>> {
        let mut rhs: Vec<_> = values
            .iter()
            .zip(&self.row_scale)
            .map(|(v, w)| -v * w)
            .collect();
        let skip = if self.square { 0 } else { rhs.len() };
        rhs.resize(skip + self.columns.len(), 0.);
        let found = self.factors.solve(rhs)?;
        let steps = found[skip..].iter().zip(&self.columns);
        Some(steps.map(|(v, &(j, c))| (j, v * c)).collect())
    }
}
