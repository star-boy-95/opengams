//! Host-facing solve diagnostics computed while the generated rows and
//! point still exist. Nothing here participates in solver certification.
use super::{Labels, Problem, Solution, Solve, written};
use serde_json::{Value, json};

/// Compute primal violation count, maximum residual, and (when `want_gap`)
/// the largest equation gap in a single pass over all rows.
fn diagnostics_and_gap(
    problem: &Problem,
    x: &[f64],
    labels: &Labels,
    want_gap: bool,
) -> (Option<(usize, f64)>, Option<Value>) {
    if x.is_empty() || x.len() != problem.cols.len() {
        return (None, None);
    }
    let all_finite = x.iter().all(|v| v.is_finite());
    let mut count = 0usize;
    let mut maximum = 0f64;
    if all_finite {
        for (col, &v) in problem.cols.iter().zip(x) {
            let diff = (col.lo - v).max(v - col.up);
            count += usize::from(diff > 1e-6);
            maximum = maximum.max(diff);
        }
    }
    let mut worst: (f64, Option<&crate::generate::Row>) = (1e-6, None);
    let mut gap_ok = want_gap;
    for row in &problem.rows {
        let Some(at) = row.evaluate(x) else {
            return (None, None);
        };
        let raw = at.value;
        let gap = |v: f64| match row.sense {
            "e" => v.abs(),
            "l" => v,
            "g" => -v,
            _ => 0.,
        };
        let accurate = if row.sense == "n" {
            raw
        } else {
            let g_raw = gap(raw);
            let mut need_accurate = g_raw > maximum || (gap_ok && g_raw > worst.0);
            #[cfg(feature = "native")]
            if !need_accurate {
                need_accurate = match crate::mcp::gradient::value_enclosure(&row.expression, x) {
                    Some([lo, hi]) => {
                        let g_hi = match row.sense {
                            "e" => hi.max(-lo),
                            "l" => hi,
                            "g" => -lo,
                            _ => 0.,
                        };
                        let upper = if lo == 0. && hi == 0. {
                            0.
                        } else {
                            g_hi.next_up()
                        };
                        upper > maximum || (gap_ok && upper > worst.0)
                    }
                    None => true,
                };
            }
            if need_accurate {
                row.accurate(x, &at)
            } else {
                raw
            }
        };
        if all_finite {
            count += usize::from(gap(raw) > 1e-6);
            maximum = maximum.max(gap(accurate));
        }
        if gap_ok {
            if !accurate.is_finite() {
                gap_ok = false;
            } else {
                let g = gap(accurate);
                if g > worst.0 {
                    worst = (g, Some(row));
                }
            }
        }
    }
    let stats = all_finite.then_some((count, maximum));
    let eq_gap = gap_ok.then_some(worst).and_then(|(g, row)| {
        let row = row?;
        Some(json!([
            g,
            crate::generate::full(labels, &row.name, &row.key)
        ]))
    });
    (stats, eq_gap)
}

/// The year that the model belongs to, from the labels of its rows and columns.
pub(crate) fn year<'a>(p: &Problem, labels: &'a Labels) -> Option<&'a String> {
    p.rows
        .iter()
        .map(|r| &r.key)
        .chain(p.cols.iter().map(|v| &v.key))
        .filter_map(|key| labels.spelling.get(*key.last()? as usize))
        .find(|last| {
            last.len() == 4
                && last.bytes().all(|b| b.is_ascii_digit())
                && ("1900"..="2200").contains(&last.as_str())
        })
}

impl Solution {
    pub(crate) fn silent(&self) -> bool {
        self.message.is_empty() || self.message.ends_with(": ")
    }

    /// Say why a solution was withheld.
    pub(crate) fn unconfirmed(&mut self, reason: &str) {
        if self.silent() {
            self.message += "No solution confirmed";
        }
        self.message += "; ";
        self.message += reason;
    }

    /// Say what an integer solution lacks that is not called optimal.
    pub(crate) fn describe_integer_solution(&mut self) {
        if self.model_status == 8 && self.solve_status == 1 && self.silent() {
            // A search that ended at its gap leaves a bound.
            self.message += if self.bound.is_some() {
                "Integer solution found"
            } else {
                "Integer solution found, but not proven optimal. Use tighter bounds"
            };
        }
    }

