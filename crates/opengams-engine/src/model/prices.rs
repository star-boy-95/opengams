//! Discrete prices belong to the continuous problem at the incumbent's
//! integers. A successful re-solve contributes only its marginals.
use crate::algebra::activity;
use crate::arithmetic::NA;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::Result;
use crate::generate::Problem;
use crate::proof::Decisions;
use crate::results::Solution;

pub(super) fn attach(
    stmt: &Solve,
    p: &mut Problem,
    mut result: Solution,
    started: Instant,
    solve: impl FnOnce(&Solve, &Problem, Option<&str>) -> Result<Solution>,
) -> Solution {
    if !matches!(stmt.kind.as_str(), "mip" | "miqcp" | "minlp")
        || !matches!(result.model_status, 1 | 2 | 8 | 16)
        || result.primal.is_empty()
        || !p.cols.iter().any(|c| c.integer)
    {
        return result;
    }

    if p.options.get("requestmarginals") != Some(&0.) {
        // MINLP can already have solved the continuous remainder, even
        // when the search subsequently stopped at a limit.
        if result.solver == "minlp"
            && result.duals.len() == p.rows.len()
            && result.duals.iter().any(|&v| v != 0.)
        {
            return result;
        }
        if let Some((duals, reduced)) = fixed_prices(stmt, p, &result.primal, started, solve) {
            result.duals = duals;
            result.reduced = reduced;
            return result;
        }
    }

    // Missing prices are distinct from a zero price, including when a
    // branch solver left multipliers from its last relaxation.
    result.duals = vec![NA; p.rows.len()];
    result.reduced = vec![NA; p.cols.len()];
    if result.silent() {
        // These words must not take the place of a limit that was reached.
        result.message += result.ending();
    }
    result.message += "; fixed-model marginals unavailable";
    result
}

fn fixed_prices(
    stmt: &Solve,
    p: &mut Problem,
    primal: &[f64],
    started: Instant,
    solve: impl FnOnce(&Solve, &Problem, Option<&str>) -> Result<Solution>,
) -> Option<(Vec<f64>, Vec<f64>)> {
    let seconds = p.options.get("reslim").copied().unwrap_or(60.);
    let iterations = p.options.get("iterlim").copied().unwrap_or(100_000.);
    if primal.len() != p.cols.len()
        || iterations <= 0.
        || started.elapsed().as_secs_f64() >= seconds
    {
        return None;
    }
    let mut cols = p.cols.clone();
    for (col, &value) in cols.iter_mut().zip(primal) {
        if !value.is_finite() {
            return None;
        }
        col.initial = value;
        if col.integer {
            // Python rounds ties to even and returns an ordinary zero.
            let rounded = value.round_ties_even() + 0.;
            if !(col.lo..=col.up).contains(&rounded) {
                return None;
            }
            col.integer = false;
            col.lo = rounded;
            col.up = rounded;
            col.initial = rounded;
        }
    }

    let linear = p.rows.iter().all(|row| row.affine.is_some());
    let continuous = Solve {
        kind: if linear { "lp" } else { "nlp" }.into(),
        ..stmt.clone()
    };
    // The search and pricing share time, but the iteration limit starts
    // anew. NLP refinements also have IPOPT's 3,000 iteration cap.
    let mut options = p.options.clone();
    if !linear {
        options.insert("iterlim".into(), iterations.min(3000.));
    }
    // Lend the rows instead of cloning all the source and derivative
    // expressions. Restore them before propagating any pricing failure.
    let mut fixed = Problem {
        cols,
        omitted: p.omitted.clone(),
        rows: std::mem::take(&mut p.rows),
        options,
        ipopt: p.ipopt.clone(),
        ..Default::default()
    };
    let mut constants = Decisions::default();
    constants.check(&fixed, true, |r| r.name.clone());
    let remaining = seconds - started.elapsed().as_secs_f64();
    let trial = if remaining > 0. {
        fixed.options.insert("reslim".into(), remaining);
        constants
            .solve(&mut fixed, |model, bad| solve(&continuous, model, bad))
            .ok()
    } else {
        None
    };
    p.rows = fixed.rows;
    reconstruct(p, trial?)
}

