//! Two-phase simplex. The floating-point search produces a candidate.
//! As with HiGHS, the caller must independently verify every claim.
mod form;
mod tableau;
use crate::arithmetic::compensated;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::results::Solution;
use form::Form;
use num_rational::BigRational;
use num_traits::ToPrimitive;
use std::time::Instant;
use tableau::{Budget, Stop, Tableau};

pub(super) fn levels(p: &Problem, x: &[f64]) -> Option<Vec<f64>> {
    p.rows
        .iter()
        .map(|row| {
            let level = compensated(row.affine.as_ref()?.ordered().map(|(j, a)| a * x[j]));
            level.is_finite().then_some(super::clean(level, 1e-15))
        })
        .collect()
}

fn extract(p: &Problem, form: &Form, t: &Tableau) -> Option<Solution> {
    let mut structure = vec![0.; form.scales.len()];
    for (row, &j) in t.rows.iter().zip(&t.basis) {
        if let Some(value) = structure.get_mut(j) {
            *value = super::clean(row[t.width], 1e-15) / form.scales[j];
        }
    }
    let mut x = vec![];
    for v in &form.variables {
        let mut value = v.shift;
        let mut size = v.shift.abs();
        for &(j, m) in &v.terms {
            let change = m * structure[j];
            value += change;
            size = size.max(change.abs());
        }
        x.push(super::clean(value, 1e-14 * size));
    }
    let mut duals = vec![0.; p.rows.len()];
    if let Some((i, coefficient)) = form.definition {
        let r = &p.rows[i];
        // Sum the binary products exactly before a single rounding, as
        // in math.fsum. The objective offset can dwarf the other terms.
        let mut total = BigRational::from_float(r.rhs)?;
        for (j, a) in r.affine.as_ref()?.ordered() {
            if j != 0 {
                total -= BigRational::from_float(a * x[j])?;
            }
        }
        x[0] = total.to_f64()? / coefficient + 0.;
        duals[i] = 1. / coefficient;
    }
    let norm = form.norm();
    if !t.rows.is_empty() && norm > 0. {
        for (r, &v) in form.rows.iter().zip(&t.costs[t.width + 1..]) {
            if v.abs() >= 1e-13
                && let Some(i) = r.source
            {
                duals[i] = form.sign * (-norm * v) / r.divisor;
            }
        }
    }
    assemble(p, x, duals)
}

fn assemble(p: &Problem, x: Vec<f64>, duals: Vec<f64>) -> Option<Solution> {
    if x.len() != p.cols.len() || x.is_empty() || duals.len() != p.rows.len() {
        return None;
    }
    let (mut reduced, mut size) = (vec![0.; x.len()], vec![0f64; x.len()]);
    reduced[0] = 1.;
    size[0] = 1.;
    for (r, &d) in p.rows.iter().zip(&duals) {
        for (j, a) in r.affine.as_ref()?.ordered() {
            let term = d * a;
            reduced[j] -= term;
            size[j] = size[j].max(term.abs());
        }
    }
    for (v, c) in reduced.iter_mut().zip(size) {
        *v = super::clean(*v, 1e-12 * c);
    }
    if !x
        .iter()
        .chain(&duals)
        .chain(&reduced)
        .all(|v| v.is_finite())
    {
        return None;
    }
    Some(Solution {
        solver: "simplex".into(),
        model_status: 1,
        solve_status: 1,
        objective: Some(x[0]),
        levels: levels(p, &x)?,
        primal: x,
        duals,
        reduced,
        ..Default::default()
    })
}

