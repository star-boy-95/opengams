//! The balances of an accounting matrix depend on each other: one of them
//! follows from the rest. Rounding alone decides whether IPOPT notices. If
//! it does not, its prices grow without limit, and it stops at a point that
//! is no optimum, or not at all, on one processor and not on another.
//!
//! The option `dependency_detector` of IPOPT would leave them out. It writes
//! outside its arrays if MUMPS finds a zero pivot in the part of the columns.
pub(super) mod fit;
use super::{
    Candidate, Options, Problem, Result, Solution, Solve, System, ipopt, newton, stops_early,
};
use crate::IpoptTolerances;
use crate::clock::Instant;
use crate::error::decided;
use crate::proof::only_fixed;
use opengams_native::dense;
use opengams_native::nonlinear::Evaluate;
use std::collections::BTreeMap;

/// Steps from the point to the start in the test of the objective.
const LINE: i32 = 16;
/// Larger dense decompositions would cost more than the solve.
const ROWS: usize = 500;
/// The sparse elimination passes over every pair of equations.
const EQUATIONS: usize = 20_000;
/// What is left of an equation that follows from others.
const REST: f64 = 1e-9;
/// Rounds to bring the slopes of every row and column near one.
const SCALINGS: usize = 5;
/// Without the dependent equations a hundred steps were always enough.
const STEPS: f64 = 300.;

/// Whether the usual search may have failed for dependent equations. Then
/// its prices are beyond what a model can mean, or a linear equation shows
/// the dependence.
pub(super) fn wanted(p: &Problem, first: &Solution) -> bool {
    let steep = || first.duals.iter().any(|v| v.abs() > 1e10);
    p.left_out.is_empty()
        && !matches!(first.model_status, 1..=5)
        && first.solve_status != 3
        && !stops_early(p)
        && crate::proof::constant_objective(p).is_none()
        && (steep() || dependent(p))
}

fn limit(p: &Problem) -> f64 {
    p.options.get("iterlim").copied().unwrap_or(100_000.)
}

/// Whether the second search can come first without taking from the other
/// solvers what they need. They may use up every iteration.
pub(super) fn affordable(p: &Problem, first: &Solution) -> bool {
    limit(p) - f64::from(first.iterations) >= 20. * STEPS
}

/// Whether the objective looks like a sum of convex functions of one column
/// each, over linear equations. All optima are equally good then, and the
/// other solvers have nothing to add to a confirmed one. Elsewhere they may
/// lead to another solution, which has to stay. This chooses between points
/// and proves nothing.
pub(super) fn bowl(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    let mut curved = p.rows.iter().filter(|r| r.affine.is_none());
    let (Some(row), None) = (curved.next(), curved.next()) else {
        return false;
    };
    let slope = |x: &[f64]| row.evaluate(x)?.gradient.get(&0).copied();
    let Some(slope) = slope(x).filter(|v| *v != 0.) else {
        return false;
    };
    let Ok(mut graph) = super::compile(x.len(), [row], row.line) else {
        return false;
    };
    let weight = if s.maximize { 1. } else { -1. } / slope;
    let mut values = vec![0.; graph.hessian_pattern().len()];
    let start = p.cols.iter().map(|c| c.initial.max(c.lo).min(c.up));
    let start = start.collect::<Vec<_>>();
    // The slope of a convex function never falls. That also shows a kink or
    // a narrow dip between two points, where the curvature shows nothing.
    // Beyond the two points a function need not be defined.
    let mut last: Option<(Vec<f64>, BTreeMap<usize, f64>)> = None;
    (-LINE..=2 * LINE).all(|k| {
        let t = f64::from(k) / f64::from(LINE);
        let at = x.iter().zip(&start).zip(&p.cols);
        let at = at.map(|((a, b), c)| (a + t * (b - a)).max(c.lo).min(c.up));
        let at = at.collect::<Vec<_>>();
        let defined = graph.hessian(&at, &[weight], &mut values);
        let slopes = row.evaluate(&at).filter(|_| defined);
        let Some(slopes) = slopes.map(|v| v.gradient.into_owned()) else {
            last = None;
            return !(0..=LINE).contains(&k);
        };
        let convex = (graph.hessian_pattern().iter().zip(&values))
            .all(|(&[i, j], &v)| if i == j { v >= 0. } else { v == 0. });
        let rising = last.as_ref().is_none_or(|(from, old)| {
            slopes.iter().all(|(&j, v)| {
                let (v, w) = (weight * v, weight * old.get(&j).unwrap_or(&0.));
                let step = at[j] - from[j];
                step.abs() <= 1e-9 * at[j].abs().max(from[j].abs())
                    || (v - w) * step.signum() >= -1e-9 * v.abs().max(w.abs()).max(1e-9)
            })
        });
        last = Some((at, slopes));
        convex && rising
    })
}