    pub(super) fn report(&self, s: &Solve, p: &Problem, labels: &Labels, elapsed: f64) -> Value {
        let year = year(p, labels);
        let feasible = matches!(self.model_status, 1 | 2 | 8 | 16) && !self.primal.is_empty();
        let (stats, eq_gap) = {
            #[cfg(feature = "native")]
            if s.kind == "mcp" && !self.primal.is_empty() {
                (
                    crate::mcp::certificate::failures(p, &self.primal).map(|v| (v.count, v.worst)),
                    None,
                )
            } else {
                diagnostics_and_gap(p, &self.primal, labels, s.kind != "mcp")
            }
            #[cfg(not(feature = "native"))]
            diagnostics_and_gap(p, &self.primal, labels, s.kind != "mcp")
        };
        let mut report = json!({
            "model_name":s.name,"problem_type":s.kind.to_ascii_uppercase(),"year":year,
            "num_eqs":p.rows.len(),"num_vars":p.cols.len(),"solver_name":self.solver,
            "solve_status_code":self.solve_status,"model_status_code":self.model_status,
            "is_optimal":self.optimal(),"has_feasible_solution":feasible,
            "primal_violations":stats.map_or(usize::from(!feasible),|v|v.0),
            "iterations":self.iterations,"solve_time":elapsed,
            "objective_value":self.objective,"max_residual":stats.map(|v|v.1)
        });
        if let Some(gap) = eq_gap {
            report["equation_gap"] = gap;
        }
        let redefined = self.redefined(&s.kind, p);
        let names: Vec<_> = redefined
            .map(|r| crate::generate::full(labels, &r.name, &r.key))
            .collect();
        if !names.is_empty() {
            report["redefined"] = json!(names);
        }
        if let Some(retry) = self.retry {
            report["ipopt_retry"] = json!(retry);
        }
        if !self.message.is_empty() {
            report["message"] = json!(self.message);
        }
        report
    }

    /// What the statuses say, where the solver has said nothing.
    pub(crate) fn ending(&self) -> &'static str {
        match (self.solve_status, self.solver.as_str(), self.model_status) {
            (2, ..) => "Stopped at the iteration limit",
            (3 | 4, ..) if self.node_limit => "Stopped at the node limit",
            (3, ..) => "Stopped at the time limit",
            (_, "highs" | "scipy", 1) => "HighsModelStatus.kOptimal",
            (_, "highs" | "scipy", 3) => "HighsModelStatus.kUnbounded",
            (_, "highs" | "scipy", 4 | 10) => "HighsModelStatus.kInfeasible",
            (_, "highs" | "scipy", _) => "No solution confirmed",
            (.., 1) => "Optimal solution found",
            (.., 2) => "Locally optimal solution found",
            (.., 3) => "Model is unbounded",
            (.., 4 | 10) => "Model is infeasible",
            (.., 5) => "No feasible point found near the start",
            (.., 8) => "Integer solution found",
            (.., 16) => "Solution found",
            _ => "No solution confirmed",
        }
    }

    /// Name the solver that ran, and say how the solve ended if nothing did yet.
    pub(super) fn finish(&self, report: &mut Value) {
        let mut message = self.message.clone();
        if self.solver == "check-only" {
            message = "Model checked (solve skipped)".into();
        } else if message.is_empty() || [": ", "; ", ". "].iter().any(|end| message.ends_with(end))
        {
            message += self.ending();
            let worst = report["max_residual"].as_f64().filter(|x| *x != 0.);
            if let Some(worst) = worst.filter(|_| !matches!(self.model_status, 1 | 2 | 3 | 8 | 16))
            {
                let worst = crate::listing::solve::scientific(worst, 3);
                message += &format!(" (largest violation = {worst})");
            }
        }
        message += &self.caution();
        if self.solver == "scipy" {
            // the same library, called with other settings
            report["solver_name"] = json!("highs");
            message += " (with the settings of SciPy)";
        }
        if !self.notice.is_empty() {
            message = format!("{}; {message}", self.notice);
        }
        report["message"] = json!(message);
    }
}

fn step_value(p: &Problem, step: &crate::algebra::Step) -> Value {
    use crate::algebra::Step;
    use crate::arithmetic::number;
    match *step {
        Step::Number(x) => json!(["number", number(x)]),
        Step::Column(j) => json!(["column", j]),
        Step::Absent(j) => {
            let [low, high] = p
                .omitted
                .get(&j)
                .copied()
                .unwrap_or([f64::NEG_INFINITY, f64::INFINITY]);
            json!(["absent", [j, number(low), number(high)]])
        }
        Step::Neg => json!(["unary", "-"]),
        Step::Function(f) => json!(["unary", f]),
        Step::Binary(op) => json!(["binary", op.text()]),
        Step::Extremum(min) => json!(["binary", if min { "min" } else { "max" }]),
        Step::SmoothMin(sin) => json!(["smooth", if sin { "ncpvusin" } else { "ncpvupow" }]),
    }
}

