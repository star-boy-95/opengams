//! Levels of which only the sum or the difference counts, such as the
//! employment of two regions or assets and debt. Nothing holds the levels
//! themselves, and a solver can end with them at 1e16 and -1e16. Their sum
//! has no digits there, and measured by such terms any miss of a row is
//! small. That is no solution. Another split of the same sum is one, and the
//! nearest to the start is what a modeler expects.
use super::{System, exact, local, newton};
use crate::ast::Solve;
use crate::generate::{Problem, Row};
use crate::mcp;
use crate::results::Solution;

/// A larger level can have drifted, if it is also this many times its start.
const FAR: f64 = 1e6;
const LEFT: f64 = 100.;
/// It had if a solution has the others, and only this part of it.
const PART: f64 = 1e-3;
/// More levels than these are not asked whether the rows determine them.
const MANY: usize = 500;
/// A miss below this part of the terms at the start is rounding.
const ROUNDING: f64 = 1e-9;
/// This part of the other terms of a row is the most that is excused.
const EXCUSED: f64 = 1e-4;
/// Inequalities that the nearest point does not meet become equations.
const PASSES: usize = 4;

const MESSAGE: &str = "An equation is missed by more than the tolerance: levels of which only the \
     sum counts have run far off and lost its digits. Give one of them bounds, or fix it";

/// Whether a level is large and far from its start.
fn left(x: f64, start: f64) -> bool {
    x.abs() > FAR.max(LEFT * start.abs())
}

/// The size of a row by its constant, its value and its terms at the start.
/// The start of a level that has left it is no size of anything.
fn ordinary(p: &Problem, r: &Row, x: &[f64], start: &[f64]) -> f64 {
    let at = r.with_all_slopes(start, |_| {});
    let terms = at.map_or(0., |at| {
        let each = at.gradient.iter().filter(|(j, _)| **j < p.cols.len());
        each.filter(|(j, _)| !left(x[**j], start[**j]))
            .map(|(&j, g)| (g * start[j]).abs())
            .filter(|term| term.is_finite())
            .fold(at.value.abs(), f64::max)
    });
    terms.max(r.rhs.abs()).max(1.)
}

/// The miss of a row that is none. Beside large terms at the start it is the
/// same part of them as in the one rule for the misses of a row.
fn allowed(p: &Problem, r: &Row, x: &[f64], start: &[f64]) -> f64 {
    super::TOL.max(ROUNDING * ordinary(p, r, x, start))
}

/// How far the written row is off its limit.
fn miss(p: &Problem, r: &Row, x: &[f64]) -> f64 {
    let Some([lo, up]) = crate::proof::written_range(p, r, x) else {
        return f64::INFINITY;
    };
    match r.sense {
        "n" => 0.,
        "l" => up.max(0.),
        "g" => (-lo).max(0.),
        _ => up.max(-lo),
    }
}

/// Whether the row has to hold at a point. In a complementarity problem an
/// equation need not where its column is at a bound.
fn asked(p: &Problem, r: &Row, x: &[f64]) -> bool {
    let at_bound = r.pair.is_some_and(|j| {
        let v = &p.cols[j];
        x[j] <= v.lo + super::TOL || x[j] >= v.up - super::TOL
    });
    r.sense != "n" && !(r.sense == "e" && at_bound)
}

/// The last digits of the terms of a row in some columns. No split of a sum
/// of such levels can hold better.
fn digits(r: &Row, x: &[f64], counts: impl Fn(usize) -> bool) -> f64 {
    let at = r.with_all_slopes(x, |_| {});
    at.map_or(0., |at| {
        let each = at.gradient.iter().filter(|(j, _)| counts(**j));
        let each = each.map(|(&j, g)| (g * x[j]).abs());
        4. * f64::EPSILON * each.filter(|term| term.is_finite()).fold(0., f64::max)
    })
}

/// The most that last digits can excuse, whatever holds the large levels: a
/// small part of everything else in the row. A row of large levels alone, or
/// beside columns at their bounds, has no other size than theirs.
fn excuse(p: &Problem, r: &Row, x: &[f64], start: &[f64]) -> f64 {
    let small = |j: &usize| {
        let (v, x) = (&p.cols[*j], x[*j]);
        x != v.lo && x != v.up && !left(x, start[*j])
    };
    if r.rhs == 0. && !r.columns().any(|j| small(&j)) {
        return f64::INFINITY;
    }
    let at = r.with_all_slopes(x, |_| {});
    let most = at.map_or(0., |at| {
        let each = at.gradient.iter().filter(|(j, _)| small(j));
        each.map(|(&j, g)| (g * x[j]).abs()).fold(0., f64::max)
    });
    EXCUSED * most.max(r.rhs.abs()).max(1.)
}

