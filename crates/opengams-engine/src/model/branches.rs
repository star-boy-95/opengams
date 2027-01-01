//! Models with variables in the conditions of `ifthen`. Solve with the
//! branches that hold at a point, and again at the result until the
//! conditions there choose the branches of the model that was solved.
use super::Solver;
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::{Problem, branches::Branches, generate_at};
use crate::guard;
use crate::results::Solution;
use crate::runtime::Runtime;

const ROUNDS: usize = 30;

impl Runtime<'_> {
    pub(super) fn settle(
        &self,
        s: &Solve,
        mut p: Problem,
        mut used: Branches,
        solver: &Solver,
        mut result: Solution,
    ) -> Result<(Solution, Problem)> {
        let started = crate::clock::Instant::now();
        let limit = p.options.get("reslim").copied().unwrap_or(60.);
        let mut seen = Vec::new();
        let mut point = p.point(&p.cols.iter().map(|c| c.initial).collect::<Vec<_>>());
        let mut iterations = result.iterations;
        for _ in 0..ROUNDS {
            if result.primal.len() != p.cols.len() || matches!(result.model_status, 3 | 4 | 18..) {
                let why = "with the branches of ifthen that hold at the point of the last step, the model has no solution";
                return Ok((lost(result, why), p));
            }
            let found = p.point(&result.primal);
            let (next, constants, chosen) = generate_at(self, s, found.clone())?;
            if chosen.chosen == used.chosen {
                result.iterations = iterations;
                if chosen.contradicted {
                    let why = "at the result, rounding decides a condition of ifthen: computed in the order in which it is written, it chooses the other branch. Compare with a small tolerance";
                    return Ok((lost(result, why), p));
                }
                return Ok((local(result, chosen.close), p));
            }
            // On a return to earlier branches go only half the way.
            let known = seen.contains(&chosen.chosen);
            seen.push(std::mem::take(&mut used.chosen));
            let (next, constants, chosen) = if known {
                for (key, x) in found {
                    let old = point.entry(key).or_insert(x);
                    *old = 0.5 * (*old + x);
                }
                generate_at(self, s, point.clone())?
            } else {
                point.extend(found);
                (next, constants, chosen)
            };
            let left = limit - started.elapsed().as_secs_f64();
            if left <= 0. {
                break;
            }
            p = next;
            used = chosen;
            let reslim = p.options.insert("reslim".into(), left);
            let Some((solved, solved_model, _)) = guard::solve(solver, s, p, constants) else {
                // The other thread keeps its model. This is one of the same size.
                let (p, ..) = generate_at(self, s, point)?;
                let mut result = guard::stopped(solver, &p);
                result.iterations = iterations;
                return Ok((result, p));
            };
            result = solved?;
            p = solved_model;
            match reslim {
                Some(x) => p.options.insert("reslim".into(), x),
                None => p.options.remove("reslim"),
            };
            iterations += result.iterations;
        }
        result.iterations = iterations;
        let why = "the conditions of ifthen at the result contradict the branches that led to it, also after repeated solves. The solution may lie where the condition switches";
        Ok((lost(result, why), p))
    }
}

/// The verdict covers only the region in which the conditions stay.
fn local(mut out: Solution, close: bool) -> Solution {
    if out.model_status == 1 {
        out.model_status = 2;
    }
    out.bound = None;
    out.gap = None;
    if close && out.optimal() {
        out.model_status = 7;
        out.solve_status = 4;
        out.message = "A feasible point where a condition of ifthen switches. Nothing says that the other branch has no better point nearby".into();
    }
    out
}