/// Snapshot generated rows here, before a later solve changes symbols.
/// Flat postfix instructions keep deeply nested expressions out of JSON recursion.
pub(crate) fn problem(rt: &crate::runtime::Runtime<'_>, s: &Solve, p: &Problem) -> Value {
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
                row["steps"] = r.folded.iter().map(|step| step_value(p, step)).collect();
            }
            if written::differs(r) {
                row["written"] = r
                    .expression
                    .iter()
                    .map(|step| step_value(p, step))
                    .collect();
            }
            row
        })
        .collect::<Vec<_>>();
    let mut out = json!({"objective":s.objective,"maximize":s.maximize,"options":p.options,
        "columns":columns,"rows":rows});
    if !p.branches.is_empty() {
        out["one_branch"] = json!(true);
    }
    if !p.open.undecided.is_empty() {
        out["undecided"] = json!(p.open.undecided);
    }
    if let Some((name, off)) = &p.open.missed {
        out["missed"] = json!([[number(*off), name]]);
    }
    if let Some(name) = &p.open.doubtful {
        out["doubtful"] = json!([name]);
    }
    out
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
    #[cfg(feature = "native")]
    #[test]
    fn a_verdict_names_its_reason() {
        if !opengams_native::HAS_HIGHS || !opengams_native::precise::available() {
            return;
        }
        for (model, using, status, reason) in [
            (
                "x.fx(i)=2; e(i)..x(i)=e=5;",
                "lp min z",
                4,
                "Equation e(a) has only fixed variables or terms that cancel and is infeasible by 3",
            ),
            (
                "e(i)..round(1e16+1-1e16)=e=1; x.up(i)=1;",
                "lp min z",
                6,
                "No solution confirmed; e(a) with only fixed variables or terms that cancel",
            ),
            (
                "e(i)..round(1e16+1-1e16)=g=1; x.up(i)=1;",
                "lp min z",
                6,
                "No solution confirmed; e(a) with only fixed variables or terms that cancel",
            ),
            (
                "e(i)..-round(1e16+1-1e16)=l=-1; x.up(i)=1;",
                "lp min z",
                6,
                "No solution confirmed; e(a) with only fixed variables or terms that cancel",
            ),
            (
                "e(i)..round(1e16+1-1e16)=l=0; x.up(i)=1;",
                "lp min z",
                7,
                "No solution confirmed; e(a) with only fixed variables or terms that cancel",
            ),
            (
                "e(i)$(sqrt(2)*sqrt(2)-2>0)..z=g=1; z.lo=0;",
                "lp min z",
                7,
                "No solution confirmed; terms cancel in a condition",
            ),
        ] {
            let out = run(&Job {
                source: format!(
                    "set i/a/; variable x(i),z; equation o,e(i); o..z=g=sum(i,x(i)); x.lo(i)=0; {model} \
                     model m/all/; solve m using {using};"
                ),
                options: Options {
                    output: Output::Detailed,
                    ..Default::default()
                },
            });
            let solve = &out["solves"][0];
            assert_eq!(solve["model_status"], status, "{out}");
            let message = solve["report"]["message"].as_str().unwrap_or_default();
            assert!(message.starts_with(reason), "{out}");
        }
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
        let mut told = full["solves"][0]["report"].clone();
        let message = told.as_object_mut().unwrap().remove("message");
        assert_eq!(message, Some(json!("Model checked (solve skipped)")));
        assert_eq!(replay["solves"][0]["report"], told);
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

    #[test]
    fn names_the_largest_equation_gap_and_every_read_of_a_variable() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let job = Job {
            source: "$setlocal a 1\n$setglobal b 2\n$setglobal c 3\n$setglobal d 4\n$setlocal d 5\n$setlocal e 6\n$if set b $log b\n$if setglobal d $log d\n$if set e $log e\nset i/U,v/; positive variable x(i); variable z; x.up(i)=1; equations f, e(i); f..z=e=0; e(i)..sqr(x(i))=e=3; model m/all/; solve m using nlp min z;".into(),
            options: Options { output: Output::Summary, ..Default::default() },
        };
        let out = run(&job);
        assert_eq!(out["values_read"], json!({"b":["2"],"d":["4"]}), "{out}");
        let gap = &out["solves"][0]["equation_gap"];
        assert!((gap[0].as_f64().unwrap() - 2.).abs() < 1e-6, "{out}");
        assert_eq!(gap[1], "e(u)");
    }
}
