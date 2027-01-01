//! An interior-point candidate for a mixed complementarity problem.
//! Minimize distance-to-bound times slack, then solve the implied
//! square system with active variables fixed exactly at their bounds.
//! Neither auxiliary problem is used to certify the original model.
use super::between::{self, Between};
use super::{Instant, System, newton};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::{
    Column, Problem, Row,
    residual::{Evaluation, ulp},
};
use crate::mcp::certificate;

fn auxiliary(p: &mut Problem, name: &str, lo: f64, initial: f64) -> usize {
    let j = p.cols.len();
    p.cols.push(Column {
        name: name.into(),
        key: Vec::new(),
        lo,
        up: f64::INFINITY,
        initial,
        integer: false,
    });
    j
}

fn equation(r: &Row) -> Row {
    Row {
        sense: "e",
        pair: None,
        ..r.clone()
    }
}

fn system(p: &Problem, x: &[f64]) -> Problem {
    let mut q = Problem {
        mcp_columns: Vec::new(),
        branches: Vec::new(),
        held: Default::default(),
        omitted: p.omitted.clone(),
        cols: p.cols.clone(),
        options: p.options.clone(),
        ipopt: p.ipopt.clone(),
        left_out: Vec::new(),
        known: Vec::new(),
        open: Default::default(),
        off: None,
        rows: Vec::with_capacity(p.rows.len()),
    };
    for (col, &value) in q.cols.iter_mut().zip(x) {
        col.initial = value;
    }
    q
}

fn gap(p: &Problem, x: &[f64], line: usize) -> (Problem, Option<usize>) {
    use Step::{Binary, Column, Number};
    let mut q = system(p, x);
    let mut products = vec![];
    let mut initial = 0.;
    for r in &p.rows {
        let mut row = equation(r);
        if let Some(j) = r.pair {
            let v = &p.cols[j];
            if v.lo == v.up {
                continue;
            }
            let value = r.evaluate(x).map_or(0., |at| r.accurate(x, &at));
            for (bound, lower) in [(v.lo, true), (v.up, false)] {
                if !bound.is_finite() {
                    continue;
                }
                let start = if lower { value } else { -value }.max(0.);
                let k = auxiliary(&mut q, "slack", 0., start);
                if let Some(ref mut a) = row.affine {
                    *a = std::mem::take(a).add(Affine::column(k), lower);
                } else {
                    row.folded
                        .extend([Column(k), Binary(if lower { Op::Sub } else { Op::Add })]);
                }
                let more = !products.is_empty();
                let distance = if lower {
                    products.extend([Column(j), Number(bound)]);
                    x[j] - bound
                } else {
                    products.extend([Number(bound), Column(j)]);
                    bound - x[j]
                };
                initial += distance * start;
                products.extend([Binary(Op::Sub), Column(k), Binary(Op::Mul)]);
                if more {
                    products.push(Binary(Op::Add));
                }
            }
        }
        q.rows.push(row);
    }
    if products.is_empty() {
        return (q, None);
    }
    let j = auxiliary(&mut q, "gap", f64::NEG_INFINITY, initial);
    products.insert(0, Column(j));
    products.push(Binary(Op::Sub));
    q.rows.push(Row {
        name: "gap".into(),
        key: vec![],
        sense: "e",
        expression: vec![],
        folded: products,
        level_shift: 0.,
        affine: None,
        rhs: 0.,
        line,
        pair: None,
    });
    (q, Some(j))
}

type Active = Vec<(usize, bool)>;

/// Rounds in which a refined solution may put columns at their bound.
const ROUNDS: usize = 5;
/// How often the refinement may choose the columns at a bound.
const CHOICES: usize = 20;

/// Whether the column of this row belongs at its lower bound (true) or
/// its upper one near this point.
fn at_bound(cols: &[Column], r: &Row, x: &[f64], at: &Evaluation) -> Option<(usize, bool)> {
    let j = r.pair?;
    let norm = at
        .gradient
        .iter()
        .filter(|&(&k, _)| cols[k].lo != cols[k].up)
        .map(|(_, g)| g.abs())
        .fold(0., f64::max);
    let goal = x[j] - r.accurate(x, at) / if norm == 0. { 1. } else { norm };
    let v = &cols[j];
    (goal <= v.lo || goal >= v.up).then_some((j, goal <= v.lo))
}

