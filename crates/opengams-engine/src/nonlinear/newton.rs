//! Newton's method for equations that leave no free column undetermined.
//! Its result is only a candidate: every caller applies the check that the
//! solution of any solver needs, and uses it only if the general solvers
//! find no solution.
use super::between::Between;
use super::{Candidate, Program, System, schedule, square};
use crate::arithmetic::compensated as sum;
use crate::ast::Solve;
use crate::generate::{Problem, Row, residual::Evaluation};
use crate::mcp::sparse::{self, Factors};
use crate::mcp::{Budget, Stop};
use crate::proof::quadratic;
use crate::results::Solution;

/// The largest part of the time and of the step limit for this attempt.
/// The general solvers get the rest of the time, and all of the steps.
pub(super) const SHARE: i32 = 4;
const STEPS: i32 = 60;
/// Below this step limit every step would be missed later.
const PATIENCE: i32 = 100;
/// Largest residual of a converged point, relative to the slopes.
const RESIDUAL: f64 = 1e-9;
/// No step improves a residual below this one.
const ROUNDING: f64 = 1e-15;
const SHORTEST: f64 = 1e-7;
/// The largest number of choices which columns rest at a bound in a step.
const ROUNDS: usize = 10;
/// The largest step by a factor, as the logarithm of it.
const FACTOR: f64 = 3.;
/// What the square of a scaled step costs beside the squares of the
/// residuals, if the equations leave a direction open.
const DAMPING: f64 = 1e-10;
/// A root this close to an accepted point is the one that it stands for.
pub(crate) const NEAR: f64 = 1e-3;
/// Rounding alone can leave this residual in an exact root.
const EXACT: f64 = 1e-14;

pub(crate) struct Root {
    pub x: Vec<f64>,
    /// Whether the last step went its full length. A shortened one can
    /// end beside the root.
    whole: bool,
    pub steps: i32,
    /// The largest residual relative to the slopes of its row.
    residual: f64,
    /// The size of the last Newton step relative to the columns.
    step: f64,
}

impl Root {
    /// The solution that this root stands for. Rounding can leave a large
    /// residual in large units. Then only a refined point counts.
    fn settled(&self, settled: impl Fn(&[f64]) -> Option<Between>) -> Option<Between> {
        settled(&self.x).filter(|at| self.residual <= super::TOL || at.refined())
    }
}

struct Equations<'a> {
    p: &'a Problem,
    graph: Program,
    qdldl_sym: std::cell::RefCell<Option<sparse::qdldl::QdldlSymbolic>>,
    /// Free columns, and the place of every column among them.
    free: Vec<usize>,
    place: Vec<Option<usize>>,
    /// Rows with a free column, and the place of every row among them.
    /// The check judges the others.
    rows: Vec<usize>,
    own: Vec<Option<usize>>,
    budget: Budget,
    /// No step improves a residual below this one.
    rounding: f64,
    /// Whether to take the shortest step that meets the equations, which
    /// also exists if they repeat each other.
    damped: bool,
    /// Whether a column as good as at its bound has shortened a step, and
    /// whether such columns stop there without holding the others back.
    held: bool,
    clamped: bool,
    /// Whether the check of an equation system judges the root.
    checked: bool,
    /// Whether any point that meets the equations will do. Then a smaller
    /// residual also counts as progress. Along a direction that they hardly
    /// determine the length of the next step says little.
    any: bool,
    /// Whether a positive column moves by a factor. No step then leads past
    /// zero, however far off the start is.
    by_factor: bool,
}

/// Whether a column stays at its bound for one step. Each can be released
/// once.
#[derive(Clone, Copy, PartialEq)]
enum Rest {
    No,
    Yes,
    Released,
}

/// Values and slopes at a point.
struct Point {
    x: Vec<f64>,
    values: Vec<f64>,
    slopes: Vec<f64>,
}

enum SolverFactors {
    Lu(Factors),
    Qdldl(sparse::qdldl::Qdldl),
}

impl SolverFactors {
    fn solve(&self, rhs: Vec<f64>) -> Option<Vec<f64>> {
        match self {
            Self::Lu(f) => f.solve(rhs),
            Self::Qdldl(f) => f.solve(&rhs),
        }
    }
    fn solve_transposed(&self, rhs: Vec<f64>) -> Option<Vec<f64>> {
        match self {
            Self::Lu(f) => f.solve_transposed(rhs),
            Self::Qdldl(f) => f.solve(&rhs),
        }
    }
}

/// A factored Jacobian with rows and columns near one. More rows than
/// columns meet at the least squares, through the augmented system
/// [I B; B' 0]. With a damped step the last block is -DAMPING * I.
struct Linear {
    factors: SolverFactors,
    row_scale: Vec<f64>,
    col_scale: Vec<f64>,
    /// The size of every free column at this point.
    sizes: Vec<f64>,
    square: bool,
}
impl Linear {
    /// The scaled step from a point with these row values.
    fn step(&self, values: &[f64]) -> Option<Vec<f64>> {
        let mut rhs: Vec<f64> = values
            .iter()
            .zip(&self.row_scale)
            .map(|(v, w)| -v * w)
            .collect();
        if self.square {
            return self.factors.solve(rhs);
        }
        rhs.resize(self.row_scale.len() + self.col_scale.len(), 0.);
        let mut all = self.factors.solve(rhs)?;
        Some(all.split_off(self.row_scale.len()))
    }
    /// Row multipliers whose slopes add up to the gradient, the shortest
    /// ones if several do.
    fn prices(&self, gradient: &[f64]) -> Option<Vec<f64>> {
        let scaled = gradient.iter().zip(&self.col_scale).map(|(g, c)| g * c);
        let m = self.row_scale.len();
        let mut prices = if self.square {
            self.factors.solve_transposed(scaled.collect())?
        } else {
            let mut rhs = vec![0.; m];
            rhs.extend(scaled);
            self.factors.solve(rhs)?
        };
        prices.truncate(m);
        for (y, w) in prices.iter_mut().zip(&self.row_scale) {
            *y *= w;
        }
        Some(prices)
    }
}

fn relative(values: &[f64], row_scale: &[f64]) -> f64 {
    let each = values.iter().zip(row_scale).map(|(v, w)| (v * w).abs());
    each.fold(0., f64::max)
}

fn norm(x: &[f64]) -> f64 {
    sum(x.iter().map(|v| v * v)).sqrt()
}