/// Whether a row is missed by more than rounding. Levels that are as large as
/// they have to be excuse their last digits. Others do not.
fn misses(p: &Problem, x: &[f64], start: &[f64], held: &[usize]) -> bool {
    let mut rows = p.rows.iter().filter(|r| asked(p, r, x));
    rows.any(|r| {
        let miss = miss(p, r, x);
        miss > allowed(p, r, x, start)
            && (miss > digits(r, x, |j| held.contains(&j)) || miss > excuse(p, r, x, start))
    })
}

/// The nearest point that meets the equations. A level that would have to
/// leave its bounds stays there, and the others make up for it.
fn within(
    p: &Problem,
    q: &Problem,
    equations: &[&Row],
    s: &Solve,
    from: &[f64],
    moved: &[usize],
) -> Option<Vec<f64>> {
    let rows = || equations.iter().copied();
    // At a bound that search can end before the equations hold.
    let holds = |y: &[f64]| rows().all(|r| miss(p, r, y) <= super::TOL.max(digits(r, y, |_| true)));
    let direct = newton::closest(q, rows(), s.line, from.to_vec());
    if let Some(y) = direct.filter(|y| holds(y)) {
        return Some(y);
    }
    let (mut q, mut from) = (q.clone(), from.to_vec());
    for &j in moved {
        (q.cols[j].lo, q.cols[j].up) = (f64::NEG_INFINITY, f64::INFINITY);
    }
    for _ in moved {
        let y = newton::closest(&q, rows(), s.line, from.clone())?;
        let mut inside = true;
        for &j in moved {
            let bound = y[j].max(p.cols[j].lo).min(p.cols[j].up);
            if bound != y[j] {
                inside = false;
                (q.cols[j].lo, q.cols[j].up, from[j]) = (bound, bound, bound);
            }
        }
        if inside {
            return Some(y);
        }
    }
    None
}

/// Whether the row limits the point: an equation, or an inequality at its
/// limit.
fn binds(p: &Problem, r: &Row, x: &[f64], start: &[f64]) -> bool {
    let room = || allowed(p, r, x, start) + digits(r, x, |_| true);
    asked(p, r, x)
        && (r.sense == "e"
            || crate::proof::written_range(p, r, x)
                .is_some_and(|[lo, up]| lo.abs().max(up.abs()) <= room()))
}

/// The columns that only report others, with their equations: no other row
/// that binds has them, and the objective has not. Such a one may report a
/// reported one. They follow the levels that are far off and hold none.
fn reports(p: &Problem, s: &Solve, x: &[f64], start: &[f64]) -> Vec<(usize, usize)> {
    let far = far(p, s, x, start);
    let first = first_column(s);
    let definition = exact::definition(p).filter(|_| first == 1);
    let mut can: Vec<_> = (0..p.cols.len())
        .map(|j| j >= first && p.cols[j].lo < p.cols[j].up && !p.cols[j].integer)
        .collect();
    far.iter().for_each(|&j| can[j] = false);
    let mut rows = vec![Vec::new(); p.cols.len()];
    let mut columns = vec![Vec::new(); p.rows.len()];
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense == "n" || Some(i) == definition {
            r.columns().for_each(|j| can[j] = false);
        } else if binds(p, r, x, start) {
            let each: std::collections::BTreeSet<_> = r.columns().collect();
            each.iter().for_each(|&j| rows[j].push(i));
            columns[i] = each.into_iter().collect();
        }
    }
    let mut left: Vec<_> = rows.iter().map(Vec::len).collect();
    let mut gone = vec![false; p.rows.len()];
    let mut next: Vec<_> = (0..p.cols.len())
        .filter(|&j| can[j] && left[j] == 1)
        .collect();
    let mut found = Vec::new();
    while let Some(j) = next.pop() {
        let row = rows[j]
            .iter()
            .find(|&&i| !gone[i] && p.rows[i].sense == "e");
        let Some(&i) = row else { continue };
        gone[i] = true;
        found.push((j, i));
        for &k in &columns[i] {
            left[k] -= 1;
            if can[k] && left[k] == 1 {
                next.push(k);
            }
        }
    }
    found
}