/// The same where the last digits of the levels can make up the value of the
/// row. Then the value says nothing, and the column stays where it is.
fn held(cols: &[Column], r: &Row, x: &[f64], at: &Evaluation) -> Option<(usize, bool)> {
    let j = r.pair?;
    let each = at.gradient.iter();
    let rounding: f64 = each.map(|(&k, g)| g.abs() * ulp(x[k])).sum();
    if r.accurate(x, at).abs() > 2. * rounding {
        return at_bound(cols, r, x, at);
    }
    let v = &cols[j];
    (x[j] <= v.lo || x[j] >= v.up).then_some((j, x[j] <= v.lo))
}

/// Whether a solution is too rough to count in the units of the model.
/// The rows of the columns at a bound need not be zero.
pub(crate) fn rough(p: &Problem, x: &[f64]) -> bool {
    newton::rough(p, x, binding(p, x))
}

/// The same point without what rounding left of a zero, as of the trade with
/// a market that buys nothing. There a flow of 1e-12 is less than the last
/// digit of the flows that it is added to, but large beside the other zeros
/// in the balance of its own market. None if there is no such column. The
/// caller checks the point like any other.
pub(crate) fn without_specks(p: &Problem, x: &[f64]) -> Option<Vec<f64>> {
    let each = p.rows.iter().map(|r| r.evaluate(x));
    let rows: Vec<_> = each.collect::<Option<_>>()?;
    let mut at = x.to_vec();
    // What rounding elsewhere can leave of the columns that go to a bound.
    let mut noise = std::collections::HashMap::new();
    loop {
        let before = noise.len();
        for here in &rows {
            let terms = || here.gradient.iter().filter(|(_, g)| **g != 0.);
            let largest = terms().fold(0f64, |m, (&j, g)| m.max((g * x[j]).abs()));
            let passed = terms().filter_map(|(j, g)| Some(g.abs() * noise.get(j)?));
            let size = passed.fold(ulp(largest), f64::max);
            for (&j, g) in terms() {
                let v = &p.cols[j];
                let near = |bound: &f64| (g * (x[j] - bound)).abs() < size;
                if x[j] != v.lo
                    && x[j] != v.up
                    && !noise.contains_key(&j)
                    && let Some(bound) = [v.lo, v.up].into_iter().find(near)
                {
                    at[j] = bound;
                    noise.insert(j, size / g.abs());
                }
            }
        }
        if noise.len() == before {
            let moves = |j| noise.contains_key(&j);
            return (before > 0 && agree(p, x, &at, moves)).then_some(at);
        }
    }
}

/// Whether the rows of these columns hold them at the point `to`, or are 0
/// there up to rounding. A small quantity that its row determines is no 0:
/// in 1 =g= c*k the column can be 0 or 1/c, and only a row that hardly
/// notices the way from x says that it was 0 before.
fn agree(p: &Problem, x: &[f64], to: &[f64], of: impl Fn(usize) -> bool) -> bool {
    let mut rows = p.rows.iter().filter(|r| r.pair.is_some_and(&of));
    rows.all(|r| {
        r.evaluate(to).is_some_and(|at| {
            let value = r.accurate(to, &at);
            let holds = || {
                at_bound(&p.cols, r, to, &at).is_some_and(|(j, lower)| {
                    let v = &p.cols[j];
                    to[j] == if lower { v.lo } else { v.up }
                }) && r.evaluate(x).is_some_and(|before| {
                    (r.accurate(x, &before) - value).abs() <= 1e-3 * value.abs()
                })
            };
            holds() || newton::is_zero(r, to, &at, newton::NOTHING) && straight(r, x, to, &of)
        })
    })
}

/// Whether a row is a straight line in these columns on the way from x to
/// another point. Otherwise both points can be solutions, as in k =e= c*k**1.5
/// for an economy without capital, and the start of the model has chosen one
/// of them. Two columns can leave a solution together, so the row is judged
/// in all of them. A row that holds its column at the bound at both points
/// need not be straight, as the cost t*(1 + (x/cap)**4) of a road.
pub(super) fn straight(r: &Row, x: &[f64], to: &[f64], of: impl Fn(usize) -> bool) -> bool {
    if r.affine.is_some() {
        return true;
    }
    let half: Vec<_> = x.iter().zip(to).map(|(a, b)| a / 2. + b / 2.).collect();
    let slopes = |at: &[f64]| Some(r.evaluate(at)?.gradient.into_owned());
    let slope = |g: &std::collections::BTreeMap<usize, f64>, j| g.get(&j).copied().unwrap_or(0.);
    slopes(x).is_some_and(|here| {
        [&half[..], to].into_iter().all(|at| {
            slopes(at).is_some_and(|there| {
                let mut columns = here.keys().chain(there.keys()).filter(|j| of(**j));
                columns.all(|&j| {
                    let (a, b) = (slope(&here, j), slope(&there, j));
                    (a - b).abs() <= 1e-6 * a.abs().max(b.abs())
                })
            })
        })
    })
}

