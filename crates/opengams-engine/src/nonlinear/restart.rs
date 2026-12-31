//! A small square system can fail from the start of the model although
//! it has a solution. After everything else has failed, try starts with
//! all variables near a few sizes. A new start can only add a solution.
//! Without one the first result stands.
use super::{
    Claim, Instant, Problem, Solve, System, dependent, local::SMALL, quadratic, solve_from,
};
use crate::IpoptTolerances;
use crate::algebra::Step;
use crate::error::Result;
use crate::generate::Row;
use crate::results::Solution;
use crate::tape::enclosure::original_in_box;

const STARTS: [f64; 3] = [1., 4., 16.];
const STEPS: i32 = 250;
const ROUNDING: f64 = 16. * f64::EPSILON;

/// The only inequality of a model, if it does nothing but bound the
/// objective. A solution at the bound is optimal. A failure to find one
/// proves nothing. Returns the row and its slope.
fn bound(p: &Problem, maximize: bool) -> Option<(usize, f64)> {
    let mut rows = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "e");
    let (i, r) = rows.next()?;
    let a = r.affine.as_ref()?;
    let slope = *a.terms.get(&0)?;
    let wanted = if maximize == (slope > 0.) { "l" } else { "g" };
    let exact = [(0, slope)] == *crate::proof::slopes(&r.expression)?
        && crate::proof::affine_enclosure(&r.expression, &[0.]) == Some([-r.rhs; 2]);
    (rows.next().is_none() && a.terms.len() == 1 && r.sense == wanted && exact)
        .then_some((i, slope))
}

/// Everything the solvers do from the start of the model comes first.
/// Only a model that is still open afterwards gets another form or start.
///
/// Unless the program names its solver, Newton's method looks for a
/// solution as well. It takes over only where the solvers find none: a
/// model can have several solutions, and Newton's steps may lead to
/// another one than the search that respects bounds and objective. Not
/// even its digits are used otherwise: the next solve starts from them,
/// and 1e-10 can decide which solution that one finds. It runs first
/// because the solvers can use up all of the time.
pub(crate) fn solve_with_restarts(
    p: &Problem,
    s: &Solve,
    second: super::Second,
    named: bool,
    targets: Option<IpoptTolerances>,
) -> Result<Solution> {
    let found = searched(p, s, second, named, targets)?;
    Ok(super::at_bounds(p, s, found))
}

fn searched(
    p: &Problem,
    s: &Solve,
    second: super::Second,
    named: bool,
    targets: Option<IpoptTolerances>,
) -> Result<Solution> {
    let started = Instant::now();
    if named {
        let first = general(p, s, second, targets)?;
        if dependent::overfull(p, s, &first) {
            return dependent::reduced(p, s, second, targets, first, started);
        }
        return Ok(first);
    }
    let newton = super::newton::attempt(p, s);
    let seconds = p.options.get("reslim").copied().unwrap_or(60.);
    let used = started.elapsed().as_secs_f64();
    let result = if used > 0.01 * seconds {
        let mut rest = p.clone();
        rest.options
            .insert("reslim".into(), (seconds - used).max(0.));
        general(&rest, s, second, targets)
    } else {
        general(p, s, second, targets)
    };
    if let Some(root) = newton.solution {
        return match result {
            // Unbounded is an answer, too.
            Ok(first) if matches!(first.model_status, 1..=3 | 16) => Ok(first),
            _ => Ok(root),
        };
    }
    let mut result = result?;
    if dependent::overfull(p, s, &result) {
        result = dependent::reduced(p, s, second, targets, result, started)?;
    }
    if !matches!(result.model_status, 1 | 2 | 16)
        && let Some(why) = newton.misfit
    {
        if !result.message.is_empty() {
            result.message.push(' ');
        }
        result.message.push_str(&why);
    }
    Ok(result)
}

