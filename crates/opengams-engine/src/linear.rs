//! Convert a generated model to the solver's units and independently check
//! the result in original units before exposing the solution to statements.
mod branch;
mod simplex;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::proof::certificate::{Certificate, small_problem};
use crate::results::Solution;
use crate::scaling;
use num_traits::ToPrimitive;
use opengams_native::{Limits, Linear};

fn clean(x: f64, tol: f64) -> f64 {
    if x.abs() < tol { 0.0 } else { x }
}

pub fn solve(p: &Problem, s: &Solve, requested: &str) -> Result<Solution> {
    let integer = s.kind == "mip";
    if requested == "simplex" && integer || requested == "bnb" && !integer {
        return Err(Diagnostic::gap(
            s.line,
            "incompatible built-in linear solver",
        ));
    }
    let builtin = matches!(requested, "simplex" | "bnb")
        || requested == "auto" && (scaling::needs_builtin(p) || !opengams_native::HAS_HIGHS);
    if builtin {
        return if integer {
            branch::solve(p, s)
        } else {
            simplex::verified(p, s)
        };
    }
    let out = external(p, s)?;
    if requested == "auto"
        && (out.model_status == 13 || out.model_status == 7 && out.solve_status == 4)
        && small_problem(p)
    {
        let second = if integer {
            branch::solve(p, s)?
        } else {
            simplex::verified(p, s)?
        };
        if out.model_status == 13 || matches!(second.model_status, 1 | 3 | 4 | 10) {
            return Ok(second);
        }
    }
    Ok(out)
}

fn unproven(out: &mut Solution) {
    out.model_status = 7;
    out.solve_status = 4;
    out.bound = None;
    out.gap = None;
}

/// Check a solver's negative verdict independently. Exact elimination
/// operates on the continuous relaxation. Its infeasibility rules out
/// integer points too. A rational ray can take integral steps after
/// multiplying by a common denominator, provided its base is integral.
fn confirm_negative(p: &Problem, s: &Solve, claim: u8) -> bool {
    use crate::proof::exact_lp::{self, Verdict};
    let Some(certificate) = Certificate::new(p, s.maximize, 0.) else {
        return false;
    };
    if claim != 3 && certificate.infeasible() {
        return true;
    }
    if !small_problem(p) {
        return false;
    }
    let started = std::time::Instant::now();
    let seconds = p.options.get("reslim").copied().unwrap_or(60.).min(20.);
    if let Some(result) = exact_lp::solve(p, s.maximize, seconds) {
        match result.verdict {
            Verdict::Infeasible => return claim != 3,
            Verdict::Unbounded { base } => {
                if base.len() == p.cols.len()
                    && p.cols
                        .iter()
                        .zip(base)
                        .all(|(v, x)| !v.integer || x.is_integer())
                {
                    return claim == 3;
                }
            }
            Verdict::Optimal { .. } if claim == 3 => return false,
            _ => (),
        }
    }
    let left = seconds - started.elapsed().as_secs_f64();
    if left <= 0. || !p.cols.iter().any(|v| v.integer) {
        return false;
    }
    let mut check = p.clone();
    check.options.insert("reslim".into(), left);
    branch::solve(&check, s).is_ok_and(|out| out.model_status == claim)
}

fn external(p: &Problem, s: &Solve) -> Result<Solution> {
    let mut out = raw(p, s)?;
    if matches!(out.model_status, 3 | 4 | 10)
        && (crate::proof::changed(p, &[])? || !confirm_negative(p, s, out.model_status))
    {
        unproven(&mut out);
    }
    if out.model_status != 1 {
        return Ok(out);
    }
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    let z = out.objective.ok_or_else(|| gap("missing objective"))?;
    let proof = Certificate::new(p, s.maximize, z)
        .ok_or_else(|| gap("cannot reconstruct optimality certificate"))?;
    let confirmed = if p.cols.iter().any(|v| v.integer) {
        proof
            .mip(p, &mut out, |fixed| {
                let mut lp = p.clone();
                for (j, v) in lp.cols.iter_mut().enumerate() {
                    if v.integer
                        && let Some(x) = fixed
                    {
                        let val = x.get(j)?.round().to_f64()?;
                        v.lo = val;
                        v.up = val;
                    }
                    v.integer = false;
                }
                let mut candidate = raw(&lp, s).ok()?;
                if candidate.model_status != 1 {
                    return None;
                }
                Certificate::new(&lp, s.maximize, candidate.objective?)?.lp(&lp, &mut candidate)
            })
            .is_some()
    } else {
        proof.lp(p, &mut out).is_some()
    };
    if !confirmed {
        unproven(&mut out);
    } else if crate::proof::verify(p, &out, s.maximize, s.line).is_err() {
        // A certified bound does not certify the exported binary point.
        // Leave the primal available for diagnostics and an automatic retry.
        out.model_status = 13;
        out.solve_status = 4;
    }
    Ok(out)
}