impl<'a> Equations<'a> {
    /// None if the equations leave a column open, or have no slopes.
    fn new<'b>(
        p: &'a Problem,
        rows: impl IntoIterator<Item = &'b Row>,
        line: usize,
        budget: Budget,
    ) -> Option<Self> {
        let system = Self::open(p, rows, line, budget)?;
        let free = p.cols.iter().filter(|v| v.lo != v.up).count();
        (system.rows.len() >= free && system.free.len() == free).then_some(system)
    }

    /// The equations with the columns that they contain, also if they leave
    /// some of them open. Then only damped steps exist.
    fn open<'b>(
        p: &'a Problem,
        rows: impl IntoIterator<Item = &'b Row>,
        line: usize,
        budget: Budget,
    ) -> Option<Self> {
        let rows: Vec<_> = rows.into_iter().collect();
        // The size limit can only refuse this attempt, not the model.
        let graph = schedule(p.cols.len(), rows, line, false).ok()?;
        let mut own = vec![None; graph.rows()];
        let mut seen = vec![false; p.cols.len()];
        for &[i, j] in graph.jacobian_pattern() {
            if p.cols[j as usize].lo != p.cols[j as usize].up {
                own[i as usize] = Some(0);
                seen[j as usize] = true;
            }
        }
        let free: Vec<_> = (0..seen.len()).filter(|&j| seen[j]).collect();
        let mut place = vec![None; p.cols.len()];
        for (k, &j) in free.iter().enumerate() {
            place[j] = Some(k);
        }
        let rows: Vec<_> = (0..own.len()).filter(|&i| own[i].is_some()).collect();
        for (k, &i) in rows.iter().enumerate() {
            own[i] = Some(k);
        }
        (!free.is_empty()).then_some(Self {
            p,
            graph,
            qdldl_sym: std::cell::RefCell::new(None),
            free,
            place,
            rows,
            own,
            budget,
            rounding: ROUNDING,
            damped: false,
            held: false,
            clamped: false,
            checked: false,
            any: false,
            by_factor: false,
        })
    }

    fn at(&mut self, x: Vec<f64>) -> Option<Point> {
        let mut all = vec![0.; self.graph.rows()];
        if !self.graph.constraints(&x, &mut all) {
            return None;
        }
        let values: Vec<_> = self.rows.iter().map(|&i| all[i]).collect();
        // Most trial points fail here, before their slopes are needed.
        if values.iter().any(|v| !v.is_finite()) {
            return None;
        }
        Some(Point {
            x,
            values,
            slopes: Vec::new(),
        })
    }

    /// The rows of the Jacobian and the size of the slopes of each.
    fn slopes(&mut self, at: &mut Point) -> Option<(Vec<sparse::Row>, Vec<f64>)> {
        at.slopes.resize(self.graph.jacobian_pattern().len(), 0.);
        if !self.graph.jacobian(&at.x, &mut at.slopes) {
            return None;
        }
        let m = self.rows.len();
        let mut row_scale = vec![0f64; m];
        let mut matrix = vec![Vec::new(); m];
        for (&[i, j], &g) in self.graph.jacobian_pattern().iter().zip(&at.slopes) {
            let (Some(i), Some(j)) = (self.own[i as usize], self.place[j as usize]) else {
                continue;
            };
            if !g.is_finite() {
                return None;
            }
            row_scale[i] = row_scale[i].max(g.abs());
            matrix[i].push((j, g));
        }
        for w in &mut row_scale {
            *w = 1. / w.max(1e-8);
        }
        Some((matrix, row_scale))
    }

    /// The size of every free column. One at 0, as a trade balance can be,
    /// counts by the terms that it stands beside.
    fn sizes(&self, x: &[f64], matrix: &[sparse::Row]) -> Vec<f64> {
        let mut beside = vec![f64::INFINITY; self.free.len()];
        for row in matrix {
            let terms = row.iter().map(|&(k, g)| (g * x[self.free[k]]).abs());
            let largest = terms.fold(0., f64::max);
            for &(k, g) in row.iter().filter(|(_, g)| *g != 0.) {
                beside[k] = beside[k].min(largest / g.abs());
            }
        }
        let each = self.free.iter().zip(beside);
        each.map(|(&j, b)| x[j].abs().max(b.min(f64::MAX)).max(1e-3))
            .collect()
    }

    fn linear(
        &self,
        at: &Point,
        mut matrix: Vec<sparse::Row>,
        row_scale: Vec<f64>,
        resting: &[Rest],
    ) -> std::result::Result<Option<Linear>, Stop> {
        let (m, n) = (self.rows.len(), self.free.len());
        let sizes = self.sizes(&at.x, &matrix);
        let mut col_scale = sizes.clone();
        if self.damped {
            // The damping must not hold a column that is small in its rows.
            let mut largest = vec![0f64; n];
            for (row, w) in matrix.iter().zip(&row_scale) {
                for &(j, g) in row {
                    largest[j] = largest[j].max((g * w).abs());
                }
            }
            for (c, g) in col_scale.iter_mut().zip(largest).filter(|(_, g)| *g > 0.) {
                *c = 1. / g;
            }
        }
        let square = m == n && !self.damped && !resting.contains(&Rest::Yes);
        // On large sparse systems dynamic pivot selection can fill most
        // of a row. Try a fixed order only when the diagonal permits it.
        let order = if square && n >= 1_000 {
            sparse::dominant::order(&matrix)
        } else {
            None
        };
        for (row, w) in matrix.iter_mut().zip(&row_scale) {
            for (j, g) in row.iter_mut() {
                *g *= w * col_scale[*j];
            }
        }
        if let Some(order) = order
            && let Some(factors) = sparse::dominant::factor(&matrix, &order, &self.budget)?
        {
            return Ok(Some(Linear {
                factors: SolverFactors::Lu(factors),
                row_scale,
                col_scale,
                sizes,
                square,
            }));
        }
        for row in &mut matrix {
            row.retain(|&(j, g)| g != 0. && resting[j] != Rest::Yes);
        }
        if !square {
            let mut below = vec![Vec::new(); n];
            for (i, row) in matrix.iter_mut().enumerate() {
                for (j, g) in row.iter_mut() {
                    below[*j].push((i, *g));
                    *j += m;
                }
                row.push((i, 1.));
            }
            for (j, row) in below.iter_mut().enumerate() {
                if resting[j] == Rest::Yes {
                    row.push((m + j, 1.));
                } else if self.damped {
                    row.push((m + j, -DAMPING));
                }
            }
            matrix.append(&mut below);
            // A damped augmented system [I, B; B^T, -eps*I] (with decoupled +1
            // diagonals for resting columns) is symmetric quasi-definite and
            // factors directly via AMD + QDLDL without fill-heavy Markowitz LU.
            if self.damped && m + n >= 128 {
                let mut sym = self.qdldl_sym.borrow_mut();
                if let Some(factors) =
                    sparse::qdldl::Qdldl::factor(&mut matrix, &self.budget, &mut sym)?
                {
                    return Ok(Some(Linear {
                        factors: SolverFactors::Qdldl(factors),
                        row_scale,
                        col_scale,
                        sizes,
                        square,
                    }));
                }
            }
        }
        Ok(sparse::factor(matrix, &self.budget)?.map(|factors| Linear {
            factors: SolverFactors::Lu(factors),
            row_scale,
            col_scale,
            sizes,
            square,
        }))
    }

    /// The residual of a point relative to the slopes.
    fn residual(&mut self, x: &[f64]) -> Option<f64> {
        let mut at = self.at(x.to_vec())?;
        let (_, row_scale) = self.slopes(&mut at)?;
        Some(relative(&at.values, &row_scale))
    }

    /// The largest part of a step that leaves a tenth of the distance to
    /// every bound ahead of it.
    fn reach(&self, x: &[f64], step: &[f64]) -> f64 {
        let mut reach = 1f64;
        for (&j, &d) in self.free.iter().zip(step) {
            if self.multiplies(x, j) {
                continue;
            }
            let distance = self.ahead(x, j, d);
            if d != 0. && distance.is_finite() && distance > 1e-12 {
                reach = reach.min(0.9 * distance / d.abs());
            }
        }
        reach
    }

    /// The distance to the bound that the step of this column leads to.
    fn ahead(&self, x: &[f64], j: usize, d: f64) -> f64 {
        let v = &self.p.cols[j];
        if d < 0. { x[j] - v.lo } else { v.up - x[j] }
    }

    /// Let the columns rest that are as good as at a bound and would leave
    /// through it, and release those that the equations draw back inside.
    /// Returns whether there is any change.
    fn rest(
        &self,
        at: &Point,
        matrix: &[sparse::Row],
        row_scale: &[f64],
        step: &[f64],
        resting: &mut [Rest],
    ) -> bool {
        let mut pull = vec![0.; step.len()];
        if resting.iter().any(|r| *r != Rest::No) {
            for ((row, w), value) in matrix.iter().zip(row_scale).zip(&at.values) {
                let rest = value + sum(row.iter().map(|&(j, g)| g * step[j]));
                for &(j, g) in row {
                    pull[j] -= w * w * g * rest;
                }
            }
        }
        let mut change = false;
        for (k, &j) in self.free.iter().enumerate() {
            // A step by a factor never reaches the bound.
            let free = self.multiplies(&at.x, j);
            let near = |d: f64| !free && self.ahead(&at.x, j, d) < super::TOL;
            let next = match resting[k] {
                Rest::No if near(step[k]) && step[k].abs() > self.ahead(&at.x, j, step[k]) => {
                    Rest::Yes
                }
                Rest::Yes if pull[k] != 0. && !near(pull[k]) => Rest::Released,
                other => other,
            };
            change |= next != resting[k];
            resting[k] = next;
        }
        change
    }

    fn multiplies(&self, x: &[f64], j: usize) -> bool {
        self.by_factor && self.p.cols[j].lo >= 0. && x[j] > 0.
    }

    /// The level of a column after a part of its step.
    fn moved(&self, x: &[f64], j: usize, d: f64) -> f64 {
        let v = &self.p.cols[j];
        let to = if self.multiplies(x, j) {
            x[j] * (d / x[j]).clamp(-FACTOR, FACTOR).exp()
        } else {
            x[j] + d
        };
        to.max(v.lo).min(v.up)
    }

    /// Follow Newton steps. The next step with the same factors, not the
    /// residual, judges a trial point. So the units of the rows and their
    /// curvature far from the solution do not matter.
    ///
    /// A multiplier in mu*x =e= 0 that is nearly zero can shorten each step
    /// to almost nothing. If no root was found for that reason, a second
    /// search lets such columns go to their bound.
    fn search(&mut self, start: Vec<f64>) -> Option<Root> {
        let first = self.once(start.clone());
        let found = |root: &Option<Root>| root.as_ref().is_some_and(|r| r.residual <= super::TOL);
        if found(&first) || !self.held {
            return first.map(|root| self.polished(root));
        }
        let steps = std::mem::take(&mut self.budget.iterations);
        self.clamped = true;
        let second = self.once(start).filter(|r| r.residual <= super::TOL);
        let second = second.map(|root| self.polished(root));
        self.clamped = false;
        if second.is_none() {
            self.budget.iterations = steps;
        }
        second.or(first)
    }

    /// Rounding in one equation with large terms can end the search while
    /// another one still misses its tolerance. Then a few more steps help.
    fn polished(&mut self, root: Root) -> Root {
        if !self.checked
            || root.residual > RESIDUAL
            || square::solved(self.p, &root.x).unwrap_or(true)
        {
            return root;
        }
        let more = self.once(root.x.clone());
        more.filter(|r| r.residual <= RESIDUAL).unwrap_or(root)
    }

    fn once(&mut self, start: Vec<f64>) -> Option<Root> {
        let mut best = None;
        let end = self.follow(start, &mut best);
        // A limit, or a singular matrix, can also end the last refinement.
        end.ok().flatten().or(best)
    }

    fn follow(
        &mut self,
        start: Vec<f64>,
        best: &mut Option<Root>,
    ) -> std::result::Result<Option<Root>, Stop> {
        let Some(mut at) = self.at(start) else {
            return Ok(None);
        };
        let mut last = f64::INFINITY;
        let mut whole = true;
        loop {
            let Some((matrix, row_scale)) = self.slopes(&mut at) else {
                return Ok(None);
            };
            let residual = relative(&at.values, &row_scale);
            let steps = self.budget.iterations;
            let found = |at: Point, step| Root {
                x: at.x,
                whole: whole && step == 0.,
                steps,
                residual,
                step,
            };
            // Go on below the tolerance as long as the steps still help. A
            // few more digits cost little so close to the root.
            if residual < RESIDUAL && (residual <= self.rounding || residual > last / 1.5) {
                return Ok(Some(found(at, 0.)));
            }
            if residual < RESIDUAL {
                *best = Some(Root {
                    x: at.x.clone(),
                    whole,
                    steps,
                    residual,
                    step: 0.,
                });
            }
            last = residual;
            let mut resting = vec![Rest::No; self.free.len()];
            let mut rounds = 0;
            let (linear, length, step) = loop {
                let linear = self.linear(&at, matrix.clone(), row_scale.clone(), &resting)?;
                let Some(linear) = linear else {
                    return Ok(None);
                };
                let Some(scaled) = linear.step(&at.values) else {
                    return Ok(None);
                };
                let step = scaled.iter().zip(&linear.col_scale);
                let step: Vec<_> = step.map(|(s, c)| s * c).collect();
                let change = self.rest(&at, &matrix, &row_scale, &step, &mut resting);
                self.held |= change;
                rounds += 1;
                if !self.clamped || !change || rounds == ROUNDS {
                    break (linear, norm(&scaled), step);
                }
            };
            let mut part = self.reach(&at.x, &step);
            let next = loop {
                if part <= SHORTEST {
                    break None;
                }
                self.budget.time()?;
                let mut x = at.x.clone();
                for (&j, d) in self.free.iter().zip(&step) {
                    x[j] = self.moved(&at.x, j, part * d);
                }
                let bound = 1. - part / 4.;
                let missing = |values: &[f64]| {
                    let each = values.iter().zip(&linear.row_scale);
                    norm(&each.map(|(v, w)| v * w).collect::<Vec<_>>())
                };
                if let Some(trial) = self.at(x)
                    && let Some(rest) = linear.step(&trial.values)
                    && (norm(&rest) <= bound * length
                        || self.any && missing(&trial.values) <= bound * missing(&at.values))
                {
                    break Some(trial);
                }
                part /= 2.;
            };
            let Some(next) = next else {
                return Ok(Some(found(at, length)));
            };
            self.budget.count()?;
            whole = part == 1.;
            at = next;
        }
    }
}