fn general(
    p: &Problem,
    s: &Solve,
    second: super::Second,
    targets: Option<IpoptTolerances>,
) -> Result<Solution> {
    let started = Instant::now();
    let first = super::solve(p, s, second, targets)?;
    // More equations than free columns, perhaps only by empty ones.
    if (first.model_status, first.solve_status) == (14, 6)
        && let Some(rest) = crate::proof::without_constant_rows(p)
    {
        return super::solve(&rest, s, second, targets);
    }
    square(p, s, first, started, targets)
}

fn square(
    p: &Problem,
    s: &Solve,
    mut first: Solution,
    started: Instant,
    targets: Option<IpoptTolerances>,
) -> Result<Solution> {
    if !matches!(s.kind.as_str(), "cns" | "nlp")
        || !p.ipopt.is_empty()
        || !matches!(first.model_status, 5 | 6 | 7 | 12)
        || matches!(first.solve_status, 2 | 3)
        || p.cols.len().max(p.rows.len()) > SMALL
        || super::unreachable(p).is_some()
    {
        return Ok(first);
    }
    let mut system = p.clone();
    let limit = if s.kind == "nlp" {
        let Some((i, slope)) = bound(p, s.maximize) else {
            return Ok(first);
        };
        system.rows[i].sense = "e";
        Some((i, slope))
    } else {
        None
    };
    let equations = system.rows.iter().filter(|r| r.sense == "e").count();
    if equations != p.cols.iter().filter(|v| v.lo != v.up).count() {
        return Ok(first);
    }
    let cns = Solve {
        kind: "cns".into(),
        objective: String::new(),
        ..s.clone()
    };
    let option = |name: &str, default| p.options.get(name).copied().unwrap_or(default);
    for size in STARTS {
        let steps = option("iterlim", 100_000.) as i32 - first.iterations;
        let seconds = option("reslim", 60.) - started.elapsed().as_secs_f64();
        if steps <= 0 || seconds <= 0. {
            break;
        }
        for v in &mut system.cols {
            v.initial = if v.up <= 0. { -size } else { size }.max(v.lo).min(v.up);
        }
        let steps = f64::from(steps.min(STEPS));
        system.options.insert("iterlim".into(), steps);
        system.options.insert("reslim".into(), seconds);
        // What a trial cannot decide is no reason to lose the first result.
        let Ok(super::Attempt::Final(mut trial)) = solve_from(&system, &cns, false, targets, false)
        else {
            continue;
        };
        first.iterations = first.iterations.saturating_add(trial.iterations);
        if trial.model_status != 16 || true_root(&system, &trial.primal) != Some(true) {
            continue;
        }
        if let Some((i, slope)) = limit
            && !optimal(p, s, &mut trial, i, slope)
        {
            continue;
        }
        trial.iterations = first.iterations;
        return Ok(trial);
    }
    Ok(first)
}

/// Move the objective exactly to its bound and check the model as an
/// optimization problem, including its coefficients.
fn optimal(p: &Problem, s: &Solve, x: &mut Solution, i: usize, slope: f64) -> bool {
    let r = &p.rows[i];
    let price = 1. / slope;
    x.primal[0] = r.rhs / slope;
    if !price.is_finite() || !x.primal[0].is_finite() || r.interval(&x.primal) != Some([0.; 2]) {
        return false;
    }
    let Ok(mut system) = System::new(p, s) else {
        return false;
    };
    let Ok(at) = system.primal(p, &x.primal) else {
        return false;
    };
    let claim = Claim::Minimum(&at.tolerances);
    if quadratic::unchanged(p, &mut system.graph, &x.primal, claim) != Some(true) {
        return false;
    }
    x.objective = Some(x.primal[0]);
    (x.model_status, x.solve_status) = (2, 1);
    x.levels = at.levels;
    x.duals = vec![0.; p.rows.len()];
    x.duals[i] = price;
    x.reduced = vec![0.; p.cols.len()];
    true
}

