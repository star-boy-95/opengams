//! Semismooth Newton iteration on the nested Fischer-Burmeister function.
//! Search directions are scaled, while all iterates retain the exact
//! floating-point bounds and fixed levels of the generated problem.
use super::{
    Budget, Stop, certificate, matching,
    sparse::{self, Row, sum},
};
use crate::generate::Problem;
use crate::random::Generator;

/// A scale from which on the units of the model matter for the search.
const WIDE: f64 = 1e3;

/// Rounds for the scales. Every round passes them on by one equation.
const ROUNDS: usize = 5000;

type Search<T> = Result<T, Stop>;
type Step = Option<Vec<f64>>;

fn fischer(a: f64, b: f64) -> (f64, f64, f64) {
    if a == f64::INFINITY {
        return (b, 0., 1.);
    }
    let size = a.hypot(b);
    if size == 0. {
        let d = 1. - 0.5f64.sqrt();
        return (0., d, d);
    }
    let value = if a + b > 0. {
        2. * a * b / (a + b + size)
    } else {
        a + b - size
    };
    (value, 1. - a / size, 1. - b / size)
}

fn add(row: &mut Row, j: usize, amount: f64) {
    if let Some((_, v)) = row.iter_mut().find(|(col, _)| *col == j) {
        *v += amount;
    } else {
        row.push((j, amount));
    }
}
fn transpose(rows: &[Row], values: &[f64]) -> Vec<f64> {
    let mut out = vec![0.; rows.len()];
    for (row, v) in rows.iter().zip(values) {
        for &(j, a) in row {
            out[j] += a * v;
        }
    }
    out
}

/// J'J + damping I. Assemble one row at a time so a single column
/// index can locate every update. Visit the contributors in the same
/// order as in the outer products, including entries that cancel.
fn normal_matrix(rows: &[Row], damping: f64, budget: &Budget) -> Result<Vec<Row>, Stop> {
    let n = rows.len();
    let mut columns = vec![Row::new(); n];
    for (k, row) in rows.iter().enumerate() {
        for &(i, a) in row {
            columns[i].push((k, a));
        }
    }
    let mut normal = Vec::with_capacity(n);
    let mut at = vec![usize::MAX; n];
    for (i, column) in columns.into_iter().enumerate() {
        budget.time()?;
        let mut row = vec![(i, damping)];
        at[i] = 0;
        for (k, a) in column {
            for &(j, b) in &rows[k] {
                if at[j] == usize::MAX {
                    at[j] = row.len();
                    row.push((j, a * b));
                } else {
                    row[at[j]].1 += a * b;
                }
            }
        }
        for &(j, _) in &row {
            at[j] = usize::MAX;
        }
        normal.push(row);
    }
    Ok(normal)
}

struct Point {
    x: Vec<f64>,
    f: Vec<f64>,
    jac: Vec<Row>,
    phi: Vec<f64>,
    partials: Vec<(f64, f64)>,
    merit: f64,
}
impl Point {
    fn linearization(&self) -> Vec<Row> {
        self.jac
            .iter()
            .zip(&self.partials)
            .enumerate()
            .map(|(i, (jac, &(a, b)))| {
                let mut row = if b == 0. {
                    vec![]
                } else {
                    jac.iter().map(|&(j, g)| (j, b * g)).collect()
                };
                if a != 0. {
                    add(&mut row, i, a);
                }
                row
            })
            .collect()
    }
}