/// The rows that must be zero at a point.
pub(super) fn binding<'a>(p: &'a Problem, x: &'a [f64]) -> impl Iterator<Item = &'a Row> {
    let free = move |j: usize| p.cols[j].lo != p.cols[j].up;
    let zero = move |r: &&Row| {
        r.pair.is_none_or(free)
            && r.evaluate(x)
                .is_none_or(|at| at_bound(&p.cols, r, x, &at).is_none())
    };
    p.rows.iter().filter(zero)
}

/// The bound at which the last choice held the column of this row, if only
/// rounding speaks for leaving it. Without this a column whose row holds
/// exactly at the bound can leave it and come back without an end.
fn kept(r: &Row, x: &[f64], at: &Evaluation, places: &[Option<bool>]) -> Option<(usize, bool)> {
    let j = r.pair?;
    let lower = places[j]?;
    let terms = at.gradient.iter().map(|(&k, g)| (g * x[k]).abs());
    let size = terms.fold(0., f64::max);
    (r.accurate(x, at).abs() <= 32. * f64::EPSILON * size).then_some((j, lower))
}

/// The solution next to a point that passes the check, if the check is
/// too coarse for the units of the model and they differ. The columns
/// at a bound stay there. The caller checks the point again.
pub(crate) fn refined(p: &Problem, x: &[f64], line: usize) -> Option<(Vec<f64>, i32)> {
    if !newton::coarse(p, x) {
        return None;
    }
    next(p, x.to_vec(), line).filter(|(root, _)| newton::moved(root, x))
}

/// The solution next to a point that need not pass the check.
pub(super) fn next(p: &Problem, x: Vec<f64>, line: usize) -> Option<(Vec<f64>, i32)> {
    nearest(p, x, line, false)
}

/// The same where every `=e=` row counts as an equation, also at a bound.
pub(super) fn root(p: &Problem, x: Vec<f64>, line: usize) -> Option<(Vec<f64>, i32)> {
    nearest(p, x, line, true)
}

fn nearest(p: &Problem, x: Vec<f64>, line: usize, equations: bool) -> Option<(Vec<f64>, i32)> {
    let equation = |r: &Row| equations && r.sense == "e";
    let free = |j: usize| p.cols[j].lo != p.cols[j].up;
    // The columns at a bound are chosen anew at every point, until the
    // choice agrees with the solution that it leads to.
    let (mut at, mut steps, mut last) = (x, 0, None);
    let mut places = vec![None; p.cols.len()];
    let mut roots = Vec::new();
    // Rounding can leave a column just outside its range.
    let inside = |mut at: Vec<f64>| {
        for (x, v) in at.iter_mut().zip(&p.cols) {
            *x = x.max(v.lo).min(v.up);
        }
        at
    };
    // All the choices together get the time of one attempt.
    let started = crate::clock::Instant::now();
    let seconds = p.options.get("reslim").copied().unwrap_or(60.) / 4.;
    for choice in 0..CHOICES {
        if started.elapsed().as_secs_f64() > seconds {
            return None;
        }
        let mut held = Vec::new();
        let mut rows = Vec::with_capacity(p.rows.len());
        for r in p.rows.iter().filter(|r| r.pair.is_none_or(free)) {
            if equation(r) {
                rows.push(r);
                continue;
            }
            let values = r.evaluate(&at)?;
            let bound = at_bound(&p.cols, r, &at, &values);
            // A free choice comes first: a kept column can stand in its way.
            let late = choice >= CHOICES / 2;
            match bound.or_else(|| kept(r, &at, &values, &places).filter(|_| late)) {
                Some(bound) => held.push(bound),
                None => rows.push(r),
            }
        }
        if last.as_ref() == Some(&held) {
            return Some((inside(at), steps));
        }
        let mut q = Problem {
            cols: p.cols.clone(),
            options: p.options.clone(),
            ..Problem::default()
        };
        places.fill(None);
        for &(j, lower) in &held {
            places[j] = Some(lower);
            let v = &mut q.cols[j];
            at[j] = if lower { v.lo } else { v.up };
            (v.lo, v.up) = (at[j], at[j]);
        }
        last = Some(held);
        if rows.is_empty() {
            continue;
        }
        // A column that leaves its range belongs at the bound next time.
        let mut open = q.clone();
        for j in rows.iter().filter_map(|r| r.pair) {
            (open.cols[j].lo, open.cols[j].up) = (f64::NEG_INFINITY, f64::INFINITY);
        }
        let root = |q: &Problem| newton::exact_root(q, rows.iter().copied(), line, at.clone());
        // The column of an equation has no other place than its range.
        let ranges = |(at, _): &(Vec<f64>, i32)| {
            let mut rows = rows.iter().filter(|r| equation(r));
            rows.all(|r| {
                r.pair
                    .is_none_or(|j| (p.cols[j].lo..=p.cols[j].up).contains(&at[j]))
            })
        };
        let (root, more) = root(&open).filter(ranges).or_else(|| root(&q))?;
        at = root;
        steps += more;
        roots.push(at.clone());
    }
    // More than one choice can fit, as where any price may be the one at
    // its bound. The first solution in the units of the model counts.
    let mut roots = roots.into_iter().map(inside);
    let root = roots.find(|at| certificate::solved(p, at) && !rough(p, at))?;
    Some((root, steps))
}

