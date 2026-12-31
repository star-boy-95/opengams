//! MANAGE repeats an annual solve that has failed. If the second attempt
//! fails too, IPOPT gets one more with an option that keeps it from leaving
//! the bounds at the cost of the equations.
use super::Solver;
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::Problem;
use crate::guard;
use crate::proof::{Decisions, constant_objective};
use crate::results::{Solution, report::year};
use crate::runtime::Runtime;
use serde_json::json;

impl Runtime<'_> {
    /// Whether this is the second failure of the same model in the same year.
    fn failed_again(&self, s: &Solve, p: &Problem, result: &Solution) -> bool {
        let limit = p.options.get("iterlim").copied().unwrap_or(100_000.);
        !result.optimal()
            && result.solver == "ipopt"
            && s.kind == "dnlp"
            && (200. ..1000.).contains(&limit)
            && self.solves.last().is_some_and(|last| {
                last["is_optimal"] == false
                    && last["model_name"] == s.name
                    && year(p, &self.labels).is_some_and(|year| last["year"] == *year)
            })
            && constant_objective(p).is_some()
    }

    /// `spent` seconds of the time limit are gone.
    pub(super) fn last_attempt(
        &self,
        s: &Solve,
        p: &Problem,
        solver: &Solver,
        constants: &Decisions,
        mut result: Solution,
        spent: f64,
    ) -> Result<Solution> {
        let left = p.options.get("reslim").copied().unwrap_or(60.) - spent;
        if left <= 0. || !self.failed_again(s, p, &result) {
            return Ok(result);
        }
        let mut p = p.clone();
        p.options.insert("iterlim".into(), 50.);
        p.options.insert("reslim".into(), left);
        let Some((other, ..)) = guard::solve(&solver.strict(), s, p, constants.clone()) else {
            return Ok(result);
        };
        let mut other = other?;
        let retry = Some((other.iterations, other.model_status));
        let iterations = result.iterations + other.iterations;
        if other.optimal() {
            std::mem::swap(&mut result, &mut other);
        }
        result.iterations = iterations;
        result.retry = retry;
        Ok(result)
    }
}

impl Solver {
    fn strict(&self) -> Self {
        let mut solver = self.clone();
        solver.name = "ipopt".into();
        let mut options = vec![
            ("gamma_phi".into(), json!(0.9)),
            ("resto.gamma_phi".into(), json!(1e-8)),
        ];
        options.append(&mut solver.ipopt);
        solver.ipopt = options;
        solver
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};

    #[test]
    fn a_second_failure_in_a_year_gets_one_more_attempt() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let source = |year: &str, limit: usize| {
            format!(
                "set t /{year}/; variables x(t), z; equations o, e(t); o.. z =e= 0;
                 e(t).. sqr(x(t)) =e= -1; model m /all/; x.l(t) = 1; m.iterlim = {limit}; option dnlp = ipopt;
                 solve m using dnlp maximizing z; solve m using dnlp maximizing z;"
            )
        };
        for (year, limit, annual_retry, wanted) in [
            ("2015", 200, true, true),
            ("2015", 200, false, false),
            ("2015", 100, true, false),
            ("2015", 1000, true, false),
            ("first", 200, true, false),
        ] {
            let out = run(&Job {
                source: source(year, limit),
                options: Options {
                    output: Output::Summary,
                    annual_retry,
                    ..Default::default()
                },
            });
            let solves = out["solves"].as_array().unwrap();
            assert_eq!(solves.len(), 2, "{out}");
            assert!(solves[0]["ipopt_retry"].is_null(), "{out}");
            let retry = &solves[1]["ipopt_retry"];
            assert_eq!(!retry.is_null(), wanted, "{year} {limit}: {out}");
            if wanted {
                let all = solves[1]["iterations"].as_i64().unwrap();
                let extra = retry[0].as_i64().unwrap();
                assert!((1..=50).contains(&extra) && all > extra, "{out}");
            }
        }
    }
}