struct Newton<'a> {
    p: &'a Problem,
    budget: Budget,
    start: Vec<f64>,
    cols: Vec<usize>,
    rows: Vec<usize>,
    place: Vec<Option<usize>>,
    cs: Vec<f64>,
    rs: Vec<f64>,
    exact: bool,
    slopes: Vec<Option<Row>>,
    best: (f64, Vec<f64>),
    polished: Vec<f64>,
}
impl<'a> Newton<'a> {
    fn new(p: &'a Problem, start: Vec<f64>, budget: Budget) -> Option<Self> {
        let cols = p
            .cols
            .iter()
            .enumerate()
            .filter_map(|(j, v)| (v.lo != v.up).then_some(j))
            .collect::<Vec<_>>();
        let mut place = vec![None; p.cols.len()];
        let n = cols.len();
        for (k, &j) in cols.iter().enumerate() {
            place[j] = Some(k);
        }
        let mut rows = vec![usize::MAX; n];
        for (i, j) in matching(p, false)?.into_iter().enumerate() {
            if let Some(k) = place[j] {
                rows[k] = i;
            }
        }
        if rows.contains(&usize::MAX) {
            return None;
        }
        // Where collection lost a constant, evaluate the source graph
        // during the search too. Restore linear slopes before scaling.
        let mut exact = false;
        let mut slopes = Vec::with_capacity(n);
        for &i in &rows {
            let row = &p.rows[i];
            if !exact
                && let Some(at) = row.evaluate(&start)
                && let Some(target) = row.middle(&start)
                && (target - row.accurate(&start, &at)).abs() > 1e-9
            {
                exact = true;
            }
            let coefficients = row.affine.as_ref().and_then(|a| {
                let gradient = crate::proof::slopes(&row.expression)?;
                if gradient.iter().any(|&(j, g)| {
                    j < p.cols.len()
                        && p.cols[j].lo != p.cols[j].up
                        && (g - a.terms.get(&j).copied().unwrap_or(0.)).abs() > 1e-12 * g.abs()
                }) {
                    exact = true;
                }
                Some(gradient)
            });
            slopes.push(coefficients);
        }
        Some(Self {
            p,
            budget,
            cols,
            rows,
            place,
            cs: vec![1.; n],
            rs: vec![1.; n],
            exact,
            slopes,
            best: (f64::INFINITY, start.clone()),
            polished: start.clone(),
            start,
        })
    }
    fn full(&self, x: &[f64]) -> Vec<f64> {
        let mut point = self.start.clone();
        for (&j, &v) in self.cols.iter().zip(x) {
            point[j] = v;
        }
        point
    }
    fn bounds(&self, i: usize) -> (f64, f64) {
        let v = &self.p.cols[self.cols[i]];
        (v.lo, v.up)
    }
    fn raw(&self, x: &[f64]) -> Option<(Vec<f64>, Vec<Row>)> {
        let full = self.full(x);
        let mut values = Vec::with_capacity(x.len());
        let mut grads = Vec::with_capacity(x.len());
        for (k, &i) in self.rows.iter().enumerate() {
            let row = &self.p.rows[i];
            let mut order = vec![];
            let eval = row.evaluate_with(&full, |j| order.push(j))?;
            let v = if self.exact {
                row.middle(&full).unwrap_or(eval.value)
            } else {
                row.accurate(&full, &eval)
            };
            if !v.is_finite() {
                return None;
            }
            let mut jac = Vec::with_capacity(eval.gradient.len());
            let mut append = |j: usize, g: f64| -> Option<()> {
                if !g.is_finite() {
                    return None;
                }
                if g != 0.
                    && let Some(c) = *self.place.get(j)?
                {
                    jac.push((c, g));
                }
                Some(())
            };
            if self.exact
                && let Some(slopes) = &self.slopes[k]
            {
                for &(j, g) in slopes {
                    append(j, g)?;
                }
            } else if self.exact
                && row.affine.is_none()
                && let Some(grad) = super::gradient::written(row, &full)
            {
                for (j, g) in grad {
                    append(j, g)?;
                }
            } else if let Some(a) = &row.affine {
                for (j, g) in a.ordered() {
                    append(j, g)?;
                }
            } else {
                for j in order {
                    if let Some(&g) = eval.gradient.get(&j) {
                        append(j, g)?;
                    }
                }
            }
            values.push(v);
            grads.push(jac);
        }
        Some((values, grads))
    }
    fn scale(&mut self, x: &[f64], balance: bool, own: bool) -> Option<()> {
        let (_, grads) = self.raw(x)?;
        for (i, &v) in x.iter().enumerate() {
            let (lo, up) = self.bounds(i);
            let sized = v.abs() > 1e-6 || own && v != 0.;
            let magnitude = if sized { v.abs() } else { 1. };
            self.cs[i] = magnitude.min(1e9).min(up - lo);
        }
        for _ in 0..if balance { 10 } else { 1 } {
            for (s, row) in self.rs.iter_mut().zip(&grads) {
                let norm = row
                    .iter()
                    .map(|&(j, g)| g.abs() * self.cs[j])
                    .reduce(f64::max)
                    .unwrap_or(1.);
                *s = 1. / norm.max(1e-300);
            }
            if balance {
                let mut largest = vec![0f64; x.len()];
                for (&s, row) in self.rs.iter().zip(&grads) {
                    for &(j, g) in row {
                        largest[j] = largest[j].max(g.abs() * self.cs[j] * s);
                    }
                }
                for (scale, m) in self.cs.iter_mut().zip(largest) {
                    if m > 0. {
                        *scale /= m.sqrt();
                    }
                }
            }
        }
        Some(())
    }
    /// Scales with which every slope is near 1 and the largest row value,
    /// too. The slopes of one column can belong to quantities in dollars and
    /// to prices per dollar, so the largest one says little. None if no
    /// column needs them.
    fn units(&mut self, x: &[f64]) -> Option<()> {
        let (values, grads) = self.raw(x)?;
        let n = x.len();
        let mut place = vec![(0., 0.); n];
        let mean = |(total, count): (f64, f64)| if count > 0. { total / count } else { 0. };
        // Logarithms, so that sums stand for products.
        let (mut cs, mut rs) = (vec![0.; n], vec![0.; n]);
        for _ in 0..ROUNDS {
            let mut change = 0f64;
            place.fill((0., 0.));
            for (row, s) in grads.iter().zip(&mut rs) {
                let each = row.iter().map(|&(j, g)| g.abs().ln() + cs[j]);
                *s = -mean(each.fold((0., 0.), |(sum, k), v| (sum + v, k + 1.)));
                for &(j, g) in row {
                    place[j].0 += g.abs().ln() + *s;
                    place[j].1 += 1.;
                }
            }
            for (c, &p) in cs.iter_mut().zip(&place) {
                let to = -mean(p);
                change = change.max((to - *c).abs());
                *c = to;
            }
            if change < 1e-3 {
                break;
            }
        }
        let largest = |i: f64, (v, s): (&f64, &f64)| i.max(v.abs().ln() + s);
        let size = values.iter().zip(&rs).fold(f64::NEG_INFINITY, largest);
        let size = if size.is_finite() { size } else { 0. };
        let all = || cs.iter().map(|c| c + size);
        let widest = all().fold(0f64, |m, c| m.max(c.abs()));
        if widest < WIDE.ln() || !widest.is_finite() {
            return None;
        }
        self.cs = all().map(|c| c.clamp(-300., 300.).exp()).collect();
        self.rs = rs
            .iter()
            .map(|s| (s - size).clamp(-300., 300.).exp())
            .collect();
        Some(())
    }
    fn at(&self, x: Vec<f64>, prox: Option<(f64, &[f64])>) -> Option<Point> {
        let (mut f, mut jac) = self.raw(&x)?;
        let mut phi = Vec::with_capacity(x.len());
        let mut partials = Vec::with_capacity(x.len());
        for i in 0..x.len() {
            let c = self.cs[i];
            let s = self.rs[i];
            f[i] *= s;
            for (j, g) in &mut jac[i] {
                *g = *g * self.cs[*j] * s;
            }
            if let Some((weight, center)) = prox
                && self.p.rows[self.rows[i]].pair.is_some()
            {
                f[i] += weight * (x[i] - center[i]) / c;
                add(&mut jac[i], i, weight);
            }
            let (lo, up) = self.bounds(i);
            let (inner, da, db) = fischer((up - x[i]) / c, -f[i]);
            let (v, a, b) = fischer((x[i] - lo) / c, -inner);
            phi.push(v);
            partials.push((a + b * da, b * db));
        }
        let merit = 0.5 * sum(phi.iter().map(|v| v * v));
        merit.is_finite().then_some(Point {
            x,
            f,
            jac,
            phi,
            partials,
            merit,
        })
    }
    fn moved(&self, x: &[f64], d: &[f64], t: f64) -> Vec<f64> {
        x.iter()
            .zip(d)
            .enumerate()
            .map(|(i, (&v, &s))| {
                let (lo, up) = self.bounds(i);
                (v + t * s * self.cs[i]).max(lo).min(up)
            })
            .collect()
    }
    fn damped(&self, rows: &[Row], gradient: &[f64], damping: f64) -> Search<Step> {
        let normal = normal_matrix(rows, damping, &self.budget)?;
        sparse::solve(normal, gradient.iter().map(|g| -g).collect(), &self.budget)
    }
    fn search(
        &self,
        p: &Point,
        d: &[f64],
        gradient: &[f64],
        reference: f64,
        prox: Option<(f64, &[f64])>,
    ) -> Option<Point> {
        let mut t = 1.;
        while t > 1e-10 {
            let x = self.moved(&p.x, d, t);
            if x == p.x {
                return None;
            }
            let slope = sum((0..x.len()).map(|i| gradient[i] * (x[i] - p.x[i]) / self.cs[i]));
            if slope < 0.
                && let Some(trial) = self.at(x, prox)
                && trial.merit <= reference + 1e-4 * slope
            {
                return Some(trial);
            }
            t *= 0.5;
        }
        None
    }