/// Newton steps with the slopes of one point, for residuals that the caller
/// knows better than binary64 does.
pub(super) struct Steps {
    linear: Linear,
    rows: Vec<usize>,
    free: Vec<usize>,
}

impl Steps {
    pub(super) fn new(
        p: &Problem,
        rows: &[&Row],
        line: usize,
        x: &[f64],
        damped: bool,
        by_terms: bool,
    ) -> Option<Self> {
        // Only the damped step exists if the equations leave a column open.
        let rows = rows.iter().copied();
        let mut system = if damped {
            Equations::open(p, rows, line, budget(p))?
        } else {
            equations(p, rows, line)?
        };
        system.damped = damped;
        let mut at = system.at(x.to_vec())?;
        let (matrix, mut row_scale) = system.slopes(&mut at)?;
        if by_terms {
            let sizes = system.sizes(&at.x, &matrix);
            for (w, row) in row_scale.iter_mut().zip(&matrix) {
                let terms = row.iter().map(|(j, g)| (g * sizes[*j]).abs());
                let largest = terms.fold(0., f64::max);
                if largest > 0. && largest.is_finite() {
                    *w = 1. / largest;
                }
            }
        }
        let none = vec![Rest::No; system.free.len()];
        let linear = system.linear(&at, matrix, row_scale, &none).ok()??;
        Some(Self {
            linear,
            rows: system.rows,
            free: system.free,
        })
    }

    /// The size of every free column.
    pub(super) fn sizes(&self) -> &[f64] {
        &self.linear.sizes
    }

    /// Whether there are as many equations as free columns, so that a full
    /// step meets each of them. Other steps meet at the least squares.
    pub(super) fn square(&self) -> bool {
        self.linear.square
    }

    /// How the equations repeat each other, from what such steps leave of
    /// them: with these weights their slopes add up to zero.
    pub(super) fn repeated(&self, residuals: &[f64]) -> Vec<f64> {
        let mut weights = vec![0.; residuals.len()];
        for (&i, w) in self.rows.iter().zip(&self.linear.row_scale) {
            weights[i] = residuals[i] * w * w;
        }
        weights
    }

    /// The step of every free column. A row without one has no say.
    pub(super) fn from(&self, residuals: &[f64]) -> Option<Vec<(usize, f64)>> {
        let values: Vec<_> = self.rows.iter().map(|&i| residuals[i]).collect();
        let scaled = self.linear.step(&values)?;
        let step = scaled
            .iter()
            .zip(&self.linear.col_scale)
            .map(|(s, c)| s * c);
        Some(self.free.iter().copied().zip(step).collect())
    }
}

impl Equations<'_> {
    /// Prepare another search. First from the same start, but the positive
    /// columns move by factors. After a large change of the data the old
    /// solution can be the worse start, so then the columns near 1, such as
    /// prices, are set to 1, and at last all the positive ones. False if
    /// there is no search left.
    fn again(&mut self, p: &Problem, start: &mut [f64]) -> bool {
        let positive = |j: usize, x: f64| p.cols[j].lo >= 0. && x > 0.;
        if self.damped || !self.free.iter().any(|&j| positive(j, start[j])) {
            return false;
        }
        let mut more = !self.by_factor;
        for widest in [100., f64::INFINITY] {
            if more {
                break;
            }
            for &j in &self.free {
                let x = &mut start[j];
                if positive(j, *x) && *x < widest && *x > 1. / widest {
                    let one = 1f64.max(p.cols[j].lo).min(p.cols[j].up);
                    more |= *x != one;
                    *x = one;
                }
            }
        }
        if !more {
            return false;
        }
        self.by_factor = true;
        // All the searches share the time of one.
        self.budget = Budget::new(self.budget.left(), steps(p));
        true
    }
}

fn steps(p: &Problem) -> i32 {
    let limit = option(p, "iterlim", 100_000.) as i32;
    if limit < PATIENCE {
        0
    } else {
        STEPS.min(limit / SHARE)
    }
}

fn option(p: &Problem, name: &str, default: f64) -> f64 {
    p.options.get(name).copied().unwrap_or(default)
}

fn equations<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
) -> Option<Equations<'a>> {
    Equations::new(p, rows, line, budget(p))
}

fn budget(p: &Problem) -> Budget {
    let seconds = option(p, "reslim", 60.) / f64::from(SHARE);
    Budget::new(seconds, steps(p))
}

/// The solution at a root near the start with the number of steps to it.
/// `settled` finds the solution at a point.
pub(crate) fn root<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: &[f64],
    settled: impl Fn(&[f64]) -> Option<Between>,
) -> Option<(Vec<f64>, i32)> {
    let mut system = equations(p, rows, line)?;
    let mut start = start.to_vec();
    let mut found = None;
    loop {
        if let Some(root) = system.search(start.clone()) {
            found = root.settled(&settled).map(|at| (at.x, root.steps));
        }
        if found.is_some() || !system.again(p, &mut start) {
            return found;
        }
    }
}

/// The point where Newton's steps converge, solution or not.
pub(crate) fn nearest<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: Vec<f64>,
) -> Option<(Vec<f64>, i32)> {
    let root = equations(p, rows, line)?.search(start)?;
    (root.residual <= super::TOL || root.step <= RESIDUAL).then_some((root.x, root.steps))
}

/// A point near the start that meets all rows, also if they leave several.
pub(super) fn feasible<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: Vec<f64>,
) -> Option<Vec<f64>> {
    let mut equations = equations(p, rows, line)?;
    equations.checked = true;
    [false, true].into_iter().find_map(|damped| {
        (equations.damped, equations.any) = (damped, damped);
        equations.budget.iterations = 0;
        let root = equations.search(start.clone())?;
        (root.residual <= super::TOL).then_some(root.x)
    })
}