fn reconstruct(p: &Problem, mut trial: Solution) -> Option<(Vec<f64>, Vec<f64>)> {
    if !matches!(trial.model_status, 1 | 2 | 16)
        || trial.primal.len() != p.cols.len()
        || trial.reduced.len() != p.cols.len()
        || trial.duals.len() != p.rows.len()
        || !trial
            .primal
            .iter()
            .chain(&trial.duals)
            .all(|x| x.is_finite())
    {
        return None;
    }
    // Solvers may eliminate the newly fixed columns. Recover their
    // prices as c - J' y in the model's own sense at the continuous
    // solution. The objective, if discrete, occupies column zero.
    for (j, col) in p.cols.iter().enumerate() {
        if col.integer {
            trial.reduced[j] = f64::from(j == 0);
        }
    }
    for (row, &price) in p.rows.iter().zip(&trial.duals) {
        if price == 0. {
            continue;
        }
        let gradient;
        let slopes = if let Some(a) = &row.affine {
            &a.terms
        } else {
            // Even slopes below the ordinary flatness threshold matter
            // when multiplied by a large dual.
            gradient = activity::gradient(&row.folded, &trial.primal, row.line)
                .ok()?
                .1;
            &gradient
        };
        for (&j, &slope) in slopes {
            if p.cols.get(j)?.integer {
                trial.reduced[j] -= price * slope;
            }
        }
    }
    trial
        .reduced
        .iter()
        .all(|x| x.is_finite())
        .then_some((trial.duals, trial.reduced))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::arithmetic::is_na;
    use crate::{Job, run};
    use serde_json::json;

    const MODEL: &str = "binary variable b; positive variable x; variable z;
        equations cost, cover; cost.. z =e= 3*b + 8*x; cover.. x + b =g= 4; model p /all/;";

    fn problem(source: &str, kind: &str) -> (Solve, Problem) {
        let job = Job {
            source: source.into(),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let stmt = Solve {
            name: "p".into(),
            line: 1,
            kind: kind.into(),
            objective: "z".into(),
            maximize: false,
        };
        let (p, _) = crate::generate::generate(&rt, &stmt).unwrap();
        (stmt, p)
    }

    fn incumbent() -> Solution {
        Solution {
            solver: "bnb".into(),
            model_status: 8,
            solve_status: 2,
            primal: vec![35., 1., 4.],
            objective: Some(35.),
            levels: vec![0., 5.],
            bound: Some(21.),
            gap: Some(0.4),
            iterations: 7,
            nodes: 3,
            duals: vec![1., 3.],
            reduced: vec![0.; 3],
            ..Default::default()
        }
    }

    fn unavailable(r: &Solution) {
        assert_eq!((r.duals.len(), r.reduced.len()), (2, 3));
        assert!(r.duals.iter().chain(&r.reduced).all(|&x| is_na(x)));
    }

    #[test]
    fn linear_discrete_types_use_continuous_prices() {
        for kind in ["mip", "minlp", "miqcp"] {
            let out = run(&Job {
                source: format!("{MODEL} option lp=ipopt; solve p using {kind} min z;"),
                ..Default::default()
            });
            let solves = out["solves"].as_array().unwrap();
            assert_eq!(solves.len(), 1, "{out}");
            let r = &solves[0];
            assert_eq!(r["type"], kind);
            assert_eq!(r["model_status"], 1, "{out}");
            assert_eq!(r["primal"], json!([27., 1., 3.]));
            assert_eq!(r["duals"], json!([1., 8.]));
            assert_eq!(r["reduced_costs"], json!([0., -5., 0.]));
            assert_eq!(out["state"]["models"]["p"]["results"]["marginals"], 1.);
        }
    }

    #[test]
    fn model_override_and_reset_are_local_to_each_solve() {
        let out = run(&Job {
            source: format!(
                "{MODEL} option requestmarginals=0, mip=bnb;
                p.requestmarginals=2; solve p using mip min z;
                p.requestmarginals=na; solve p using mip min z;"
            ),
            options: crate::Options {
                output: crate::Output::Detailed,
                ..Default::default()
            },
        });
        let r = &out["solves"];
        assert_eq!(r[0]["solver"], "bnb", "{out}");
        assert_eq!(r[0]["reduced_costs"][1], -5.);
        assert_eq!(
            r[1]["report"]["message"],
            "Optimal solution found; fixed-model marginals unavailable"
        );
        assert_eq!(r[1]["duals"], json!(["NA", "NA"]));
        assert_eq!(r[1]["reduced_costs"], json!(["NA", "NA", "NA"]));
        let state = &out["state"];
        assert_eq!(state["eqs"]["cover"]["marginal"][0][1], "NA");
        assert_eq!(state["vars"]["b"]["marginal"][0][1], "NA");
        assert_eq!(state["models"]["p"]["results"]["marginals"], 0.);
        assert_eq!(state["models"]["p"]["results"]["objval"], 27.);
    }

    #[test]
    fn interrupted_search_does_not_spend_pricing_iterations_or_replace_its_point() {
        let (s, mut p) = problem(MODEL, "mip");
        p.options.insert("iterlim".into(), 1.);
        let r = attach(&s, &mut p, incumbent(), Instant::now(), |s, fixed, bad| {
            assert!(bad.is_none());
            assert_eq!(s.kind, "lp");
            assert_eq!(fixed.options["iterlim"], 1.);
            assert!(fixed.options["reslim"] > 0. && fixed.options["reslim"] <= 60.);
            assert!(fixed.cols.iter().all(|c| !c.integer));
            assert_eq!((fixed.cols[1].lo, fixed.cols[1].up), (1., 1.));
            assert_eq!(fixed.cols[2].initial, 4.);
            crate::linear::solve(fixed, s, "auto")
        });
        assert_eq!(r.primal, incumbent().primal);
        assert_eq!(r.levels, incumbent().levels);
        assert_eq!(
            (r.objective, r.bound, r.gap),
            (Some(35.), Some(21.), Some(0.4))
        );
        assert_eq!(
            (r.model_status, r.solve_status, r.iterations, r.nodes),
            (8, 2, 7, 3)
        );
        assert_eq!(r.solver, "bnb");
        assert!(p.cols[1].integer && p.cols[1].lo == 0.);
        assert_eq!(p.rows[1].sense, "g");
        assert_eq!(r.duals, vec![1., 8.]);
        assert_eq!(r.reduced, vec![0., -5., 0.]);
    }

    #[test]
    fn disabled_exhausted_or_out_of_bounds_generates_no_trial() {
        let (s, p) = problem(MODEL, "mip");
        for option in ["iterlim", "reslim", "requestmarginals", "rounding"] {
            let mut p = p.clone();
            let mut first = incumbent();
            if option == "rounding" {
                first.primal[1] = 0.9999999;
                p.cols[1].up = 0.9999999;
            } else {
                p.options.insert(option.into(), 0.);
            }
            let point = first.primal.clone();
            let r = attach(&s, &mut p, first, Instant::now(), |_, _, _| {
                panic!("unexpected re-solve")
            });
            unavailable(&r);
            assert_eq!(r.primal, point);
            assert_eq!((r.model_status, r.solve_status), (8, 2));
        }
    }

    #[test]
    fn rounding_can_break_a_newly_constant_row() {
        let (s, mut p) = problem(&MODEL.replace("x + b =g= 4", "1e8*b =e= 99999990"), "mip");
        let mut first = incumbent();
        first.primal[1] = 0.9999999;
        let r = attach(&s, &mut p, first, Instant::now(), |_, _, bad| {
            assert!(bad.is_some());
            Ok(Solution {
                model_status: 4,
                ..Default::default()
            })
        });
        unavailable(&r);
        assert_eq!(r.primal[1], 0.9999999);
        assert_eq!(r.model_status, 8);
    }

    #[test]
    fn relaxed_models_and_rejected_points_keep_the_solver_fields() {
        for (kind, status) in [("rmip", 1), ("rminlp", 2), ("mip", 7), ("mip", 10)] {
            let (s, mut p) = problem(MODEL, kind);
            let first = Solution {
                model_status: status,
                ..incumbent()
            };
            p.options.insert("requestmarginals".into(), 0.);
            let r = attach(&s, &mut p, first, Instant::now(), |_, _, _| {
                panic!("unexpected re-solve")
            });
            assert_eq!(r.duals, incumbent().duals);
            assert_eq!(r.reduced, incumbent().reduced);
        }
    }

    #[test]
    fn existing_minlp_prices_survive_limits_unless_disabled() {
        let (s, mut p) = problem(MODEL, "minlp");
        p.options.insert("reslim".into(), 0.);
        for request in [-1., 0., 1., 2.] {
            p.options.insert("requestmarginals".into(), request);
            let first = Solution {
                solver: "minlp".into(),
                ..incumbent()
            };
            let r = attach(&s, &mut p, first, Instant::now(), |_, _, _| {
                panic!("unexpected re-solve")
            });
            if request == 0. {
                unavailable(&r);
            } else {
                assert_eq!(r.duals, incumbent().duals);
                assert_eq!(r.reduced, incumbent().reduced);
            }
        }
    }

    #[test]
    fn nonlinear_remainder_uses_a_verified_nlp_and_full_slopes() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let (s, mut p) = problem(&MODEL.replace("8*x", "8*sqr(x)"), "miqcp");
        let first = Solution {
            solver: "minlp".into(),
            primal: vec![131., 1., 4.],
            objective: Some(131.),
            duals: vec![0., 0.],
            ..incumbent()
        };
        let r = attach(&s, &mut p, first, Instant::now(), |s, rest, bad| {
            assert!(bad.is_none());
            assert_eq!(s.kind, "nlp");
            assert_eq!(rest.options["iterlim"], 3000.);
            crate::nonlinear::solve(rest, s, crate::nonlinear::Second::Always, None)
        });
        assert_eq!(r.primal, vec![131., 1., 4.]);
        assert_eq!(r.objective, Some(131.));
        assert!((r.duals[1] - 48.).abs() < 1e-5, "{r:?}");
        assert!((r.reduced[1] + 45.).abs() < 1e-5, "{r:?}");
    }

    #[test]
    fn tiny_slopes_use_the_continuous_point_and_keep_continuous_prices() {
        let (s, mut p) = problem(&MODEL.replace("3*b + 8*x", "1e-22*b*x"), "minlp");
        let r = attach(&s, &mut p, incumbent(), Instant::now(), |_, _, _| {
            Ok(Solution {
                primal: vec![3e-22, 1., 3.],
                model_status: 2,
                duals: vec![1e22, 0.],
                reduced: vec![0., NA, 7.],
                ..Default::default()
            })
        });
        assert!((r.reduced[1] - 3.).abs() < 1e-12, "{r:?}");
        assert_eq!(r.reduced[2], 7.);
    }

    #[test]
    fn a_discrete_objective_has_its_own_unit_coefficient() {
        let (_, p) = problem(
            "integer variable z; variable x; equation cost; cost..z=e=3*x; model p/all/;",
            "mip",
        );
        let (_, costs) = reconstruct(
            &p,
            Solution {
                model_status: 1,
                primal: vec![3., 1.],
                duals: vec![0.25],
                reduced: vec![0., 0.75],
                ..Default::default()
            },
        )
        .unwrap();
        assert_eq!(costs, vec![0.75, 0.75]);
    }

    #[test]
    fn failed_or_incomplete_pricing_never_exports_partial_multipliers() {
        let (s, mut p) = problem(MODEL, "mip");
        for fault in 0..6 {
            let r = attach(&s, &mut p, incumbent(), Instant::now(), |_, _, _| {
                let mut trial = Solution {
                    model_status: 1,
                    ..incumbent()
                };
                match fault {
                    0 => return Err(crate::error::Diagnostic::gap(1, "failed solve")),
                    1 => trial.model_status = 7,
                    2 => trial.duals.clear(),
                    3 => trial.reduced.clear(),
                    4 => trial.duals[1] = f64::INFINITY,
                    _ => trial.reduced[2] = NA,
                }
                Ok(trial)
            });
            unavailable(&r);
            assert_eq!(r.primal, incumbent().primal);
            assert_eq!(p.rows[1].sense, "g");
        }
    }

    #[test]
    fn asynchronous_collection_observes_submission_options() {
        let out = run(&Job {
            source: format!(
                "{MODEL} scalar h, ready, price; option threadsasync=1, solvelink=3;
                solve p using mip min z; h=p.handle; p.requestmarginals=0; ready=readycollect(h);
                price=handlecollect(h)+b.m+cover.m;"
            ),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["price"]["records"][0][1], 4.,
            "{out}"
        );
        assert_eq!(out["state"]["models"]["p"]["results"]["marginals"], 1.);
        assert_eq!(out["solves"].as_array().unwrap().len(), 1);
    }
}