    /// Work on the active bounds directly and solve only the remaining
    /// equations. Retain the last certified point if refinement stalls.
    fn polish(&mut self, mut x: Vec<f64>) -> Search<Step> {
        let mut solution = None;
        let mut last = f64::INFINITY;
        for _ in 0..12 {
            let Some(q) = self.at(x.clone(), None) else {
                break;
            };
            let mut rows = Vec::with_capacity(x.len());
            let mut rhs = Vec::with_capacity(x.len());
            let mut worst = 0f64;
            let mut fixed = vec![];
            for (i, jac) in q.jac.into_iter().enumerate() {
                let (lo, up) = self.bounds(i);
                let goal = (x[i] - q.f[i] * self.cs[i]).max(lo).min(up);
                let step = (goal - x[i]) / self.cs[i];
                worst = worst.max(step.abs());
                if goal == lo || goal == up {
                    rows.push(vec![(i, 1.)]);
                    rhs.push(step);
                    fixed.push((i, goal));
                } else {
                    rows.push(jac);
                    rhs.push(-q.f[i]);
                }
            }
            if solution.is_some() && worst >= last {
                break;
            }
            self.polished = self.full(&x);
            if certificate::solved(self.p, &self.polished) {
                solution = Some(self.polished.clone());
                last = worst;
                if worst == 0. {
                    break;
                }
            } else if solution.is_some() || worst >= 1e3 {
                break;
            }
            if let Err(stop) = self.budget.count() {
                if solution.is_some() {
                    break;
                }
                return Err(stop);
            }
            let d = if let Some(d) = sparse::solve(rows.clone(), rhs.clone(), &self.budget)? {
                d
            } else {
                let gradient = transpose(&rows, &rhs)
                    .into_iter()
                    .map(|g| -g)
                    .collect::<Vec<_>>();
                let Some(d) = self.damped(&rows, &gradient, 1e-10)? else {
                    break;
                };
                d
            };
            x = self.moved(&x, &d, 1.);
            for (i, v) in fixed {
                x[i] = v;
            }
        }
        Ok(solution)
    }
    /// The solution with the columns at a bound that this point has there.
    fn confirmed(&mut self, x: Vec<f64>) -> Search<Step> {
        if let Some(y) = self.polish(x)? {
            return Ok(Some(y));
        }
        let near = crate::nonlinear::newton::NEAR;
        let at = crate::nonlinear::complementarity::settled(self.p, &self.polished, 0, near);
        Ok(at.map(|at| at.x))
    }
    fn descend(&mut self, x: &[f64], prox: Option<(f64, &[f64])>) -> Search<(Step, Option<Point>)> {
        let Some(mut p) = self.at(x.to_vec(), prox) else {
            return Ok((None, None));
        };
        let mut history = vec![p.merit];
        let mut polished = f64::INFINITY;
        let n = x.len();
        for _ in 0..if prox.is_some() { 50 } else { 200 } {
            if prox.is_none() {
                if p.merit < self.best.0 {
                    self.best = (p.merit, self.full(&p.x));
                }
                if p.merit < (1e-2 * n as f64).min(1e-2 * polished) {
                    polished = p.merit;
                    if let Some(y) = self.confirmed(p.x.clone())? {
                        return Ok((Some(y), Some(p)));
                    }
                    if certificate::undecided(self.p, &self.polished) {
                        self.best = (0., self.polished.clone());
                        return Err(Stop::Precision);
                    }
                }
            }
            if p.merit < 1e-28 {
                break;
            }
            self.budget.count()?;
            let rows = p.linearization();
            let gradient = transpose(&rows, &p.phi);
            let d = sparse::solve(
                rows.clone(),
                p.phi.iter().map(|v| -v).collect(),
                &self.budget,
            )?;
            let reference = history.iter().rev().take(4).copied().fold(0., f64::max);
            let mut next = d.and_then(|d| self.search(&p, &d, &gradient, reference, prox));
            if next.is_none() {
                let damping = (2. * p.merit).sqrt().min(1.) * 1e-2;
                next = self
                    .damped(&rows, &gradient, damping)?
                    .and_then(|d| self.search(&p, &d, &gradient, p.merit, prox));
            }
            if next.is_none() {
                let d = gradient.iter().map(|g| -g).collect::<Vec<_>>();
                next = self.search(&p, &d, &gradient, p.merit, prox);
            }
            let Some(trial) = next else {
                break;
            };
            p = trial;
            history.push(p.merit);
            if history.len() > 30 {
                let (before, recent) = history.split_at(history.len() - 30);
                let lowest = |a: &[f64]| a.iter().copied().fold(f64::INFINITY, f64::min);
                if lowest(recent) > 0.99 * lowest(before) {
                    break;
                }
            }
        }
        if prox.is_none() && p.merit < self.best.0 {
            self.best = (p.merit, self.full(&p.x));
        }
        Ok((None, Some(p)))
    }
    fn solve(&mut self) -> Search<Step> {
        if self.cols.is_empty() {
            return Ok(None);
        }
        let start = self.cols.iter().map(|&j| self.start[j]).collect::<Vec<_>>();
        let mut random = Generator::new(0);
        // A level such as 1e-8 can be zero or a quantity in large units.
        let tiny = start.iter().any(|v| *v != 0. && v.abs() <= 1e-6);
        'start: for (size, balance, own) in [
            (0., false, false),
            (0., true, false),
            (0., false, true),
            (0.1, false, false),
            (1., true, false),
            (1., true, false),
            (10., false, false),
        ] {
            if own && !tiny {
                continue;
            }
            let mut x = start.clone();
            if size > 0. {
                for (i, v) in x.iter_mut().enumerate() {
                    let (lo, up) = self.bounds(i);
                    let mut step = size * v.abs().max(1.) * (2. * random.unit() - 1.);
                    if lo.is_finite() {
                        step = step.abs();
                    } else if up.is_finite() {
                        step = -step.abs();
                    }
                    *v = (*v + step).max(lo).min(up);
                    if up - lo < step.abs() {
                        let between = lo + (up - lo) * random.unit();
                        *v = match random.below(3) {
                            Some(0) => lo,
                            Some(1) => up,
                            _ => between,
                        };
                    }
                }
            }
            if self.scale(&x, balance, own).is_none() {
                continue;
            }
            if let (Some(v), _) = self.descend(&x, None)? {
                return Ok(Some(v));
            }
            // Follow nearby regularized systems, reducing the proximal
            // coefficient by a decade at each stage. Certify only the
            // final unregularized solution.
            for k in 0..8 {
                let weight = 10f64.powi(-k);
                let Some(trial) = self.descend(&x, Some((weight, &x)))?.1 else {
                    continue 'start;
                };
                if trial.merit > 1e-8 {
                    continue 'start;
                }
                x = trial.x;
            }
            if let (Some(v), _) = self.descend(&x, None)? {
                return Ok(Some(v));
            }
        }
        Ok(None)
    }
}