/// The solver's feasibility test allows relative error only on
/// variables which can still move in the required direction.
pub(super) fn feasible(p: &Problem, x: &[f64], tolerance: f64, integer: bool) -> Option<bool> {
    if x.len() != p.cols.len() {
        return Some(false);
    }
    let mut clipped = x.to_vec();
    for (a, v) in clipped.iter_mut().zip(&p.cols) {
        if !a.is_finite() || integer && v.integer && (*a - a.round()).abs() > 1e-6 {
            return Some(false);
        }
        if (v.lo - *a).max(*a - v.up) > tolerance {
            let at = a.max(v.lo).min(v.up);
            if (*a - at).abs() > 1e-9 * a.abs().max(at.abs()) {
                return Some(false);
            }
            *a = at;
        }
    }
    let x = &clipped;
    for r in &p.rows {
        if r.sense == "n" {
            continue;
        }
        let a = r.affine.as_ref()?;
        let mut residual = a.value(x)?;
        let size = crate::proof::RowSlack::new(p, r, x, integer)?;
        if 1e-13 * size.peak > tolerance {
            let [lo, hi] = r.interval(x)?;
            residual = if r.sense == "g" || r.sense == "e" && -lo > hi {
                lo
            } else {
                hi
            };
        }
        if !residual.is_finite() {
            return Some(false);
        }
        let violation = match r.sense {
            "g" => -residual,
            "l" => residual,
            _ => residual.abs(),
        };
        if violation > size.allowed(tolerance, residual > 0.)
            && !crate::proof::holds_as_written(r, x)
        {
            return Some(false);
        }
    }
    Some(true)
}

fn dual_feasible(p: &Problem, f: &Form, out: &Solution, strict: bool) -> bool {
    let largest = out.duals.iter().map(|d| d.abs()).fold(1., f64::max);
    let mut scales = vec![0f64; p.cols.len()];
    for ((r, &d), &level) in p.rows.iter().zip(&out.duals).zip(&out.levels) {
        let Some(a) = &r.affine else {
            return false;
        };
        let mut norm = r.rhs.abs().max(1.);
        for (j, v) in a.ordered() {
            scales[j] = scales[j].max((v * d).abs());
            norm = norm.max(v.abs());
        }
        let sign = match r.sense {
            "l" => 1.,
            "g" => -1.,
            _ => continue,
        };
        if sign * f.sign * d > 1e-9 * largest
            || sign * (r.rhs - level) > 1e-6 * norm && d.abs() > 1e-7 * largest
        {
            return false;
        }
    }
    for (j, v) in p.cols.iter().enumerate() {
        if v.lo == v.up || j == 0 && f.definition.is_some() {
            continue;
        }
        let x = out.primal[j];
        let at_lo = v.lo.is_finite() && x <= v.lo + 1e-7 * v.lo.abs().max(1.);
        let at_up = v.up.is_finite() && x >= v.up - 1e-7 * v.up.abs().max(1.);
        let margin = out.reduced[j] * f.sign;
        let tight = 1e-15f64.max(1e-12 * scales[j]);
        if at_lo != at_up {
            let improvement = if at_lo { -margin } else { margin };
            let span = if v.lo.is_finite() && v.up.is_finite() {
                v.up - v.lo
            } else {
                1.
            };
            if improvement > 1e-12f64.max(1e-10 * scales[j]) || improvement * span > tight {
                return false;
            }
        } else if !at_lo
            && margin.abs()
                > if strict {
                    tight
                } else {
                    1e-11f64.max(1e-8 * scales[j])
                }
        {
            return false;
        }
    }
    true
}

fn exit(stop: Stop, phase_one: bool, iterations: i32) -> Solution {
    let interrupted = if phase_one { 6 } else { 7 };
    let (model_status, solve_status) = match stop {
        Stop::Iterations => (interrupted, 2),
        Stop::Time => (interrupted, 3),
        Stop::Infeasible => (4, 1),
        Stop::Unbounded if !phase_one => (3, 1),
        _ => (7, 4),
    };
    Solution {
        solver: "simplex".into(),
        iterations,
        model_status,
        solve_status,
        ..Default::default()
    }
}

