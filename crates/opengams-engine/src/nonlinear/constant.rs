//! When an equality fixes the objective as written, a solution of the
//! equations suffices. Solve with zero cost first, sharing the same time
//! and iteration budget with a return to the ordinary objective.
use super::{System, square};
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::Problem;
use crate::results::Solution;

fn nearby(p: &Problem, x: &[f64]) -> Option<bool> {
    // At a second, unevenly displaced point, a lost term no longer
    // disappears simply because its partner vanishes at the solution.
    let moved: Vec<_> = p
        .cols
        .iter()
        .zip(x)
        .enumerate()
        .map(|(i, (v, &a))| {
            let step = (0.05 + 0.05 * (0.618 * i as f64 % 1.)) * a.abs().max(1.);
            if v.up - a >= a - v.lo {
                (a + step).min(v.up)
            } else {
                (a - step).max(v.lo)
            }
        })
        .collect();
    for r in p.rows.iter().filter(|r| r.sense != "n") {
        let at = r.evaluate(&moved)?;
        let exact = r.middle(&moved)?;
        let mut size = r.rhs.abs();
        for (&j, &g) in at.gradient.iter() {
            size = size.max((g * moved[j]).abs());
        }
        if r.affine.is_none() {
            size = size.max(crate::algebra::activity::largest(
                &r.folded, &moved, r.line,
            )?);
        }
        if !size.is_finite() || (at.value - exact).abs() > 1e-12 * size {
            return Some(false);
        }
    }
    Some(true)
}

impl System {
    /// A root of the equations is a solution if one of them fixes the
    /// objective. Prices follow from that row alone.
    pub(super) fn fixed_objective(
        &mut self,
        p: &Problem,
        s: &Solve,
        answer: &mut Solution,
        row: Option<usize>,
        price: f64,
    ) -> Result<()> {
        // Primal verifies both the original and the generated
        // equations with outward rounding. Retain the CNS check
        // and independently guard the local coefficient test.
        let at = self.primal(p, &answer.primal)?;
        let verified = nearby(p, &answer.primal) == Some(true)
            || crate::proof::quadratic::unchanged(
                p,
                &mut self.graph,
                &answer.primal,
                super::Claim::Minimum(&at.tolerances),
            ) == Some(true);
        // A solution between two numbers has its row levels already. At the
        // rounded point they can be far off in large units.
        if !answer.refined {
            answer.levels = at.levels;
        }
        answer.duals = vec![0.; p.rows.len()];
        answer.reduced = vec![0.; p.cols.len()];
        if let Some(row) = row {
            answer.duals[row] = price;
            let definition = p.rows[row].affine.as_ref().ok_or_else(|| {
                crate::error::Diagnostic::gap(s.line, "missing objective definition")
            })?;
            for (j, reduced) in answer.reduced.iter_mut().enumerate().skip(1) {
                *reduced = -price * definition.terms.get(&j).copied().unwrap_or(0.);
            }
        } else {
            answer.reduced[0] = price;
        }
        (answer.model_status, answer.solve_status) = if verified { (2, 1) } else { (7, 4) };
        Ok(())
    }

