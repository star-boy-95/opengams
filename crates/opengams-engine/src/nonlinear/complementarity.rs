//! An interior-point candidate for a mixed complementarity problem.
//! Minimize distance-to-bound times slack, then solve the implied
//! square system with active variables fixed exactly at their bounds.
//! Neither auxiliary problem is used to certify the original model.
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
            return (before > 0 && agree(p, &at, |j| noise.contains_key(&j))).then_some(at);
        }
    }
}

/// Whether the rows of these columns hold them where they are, or are 0 there
/// up to rounding. A small quantity that its row determines is no 0.
fn agree(p: &Problem, x: &[f64], of: impl Fn(usize) -> bool) -> bool {
    let mut rows = p.rows.iter().filter(|r| r.pair.is_some_and(&of));
    rows.all(|r| {
        r.evaluate(x).is_some_and(|at| {
            let holds = at_bound(&p.cols, r, x, &at).is_some_and(|(j, lower)| {
                let v = &p.cols[j];
                x[j] == if lower { v.lo } else { v.up }
            });
            let terms = at.gradient.iter().map(|(&j, g)| (g * x[j]).abs());
            holds || r.accurate(x, &at).abs() <= 1e-9 * terms.sum::<f64>()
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
    let started = std::time::Instant::now();
    let seconds = p.options.get("reslim").copied().unwrap_or(60.) / 4.;
    for choice in 0..CHOICES {
        if started.elapsed().as_secs_f64() > seconds {
            return None;
        }
        let mut held = Vec::new();
        let mut rows = Vec::with_capacity(p.rows.len());
        for r in p.rows.iter().filter(|r| r.pair.is_none_or(free)) {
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
        let (root, more) = root(&open).or_else(|| root(&q))?;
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
        if certificate::solved(p, &fixed) {
            return Ok((fixed, 1, iterations, false));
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
}