/// Whether the equations determine every free column at a point.
pub(super) fn regular<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    x: &[f64],
    line: usize,
) -> bool {
    if p.cols.iter().all(|v| v.lo == v.up) {
        return true;
    }
    // Rows without any free column cannot contribute to the free-column
    // Jacobian; pre-filtering avoids compiling thousands of fixed rows.
    let active = rows.into_iter().filter(|r| {
        r.columns()
            .any(|j| p.cols.get(j).is_some_and(|v| v.lo != v.up))
    });
    let slope = || {
        let mut system = equations(p, active, line)?;
        let mut at = system.at(x.to_vec())?;
        let (matrix, row_scale) = system.slopes(&mut at)?;
        let resting = vec![Rest::No; system.free.len()];
        let ones: Vec<_> = row_scale.iter().map(|w| 1. / w).collect();
        let step = system
            .linear(&at, matrix, row_scale, &resting)
            .ok()??
            .step(&ones)?;
        Some(norm(&step))
    };
    slope().is_some_and(|size| size < 1e14)
}

/// The nearest point that meets the equations up to rounding, also if they
/// leave columns open.
pub(super) fn closest<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: Vec<f64>,
) -> Option<Vec<f64>> {
    let seconds = option(p, "reslim", 60.) / f64::from(SHARE);
    let mut system = Equations::open(p, rows, line, Budget::new(seconds, steps(p)))?;
    (system.rounding, system.damped) = (0., true);
    Some(system.once(start)?.x)
}

/// The root near the start in tiny units, in which a residual of 1e-15 can be
/// an error. Without a fixed price level one equation of an economy repeats the
/// others. Then a full step does not exist, or leads far away along the
/// open direction, and the root of damped steps counts. In equations that
/// only nearly repeat each other the damped steps stop early, but there
/// they leave a larger residual than the full ones.
pub(crate) fn exact_root<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: Vec<f64>,
) -> Option<(Vec<f64>, i32)> {
    let rows: Vec<_> = rows.into_iter().collect();
    let mut equations = equations(p, rows.iter().copied(), line)?;
    equations.rounding = 0.;
    let mut best = None;
    let end = equations.follow(start.clone(), &mut best).ok().flatten();
    let full = end.filter(|root| root.residual <= super::TOL);
    let far = |root: &Root| {
        let each = root.x.iter().zip(&start);
        let each = each.map(|(x, s)| (x - s).abs() / s.abs().max(1e-3));
        each.fold(0., f64::max)
    };
    // A shortened last step matters only where it leaves the point too rough.
    let enough = |r: &Root| r.whole || !rough(p, &r.x, rows.iter().copied());
    if let Some(root) = full.as_ref().filter(|r| far(r) <= NEAR && enough(r)) {
        return Some((root.x.clone(), root.steps));
    }
    let better = |near: &Root| match &full {
        None => true,
        // The full steps ended beside the start without a last whole one.
        Some(full) if far(full) <= NEAR => far(near) <= NEAR && near.residual < full.residual / 1e3,
        Some(full) => near.residual <= full.residual.max(EXACT) && far(near) < far(full),
    };
    equations.damped = true;
    // What the full steps have gained along a weak direction stays.
    let from = full.as_ref().filter(|full| far(full) <= NEAR);
    let near = equations.search(from.map_or(&start, |full| &full.x).clone());
    let near = near.filter(|root| root.residual <= super::TOL && better(root));
    // A limit, or a singular matrix, can also end the last refinement.
    let root = near.or(full).or(best)?;
    Some((root.x, equations.budget.iterations))
}

/// A quantity below this size may miss its solution by more than one
/// part in ten thousand and still pass a check, which is absolute.
const TINY: f64 = 1e-2;

/// Whether the units of a free column are too small for the checks.
pub(crate) fn coarse(p: &Problem, x: &[f64]) -> bool {
    let mut each = p.cols.iter().zip(x);
    each.any(|(v, x)| v.lo != v.up && x.abs() < TINY)
}

/// A step this short makes no difference. A solver ends that near to 0
/// where 0 is the solution.
const SPECK: f64 = 1e-13;

/// What the report says about a point that is too rough to count.
pub(crate) const ROUGH: &str = "The point passes the absolute check, but the values are so small that \
     an equation misses by more than a thousandth of its own terms. Give the model units in which its \
     values are near 1.";

/// Whether an accepted point with tiny values misses one of its equations
/// by more than a thousandth of the equation's own terms. The refinement
/// has then found no solution beside it, and there may be none.
pub(crate) fn rough<'a>(p: &Problem, x: &[f64], rows: impl IntoIterator<Item = &'a Row>) -> bool {
    coarse(p, x)
        && rows
            .into_iter()
            .any(|r| misses(p, r, x, |[lo, hi]| hi.max(-lo)))
}

/// The same for a model with an objective, with its inequalities. A row
/// counts only if it asks for something of that size: a constant or a fixed
/// level. The noise around 0 in `x =g= 0` is all of its terms, but no error.
pub(crate) fn unmet<'a>(p: &Problem, x: &[f64], rows: impl IntoIterator<Item = &'a Row>) -> bool {
    let asked = |r: &Row, x: &[f64]| {
        r.with_all_slopes(x, |_| {}).map_or(0., |at| {
            let free = |j: usize| p.cols[j].lo != p.cols[j].up;
            let terms = at.gradient.iter().filter(|(j, _)| free(**j));
            let terms = terms.map(|(&j, g)| -g * x[j]);
            sum(terms.chain([at.value])).abs()
        })
    };
    let missed = |r: &Row, x: &[f64]| {
        let side = |[lo, hi]: [f64; 2]| match r.sense {
            "l" => hi,
            "g" => -lo,
            _ => hi.max(-lo),
        };
        misses(p, r, x, |range| {
            let misfit = side(range);
            if misfit <= 10. * asked(r, x) {
                misfit
            } else {
                0.
            }
        })
    };
    // How far a point leaves its bounds shows the noise of the solver. Levels
    // that close to a bound are on it. Beside a flow of 1e8 that noise can be
    // more than all of a small quantity, so a bound other than 0 also needs
    // its first digits. The levels inside their bounds count: with x at least
    // 1e-11 the equation sqr(x) =e= 4e-22 does not hold at -2e-11.
    let sides = || p.cols.iter().zip(x);
    let noise = sides().fold(0f64, |a, (v, x)| a.max(v.lo - x).max(x - v.up));
    let inside: Vec<_> = sides().map(|(v, x)| x.max(v.lo).min(v.up)).collect();
    let on_bounds: Vec<_> = p
        .cols
        .iter()
        .zip(&inside)
        .map(|(v, &x)| {
            let near = |bound: f64| {
                let off = (x - bound).abs();
                off <= 10. * noise && (bound == 0. || off <= 1e-3 * bound.abs())
            };
            let low = near(v.lo).then_some(v.lo);
            low.or(near(v.up).then_some(v.up)).unwrap_or(x)
        })
        .collect();
    coarse(p, x)
        && rows
            .into_iter()
            .any(|r| missed(r, &inside) && (noise == 0. || missed(r, &on_bounds)))
}

fn misses(p: &Problem, r: &Row, x: &[f64], misfit: impl Fn([f64; 2]) -> f64) -> bool {
    // Sound IEEE-754 outward fast reject before 448-bit MPFR: if even the
    // outward upper bound on |residual| cannot exceed the roughness thresholds
    // (ignoring hidden_at >= 0), the row is guaranteed not rough.
    if let Some([lo, hi]) = crate::mcp::gradient::value_enclosure(&r.expression, x) {
        let upper = hi.max(-lo).next_up();
        if let Some(a) = &r.affine {
            let terms: f64 = a.terms.iter().map(|(&j, g)| (g * x[j]).abs()).sum();
            let steepest = a.terms.values().fold(0f64, |m, g| m.max(g.abs()));
            if !(upper > ROUGHLY * terms && upper > SPECK * steepest) {
                return false;
            }
        } else if let Some(at) = r.with_all_slopes(x, |_| {}) {
            let terms: f64 = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs()).sum();
            let steepest = at.gradient.values().fold(0f64, |m, g| m.max(g.abs()));
            if !(upper > ROUGHLY * terms && upper > SPECK * steepest) {
                return false;
            }
            let Some(range) = crate::proof::written_range(p, r, x) else {
                return false;
            };
            return rough_by(x, &at, range, misfit(range));
        } else {
            return false;
        }
    }
    // A misfit that binary64 numbers do not show, as in exp(x) - 1
    // near 0, is none.
    let Some(range) = crate::proof::written_range(p, r, x) else {
        return false;
    };
    r.with_all_slopes(x, |_| {})
        .is_some_and(|at| rough_by(x, &at, range, misfit(range)))
}

/// Zero up to rounding, as a part of the terms of a row.
pub(super) const NOTHING: f64 = 1e-9;
/// A row that misses by more than this part of its terms is rough.
pub(super) const ROUGHLY: f64 = 1e-3;

/// Whether a row is zero, measured by its own terms. A small quantity that
/// it determines is then no zero, in whatever units.
pub(super) fn is_zero(r: &Row, x: &[f64], at: &Evaluation<'_>, part: f64) -> bool {
    let terms = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
    r.accurate(x, at).abs() <= part * terms.sum::<f64>()
}

pub(super) fn rough_row(x: &[f64], at: &Evaluation<'_>, [lo, hi]: [f64; 2]) -> bool {
    rough_by(x, at, [lo, hi], hi.max(-lo))
}