/// Whether a linear equation follows from others, up to rounding. This only
/// selects a search and proves nothing.
fn dependent(p: &Problem) -> bool {
    let mut columns = BTreeMap::<usize, Vec<(usize, f64)>>::new();
    let mut m = 0;
    for a in p.rows.iter().filter(|r| r.sense == "e") {
        let Some(a) = &a.affine else { continue };
        let free = |j: &usize| p.cols[*j].lo < p.cols[*j].up;
        let terms = a.terms.iter().filter(|(j, v)| free(j) && **v != 0.);
        let norm = terms.clone().map(|(_, v)| v * v).sum::<f64>().sqrt();
        if norm > 0. && norm.is_finite() {
            for (&j, v) in terms {
                columns.entry(j).or_default().push((m, v / norm));
            }
            m += 1;
        }
    }
    if !(2..=ROWS).contains(&m) {
        return false;
    }
    let mut products = vec![0.; m * m];
    for column in columns.values() {
        for &(i, a) in column {
            for &(k, b) in column {
                products[i * m + k] += a * b;
            }
        }
    }
    dense::symmetric(products, m).is_ok_and(|s| s.values.first().is_some_and(|&v| v < 1e-12))
}

/// What IPOPT sees without some of the rows.
pub(super) struct Part {
    problem: ipopt::Problem,
    rows: Vec<usize>,
    /// Places of the remaining slopes among all.
    slopes: Vec<usize>,
    /// The numbers of all rows and slopes.
    all: [usize; 2],
    loss: Option<fit::Loss>,
}

impl Part {
    pub(super) fn new(p: &Problem, whole: &ipopt::Problem) -> Self {
        let rows = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n");
        let kept = rows.map(|(i, _)| !p.left_out.contains(&i));
        let rows: Vec<_> = (0..).zip(kept).filter(|e| e.1).map(|e| e.0).collect();
        Self::keeping(whole, rows)
    }

    fn keeping(whole: &ipopt::Problem, rows: Vec<usize>) -> Self {
        let mut place = vec![None; whole.row_lower.len()];
        for (new, &old) in (0..).zip(&rows) {
            place[old] = Some(new);
        }
        let entries = whole.jacobian.iter().enumerate();
        let entries = entries.filter_map(|(k, &[i, j])| Some((k, [place[i as usize]?, j])));
        let (slopes, jacobian) = entries.unzip();
        Self {
            problem: ipopt::Problem {
                lower: whole.lower.clone(),
                upper: whole.upper.clone(),
                row_lower: rows.iter().map(|&i| whole.row_lower[i]).collect(),
                row_upper: rows.iter().map(|&i| whole.row_upper[i]).collect(),
                objective: whole.objective,
                jacobian,
                hessian: whole.hessian.clone(),
                settings: whole.settings.clone(),
            },
            rows,
            slopes,
            all: [whole.row_lower.len(), whole.jacobian.len()],
            loss: None,
        }
    }

    /// The rows left out get the price zero.
    pub(super) fn solve(
        &self,
        x: &[f64],
        eval: &mut dyn Evaluate,
        options: Options,
    ) -> opengams_native::Result<Candidate> {
        let mut c = self
            .problem
            .solve(x, &mut View { part: self, eval }, options)?;
        c.multipliers = self.spread(&c.multipliers);
        if let Some(loss) = &self.loss {
            loss.restore(&mut c, eval);
        }
        Ok(c)
    }

    fn spread(&self, prices: &[f64]) -> Vec<f64> {
        let mut all = vec![0.; self.all[0]];
        for (&i, &v) in self.rows.iter().zip(prices) {
            all[i] = v;
        }
        all
    }
}

struct View<'a> {
    part: &'a Part,
    eval: &'a mut dyn Evaluate,
}

fn pick(all: &[f64], places: &[usize], values: &mut [f64]) {
    for (v, &k) in values.iter_mut().zip(places) {
        *v = all[k];
    }
}

impl Evaluate for View<'_> {
    fn cost(&mut self, x: &[f64]) -> Option<f64> {
        match &self.part.loss {
            Some(loss) => loss.value(x, self.eval),
            None => Some(0.),
        }
    }

    fn gradient(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        self.part
            .loss
            .as_ref()
            .is_none_or(|loss| loss.gradient(x, out, self.eval))
    }

    fn lagrangian(
        &mut self,
        x: &[f64],
        factor: f64,
        multipliers: &[f64],
        values: &mut [f64],
    ) -> bool {
        let mut weights = self.part.spread(multipliers);
        if let Some(loss) = &self.part.loss {
            weights[loss.row] = -factor;
        }
        self.eval.hessian(x, &weights, values)
    }

    fn constraints(&mut self, x: &[f64], values: &mut [f64]) -> bool {
        let mut all = vec![0.; self.part.all[0]];
        let defined = self.eval.constraints(x, &mut all);
        pick(&all, &self.part.rows, values);
        defined
    }
    fn jacobian(&mut self, x: &[f64], values: &mut [f64]) -> bool {
        let mut all = vec![0.; self.part.all[1]];
        let defined = self.eval.jacobian(x, &mut all);
        pick(&all, &self.part.slopes, values);
        defined
    }
    fn hessian(&mut self, x: &[f64], multipliers: &[f64], values: &mut [f64]) -> bool {
        self.lagrangian(x, 0., multipliers, values)
    }
}