/// Where the search ended.
pub(super) struct End {
    pub point: Vec<f64>,
    pub stop: u8,
    pub iterations: i32,
    /// Every start ended away from a solution. If one came within the
    /// tolerance in the units of the search, the point is no evidence that
    /// the model has none, however far its equations are from holding.
    pub violated: bool,
}

/// The solution that the search finds in units in which the slopes are near
/// 1, with the number of steps to it. None if the units of the model are as
/// good, or if it finds none.
pub(super) fn in_units(p: &Problem, x: &[f64], budget: Budget) -> Option<(Vec<f64>, i32)> {
    let mut search = Newton::new(p, x.to_vec(), budget)?;
    let start: Vec<_> = search.cols.iter().map(|&j| x[j]).collect();
    search.units(&start)?;
    let found = search.descend(&start, None).ok()?.0?;
    // What rounding leaves of a quantity that is zero, as in a market
    // without trade, is large beside the other terms of its equation.
    let mut clean = found.clone();
    for (&j, c) in search.cols.iter().zip(&search.cs) {
        let near = |bound: f64| (found[j] - bound).abs() < 1e-12 * c;
        if let Some(bound) = [p.cols[j].lo, p.cols[j].up].into_iter().find(|&b| near(b)) {
            clean[j] = bound;
        }
    }
    let solved = certificate::solved(p, &clean);
    Some((if solved { clean } else { found }, search.budget.iterations))
}