/// Conservative upper-bound roughness test for an outward enclosure `[lo, hi]`:
/// returns `false` only when the exact residual is mathematically guaranteed
/// not to be rough (even without subtracting `hidden_at`).
pub(super) fn rough_upper_bound(x: &[f64], at: &Evaluation<'_>, [lo, hi]: [f64; 2]) -> bool {
    let misfit = hi.max(-lo);
    let terms = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
    let steepest = at.gradient.values().fold(0f64, |a, g| a.max(g.abs()));
    misfit > ROUGHLY * terms.sum::<f64>() && misfit > SPECK * steepest
}

fn rough_by(x: &[f64], at: &Evaluation<'_>, range: [f64; 2], misfit: f64) -> bool {
    let misfit = misfit - Row::hidden_at(at.value, range);
    let terms = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
    let steepest = at.gradient.values().fold(0f64, |a, g| a.max(g.abs()));
    misfit > ROUGHLY * terms.sum::<f64>() && misfit > SPECK * steepest
}

/// The root from a start next to an accepted point, and the steps to it,
/// if they differ. The caller checks the root like any other point.
pub(crate) fn beside<'a>(
    p: &'a Problem,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
    start: Vec<f64>,
    accepted: &[f64],
) -> Option<(Vec<f64>, i32)> {
    let mut rows = rows.into_iter().peekable();
    let (root, steps) = if rows.peek().is_some() {
        exact_root(p, rows, line, start)?
    } else {
        (start, 0) // every column is held at a bound
    };
    moved(&root, accepted).then_some((root, steps))
}

pub(crate) fn moved(new: &[f64], old: &[f64]) -> bool {
    let moved = |(new, old): (&f64, &f64)| (new - old).abs() > 1e-6 * new.abs().max(old.abs());
    new.iter().zip(old).any(moved)
}

/// Steps, and the share of the time limit, for the general solvers to find a
/// solution of their own if there is one from here. They mostly need less
/// than twenty steps. Where the levels miss the solution by rounding, they
/// can come to it without noticing, and search on.
pub(crate) fn enough(refined: bool) -> (i32, f64) {
    if refined { (100, 0.1) } else { (1000, 1.) }
}

/// What the report says about a solution from here.
pub(crate) fn message(steps: i32) -> String {
    match steps {
        0 => "the start solves the equations".into(),
        1 => "solved by 1 step of Newton's method".into(),
        _ => format!("solved by {steps} steps of Newton's method"),
    }
}

/// The result of an attempt before the general solvers.
#[derive(Default)]
pub(super) struct Attempt {
    pub solution: Option<Solution>,
    pub steps: i32,
    /// Why the equations have no solution that the check accepts.
    pub misfit: Option<String>,
}

pub(super) fn attempt(p: &Problem, s: &Solve) -> Attempt {
    let mut result = Attempt::default();
    if !opengams_native::precise::available() || p.cols.iter().any(|v| v.lo > v.up) {
        return result;
    }
    let start: Vec<_> = p
        .cols
        .iter()
        .map(|v| v.initial.max(v.lo).min(v.up))
        .collect();
    let equalities = p.rows.iter().filter(|r| r.sense == "e");
    let cns = s.kind == "cns";
    let Some(mut system) = equations(p, equalities.clone(), s.line) else {
        return result;
    };
    system.checked = true;
    let square = cns || crate::proof::constant_objective(p).is_some();
    let mut from = start.clone();
    loop {
        let mut root = system.search(from.clone());
        // Equations that repeat each other can leave several points, and the
        // full step does not exist. With a fixed objective each of them is an
        // optimum.
        let misses = |root: &Root| root.residual > super::TOL;
        if !cns
            && !system.by_factor
            && system.place[0].is_none()
            && system.rows.len() > system.free.len()
            && root.as_ref().is_none_or(misses)
        {
            let steps = std::mem::take(&mut system.budget.iterations);
            (system.damped, system.any) = (true, true);
            let shortest = system.search(start.clone());
            (system.damped, system.any) = (false, false);
            system.budget.iterations += steps;
            root = shortest.filter(|root| !misses(root)).or(root);
        }
        // A calibration with fixed objective need only solve its equations.
        // If the steps stall at a bound, try the interior of finite intervals.
        // Keep the supplied scales of the other columns and share the original
        // Newton budget. The general solvers still get the author's start.
        if !cns
            && square
            && !system.by_factor
            && root.as_ref().is_none_or(|r| {
                r.residual > super::TOL
                    && r.settled(|x| square::settled(p, x, s.line, NEAR)).is_none()
            })
        {
            let mut interior = start.clone();
            for &j in &system.free {
                let v = &p.cols[j];
                if v.lo.is_finite() && v.up.is_finite() {
                    interior[j] = v.lo.midpoint(v.up);
                }
            }
            // Charge the move itself, even if the midpoint is already a root.
            if interior != start
                && system.budget.count().is_ok()
                && let Some(other) = system.search(interior)
                && other.residual <= super::TOL
            {
                root = Some(other);
            }
        }
        result.steps = system.budget.iterations;
        if let Some(root) = root {
            result.solution = if cns {
                root.settled(|x| square::settled(p, x, s.line, NEAR))
                    .map(|at| root_of_system(p, at, root.steps))
            } else if root.residual > super::TOL && !square {
                None
            } else {
                system
                    .minimum(s, &root)
                    .filter(|m| quadratic::supports(p, m))
            };
            if result.solution.is_none() && result.misfit.is_none() {
                result.misfit = system.misfit(&root, equalities.clone());
            }
        }
        if result.solution.is_some() || !square || !system.again(p, &mut from) {
            break;
        }
    }
    if square && result.solution.is_none() {
        let seconds = 0.1 * option(p, "reslim", 60.);
        let found = super::units::root(p, s, seconds);
        result.solution = found.and_then(|(at, steps)| {
            let found = answer(p, s, at, steps)?;
            Some(Solution {
                message: "Solution found".into(),
                ..found
            })
        });
    }
    // The check allows an absolute error, which can be large in small
    // units. So a start that passes only stands if no root is found. A
    // row without slopes there proves nothing, as in sqr(x) =e= -1e-8.
    if cns
        && result.solution.is_none()
        && system.residual(&start).is_some_and(|r| r <= super::TOL)
        && square::solved(p, &start).unwrap_or(false)
    {
        result.solution = Some(root_of_system(p, Between::plain(start), 0));
    }
    // The general solvers may still find a better point than a rough one.
    let rough = |found: &mut Solution| rough(p, &found.primal, equalities);
    result.solution = result.solution.take_if(|found| !(square && rough(found)));
    result
}

/// The answer at a solution of the equations, which any objective without
/// a slope leaves optimal.
fn answer(p: &Problem, s: &Solve, at: Between, steps: i32) -> Option<Solution> {
    let mut found = root_of_system(p, at, steps);
    if s.kind == "cns" {
        return Some(found);
    }
    let (row, price) = crate::proof::constant_objective(p)?;
    found.objective = found.primal.first().copied();
    let mut system = System::new(p, s).ok()?;
    system.fixed_objective(p, s, &mut found, row, price).ok()?;
    (found.model_status == 2).then_some(found)
}

/// The answer at a point that meets the equations, or at the solution that
/// only rounding keeps it from, if the objective is the same at all of them.
pub(super) fn root_beside(p: &Problem, s: &Solve, x: &[f64]) -> Option<Solution> {
    crate::proof::constant_objective(p)?;
    let at = square::settled(p, x, s.line, NEAR)
        .or_else(|| square::settled(&pinned(p, x)?, x, s.line, NEAR))?;
    answer(p, s, at, 0)
}

/// The model with every limit that x meets as an equation. If the equations
/// leave a direction open, the way to their solution can lead past such a
/// limit, although another solution lies on it. None if x meets no limit.
fn pinned(p: &Problem, x: &[f64]) -> Option<Problem> {
    const BESIDE: f64 = 1e-9;
    let mut q = p.clone();
    let mut some = false;
    for r in q.rows.iter_mut().filter(|r| matches!(r.sense, "l" | "g")) {
        let at = r.evaluate(x)?;
        let terms = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
        if at.value.abs() <= BESIDE * terms.fold(0., f64::max) {
            r.sense = "e";
            some = true;
        }
    }
    for (v, x) in q.cols.iter_mut().zip(x).skip(1) {
        let near = |b: f64| b != 0. && b.is_finite() && (x - b).abs() <= BESIDE * b.abs();
        if v.lo < v.up
            && let Some(bound) = [v.lo, v.up].into_iter().find(|&b| near(b))
        {
            (v.lo, v.up) = (bound, bound);
            some = true;
        }
    }
    some.then_some(q)
}

pub(super) fn root_of_system(p: &Problem, at: Between, steps: i32) -> Solution {
    Solution {
        solver: "ipopt".into(),
        model_status: 16,
        solve_status: 1,
        iterations: steps,
        levels: at.levels(p),
        refined: at.refined(),
        primal: at.x,
        message: message(steps),
        ..Default::default()
    }
}