/// These columns, and those that report them.
fn with_reports(p: &Problem, moved: &[usize], reports: &[(usize, usize)]) -> Vec<usize> {
    let mut all = moved.to_vec();
    // One that reports a reported one was found before it.
    for &(j, i) in reports.iter().rev() {
        if p.rows[i].columns().any(|k| k != j && all.contains(&k)) {
            all.push(j);
        }
    }
    all
}

/// The columns among these that the rows determine: no direction along which
/// all rows stay as they are changes them. Only rows that bind and do more
/// than report count. None are named where the question is too large.
fn determined(
    p: &Problem,
    x: &[f64],
    start: &[f64],
    among: &[usize],
    reports: &[(usize, usize)],
    seconds: f64,
) -> Vec<usize> {
    if among.is_empty() || among.len() > MANY {
        return Vec::new();
    }
    let rows = p.rows.iter().enumerate();
    let rows = rows.filter(|(i, _)| reports.iter().all(|(_, row)| row != i));
    let rows = rows.filter(|(_, r)| binds(p, r, x, start));
    let slopes = rows.filter_map(|(_, r)| {
        let at = r.with_all_slopes(x, |_| {})?;
        let each = among.iter().filter_map(|&j| {
            let slope = at.gradient.get(&j)? * x[j];
            (slope != 0. && slope.is_finite()).then_some((j, slope))
        });
        let each: Vec<_> = each.collect();
        (!each.is_empty()).then_some(each)
    });
    let started = crate::clock::Instant::now();
    let in_time = || started.elapsed().as_secs_f64() < seconds;
    let free = local::null_space(slopes.collect(), among, in_time);
    let Some(free) = free else { return Vec::new() };
    let moves = |j: usize| {
        let mut entries = free.iter().flatten();
        entries.any(|&(k, v)| k == j && v.abs() > 1e-9)
    };
    among.iter().copied().filter(|&j| !moves(j)).collect()
}

/// What the levels that are far off are.
enum Split {
    /// Nothing was lost, and no other split is asked for.
    Sound,
    /// The point at the nearest split and the levels that it moves, if there
    /// is one, and the levels that are as large as they have to be.
    Lost(Option<(Vec<f64>, Vec<usize>)>, Vec<usize>),
}

/// The first column is the objective, except in a system of equations.
fn first_column(s: &Solve) -> usize {
    usize::from(!matches!(s.kind.as_str(), "cns" | "mcp"))
}

/// The columns that can have drifted.
fn far(p: &Problem, s: &Solve, x: &[f64], start: &[f64]) -> Vec<usize> {
    let far = |j: &usize| {
        let v = &p.cols[*j];
        v.lo < v.up && !v.integer && left(x[*j], start[*j])
    };
    (first_column(s)..p.cols.len()).filter(far).collect()
}

/// The nearest solution to the start in the columns that have drifted, with
/// all others as they are. A level that the model determines comes back as
/// large as it was. It stays, as those in `held` do from the beginning, and
/// the search goes on with the others.
fn nearest(p: &Problem, s: &Solve, x: &[f64], start: &[f64], mut held: Vec<usize>) -> Split {
    let first = first_column(s);
    let mut moved = far(p, s, x, start);
    moved.retain(|j| !held.contains(j));
    while !moved.is_empty() {
        // Where every row holds nothing was lost, however large the levels.
        if !misses(p, x, start, &held) {
            return Split::Sound;
        }
        let all = with_reports(p, &moved, &reports(p, s, x, start));
        // With its definition, a level that the objective determines comes
        // back. Without, the objective there says whether it is as good.
        let found = split(p, s, x, start, &all, None).or_else(|| {
            let definition = exact::definition(p).filter(|_| first == 1)?;
            split(p, s, x, start, &all, Some(definition))
        });
        let Some(y) = found else {
            return Split::Lost(None, held);
        };
        let (determined, free): (Vec<_>, Vec<_>) =
            moved.iter().partition(|&&j| y[j].abs() > PART * x[j].abs());
        if determined.is_empty() {
            return Split::Lost(Some((y, all)), held);
        }
        held.extend(determined);
        moved = free;
    }
    if held.is_empty() {
        Split::Sound
    } else {
        Split::Lost(None, held)
    }
}