fn raw(p: &Problem, s: &Solve) -> Result<Solution> {
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    let integer = p.cols.iter().any(|v| v.integer);
    if p.cols.is_empty() {
        return Err(gap("no objective column"));
    }
    let mut bounds = Vec::with_capacity(p.cols.len());
    for v in &p.cols {
        let (mut lo, mut up) = (v.lo, v.up);
        if v.integer {
            lo = (lo - 1e-9).ceil();
            up = (up + 1e-9).floor();
        }
        if lo > up + 1e-9 {
            return Ok(Solution {
                solver: "highs".into(),
                model_status: if integer { 10 } else { 4 },
                solve_status: 1,
                ..Default::default()
            });
        }
        if lo > up {
            lo = lo * 0.5 + up * 0.5;
            up = lo;
        }
        bounds.push((lo, up));
    }
    let scales = scaling::equilibrate(p, &bounds);
    let mut lp = Linear {
        maximize: s.maximize,
        starts: vec![0],
        ..Linear::default()
    };
    for (j, v) in p.cols.iter().enumerate() {
        let cs = scales.cols[j];
        lp.cost.push(if j == 0 { 1.0 / cs } else { 0.0 });
        lp.lower.push(bounds[j].0 * cs);
        lp.upper.push(bounds[j].1 * cs);
        lp.integer.push(i32::from(v.integer));
    }
    for (i, row) in p.rows.iter().enumerate() {
        let rs = scales.rows[i];
        let (lo, up) = if scales.shift.is_some_and(|(r, _)| i == r) {
            (0.0, 0.0)
        } else {
            row.bounds()
        };
        lp.row_lower.push(lo / rs);
        lp.row_upper.push(up / rs);
        let a = row
            .affine
            .as_ref()
            .ok_or_else(|| gap("nonlinear equation in a linear model"))?;
        for (&j, &x) in &a.terms {
            let value = x / (rs * scales.cols[j]);
            if value.abs() <= 1e-12 || !value.is_finite() {
                return Err(gap("nonzero coefficient would be lost in HiGHS"));
            }
            lp.indices.push(j as i32);
            lp.values.push(value);
        }
        lp.starts
            .push(i32::try_from(lp.indices.len()).map_err(|_| gap("too many LP coefficients"))?);
    }
    let option = |key: &str, fallback: f64| p.options.get(key).copied().unwrap_or(fallback);
    let limits = Limits {
        iterations: Some(option("iterlim", 100000.0) as i32),
        time: Some(option("reslim", 60.0)),
        nodes: p
            .options
            .get("nodlim")
            .filter(|&&v| v > 0.0)
            .map(|&v| v as i32),
        relative_gap: Some(option("optcr", 1e-6)),
        absolute_gap: Some(option("optca", 1e-9)),
        ..Default::default()
    };
    let c = lp.solve(&limits).map_err(gap)?;
    let (model_status, solve_status) = match c.status {
        7 => (1, 1),
        8 => (if integer { 10 } else { 4 }, 1),
        9 => (13, 1),
        10 => (3, 1),
        13 | 14 if c.primal.is_empty() => (14, if c.status == 13 { 3 } else { 2 }),
        _ => return Err(gap("unverified interrupted HiGHS result")),
    };
    let shift = scales.shift.map_or(0.0, |(_, x)| x);
    let mut out = Solution {
        solver: "highs".into(),
        solve_status,
        model_status,
        iterations: c.iterations,
        nodes: c.nodes.max(0),
        bound: c.bound.map(|v| v + shift),
        ..Default::default()
    };
    if model_status != 1 {
        return Ok(out);
    }
    if c.primal.len() != p.cols.len() {
        return Err(gap("HiGHS returned no primal solution"));
    }
    out.primal = c
        .primal
        .iter()
        .zip(&scales.cols)
        .map(|(&x, &scale)| clean(x, 1e-12) / scale)
        .collect();
    out.primal[0] += shift;
    let z = out.primal[0];
    out.objective = Some(z);
    if integer {
        out.gap = c.gap;
    } else {
        out.reduced = c
            .reduced
            .iter()
            .zip(&scales.cols)
            .map(|(&v, &k)| clean(v, 1e-10) * k)
            .collect();
        out.duals = c
            .duals
            .iter()
            .zip(&scales.rows)
            .zip(&p.rows)
            .map(|((&v, &k), r)| {
                if r.sense == "n" {
                    0.0
                } else {
                    clean(v, 1e-11) / k
                }
            })
            .collect();
    }
    for r in &p.rows {
        let a = r
            .affine
            .as_ref()
            .ok_or_else(|| gap("missing LP activity"))?;
        let mut sum = 0.0;
        let mut largest = 0.0_f64;
        for (&j, &value) in &a.terms {
            let term = value * out.primal[j];
            sum += term;
            largest = largest.max(term.abs());
        }
        if !sum.is_finite() {
            return Err(gap("nonfinite LP activity"));
        }
        out.levels.push(clean(sum, 1e-14 * largest) + 0.0);
    }
    if crate::proof::changed(p, &out.primal)? {
        unproven(&mut out);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn narrow_external_ray_checks_all_rows() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "set i /1*300/; positive variables x,y; variable z; equations o,e,g(i); o..z=e=x+y; e..x-y=l=3;g(i)..x=g=-ord(i); model m/all/; option lp=highs; solve m using lp max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 3);
    }

    #[test]
    fn external_claims_need_exact_proofs() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        for (restriction, expected) in [
            ("e..x=e=y; f..1000*x-1000.0000000001*y=e=-1;", (7, 4)),
            ("e..x=e=y; f..x=g=y+1;", (4, 1)),
            ("e..x=e=y; f..x=g=1;", (3, 1)),
        ] {
            let source = format!(
                "positive variables x,y; variable z; equations o,e,f; o..z=e=x; {restriction} model m/all/; option lp=highs; solve m using lp max z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let record = &out["solves"][0];
            assert_eq!(record["model_status"], expected.0, "{out}");
            assert_eq!(record["solve_status"], expected.1, "{out}");
        }
    }

    #[test]
    fn strict_integer_point_precedes_objective_cutoff() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "binary variable b; variable z; equations o,e; o..z=e=-b; e..b=l=0.9999999999999; model m/all/; m.optca=0; m.optcr=0; option mip=highs; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
        assert_eq!(record["solve_status"], 4, "{out}");
        assert_eq!(record["best_bound"], json!(null));
    }

    #[test]
    fn source_to_verified_results_or_explicitly_missing_backend() {
        let v=run(&Job{source:"Variable z; positive variable x; equations obj,lim; obj.. z =e= x; lim.. x=g=4; model m/all/; solve m using lp min z; display x.l;".into(),..Job::default()});
        if !opengams_native::HAS_HIGHS {
            assert_eq!(
                v["unsupported"]["message"],
                "HiGHS is unavailable in this build"
            );
            return;
        }
        assert_eq!(v["solves"][0]["primal"], json!([4.0, 4.0]), "{v}");
        assert_eq!(v["solves"][0]["duals"], json!([1.0, 1.0]));
        assert_eq!(v["state"]["displays"][0]["data"], 4.0);
        assert_eq!(v["before"]["vars"]["x"]["level"], json!([]));
    }
    #[test]
    fn rounding_out_a_unit_cannot_give_an_optimum() {
        let v=run(&Job{source:"variable x; equation e; e..x=e=(1e16+1)-1e16; model m/all/; solve m using lp min x;".into(),..Job::default()});
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["solve_status"], 4, "{v}");
            assert_eq!(v["solves"][0]["model_status"], 7);
        }
    }
    #[test]
    fn infeasibility_also_requires_the_written_row() {
        let v=run(&Job{source:"integer variable x; x.lo=-2;x.up=2; equation e;e..x/(1e16+1.9-1e16)=e=1.9;model m/all/;solve m using mip min x;".into(),..Job::default()});
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["model_status"], 7, "{v}");
        }
    }
    #[test]
    fn integer_proof_needs_a_bound() {
        let v = run(&Job {
            source:
                "integer variable x; equation e; e..2*x=l=3; model m/all/; solve m using mip max x;"
                    .into(),
            ..Job::default()
        });
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["best_bound"], 1.0, "{v}");
            assert_eq!(v["solves"][0]["objective"], 1.0);
        }
    }
}
