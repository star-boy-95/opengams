//! Constrained nonlinear systems. The built-in solver works in the
//! space of free variables and equality rows. A root of that system
//! still has to satisfy the bounds and all inequalities of the model.
use super::{Candidate, System, TOL};
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::{Problem, residual::ulp};
use crate::results::Solution;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Verdict {
    Solved,
    Violated,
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
                return Err(Diagnostic::gap(r.line, "cannot enclose free CNS equation"));
            }
            continue;
        }
        let Some(at) = r.evaluate(x) else {
            return Ok(Verdict::Undefined);
        };
        // The gradient sets the scale. Only the interval of the
        // equation as written judges a root. A large cancelled offset
        // can leave the solver's reported activity far from zero.
        let [lo, hi] = crate::proof::written_range(p, r, x)
            .ok_or_else(|| Diagnostic::gap(r.line, "cannot enclose original CNS equation"))?;
        let (mut norm, mut unit, mut last) = (0f64, TOL, 0f64);
        let exact = lo == 0. && hi == 0.;
        for (&j, &g) in at.gradient.iter() {
            // Only a slope of the written row widens the tolerance.
            if !exact && g.abs() > norm {
                norm = norm.max(r.lost_slope(x, j, g).unwrap_or(g.abs()));
            }
            unit = unit.max(1e-9 * x[j].abs());
            if p.cols[j].lo != p.cols[j].up {
                last += g.abs() * ulp(x[j]);
            }
        }
        let allowed = if norm > 0. && norm < 1. {
            TOL.min(norm * unit)
        } else {
            TOL
        };
        let holds = |tol: f64| (r.sense == "l" || lo >= -tol) && (r.sense == "g" || hi <= tol);
        if !holds(allowed) {
            let disjoint = (r.sense != "l" && hi < -allowed) || (r.sense != "g" && lo > allowed);
            if disjoint && !holds(allowed + last) {
                return Ok(Verdict::Violated);
            }
            verdict = Verdict::Uncertain;
        }
    }
    Ok(verdict)
}

fn levels(p: &Problem, x: &[f64]) -> Vec<f64> {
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
    let mut result = crate::mcp::solve(&equations, s, "mcp")?;
    result.duals.clear();
    result.reduced.clear();
    if !result.primal.is_empty() {
        result.levels = levels(p, &result.primal);
    }
    if result.model_status == 1 {
        (result.model_status, result.solve_status) = match check(p, &result.primal)? {
            Verdict::Solved => (16, 1),
            Verdict::Uncertain => (7, 4),
            Verdict::Violated => (5, 1),
            Verdict::Undefined => (12, 5),
        };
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
        0 | 1 | 6 if check(p, &c.primal)? == Verdict::Solved => (16, 1),
        -1 => (12, 2),
        5 | -4 | -5 => (12, 3),
        -10 => (14, 6),
        -13 => (12, 5),
        1 => (7, 4),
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
    {
        let mut next = builtin(p, s, Some((left, seconds)))?;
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
    if (solve_status != 5 || session.iterations != 0) && c.primal.iter().all(|v| v.is_finite()) {
        result.levels = levels(p, &c.primal);
        result.primal = c.primal;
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
    fn a_slope_lost_to_cancellation_does_not_confirm_a_root() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // The only root is p = 1. Binary64 sees the slope -1.
        for term in ["p", "sqr(p)"] {
            let out = run(&Job {
                source: format!(
                    "variable p; equation e; p.l=0.5; p.lo=0;
                     e.. 1e-8*({term}-1)+(1e16+1-1e16-1)*p=e=0;
                     model m/e/; solve m using cns;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            let level = result["primal"][0].as_f64().unwrap_or(0.);
            assert!(
                result["model_status"] != 16 || (level - 1.).abs() < 1e-3,
                "{out}"
            );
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