pub(crate) fn search(p: &Problem, s: &Solve) -> Result<Solution> {
    let mut budget = Budget {
        started: Instant::now(),
        seconds: p.options.get("reslim").copied().unwrap_or(60.),
        limit: p.options.get("iterlim").copied().unwrap_or(100000.) as i32,
        used: 0,
    };
    let Some(form) = Form::build(p, s)? else {
        return Ok(exit(Stop::Infeasible, true, 0));
    };
    let mut t = Tableau::start(&form)
        .ok_or_else(|| Diagnostic::gap(s.line, "simplex tableau exceeds cell limit"))?;
    if form.rows.is_empty() {
        let norm = form.norm();
        if norm > 0. && form.cost.iter().any(|a| a / norm < -1e-9) {
            return Ok(exit(Stop::Unbounded, false, 0));
        }
    } else {
        if let Err(stop) = t.phase_one(&form, &mut budget) {
            return Ok(exit(stop, true, budget.used));
        }
        if let Err(stop) = t.minimize(&mut budget, 1e-9) {
            return Ok(exit(stop, false, budget.used));
        }
    }
    let candidate = |t: &Tableau| {
        extract(p, &form, t).ok_or_else(|| Diagnostic::gap(s.line, "invalid simplex candidate"))
    };
    let mut out = candidate(&t)?;
    if !form.rows.is_empty()
        && budget.used < budget.limit
        && t.costs[..t.width].iter().any(|&v| v < -1e-16)
        && !dual_feasible(p, &form, &out, true)
    {
        if let Err(stop) = t.minimize(&mut budget, 1e-16) {
            return Ok(exit(stop, false, budget.used));
        }
        out = candidate(&t)?;
    }
    out.iterations = budget.used;
    if !feasible(p, &out.primal, 1e-5, false)
        .ok_or_else(|| Diagnostic::gap(s.line, "uncertain simplex row activity"))?
    {
        out.model_status = 6;
        out.solve_status = 4;
        if !form.rows.is_empty() {
            out.duals.clear();
            out.reduced.clear();
        }
    } else if !dual_feasible(p, &form, &out, false) {
        out.model_status = 7;
        out.solve_status = 4;
    }
    Ok(out)
}

/// A conflicting LP verdict can be retried on the exact coefficients
/// of the original model. Accept an improving ray only with an exact
/// feasible base and a direction checked on every original row.
fn settle(p: &Problem, s: &Solve, out: &Solution, seconds: f64) -> Option<Solution> {
    use crate::proof::exact_lp::{self, Verdict};
    // A built-in retry has a tighter row limit than checking the
    // direction of an external solver's ray in a narrow problem.
    if p.rows.len() > 250 && out.model_status != 3 {
        return None;
    }
    let exact = exact_lp::solve(p, s.maximize, seconds)?;
    let mut result = match exact.verdict {
        Verdict::Infeasible if out.model_status == 4 => exit(Stop::Infeasible, true, 0),
        Verdict::Infeasible => return None,
        Verdict::Unbounded { base } => {
            if base.len() != p.cols.len() {
                return None;
            }
            exit(Stop::Unbounded, false, 0)
        }
        Verdict::Optimal { .. } if p.rows.len() > 250 => return None,
        Verdict::Optimal { point, duals } => {
            let to_float = |v: Vec<BigRational>| {
                v.iter()
                    .map(ToPrimitive::to_f64)
                    .collect::<Option<Vec<f64>>>()
            };
            let result = assemble(p, to_float(point)?, to_float(duals)?)?;
            if !feasible(p, &result.primal, 1e-5, false)? {
                return None;
            }
            crate::proof::verify_export(p, &result, s.maximize, s.line).ok()?;
            result
        }
    };
    // A retry can only replace the reported point if it certifies
    // the very same problem. Otherwise retain the first solver's
    // diagnostics and withdraw its claim.
    if crate::proof::changed(p, &result.primal).ok()? {
        return None;
    }
    result.iterations =
        if matches!(out.model_status, 3 | 4) && result.model_status == out.model_status {
            out.iterations
        } else {
            out.iterations.saturating_add(exact.iterations)
        };
    Some(result)
}

