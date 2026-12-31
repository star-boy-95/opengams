//! Constrained nonlinear systems. The built-in solver works in the
//! space of free variables and equality rows. A root of that system
//! still has to satisfy the bounds and all inequalities of the model.
use super::{Candidate, System, TOL, newton};
use crate::ast::Solve;
use crate::error::{Result, decided};
use crate::generate::{Problem, residual::ulp};
use crate::results::Solution;
use std::collections::BTreeMap;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Verdict {
    Solved,
    Violated,
    UnverifiedSlope,
    Uncertain,
    Undefined,
}

pub(super) fn solved(p: &Problem, x: &[f64]) -> Result<bool> {
    Ok(check(p, x)? == Verdict::Solved)
}

fn check(p: &Problem, x: &[f64]) -> Result<Verdict> {
    if x.len() != p.cols.len() || !x.iter().all(|v| v.is_finite()) {
        return Ok(Verdict::Undefined);
    }
    if p.cols
        .iter()
        .zip(x)
        .any(|(v, &a)| (v.lo - a).max(a - v.up) > TOL)
    {
        return Ok(Verdict::Violated);
    }
    let mut verdict = Verdict::Solved;
    for r in &p.rows {
        if r.sense == "n" {
            // A free inequality still has a domain. A singular derivative
            // alone (for example sqrt(0)) does not make its value undefined.
            // Generation can have certified or deferred a constant row
            // using bounds of columns that are no longer in the solver.
            // Only definedness remains to check here. Decisions::solve
            // restores the sense and vetoes an undecided optimum.
            if (r.interval(x).is_none() && !crate::proof::defined_affine(&r.expression))
                || (r.affine.is_none() && crate::tape::enclosure::original(&r.folded, x).is_none())
            {
                if r.affine.is_none()
                    && crate::algebra::activity::value(&r.folded, x, r.line).is_err()
                {
                    return Ok(Verdict::Undefined);
                }
                return Ok(Verdict::Uncertain);
            }
            continue;
        }
        let Some(at) = r.evaluate(x) else {
            return Ok(Verdict::Undefined);
        };
        // Only the interval of the equation as written judges a root. A
        // large cancelled offset can leave the solver's reported activity
        // far from zero.
        let Some([lo, hi]) = crate::proof::written_range(p, r, x) else {
            return Ok(Verdict::Uncertain);
        };
        let holds = |tol: f64| (r.sense == "l" || lo >= -tol) && (r.sense == "g" || hi <= tol);
        if holds(0.) {
            continue;
        }
        let Some(mut grad) = crate::mcp::gradient::slopes(r, x) else {
            return Ok(Verdict::UnverifiedSlope);
        };
        let allowed = |terms: &BTreeMap<usize, f64>| {
            let norm = terms.values().fold(0f64, |m, g| m.max(g.abs()));
            let unit = terms.keys().fold(TOL, |m, &j| m.max(1e-9 * x[j].abs()));
            if norm > 0. && norm < 1. {
                TOL.min(norm * unit)
            } else {
                TOL
            }
        };
        let seen = allowed(&at.gradient);
        // Only a slope of the written row widens the tolerance. From one
        // on, a larger slope changes nothing.
        let sure = grad.terms.iter().filter(|(j, _)| !grad.unsure.contains(j));
        let mut most = sure.fold(0f64, |m, (_, g)| m.max(g.abs()));
        for j in grad.unsure.clone() {
            if most < 1. && grad.terms[&j].abs() > most {
                grad.settle(r, x, j);
                most = most.max(grad.terms[&j].abs());
            }
        }
        let last: f64 = grad
            .terms
            .iter()
            .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up)
            .map(|(&j, g)| g.abs() * ulp(x[j]))
            .sum::<f64>()
            + r.hidden(x, [lo, hi]);
        // Preserve the absolute check for genuine constants and flat
        // points. A spurious nonzero solver slope cannot invoke it.
        let flat = grad.terms.values().all(|g| *g == 0.);
        let allowed = if crate::mcp::certificate::constant(p, &r.expression) {
            // The slope of a fixed column says nothing about the residual.
            TOL
        } else if flat && !at.gradient.is_empty() {
            0.
        } else {
            allowed(&grad.terms)
        };
        if !holds(allowed) {
            // The solver converged on a slope that the row as written does
            // not have.
            if holds(seen) || holds(TOL) && crate::mcp::gradient::misled_by(p, r, x) {
                return Ok(Verdict::UnverifiedSlope);
            }
            let disjoint = (r.sense != "l" && hi < -allowed) || (r.sense != "g" && lo > allowed);
            if disjoint && !holds(allowed + last) {
                return Ok(Verdict::Violated);
            }
            verdict = Verdict::Uncertain;
        }
    }
    Ok(verdict)
}