    pub(super) fn equations(
        &mut self,
        p: &Problem,
        s: &Solve,
        start: &[f64],
        row: Option<usize>,
        price: f64,
    ) -> Result<Solution> {
        let limit = self.limit;
        let objective = self.problem.objective.take();
        let retry = limit.iterations >= 1000;
        let mut round = 0;
        let mut resume = false;
        let mut first = loop {
            self.limit.strict = round == 1;
            self.limit.iterations = if retry && round < 2 {
                limit.iterations.min(self.iterations.saturating_add(50))
            } else {
                limit.iterations
            };
            let c = self.root(p, s, start)?;
            if round == 0 {
                resume = self.iterations >= 50;
            }
            let mut answer = square::finish(p, s, self, c, false)?;
            answer.objective = answer.primal.first().copied();
            if answer.model_status == 16 {
                self.fixed_objective(p, s, &mut answer, row, price)?;
                return Ok(answer);
            }
            if self.iterations >= limit.iterations || self.remaining() == 0. {
                return Ok(answer);
            }
            if !retry || round == 2 || round == 1 && !resume {
                break answer;
            }
            round += 1;
        };
        self.limit = limit;
        self.problem.objective = objective;
        let result = super::optimize(self, p, s, start, false)?;
        if first.model_status == 5 && result.model_status != 2 {
            first.iterations = self.iterations;
            Ok(first)
        } else {
            Ok(result)
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn rows_are_listed_at_the_solution_and_not_at_its_rounded_levels() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // The last digit of x moves its square by 1e6 and more.
        for solver in ["default", "ipopt"] {
            for square in [3e22, 5e22, 7e22] {
                let out = run(&Job {
                    source: format!(
                        "variables x,z; equations o,e; o.. z=e=1; e.. x*x=e={square:e};
                         x.l=1e11; model m/all/; option nlp={solver}; solve m using nlp min z;"
                    ),
                    ..Default::default()
                });
                let s = &out["solves"][0];
                assert_eq!(s["model_status"], 2, "{solver}: {out}");
                let level = s["equation_levels"][1].as_f64().unwrap();
                assert_eq!(level, square, "{solver}");
            }
        }
    }
    #[test]
    fn a_lost_variable_in_a_live_row_must_not_be_set_to_zero() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; equations e,f;
                e.. x+(1e16+1-1e16)*y=e=2; f.. z=e=0; y.lo=1; y.up=3;
                model m/all/; solve m using nlp maximizing z;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 6, "{out}");
        assert_eq!(s["solve_status"], 4);
        assert_eq!(s["primal"], serde_json::json!([0., 2.]));
    }
    #[test]
    fn an_inexact_constant_in_a_divisor_leaves_the_optimum() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // In the last two, the lost coefficient decides about the divisor.
        for (divisor, bound, status) in [
            ("1+(d/9)*sqr(h)", 5., 2),
            ("1+sqr(h)*d/9+h/3", 5., 2),
            ("3-(d/9)*sqr(h)", 5., 2),
            ("1+(1e16+1-1e16)*h", 5., 7),
            ("x+(1e16+1-1e16)*h", 1e9, 7),
        ] {
            let out = run(&Job {
                source: format!(
                    "scalar d/0.0133/; positive variables x,h; variables y,u; equations e,g;
                     e.. y=e=2*x**0.25/({divisor}); g.. u=e=log(y)-0.1*x;
                     x.lo=1; x.up=50; y.lo=0.1; h.up={bound};
                     model m/all/; solve m using nlp maximizing u;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{divisor}: {out}");
        }
    }
    #[test]
    fn a_missing_slope_requires_the_entire_original_box() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        for (bounds, relation, status) in [
            ("x.lo=2; y.up=-2;", "=g=4", 2),
            ("x.lo=0; y.lo=0; x.up=1; y.up=1;", "=e=0", 7),
            ("", "=e=0", 7),
        ] {
            let out = run(&Job {
                source: format!(
                    "variables x,y,z; {bounds} equations e,obj;
                     e.. (1e16+1-1e16)*(x-y) {relation}; obj..z=e=1;
                     model m/all/; m.holdfixed=0; solve m using nlp min z;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], status, "{out}");
            assert_eq!(result["primal"], serde_json::json!([1.]));
            assert_eq!(result["duals"], serde_json::json!([1.]));
        }
    }
    #[test]
    fn singular_derivative_does_not_make_a_certified_fixed_value_undefined() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let s = "Variables x,z;equations row,obj;x.fx=0; row..sqrt(x)=e=0;obj..z=e=1;model m/all/;solve m using nlp min z;";
        let out = run(&Job {
            source: s.into(),
            ..Default::default()
        });
        let answer = &out["solves"][0];
        assert_eq!(answer["model_status"], 2, "{out}");
        assert_eq!(answer["equation_levels"], serde_json::json!(["UNDF", 1.]));
    }
    #[test]
    fn exact_objective_definition_gives_all_prices_and_respects_budget() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let s = "Variables x,z,p;equations row,obj;row..sqr(x)=e=4;obj..2*z=e=6*p;p.fx=3;x.l=1;model m/all/;solve m using nlp min z;";
        let out = run(&Job {
            source: s.into(),
            ..Default::default()
        });
        let answer = &out["solves"][0];
        assert_eq!(answer["model_status"], 2, "{out}");
        assert_eq!(answer["objective"], 9.);
        assert_eq!(answer["duals"], serde_json::json!([0., 0.5]));
        assert_eq!(answer["reduced_costs"], serde_json::json!([0., "EPS", 3.]));
        let out = run(&Job {
            source: format!("option iterlim=1;{s}"),
            ..Default::default()
        });
        assert_ne!(out["solves"][0]["model_status"], 2, "{out}");
        assert_eq!(
            out["state"]["models"]["m"]["results"]["iterusd"], 1.,
            "{out}"
        );
    }
}
