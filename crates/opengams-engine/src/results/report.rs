//! Host-facing solve diagnostics computed while the generated rows and
//! point still exist. Nothing here participates in solver certification.
use super::{Labels, Problem, Solution, Solve};
use crate::generate::Row;
use serde_json::{Value, json};

fn ulp(x: f64) -> f64 {
    let a = x.abs();
    if a == f64::MAX {
        a - a.next_down()
    } else {
        a.next_up() - a
    }
}

/// Like the reference's accurate_residual, revisit rows where cancellation
/// could overwhelm a reported gap. Never use a wide interval as a number.
fn residual(row: &Row, x: &[f64]) -> Option<(f64, f64)> {
    let nonlinear;
    let (value, gradient) = if let Some(a) = &row.affine {
        (a.value(x)?, &a.terms)
    } else {
        nonlinear = crate::algebra::activity::gradient(&row.folded, x, row.line).ok()?;
        (nonlinear.0, &nonlinear.1)
    };
    if !value.is_finite() {
        return None;
    }
    if !gradient.is_empty() {
        let scale = gradient
            .iter()
            .fold(row.rhs.abs(), |v, (&i, &g)| v.max((g * x[i]).abs()));
        let threshold = if row.affine.is_none() {
            1e-9
        } else {
            gradient
                .values()
                .map(|g| g.abs())
                .fold(f64::INFINITY, f64::min)
                * 1e-12
        };
        if gradient.len() as f64 * ulp(scale) > threshold {
            #[cfg(feature = "native")]
            if let Some([l, h]) = crate::tape::enclosure::original(&row.expression, x)
                && l.is_finite()
                && h.is_finite()
                && h - l <= 1e-9f64.max(4. * ulp(l))
            {
                return Some((value, if l == h { l } else { l * 0.5 + h * 0.5 }));
            }
        }
    }
    Some((value, value))
}

fn diagnostics(problem: &Problem, x: &[f64]) -> Option<(usize, f64)> {
    if x.is_empty() || x.len() != problem.cols.len() || !x.iter().all(|v| v.is_finite()) {
        return None;
    }
    let mut count = 0usize;
    let mut maximum = 0f64;
    for (col, &v) in problem.cols.iter().zip(x) {
        let diff = (col.lo - v).max(v - col.up);
        count += usize::from(diff > 1e-6);
        maximum = maximum.max(diff);
    }
    for row in &problem.rows {
        let gap = |v: f64| match row.sense {
            "e" => v.abs(),
            "l" => v,
            "g" => -v,
            _ => 0.,
        };
        let (raw, accurate) = residual(row, x)?;
        count += usize::from(gap(raw) > 1e-6);
        maximum = maximum.max(gap(accurate));
    }
    Some((count, maximum))
}

impl Solution {
    pub(super) fn report(&self, s: &Solve, p: &Problem, labels: &Labels, elapsed: f64) -> Value {
        let year = p
            .rows
            .iter()
            .map(|r| &r.key)
            .chain(p.cols.iter().map(|v| &v.key))
            .filter_map(|key| labels.spelling.get(*key.last()? as usize))
            .find(|last| {
                last.len() == 4
                    && last.bytes().all(|b| b.is_ascii_digit())
                    && ("1900"..="2200").contains(&last.as_str())
            });
        let feasible = matches!(self.model_status, 1 | 2 | 8 | 16) && !self.primal.is_empty();
        let stats = diagnostics(p, &self.primal);
        json!({
            "model_name":s.name,"problem_type":s.kind.to_ascii_uppercase(),"year":year,
            "num_eqs":p.rows.len(),"num_vars":p.cols.len(),"solver_name":self.solver,
            "solve_status_code":self.solve_status,"model_status_code":self.model_status,
            "is_optimal":matches!(self.model_status,1|2|16),"has_feasible_solution":feasible,
            "primal_violations":stats.map_or(usize::from(!feasible),|v|v.0),
            "iterations":self.iterations,"solve_time":elapsed,
            "objective_value":self.objective,"max_residual":stats.map(|v|v.1)
        })
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};
    use serde_json::json;
    #[test]
    fn report_only_skips_snapshots_and_matches_detailed_observation() {
        let mut job=Job{
            source:"$set q 3\nset i /2015/; variables z, x(i); equations e(i); e(i)..x(i)+%q%=e=z+%q%; model m/all/; solve m using lp min z;".into(),
            options:Options{check_only:true,solve_times:Some(vec![[0.,0.]]),output:Output::Detailed,..Default::default()}
        };
        let full = run(&job);
        assert!(full.get("before").is_some(), "{full}");
        job.options.output = Output::Summary;
        let summary = run(&job);
        assert!(summary.get("before").is_none() && summary.get("state").is_none());
        assert_eq!(summary["values_read"], json!({"q":["3"]}));
        let report = &summary["solves"][0];
        assert_eq!(report, &full["solves"][0]["report"]);
        assert_eq!(report["year"], "2015");
        assert_eq!(report["model_status_code"], 14);
        assert_eq!(report["num_vars"], 2);
        assert!(report["max_residual"].is_null());
    }
}
