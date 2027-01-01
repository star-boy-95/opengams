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

/// Beyond this multiple of its start, and of 1, a level can have drifted.
const FAR: f64 = 1e6;
/// It had if a solution has the others, and only this part of it.
const PART: f64 = 1e-3;
/// Large terms whose sum is smaller than this part of them only cancel.
const CANCEL: f64 = 1e-6;
/// Inequalities that the nearest point does not meet become equations.
const PASSES: usize = 4;

const MESSAGE: &str = "An equation is missed by more than the tolerance: levels of which only the \
     sum counts have run far off and lost its digits. Give one of them bounds, or fix it";

/// The size of a row by its constant and its terms at the start.
fn ordinary(p: &Problem, r: &Row, start: &[f64]) -> f64 {
    let at = r.with_all_slopes(start, |_| {});
    let terms = at.map_or(0., |at| {
        let each = at.gradient.iter().filter(|(j, _)| **j < p.cols.len());
        each.map(|(&j, g)| (g * start[j]).abs())
            .filter(|term| term.is_finite())
            .fold(0., f64::max)
    });
    terms.max(r.rhs.abs()).max(1.)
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

fn misses(p: &Problem, x: &[f64], start: &[f64]) -> bool {
    let mut rows = p.rows.iter();
    rows.any(|r| miss(p, r, x) > super::TOL * ordinary(p, r, start))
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
    let holds = |y: &[f64]| rows().all(|r| miss(p, r, y) <= super::TOL);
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

/// The nearest solution to the start in the columns that have drifted, with
/// all others as they are. None where the model determines them, for then
/// they are as large as they have to be.
fn nearest(p: &Problem, s: &Solve, x: &[f64], start: &[f64]) -> Option<(Vec<f64>, Vec<usize>)> {
    let far = |j: usize| {
        let v = &p.cols[j];
        v.lo < v.up && !v.integer && x[j].abs() > FAR * start[j].abs().max(1.)
    };
    // The first column is the objective, except in a system of equations.
    let first = usize::from(!matches!(s.kind.as_str(), "cns" | "mcp"));
    let moved: Vec<_> = (first..p.cols.len()).filter(|&j| far(j)).collect();
    if moved.is_empty() {
        return None;
    }
    let cancels = |r: &Row| {
        let at = r.with_all_slopes(x, |_| {});
        r.sense != "n"
            && at.is_some_and(|at| {
                let each = moved.iter();
                let each = each.filter_map(|j| Some(at.gradient.get(j)? * x[*j]));
                let (sum, most) = each.fold((0., 0f64), |(s, m), t| (s + t, m.max(t.abs())));
                most > 0. && sum.abs() <= CANCEL * most
            })
    };
    if !p.rows.iter().any(cancels) && !misses(p, x, start) {
        return None;
    }
    let mut q = p.clone();
    for (v, x) in q.cols.iter_mut().zip(x) {
        (v.lo, v.up) = (*x, *x);
    }
    let mut from = x.to_vec();
    for &j in &moved {
        (q.cols[j].lo, q.cols[j].up) = (p.cols[j].lo, p.cols[j].up);
        from[j] = start[j];
    }
    let touched = |r: &&Row| {
        let at = r.with_all_slopes(x, |_| {});
        r.sense != "n" && at.is_some_and(|at| moved.iter().any(|j| at.gradient.contains_key(j)))
    };
    let rows: Vec<_> = p.rows.iter().filter(touched).collect();
    let mut binding: Vec<_> = rows.iter().map(|r| r.sense == "e").collect();
    for _ in 0..PASSES {
        let equations = rows.iter().zip(&binding).filter(|(_, on)| **on);
        let equations: Vec<_> = equations.map(|(r, _)| *r).collect();
        let y = if equations.is_empty() {
            from.clone()
        } else {
            within(p, &q, &equations, s, &from, &moved)?
        };
        let open = |r: &Row| miss(p, r, &y) > super::TOL;
        let mut complete = true;
        for (r, on) in rows.iter().zip(&mut binding) {
            if open(r) {
                if *on {
                    return None;
                }
                (*on, complete) = (true, false);
            }
        }
        if complete {
            let size = |x: &[f64]| moved.iter().fold(0f64, |a, &j| a.max(x[j].abs()));
            return (size(&y) <= PART * size(x)).then_some((y, moved));
        }
    }
    None
}

/// The same answer at the nearest split, if every check agrees.
fn moved(
    p: &Problem,
    s: &Solve,
    first: &Solution,
    x: Vec<f64>,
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
    let priced = (first.reduced.len(), first.duals.len()) == (p.cols.len(), p.rows.len());
    if first.optimal() && (priced || s.kind == "cns") {
        let mut system = System::new(p, s).ok()?;
        let levels = if s.kind == "cns" {
            system.holds(p, &x).ok()?.map(|at| at.levels)
        } else {
            system.levels_with(p, &local::reported(p, s, first), &x)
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

/// The answer with the levels that have drifted beside their start. Without
/// one, a point that misses a row visibly is no answer.
pub(crate) fn settled(p: &Problem, s: &Solve, first: Solution, seconds: f64) -> Solution {
    let kinds = ["nlp", "dnlp", "qcp", "rminlp", "rmiqcp", "cns", "mcp"];
    if !kinds.contains(&s.kind.as_str())
        || !(first.optimal() || (first.model_status, first.solve_status) == (7, 4))
        || first.primal.len() != p.cols.len()
        || first.primal.iter().any(|x| !x.is_finite())
        || !opengams_native::precise::available()
    {
        return first;
    }
    let start = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
    let start: Vec<_> = start.collect();
    let Some((x, far)) = nearest(p, s, &first.primal, &start) else {
        return first;
    };
    if let Some(found) = moved(p, s, &first, x, &far, seconds) {
        return found;
    }
    if !first.optimal() || !misses(p, &first.primal, &start) {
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
    fn two_levels_of_which_only_the_difference_counts_stay_near_their_start() {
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
                assert!(at[0] < 1e3 && at[1] < 1e-6, "{pair} {solver}: {at:?}");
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
             Model m/all/; Solve m using nlp min cost;";
        let Some(s) = find(source) else { return };
        assert_eq!(s["model_status"], 2, "{s}");
        let x = |j: usize| s["primal"][j].as_f64().unwrap();
        let names: Vec<_> = s["columns"].as_array().unwrap().iter().collect();
        let at = |name: &str| names.iter().position(|c| c[0] == name).unwrap();
        let (north, south) = (x(at("north")), x(at("south")));
        assert!(north.abs() < 1e3 && south.abs() < 1e3, "{s}");
        assert!((north + south - x(at("l"))).abs() < 1e-6, "{s}");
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
            ("e.. a - d =e= c; f.. c =l= 9;", Some([2., -1.])),
            (
                "a.lo=0; d.lo=0; e.. a - d =e= c; f.. c =l= 9;",
                Some([3., 0.]),
            ),
            ("e.. a - d =e= c; f.. a + d =e= 2e13;", None),
            ("e.. a - d =g= c; f.. a - d =l= c + 1;", Some([2., -1.])),
        ] {
            let (p, s) = model(pair);
            let at = |name: &str| p.cols.iter().position(|v| v.name == name).unwrap();
            let (a, d, c) = (at("a"), at("d"), at("c"));
            let mut x = vec![0.; p.cols.len()];
            (x[a], x[d], x[c]) = (1e13 + 3., 1e13, 3.);
            let start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            let found = super::nearest(&p, &s, &x, &start).map(|(y, _)| [y[a], y[d]]);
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
}