/// What a row must at least be to hold its column at the bound.
const SLACK: f64 = 1e-9;

/// Whether the equations of the columns between their bounds determine
/// these columns at a solution.
pub(super) fn regular(p: &Problem, x: &[f64], line: usize) -> bool {
    let mut q = Problem {
        cols: p.cols.clone(),
        options: p.options.clone(),
        ..Problem::default()
    };
    let mut rows = Vec::new();
    for r in &p.rows {
        if r.pair.is_some_and(|j| p.cols[j].lo == p.cols[j].up) {
            continue;
        }
        let Some(at) = r.evaluate(x) else {
            return false;
        };
        // A row that is 0 at the bound says as much as one between them.
        let slack = r.accurate(x, &at).abs() > SLACK;
        if let Some((j, _)) = at_bound(&p.cols, r, x, &at).filter(|_| slack) {
            (q.cols[j].lo, q.cols[j].up) = (x[j], x[j]);
        } else {
            rows.push(r);
        }
    }
    newton::regular(&q, rows, x, line)
}

/// The point if it is a solution, or the solution beside it that only
/// rounding keeps it from, as in units in which the last digit of a level is
/// more than the tolerance. The columns at a bound stay there.
pub(crate) fn settled(p: &Problem, x: &[f64], line: usize, near: f64) -> Option<Between> {
    if certificate::solved(p, x) {
        return Some(Between::plain(x.to_vec()));
    }
    if x.len() != p.cols.len() {
        return None;
    }
    let mut at = x.to_vec();
    let mut fixed: Vec<_> = p.cols.iter().map(|v| v.lo == v.up).collect();
    let mut rows = Vec::with_capacity(p.rows.len());
    for r in &p.rows {
        if r.pair.is_some_and(|j| fixed[j]) {
            continue;
        }
        let here = r.evaluate(x)?;
        if let Some((j, lower)) = held(&p.cols, r, x, &here) {
            at[j] = if lower { p.cols[j].lo } else { p.cols[j].up };
            fixed[j] = true;
        } else {
            rows.push((r, here));
        }
    }
    for _ in 0..ROUNDS {
        // Nothing determines the price in a market without trade, within
        // some range. Such a column stays, too.
        let mut known = fixed.clone();
        for (_, here) in &rows {
            for (&j, _) in here.gradient.iter().filter(|(_, g)| **g != 0.) {
                known[j] = true;
            }
        }
        let mut q = Problem {
            cols: p.cols.clone(),
            options: p.options.clone(),
            ..Problem::default()
        };
        for (j, v) in q.cols.iter_mut().enumerate() {
            if fixed[j] || !known[j] {
                (v.lo, v.up) = (at[j], at[j]);
            }
        }
        let each: Vec<_> = rows.iter().map(|(r, _)| *r).collect();
        let found = between::beside(&q, &each, line, &at, near)?;
        let out = found.outside(p);
        if out.is_empty() {
            return certificate::solved(&found.model(p), &found.x).then_some(found);
        }
        // Where a column and its row are both zero, rounding decides on
        // which side of the bound it ends.
        for (j, bound) in out {
            at[j] = bound;
            fixed[j] = true;
        }
        rows.retain(|(r, _)| r.pair.is_none_or(|j| !fixed[j]));
    }
    None
}