impl Equations<'_> {
    /// The root itself where the search ends beside it. A quantity that has
    /// shrunk to 1e-12 over the years can still miss its own equation by a
    /// multiple of itself, and then nothing shows that a solution is near.
    fn sharpened(&self, s: &Solve, root: &Root) -> Vec<f64> {
        let p = self.p;
        if !super::blurred(p, &root.x) {
            return root.x.clone();
        }
        let equalities = p.rows.iter().filter(|r| r.sense == "e");
        let exact = exact_root(p, equalities, s.line, root.x.clone());
        let better = exact.filter(|(x, _)| !super::blurred(p, x));
        better.map_or_else(|| root.x.clone(), |(x, _)| x)
    }

    /// Equations with independent slopes in every free column leave no
    /// other point nearby. So a root that also satisfies the bounds and
    /// inequalities is a local optimum, with prices from the slopes alone.
    fn minimum(&mut self, s: &Solve, root: &Root) -> Option<Solution> {
        let p = self.p;
        if super::undefined_free_row(p, &root.x) {
            return None;
        }
        if crate::proof::constant_objective(p).is_some() {
            let at = root.settled(|x| square::settled(p, x, s.line, NEAR))?;
            return answer(p, s, at, root.steps);
        }
        let x = self.sharpened(s, root);
        let mut at = self.at(x.clone())?;
        let (matrix, row_scale) = self.slopes(&mut at)?;
        let sign = if s.maximize { -1. } else { 1. };
        // Every point that meets the rows is as good as any other if the
        // objective is fixed.
        let prices = if let Some(k) = self.place[0] {
            if !self.isolated(&at) {
                return None;
            }
            let none = vec![Rest::No; self.free.len()];
            let linear = self.linear(&at, matrix, row_scale, &none).ok()??;
            let mut gradient = vec![0.; self.free.len()];
            gradient[k] = -sign;
            linear.prices(&gradient)?
        } else {
            vec![0.; self.rows.len()]
        };
        // A fixed column takes what the prices leave of its slope.
        let mut slopes = vec![0.; p.cols.len()];
        slopes[0] = if self.place[0].is_none() { sign } else { 0. };
        for (&[i, j], &g) in self.graph.jacobian_pattern().iter().zip(&at.slopes) {
            if let (Some(i), None) = (self.own[i as usize], self.place[j as usize]) {
                slopes[j as usize] += prices[i] * g;
            }
        }
        let mut equation = 0;
        let mut multipliers = Vec::with_capacity(p.rows.len());
        for r in p.rows.iter().filter(|r| r.sense != "n") {
            multipliers.push(if r.sense == "e" {
                equation += 1;
                self.own[equation - 1].map_or(0., |k| prices[k])
            } else {
                0.
            });
        }
        let mut c = Candidate {
            status: 0,
            primal: at.x,
            lower_dual: slopes.iter().map(|d| d.max(0.)).collect(),
            upper_dual: slopes.iter().map(|d| (-d).max(0.)).collect(),
            multipliers,
            // The Jacobian was factored at this point, without any change
            // to it. That is the evidence which this number stands for.
            iterations: root.steps.max(1),
            regularization: 0.,
        };
        let mut system = System::new(p, s).ok()?;
        system.limit.seconds = self.budget.left();
        let Ok((2, 1, levels)) = system.verify(p, &mut c, None) else {
            return None;
        };
        // Such points get further searches, which belong to the solvers.
        // A better point nearby shows that the root was not the only one.
        if system.weak
            || c.primal != x
            || !matches!(
                crate::auglag::ObjectiveScale::detect(p, &c.primal),
                crate::auglag::ObjectiveUnits::Ordinary
            )
        {
            return None;
        }
        let steps = root.steps.saturating_add(system.iterations);
        let mut answer = super::solution(p, s, c, (2, 1), levels, steps).ok()?;
        answer.message = message(root.steps);
        answer.unchecked = system.unchecked;
        Some(answer)
    }

    /// Do the slopes of every row at a root describe the row around it?
    /// Where all of them vanish, as in x*y =e= 0 at the origin, only
    /// rounding makes the matrix regular, and other solutions can meet.
    fn isolated(&mut self, at: &Point) -> bool {
        [1e-4, -1e-4].into_iter().any(|size| {
            let mut x = at.x.clone();
            for (k, &j) in self.free.iter().enumerate() {
                let part = 0.5 + 0.5 * (0.618 * (k + 1) as f64).fract();
                x[j] += size * part * x[j].abs().max(1e-3);
            }
            let Some(near) = self.at(x) else {
                return false;
            };
            let mut change = vec![0.; self.rows.len()];
            let mut terms = vec![0.; self.rows.len()];
            for (&[i, j], &g) in self.graph.jacobian_pattern().iter().zip(&at.slopes) {
                if let Some(i) = self.own[i as usize] {
                    let part = g * (near.x[j as usize] - at.x[j as usize]);
                    change[i] += part;
                    terms[i] += part.abs();
                }
            }
            (0..change.len())
                .all(|i| (near.values[i] - at.values[i] - change[i]).abs() <= 0.5 * terms[i])
        })
    }

    /// Redundant equations can contradict each other by rounded data. The
    /// search then ends where the steps vanish, but not the residuals.
    fn misfit<'b>(&mut self, root: &Root, rows: impl Iterator<Item = &'b Row>) -> Option<String> {
        let extra = self.rows.len() - self.free.len();
        if extra == 0 || root.residual <= RESIDUAL || root.step > 1e-3 * root.residual.max(1e-9) {
            return None;
        }
        let at = self.at(root.x.clone())?;
        let (k, worst) = at
            .values
            .iter()
            .map(|v| v.abs())
            .enumerate()
            .max_by(|a, b| a.1.total_cmp(&b.1))?;
        let row = rows.into_iter().nth(self.rows[k])?;
        Some(format!(
            "there are {extra} more equations than free columns, and they contradict each \
             other by up to {worst:.1e} (equation {})",
            row.name
        ))
    }
}