/// A large QCP can include both a primal and a dual problem, with only
/// one objective in use. A second quadratic equation defining an unused
/// value can obstruct the search even though its block is already
/// feasible at the initial point or at zero.
/// Follow structural dependencies, including slopes that vanish at zero.
pub(super) fn separate(
    p: &Problem,
    s: &Solve,
    system: &mut System,
    start: &[f64],
) -> Option<(Candidate, Vec<f64>)> {
    if s.kind != "qcp"
        || p.rows.len() <= super::local::SMALL
        || !p.ipopt.is_empty()
        || system.part.is_some()
        || system.limit.iterations < 1000
        || !system.graph.quadratic()
        || p.rows
            .iter()
            .filter(|r| r.affine.is_none())
            .nth(1)
            .is_none()
    {
        return None;
    }
    let n = p.cols.len();
    let m = system.problem.row_lower.len();
    let mut links = vec![Vec::new(); n + m];
    for &[i, j] in &system.problem.jacobian {
        let (row, col) = (n + i as usize, j as usize);
        links[row].push(col);
        links[col].push(row);
    }
    let mut seen = vec![false; n + m];
    let mut todo = vec![system.problem.objective?.0];
    while let Some(k) = todo.pop() {
        if !std::mem::replace(&mut seen[k], true) {
            todo.extend(&links[k]);
        }
    }
    let (active, kept) = seen.split_at(n);
    if kept.iter().filter(|&&b| !b).count() <= super::local::SMALL {
        return None;
    }
    let fits = |x: &[f64]| {
        let mut cols = p.cols.iter().enumerate().filter(|(j, _)| !active[*j]);
        let rows = p.rows.iter().filter(|r| r.sense != "n");
        cols.all(|(j, v)| v.lo <= x[j] && x[j] <= v.up)
            && rows.zip(kept).all(|(r, &keep)| {
                keep || r.residual(x).is_ok_and(|value| match r.sense {
                    "l" => value <= 0.,
                    "g" => value >= 0.,
                    _ => value == 0.,
                })
            })
    };
    let mut x = start.to_vec();
    // A previous solve may already have verified this whole point even
    // though its defining equations have rounding residuals.
    if !fits(&x) && system.primal(p, start).is_err() {
        for j in (0..n).filter(|&j| !active[j]) {
            x[j] = 0.;
        }
        if !fits(&x) {
            return None;
        }
    }
    let rows = (0..m).filter(|&i| kept[i]).collect();
    let mut part = Part::keeping(&system.problem, rows);
    for j in (0..n).filter(|&j| !active[j]) {
        part.problem.lower[j] = x[j];
        part.problem.upper[j] = x[j];
    }
    let mut trial = System::new(p, s).ok()?;
    trial.part = Some(part);
    trial.limit = system.limit;
    trial.limit.seconds = system.remaining() / 3.;
    trial.limit.iterations /= 3;
    // After changing data a warm start can stall, especially with a
    // large objective penalty. Share the same trial budget with a cold
    // start, keeping the feasible block unchanged.
    let mut cold = x.clone();
    for j in (0..n).filter(|&j| active[j]) {
        cold[j] = 0_f64.max(p.cols[j].lo).min(p.cols[j].up);
    }
    let limit = trial.limit;
    if cold != x {
        trial.limit.seconds *= 0.5;
        trial.limit.iterations /= 2;
    }
    let mut found = trial.polished(p, &x);
    trial.limit = limit;
    if cold != x
        && found.as_ref().is_ok_and(|c| c.status != 0)
        && trial.remaining() > 0.
        && trial.iterations < trial.limit.iterations
    {
        found = trial.polished(p, &cold);
    }
    system.iterations = system.iterations.saturating_add(trial.iterations);
    let mut c = found.ok()?;
    if c.status != 0 || super::undefined_free_row(p, &c.primal) {
        return None;
    }
    // The unused rows and columns are present during every check.
    trial.part = None;
    let before = trial.iterations;
    let checked = trial.verify(p, &mut c, None);
    system.iterations = system.iterations.saturating_add(trial.iterations - before);
    let (2, 1, levels) = checked.ok()? else {
        return None;
    };
    if trial.disputed || trial.descent {
        return None;
    }
    system.weak = trial.weak;
    system.unchecked = trial.unchecked;
    Some((c, levels))
}

