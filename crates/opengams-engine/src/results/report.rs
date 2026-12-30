//! Host-facing solve diagnostics computed while the generated rows and
//! point still exist. Nothing here participates in solver certification.
use super::{Labels, Problem, Solution, Solve};
use serde_json::{Value, json};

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
        let at = row.evaluate(x)?;
        let raw = at.value;
        let accurate = row.accurate(x, &at);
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
        let stats = {
            #[cfg(feature = "native")]
            if s.kind == "mcp" && !self.primal.is_empty() {
                crate::mcp::certificate::failures(p, &self.primal).map(|v| (v.count, v.worst))
            } else {
                diagnostics(p, &self.primal)
            }
            #[cfg(not(feature = "native"))]
            diagnostics(p, &self.primal)
        };
        let mut report = json!({
            "model_name":s.name,"problem_type":s.kind.to_ascii_uppercase(),"year":year,
            "num_eqs":p.rows.len(),"num_vars":p.cols.len(),"solver_name":self.solver,
            "solve_status_code":self.solve_status,"model_status_code":self.model_status,
            "is_optimal":matches!(self.model_status,1|2|16),"has_feasible_solution":feasible,
            "primal_violations":stats.map_or(usize::from(!feasible),|v|v.0),
            "iterations":self.iterations,"solve_time":elapsed,
            "objective_value":self.objective,"max_residual":stats.map(|v|v.1)
        });
        if !self.message.is_empty() {
            report["message"] = json!(self.message);
        }
        report
    }
}

/// Snapshot generated rows here, before a later solve changes symbols.
/// Flat postfix instructions keep deeply nested expressions out of JSON recursion.
pub(crate) fn problem(rt: &crate::runtime::Runtime<'_>, s: &Solve, p: &Problem) -> Value {
    use crate::algebra::Step;
    use crate::arithmetic::number;
    use crate::fields::SCALE;
    let columns = p
        .cols
        .iter()
        .map(|c| {
            let v = &rt.vars[&c.name];
            // .prior = inf relaxes a single discrete variable
            let relaxed = !c.integer && matches!(v.kind.as_str(), "integer" | "binary");
            let kind = if relaxed { "positive" } else { &v.kind };
            let scale = if relaxed { 1. } else { v.get(SCALE, &c.key) };
            json!({"lower":number(c.lo),"upper":number(c.up),"initial":number(c.initial),
               "type":kind,"scale":number(scale),"description":v.description})
        })
        .collect::<Vec<_>>();
    let rows = p
        .rows
        .iter()
        .map(|r| {
            let e = &rt.eqs[&r.name];
            let mut row = json!({"sense":r.sense,"rhs":number(r.rhs),"shift":number(r.level_shift),
            "pair":r.pair,"scale":number(e.get(SCALE,&r.key)),"description":e.description});
            if let Some(a) = &r.affine {
                row["terms"] = a.ordered().map(|(j, x)| json!([j, number(x)])).collect();
            } else {
                row["steps"] = r
                    .folded
                    .iter()
                    .map(|step| match *step {
                        Step::Number(x) => json!(["number", number(x)]),
                        Step::Column(j) => json!(["column", j]),
                        Step::Absent(j) => json!(["absent", j]),
                        Step::Neg => json!(["unary", "-"]),
                        Step::Function(f) => json!(["unary", f]),
                        Step::Binary(op) => json!(["binary", op.text()]),
                        Step::Extremum(min) => json!(["binary", if min { "min" } else { "max" }]),
                        Step::SmoothMin(sin) => {
                            json!(["smooth", if sin { "ncpvusin" } else { "ncpvupow" }])
                        }
                    })
                    .collect();
            }
            row
        })
        .collect::<Vec<_>>();
    json!({"objective":s.objective,"maximize":s.maximize,"options":p.options,
        "columns":columns,"rows":rows})
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};
    use serde_json::json;
    #[test]
    fn a_relaxed_discrete_variable_is_reported_as_continuous() {
        let out = crate::run(&crate::Job {
            source: "integer variables x,y; variable z; equation e; e..z=e=x+y; x.up=3.5; y.up=2;
                x.prior=inf; model m/all/; solve m using mip max z;"
                .into(),
            options: crate::Options {
                output: crate::Output::Detailed,
                check_only: true,
                ..Default::default()
            },
        });
        let columns = &out["solves"][0]["problem"]["columns"];
        let types: Vec<_> = (0..3).map(|j| columns[j]["type"].as_str()).collect();
        assert_eq!(types, [Some("free"), Some("positive"), Some("integer")]);
        assert_eq!(columns[1]["scale"], 1.);
    }
    #[test]
    fn detailed_keeps_each_generated_problem() {
        let out = run(&Job {
            source: "scalar a /2/; variable z; equation e; e.. z=g=a; model m/all/; solve m using lp min z; a=4; solve m using lp min z;".into(),
            options:Options{check_only:true,output:Output::Detailed,..Default::default()}
        });
        assert_eq!(out["initial_params"]["a"]["records"][0][1], 2., "{out}");
        assert_eq!(out["solves"][0]["problem"]["rows"][0]["rhs"], 2.);
        assert_eq!(out["solves"][1]["problem"]["rows"][0]["rhs"], 4.);
    }
    #[test]
    fn report_only_skips_snapshots_and_matches_detailed_observation() {
        let mut job=Job{
            source:"$set q 3\nset i /2015/; variables z, x(i); equations e(i); e(i)..x(i)+%q%=e=z+%q%; model m/all/; solve m using lp min z;".into(),
            options:Options{check_only:true,solve_times:Some(vec![[0.,0.]]),output:Output::Detailed,..Default::default()}
        };
        let full = run(&job);
        assert!(full.get("before").is_some(), "{full}");
        job.options.packed = true;
        let packed = run(&job);
        assert!(packed.get("before").is_none());
        assert_eq!(packed["solves"], full["solves"]);
        assert_eq!(packed["state"]["sets"]["i"]["records"]["count"], 1);
        job.options.packed = false;
        job.options.output = Output::Replay;
        let replay = run(&job);
        assert!(replay["solves"][0].get("problem").is_none());
        assert!(replay.get("initial_params").is_none());
        assert!(replay["before"].get("formats").is_none());
        assert_eq!(replay["solves"][0]["report"], full["solves"][0]["report"]);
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