fn lost(out: Solution, why: &str) -> Solution {
    let detail = if out.message.is_empty() {
        String::new()
    } else {
        format!(" (last solve: {})", out.message)
    };
    Solution {
        solver: out.solver,
        message: format!("No solution: {why}. Give starting levels (.l) near the solution{detail}"),
        model_status: 14,
        solve_status: 4,
        iterations: out.iterations,
        ..Solution::default()
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Default::default()
        })
    }
    fn status(v: &Value) -> [i64; 2] {
        ["model_status", "solve_status"].map(|k| v["solves"][0][k].as_i64().unwrap_or(-1))
    }

    #[test]
    fn the_branches_follow_the_result() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // Income tax of 50 % above 100, from a start below the threshold.
        let v = solve(
            "positive variables l /l 5/, c; variable u, w; equations b, o, k;
             b.. c =e= 10*l - ifthen(10*l > 100, 0.5*(10*l - 100), 0*w);
             o.. u =e= log(c + 1) - 0.02*l; k.. w =e= 1;
             model m/all/; solve m using dnlp max u; scalar a, n, z; a = l.l; n = m.numvar; z = m.numnz;",
        );
        assert_eq!(status(&v), [2, 1], "{v}");
        let value = |name: &str| {
            v["state"]["params"][name]["records"][0][1]
                .as_f64()
                .unwrap()
        };
        assert!((value("a") - 39.8).abs() < 1e-4, "{v}");
        assert_eq!([value("n"), value("z")], [4., 6.], "{v}");
    }

    #[test]
    fn a_variable_only_in_the_unused_branch_counts() {
        let v = solve(
            "variables x, y, z; equation o; x.l = 1; o.. z =e= sqr(x - 2) + ifthen(x > 0, 0, y);
             model m/all/; solve m using dnlp min z; scalar n; n = 10*m.numvar + m.numnz;",
        );
        assert_eq!(status(&v), [2, 1], "{v}");
        assert_eq!(v["state"]["params"]["n"]["records"][0][1], 33., "{v}");
    }

    #[test]
    fn a_result_at_the_switch_or_without_a_branch_is_no_optimum() {
        // The kink of a minimum, and a jump that leaves no solution.
        let kink = solve(
            "variables x, z; equation o; x.l = 3; o.. z =e= ifthen(x >= 1, x, 5 - 4*x) + 0*sqr(x); x.lo = 1; x.up = 9;
             model m/all/; solve m using dnlp min z;",
        );
        assert_eq!(status(&kink), [7, 4], "{kink}");
        let jump = solve(
            "variables x, z; equations o, e; x.l = 3; o.. z =e= sqr(x); e.. x =e= ifthen(x > 1, 0, 2);
             model m/all/; solve m using dnlp min z;",
        );
        assert_eq!(status(&jump), [14, 4], "{jump}");
    }

    #[test]
    fn a_condition_that_only_regrouping_fulfils_is_not_confirmed() {
        // 49/49 is 1, but 1/49*49 is less.
        for (level, expected) in [(49, [14, 4]), (50, [2, 1]), (40, [2, 1])] {
            let v = solve(&format!(
                "variables z, x; equation e; e.. z =e= ifthen((1 - x/49)*1e15 > 0.05, 10, 20) + 0*sqr(x); x.fx = {level};
                 model m/all/; solve m using dnlp min z; scalar r; r = ifthen((1 - x.l/49)*1e15 > 0.05, 10, 20) - z.l;"
            ));
            assert_eq!(status(&v), expected, "{v}");
            if expected == [2, 1] {
                let r = &v["state"]["params"]["r"]["records"];
                assert!(
                    r.as_array()
                        .is_none_or(|r| r.iter().all(|r| r[1].as_f64() == Some(0.))),
                    "{v}"
                );
            }
        }
    }

    #[test]
    fn other_uses_are_refused() {
        for (kind, message) in [
            ("nlp", "needs the model type DNLP, not NLP"),
            ("lp", "not LP"),
        ] {
            let v = solve(&format!(
                "variables x, z; equation o; o.. z =e= ifthen(x > 1, x, 1); model m/all/; solve m using {kind} min z;"
            ));
            let text = v["error"]["message"].as_str().unwrap_or_default();
            assert!(text.contains(message), "{v}");
        }
        let v = solve(
            "variables x, z; equation o; o.. z =e= ifthen(x > 1, x, 1); model m/all/; m.solveLink = 3; solve m using dnlp min z;",
        );
        let text = v["error"]["message"].as_str().unwrap_or_default();
        assert!(text.contains("solve in the background"), "{v}");
    }
}