/// The solution that Newton's steps reach if they choose the columns at a
/// bound anew at every root, until the choice agrees with the root that it
/// leads to. None if that takes many choices or one of them has no root.
pub(crate) fn chosen(p: &Problem, start: &[f64], line: usize) -> Option<(Vec<f64>, i32)> {
    let free = |j: usize| p.cols[j].lo != p.cols[j].up;
    let started = Instant::now();
    let seconds = 0.15 * p.options.get("reslim").copied().unwrap_or(60.);
    let (mut at, mut steps, mut last) = (start.to_vec(), 0, None);
    for _ in 0..CHOICES {
        let mut held = Vec::new();
        let mut rows = Vec::with_capacity(p.rows.len());
        for r in p.rows.iter().filter(|r| r.pair.is_none_or(free)) {
            match self::held(&p.cols, r, &at, &r.evaluate(&at)?) {
                Some(bound) => held.push(bound),
                None => rows.push(r),
            }
        }
        if last.as_ref() == Some(&held) {
            return settled(p, &at, line, newton::NEAR).map(|at| (at.x, steps));
        }
        let left = seconds - started.elapsed().as_secs_f64();
        if rows.is_empty() || left <= 0. {
            return None;
        }
        let mut q = Problem {
            cols: p.cols.clone(),
            options: p.options.clone(),
            ..Problem::default()
        };
        // Newton's method takes a part of this limit.
        let limit = f64::from(newton::SHARE) * left;
        q.options.insert("reslim".into(), limit);
        // A column that leaves its range belongs at the bound next time.
        for j in rows.iter().filter_map(|r| r.pair) {
            (q.cols[j].lo, q.cols[j].up) = (f64::NEG_INFINITY, f64::INFINITY);
        }
        for &(j, lower) in &held {
            at[j] = if lower { p.cols[j].lo } else { p.cols[j].up };
            (q.cols[j].lo, q.cols[j].up) = (at[j], at[j]);
        }
        last = Some(held);
        let (root, more) = newton::nearest(&q, rows, line, at)?;
        at = root;
        steps += more;
    }
    None
}

fn reduced(p: &Problem, x: &[f64]) -> Option<(Problem, Active)> {
    let mut q = system(p, x);
    let mut active = vec![];
    for r in &p.rows {
        if r.pair.is_some_and(|j| q.cols[j].lo == q.cols[j].up) {
            continue;
        }
        let at = r.evaluate(x)?;
        if let Some((j, lower)) = at_bound(&q.cols, r, x, &at) {
            let v = &mut q.cols[j];
            active.push((j, lower));
            v.initial = if lower { v.lo } else { v.up };
            v.lo = v.initial;
            v.up = v.initial;
            continue;
        }
        let mut row = equation(r);
        let allowed = certificate::zero_tolerance(p, r, &at.gradient, x);
        let factor = (1e-6 / allowed).min(1e12);
        if factor > 1. {
            row.rhs *= factor;
            if let Some(a) = row.affine.take() {
                row.affine = Some(a.scaled(factor));
            } else {
                row.folded.insert(0, Step::Number(factor));
                row.folded.push(Step::Binary(Op::Mul));
            }
        }
        q.rows.push(row);
    }
    Some((q, active))
}