/// The equations whose slopes follow from those of earlier ones, at the
/// start or beside it. This only selects a search and proves nothing: other
/// equations can depend on each other at one point only, or contradict each
/// other.
///
/// Beside quantities of 1e10 the slopes of prices hide all others unless the
/// columns are scaled. But that changes which equations of a large model
/// follow, up to rounding, and can take one that is needed.
fn following(
    p: &Problem,
    s: &Solve,
    seconds: f64,
    beside_it: bool,
    scaled: bool,
) -> Result<Vec<usize>> {
    let mut system = System::new(p, s)?;
    system.limit.seconds = seconds;
    let mut start: Vec<_> = p.cols.iter().map(|c| c.initial).collect();
    let steps = super::local::signs(start.len());
    let beside = start.iter().zip(steps);
    let mut beside: Vec<_> = beside.map(|(x, d)| x + 0.1 * d * x.abs().max(1.)).collect();
    let mut slopes = vec![0.; system.problem.jacobian.len()];
    let mut defined = false;
    let places = [&mut beside, &mut start];
    for x in places.into_iter().skip(usize::from(!beside_it)) {
        system.clip(x);
        defined = system.graph.jacobian(x, &mut slopes) && slopes.iter().all(|v| v.is_finite());
        if defined {
            break;
        }
    }
    let free = |j: usize| p.cols[j].lo < p.cols[j].up;
    let mut rows = vec![Vec::new(); system.problem.row_lower.len()];
    for (&[i, j], &v) in system.problem.jacobian.iter().zip(&slopes) {
        if free(j as usize) && v != 0. {
            rows[i as usize].push((j as usize, v));
        }
    }
    let places = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n");
    let equations = places.zip(rows).filter(|((_, r), _)| r.sense == "e");
    let equations: Vec<_> = equations.map(|((i, _), row)| (i, row)).collect();
    if !defined || equations.len() > EQUATIONS {
        return Ok(Vec::new());
    }
    let mut sizes = vec![1.; p.cols.len()];
    for _ in 0..if scaled { SCALINGS } else { 0 } {
        let mut most = vec![0f64; sizes.len()];
        for (_, row) in &equations {
            let largest = row
                .iter()
                .fold(0f64, |a, (j, v)| a.max((v * sizes[*j]).abs()));
            for (j, v) in row {
                most[*j] = most[*j].max((v * sizes[*j]).abs() / largest);
            }
        }
        for (size, most) in sizes.iter_mut().zip(most) {
            if most > 0. {
                *size /= most;
            }
        }
    }
    // Each earlier equation is reduced, with the slope one at its pivot.
    let mut pivots = Vec::<(usize, Vec<(usize, f64)>)>::new();
    let mut found = Vec::new();
    let mut dense = vec![0.; p.cols.len()];
    for (i, row) in equations {
        if system.remaining() == 0. {
            return Ok(Vec::new());
        }
        let scaled = row.iter().map(|&(j, v)| (j, v * sizes[j]));
        let size = scaled.clone().fold(0f64, |a, e| a.max(e.1.abs()));
        dense.fill(0.);
        for (j, v) in scaled {
            dense[j] = v / size;
        }
        for (at, row) in &pivots {
            let v = dense[*at];
            if v != 0. {
                for &(j, a) in row {
                    dense[j] -= v * a;
                }
                dense[*at] = 0.;
            }
        }
        let rest = dense
            .iter()
            .copied()
            .enumerate()
            .filter(|e| e.1.abs() > REST);
        let mut rest: Vec<_> = rest.collect();
        let Some(&(at, pivot)) = rest.iter().max_by(|a, b| a.1.abs().total_cmp(&b.1.abs())) else {
            found.push(i);
            continue;
        };
        rest.iter_mut().for_each(|e| e.1 /= pivot);
        pivots.push((at, rest));
    }
    Ok(found)
}

/// Whether a model stays open that has more equations than free columns.
/// IPOPT refuses it, although some equations may follow from the others.
pub(super) fn overfull(p: &Problem, s: &Solve, first: &Solution) -> bool {
    let free = p.cols.iter().filter(|v| v.lo < v.up).count();
    let equations = p.rows.iter().filter(|r| r.sense == "e");
    s.kind != "cns"
        && !stops_early(p)
        && !matches!(first.model_status, 1..=5)
        && equations.filter(|r| !only_fixed(p, r)).count() > free
}

/// Solve such a model without the equations that follow from others. An
/// optimum of the rest that also meets the equations left out is one of the
/// whole model, where they have the price zero. Without one the first result
/// stands.
///
/// Balances written as products follow from others at a solution only. If
/// the slopes beside the start leave no direction, Newton's method first
/// looks for a point that meets all equations, and the rows are chosen there.
pub(super) fn reduced(
    p: &Problem,
    s: &Solve,
    second: super::Second,
    targets: Option<IpoptTolerances>,
    mut first: Solution,
    started: Instant,
) -> Result<Solution> {
    let whole = p.options.get("reslim").copied().unwrap_or(60.);
    let left = || whole - started.elapsed().as_secs_f64();
    let find = |p: &Problem, beside, scaled| -> Result<Vec<usize>> {
        Ok(decided(following(p, s, left(), beside, scaled))?.unwrap_or_default())
    };
    let equations = || p.rows.iter().filter(|r| r.sense == "e");
    let free = p.cols.iter().filter(|v| v.lo < v.up).count();
    let mut choices = vec![(false, find(p, true, false)?)];
    let other = find(p, true, true)?;
    if other != choices[0].1 {
        choices.push((true, other));
    }
    let mut tries = Vec::new();
    // This search does not depend on the choice.
    let meets_all = std::cell::OnceCell::new();
    let search = || {
        let start = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
        newton::feasible(p, equations(), s.line, start.collect())
    };
    for (scaled, left_out) in choices {
        if equations().count() - left_out.len() == free
            && let Some(x) = meets_all.get_or_init(search)
        {
            let mut there = p.clone();
            for (v, x) in there.cols.iter_mut().zip(x) {
                v.initial = *x;
            }
            let left_out = find(&there, false, scaled)?;
            tries.push((there, left_out));
        }
        tries.push((p.clone(), left_out));
        // With many products that have to be zero IPOPT can lose its way from
        // one start and not from the next. Another path is the last attempt
        // of a choice.
        let mut other = tries[tries.len() - 1].clone();
        let path = ("mu_strategy".to_string(), "adaptive".into());
        other.0.ipopt.insert(0, path);
        tries.push(other);
    }
    let last = tries.len() - 1;
    for (k, (mut rest, left_out)) in tries.into_iter().enumerate() {
        // An early attempt leaves half of the limits to the others.
        let share = if k == last { 1. } else { 0.5 };
        let steps = ((limit(p) - f64::from(first.iterations)) * share).floor();
        let seconds = left() * share;
        if left_out.is_empty() || steps < 1. || seconds <= 0. {
            continue;
        }
        for &i in &left_out {
            rest.rows[i].sense = "n";
        }
        rest.options.insert("iterlim".into(), steps);
        rest.options.insert("reslim".into(), seconds);
        let Some(mut found) = decided(super::solve(&rest, s, second, targets))? else {
            continue;
        };
        first.iterations = first.iterations.saturating_add(found.iterations);
        let fits = matches!(found.model_status, 1 | 2)
            && if super::is_fixed(p) {
                // Only the equations confirm such a point, so each of them
                // has to hold to 1e-6, at the solution beside it if rounding
                // hides that in large units.
                let at = newton::root_beside(p, s, &found.primal);
                at.map(|at| found = at).is_some()
            } else {
                decided(super::as_written(p, s, &found.primal))? == Some(true)
            }
            && (found.refined || !super::blurred(p, &found.primal));
        if fits {
            found.iterations = first.iterations;
            found.message = format!(
                "Equations that follow from the others were left out of the search: {}",
                left_out.len()
            );
            let open = (free + left_out.len()).saturating_sub(equations().count());
            if open > 0 && super::is_fixed(p) {
                found.message += &format!(
                    ". The objective is fixed and the equations leave {open} variables open, so \
                     other solutions may exist"
                );
            }
            return Ok(found);
        }
    }
    Ok(first)
}