pub(super) fn candidate(p: &Problem, x: Vec<f64>, budget: Budget) -> Option<End> {
    let mut search = Newton::new(p, x, budget)?;
    let ended = search.solve();
    let near = 0.5 * certificate::TOL * certificate::TOL;
    let violated = matches!(ended, Ok(None)) && search.best.0 > near;
    let (point, stop) = match ended {
        Ok(Some(v)) => (v, 1),
        Ok(None) => (search.best.1, if search.best.0.is_finite() { 1 } else { 5 }),
        Err(stopped) => (search.best.1, stopped as u8),
    };
    Some(End {
        point,
        stop,
        iterations: search.budget.iterations,
        violated,
    })
}

#[cfg(test)]
mod tests {
    #[test]
    fn normal_equations_keep_the_outer_product_order() {
        use super::{Budget, add, normal_matrix};
        let rows = vec![
            vec![(2, 1e16), (0, 1.), (1, -3.)],
            vec![(0, 1.), (2, 1.)],
            vec![(2, -1e16), (1, -3.), (0, 1.)],
            vec![],
        ];
        let mut old = (0..rows.len()).map(|i| vec![(i, 0.1)]).collect::<Vec<_>>();
        for row in &rows {
            for &(i, a) in row {
                for &(j, b) in row {
                    add(&mut old[i], j, a * b);
                }
            }
        }
        assert_eq!(
            normal_matrix(&rows, 0.1, &Budget::new(1., 10)).unwrap(),
            old
        );
    }

    #[test]
    fn fischer_signs_extreme_scales_and_unbounded_distance() {
        use super::fischer;
        assert_eq!(fischer(f64::INFINITY, -2.), (-2., 0., 1.));
        assert_eq!(fischer(1e16, 1.).0, 1.);
        assert!(fischer(-1., 1.).0 < 0.);
        assert_eq!(fischer(0., 0.).0, 0.);
    }
}