#[cfg(test)]
pub(super) mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(source: &str) -> Option<Value> {
        Some(solve_all(source)?["solves"][0].clone())
    }

    fn solve_all(source: &str) -> Option<Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Job::default()
                })
            },
        )
    }

    /// The model `test` of a program.
    pub(in crate::nonlinear) fn problem(source: &str, kind: &str) -> crate::generate::Problem {
        with_objective(source, kind, "").0
    }

    pub(in crate::nonlinear) fn with_objective(
        source: &str,
        kind: &str,
        objective: &str,
    ) -> (crate::generate::Problem, crate::ast::Solve) {
        let job = Job {
            source: source.into(),
            ..Job::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let solve = crate::ast::Solve {
            name: "test".into(),
            line: 1,
            kind: kind.into(),
            objective: objective.into(),
            maximize: false,
        };
        (crate::generate::generate(&rt, &solve).unwrap().0, solve)
    }

    #[test]
    fn the_noise_of_a_large_flow_does_not_excuse_a_small_quantity() {
        if !opengams_native::precise::available() {
            return;
        }
        let p = with_objective(
            "variables z,f,x,g; equations o,a,b; o.. z =e= sqr(f/1e8); f.lo=0; x.lo=0; x.up=1e-6; g.lo=0;
             a.. f+g =e= 1e8; b.. x =e= 1e-6; model test /all/;",
            "nlp",
            "z",
        )
        .0;
        let missed = |f: f64, x: f64| {
            let at = |v: &crate::generate::Column| match &*v.name {
                "f" => f,
                "x" => x,
                "z" => 0.,
                _ => 1e8 - f,
            };
            let x: Vec<_> = p.cols.iter().map(at).collect();
            super::unmet(&p, &x, &p.rows)
        };
        // Ten times the noise reaches from 0.9e-6 to the upper bound, but not
        // to the lower one.
        assert!(missed(-2e-8, 0.9e-6));
        assert!(missed(-1e-6, 0.9e-6));
        assert!(missed(-1e-6, 0.));
        assert!(!missed(-1e-6, 1e-6));
        assert!(!missed(-1e-6, 1e-6 * (1. - 1e-4)));
    }

    #[test]
    fn a_root_that_misses_a_shrunken_quantity_is_sharpened() {
        if !opengams_native::precise::available() {
            return;
        }
        // The last equation repeats the one before, as in an economy.
        let p = problem(
            "variables z,x,y,g,r; equations e1,e2,e3,e4,e5,e6; x.l=1; y.l=1; g.l=1e-7;
             e1.. x+y =e= 3e5; e2.. x-y =e= 1e5; e3.. g*x =e= 0.02; e4.. r =e= 1e-6*g;
             e5.. z =e= x*y; e6.. 2*z =e= 2*x*y; model test /all/;",
            "nlp",
        );
        let level = |name: &str| match name {
            "z" => 2e10,
            "x" => 2e5,
            "y" => 1e5,
            "g" => 1e-7,
            _ => 1.2e-12,
        };
        let x: Vec<_> = p.cols.iter().map(|v| level(&v.name)).collect();
        assert!(crate::nonlinear::blurred(&p, &x));
        let root = super::Root {
            x,
            steps: 9,
            residual: 1e-12,
            step: 0.,
            whole: true,
        };
        let s = crate::ast::Solve {
            name: "test".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        let system = super::equations(&p, &p.rows, 1).unwrap();
        let x = system.sharpened(&s, &root);
        assert!(!crate::nonlinear::blurred(&p, &x));
        let r = p.cols.iter().position(|v| v.name == "r").unwrap();
        assert!((x[r] / 1e-13 - 1.).abs() < 1e-3, "{}", x[r]);
    }

    #[test]
    fn a_column_at_zero_does_not_hold_up_the_search_in_large_units() {
        if !opengams_native::precise::available() {
            return;
        }
        // The difference in the first market is 0, up to rounding.
        for unit in ["1", "1e6", "1e8", "1e10"] {
            let p = problem(
                &format!(
                    "set i /1*6/; parameter e(i), a(i); a(i)=ord(i)/21;
                     e(i)={unit}*(10*ord(i)+0.37*mod(7*ord(i),5));
                     positive variables p(i),y,x(i); variable d; equations m(i),q(i),income;
                     p.lo(i)=1e-4; p.l(i)=1.3; y.l=100*{unit}; x.l(i)={unit}; p.fx('1')=1;
                     m(i).. x(i) =e= a(i)*y/p(i)+d$(ord(i)=1); q(i).. x(i) =e= e(i);
                     income.. y =e= sum(i,p(i)*e(i)); model test /all/;"
                ),
                "cns",
            );
            let start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            let mut system = super::equations(&p, &p.rows, 1).unwrap();
            let root = system.search(start).unwrap();
            assert!(root.steps <= 12, "{} steps in units of {unit}", root.steps);
            // Every price times its supply is the same share of income.
            let level = |name: &str, k: usize| {
                let each = p.cols.iter().zip(&root.x).filter(|(v, _)| v.name == name);
                *each.map(|(_, x)| x).nth(k).unwrap()
            };
            for k in 0..6 {
                let share = level("p", k) * level("x", k) / level("y", 0);
                assert!(
                    (share * 21. / (k + 1) as f64 - 1.).abs() < 1e-9,
                    "{unit} {k} {share}"
                );
            }
        }
    }

    #[test]
    fn gravity_with_resistances_is_solved_from_one_and_from_an_old_solution() {
        let Some(out) = solve_all(
            "set i /1*4/; alias(i,j); parameter t(i,j) /1.2 5.3,1.3 4.6,1.4 4.7,2.3 5.7,2.4 3,3.4 3.8/,
                 s(i) /1 0.01,2 0.12,3 0.11,4 0.76/;
             t(i,j)=t(i,j)+t(j,i); t(i,i)=1; t(i,j)=t(i,j)**(-2);
             positive variables a(i),b(i); equations o(i),n(i); a.lo(i)=1e-6; b.lo(i)=1e-6;
             a.l(i)=1; b.l(i)=1; b.fx('1')=1; o(i).. a(i) =e= sum(j,t(i,j)*s(j)/b(j));
             n(i)$(ord(i)>1).. b(i) =e= sum(j,t(j,i)*s(j)/a(j));
             model g /all/; g.reslim=8; solve g using cns; t('1','2')=1; t('2','1')=1; solve g using cns;",
        ) else {
            return;
        };
        for s in out["solves"].as_array().unwrap() {
            assert_eq!(s["model_status"], 16, "{out}");
        }
    }

    /// The message is part of the summary only.
    fn summary(source: &str) -> Option<Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    options: crate::Options {
                        output: crate::Output::Summary,
                        ..Default::default()
                    },
                })["solves"][0]
                    .clone()
            },
        )
    }

    #[test]
    fn bounded_calibration_can_leave_a_local_residual_minimum() {
        // The small valley near 0.1 contains no root. Only -4 solves the row.
        let source = "variables x,z; equations e,f;
            x.lo=-8; x.up=0.5;
            e.. (x+4)*(sqr(x-0.1)+0.001)=e=0;
            f.. z=e=0;
            option iterlim=100, nlp=conopt;
            model m /all/; solve m using nlp min z;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        assert_eq!(s["solve_status"], 1, "{s}");
        assert!((s["primal"][1].as_f64().unwrap() + 4.).abs() < 1e-9, "{s}");
    }

    #[test]
    fn no_midpoint_move_when_the_newton_budget_is_zero() {
        let Some(s) = solve(
            "variables x,z; equations e,f;
             x.lo=-8.5; x.up=0.5;
             e.. (x+4)*(sqr(x-0.1)+0.001)=e=0;
             f.. z=e=0;
             option iterlim=1, nlp=conopt;
             model m /all/; solve m using nlp min z;",
        ) else {
            return;
        };
        assert_ne!(s["model_status"], 2, "{s}");
    }

    /// An exchange economy with prices p. Demand spends all income, so the
    /// balance of the last market follows from the others.
    const MARKETS: &str = "set i /1*6/; alias(i,j); parameter e(i), a(i);
        e(i)=10*ord(i); a(i)=ord(i)/21; positive variables p(i),y; variable z;
        equations m(i),income,o; p.lo(i)=1e-4; p.l(i)=1; y.l=100; p.fx('1')=1;
        m(i).. a(i)*y =e= p(i)*e(i); income.. y =e= sum(i, p(i)*e(i)); o.. z =e= sqrt(y)+p('3');";

    #[test]
    fn a_redundant_equation_is_no_obstacle() {
        for solver in ["conopt", "auto"] {
            let Some(out) = solve(&format!(
                "{MARKETS} option nlp={solver}; model g/all/; solve g using nlp minimizing z;"
            )) else {
                return;
            };
            assert_eq!(out["model_status"], 2, "{out}");
            // All prices are one, and income is 210.
            let x = out["primal"].as_array().unwrap();
            let close = |v: &&Value, want: f64| (v.as_f64().unwrap() / want - 1.).abs() < 1e-8;
            let ones = x.iter().filter(|v| close(v, 1.)).count();
            assert_eq!(ones, 6, "{out}");
            assert!(x.iter().any(|v| close(&v, 210.)), "{out}");
            // Everything is proportional to the fixed price.
            let cost = out["reduced_costs"].as_array().unwrap();
            let slope = 1. + 0.5 * 210f64.sqrt();
            assert!(cost.iter().any(|v| close(&v, slope)), "{out}");
        }
    }

    #[test]
    fn the_solution_of_the_general_search_stands() {
        // Newton's steps end at 3 in the first and at 3.371 in the second.
        for (rows, model, kind, solver, want) in [
            (
                "x.lo=0; x.up=9; x.l=1; e.. sqr(x)=l=9; o.. z=e=x;",
                "/-e.x/",
                "mcp",
                "mcp",
                0.,
            ),
            (
                "x.l=2.749; e.. (x-1.902)*(x-3.371)=e=0; o.. z=e=x;",
                "/all/",
                "nlp min z",
                "ipopt",
                1.902,
            ),
            (
                "x.lo=-2.486; x.l=-0.991; o.. z=e=x;
                 e.. (x+0.562)*(x+1.278)*(x-4.581)/4=e=0;",
                "/e/",
                "cns",
                "ipopt",
                4.581,
            ),
        ] {
            let option = &kind[..3];
            for named in [format!("option {option}={solver};"), String::new()] {
                let Some(out) = solve(&format!(
                    "variables x,z; equations e,o; {rows} model m{model}; {named}
                     solve m using {kind};"
                )) else {
                    return;
                };
                assert!(matches!(out["model_status"].as_i64(), Some(1 | 2 | 16)));
                let columns = out["columns"].as_array().unwrap();
                let x = columns.iter().position(|c| c[0] == "x").unwrap();
                let x = out["primal"][x].as_f64().unwrap();
                assert!((x - want).abs() < 1e-6, "{named} {out}");
            }
        }
    }

    #[test]
    fn a_model_that_the_general_search_leaves_open_is_solved() {
        // That search does not leave a point beside the solution.
        let model = "variables x,y,w; equations a,b,c; x.lo=-3.745; x.l=-2.954; y.lo=0; y.l=4.832;
             w.lo=0; w.up=2.566; w.l=2.07;
             a.. (x-3.901)*(x-3.221)-0.124*(y-2.541)-0.219*(sqr(y)-6.456681) =g= 0;
             b.. -((y-2.541)*(y-1.287)-0.204*(w-1.428)+0.274*(sqr(w)-2.039184)) =e= 0;
             c.. -((w-1.428)*(1+0.3*sqr(x-3.055))-0.8*(x-3.901)-0.196*(x-3.901)
                 -0.019*(sqr(x)-15.217801)) =n= 0;
             model m/a.x,b.y,c.w/; m.iterlim=400;";
        // A program that names the search gets only that.
        for (solver, solved) in [("auto", true), ("path", true), ("mcp", false)] {
            let Some(out) = summary(&format!("{model} option mcp={solver}; solve m using mcp;"))
            else {
                return;
            };
            assert_eq!(out["model_status_code"] == 1, solved, "{out}");
            let message = out["message"].as_str().unwrap();
            assert_eq!(message.contains("Newton"), solved, "{out}");
        }
    }

    #[test]
    fn contradicting_equations_are_named_and_not_solved() {
        let Some(out) = summary(
            "variables x,z; equations a,b,o; x.l=1; a.. sqr(x)=e=4; b.. x=e=2.01; o.. z=e=x;
             model m/all/; option nlp=conopt; solve m using nlp min z;",
        ) else {
            return;
        };
        assert_eq!(out["model_status_code"], 14, "{out}");
        let why = out["message"].as_str().unwrap();
        assert!(
            why.contains("1 more equations") && why.contains("equation "),
            "{out}"
        );
    }

    /// Newton's method from the levels of a model.
    fn search(source: &str, act: impl Fn(&mut super::Equations, Vec<f64>)) {
        if !opengams_native::precise::available() {
            return;
        }
        let (p, s) = crate::nonlinear::tests::generated(source);
        let start = p.cols.iter().map(|v| v.initial).collect();
        let rows = p.rows.iter().filter(|r| r.sense == "e");
        act(&mut super::equations(&p, rows, s.line).unwrap(), start);
    }

    #[test]
    fn a_column_beside_its_bound_does_not_stop_the_search() {
        // The slopes at the start take u below zero, where it cannot go.
        // Its value is zero in the first model, and 0.25 in the second.
        for (u, v) in [(0f64, 2f64), (0.25, 2.0625)] {
            let source = format!(
                "variables z,u,v; equations o,a,b; u.lo=0; u.l=1e-9; v.l=1; o.. z=e=u+v;
                 a.. u=e=sqr(v)-{}; b.. u+v=e={};",
                v * v - u,
                u + v
            );
            search(&source, |equations, start| {
                let first = equations.once(start.clone());
                assert!(first.is_none_or(|r| r.residual > 1e-6));
                let root = equations.search(start).unwrap();
                assert!(root.residual < 1e-9, "{}", root.residual);
                let near = |v: &str, want: f64| {
                    let j = equations.p.cols.iter().position(|c| &*c.name == v).unwrap();
                    (root.x[j] - want).abs() < 1e-6
                };
                assert!(near("u", u) && near("v", v), "{:?}", root.x);
            });
        }
    }

    #[test]
    fn any_point_that_meets_all_equations_answers_a_fixed_objective() {
        // Three equations for two columns, which leave a curve. The last
        // two contradict each other in the second model.
        for (last, status) in [("36", 2), ("36.1", 14)] {
            let Some(out) = summary(&format!(
                "set i /1*200/; variables z,x(i),y(i); equations a(i),b(i),c(i); z.fx=0; x.l(i)=1;
                 y.l(i)=2; a(i).. x(i)*y(i)=e=6; b(i).. 2*x(i)*y(i)=e=12; c(i).. sqr(x(i)*y(i))=e={last};
                 model m/all/; option nlp=conopt; solve m using nlp min z;"
            )) else {
                return;
            };
            assert_eq!(out["model_status_code"], status, "{out}");
        }
    }

    #[test]
    fn a_large_equation_does_not_hide_the_error_of_a_small_one() {
        // Relative to its slope of 3e8 the second equation misses by 2e-12.
        let source = "variables z,x,q; equations o,a,b; x.l=1590111.7; q.l=2.2415560424e-5;
             o.. z=e=x; a.. x/3=e=1590111.7/3; b.. q*3.2e8=e=7172.98; z.l=1590111.7;";
        search(source, |equations, start| {
            let rough = super::Root {
                residual: equations.residual(&start).unwrap(),
                x: start,
                whole: true,
                steps: 3,
                step: 0.,
            };
            assert!(rough.residual < super::RESIDUAL);
            equations.checked = true;
            assert!(!super::square::solved(equations.p, &rough.x).unwrap());
            let root = equations.polished(rough);
            assert!(super::square::solved(equations.p, &root.x).unwrap());
        });
    }

    #[test]
    fn a_root_where_other_solutions_meet_is_no_optimum() {
        // Any one of the variables can leave zero alone, at a lower cost.
        for (start, rows, more) in [
            ("1", "a.. x*y=e=0; b.. x*w=e=0; c.. y*w=e=0;", ""),
            (
                "0.8",
                "a.. u=e=x*y; b.. v=e=x*w; c.. t=e=y*w; d.. u+v=e=0; e.. v+t=e=0; f.. u-t+v=e=0;",
                "variables u,v,t; equations d,e,f;",
            ),
            (
                "1.2",
                "a.. sqr(x)*y=e=0; b.. x*power(w,3)=e=0; c.. sqr(y*w)=e=0;",
                "",
            ),
            // Three factors, and sums that vanish together.
            (
                "1.1",
                "a.. x*y*w+x*y=e=0; b.. sqr(x+w)-sqr(x)-sqr(w)=e=0; c.. y*(w+x*w)=e=0;",
                "",
            ),
            // Complementarity written as products.
            (
                "0.9",
                "a.. x*(y+w)=e=0; b.. y*(x+w)=e=0; c.. w*(x+y)=e=0;",
                "x.lo=0; y.lo=0; w.lo=0;",
            ),
            (
                "1",
                "a.. exp(x*y)=e=1; b.. log(1+x*w)=e=0; c.. (y+1)*(w+1)-y-w=e=1;",
                "",
            ),
        ] {
            let Some(out) = solve(&format!(
                "variables x,y,w,z; equations a,b,c,o; {more} x.l=1; y.l={start}; w.l=0.7; {rows}
                 o.. z=e=sqr(x-1)+sqr(y-2)+sqr(w-3);
                 model m/all/; option nlp=conopt; solve m using nlp min z;"
            )) else {
                return;
            };
            let cost = out["objective"].as_f64().unwrap_or(0.);
            assert!(out["model_status"] != 2 || cost < 13., "{out}");
        }
    }

    #[test]
    fn a_root_outside_the_bounds_is_no_solution() {
        for (bound, status) in [("x.up=3;", 16), ("x.up=1.5;", 5)] {
            let Some(out) = solve(&format!(
                "variable x; equation e; x.l=1; {bound} e.. exp(x)=e=exp(2);
                 model m/e/; solve m using cns;"
            )) else {
                return;
            };
            assert_eq!(out["model_status"], status, "{out}");
        }
    }

    #[test]
    fn a_start_that_passes_the_check_is_still_improved() {
        // The error of the start is within the absolute tolerance.
        let Some(out) = solve(
            "variable x; equation e; x.l=1e-3; e.. 5e-4*x=e=9e-7;
             model m/e/; solve m using cns;",
        ) else {
            return;
        };
        assert_eq!(out["model_status"], 16, "{out}");
        assert!(
            (out["primal"][0].as_f64().unwrap() - 1.8e-3).abs() < 1e-12,
            "{out}"
        );
    }

    #[test]
    fn a_flat_equation_without_a_root_is_not_solved() {
        for limit in ["iterlim=0", "iterlim=1", "iterlim=400", "reslim=0"] {
            for start in ["0", "1e-5", "1"] {
                let Some(out) = solve(&format!(
                    "variable x; equation e; x.l={start}; e.. sqr(x)=e=-1e-8;
                     model m/e/; m.{limit}; solve m using cns;"
                )) else {
                    return;
                };
                assert_ne!(out["model_status"], 16, "{limit}: {out}");
            }
        }
    }

    #[test]
    fn a_column_at_its_bound_is_left_to_the_general_search() {
        // The first has its solution between the bounds, the second not.
        for (target, want) in [(4., 2.), (-1., 0.)] {
            let Some(out) = solve(&format!(
                "positive variable x; equation e; x.l=1; e.. sqr(x)+x-x=g={target};
                 model m/e.x/; solve m using mcp;"
            )) else {
                return;
            };
            assert_eq!(out["model_status"], 1, "{out}");
            assert!((out["primal"][0].as_f64().unwrap() - want).abs() < 1e-6);
        }
    }

    #[test]
    fn rough_fast_path_matches_exact_mpfr_on_tiny_pow_and_affine_rows() {
        if !opengams_native::precise::available() {
            return;
        }
        use super::{Problem, Row, rough};
        use crate::algebra::Step::{Binary, Column, Number};
        use crate::arithmetic::Op;
        use crate::generate::Column as Col;
        let p = Problem {
            cols: vec![Col {
                name: "x".into(),
                key: vec![],
                lo: 0.,
                up: 1.,
                initial: 1e-5,
                integer: false,
            }],
            ..Problem::default()
        };
        let pow_ops = vec![
            Column(0),
            Number(1.5),
            Binary(Op::Pow),
            Number(1e-5_f64.powf(1.5)),
            Binary(Op::Sub),
        ];
        let row = Row {
            name: "e".into(),
            key: vec![],
            sense: "e",
            expression: pow_ops.clone(),
            folded: pow_ops,
            level_shift: 0.,
            affine: None,
            rhs: 1e-5_f64.powf(1.5),
            line: 1,
            pair: None,
        };
        // Exact root is smooth; 1% relative miss on tiny x = 1e-5 is rough.
        assert!(!rough(&p, &[1e-5], [&row]));
        assert!(rough(&p, &[1.01e-5], [&row]));
    }
}