/// The point nearest to the start in some columns that meets the rows, all
/// or all but one.
fn split(
    p: &Problem,
    s: &Solve,
    x: &[f64],
    start: &[f64],
    moved: &[usize],
    without: Option<usize>,
) -> Option<Vec<f64>> {
    let mut q = p.clone();
    for (v, x) in q.cols.iter_mut().zip(x) {
        (v.lo, v.up) = (*x, *x);
    }
    let mut from = x.to_vec();
    for &j in moved {
        (q.cols[j].lo, q.cols[j].up) = (p.cols[j].lo, p.cols[j].up);
        from[j] = start[j];
    }
    // At an optimum the slope of a level can be exactly 0. It counts.
    let touched = |r: &Row| asked(p, r, x) && r.columns().any(|j| moved.contains(&j));
    let rows = p.rows.iter().enumerate();
    let rows = rows.filter(|(i, r)| Some(*i) != without && touched(r));
    let rows: Vec<_> = rows.map(|(_, r)| r).collect();
    let mut binding: Vec<_> = rows.iter().map(|r| r.sense == "e").collect();
    for _ in 0..PASSES {
        let equations = rows.iter().zip(&binding).filter(|(_, on)| **on);
        let equations: Vec<_> = equations.map(|(r, _)| *r).collect();
        let y = if equations.is_empty() {
            from.clone()
        } else {
            within(p, &q, &equations, s, &from, moved)?
        };
        let mut complete = true;
        for (r, on) in rows.iter().zip(&mut binding) {
            if miss(p, r, &y) > super::TOL.max(digits(r, &y, |_| true)) {
                if *on {
                    return None;
                }
                (*on, complete) = (true, false);
            }
        }
        if complete {
            return Some(y);
        }
    }
    None
}

/// Whether the objective asks for the levels as they are, for it is worse at
/// the nearest split by more than what the point owes to its misses.
fn wanted(p: &Problem, s: &Solve, first: &Solution, mut x: Vec<f64>) -> bool {
    if matches!(s.kind.as_str(), "cns" | "mcp")
        || (first.reduced.len(), first.duals.len()) != (p.cols.len(), p.rows.len())
    {
        return false;
    }
    if !exact::defined(p, &mut x) {
        return true;
    }
    let mut there = local::reported(p, s, first);
    there.primal = x;
    !exact::as_good(p, s, &there, &first.primal)
}

/// The same answer at the nearest split, if every check agrees.
fn moved(
    p: &Problem,
    s: &Solve,
    first: &Solution,
    mut x: Vec<f64>,
    moved: &[usize],
    seconds: f64,
) -> Option<Solution> {
    let named = |found: Solution| Solution {
        solver: first.solver.clone(),
        message: first.message.clone(),
        notice: first.notice.clone(),
        ..found
    };
    if s.kind == "mcp" {
        if !first.optimal() || !mcp::certificate::solved(p, &x) {
            return None;
        }
        let found = mcp::finish(p, s, x, 1, first.iterations).ok()?;
        return found.optimal().then(|| named(found));
    }
    // The objective as it is there. Where a tiny slope alone held a level it
    // is worse, and then the level was no split of a sum.
    if s.kind != "cns" && !exact::defined(p, &mut x) {
        return None;
    }
    let priced = (first.reduced.len(), first.duals.len()) == (p.cols.len(), p.rows.len());
    if first.optimal() && (priced || s.kind == "cns") {
        let mut system = System::new(p, s).ok()?;
        let levels = if s.kind == "cns" {
            system.holds(p, &x).ok()?.map(|at| at.levels)
        } else {
            let mut at = local::reported(p, s, first);
            let levels = system.levels_with(p, &at, &x);
            at.primal.clone_from(&x);
            levels.filter(|_| exact::as_good(p, s, &at, &first.primal))
        };
        if let Some(levels) = levels {
            return Some(Solution {
                objective: first.objective.map(|_| x[0]),
                primal: x,
                levels,
                ..first.clone()
            });
        }
    }
    if s.kind == "cns" {
        return None;
    }
    exact::from_split(p, s, first, x, moved, seconds).map(named)
}