/// A correction of a tiny column can be large relative to the column
/// and still be rounding in every row that uses it. Keep the point that
/// already passed the checks only if both sets of reported levels agree.
fn rounding(p: &Problem, x: &[f64], root: &[f64]) -> bool {
    const ROUND: f64 = 32. * f64::EPSILON;
    let close = |a: f64, b: f64| {
        a.is_finite() && b.is_finite() && (a - b).abs() <= 1e-10_f64.max(ROUND * a.abs())
    };
    if !x
        .iter()
        .zip(root)
        .zip(&p.cols)
        .all(|((&a, &b), v)| v.lo <= a && a <= v.up && close(a, b))
    {
        return false;
    }
    for row in &p.rows {
        let Some(at) = row.evaluate(x) else {
            return false;
        };
        let Ok(next) = row.residual(root) else {
            return false;
        };
        if !close(at.value + row.rhs, next + row.rhs) {
            return false;
        }
        let mut size = 0_f64;
        let mut change = 0.;
        for (&j, &g) in at.gradient.iter() {
            size = size.max((g * x[j]).abs());
            change += (g * (x[j] - root[j])).abs();
        }
        if !size.is_finite() || change > ROUND * size || (next - at.value).abs() > ROUND * size {
            return false;
        }
    }
    true
}

/// Move a solution closer to the exact one, if the check is too coarse for
/// the units of the model. Without one the verdict is withheld.
fn refine(p: &Problem, line: usize, result: &mut Solution) {
    let x = &result.primal;
    if !newton::coarse(p, x) {
        return;
    }
    let rows = || p.rows.iter().filter(|r| r.sense == "e");
    let mut start = x.clone();
    for (x, v) in start.iter_mut().zip(&p.cols) {
        *x = x.max(v.lo).min(v.up);
    }
    if let Some((root, steps)) = newton::beside(p, rows(), line, start, x) {
        // A rough point must still get the chance to improve.
        if rounding(p, x, &root) && !newton::rough(p, x, rows()) {
            return;
        }
        if solved(p, &root).unwrap_or(false) {
            result.primal = root;
            result.iterations = result.iterations.saturating_add(steps);
        }
    }
    if newton::rough(p, &result.primal, rows()) {
        (result.model_status, result.solve_status) = (7, 4);
        result.message = newton::ROUGH.into();
    }
}

pub(super) fn levels(p: &Problem, x: &[f64]) -> Vec<f64> {
    p.rows
        .iter()
        .map(|r| r.residual(x).map_or(crate::arithmetic::UNDF, |v| v + r.rhs))
        .collect()
}

pub(crate) fn builtin(p: &Problem, s: &Solve, remaining: Option<(i32, f64)>) -> Result<Solution> {
    let mut equations = Problem {
        mcp_columns: Vec::new(),
        omitted: p.omitted.clone(),
        cols: p.cols.clone(),
        rows: p.rows.iter().filter(|r| r.sense == "e").cloned().collect(),
        options: p.options.clone(),
        ipopt: p.ipopt.clone(),
        left_out: Vec::new(),
    };
    if let Some((iterations, seconds)) = remaining {
        equations
            .options
            .insert("iterlim".into(), iterations as f64);
        equations.options.insert("reslim".into(), seconds);
    }
    for v in &mut equations.cols {
        if v.lo > v.up {
            return Ok(Solution {
                solver: "mcp".into(),
                model_status: 5,
                solve_status: 1,
                ..Default::default()
            });
        }
        if v.lo != v.up {
            v.initial = v.initial.max(v.lo).min(v.up);
            (v.lo, v.up) = (f64::NEG_INFINITY, f64::INFINITY);
        }
    }
    let mut result = crate::mcp::search(&equations, s, "mcp")?;
    result.duals.clear();
    result.reduced.clear();
    if result.model_status == 1 {
        (result.model_status, result.solve_status) = match check(p, &result.primal)? {
            Verdict::Solved => (16, 1),
            Verdict::Uncertain | Verdict::UnverifiedSlope => (7, 4),
            Verdict::Violated => (5, 1),
            Verdict::Undefined => (12, 5),
        };
        if result.model_status == 16 {
            refine(p, s.line, &mut result);
        }
    }
    if !result.primal.is_empty() {
        result.levels = levels(p, &result.primal);
    }
    Ok(result)
}