pub(super) fn verified(p: &Problem, s: &Solve) -> Result<Solution> {
    use crate::proof::certificate::Certificate;
    let started = Instant::now();
    let mut out = search(p, s)?;
    let certified = match out.model_status {
        1 => {
            out.objective
                .and_then(|z| Certificate::new(p, s.maximize, z))
                .and_then(|cert| cert.lp(p, &mut out))
                .is_some()
                && crate::proof::verify_export(p, &out, s.maximize, s.line).is_ok()
        }
        3 => false,
        4 => Certificate::new(p, s.maximize, 0.).is_some_and(|cert| cert.infeasible()),
        7 if out.solve_status == 4 => false,
        _ => return Ok(out),
    };
    if !certified {
        let left =
            p.options.get("reslim").copied().unwrap_or(60.) - started.elapsed().as_secs_f64();
        if let Some(result) = settle(p, s, &out, left) {
            out = result;
        } else {
            out.model_status = 7;
            out.solve_status = 4;
        }
    }
    if matches!(out.model_status, 1 | 3 | 4) && crate::proof::changed(p, &out.primal)? {
        out.model_status = 7;
        out.solve_status = 4;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn discarded_retry_keeps_first_point_and_derivatives() {
        let source = "variable x;x.up=1e12;equation e;e..x=g=((1e16+1)-1e16)*(1-x);model m/all/;option lp=simplex;solve m using lp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
        assert_eq!(record["primal"], json!([0.]));
        assert_eq!(record["duals"], json!([1.]));
    }
    #[test]
    fn exact_dual_bound_survives_rounding_a_large_multiplier() {
        let source = "positive variables x,y; variable z; equations f,c; f..z=e=y;c..x+1e-11*y=l=1;model m/all/;option lp=simplex;solve m using lp max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["objective"], 1e11);
    }

    #[test]
    fn decimal_slopes_can_disprove_a_float_optimum() {
        let source = "positive variables x,y; x.lo=1e14;y.lo=1e14;x.up=1e14+1000;y.up=1e14+1000;variable z; equations o,e; o..z=e=1000*x-1000.0000000001*y; e..x=e=y;model m/all/;m.optca=1e-9;m.optcr=0;option lp=simplex;solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["objective"], -10000.0000001);
        assert_eq!(record["primal"][1], 100000000001000.);
    }

    #[test]
    fn exact_intersection_far_along_two_nearly_parallel_rows() {
        let source = "positive variables x,y; variable z; equations o,e,f; o..z=e=0; e..x=e=y; f..1000*x-1000.0000000001*y=e=-1; model m/all/; option lp=simplex; solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["primal"], json!([0., 1e10, 1e10]));
    }

    #[test]
    fn small_slope_exposes_rounding_in_the_equation_offset() {
        let src = "variables x,z; x.lo=-2;x.up=2; equations a,b; a..1e-16*x=e=-0.8430026786836033; b..z=e=x; model m/all/; option lp=simplex; solve m using lp min z;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
    }
    #[test]
    fn exact_ray_and_inconsistent_constraints() {
        for (restriction, expected) in [("", 3), ("equation b; b..x=l=0;", 4)] {
            let source = format!(
                "variables x,z; equations a,c; a..x=g=1;c..z=e=x; {restriction} model m/all/;option lp=simplex;solve m using lp max z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], expected, "{out}");
        }
    }
    #[test]
    fn signs_bounds_and_free_columns() {
        let source = "variables x, y, z; x.lo=-2;x.up=2;y.up=7; equations a,b,c; a..x+y=l=4;b..y=g=1;c..z=e=3*x+2*y; model m/all/; option lp=simplex; solve m using lp max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["solver"], "simplex", "{out}");
        assert_eq!(r["model_status"], 1, "{out}");
        assert_eq!(r["primal"], json!([10., 2., 2.]));
        assert_eq!(r["duals"], json!([2., 0., 1.]));
    }
    #[test]
    fn rejected_scaled_point_carries_no_optimality_claim() {
        let source = "variables x,z; x.lo=-2;x.up=2; equations a,b; a..1e100*x=e=1;b..z=e=x; model m/all/; option lp=simplex; solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 6, "{out}");
        assert_eq!(r["solve_status"], 4);
        assert!(r["duals"].as_array().unwrap().is_empty());
    }
}