/// Whether the rows miss by no more than the last digits of their terms. Then
/// the misses do not show that the model has no solution.
fn blurred(p: &Problem, x: &[f64], start: &[f64]) -> bool {
    let mut rows = p.rows.iter().filter(|r| asked(p, r, x));
    rows.all(|r| miss(p, r, x) <= allowed(p, r, x, start).max(digits(r, x, |_| true)))
}

/// The answer with the levels that have drifted beside their start. Without
/// one, a point that misses a row visibly is no answer, and no sign that
/// there is none.
pub(crate) fn settled(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let kinds = ["nlp", "dnlp", "qcp", "rminlp", "rmiqcp", "cns", "mcp"];
    if !kinds.contains(&s.kind.as_str())
        || !(first.optimal() || matches!((first.model_status, first.solve_status), (5, 1) | (7, 4)))
        || first.primal.len() != p.cols.len()
        || first.primal.iter().any(|x| !x.is_finite())
        || !opengams_native::precise::available()
    {
        return first;
    }
    let start = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
    let start: Vec<_> = start.collect();
    let mut held = Vec::new();
    loop {
        let found = match nearest(p, s, &first.primal, &start, held) {
            Split::Sound => return first,
            Split::Lost(found, as_large) => {
                held = as_large;
                found
            }
        };
        let Some((x, far)) = found else { break };
        if let Some(found) = moved(p, s, &first, x.clone(), &far, seconds) {
            return found;
        }
        if !wanted(p, s, &first, x) {
            break;
        }
        // Those in the objective stay, and the others are asked once more.
        let in_objective = exact::definition(p).map(|i| &p.rows[i]);
        let in_objective = in_objective.into_iter().flat_map(Row::columns);
        let before = held.len();
        held.extend(in_objective.filter(|j| far.contains(j)));
        held.sort_unstable();
        held.dedup();
        if held.len() == before {
            held.extend(far);
            break;
        }
    }
    if first.model_status == 5 && blurred(p, &first.primal, &start) {
        return Solution {
            model_status: 7,
            solve_status: 4,
            message: MESSAGE.into(),
            ..first
        };
    }
    if !first.optimal() || !misses(p, &first.primal, &start, &held) {
        return first;
    }
    let mut others = far(p, s, &first.primal, &start);
    others.retain(|j| !held.contains(j));
    let reports = reports(p, s, &first.primal, &start);
    let determined = determined(p, &first.primal, &start, &others, &reports, seconds);
    held.extend(determined);
    if !misses(p, &first.primal, &start, &held) {
        return first;
    }
    Solution {
        model_status: 7,
        solve_status: 4,
        message: MESSAGE.into(),
        ..first
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};

    /// A saving plan in which net wealth is the difference of two open levels.
    fn solve(pair: &str, solver: &str) -> Option<(f64, Vec<f64>)> {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return None;
        }
        let source = format!(
            "Set t/1*10/; Parameter y(t); y(t) = 1 + 0.3*sin(ord(t));
             Variables u,c(t),w(t),a(t),d(t),miss; Equations o,b(t),e(t),f(t);
             c.lo(t) = 0.01; c.l(t) = 1; a.l(t) = 1; d.l(t) = 1;
             o.. u =e= sum(t, 0.97**ord(t)*log(c(t)));
             b(t).. w(t) =e= 1.03*w(t-1) + y(t) - c(t);
             f(t)$(ord(t)=card(t)).. w(t) =g= 0;
             {pair}
             Model m/all/; option nlp={solver}; Solve m using nlp max u;
             Scalar far, off; far = smax(t, abs(a.l(t)) + abs(d.l(t)));
             off = smax(t, abs(w.l(t) - (a.l(t) - d.l(t))));"
        );
        let out = run(&Job {
            source,
            options: Options::default(),
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{pair} {solver}: {s}");
        let value = |name: &str| {
            let records = &out["state"]["params"][name]["records"];
            records[0][1].as_f64().unwrap_or(0.)
        };
        Some((s["objective"].as_f64()?, vec![value("far"), value("off")]))
    }

    #[test]
    fn two_levels_of_which_only_the_difference_counts_keep_it() {
        for solver in ["ipopt", "auglag"] {
            for pair in [
                "e(t).. w(t) =e= a(t) - d(t);",
                "a.lo(t) = 0; d.lo(t) = 0; e(t).. w(t) =e= a(t) - d(t);",
                "e(t).. a(t) - d(t) =e= w(t);",
            ] {
                let Some((u, at)) = solve(pair, solver) else {
                    return;
                };
                assert!((u - 0.378395682).abs() < 1e-6, "{pair} {solver}: {u}");
                assert!(at[1] < 1e-6, "{pair} {solver}: {at:?}");
            }
        }
    }

    fn find(source: &str) -> Option<serde_json::Value> {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return None;
        }
        let out = run(&Job {
            source: source.into(),
            options: Options::default(),
        });
        Some(out["solves"][0].clone())
    }

    /// The drifted levels have lost the sum, and the nearest split has it.
    #[test]
    fn a_sum_that_was_lost_at_levels_of_1e17_is_found_again() {
        let source = "Sets i/farm,plant/; Alias(i,j);
             Parameters wage(i)/farm 1.44,plant 1.24/, al(i)/farm 0.6,plant 0.25/;
             Variables cost,north,south; Positive Variables l(i),k(i),y(i);
             Equations ocost,prod(i),use(i),labour;
             ocost.. cost =e= sum(i, wage(i)*l(i) + 0.7*k(i));
             prod(i).. y(i) =l= l(i)**al(i)*k(i)**(0.9-al(i));
             use(i).. y(i) =g= 0.6 + 0.36*sum(j$(not sameas(i,j)), y(j));
             labour.. north + south =e= l('farm');
             l.lo(i)=0.001; k.lo(i)=0.001; y.lo(i)=0.001; k.up(i)=0.4;
             l.l(i)=1; k.l(i)=0.4; y.l(i)=1;
             Model test/all/;";
        // Whether a solver drifts, and then gets a verdict, depends on the
        // processor. An optimum has to have the sum.
        let Some(s) = find(&format!("{source} Solve test using nlp min cost;")) else {
            return;
        };
        let x = |j: usize| s["primal"][j].as_f64().unwrap();
        let names: Vec<_> = s["columns"].as_array().unwrap().iter().collect();
        let at = |name: &str| names.iter().position(|c| c[0] == name).unwrap();
        if s["model_status"] == 2 {
            let (north, south) = (x(at("north")), x(at("south")));
            assert!((north + south - x(at("l"))).abs() < 1e-6, "{s}");
        }
        // The repair, from the point to which IPOPT drifts with some
        // processors. north and south have lost their sum there.
        let (p, solve) = crate::nonlinear::newton::tests::with_objective(source, "nlp", "cost");
        let names: Vec<_> = p.cols.iter().map(|c| c.name.as_str()).collect();
        let order = ["cost", "l", "k", "l", "k", "y", "y", "north", "south"];
        assert_eq!(names, order);
        let far = 17773816445072.887;
        let drifted = crate::results::Solution {
            model_status: 2,
            solve_status: 1,
            primal: vec![
                12.9787543363,
                1.419892498656345,
                0.4,
                8.366217046909853,
                0.4,
                0.9374999998491136,
                0.9374999998474172,
                -far,
                17773816445074.305,
            ],
            // The checks look for the prices anew.
            reduced: vec![0.; p.cols.len()],
            duals: vec![0.; p.rows.len()],
            ..Default::default()
        };
        let found = super::settled(&p, &solve, drifted, 30.);
        let x = &found.primal;
        assert_eq!(found.model_status, 2, "{x:?}");
        assert!((x[7] + x[8] - x[1]).abs() < 1e-6, "{x:?}");
    }

    /// Here the model itself asks for the large levels.
    #[test]
    fn large_levels_that_are_determined_stay() {
        let source = "Variables z,a,b,c; Equations o,e,f; o.. z =e= sqr(c-1);
             e.. a + b =e= c; f.. a - b =e= 1e12; Model m/all/; Solve m using nlp min z;";
        let Some(s) = find(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let x: Vec<_> = (0..4).map(|j| s["primal"][j].as_f64().unwrap()).collect();
        assert!(x.iter().any(|a| (a - 5e11).abs() < 1e3), "{s}");
    }

    /// The split is the nearest to the start inside the bounds, and none is
    /// looked for where the equations determine the levels.
    #[test]
    fn the_nearest_split_respects_bounds() {
        let model = |pair: &str| {
            crate::nonlinear::tests::generated(&format!(
                "Variables z,c,a,d; Equations o,e,f; o.. z =e= sqr(c-3); {pair}
                 a.l=0.5; d.l=0.5;"
            ))
        };
        for (pair, split) in [
            ("e.. a - d =e= c; f.. c =l= 9;", Some([2.25, -1.25])),
            (
                "a.lo=0; d.lo=0; e.. a - d =e= c; f.. c =l= 9;",
                Some([3.5, 0.]),
            ),
            ("e.. a - d =e= c; f.. a + d =e= 2e13;", None),
            ("e.. a - d =g= c; f.. a - d =l= c + 1;", Some([2.25, -1.25])),
        ] {
            let (p, s) = model(pair);
            let at = |name: &str| p.cols.iter().position(|v| v.name == name).unwrap();
            let (a, d, c) = (at("a"), at("d"), at("c"));
            let mut x = vec![0.; p.cols.len()];
            (x[a], x[d], x[c]) = (1e13 + 3., 1e13, 3.5);
            let start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            let found = match super::nearest(&p, &s, &x, &start, Vec::new()) {
                super::Split::Lost(Some((y, _)), _) => Some([y[a], y[d]]),
                _ => None,
            };
            match (found, split) {
                (None, None) => {}
                (Some(y), Some(split)) => {
                    let off = y.iter().zip(split).map(|(a, b)| (a - b).abs());
                    assert!(off.fold(0., f64::max) < 1e-6, "{pair}: {y:?}");
                }
                found => panic!("{pair}: {found:?}"),
            }
        }
    }

    /// Only a tiny slope asks for the level of 1e10. At the optimum it is 0,
    /// and beside the start it is below every tolerance. A true pair beside
    /// it keeps its difference, wherever the solver leaves it.
    #[test]
    fn a_large_level_that_only_the_objective_asks_for_stays() {
        let pair = "g.. c - d =e= x;";
        for solver in ["ipopt", "auglag"] {
            for (size, wish, more) in [
                ("1e10", "sqr(a/1e10-1)", ""),
                ("1e13", "sqr(a/1e13-1)", ""),
                ("1e10", "sqr(a/1e10-1)", pair),
                ("2e12", "1-log(1+a/2e12)+a/2e12/2", ""),
                ("2e12", "1-log(1+a/2e12)+a/2e12/2", pair),
            ] {
                let source = format!(
                    "Variables z,x,a,b,c,d; Equations o,f,g; f.. a - b =e= x; {more}
                     a.lo = 0; o.. z =e= sqr(x-3.1234567) + {wish}; Model m/all/;
                     option nlp={solver}; Solve m using nlp min z;",
                );
                let source = if more.is_empty() {
                    source.replace("o,f,g", "o,f")
                } else {
                    source
                };
                let Some(s) = find(&source) else { return };
                // At 1e13 the last digit is more than is excused beside 3.
                let open = size == "1e13" && s["model_status"] == 7;
                assert!(open || s["model_status"] == 2, "{solver} {size}: {s}");
                let names = s["columns"].as_array().unwrap().iter();
                let each = names.zip(s["primal"].as_array().unwrap());
                let each = each.map(|(c, x)| (c[0].as_str().unwrap(), x.as_f64().unwrap_or(0.)));
                let at: std::collections::HashMap<_, _> = each.collect();
                let size: f64 = size.parse().unwrap();
                assert!((at["a"] / size - 1.).abs() < 1e-2, "{solver} {wish}: {s}");
                if !more.is_empty() {
                    let off = at["c"] - at["d"] - at["x"];
                    assert!(off.abs() < 1e-6, "{solver} {wish}: {s}");
                }
            }
        }
    }

    /// A stock of 1e12 that the equations carry on has no digits for a flow
    /// of 1.234567. That is rounding, and the plan stays an answer.
    #[test]
    fn large_stocks_may_miss_small_flows_by_their_last_digits() {
        for (names, more, kind, wanted) in [
            ("b", "f.fx(t) = 1.234567 + 0.1*ord(t);", "cns", 16),
            (
                "b,o",
                "o.. z =e= sum(t, sqr(f(t) - 1.234567 - 0.1*ord(t)));",
                "nlp min z",
                2,
            ),
        ] {
            let source = format!(
                "Set t/1*6/; Variables z,s(t),f(t); Equations {names};
                 s.fx('1') = 1e12; b(t+1).. s(t+1) =e= s(t) + f(t); {more}
                 Model m/all/; Solve m using {kind};"
            )
            .replace("Equations b", "Equations b(t)");
            let Some(s) = find(&source) else { return };
            assert_eq!(s["model_status"], wanted, "{kind}: {s}");
        }
    }

    /// At levels of 1e17 a miss of 1 is rounding and no sign of a model
    /// without a solution. A miss at ordinary levels is one.
    #[test]
    fn lost_digits_do_not_make_a_model_infeasible() {
        for (more, x, wanted) in [
            ("", [8e16, -8e16], 7),
            ("g.. a + b =e= 2*c + 1; h.. c =e= 1;", [8e16, -8e16], 7),
            ("g.. a + b =e= 2*c + 1; h.. c =e= 1;", [0.5, 0.5], 5),
        ] {
            let names = if more.is_empty() { "o,e" } else { "o,e,g,h" };
            let (p, s) = crate::nonlinear::tests::generated(&format!(
                "Variables z,c,a,b; Equations {names}; o.. z =e= sqr(c-1); e.. a + b =e= c; {more}"
            ));
            let at = |name: &str| p.cols.iter().position(|v| v.name == name).unwrap();
            let mut primal = vec![0.; p.cols.len()];
            (primal[at("c")], primal[at("a")], primal[at("b")]) = (1., x[0], x[1]);
            let first = crate::results::Solution {
                model_status: 5,
                solve_status: 1,
                primal,
                ..Default::default()
            };
            if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
                return;
            }
            let found = super::settled(&p, &s, first, 10.);
            assert_eq!(
                found.model_status, wanted,
                "{more} {x:?}: {:?}",
                found.primal
            );
        }
    }

    /// Where two open levels start does not matter: no split of them has x and
    /// x + 7 at once.
    #[test]
    fn a_large_start_excuses_no_miss() {
        for start in ["0", "1e11"] {
            let source = format!(
                "variables x,u,v,z; equations a,b,o; o.. z =e= sqr(x-4000000); a.. u-v =l= x;
                 b.. u-v =g= x+7; u.lo=0; v.lo=0; u.l={start}; v.l={start};
                 option qcp=ipopt; model m/all/; solve m using qcp min z;"
            );
            let Some(s) = find(&source) else { return };
            assert_ne!(s["model_status"], 2, "{start}: {s}");
        }
    }

    /// A column that only reports one of two open levels in another unit does
    /// not determine it, also through a second report.
    #[test]
    fn a_report_of_a_level_does_not_hold_it() {
        let model = |more: &str| {
            crate::nonlinear::tests::generated(&format!(
                "Variables z,c,a,d,r,q; Equations o,e,g,h; o.. z =e= sqr(c-3); e.. a - d =e= c; {more}"
            ))
        };
        for (more, held) in [
            ("g.. r =e= 1e-16*a; h.. q =e= 2*r;", false),
            ("g.. r =e= 1e-16*a; h.. q =e= 2*r + c;", false),
            ("g.. r =e= 1e-16*a; h.. r =e= 1;", true),
            ("g.. r =e= 1e-16*a; h.. r =l= 5;", false),
        ] {
            let (p, s) = model(more);
            let at = |name: &str| p.cols.iter().position(|v| v.name == name);
            let mut x = vec![0.; p.cols.len()];
            for (name, value) in [("a", 1e16), ("d", 1e16), ("c", 3.), ("r", 1.), ("q", 2.)] {
                if let Some(j) = at(name) {
                    x[j] = value;
                }
            }
            let start = vec![0.; p.cols.len()];
            let among = super::far(&p, &s, &x, &start);
            let reports = super::reports(&p, &s, &x, &start);
            let found = super::determined(&p, &x, &start, &among, &reports, 10.);
            assert_eq!(!found.is_empty(), held, "{more}: {found:?} {reports:?}");
            let (a, d) = (at("a").unwrap(), at("d").unwrap());
            match super::nearest(&p, &s, &x, &start, Vec::new()) {
                super::Split::Lost(Some((y, _)), _) => {
                    assert!(!held && (y[a] - y[d] - 3.).abs() < 1e-6, "{more}: {y:?}");
                }
                _ => assert!(held, "{more}"),
            }
        }
    }
}