pub(super) fn finish(
    p: &Problem,
    s: &Solve,
    session: &mut System,
    c: Candidate,
    automatic: bool,
) -> Result<Solution> {
    let (model_status, solve_status) = match c.status {
        0 | 1 | 6 => match check(p, &c.primal)? {
            Verdict::Solved => (16, 1),
            Verdict::UnverifiedSlope => (7, 4),
            _ if c.status == 1 => (7, 4),
            _ => (12, 4),
        },
        -1 => (12, 2),
        5 | -4 | -5 => (12, 3),
        -10 => (14, 6),
        -13 => (12, 5),
        2 => (5, 1),
        _ => (12, 4),
    };
    let mut iterations = session.iterations;
    let left = session.limit.iterations.saturating_sub(iterations);
    let seconds = session.remaining();
    if automatic
        && model_status != 16
        && solve_status != 3
        && p.rows.len() <= 500
        && left > 0
        && seconds > 0.
        && let Some(mut next) = decided(builtin(p, s, Some((left, seconds))))?
    {
        iterations = iterations.saturating_add(next.iterations);
        if next.model_status == 16 {
            next.iterations = iterations;
            return Ok(next);
        }
    }
    let mut result = Solution {
        solver: "ipopt".into(),
        model_status,
        solve_status,
        iterations,
        ..Default::default()
    };
    if c.status == -10 {
        result.message = super::TOO_FEW.into();
    }
    if (solve_status != 5 || session.iterations != 0) && c.primal.iter().all(|v| v.is_finite()) {
        result.primal = c.primal;
        if model_status == 16 {
            refine(p, s.line, &mut result);
        }
        result.levels = levels(p, &result.primal);
    }
    if result.model_status == 5 {
        (result.model_status, result.solve_status) = session.infeasibility(p, &result.primal)?;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn rounding_is_relative_to_each_equation() {
        if !opengams_native::precise::available() {
            return;
        }
        for (row, stays) in [
            ("x+y=e=100", true),
            ("x=e=0", false),
            ("1e5*x+y=e=100", false),
        ] {
            let source = format!(
                "variables x,y; equations e,f; e..{row}; f..y=e=100;
                 x.l=1e-13; y.l=100; model m/all/; option cns=mcp; solve m using cns;"
            );
            let out = run(&Job {
                source,
                ..Job::default()
            });
            let solved = &out["solves"][0];
            assert_eq!(solved["model_status"], 16, "{solved}");
            assert_eq!(solved["primal"][0] == 1e-13, stays, "{solved}");
        }
    }

    #[test]
    fn nearly_parallel_tiny_equations_still_reach_their_solution() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // Regular, but the second row differs from the first by 1e-6 only.
        // Damped steps hardly move along that direction and stay 1 % off.
        for (unit, off) in [("1e-7", 0.01), ("1e-6", 0.01), ("1e-7", 0.002)] {
            let source = format!(
                "variables p1,p2,q; equations e1,e2,e3; e1..{unit}*(4*p1+3*p2)=e={unit}*7;
                 e2..{unit}*(4*p1+3*(1+1e-6)*p2)=e={unit}*(7+3e-6); e3..q=e={unit}*p1;
                 p1.l=1+{off}; p2.l=1-{off}*4/3; q.l={unit}; model m/all/; solve m using cns;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 16, "{out}");
            let p1 = s["primal"][0].as_f64().unwrap();
            assert!((p1 - 1.).abs() < 1e-6, "{out}");
        }
    }

    #[test]
    fn recheck_bounds_and_remaining_inequalities() {
        for (restriction, expected) in [
            ("x.lo=0;", 16),
            ("x.up=1;", 5),
            ("x.lo=0; equation b; b..x=l=1;", 5),
        ] {
            let out = run(&Job {
                source: format!(
                    "variable x; equation e; e..x=e=2; {restriction} model m/all/; option cns=mcp; solve m using cns;"
                ),
                ..Default::default()
            });
            let record = &out["solves"][0];
            assert_eq!(record["model_status"], expected, "{out}");
            assert_eq!(record["solver"], "mcp");
            assert!(record["duals"].as_array().unwrap().is_empty());
            assert!(record["reduced_costs"].as_array().unwrap().is_empty());
        }
    }
    #[test]
    fn a_verdict_that_cannot_be_given_is_a_status_and_the_program_goes_on() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // Armington demand at prices whose lower bounds rule out a solution.
        let out = run(&Job {
            source: "Set r /a,b/, g /x,m/; Alias (r,s); Parameter sig(g) /x 2, m 4/, d(g,r,s), t(g,r,s), th(g,r,s), w(g,r), mu(g,s), i0(s);
                d(g,r,s) = 10 + 5*ord(g)*ord(r) - 3*ord(s) + 20$sameas(r,s); w(g,r) = sum(s, d(g,r,s)); i0(s) = sum((g,r), d(g,r,s));
                th(g,r,s) = d(g,r,s)/sum(r.local, d(g,r,s)); mu(g,s) = sum(r, d(g,r,s))/i0(s); t(g,r,s) = 0; t(g,'b','a') = 0.3;
                Variables p(g,r), pc(g,s), inc(s), c(g,s), tb(s); Equations mk(g,r), cpi(g,s), bud(s), dem(g,s), num;
                cpi(g,s).. pc(g,s) =e= sum(r, th(g,r,s)*(p(g,r)*(1+t(g,r,s)))**(1-sig(g)))**(1/(1-sig(g)));
                dem(g,s).. pc(g,s)*c(g,s) =e= mu(g,s)*inc(s);
                bud(s)$(ord(s) = 1).. inc(s) =e= sum(g, p(g,s)*w(g,s)) + tb.l(s) + sum((g,r), t(g,r,s)*p(g,r)*th(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+t(g,r,s))))**sig(g));
                mk(g,r).. w(g,r) =e= sum(s, th(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+t(g,r,s))))**sig(g));
                num.. p('x','a') =e= 1; tb.l(s) = i0(s) - sum(g, w(g,s));
                p.lo(g,r) = 1; pc.lo(g,s) = .001; p.l(g,r) = 1; pc.l(g,s) = 1; inc.l(s) = i0(s); c.l(g,s) = mu(g,s)*i0(s);
                Model m /all/; solve m using cns; Scalar after; after = m.modelstat;"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["solves"][0]["model_status"], 7,
            "{}",
            out["unsupported"]
        );
        assert_eq!(out["solves"][0]["solve_status"], 4);
        assert_eq!(out["state"]["params"]["after"]["records"][0][1], 7.);
    }
    #[test]
    fn a_failed_step_leaves_the_model_to_the_next_solver() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; x.lo=-2;x.up=2;x.l=1.264;y.lo=0;y.l=1.302; equations e,o;
                e..max(y,x)=l=0.3; o..z=e=sqrt(y)+y/y; model m/all/; solve m using dnlp min z; scalar after; after=1;"
                .into(),
            ..Default::default()
        });
        assert!(out["unsupported"].is_null(), "{out}");
        assert_eq!(out["state"]["params"]["after"]["records"][0][1], 1.);
    }
    #[test]
    fn functions_without_a_written_slope_keep_their_verdict() {
        if !opengams_native::precise::available() {
            return;
        }
        let solve = |term: &str, kind: &str, start: f64| {
            let rows = if kind == "mcp" { "e.p" } else { "e" };
            let out = run(&Job {
                source: format!(
                    "positive variable p; equation e; p.l={start}; p.up=8;
                     e.. {term}=e=0; model m /{rows}/;
                     option {kind}=mcp; solve m using {kind};"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            (s["model_status"].as_u64(), s["primal"][0].as_f64())
        };
        for (kind, status) in [("mcp", 1), ("cns", 16)] {
            for term in [
                "max(p,0.5)-2",
                "log10(p)-log10(2)",
                "arctan(p)-arctan(2)",
                "errorf(p)-errorf(2)",
                "sinh(p)-sinh(2)",
                "gamma(p+1)-2",
                "0.3*signpower(p,1.5)-0.3*2**1.5",
            ] {
                let (model, value) = solve(term, kind, 1.5);
                assert_eq!(model, Some(status), "{kind} {term}");
                assert!((value.unwrap() - 2.).abs() < 1e-5, "{kind} {term}");
            }
            // The solution is p = 1, but binary64 sees another slope.
            for term in ["p", "sqr(p)", "arctan(p)*4/pi", "log2(1+p)", "max(p,0.1)"] {
                let source = format!("1e-8*({term}-1)+(1e16+1-1e16-1)*p");
                let (model, value) = solve(&source, kind, 0.5);
                assert!(
                    model == Some(7)
                        || model == Some(status) && (value.unwrap() - 1.).abs() <= 1e-5,
                    "{kind} {term} {model:?} {value:?}"
                );
            }
        }
    }
    #[test]
    fn both_solvers_share_the_iteration_budget() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let source = "variable x; x.lo=-2;x.up=2;x.l=0.08271801336593487; equation e; e.. ((1+x)-1)/(-1.6452231070961885) =e= -1.6452231070961885; option iterlim=10; model m/all/; solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["solver"], "ipopt", "{out}");
        assert_eq!(out["solves"][0]["model_status"], 5);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 10.);
    }
}