/// Shortest correction in the units of `size`, by the pseudoinverse.
/// Redundant equations, as in many CGE models, are no obstacle.
fn correction(slopes: &[f64], residuals: &[f64], n: usize) -> Option<Vec<f64>> {
    let m = residuals.len();
    let basis = opengams_native::dense::right_singular(slopes.to_vec(), m, n).ok()?;
    let cutoff = 1e-12 * basis.values.first()?;
    let mut step = vec![0.; n];
    for (&value, v) in basis.values.iter().zip(basis.vectors.chunks(n)) {
        if value <= cutoff {
            continue;
        }
        let along: f64 = slopes
            .chunks(n)
            .zip(residuals)
            .map(|(row, r)| r * row.iter().zip(v).map(|(a, b)| a * b).sum::<f64>())
            .sum();
        for (d, b) in step.iter_mut().zip(v) {
            *d += along / value / value * b;
        }
    }
    Some(step)
}

/// Whether Newton steps from here meet the equations up to rounding
/// close by. IPOPT also stops where a residual only comes near to zero,
/// or beside a point at which a function has no value. All functions
/// need values everywhere around the solution.
fn true_root(p: &Problem, x: &[f64]) -> Option<bool> {
    let free: Vec<_> = (0..p.cols.len())
        .filter(|&j| p.cols[j].lo != p.cols[j].up)
        .collect();
    let rows: Vec<&Row> = p.rows.iter().filter(|r| r.sense == "e").collect();
    let n = free.len();
    let size: Vec<_> = free.iter().map(|&j| x[j].abs().max(1.)).collect();
    let mut point = x.to_vec();
    let mut converged = false;
    for _ in 0..4 {
        let mut slopes = Vec::with_capacity(rows.len() * n);
        let mut residuals = Vec::with_capacity(rows.len());
        for r in &rows {
            let at = r.evaluate(&point)?;
            residuals.push(r.accurate(&point, &at));
            let slope = |(j, u): (&usize, &f64)| at.gradient.get(j).map_or(0., |g| g * u);
            slopes.extend(free.iter().zip(&size).map(slope));
        }
        // A flat row has to be exactly zero.
        converged = residuals
            .iter()
            .zip(slopes.chunks(n))
            .all(|(r, row)| r.abs() <= ROUNDING * row.iter().map(|g| g.abs()).sum::<f64>());
        if converged {
            break;
        }
        let step = correction(&slopes, &residuals, n)?;
        for ((&j, d), u) in free.iter().zip(step).zip(&size) {
            point[j] -= d * u;
            if (point[j] - x[j]).abs() > 1e-5 * u || !point[j].is_finite() {
                return Some(false);
            }
        }
    }
    if !converged {
        return Some(false);
    }
    for r in p.rows.iter().filter(|r| matches!(r.sense, "l" | "g")) {
        let at = r.evaluate(&point)?;
        let residual = r.accurate(&point, &at);
        let excess = if r.sense == "l" { residual } else { -residual };
        let scale = |(&j, g): (&usize, &f64)| g.abs() * point[j].abs().max(1.);
        if excess > ROUNDING * at.gradient.iter().map(scale).sum::<f64>() {
            return Some(false);
        }
    }
    // Bounded columns take the place of omitted ones, away from the
    // numbers that the collector has given those.
    let place = |j: usize| usize::MAX - j;
    let mut around = p.omitted.clone();
    for (&j, u) in free.iter().zip(&size) {
        let v = &p.cols[j];
        if (v.lo - point[j]).max(point[j] - v.up) > ROUNDING * u {
            return Some(false);
        }
        let near = point[j].max(v.lo).min(v.up);
        around.insert(
            place(j),
            [(near - 1e-6 * u).max(v.lo), (near + 1e-6 * u).min(v.up)],
        );
    }
    Some(p.rows.iter().all(|r| {
        let ops: Vec<_> = r
            .expression
            .iter()
            .map(|&op| match op {
                Step::Column(j) if p.cols[j].lo != p.cols[j].up => Step::Absent(place(j)),
                _ => op,
            })
            .collect();
        original_in_box(&ops, &point, &around)
            .is_some_and(|ends| ends.into_iter().all(f64::is_finite))
            || crate::proof::defined_affine(&r.expression)
    }))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn solve(source: &str) -> Option<Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Job::default()
                })["solves"][0]
                    .clone()
            },
        )
    }

    const SYSTEM: &str = "variables q,p,z; equations d,s,f; q.lo=1e-3;
        d.. log(q) =e= 2.37-0.611*p; s.. q =e= sqr(p)+1; f.. z =g= 3;";

    #[test]
    fn a_square_system_is_solved_from_another_start() {
        let Some(out) = solve(&format!(
            "{SYSTEM} model m/d,s/; option cns=ipopt; solve m using cns;"
        )) else {
            return;
        };
        assert_eq!(out["model_status"], 16, "{out}");
        assert_eq!(out["solver"], "ipopt");
        let (q, p) = (&out["primal"][0], &out["primal"][1]);
        let (q, p) = (q.as_f64().unwrap(), p.as_f64().unwrap());
        assert!((q.ln() - 2.37 + 0.611 * p).abs() < 1e-6 && (q - p * p - 1.).abs() < 1e-6);
    }

    #[test]
    fn an_inequality_on_the_objective_alone_is_met_exactly() {
        let Some(out) = solve(&format!("{SYSTEM} model m/all/; solve m using nlp min z;")) else {
            return;
        };
        assert_eq!(out["model_status"], 2, "{out}");
        assert_eq!(out["objective"], 3.);
        assert_eq!(out["duals"], json!([0., 0., 1.]));
        // The other direction has no bound to attain.
        let out = solve(&format!("{SYSTEM} model m/all/; solve m using nlp max z;")).unwrap();
        assert_ne!(out["model_status"], 2, "{out}");
    }

    #[test]
    fn no_start_can_solve_an_equation_without_a_root() {
        let Some(out) =
            solve("variable x; equation e; e.. sqr(x)+1 =e= 0; model m/e/; solve m using cns;")
        else {
            return;
        };
        assert_eq!(out["model_status"], 5, "{out}");
    }

    #[test]
    fn a_residual_close_to_zero_is_not_a_root() {
        use crate::algebra::{Step::*, fold};
        use crate::arithmetic::Op;
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let problem = |expression: Vec<crate::algebra::Step>| {
            let (affine, folded) = fold(&expression, 1).unwrap();
            crate::generate::Problem {
                cols: vec![crate::generate::Column {
                    name: "x".into(),
                    key: vec![],
                    lo: f64::NEG_INFINITY,
                    up: f64::INFINITY,
                    initial: 0.,
                    integer: false,
                }],
                rows: vec![crate::generate::Row {
                    name: "e".into(),
                    key: vec![],
                    sense: "e",
                    expression,
                    folded,
                    affine,
                    rhs: 0.,
                    level_shift: 0.,
                    line: 1,
                    pair: None,
                }],
                ..Default::default()
            }
        };
        let square = |c| {
            problem(vec![
                Column(0),
                Column(0),
                Binary(Op::Mul),
                Number(c),
                Binary(Op::Add),
            ])
        };
        assert_eq!(super::true_root(&square(1e-9), &[0.]), Some(false));
        assert_eq!(super::true_root(&square(-1.), &[1. + 1e-8]), Some(true));
        // A root at the edge of the domain has no values on one side.
        let edge = problem(vec![
            Column(0),
            Function("sqrt"),
            Number(5e-4),
            Binary(Op::Sub),
        ]);
        assert_ne!(super::true_root(&edge, &[2.5e-7]), Some(true));
    }

    #[test]
    fn empty_equations_do_not_use_up_the_degrees_of_freedom() {
        let model = |rest: &str| {
            format!(
                "set i /a,b/, n(i); n(i)=no; variable q(i), z; equations o,b(i);
                 o.. z =e= 3 + sum(n, sqr(q(n)-1)); b(i).. sum(n, q(n)) =e= {rest};
                 model m /o,b/; option qcp=ipopt; solve m using qcp min z;"
            )
        };
        let Some(out) = solve(&model("0")) else {
            return;
        };
        assert_eq!(out["model_status"], 2, "{out}");
        assert_eq!(out["objective"], 3.);
        assert_eq!(out["equation_levels"], json!([3., 0., 0.]));
        assert_eq!(out["duals"], json!([1., 0., 0.]));
    }
}