/// The same for the built-in solver, if it left a model open in which linear
/// equations follow from others. An optimum of the rest that also meets the
/// equations left out is one of the whole model.
pub(super) fn built_in(p: &Problem, s: &Solve, first: &Solution, seconds: f64) -> Option<Solution> {
    let started = Instant::now();
    let steps = limit(p) - f64::from(first.iterations);
    let open = matches!(first.model_status, 6 | 7) && first.solve_status != 3;
    if !open
        || steps < 1.
        || seconds <= 0.
        || stops_early(p)
        || crate::proof::constant_objective(p).is_some()
        || !dependent(p)
    {
        return None;
    }
    let left_out = following(p, s, seconds, true, true).ok()?;
    let seconds = seconds - started.elapsed().as_secs_f64();
    if left_out.is_empty() || seconds <= 0. {
        return None;
    }
    let mut rest = p.clone();
    for &i in &left_out {
        rest.rows[i].sense = "n";
    }
    rest.options.insert("iterlim".into(), steps);
    rest.options.insert("reslim".into(), seconds);
    let mut found = super::solve_auglag(&rest, s).ok()?;
    found.iterations = found.iterations.saturating_add(first.iterations);
    let fits = found.model_status == 2
        && super::as_written(p, s, &found.primal).unwrap_or(false)
        && (found.refined || !super::blurred(p, &found.primal));
    fits.then_some(found)
}