/// All attempts share the model's iteration limit and wall clock. Only
/// the first IPOPT exit code describes a failed sequence of refinements.
/// The last value is whether IPOPT found a minimum of the violation.
pub(crate) fn candidate(
    p: &Problem,
    s: &Solve,
    x: &[f64],
    started: Instant,
    mut iterations: i32,
    automatic: bool,
) -> Result<(Vec<f64>, u8, i32, bool)> {
    let mut points = vec![x.to_vec()];
    let mut tried = vec![];
    let mut first = None;
    let (mut model, mut objective) = gap(p, x, s.line);
    loop {
        let mut session = System::new(&model, s)?;
        session.problem.objective = objective.take().map(|j| (j, 1.));
        session.started = started;
        session.iterations = iterations;
        // Only a reduced system after a failed gap search. Ending a stalled
        // repair is no evidence of infeasibility. The first status still
        // governs failure, and every returned point still needs its checks.
        session.limit.stop_stalled_restoration =
            automatic && matches!(first, Some(-2 | 2)) && p.ipopt.is_empty();
        if session.problem.jacobian.is_empty() {
            break;
        }
        let start = model.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        let run = session.candidate(&model, &start, false)?;
        first.get_or_insert(run.status);
        iterations = session.iterations;
        let mut point = run.primal;
        point.truncate(p.cols.len());
        if point.len() != p.cols.len() || !point.iter().all(|v| v.is_finite()) {
            break;
        }
        for (u, v) in point.iter_mut().zip(&p.cols) {
            *u = u.max(v.lo).min(v.up);
        }
        let next = reduced(p, &point);
        points.push(point);
        let Some((q, active)) = next else {
            break;
        };
        let fixed = q.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        if let Some(at) = settled(p, &fixed, s.line, newton::NEAR) {
            return Ok((at.x, 1, iterations, false));
        }
        points.push(fixed);
        if q.rows.is_empty()
            || tried.contains(&active)
            || tried.len() >= 5
            || iterations >= session.limit.iterations
            || session.remaining() <= 0.
        {
            break;
        }
        tried.push(active);
        model = q;
    }
    let status = match first.unwrap_or(0) {
        0..=2 => 1,
        -1 => 2,
        5 | -4 | -5 => 3,
        -10 => 6,
        -13 => 5,
        _ => 4,
    };
    let score = |point: &[f64]| certificate::failures(p, point).map_or(f64::INFINITY, |f| f.total);
    let best = points
        .into_iter()
        .rev()
        .map(|v| (score(&v), v))
        .min_by(|a, b| a.0.total_cmp(&b.0))
        .map_or_else(|| x.to_vec(), |(_, v)| v);
    Ok((best, status, iterations, first == Some(2)))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn a_small_quantity_does_not_change_to_another_solution() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // Every equation also holds at 0, or allows it. The start means the
        // other solution. In the second model no equation shows this alone.
        for (rows, pairs, small) in [
            (
                "ek.. k =e= 912870.929175*k**1.5; ey.. y =e= 1;",
                "ek.k,ey.y",
                [1.2e-12, 1.],
            ),
            (
                "ek.. k =e= 2*y; ey.. y =e= 322748.612*k**1.5;",
                "ek.k,ey.y",
                [1.2e-12, 6e-13],
            ),
            (
                "ek.. 1 =g= k/1.2e-12; ey.. y =e= 1;",
                "ek.k,ey.y",
                [1.2e-12, 1.],
            ),
        ] {
            let p = crate::nonlinear::newton::tests::problem(
                &format!(
                    "variables k,y,b,pb,total; k.lo=0; y.lo=0; pb.lo=0; b.lo=0; equations ek,ey,eb,ep,et;
                     {rows} eb.. b =e= 1e9*pb**0.3; ep.. pb+b/1e9 =g= 2; et.. total =e= b+1000*k+y;
                     model test /{pairs},eb.b,ep.pb,et.total/;"
                ),
                "mcp",
            );
            let each = p.cols.iter().map(|v| match v.name.as_str() {
                "k" => small[0],
                "y" => small[1],
                "b" => 1e9,
                "pb" => 1.,
                "total" => 1e9 + 1000. * small[0] + small[1],
                other => panic!("{other}"),
            });
            let x: Vec<_> = each.collect();
            let to = super::without_specks(&p, &x);
            assert!(to.is_none(), "{rows} {to:?}");
        }
        for solver in ["mcp", "ipopt", "path"] {
            let out = run(&Job {
                source: format!(
                    "variables k,b,pb,total; k.lo=0; pb.lo=0; b.lo=0; k.l=1.2e-12; b.l=1e+09; pb.l=0.99;
                     equations ek,eb,ep,et; ek.. k =e= 912870.929175*k**1.5; eb.. b =e= 1e+09*pb**0.3;
                     ep.. pb + b/1e+09 =g= 2; et.. total =e= b + 1000*k;
                     model m /ek.k,eb.b,ep.pb,et.total/; option mcp={solver}; solve m using mcp;"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            let at = s["columns"]
                .as_array()
                .unwrap()
                .iter()
                .position(|c| c[0] == "k");
            let k = s["primal"][at.unwrap()].as_f64().unwrap();
            assert_eq!(s["model_status"], 1, "{solver} {out}");
            assert!((k / 1.2e-12 - 1.).abs() < 1e-6, "{solver} {k}");
        }
    }

    #[test]
    fn a_curved_cost_does_not_keep_a_speck_that_its_row_holds_at_zero() {
        if !opengams_native::precise::available() {
            return;
        }
        // Nobody buys in the second market. The cost of its road is far from
        // the price at any flow like this one.
        for cost in [
            "1",
            "(1 + 0.15*(x2/3e7)**4)",
            "(1 + sqr(x2/3e7))",
            "(1 + (x2/3e7)**1.5)",
            "(1 + sqr(x2/3))",
        ] {
            let p = crate::nonlinear::newton::tests::problem(
                &format!(
                    "variables x1,x2,s,ps,pd2; x1.lo=0; x2.lo=0; s.lo=0; ps.lo=0; pd2.lo=0;
                     equations e1,e2,es,ep,ed; e1.. x1 =e= 5e7; es.. s =e= x1 + x2; ep.. ps =e= 10 + s/1e7;
                     e2.. ps + 4*{cost} =g= pd2; ed.. x2 =g= 0*pd2;
                     model test /e1.x1,es.s,ep.ps,e2.x2,ed.pd2/;"
                ),
                "mcp",
            );
            let each = p.cols.iter().map(|v| match v.name.as_str() {
                "x1" | "s" => 5e7,
                "x2" => 3e-12,
                "ps" => 15.,
                _ => 0.,
            });
            let x: Vec<_> = each.collect();
            let to = super::without_specks(&p, &x).expect(cost);
            let j = p.cols.iter().position(|v| v.name == "x2").unwrap();
            assert_eq!(to[j], 0., "{cost}");
        }
    }

    #[test]
    fn a_small_quantity_that_its_row_determines_is_no_speck() {
        if !opengams_native::precise::available() {
            return;
        }
        // The point misses the row of z a little, which the units hide.
        for (row, left) in [
            ("z+1e5*w =e= 1e-8", 0.9),
            ("z+1e5*w =e= 1e-10", 2.),
            ("z =e= 1e-13", 1.01),
            ("z**0.5+1e5*w =e= 1e-4", 0.9),
        ] {
            for big in ["1", "1e6", "1e9"] {
                let p = crate::nonlinear::newton::tests::problem(
                    &format!(
                        "positive variables y,z,w; equations a,b,c; a.. y =e= {big}+z;
                         b.. {row}; c.. w =g= 0; model test /a.y,b.z,c.w/;"
                    ),
                    "mcp",
                );
                let z = left
                    * match row {
                        "z+1e5*w =e= 1e-10" => 1e-10,
                        "z =e= 1e-13" => 1e-13,
                        _ => 1e-8,
                    };
                let each = p.cols.iter().map(|v| match v.name.as_str() {
                    "y" => big.parse::<f64>().unwrap() + z,
                    "z" => z,
                    _ => 0.,
                });
                let x: Vec<_> = each.collect();
                let to = super::without_specks(&p, &x);
                assert!(to.is_none(), "{row} {big} {to:?}");
            }
        }
    }

    #[test]
    fn refine_at_upper_and_lower_bounds() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let source = "variables x,y,z; x.lo=-2;x.up=2;y.lo=0;z.l=1;equations a,b,c; a..x=e=3;b..x+y=e=1;c..sqr(z)=e=4; model m/a.x,b.y,c.z/; option mcp=ipopt;solve m using mcp;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["solver"], "ipopt", "{out}");
        assert_eq!(s["model_status"], 1, "{out}");
        assert_eq!(s["primal"][0], 2.);
        assert_eq!(s["primal"][1], 0.);
        assert!((s["primal"][2].as_f64().unwrap().abs() - 2.).abs() < 1e-6);
    }

    #[test]
    fn a_constant_that_ipopt_cannot_see_does_not_hide_the_solution() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        for (row, solver, status) in [
            ("x =e= sqr((1e16+1)-1e16)", "ipopt", 1),
            ("x =e= sqr((1e16+1)-1e16)", "default", 1),
            ("sqr(x)+1 =e= 0", "ipopt", 5),
            ("sqr(x)+1+((1e16+1)-1e16) =e= 0", "default", 5),
        ] {
            let source = format!(
                "variable x; equation e; e.. {row}; model m/all/;
                 option mcp={solver}; solve m using mcp;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], status, "{row} {solver}: {out}");
        }
    }

    #[test]
    fn a_market_without_trade_does_not_keep_the_others_from_being_confirmed() {
        if !opengams_native::precise::available() {
            return;
        }
        // Nothing is sold in the second market. So its price can lie anywhere
        // from 5 to the cost there. At the cost itself, flow and slack are
        // both zero.
        let u = 1e12;
        let p = crate::nonlinear::newton::tests::problem(
            &format!(
                "set j /1*3/; parameter c(j) /1 50,2 5,3 60/, d(j) /1 0.37,2 1,3 0.41/, t(j) /1 3,2 3,3 4/;
                 positive variables s,r,q(j),p(j),x(j); equations es,fs,fd(j),ed(j),fx(j);
                 es.. s =g= sum(j,x(j)); fs.. 2+0.3*s/{u} =g= r; ed(j).. x(j) =g= q(j);
                 fd(j).. p(j) =g= c(j)-d(j)*q(j)/{u}; fx(j).. r+t(j) =g= p(j);
                 model test /es.r,fs.s,fd.q,ed.p,fx.x/;"
            ),
            "mcp",
        );
        let supply = (45. / 0.37 + 54. / 0.41) / (1. + 0.3 / 0.37 + 0.3 / 0.41);
        let r = 2. + 0.3 * supply;
        let (one, three) = ((47. - r) / 0.37 * u, (56. - r) / 0.41 * u);
        for (price, flow) in [(9., 0.), (r + 3., 1e-14), (r + 3., 0.)] {
            let mut seen = std::collections::HashMap::new();
            let x: Vec<_> = p
                .cols
                .iter()
                .map(|v| {
                    let k = seen.entry(v.name.clone()).or_insert(0);
                    *k += 1;
                    match (v.name.as_str(), *k) {
                        ("s", _) => supply * u,
                        ("r", _) => r,
                        ("p", 1) => r + 3.,
                        ("p", 2) => price,
                        ("p", _) => r + 4.,
                        (_, 1) => one,
                        ("x", 2) => flow,
                        (_, 2) => 0.,
                        _ => three,
                    }
                })
                .collect();
            assert!(!crate::mcp::certificate::solved(&p, &x));
            let at = super::settled(&p, &x, 1, 1e-6).unwrap();
            assert!(at.refined());
            for (a, b) in at.x.iter().zip(&x) {
                assert!((a - b).abs() <= 1e-9 * b.abs().max(1.), "{a} {b}");
            }
            // No solution lies beside a point with another price.
            let wrong: Vec<_> = x.iter().map(|v| v * (1. + 1e-5)).collect();
            assert!(super::settled(&p, &wrong, 1, 1e-6).is_none());
        }
    }

    #[test]
    fn a_long_model_with_a_binding_lower_bound_takes_a_few_choices() {
        if !opengams_native::precise::available() {
            return;
        }
        // The interest rate is zero at first. Where the rule holds instead
        // from the start, the root of the equations is far away.
        for unit in ["1e-3", "1", "1e6"] {
            let p = crate::nonlinear::newton::tests::problem(
                &format!(
                    "set t /1*200/; variables x(t),p(t),i(t); equations is(t),pc(t),rule(t);
                     i.lo(t)=0; i.l(t)=0.01*{unit};
                     is(t).. x(t) =e= x(t+1)-(i(t)-p(t+1)-{unit}*(0.01-0.035*0.8**(ord(t)-1)))/1.5;
                     pc(t).. p(t) =e= 0.99*p(t+1)+0.12*x(t);
                     rule(t).. i(t) =g= 0.01*{unit}+1.6*p(t)+0.125*x(t);
                     model test /is.x,pc.p,rule.i/;"
                ),
                "mcp",
            );
            let start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            let (x, _) = super::chosen(&p, &start, 1).unwrap();
            assert!(crate::mcp::certificate::solved(&p, &x));
            let zeros = p
                .cols
                .iter()
                .zip(&x)
                .filter(|(v, x)| v.lo == 0. && **x == 0.);
            assert!((1..30).contains(&zeros.count()));
        }
    }
}