/// Search again from the same start without the dependent equations. The
/// point passes the same checks of all equations as any other one. Without a
/// confirmed minimum the first result stands, with the iterations of both.
pub(super) fn again(
    p: &Problem,
    s: &Solve,
    targets: Option<IpoptTolerances>,
    first: &mut Solution,
    seconds: f64,
) -> Result<Option<Solution>> {
    let steps = (limit(p) - f64::from(first.iterations)).min(STEPS);
    if steps < 1. || seconds <= 0. {
        return Ok(None);
    }
    let started = Instant::now();
    let left_out = decided(following(p, s, seconds, true, true))?.unwrap_or_default();
    let seconds = seconds - started.elapsed().as_secs_f64();
    if left_out.is_empty() || seconds <= 0. {
        return Ok(None);
    }
    let mut next = p.clone();
    next.left_out = left_out;
    next.options.insert("iterlim".into(), steps);
    next.options.insert("reslim".into(), seconds);
    let Some(found) = decided(super::scaling::decide(&next, s, false, targets, false))? else {
        return Ok(None);
    };
    let mut second = found.result;
    first.iterations = first.iterations.saturating_add(second.iterations);
    if second.model_status != 2 || found.flat || found.disputed {
        return Ok(None);
    }
    second.iterations = first.iterations;
    Ok(Some(second))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    fn solve(source: &str) -> Option<serde_json::Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Default::default()
                })
            },
        )
    }

    #[test]
    fn a_cge_model_with_dependent_equations_runs_to_its_end() {
        if let Some(out) = solve(include_str!("../../tests/dependent_equations.gms")) {
            assert_eq!(out["solves"].as_array().unwrap().len(), 4, "{out}");
        }
    }

    #[test]
    fn equations_that_only_seem_to_follow_confirm_nothing() {
        // The last equation follows from the first two, contradicts them, or
        // has the same slopes at the start only.
        for (last, best) in [
            ("3*x+2*y+w=e=11", Some(2.)),
            ("3*x+2*y+w=e=11.001", None),
            ("3*x+2*y+w+power(x-1,2)*(x-5)=e=11", None),
        ] {
            let out = solve(&format!(
                "variables z,x,y,w; equations o,a,b,c; x.l=1; y.l=1; w.l=1;
                 x.lo=0.1; y.lo=0.1; w.lo=0.1; x.up=9; y.up=9; w.up=9;
                 a.. x+y+w=e=6; b.. 2*x+y=e=5; c.. {last};
                 o.. z=e=sqr(x-2)+sqr(y-1)+sqr(w-3)+2;
                 model m/all/; option nlp=ipopt; solve m using nlp min z;"
            ));
            let Some(out) = out else { return };
            let s = &out["solves"][0];
            if s["model_status"] == 2 {
                let x = s["primal"].as_array().unwrap();
                let x: Vec<_> = x.iter().map(|v| v.as_f64().unwrap_or(0.)).collect();
                let left = 3. * x[1] + 2. * x[2] + x[3];
                let curved = (x[1] - 1.).powi(2) * (x[1] - 5.);
                let gap = if last.contains("power") {
                    left + curved - 11.
                } else {
                    left - 11.
                };
                assert!(
                    !last.contains("11.001") && gap.abs() < 2e-5,
                    "{last}: {out}"
                );
                assert!(best.is_none_or(|z| (x[0] - z).abs() < 1e-6), "{out}");
            } else {
                assert!(best.is_none(), "{last}: {out}");
            }
        }
    }

    #[test]
    fn a_row_left_out_is_an_equation_that_follows_and_has_no_price() {
        use super::{System, following};
        // One equation is the sum of two others, one has no free variable,
        // and an inequality never counts.
        let job = Job {
            source: "variables z,x,y,w,f; f.fx=2; x.l=1; y.l=2; w.l=3; x.lo=-9; y.lo=-9; w.lo=-9;
                     equations o,a,g,b,c,d; o.. z=e=sqr(x)+sqr(y)+sqr(w); a.. x*y+w=e=5;
                     g.. x+y=l=9; b.. x-w=e=-2; c.. x*y+x=e=3; d.. f=e=2; model m/all/;"
                .into(),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let s = crate::ast::Solve {
            name: "m".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        let (mut p, _) = crate::generate::generate(&rt, &s).unwrap();
        let names = |rows: &[usize]| {
            let names = rows.iter().map(|&i| p.rows[i].name.to_lowercase());
            names.collect::<Vec<_>>()
        };
        p.left_out = following(&p, &s, 20., true, true).unwrap();
        assert_eq!(names(&p.left_out), ["c", "d"]);
        if opengams_native::nonlinear::available() {
            let mut system = System::new(&p, &s).unwrap();
            let start: Vec<_> = p.cols.iter().map(|c| c.initial).collect();
            let found = system.candidate(&p, &start, false).unwrap();
            assert_eq!(found.status, 0);
            assert_eq!(found.multipliers.len(), p.rows.len());
            for &i in &p.left_out {
                assert_eq!(found.multipliers[i], 0.);
            }
            assert!(system.primal(&p, &found.primal).is_ok());
        }
    }

    #[test]
    fn more_equations_than_free_columns_are_no_obstacle_if_some_follow() {
        for (rows, start) in [
            // Multiples of the first equation.
            (
                "a(i).. x(i)+y(i)=e=2; b(i).. 2*x(i)+2*y(i)=e=4+wrong$sameas(i,'7');
                 c(i).. w(i)*x(i)+w(i)*y(i)=e=2*w(i);",
                1.,
            ),
            // Products, which only follow from the others at a solution.
            (
                "a(i).. v(i)=e=x(i)*y(i); b(i).. v(i)*y(i)=e=x(i)*sqr(y(i));
                 c(i).. x(i)*y(i)=e=w(i)+wrong$sameas(i,'7'); d(i).. v(i)=e=w(i);",
                1.5,
            ),
        ] {
            for (wrong, solver) in [(0., "ipopt"), (0., "auto"), (0.01, "ipopt")] {
                let Some(out) = solve(&format!(
                    "set i /1*200/; scalar wrong /{wrong}/; parameter w(i); w(i)=1+mod(ord(i),7)/10;
                     variables x(i),y(i),v(i),z; equations a(i),b(i),c(i){},o;
                     x.l(i)={start}; y.l(i)=2; v.l(i)=1; x.lo(i)=0.01; y.lo(i)=0.01;
                     {rows} o.. z=e=sum(i,sqr(x(i)-1)+w(i)*sqr(y(i)-2)); model m/all/;
                     option nlp={solver}; solve m using nlp min z;",
                    if rows.contains("d(i)..") { ",d(i)" } else { "" }
                )) else {
                    return;
                };
                let out = &out["solves"][0];
                if wrong != 0. {
                    assert_eq!(out["model_status"], 14, "{solver} {rows}");
                    continue;
                }
                assert_eq!(out["model_status"], 2, "{solver} {rows}");
                let prices = out["duals"].as_array().unwrap();
                let zero = prices.iter().filter(|v| v.as_f64() == Some(0.)).count();
                assert!(zero >= 400, "{zero}");
            }
        }
    }

    #[test]
    fn a_fixed_objective_with_open_variables_says_that_solutions_may_differ() {
        if !super::ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for objective in ["z=e=0*x('1'); z.fx=0;", "z=e=1;"] {
            let (p, s) = crate::nonlinear::tests::generated(&format!(
                "set i /1*200/; variables x(i),y(i),z; equations a(i),b(i),c(i),o;
                 a(i).. x(i)*y(i)=e=2; b(i).. 2*x(i)*y(i)=e=4; c(i).. 3*x(i)*y(i)=e=6;
                 x.l(i)=1; y.l(i)=1; x.lo(i)=0.01; y.lo(i)=0.01; o.. {objective}"
            ));
            let never = crate::nonlinear::Second::Never;
            let first = crate::nonlinear::solve(&p, &s, never, None).unwrap();
            let now = crate::clock::Instant::now();
            let out = super::reduced(&p, &s, never, None, first, now).unwrap();
            assert_eq!(out.model_status, 2, "{}", out.message);
            let said = out.message.contains("leave 200 variables open");
            assert!(said, "{}", out.message);
        }
    }

    #[test]
    fn an_independent_quadratic_block_keeps_a_feasible_start() {
        let model = |initial, bound| {
            format!(
                "set i /i1*i501/; variables z,x,t; positive variable a(i);
             equations cost,other,b(i); cost..z=e=sqr(x-3)+1;
             other..t=e=sum(i,sqr(a(i))); b(i)..a(i)=l={bound};
             x.l=3; z.l=1; a.l(i)=1; t.l={initial}; model m/all/; solve m using qcp min z;"
            )
        };
        for (initial, expected) in [(501., 501.), (501.00000000001, 501.00000000001), (2., 0.)] {
            let Some(out) = solve(&model(initial, 2)) else {
                return;
            };
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 2);
            assert!((s["objective"].as_f64().unwrap() - 1.).abs() < 1e-8);
            assert_eq!(s["primal"][2], expected);
            assert!(
                s["duals"].as_array().unwrap()[1..]
                    .iter()
                    .all(|v| v == 0. || v == "EPS")
            );
        }
        // No feasible value for the block, even though its price is zero.
        let out = solve(&model(501., -1)).unwrap();
        assert_ne!(out["solves"][0]["model_status"], 2);
    }

    #[test]
    fn fit_with_a_repeated_equation_and_a_distant_start() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "variables z,x,y,u,v; equations o,a,b,c,d;
             x.l=1; y.l=1; u.l=30;
             a.. x=e=exp(u+v); b.. y=e=u+v; c.. u=e=v; d.. v=e=u;
             o.. z=e=sqr(x-1)+sqr(y-1); model m/all/; option iterlim=3700;";
        // Exercise the alternate start with 700 steps left. In automatic
        // mode the original second solver may use all those steps itself.
        let retry = |source: &str, used| {
            let job = Job {
                source: source.into(),
                ..Job::default()
            };
            let input = crate::source::preprocess(&job).unwrap();
            let program = crate::parser::parse(&input).unwrap();
            let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
            rt.run().unwrap();
            let stmt = super::Solve {
                name: "m".into(),
                line: 1,
                kind: "nlp".into(),
                objective: "z".into(),
                maximize: false,
            };
            let (p, _) = crate::generate::generate(&rt, &stmt).unwrap();
            let mut result = super::Solution {
                model_status: 12,
                solve_status: 2,
                iterations: used,
                ..Default::default()
            };
            super::fit::retry(&p, &stmt, None, crate::clock::Instant::now(), &mut result);
            result
        };
        let s = retry(source, 3000);
        assert_eq!((s.model_status, s.solve_status), (2, 1));
        // With t = u + v, the minimum solves exp(t)*(exp(t)-1) + t - 1 = 0.
        let t = s.primal[2];
        assert!((t.exp() * (t.exp() - 1.) + t - 1.).abs() < 1e-7);
        assert!((s.objective.unwrap() - 0.597277540745).abs() < 1e-7);
        assert!((s.duals[0] - 1.).abs() < 1e-7);
        assert!((3001..=3700).contains(&s.iterations));
        let short = retry(source, 3700);
        assert_eq!(
            (short.model_status, short.solve_status, short.iterations),
            (12, 2, 3700)
        );
        // The same Jacobian can hide an inconsistent equation.
        let bad = retry(&source.replace("v=e=u;", "v=e=u+1;"), 3000);
        assert_ne!(bad.model_status, 2);
    }

    #[test]
    fn a_fit_can_still_recover_after_both_solvers_stop() {
        let source = "set t /1*8/; parameter q(t),d(t) /1 0.198309, 2 0.398332, 3 0.537984,
             4 0.464135, 5 0.291173, 6 0.116683, 7 0.028412, 8 0.00556/; q(t)=0.3+0.45*(ord(t)-1);
             variables z,a,w,v,c,y(t); equations o,e,f,g(t); y.l(t)=d(t);
             a.l=1; w.l=1; v.l=-6;
             o.. z=e=sum(t,sqr(y(t)-d(t))); e.. w=e=v; f.. v=e=w;
             g(t).. y(t)=e=a*exp(-sqr(q(t)-v))+c;
             model m/all/; option iterlim=3700; solve m using nlp min z;";
        let Some(out) = solve(source) else {
            return;
        };
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{out}");
        assert_eq!(s["solve_status"], 1);
        assert!((s["objective"].as_f64().unwrap() - 0.000234335833).abs() < 1e-8);
        let iterations = &out["state"]["models"]["m"]["results"]["iterusd"];
        assert!(iterations.as_f64().unwrap() <= 3700.);
    }

    #[test]
    fn a_fit_from_another_start_does_not_replace_a_better_one() {
        // A bell curve with two equal unknowns. The search from the original
        // point reaches a loss of 0.0078, the one from the middle of the
        // bounds a loss of 1.85. Preserve the generating order of q:
        // 0.45*ord(t)-0.15 rounds four points differently and IPOPT
        // then accepts the worse optimum without ever reaching a retry.
        let source = "set t/1*12/; parameter q(t),d(t) /1 0.275144, 2 0.741459, 3 1.436993,
             4 1.56676, 5 1.247543, 6 0.656497, 7 0.22651, 8 0.052886, 9 0.008236,
             10 0.000855, 11 4.8e-5, 12 3e-6/; q(t)=0.3+0.45*(ord(t)-1);
             variables z,a,w,v,c,y(t); equations o,e,f,g(t); y.l(t)=d(t);
             a.l=0.1054449723847426; w.l=0.8197151430106591; v.l=0.47862941006975435;
             c.l=0.48456828140036534; w.lo=0; w.up=20; a.lo=-10; a.up=10;
             o.. z=e=sum(t,sqr(y(t)-d(t))); e.. w=e=v; f.. v=e=w;
             g(t).. y(t)=e=a*exp(-sqr(q(t)-v))+c;
             model m/all/; solve m using nlp min z;";
        let Some(out) = solve(source) else {
            return;
        };
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{out}");
        assert!(s["objective"].as_f64().unwrap() < 0.01, "{out}");
    }

    #[test]
    fn a_small_difference_in_loss_does_not_displace_the_original_fit() {
        // The fit for the best a and c, as a function of v alone, has its
        // minimum of 1.1514515913 near v = -2. A solver ends at 1.1514502247,
        // which is below it only by the residuals that it allows. Both are
        // the fit from the original start.
        let source = "set t/1*12/; parameter q(t),d(t) /1 0.085245, 2 0.244935, 3 0.583686,
             4 0.86489, 5 0.83294, 6 0.535029, 7 0.268507, 8 0.056262, 9 0.012483,
             10 0.001587, 11 0.000119, 12 8e-6/; q(t)=0.3+0.45*(ord(t)-1);
             variables z,a,w,v,c,y(t); equations o,e,f,g(t); y.l(t)=d(t);
             a.l=-0.16828328454512542; w.l=0.3489180276862114; v.l=0.04587286010376834;
             c.l=0.6171456137644007;
             o.. z=e=sum(t,sqr(y(t)-d(t))); e.. w=e=v; f.. v=e=w;
             g(t).. y(t)=e=a*exp(-sqr(q(t)-v))+c;
             model m/all/; option reslim=10; solve m using nlp min z;";
        let Some(out) = solve(source) else {
            return;
        };
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{out}");
        assert_eq!(s["solve_status"], 1);
        let loss = s["objective"].as_f64().unwrap();
        assert!((loss - 1.1514515913).abs() < 2e-6, "{out}");
    }

    #[test]
    fn the_built_in_solver_balances_an_accounting_matrix() {
        // One balance always follows from the others.
        let out = solve(
            "set i/1*4/; alias(i,j); table t(i,j)
                      1        2        3        4
             1             0.0695   0.0403   0.1156
             2    0.1122            0.0477
             3    0.0490   0.0438            0.0377
             4    0.0829   0.0436   0.0476           ;
             variables x(i,j),z; equations o,b(i); x.l(i,j)=t(i,j);
             o.. z=e=sum((i,j)$t(i,j),sqr(x(i,j)/t(i,j)-1));
             b(i).. sum(j$t(i,j),x(i,j))=e=sum(j$t(j,i),x(j,i));
             option nlp=auglag; model m/all/; solve m using nlp min z;",
        );
        let Some(out) = out else { return };
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
    }

    #[test]
    fn an_accounting_matrix_in_large_units_is_balanced() {
        let source = "set i /a1*a4/; alias(i,j); parameter t(i,j) /a1.a2 78.8, a1.a3 189.1,
            a1.a4 147, a2.a3 107.3, a2.a4 33.9, a3.a2 229.8, a3.a4 185.4, a4.a2 66.2, a4.a1 280.4/;
            t(i,j)=t(i,j)*1e3; positive variable x(i,j); variable z; equations b(i),g,o;
            b(i).. sum(j$t(i,j),x(i,j))=e=sum(j$t(j,i),x(j,i));
            g.. sum((i,j)$t(i,j),x(i,j))=e=sum((i,j),t(i,j));
            o.. z=e=sum((i,j)$t(i,j),x(i,j)*log(x(i,j)/t(i,j)));
            x.l(i,j)=t(i,j); x.lo(i,j)$t(i,j)=0.001*t(i,j); option iterlim=20000;
            model m/b,o/; solve m using nlp min z;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let z = out["solves"][0]["objective"].as_f64().unwrap();
            assert!((z + 461216.06715862).abs() < 1e-4, "{z}");
        }
    }

    #[test]
    fn a_long_regression_is_confirmed() {
        let source = "set i /1*150/; parameters t(i),y(i); t(i)=0.05*(ord(i)+3); option seed=7;
            y(i)=round(8*exp(-0.9*t(i))+1.5+normal(0,0.15),3);
            variables a,b,c,s; equation o; o.. s=e=sum(i,sqr(y(i)-(a*exp(-b*t(i))+c)));
            a.l=6; b.l=1; c.l=1; b.lo=0.01; b.up=20;
            model m/all/; option nlp=auglag; solve m using nlp min s;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let b = out["solves"][0]["primal"][2].as_f64().unwrap();
            assert!((b - 0.9).abs() < 0.1, "{b}");
        }
    }
}
